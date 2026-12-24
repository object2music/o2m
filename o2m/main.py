import logging, subprocess, os, re, spotipy, json, threading, requests, contextlib

from mopidyapi import MopidyAPI
from o2m_core import util
from o2m_core import virtualbox
from o2m_core import boxdirectives as bdir
from o2m_core import webmedia
from o2m_core import tvcast
from o2m_core import fillprogress
from o2m_core import spotifyauth
from o2m_core.o2mtomopidy import O2mToMopidy
from o2m_core.spotifyhandler import SpotifyHandler, SpotifyRateLimited
from time import sleep

from flask import Flask, request, session, redirect
from flask_session import Session
from flask_cors import CORS

# Which transport carries Mopidy's playback events. Read before anything else
# because it decides whether a websocket is opened at all.
#   'websocket'  the mopidyapi client below (historic)
#   'http'       pushed in-process by the Mopidy-O2M extension, to /api/event
_EVENT_SOURCE = (os.environ.get("O2M_EVENT_SOURCE") or "websocket").strip().lower()
_USE_WEBSOCKET = _EVENT_SOURCE == "websocket"

"""
    TODO :
        * Logs : séparer les logs par ensemble de fonctionnalités (database, websockets, spotify etc...)
        * Timestamps sur les boxs
    Pas très clean de mettre les fonction de callback aux évènements dans le main 
    Mais on a besoin de l'instance de mopidyApi et la fonction callback à besoin de l'instance o2mHandler pour lancer les recos...

    Piste : Ajouter encore une classe mère pour remplacer le main?
"""

START_BOLD = "\033[1m"
END_BOLD = "\033[0m"


def _install_resilient_ws_listener():
    """Harden mopidyapi's WSListener against fatal exceptions.

    The stock ``MopidyWSClient._websocket_runner`` only catches
    ``(ConnectionError, ConnectionClosed, OSError)``. A handshake ``EOFError``
    ("connection closed while reading HTTP status line") — seen when mopidy is
    briefly overloaded / restarting after a keepalive ping timeout — escapes the
    ``while True`` loop and kills the listener thread with no recovery. Once dead,
    no more ``track_playback_ended`` / ``track_playback_paused`` events arrive:
    podcasts stop resuming where they left off and stats stop being written,
    while HTTP/RPC (a separate path) keeps working — exactly the observed failure.

    Replace the runner with one that catches *any* exception and reconnects with a
    capped backoff. Event callbacks live on the client (``_event_callbacks``), so
    they survive reconnects untouched.
    """
    import asyncio, time as _time
    import websockets
    from mopidyapi.wsclient import MopidyWSClient

    def _resilient_websocket_runner(self, loop):
        async def packethandler(state):
            async with websockets.connect(self.ws_url) as ws:
                state['ok'] = True  # connected → reset backoff after this session
                while True:
                    msg = await ws.recv()
                    self._on_message(msg)

        base = getattr(self, 'reconnect_time', 0.5) or 0.5
        backoff = base
        while True:
            state = {'ok': False}
            try:
                loop.run_until_complete(packethandler(state))
            except Exception as e:
                try:
                    self.logger.warning(
                        f"Mopidy WS listener error, reconnecting in {backoff:.0f}s: {e}")
                except Exception:
                    pass
            _time.sleep(backoff)
            backoff = base if state['ok'] else min(backoff * 2, 30)

    MopidyWSClient._websocket_runner = _resilient_websocket_runner


# Only worth installing when a websocket is actually opened. Kept rather than
# deleted so O2M_EVENT_SOURCE=websocket stays a working rollback: without them
# that path is fragile on Mopidy 4 (see each function's docstring).
if _USE_WEBSOCKET:
    _install_resilient_ws_listener()


def _install_mopidy4_model_compat():
    """Teach mopidyapi to read Mopidy 4's model marker.

    Mopidy 3 tagged every serialised model with ``__model__``. Mopidy 4's models
    are pydantic, and the **websocket event stream** tags them ``model`` instead
    (the JSON-RPC path still emits ``__model__``, so only events are affected).
    mopidyapi's ``deserialize_mopidy`` only knows ``__model__``, so on Mopidy 4
    an event payload stays a plain dict and the listener dies on
    ``'dict' object has no attribute 'track'`` — no ``track_playback_ended``,
    therefore no stats and no dynamic refill, while HTTP/RPC keeps working. Same
    silent half-failure as the handshake bug above, different cause.

    Accept either marker. All three call sites are rebound, not just the module
    attribute: ``client`` and ``wsclient`` both do
    ``from .parsedata import deserialize_mopidy`` at import time, so patching
    ``parsedata`` alone would leave the event path on the old function.

    Harmless on Mopidy 3: nothing there emits a ``model`` key.
    """
    from collections import namedtuple
    from mopidyapi import client, parsedata, wsclient

    def deserialize(data):
        if isinstance(data, dict):
            # Only treat 'model' as a marker when it names a model (a string),
            # so an ordinary payload carrying a 'model' field is left alone.
            marker = None
            if "__model__" in data:
                marker = "__model__"
            elif isinstance(data.get("model"), str):
                marker = "model"
            if marker:
                fields = [k for k in data if k != marker]
                nt = namedtuple(str(data[marker]), fields)
                return nt(**{k: deserialize(data[k]) for k in fields})
            return {k: deserialize(v) for k, v in data.items()}
        if isinstance(data, list):
            return [deserialize(d) for d in data]
        # Pass anything else through. The stock version raised ValueError on
        # e.g. a float, which Mopidy 4 does send.
        return data

    parsedata.deserialize_mopidy = deserialize
    client.deserialize_mopidy = deserialize
    wsclient.deserialize_mopidy = deserialize


if _USE_WEBSOCKET:
    _install_mopidy4_model_compat()


# --- Playback event transport -------------------------------------------------
# Mopidy playback events reach us one of two ways:
#   'websocket'  the mopidyapi client below (historic, still the default)
#   'http'       pushed in-process by the Mopidy-O2M extension's frontend,
#                which POSTs to /api/event
# Exactly one is authoritative, so an event is never counted twice. The websocket
# transport is what the two compat shims above exist to prop up; switching to
# 'http' is what eventually retires them.
#
# Set with O2M_EVENT_SOURCE. Changing it needs only an o2m restart — no image
# rebuild — so the switch and the rollback are both cheap.
# Filled in where the handlers are defined, which sits inside the Spotify-config
# block: with no Spotify config there are no handlers at all, and /api/event
# reports that rather than pretending it dispatched. That gate is pre-existing
# behaviour, mirrored here deliberately rather than quietly widened.
_EVENT_HANDLERS = {}


if __name__ == "__main__":

#CONFS AND CONSTS

    #Launch Connectors and modules
    o2mConf = util.get_config_file("o2m.conf")  # o2m
    #mopidyConf = util.get_config_file("mopidy.conf")  # mopidy
    mopidyConf = ""
    def create_api():
        #FLASK INIT
        api = Flask(__name__)
        CORS(api)
        api.config['SECRET_KEY'] = os.urandom(64)
        api.config['SESSION_TYPE'] = 'filesystem'
        api.config['SESSION_FILE_DIR'] = './.flask_session/'
        Session(api)
        return api

    api=create_api()
    api.app_context().push()

    # Werkzeug's access log: a successful READ is not logged. The page polls
    # several endpoints every few seconds per open device (active_objects,
    # basic_boxes, dl, mood, track_status...), which buried everything else —
    # and a list of paths to silence fell behind every new poll. What is still
    # logged: writes (POST/PUT/DELETE), errors (4xx/5xx) and Werkzeug's own
    # startup lines. Doesn't affect the print()s in o2mtomopidy.py (track end,
    # stats, recos), which go straight to stdout.
    _QUIET_ACCESS_RE = re.compile(r'"(?:GET|HEAD|OPTIONS) [^"]*" [23]\d\d ')
    class _SilencePollingFilter(logging.Filter):
        def filter(self, record):
            return not _QUIET_ACCESS_RE.search(record.getMessage())
    logging.getLogger('werkzeug').addFilter(_SilencePollingFilter())

    # `mopidy` (and the background WS listener thread it starts) is built only
    # once: retrying used to recreate MopidyAPI() on every failed attempt below,
    # leaking one WS listener thread per retry with no way to stop the previous
    # one. On a 32-bit process this exhausts the ~2GB virtual address space
    # (thread stacks) within an hour of repeated failures, after which *all*
    # thread creation in the process fails ("can't start new thread"), silently
    # killing the Flask API despite systemd still reporting the service active.
    mopidy = None
    while True:
        strer = 1
        try:
            if mopidy is None:
                # use_websocket=False drops the listener thread AND the client's
                # on_event/add_callback attributes — hence the guarded
                # registration further down. With the extension pushing events
                # over HTTP there is nothing left for that socket to carry.
                mopidy = MopidyAPI(host=o2mConf["o2m"]["host_mopidy"],
                                   port=o2mConf["o2m"]["port_mopidy"],
                                   use_websocket=_USE_WEBSOCKET)
                print(f"Mopidy event transport: {_EVENT_SOURCE}"
                      f" (websocket {'open' if _USE_WEBSOCKET else 'not opened'})")
                # Fail loudly on an incomplete player rather than at the first
                # call on a code path nobody exercised. MopidyAPI satisfies the
                # port today; this is the guard for whatever replaces it.
                from o2m_core.player import check_conformance
                _missing = check_conformance(mopidy)
                if _missing:
                    print(f"WARNING: the player does not satisfy o2m_core's port, "
                          f"missing: {', '.join(_missing)}")
            o2mHandler = O2mToMopidy(mopidy, o2mConf, mopidyConf, logging)
            strer = 0
        except Exception as err_value:
            strer = 1
            print (err_value)

        if strer != 0:
            sleep(10)  # wait for 10 seconds before trying to fetch the data again
        else:
            break

    # Background cache warmup — runs after o2mHandler is ready, non-blocking
    def _background_warmup():
        sleep(5)  # let Flask start first
        try:
            dl = o2mHandler.discover_level if o2mHandler.discover_level is not None else 5
            o2mHandler.spotifyHandler.warmup_cache(discover_level=dl)
        except Exception as e:
            print(f"background warmup error: {e}")
        try:
            o2mHandler.auto_merge_duplicates()
        except Exception as e:
            print(f"auto_merge_duplicates error: {e}")
        try:
            o2mHandler.dbHandler.backfill_last_play_seq()
        except Exception as e:
            print(f"backfill_last_play_seq error: {e}")
        try:
            o2mHandler.dbHandler.retire_finished_bookmarks()
        except Exception as e:
            print(f"retire_finished_bookmarks error: {e}")
        try:
            o2mHandler.dbHandler.realign_track_moods()
        except Exception as e:
            print(f"realign_track_moods error: {e}")
        try:
            o2mHandler.dbHandler.sweep_box_images()
        except Exception as e:
            print(f"sweep_box_images error: {e}")
        try:
            o2mHandler.dbHandler.merge_rfshow_into_channels()
        except Exception as e:
            print(f"merge_rfshow_into_channels error: {e}")
        try:
            o2mHandler.warmup_radiofrance()
        except Exception as e:
            print(f"background warmup error (radiofrance): {e}")
        try:
            o2mHandler.warmup_podcast_catalogue()
        except Exception as e:
            print(f"background warmup error (podcast catalogue): {e}")

    threading.Thread(target=_background_warmup, daemon=True).start()

    # Periodic popularity recompute — keeps the time-varying terms (recency, and the
    # upcoming add-novelty term) fresh. Recomputes at most ~once a day (cheap), so a
    # long-running process doesn't drift; skips if a recent run already exists.
    def _popularity_scheduler():
        sleep(20)  # let startup settle
        while True:
            try:
                o2mHandler.dbHandler.recompute_popularity_if_stale(ttl_hours=24)
            except Exception as e:
                print(f"popularity scheduler error: {e}")
            sleep(3600)  # re-check hourly

    threading.Thread(target=_popularity_scheduler, daemon=True).start()

    # Library writes Spotify refused for quota (likes, saved albums, followed
    # artists — see /api/track_favorite) are replayed here.
    # Every 15 min is plenty: the pause after a 429 is an hour when Spotify names
    # no Retry-After, and set_track_saved returns at once while it lasts.
    def _pending_writes_flusher():
        sleep(60)
        while True:
            try:
                o2mHandler.spotifyHandler.flush_pending_writes()
            except Exception as e:
                print(f"pending writes flush error: {e}")
            sleep(900)

    threading.Thread(target=_pending_writes_flusher, daemon=True).start()

    # Snapcast output only: the last speaker leaving (a browser closed for good)
    # pauses the server. On a local output (a Pi) the page is only a remote and
    # losing it changes nothing, so the watcher is not started. See snapwatch.py.
    from o2m_core import snapwatch
    if snapwatch.snap_output_enabled(os.environ.get('AUDIO_OUTPUT')):
        _snap_rpc = os.environ.get('SNAPSERVER_RPC_URL', 'http://snapserver:1780/jsonrpc')
        threading.Thread(target=snapwatch.run, daemon=True, args=(
            _snap_rpc,
            lambda: o2mHandler.mopidyHandler.playback.get_state(),
            lambda: o2mHandler.mopidyHandler.playback.pause(),
        )).start()

    # Radio now-playing watcher (stream title for all radios + auto-save on FIP).
    try:
        o2mHandler.start_radio_watcher()
    except Exception as e:
        print(f"start_radio_watcher error: {e}")

#API DEF AND LISTENER (to be move in a dedicated part)
    #API BOX ACTION (mode : toogle, add, remove) AND SHOW
    def api_box_action(uid='',option_type='',mode='toogle'):
        # With the database out of reach, a tag is answered FROM THE DISK — the
        # uid is in the cache's box folder name, so no query is needed to know
        # what it names. This is the degraded mode pi1 and pi2 exist to have:
        # they read their base over the internet, so without this they hold
        # every byte and can play none of them. Asked before `get_box_by_uid`,
        # which not only queries but CREATES a row for a uid it does not find.
        if uid != '' and not o2mHandler.dbHandler.db_available():
            r = o2mHandler.play_from_cache(uid, mode)
            label = r.get('label') or uid
            return {
                'add': f"TAG added from the disk ({r.get('count')} file(s))",
                'remove': 'TAG removed',
                'empty': f"{label}: nothing playable on the disk",
                'refused': f"{label}: Mopidy refused the files",
                'unknown': 'no TAG on the disk',
            }.get(r.get('action'), 'No action')
        box = None
        if uid!='':
            box = o2mHandler.dbHandler.get_box_by_uid(uid)
        if option_type!='':
            box = o2mHandler.dbHandler.get_box_by_option_type(option_type)
        #print (f"ACTIVE TAGS : {o2mHandler.activeboxs}")
        if box is None:
            return "no TAG"
        # A box holding only `meta_all` is the ALL button as an object: putting it
        # down toggles ALL rather than the box (which would hold nothing of its
        # own, so taking it off again could never switch anything off). An
        # explicit remove leaves it alone — that is also what deleting the box
        # sends, and deleting a card must not silence the room.
        if mode in ('toogle', 'add') and bdir.is_all_trigger(box.data):
            r = o2mHandler.toggle_all('toggle' if mode == 'toogle' else 'on')
            return f"ALL {r.get('action')}"
        # A box holding only `tv:` lines casts a video to the TV instead of
        # filling the tracklist (o2m_core/tvcast.py). It never joins activeboxs:
        # it owns no track, and a deactivation sweep must not touch it.
        if tvcast.is_tv_box(box.data):
            with o2mHandler.trigger('box:' + box.uid) if mode == 'toogle' else contextlib.nullcontext(True) as go:
                if not go:
                    return "No action"
                return tvcast.box_action(box, mode, o2mConf,
                                         pause_music=lambda: o2mHandler.mopidyHandler.playback.pause(),
                                         on_play=_tv_play, on_bookmark=_tv_bookmark,
                                         resume=_tv_resume)

        # The decision (is it on?) and the action are taken under the same lock:
        # read outside it, two requests close together both saw "off" and both
        # added. A toggle repeated while the first is still running is dropped.
        with o2mHandler.trigger('box:' + box.uid) if mode == 'toogle' else contextlib.nullcontext(True) as go:
            if not go:
                return "No action"
            with o2mHandler._box_ops_lock(), o2mHandler.filling():
                return _box_action_decided(box, mode)

    def _tv_play(uri, name, length, position):
        """A video watched on the TV, as a play: Track row, counters, bookmark.
        Typed `tv`, which no pool reads; no stats_raw row, since the hourly
        habits (now:library) draw from it and would serve a cartoon's sound."""
        from types import SimpleNamespace
        from o2m_core.o2mmodels import Track
        done = tvcast.video_finished(length, position)
        # update_stat_track counts past 90% as finished; a film is finished at
        # its credits (video_finished). Hand it a position on the right side of
        # its rule, then put the real bookmark back: 0 once over, as a spoken
        # item's (finishing retires it).
        pos = length if done else (min(position, int(0.89 * length)) if length else position)
        track = SimpleNamespace(uri=uri, name=name, length=length, track_no=None)
        o2mHandler.update_stat_track(track, pos, 'tv', '')
        Track.update(read_position=0 if done else position).where(Track.uri == uri).execute()

    def _tv_bookmark(uri, name, length, position):
        """The position of the video playing on the TV, saved as it goes. Not a
        play: `interrupted` opens the row and moves its date without counting a
        read or a skip — and returns before it types the row or names it, which
        a video first seen here needs (the next _tv_play would do both)."""
        from types import SimpleNamespace
        from o2m_core.o2mmodels import Track
        track = SimpleNamespace(uri=uri, name=name, length=length, track_no=None)
        o2mHandler.update_stat_track(track, position, 'tv', '', interrupted=True)
        Track.update(read_position=position, option_type='tv').where(Track.uri == uri).execute()
        if name:
            Track.update(name=name[:512]).where(Track.uri == uri, Track.name.is_null()).execute()

    def _tv_resume(ids):
        """(video id, bookmark ms) of the unfinished video watched last among
        `ids`, within tvcast.RESUME_DAYS — older, it is no longer "the one we
        were watching". Under a minute in, it was a look, not a viewing."""
        import datetime
        from o2m_core.o2mmodels import Track
        # last_read_date is written in UTC
        since = (datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
                 - datetime.timedelta(days=tvcast.RESUME_DAYS))
        row = (Track.select(Track.uri, Track.read_position)
               .where(Track.uri.in_([tvcast.URI_PREFIX + i for i in ids]),
                      Track.read_position >= 60000,
                      Track.last_read_date >= since)
               .order_by(Track.last_read_date.desc()).first())
        return row and (row.uri[len(tvcast.URI_PREFIX):], row.read_position)

    def _box_action_decided(box, mode):
        #Active Toogle  Add     Remove
        #yes     Remove  Not     Remove
        #no      Add     Add     Not
        action = 'No'
        #PRESENT
        if box in o2mHandler.activeboxs:
            if mode == 'toogle' or mode == 'remove': action = 'remove'
        #ABSENT
        else:
            if mode == 'toogle' or mode == 'add': action = 'add'

        if action == 'remove':
            try:
                removedBox = next((x for x in o2mHandler.activeboxs if x.uid == box.uid), None)
                print(f"removed box {removedBox}")
                o2mHandler.deactivate_box(removedBox or box)
                return "TAG removed"
            except Exception as val_e:
                print(f"Erreur : {val_e}")
                return(val_e)

        if action == 'add':
            try:
                o2mHandler.activeboxs.append(box)  #adding box to list
                print(f"added box {box}")
                o2mHandler.note_box_activation()   # newest intent: outranks the dials
                o2mHandler.box_action(box)
                #box.add_count()  # Incrémente le compteur de contacts pour ce box
                return "TAG added"
            except Exception as val_e:
                print(f"Erreur : {val_e}")
                return(val_e)

        return "No action"

    # ─── Édition : auth par identité Spotify (proxy Iris public, TEMPORAIRE — migrer en HTTPS) ───
    import functools
    from itsdangerous import URLSafeTimedSerializer

    _EDIT_COOKIE = 'o2m_edit'
    _EDIT_MAX_AGE = 30 * 24 * 3600  # 30 jours

    def _edit_secret():
        """Secret de signature du cookie, auto-généré et persisté (pas de .env requis)."""
        # O2M_DATA_DIR: an installed package cannot be written to, and an upgrade
        # would take the secret away.
        path = os.path.join(os.environ.get('O2M_DATA_DIR')
                            or os.path.dirname(os.path.abspath(__file__)), '.edit_cookie_secret')
        try:
            with open(path) as f:
                s = f.read().strip()
            if s:
                return s
        except Exception:
            pass
        import secrets
        s = secrets.token_hex(32)
        try:
            with open(path, 'w') as f:
                f.write(s)
            os.chmod(path, 0o600)
        except Exception:
            pass
        return s

    _edit_serializer = URLSafeTimedSerializer(_edit_secret(), salt='o2m-edit')

    def _edit_allowlist():
        """IDs Spotify autorisés : O2M_EDIT_SPOTIFY_IDS (csv) + défaut SPOTIFY_USERNAME.
        Hors Docker les variables d'env n'existent pas → fallback sur o2m.conf [spotify] username."""
        sources = [os.environ.get('O2M_EDIT_SPOTIFY_IDS', ''),
                   os.environ.get('SPOTIFY_USERNAME', '')]
        try:
            sources.append(o2mConf.get('spotify', 'username', fallback=''))
        except Exception:
            pass
        ids = set()
        for src in sources:
            for part in src.replace(';', ',').split(','):
                p = part.strip().lower()
                if p:
                    ids.add(p)
        return ids

    def _spotify_me(access_token):
        """/v1/me for a raw access token → (me_dict, None) or (None, message).

        The message is meant to be READ: the 403 it most often carries says nothing
        about what to do, and the thing to do is not obvious."""
        if not access_token:
            return None, "No Spotify token on this instance."
        try:
            r = requests.get('https://api.spotify.com/v1/me',
                             headers={'Authorization': f'Bearer {access_token}'}, timeout=8)
        except Exception as e:
            return None, f"Spotify unreachable: {e}"
        if r.status_code == 403:
            return None, ("This Spotify account is not registered for O2M's Spotify "
                          "application. The application runs in Development Mode, where "
                          "every account has to be added by hand in the Spotify dashboard "
                          "(User Management) \u2014 until then Spotify refuses it on every "
                          "endpoint, not just this page. Either add the account there, or "
                          "sign in with one that is already registered.")
        if r.status_code != 200:
            return None, f"Spotify refused the account (HTTP {r.status_code})."
        return r.json(), None

    # Editing is unlocked by a Spotify sign-in, so an install with no Spotify could play
    # but never create a box. `edit_open = true` in o2m.conf (or O2M_EDIT_OPEN) leaves
    # editing to whoever reaches the page, as playing already is. Off unless asked for.
    _EDIT_OPEN = (os.environ.get('O2M_EDIT_OPEN') or o2mConf.get('o2m', 'edit_open', fallback='')
                  ).strip().lower() in ('1', 'true', 'yes')
    _EDIT_ANYONE = 'local'

    def _edit_current_user():
        anyone = _EDIT_ANYONE if _EDIT_OPEN else None
        tok = request.cookies.get(_EDIT_COOKIE)
        if not tok:
            return anyone
        try:
            return _edit_serializer.loads(tok, max_age=_EDIT_MAX_AGE).get('id')
        except Exception:
            return anyone

    def require_edit_auth(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            from flask import jsonify
            if _edit_current_user() is None:
                return jsonify({'error': 'edit_auth_required'}), 401
            return fn(*args, **kwargs)
        return wrapper

    @api.route('/api/edit_auth', methods=['POST'])
    def api_edit_auth():
        """Reçoit un access_token Spotify (obtenu via le proxy Iris), revérifie l'identité
        côté serveur via /v1/me, et pose un cookie signé si l'id est dans l'allowlist."""
        from flask import jsonify, make_response
        data = request.get_json(silent=True) or {}
        token = (data.get('access_token') or '').strip()
        if not token:
            return jsonify({'ok': False, 'error': 'access_token required'}), 400
        try:
            r = requests.get('https://api.spotify.com/v1/me',
                             headers={'Authorization': f'Bearer {token}'}, timeout=8)
        except Exception as e:
            return jsonify({'ok': False, 'error': f'spotify unreachable: {e}'}), 502
        if r.status_code != 200:
            return jsonify({'ok': False, 'error': 'invalid spotify token'}), 401
        me = r.json()
        uid = (me.get('id') or '').strip()
        name = me.get('display_name') or uid
        if uid.lower() not in _edit_allowlist():
            return jsonify({'ok': False, 'id': uid, 'display_name': name,
                            'reason': 'not_in_allowlist'}), 403
        resp = make_response(jsonify({'ok': True, 'id': uid, 'display_name': name}))
        resp.set_cookie(_EDIT_COOKIE, _edit_serializer.dumps({'id': uid}),
                        max_age=_EDIT_MAX_AGE, httponly=True, samesite='Lax')
        return resp

    @api.route('/api/edit_status')
    def api_edit_status():
        from flask import jsonify
        uid = _edit_current_user()
        return jsonify({'unlocked': uid is not None, 'id': uid})

    @api.route('/api/onboarding')
    def api_onboarding():
        """First-launch state for the welcome flow. `first_launch` is derived from the
        DB itself (no Spotify library ever synced) rather than a stored flag — this is
        per-DB, so an already-populated instance (incl. the o2m_0/o2m_1 shared prod DB)
        is never treated as fresh, and there's nothing to keep in sync."""
        from flask import jsonify, request
        from o2m_core.o2mmodels import Box, Playlist
        try:
            liked = o2mHandler.dbHandler.count_cached('liked')
            albums = o2mHandler.dbHandler.count_cached('albums')
            playlists = Playlist.select().count()
        except Exception:
            liked = albums = playlists = 0
        # Boxes are what a PERSON made; the library counts are what the server fetched by
        # itself. An instance wired to the house account caches a thousand liked tracks at
        # its first warmup, so the library test alone declared a brand-new instance
        # "populated" within minutes and the welcome flow closed before anyone was
        # welcomed — measured on o2m_5: 0 boxes, 1087 liked, no wizard, and no way to
        # reach the starter-box setup it is the only entry point to.
        # `mopidy_box` is o2m's own bookkeeping row (created the first time something plays
        # outside a box), never something a person made, hence INTERNAL_UIDS.
        # Seeds are excluded on top of that: a freshly provisioned instance arrives with ten
        # of them AND syncs its library within minutes, so counting either would have shut
        # the wizard mid-onboarding — a reload was enough to lose it. `onboarding/setup`
        # recognises the same foreign-playlist boxes (_ONBOARDING_FOREIGN) and is what
        # clears them, so the two tests read the instance the same way.
        # 'o2m_onboarding' is the marker row the setup writes to remember it ran (read as
        # `onboarding_done` below) — bookkeeping like mopidy_box, not a box anyone made.
        ignored = set(virtualbox.INTERNAL_UIDS) | set(_ONBOARDING_SEED_UIDS) | {'o2m_onboarding'}
        try:
            boxes = sum(1 for b in Box.select(Box.uid, Box.data)
                        if b.uid not in ignored
                        and not any(f in (b.data or '') for f in _ONBOARDING_FOREIGN)
                        and 'spotify:recommendation:seeds' not in (b.data or ''))
        except Exception:
            boxes = 0
        # Spotify OAuth redirect sanity: the configured SPOTIPY_REDIRECT_URI must point at the
        # host the user is actually on, or the login round-trip lands on another instance and
        # the "connect" step can never complete. We only DETECT + report (never edit secrets).
        host = (request.headers.get('X-Forwarded-Host') or request.host).split(':')[0]
        proto = 'https' if request.headers.get('X-Forwarded-Proto', '') == 'https' else request.scheme
        cfg_redirect = (os.getenv('SPOTIPY_REDIRECT_URI') or '').strip()
        cfg_host = cfg_redirect.split('://', 1)[-1].split('/', 1)[0].lower() if cfg_redirect else ''
        expected_redirect = f'{proto}://{host}/api/spotipy_init'
        # host-only comparison; a local 127.0.0.1 access is treated as unknown (not a mismatch)
        redirect_ok = bool(cfg_host) and (host.lower() in ('127.0.0.1', 'localhost') or cfg_host == host.lower())
        # A SECOND, independent question: the comparison above only asks whether the redirect
        # points at the host being browsed, so a redirect can match perfectly and still be one
        # Spotify will not register — which is what the sample config shipped for years
        # (`http://localhost:…`, refused because the loopback form needs the IP literal). This
        # endpoint reported redirect_ok=true on exactly that value while the login could never
        # complete. Shape only, and offline on purpose: the dashboard's allowlist cannot be read
        # from here. See o2m_core/spotifyauth.
        redirect_problem = spotifyauth.redirect_uri_problem(cfg_redirect)
        # Playback needs its OWN Spotify authorisation since 2026-08-10 (login5 refuses
        # tokens minted by a third-party client_id). Report it: an instance can otherwise
        # look perfectly connected and still be unable to play a single track.
        try:
            streaming_paired = bool(o2mHandler.spotifyHandler.stream_identity())
        except Exception:
            streaming_paired = False
        return jsonify({
            'first_launch': boxes == 0 or (liked == 0 and albums == 0 and playlists == 0),
            'onboarding_done': o2mHandler.dbHandler.box_exists('o2m_onboarding'),
            'spotify_connected': _edit_current_user() not in (None, _EDIT_ANYONE),
            'streaming_paired': streaming_paired,
            'counts': {'liked': liked, 'albums': albums, 'playlists': playlists, 'boxes': boxes},
            'redirect_ok': redirect_ok,
            'redirect_configured': cfg_redirect,
            'redirect_expected': expected_redirect,
            'redirect_problem': redirect_problem,
            'redirect_loopback': spotifyauth.suggested_loopback(),
        })

    # Seed boxes pointing to the ORIGINAL owner's playlists (foreign to a new user) +
    # the deprecated Spotify-recommendation seed box.
    _ONBOARDING_FOREIGN = (
        'spotify:playlist:4CAjrciXNfqiDdr757UwBx', 'spotify:playlist:0zM5DUb7FYRVvVjBg3ULp3',
        'spotify:playlist:4oXELBuV9B6QtxYwMdzsoE', 'spotify:playlist:2YndOajMlJlkj7x6WyevW6',
    )
    # The boxes `o2m/samples/mysql/dump.sql` seeds into a brand-new database. They are the
    # instance's factory content, not something a person made, and counting them as "this
    # instance is in use" closed the welcome flow on an instance nobody had touched yet —
    # the very case it exists for. Kept as uids because two of them (an auto box, an albums
    # box) carry perfectly generic data and cannot be told apart by their content.
    _ONBOARDING_SEED_UIDS = frozenset({
        'trash_demo', 'albums_spotify', '04AD43D2204B80', 'discover_demo', 'incoming_demo',
        'favorites_demo', '045340D2204B80', 'podcast_unfinished', 'recommandation_genre_demo',
    })
    # Generic starter boxes that work for any authenticated user (no foreign content).
    _ONBOARDING_EXAMPLES = [
        {'description': 'Auto',        'data': 'auto:library\ninfos:library', 'option_type': 'library', 'option_sort': 'smart'},
        {'description': 'Auto albums', 'data': 'albums:spotify',              'option_type': 'library', 'option_sort': 'asc'},
        {'description': 'New',         'data': 'newrecent:library\nnewnotcompleted:library', 'option_type': 'new_mopidy'},
        {'description': 'Podcasts',    'data': 'podcasts:unfinished',          'option_type': 'podcast'},
        {'description': 'Radio France Inter', 'data': 'tunein:station:s24875', 'option_type': 'library'},
    ]

    @api.route('/api/onboarding/setup', methods=['POST'])
    @require_edit_auth
    def api_onboarding_setup():
        """First-launch box setup (idempotent). Sanitizes the foreign-playlist seed
        boxes, creates the user's own writable playlists (Incoming/Trash) + wires the
        system boxes to them, and creates the generic starter boxes. Pass dry_run=1 to
        get the plan without side effects. A marker box makes it a no-op once done."""
        from flask import jsonify
        from o2m_core.o2mmodels import Box, Playlist
        data = request.get_json(silent=True) or {}
        dry = bool(data.get('dry_run'))
        db = o2mHandler.dbHandler

        if db.box_exists('o2m_onboarding') and not dry:
            return jsonify({'ok': True, 'skipped': 'already_done'})

        # 1. Sanitize: seed boxes pointing to foreign playlists / deprecated reco seeds.
        to_delete = [{'uid': b.uid, 'description': b.description} for b in Box.select()
                     if any(f in (b.data or '') for f in _ONBOARDING_FOREIGN)
                     or 'spotify:recommendation:seeds' in (b.data or '')]
        # 2. Writable playlists to create for the system boxes (skip if a same-name one exists).
        existing_pl = {(p.name or '').strip() for p in Playlist.select(Playlist.name)}
        want_pl = [('O2M Incoming', 'incoming'), ('O2M Trash', 'trash')]
        to_create_pl = [{'name': n, 'option_type': ot} for n, ot in want_pl if n not in existing_pl]
        # 3. Starter boxes to create (skip existing by description).
        have_boxes = {(b.description or '').strip() for b in Box.select(Box.description)}
        to_create_boxes = [ex for ex in _ONBOARDING_EXAMPLES if ex['description'] not in have_boxes]

        if dry:
            return jsonify({'dry_run': True, 'plan': {
                'delete': to_delete,
                'create_playlists': to_create_pl,
                'create_boxes': [b['description'] for b in to_create_boxes],
            }})

        result = {'deleted': [], 'playlists': [], 'boxes': [], 'errors': []}
        # --- execute: sanitize ---
        for b in to_delete:
            try:
                api_box_action(uid=b['uid'], mode='remove')
                db.delete_box(b['uid'])
                result['deleted'].append(b['uid'])
            except Exception as e:
                result['errors'].append(f"delete {b['uid']}: {e}")
        # --- create writable playlists + wire the system box of that option_type ---
        sp = getattr(o2mHandler.spotifyHandler, 'sp', None)
        username = getattr(o2mHandler, 'username', None)
        for pl in to_create_pl:
            try:
                uri = None
                if sp and username:
                    created = sp.user_playlist_create(username, pl['name'], public=False,
                                                       description='O2M — auto-managed')
                    uri = created.get('uri')
                if uri:
                    box = db.get_box_by_option_type(pl['option_type'])
                    if box is None:
                        box = db.new_box('o2m_' + pl['option_type'])
                        box.option_type = pl['option_type']; box.description = pl['name']; box.favorite = 0
                    box.data = uri
                    box.save()
                    result['playlists'].append({'name': pl['name'], 'uri': uri, 'box': box.uid})
            except Exception as e:
                result['errors'].append(f"playlist {pl['name']}: {e}")
        # --- create starter boxes ---
        import secrets
        for ex in to_create_boxes:
            try:
                uid = secrets.token_hex(8)
                while db.box_exists(uid):
                    uid = secrets.token_hex(8)
                box = db.new_box(uid)
                _apply_box_fields(box, ex)
                box.favorite = 1
                box.save()
                result['boxes'].append(ex['description'])
            except Exception as e:
                result['errors'].append(f"box {ex['description']}: {e}")
        # --- mark done (marker box, ignored by selection) ---
        try:
            m = db.new_box('o2m_onboarding')
            m.description = 'onboarding'; m.option_type = 'hidden'; m.data = 'done'; m.favorite = 0; m.public = 0
            m.save()
        except Exception as e:
            result['errors'].append(f"marker: {e}")
        return jsonify({'ok': True, **result})

    @api.route('/api/edit_logout', methods=['POST'])
    def api_edit_logout():
        from flask import jsonify, make_response
        resp = make_response(jsonify({'ok': True}))
        resp.delete_cookie(_EDIT_COOKIE)
        return resp

    @api.route('/api/box')
    def api_box():
        uid = request.args.get('uid')
        mode = request.args.get('mode')
        option_type = request.args.get('option_type')
        if uid==None: uid=''
        if option_type==None: option_type=''
        if mode==None: mode='toogle'
        return api_box_action(uid,option_type,mode)

    #Return list of favorite boxes
    @api.route('/api/box_favorites')
    def api_box_favorites():
        # ?all=1: every box, not only the pinned ones (the box editor's Browse).
        boxes = (o2mHandler.dbHandler.get_boxes_all() if request.args.get('all')
                 else o2mHandler.dbHandler.get_boxes_pinned())
        # `kind`: what the box IS, in the actuators' words — auto, library,
        # podcast, info, radio — read by the same classification as the Basic
        # view, so the mosaic's generated cover and the actuators cannot
        # disagree about a box. Anything not auto/podcast/info/radio (a playlist,
        # a cascade of them) is library.
        kinds = {'music': 'auto', 'podcast': 'podcast', 'info': 'info', 'radio': 'radio'}
        for b in boxes:
            try:
                b['kind'] = kinds.get(o2mHandler._box_category(b.get('data'), b.get('option_type')), 'library')
            except Exception:
                b['kind'] = 'library'
        return (boxes)

    # ── Activating an OBJECT (album, artist) the way a box is activated ──
    # Deliberately NOT /api/box: that route is uid-keyed, and get_box_by_uid opens
    # a row for any uid it does not know — one tap on a mosaic tile would leave a
    # junk box behind. The decision and the virtual Box live in
    # o2m_core/virtualbox.py; these two are the wire.

    @api.route('/api/object_toggle')
    def api_object_toggle():
        from flask import jsonify
        uri  = (request.args.get('uri') or '').strip()
        mode = (request.args.get('mode') or 'toogle').strip()
        # The caller passes the name it already has on screen, so the fill does not
        # have to look up what the mosaic just displayed.
        name = (request.args.get('name') or '').strip()
        try:
            # Same guards as /api/box: one lock around the decision and the fill,
            # and a toggle repeated while the first runs is dropped.
            with o2mHandler.trigger('obj:' + uri) if mode == 'toogle' else contextlib.nullcontext(True) as go:
                if not go:
                    return jsonify({'ok': True, 'uri': uri, 'action': 'none',
                                    'active': virtualbox.find_active(o2mHandler, uri) is not None,
                                    'kind': virtualbox.kind_of(uri)})
                with o2mHandler._box_ops_lock(), o2mHandler.filling():
                    # A channel says whether it is filed as podcast or news.
                    r = virtualbox.toggle(o2mHandler, uri, mode=mode, name=name,
                                          option_type=(request.args.get('type') or '').strip() or None)
            return jsonify(r), (200 if r.get('ok') else 400)
        except Exception as e:
            # Logged, not only returned: a 500 here once left 29 orphan tracks and
            # the access log was the only trace of it.
            import traceback; traceback.print_exc()
            return jsonify({'ok': False, 'error': str(e), 'uri': uri}), 500

    @api.route('/api/active_objects')
    def api_active_objects():
        """What is lit in the Boxes column, in ONE call: the active objects
        (`items`) and the uids of the active stored boxes (`boxes`). A mosaic
        holds hundreds of tiles and each asking for its own state — as the boxes
        LIST does, one request per box — would be hundreds of requests per
        refresh."""
        from flask import jsonify
        try:
            # `busy`: a fill is running, whoever started it — the page holds its
            # dials while it is true, which it cannot know from its own requests.
            boxes = virtualbox.active_box_uids(o2mHandler)
            box_info = virtualbox.active_box_info(o2mHandler)
            # A TV box lights like a box though it holds no track (tvcast.py);
            # `tv` is what the TV plays, drawn above the tracklist.
            tv_boxes = tvcast.active_boxes()
            boxes += [u for u in tv_boxes if u not in boxes]
            box_info.update(tv_boxes)
            try:
                tv = tvcast.status()
            except Exception:
                tv = None
            return jsonify({'items': virtualbox.active_objects(o2mHandler),
                            'boxes': boxes,
                            # their names and pictures, for a view that lists no boxes
                            'box_info': box_info,
                            # boxes an active cascade included: counted apart
                            'included': o2mHandler.included_box_uids(),
                            'tv': tv,
                            'busy': o2mHandler.is_filling()})
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @api.route('/api/fill_progress')
    def api_fill_progress():
        """What the running fill is doing (o2m_core/fillprogress.py): memory only,
        neither the database nor Mopidy, so it answers during the fill."""
        from flask import jsonify
        return jsonify(o2mHandler.progress.snapshot())

    @api.route('/api/queue_stats')
    def api_queue_stats():
        """What the queue is made of, one row per entry: status, source, last play,
        popularity, length. Read by the page's dashboard."""
        from flask import jsonify
        import datetime
        try:
            return jsonify(fillprogress.queue_rows(o2mHandler, datetime.datetime.utcnow()))
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @api.route('/api/tv_next', methods=['POST'])
    def api_tv_next():
        """Next video of the playlist on the TV (tvcast.py). Stopping is the
        box's own remove, like taking the tag off."""
        from flask import jsonify
        try:
            return jsonify({'ok': tvcast.next_video()})
        except Exception as e:
            return jsonify({'ok': False, 'error': str(e)}), 500

    #Return a single box's data without triggering playback (used by spotdl cache service)
    @api.route('/api/newrecent')
    def api_newrecent():
        """Return unplayed recently-cached tracks for inspection/testing."""
        limit = int(request.args.get('limit', 20))
        days = int(request.args.get('days', 60))
        uris = o2mHandler.dbHandler.get_uris_newrecent(limit=limit, days=days)
        return json.dumps({'count': len(uris), 'days': days, 'uris': uris})

    @api.route('/api/search')
    def api_search():
        """Content search — the DB cache first (tracks/artists/albums/podcast
        episodes/info episodes/radio stations), plus a live Spotify search for
        music (tagged separately so the UI can show cache vs live results)."""
        from flask import jsonify
        q = (request.args.get('q') or '').strip()
        if len(q) < 2:
            return jsonify({'error': 'query too short'}), 400
        try:
            limit = max(1, min(int(request.args.get('limit') or 15), 50))
        except Exception:
            limit = 15
        try:
            offset = max(0, int(request.args.get('offset') or 0))
        except Exception:
            offset = 0
        # offset > 0 = "load more": only the DB-backed buckets can be paged, so the
        # keyless directories / Spotify / live RF halves are skipped instead of being
        # re-queried for rows the client already has.
        first_page = offset == 0
        try:
            results = o2mHandler.dbHandler.search_local(q, limit=limit, offset=offset)
        except Exception as e:
            return jsonify({'error': str(e)}), 500
        results['limit'], results['offset'] = limit, offset
        try:
            results['radios'] = o2mHandler.search_radio_stations(q) if first_page else []
        except Exception as e:
            results['radios'] = []
        # Podcast channels: the ones already referenced in boxes first, then the
        # external directory. Without the directory half, searching a podcast the
        # user doesn't own yet returns nothing — the cache only knows what has
        # already been added, which is empty on a fresh install.
        try:
            results['podcast_channels'] = o2mHandler.search_podcast_channels(q) if first_page else []
        except Exception as e:
            results['podcast_channels'] = []
        # Radio France show catalogue: the keyless directories barely index Radio
        # France (fyyd knows a single France Culture podcast), so without this an RF
        # show could not be found before it had ever been played.
        try:
            seen = {c.get('uri') for c in results['podcast_channels']}
            results['podcast_channels'] += [c for c in o2mHandler.search_rf_shows(
                q, limit=limit, offset=offset) if c.get('uri') not in seen]
        except Exception as e:
            pass
        try:
            from o2m_core import directory
            seen = {c.get('uri') for c in results['podcast_channels']}
            if first_page:
                results['podcast_channels'] += [c for c in directory.search_podcasts(q, timeout=6)
                                                if c.get('uri') not in seen]
        except Exception as e:
            pass
        # A pasted radiofrance.fr page (show OR episode) resolves to the show plus
        # its recent episodes, so it can be played or added to a box directly.
        try:
            from o2m_core import radiofrance as _rf
            if first_page and _rf.is_rf_url(q):
                hit = o2mHandler.rf_resolve_url(q)
                if hit:
                    if hit.get('show'):
                        seen = {c.get('uri') for c in results['podcast_channels']}
                        if hit['show'].get('uri') not in seen:
                            results['podcast_channels'].insert(0, hit['show'])
                    results['podcasts'] = (hit.get('episodes') or []) + (results.get('podcasts') or [])
        except Exception as e:
            pass
        # Any other pasted page: read it and show what it holds. Same gesture as
        # the radiofrance.fr block above, generalised — a page announces nothing
        # about itself, so the only way to answer "what is in there" is to look.
        # Kept last and guarded by first_page: it is one live http fetch.
        try:
            from o2m_core import webmedia
            from o2m_core import radiofrance as _rfm
            if first_page and webmedia.is_page_url(q) and not _rfm.is_rf_url(q):
                found = webmedia.find_media(q, limit=10, timeout=8)
                if found.get('items'):
                    page = {'uri': webmedia.as_uri(q), 'name': found.get('title') or q,
                            'sub': f"{len(found['items'])} media on this page",
                            'source': 'web', 'kind': 'web'}
                    results['podcast_channels'] = [page] + (results.get('podcast_channels') or [])
                    results['podcasts'] = [
                        {'uri': it['uri'], 'name': it.get('name') or it['uri'], 'source': 'web'}
                        for it in found['items']] + (results.get('podcasts') or [])
                elif found.get('reason'):
                    # Say WHY. 'challenge' means the site refused an automated
                    # reader — nothing the user types differently will help, and
                    # silence here reads as "there is nothing on that page".
                    results['web_page'] = {'url': q, 'reason': found['reason'],
                                           'message': found.get('error') or ''}
        except Exception as e:
            print(f"api_search(web {q}): {e}")
        try:
            results['spotify'] = (o2mHandler.spotifyHandler.search_music(q) if first_page
                                  else {'tracks': [], 'artists': [], 'albums': [], 'playlists': []})
        except Exception as e:
            results['spotify'] = {'tracks': [], 'artists': [], 'albums': [], 'playlists': []}
        results['has_more'] = any(
            len(results.get(k) or []) >= limit
            for k in ('tracks', 'artists', 'albums', 'playlists', 'podcasts', 'info', 'boxes'))
        return jsonify(results)

    @api.route('/api/rf_subjects')
    def api_rf_subjects():
        """Radio France themes/tags — the picker behind a 'rf:sujet:' box line."""
        from flask import jsonify
        kind = (request.args.get('kind') or '').strip() or None
        q = (request.args.get('q') or '').strip()
        # Browsing walks the THEME tree (12 roots / 89 / 242). Tags have no path,
        # so they cannot be placed in it — they stay reachable through the filter,
        # which searches both kinds.
        if not q:
            parent = (request.args.get('parent') or '').strip()
            try:
                kids = o2mHandler.dbHandler.list_rf_theme_children(parent)
                cur = o2mHandler.dbHandler.get_rf_taxonomy_by_path(parent) if parent else None
            except Exception as e:
                return jsonify({'items': [], 'error': str(e)})
            return jsonify({
                'tree': True,
                'current': ({'name': cur['title'], 'uri': 'rf:sujet:' + cur['title'],
                             'path': cur['path']} if cur else None),
                'parent_of_current': ('/'.join(parent.split('/')[:-1]) if parent else None),
                'items': [{'name': k['title'], 'uri': 'rf:sujet:' + k['title'],
                           'path': k['path'], 'has_children': k['has_children'],
                           'sub': 'theme', 'image': '', 'source': 'radiofrance'}
                          for k in kids]})
        try:
            rows = o2mHandler.dbHandler.list_rf_taxonomies(kind=kind, query=q, limit=300)
        except Exception as e:
            return jsonify({'items': [], 'error': str(e)})
        return jsonify({'items': [{'name': r['title'], 'uri': 'rf:sujet:' + r['title'],
                                   'sub': (r['kind'] or '').lower(), 'image': '',
                                   'source': 'radiofrance'} for r in rows]})

    @api.route('/api/rf_show')
    def api_rf_show():
        """Episodes of one RF show. Needed because the UI browses channels through
        mopidy's library, which cannot resolve an 'rf:show:' line."""
        from flask import jsonify
        url = (request.args.get('url') or '').strip()
        if url.startswith('rf:show:'):
            url = url[len('rf:show:'):]
        if not url:
            return jsonify({'name': '', 'episodes': []})
        try:
            from o2m_core import radiofrance as _rf
            from o2m_core.o2mmodels import Track
            show = _rf.show_by_url(o2mHandler._rf_api_key, url)
            name = (show or {}).get('name', '')
            eps = _rf.episodes_of_show(o2mHandler._rf_api_key, url, first=30)
            episodes = [{'uri': e['uri'], 'name': e['name'],
                         'length': e.get('length'), 'artist': e.get('sub', '')}
                        for e in eps]
            if not episodes:
                # The API can list a show with no audio for any of it (Recto-Verso);
                # its feed has them — the same fallback the box line uses.
                feed = o2mHandler._rf_feed_for_show(url)
                refs = o2mHandler.get_podcast_from_url(feed) if feed else []
                lengths = {t.uri: t.duration_ms for t in
                           Track.select(Track.uri, Track.duration_ms)
                           .where(Track.uri.in_([r.uri for r in refs] or ['']))}
                episodes = [{'uri': r.uri, 'name': r.name or '',
                             'length': lengths.get(r.uri), 'artist': name}
                            for r in refs]
            return jsonify({'name': name, 'image': '', 'episodes': episodes})
        except Exception as e:
            return jsonify({'name': '', 'episodes': [], 'error': str(e)})

    @api.route('/api/youtube_channel')
    def api_youtube_channel():
        """A YouTube channel address -> the box line that plays its uploads.
        The box editor asks, because only the channel page knows the id behind
        an @handle and a browser cannot read that page itself (CORS)."""
        from flask import jsonify
        from o2m_core import webmedia
        return jsonify(webmedia.youtube_channel(request.args.get('url', '')))

    @api.route('/api/warmup_podcasts')
    def api_warmup_podcasts():
        """Manual trigger for the podcast catalogue refresh."""
        threading.Thread(target=o2mHandler.warmup_podcast_catalogue, daemon=True).start()
        return ("warmup_podcasts started")

    @api.route('/api/warmup_rf')
    def api_warmup_rf():
        """Manual trigger for the Radio France catalogue warmup."""
        threading.Thread(target=lambda: o2mHandler.warmup_radiofrance(force=True),
                         daemon=True).start()
        return ("warmup_rf started")

    @api.route('/api/podcast_channels')
    def api_podcast_channels():
        """All referenced podcast channels (browse list for the content picker)."""
        from flask import jsonify
        try:
            return jsonify(o2mHandler.list_podcast_channels())
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @api.route('/api/youtube_channels')
    def api_youtube_channels():
        """Every YouTube channel named in a box (Browse: "YouTube channels in your boxes")."""
        from flask import jsonify
        try:
            return jsonify(o2mHandler.list_youtube_channels())
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @api.route('/api/radio_stations')
    def api_radio_stations():
        """Every radio stream named in a box (the Browse view's "Your radios")."""
        from flask import jsonify
        try:
            return jsonify(o2mHandler.list_radio_stations())
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @api.route('/api/channel_settings')
    def api_channel_settings():
        """A source's own settings, in seconds. ?uri= is a channel (podcast+<feed>,
        rf:show:<page>, web:<page>) or one of its episodes → `ad_skip_s`, the
        pre-roll skipped on a fresh start; or a radio stream → `play_limit_s`,
        how long it plays before the next track (0 = until stopped). `radio`
        says which of the two applies; one endpoint and one field in the page
        serve both, since they are the same gesture at either end of a play.
        Both also answer `volume_boost_pct`: how much louder, in %, it plays
        (raised on start, lowered back on end)."""
        from flask import jsonify
        uri = (request.args.get('uri') or '').strip()
        if not uri:
            return jsonify({'error': 'uri required'}), 400
        db = o2mHandler.dbHandler
        if o2mHandler.is_radio_uri(uri):
            return jsonify({'uri': uri, 'radio': True, 'known': True,
                            'play_limit_s': db.get_play_limit(uri),
                            'volume_boost_pct': db.get_radio_volume_boost(uri)})
        return jsonify({'uri': uri, 'radio': False, 'ad_skip_s': db.get_channel_ad_skip(uri),
                        'volume_boost_pct': db.get_channel_setting(uri, 'volume_boost_pct'),
                        'known': bool(db._channels_for(uri))})

    @api.route('/api/channel_settings', methods=['POST'])
    @require_edit_auth
    def api_channel_settings_set():
        """{uri, ad_skip_s, name?} — stores the pre-roll skip on the channel
        (0 clears it). Applies from the next fresh start of one of its episodes.
        {uri, play_limit_s} for a radio — applies from its next start.
        {uri, volume_boost_pct, name?} for either — applies from the next start."""
        from flask import jsonify
        data = request.get_json(silent=True) or {}
        uri = (data.get('uri') or '').strip()
        if 'volume_boost_pct' in data:
            try:
                pct = int(data.get('volume_boost_pct') or 0)
            except (TypeError, ValueError):
                return jsonify({'error': 'volume_boost_pct must be a number'}), 400
            if not uri or pct < 0 or pct > 300:
                return jsonify({'error': 'uri and 0 <= volume_boost_pct <= 300 required'}), 400
            db = o2mHandler.dbHandler
            try:
                if o2mHandler.is_radio_uri(uri):
                    db.set_radio_volume_boost(uri, pct)
                    return jsonify({'ok': True, 'uri': uri, 'volume_boost_pct': pct})
                ids = db.set_channel_setting(uri, 'volume_boost_pct', pct,
                                             title=data.get('name') or '')
            except Exception as e:
                return jsonify({'error': str(e)}), 500
            if not ids:
                return jsonify({'error': 'unknown channel'}), 404
            return jsonify({'ok': True, 'uri': uri, 'volume_boost_pct': pct, 'channels': ids})
        if 'play_limit_s' in data:
            try:
                secs = int(data.get('play_limit_s') or 0)
            except (TypeError, ValueError):
                return jsonify({'error': 'play_limit_s must be a number of seconds'}), 400
            if not uri or secs < 0 or secs > 86400:
                return jsonify({'error': 'uri and 0 <= play_limit_s <= 86400 required'}), 400
            if not o2mHandler.is_radio_uri(uri):
                return jsonify({'error': 'not a radio stream'}), 400
            try:
                o2mHandler.dbHandler.set_play_limit(uri, secs)
            except Exception as e:
                return jsonify({'error': str(e)}), 500
            return jsonify({'ok': True, 'uri': uri, 'play_limit_s': secs})
        try:
            secs = int(data.get('ad_skip_s') or 0)
        except (TypeError, ValueError):
            return jsonify({'error': 'ad_skip_s must be a number of seconds'}), 400
        if not uri or secs < 0 or secs > 600:
            return jsonify({'error': 'uri and 0 <= ad_skip_s <= 600 required'}), 400
        try:
            ids = o2mHandler.dbHandler.set_channel_ad_skip(uri, secs, title=data.get('name') or '')
        except Exception as e:
            return jsonify({'error': str(e)}), 500
        if not ids:
            return jsonify({'error': 'unknown channel'}), 404
        return jsonify({'ok': True, 'uri': uri, 'ad_skip_s': secs, 'channels': ids})

    @api.route('/api/directory')
    def api_directory():
        """External content directories for the box wizard — the local cache is
        empty on a fresh install, so podcast/radio content has to be discovered
        outside the DB. kind=podcast|radio; with q= it searches, without it
        browses (podcast: top charts of ?genre=, radio: top stations of the
        country). Items are ready-to-use box data lines."""
        from flask import jsonify
        from o2m_core import directory
        kind = (request.args.get('kind') or '').strip()
        q = (request.args.get('q') or '').strip()
        country = (request.args.get('country') or '').strip() or None
        try:
            if kind == 'podcast':
                if q:
                    return jsonify({'items': directory.search_podcasts(q), 'mode': 'search'})
                genre = (request.args.get('genre') or '').strip() or None
                return jsonify({'items': directory.top_podcasts(genre, country), 'mode': 'top'})
            if kind == 'radio':
                if q:
                    return jsonify({'items': directory.search_radios(q), 'mode': 'search'})
                return jsonify({'items': directory.top_radios(country), 'mode': 'top'})
            return jsonify({'error': 'unknown kind'}), 400
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @api.route('/api/library_browse')
    def api_library_browse():
        """Cached library listings, for the box-content browser and the Browse modal:
        kind=playlists|albums|artists|favorites|podfavorites|podrecent. Rows are
        ready to use (uri/name/sub/image). Empty when the Spotify cache hasn't been
        warmed up yet.

        The favourites kinds and podrecent page (limit/offset + has_more): there are
        ~1,100 favourites and thousands of listened episodes, past what one list
        should hand over at once."""
        from flask import jsonify
        kind = (request.args.get('kind') or '').strip()
        db = o2mHandler.dbHandler
        try:
            # 500, not 200: the Full view's mosaic asks for the whole album or
            # artist library in one request, because its filter field has to
            # search what is not on screen to be worth anything.
            limit = max(1, min(int(request.args.get('limit') or 50), 500))
        except Exception:
            limit = 50
        try:
            offset = max(0, int(request.args.get('offset') or 0))
        except Exception:
            offset = 0
        try:
            if kind in ('favorites', 'podfavorites'):
                rows, more = db.get_favorite_rows(spoken=(kind == 'podfavorites'),
                                                  limit=limit, offset=offset)
                return jsonify({'items': rows, 'has_more': more,
                                'limit': limit, 'offset': offset})
            if kind == 'podrecent':
                rows, more = db.get_recent_episode_rows(limit=limit, offset=offset)
                return jsonify({'items': rows, 'has_more': more,
                                'limit': limit, 'offset': offset})
            if kind in ('albums', 'artists'):
                # Paged like the favourites above: the Full view's mosaic asks for
                # the whole library at once (248 albums here), which is past what
                # the 50-row default was sized for.
                rows, more = (db.get_saved_albums(limit=limit, offset=offset) if kind == 'albums'
                              else db.get_followed_artists(limit=limit, offset=offset))
                return jsonify({'items': rows, 'has_more': more,
                                'limit': limit, 'offset': offset})
            if kind == 'channels':
                # Every channel the boxes name — podcast feeds, Radio France
                # shows, YouTube channels — as the mosaic's fifth shelf. Read
                # from the channel table's box index, which is brought up to
                # date first when a box changed (sync_box_channels).
                rows = o2mHandler.list_channel_objects()
                return jsonify({'items': rows[offset:offset + limit],
                                'has_more': offset + limit < len(rows),
                                'limit': limit, 'offset': offset})
            if kind == 'tags':
                # The tags worth putting on, as the mosaic's fourth shelf. The
                # aggregate costs ~0.4 s and moves only when enrichment adds
                # artists' genres, so it is memoised for ten minutes rather than
                # recounted on every view switch. A tag's "uri" is the box line
                # that plays it — which is what virtualbox activates.
                memo = getattr(api_library_browse, '_tags', None)
                import time as _time
                if not memo or _time.time() - memo[0] > 600:
                    memo = (_time.time(), db.get_top_tags())
                    api_library_browse._tags = memo
                tags = memo[1]
                rows = [{'uri': 'tag:' + t['name'], 'name': t['name'],
                         'sub': f"{t['count']} tracks", 'image': ''}
                        for t in tags[offset:offset + limit]]
                return jsonify({'items': rows, 'has_more': offset + limit < len(tags),
                                'limit': limit, 'offset': offset})
            if kind == 'playlists':
                rows = [{'uri': p['uri'], 'name': p['name'], 'sub': '', 'image': ''}
                        for p in db.get_playlists_for_select(owner_id=getattr(o2mHandler, 'username', None))]
            else:
                return jsonify({'error': 'unknown kind'}), 400
            return jsonify({'items': rows})
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @api.route('/api/podcast_episodes')
    def api_podcast_episodes():
        """Episodes of one feed, for the podcast view.

        Not mopidy's browse: a backend is only registered as browsable when it has a
        root directory, and mopidy-podcast's is None unless `browse_root` is set —
        which it is not here, so core._browse returned [] before ever reaching the
        provider. O2M parses feeds itself anyway (get_podcast_from_url), and the
        catalogue already holds the episodes of every box-referenced feed, so this
        answers from the DB first and only falls back to the network.
        """
        from flask import jsonify
        uri = (request.args.get('uri') or '').strip()
        if not uri:
            return jsonify({'error': 'uri required'}), 400
        try:
            limit = max(1, min(int(request.args.get('limit') or 50), 200))
        except Exception:
            limit = 50
        try:
            offset = max(0, int(request.args.get('offset') or 0))
        except Exception:
            offset = 0
        db = o2mHandler.dbHandler
        live_names = {}
        feed = db.podcast_uri_remove_max_results(uri)
        channel = feed.split('+', 1)[1] if feed.startswith('podcast+') else feed
        source = channel
        if channel.startswith('rf:show:'):
            # A Radio France show: its episodes are filed under the show page, and
            # what can be read live is the feed discovered from that page.
            channel = channel[len('rf:show:'):]
            source = o2mHandler._rf_feed_for_show(channel)
        try:
            uris = db.get_episodes_by_channel(channel, limit=limit + offset + 1)
            # A thin catalogue is not an answer, it is a fragment. The fallback used
            # to fire only on ZERO rows, so a channel the cache happens to hold two
            # episodes of showed two — measured here: 20 channels hold exactly one
            # episode, 27 hold two, 11 hold three, while their feeds hold dozens.
            # Fewer rows than the page asked for means the cache cannot be the whole
            # channel, so the feed is read and the two are merged: the feed's own
            # order is the spine (it is the authority on what the channel holds
            # now), and the catalogued episodes it no longer lists — older ones,
            # possibly started — are kept after it rather than lost.
            # Asked for every page, not the first alone: page 2 of a merged list is
            # only right if the same merge made it — hence 50, the page's first
            # page, whatever size the later ones are asked in.
            total = db.count_episodes_by_channel(channel)
            if total < (limit if offset == 0 else min(limit, 50)) and source:
                try:
                    shows = o2mHandler.get_podcast_from_url(source) or []
                    live = [u for u in (getattr(r, 'uri', None) for r in shows) if u]
                    # An episode the catalogue has never seen has no Track row to
                    # read a name from, and the guid tail is a uuid — the feed's own
                    # title is the only one there is.
                    live_names = {getattr(r, 'uri', None): getattr(r, 'name', None)
                                  for r in shows if getattr(r, 'uri', None)}
                except Exception as e:
                    print(f"podcast_episodes(live {channel}): {e}")
                    live = []
                if live:
                    # Not by uri: the same episode reaches us spelled two ways —
                    # Radio France appends a '?stationId=1' to the enclosure in the
                    # feed while the catalogue holds the bare url, and merging on the
                    # uri printed that episode twice. The media FILE is the identity.
                    # When both spellings exist the catalogued one is kept: it is the
                    # one carrying the resume position and the play history.
                    def _ep_key(u):
                        guid = u.split('#', 1)[1] if '#' in u else u
                        return guid.split('?', 1)[0]
                    cached_by_key = {_ep_key(u): u for u in uris}
                    merged, seen = [], set()
                    for u in live + uris:
                        k = _ep_key(u)
                        if k in seen:
                            continue
                        seen.add(k)
                        merged.append(cached_by_key.get(k, u))
                    uris = merged
                    total = len(uris)
            more = len(uris) > offset + limit
            rows = []
            for u in uris[offset:offset + limit]:
                t = db.get_stat_by_uri(u)
                rows.append({'uri': u,
                             'name': (getattr(t, 'name', None) or live_names.get(u)
                                      or u.split('#')[-1])[:200],
                             'sub': (getattr(t, 'published_at', None) or ''),
                             'image': ''})
            return jsonify({'items': rows, 'has_more': more, 'total': total,
                            'limit': limit, 'offset': offset})
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @api.route('/api/lyrics')
    def api_lyrics():
        """?uri=&name=&artist=&album=&duration_ms= → the song's lyrics, synced when
        LRCLIB has them (o2m_core/lyrics.py). The page sends what it already shows,
        so nothing is looked up here but the lyrics; `uri` keys the cache (its
        canonical form: a downloaded track is the same song). Music only."""
        from flask import jsonify
        from o2m_core import lyrics
        a = request.args
        uri = o2mHandler.get_spotify_uri((a.get('uri') or '').strip())
        if not uri or o2mHandler._is_spoken_uri(uri) or o2mHandler.is_radio_uri(uri):
            return jsonify({'uri': uri, 'found': False})
        try:
            dur = int(a.get('duration_ms') or 0)
        except ValueError:
            dur = 0
        try:
            res = lyrics.find(uri, a.get('name') or '', a.get('artist') or '',
                              a.get('album') or '', dur)
        except lyrics.Unavailable:
            return jsonify({'uri': uri, 'found': False, 'retry': True})
        if not res:
            return jsonify({'uri': uri, 'found': False})
        return jsonify({'uri': uri, 'found': True, **res})

    @api.route('/api/yt_videos', methods=['POST'])
    def api_yt_videos():
        """{channel, videos: [{uri, name, length}]} — a YouTube channel's videos as
        Mopidy-YouTube lists them (the page asks Mopidy), filed under the channel
        like a feed's episodes (so its settings reach them) → {dates: {uri: day}}.
        Mopidy gives no date: those still missing are read in the background and
        come with the next opening."""
        from flask import jsonify
        data = request.get_json(silent=True) or {}
        line = (data.get('channel') or '').strip()
        vids = [v for v in (data.get('videos') or [])[:200]
                if isinstance(v, dict) and webmedia.youtube_video_id(v.get('uri') or '')]
        if not line.startswith(('yt:playlist:', 'youtube:playlist:')):
            return jsonify({'error': 'a YouTube channel line is required'}), 400
        db = o2mHandler.dbHandler
        try:
            db.register_yt_channel(line, (data.get('name') or '').strip())
            # A channel's own uploads point at it through Track.channel_id. Any other
            # playlist holds other people's videos: linked, whatever is on screen.
            if line.split(':', 2)[2][:2] != 'UU':
                db.link_channel_videos(line, (data.get('all') or [])[:1000])
            db.upsert_episodes([{'uri': v['uri'], 'name': v.get('name') or '',
                                 'length': v.get('length') or None} for v in vids],
                               channel_id=line, option_type=None)
            dates = {}
            for v in vids:
                t = db.get_stat_by_uri(v['uri'])
                day = (getattr(t, 'published_at', None) or '') if t else ''
                dates[v['uri']] = day
                if not day:
                    o2mHandler._queue_yt_date(v['uri'])
            return jsonify({'dates': dates})
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @api.route('/api/directory_genres')
    def api_directory_genres():
        """Localized podcast genre list (iTunes), for browsing the directory."""
        from flask import jsonify
        from o2m_core import directory
        try:
            country = (request.args.get('country') or '').strip() or None
            return jsonify({'genres': directory.podcast_genres(country)})
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @api.route('/api/resolve_uris', methods=['POST'])
    def api_resolve_uris():
        """Batch-resolve data-line uris to display names, DB cache only (used by
        the structured box-data editor). Never hits Spotify."""
        from flask import jsonify
        data = request.get_json(silent=True) or {}
        uris = data.get('uris')
        if not isinstance(uris, list):
            return jsonify({'error': 'uris must be a list'}), 400
        try:
            return jsonify({'results': o2mHandler.dbHandler.resolve_uris(uris[:200])})
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @api.route('/api/debug/tracklist_ownership')
    def api_debug_tracklist_ownership():
        """Diagnostic (read-only): current tracklist cross-referenced with
        o2mHandler._track_info's box_id, so a 'why is this still here after
        deactivating box X' question can be answered directly instead of guessed
        at. Not linked from the UI; call it manually when investigating."""
        from flask import jsonify
        try:
            tl = o2mHandler.mopidyHandler.tracklist.get_tl_tracks()
        except Exception as e:
            return jsonify({'error': str(e)}), 500
        active_uids = {b.uid for b in o2mHandler.activeboxs}
        rows = []
        for tlt in tl:
            info = o2mHandler._track_info.get(tlt.tlid, {})
            box_id = info.get('box_id')
            rows.append({
                'tlid': tlt.tlid, 'uri': tlt.track.uri, 'name': tlt.track.name,
                'option_type': info.get('option_type'), 'box_id': box_id,
                'box_active': box_id in active_uids if box_id else None,
            })
        return jsonify({'active_boxes': sorted(active_uids), 'tracks': rows})

    @api.route('/api/box_info')
    def api_box_info():
        uid = request.args.get('uid')
        if not uid:
            return json.dumps({'error': 'uid required'}), 400
        box = o2mHandler.dbHandler.get_box_by_uid(uid)
        if box is None:
            return json.dumps({'error': 'box not found'}), 404
        return json.dumps({
            'uid': box.uid,
            'data': box.data,
            'description': box.description,
            'option_type': box.option_type,
            'option_sort': box.option_sort,
            'option_discover_level': box.option_discover_level,
            'option_max_results': box.option_max_results,
            'option_duration': box.option_duration,
            'option_energy': box.option_energy,
            'option_valence': box.option_valence,
            'favorite': box.favorite,
            'public': box.public,
            'image_url': box.image_url,
        })

    BOX_OPTION_TYPES = ['library', 'favorites', 'new', 'incoming', 'hidden', 'trash', 'podcast', 'info']
    # 'smart' is an explicit variant of the smart path (NULL/'' also select it,
    # but 'smart' additionally forces a reshuffle) — whitelisted so the ~34 boxes
    # already using it aren't silently reset to NULL when saved from the UI.
    BOX_SORTS = ['shuffle', 'asc', 'desc', 'smart']

    def _apply_box_fields(box, data):
        """Apply whitelisted box fields from a request payload, each
        validated/clamped. Returns the dict of changed fields (not saved)."""
        def _clamp(v, lo, hi):
            try: v = float(v)
            except (TypeError, ValueError): return None
            return max(lo, min(hi, v))
        def _int_or_none(v):
            if v in (None, ''): return None
            try: return int(v)
            except (TypeError, ValueError): return None

        changed = {}
        if 'description' in data:
            box.description = (data['description'] or '').strip() or None; changed['description'] = box.description
        if 'data' in data:
            box.data = data['data'] if data['data'] is not None else ''; changed['data'] = box.data
        if 'option_type' in data and data['option_type'] in BOX_OPTION_TYPES:
            box.option_type = data['option_type']; changed['option_type'] = box.option_type
        if 'option_sort' in data:
            box.option_sort = data['option_sort'] if data['option_sort'] in BOX_SORTS else None; changed['option_sort'] = box.option_sort
        if 'option_discover_level' in data:
            v = _clamp(data['option_discover_level'], 0, 10)
            if v is not None: box.option_discover_level = int(round(v)); changed['option_discover_level'] = box.option_discover_level
        if 'option_max_results' in data:
            box.option_max_results = _int_or_none(data['option_max_results']); changed['option_max_results'] = box.option_max_results
        if 'favorite' in data:
            box.favorite = 1 if data['favorite'] else 0; changed['favorite'] = box.favorite
        if 'public' in data:
            box.public = 1 if data['public'] else 0; changed['public'] = box.public
        if 'option_energy' in data:
            box.option_energy = _clamp(data['option_energy'], 0, 1); changed['option_energy'] = box.option_energy
        if 'option_valence' in data:
            box.option_valence = _clamp(data['option_valence'], 0, 1); changed['option_valence'] = box.option_valence
        if 'image_url' in data:
            box.image_url = (data['image_url'] or '').strip() or None; changed['image_url'] = box.image_url
        return changed

    @api.route('/api/box_tracks')
    def api_box_tracks():
        """What a box WOULD play, without activating it.

        The read-only counterpart of /api/box, which is an action: it activates
        the box and fills the tracklist. This resolves the same content through
        the same dispatcher and throws the mutation away, so a client — the
        Mopidy extension's browse, chiefly — can list a box without playing it.

        Resolution runs under the box lock, so it cannot interleave with a real
        fill. It is not free: an auto box hits Spotify and the DB exactly as a
        real fill would.
        """
        from flask import jsonify
        uid = request.args.get('uid')
        if not uid:
            return jsonify({'error': 'uid required'}), 400
        box = o2mHandler.dbHandler.get_box_by_uid(uid)
        if box is None:
            return jsonify({'error': 'box not found'}), 404
        try:
            limit = max(1, min(int(request.args.get('limit') or 0) or o2mHandler.max_results, 100))
        except Exception:
            limit = o2mHandler.max_results
        if request.args.get('detail'):
            # Diagnostic view: what each uri would be attributed to. Used to
            # compare attribution across a refactor, which a uri list cannot show.
            try:
                entries, flat = o2mHandler.resolve_box_plan(box, max_results=limit)
            except Exception as e:
                return jsonify({'error': str(e)}), 500
            return jsonify({'uid': box.uid, 'inline': entries, 'returned': flat})
        try:
            uris = o2mHandler.resolve_box_uris(box, max_results=limit)
        except Exception as e:
            return jsonify({'error': str(e)}), 500
        return jsonify({
            'uid': box.uid,
            'description': box.description,
            'option_type': box.option_type,
            'count': len(uris),
            'uris': uris,
        })

    @api.route('/api/box_mood', methods=['POST'])
    def api_box_mood():
        """The mood of a box's content, for the editor's mood section: the
        line-weighted average energy/valence, every measured track with its
        distance to it, and what each line could and could not measure.

        POST because it reads the data being EDITED, not the stored one — the
        section answers for the box on screen, unsaved lines included. Read-only
        and cache-only (o2m_core/boxmood.py), so not edit-locked."""
        from flask import jsonify
        from o2m_core import boxmood
        body = request.get_json(silent=True) or {}
        data = body.get('data')
        if data is None and body.get('uid'):
            box = o2mHandler.dbHandler.find_box_by_uid(body['uid'])
            data = box.data if box else None
        if data is None:
            return jsonify({'error': 'data or uid required'}), 400
        db = o2mHandler.dbHandler

        class _Reader:
            def track_uris(self, kind, key):
                if kind == 'track':
                    return ['spotify:track:' + key]
                if kind == 'album':
                    return db.get_album_tracks(key) or []
                if kind == 'artist':
                    return db.get_artist_track_uris(key) or []
                if kind == 'playlist':
                    return db.get_playlist_track_uris(key) or []
                if kind == 'tag':
                    return db.get_tag_track_uris(key) or []
                return []

            def features(self, uris):
                return db.get_track_mood_points(uris)

        try:
            points, lines = boxmood.measure(data, _Reader())
            summary = boxmood.summarize(points)
        except Exception as e:
            return jsonify({'error': str(e)}), 500
        return jsonify({'dl': boxmood.DL_REF, 'sigma': boxmood.SIGMA,
                        'summary': summary, 'lines': lines})

    @api.route('/api/box_edit', methods=['POST'])
    @require_edit_auth
    def api_box_edit():
        """Update editable box fields. Gated on edit rights (same as track edits)."""
        from flask import jsonify
        data = request.get_json(silent=True) or {}
        uid = (data.get('uid') or '').strip()
        if not uid:
            return jsonify({'error': 'uid required'}), 400
        box = o2mHandler.dbHandler.get_box_by_uid(uid)
        if box is None:
            return jsonify({'error': 'box not found'}), 404
        changed = _apply_box_fields(box, data)
        try:
            box.save()
        except Exception as e:
            return jsonify({'error': str(e)}), 500
        return jsonify({'ok': True, 'uid': uid, 'changed': changed})

    @api.route('/api/box_add_line', methods=['POST'])
    @require_edit_auth
    def api_box_add_line():
        """Append one line to a box's content — the menus' 'Add to box'. The
        line is the object's own box line (a track, album, artist, playlist,
        feed, episode, radio, tag:, box:…), added once, after an optional
        '#label'. An active box picks it up at its next fill. Answers
        `added: false` when the box already names it."""
        from flask import jsonify
        from o2m_core import boxdirectives
        data = request.get_json(silent=True) or {}
        uid = (data.get('uid') or '').strip()
        line = (data.get('line') or '').strip()
        if not uid or not line:
            return jsonify({'error': 'uid and line required'}), 400
        if len(line) > 2000:
            return jsonify({'error': 'line too long'}), 400
        if line == 'box:' + uid:
            return jsonify({'error': 'a box cannot include itself'}), 400
        # Never get_box_by_uid here: it creates a box for an unknown uid.
        box = o2mHandler.dbHandler.find_box_by_uid(uid)
        if box is None:
            return jsonify({'error': 'box not found'}), 404
        new_data, added = boxdirectives.append_line(box.data, line, data.get('label'))
        if added:
            box.data = new_data
            try:
                box.save()
            except Exception as e:
                return jsonify({'error': str(e)}), 500
        return jsonify({'ok': True, 'uid': uid, 'added': added,
                        'name': box.description or uid})

    @api.route('/api/box_image', methods=['POST'])
    @require_edit_auth
    def api_box_image_upload():
        """Store a picture for a box; answers its url, to be saved as the box's
        image_url. The body is the picture itself, already downscaled by the
        browser — the server only checks it (o2m_core/boximage.py)."""
        from flask import jsonify
        from o2m_core import boximage
        if (request.content_length or 0) > boximage.MAX_BYTES:
            return jsonify({'error': 'too_large', 'max_bytes': boximage.MAX_BYTES}), 413
        data = request.get_data(cache=False)
        mime, reason = boximage.check(data)
        if reason:
            code = 413 if reason == 'too_large' else 400
            return jsonify({'error': reason, 'max_bytes': boximage.MAX_BYTES}), code
        try:
            h = o2mHandler.dbHandler.save_box_image(data, mime)
        except Exception as e:
            return jsonify({'error': str(e)}), 500
        return jsonify({'ok': True, 'url': boximage.url_for(h), 'size': len(data), 'mime': mime})

    @api.route('/api/box_image/<sha1>')
    def api_box_image(sha1):
        """A stored box picture. Its address is the hash of its bytes, so it
        never changes and a device fetches it once."""
        from flask import Response
        from o2m_core import boximage
        if not boximage.is_sha1(sha1):
            return Response(status=404)
        found = o2mHandler.dbHandler.get_box_image(sha1)
        if not found:
            return Response(status=404)
        mime, data = found
        return Response(data, mimetype=mime, headers={
            'Cache-Control': 'public, max-age=31536000, immutable',
            'ETag': f'"{sha1}"',
            'X-Content-Type-Options': 'nosniff',
        })

    @api.route('/api/box_new', methods=['POST'])
    @require_edit_auth
    def api_box_new():
        """Create a box from the UI. uid is a generated random hex id (same family
        as NFC tag uids, no prefix); a physical tag can be associated later.
        Defaults: favorite=1 so the new box shows up in the boxes panel."""
        from flask import jsonify
        import secrets
        data = request.get_json(silent=True) or {}
        if not (data.get('description') or '').strip():
            return jsonify({'error': 'description required'}), 400
        # Never test existence via get_box_by_uid — it silently auto-creates.
        uid = secrets.token_hex(8)
        while o2mHandler.dbHandler.box_exists(uid):
            uid = secrets.token_hex(8)
        try:
            box = o2mHandler.dbHandler.new_box(uid)
            _apply_box_fields(box, data)
            if 'favorite' not in data:
                box.favorite = 1
            box.save()
        except Exception as e:
            return jsonify({'error': str(e)}), 500
        return jsonify({'ok': True, 'uid': uid})

    @api.route('/api/box_delete', methods=['POST'])
    @require_edit_auth
    def api_box_delete():
        """Delete a box. It is deactivated first (same path as a manual toggle
        off, so its tracks leave the tracklist), then the row is dropped."""
        from flask import jsonify
        data = request.get_json(silent=True) or {}
        uid = (data.get('uid') or '').strip()
        if not uid:
            return jsonify({'error': 'uid required'}), 400
        if not o2mHandler.dbHandler.box_exists(uid):
            return jsonify({'error': 'box not found'}), 404
        try:
            referenced = o2mHandler.dbHandler.count_boxes_referencing(uid)
            api_box_action(uid=uid, mode='remove')     # deactivate + drop its tracks
            o2mHandler.dbHandler.delete_box(uid)
        except Exception as e:
            return jsonify({'error': str(e)}), 500
        return jsonify({'ok': True, 'uid': uid, 'referenced_by': referenced})

    #Register a local file download for a Spotify track (called by spotdl cache service)
    @api.route('/api/register_local_track', methods=['POST'])
    def api_register_local_track():
        data = request.get_json(silent=True) or {}
        spotify_uri = (data.get('spotify_uri') or '').strip()
        local_uri = (data.get('local_uri') or '').strip()
        if not spotify_uri or not local_uri:
            return json.dumps({'error': 'spotify_uri and local_uri required'}), 400
        # A podcast episode or a YouTube video too: spotdl's spoken queue keeps
        # them under the same column (the parameter keeps its old name).
        if not (spotify_uri.startswith('spotify:track:')
                or o2mHandler.dbHandler._is_spoken_cacheable(spotify_uri)):
            return json.dumps({'error': 'spotify_uri must be spotify:track:, an episode or a video'}), 400
        try:
            o2mHandler.dbHandler.set_local_uri(spotify_uri, local_uri)
            return json.dumps({'ok': True, 'spotify_uri': spotify_uri, 'local_uri': local_uri})
        except Exception as e:
            return json.dumps({'error': str(e)}), 500

    #Clear a local file mapping when the file is deleted (called by spotdl cache service)
    @api.route('/api/clear_local_track', methods=['POST'])
    def api_clear_local_track():
        data = request.get_json(silent=True) or {}
        local_uri = (data.get('local_uri') or '').strip()
        if not local_uri:
            return json.dumps({'error': 'local_uri required'}), 400
        try:
            o2mHandler.dbHandler.clear_local_uri_by_file(local_uri)
            return json.dumps({'ok': True})
        except Exception as e:
            return json.dumps({'error': str(e)}), 500

    #API box checking if activated or not
    @api.route('/api/box_activated')
    def api_box_activated():
        o2mHandler.check_active_boxes_health()  # transitional watchdog, see docstring
        uid = request.args.get('uid')
        box = o2mHandler.dbHandler.get_box_by_uid(uid)
        if box != None:
            if box in o2mHandler.activeboxs: return("1")
            else: return("0")
        # No uid, or an unknown one: fall through used to return None, which
        # Flask turns into a 500. "not activated" is the honest answer.
        return("0")

    #API Opening Level
    #Get the value
    @api.route('/api/dl')
    def api_dl():
        if o2mHandler.discover_level != None:
            return str(o2mHandler.discover_level)
        else:
            return "No Opening Level"

    #Activate and apply a new value
    @api.route('/api/dl_on')
    def api_dl_on():
        dl = request.args.get('dl')
        if dl != None:
            o2mHandler.discover_level = int(dl)
            o2mHandler.discover_level_on = True
            o2mHandler.note_ui_override('dl')   # newest intent: outranks the active box

            #Should we relaunch when dl is changed?
            state = o2mHandler.mopidyHandler.playback.get_state()
            relaunch = False
            if state == "stopped": relaunch = True
            else:
                for box in o2mHandler.activeboxs:
                    if "auto" in box.data: relaunch = True
                    elif "m3u" in box.data:
                        contents = o2mHandler.mopidyHandler.playlists.lookup(box.data) 
                        for track in contents.tracks:
                            if "auto" in track.uri: relaunch = True
            if relaunch == True:
                #relaunching with the actual boxes
                if len(o2mHandler.activeboxs)>0:
                    o2mHandler.starting_mode(True,True)
                #relaunching with default_box if exists
                elif o2mHandler.default_box != None:
                    o2mHandler.starting_mode(True,True,o2mHandler.default_box)
            return "New dl"
        else:
            return "No new dl"
    
    #API TRACK STATUS
    #Get the value from tlid or uri in list
    @api.route('/api/track_status')
    def api_track_status():
        # The uri a client holds is the one MOPIDY reports, and that is not always
        # the one the database knows: _resolve_uri substitutes a downloaded
        # Spotify track's file:// path and a 'web:' media's signed CDN url. Ask
        # under the canonical uri or every lookup below misses — which is how an
        # 'web:' track came to show no status at all.
        uri = o2mHandler.get_spotify_uri(request.args.get('uri'))
        try:
            # _track_info is authoritative for current session: checked first so reco/replaced
            # tracks return the right option_type even before (or without) a DB stat entry.
            _, info = o2mHandler.track_info_for_uri(uri)

            # read_end always comes from DB; default 0 if track not yet recorded
            stat = o2mHandler.dbHandler.get_stat_by_uri(uri)
            read_end = float(stat.read_end) if stat else 0.0

            # Inline metric shown in the badge: read_end·popularity (both /10).
            # Popularity is appended only when scored (music tracks).
            _re10 = int(round(read_end, 1) * 10)
            _pop10 = round(float(stat.popularity) * 10) if (stat and stat.popularity is not None) else None
            metric = f"{_re10}·{_pop10}" if _pop10 is not None else str(_re10)

            def mood_suffix(s):
                if not s:
                    return ''
                parts = []
                if s.mood and s.mood != '_':
                    parts.append(s.mood)
                ev = []
                if s.energy is not None:
                    ev.append(str(round(s.energy * 10)))
                if s.valence is not None:
                    ev.append(str(round(s.valence * 10)))
                if ev:
                    parts.append('|'.join(ev))
                return ' (' + ' '.join(parts) + ')' if parts else ''

            # Fast path: library_display from _track_info, option_type from DB
            if info and info.get('library_display'):
                option_type = str(stat.option_type) if stat else 'new'
                status = option_type + " - " + metric + " - " + info['library_display'] + mood_suffix(stat)
                return status

            # Slow path: stat must exist for full DB-based resolution
            if stat is None:
                return 'Manual'

            option_type = str(stat.option_type)
            stored = str(stat.in_library) if stat.in_library else ''

            # Make in_library intelligible:
            # - If stored is already 'type:Name' keep it.
            # - If stored is 'type:<spotifyId>' resolve to 'type:<Name>' at request time.
            # - If stored is a raw spotify URI, resolve it.
            library_name = ''
            if stored:
                try:
                    resolved = stored

                    def _looks_like_spotify_id(s):
                        try:
                            s = str(s)
                            return len(s) == 22 and s.isalnum()
                        except Exception:
                            return False

                    # Handle prefixed format type:value
                    if ':' in stored:
                        prefix, value = stored.split(':', 1)
                        if prefix in {'playlist', 'album', 'artist'}:
                            # sanitize legacy/control-char artifacts like '#015'
                            try:
                                value = str(value).replace('#015', '').replace('\r', '').replace('\n', '').strip()
                            except Exception:
                                pass

                            # If we already stored a display name like "playlist:Calm",
                            # do not hit Spotify again (would try /v1/playlists/Calm).
                            if not value.startswith('spotify:'):
                                normalized_id = o2mHandler.spotifyHandler.normalize_spotify_id(value)
                                if not _looks_like_spotify_id(normalized_id):
                                    resolved = f"{prefix}:{value}"
                                    library_name = resolved
                                    status = option_type + " - " + metric + " - " + library_name + mood_suffix(stat)
                                    return status
                                value = normalized_id

                            if value.startswith('spotify:'):
                                resolved_uri = o2mHandler.spotifyHandler.normalize_spotify_uri(value)
                            else:
                                resolved_uri = o2mHandler.spotifyHandler.normalize_spotify_uri(f"spotify:{prefix}:{value}")

                            # Resolve via Spotify (retry token once on failure)
                            try:
                                name_only = o2mHandler.spotifyHandler.get_resource_name(resolved_uri)
                            except Exception:
                                o2mHandler.spotifyHandler.init_token_sp()
                                name_only = o2mHandler.spotifyHandler.get_resource_name(resolved_uri)

                            # get_resource_name can fallback to returning the URI; keep it stable
                            if isinstance(name_only, str) and name_only.startswith('spotify:'):
                                # last resort: keep original value (id or name)
                                name_only = value

                            resolved = f"{prefix}:{name_only}"
                        else:
                            # Unknown prefix, leave as-is
                            resolved = stored
                    elif stored.startswith('spotify:'):
                        # Raw spotify URI
                        try:
                            resolved = o2mHandler.spotifyHandler.get_resource_name(stored)
                        except Exception:
                            o2mHandler.spotifyHandler.init_token_sp()
                            resolved = o2mHandler.spotifyHandler.get_resource_name(stored)

                    library_name = resolved

                    # Persist resolved name so subsequent calls skip the API entirely
                    if resolved and resolved != stored and not resolved.startswith('spotify:'):
                        try:
                            stat.in_library = resolved
                            stat.save()
                        except Exception:
                            pass
                except Exception as e:
                    print(f"Error getting library name: {e}")
                    library_name = stored

            status = option_type + " - " + metric + " - " + library_name + mood_suffix(stat)
        except Exception as val_e:
            status = 'new'
        return status

        #tlid = int(request.args.get('tlid'))
        #tracks = o2mHandler.mopidyHandler.tracklist.filter({'tlid':[tlid]})
        #tracks = o2mHandler.mopidyHandler.tracklist.slice(tlid,tlid+1)
        '''if tracks != None:
            print (tracks)
            uri = tracks[0].track['uri']
            stat = o2mHandler.dbHandler.get_stat_by_uri(uri)
            return stat['option_type']
        else:
            return "no track"'''

    @api.route('/api/cache_playlists')
    def api_cache_playlists():
        """Trigger bulk cache of all user playlists and their tracks."""
        count = o2mHandler.spotifyHandler.cache_all_playlists()
        return f"cached {count} tracks"

    @api.route('/api/warmup_genres')
    def api_warmup_genres():
        """Force an immediate genre warmup run (bypasses TTL)."""
        import threading
        o2mHandler.dbHandler.set_cache_meta('warmup_genres_at', 0)
        def _run():
            try:
                o2mHandler.spotifyHandler.warmup_artist_genres()
            except Exception as e:
                print(f"api_warmup_genres error: {e}")
        threading.Thread(target=_run, daemon=True).start()
        return "genre warmup started"

    @api.route('/api/warmup_library')
    def api_warmup_library():
        """Re-read the Spotify library — saved albums and followed artists — and
        RECONCILE it: what Spotify no longer lists is unsaved/unfollowed here.

        The nightly warmup does the same thing on its TTL; this is the button for
        when you have just tidied your library on Spotify and want it to land now.
        It answers with what it cleared, because unsaving something the user did
        not unsave here is exactly the kind of change that should not be silent.
        Synchronous on purpose, for the same reason."""
        from flask import jsonify
        sp, db = o2mHandler.spotifyHandler, o2mHandler.dbHandler
        before_a = set(db.get_saved_album_ids())
        before_f = set(db.get_followed_artist_ids())
        try:
            db.set_cache_meta('warmup_albums_at', 0)
            sp.warmup_saved_albums()
            sp.sync_followed_artists()
        except Exception as e:
            return jsonify({'error': str(e)}), 500
        after_a = set(db.get_saved_album_ids())
        after_f = set(db.get_followed_artist_ids())
        return jsonify({
            'albums':  {'kept': len(after_a), 'unsaved': sorted(before_a - after_a),
                        'added': sorted(after_a - before_a)},
            'artists': {'kept': len(after_f), 'unfollowed': sorted(before_f - after_f),
                        'added': sorted(after_f - before_f)},
        })

    @api.route('/api/diag/genres')
    def api_diag_genres():
        """Synchronous genre diagnostic — runs warmup and returns JSON results."""
        from flask import jsonify
        try:
            o2mHandler.dbHandler.set_cache_meta('warmup_genres_at', 0)
            result = o2mHandler.spotifyHandler.warmup_artist_genres()
            return jsonify(result or {'error': 'no result'})
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @api.route('/api/warmup_moods')
    def api_warmup_moods():
        """Trigger mood/energy/valence warmup for tracks missing features (background, up to 1000 tracks)."""
        import threading
        o2mHandler.dbHandler.set_cache_meta('warmup_moods_at', 0)
        def _run():
            try:
                o2mHandler.spotifyHandler.warmup_track_moods(batch_size=50, max_batches=20)
            except Exception as e:
                print(f"api_warmup_moods error: {e}")
        threading.Thread(target=_run, daemon=True).start()
        pending = o2mHandler.dbHandler.count_tracks_without_mood()
        from flask import jsonify
        return jsonify({'status': 'started', 'tracks_pending': pending})

    @api.route('/api/recompute_popularity')
    def api_recompute_popularity():
        """Recompute the composite popularity score for all tracks (background, stats_v2)."""
        import threading
        from flask import jsonify
        def _run():
            try:
                o2mHandler.dbHandler.recompute_popularity()
            except Exception as e:
                print(f"api_recompute_popularity error: {e}")
        threading.Thread(target=_run, daemon=True).start()
        return jsonify({'status': 'started'})

    @api.route('/api/expand_pick_mode')
    def api_expand_pick_mode():
        """Get or set the _expand_pick selection variant (A/B testing, in-memory).
        ?mode=hybrid|weighted|topm sets it; no arg returns the current value."""
        from flask import jsonify
        valid = ('hybrid', 'temp', 'band')
        mode = request.args.get('mode')
        if mode:
            if mode not in valid:
                return jsonify({'error': 'invalid mode', 'valid': list(valid)}), 400
            o2mHandler.expand_pick_mode = mode
        return jsonify({'mode': getattr(o2mHandler, 'expand_pick_mode', 'hybrid'),
                        'valid': list(valid)})

    @api.route('/api/track_tags')
    def api_track_tags():
        from flask import jsonify
        uri = o2mHandler.get_spotify_uri(request.args.get('uri', ''))
        if not uri:
            return jsonify([])
        tags = o2mHandler.dbHandler.get_track_genres(uri)  # [(name, weight)]
        if not tags:
            # Fallback: artist-level genres (weight=1, no specific track data)
            genres = o2mHandler.dbHandler.get_artist_genres_for_track(uri)
            tags = [(name, 1) for name in genres]
        return jsonify([{'name': name, 'weight': weight}
                        for name, weight in sorted(tags, key=lambda x: -x[1])])

    @api.route('/api/tag_search')
    def api_tag_search():
        """Everything carrying one genre/tag — tracks, albums, artists.

        Same row shapes as /api/search so the search view renders it unchanged.
        DB only: a tag is our own enrichment, there is nothing to ask Spotify.
        has_more is false because the answer is capped per type rather than paged —
        a tag is a browse, not a query being narrowed."""
        from flask import jsonify
        tag = (request.args.get('tag') or '').strip()
        if not tag:
            return jsonify({'error': 'tag required'}), 400
        try:
            limit = max(1, min(int(request.args.get('limit') or 25), 50))
        except Exception:
            limit = 25
        try:
            d = o2mHandler.dbHandler.search_by_genre(tag, limit=limit)
            d['has_more'] = False
            return jsonify(d)
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @api.route('/api/warmup_retry_sentinels')
    def api_warmup_retry_sentinels():
        """Trigger full retry of all sentinel tracks via the complete Last.fm chain (background)."""
        import threading
        def _run():
            try:
                o2mHandler.spotifyHandler.warmup_retry_all_sentinels(batch_size=50, max_batches=200)
            except Exception as e:
                print(f"api_warmup_retry_sentinels error: {e}")
        threading.Thread(target=_run, daemon=True).start()
        from flask import jsonify
        return jsonify({'status': 'started'})

    @api.route('/api/warmup_spotify_features')
    def api_warmup_spotify_features():
        """Trigger Spotify audio_features warmup (background, up to 10k tracks per call)."""
        import threading
        o2mHandler.dbHandler.set_cache_meta('warmup_spotify_features_at', 0)
        def _run():
            try:
                o2mHandler.spotifyHandler.warmup_spotify_features(batch_size=100, max_batches=100)
            except Exception as e:
                print(f"api_warmup_spotify_features error: {e}")
        threading.Thread(target=_run, daemon=True).start()
        pending = o2mHandler.dbHandler.count_spotify_tracks_without_features()
        from flask import jsonify
        return jsonify({'status': 'started', 'tracks_pending': pending})

    # ── Mood interface ────────────────────────────────────────────────────────────

    @api.route('/api/mood', methods=['GET'])
    def api_mood_get():
        from flask import jsonify
        # ?light=1 skips the two aggregates over the whole track table, which cost
        # ~590ms against the shared production database. The UI polls this to catch
        # a box activated elsewhere (an NFC tap, another device), and neither the
        # distribution nor the pending count is used for that.
        light = request.args.get('light') in ('1', 'true')
        dist = {} if light else o2mHandler.dbHandler.get_mood_distribution()
        pending = 0 if light else o2mHandler.dbHandler.count_tracks_without_mood()
        # What is ACTUALLY driving the mix right now. The three values above are the
        # session's — the dials' own state — and a box that forces a mood or a
        # discover level outranks them until a dial is touched. Without this the
        # matrix showed 0.5/0.5/5 while the mix ran on the box's "calm", which is
        # the control lying about what it controls.
        # Several boxes can be active with different settings, so "what is in effect"
        # is only well defined relative to a track: the one being played. That is the
        # same box ambient_settings uses for the end-of-track recommendations, so the
        # dials show what the next additions will follow. Falls back to the first
        # active box when nothing is playing.
        eff_e, eff_v, eff_dl, forced = (o2mHandler.mood_energy, o2mHandler.mood_valence,
                                        o2mHandler.discover_level, None)
        try:
            cur = None
            try:
                t = o2mHandler.mopidyHandler.playback.get_current_track()
                cur = getattr(t, 'uri', None)
            except Exception:
                cur = None
            box = o2mHandler.get_active_box_for_playback(cur, None) if cur else None
            if box is None and o2mHandler.activeboxs:
                box = o2mHandler.activeboxs[0]
            if box is not None:
                eff_e, eff_v = o2mHandler.effective_mood(box)
                eff_dl = o2mHandler.effective_dl(box)
                if (eff_e, eff_v, eff_dl) != (o2mHandler.mood_energy, o2mHandler.mood_valence,
                                              o2mHandler.discover_level):
                    forced = box.description or box.uid
        except Exception as e:
            print(f"api_mood_get effective: {e}")
        return jsonify({
            'energy':          o2mHandler.mood_energy,
            'valence':         o2mHandler.mood_valence,
            'genres':          o2mHandler.mood_genres,
            'discover_level':  o2mHandler.discover_level,
            'effective_energy':  eff_e,
            'effective_valence': eff_v,
            'effective_dl':      eff_dl,
            'forced_by':         forced,
            'distribution':    dist,
            'tracks_pending':  pending,
        })

    @api.route('/api/mood', methods=['POST'])
    def api_mood_post():
        from flask import jsonify, request as req
        data = req.get_json(silent=True) or {}
        # A fill is running (another page, a tag, the remote): refuse rather than
        # race it. Checked before anything is stored — the fill in progress reads
        # these values, and the page re-sends the gesture once the fill is over.
        if o2mHandler.is_filling():
            return jsonify({'status': 'busy'}), 409
        if 'energy' in data:
            o2mHandler.mood_energy = float(data['energy'])
        if 'valence' in data:
            o2mHandler.mood_valence = float(data['valence'])
        if 'genres' in data:
            o2mHandler.mood_genres = data['genres'] if isinstance(data['genres'], list) else []
        if 'discover_level' in data:
            o2mHandler.discover_level = int(data['discover_level'])
        # A dial gesture is the newest intent and outranks the active box's own
        # mood/DL — until the next object is put down. Either axis counts: the
        # matrix sends both, the BASIC mood dial can send one.
        if 'energy' in data or 'valence' in data:
            o2mHandler.note_ui_override('mood')
        if 'discover_level' in data:
            o2mHandler.note_ui_override('dl')
        # apply=false → store the settings only (no rebuild, no auto-box launch).
        # Used by the /basic view when no actuator is on: the dials set the values
        # that the next Music launch will use.
        if data.get('apply') is False:
            return jsonify({'status': 'settings_saved', 'tracks_added': 0})
        with o2mHandler.filling():
            added = o2mHandler.apply_mood_settings()
        if added is None:
            # Only podcast/info/radio boxes are active: nothing depends on the mood,
            # the settings are stored for the next Music launch.
            return jsonify({'status': 'settings_saved', 'tracks_added': 0})
        if added < 0:
            # Skipped: user music boxes active without the auto session → the mood
            # affects their future recommendations only.
            return jsonify({'status': 'boxes_active', 'tracks_added': 0})
        return jsonify({'status': 'ok', 'tracks_added': added})

    @api.route('/api/played_meta')
    def api_played_meta():
        """Names for tracks Mopidy holds under a uri that is not their own.

        `_resolve_uri` hands Mopidy something it can actually open — a file:// path
        for a downloaded Spotify track, a signed CDN url for a 'web:' media — and
        Mopidy then reports THAT as the track's uri, with no name at all for a
        plain stream. The page reads its tracklist straight from Mopidy, so an
        'web:' replay showed its CDN address where its title belongs.

        The database knows the title; only the mapping back was missing. Answers
        under the uri the caller asked with, and says nothing about uris that were
        not substituted — so the client can tell "no translation needed" from "not
        known here" without a second call.
        """
        from flask import jsonify
        from o2m_core.o2mmodels import Track
        asked = request.args.getlist('uri')[:60]
        out = {}
        for played in asked:
            canonical = o2mHandler.get_spotify_uri(played)
            if not canonical or canonical == played:
                continue
            try:
                row = Track.get_or_none(Track.uri == canonical)
            except Exception:
                row = None
            out[played] = {'uri': canonical,
                           'name': (getattr(row, 'name', None) or '') if row else '',
                           'length': (getattr(row, 'duration_ms', None) or None) if row else None}
        return jsonify(out)

    @api.route('/api/track_features')
    def api_track_features():
        from flask import jsonify
        from o2m_core.o2mmodels import Track
        asked = request.args.getlist('uri')[:40]
        if not asked:
            return jsonify({})
        try:
            # Look up the canonical uri, answer under the one the client asked
            # with: it matches the reply against its own rows, which carry the
            # uri Mopidy reported.
            back = {}
            for a in asked:
                back.setdefault(o2mHandler.get_spotify_uri(a), []).append(a)
            result = {}
            for t in Track.select(Track.uri, Track.energy, Track.valence, Track.popularity).where(
                Track.uri.in_(list(back)) & Track.energy.is_null(False)
            ):
                row = {'energy': float(t.energy), 'valence': float(t.valence)}
                if t.popularity is not None:
                    row['popularity'] = float(t.popularity)
                for a in back.get(t.uri, [t.uri]):
                    result[a] = dict(row)
            return jsonify(result)
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    # ─── Édition des features d'un morceau (énergie/valence/mood) ───
    @api.route('/api/track_features', methods=['POST'])
    @require_edit_auth
    def api_track_features_set():
        from flask import jsonify
        data = request.get_json(silent=True) or {}
        # Canonical uri: a mood edit is a WRITE, and update_track_features_manual
        # also stamps mood_edited_at as a lock. Written against a signed CDN url it
        # would lock a row nobody will ever look up again.
        uri = (o2mHandler.get_spotify_uri(data.get('uri')) or '').strip()
        if not uri:
            return jsonify({'error': 'uri required'}), 400
        def _f01(x):
            try:
                return min(1.0, max(0.0, float(x)))
            except (TypeError, ValueError):
                return None
        energy  = _f01(data['energy'])  if 'energy'  in data else None
        valence = _f01(data['valence']) if 'valence' in data else None
        mood    = (data.get('mood') or None) if 'mood' in data else None
        # Auto-derive the categorical mood from a manual energy/valence edit (matrix drag),
        # unless the caller set the mood explicitly (dropdown). One-way: e/v → mood.
        if mood is None and energy is not None:
            v = valence
            if v is None:
                try:
                    t = o2mHandler.dbHandler.get_stat_by_uri(uri)
                    v = float(t.valence) if (t and t.valence is not None) else None
                except Exception:
                    v = None
            mood = util.mood_from_energy_valence(energy, v)
        try:
            o2mHandler.dbHandler.upsert_track_features(uri, mood=mood, energy=energy, valence=valence)
            return jsonify({'ok': True, 'uri': uri, 'energy': energy, 'valence': valence, 'mood': mood})
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    # ─── Statut favori Spotify (compte serveur) pour affichage combiné ───
    @api.route('/api/track_saved')
    def api_track_saved():
        from flask import jsonify
        uri = (o2mHandler.get_spotify_uri(request.args.get('uri')) or '').strip()
        if not uri or not uri.startswith('spotify:track:'):
            return jsonify({'saved': None})
        # Answered from the DB mirror, which the warmups keep (liked tracks, saved
        # albums, followed artists — each reconciled on a complete sweep). This
        # runs on every track change and every menu opened; asking Spotify each
        # time is what spent the account's quota on 2026-09-23. `live=1` still
        # asks Spotify, for a caller that needs the account's own word.
        live = request.args.get('live') in ('1', 'true')
        try:
            if not live:
                return jsonify({'saved': o2mHandler.dbHandler.is_track_liked_local(uri)})
            return jsonify({'saved': o2mHandler.spotifyHandler.is_track_saved(uri)})
        except Exception as e:
            return jsonify({'saved': None, 'error': str(e)})

    # ─── Toggle favori : DB locale + Spotify (si morceau Spotify) ───
    @api.route('/api/track_favorite', methods=['POST'])
    @require_edit_auth
    def api_track_favorite():
        from flask import jsonify
        data = request.get_json(silent=True) or {}
        # Canonical uri, and here it is not cosmetic: set_track_liked INSERTS the
        # row it cannot find, so liking a track Mopidy holds under a substituted
        # uri would open a Track row keyed on a signed CDN url — a row that means
        # nothing tomorrow, and a like quietly lost.
        uri = (o2mHandler.get_spotify_uri(data.get('uri')) or '').strip()
        favorite = bool(data.get('favorite'))
        if not uri:
            return jsonify({'error': 'uri required'}), 400
        result = {'ok': True, 'uri': uri, 'favorite': favorite}
        # Spotify FIRST, and its refusal is the answer. The local flag is only the
        # mirror of the Spotify library; writing it after a refusal is exactly how
        # the two drift apart with nothing on screen to say so — the UI reported
        # "added to library" over a `*_spotify_error` nobody read. Same order as
        # /api/track_playlist, which had it right from the start.
        # A track that is not a Spotify one (a podcast episode, a local file, a web
        # page item) has no other side: there the local flag IS the library.
        #
        # One refusal is not an answer about the track: a rate or quota limit
        # (429) says nothing about whether it may be liked, only "not now". Then
        # the like is recorded here and queued, and flush_pending_writes brings
        # Spotify up to it when the quota is back — the liked-tracks warmup knows
        # the queue, so it neither clears nor re-likes a pending row meanwhile.
        if uri.startswith('spotify:track:'):
            sph = o2mHandler.spotifyHandler
            try:
                sph.set_track_saved(uri, favorite)
                result['liked_spotify'] = favorite
            except SpotifyRateLimited:
                sph.queue_pending_write(uri, favorite)
                result['spotify_pending'] = True
            except Exception as e:
                return jsonify({'ok': False, 'uri': uri,
                                'error': f'Spotify refused: {e}'}), 502
        try:
            o2mHandler.dbHandler.set_track_liked(uri, favorite)
            result['liked_local'] = favorite
        except Exception as e:
            result['liked_local_error'] = str(e)
        return jsonify(result)

    # ─── The heart's other pole: an explicit rejection ───
    @api.route('/api/track_dislike', methods=['POST'])
    @require_edit_auth
    def api_track_dislike():
        """Mark a track as explicitly rejected (or clear it), and drop it from the
        running tracklist.

        The point of the gesture is speed: skips are only read statistically — a
        podcast episode has to be abandoned twice before the resume pool gives up
        on it — and this says it once and for all. The selection stops serving it
        (every pool filters Track.disliked), its popularity is forced to 0, and the
        copy already queued is removed rather than left to play tonight.
        """
        from flask import jsonify
        data = request.get_json(silent=True) or {}
        # Canonical uri, and for the same reason as /api/track_favorite: this INSERTS
        # the row it cannot find, so a dislike on a substituted uri (a downloaded
        # Spotify file, an 'web:' item's signed CDN url) would open a Track row that
        # means nothing tomorrow — and the rejection would be lost.
        uri = (o2mHandler.get_spotify_uri(data.get('uri')) or '').strip()
        disliked = bool(data.get('disliked', True))
        if not uri:
            return jsonify({'error': 'uri required'}), 400
        result = {'ok': True, 'uri': uri, 'disliked': disliked}
        # A disliked track cannot stay in the Spotify library: the liked-tracks
        # warmup mirrors that library back onto Track.liked, so it would re-like the
        # row on the next sync and the track would read as both. Only ever done for
        # a track that WAS a favourite — a dislike on anything else says nothing
        # about the library and must not touch it.
        was_liked = False
        try:
            was_liked = o2mHandler.dbHandler.is_track_liked_local(uri)
        except Exception:
            pass
        if disliked and was_liked and uri.startswith('spotify:track:'):
            try:
                o2mHandler.spotifyHandler.set_track_saved(uri, False)
                result['liked_spotify'] = False
            except SpotifyRateLimited:
                o2mHandler.spotifyHandler.queue_pending_write(uri, False)
                result['spotify_pending'] = True
            except Exception as e:
                result['spotify_error'] = str(e)
        try:
            o2mHandler.dbHandler.set_track_disliked(uri, disliked)
            if disliked:
                result['liked_local'] = False
        except Exception as e:
            return jsonify({'ok': False, 'uri': uri, 'error': str(e)}), 500
        if disliked:
            try:
                result.update(o2mHandler.drop_track_from_tracklist(uri))
            except Exception as e:
                result['tracklist_error'] = str(e)
        return jsonify(result)

    # ─── Add an album to the library (saved albums) : DB locale + Spotify ───
    @api.route('/api/album_save', methods=['POST'])
    @require_edit_auth
    def api_album_save():
        from flask import jsonify
        data = request.get_json(silent=True) or {}
        uri = (data.get('uri') or '').strip()
        saved = bool(data.get('saved', True))
        if not uri.startswith('spotify:album:'):
            return jsonify({'error': 'spotify album uri required'}), 400
        result = {'ok': True, 'uri': uri, 'saved': saved}
        # Spotify FIRST, and its refusal is the answer. The local flag is only the
        # mirror of the Spotify library; writing it after a refusal is exactly how
        # the two drift apart with nothing on screen to say so — the UI reported
        # "added to library" over a `*_spotify_error` nobody read. Same order as
        # /api/track_playlist, which had it right from the start.
        # A rate or quota limit is a "not now", not a refusal: see /api/track_favorite.
        try:
            o2mHandler.spotifyHandler.set_album_saved(uri, saved)
            result['saved_spotify'] = saved
        except SpotifyRateLimited:
            o2mHandler.spotifyHandler.queue_pending_write(uri, saved)
            result['spotify_pending'] = True
        except Exception as e:
            return jsonify({'ok': False, 'uri': uri,
                            'error': f'Spotify refused: {e}'}), 502
        # Local DB marker — reached once Spotify has accepted or queued the write.
        try:
            aid = uri.rsplit(':', 1)[1]
            if saved:
                o2mHandler.dbHandler.mark_album_saved(aid)
            else:
                o2mHandler.dbHandler.mark_album_unsaved(aid)
            result['saved_local'] = saved
        except Exception as e:
            result['saved_local_error'] = str(e)
        return jsonify(result)

    @api.route('/api/album_saved')
    def api_album_saved():
        from flask import jsonify
        uri = (request.args.get('uri') or '').strip()
        if not uri.startswith('spotify:album:'):
            return jsonify({'saved': None})
        live = request.args.get('live') in ('1', 'true')   # see /api/track_saved
        try:
            if not live:
                return jsonify({'saved': o2mHandler.dbHandler.is_album_saved_local(uri.rsplit(':', 1)[1])})
            return jsonify({'saved': o2mHandler.spotifyHandler.is_album_saved(uri)})
        except Exception as e:
            return jsonify({'saved': None, 'error': str(e)})

    # ─── Follow an artist (add to library) : DB locale + Spotify ───
    @api.route('/api/artist_follow', methods=['POST'])
    @require_edit_auth
    def api_artist_follow():
        from flask import jsonify
        data = request.get_json(silent=True) or {}
        uri = (data.get('uri') or '').strip()
        followed = bool(data.get('followed', True))
        if not uri.startswith('spotify:artist:'):
            return jsonify({'error': 'spotify artist uri required'}), 400
        result = {'ok': True, 'uri': uri, 'followed': followed}
        # Spotify FIRST, and its refusal is the answer. The local flag is only the
        # mirror of the Spotify library; writing it after a refusal is exactly how
        # the two drift apart with nothing on screen to say so — the UI reported
        # "added to library" over a `*_spotify_error` nobody read. Same order as
        # /api/track_playlist, which had it right from the start.
        # A rate or quota limit is a "not now", not a refusal: see /api/track_favorite.
        try:
            o2mHandler.spotifyHandler.set_artist_followed(uri, followed)
            result['followed_spotify'] = followed
        except SpotifyRateLimited:
            o2mHandler.spotifyHandler.queue_pending_write(uri, followed)
            result['spotify_pending'] = True
        except Exception as e:
            return jsonify({'ok': False, 'uri': uri,
                            'error': f'Spotify refused: {e}'}), 502
        # Local DB marker — reached once Spotify has accepted or queued the write.
        try:
            aid = uri.rsplit(':', 1)[1]
            if followed:
                o2mHandler.dbHandler.mark_artist_followed(aid)
            else:
                o2mHandler.dbHandler.mark_artist_unfollowed(aid)
            result['followed_local'] = followed
        except Exception as e:
            result['followed_local_error'] = str(e)
        return jsonify(result)

    @api.route('/api/artist_followed')
    def api_artist_followed():
        from flask import jsonify
        uri = (request.args.get('uri') or '').strip()
        if not uri.startswith('spotify:artist:'):
            return jsonify({'followed': None})
        live = request.args.get('live') in ('1', 'true')   # see /api/track_saved
        try:
            if not live:
                return jsonify({'followed': o2mHandler.dbHandler.is_artist_followed_local(uri.rsplit(':', 1)[1])})
            return jsonify({'followed': o2mHandler.spotifyHandler.is_artist_followed(uri)})
        except Exception as e:
            return jsonify({'followed': None, 'error': str(e)})

    # ─── Playlists : liste éditable + appartenance + add/remove ───
    @api.route('/api/playlists')
    def api_playlists():
        from flask import jsonify
        owner = getattr(o2mHandler, 'username', None)
        try:
            return jsonify(o2mHandler.dbHandler.get_playlists_for_select(owner_id=owner))
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @api.route('/api/track_playlists')
    def api_track_playlists():
        from flask import jsonify
        uri = (o2mHandler.get_spotify_uri(request.args.get('uri')) or '').strip()
        if not uri:
            return jsonify([])
        try:
            return jsonify(o2mHandler.dbHandler.get_playlists_with_track(uri))
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @api.route('/api/track_playlist', methods=['POST'])
    @require_edit_auth
    def api_track_playlist():
        from flask import jsonify
        data = request.get_json(silent=True) or {}
        # The canonical uri, like every other track-scoped write: a track Mopidy plays
        # from its download is reported as file://..., which Spotify cannot add to a
        # playlist and the cache does not know ("Big Iron", 2026-09-24).
        uri = (o2mHandler.get_spotify_uri((data.get('uri') or '').strip()) or '').strip()
        pid = (data.get('playlist_id') or '').strip()
        action = (data.get('action') or '').strip()
        if not uri or not pid or action not in ('add', 'remove'):
            return jsonify({'error': 'uri, playlist_id, action(add|remove) required'}), 400
        playlist_uri = f'spotify:playlist:{pid}'
        try:
            if action == 'add':
                o2mHandler.spotifyHandler.add_tracks_playlist(
                    getattr(o2mHandler, 'username', None), playlist_uri, [uri])
                o2mHandler.dbHandler.save_playlist_track(pid, uri)
            else:
                o2mHandler.spotifyHandler.remove_tracks_playlist(playlist_uri, [uri])
                o2mHandler.dbHandler.remove_playlist_track(pid, uri)
            try:
                o2mHandler.dbHandler.create_playlist_log(
                    uri, playlist_uri, action, username=getattr(o2mHandler, 'username', None))
            except Exception:
                pass
            return jsonify({'ok': True, 'uri': uri, 'playlist_id': pid, 'action': action})
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @api.route('/api/genres')
    def api_genres():
        from flask import jsonify
        return jsonify(o2mHandler.dbHandler.get_genres_with_counts())

    def _channel_name(stat):
        """The show/feed an episode belongs to. Persisted (unlike Source, which is
        strict live provenance), so it stays meaningful outside the running mix."""
        cid = getattr(stat, 'channel_id', None) if stat else None
        if not cid:
            return ''
        try:
            from o2m_core.o2mmodels import PodcastChannel
            ch = PodcastChannel.get_or_none(PodcastChannel.id == cid)
            if ch and (ch.title or '').strip():
                return ch.title.strip()
        except Exception:
            pass
        return ''

    def _channel_uri(stat, uri):
        """What opens the channel view for this item (the line that plays the
        channel): a feed episode carries it in its own uri, anything else goes
        through Track.channel_id."""
        if (uri or '').startswith('podcast+'):
            return uri.split('#', 1)[0]
        cid = getattr(stat, 'channel_id', None) if stat else None
        if not cid:
            return ''
        try:
            from o2m_core.o2mmodels import PodcastChannel
            ch = PodcastChannel.get_or_none(PodcastChannel.id == cid)
            if ch:
                if (ch.box_line or '').strip():
                    return ch.box_line.strip()
                if ch.feed_url:
                    return 'podcast+' + ch.feed_url
                if ch.kind == 'yt':          # keyed by its uploads line
                    return ch.id
        except Exception:
            pass
        return ''

    def _played_when(stat):
        # last_read_date is also stamped on rows that were never read (2026-10-11:
        # 56,158 of the 84,627 dated tracks have read_count 0 — a row opened when
        # the track was queued or cached). Only a counted read is a "last played".
        if not stat or not (getattr(stat, 'read_count', 0) or 0):
            return None
        return getattr(stat, 'last_read_date', None)

    def _last_played(stat):
        when = _played_when(stat)
        if not when:
            return ''
        try:
            return bdir.to_local(when).strftime('%Y-%m-%d %H:%M')
        except Exception:
            return ''

    def _last_played_ts(stat):
        when = _played_when(stat)
        if not when:
            return None
        try:
            import datetime as _dt
            if when.tzinfo is None:                  # stored UTC, read back naive
                when = when.replace(tzinfo=_dt.timezone.utc)
            return int(when.timestamp())
        except Exception:
            return None

    @api.route('/api/track_info')
    def api_track_info():
        from flask import jsonify
        # Canonical uri, for the same reason as /api/track_status above.
        uri = o2mHandler.get_spotify_uri(request.args.get('uri'))
        if not uri:
            return jsonify({})
        try:
            stat = o2mHandler.dbHandler.get_stat_by_uri(uri)
            _, info = o2mHandler.track_info_for_uri(uri)
            library = (info.get('library_display') if info else None) or (str(stat.in_library) if stat and stat.in_library else '')
            # Classification for display: the LIVE box context (_track_info) wins over
            # the stored stat — a stat can lag/mis-tag (e.g. a podcast served from an
            # info box that got written 'new'). Fall back to the stat, then to a
            # uri-derived type so a podcast/info stream never shows the music 'new'.
            live_ot = str(info.get('option_type')) if (info and info.get('option_type')) else None
            db_ot   = str(stat.option_type) if stat else None
            # The PERSISTED status is authoritative for the badge, so /api/track_info
            # matches /api/track_status (the now-playing status line, which reads the
            # DB): the live box context a track is currently SERVED from — e.g. a
            # favourite drawn from a playlist source, or a promoted track replayed as
            # a reco — must never override nor downgrade its stored lifecycle status.
            # The live tag is only a fallback when no stat row exists; spoken content
            # is corrected by the URI guard just below regardless.
            opt = db_ot or live_ot
            # Spoken content never shows a music tag: a podcast/video URI carrying a
            # music type (new/library/favorites/incoming/…) is displayed as 'podcast'
            # ('info' is kept — it's a legitimate spoken classification).
            if o2mHandler._is_spoken_uri(uri) and opt not in ('info', 'podcast'):
                opt = 'podcast'
            if not opt:
                opt = 'new'

            # Source = strict live provenance: the box/source the track is CURRENTLY
            # served from this session (_track_info.library_display) — only. No
            # persisted/derived fallback → '' (shown as '—') when the track isn't in
            # the running mix. Status already carries the persisted state; this keeps
            # the two rows a clean dichotomy (Status = persisted, Source = live).
            # `_clean_source` just normalises the label ('Reco After Track' → 'Reco
            # after track', 'album:X' → 'Album: X', drops the '0' junk…). A colon and
            # not a '·': the row joins its fields with '·', and a label carrying the
            # same separator read as two fields.
            def _clean_source(raw):
                s = (raw or '').strip()
                if s in ('', '0', 'None'):
                    return ''
                low = s.lower()
                if 'reco' in low:
                    return 'Reco after track'
                if low in ('history', 'o2m:history'):
                    return 'History'
                if low == 'spotify:library':
                    return 'Saved on Spotify'
                if low in ('favorites', 'o2m:favorites', 'spotify:favorites'):
                    return 'Favorites'
                if low == 'o2m:newrecent':
                    return 'New in library'
                if low == 'o2m:newnotcompleted':
                    return 'Not finished'
                for pfx, lbl in (('album:', 'Album'), ('playlist:', 'Playlist'), ('artist:', 'Artist'), ('tag:', 'Tag')):
                    if s.startswith(pfx):
                        return f'{lbl}: ' + s.split(':', 1)[1].strip()
                return s
            source = _clean_source(info.get('library_display') if info else None)
            # Spoken content carries no library link to derive a name from (a podcast
            # box holds feeds, not a Spotify playlist), so library_display stayed
            # empty and Source always read '—'. The box currently serving the track
            # IS its live provenance, and _track_info already knows which one — so
            # fall back to its name. Still strictly live: nothing persisted.
            if not source and info and info.get('box_id'):
                try:
                    source = o2mHandler.box_label(info['box_id'])
                except Exception:
                    pass

            # `local_uri` means THIS instance holds this track as a file — spotdl
            # put it in the cache, or it is local media. It is what _resolve_uri
            # substitutes into the tracklist, so the audio comes off the disk
            # instead of being streamed. (It says nothing about a phone's own
            # offline copy, which lives in the device's IndexedDB and is
            # deliberately never written here.) The row and the panel both name
            # it, so it stops being a bare 'local' chip nobody could decode.
            # Asked through get_local_uri, not read off the row: the column is
            # the SHARED pool's answer, and on an instance with its own disk it
            # names a path that is not there (see offline.cache_pool).
            has_file = bool(o2mHandler.dbHandler.get_local_uri(uri)) if stat else False
            if uri.startswith(('local:', 'file:')):
                has_file = True
            return jsonify({
                'option_type':    opt,
                # The header truncates the title to one line; every detail view is
                # where it must be readable whole, so it travels with the payload.
                'name':           (getattr(stat, 'name', None) or '') if stat else '',
                'local':          has_file,
                'read_end':       round(float(stat.read_end), 2) if stat else 0.0,
                'read_count_end': int(stat.read_count_end) if stat else 0,
                'mood':           str(stat.mood) if stat and stat.mood and stat.mood != '_' else None,
                'energy':         round(float(stat.energy), 3) if stat and stat.energy is not None else None,
                'valence':        round(float(stat.valence), 3) if stat and stat.valence is not None else None,
                'popularity':     round(float(stat.popularity), 3) if stat and stat.popularity is not None else None,
                'liked':          bool(stat.liked) if stat else False,
                'disliked':       bool(getattr(stat, 'disliked', 0)) if stat else False,
                'library':        library,
                'source':         source,
                'published':      (getattr(stat, 'published_at', None) or '') if stat else '',
                'channel':        _channel_name(stat),
                'channel_uri':    _channel_uri(stat, uri),
                # When it was last read (any play past the 5% artefact threshold,
                # skips included), in LOCAL time: the database keeps UTC.
                'last_played':    _last_played(stat),
                # The same instant as epoch seconds, for the page's "3 days ago".
                'last_played_ts': _last_played_ts(stat),
            })
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @api.route('/api/play_next')
    def api_play_next():
        """Queue a track right after the current one, with O2M's live URI
        adaptation (swap a Spotify track for its cached local file when present,
        recording the local→spotify mapping for stats) — same path O2M uses when
        it fills the tracklist, so externally-cached content is used live."""
        from flask import jsonify
        # An insert landing between two adds of a running fill (another device,
        # the remote's ALL) is placed against a queue about to change under it.
        if o2mHandler.is_filling():
            return jsonify({'error': 'The queue is being filled — one moment', 'status': 'busy'}), 409
        uris_in = request.args.getlist('uri')  # one or many uri= params (album/artist queue)
        if not uris_in:
            return jsonify({'error': 'uri required'}), 400
        try:
            m = o2mHandler.mopidyHandler
            tl_length = m.tracklist.get_length()
            # Insert right after the currently playing track. Prefer the current
            # tl_track (reliable while playing); fall back to tracklist.index(),
            # then to the end of the tracklist if nothing is playing.
            at = None
            try:
                cur_tl = m.playback.get_current_tl_track()
                if cur_tl is not None:
                    ci = m.tracklist.index(cur_tl)
                    if isinstance(ci, int):
                        at = ci + 1
            except Exception:
                at = None
            if at is None:
                idx = m.tracklist.index()
                at = (idx + 1) if isinstance(idx, int) else tl_length
            resolved = o2mHandler._resolve_uris(uris_in)
            if not resolved:
                return jsonify({'error': 'unresolved uri'}), 400
            added = m.tracklist.add(uris=resolved, at_position=at)
            tlid = None
            try: tlid = added[0].tlid
            except Exception: pass
            return jsonify({'ok': True, 'at_position': at, 'count': len(resolved), 'tlid': tlid})
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    def _spotify_id(uri):
        return uri.split(':')[-1] if uri and ':' in uri else (uri or '')

    @api.route('/api/album_info')
    def api_album_info():
        """Album detail served from the O2M DB cache (Album + Track.album_id +
        TrackArtist). Returns {cached: False} when the album isn't in the DB so the
        client can fall back to a live Spotify lookup."""
        from flask import jsonify
        aid = _spotify_id(request.args.get('uri'))
        try:
            d = o2mHandler.dbHandler.get_album_detail(aid)
            if d and not d.get('partial'):
                d['cached'] = True
                return jsonify(d)
            # Incomplete or missing in cache → lazy backfill from Spotify into the DB,
            # then re-read so this album is fully cache-served from now on.
            try:
                o2mHandler.spotifyHandler.backfill_album(aid)
            except Exception as e:
                print(f"album backfill error: {e}")
            d2 = o2mHandler.dbHandler.get_album_detail(aid)
            if d2:
                d2['cached'] = True
                d2['backfilled'] = True
                return jsonify(d2)
            return jsonify({'cached': False})
        except Exception as e:
            return jsonify({'cached': False, 'error': str(e)})

    @api.route('/api/artist_info')
    def api_artist_info():
        """Artist detail served from the O2M DB cache (Artist + TrackArtist +
        AlbumArtist + ArtistGenre). {cached: False} → client falls back to Spotify."""
        from flask import jsonify
        aid = _spotify_id(request.args.get('uri'))
        try:
            d = o2mHandler.dbHandler.get_artist_detail(aid)
            if not d:
                return jsonify({'cached': False})
            d['cached'] = True
            return jsonify(d)
        except Exception as e:
            return jsonify({'cached': False, 'error': str(e)})

    @api.route('/mood')
    def mood_ui():
        # Primary mood UI (design-system version, formerly mood2.html).
        from flask import send_from_directory
        return send_from_directory('static', 'mood.html')

    @api.route('/basic')
    def basic_ui():
        # Basic view (default on mobile): same page, the client switches to
        # basic mode based on the /basic path — no separate file to maintain.
        from flask import send_from_directory
        return send_from_directory('static', 'mood.html')

    @api.route('/api/basic_boxes')
    def api_basic_boxes():
        """Pinned boxes grouped for the /basic view actuators. Read-only —
        categories: music (the auto box: data has an 'auto:' line), podcast/info
        (by option_type), radio (data carries direct audio-stream URLs).
        Cascade boxes (data has uncommented 'box:' include lines — composite
        scenarios like auto_morning) are excluded: an actuator only drives
        direct sources, and a cascade would light other actuators as a side
        effect (e.g. Info pulling in the auto box)."""
        from flask import jsonify
        o2mHandler.check_active_boxes_health()  # transitional watchdog, see docstring
        try:
            active_uids = {b.uid for b in o2mHandler.activeboxs}
            out = {}
            for cat, boxes in o2mHandler.get_basic_categories().items():
                rows = []
                for box in boxes:
                    lr = box.get('last_read_date')
                    try:
                        lr = lr.timestamp() if hasattr(lr, 'timestamp') else (float(lr) if lr else 0)
                    except Exception:
                        lr = 0
                    rows.append({'uid': box['uid'], 'description': box.get('description'),
                                 'active': box['uid'] in active_uids, 'last_read': lr})
                out[cat] = rows
            out['limit'] = o2mHandler.max_results   # fill target for multi-source categories
            # What each actuator shows: read from the ACTIVE boxes, not from the
            # pinned ones above (o2mHandler.active_categories).
            on = o2mHandler.active_categories()
            out['on'] = {c: c in on for c in ('music', 'podcast', 'info', 'radio')}
            return jsonify(out)
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @api.route('/api/basic_toggle')
    def api_basic_toggle():
        """Atomic actuator action for the /basic view: one request activates
        (meta_fill: sources drawn recency × chance up to the limit) or deactivates
        (meta_remove) a whole category server-side — the client no longer loops box
        by box, so a page reload or phone lock can't leave a partial state."""
        from flask import jsonify
        cat = request.args.get('cat')
        mode = request.args.get('mode', 'add')
        if cat not in ('music', 'podcast', 'info', 'radio'):
            return jsonify({'error': 'cat must be music|podcast|info|radio'}), 400
        try:
            with o2mHandler.filling():
                if mode == 'remove':
                    return jsonify({'ok': True, 'removed': o2mHandler.meta_remove(cat)})
                return jsonify({'ok': True, 'gained': o2mHandler.meta_fill(cat)})
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @api.route('/api/basic_all')
    def api_basic_all():
        """The Basic view's ALL button, server-side, for callers with no page — the
        IR remote's centre key (irexec → curl). Same rule as toggleBasicAll: any
        category on → everything off; nothing on → every category on, in a random
        order (a fixed one always opened on music), then playback started.
        Categories with no box are left out, as the button leaves them out."""
        from flask import jsonify
        try:
            return jsonify(o2mHandler.toggle_all('toggle'))
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @api.route('/api/event', methods=['POST'])
    def api_event():
        """Playback event pushed in-process by the Mopidy-O2M extension.

        The alternative to the websocket listener: the extension receives the
        event as a method call inside Mopidy and POSTs it here, so there is no
        socket to drop, no reconnection to get wrong and no model marker to
        deserialise — the three things that have each silently killed stats and
        refill while playback carried on.

        Accepted always, dispatched only when this instance is configured to
        take events over HTTP (O2M_EVENT_SOURCE=http). Otherwise the websocket
        listener is authoritative and this reports dispatched=false, so the two
        transports can both be live without double-counting a play.
        """
        from flask import jsonify
        payload = request.get_json(silent=True) or {}
        name = payload.get('event')
        if name not in _EVENT_HANDLERS and name not in (
            'track_playback_started', 'track_playback_ended', 'track_playback_paused'
        ):
            return jsonify({'error': f'unknown event {name!r}'}), 400

        if _EVENT_SOURCE != 'http':
            return jsonify({'ok': True, 'dispatched': False, 'source': _EVENT_SOURCE})

        handler = _EVENT_HANDLERS.get(name)
        if handler is None:
            # No handlers registered at all — this instance has no Spotify
            # config, so it never listened for these events on any transport.
            return jsonify({'ok': True, 'dispatched': False, 'reason': 'no handlers'})

        # Rebuild just enough of the event shape the handlers read: event name,
        # tl_track.tlid, tl_track.track.{uri,name,length,track_no} and
        # time_position. SimpleNamespace rather than a Mopidy model on purpose —
        # the API must not depend on Mopidy's model classes.
        from types import SimpleNamespace
        tl = payload.get('tl_track') or {}
        tr = tl.get('track') or {}
        if not tr.get('uri'):
            return jsonify({'error': 'tl_track.track.uri is required'}), 400
        event = SimpleNamespace(
            event=name,
            time_position=payload.get('time_position') or 0,
            tl_track=SimpleNamespace(
                tlid=tl.get('tlid'),
                track=SimpleNamespace(
                    uri=tr.get('uri'),
                    name=tr.get('name'),
                    length=tr.get('length'),
                    track_no=tr.get('track_no'),
                ),
            ),
        )
        try:
            handler(event)
        except Exception as e:
            # Never 500 back into Mopidy's sender thread for a stats failure:
            # report it and let playback carry on.
            print(f"api_event({name}) failed: {e}")
            return jsonify({'ok': False, 'dispatched': False, 'error': str(e)}), 200
        return jsonify({'ok': True, 'dispatched': True})

    @api.route('/mood2')
    def mood2_ui():
        # Transitional alias → same as /mood (kept so existing test links don't 404).
        from flask import send_from_directory
        return send_from_directory('static', 'mood.html')

    @api.route('/mood_legacy')
    def mood_legacy_ui():
        # Archived pre-design-system UI, unplugged from the default route but kept
        # reachable here if ever needed.
        from flask import send_from_directory
        return send_from_directory('static', 'mood_legacy.html')

    @api.route('/sw.js')
    def service_worker():
        # Servi depuis la racine pour que le scope du service worker couvre tout
        # le site (/mood inclus). Ne s'enregistrera qu'en HTTPS (cf. sw.js).
        from flask import send_from_directory
        resp = send_from_directory('static', 'sw.js')
        resp.headers['Content-Type'] = 'application/javascript'
        resp.headers['Service-Worker-Allowed'] = '/'
        resp.headers['Cache-Control'] = 'no-cache'
        return resp

    @api.route('/api/client_config')
    def api_client_config():
        from flask import jsonify, request as req
        # Behind Caddy (HTTPS): route the WebSockets through the domain as wss
        # (Mopidy under /mopidy/ws, Snapcast under /snapcast) to avoid mixed-content.
        # On direct LAN access (HTTP): keep the direct ports.
        host = (req.headers.get('X-Forwarded-Host') or req.host).split(':')[0]
        # Snapcast is only relevant when Mopidy's audio output is routed to the
        # snap fifo (AUDIO_OUTPUT contains 'snapfifo'/'snapcast'). Otherwise we omit
        # the snap_* URLs so the client hides the Snapcast button.
        audio_output = os.environ.get('AUDIO_OUTPUT', '').lower()
        snap_enabled = ('snapfifo' in audio_output) or ('snapcast' in audio_output)
        # Same env var the Iris sidebar uses (mopidy/entrypoint.sh O2M_BACKOFFICE_URI),
        # so the mood UI's footer link stays in sync with whatever this instance points to.
        backoffice_url = os.environ.get('O2M_BACKOFFICE_URI') or None
        if req.headers.get('X-Forwarded-Proto', '') == 'https':
            cfg = {'mopidy_ws_url': f'wss://{host}/mopidy/ws', 'backoffice_url': backoffice_url}
            if snap_enabled:
                cfg['snap_url']    = f'https://{host}/snapcast'
                cfg['snap_ws_url'] = f'wss://{host}/snapcast'
            return jsonify(cfg)
        snap_port = os.environ.get('PORT_SNAPSERVER_HTTP', '6693')
        mopidy_port = os.environ.get('PORT_MOPIDY', '6680')
        cfg = {'mopidy_ws_url': f'ws://{host}:{mopidy_port}/mopidy/ws', 'backoffice_url': backoffice_url}
        if snap_enabled:
            cfg['snap_url']    = f'http://{host}:{snap_port}'
            cfg['snap_ws_url'] = f'ws://{host}:{snap_port}'
        return jsonify(cfg)

    @api.route('/tag_features')
    def tag_features_ui():
        from flask import send_from_directory
        return send_from_directory('static', 'tag_features.html')

    @api.route('/api/tag_features', methods=['GET'])
    def api_tag_features_get():
        from flask import jsonify
        filter_type = request.args.get('filter')  # all / noise / mood / feature / unknown
        if filter_type == 'unknown':
            tags = o2mHandler.dbHandler.get_unknown_tags(limit=200)
            return jsonify([{'tag': t} for t in tags])
        return jsonify(o2mHandler.dbHandler.get_all_tag_features(filter_type=filter_type))

    @api.route('/api/tag_features', methods=['POST'])
    def api_tag_features_post():
        from flask import jsonify
        data = request.get_json(force=True) or {}
        tag = data.get('tag', '').strip()
        if not tag:
            return jsonify({'error': 'tag required'}), 400
        ok = o2mHandler.dbHandler.upsert_tag_feature(
            tag,
            energy=data.get('energy'),
            valence=data.get('valence'),
            mood=data.get('mood') or None,
            is_noise=int(data.get('is_noise', 0)),
        )
        if ok:
            o2mHandler.spotifyHandler._reload_tag_features()
        return jsonify({'ok': ok})

    @api.route('/api/tag_features/<path:tag>', methods=['DELETE'])
    def api_tag_features_delete(tag):
        from flask import jsonify
        ok = o2mHandler.dbHandler.delete_tag_feature(tag)
        if ok:
            o2mHandler.spotifyHandler._reload_tag_features()
        return jsonify({'ok': ok})

    @api.route('/api/stats/mood')
    def api_stats_mood():
        from flask import jsonify
        try:
            return jsonify(o2mHandler.dbHandler.get_stats_mood())
        except Exception as e:
            return jsonify({'error': str(e), 'mood_distribution': {}, 'scatter': []}), 500

    # ── Duplicate tracks: proposals and merges (o2m_core/duplicates.py) ─────
    _dup_memo = {'at': 0.0, 'groups': None}

    def _dup_groups(fresh=False):
        import time as _t
        if fresh or _dup_memo['groups'] is None or _t.monotonic() - _dup_memo['at'] > 300:
            from o2m_core import duplicates as _dup
            db = o2mHandler.dbHandler
            _dup_memo['groups'] = _dup.find_groups(
                db.duplicate_rows(), aliased=db.track_alias_map(ttl=0).keys(),
                dismissed=db.dismissed_duplicate_keys())
            _dup_memo['at'] = _t.monotonic()
        return _dup_memo['groups']

    @api.route('/api/duplicates')
    def api_duplicates():
        """Groups of uris that look like one recording (same title, same main
        artist, same length), at least one of them played — most played first.
        Paged: ?limit=&offset=. `merged` lists what was merged, for undo."""
        from flask import jsonify
        try:
            limit = max(1, min(int(request.args.get('limit') or 20), 100))
            offset = max(0, int(request.args.get('offset') or 0))
        except ValueError:
            limit, offset = 20, 0
        db = o2mHandler.dbHandler
        try:
            from types import SimpleNamespace
            groups = _dup_groups(fresh=request.args.get('fresh') == '1')
            page = groups[offset:offset + limit]
            albums, artists = db.names_for({m['album_id'] for g in page for m in g if m.get('album_id')},
                                           {m['artist'] for g in page for m in g})
            out = [{
                'name': g[0]['name'],
                'artist': artists.get(g[0]['artist'], ''),
                'tracks': [{
                    'uri': m['uri'], 'name': m['name'], 'album': albums.get(m.get('album_id'), ''),
                    'length': m.get('duration_ms'), 'plays': m.get('read_count') or 0,
                    'complete': m.get('read_count_end') or 0, 'liked': bool(m.get('liked')),
                    # The raw query hands the stored epoch back as an int.
                    'last_played_ts': (int(m['last_read_date']) if isinstance(m['last_read_date'], (int, float))
                                       and m['read_count'] else
                                       _last_played_ts(SimpleNamespace(read_count=m['read_count'],
                                                                       last_read_date=m['last_read_date'])))
                } for m in g],
            } for g in page]
            return jsonify({'total': len(groups), 'offset': offset, 'groups': out})
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @api.route('/api/duplicates/merge', methods=['POST'])
    @require_edit_auth
    def api_duplicates_merge():
        """{keep, others: [uri]} — fold the others into keep (counters, play log)
        and read them as keep from now on."""
        from flask import jsonify
        d = request.get_json(silent=True) or {}
        keep, others = (d.get('keep') or '').strip(), [u for u in (d.get('others') or []) if u]
        if not keep or not others:
            return jsonify({'error': 'keep and others required'}), 400
        try:
            merged = o2mHandler.dbHandler.merge_tracks(keep, others)
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        except Exception as e:
            return jsonify({'error': str(e)}), 500
        _dup_memo['groups'] = None
        return jsonify({'ok': True, 'keep': keep, 'merged': others,
                        'plays': merged.get('read_count')})

    @api.route('/api/duplicates/unmerge', methods=['POST'])
    @require_edit_auth
    def api_duplicates_unmerge():
        """{uri} — undo the merge of that version."""
        from flask import jsonify
        uri = ((request.get_json(silent=True) or {}).get('uri') or '').strip()
        try:
            keep = o2mHandler.dbHandler.unmerge_track(uri)
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        except Exception as e:
            return jsonify({'error': str(e)}), 500
        _dup_memo['groups'] = None
        return jsonify({'ok': True, 'uri': uri, 'keep': keep})

    @api.route('/api/duplicates/auto', methods=['POST'])
    @require_edit_auth
    def api_duplicates_auto():
        """Run the certain merges now (same ISRC) instead of waiting for the
        next start. Reads at most 100 ISRCs per call (~2 min): the app's
        Development-Mode quota is app-wide, see auto_merge_duplicates."""
        from flask import jsonify
        try:
            r = o2mHandler.auto_merge_duplicates()
        except Exception as e:
            return jsonify({'error': str(e)}), 500
        _dup_memo['groups'] = None
        return jsonify({'ok': True, **r})

    @api.route('/api/duplicates/dismiss', methods=['POST'])
    @require_edit_auth
    def api_duplicates_dismiss():
        """{uris} — these are not one recording; stop proposing them together."""
        from flask import jsonify
        uris = [u for u in ((request.get_json(silent=True) or {}).get('uris') or []) if u]
        if len(uris) < 2:
            return jsonify({'error': 'two uris or more required'}), 400
        key = o2mHandler.dbHandler.dismiss_duplicates(uris)
        _dup_memo['groups'] = None
        return jsonify({'ok': True, 'key': key})

    def _favorite_episode_rows():
        """The favourite episodes with an address a person can open: what the CSV
        and the public page both show. Raises on a database error."""
        from concurrent.futures import ThreadPoolExecutor
        from o2m_core import favexport, offline, radiofrance
        episodes = o2mHandler.dbHandler.get_favorite_episodes()
        feed_of = lambda e: e['uri'][len('podcast+'):].partition('#')[0]
        podcasts = [e for e in episodes if e['uri'].startswith('podcast+')]
        # One fetch per feed, side by side: a slow feed costs its own timeout once.
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(offline.feed_enclosures, {feed_of(e) for e in podcasts}))
        audio = {e['uri']: offline.episode_media_url(e['uri'])[0] for e in podcasts}
        # An episode gone from its rolling feed still has its page at Radio France.
        gone = {}
        for e in podcasts:
            if not audio[e['uri']] and e['episode_key']:
                gone.setdefault(feed_of(e), set()).add(e['episode_key'])
        pages = radiofrance.episode_pages(o2mHandler._rf_api_key, gone)
        return [{'uri': e['uri'], 'name': e['name'], 'channel': e['channel'],
                 'type': e['type'], 'published': e['published_at'],
                 'duration': favexport.duration_label(e['duration_ms']),
                 'liked': (bdir.to_local(e['liked_at']).strftime('%Y-%m-%d %H:%M')
                           if e['liked_at'] else ''),
                 'plays': e['read_count'],
                 'link': favexport.media_link(e['uri'], audio.get(e['uri'])
                                              or pages.get(e['episode_key']))}
                for e in episodes]

    @api.route('/api/export/favorite_episodes')
    def api_export_favorite_episodes():
        """The favourite episodes as a CSV download (the Favourite episodes view)."""
        from flask import Response, jsonify
        from o2m_core import favexport
        try:
            rows = _favorite_episode_rows()
        except Exception as e:
            return jsonify({'error': str(e)}), 500
        return Response(favexport.to_csv(rows).encode('utf-8'),
                        mimetype='text/csv', headers={
                            'Content-Disposition': f'attachment; filename="{favexport.FILENAME}"'})

    _FAV_SHARE_KEY = 'favorites_share_generation'
    _FAV_LIST_TTL = 600
    _fav_list_memo = {'at': 0, 'body': None}
    _fav_share_secret = _edit_secret()

    @api.route('/api/share/favorite_episodes', methods=['POST'])
    @require_edit_auth
    def api_share_favorite_episodes():
        """{rotate} — the public address of the favourite episodes, opened on the
        first ask. Rotating gives a new one and the old one stops answering."""
        from flask import jsonify
        from o2m_core import favexport
        db = o2mHandler.dbHandler
        generation = db.get_cache_meta(_FAV_SHARE_KEY)[0] or 0
        if not generation or (request.get_json(silent=True) or {}).get('rotate'):
            generation += 1
            db.set_cache_meta(_FAV_SHARE_KEY, generation)
        return jsonify({'path': '/share/favorites/' + favexport.share_token(_fav_share_secret, generation)})

    @api.route('/share/favorites/<token>')
    def share_favorite_episodes(token):
        """The public list, as JSON: no login, the token in the address is the only
        key (Caddy lets this path through). Built at most every 10 min, so a reader
        neither waits for the feeds nor can make us fetch them."""
        import time
        from flask import Response
        from o2m_core import favexport
        generation = o2mHandler.dbHandler.get_cache_meta(_FAV_SHARE_KEY)[0]
        if not favexport.share_token_ok(token, _fav_share_secret, generation):
            return Response(status=404)
        if not _fav_list_memo['body'] or time.time() - _fav_list_memo['at'] > _FAV_LIST_TTL:
            try:
                listing = favexport.public_list(_favorite_episode_rows())
                _fav_list_memo.update(body=json.dumps(listing, ensure_ascii=False), at=time.time())
            except Exception as e:
                print(f'share_favorite_episodes: {e}')
                if not _fav_list_memo['body']:
                    return Response(status=503)
        return Response(_fav_list_memo['body'], mimetype='application/json', headers={
            'Cache-Control': 'no-store',
            'Referrer-Policy': 'no-referrer', 'X-Robots-Tag': 'noindex, nofollow',
            'X-Content-Type-Options': 'nosniff'})

    @api.route('/api/stats/tracks')
    def api_stats_tracks():
        from flask import jsonify
        try:
            return jsonify(o2mHandler.dbHandler.get_stats_tracks())
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @api.route('/api/stats/breakdown')
    def api_stats_breakdown():
        from flask import jsonify
        try:
            return jsonify(o2mHandler.dbHandler.get_stats_breakdown())
        except Exception as e:
            return jsonify({'error': str(e), 'categories': [], 'totals': {}}), 500

    @api.route('/api/stats/playlist_log')
    def api_stats_playlist_log():
        from flask import jsonify, request as req
        try:
            limit = int(req.args.get('limit', 100))
        except Exception:
            limit = 100
        limit = max(1, min(limit, 1000))
        try:
            return jsonify(o2mHandler.dbHandler.get_playlist_log(limit))
        except Exception as e:
            return jsonify({'error': str(e), 'log': []}), 500

    @api.route('/stats')
    def stats_ui():
        from flask import send_from_directory
        return send_from_directory('static', 'stats.html')

    @api.route('/duplicates')
    def duplicates_ui():
        from flask import send_from_directory
        return send_from_directory('static', 'duplicates.html')

    @api.route('/api/mopidy_rpc', methods=['POST'])
    def api_mopidy_rpc():
        from flask import jsonify, request as req
        import urllib.request, urllib.error
        body = req.get_data()
        try:
            r = urllib.request.urlopen(
                urllib.request.Request(mopidy.http_url, data=body,
                    headers={'Content-Type': 'application/json'}), timeout=5)
            return r.read(), 200, {'Content-Type': 'application/json'}
        except urllib.error.URLError as e:
            return jsonify({'error': str(e)}), 502

    @api.route('/api/mopidy_image')
    def api_mopidy_image():
        from flask import request as req, redirect as redir
        import urllib.request
        uri = req.args.get('uri', '')
        if not uri:
            return '', 404
        if uri.startswith('http'):
            return redir(uri)
        base = mopidy.http_url.replace('/mopidy/rpc', '')
        try:
            r = urllib.request.urlopen(base + uri, timeout=5)
            ct = r.headers.get('Content-Type', 'image/jpeg')
            return r.read(), 200, {'Content-Type': ct}
        except Exception:
            return '', 404

    # ─── Offline: bytes for a listening device ────────────────────────────────
    # See o2m_core/offline.py for why this exists at all and what it can and
    # cannot serve. The short version: a phone can only hold a track the server
    # holds as a FILE, so music goes through spotdl's cache and spoken content
    # is streamed back from its feed.

    def _offline_meta(uri, spoken):
        """What the device player needs to play an item the way the server would:
        the channel's pre-roll skip and volume boost, and whether a spoken item
        was already heard to the end (`read_count_end`, what the server's own
        pools read) — the device neither downloads nor keeps those first."""
        # `cat` files the item under a Basic actuator offline: music, podcast or
        # info, as the server classifies it (Track.option_type for spoken items).
        out = {'ad_skip': 0, 'volume_boost': 0, 'finished': False,
               'cat': 'podcast' if spoken else 'music'}
        if not spoken:
            return out
        try:
            out['ad_skip'] = int(o2mHandler.ad_skip_ms(uri) or 0)
        except Exception:
            pass
        try:
            out['volume_boost'] = int(o2mHandler.volume_boost_pct(uri) or 0)
        except Exception:
            pass
        try:
            if o2mHandler.dbHandler.stat_exists(uri):
                stat = o2mHandler.dbHandler.get_stat_by_uri(uri)
                out['finished'] = int(getattr(stat, 'read_count_end', 0) or 0) > 0
                # Where the server left off. Deliberately NOT in the dict above:
                # absent means "nothing known here", 0 means "the start", and the
                # device has to tell those apart before it overwrites a bookmark
                # of its own. `plan` computes the same value from the same row;
                # this is what carries it to /offline/meta, which refreshed every
                # other per-item fact and not this one — so an episode advanced on
                # the server after its download was never caught up with.
                out['position'] = int(getattr(stat, 'read_position', 0) or 0)
                # A favourite episode is kept in the device's folder copy even
                # once the device itself lets go of it.
                out['liked'] = bool(getattr(stat, 'liked', 0))
                if (getattr(stat, 'option_type', '') or '') == 'info':
                    out['cat'] = 'info'
        except Exception:
            pass
        return out

    def _cache_place(raw, canon, spoken):
        """Where an item's file sits in the offline cache, or will: `folder`
        (under the cache root) and `file` (the name without its extension) —
        o2m_core/cachelayout.py. A file the server holds answers with where it
        IS, so the device's folder copy reproduces the server's tree."""
        from o2m_core import offline
        try:
            path = offline.local_file_for(raw if raw.startswith('file:') else canon,
                                          db=o2mHandler.dbHandler, config=o2mConf)
        except Exception:
            path = None
        root = os.path.realpath(os.path.join(offline.MUSIC_MOUNT, 'cache'))
        if path and path.startswith(root + os.sep):
            rel = os.path.relpath(path, root)
            return {'folder': os.path.dirname(rel),
                    'file': os.path.splitext(os.path.basename(rel))[0]}
        folder, stem = o2mHandler.dbHandler.cache_place(
            canon, spoken=spoken, video=spoken and not canon.startswith('podcast+'))
        return {'folder': folder, 'file': stem}

    @api.route('/api/offline/meta', methods=['POST'])
    def api_offline_meta():
        """The same settings for items the device ALREADY holds. They are read at
        download time, so a Skip intro or a Volume boost set afterwards — or an
        episode finished on the server since — never reached the device."""
        from flask import jsonify
        data = request.get_json(silent=True) or {}
        out = {}
        for u in [u for u in (data.get('uris') or []) if isinstance(u, str) and u][:2000]:
            # A file:// the server played is answered as the track it stands for,
            # and `canon` names it, so the device can find it by that uri too.
            canon = o2mHandler.get_spotify_uri(u) or u
            spoken = o2mHandler._is_spoken_uri(canon)
            out[u] = dict(_offline_meta(canon, spoken), canon=canon)
            try:
                out[u].update(_cache_place(u, canon, spoken))   # the folder copy's layout
            except Exception:
                pass
        return jsonify({'items': out})

    _BOX_ITEMS_TTL = 6 * 3600
    _BOX_ITEMS_MAX = 100
    _box_items_memo = {}

    @api.route('/api/offline/box_items')
    def api_offline_box_items():
        """What a subscribed box holds, as items a device can fetch.

        Read-only like /api/box_tracks, and the same resolution, which is why it
        is memoised: an auto box costs a real fill, and several devices ask.
        409 while a fill runs, the box lock being theirs: the device asks later."""
        import time
        from flask import jsonify
        from o2m_core import offsubs, tvcast
        uid = request.args.get('uid') or ''
        hit = _box_items_memo.get(uid)
        if hit and time.time() - hit[0] < _BOX_ITEMS_TTL:
            return jsonify(hit[1])
        if o2mHandler.is_filling():
            return jsonify({'status': 'busy'}), 409
        db = o2mHandler.dbHandler
        box = db.find_box_by_uid(uid)
        if box is None:
            return jsonify({'error': 'box not found'}), 404
        lookup = {'album': db.get_album_tracks, 'artist': db.get_artist_track_uris,
                  'playlist': db.get_playlist_track_uris,
                  'yt_playlist': lambda key: [f'yt:video:{v}' for v
                                              in tvcast.playlist_entries(key) or []]}
        uris = offsubs.expand(o2mHandler.resolve_box_uris(box, max_results=_BOX_ITEMS_MAX),
                              lambda kind, key: lookup[kind](key), _BOX_ITEMS_MAX)
        # The fill's own filter runs in add_tracks, which a resolution never reaches.
        rejected = db.disliked_uris(uris)
        uris = [u for u in uris if u not in rejected]
        meta = db.get_offline_item_meta(uris)
        def item(u):
            known = {k: v for k, v in meta.get(u, {}).items() if v}
            return {'uri': u, **tvcast.video_info.get(u.rsplit(':', 1)[-1], {}), **known}
        answer = {'uid': uid, 'name': box.description or uid,
                  'items': [item(u) for u in uris]}
        if uris:       # an empty answer may be a lock refused, not an empty box
            _box_items_memo[uid] = (time.time(), answer)
        return jsonify(answer)

    @api.route('/api/offline/plan', methods=['POST'])
    def api_offline_plan():
        """Per-uri availability for the device's download pass.

        Also the moment the queue is fed: a music track with no file is queued
        for spotdl here rather than through a separate call, because "tell me
        what you have" and "then go and get the rest" are one intent and
        splitting them let a client ask and never queue."""
        from flask import jsonify
        from o2m_core import offline
        data = request.get_json(silent=True) or {}
        uris = [u for u in (data.get('uris') or []) if isinstance(u, str) and u]
        if not uris:
            return jsonify({'items': [], 'queued': []})
        items = []
        for uri in uris[:500]:
            try:
                items.append(offline.describe(uri, db=o2mHandler.dbHandler, config=o2mConf))
            except Exception as e:
                items.append({'uri': uri, 'kind': 'other', 'state': 'unavailable',
                              'bytes': 0, 'reason': str(e)})
        # Where the server left off, and the pre-roll to skip on a fresh start.
        # Without these the device would restart every half-heard episode from
        # zero the moment it went offline — the two sides would hold the same
        # audio and disagree about where the listener is in it.
        for i in items:
            # Mopidy plays an episode the server keeps under its file:// path; the
            # device must still treat it as the episode it is (resume, settings).
            canon = o2mHandler.get_spotify_uri(i['uri']) if i['uri'].startswith('file:') else i['uri']
            if canon != i['uri'] and o2mHandler._is_spoken_uri(canon):
                i['kind'] = 'spoken'
            try:
                stat = (o2mHandler.dbHandler.get_stat_by_uri(canon)
                        if o2mHandler.dbHandler.stat_exists(canon) else None)
                i['position'] = int(getattr(stat, 'read_position', 0) or 0) if stat else 0
                i['length'] = int(getattr(stat, 'duration_ms', 0) or 0) if stat else 0
            except Exception:
                i['position'], i['length'] = 0, 0
            i.update(_offline_meta(canon, i['kind'] == 'spoken'))
            i['canon'] = o2mHandler.get_spotify_uri(canon) or canon
            try:
                i.update(_cache_place(i['uri'], i['canon'], i['kind'] == 'spoken'))
            except Exception as e:
                print(f"api_offline_plan(place {i['uri']}): {e}")

        missing = [i['uri'] for i in items if i['state'] == 'pending']
        # Relayed now, kept for next time: an episode or a video the server does
        # not hold yet is queued for spotdl's spoken worker. Not one already heard.
        keep = [i['uri'] for i in items if i['kind'] == 'spoken' and i['state'] == 'ready'
                and i.get('held') is False and not i.get('finished')]

        # Read the queue BEFORE touching it. Queueing first destroyed the very
        # answer this needs: request_offline would flip a 'failed' row back to
        # 'pending', so the give-up was reported as "still coming" and the
        # client polled it back into the queue for ever.
        try:
            states = o2mHandler.dbHandler.offline_request_states(missing)
        except Exception:
            states = {}
        max_tries = o2mHandler.dbHandler.OFFLINE_MAX_TRIES
        retry = bool(data.get('retry_failed'))
        for i in items:
            if states.get(i['uri']) == 'failed' and not retry:
                i['state'] = 'unavailable'
                i['reason'] = 'spotdl could not fetch it'

        queued = []
        if data.get('fetch_missing', True):
            try:
                queued = o2mHandler.dbHandler.request_offline(missing + keep, retry_failed=retry)
            except Exception as e:
                print(f"api_offline_plan(queue): {e}")
        # Asked for a retry but the row is spent: say so rather than promising.
        for i in items:
            if i['state'] == 'pending' and states.get(i['uri']) == 'failed' \
                    and i['uri'] not in queued:
                i['state'] = 'unavailable'
                i['reason'] = f'spotdl gave up after {max_tries} tries'
        return jsonify({'items': items, 'queued': queued})

    _YT_CHUNK = 10 * 1024 * 1024

    def _youtube_audio_response(uri):
        """A YouTube video's audio, resolved now (yt_dlp) and relayed.

        googlevideo throttles a request that asks for the whole file at once to
        roughly real-time speed, so a full download is fetched as 10 MB ranges,
        the way yt_dlp itself does (`http_chunk_size`). A Range from the client
        is passed through as is."""
        from flask import Response, jsonify, stream_with_context
        from o2m_core import webmedia
        import requests as _rq
        info = webmedia.youtube_audio(uri)
        if not info:
            return jsonify(reason=webmedia.youtube_audio_refusal(uri)), 404
        headers = dict(info.get('headers') or {})
        mime = 'audio/webm' if info.get('ext') == 'webm' else 'audio/mp4'
        rng = request.headers.get('Range')
        if rng:
            try:
                up = _rq.get(info['url'], headers=dict(headers, Range=rng),
                             stream=True, timeout=20)
            except Exception as e:
                print(f"api_audio({uri}): {e}")
                return '', 502
            out = {'Content-Type': mime, 'Accept-Ranges': 'bytes'}
            for h in ('Content-Length', 'Content-Range'):
                if up.headers.get(h):
                    out[h] = up.headers[h]
            return Response(stream_with_context(up.iter_content(65536)),
                            status=up.status_code, headers=out)

        size = int(info.get('filesize') or 0)
        try:
            first = _rq.get(info['url'], headers=dict(headers, Range=f'bytes=0-{_YT_CHUNK - 1}'),
                            stream=True, timeout=20)
            first.raise_for_status()
        except Exception as e:
            print(f"api_audio({uri}): {e}")
            # googlevideo refused the url yt_dlp was just handed.
            return jsonify(reason='youtube-blocked'), 502
        # The real size is in the first answer's Content-Range ('bytes 0-x/total').
        total = (first.headers.get('Content-Range') or '').rpartition('/')[2]
        if total.isdigit():
            size = int(total)

        def _pump():
            resp, start = first, 0
            while True:
                got = 0
                try:
                    for chunk in resp.iter_content(65536):
                        got += len(chunk)
                        yield chunk
                finally:
                    resp.close()
                start += got
                if got < _YT_CHUNK or (size and start >= size):
                    return
                resp = _rq.get(info['url'], stream=True, timeout=20,
                               headers=dict(headers, Range=f'bytes={start}-{start + _YT_CHUNK - 1}'))
                if resp.status_code not in (200, 206):
                    resp.close()
                    return
        out = {'Content-Type': mime, 'Accept-Ranges': 'bytes'}
        if size:
            out['Content-Length'] = str(size)
        return Response(stream_with_context(_pump()), status=200, headers=out)

    @api.route('/api/audio')
    def api_audio():
        """The audio bytes behind one uri: a file we hold, or an episode we fetch.

        Range is honoured for files (`send_file(conditional=True)`) because a
        media element asks for one before it will accept a stream at all. The
        remote case is a straight passthrough of the CDN's own response,
        Range header included, so a resumed download stays a resumed download.
        """
        from flask import send_file, Response, stream_with_context
        from o2m_core import offline
        from urllib.parse import urlparse
        import urllib.request as _u
        uri = (request.args.get('uri') or '').strip()
        if not uri:
            return '', 400

        path = offline.local_file_for(uri, db=o2mHandler.dbHandler, config=o2mConf)
        if path and os.path.isfile(path):
            resp = send_file(path, mimetype=offline.mime_for(path), conditional=True)
            resp.headers['Cache-Control'] = 'private, max-age=86400'
            return resp

        if offline.is_youtube_uri(uri):
            return _youtube_audio_response(uri)

        url, _size = offline.episode_media_url(uri)
        if not url:
            return '', 404
        headers = {'User-Agent': 'o2m/1.0'}
        rng = request.headers.get('Range')
        if rng:
            headers['Range'] = rng
        try:
            up = _u.urlopen(_u.Request(url, headers=headers), timeout=20)
        except Exception as e:
            print(f"api_audio({uri}): {e}")
            return '', 502
        status = getattr(up, 'status', 200) or 200
        out = {'Content-Type': up.headers.get('Content-Type')
                               or offline.mime_for(urlparse(url).path),
               'Accept-Ranges': 'bytes'}
        for h in ('Content-Length', 'Content-Range'):
            if up.headers.get(h):
                out[h] = up.headers[h]

        def _pump():
            try:
                while True:
                    chunk = up.read(65536)
                    if not chunk:
                        break
                    yield chunk
            finally:
                try:
                    up.close()
                except Exception:
                    pass
        return Response(stream_with_context(_pump()), status=status, headers=out)

    @api.route('/api/offline/plays', methods=['POST'])
    def api_offline_plays():
        """Plays that happened on a device while it had no network.

        Deliberately NOT /api/event. That path also runs
        `add_reco_after_track_read`, which appends a recommendation to the
        SERVER tracklist for every finished track — replaying an evening of
        offline listening through it would push a dozen tracks into whatever is
        playing now. Stats are the only thing an offline play can honestly
        report, so stats are the only thing this writes.

        Each play carries its own timestamp: the hourly habits are read from
        `stats_raw.read_hour`, so crediting a flush at reconnection time would
        teach the selector that the listener listens on the commute home rather
        than on the train.
        """
        from flask import jsonify
        from types import SimpleNamespace
        import datetime as _dt
        data = request.get_json(silent=True) or {}
        # Two kinds of record, and the server already treats them the same way:
        # online, `track_playback_paused` is wired to the SAME handler as
        # `ended`, so a pause is simply a play reported at its position. A
        # bookmark is therefore a play with `finished` false — it updates
        # read_position (what resume reads) without entering the raw log.
        plays = list(data.get('plays') or []) + [
            dict(b, partial=True) for b in (data.get('positions') or [])]
        written, skipped, logged = 0, 0, 0
        for p in plays[:200]:
            # A device holds a file the server played as file:// under that uri.
            uri = o2mHandler.get_spotify_uri((p.get('uri') or '').strip())
            if not uri:
                continue
            length = int(p.get('length') or 0)
            position = int(p.get('position') or 0)
            if length and position / length < 0.05:
                skipped += 1
                continue
            # Pass the track's CURRENT lifecycle state back in: update_stat_track
            # writes option_type from its argument, so an empty one would erase
            # the classification of every track played offline.
            option_type = ''
            try:
                if o2mHandler.dbHandler.stat_exists(uri):
                    option_type = o2mHandler.dbHandler.get_stat_by_uri(uri).option_type or ''
            except Exception:
                pass
            track = SimpleNamespace(uri=uri, name=p.get('name'), length=length or None,
                                    track_no=None)
            try:
                o2mHandler.update_stat_track(track, position, option_type, '')
            except Exception as e:
                print(f"api_offline_plays({uri}): {e}")
                continue
            finished = (bool(length) and (position / length) > 0.9
                        and not p.get('partial'))
            if finished and option_type not in ('hidden', 'trash'):
                when = None
                try:
                    when = _dt.datetime.fromisoformat(
                        (p.get('at') or '').replace('Z', '+00:00'))
                except Exception:
                    when = _dt.datetime.now(_dt.timezone.utc)
                try:
                    # last_play_seq follows the INSERT order, not `when` — a
                    # backdated play therefore reads as recent to the rotation
                    # cooldown. That errs towards protecting the track from
                    # coming straight back, which is the direction to err in.
                    o2mHandler.dbHandler.create_stat_raw(
                        uri, when, when.astimezone(_dt.timezone.utc).hour,
                        o2mHandler.username)
                    logged += 1
                except Exception as e:
                    print(f"api_offline_plays(raw {uri}): {e}")
            written += 1
        # `logged` is the count that entered the raw play log — the rotation
        # clock. A bookmark must never be in it: it says where someone is, not
        # that they got to the end.
        return jsonify({'ok': True, 'written': written, 'skipped': skipped,
                        'logged': logged})

    @api.route('/api/offline/storage')
    def api_offline_storage():
        """Where the server keeps the audio a device can download.

        The device's own copies are NOT described here — a page cannot be told
        where its browser put an IndexedDB, and the UI says so rather than
        inventing a path.

        Three paths for one directory, and conflating them is the classic way
        to break this: the host bind-mounts `./data/music`, mopidy sees it as
        `media_dir` (what `local_uri` records), and this container mounts it at
        MUSIC_MOUNT. All three are reported so a reader can match what they see
        in a shell to what they see in the database.
        """
        from flask import jsonify
        from o2m_core import offline
        root = offline.MUSIC_MOUNT
        cache_dir = os.path.join(root, 'cache')
        files, total = 0, 0
        for base, _dirs, names in os.walk(cache_dir):
            for n in names:
                if n.lower().endswith(('.mp3', '.m4a', '.opus', '.ogg', '.flac', '.wav')):
                    try:
                        total += os.path.getsize(os.path.join(base, n))
                        files += 1
                    except OSError:
                        pass
        try:
            registered = o2mHandler.dbHandler.count_local_tracks()
        except Exception:
            registered = None
        # The cap belongs to the spotdl service, which this container cannot
        # ask — it reads the same environment, so report what it would read.
        try:
            cap_gb = float(os.environ.get('SPOTDL_CACHE_MAX_GB', '10'))
        except ValueError:
            cap_gb = 10.0
        return jsonify({
            'mount': root,                       # as THIS container sees it
            'media_dir': offline.media_dir(o2mConf),   # as mopidy/local_uri sees it
            'cache_dir': cache_dir,
            'host_path': './data/music/cache',   # as the compose file bind-mounts it
            'env_var': 'SPOTDL_CACHE_DIR',       # where to change it
            'files': files,
            'bytes': total,
            'cap_bytes': int(cap_gb * 1024 ** 3) if cap_gb > 0 else 0,
            'cap_env_var': 'SPOTDL_CACHE_MAX_GB',
            'retention_days': int(os.environ.get('SPOTDL_CACHE_DAYS', '30') or 30),
            'registered': registered,
            'writable': os.access(root, os.W_OK),
        })

    @api.route('/api/offline/queue')
    def api_offline_queue():
        """What spotdl should fetch next. Polled by the spotdl service."""
        from flask import jsonify
        try:
            limit = max(1, min(100, int(request.args.get('limit', 25))))
        except Exception:
            limit = 25
        spoken = request.args.get('kind') == 'spoken'
        # Asking IS announcing. Nothing registers a downloader, so this call is
        # the only evidence one exists here, and `describe` reads it to answer
        # honestly instead of queueing a music track to nobody.
        from o2m_core import offline
        offline.note_queue_poll(spoken=spoken)
        rows = o2mHandler.dbHandler.offline_queue(limit, spoken=spoken)
        # Where spotdl puts each file and what it calls it: decided here, once,
        # so the cache and the device's folder copy cannot drift apart.
        for r in rows:
            try:
                r.update(_cache_place(r['uri'], r['uri'], spoken))
            except Exception as e:
                print(f"api_offline_queue(place {r['uri']}): {e}")
        return jsonify(rows)

    @api.route('/api/offline/placement', methods=['POST'])
    def api_offline_placement():
        """For files already in the cache (`local_uris`, as registered): the item
        each one stands for and the place it should have (`folder` under the
        cache root, `file` without extension). What spotdl reads to tidy a cache
        laid out another way. A file this database does not know is left out."""
        from flask import jsonify
        data = request.get_json(silent=True) or {}
        out = {}
        for lu in [u for u in (data.get('local_uris') or []) if isinstance(u, str) and u][:500]:
            try:
                canon = o2mHandler.get_spotify_uri(lu)
                if not canon or canon == lu:
                    continue
                spoken = o2mHandler._is_spoken_uri(canon)
                folder, stem = o2mHandler.dbHandler.cache_place(
                    canon, spoken=spoken, video=spoken and not canon.startswith('podcast+'))
                out[lu] = {'uri': canon, 'folder': folder, 'file': stem}
            except Exception as e:
                print(f"api_offline_placement({lu}): {e}")
        return jsonify({'items': out})

    @api.route('/api/offline/views')
    def api_offline_views():
        """The box views of the offline cache: `.m3u8` playlists under Boxes/,
        one per box, included box and source, over what this pool holds
        (DatabaseHandler.cache_views). spotdl writes them on the server's disk,
        the page in the device's folder copy."""
        from flask import jsonify
        # With the base away, the disk describes itself: the m3u8 say what each
        # box holds and `index.json` what each item is, which is the whole point
        # of having written them down. Answered in the same shape, so a reader
        # cannot tell which half of the day it is asking in.
        if not o2mHandler.dbHandler.db_available():
            return jsonify(_views_from_disk())
        try:
            views = o2mHandler.dbHandler.cache_views(
                static_only=request.args.get('static') == '1')
            # Each HELD item carries the same per-item row `plan` and `meta`
            # answer, from the same two functions — a third reader of one
            # contract rather than a third format. spotdl writes it beside the
            # views as `index.json`, which is the Pi's own `o2m-offline-inv`:
            # the m3u8 say what a box holds, the index says what each item IS,
            # and that is what lets a machine play its cache with no database
            # at all. Only held items are enriched: the index describes what is
            # on the disk, and a static line names what is not there yet.
            for u, it in (views.get('items') or {}).items():
                if not it.get('local_uri'):
                    continue
                try:
                    canon = o2mHandler.get_spotify_uri(u) or u
                    spoken = o2mHandler._is_spoken_uri(canon)
                    it.update(_offline_meta(canon, spoken), canon=canon,
                              kind='spoken' if spoken else 'music')
                    it.update(_cache_place(u, canon, spoken))
                except Exception:
                    pass        # a row short of its settings still plays
            return jsonify(views)
        except Exception as e:
            print(f"api_offline_views: {e}")
            return jsonify({'playlists': {}, 'items': {}, 'error': str(e)}), 500

    def _views_from_disk():
        """`/api/offline/views` answered by `localcache`, with no database.

        Deliberately NOT the same code as `cache_views`: that one asks which
        boxes hold what, and the answer to that is in the base. This one reads
        what was already written down — so it can only describe boxes the cache
        already has a folder for, which is exactly the honest degraded answer.
        """
        reader = o2mHandler.cache_reader()
        out = {'playlists': {}, 'items': {}, 'degraded': True}
        try:
            index = reader.index()
            for box in reader.boxes():
                for view in reader.views(box):
                    entries = reader.entries(view)
                    if not entries:
                        continue
                    key = view[:-len('.m3u8')] if view.endswith('.m3u8') else view
                    out['playlists'][key] = [e.uri for e in entries if e.uri]
                    for e in entries:
                        if e.uri and e.uri not in out['items']:
                            out['items'][e.uri] = dict(index.get(e.uri) or {},
                                                       title=e.title,
                                                       seconds=e.seconds)
        except Exception as e:
            print(f"_views_from_disk: {e}")
            out['error'] = str(e)
        return out

    @api.route('/api/offline/finished', methods=['POST'])
    def api_offline_finished():
        """Which of these cached files are spoken items heard to the end — the
        first the cache drops when it is over its ceiling (spotdl asks)."""
        from flask import jsonify
        data = request.get_json(silent=True) or {}
        files = [u for u in (data.get('local_uris') or []) if isinstance(u, str)][:20000]
        return jsonify({'finished': o2mHandler.dbHandler.finished_local_files(files)})

    @api.route('/api/offline/queue_done', methods=['POST'])
    def api_offline_queue_done():
        """spotdl reporting one request finished (or given up on)."""
        from flask import jsonify
        data = request.get_json(silent=True) or {}
        uri = (data.get('uri') or '').strip()
        if not uri:
            return jsonify({'error': 'uri required'}), 400
        # Reporting is as good a sign of life as asking. The queue is only asked
        # again once a whole batch is through, and a batch of slow downloads can
        # outlast the grace: without this, an instance whose spotdl is busy
        # working would answer that it has none.
        from o2m_core import offline
        offline.note_queue_poll(spoken=not uri.startswith('spotify:track:'))
        o2mHandler.dbHandler.offline_request_done(
            uri, ok=bool(data.get('ok', True)), note=(data.get('note') or None))
        return jsonify({'ok': True})

    #RESTART
    @api.route('/health')
    def health_check():
        return "OK", 200

    @api.route('/api/toogle_play')
    def api_toogle_play():
        o2mHandler.play_or_resume()
        return ("play !")

    @api.route('/api/initialize_playback')
    def api_initialize_playback():
        """Trigger initialize_playback on the o2m handler.

        The server determines the current time; the client should not supply the time.
        An optional `window` query param is ignored for time-of-day — server-side clock is used.
        `nobox=1` keeps unmute + resume-if-paused but never auto-launches a box.
        No view passes it any more — whether a box starts is `default_box_uid`'s
        call (the sentinel 'none' means start nothing).
        """
        try:
            nobox = request.args.get('nobox') in ('1', 'true')
            result = o2mHandler.initialize_playback(allow_box=not nobox)
            if result:
                return ("initialized")
            else:
                return ("no_action")
        except Exception as e:
            return (str(e)), 500
    
    @api.route('/api/reset_o2m')
    def api_reset_o2m():
        o2mHandler.starting_mode(True,True)
        return ("reset")

    @api.route('/api/clear_boxes')
    def api_clear_boxes():
        """Authoritatively deactivate EVERY active box server-side and clear the
        tracklist — a clean slate so the mood matrix rebuilds the auto mix.
        (starting_mode clears the tracklist but not activeboxs, and the UI only
        deactivates boxes it renders; this is the reliable empty-everything.)"""
        from flask import jsonify
        o2mHandler.activeboxs = []
        o2mHandler._box_parent = {}   # nothing left to inherit from
        try:
            o2mHandler.starting_mode(clear=True)
        except Exception as e:
            print(f"clear_boxes error: {e}")
        return jsonify({'status': 'cleared'})

    @api.route('/api/restart_o2m')
    def api_restart_o2m():
        p = subprocess.run("start_o2m.sh", shell=True, check=True)
        return ("reset")

    @api.route('/api/restart_mopidy')
    def api_restart_mopidy():
        def do_restart():
            sleep(1)
            subprocess.run(['docker', 'compose', '--profile', 'prod', 'restart', 'mopidy', 'o2m'],
                           capture_output=True)
        threading.Thread(target=do_restart, daemon=True).start()
        return ("restarting")

    @api.route('/api/clear_today_history', methods=['POST'])
    @require_edit_auth
    def api_clear_today_history():
        # POST + edit-auth: this DELETEs today's stats_raw rows. As a GET it could be
        # fired by a browser prefetcher / link preview / accidental navigation.
        o2mHandler.dbHandler.clear_today_stats_raw()
        return ("cleared")

    # Current track on the active radio (Radio France livemeta API, or ICY title).
    # Cached by the background watcher; falls back to a live fetch if not warm yet.
    @api.route('/api/radio_now_playing')
    def api_radio_now_playing():
        from flask import jsonify
        try:
            np = getattr(o2mHandler, '_radio_np', None)
            if np is None:
                np = o2mHandler.radio_now_playing()
            if not np:
                return jsonify({'playing': False})
            return jsonify({'playing': True, 'title': np.get('title', ''),
                            'artist': np.get('artist', ''), 'album': np.get('album', ''),
                            'station': np.get('station', ''), 'kind': np.get('kind', ''),
                            'source': np.get('source', ''), 'visual': np.get('visual', ''),
                            'station_logo': np.get('station_logo', '')})
        except Exception as e:
            return jsonify({'playing': False, 'error': str(e)})

    # Resolve the current radio song to a Spotify track URI (for the manual
    # favorite / add-to-playlist controls in the radio DETAILS panel).
    @api.route('/api/radio_resolve')
    def api_radio_resolve():
        from flask import jsonify
        try:
            np = getattr(o2mHandler, '_radio_np', None) or o2mHandler.radio_now_playing()
            # Only songs are resolvable/attachable — never a show/segment.
            if not np or not np.get('title') or np.get('kind') != 'song':
                return jsonify({'uri': None})
            q = ((np.get('artist') or '') + ' ' + (np.get('title') or '')).strip()
            res = o2mHandler.spotifyHandler.search_music(q, limit=1)
            tracks = (res or {}).get('tracks') or []
            return jsonify({'uri': (tracks[0]['uri'] if tracks else None),
                            'title': np.get('title'), 'artist': np.get('artist')})
        except Exception as e:
            return jsonify({'uri': None, 'error': str(e)})

    #SPOTIPY
    if o2mHandler.spotifyHandler.spotipy_config:
        @api.route('/api/spotipy_check')
        def api_spotipy_check():
            cache_handler = spotipy.cache_handler.CacheFileHandler(cache_path=o2mHandler.spotifyHandler.cache_path)        
            auth_manager = spotipy.oauth2.SpotifyOAuth(scope=o2mHandler.spotifyHandler.scope,cache_handler=cache_handler,show_dialog=True)
            try:
                ok = auth_manager.validate_token(cache_handler.get_cached_token())
            except spotipy.oauth2.SpotifyOauthError:
                ok = False                      # revoked: a sign-in is what is needed
            if not ok:
                return ("spotipy_init")
            else:
                return ("spotipy_out")

        @api.route('/api/spotipy_init')
        def api_spotipy_init():
            cache_handler = spotipy.cache_handler.CacheFileHandler(cache_path=o2mHandler.spotifyHandler.cache_path)        
            auth_manager = spotipy.oauth2.SpotifyOAuth(scope=o2mHandler.spotifyHandler.scope,cache_handler=cache_handler,show_dialog=True)

            if request.args.get("code"):
                # Step 2. Being redirected from Spotify auth page.
                # The token lands in .cache_spotipy = the per-user OVERLAY (Web API: favorites,
                # library, write). Seed the instance baseline once (fixed house account for
                # streaming + fallback), then (re)build sp preferring the overlay.
                auth_manager.get_access_token(request.args.get("code"))
                # An account the Spotify app does not know still SIGNS IN — the OAuth round
                # trip succeeds and a token is issued — and is then refused 403 on every
                # Web API endpoint, /v1/me included (the app runs in Development Mode, where
                # accounts are allowlisted by hand). Unchecked, that dead identity is written
                # to the overlay AND seeded as the instance baseline, which
                # seed_instance_cache_if_absent() deliberately never overwrites afterwards:
                # one wrong sign-in costs the instance its Spotify until someone deletes the
                # files by hand. Ask /v1/me before keeping anything.
                fresh = cache_handler.get_cached_token() or {}
                me, err = _spotify_me(fresh.get('access_token'))
                if err:
                    try:
                        os.remove(o2mHandler.spotifyHandler.cache_path)
                    except OSError:
                        pass
                    o2mHandler.spotifyHandler.reload_sp()
                    print(f"spotipy_init: sign-in rejected, overlay dropped - {err}")
                    return (f'<h2>Signed in, but this account cannot use O2M</h2>'
                            f'<p>{err}</p>'
                            f'<p><a href="/api/spotipy_init">Try another account</a></p>', 403)
                o2mHandler.spotifyHandler.seed_instance_cache_if_absent()
                o2mHandler.spotifyHandler.reload_sp()
                return redirect('/api/spotipy_init')

            try:
                token_ok = auth_manager.validate_token(cache_handler.get_cached_token())
            except spotipy.oauth2.SpotifyOauthError as e:
                # A revoked refresh token raises here instead of reading as "no token",
                # which served a bare 500 exactly when a new sign-in was needed. Drop
                # the dead overlay and offer the sign-in.
                print(f"spotipy_init: cached token unusable ({e}) - overlay dropped")
                try:
                    os.remove(o2mHandler.spotifyHandler.cache_path)
                except OSError:
                    pass
                token_ok = False
            if not token_ok:
                # Step 1. Display sign in link when no token
                auth_url = auth_manager.get_authorize_url()
                return f'<h2><a href="{auth_url}">Sign in</a></h2>'

            # Step 3. Signed in, display data
            o2mHandler.spotifyHandler.seed_instance_cache_if_absent()
            o2mHandler.spotifyHandler.reload_sp()
            # Fan-out #1 (edit-auth): the same Spotify login also unlocks the mood-edit
            # space — set the signed cookie if the identity is in the allowlist (replaces
            # the broken Iris proxy). Secure when served over HTTPS (behind Caddy).
            from flask import make_response
            me, err = _spotify_me((cache_handler.get_cached_token() or {}).get('access_token'))
            if err:
                # Reached with a token Spotify issued but will not honour. Say so, rather
                # than raising out of sp.me() and serving a bare "Internal Server Error".
                return (f'<h2>Signed in, but this account cannot use O2M</h2>'
                        f'<p>{err}</p>'
                        f'<p><a href="/api/spotipy_out">Sign out</a> to fall back to this '
                        f'instance\u2019s own account.</p>', 403)
            uid = (me.get("id") or "").strip()
            # Playback is librespot, and librespot needs Premium. A free account is a
            # perfectly good overlay (library, playlists, likes) and will simply never
            # play a note, which is worth saying HERE rather than leaving it to be
            # discovered as silence.
            premium_note = ('' if me.get("product") == "premium" else
                            '<p>This account is not Premium: it can read the library, but '
                            'Spotify playback will be refused. Audio keeps running on the '
                            'account this instance is paired with.</p>')
            resp = make_response(
                f'<h2>Hi {me.get("display_name") or uid}, '
                f'<small><a href="/api/spotipy_out">[sign out]</a></small></h2>'
                f'{premium_note}'
            )
            if uid.lower() in _edit_allowlist():
                resp.set_cookie(
                    _EDIT_COOKIE, _edit_serializer.dumps({"id": uid}),
                    max_age=_EDIT_MAX_AGE, httponly=True, samesite="Lax",
                    secure=(request.headers.get("X-Forwarded-Proto", "") == "https"),
                )
            return resp

        @api.route('/api/spotipy_out')
        def api_spotipy_out():
            from flask import make_response
            # De-auth = drop the per-user OVERLAY only. The Web API then falls back to the
            # instance baseline (fixed house account); streaming is untouched (pinned to it).
            # Also clear the edit cookie.
            if os.path.exists(o2mHandler.spotifyHandler.cache_path):
                os.remove(o2mHandler.spotifyHandler.cache_path)
                print("Per-user Spotify overlay removed — falling back to instance baseline.")
            o2mHandler.spotifyHandler.reload_sp()
            resp = make_response(redirect('/api/spotipy_init'))
            resp.delete_cookie(_EDIT_COOKIE)
            return resp

        # Fan-out #2 (streaming): fresh USER access-token for mopidy-spotify/librespot.
        # Called internally by the patched mopidy backend (on_source_setup) to mint/refresh
        # the durable librespot credentials blob. Returns the cached token, refreshed if expired.
        @api.route('/api/spotify_stream_token')
        def api_spotify_stream_token():
            try:
                sh = o2mHandler.spotifyHandler
                # Preferred path: the keymaster (desktop client) identity. Since 2026-08-10
                # login5 rejects tokens minted by any third-party client_id, so a token from
                # our own app can no longer play anything (mopidy-spotify#437).
                km = sh.stream_token()
                if km:
                    return (km, 200)
                # Paired but the refresh failed (network): answer "try again later" rather
                # than falling back to the legacy token, which login5 rejects anyway.
                if sh.stream_identity():
                    return ("", 503)
                # Legacy fallback, kept for instances not paired yet: streaming pinned to the
                # fixed INSTANCE baseline (never the per-user overlay), so playback keeps
                # running on the house Premium account even when a free-tier user is signed in
                # only for Web-API/edit. Falls back to the overlay cache if no baseline yet.
                path = sh.instance_cache_path if os.path.exists(sh.instance_cache_path) else sh.cache_path
                ch = spotipy.cache_handler.CacheFileHandler(cache_path=path)
                am = spotipy.oauth2.SpotifyOAuth(scope=sh.scope, cache_handler=ch)
                tok = ch.get_cached_token()
                if not tok:
                    return ("", 404)
                if am.is_token_expired(tok) and tok.get("refresh_token"):
                    tok = am.refresh_access_token(tok["refresh_token"])
                return (tok.get("access_token", ""), 200)
            except Exception as e:
                print(f"spotify_stream_token error: {e}")
                return ("", 503)

        # Short id of the paired streaming identity. The mopidy backend compares it with
        # what it last saw and wipes librespot's credentials-cache when it changes: the
        # cached blob is derived from the token, so a blob minted by the old client_id
        # keeps being rejected by login5 until it is purged.
        @api.route('/api/spotify_stream_identity')
        def api_spotify_stream_identity():
            try:
                return (o2mHandler.spotifyHandler.stream_identity() or "", 200)
            except Exception as e:
                print(f"spotify_stream_identity error: {e}")
                return ("", 503)

        # Admin page: pair the streaming identity (PKCE against Spotify's desktop client).
        # Headless flow — the redirect URI is a loopback nothing listens on, so the operator
        # copies the failed redirect URL back here.
        @api.route('/api/spotify_stream_auth', methods=['GET', 'POST'])
        def api_spotify_stream_auth():
            from flask import make_response, jsonify
            sh = o2mHandler.spotifyHandler
            # The UI drives this flow in its own modal (mood.html), so the same route
            # answers JSON on demand; the HTML page stays for headless/admin use.
            wants_json = (request.args.get('format') == 'json'
                          or request.is_json
                          or 'application/json' in (request.headers.get('Accept') or ''))
            if _edit_current_user() is None:
                if wants_json:
                    return jsonify({'error': 'edit_auth_required'}), 401
                return make_response(
                    '<h2>Sign in first</h2>'
                    '<p>Pairing is admin-only. <a href="/api/spotipy_init">Sign in with Spotify</a>, '
                    'then <a href="/api/spotify_stream_auth">come back here</a>.</p>', 401)

            msg, ok = "", None
            if request.method == 'POST':
                payload = request.get_json(silent=True) or request.form
                if payload.get('action') == 'unpair':
                    sh.stream_unpair()
                    ok, msg = True, "Streaming identity removed — playback falls back to the legacy token."
                else:
                    ok, msg = sh.stream_exchange(payload.get('redirect_url', ''))

            if wants_json:
                return jsonify({'paired': bool(sh.stream_identity()),
                                'identity': sh.stream_identity(),
                                'authorize_url': sh.stream_authorize_url(),
                                'ok': ok, 'message': msg})

            ident = sh.stream_identity()
            icon = ('<svg xmlns="http://www.w3.org/2000/svg" width="18" height="18" viewBox="0 0 24 24" '
                    'fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" '
                    'stroke-linejoin="round"><path d="{}"/></svg>')
            check = icon.format('M20 6 9 17l-5-5')
            alert = icon.format('M12 9v4 M12 17h.01 M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z')
            status = (f'<p class="ok">{check} Paired — identity <code>{ident}</code></p>' if ident
                      else f'<p class="warn">{alert} Not paired — playback still uses the legacy token '
                           f'(rejected by Spotify since 2026-08-10).</p>')
            banner = (f'<p class="{"ok" if ok else "warn"}">{check if ok else alert} {msg}</p>') if msg else ''
            auth_url = sh.stream_authorize_url()
            unpair = ('<form method="post" class="row"><input type="hidden" name="action" value="unpair">'
                      '<button type="submit" class="ghost">Unpair</button></form>') if ident else ''
            return f'''<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>O2M — Spotify streaming pairing</title><style>
body{{font-family:system-ui,sans-serif;max-width:46rem;margin:2rem auto;padding:0 1rem;line-height:1.5;
color:#e8e8e8;background:#141414}}
a{{color:#7fd7a4}} code{{background:#222;padding:.1rem .3rem;border-radius:3px;word-break:break-all}}
svg{{vertical-align:-3px}} .ok{{color:#7fd7a4}} .warn{{color:#e8b45a}}
textarea{{width:100%;min-height:5rem;background:#1d1d1d;color:#e8e8e8;border:1px solid #333;
border-radius:6px;padding:.6rem;font-family:ui-monospace,monospace;font-size:.85rem}}
button{{background:#7fd7a4;color:#0f0f0f;border:0;border-radius:6px;padding:.55rem 1rem;
font-weight:600;cursor:pointer}} button.ghost{{background:transparent;color:#999;border:1px solid #333}}
.row{{margin-top:1rem}} ol{{padding-left:1.2rem}} li{{margin:.5rem 0}}</style></head><body>
<h1>Spotify streaming pairing</h1>
{status}{banner}
<p>Playback needs a token minted by Spotify's desktop client — tokens from our own app are
refused by <code>login5</code>. This pairing is only used for playback; the Web API keeps
using the regular O2M sign-in.</p>
<ol>
<li>Open the <a href="{auth_url}" target="_blank" rel="noopener">Spotify sign-in link</a>
with the house Premium account.</li>
<li>The browser will fail to reach <code>127.0.0.1:8898</code> — that is expected.</li>
<li>Copy the full address-bar URL (it contains <code>code=…</code>) and paste it below.</li>
</ol>
<form method="post" class="row">
<textarea name="redirect_url" placeholder="http://127.0.0.1:8898/login?code=..." required></textarea>
<div class="row"><button type="submit">Pair streaming</button></div>
</form>
{unpair}
</body></html>'''

    #MOPIDY LISTENERS
        # Fonction called when track started
        #@mopidy.audio.AudioListener.state_changed("PAUSED","PLAYING",None)
        def track_started_event(event):
            track = event.tl_track.track
            print (event)
            if o2mHandler.stop_orphan_playback(event.tl_track.tlid):
                return

            # Mopidy reports the uri it was HANDED, which is not always the uri the
            # database knows this track by: `_resolve_uri` substitutes a downloaded
            # Spotify track's file:// path, and a 'web:' media's signed CDN url,
            # which changes every few hours. Everything below asks the database
            # about this track — is it spoken, where was it left — so it has to ask
            # under the canonical uri. Music never noticed (a file:// track is not
            # spoken either way); 'web:' is the first SPOKEN content whose uri gets
            # substituted, and it silently lost both its resume and its ad-skip.
            uri = o2mHandler.get_spotify_uri(track.uri)

            # Podcast : seek previous position
            # Any spoken item resumes where it was left. Testing 'podcast+'/youtube
            # left Radio France episodes out — they are plain mp3 links — so their
            # position was recorded on every pause and then never restored.
            if o2mHandler._is_spoken_uri(uri):
                stat_uri = o2mHandler.dbHandler.get_stat_by_uri(uri)
                if (stat_uri):
                    #if (o2mHandler.dbHandler.get_pos_stat(track.uri) > 0) and (o2mHandler.dbHandler.get_pos_stat(track.uri)/track.length < 0.9) :
                    if (stat_uri.read_position > 10) and (stat_uri.read_position <= track.length):
                        o2mHandler.mopidyHandler.playback.seek(max(stat_uri.read_position - 10, 0))
                    if stat_uri.read_position > track.length :
                        o2mHandler.mopidyHandler.playback.seek(track.length - 10)
                    elif stat_uri.read_position <= 10:
                        # Fresh start: skip the pre-roll ad. Never when resuming —
                        # the saved position already sits past it.
                        _ad = o2mHandler.ad_skip_ms(uri)
                        if _ad and track.length and _ad < track.length:
                            o2mHandler.mopidyHandler.playback.seek(_ad)
                else:
                    _ad = o2mHandler.ad_skip_ms(uri)
                    if _ad and track.length and _ad < track.length:
                        o2mHandler.mopidyHandler.playback.seek(_ad)
                    #skip advertising 
                    #elif "radiofrance-podcast.net" in track.uri: o2mHandler.mopidyHandler.playback.seek(15000)
                #elif "radiofrance-podcast.net" in track.uri:  o2mHandler.mopidyHandler.playback.seek(15000)
            # A radio with a play limit is moved on from after that long.
            o2mHandler.arm_play_limit(event.tl_track.tlid, uri)
            # A Spotify track left silent at 0:00 by a failed load is asked again.
            o2mHandler.arm_start_watch(event.tl_track.tlid, track.uri)
            # A channel or a radio set to play louder: raised now, lowered on its end.
            o2mHandler.apply_volume_boost(event.tl_track.tlid, uri)
            # What comes next may have been heard elsewhere since it was queued.
            threading.Thread(target=o2mHandler.drop_heard_elsewhere, daemon=True).start()

        # Fonction called when tracked skipped OR completly finished
        #@mopidy.audio.AudioListener.state_changed("PLAYING","PAUSED",None)
        #@mopidy.audio.AudioListener.reached_end_of_stream()   
        def track_ended_event(event):
            #Datas
            track = event.tl_track.track
            # Resolve local file URI back to its Spotify URI for all stat/reco logic
            effective_uri = o2mHandler.get_spotify_uri(track.uri)
            discover_level = o2mHandler.calculate_discover_level(effective_uri)

            # Stats are recorded whatever the discover level: at DL 0 nothing was —
            # no play, no skip, no date — so the anti-repeat cooldown, which reads
            # Track.last_read_date, never saw those plays. Only the end-of-track
            # recommendations depend on the DL (below).

            # Direct lookup from _track_info — no index arithmetic, no parallel lists
            tlid = event.tl_track.tlid
            info = o2mHandler._track_info.get(tlid, {})
            # An 'ended' caused by o2m stopping the track itself is not a skip.
            interrupted = (event.event == "track_playback_ended"
                           and o2mHandler.consume_interrupted(tlid))
            option_type = info.get('option_type', 'new_mopidy')
            library_link = info.get('library_link', '')
            data = ''
            position = event.time_position

            active_box = o2mHandler.get_active_box_by_tlid(tlid)
            # Not for a track o2m stopped itself: the fallback CREATES mopidy_box,
            # and the stop() of a box switch-off is exactly when _track_info has
            # just been cleared — it left a phantom active box behind ALL off.
            if not active_box and not interrupted:
                active_box = o2mHandler.get_active_box_by_uri(track.uri)

            if active_box:
                if active_box.data != '': data = active_box.data
                # library_link fallback when not stored in _track_info (e.g. Iris-added track)
                if not library_link:
                    if active_box.data == 'spotify:favorites':
                        library_link = 'o2m:favorites'
                    else:
                        from o2m_core import boxdirectives as _bdir
                        data_lines = [_bdir.split_condition(x)[1]
                                      for x in active_box.data.split("\n")
                                      if not x.startswith('#') and not x.startswith('\r')]
                        for content in data_lines:
                            if 'spotify:playlist' in content:
                                library_link = content
                                break
            print(f"Library Link : {library_link}")

            if event.event == "track_playback_ended":
                # Any end — finished, skipped, stopped — hands its volume boost back.
                o2mHandler.restore_volume_boost(tlid)

                # Recommandations added at each ended and nottrack (only spotify:track now)
                if "track" in effective_uri and track.length and position / track.length > 0.9:
                    print (f"Ending with option_type {option_type}")
                    if option_type != 'new' and discover_level > 0:
                        #int(round(discover_level * 0.25))
                        #Pb with this library_link calc
                        library_link="o2m:reco_after_track"
                        try: o2mHandler.add_reco_after_track_read(effective_uri,library_link,data,seed_tlid=tlid)
                        except Exception as val_e:
                            print(f"Erreur : {val_e}")
                            o2mHandler.spotifyHandler.init_token_sp()
                            o2mHandler.add_reco_after_track_read(effective_uri,library_link,data,seed_tlid=tlid)
                    if option_type != 'hidden' and option_type != 'trash' :
                        print ("Adding raw stats")
                        o2mHandler.update_stat_raw(effective_uri)

            # Podcast
            '''if ("podcast+" in track.uri and ("#" in track.uri or "episode" in track.uri) ) or ("youtube:video:" in track.uri) or ("yt:" in track.uri):

                #URI harmonization if max_results used : pb to update track.uri
                if "?max_results=" in track.uri: 
                    uri1 = track.uri.split("?max_results=")
                    if "#" in uri1[1]: 
                        uri2 = uri1[1].split("#")
                        track_uri = str(uri1[0]) + "#" + str(uri2[1])
                    else : track_uri = str(uri1[0])
                if o2mHandler.dbHandler.stat_exists(track.uri):
                    stat = o2mHandler.dbHandler.get_stat_by_uri(track.uri)
                    #If last stat read position is greater than actual: do not update
                    #if position < stat.read_position: position = stat.read_position
                    print(f"Event : {position} / stat : {stat.read_position}")
                # If directly in box data (not m3u) : behaviour to ckeck
                if (position / track.length > 0.7): 
                    active_box = o2mHandler.dbHandler.get_box_by_data(track.uri)  # To check !!! Récupère le active_box correspondant à la chaine
                    if active_box != None:
                        if active_box.box_type == "podcasts:channel":
                            active_box.option_last_unread = (track.track_no)  # actualise le numéro du dernier podcast écouté
                            active_box.update()
                            active_box.save()
            '''
                            
            print(f"\n{event.event} song : {track.name} with option_type {option_type} and library_link {library_link}")

            # Update stats 
            # A pause is a play reported at its position, and that is what writes
            # read_position — the value track_started_event reads back to resume.
            # This used to re-spell "is it spoken" as its own list of schemes, which
            # had already drifted away from _is_spoken_uri: no 'web:', no Radio
            # France host. One definition, asked under the canonical uri.
            if (event.event == "track_playback_ended") or o2mHandler._is_spoken_uri(effective_uri):
                
                try:
                    o2mHandler.update_stat_track(track,position,option_type,library_link,uri_override=effective_uri,interrupted=interrupted)
                except Exception as val_e:
                    print(f"Erreur : {val_e}")
                    o2mHandler.spotifyHandler.init_token_sp() #pb of expired token to resolve
                    o2mHandler.update_stat_track(track,position,option_type,library_link,uri_override=effective_uri,interrupted=interrupted)

            if "tunein" in effective_uri:
                if option_type != 'hidden': o2mHandler.update_stat_raw(effective_uri)

            # Tracklist filling when empty
            tracklist_length = mopidy.tracklist.get_length()
            tracklist_index = mopidy.tracklist.index()
            if tracklist_index != None and tracklist_length != 0:
                index = tracklist_index + 1
                tracks_left_count = (
                    tracklist_length - index
                )  # Nombre de chansons restante dans la tracklist
                if tracks_left_count < 1:
                    o2mHandler.update_tracks()  # si besoin on ajoute des chansons à la tracklist avec de la reco

        # Attach to the websocket only when one exists: use_websocket=False
        # leaves the client with no on_event at all, so this cannot be a
        # decorator any more. Same three functions either way.
        if _USE_WEBSOCKET:
            mopidy.on_event("track_playback_started")(track_started_event)
            mopidy.on_event("track_playback_ended")(track_ended_event)
            mopidy.on_event("track_playback_paused")(track_ended_event)

        # Publish the handlers for the HTTP transport. Same functions, same
        # closure over o2mHandler/mopidy — only the transport differs, so the
        # two paths can never drift apart.
        _EVENT_HANDLERS["track_playback_started"] = track_started_event
        _EVENT_HANDLERS["track_playback_ended"] = track_ended_event
        _EVENT_HANDLERS["track_playback_paused"] = track_ended_event
        print(f"Mopidy event transport: {_EVENT_SOURCE}")

    # Fonction called when status change ie : stop but impossible to catch track before
    """@mopidy.on_event('playback_state_changed')
    def event_print(event):
        #possibility of track catching ?
        if event.new_state == 'stopped': print (f"Stop : {o2mHandler.mopidyHandler.playback.get_current_track()}")"""


#MAIN LOOP
    # Infinite loop for API listener
    try:
        api.run(host='0.0.0.0', port=6681)
    except Exception as ex:
        print(f"Erreur : {ex}")
        o2mHandler.spotifyHandler.init_token_sp()
        api.run(host='0.0.0.0', port=6681)

# Code pour créer manuellement des boxs en bdd
# if __name__ == "__main__":
#     mydb = DatabaseHandler()
#     box = mydb.get_box_by_uid('AB34A324')
#     box.description = 'Spotify Artist : Creedence'
#     box.save()
#     # box = Box.create('AB34A324')
#     #     uid='AB34A324',
#     #     box_type = 'spotify:artist',
#     #     data = 'spotify:artist:3IYUhFvPQItj6xySrBmZkd',
#     #     descrition = 'Spotify Artist : Creedence')
#     print(box)