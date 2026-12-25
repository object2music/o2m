"""Filling the tracklist: a box's lines, the AUTO mix, what add_tracks lets through."""

import contextlib
import datetime
import random
import re
import threading
import time

import o2m_core.util as util
from o2m_core import (
    boxbudget, boxdirectives as bdir, episodeid, origin, radiofrance as rf, webmedia,
)
from o2m_core.fillprogress import line_label
from o2m_core.o2mmodels import Playlist
from o2m_core.opentags import Unavailable


class FillMixin:

#TRACKLIST FILL / ADD
    # Adding tracks to tracklist and associate them to active_box infos
    def add_tracks(self, active_box, uris, max_results=15, force_option_type=None, library_link='', bypass_remove_filter=False):
        #Set variables
        option_type = active_box.option_type
        if force_option_type != None: 
            option_type=force_option_type
        # 'radio' says what the BOX is (the Radio actuator's), not a track's
        # lifecycle: what a radio box plays is filed as before the type existed,
        # when such boxes were typed library.
        if option_type == 'radio':
            option_type = 'library'
        length = 0

        # Compute a default library_link when not provided to ensure robust tracking
        try:
            if (not library_link or library_link == '') and active_box is not None:
                # If favorites box and user has Spotify, mark favorites
                if getattr(active_box, 'option_type', '') == 'favorites' and getattr(self, 'username', None) is not None:
                    library_link = 'o2m:favorites'
                else:
                    # Try to extract a playlist URI from the box data (first spotify:playlist found)
                    lib_box = self.get_spotify_playlist_from_box(active_box)
                    if lib_box:
                        library_link = lib_box

                # If still empty, try to derive a meaningful link from box data
                if (not library_link or library_link == '') and getattr(active_box, 'data', None):
                    try:
                        for line in str(active_box.data).split("\n"):
                            line = line.replace("\r", "").strip()
                            if not line or line.startswith('#'):
                                continue
                            # Prefer concrete spotify:* identifiers when present
                            if line.startswith('spotify:playlist:') or line.startswith('spotify:album:') or line.startswith('spotify:artist:'):
                                library_link = line
                                break
                            # Fallback to any spotify:/o2m:/tag: link-like value — a
                            # tag is what an activated tag box holds, and it is the
                            # only name its tracks' Source line can give.
                            if line.startswith(('spotify:', 'o2m:', 'tag:')):
                                library_link = line
                                break
                    except Exception:
                        pass
        except Exception as e:
            print(f"Error computing default library_link: {e}")

        if isinstance(uris, list) and max_results > 0:
            if len(uris) > 0:
                #Inits
                uris = util.flatten_list(uris)
                #uris = self.flatten(uris)
                if None in uris: uris.remove(None)
                if "None" in uris: uris.remove("None")
                # Ensure URIs is a list of non-empty strings; filter out blanks
                if isinstance(uris, str):
                    uris = [uris]
                try:
                    uris = [u for u in uris if isinstance(u, str) and u.strip() != ""]
                except Exception:
                    pass
                if not isinstance(uris, list):
                    print("Warning: URIs is not a list after normalization; skipping add_tracks")
                    return 0
                if len(uris) == 0:
                    print("Warning: No valid URIs to add (after filtering); skipping add_tracks")
                    return 0

                # A spoken item still to come is not queued a second time, whichever
                # box or feed brings it (episodeid.item_key). Before the cap, so the
                # place goes to the next one.
                if any(episodeid.item_key(u) for u in uris):
                    _before = len(uris)
                    uris = episodeid.not_queued(uris, self._upcoming_uris())
                    if len(uris) < _before:
                        print(f"add_tracks: {_before - len(uris)} spoken item(s) already queued")
                    if not uris:
                        return 0

                # Enforce the budget. max_results was only ever used as a `> 0` guard
                # here, so the whole list was added whatever the caller asked for:
                # every caller passes a computed budget (meta_fill's per-box share,
                # `remaining` in one_box_changed, the auto mix's base_counts) and a
                # source that returns more than its share — a long YouTube playlist,
                # a full podcast feed — silently blew past it. That is how a 30-track
                # podcast actuator ended up queueing 142.
                if len(uris) > max_results:
                    print(f"add_tracks: capping {len(uris)} uris to max_results={max_results}")
                    uris = uris[:max_results]

                prev_length = self.mopidyHandler.tracklist.get_length()
                if self.mopidyHandler.tracklist.index():
                    current_index = self.mopidyHandler.tracklist.index()
                else: 
                    current_index = 0 
                
                #Adding tracks trought mopidy handler
                tltracks_added = self._add_resolved(uris)
                length = len(tltracks_added)
                print (f"Lenght added {len(tltracks_added)}")

                if len(tltracks_added)>0:
                    uris_rem = []

                    #****DISLIKED***
                    # Asked on what Mopidy actually ADDED, not on what it was asked
                    # for, and that is the whole reason this is here rather than in
                    # front of the call: a line naming an album or an artist hands
                    # over ONE uri and comes back as fifteen tracks, so a rejected
                    # track inside it is visible nowhere else. This is also the only
                    # guard for the box patterns that do not go through the samplers
                    # (now:library, o2m:favorites, spotify:library, newrecent…, which
                    # append their uris straight to the fill) — _selection_pool covers
                    # the AUTO mix and the smart expansion, and nothing else.
                    # Canonical uri to ask, played uri to remove: the tracklist is
                    # keyed on what Mopidy was handed.
                    _canon_added = {t.track.uri: self.get_spotify_uri(t.track.uri)
                                    for t in tltracks_added}
                    _rejected = self.dbHandler.disliked_uris(set(_canon_added.values()))
                    if _rejected:
                        uris_rem += [played for played, canon in _canon_added.items()
                                     if canon in _rejected]
                        print(f"add_tracks: dropping {len(_rejected)} disliked track(s)")

                    #****REMOVE***
                    # Exclude tracks already read when option is new
                    # bypass_remove_filter=True skips this for pre-filtered sources (newrecent, newnotcompleted)
                    if option_type == 'new' and not bypass_remove_filter:
                        for t in tltracks_added:
                            # Mopidy hands back the uri it was GIVEN, which _resolve_uris
                            # may have substituted (a downloaded Spotify file, an 'web:'
                            # media's signed url). Ask the database under the canonical
                            # one — but keep removing by the played uri, since that is
                            # what the tracklist is keyed on.
                            _canon = self.get_spotify_uri(t.track.uri)
                            if self.dbHandler.stat_exists(_canon):
                                stat = self.dbHandler.get_stat_by_uri(_canon)
                                if self._not_new_anymore(stat):
                                    uris_rem.append(t.track.uri)
                            #Removing double tracks in trackslit
                            #if t.track.uri in self.mopidyHandler.tracklist.get_tracks().uri:uris_rem.append(t.track.uri)

                    else:
                        #Removing trash and hidden : too long
                        for t in tltracks_added:
                            #Option_type fixing (to be improved)
                            if self.fix_stats==True:
                                # uri_override, for the same reason: without it this
                                # OPENS a Track row keyed on the substituted uri —
                                # measured, 15 rows on signed CDN addresses that stop
                                # meaning anything within hours, one per track served.
                                self.update_stat_track(t.track, 0, option_type, '', True,
                                                       uri_override=self.get_spotify_uri(t.track.uri))
                            
                            '''if self.dbHandler.stat_exists(t.track.uri):
                                stat = self.dbHandler.get_stat_by_uri(t.track.uri)
                                if (stat.option_type == 'trash' or stat.option_type == 'hidden'):
                                    uris_rem.append(t.track.uri)'''

                            #print (self.mopidyHandler.tracklist.get_tracks())
                            #Removing double tracks in trackslit
                            #if t.track.uri in self.mopidyHandler.tracklist.get_tracks().uri:uris_rem.append(t.track.uri)

                    if len(uris_rem)>0:
                        print (f"Removing {len(uris_rem)} track(s) just added (already read, or disliked)")
                        self.mopidyHandler.tracklist.remove({"uri": uris_rem})

                    #***SLICE***
                    new_length = self.mopidyHandler.tracklist.get_length()
                    #print(f"Length {new_length}")

                    # Shuffle new tracks if necessary : global shuffle or box option : now in card 
                    if (self.shuffle == "true" and active_box.option_sort != "desc" and active_box.option_sort != "asc") or active_box.option_sort == "shuffle" or active_box.option_sort == "smart":
                        if new_length > prev_length:
                            print(f"Shuffling")
                            self.smart_shuffle_tracklist(prev_length, new_length)
                    
                    #if (active_box.option_sort == "asc") :
                    #    self.mopidyHandler.tracklist.slice

                    # Slice added tracks to max_results
                    if (new_length - prev_length) > max_results:
                        slice1 = self.mopidyHandler.tracklist.slice(prev_length + max_results, new_length)
                        self.mopidyHandler.tracklist.remove(
                            {"tlid": [x.tlid for x in slice1]}
                        )  # to be optimized ?

                    # Update Box Values : Tldis and Uris
                    new_length = self.mopidyHandler.tracklist.get_length()
                    slice2 = self.mopidyHandler.tracklist.slice(prev_length, new_length)
                    #print(f"Adding {new_length - prev_length} tracks")
                    self.progress.kept(len(slice2))

                    #***REPLACE AND DISCOVER IF OPTION ON***
                    #Calculate init values
                    discover_level = self.calculate_discover_level(track_uri='',push_discover_level=None)
                    #if discover_level < 10: new_type ='new' else: new_type = 'new_mopidy' #If max discover level, infinite loop of recommandations
                    window_replace = (10 - discover_level)+1
                    replaced_tlids = set()  # Track which tlids were replaced

                    #Exclude if DL is on extreme values which has special behaviours and other cases
                    # 'new' excluded: the new context must play unheard tracks, not recommendations.
                    # podcast/info excluded: they are spoken content — never inject music recos there.
                    _replace_wanted = (discover_level > 0 and discover_level < 10 and self.option_add_reco_after_track and window_replace < len(slice2) and option_type not in ['hidden','trash','new','podcast','info'])
                    if _replace_wanted and self._defer_replacements_here():
                        # Done after playback starts — see _deferred_replacements.
                        self._replace_jobs.append({
                            'tracks': [(t.tlid, t.track.uri) for t in slice2],
                            'window': window_replace, 'dl': discover_level,
                            'library_link': library_link, 'box_uid': active_box.uid,
                        })
                    elif _replace_wanted:
                        try:
                            #TODO check library_link
                            for i in range(1, len(slice2), window_replace):
                                #print (f"i : {i}")
                                tlid = slice2[i].tlid
                                uri = slice2[i].track.uri
                                if "spotify:track" in uri:
                                    uris = self.get_track_recommandation(uri,discover_level,1,library_link)

                                    if len(uris) > 0 :
                                        index = self.mopidyHandler.tracklist.index(tlid=tlid)
                                        slice3 = self._add_resolved(uris, at_position=index)
                                        if slice3:
                                            slice4 = self.mopidyHandler.tracklist.remove({'tlid': [tlid]})
                                            if slice4: 
                                                print (f"Replacing at index {index} uri {uri} by uri {uris[0]}")
                                                replaced_tlids.add(slice3[0].tlid)  # Track the new tlid
                                            else: 
                                                print (f"Error when Replacing at index {index} uri {uri} by uri {uris[0]}")

                            #update values if replacements
                            new_length = self.mopidyHandler.tracklist.get_length()
                            slice2 = self.mopidyHandler.tracklist.slice(prev_length, new_length)
                        except Exception as val_e: 
                            print(f"Erreur : {val_e}")

                    #***UPDATE VALUES***
                    # Register each added track in the central _track_info dict
                    option_types_list = ['new' if x.tlid in replaced_tlids else option_type for x in slice2]
                    _enrich_items = []  # feature-less tracks to enrich preemptively (async)
                    for tl_track, track_option_type in zip(slice2, option_types_list):
                        track_uri = tl_track.track.uri
                        if tl_track.tlid in replaced_tlids:
                            library_display = 'Reco'
                        else:
                            try:
                                hinted = self._source_hint.pop(
                                    (active_box.uid, self.get_spotify_uri(track_uri)), None)
                                effective_link = hinted or self.get_library_link_for_track(
                                    track_uri, library_link, mopidy_track=tl_track.track)
                                library_display = self.get_library_display(effective_link) if effective_link else ''
                            except Exception:
                                library_display = ''
                        self._track_info[tl_track.tlid] = {
                            'uri':             track_uri,
                            'option_type':     track_option_type,
                            'library_link':    library_link,
                            'library_display': library_display,
                            'box_id':          active_box.uid,
                            'auto':            origin.in_auto_mix(),
                            'queued_at':       datetime.datetime.utcnow(),
                        }
                        self._note_membership(self._track_info[tl_track.tlid])
                        # The row is the CANONICAL uri's: Mopidy hands back what it was
                        # given, a signed CDN url for a `web:` item or a file:// for a
                        # download. Asked under that, the row was created on an address
                        # that is dead by evening — or refused outright, a signed
                        # Dailymotion url being longer than the column (1406, seen
                        # 2026-12-02 on six items of one fill).
                        stat_uri = self.get_spotify_uri(track_uri) or track_uri
                        try:
                            if self.dbHandler.stat_exists(stat_uri):
                                stat = self.dbHandler.get_stat_by_uri(stat_uri)
                            else:
                                stat = self.dbHandler.create_stat(stat_uri)

                            # Queue feature-less, unlocked tracks for preemptive enrichment.
                            if (stat is not None and getattr(stat, 'mood_edited_at', None) is None
                                    and (stat.mood is None or stat.mood == '_' or stat.energy is None
                                         or (stat.sound_at is None and stat_uri.startswith('spotify:track:')))):
                                _enrich_items.append((tl_track.track, stat_uri))

                            # Spoken content: fill what makes an episode readable in the
                            # panel — title, publication date and the channel it belongs
                            # to. Done HERE because this is where the row is created; the
                            # earlier attempt ran before that and updated nothing. Episodes
                            # reaching the tracklist outside the catalogue warmup (a news
                            # flash from 'infos:library', a resumed item) had no metadata
                            # at all as a result.
                            if self._is_spoken_uri(stat_uri):
                                try:
                                    self._fill_spoken_meta(stat, tl_track.track, stat_uri)
                                except Exception as e:
                                    print(f"spoken meta ({stat_uri}): {e}")

                            if (not getattr(stat, 'option_type', None)) and track_option_type:
                                # Spoken content never takes a music lifecycle — the
                                # rule update_stat_track applies at the end of a play,
                                # applied here too: a video drawn from a 'new' box was
                                # filed 'new' until it was played, and sat in the
                                # music news bucket meanwhile.
                                if self._is_spoken_uri(stat_uri) and track_option_type in (
                                        'new', 'new_mopidy', 'library', 'favorites', 'incoming', 'normal'):
                                    track_option_type = self._spoken_type_for_uri(
                                        stat_uri, getattr(tl_track.track, 'length', None))
                                stat.option_type = track_option_type

                            if library_display:
                                stat.in_library = library_display

                            stat.save()
                        except Exception as e:
                            print(f"Error saving stats for {stat_uri}: {e}")

                    # Preemptive mood enrichment for the just-added feature-less tracks
                    # (one background worker, sequential in play order, rate-limit aware).
                    self._enrich_tracks_preemptive(_enrich_items)

                    # Shuffle complete computed tracklist if more than two boxs —
                    # UNLESS this box asked for an order. 'asc'/'desc' is the one
                    # explicit statement a box makes about sequence, and a second
                    # active box (mopidy_box joins the list on its own as soon as
                    # a track plays) silently overrode it. one_box_changed's own
                    # shuffle already excludes the two; this one had drifted from
                    # it. It is what makes an activated album play as a record
                    # rather than as a bag of its tracks.
                    #self.shuffle_tracklist(current_index + 1, new_length)
                    _sort = getattr(active_box, 'option_sort', None)
                    if (_sort not in ("asc", "desc")
                            and (len(self.activeboxs) > 1 or _sort == "shuffle" or _sort == "smart")
                            and not((option_type == "info") and (new_length - prev_length==1) and (current_index <= 1))):
                        if new_length > current_index + 1:
                            if self._order_batched():
                                self._order_pending = True   # the batch owner reorders once
                            else:
                                print ("shuffling")
                                self.smart_shuffle_tracklist(current_index + 1, new_length)
                   
                    #Move at next place the lastinfo content
                    if ((option_type == "info") and (new_length - prev_length==1)):
                        index = self.mopidyHandler.tracklist.index(tl_track=tltracks_added[0])
                        # Read the position now: the one read before the add may
                        # be a track ago, and "next" would land behind the track playing.
                        now = self.mopidyHandler.tracklist.index()
                        self.mopidyHandler.tracklist.move(index, index, (now if now is not None else current_index)+1)
                    
                    #print(f"\nTracks added to Box {box} with option_types {box.option_types} and library_link {box.library_link} \n")
        return (length)

    # ── Read-only resolution ──────────────────────────────────────────────────
    # Everything above mutates the tracklist as it resolves: tracklistappend_box
    # dispatches every box pattern and calls add_tracks inline rather than
    # returning uris, and tracklistfill_auto does the same across its seven
    # sources. So there was no way to ask "what would this box play?" without
    # playing it — which is why the Mopidy extension cannot browse a box.
    #
    # Rather than restructure 331 + 138 lines of the most load-bearing logic in
    # the product, this exploits an invariant that actually holds: on the fill
    # path every tracklist mutation funnels through add_tracks. The only
    # tracklist.add/remove calls a fill can reach are inside it — the others
    # belong to deactivation, startup and the reco-after-track path, none of
    # which a fill enters. Swapping add_tracks for a recorder therefore makes a
    # whole fill read-only, whatever pattern it takes.

    # A uri Mopidy expands into many tracks. Fine as a line of a box one taps
    # (the whole album IS what was asked for), wrong as ONE candidate among the
    # tracks of an AUTO bucket, where the budget counts uris.
    _CONTAINER_URI_RE = re.compile(r'^spotify:(?:playlist|album|artist|user|show):')
    def _auto_bucket_from_box(self, active_box, box1, n, pool_n, energy, valence, radius,
                              discover_level, option_type, library_link):
        """One AUTO bucket drawn from another box (incoming, favorites, news): at
        most `n` tracks, whatever the lines of that box are.

        Two leaks this closes, both measured on one fill that asked 30 and queued
        48 (2026-09-24):

        * The box is read with an oversampled budget (`pool_n`, 3x) so the mood
          pick has a choice. But the patterns that describe their adds as a PLAN
          (newnotcompleted:library, newrecent:library, spotify:library,
          albums:spotify) were applied as such — with the oversampled budget and
          no pick: `newnotcompleted:library` alone put 18 tracks into a bucket of
          6. Their tracks now join the one candidate pool, and only what the
          single pick keeps is added, with the plan's own library_link and
          bypass_remove_filter (those tracks are pre-filtered in the DB, and the
          REMOVE filter of a `new` add would otherwise drop them all).
        * A playlist line whose content is not cached returns its raw uri. In the
          pool it competes as one "track" of neutral weight, and when drawn Mopidy
          expands it whole: one pick, 73 tracks. Container uris are dropped from
          the pool; a playlist that cannot be read contributes nothing to this
          fill rather than everything.
        """
        plan = []
        uris = self.tracklistappend_box(box1, pool_n, attribute_to=active_box, plan_out=plan)
        cands = [u for u in util.flatten_list(list(uris or [])) if isinstance(u, str) and u]
        planned = {}
        for entry in plan:
            for u in util.flatten_list(list(entry.get('uris') or [])):
                if isinstance(u, str) and u:
                    planned.setdefault(u, entry)
                    cands.append(u)
        pool = [u for u in dict.fromkeys(cands) if not self._CONTAINER_URI_RE.match(u)]
        dropped = len(set(cands)) - len(pool)
        if dropped:
            print(f"AUTO bucket {option_type}: {dropped} playlist/album/artist uri(s) left out of the pool")
        # A `new` add removes, AFTER the add, whatever is not new any more
        # (already heard, skipped, promoted). Picked first and removed second, those
        # tracks took a slot for nothing: the Pi's news bucket kept 0 of 3, then 1 of
        # 3. The same rule is applied to the pool instead, so the pick only spends
        # its slots on tracks that will stay. Plan tracks that bypass that filter
        # (pre-filtered in the DB) are left alone, as add_tracks leaves them.
        if option_type == 'new':
            subject = [u for u in pool
                       if not (planned.get(u) or {}).get('bypass_remove_filter')]
            stale = self._stale_for_new(subject, 'AUTO bucket new')
            if stale:
                pool = [u for u in pool if u not in stale]
                print(f"AUTO bucket new: {len(stale)} track(s) no longer new left out before the pick")
        picked = self._mood_pick(pool, n, energy, valence, radius, discover_level)
        # Plan tracks go in with their own classification, grouped so each group
        # is one add_tracks call; the rest go in as the bucket's.
        groups = {}
        for u in picked:
            e = planned.get(u)
            if e is not None:
                groups.setdefault((e.get('library_link', ''), bool(e.get('bypass_remove_filter'))), []).append(u)
        for (link, bypass), group in groups.items():
            self.add_tracks(active_box, group, len(group), library_link=link, bypass_remove_filter=bypass)
        rest = [u for u in picked if u not in planned]
        if rest:
            self.add_tracks(active_box, rest, len(rest), option_type, library_link)

    def apply_fill_plan(self, tag_box, plan):
        """Add what a plan_out fill described, each entry with its own flags.

        The counterpart of tracklistappend_box(plan_out=...). Kept in one place
        because the classification is the whole point: a per-source
        library_link, and bypass_remove_filter for the branches whose uris are
        pre-filtered in the DB and which add_tracks' REMOVE logic would
        otherwise drop entirely.
        """
        added = 0
        for entry in plan or []:
            added += self.add_tracks(
                tag_box, entry['uris'], entry['max_results'],
                library_link=entry['library_link'],
                bypass_remove_filter=entry['bypass_remove_filter'],
            ) or 0
        return added

    @contextlib.contextmanager
    def capture_fill(self, timeout=None):
        """Run a fill without touching the tracklist; collect what it would add.

        Yields the list of captured entries, each a dict with the uris and the
        classification add_tracks was given.

        Takes the box lock STRICTLY, unlike _box_ops_lock which proceeds without
        it on timeout. That is right for a fill (better late than never) and
        wrong here: the recorder is installed on the instance, so a real fill
        running concurrently would be captured instead of applied and its tracks
        silently dropped. If the lock cannot be had, this refuses.
        """
        captured = []
        wait = self._capture_lock_timeout if timeout is None else timeout
        if not self._box_lock.acquire(timeout=wait):
            raise RuntimeError(f"capture_fill: box lock not acquired within {wait}s")
        real_add_tracks = self.add_tracks
        # Also swap the player out. The fill *reads* it (tracklist.get_length as
        # a budget check, library.get_distinct), and those reads deadlocked the
        # Mopidy extension: its backend actor asked o2m to resolve, o2m called
        # back into Mopidy's core, and core was already blocked waiting for that
        # backend to return from browse(). An inert player removes the re-entry.
        from o2m_core.player import InertPlayer
        real_player = self.mopidyHandler

        def _recorder(active_box, uris=None, max_results=15, force_option_type=None,
                      library_link='', bypass_remove_filter=False):
            items = [u for u in (uris or []) if u]
            captured.append({
                'uris': items,
                'max_results': max_results,
                'option_type': force_option_type or getattr(active_box, 'option_type', None),
                'library_link': library_link,
                'bypass_remove_filter': bypass_remove_filter,
            })
            # add_tracks returns how many it added; callers that read it use it
            # as a budget. Approximate rather than lie with 0, which would make
            # a caller think nothing landed and over-fetch.
            return min(len(items), max_results or len(items))

        # A `box:` line runs a real box_action on the child: it joins activeboxs,
        # records its cascade, and logs a play. Resolving is asking, so none of it
        # may outlive the capture, or listing a cascade would switch its children on.
        real_stat_raw = self.update_stat_raw
        state = (list(self.activeboxs), set(self._cascade_owned),
                 dict(self._box_parent), dict(self._box_share))
        served = dict(getattr(self, '_served_at', None) or {})   # a draw, not a serving
        self.add_tracks = _recorder
        self.update_stat_raw = lambda *a, **k: None
        self.mopidyHandler = InertPlayer()
        try:
            yield captured
        finally:
            self.add_tracks = real_add_tracks
            self.update_stat_raw = real_stat_raw
            self.mopidyHandler = real_player
            self.activeboxs, self._cascade_owned, self._box_parent, self._box_share = state
            self._served_at = served
            self._box_lock.release()

    def resolve_box_plan(self, box, max_results=None):
        """Like resolve_box_uris, but keeps the classification each uri would get.

        Returns (entries, returned_uris): the add_tracks calls a fill would make,
        with their library_link and bypass_remove_filter, plus the uris it hands
        back to its caller. Diagnostic — it is what makes an attribution change
        visible, which a uri list alone cannot show.
        """
        if box is None:
            return [], []
        if max_results is None:
            max_results = getattr(box, 'option_max_results', None) or self.max_results
        try:
            # Both mechanisms, side by side: plan_out is what the apply paths use,
            # capture_fill catches anything still adding inline (tracklistfill_auto
            # reached through auto:library). Comparing them is how the plan_out
            # migration was checked — they must describe the same adds.
            plan = []
            with self.capture_fill() as captured:
                returned = self.tracklistappend_box(box, max_results,
                                                    attribute_to=box, plan_out=plan)
            captured = list(plan) + list(captured)
        except Exception as e:
            print(f"resolve_box_plan({getattr(box, 'uid', '?')}): {e}")
            return [], []
        flat = [u for u in util.flatten_list(returned or []) if isinstance(u, str) and u]
        return captured, flat

    def resolve_box_uris(self, box, max_results=None, discover_level=None):
        """The uris this box WOULD add, in order, without adding them.

        Goes through tracklistappend_box, which is the single dispatcher for box
        data patterns (auto:library, meta_*, playlists, feeds, rf:show:, tags…),
        so this covers every kind of box rather than a hand-picked subset.

        Returns [] rather than raising if the fill fails: a caller browsing a box
        wants an empty listing, not a traceback.

        Note it OVER-reports compared to what a real fill would add. Resolution
        runs against InertPlayer, whose tracklist always reads empty, so the
        per-source budget never gets consumed: two sources sharing a budget of
        30 will each offer 30 here, where a real fill gives the second one
        nothing left. This is a listing, not a prediction of the tracklist.
        """
        if box is None:
            return []
        if max_results is None:
            max_results = getattr(box, 'option_max_results', None) or self.max_results
        try:
            with self.capture_fill() as captured:
                returned = self.tracklistappend_box(box, max_results, attribute_to=box)
        except Exception as e:
            print(f"resolve_box_uris({getattr(box, 'uid', '?')}): {e}")
            return []
        # Both halves matter, and missing the second one made every box except
        # the auto one resolve to nothing. tracklistappend_box RETURNS most uris
        # for its caller to add — box_action flattens and adds them after the
        # call — and only four branches (spotify:library, newnotcompleted,
        # newrecent, albums:spotify) add inline. The auto box looked fine only
        # because tracklistfill_auto adds all seven of its sources inline.
        # Order mirrors box_action: inline adds happen during the call, the
        # returned ones after.
        candidates = [u for entry in captured for u in entry['uris']]
        candidates += [u for u in util.flatten_list(returned or []) if u]
        seen, out = set(), []
        for uri in candidates:
            if isinstance(uri, str) and uri and uri not in seen:
                seen.add(uri)
                out.append(uri)
        return out[:max_results]

    def _enrich_track_features_sync(self, track, uri, stat=None):
        """Enrich (mood/energy/valence) one track from its tags if it lacks them.
        Blocking — call from a background thread. Skips already-enriched, non-music,
        and manually-locked tracks (update_track_features also refuses locked ones)."""
        try:
            if stat is None and self.dbHandler.stat_exists(uri):
                stat = self.dbHandler.get_stat_by_uri(uri)
        except Exception:
            stat = None
        if stat is not None and getattr(stat, 'mood_edited_at', None) is not None:
            return  # manually locked
        needs = (stat is None or stat.mood is None or stat.mood == '_'
                 or (stat.energy is None and stat.mood not in (None, '_')))
        if not needs:
            return
        name = getattr(track, 'name', None)
        artists = getattr(track, 'artists', None) or []
        artist = next((a.name for a in artists if getattr(a, 'name', None)), None)
        album = getattr(track, 'album', None)
        album_name = getattr(album, 'name', None)
        album_uri = getattr(album, 'uri', None) or ''
        album_id = album_uri.split(':')[-1] if ':' in album_uri else None
        if not (name and artist) or any(s in uri for s in ('podcast', 'rss', 'http://', 'https://')):
            return
        try:
            mood, energy, valence = self.spotifyHandler._get_track_mood(
                artist, name, album_name, track_uri=uri, album_id=album_id)
            if mood or energy is not None:
                self.dbHandler.update_track_features(uri, mood=mood, energy=energy, valence=valence)
                print(f"deferred mood: {artist} – {name} → mood={mood} e={energy} v={valence}")
            else:
                self.dbHandler.update_track_features(uri, mood='_')
        except Unavailable as e:   # not "nothing known": the row stays to be tried
            print(f"deferred mood ({name}): {e}")
        except Exception as e:
            print(f"deferred mood error ({name}): {e}")

    def _enrich_track_features_async(self, track, uri):
        """Background single-track enrichment (deferred, on playback end)."""
        self._enrich_tracks_preemptive([(track, uri)])

    def _enrich_tracks_preemptive(self, items):
        """Enrich a batch of just-added feature-less tracks in ONE background worker,
        sequentially in play order — so queued tracks get their mood/energy/valence
        before playback, without a burst of concurrent calls. items = [(track, uri), ...]. Non-blocking."""
        if not items:
            return
        def _worker():
            for track, uri in items:
                try:
                    self.spotifyHandler.cache_track_from_mopidy(track, uri)
                except Exception as e:
                    print(f"naming {uri}: {e}")
            try:   # the sound first, by id; the tags for those it does not know
                self.spotifyHandler.learn_sound([uri for _track, uri in items])
            except Exception as e:
                print(f"preemptive sound: {e}")
            left = [i for i in items if self.dbHandler.lacks_mood(i[1])]
            try:
                self.spotifyHandler._prime_tags([
                    (track.artists[0].name, track.name) for track, uri in left
                    if getattr(track, 'artists', None) and getattr(track, 'name', None)
                    and 'spotify:track:' in uri])
            except Exception as e:
                print(f"preemptive enrich: {e}")
            for track, uri in left:
                try:
                    self._enrich_track_features_sync(track, uri)
                    time.sleep(0.25)
                except Exception as e:
                    print(f"preemptive enrich error: {e}")
        threading.Thread(target=_worker, daemon=True).start()

    @origin.auto_mix
    def tracklistfill_auto(self,active_box,max_results=20,discover_level=5,mode='normal'):
        #box is the active box in memory and box1,2.. the database contents of boxes
        try:
            # Measured, not summed from the buckets: what the fill really left in
            # the tracklist, after every filter and every refusal (see the summary
            # at the end).
            try:
                _len_at_start = self.mopidyHandler.tracklist.get_length()
            except Exception:
                _len_at_start = None
            print (f"DL AUTO : {discover_level}")
            #GO QUICKLY
            self.quicklaunch_auto(1,discover_level,active_box)

            #Variables
            window = int(round(discover_level / 2))
            tracklist_uris= []

            # Effective mood criteria — see effective_mood for the precedence
            # (dial gesture > box directive > box column > session default).
            energy, valence = self.effective_mood(active_box)
            radius = discover_level / 20.0 + 0.05   # DL=0 → 0.05, DL=10 → 0.55 (same as apply_mood_settings)
            OVERSAMPLE, POOL_CAP = 3, 60
            def _pool(c): return min(c * OVERSAMPLE, POOL_CAP)   # oversampled fetch size for an entry
            print(f"AUTO mood criteria: energy={energy} valence={valence} radius={round(radius,2)}")

            # Calculate track counts based on linear formulas that respect the limits
            # Base values for discover_level 0 and 10, with linear interpolation
            # favorites: 10 → 2 (linear: -0.8*dl + 10)
            # common: 8 → 5 (linear: -0.3*dl + 8)  
            # playlists: 8 → 5 (linear: -0.3*dl + 8)
            # albums: 4 → 5 (linear: 0.1*dl + 4)
            # incoming: 0 → 3 (linear: 0.3*dl + 0)
            # news: 0 → 10 (linear: 1.0*dl + 0)
            # Total: 30 → 30 (always 30)
            
            base_proportions = {
                'favorites': -0.8 * discover_level + 10,
                'common': -0.3 * discover_level + 8,
                'playlists': -0.3 * discover_level + 8,
                'albums_artists': 0.1 * discover_level + 4,
                'incoming': 0.3 * discover_level,
                'news': 1.0 * discover_level
            }
            
            # Add podcast proportion if in podcast mode
            if mode == 'podcast':
                base_proportions['podcasts'] = 0.9 * discover_level
            
            # Largest remainder, every positive source kept at one place at least
            # (boxbudget.split): rounding each source on its own dropped incoming
            # to 0 up to DL 5 in a 10-track mix, and gave the rounding error to news.
            base_counts = boxbudget.split(base_proportions, max_results)

            print(f"Track distribution: {base_counts} (total: {sum(base_counts.values())})")

            #ADD_TRACKS        
            #Common tracks
            if base_counts.get('common', 0) > 0:
                print(f"\nAUTO : Common {base_counts['common']} tracks\n")
                self.progress.step('Habits', base_counts['common'])
                common = self.get_common_tracks(self.stats_hour(),window,_pool(base_counts['common']))
                common = self._mood_pick(common, base_counts['common'], energy, valence, radius, discover_level)
                self.add_tracks(active_box, common, base_counts['common'], "library","o2m:history")

            # Incoming and News draw from the install's `incoming` / `new` boxes.
            # An install may have neither (o2m_5 has only `library` boxes), and a
            # None box raised inside this one try — which silently dropped every
            # bucket after it: favourites, albums, playlists, news. So each is
            # skipped when its box is missing, as the podcast bucket already was.
            #Incoming
            box1 = self.dbHandler.get_box_by_option_type('incoming') if base_counts.get('incoming', 0) > 0 else None
            if box1 is not None:
                print(f"\nAUTO : Incoming {base_counts['incoming']} tracks\n")
                self.progress.step('Incoming', base_counts['incoming'])
                library_link = self.get_spotify_playlist_from_box(box1)
                self._auto_bucket_from_box(active_box, box1, base_counts['incoming'], _pool(base_counts['incoming']),
                                           energy, valence, radius, discover_level, "incoming", library_link)

            #Favorites
            if base_counts.get('favorites', 0) > 0:
                print(f"\nAUTO : Fav {base_counts['favorites']} tracks\n")
                self.progress.step('Favorites', base_counts['favorites'])
                box1 = self.dbHandler.get_box_by_option_type('favorites')
                # Two sources, ONE budget. Each used to take the whole count, so the
                # bucket served it twice (5 + 6 for a budget of 6, measured
                # 2026-09-24). It is shared now — the liked tracks get the odd one —
                # and a source that is missing leaves its share to the other.
                n_fav = base_counts['favorites']
                has_liked, has_box = self.username is not None, box1 is not None
                # The odd place goes to either half at random: given to the liked
                # tracks every time, a 1-place bucket (a small mix, a high DL) never
                # drew from the favorites box at all.
                n_liked = (n_fav + random.randint(0, 1)) // 2 if (has_liked and has_box) else (n_fav if has_liked else 0)
                n_box = n_fav - n_liked if has_box else 0
                #Using spotify favs
                if n_liked > 0:
                    fav = self.spotifyHandler.get_library_favorite_tracks(_pool(n_liked))
                    fav = self._mood_pick(fav, n_liked, energy, valence, radius, discover_level)
                    self.add_tracks(active_box, fav, n_liked, "favorites", 'o2m:favorites')
                #Using the favorites box
                if n_box > 0:
                    library_link = self.get_spotify_playlist_from_box(box1)
                    self._auto_bucket_from_box(active_box, box1, n_box, _pool(n_box),
                                               energy, valence, radius, discover_level, "favorites", library_link)

            #Podcasts (only in podcast mode)
            if mode=='podcast' and base_counts.get('podcasts', 0) > 0:
                box1 = self.dbHandler.get_box_by_option_type('podcast')
                if box1:
                    print(f"\nAUTO : Podcasts {base_counts['podcasts']} tracks\n")                
                    self.progress.step('Podcasts', base_counts['podcasts'])
                    _plan = []
                    _pods = self.tracklistappend_box(box1,base_counts['podcasts'],attribute_to=active_box,plan_out=_plan)
                    self.apply_fill_plan(active_box, _plan)
                    self.add_tracks(active_box, _pods, base_counts['podcasts'], "podcast","o2m:podcast")
            
            #Albums/Artists
            # A container uri drawn here hands Mopidy the whole thing: an artist put
            # 1,769 tracks in a bucket of 4 (Pi, 2026-10-04, DL0 — the DL is passed
            # as `unit`, and unit=0 used to mean "the artist's uri"), and add_tracks
            # wrote a stat row for each before slicing — 2m20s holding the fill
            # flag, so every mood change on every screen was refused meanwhile.
            # The sources return tracks only now; this is the same net as
            # _auto_bucket_from_box, for the day one does not.
            if base_counts.get('albums_artists', 0) > 0:
                self.progress.step('Albums & artists', base_counts['albums_artists'])
                if (random.choice([1,2])) == 1:
                    print(f"\nAUTO : Albums {base_counts['albums_artists']} tracks\n")
                    aa = self.spotifyHandler.get_my_albums_tracks(_pool(base_counts['albums_artists']),discover_level)
                    aa = [u for u in (aa or []) if not self._CONTAINER_URI_RE.match(u)]
                    aa = self._mood_pick(aa, base_counts['albums_artists'], energy, valence, radius, discover_level)
                    self.add_tracks(active_box, aa, base_counts['albums_artists'], "library","spotify:album")
                else:
                    print(f"\nAUTO : Artists {base_counts['albums_artists']} tracks\n")
                    aa = self.spotifyHandler.get_my_artists_tracks(_pool(base_counts['albums_artists']),discover_level)
                    aa = [u for u in (aa or []) if not self._CONTAINER_URI_RE.match(u)]
                    aa = self._mood_pick(aa, base_counts['albums_artists'], energy, valence, radius, discover_level)
                    self.add_tracks(active_box, aa, base_counts['albums_artists'], "library","spotify:artist")

            #Playlists
            if base_counts.get('playlists', 0) > 0:
                self.progress.step('Playlists', base_counts['playlists'])
                pl_tracks,lib_link = self.spotifyHandler.get_playlists_tracks(_pool(base_counts['playlists']),discover_level)
                # Mood-bias the playlist pool while keeping each uri paired with its library link
                link_by_uri = dict(zip(pl_tracks, lib_link))
                pl_tracks = self._mood_pick(pl_tracks, base_counts['playlists'], energy, valence, radius, discover_level)
                print(f"\nAUTO : Playlist {base_counts['playlists']} tracks and {len(pl_tracks)} size \n")
                for u in pl_tracks:
                    self.add_tracks(active_box, uris=[u], max_results=1, force_option_type="library", library_link=link_by_uri.get(u, ''))

            #News
            box1 = self.dbHandler.get_news_source_box() if base_counts.get('news', 0) > 0 else None
            if box1 is not None:
                print(f"\nAUTO : News {base_counts['news']} tracks\n")
                self.progress.step('New', base_counts['news'])
                self._auto_bucket_from_box(active_box, box1, base_counts['news'], _pool(base_counts['news']),
                                           energy, valence, radius, discover_level, "new", "o2m:new")

            # One line to read a fill by: whether a shortfall is still a pattern
            # decides whether a final top-up is worth having.
            if _len_at_start is not None:
                try:
                    _queued = self.mopidyHandler.tracklist.get_length() - _len_at_start
                    print(f"AUTO: {_queued} tracks queued for a target of {max_results}")
                except Exception:
                    pass

        except Exception as val_e: 
            print(f"Erreur : {val_e}")

    def tracklistappend_box(self,box,max_results,attribute_to=None,plan_out=None):
        # attribute_to: the box that dynamically-added tracks (skip badge, box_id
        # in _track_info, and hence deactivation cleanup) get tagged under.
        # Defaults to `box` itself (the normal case: a box's own data is being
        # read to fill ITS OWN tracklist entry). Some content patterns below
        # (spotify:library / newnotcompleted:library / newrecent:library /
        # albums:spotify) call add_tracks internally rather than returning URIs
        # to the caller — when tracklistappend_box is instead called to borrow
        # ANOTHER box's content on behalf of a currently-active box (e.g.
        # tracklistfill_auto's "News" component reads the option_type='new' box
        # to mix a few of its tracks into Music/Auto's own mix), those internal
        # calls used to tag tracks under `box` (the box being READ) instead of
        # the box actually being activated — so turning that active box off
        # could never find/remove them (observed: Music off left "Newnotcompleted"
        # tracks stuck when other actuators were still active and the box-count
        # never dropped to 0, which is when a separate blanket-clear fallback
        # would otherwise have masked the issue). Pass attribute_to to fix that.
        tag_box = attribute_to or box
        #Variables
        tracklist_uris = []
        tl_length_at_start = self.mopidyHandler.tracklist.get_length()
        # Four content patterns (spotify:library, newnotcompleted:library,
        # newrecent:library, albums:spotify) carry a per-source library_link, and
        # two of them bypass_remove_filter because their uris are pre-filtered in
        # the DB — the REMOVE logic in add_tracks would otherwise drop them all.
        # A flat uri list cannot express either, which is why they used to add
        # inline while every other branch returned uris to the caller.
        #
        # plan_out turns them into "describe what to add" instead. Passing None
        # keeps the historic inline behaviour verbatim, so a caller not yet
        # migrated is untouched.
        _planned = [0]
        _box_total = max_results   # the line loop rebinds max_results to each line's share

        def _plan_or_add(uris, remaining, library_link='', bypass_remove_filter=False):
            items = [u for u in (uris or []) if u]
            if not items:
                return 0
            if plan_out is None:
                return self.add_tracks(tag_box, items, remaining,
                                       library_link=library_link,
                                       bypass_remove_filter=bypass_remove_filter)
            plan_out.append({'uris': items, 'max_results': remaining,
                             'option_type': getattr(tag_box, 'option_type', None),
                             'library_link': library_link,
                             'bypass_remove_filter': bypass_remove_filter})
            added = min(len(items), remaining or len(items))
            _planned[0] += added
            return added

        # The owner add_tracks will register these tracks under — the same box
        # tracklistfill_auto passes as active_box when it fills through box1.
        _owner = getattr(attribute_to or box, 'uid', None)

        def _from_line(uris, line):
            """Record which line drew these uris, for their Source (see _source_hint)."""
            if _owner and line:
                if len(self._source_hint) > 5000:   # never consumed: a fill cut short
                    self._source_hint.clear()
                for u in util.flatten_list(uris or []):
                    if isinstance(u, str) and u:
                        self._source_hint[(_owner, u)] = line
            return uris

        def _remaining():
            # Budget consumed so far: what actually landed in the tracklist (the
            # historic measure) plus what has only been planned. One of the two
            # is always zero, so on the legacy path this is the old expression.
            # Never more than this line's share, never more than what is left of
            # the box's total.
            live = self.mopidyHandler.tracklist.get_length() - tl_length_at_start
            return max(0, min(max_results, _box_total - live - _planned[0]))
        if max_results>0:
            
            # Discover level and mood — see effective_dl / effective_mood for the
            # precedence (dial gesture > box directive > box column > session default).
            discover_level = self.effective_dl(box)
            energy, valence = self.effective_mood(box)

            # Smart selection (popularity/mood/cooldown via _expand_pick) is the DEFAULT:
            # it applies when option_sort is 'smart' OR unspecified (NULL/empty).
            # Only an explicit basic mode (shuffle/asc/desc) opts out to the legacy path.
            smart = ((getattr(box, 'option_sort', None) or 'smart') == 'smart')

            #DB Regulation (tmp)
            content = 0

            # Looping on hybrid playlist (delimited by \n)
            # Resolve time windows once, here: iter_lines handles both the inline
            # form and blocks, and hands back plain stripped payloads. Everything
            # below — the prefetch pools as well as the dispatch — then works on
            # lines that apply right now, with no prefix and no block indentation
            # left to trip a startswith().
            data = [p for ok, p in bdir.iter_lines(box.data)
                    if ok and p and not p.startswith('#')]
            data = [x.replace('\r', '') for x in data]

            # Podcast feeds share the box's budget instead of each taking all of it.
            # Without this, every 'podcast+' line was handed the SAME max_results, so
            # a long feed (Banzaii, 24 episodes) flooded the tracklist while a short
            # one (Very good trip, 6 published) contributed a fraction — the mix was
            # driven by feed length, not by any intent. Same rolling-budget rule as
            # meta_fill uses across boxes: an equal share each, and the shortfall of a
            # thin feed rolls forward to the ones processed after it.
            _pod_feeds = [x for x in data if 'podcast+' in x and '#' not in x]
            _pod_left = len(_pod_feeds)
            _pod_budget = max_results

            # Same rolling budget for the experimental 'web:' pages.
            _web_left = len([x for x in data if x.strip().startswith(('web:', 'web:'))])
            _web_budget = max_results

            # Warm the Radio France episode cache for every 'rf:sujet:' line at once.
            # Each line costs one API call per station, and the loop below is
            # sequential, so a box holding a dozen subjects took ~55s to activate —
            # long enough that the UI looks like it did nothing. The lookups are
            # independent and IO-bound, so run them concurrently here; the loop then
            # hits radiofrance's short-lived cache and returns immediately.
            _rf_lines = [x.strip() for x in data
                         if x.strip().startswith(('rf:sujet:', 'rf:subject:'))]
            _rf_done = {}
            if len(_rf_lines) > 1 and self.rf_enabled():
                import concurrent.futures as _cf
                def _warm(line):
                    try:
                        value, _sep, st = line.split(':', 2)[2].partition('@')
                        picked = [rf.STATIONS.get(x.strip().lower(), x.strip().upper())
                                  for x in st.split(',') if x.strip()]
                        return line, self.rf_subject_episodes(value.strip(), max_results,
                                                              picked or None)
                    except Exception as e:
                        print(f"rf:sujet prefetch ({line}): {e}")
                        return line, []
                try:
                    with _cf.ThreadPoolExecutor(max_workers=min(8, len(_rf_lines))) as _ex:
                        for _line, _uris in _ex.map(_warm, _rf_lines):
                            _rf_done[_line] = _uris
                except Exception as e:
                    print(f"rf:sujet prefetch pool: {e}")

            # Same for the podcast feeds: fetched together here, the dispatch below
            # then reads them from the memo (_feed_items). Same test as the dispatch.
            self.prefetch_feeds([x.strip().split('+')[1] for x in _pod_feeds])

            # ONE budget for the whole box, shared between its lines (boxbudget:
            # without it the first playlist of a box took all of it, and a cascade
            # queued one quota per included box on top of its own).
            # Not when BORROWING another box's content (tracklistfill_auto reading
            # the incoming / new box): that is a candidate pool the mood pick draws
            # from, oversampled on purpose — splitting it would only shrink the
            # choice. Feeds and pages keep their own rolling budget there, as before.
            _sharing = attribute_to is None or attribute_to is box
            if _sharing:
                _pod_left = _web_left = 0   # the shared budget already splits them
            _budget = boxbudget.BoxBudget(
                max_results, [x for x in data if not bdir.is_directive(x)])
            _open = None   # counts before the line being served, settled at the next
            _line_step = None

            def _counts():
                n = sum(len(x) if isinstance(x, list) else (1 if x else 0)
                        for x in tracklist_uris)
                return n + self.mopidyHandler.tracklist.get_length() + _planned[0]

            for content in data:
                # Settle the previous line here rather than after its branch: several
                # branches leave with `continue`.
                if _open is not None:
                    _line_got = _counts() - _open
                    _budget.spent(_line_got)
                    self.progress.got(_line_step, _line_got)
                    _open = None
                # Windows were already resolved above. Directives (dl:/mood:) were
                # read by the pre-pass in effective_dl / effective_mood, so they must
                # not fall through to the branches and be mistaken for content.
                if bdir.is_directive(content):
                    continue
                _share = _budget.take(content) if _sharing else None
                if _share is not None:
                    max_results = _share
                    if max_results <= 0:
                        print(f"box {box.uid}: budget spent, '{content.strip()[:60]}' skipped")
                        continue
                    _open = _counts()
                    _line_step = None
                    if 'box:' not in content:   # an included box announces itself
                        # The AUTO mix announces its own buckets, each with its count.
                        _line_step = self.progress.step(self._fill_line_label(content),
                                                        0 if content.strip().startswith('auto') else max_results)

                # A tag: every track carrying it, drawn like an artist is — through
                # _expand_pick (popularity, mood, cooldown), since a tag is a body of
                # work far larger than a tracklist. First in the chain on purpose: the
                # branches below test SUBSTRINGS ("library", "podcast+", "spotify"),
                # and a tag is free text that can contain any of them.
                if content.strip().startswith('tag:'):
                    _tag = content.strip()[4:].strip()
                    _pool = self.dbHandler.get_tag_track_uris(_tag)
                    if _pool:
                        tracklist_uris.append(_from_line(self._expand_pick(_pool, max_results, energy, valence, discover_level, exclude_hidden=(getattr(box, 'option_type', '') not in ('hidden', 'trash')), only_new=self._is_new_box(box)), 'tag:' + _tag))
                    else:
                        print(f"tag:{_tag}: no track carries it — skipped")

                # tv: — a video cast to the TV. A box holding only tv: lines never
                # gets here (/api/box hands it to tvcast); one mixed into a music
                # box has nothing to add to the tracklist.
                elif content.startswith('tv:'):
                    pass

                #Other box called (cascade include)
                elif "box:" in content :
                    box_uid = content.split(":", 1)[1].strip()
                    sub_box = self.dbHandler.get_box_by_uid(box_uid)
                    if sub_box is None:
                        print(f"box include: unknown box uid '{box_uid}' — skipped")
                        continue
                    # Dedup: don't register the same included box twice (it made activeboxs
                    # grow and double-loaded on the next reload).
                    if not any(b.uid == sub_box.uid for b in self.activeboxs):
                        self.activeboxs.append(sub_box)  #adding box to list
                        self._cascade_owned.add(sub_box.uid)
                    # During a full reload, load each box at most once per cycle so a cascade
                    # include + a direct reload don't double it.
                    seen = getattr(self, '_reload_seen', None)
                    if seen is not None:
                        if sub_box.uid in seen:
                            continue
                        seen.add(sub_box.uid)
                    print(f"added box {sub_box}")
                    self.note_box_include(box, sub_box)
                    # The child fills with its SHARE of this box, not its own quota;
                    # remembered so a later rebuild of the child alone (a mood change)
                    # keeps it.
                    if _sharing:
                        self._box_share[sub_box.uid] = max_results
                    self.box_action(sub_box, max_results=self._box_share.get(sub_box.uid))
                
                # Recommandation
                elif "recommendation" in content:
                    media_parts = content.split(":")
                    if media_parts[3] == "genres":  # si les seeds sont des genres
                        genres = media_parts[4].split(",")  # on sépare les genres et on les ajoute un par un dans une liste
                        tracks_uris = self.spotifyHandler.get_recommendations(seed_genres=genres, limit=max_results, discover_level=self.discover_level)  # Envoie les paramètres au recoHandler pour récupérer les uris recommandées
                        #self.add_tracks(box, tracks_uris, max_results)  # Envoie les uris au mopidy Handler pour modifier la tracklist
                        tracklist_uris.append(tracks_uris)
                    elif media_parts[3] == "artists":  # si les seeds sont des artistes
                        artists = media_parts[4].split(",")  # on sépare les artistes et on les ajoute un par un dans une liste
                        tracks_uris = self.spotifyHandler.get_recommendations(seed_artists=artists, limit=max_results, discover_level=self.discover_level)  # Envoie les paramètres au recoHandler pour récupérer les uris recommandées
                        #self.add_tracks(box, tracks_uris, max_results)  # Envoie les uris au mopidy Handler pour modifier la tracklist
                        tracklist_uris.append(tracks_uris)

                # here&now:library (daily habits + library auto extract)
                elif "herenow:library" in content :
                    window = int(round(discover_level / 2))
                    max_result1 = int(round(max_results/2))
                    tracklist_uris.append(self.get_common_tracks(self.stats_hour(),window,max_result1))
                    tracklist_uris.append(self.spotifyHandler.get_my_albums_tracks(max_result1,1))

                # auto:library testing (daily habits + library auto extract)
                elif "auto:library" in content :
                    tracklist_uris.append(self.tracklistfill_auto(box,max_results,discover_level))

                # meta_podcasts / meta_infos / meta_radios — category fills (the basic-view
                # actuators as box patterns): sources drawn recency × chance until the
                # limit is reached. Music's equivalent is auto:library above.
                elif content.strip() in self._META_PATTERNS:
                    self.meta_fill(self._META_PATTERNS[content.strip()], max_results)

                # meta_all — every category at once. A box holding ONLY this line is
                # a trigger and never gets here: /api/box runs toggle_all for it, so
                # the card switches everything off as well as on. Mixed with other
                # lines, or reached through a box: include, it only fills — like
                # the other meta_ lines, it turns things on.
                elif content.strip() == 'meta_all':
                    self.all_on(max_results)

                # auto:library testing (daily habits + library auto extract)
                elif "auto_podcast:library" in content :
                    tracklist_uris.append(self.tracklistfill_auto(box,max_results,discover_level,'podcast'))

                # spotify:library (library random extract)
                elif "spotify:library" in content:
                    print("spotify:library")
                    max_result1 = int(round(max_results / 2))
                    album_pairs = self.spotifyHandler.get_my_albums_tracks(max_result1, 1, return_pairs=True)
                    artist_pairs = self.spotifyHandler.get_my_artists_tracks(max_result1, 1, return_pairs=True)
                    for uri, source in album_pairs + artist_pairs:
                        remaining = _remaining()
                        if remaining <= 0:
                            break
                        _plan_or_add([uri], remaining, library_link=source or '')

                # spotify:library (library random extract)
                elif "spotify:library2" in content :
                    print ("spotify:library2")
                    max_result1 = int(round(max_results/3))
                    tracklist_uris.append(self.spotifyHandler.get_my_albums_tracks(max_result1,1))
                    tracklist_uris.append(self.spotifyHandler.get_my_artists_tracks(max_result1,1))
                    tracklist_uris.append(self.spotifyHandler.get_library_favorite_tracks(max_result1))

                # o2m:favorites (favorites only)
                elif "o2m:favorites" in content :
                    print ("o2m:favorites")
                    tracklist_uris.append(self.spotifyHandler.get_library_favorite_tracks(max_results))

                # Backward compatibility: legacy spotify:favorites
                elif "spotify:favorites" in content:
                    print ("spotify:favorites (legacy) -> o2m:favorites")
                    tracklist_uris.append(self.spotifyHandler.get_library_favorite_tracks(max_results))

                # now:library (daily habits)
                elif "now:library" in content :
                    print ("now:library")
                    window = int(round(discover_level / 2))
                    tracklist_uris.append(self.get_common_tracks(self.stats_hour(),window,max_results))

                # infos:library (more recent news podcasts (to be updated))
                elif "infos:library" in content :
                    tracklist_uris.append(self.lastinfos(box,max_results))

                # newnotcompleted:library — pre-filtered in DB, bypass REMOVE in add_tracks
                elif "newnotcompleted:library" in content:
                    remaining = _remaining()
                    if remaining > 0:
                        uri_new = self.get_new_tracks_notread(remaining)
                        if uri_new:
                            _plan_or_add(uri_new, remaining, library_link='o2m:newnotcompleted', bypass_remove_filter=True)

                # newrecent:library — pre-filtered in DB, bypass REMOVE in add_tracks
                elif "newrecent:library" in content:
                    remaining = _remaining()
                    if remaining > 0:
                        days = 60
                        uri_new = self.get_newrecent_tracks(remaining, days)
                        if uri_new:
                            _plan_or_add(uri_new, remaining, library_link='o2m:newrecent', bypass_remove_filter=True)

                # album:local
                elif "albums:local" in content :
                    #list_album = self.mopidyHandler.library.search({'album': ['a']})
                    list_album = self.mopidyHandler.library.get_distinct("albumartist")
                    print(f"List albums{list_album}")
                    random.shuffle(list_album)
                    list_album = list_album[0]['id']
                    print(f"List albums{list_album}")
                    #list_album = list_album[0]['id']
                    if len(list_album)>0:
                        tracklist_uris.append(uri_new)
                        #self.add_tracks(box, uri_new, max_results) # Envoie les uris en lecture
                        print(f"Adding : {uri_new} tracks")
                        content += 1

                # albums:spotify — direct call to carry the selected album/artist as library_link
                elif "albums:spotify" in content :
                    remaining = _remaining()
                    if remaining > 0:
                        if (random.choice([1,2])) == 1:
                            uris, source = self.spotifyHandler.get_my_albums_tracks(1, 0, return_source=True)
                        else:
                            # An artist is a body of work, not a record: its pool is
                            # drawn from like a spotify:artist: line, not played in order.
                            uris, source = self.spotifyHandler.get_my_artists_tracks(1, 0, return_source=True)
                            if uris:
                                uris = self._expand_pick(uris, remaining, energy, valence, discover_level,
                                                         exclude_hidden=(getattr(box, 'option_type', '') not in ('hidden', 'trash')),
                                                         only_new=self._is_new_box(box))
                        if uris:
                            _plan_or_add(uris, remaining, library_link=source or '')

                # Autos mode (to be optimized with the above code)
                elif "auto:library" in content:
                    tracklist_uris.append(self.tracklistfill_auto(box,max_results,discover_level))

                elif "auto_simple:library" in content:
                    tracklist_uris.append(self.tracklistfill_auto(box,max_results,discover_level,'simple'))

                elif "infos:library" in content:
                    tracklist_uris.append(self.lastinfos(box,max_results))

                # Unfinished podcasts
                elif "podcasts:unfinished" in content:
                    uris = self.dbHandler.get_uris_podcasts_notread(max_results, discover_level)
                    if uris:
                        tracklist_uris.append(uris)

                # Radio France (OpenAPI). 'rf:show:<page url>' = one show, latest
                # unheard episodes; 'rf:sujet:<theme|tag>' (alias 'rf:subject:')
                # = a DYNAMIC box, whatever the stations published on that
                # subject over the API's 7-day window. RF's RSS is broken
                # server-side, so both expand through the API into plain https
                # mp3 URIs, which mopidy plays directly.
                elif content.strip().startswith('rf:'):
                    rf_line = content.strip()
                    if rf_line.startswith('rf:show:'):
                        tracklist_uris.append(
                            self.rf_show_episodes(rf_line[len('rf:show:'):], max_results))
                    elif rf_line.startswith(('rf:sujet:', 'rf:subject:')):
                        if rf_line in _rf_done:
                            tracklist_uris.append((_rf_done[rf_line] or [])[:max_results])
                        else:
                            value, _sep, stations = rf_line.split(':', 2)[2].partition('@')
                            picked = [rf.STATIONS.get(x.strip().lower(), x.strip().upper())
                                      for x in stations.split(',') if x.strip()]
                            tracklist_uris.append(
                                self.rf_subject_episodes(value.strip(), max_results, picked or None))

                # web:<url> — experimental: read a web page, play what it holds.
                # 'xp:' is the prefix this shipped under for a few days; still read,
                # never written (see webmedia.LEGACY_PREFIX).
                # Shares the box budget between several pages exactly as the feeds
                # above do: one replay listing holding three hour-long conferences
                # must not crowd out the other lines of the box.
                elif content.strip().startswith(('web:', 'web:')):
                    _share = max(1, round(_web_budget / _web_left)) if _web_left > 0 else max_results
                    _got = self.web_page_tracks(
                        box, webmedia.media_url(content.strip()), _share)
                    _web_left = max(0, _web_left - 1)
                    _web_budget = max(0, _web_budget - len(_got or []))
                    tracklist_uris.append(_got)

                # Podcast channel
                elif "podcast+" in content and "#" not in content:
                    print(f"Podcast channel : {content}")
                    self.update_stat_raw(content)
                    _share = max(1, round(_pod_budget / _pod_left)) if _pod_left > 0 else max_results
                    _got = self.add_podcast_from_channel(box, content, _share)
                    _pod_left = max(0, _pod_left - 1)
                    _pod_budget = max(0, _pod_budget - len(_got or []))
                    tracklist_uris.append(_got)
                    # On doit rechercher un index de dernier épisode lu dans une bdd de statistiques puis lancer les épisodes non lus
                    # tracklist_uris += self.get_unread_podcasts(shows)

                # Podcast episode
                elif "podcast+" in content and "#" in content:
                    feedurl = content.split("+")[1]
                    tracklist_uris.append(self.get_podcast_from_url(feedurl))

                # Podcast:channel
                elif "podcasts:channel" in box.data:
                    self.update_stat_raw(box.data)
                    #self.add_podcast_from_channel(box,content,max_results)
                    tracklist_uris.append(self.add_podcast_from_channel(box,box.data,max_results))    

                # Spotify
                elif "spotify" in content:
                    #print ([data])
                    #self.update_stat_raw([data])
                    media_parts = content.split(":")
                    if media_parts[1] == "artist":
                        # Smart only: expand the artist's cached tracks and stochastically pick.
                        cached = self.dbHandler.get_artist_track_uris(media_parts[2]) if smart else None
                        if cached:
                            tracklist_uris.append(_from_line(self._expand_pick(cached, max_results, energy, valence, discover_level, exclude_hidden=self._named_line_exclusion(box), only_new=self._is_new_box(box)), content.strip()))
                        else:
                            # Basic / cache-miss: legacy top + all tracks (may hit the API)
                            tracks_uris = self.spotifyHandler.get_artist_top_tracks(media_parts[2])  # 10 tops tracks of artist
                            tracklist_uris.append(_from_line(self.spotifyHandler.get_artist_all_tracks(media_parts[2], limit=max(1, max_results - 10)), content.strip()))  # all tracks of artist with no specific order
                    elif media_parts[1] == "album":
                        # Smart only: expand album sub-tracks from AlbumTrack and stochastically pick.
                        cached = self.dbHandler.get_album_tracks(media_parts[2]) if smart else None
                        if cached:
                            tracklist_uris.append(_from_line(self._expand_pick(cached, max_results, energy, valence, discover_level, exclude_hidden=self._named_line_exclusion(box), only_new=self._is_new_box(box)), content.strip()))
                        else:
                            tracklist_uris.append(content)  # basic: raw URI, Mopidy resolves the whole album
                    elif media_parts[1] == "playlist":
                        if smart:
                            # Cache playlist content if not already fresh (cache-first, 1 API call max)
                            self.spotifyHandler.cache_playlist_by_id(media_parts[2])
                            cached = self.dbHandler.get_playlist_track_uris(media_parts[2])
                        else:
                            cached = None
                        if cached:
                            tracklist_uris.append(_from_line(self._expand_pick(cached, max_results, energy, valence, discover_level, exclude_hidden=self._named_line_exclusion(box), only_new=self._is_new_box(box)), content.strip()))
                        else:
                            tracklist_uris.append(content)  # basic: raw URI, Mopidy resolves the whole playlist
                    else:
                        tracklist_uris.append(content)

                # Other contents in the playlist
                else : 
                    if "playlist" in content: self.update_stat_raw(content)
                    tracklist_uris.append(content)  # Recupère l'uri de chaque track pour l'ajouter dans une liste

            if _open is not None:
                self.progress.got(_line_step, _counts() - _open)   # the last line

            #print (f"AUTO : Box : {tracklist_uris}")
            #tracklist_uris = util.flatten_list(tracklist_uris)

        return tracklist_uris  

    def lastinfos(self,box,max_results):
        # The French broadcast grid below is in local time, so ask for it that way
        # rather than trusting the container's clock (see bdir.local_now).
        _now = bdir.local_now()
        hour = _now.hour
        minute = _now.minute
        day = datetime.datetime.today().weekday() #0 : Monday - 6 : Sunday
        info_url = ""
        print (f"infos:library {day} {hour} {minute}")
        #Week
        if day < 5:
            if hour <= 7 : info_url = "rss_10055.xml" #FC 7h
            if hour ==8 and minute <= 20 : info_url = "rss_10055.xml" #FC 7h30
            if (hour == 8 and minute > 20) or (hour >=9 and hour < 14) : info_url = "rss_12495.xml" #FI 8h
            #if hour >= 10 and hour < 14: info_url= "rss_12735.xml" #FI 9h
            if hour >= 14 and hour < 19: info_url = "rss_11673.xml" #FI 13h
            if (hour == 18 and minute > 20): info_url = "rss_11731.xml" #FI 18h
            if (hour == 19 and minute > 20) or hour >= 20 : info_url = "rss_11736.xml" #FI 19h
            if hour < 8 and day == 0: info_url = "rss_18911.xml" #FI Week end 19h
        #Week-end
        else:
            if (hour >= 8 and hour < 10) : info_url = "rss_18835.xml" #FI Week end 7h
            if (hour >= 10 and hour < 14) or (hour == 9 and minute >= 25): info_url= "rss_12735.xml" #FI 9h
            if hour >= 14 and hour <= 19: info_url = "rss_18909.xml" #FI Week end 13h
            #if hour >= 14 and hour <= 19: info_url = "rss_12735.xml" #FI Week end 13h
            if ((hour == 18 and minute > 20) and hour < 20) or (hour <= 9 and day == 6) : info_url = "rss_18910.xml" #FI Week end 18h
            if (hour == 19 and minute > 20)  or (hour <= 9 and minute < 25) or hour > 19: info_url = "rss_18911.xml" #FI Week end 19h
            if  day == 5 and ((hour < 9) or (hour == 9 and minute < 25)) : info_url = "rss_11736.xml" #FI 19h
        
        try:
            if info_url != "":
                info_url = "podcast+https://radiofrance-podcast.net/podcast09/" + info_url + "?max_results=1"
                print (info_url)
                # The latest edition or nothing: once it has been heard, the one
                # behind it is yesterday's.
                tracklist_uris = self.add_podcast_from_channel(box,info_url, max_results, latest_only=True)
                return tracklist_uris
        except Exception as val_e: 
            print(f"Erreur : {val_e}")
            #return []

    def web_page_tracks(self, box, page_url, max_results):
        """`web:<url>` — whatever a web page holds that o2m can play.

        The experimental line. Every other source announces what it is; a page
        announces nothing, so this one goes and looks (see `webmedia`). What
        comes back already wears the right uri: a YouTube video as `yt:video:`,
        an mp3 as itself, an RSS feed expanded through the normal podcast path,
        and only what nothing else can carry stays `web:`.

        The page is registered as a CHANNEL. That is not bookkeeping — it is
        where the Referer lives, without which an embed-only Vimeo is refused,
        and it is what lets the panel name the source instead of showing a url.
        """
        page_url = (page_url or '').strip()
        if not page_url:
            return []
        found = webmedia.find_media(page_url, limit=max(10, max_results or 10))
        items = found.get('items') or []
        if found.get('reason'):
            # 'challenge' is worth its own sentence: the page was not empty, we
            # were refused. No header gets past it, so there is nothing to retry.
            print(f"web: {page_url} -> {found['reason']}"
                  + (" (the site refuses automated readers)" if found['reason'] == 'challenge' else ""))
            return []

        try:
            self.dbHandler.upsert_podcast_channel(
                page_url, 'web', title=found.get('title') or page_url, url=page_url)
        except Exception as e:
            print(f"web: channel {page_url}: {e}")

        uris, episodes = [], []
        for it in items:
            uri = it['uri']
            # A feed found on the page is a podcast, not a one-off: hand it to the
            # subsystem that knows about episodes, resume and unread.
            if uri.startswith('podcast+'):
                uris += self.add_podcast_from_channel(box, uri, max_results) or []
                continue
            self._web_pages[uri] = page_url
            uris.append(uri)
            # The row is opened WITHOUT a name on purpose. What the page calls a
            # link ("Lire le replay …") is a button label, not a title, and
            # upsert_episodes never overwrites a name once set — so writing the
            # provisional one here would lock the real title out for good. The
            # extractor knows it ("Les mots des transitions - cycle 8 — Problème
            # systémique") and fills it at resolution, a moment later.
            episodes.append({'uri': uri, 'name': '', 'length': None, 'day': None})

        if episodes:
            try:
                # Classified from the PAGE, like a feed is classified as a whole:
                # the box referencing it is what says 'info' or 'podcast'.
                self.dbHandler.upsert_episodes(
                    episodes, channel_id=page_url,
                    option_type=self._spoken_type_for_uri(page_url))
            except Exception as e:
                print(f"web: store {page_url}: {e}")

        # Same unread rule as every other spoken source: a replay already watched
        # to the end does not come back.
        uris = self._unread_spoken_uris(uris)
        print(f"web: {page_url} -> {len(uris)} playable / {len(items)} found")
        return uris[:max_results] if max_results else uris

    def _fill_line_label(self, line):
        """The name of a box line for the fill's journal, from what is cached: the
        network is never asked, this runs inside the fill."""
        line = (line or '').strip()
        known = self.library_name_cache
        if line.startswith('spotify:playlist:') and line not in known:
            try:
                row = Playlist.get_or_none(Playlist.id == line.split(':')[2].split('?')[0])
                known = {line: row.name} if row and row.name else {}
            except Exception:
                known = {}
        return line_label(line, known)
