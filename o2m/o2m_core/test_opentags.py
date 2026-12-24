"""Tags from ListenBrainz: what is asked, what is kept, what an outage is not.

Run from the o2m/ directory:  python3 -m unittest o2m_core.test_opentags
"""

import unittest
from unittest import mock

import requests

from o2m_core import opentags
from o2m_core.opentags import OpenTags, Unavailable

ME, GUEST = 'mbid-me', 'mbid-guest'


def entry(track=(), album=(), artist=()):
    def rows(tags, **more):
        return [{'tag': t, 'count': c, **more} for t, c in tags]
    return {'artist': {'artists': [{'artist_mbid': ME}, {'artist_mbid': GUEST}]},
            'tag': {'recording': rows(track), 'release_group': rows(album),
                    'artist': rows(artist, artist_mbid=ME) + rows([('guest', 99)], artist_mbid=GUEST)}}


class Server:
    """Knows the songs of `songs` ({title: entry}); `bad` answers come first."""

    def __init__(self, songs=None, similar=(), bad=()):
        self.songs, self.similar, self.bad, self.asked = songs or {}, similar, list(bad), []

    def __call__(self, method, url, timeout=None, json=None, params=None):
        self.asked.append(url.rsplit('org/', 1)[1])
        if self.bad:
            bad = self.bad.pop(0)
            if isinstance(bad, Exception):
                raise bad
            return mock.Mock(status_code=bad)
        if 'acr-lookup' in url:
            data = [{'index': i, 'recording_mbid': 'rec-' + q['recording_name']}
                    for i, q in enumerate(json) if q['recording_name'] in self.songs]
        elif 'similar' in url:
            data = [{'name': n, 'score': s} for n, s in self.similar]
        else:
            data = {m: self.songs[m[4:]] for m in params['recording_mbids'].split(',')}
        return mock.Mock(status_code=200, json=lambda: data)


class TestOpenTags(unittest.TestCase):
    def source(self, server):
        self.now, self.slept = 1000.0, []
        p = mock.patch.object(requests.Session, 'request', server)
        p.start()
        self.addCleanup(p.stop)
        return OpenTags(sleep=self.slept.append, clock=lambda: self.now)

    def test_the_three_levels_of_one_answer(self):
        s = Server({'Roads': entry([('slow', 1), ('trip hop', 7)], [('downtempo', 3)], [('electronic', 8)])})
        o = self.source(s)
        self.assertEqual(o.tags('track', 'Portishead', 'Roads'), [('trip hop', 7), ('slow', 1)])
        self.assertEqual(o.tags('album', 'Portishead', 'Roads'), [('downtempo', 3)])
        self.assertEqual(o.tags('artist', 'Portishead', 'Roads'), [('electronic', 8)])   # not the guest's
        self.assertEqual(len(s.asked), 2)

    def test_many_tracks_in_two_requests(self):
        songs = {f's{n}': entry([('rock', 1)]) for n in range(20)}
        s = Server(songs)
        o = self.source(s)
        o.prime([('A', t) for t in songs])
        for t in songs:
            self.assertEqual(o.tags('track', 'A', t), [('rock', 1)])
        self.assertEqual(len(s.asked), 2)

    def test_the_release_and_the_guests_are_left_out_of_the_question(self):
        s = Server({'Song': entry([('rock', 1)])})
        self.assertEqual(self.source(s).tags('track', 'A, B', 'Song - Remastered 2009'), [('rock', 1)])

    def test_unknown_is_an_answer_and_is_kept(self):
        s = Server()
        o = self.source(s)
        self.assertIsNone(o.about('A', 'x'))
        self.assertIsNone(o.about('A', 'x'))
        self.assertEqual(len(s.asked), 1)
        self.now += opentags.KEEP + 1
        o.about('A', 'x')
        self.assertEqual(len(s.asked), 2)

    def test_a_bad_minute_is_waited_out(self):
        s = Server({'x': entry([('rock', 1)])}, bad=[requests.ConnectionError()])
        self.assertEqual(self.source(s).tags('track', 'A', 'x'), [('rock', 1)])
        self.assertEqual(self.slept, [opentags.PAUSE])

    def test_an_outage_is_not_an_absence_of_tags(self):
        s = Server({'x': entry([('rock', 1)])}, bad=[503] * opentags.TRIES)
        o = self.source(s)
        with self.assertRaises(Unavailable):
            o.tags('track', 'A', 'x')
        with self.assertRaises(Unavailable):   # and it is left alone for a while
            o.tags('track', 'A', 'y')
        self.assertEqual(len(s.asked), opentags.TRIES)
        self.now += opentags.DOWN + 1
        self.assertEqual(o.tags('track', 'A', 'x'), [('rock', 1)])

    def test_a_refused_request_says_nothing_of_the_next(self):
        s = Server({'x': entry([('rock', 1)])}, bad=[400])
        o = self.source(s)
        with self.assertRaises(Unavailable):
            o.about('A', 'x')
        self.assertEqual(o.tags('track', 'A', 'x'), [('rock', 1)])

    def test_similar_artists_through_a_song_it_knows(self):
        s = Server({'b': entry()}, similar=[('Far', 5), ('Near', 20)])
        o = self.source(s)
        self.assertEqual(o.similar('A', ['a', 'b']), [('Near', 1.0), ('Far', 0.25)])
        asked = len(s.asked)
        self.assertEqual(o.similar('A', ['a', 'b'])[0][0], 'Near')
        self.assertEqual(len(s.asked), asked)
        self.assertEqual(o.similar('A', []), [])


class TestWikidata(unittest.TestCase):
    def ask(self, ids, *rows, status=200):
        data = {'results': {'bindings': [{'s': {'value': s}, 'g': {'value': g}} for s, g in rows]}}
        with mock.patch.object(requests, 'post', return_value=mock.Mock(
                status_code=status, json=lambda: data)) as self.post:
            return opentags.wikidata_genres(ids)

    def test_genres_as_tags_say_them(self):
        got = self.ask(['a1', 'b2'], ('a1', 'rock music'), ('a1', 'Trip hop'), ('a1', 'rock'))
        self.assertEqual(got, {'a1': ['rock', 'trip hop']})

    def test_only_ids_go_in_the_query(self):
        self.ask(['a1', '"} DROP', None])
        self.assertIn('{ "a1" }', self.post.call_args[1]['data']['query'])
        self.assertNotIn('DROP', self.post.call_args[1]['data']['query'])

    def test_an_outage_is_not_an_absence(self):
        with self.assertRaises(Unavailable):
            self.ask(['a1'], status=502)


if __name__ == '__main__':
    unittest.main()
