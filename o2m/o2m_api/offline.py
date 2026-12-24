"""Offline: what a device can hold, the bytes, the download queue, the cache's views.
"""

import json
import os

from flask import request


def register(api, ctx):
    o2mConf = ctx.o2mConf
    o2mHandler = ctx.o2mHandler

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

    def _cache_place(raw, canon, spoken, db=None):
        """Where an item's file sits in the offline cache, or will: `folder`
        (under the cache root) and `file` (the name without its extension) —
        o2m_core/cachelayout.py. A file the server holds answers with where it
        IS, so the device's folder copy reproduces the server's tree. `db`: who
        answers `get_local_uri`, for a caller that already knows."""
        from o2m_core import offline
        try:
            path = offline.local_file_for(raw if raw.startswith('file:') else canon,
                                          db=db or o2mHandler.dbHandler, config=o2mConf)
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
            # The files are known already: asking the base again for each of them
            # made two thousand queries of one answer.
            items = views.get('items') or {}

            class known:
                @staticmethod
                def get_local_uri(uri):
                    row = items.get(uri)
                    return row['local_uri'] if row else o2mHandler.dbHandler.get_local_uri(uri)

            for u, it in items.items():
                if not it.get('local_uri'):
                    continue
                try:
                    canon = o2mHandler.get_spotify_uri(u) or u
                    spoken = o2mHandler._is_spoken_uri(canon)
                    it.update(_offline_meta(canon, spoken), canon=canon,
                              kind='spoken' if spoken else 'music')
                    it.update(_cache_place(u, canon, spoken, db=known))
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
