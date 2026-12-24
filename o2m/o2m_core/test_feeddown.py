"""A feed host that does not answer is asked once, not once per feed."""

import io
import types
import unittest
from unittest import mock
from urllib import error as url_error

from o2m_core.engine import spoken
from o2m_core.o2mtomopidy import O2mToMopidy

DEAD = ['https://dead.example/a.xml', 'https://dead.example/b.xml', 'https://dead.example/c.xml']
FINE = 'https://fine.example/a.xml'


class Opener:
    def __init__(self, fail):
        self.fail, self.asked = fail, []

    def open(self, url, timeout=None):
        self.asked.append(url)
        if 'dead' in url:
            raise self.fail
        return io.BytesIO(b'')


class TestFeedDown(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        feed = types.SimpleNamespace(items=lambda order: iter(['episode']))
        for p in (mock.patch.object(spoken.time, 'time', lambda: self.now),
                  mock.patch.object(spoken.feeds, 'parse', lambda source: feed)):
            p.start()
            self.addCleanup(p.stop)

    def handler(self, fail=TimeoutError('The read operation timed out')):
        o = O2mToMopidy.__new__(O2mToMopidy)
        o.option_sort, o.max_results, o._feed_opener = 'desc', 5, Opener(fail)
        return o

    def test_a_dead_host_is_asked_once(self):
        o = self.handler()
        for url in DEAD:
            self.assertEqual(o.get_podcast_from_url(url), [])
        self.assertEqual(o._feed_opener.asked, DEAD[:1])
        self.assertEqual(o.get_podcast_from_url(FINE), ['episode'])   # the others play

    def test_and_asked_again_later(self):
        o = self.handler()
        o.get_podcast_from_url(DEAD[0])
        self.now += o._FEED_DOWN_TTL + 1
        o.get_podcast_from_url(DEAD[1])
        self.assertEqual(o._feed_opener.asked, DEAD[:2])

    def test_an_http_error_says_nothing_of_the_host(self):
        o = self.handler(url_error.HTTPError(DEAD[0], 404, 'Not Found', {}, None))
        for url in DEAD:
            self.assertEqual(o.get_podcast_from_url(url), [])
        self.assertEqual(o._feed_opener.asked, DEAD)


if __name__ == '__main__':
    unittest.main()
