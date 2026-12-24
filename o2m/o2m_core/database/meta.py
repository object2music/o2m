"""Small facts kept between runs, and how full the cache is."""

import datetime

from o2m_core.o2mmodels import Album, Artist, ArtistGenre, CacheMeta, PlaylistTrack, Track


class MetaMixin:

    # ─── CacheMeta ─────────────────────────────────────────────────────────────

    # Static fallback thresholds when no Spotify total reference is available
    _CACHE_STATIC_MIN = {
        'liked':           20,
        'artists':         10,
        'albums':           5,
        'playlist_tracks': 50,
    }
    def get_cache_meta(self, key):
        """Return (value_int, updated_at) for *key*, or (None, None) if absent."""
        try:
            row = CacheMeta.get_by_id(key)
            return row.value_int, row.updated_at
        except CacheMeta.DoesNotExist:
            return None, None
        except (ValueError, OverflowError):
            # Corrupt updated_at (e.g. MySQL DATETIME int stored in a BIGINT/TimestampField).
            # Reset the row so warmup re-runs cleanly.
            self.set_cache_meta(key, 0)
            return 0, None

    def get_cache_meta_prefixed(self, prefix):
        """{key-without-prefix: bool(value_int)} for every CacheMeta key under *prefix*."""
        try:
            return {r.key[len(prefix):]: bool(r.value_int)
                    for r in CacheMeta.select().where(CacheMeta.key.startswith(prefix))}
        except Exception as e:
            self.log.error(f"get_cache_meta_prefixed({prefix}): {e}")
            return {}

    def delete_cache_meta(self, key):
        CacheMeta.delete().where(CacheMeta.key == key).execute()

    def set_cache_meta(self, key, value_int):
        """Upsert a CacheMeta entry with current timestamp."""
        CacheMeta.insert({
            'key':        key,
            'value_int':  value_int,
            'updated_at': datetime.datetime.utcnow(),
        }).on_conflict_replace().execute()

    def count_cached(self, entity_type):
        """Count locally cached entries for *entity_type*."""
        try:
            if entity_type == 'liked':
                return Track.select().where(Track.liked == 1).count()
            if entity_type == 'artists':
                return Artist.select().where(Artist.followed == 1).count()
            if entity_type == 'albums':
                return Album.select().where(Album.saved == 1).count()
            if entity_type == 'playlist_tracks':
                return PlaylistTrack.select().count()
            if entity_type == 'genres':
                return ArtistGenre.select(ArtistGenre.artist_id).distinct().count()
        except Exception:
            pass
        return 0

    def is_cache_rich(self, entity_type, fill_rate=0.5):
        """True if cached count >= fill_rate * Spotify total (or static min fallback)."""
        count = self.count_cached(entity_type)
        total_ref, _ = self.get_cache_meta(f'total_{entity_type}')
        if total_ref and total_ref > 0:
            return count >= total_ref * fill_rate
        # Static fallback
        return count >= self._CACHE_STATIC_MIN.get(entity_type, 10)
