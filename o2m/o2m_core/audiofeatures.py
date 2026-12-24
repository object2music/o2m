"""What a track sounds like, measured on the sound: ReccoBeats, by Spotify id, no key.

The tags (`opentags`) say what people call a track; this says how it plays: energy,
valence, tempo, key and mode. It is asked by SPOTIFY ID, so it reaches the tracks no
artist is known of, which the tags cannot: 13,500 of the 14,760 tracks played here
without a mood (2026-12-24). It knew three in four of them.

One free service, run by one small company, that publishes no rate limit: requests are
few (40 tracks each) and paced, and what it answers is kept in the database, so its end
would cost only the tracks not asked yet. As in `opentags`, `Unavailable` is "no answer",
never "unknown": a track is unknown only when the service answered without it.
"""

import re
import threading
import time

import requests

from o2m_core.opentags import UA, Unavailable

URL = 'https://api.reccobeats.com/v1/audio-features'
BATCH = 40
PAUSE = 1.2          # seconds between two requests
TIMEOUT = 15
DOWN = 1800          # left alone this long after a refusal, unless it says how long

_TRACK = re.compile(r'spotify:track:([0-9A-Za-z]{22})')


# Its middle track -> ours, measured on 720 tracks that had a value from the tags. Its scale
# sits lower: taken as it is, two tracks in five would have read "dark" against one in twenty.
MIDDLE = {'energy': (0.46, 0.54), 'valence': (0.42, 0.57)}


def on_our_scale(name, x):
    """The middle track stays the middle track, 0 stays 0, 1 stays 1; order is kept."""
    theirs, ours = MIDDLE[name]
    if x < theirs:
        return round(x * ours / theirs, 3)
    return round(ours + (x - theirs) * (1 - ours) / (1 - theirs), 3)


def read(row):
    """One row of the answer -> what o2m keeps, or None when it holds no measure."""
    def number(key, low, high):
        v = row.get(key)
        ok = isinstance(v, (int, float)) and not isinstance(v, bool) and low <= v <= high
        return v if ok else None
    energy, valence = number('energy', 0, 1), number('valence', 0, 1)
    if energy is None or valence is None:
        return None
    tempo = number('tempo', 20, 400)     # 0 is its "no beat found"
    return {'energy': on_our_scale('energy', energy), 'valence': on_our_scale('valence', valence),
            'tempo': round(tempo, 1) if tempo else None,
            'major': number('mode', 0, 1), 'music_key': number('key', 0, 11)}


class AudioFeatures:
    def __init__(self, sleep=time.sleep, clock=time.time):
        self._sleep, self._clock = sleep, clock
        self._down_until = 0
        self._last = 0
        self._one = threading.Lock()
        self._http = requests.Session()
        self._http.headers.update({'User-Agent': UA, 'Accept': 'application/json'})

    def _ask(self, ids):
        if self._clock() < self._down_until:
            raise Unavailable('ReccoBeats did not answer a moment ago')
        self._sleep(max(0, self._last + PAUSE - self._clock()))
        wait = DOWN
        try:
            r = self._http.get(URL, params={'ids': ','.join(ids)}, timeout=TIMEOUT)
            if r.status_code == 200:
                return r.json()['content']
            why = f'HTTP {r.status_code}'
            if (r.headers.get('Retry-After') or '').isdigit():
                wait = max(60, int(r.headers['Retry-After']))
        except (requests.RequestException, ValueError, KeyError, TypeError) as e:
            why = type(e).__name__
        finally:
            self._last = self._clock()
        self._down_until = self._clock() + wait
        raise Unavailable(f'ReccoBeats: {why}')

    def of(self, uris):
        """Yield ({uri: features}, the uris asked) for each request: a caller stores as
        it goes, and what a failure interrupts is not lost. Anything but a Spotify track
        is left out. Raises Unavailable when the service does not answer."""
        ids = {}
        for uri in uris:
            m = _TRACK.fullmatch(uri or '')
            if m:
                ids[m.group(1)] = uri
        todo = list(ids)
        for i in range(0, len(todo), BATCH):
            batch = todo[i:i + BATCH]
            with self._one:
                rows = self._ask(batch)
            found = {}
            for row in rows or []:
                tid = str(row.get('href') or '').rstrip('/').rsplit('/', 1)[-1]
                got = read(row) if tid in ids else None
                if got:
                    found[ids[tid]] = got
            yield found, [ids[t] for t in batch]
