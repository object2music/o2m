"""The queue and the transport: dials, play next, radio on air, Mopidy relays, restarts.
"""

import subprocess
import threading
from time import sleep

from flask import request

from o2m_core import origin


def register(api, ctx):
    mopidy = ctx.mopidy
    o2mHandler = ctx.o2mHandler
    _EVENT_HANDLERS = ctx._EVENT_HANDLERS
    _EVENT_SOURCE = ctx._EVENT_SOURCE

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
            origin.note_asked(o2mHandler._asked, added)
            tlid = None
            try: tlid = added[0].tlid
            except Exception: pass
            return jsonify({'ok': True, 'at_position': at, 'count': len(resolved), 'tlid': tlid})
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
