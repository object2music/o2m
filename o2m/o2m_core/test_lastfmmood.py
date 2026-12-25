"""The mood of a track is read from ITS tags before its artist's, whoever gives them.

Run from the o2m/ directory:  python3 -m unittest o2m_core.test_lastfmmood
"""

import unittest
from unittest import mock

import requests

from o2m_core import spotifyhandler as sh
from o2m_core.opentags import Unavailable


def handler(key='k'):
    h = sh.SpotifyHandler.__new__(sh.SpotifyHandler)
    h._db = None
    h._lastfm_api_key = key
    h._tag_mood_map = {}
    h._open_tags = mock.Mock()
    h._open_tags.tags.side_effect = lambda level, artist, track: []
    return h


def answer(*tags):
    return mock.Mock(json=lambda: {'toptags': {'tag': [{'name': n, 'count': c} for n, c in tags]}})


REFUSED = mock.Mock(json=lambda: {'error': 33, 'message': 'Pro Required'})


class TestTheTrackIsAskedFirst(unittest.TestCase):

    def test_the_track_s_own_tags_decide(self):
        h = handler()
        with mock.patch.object(requests, 'get', return_value=answer(('metal', 100))) as get:
            mood, energy, valence = h._get_track_mood('A & B', 'Song')
        self.assertIn('method=track.getTopTags', get.call_args[0][0])
        self.assertIn('artist=A%20%26%20B', get.call_args[0][0])
        self.assertGreater(energy, 0.5)
        self.assertIsNotNone(mood)
        self.assertEqual(get.call_count, 1)

    def test_then_the_album_s(self):
        h = handler()
        with mock.patch.object(requests, 'get', side_effect=[answer(), answer(('ambient', 50))]) as get:
            _, energy, _ = h._get_track_mood('A', 'Song', album_name='LP')
        self.assertIn('method=album.getTopTags', get.call_args[0][0])
        self.assertLess(energy, 0.5)


class TestARefusedKey(unittest.TestCase):

    def test_the_other_source_answers_and_the_key_is_left_alone(self):
        h = handler()
        h._open_tags.tags.side_effect = lambda level, artist, track: [('metal', 3)] if level == 'track' else []
        with mock.patch.object(requests, 'get', return_value=REFUSED) as get:
            for _ in range(3):
                self.assertGreater(h._get_track_mood('A', 'Song', 'LP')[1], 0.5)
        self.assertEqual(get.call_count, 1)

    def test_a_batch_is_fetched_together_as_soon_as_it_is_known(self):
        h = handler()
        with mock.patch.object(requests, 'get', return_value=REFUSED):
            h._prime_tags([('A', 'x'), ('B', 'y')])
        h._open_tags.prime.assert_called_once_with([('A', 'x'), ('B', 'y')])

    def test_no_key_at_all(self):
        h = handler(key=None)
        h._open_tags.tags.side_effect = lambda level, artist, track: [('ambient', 1)] if level == 'artist' else []
        self.assertLess(h._get_track_mood('A', 'Song')[1], 0.5)
        self.assertEqual(h._artist_top_tags('A', ['Song']), ['ambient'])


class TestNobodyAnswers(unittest.TestCase):

    def test_it_is_not_nothing_known(self):
        h = handler(key=None)
        h._open_tags.tags.side_effect = Unavailable('down')
        with self.assertRaises(Unavailable):
            h._get_track_mood('A', 'Song')

    def test_nor_filed_as_such(self):
        h = handler(key=None)
        h._db = mock.Mock()
        h._resolve_artist_spotify_id = lambda name, allow_api: None
        for read in ('get_track_genres', 'get_album_genres', 'get_artist_genres'):
            getattr(h._db, read).return_value = []
        h._open_tags.prime.side_effect = h._open_tags.tags.side_effect = Unavailable('down')
        self.assertEqual(h._mood_batch([('u', 't', 'a', None, None)], mark=True), 0)
        h._db.update_track_features.assert_not_called()

    def test_the_artist_the_database_knows_still_gives_a_mood(self):
        h = handler(key=None)
        h._db = mock.Mock()
        h._resolve_artist_spotify_id = lambda name, allow_api: 'id'
        h._db.get_track_genres.return_value = h._db.get_album_genres.return_value = []
        h._db.get_artist_genres.return_value = ['ambient']
        h._open_tags.prime.side_effect = h._open_tags.tags.side_effect = Unavailable('down')
        self.assertEqual(h._mood_batch([('u', 't', 'a', None, None)], mark=True), 1)

    def test_what_the_other_levels_say_is_enough(self):
        h = handler(key='k')
        with mock.patch.object(requests, 'get', side_effect=[requests.Timeout(), answer(('ambient', 50))]):
            self.assertLess(h._get_track_mood('A', 'Song', 'LP')[1], 0.5)

    def test_those_left_out_do_not_hide_the_next(self):
        h = handler(key=None)
        h._db = mock.Mock()
        rows = [(f'u{n}', 't', 'a', None, None) for n in range(5)]
        read = mock.Mock(side_effect=lambda limit: rows[:limit])
        with mock.patch.object(h, '_mood_batch', return_value=0) as batch:
            self.assertEqual(h._mood_batches('x', read, 2, 2), (0, False))
        self.assertEqual([c[0][0] for c in batch.call_args_list], [rows[:2], rows[2:4]])

    def test_nothing_known_is_filed(self):
        h = handler(key=None)
        h._db = mock.Mock()
        h._resolve_artist_spotify_id = lambda name, allow_api: None
        for read in ('get_track_genres', 'get_album_genres', 'get_artist_genres'):
            getattr(h._db, read).return_value = []
        self.assertEqual(h._mood_batch([('u', 't', 'a', None, None)], mark=True), 0)
        h._db.update_track_features.assert_called_once_with('u', mood='_')


class TestWarmupWithoutSpotify(unittest.TestCase):
    STEPS = ('warmup_liked_tracks', 'warmup_saved_albums', 'sync_followed_artists',
             'cache_all_playlists', 'warmup_names', 'warmup_artist_genres', 'warmup_spotify_features',
             'warmup_track_moods', 'warmup_retry_sentinels')
    TAGS = {'warmup_names', 'warmup_artist_genres', 'warmup_track_moods', 'warmup_retry_sentinels'}

    def run_with(self, sp, limited=False, broken=()):
        h = handler(key=None)
        h.sp, h._db, ran = sp, mock.Mock(), set()
        def step(name):
            def run(*args, **kwargs):
                ran.add(name)
                if name in broken:
                    raise RuntimeError(name)
            return run
        with mock.patch.multiple(h, should_warmup=lambda *a: True, fetch_spotify_totals=mock.Mock(),
                                 _is_rate_limited=lambda: limited,
                                 **{n: step(n) for n in self.STEPS}):
            h.warmup_cache()
        return h, ran

    def test_the_tags_do_not_wait_for_spotify(self):
        self.assertEqual(self.run_with(None)[1], self.TAGS)
        self.assertEqual(self.run_with(mock.Mock(), limited=True)[1], self.TAGS)

    def test_a_pass_that_fails_does_not_stop_the_others(self):
        h, ran = self.run_with(mock.Mock(), broken=('sync_followed_artists',))
        self.assertEqual(ran, set(self.STEPS))
        h._db.set_cache_meta.assert_not_called()   # not done: asked again next time


if __name__ == '__main__':
    unittest.main()
