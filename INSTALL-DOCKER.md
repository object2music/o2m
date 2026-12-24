# Installing O2M with Docker

For a PC or a server, **amd64 only** (on a Raspberry Pi, see [INSTALL-PI.md](INSTALL-PI.md)).
Read [INSTALL.md](INSTALL.md) first: accounts, keys and redirect URI are explained there.

You need Docker Engine with Compose v2 (`docker compose version` answers), git, about
2 GB of free memory and 5 GB of disk.

## 1. Get the code

```bash
git clone https://github.com/object2music/o2m.git
cd o2m
cp env.example .env
```

## 2. Fill in `.env`

`env.example` is a template: every `XX` and `xxx` is yours to replace. For one
installation on a machine, these values work as they are:

```ini
# With a domain name: https://your.domain
O2M_PUBLIC_URL=http://127.0.0.1:6681

PORT_MOPIDY=6680
PORT_O2M_API=6681
PORT_SNAPSERVER_HTTP=1780
PORT_SNAPSERVER_1=1704
PORT_SNAPSERVER_2=1705
PORT_MPD=6600
PORT_MYSQL=3306
PORT_PHPMYADMIN=5001

HOST_MOPIDY=mopidy

SPOTIFY_USERNAME=your_spotify_id
SPOTIFY_CLIENT_ID=from_mopidy.com
SPOTIFY_CLIENT_SECRET=from_mopidy.com
SPOTIPY_CLIENT_ID=from_your_own_app
SPOTIPY_CLIENT_SECRET=from_your_own_app

LASTFM_API_KEY=
RADIOFRANCE_API_KEY=
YOUTUBE_API_KEY=

DB_PASSWORD=choose_one
DB_ROOT_PASSWORD=choose_another
O2M_BACKOFFICE_URI=http://127.0.0.1:5001
```

Three things to know:

- **Keep `PORT_MOPIDY=6680` with `HOST_MOPIDY=mopidy`.** O2M contacts Mopidy on
  `HOST_MOPIDY:PORT_MOPIDY`, and inside the Docker network Mopidy always listens on 6680.
  If 6680 is taken on your machine, choose another port **and** set `HOST_MOPIDY` to the
  machine's own address on your network (for example `192.168.1.20`).
- **Choose `DB_PASSWORD` and `DB_ROOT_PASSWORD` before the first start.** They are written
  into the database volume then; changing them later in `.env` alone does not change them
  there, and a new `DB_PASSWORD` locks O2M out.
- **The database and phpMyAdmin answer this machine only.** If another one must reach them
  (a Raspberry Pi sharing this database, for example), set `BIND_DB=0.0.0.0`, and never let
  these two ports be reached from the internet.

Optional variables, absent from `env.example`:

| Variable | Default | For |
|---|---|---|
| `TZ` | `Europe/Paris` | time windows in boxes, news schedule |
| `RADIOFRANCE_API_KEY` | none | Radio France shows and subjects |
| `MUSIC_DIR` | `./data/music` | the folder holding your music and the offline cache |
| `SPOTDL_BOX_PASS` | `1` | `0` turns off the nightly download of every pinned box |
| `SPOTDL_CACHE_MAX_GB` | `10` | ceiling of the offline cache |

## 3. Build, then start

```bash
docker compose --profile prod build
docker compose --profile prod up -d
```

Do not skip the `build`. Without it Compose first looks for the image on Docker Hub,
where the one it finds dates from 2023 and lacks libraries O2M needs today.

`spotdl` is the optional downloader behind the offline cache. To do without it:

```bash
docker compose --profile prod up -d mopidy o2m mysql phpmyadmin snapserver
```

## 4. Check

```bash
docker compose --profile prod ps
curl http://localhost:6681/health            # OK
curl http://localhost:6680/o2m/status        # version and uri schemes, "spotify" among them
docker compose logs -f o2m
```

On the first start the database takes a few seconds to create itself, and O2M logs refused
connections meanwhile. If pages still answer `Internal Server Error` after a minute, O2M
started before its database: `docker compose restart o2m`.

Then open `http://<machine>:6681/mood` and follow
[the first launch](INSTALL.md#the-first-time-you-open-the-page).

## 5. Listen

The sound leaves through Snapcast:

- **in the browser**: the headphones button beside the volume turns the page into a speaker;
- **on any computer or Raspberry Pi**: `sudo apt install snapclient`, then
  `SNAPCLIENT_OPTS="--host <machine>"` in `/etc/default/snapclient` and
  `sudo systemctl restart snapclient`;
- **on a phone**: a Snapcast application, pointed at the machine.

## 6. Offline listening on your phone

The page can keep episodes and downloaded tracks on the device. For O2M to serve the
files Mopidy already holds, give its container a read-only view of the music folder: in
`docker-compose.yml`, under `o2m:` → `volumes:`, add

```yaml
      - ${MUSIC_DIR:-./data/music}:/music:ro
```

Podcast episodes work without it. Reloading the page with no network needs HTTPS.

## Updating

```bash
git pull
docker compose --profile prod restart o2m
```

The service's code is mounted from the repository, so a restart is enough. The database
upgrades itself at startup. Two exceptions:

- `mopidy/`, `spotdl/` or `o2m/requirements.txt` changed: `docker compose --profile prod build`, then `up -d`;
- `.env` changed: `docker compose --profile prod up -d` (a `restart` keeps the old values).

## Backing up

```bash
docker compose exec mysql sh -c 'mysqldump -uroot -p"$MYSQL_ROOT_PASSWORD" "$MYSQL_DATABASE"' > o2m-backup.sql
```

Keep `.env` with it. The Spotify sign-ins (`o2m/.cache_*`) are better redone than copied:
Spotify renews the playback one at every use, so two copies invalidate each other.

## Several installations on one machine

One clone per installation, each with its own block of ports and its own `.env`. Set
`HOST_MOPIDY` to the machine's network address, as explained in step 2. Each one pairs
Spotify playback separately, and a Premium account plays in **one place at a time**.
