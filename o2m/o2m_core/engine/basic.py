"""The Basic view's four categories, and ALL."""

import contextlib
import random

from o2m_core import boxdirectives as bdir, virtualbox as vbox


class BasicMixin:

#TRACKLIST APPEND / MANAGEMENT 
    
    #Tracklist filling from box
#BASIC CATEGORIES (shared by /api/basic_boxes, /api/basic_toggle and the meta_* box patterns)
    _META_PATTERNS = {'meta_podcasts': 'podcast', 'meta_infos': 'info', 'meta_radios': 'radio'}
    @staticmethod
    def _content_lines(data):
        """A box's lines as classification reads them: `#` lines dropped (a
        disabled stream or include is not there), time windows stripped (a box's
        category does not change with the hour), block braces gone."""
        return [p.strip() for _, p in bdir.iter_lines(data or '')
                if p and not p.strip().startswith('#')]

    @classmethod
    def _is_cascade(cls, data):
        return any(l.startswith('box:') for l in cls._content_lines(data))

    def _box_category(self, data, option_type):
        """Classify any box (pinned or not) into a basic-view category, given its
        data/option_type. 'music' = an AUTO box (an `auto:` line) — even when it
        also includes other boxes: a cascade that holds the auto mix IS the music
        source, and excluding it left the Music actuator with nothing to drive
        (the install's 'Auto music' gained time-windowed includes and vanished
        from Basic). None = any other cascade or meta scenario box (not a direct
        source of any kind — leave it alone). 'other' = a direct, non-cascade box
        that isn't podcast/info/radio (e.g. a plain library/new box) — not one of
        the 4 actuators' fill sources, but counted as music when the actuators
        read what is ON, and swept up by Music OFF's catch-all (see meta_remove)
        so it doesn't get orphaned once activated some other way (Full view, NFC,
        cascade). Commented lines are ignored throughout.

        'radio' is the box's TYPE (option_type='radio', migration v35), set by
        hand like podcast and info. It used to be guessed from the content — any
        line looking like a stream — so a playlist box holding one stream
        ("P Vava": a playlist + Mon Petit France Inter, typed hidden) was a
        radio, and ALL drew it as the Radio source about one time in three."""
        lines = self._content_lines(data)
        if any(l.startswith('auto:') for l in lines):
            return 'music'
        if any(l.startswith('box:') or l.startswith('meta_') for l in lines):
            return None
        if option_type == 'podcast':
            return 'podcast'
        if option_type == 'info':
            return 'info'
        if option_type == 'radio':
            return 'radio'
        return 'other'

    def _live_category(self, box):
        """The actuator an ACTIVE box lights: its category, 'other' counting as
        music — the same rule Music OFF already applied when sweeping."""
        cat = self._box_category(getattr(box, 'data', ''), getattr(box, 'option_type', ''))
        return 'music' if cat == 'other' else cat

    def active_categories(self):
        """Which of the four actuators are ON, read from what is actually active —
        not from the pinned boxes of each category. A playlist box put down from
        the Full view, an album, the children of a cascade: each lights the tile
        that would switch it off. Internal boxes (`mopidy_box`, which joins as
        soon as anything plays) light nothing."""
        out = set()
        for b in list(self.activeboxs or []):
            if getattr(b, 'uid', None) in vbox.INTERNAL_UIDS:
                continue
            c = self._live_category(b)
            if c in self._ALL_CATS:
                out.add(c)
        return out

    def get_basic_categories(self):
        """Pinned boxes grouped into the basic-view categories (direct sources only).
        music: data has an 'auto:' line · podcast/info/radio: by option_type. Cascade boxes ('box:' lines), meta boxes
        ('meta_*' lines) and anything else uncategorized ('other') are excluded —
        they are scenarios or not a fill source, not one of the 4 direct sources."""
        cats = {'music': [], 'podcast': [], 'info': [], 'radio': []}
        for b in self.dbHandler.get_boxes_pinned():
            cat = self._box_category(b.get('data'), b.get('option_type'))
            if cat in cats:
                cats[cat].append(b)
        return cats

    def _pick_box_by_recency(self, boxes):
        """Recency × chance: rank by last_read_date, halving weights per rank."""
        def ts(b):
            lr = b.get('last_read_date')
            try:
                return lr.timestamp() if hasattr(lr, 'timestamp') else float(lr or 0)
            except Exception:
                return 0
        ranked = sorted(boxes, key=ts, reverse=True)
        weights = [2 ** -i for i in range(len(ranked))]
        return random.choices(ranked, weights=weights, k=1)[0]

    def meta_fill(self, cat, max_results=None):
        """Activate a category's sources within a max_results budget. music/radio
        are single-source (the mood engine sizes itself / a stream is endless) —
        one pick by recency×chance, unchanged. podcast/info activate ALL their
        (not-yet-active) sources at once, each asked for an equal share of the
        budget (limit // N); a source that can't fill its share (e.g. a 1-track
        news box) has its shortfall carried forward and redistributed equally
        across the sources processed after it, so a thin source doesn't leave the
        category under-filled when richer sources could have covered it. Runs
        server-side so an actuator tap is atomic — no client loop to interrupt.
        Locked (reentrant) around the whole read-modify-write of activeboxs: without
        it, tapping two actuators quickly (or racing the check_active_boxes_health
        watchdog) let two threads mutate the shared activeboxs list concurrently —
        a remove() on one thread's stale snapshot could raise/skip while another
        thread's box_action_remove never ran, leaving that box's tracks stuck in
        the tracklist even though the box looked deactivated."""
        with self._box_ops_lock(), self._ordering_batch():
            limit = max_results or self.max_results
            boxes = self.get_basic_categories().get(cat) or []
            if not boxes:
                return 0
            try:
                start = self.mopidyHandler.tracklist.get_length()
            except Exception:
                start = 0

            if cat in ('music', 'radio'):
                # Single-source: one pick by recency×chance, as before.
                pool = [b for b in boxes if not any(a.uid == b['uid'] for a in self.activeboxs)]
                if not pool:
                    return 0
                meta = self._pick_box_by_recency(pool)
                sub = self.dbHandler.get_box_by_uid(meta['uid'])
                if sub is None:
                    return 0
                self.activeboxs.append(sub)
                try:
                    self.box_action(sub)
                except Exception as e:
                    print(f"meta_fill({cat}) on {sub.uid}: {e}")
                if not self._order_nested():   # inside ALL, all_on orders once
                    self.interleave_tracklist(shuffle_first=self._take_order_pending())
                    self.lead_unfinished([sub])
                try:
                    return self.mopidyHandler.tracklist.get_length() - start
                except Exception:
                    return limit

            # Multi-source: equal split across every not-yet-active source, with
            # a running budget so an underfilled source's shortfall rolls forward.
            pool = [b for b in boxes if not any(a.uid == b['uid'] for a in self.activeboxs)]
            if not pool:
                return 0
            # Thinnest sources first. A shortfall only rolls forward, so a thin
            # source served LAST gave its unused places to nobody: the Info
            # actuator (Radio Infos, 25 feeds, then Radio Infos last, a single
            # infos:library bulletin) queued 15 + 1 = 16 of 30. Served first, the
            # bulletin takes its one place and the rich box the 29 left. Fewer
            # content lines is a proxy for fewer items, not a measure — a wrong
            # guess only gives back today's order. Stable sort: ties keep the
            # pinned order.
            subs = [s for s in (self.dbHandler.get_box_by_uid(m['uid']) for m in pool)
                    if s is not None]
            subs.sort(key=lambda s: len([l for l in self._content_lines(s.data)
                                         if not bdir.is_directive(l)]))
            gained_total = 0
            budget = limit
            for i, sub in enumerate(subs):
                share = max(1, round(budget / (len(subs) - i)))
                self.activeboxs.append(sub)
                try:
                    before = self.mopidyHandler.tracklist.get_length()
                except Exception:
                    before = None
                try:
                    self.one_box_changed(sub, max_results=share)
                except Exception as e:
                    print(f"meta_fill({cat}) on {sub.uid}: {e}")
                try:
                    got = self.mopidyHandler.tracklist.get_length() - before if before is not None else share
                except Exception:
                    got = share
                gained_total += got
                budget -= got   # a shortfall (got < share) rolls forward; a surplus tightens the rest
                if budget <= 0:
                    break
            if not self._order_nested():   # inside ALL, all_on orders once
                self.interleave_tracklist(shuffle_first=self._take_order_pending())
                self.lead_unfinished(subs)
            return gained_total

    def meta_remove(self, cat):
        """Deactivate every active box of a category (mirror of meta_fill). See
        meta_fill's docstring for why this needs the same lock.

        Music is the catch-all bucket: it ALSO sweeps up any currently-active box
        that isn't podcast/info/radio/cascade/meta either (checked directly on the
        live box, not just the pinned list, so an unpinned one — Full view, NFC,
        cascade — isn't missed). Without this, a plain library/new-style box
        activated some other way than the Music actuator (e.g. a pinned
        'newnotcompleted:library' box tapped in the Full view's Boxes panel) has
        no category claiming it, so no actuator — including Music OFF — could
        ever remove its tracks; they'd sit in the tracklist forever."""
        with self._box_ops_lock():
            uids = {b['uid'] for b in (self.get_basic_categories().get(cat) or [])}
            # Every active box this actuator shows as ON, pinned or not — the tile
            # must switch off exactly what lit it (active_categories).
            for b in self.activeboxs:
                if self._live_category(b) == cat:
                    uids.add(b.uid)
            removed = 0
            for b in [x for x in self.activeboxs if x.uid in uids]:
                try:
                    if b not in self.activeboxs:
                        continue   # already removed by a concurrent call in this same lock window
                    self.deactivate_box(b)
                    removed += 1
                except Exception as e:
                    print(f"meta_remove({cat}) on {b.uid}: {e}")
            return removed

    # The Basic view's ALL, in the core: the button, /api/basic_all (the IR
    # remote) and a box holding only `meta_all` (an NFC card) are one gesture and
    # must agree on what it does.
    _ALL_CATS = ('music', 'podcast', 'info', 'radio')
    def _all_categories(self):
        """Categories that have at least one box, and the categories now on — read
        from what is active, like the tiles (active_categories): a category can be
        on without a pinned box of its own."""
        cats = {c: b for c, b in self.get_basic_categories().items() if c in self._ALL_CATS and b}
        on = [c for c in self._ALL_CATS if c in self.active_categories()]
        return cats, on

    def all_on(self, max_results=None):
        """Turn on every category not on yet, in a random order (a fixed one
        always opened on music). Returns the categories turned on. Its alternation
        has the last word, over the lead a category's fill may have set."""
        with self._box_ops_lock(), self._ordering_batch():
            cats, on = self._all_categories()
            order = [c for c in cats if c not in on]
            random.shuffle(order)
            for c in order:
                self.meta_fill(c, max_results)
            self.interleave_tracklist(shuffle_first=self._take_order_pending())
            return order

    def toggle_all(self, mode='toggle'):
        """ALL. `toggle`: every category on -> everything off; otherwise the
        categories still off are turned on, then playback started — ALL is lit
        only when everything is on, so a press while it is unlit must never turn
        off what is playing (music alone on used to be switched off). `on` / `off` state the wanted
        result. Categories with no box are left out, as the button leaves them.
        One operation under one hold of the box lock, and a toggle repeated
        within a second (a remote key held down, a card read twice) is dropped."""
        guard = self.trigger('basic_all') if mode == 'toggle' else contextlib.nullcontext(True)
        with guard as go:
            if not go:
                return {'ok': True, 'action': 'ignored', 'reason': 'repeat'}
            with self._box_ops_lock(), self.filling():
                cats, on = self._all_categories()
                all_on = bool(on) and all(c in on for c in cats)
                if mode == 'off' or (mode == 'toggle' and all_on):
                    order = list(on)
                    random.shuffle(order)
                    for c in order:
                        self.meta_remove(c)
                    return {'ok': True, 'action': 'off', 'cats': on}
                turned = self.all_on()
                self.play_or_resume()
                return {'ok': True, 'action': 'on', 'cats': turned}
