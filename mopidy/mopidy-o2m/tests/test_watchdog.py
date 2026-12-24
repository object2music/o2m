"""CoreWatchdog's decision: fire only after `limit` seconds with no answer.

Run from mopidy/mopidy-o2m:  python3 -m unittest discover -s tests
(no Mopidy needed: watchdog.py imports none of it).
"""

import sys
import pathlib
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "mopidy_o2m"))
from watchdog import CoreWatchdog  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class Probe:
    """Answers or times out; a timeout costs `timeout` seconds of clock."""

    def __init__(self, clock):
        self.clock = clock
        self.wedged = False

    def __call__(self, timeout):
        if self.wedged:
            self.clock.t += timeout
            raise TimeoutError
        self.clock.t += 0.01


class WatchdogTest(unittest.TestCase):
    def make(self, limit=180, interval=30):
        clock = Clock()
        probe = Probe(clock)
        wd = CoreWatchdog(probe, limit=limit, interval=interval, clock=clock,
                          on_wedged=lambda s: None)
        wd.last_ok = clock()
        return wd, probe, clock

    def tick(self, wd, clock, interval=30):
        clock.t += interval
        return wd.check()

    def test_answering_core_never_fires(self):
        wd, probe, clock = self.make()
        self.assertFalse(any(self.tick(wd, clock) for _ in range(100)))

    def test_fires_only_past_the_limit(self):
        wd, probe, clock = self.make(limit=180, interval=30)
        probe.wedged = True
        fired = [self.tick(wd, clock) for _ in range(4)]
        # each check costs interval + a 29 s timeout: 59, 118, 177 s silent, then 236
        self.assertEqual(fired, [False, False, False, True])

    def test_one_answer_resets_the_count(self):
        """A slow fill holds the core a while, then answers: no fire."""
        wd, probe, clock = self.make(limit=180, interval=30)
        probe.wedged = True
        self.tick(wd, clock)
        self.tick(wd, clock)
        probe.wedged = False
        self.assertFalse(self.tick(wd, clock))
        probe.wedged = True
        self.assertEqual([self.tick(wd, clock) for _ in range(3)], [False, False, False])

    def test_no_fire_while_stopping(self):
        wd, probe, clock = self.make(limit=10, interval=30)
        probe.wedged = True
        wd.stop()
        self.assertFalse(self.tick(wd, clock))

    def test_zero_limit_disables(self):
        wd, probe, clock = self.make(limit=0)
        wd.start()
        self.assertIsNone(wd._thread)


if __name__ == "__main__":
    unittest.main()
