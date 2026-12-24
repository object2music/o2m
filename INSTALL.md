# Installing O2M

Two ways, same application:

| | [Docker](INSTALL-DOCKER.md) | [Native](INSTALL-PI.md) |
|---|---|---|
| Machine | PC or server, **amd64 only** | Raspberry Pi, or any **Debian 13 (trixie)** |
| Sound comes out of | your phones and computers, through Snapcast | the machine's own output |
| Database | included (MySQL 5.7) | MariaDB from apt |
| Choose it for | a server in a cupboard, multi-room | one box plugged into the speakers, with an NFC reader |

There is a third way, **experimental**: O2M installed as [packages of an existing
Mopidy](INSTALL-MOPIDY.md), with nothing else to run. And O2M can be driven from
[Home Assistant](homeassistant/README.md), whichever way it is installed.

The Docker stack does not run on a Raspberry Pi as it is: the `mysql:5.7` and
`jaedb/snapserver` images are published for amd64 only.

## What you need first

Playing radios, podcasts and local files needs no Spotify, but **creating and editing boxes
takes a Spotify sign-in** (your own app, second line of the table). Spotify playback needs
all of section 1.

### 1. Spotify

A **Premium** account, and **two different sets of credentials**. They look alike and
cannot replace each other.

| Setting | Where it comes from | What it does |
|---|---|---|
| `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET` | the *Authenticate* button on [mopidy.com/ext/spotify](https://mopidy.com/ext/spotify/) | lets Mopidy read the catalogue |
| `SPOTIPY_CLIENT_ID` / `SPOTIPY_CLIENT_SECRET` | an app you create on [developer.spotify.com/dashboard](https://developer.spotify.com/dashboard) | lets O2M read and edit your library |

In your own app, declare the **redirect URI**, exactly as you will configure it:

- the machine has a domain name and HTTPS: `https://your.domain/api/spotipy_init`
- it does not: `http://127.0.0.1:6681/api/spotipy_init`. Spotify refuses `localhost`
  and any plain `http://` address other than this loopback one. From another computer,
  open a tunnel first and browse through it:

  ```bash
  ssh -L 6681:localhost:6681 user@machine     # then open http://127.0.0.1:6681/mood
  ```

A new Spotify app is in *Development Mode*: every account that signs in, yours
included, must be added by hand under *User Management* in the dashboard. The quota is
per app, so several O2M instances on one app share it.

### 2. Optional keys

| Key | For |
|---|---|
| [Last.fm](https://www.last.fm/api/account/create) `LASTFM_API_KEY` | nothing you need: genres, moods and similar artists come from Wikidata and ListenBrainz, without a key. Last.fm is used instead if you give a key whose owner has a Pro subscription |
| [Radio France](https://developers.radiofrance.fr/) `RADIOFRANCE_API_KEY` | shows and subjects (`rf:show:`, `rf:sujet:`); plain feeds and live radios work without |

## The first time you open the page

Open `http://<machine>:6681/mood`. A welcome guide takes you through these steps:

1. **Connect** your Spotify account. The account named by `SPOTIFY_USERNAME`, or listed
   in `O2M_EDIT_SPOTIFY_IDS`, is allowed to edit boxes and playlists.
2. **Playback**: a second authorisation, once per installation. Spotify sends your
   browser to a `127.0.0.1:8898` address that fails to load. **That is expected**: copy
   the whole address, paste it in the form. Without this step no Spotify track plays.
3. **Sync**: albums, liked tracks and playlists are read in the background.
4. **Boxes**: starter boxes and the O2M playlists are created.
5. **Your first box**: create one, or finish.

*Explore first* skips the sign-in: you can look around, not create a box.

Then [the user guide](GUIDE.md) ([en français](GUIDE.fr.md)) takes over.

Details and troubleshooting of the playback authorisation:
[o2m/SPOTIFY_STREAMING_KEYMASTER.md](o2m/SPOTIFY_STREAMING_KEYMASTER.md) (in French).

## Before you open it to the internet

**The API has no login.** Whoever reaches port 6681 can control the music; only editing
is protected, by the Spotify sign-in. The same is true of Mopidy (6680) and MPD (6600).
Keep these ports on your local network, or put a reverse proxy with HTTPS and a password
in front.

## Something does not work

| Symptom | Cause |
|---|---|
| The page never answers, the log repeats `HTTPConnectionPool(host=…)` | o2m cannot reach Mopidy: check `host_mopidy` and `port_mopidy` (Docker: see the note on `PORT_MOPIDY`) |
| The log repeats `'host_mopidy'` | that key is missing from `/etc/mopidy/o2m.conf` |
| `[DB] not reachable at startup: starting in degraded mode` | the database is not up yet, or its settings are wrong |
| Spotify sign-in loops or is refused | the redirect URI differs from the one in the dashboard, or the account is not in *User Management* |
| Library visible, but Spotify tracks are skipped | step 2 above was not done on this installation |
| Downloaded or local files never play | Mopidy's `[file] enabled` must be `true`, and Mopidy must be able to read the folder |
| Music plays, but history and resume positions stay empty | the playback events do not arrive: with `O2M_EVENT_SOURCE=http`, Mopidy needs the Mopidy-O2M extension |
