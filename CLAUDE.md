# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

O2M (Object 2 Music) is a system that uses physical objects (NFC tags) to control and mix music, auto-building data-driven playlists. It runs on a Raspberry Pi and wraps [Mopidy](https://mopidy.com/) (a music server) with an API layer, Spotify integration, and a web UI.

## Docker Architecture

The system is split into Docker services defined in `docker-compose.yml`:

- **`mopidy`** (prod+dev): Music playback server with Iris web UI. Exposes port `PORT_MOPIDY` (→6680) and `PORT_MPD` (→6600). Mounts music files from `./data/music`.
- **`o2m`** (prod only): Python/Flask API server on `PORT_O2M_API` (→6681). The core logic layer that bridges NFC tags → Mopidy. Depends on `mopidy` and `mysql`.
- **`snapserver`** (prod+dev): Multi-room audio streaming (Snapcast). Shares `/tmp` with mopidy via a volume.
- **`mysql`** (prod only): Persistent storage for boxes (NFC tag configs) and listening stats. Init data from `o2m/samples/mysql/`.
- **`phpmyadmin`** (prod only): DB admin UI on `PORT_PHPMYADMIN`.
- **`back`** (dev only): PocketBase backend on port 8090. Migrations in `backend/pb_migrations/`.

Run production stack: `docker compose --profile prod up`
Run dev stack: `docker compose --profile dev up`

## Running and Testing

### Start services
```bash
docker compose --profile prod up -d
docker compose --profile dev up -d
```

### Run the o2m Python tests
Tests live beside the code they cover, in `o2m/o2m_core/`: `test_popularity.py`
(popularity scoring), `test_boxdirectives.py` (time windows, mood/dl directives),
`test_player_port.py` (the player port's anti-drift check), `test_selection.py`
(the samplers, the anti-repeat cooldown and the type interleave), `test_webmedia.py`
(the `web:` page reader), `test_virtualbox.py` (activating an album or an artist
as a box), `test_fairlock.py` (the box lock's arrival-order queue), `test_boxbudget.py` (a box's
budget shared between its lines), `test_boximage.py` (what
a box picture upload may be), `test_boxmood.py` (the mood of a box's content) and
`test_duplicates.py` (proposing and merging duplicate tracks), `test_lyrics.py` (LRC parsing, title cleaning), `test_cachelayout.py` (the offline cache's folder and file names), `test_localcache.py` (reading that cache with no database), `test_localstats.py` (the two journals kept while the database is away) `test_dbstate.py` (whether the database is reachable, and how often that is asked) `test_snapwatch.py` (the last Snapcast listener leaving) `test_mopidywatch.py` (a Mopidy that came up without Spotify) and `test_tvcast.py` (`tv:` boxes: parsing, the add/remove truth table) `test_favexport.py` (the favourite episodes' CSV) `test_channelvideo.py` (a YouTube playlist's settings reaching its videos) and `test_leadunfinished.py` (which box may put an unfinished item first) `test_offsubs.py` (a subscribed box's items, a resolution leaving no trace) `test_episodeid.py` (one episode under several feeds) `test_fillprogress.py` (the fill's journal and the queue's figures) `test_sqlitedb.py` (SQLite answering MySQL's dialect) and `test_spotifydown.py` (the AUTO mix and the Web API client when Spotify cannot be asked) `test_catchup.py` (the tables an o2m started before its database owes) `test_lastfmmood.py` (a track's own tags before its artist's, whoever gives them) `test_audiofeatures.py` (what is measured on the sound, and where it may be written), `test_opentags.py` (ListenBrainz and Wikidata, and their outages), `test_moodlock.py` (what locks a mood), `test_feeddown.py` (a dead feed host asked once), `test_names.py` (a track's title and artists, an artist's name), `test_origin.py` (who chose a play), `test_boxnear.py` (what is close to a box, and where an accepted track goes) and `test_compress.py` (what leaves gzipped). Run from the repo root (package-prefixed, since they import
`o2m_core.*`):
```bash
cd o2m
python3 -m unittest discover -s o2m_core -p 'test_*.py' -t .
python3 -m unittest o2m_core.test_popularity      # or one at a time
```

### Run o2m locally (outside Docker)
```bash
cd o2m
pip install -r requirements.txt
# Ensure /etc/mopidy/o2m.conf exists (see o2m/samples/o2m.conf)
python3 main.py
```

## Committing: several sessions share this working tree

More than one Claude Code session works on `o2m_1` at a time, and they share one
checkout. So the tree you are looking at may hold someone else's half-finished
feature, and **`git add -A`, `git add .` and `git commit -a` will commit it**.

- **Stage by explicit path, never the whole tree.** Read `git status --short` before
  every commit and name the files you actually changed.
- **Pull and read `git log` before writing**, so you are not editing on top of a
  version that has already moved.
- **When your change and theirs sit in the SAME file**, staging that file commits
  both halves — and their half is usually incomplete, which makes it a commit that
  does not build. Do not stage it. Rebuild the version to stage instead: take
  `git show HEAD:<path>`, replay **your own edits** onto it, then

  ```bash
  h=$(git hash-object -w /tmp/rebuilt)
  git update-index --cacheinfo 100644,$h,<path>
  ```

  The index then holds HEAD + your work, the working tree is left untouched with
  both halves still in it, and `git diff --cached` shows exactly what you are about
  to commit — grep it for a word from their feature before you commit.

This is not hypothetical, and it has gone both ways. On 2026-09-20 a status-badge
refactor — two files, the header's condensed line finally sharing the tracklist's
renderer — was swallowed by a commit titled after view counts, because the other
session staged the whole tree while that work was in flight; earlier the same day the
same trap was avoided in the other direction by the rebuild above. The code is fine either way — what is lost is the ability to find out
later why something changed, which is most of what a history is for.

## Core Python Code (`o2m/`)

`o2m/main.py` builds the handler and starts Flask on port 6681. What it serves and what it
decides are split by domain (2026-12-24; until then three classes of 3,100 to 6,400 lines
and a 4,600-line `main.py`):

- **`o2m/o2m_api/`** — the routes, one module per domain, each with `register(api, ctx)`:
  `auth`, `boxes`, `onboarding`, `catalogue`, `warmups`, `tracks`, `player`, `pages`,
  `stats`, `offline`, `spotify` (sign-in **and the playback events**), `compress` (text
  answers leave gzipped). `ctx` carries the handler and the helpers a module lends to the
  next, so the order in `MODULES` matters.
- **`o2m/o2m_core/engine/`** — the parts of `O2mToMopidy`: `activation` (a box on or off,
  the lock, the watchdog), `dials` (mood and DL), `fill` (box lines, the AUTO mix,
  `add_tracks`), `picks` (pools, samplers, recommendations), `ordering`, `basic`,
  `channels`, `spoken`, `playback` (resume, ad skip, boosts, limits), `stats`
  (`update_stat_track`), `filing` (new → incoming → favourites → trash), `radio`, `resolve`.
- **`o2m/o2m_core/database/`** — the parts of `DatabaseHandler`: `boxes`, `plays`, `spoken`,
  `channelsettings`, `artists`, `moods`, `library`, `playlists`, `offline`, `merges`,
  `reports`, `meta`, and `common`.
- **`o2m/o2m_core/spotify/`** — the parts of `SpotifyHandler`: `auth`, `library`,
  `playlists`, `catalogue`, `recommend`, `tagging`, `warmups`, and `common`.

The parts are mixins of one object: a method calls any other through `self`, whatever its
file, and a name exists once per class. **A new rule goes in the core, never in a route.**

### Key source files in `o2m/o2m_core/`:
- **`o2mtomopidy.py`** — `O2mToMopidy`, assembled from `engine/`: its settings and its construction.
- **`o2mmodels.py`** — Peewee ORM models. Connects to MySQL or SQLite based on `o2m.conf`; the connection is initialized at module import time. Current models:
  - **Core**: `Box` (an NFC object: content + settings), `Track` (one row per uri — stats AND cached metadata, including `liked` / `disliked`, the central table), `Stats_Raw` (one row per play: the raw log behind hourly habits), `PlaylistLog`.
  - **Catalogue**: `Album`, `Artist`, `Genre`, `Playlist`, `TagFeature`, `CacheMeta`, and the N:N links `TrackArtist`, `AlbumArtist`, `ArtistGenre`, `TrackGenre`, `AlbumGenre`, `PlaylistTrack`, `AlbumTrack`.
  - **Spoken content**: `PodcastChannel` (one row per show or feed — see the spoken-content section), `RfTaxonomy` (Radio France subject vocabulary), `EpisodeTaxonomy` (episode ↔ subject pivot).
  - **Offline**: `OfflineRequest` (a track a device wants and the server has no file for — the hand-off to spotdl; see the offline section) For an instance with its own disk,
    `OfflineClaim` and `LocalFile` take over, keyed `(pool, uri)` — see *One cache for
    every instance*.
  - **Offline views**: `CacheMembership` (an item served by a box, from a source — see *The cache's layout*).
  - **Pictures**: `BoxImage` (a picture uploaded for a box, keyed by the sha1 of its bytes — see *A box's picture* below).

  **Schema migrations**: `SCHEMA_VERSION` (currently **41**) plus an ordered `_MIGRATIONS` list, applied at startup by `ensure_schema`. **Migrations must be additive only** — o2m_0 (prod) and o2m_1 (dev) share the same database, so an older image must keep running against a newer schema. Use `_add_column_safe`; never drop or retype a column a released version reads.

  **A NOT NULL column added by a migration must carry `constraints=[SQL('DEFAULT …')]`.** Peewee's `default=` is a Python-side value and emits no SQL DEFAULT, so the column lands `NOT NULL` with none — and the shared database runs `STRICT_TRANS_TABLES`, where an INSERT that omits the column is rejected outright (`Field 'x' doesn't have a default value`). Every INSERT from an image whose model predates the column omits it, which is precisely the case "additive only" exists to protect. Caught on `disliked` (v24) an hour after it shipped, repaired by v25; `liked`, `read_count` and `skipped_count` all carry a SQL default, which is why nothing had ever hit it.

  **The same trap exists in columns no migration created.** The shared database is not
  the schema `create_tables` would build: `track` is the 2023 `stats` table renamed by
  `samples/mysql/migrate_cache.sql`, and its `name` stayed latin1 until 2026-11-06: a
  title with a "ō" raised 1366, which emptied the whole box being resolved, and the
  column is now converted at startup (`_track_name_utf8mb4`, unnumbered: asked of the
  column itself). It also kept `username varchar(255) NOT NULL` with
  no default, while the model says `null=True` (a fresh database — o2m_4, o2m_5 — has
  `text NULL`). Every `Track.insert(...).on_conflict(...)` omits `username`, and MySQL
  checks the INSERT half even when the row exists, so every metadata upsert failed:
  a play of a stale-cached track went unrecorded, and a box removed while such a track
  played failed halfway (29 orphan tracks, 2026-09-23). v26 relaxed it on `track` and
  `stats_raw`. A database seeded from `samples/mysql/dump.sql` has its own variant:
  `stats_raw.Id` a bare `int NOT NULL`, no AUTO_INCREMENT, no key — so logging a play
  fails, and since a box activation logs FIRST, nothing could be played at all
  (o2m_5, 2026-09-23). v27 makes it the auto-increment primary key. When a write fails only on one instance, compare
  `information_schema.columns` with a fresh instance's before reading the code.
- **`dbhandler.py`** — `DatabaseHandler`, assembled from `database/`: the connection and the schema.
- **`virtualbox.py`** — activating an OBJECT (an album, an artist) the way a box is
  activated: the unsaved `Box` it builds, the `obj:` uid namespace and the toggle
  truth table. See its own section below.
- **`webmedia.py`** — the `web:<url>` page reader: fetch a web page, find what o2m can
  play in it, and resolve it to a stream (yt_dlp). Experimental; see its own section.
- **`spotifyhandler.py`** — `SpotifyHandler`, assembled from `spotify/`.

### Configuration
Config is read from `/etc/mopidy/o2m.conf` (Linux) or `~/.config/mopidy/o2m.conf` (macOS). In Docker, `o2m/create_conf_files.sh` generates this file from environment variables at container start. Key sections: `[o2m]`, `[spotipy]`, `[spotify]`, `[local]`.

### Data flow
1. NFC card detected by the **separate** reader project
   ([object2music/o2m_nfc](https://github.com/object2music/o2m_nfc)), which activates
   the box through the O2M API — it is not part of this repo. The old in-tree
   `nfcreader.py` was dead since 2023 (it still called a `get_new_cards()` that no
   longer existed) and has been removed.
2. Card UID looked up in `Box` table → retrieves media data (Spotify URI, M3U playlist path, podcast URL, etc.)
3. `box_action()` builds and fills the Mopidy tracklist based on box type and `option_type`
4. `discover_level` (0–10) controls the ratio of familiar vs. new tracks
5. Mopidy events (`track_playback_ended`, `track_playback_paused`) trigger stat updates and dynamic tracklist refilling

### Box `option_type` values
`library`, `favorites`, `new`, `incoming`, `hidden`, `trash`, `podcast`, `info`, `radio`.

**`radio` is set by hand, like `podcast` and `info`** (migration **v35**). It is what
files a box under the Basic view's Radio actuator, and so what ALL draws as its radio
source (`_box_category`). Until 2026-10-20 a radio was GUESSED from the content: any
line looking like a stream made the box a radio, so "P Vava" — a playlist plus Mon
Petit France Inter, typed `hidden` — was drawn by ALL about one time in three, its
playlist with it. v35 typed `radio` the boxes whose every source line is a stream
(here: "Radios" only). On a track the box type is filed as `library`, as before the
type existed (`add_tracks`): `radio` describes a box, not a lifecycle.

The same field on `Track` means something different — it is the track's **lifecycle**
state, not a box type, and is what the UI shows as STATUS. Observed in prod: `new` 54,100 ·
`library` 8,841 · `info` 7,110 · `podcast` 2,199 · `favorites` 765 · `hidden` 753 ·
`incoming` 405 · `trash` 177 (plus 2,456 empty, i.e. never classified).

## Popularity Algorithm (`o2m/o2m_core/popularity.py`)

`compute_popularity(...)` → a single float in **[0, 1]**, pure/DB-free, recomputed in
batch by `DatabaseHandler.recompute_popularity` and persisted on `Track.popularity`.
It is the core ranking signal for selection (see below). Components (tunables at the
top of the module):

1. **Completion quality** — Bayesian shrinkage of `read_end` toward the cohort
   completion mean (`prior_completion`, ~0.55): `q = (n·R + M·prior)/(n + M)` with
   `n = read_count_end`, `M = PRIOR_M = 3`. Never-finished tracks collapse to the
   neutral prior (explorable, not 0.5-arbitrary).
2. **Volume** — saturating `log1p(read_count_end)/log1p(VOLUME_REF=20)`, capped at 1.
3. **Base** = `QUALITY_W·quality + VOLUME_W·volume` (0.65 / 0.35).
4. **Skip penalty** — `base ·= 1 − SKIP_W·skip_rate` (`SKIP_W=0.5`, `skip_rate =
   skipped_count/read_count`).
5. **Recency** — soft multiplier in `[REC_FLOOR, 1]`, half-life 120 days —
   **neutralised since 2026-11-03 (`REC_FLOOR = 1.0`, was 0.6)**, the formula kept
   so it can come back. It only ever pushed AGAINST the long-unplayed (the
   cooldown already handles "played recently"), and the samplers' `popularity**k`
   squared it at low DL: "Thin Thing", 11 complete plays, last heard 14 months
   before, scored 0.49 where the same stats played that day scored 0.78 — half the
   draw weight of a track heard last month, and being drawn less it only grew
   older.
6. **Explicit / novelty / endorsement** — `+LIKE_BONUS(0.10)` if liked; a fading
   first-play **novelty** boost (`NOVELTY_W=0.15`, 30-day half-life, ÷(1+completions));
   a **playlist** endorsement boost (`+PLAYLIST_W=0.10 · min(playlist_count/4, 1)`).

`option_type` stays OUT of the score (favourites already correlate with quality/volume),
**except `trash` → forced 0** — as is an explicit **dislike** (see below). Non-music
(`podcast`/`info`, streams) is left unscored (`popularity = NULL`, `is_scorable` guard)
and ignored by selection.

## Like and dislike: the two poles of one gesture

`Track.liked` had no opposite, so the only way to say no was to keep skipping and let
the statistics infer it — and they infer it slowly and never for a first offence, on
purpose: one skip may be a phone in a pocket. For a podcast episode that means
**two abandoned plays before the resume pool gives up** (`skipped_count >= 2` and
`read_position < 2 min`, `get_uris_podcasts_notread`), and for music a skip is only a
rate inside the popularity score. `Track.disliked` / `disliked_at` (migration **v24**)
is the same judgement said outright, and it takes effect on the first click.

**Three things happen at once, and all three are the point:**
1. **Selection drops it**, at the four places content reaches a tracklist:
   - `_selection_pool` — both samplers, and unlike `hidden`/`trash` it is dropped
     even when a directly-tapped box passes `exclude_hidden=False`: a lifecycle is
     something a box can legitimately be made of, one deliberate gesture on one
     track is not.
   - the spoken pools — `_unread_spoken_uris` (RSS, Radio France, `web:` pages),
     `get_unread_podcasts`, `get_uris_podcasts_notread`.
   - **`add_tracks`**, on what Mopidy actually ADDED. This one is not belt and
     braces: the samplers only see the AUTO mix and the smart expansion, while
     `now:library`, `herenow:library`, `o2m:favorites`, `spotify:library(2)`,
     `newrecent:library`, `newnotcompleted:library` and `albums:spotify` append
     their uris straight to the fill — and a line naming an album or an artist
     hands over ONE uri that comes back as fifteen tracks, so a rejected track
     inside it is visible nowhere earlier. Asked on the canonical uri, removed by
     the played one.
   - the end-of-track recommendations, which add their uris straight to the
     tracklist (`DatabaseHandler.disliked_uris`).

   What is NOT filtered: an explicit `Play now` / `Play next`. Asking for a track
   by name is not the selection choosing it.
2. **Popularity is forced to 0** (`compute_popularity(..., disliked=1)`), like `trash`
   — and `set_track_disliked` writes it immediately rather than waiting for the batch,
   because `recompute_popularity` runs at most daily. Clearing a dislike puts the score
   back to **NULL**, not 0: the samplers read a missing score as 0.5 (neutral,
   `pool.pop.get(u, 0.5)`) and a stored 0 as "never draw this" (the weight is
   `popularity**k`), so an un-disliked track would otherwise have stayed invisible at
   low DL for up to a day. A track with no score never gains one here — that is how
   spoken content stays unscored.
3. **The copy already queued is removed** (`drop_track_from_tracklist`), skipping to
   the next track when it is the one playing. A rejection filed for later would still
   have played tonight, which is exactly what the gesture is asking to stop. Matching
   is on the CANONICAL uri: Mopidy holds a downloaded Spotify track under its file
   path and a `web:` item under a signed CDN url.

**What it is NOT**: `option_type='trash'`. That column is a lifecycle state, and for
spoken content it carries the `podcast`/`info` classification the whole subsystem
reads — rejecting one episode by overwriting it would break its own selection.

**Like and dislike are mutually exclusive**, enforced at the two write paths
(`set_track_liked` / `set_track_disliked` each clear the other). Disliking a track that
WAS a favourite also unsaves it from Spotify, and that is not zeal: the liked-tracks
warmup mirrors the Spotify library back onto `Track.liked`, so the row would come back
liked on the next sync and read as both. A dislike on anything else never touches the
Spotify library.

`POST /api/track_dislike` (`{uri, disliked}`, edit-locked like the heart) answers with
`removed` / `skipped` so the client knows the tracklist moved under it.

**In the interface** — the details panel's `Rating` row holds **two marks side by
side**: the heart (favourite) and the struck heart (Lucide `heart-off`, dislike). Each
is a toggle and writes on the tap (`setRating`): tapping the mark already lit clears
it, tapping the other one sets it — the server clears the opposite flag. Unset, both
sit at `--muted`; set, the heart takes its red and the struck heart the full
foreground — **not** `--accent`, a pink two hues from that red that reads as the same
lit state at 16px.

**It was one rotating mark for a few days, and that was reverted (2026-09-24).** A
cycle `like → none → dislike`, with the write deferred until the finger stopped so
that crossing a state would not fire its side effects. It worked as designed and was
disorienting in use: the glyph said where you were, not what the next tap would do,
and reaching a state meant walking through the others. Two toggles each say one thing
and do it at once, which also removes the need for any settle window.

The track row menu has **no** `Dislike` entry (removed 2026-10-20): it sat alone
there, apart from the heart it is the opposite of, and duplicated the struck heart.

Clearing a dislike restores the DB state (`liked`, `disliked`, `popularity`) but not
the world: a dislike is an ACT, and undoing it does not put the track back in the
tracklist nor unskip what was skipped.

## Auto-Selection Algorithm (`o2m/o2m_core/o2mtomopidy.py`)

**Where the code is.** `tracklistfill_auto` and the source buckets are in
`engine/fill.py`; the two samplers and the cooldown are in **`o2m_core/selection.py`**,
which touches neither the database nor the clock — a caller reads the candidate pool
once (`Pool`), passes the knobs it is running with (`Tunables`), the time and the
intra-session `served` map, and gets uris back. `O2mToMopidy._mood_pick` /
`_expand_pick` are thin adapters that do the query and supply the clock. `rng` is a
seam for tests, so the samplers are reproducible under a seed — which is what
`test_selection.py` uses to assert the behaviour described below, rather than the
ad-hoc simulations the last two cooldown changes leaned on.

`tracklistfill_auto` composes the AUTO mix from sources whose **proportions vary with
`discover_level` (DL)**. Each source gets a linear weight in DL; the weights are then
normalised, so they always sum to the requested track count:

| Source | Weight | DL0 → DL10 |
|---|---|---|
| `favorites` | `−0.8·DL + 10` | 10 → 2 |
| `common` | `−0.3·DL + 8` | 8 → 5 |
| `playlists` | `−0.3·DL + 8` | 8 → 5 |
| `albums_artists` | `0.1·DL + 4` | 4 → 5 |
| `incoming` | `0.3·DL` | 0 → 3 |
| `news` | `1.0·DL` | 0 → 10 |
| `podcasts` (when the box mixes them in) | `0.9·DL` | 0 → 9 |

So DL0 is almost entirely favourites/common (the known), DL10 is dominated by news and
incoming (the unknown).

**The split is largest-remainder, and every source the DL asks for keeps one place**
(`boxbudget.split`). Each source used to be rounded on its own, with the rounding
error handed to the last one (news). That was invisible at 30 tracks and wrong at 10,
which is what `auto:library` gets once it shares its box with two included boxes:
incoming rounded to 0 up to DL 5. A source of weight 0 (incoming and news at DL0)
stays at 0, because that is the DL's choice, not rounding. With fewer places than
sources, the heaviest win. Favorites splits its places between the liked tracks and
the `favorites` box, and the odd place goes to either at random: given to the liked
tracks every time, a 1-place bucket never drew from the box. Within each source, tracks are drawn
by one of two weighted samplers (Efraimidis-Spirakis, `_sample_by_weight`). Both realise
the same principle: **DL0 → popularity-dominant, DL10 → pure random.**

### `_mood_pick` (library sources: common/favorites/playlists/albums_artists/incoming/news)
- **Concentric mood weighting** (single weighted draw, no hard band): a DL-scaled
  **Gaussian** around the `(energy, valence)` target, `σ = radius = DL/20 + 0.05` (tight at
  DL0 → broad at DL10). `mood_w = max(exp(−d²/2σ²), floor)` with Euclidean `d`;
  `floor = 0.05 + 0.95·DL/10` rises with DL so mood stops mattering at DL10 (discovery).
  Unknown-mood (NULL energy/valence) tracks sit at `floor` as low-weight fillers, so the
  pool is never empty despite sparse coverage (~1.6% of tracks carry energy/valence).
  Replaced the old hard ±radius in-mood/rest split (`rest_pop_factor` now unused).
- Weight = `popularity^k × mood_w × cooldown`, temperature **`k = (10 − DL)/5`**: DL0→k=2
  (favours popular), DL5→1 (proportional), DL10→0 (uniform / pure random).

### `_expand_pick` (tapped box/playlist/album `option_sort='smart'` + live recos)
Variant = `expand_pick_mode`: **`hybrid` (P0, default)** | `temp` (P1) | `band` (P2).
- **P0 hybrid**: `n_explore = round(n·DL/10)` picks are uniform (cooldown-only, no
  popularity); the rest are exploit, sampled ∝ `affinity^exploit_sharpness(1.3)` where
  `affinity = popularity + 0.15 mood-bonus (+ 0.25 tag-bonus)`. DL0 → all exploit, DL10 → all explore.
  The **tag bonus** only exists when the pick has a SEED — the end-of-track and
  replacement recommendations (`get_track_recommandation` passes `tag_seed`): it is
  the candidate's tag proximity to the track just heard, a weighted Jaccard where each
  tag counts for its idf (`selection.tag_similarity`, `DatabaseHandler.get_tag_idf`),
  so sharing `new wave` says more than sharing `rock`. Heavier than the mood on
  purpose: the tags are Last.fm's human tagging and cover 97% of artists, the mood is
  inferred from them. The same function also draws a tag SOURCE —
  `get_same_tag_tracks`, library tracks on the seed's three rarest tags, DB only —
  beside same album, same artist and the similar-artist reco. **Each source brings
  one share (6)**; the tag source took 6 PER TAG until 2026-11-03, 18 against 6 + 6,
  and same album + same artist made 35–41% of what followed a track (simulated
  over 25 library seeds, 30 draws each). Shared, 54–60%.
  **A cached album is completed when it is only partly known**
  (`SpotifyHandler._complete_album_later`): `AlbumTrack` holds the tracks o2m
  happened to meet, so 152 of the 253 albums of the last 300 plays were partial, and
  a third of those tracks had no other track of their album cached — the same-album
  source was empty for them. A hit with fewer tracks than `Album.total_tracks` (or
  ≤ 3 with no total) asks MOPIDY for the album in the background (its application,
  not our Web API quota; 9 s on a lossy line, so never on the recommendation's
  path), once per album per process.
- P1 `temp`: one sample ∝ `affinity^k`, `k=(5−DL)/2.5`. P2 `band`: Gaussian around a DL-set
  popularity target (p90 at DL0 → p10 at DL10).

### Anti-repeat cooldown (`_cooldown_factor`, shared by both)
Down-weight in (0,1]. **Two clocks measure "recently", and the stricter one wins** —
`min()`, not a product: each is a full-strength constraint, and multiplying would demote a
track twice for one offence.

- **Elapsed time**, graduated: a just-played track sits at `cooldown_mult=0.05` and eases
  back to 1.0 over `cooldown_days=5`, stretched up to ~2× for heavy-rotation
  tracks (`read_count → cooldown_rc_ref=20`) — so up to 10 days. (Replaced the old hard 8h
  step — `cooldown_hours` kept for reference.)
- **Rotation depth**: how much OTHER music has played since, over `cooldown_plays=150`
  (up to 300 stretched). `Track.last_play_seq` records the `stats_raw.id` of a track's last
  play; `recent_music_play_seq` reads the last `cooldown_seq_window` music-play ids once
  per fill, and a bisect per candidate gives the count. That window is **derived**, not
  set: `max(200, cooldown_plays × 2 × 1.25)`. A ruler shorter than the widest depth window
  would silently cap the rule — every track older than the tail looks infinitely far away
  and goes free.

Both were doubled from `cooldown_days=2` / `cooldown_plays=40` after a 24-play favourite
came back at 4.6 days and 115 intervening plays, i.e. just past both windows. Simulated
before applying: that track goes from factor 1.000 to 0.733, and the braked population of
the sequence window from 98 to 159 tracks (29 → 45 strongly). A fill still returns 59
distinct tracks with no empty-pool warning, so the pool is not starved.

**Then widened again and curved (2026-10-25): `cooldown_days` 3 → 5, `cooldown_plays`
80 → 150, and the ramp of both clocks squared** (`cooldown_curve=2`, `selection._ramp`:
`mult + (1 − mult)·x²` over the fraction x of the window). At ~35 complete music plays
a day, 160 plays went by in 4–5 days, and the LINEAR ramp gave a favourite 0.70 of its
weight two thirds into its window — while `popularity^k` (k=2 at low DL) gives a
popularity-1 track a 1.5× edge over a 0.8 one, so the brake lost: "Dans un Camion"
came back every 4 days, about 30 tracks within 3–5 days over two weeks. Recomputed on
those real returns: 0.70 → 0.21, 0.79 → 0.26, 0.83 → 0.28 — roughly a third as likely.
The cooldown only weights, it never removes, so a small box is not starved: it just
draws its least recently played first.
- **Served (intra-session)**: just-selected tracks ×`served_mult=0.1` for
  `served_cooldown_min=30`min. This one multiplies — it answers a different question.

**What a `stats_raw` row means.** A play is only logged when `position / length > 0.9` —
a skipped or interrupted track never enters. Measured: 47,343 rows against 79,688 starts
(0.59) but 55,360 completions (0.86). So rotation depth counts music actually LISTENED to,
not served. Weighting partial plays by their completion was considered and rejected: it
would advance the depth ~32% faster, i.e. free tracks *sooner*, the opposite of the intent
— and the same rows feed the hourly habits, which must not learn from what was skipped.

**Who chose it** (`stats_raw.origin`, migration **v40**, `o2m_core/origin.py`): `asked` (Play
now / Play next), `box` (a box, album, artist or tag put down), `auto` (the AUTO mix), `reco`,
`radio`; NULL when unknown (before v40, offline plays, a queue that outlived an o2m restart).
Nothing reads it yet: it is for the emerging categories, where indie rock looked like a trend
and half its plays were recommendations. **To weigh, not to exclude** (the user's rule): a
recommendation left to play to its end is the listener's doing too. A skip is not in this log.

**Why depth and not time alone.** Measured on this install: **80% of the intervals between
two plays of the same track exceed four days**, i.e. past every time window, so a popular
track could be picked again and again as long as the calendar moved, however little music
had actually gone by. Depth is what a listener perceives as repetition; time is only a
proxy, and a poor one when listening is sporadic. (The observed rotation is nonetheless
healthy — median gap 288 plays / 11.8 days — so this hardens the mechanism rather than
fixing a fire.)

Depth counts **music only**: 55% of `stats_raw` rows are podcasts, radios and box
activations, and an evening of podcasts is not other music having gone by — counting them
would inflate the depth and lift the cooldown early, which is the failure it exists to
prevent. A track with no `last_play_seq` falls back to time alone.

**`backfill_last_play_seq` runs once at startup**, and it has to. `last_play_seq` is only
written when a track ENDS, so on the day the column was added the depth rule protected
**25 tracks out of 22,733 already played — 0.1%**, while `stats_raw` held the position of
the last play for 15,138 of them. Letting it "fill in as tracks play" would have left the
rule meaningless for weeks, on exactly the popular tracks it exists to slow down. One
statement, guarded by a CacheMeta flag: 158ms the first time, 0.7ms after.

### Known bias & mitigations
- **Comfort-track over-recurrence**: a high-popularity favourite that's been played a lot
  hits favorites + common + high-pop weighting simultaneously → recurs often. Two guards:
  the multi-day cooldown above, and `get_stat_raw_by_hour` returns **DISTINCT** uris (the
  raw play log has one row per play → a 14×-played track otherwise gets 14 draw tickets).
- **Deep-library under-exposure**: unplayed library tracks surface only via `newrecent`
  (uniform 1/pool, see the novelty section) and the tiny albums bucket; per-fill P is low.
  `newrecent` is scoped to the library (`liked=1 OR album saved=1`) — browsed/lazy-filled
  albums are excluded.

### Who decides what plays next: the last to arrive
Four things order the queue, and no rule table arbitrates them: **the last fill has
the last word.**
- **A news item standing next keeps its place** (`add_tracks`; the two below leave it).
- **One unfinished item first** (`lead_unfinished`, 2026-11-04): the boxes that just
  arrived, if one is spoken and on the smart order (`boxdirectives.is_spoken_smart`:
  typed `podcast` / `info`, or naming a feed, a show, a YouTube line, a page,
  `auto_podcast:`; `option_sort` `smart` or unset) and has an unfinished item in the
  queue. One, not all, the one `get_uris_podcasts_notread` would rank first
  (`unfinished_among`, same `_unfinished_query`, bulletins included: an item already in
  the list was chosen), and only if none leads. A cascade arrives whole.
- **Voice and music alternate** (`interleave_tracklist`, after a Basic fill). **ALL
  passes above the lead**: `all_on` interleaves once more at its end. An actuator's own
  fill leads after its interleave, a podcast tile being a podcast arriving last.
- **The smart shuffle** (popularity, every box's fill): so a music box put down after
  a podcast box takes the lead away, by shuffling, and that is the rule too.
  **Once per operation** (`_ordering_batch`, 2026-11-22): an add inside a fill only
  shuffles its own entries and the outermost fill (`one_box_changed`, `meta_fill`,
  `all_on`) reorders the whole queue once, before its interleave and lead. Mopidy
  reorders by single moves (~25 ms each on a Pi 3), and the queue used to be
  reshuffled after every add: an ALL took 156 s on pi2, Auto Family 76 s on top of a
  full queue (21 s on an empty one).

### A bucket drawn from another box holds its budget (`_auto_bucket_from_box`)
`incoming`, `favorites` (its box half) and `news` read another box — the install's
`incoming` / `favorites` / `new` box — with an oversampled budget (3×) so the mood pick
has a choice, and keep `n`. Two leaks let a bucket blow past `n`; one fill measured on
2026-09-24 asked 30 and queued 48:
- **Plan patterns bypassed the pick.** `newnotcompleted:library`, `newrecent:library`,
  `spotify:library`, `albums:spotify` describe their adds as a plan, and the plan was
  applied as is — with the OVERSAMPLED budget: `newnotcompleted:library` alone put 18
  tracks into a bucket of 6. Their tracks now join the one candidate pool; what the
  pick keeps goes in with the plan's own `library_link` and `bypass_remove_filter`.
- **A raw playlist uri competed as one track.** A playlist line whose content is not
  cached returns its uri; in the pool it had a neutral weight like any unknown track,
  and when drawn Mopidy expanded it whole (one pick → 73 tracks). Container uris
  (`spotify:playlist|album|artist|user|show:`) are dropped from the pool. The cause —
  playlists left uncached — is fixed too (see the library mirror section); the filter
  stays as the net for the day a read fails.
- **The news bucket removed what it had just picked.** A `new` add drops, AFTER the
  add, whatever is not new any more (skipped, classified out of `new`, played past
  the promotion threshold) — so those tracks took a slot for nothing: on the Pi the
  bucket kept 0 of 3, then 1 of 3. The same rule (`_not_new_anymore`, one definition
  read by both places) now filters the pool BEFORE the pick; plan tracks that bypass
  the REMOVE filter are left alone, as add_tracks leaves them.
  **A box typed `new` had the same leak on its own lines** (2026-11-15): a playlist,
  album, artist or `tag:` line drew its share through `_expand_pick`, whose
  popularity-led pick at low DL takes precisely the heard tracks, then lost them to
  the REMOVE filter — "C1 Nouveautés" queued 30 and kept 14, its genre playlists
  being 95% heard. `_expand_pick(only_new=True)` (`_is_new_box`) drops them first;
  a line with nothing new left draws nothing and its share rolls forward.

**Favorites has two sources and one budget.** The liked tracks (Spotify library) and
the install's `favorites` box each took the whole count, so the bucket was served
twice — 11 for a budget of 6 on o2m_1 (2026-09-24). The count is shared, the liked
tracks taking the odd one (6 → 3 + 3), and a missing source leaves its share to the
other.

Every fill ends with `AUTO: n tracks queued for a target of N`, measured on the
tracklist rather than summed from the buckets. No top-up exists, on purpose: once the
known losses are filtered before the pick (this section) or recovered after it
(`_add_resolved`), what remains is a Spotify track Mopidy cannot load, or a bucket
whose source is short (a missing box, a rate limit, little history at that hour).
Whether that is still a pattern is what the line is for.

### A fill of 23 for 30: the playlists bucket with no Web API client
After the daily reboot o2m can start before the DNS answers. `reload_sp` then found
no token it could refresh, `sp` stayed None for the life of the process, and
`get_playlists_tracks` answered nothing: 30 + the quick-start track − 8 = 23, four
times in a month (2026-12-17). Now:
- **a token that could not be CHECKED is asked again** in the background (15 s,
  doubling to 5 min, `_reconnect_loop`), also when the instance account stands in for
  the personal one meanwhile; a token Spotify calls dead (`invalid_grant`…) is not;
- **the playlists bucket draws from the cached playlists on any failure**, not only
  under a rate limit (`_cached_playlists_tracks`);
- **the news bucket never draws a `tv:` box** (`get_news_source_box`): one typed `new`
  holds no track, and drawing it left the bucket empty.

### Incoming: one way in, one way out
A `new` track that crosses `threshold_playing_count_new` goes to the `incoming` box's
playlist and **only there** (`_incoming_playlist`), then leaves the `new` inboxes
(ToListen, Shazam — `_remove_from_new_playlists`). Promotion used to try the playlist
the track was last played FROM first: that was a reco, the history or someone else's
playlist, so the add failed (161 promotions to Incoming against 2 real adds,
May–Sept 2026), or one of ours already holding it, and `'already in'` set `library`
silently while the track stayed in its inbox.

Filing Incoming is a manual job; skips act only at the margin
(`threshold_leave_incoming`: ≥ 2 skips and ≥ one skip per two complete plays — 5 of
107 members on the day it shipped). `_leave_incoming` fires whatever the skip was
played from (the old path removed only from the playlist the track was PLAYED from,
so a track served by a reco never left), only if the track is really IN the playlist
(a manual tidy-up leaves the status at `incoming`), and ends at status `trash` + the
trash playlist. **No loop**: a track whose log shows a `remove` from Incoming is not
promoted again (`DatabaseHandler.playlist_log_has`).

### Library tracks leave their playlist only on clear rejection
`threshold_remove_track_playlist` (library / hidden): ≥ 3 skips and skips ≥ 2× complete
plays, **never a liked track**; the track is removed from the playlist it was played
from only if that playlist really holds it (`_track_in_playlist` — the event's
fallback `library_link` is the box's FIRST playlist), copied to the trash playlist,
and the promotion's log guard keeps it from coming round again. The old rule compared
lifetime completion with the category average: 327 library tracks one skip from the
trash, 17 liked; it trashed tracks with 15 complete plays. Replayed over the 26
non-Incoming trashings of May–Sept 2026, the new rule keeps 7 and spares 19.

**o2m stopping a track is not a skip.** Deactivating a box while one of its tracks
played counted TWO skips (an explicit stat write, then the `ended` event its `stop()`
emits); clearing the tracklist counted one. `_mark_interrupted` flags the tlid before
o2m stops it, `consume_interrupted` turns that one `ended` event into
`update_stat_track(interrupted=True)`: no play, no skip, only a spoken item's
bookmark. Skips recorded before 2026-10-01 are inflated by it.

### A playlist named by a hidden box stays out of the AUTO mix
The `playlists` source draws from every playlist of the Spotify library, and
membership says nothing about intent: "Liv", named by a `hidden` box, surfaced in
AUTO. `get_hidden_playlist_ids` (playlists named by a `hidden` or `trash` box,
windows ignored, `#` lines skipped) is excluded on both paths — live and the
rate-limited cache fallback. Note the classification gap it exposed: a hidden box
marks a track `hidden` only when it is PLAYED from that box, so 88 of Liv's 149
tracks still read `new` — and the anti-hidden filters read that status, not the box.

**The reverse: a box NAMING a playlist keeps its hidden tracks** (`_named_line_exclusion`,
2026-10-20). A playlist, album or artist line drops only `trash`, and nothing in a
hidden or trash box. "Vava" is named by a hidden box and by "Auto Family": played from
the first, 63 of its 68 tracks read hidden, so the second drew its share from the 5
left and "A dada" came back on consecutive days — a sampler asked for as many tracks
as its pool holds takes them all, so no cooldown can hold one back. `tag:` and the
library buckets still drop hidden. Related: music drawn by a `podcast` / `info` box
was filed `info` (111 tracks, 110 left unscored); `update_stat_track` now keeps its
music status, else `library`.

## Spoken Content: Podcasts, News, Radio France

Spoken items (podcast episodes, news flashes) are `Track` rows like any other, but they
carry their own metadata, their own selection rules and their own caching. `option_type`
is `podcast` or `info`; music scoring does not apply (`popularity` stays NULL).

### URI convention — one shape for everything
Every episode is a **mopidy-podcast uri**: `podcast+<feed_url>#<guid>`. This is the single
most important invariant of the subsystem: resume, publication date, duration and channel
all come from that shape. Radio France episodes used to be bare mp3 links
(`proxycast.radiofrance.fr/…mp3`), which forced RF hosts into `_is_spoken_uri`, the
unfinished pool, the volume ducking and the client's stream test. They are now converted
to the `podcast+` shape (see below); the mp3 form survives only as a fallback.

### Radio France (`o2m/o2m_core/radiofrance.py`)
Two unrelated APIs, both used:
- **livemeta** (`api.radiofrance.fr/livemeta/pull/<id>`) — what is playing *right now* on a
  live stream. No key.
- **OpenAPI GraphQL** (`openapi.radiofrance.fr/v1/graphql`, header `X-Token`, key in
  `radiofrance_api_key` / `RADIOFRANCE_API_KEY`) — show catalogue, episodes, taxonomies.

Hard-won constraints of the OpenAPI, all verified against the live API — do not
re-derive them:
- `first <= 100`; `Shows` exposes only `edges` (cursor paging, **no** `pageInfo`).
- `showByUrl` rejects episode urls ("Not a show").
- `diffusions` accepts a window of **7 days maximum**.
- Taxonomy filters take **ids**, not names, and are **INTERSECTED** (AND, never OR).
- `taxonomies` needs a non-null inner type: `[TaxonomyTypeEnum!]`, `[String!]`.
- `path` is null for tags and raises if selected on them — themes only.
- `Show.podcast { rss }` is broken server-side. The feed is discovered from the **show
  page** instead (`discover_feed`, no key needed).
- A diffusion may have a page url but **no** `podcastEpisode` — those episodes are not
  playable from the API, yet are usually present in the RSS feed.

### Joining the two sources — `Track.episode_key`
The same broadcast reaches us twice: as an RSS item and as an API episode. The audio files
differ (different `ITEMA` ids), so **there is no key in the media**. Both, however, point
at the same **episode page**, whose trailing numeric id is an exact join — the feed's
`<link>` and the API's `url` end with it. That id is `Track.episode_key`, and it is what:
1. converts an API episode into `podcast+<feed>#<guid>` (`_rf_as_podcast_uri`), and
2. makes cross-source duplicates impossible rather than merged after the fact.

### Catalogue and warmup
- `PodcastChannel` is the **single channel table** (a previous `RfShow` table described RF
  shows a second time and was merged into it, migration v21). `kind` is `rf` or `rss`;
  `feed_url` is the feed backing the channel — discovered once per RF show and cached;
  `rf_id` keeps the API uuid.
- `warmup_podcast_catalogue` refreshes the episodes of every **box-referenced** source
  (feeds, shows, subjects) into `Track`, so a box fills from the DB instead of hitting the
  network on the critical path. `warmup_radiofrance` refreshes the RF show catalogue
  (TTL 7 days) and the taxonomies (TTL 30 days).
- Episodes are purged beyond ~1 year (`purge_old_episodes`).
- Non-RF RSS boxes still query their feed live at fill time — that is intended.

### Box patterns for spoken content
`podcasts:unfinished`, `podcasts:channel`, `infos:library`, `meta_podcasts` / `meta_infos` /
`meta_radios`, `rf:show:` and `rf:sujet:` — all defined once in **Box Data: the complete
line reference** below, with every other line type. Kept in one place on purpose: two
lists of the same patterns drift.

### Exporting the favourite episodes
`GET /api/export/favorite_episodes` is a CSV download, offered by the `Download CSV`
button of Browse → Favourite episodes (`o2m_core/favexport.py`): the same set as that
list, last liked first, with `;` and a BOM for a French Excel. `Link` is the audio url
while the feed lists the episode. Radio France feeds keep about a month, so past that
it is the episode's page, asked of the API by `episode_key`
(`radiofrance.episode_pages`, 20 s or more on a first export, memoised per process).
Blank means the page is out of the show's last 100 diffusions too.

The same list has a public address, `GET /share/favorites/<token>`: JSON (`count`,
`episodes`: title, channel, type, published, duration, link), no play count, no
like date, no uri. `Copy public link` in the same view asks for it
(`POST /api/share/favorite_episodes`, edit-locked; `{rotate: true}` is `New link`,
which kills the old one). The token is an HMAC of the instance's edit secret and a
generation in CacheMeta (`favorites_share_generation`, none = nothing shared), so
it needs no migration, and an instance answers only its own links. Built at most
every 10 min (32 s cold here). **Caddy must exempt this path from the gate in its
own `handle`, before `@nogate`**: that catch-all plants the gate cookie on any
cookie-less request that got past `basic_auth`, so a plain exemption would hand
every visitor a login to the whole app.

### Behaviours to know
- **Classification** (`_spoken_type_for_uri`): box heritage first (`info` beats `podcast`),
  then duration (< 20 min → `info`), then `podcast`. It accepts a `podcast+…` uri **or** a
  bare feed url — the catalogue warmup classifies a whole feed at once and passes the
  latter.
- **Budget sharing**: a box mixing several feeds shares its `max_results` between them in a
  rolling fashion, so one prolific feed cannot crowd out the others. Since 2026-10-06
  that is the rule for every line of a box, not only feeds (see *One budget per box*).
- **One episode, several feeds** (`o2m_core/episodeid.py` + `test_episodeid.py`,
  2026-12-23). Radio France files one broadcast in several feeds, often under another
  title, with the SAME guid (840 of 13,200 episodes): heard under one, it came back
  under the other the same morning. `item_key` is what two uris of one item share (a
  guid of 16 characters or more, else the canonical uri), and three places ask it:
  the unread filters (`DatabaseHandler.episodes_done`: finished or disliked in ANY
  feed), `add_tracks` (a spoken item still to come is not queued twice, whichever box
  brings it) and `drop_heard_elsewhere`, run at each track start: what comes next and
  was finished SINCE it was queued (`queued_at`) — on a Pi, a phone, in the other
  feed — leaves the queue. Never the item playing, nor one added by hand.
- **A feed host that does not answer is left alone 5 min** (`_FEED_DOWN_TTL`). Each of
  its feeds used to cost the 10 s timeout again: a box with three feeds of
  `podcasts.nova.fr` took 45 s to read while that site was down (2026-12-24).
- **A bulletin is the latest edition or nothing** (`latest_only`): once today's 8h was
  heard, `infos:library` gave yesterday's. A box left empty that way is asked again by
  the watchdog after 10 min, not at every poll (`_health_empty`).
- **Rejection**: two early skips retire an episode from the resume pool; one
  **dislike** retires it immediately and everywhere — see the like/dislike section.
- **Resume**: any spoken item resumes at its saved position (minus 10s) — and
  **finishing retires that bookmark** (`update_stat_track`, spoken only). Without
  it an item kept the position it ENDED at, so replaying it seeked to ten seconds
  before its own end and handed over to the next track — which is what "an info
  bulletin cannot be played again" was — and, being read as a resume, it skipped
  the fresh-start ad-skip too. The offline player had always done this; only the
  server never did. Repaired on the existing rows by `retire_finished_bookmarks`,
  a CacheMeta-guarded one-shot at startup: 4,039 episodes here, with music
  (16,613 rows, where `read_position == duration` is legitimate) untouched and the
  1,081 unfinished bookmarks preserved. It does NOT make a finished item eligible
  again — the pools read `read_count_end`, not the bookmark, so yesterday's
  bulletin still never comes back by itself; only an explicit play replays it.
- **Pre-roll ads**: a fixed skip **per channel**, 0 by default —
  `PodcastChannel.ad_skip_s` (migration **v29**), set in the channel view (`Skip
  intro`, edit-locked, `GET/POST /api/channel_settings`). Applied only on a fresh
  start, and server and offline player alike read it through `ad_skip_ms`. It was a
  per-HOST table (30 s for every Radio France and BBC feed, `podcast_ad_skip` in
  o2m.conf) until 2026-10-07, which was wrong both ways: not every show of a host
  carries an ad. The setting is written on every row standing for the channel (a
  Radio France show can exist under its show id AND its feed); an episode resolves
  to its channel by the feed in its uri, else `Track.channel_id` (`web:`, bare RF
  mp3). Ads cannot be detected: no feed exposes chapters or ad markers, and
  `itunes:duration` already includes the ad.
- **Radio play limit — the same setting at the other end of a play**: a live
  stream never ends, so a radio can be given a duration (`Track.play_limit_s`,
  migration **v30**, NULL = until stopped), after which o2m moves to the next
  track (`arm_play_limit` on `track_playback_started`, `is_radio_uri`). The check
  reads Mopidy's playback position, so a pause does not count, and is marked
  `_mark_interrupted` — o2m moving on is not a skip. If nothing follows, playback
  stops. Both settings share one endpoint (`/api/channel_settings` answers
  `play_limit_s` and `radio: true` for a stream) and one field in the page
  (`SOURCE_SECONDS` / `sourceSecondsHTML` / `wireSourceSeconds`): the channel view
  shows Skip intro, a radio's details (now-playing panel and modal) Play limit.
- **A Spotify track that fails to load is asked again** (`arm_start_watch`,
  2026-11-21). gst-plugin-spotify sometimes gets a 403/404 from Spotify's CDN
  (`GStreamer error: Forbidden` / `Resource not found` in Mopidy's log): Mopidy
  then stays PLAYING at 0:00 in silence, never moves on, and the same track asked
  again plays. Seen twice on the Pi in one morning, each time relaunched by hand.
  8 s after a `spotify:` start still under 1 s, o2m plays the tlid again (twice,
  then `next()`), marked `_mark_interrupted` — not a skip.
- **Volume boost — the same kind of setting on the other knob**: a channel
  (`PodcastChannel.volume_boost_pct`) or a radio (`Track.volume_boost_pct`,
  migration **v33**) plays N% louder. `apply_volume_boost` raises the mixer on
  `track_playback_started` (capped at 100) and `restore_volume_boost` lowers it on
  ANY end of that tlid — finished, skipped, stopped — and again at the next start
  if an end never reported. Untouched meanwhile → exactly the old volume; moved by
  hand → the move is kept in proportion (60 → 90, turned to 75, ends at 50). It
  replaces a hard-coded +50% for three podcast hosts (`radiofrance-podcast.net`,
  `podcasts.nova.fr`, one Acast show) that was lowered by x0.67 on a natural end
  only, so a skip or a stop left the room louder; v33 seeded those 150 channels
  at 50. Shown beside Skip intro and Play limit (`SOURCE_SECONDS.volume_boost_pct`,
  unit `%`). Server playback only: the offline player does not apply it, and the
  boost in flight is held in memory, so an o2m restart mid-item leaves it raised.

## Box Data: the complete line reference

A box's `data` is a list of lines. Each is one of four things, and the dispatcher in
`tracklistappend_box` is the authority — `BOX_KEYWORDS` in `mood.html` is the picker's
copy of the same list, and the two are currently in parity (verified by comparing the
dispatch branches against the picker).

### 1. Sources — a literal thing to play
| Line | What it adds |
|---|---|
| `spotify:track:…` · `spotify:album:…` · `spotify:artist:…` · `spotify:playlist:…` | that object |
| `podcast+<feed_url>` | the feed's episodes (`?max_results=N` caps it) |
| `podcast+<feed_url>#<guid>` | one episode |
| `rf:show:<url>` | one Radio France show |
| `http(s)://…` · `tunein:…` | a radio stream |
| `local:…` · `m3u:…` · `file:…` | local files |
| `yt:…` · `youtube:…` | YouTube — a video, `yt:playlist:<id>`, or a channel's uploads as `yt:playlist:UU…` |
| `box:<uid>` | **another box**, included whole (cascade) |
| `web:<page url>` | **whatever media that web page holds** — experimental, see below |

### `tv:` — a box that plays on the TV, not in the tracklist
A box holding only `tv:` lines (labels, directives, windows aside) is a TV
trigger, the way a `meta_all`-only box is the ALL button: `/api/box` hands it to
**`o2m_core/tvcast.py`** (+ `test_tvcast.py`) before anything fills. Putting the
tag down casts a YouTube video — and the playlist after it — to the Cast
receiver in `o2m.conf [tv] cast_host` (an IP or its Cast name); taking it off
closes the YouTube app. `pause_music` (default true) pauses Mopidy when a video
starts. Several lines → one at random among those whose window applies now,
never the line the box played last (with two, a fair draw repeated one half the
time and read as a dead tag); none → the tag does nothing, which is how a window
says "no TV after 7pm". A playlist starts at a RANDOM video when yt_dlp can read
it (flat, memoised 6 h); the lounge API ignores a start index (measured), so
randomness needs the ids, and a private playlist starts at the named video. It
never joins `activeboxs` (it owns no track); a `tv:` line mixed into a music box
is skipped by the dispatcher.

    tv:https://www.youtube.com/watch?v=<id>&list=<playlist>
    08:00-19:00 > tv:https://www.youtube.com/playlist?list=UU<channel>

- **The TV fetches the stream itself**, driven through its YouTube app's lounge
  API (pychromecast `YouTubeController`): nothing resolves a video here. `catt`,
  which resolves through yt_dlp first, was refused by YouTube on the first try.
  Only a playlist given WITHOUT a video needs yt_dlp (its first entry: the
  lounge API starts a playlist at a video) — and that only works for a public
  or unlisted list; a PRIVATE one answers "The playlist does not exist" to all
  but its owner, though the TV, signed in, plays it — so give it a `v=`.
- **What the TV plays is indexed**: a watcher holds the Cast connection while the
  YouTube app runs and reports each video (when the next starts, the app closes
  or the tag comes off) to `update_stat_track` — name, duration, read counters,
  bookmark. Under **`tv:yt:<id>`** typed **`tv`**, not `yt:video:<id>`: the pools
  match `yt:%` by prefix and `podcasts:unfinished` takes any long video
  half-heard, so a cartoon half-watched would come back as AUDIO in a music box
  — on o2m_0's older code too. No `stats_raw` row either: `now:library` draws
  from it. Under 20 s is a zap and not recorded.
- **The position is saved while it plays, and an unfinished video comes back
  first** (2026-11-01). A pause wrote nothing: the play was reported only when
  the app closed, and the Pi reboots daily — "Rackham" read 0 for three hours
  after its pause, until the box's standby closed YouTube. The watcher now
  saves the bookmark on a pause and every minute (`on_bookmark`, an
  `interrupted` stat: no read, no skip). **A film ends at its credits**, not
  at update_stat_track's 90% (an hour-long one has six minutes left there):
  finished = the last 3 min, or the last 10% under 30 min
  (`video_finished`); finishing sets the bookmark to 0. Put down, a tag first
  looks for the unfinished video watched last among its playlist's ids (else
  its own video), at least 1 min in and within 14 days, and starts it 10 s
  before the bookmark — through casttube's `_currentTime`, which
  pychromecast's `play_video` does not expose. `read_end` on these rows is an
  AVERAGE over viewings, not this one's share: Rackham's 0.905 was a full
  viewing the day before and 72% that day. `tv` is unscored like `podcast`.
- **The box's `option_max_results` is a number of VIDEOS**: when the one past it
  starts (the playlist going on, or the app's autoplay), the watcher closes
  YouTube. It counts nothing before the video just cast shows up — the receiver
  reports the previous one for a few seconds, which would spend a limit of 1.
- **The app must be running before the lounge call**: launched and asked at
  once, the pairing fails with `screen_ids parameter error` (measured on a
  MIBOX4). `play` launches, waits for the screen id, then plays: ~2 s.
- **`pychromecast` is optional and NOT in `requirements.txt`**: Cast only reaches
  the local network, so only the instance beside the TV can use it, and it needs
  Python ≥ 3.11 (Pi #2 runs 3.9). Absent, a TV box answers so and nothing else
  changes. Installed on Pi #1 (`pip --break-system-packages`, 2026-10-31).
- **In the page, the TV is shown, not queued**: `/api/active_objects` adds the
  TV box to `boxes` / `box_info` (it lights in the Boxes column like any box)
  and answers `tv` — what plays, from the watcher — which `paintTvNow` draws
  above the tracklist (`#tv-now`, outside `#tracklist-wrap`: Mopidy never holds
  it, so no row gesture applies), with Next (`POST /api/tv_next`) and Stop (the
  box's own remove). A watcher ending on its own (app closed, limit) unlights it.
- **A sleeping box is woken over Bluetooth** (2026-10-31). In deep standby the
  Mi Box leaves the Wi-Fi altogether — no ping, no Cast, every port closed,
  from a few minutes to two hours after it is switched off — so no network
  command can reach it, and a tag put down in the evening did nothing. Its
  paired Bluetooth remotes keep their link through that standby, and a key on
  it brought the box back on Cast in **6 s**. So the Pi is one of those
  remotes: `samples/tv-remote/o2m-tv-remote.py`, a BlueZ HID-over-GATT
  peripheral (root, systemd, python3-dbus/gi), takes key names on a FIFO;
  `tvcast` writes `[tv] wake_key` there when the receiver is off the network
  (`wake_fifo`, then waits `wake_wait` for it), or in standby on it.
  **`power` is a toggle**: it would SLEEP a box that is awake, and
  `is_stand_by` also reads true for a box left on another HDMI input, so it is
  sent only to a box off the network; `wakeup` (System Wake Up → Android
  `KEYCODE_WAKEUP`) only ever wakes. Four traps, all measured, behind the
  two units:
  - **Dual-mode advertising hid it.** Discoverable on Bluetooth classic too
    (with no device class), the Pi was listed and pairing never even reached
    LE: the box tried classic. LE only (`btmgmt bredr off`, and
    `ControllerMode = le` in `/etc/bluetooth/main.conf` so bluetoothd does not
    turn classic back on).
  - **The box remembers an address as classic.** Back on the same address in
    LE only, it still never connected; a NEW address was seen as new.
  - **A static random address pairs and then fails.** The box connected, bonded
    and asked for the services — and nothing answered, then the kernel dropped
    the idle link (reason 0x16): bluetoothd's ATT server listens on the PUBLIC
    address. The controller's public address is rewritten instead
    (`btmgmt public-addr`, `o2m-tv-remote-address.service`, after `bthelper`
    — which writes the factory one — and before bluetoothd). It does not
    survive a reboot, hence the unit; change it and the box must pair again.
  - **Pairing is done once on the box**: Settings → Remotes & accessories →
    Add accessory → "o2m remote". The report map is cached with the bond:
    adding a key to it needs a new pairing.
  - **The chip can fail to come up at boot.** The Pi 3's Bluetooth sits on a
    UART and its firmware load sometimes times out (`BCM: Reset failed
    (-110)`): hci0 exists, btmgmt lists no controller, and every tag that
    night does nothing (2026-11-01, the morning after a reboot; the daemon
    restarted 700 times against an adapter that was not there).
    `o2m-tv-remote-chip.sh`, run by the address unit, rebinds the UART
    driver until the controller answers — the first rebind was enough. A
    box in standby that no key reached then also failed with a meaningless
    `411 Length Required` (no screen id, so the lounge pairing POSTs no
    body); `play` now says the YouTube app did not start.
  - **bluetoothd forgets the box's subscription at every restart**, and the
    Pi reboots daily. A notification goes only to a client that wrote the
    CCC during THIS bluetoothd's life; the bonded box trusts the server to
    remember and never writes it again (captured: a reconnection, even a
    full Service Changed rediscovery, and not one CCC write). Every key was
    then "NOT sent: no box connected". With no subscriber the daemon writes
    the key straight onto the LE link as a raw ATT notification (HCI
    socket): the box's HID host listens to its report handles whatever the
    CCC says, and it woke from deep standby in a second. So the GATT
    handles are PINNED to the layout the box paired against (report 3 at
    0x0027): bluetoothd moved them on every daemon restart (0x0045).
  - **`is_stand_by` is not a verdict**: it stayed true with the box awake on
    its ambient screen and the TV on. And YouTube's first start after a
    wake took ~20 s, past the one screen-id question pychromecast asks at
    launch, so `play` re-asks for up to 40 s. Measured after both: tag to
    video 19 s, box awake.
- The NFC reader sends `add` on insert and `remove` on removal; a `toogle` from
  the page works too. The active state is in memory (`tvcast._active`), so
  neither gesture trusts it: an `add` always
  casts (the TV may have been closed with the remote since), a `remove` always
  closes YouTube (an o2m restart forgot the mark, and the video kept playing).

### 2. Smart patterns — a rule that resolves to tracks at fill time
| Pattern | What it draws |
|---|---|
| `auto:library` | the full AUTO mix (all sources, DL-weighted — see the selection section) |
| `auto_simple:library` | the AUTO mix, reduced set of sources |
| `auto_podcast:library` | the AUTO mix with podcasts mixed in |
| `spotify:library` | saved albums + artists |
| `spotify:library2` | saved albums + artists + liked tracks |
| `o2m:favorites` | O2M favourites (`spotify:favorites` is the legacy spelling, still honoured) |
| `newrecent:library` | recent library additions, drawn uniformly |
| `newnotcompleted:library` | started but never finished |
| `now:library` | what is usually played at this hour |
| `herenow:library` | daily habits (hour + library extract) |
| `albums:spotify` | a random saved album or artist |
| `albums:local` | a random local album |
| `podcasts:unfinished` | long spoken media already started, most recent first: episodes (RSS, Radio France) and, when longer than 10 min, videos and page items (YouTube, a channel's uploads, `web:` — Vimeo, Dailymotion…) |
| `podcasts:channel` | the episodes of this box's own feeds |
| `infos:library` | the scheduled news bulletin (see the two-clocks note below) |
| `rf:sujet:<keyword>` | Radio France episodes matching a theme or tag, refilled dynamically |
| `tag:<name>` | every track carrying that genre/tag (through its artist), drawn like an artist line — `_expand_pick`, from a random 2,000-track sample of the pool |
| `meta_podcasts` · `meta_infos` · `meta_radios` | every source of that category, across all boxes |
| `meta_all` | **ALL** — every category. A box holding ONLY this line (labels and directives aside) is a trigger: `/api/box` runs `toggle_all` for it instead of toggling the box, so an NFC card toggles everything on AND off, by the same rule as the Basic view's button and the remote's `/api/basic_all`. Mixed with other lines or included through `box:`, it only turns categories on, like the other `meta_` lines. An explicit `mode=remove` (also what deleting a box sends) leaves ALL alone |
| `recommendation:…` | live Spotify recommendations (legacy; the API has since been restricted) |

**A YouTube channel ADDRESS is not a line.** Mopidy-YouTube looks `yt:https://www.youtube.com/@x/videos` up to `[]`, and its `yt:channel:<UC id>` plays the channel's PLAYLISTS (curated, often other people's videos). A channel's own videos are the playlist whose id is the channel's with `UC` → `UU`. The Guided builder converts a pasted address to that line (`/channel/UC…` on the spot; an `@handle`, `/c/`, `/user/` through `GET /api/youtube_channel` → `webmedia.youtube_channel`, which reads the id off the page — with the `SOCS=CAI` consent cookie, or an EU request lands on consent.youtube.com). The dispatcher does not convert: a line typed raw stays what it says.

**The Basic view's mix alternates its types** (`interleave_tracklist`, 2026-10-21).
Each actuator's fill shuffles by popularity, which knows nothing of types: spoken
items carry no score and drew together — six or seven in a row at the head of an
ALL. After every `meta_fill` (a tile, ALL from the page, the remote or a `meta_all`
card), once two categories are queued, what follows the track playing is reordered
by the category of its owning box (`selection.interleave`: each category spread
evenly over the sequence, its own order kept, a random phase per category), so
equal shares alternate one for one and a small one is dotted through a large one. A
news item standing next keeps its place. Counts, not durations: an hour-long
episode and a song are one place each.

There is **no `meta_music`**: `meta_fill` handles the `music` category, but
`_META_PATTERNS` has no entry for it, so it cannot be written in a box. The BASIC view's
ALL as an object is `meta_all` above: `/api/basic_all` (the remote) and a `meta_all`
box both go through `O2mToMopidy.toggle_all`. **ALL switches off only when everything is on** — it is lit only then; unlit, a press turns on the categories still off and leaves the rest playing (until 2026-10-28 any category on made it switch all off, so ALL unlit with music alone on stopped the music). Offline, `offBasicAll` follows the same rule. The page's own button applies the same
rule client-side, category by category (`toggleBasicAll` → `/api/basic_toggle`).

### 3. Settings — read BEFORE the box is filled
These force what the dials would otherwise decide (`o2m_core/boxdirectives.py`):

| Line | Effect |
|---|---|
| `mood:calm` | one of `intense` · `calm` · `normy` · `happy` · `energetic` — the BASIC detents |
| `mood:0.3,0.8` | the precise `energy,valence` pair |
| `dl:7` | discover level, 0-10 |

They are read in a **pre-pass**, never in the dispatch loop: the fill settles its mood and
DL before serving any entry, so a `mood:` line placed after `auto:library` would otherwise
have had no effect on it and the order inside the box would silently change the result.

**Precedence**, ordered in time rather than ranked (`effective_mood` / `effective_dl`):
a dial gesture newer than the activation → a box directive (a matching time window beats an
unconditional line, whatever the order typed) → the box column (`option_energy` /
`option_valence` / `option_discover_level`) → the session default. Putting an object down is
itself a fresh intent and hands precedence back to the box, which is why the activation is
stamped at the API entry point and **not** in `box_action` — eight internal paths go through
that one (cascade includes, every reload, applying a mood).

**Cascades inherit.** An included box (`box:<uid>`) is part of the object you put down, so
it plays under that object's mood and discover level unless it states its own — the child's
directive or column still wins, inheritance only fills what it leaves unsaid. The lineage
is a durable map (`_box_parent`, child uid → parent uid), not a stack around the fill: the
question is asked again long after, when the dials refresh and when the end-of-track
recommendations pick what to add next to a track belonging to the child. It is resolved on
demand, so a parent whose mood sits under a time window that has since turned hands down
the new value; and it is forgotten when either box is deactivated.

**With several boxes active, "in effect" is only defined relative to a track** — the one
being played. `ambient_settings(track_uri, tlid)` resolves the box that owns it and returns
its effective `(energy, valence, dl)`; `GET /api/mood` reports the same box in
`effective_energy` / `effective_valence` / `effective_dl` / `forced_by`, falling back to the
first active box when nothing plays.

**The dials show the session's setting and move under a hand only** (`syncMoodDials`,
2026-12-23). The effective values used to be written into them, so with several boxes on
they jumped at every track. What the playing track's box imposes is a thin ring inside
the arc (`setDialLive`), a plain circle on the matrix (`moodLive`) and `live · <box>`
under the dials, all absent while nothing differs. A gesture sends only what was touched
(`_moodTouched`: `mood` and/or `dl`): sending all three made a Discovery gesture override
every box's mood too.

**End-of-track recommendations use that same ladder.** They used to disagree with the fill:
the DL came from the owning box's *column* while the mood came from the *session*, so a box
forcing `calm` filled calm and then had neutral tracks appended to it.

### 4. Labels and disabling
A `#` line immediately before a directive is its **human label**; a `#` in front of a
directive **disables** it. Anything unrecognised is kept verbatim as a raw line —
`parseBoxData` / `serializeBoxData` round-trip losslessly, verified.

### Time windows — any line can be gated
Inline, one line at a time:

    08:00-10:00 > infos:library
    18:00-23:00 > meta_radios
    22:00-02:00 > dl:2

Or as a **block**, opened by a window followed by a brace and closed by one:

    08:00-10:00 > {
      infos:library
      mood:calm
    }
    auto:library          <- outside the block again

Repeating the same window on six lines is where a typo lives, and the lines of a morning
belong together.

**The brace may also sit alone on the next line**, which is how most people write a
block (`18:00-09:00 >` then `{`). That form used to open nothing — the window gated an
empty payload, `{` was read as a stray line, and the whole block applied at every hour:
the install's "Auto music" played its evening and its daytime includes together, its
two moods overwriting each other (found 2026-10-04). A window line with nothing after
it is now the head of a block when a `{` follows; a lone `{` or a bare window is
dropped. `_iter_windows` is the one walk both `iter_lines` and `_is_gated` read. The
box editor shows this syntax under the content (`BX_SYNTAX_HELP`, "Line syntax"). An inline window on a line *inside* a block wins for that line, and an
unclosed block runs to the end of the data — the forgiving reading.

**The delimiters are explicit, and that is the whole point.** A first version used
indentation and it was wrong: `parseBoxData` trims every line, so opening a box in the
editor and saving it flattened the block and turned its gated lines into permanent ones —
worse than not working. Indentation is now decoration; braces survive a trim. Neither
character starts a line anywhere in the 150 existing boxes, so nothing can collide.

`iter_lines` resolves both shapes once, at the top of `tracklistappend_box`, so the
prefetch pools and the dispatch both work on plain stripped payloads — no prefix and no
block indentation left to trip a `startswith()`.

Start inclusive, end exclusive; a window whose end is not after its start **wraps midnight**.
The prefix is generic on purpose: gating the morning news is as useful as gating a mood.

**One budget per box, shared between its lines** (`o2m_core/boxbudget.py`, since
2026-10-06). Every line used to draw the box's full `max_results`, and both ways it
went wrong were invisible. Three playlists made 90 candidates for 30 places, and
`add_tracks` keeps the FIRST 30, before any shuffle, so the first playlist took the
whole box and the others gave nothing. And an included box filled with its own quota
on top of the parent's: a cascade served one quota per source (measured 11 → 17 → 21
for one, two, three sources; "Auto music" about 90 for 30).

Now each line that draws several items (playlist, album, artist, `tag:`, feed, `web:`,
a pattern, `box:`) gets an equal share of what is left, and a shortfall rolls forward
to the lines after it. A line naming ONE item (a track, an episode, a stream) reserves
its one place up front. Measured on o2m_1: "P Cool Pop Electro" (3 playlists + 2 tags)
6 / 6 / 6 / 6 / 6; "Auto music" in its evening window 31 for 30, where it was about 90.
- **`box:` passes the share down** (`box_action(sub, max_results=share)`), and the
  child fills its own lines within it. The share is remembered (`_box_share`), so a
  child rebuilt alone by a mood change comes back at its share, not its full quota.
- **Not when borrowing.** `tracklistfill_auto` reads the `incoming` / `new` box for a
  candidate pool the mood pick draws from, oversampled on purpose. Splitting it would
  only shrink the choice, so there (`attribute_to` is another box) every line still
  draws the full pool, and feeds and pages keep their old rolling budget.
- **Switching a cascade off switches off what it switched on** (`deactivate_box`,
  recursive). Until 2026-10-06 only the parent's own tracks left: "Auto music" off kept
  its two included boxes and their 20 tracks. A box that was ALREADY on when the
  cascade included it was put down on its own and stays (`_cascade_owned` records
  the difference at include time).
- **Mopidy keeps playing a track removed from the tracklist**, so a removal must
  never leave one playing. `box_action_remove` stopped the current track only when
  it saw it was the box's, reading it once, and two boxes switched off in the same
  second read it before the `play()` the first had issued: the tracklist came out
  empty with a track still playing. It also defaulted `next_tlid` to the removed
  track, and replayed it when nothing followed. Now `next_tlid` defaults to none,
  and `_stop_if_playing_outside_tracklist` checks after every removal: the track
  that now stands where the removed one stood, or stop.

**Two clocks, and they must not be confused.** Windows and the `infos:library` bulletin
grid are read in LOCAL time (`boxdirectives.local_now`: the process timezone when the
deployment sets TZ, else `Europe/Paris` explicitly — every instance's compose is its own
file and cannot be relied on). Listening HABITS (`now:library`, `herenow:library`, the
`common` bucket, `day_time_average`) are read in UTC via `O2mToMopidy.stats_hour`, because
`read_hour` is written in UTC across 100k+ rows. They agreed only by accident while the
containers ran on UTC; setting a timezone without splitting them would have offset every
habit query by two hours. Anything DISPLAYED from a stored timestamp goes through
`boxdirectives.to_local` — the database keeps UTC, the reader reads local — rather than
growing a third definition of local time next to those two.

Window-aware scanning matters elsewhere too: a window says WHEN a line plays, not whether
the box refers to it, so the catalogue warmup and the directory listings strip the prefix
before matching — otherwise a gated feed would stop being pre-cached.

## Activating an object: an album or an artist, with no box behind it

A box is a durable thing — an NFC uid and a row in `box`. An album is not; it has
only its uri. But **nothing that happens after an activation is driven by that row**:
the fill, the mood and discover-level ladder, the anti-repeat cooldown, the
ownership tag (`_track_info[tlid]['box_id']`) that lets a deactivation remove
exactly the tracks it added — all of it is driven by a `Box` OBJECT. So an object
is activated by building that object and nothing else: **a Box that is never
saved**, in **`o2m/o2m_core/virtualbox.py`**, with `test_virtualbox.py` beside it.

The pattern predates the feature: `apply_mood_settings` already fills from an
unsaved `Box(uid='auto_sim', data='auto:library')` when nothing is active. And
`spotify:album:…` / `spotify:artist:…` were already first-class box lines, handled
by `_expand_pick` (popularity, mood, cooldown) in `tracklistappend_box`. The whole
feature is therefore **one module, two endpoints and a mosaic** — the engine is
untouched.

### The uid namespace is load-bearing, not cosmetic
`DatabaseHandler.get_box_by_uid` **creates** a box for any uid it does not find,
which is right where it comes from (an unseen NFC tag IS a new box) and wrong
everywhere else. A virtual uid reaching a uid-keyed path would open a junk row per
tap, and there is a quiet one: `/api/track_info` resolves the name of the box that
owns the playing track. So virtual uids are `obj:<uri>`, `get_box_by_uid` returns
None for them rather than creating, `find_box_by_uid` is the non-creating lookup
every read-only path uses, and `O2mToMopidy.box_label` is what a display asks.
Same class of bug as the 15 `Track` rows on dead CDN urls — measured after: 148
boxes before and after, 0 `Track` rows on an `obj:`/`box:` uri.

### Album and artist fill differently, and that is the answer, not a shortcut
An **album** is asked for by name: tapping its cover means "play this record", so
it takes the basic path (`option_sort='asc'`) — the raw uri, which Mopidy resolves
whole, in order. An **artist** is a body of work (87 cached tracks on average here,
up to 314); served whole it would BE the tracklist, so it goes through the smart
path, exactly like a box line pointing at the same artist.

That order had to be defended once: `add_tracks` re-shuffled whenever more than one
box was active, ignoring `option_sort` — and `mopidy_box` joins `activeboxs` on its
own as soon as a track plays, so the second box is always there. An explicit
`asc`/`desc` is the one statement a box makes about sequence; the shuffle in
`one_box_changed` already excluded the two and this one had drifted from it. Six
stored boxes use `asc`/`desc`, and for them this was a latent bug.

### Endpoints
- **`GET /api/object_toggle?uri=…&name=…&mode=toogle|add|remove`** — deliberately not
  `/api/box`, which is uid-keyed (see above). `name` is what the mosaic already has on
  screen, so the fill does not re-look-up what was just displayed.
- **`GET /api/active_objects`** — what is lit in the whole column in ONE call: the
  active objects (`items`) and the uids of the active stored boxes (`boxes`). The
  boxes LIST asks per box, which is fine for a dozen rows and would be hundreds of
  requests across three mosaics. Internal boxes are left out: `mopidy_box` joins
  `activeboxs` by itself as soon as a track plays, is not pinned and has no tile, so
  reporting it would be an implementation detail dressed as a state.
- `GET /api/library_browse?kind=albums|artists` is now paged (`limit`/`offset`,
  `has_more`), cap raised to 500: the mosaic asks for the whole library at once
  because its filter field has to search what is not on screen.

Everything else follows for free, and was verified live: deactivation removes
exactly the object's tracks (30 → 0), Music OFF in the Basic view sweeps it up
(`meta_remove` treats an uncategorised box as `'other'`), the details panel reads
**Source: Album · <name>** from the `library_link` `add_tracks` already derives, and
end-of-track recommendations lean on the artist because `get_track_recommandation`
branches on `'album' in data`.

### The column's views and its die (`o2m/static/objgrid.js` + `objgrid.css`)
The Boxes column has **six views**, switched at the left of its toolbar: the boxes
**list** as it always was (its tab hidden for now, the code kept — `HIDDEN` in
`objgrid.js`), the same boxes as a **mosaic**, then **albums**, **artists**,
**tags** and **channels**.

**Channels** are every podcast feed, Radio France show and YouTube channel the
boxes name (`list_channel_objects`, `/api/library_browse?kind=channels`), each
activated as an object like an album: its "uri" is the box line that plays it
(`podcast+<feed>`, `rf:show:`, `yt:playlist:UU…`), virtualbox kind `channel`,
`option_sort='asc'`, and `option_type` `podcast` or `info` — the tile passes
`type=info` when a news box names the channel, because the stats file episodes
under the box's option_type and the Basic view lights by it. The eye opens the
channel view (`openPodcast`). A YouTube PLAYLIST is one too (`yt:playlist:PL…`, or
its address written as a line, 2026-11-04), with the same Skip intro and Volume boost.
Its videos are other people's, so `Track.channel_id` keeps naming their own channel
and **`ChannelVideo`** (migration **v38**) says which playlists hold them, written when
the view is opened; `_channels_for` reads both and the largest setting wins. A video
added to the playlist since is reached at the next opening.

**Which channels the boxes name is an index on `PodcastChannel`** (migration
**v34**: `box_line`, `label`, `spoken_type`, `in_boxes`; YouTube channels are rows
of kind `yt`, keyed by their line), so the listing, the per-channel settings and
the picture are one object. The box lines stay the truth — the columns are only
ever written by `sync_box_channels`, never by hand. It runs at the head of every
listing (`list_channel_objects`, `list_podcast_channels`, `list_youtube_channels`,
the channel search) but scans only when an md5 of every box's uid, data and
option_type moved — a few ms otherwise — which also catches a box written by
o2m_0 on older code or in phpMyAdmin. A row no box names any more loses
`in_boxes` and keeps its settings and episodes. The catalogue warmup stores each
feed's picture (`_feed_head`: `<itunes:image>`, else `<image><url>`); YouTube
channels have none yet.

**A YouTube VIDEO points at its channel too** (2026-10-20). Mopidy-YouTube names
the channel as the video's artist (`yt:channel:UC…`, "Name (Channel)");
`_fill_spoken_meta` stores its uploads line in `Track.channel_id` and registers the
row (`register_yt_channel`), so the channel's Skip intro and Volume boost reach
every video, whatever playlist it came from, and the header names the channel.
Mopidy gives no date: `webmedia.youtube_published` reads it (yt_dlp, ~2 s, no
format resolution) on a background worker, one a second. A spoken item no longer
takes a music lifecycle when `add_tracks` opens its row (it was filed `new` until
played). In the page, an artist link `yt:channel:UC…` opens the channel view.

**Tags** are the genres the enrichment put on artists (`ArtistGenre` — `TrackGenre`
is empty), ranked by the tracks they reach (`get_top_tags`, noise tags left out,
memoised 10 min in `/api/library_browse?kind=tags`). A tag activates exactly like an
artist: its "uri" is the box line that plays it, `tag:<name>`, which is also the
virtual box's data (`obj:tag:<name>`); the tile's eye opens the same view a tag chip
does (`openTagSearch`). A mosaic rather than more rows because these are chosen by their cover
— 248 album names in a third of a screen is a directory, 248 covers are a shelf.
Its own pair of files rather than more of `mood.html`'s inline script and of
`mood.css`'s 2 300 lines; loaded in `<head>` like `ds/o2m-marks.js`, and for the
same reason (`init()` runs synchronously at the end of the inline script).

**The AUTO button is gone, and with it the third live-mode flag.** `isAutoMode()`
now reads `moodSessionActive || autoBoxActive` — both decided by what is actually
playing. The removed `autoToggle` was a persisted manual switch that only ever
restated them, and the row it sat on is the toolbar now.

**At the right of that row, one die — "one at random".** The glyph alone, unframed,
in the tabs' exact 28×26 box so the row reads as one set of controls; it keeps their
transparent border, which is what holds the alignment, and what tells it apart is
that it never takes the active state — it acts rather than selects. It activates one
element of whatever view is open, drawn only from what is NOT already on:
activating something already playing is a no-op the user cannot tell from a broken
button, and turning it off would be the opposite of what a die is for. In the list
view it calls `toggleBox` on the existing row (a click there now opens the detail);
in a mosaic it resolves the tile FIRST — so the pick pulses while it fills, exactly like
a tap on that tile — then goes through the same toggle. It scrolls the winner into
view **only in the list**: a mosaic sends what is active to the head of the grid,
so scrolling to a tile would be scrolling to where it is about to no longer be.

**On desktop the toolbar and the filter stay put while the mosaic scrolls; on a
phone they scroll away with it — and that is not a breakpoint tweak around one
behaviour, the two sizes want different behaviours.** On a wide screen, picking a
view or typing a filter is what you reach for AFTER scrolling a shelf of covers, so
having to scroll back up is the problem sticky solves. On a phone the open
section gets what is left of a short screen, and freezing two rows at the
top of it spends a third of the covers you can see on controls you use once — it was
tried and it is worse. Two things make the desktop half work, both load-bearing: the
scroller there is `#boxes-panel` with the column header sticky INSIDE it, so the
toolbar starts below a header whose height is **measured** (`--og-label-h`, a
ResizeObserver in `objgrid.js`) rather than assumed — it changes with the theme's
type, and a wrong guess shows either a strip of scrolled content or an overlap that
eats the header; and both bars **bleed to the scroller's edges** with a negative
margin won back as padding, since a sticky box only paints itself and tiles would
otherwise scroll visibly through the 12px gutters. They paint `var(--bg)`, like
`#boxes-panel-label` — including in the `bulletin2` skin, where that token is
translucent on purpose so the picture shows through every surface at once.

Other points worth knowing:
- **Three states, three registers.** Filling → the same `basic-pulse` as a box row
  and a Basic actuator. Loaded → an accent frame and a corner tick (a cover cannot
  carry the boxes list's coloured square), **and the cover drops to greyscale**: the
  page is black and white and the artwork is the only colour in it, so spending that
  colour is what "this one is in the tracklist" costs — and it survives a glance
  across a shelf of covers in a way a 1px border does not. A name-as-cover tile has
  no colour to spend, so it takes the accent instead, like the list's active row.
- **One request paints every view, and it is the only place the active state is
  read** (`OBJGRID.paint`, fed by `refreshActive`). The list used to ask
  `/api/box_activated` once per box on a **ten-minute** timer while the mosaic read
  `/api/active_objects`, and that is where the drift came from: a box activated by
  an NFC tag, by the Basic view or by the server itself (the auto box a mood apply
  lights, the watchdog's reload) sat wrong on screen for minutes, and the two views
  could disagree with each other because toggling from one never told the other.
  Now: one answer paints the tiles AND the list rows, on a 10s clock beside the
  now-playing poll, plus on every toggle and every view switch — 28 requests to
  learn something late became one request that is right.
- **A toggle takes the server's word.** `/api/box` fills the tracklist before it
  answers, so its reply describes a settled state — no 200ms wait and no guess
  afterwards — and it can honestly say `No action` when the box was already in that
  state because something else activated it. Both views used to assume the
  opposite, which is how a row could announce `▶` for a box it had just failed to
  change. `data-auto` moved to render time for the same reason: whether a box's
  name says "auto" is a property of the row, not of whether it is active.
- **What is on comes to the head of the grid**, in all three mosaics, and drops
  back into its place in the listing when it is released; a full-width rule breaks
  the line between the two groups, and hides itself when one side of it is empty
  (`syncSplit`) — a separator with nothing beyond it separates nothing. Two
  decisions carry it. It is **CSS `order`, not a reordered DOM**: the markup stays
  in library order, so the filter, the random pick, `scrollTo` and every lookup
  keep addressing the same elements. And the move is **FLIP** — measure every
  tile, change the order, measure again, apply the difference back as a transform
  and release it — because a reordering that is not animated is not a reordering:
  a cover that teleports is a cover you have to find again. Only `transform`
  transitions, never a layout property, which is what keeps it smooth with 248
  tiles. Whether anything moves is decided **before** touching the DOM, from
  `state` against the current classes: measuring is what forces a layout flush,
  and `paint` runs on a 10s poll that usually has nothing to report.
  `prefers-reduced-motion` skips the whole thing.
- **Settings → Appearance → Boxes column → "All that is on"** (per device,
  `o2m-og-all-active`) heads each mosaic with the active items of the OTHER kinds
  too — boxes, albums, artists, tags side by side — as tiles of their own kind
  (`og-foreign`, `foreignRows` in `objgrid.js`), which toggle and open like at
  home. A box needs a name where no box listing is loaded, hence `box_info` in
  `/api/active_objects`; an object's cover comes from its own listing, fetched
  quietly the first time one is needed. Off by default.
- **Where the name goes depends on what the tile IS.** An album is recognised by its
  sleeve, so its name is a caption under the square. A box is never a picture one
  knows — it is only its name — so the name goes IN the square: set large when there
  is no artwork (`og-art--text`, clamped to four lines), laid OVER the artwork when
  there is (`og-cap`). Either way the caption below is dropped (`og-tile--named`)
  rather than printed twice, and the full name lives on the tile's `title` for what
  the square has to clip. A generated mark stood there first and it failed the one
  view that needs reading rather than recognising: **no box carries an `image_url`**,
  so the whole boxes mosaic was a wall of abstract marks under 12px captions. A box
  tile also shows no `sub`: `option_type` is an internal lifecycle word that would
  read as the tile's subtitle.
- **One type, one size, one alignment, one colour, in both cases.** Two box tiles
  side by side, one with a picture and one without, have to read as the same object,
  so everything typographic — colours included: muted at rest, text on hover, accent
  when active — is declared once for `.og-art--text, .og-cap`, and the overlay fills
  the same box: same 8px start, same four-line clamp, same top-left start. It is
  **sized against the TILE** (`cqw` with a fixed fallback), so the same name holds at
  three per row on a phone and four in a third of a desktop.
- **Over a picture, two layers of the theme's own ground** (`var(--sheet-bg,
  var(--bg))`, `--sheet-bg` being there for the `bulletin2` skin whose `--bg` is
  translucent): a light **veil** over the whole square (35%, which also lifts the
  picture as the first version's 45% veil did), and a **band** under each line of
  the name (`.og-cap-txt`, inline with `box-decoration-break: clone`), run in from
  the tile's left edge, at `--cap-alpha` (52%, bulletin2 56%, Mono/Overprint 58%).
  The caption line height (1.3) lets each line's band carry vertical padding and
  only TOUCH the next — overlapping translucent bands draw a darker stripe. The band
  must be the ground: the ink is the text cover's, chosen for that ground (a black
  bar in Mono would swallow its near-black accent).
  **Known and accepted** with the same colours: muted ink is a mid tone, so over the
  worst pixel a picture can put under it (white in a dark theme, black in a light
  one) no translucent band holds AA — 2–3.5:1 in dark and Bulletin, ~1.5:1 in
  Mono/Overprint, whose muted grey is 2.8:1 on its own plain ground already. A pass
  that gave the caption its own ink (full `--text`, an accent band when active)
  held 4.5–6:1 everywhere and was dropped (2026-10-04) because a box then read
  differently with and without a picture; raise `--cap-alpha` before reaching for
  that again. **No halo** behind the glyphs — tried, it reads as a second mark.
- **The name's ink is `--og-ink`**: the theme's `--muted`, except Mono/Overprint
  (`#707070`, 4.9:1 on white — their muted is 2.8:1) and Invert (`#8f8f8f`, 6.0:1 —
  its muted is 4.4:1), which sit where dark and Bulletin's muted already do (6.2,
  6.5). Scoped to the tiles: elsewhere muted keeps meaning "secondary".
- **The details eye moved to the top RIGHT.** It never hides on touch, and a named
  tile sets its name from the top-left corner — it was sitting on the first word of
  every box in the mosaic.
- `#boxes-wrap` and `#obj-grid-wrap` both carry an explicit `display`, which beats
  `[hidden]`'s UA rule — without the two `[hidden]` rules the mosaic renders *under*
  the boxes list instead of replacing it.
- **A fixed count per row — three, or four from 440px of GRID — not a minimum tile
  width.** `auto-fill` held the tile size steady and let the count drift with the
  column, so the mosaic never looked the same twice; the tile now takes whatever
  width the count leaves, which is also what makes the name-as-cover sizing
  predictable. **The switch reads the column's width (a container query on
  `#obj-grid-wrap`), not the screen's**: the column is a third of the screen, so a
  landscape tablet (1180px → ~370px of grid) and a small laptop are the same case,
  and the 1025px screen breakpoint that stood there gave both four covers of ~90px,
  smaller than a phone's three (~115px). Four starts around a 1440px screen.
- **One sentence says what is active — `2 boxes · 1 album` — and both views show it
  character for character** (`activeSummary`, fed by `OBJGRID.activeCounts`). They
  used to count different things and neither said which, so they disagreed in three
  ordinary situations, all reproduced on this install: a plain library box — and
  **19 of the 28 pinned boxes are of a kind the Basic view's four actuators do not
  represent** — read `1 box` in Full and `0 boxes` in Basic; an activated album read
  `1 album` in Full and nothing at all in Basic; a cascade read 3 against 2. One
  counted rows lit in a list, the other summed the sources its own actuators knew
  about, and the only true answer — what the server actually holds — was shown
  nowhere. That is now the one both read. Counting boxes from the server rather
  than from the list also fixes a box activated by an NFC tag and never pinned: it
  has no row, and a count that can only see what it renders is a count of the
  rendering. An album is still named an album: it fills the tracklist like a box but
  is not one, and this line is the only place the interface says so.
  **A cascade's children are counted apart**: putting down one object that includes
  four others reads `1 box +4 inc`, not `5 boxes` — `/api/active_objects`
  returns `included` (active boxes whose `_box_parent` is active,
  `included_box_uids`), and `activeCounts` subtracts them.
- **The four Basic actuators show what is ON, not what their own boxes are**
  (`active_categories`, sent as `on` by `/api/basic_boxes`). A tile used to light
  only when one of the PINNED boxes of its category was active, so on 2026-10-04 an
  install playing a cascade of four playlists read Music off and Radio ON. Now every
  active box lights the tile that would switch it off, `other` (a playlist box, an
  album, a cascade's child) counting as music — the rule Music OFF already used to
  sweep; `meta_remove` sweeps every live box of its category, and ALL reads the same
  set. A tile with no box of its own but lit can still be switched off.
  **Classification** (`_box_category`) ignores `#` lines and time-window prefixes
  (`_content_lines`): a disabled `#http://…aac` left in a playlist box made it a
  radio. An `auto:` line makes a box **music even when it also includes boxes** —
  the install's only auto box gained time-windowed `box:` includes and had vanished
  from Basic, leaving Music nothing to drive. The mood apply therefore excludes
  cascades by asking `_is_cascade`, no longer by their category being None.
  Verified across the 148 boxes: exactly those two change category.
- **One box with a picture gives a texture to every box** (`backfillBoxImages` in
  `objgrid.js`). Half a shelf of photos and half of bare names read as two kinds of
  object, so once ANY pinned box has an `image_url`, each one without gets the design
  system's **`dots` cover** (`O2M.cover`, `ds/o2m-marks.js`), drawn with the theme's
  ring ramps so it takes the theme's colours everywhere, at **35% opacity** (50% on
  hover/active) — a texture under the name, not a picture. While no box has a
  picture, the mosaic stays all text. **Tried first, all louder than the photos
  beside them** (2026-10-04): the Basic view's waves, one per box then one per
  theme; then one cover shape per box kind (bullseye, pills, arcs, four discs) —
  only the dots sat quietly enough. `/api/box_favorites` still carries `kind`
  (auto · library · podcast · info · radio, from `_box_category`), unused by the
  covers now. Display only — nothing is written to the box.
- Tiles are not `.box-btn`, so `recomputeAutoBox`'s `/auto/i` test on the label
  cannot see them — an album called *Autobahn* does not light the live mode.

## A box's picture: stored in the database, reduced by the browser

`Box.image_url` (v13) could only point at a picture hosted elsewhere. A box can now
carry a picture of its own — chosen, pasted or dropped in the box editor and the
creation wizard (`bxImageField` in `mood.html`) — and **where it is stored is decided
by who reads it**: o2m_0, o2m_1 and the Raspberry Pi share one database but not one
disk (each instance has its own `./o2m`, the Pi no volume), so a file written beside
one instance would show on that one only. The bytes therefore live in **`BoxImage`**
(migration v28, `MEDIUMBLOB` — peewee's `BlobField` is a MySQL `BLOB`, capped at
64 KB), and the box points at one through its ordinary `image_url`:
`/api/box_image/<sha1>`. No column on `box`, so listing the boxes never drags the
pictures along, and external addresses keep working.

- **The server does no image work.** The browser downscales to 640 px and re-encodes
  (WebP, else JPEG on a white ground), which also drops the EXIF and its GPS tag.
  `o2m_core/boximage.py` only checks: JPEG, PNG or WebP by their first bytes (the
  Content-Type is not trusted; SVG is refused — a document that can carry script, on
  our own origin), at most 300 KB. No Pillow in the image, none needed.
- **Addressed by content**: the same upload twice is one row, and a url never changes
  meaning, so `GET /api/box_image/<sha1>` is served `immutable` with `nosniff`.
  `POST /api/box_image` (the body is the picture) is edit-locked like `/api/box_edit`.
- **Upload on pick, attach on Save.** The preview is the stored picture in the
  mosaic's own square; a picture never saved (a cancelled edit, an abandoned wizard)
  is deleted by `sweep_box_images` at startup once 24 h old and referenced by no box.
- An instance that has not pulled this shows a broken picture for such a box: the url
  is relative and answered by the instance serving the page.

## A box's mood: where its content sits on the energy/valence plane

The box editor ends with **Mood of the content** (`bxMoodSection` in `mood.html`,
`POST /api/box_mood`, `o2m_core/boxmood.py` + `test_boxmood.py`): the average
energy/ambiance of the box's tracks, the radar with the DL 5 circle around that
average, and the tracks listed from the most divergent to the closest.

- **It reads the content being edited**, unsaved lines included, and **the cache
  only** — playlists, albums, artists, tracks, `tag:` (the same lookups the fill
  uses). Resolving the box instead would have measured `auto:` lines too, but every
  mood-driven line would then follow the CURRENT dials. Rules, feeds, streams and,
  for now, **included boxes (`box:`)** are listed as not measured.
- **Each line weighs the same** in the average, split between its tracks — the box
  budget gives each line an equal share, so that is what the box plays; a per-track
  mean let a 300-track artist drown the playlist beside it. Over 400 measured tracks
  a line is sampled.
- **The radar is the Full view's** (`paintMoodRadar`, which `drawMatrix` now calls
  with its own state): the tracks as its popularity-grey dots, the average as its
  target, DL 5 as its circle (σ = 0.30, the selection's own mood radius).
- **"Use as box mood"** only fills the Energy / Ambiance fields (`option_energy` /
  `option_valence`); storing it is the Save button's decision, like any field.

## Close to: tracks proposed for a box, boxes proposed for a track

What is listened to files itself nowhere: 4,209 of the 7,029 tracks finished twice were in no
known playlist. O2M proposes, the listener files (2026-12-26). `o2m_core/boxnear.py` compares
(pure, `test_boxnear.py`), `database/nearby.py` reads, `engine/nearby.py` answers,
`static/nearby.js` + `nearby.css` show it.

- **On a box's page** (`GET /api/box_nearby?uid=`): up to five tracks finished twice or more,
  filed nowhere, one per artist. **In a track's details** (`GET /api/track_nearby?uri=`), row
  *Close to*: up to three boxes, for a `new` or `incoming` track only. One that has its place is
  not asked about; an inbox (a playlist only `new` / `incoming` boxes name) is not a place.
- **Which boxes** (`is_near_box`): typed `library`, and not a mix (`box:`, `auto`, `meta_`). For
  a track, the pinned ones; two that fill the same playlist are one answer.
- **Tags lead, the sound corrects** (0.80 alone, 0.67 alone, 0.81 together, where 0.5 is chance).
  **Boxes are compared on the raw score**, zero being the bar: set against each box's own tracks,
  small loose boxes took everything (right box first 34% of the time, against 58%).
- **Where an accepted track goes** (`accept_for_box`, the user's rule): the box's first playlist
  that is ours to write, a menu when there are several, else a line of the box. It then
  leaves the Incoming playlist and becomes `library` (`_has_its_place`), a `new` one too, or a
  few more plays would send it to Incoming.
- **"Not here" is for that box** (`BoxRefusal`, migration **v41**), unlike a dislike.
- The corpus and the boxes' profiles are kept 30 min (`_NEAR_TTL`): 1 to 2 s the first time,
  0.1 s after. A track with no tags gets no proposal (a quarter of them).

## Duplicate tracks: one recording under several uris

Spotify publishes one recording on an album, a compilation, a deluxe or regional
edition, each with its own track uri, and o2m keys everything on the uri — so a
song's plays were split between rows. Found on "Rachid Ouiguini": 57 reads on one
uri, 13 on the other, and the panel said "last played 2 weeks ago" while the other
version had just played. On 2026-10-11: **686 groups** with at least one played.

- **Proposed, never merged automatically** (`o2m_core/duplicates.py`, pure, with
  `test_duplicates.py`): same normalised title (release decorations such as
  "- Remastered 2009" dropped), same MAIN artist, lengths within 3 s. A live take
  or a re-recording can pass all three, so a person decides on the **Duplicates page** (`/duplicates`, `static/duplicates.html`, linked from the Stats footer)
  (`GET /api/duplicates`, `POST /api/duplicates/merge|unmerge|dismiss`, the writes
  edit-locked). "Not duplicates" is remembered (`DuplicateDismissed`, keyed by the
  sorted uris, so a new version joining the group proposes it again).
- **A merge is an alias, not a deletion** (`TrackAlias`, migration **v31**): the
  kept row receives the summed counters (latest date and play sequence, a like on
  any version, completion weighted by reads), the others' `stats_raw` rows are
  re-pointed to it, their own counters zeroed, and from then on
  `get_spotify_uri` reads them AS the kept uri — so their future plays, likes and
  panel land on it. The selection pool gives the pair one ticket and judges the
  merged-away uri by the kept row's stats (`_selection_pool`). Spotify playlists
  are untouched: a playlist still holds whichever uri it held.
- **Certain duplicates merge by themselves: same ISRC** (`Track.isrc`, migration
  **v32**; `auto_merge_duplicates`, at every start and from the page's button,
  `POST /api/duplicates/auto`). Spotify publishes one disc several times — per
  market, per distributor, reissued unchanged — and plays a track under whichever
  id is available where you are (relinking), so the playlist holds one uri and the
  play is reported under another. The ISRC is the recording's own code: equal on
  both. Only the members of a PROPOSED group are asked (one `GET /tracks/{id}`
  each — the batch `GET /tracks?ids=` answers 403 to this Development-mode app),
  paced 1 s apart, **100 per run**, stopping at a 429; '' records "Spotify has no
  code". The cap is the lesson of the first run: 600 calls got 517 in and then a
  `429 QUOTA_EXCEEDED` with a **17 h Retry-After for the whole app** — a
  Development-Mode app has a request quota, and every instance shares the app, so
  all their Web API calls (likes to Spotify, playlist writes, search, library
  sync) stopped with it; playback, on other identities, did not. A dismissed group is never auto-merged. One run at a time across the
  instances (CacheMeta `duplicates_auto_at`, 1 while running).
- **Undo** (`unmerge_track`) restores the version from the snapshot stored on its
  alias (counters and the ids of the play-log rows moved) and takes its counters
  back off the kept row; plays made since the merge stay where they landed.

## `web:<url>` — the media a web page holds (experimental)

Every other box line names something to play. `web:` names a **page** and asks what is
playable inside it, which is a different act: the answer is not in the line, it is on
the other side of a fetch, and it changes when the page does. It exists because a great
deal of what one wants to listen to is not published as a podcast — a film on its own
site, a replay listing from a ministry, a conference buried in a resource page.

All of it lives in **`o2m/o2m_core/webmedia.py`**, with `test_webmedia.py` beside it.

### The prefix was `xp:` for a few days, and that was a naming mistake
`xp:` named a **phase**, not a thing — and a phase name outlives the phase, especially in
a `Track.uri`, which is the primary key and something a person also types into a box. It
was renamed while the whole footprint was four rows, one box and two channels: the only
moment it was free, because a later rename is a non-additive migration on a key, against a
database o2m_0 and o2m_1 share.

`web:` rather than `media:`, for two reasons. **Everything** o2m plays is media — a
Spotify track, an episode, a stream — so `media:` says nothing about what distinguishes
this line, while every other prefix names a PROVENANCE (`spotify:`, `yt:`, `podcast+`,
`rf:show:`). And the line wears two hats: a PAGE to read and a MEDIA to play — `media:<a
film's home page>` would simply be false half the time. `web:` is true of both, and is
already the word the code uses (`PodcastChannel.kind='web'`, `resolve_uris` → `kind:
'web'`, the row's globe icon, its "web page" tag).

**`xp:` is still read, and never written again** (`webmedia.LEGACY_PREFIX`): `is_web_uri`
and `media_url` accept both spellings, `_SPOKEN_URI_RE` matches `^(?:web|xp):`, the
dispatcher and the editor regexes take either, and `resolve_uris` looks a legacy line up
under the migrated `web:` row so it is still NAMED. Rows and box data were rewritten in
place (history carried: a 3-play, 629 653 ms-deep row came through intact).

### Two steps, cached apart, because they age at completely different rates
1. **Discovery** (`find_media`) — the page, fetched once and parsed. A page changes over
   days: memoised **6 h**.
2. **Resolution** (`resolve_stream`, yt_dlp) — one media reference turned into bytes a
   GStreamer pipeline can open. Memoised **30 min**, and less when the url says so.

That split is not tidiness. The signed url Vimeo hands back carried an expiry **5.8 hours
out** (measured), and these items run an hour each — a tracklist filled at six o'clock
would hand a dead url to its fourth track. So resolution is **late**: it happens in
`_resolve_uri`, at `tracklist.add`, the same choke point that substitutes `local_uri`.
`_expiry_of` reads the epoch most CDNs park in their signature and refuses to serve a url
within `_EXPIRY_MARGIN` (10 min) of it — guessing too short costs a re-resolution,
guessing too long costs a track that dies mid-play.

### The uri that lasts is not the url that plays
`web:<media page>` is stable and is what carries the resume position, the cooldown and the
stats; `https://skyfire.vimeocdn.com/1789511813-0x…` is valid for an afternoon.
`_played_to_canonical` maps one back to the other — the same dict a downloaded Spotify
track already needed, for the same reason: Mopidy reports playback against the uri it was
handed, and stats must land on the stable one. (It was `_local_to_spotify`; the name
described half of what it now holds.)

**One spelling per media** (`canonical_media_url`), because the uri IS the identity: a
page was observed carrying `dai.ly/xamdswq` and `dailymotion.com/video/xamdswq` for the
same video, which would have been two histories of half a listener each. Player chrome
and campaign parameters are dropped — but by **denylist, never allowlist**: Vimeo's `h=`
is the unlisted-video hash, and without it the video does not exist.

### Discovery routes to the existing schemes; `web:` is what nothing else can carry
| Found on the page | Comes back as | Played by |
|---|---|---|
| a YouTube link or embed | `yt:video:<id>` | Mopidy-YouTube (which has its own cache) |
| an `<audio>`, a bare `.mp3`/`.m4a`/… | its own https url | mopidy-stream |
| `<link rel=alternate type=rss>` | `podcast+<feed>` | the whole podcast subsystem |
| Vimeo, Dailymotion, SoundCloud… | `web:<url>` | o2m, via yt_dlp |

`_PLATFORMS` is not a statement about what yt_dlp can do (some 1800 sites) — it is about
what a page link is allowed to drag into a tracklist. Without it, every share button and
footer link becomes a candidate track.

The page is registered as a **`PodcastChannel` with `kind='web'`** and each item points at
it through `Track.channel_id`. That is not bookkeeping: it is where the Referer lives.

### The Referer is tried SECOND, and both halves of that were measured
* **Vimeo requires it.** An embed-only video — what a film's own site uses — answers
  *"Cannot download embed-only video without embedding URL"* to every direct request, and
  hands over the film when the embedding page arrives as `Referer`.
* **Dailymotion refuses it.** The identical canonical url resolves plain and answers
  *"No video formats found!"* the moment one is attached. Reproduced three times running,
  alternating on the same video.

So neither "always" nor "never" is right, and a per-host table of who wants one would
simply be wrong about the next platform. `resolve_stream` asks plainly and retries with
the page: one wasted request on embed-only videos, once, and nothing to keep updated.
**This cost half a day of misreading it as rate-limiting** — the failures looked like
throttling because they followed successes.

### A page can simply refuse, and that is an answer, not an absence
uved.fr answers every client — plain, browser-UA, Googlebot, `facebookexternalhit` alike —
with a CrowdSec javascript challenge: HTTP 200, 296 KB, no media. Solving that means
running a browser, so `find_media` reports it instead: `reason` is a code to branch on
(`challenge` | `unreachable` | `not-a-url`) and `error` the sentence to show. **Both empty
means the page was read**, and an empty `items` then honestly means it holds nothing
playable — a different answer from a refusal, which must never be reported as the same
thing.

The cache follows that distinction: a challenge and a parsed page are stable facts about
the page and are cached; a timeout or a 502 is an accident of the minute and is **not** —
remembering it for six hours would turn one bad moment into an afternoon of a box silently
missing its page. A refused *extraction* is remembered for 5 min (`_TTL_FAILURE`), not to
spare the platform but to spare the box: without it, an unextractable item is re-asked on
every fill, each ask a live round trip on the path filling a tracklist someone is waiting for.

### Where it plugs in
* **Box line** — `web:<url>`, dispatched in `tracklistappend_box`, sharing the box budget
  between several pages exactly as podcast feeds do (one replay listing holding three
  hour-long conferences must not crowd out the rest of the box). `xp_page_tracks` filters
  through `_unread_spoken_uris`, so a replay watched to the end does not come back.
* **Search** — pasting any page url into `/api/search` shows what is in it, the same
  gesture `rf_resolve_url` already offered for radiofrance.fr, generalised. A refusal comes
  back as `results['web_page']`.
* **The box editor** — the Add panel's Search field accepts a page address (its placeholder
  and hint say so, since nothing else would), and the page then appears as a channel row
  whose click writes the `web:` line. A refusal is RENDERED there (`_wcPageNotice`, amber,
  not red — the site declined, nothing is broken) rather than folded into "No results.",
  which would be a different and untrue statement. An `web:` line is classified `kind:'uri'`
  by `_bxNewItem`, not `pair`: `resolveDataItems` asks for names only for those, so a page
  line would otherwise show its raw address for ever. `resolve_uris` answers it from
  `PodcastChannel` (the page) and falls back to `Track` (a single media), with the host as
  the subtitle. The `!window` guard on that branch is load-bearing — a `uri` item stores the
  line WITHOUT its time prefix, so a gated `web:` line must stay a `pair` or its window is
  dropped on the next save. Round-trip verified over labelled, gated and `#`-disabled
  `web:` lines.
* **Classification** — items are spoken content: `_SPOKEN_URI_RE` matches `^(?:web|xp):`, so they
  resume at their position, are eligible for `podcasts:unfinished`, and stay out of music
  scoring (`popularity` NULL). The page, not the item, is what
  `_spoken_type_for_uri` classifies — as a feed is classified whole.
* **Names, duration, date** — the row is opened **without** any of them. What a page calls
  a link ("Lire le replay …") is a button label, not a title, and `upsert_episodes` never
  overwrites a value once set, so writing the provisional one would lock the real title
  out for good. The extractor supplies all three a moment later, at resolution, which is
  what makes a `web:` item describe itself in the details panel like a podcast episode
  rather than as a bare url. `_published_day` reads `upload_date`, then `release_date`,
  then a `timestamp`, because extractors disagree about which they fill — and returns
  nothing when none is there (Vimeo's embed extractor, whose page carries no date either).
  A blank date is the honest answer; an invented one is worse than none in a panel whose
  job is to say what is known.
* **Unresolvable items are dropped** in `_resolve_uris` rather than handed to Mopidy, which
  has no backend for `web:` and would lose them silently.

**The substituted uri reaches the whole client side too, and that is where it hurts
most.** The page reads its tracklist STRAIGHT from Mopidy (`core.tracklist.get_tl_tracks`),
so it sees the signed CDN url and, for a plain stream, no name at all. Three symptoms, one
cause: the row showed an address where its title belongs; every per-track lookup
(`/api/track_status`, `/api/track_info`, `/api/track_features`) missed, so status, date and
channel were blank; and `radio_now_playing` — which asks `uri.startswith('http')` — answered
that a replay from a web page was a **live radio**, went looking for an ICY title and
presented it as a station.

The three endpoints now map through `get_spotify_uri` on entry (`track_features` answers
under the uri the CLIENT asked with, so it can match the reply to its own rows), and
`radio_now_playing` asks the canonical uri, where `web:` is plainly not a stream. For the
title there is `GET /api/played_meta`: given the uris Mopidy reports, it returns the
canonical uri, name and length for those that were substituted — and **says nothing about
those that were not**, so the client can tell "no translation needed" from "unknown" without
a second call. `patchSubstitutedNames` applies it in `refreshNowPlaying`, the single point
where Mopidy's view enters the page, and caches both answers for the session: a tracklist
whose items have all been seen makes no call at all. It patches the NAME, never the uri —
rewriting identity client-side would change what every menu, badge and offline pass keys on.

**Every track-scoped endpoint has to ask the same way**, and the one that mattered most
is a WRITE: `set_track_liked` INSERTS the row it cannot find, so liking a `web:` item would
have opened a `Track` keyed on a signed CDN url — a like quietly lost, and a row that means
nothing by morning. `track_tags`, `track_saved`, `track_favorite`, `track_playlists` and the
mood-editing `POST /api/track_features` all map through `get_spotify_uri` now.
`mopidy_image` deliberately does NOT: it asks MOPIDY for artwork, so it wants the uri Mopidy
knows.

**The same slip was already in `add_tracks`, and it was filling the table.** The loop over
`tltracks_added` reads `t.track.uri` — what Mopidy returned, i.e. the SUBSTITUTED uri — and
called `update_stat_track` with no `uri_override`, which opens a row when it finds none.
Measured: **15 `Track` rows on dead `skyfire.vimeocdn.com` / `vod3.cf.dmcdn.net` addresses,
one per track served**, plus 3 on `file:` and 3 on `local:` from the same path. The `new`-box
REMOVE filter above it had the mirror bug: it asked `stat_exists(t.track.uri)`, so a
substituted track never matched its own history and the "already heard" exclusion silently
did not apply to it. Both ask the canonical uri now — while still REMOVING by the played
uri, which is what the tracklist is keyed on.

*The structural answer is elsewhere*: a `translate_uri()` in the Mopidy-O2M backend would
let Mopidy hold `web:` itself and none of the above would exist. It was set aside because the
extension lives in the image and every iteration costs a rebuild. Worth revisiting if this
seam keeps leaking — and note `_played_to_canonical` is in MEMORY, so after an o2m restart
a track still sitting in Mopidy's tracklist (`restore_state = true`) can no longer be mapped
back. It cannot be rebuilt either: nothing in a signed CDN url says which page it came from.

**The substituted uri reaches the playback listeners, and that broke resume.** Mopidy
reports playback against the uri it was HANDED — for a `web:` item, the signed CDN url.
`track_started_event` was asking `_is_spoken_uri(track.uri)` about that url, which matches
nothing, so the spoken branch was skipped whole: no resume, no ad-skip. The saving half was
gone too — the gate deciding whether a PAUSE writes `read_position` re-spelled "is it
spoken" as its own list of schemes (`podcast+`, `youtube:video:`, `yt:`), a list that had
already drifted away from `_SPOKEN_URI_RE`. Both now go through `get_spotify_uri` and
`_is_spoken_uri`. **Music never revealed this**: a downloaded Spotify track's `file://` uri
is not spoken either way, so the substitution was invisible for years — `web:` is the first
spoken content whose uri changes between o2m and Mopidy.

**Re-resolution is not re-downloading — there is no download.** An item played before comes
back through `_resolve_uri` like any other, gets a *new* signed url (~0.5–1.5 s, or free
within the 30 min stream cache), and resumes at its stored position. Nothing is ever kept
on disk: `web:` has no `local_uri` path and no offline support, so a second listen costs one
extraction and the stream itself, never a re-fetch of bytes already held. Most items do not
come back at all — `xp_page_tracks` filters through `_unread_spoken_uris`, so a replay
watched to the end is gone from the box; a half-listened one returns and resumes.

### Dependencies, and one that is not obvious
`yt_dlp` **and `curl_cffi`** in `o2m/requirements.txt`. The second is not a hard dependency
of the first and is not optional here: Dailymotion demands a TLS fingerprint it recognises,
*intermittently*. It resolved fine in the mopidy container, which has no `curl_cffi`
either, and then answered *"attempting impersonation, but none of these impersonate
targets are available: firefox"* in the o2m one. A missing `curl_cffi` is a feature that
works until the day it does not. Wheels exist for musl, so the alpine image needs no
toolchain.

### Known limits
* **No offline.** `/api/audio` does not serve `web:` yet (a YouTube video, which it does, shows the way: resolve at fetch time) — the signed url expires, so a
  download would have to re-resolve at fetch time.
* **Video bytes.** Vimeo publishes no audio-only format, so `bestaudio/best` falls back to
  a progressive mp4 whose video track GStreamer decodes and drops. Correct, just wasteful.
  Dailymotion does answer audio-only HLS (`hls-0_aac_q2`).
* **Javascript-rendered pages** yield nothing: the parser reads HTML, not a DOM.

## Offline: the device holds the audio and plays it itself

Everywhere else the browser is a remote control — Mopidy plays, Snapcast streams the
result to the phone, every button is an RPC. Offline inverts that: the device keeps its
own copies and plays them through a plain `<audio>` element, server out of the loop.
The control answers "do I still need a network", not "is there one" — which is why
the network reading was folded INTO it rather than kept beside it.

**Two toggles, side by side.** Where the audio comes out has three answers — **remote**
(the server plays, this device is only a remote), **snapcast** (the server plays and
this device is a speaker), **offline** (this device plays its own files) — reached
through two buttons in the volume row: `#btn-snapcast` (`toggleSnapcast`) and
`#btn-offline` (`toggleOffline`). Both off is remote. They stay mutually exclusive:
`offStart` stops the Snapcast stream itself, and turning Snapcast on leaves offline
first. The Snapcast button is removed where `snap_ws_url` is absent; the offline one
always stays. Both act on the tap.

For a few days they were ONE button cycling remote → snapcast → offline, with the
transition deferred until the finger stopped; reverted on 2026-09-24 with the rating
cycle, for the same reason — a rotating control whose glyph shows the current state
and not the next was disorienting in use.

**The offline button itself has three states since 2026-10-22**, asked for
explicitly despite that history: off (muted) → **connected download** (teal
`#12a4b4`, no theme's accent is near it: the tracklist is fetched now and every
minute as it changes, `offFollow`, per device in `o2m-offline-follow`, and the
server keeps playing) → **offline** (accent, and the glyph turns to a struck cloud)
→ off. Each tap acts at once; colour and glyph say which state holds, the tooltip
what the next tap does. Offline queues only what is still to be heard
(`offBuildQueue` skips `done` episodes, `offStart` refreshes that flag first, for
3 s at most) — a finished episode stays on the device until the quota needs it.
The cycle is the same whether a download pass is running or not (a short-lived
"tap to stop" state was removed, 2026-10-24): a pass carries on into offline, and
**offline → off stops it** (`offStop` → `offCancelDownload`) **and reconnects** — a
device that was a Snapcast speaker when it went offline (`OFF.snapBefore`) is one
again on the same tap.

**o2m knows a music downloader is there only because it keeps talking**
(`offline.music_downloader_present`): a poll of `/api/offline/queue` or a
`queue_done` within 10 min. Both count, because the queue is re-asked only after a
whole batch; and an on-demand spotdl is killed after `SPOTDL_QUEUE_TIMEOUT` (300 s)
so a hung one cannot silence it — or make o2m tell every device there is none.

**The Snapcast glyph also carries network health, and the separate dot is gone.** One latency probe
still publishes `html[data-net]` (green/orange/red, `netProbe`), but it now paints the
Snapcast button instead of a dot beside the status badge. The health of the link and where the audio
comes out are the same question asked twice, and two indicators made the reader correlate
them. Connected takes the colour outright — the web stream holds ~1s of buffer, so red is
about to be audible. **Remote** stays grey while all is well and colours only on orange/red:
grey there means "this device is not a speaker", and a green tick would answer a question
nobody asked. While **offline** it is never tinted, the network being irrelevant then.
The millisecond reading moved to the button's tooltip, under the state line. The probe also
stopped being silenceable: it used to open with `if (!el) return;` on that dot, so any view
without one killed the measurement outright.

**A reload drops the Snapcast stream, and only half of that is unavoidable.** The
WebSocket and the AudioContext live in the document, so nothing survives the page being
rebuilt — but the client IDENTITY does: snapweb persists its `uniqueId` in `localStorage`,
so the device comes back to snapserver as the same client, keeping its name and volume.
What was missing was the reconnection itself. `autoConnectSnapIfNeeded` used to wait for
the first click anywhere on the page, because an AudioContext needs a user gesture — but
only the SOUND does, never the socket, which opens freely while the context is simply
built suspended. A device that had been a speaker therefore sat as a plain remote,
invisible to snapserver, until something happened to be clicked, with nothing on screen
saying what the silence meant. It now reconnects at load and the gesture only resumes the
context, announced when the context is actually suspended. **The phone path is deliberately
left alone**: it goes through the "Tap to start audio" splash, a single deliberate gesture
that is far more reliable on iOS than catching an incidental click.

**The switch is manual** (`offStart` / `offStop` in `mood.html`). Two players exist and
you always know which one has the hand; losing the network is not a reason for the page
to start playing something else behind your back. Turning it on pauses the server, stops
the Snapcast stream, stops the silent media anchor (a real `<audio>` has its own OS media
session, and two of them fight over the notification), then builds a queue and starts.

### What can be held, which is the whole constraint
**Spotify cannot be downloaded** — librespot decrypts into GStreamer, never into a file.
A device can therefore only hold what the server holds as an actual *file*:

| Kind | Available | How |
|---|---|---|
| Podcast / news episode | always | the enclosure url in the feed, streamed back through `/api/audio` (a CDN sends no CORS header, so the browser cannot fetch it itself) |
| Local file (`local:` / `file:`) | always | served from the music volume |
| Spotify track | only once spotdl has fetched it | `Track.local_uri`, else queued (`pending`) |
| YouTube video | always | resolved when the bytes are asked for (`webmedia.youtube_audio`, yt_dlp, m4a first — ~2 s), relayed by `/api/audio` in 10 MB ranges (googlevideo throttles a whole-file request to real time: an hour-long video comes down in ~8 s). Spoken, like on the server: it resumes, and a finished one is not taken |
| Radio, YouTube playlist / channel | never | a live stream has no end; a playlist is many items, each downloadable once it is in the tracklist |

**The server keeps the episodes and videos a device asks for** (2026-10-22). Relayed
at once, then queued (`OfflineRequest`, state **`pending_spoken`** — never `pending`:
the database is shared with instances on older code, whose spotdl worker takes every
`pending` row and would SEARCH Spotify for a podcast uri). spotdl's second worker
(`spoken_worker`) fetches each through o2m's own `/api/audio` — no yt_dlp in that
image — into `cache/spoken/<sha1(uri)[:20]>.<ext>` (deterministic, so an instance with
its own database finds the file and only registers it), and registers it on
`Track.local_uri` like a download. `describe` says `held: true` from then on, the next
device reads the file, and `_resolve_uri` substitutes it for Mopidy too (no network,
no expiring url; resume / ad-skip / stats read the canonical uri back). Only device
requests feed it — not the tracklist's spoken adds, which would churn the 10 GB
shared with music. **Expiry**: `clean_old_files` drops every episode or video heard to
the end (`read_count_end > 0`, asked through `POST /api/offline/finished`), and
`enforce_cache_cap` drops those first, then the oldest by mtime (= download date for a
spoken file). In the page, a `file://` whose canonical uri is spoken reads as spoken
(`_isSpokenUri` consults `_playedMeta`, which `patchSubstitutedNames` now fills for
every `file://`), and takes its database title over its file name.

This is why **the pre-existing server-side cache is the foundation, not a parallel
feature**: `spotdl/cache.py` already downloaded the pinned boxes into `data/music` and
registered `Track.local_uri`, which `_resolve_uri` substitutes at fill time. That cache
only ever fed Mopidy. Offline lets a browser take a copy of it — and extends it: a track
the device wants and the server lacks is queued in `OfflineRequest`, spotdl polls that
queue between (and during) its nightly runs, and `local_uri` is what says the bytes
landed. One downloader, one registration path; only the trigger and the urgency differ.

**Two defects in that cache, found by tracing the chain end to end (2026-09-13), that had
made it silently useless since it was written** — both fixed, both worth knowing:

- **spotdl takes URLs, not URIs.** Handed `spotify:track:<id>` it falls into
  `Song.from_search_term` and *searches* Spotify for that literal string, downloading
  whatever comes back; three different ids returned one identical unrelated track.
  Handed `https://open.spotify.com/track/<id>` it resolves the id. `spotify_url()` now
  converts. The nightly box cache had been doing this too, which is why `data/music`
  held two dozen files matching no box.
- **The Spotify id lives in the `WOAS` ID3 frame**, not `COMM` — current spotdl puts the
  YouTube url in `COMM`. Registration read `COMM` only, found nothing, and registered
  zero tracks for months.

They interact, and the order matters: fixing the tag without fixing the query would have
started writing *wrong* `local_uri` mappings, and `_resolve_uri` would then have played
the wrong song on the SERVER, not merely offline. The guard that makes this safe is
`is_registered`: an on-demand request closes as done only when the uri it asked for is
the one that actually landed, so a mis-resolved download fails honestly instead of being
served as the track someone wanted.

**The cache has a ceiling, and it needs one.** `SPOTDL_CACHE_MAX_GB` (default **10**,
settable in `.env`, `0` disables) is enforced by `enforce_cache_cap()` after every box and
every on-demand batch — not only at the end of a run, because a nightly pass adds
gigabytes and a ceiling checked once at the end is a ceiling you go through first. It
deletes least-recently-wanted first (`mtime`, which `touch_files` stamps per box, so it
orders by relevance rather than by download date) and **unregisters every file it
removes**: `local_uri` is substituted into the Mopidy tracklist by `_resolve_uri`, so a row
left pointing at a deleted file makes the SERVER fail to play a track it would otherwise
have streamed. `CACHE_DAYS` is an expiry, not a limit — the day the downloader started
working the cache went from 99 MB to **7.1 GB in a single nightly run**, and nothing in the
date rule would have stopped it before the disk did. Both the main thread and the queue
worker delete, so every deletion is under one lock.

**Unheard episodes and videos keep a share of that ceiling** (`cap_victims`,
`SPOTDL_SPOKEN_SHARE`, 25%; `python3 spotdl/test_cachecap.py`). Age cannot compare them
with music: the box pass of 2026-10-29 stamped all 1,799 Library files, the cap then
took 51 unheard items fetched days earlier, and the cache held no spoken file at all.
A floor, not a partition: music uses the room until a download takes it back. Heard
items still go first, and a `done` row with no file is queued again when a device asks.

**Giving up has to be reachable.** The first version re-queued every `failed` row on each
`plan` call — and a client polls `plan` while it waits, so the same unfetchable tracks
were re-downloaded every 30s for ever, the tries counter climbing and the UI reporting
"being fetched by the server" with no end. `plan` now reads the queue state *before*
touching it, `request_offline(retry_failed=False)` is the default, and even a deliberate
retry stops at `OFFLINE_MAX_TRIES = 3`.

### Server side
- **`o2m_core/offline.py`** — `describe(uri)` → `ready` | `pending` | `unavailable`;
  `local_file_for(uri)` resolves the file and is the security boundary (`realpath` +
  prefix check, so `..` in a query string escapes nothing); `feed_enclosures(feed)` parses
  `<enclosure>` with the same regex reading as `_feed_index` (15 min memo).
- **`GET /api/audio?uri=…`** — one shape for the client whatever is behind it. Files go
  through `send_file(conditional=True)` because a media element asks for a Range before it
  will accept a stream at all; remote episodes are a passthrough of the CDN's own response,
  Range header included.
- **`POST /api/offline/plan`** — per-uri availability, **and** the moment the queue is fed:
  "tell me what you have" and "then go and get the rest" are one intent, and splitting
  them let a client ask and never queue. A music track is only reported `pending`
  when something is actually serving this instance's music queue: nothing registers a
  downloader, so **the poll IS the announcement** (`offline.note_queue_poll`, stamped on
  `/api/offline/queue`; `music_downloader_present` allows a 10-minute grace, 20× spotdl's
  default interval). Never polled on a process up past that grace, or a poller gone quiet
  for it, answers `unavailable` with `no music downloader on this server`, and
  `request_offline` refuses the row. Not knowing counts as present, which is what keeps a
  freshly restarted healthy instance from refusing downloads before its spotdl polls.
  Found on the Pi: 30 Spotify tracks sat `pending` with `tries=0` while the page said
  "30 being fetched by the server" and re-asked every 60 s for ever — a queue nobody
  reads is worse than a refusal. The page now names a reason shared by the whole batch
  rather than printing a count (`lostWhy` in `offSync`), since one structural cause
  reported as "30 cannot be downloaded" sends the reader looking for thirty problems.
- **`GET /api/offline/queue`** / **`POST /api/offline/queue_done`** — what spotdl polls.
- **`POST /api/offline/plays`** — deliberately **not** `/api/event`: that path also runs
  `add_reco_after_track_read`, so replaying an evening of offline listening through it
  would push a dozen recommendations into whatever is playing now. Stats are the only
  thing an offline play can honestly report, so stats are the only thing this writes —
  each play carrying **its own timestamp**, because the hourly habits read
  `stats_raw.read_hour` and crediting the flush would teach the selector that you listen
  on the commute home rather than on the train.

The o2m service mounts the music volume at `/music:ro` — like spotdl, **not** under
`/app`, which is itself a bind mount of `./o2m` and would grow an `o2m/Music` directory on
the host. `local_uri` holds Mopidy's path (`/app/Music/…`), so every path is rebased from
`[local] media_dir` onto that mount — the same translation spotdl does in reverse.
**`docker-compose.yml` is skip-worktree (one per instance), so this line has to be added
by hand on every instance that wants the feature.**

### The cache's layout: one file per item, a playlist per box
`o2m_core/cachelayout.py` names everything, and the server's cache and the
device's folder copy follow it alike (2026-10-25):

    cache/Library/Brigitte Fontaine/Comme à la radio/03 Dans un camion.mp3
    cache/Podcasts/France Inter/2026-10-24 Le journal de 8h [3fa2c1d9e04b7a6c1f2e].mp3
    cache/Videos/<channel>/…
    cache/Boxes/Auto music [04AD…]/All.m3u8          everything the box holds
    cache/Boxes/Auto music [04AD…]/Favorites.m3u8    a source: AUTO bucket, playlist, album, tag
    cache/Boxes/Auto music [04AD…]/Chansons [04D4…]/All.m3u8   an included box, nested

- **Why not a folder per box holding its files** (the first version, same day,
  never applied): which boxes hold a track is a graph — a favourite is in
  Favorites, in a playlist, in an included box — and a tree puts it in one place
  only. Filed by what it is, a file never moves when a box changes, and the views
  go as deep as the boxes do: box › included box › source.
- **Files**: music `Library/<album artist>/<album>/<NN> <title>` (spotdl's
  template, `--scan-for-songs` so a file renamed or moved is recognised by the
  Spotify url in its tags and never downloaded again); episodes and videos
  `Podcasts|Videos/<channel>/<date> <title> [tag]`, the tag `sha1(uri)[:20]`, what
  another instance finds the file by and what tells two bulletins apart.
- **Views**: `CacheMembership` (migration **v37**) records every (item, box chain,
  source) a fill serves (`_note_membership`, written in the background), plus the
  playlist / album / artist lines of the pinned boxes, read at view time — what the
  nightly pass downloads for them. **A box holds what it ever served that is still
  in the cache**: the expiry of the file is what takes an item out of every view.
  `GET /api/offline/views` gives the playlists and their items; spotdl writes them
  (`write_views`, pruner only, after every batch and nightly) and deletes those no
  box has any more; the page writes the same into the device's copy, over the files
  THAT copy holds (`offDirWriteViews`). Paths in a playlist are relative, so it plays
  from wherever the folder is copied. `?static=1` is the pinned boxes' lines alone:
  what a nightly pass stamps as still wanted — stamping what boxes once served
  would keep every file for ever.
- **`index.json`: what each item IS, so a cache can be played with no database**
  (2026-10-25). The views say what a box holds and in which order, and that is
  half of what playing it takes — the other half is the item's title, its
  length, where the server left off in it, its channel's pre-roll skip and
  volume boost. **The browser has had exactly that since the start**
  (`o2m-offline-inv`, one row per held uri, fed by `/api/offline/plan` and
  refreshed by `POST /api/offline/meta`), and it is what lets a phone play its
  copies with the server out of the loop. `/api/offline/views` now answers that
  same row for every HELD item, assembled by the same two functions `plan` and
  `meta` already share (`_offline_meta`, `_cache_place`) — a third reader of one
  contract, not a third format — and `write_views` writes it to
  `cache/index.json`, keyed by uri. `local_uri` is dropped (Mopidy's absolute
  path on the machine that downloaded the file) and a `path` relative to the
  cache root replaces it, so the file travels with the folder. Only held items
  are described: the index says what is on the disk, while a static line names
  what is not there yet.

  **Why it matters on a Pi.** pi1/pi2 play to a local output and read the
  database **remotely, over the internet**, so such an instance can hold every
  byte it needs and still not start a box without the network — the base is
  what says which boxes exist and what they hold. The m3u8 answer the first
  half of that (**the NFC uid is in the box folder's name**, `cachelayout.box_folder`,
  so uid → folder → `All.m3u8` needs no query) and the index answers the second.
  Together they are a degraded but real offline mode — no popularity, no mood,
  no DL, no anti-repeat, the order being the view's own — which is the same
  bargain the browser already strikes: **its inventory holds what it takes to
  PLAY an item, never what it takes to CHOOSE one**, which is why its offline
  queue is "the local subset of the current tracklist, else everything held,
  newest first" rather than the AUTO mix. The engine does not run offline; what
  runs is a selection the server already made.
- **Before**: bare-uid box folders, `ondemand/` (music a device asked for),
  `spoken/` (episodes and videos a device asked for, named by the tag alone).
  `reorganize_cache()` (spotdl, pruner only, every start, idempotent) moves every
  file the database knows to its place through `POST /api/offline/placement` and
  re-registers it; a file only another database knows stays and ages out.
- **Empty folders are removed** (`remove_empty_dirs`, pruner only; 10 min of age,
  spotdl creating a folder before its first file), and on the device when its last
  file goes. Copies written there before this keep their path (`file` on the row).
- **Reading that cache without a database** (`o2m_core/localcache.py` +
  `localstats.py`, 2026-10-25). Everywhere else, deciding what to play starts
  with a query — the box, its lines, the tracks, their popularity. On an
  instance whose database is somewhere else (pi1/pi2 read theirs **over the
  internet**) that makes holding every byte useless the moment the link goes.
  `localcache` turns a cache root into boxes, views and playable entries,
  touching no database, no network and no Mopidy, which is what lets it be
  tested without any of them. Four decisions in it are load-bearing:
  - **Nothing may require `index.json`.** A file whose row is missing still
    plays, on the title and length its `#EXTINF` carries, and a broken index is
    an empty one rather than an error — the degraded mode must not depend on
    the freshness it exists to do without. Where both speak the index wins: it
    came from the database, the `#EXTINF` from whenever the view was rewritten.
  - **A line whose file is gone is dropped**, a view being rewritten only when
    its content moves and so able to outlive a file the expiry took. Dropping
    it must clear the pending `#EXTINF`, which is read BEFORE the path it
    describes and would otherwise be inherited by the next line.
  - **The order is the box's `option_sort`, shuffled when it states none** —
    `add_tracks`' own rule, borrowed. An explicit order is the one statement a
    box makes about sequence; a view without one is an accumulation whose
    written order would replay identically every time.
  - **Where playback starts is the server's rule, and its halves differ**:
    music at zero always (a track played to the end carries
    `read_position == its duration`), a started spoken item 10s before its
    bookmark, a fresh one past its channel's pre-roll — and a resume beats the
    pre-roll, which sits behind the bookmark by definition.

  `localstats` is the write half, and it is the browser's bookkeeping in a
  file: **`plays.jsonl` appends events, `positions.json` replaces state**, apart
  because the server counts a read per record received and `read_count` feeds
  popularity and the cooldown — merged, a bookmark written every ten seconds
  would multiply one listen by its checkpoints. A play carries the timestamp of
  when it HAPPENED (the habits read `read_hour`); only a bookmark that moved is
  sent (`at != synced_at`); one seeded from the server is stored already-sent;
  finishing retires it. `clear_plays` drops a COUNT, never matching uris — a
  flush posts a prefix and a second listen recorded in flight sits after it.
  Plays are JSON Lines because the first version rewrote one array per listen
  with an fsync: 38s for 5000 plays, measured, on the slowest disk we run on.
  An append writes a leading newline when the file lacks one, without which a
  line truncated by a power cut would swallow the next record too.

  **What none of this can do, on purpose**: an inventory holds what it takes to
  PLAY an item, never what it takes to CHOOSE one. No popularity, no mood, no
  DL, no history, no cooldown. It replays a selection the server made earlier —
  the same bargain the browser's offline mode strikes, which is why its queue
  is "the local subset of the current tracklist, else everything held, newest
  first" and not the AUTO mix. **The engine does not run offline.**
- **Starting, and answering a tag, with no database at all** (2026-10-26).
  Holding every byte was still useless on pi1/pi2, for two separate reasons,
  and both are now closed.

  **It could not start.** `DatabaseHandler.__init__` runs `setup_database()`
  and `get_all_boxs()`, and `O2mToMopidy.__init__` ends on
  `stats_average()` — fifteen averages — so a failure left main.py's retry
  loop sleeping ten seconds for ever and **Flask never came up**. Measured
  first, because the shape of the failure decides the design: no route (the
  connect timeout), a refused port (0.0s) and an unresolvable name (0.0s) all
  arrive as one `peewee.OperationalError`. Each is guarded now, and
  `o2m_core/dbstate.py` holds the verdict: `up` is trusted outright so an
  instance that HAS its database pays nothing; `down` is re-probed at most
  every 30s; unknown probes at once, since a degraded mode must never be
  reported unverified. Only failures are reported in, by code that caught
  one — which needs no hook in the hundreds of places that query. The probe
  is a 2s socket to the host (`offline.probe_reachable`), not a connection:
  `db_connect_timeout` is 15s by design and paying it per call on a request
  path is not acceptable — and if the host answers while MySQL is broken, the
  first real query is the better witness anyway. **Guarding alone was not
  enough**: every one of the fifteen averages paid the timeout again to
  rediscover what the first knew, so both startup and the averages ask the
  verdict ONCE. Measured on pi1 against a blackholed address: Flask answers
  **200 after 10s**, where it used to answer never. The schema is caught up
  when the link returns (`catch_up_schema`, asked by a background thread since
  2026-12-24: nothing called it before, so a first installation whose MySQL was
  still creating its files never got its tables and answered 500), before anything
  this process writes can land on a schema it could not verify. And the degraded average is
  **infinity, not zero**: every rule consuming it compares with `>` or `>=`,
  so zero would mean "every track beats its cohort" and the first thing played
  on a silent database would be promoted to favourites.
  - **A tag reached nothing.** `api_box_action` asks the verdict before
    `get_box_by_uid`, which not only queries but CREATES a row for a uid it
    does not know, and goes through `O2mToMopidy.play_from_cache`: the uid is
    in the box folder's name, `localcache` turns it into a queue, and the files
    go to Mopidy so **the sound comes out of the Pi's own speakers**. That is
    the one-stage shape this deployment always wanted — here the browser is a
    remote, and the Offline button takes the audio the other way. It
    deliberately does not go through `box_action`: the engine queries at every
    step, so reaching it would only rediscover the absence, slowly. Verified on
    pi1 with its base blackholed: a tag put down queued 3 files and played,
    taking it off stopped, an unknown uid answered honestly and left no row.
    `/api/offline/views` answers from the disk too, in the same shape.
  - **Which `file://` to hand Mopidy is not obvious, and was measured.** o2m
    can `stat` its own view of the volume and only guess Mopidy's, so the path
    this process sees comes first and the rebase onto `[local] media_dir`
    follows (`offline.mopidy_uris_for_file`). On pi1 the two are one real
    directory while `o2m.conf` still says `/app/Music`: asked directly, Mopidy
    resolves `file:///home/pi/Music/cache/…` and knows nothing of
    `/app/Music`. A file that adds nothing falls through to the next spelling.
  - **Nothing changes on an instance whose database answers**, which is the
    whole safety of it: verified on the Pi's live service after the change —
    schema up to date, the normal STATS, the normal views.
  - **Still open**: the write half. A play or a bookmark made while the base is
    away goes nowhere yet — `localstats` exists and is tested, but the Mopidy
    event handlers still write straight to the database. And the browser's
    Offline button is unchanged: on an instance with no Snapcast it still takes
    the audio to the device rather than driving this.
- **A renamed box kept two folders in the cache, and that is fixed on the read
  side.** `CacheMembership.path` freezes `box_folder(label, uid)`, so renaming
  a box forked its views: both names answered as wanted, each folder holding
  only the memberships of its own era, and the pruner could take neither. Found
  on pi1, which held `Tone [3A1A9219]` and `P Tone [3A1A9219]` side by side.
  It matters most here, because `localcache.box(uid)` has to pick ONE folder
  for a tag and with both at the same depth that is the alphabetical order of a
  stale label — so a tag could play the half of the box frozen in the past.
  `cache_views` re-decorates every box level with the name the box has today
  (`cachelayout.relabel_view_path`, `_box_labels`); nothing is migrated, the
  two collapse into one, and the stale one stops being wanted and is deleted by
  the pruner that already removes unwanted views (measured: 2 views and 9 empty
  folders gone). The static half already used `box.description`, i.e. today's
  name.
- spotdl/cache.py is baked into the spotdl image: a change there needs
  `docker compose build spotdl && docker compose up -d spotdl`, not a restart.

### One cache for every instance
`MUSIC_DIR` (`.env`, default `./data/music`) is the HOST directory behind the three
mounts; the numbered instances all point it at **`/home/o2m/music`** so one download
serves them all. `o2m_claire` is deliberately left out — it runs on its own Spotify
account, and sharing would mix two libraries.

**No database migration was needed, and that is structural rather than lucky.**
`local_uri` records the path as MOPIDY sees it (`/app/Music/…`), and every instance
already mounted its volume at that same container path. Swapping the host directory
behind it therefore leaves every row valid. Verified on o2m_1 across the move: same
track, same 5,725,908 bytes, before and after; 1282 files relocated.

**An instance that does NOT share the volume names its own pool**
(`O2M_CACHE_POOL`, default `shared`, migration **v36**). The default is the whole
safety of it: `shared` reproduces the previous behaviour bit for bit, so o2m_0 —
which runs an older image against this same database — is unaffected, and
isolation is opt-in exactly like `SPOTDL_PRUNE`. A pool names the **disk**, not
the machine: the numbered instances point `MUSIC_DIR` at `/home/o2m/music`, so
one download serving them all is right and must keep working.

For a named pool, two tables take over from the shared ones, and nothing is
migrated into them:
- **`OfflineClaim`** (`pool`, `uri` composite key) instead of `OfflineRequest`,
  whose primary key is the uri alone — one queue row per track in the whole
  installation. That broke both ways, both measured on 2026-10-23: the server
  already wanting a track made the key collide so a Pi could not ask at all;
  and a request the Pi queued was drained by the **server's** spotdl (it polls
  its own API, which returned every `pending` row) so the file landed on the
  server's disk, leaving the Pi `state=done` on a path it cannot open.
- **`LocalFile`** (`pool`, `uri`, `path`) instead of `Track.local_uri`. One
  column on a shared row cannot answer for two disks: the last writer wins, and
  since `_resolve_uri` substitutes that path into the Mopidy tracklist, a Pi
  registering its own download there would make the SERVER fail to play a track
  it would have streamed.

New tables rather than a column or a new key, because an older image cannot see
them — which is the property wanted, not a limitation. The pool is read in
`offline.cache_pool()`, and `DatabaseHandler` branches on it in the nine methods
that touch a file or the queue; `local_file_for` goes through `get_local_uri`,
so `describe`, `/api/audio` and `file_present` follow for free. **A Pi holds its own spoken cache by running the same script in its
spoken-only shape** (`SPOTDL_SPOKEN_ONLY=1`, a systemd unit beside o2m rather
than a container). Nothing was reimplemented: `spotdl/cache.py` imports no
spotdl package at module level, so the half that needs none — the spoken queue,
the expiry and the ceiling — runs natively. Its `CACHE_DIR` is the one thing to
get right: the pruner walks `CACHE_DIR.rglob('*')` and nothing above it, so
pointing it at `<media_dir>/cache` keeps a hand-filled library in `<media_dir>`
entirely out of its reach.

**Whether a Pi can also hold the MUSIC is decided by its Python**, and the two
machines here answer differently. Pi #2 (bullseye, 3.9) cannot: `ytmusicapi`
1.10.3 is the newest release that installs there and is already too old for
YouTube Music, and every version that fixes it needs ≥ 3.10 — a wall, not a
to-do. Pi #1 (bookworm, 3.11) can: `pip install spotdl` in a venv gives 4.5.2
with no pin, and on 2026-10-24 it downloaded, registered and served a Spotify
track to a device for the first time from a Pi (`LocalFile(pool='pi1')` written,
`Track.local_uri` left `None`, `/api/audio` answering 206). Two traps on that
path, both measured: `cache.py` must run under the **venv's** interpreter,
because the registration reads the `WOAS` frame through `mutagen` and a Pi's
system Python has only `requests` — the download succeeds and the registration
is silently lost otherwise; and the venv must come first on PATH, since
`run_spotdl` calls a bare `spotdl` and Pi #1 carried a broken launcher in
`/usr/local/bin` from 2023. What stays unreliable on either is the YouTube half:
no JS runtime exists for armv7l (deno publishes none, and Raspbian's node 18 is
below yt-dlp's `MIN_SUPPORTED_VERSION = (22, 0, 0)`), so extraction intermittently
returns no usable format — a music claim lands usually, not always, and is
retried up to `OFFLINE_MAX_TRIES`.

**A refusal from YouTube is not a verdict on the track** (2026-10-25). Every
`spotdl` invocation opens a YouTube Music session and searches it twice — its own
liveness check (`check_ytmusic_connection`), then the track — and spotdl means
that check to be advisory ("without stopping downloads") but lets its exception
out, so Google's `403 Sorry...` page, parsed as JSON, kills the run before it
ever looks at the track. Served flat out, the queue earns that refusal: 30 tracks
armed on a phone gave **32 FAILED against 1 ok**, every one of them a
`JSONDecodeError` — and `offline_request_done(ok=False)` writes `state='failed'`
at once, so each 403 retired a song the device wanted and the page reported it as
undownloadable. Asked by hand a minute later, the same API answered 11 times out
of 12: the failure was the hammering, not the tracks.

So `run_spotdl` captures spotdl's output, and a throttle marker in it raises
`Throttled` instead of returning a failure: the row is left pending with its
tries untouched, the batch stops, and the worker waits `SPOTDL_THROTTLE_WAIT`
(300 s), **doubling while the refusals follow one another** up to
`SPOTDL_THROTTLE_MAX` (1800 s) and back to the first wait on the next track that
lands. Tracks are paced `SPOTDL_QUEUE_PAUSE` (10 s) apart. The same distinction
the `web:` reader draws between a page that declined and a page that holds
nothing, and the one `_playlist_is_gone` draws between a 404 and a 403 — only
definitive proof may remove something nobody asked to remove.

**A run asks YouTube Music several times, which is why the rate looks so much
worse than the API's.** One call by hand answered 6 of 6 and 7 of 8 while five
consecutive `spotdl download` runs failed: a run makes its own check, then the
search, so at roughly one refusal in eight calls a whole run fails about half
the time. Measured, not assumed — and two plausible culprits were ruled out on
the way. A `~/.spotdl/config.json` dated January 2023 (`load_config: true`,
`audio_providers: ["youtube-music"]`) is not the cause: with `HOME` isolated the
same `JSONDecodeError` comes back, only later, after `Processing query` — the
refusal lands on whichever call draws it. And `--audio youtube`, which would
skip the check altogether, walks into the other wall instead (`Requested format
is not available`, the missing JS runtime above), so it is no escape.

**`spotdl` exits 0 on a song it could not fetch** — three tracks came back from a
49-second run with code 0, no file and not a word in the journal. The output is
therefore printed whatever the exit code: at `--log-level WARNING` a clean
download says nothing, so any output at all is the reason for something.

Two consequences to keep in mind:
- **Exactly one instance may prune a shared cache.** The expiry and the size cap delete
  files and unregister them through the *local* API, so a pruner removes files other
  instances still hold `local_uri` rows for. `SPOTDL_PRUNE` (default `1`) is set to `0`
  everywhere but the owner.
- **A dangling `local_uri` is survivable anyway.** `_resolve_uri` checks the file is
  really there before substituting it, whenever the volume is visible to this container
  (`_local_file_present`; with no mount it trusts the database, so an instance without
  the `:ro` line keeps its old behaviour). Without that check a row outliving its file
  turns a track that would have streamed from Spotify into a playback failure — and rows
  could already outlive their files before any of this, since `clear_local_track`
  swallows its own errors.
- **Mopidy's file backend must be ON (`FILE_ENABLED=TRUE` in `.env`), or no substitution
  can ever play.** It was `FALSE` on every instance until 2026-09-24: Mopidy answered
  `[]` to every `file://` uri, so each track holding a download silently vanished from
  every fill — the whole local-cache substitution had been dead on the server, only
  the device offline mode (`/api/audio`, which reads the file without Mopidy) used the
  downloads. Turned on everywhere (`.env` backed up as `.env.bak-2026-09-24-file`,
  then `docker compose up -d mopidy`, since a restart does not re-read `.env`).
  **Turning it on made `file://` uris common in the page**, and exposed the two places
  that did not expect them: `POST /api/track_playlist` handed the raw `file://` to
  Spotify (a downloaded track could not be added to a playlist — "Big Iron"), and the
  panel only asked for a track's Spotify saved state on `spotify:track:` uris. Both
  now treat `file:` as the Spotify track it is. And `get_spotify_uri` no longer
  depends on the in-memory map alone: a `file://` it does not know — every track of
  Mopidy's restored tracklist after an o2m restart — is looked up by `Track.local_uri`
  (unindexed, 42 ms, once per file per process; misses are cached too).
  The **artwork** had the same blind spot: the page asks Mopidy for images under the
  uri Mopidy knows, and its file backend has none — every local track showed a
  generated cover. `coverLookupUri` asks for the images of the canonical Spotify uri
  instead (through `/api/played_meta`, cached in `_playedMeta`). Still open: Mopidy
  gives a file's artists and album with no uri, so on a local track they read as
  plain text rather than links.
- **An instance without the files is caught by Mopidy's answer, not by a check**
  (`_add_resolved`, every `tracklist.add` of the core goes through it). The Raspberry
  Pi reads the shared database, runs outside Docker with no music volume, so
  `_local_file_present` cannot check and trusts the row — and Mopidy, handed
  `file:///app/Music/…` that does not exist there, adds NOTHING, silently. Its AUTO
  fill lost the whole incoming bucket that way (31 of the 104 tracks of that playlist
  carry a `local_uri`) and queued 21 of 30 (2026-09-24). What Mopidy actually added is
  now compared with what it was given: a substituted uri that did not come back is
  re-added under its Spotify uri at the same place, and remembered
  (`_local_refused`) so the next fill streams it straight away.

### Device side (`o2m/static/mood.html`)
- **A copy in a real folder** (Chrome / Edge, HTTPS only — the File System Access
  API): Settings → Storage → *Copy to a folder*. Every file downloaded is also
  written there as a plain audio file (`offDirWrite`, `Artist - Title.ext`); the
  folder handle sits in its own IndexedDB (`o2m-offline-dir`). A COPY, best
  effort: the player never reads it and a failed write never fails a download.
  **It follows the device's deletions** (quota, Clear downloads, Remove from device —
  `offDirForget` in `offForget`), **except a favourite podcast episode** (`liked`,
  answered by `plan` / `meta`, updated on the heart's tap), which stays in the folder,
  remembered in `o2m-offline-dir-kept` and deleted once un-liked. The written name is
  kept on the row (`file`); a name another held item answers to is never deleted (two
  versions of one song); a deletion while permission has lapsed waits in
  `o2m-offline-dir-del` for the folder to be writable again. Permission is asked on a click only;
  a lapsed one is reported (Settings, end-of-pass message), never prompted. The
  end-of-pass message names the folder — a page cannot link to a local folder.
- **Quota** in Settings, per device (`localStorage`), default 256 MB (the lowest choice). Eviction
  (see below) protects both what is queued to play and what the pass in progress just downloaded —
  freeing space by deleting the track fetched a second ago is a loop, not a saving.
- **Blobs in IndexedDB, not the Cache API**: Cache needs a secure context and the dev
  instances are served over plain HTTP, so the feature would have been untestable exactly
  where it is developed. Metadata (the inventory) sits in `localStorage`.
- **Where the bytes actually are**, shown in Settings → Storage
  (`offFillStorage`, `GET /api/offline/storage`). On the device: IndexedDB `o2m-offline`,
  store `audio`, plus the browser's own `storage.estimate()`. A page **cannot choose or
  move** that location, so the UI says so instead of offering a path picker; the two real
  levers are the quota above and `storage.persist()` ("Keep when storage runs low"), which
  asks the browser not to evict the store and reports whether it agreed. On the server:
  `./data/music/cache` on the host, `/music/cache` in the o2m container, `/app/Music/cache`
  in mopidy's paths — all three reported, because matching a shell listing to a `local_uri`
  otherwise means guessing which of the three a number refers to. The o2m mount is
  read-only by design, and the endpoint reports that too.
- **The queue rule**: the local subset of the current tracklist; if that is empty, or the
  tracklist is, everything on the device, newest first. Downloads that land mid-session
  are appended live. "Full" here is about the tracklist, never about the quota.
- **Where "local" is shown**: on the device, as a badge on the tracklist row (the row's
  number takes the accent colour) — *not* in `Track.local_uri`. That column means "the
  SERVER has this file" and is what the fill substitutes; writing a phone's copy into it
  would make the server believe it can play something it does not have.
- **Channel settings follow the item offline** (2026-10-21): Skip intro and Volume
  boost come with the download (`plan` answers `ad_skip`, `volume_boost`) and are
  re-read for everything held at each pass (`POST /api/offline/meta`,
  `offRefreshMeta`) — read at download time only, a setting changed afterwards never
  reached the device. Offline the volume slider is the device's own
  (`o2m-offline-volume`, default 70) instead of the server's mixer, and the boost is
  the server's rule on top of it (N% louder, capped at full); iOS ignores
  `audio.volume`, so neither applies there.
- **A finished episode is not downloaded** (`plan` / `meta` answer `finished`:
  `read_count_end > 0`, what the server's pools read), and the quota evicts finished
  episodes first (`done`, set by the server or a local play to the end — even when
  queued, never the one playing), then the OLDEST downloads (`at`, no longer LRU).
- Plays are logged locally (same `> 0.05` artefact rule as the server) and flushed on
  reconnection. `'ended'` records the play and then skips, so the skip must not record the
  same index a second time — one index, one record (`OFF.loggedAt`).
- **The Basic actuators drive the local queue offline** (`offBasicToggle`,
  `offBasicAll`, painted by `offBasicPaint` on every queue change). Each held item
  carries its category (`cat`: music · podcast · info, from `_offline_meta` —
  `Track.option_type` for spoken items — stored at download, refreshed by
  `offRefreshMeta`). A tile adds what the device holds of its kind (heard episodes
  left out) or removes it from the queue in one batch (`offQueueAppend` /
  `offQueueDrop`: one render, and removing a kind never starts the next item of
  that same kind); ALL clears the queue, or fills it alternating the kinds.
  **Radio is always unavailable**, as is a kind the device holds nothing of
  (`.unavail`, dimmed, tooltip says why). What only drives the server — the Basic
  dials, the mood matrix and dials, the boxes column — is dimmed and inert under
  `.offline-mode`. Leaving offline hands the tiles back to `/api/basic_boxes`.
- **Play now / Play next play locally offline, from anywhere** — search, album,
  artist, playlist, channel, details panel. `playNow` / `playNext` divert to
  `offPlayRequest` (held uris into the local queue, in order; the rest reported
  "not on this device"), objects to `offPlayObject` (their tracks asked of the
  server for 3 s at most, intersected with what is held; with no answer, matched by
  album title or artist name). A track is found under either uri it was taken by:
  a Spotify track the server played from its cache is held as `file://…`, and
  `plan` / `meta` answer its `canon` (`offHeldKey` reads both).
- **The row menu acts on the local queue** (`offTrackMenuItems`): offline, a row's
  `tlid` is an index into `OFF.queue`, so handing it to Mopidy — as `Remove` used to —
  removed whichever SERVER track carried that number. Play next / Play now / Remove
  work on the queue by uri; the rating panel's dislike is still the server write and,
  once it is taken, also drops the track from the queue.
- **A refused file is named in the pass's report**: `/api/audio` answers a YouTube failure
  with `{reason}` (`webmedia.youtube_refusal`: `youtube-blocked` for the server, `youtube-gone`
  for one video), worded by `offRefusedNotes` in the end message and the subscriptions'
  status. `plan` still says `ready` without resolving, so the refusal only shows there.
- **A download pass shows its progress and cannot hang.** The Offline button pulses
  for the whole pass, which over a 99-item tracklist with hour-long episodes is many
  minutes — its tooltip now reads `Downloading n / total`. Each file is abandoned
  after 30s without a byte (`OFF_STALL_MS`, a stall timer rather than a total one):
  a stalled fetch used to hold `OFF.downloading`, and with it every later pass, for ever.
- The transport, the seek bar, the tracklist rows and the Mopidy event stream all check
  `OFF.on` and route to the local player; `refreshNowPlaying` returns early, since the
  server's state then describes a room nobody is listening to.

**Stats travel both ways, and the two kinds of record are not the same thing.** Online,
`track_playback_paused` is wired to the *same* handler as `ended`: a pause is a play
reported at its position, and that is what writes `read_position`, which
`track_started_event` then reads to resume a spoken item ten seconds earlier (or, on a
genuinely fresh start, to skip the pre-roll). Offline mirrors all of it:

- **A completed play is an event and appends**; **a position is state and replaces**.
  They live in two stores (`o2m-offline-plays`, `o2m-offline-pos`) precisely because
  merging them would have inflated `read_count` by one per checkpoint — the server counts
  a read on every record it receives, and `read_count` feeds popularity and the cooldown.
- **The bookmark is written on pause, on seek, on leaving a track, on `pagehide` and
  `visibilitychange`, and on a 10s-throttled tick.** The position that matters most is the
  one from the session nobody ended cleanly — a phone in a pocket, a tab killed by the OS.
- **Finishing retires the bookmark**, or the episode would resume ten seconds before its
  own end for ever.
- **Server → device**: `plan` returns each uri's `position`, `length` and `ad_skip`, and a
  download seeds the bookmark from them — marked as already synced, so it is not echoed
  straight back as a fresh read. A local bookmark is never overwritten: it is the newer one.
- **Device → server**: only bookmarks that MOVED since the last successful flush are sent
  (`at !== syncedAt`). Re-sending an unchanged position on every reconnection would quietly
  inflate `read_count`.
- **They are readable.** Both stores are plain `localStorage`, which is nowhere a person
  can look, so Settings → Storage → *Offline listening* counts them: how many plays are waiting, how many
  bookmarks exist and how many are unsent, and — under *See the list* — the
  records themselves, each with its track, its position as a percentage and its timestamp.
- **Resume is spoken-only**, like `_is_spoken_uri` guards it on the server. Measured on a
  real row: a music track played to the end carries `read_position == its own duration`, so
  honouring it for music would restart every favourite ten seconds before its last note.

**Headset and notification controls route to whichever player has the hand.** The Media
Session handlers called `rpc('core.playback.next')` unconditionally, so a Bluetooth "next"
while offline reached Mopidy — unreachable with no network, and worse with one, since it
skipped a track in a room nobody was listening to while the phone carried on. `play`,
`pause`, `previoustrack`, `nexttrack` and `seekto` all check `OFF.on` first; `seekbackward`,
`seekforward` and `stop` are wired for the local player only, the server transport having
never exposed them.

**An OS `pause` is not always a command, and a plain remote must not obey it**
(`osPauseFromSession`, 2026-10-25). The action arrives identically from a deliberate press
— a headset button, the notification — and from a desktop putting every media player down
before it suspends, which is what closing a laptop lid does. Forwarded blindly it stopped
the music in the room every time someone shut the computer showing the control page:
reproduced by sending an MPRIS `Pause` to the browser, which took a Pi from `playing` to
`paused`. The page is a player in the OS's eyes because of the **media anchor**, and the
anchor is audible on purpose since `46671bb` (2026-07-14) so that Chrome auto-pauses it
when an output dies — which is how a Snapcast speaker learns it lost its route. One
property bought the wanted behaviour and this one together.

The question that separates them is not where the pause came from but **whether this
device is making the sound**. A speaker or the offline player is, so the pause is about
its own audio and acts at once, unchanged — that is the Snapcast behaviour and it is
wanted. A plain remote produces nothing, so an OS pause describes this machine's silence
and has no business reaching the server. Rather than assume an order of events, the remote
case decides **late** (`OS_PAUSE_DEFER_MS`, 350 ms) and the delay separates the cases by
itself: a suspend freezes the timer with the machine and the server is never told, whatever
order the desktop chose; a screen that merely locks has hidden the page by the time it
fires; a real press with the page in front of you is forwarded 350 ms later, imperceptible
for a pause. A staleness check (2 s) drops a timer that fires on resume, and the `play`
action cancels one still waiting.

### Box subscriptions: a device keeps chosen boxes ready
Settings → Listening → *Box subscriptions* (per device, off by default) shows *Keep on
this device* on a box's page. It all lives on the device: the decisions in
`static/offsubs.js` (pure, `node --test o2m/static/test_offsubs.js`), their storage and
network in `mood.html` (`offSubs*`), and the server only answers what a box holds
(`GET /api/offline/box_items`, memoised 6 h, `409` during a fill; `o2m_core/offsubs.py`
turns a whole album or playlist into its tracks).

- **Quota**: 75% to the subscriptions, an equal part each, what a box with nothing more
  to offer leaves going to the others; the tracklist has the rest. Either may borrow
  free room, and the borrower leaves first. An inventory row says where it came from
  (`subs`, `tl: false`), which is what lets the two caches share one store. An item two
  boxes hold costs each half. With no subscription, `offMakeRoom` is what it always was.
- **Who leaves** (`OFFSUBS.victims`): finished voice, then what no one claims any more
  and news unheard after 48 h, then the tracklist over its part, then music heard
  OFFLINE (`heardOff`: a play on the server does not count). Unheard subscribed content
  is only pushed out by being over its part. Room is freed once the replacement is in
  hand (`offStore`), so a device with no network loses nothing.
- **When** (`OFFSUBS.due`): **no timer.** The check runs at moments the page is already
  awake (load, back to the foreground, `online`, leaving offline) and costs nothing
  local. Owed: a gesture, offline listening (at most every 30 min), a fill left
  incomplete (24 h), else once in 7 days. A device that never listens offline asks the
  server about once a week. Not on mobile data, data saver, a red link, a low battery,
  or as a Snapcast speaker while it plays; only Chrome Android can tell Wi-Fi apart,
  iOS and desktops say nothing. A pass needs the page open: closed, nothing runs.
- **A pass is short**: 10 files, then 90 s for the tracklist's turn. It reads
  `/api/offline/plan` with `fetch_missing: false`, because plan queues all it is given:
  at most 10 tracks per pass go to spotdl, and subscribed episodes are not added to the
  server's own cache.
- **Offline**, the boxes column is the server's, so `#off-subs-bar` draws the subscribed
  boxes from this device alone: a tap queues what it holds, another takes it out.
- **`capture_fill` must leave nothing behind.** A `box:` line runs a real `box_action`:
  resolving a cascade switched its children on, logged a play for each and marked its
  picks as served, in `/api/box_tracks` too. It now restores all of it.
- **A file that fails is owed, not forgotten.** Refused by the server, the pass goes on;
  cut off twice in a row it stops; retried after 15 min, doubling up to a day
  (`state.failed`). Cut off because the page left the screen, the rest of the fill
  resumes on its return. Settings shows what the last pass did and what holds the next
  (`offSubsStatus`): a pass has no other trace, a GET leaving none in the server's log.
- **A YouTube playlist is read from YouTube** (`tvcast.playlist_entries`), the only
  container not in the cache; containers share the 100 items. `web:` items stay out
  (Known limits of `web:`) and are counted as `cannot be kept on a device`.
- **Most episodes have no length until played** (34 of 37 on one box): `offLogPlay` reads
  it from the file. It used to give up, so such a play was never recorded or finished.

**Who stops the music when a device goes away depends on where the audio comes out**
(`o2m_core/snapwatch.py`, 2026-10-26). On a **Snapcast** instance (`AUDIO_OUTPUT` feeds
the snap fifo) the room hears only through snapclients — in practice the browser pages
that are speakers. A Bluetooth cut pauses from the page (`pauseFromRouteLoss`, the
client stays connected and re-routes); a browser **closed for good** cannot say so —
its last JavaScript is not guaranteed and a reload looks the same from inside — so the
server watches snapserver (`Server.GetStatus` every 3 s): once a listener was there and
none has been for 10 s, a playing Mopidy is paused. The grace covers a reload; a page in
the background keeps its socket and is still a listener; one of two speakers leaving
changes nothing. On a **local output** (a Pi) the page is only a remote: the watcher is
not started, and `osPauseFromSession` keeps an OS pause from reaching the server.
Side effects to know: switching the last speaker off by hand pauses too (nobody hears
the fifo anyway), and so does a snapserver restart. Measured on o2m_1: snapclient killed
at :24, Mopidy paused at :37.

**Known limits.** Reloading the page while offline needs the service worker, which only
registers over HTTPS — in prod (Caddy) the shell is cached on first visit and it works;
on an HTTP dev instance offline lives only as long as the tab stays open. Covers are not
cached: the generated (local) cover is used instead.

## Lyrics

`GET /api/lyrics?uri=&name=&artist=&album=&duration_ms=` (`o2m_core/lyrics.py`):
LRCLIB first — synced LRC, matched on title, main artist, album and length, then
by search within 5 s — and lyrics.ovh as plain text when LRCLIB has nothing or is
down (it answers 503 for minutes at a time). The page sends what it already
shows; the cache is in memory, keyed by the canonical uri: a week for a hit, a
day for "nothing anywhere", ten minutes for anything decided while LRCLIB was
down. Music only — spoken items and streams are never asked.

In the page (`loadLyrics` / `paintLyrics` / `lyricsTick`): ONE pane,
`#lyrics-pane`, moved by `placeLyricsPane` to where the view wants it, and shown
only when the song has lyrics:
- **full view, desktop** (every theme): a second tab of the Mood column
  (`#mood-tabs`, the Boxes column's `.pm-tab` look), the column head reading
  Lyrics while it is open; the choice is remembered per device (`o2m-lyrics-tab`)
  and a song without lyrics shows the mood controls without forgetting it;
- **full view, phone** (every theme): one more section of the picker,
  `#lyrics-col`, the last one, after the Tracklist — absent while there are no
  lyrics, and an open section that disappears hands the screen back to the
  tracklist;
- **Basic view: Invert only** — on desktop the pane takes the tracklist column
  over (a button in each header switches, `o2m-lyrics`); on a phone, where no
  tracklist is on screen, it comes first, above the actuators and the dials
  (`#basic-section`), and each new song scrolls the section back up to it.

Between two songs the pane holds its place while the next one's lyrics load
(`LYR.pending`, set when the last song had some): hiding it meanwhile closed the
phone's section at every change of song.

**In Invert they come forward by themselves in the full view too**: each song
with lyrics opens the Lyrics tab (desktop; a tab picked by hand holds for the rest
of that song, `LYR.tabUri`) or the section (phone — unless Boxes or Mood is the
open one, which is someone using it).

Synced lines follow the local clock (`tickProgress`), the current one in the hero
accent and scrolled a third of the way down the pane; a tap on a line seeks there.
They run **`LYR_LAG_MS` (1800 ms) behind** the clock on a Snapcast instance, 0
offline or with a local output (no `snap_ws_url`): Mopidy reports its pipeline's
position, and the sound still crosses Snapcast's buffer (`buffer = 2500`), minus
the ~0.4 s the fifo holds ahead of it, and a line is lit ~0.3 s before it is sung.
At 600 ms lines lit about one early, at 2600 ms (2026-10-20 → 12-06) the previous
line was still lit. Untimed text scrolls
with the song (`lyricsFollowPlain`, the words spread over the track, nothing lit;
a scroll by hand holds it 8 s).

LRCLIB often holds a song several times, one upload timed and the others not, so
an untimed `get` is followed by a search (fielded, then free text, then by title
alone held to 2 s of length — the artist may be a compilation act: "Freedom" filed
under "Soundtrack of Your Life") that prefers a timed row (`pick_row`). Titles lose
their release decorations first, `- From "Film"` included (`clean_title`). A row is only accepted within 5 s of the track's length,
and what is left untimed is mostly that: an edit of another length ("Wonderful
Life", 3:19 played, every timed upload ~4:47) — someone else's timing would be wrong.

## The SvelteKit frontend is gone

`frontend/` (SvelteKit + Tailwind, the dev-only `front` service) was deleted on
2026-10-17: unused since the UI became `o2m/static/mood.html`, and it carried all 27
Dependabot alerts of the repo, every fix a major upgrade (Svelte 5, Vite 8,
Tailwind 4). Git history has it.

## Mopidy image and extension (`mopidy/`)

The image is built from **`mopidy/Dockerfile4`** — Mopidy 4 on Debian trixie, Python 3.13,
and **no Iris**. Every instance runs it, and it is the default in `docker-compose.yml`, so
no `-f` overlay is needed.

O2M's own Mopidy extension lives in **`mopidy/mopidy-o2m/`** (distribution `Mopidy-O2M`,
module `mopidy_o2m`). It registers a browse-only `o2m:` backend, a frontend that pushes
playback events to the O2M API in-process, and its own HTTP app under `/o2m/`. See its
README.

**O2M as packages of an existing Mopidy** (experimental, 2026-12-24, `INSTALL-MOPIDY.md`).
`serve = true` makes the extension run the service as a CHILD PROCESS (`service.py`), from
the `o2m-service` package (`packaging/o2m-service`, which packages the `o2m/` folder as it
is; `o2m/pyproject.toml` stays the core alone). **Off by default, and nothing else reads
those settings: Docker and the native Pi run as before.** It hands the service `O2M_CONF`
(the o2m.conf it writes), `O2M_DATA_DIR` (where the edit secret goes, a package not being
writable) and `O2M_EVENT_SOURCE=http`. A thread in Mopidy was ruled out: O2M calls the core
at every step, and a crash would take the music with it.

- **`db_type = sqlite` works since then** (`o2m_core/sqlitedb.py` + `test_sqlitedb.py`); it
  had been announced for years and failed at the first upsert. The class answers for the
  MySQL the queries speak: conflict target = primary key, `%s`, LIKE, RAND, RIGHT. So **a
  new raw statement must stay in what both understand**, or be added there: no `UPDATE …
  JOIN`, no `DATE_FORMAT`, no comparison of a number with `strftime`'s text.
- **Editing without Spotify**: `edit_open = true` (o2m.conf, or `O2M_EDIT_OPEN`). The edit
  lock is a Spotify sign-in, so an install with no Spotify could not create a single box.

**Home Assistant** (`homeassistant/`, its README): `o2m_mqtt.py`, an MQTT discovery bridge.
A client of the HTTP API like the page, in its own process; nothing in the service knows it.
A dial set while nothing plays is sent with `apply: false`, so a scene never starts the
music. Announced names (`unique_id`, topics) are what people's automations are built on:
do not rename them.

`mopidy/mopidy_spotify_backend5.py` is bind-mounted over `mopidy_spotify/backend.py` to
carry O2M's streaming identity and a resilient login.

### A Mopidy that starts without Spotify stays without it, silently
mopidy-spotify loads the account profile ONCE, when the backend starts. If that
fails — and the ordinary cause is simply that the machine had no network that
second — the backend **latches**: `[]` for every `spotify:` lookup, `Spotify
search aborted: Spotify is offline` in its log, for the whole life of the
process. Nothing retries, and nothing reports it.

Measured on pi1 (2026-10-28), whose network drops repeatedly. Mopidy started at
23:49 the night before, inside one of those drops:

    ERROR mopidy_spotify.web OAuth token refresh failed: Unknown error.
    ERROR mopidy_spotify.web Failed to load Spotify user profile

Twenty-two hours later every bucket of the AUTO mix added nothing —
`AUTO: 1 tracks queued for a target of 30` — because at DL 0 every bucket is
Spotify tracks and Mopidy returned `[]` for all of them. The one track that
played came from the machine's own offline cache, which is the only reason it
was not silence. **There is no error anywhere**: the symptom is a fill that
quietly queues one track for thirty. A restart of Mopidy cured it at once
(`Logged into Spotify Web API as …`, 41 playlists refreshed,
`AUTO: 30 tracks queued for a target of 30`).

`o2m_core/mopidywatch.py` (+ `test_mopidywatch.py`, whose fixtures are those two
real journals) decides; `samples/mopidy-spotify-watchdog.py` plus its
`.service`/`.timer` gather and act, on a native instance, every 2 minutes.
Five decisions in it are load-bearing:
- **It reads Mopidy's own words, not Spotify.** The request quota is shared by
  every instance of the installation and has stopped the whole app for 17 h
  once; and the state is latched per PROCESS, so asking twice a minute would
  learn nothing one question answers. The journal is free, local and the
  authority.
- **The last decisive line wins.** The backend retries its token around
  startup, so reading the FIRST line would restart a perfectly healthy Mopidy.
- **`unknown` is a real answer and must do nothing** — the extension disabled,
  a version wording it differently, a journal already rotated. A watchdog that
  acts on its own blind spot is worse than none.
- **Attempts are counted over an HOUR, never per process.** A restart makes a
  new PID, so a counter kept against the PID resets on the very event it is
  counting and the cap caps nothing. Three an hour, then it names the account
  as the likely cause and holds — a revoked token looks identical from here and
  no restart cures it.
- **It never restarts into the same outage**, and a grace keeps it off a Mopidy
  that just started (each restart makes a young one, which would make the next).
  Verified on pi1: against the healthy process it says nothing and leaves
  `NRestarts=0`; against the previous night's journal it decides `restart`.

Kept apart from `mopidy-watchdog.sh`, already on that machine, which watches a
different fault: that one restarts a Mopidy whose core stopped answering, this
one a Mopidy that answers perfectly and simply has no Spotify.

### A Mopidy whose core stops answering ends itself
On 2026-12-02 o2m_1's Mopidy wedged on a plain `next` (a cached `.m4a` to a
music track): every RPC timed out, nothing was logged, SIGTERM was ignored and
it had to be killed — which left no trace of where it stood. The healthcheck
asks the HTTP root, which a wedged core does not stop, so nothing restarted it.
Not reproduced since (five `next` from the same file, 0.1–0.3 s each).

`mopidy_o2m/watchdog.py` (+ `mopidy/mopidy-o2m/tests/test_watchdog.py`) asks
the core for the playback position every 30 s — through the core AND the audio
actor. After `watchdog_timeout` seconds without an answer (`[o2m]`, default
180, 0 disables) it writes every thread's stack to stderr (`faulthandler`) and
`os._exit`s: `restart: always` brings Mopidy back and
`check_active_boxes_health` refills the active boxes. The limit is generous
because the core is legitimately busy during a slow `tracklist.add`. **Next
time, the stacks in `docker compose logs mopidy` are the diagnosis.** In the
image: a change needs `docker compose build mopidy`.

**The Iris integration is gone.** `o2m.js` / `o2m.css` used to be copied into
`mopidy_iris/static/` at image build time, alongside a 7.5 MB `app.js`; Iris was never
ported to Mopidy 4, the UI is now O2M's own, and all of it — with the Mopidy 3 image that
copied it — was deleted. Git history has it if ever needed.

## The Spotify library mirror: saved albums, followed artists, playlists

The three do not sync the same way, and one of them was not syncing at all.

**Albums and artists were a ONE-WAY mirror until 2026-09-20.** `warmup_saved_albums`
and `get_all_followed_artists` page the whole library and call `mark_album_saved` /
`mark_artist_followed` on everything they see — and nothing ever cleared the flag.
`mark_album_unsaved` / `mark_artist_unfollowed` existed, but only the UI's own
save/follow toggle called them. So o2m → Spotify worked and Spotify → o2m only ever
ADDED: unsaving an album on your phone left it `saved=1` here for ever. Found from a
real case (*Atlantis*, Anne Paceo: Spotify answered `saved:false`, the row said 1),
and it is **not cosmetic** — `saved`/`followed` scope `newrecent:library`, the
`albums_artists` bucket and `albums:spotify`, so an album you had dropped kept being
SELECTED, not just listed.

`_reconcile_library(kind, seen, total)` now closes it, and the guard is the whole
design: unsaving is the one thing in the cache that removes something nobody asked to
remove, so it happens **only on a sweep that is provably whole** — Spotify's own
`total` from the first page must equal what the paging collected. A rate limit or a
network error mid-paging leaves fewer, and fewer must never be read as a shrunken
library; an empty set is refused outright. It logs what it clears rather than doing it
silently. Runs on the warmup TTL, and on demand via **`GET /api/warmup_library`**,
which is synchronous and answers with the ids it unsaved and unfollowed.

**A playlist a box names is cached even when the Web API refuses it**
(`cache_playlist_by_id`, 2026-09-24). The warmup only walks `current_user_playlists`,
so a playlist out of the library listing — someone else's, one removed from the
library, a Spotify-generated one — was cached only by the box path, and that path had
no fallback: our application gets 403 on other people's content and 404 on Spotify's
own, and the line then handed its RAW uri to the fill. 14 of the 17 playlists of the
`new` box sat empty. Now: Web API first, Mopidy when it refuses (Mopidy's application
reads them all — Discover Weekly came back with 30 tracks), directly Mopidy for a
generated playlist (`is_dynamic_playlist`: owner `spotify` or id prefix `37i9dQZ`).
Refresh horizon (`playlist_needs_refresh`): **daily** for a generated playlist or one
whose last fetch found nothing, 7 days otherwise. Content read from the API or for a
generated playlist REPLACES the cached one (`replace_playlist_tracks(prune=True)`),
so a weekly playlist does not accumulate its past weeks; read from Mopidy for a
playlist o2m may write to it is only added — Mopidy's view lags behind o2m's own
writes, the same reason `cache_all_playlists` never reconciles against it. A row this
path creates starts `in_library=False`; the listing corrects it. `save_playlist` now
updates instead of `REPLACE`, which used to reset `in_library` on every re-cache.

**Playlists are deliberately NOT done this way.** Absence from
`current_user_playlists` proves nothing — a playlist you own but removed from your
library keeps existing and simply stops being listed — so `_playlist_is_gone` asks for
each one by name and treats only a definitive 400/404 as proof, keeping the cache on a
403, a rate limit or a network hiccup. Same intent, opposite mechanism, because the
evidence available is different.

First run on this install: 2 albums unsaved (*Atlantis* · *New Grass*), 0 artists
unfollowed, 248 albums and 102 artists kept.

## Mood / Energy / Valence Pipeline

Tracks carry three enrichment fields (added via DB migrations v5/v6):
- `mood` TEXT — categorical: `calm`, `energetic`, `dark`, `happy`, or `_` (sentinel = tried, no data)
  — `dark` is **shown as "Intense"** everywhere in the interface (matrix quadrant and
  axis, mood editor, details panel, stats, tag_features); the stored value stays `dark`.
  The theme named Dark is a palette, not this mood, and keeps its name.
- `energy` FLOAT — 0.0 (sleep/ambient) → 1.0 (metal/hardcore)
- `valence` FLOAT — 0.0 (dark/grief) → 1.0 (joyful/euphoric)

### Measured on the sound first (`o2m_core/audiofeatures.py`, migration **v39**)
ReccoBeats gives energy, valence, tempo, key and mode by SPOTIFY ID, 40 tracks a request, no
key. The tags need an artist's name, and 13,500 of the 14,760 tracks played here without a mood
had none in the database (2026-12-24): only an id reaches them, and it knew 180 of 240.
- **Asked before the tags** at a fill, at the end of a play and at startup (`warmup_sound`, 1,000
  tracks, the most played first; `GET /api/warmup_sound?limit=`).
- **Only a mood set by hand is kept** (the user's rule, 2026-12-24: the automatic ones are not
  reliable). `save_sound` rewrites every other one, the old value going to `MoodBefore` first,
  which is what an undo reads. A track it does not know keeps what it had. Tempo, `major`
  (1 / 0) and `music_key` (0 = C) go on every track.
- **`mood_source` says who wrote a mood**: `hand`, `sound`, `tags`, NULL before v39.
  `sort_hand_moods`, once per database, sorts those: by hand = more than three decimals (a point
  dragged; automatic values are rounded to three), or a lock set after the row was opened and
  alone in its second. 555 rows here; the other locks, which tracks were born with, are lifted.
  **The matrix of a track's details shows it** (`MOOD_SOURCES`, `--src-*`): the point takes the
  colour of its source and a key underneath names the three. `/api/track_info` answers
  `mood_source`, `tags` standing for a NULL: before v39 nothing else was automatic.
- **Its scale is put on the user's** (`on_our_scale`, `SCALE`): same average and spread as the
  tracks set by hand.
- **How good it is**, on the 349 tracks set by hand it knows: the right word 50% of the time
  (always the commonest: 33%), energy on the right side 79% (correlation 0.68), **valence 62%,
  hardly above a guess (60%)**. On the 221 the tags answer too: 49% against their 23%. A
  regression on all its measures did no better.
- **Tempo is not energy and major is not bright**: against the hand-set ones, 0.18 and -0.03.
- One company, no published rate limit: paced, left alone 30 min after a refusal, and
  every answer is kept (`sound_at`; a track it does not know is asked again after 90 days).

### Four filling paths

**1. Warmup at startup** (`warmup_cache` → `warmup_track_moods`, `spotifyhandler.py`)
- Up to 250 tracks/startup (5 batches × 50), ordered by `read_count_end` DESC
- TTL = 30 days, but **only activated when all tracks are covered** → re-runs every startup until complete
- Controlled by `should_warmup('moods', discover_level)`

**2. Manual trigger** `GET /api/warmup_moods`
- Resets TTL to 0, runs up to 1000 tracks (20 × 50) in background thread

**3. Deferred enrichment on playback end** (`o2mtomopidy.py`, `track_playback_ended`)
- Triggers when `stat.energy is None AND stat.mood is None` after a track ends
- Fires a background thread calling `_get_track_mood`

**4. Preemptive enrichment at fill time** (`o2mtomopidy.py`, `add_tracks`)
- Every track added to the tracklist that is feature-less (`mood` NULL or `_`, or
  `energy` NULL) **and unlocked** (`mood_edited_at IS NULL`) is queued in `_enrich_items`
  and enriched in the background, before it plays.
- This is what turned the mood coverage around: enrichment follows actual listening
  instead of waiting for a warmup to reach a track by `read_count_end` rank.

### Scoring logic (`spotifyhandler.py`)

`_get_track_mood(artist, track, album)`: the tags of the track, else of its album, else of
its artist. At each step the database first (`TrackGenre`, `AlbumGenre`, `ArtistGenre`),
then the source, whose answer is stored.

**Where the tags come from** (`_tags_of`, since 2026-12-24). Last.fm keeps its API for Pro
accounts since 2026-12-01 ("Pro Required", error 33): with a key it accepts it is asked as
before; without one, or once it has refused it (asked again a day later), open data takes over
(`o2m_core/opentags.py`), no key needed:
- **Wikidata** for an artist's genres, by SPOTIFY id (property P1902): no name to mistake, a
  hundred artists per request, 31 of 60 known.
- **ListenBrainz** for a track's tags, its album's, and similar artists: 25 tracks in two
  requests, hence `_prime_tags` before a batch. Its gateway cuts connections for hours and
  slows down who insists: one connection kept open, one retry, then left alone 30 min.
  Recommendations wait 6 s for it at most, and fall back on shared genres.
- **Without Spotify too**: `warmup_cache` leaves out Spotify's passes when nobody is signed in or
  the quota is spent, and still runs these. It used to stop at the first of them.
- **An outage is not an absence**: `Unavailable` is raised, and the track keeps `mood` NULL
  instead of `_`. Every failure used to be filed as "nothing known".

Scoring uses:
- `_MOOD_TAGS` — 4 categories (calm/energetic/dark/happy) → ~70 tag strings
- `_GENRE_MOOD` — genre name → mood category (narrower set than `_MOOD_TAGS`)
- `_TAG_FEATURES` — 50+ tags → `(energy, valence)` numeric tuple, averaged across matches

Returns `(mood, energy, valence)`. If only energy/valence found (mood=None), `update_track_features`
sets energy/valence but leaves mood=NULL — **these tracks are picked up again by the next warmup**
(known issue: should be given a derived mood or a different sentinel to break the loop).

### Genre pipeline

**Everything starts from a name** (2026-12-25). Tags reach a track through its artist, and
13,834 of the 23,621 Spotify tracks played here had no title nor artist, 9,258 artists no name:
- `cache_track_from_mopidy` skipped a row that was "fresh", and a row is dated when it is opened,
  EMPTY. It now asks `is_track_named`, and runs for every track added, not only played.
- `save_track_metadata` linked the artists by id and dropped their names: `name_artists` opens
  their rows, `cached_at` empty, so that `get_artist` does not take a name for a whole artist.
- `warmup_names`, before the tags at each start (`GET /api/warmup_names`), names what is left:
  through Mopidy, 50 at a time, so our quota is not spent. Done, it rests a week: what stays is
  what Spotify no longer has.

`warmup_artist_genres`, next in `warmup_cache` (`GET /api/warmup_genres?limit=`):
- Wikidata for up to 2,000 artists without genres, a hundred per request, then ListenBrainz for
  60 of the others, through three songs of each, the most played first; or Last.fm alone.
- **Last.fm is asked whether it takes the key first** (`_lastfm_accepts`): `_lastfm_usable` says
  yes until the first refusal, so each start left Wikidata out, and found 0 or 1 artist of 30.
- TTL = 14 days, **only set when all artists are covered**

### Prod DB fill rates (shared o2m_0/o2m_1 database, measured 2026-09-02)

| Entity | Total | With name | Mood filled | Mood sentinel `_` | Energy/valence |
|--------|-------|-----------|-------------|-------------------|----------------|
| Tracks | 76,815 | 52,187 | **40,941** | 7,709 | **40,229** |

Artists: 1,285, of which **1,247 carry genres (97%)**. Albums 7,880 · Genres 694 ·
Playlists 53 (10,406 memberships) · Boxes 150 · Stats_Raw 102,542 plays.
Mood distribution: happy 21,123 · calm 13,153 · energetic 5,482 · dark 1,183.

**This replaces the May 2026 figures, which described a pipeline that barely worked**
(108 tracks with mood, 1.1%; 57 artists with genres, 24%). Two things fixed it, and both
matter when reasoning about the engine:
- the **genre pipeline reaching near-full coverage** (24% → 97% of artists), which makes
  the artist-genre fallback in `_lastfm_get_track_mood` productive instead of anecdotal;
- **preemptive enrichment at fill time** (path 4 above), which follows real listening.

The old "50 tracks stuck in an infinite warmup loop" bug (energy set, mood NULL) is
**effectively closed**: 3 rows remain. 4,479 named tracks still have no mood and no
sentinel — these are simply not yet reached, not stuck.

`mood_edited_at` is a **lock**: a write through `upsert_track_features` (a hand edit)
stamps it so a later warmup cannot overwrite the value. **It was also stamped on every new
row, from June to December 2026**: peewee gives `TimestampField` the current time as a default,
`null=True` or not, so tracks were born locked and no enrichment touched them (15,398 of the
15,584 without a mood). The field says `default=None` now, and `unlock_untouched_moods` opens,
at every start, the locked rows holding no mood, energy nor valence. The 18,600 locked rows
that do hold a mood are sorted by `sort_hand_moods` (above). The other
`TimestampField`s still have that default: `liked_at` is set on 65,000 tracks nobody liked.

### API endpoints

- `GET /api/warmup_moods` — trigger background mood warmup (up to 1000 tracks)
- `GET /api/warmup_genres` — trigger background genre warmup
- `GET /api/diag/genres` — synchronous genre diagnostic, returns JSON
- `GET /api/mood` — current mood state + energy/valence distribution + pending count
- `POST /api/mood` — set `energy`, `valence`, `genres` → triggers `apply_mood_settings()`,
  which rebuilds **only the active boxes whose content depends on the mood or the DL**
  (`boxdirectives.depends_on_mood`: `auto*:`, `tag:`, and a Spotify artist / album /
  playlist on the smart path — the default when `option_sort` is unset) and **keeps the
  track being played**, so the change is heard from the next track. A box of fixed
  content (an album in order, a radio, a feed) comes back identical, and rebuilding it
  only cut the music. Every box draws a little from the DL at the margin
  (replacements, recommendations); that is not what the rule answers. A cascade parent is
  judged and rebuilt on its OWN lines (`boxdirectives.without_includes`, as many
  tracks as it had queued — refilling it whole would include its children twice);
  each active child is judged on its own lines. Until 2026-11-26 parents were
  skipped whole, so "Auto music" put down while its includes were gated off had no
  child active and its `auto:library` never followed the dials. `apply: false` only stores the values — the page sends it when no
  box is on but a queue is (a rebuild would start the auto mix over it).
  **It answers `409 {status:'busy'}` while any fill runs**, stored nothing — see below.

### Who holds the dials during a fill
A mood change during a fill races it (part of the queue dropped, part not). The page
used to be the only guard (`mixBusy`), and it only knows the fills IT started: a tag,
the IR remote (`/api/basic_all`), another device or the watchdog's reload left every
other interface live. Measured: a remote ALL takes ~35 s, past the box lock's old
30 s timeout, after which a waiting request ran anyway.

- **The server counts fills** (`O2mToMopidy.filling()` / `is_filling()`): `/api/box`,
  `/api/object_toggle`, `/api/basic_toggle`, `/api/basic_all`, the mood apply and the
  watchdog reload. `POST /api/mood` refuses while it is non-zero; `/api/active_objects`
  reports it as `busy`.
- **Decision and action under one lock.** Those endpoints used to read "is it on?"
  outside the lock, so two requests close together both saw "off". And a TOGGLE is
  the one non-idempotent request: `trigger(key)` drops a repeat of the same key while
  it is in flight or within 1 s of its end (an IR key held down, an NFC double read).
  Explicit `add`/`remove` are not guarded — they state the wanted state.
- **Boxes put down meanwhile WAIT, in arrival order** (`o2m_core/fairlock.py`). The
  lock was an `RLock` bounded at 30 s: no order among waiters, and past 30 s a tag put
  down behind an ALL ran alongside it. It is now a FIFO reentrant lock; the bound
  (`_box_lock_timeout`, 600 s) is only a net against a wedged op and logs `NOT
  ACQUIRED` when reached. `capture_fill` keeps 30 s (`_capture_lock_timeout`): its
  caller is a screen waiting, it refuses instead. Measured: three tags put down 1, 2
  and 3 s into an ALL finished at 39.7, 45.3 and 50.8 s, in that order, all active.
- **A box fill starts playback BEFORE its recommendation replacements**
  (`_deferred_replacements`, 2026-11-03). At DL 1–9 `add_tracks` swaps every
  `11 − DL`th track for a recommendation, and each swap asks Spotify and Last.fm —
  on a lossy line (10% packet loss, DNS timing out at 4–5 s) that was 10 s of
  silence before the first note of "P Work classical". The swaps are now queued and
  run once the music has started, never on the track playing, one before it or the
  one still LOADING (Mopidy reports no current track while a Spotify track starts;
  `_play_pending_tlid` is what remembers it). The fill keeps its lock and its busy
  flag until they are done. `play_or_resume` also no longer re-issues `play()` on
  a tlid it asked for less than 20 s ago: the second call restarted the load.
- **The watchdog stands down during a fill** (`check_active_boxes_health`): "active
  box + empty tracklist" is what the first seconds of any fill look like, and its
  reload would have queued behind the fill and added the same boxes again.
- **Two flags in the page, on purpose.** `mixBusy` locks on the click, with no round
  trip — a gesture made here must answer at once. `serverBusy` follows the server:
  read by `refreshActive`, asked on every `tracklist_changed` (how a foreign fill
  shows first) and every second while it lasts. A dial gesture caught by it, or by a
  409, is kept and re-sent when the fill ends rather than dropped. Measured: a remote
  ALL locks the page at 0.8 s and releases it 0.4 s after the server finishes; a local
  toggle locks in the same tick and releases with its answer.
- **A foreign fill is asked about on the FIRST `tracklist_changed`**, at most once a
  second (`scheduleTracklistRefresh`). The question used to ride the debounced
  refresh, and a fill's burst of events kept restarting that debounce: the page
  learned of a remote ALL only when the burst paused, dials still live until then.
- **The queue gestures wait with the dials** (`queueLocked`): skip and previous
  (buttons and headset), playing a row, Play now / Play next, Remove, dragging a
  row. Mid-fill, a skip plays a track the fill may drop, an insert lands between
  two of its adds. `/api/play_next` answers `409 busy` during a fill for the
  other devices, and a radio's play limit waits for the fill to end. Offline
  never waits: that queue is the device's own.
- `GET /api/genres` — genre list with track counts
- `GET /mood` — mood UI (served from `o2m/static/mood.html`)

## The queue's dashboard

Head of the Mood section (`static/queuedash.js` + `queuedash.css`, 2026-12-23): one dot
per queue entry, and four figures that are also the tabs — new, sources, unplayed, time to
come — each sorting and colouring the same dots, the bar and the legend. On by default,
Settings → Queue dashboard hides it (`o2m-dash`, per device). Hidden offline.

- **A second form, in the same setting: Rows of squares** (`o2m-dash` = `rows`, 2026-12-23).
  Status, Type, Mood, Played and Time one under the other, each row the WHOLE queue at full
  width, so shares compare from row to row; the entry playing or hovered is marked in
  each. **Type** is `origin_of`: the kind of source (playlists, albums & artists, tags,
  habits, discovery…), a long queue having some twenty source NAMES. A server that does not
  answer it gets no such row. **Mood** is the track's word, else its quadrant (`mood_of`),
  and the one row that counts the MUSIC alone: over the whole queue it was mostly the
  absence of a mood. Untagged music is `No mood`, drawn faint; no music, no row. `stack` is the same rows joined, legends underneath. **A legend is
  one line, always** (`fitKeys`): words shorten, then the smallest groups lose theirs (Hidden
  and Trash after the others), never their figure. Under Time a square is a slice of the minutes.
- **A fourth form, Titled** (`o2m-dash` = `named`, 2026-12-23): the title before its row and no
  legend, each figure under the first of its own squares (`placeKeys`): the largest groups
  get their name first, a label may slide to make room and then carries a stroke of its colour.
- **A fifth, One line** (`single`, 2026-12-23): title, squares and figures on ONE line per
  section, the figure written on its group's first squares, joined (`paintSingle`). Squares
  keep their size, so what does not fit is COMBINED: one square for several entries, and the
  groups too small for their figure in one outlined block at the end, named when pointed at.
  Its figures count what is lit while a group is pointed at.
- **A sixth, Figures** (`figures`, 2026-12-26): no drawing. On top what is queued, what is left
  to hear and how many were weighed, which count up during a fill; then a line per section, its
  largest group as a percentage in PIXELS (`GLYPHS`, 3 x 5) and the next ones in words, as many
  as fit, then `+3`: all the percentages at once were a table to read. Pointing at a group turns
  the other lines into what that group is made of. Between two true values it counts through.
- **Nothing jumps from one state to the next** (2026-12-26): a strip sweeps in (`reveal`, ONE
  animation per strip), squares fade in and out, the mark under the entry playing is one element
  that glides (`mark`), a legend keeps its elements and slides (`fillKeys`; never `innerHTML`
  again, which is what made it jump). All of it on a change only, over within a second or so.
- **In the rows, pointing at a group (a tap on a phone, for 8 s) leaves its entries alone lit
  in EVERY row** (`markPick`): what the new ones are, their mood, their share of the minutes.
- **During a fill it shows the fill's own journal**: the places still to fill as rings, and
  box, ingredient, candidates weighed, tracks kept. `FillProgress` (`o2m_core/fillprogress.py`)
  is fed from `filling()`, `one_box_changed`, the AUTO buckets, each box line, `_selection_pool`
  and `add_tracks`. **Every figure is one the fill handled**: nothing moves to look busy.
- **It records only a thread that is inside a fill**: `capture_fill` runs the same code to
  resolve a box for a device, and must not show.
- **Two endpoints on purpose.** `/api/fill_progress` is memory only, polled every 700 ms
  during a fill; `/api/queue_stats` asks Mopidy, which is what a fill keeps busy, one request
  at a time and only when the tracklist moved.
- **It asks only while visible** (IntersectionObserver): a closed phone section and the Basic
  view cost nothing.
- **Never played = `read_count` 0**, not a missing date: `last_read_date` is stamped when
  the row is opened (66,800 rows here have one and no play).
- **Colours** are one slot per entity, in the order checked for colour blindness on the
  themes' four grounds; the legend says every figure in words, four light slots being under 3:1.
  **The rows have one hue each instead** (`--r1` to `--r3`): Status blue, Type red, Mood
  amber, Played green, Time violet, from that same palette and **the same in every theme**.
  Drawn from each theme's charter for a day, they came out alike: two inks taking turns in
  Mono, Overprint and Invert. Strong to faint in the order of the groups, spread over the
  groups PRESENT (`shades`): fixed per group, library, new and favorites were one colour.

- **The rows have two more palettes** (Settings → Queue dashboard, `o2m-dash-colours`, per
  device). `heat`: ONE hue for every row, the theme's accent from strong to pale (`--h1` to
  `--h3`), spread over the groups present like the five. `ink`, the theme's two inks: the accent is what is new to you
  (New, Discovery, Never played), grey what you know, a border what is set aside or missing.
  A group always looks the same there (`INK`). Drawn over the ground with transparency,
  Bulletin2's being a picture; `--qd-a` is the accent, except where the theme's own is its
  ink (Mono, Bulletin2).
- **A row is made of real squares** (`layoutRows`), rounded, spaced by about a tenth of
  their side: under 9px they take a second line rather than shrink, up to 31px a row.

## Settings: four sections, choices that show what they give

`static/settings.js` + `settings.css` (2026-12-23), out of `mood.html`. One sheet, four tabs,
one section on screen at a time: **Appearance** (theme, background and logo, queue
dashboard, boxes column), **Listening** (track selection, offline downloads, box
subscriptions), **Storage** (this device, copy to a folder, offline listening, the server),
**Maintenance** (the Stats and Tags pages, moods and genres, today's history). A new setting goes
under one of them. In the footer the themes are one button and a vertical menu (`openThemeMenu`),
drawn from the same `ST_THEMES`.

- **It only presents**: what a choice does stays with its feature, `ST_SET` calls it.
- **A choice with a look is a tile** (`stTile`), not a select: a theme's miniature is drawn by
  its own tokens (`data-theme` on the tile), the dashboard's palettes are read off `#queue-dash`.
- **Everything is per device**; a block that acts on the server carries the mark `Everyone`.
- **Background shows in Bulletin and Bulletin2 only, Logo in Bulletin only**: elsewhere they
  do nothing (Bulletin2 takes its mark's colours from the picture).

## Track rows: one renderer, one gesture set

Every list of tracks in `mood.html` is the same row, `trackRowInnerHTML`, drawn
by two callers: `renderTracklist` (the tracklist, and the local queue offline) and
`objRenderTracks` / `_searchObjRows` (every modal list — album, artist, playlist,
podcast episodes, search, browse, the box editor's mood list). A new list reuses
one of them; it does not grow a third row.

They answer the same gestures, from one delegated handler (`rowOpen` /
`rowPlayNow`, next to the renderer):
- **one click → the detail** (the track, or the album / artist / playlist /
  podcast / box the row names);
- **double click → play now** — a tracklist row plays that very entry; any other
  row is inserted after the current track (the menu's `Play now`; an album or an
  artist plays its tracks; a box only opens, it is activated, not queued).

Until 2026-10-11 they disagreed: a click PLAYED a tracklist row and OPENED a modal
row. The single click now waits `ROW_DBL_MS` (350 ms; 280 was too tight in use) to know it is not the first
half of a double click — the price of two actions on one target. The ⓘ menu and
the artist link keep their own meaning. **Excluded on purpose**: the box editor's
content editor (`#bx-editor-host`), where a click on a search result ADDS it to
the box — a picker, not a list.

**What is activated rather than played is a switch, not a row**: a box, album,
artist or tag in the Boxes column (list and mosaics) toggles on ONE click or tap,
like the Basic view's actuators and an NFC object put down; the mosaic's eye and
the list's ⓘ open the detail. For a day (2026-10-17) it took the lists' gestures —
one click → detail, double → toggle, against mis-taps launching a fill — and that
was reverted: the same object then took one tap in Basic and two in the column. A
box row in a SEARCH keeps the list gestures (double click toggles it): there it is
a row among tracks.

**Long press and drag moves a row in the tracklist** (`wireRowDrag`): held still
`ROW_HOLD_MS` (400 ms) the row lifts, follows the pointer (the list scrolls near
its edges), a line shows where it lands, and the drop calls
`core.tracklist.move` — whose `to_position` is an index in the list WITHOUT the
moved row. Offline it moves the local queue and remaps the two indexes into it
(`OFF.i`, `OFF.loggedAt`). Moving more than 8 px before the hold is up cancels it:
that is what keeps a swipe scrolling the list on a phone. Tracklist only — the
other lists are listings, not an order anyone owns.

**A long list pages by itself** (`moreBtnHTML`, `pressMore`, `MORE_LOADERS`, 2026-12-23):
50 rows, then the "Load more" button at its foot is pressed by an observer as it nears the
bottom of the modal; after a failed request it waits for a tap. Browse, the box editor's
panel and the channel view use it. Until then albums, artists and channels stopped at 50
without a word, the page ignoring `has_more`. Three things to keep: a loader checks
`btn.isConnected` before writing (the view may have been left); each list's place is banked
with the view by ◂ ▸, scroll included; a channel numbers its episodes from the oldest, so it
needs the `total` of `/api/podcast_episodes`, and *Oldest first* reads the whole list. A
channel's Play now / Play next still queue 50 at most. **A search is left on its button**:
its next page adds rows to every section, above the reader too.

## Phone layout: one section, one head

The full view on a phone shows **one section at a time under one head** (2026-11-04).
It was an accordion: three or four heads stacked for good, ~45px each taken from a
short screen, to reach something used now and then. Now the closed sections are simply
`display: none`, and the head on screen is the open section's OWN (`#boxes-panel-label`,
`#settings-label`, `#tracklist-label`, `#lyrics-label`), so its name, its count and its
action (clear, reset) need no copying and nothing has to be kept in sync.

Tapping the head lists the sections (`setupCollapsibles`, `phoneSectionItems`): the
shared `openActionMenu` with the class `section-menu`, full width, the current one in
the accent, each with its count, Lyrics only while the song has some. One tap more to
change section, which is the price agreed for the room. A section is **always open**:
the only way to the others lives in the open section, so nothing may close it without
opening another (`paintLyrics` hands over to the tracklist; `.open` is exclusive). This
is a list of named choices, not a rotating control: the cycles reverted on 2026-09-24
failed because the glyph said where you were, not where a tap would take you.

## UI Language Convention

**All user-facing UI text is English by default** (labels, buttons, feedback messages,
tooltips, placeholders). This applies across the whole project — the mood UI
(`o2m/static/mood.html`) and any new interface.
Write new strings in English; translate existing French strings to English when you
touch surrounding code. Some user-facing concepts are
renamed for clarity (e.g. the *valence* control is labelled **Ambiance**).

**Code and code comments are also English by default.** Write all new code,
identifiers and comments in English. When editing a file that still has French
comments, translate the ones you touch. (Chat/explanations to the user stay in the
language the user writes in — this rule is about what lands in the codebase.)

## At rest, the page does nothing

A weak tablet was slow everywhere (2026-12-25), and neither the server nor the queue's
dashboard was the cause: the mood matrix had been redrawn 60 times a second since June,
even scrolled out of sight, only to make the playing track's dot pulse, and each of its
frames repainted the page around it. Page open, music playing, on a browser with no
graphics card: 78 to 100% of a processor before, 25% after; layouts in 4 s, 245 → 16.

- **The matrix is drawn when what it shows changes** (`paintMatrixIfChanged`): looked at
  five times a second, at every frame for half a second after a change or a gesture
  (`wakeMatrix`, called by `setDial`). The playing dot is an element, `#mx-now`.
- **What moves for ever moves by `transform` and `opacity` only.** The equalizer animated its
  `height` and the progress bar had a 1 s transition on its `width`, set four times a second:
  each laid the page out at every frame.
- **To measure**: CDP `Performance.getMetrics` over a few seconds at rest; a trace
  (`devtools.timeline`) names what draws. No graphics card in there: blurs and filters are
  not judged by it.

## Interface Scale: every length goes through `--ui`

**Write every UI length as `calc(Npx * var(--ui))`, never a bare `Npx`.** `--ui`
(`ds/o2m.css` `:root`, **1.1** since 2026-09-24) sizes type, icons, spacing and panels
together — the +10% a browser zoom gave, which read better "almost everywhere". All
the static pages (`mood.html` + `mood.css` + `objgrid.css`, `stats.html`,
`tag_features.html`, `ds/o2m.css`) were converted at once, 844 values. A bare `px`
added later simply stays at 100% and drifts from its neighbours.

Deliberately NOT scaled: viewport units (`vh`/`vw`), media-query and container
conditions (breakpoints are about the screen, not the type), and hairlines `<= 1px`.
A canvas draws in plain numbers, so the mood matrix multiplies its fonts, marks and
hit radius by `UI_SCALE`, read from `--ui` in `readThemeColors`.

**Why not CSS `zoom`**, which would have been one line: measured in the three
engines, `zoom` inflates `vh` in Chromium and Firefox (a 50vh block became 55vh, so
full-height layouts overflow) and, in WebKit — every iPhone — hands back
`getBoundingClientRect()` values in unzoomed space while the pointer stays in screen
space, which breaks every drag that compares the two (the matrix, the dials). Scaling
the lengths themselves keeps all measurement code exact: menus, tooltips, the mosaic
FLIP and the hero-title fit measure the real rendering and needed no change.

**Two rules that are easy to get wrong:**
- **Inside an SVG, nothing multiplies by `--ui`** (`svg * { --ui: 1 }`): the `<svg>` box
  is already scaled and its viewBox stretches everything drawn in it, text included. A
  font-size that also scaled was applied twice (x1.21 against the arc) — the centre
  labels of the Basic dials ran out of their dial.
- **Scoping `--ui` locally is not enough on its own.** A custom property that uses
  `var()` is computed where it is DECLARED — `--t-label`, `--sp-3` are finished lengths
  from `:root`, at 1.1. A block kept at 100% therefore uses the class `.ui-100`
  (`ds/o2m.css`), which resets `--ui` AND re-declares the tokens computed from it. The
  Basic dials (`#basic-dials.ui-100`) are the one place that uses it: they were the
  one thing that already read well, and are pixel-identical to before.

The 100% sheets are kept in `backup/css-ui-100-2026-09-24/` (local copy) and at the
git tag `css-ui-100`; setting `--ui: 1` also gives back the old sizes exactly.

## Icon Convention

**Never use emoji as icons.** Use the project's chosen B&W icon set:
**Feather / Lucide-style inline SVG** — stroke-based, `viewBox="0 0 24 24"`,
`fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"
stroke-linejoin="round"`, sized via CSS (`width/height`). They inherit `currentColor`
so they adapt to every theme automatically. This applies everywhere (mood UI,
new interfaces): playback controls, footer links, the details-panel lock/heart, status
glyphs, etc. When you touch code that still has emoji icons (e.g. 🔒 ♥ ⚡), replace them
with the equivalent Feather/Lucide SVG.

## Environment Variables

All service configuration is via `.env` file (not committed). Key variables:
- `PORT_MOPIDY`, `PORT_MPD`, `PORT_O2M_API`, `PORT_SNAPSERVER_*`, `PORT_MYSQL`, `PORT_PHPMYADMIN`
- `DB_NAME`, `DB_USERNAME`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT`, `DB_TYPE`
- `SPOTIPY_CLIENT_ID`, `SPOTIPY_CLIENT_SECRET`, `SPOTIPY_REDIRECT_URI`
- `SPOTIFY_USERNAME`, `SPOTIFY_PASSWORD`, `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET`
- `HOST_MOPIDY`, `O2M_DISCOVER_LEVEL`, `O2M_DEFAULT_VOLUME`, etc.
- `MUSIC_DIR` — host directory behind the music volume (default `./data/music`). The
  numbered instances share `/home/o2m/music`; see the offline section.
- `SPOTDL_CACHE_MAX_GB` — ceiling on the server-side download cache (default 10, `0` = no
  cap). See the offline section: the 30-day `SPOTDL_CACHE_DAYS` expiry is not a limit.
- `SPOTDL_SPOKEN_SHARE` — part of the cap kept for unheard episodes and videos (default
  `0.25`, `0` = no reserve). See `cap_victims`.
- `SPOTDL_PRUNE` — may this instance delete from the cache (default `1`). Set `0` on every
  instance but one when the cache is shared.
- `SPOTDL_QUEUE_PAUSE` (default `10`) / `SPOTDL_THROTTLE_WAIT` (default `300`) — seconds
  between two on-demand tracks, and after YouTube has refused us. See the Pi paragraph
  above: a queue served flat out is what earns the refusal.
- `SPOTDL_SPOKEN_ONLY` — run `spotdl/cache.py` as the spoken half plus the pruner, with no
  music queue and no nightly box pass (default `0`). What a native install uses: there is no
  spotdl package on a Pi, and none is needed for a podcast or a video — that queue is an
  HTTP fetch of o2m's own `/api/audio`. Same file in both shapes on purpose: one downloader,
  one naming scheme (`spoken_stem`, a sha1 so a file is interchangeable between instances),
  one registration path, one pruner.
- `SPOTDL_BOX_PASS` — may the nightly pass prefetch the pinned boxes (default `1`). Set `0`
  on a small disk: the pass is a GUESS about what will be wanted, and against a 2 GB ceiling
  28 pinned boxes only thrash the cache, evicting what a device actually asked for. It is
  what `SPOTDL_BOX_UIDS` cannot say — that flag restricts WHICH boxes and never none, and a
  uid that does not exist makes `run_cache` return *before* `run_maintenance`, taking the
  nightly expiry with it. With the pass off, the on-demand queues and the pruner stay on.
- `O2M_CACHE_POOL` — which cache pool (i.e. which DISK) this instance's downloads land on.
  Default `shared`, which is the previous behaviour; set it only on an instance that does
  not share `MUSIC_DIR` (a Raspberry Pi). Read as an environment variable rather than an
  `o2m.conf` key so it sits beside `O2M_MUSIC_MOUNT`, which it describes the other half of:
  on the Pi both live in the same systemd drop-in. See the offline section.
- `LASTFM_API_KEY` — optional: a key with a Last.fm Pro subscription replaces the open data
  behind genres, moods and similar artists
- `RADIOFRANCE_API_KEY` — Radio France OpenAPI token (show catalogue, episodes, subjects).
  Without it the RF features degrade silently: livemeta (now-playing on live streams) and
  plain RSS feeds keep working, `rf:show:` / `rf:sujet:` do not.

Note: `.env` changes need `docker compose up -d` to be injected — a `restart` reuses the
old environment.
