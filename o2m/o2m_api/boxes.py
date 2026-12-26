"""Boxes: putting one down or lifting it, listing, editing, pictures, the Basic view.
"""

import contextlib
import json

from flask import request

from o2m_core import boxdirectives as bdir, fillprogress, tvcast, virtualbox


def register(api, ctx):
    o2mConf = ctx.o2mConf
    o2mHandler = ctx.o2mHandler
    require_edit_auth = ctx.require_edit_auth

    # API BOX ACTION (mode : toogle, add, remove) AND SHOW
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

    @api.route('/api/box_nearby')
    def api_box_nearby():
        """The tracks heard, filed nowhere, that are close to a box (engine/nearby.py)."""
        from flask import jsonify
        try:
            answer = o2mHandler.box_proposals(request.args.get('uid') or '')
        except Exception as e:
            return jsonify({'error': str(e)}), 500
        return (jsonify({'error': 'box not found'}), 404) if answer is None else jsonify(answer)

    @api.route('/api/box_nearby', methods=['POST'])
    @require_edit_auth
    def api_box_nearby_answer():
        """What the listener says of a proposal, from the box or from the track.
        {uid, uri, action: add | refuse | restore, playlist_id?}"""
        from flask import jsonify
        body = request.get_json(silent=True) or {}
        uid, action = (body.get('uid') or '').strip(), body.get('action')
        uri = (o2mHandler.get_spotify_uri((body.get('uri') or '').strip()) or '').strip()
        if not uid or not uri or action not in ('add', 'refuse', 'restore'):
            return jsonify({'error': 'uid, uri, action(add|refuse|restore) required'}), 400
        uri = o2mHandler.dbHandler.track_alias_map().get(uri, uri)
        try:
            if action == 'add':
                return jsonify(o2mHandler.accept_for_box(uid, uri, body.get('playlist_id')))
            if o2mHandler.dbHandler.find_box_by_uid(uid) is None:
                return jsonify({'error': 'box not found'}), 404
            o2mHandler.dbHandler.refuse_for_box(uid, uri, action == 'refuse')
            return jsonify({'ok': True})
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        except Exception as e:
            return jsonify({'error': str(e)}), 500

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

    # Used by the modules registered after this one
    ctx._apply_box_fields = _apply_box_fields
    ctx.api_box_action = api_box_action
