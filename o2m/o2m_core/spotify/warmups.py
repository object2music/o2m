"""The background passes that keep the cache whole: library, genres, moods."""

import datetime
import time

import spotipy

from o2m_core.opentags import Unavailable, wikidata_genres


class WarmupsMixin:

    # ─── Cache health ──────────────────────────────────────────────────────────

    # TTL (days) between warmup runs per entity type
    _WARMUP_TTL = {'liked': 7, 'artists': 7, 'albums': 7, 'playlist_tracks': 3, 'genres': 14, 'moods': 30, 'mood_retry': 1, 'spotify_features': 7, 'names': 7}
    def fetch_spotify_totals(self):
        """Fetch Spotify totals (liked, artists, albums, playlists) and store in CacheMeta.
        Called once at startup; safe to call again to refresh.
        Skips silently if rate-limited or DB unavailable."""
        if not self._db or self._is_rate_limited():
            return
        pairs = [
            ('total_liked',     lambda: self.sp.current_user_saved_tracks(limit=1)['total']),
            ('total_artists',   lambda: self.sp.current_user_followed_artists(limit=1)['artists']['total']),
            ('total_albums',    lambda: self.sp.current_user_saved_albums(limit=1)['total']),
            ('total_playlists', lambda: self.sp.current_user_playlists(limit=1)['total']),
        ]
        for key, fetch in pairs:
            if self._is_rate_limited():
                break
            try:
                value = fetch()
                self._db.set_cache_meta(key, value)
                print(f"fetch_spotify_totals: {key}={value}")
            except spotipy.SpotifyException as e:
                if e.http_status == 429:
                    self._on_rate_limit(e)
                break
            except Exception as e:
                print(f"fetch_spotify_totals {key} error: {e}")

    def should_warmup(self, entity_type, discover_level=5):
        """Return True if a warmup run is needed for *entity_type*.

        Triggers when EITHER:
          - TTL since last warmup is exceeded, OR
          - fill rate is below the discover_level-adjusted threshold.

        discover_level influence: higher DL → stricter threshold (needs more novelty).
          dl=0  → 30 %   dl=5 → 55 %   dl=10 → 80 %
        """
        if not self._db:
            return False
        import datetime as dt
        # TTL check
        _, last_at = self._db.get_cache_meta(f'warmup_{entity_type}_at')
        ttl = self._WARMUP_TTL.get(entity_type, 7)
        if last_at:
            days_since = (dt.datetime.utcnow() - last_at).days if isinstance(last_at, dt.datetime) else ttl + 1
            if days_since < ttl:
                # TTL still fresh — only trigger if fill rate is below DL threshold
                threshold = 0.30 + 0.05 * discover_level
                return not self._db.is_cache_rich(entity_type, threshold)
        # TTL expired → always warmup
        return True

    def warmup_liked_tracks(self):
        """Page through all liked tracks and cache them (liked=1)."""
        if self._is_rate_limited():
            return
        print("warmup: syncing liked tracks…")
        # Replay first: what was liked here during a quota outage then IS in the
        # set this sweep reads. Whatever is still pending is protected below.
        self.flush_pending_writes()
        pending = self.pending_writes('track')
        count = 0
        liked_uris = set()
        complete = False
        try:
            response = self.sp.current_user_saved_tracks(limit=50)
            while response and response.get('items'):
                for item in response['items']:
                    if self._is_rate_limited():
                        return   # partial → no reconciliation (avoid false un-likes)
                    track = item.get('track')
                    if track and track.get('uri'):
                        self._cache_track(track)
                        # Unliked here while Spotify was refusing: not re-liked by
                        # the mirror before the unsave has been replayed.
                        if pending.get(track['uri']) is False:
                            continue
                        liked_uris.add(track['uri'])
                        if self._db:
                            self._db.mark_track_liked(track['uri'], item.get('added_at'))
                        count += 1
                if response.get('next'):
                    response = self.sp.next(response)
                else:
                    break
            complete = True   # reached only if we paged everything without early return
        except spotipy.SpotifyException as e:
            if e.http_status == 429:
                self._on_rate_limit(e)
            return
        except Exception as e:
            print(f"warmup_liked_tracks error: {e}")
            return
        print(f"warmup: {count} liked tracks synced")
        # Reconcile un-likes done directly on Spotify: clear liked=1 rows absent
        # from the freshly-synced set. Only after a COMPLETE fetch, and never from
        # an empty set (guarded in reconcile_liked) so a glitch can't wipe all likes.
        if complete and self._db:
            # A like still waiting for Spotify is not "absent from Spotify".
            liked_uris |= {u for u, v in pending.items() if v}
            cleared = self._db.reconcile_liked(liked_uris)
            if cleared:
                print(f"warmup: cleared {cleared} stale like(s) un-liked on Spotify")
        if self._db:
            self._db.set_cache_meta('warmup_liked_at', count)

    def warmup_saved_albums(self):
        """Page through all saved albums, cache metadata + tracks via AlbumTrack."""
        if self._is_rate_limited():
            return
        print("warmup: syncing saved albums…")
        self.flush_pending_writes()
        pending = self.pending_ids('album')
        count = 0
        # What the sweep SAW, and what Spotify says there is to see. Both are
        # needed to unsave anything at the end: see the reconcile block below.
        seen, total = set(), None
        try:
            response = self.sp.current_user_saved_albums(limit=50)
            if response:
                total = response.get('total')
            while response and response.get('items'):
                for item in response['items']:
                    if self._is_rate_limited():
                        return
                    album = item.get('album')
                    if not album:
                        continue
                    self._cache_album(album)
                    seen.add(album['id'])
                    # Unsaved here while Spotify was refusing: not re-saved by the
                    # mirror before the unsave has been replayed.
                    if self._db and pending.get(album['id']) is not False:
                        self._db.mark_album_saved(album['id'])
                    # cache tracks if not already fully fresh
                    if self._db and not self._db.is_album_track_cache_fresh(album['id']):
                        tracks_page = album.get('tracks', {})
                        pos = 0
                        while tracks_page:
                            for track in (tracks_page.get('items') or []):
                                if track and track.get('uri'):
                                    track.setdefault('album', album)
                                    self._cache_track(track)
                                    self._db.save_album_track(album['id'], track['uri'], pos)
                                    pos += 1
                            next_url = tracks_page.get('next')
                            if next_url and not self._is_rate_limited():
                                tracks_page = self.sp.next(tracks_page)
                            else:
                                break
                    count += 1
                if response.get('next'):
                    response = self.sp.next(response)
                else:
                    break
        except spotipy.SpotifyException as e:
            if e.http_status == 429:
                self._on_rate_limit(e)
            return
        except Exception as e:
            print(f"warmup_saved_albums error: {e}")
            return
        print(f"warmup: {count} saved albums synced")
        self._reconcile_library('albums', seen, total)
        if self._db:
            self._db.set_cache_meta('warmup_albums_at', count)

    def _reconcile_library(self, kind, seen, total):
        """Unsave / unfollow what Spotify no longer lists — and only then.

        The mirror used to run one way: both sweeps MARKED everything they saw and
        never cleared anything, so unsaving an album on your phone left it saved
        here for ever. It kept being offered as a tile, and — because
        `newrecent:library` and the `albums_artists` bucket are scoped on
        `saved`/`followed` — it kept being SELECTED, which is the part that is not
        cosmetic.

        Turning that around is the one thing in the cache that removes something
        nobody asked to remove, so it happens only on a sweep that is provably
        whole: Spotify's own `total` from the first page has to match what the
        paging actually collected. A rate limit or a network error mid-paging
        leaves fewer, and fewer must never be read as "the rest was deleted".
        Playlists are deliberately NOT done this way — absence from
        `current_user_playlists` proves nothing there, so `_playlist_is_gone` asks
        for each one by name instead."""
        if not self._db or not seen:
            return
        if total is None or len(seen) != total:
            print(f"warmup: not reconciling {kind} — saw {len(seen)} of {total}, "
                  f"an incomplete sweep is not a shrunken library")
            return
        # Saved or followed here while Spotify was refusing: not "gone from Spotify".
        seen = set(seen) | {i for i, on in self.pending_ids(
            'album' if kind == 'albums' else 'artist').items() if on}
        fn = (self._db.reconcile_saved_albums if kind == 'albums'
              else self._db.reconcile_followed_artists)
        try:
            gone = fn(seen)
        except Exception as e:
            print(f"warmup: reconcile {kind} failed: {e}")
            return
        if gone:
            print(f"warmup: {len(gone)} {kind} no longer in the Spotify library "
                  f"— cleared: {', '.join(gone[:10])}{' …' if len(gone) > 10 else ''}")

    def _resolve_artist_spotify_id(self, artist_name, allow_api=True):
        """Resolve an artist name to a Spotify ID. DB-first, then sp.search() if allow_api."""
        if not artist_name:
            return None
        if self._db:
            from o2m_core.o2mmodels import Artist
            try:
                return Artist.get(Artist.name == artist_name).id
            except Exception:
                pass
        if not allow_api or self._is_rate_limited():
            return None
        try:
            results = self.sp.search(q=f'artist:"{artist_name}"', type='artist', limit=1)
            items = (results.get('artists') or {}).get('items') or []
            if items:
                a = items[0]
                if a.get('name', '').lower() == artist_name.lower():
                    self._cache_artist(a)
                    return a['id']
        except Exception:
            pass
        return None

    def warmup_names(self, batch_size=50, pause=1.0, force=False):
        """Ask Mopidy the title, artists and album of the tracks that lack them, then the
        name of the artists that have none. Its application, not ours: our quota is not
        spent. Those Spotify no longer has stay as they are, asked again a week later."""
        if not self._db or not self._mopidy:
            return 0
        _, at = self._db.get_cache_meta('warmup_names_at')
        if at and not force and (datetime.datetime.utcnow() - at).days < self._WARMUP_TTL['names']:
            return 0
        done = 0
        for what, read in (('tracks', self._db.get_unnamed_tracks),
                           ('artists', self._db.get_tracks_of_unnamed_artists)):
            uris, found = read(), 0
            for i in range(0, len(uris), batch_size):
                answer = self._mopidy.library.lookup(uris=uris[i:i + batch_size]) or {}
                for uri, tracks in answer.items():
                    if tracks and getattr(tracks[0], 'name', None):
                        self._db.save_track_metadata(self._from_mopidy(tracks[0], uri))
                        found += 1
                time.sleep(pause)
            print(f"warmup_names: {what}: {found} of {len(uris)} answered")
            done += found
            if uris and not found and len(uris) > batch_size:
                print("warmup_names: Mopidy has no Spotify, asked again next time")
                return done
        self._db.set_cache_meta('warmup_names_at', 1)
        return done

    _WIKIDATA_ARTISTS = 2000   # per run: 20 requests
    _TAGGED_ARTISTS = 60       # per run, one by one, for those Wikidata does not know

    def warmup_artist_genres(self, limit=_WIKIDATA_ARTISTS):
        """Genres for the artists that have none: Wikidata for up to `limit` of them, a
        hundred at a time, then ListenBrainz for the most played of the others; or
        Last.fm alone, with a key it accepts. Run by warmup_cache, /api/warmup_genres and
        /api/diag/genres. Returns a dict of results for diagnostic use."""
        if not self._db:
            return {'error': 'no db'}
        from o2m_core.o2mmodels import ArtistGenre, Artist
        existing_before = ArtistGenre.select().count()
        artist_ids = self._db.get_artist_ids_without_genres(max_count=limit)
        lastfm = self._lastfm_accepts()
        print(f"warmup_artist_genres: {existing_before} genre entries, {len(artist_ids)} artists "
              f"to ask {'Last.fm' if lastfm else 'open data'}")
        names = {a.id: a.name for a in Artist.select(Artist.id, Artist.name).where(Artist.id.in_(artist_ids))}
        checked = []

        def keep(artist_id, genres):
            checked.append({'id': artist_id, 'name': names.get(artist_id), 'genres_raw': genres})
            if genres:
                self._db.save_artist_genres(artist_id, genres)

        known, silent = set(), 0
        if not lastfm:
            for i in range(0, len(artist_ids), 100):
                try:
                    found, silent = wikidata_genres(artist_ids[i:i + 100]), 0
                except Unavailable as e:   # one slow answer is common: the next hundred is asked
                    print(f"warmup_artist_genres: {e}")
                    found, silent = {}, silent + 1
                    if silent == 3:
                        break
                for artist_id, genres in found.items():
                    genres = [g for g in genres if not self._is_noise_tag(g)]
                    if genres:
                        keep(artist_id, genres)
                        known.add(artist_id)
                time.sleep(1)
            print(f"warmup_artist_genres: Wikidata knows {len(known)}")
        # One by one, through their songs: `titles` has the most played artist first.
        titles = self._db.get_artist_track_names([i for i in artist_ids if i not in known])
        asked = list(titles.items())[:self._TAGGED_ARTISTS]
        try:
            self._prime_tags([(names[i], t) for i, songs in asked for t in songs])
            for artist_id, songs in asked:
                keep(artist_id, self._artist_top_tags(names[artist_id], songs))
                if lastfm:
                    time.sleep(0.3)
        except Unavailable as e:
            print(f"warmup_artist_genres: stopping, {e}")

        count = sum(1 for c in checked if c['genres_raw'])
        existing_after = ArtistGenre.select().count()
        print(f"warmup_artist_genres: done — {count} artists with genres, {len(checked) - count} without")
        if not self._db.get_artist_ids_without_genres(max_count=1):
            self._db.set_cache_meta('warmup_genres_at', existing_after or 1)
        return {
            'genre_entries_before': existing_before,
            'genre_entries_after': existing_after,
            'artists_checked': checked,
            'count_with_genres': count,
            'count_without': len(checked) - count,
        }

    def warmup_spotify_features(self, batch_size=100, max_batches=20):
        """Fetch energy+valence from Spotify audio_features for all spotify:track: URIs.

        Covers both NULL tracks and '_' sentinel tracks. 100 tracks per API call,
        no sleep needed. Last.fm pipeline remains as fallback for local/non-Spotify tracks.
        Returns (assigned, remaining) counts.
        """
        if not self.sp:
            print("warmup_spotify_features: skipped (no Spotify connection)")
            return 0, 0
        if not self._db:
            print("warmup_spotify_features: skipped (no DB)")
            return 0, 0
        # Check if endpoint was previously found to be unavailable (403)
        disabled, _ = self._db.get_cache_meta('spotify_features_disabled')
        if disabled:
            print("warmup_spotify_features: skipped (audio_features endpoint unavailable for this app)")
            return 0, 0

        total_assigned = 0
        for batch_num in range(max_batches):
            if self._is_rate_limited():
                print("warmup_spotify_features: rate-limited, stopping")
                break

            uris = self._db.get_spotify_tracks_without_features(limit=batch_size)
            if not uris:
                self._db.set_cache_meta('warmup_spotify_features_at', 1)
                print("warmup_spotify_features: all Spotify tracks have features, TTL set")
                break

            print(f"warmup_spotify_features: batch {batch_num+1}/{max_batches} — {len(uris)} tracks")
            try:
                features_list = self.sp.audio_features(uris)
            except spotipy.SpotifyException as e:
                if e.http_status == 403:
                    # Endpoint deprecated/unavailable for this Spotify app — disable permanently
                    self._db.set_cache_meta('spotify_features_disabled', 1)
                    print("warmup_spotify_features: audio_features endpoint returned 403 — disabled (Spotify API deprecation)")
                elif e.http_status == 429:
                    self._on_rate_limit(e)
                else:
                    print(f"warmup_spotify_features: Spotify error: {e}")
                break
            except Exception as e:
                print(f"warmup_spotify_features: error: {e}")
                break

            batch_assigned = 0
            for uri, features in zip(uris, features_list or []):
                if not features:
                    self._db.update_track_features(uri, mood='_')
                    continue
                energy = features.get('energy')
                valence = features.get('valence')
                if energy is None:
                    self._db.update_track_features(uri, mood='_')
                    continue
                v = valence if valence is not None else 0.5
                if energy > 0.5 and v > 0.5:
                    mood = 'happy'
                elif energy > 0.5:
                    mood = 'energetic'
                elif v > 0.5:
                    mood = 'calm'
                else:
                    mood = 'dark'
                self._db.update_track_features(uri, mood=mood, energy=energy, valence=valence)
                batch_assigned += 1

            total_assigned += batch_assigned
            print(f"warmup_spotify_features: batch done — {batch_assigned}/{len(uris)} assigned")

        remaining = self._db.count_spotify_tracks_without_features()
        print(f"warmup_spotify_features: session total {total_assigned} assigned, {remaining} remaining")
        return total_assigned, remaining

    def warmup_sound(self, limit=1000):
        """Measure tracks on their sound, those without a mood first (40 per request).
        Returns (known, moods given, remaining)."""
        if not self._db:
            return 0, 0, 0
        uris = self._db.get_tracks_without_sound(limit)
        known, given = self.learn_sound(uris)
        remaining = self._db.count_tracks_without_sound()
        print(f"warmup_sound: {known} known of {len(uris)}, {given} moods given, {remaining} remaining")
        return known, given, remaining

    def _mood_batch(self, tracks, mark):
        """Look for the mood of [(uri, title, artist, album, album_id)]; `mark` files
        those nothing is known of as '_', and leaves out those a source failed on.
        Returns how many got one."""
        done, down = 0, None
        try:
            self._prime_tags([(artist, title) for _uri, title, artist, _album, _id in tracks])
        except Unavailable as e:   # what the database holds of the artist may do
            down = e
        for uri, title, artist, album, album_id in tracks:
            try:
                mood, energy, valence = self._get_track_mood(
                    artist, title, album, track_uri=uri, album_id=album_id)
                if mood or energy is not None:
                    self._db.update_track_features(uri, mood=mood, energy=energy, valence=valence)
                    done += 1
                    print(f"  {artist} – {title} → mood={mood} e={energy} v={valence}")
                elif mark:
                    self._db.update_track_features(uri, mood='_')
                if self._lastfm_usable():
                    time.sleep(0.25)
            except Unavailable as e:
                down = e
            except Exception as e:
                print(f"mood of {title}: {e}")
        if down:
            print(f"moods: {down}")
        return done

    def _mood_batches(self, name, read, batch_size, max_batches, mark=False):
        """Up to max_batches of what `read(limit=)` gives. Returns (found, whether there
        was nothing to read). Read once: those a failing source leaves out would come
        first again and hide the others."""
        tracks = read(limit=batch_size * max_batches)
        total = 0
        for i in range(0, len(tracks), batch_size):
            batch = tracks[i:i + batch_size]
            print(f"{name}: {len(batch)} tracks")
            found = self._mood_batch(batch, mark)
            total += found
            print(f"{name}: batch done — {found}/{len(batch)} found")
        return total, not tracks

    def warmup_track_moods(self, batch_size=50, max_batches=1):
        """Fetch a mood for tracks that don't have one yet, the most played first.
        Returns (assigned, remaining) counts. Smart TTL activates only when all tracks
        are covered."""
        if not self._db:
            return 0, 0
        total, complete = self._mood_batches(
            'warmup_track_moods', self._db.get_tracks_without_mood, batch_size, max_batches, mark=True)
        if complete:
            self._db.set_cache_meta('warmup_moods_at', 1)
            print("warmup_track_moods: all tracks have features, TTL set (30 days)")
            return total, 0
        remaining = self._db.count_tracks_without_mood()
        print(f"warmup_track_moods: session total {total} assigned, {remaining} remaining")
        return total, remaining

    def warmup_retry_sentinels(self, batch_size=50, max_batches=2):
        """Try tracks marked '_' (nothing known) again: a few at random at each start,
        since tags are added every day and a source changes. In a fixed order the
        same hundred were asked for ever."""
        if not self._db:
            return 0
        total, _ = self._mood_batches(
            'warmup_retry_sentinels', self._db.get_sentinel_tracks, batch_size, max_batches)
        print(f"warmup_retry_sentinels: done — {total} total resolved")
        return total

    def fetch_isrcs(self, uris, max_calls=100, pause=1.0):
        """Store each track's ISRC (external_ids.isrc) on its row, one call per
        track: the batch endpoint (GET /tracks?ids=) answers 403 to this app
        (Development Mode, measured 2026-10-11) while GET /tracks/{id} works.
        Paced, and stops at the first 429. Returns {uri: isrc} for what it read
        ('' when Spotify has none or the track is gone)."""
        got = {}
        if self.sp is None or not self._db:
            return got
        for uri in list(uris)[:max_calls]:
            if self._is_rate_limited():
                print("fetch_isrcs: rate-limited, stopping")
                break
            tid = uri.rsplit(':', 1)[-1]
            try:
                t = self.sp.track(tid) or {}
                code = ((t.get('external_ids') or {}).get('isrc') or '').strip().upper()
            except spotipy.SpotifyException as e:
                if e.http_status == 429:
                    self._on_rate_limit(e)
                    break
                if e.http_status in (400, 404):
                    code = ''
                else:
                    print(f"fetch_isrcs: {uri}: {e}")
                    break
            except Exception as e:
                print(f"fetch_isrcs: {uri}: {e}")
                break
            self._db.set_isrc(uri, code)
            got[uri] = code
            time.sleep(pause)
        return got

    # The passes that never ask Spotify.
    _WITHOUT_SPOTIFY = ('names', 'genres', 'sound', 'moods', 'mood_retry')

    def warmup_cache(self, discover_level=5):
        """Orchestrate all warmup passes based on should_warmup() decision.
        Designed to run in a background thread at startup.

        With no Spotify (not signed in, rate limited) its passes are left out and the
        others run; one that fails does not stop the next."""
        print(f"warmup_cache: starting (dl={discover_level})")
        if self.sp is not None:
            self.fetch_spotify_totals()
        for entity_type, method in [
            ('liked',           self.warmup_liked_tracks),
            ('albums',          self.warmup_saved_albums),
            ('artists',         self.sync_followed_artists),      # already pages + caches
            ('playlist_tracks', self.cache_all_playlists),
            ('names',             self.warmup_names),               # before the tags: they start from a name
            ('genres',            self.warmup_artist_genres),
            ('spotify_features',  lambda: self.warmup_spotify_features(batch_size=100, max_batches=5)),  # up to 500/startup via Spotify
            ('sound',             self.warmup_sound),               # 1,000/startup, before the tags
            ('moods',             lambda: self.warmup_track_moods(batch_size=50, max_batches=5)),  # up to 250/startup, from tags
            ('mood_retry',        lambda: self.warmup_retry_sentinels(batch_size=50, max_batches=4)),  # '_' again, at random
        ]:
            if entity_type not in self._WITHOUT_SPOTIFY and (self.sp is None or self._is_rate_limited()):
                print(f"warmup_cache: no Spotify, leaving out {entity_type}")
                continue
            if not self.should_warmup(entity_type, discover_level):
                print(f"warmup_cache: {entity_type} cache is rich enough, skipping")
                continue
            print(f"warmup_cache: running warmup for {entity_type}")
            try:
                method()
            except Exception as e:
                print(f"warmup_cache: {entity_type} failed: {type(e).__name__}: {e}")
                continue
            # Save warmup timestamp for entities whose methods don't do it themselves
            if entity_type == 'artists' and self._db:
                self._db.set_cache_meta('warmup_artists_at', 1)
        print("warmup_cache: done")
