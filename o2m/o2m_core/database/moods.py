"""Energy, valence and mood of the tracks: what is missing, what was found."""

import datetime

from peewee import JOIN, fn

from o2m_core.o2mmodels import (
    Album, AlbumTrack, Artist, ArtistGenre, Track, TrackArtist, db,
)


class MoodsMixin:

    def get_tracks_without_mood(self, limit=50):
        """Return [(uri, track_name, artist_name, album_name, album_id), ...] for tracks that
        have a name but no mood yet (mood IS NULL), ordered by most-listened first.
        Tracks marked mood='_' (no Last.fm data found) are excluded.
        Falls back to album.artist_name when the artist row is missing from the artist table."""
        try:
            rows = db.execute_sql("""
                SELECT t.uri, t.name,
                       COALESCE(a.name, al.artist_name) AS artist_name,
                       al.name AS album_name,
                       al.id   AS album_id
                FROM track t
                JOIN trackartist ta ON ta.track_uri = t.uri AND ta.position = 0
                LEFT JOIN artist a ON a.id = ta.artist_id
                LEFT JOIN album al ON al.id = t.album_id
                WHERE t.mood IS NULL
                  AND t.mood_edited_at IS NULL
                  AND t.name IS NOT NULL
                  AND COALESCE(a.name, al.artist_name) IS NOT NULL
                ORDER BY t.read_count_end DESC
                LIMIT %s
            """, (limit,))
            return [(r[0], r[1], r[2], r[3], r[4]) for r in rows]
        except Exception as e:
            print(f"get_tracks_without_mood error: {e}")
            return []

    def count_tracks_without_mood(self):
        """Return count of tracks with no mood data (NULL only, excludes '_' sentinel).
        Uses the same logic as get_tracks_without_mood (COALESCE artist fallback)."""
        try:
            row = db.execute_sql("""
                SELECT COUNT(DISTINCT t.uri)
                FROM track t
                JOIN trackartist ta ON ta.track_uri = t.uri AND ta.position = 0
                LEFT JOIN artist a ON a.id = ta.artist_id
                LEFT JOIN album al ON al.id = t.album_id
                WHERE t.mood IS NULL
                  AND t.mood_edited_at IS NULL
                  AND t.name IS NOT NULL
                  AND COALESCE(a.name, al.artist_name) IS NOT NULL
            """).fetchone()
            return row[0] if row else 0
        except Exception as e:
            print(f"count_tracks_without_mood error: {e}")
            return -1

    def get_sentinel_tracks_with_artist_genres(self, limit=50):
        """Return [(uri, track_name, artist_name, album_name, album_id)] for tracks with mood='_'
        whose primary artist now has genres in ArtistGenre — eligible for a retry."""
        try:
            rows = (
                Track.select(Track.uri, Track.name, Artist.name.alias('artist_name'),
                             Album.name.alias('album_name'), Album.id.alias('album_id'))
                .join(TrackArtist, on=(Track.uri == TrackArtist.track_uri))
                .join(Artist, on=(TrackArtist.artist_id == Artist.id))
                .join(ArtistGenre, on=(ArtistGenre.artist_id == Artist.id))
                .switch(Track)
                .join(Album, JOIN.LEFT_OUTER, on=(Track.album_id == Album.id))
                .where(
                    (Track.mood == '_') &
                    Track.mood_edited_at.is_null() &
                    Track.name.is_null(False) &
                    Artist.name.is_null(False) &
                    (TrackArtist.position == 0)
                )
                .order_by(Track.read_count_end.desc())
                .limit(limit)
                .namedtuples()
            )
            return [(r.uri, r.name, r.artist_name,
                     getattr(r, 'album_name', None),
                     getattr(r, 'album_id', None)) for r in rows]
        except Exception as e:
            print(f"get_sentinel_tracks_with_artist_genres error: {e}")
            return []

    def get_all_sentinel_tracks(self, limit=50):
        """Return [(uri, track_name, artist_name, album_name, album_id)] for ALL mood='_' tracks
        with a name and artist — no filter on ArtistGenre existence."""
        try:
            rows = db.execute_sql("""
                SELECT t.uri, t.name,
                       COALESCE(a.name, al.artist_name) AS artist_name,
                       al.name AS album_name,
                       al.id   AS album_id
                FROM track t
                JOIN trackartist ta ON ta.track_uri = t.uri AND ta.position = 0
                LEFT JOIN artist a ON a.id = ta.artist_id
                LEFT JOIN album al ON al.id = t.album_id
                WHERE t.mood = '_'
                  AND t.mood_edited_at IS NULL
                  AND t.name IS NOT NULL
                  AND COALESCE(a.name, al.artist_name) IS NOT NULL
                ORDER BY t.read_count_end DESC
                LIMIT %s
            """, (limit,))
            return [(r[0], r[1], r[2], r[3], r[4]) for r in rows]
        except Exception as e:
            print(f"get_all_sentinel_tracks error: {e}")
            return []

    def get_artist_genres_for_track(self, track_uri):
        """Return genre name strings for the primary artist of a track (ArtistGenre fallback)."""
        try:
            rows = db.execute_sql("""
                SELECT g.name FROM genre g
                JOIN artistgenre ag ON ag.genre_id = g.id
                JOIN trackartist ta ON ta.artist_id = ag.artist_id
                WHERE ta.track_uri = %s AND ta.position = 0
                ORDER BY g.name
            """, (track_uri,))
            return [r[0] for r in rows]
        except Exception as e:
            print(f"get_artist_genres_for_track error: {e}")
            return []

    def get_spotify_tracks_without_features(self, limit=100):
        """Return list of spotify:track: URIs where energy IS NULL or mood='_', ordered by play count."""
        try:
            rows = db.execute_sql("""
                SELECT t.uri FROM track t
                WHERE t.uri LIKE 'spotify:track:%%'
                  AND (t.energy IS NULL OR t.mood = '_')
                ORDER BY t.read_count_end DESC
                LIMIT %s
            """, (limit,))
            return [r[0] for r in rows]
        except Exception as e:
            print(f"get_spotify_tracks_without_features error: {e}")
            return []

    def count_spotify_tracks_without_features(self):
        try:
            row = db.execute_sql("""
                SELECT COUNT(*) FROM track
                WHERE uri LIKE 'spotify:track:%%'
                  AND (energy IS NULL OR mood = '_')
            """).fetchone()
            return row[0] if row else 0
        except Exception as e:
            print(f"count_spotify_tracks_without_features error: {e}")
            return -1

    def update_track_features(self, uri, mood=None, energy=None, valence=None):
        updates = {}
        if mood is not None:
            updates[Track.mood] = mood
        if energy is not None:
            updates[Track.energy] = energy
        if valence is not None:
            updates[Track.valence] = valence
        if updates:
            # Never overwrite a manually-edited (locked) track.
            Track.update(updates).where(
                (Track.uri == uri) & (Track.mood_edited_at.is_null())
            ).execute()

    def upsert_track_features(self, uri, mood=None, energy=None, valence=None):
        """Comme update_track_features mais crée la ligne si absente (édition manuelle).
        Pose mood_edited_at = now → verrouille la track contre tout écrasement futur
        par le warmup (même si seuls energy/valence sont édités, mood restant NULL)."""
        updates = {}
        if mood is not None:
            updates['mood'] = mood
        if energy is not None:
            updates['energy'] = energy
        if valence is not None:
            updates['valence'] = valence
        if not updates:
            return
        updates['mood_edited_at'] = datetime.datetime.utcnow()
        Track.insert({**updates, 'uri': uri}).on_conflict(
            action='update', update=updates,
        ).execute()

    def get_mood_distribution(self):
        """Return energy/valence stats for UI calibration: count, mean, std per axis."""
        try:
            count, *figures = (
                Track.select(fn.COUNT(Track.uri),
                             fn.AVG(Track.energy), fn.MIN(Track.energy), fn.MAX(Track.energy),
                             fn.AVG(Track.valence), fn.MIN(Track.valence), fn.MAX(Track.valence))
                .where(Track.energy.is_null(False) & Track.valence.is_null(False))
                .scalar(as_tuple=True))
            if not count:
                return {'count': 0}
            e_mean, e_min, e_max, v_mean, v_min, v_max = (round(float(x), 3) for x in figures)
            return {
                'count': count,
                'energy': {'mean': e_mean, 'min': e_min, 'max': e_max},
                'valence': {'mean': v_mean, 'min': v_min, 'max': v_max},
            }
        except Exception as e:
            print(f"get_mood_distribution error: {e}")
            return {}

    def get_track_mood_points(self, uris):
        """{uri: {energy, valence, popularity, name, artist, artist_uri, length}}
        for the uris that carry BOTH
        values — what the box editor's mood section plots (boxmood.measure).
        The artist is the track's main one (TrackArtist position 0). Chunked,
        since a tag line hands over up to 2000 uris."""
        out = {}
        uris = [u for u in dict.fromkeys(uris or []) if u]
        for i in range(0, len(uris), 500):
            chunk = uris[i:i + 500]
            try:
                rows = (Track.select(Track.uri, Track.name, Track.energy, Track.valence,
                                     Track.popularity, Track.duration_ms)
                        .where(Track.uri.in_(chunk), Track.energy.is_null(False),
                               Track.valence.is_null(False)).tuples())
                for uri, name, e, v, pop, dur in rows:
                    out[uri] = {'energy': float(e), 'valence': float(v),
                                'popularity': None if pop is None else float(pop),
                                'name': name or '', 'artist': '', 'artist_uri': '',
                                'length': dur or 0}
                if out:
                    found = [u for u in chunk if u in out]
                    q = (TrackArtist.select(TrackArtist.track_uri, Artist.name, Artist.id)
                         .join(Artist, on=(TrackArtist.artist_id == Artist.id))
                         .where(TrackArtist.track_uri.in_(found), TrackArtist.position == 0)
                         .tuples()) if found else []
                    for uri, aname, aid in q:
                        out[uri]['artist'] = aname or ''
                        out[uri]['artist_uri'] = f'spotify:artist:{aid}' if aid else ''
                    # No artist link (about a third of a playlist here): the
                    # album's denormalized artist is the next best name.
                    bare = [u for u in found if not out[u]['artist']]
                    if bare:
                        q = (AlbumTrack.select(AlbumTrack.track_uri, Album.artist_name)
                             .join(Album, on=(AlbumTrack.album_id == Album.id))
                             .where(AlbumTrack.track_uri.in_(bare)).tuples())
                        for uri, aname in q:
                            if aname and not out[uri]['artist']:
                                out[uri]['artist'] = aname
            except Exception as e:
                self.log.error(f"get_track_mood_points: {e}")
        return out
