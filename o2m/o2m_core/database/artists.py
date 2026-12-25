"""Artists and genres, and the tags scored into moods."""

import datetime
import math
import random

from peewee import fn

from o2m_core.o2mmodels import (
    Album, AlbumArtist, AlbumGenre, Artist, ArtistGenre, Genre, TagFeature, Track,
    TrackArtist, TrackGenre, db,
)
from o2m_core.database.common import CACHE_TTL, _GENRE_NOISE, _is_noise_genre, _normalize_genre


class ArtistsMixin:

    # ─── Cache helpers ─────────────────────────────────────────────────────────

    def is_cache_fresh(self, cached_at, entity_type='track'):
        """Return True if *cached_at* is within the TTL for *entity_type*."""
        if cached_at is None:
            return False
        ttl_days = CACHE_TTL.get(entity_type, 30)
        if isinstance(cached_at, (int, float)):
            cached_at = datetime.datetime.utcfromtimestamp(cached_at)
        return (datetime.datetime.utcnow() - cached_at).days < ttl_days

    # ─── Artist cache ──────────────────────────────────────────────────────────

    def get_artist(self, artist_id):
        """Return Artist from cache, or None if missing/stale."""
        try:
            a = Artist.get_by_id(artist_id)
            if self.is_cache_fresh(a.cached_at, 'artist'):
                return a
        except Artist.DoesNotExist:
            pass
        return None

    def save_artist(self, artist_data):
        """Upsert an artist from a Spotify API artist dict.
        Never overwrites followed/followed_at flags."""
        if not artist_data or not artist_data.get('id'):
            return None
        artist_id = artist_data['id']
        images = artist_data.get('images') or []
        followers = artist_data.get('followers') or {}
        row = {
            'id':         artist_id,
            'uri':        artist_data.get('uri', f'spotify:artist:{artist_id}'),
            'name':       artist_data.get('name'),
            'popularity': artist_data.get('popularity'),
            'followers':  followers.get('total'),
            'image_url':  images[0]['url'] if images else None,
            'storage':    'sp',
            'cached_at':  datetime.datetime.utcnow(),
        }
        update_fields = {k: v for k, v in row.items() if k != 'id'}
        Artist.insert(row).on_conflict(action='update', update=update_fields).execute()
        if artist_data.get('genres'):
            self.save_artist_genres(artist_id, artist_data['genres'])
        return artist_id

    def name_artists(self, artists):
        """Open the row of each [{'id', 'name'}] that has none: every pass on tags starts
        from the name. `cached_at` stays empty, the rest being unknown (`get_artist`)."""
        named = {a['id']: a['name'] for a in artists or [] if a.get('id') and a.get('name')}
        if not named:
            return
        known = {a.id: a.name for a in
                 Artist.select(Artist.id, Artist.name).where(Artist.id.in_(list(named)))}
        for artist_id, name in named.items():
            if artist_id not in known:
                Artist.insert(id=artist_id, uri=f'spotify:artist:{artist_id}', name=name,
                              cached_at=None, followed_at=None).on_conflict_ignore().execute()
            elif not known[artist_id]:
                Artist.update(name=name).where(Artist.id == artist_id).execute()

    def mark_artist_followed(self, artist_id, followed_at=None):
        """Set followed=1 on an artist row (create it if needed)."""
        updates = {
            'followed':    1,
            'followed_at': followed_at or datetime.datetime.utcnow(),
        }
        Artist.insert({**updates, 'id': artist_id}).on_conflict(
            action='update', update=updates,
        ).execute()

    def mark_artist_unfollowed(self, artist_id):
        """Clear followed=0 on an artist row (no-op if the row doesn't exist)."""
        Artist.update(followed=0, followed_at=None).where(Artist.id == artist_id).execute()

    def get_followed_artist_ids(self):
        """Return list of artist IDs where followed=1."""
        return [a.id for a in Artist.select(Artist.id).where(Artist.followed == 1)]

    def save_artist_genres(self, artist_id, genres):
        """Upsert normalized genre list and link them to *artist_id*."""
        for genre_name in genres:
            n = _normalize_genre(genre_name)
            if not n or _is_noise_genre(n):
                continue
            genre, _ = Genre.get_or_create(name=n)
            try:
                ArtistGenre.insert(
                    {'artist_id': artist_id, 'genre_id': genre.id}
                ).on_conflict_ignore().execute()
            except Exception:
                pass

    def get_artist_genres(self, artist_id):
        """Return list of genre name strings for *artist_id*."""
        rows = (Genre
                .select()
                .join(ArtistGenre, on=(Genre.id == ArtistGenre.genre_id))
                .where(ArtistGenre.artist_id == artist_id))
        return [g.name for g in rows]

    def save_track_genres(self, track_uri, tags_wc):
        """Persist [(tag_name, weight)] for a track (from track.getTopTags). Normalizes names."""
        for tag_name, weight in tags_wc:
            n = _normalize_genre(tag_name)
            if not n or _is_noise_genre(n):
                continue
            genre, _ = Genre.get_or_create(name=n)
            try:
                TrackGenre.insert({'track_uri': track_uri, 'genre_id': genre.id, 'weight': weight}
                                  ).on_conflict_replace().execute()
            except Exception:
                pass

    def save_album_genres(self, album_id, tags_wc):
        """Persist [(tag_name, weight)] for an album (from album.getTopTags). Normalizes names."""
        for tag_name, weight in tags_wc:
            n = _normalize_genre(tag_name)
            if not n or _is_noise_genre(n):
                continue
            genre, _ = Genre.get_or_create(name=n)
            try:
                AlbumGenre.insert({'album_id': album_id, 'genre_id': genre.id, 'weight': weight}
                                  ).on_conflict_replace().execute()
            except Exception:
                pass

    def get_track_genres(self, track_uri):
        """Return [(name, weight)] for a track, or [] if not cached."""
        try:
            rows = (Genre
                    .select(Genre.name, TrackGenre.weight)
                    .join(TrackGenre, on=(Genre.id == TrackGenre.genre_id))
                    .where(TrackGenre.track_uri == track_uri))
            return [(r.name, r.trackgenre.weight) for r in rows]
        except Exception:
            return []

    def get_album_genres(self, album_id):
        """Return [(name, weight)] for an album, or [] if not cached."""
        try:
            rows = (Genre
                    .select(Genre.name, AlbumGenre.weight)
                    .join(AlbumGenre, on=(Genre.id == AlbumGenre.genre_id))
                    .where(AlbumGenre.album_id == album_id))
            return [(r.name, r.albumgenre.weight) for r in rows]
        except Exception:
            return []

    def get_genres_with_counts(self, limit=100):
        """Return [{name, count}] genres sorted by number of associated tracks."""
        try:
            rows = (Genre.select(Genre.name, fn.COUNT(ArtistGenre.artist_id).alias('cnt'))
                    .join(ArtistGenre, on=(Genre.id == ArtistGenre.genre_id))
                    .group_by(Genre.id)
                    .order_by(fn.COUNT(ArtistGenre.artist_id).desc())
                    .limit(limit)
                    .namedtuples())
            return [{'name': r.name, 'count': r.cnt} for r in rows]
        except Exception as e:
            print(f"get_genres_with_counts error: {e}")
            return []

    def get_top_tags(self, limit=300, min_tracks=20, min_artists=3):
        """The tags worth offering as something to put on: [{name, count}], most
        tracks first. Counted in TRACKS rather than artists (get_genres_with_counts)
        because a tag is activated for what it will play, and one prolific artist
        and one single are not the same weight there.

        A tag reaches a track through its artist (see search_by_genre). The join
        stops at trackartist on purpose: going on to `track` to drop unnamed rows
        took 8.5 s against 0.44 s, for a count that only orders a list. Tags the
        scoring already treats as noise ("favorites", "seen live", nationalities…)
        are left out — nobody activates "awesome".

        So are tags carried by fewer than `min_artists` artists. A tag one artist
        carries IS that artist, already on the Artists shelf — and that is where
        the junk lives: 169 of 439 tags here were single-artist, among them "the",
        "of", "and", artist names ("serge gainsbourg") and private labels
        ("cooljazzgdchill"). Three artists keeps 204, with no list to maintain."""
        try:
            noise = set(_GENRE_NOISE) | {t.tag for t in TagFeature.select(TagFeature.tag).where(TagFeature.is_noise == 1)}
            cnt = fn.COUNT(TrackArtist.track_uri.distinct())
            n_artists = fn.COUNT(ArtistGenre.artist_id.distinct())
            rows = (Genre.select(Genre.name, cnt.alias('cnt'))
                    .join(ArtistGenre, on=(Genre.id == ArtistGenre.genre_id))
                    .join(TrackArtist, on=(TrackArtist.artist_id == ArtistGenre.artist_id))
                    .group_by(Genre.id)
                    .having((cnt >= min_tracks) & (n_artists >= min_artists))
                    .order_by(cnt.desc())
                    .limit(limit + len(noise))
                    .namedtuples())
            return [{'name': r.name, 'count': r.cnt} for r in rows if r.name not in noise][:limit]
        except Exception as e:
            print(f"get_top_tags error: {e}")
            return []

    _TAG_IDF_TTL = 3600
    _tag_idf_memo = (0.0, {})
    def get_tag_idf(self, min_artists=3):
        """{tag: idf} — how much sharing a tag says, log(artists / artists carrying it).

        Leaves out what get_top_tags leaves out, for the same reasons: the noise
        tags, and tags fewer than `min_artists` artists carry (at one or two they
        are mostly an artist's own name or a private label, and would make two
        tracks of the same artist look like a strong tag match). Memoised an hour:
        it is one grouped scan of artistgenre, and asked on every recommendation."""
        import time as _time
        at, memo = ArtistsMixin._tag_idf_memo
        if memo and _time.time() - at < self._TAG_IDF_TTL:
            return memo
        try:
            noise = set(_GENRE_NOISE) | {t.tag for t in TagFeature.select(TagFeature.tag)
                                         .where(TagFeature.is_noise == 1)}
            rows = list(db.execute_sql(
                "SELECT g.name, COUNT(DISTINCT ag.artist_id) FROM genre g "
                "JOIN artistgenre ag ON ag.genre_id = g.id GROUP BY g.id, g.name"))
            n = db.execute_sql("SELECT COUNT(DISTINCT artist_id) FROM artistgenre").fetchone()[0] or 0
            idf = {name: math.log(n / df) for name, df in rows
                   if df >= min_artists and name not in noise and not _is_noise_genre(name) and n > df}
        except Exception as e:
            print(f"get_tag_idf error: {e}")
            return memo
        ArtistsMixin._tag_idf_memo = (_time.time(), idf)
        return idf

    def get_tags_for_tracks(self, uris):
        """{uri: set of tag names} through every artist of each track, in one query.
        (TrackGenre is empty — a tag reaches a track through its artist; see
        search_by_genre.) A uri with no tagged artist is simply absent."""
        uris = [u for u in dict.fromkeys(uris or []) if u]
        out = {}
        if not uris:
            return out
        try:
            for i in range(0, len(uris), 500):
                chunk = uris[i:i + 500]
                marks = ','.join(['%s'] * len(chunk))
                for uri, name in db.execute_sql(
                        "SELECT ta.track_uri, g.name FROM trackartist ta "
                        "JOIN artistgenre ag ON ag.artist_id = ta.artist_id "
                        "JOIN genre g ON g.id = ag.genre_id "
                        f"WHERE ta.track_uri IN ({marks})", chunk):
                    out.setdefault(uri, set()).add(name)
        except Exception as e:
            print(f"get_tags_for_tracks error: {e}")
        return out

    def get_tag_track_uris(self, name, cap=2000):
        """Every Spotify track carrying this tag, directly or through its artist —
        the candidate pool a `tag:` box line is drawn from.

        Capped by a RANDOM sample, not by rank: 'jazz' holds ~11k tracks here, and
        the selection pool is one IN(...) query over whatever this returns. Taking
        the most-played would fix which 2000 a tag can ever reach; sampling lets
        _expand_pick weigh popularity itself, per discover level, over a different
        slice each fill."""
        key = _normalize_genre(name or '')
        if not key:
            return []
        try:
            gids = [g.id for g in Genre.select(Genre.id).where(Genre.name == key)]
            if not gids:
                return []
            uris = {r.track_uri for r in
                    TrackGenre.select(TrackGenre.track_uri).where(TrackGenre.genre_id.in_(gids))}
            aids = ArtistGenre.select(ArtistGenre.artist_id).where(ArtistGenre.genre_id.in_(gids))
            uris.update(r.track_uri for r in
                        TrackArtist.select(TrackArtist.track_uri).where(TrackArtist.artist_id.in_(aids)))
            uris = [u for u in uris if u.startswith('spotify:track:')]
            return random.sample(uris, cap) if len(uris) > cap else uris
        except Exception as e:
            print(f"get_tag_track_uris({name}) error: {e}")
            return []

    def get_artist_ids_without_genres(self, max_count=500):
        """Return artist IDs that have a name in the Artist table but no genre entry yet.

        Only returns artists with a stored name so warmup_artist_genres can search
        by name. Artists from TrackArtist/AlbumArtist without an Artist row are
        ignored — they'd need a separate fetch step to get their name first.
        Randomizes and caps at max_count to stay within a single warmup run.
        """
        already = {ag.artist_id for ag in ArtistGenre.select(ArtistGenre.artist_id)}
        named_ids = {
            a.id
            for a in Artist.select(Artist.id, Artist.name).where(Artist.name.is_null(False))
            if a.id and a.name
        }
        without = list(named_ids - already)
        if max_count and len(without) > max_count:
            random.shuffle(without)
            without = without[:max_count]
        return without

    def get_artist_track_names(self, artist_ids, per_artist=3):
        """{artist_id: [titles]}: a few songs of each, the most played first."""
        out = {}
        rows = (Track.select(TrackArtist.artist_id, Track.name)
                .join(TrackArtist, on=(Track.uri == TrackArtist.track_uri))
                .where(TrackArtist.artist_id.in_(list(artist_ids)), TrackArtist.position == 0,
                       Track.name.is_null(False))
                .order_by(Track.read_count_end.desc()).tuples())
        for artist_id, name in rows:
            titles = out.setdefault(artist_id, [])
            if name and name not in titles and len(titles) < per_artist:
                titles.append(name)
        return out

    # ─── TagFeature — data-driven tag scoring ─────────────────────────────────

    def get_all_tag_features(self, filter_type=None):
        """Return all TagFeature rows as list of dicts.
        filter_type: None=all, 'noise'=is_noise=1, 'mood'=has mood, 'feature'=has energy+valence
        """
        try:
            q = TagFeature.select()
            if filter_type == 'noise':
                q = q.where(TagFeature.is_noise == 1)
            elif filter_type == 'mood':
                q = q.where(TagFeature.mood.is_null(False))
            elif filter_type == 'feature':
                q = q.where(TagFeature.energy.is_null(False))
            return [{'tag': t.tag, 'energy': t.energy, 'valence': t.valence,
                     'mood': t.mood, 'is_noise': t.is_noise} for t in q.order_by(TagFeature.tag)]
        except Exception as e:
            print(f"get_all_tag_features error: {e}")
            return []

    def upsert_tag_feature(self, tag, energy=None, valence=None, mood=None, is_noise=0):
        """Insert or replace a TagFeature entry. Tag is normalized before save."""
        n = _normalize_genre(tag)
        if not n:
            return False
        try:
            TagFeature.insert({'tag': n, 'energy': energy, 'valence': valence,
                               'mood': mood, 'is_noise': is_noise}
                              ).on_conflict_replace().execute()
            return True
        except Exception as e:
            print(f"upsert_tag_feature error: {e}")
            return False

    def delete_tag_feature(self, tag):
        n = _normalize_genre(tag)
        try:
            TagFeature.delete().where(TagFeature.tag == n).execute()
            return True
        except Exception as e:
            print(f"delete_tag_feature error: {e}")
            return False

    def get_unknown_tags(self, limit=100):
        """Return tag names that appear in TrackGenre/AlbumGenre/ArtistGenre
        but have no entry in TagFeature — candidates for manual classification."""
        try:
            known = {t.tag for t in TagFeature.select(TagFeature.tag)}
            rows = db.execute_sql("""
                SELECT DISTINCT g.name FROM genre g
                WHERE EXISTS (
                    SELECT 1 FROM trackgenre tg WHERE tg.genre_id = g.id
                    UNION ALL
                    SELECT 1 FROM albumgenre ag WHERE ag.genre_id = g.id
                    UNION ALL
                    SELECT 1 FROM artistgenre agi WHERE agi.genre_id = g.id
                )
                ORDER BY g.name
                LIMIT %s
            """, (limit * 3,))
            unknown = [r[0] for r in rows if r[0] not in known]
            return unknown[:limit]
        except Exception as e:
            print(f"get_unknown_tags error: {e}")
            return []

    def is_artist_followed_local(self, artist_id):
        """True if the artist row is marked followed (local mirror)."""
        try:
            a = Artist.get_or_none(Artist.id == artist_id)
            return bool(a and a.followed)
        except Exception:
            return False

    def reconcile_followed_artists(self, seen_ids):
        """Clear `followed` on every artist Spotify no longer lists. Same contract
        and same danger as reconcile_saved_albums above."""
        seen = {i for i in (seen_ids or []) if i}
        if not seen:
            return []
        gone = [a.id for a in Artist.select(Artist.id)
                .where((Artist.followed == 1) & Artist.id.not_in(list(seen)))]
        if gone:
            Artist.update(followed=0, followed_at=None).where(Artist.id.in_(gone)).execute()
        return gone

    def get_followed_artists(self, limit=200, offset=0):
        """Followed artists as picker rows (uri/name/image), paged like above."""
        rows = list(Artist.select().where(Artist.followed == 1)
                    .order_by(Artist.name, Artist.id).limit(limit + 1).offset(offset))
        more = len(rows) > limit
        return ([{'uri': a.uri or f'spotify:artist:{a.id}',
                  'name': a.name or a.id,
                  'sub': '',
                  'image': a.image_url or ''} for a in rows[:limit]], more)

    def get_artist_track_uris(self, artist_id):
        """Return cached track URIs linked to artist_id via TrackArtist (cache-only)."""
        if not artist_id:
            return None
        try:
            rows = list(TrackArtist.select(TrackArtist.track_uri)
                        .where(TrackArtist.artist_id == artist_id))
            if rows:
                return [r.track_uri for r in rows]
        except Exception as e:
            print(f"get_artist_track_uris error: {e}")
        return None

    def get_artist_detail(self, artist_id):
        """DB-cached artist detail (metadata + genres + known tracks + albums). None if empty."""
        if not artist_id:
            return None
        a = Artist.get_or_none(Artist.id == artist_id)
        track_uris = [r.track_uri for r in TrackArtist.select(TrackArtist.track_uri)
                      .where(TrackArtist.artist_id == artist_id)]
        tracks = []
        if track_uris:
            rows = list(Track.select().where(Track.uri.in_(track_uris[:300])))
            rows.sort(key=lambda t: ((t.popularity or 0), (t.read_count_end or 0)), reverse=True)
            tracks = rows[:50]
        album_ids = [r.album_id for r in AlbumArtist.select(AlbumArtist.album_id)
                     .where(AlbumArtist.artist_id == artist_id)]
        albums = []
        if album_ids:
            for al in Album.select().where(Album.id.in_(album_ids)):
                albums.append({'uri': al.uri or f'spotify:album:{al.id}', 'name': al.name})
        genres = self.get_artist_genres(artist_id) or []
        if a is None and not tracks and not albums:
            return None
        return {
            'source':     'db',
            'name':       a.name if a else None,
            'image':      a.image_url if a else None,
            'popularity': a.popularity if a else None,
            'followers':  a.followers if a else None,
            'genres':     genres,
            'tracks':     [self._track_dict(t) for t in tracks],
            'albums':     albums,
        }

    def get_cached_artist_id(self, track_uri):
        """Return a random artist_id for track_uri from TrackArtist table, or None."""
        try:
            rows = list(TrackArtist.select().where(TrackArtist.track_uri == track_uri))
            if rows:
                return random.choice(rows).artist_id
        except Exception:
            pass
        return None
