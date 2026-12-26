"""One track, album or artist: status, details, rating, tags, lyrics, playlists.
"""

from flask import request

from o2m_core import boxdirectives as bdir, util
from o2m_core.spotify.common import SpotifyRateLimited


def register(api, ctx):
    o2mHandler = ctx.o2mHandler
    require_edit_auth = ctx.require_edit_auth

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
                # hand, sound or tags. Before v39 nothing said it, and the only automatic
                # source was the tags; what was set by hand then has been sorted out since.
                'mood_source':    ((stat.mood_source or 'tags') if stat and (
                                   stat.energy is not None or stat.mood not in (None, '', '_')) else None),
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

    # Used by the modules registered after this one
    ctx._last_played_ts = _last_played_ts
