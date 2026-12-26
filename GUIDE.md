# Using O2M

*[En français](GUIDE.fr.md)*

O2M is installed and the page opens: this guide takes it from there. To install it, see
[INSTALL.md](INSTALL.md).

- [Five minutes to start](#five-minutes-to-start)
- [Your first box](#your-first-box)
- [The two dials](#the-two-dials)
- [Why is this playing?](#why-is-this-playing)
- [Teaching O2M your taste](#teaching-o2m-your-taste)
- [The states of a track](#the-states-of-a-track)
- [Smart patterns](#smart-patterns)
- [Boxes that follow the day](#boxes-that-follow-the-day)
- [Podcasts, news and radio](#podcasts-news-and-radio)
- [Where the sound comes out](#where-the-sound-comes-out)
- [Objects](#objects)
- [What leaves your server](#what-leaves-your-server)
- [With a group, a class, a study](#with-a-group-a-class-a-study)

## Five minutes to start

A **box** is something you switch on: an album, a few playlists, a radio, a podcast, or a
rule such as "what I usually play at this hour". Switch on several and they feed **one
queue**.

The page has two views of the same engine:

| View | Address | For |
|---|---|---|
| **Basic** | `/basic` | four switches (Music, Podcast, Info, Radio), an **All** button, two dials |
| **Full** | `/mood` | every box, the mood map, the queue, the details of each track |

On the Full view:

- **one tap on a box** switches it on, another switches it off and takes its tracks away;
- the **eye** on a box opens its page;
- **one tap on a track** opens its details, **two** play it now, a **long press** lifts it so
  you can move it;
- the small tabs above the boxes show your albums, artists, tags and channels, which switch
  on like boxes. The **die** picks one at random.

On a phone, one section shows at a time: tap its title to change.

## Your first box

1. Open the **details** of any track and tap the padlock: *Enable editing*. O2M asks you to
   sign in with Spotify, unless it was installed with `edit_open`.
2. At the end of the boxes, tap **New box**, then **Guided**.
3. Choose a kind: Music, Podcasts, Info or Radio. Give it a name.
4. Add content: **Browse** your playlists and albums, **Search**, or pick a **Smart pattern**.
5. Keep the order on *Smart shuffled*, then **Create box**.

Good first boxes:

| Box | Content |
|---|---|
| Everyday | the smart pattern *Auto mix* |
| Morning | *News flash (scheduled)*, and your radio |
| To finish | *Unfinished podcasts* |
| One artist, one label, one mood | a few albums and playlists |

A box adds about as many items as its *Max tracks* says, shared equally between its lines:
three playlists in a box of 30 give about ten tracks each.

## The two dials

**Discovery**, from *focused* (0) to *crazy* (10), decides how far O2M goes from what you
know. This is what the *Auto mix* draws from:

| Source | 0 | 5 | 10 |
|---|---|---|---|
| Your favourites | 33 % | 20 % | 7 % |
| What you usually play at this hour | 27 % | 22 % | 17 % |
| Your playlists | 27 % | 22 % | 17 % |
| Your saved albums and artists | 13 % | 15 % | 17 % |
| Recently promoted, still to be sorted | 0 % | 5 % | 10 % |
| New to you | 0 % | 17 % | 33 % |

**Mood** says what it should feel like: *intense, calm, normy, happy, energetic*. The Full
view splits it in two, **Energy** and **Ambiance**. The higher Discovery is, the wider O2M
looks around the mood you asked for.

A new setting applies to the boxes that depend on it, from the next track. The track playing
is never cut. When a box sets its own mood, a thin ring inside the dial shows it.

## Why is this playing?

Most platforms do not answer that question. In O2M, open the details of the track:

| Line | What it tells you |
|---|---|
| **Source** | the box or the source that brought it |
| **Status** | where it stands in your library ([the states](#the-states-of-a-track)) |
| **Popularity** | its score, out of 10, computed from *your* listening only |
| **Plays**, **Last played** | the facts behind the score |
| **Energy**, **Valence**, **Mood** | how it was matched to the mood |

### Popularity

The score is a formula anyone can read, in
[popularity.py](o2m/o2m_core/popularity.py):

| What you do | What the score does |
|---|---|
| nothing yet | it starts around 3.5 out of 10: neither good nor bad |
| finish it | it goes up, a lot the first time, then less and less. How fully you listen counts for about two thirds, how often for one third |
| skip it | it goes down. Always skipped, it loses half |
| tap the heart | + 1 |
| keep it in several playlists | up to + 1 |
| discover it | a small bonus, which fades over the following weeks |
| reject it (struck heart) | 0 |

**It does not wear out.** A track you loved and have not heard for a year keeps its score.

### Time

What moves with the calendar is the rest. A track you have just heard is twenty times less
likely to be drawn, then recovers little by little: five days, up to ten for those you play
most. O2M also counts how much other music has played since, and keeps the stricter of the
two.

### Together

A track's chance is its popularity, times its rest, times how close it is to the mood you
asked for. At Discovery 0 the score weighs heavily; at 10 it does not count at all. The rest
always does.

### The whole queue

The **queue dashboard**, at the head of the Mood section, shows the same thing for the whole
queue: how much is new to you, where it comes from, what you have never played. During a
fill it shows how many candidates were weighed, and how many were kept.

**What is less certain.** The mood of a track is mostly measured by an outside service.
Checked against 349 tracks set by hand, its energy fell on the right side 79 % of the time,
but bright or dark only 62 %, hardly better than always giving the same answer. Correct a
mood that sounds wrong, in the details: O2M never overwrites what you set.

## Teaching O2M your taste

You mostly teach it by listening.

| What you do | What O2M makes of it |
|---|---|
| listen to a new track to the end, 2 to 5 times (fewer when Discovery is high) | it moves to **incoming**, a playlist for you to sort ([an option](#the-states-of-a-track)) |
| skip a track | its score goes down a little. One skip never condemns it |
| skip an incoming track twice, and at least once for every two full plays | it goes to the **trash** |
| skip a library track three times, and twice as often as you finish it | it leaves the playlist it came from. Never a favourite |
| tap the **heart** | favourite: it comes back more often |
| tap the **struck heart** | it leaves the queue and is not drawn again. Tap again to change your mind |

Something you ask for by name (*Play now*, *Play next*) always plays.

## The states of a track

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/schemas/life-dark.png">
  <img alt="The life of a track over 90 days: its popularity, its chance of being drawn, and its states, new, incoming, library, favorites." src="docs/schemas/life-light.png">
</picture>

The *Status* line of a track says where it stands with you.

| State | What it means | How a track gets there |
|---|---|---|
| **new** | new to you, or nearly | by default |
| **incoming** | you liked it enough: it waits in a playlist for you to file it | after enough full plays: 5 at Discovery 0, 4 from 1 to 4, 3 from 5 to 8, 2 from 9 |
| **library** | part of your collection | you file it in a playlist that one of your boxes plays; it changes at the next play from there |
| **favorites** | what you love | you tap the heart; it changes at the next play as a favourite |
| **trash** | not drawn again | skipped at least twice while in incoming, and at least once for every two full plays |
| **hidden** | set aside: the children's music, a party playlist | played from a box typed *hidden*. It only comes back when you switch such a box on |

Podcasts and news have their own states, *podcast* and *info*: they are heard once, with no
score and no rest.

**Two of these moves are an option.** Going to *incoming* and going to the trash write to your
Spotify playlists, so they need two things. First the setting: `O2M_OPTION_AUTOFILL_PLAYLISTS`
in `.env` with Docker, where the example file turns it on; `option_autofill_playlists` in
`o2m.conf` elsewhere, where it starts off. Then a box of type *incoming* and one of type
*trash*, each holding one of your Spotify playlists. Without them a track stays *new*, and its
score still follows your listening.

## Smart patterns

A line of a box can name an album or a radio. It can also ask your history a question: the
answer changes as you listen. In the box editor they are under **Smart pattern**.

| In the editor | Line | What it plays |
|---|---|---|
| Auto mix | `auto:library` | the full mix: favourites, habits, playlists, albums, tracks to sort and new ones, dosed by Discovery |
| Usual tracks for this hour | `now:library` | what you usually finish at this hour. Discovery widens the window, up to five hours either side |
| Daily habits | `herenow:library` | half of the above, half from your saved albums |
| O2M favorites | `o2m:favorites` | a draw among the tracks with a heart |
| New, not finished yet | `newnotcompleted:library` | new tracks you finished at least once and never skipped |
| Recent additions | `newrecent:library` | tracks of your saved albums and favourites that you have never played |
| Random saved album / artist | `albums:spotify` | one album you saved, in order, or an artist you follow |
| Unfinished podcasts | `podcasts:unfinished` | long episodes and videos you started, the latest first |
| News flash (scheduled) | `infos:library` | the latest French bulletin of France Inter or France Culture, or nothing if you have heard it |
| All podcast / info / radio sources | `meta_podcasts`, `meta_infos`, `meta_radios` | that kind of source, from all your boxes |
| Everything | `meta_all` | alone in a box, the **All** button as an object |

`tag:jazz` plays all your tracks carrying that tag, and `rf:sujet:climat` the Radio France episodes
on a subject.

## Boxes that follow the day

A line of a box can apply at some hours only. On the box's page, switch the content to **Raw**:

```
#Morning
07:00-09:00 > infos:library
#Evening
19:00-23:30 > {
  mood:calm
  dl:2
  auto:library
}
```

- `#` before a line names it. `#` in front of a line switches it off.
- `mood:calm` and `dl:2` (Discovery) are settings: they win over the dials until you touch
  them.
- `box:` followed by a box's identifier includes that whole box in this one.

*Line syntax*, under the content, reminds you of all this. The complete list is in
[CLAUDE.md](CLAUDE.md#box-data-the-complete-line-reference).

## Podcasts, news and radio

- An episode **resumes where you left it**. Finished, it does not come back by itself.
- *News flash* plays the latest bulletin or nothing, never yesterday's.
- A channel's page has a **Skip intro** (the advertisement at the start) and a **Volume
  boost**. A radio has a **Play limit**, after which O2M moves on.
- Paste the address of a web page in the search: O2M lists what can be played in it. It does
  not work with every site.

## Where the sound comes out

| | |
|---|---|
| **On the server or the Pi** | your phone is only a remote control. Several phones can share it |
| **On this device** | the headphones button turns the phone or computer into a speaker, in time with the others. It is there when O2M was installed with Snapcast |
| **Offline** | the cloud button. First tap: the queue is downloaded while the server keeps playing. Second tap: this device plays its own files, network or not. Third tap: back to the server |

Offline, what you play is kept, then sent to the server when it is back. In *Settings →
Listening*, choose how much room downloads may take, and switch on *Box subscriptions* to
keep chosen boxes ready. Reopening the page without a network needs O2M to be served over
HTTPS.

## Objects

A card, a figurine or a record sleeve with an NFC tag plays its box when you put it down, and
stops it when you take it away. You need a [reader](INSTALL-PI.md#objects-the-nfc-reader), or
[Home Assistant and your phone](homeassistant/README.md#ideas).

**Linking a new tag to a box cannot be done from the page yet.** Create the box, then write
the tag's identifier in the database. An NFC app on a phone shows it: remove the colons, keep
the capitals.

```sql
UPDATE box SET uid = '04A31B7C925E80' WHERE description = 'Sunday morning';
```

Do it before you include that box in another one, which refers to it by this identifier.

## What leaves your server

Your listening history (what, when, how far) and your boxes are stored in a database on your
server. Nobody else keeps them for you: back it up.

To work, O2M does ask others:

| Who | What they receive |
|---|---|
| Spotify, if you use it | what it plays for you (it keeps its own history of it), your likes and the playlists O2M edits |
| ReccoBeats | the Spotify identifiers of tracks, to measure their mood |
| ListenBrainz, Wikidata | artists, titles or their identifiers, for genres and similar artists |
| LRCLIB, lyrics.ovh | the title and artist playing, for the lyrics |
| Radios, podcast hosts, YouTube | the request for what you play from them |

O2M tells none of them who you are, except Spotify, where you are signed in. But each sees your
server's internet address, as any site does. *Copy public link*, in your favourite episodes, publishes that list to whoever has the
link. *New link* cancels the old one.

## With a group, a class, a study

O2M runs on open rules and its own data, so it can serve to show what a recommendation is.
Three things to try:

1. **Turn one dial.** Switch *Auto mix* on at Discovery 0, look at the queue dashboard, then
   do it again at 10. Same library, same person: what changed, and who decided it?
2. **Follow one track.** Note its popularity, play it to the end, skip it another day, and
   look again. The formula explains each step.
3. **Find the engine wrong.** Look for ten tracks whose mood seems wrong to you, and compare
   with your neighbour. Is it a mistake, or a matter of taste?

Worth knowing beforehand:

- **One installation has one history.** Everyone who uses it feeds the same scores: O2M does
  not tell people apart. For separate profiles, install it several times.
- **Whoever reaches the page controls the music.** There is no login, only editing is
  protected. In a public place, see [INSTALL.md](INSTALL.md#before-you-open-it-to-the-internet).
- Free sources (your files, radios, podcasts) are enough. A personal Spotify account is not
  meant for playing music in public.
- The *Stats* page shows the history. Raw data is in the database, in the tables `track` and
  `stats_raw`. If other people use your O2M, tell them that their listening is recorded.
