"""What a fill is doing, told while it does it — and what the queue is made of.

The page's dashboard (static/queuedash.js) reads both. The first half is a small
journal kept in MEMORY: asking it costs neither the database nor Mopidy, which is
the point — during a fill Mopidy is the one that is busy, and a question put to it
would wait behind the very adds it is asked about.

Every figure is one the fill really handled: `examined` counts the candidates a
sampler weighed, `kept` what reached the queue. Nothing here is estimated.
"""
import contextlib
import threading
import time

from o2m_core.cachelayout import source_label
from o2m_core.util import mood_from_energy_valence

MAX_DONE = 60       # steps remembered per fill: a long cascade has some thirty


class FillProgress:
    """Steps are recorded only by a thread that is inside a fill. The same code
    also runs to RESOLVE a box for a device's subscriptions (capture_fill), and
    that must not show on anyone's dashboard."""

    def __init__(self, clock=time.monotonic):
        self._lock = threading.Lock()
        self._clock = clock
        self._threads = {}          # thread id → fills it has open
        self._id = 0
        self._reset()

    def _reset(self):
        self._started = self._clock()
        self._ended = None
        self._target = self._examined = self._kept = 0
        self._boxes = []            # names, outermost first
        self._step, self._done = None, []

    def begin(self):
        me = threading.get_ident()
        with self._lock:
            if not self._threads:
                self._id += 1
                self._reset()
            self._threads[me] = self._threads.get(me, 0) + 1

    def end(self):
        me = threading.get_ident()
        with self._lock:
            left = self._threads.get(me, 0) - 1
            if left > 0:
                self._threads[me] = left
                return
            self._threads.pop(me, None)
            if not self._threads:
                self._close_step()
                self._boxes, self._ended = [], self._clock()

    def _mine(self):
        return threading.get_ident() in self._threads

    def _close_step(self):
        if self._step:
            self._done = (self._done + [self._step])[-MAX_DONE:]
        self._step = None

    def enter_box(self, name, target):
        """A box starts filling. Only the outermost one adds to the target: an
        included box fills a share of its parent's."""
        with self._lock:
            if not self._mine():
                return
            if not self._boxes:
                self._target += max(0, int(target or 0))
            self._boxes.append(name or 'Box')
            self._close_step()

    @contextlib.contextmanager
    def nesting(self):
        """Around one box's fill: leaves the box stack as it found it, whatever
        happened inside — a box that raised must not become its neighbour's parent."""
        depth = len(self._boxes)
        try:
            yield
        finally:
            with self._lock:
                if self._mine() and len(self._boxes) > depth:
                    del self._boxes[depth:]
                    self._close_step()

    def step(self, source, target=0):
        """Open a step, closing the one before. Returns it, for `got`."""
        with self._lock:
            if self._mine():
                self._close_step()
                self._step = {'box': self._boxes[-1] if self._boxes else '', 'source': source or '',
                              'target': max(0, int(target or 0)), 'examined': 0, 'got': 0}
                return self._step

    def examined(self, n):
        with self._lock:
            if self._mine():
                self._examined += n
                if self._step:
                    self._step['examined'] += n

    def got(self, step, n):
        """Tracks a box line came back with, before they are queued. Ignored once
        another step has opened: an `auto:` line's own buckets count theirs."""
        with self._lock:
            if step is not None and step is self._step and n > 0:
                step['got'] = max(step['got'], n)

    def kept(self, n, count=True):
        """`n` tracks reached the queue. count=False: they replaced as many."""
        with self._lock:
            if self._mine():
                if count:
                    self._kept += n
                if self._step:
                    self._step['got'] += n

    def snapshot(self):
        with self._lock:
            return {'id': self._id, 'busy': bool(self._threads),
                    'elapsed': round((self._ended or self._clock()) - self._started, 1) if self._id else 0,
                    'target': self._target, 'examined': self._examined, 'kept': self._kept,
                    'step': dict(self._step) if self._step else None,
                    'done': [dict(s) for s in self._done]}


# The patterns of a box line (see "Box Data" in CLAUDE.md), as a person reads them.
_LINE_NAMES = (
    ('auto', 'Auto mix'), ('spotify:library', 'Library'), ('o2m:favorites', 'Favorites'),
    ('spotify:favorites', 'Favorites'), ('newrecent:', 'Recent additions'),
    ('newnotcompleted:', 'Not finished'), ('now:', 'Habits'), ('herenow:', 'Habits'),
    ('albums:', 'Albums & artists'), ('podcasts:unfinished', 'Unfinished'),
    ('podcasts:channel', 'Podcasts'), ('infos:', 'News bulletin'), ('meta_', 'All boxes of a kind'),
    ('rf:show:', 'Radio France show'), ('podcast+', 'Podcast'), ('web:', 'Web page'), ('xp:', 'Web page'),
    ('spotify:playlist:', 'Playlist'), ('spotify:album:', 'Album'), ('spotify:artist:', 'Artist'),
    ('spotify:track:', 'Track'), ('yt:', 'YouTube'), ('youtube:', 'YouTube'),
    ('recommendation', 'Recommendations'), ('http', 'Radio'), ('tunein:', 'Radio'),
)


def line_label(line, known=None):
    """A box line's name: the one already known for it (`known`: line → name), else
    what kind it is."""
    line = (line or '').strip()
    name = (known or {}).get(line) or ''
    name = name.split(':', 1)[-1].strip() if name.startswith(('playlist:', 'album:', 'artist:')) else name
    if name and not name.startswith('spotify:'):
        return name
    if line.startswith('tag:'):
        return 'Tag ' + line[4:].strip()
    if line.startswith(('rf:sujet:', 'rf:subject:')):
        return 'Subject ' + line.split(':', 2)[2].partition('@')[0].strip()
    for prefix, label in _LINE_NAMES:
        if line.startswith(prefix):
            return label
    return 'Local files' if line.startswith(('local:', 'm3u:', 'file:')) else 'Source'


STATUSES = ('library', 'new', 'favorites', 'incoming', 'podcast', 'info', 'hidden', 'trash')


def status_of(option_type, kind):
    """The dashboard's status: what the tracklist rows call it, with radios apart
    and everything the page has no colour for under `other`."""
    if kind == 'radio':
        return 'radio'
    ot = (option_type or '').strip().lower()
    ot = {'normal': 'library', 'new_mopidy': 'new', '': 'new' if kind == 'music' else 'podcast'}.get(ot, ot)
    return ot if ot in STATUSES else 'other'


MOODS = ('calm', 'energetic', 'dark', 'happy')


def mood_of(stat, kind):
    """A track's mood, from its place on the plane when it has no word for it. None:
    voice, a radio, or music not tagged (`_` = asked, nothing found)."""
    if kind != 'music' or stat is None:
        return None
    return stat.mood if stat.mood in MOODS else mood_from_energy_valence(stat.energy, stat.valence)


def source_of(info, in_library, box_name):
    """Where a queued track came from: the AUTO mix's bucket, the playlist, the
    tag — else the box that brought it."""
    info = info or {}
    display = info.get('library_display') or in_library or ''
    label = source_label(info.get('library_link'), info.get('option_type') or '', display)
    if not label or label.startswith(('o2m', 'podcast+', 'http', 'rf_')):
        label = box_name
    if label.startswith('tag '):
        label = 'T' + label[1:]
    return label or 'Added by hand'


def origin_of(info, in_library, uri, kind):
    """What KIND of source brought a queued track, where `source_of` names it: a
    long queue has some twenty names, too many for one line of proportions."""
    if kind == 'radio':
        return 'radio'
    if kind == 'voice':
        return 'spoken'
    info = info or {}
    link, bucket = info.get('library_link') or '', info.get('option_type') or ''
    now = info.get('library_display') or ''
    if (now or in_library) in ('Reco', 'Reco After Track'):
        return 'discovery'
    if link == 'o2m:history':
        return 'habits'
    if link in ('o2m:favorites', 'spotify:favorites'):
        return 'favorites'
    # What this fill displays comes first: the link falls back to the box's first
    # playlist (a tag drawn beside playlists), and the row's may be an older fill's.
    for said in (now, link, in_library or ''):
        for kinds, origin in ((('spotify:playlist', 'playlist:'), 'playlists'),
                              (('spotify:album', 'album:', 'spotify:artist', 'artist:', 'Albums & artists'), 'albums'),
                              (('tag:',), 'tags')):
            if said.startswith(kinds):
                return origin
        if said is link and bucket in ('favorites', 'incoming', 'new'):
            return 'favorites' if bucket == 'favorites' else 'discovery'
    # An activated album or artist may leave no link: its box says what it is.
    if (info.get('box_id') or '').startswith(('obj:spotify:album:', 'obj:spotify:artist:')):
        return 'albums'
    return 'other'


def queue_rows(o2m, now):
    """One row per entry of the queue, in order, and the index being played."""
    from o2m_core.o2mmodels import Track
    tl = o2m.mopidyHandler.tracklist.get_tl_tracks() or []
    uris = {t.tlid: o2m.get_spotify_uri(t.track.uri) for t in tl}
    stats = {}
    if uris:
        for s in Track.select(Track.uri, Track.option_type, Track.read_count, Track.last_read_date,
                              Track.popularity, Track.duration_ms, Track.in_library, Track.name,
                              Track.mood, Track.energy, Track.valence
                              ).where(Track.uri << list(set(uris.values()))):
            stats[s.uri] = s
    names, rows = {}, []
    for t in tl:
        uri, info = uris[t.tlid], o2m._track_info.get(t.tlid) or {}
        s = stats.get(uri)
        kind = ('radio' if o2m.is_radio_uri(uri) else 'voice' if o2m._is_spoken_uri(uri) else 'music')
        uid = info.get('box_id')
        if uid not in names:
            names[uid] = (o2m.box_label(uid) or '') if uid and uid != 'mopidy_box' else ''
        played = bool(s and s.read_count)
        rows.append({
            'tlid': t.tlid, 'uri': uri, 'name': t.track.name or (s.name if s else '') or '', 'kind': kind,
            'status': status_of((s.option_type if s else '') or info.get('option_type'), kind),
            'source': source_of(info, s.in_library if s else '', names[uid]), 'box': names[uid],
            'origin': origin_of(info, s.in_library if s else '', uri, kind),
            'mood': mood_of(s, kind),
            # Days since the last play; None = never played.
            'days': max(0, (now - s.last_read_date).days) if played and s.last_read_date else (0 if played else None),
            'pop': round(s.popularity, 2) if s and s.popularity is not None and kind == 'music' else None,
            'ms': 0 if kind == 'radio' else int(t.track.length or (s.duration_ms if s else 0) or 0)})
    return {'index': o2m.mopidyHandler.tracklist.index(), 'items': rows}
