"""Every query on boxes, tracks, the catalogue and the caches.

`DatabaseHandler` is assembled from the mixins of `o2m_core/database/`, one per domain;
this file keeps the connection: whether the database answers, and its schema.
"""

import logging
import threading
import time

from o2m_core.database.boxes import BoxesMixin
from o2m_core.database.plays import PlaysMixin
from o2m_core.database.spoken import SpokenMixin
from o2m_core.database.channelsettings import ChannelSettingsMixin
from o2m_core.database.artists import ArtistsMixin
from o2m_core.database.moods import MoodsMixin
from o2m_core.database.library import LibraryMixin
from o2m_core.database.playlists import PlaylistsMixin
from o2m_core.database.offline import OfflineMixin
from o2m_core.database.meta import MetaMixin
from o2m_core.database.merges import MergesMixin
from o2m_core.database.nearby import NearbyMixin
from o2m_core.database.reports import ReportsMixin
from o2m_core.dbstate import DbState
from o2m_core.o2mmodels import probe_reachable, setup_database

# One migration run at a time: main.py builds a handler per start attempt, and each
# one built without a database leaves a thread behind, waiting for it.
_SCHEMA_LOCK = threading.Lock()


class DatabaseHandler(BoxesMixin,
                      PlaysMixin,
                      SpokenMixin,
                      ChannelSettingsMixin,
                      ArtistsMixin,
                      MoodsMixin,
                      LibraryMixin,
                      PlaylistsMixin,
                      OfflineMixin,
                      MetaMixin,
                      MergesMixin,
                      NearbyMixin,
                      ReportsMixin):

    def __init__(self):
        self.log = logging.getLogger(__name__)
        self.log.info('DATABASE HANDLER INITIALIZATION')
        # Is the database reachable? On every instance that holds its own it is,
        # once, and nothing here is paid again. pi1 and pi2 read theirs over the
        # internet, and for them this is the difference between starting and not:
        # both calls below query, so a failure used to leave main.py's retry loop
        # sleeping ten seconds for ever and Flask never came up — a machine
        # holding every byte it needs, unable to play one of them.
        self.state = DbState(probe_reachable)
        # The probe first, because it is the cheap question: a 2s socket against
        # the host, where each of the calls below would instead pay
        # `db_connect_timeout` (15s by default) to learn the same thing. A
        # degraded start is then seconds rather than a minute, and an instance
        # whose database answers pays one socket connect, once, at startup.
        if not self.state.available():
            print("[DB] not reachable at startup: starting in degraded mode")
            self.boxs = []
            self._schema_ready = False
            self._catch_up_later()
            return
        try:
            with _SCHEMA_LOCK:
                setup_database()
        except Exception as e:
            # Not fatal, and deliberately not retried here: the schema is a
            # thing to catch up on when the link returns, not a reason to
            # refuse to start. Nothing below writes, so nothing can land on a
            # schema this process could not verify.
            self.state.note_failure(e)
            print(f"[DB] schema not verified, degraded mode: {e}")
        try:
            self.boxs = self.get_all_boxs()
            self.state.note_success()
        except Exception as e:
            self.state.note_failure(e)
            self.boxs = []
        self._schema_ready = not self.state.degraded
        if not self._schema_ready:
            self._catch_up_later()

    # ── the database's reachability ──────────────────────────────────────────

    def db_available(self):
        """Can the database be reached right now? Probes at most once a cadence.

        What the degraded paths ask before choosing to read the disk instead —
        and the reason the question is asked HERE and not by each of them: the
        verdict has to be shared, or the first caller's timeout is paid again by
        the next.
        """
        return self.state.available()

    def db_degraded(self):
        """Is the database KNOWN to be away? Never probes — a status line, a
        header or a log may read it as often as it likes."""
        return self.state.degraded

    def db_note_failure(self, exc=None):
        """A query just failed with what looks like an unreachable database."""
        self.state.note_failure(exc)

    def catch_up_schema(self):
        """Apply the migrations that were skipped because the link was down.

        A process that started degraded never verified the schema, so it must
        do it once the database answers — and before anything it writes lands
        on a schema it has not checked. Idempotent, and a no-op on the
        overwhelming case of a process that started normally.
        """
        if self._schema_ready or not self.db_available():
            return self._schema_ready
        try:
            with _SCHEMA_LOCK:
                setup_database()
            self._schema_ready = True
            self.boxs = self.get_all_boxs()
            self.state.note_success()
            print("[DB] schema verified after the link came back")
        except Exception as e:
            self.state.note_failure(e)
        return self._schema_ready

    def _catch_up_later(self, first_s=5, max_s=60):
        """Keep trying `catch_up_schema` in the background until it succeeds.

        Without it, an o2m started before its database (a first installation,
        where MySQL is still creating its files) never made its tables and
        answered 500 until someone restarted it.
        """
        def run():
            wait = first_s
            while not self.catch_up_schema():
                time.sleep(wait)
                wait = min(wait * 2, max_s)
        threading.Thread(target=run, name='schema-catch-up', daemon=True).start()
