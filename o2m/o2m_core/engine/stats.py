"""Recording a play, and which box it belongs to."""

import datetime
import re
import threading
import time

from o2m_core import webmedia
from o2m_core.o2mmodels import Box, Track
from o2m_core.spotify.common import SpotifyRateLimited


class StatsMixin:

    def track_info_for_uri(self, uri):
        """The live entry (tlid, info) of a track in the tracklist, or (None, None).

        Matched on the CANONICAL uri, because the two sides do not spell a track
        the same way: _track_info records what Mopidy was handed (a download's
        file://, a web: item's signed url), while every caller asks with the uri the
        track is known by. Compared raw, a downloaded track was never found — its
        details panel lost its Source, and a reco after it lost its box."""
        if not uri:
            return None, None
        for tlid, info in list(self._track_info.items()):
            played = info.get('uri')
            if played == uri or (played and self.get_spotify_uri(played) == uri):
                return tlid, info
        return None, None

    def get_active_box_by_uri(self, uri):
        """Return the active box that owns a track with the given URI."""
        for info in self._track_info.values():
            played = info.get('uri')
            if played == uri or (played and self.get_spotify_uri(played) == uri):
                box_id = info.get('box_id')
                for box in self.activeboxs:
                    if box.uid == box_id:
                        return box
        # Track not registered (added externally via Iris) — fall back to mopidy_box
        return self._get_or_create_mopidy_box()

    def get_active_box_by_tlid(self, tlid):
        """Return the active box that owns the given tlid."""
        if tlid is None:
            return None
        info = self._track_info.get(tlid)
        if info:
            box_id = info.get('box_id')
            for box in self.activeboxs:
                if box.uid == box_id:
                    return box
        return None

    def _get_or_create_mopidy_box(self):
        """Return the persistent in-memory mopidy_box, fetching from DB once if needed."""
        try:
            for box in self.activeboxs:
                if box.uid == 'mopidy_box':
                    return box
            mopidy_box = self.dbHandler.get_box_by_uid('mopidy_box')
            if mopidy_box:
                self.activeboxs.append(mopidy_box)
                return mopidy_box
        except Exception as e:
            print(f"Error getting/creating mopidy_box: {e}")
        return None

    def get_active_box_for_playback(self, track_uri=None, tlid=None):
        box = self.get_active_box_by_tlid(tlid)
        if box:
            return box
        if track_uri:
            return self.get_active_box_by_uri(track_uri)
        return None

    # Update raw stat when finished, skipped or system stopped (if possible)
    def update_stat_raw(self, uri, origin=None):
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        self.dbHandler.create_stat_raw(
            uri,
            now_utc,
            now_utc.hour,   # UTC hour, consistent with the UTC read_date (was local .now().hour)
            self.username,
            origin=origin,
        )

    def _log_playlist_change(self, track_uri, playlist_uri, action, from_type, to_type, track_name=None):
        try:
            playlist_name = self.get_library_display(playlist_uri) if playlist_uri else None
            self.dbHandler.create_playlist_log(
                track_uri=track_uri,
                playlist_uri=playlist_uri,
                action=action,
                from_option_type=from_type,
                to_option_type=to_type,
                username=self.username,
                track_name=track_name,
                playlist_name=playlist_name,
            )
        except Exception as e:
            print(f"playlist log error: {e}")

    # Update tracks stat when finished, skipped or system stopped (if possible)
    def update_stat_track(self, track, pos=0, option_type='', library_link='', fix=False, uri_override=None, interrupted=False):
        # Populate metadata cache from Mopidy track object (no API call)
        # uri_override allows callers to record stats under the canonical Spotify URI
        # even when the track was played from a local file (file:// URI)
        uri = uri_override or track.uri
        self.spotifyHandler.cache_track_from_mopidy(track, uri)

        #Harmonize option_type if new
        if 'new' in option_type: option_type='new'
        # Spoken content (podcast/video URI) must NEVER carry a music tag, whatever box
        # or bucket it was drawn from (auto→'library', news→'new', Iris search→'new'…):
        # force it to a non-music type so it stays resumable and out of the music
        # removal/reco/promotion flow. The sticky rule below keeps an existing 'info'
        # classification (info-box episodes) when we pass the generic 'podcast'.
        if self._is_spoken_uri(uri) \
                and option_type in ('new', 'new_mopidy', 'library', 'favorites', 'incoming', 'normal', ''):
            option_type = self._spoken_type_for_uri(uri, getattr(track, 'length', None))
        new_stat = False

        #Get stats
        if self.dbHandler.stat_exists(uri):
            stat = self.dbHandler.get_stat_by_uri(uri)
        else:
            new_stat = True
            stat = self.dbHandler.create_stat(uri)

        # Garde-fou : si la stat n'a pu être ni récupérée ni créée, on sort
        # proprement plutôt que de crasher le thread d'événements Mopidy
        if stat is None:
            print(f"update_stat_track: no stat for {uri}, skipping")
            return None
        # The mirror case: MUSIC drawn by a podcast or news box ("Auto Family" is
        # typed info and includes playlists) must not be filed as spoken — it
        # left the music scoring, the rotation and the music pools. It keeps the
        # music status it had, else library (as a radio box's tracks are filed).
        if option_type in ('podcast', 'info') and uri.startswith(('spotify:track:', 'local:', 'file:')):
            option_type = stat.option_type if stat.option_type not in (None, '', 'podcast', 'info') else 'library'

        #Using rate reading average instead of bool
        track_finished = False
        rate = 0.5
        stat.username = self.username

        if hasattr(track, "length") and track.length:
            rate = pos / track.length
            if rate > 0.9: track_finished = True
            # Persist duration from the Mopidy track (podcasts carry .length here even
            # though the metadata cache skips non-spotify URIs) → fills duration_ms
            # incrementally on each playback, enabling proportion-based logic later.
            try:
                if not stat.duration_ms:
                    stat.duration_ms = int(track.length)
            except Exception:
                pass
            # Same reason for the title: cache_track_from_mopidy is spotify-only, so
            # Track.name stayed NULL for every episode and search_local's
            # 'podcasts'/'info' buckets (which match on name) could never return
            # anything. Set it once, never overwrite, and only for spoken content so
            # the richer Spotify path stays the source of truth for music.
            try:
                if not stat.name and self._is_spoken_uri(uri):
                    _nm = (getattr(track, 'name', '') or '').strip()
                    if _nm and not _nm.startswith(('http://', 'https://')):
                        stat.name = _nm[:512]
            except Exception:
                pass
            #Probably an artefact of auto adding track : so no adding stat needed and exit function
            #if (rate < 0.05) and (new_stat==False): 
            if (rate < 0.05) : 
                print (f"No Stat : skip artefact {rate}")
                return None

        # Stopped by o2m (a box deactivated, the tracklist cleared): not a play and
        # not a skip — nobody chose to stop listening. Only a spoken item's
        # bookmark is kept, so it still resumes where it was cut.
        if interrupted:
            # Not a play nor a skip — but it WAS heard (past the 5% artefact
            # threshold above), so the date moves: the anti-repeat cooldown reads
            # last_read_date, and a track cut by a box change after three minutes
            # must not come back as if never played.
            stat.last_read_date = datetime.datetime.now(datetime.timezone.utc)
            if self._is_spoken_uri(uri):
                stat.read_position = pos
            stat.save()
            return None

        if fix==False:
            stat.last_read_date = datetime.datetime.now(datetime.timezone.utc)
            stat.read_count += 1
            stat.read_position = pos
        else:
            stat.skipped_count = stat.read_count - stat.read_count_end #Fix

        #Avoid downgrade of option types in DB
        #Due to many possibilities of change, we remove it and follow the flow !
        # Keep an 'info' classification sticky: an info-box item (handled by the news/actuality
        # window) must not be silently downgraded to 'podcast'/'new' by a later casual replay.
        if not(stat.option_type == 'info' and option_type in ('new', 'podcast')):
            if not(option_type == 'new' and (stat.option_type == 'library' or stat.option_type == 'favorites' or stat.option_type == 'incoming' or stat.option_type == 'hidden' or stat.option_type == 'trash')):
                #if not(option_type == 'library' and (stat.option_type == 'favorites' or stat.option_type == 'incoming')):
                if not(option_type == 'incoming' and (stat.option_type == 'library' or stat.option_type == 'favorites')):
                    _was_option_type = stat.option_type
                    stat.option_type = option_type
                    # A track can also reach 'favorites' through the BOX context (a box
                    # tagged favorites stamps its type on what it serves), not only
                    # through threshold_adding_favorites — and that path never touched
                    # Spotify, which is why statuses and the ♥ could disagree. Mirror
                    # the like so the two stay in sync, exactly like the threshold path.
                    if (option_type == 'favorites' and _was_option_type != 'favorites'
                            and str(uri).startswith('spotify:track:') and not stat.liked):
                        try:
                            self.spotifyHandler.set_track_saved(uri, True)
                            stat.liked = 1
                            stat.liked_at = datetime.datetime.now(datetime.timezone.utc)
                            print(f"favorites sync: liked {uri} on Spotify")
                        except SpotifyRateLimited:
                            # Not a refusal, a "not now": like it here and let the
                            # queue reach Spotify when the quota is back.
                            self.spotifyHandler.queue_pending_write(uri, True)
                            stat.liked = 1
                            stat.liked_at = datetime.datetime.now(datetime.timezone.utc)
                            print(f"favorites sync: Spotify rate-limited, like queued for {uri}")
                        except Exception as e:
                            # Never let a refused Spotify write break stat recording;
                            # the status still stands, the ♥ simply stays off.
                            print(f"favorites sync: Spotify like failed for {uri}: {e}")
        #stat.option_type = option_type
        
        # Store library_link in the in_library field (repurposed from obsolete boolean)
        if library_link and library_link != '':
            try:
                effective_link = self.get_library_link_for_track(uri, library_link, mopidy_track=track)
            except Exception:
                effective_link = library_link
            stat.in_library = self.get_library_display(effective_link)
        
        #Check if there is a stat pb to fix 
        if (stat.read_end == 0): stat.read_end = 0.01
        if (stat.read_count == 0): stat.read_count = 0.01
        gap = stat.read_count_end / stat.read_count / stat.read_end #Gap evaluates integrity of data to check if fix is needed

        #If meta fix activated do not include actual rate
        if stat.read_count <=1:
            stat.read_end = rate
        else:            
            if (fix == False):
                '''if (gap > 1.5 ) or (gap < 0.6): 
                    print ("Fix forced due to high gap")
                    stat.read_end = ((stat.read_end * (stat.read_count - stat.read_count_end))+ stat.read_count_end + rate) / (stat.read_count + 1)
                else:'''
                #old_stat_read_end = stat.read_end
                stat.read_end = ((stat.read_end * stat.read_count) + rate) / (stat.read_count + 1)
                #print (f"Rate {rate}, Read_count {stat.read_count}, , Read_end {old_stat_read_end}  New stat Read_end : {stat.read_end}")
            else:
                if (gap > 1.5 ) or (gap < 0.6): 
                    stat.read_end = ((stat.read_end * (stat.read_count - stat.read_count_end))+ stat.read_count_end) / (stat.read_count)
            #stat.read_end = ((stat.read_end * stat.read_count_end) + rate) / (stat.read_count_end + 1)

        #Update stats
        if track_finished:
            #stat.read_end = True
            stat.read_count_end += 1
            # Finishing RETIRES the bookmark. read_position is written on every
            # report, including the one that says "it ended", and track_started_event
            # seeks to read_position - 10s on the next start: an item that kept the
            # position it ended at replayed as its own last ten seconds and handed
            # over to the next track — which is what "an info bulletin cannot be
            # played again" actually was. Being read as a resume, it also skipped the
            # fresh-start ad-skip. The offline player has always done this, for this
            # exact reason; only the server never did.
            #
            # Spoken only: resume is guarded by _is_spoken_uri, and a music track
            # legitimately ends carrying read_position == its own duration. This does
            # NOT put the item back in the automatic pools — those read read_count_end,
            # not the bookmark, so yesterday's bulletin still never comes back by
            # itself. It only makes an explicitly chosen one play from its start.
            if fix == False and self._is_spoken_uri(uri):
                stat.read_position = 0
            if stat.read_count_end > 0 and stat.day_time_average != None:
                # Same frame as read_hour (UTC): this averages listening hours and is
                # only ever compared against them, never shown to anyone.
                stat.day_time_average = (
                    self.stats_hour()
                    + stat.day_time_average * (stat.read_count_end - 1)
                ) / (stat.read_count_end)
            else:
                stat.day_time_average = self.stats_hour()
        elif (fix == False):
            #if stat.read_end != True: stat.read_end = False
            stat.skipped_count += 1

        #Add / remove the track to playlist(s) if played above/below discover level
        if self.option_autofill_playlists and (fix == False):
            # The canonical uri, not track.uri: a downloaded track plays as file://,
            # which no Spotify playlist accepts.
            uri = [uri]
            _from_option_type = stat.option_type
            _track_name = getattr(track, 'name', None)

            #TRACK FINISHED
            if track_finished == True :
                print("Finished : autofill and remove activated")
                # NEW > INCOMING, and only there. Promotion used to try the playlist
                # the track was last played from first (library_link): that playlist
                # was a reco, the history or someone else's playlist, so the add
                # failed and Incoming took it — 161 times against 2 real adds — or it
                # was one of ours already holding the track, and 'already in' flipped
                # the status to 'library' silently, leaving the track in its inbox.
                # Incoming is the one place a promoted track waits to be filed.
                if stat.option_type == 'new' and self.threshold_playing_count_new(stat.read_count_end,self.discover_level)==True :
                    incoming = self._incoming_playlist()
                    # No loop: a track that already LEFT Incoming (skipped out, see
                    # threshold_leave_incoming) is not let back in by a few more plays.
                    # Nor one the trash playlist took (a library track skipped out:
                    # 'Dahomey Dance' went round to the trash three times).
                    trash = self._trash_playlist()
                    if (incoming and not self.dbHandler.playlist_log_has(uri[0], incoming, 'remove')
                            and not (trash and self.dbHandler.playlist_log_has(uri[0], trash, 'add'))):
                        print(f"Autofilling Incoming : {incoming}")
                        result3 = self.autofill_spotify_playlist(incoming, uri)
                        if result3: stat.option_type = 'incoming'
                        if result3 and result3 != 'already in': self._log_playlist_change(uri[0], incoming, 'add', _from_option_type, 'incoming', _track_name)

                    # Transfer, not duplicate: a track promoted out of 'new' is
                    # removed from the 'new' box's editable inbox playlists
                    # (non-editable/Spotify-owned playlists fail silently).
                    if _from_option_type == 'new' and stat.option_type == 'incoming':
                        self._remove_from_new_playlists(uri, None, _from_option_type, _track_name)

                #NORMAL > FAVORITES : Adding any track to favorites if played many times
                if self.threshold_adding_favorites(stat,self.discover_level)==True :
                    print(f"Autofilling Favorites")
                    if self.username !=None:
                        result5 = self.spotifyHandler.sp.current_user_saved_tracks_add(tracks=uri)
                        if result5: stat.option_type = 'favorites'
                        if result5: self._log_playlist_change(uri[0], 'spotify:saved', 'add', _from_option_type, 'favorites', _track_name)
                    else:
                        box_favorites = self.dbHandler.get_box_by_option_type('favorites')
                        if box_favorites:
                            if 'spotify:playlist' in box_favorites.data:
                                result6 = self.autofill_spotify_playlist(box_favorites.data,uri)
                                if result6: stat.option_type = 'favorites'
                                if result6 and result6 != 'already in': self._log_playlist_change(uri[0], box_favorites.data, 'add', _from_option_type, 'favorites', _track_name)
                            if 'm3u' in box_favorites.data :
                                playlist = self.mopidyHandler.playlists.lookup(box_favorites.data)
                                #for track in playlist.tracks:
                                #    if 'spotify:playlist' in track.uri :
                                #        result = self.autofill_spotify_playlist(track.uri,uri)
                                #        if result: stat.option_type = 'favorites'
                                if 'spotify:playlist' in playlist.tracks[0].uri :
                                    result7 = self.autofill_spotify_playlist(playlist.tracks[0].uri,uri)
                                    if result7: stat.option_type = 'favorites'
                                    if result7 and result7 != 'already in': self._log_playlist_change(uri[0], playlist.tracks[0].uri, 'add', _from_option_type, 'favorites', _track_name)

            #TRACK SKIPPED
            else:
                # INCOMING > out, whichever box or reco the skip happened in: the old
                # path only removed a track from the playlist it was PLAYED from, so
                # an Incoming track skipped while served by a reco never left.
                if stat.option_type == 'incoming' and self.threshold_leave_incoming(stat):
                    self._leave_incoming(stat, uri, _from_option_type, _track_name)

                #Remove track from playlist if skipped many times
                # library_link is where the track was played FROM — and when the
                # event knows nothing better, main.py falls back to the first
                # playlist of the box, which need not hold the track at all. A
                # removal from a playlist the track is not in still "succeeds"
                # (Spotify returns a snapshot), and used to log a removal that never
                # happened and reset the status. So: only a playlist that holds it.
                _link = (library_link or '').strip()
                if (self.threshold_remove_track_playlist(stat,self.discover_level)==True
                        and _link.startswith('spotify:playlist:')
                        and self._track_in_playlist(uri[0], _link)):
                    print (f"0. Trying to Trash track {stat.uri} from {_link}")
                    trash = self._trash_playlist()
                    if trash:
                        result = self.autofill_spotify_playlist(trash,uri)
                        if result and result != 'already in': self._log_playlist_change(uri[0], trash, 'add', _from_option_type, 'trash', _track_name)
                        #If trashed, let's trash it really
                        if result:
                            result2 = self.remove_spotify_playlist(_link,uri)
                            if result2:
                                # Back to 'new'; the promotion's log guard keeps it
                                # from coming round again.
                                stat.option_type = 'new'
                                self._log_playlist_change(uri[0], _link, 'remove', _from_option_type, 'new', _track_name)
                                print (f"Track trashed {stat.uri} from {_link}")

                #Remove track from favorites if skipped many times
                if self.threshold_removing_favorites(stat,self.discover_level)==True:
                    print(f"Removing Favorites")
                    if self.username !=None:
                        result3 = self.spotifyHandler.sp.current_user_saved_tracks_delete(tracks=uri)
                        if result3: stat.option_type = 'library'
                        if result3: self._log_playlist_change(uri[0], 'spotify:saved', 'remove', _from_option_type, 'library', _track_name)
                    else:
                        box_favorites = self.dbHandler.get_box_by_option_type('favorites')
                        if box_favorites:
                            if 'spotify:playlist' in box_favorites.data:
                                result4 = self.remove_spotify_playlist(box_favorites.data,uri)
                                if result4: stat.option_type = 'library'
                                if result4: self._log_playlist_change(uri[0], box_favorites.data, 'remove', _from_option_type, 'library', _track_name)
                            if 'm3u' in box_favorites.data :
                                playlist = self.mopidyHandler.playlists.lookup(box_favorites.data)
                                #for track in playlist.tracks:
                                #    if 'spotify:playlist' in track.uri :
                                #        result = self.autofill_spotify_playlist(track.uri,uri)
                                #        if result: stat.option_type = 'favorites'
                                if 'spotify:playlist' in playlist.tracks[0].uri :
                                    result5 = self.remove_spotify_playlist(playlist.tracks[0].uri,uri)
                                    if result5: stat.option_type = 'library'
                                    if result5: self._log_playlist_change(uri[0], playlist.tracks[0].uri, 'remove', _from_option_type, 'library', _track_name)

        # Deferred mood enrichment on playback end (mood=NULL / '_' / energy=NULL).
        self._enrich_track_features_async(track, uri)

        print(f"\n\nUpdate and Fix {fix} stat track {stat}\n\n")
        stat.update()
        stat.save()

    # Any non-music spoken item: RSS podcast, YouTube, or a Radio France OpenAPI
    # episode. RF episodes are plain https mp3 URLs with no 'podcast+' marker to
    # key on, so every spoken-content test has to know these hosts too.
    _SPOKEN_URI_RE = re.compile(
        r'podcast\+|youtube:video|(?:^|:)yt:|^(?:web|xp):'
        r'|proxycast\.radiofrance\.fr|radiofrance-podcast\.net', re.I)
    def _fill_spoken_meta(self, stat, mopidy_track, uri):
        """Title, date and channel for a spoken item, written once.

        The channel needs no lookup: a podcast uri already carries its feed
        ('podcast+<feed>#<guid>'). Registering it here means every episode gets a
        Channel row in the panel, not only those the catalogue warmup happened to
        index."""
        if not stat:
            return
        if not getattr(stat, 'name', None):
            nm = (getattr(mopidy_track, 'name', '') or '').strip()
            if nm and not nm.startswith(('http://', 'https://')):
                stat.name = nm[:512]
        if not getattr(stat, 'published_at', None):
            day = getattr(mopidy_track, 'date', None) or self._rf_published.get(uri)
            if day:
                stat.published_at = str(day)[:32]
        if not getattr(stat, 'channel_id', None) and uri.startswith('podcast+'):
            feed = re.sub(r'[?&]max_results=\d+', '', uri.split('+', 1)[1].split('#')[0]).strip()
            if feed:
                stat.channel_id = feed
                # Register the channel so the panel can name it rather than show a url.
                try:
                    if not self.dbHandler.get_channel_feed(feed):
                        self.dbHandler.upsert_podcast_channel(
                            feed, 'rss', title=self._feed_title(feed), url=feed, feed_url=feed)
                except Exception:
                    pass
        # A YouTube video: its channel is the artist Mopidy-YouTube names
        # ('yt:channel:UC…'), stored as the line that plays its uploads — the id
        # the channel's row already has when a box names it, so the channel's
        # settings (Skip intro, Volume boost) reach its videos through
        # Track.channel_id. Mopidy gives no date: it is read in the background.
        if webmedia.youtube_video_id(uri) and uri.startswith(('yt:', 'youtube:')):
            if not getattr(stat, 'channel_id', None):
                artists = list(getattr(mopidy_track, 'artists', None) or [])
                a = artists[0] if artists else None
                line, title = webmedia.youtube_channel_of(getattr(a, 'uri', ''), getattr(a, 'name', ''))
                if line:
                    stat.channel_id = line
                    self.dbHandler.register_yt_channel(line, title)
            if not getattr(stat, 'published_at', None):
                self._queue_yt_date(uri)

    def _queue_yt_date(self, uri):
        """Read a YouTube video's publication date off the main path: one
        worker, one page read a second, each video asked at most once per run."""
        lock = self.__dict__.setdefault('_yt_date_lock', threading.Lock())
        with lock:
            asked = self.__dict__.setdefault('_yt_date_asked', set())
            if uri in asked:
                return
            asked.add(uri)
            q = self.__dict__.setdefault('_yt_date_q', [])
            q.append(uri)
            if self.__dict__.get('_yt_date_running'):
                return
            self._yt_date_running = True

        def work():
            while True:
                with lock:
                    if not q:
                        self._yt_date_running = False
                        return
                    u = q.pop(0)
                try:
                    day = webmedia.youtube_published(u)
                    if day:
                        Track.update(published_at=day).where(
                            (Track.uri == u) & (Track.published_at.is_null(True))).execute()
                except Exception as e:
                    print(f"youtube date ({u}): {e}")
                time.sleep(1)
        threading.Thread(target=work, daemon=True, name='yt-dates').start()

    def auto_merge_duplicates(self, fetch_max=100):
        """Merge the duplicates that are certain: same recording by ISRC.

        Reads the proposed groups (o2m_core/duplicates.py), asks Spotify the ISRC
        of the members that have none yet (paced, `fetch_max` calls at most — the
        rest waits for the next run), then merges every subset sharing one ISRC
        into its most read member. Groups a person dismissed are left alone. What
        stays on the /duplicates page is what Spotify cannot settle: a live take,
        a remaster with its own ISRC, a track with no code.

        `fetch_max` is small on purpose. The app is in Development Mode, which
        has a request QUOTA, not only a rate: the first run (600 calls, 0.5 s
        apart, 2026-10-11) got 517 in, then a 429 QUOTA_EXCEEDED with a 17 h
        Retry-After — for the whole app, so every instance's Web API went dark
        with it (playback, which goes through other identities, did not). One
        hundred a run, one run a start, is a few days to clear the backlog.

        Every instance runs it at startup on the one shared database, so a run
        marks itself running (CacheMeta, 1 while it runs, 0 once done) and a
        second instance skips — unless the mark is over 30 min old (a run that
        died without clearing it)."""
        from o2m_core import duplicates as dup
        db = self.dbHandler
        running, at = db.get_cache_meta('duplicates_auto_at')
        if running and at and (datetime.datetime.utcnow() - at).total_seconds() < 1800:
            return {'skipped': 'another run is in progress'}
        db.set_cache_meta('duplicates_auto_at', 1)
        try:
            return self._auto_merge_duplicates(dup, db, fetch_max)
        finally:
            db.set_cache_meta('duplicates_auto_at', 0)

    def _auto_merge_duplicates(self, dup, db, fetch_max):
        rows = db.duplicate_rows()
        groups = dup.find_groups(rows, aliased=db.track_alias_map(ttl=0).keys(),
                                 dismissed=db.dismissed_duplicate_keys())
        isrc = {r['uri']: r['isrc'] for r in rows if r.get('isrc') is not None}
        ask = [m['uri'] for g in groups for m in g if m['uri'] not in isrc]
        # At most one batch of Spotify calls a DAY per database: every instance
        # restarts daily and all of them share one app — and one quota (seven
        # instances × 100 would be the 17 h lock-out again). The merge of what is
        # already known still runs on every start.
        today = int(datetime.date.today().strftime('%Y%m%d'))
        day, _ = db.get_cache_meta('duplicates_isrc_day')
        fetched = {}
        if ask and day != today:
            db.set_cache_meta('duplicates_isrc_day', today)
            fetched = self.spotifyHandler.fetch_isrcs(ask, max_calls=fetch_max)
        isrc.update(fetched)
        merged = []
        for keep, others in dup.certain_merges(groups, isrc):
            try:
                db.merge_tracks(keep, others)
                merged.append((keep, others))
            except Exception as e:
                print(f"auto_merge_duplicates: {keep} <- {others}: {e}")
        print(f"auto_merge_duplicates: {len(fetched)} ISRC read, {len(ask) - len(fetched)} left "
              f"for later, {len(merged)} groups merged")
        return {'fetched': len(fetched), 'pending': len(ask) - len(fetched),
                'merged': [{'keep': k, 'others': o} for k, o in merged]}

    def _is_spoken_uri(self, uri):
        return bool(uri and self._SPOKEN_URI_RE.search(str(uri)))

    def _spoken_type_for_uri(self, uri, length_ms=None):
        """Classify spoken content (podcast+/youtube URI) as 'info' or 'podcast' when
        the box context is lost. Resolution order:
          1. HERITAGE — the type of the box whose data references this feed ('info'
             wins over 'podcast': actuality is the stronger claim).
          2. DURATION — short (< 20 min) → 'info', long → 'podcast' (live only; old
             stats have no duration).
          3. Fallback → 'podcast' (generic spoken; at least out of the music flow)."""
        try:
            # Accepts a 'podcast+<feed>#<guid>' uri OR a bare feed url: the catalogue
            # warmup classifies a whole feed at once and passed the bare url, which
            # silently skipped the box heritage below and tagged every info episode
            # as a generic podcast.
            # 'web:<media url>' too: a box line may name the media directly rather
            # than the page that holds it, and the heritage lookup below works on
            # whatever string the box actually contains.
            uri = webmedia.media_url(uri) if webmedia.is_web_uri(uri) else uri
            if 'podcast+' in uri or (uri or '').startswith('http'):
                raw = uri.split('podcast+', 1)[1] if 'podcast+' in uri else uri
                feed = re.sub(r'[?&]max_results=\d+', '', raw.split('#')[0]).strip().rstrip('/')
                if feed:
                    found = None
                    for b in Box.select().where(Box.data.contains(feed)):
                        if b.option_type == 'info':
                            return 'info'
                        if b.option_type == 'podcast':
                            found = 'podcast'
                    if found:
                        return found
        except Exception:
            pass
        try:
            if length_ms and int(length_ms) < 20 * 60 * 1000:
                return 'info'
        except Exception:
            pass
        return 'podcast'
