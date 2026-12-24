"""A mood is locked by a hand edit, and by nothing else.

Run from the o2m/ directory:  python3 -m unittest o2m_core.test_moodlock
"""

import unittest

from o2m_core.dbhandler import DatabaseHandler
from o2m_core.o2mmodels import Track
from o2m_core.sqlitedb import O2mSqlite


class TestMoodLock(unittest.TestCase):
    def setUp(self):
        self.sql = O2mSqlite(':memory:')
        bound = self.sql.bind_ctx([Track])
        bound.__enter__()
        self.addCleanup(bound.__exit__, None, None, None)
        self.sql.create_tables([Track])
        self.db = DatabaseHandler.__new__(DatabaseHandler)

    def mood(self, uri):
        t = Track.get_by_id(uri)
        return t.mood, t.energy, t.mood_edited_at is not None

    def test_a_new_track_is_open_to_enrichment(self):
        Track.insert(uri='a', name='A').execute()
        Track.create(uri='b', name='B')
        for uri in 'ab':
            self.db.update_track_features(uri, mood='calm', energy=0.2, valence=0.7)
            self.assertEqual(self.mood(uri), ('calm', 0.2, False))

    def test_a_hand_edit_is_not_overwritten(self):
        self.db.upsert_track_features('a', energy=0.9)
        self.db.update_track_features('a', mood='calm', energy=0.2, valence=0.7)
        self.assertEqual(self.mood('a'), (None, 0.9, True))

    def test_the_repair_opens_only_what_nobody_edited(self):
        for uri, fields in (('born', {}), ('tried', {'mood': '_'}), ('mood', {'mood': 'dark'}),
                            ('energy', {'energy': 0.9}), ('valence', {'valence': 0.1})):
            Track.insert(uri=uri, mood_edited_at=1_700_000_000, **fields).execute()
        self.assertEqual(self.db.unlock_untouched_moods(), 2)
        self.assertEqual({t.uri for t in Track.select().where(Track.mood_edited_at.is_null())},
                         {'born', 'tried'})
        self.assertEqual(self.db.unlock_untouched_moods(), 0)


if __name__ == '__main__':
    unittest.main()
