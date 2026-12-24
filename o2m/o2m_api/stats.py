"""Statistics, duplicate tracks, tag features, favourite episodes and their public link.
"""

import json

from flask import request

from o2m_core import boxdirectives as bdir


def register(api, ctx):
    o2mHandler = ctx.o2mHandler
    _edit_secret = ctx._edit_secret
    _last_played_ts = ctx._last_played_ts
    require_edit_auth = ctx.require_edit_auth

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

    @api.route('/api/clear_today_history', methods=['POST'])
    @require_edit_auth
    def api_clear_today_history():
        # POST + edit-auth: this DELETEs today's stats_raw rows. As a GET it could be
        # fired by a browser prefetcher / link preview / accidental navigation.
        o2mHandler.dbHandler.clear_today_stats_raw()
        return ("cleared")
