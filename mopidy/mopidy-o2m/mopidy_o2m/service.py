"""Runs the O2M service beside Mopidy, for an install made of packages alone.

`serve = true` in the `[o2m]` section. Off by default: with Docker, or on a Pi with its
own systemd unit, the service has its own life and this module does nothing.

It is another PROCESS, on purpose. O2M calls Mopidy's core at every step; inside this
process a call made from the wrong thread waits for itself. And a service that crashes
is started again without the music stopping.
"""

from __future__ import annotations

import collections
import configparser
import importlib.util
import logging
import os
import pathlib
import subprocess
import sys
import threading
import time
import urllib.request

logger = logging.getLogger(__name__)

PORT = 6681
LOCAL_API = f"http://127.0.0.1:{PORT}/api/"
FIRST_WAIT, LONGEST_WAIT = 5, 300
STEADY = 600            # seconds up after which a crash is a new one, not the same again

# The service dies with Mopidy, however Mopidy ends: the watchdog's exit and a kill run
# no cleanup, and an orphan would keep the port. Linux only; elsewhere stop() does it.
_RUN = """
import ctypes, os, signal, sys
try:
    ctypes.CDLL(None).prctl(1, signal.SIGTERM)
except Exception:
    pass
if os.getppid() != int(sys.argv[1]):
    sys.exit()
os.execv(sys.executable, [sys.executable, '-u', sys.argv[2]])
"""


def api_url(config):
    """Where the service answers: here when this extension runs it, else as configured."""
    if config["o2m"].get("serve"):
        return LOCAL_API
    return config["o2m"]["api_url"].rstrip("/") + "/"


def find_main(folder=None):
    """main.py of the service: a checkout's `o2m` folder, or the installed package."""
    if folder:
        places = [folder]
    else:
        spec = importlib.util.find_spec("o2m_service")
        places = list(spec.submodule_search_locations or []) if spec else []
    for place in places:
        main = pathlib.Path(place).expanduser() / "main.py"
        if main.is_file():
            return main.resolve()
    return None


def write_conf(config, data_dir):
    """The o2m.conf of a service started from mopidy.conf alone: SQLite, no Spotify app."""
    o2m, http = config["o2m"], config.get("http") or {}
    spotify, local = config.get("spotify") or {}, config.get("local") or {}
    conf = configparser.ConfigParser(interpolation=None)
    host = str(http.get("hostname") or "127.0.0.1")
    conf["o2m"] = {
        # "every address" is where Mopidy listens, not where to call it
        "host_mopidy": "127.0.0.1" if host in ("::", "0.0.0.0", "localhost") else host,
        "port_mopidy": str(http.get("port") or 6680),
        "db_type": "sqlite",
        "db_sqlite_path": str(data_dir / "o2m.db"),
        "api_result_limit": "30",
        "default_volume": str(o2m.get("default_volume", 70)),
        "discover_level": str(o2m.get("discover_level", 5)),
        "shuffle": "false",
        "podcast_newest_first": "false",
        "option_autofill_playlists": "false",
        "option_add_reco_after_track": "true",
        "discover": "false",
        "fix_stats": "false",
        "default_box_uid": "",
        "edit_open": "true" if o2m.get("edit_open") else "false",
        "lastfm_api_key": o2m.get("lastfm_api_key") or "",
        "radiofrance_api_key": o2m.get("radiofrance_api_key") or "",
    }
    conf["spotipy"] = {
        "spotipy_redirect_uri": f"http://127.0.0.1:{PORT}/api/spotipy_init",
        "client_id_spotipy": o2m.get("spotipy_client_id") or "xxx",
        "client_secret_spotipy": o2m.get("spotipy_client_secret") or "xxx",
    }
    conf["spotify"] = {"username": o2m.get("spotify_username") or "xxx",
                       "client_id": spotify.get("client_id") or "",
                       "client_secret": spotify.get("client_secret") or ""}
    conf["local"] = {"enabled": "true", "media_dir": str(local.get("media_dir") or data_dir / "music")}
    path = data_dir / "o2m.conf"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("# Written by Mopidy-O2M at every start, from mopidy.conf. To write your own,\n"
                "# set `service_conf` in the [o2m] section of mopidy.conf.\n")
        conf.write(f)
    return path


def someone_answers():
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


class Service:
    """Starts the service, sends its output to Mopidy's log, starts it again if it ends."""

    def __init__(self, config, data_dir):
        self._config, self._data = config, pathlib.Path(data_dir)
        self._over = threading.Event()
        self._process = None
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._run, name="o2m-service", daemon=True)
        self._thread.start()

    def stop(self):
        self._over.set()
        process = self._process
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(10)
            except subprocess.TimeoutExpired:
                process.kill()

    def command(self):
        """(command, environment), or None with the reason logged."""
        o2m = self._config["o2m"]
        main = find_main(o2m.get("service_dir"))
        if main is None:
            logger.error("O2M: serve = true, but the service is not here. Install the package "
                         "o2m-service, or set service_dir to the o2m folder of a checkout.")
            return None
        self._data.mkdir(parents=True, exist_ok=True)
        conf = o2m.get("service_conf") or write_conf(self._config, self._data)
        env = {**os.environ, "O2M_CONF": str(conf), "O2M_DATA_DIR": str(self._data),
               "O2M_EVENT_SOURCE": "http"}
        media = (self._config.get("local") or {}).get("media_dir")
        if media:
            env.setdefault("O2M_MUSIC_MOUNT", str(media))
        return [sys.executable, "-c", _RUN, str(os.getpid()), str(main)], env

    def _run(self):
        if someone_answers():
            logger.warning("O2M: a service already answers on port %s, this one is not started "
                           "(serve = true is for an install without its own o2m service)", PORT)
            return
        wait = FIRST_WAIT
        while not self._over.is_set():
            found = self.command()
            if found is None:
                return
            command, env = found
            began = time.monotonic()
            self._process = subprocess.Popen(
                command, env=env, cwd=self._data, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
            logger.info("O2M: service started, the page is on port %s (/mood)", PORT)
            last = collections.deque(maxlen=15)
            for line in self._process.stdout:
                if line.strip():
                    last.append(line.rstrip())
                    logger.debug("o2m: %s", last[-1])
            code = self._process.wait()
            self._process.stdout.close()
            if self._over.is_set():
                return
            if time.monotonic() - began > STEADY:
                wait = FIRST_WAIT
            logger.error("O2M: the service ended (code %s), started again in %s s. Its last "
                         "lines:\n%s", code, wait, "\n".join(last))
            self._over.wait(wait)
            wait = min(wait * 2, LONGEST_WAIT)
