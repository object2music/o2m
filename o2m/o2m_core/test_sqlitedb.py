"""SQLite answers what the project writes for MySQL.

Run from the o2m/ directory:  python3 -m unittest o2m_core.test_sqlitedb
"""

import os
import tempfile
import threading
import unittest

from peewee import CharField, CompositeKey, IntegerField, Model, fn

from o2m_core.sqlitedb import O2mSqlite


class TestSqlite(unittest.TestCase):

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = db = O2mSqlite(os.path.join(folder.name, 'o2m.db'))
        self.addCleanup(db.close)

        class Track(Model):
            uri = CharField(primary_key=True)
            name = CharField(null=True)
            plays = IntegerField(default=0)

            class Meta:
                database = db

        class Link(Model):
            a = CharField()
            b = CharField()
            at = IntegerField()

            class Meta:
                database = db
                primary_key = CompositeKey('a', 'b')

        self.Track, self.Link = Track, Link
        db.create_tables([Track, Link])

    def test_an_upsert_updates_the_row_it_meets(self):
        T = self.Track
        for name in ('one', 'two'):
            T.insert({'uri': 'x', 'name': name}).on_conflict(
                action='update', update={T.name: name, T.plays: T.plays + 1}).execute()
        row = T.get_by_id('x')
        self.assertEqual((T.select().count(), row.name, row.plays), (1, 'two', 1))

    def test_an_upsert_on_a_composite_key(self):
        L = self.Link
        for at in (1, 2):
            L.insert_many([{'a': 'x', 'b': 'y', 'at': at}]).on_conflict(update={L.at: at}).execute()
        self.assertEqual([(r.a, r.b, r.at) for r in L.select()], [('x', 'y', 2)])

    def test_the_raw_statements_and_the_patterns(self):
        T = self.Track
        T.insert_many([{'uri': u} for u in ('spotify:track:1', 'spotify:track:2', 'yt:1')]).execute()
        rows = self.db.execute_sql("SELECT uri FROM track WHERE uri LIKE 'spotify:%%' "
                                   "AND RIGHT(uri, %s) = %s", (1, '2')).fetchall()
        self.assertEqual(rows, [('spotify:track:2',)])
        self.assertEqual(T.select().where(T.uri % 'spotify:track%').count(), 2)
        self.assertEqual(T.select().where(fn.CHAR_LENGTH(T.uri) == 4).count(), 1)
        self.assertEqual(len(list(T.select().order_by(fn.Rand()))), 3)

    def test_a_percent_in_a_value_is_left_alone(self):
        self.Track.insert(uri='a', name='100%% %s').execute()
        self.assertEqual(self.Track.get(self.Track.name == '100%% %s').uri, 'a')

    def test_threads_write_together(self):
        T, failed = self.Track, []

        def write(n):
            try:
                for i in range(25):
                    T.insert(uri=f'{n}-{i}').execute()
            except Exception as e:
                failed.append(e)
            finally:
                self.db.close()
        threads = [threading.Thread(target=write, args=(n,)) for n in range(6)]
        [t.start() for t in threads], [t.join() for t in threads]
        self.assertEqual((failed, T.select().count()), ([], 150))


if __name__ == '__main__':
    unittest.main()
