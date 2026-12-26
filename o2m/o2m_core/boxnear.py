"""What the listener already plays and has filed nowhere, that is close to a box.

A box is proposed tracks, never given them: nothing enters by itself, the listener adds or
refuses, and each addition changes what the box is and so what is proposed next.

Two measures, tried on 20 of this install's playlists by hiding part of each and looking for
it among everything heard (0.5 is chance, 1 perfect): the tags alone 0.80, the sound alone
0.67, both 0.81. The tags lead, the sound corrects.

- Tags: how much more frequent a tag is in the box than in the rest of what is heard, one
  voice per ARTIST, so that an album in the box does not make the box.
- Sound: the distance to the box's average energy and valence, in the box's own spreads.

The bar is the box itself: a track is proposed when it fits at least as well as half of the
box's own tracks do, each judged without its own artist. A box with no character of its own
(everything, a bit) therefore proposes little, which is the honest answer.

`fits` asks the reverse, which boxes a track is close to. Boxes are compared on the RAW score:
over 460 tracks already filed in 9 boxes, judged as if they were not, the right box came first
58% of the time, against 34% when the score was set against each box's own tracks (a small,
loose box then takes everything) and 12% by chance. Zero is the bar, "more at home here than in
the rest of what is heard": 1.8 boxes proposed a track, the right one among them for 68%.

Pure: the caller hands the rows (database/nearby.py), so the tests run without a database.
"""
import collections
import math

from o2m_core.duplicates import normalize_title

LIMIT = 5
MAX_BOXES = 3
# Below this many artists with tags, a box has no profile to compare with.
MIN_ARTISTS = 6
# A track has to be heard to its end twice: once may be an accident.
MIN_ENDS = 2
MIN_MOODS = 8
# What an unmeasured sound costs, and how far a very distant one may push: from the test above.
SOUND_W, SOUND_FLOOR, SOUND_UNKNOWN = 0.5, -6.0, -0.7
SKIP_W, PLAYS_W = 2.0, 0.2


def _by_artist(rows):
    """{artist: tags}, one voice each. A track with no artist speaks for itself."""
    return {r.get('artist') or r['uri']: r['tags'] for r in rows if r.get('tags')}


class Profile:
    """What sets a box apart from the rest of what is heard."""

    def __init__(self, members, heard):
        inside = {m['uri'] for m in members}
        self.artists = _by_artist(members)
        rest = _by_artist(r for r in heard if r['uri'] not in inside)
        self.n, self.rest_n = len(self.artists), len(rest)
        self.count = collections.Counter(t for ts in self.artists.values() for t in ts)
        self.rest = collections.Counter(t for ts in rest.values() for t in ts)
        pts = [(m['energy'], m['valence']) for m in members
               if m.get('energy') is not None and m.get('valence') is not None]
        self.sound = None
        if len(pts) >= MIN_MOODS:
            axes = []
            for v in zip(*pts):
                mean = sum(v) / len(v)
                axes.append((mean, max(.08, math.sqrt(sum((x - mean) ** 2 for x in v) / len(v)))))
            self.sound = axes

    def weight(self, tag, without=False):
        """The tag's log-odds, box against rest; None when too rare to say anything.
        `without`: as if one artist carrying it were not in the box."""
        # Two tracks of one artist may differ by a guest's tags: the voice kept is one of them.
        c, n = max(0, self.count[tag] - without), self.n - without
        b = self.rest[tag]
        if self.count[tag] + b < 3:
            return None
        inside = (c + b / max(1, self.rest_n)) / (n + 1) or 1e-3
        return math.log(inside * (self.rest_n + 2) / (b + 1))

    def tags(self, row, without=False):
        w = [x for x in (self.weight(t, without) for t in row.get('tags') or ()) if x is not None]
        return sum(w) / math.sqrt(len(w)) if w else None

    def distance(self, row):
        """Squared distance to the box's sound, in its own spreads; None unmeasured."""
        if not self.sound or row.get('energy') is None or row.get('valence') is None:
            return None
        return sum((x - m) ** 2 / s ** 2
                   for x, (m, s) in zip((row['energy'], row['valence']), self.sound))

    def score(self, row, without=False):
        t = self.tags(row, without)
        if t is None:
            return None
        d = self.distance(row)
        return t + (SOUND_UNKNOWN if d is None else SOUND_W * max(-d / 2, SOUND_FLOOR))

    def why(self, row):
        """The reasons in data, worded by the page."""
        shared = sorted(((self.weight(t) or 0, t) for t in row.get('tags') or ()
                         if self.count[t] >= 2), reverse=True)
        d = self.distance(row)
        return {'tags': [t for w, t in shared if w > 0][:3],
                'artist': bool(row.get('artist')) and row['artist'] in self.artists,
                'sound': d is not None and d <= 2,
                'plays': row.get('ends') or 0}


def _median(values):
    v = sorted(values)
    return v[len(v) // 2] if v else None


def propose(members, heard, refused=(), limit=LIMIT):
    """(state, items). State: 'ok', or 'small' when the box has too few tagged artists to be
    compared with anything. An item is a row of `heard` with `score` and `why`; one per artist,
    the best first. `heard` rows say `free`: may be proposed at all (filed nowhere, not set
    aside); the others still count in what the box is compared with."""
    p = Profile(members, heard)
    if p.n < MIN_ARTISTS:
        return 'small', []
    bar = _median([s for s in (p.score(m, without=True) for m in members) if s is not None])
    inside = {m['uri'] for m in members}
    # The same song from another record is already in the box.
    songs = {(m.get('artist'), normalize_title(m.get('name'))) for m in members if m.get('name')}
    refused = set(refused)
    best = {}
    for r in heard:
        ends, skips = r.get('ends') or 0, r.get('skips') or 0
        if (not r.get('free') or ends < MIN_ENDS or skips >= ends or r['uri'] in inside
                or r['uri'] in refused or (r.get('artist'), normalize_title(r.get('name'))) in songs):
            continue
        s = p.score(r)
        if s is None or s < bar:
            continue
        s += PLAYS_W * math.log1p(ends) - SKIP_W * skips / (skips + ends)
        a = r.get('artist') or r['uri']
        if a not in best or s > best[a][0]:
            best[a] = (s, r)
    top = sorted(best.values(), key=lambda x: (-x[0], x[1]['uri']))[:limit]
    return 'ok', [dict(r, score=round(s, 3), why=p.why(r)) for s, r in top]


def fits(row, boxes, limit=MAX_BOXES):
    """The boxes a track is close to, best first: [(score, key, why)]. `boxes`: {key: Profile}."""
    out = []
    for key, p in boxes.items():
        s = p.score(row) if p.n >= MIN_ARTISTS else None
        if s is not None and s > 0:
            out.append((round(s, 3), key, p.why(row)))
    return sorted(out, key=lambda x: (-x[0], str(x[1])))[:limit]
