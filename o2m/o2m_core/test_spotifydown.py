"""The AUTO mix when Spotify cannot be asked: the playlists bucket draws from the
cache, a client missed at startup is built later, and the news bucket never draws
a TV box. (An o2m started before the network queued 23 tracks for 30.)"""
import threading
import unittest
from unittest import mock

import spotipy
from peewee import SqliteDatabase
from spotipy.oauth2 import SpotifyOauthError

from o2m_core import spotifyhandler as sh
from o2m_core.dbhandler import DatabaseHandler
from o2m_core.o2mmodels import Box


class FakeDb:
    def __init__(self, playlists, hidden=()):
        self.playlists, self.hidden = playlists, set(hidden)

    def get_hidden_playlist_ids(self):
        return self.hidden

    def get_all_cached_playlist_ids(self, in_library_only=False):
        return list(self.playlists)

    def get_playlist_track_uris(self, pid):
        return self.playlists[pid]

    def get_random_played_track_uris(self, limit):
        return ['spotify:track:heard']


def handler(sp=None, db=None):
    h = sh.SpotifyHandler.__new__(sh.SpotifyHandler)
    h.sp, h._db = sp, db
    h._rate_limited_until = 0
    h._last_retry_after = None
    h._sp_lock = threading.RLock()
    h._reconnect_thread = None
    h.cache_path, h.instance_cache_path, h.scope = 'overlay', 'instance', 'x'
    return h


class TestPlaylistsFallback(unittest.TestCase):
    def setUp(self):
        self.db = FakeDb({'a': ['spotify:track:1'], 'b': ['spotify:track:2'],
                          'h': ['spotify:track:3']}, hidden=['h'])

    def check_cached(self, h):
        uris, links = h.get_playlists_tracks(10)
        self.assertEqual(dict(zip(uris, links)),
                         {'spotify:track:1': 'spotify:playlist:a',
                          'spotify:track:2': 'spotify:playlist:b'})

    def test_no_client(self):
        self.check_cached(handler(None, self.db))

    def test_connection_cut(self):
        sp = mock.Mock()
        sp.current_user_playlists.side_effect = ConnectionError('Connection aborted.')
        self.check_cached(handler(sp, self.db))

    def test_rate_limit_met_on_the_listing_is_remembered(self):
        sp = mock.Mock()
        sp.current_user_playlists.side_effect = spotipy.SpotifyException(429, -1, 'slow')
        h = handler(sp, self.db)
        h._on_rate_limit = mock.Mock()
        self.check_cached(h)
        h._on_rate_limit.assert_called_once()

    def test_empty_cache_falls_back_to_history(self):
        self.assertEqual(handler(None, FakeDb({})).get_playlists_tracks(3),
                         (['spotify:track:heard'], ['o2m:history']))

    def test_an_empty_listing_is_an_answer(self):
        sp = mock.Mock()
        sp.current_user_playlists.return_value = {'items': []}
        self.assertEqual(handler(sp, self.db).get_playlists_tracks(3), ([], []))


DEAD = SpotifyOauthError('revoked', error='invalid_grant')
DOWN = ConnectionError('NameResolutionError')


class TestReconnect(unittest.TestCase):
    """`answers` is what checking each cache gives, in order: True or an error."""

    def load(self, h, answers):
        auth = mock.Mock()
        auth.validate_token.side_effect = answers
        cache = mock.Mock()
        cache.get_cached_token.return_value = {'scope': 'x'}
        for p in (mock.patch.object(spotipy.oauth2, 'SpotifyOAuth', return_value=auth),
                  mock.patch.object(spotipy.cache_handler, 'CacheFileHandler', return_value=cache)):
            p.start()
            self.addCleanup(p.stop)

    def test_network_down_at_startup_retries_until_connected(self):
        h = handler()
        self.load(h, [DOWN, DOWN, DOWN, DOWN, True])
        with mock.patch.object(h, '_start_reconnect') as start:
            self.assertIsNone(h.reload_sp())
            start.assert_called_once()
        self.assertIsNone(h.sp)
        waits = []
        h._reconnect_thread = object()
        h._reconnect_loop(sleep=waits.append)
        self.assertEqual(waits, [15, 30])
        self.assertIsNotNone(h.sp)
        self.assertIsNone(h._reconnect_thread)

    def test_revoked_tokens_are_not_retried(self):
        h = handler()
        self.load(h, [DEAD, DEAD])
        with mock.patch.object(h, '_start_reconnect') as start:
            self.assertIsNone(h.reload_sp())
            start.assert_not_called()

    def test_the_preferred_account_is_retried_behind_the_fallback(self):
        h = handler()
        self.load(h, [DOWN, True])
        with mock.patch.object(h, '_start_reconnect') as start:
            self.assertEqual(h.reload_sp(), 'instance')
            start.assert_called_once()

    def test_a_working_token_starts_nothing(self):
        h = handler()
        self.load(h, [True])
        with mock.patch.object(h, '_start_reconnect') as start:
            self.assertEqual(h.reload_sp(), 'overlay')
            start.assert_not_called()

    def test_the_wait_is_capped(self):
        h = handler()
        self.load(h, [DOWN, DOWN] * 7 + [True])
        waits = []
        h._reconnect_loop(sleep=waits.append)
        self.assertEqual(waits, [15, 30, 60, 120, 240, 300, 300, 300])

    def test_one_thread_at_a_time(self):
        h = handler()
        with mock.patch.object(threading, 'Thread') as thread:
            h._start_reconnect()
            h._start_reconnect()
            thread.assert_called_once()


class TestNewsSourceBox(unittest.TestCase):
    def setUp(self):
        self.mem = SqliteDatabase(':memory:')
        self.ctx = self.mem.bind_ctx([Box])
        self.ctx.__enter__()
        self.mem.create_tables([Box])
        self.db = DatabaseHandler.__new__(DatabaseHandler)

    def tearDown(self):
        self.ctx.__exit__(None, None, None)
        self.mem.close()

    def test_a_tv_box_is_never_drawn(self):
        Box.create(uid='tv', option_type='new', data='# Vava\n08:00-19:00 > tv:https://youtu.be/abcdefghijk')
        self.assertIsNone(self.db.get_news_source_box())
        Box.create(uid='news', option_type='new', data='spotify:playlist:abc')
        self.assertEqual({self.db.get_news_source_box().uid for _ in range(30)}, {'news'})


if __name__ == '__main__':
    unittest.main()
