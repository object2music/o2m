"""The service started by the extension: its configuration, its life, its place.

Run from mopidy/mopidy-o2m:  python3 -m unittest discover -s tests
(no Mopidy needed: service.py imports none of it).
"""

import configparser
import logging
import pathlib
import stat
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "mopidy_o2m"))
import service  # noqa: E402

logging.getLogger("service").setLevel(logging.CRITICAL)


def config(**o2m):
    return {"o2m": {"api_url": "http://o2m:6681/api/", "serve": True, **o2m},
            "http": {"hostname": "::", "port": 6680}, "local": {"media_dir": "/music"}}


class TestService(unittest.TestCase):

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = pathlib.Path(folder.name)
        nobody = mock.patch.object(service, "someone_answers", return_value=False)
        nobody.start()
        self.addCleanup(nobody.stop)

    def checkout(self, code):
        (self.dir / "main.py").write_text(code)
        return config(service_dir=str(self.dir))

    def until(self, test, seconds=8):
        end = time.monotonic() + seconds
        while time.monotonic() < end and not test():
            time.sleep(0.02)
        return test()

    def test_the_address_changes_only_when_it_serves(self):
        self.assertEqual(service.api_url(config()), "http://127.0.0.1:6681/api/")
        self.assertEqual(service.api_url(config(serve=False, api_url="http://o2m:6681/api")),
                         "http://o2m:6681/api/")

    def test_the_written_conf(self):
        path = service.write_conf(config(discover_level=8, lastfm_api_key="a%b"), self.dir)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        conf = configparser.ConfigParser(interpolation=None)
        conf.read(path)
        self.assertEqual((conf["o2m"]["host_mopidy"], conf["o2m"]["db_type"], conf["o2m"]["discover_level"],
                          conf["o2m"]["lastfm_api_key"], conf["local"]["media_dir"]),
                         ("127.0.0.1", "sqlite", "8", "a%b", "/music"))

    def test_it_runs_with_its_folder_and_stops(self):
        s = service.Service(self.checkout(
            "import os, time\nopen('ran', 'w').write(os.environ['O2M_EVENT_SOURCE'] + os.environ['O2M_CONF'])\n"
            "time.sleep(60)"), self.dir / "data")
        s.start()
        ran = self.dir / "data" / "ran"
        self.assertTrue(self.until(lambda: ran.exists() and ran.read_text()))
        self.assertEqual(ran.read_text(), f"http{self.dir / 'data' / 'o2m.conf'}")
        s.stop()
        self.assertIsNotNone(s._process.poll())
        s._thread.join(5)
        self.assertFalse(s._thread.is_alive())

    def test_it_starts_again_after_a_crash(self):
        with mock.patch.object(service, "FIRST_WAIT", 0.01):
            s = service.Service(self.checkout("open('runs', 'a').write('x')\nraise SystemExit(3)"), self.dir)
            s.start()
            self.assertTrue(self.until(lambda: (self.dir / "runs").exists()
                                       and len((self.dir / "runs").read_text()) >= 3))
            s.stop()

    def test_it_leaves_a_running_service_alone(self):
        service.someone_answers.return_value = True
        s = service.Service(self.checkout("open('ran', 'w')"), self.dir)
        s._run()
        self.assertIsNone(s._process)

    def test_no_service_to_run_is_said_and_harmless(self):
        s = service.Service(config(service_dir=str(self.dir / "nowhere")), self.dir)
        s._run()
        self.assertIsNone(s._process)


if __name__ == "__main__":
    unittest.main()
