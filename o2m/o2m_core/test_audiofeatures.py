"""What a track sounds like: the service's answers, its silences, and what is stored.

Run from the o2m/ directory:  python3 -m unittest o2m_core.test_audiofeatures
"""

import datetime
import unittest
from types import SimpleNamespace

import requests

from o2m_core.audiofeatures import BATCH, DOWN, PAUSE, AudioFeatures, on_our_scale, read
from o2m_core.dbhandler import DatabaseHandler
from o2m_core.o2mmodels import CacheMeta, MoodBefore, Track
from o2m_core.opentags import Unavailable
from o2m_core.spotifyhandler import SpotifyHandler
from o2m_core.sqlitedb import O2mSqlite


def uri(n):
    return 'spotify:track:' + str(n).zfill(22)


def row(n, **fields):
    return {'href': 'https://open.spotify.com/track/' + str(n).zfill(22), 'energy': 0.8, 'valence': 0.7,
            'tempo': 120.04, 'mode': 1, 'key': 11, **fields}


class Service:
    """Answers for the tracks it knows; `then` queues what comes instead."""
    def __init__(self, known=(), then=()):
        self.known, self.then, self.asked, self.now, self.slept = dict(known), list(then), [], 1000.0, []

    def sleep(self, s):
        self.slept.append(s)
        self.now += s

    def get(self, url, params, timeout):
        ids = params['ids'].split(',')
        self.asked.append(len(ids))
        if self.then:
            out = self.then.pop(0)
            if isinstance(out, Exception):
                raise out
            return out
        content = [self.known[i] for i in ids if i in self.known]
        return SimpleNamespace(status_code=200, headers={}, json=lambda: {'content': content})

    def client(self):
        af = AudioFeatures(sleep=self.sleep, clock=lambda: self.now)
        af._http = self
        return af


def knows(*ns, **fields):
    return {str(n).zfill(22): row(n, **fields) for n in ns}


class TestService(unittest.TestCase):
    def test_a_row_is_read_on_our_scale(self):
        self.assertEqual(read(row(1, energy=0.5, valence=0.5)),
                         {'energy': 0.54, 'valence': 0.499, 'tempo': 120.0, 'major': 1, 'music_key': 11})

    def test_a_row_with_no_measure_is_nothing(self):
        for bad in ({'energy': None}, {'valence': 'x'}, {'energy': 1.2}, {'valence': True}):
            self.assertIsNone(read(row(1, **bad)))
        self.assertEqual(read(row(1, tempo=0, mode=None, key=-1)),
                         {**read(row(1)), 'tempo': None, 'major': None, 'music_key': None})

    def test_the_scale_keeps_the_order_and_stays_within_bounds(self):
        for name in ('energy', 'valence'):
            xs = [on_our_scale(name, i / 100) for i in range(101)]
            self.assertEqual(xs, sorted(xs))
            self.assertTrue(0 <= xs[0] and xs[-1] <= 1)

    def test_only_spotify_tracks_are_asked_forty_at_a_time_and_paced(self):
        s = Service(knows(1, 50))
        out = list(s.client().of([uri(n) for n in range(BATCH + 20)] + ['yt:video:a', None, uri(1)]))
        self.assertEqual(s.asked, [BATCH, 20])
        self.assertAlmostEqual(s.slept[1], PAUSE)
        self.assertEqual([list(found) for found, _ in out], [[uri(1)], [uri(50)]])

    def test_a_refusal_is_no_answer_and_leaves_it_alone(self):
        for failure, wait in ((SimpleNamespace(status_code=429, headers={'Retry-After': '90'}), 90),
                              (SimpleNamespace(status_code=500, headers={}), DOWN),
                              (requests.ConnectionError(), DOWN)):
            s = Service(knows(1), then=[failure])
            af = s.client()
            with self.assertRaises(Unavailable):
                list(af.of([uri(1)]))
            s.now += wait - 5
            with self.assertRaises(Unavailable):
                list(af.of([uri(1)]))
            self.assertEqual(len(s.asked), 1)
            s.now += 10
            self.assertEqual(len(list(af.of([uri(1)]))[0][0]), 1)


class TestStored(unittest.TestCase):
    def setUp(self):
        sql = O2mSqlite(':memory:')
        import o2m_core.database.moods as moods
        tables = [Track, MoodBefore, CacheMeta]
        bound = sql.bind_ctx(tables)
        bound.__enter__()
        self.addCleanup(bound.__exit__, None, None, None)
        self.addCleanup(setattr, moods, 'db', moods.db)
        moods.db = sql
        sql.create_tables(tables)
        self.db = DatabaseHandler.__new__(DatabaseHandler)
        self.handler = SpotifyHandler.__new__(SpotifyHandler)
        self.handler._db = self.db

    def warm(self, service, limit=1000):
        self.handler._audio_features = service.client()
        return self.handler.warmup_sound(limit)

    def test_every_mood_is_redone_but_those_set_by_hand(self):
        self.db.upsert_track_features(uri(4), energy=0.1)
        Track.create(uri=uri(1))
        Track.create(uri=uri(2), mood='_')
        Track.create(uri=uri(3), mood='dark', energy=0.2, valence=0.1)
        self.assertEqual(self.warm(Service(knows(1, 2, 3, 4))), (4, 3, 0))
        self.assertEqual([(t.mood, t.mood_source, t.tempo, t.major) for t in Track.select().order_by(Track.uri)],
                         [('happy', 'sound', 120.0, 1)] * 3 + [(None, 'hand', 120.0, 1)])
        self.assertEqual(Track.get_by_id(uri(4)).energy, 0.1)
        self.assertEqual(list(MoodBefore.select().tuples()), [(uri(3), 'dark', 0.2, 0.1)])

    def test_a_locked_mood_is_left_alone_whoever_locked_it(self):
        Track.create(uri=uri(1), mood='dark', energy=0.2, valence=0.1, mood_edited_at=datetime.datetime.utcnow())
        self.assertEqual(self.warm(Service(knows(1))), (1, 0, 0))
        self.assertEqual(Track.get_by_id(uri(1)).mood, 'dark')
        self.assertEqual(MoodBefore.select().count(), 0)

    def test_the_hand_edits_are_told_from_the_locks_tracks_were_born_with(self):
        born, later = datetime.datetime(2026, 7, 14, 13, 1, 50), datetime.datetime(2026, 9, 2, 8, 0, 0)

        def track(n, **fields):
            Track.create(uri=uri(n), **{'mood': 'calm', 'energy': 0.313, 'valence': 0.55,
                                        'mood_edited_at': born, 'last_read_date': born, **fields})
        track(1)                                                       # born locked
        track(2, last_read_date=later)                                 # the same, played since
        track(3, energy=0.313271, mood_edited_at=later)                # dragged on the matrix
        track(4, energy=0.7, mood_edited_at=later + datetime.timedelta(1))    # typed
        track(5, energy=0.313271, mood_edited_at=None)                 # dragged before the lock existed
        track(6, mood_edited_at=None)                                  # never locked
        self.assertEqual(self.db.sort_hand_moods(), (3, 2))
        self.assertEqual([(t.mood_source, t.mood_edited_at is not None) for t in Track.select().order_by(Track.uri)],
                         [(None, False), (None, False), ('hand', True), ('hand', True), ('hand', True), (None, False)])
        self.assertEqual(self.db.sort_hand_moods(), (0, 0))

    def test_the_most_played_come_first(self):
        Track.create(uri=uri(1), mood='calm', read_count_end=7)
        Track.create(uri=uri(2), read_count_end=1)
        Track.create(uri=uri(3), mood='_', read_count_end=7)
        Track.create(uri='yt:video:a', read_count_end=500)
        self.assertEqual(self.db.get_tracks_without_sound(), [uri(3), uri(1), uri(2)])

    def test_an_unknown_track_waits_before_it_is_asked_again(self):
        Track.create(uri=uri(1))
        self.assertEqual(self.warm(Service()), (0, 0, 0))
        self.assertTrue(self.db.lacks_mood(uri(1)))
        Track.update(sound_at=datetime.datetime.utcnow() - datetime.timedelta(days=91)).execute()
        self.assertEqual(self.db.get_tracks_without_sound(), [uri(1)])

    def test_an_outage_marks_nothing_and_keeps_what_came_before(self):
        for n in range(BATCH + 1):
            Track.create(uri=uri(n), read_count_end=100 - n)
        s = Service(knows(*range(BATCH + 1)))
        ask = s.get

        def once(*args, **kw):
            if s.asked:
                raise requests.Timeout()
            return ask(*args, **kw)
        s.get = once
        self.assertEqual(self.warm(s), (BATCH, BATCH, 1))
        self.assertEqual(Track.select().where(Track.mood == 'happy').count(), BATCH)
        self.assertEqual(self.db.get_tracks_without_sound(), [uri(BATCH)])


if __name__ == '__main__':
    unittest.main()
