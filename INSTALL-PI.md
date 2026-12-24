# Installing O2M on a Raspberry Pi (without Docker)

One box plugged into the speakers: the Pi plays, and phones, NFC objects and remotes
drive it. The same steps work on any Debian 13 machine. Read [INSTALL.md](INSTALL.md)
first: accounts, keys and redirect URI are explained there.

**Tested**: steps 1 to 7 were run as written on 2026-12-24 on a clean Debian 13 (amd64),
up to a box of local music playing and its play recorded. Two things that test does not
cover: Spotify playback, which needs an account, and the Pi itself (the packages exist for
`armhf` and `arm64`, but the steps have not been replayed on one).

**You need** a Raspberry Pi 3 or later with **Raspberry Pi OS 13 (trixie)**, Lite is
enough. Mopidy 4 and its Spotify plugin are only packaged for trixie: the same
repository stops at Mopidy 3.4 on bookworm and has nothing for bullseye.

The commands assume the user `pi` and the code in `/home/pi/o2m`. If yours differ, change
the paths in the three configuration files as well.

## 1. Mopidy and the database

```bash
sudo mkdir -p /etc/apt/keyrings
sudo wget -q -O /etc/apt/keyrings/mopidy-archive-keyring.gpg https://apt.mopidy.com/mopidy-archive-keyring.gpg
sudo wget -q -O /etc/apt/sources.list.d/mopidy.sources https://apt.mopidy.com/trixie.sources
sudo apt update
sudo apt install mopidy mopidy-spotify mopidy-local mopidy-mpd mopidy-podcast \
  mopidy-podcast-itunes mopidy-tunein gst-plugin-spotify \
  gstreamer1.0-plugins-bad gstreamer1.0-libav \
  mariadb-server git python3-venv python3-pip python3-numpy

gst-inspect-1.0 spotifyaudiosrc | grep access-token     # must print a line
```

## 2. O2M

In a virtual environment that sees the system's Mopidy packages:

```bash
cd /home/pi
git clone https://github.com/object2music/o2m.git
cd o2m
python3 -m venv --system-site-packages venv
venv/bin/pip install -r o2m/requirements.txt
```

## 3. The Mopidy extensions

These go to the system's Python, where Mopidy runs. Keep the three commands apart: the
YouTube one needs a newer `cachetools` than Debian's, and pip gives up on the whole
command when it cannot remove Debian's.

```bash
sudo python3 -m pip install --break-system-packages /home/pi/o2m/mopidy/mopidy-o2m
sudo python3 -m pip install --break-system-packages --ignore-installed cachetools
sudo python3 -m pip install --break-system-packages Mopidy-YouTube yt_dlp
```

## 4. Spotify playback

Since August 2026 Spotify refuses playback to third-party applications. O2M works around
it with its own version of one Mopidy-Spotify file. `dpkg-divert` puts it in place in a
way that survives `apt upgrade`:

```bash
B=/usr/lib/python3/dist-packages/mopidy_spotify
sudo dpkg-divert --add --rename --divert $B/backend.py.upstream $B/backend.py
sudo ln -s /home/pi/o2m/mopidy/mopidy_spotify_backend5.py $B/backend.py
```

## 5. The music folder

Mopidy runs as the user `mopidy`, and trixie keeps `/home/pi` closed to other users. Let
them pass through it (this does not let them list it):

```bash
mkdir -p /home/pi/Music
chmod o+x /home/pi
sudo -u mopidy ls /home/pi/Music                          # must not say "Permission denied"
```

## 6. Database and configuration

```bash
sudo mariadb <<'SQL'
CREATE DATABASE o2m CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci;
CREATE USER o2m@localhost IDENTIFIED BY 'change-me';
GRANT ALL ON o2m.* TO o2m@localhost;
SQL

sudo cp o2m/samples/mopidy.conf /etc/mopidy/mopidy.conf
sudo cp o2m/samples/o2m.conf /etc/mopidy/o2m.conf
sudo nano /etc/mopidy/mopidy.conf        # [spotify] client_id / client_secret
sudo nano /etc/mopidy/o2m.conf           # db_password, [spotipy], [spotify] username, keys
```

The tables create themselves at the first start. In both files a comment must stay on its
own line: written after a value, it becomes part of the value.

Use MariaDB or MySQL. The code accepts `db_type = sqlite`, but several of its queries are
written for MySQL and fail there.

With no Spotify, set `enabled = false` under `[spotify]` in `mopidy.conf`.

## 7. Start

```bash
sudo cp o2m/samples/o2m.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now mopidy o2m

curl http://localhost:6681/health            # OK
curl http://localhost:6680/o2m/status        # version and uri schemes
journalctl -u o2m -f
```

Then open the page and follow [the first launch](INSTALL.md#the-first-time-you-open-the-page).
Spotify accepts no plain `http://` address other than the loopback one, so do the Spotify
steps through a tunnel from your computer:

```bash
ssh -L 6681:localhost:6681 pi@raspberrypi.local       # then http://127.0.0.1:6681/mood
```

Once signed in, `http://raspberrypi.local:6681/mood` works from any device on your network.

No sound: `aplay -l` lists the sound cards. Name one in `mopidy.conf`, for example
`output = alsasink device=hw:1`. Local files: `sudo mopidyctl local scan` indexes them.

---

# Additions

## Objects: the NFC reader

The reader is a separate program, [object2music/o2m_nfc](https://github.com/object2music/o2m_nfc),
which calls the API when a tag is put down or lifted. It can run on this Pi or on another
one. Tested readers: ACR122U, one to three of them.

```bash
sudo apt install pcscd pcsc-tools python3-pyscard python3-requests
printf 'blacklist nfc\nblacklist pn533\nblacklist pn533_usb\n' | sudo tee /etc/modprobe.d/blacklist-libnfc.conf
sudo reboot
pcsc_scan                                             # put a tag down: its ATR appears
```

```bash
git clone https://github.com/object2music/o2m_nfc.git /home/pi/o2m/o2m_nfc
cd /home/pi/o2m/o2m_nfc
nano nfc.conf                                         # url_base = http://127.0.0.1:6681/api
sudo cp o2m_nfc.service /etc/systemd/system/
sudo systemctl enable --now o2m_nfc
```

A new tag has to be linked to a box first: see [Objects](GUIDE.md#objects) in the guide.
The reader's own README covers its watchdog.

## Infrared remote

`sudo apt install lirc mpc`, then adapt `o2m/samples/lirc/lircrc` and install
`o2m/samples/lirc/irexec.service`. `mpc` drives Mopidy directly (play, next, volume). A key
can also call the API, for example everything on or off:

```
begin
     prog = irexec
     button = KEY_1
     config = curl -s http://127.0.0.1:6681/api/basic_all
end
```

## Snapcast

- The Pi as one of the **speakers** of a server elsewhere: only `snapclient` is needed, not
  O2M. `sudo apt install snapclient`, then `SNAPCLIENT_OPTS="--host <server>"` in
  `/etc/default/snapclient`.
- The Pi as the **server** of several rooms: `sudo apt install snapserver`, and one of the
  Snapcast `output` lines given in `mopidy.conf`. If Mopidy may not write the fifo, set
  `fs.protected_fifos = 0` in `/etc/sysctl.d/99-snapfifo.conf`. The page's Snapcast button
  appears once the o2m service carries `AUDIO_OUTPUT=snapfifo`, `PORT_SNAPSERVER_HTTP=1780`
  and `SNAPSERVER_RPC_URL=http://127.0.0.1:1780/jsonrpc`.

## Recovering from a start without network

A Mopidy that starts while the network is down stays without Spotify until it is
restarted, and says nothing. This timer looks for it every two minutes:

```bash
sudo install -m 755 o2m/samples/mopidy-spotify-watchdog.py /usr/local/bin/
sudo cp o2m/samples/mopidy-spotify-watchdog.service o2m/samples/mopidy-spotify-watchdog.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now mopidy-spotify-watchdog.timer
```

## Offline cache, TV

- Keeping episodes and tracks on the Pi's own disk: [INSTALL-PI-OFFLINE.md](INSTALL-PI-OFFLINE.md).
- An object that starts a video on the TV: `tv:` lines, `[tv]` in `o2m.conf`, and
  `o2m/samples/tv-remote/` to wake the TV box over Bluetooth.

## Updating

```bash
cd /home/pi/o2m && git pull
venv/bin/pip install -r o2m/requirements.txt
sudo python3 -m pip install --break-system-packages --upgrade ./mopidy/mopidy-o2m
sudo systemctl restart mopidy o2m
```

Upgrade `yt_dlp` and `curl_cffi` together, in the virtual environment: each version of the
first accepts only some versions of the second, and says nothing when it ignores it.

## An older Pi that already runs O2M

Installations on bookworm or bullseye keep working with the Mopidy they have. For Spotify
playback they need `mopidy-spotify` 5.0.0a3 with `gst-plugin-spotify` from the
[project's releases](https://github.com/kingosticks/gst-plugins-rs-build/releases), and the
matching older backend file, no longer in this repository (last version:
`git show 2e9519b^:mopidy/mopidy_spotify_backend.py`). For a new installation, start from trixie.
