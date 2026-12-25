"""Who chose a play, and that it reaches the play log.

Run from the o2m/ directory:  python3 -m unittest o2m_core.test_origin
"""

import datetime
import types
import unittest

from o2m_core import o2mmodels, origin
from o2m_core.dbhandler import DatabaseHandler
from o2m_core.o2mmodels import Stats_Raw, Track
from o2m_core.sqlitedb import O2mSqlite

URI = 'spotify:track:a'


def entry(tlid, uri=URI):
    return types.SimpleNamespace(tlid=tlid, track=types.SimpleNamespace(uri=uri))


class OfPlay(unittest.TestCase):
    def test_each_way_in(self):
        box = {'box_id': '04AD', 'library_display': 'playlist:Vava', 'auto': False}
        self.assertEqual(origin.of_play(box, {}, 1, URI), origin.BOX)
        self.assertEqual(origin.of_play(dict(box, auto=True), {}, 1, URI), origin.AUTO)

    def test_a_recommendation_stays_one_inside_the_auto_mix(self):
        info = {'box_id': '04AD', 'library_display': 'Reco', 'auto': True}
        self.assertEqual(origin.of_play(info, {}, 1, URI), origin.RECO)

    def test_unknown_is_not_guessed(self):
        self.assertIsNone(origin.of_play({}, {}, 1, URI))
        self.assertIsNone(origin.of_play(None, {}, 1, URI))

    def test_asked_by_hand(self):
        asked = {}
        origin.note_asked(asked, [entry(7), entry(8, 'file:///b.mp3')])
        self.assertEqual(origin.of_play({}, asked, 7, URI), origin.ASKED)
        self.assertEqual(origin.of_play({}, asked, 8, 'file:///b.mp3'), origin.ASKED)

    def test_a_tlid_given_again_by_a_restarted_mopidy(self):
        asked = {}
        origin.note_asked(asked, [entry(7)])
        self.assertIsNone(origin.of_play({}, asked, 7, 'spotify:track:other'))

    def test_what_is_remembered_is_bounded(self):
        asked = {}
        origin.note_asked(asked, [entry(n) for n in range(origin._ASKED_MAX + 20)])
        self.assertEqual(len(asked), origin._ASKED_MAX)
        self.assertNotIn(0, asked)


class AutoMix(unittest.TestCase):
    def test_only_while_it_fills_even_when_it_fails(self):
        seen = []

        @origin.auto_mix
        def fill(depth):
            seen.append(origin.in_auto_mix())
            if depth:
                fill(depth - 1)
                seen.append(origin.in_auto_mix())
            else:
                raise ValueError

        with self.assertRaises(ValueError):
            fill(0)
        self.assertFalse(origin.in_auto_mix())
        with self.assertRaises(ValueError):
            fill(1)
        self.assertEqual(seen, [True, True, True])
        self.assertFalse(origin.in_auto_mix())


class PlayLog(unittest.TestCase):
    def setUp(self):
        self.sql = O2mSqlite(':memory:')
        bound = self.sql.bind_ctx([Stats_Raw, Track])
        bound.__enter__()
        self.addCleanup(bound.__exit__, None, None, None)
        self.db = DatabaseHandler.__new__(DatabaseHandler)

    def log(self, *a):
        now = datetime.datetime.now(datetime.timezone.utc)
        return self.db.create_stat_raw(URI, now, now.hour, 'me', *a)

    def test_written_and_optional(self):
        self.sql.create_tables([Stats_Raw, Track])
        self.log(origin.RECO)
        self.log()
        self.assertEqual([r.origin for r in Stats_Raw.select().order_by(Stats_Raw.id)],
                         ['reco', None])

    def test_the_migration_keeps_the_old_plays_and_an_older_image_still_writes(self):
        from playhouse.migrate import SqliteMigrator
        self.sql.create_tables([Track])
        self.sql.execute_sql('CREATE TABLE stats_raw (id INTEGER PRIMARY KEY, read_date INTEGER,'
                             ' uri TEXT NOT NULL, read_hour INTEGER NOT NULL, username TEXT)')
        old = "INSERT INTO stats_raw (read_date, uri, read_hour) VALUES (1, 'x', 2)"
        self.sql.execute_sql(old)
        o2mmodels._migration_v40(SqliteMigrator(self.sql))
        self.sql.execute_sql(old)
        self.log(origin.ASKED)
        self.assertEqual([r.origin for r in Stats_Raw.select().order_by(Stats_Raw.id)],
                         [None, None, 'asked'])


if __name__ == '__main__':
    unittest.main()
