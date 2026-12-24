"""Reading and writing the Spotify library: likes, albums, artists, playlists."""

import spotipy

from o2m_core.spotify.common import SpotifyRateLimited


class LibraryMixin:

################### SAVED / LIKED TRACKS #################

    def _track_id(self, track_uri):
        return str(track_uri).split(':')[-1]

    def _live_check(self, what, call):
        """A live library-state read (is it saved / followed?): None while the API
        is cooling down, and a 429 STARTS the cooldown. These run on every track
        change and every menu opened, so without it a rate limit is met again on
        each of them instead of being waited out."""
        if self.sp is None or self._is_rate_limited():
            return None
        try:
            return bool(call())
        except spotipy.SpotifyException as e:
            if e.http_status == 429:
                self._on_rate_limit(e)
            else:
                print(f"{what} error: {e}")
            return None
        except Exception as e:
            print(f"{what} error: {e}")
            return None

    def is_track_saved(self, track_uri):
        """True/False if the track is in the account's liked tracks, None when unknown."""
        return self._live_check('is_track_saved', lambda:
            self.sp.current_user_saved_tracks_contains([self._track_id(track_uri)])[0])

    def _library_write(self, call):
        """Run a write to the account's library (like, save, follow).

        Raises SpotifyRateLimited when Spotify refuses for quota or rate, or while
        the API cools down after such a refusal — the one refusal a caller can
        defer rather than report (see queue_pending_write). Any other refusal is
        raised as is: that one IS an answer about the object."""
        if self._is_rate_limited():
            raise SpotifyRateLimited('Spotify API is cooling down after a 429')
        try:
            call()
        except spotipy.SpotifyException as e:
            if e.http_status == 429:
                self._on_rate_limit(e)
                raise SpotifyRateLimited(str(e)) from e
            raise
        return True

    def set_track_saved(self, track_uri, saved):
        """Add/remove the track from the account's liked tracks."""
        tid = [self._track_id(track_uri)]
        return self._library_write(lambda: self.sp.current_user_saved_tracks_add(tid) if saved
                                   else self.sp.current_user_saved_tracks_delete(tid))

    # ── Library writes Spotify refused for quota, replayed later ─────────────
    # A like (spotify:track:), a saved album (spotify:album:) or a followed artist
    # (spotify:artist:), keyed by its uri — the uri says which. Kept in CacheMeta
    # (key = prefix + uri, value_int = 1 on / 0 off), not in a file: o2m_0 and
    # o2m_1 share the database, and the library warmups of EITHER must see a
    # pending write, or their reconciliation would undo it. The prefix predates
    # albums and artists and is kept so rows already queued are still read.
    PENDING_PREFIX = 'spotify_pending_like:'
    def queue_pending_write(self, uri, on):
        if self._db:
            self._db.set_cache_meta(self.PENDING_PREFIX + uri, 1 if on else 0)

    def pending_writes(self, kind=None):
        """{uri: bool} of the writes waiting for Spotify — of one kind
        ('track' | 'album' | 'artist') when asked."""
        rows = self._db.get_cache_meta_prefixed(self.PENDING_PREFIX) if self._db else {}
        if kind:
            rows = {u: v for u, v in rows.items() if u.startswith(f'spotify:{kind}:')}
        return rows

    def pending_ids(self, kind):
        """{spotify id: bool} for one kind — what the album/artist mirrors key on."""
        return {u.rsplit(':', 1)[1]: v for u, v in self.pending_writes(kind).items()}

    def flush_pending_writes(self):
        """Replay the queued writes. Stops at the first rate limit; returns how
        many went through. The local flag was written when the button was clicked,
        so this only brings Spotify up to it."""
        pending = self.pending_writes()
        setters = {'track': self.set_track_saved, 'album': self.set_album_saved,
                   'artist': self.set_artist_followed}
        done = 0
        for uri, on in pending.items():
            fn = setters.get(uri.split(':')[1] if uri.count(':') >= 2 else '')
            try:
                if fn:
                    fn(uri, on)
            except SpotifyRateLimited:
                break
            except Exception as e:
                print(f"flush_pending_writes: {uri}: {e} — dropped")
            self._db.delete_cache_meta(self.PENDING_PREFIX + uri)
            done += 1
        if done:
            print(f"flush_pending_writes: {done}/{len(pending)} replayed to Spotify")
        return done

    def set_album_saved(self, album_uri, saved=True):
        """Add/remove an album from the user's saved albums (Spotify library)."""
        aid = [album_uri.rsplit(':', 1)[1]]
        return self._library_write(lambda: self.sp.current_user_saved_albums_add(albums=aid) if saved
                                   else self.sp.current_user_saved_albums_delete(albums=aid))

    def is_album_saved(self, album_uri):
        """True/False if the album is in the user's saved albums, None when unknown."""
        return self._live_check('is_album_saved', lambda:
            self.sp.current_user_saved_albums_contains(albums=[album_uri.rsplit(':', 1)[1]])[0])

    def set_artist_followed(self, artist_uri, followed=True):
        """Follow/unfollow an artist on the user's account."""
        aid = [artist_uri.rsplit(':', 1)[1]]
        return self._library_write(lambda: self.sp.user_follow_artists(ids=aid) if followed
                                   else self.sp.user_unfollow_artists(ids=aid))

    def is_artist_followed(self, artist_uri):
        """True/False if the user follows the artist, None when unknown."""
        return self._live_check('is_artist_followed', lambda:
            self.sp.current_user_following_artists(ids=[artist_uri.rsplit(':', 1)[1]])[0])

################### PLAYLISTS #############################

    def add_tracks_playlist(self, username, playlist_uri, track_uris):
        results = self.sp.playlist_add_items(playlist_uri, track_uris)
        print(f"Adding track succesful from playlist {results}")
        return results

    def remove_tracks_playlist(self, playlist_uri, track_uris):
        # normalize playlist id (accept spotify:playlist:ID, open.spotify.com urls or plain id)
        from urllib.parse import urlparse
        playlist_id = playlist_uri
        try:
            if playlist_uri.startswith("spotify:playlist:"):
                playlist_id = playlist_uri.split(":")[2]
            elif "open.spotify.com" in playlist_uri:
                path = urlparse(playlist_uri).path
                parts = [p for p in path.split("/") if p]
                if len(parts) >= 2:
                    playlist_id = parts[1]
        except Exception:
            playlist_id = playlist_uri

        # normalize tracks to spotify:track:ID or IDs
        tracks = []
        for t in track_uris:
            if t is None:
                continue
            if isinstance(t, dict):
                # if code ever passed {"uri": "..."}
                t = t.get("uri") or t.get("id") or str(t)
            if t.startswith("spotify:track:") or len(t) == 22:
                tracks.append(t)
            elif t.startswith("spotify:"):
                tracks.append(t)  # other spotify uri types — let API validate
            else:
                # assume plain id -> build full uri
                tracks.append(f"spotify:track:{t}")

        print(f"Removing from playlist_id={playlist_id} tracks={tracks}")
        results = self.sp.playlist_remove_all_occurrences_of_items(playlist_id, tracks, snapshot_id=None)
        print(f"Removing track successful from playlist: {results}")
        return results

    def is_track_in_playlist(self, username, track_id, playlist_id):
        results = self.sp.playlist_items(playlist_id, additional_types=('track',))
        tracks = results['items']
        while results['next']:
            results = self.sp.next(results)
            tracks.extend(results['items'])
        for track in tracks:
            if track.get("track") and track["track"].get("id") == track_id:
                return True
        return False
