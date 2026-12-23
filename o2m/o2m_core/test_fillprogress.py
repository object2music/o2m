"""The fill's journal and the queue's figures, as the page's dashboard reads them."""
import datetime
import threading
import types
import unittest

from o2m_core.fillprogress import FillProgress, line_label, mood_of, origin_of, queue_rows, source_of, status_of
from o2m_core.o2mmodels import Track


class TestProgress(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.p = FillProgress(clock=lambda: self.now)

    def test_a_cascade_counts_its_target_once(self):
        p = self.p
        p.begin()
        with p.nesting():
            p.enter_box('Auto music', 30)
            with p.nesting():
                p.enter_box('Chansons', 10)
                p.step('Playlist', 10); p.examined(80); p.kept(10)
                self.assertEqual(p.snapshot()['step'], {
                    'box': 'Chansons', 'source': 'Playlist', 'target': 10, 'examined': 80, 'got': 10})
            p.step('Favorites', 6); p.examined(18); p.kept(5)
            self.assertEqual(p.snapshot()['step']['box'], 'Auto music')
        self.now = 4.0
        p.end()
        self.now = 9.0
        s = p.snapshot()
        self.assertEqual((s['busy'], s['target'], s['examined'], s['kept'], s['elapsed'], s['step']),
                         (False, 30, 98, 15, 4.0, None))
        self.assertEqual([(d['source'], d['got']) for d in s['done']], [('Playlist', 10), ('Favorites', 5)])

    def test_two_boxes_side_by_side_add_up_even_when_one_fails(self):
        p = self.p
        p.begin()
        with self.assertRaises(ValueError):
            with p.nesting():
                p.enter_box('A', 10)
                raise ValueError
        with p.nesting():
            p.enter_box('B', 20)
        p.end()
        self.assertEqual(p.snapshot()['target'], 30)

    def test_a_lines_count_never_lands_on_another_step(self):
        p = self.p
        p.begin()
        line = p.step('Auto mix', 30)
        p.step('New', 3); p.kept(2)
        p.got(line, 28)
        self.assertEqual(p.snapshot()['step']['got'], 2)
        p.got(p.step('Playlist', 5), 5)
        self.assertEqual(p.snapshot()['step']['got'], 5)

    def test_a_replacement_adds_nothing_to_the_total(self):
        self.p.begin(); self.p.step('Recommendations', 3); self.p.kept(1, count=False)
        self.assertEqual((self.p.snapshot()['kept'], self.p.snapshot()['step']['got']), (0, 1))

    def test_a_resolution_outside_a_fill_leaves_no_trace(self):
        p = self.p
        p.begin()
        def resolve():
            with p.nesting():
                p.enter_box('Other', 50); p.step('x', 5); p.examined(9); p.kept(9)
        t = threading.Thread(target=resolve); t.start(); t.join()
        s = p.snapshot()
        self.assertEqual((s['target'], s['examined'], s['kept'], s['step'], s['done']), (0, 0, 0, None, []))

    def test_a_new_fill_starts_from_nothing(self):
        p = self.p
        p.begin(); p.begin(); p.kept(3); p.end()
        self.assertTrue(p.snapshot()['busy'])
        p.end(); p.begin()
        self.assertEqual((p.snapshot()['id'], p.snapshot()['kept']), (2, 0))


class TestNames(unittest.TestCase):
    def test_line_label(self):
        for line, want in (('auto:library', 'Auto mix'), ('tag:new wave', 'Tag new wave'),
                           ('rf:sujet:climat@inter', 'Subject climat'), ('spotify:playlist:1', 'Playlist'),
                           ('infos:library', 'News bulletin'), ('podcast+https://a/b', 'Podcast'), ('??', 'Source')):
            self.assertEqual(line_label(line), want)
        self.assertEqual(line_label('spotify:playlist:1', {'spotify:playlist:1': 'playlist:Vava'}), 'Vava')

    def test_status(self):
        for ot, kind, want in (('normal', 'music', 'library'), ('', 'music', 'new'), (None, 'voice', 'podcast'),
                               ('info', 'voice', 'info'), ('library', 'radio', 'radio'), ('hidden', 'music', 'hidden'),
                               ('trash', 'music', 'trash'), ('tv', 'music', 'other')):
            self.assertEqual(status_of(ot, kind), want)

    def test_mood(self):
        def mood(word, energy=None, valence=None, kind='music'):
            return mood_of(types.SimpleNamespace(mood=word, energy=energy, valence=valence), kind)
        self.assertEqual(mood('dark', .9, .9), 'dark')        # the word wins over the place
        self.assertEqual(mood('_', .8, .2), 'energetic')
        self.assertEqual(mood(None, .2, .8), 'calm')
        self.assertIsNone(mood('_'))
        self.assertIsNone(mood('happy', kind='voice'))
        self.assertIsNone(mood_of(None, 'music'))

    def test_source(self):
        self.assertEqual(source_of({'library_link': 'o2m:history', 'option_type': 'library'}, '', 'Auto'), 'Habits')
        self.assertEqual(source_of({'library_link': '', 'option_type': 'info'}, '', 'Radio Infos'), 'Radio Infos')
        self.assertEqual(source_of({'library_link': 'spotify:playlist:1', 'option_type': 'library',
                                    'library_display': 'playlist:Vava'}, '', 'Auto'), 'Vava')
        self.assertEqual(source_of(None, 'Reco', ''), 'Recommendations')
        self.assertEqual(source_of(None, '', ''), 'Added by hand')


    def test_origin_is_the_kind_of_the_source(self):
        def origin(link='', bucket='library', display='', box='', in_library='', kind='music'):
            return origin_of({'library_link': link, 'option_type': bucket, 'library_display': display,
                              'box_id': box}, in_library, 'u', kind)
        self.assertEqual(origin('spotify:playlist:1', display='playlist:Vava'), 'playlists')
        # The incoming box read through its playlist is still a playlist.
        self.assertEqual(origin('spotify:playlist:1', 'incoming', 'playlist:Incoming'), 'playlists')
        self.assertEqual(origin(bucket='incoming'), 'discovery')
        self.assertEqual(origin('spotify:playlist:1', display='Reco'), 'discovery')
        self.assertEqual(origin('spotify:album'), 'albums')
        self.assertEqual(origin('spotify:artist:9', display='artist:Bashung'), 'albums')
        self.assertEqual(origin(box='obj:spotify:album:9'), 'albums')
        self.assertEqual(origin('tag:jazz', display='tag:jazz'), 'tags')
        self.assertEqual(origin('tag:jazz', in_library='playlist:Vava'), 'tags')
        self.assertEqual(origin('spotify:playlist:1', display='tag:indie'), 'tags')
        self.assertEqual(origin(bucket='new', in_library='playlist:Vava'), 'discovery')
        self.assertEqual(origin('o2m:history'), 'habits')
        self.assertEqual(origin('o2m:favorites'), 'favorites')
        self.assertEqual(origin(kind='voice'), 'spoken')
        self.assertEqual(origin(kind='radio'), 'radio')
        self.assertEqual(origin_of(None, 'album:Fip', 'u', 'music'), 'albums')
        self.assertEqual(origin_of(None, '', 'u', 'music'), 'other')


class TestRows(unittest.TestCase):
    def test_rows(self):
        from playhouse.sqlite_ext import SqliteDatabase
        now = datetime.datetime(2026, 12, 23, 12)
        db = SqliteDatabase(':memory:')
        with db.bind_ctx([Track]):
            db.create_tables([Track])
            Track.create(uri='spotify:track:a', option_type='library', read_count=4, popularity=.756, mood='happy',
                         last_read_date=now - datetime.timedelta(days=9, hours=3), duration_ms=1000)
            # A row is stamped when it is opened: a date is not a play.
            Track.create(uri='spotify:track:b', option_type='new', read_count=0, last_read_date=now)
            tl = [types.SimpleNamespace(tlid=i, track=types.SimpleNamespace(uri=u, name=n, length=ms)) for i, (u, n, ms)
                  in enumerate([('file:///a.mp3', 'A', None), ('spotify:track:b', 'B', 2000), ('http://r/x', 'R', None)])]
            o = types.SimpleNamespace(
                mopidyHandler=types.SimpleNamespace(tracklist=types.SimpleNamespace(
                    get_tl_tracks=lambda: tl, index=lambda: 1)),
                get_spotify_uri=lambda u: 'spotify:track:a' if u.startswith('file:') else u,
                is_radio_uri=lambda u: u.startswith('http'), _is_spoken_uri=lambda u: False,
                box_label=lambda uid: 'Auto', _track_info={0: {'box_id': '1', 'library_link': 'o2m:favorites'}})
            d = queue_rows(o, now)
        a, b, r = d['items']
        self.assertEqual(d['index'], 1)
        self.assertEqual((a['days'], a['pop'], a['ms'], a['source'], a['box']), (9, .76, 1000, 'Favorites', 'Auto'))
        self.assertEqual((b['days'], b['status'], b['ms']), (None, 'new', 2000))
        self.assertEqual((a['mood'], b['mood'], r['mood']), ('happy', None, None))
        self.assertEqual((r['kind'], r['status'], r['ms']), ('radio', 'radio', 0))


if __name__ == '__main__':
    unittest.main()
