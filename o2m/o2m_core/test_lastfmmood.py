"""The mood of a track is read from ITS tags before its artist's.

Run from the o2m/ directory:  python3 -m unittest o2m_core.test_lastfmmood
"""

import unittest
from unittest import mock

import requests

from o2m_core import spotifyhandler as sh


def handler():
    h = sh.SpotifyHandler.__new__(sh.SpotifyHandler)
    h._db = None
    h._lastfm_api_key = 'k'
    h._tag_mood_map = {}
    return h


def answer(*tags):
    return mock.Mock(json=lambda: {'toptags': {'tag': [{'name': n, 'count': c} for n, c in tags]}})


class TestTheTrackIsAskedFirst(unittest.TestCase):

    def test_the_track_s_own_tags_decide(self):
        h = handler()
        with mock.patch.object(requests, 'get', return_value=answer(('metal', 100))) as get, \
             mock.patch.object(h, '_lastfm_get_top_tags') as artist:
            mood, energy, valence = h._lastfm_get_track_mood('A & B', 'Song')
        self.assertIn('method=track.getTopTags', get.call_args[0][0])
        self.assertIn('artist=A%20%26%20B', get.call_args[0][0])
        self.assertGreater(energy, 0.5)
        self.assertIsNotNone(mood)
        artist.assert_not_called()

    def test_then_the_album_s(self):
        h = handler()
        with mock.patch.object(requests, 'get', side_effect=[answer(), answer(('ambient', 50))]) as get:
            _, energy, _ = h._lastfm_get_track_mood('A', 'Song', album_name='LP')
        self.assertIn('method=album.getTopTags', get.call_args[0][0])
        self.assertLess(energy, 0.5)


if __name__ == '__main__':
    unittest.main()
