"""Energy, valence and mood of the tracks: what is missing, what was found."""

import datetime
from collections import Counter

from peewee import Case, fn

from o2m_core import util
from o2m_core.o2mmodels import (
    Album, AlbumTrack, Artist, MoodBefore, Track, TrackArtist, db,
)


class MoodsMixin:

    def get_tracks_without_mood(self, limit=50):
        """Return [(uri, track_name, artist_name, album_name, album_id), ...] for tracks that
        have a name but no mood yet (mood IS NULL), ordered by most-listened first.
        Tracks marked mood='_' (nothing known) are excluded.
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

    def get_sentinel_tracks(self, limit=50):
        """[(uri, track_name, artist_name, album_name, album_id)] for some of the tracks
        marked '_' (nothing known when they were tried), at random."""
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
                ORDER BY RAND()
                LIMIT %s
            """, (limit,))
            return [(r[0], r[1], r[2], r[3], r[4]) for r in rows]
        except Exception as e:
            print(f"get_sentinel_tracks error: {e}")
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

    # Asked again this long after an answer that did not know the track.
    _SOUND_RETRY_DAYS = 90

    def _sound_owed(self):
        """Spotify tracks whose sound was never asked for, or not known a while ago."""
        old = datetime.datetime.utcnow() - datetime.timedelta(days=self._SOUND_RETRY_DAYS)
        return (Track.uri.startswith('spotify:track:')
                & (Track.sound_at.is_null() | (Track.tempo.is_null() & (Track.sound_at < old))))

    def get_tracks_without_sound(self, limit=1000):
        """Uris to ask the sound of: the most played first, those without a mood before
        the others at equal plays."""
        no_mood = Case(None, [(Track.mood.is_null() | (Track.mood == '_'), 0)], 1)
        return [t.uri for t in Track.select(Track.uri).where(self._sound_owed())
                .order_by(Track.read_count_end.desc(), no_mood).limit(limit)]

    def lacks_mood(self, uri):
        return Track.select().where(
            (Track.uri == uri) & (Track.mood.is_null() | (Track.mood == '_') | Track.energy.is_null())
        ).exists()

    def count_tracks_without_sound(self):
        return Track.select().where(self._sound_owed()).count()

    def save_sound(self, found, asked):
        """Store what `audiofeatures` measured: {uri: features} among the uris asked.
        Tempo, key and mode go on every track; energy, valence and mood on every track
        whose mood was not set by hand, the replaced one kept in MoodBefore. Returns how
        many moods were written."""
        now, given = datetime.datetime.utcnow(), 0
        with db.atomic():
            for uri in asked:
                f = found.get(uri)
                if not f:
                    Track.update(sound_at=now).where(Track.uri == uri).execute()
                    continue
                Track.update(sound_at=now, tempo=f['tempo'], major=f['major'],
                             music_key=f['music_key']).where(Track.uri == uri).execute()
                free = ((Track.uri == uri) & Track.mood_edited_at.is_null()
                        & (Track.mood_source.is_null() | (Track.mood_source != 'hand')))
                old = Track.select(Track.mood, Track.energy, Track.valence, Track.mood_source).where(free).first()
                if old is None:
                    continue
                if old.mood_source != 'sound' and (old.energy is not None or old.mood not in (None, '_')):
                    MoodBefore.insert(uri=uri, mood=old.mood, energy=old.energy,
                                      valence=old.valence).on_conflict_ignore().execute()
                given += Track.update(
                    energy=f['energy'], valence=f['valence'], mood_source='sound',
                    mood=util.mood_from_energy_valence(f['energy'], f['valence']),
                ).where(free).execute()
        return given

    def sort_hand_moods(self):
        """Tell the moods set by hand from the others, once; the others lose the lock they
        were born with (see unlock_untouched_moods) and can be redone.

        By hand: a value with more than three decimals (a point dragged on the matrix; the
        automatic ones are all rounded to three), or a lock set later than the row was
        opened and alone in its second (a word or a figure typed; a fill opens many rows at
        once). From here on `mood_source` says it."""
        flag = 'sort_hand_moods'
        try:
            if self.get_cache_meta(flag)[0]:
                return 0, 0
            rows = db.execute_sql(
                'SELECT uri, mood, energy, valence, mood_edited_at, last_read_date, mood_source FROM track'
                ' WHERE mood_edited_at IS NOT NULL OR energy IS NOT NULL OR valence IS NOT NULL').fetchall()
            seconds = Counter(r[4] for r in rows if r[4] is not None)

            def by_hand(r):
                _uri, mood, energy, valence, locked, opened, source = r
                if source:
                    return source == 'hand'
                if any(x is not None and abs(x - round(x, 3)) > 2e-6 for x in (energy, valence)):
                    return True
                if locked is None or (mood in (None, '_') and energy is None and valence is None):
                    return False
                return seconds[locked] == 1 and bool(opened) and abs(locked - opened) >= 5
            hand = [r for r in rows if by_hand(r)]
            kept = {r[0] for r in hand}
            free = [r[0] for r in rows if r[4] is not None and r[0] not in kept]
            now = datetime.datetime.utcnow()
            with db.atomic():
                for i in range(0, len(hand), 500):
                    uris = [r[0] for r in hand[i:i + 500]]
                    Track.update(mood_source='hand').where(Track.uri.in_(uris)).execute()
                    Track.update(mood_edited_at=now).where(
                        Track.uri.in_(uris) & Track.mood_edited_at.is_null()).execute()
                for i in range(0, len(free), 500):
                    Track.update(mood_edited_at=None).where(Track.uri.in_(free[i:i + 500])).execute()
            self.set_cache_meta(flag, 1)
            print(f"{flag}: {len(hand)} moods set by hand are kept, {len(free)} tracks unlocked")
            return len(hand), len(free)
        except Exception as e:
            print(f"{flag}: {e}")
            return 0, 0

    def update_track_features(self, uri, mood=None, energy=None, valence=None):
        updates = {}
        if mood is not None:
            updates[Track.mood] = mood
        if energy is not None:
            updates[Track.energy] = energy
        if valence is not None:
            updates[Track.valence] = valence
        if updates:
            updates[Track.mood_source] = 'tags' if mood != '_' else None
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
        updates['mood_source'] = 'hand'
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
