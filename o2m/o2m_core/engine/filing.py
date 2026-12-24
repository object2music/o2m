"""Moving a track between the Spotify playlists o2m keeps: new, incoming, favourites, trash."""


class FilingMixin:

    def _new_discovery_boxes(self):
        """The DISCOVERY 'new' boxes — those carrying the newrecent/newnotcompleted
        directives (e.g. 'Nouveautés'), i.e. the real "new inbox". Excludes ad-hoc
        'new'-tagged mood boxes ('0 Party'/'0 Chill') whose Spotify playlists must
        never be edited. get_box_by_option_type('new') can't be used — it returns a
        RANDOM 'new' box."""
        out = []
        for b in (self.dbHandler.get_boxes_by_option_type('new') or []):
            d = getattr(b, 'data', '') or ''
            if 'newrecent' in d or 'newnotcompleted' in d:
                out.append(b)
        return out

    def _new_discovery_playlists(self):
        """All spotify:playlist uris across the discovery 'new' boxes (ToListen,
        Shazam, …) — the editable inboxes a 'new' track can come from."""
        seen, out = set(), []
        for b in self._new_discovery_boxes():
            for line in (getattr(b, 'data', '') or '').split('\n'):
                line = line.strip()
                if line.startswith('spotify:playlist:') and line not in seen:
                    seen.add(line)
                    out.append(line)
        return out

    def _new_target_box(self):
        """Canonical discovery box (first), or any 'new' box as a fallback."""
        boxes = self._new_discovery_boxes()
        if boxes:
            return boxes[0]
        allnew = self.dbHandler.get_boxes_by_option_type('new') or []
        return allnew[0] if allnew else None

    def _new_target_playlist(self):
        """The canonical 'new' editable playlist uri for the ADD (ToListen perso)."""
        box = self._new_target_box()
        return self.get_spotify_playlist_from_box(box) if box else ''

    def _incoming_playlist(self):
        """The Spotify playlist behind the install's `incoming` box ('' if none):
        a spotify:playlist line, or the first entry of an m3u holding one."""
        box = self.dbHandler.get_box_by_option_type('incoming')
        if not box:
            return ''
        link = self.get_spotify_playlist_from_box(box)
        if link:
            return link
        if 'm3u' in (box.data or ''):
            try:
                playlist = self.mopidyHandler.playlists.lookup(box.data.strip())
                if playlist and playlist.tracks and 'spotify:playlist' in playlist.tracks[0].uri:
                    return playlist.tracks[0].uri
            except Exception as e:
                print(f"_incoming_playlist m3u lookup error: {e}")
        return ''

    def _track_in_playlist(self, track_uri, playlist_uri):
        """Whether a Spotify playlist really holds this track (live read; False on
        any doubt, so a removal is never attempted blind)."""
        try:
            if 'spotify:track:' not in track_uri or 'spotify:playlist:' not in playlist_uri:
                return False
            return bool(self.spotifyHandler.is_track_in_playlist(
                self.username, track_uri.split(':')[2], playlist_uri.strip().split(':')[2]))
        except Exception:
            return False

    def _trash_playlist(self):
        """The Spotify playlist behind the install's `trash` box ('' if none)."""
        box = self.dbHandler.get_box_by_option_type('trash')
        return self.get_spotify_playlist_from_box(box) if box else ''

    def _leave_incoming(self, stat, uri, from_type, track_name):
        """Skipped out of Incoming: removed from it, copied to the trash playlist,
        status 'trash'. Only when the track is really IN Incoming — its status says
        'incoming' long after a manual tidy-up moved it elsewhere, and that tidy-up
        is the user's answer, not something a skip should overrule."""
        incoming = self._incoming_playlist()
        if not incoming or 'spotify:track' not in uri[0]:
            return
        if not self._track_in_playlist(uri[0], incoming):
            return
        if not self.remove_spotify_playlist(incoming, uri):
            return
        print(f"Leaving Incoming (skipped): {stat.uri}")
        # 'trash', not back to 'new': a track returned to 'new' could be promoted
        # straight back (the log guard at promotion stops that too).
        stat.option_type = 'trash'
        self._log_playlist_change(uri[0], incoming, 'remove', from_type, 'trash', track_name)
        trash = self._trash_playlist()
        if trash:
            result = self.autofill_spotify_playlist(trash, uri)
            if result and result != 'already in':
                self._log_playlist_change(uri[0], trash, 'add', from_type, 'trash', track_name)

    def _remove_from_new_playlists(self, uri, exclude_uri, from_type, track_name):
        """Transfer, not duplicate: remove a promoted track from EVERY discovery-'new'
        playlist that actually CONTAINS it (ToListen, Shazam, …) — tied to where the
        'new' track really lives, robust to several editable inboxes. Only removes
        where present (is_track_in_playlist), skips the playlist just added to
        (exclude_uri, library case); non-editable playlists fail silently."""
        try:
            if not uri or 'spotify:track' not in uri[0]:
                return
            track_id = uri[0].split(':')[2]
            for pl in self._new_discovery_playlists():
                if exclude_uri and pl == exclude_uri:
                    continue
                pid = pl.split(':')[2]
                try:
                    inside = self.spotifyHandler.is_track_in_playlist(self.username, track_id, pid)
                except Exception:
                    inside = False
                if not inside:
                    continue
                res = self.remove_spotify_playlist(pl, uri)
                if res:
                    self._log_playlist_change(uri[0], pl, 'remove', from_type, 'new', track_name)
        except Exception as e:
            print(f"_remove_from_new_playlists error: {e}")

    def remove_spotify_playlist(self, playlist_uri,uri):
        # Defensive: strip control chars and whitespace, then delegate to SpotifyHandler normalizer
        try:
            if isinstance(playlist_uri, str):
                playlist_uri = playlist_uri.replace("\r", "").replace("\n", "").strip()
                # remove stray '#015' artifacts if present
                playlist_uri = playlist_uri.replace("#015", "").strip()

            # delegate to SpotifyHandler which already normalizes playlist id and tracks
            print(f"Trying remove from playlist uri {playlist_uri} - tracks {uri}")
            return self.spotifyHandler.remove_tracks_playlist(playlist_uri, uri)
        except Exception as val_e:
            print(f"Erreur removing from playlist: {val_e}")        

    def autofill_spotify_playlist(self, playlist_uri,uri):
        try: 
            #Toadd : test if writable
            print(f"Autofill, playlist_uri : {playlist_uri} uri : {uri}")
            if 'spotify:playlist' in playlist_uri and ('spotify:track' in uri[0]) :
                playlist_id = playlist_uri.split(":")[2]
                track_id = uri[0].split(":")[2]
                if self.spotifyHandler.is_track_in_playlist(self.username,track_id,playlist_id) == False:
                    print (f"Auto Filling playlist with self.username: {self.username}, playlist: {playlist_uri}, track.uri: {uri}")
                    result = self.spotifyHandler.sp.user_playlist_add_tracks(self.username, playlist_id, uri)
                else: result = 'already in'
                return (result)
        except Exception as val_e: 
            print(f"Erreur : {val_e}")

            
#   THRESHOLDS MANAGEMENT

    #Threshold NEW : stopping playing and autofilling new tracks (add_tracks or autofill)
    #discover_level = 5 : read_count_end>=3
    @staticmethod
    def _is_new_box(box):
        """A box whose fill add_tracks runs through the `new` REMOVE filter."""
        return getattr(box, 'option_type', '') == 'new'

    def _not_new_anymore(self, stat):
        """Whether a track with this Track row no longer belongs in a `new` fill:
        skipped once, already classified out of `new`, or played past the
        promotion threshold. ONE definition, read by both places that apply it —
        add_tracks' REMOVE filter (after the add) and the AUTO news bucket's pool
        (before the pick, _auto_bucket_from_box) — so the two cannot drift."""
        return bool(
            (stat.skipped_count or 0) > 0
            or stat.option_type in ('trash', 'hidden', 'library', 'incoming')
            or self.threshold_playing_count_new((stat.read_count_end or 0) - 1, self.discover_level))

    def threshold_playing_count_new(self,read_count_end,discover_level):
        # Complete plays before a 'new' track is promoted (→ incoming / library).
        # Gentler slope (/4) so the "3 plays" plateau spans DL 5–8 instead of DL7
        # dropping to 2 — loosens the incoming inflow at high discover levels.
        # Effective (ceil): DL0-4→4-5, DL5-8→3, DL9-10→2.
        threshold = (17 - discover_level) / 4.0
        return float(read_count_end) >= threshold

    #Threshold FAVORITES : for adding or removing tracks to favorites (autofill)
    #discover_level = 5 : read_count_end>=12 // if float(read_count_end) >= ((11-discover_level)*2):
    def threshold_adding_favorites(self,stat,discover_level):
        result = False
        ratio = 1+(1-discover_level/20)
        print (f"Favorite test Ratio:{ratio}")
        #if stat.option_type=="library" and (stat.read_end > self.avg_stats['favorites']['read_end']) and (stat.read_count >= self.avg_stats['favorites']['read_count']): 
        if (stat.option_type=="library" 
            and (stat.read_end*stat.read_count > ratio*float(self.avg_stats['favorites']['read_end'])*float(self.avg_stats['favorites']['read_count'])) 
            and (stat.read_end > ratio*float(self.avg_stats['favorites']['read_end'])) 
            and (stat.read_count > ratio*float(self.avg_stats['favorites']['read_count'])) 
            and (stat.read_count >= self.avg_stats['favorites']['read_count'])) : 
            result=True
        return result

    
    def threshold_removing_favorites(self,stat,discover_level):
        result = False
        if stat.option_type=="favorites" and (stat.read_end < self.avg_stats['favorites']['read_end']) and (stat.read_count >= self.avg_stats['favorites']['read_count']): 
            result=True
        return result

    #Threshold INCOMING : leaving Incoming on skips (see _leave_incoming)
    def threshold_leave_incoming(self, stat):
        """At least two skips, and at least one skip for every two complete plays.
        Meant to act at the margin — filing Incoming is a manual job. Relative to
        the completions, so a track that earned its promotion (3+ full plays) is
        not thrown out by two skips in a row; two skips against two completions is
        enough. Unlike the old rule it ignores read_end averages, which flagged a
        track with zero skips. Checked on a skip, after skipped_count moved."""
        skips = stat.skipped_count or 0
        return skips >= 2 and 2 * skips >= (stat.read_count_end or 0)

    #Threshold TRACK PLAYLIST : removing a track from a playlist if too many skip
    def threshold_remove_track_playlist(self,stat,discover_level):
        """A library/hidden track leaves the playlist it was played from (and goes
        to the trash playlist) when skips clearly dominate: at least 3, and at
        least twice its complete plays. Never a liked track.

        It used to compare the track's lifetime completion with the category
        AVERAGE (read_end < avg, read_count >= avg): half the library sits below
        an average by construction, so 327 tracks were one skip from the trash —
        17 of them liked, 110 played to the end 5 times or more — and it trashed
        'Au revoir mon amour' (15 complete plays) and 'Ginger Bread' (liked).
        Replayed over the 26 non-Incoming trashings logged May–Sept 2026, this
        rule keeps 7 (all clear rejections) and spares the other 19."""
        if stat.option_type not in ("library", "hidden") or stat.liked:
            return False
        skips = stat.skipped_count or 0
        return skips >= 3 and skips >= 2 * (stat.read_count_end or 0)

#   MISC FUNCTIONS
    # Appelle ou rappelle la fonction de recommandation pour allonger la tracklist et poursuivre la lecture de manière transparente
    def update_tracks(self):
        print("should update tracks")
