"""What leaves compressed, and what must not.

Run from the o2m/ directory:  python3 -m unittest o2m_core.test_compress
"""

import gzip
import os
import tempfile
import unittest

from flask import Flask, Response, jsonify, send_from_directory

from o2m_api import compress


class TestCompression(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.write('page.html', b'<p>hello</p>' * 500)
        self.write('a.mp3', b'\0' * 5000)
        app = Flask(__name__)
        compress.register(app, None)
        app.add_url_rule('/f/<name>', 'f', lambda name: send_from_directory(self.dir.name, name))
        app.add_url_rule('/big', 'big', lambda: jsonify(['abc'] * 1000))
        app.add_url_rule('/small', 'small', lambda: jsonify('abc'))
        app.add_url_rule('/stream', 'stream', lambda: Response(
            (b'x' * 2000 for _ in range(2)), mimetype='text/plain', direct_passthrough=True))
        self.c = app.test_client()

    def write(self, name, data):
        with open(os.path.join(self.dir.name, name), 'wb') as f:
            f.write(data)

    def get(self, path, **headers):
        return self.c.get(path, headers={'Accept-Encoding': 'gzip', **headers})

    def test_a_page_and_an_answer_leave_compressed_and_read_the_same(self):
        for path in ('/f/page.html', '/f/page.html', '/big'):
            plain, packed = self.c.get(path), self.get(path)
            self.assertNotIn('Content-Encoding', plain.headers)
            self.assertEqual(packed.headers['Content-Encoding'], 'gzip')
            self.assertEqual(packed.content_length, len(packed.data))
            self.assertLess(len(packed.data), len(plain.data) / 5)
            self.assertEqual(gzip.decompress(packed.data), plain.data)
            self.assertIn('Accept-Encoding', packed.headers['Vary'])

    def test_a_changed_file_is_compressed_again(self):
        self.get('/f/page.html')
        self.write('page.html', b'<p>changed</p>' * 501)
        self.assertIn(b'changed', gzip.decompress(self.get('/f/page.html').data))

    def test_a_browser_that_has_it_gets_304(self):
        first = self.get('/f/page.html')
        again = self.get('/f/page.html', **{'If-None-Match': first.headers['ETag']})
        self.assertEqual((again.status_code, again.data), (304, b''))

    def test_audio_ranges_streams_and_small_answers_are_left_alone(self):
        self.assertNotIn('Content-Encoding', self.get('/f/a.mp3').headers)
        part = self.get('/f/page.html', Range='bytes=0-1999')
        self.assertEqual((part.status_code, len(part.data)), (206, 2000))
        self.assertNotIn('Content-Encoding', part.headers)
        self.assertNotIn('Content-Encoding', self.get('/stream').headers)
        self.assertNotIn('Content-Encoding', self.get('/small').headers)


if __name__ == '__main__':
    unittest.main()
