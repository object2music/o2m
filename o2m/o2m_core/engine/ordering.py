"""The order of the queue: shuffles, interleaving voice and music, who plays next."""

import contextlib
import random
import threading

from o2m_core import boxdirectives as bdir, episodeid, selection
from o2m_core.o2mmodels import Track


class OrderingMixin:

    @contextlib.contextmanager
    def _ordering_batch(self):
        """One reordering of the queue per operation, not one per add.

        add_tracks reshuffled the WHOLE queue after the track playing every time
        it added something while another box was active, and Mopidy reorders
        only by moving one entry at a time (~25 ms a move on a Pi 3). An ALL adds
        some fifteen times, a cascade once per line of each included box, so the
        same queue of ~100 entries was reordered again and again: 156 s for an
        ALL on pi2 (2026-11-22), about 100 s of it in those reorders; Auto Family
        took 21 s on an empty queue and 76 s on top of a full one. Each reorder
        was undone by the next, and an ALL then interleaves the lot anyway.

        Inside a batch, an add only shuffles its own new entries (cheap) and
        records that the queue owes a reorder; the outermost owner does it once
        (_flush_order) before its interleave / lead, whose order must come last.
        Reentrant per thread; another thread's fills are left unbatched."""
        me = threading.get_ident()
        if self._order_owner not in (None, me):
            yield
            return
        self._order_owner = me
        self._order_depth += 1
        try:
            yield
        finally:
            self._order_depth -= 1
            if self._order_depth == 0:
                self._order_owner = None
                self._order_pending = False

    def _order_batched(self):
        """True inside a batch held by this thread."""
        return self._order_depth > 0 and self._order_owner == threading.get_ident()

    def _order_nested(self):
        """True inside a batch opened by an OUTER call of this thread: the
        outermost one orders, this one only records what it owes."""
        return self._order_depth > 1 and self._order_owner == threading.get_ident()

    def _take_order_pending(self):
        """Whether a reorder is owed, and clear the debt: the caller pays it."""
        owed, self._order_pending = self._order_pending, False
        return owed

    def _flush_order(self, force=False):
        """The one whole-queue reorder a batch owes, after the track playing. A
        news item standing next keeps its place, as add_tracks put it there."""
        if not (force or self._order_pending):
            return
        self._order_pending = False
        try:
            tl = self.mopidyHandler.tracklist
            length = tl.get_length()
            cur = tl.index()
            start = (cur + 1) if cur is not None else 0
            if start < length:
                nxt = tl.slice(start, start + 1)
                if nxt:
                    owner = (self._track_info.get(nxt[0].tlid) or {}).get('box_id')
                    box = next((b for b in self.activeboxs if b.uid == owner), None)
                    if box is not None and self._live_category(box) == 'info':
                        start += 1
            if length > start + 1:
                self.smart_shuffle_tracklist(start, length)
        except Exception as e:
            print(f"flush_order error: {e}")

    def drop_track_from_tracklist(self, uri):
        """Remove every entry of *uri* from the running tracklist, skipping to the
        next track first when it is the one playing.

        This is what makes a dislike an ACT rather than a preference filed for
        later: the selection will not serve it again, but the copy already queued
        would still play tonight, which is exactly the thing the gesture is asking
        to stop. Matching is done on the CANONICAL uri (get_spotify_uri): Mopidy
        holds a downloaded Spotify track under its file path and an 'web:' item
        under a signed CDN url, so comparing raw uris would silently match nothing
        for the two kinds of content most likely to be disliked."""
        try:
            tl = self.mopidyHandler.tracklist.get_tl_tracks() or []
        except Exception as e:
            print(f"drop_track_from_tracklist: {e}")
            return {'removed': 0, 'skipped': False}
        key = episodeid.item_key(uri)   # the same episode queued from another feed goes too
        doomed = [t for t in tl for c in [self.get_spotify_uri(t.track.uri)]
                  if c == uri or (key and episodeid.item_key(c) == key)]
        if not doomed:
            return {'removed': 0, 'skipped': False}
        skipped = False
        try:
            cur = self.mopidyHandler.playback.get_current_tl_track()
            if cur is not None and any(t.tlid == cur.tlid for t in doomed):
                self.launch_next()
                skipped = True
        except Exception as e:
            print(f"drop_track_from_tracklist skip: {e}")
        try:
            self.mopidyHandler.tracklist.remove({'tlid': [t.tlid for t in doomed]})
        except Exception as e:
            print(f"drop_track_from_tracklist remove: {e}")
            return {'removed': 0, 'skipped': skipped}
        return {'removed': len(doomed), 'skipped': skipped}

    def _upcoming_uris(self):
        """Canonical uris of the track playing and of everything after it."""
        try:
            tl = self.mopidyHandler.tracklist.get_tl_tracks() or []
            idx = self.mopidyHandler.tracklist.index()
            return [self.get_spotify_uri(t.track.uri) for t in tl[idx or 0:]]
        except Exception as e:
            print(f"_upcoming_uris: {e}")
            return []

    def drop_heard_elsewhere(self):
        """Take out of the queue the spoken items finished (or rejected) SINCE they
        were queued. The unread filters only run at fill time, and the database is
        shared: an episode heard on another instance, on a phone offline or through
        another feed stayed queued here for hours.

        Run at each track start, on what comes AFTER it: the item playing is never
        touched, so a row played by hand plays, heard or not. Only what a fill
        queued counts (`queued_at`), and only a listen later than that — an episode
        a box names on purpose, finished long ago, keeps its place."""
        if self.is_filling() or not self._box_lock.acquire(timeout=1):
            return 0                                # the next track start will do it
        try:
            idx = self.mopidyHandler.tracklist.index()
            if idx is None:
                return 0
            queued = {}
            for t in (self.mopidyHandler.tracklist.get_tl_tracks() or [])[idx + 1:]:
                since = (self._track_info.get(t.tlid) or {}).get('queued_at')
                uri = self.get_spotify_uri(t.track.uri)
                if since and episodeid.item_key(uri):
                    queued[t.tlid] = (uri, since)
            done = self.dbHandler.episodes_done([u for u, _ in queued.values()])
            doomed = [tlid for tlid, (u, since) in queued.items()
                      if (done.get(episodeid.item_key(u)) or since) > since]
            if doomed:
                self.mopidyHandler.tracklist.remove({'tlid': doomed})
                for tlid in doomed:
                    self._track_info.pop(tlid, None)
                print(f"queue: {len(doomed)} spoken item(s) heard since they were queued, removed")
            return len(doomed)
        except Exception as e:
            print(f"drop_heard_elsewhere: {e}")
            return 0
        finally:
            self._box_lock.release()

    def _shuffle_start(self, start_index):
        """A shuffle never reaches the track playing or anything before it.

        Callers compute the slice from an index read BEFORE their adds, and a fill
        can take tens of seconds: if the track ends meanwhile, the next one plays
        from inside the slice, and reordering it moved it — say from 9 to 40 —
        so playback carried on from 41 and the 31 tracks put before it were never
        heard (o2m_1, 2026-10-20, an ALL filled across a track change)."""
        s = start_index if start_index is not None else 0
        try:
            cur = self.mopidyHandler.tracklist.index()
        except Exception:
            cur = None
        return max(s, cur + 1) if cur is not None else s

    # Shuffling the tracklist
    def shuffle_tracklist(self, start_index, stop_index):
        try:
            s = self._shuffle_start(start_index)
            if stop_index is None or stop_index - s > 1:
                self.mopidyHandler.tracklist.shuffle(s, stop_index)
        except:
            print(f"error")

    def smart_shuffle_tracklist(self, start_index, stop_index):
        """Default ordering: popularity-weighted reorder of the tracklist slice
        [start,stop). Temperature follows discover_level — low DL surfaces popular
        tracks first, DL=10 → uniform (identical to a plain random shuffle). Before
        the first popularity recompute (all scores NULL) weights are uniform, so
        behaviour matches the previous shuffle. Any failure falls back to it."""
        try:
            s = self._shuffle_start(start_index)
            tl = self.mopidyHandler.tracklist.get_tl_tracks()
            slice_tl = tl[s:stop_index]
            if len(slice_tl) <= 1:
                return
            self._apply_tl_order(s, slice_tl, self._smart_order(slice_tl), 'smart_shuffle')
        except Exception as e:
            print(f"smart_shuffle error: {e}; falling back to plain shuffle")
            self.shuffle_tracklist(start_index, stop_index)

    def _smart_order(self, slice_tl):
        """The popularity-weighted order of `slice_tl` (tlids), computed in
        memory: smart_shuffle_tracklist applies it, interleave_tracklist folds it
        into its own pass so a fill's end costs one reorder, not two."""
        uris = [t.track.uri for t in slice_tl]
        pop = {}
        try:
            for r in (Track.select(Track.uri, Track.popularity)
                          .where(Track.uri << uris).namedtuples()):
                if r.popularity is not None:
                    pop[r.uri] = r.popularity
        except Exception as e:
            print(f"smart_shuffle lookup error: {e}")
        # Temperature: DL=0 → k=2 (favor popular), DL=5 → 1, DL=10 → 0 (uniform)
        k = max(0.0, (10 - self.discover_level) / 5.0)
        # Efraimidis-Spirakis weighted order over tl_tracks (NULL → neutral 0.5)
        keyed = []
        for t in slice_tl:
            w = pop.get(t.track.uri, 0.5) ** k
            if w <= 0:
                w = 1e-9
            keyed.append((random.random() ** (1.0 / w), t.tlid))
        keyed.sort(reverse=True)
        return [tlid for _, tlid in keyed]

    def _apply_tl_order(self, s, slice_tl, ordered, who):
        """Reorder the tracklist slice starting at `s` to `ordered` (tlids), with
        selection-style moves mirrored locally."""
        cur = [t.tlid for t in slice_tl]
        for p, desired in enumerate(ordered):
            c = cur.index(desired, p)
            if c != p:
                # The moves take a while: if playback has stepped into the
                # slice since, stop here rather than move the track playing.
                now = self.mopidyHandler.tracklist.index()
                if now is not None and now >= s:
                    print(f"{who}: playback reached the slice, stopped after {p} moves")
                    return
                self.mopidyHandler.tracklist.move(s + c, s + c + 1, s + p)
                cur.insert(p, cur.pop(c))

    def interleave_tracklist(self, shuffle_first=False):
        """Alternate the types of what is queued after the track playing — music,
        podcast, info, radio — by the category of the box each entry belongs to
        (selection.interleave). The fills shuffle by popularity, which knows
        nothing of types: spoken items carry no score and drew together, six or
        seven in a row at the head of an ALL. A news item standing next keeps its
        place: it was put there on purpose (add_tracks)."""
        try:
            s = self._shuffle_start(0)
            tl = self.mopidyHandler.tracklist.get_tl_tracks()
            slice_tl = tl[s:]
            if len(slice_tl) <= 2:
                if shuffle_first:
                    self.smart_shuffle_tracklist(s, None)
                return
            cat_of = {b.uid: self._live_category(b) for b in list(self.activeboxs or [])}
            def cat(t):
                info = self._track_info.get(t.tlid) or {}
                return cat_of.get(info.get('box_id')) or 'music'
            cats = [(t.tlid, cat(t)) for t in slice_tl]
            lead = []
            if cats[0][1] == 'info':
                lead, cats = [cats[0][0]], cats[1:]
            if shuffle_first:
                # The fill's owed reorder (_flush_order), folded into this pass:
                # the popularity order sets each category's own sequence, the
                # interleave then spreads the categories — one set of moves.
                by_tlid = dict(cats)
                body = [t for t in slice_tl if t.tlid in by_tlid]
                cats = [(tlid, by_tlid[tlid]) for tlid in self._smart_order(body)]
            if len({c for _, c in cats}) < 2:
                if shuffle_first:
                    self._apply_tl_order(s, slice_tl, lead + [t for t, _ in cats], 'smart_shuffle')
                return
            ordered = lead + selection.interleave(cats)
            self._apply_tl_order(s, slice_tl, ordered, 'interleave')
        except Exception as e:
            print(f"interleave_tracklist error: {e}")

 
    def lead_unfinished(self, arrived):
        """Put one unfinished item at the head of what is queued, when the boxes that
        just `arrived` include a spoken one on the smart order holding one
        (bdir.is_spoken_smart, selection.lead_move).

        The last box to arrive decides, and nothing more: a later fill reshuffles
        the queue and the lead goes with it, a podcast box put down last takes the
        head over whatever came before, and ALL has the last word on its own fills
        (all_on). A cascade arrives whole: its parent's shuffle runs after its
        children's fills, so the children count as arriving with it."""
        try:
            boxes = list(self.activeboxs or [])
            known = {b.uid: b for b in boxes + list(arrived)}
            uids = {b.uid for b in arrived}
            while True:
                kids = {u for u in known if self._box_parent.get(u) in uids} - uids
                if not kids:
                    break
                uids |= kids
            spoken = {u for u in uids if bdir.is_spoken_smart(
                getattr(known[u], 'data', ''), getattr(known[u], 'option_type', ''),
                getattr(known[u], 'option_sort', None))}
            if not spoken:
                return
            cat_of = {b.uid: self._live_category(b) for b in boxes}
            tl = self.mopidyHandler.tracklist
            s = self._shuffle_start(0)
            queued = tl.get_tl_tracks()[s:]
            entries = []
            for t in queued:
                owner = (self._track_info.get(t.tlid) or {}).get('box_id')
                # Mopidy holds a cached item under its file and a web: one under a
                # signed url: the stats are on the canonical uri.
                entries.append((self.get_spotify_uri(t.track.uri) if owner in spoken else None,
                                cat_of.get(owner) or 'music'))
            unfinished = self.dbHandler.unfinished_among(
                [u for u, _ in entries if u], self.discover_level)
            move = selection.lead_move(entries, unfinished)
            if move:
                tl.move(s + move[0], s + move[0] + 1, s + move[1])
                print(f"Unfinished first: {entries[move[0]][0]}")
        except Exception as e:
            print(f"lead_unfinished error: {e}")
