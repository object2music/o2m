"""What happens around a play: start, resume, ad skip, volume boost, play limit, stalled starts."""

import threading
import time

import o2m_core.util as util
from o2m_core import webmedia


class PlaybackMixin:

    def _mark_interrupted(self):
        """Flag the current track as stopped by o2m (see _interrupted_tlids)."""
        try:
            if self.mopidyHandler.playback.get_state() != 'stopped':
                tlid = self.mopidyHandler.playback.get_current_tlid()
                if tlid is not None:
                    self._interrupted_tlids.add(tlid)
        except Exception as e:
            print(f"_mark_interrupted: {e}")

    def consume_interrupted(self, tlid):
        """Whether this tlid's 'ended' event comes from an o2m interruption (once)."""
        if tlid in self._interrupted_tlids:
            self._interrupted_tlids.discard(tlid)
            return True
        return False

    def starting_mode(self,clear=False,start=False,uid=None):
        #Cleaning 
        if clear == True:
            print("Clearing tracklist and active boxs")
            self._mark_interrupted()
            self.mopidyHandler.playback.stop()
            self.mopidyHandler.tracklist.clear()
            self._track_info.clear()

        # Default volume setting at beginning (or in main ?)
        self.mopidyHandler.tracklist.set_random(False)
        self.mopidyHandler.mixer.set_mute(False)
        self.mopidyHandler.mixer.set_volume(self.default_volume)

        #Restart with active boxs if actived
        if start == True:
            self.reload_active_boxes()
            if uid != None:
                box = self.dbHandler.get_box_by_uid(uid)
                if box != None:
                    self.activeboxs.append(box)
                    self.box_action(box)

    # Launch next song
    def launch_next(self):
        self.mopidyHandler.playback.next()
        self.mopidyHandler.playback.play()

    _PLAY_PENDING_S = 20
    def _play_pending_tlid(self):
        """The tlid play_or_resume asked Mopidy to start less than _PLAY_PENDING_S
        ago, while Mopidy still reports no current track — i.e. still loading."""
        req = getattr(self, '_play_requested', None)
        if not req or time.monotonic() - req[1] > self._PLAY_PENDING_S:
            return None
        return req[0]

    def play_or_resume(self):
        state = self.mopidyHandler.playback.get_state()
        print(f"play_or_resume: state={state}")
        if state not in ("stopped", "paused"):
            print(f"play_or_resume: already playing or unknown state, no action")
            return
        # Nothing loaded means nothing to resume, whatever the state says. Mopidy
        # can sit at 'paused' with no current track — its paused track was removed
        # from under it (a box deactivated, the tracklist cleared) — and resume()
        # then does nothing at all: the box fills, the page shows a tracklist, and
        # the room stays silent. Only the 'stopped' branch used to check.
        current_tl_track = self.mopidyHandler.playback.get_current_tl_track()
        if current_tl_track is None:
            current_tracks = self.mopidyHandler.tracklist.get_tl_tracks()
            print(f"play_or_resume: no current track, tracklist size={len(current_tracks)}")
            if len(current_tracks) > 0:
                tlid = current_tracks[0].tlid
                # A Spotify track takes seconds to start (15 s measured on a lossy
                # line), and until it does Mopidy reports no current track. A second
                # call meanwhile — a box fill ends with one, the deferred
                # replacements with another — used to play() the same tlid again,
                # which restarts the load it was waiting for.
                if self._play_pending_tlid() == tlid:
                    print(f"play_or_resume: tlid={tlid} already starting, no action")
                    return
                self._play_requested = (tlid, time.monotonic())
                self.mopidyHandler.playback.play(tlid=tlid)
                print(f"play_or_resume: playing tlid={tlid}")
        elif state == "paused":
            self.mopidyHandler.playback.resume()
            print(f"play_or_resume: resuming from pause")
        else:
            self.mopidyHandler.playback.play()
            print(f"play_or_resume: resuming current track")

    def _start_if_stopped(self):
        """Start playback from the top of the tracklist if nothing is playing."""
        try:
            if self.mopidyHandler.playback.get_state() == "stopped":
                tl = self.mopidyHandler.tracklist.get_tl_tracks()
                if tl:
                    self.mopidyHandler.playback.play(tlid=tl[0].tlid)
        except Exception as e:
            print(f"_start_if_stopped: {e}")

    def initialize_playback(self, window=1, allow_box=True):
        """
        Initialize playback according to rules:
        1) If there is a track in the tracklist and playback is paused, resume playback.
        2) If there is no track in the tracklist, look into the `stats_raw` table for a
           'box:' URI usually played at this hour and launch that box.
        In all cases, ensure audio is not muted and unmute the mixer.

        Parameters:
            window (int): hour window around the current hour used when querying stats_raw
        """
        # Only allow initialize_playback to run if option_add_reco_after_track is enabled
        if not getattr(self, 'option_add_reco_after_track', False):
            return False

        try:
            # 1) Always unmute first
            try:
                self.mopidyHandler.mixer.set_mute(False)
            except Exception as e:
                print(f"Error while unmuting mixer: {e}")

            # Check if there are tracks in the tracklist
            try:
                tl_length = self.mopidyHandler.tracklist.get_length()
            except Exception as e:
                print(f"Error getting tracklist length: {e}")
                tl_length = 0

            # If there are tracks and state is paused -> resume/play
            try:
                state = self.mopidyHandler.playback.get_state()
            except Exception as e:
                print(f"Error getting playback state: {e}")
                state = None

            if tl_length and tl_length > 0 and state == 'paused':
                try:
                    self.mopidyHandler.playback.play()
                    return True
                except Exception as e:
                    print(f"Error starting existing playback: {e}")

            # 2) If no tracks in the tracklist -> use default box if configured, else fall back to stats_raw history
            if not tl_length or tl_length == 0:
                box = None

                # Two ways to skip the box auto-launch (unmute + resume-if-paused
                # still apply): the caller passes allow_box=False, or
                # default_box_uid is the sentinel 'none'. An EMPTY default_box_uid
                # falls back to the stats_raw history box instead. Saying "start
                # nothing" belongs to the configuration, not to a view: the /basic
                # view used to pass allow_box=False and then start a mix all of its
                # own, which is the opposite of what the setting asks for.
                if not allow_box:
                    return False
                if self.default_box_uid and self.default_box_uid.lower() == 'none':
                    return False

                if self.default_box_uid:
                    try:
                        box = self.dbHandler.get_box_by_uid(self.default_box_uid)
                        if box is None:
                            print(f"initialize_playback: default_box_uid '{self.default_box_uid}' not found in DB")
                    except Exception as e:
                        print(f"initialize_playback: error fetching default box: {e}")

                if box is None:
                    # Fallback: pick a box from stats_raw history matching current hour
                    hour = self.stats_hour()   # keyed on read_hour, which is UTC
                    try:
                        uris = self.dbHandler.get_stat_raw_by_hour(hour, window, 1, 'box:')
                    except Exception as e:
                        print(f"Error querying stats_raw: {e}")
                        uris = None

                    if uris and len(uris) > 0:
                        uri = uris[0]
                        try:
                            if uri.startswith('box:'):
                                uid = uri.split(':', 1)[1]
                                box = self.dbHandler.get_box_by_uid(uid)
                        except Exception as e:
                            print(f"Error parsing box uri from stats_raw: {e}")

                if box is not None:
                    try:
                        self.box_action(box)
                        self.activeboxs.append(box)
                    except Exception as e:
                        print(f"Error launching box in initialize_playback: {e}")

            # Nothing to do
            return False
        except Exception as e:
            print(f"Error in initialize_playback: {e}")
            return False

    # Vide la tracklist sauf la chanson en cours de lecture puis ajoute des uris à la suite
    @util.RateLimited(
        1
    )  # Limite l'execution de la fonction : une fois par seconde (à vérifier)
    def add_tracks_after(self, uris):
        print("ADDING SONGS SILENTLY IN TRACKLIST")
        self.clear_tracklist_except_current_song()
        self._add_resolved(uris)

    def clear_tracklist_except_current_song(self):
        all_tracklist_tracks = self.mopidyHandler.tracklist.get_tl_tracks()
        current_tlid = self.mopidyHandler.playback.get_current_tlid()
        for (tlid, _) in all_tracklist_tracks:
            if tlid != current_tlid:
                self.mopidyHandler.tracklist.remove({"tlid": [tlid]})

    # Pre-roll ads. Neither Radio France nor the BBC marks them: no chapters
    # (psc:/podcast:), no wording in the description, and itunes:duration already
    # includes the ad (measured: announced == actual, to the second). So this can
    # only be a fixed skip — and it is set PER CHANNEL (PodcastChannel.ad_skip_s,
    # edited in the channel view), 0 by default. It was a per-host table (30 s for
    # every radiofrance-podcast.net feed) and that was wrong both ways: some shows
    # of a host carry no pre-roll and lost their first 30 s, others elsewhere have one.
    def ad_skip_ms(self, uri):
        """Milliseconds of pre-roll to skip for the channel of this episode, 0 if
        none is set."""
        if not uri:
            return 0
        try:
            return max(0, int(self.dbHandler.get_channel_ad_skip(uri) or 0)) * 1000
        except Exception:
            return 0

    # Volume boost: the same kind of setting at the other knob. Some sources are
    # mastered quieter than music (a podcast recorded at -20 LUFS beside a track
    # at -9), so a channel or a radio can be set to play N% louder: the mixer is
    # raised when one of its items STARTS and lowered back when it ends. It was a
    # hard-coded +50% for three podcast hosts, raised on start and lowered by
    # x0.67 on a natural end only — a skip, a stop or a pause-then-switch left the
    # room 50% louder, and a boost capped at 100 came back lower than it began.
    def volume_boost_pct(self, uri):
        """How much louder, in %, this item plays: a radio's own setting, or its
        channel's for a spoken item. 0 when none is set."""
        if not uri:
            return 0
        try:
            if self.is_radio_uri(uri):
                return self.dbHandler.get_radio_volume_boost(uri)
            if self._is_spoken_uri(uri):
                return self.dbHandler.get_channel_setting(uri, 'volume_boost_pct')
        except Exception as e:
            print(f"volume_boost_pct: {e}")
        return 0

    def apply_volume_boost(self, tlid, uri):
        """On a track start: hand back any boost still held (an end that never
        reported), then raise the mixer for this one if it asks for it."""
        self.restore_volume_boost()
        pct = self.volume_boost_pct(uri)
        if not pct:
            return
        try:
            base = self.mopidyHandler.mixer.get_volume()
            if base is None:
                return
            target = min(100, int(round(base * (1 + pct / 100))))
            if target == base:
                return
            self.mopidyHandler.mixer.set_volume(target)
            self._volume_boost = {'tlid': tlid, 'base': base, 'set': target}
            print(f"Volume boost +{pct}%: {base} -> {target}")
        except Exception as e:
            print(f"apply_volume_boost: {e}")

    def restore_volume_boost(self, tlid=None):
        """On its end (any end: finished, skipped, stopped): lower the mixer back.
        Untouched meanwhile → exactly the volume it had. Moved by hand during the
        item → the same move kept, in proportion (60 boosted to 90, then turned
        down to 75, comes back at 50), rather than undone."""
        b = self._volume_boost
        if not b or (tlid is not None and b['tlid'] != tlid):
            return
        self._volume_boost = None
        try:
            cur = self.mopidyHandler.mixer.get_volume()
            back = b['base'] if (cur is None or cur == b['set']) \
                else int(round(cur * b['base'] / b['set']))
            self.mopidyHandler.mixer.set_volume(max(0, min(100, back)))
            print(f"Volume boost ended: {cur} -> {back}")
        except Exception as e:
            print(f"restore_volume_boost: {e}")

    def is_radio_uri(self, uri):
        """A live stream: http(s) or tunein, and neither a downloadable episode
        (a bare Radio France mp3 is http too) nor a 'web:' media. Asked of the
        CANONICAL uri — a 'web:' item plays under a signed http url."""
        u = str(uri or '')
        return (u.startswith(('http:', 'https:', 'tunein:'))
                and not self._is_spoken_uri(u) and not webmedia.is_web_uri(u))

    # Radio play limit: the mirror of the pre-roll skip. A stream never ends, so a
    # radio set to N seconds (Track.play_limit_s, edited in its details) is moved
    # on from by o2m once it has PLAYED that long. The check reads Mopidy's own
    # playback position rather than trusting a wall clock, so a pause does not
    # count; and a token per tlid makes a replay of the same entry restart the
    # count instead of running two checks side by side.
    def arm_play_limit(self, tlid, uri):
        if tlid is None or not self.is_radio_uri(uri):
            return
        secs = self.dbHandler.get_play_limit(uri)
        if not secs:
            return
        token = object()
        self._play_limit_tokens[tlid] = token
        print(f"Play limit: {uri} moves on after {secs} s")
        self._play_limit_later(tlid, token, secs * 1000, secs)

    def _play_limit_later(self, tlid, token, limit_ms, delay_s):
        t = threading.Timer(delay_s, self._play_limit_check, args=(tlid, token, limit_ms))
        t.daemon = True
        t.start()

    def _play_limit_check(self, tlid, token, limit_ms):
        if self._play_limit_tokens.get(tlid) is not token:
            return                                   # replayed since: a newer check owns it
        try:
            pb = self.mopidyHandler.playback
            state = pb.get_state()
            if state == 'stopped' or pb.get_current_tlid() != tlid:
                self._play_limit_tokens.pop(tlid, None)
                return
            left = limit_ms - (pb.get_time_position() or 0)
            if left <= 1000 and self.is_filling():
                # Not in the middle of a fill: the next track may be about to go.
                self._play_limit_later(tlid, token, limit_ms, 2)
                return
            if state == 'paused' or left > 1000:
                self._play_limit_later(tlid, token, limit_ms,
                                       30 if state == 'paused' else max(left / 1000, 1))
                return
            self._play_limit_tokens.pop(tlid, None)
            print(f"Play limit reached (tlid {tlid}): next track")
            # o2m moving on is not a skip (see _mark_interrupted).
            self._mark_interrupted()
            pb.next()
        except Exception as e:
            print(f"_play_limit_check: {e}")

    # A Spotify track that fails to load stays PLAYING at 0:00, in silence.
    # gst-plugin-spotify (the Pi's spotifyaudiosrc) sometimes gets a 403 or a
    # 404 from Spotify's CDN ("GStreamer error: Forbidden" / "Resource not
    # found" in Mopidy's log); Mopidy reports nothing else, never moves on,
    # and asking for the same track again plays it. That second ask is what
    # this does: 2 attempts, then the next track.
    START_STALL_S = 8
    START_RETRIES = 2
    def arm_start_watch(self, tlid, played_uri):
        if tlid is None or not str(played_uri or '').startswith('spotify:'):
            return
        prev = self._start_watch.get(tlid)
        restarts = prev[1] if prev else 0
        token = object()
        self._start_watch[tlid] = (token, restarts)
        t = threading.Timer(self.START_STALL_S, self._start_watch_check, args=(tlid, token))
        t.daemon = True
        t.start()

    def _start_watch_check(self, tlid, token):
        entry = self._start_watch.get(tlid)
        if not entry or entry[0] is not token:
            return                                   # restarted since: a newer check owns it
        restarts = entry[1]
        try:
            pb = self.mopidyHandler.playback
            if pb.get_state() != 'playing' or pb.get_current_tlid() != tlid:
                self._start_watch.pop(tlid, None)    # paused, stopped or moved on: not ours
                return
            if (pb.get_time_position() or 0) >= 1000:
                self._start_watch.pop(tlid, None)    # it plays
                return
            self._mark_interrupted()                 # o2m restarting it is not a skip
            if restarts < self.START_RETRIES:
                self._start_watch[tlid] = (token, restarts + 1)
                print(f"tlid {tlid} stuck at 0:00 for {self.START_STALL_S} s: playing it again")
                pb.play(tlid=tlid)
            else:
                self._start_watch.pop(tlid, None)
                print(f"tlid {tlid} still stuck at 0:00 after {restarts} restarts: next track")
                pb.next()
        except Exception as e:
            print(f"_start_watch_check: {e}")
