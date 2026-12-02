"""A Mopidy whose core stopped answering ends itself, after saying where it stood.

On 2026-12-02 o2m_1's Mopidy wedged on a plain `next` (a cached .m4a to a music
track): every RPC timed out for two minutes, nothing was logged, the process
ignored SIGTERM and had to be killed. Docker's healthcheck only asks the HTTP
root, which a wedged core does not prevent, so nothing restarted it — and the
kill left no trace of WHERE it was stuck, so the cause could not be found.

This thread asks the core a question every `interval` seconds — the playback
position, which goes through the core AND the audio actor, the two places a
GStreamer state change can hold. When no answer has come for `limit` seconds:
  1. every thread's stack is written to stderr (`faulthandler`, which needs no
     lock and works however wedged the interpreter's other threads are) — the
     diagnosis the first incident lacked;
  2. the process exits. The service runs `restart: always`, and o2m's
     `check_active_boxes_health` refills the tracklist of the boxes still active.

The limit is generous on purpose: the core actor is legitimately busy during a
`tracklist.add` whose lookups are slow (a lossy line on a Pi), and killing a
Mopidy in the middle of a long fill would be the watchdog causing the outage.

Kept free of any Mopidy import so the decision can be tested on its own.
"""

from __future__ import annotations

import faulthandler
import logging
import os
import sys
import threading
import time

logger = logging.getLogger(__name__)

EXIT_CODE = 70  # EX_SOFTWARE


class CoreWatchdog:
    def __init__(self, probe, limit, interval=30.0, on_wedged=None,
                 clock=time.monotonic, name="o2m-core-watchdog"):
        """`probe(timeout)` returns when the core answered, raises otherwise."""
        self.probe = probe
        self.limit = float(limit)
        self.interval = float(interval)
        self.on_wedged = on_wedged or _dump_and_exit
        self.clock = clock
        self.name = name
        self.last_ok = None
        self._stop = threading.Event()
        self._thread = None

    def check(self):
        """One probe. Returns True when the watchdog must fire."""
        now = self.clock()
        if self.last_ok is None:
            self.last_ok = now
        try:
            self.probe(timeout=max(1.0, self.interval - 1.0))
            self.last_ok = self.clock()
            return False
        except Exception as e:  # pykka.Timeout, ActorDeadError, ...
            if self._stop.is_set():
                return False
            silent = self.clock() - self.last_ok
            logger.warning("O2M watchdog: Mopidy core has not answered for %.0fs (%s)",
                           silent, type(e).__name__)
            return silent >= self.limit

    def run(self):
        while not self._stop.wait(self.interval):
            if self.check():
                if self._stop.is_set():
                    return
                self.on_wedged(self.clock() - self.last_ok)
                return

    def start(self):
        if self.limit <= 0:
            logger.info("O2M watchdog: disabled (watchdog_timeout = 0)")
            return
        self.last_ok = self.clock()
        self._thread = threading.Thread(target=self.run, name=self.name, daemon=True)
        self._thread.start()
        logger.info("O2M watchdog: exits Mopidy after %.0fs without an answer from its core",
                    self.limit)

    def stop(self):
        self._stop.set()


def _dump_and_exit(silent):
    logger.error("O2M watchdog: Mopidy core wedged for %.0fs — dumping every thread "
                 "and exiting so the container restarts", silent)
    try:
        sys.stderr.write("\n===== O2M watchdog: stacks of every thread =====\n")
        sys.stderr.flush()
        faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
        sys.stderr.write("===== end of stacks =====\n")
        sys.stderr.flush()
    finally:
        # os._exit, not sys.exit: a wedged actor would hold a clean shutdown
        # exactly as it held SIGTERM on 2026-12-02.
        os._exit(EXIT_CODE)
