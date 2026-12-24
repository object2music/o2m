import logging
import os
import re
import threading
from time import sleep
from types import SimpleNamespace

from flask import Flask
from flask_cors import CORS
from flask_session import Session
from mopidyapi import MopidyAPI

from o2m_api import register_all
from o2m_core import util
from o2m_core.o2mtomopidy import O2mToMopidy

# Which transport carries Mopidy's playback events. Read before anything else
# because it decides whether a websocket is opened at all.
#   'websocket'  the mopidyapi client below (historic)
#   'http'       pushed in-process by the Mopidy-O2M extension, to /api/event
_EVENT_SOURCE = (os.environ.get("O2M_EVENT_SOURCE") or "websocket").strip().lower()
_USE_WEBSOCKET = _EVENT_SOURCE == "websocket"


def _install_resilient_ws_listener():
    """Harden mopidyapi's WSListener against fatal exceptions.

    The stock ``MopidyWSClient._websocket_runner`` only catches
    ``(ConnectionError, ConnectionClosed, OSError)``. A handshake ``EOFError``
    ("connection closed while reading HTTP status line") — seen when mopidy is
    briefly overloaded / restarting after a keepalive ping timeout — escapes the
    ``while True`` loop and kills the listener thread with no recovery. Once dead,
    no more ``track_playback_ended`` / ``track_playback_paused`` events arrive:
    podcasts stop resuming where they left off and stats stop being written,
    while HTTP/RPC (a separate path) keeps working — exactly the observed failure.

    Replace the runner with one that catches *any* exception and reconnects with a
    capped backoff. Event callbacks live on the client (``_event_callbacks``), so
    they survive reconnects untouched.
    """
    import time as _time
    import websockets
    from mopidyapi.wsclient import MopidyWSClient

    def _resilient_websocket_runner(self, loop):
        async def packethandler(state):
            async with websockets.connect(self.ws_url) as ws:
                state['ok'] = True  # connected → reset backoff after this session
                while True:
                    msg = await ws.recv()
                    self._on_message(msg)

        base = getattr(self, 'reconnect_time', 0.5) or 0.5
        backoff = base
        while True:
            state = {'ok': False}
            try:
                loop.run_until_complete(packethandler(state))
            except Exception as e:
                try:
                    self.logger.warning(
                        f"Mopidy WS listener error, reconnecting in {backoff:.0f}s: {e}")
                except Exception:
                    pass
            _time.sleep(backoff)
            backoff = base if state['ok'] else min(backoff * 2, 30)

    MopidyWSClient._websocket_runner = _resilient_websocket_runner


# Only worth installing when a websocket is actually opened. Kept rather than
# deleted so O2M_EVENT_SOURCE=websocket stays a working rollback: without them
# that path is fragile on Mopidy 4 (see each function's docstring).
if _USE_WEBSOCKET:
    _install_resilient_ws_listener()


def _install_mopidy4_model_compat():
    """Teach mopidyapi to read Mopidy 4's model marker.

    Mopidy 3 tagged every serialised model with ``__model__``. Mopidy 4's models
    are pydantic, and the **websocket event stream** tags them ``model`` instead
    (the JSON-RPC path still emits ``__model__``, so only events are affected).
    mopidyapi's ``deserialize_mopidy`` only knows ``__model__``, so on Mopidy 4
    an event payload stays a plain dict and the listener dies on
    ``'dict' object has no attribute 'track'`` — no ``track_playback_ended``,
    therefore no stats and no dynamic refill, while HTTP/RPC keeps working. Same
    silent half-failure as the handshake bug above, different cause.

    Accept either marker. All three call sites are rebound, not just the module
    attribute: ``client`` and ``wsclient`` both do
    ``from .parsedata import deserialize_mopidy`` at import time, so patching
    ``parsedata`` alone would leave the event path on the old function.

    Harmless on Mopidy 3: nothing there emits a ``model`` key.
    """
    from collections import namedtuple
    from mopidyapi import client, parsedata, wsclient

    def deserialize(data):
        if isinstance(data, dict):
            # Only treat 'model' as a marker when it names a model (a string),
            # so an ordinary payload carrying a 'model' field is left alone.
            marker = None
            if "__model__" in data:
                marker = "__model__"
            elif isinstance(data.get("model"), str):
                marker = "model"
            if marker:
                fields = [k for k in data if k != marker]
                nt = namedtuple(str(data[marker]), fields)
                return nt(**{k: deserialize(data[k]) for k in fields})
            return {k: deserialize(v) for k, v in data.items()}
        if isinstance(data, list):
            return [deserialize(d) for d in data]
        # Pass anything else through. The stock version raised ValueError on
        # e.g. a float, which Mopidy 4 does send.
        return data

    parsedata.deserialize_mopidy = deserialize
    client.deserialize_mopidy = deserialize
    wsclient.deserialize_mopidy = deserialize


if _USE_WEBSOCKET:
    _install_mopidy4_model_compat()


# --- Playback event transport -------------------------------------------------
# Mopidy playback events reach us one of two ways:
#   'websocket'  the mopidyapi client below (historic, still the default)
#   'http'       pushed in-process by the Mopidy-O2M extension's frontend,
#                which POSTs to /api/event
# Exactly one is authoritative, so an event is never counted twice. The websocket
# transport is what the two compat shims above exist to prop up; switching to
# 'http' is what eventually retires them.
#
# Set with O2M_EVENT_SOURCE. Changing it needs only an o2m restart — no image
# rebuild — so the switch and the rollback are both cheap.
# Filled in where the handlers are defined, which sits inside the Spotify-config
# block: with no Spotify config there are no handlers at all, and /api/event
# reports that rather than pretending it dispatched. That gate is pre-existing
# behaviour, mirrored here deliberately rather than quietly widened.
_EVENT_HANDLERS = {}


if __name__ == "__main__":

#CONFS AND CONSTS

    #Launch Connectors and modules
    o2mConf = util.get_config_file("o2m.conf")  # o2m
    #mopidyConf = util.get_config_file("mopidy.conf")  # mopidy
    mopidyConf = ""
    def create_api():
        #FLASK INIT
        api = Flask(__name__)
        CORS(api)
        api.config['SECRET_KEY'] = os.urandom(64)
        api.config['SESSION_TYPE'] = 'filesystem'
        api.config['SESSION_FILE_DIR'] = './.flask_session/'
        Session(api)
        return api

    api=create_api()
    api.app_context().push()

    # Werkzeug's access log: a successful READ is not logged. The page polls
    # several endpoints every few seconds per open device (active_objects,
    # basic_boxes, dl, mood, track_status...), which buried everything else —
    # and a list of paths to silence fell behind every new poll. What is still
    # logged: writes (POST/PUT/DELETE), errors (4xx/5xx) and Werkzeug's own
    # startup lines. Doesn't affect the print()s in o2mtomopidy.py (track end,
    # stats, recos), which go straight to stdout.
    _QUIET_ACCESS_RE = re.compile(r'"(?:GET|HEAD|OPTIONS) [^"]*" [23]\d\d ')
    class _SilencePollingFilter(logging.Filter):
        def filter(self, record):
            return not _QUIET_ACCESS_RE.search(record.getMessage())
    logging.getLogger('werkzeug').addFilter(_SilencePollingFilter())

    # `mopidy` (and the background WS listener thread it starts) is built only
    # once: retrying used to recreate MopidyAPI() on every failed attempt below,
    # leaking one WS listener thread per retry with no way to stop the previous
    # one. On a 32-bit process this exhausts the ~2GB virtual address space
    # (thread stacks) within an hour of repeated failures, after which *all*
    # thread creation in the process fails ("can't start new thread"), silently
    # killing the Flask API despite systemd still reporting the service active.
    mopidy = None
    while True:
        strer = 1
        try:
            if mopidy is None:
                # use_websocket=False drops the listener thread AND the client's
                # on_event/add_callback attributes — hence the guarded
                # registration further down. With the extension pushing events
                # over HTTP there is nothing left for that socket to carry.
                mopidy = MopidyAPI(host=o2mConf["o2m"]["host_mopidy"],
                                   port=o2mConf["o2m"]["port_mopidy"],
                                   use_websocket=_USE_WEBSOCKET)
                print(f"Mopidy event transport: {_EVENT_SOURCE}"
                      f" (websocket {'open' if _USE_WEBSOCKET else 'not opened'})")
                # Fail loudly on an incomplete player rather than at the first
                # call on a code path nobody exercised. MopidyAPI satisfies the
                # port today; this is the guard for whatever replaces it.
                from o2m_core.player import check_conformance
                _missing = check_conformance(mopidy)
                if _missing:
                    print(f"WARNING: the player does not satisfy o2m_core's port, "
                          f"missing: {', '.join(_missing)}")
            o2mHandler = O2mToMopidy(mopidy, o2mConf, mopidyConf, logging)
            strer = 0
        except Exception as err_value:
            strer = 1
            print (err_value)

        if strer != 0:
            sleep(10)  # wait for 10 seconds before trying to fetch the data again
        else:
            break

    # Background cache warmup — runs after o2mHandler is ready, non-blocking
    def _background_warmup():
        sleep(5)  # let Flask start first
        try:
            o2mHandler.dbHandler.unlock_untouched_moods()   # before the moods are looked for
            o2mHandler.dbHandler.sort_hand_moods()          # and before the others are redone
            dl = o2mHandler.discover_level if o2mHandler.discover_level is not None else 5
            o2mHandler.spotifyHandler.warmup_cache(discover_level=dl)
        except Exception as e:
            print(f"background warmup error: {e}")
        try:
            o2mHandler.auto_merge_duplicates()
        except Exception as e:
            print(f"auto_merge_duplicates error: {e}")
        try:
            o2mHandler.dbHandler.backfill_last_play_seq()
        except Exception as e:
            print(f"backfill_last_play_seq error: {e}")
        try:
            o2mHandler.dbHandler.retire_finished_bookmarks()
        except Exception as e:
            print(f"retire_finished_bookmarks error: {e}")
        try:
            o2mHandler.dbHandler.realign_track_moods()
        except Exception as e:
            print(f"realign_track_moods error: {e}")
        try:
            o2mHandler.dbHandler.sweep_box_images()
        except Exception as e:
            print(f"sweep_box_images error: {e}")
        try:
            o2mHandler.dbHandler.merge_rfshow_into_channels()
        except Exception as e:
            print(f"merge_rfshow_into_channels error: {e}")
        try:
            o2mHandler.warmup_radiofrance()
        except Exception as e:
            print(f"background warmup error (radiofrance): {e}")
        try:
            o2mHandler.warmup_podcast_catalogue()
        except Exception as e:
            print(f"background warmup error (podcast catalogue): {e}")

    threading.Thread(target=_background_warmup, daemon=True).start()

    # Periodic popularity recompute — keeps the time-varying terms (recency, and the
    # upcoming add-novelty term) fresh. Recomputes at most ~once a day (cheap), so a
    # long-running process doesn't drift; skips if a recent run already exists.
    def _popularity_scheduler():
        sleep(20)  # let startup settle
        while True:
            try:
                o2mHandler.dbHandler.recompute_popularity_if_stale(ttl_hours=24)
            except Exception as e:
                print(f"popularity scheduler error: {e}")
            sleep(3600)  # re-check hourly

    threading.Thread(target=_popularity_scheduler, daemon=True).start()

    # Library writes Spotify refused for quota (likes, saved albums, followed
    # artists — see /api/track_favorite) are replayed here.
    # Every 15 min is plenty: the pause after a 429 is an hour when Spotify names
    # no Retry-After, and set_track_saved returns at once while it lasts.
    def _pending_writes_flusher():
        sleep(60)
        while True:
            try:
                o2mHandler.spotifyHandler.flush_pending_writes()
            except Exception as e:
                print(f"pending writes flush error: {e}")
            sleep(900)

    threading.Thread(target=_pending_writes_flusher, daemon=True).start()

    # Snapcast output only: the last speaker leaving (a browser closed for good)
    # pauses the server. On a local output (a Pi) the page is only a remote and
    # losing it changes nothing, so the watcher is not started. See snapwatch.py.
    from o2m_core import snapwatch
    if snapwatch.snap_output_enabled(os.environ.get('AUDIO_OUTPUT')):
        _snap_rpc = os.environ.get('SNAPSERVER_RPC_URL', 'http://snapserver:1780/jsonrpc')
        threading.Thread(target=snapwatch.run, daemon=True, args=(
            _snap_rpc,
            lambda: o2mHandler.mopidyHandler.playback.get_state(),
            lambda: o2mHandler.mopidyHandler.playback.pause(),
        )).start()

    # Radio now-playing watcher (stream title for all radios + auto-save on FIP).
    try:
        o2mHandler.start_radio_watcher()
    except Exception as e:
        print(f"start_radio_watcher error: {e}")

    # The routes and the playback event handlers, one module per domain
    register_all(api, SimpleNamespace(
        o2mConf=o2mConf, o2mHandler=o2mHandler, mopidy=mopidy,
        _EVENT_HANDLERS=_EVENT_HANDLERS, _EVENT_SOURCE=_EVENT_SOURCE,
        _USE_WEBSOCKET=_USE_WEBSOCKET))

    # Infinite loop for API listener
    try:
        api.run(host='0.0.0.0', port=6681)
    except Exception as ex:
        print(f"Erreur : {ex}")
        o2mHandler.spotifyHandler.init_token_sp()
        api.run(host='0.0.0.0', port=6681)
