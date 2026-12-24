"""Putting a box down and lifting it: the lock, cascades, the watchdog."""

import contextlib
import threading
import time

import o2m_core.util as util
from o2m_core import virtualbox as vbox


class ActivationMixin:

    def note_box_include(self, parent, child):
        """Record that `child` is part of `parent`'s cascade, for as long as it is
        active. What the child inherits is resolved on demand, not frozen here: the
        parent's own mood may itself be under a time window that has since turned."""
        try:
            if parent is not None and child is not None and parent.uid != child.uid:
                self._box_parent[child.uid] = parent.uid
        except Exception:
            pass

    def included_box_uids(self):
        """Active boxes that are there because an active cascade included them —
        what the summary counts apart, since putting down one object that
        includes four others is one gesture, not five."""
        return [b.uid for b in list(self.activeboxs or []) if self._parent_box(b) is not None]

    def _parent_box(self, box, _seen=None):
        """The active box that included this one, if any. Guards against a cycle:
        two boxes can perfectly well include each other."""
        try:
            uid = getattr(box, 'uid', None)
            if not uid:
                return None
            _seen = _seen or set()
            if uid in _seen:
                return None
            _seen.add(uid)
            puid = self._box_parent.get(uid)
            if not puid or puid in _seen:
                return None
            for b in (self.activeboxs or []):
                if b.uid == puid:
                    return b
        except Exception:
            pass
        return None

    def box_label(self, uid):
        """Display name of whatever owns a tracklist entry — WITHOUT creating it.

        `get_box_by_uid` opens a box for any uid it does not know, so a display
        path must never call it; and the owner may not be a stored box at all —
        an activated album is a virtual one (see o2m_core/virtualbox.py), and its
        name lives only on the live instance in `activeboxs`."""
        if not uid:
            return ''
        for b in (self.activeboxs or []):
            if getattr(b, 'uid', None) == uid:
                return (getattr(b, 'description', '') or '').strip() or uid
        b = self.dbHandler.find_box_by_uid(uid)
        if b is not None:
            return (getattr(b, 'description', '') or '').strip() or uid
        return vbox.uri_of(uid) or uid

    def _box_chain(self, uid):
        """The box folders of `uid` and of every box that included it, outermost
        first — the folders of its views under Boxes/ (o2m_core/cachelayout.py)."""
        from o2m_core import cachelayout
        chain, seen = [], set()
        while uid and uid not in seen:
            seen.add(uid)
            chain.append(cachelayout.box_folder(self.box_label(uid), uid))
            uid = self._box_parent.get(uid)
        return chain[::-1]

    def _note_membership(self, info):
        """Remember that a box served this item, and from which source: what the
        offline cache's box views list (CacheMembership). Written in the
        background — this runs inside a fill. `mopidy_box` is not a box anyone
        put down, so what it owns is in no view."""
        try:
            from o2m_core import cachelayout
            uid = (info or {}).get('box_id') or ''
            if not uid or uid == 'mopidy_box':
                return
            path = cachelayout.view_path(
                self._box_chain(uid),
                cachelayout.source_label(info.get('library_link'), info.get('option_type'),
                                         info.get('library_display')))
            uri = self.get_spotify_uri(info.get('uri')) or info.get('uri')
            if not path or not uri:
                return
            with self._membership_lock:
                self._membership_q.append((uri, path))
                if self._membership_thread is None:
                    self._membership_thread = threading.Thread(
                        target=self._membership_flusher, daemon=True, name='cache-membership')
                    self._membership_thread.start()
        except Exception as e:
            print(f"_note_membership: {e}")

    def _membership_flusher(self):
        while True:
            time.sleep(20)
            with self._membership_lock:
                batch, self._membership_q = self._membership_q, []
            if batch:
                try:
                    self.dbHandler.record_cache_membership(batch)
                except Exception as e:
                    print(f"record_cache_membership: {e}")

    def box_action(self, box, max_results=None):
        if self.configO2M["discover"] == "true":
            try: 
                self.active_boxs_changed()
            except Exception as val_e: 
                print(f"Erreur : {val_e}")
                self.spotifyHandler.init_token_sp() #pb of expired token to resolve...
                #self.active_boxs_changed()
        else:
            try: 
                self.one_box_changed(box, max_results=max_results)
            except Exception as val_e: 
                print(f"Erreur : {val_e}")
                self.spotifyHandler.init_token_sp() #pb of expired token to resolve...
                #self.one_box_changed(box)

    @contextlib.contextmanager
    def _deferred_replacements(self):
        """Within a box fill, let add_tracks QUEUE its recommendation replacements
        instead of doing them. When the fill body ends, playback starts, then the
        replacements run — the room hears music ~10 s sooner, and the replacements
        never touch the track playing or one already played. Reentrant: a cascade's
        child fill joins the outermost one's list. Playback is started here, so the
        caller must hold the dials (filling()) until this block ends."""
        outer = self._replace_jobs is None
        if outer:
            self._replace_jobs = []
            self._replace_owner = threading.get_ident()
        try:
            yield
            if outer:
                try:
                    if self.mopidyHandler.tracklist.get_length() > 0:
                        self.play_or_resume()
                except Exception as e:
                    print(f"deferred replacements: could not start playback: {e}")
                self._run_replace_jobs(self._replace_jobs)
        finally:
            if outer:
                self._replace_jobs = None
                self._replace_owner = None

    def _defer_replacements_here(self):
        return self._replace_jobs is not None and self._replace_owner == threading.get_ident()

    def _run_replace_jobs(self, jobs):
        """Do the queued recommendation replacements. A target is skipped when it
        is gone, or when it is the track playing or one before it (checked again
        after the recommendation is computed, which takes a second or more)."""
        enrich = []
        tl = self.mopidyHandler.tracklist
        if jobs:
            self.progress.step('Recommendations', sum(len(range(1, len(j['tracks']), j['window'])) for j in jobs))
        for job in jobs:
            tracks, step = job['tracks'], job['window']
            for i in range(1, len(tracks), step):
                tlid, uri = tracks[i]
                if "spotify:track" not in uri:
                    continue
                try:
                    def _replaceable():
                        idx = tl.index(tlid=tlid)
                        cur = tl.index()
                        if idx is None or (cur is not None and idx <= cur):
                            return None
                        # Still loading: Mopidy has no current track yet, so the
                        # check above cannot see the track about to play.
                        if cur is None and tlid == self._play_pending_tlid():
                            return None
                        return idx
                    if _replaceable() is None:
                        continue
                    uris = self.get_track_recommandation(uri, job['dl'], 1, job['library_link'])
                    if not uris:
                        continue
                    index = _replaceable()  # playback may have moved meanwhile
                    if index is None:
                        print(f"Replacement of {uri} skipped: playback reached it")
                        continue
                    added = self._add_resolved(uris, at_position=index)
                    if not added:
                        continue
                    if not tl.remove({'tlid': [tlid]}):
                        print(f"Error when Replacing at index {index} uri {uri} by uri {uris[0]}")
                        continue
                    print(f"Replacing at index {index} uri {uri} by uri {uris[0]}")
                    self.progress.kept(1, count=False)
                    new = added[0]
                    self._track_info.pop(tlid, None)
                    self._track_info[new.tlid] = {
                        'uri': new.track.uri, 'option_type': 'new',
                        'library_link': job['library_link'], 'library_display': 'Reco',
                        'box_id': job['box_uid'],
                    }
                    self._note_membership(self._track_info[new.tlid])
                    if self.dbHandler.stat_exists(new.track.uri):
                        stat = self.dbHandler.get_stat_by_uri(new.track.uri)
                    else:
                        stat = self.dbHandler.create_stat(new.track.uri)
                    if stat is not None:
                        if not getattr(stat, 'option_type', None):
                            stat.option_type = 'new'
                        stat.in_library = 'Reco'
                        stat.save()
                        if (getattr(stat, 'mood_edited_at', None) is None
                                and (stat.mood is None or stat.mood == '_' or stat.energy is None)):
                            enrich.append((new.track, new.track.uri))
                except Exception as e:
                    print(f"Erreur (deferred replacement of {uri}): {e}")
        self._enrich_tracks_preemptive(enrich)

    @contextlib.contextmanager
    def _box_ops_lock(self):
        """Reentrant, exception-safe mutex around box add/remove/reload. Bounded acquire so a
        wedged op can't block everything for ever — the old self.queue polling waited up to
        120s and, worse, never released on exception (a failed load left it stuck, so the next
        remove hung the full 120s). Waiters queue in arrival order; the bound
        (`_box_lock_timeout`) is only a safety net, past which we proceed without the lock."""
        acquired = self._box_lock.acquire(timeout=self._box_lock_timeout)
        if not acquired:
            print(f"box lock: NOT ACQUIRED within {self._box_lock_timeout}s — a box op is wedged; "
                  f"proceeding anyway ({self._box_lock.waiting()} still queued)")
        try:
            yield
        finally:
            if acquired:
                self._box_lock.release()

    @contextlib.contextmanager
    def filling(self):
        """Mark a fill (or a removal) as running for the time of the block.
        Counted, since fills from different callers overlap."""
        with self._fills_mutex:
            self._fills += 1
        self.progress.begin()
        try:
            yield
        finally:
            self.progress.end()
            with self._fills_mutex:
                self._fills -= 1

    def is_filling(self):
        return self._fills > 0

    @contextlib.contextmanager
    def trigger(self, key, quiet=1.0):
        """Run a TOGGLE trigger once. Yields False — do nothing — when the same
        key is still in flight, or finished less than `quiet` seconds ago.

        A toggle is the one request that is not idempotent: an IR key held down
        repeats every ~100ms and a tag can be read twice, and the second copy of
        "toggle" undoes the first — a box on, then off again mid-fill. Explicit
        add/remove needs no guard; they say the state they want."""
        now = time.monotonic()
        with self._fills_mutex:
            last = self._triggers.get(key)
            busy = last is not None and (last == float('inf') or now - last < quiet)
            if not busy:
                self._triggers[key] = float('inf')    # in flight
                if len(self._triggers) > 256:         # forget long-finished keys
                    self._triggers = {k: t for k, t in self._triggers.items()
                                      if t == float('inf') or now - t < quiet}
        if busy:
            print(f"trigger {key}: repeat ignored")
            yield False
            return
        try:
            yield True
        finally:
            with self._fills_mutex:
                self._triggers[key] = time.monotonic()

    def box_action_remove(self,box,removedBox):
        # A box that is no longer active can neither inherit nor be inherited from.
        try:
            uid = getattr(removedBox, 'uid', None)
            if uid:
                self._box_parent.pop(uid, None)
                self._box_share.pop(uid, None)
                self._cascade_owned.discard(uid)
                for k, v in list(self._box_parent.items()):
                    if v == uid:
                        self._box_parent.pop(k, None)
                        self._box_share.pop(k, None)
        except Exception:
            pass
        with self._box_ops_lock():
            if len(self.activeboxs) == 0:
                    self.starting_mode(clear=True)
                    # print('Stopping music')
                    '''self.update_stat_track(
                        self.mopidyHandler.playback.get_current_track(),
                        self.mopidyHandler.playback.get_time_position()
                    )'''
            else:
                try:
                    old_order = [t.tlid for t in (self.mopidyHandler.tracklist.get_tl_tracks() or [])]
                except Exception:
                    old_order = []
                # Collect all tlids owned by this box from _track_info
                box_tlids = [t for t, info in self._track_info.items() if info.get('box_id') == removedBox.uid]
                if box_tlids:
                    current_tlid = self.mopidyHandler.playback.get_current_tlid()
                    last_tlindex = self.mopidyHandler.tracklist.index()
                    # Nothing by default: defaulting to current_tlid replayed the
                    # very track just removed when nothing of another box followed.
                    next_tlid = None

                    if current_tlid in box_tlids:
                        # o2m is cutting this track short, not the listener: the
                        # 'ended' event the stop() below emits must not count as a
                        # skip. It used to count TWICE — an explicit stat write here,
                        # then the event — and skips feed the trash thresholds.
                        self._mark_interrupted()
                        self.mopidyHandler.playback.stop()

                        current_tracks = self.mopidyHandler.tracklist.get_tl_tracks()
                        current_tlids = [sub.tlid for sub in current_tracks]
                        for i in current_tlids[last_tlindex:]:
                            if i not in box_tlids:
                                next_tlid = i
                                break

                    self.mopidyHandler.tracklist.remove({"tlid": box_tlids})
                    for t in box_tlids:
                        self._track_info.pop(t, None)

                    if current_tlid in box_tlids and next_tlid is not None:
                        self.mopidyHandler.playback.play(tlid=next_tlid)
                else:
                    print("no tracks registered for removed box")
                self._stop_if_playing_outside_tracklist(old_order)

    def _stop_if_playing_outside_tracklist(self, old_order=()):
        """Mopidy keeps playing a track removed from the tracklist. The removal
        above stops it when it sees the track is the box's — but it reads the
        current track once, and a removal racing a play() it has just issued (two
        boxes switched off in the same second) reads the one before: the tracklist
        came out empty with a track still playing, which nothing in the interface
        could stop any more. So check after the fact: still playing something the
        tracklist no longer holds -> the track that now stands where it stood
        (old_order: the tracklist before the removal), or stop past the end."""
        try:
            if self.mopidyHandler.playback.get_state() == 'stopped':
                return
            current = self.mopidyHandler.playback.get_current_tlid()
            if current is None:
                return
            tlids = [t.tlid for t in (self.mopidyHandler.tracklist.get_tl_tracks() or [])]
            if current in tlids:
                return
            old = list(old_order or [])
            kept = set(tlids)
            pos = (sum(1 for t in old[:old.index(current)] if t in kept)
                   if current in old else len(tlids))
            nxt = tlids[pos] if pos < len(tlids) else None
            self._mark_interrupted()
            self.mopidyHandler.playback.stop()
            if nxt is not None:
                self.mopidyHandler.playback.play(tlid=nxt)
            print(f"tlid {current} played outside the tracklist: "
                  f"{'moved on to tlid %s' % nxt if nxt is not None else 'stopped'}")
        except Exception as e:
            print(f"_stop_if_playing_outside_tracklist: {e}")

    def stop_orphan_playback(self, tlid):
        """A track can START after o2m removed it. A removal plays the next track
        of another box, the following removal stops and clears — and Mopidy's
        play() is asynchronous enough that the track still comes up a second
        after the clear, outside any tracklist (ALL off on the Pi, 2026-10-18:
        "The Fifth Man" played to its end, then a reco was chained onto it under
        mopidy_box, then another, with every box off). Called on
        track_playback_started; True when it stopped the track."""
        try:
            if self.mopidyHandler.playback.get_current_tlid() != tlid:
                return False   # a late event: something else plays by now
            if self.mopidyHandler.tracklist.index(tlid=tlid) is not None:
                return False
            self._mark_interrupted()
            self.mopidyHandler.playback.stop()
            print(f"tlid {tlid} started outside the tracklist: stopped")
            return True
        except Exception as e:
            print(f"stop_orphan_playback: {e}")
            return False

    def deactivate_box(self, box):
        """Take a box out of activeboxs and remove its tracks — or neither.

        box_action_remove must run AFTER the box has left the list (with none
        left it clears the tracklist instead of picking tracks out), so the two
        steps cannot simply be swapped. What must not happen is the state
        between them: a box forgotten while its tracks are still queued, owned by
        a uid no deactivation will ever name again. So a failed removal puts the
        box back, and the caller's error describes a box that is still active —
        which is true, and can be retried."""
        # Read before box_action_remove, which forgets the lineage.
        children = [b for b in self.activeboxs
                    if self._box_parent.get(b.uid) == box.uid and b.uid in self._cascade_owned]
        self.activeboxs.remove(box)
        try:
            self.box_action_remove(box, box)
        except Exception:
            if box not in self.activeboxs:
                self.activeboxs.append(box)
            raise
        # A cascade is one object: switching it off switches off the boxes it
        # switched on (and theirs). It used to leave them playing — "Auto music"
        # off kept its two included boxes and their 20 tracks. A box that was
        # already on when the cascade included it was put down on its own, and
        # stays.
        for child in children:
            if child in self.activeboxs:
                try:
                    self.deactivate_box(child)
                except Exception as e:
                    print(f"deactivate_box: included box {child.uid}: {e}")

    """
    Daemon function called when change in active boxes
    """

    def active_boxs_changed(self):
        seeds_genres = []
        seeds_artists = []
        seeds_tracks = []
        # local_uris = []
        for box in self.activeboxs:
            if "genre:" in box.data:
                seeds_genres += self.parse_box_data(box.data)
            elif "spotify:artist:" in box.data:
                seeds_artists += self.parse_box_data(box.data)
            elif "spotify:album:" in box.data:
                print(
                    "spotify album not ready yet : need to get all tracks of album or playlist then feed the seed"
                )
            # else:
            # si le box non compatible -> récupérer les utis et les ajouter à local_uris

        if len(seeds_artists) > 0 or len(seeds_genres) > 0 or len(seeds_tracks) > 0:
            tracks_uris = self.spotifyHandler.get_recommendations(
                seeds_genres, seeds_artists, limit=self.max_results, discover_level=self.discover_level
            )
            self.add_tracks_after(
                tracks_uris
            )  # ajouter les local_uris (merge des deux listes d'uris)
        else:
            # TODO : Aucune carte compatible pour la reco : Decider du comportement
            print("Carte non compatible avec la recommandation spotify!")

    def parse_box_data(self, data):
        data_string = data.split(":")[-1]
        return data_string.split(",")

    """
    Function called when a new box is detected and operating in remote control mode
     A box -> an action -> a set of content:
         Recommendations:
             - Genres: Recommendation on the genre(s) included in the box
             - Artists: Recommendation on the artist(s) ...
         m3u: Hybrid playlist parsing
         spotify:
             - artist: Top tracks or all tracks of the artist
             - scrapbook
             - track
         local :
             - artist
             - scrapbook
             - track
         podcast:
             - show
             - channel / album
    """

#O2M CORE / TRACKLIST INIT 
    def one_box_changed(self, box, max_results=None):

        #print(f"\nNew box added: {box}")
        if (box.uid != self.last_box_uid):  # If different from last box added - for NFC mode only
            with self._box_ops_lock(), self._deferred_replacements(), self._ordering_batch(), self.progress.nesting():
                uri = "box:"+box.uid
                self.update_stat_raw(uri)

                # Variables
                if max_results is None and self._parent_box(box) is not None:
                    # A cascade's child rebuilt on its own (a mood change) keeps the
                    # share its parent gave it, or it would come back at full quota.
                    max_results = self._box_share.get(box.uid)
                if max_results is None:
                    max_results = self.max_results
                    if box.option_max_results: max_results = box.option_max_results
                elif box.option_max_results:
                    # A caller-supplied budget (meta_fill's per-box share) used to bypass
                    # the box's own Max results entirely, so the editor field had no
                    # effect in auto mode. Honour it as a ceiling on the share.
                    max_results = min(max_results, box.option_max_results)
                    #print (f"Max results : {max_results}")
                
                self.progress.enter_box(self.box_label(box.uid) or getattr(box, 'description', ''), max_results)
                prev_tl_length = self.mopidyHandler.tracklist.get_length()
                # plan_out: tracklistappend_box no longer adds anything itself on
                # this path. The four patterns that used to add inline now
                # describe what to add, and we apply it here — each with its own
                # library_link and bypass_remove_filter, which a flat uri list
                # cannot carry. directly_added below still measures the tracklist
                # delta, so it accounts for these exactly as before.
                plan = []
                tracklist_uris = self.tracklistappend_box(box, max_results, plan_out=plan)
                self.apply_fill_plan(box, plan)
                #Flatten
                tracklist_uris = list(util.flatten_list(tracklist_uris))
                #Remove '' items
                tracklist_uris = list(filter(('').__ne__, tracklist_uris))
                #Shorten following lenght0
                lenght0 = len(tracklist_uris)
                tracklist_uris = tracklist_uris[:lenght0]
                #print(f"\nLenght {len(tracklist_uris)} & tracklist_uris: {tracklist_uris}")

                #Let's go to play — account for tracks already directly added in tracklistappend_box
                if len(tracklist_uris)>0:
                    directly_added = self.mopidyHandler.tracklist.get_length() - prev_tl_length
                    remaining = max(0, max_results - directly_added)
                    if remaining > 0:
                        self.progress.step('Adding to the queue', min(remaining, lenght0))
                        self.add_tracks(box, tracklist_uris, remaining)

                #Shuffle if new tracks were added — regardless of direct vs. indirect add in tracklistappend_box
                current_tl_length = self.mopidyHandler.tracklist.get_length()
                wants = (((self.shuffle == "true" and box.option_sort != "desc" and box.option_sort != "asc") or box.option_sort == "shuffle" or box.option_sort == "smart")
                         and (current_tl_length > prev_tl_length))
                if self._order_nested():
                    # A cascade's child or an actuator's source: the outermost
                    # fill reorders once and sets the lead after it.
                    if wants:
                        self._order_pending = True
                else:
                    self._flush_order(force=wants)
                    if current_tl_length > prev_tl_length:
                        self.lead_unfinished([box])

        # Next option
        else:
            print(f"Box : {box.uid} & last_box_uid : {self.last_box_uid}")
            self.launch_next()  # Le box détecté est aussi le dernier détecté donc on passe à la chanson suivante
            return

        if self.mopidyHandler.tracklist.get_length() > 0:
            self.play_or_resume()

    def quicklaunch_auto(self,max_results=1,discover_level=5,box=None):
        window = int(round(discover_level / 2))
        if box == None:
            box = self.dbHandler.get_box_by_option_type('new_mopidy')
        #Common tracks :launch quickly auto with one track
        go = self.add_tracks(box, self.get_common_tracks(self.stats_hour(),window,max_results), max_results, "library","o2m:history")
        #go += self.add_tracks(box, self.lastinfos(box,max_results), 1, "info","o2m:info")
        if go > 0:
            self.play_or_resume()

#MOPIDY LIVE CONTROL
    def reload_active_boxes(self):
        """Rebuild the tracklist by re-running box_action on EVERY active box.
        In discover mode a single call rebuilds from all active boxes at once;
        otherwise each box is refilled in turn. Used by starting_mode(start=True);
        a live mood change (apply_mood_settings) rebuilds the music boxes only.
        Locked (reentrant): `self._reload_seen` is shared instance state reset to
        None in a finally at the end of the method — two overlapping calls (e.g.
        two /api/mood POSTs firing close together, both reaching
        apply_mood_settings) raced on it: one call's finally could null it out
        while the other was still mid-loop, crashing with 'argument of type
        NoneType is not iterable'. The lock serializes the whole method, matching
        the pattern already used for box_action/meta_fill/meta_remove."""
        with self._box_ops_lock():
            if not self.activeboxs:
                return
            if ("discover" in self.configO2M and self.configO2M["discover"] == "true"):
                self.box_action(self.activeboxs[0])
            else:
                # Dedup active boxes by uid (cascade `box:` includes can append duplicates).
                seen_uids = set()
                unique = []
                for b in list(self.activeboxs):
                    if b.uid not in seen_uids:
                        seen_uids.add(b.uid)
                        unique.append(b)
                self.activeboxs = unique
                # Boxes included by a cascade (box:<uid>) are loaded by their parent — don't also
                # reload them directly (that double-loaded them → 120 instead of 60).
                included = set()
                for b in unique:
                    for line in (b.data or '').split('\n'):
                        line = line.strip()
                        if line.startswith('box:'):
                            included.add(line.split(':', 1)[1].strip())
                # Reset the NFC "same tag = next song" guard so every box actually reloads, and
                # track boxes loaded this cycle so a cascade child isn't loaded twice.
                self.last_box_uid = None
                self._reload_seen = set()
                try:
                    for b in unique:
                        if b.uid in included or b.uid in self._reload_seen:
                            continue  # loaded via its parent's cascade
                        self._reload_seen.add(b.uid)
                        try:
                            self.box_action(b)
                        except Exception as e:
                            print(f"reload_active_boxes error: {e}")
                finally:
                    self._reload_seen = None

    def check_active_boxes_health(self):
        """Transitional watchdog (2026-07-20 incident): o2m's `activeboxs` lives in
        process memory and survives a mopidy restart, but mopidy's tracklist does
        not (no persisted state) — so an independent mopidy restart leaves boxes
        marked active in the UI with an empty tracklist and no playback, looking
        stuck. If active boxes exist but the tracklist is empty, auto-refill by
        replaying reload_active_boxes(). The cooldown only gates the REFILL
        attempt (15s) — the cheap emptiness check itself always runs, so a
        healthy poll never suppresses the next, actually-empty one."""
        # mopidy_box is bookkeeping, not something put down: it has nothing to
        # reload, and alone it made this fire every 20 s for ever after ALL off.
        if not any(b.uid != 'mopidy_box' for b in self.activeboxs):
            return
        # A fill in progress is an empty tracklist with an active box by
        # definition: its first box is in activeboxs before its first track lands.
        # Reloading then would queue behind it and add the same boxes twice.
        if self.is_filling():
            return
        try:
            length = self.mopidyHandler.tracklist.get_length()
        except Exception:
            return
        if length:
            self._health_empty = None
            return
        now = time.time()
        if now - self._health_check_last < 15:
            return   # a refill was already attempted recently; don't hammer mopidy
        # Boxes that a refill left empty have nothing to play (a bulletin already
        # heard): asked again after 10 min, not at every poll.
        uids = frozenset(b.uid for b in self.activeboxs)
        if self._health_empty == uids and now - self._health_check_last < 600:
            return
        self._health_check_last = now
        print(f"check_active_boxes_health: {len(self.activeboxs)} active box(es) but empty "
              f"tracklist (mopidy restarted independently?) — auto-refilling")
        try:
            with self.filling():
                self.reload_active_boxes()
            if not self.mopidyHandler.tracklist.get_length():
                self._health_empty = uids
        except Exception as e:
            print(f"check_active_boxes_health: reload error: {e}")
