"""What a live radio is playing, and keeping what was heard on it."""

import datetime

from o2m_core import origin, radiofrance as rf, webmedia


class RadioMixin:

    # Auto Filling playlist 
    # Auto Filling playlist 
    # ── Radio now-playing + auto-save ────────────────────────────────────────
    def start_radio_watcher(self):
        """Spawn the background radio watcher (once)."""
        if getattr(self, '_radio_watcher_started', False):
            return
        self._radio_watcher_started = True
        import threading
        threading.Thread(target=self._radio_watch_loop, daemon=True).start()

    def _radio_watch_loop(self):
        """While a radio stream is playing, poll its now-playing metadata. When the
        current track changes, the PREVIOUS one just finished on air ("terminé en
        lecture") → if it's a music radio and discover_level ≥ radio_save_min_dl,
        auto-save it to the library."""
        import time as _t
        _t.sleep(20)  # let startup settle
        while True:
            try:
                playing = False
                try:
                    playing = (self.mopidyHandler.playback.get_state() == 'playing')
                except Exception:
                    playing = False
                if not playing:
                    # Genuinely stopped → clear pending state (no finish to save).
                    self._radio_np = None
                    self._radio_last_key = None
                    self._radio_last_meta = None
                else:
                    np = self.radio_now_playing()
                    if np and np.get('key'):
                        self._radio_np = np
                        if np['key'] != self._radio_last_key:
                            # Track changed → the previous track played through to its end.
                            prev = self._radio_last_meta
                            if prev and prev.get('is_music'):
                                try:
                                    self._on_radio_track_finished(prev)
                                except Exception as e:
                                    print(f"radio auto-save error: {e}", flush=True)
                            self._radio_last_key = np['key']
                            self._radio_last_meta = np
                    # else: still playing but a transient metadata fetch failed
                    # (network blip / rate limit) → KEEP the pending key/meta so the
                    # in-progress track's finish isn't lost on the next real change.
            except Exception as e:
                print(f"_radio_watch_loop error: {e}")
            _t.sleep(self.radio_poll_sec)

    def _rf_station_for_uri(self, uri):
        """(station_id|None, is_music, full_name, logo_url, live_enum|None) for a Radio France stream
        URI, else None. Matches the EXACT stream slug (…/<slug>-hifi.aac) — not a
        substring — so 'monpetitfranceinter' ≠ 'franceinter'."""
        if not uri or 'radiofrance' not in uri.lower():
            return None
        tail = uri.lower().split('?')[0].rsplit('/', 1)[-1]
        for suf in ('.aac', '.mp3', '.ogg'):
            if tail.endswith(suf):
                tail = tail[:-len(suf)]
        for suf in ('-hifi', '-midfi', '-lofi', '-hbr', '-lbr'):
            if tail.endswith(suf):
                tail = tail[:-len(suf)]
        st = self._RF_STATIONS.get(tail)
        if not st:
            return None
        return (st[0], st[1], st[2], self._RF_LOGOS.get(tail, ''), self._RF_LIVE_ENUM.get(tail))

    _RF_LIVEMETA_GAP_S = 10 * 60   # how long a finished livemeta step may still stand for now
    def _rf_livemeta(self, sid):
        """Current on-air track for a Radio France station via the livemeta API."""
        import urllib.request, json, time
        try:
            req = urllib.request.Request(f'https://api.radiofrance.fr/livemeta/pull/{sid}',
                                         headers={'User-Agent': 'Mozilla/5.0'})
            d = json.load(urllib.request.urlopen(req, timeout=6))
        except Exception as e:
            print(f"_rf_livemeta({sid}) error: {e}")
            return None
        steps = d.get('steps') or {}
        now = int(time.time())
        cur = None
        for s in steps.values():
            if s.get('title') and s.get('start', 0) <= now <= s.get('end', 10 ** 12):
                cur = s
                break
        if not cur:
            # No exact window match → the most recent titled step, but only across
            # a gap between two steps (a jingle, a flash). The feed can FREEZE for
            # hours: on 2026-10-18 France Inter's still ended at 03:00 at 09:00,
            # and its last step was shown as what was on air.
            titled = [s for s in steps.values() if s.get('title')
                      and s.get('end', 0) >= now - self._RF_LIVEMETA_GAP_S]
            cur = max(titled, key=lambda s: s.get('start', 0)) if titled else None
        if not cur:
            return None
        # embedType 'song' = a real music track; anything else (expression, …) is a
        # show/segment. Artist/album only make sense for songs.
        kind = 'song' if (cur.get('embedType') or '').lower() == 'song' else 'show'
        if kind == 'song':
            artist = (cur.get('authors') or (cur.get('highlightedArtists') or [''])[0]
                      or cur.get('performers') or '').strip()
            album = (cur.get('titreAlbum') or '').strip()
        else:
            # A show: the item is the episode, the programme goes on the album line.
            artist = ''
            album = (cur.get('titleConcept') or '').strip()
            if album == (cur.get('title') or '').strip():
                album = ''
        # Radio France 'visual' is sometimes a full URL (songs) and sometimes a bare
        # UUID (shows) that we can't turn into an image URL — keep only usable URLs.
        vis = str(cur.get('visual') or '')
        if not vis.startswith('http'):
            vis = ''
        return {'title': (cur.get('title') or '').strip(), 'artist': artist, 'album': album,
                'kind': kind,
                'key': cur.get('stepId') or cur.get('uuid') or f"{artist}-{cur.get('title')}",
                'visual': vis, 'source': 'radiofrance'}

    def radio_now_playing(self):
        """Current track on the active radio. Radio France stations → livemeta API;
        any other radio → ICY stream title (get_stream_title, 'Artist - Title')."""
        try:
            cur = self.mopidyHandler.playback.get_current_track()
        except Exception:
            cur = None
        uri = getattr(cur, 'uri', '') if cur else ''
        # "Is this a radio?" was asked of the uri MOPIDY reports, and an 'web:'
        # media reports a signed CDN url — which starts with http, so a replay
        # from a web page was answered as a live stream: the header looked for an
        # ICY title and the item was presented as a station. The question belongs
        # to the canonical uri, where 'web:' is plainly not a stream.
        canonical = self.get_spotify_uri(uri)
        if webmedia.is_web_uri(canonical):
            return None
        if not uri or not (uri.startswith('http') or uri.startswith('tunein:')):
            return None
        # Friendly station name (kept visible in the UI even when a song plays).
        station = (getattr(cur, 'name', '') or '')
        if station.startswith('http') or station.startswith('tunein:'):
            station = ''
        st = self._rf_station_for_uri(uri)
        if st:
            sid, is_music, name, logo, live_enum = st
            meta = self._rf_livemeta(sid) if sid else None
            if not (meta and meta.get('title')) and live_enum and self._rf_api_key:
                # livemeta has nothing covering now: ask the OpenAPI's live grid.
                meta = rf.live_now(self._rf_api_key, live_enum)
            if not (meta and meta.get('title')):
                # Known station but no usable live item → still surface the station name.
                meta = {'title': '', 'artist': '', 'album': '', 'kind': 'radio', 'visual': '',
                        'key': 'station:' + name, 'source': 'radiofrance'}
            meta['is_music'] = is_music
            meta['station'] = name   # full sub-station name (e.g. 'FIP Groove')
            meta['station_logo'] = logo   # brand-logo fallback cover (repli 1)
            return meta
        # Fallback: ICY stream title (other Icecast/Shoutcast radios).
        try:
            title = self.mopidyHandler.playback.get_stream_title()
        except Exception:
            title = None
        if title:
            artist, sep, track = title.partition(' - ')
            if sep:
                return {'title': track.strip(), 'artist': artist.strip(), 'album': '', 'kind': 'song',
                        'key': title, 'is_music': True, 'source': 'icy', 'station': station,
                        'station_logo': ''}
            return {'title': title.strip(), 'artist': '', 'album': '', 'kind': 'song',
                    'key': title, 'is_music': True, 'source': 'icy', 'station': station,
                    'station_logo': ''}
        # Non-RF stream with no ICY → at least show the stream/station name.
        if station:
            return {'title': '', 'artist': '', 'album': '', 'kind': 'radio', 'visual': '',
                    'key': 'station:' + station, 'source': 'stream', 'station': station,
                    'station_logo': ''}
        return None

    def _on_radio_track_finished(self, meta):
        """A music-radio track just played through. Three discover_level tiers:
          - lower third (DL < 10/3 ≈ 3.3): no tracking at all;
          - middle third (10/3 ≤ DL < 20/3 ≈ 6.7): DB only (record the stat);
          - upper third (DL ≥ 20/3): DB + add to the 'new' playlist."""
        frac = (self.discover_level or 0) / 10.0
        if frac < 1.0 / 3.0:
            return  # tier 1 — no tracking
        title = (meta.get('title') or '').strip()
        if not title:
            return
        to_playlist = frac >= 2.0 / 3.0  # tier 3 → playlist too; tier 2 → DB only
        self._save_radio_track((meta.get('artist') or '').strip(), title, to_playlist=to_playlist)

    def _save_radio_track(self, artist, title, to_playlist=True):
        """Resolve a radio track to Spotify and record it in the DB as a 'new' track
        played once through (always). When `to_playlist` (upper DL tier), also add it
        to the canonical 'new' playlist (ToListen). Returns the resolved uri or None."""
        query = (artist + ' ' + title).strip()
        try:
            res = self.spotifyHandler.search_music(query, limit=5)
        except Exception as e:
            print(f"radio save: search error for {query!r}: {e}")
            return None
        tracks = (res or {}).get('tracks') or []
        if not tracks:
            print(f"radio save: no Spotify match for {query!r}")
            return None
        top = tracks[0]
        uri = top['uri']
        # DB tracking (tiers 2 & 3): record as a 'new' track completed once.
        self._record_new_once(uri, top)
        if not to_playlist:
            print(f"radio save: {query!r} → {uri} recorded in DB (tier 2, no playlist)", flush=True)
            return uri
        # Upper tier (DL ≥ 2/3, to_playlist=True): also log the listen in stats_raw as a
        # track play, so radio plays feed the raw stats like a normal completed track
        # (Radio France HTTP streams never reach the track_playback_ended stats path).
        # Restricted to this tier per the 3-tier design (lower/middle tiers don't log raw).
        try:
            self.update_stat_raw(uri, origin.RADIO)
        except Exception as e:
            print(f"radio save: stats_raw log error: {e!r}", flush=True)
        # Playlist (tier 3): add to the canonical 'new' playlist (ToListen) via the
        # EXACT same path as the manual editor (POST /api/track_playlist) —
        # add_tracks_playlist → sp.playlist_add_items — which is proven to work, plus
        # the local DB mirror (save_playlist_track) so the track shows as in-playlist
        # immediately. The old autofill_spotify_playlist used sp.user_playlist_add_tracks
        # with self.username (the streaming account, not the playlist owner) → 403/refused.
        playlist, added = '', None
        try:
            playlist = (self._new_target_playlist() or '').strip()  # defensive: never a trailing \r
            print(f"radio save: target 'new' playlist = {playlist!r}", flush=True)
            if playlist:
                pid = playlist.split(':')[-1]
                # Dedup against the LOCAL mirror (reliable) rather than a Spotify
                # is_track_in_playlist READ, which 403s/429s under the shared-token
                # rate limits and — in the old autofill path — raised and aborted the
                # whole add. The mirror is populated by save_playlist_track below and
                # by the manual editor, so it reflects what we've added.
                already = False
                try:
                    already = uri in set(self.dbHandler.get_playlist_track_uris(pid))
                except Exception:
                    already = False
                if already:
                    added = 'already in (mirror)'
                else:
                    added = self.spotifyHandler.add_tracks_playlist(self.username, playlist, [uri])
                    try:
                        self.dbHandler.save_playlist_track(pid, uri)
                    except Exception as e:
                        print(f"radio save: local playlist mirror error: {e!r}", flush=True)
        except Exception as e:
            print(f"radio save: playlist add error: {e!r}", flush=True)
        if playlist and added:
            print(f"radio save: {query!r} → {uri} recorded in DB + added to {playlist} ({added})", flush=True)
        elif playlist:
            print(f"radio save: {query!r} → {uri} recorded in DB but NOT added to "
                  f"{playlist} (Spotify write failed/refused)", flush=True)
        else:
            print(f"radio save: {query!r} → {uri} recorded in DB (no 'new' playlist configured)", flush=True)
        return uri

    def _record_new_once(self, uri, tinfo):
        """Persist a stat identical to a first complete play: option_type 'new'
        (never downgrading a stronger existing type), one completed read."""
        stat = self.dbHandler.get_stat_by_uri(uri)
        if stat is None:
            stat = self.dbHandler.create_stat(uri)
        if stat is None:
            return
        try:
            if not getattr(stat, 'name', None):
                stat.name = tinfo.get('name')
            if not getattr(stat, 'duration_ms', None) and tinfo.get('length'):
                stat.duration_ms = int(tinfo['length'])
        except Exception:
            pass
        rate = 1.0  # heard through to the end on the radio
        prev_count = stat.read_count or 0
        if prev_count <= 1:
            stat.read_end = rate
        else:
            stat.read_end = ((stat.read_end * prev_count) + rate) / (prev_count + 1)
        stat.read_count = prev_count + 1
        stat.read_count_end = (stat.read_count_end or 0) + 1
        stat.last_read_date = datetime.datetime.now(datetime.timezone.utc)
        stat.username = self.username
        # Only set 'new' when unset — never downgrade a promoted/rejected status.
        if not stat.option_type or stat.option_type in ('', 'normal'):
            stat.option_type = 'new'
        try:
            stat.save()
        except Exception as e:
            print(f"radio save: stat save error: {e}")
