# Object 2 Music (O2M)

O2M uses everyday objects to play and mix music, alone or together. Put an object
down (an NFC tag under a card, a toy, a record sleeve) and it plays what it stands
for: an album, a playlist, a radio, a podcast, or a rule such as "what I usually
listen to at this hour". From there O2M builds the playlist by itself, from your own
listening history.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/schemas/use-dark.png">
  <img alt="How O2M is used: put an object down or tap a box, O2M fills one queue from several boxes, it plays on the Pi, on every speaker or offline; what you finish, skip and like shapes the next mix." src="docs/schemas/use-light.png">
</picture>

It is built around [Mopidy](https://mopidy.com/) 4 and runs on a small server or a
Raspberry Pi.

**[Try the mixer in your browser](https://o2m.site)**, with nothing to install · [Install it](#install) · [User guide](GUIDE.md) · [en français](GUIDE.fr.md)

## What it does

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/schemas/features-dark.png">
  <img alt="Boxes, not playlists. One blend, one dial. A library that says where it stands. An engine you can read. One gesture, or every setting. Several remotes, several rooms. Open source, at home." src="docs/schemas/features-light.png">
</picture>

It plays Spotify, your own files, RSS podcasts, web radios, Radio France, YouTube and the media found in a
web page. Spoken content resumes where you left it.

## How it chooses

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/schemas/choice-dark.png">
  <img alt="Discovery shares the places between your sources, from favourites and habits at 0 to a third of new tracks at 10. In each source, the chance of a track is its popularity, times its rest, times its mood. Then it is a draw, and each track tells you why it plays." src="docs/schemas/choice-light.png">
</picture>

The rules are short and tested: [popularity.py](o2m/o2m_core/popularity.py) for the score,
[selection.py](o2m/o2m_core/selection.py) for the rest, the mood and the draw.

## What it remembers

Two things decide whether a track comes back: its **popularity**, which comes from your listening only and does
not wear out, and **time**, which rests a track after each play. Its **state** says where it stands with you.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/schemas/life-dark.png">
  <img alt="The life of a track over 90 days: its popularity climbs with each full play, its chance falls after each play then recovers, and its state goes from new to incoming, library and favorites." src="docs/schemas/life-light.png">
</picture>

A box can also ask that history a question, with a **smart pattern**:

| Pattern | What it plays |
|---|---|
| `now:library` | what you usually play at this hour |
| `podcasts:unfinished` | the long episodes and videos you started |
| `newnotcompleted:library` | new tracks you finished at least once and never skipped |
| `newrecent:library` | what is in your saved albums and favourites, and was never played |
| `auto:library` | the full mix, dosed by Discovery |

[All of them](GUIDE.md#smart-patterns) are in the guide.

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

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/schemas/architecture-dark.png">
  <img alt="The web page, NFC objects and Home Assistant call the O2M service, which holds the boxes, the engine and the history in its database. It sends the queue to Mopidy, which plays your sources on the sound card or through Snapcast, and reports what was played." src="docs/schemas/architecture-light.png">
</picture>

| Folder | Content |
|---|---|
| `o2m/` | the service: API, selection engine (`o2m_core/`), web page (`static/`) |
| `mopidy/` | the Mopidy 4 image and [`mopidy-o2m`](mopidy/mopidy-o2m/README.md), O2M's Mopidy extension |
| `packaging/` | the O2M service as a Python package, for the extension to start |
| `homeassistant/` | the [MQTT bridge](homeassistant/README.md) to Home Assistant |
| `spotdl/` | optional downloader feeding the offline cache |
| `snapserver/` | Snapcast configuration |
| `o2m/samples/` | configuration, systemd and database samples |
| `docs/schemas/` | the schemas of this page, and the script that draws them |

The NFC reader is a separate project,
[object2music/o2m_nfc](https://github.com/object2music/o2m_nfc): a client of the API.

[CLAUDE.md](CLAUDE.md) is the detailed technical reference: box syntax, selection
algorithm, offline mode, and why things are the way they are.

## License

GPL-3.0
