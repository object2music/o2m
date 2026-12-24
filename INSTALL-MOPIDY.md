# O2M inside a Mopidy you already have (experimental)

Two Python packages, one line of configuration. Mopidy starts O2M, the database is a single
file. For a complete installation with NFC reader and Spotify playback, prefer
[INSTALL-PI.md](INSTALL-PI.md) or [INSTALL-DOCKER.md](INSTALL-DOCKER.md).

You need **Mopidy 4** and `git`.

## Install

On Debian or Raspberry Pi OS (trixie), with Mopidy from apt.mopidy.com:

```bash
sudo apt install -y git python3-pip mopidy-podcast
sudo python3 -m pip install --break-system-packages \
  "o2m-service @ git+https://github.com/object2music/o2m@develop#subdirectory=packaging/o2m-service" \
  "Mopidy-O2M @ git+https://github.com/object2music/o2m@develop#subdirectory=mopidy/mopidy-o2m"
```

If Mopidy lives in a virtual environment, use its `pip` and drop `sudo` and
`--break-system-packages`.

## Configure

In `mopidy.conf` (`/etc/mopidy/mopidy.conf` when Mopidy is a service):

```ini
[http]
# "::" to open the page from another device
hostname = ::
# the page is on port 6681 and talks to Mopidy on 6680
csrf_protection = false

[file]
enabled = true
media_dirs = /path/to/your/music

[o2m]
serve = true
# without Spotify there is no sign-in: let whoever reaches the page edit boxes
edit_open = true
```

Restart Mopidy, wait a few seconds, open `http://<machine>:6680/o2m/`: it sends you to O2M's
page, on port 6681. **Neither port asks for a password**: keep them on your local network
(see [INSTALL.md](INSTALL.md)).

The other settings are listed in
[the extension's README](mopidy/mopidy-o2m/README.md#settings).

## What this way does not give you

- **Spotify playback.** O2M carries a patched Spotify backend for it, installed by the two
  other guides. Radios, podcasts and local files work as they are.
- **Downloads by the server** for offline listening (spotdl).
- **MySQL's comfort** on a very large library. To use a MySQL server, write your own
  `o2m.conf` and name it in `service_conf`.

## Where things are, and how to leave

Everything O2M writes is in the extension's data folder, `/var/lib/mopidy/o2m` on Debian:
`o2m.db` (your boxes and your history: the file to back up), the generated `o2m.conf`, the
Spotify sign-in.

To stop: `serve = false`. To update: the same `pip install` with `--upgrade --force-reinstall
--no-deps`.
