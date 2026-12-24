"""An o2m started before its database, and the tables it owes once it answers.

Run from the o2m/ directory:  python3 -m unittest o2m_core.test_catchup
"""

import time
import unittest
from unittest import mock

from o2m_core import dbhandler as dh


def until(cond, limit=3):
    end = time.monotonic() + limit
    while not cond() and time.monotonic() < end:
        time.sleep(0.01)
    return cond()


class TestTheSchemaIsCaughtUp(unittest.TestCase):

    def start(self, answers, setup=None):
        """A handler whose database answers per `answers` (then keeps the last)."""
        seq = list(answers)

        def probe():
            up = seq.pop(0) if len(seq) > 1 else seq[0]
            if not up:
                raise OSError('refused')

        later = dh.DatabaseHandler._catch_up_later
        for p in (mock.patch.object(dh, 'probe_reachable', probe),
                  mock.patch.object(dh, 'setup_database', setup or mock.Mock()),
                  mock.patch.object(dh.DatabaseHandler, 'get_all_boxs', lambda s: ['box']),
                  mock.patch.object(dh, 'DbState', lambda p: _State(p)),
                  mock.patch.object(dh.DatabaseHandler, '_catch_up_later', autospec=True,
                                    side_effect=lambda s: later(s, first_s=0.01, max_s=0.02))):
            p.start()
            self.addCleanup(p.stop)
        h = dh.DatabaseHandler()
        return h, dh.setup_database, dh.DatabaseHandler._catch_up_later

    def test_a_database_that_comes_later_gets_its_tables(self):
        h, setup, _ = self.start([False, False, True])
        self.assertTrue(until(lambda: h._schema_ready))
        setup.assert_called_once()
        self.assertEqual(h.boxs, ['box'])

    def test_a_failed_setup_is_tried_again(self):
        h, setup, _ = self.start([False, True], mock.Mock(side_effect=[RuntimeError('busy'), None]))
        self.assertTrue(until(lambda: h._schema_ready))
        self.assertEqual(setup.call_count, 2)

    def test_a_database_already_there_starts_no_thread(self):
        h, setup, later = self.start([True])
        self.assertTrue(h._schema_ready)
        later.assert_not_called()
        setup.assert_called_once()


class _State(dh.DbState):
    """The real verdict, with no 30 s wait between two probes."""

    def __init__(self, probe):
        super().__init__(probe)
        self.retry_s = 0


if __name__ == '__main__':
    unittest.main()
