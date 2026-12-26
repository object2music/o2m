"""What is close to a box, and which boxes a track is close to."""
import types
import unittest

from o2m_core import boxnear
from o2m_core.database.nearby import NearbyMixin as Rows
from o2m_core.engine.nearby import NearbyMixin as Answers


def t(uri, artist, tags, ends=3, skips=0, free=True, name=None, e=None, v=None):
    return {'uri': uri, 'name': name or uri, 'artist': artist, 'tags': set(tags), 'ends': ends,
            'skips': skips, 'free': free, 'energy': e, 'valence': v, 'length': 0}


JAZZ = [t(f'j{i}', f'J{i}', ['jazz', 'bebop'], free=False) for i in range(8)]
ROCK = [t(f'r{i}', f'R{i}', ['rock', 'indie'], free=False) for i in range(8)]


def uris(items):
    return [i['uri'] for i in items]


class ForABox(unittest.TestCase):
    def ask(self, *free, **kw):
        return boxnear.propose(JAZZ, JAZZ + ROCK + list(free), **kw)

    def test_the_close_one_and_not_the_other(self):
        state, items = self.ask(t('a', 'A', ['jazz', 'bebop']), t('b', 'B', ['rock']))
        self.assertEqual((state, uris(items)), ('ok', ['a']))
        self.assertEqual(set(items[0]['why']['tags']), {'jazz', 'bebop'})

    def test_filed_skipped_barely_heard_or_refused_stay_out(self):
        tags = ['jazz', 'bebop']
        _, items = self.ask(t('filed', 'A', tags, free=False), t('skipped', 'B', tags, skips=3),
                            t('once', 'C', tags, ends=1), t('no', 'D', tags), refused=['no'])
        self.assertEqual(items, [])

    def test_one_per_artist_and_not_the_same_song_again(self):
        tags = ['jazz', 'bebop']
        _, items = self.ask(t('a1', 'A', tags), t('a2', 'A', tags, ends=9),
                            t('again', 'J1', tags, name='j1'))
        self.assertEqual(uris(items), ['a2'])

    def test_too_small_a_box_says_so(self):
        self.assertEqual(boxnear.propose(JAZZ[:3], JAZZ + ROCK), ('small', []))


class ForATrack(unittest.TestCase):
    boxes = {'jazz': boxnear.Profile(JAZZ, JAZZ + ROCK), 'rock': boxnear.Profile(ROCK, JAZZ + ROCK),
             'small': boxnear.Profile(JAZZ[:3], JAZZ + ROCK)}

    def keys(self, row):
        return [k for _s, k, _w in boxnear.fits(row, self.boxes)]

    def test_its_box_alone(self):
        self.assertEqual(self.keys(t('a', 'A', ['bebop', 'jazz'])), ['jazz'])
        self.assertEqual(self.keys(t('a', 'A', ['rock'])), ['rock'])

    def test_nothing_known_nothing_said(self):
        self.assertEqual(self.keys(t('a', 'A', [])), [])
        self.assertEqual(self.keys(t('a', 'A', ['polka'])), [])


class ABoxOneFilesInto(unittest.TestCase):
    def near(self, kind, data):
        return Rows.is_near_box(types.SimpleNamespace(option_type=kind, data=data))

    def test_which(self):
        pl = 'spotify:playlist:abc'
        self.assertTrue(self.near('library', pl))
        self.assertTrue(self.near(None, pl + '\n#box:12'))
        for kind in ('new', 'incoming', 'hidden', 'trash', 'podcast', 'radio'):
            self.assertFalse(self.near(kind, pl), kind)
        for mix in ('auto:library', 'box:12', '18:00-09:00 > {\nbox:12\n}', 'meta_all'):
            self.assertFalse(self.near('library', pl + '\n' + mix), mix)


class Filing(unittest.TestCase):
    """Where an accepted track goes."""

    def setUp(self):
        test = self
        self.calls, self.box = [], types.SimpleNamespace(
            uid='u', data='spotify:playlist:p1', description='Groove', save=lambda: test.calls.append('save'))
        self.targets = [{'id': 'p1', 'name': 'One'}, {'id': 'p2', 'name': 'Two'}]
        self.status, self.waiting, self.refused = 'library', True, False

        class Db:
            find_box_by_uid = staticmethod(lambda uid: test.box if uid == 'u' else None)
            box_targets = staticmethod(lambda box, user: test.targets)
            get_playlist_track_uris = staticmethod(lambda pid: ['spotify:track:in'])
            near_track = staticmethod(lambda uri: {'name': 'Song', 'artist': 'x'})
            artist_names = staticmethod(lambda ids: {'x': 'Singer'})
            refuse_for_box = staticmethod(lambda *a: test.calls.append(('refuse',) + a))
            forget_near_box = staticmethod(lambda uid: None)
            get_stat_by_uri = staticmethod(lambda uri: types.SimpleNamespace(option_type=test.status))
            set_track_status = staticmethod(lambda uri, s: test.calls.append(('status', s)))

        class Engine(Answers):
            dbHandler = Db
            username = 'me'

            def _incoming_playlist(self):
                return 'spotify:playlist:inc'

            def _track_in_playlist(self, uri, playlist_uri):
                return test.waiting

            def set_in_playlist(self, uri, pid, inside):
                if pid == 'inc' and test.refused:
                    raise RuntimeError('quota')
                test.calls.append((pid, uri, inside))
        self.o2m = Engine()

    def test_the_first_playlist_then_the_one_asked_for(self):
        self.assertEqual(self.o2m.accept_for_box('u', 'spotify:track:a')['where'], 'One')
        self.assertEqual(self.o2m.accept_for_box('u', 'spotify:track:a', 'p2')['where'], 'Two')
        self.assertIn(('p1', 'spotify:track:a', True), self.calls)
        self.assertIn(('p2', 'spotify:track:a', True), self.calls)
        self.assertNotIn('save', self.calls)

    def test_not_twice_in_the_same_playlist(self):
        self.o2m.accept_for_box('u', 'spotify:track:in')
        self.assertNotIn(('p1', 'spotify:track:in', True), self.calls)

    def test_no_playlist_of_ours_a_line_of_the_box(self):
        self.targets = []
        self.assertEqual(self.o2m.accept_for_box('u', 'spotify:track:a')['where'], 'Groove')
        self.assertEqual(self.box.data, 'spotify:playlist:p1\n#Song — Singer\nspotify:track:a')
        self.assertIn('save', self.calls)

    def test_an_incoming_track_leaves_incoming(self):
        self.status = 'incoming'
        self.assertTrue(self.o2m.accept_for_box('u', 'spotify:track:a')['left_incoming'])
        self.assertEqual(self.calls.index(('p1', 'spotify:track:a', True)), 0)
        self.assertIn(('inc', 'spotify:track:a', False), self.calls)
        self.assertIn(('status', 'library'), self.calls)

    def test_already_out_of_it_nothing_is_removed(self):
        self.status, self.waiting = 'incoming', False
        self.assertFalse(self.o2m.accept_for_box('u', 'spotify:track:a')['left_incoming'])
        self.assertNotIn(('inc', 'spotify:track:a', False), self.calls)
        self.assertIn(('status', 'library'), self.calls)

    def test_a_new_track_has_its_place_too_a_favourite_keeps_its_status(self):
        self.status = 'new'
        self.o2m.accept_for_box('u', 'spotify:track:a')
        self.assertIn(('status', 'library'), self.calls)
        self.calls.clear()
        self.status = 'favorites'
        self.o2m.accept_for_box('u', 'spotify:track:a')
        self.assertNotIn(('status', 'library'), self.calls)

    def test_refused_by_spotify_it_is_still_incoming(self):
        self.status, self.refused = 'incoming', True
        answer = self.o2m.accept_for_box('u', 'spotify:track:a')
        self.assertEqual((answer['ok'], answer['left_incoming']), (True, False))
        self.assertNotIn(('status', 'library'), self.calls)

    def test_what_cannot_be(self):
        for args in (('nobody', 'spotify:track:a'), ('u', 'podcast+x'), ('u', 'spotify:track:a', 'other')):
            with self.assertRaises(ValueError):
                self.o2m.accept_for_box(*args)


if __name__ == '__main__':
    unittest.main()
