"""The mood and the discover level: who decides them for a box, and applying a change."""

import datetime

from o2m_core import boxdirectives as bdir
from o2m_core.o2mmodels import Box


class DialsMixin:

    def note_ui_override(self, what):
        """Record a dial gesture ('dl' or 'mood') as the newest intent."""
        self._ui_touched_at[what] = datetime.datetime.now()

    def note_box_activation(self):
        """Record that an object was PUT DOWN — a fresh intent that outranks the
        dials again.

        Deliberately not called from box_action: eight internal paths go through
        that (cascade includes, every reload, applying a mood), so stamping there
        made a rebuild count as a new activation and the dial gesture that caused
        the rebuild lost to the box it was meant to override."""
        self._box_activated_at = datetime.datetime.now()

    def ui_override_active(self, what):
        """Does the dial still outrank the active box for this setting?"""
        t = self._ui_touched_at.get(what)
        if t is None:
            return False
        return self._box_activated_at is None or t > self._box_activated_at

    def effective_mood(self, box):
        """(energy, valence) for a fill, by the settled precedence:
        dial gesture newer than the activation, else a box directive (a matching
        time window beats an unconditional line), else the box column, else the
        session default."""
        if self.ui_override_active('mood'):
            return self.mood_energy, self.mood_valence
        d = bdir.read_directives(getattr(box, 'data', '') or '')
        energy = d['energy']
        valence = d['valence']
        if energy is None:
            energy = getattr(box, 'option_energy', None)
        if valence is None:
            valence = getattr(box, 'option_valence', None)
        if energy is None or valence is None:
            parent = self._parent_box(box)
            if parent is not None:
                pe, pv = self.effective_mood(parent)
                if energy is None:
                    energy = pe
                if valence is None:
                    valence = pv
        if energy is None:
            energy = self.mood_energy
        if valence is None:
            valence = self.mood_valence
        return energy, valence

    def effective_dl(self, box):
        """Discover level for a fill, same precedence as effective_mood."""
        if self.ui_override_active('dl') or self.discover_level_on:
            return self.discover_level
        dl = bdir.read_directives(getattr(box, 'data', '') or '')['dl']
        if dl is None:
            dl = getattr(box, 'option_discover_level', None)
        if dl is None:
            parent = self._parent_box(box)
            if parent is not None:
                dl = self.effective_dl(parent)
        if dl is None:
            dl = self.discover_level
        return int(dl)

    def apply_mood_settings(self):
        """Apply a mood / discover-level change coming from the interface.

        Only the boxes whose content DEPENDS on the mood or the discover level are
        rebuilt (bdir.depends_on_mood): the AUTO mixes, a `tag:`, a Spotify artist,
        album or playlist on the smart path. A box of fixed content — an album in
        order, a radio, a feed, a bulletin — would come back identical, and
        rebuilding it only stopped the music for nothing. It used to be all or
        nothing: one `auto:` box active and EVERY music box was emptied and
        refilled; none, and not even a tag box followed the dials.

        And the track being played is kept. The rest of a rebuilt box's tracks
        are replaced; the new ones follow it, so the change is heard from the next
        track on instead of cutting the one playing.

        - Some active box depends on the mood → those boxes are refilled with the
          new settings, everything else stays in place. Returns tracks added.
        - Music box(es) active, none of them mood-driven → no rebuild (-1); the
          new mood biases their future live recommendations.
        - Only spoken/radio boxes active → nothing to rebuild (None): the settings
          are stored for the next Music launch.
        - Nothing active → self-activate the auto box (DB 'auto:library' or a
          simulated fill).
        """
        with self._box_ops_lock():
            if not self.activeboxs:
                box = self.dbHandler.get_box_by_data_contains('auto:library')
                if box is not None:
                    self.activeboxs.append(box)
                    self.box_action(box)
                else:
                    fallback = self.dbHandler.get_box_by_option_type('new_mopidy') or Box(
                        uid='auto_sim', option_type='new_mopidy', data='auto:library', option_sort=None)
                    self.tracklistfill_auto(fallback, self.max_results, self.discover_level)
                added = self.mopidyHandler.tracklist.get_length()
                self._start_if_stopped()
                print(f"apply_mood_settings: started the auto mix, added {added} "
                      f"(e={self.mood_energy} v={self.mood_valence} dl={self.discover_level})")
                return max(0, added)

            # A cascade parent is judged on its OWN lines (a `box:` line never
            # depends on the mood) and rebuilt without its includes below: each
            # active child is in activeboxs itself and judged on its own lines.
            # It used to be left out whole, so 'Auto music' — auto:library plus
            # time-windowed includes — put down while its includes were gated
            # off had no active child and its own auto mix never followed the
            # dials (2026-11-26).
            candidates = [b for b in self.activeboxs
                          if self._box_category(getattr(b, 'data', ''), getattr(b, 'option_type', ''))
                          in ('music', 'other')]
            driven = [b for b in candidates
                      if bdir.depends_on_mood(getattr(b, 'data', ''), getattr(b, 'option_sort', None))]
            if not driven:
                if not candidates:
                    print("apply_mood_settings: only spoken/radio boxes active → nothing to rebuild")
                    return None
                print("apply_mood_settings: no active box depends on the mood → no rebuild")
                return -1

            driven_uids = {b.uid for b in driven}
            try:
                before = {t.tlid for t in self.mopidyHandler.tracklist.get_tl_tracks()}
                cur_tlid = self.mopidyHandler.playback.get_current_tlid()
            except Exception:
                before, cur_tlid = set(), None

            # Remove what those boxes had queued — except the track being played,
            # which finishes. Done here rather than through box_action_remove: that
            # is a DEACTIVATION, which stops the playing track and forgets the
            # box's cascade lineage, and these boxes stay active.
            stale = [t for t, info in self._track_info.items()
                     if info.get('box_id') in driven_uids and t != cur_tlid and t in before]
            stale_count = {}
            for t in stale:
                u = self._track_info[t].get('box_id')
                stale_count[u] = stale_count.get(u, 0) + 1
            if stale:
                try:
                    self.mopidyHandler.tracklist.remove({"tlid": stale})
                    for t in stale:
                        self._track_info.pop(t, None)
                except Exception as e:
                    print(f"apply_mood_settings: remove: {e}")
            self.last_box_uid = None   # one_box_changed's NFC "same tag = next song" guard
            for b in driven:
                try:
                    if self._is_cascade(getattr(b, 'data', '')):
                        # Its own lines only, and as many tracks as it had queued:
                        # with its includes gone the budget is no longer shared, so
                        # a full quota would grow the box at every gesture.
                        fields = dict(b.__data__)
                        fields['data'] = bdir.without_includes(fields.get('data') or '')
                        self.box_action(Box(**fields), max_results=stale_count.get(b.uid) or None)
                    else:
                        self.box_action(b)
                except Exception as e:
                    print(f"apply_mood_settings: refill {b.uid}: {e}")

            try:
                after = self.mopidyHandler.tracklist.get_tl_tracks()
            except Exception:
                after = []
            fresh = [t for t in after if t.tlid not in before]
            self._start_if_stopped()

            print(f"apply_mood_settings: rebuilt {len(driven)} of {len(candidates)} music box(es), "
                  f"replaced {len(stale)}, added {len(fresh)}, kept {len(after) - len(fresh)} "
                  f"(e={self.mood_energy} v={self.mood_valence} dl={self.discover_level})")
            return len(fresh)

    def ambient_settings(self, track_uri='', tlid=None):
        """(energy, valence, dl) for what is added AROUND the track being played.

        Several boxes can be active at once with different settings, so there is no
        single ambient mood: the one that applies is the one belonging to the track
        you are actually hearing. Everything added on its heels — the end-of-track
        recommendations — is chosen under those, through the same ladder as the fill
        (see effective_mood / effective_dl), not under a different one.

        Before this, the two disagreed: the recommendation took the owning box's DL
        COLUMN but the SESSION mood, so a box forcing 'calm' filled calm and then had
        neutral tracks appended to it."""
        box = None
        try:
            box = self.get_active_box_for_playback(track_uri or None, tlid)
        except Exception:
            box = None
        if box is None:
            box = self.activeboxs[0] if self.activeboxs else None
        if box is None:
            return self.mood_energy, self.mood_valence, int(self.discover_level)
        e, v = self.effective_mood(box)
        return e, v, self.effective_dl(box)

    def calculate_discover_level(self,track_uri='',push_discover_level=None):
        # Discover level for what is added around a played track. push_discover_level
        # is an explicit caller override; otherwise the ambient settings decide.
        if push_discover_level and not self.discover_level_on:
            return int(push_discover_level)
        return self.ambient_settings(track_uri)[2]
