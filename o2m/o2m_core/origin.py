"""Who chose a play: the listener, or o2m.

Written on each `stats_raw` row (`origin`), because it cannot be rebuilt later:
`Track.in_library` keeps the LAST source only. It is there to weigh a play, not to
rule it out: a recommendation heard to the end was accepted, less than asked for.

`o2m_core/test_origin.py` covers it, with no Mopidy.
"""

import functools
import threading

ASKED = 'asked'   # named by hand: Play now, Play next
BOX = 'box'       # drawn by a box, an album, an artist or a tag put down
AUTO = 'auto'     # drawn by the AUTO mix
RECO = 'reco'     # a recommendation, after a track or in place of one
RADIO = 'radio'   # recognised on a live radio

_ASKED_MAX = 500

_fill = threading.local()


def auto_mix(fill):
    """Decorator: what `fill` adds, on this thread, comes from the AUTO mix."""
    @functools.wraps(fill)
    def wrapped(*args, **kwargs):
        before = in_auto_mix()
        _fill.auto = True
        try:
            return fill(*args, **kwargs)
        finally:
            _fill.auto = before
    return wrapped


def in_auto_mix():
    return getattr(_fill, 'auto', False)


def note_asked(asked, tl_tracks):
    """Remember entries added by hand: {tlid: uri as Mopidy holds it}. The uri is
    kept because a restarted Mopidy hands out the same tlids again."""
    for t in tl_tracks or []:
        asked[t.tlid] = t.track.uri
    while len(asked) > _ASKED_MAX:
        asked.pop(next(iter(asked)))


def of_play(info, asked, tlid, played_uri):
    """The origin of an entry, or None when nothing says it: a queue that outlived
    an o2m restart, a track added by another Mopidy client."""
    if played_uri and asked.get(tlid) == played_uri:
        return ASKED
    if not info:
        return None
    if info.get('library_display') == 'Reco':
        return RECO
    if info.get('auto'):
        return AUTO
    return BOX if info.get('box_id') else None
