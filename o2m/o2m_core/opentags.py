"""Tags and similar artists from open data, no key: ListenBrainz and Wikidata.

Last.fm keeps its API for Pro accounts since 2026-12-01 ("Pro Required"), and it was
what gave a track its mood and an artist its genres. ListenBrainz serves the tags
people file on MusicBrainz, and it takes tracks by the dozen: one request names them
all (`acr-lookup`), a second gives the tags of the recording, of its album and of its
artist. Last.fm took up to four requests for ONE track.

Its servers have bad hours (connections cut, 5xx), all through the end of 2026.
`Unavailable` says so: no answer is not "no tags", and a caller must never write it down
as such. Wikidata is the steady one: it files genres under the SPOTIFY id of an artist, so
there is no name to mistake, and it knew half the artists of a library of 1,285.
"""

import threading
import time
import unicodedata

import requests

from o2m_core.lyrics import clean_title, main_artist

LABS = 'https://labs.api.listenbrainz.org'
API = 'https://api.listenbrainz.org/1'
UA = 'music-tags-client/1.0'
SIMILAR = 'session_based_days_9000_session_300_contribution_5_threshold_15_limit_50_skip_30'

TIMEOUT = 15
BATCH = 25
TRIES = 2
PAUSE = 5            # seconds before asking again: their gateway slows down who insists
DOWN = 1800          # left alone this long once every try has failed
KEEP = 86400
MAX_KEPT = 5000

LEVELS = {'track': 'recording', 'album': 'release_group', 'artist': 'artist'}


class Unavailable(Exception):
    """The source did not answer: ask again later."""


WIKIDATA = 'https://query.wikidata.org/sparql'


def wikidata_genres(artist_ids):
    """{Spotify artist id: [genres]}, for those Wikidata has some for."""
    ids = [i for i in dict.fromkeys(artist_ids) if i and i.isalnum()]   # they go in a query
    out = {}
    for n in range(0, len(ids), 100):
        query = ('SELECT ?s ?g WHERE { VALUES ?s { %s } ?a wdt:P1902 ?s; wdt:P136 ?i. '
                 '?i rdfs:label ?g. FILTER(LANG(?g) = "en") }'
                 % ' '.join(f'"{i}"' for i in ids[n:n + 100]))
        try:
            r = requests.post(WIKIDATA, data={'query': query}, timeout=TIMEOUT, headers={
                'User-Agent': UA, 'Accept': 'application/sparql-results+json'})
            if r.status_code != 200:
                raise Unavailable(f'Wikidata: HTTP {r.status_code}')
            rows = r.json()['results']['bindings']
        except (requests.RequestException, ValueError, KeyError) as e:
            raise Unavailable(f'Wikidata: {type(e).__name__}')
        for row in rows:
            # "rock music", "classical music": the tags say rock, classical.
            genre = row['g']['value'].lower().removesuffix(' music')
            genres = out.setdefault(row['s']['value'], [])
            if genre not in genres:
                genres.append(genre)
    return out


def _key(artist, title):
    s = unicodedata.normalize('NFKD', f'{main_artist(artist)}|{clean_title(title)}'.lower())
    return ''.join(c for c in s if not unicodedata.combining(c))


def read_tags(entry):
    """One track of `metadata/recording` -> {'track': [(tag, count)], 'album': …,
    'artist': …, 'mbid': the main artist's}, the most given tag first."""
    artists = (entry.get('artist') or {}).get('artists') or []
    mbid = (artists[0] or {}).get('artist_mbid') if artists else None
    out = {'mbid': mbid}
    for level, name in LEVELS.items():
        rows = (entry.get('tag') or {}).get(name) or []
        if level == 'artist' and mbid:   # not those of the guests
            rows = [r for r in rows if r.get('artist_mbid', mbid) == mbid]
        out[level] = sorted(((r['tag'], int(r.get('count') or 0)) for r in rows
                             if r.get('tag') and int(r.get('count') or 0) > 0),
                            key=lambda t: -t[1])
    return out


class OpenTags:
    def __init__(self, sleep=time.sleep, clock=time.time):
        self._sleep, self._clock = sleep, clock
        self._kept = {}        # _key -> (at, what read_tags gives, None when unknown)
        self._similar = {}     # artist mbid -> (at, [(name, score)])
        self._down_until = 0
        self._one = threading.Lock()   # one conversation with the server at a time
        # One connection kept open: opening it alone takes their server 4 s some days.
        self._http = requests.Session()
        self._http.headers.update({'User-Agent': UA, 'Accept': 'application/json'})

    # ── the two sources of answers ───────────────────────────────────────────

    def _ask(self, method, url, **kw):
        if self._clock() < self._down_until:
            raise Unavailable('ListenBrainz did not answer a moment ago')
        why = ''
        for n in range(TRIES):
            if n:
                self._sleep(PAUSE)
            try:
                r = self._http.request(method, url, timeout=TIMEOUT, **kw)
                if r.status_code == 200:
                    return r.json()
                why = f'HTTP {r.status_code}'
                if r.status_code < 500 and r.status_code != 429:
                    raise Unavailable(f'ListenBrainz: {why}')   # it would say the same again
            except (requests.RequestException, ValueError) as e:
                why = type(e).__name__
        self._down_until = self._clock() + DOWN
        raise Unavailable(f'ListenBrainz: {why}')

    def _fresh(self, store, key):
        hit = store.get(key)
        return hit if hit and self._clock() - hit[0] < KEEP else None

    def _keep(self, store, key, value):
        if len(store) >= MAX_KEPT:
            for old in sorted(store, key=lambda k: store[k][0])[:MAX_KEPT // 10]:
                store.pop(old, None)
        store[key] = (self._clock(), value)

    # ── what callers ask ─────────────────────────────────────────────────────

    def prime(self, pairs):
        """Fetch [(artist, title)] together, so that `tags` answers from memory."""
        with self._one:
            todo = {}
            for artist, title in pairs:
                if artist and title and not self._fresh(self._kept, _key(artist, title)):
                    todo.setdefault(_key(artist, title), (main_artist(artist), clean_title(title)))
            todo = list(todo.items())
            for i in range(0, len(todo), BATCH):
                self._fetch(todo[i:i + BATCH])

    def _fetch(self, batch):
        rows = self._ask('POST', LABS + '/acr-lookup/json',
                         json=[{'artist_credit_name': a, 'recording_name': t} for _k, (a, t) in batch])
        found = {}
        for r in rows or []:
            n = r.get('index')
            if isinstance(n, int) and 0 <= n < len(batch) and r.get('recording_mbid'):
                found.setdefault(batch[n][0], r['recording_mbid'])
        entries = {}
        if found:
            entries = self._ask('GET', API + '/metadata/recording/', params={
                'recording_mbids': ','.join(sorted(set(found.values()))),
                'inc': 'artist tag release'}) or {}
        for key, _pair in batch:
            entry = entries.get(found.get(key))
            self._keep(self._kept, key, read_tags(entry) if entry else None)

    def about(self, artist, title):
        """What `read_tags` gives for one track, None when ListenBrainz has not got it."""
        if not artist or not title:
            return None
        hit = self._fresh(self._kept, _key(artist, title))
        if not hit:
            self.prime([(artist, title)])
            hit = self._fresh(self._kept, _key(artist, title))
        return hit[1] if hit else None

    def tags(self, level, artist, title):
        """[(tag, count)] of the 'track', its 'album' or its 'artist'."""
        return (self.about(artist, title) or {}).get(level) or []

    def similar(self, artist, titles):
        """[(name, 0..1)], the nearest first. An artist is found through a song of
        theirs, which no other artist of the same name has recorded."""
        mbid = next((a['mbid'] for a in (self.about(artist, t) for t in titles)
                     if a and a.get('mbid')), None)
        if not mbid:
            return []
        hit = self._fresh(self._similar, mbid)
        if not hit:
            with self._one:
                rows = self._ask('GET', LABS + '/similar-artists/json',
                                 params={'artist_mbids': mbid, 'algorithm': SIMILAR}) or []
            rows = [(r['name'], float(r.get('score') or 0)) for r in rows if r.get('name')]
            top = max((s for _n, s in rows), default=0) or 1
            self._keep(self._similar, mbid,
                       sorted(((n, round(s / top, 3)) for n, s in rows), key=lambda x: -x[1]))
            hit = self._similar[mbid]
        return hit[1]
