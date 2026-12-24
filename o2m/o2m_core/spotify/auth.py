"""Signing in: the Web API client, its tokens, the playback identity, and the pause after a 429."""

import json
import os
import re
import threading
import time

import spotipy


class AuthMixin:

    def _load_rate_limit(self):
        """Read persisted rate-limit timestamp from disk (survives restarts)."""
        try:
            with open(self._rate_limit_file) as f:
                ts = float(f.read().strip())
                if ts > time.time():
                    remaining = int(ts - time.time())
                    print(f"Spotify rate limit still active — {remaining}s remaining")
                    return ts
        except Exception:
            pass
        return 0

    def _save_rate_limit(self):
        """Persist rate-limit timestamp so restarts don't retry too early."""
        try:
            with open(self._rate_limit_file, 'w') as f:
                f.write(str(self._rate_limited_until))
        except Exception:
            pass

    def _is_rate_limited(self):
        return time.time() < self._rate_limited_until

    def _on_rate_limit(self, e):
        """Parse a 429 SpotifyException, set the cooldown, log and persist it."""
        retry_after = 3600  # safe default (1h) — avoids hammering Spotify on repeated 429s
        try:
            # Priority 1: Retry-After header captured by the requests session hook
            if self._last_retry_after and self._last_retry_after > 0:
                retry_after = self._last_retry_after
                self._last_retry_after = None
            else:
                # Priority 2: parse from exception message (older spotipy versions)
                m = re.search(r'Retry will occur after:\s*(\d+)', str(e))
                if m:
                    retry_after = int(m.group(1))
        except Exception:
            pass
        self._rate_limited_until = time.time() + retry_after
        self._save_rate_limit()
        print(f"Rate limited by Spotify — skipping API calls for {retry_after}s ({retry_after//3600}h {(retry_after%3600)//60}m)")

    def seed_instance_cache_if_absent(self):
        """Establish the instance baseline (fixed house account) once, from whatever active
        token already exists. Never overwrite it afterwards — so a guest signing in later
        overlays only the Web API, it cannot hijack the streaming/fallback account."""
        import shutil
        try:
            if os.path.exists(self.instance_cache_path):
                return
            if os.path.exists(self.cache_path):
                shutil.copyfile(self.cache_path, self.instance_cache_path)
                print("Seeded Spotify instance baseline from active cache.")
        except Exception as e:
            print(f"seed instance cache error: {e}")

    # What Spotify answers when a token is dead for good: asking again cannot help.
    _DEAD_TOKEN_ERRORS = frozenset({'invalid_grant', 'invalid_client', 'unauthorized_client'})
    RECONNECT_FIRST_S = 15
    RECONNECT_MAX_S = 300
    def reload_sp(self):
        """(Re)build self.sp from the active per-user overlay (.cache_spotipy) if valid,
        else fall back to the instance baseline (.cache_spotify_instance). Returns the cache
        path used, or None if neither holds a valid token.

        A cache that could not be CHECKED (no network yet, Spotify down) is asked again
        in the background: after the daily reboot o2m can start before the DNS answers,
        and it then ran without a Web API client for hours (2026-12-09)."""
        path, unchecked = self._load_sp()
        if unchecked:
            self._start_reconnect()
        return path

    def _start_reconnect(self):
        with self._sp_lock:
            if self._reconnect_thread is not None:
                return
            self._reconnect_thread = threading.Thread(
                target=self._reconnect_loop, name='spotify-reconnect', daemon=True)
            self._reconnect_thread.start()

    def _reconnect_loop(self, sleep=time.sleep):
        """Retry until every cache got an answer, good or bad."""
        wait = self.RECONNECT_FIRST_S
        while True:
            sleep(wait)
            try:
                with self._sp_lock:
                    path, unchecked = self._load_sp()
                    if not unchecked:
                        # Cleared under the lock, so a failure reported right after
                        # this starts a new thread rather than trusting this one.
                        self._reconnect_thread = None
                        print(f"Spotify Web API: reconnected from {path}" if path else
                              "Spotify Web API: no usable token, a new sign-in is needed")
                        return
            except Exception as e:
                print(f"Spotify reconnect error: {e}")
            wait = min(wait * 2, self.RECONNECT_MAX_S)

    def _load_sp(self):
        """One attempt: (cache path used or None, whether a preferred cache could not
        be checked for a reason that may pass)."""
        with self._sp_lock:
            return self._load_sp_locked()

    def _load_sp_locked(self):
        import requests
        unchecked = False
        for path in (self.cache_path, self.instance_cache_path):
            cache_handler = spotipy.cache_handler.CacheFileHandler(cache_path=path)
            tok = cache_handler.get_cached_token()
            if not tok:
                continue
            # Build the live Web-API client against the token's OWN granted scope, not the
            # full unified self.scope. Otherwise a scope expansion (e.g. adding `streaming`)
            # makes validate_token reject a still-valid token via its scope-subset check,
            # dropping the Web API until the user re-auths. Only the LOGIN (spotipy_init) and
            # stream-token paths require the full self.scope.
            client_scope = tok.get("scope") or self.scope
            auth_manager = spotipy.oauth2.SpotifyOAuth(scope=client_scope, cache_handler=cache_handler, show_dialog=False)
            # validate_token REFRESHES an expired token, and spotipy raises on a refused
            # refresh ("Refresh token revoked") rather than returning False. Unguarded,
            # that exception escapes this loop, __init__ and O2mToMopidy(), and lands in
            # main.py's connect-retry loop, which retries every 10s for ever: Flask never
            # binds 6681, the healthcheck turns unhealthy and autoheal kills the container
            # on a cycle. A dead token must mean "no Spotify", never "no o2m" — so fall
            # through to the next cache, and to the None below when neither answers.
            try:
                if not auth_manager.validate_token(tok):
                    continue
            except Exception as e:
                if getattr(e, 'error', None) not in self._DEAD_TOKEN_ERRORS:
                    unchecked = True
                print(f"Spotify token in {path} is unusable ({e}) - ignoring this cache.")
                continue
            session = requests.Session()
            def _capture_retry_after(response, *args, **kwargs):
                if response.status_code == 429:
                    try:
                        self._last_retry_after = int(response.headers.get('Retry-After', 0))
                    except Exception:
                        pass
            session.hooks['response'].append(_capture_retry_after)
            # retries=0: disable spotipy's internal blocking retry-on-429.
            # Our _on_rate_limit() handles 429 immediately without freezing the thread.
            self.sp = spotipy.Spotify(auth_manager=auth_manager, retries=0, requests_session=session)
            return path, unchecked
        print("Token is not valid (no active overlay nor instance baseline)")
        return None, unchecked

    def init_token_sp(self):
        self.seed_instance_cache_if_absent()
        self.reload_sp()

    # ── Streaming identity (librespot / login5) ───────────────────────────────
    # Since 2026-08-10 Spotify's login5 rejects every access token minted by a
    # third-party client_id, which killed playback (mopidy-spotify#437,
    # go-librespot#364). Only tokens obtained through the desktop ("keymaster")
    # client are still accepted, so streaming gets its OWN PKCE identity, kept
    # strictly apart from the Web API one: desktop credentials are rate-limited
    # (429) on api.spotify.com, so this token must never be used for Web API calls.
    # Constants mirror librespot (core/src/config.rs, src/main.rs).
    KEYMASTER_CLIENT_ID = "65b708073fc0480ea92a077233ca87bd"
    KEYMASTER_REDIRECT_URI = "http://127.0.0.1:8898/login"
    KEYMASTER_SCOPES = (
        "app-remote-control playlist-modify playlist-modify-private "
        "playlist-modify-public playlist-read playlist-read-collaborative "
        "playlist-read-private streaming ugc-image-upload user-follow-modify "
        "user-follow-read user-library-modify user-library-read user-modify "
        "user-modify-playback-state user-modify-private user-personalized "
        "user-read-birthdate user-read-currently-playing user-read-email "
        "user-read-play-history user-read-playback-position "
        "user-read-playback-state user-read-private user-read-recently-played "
        "user-top-read"
    )
    _TOKEN_URL = "https://accounts.spotify.com/api/token"
    @staticmethod
    def _b64url(raw):
        import base64
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    def _read_json(self, path):
        try:
            with open(path) as fh:
                return json.load(fh)
        except Exception:
            return None

    def _write_json(self, path, data):
        with open(path, "w") as fh:
            json.dump(data, fh)
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass

    def stream_authorize_url(self):
        """Start the PKCE pairing: return the Spotify authorize URL and stash the
        verifier. The redirect is a loopback URI that nothing listens on — the
        operator pastes the resulting URL back into stream_exchange()."""
        import hashlib, secrets, urllib.parse
        verifier = self._b64url(secrets.token_bytes(64))
        challenge = self._b64url(hashlib.sha256(verifier.encode()).digest())
        state = self._b64url(secrets.token_bytes(16))
        self._write_json(self.stream_pending_path, {"verifier": verifier, "state": state})
        params = {
            "response_type": "code",
            "client_id": self.KEYMASTER_CLIENT_ID,
            "redirect_uri": self.KEYMASTER_REDIRECT_URI,
            "scope": self.KEYMASTER_SCOPES,
            "code_challenge_method": "S256",
            "code_challenge": challenge,
            "state": state,
        }
        return "https://accounts.spotify.com/authorize?" + urllib.parse.urlencode(params)

    def stream_exchange(self, redirect_url):
        """Finish the pairing from the pasted redirect URL. Returns (ok, message)."""
        import urllib.parse, requests
        pending = self._read_json(self.stream_pending_path)
        if not pending:
            return False, "No pairing in progress — request a new sign-in link."
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(redirect_url.strip()).query)
        if "error" in qs:
            return False, f"Spotify refused the authorization: {qs['error'][0]}"
        code = (qs.get("code") or [None])[0]
        if not code:
            return False, "No 'code' found in that URL."
        if (qs.get("state") or [None])[0] != pending.get("state"):
            return False, "State mismatch — request a new sign-in link and retry."
        try:
            resp = requests.post(self._TOKEN_URL, timeout=20, data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.KEYMASTER_REDIRECT_URI,
                "client_id": self.KEYMASTER_CLIENT_ID,
                "code_verifier": pending["verifier"],
            })
        except Exception as e:
            return False, f"Spotify unreachable: {e}"
        if resp.status_code != 200:
            return False, f"Token exchange failed ({resp.status_code}): {resp.text[:200]}"
        tok = resp.json()
        if "streaming" not in (tok.get("scope") or ""):
            return False, "Token granted without the 'streaming' scope — playback would still fail."
        tok["expires_at"] = int(time.time()) + int(tok.get("expires_in", 3600))
        # Stable id for this pairing. Not derived from the refresh_token: Spotify rotates
        # it on every refresh, which would make the identity (and so the credentials-cache
        # purge downstream) churn hourly.
        import secrets
        tok["pair_id"] = secrets.token_hex(6)
        self._write_json(self.stream_cache_path, tok)
        try:
            os.remove(self.stream_pending_path)
        except Exception:
            pass
        print(f"Spotify streaming identity paired (keymaster), id {self.stream_identity()}.")
        return True, "Streaming identity paired."

    def stream_token(self):
        """Valid keymaster access token for librespot, refreshed on demand.
        Returns None when no streaming identity is paired (callers fall back)."""
        import requests
        tok = self._read_json(self.stream_cache_path)
        if not tok or not tok.get("refresh_token"):
            return None
        if int(tok.get("expires_at", 0)) - 60 > time.time():
            return tok.get("access_token")
        # A network error (DNS hiccup, dropped packet) is not a verdict on the token:
        # retry a few times before giving up. A refusal from Spotify is not retried.
        resp = None
        for attempt in range(3):
            try:
                resp = requests.post(self._TOKEN_URL, timeout=8, data={
                    "grant_type": "refresh_token",
                    "refresh_token": tok["refresh_token"],
                    "client_id": self.KEYMASTER_CLIENT_ID,
                })
                break
            except Exception as e:
                print(f"stream token refresh error (try {attempt + 1}/3): {e}")
                if attempt < 2:
                    time.sleep(1.5)
        if resp is None:
            return None
        if resp.status_code != 200:
            print(f"stream token refresh failed ({resp.status_code}): {resp.text[:200]}")
            return None
        new = resp.json()
        # Spotify may omit refresh_token on refresh — keep the current one (librespot#1732).
        new.setdefault("refresh_token", tok["refresh_token"])
        new["expires_at"] = int(time.time()) + int(new.get("expires_in", 3600))
        if tok.get("pair_id"):
            new["pair_id"] = tok["pair_id"]
        self._write_json(self.stream_cache_path, new)
        return new.get("access_token")

    def stream_identity(self):
        """Short stable id of the paired streaming identity, or None. The mopidy
        backend keys its credentials-cache purge on this: the librespot blob is
        derived from the token, so a blob minted by the old client_id stays
        rejected by login5 until it is wiped. Stable across token refreshes —
        it only changes when the operator re-pairs."""
        import secrets
        tok = self._read_json(self.stream_cache_path)
        if not tok or not tok.get("refresh_token"):
            return None
        if not tok.get("pair_id"):  # cache written before pair_id existed
            tok["pair_id"] = secrets.token_hex(6)
            self._write_json(self.stream_cache_path, tok)
        return "km-" + tok["pair_id"]

    def stream_unpair(self):
        """Drop the streaming identity — playback falls back to the legacy token."""
        for path in (self.stream_cache_path, self.stream_pending_path):
            try:
                os.remove(path)
            except Exception:
                pass
