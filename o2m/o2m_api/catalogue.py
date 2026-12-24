"""Finding things to play: search, library, channels, directories, uri names.
"""

import json

from flask import request

from o2m_core import webmedia


def register(api, ctx):
    o2mHandler = ctx.o2mHandler
    require_edit_auth = ctx.require_edit_auth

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

    # ─── Playlists : liste éditable + appartenance + add/remove ───
    @api.route('/api/playlists')
    def api_playlists():
        from flask import jsonify
        owner = getattr(o2mHandler, 'username', None)
        try:
            return jsonify(o2mHandler.dbHandler.get_playlists_for_select(owner_id=owner))
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @api.route('/api/genres')
    def api_genres():
        from flask import jsonify
        return jsonify(o2mHandler.dbHandler.get_genres_with_counts())
