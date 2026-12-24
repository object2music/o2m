"""Playlists: reading them, through Mopidy when the Web API refuses, and caching them."""

import random

import spotipy


class PlaylistsMixin:

    @staticmethod
    def _spotify_id(uri):
        """'spotify:album:1C2h…' → '1C2h…' (None for anything else)."""
        if uri and isinstance(uri, str) and uri.startswith('spotify:'):
            return uri.rsplit(':', 1)[-1] or None
        return None

    def _playlist_items_via_mopidy(self, playlist_id, with_name=False):
        """Read a playlist's content through Mopidy, shaped like Web API entries so the
        regular caching path consumes them unchanged. Returns [] when unavailable.

        Mopidy exposes no `added_at`, so it comes back None — save_playlist_track keeps
        whatever it already had rather than inventing a date."""
        if not self._mopidy:
            return ([], None) if with_name else []
        try:
            playlist = self._mopidy.playlists.lookup(uri=f"spotify:playlist:{playlist_id}")
        except Exception as e:
            print(f"mopidy playlist lookup failed for {playlist_id}: {e}")
            return ([], None) if with_name else []

        items = []
        for track in (getattr(playlist, 'tracks', None) or []):
            uri = getattr(track, 'uri', None)
            if not uri:
                continue
            album = getattr(track, 'album', None)
            album_id = self._spotify_id(getattr(album, 'uri', None))
            data = {
                'uri':          uri,
                'name':         getattr(track, 'name', None),
                'duration_ms':  getattr(track, 'length', None),
                'track_number': getattr(track, 'track_no', None),
                'artists': [
                    {'id': self._spotify_id(getattr(a, 'uri', None)), 'name': getattr(a, 'name', None)}
                    for a in (getattr(track, 'artists', None) or []) if getattr(a, 'name', None)
                ],
            }
            if album_id:
                data['album'] = {'id': album_id, 'uri': album.uri, 'name': getattr(album, 'name', None)}
            items.append({'track': data, 'added_at': None})
        if with_name:
            return items, getattr(playlist, 'name', None)
        return items

    # ── cache write helpers ───────────────────────────────────────────────────

    def cache_playlist_by_id(self, playlist_id):
        """Refresh a playlist's cached content when it is due, from wherever it
        can be read. Returns the cached uris (possibly unchanged, possibly []).

        Due = DatabaseHandler.playlist_needs_refresh: daily for a playlist Spotify
        generates (Discover Weekly, the mixes) or one whose last fetch found
        nothing, weekly otherwise.

        Web API first — it carries `added_at` and the metadata. Mopidy when the API
        refuses: our application gets 403 on other people's playlists and 404 on
        Spotify's own, while Mopidy, going through its own application, reads them
        all. A Spotify-generated playlist goes to Mopidy directly, since the API
        is certain to 404. This fallback is what the box path lacked: a playlist
        the API refused stayed uncached, and a box line naming it handed its raw
        uri to the fill — which, drawn inside the AUTO mix, queued the whole
        playlist as if it were one track.

        Read from the Web API or for a generated playlist, the content REPLACES
        the cached one, so a regenerated playlist does not accumulate its past
        weeks; read from Mopidy for a playlist o2m may write to, it is only added
        (Mopidy's view lags behind o2m's own writes). A fetch that
        found nothing never empties the cache; it only dates the attempt, so the
        next one waits a day instead of happening on every fill."""
        if not self._db or not playlist_id:
            return []
        if not self._db.playlist_needs_refresh(playlist_id):
            return self._db.get_playlist_track_uris(playlist_id)
        uris, added, pl_data, name = [], {}, None, None
        if not self._db.is_dynamic_playlist(playlist_id) and not self._is_rate_limited():
            try:
                pl_data = self.sp.playlist(playlist_id)
                page = (pl_data.get('tracks') or pl_data.get('items')) if pl_data else None
                while page:
                    for item in (page.get('items') or []):
                        track = (item.get('track') or item.get('item')) if item else None
                        if track and track.get('uri'):
                            self._cache_track(track)
                            uris.append(track['uri'])
                            added[track['uri']] = item.get('added_at')
                    page = self.sp.next(page) if page.get('next') else None
            except spotipy.SpotifyException as e:
                if e.http_status == 429:
                    self._on_rate_limit(e)
                # A partial read would drop the tail of the playlist on replace.
                uris, added = [], {}
            except Exception as e:
                print(f"cache_playlist_by_id({playlist_id}): Web API read failed: {e}")
                uris, added = [], {}
        # Whether the content came from the API. Not the same as having pl_data: a
        # 403 on the content often arrives as a zero-entry page, not an exception.
        from_api = bool(uris)
        if not uris:
            items, name = self._playlist_items_via_mopidy(playlist_id, with_name=True)
            for item in items:
                self._cache_track(item['track'])
                uris.append(item['track']['uri'])
            if uris:
                print(f"playlist {name or playlist_id}: {len(uris)} tracks via mopidy")
        if uris:
            # Prune only against a current source: the Web API, or Mopidy for a
            # generated playlist o2m never writes to (see replace_playlist_tracks).
            prune = from_api or self._db.is_dynamic_playlist(playlist_id)
            self._db.replace_playlist_tracks(playlist_id, uris, added, prune=prune)
        if pl_data:
            self._db.save_playlist(pl_data)
        else:
            self._db.touch_playlist(playlist_id, name=name)
        return uris or self._db.get_playlist_track_uris(playlist_id)

    def _fetch_and_cache_playlist_tracks(self, playlist):
        """Fetch and cache tracks for a playlist.
        Tries playlist_items first; on 403 falls back to sp.playlist() which
        embeds the first 100 tracks without requiring elevated quota; then, still
        empty-handed, to Mopidy (see _playlist_items_via_mopidy).
        Returns list of track URIs (may be empty if truly inaccessible)."""
        playlist_id = playlist['id']

        def _save_items(items):
            tracks = []
            for position, item in enumerate(items or []):
                track = (item.get('track') or item.get('item')) if item else None
                if track and track.get('uri'):
                    tracks.append(track['uri'])
                    if self._db:
                        self._cache_track(track)
                        self._db.save_playlist_track(
                            playlist_id, track['uri'],
                            position=position, added_at=item.get('added_at'))
            return tracks

        # Primary: playlist_items (full pagination)
        try:
            response = self.sp.playlist_items(playlist_id, additional_types=('track',))
            items = response.get('items') or []
            tracks = _save_items(items)
            if tracks or not items:
                return tracks  # resolved, or genuinely empty — no need to look further
        except spotipy.SpotifyException as e:
            if e.http_status == 429:
                self._on_rate_limit(e)
                return []
            if e.http_status not in (403, 404):
                raise

        # Fallback on 403/404: sp.playlist() embeds the first 100 tracks in metadata
        # (the 2026 API nests them under 'items' instead of 'tracks').
        try:
            pl_data = self.sp.playlist(playlist_id)
            page = (pl_data.get('tracks') or pl_data.get('items') or {}) if pl_data else {}
            tracks = _save_items(page.get('items') or [])
            if tracks or page.get('total') == 0:
                return tracks  # resolved, or genuinely empty
        except spotipy.SpotifyException as e:
            if e.http_status == 429:
                self._on_rate_limit(e)
                return []
            if e.http_status not in (403, 404):
                print(f"sp.playlist() failed for '{playlist['name']}': {e}")
        except Exception as e:
            print(f"sp.playlist() fallback error for '{playlist['name']}': {e}")

        # Last resort: Mopidy, whose application still reads playlists ours is refused on.
        items = self._playlist_items_via_mopidy(playlist_id)
        if items:
            print(f"playlist '{playlist['name']}' unavailable via Web API — served by mopidy")
        return _save_items(items)

    def _playlist_is_gone(self, playlist_id):
        """True only when Spotify positively says the playlist no longer exists.

        Absence from `current_user_playlists` proves nothing: a playlist you own but
        removed from your library keeps existing and simply stops being listed. So we
        ask for it directly, and treat anything other than a definitive 404/400 —
        a 403, a rate limit, a network hiccup — as 'unknown', which keeps the cache."""
        try:
            self.sp.playlist(playlist_id)
            return False
        except spotipy.SpotifyException as e:
            if e.http_status == 429:
                self._on_rate_limit(e)
                return False
            return e.http_status in (400, 404)
        except Exception as e:
            print(f"_playlist_is_gone({playlist_id}) inconclusive: {e}")
            return False

    
    # Original get_playlists_tracks function (archived)
    # def get_playlists_tracks_original(self,limit=1,discover_level=5):
    #     #Get last tracks from each playlist
    #     #To be upgraded : remove trash playlist, enlarge the window
    #     t_list=[]
    #     lib_link=[]
    #     total=0
    #     try: 
    #         playlists = self.sp.current_user_playlists()
    #     except Exception as val_e: 
    #         print(f"Erreur playlist : {val_e}")

    #     #Remove unwanted playlists
    #     print(f"Lenght playlists {len(playlists)}")
    #     if len(playlists)>0:
    #         playlists = playlists['items']
    #         for pl in range(len(playlists)):
    #             #TODO : Remove also option_type='Hidden' 
    #             if playlists[pl]['name']=='Trash':
    #                 playlists.remove(playlists[pl])
    #                 break
            
    #         if len(playlists) < limit: limit = len(playlists)

    #         if len(playlists)>0:
    #             for i in range(limit):
    #                 playlist = random.choice(playlists)
                    
    #                 tracks = self.sp.playlist_tracks(playlist['id'])['items']
    #                 #We take some of the latests tracks added in the playlist
    #                 #size = int(len(playlist)*discover_level/10)
    #                 #if size < len(tracks): tracks = tracks[-size:]
    #                 #print(f"Tracks {len(tracks)} - Size {size}")

    #                 if len(tracks)>0:
    #                     track = random.choice(tracks)
    #                     t_list.append(track['track']['uri'])
    #                     lib_link.append("spotify:playlist:"+playlist['id'])
    #                     #for j in range(unit):
    #                         #track = tracks['items'][-unit:]
    #                         #track = random.choice(tracks['items'])
    #                         #track = tracks[0:1]
    #                         #t_list.append(track['uri'])
    #     return (t_list,lib_link)

    def _cached_playlists_tracks(self, limit, why):
        """The same draw from the playlists in the database, for whenever Spotify
        cannot be asked: one random track from each of *limit* playlists."""
        if not self._db:
            return ([], [])
        hidden = self._db.get_hidden_playlist_ids()
        cached_ids = [i for i in self._db.get_all_cached_playlist_ids(in_library_only=True)
                      if i not in hidden]
        if cached_ids:
            print(f"get_playlists_tracks: {why}, using {len(cached_ids)} cached playlists")
            t_list, lib_link = [], []
            selected = random.sample(cached_ids, min(limit, len(cached_ids)))
            for pid in selected:
                uris = self._db.get_playlist_track_uris(pid)
                if uris:
                    t_list.append(random.choice(uris))
                    lib_link.append(f"spotify:playlist:{pid}")
            if t_list:
                return (t_list, lib_link)
        print(f"get_playlists_tracks: {why}, playlist cache empty — falling back to play history")
        fallback = self._db.get_random_played_track_uris(limit)
        if fallback:
            return (fallback, ['o2m:history'] * len(fallback))
        return ([], [])

    def get_playlists_tracks(self,limit=1,discover_level=5):
        if self._is_rate_limited():
            return self._cached_playlists_tracks(limit, 'rate-limited')
        if self.sp is None:
            return self._cached_playlists_tracks(limit, 'no Spotify client')
        #Get random tracks from a selection of user's playlists
        t_list=[]
        lib_link=[]

        try:
            playlists_response = self.sp.current_user_playlists()
        except Exception as val_e:
            if getattr(val_e, 'http_status', None) == 429:
                self._on_rate_limit(val_e)
            print(f"Playlist listing error: {val_e}")
            return self._cached_playlists_tracks(limit, 'Spotify did not answer')

        # An empty listing is an answer (an account with no playlist), not a failure.
        if not playlists_response or not playlists_response['items']:
            return ([], [])

        playlists = playlists_response['items']
        
        # Filter out unwanted playlists (e.g., 'Trash')
        # ... and the ones a hidden/trash box names: that box is the statement
        # that its content stays out of the general mix.
        hidden = self._db.get_hidden_playlist_ids() if self._db else set()
        playlists = [pl for pl in playlists
                     if pl and pl['name'] != 'Trash' and pl['id'] not in hidden]

        if not playlists:
            return ([], [])

        # Select 'limit' unique playlists randomly
        selected_playlists = random.sample(playlists, min(limit, len(playlists)))
        
        for playlist in selected_playlists:
            try:
                # The same refresh a box line gets (cache_playlist_by_id): daily
                # for a generated playlist, weekly otherwise, Mopidy when the Web
                # API refuses, content replaced rather than appended.
                if self._db:
                    tracks = self.cache_playlist_by_id(playlist['id'])
                    self._db.save_playlist(playlist)   # the listing's metadata
                else:
                    tracks = self._fetch_and_cache_playlist_tracks(playlist)

                if tracks:
                    t_list.append(random.choice(tracks))
                    lib_link.append("spotify:playlist:" + playlist['id'])
            except spotipy.SpotifyException as e:
                if e.http_status == 429:
                    self._on_rate_limit(e)
                    break
                print(f"Erreur lors de la récupération des pistes de la playlist {playlist['name']}: {e}")
                continue
            except Exception as val_e:
                print(f"Erreur lors de la récupération des pistes de la playlist {playlist['name']}: {val_e}")
                continue
        
        return (t_list,lib_link)

    def cache_all_playlists(self):
        """Bulk cache : fetch ALL user playlists and ALL their tracks.
        Skips silently if rate-limited.  Returns total tracks cached."""
        if self._is_rate_limited():
            print("cache_all_playlists: rate-limited, skipping")
            return 0
        cached = 0
        try:
            response = self.sp.current_user_playlists(limit=50)
        except spotipy.SpotifyException as e:
            if e.http_status == 429:
                self._on_rate_limit(e)
            return 0
        except Exception as e:
            print(f"cache_all_playlists error: {e}")
            return 0

        seen_ids = set()          # every playlist the account still holds
        listing_complete = True   # False if the listing itself was truncated

        while response and response.get('items'):
            for playlist in response['items']:
                if not playlist:
                    continue
                # Recorded before the Trash skip: skipped ≠ gone.
                seen_ids.add(playlist['id'])
                if playlist.get('name') == 'Trash':
                    continue
                if self._is_rate_limited():
                    return cached
                if self._db:
                    self._db.save_playlist(playlist)
                print(f"cache_all_playlists: processing '{playlist.get('name')}' ({playlist.get('id')})")
                try:
                    pl_data = self.sp.playlist(playlist['id'])
                    if not pl_data:
                        continue
                    items_response = pl_data.get('tracks') or pl_data.get('items')
                except spotipy.SpotifyException as e:
                    if e.http_status == 429:
                        self._on_rate_limit(e)
                        return cached
                    print(f"cache_all_playlists sp.playlist() SpotifyException http_status={e.http_status} for '{playlist.get('name')}': {e}")
                    continue
                except Exception as e:
                    print(f"cache_all_playlists sp.playlist() {type(e).__name__} for '{playlist.get('name')}': {e!r}")
                    continue

                before = cached
                position = 0
                current_uris = set()
                pl_complete = True
                while items_response:
                    for item in (items_response.get('items') or []):
                        if self._is_rate_limited():
                            return cached
                        track = (item.get('track') or item.get('item')) if item else None
                        if track and track.get('uri'):
                            self._cache_track(track)
                            current_uris.add(track['uri'])
                            if self._db:
                                added_at = item.get('added_at')
                                self._db.save_playlist_track(
                                    playlist['id'], track['uri'],
                                    position=position, added_at=added_at)
                            cached += 1
                            position += 1
                    try:
                        if items_response.get('next'):
                            items_response = self.sp.next(items_response)
                        else:
                            break
                    except spotipy.SpotifyException as e:
                        if e.http_status == 429:
                            self._on_rate_limit(e)
                            return cached
                        pl_complete = False
                        break
                    except Exception:
                        pl_complete = False
                        break
                # Nothing resolved: either the playlist really is empty, or the Web API
                # refused it silently (a 403 comes back as a zero-entry page, not an
                # exception). Ask mopidy, whose application still reads those.
                source = 'spotipy'
                if not current_uris:
                    items = self._playlist_items_via_mopidy(playlist['id'])
                    if items:
                        source = 'mopidy'
                        for position, item in enumerate(items):
                            track = item['track']
                            self._cache_track(track)
                            current_uris.add(track['uri'])
                            if self._db:
                                self._db.save_playlist_track(
                                    playlist['id'], track['uri'],
                                    position=position, added_at=None)
                            cached += 1

                # Reconcile removals done directly on Spotify: drop links no longer
                # in the playlist. Only on a COMPLETE fetch (a partial page must not
                # delete the tracks it simply didn't reach) — and never on an empty
                # result for a playlist we do hold tracks for: no data ≠ emptied.
                # Mopidy is excluded on purpose: its playlist view refreshes on its own
                # schedule, so a track we added moments ago may not be in it yet, and
                # reconciling against it would drop that link.
                if pl_complete and self._db and source == 'spotipy':
                    known = self._db.get_playlist_track_uris(playlist['id']) if not current_uris else None
                    if known:
                        print(f"cache_all_playlists: '{playlist.get('name')}' → no track readable "
                              f"({len(known)} cached) — skipping reconcile")
                    else:
                        removed = self._db.reconcile_playlist_tracks(playlist['id'], current_uris)
                        if removed:
                            print(f"cache_all_playlists: '{playlist.get('name')}' → removed {removed} stale link(s)")
                print(f"cache_all_playlists: '{playlist.get('name')}' → {cached - before} tracks cached ({source})")

            if response.get('next'):
                try:
                    response = self.sp.next(response)
                except Exception:
                    listing_complete = False
                    break
            else:
                break

        # Playlists that really disappeared would keep their cached tracks forever, and
        # selection would still draw from them. Two conditions before dropping anything:
        # a COMPLETE listing (a truncated one would look like mass deletion), and a
        # per-playlist confirmation — being absent from the listing is NOT proof of
        # deletion, an owned playlist removed from the library still exists.
        if listing_complete and seen_ids and self._db:
            # First, record what left the library. Spotify keeps a removed playlist
            # alive for ~90 days, so this is the signal that actually matters day to
            # day: stop drawing from it, without erasing anything.
            left = self._db.set_playlists_in_library(seen_ids)
            if left:
                print(f"cache_all_playlists: {left} playlist(s) left the library "
                      f"— kept in cache, no longer used for selection")
            for playlist_id in set(self._db.get_all_cached_playlist_ids()) - seen_ids:
                if not self._playlist_is_gone(playlist_id):
                    print(f"cache_all_playlists: playlist {playlist_id} no longer listed "
                          f"but still exists — keeping its cache")
                    continue
                links = self._db.drop_playlist(playlist_id)
                print(f"cache_all_playlists: playlist {playlist_id} gone from Spotify "
                      f"— dropped it and its {links} link(s)")

        print(f"cache_all_playlists: {cached} tracks cached")
        if self._db:
            self._db.set_cache_meta('warmup_playlist_tracks_at', cached)
        return cached
