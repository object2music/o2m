# Object 2 Music (O2M)

O2M uses everyday objects to play and mix music, alone or together. Put an object
down (an NFC tag under a card, a toy, a record sleeve) and it plays what it stands
for: an album, a playlist, a radio, a podcast, or a rule such as "what I usually
listen to at this hour". From there O2M builds the playlist by itself, from your own
listening history.

- **Boxes**: an object, or a button on the page, that holds content and settings.
- **Automatic mix**: favourites, habits, playlists, new releases and podcasts, dosed
  by one *Discovery* dial, from what you know to what you do not.
- **Mood**: energy and ambiance steer what gets picked.
- **Spoken content**: podcasts, news bulletins, Radio France, YouTube and web pages,
  resumed where you left them.
- **Sources**: Spotify, local files, RSS, web radios, YouTube.
- **Your server, your data**: a web page as the remote control, multi-room audio
  through Snapcast, and an offline player on your phone.

It is built around [Mopidy](https://mopidy.com/) 4 and runs on a small server or a
Raspberry Pi.

[Presentation (slides)](https://docs.google.com/presentation/d/e/2PACX-1vRiTzoTVNB-PQwGmiBY3MrfeiRCu8HMdW8Qt5ERrgwrR_FcNjoTsllp1wOffLfbNzaeB_ASKQO3Q97F/pub?start=false&loop=false&delayms=3000)

## Use

[The user guide](GUIDE.md) ([en français](GUIDE.fr.md)): first box, the dials, why a track plays, offline,
objects, what leaves your server, using O2M with a group or a class.

## Install

| You have | Follow |
|---|---|
| A PC or a server (amd64) with Docker | [INSTALL-DOCKER.md](INSTALL-DOCKER.md) |
| A Raspberry Pi, or any Debian 13 machine, without Docker | [INSTALL-PI.md](INSTALL-PI.md) |
| A Mopidy 4 already running (experimental) | [INSTALL-MOPIDY.md](INSTALL-MOPIDY.md) |

Start with [INSTALL.md](INSTALL.md): it lists the accounts and keys both need, and
what to do the first time you open the page.

## How it fits together

```
 NFC reader, IR remote ─┐
 web page, phone ───────┼──► o2m (Flask API, port 6681) ──► Mopidy 4 (port 6680) ──► speakers
 any HTTP client ───────┘        │      ▲                        │                   or Snapcast
                                 ▼      └── playback events ─────┘
                         MySQL / MariaDB
```

| Folder | Content |
|---|---|
| `o2m/` | the service: API, selection engine (`o2m_core/`), web page (`static/`) |
| `mopidy/` | the Mopidy 4 image and [`mopidy-o2m`](mopidy/mopidy-o2m/README.md), O2M's Mopidy extension |
| `packaging/` | the O2M service as a Python package, for the extension to start |
| `homeassistant/` | the [MQTT bridge](homeassistant/README.md) to Home Assistant |
| `spotdl/` | optional downloader feeding the offline cache |
| `snapserver/` | Snapcast configuration |
| `o2m/samples/` | configuration, systemd and database samples |

The NFC reader is a separate project,
[object2music/o2m_nfc](https://github.com/object2music/o2m_nfc): a client of the API.

[CLAUDE.md](CLAUDE.md) is the detailed technical reference: box syntax, selection
algorithm, offline mode, and why things are the way they are.

## License

GPL-3.0
