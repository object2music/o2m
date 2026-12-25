"""Tracks and albums as cached metadata, likes and dislikes, the library's search."""

import datetime

from peewee import JOIN, fn

from o2m_core.o2mmodels import (
    Album, AlbumArtist, AlbumGenre, AlbumTrack, Artist, ArtistGenre, Box, Genre,
    Playlist, Track, TrackArtist, TrackGenre,
)
from o2m_core.database.common import _normalize_genre


class LibraryMixin:

    def set_track_liked(self, uri, liked):
        """Set/clear the local favourite flag (creates the row if absent).

        Liking clears a dislike: the two are the same judgement with opposite
        signs, and a row holding both would make every query that reads one of
        them depend on which was asked first."""
        import datetime as _dt
        updates = {'liked': 1 if liked else 0,
                   'liked_at': _dt.datetime.utcnow() if liked else None}
        if liked:
            updates['disliked'] = 0
            updates['disliked_at'] = None
            # Lifting a dislike releases the score with it, exactly as
            # set_track_disliked does on its own way out — and here it matters more:
            # `dislike -> like` is ONE step of the rating cycle, and leaving the
            # forced 0 behind would have kept a freshly declared favourite out of
            # every low-DL draw until the next daily recompute.
            try:
                row = Track.get_or_none(Track.uri == uri)
                if row is not None and row.disliked and row.popularity is not None:
                    updates['popularity'] = None
            except Exception as e:
                self.log.error(f"set_track_liked popularity: {e}")
        Track.insert({**updates, 'uri': uri}).on_conflict(
            action='update', update=updates,
        ).execute()

    def set_track_disliked(self, uri, disliked):
        """Set/clear the explicit rejection flag (creates the row if absent).

        Symmetrical to set_track_liked, and clears the like for the same reason.
        This is the signal the selection reads FIRST: a disliked track is dropped
        from every pool, whatever its popularity, its box or its source.

        The score moves with the flag rather than waiting for the next batch.
        recompute_popularity runs at most daily (TTL 24h), and a cleared dislike
        left behind a persisted 0 — which is NOT what an unscored track is worth:
        the samplers read a missing score as 0.5 (`pool.pop.get(u, 0.5)`, neutral)
        and a stored 0 as "never draw this", since the weight is popularity**k.
        Un-disliking a track would have left it invisible at low DL for up to a
        day. So: forced to 0 on the way in, back to NULL on the way out, and the
        batch puts the real number back. NULL is also what non-music carries, so
        a track that had no score never gains one here."""
        import datetime as _dt
        updates = {'disliked': 1 if disliked else 0,
                   'disliked_at': _dt.datetime.utcnow() if disliked else None}
        if disliked:
            updates['liked'] = 0
            updates['liked_at'] = None
        try:
            row = Track.get_or_none(Track.uri == uri)
            if disliked:
                if row is not None and row.popularity is not None:
                    updates['popularity'] = 0.0
            elif row is not None and row.popularity is not None:
                updates['popularity'] = None
        except Exception as e:
            self.log.error(f"set_track_disliked popularity: {e}")
        Track.insert({**updates, 'uri': uri}).on_conflict(
            action='update', update=updates,
        ).execute()

    def is_track_liked_local(self, uri):
        try:
            t = Track.get_or_none(Track.uri == uri)
            return bool(t and t.liked)
        except Exception:
            return False

    def disliked_uris(self, uris):
        """The subset of *uris* explicitly rejected — one query, for the filters
        that run over a whole candidate list."""
        uris = [u for u in (uris or []) if u]
        if not uris:
            return set()
        try:
            return {t.uri for t in Track.select(Track.uri)
                                        .where((Track.uri << uris) & (Track.disliked == 1))}
        except Exception as e:
            self.log.error(f"disliked_uris: {e}")
            return set()

    def search_by_genre(self, name, limit=25):
        """Everything carrying a genre/tag, in the search view's row shapes.

        A tag reaches a track through its ARTIST, not directly: trackgenre and
        albumgenre exist but are empty — nothing populates them — while artistgenre
        carries 6k+ rows. That is also why /api/track_tags falls back to artist
        genres, so the chips shown on a track are already its artist's. The direct
        link is still queried first, so this starts working per-track the day
        save_track_genres is actually fed.

        Matching is on the normalised name, the key tags are stored under, so the
        chip on screen and the lookup agree."""
        out = {'tracks': [], 'albums': [], 'artists': []}
        key = _normalize_genre(name or '')
        if not key:
            return out
        try:
            gids = [g.id for g in Genre.select(Genre.id).where(Genre.name == key)]
            if not gids:
                return out
            aids = [r.artist_id for r in
                    ArtistGenre.select(ArtistGenre.artist_id).where(ArtistGenre.genre_id.in_(gids))]

            seen = set()
            for t in (Track.select(Track.uri, Track.name, Track.duration_ms)
                      .join(TrackGenre, on=(Track.uri == TrackGenre.track_uri))
                      .where(TrackGenre.genre_id.in_(gids) & Track.name.is_null(False))
                      .order_by(TrackGenre.weight.desc(), Track.uri)
                      .limit(limit)):
                seen.add(t.uri)
                out['tracks'].append({'uri': t.uri, 'name': t.name, 'length': t.duration_ms})
            if aids and len(out['tracks']) < limit:
                # Most-played first: a tag browse is only useful if it opens on
                # something recognisable rather than the deepest corner of the library.
                for t in (Track.select(Track.uri, Track.name, Track.duration_ms)
                          .join(TrackArtist, on=(Track.uri == TrackArtist.track_uri))
                          .where(TrackArtist.artist_id.in_(aids) & Track.name.is_null(False))
                          .order_by(Track.read_count_end.desc(), Track.popularity.desc(), Track.uri)
                          .limit(limit * 3)):
                    if t.uri in seen:
                        continue
                    seen.add(t.uri)
                    out['tracks'].append({'uri': t.uri, 'name': t.name, 'length': t.duration_ms})
                    if len(out['tracks']) >= limit:
                        break

            seen_al = set()
            for al in (Album.select()
                       .join(AlbumGenre, on=(Album.id == AlbumGenre.album_id))
                       .where(AlbumGenre.genre_id.in_(gids))
                       .order_by(AlbumGenre.weight.desc(), Album.id)
                       .limit(limit)):
                seen_al.add(al.id)
                out['albums'].append({
                    'uri': al.uri or f'spotify:album:{al.id}', 'name': al.name,
                    'artist': al.artist_name, 'image': al.image_url,
                })
            if aids and len(out['albums']) < limit:
                for al in (Album.select()
                           .join(AlbumArtist, on=(Album.id == AlbumArtist.album_id))
                           .where(AlbumArtist.artist_id.in_(aids))
                           .order_by(Album.name, Album.id)
                           .limit(limit * 3)):
                    if al.id in seen_al:
                        continue
                    seen_al.add(al.id)
                    out['albums'].append({
                        'uri': al.uri or f'spotify:album:{al.id}', 'name': al.name,
                        'artist': al.artist_name, 'image': al.image_url,
                    })
                    if len(out['albums']) >= limit:
                        break

            for a in (Artist.select().where(Artist.id.in_(aids))
                      .order_by(Artist.name, Artist.id).limit(limit)):
                out['artists'].append({
                    'uri': a.uri or f'spotify:artist:{a.id}', 'name': a.name,
                    'image': a.image_url,
                })
        except Exception as e:
            print(f"search_by_genre({name}) error: {e}")
        return out

    # ─── Album cache ───────────────────────────────────────────────────────────

    def get_album(self, album_id):
        """Return Album from cache, or None if missing/stale."""
        try:
            a = Album.get_by_id(album_id)
            if self.is_cache_fresh(a.cached_at, 'album'):
                return a
        except Album.DoesNotExist:
            pass
        return None

    def save_album(self, album_data):
        """Upsert an album from a Spotify API album dict.
        Never overwrites saved/saved_at flags."""
        if not album_data or not album_data.get('id'):
            return None
        album_id = album_data['id']
        images = album_data.get('images') or []
        artists = album_data.get('artists') or []
        artist_name = artists[0].get('name') if artists else None
        row = {
            'id':           album_id,
            'uri':          album_data.get('uri', f'spotify:album:{album_id}'),
            'name':         album_data.get('name'),
            'artist_name':  artist_name,
            'album_type':   album_data.get('album_type'),
            'release_date': album_data.get('release_date'),
            'total_tracks': album_data.get('total_tracks'),
            'image_url':    images[0]['url'] if images else None,
            'storage':      'sp',
            'cached_at':    datetime.datetime.utcnow(),
        }
        # Skip None values on update: a partial source (e.g. a playlist read through
        # Mopidy, which carries no release date or artwork) must enrich the cached row,
        # never blank fields a richer fetch already filled.
        update_fields = {k: v for k, v in row.items() if k != 'id' and v is not None}
        Album.insert(row).on_conflict(action='update', update=update_fields).execute()
        # Link album → artists
        self.name_artists(artists)
        for pos, artist in enumerate(artists):
            if artist.get('id'):
                try:
                    AlbumArtist.insert(
                        {'album_id': album_id, 'artist_id': artist['id'], 'position': pos}
                    ).on_conflict_ignore().execute()
                except Exception:
                    pass
        return album_id

    def mark_album_saved(self, album_id, saved_at=None):
        """Set saved=1 on an album row (create it if needed)."""
        updates = {
            'saved':    1,
            'saved_at': saved_at or datetime.datetime.utcnow(),
        }
        Album.insert({**updates, 'id': album_id}).on_conflict(
            action='update', update=updates,
        ).execute()

    def mark_album_unsaved(self, album_id):
        """Clear saved=0 on an album row (no-op if the row doesn't exist)."""
        Album.update(saved=0, saved_at=None).where(Album.id == album_id).execute()

    def is_album_saved_local(self, album_id):
        """True if the album row is marked saved (local cache)."""
        try:
            a = Album.get_or_none(Album.id == album_id)
            return bool(a and a.saved)
        except Exception:
            return False

    def reconcile_saved_albums(self, seen_ids):
        """Clear `saved` on every album Spotify no longer lists, and say which.

        **The caller must have swept the WHOLE library and checked its own count
        against Spotify's `total` before calling this.** It is the one operation in
        the cache that removes something nobody asked to remove, and a half-read
        page looks exactly like an emptied library — a rate limit in the middle of
        the paging would otherwise unsave everything. An empty set is refused for
        the same reason: it is far more likely to mean "the sweep failed" than
        "you own no albums".

        Returns the ids it cleared, so the caller can log a change of this weight
        rather than make it silently."""
        seen = {i for i in (seen_ids or []) if i}
        if not seen:
            return []
        gone = [a.id for a in Album.select(Album.id)
                .where((Album.saved == 1) & Album.id.not_in(list(seen)))]
        if gone:
            Album.update(saved=0, saved_at=None).where(Album.id.in_(gone)).execute()
        return gone

    def get_saved_album_ids(self):
        """Return list of album IDs where saved=1."""
        return [a.id for a in Album.select(Album.id).where(Album.saved == 1)]

    def get_saved_albums(self, limit=200, offset=0):
        """Saved albums as picker rows (uri/name/sub/image), paged.

        Returns (rows, has_more) — the extra row probed beyond `limit` is what
        says whether there is a next page, the same shape get_favorite_rows uses.
        Paged because the mosaic in the Full view lists the lot (248 here), where
        the box editor only ever showed a capped picker."""
        rows = list(Album.select().where(Album.saved == 1)
                    .order_by(Album.name, Album.id).limit(limit + 1).offset(offset))
        more = len(rows) > limit
        return ([{'uri': a.uri or f'spotify:album:{a.id}',
                  'name': a.name or a.id,
                  'sub': a.artist_name or '',
                  'image': a.image_url or ''} for a in rows[:limit]], more)

    def save_album_track(self, album_id, track_uri, position=0):
        """Link a track_uri to an album_id in AlbumTrack cache."""
        if not album_id or not track_uri:
            return
        try:
            AlbumTrack.insert(
                {'album_id': album_id, 'track_uri': track_uri, 'position': position}
            ).on_conflict_ignore().execute()
        except Exception:
            pass

    def get_album_tracks(self, album_id):
        """Return ordered list of track URIs for album_id from AlbumTrack cache, or None."""
        if not album_id:
            return None
        try:
            rows = list(
                AlbumTrack.select(AlbumTrack.track_uri)
                .where(AlbumTrack.album_id == album_id)
                .order_by(AlbumTrack.position)
            )
            if rows:
                return [r.track_uri for r in rows]
        except Exception:
            pass
        return None

    def search_local(self, query, limit=15, offset=0):
        """Keyword search across cached content — the DB-first half of the
        content-search feature. Tracks/artists/albums by name; podcast/info
        episodes by name (Track.option_type). Radio isn't Track-backed (a live
        stream is never logged like a played track) — see
        O2mToMopidy.search_radio_stations for that one.

        Every query is explicitly ordered: `offset` powers the UI's "load more",
        and OFFSET without ORDER BY is undefined in MySQL, so pages would
        silently overlap or skip rows."""
        results = {'tracks': [], 'artists': [], 'albums': [], 'playlists': [], 'podcasts': [], 'info': [], 'boxes': []}
        for b in (Box.select().where(Box.description.contains(query))
                  .order_by(Box.description, Box.uid).limit(limit).offset(offset)):
            results['boxes'].append({
                'uid': b.uid, 'description': b.description,
                'option_type': b.option_type, 'image': b.image_url,
            })
        for t in (Track.select()
                  .where(Track.name.contains(query) & ~(Track.option_type.in_(['podcast', 'info'])))
                  .order_by(Track.last_read_date.desc(), Track.uri)
                  .limit(limit).offset(offset)):
            results['tracks'].append({
                'uri': t.uri, 'name': t.name, 'length': t.duration_ms,
                'artists': self._track_artists(t.uri),
            })
        for ot, bucket in (('podcast', 'podcasts'), ('info', 'info')):
            for t in (Track.select()
                      .where((Track.option_type == ot) & Track.name.contains(query))
                      .order_by(Track.last_read_date.desc(), Track.uri)
                      .limit(limit).offset(offset)):
                results[bucket].append({'uri': t.uri, 'name': t.name, 'length': t.duration_ms})
        for a in (Artist.select().where(Artist.name.contains(query))
                  .order_by(Artist.name, Artist.id).limit(limit).offset(offset)):
            results['artists'].append({
                'uri': a.uri or f'spotify:artist:{a.id}', 'name': a.name, 'image': a.image_url,
            })
        for al in (Album.select().where(Album.name.contains(query))
                   .order_by(Album.name, Album.id).limit(limit).offset(offset)):
            results['albums'].append({
                'uri': al.uri or f'spotify:album:{al.id}', 'name': al.name,
                'artist': al.artist_name, 'image': al.image_url,
            })
        # Library playlists first, then the ones o2m only caches because a box
        # names them (Discover Weekly, someone else's): those start
        # in_library=False and were left out, so a playlist a box plays could
        # not be found by its name.
        _in_lib = (Playlist.in_library.is_null()) | (Playlist.in_library == True)  # noqa: E712
        for pl in (Playlist.select()
                   .where(Playlist.name.contains(query))
                   .order_by(_in_lib.desc(), Playlist.name, Playlist.id)
                   .limit(limit).offset(offset)):
            results['playlists'].append({
                'uri': pl.uri or f'spotify:playlist:{pl.id}', 'name': pl.name or pl.id,
                'image': pl.image_url,
            })
        return results

    def _track_artists(self, track_uri):
        """Artist(s) of a track from the TrackArtist join, cache-only:
        [{'uri', 'name'}, ...] ordered by TrackArtist.position (0 = main artist).

        The URI is what makes each name clickable on its own in the UI — a
        collaboration is several artists, and a list of bare names could only ever
        link to one of them. Position is the order Spotify gave, and it is the only
        place it survives: mopidy carries `Track.artists` as a frozenset.

        An artist_id with no Artist row (the catalogue cache is filled lazily) has
        no name to show, so it is skipped — as it already was."""
        try:
            rows = (TrackArtist
                    .select(TrackArtist.artist_id, Artist.name, Artist.uri)
                    .join(Artist, JOIN.LEFT_OUTER, on=(Artist.id == TrackArtist.artist_id))
                    .where(TrackArtist.track_uri == track_uri)
                    .order_by(TrackArtist.position)
                    .objects())
            return [{'uri': r.uri or f'spotify:artist:{r.artist_id}', 'name': r.name}
                    for r in rows if r.name]
        except Exception:
            return []

    def get_album_detail(self, album_id):
        """DB-cached album detail (metadata + ordered tracks). None if nothing cached."""
        if not album_id:
            return None
        a = Album.get_or_none(Album.id == album_id)
        tracks = list(Track.select()
                      .where(Track.album_id == album_id)
                      .order_by(Track.track_number))
        if a is None and not tracks:
            return None
        # "Cached" has to mean COMPLETE, not non-empty. With no total_tracks to
        # compare against, the count was compared with itself — always equal, so a
        # handful of played tracks passed as a whole record and shadowed the live
        # lookup. 2,057 of 8,284 album rows carry no total; they are partial until
        # the backfill gives them one.
        known_total = a.total_tracks if a else None
        total = known_total or len(tracks)
        return {
            'source':  'db',
            'name':    a.name if a else None,
            'artist':  a.artist_name if a else None,
            'image':   a.image_url if a else None,
            'total':   total,
            # Partial = the DB only has some of the album's tracks (not a full catalog);
            # the client falls back to a live lookup for a complete listing.
            'partial': bool(not known_total or len(tracks) < known_total),
            'release': a.release_date if a else None,
            'tracks': [self._track_dict(t) for t in tracks],
        }

    def _track_dict(self, t):
        """Normalized track dict with the O2M per-track cache fields (status/mood/…)."""
        return {
            'uri': t.uri, 'name': t.name, 'length': t.duration_ms,
            'track_number': t.track_number,
            'artists': self._track_artists(t.uri),
            'local': bool(t.local_uri),
            'option_type': t.option_type,
            'mood': (t.mood if (t.mood and t.mood != '_') else None),
            'energy': t.energy, 'valence': t.valence,
            # Same field set as /api/track_info, so a track row renders identically
            # whether the list came from here or from the now-playing tracklist.
            'popularity': t.popularity,
            'liked': bool(t.liked),
            'disliked': bool(t.disliked),
        }

    # ─── Track (stats) cache ───────────────────────────────────────────────────

    def get_cached_album_id(self, track_uri):
        """Return album_id for track_uri from DB (any freshness), or None."""
        try:
            t = Track.get_by_id(track_uri)
            if t.album_id:
                return t.album_id
        except Exception:
            pass
        return None

    def is_track_named(self, uri):
        """Whether the row has its title and its artists."""
        return (Track.select().where((Track.uri == uri) & Track.name.is_null(False)).exists()
                and TrackArtist.select().where(TrackArtist.track_uri == uri).exists())

    def get_unnamed_tracks(self):
        """Uris of the Spotify tracks without a title or an artist, the most played first."""
        return [t.uri for t in Track.select(Track.uri).where(
            Track.uri.startswith('spotify:track:')
            & (Track.name.is_null()
               | ~fn.EXISTS(TrackArtist.select(TrackArtist.track_uri).where(TrackArtist.track_uri == Track.uri)))
        ).order_by(Track.read_count.desc())]

    def get_tracks_of_unnamed_artists(self):
        """One track of each artist whose name is not known: it is what names them."""
        rows = (TrackArtist.select(fn.MIN(TrackArtist.track_uri))
                .join(Artist, JOIN.LEFT_OUTER, on=(Artist.id == TrackArtist.artist_id))
                .where(Artist.name.is_null() & TrackArtist.track_uri.startswith('spotify:track:'))
                .group_by(TrackArtist.artist_id).tuples())
        return list(dict.fromkeys(r[0] for r in rows))

    def save_track_metadata(self, track_data):
        """Update (or create) a Stats row with Spotify track metadata.

        *track_data* is the Spotify API track dict (full or simplified).
        Playback stats (read_count etc.) are never overwritten.
        """
        if not track_data or not track_data.get('uri'):
            return None
        uri = track_data['uri']
        album = track_data.get('album') or {}
        album_id = album.get('id')

        updates = {
            'name':         track_data.get('name'),
            'duration_ms':  track_data.get('duration_ms'),
            'track_number': track_data.get('track_number'),
            'album_id':     album_id,
            'preview_url':  track_data.get('preview_url'),
            'cached_at':    datetime.datetime.utcnow(),
            'storage':      'local' if uri.startswith('local:') else 'sp',
        }

        # Upsert: create stat row if not present, update metadata fields otherwise.
        # Same rule as save_album — a partial source must not blank fields already filled.
        Track.insert({**updates, 'uri': uri}).on_conflict(
            action='update',
            update={k: v for k, v in updates.items() if v is not None},
        ).execute()

        # Cache album when present
        if album and album_id:
            self.save_album(album)

        # Link track → album
        if album_id:
            self.save_album_track(album_id, uri, track_data.get('track_number') or 0)

        # Link track → artists
        self.name_artists(track_data.get('artists'))
        for pos, artist in enumerate(track_data.get('artists') or []):
            if artist.get('id'):
                try:
                    TrackArtist.insert(
                        {'track_uri': uri, 'artist_id': artist['id'], 'position': pos}
                    ).on_conflict_ignore().execute()
                except Exception:
                    pass

        return uri

    def mark_track_liked(self, uri, liked_at=None):
        """Set liked=1 on a track row (create it if needed)."""
        if isinstance(liked_at, str):
            try:
                liked_at = datetime.datetime.strptime(liked_at, '%Y-%m-%dT%H:%M:%SZ')
            except Exception:
                liked_at = None
        updates = {
            'liked':    1,
            'liked_at': liked_at or datetime.datetime.utcnow(),
        }
        Track.insert({**updates, 'uri': uri}).on_conflict(
            action='update',
            update=updates,
        ).execute()

    def reconcile_liked(self, liked_uris):
        """Clear liked=1 on SPOTIFY tracks no longer in the Spotify liked set
        (un-likes done directly on Spotify). `liked_uris` = the COMPLETE set
        currently liked. Callers MUST pass it only after a complete fetch, and skip
        the call when the set is empty (guarded here too) so a transient empty API
        response can never wipe every like.

        Scoped to `spotify:track:` deliberately. The heart writes `liked` for ANY
        uri — a podcast episode included, which is what makes "Favourite episodes"
        possible — and an episode can never appear in Spotify's saved set. Without
        the scope this reconciliation silently un-liked every episode on the next
        sync: verified, a freshly liked episode came back at liked=0."""
        if not liked_uris:
            return 0
        try:
            return (Track.update(liked=0, liked_at=None)
                    .where((Track.liked == 1)
                           & Track.uri.startswith('spotify:track:')
                           & (Track.uri.not_in(list(liked_uris))))
                    .execute())
        except Exception as e:
            self.log.error(f"reconcile_liked: {e}")
            return 0

    def get_liked_track_uris(self):
        """Return the liked MUSIC uris. Every caller fills a music mix (the AUTO
        favorites bucket, spotify:library2), and a liked episode or video is a like
        too: it reached 'Auto music' 12 times and was skipped 12 times. Spoken
        content has its own lines (infos:library, podcasts:unfinished, meta_*)."""
        return [t.uri for t in Track.select(Track.uri).where(
            (Track.liked == 1)
            & (Track.uri.startswith('spotify:track:') | Track.uri.startswith('local:'))
            & ((Track.option_type.is_null()) | ~(Track.option_type << ['podcast', 'info'])))]

    def is_album_track_cache_fresh(self, album_id):
        """True if AlbumTrack count matches album.total_tracks AND cache is within TTL."""
        try:
            album = Album.get_by_id(album_id)
            cached_count = AlbumTrack.select().where(AlbumTrack.album_id == album_id).count()
            if cached_count == 0:
                return False
            # If we know the total, require a full cache before considering it fresh
            if album.total_tracks and cached_count < album.total_tracks:
                return False
            return self.is_cache_fresh(album.cached_at, 'album_track')
        except Exception:
            return False
