"""What to play after a track, from similar artists and tags."""

import random
import threading
import time

import spotipy

from o2m_core.opentags import Unavailable


class RecommendMixin:

    def get_recommendations(
        self, seed_genres=None, seed_artists=None, seed_tracks=None, limit=10, discover_level=5
    ):
        """Replacement for Spotify's removed /recommendations endpoint.

        Primary path: similar artists, from Last.fm or ListenBrainz (`_similar_artists`).
          - Seed artists resolved from tracks/artists/genres.
          - Similar artists mixed: followed (low DL) vs external (high DL).
          - External artists resolved DB-first, sp.search() fallback up to budget.

        Fallback (similar list empty):
          - Genre overlap scoring on local cache.
          - External discovery via Last.fm tag.getTopArtists, with a key it accepts.
        """
        try:
            seed_artist_ids = set()
            use_cache_only = bool(self._db and self._db.is_cache_rich('artists'))

            # ── 1. Resolve seed tracks → artist IDs ────────────────────────
            if seed_tracks:
                from o2m_core.o2mmodels import TrackArtist
                track_ids = seed_tracks if isinstance(seed_tracks, list) else [seed_tracks]
                track_ids = [self.normalize_spotify_id(t) for t in track_ids if t][:3]
                for track_id in track_ids:
                    if self._is_rate_limited():
                        break
                    uri = f"spotify:track:{track_id}"
                    try:
                        rows = list(TrackArtist.select(TrackArtist.artist_id)
                                    .where(TrackArtist.track_uri == uri))
                        if rows:
                            seed_artist_ids.update(r.artist_id for r in rows)
                            continue
                    except Exception:
                        pass
                    if use_cache_only:
                        continue
                    try:
                        t0 = time.time()
                        info = self.sp.track(track_id)
                        print(f"[TIMING] get_recommendations: sp.track() took {time.time()-t0:.2f}s for {track_id}")
                        seed_artist_ids.update(a['id'] for a in info.get('artists', []))
                    except spotipy.SpotifyException as e:
                        if e.http_status == 429:
                            self._on_rate_limit(e)
                        break
                    except Exception:
                        break

            if seed_artists:
                ids = seed_artists if isinstance(seed_artists, list) else [seed_artists]
                seed_artist_ids.update(self.normalize_spotify_id(i) for i in ids if i)

            # ── 2. Seed artist names ─────────────────────
            seed_artist_names = []   # [(id, name)]
            if self._db:
                for artist_id in list(seed_artist_ids)[:3]:
                    cached = self._db.get_artist(artist_id)
                    if cached and cached.name:
                        seed_artist_names.append((artist_id, cached.name))

            followed = self.get_all_followed_artists()
            followed_set = set(followed)

            # ── 3. PRIMARY: similar artists ───────────────────────
            artist_pool = []
            if seed_artist_names:
                # Collect and merge similar artists from up to 2 seed artists
                merged = {}  # name → max score
                for artist_id, name in seed_artist_names[:2]:
                    for similar_name, score in self._similar_artists(name, artist_id):
                        if similar_name not in merged or score > merged[similar_name]:
                            merged[similar_name] = score

                similar_sorted = sorted(merged.items(), key=lambda x: -x[1])

                if similar_sorted:
                    # Budget for sp.search() API calls to resolve unknown artists
                    api_budget = max(0, discover_level // 2)  # 0..5 calls
                    resolved_followed = []   # (artist_id, score)
                    resolved_external = []   # (artist_id, score)

                    for sim_name, score in similar_sorted[:30]:
                        # DB-first resolution
                        artist_id = self._resolve_artist_spotify_id(sim_name, allow_api=False)
                        # API fallback if budget allows
                        if not artist_id and api_budget > 0:
                            artist_id = self._resolve_artist_spotify_id(sim_name, allow_api=True)
                            if artist_id:
                                api_budget -= 1
                        if not artist_id or artist_id in seed_artist_ids:
                            continue
                        if artist_id in followed_set:
                            resolved_followed.append((artist_id, score))
                        else:
                            resolved_external.append((artist_id, score))

                    # Mix: prioritise followed at low DL, external at high DL
                    n_followed = max(2, 8 - discover_level)
                    n_external = min(discover_level, len(resolved_external))
                    pool = (
                        [aid for aid, _ in resolved_followed[:n_followed]]
                        + [aid for aid, _ in resolved_external[:n_external]]
                    )
                    random.shuffle(pool)
                    artist_pool = pool
                    print(f"get_recommendations: similar artists → {len(resolved_followed)} followed, "
                          f"{len(resolved_external)} external; pool={len(artist_pool)}")

            # ── 4. FALLBACK: genre overlap on local cache ───────────────────
            if not artist_pool:
                target_genres = set(seed_genres or [])

                # Infer genres from seed artists (DB-first)
                for artist_id in list(seed_artist_ids)[:50]:
                    if self._is_rate_limited():
                        break
                    cached = self._db.get_artist(artist_id) if self._db else None
                    if cached:
                        target_genres.update(self._db.get_artist_genres(artist_id))
                        continue
                    if use_cache_only:
                        continue
                    try:
                        a = self.sp.artist(artist_id)
                        if a:
                            target_genres.update(a.get('genres', []))
                            self._cache_artist(a)
                    except spotipy.SpotifyException as e:
                        if e.http_status == 429:
                            self._on_rate_limit(e)
                            break
                    except Exception:
                        pass

                candidates = [i for i in followed if i not in seed_artist_ids]
                random.shuffle(candidates)

                # External artists: Last.fm tag.getTopArtists (DB-only resolution)
                n_external = discover_level * 10
                if n_external > 0 and target_genres and not self._is_rate_limited():
                    external_ids = []
                    if self._lastfm_usable():
                        for genre in list(target_genres)[:3]:
                            if len(external_ids) >= n_external:
                                break
                            for name in self._lastfm_get_tag_artists(genre, limit=20):
                                aid = self._resolve_artist_spotify_id(name, allow_api=False)
                                if aid and aid not in followed_set and aid not in seed_artist_ids:
                                    external_ids.append(aid)
                    else:
                        # Spotify's `genre:` search filter is restricted — it returns 400
                        # "Invalid limit" even at offset=0 — so this last-resort call is dead
                        # (contributes nothing, spams the logs). Disabled: artist resolution
                        # relies on the DB-first / followed-artist paths above; genre→artist
                        # discovery should go through the Last.fm path when needed.
                        pass
                    random.shuffle(external_ids)
                    candidates.extend(external_ids[:n_external])
                    random.shuffle(candidates)

                # Score by genre overlap
                scored = []
                for artist_id in candidates[:10]:
                    if self._is_rate_limited():
                        break
                    cached = self._db.get_artist(artist_id) if self._db else None
                    if cached:
                        genres = set(self._db.get_artist_genres(artist_id))
                        overlap = len(genres & target_genres)
                        if overlap > 0:
                            scored.append((overlap, artist_id))
                        continue
                    if use_cache_only:
                        continue
                    try:
                        a = self.sp.artist(artist_id)
                        if a:
                            overlap = len(set(a.get('genres', [])) & target_genres)
                            if overlap > 0:
                                scored.append((overlap, artist_id))
                            self._cache_artist(a)
                    except spotipy.SpotifyException as e:
                        if e.http_status == 429:
                            self._on_rate_limit(e)
                            break
                    except Exception:
                        pass

                scored.sort(reverse=True)
                artist_pool = [aid for _, aid in scored[:8]] or candidates[:5]
                print(f"get_recommendations: genre fallback → genres={target_genres}, pool={len(artist_pool)}")

            if not artist_pool:
                return []

            # ── 5. Collect tracks from artist pool ──────────────────────────
            per_artist = max(2, (limit * 2) // min(len(artist_pool), 5))
            result = []
            for artist_id in artist_pool[:5]:
                tracks = self.get_artist_all_tracks(artist_id, limit=per_artist)
                result.extend(tracks)

            random.shuffle(result)
            return result[:limit]

        except Exception as e:
            print(f"Recommendation fallback error: {e}")
            return []

    # How long a recommendation waits for ListenBrainz (two requests, 1 to 4 s each).
    _SIMILAR_WAIT = 6

    def _similar_artists(self, name, artist_id, limit=40):
        """[(name, 0..1)], the nearest first; [] when nobody could say."""
        try:
            if self._lastfm_usable():
                data = self._lastfm_call('artist.getSimilar', artist=name, autocorrect=1, limit=limit)
                if data is not None:
                    rows = (data.get('similarartists') or {}).get('artist') or []
                    rows = [rows] if isinstance(rows, dict) else rows
                    return [(a['name'], float(a.get('match', 0))) for a in rows if a.get('name')]
        except Unavailable as e:
            print(f"similar artists of {name}: {e}")
            return []
        # ListenBrainz has slow minutes and this may be what the music waits for: past
        # the delay the answer goes to memory, for the next track of that artist.
        found = []

        def ask():
            try:
                found.extend(self._open.similar(name, titles))
            except Exception as e:
                print(f"similar artists of {name}: {e}")
        titles = self._db.get_artist_track_names([artist_id]).get(artist_id, []) if self._db else []
        worker = threading.Thread(target=ask, daemon=True)
        worker.start()
        worker.join(self._SIMILAR_WAIT)
        return found[:limit]

    def _lastfm_get_tag_artists(self, tag, limit=20):
        """[artist_name, ...] from Last.fm tag.getTopArtists."""
        try:
            data = self._lastfm_call('tag.getTopArtists', tag=tag, limit=limit) or {}
        except Unavailable as e:
            print(f"artists tagged {tag}: {e}")
            return []
        rows = (data.get('topartists') or {}).get('artist') or []
        rows = [rows] if isinstance(rows, dict) else rows
        return [a['name'] for a in rows if a.get('name')]
