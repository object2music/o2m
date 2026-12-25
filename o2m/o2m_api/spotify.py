"""Spotify sign-in and playback pairing, and the playback events.

Both sit under the same `if`: with no Spotify configuration there is neither.
"""

import os
import threading

import spotipy
from flask import redirect, request

from o2m_core import origin


def register(api, ctx):
    mopidy = ctx.mopidy
    o2mHandler = ctx.o2mHandler
    _EVENT_HANDLERS = ctx._EVENT_HANDLERS
    _EVENT_SOURCE = ctx._EVENT_SOURCE
    _USE_WEBSOCKET = ctx._USE_WEBSOCKET
    _EDIT_COOKIE = ctx._EDIT_COOKIE
    _EDIT_MAX_AGE = ctx._EDIT_MAX_AGE
    _edit_allowlist = ctx._edit_allowlist
    _edit_current_user = ctx._edit_current_user
    _edit_serializer = ctx._edit_serializer
    _spotify_me = ctx._spotify_me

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
            chosen_by = origin.of_play(info, o2mHandler._asked, tlid, track.uri)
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
                        o2mHandler.update_stat_raw(effective_uri, chosen_by)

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
                if option_type != 'hidden': o2mHandler.update_stat_raw(effective_uri, chosen_by)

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
