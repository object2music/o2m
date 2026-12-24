# Mopidy-O2M

O2M's own Mopidy extension. It exposes the `o2m:` uri scheme (browse-only), pushes
playback events to the O2M API in-process, and serves its own HTTP app under `/o2m/`.

## Why it lives in this repo

The extension is coupled to O2M's own code (Peewee models, the
`podcast+<feed_url>#<guid>` URI convention, the API on port 6681), so it ships in the
same repo rather than a separate one. It sits inside `mopidy/`, which is the Docker
build context of the mopidy image, so the Dockerfile can install it with a relative
`COPY`. If it is ever published to PyPI, `git subtree split` extracts this directory
with its history into a standalone repo.

## Boundaries

- **An adapter, never the seat of the logic.** Box semantics, discover level, popularity and
  history stay in the o2m service. A second facade (Home Assistant, say) is a client of the
  same API, not of Mopidy.
- **Never a call from here into an O2M operation that calls Mopidy back** in the same
  thread: the core would wait for itself.
- **No Iris**, neither as a dependency nor by reaching into its files. What a browser needs
  is served by the extension's own `http:app`, under `/o2m/`.

## Targets Mopidy 4

Declared as `mopidy >= 3.4`, **with no upper bound on purpose**, and verified loading on
both 3.4.2 and 4.0.3. A `< 4` pin is not merely conservative here, it is harmful: pip
honours it while building the Mopidy 4 image and silently downgrades mopidy 4.0.3 to
3.4.2, leaving every other extension unsatisfied — the build succeeds and the stack is
quietly wrong.

Mopidy 4.0.0 was released 2026-04-24, 4.0.3 on 2026-09-06, and requires **Python >= 3.13**.
Beware when checking versions: pip inside a Python 3.10 image filters out every release
whose `requires-python` it cannot satisfy, so `pip index versions mopidy` there stops at
3.4.2 and looks as if Mopidy 4 did not exist. Check PyPI directly, never from the old
container.

Where the extensions O2M depends on stand (PyPI, 2026-09-08):

| Extension | Latest | Needs |
|---|---|---|
| Mopidy-Spotify | 5.0.0 (2026-04-25) | mopidy >= 4, py >= 3.13 — **now installed**; the Mopidy 3 image ran the 5.0.0a3 alpha |
| Mopidy-Local | 4.0.1 | mopidy >= 4.0.2 |
| Mopidy-MPD | 4.0.1 | mopidy >= 4 |
| Mopidy-Podcast / -iTunes | 4.0.0 | mopidy >= 4 |
| Mopidy-Iris | 3.70.0 (2025-05-03) | mopidy >= 3, **no Mopidy 4 release** |
| Mopidy-YouTube | 4.0.2 (2026-05-04) | mopidy >= 3.1, no upper bound, untested on 4 |
| Mopidy-TuneIn | 1.1.0 (2021-01-12) | mopidy >= 3, unmaintained |

The ecosystem had split — the maintained backends all moved to Mopidy 4, the UI (Iris)
never did. That is why the Mopidy 4 image **drops Iris entirely** and O2M serves its own
UI: the one blocker was a UI we had already decided to replace.

## Install

| Where | How |
|---|---|
| Docker | in the image (`mopidy/Dockerfile4`). A change needs `docker compose build mopidy`, not a restart |
| Raspberry Pi, native | `pip install` of this folder, see [INSTALL-PI.md](../../INSTALL-PI.md) |
| A Mopidy of your own | with the service as a package, see [INSTALL-MOPIDY.md](../../INSTALL-MOPIDY.md) |

## Settings

| `[o2m]` | Default | |
|---|---|---|
| `api_url` | `http://o2m:6681/api/` | where the o2m service answers, as seen from Mopidy. Ignored with `serve` |
| `forward_events` | `true` | send playback events to the service |
| `watchdog_timeout` | `180` | seconds without an answer from the core before Mopidy exits to be restarted; `0`: never |
| `serve` | `false` | run the service from here |

Only read with `serve = true`:

| `[o2m]` | |
|---|---|
| `service_dir` | the `o2m` folder of a checkout, instead of the `o2m-service` package |
| `service_conf` | your own `o2m.conf`; everything below is then ignored |
| `edit_open` | `true`: whoever reaches the page may create and edit boxes. By default that takes a Spotify sign-in, so an install without Spotify needs it |
| `discover_level`, `default_volume` | at start, 0 to 10 and 0 to 100 |
| `lastfm_api_key`, `radiofrance_api_key` | optional keys |
| `spotipy_client_id`, `spotipy_client_secret`, `spotify_username` | your Spotify app and account, to edit your library |

### `serve = true`: the service as a child of Mopidy

`service.py` writes an `o2m.conf` from `mopidy.conf` (SQLite, in the extension's data
folder), starts the service, sends its output to Mopidy's log (level `debug`) and starts it
again if it ends, after 5 s, then twice as long each time, up to 5 min. The service ends
with Mopidy, even when Mopidy is killed. If something already answers on port 6681, it is
left alone and nothing is started.

It is a process and not a thread because O2M calls the core at every step, and because a
crash of the service must not stop the music.

## The `o2m:` backend — browse and search O2M's catalogue

O2M knows things no Mopidy backend does: a 76k-track catalogue with playback history,
popularity and mood, the podcast channels its boxes reference, the radio stations buried in
box data. All of that used to be reachable only from O2M's own web UI. The backend exposes
it through Mopidy's library API, so **an MPD app on a phone, a car head unit or any web
client** can browse and search it.

```
O2M                     (appears in Mopidy's root, next to Spotify / TuneIn / YouTube)
├── Playlists           -> spotify:playlist:…   (39)
├── Podcast channels    -> podcast+…            (49)
├── Genres              -> o2m:genre:<name>     (100, with track counts)
│       └── <genre>     -> spotify:track:…
└── Boxes               -> o2m:box:<uid>        (what each would play)
```

`library.search()` answers from `/api/search`, which covers tracks, artists and albums out
of O2M's own cache — so a search in any Mopidy client reaches O2M's catalogue and not just
what the other backends can see.

**Browse-only, by design.** Every reference points into *another* backend — `spotify:`,
`podcast+`, an http stream — because those are what actually decode audio. There is no
playback provider, so Mopidy never asks this extension to play anything. Same shape as
mopidy-podcast-itunes. No playlists provider either: O2M's playlists are Spotify's, and
mopidy-spotify already owns them.

### Boxes are listed, not played

`o2m:boxes` shows the pinned boxes by kind, and opening one lists what it *would* play
(`/api/box_tracks`): the service runs the real fill and keeps the tracklist out of it.
Activating a box is an action, and stays with the page, the NFC reader or Home Assistant.

## The HTTP app

Mopidy mounts the extension's own app at **`/o2m/`** — `registry.add("http:app", ...)`,
the same contract Mopidy-Local uses, unchanged between Mopidy 3 and 4. (Mopidy 4 did move
the HTTP frontend itself from `mopidy.http` to `mopidy._exts.http`, so `from mopidy import
http` no longer resolves — but an extension never needs it: the factory only returns
Tornado route tuples.)

| Route | What it is |
|---|---|
| `GET /o2m/status` | JSON probe: extension version, configured `api_url`, and Mopidy's live URI schemes read off `core` |
| `GET /o2m/` | with `serve`, a redirect to O2M's page; else the package's own assets (`mopidy_o2m/static/`), a placeholder |

This is the alternative to the legacy Iris integration: assets live inside the package and
are served by the extension, instead of being copied over `mopidy_iris/static/` at image
build time.

`/o2m/status` is worth keeping: it is what caught `api_url` pointing at the host-side port
(`http://o2m:6691/api/`) instead of the port o2m listens on inside the compose network
(`6681`) — a URL that is simply unreachable from the mopidy container.

## Verify

```bash
mopidy deps                              # lists Mopidy-O2M 0.5.0
mopidy config                            # shows the [o2m] section
curl http://<host>:<PORT_MOPIDY>/o2m/status
```

Tests, with no Mopidy needed: `python3 -m unittest discover -s tests` from this folder.

## Publishing it

Not on PyPI yet. What is left:

1. **Accounts**: a PyPI account, and the names `Mopidy-O2M` and `o2m-service`.
2. **`o2m-service` first**: the extension is of little use without it. It packages a folder
   outside its own, so publish the **wheel only**
   (`python -m build --wheel packaging/o2m-service`): an sdist would be empty.
3. **mopidy.com/ext** lists extensions that have their own page:
   `git subtree split --prefix=mopidy/mopidy-o2m` gives a repository with its history.
