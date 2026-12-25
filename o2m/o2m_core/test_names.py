"""A track has its title and its artists, and an artist its name: every tag starts there.

Run from the o2m/ directory:  python3 -m unittest o2m_core.test_names
"""

import types
import unittest
from unittest import mock

from o2m_core import spotifyhandler as sh
from o2m_core.dbhandler import DatabaseHandler
from o2m_core.o2mmodels import (
    Album, AlbumArtist, AlbumTrack, Artist, ArtistGenre, CacheMeta, Genre, Track, TrackArtist,
)
from o2m_core.opentags import Unavailable
from o2m_core.spotify import warmups
from o2m_core.sqlitedb import O2mSqlite

TABLES = [Album, AlbumArtist, AlbumTrack, Artist, ArtistGenre, CacheMeta, Genre, Track, TrackArtist]


def ns(**k):
    return types.SimpleNamespace(**k)


def track(n, title='Freaky Circus', artists=(('wax', 'Wax Tailor'), ('lif', 'Mr. Lif'))):
    return ns(uri=f'spotify:track:{n}', name=title, length=201444, track_no=3,
              artists=[ns(uri=f'spotify:artist:{i}', name=name) for i, name in artists],
              album=ns(uri='spotify:album:lp', name='Fishing', artists=[]))


class Base(unittest.TestCase):
    def setUp(self):
        self.sql = O2mSqlite(':memory:')
        bound = self.sql.bind_ctx(TABLES)
        bound.__enter__()
        self.addCleanup(bound.__exit__, None, None, None)
        self.sql.create_tables(TABLES)
        self.db = DatabaseHandler.__new__(DatabaseHandler)
        self.h = sh.SpotifyHandler.__new__(sh.SpotifyHandler)
        self.h._db = self.db
        self.h._lastfm_api_key = None
        self.h._open_tags = mock.Mock()
        self.h._open_tags.tags.side_effect = lambda level, artist, title: []
        self.spotify = {}
        self.asked = []
        def lookup(uris):
            self.asked.append(list(uris))
            return {u: [self.spotify[u]] if u in self.spotify else [] for u in uris}
        self.h._mopidy = ns(library=ns(lookup=lookup))
        sleep = mock.patch.object(warmups.time, 'sleep')
        sleep.start()
        self.addCleanup(sleep.stop)


class TestWhatMopidySays(Base):

    def test_a_row_opened_a_moment_ago_is_not_a_known_track(self):
        Track.create(uri='spotify:track:1', read_count=4)
        self.h.cache_track_from_mopidy(track(1))
        row = Track.get_by_id('spotify:track:1')
        self.assertEqual((row.name, row.album_id, row.read_count), ('Freaky Circus', 'lp', 4))
        self.assertEqual([(t.artist_id, t.position) for t in TrackArtist.select().order_by(TrackArtist.position)],
                         [('wax', 0), ('lif', 1)])
        self.assertEqual(Artist.get_by_id('wax').name, 'Wax Tailor')
        self.assertEqual(Album.get_by_id('lp').artist_name, 'Wax Tailor')

    def test_a_named_row_is_left_alone(self):
        self.h.cache_track_from_mopidy(track(1))
        self.h.cache_track_from_mopidy(track(1, title='Other'))
        self.assertEqual(Track.get_by_id('spotify:track:1').name, 'Freaky Circus')

    def test_a_downloaded_file_names_the_track_it_is(self):
        t = track(1)
        t.uri = 'file:///m/x.mp3'
        self.h.cache_track_from_mopidy(t, 'spotify:track:9')
        self.assertEqual([r.uri for r in Track.select()], ['spotify:track:9'])

    def test_a_name_alone_does_not_pass_for_a_whole_artist(self):
        Artist.create(id='lif', name='Kept', followed=1)
        self.db.name_artists([{'id': 'wax', 'name': 'Wax Tailor'}, {'id': 'lif', 'name': 'New'},
                              {'id': None, 'name': 'x'}])
        self.assertIsNone(self.db.get_artist('wax'))
        self.assertEqual({(a.name, a.followed, a.followed_at is None) for a in Artist.select().where(Artist.id == 'wax')},
                         {('Wax Tailor', 0, True)})
        self.assertEqual((Artist.get_by_id('lif').name, Artist.get_by_id('lif').followed), ('Kept', 1))


class TestThePass(Base):

    def test_no_query_reads_the_id_the_shared_database_does_not_have(self):
        self.sql.execute_sql('ALTER TABLE trackartist RENAME COLUMN id TO other')
        Track.create(uri='spotify:track:1', name='x')
        self.assertEqual(self.db.get_unnamed_tracks(), ['spotify:track:1'])
        self.assertFalse(self.db.is_track_named('spotify:track:1'))
        self.assertEqual(self.db.get_tracks_of_unnamed_artists(), [])

    def test_tracks_then_the_artists_left_and_not_again_the_same_week(self):
        Track.create(uri='spotify:track:1', read_count=1)
        Track.create(uri='spotify:track:2', read_count=9)
        Track.create(uri='spotify:track:gone')
        Track.create(uri='podcast+x#1')
        Track.create(uri='spotify:track:3', name='Named')
        TrackArtist.create(track_uri='spotify:track:3', artist_id='solo')
        self.spotify = {t.uri: t for t in (track(1), track(2), track(3, 'Named', (('solo', 'Solo'),)))}
        self.assertEqual(self.h.warmup_names(), 3)
        self.assertEqual(self.asked, [['spotify:track:2', 'spotify:track:1', 'spotify:track:gone'],
                                      ['spotify:track:3']])
        self.assertEqual({a.name for a in Artist.select()}, {'Wax Tailor', 'Mr. Lif', 'Solo'})
        self.assertEqual((self.h.warmup_names(), len(self.asked)), (0, 2))
        self.h.warmup_names(force=True)
        self.assertEqual(self.asked[2:], [['spotify:track:gone']])

    def test_a_mopidy_without_spotify_is_asked_again(self):
        for n in range(3):
            Track.create(uri=f'spotify:track:{n}')
        self.assertEqual(self.h.warmup_names(batch_size=2), 0)
        self.assertIsNone(self.db.get_cache_meta('warmup_names_at')[0])


class TestGenres(Base):

    def setUp(self):
        super().setUp()
        self.db.save_track_metadata(self.h._from_mopidy(track(1)))
        self.db.save_track_metadata(self.h._from_mopidy(track(2, 'B', (('solo', 'Solo'),))))

    def run_with(self, wikidata):
        with mock.patch.object(warmups, 'wikidata_genres', side_effect=wikidata) as asked:
            out = self.h.warmup_artist_genres()
        return out, asked

    def test_wikidata_is_asked_though_a_key_is_there_to_be_refused(self):
        self.h._lastfm_api_key = 'k'
        refused = mock.Mock(json=lambda: {'error': 33, 'message': 'Pro Required'})
        with mock.patch('requests.get', return_value=refused):
            out, asked = self.run_with(lambda ids: {'wax': ['trip hop']})
        self.assertEqual((asked.call_count, out['count_with_genres']), (1, 1))
        self.assertEqual(self.db.get_artist_genres('wax'), ['trip hop'])

    def test_one_slow_answer_does_not_end_the_pass(self):
        self.db.name_artists([{'id': f'a{n}', 'name': 'x'} for n in range(250)])
        self.assertEqual(self.run_with([Unavailable('slow'), {}, {'wax': ['trip hop']}])[1].call_count, 3)
        self.assertEqual(self.db.get_artist_genres('wax'), ['trip hop'])
        self.db.name_artists([{'id': f'b{n}', 'name': 'x'} for n in range(400)])
        self.assertEqual(self.run_with(Unavailable('down'))[1].call_count, 3)

    def test_the_others_go_through_their_songs_even_when_wikidata_is_down(self):
        self.h._open_tags.tags.side_effect = lambda level, artist, title: \
            [('jazz', 3)] if (artist, title) == ('Solo', 'B') else []
        self.run_with(Unavailable('down'))
        self.assertEqual(self.db.get_artist_genres('solo'), ['jazz'])


if __name__ == '__main__':
    unittest.main()
