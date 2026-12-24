"""Tracks, albums and artists: names, search, contents."""

import random
import re
import threading
import time

import spotipy


class CatalogueMixin:

    def cache_track_from_mopidy(self, mopidy_track):
        """Populate track cache from a Mopidy track object — zero API calls.

        Mopidy already carries name, length, track_no and the album URI from
        which we derive the Spotify album ID.  Called on every playback event
        so metadata is captured even without a full Spotify sync.
        Only writes if the track has no cached metadata yet.
        """
        if not self._db or not mopidy_track:
            return
        uri = getattr(mopidy_track, 'uri', None)
        if not uri or not uri.startswith('spotify:track:'):
            return
        # Skip if already cached (fresh)
        if self._db.get_track(uri):
            return

        # Extract album_id from Mopidy album URI (spotify:album:ID)
        album_id = None
        album_name = None
        artist_name = None
        mopidy_album = getattr(mopidy_track, 'album', None)
        if mopidy_album:
            album_uri = getattr(mopidy_album, 'uri', '') or ''
            parts = album_uri.split(':')
            if len(parts) >= 3 and parts[1] == 'album':
                album_id = parts[2]
            album_name = getattr(mopidy_album, 'name', None)

        mopidy_artists = getattr(mopidy_track, 'artists', None) or []
        if mopidy_artists:
            artist_name = getattr(next(iter(mopidy_artists)), 'name', None)

        # Build a minimal track dict compatible with save_track_metadata()
        track_dict = {
            'uri':          uri,
            'name':         getattr(mopidy_track, 'name', None),
            'duration_ms':  getattr(mopidy_track, 'length', None),
            'track_number': getattr(mopidy_track, 'track_no', None),
            'preview_url':  None,
            'album':        {'id': album_id, 'name': album_name,
                             'artists': [{'id': None, 'name': artist_name}]
                             } if album_id else {},
            'artists':      [],  # Spotify artist IDs not available from Mopidy
        }
        self._db.save_track_metadata(track_dict)

        # Cache album with artist_name if not already present
        if album_id and not self._db.get_album(album_id):
            self._db.save_album({
                'id':          album_id,
                'uri':         getattr(mopidy_album, 'uri', None),
                'name':        album_name,
                'artists':     [{'id': None, 'name': artist_name}] if artist_name else [],
            })

    def _cache_artist(self, artist_data):
        if self._db and artist_data and artist_data.get('id'):
            self._db.save_artist(artist_data)

    def _cache_album(self, album_data):
        if self._db and album_data and album_data.get('id'):
            self._db.save_album(album_data)

    def search_music(self, query, limit=8):
        """Live Spotify search across track/artist/album — the "live" counterpart
        to the local-cache keyword search (content-search feature). Complements,
        never blocks on, the DB-first results."""
        if not query or self.sp is None or self._is_rate_limited():
            return {'tracks': [], 'artists': [], 'albums': [], 'playlists': []}
        try:
            r = self.sp.search(q=query, type='track,artist,album,playlist', limit=limit)
        except Exception as e:
            try: self._on_rate_limit(e)
            except Exception: pass
            print(f"search_music({query!r}) error: {e}")
            return {'tracks': [], 'artists': [], 'albums': [], 'playlists': []}
        # Artists as objects, not names: the UI links each one to itself (see
        # DatabaseHandler._track_artists — the DB half answers in the same shape).
        tracks = [{'uri': t['uri'], 'name': t['name'], 'length': t.get('duration_ms'),
                   'artists': [{'uri': a.get('uri'), 'name': a.get('name')}
                               for a in (t.get('artists') or []) if a.get('name')]}
                  for t in ((r.get('tracks') or {}).get('items') or [])]
        artists = [{'uri': a['uri'], 'name': a['name'],
                    'image': ((a.get('images') or [{}])[0].get('url'))}
                   for a in ((r.get('artists') or {}).get('items') or [])]
        albums = [{'uri': al['uri'], 'name': al['name'],
                   'artist': ', '.join(a['name'] for a in al.get('artists') or []),
                   'image': ((al.get('images') or [{}])[0].get('url'))}
                  for al in ((r.get('albums') or {}).get('items') or [])]
        # Playlist items may be null in the answer (removed or unavailable ones).
        playlists = [{'uri': pl['uri'], 'name': pl.get('name') or pl['uri'],
                      'artist': ((pl.get('owner') or {}).get('display_name') or ''),
                      'image': ((pl.get('images') or [{}])[0] or {}).get('url')}
                     for pl in ((r.get('playlists') or {}).get('items') or [])
                     if pl and pl.get('uri')]
        return {'tracks': tracks, 'artists': artists, 'albums': albums,
                'playlists': playlists}

    def backfill_album(self, album_id):
        """Fetch a full album from Spotify and persist it (album row + all tracks +
        artist/album links) into the O2M DB, so the detail page serves it fully from
        cache next time. Lazy — called only when the DB copy is incomplete. Returns
        True on success."""
        if not album_id or self.sp is None or self._is_rate_limited():
            return False
        try:
            album = self.sp.album(album_id)
        except Exception as e:
            try: self._on_rate_limit(e)
            except Exception: pass
            print(f"backfill_album({album_id}) error: {e}")
            return False
        if not album or not album.get('id'):
            return False
        try:
            self._db.save_album(album)
            album_min = {k: v for k, v in album.items() if k != 'tracks'}
            page = album.get('tracks') or {}
            items = list(page.get('items') or [])
            while page.get('next'):
                try:
                    page = self.sp.next(page)
                except Exception:
                    break
                items += page.get('items') or []
            for it in items:
                if not it or not it.get('uri'):
                    continue
                it = dict(it)
                it['album'] = album_min  # simplified album tracks lack the album field
                try:
                    self._db.save_track_metadata(it)
                except Exception:
                    pass
            return True
        except Exception as e:
            print(f"backfill_album({album_id}) persist error: {e}")
            return False

    def _cache_track(self, track_data):
        if self._db and track_data and track_data.get('uri'):
            self._db.save_track_metadata(track_data)
            # Note: artist genres are NOT fetched here — sp.artist() in a loop would
            # hammer the API. Genres are populated by get_all_followed_artists() and
            # get_recommendations() which run infrequently as bulk operations.

    def parse_tracks(self, tracks_json):
        uris = []

        if "tracks" in tracks_json:
            for track in tracks_json["tracks"]:
                uris.append(track["uri"])
        elif "items" in tracks_json:
            for item in tracks_json["items"]:
                uris.append(item["uri"])
        return uris

    def normalize_spotify_id(self, value):
        """Extract a clean Spotify base62 ID (usually 22 chars) from a noisy string."""
        try:
            if value is None:
                return None
            s = str(value)
            # strip common control artifacts seen in logs / m3u parsing
            s = s.replace("\r", "").replace("\n", "").replace("\t", "").strip()
            s = s.replace("#015", "").strip()
            # remove fragments like ...#something
            if "#" in s:
                s = s.split("#", 1)[0]
            # find first base62-ish token, prefer 22-char IDs
            m22 = re.search(r"[A-Za-z0-9]{22}", s)
            if m22:
                return m22.group(0)
            m = re.search(r"[A-Za-z0-9]{10,}", s)
            return m.group(0) if m else s
        except Exception:
            return value

    def normalize_spotify_uri(self, uri):
        """Normalize spotify:* URIs by stripping control chars and normalizing the resource id."""
        try:
            if not uri:
                return uri
            s = str(uri)
            s = s.replace("\r", "").replace("\n", "").replace("\t", "").strip()
            s = s.replace("#015", "").strip()
            if not s.startswith("spotify:"):
                return s
            parts = s.split(":")
            if len(parts) < 3:
                return s
            resource_type = parts[1]
            resource_id = self.normalize_spotify_id(parts[2])
            return f"spotify:{resource_type}:{resource_id}"
        except Exception:
            return uri

    
    def get_resource_name(self, uri):
        """Get human-readable name from Spotify URI (playlist, album, artist).
        DB cache is always checked first — API only called when cache misses and not rate-limited."""
        try:
            if not uri or uri == '':
                return ''

            # o2m: URIs are internal constants — no API call ever needed
            if str(uri).startswith('o2m:'):
                return str(uri).replace('o2m:', '').replace('_', ' ').title()

            uri = self.normalize_spotify_uri(uri)

            if uri.startswith('spotify:'):
                parts = uri.split(':')
                if len(parts) >= 3:
                    resource_type = parts[1]
                    resource_id = self.normalize_spotify_id(parts[2])

                    # Non-ID values (e.g. display names stored as 'playlist:Calm') — return as-is
                    if not re.fullmatch(r"[A-Za-z0-9]{22}", str(resource_id or "")):
                        return uri

                    # ── DB cache-first (works even when rate-limited) ──────────
                    if self._db:
                        if resource_type == 'playlist':
                            try:
                                from o2m_core.o2mmodels import Playlist
                                p = Playlist.get_by_id(resource_id)
                                if p and p.name:
                                    return p.name
                            except Exception:
                                pass
                        elif resource_type == 'album':
                            cached = self._db.get_album(resource_id)
                            if cached and cached.name:
                                return cached.name.strip() or uri
                        elif resource_type == 'artist':
                            cached = self._db.get_artist(resource_id)
                            if cached and cached.name:
                                return cached.name or uri

                    # ── API fallback (skipped when rate-limited) ──────────────
                    if self._is_rate_limited():
                        return uri

                    try:
                        if resource_type == 'playlist':
                            playlist = self.sp.playlist(resource_id, fields='name')
                            name = playlist.get('name', uri)
                            return name if name else uri
                        elif resource_type == 'album':
                            album = self.sp.album(resource_id)
                            self._cache_album(album)
                            album_name = album.get('name', '')
                            artist_name = album.get('artists', [{}])[0].get('name', '')
                            return f"{album_name} - {artist_name}".strip(' -') if album_name else uri
                        elif resource_type == 'artist':
                            artist = self.sp.artist(resource_id)
                            self._cache_artist(artist)
                            name = artist.get('name', uri)
                            return name if name else uri
                    except Exception as api_e:
                        print(f"Spotify API error for {resource_type} {resource_id}: {api_e}")
                        return uri

            return uri
        except Exception as e:
            print(f"Error getting resource name for {uri}: {e}")
            return uri

################### ALBUMS  #############################

    # An album "in the cache" is often only the tracks o2m happened to meet: on
    # 2026-11-03, 152 of the 253 albums of the last 300 tracks played were partial,
    # and for a third of those tracks no OTHER track of their album was known — so
    # the end-of-track recommendation's same-album source was empty. A cache hit
    # was trusted as the whole album and the rest was never asked for.
    _ALBUM_SUSPECT_MAX = 3   # with no total_tracks known, this few is suspect
    def _album_is_partial(self, album_id, n_cached):
        try:
            from o2m_core.o2mmodels import Album
            a = Album.get_or_none(Album.id == album_id)
            total = getattr(a, 'total_tracks', None) if a else None
        except Exception:
            return False
        if total:
            return n_cached < total
        return n_cached <= self._ALBUM_SUSPECT_MAX

    def _complete_album_later(self, album_id, n_cached):
        """Fetch the whole album through MOPIDY, in the background, when the cache
        holds only part of it. Mopidy rather than the Web API: its application is
        not ours, so the Development-Mode quota is not spent. In the background
        because a lookup took 9 s on a lossy line, and this sits on the path of a
        recommendation. Tried once per album per process, success or not."""
        if not self._mopidy or not self._db:
            return
        tried = self.__dict__.setdefault('_album_completion_tried', set())
        if album_id in tried or not self._album_is_partial(album_id, n_cached):
            return
        tried.add(album_id)

        def run():
            uri = f"spotify:album:{album_id}"
            try:
                res = self._mopidy.library.lookup(uris=[uri]) or {}
                tracks = list(res.get(uri) or [])
            except Exception as e:
                print(f"album completion {album_id}: {e}")
                return
            tracks = [t for t in tracks if (getattr(t, 'uri', '') or '').startswith('spotify:track:')]
            if not tracks:
                return
            tracks.sort(key=lambda t: ((getattr(t, 'disc_no', None) or 1), (getattr(t, 'track_no', None) or 0)))
            for pos, t in enumerate(tracks):
                self._db.save_album_track(album_id, t.uri, pos)
            try:
                from o2m_core.o2mmodels import Album
                Album.update(total_tracks=len(tracks)).where(
                    (Album.id == album_id) & (Album.total_tracks.is_null())).execute()
            except Exception:
                pass
            print(f"album completion {album_id}: {n_cached} -> {len(tracks)} tracks")

        threading.Thread(target=run, daemon=True, name=f"album-{album_id[:8]}").start()

    def get_album_all_tracks(self, album_uri, limit=10):
        if not album_uri:
            return []
        # Cache-first: extract album_id from URI and check AlbumTrack table
        album_id = None
        parts = str(album_uri).split(':')
        if len(parts) >= 3 and parts[1] == 'album':
            album_id = parts[2]
        if album_id and self._db:
            cached = self._db.get_album_tracks(album_id)
            if cached:
                print(f"[TIMING] get_album_all_tracks: cache hit ({len(cached)} tracks) for {album_id}")
                self._complete_album_later(album_id, len(cached))
                random.shuffle(cached)
                return cached[:limit]
        if self._is_rate_limited():
            return []
        try:
            t0 = time.time()
            tracks_json = self.sp.album_tracks(album_uri)
            print(f"[TIMING] get_album_all_tracks: sp.album_tracks() took {time.time()-t0:.2f}s for {album_uri}")
        except spotipy.SpotifyException as e:
            if e.http_status == 429:
                self._on_rate_limit(e)
            print(f"get_album_all_tracks error: {e}")
            return []
        except Exception as e:
            print(f"get_album_all_tracks error: {e}")
            return []
        tracks_uris = self.parse_tracks(tracks_json)
        # Persist to AlbumTrack cache for future calls
        if album_id and self._db:
            for pos, uri in enumerate(tracks_uris):
                self._db.save_album_track(album_id, uri, pos)
        random.shuffle(tracks_uris)
        return tracks_uris[:limit]

    def get_my_albums_tracks(self, limit=1, unit=1, return_source=False, return_pairs=False):
        album_uri = None
        # Cache-first: use saved albums from DB if available (avoids API call for total)
        if self._db:
            saved_ids = self._db.get_saved_album_ids()
            if saved_ids:
                if self._is_rate_limited() or self._db.is_cache_rich('albums'):
                    if self._is_rate_limited():
                        print(f"get_my_albums_tracks: rate-limited, using {len(saved_ids)} cached saved albums")
                    t_list = []
                    pairs = []
                    selected = random.sample(saved_ids, min(limit, len(saved_ids)))
                    for album_id in selected:
                        tracks = self._db.get_album_tracks(album_id)
                        src = f"spotify:album:{album_id}"
                        if tracks and unit != 0:
                            chosen = [random.choice(tracks) for _ in range(unit)]
                            t_list.extend(chosen)
                            if return_pairs:
                                pairs.extend([(t, src) for t in chosen])
                        elif tracks:
                            t_list.extend(tracks)
                            if return_pairs:
                                pairs.extend([(t, src) for t in tracks])
                        album_uri = src
                    t_list = list(dict.fromkeys(t_list))  # deduplicate preserving order
                    if t_list:
                        if return_pairs:
                            return pairs
                        return (t_list, album_uri) if return_source else t_list
                # Cache sparse or no AlbumTrack rows yet — fall through to API

        if self._is_rate_limited():
            return [] if return_pairs else (([], None) if return_source else [])

        t_list=[]
        pairs=[]
        total=0
        try:
            total = self.sp.current_user_saved_albums()['total']
        except spotipy.SpotifyException as val_e:
            if val_e.http_status == 429:
                self._on_rate_limit(val_e)
            print(f"Erreur albums : {val_e}")
        except Exception as val_e:
            print(f"Erreur albums : {val_e}")

        if int(total) < limit: limit = int(total)

        if total>0:
            #Extract one album n=limit times
            for i in range(limit):
                try:
                    album_response = self.sp.current_user_saved_albums(limit=1,offset=random.randint(0,total-1))
                except Exception as val_e:
                    print(f"Erreur albums2 : {val_e}")
                    continue
                album_data = album_response['items'][0]['album']
                album_uri = album_data['uri']
                self._cache_album(album_data)
                if self._db:
                    self._db.mark_album_saved(album_data['id'])
                try:
                    tracks = self.sp.album_tracks(album_data['id'])
                except Exception as val_e:
                    print(f"Erreur albums3 : {val_e}")
                    continue
                # bulk cache all tracks from this album
                for pos, item in enumerate(tracks.get('items') or []):
                    if item and item.get('uri'):
                        item.setdefault('album', album_data)
                        self._cache_track(item)
                        if self._db:
                            self._db.save_album_track(album_data['id'], item['uri'], pos)
                #Extract n=unit tracks for playback
                if unit != 0:
                    for j in range(unit):
                        track = random.choice(tracks['items'])
                        t_list.append(track['uri'])
                        if return_pairs:
                            pairs.append((track['uri'], album_uri))
                else:
                    for j in range(len(tracks['items'])):
                        t_list.append(tracks['items'][j]['uri'])
                        if return_pairs:
                            pairs.append((tracks['items'][j]['uri'], album_uri))
        t_list = list(dict.fromkeys(t_list))  # deduplicate preserving order
        if return_pairs:
            return pairs
        return (t_list, album_uri) if return_source else t_list

    def get_track_album(self, track_id):
        # Cache-first: avoid API call if album_id already stored
        if self._db:
            album_id = self._db.get_cached_album_id(track_id)
            if album_id:
                print(f"[TIMING] get_track_album: cache hit for {track_id}")
                return f"spotify:album:{album_id}"
        if self._is_rate_limited():
            return None
        try:
            t0 = time.time()
            album = self.sp.track(track_id)['album']
            print(f"[TIMING] get_track_album: sp.track() took {time.time()-t0:.2f}s for {track_id}")
            album_uri = album['uri']
            self._cache_album(album)
            return album_uri
        except spotipy.SpotifyException as e:
            if e.http_status == 429:
                self._on_rate_limit(e)
            print(f"get_track_album error: {e}")
            return None
        except Exception as e:
            print(f"get_track_album error: {e}")
            return None

################### ARTIST #############################

    def get_artist_top_tracks(self, artist_id):
        # artist top-tracks endpoint restricted by Spotify since Nov 2024 (requires Extended quota)
        try:
            trid = self.sp._get_id("artist", artist_id)
            tracks = self.sp._get(f"artists/{trid}/top-tracks", market="FR")
            return self.parse_tracks(tracks)
        except Exception as val_e:
            print(f"Erreur artist top tracks (endpoint may be restricted): {val_e}")
            return []

    def get_track_artist(self, track_id):
        # Cache-first: avoid API call if artist already linked in TrackArtist
        if self._db:
            artist_id = self._db.get_cached_artist_id(track_id)
            if artist_id:
                print(f"[TIMING] get_track_artist: cache hit for {track_id}")
                return artist_id
        if self._is_rate_limited():
            return None
        try:
            t0 = time.time()
            artists = self.sp.track(track_id)['artists']
            print(f"[TIMING] get_track_artist: sp.track() took {time.time()-t0:.2f}s for {track_id}")
            random.shuffle(artists)
            artist_id = artists[0]['id']
            return artist_id
        except spotipy.SpotifyException as e:
            if e.http_status == 429:
                self._on_rate_limit(e)
            print(f"get_track_artist error: {e}")
            return None
        except Exception as e:
            print(f"get_track_artist error: {e}")
            return None

    def get_artist_all_tracks(self, artist_id, limit=10):
        if not artist_id:
            return []
        # Cache-first: get album IDs from AlbumArtist, then tracks from AlbumTrack
        if self._db:
            from o2m_core.o2mmodels import AlbumArtist
            album_ids = [
                r.album_id for r in
                AlbumArtist.select(AlbumArtist.album_id).where(AlbumArtist.artist_id == artist_id)
            ]
            if album_ids:
                cached_uris = []
                for aid in album_ids:
                    tracks = self._db.get_album_tracks(aid)
                    if tracks:
                        cached_uris.extend(tracks)
                if cached_uris:
                    print(f"[TIMING] get_artist_all_tracks: cache hit ({len(cached_uris)} tracks across {len(album_ids)} albums) for {artist_id}")
                    random.shuffle(cached_uris)
                    return cached_uris[:limit]

        if self._is_rate_limited():
            return []
        # spotipy 2.25.2 always sends country=None; Spotify API now requires market=
        try:
            t0 = time.time()
            trid = self.sp._get_id("artist", artist_id)
            albums = self.sp._get(f"artists/{trid}/albums", include_groups="album,single", market="FR")
            print(f"[TIMING] get_artist_all_tracks: artists/albums took {time.time()-t0:.2f}s for {artist_id} ({len(albums.get('items',[]))} albums)")
        except spotipy.SpotifyException as e:
            if e.http_status == 429:
                self._on_rate_limit(e)
            print(f"get_artist_all_tracks error: {e}")
            return []
        except Exception as e:
            print(f"get_artist_all_tracks error: {e}")
            return []
        tracks_uris = []

        for album in albums["items"]:
            if self._is_rate_limited():
                break
            self._cache_album(album)
            album_id = album.get('id')
            # Check AlbumTrack cache before calling API for each album
            if album_id and self._db:
                cached = self._db.get_album_tracks(album_id)
                if cached:
                    tracks_uris.extend(cached)
                    continue
            try:
                t1 = time.time()
                tracks_json = self.sp.album_tracks(album["uri"])
                print(f"[TIMING] get_artist_all_tracks: album_tracks took {time.time()-t1:.2f}s for {album.get('name','?')}")
            except spotipy.SpotifyException as e:
                if e.http_status == 429:
                    self._on_rate_limit(e)
                print(f"get_artist_all_tracks album_tracks error: {e}")
                break
            except Exception as e:
                print(f"get_artist_all_tracks album_tracks error: {e}")
                continue
            # cache simplified track objects (album reference added manually)
            for pos, item in enumerate(tracks_json.get("items") or []):
                if item and item.get('uri'):
                    item.setdefault('album', album)
                    self._cache_track(item)
                    tracks_uris.append(item["uri"])
                    if album_id and self._db:
                        self._db.save_album_track(album_id, item["uri"], pos)

        random.shuffle(tracks_uris)
        return tracks_uris[:limit]

    
    def get_all_followed_artists(self):
        """The followed artists' ids — from the DB mirror, not from Spotify.

        This used to page the whole of /me/following on EVERY call, and it is called
        on every end-of-track recommendation and every fill that draws from the
        library: three Web API requests and a full reconciliation per track, for a
        list that changes when someone follows an artist. On 2026-09-23 that is what
        exhausted the account's quota (429 QUOTA_EXCEEDED on every /me endpoint),
        which in turn made the heart fail. The mirror is kept by the warmup
        (sync_followed_artists); Spotify is only asked here when it is empty."""
        if self._db:
            cached = self._db.get_followed_artist_ids()
            if cached:
                return cached
        if self._is_rate_limited():
            return []
        return self.sync_followed_artists()

    def sync_followed_artists(self):
        """Page the whole of /me/following into the DB mirror and reconcile it.
        For the warmup and /api/warmup_library only — see get_all_followed_artists."""
        if self._is_rate_limited():
            return self._db.get_followed_artist_ids() if self._db else []
        self.flush_pending_writes()
        pending = self.pending_ids('artist')
        all_followed = []
        total = None
        try:
            response = self.sp.current_user_followed_artists(limit=50)
        except spotipy.SpotifyException as e:
            if e.http_status == 429:
                self._on_rate_limit(e)
            return self._db.get_followed_artist_ids() if self._db else []
        if response:
            total = (response.get('artists') or {}).get('total')
        while response:
            # sp.next() may return the outer {'artists': {...}} or the raw paging object
            page = response.get('artists', response)
            items = page.get('items', [])
            if not items:
                break
            for artist in items:
                all_followed.append(artist['id'])
                # Full artist object includes genres — cache + mark followed
                self._cache_artist(artist)
                if self._db and pending.get(artist['id']) is not False:
                    self._db.mark_artist_followed(artist['id'])   # see warmup_saved_albums
            if page.get('next'):
                try:
                    response = self.sp.next(page)
                except spotipy.SpotifyException as e:
                    # A partial sweep must never reach the reconciliation below.
                    if e.http_status == 429:
                        self._on_rate_limit(e)
                    return self._db.get_followed_artist_ids() if self._db else all_followed
            else:
                break
        print(f"sync_followed_artists: cached {len(all_followed)} followed artists")
        self._reconcile_library('artists', set(all_followed), total)
        return all_followed

    
    def get_my_artists_tracks(self, limit=1, unit=1, return_source=False, return_pairs=False):
        t_list=[]
        artist_uri=None
        pairs=[]
        total=0
        try:
            # get_all_followed_artists handles rate-limit via Artist.followed=1 cache
            artists = self.get_all_followed_artists()
            if len(artists)>0:
                for i in range(limit):
                    artist = random.choice(artists)
                    artist_uri = 'spotify:artist:' + artist
                    # top-tracks endpoint restricted since Nov 2024 — use albums instead
                    tracks = self.get_artist_all_tracks(artist, limit=unit if unit > 0 else 50)
                    # Tracks, never the artist's own uri. That uri used to stand in
                    # for "no tracks" and for unit=0, and Mopidy resolves it to the
                    # whole discography: the AUTO mix passes the discover level as
                    # `unit`, so at DL0 every artist drawn put 1,769 tracks in a
                    # bucket of 4 and held the fill for minutes (Pi, 2026-10-04).
                    # unit=0 now means what it means for albums — a pool of the
                    # artist's tracks (up to 50, at random) for the caller to pick from.
                    if not tracks:
                        continue
                    chosen = tracks if unit == 0 else [random.choice(tracks) for _ in range(unit)]
                    t_list.extend(chosen)
                    if return_pairs:
                        pairs.extend((t, artist_uri) for t in chosen)
            '''total = self.sp.current_user_followed_artists()['artists']['total']
            if int(total) < limit: limit = int(total)
            if total>0:
                for i in range(limit):
                    artist = self.sp.current_user_followed_artists(limit=1,after=random.randint(0,total-1))['artists']['items'][0]['id']
                    if artist: 
                        tracks = self.get_artist_top_tracks(artist)
                        print (tracks)
                        if tracks and unit != 0:
                            for j in range(unit):
                                track = random.choice(tracks)
                                t_list.append(track)
                        else:
                            t_list.append('spotify:artist:'+artist)
                            #for j in range(len(tracks['items'])):
                            #    t_list.append(tracks['items'][j]['uri'])'''
            
        except Exception as val_e:
            print(f"Erreur artist : {val_e}")

        if return_pairs:
            return pairs
        return (t_list, artist_uri) if return_source else t_list

################### FAVORITES AND MISC #############################

    def get_library_favorite_tracks(self, limit=20, offset=0, market=None):
        # Cache-first only when cache is rich enough (or rate-limited)
        if self._db:
            cached = self._db.get_liked_track_uris()
            if cached:
                if self._is_rate_limited() or self._db.is_cache_rich('liked'):
                    if self._is_rate_limited():
                        print(f"get_library_favorite_tracks: rate-limited, using {len(cached)} cached liked tracks")
                    random.shuffle(cached)
                    return cached[:limit]
                # Cache exists but is sparse → fall through to API

        if self._is_rate_limited():
            return []
        #Warning : may probably be the last 20 only
        t_list=[]
        total=0
        try:
            total = self.sp.current_user_saved_tracks()['total']
        except spotipy.SpotifyException as val_e:
            if val_e.http_status == 429:
                self._on_rate_limit(val_e)
            return []
        except Exception:
            return []
        print (total)
        if (total>0):
            for i in range(limit):
                #print (tracks[i]['track']['uri'])
                rand = random.randint(0,total)
                tracks = self.sp.current_user_saved_tracks(limit=1,offset=rand)
                t_list.append(tracks['items'][0]['track']['uri'])
        return t_list

    def cache_all_liked_tracks(self):
        """Bulk cache : fetch ALL liked/saved tracks (paginated).
        Liked tracks come with full metadata → album + artists cached too.
        Skips silently if rate-limited.  Returns total tracks cached."""
        if self._is_rate_limited():
            print("cache_all_liked_tracks: rate-limited, skipping")
            return 0
        cached = 0
        try:
            response = self.sp.current_user_saved_tracks(limit=50)
        except spotipy.SpotifyException as e:
            if e.http_status == 429:
                self._on_rate_limit(e)
            return 0
        except Exception as e:
            print(f"cache_all_liked_tracks error: {e}")
            return 0

        while response and response.get('items'):
            for item in response['items']:
                if self._is_rate_limited():
                    return cached
                track = (item.get('track') or item.get('item')) if item else None
                if track and track.get('uri'):
                    self._cache_track(track)
                    if self._db:
                        added_at = item.get('added_at')
                        self._db.mark_track_liked(track['uri'], liked_at=added_at)
                    cached += 1
            if response.get('next'):
                try:
                    response = self.sp.next(response)
                except spotipy.SpotifyException as e:
                    if e.http_status == 429:
                        self._on_rate_limit(e)
                    break
                except Exception:
                    break
            else:
                break

        print(f"cache_all_liked_tracks: {cached} tracks cached")
        return cached
