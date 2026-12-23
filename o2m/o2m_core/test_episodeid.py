"""One spoken item under several uris: its key, the queue without doubles, what was
heard since it was queued, and a bulletin that never falls back on an older one."""
import contextlib
import datetime
import types
import unittest

from o2m_core import episodeid
from o2m_core.dbhandler import DatabaseHandler
from o2m_core.o2mmodels import Track
from o2m_core.o2mtomopidy import O2mToMopidy

G1 = '38bfcb75-e064-4995-a4ec-c5bd803cc9ff'
G2 = '1d3d7e5d-b982-4e3c-b9b2-0b87d5ed1966'
A1, B1 = (f'podcast+https://rf.net/{f}.xml#{G1}' for f in ('a', 'b'))
A2 = f'podcast+https://rf.net/a.xml#{G2}'
SONG = 'spotify:track:x'


class TestKey(unittest.TestCase):
    def test_same_guid_two_feeds(self):
        self.assertEqual(episodeid.item_key(A1), episodeid.item_key(B1))
        self.assertNotEqual(episodeid.item_key(A1), episodeid.item_key(A2))

    def test_a_short_guid_stays_with_its_feed(self):
        a, b = 'podcast+https://a.org/f?max_results=2#12', 'podcast+https://b.org/f#12'
        self.assertNotEqual(episodeid.item_key(a), episodeid.item_key(b))
        self.assertEqual(episodeid.item_key(a), episodeid.item_key('podcast+https://a.org/f#12'))

    def test_what_is_not_an_item(self):
        for u in (SONG, 'podcast+https://a.org/f', 'yt:playlist:PLx', 'http://radio/x.aac',
                  'youtube:video:unknown', '', None):
            self.assertIsNone(episodeid.item_key(u), u)

    def test_not_queued(self):
        self.assertEqual(episodeid.not_queued([A1, B1, SONG, SONG, A2], [A2]), [A1, SONG, SONG])


class Db(DatabaseHandler):
    def __init__(self, done):
        self._done = done

    def episodes_done(self, uris):
        return {k: v for k, v in self._done.items() if k in map(episodeid.item_key, uris)}

    def get_stat_by_uri(self, uri):
        return None


class Tracklist:
    def __init__(self, uris, index=0):
        self.tl = [types.SimpleNamespace(tlid=i, track=types.SimpleNamespace(uri=u))
                   for i, u in enumerate(uris)]
        self._index = index

    def index(self):
        return self._index

    def get_tl_tracks(self):
        return list(self.tl)

    def remove(self, criteria):
        self.tl = [t for t in self.tl if t.tlid not in criteria['tlid']]


T0 = datetime.datetime(2026, 12, 23, 9, 14)
LATER, BEFORE = T0 + datetime.timedelta(minutes=15), T0 - datetime.timedelta(days=1)


class TestQueue(unittest.TestCase):
    def handler(self, uris, done, index=0, by_hand=()):
        o = O2mToMopidy.__new__(O2mToMopidy)
        o.mopidyHandler = types.SimpleNamespace(tracklist=Tracklist(uris, index))
        o.get_spotify_uri = lambda u: u
        o.dbHandler = Db(done)
        o.is_filling = lambda: False
        from o2m_core.fairlock import FairRLock
        o._box_lock = FairRLock()
        o._track_info = {i: ({} if i in by_hand else {'queued_at': T0}) for i in range(len(uris))}
        return o

    def left(self, o):
        with contextlib.redirect_stdout(None):
            o.drop_heard_elsewhere()
        return [t.track.uri for t in o.mopidyHandler.tracklist.tl]

    def test_heard_in_the_other_feed_since(self):
        o = self.handler([SONG, B1, A2], {episodeid.item_key(A1): LATER})
        self.assertEqual(self.left(o), [SONG, A2])
        self.assertNotIn(1, o._track_info)

    def test_heard_before_it_was_queued_stays(self):
        # A box naming one finished episode asked for it.
        self.assertEqual(self.left(self.handler([SONG, A1], {episodeid.item_key(A1): BEFORE})), [SONG, A1])
        self.assertEqual(self.left(self.handler([SONG, A1], {episodeid.item_key(A1): None})), [SONG, A1])

    def test_never_the_one_playing_nor_one_added_by_hand(self):
        done = {episodeid.item_key(A1): LATER, episodeid.item_key(A2): LATER}
        self.assertEqual(self.left(self.handler([A1, A2], done, by_hand={1})), [A1, A2])

    def test_not_during_a_fill(self):
        o = self.handler([SONG, A1], {episodeid.item_key(A1): LATER})
        o.is_filling = lambda: True
        self.assertEqual(self.left(o), [SONG, A1])


class TestUnread(unittest.TestCase):
    def handler(self, feed, done):
        o = O2mToMopidy.__new__(O2mToMopidy)
        o.dbHandler = Db(done)
        o.get_podcast_from_url = lambda url: [types.SimpleNamespace(uri=u) for u in feed]
        return o

    def test_a_heard_bulletin_is_not_replaced_by_an_older_one(self):
        o = self.handler([A1, A2], {episodeid.item_key(B1): LATER})
        self.assertEqual(o.get_unread_podcasts('podcast+x', 0, 1, latest_only=True), [])
        self.assertEqual(o.get_unread_podcasts('podcast+x', 0, 1), [A2])   # an ordinary feed goes on
        self.assertEqual(o._unread_spoken_uris([A1, A2]), [A2])

    def test_a_new_bulletin_plays(self):
        o = self.handler([A1, A2], {episodeid.item_key(A2): LATER})
        self.assertEqual(o.get_unread_podcasts('podcast+x', 0, 1, latest_only=True), [A1])


class TestDatabase(unittest.TestCase):
    def test_done_under_any_feed(self):
        from playhouse.sqlite_ext import SqliteDatabase
        db = SqliteDatabase(':memory:')
        with db.bind_ctx([Track]):
            db.create_tables([Track])
            Track.create(uri=A1, read_count_end=1, last_read_date=LATER)
            Track.create(uri=B1)
            Track.create(uri=A2, disliked=1, disliked_at=LATER, last_read_date=BEFORE)
            Track.create(uri='yt:video:abc', read_count_end=1, last_read_date=BEFORE)
            h = DatabaseHandler.__new__(DatabaseHandler)
            self.assertEqual(h.episodes_done([B1, A2, 'yt:video:abc', 'yt:video:no', SONG]), {
                episodeid.item_key(A1): LATER, episodeid.item_key(A2): LATER, 'yt:abc': BEFORE})
            self.assertEqual(h.episodes_done([SONG]), {})


if __name__ == '__main__':
    unittest.main()
