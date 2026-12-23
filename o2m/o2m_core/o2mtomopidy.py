import datetime, time, sys, contextlib, random, subprocess, os, threading, math, re
#import numpy as np
import random
from mopidy_podcast import Extension, feeds
from urllib import parse, error as url_error

import o2m_core.util as util
from o2m_core.dbhandler import DatabaseHandler, Track, Stats_Raw, Box
from o2m_core.o2mmodels import Playlist
from o2m_core.spotifyhandler import SpotifyHandler, SpotifyRateLimited
from o2m_core import radiofrance as rf
from o2m_core import boxdirectives as bdir
from o2m_core import webmedia
from o2m_core import selection
from o2m_core import boxbudget
from o2m_core import episodeid
from o2m_core.fillprogress import FillProgress, line_label
from o2m_core import virtualbox as vbox
from o2m_core.fairlock import FairRLock
from o2m_core.player import InertPlayer

'''
option_type 
- normal
- favorites
- new
- incoming
- hidden
- trash
- podcast
'''

class O2mToMopidy:
    activecards = {}
    activeboxs = []
    last_box_uid = None

    suffle = False
    max_results = 50
    default_volume = 70  # 0-100
    discover_level = 5  # 0-10
    podcast_newest_first = False
    option_sort = "desc"
    expand_pick_mode = "hybrid"  # smart-selection variant: hybrid (P0) | temp (P1) | band (P2)
    cooldown_hours = 8.0         # (legacy) kept for reference; the played cooldown is now multi-day (cooldown_days)
    cooldown_mult = 0.05         # weight floor: multiplier at age 0 (just played), ramps back to 1 over the window
    cooldown_days = 5.0          # base played-cooldown window (days); a just-played track eases back to full over this
    cooldown_rc_ref = 20         # read_count giving the max window stretch (heavy-rotation tracks rest ~2× longer)
    cooldown_plays = 150         # rotation depth: OTHER music plays a track must wait out, stretched like cooldown_days
    cooldown_curve = 2.0         # ramp exponent of both windows (1 = linear); see selection._ramp
    exploit_sharpness = 1.3      # P0 exploit weight exponent (affinity**this); 2 was too repetitive
    served_cooldown_min = 30.0   # minutes; tracks just SERVED (selected) are down-weighted
    served_mult = 0.1            # weight multiplier applied within the served-cooldown window
    rest_pop_factor = 0.7        # _mood_pick: gentler popularity exponent on the off-mood fallback (1=full)

    avg_stats = {}

    def __init__(self, mopidyHandler, configO2m, configMopidy, logging):
        # `activeboxs` is declared as a CLASS attribute above (line 24) — a mutable
        # default shared by every instance unless shadowed here. Without this,
        # self.activeboxs.append(...)/.remove(...) mutate that one shared list, so
        # state can leak across O2mToMopidy re-instantiations within the same
        # process (main.py's connect-retry loop) — observed as boxes appearing
        # "already active" with no user action (stuck-boxes-like symptom).
        self.activeboxs = []
        self.configO2M = configO2m["o2m"]
        #self.configMopidy = configMopidy
        self.dbHandler = DatabaseHandler()  # Database management
        self.mopidyHandler = mopidyHandler  # Websocket mopidy for reading control
        self.spotifyHandler = SpotifyHandler() # Spotify API
        self.spotifyHandler.set_db_handler(self.dbHandler)  # enable local cache
        self.spotifyHandler.set_mopidy_handler(mopidyHandler)  # fallback source for playlists
        self.library_name_cache = {}  # Cache to avoid repeated Spotify lookups for names
        self.library_link_from_track_cache = {}  # Cache: (track_uri, hint) -> full library uri
        # Central per-track registry keyed by Mopidy tlid (always unique).
        # Replaces the parallel box.tlids / box.uris / box.option_types / box.library_link lists.
        # {tlid: {'uri': str, 'option_type': str, 'library_link': str, 'box_id': str}}
        self._track_info = {}
        # tlids whose playback o2m itself cut short (a box deactivated, the
        # tracklist cleared): their 'ended' event is not a listener's skip.
        self._interrupted_tlids = set()
        self._play_limit_tokens = {}       # tlid -> token of its live play-limit check
        self._start_watch = {}             # tlid -> (token, restarts) of its stalled-start check
        self._volume_boost = None          # {tlid, base, set}: the boost the mixer carries now
        # (owner box uid, uri) → the box LINE that drew it ('tag:jazz',
        # 'spotify:artist:…'). tracklistappend_box returns one flat uri list per
        # box, so add_tracks used to GUESS the source from the box's first
        # spotify:/tag: line — a box holding a playlist and a tag labelled every
        # track with the playlist. Consumed (popped) by add_tracks.
        self._source_hint = {}
        # Serialize box add/remove/reload ops (Flask HTTP threads + mopidy-event thread). RLock
        # is reentrant so a cascade (box: include) re-enters on the same thread without deadlock,
        # and the `with` release is exception-safe (a failed load no longer wedges the mutex).
        # FAIR: waiters are served in arrival order, so boxes put down one after
        # another fill in that order (an RLock promises no order at all).
        self._box_lock = FairRLock()
        # A box waiting its turn WAITS: a remote ALL alone takes ~35s, and the old
        # 30s bound let a tag put down meanwhile run alongside it — the concurrent
        # mutation of activeboxs this lock exists to prevent. The bound left is a
        # safety net against a wedged op (a Mopidy call that never returns), not
        # a queueing policy; reaching it is a bug, and logged as one.
        self._box_lock_timeout = 600
        # capture_fill answers a resolution request (Mopidy browsing a box) and
        # refuses rather than wait: that caller is waiting on a screen.
        self._capture_lock_timeout = 30
        # How many fills are running right now, whoever asked (a page, an NFC tag,
        # the IR remote, the watchdog). The pages only know the fills THEY started,
        # so this is what lets every interface hold its dials during the others —
        # and what lets POST /api/mood refuse instead of racing them.
        self._fills = 0
        # Recommendation replacements deferred until playback has started (see
        # _deferred_replacements). None outside a box fill; only the thread that
        # opened the fill defers, other threads' add_tracks replace inline.
        self._replace_jobs = None
        self._replace_owner = None
        # One ordering per operation (see _ordering_batch): depth of the batch,
        # the thread that holds it, and whether a fill inside it skipped a
        # whole-queue reorder that the outermost owner now owes.
        self._order_depth = 0
        self._order_owner = None
        self._order_pending = False
        self._fills_mutex = threading.Lock()
        self.progress = FillProgress()   # what the running fill is doing (the page's dashboard)
        # Trigger key → monotonic time it was last seen in flight or finished.
        # Swallows the repeats of a remote key held down and NFC double reads.
        self._triggers = {}
        # PLAYED uri → the uri o2m keeps history under. Two things need it, for
        # the same reason: a downloaded Spotify track is played from file://,
        # and an 'web:' media is played from a signed CDN url that is worthless
        # tomorrow. In both cases Mopidy reports back the uri it was handed,
        # and stats must land on the stable one.
        self._played_to_canonical = {}
        # local_uris Mopidy refused to add (see _add_resolved): never substituted again
        # in this process, so a missing file costs one retry, not one per fill.
        self._local_refused = set()
        # 'web:' media uri → the page it was discovered on. The page is the
        # Referer an embed-only video needs, and it reaches the DB only once
        # the item is stored, so the fill that just found it answers first.
        self._web_pages = {}
        self._rf_published = {}      # RF episode uri → 'YYYY-MM-DD' (rows may not exist yet at fetch time)

        if "api_result_limit" in self.configO2M:
            self.max_results = int(self.configO2M["api_result_limit"])

        if "default_volume" in self.configO2M:
            self.default_volume = int(self.configO2M["default_volume"])
        self.current_volume = self.default_volume

        if "discover_level" in self.configO2M:
            self.discover_level = int(self.configO2M["discover_level"])
        #Wether discover_level is on from the outside (api) or not
        self.discover_level_on = False

        # Mood interface settings — global context defaults (0.5 = neutral/mean "5/5")
        self.mood_energy = 0.5     # float 0.0-1.0 target energy
        self.mood_valence = 0.5    # float 0.0-1.0 target valence (ambiance)
        self.mood_genres = []      # list of genre name strings

        # ── Who wins: the box's own mood/DL, or the dials? ───────────────────
        # A box states an intent ("this object is calm"); so does a hand on a dial.
        # The later one wins, which is why these are timestamps and not booleans:
        # touching a dial outranks the active box, and putting a new object down is
        # itself a fresh intent that outranks the dial again. A session-wide boolean
        # (what discover_level_on still is, kept for the legacy paths) could only
        # say "the dials have spoken, forever".
        self._ui_touched_at = {'dl': None, 'mood': None}
        self._box_activated_at = None
        # Who included whom: child uid -> parent uid. An included box is part of the
        # object you put down, so it plays under that object's mood and discover level
        # unless it states its own. A durable map rather than a stack around the fill:
        # the question is asked again long after — when the dials refresh, and when the
        # end-of-track recommendations pick what to add next to a track belonging to
        # the child. A stack was empty by then and the inheritance silently vanished.
        self._box_parent = {}
        # Box views of the offline cache: (uri, view path) waiting to be written.
        self._membership_q = []
        self._membership_lock = threading.Lock()
        self._membership_thread = None
        # child uid -> the share of its parent's budget it was filled with
        self._box_share = {}
        # Children a cascade switched ON itself (not already active when it
        # included them): switching the parent off switches these off too.
        self._cascade_owned = set()

        # ── Radio now-playing + auto-save to library ─────────────────────────
        self._radio_np = None          # last known {title,artist,album,key,is_music,source} for the UI
        self._radio_last_key = None     # step/title id of the track currently on air (change = prev finished)
        self._radio_last_meta = None    # meta of the track currently on air
        self.radio_poll_sec = 15        # how often the watcher polls the active radio
        self.radio_save_min_dl = 5      # discover_level threshold to auto-save a finished radio track
        # Radio France stations keyed by EXACT stream slug → (livemeta id | None,
        # is_music, full name). Exact-slug matching (not substring) so e.g.
        # 'monpetitfranceinter' is NOT swallowed by 'franceinter'. id=None → known
        # station with no livemeta feed (show the name only, no live track).
        self._RF_STATIONS = {
            'fip':                 (7,    True,  'FIP'),
            'fiprock':             (64,   True,  'FIP Rock'),
            'fipjazz':             (65,   True,  'FIP Jazz'),
            'fipgroove':           (66,   True,  'FIP Groove'),
            'fipworld':            (69,   True,  'FIP Monde'),
            'fipnouveautes':       (70,   True,  'FIP Nouveautés'),
            'fipreggae':           (71,   True,  'FIP Reggae'),
            'fipelectro':          (74,   True,  'FIP Electro'),
            'francemusique':       (5,    True,  'France Musique'),
            'franceinter':         (1,    False, 'France Inter'),
            'franceinfo':          (2,    False, 'France Info'),
            'franceculture':       (4,    False, 'France Culture'),
            'monpetitfranceinter': (None, False, 'Mon Petit France Inter'),
        }
        # The same stations as the OpenAPI's StationsEnum, for `live` (radiofrance.
        # live_now) — asked when livemeta has nothing covering now.
        self._RF_LIVE_ENUM = {
            'fip': 'FIP', 'fiprock': 'FIP_ROCK', 'fipjazz': 'FIP_JAZZ',
            'fipgroove': 'FIP_GROOVE', 'fipworld': 'FIP_WORLD',
            'fipnouveautes': 'FIP_NOUVEAUTES', 'fipreggae': 'FIP_REGGAE',
            'fipelectro': 'FIP_ELECTRO', 'francemusique': 'FRANCEMUSIQUE',
            'franceinter': 'FRANCEINTER', 'franceinfo': 'FRANCEINFO',
            'franceculture': 'FRANCECULTURE',
        }
        # Station brand logos — the "repli 1" fallback shown as the cover when the
        # live feed carries no usable artwork (shows, station-only, streams). Keyed by
        # the same exact slug; FIP webradios share the FIP logo, PFI reuses France
        # Inter's. Public Wikimedia Commons PNG rasterisations (stable content URLs).
        # Superseded per-item by the real OpenAPI visual once the key resolves it.
        _L_FIP = 'https://upload.wikimedia.org/wikipedia/commons/thumb/1/16/FIP_logo_2021.svg/250px-FIP_logo_2021.svg.png'
        _L_INTER = 'https://upload.wikimedia.org/wikipedia/commons/thumb/a/a0/France_Inter_logo_2021.svg/250px-France_Inter_logo_2021.svg.png'
        self._RF_LOGOS = {
            'fip': _L_FIP, 'fiprock': _L_FIP, 'fipjazz': _L_FIP, 'fipgroove': _L_FIP,
            'fipworld': _L_FIP, 'fipnouveautes': _L_FIP, 'fipreggae': _L_FIP, 'fipelectro': _L_FIP,
            'francemusique': 'https://upload.wikimedia.org/wikipedia/commons/thumb/6/6c/France_Musique_logo_2021.svg/250px-France_Musique_logo_2021.svg.png',
            'franceinter': _L_INTER,
            'franceinfo': 'https://upload.wikimedia.org/wikipedia/commons/thumb/0/03/Franceinfo.svg/250px-Franceinfo.svg.png',
            'franceculture': 'https://upload.wikimedia.org/wikipedia/commons/thumb/d/d6/France_Culture_logo_2021.svg/250px-France_Culture_logo_2021.svg.png',
            'monpetitfranceinter': _L_INTER,
        }
        # Radio France OpenAPI key (developers.radiofrance.fr) — optional. When set,
        # it will be used to resolve real show/station visuals (UUID → image URL);
        # until then the station logos above are the fallback cover.
        self._rf_api_key = (self.configO2M.get('radiofrance_api_key', '') or '').strip() or None

        if "podcast_newest_first" in self.configO2M:
            self.podcast_newest_first = self.configO2M["podcast_newest_first"] 

        if "option_sort" in self.configO2M:
            self.option_sort = self.configO2M["option_sort"] 

        if "option_autofill_playlists" in self.configO2M:
            self.option_autofill_playlists = self.clean_bool(self.configO2M["option_autofill_playlists"])
        else: self.option_autofill_playlists = False

        if "option_add_reco_after_track" in self.configO2M:
            self.option_add_reco_after_track = self.clean_bool(self.configO2M["option_add_reco_after_track"])
        else: self.option_add_reco_after_track = False

        self.default_box_uid = self.configO2M.get("default_box_uid", "").strip() or None
        self._health_check_last = 0  # cooldown gate for check_active_boxes_health
        self._health_empty = None    # boxes a refill left empty (nothing to play)
        # The degraded player: the cache read with no database, and the uid it
        # is playing right now (see play_from_cache). Empty on every instance
        # whose database answers, which is all of them until one does not.
        self._cache_reader = None
        self._cache_playing = ''

        if "shuffle" in self.configO2M:
            self.shuffle = self.clean_bool(self.configO2M["shuffle"])

        if "username" in configO2m["spotify"]:
            self.username = configO2m["spotify"]["username"] 

        if "enabled" in configO2m["local"]:
            self.local = self.clean_bool(configO2m["local"]["enabled"])

        if "default_box" in self.configO2M:
            self.default_box = self.configO2M["default_box"]
        else:
            self.default_box = None

        if "fix_stats" in self.configO2M:
            self.fix_stats = self.clean_bool(self.configO2M["fix_stats"])
        self.starting_mode(clear=True)

        self.avg_stats = self.stats_average()
        #Example : print (f"{self.avg_stats['new']['read_count_end']}")

#MISC
    def clean_bool(self,str1):
        try:
            return bool(eval(str(str1).lower().capitalize()))
        except Exception as val_e: 
            return False

    def stats_average(self):
        """The cohort averages a play is compared against (promotion, demotion).

        Fifteen queries, and they were the LAST thing __init__ did — so on an
        instance whose database is somewhere else they were the last thing
        standing between it and starting at all: the handler could not be built,
        main.py's retry loop slept ten seconds and went round again, and Flask
        never came up. Guarded per query, so a link that dies halfway through
        still leaves a usable structure.

        **An average nobody could read must not read as zero.** Every rule that
        consumes this compares with `>` or `>=`, so zero means "every track
        beats its cohort" and the first thing played would be promoted to
        favourites on a database that simply was not answering. Infinity is what
        "not known" means here: nothing crosses it, in either direction. A
        genuinely empty cohort still reads 0, as it always did — that is a
        measurement, not a hole.
        """
        stats = {}
        missed = 0
        # Ask the verdict ONCE. Guarding each query is what keeps the handler
        # buildable; it is not what makes it quick, because every one of the
        # fifteen then pays the connect timeout over again to rediscover what
        # the first already knew — measured on pi1 against a blackholed address
        # at a 3s timeout, and `db_connect_timeout` is 15 in production.
        known_away = not self.dbHandler.db_available()
        for i in {'new','library','incoming','favorites','hidden'}:
            stats2 = {}
            for j in {'read_end','read_count','read_count_end'}:
                if known_away:
                    missed += 1
                    stats2[j] = float('inf')
                    continue
                try:
                    value = self.dbHandler.get_avg_stat(option_type=i,column=j)
                except Exception as e:
                    if not missed:
                        self.dbHandler.db_note_failure(e)
                    missed += 1
                    value = float('inf')
                else:
                    if value is None:
                        value = 0
                stats2[j]=value
            stats[i]=stats2
        if missed:
            print(f"\n\nSTATS unavailable ({missed} of 15 averages): nothing is "
                  f"promoted or demoted until the database answers")
            return stats
        print("\n\nSTATS")
        print("\n".join("{} {}".format(k, v) for k, v in stats.items()))
        return stats

#LOCAL CACHE RESOLUTION
    def _resolve_uri(self, uri):
        """Return the local file URI if this track (Spotify, or an episode or a video
        the server keeps) was downloaded, else original.

        The file is checked before it is substituted, whenever this container can
        see the music volume. A `local_uri` outlives its file more easily than it
        looks: the cache cleaner swallows the error if its unregister call fails,
        and once several instances share one cache directory the one that prunes
        is not always the one holding the row. Handing Mopidy a path to a missing
        file turns a track that would have streamed from Spotify into a playback
        failure — so an absent file simply means "not downloaded".
        """
        if not uri:
            return uri
        if webmedia.is_web_uri(uri):
            return self._resolve_web(uri)
        # An episode or a video the server keeps (spotdl's spoken queue) plays
        # from its file too: no network, no expiring url. Resume, ad-skip and
        # stats read the canonical uri back through _played_to_canonical.
        if not (uri.startswith('spotify:track:')
                or self.dbHandler._is_spoken_cacheable(uri)):
            return uri
        try:
            local = self.dbHandler.get_local_uri(uri)
            if local:
                if local in self._local_refused or not self._local_file_present(local):
                    return uri
                self._played_to_canonical[local] = uri
                return local
        except Exception:
            pass
        return uri

    def _local_file_present(self, local_uri):
        """True if the file behind a `local_uri` is really there.

        One definition, in `offline.file_present`: the download queue asks the
        same question before queueing a track (`request_offline`), and a rule
        with a subtlety in it — no mount means trust the database — drifts as
        soon as it is written twice."""
        from o2m_core import offline
        return offline.file_present(local_uri)

    def _web_referer(self, uri):
        """The page an 'web:' media was found on.

        Not a detail: an embed-only Vimeo — which is what a film's own site uses —
        answers "Cannot download embed-only video without embedding URL" to every
        direct request and resolves only when that page is sent as Referer.

        It is read from `Track.channel_id`, the column that already means "the
        source this episode belongs to", with the in-process map from the fill
        that just discovered it as the fallback — the row may not be written yet
        the first time a media is played."""
        page = self._web_pages.get(uri)
        if page:
            return page
        try:
            row = self.dbHandler.get_stat_by_uri(uri)
            if row and row.channel_id and str(row.channel_id).startswith('http'):
                return row.channel_id
        except Exception:
            pass
        return None

    def _resolve_web(self, uri):
        """An 'web:' uri → the url Mopidy can open, resolved as late as we can.

        Late on purpose. The signed url carries its own expiry — 5.8 hours for
        the Vimeo measured while writing this — and a tracklist holding four
        hour-long conferences reaches its last one well after that. Resolving at
        fill time and storing the result would be a tracklist that rots while it
        waits.

        The reverse mapping is the other half: Mopidy reports playback against
        the uri it was handed, so without it every stat, every resume position
        and every cooldown would be recorded against a CDN url that means nothing
        tomorrow."""
        entry = webmedia.resolve_stream(uri, self._web_referer(uri))
        if not entry or not entry.get('url'):
            print(f"web: unresolved {uri}")
            return None
        self._played_to_canonical[entry['url']] = uri
        # The extractor knows the real title, duration and publication date; the
        # page rarely does. These are the three descriptive columns the details
        # panel reads for every other spoken item (name, duration_ms,
        # published_at), so filling them here is what makes an 'web:' track
        # describe itself like a podcast episode rather than as a bare url.
        # Written once, never over an existing value (upsert_episodes' rule).
        try:
            if entry.get('name') or entry.get('length') or entry.get('day'):
                self.dbHandler.upsert_episodes(
                    [{'uri': uri, 'name': entry.get('name'),
                      'length': entry.get('length'), 'day': entry.get('day')}],
                    option_type=self._spoken_type_for_uri(
                        self._web_referer(uri) or uri, entry.get('length')))
        except Exception as e:
            print(f"web: metadata {uri}: {e}")
        return entry['url']

    def _resolve_uris(self, uris):
        """Resolve a list of URIs, substituting local files where available.
        Defensive: coerce a bare string to a list and drop non-URI tokens (no ':'
        scheme) so a stray value (e.g. a box id) never reaches mopidy.tracklist.add,
        which would raise 'Expected a list of URIs'."""
        if not uris:
            return uris
        if isinstance(uris, str):
            uris = [uris]
        uris = [u for u in uris if isinstance(u, str) and ':' in u]
        # A None means "this one could not be resolved" (an 'web:' media whose
        # platform refused us). Dropping it here is what keeps the rest of the
        # fill intact — handing Mopidy an 'web:' uri it has no backend for would
        # lose the track just as surely, only without a word in the log.
        return [u for u in (self._resolve_uri(u) for u in uris) if u]

    # ── Playing from the disk, with no database ──────────────────────────────

    def cache_reader(self):
        """The offline cache, read as a playable thing (o2m_core/localcache.py).

        Built on demand and kept, since it caches `index.json` by mtime and a
        tag put down twice should not re-read it.
        """
        if getattr(self, '_cache_reader', None) is None:
            from o2m_core import localcache, offline as offl
            self._cache_reader = localcache.LocalCache(offl.cache_root())
        return self._cache_reader

    def play_from_cache(self, uid, mode='toogle'):
        """Answer a tag from the disk alone: no database, no engine, no network.

        This is the degraded mode pi1 and pi2 exist to have. Their database is
        read over the internet, so holding every byte was useless the moment the
        link went: the base is what says which boxes exist and what they hold.
        The cache answers both — **the NFC uid is in the box folder's name** —
        and this is where that becomes audible.

        It deliberately does NOT go through `box_action`: the engine queries at
        every step (popularity, mood, cooldown, the anti-repeat ladder), so
        reaching it would only rediscover that the base is away, slowly. What
        plays is the view's own order, which is a selection the server made
        earlier — the same bargain the browser's offline mode strikes.

        Returns a dict a route can answer with: `action`, `count`, `label`.
        """
        want = (uid or '').strip()
        if not want:
            return {'action': 'none', 'count': 0, 'label': ''}
        playing = getattr(self, '_cache_playing', '') or ''
        if playing.lower() == want.lower() and mode in ('toogle', 'remove'):
            return self._stop_cache_playback()
        if mode == 'remove':
            return {'action': 'none', 'count': 0, 'label': ''}

        reader = self.cache_reader()
        box = reader.box(want)
        if box is None:
            return {'action': 'unknown', 'count': 0, 'label': ''}
        entries = reader.queue(box)
        if not entries:
            # The folder is there and holds nothing playable: an honest answer,
            # and a different one from a tag the disk has never heard of.
            return {'action': 'empty', 'count': 0, 'label': box.name}
        return self._queue_cache_entries(box, entries)

    def _queue_cache_entries(self, box, entries):
        from o2m_core import offline as offl
        with self._box_ops_lock(), self.filling():
            self._mark_interrupted()
            try:
                self.mopidyHandler.tracklist.clear()
                self._track_info.clear()
            except Exception as e:
                print(f"play_from_cache: clearing the tracklist: {e}")
            added, first_start = 0, 0
            for entry in entries:
                tl = self._add_cache_entry(entry, offl)
                if not tl:
                    continue
                if not added:
                    first_start = entry.start_ms()
                added += 1
            if not added:
                print(f"play_from_cache: Mopidy refused every file of {box.name}")
                return {'action': 'refused', 'count': 0, 'label': box.name}
            self._cache_playing = box.uid
            try:
                self.mopidyHandler.playback.play()
                if first_start > 0:
                    # A spoken item resumes where the server left off, on the
                    # bookmark the index carried — the one piece of the server's
                    # judgement that survives on the disk.
                    self.mopidyHandler.playback.seek(int(first_start))
            except Exception as e:
                print(f"play_from_cache: starting playback: {e}")
            print(f"play_from_cache: {box.name} — {added} file(s) from the disk")
            return {'action': 'add', 'count': added, 'label': box.name}

    def _add_cache_entry(self, entry, offl):
        """Add one file, trying the second spelling only if the first added
        nothing — Mopidy answers an empty list for a path it cannot open, and
        the two views of the volume are not interchangeable."""
        for uri in offl.mopidy_uris_for_file(entry.file):
            try:
                added = self.mopidyHandler.tracklist.add(uris=[uri]) or []
            except Exception as e:
                print(f"play_from_cache: add {uri[:80]}: {e}")
                continue
            if added:
                tl = added[0]
                tlid = getattr(tl, 'tlid', None)
                if tlid is not None:
                    # Owned by the box the disk named, so a deactivation can
                    # find it and the details panel has something to say.
                    self._track_info[tlid] = {
                        'uri': entry.uri or uri, 'option_type': entry.cat or '',
                        'library_link': '', 'box_id': self._cache_playing or ''}
                return added
        return []

    def _stop_cache_playback(self):
        label = ''
        try:
            reader = self.cache_reader()
            box = reader.box(self._cache_playing)
            label = box.name if box else ''
        except Exception:
            pass
        with self._box_ops_lock():
            self._mark_interrupted()
            for call in (self.mopidyHandler.playback.stop,
                         self.mopidyHandler.tracklist.clear):
                try:
                    call()
                except Exception as e:
                    print(f"play_from_cache: stopping: {e}")
            self._track_info.clear()
            self._cache_playing = ''
        return {'action': 'remove', 'count': 0, 'label': label}

    def _add_resolved(self, uris, at_position=None):
        """tracklist.add of `uris` after substitution — and a second chance for
        what a substitution broke.

        A `local_uri` is a path as the server's Mopidy sees it (/app/Music/...).
        An instance that reads the same database without holding those files —
        the Raspberry Pi, which has no music volume, so _local_file_present
        cannot check and trusts the row — handed Mopidy a path it could not
        open. Mopidy then adds NOTHING for it, silently: on 2026-09-24 the Pi's
        AUTO fill lost the whole incoming bucket this way (31 of the 104 tracks
        of that playlist carry a local_uri) and queued 21 of 30.

        So what Mopidy actually added is compared with what it was given; every
        substituted uri that did not come back is re-added under its Spotify uri
        (streamed rather than read from disk), and remembered as refused so the
        next fill does not try it again."""
        resolved = self._resolve_uris(uris)
        if not resolved:
            return []
        kw = {'at_position': at_position} if at_position is not None else {}
        added = self.mopidyHandler.tracklist.add(uris=resolved, **kw) or []
        if isinstance(self.mopidyHandler, InertPlayer):
            return added          # a resolution without mutation adds nothing by design
        got = {t.track.uri for t in added}
        retry = []
        for u in resolved:
            orig = self._played_to_canonical.get(u)
            if orig and orig != u and u not in got:
                self._local_refused.add(u)
                self._played_to_canonical.pop(u, None)
                retry.append(orig)
        if retry:
            print(f"add: {len(retry)} local file(s) refused by Mopidy — streaming them instead")
            kw2 = {'at_position': at_position + len(added)} if at_position is not None else {}
            added = list(added) + list(self.mopidyHandler.tracklist.add(uris=retry, **kw2) or [])
        added = self._rescue_episodes(resolved, added, at_position)
        return added

    def _rescue_episodes(self, resolved, added, at_position=None):
        """Re-add the podcast episodes Mopidy dropped, one at a time, after a feed
        refresh.

        Mopidy looks up every podcast+ uri of one tracklist.add in a single
        lookup_many, and mopidy-podcast answers None (not []) for an episode its
        feed cache does not hold — that cache lives 24 h, so today's episode of a
        feed read yesterday is "No such track". Core then rejects the backend's
        whole answer ("Expected a list of Track, not None") and adds NONE of the
        episodes: on 2026-10-15 "Radio Infos" resolved 30 items and queued 4, the
        survivors being the non-podcast ones. So: refresh each feed concerned,
        then add the missing episodes one by one, so that an episode really gone
        from its feed only loses itself. They land after the batch, not in their
        original slots — a spoken box is a list of bulletins, not a sequence."""
        got = {t.track.uri for t in added}
        missing = [u for u in resolved
                   if isinstance(u, str) and u.startswith('podcast+') and '#' in u
                   and u not in got]
        if not missing:
            return added
        for feed in dict.fromkeys(u.split('#', 1)[0] for u in missing):
            try:
                self.mopidyHandler.library.refresh(uri=feed)
            except Exception as e:
                print(f"add: refresh {feed[:80]}: {e}")
        rescued = []
        for u in missing:
            kw = ({'at_position': at_position + len(added) + len(rescued)}
                  if at_position is not None else {})
            try:
                rescued += list(self.mopidyHandler.tracklist.add(uris=[u], **kw) or [])
            except Exception as e:
                print(f"add: {u[:80]}: {e}")
        print(f"add: {len(missing)} episode(s) dropped by Mopidy's podcast lookup, "
              f"{len(rescued)} recovered after a feed refresh")
        return list(added) + rescued

    def get_spotify_uri(self, uri):
        """Canonicalize a played uri (a downloaded file, a signed CDN url) back to
        the uri the track is known by.

        The map is filled at substitution time and lives in MEMORY: after an o2m
        restart, the file:// tracks still sitting in Mopidy's restored tracklist
        were unmappable — every panel action on them (playlist, heart, status)
        addressed a uri the database and Spotify do not know. Since Mopidy's file
        backend is on (2026-09-24) those tracks are common, so a file:// uri missing
        from the map is looked up by `Track.local_uri` and remembered. (A signed
        CDN url cannot be recovered that way: nothing in it names its page.)"""
        if not uri:
            return uri
        if not uri.startswith('spotify:'):
            hit = self._played_to_canonical.get(uri)
            if hit:
                uri = hit
            elif uri.startswith('file:'):
                # Remembered either way: a miss is cached as itself, so a file that is
                # not a download is not searched for again on every panel refresh.
                found = self.dbHandler.spotify_uri_for_local(uri) or uri
                self._played_to_canonical[uri] = found
                uri = found
        # A version merged into another (the /duplicates page) is read as that one:
        # its plays, likes and panel all land on the recording's single row.
        return self.dbHandler.track_alias_map().get(uri, uri)

#TAG MANAGEMENT
    @property
    def cooldown_seq_window(self):
        """How far back the play sequence is read, in music plays."""
        return self._tunables().seq_window

    @staticmethod
    def stats_hour():
        """The hour listening HABITS are keyed on — always UTC.

        Two different notions of "now" live in this file and they must not be
        confused. read_hour is written in UTC (update_stat_raw) across 100k+ rows,
        so every lookup against it asks in UTC: this is an internal correlation, it
        does not need to be human-readable. Everything a person reads or writes —
        a box's time window, a broadcast schedule — uses local time instead, which
        is what datetime.now() gives now that the containers set TZ.
        """
        return datetime.datetime.now(datetime.timezone.utc).hour

    def note_ui_override(self, what):
        """Record a dial gesture ('dl' or 'mood') as the newest intent."""
        self._ui_touched_at[what] = datetime.datetime.now()

    def note_box_include(self, parent, child):
        """Record that `child` is part of `parent`'s cascade, for as long as it is
        active. What the child inherits is resolved on demand, not frozen here: the
        parent's own mood may itself be under a time window that has since turned."""
        try:
            if parent is not None and child is not None and parent.uid != child.uid:
                self._box_parent[child.uid] = parent.uid
        except Exception:
            pass

    def included_box_uids(self):
        """Active boxes that are there because an active cascade included them —
        what the summary counts apart, since putting down one object that
        includes four others is one gesture, not five."""
        return [b.uid for b in list(self.activeboxs or []) if self._parent_box(b) is not None]

    def _parent_box(self, box, _seen=None):
        """The active box that included this one, if any. Guards against a cycle:
        two boxes can perfectly well include each other."""
        try:
            uid = getattr(box, 'uid', None)
            if not uid:
                return None
            _seen = _seen or set()
            if uid in _seen:
                return None
            _seen.add(uid)
            puid = self._box_parent.get(uid)
            if not puid or puid in _seen:
                return None
            for b in (self.activeboxs or []):
                if b.uid == puid:
                    return b
        except Exception:
            pass
        return None

    def box_label(self, uid):
        """Display name of whatever owns a tracklist entry — WITHOUT creating it.

        `get_box_by_uid` opens a box for any uid it does not know, so a display
        path must never call it; and the owner may not be a stored box at all —
        an activated album is a virtual one (see o2m_core/virtualbox.py), and its
        name lives only on the live instance in `activeboxs`."""
        if not uid:
            return ''
        for b in (self.activeboxs or []):
            if getattr(b, 'uid', None) == uid:
                return (getattr(b, 'description', '') or '').strip() or uid
        b = self.dbHandler.find_box_by_uid(uid)
        if b is not None:
            return (getattr(b, 'description', '') or '').strip() or uid
        return vbox.uri_of(uid) or uid

    def _box_chain(self, uid):
        """The box folders of `uid` and of every box that included it, outermost
        first — the folders of its views under Boxes/ (o2m_core/cachelayout.py)."""
        from o2m_core import cachelayout
        chain, seen = [], set()
        while uid and uid not in seen:
            seen.add(uid)
            chain.append(cachelayout.box_folder(self.box_label(uid), uid))
            uid = self._box_parent.get(uid)
        return chain[::-1]

    def _note_membership(self, info):
        """Remember that a box served this item, and from which source: what the
        offline cache's box views list (CacheMembership). Written in the
        background — this runs inside a fill. `mopidy_box` is not a box anyone
        put down, so what it owns is in no view."""
        try:
            from o2m_core import cachelayout
            uid = (info or {}).get('box_id') or ''
            if not uid or uid == 'mopidy_box':
                return
            path = cachelayout.view_path(
                self._box_chain(uid),
                cachelayout.source_label(info.get('library_link'), info.get('option_type'),
                                         info.get('library_display')))
            uri = self.get_spotify_uri(info.get('uri')) or info.get('uri')
            if not path or not uri:
                return
            with self._membership_lock:
                self._membership_q.append((uri, path))
                if self._membership_thread is None:
                    self._membership_thread = threading.Thread(
                        target=self._membership_flusher, daemon=True, name='cache-membership')
                    self._membership_thread.start()
        except Exception as e:
            print(f"_note_membership: {e}")

    def _membership_flusher(self):
        while True:
            time.sleep(20)
            with self._membership_lock:
                batch, self._membership_q = self._membership_q, []
            if batch:
                try:
                    self.dbHandler.record_cache_membership(batch)
                except Exception as e:
                    print(f"record_cache_membership: {e}")

    def note_box_activation(self):
        """Record that an object was PUT DOWN — a fresh intent that outranks the
        dials again.

        Deliberately not called from box_action: eight internal paths go through
        that (cascade includes, every reload, applying a mood), so stamping there
        made a rebuild count as a new activation and the dial gesture that caused
        the rebuild lost to the box it was meant to override."""
        self._box_activated_at = datetime.datetime.now()

    def ui_override_active(self, what):
        """Does the dial still outrank the active box for this setting?"""
        t = self._ui_touched_at.get(what)
        if t is None:
            return False
        return self._box_activated_at is None or t > self._box_activated_at

    def effective_mood(self, box):
        """(energy, valence) for a fill, by the settled precedence:
        dial gesture newer than the activation, else a box directive (a matching
        time window beats an unconditional line), else the box column, else the
        session default."""
        if self.ui_override_active('mood'):
            return self.mood_energy, self.mood_valence
        d = bdir.read_directives(getattr(box, 'data', '') or '')
        energy = d['energy']
        valence = d['valence']
        if energy is None:
            energy = getattr(box, 'option_energy', None)
        if valence is None:
            valence = getattr(box, 'option_valence', None)
        if energy is None or valence is None:
            parent = self._parent_box(box)
            if parent is not None:
                pe, pv = self.effective_mood(parent)
                if energy is None:
                    energy = pe
                if valence is None:
                    valence = pv
        if energy is None:
            energy = self.mood_energy
        if valence is None:
            valence = self.mood_valence
        return energy, valence

    def effective_dl(self, box):
        """Discover level for a fill, same precedence as effective_mood."""
        if self.ui_override_active('dl') or self.discover_level_on:
            return self.discover_level
        dl = bdir.read_directives(getattr(box, 'data', '') or '')['dl']
        if dl is None:
            dl = getattr(box, 'option_discover_level', None)
        if dl is None:
            parent = self._parent_box(box)
            if parent is not None:
                dl = self.effective_dl(parent)
        if dl is None:
            dl = self.discover_level
        return int(dl)

    def box_action(self, box, max_results=None):
        if self.configO2M["discover"] == "true":
            try: 
                self.active_boxs_changed()
            except Exception as val_e: 
                print(f"Erreur : {val_e}")
                self.spotifyHandler.init_token_sp() #pb of expired token to resolve...
                #self.active_boxs_changed()
        else:
            try: 
                self.one_box_changed(box, max_results=max_results)
            except Exception as val_e: 
                print(f"Erreur : {val_e}")
                self.spotifyHandler.init_token_sp() #pb of expired token to resolve...
                #self.one_box_changed(box)

    @contextlib.contextmanager
    def _ordering_batch(self):
        """One reordering of the queue per operation, not one per add.

        add_tracks reshuffled the WHOLE queue after the track playing every time
        it added something while another box was active, and Mopidy reorders
        only by moving one entry at a time (~25 ms a move on a Pi 3). An ALL adds
        some fifteen times, a cascade once per line of each included box, so the
        same queue of ~100 entries was reordered again and again: 156 s for an
        ALL on pi2 (2026-11-22), about 100 s of it in those reorders; Auto Family
        took 21 s on an empty queue and 76 s on top of a full one. Each reorder
        was undone by the next, and an ALL then interleaves the lot anyway.

        Inside a batch, an add only shuffles its own new entries (cheap) and
        records that the queue owes a reorder; the outermost owner does it once
        (_flush_order) before its interleave / lead, whose order must come last.
        Reentrant per thread; another thread's fills are left unbatched."""
        me = threading.get_ident()
        if self._order_owner not in (None, me):
            yield
            return
        self._order_owner = me
        self._order_depth += 1
        try:
            yield
        finally:
            self._order_depth -= 1
            if self._order_depth == 0:
                self._order_owner = None
                self._order_pending = False

    def _order_batched(self):
        """True inside a batch held by this thread."""
        return self._order_depth > 0 and self._order_owner == threading.get_ident()

    def _order_nested(self):
        """True inside a batch opened by an OUTER call of this thread: the
        outermost one orders, this one only records what it owes."""
        return self._order_depth > 1 and self._order_owner == threading.get_ident()

    def _take_order_pending(self):
        """Whether a reorder is owed, and clear the debt: the caller pays it."""
        owed, self._order_pending = self._order_pending, False
        return owed

    def _flush_order(self, force=False):
        """The one whole-queue reorder a batch owes, after the track playing. A
        news item standing next keeps its place, as add_tracks put it there."""
        if not (force or self._order_pending):
            return
        self._order_pending = False
        try:
            tl = self.mopidyHandler.tracklist
            length = tl.get_length()
            cur = tl.index()
            start = (cur + 1) if cur is not None else 0
            if start < length:
                nxt = tl.slice(start, start + 1)
                if nxt:
                    owner = (self._track_info.get(nxt[0].tlid) or {}).get('box_id')
                    box = next((b for b in self.activeboxs if b.uid == owner), None)
                    if box is not None and self._live_category(box) == 'info':
                        start += 1
            if length > start + 1:
                self.smart_shuffle_tracklist(start, length)
        except Exception as e:
            print(f"flush_order error: {e}")

    @contextlib.contextmanager
    def _deferred_replacements(self):
        """Within a box fill, let add_tracks QUEUE its recommendation replacements
        instead of doing them. When the fill body ends, playback starts, then the
        replacements run — the room hears music ~10 s sooner, and the replacements
        never touch the track playing or one already played. Reentrant: a cascade's
        child fill joins the outermost one's list. Playback is started here, so the
        caller must hold the dials (filling()) until this block ends."""
        outer = self._replace_jobs is None
        if outer:
            self._replace_jobs = []
            self._replace_owner = threading.get_ident()
        try:
            yield
            if outer:
                try:
                    if self.mopidyHandler.tracklist.get_length() > 0:
                        self.play_or_resume()
                except Exception as e:
                    print(f"deferred replacements: could not start playback: {e}")
                self._run_replace_jobs(self._replace_jobs)
        finally:
            if outer:
                self._replace_jobs = None
                self._replace_owner = None

    def _defer_replacements_here(self):
        return self._replace_jobs is not None and self._replace_owner == threading.get_ident()

    def _run_replace_jobs(self, jobs):
        """Do the queued recommendation replacements. A target is skipped when it
        is gone, or when it is the track playing or one before it (checked again
        after the recommendation is computed, which takes a second or more)."""
        enrich = []
        tl = self.mopidyHandler.tracklist
        if jobs:
            self.progress.step('Recommendations', sum(len(range(1, len(j['tracks']), j['window'])) for j in jobs))
        for job in jobs:
            tracks, step = job['tracks'], job['window']
            for i in range(1, len(tracks), step):
                tlid, uri = tracks[i]
                if "spotify:track" not in uri:
                    continue
                try:
                    def _replaceable():
                        idx = tl.index(tlid=tlid)
                        cur = tl.index()
                        if idx is None or (cur is not None and idx <= cur):
                            return None
                        # Still loading: Mopidy has no current track yet, so the
                        # check above cannot see the track about to play.
                        if cur is None and tlid == self._play_pending_tlid():
                            return None
                        return idx
                    if _replaceable() is None:
                        continue
                    uris = self.get_track_recommandation(uri, job['dl'], 1, job['library_link'])
                    if not uris:
                        continue
                    index = _replaceable()  # playback may have moved meanwhile
                    if index is None:
                        print(f"Replacement of {uri} skipped: playback reached it")
                        continue
                    added = self._add_resolved(uris, at_position=index)
                    if not added:
                        continue
                    if not tl.remove({'tlid': [tlid]}):
                        print(f"Error when Replacing at index {index} uri {uri} by uri {uris[0]}")
                        continue
                    print(f"Replacing at index {index} uri {uri} by uri {uris[0]}")
                    self.progress.kept(1, count=False)
                    new = added[0]
                    self._track_info.pop(tlid, None)
                    self._track_info[new.tlid] = {
                        'uri': new.track.uri, 'option_type': 'new',
                        'library_link': job['library_link'], 'library_display': 'Reco',
                        'box_id': job['box_uid'],
                    }
                    self._note_membership(self._track_info[new.tlid])
                    if self.dbHandler.stat_exists(new.track.uri):
                        stat = self.dbHandler.get_stat_by_uri(new.track.uri)
                    else:
                        stat = self.dbHandler.create_stat(new.track.uri)
                    if stat is not None:
                        if not getattr(stat, 'option_type', None):
                            stat.option_type = 'new'
                        stat.in_library = 'Reco'
                        stat.save()
                        if (getattr(stat, 'mood_edited_at', None) is None
                                and (stat.mood is None or stat.mood == '_' or stat.energy is None)):
                            enrich.append((new.track, new.track.uri))
                except Exception as e:
                    print(f"Erreur (deferred replacement of {uri}): {e}")
        self._enrich_tracks_preemptive(enrich)

    @contextlib.contextmanager
    def _box_ops_lock(self):
        """Reentrant, exception-safe mutex around box add/remove/reload. Bounded acquire so a
        wedged op can't block everything for ever — the old self.queue polling waited up to
        120s and, worse, never released on exception (a failed load left it stuck, so the next
        remove hung the full 120s). Waiters queue in arrival order; the bound
        (`_box_lock_timeout`) is only a safety net, past which we proceed without the lock."""
        acquired = self._box_lock.acquire(timeout=self._box_lock_timeout)
        if not acquired:
            print(f"box lock: NOT ACQUIRED within {self._box_lock_timeout}s — a box op is wedged; "
                  f"proceeding anyway ({self._box_lock.waiting()} still queued)")
        try:
            yield
        finally:
            if acquired:
                self._box_lock.release()

    @contextlib.contextmanager
    def filling(self):
        """Mark a fill (or a removal) as running for the time of the block.
        Counted, since fills from different callers overlap."""
        with self._fills_mutex:
            self._fills += 1
        self.progress.begin()
        try:
            yield
        finally:
            self.progress.end()
            with self._fills_mutex:
                self._fills -= 1

    def is_filling(self):
        return self._fills > 0

    @contextlib.contextmanager
    def trigger(self, key, quiet=1.0):
        """Run a TOGGLE trigger once. Yields False — do nothing — when the same
        key is still in flight, or finished less than `quiet` seconds ago.

        A toggle is the one request that is not idempotent: an IR key held down
        repeats every ~100ms and a tag can be read twice, and the second copy of
        "toggle" undoes the first — a box on, then off again mid-fill. Explicit
        add/remove needs no guard; they say the state they want."""
        now = time.monotonic()
        with self._fills_mutex:
            last = self._triggers.get(key)
            busy = last is not None and (last == float('inf') or now - last < quiet)
            if not busy:
                self._triggers[key] = float('inf')    # in flight
                if len(self._triggers) > 256:         # forget long-finished keys
                    self._triggers = {k: t for k, t in self._triggers.items()
                                      if t == float('inf') or now - t < quiet}
        if busy:
            print(f"trigger {key}: repeat ignored")
            yield False
            return
        try:
            yield True
        finally:
            with self._fills_mutex:
                self._triggers[key] = time.monotonic()

    def box_action_remove(self,box,removedBox):
        # A box that is no longer active can neither inherit nor be inherited from.
        try:
            uid = getattr(removedBox, 'uid', None)
            if uid:
                self._box_parent.pop(uid, None)
                self._box_share.pop(uid, None)
                self._cascade_owned.discard(uid)
                for k, v in list(self._box_parent.items()):
                    if v == uid:
                        self._box_parent.pop(k, None)
                        self._box_share.pop(k, None)
        except Exception:
            pass
        with self._box_ops_lock():
            if len(self.activeboxs) == 0:
                    self.starting_mode(clear=True)
                    # print('Stopping music')
                    '''self.update_stat_track(
                        self.mopidyHandler.playback.get_current_track(),
                        self.mopidyHandler.playback.get_time_position()
                    )'''
            else:
                try:
                    old_order = [t.tlid for t in (self.mopidyHandler.tracklist.get_tl_tracks() or [])]
                except Exception:
                    old_order = []
                # Collect all tlids owned by this box from _track_info
                box_tlids = [t for t, info in self._track_info.items() if info.get('box_id') == removedBox.uid]
                if box_tlids:
                    current_tlid = self.mopidyHandler.playback.get_current_tlid()
                    last_tlindex = self.mopidyHandler.tracklist.index()
                    # Nothing by default: defaulting to current_tlid replayed the
                    # very track just removed when nothing of another box followed.
                    next_tlid = None

                    if current_tlid in box_tlids:
                        # o2m is cutting this track short, not the listener: the
                        # 'ended' event the stop() below emits must not count as a
                        # skip. It used to count TWICE — an explicit stat write here,
                        # then the event — and skips feed the trash thresholds.
                        self._mark_interrupted()
                        self.mopidyHandler.playback.stop()

                        current_tracks = self.mopidyHandler.tracklist.get_tl_tracks()
                        current_tlids = [sub.tlid for sub in current_tracks]
                        for i in current_tlids[last_tlindex:]:
                            if i not in box_tlids:
                                next_tlid = i
                                break

                    self.mopidyHandler.tracklist.remove({"tlid": box_tlids})
                    for t in box_tlids:
                        self._track_info.pop(t, None)

                    if current_tlid in box_tlids and next_tlid is not None:
                        self.mopidyHandler.playback.play(tlid=next_tlid)
                else:
                    print("no tracks registered for removed box")
                self._stop_if_playing_outside_tracklist(old_order)

    def _stop_if_playing_outside_tracklist(self, old_order=()):
        """Mopidy keeps playing a track removed from the tracklist. The removal
        above stops it when it sees the track is the box's — but it reads the
        current track once, and a removal racing a play() it has just issued (two
        boxes switched off in the same second) reads the one before: the tracklist
        came out empty with a track still playing, which nothing in the interface
        could stop any more. So check after the fact: still playing something the
        tracklist no longer holds -> the track that now stands where it stood
        (old_order: the tracklist before the removal), or stop past the end."""
        try:
            if self.mopidyHandler.playback.get_state() == 'stopped':
                return
            current = self.mopidyHandler.playback.get_current_tlid()
            if current is None:
                return
            tlids = [t.tlid for t in (self.mopidyHandler.tracklist.get_tl_tracks() or [])]
            if current in tlids:
                return
            old = list(old_order or [])
            kept = set(tlids)
            pos = (sum(1 for t in old[:old.index(current)] if t in kept)
                   if current in old else len(tlids))
            nxt = tlids[pos] if pos < len(tlids) else None
            self._mark_interrupted()
            self.mopidyHandler.playback.stop()
            if nxt is not None:
                self.mopidyHandler.playback.play(tlid=nxt)
            print(f"tlid {current} played outside the tracklist: "
                  f"{'moved on to tlid %s' % nxt if nxt is not None else 'stopped'}")
        except Exception as e:
            print(f"_stop_if_playing_outside_tracklist: {e}")

    def stop_orphan_playback(self, tlid):
        """A track can START after o2m removed it. A removal plays the next track
        of another box, the following removal stops and clears — and Mopidy's
        play() is asynchronous enough that the track still comes up a second
        after the clear, outside any tracklist (ALL off on the Pi, 2026-10-18:
        "The Fifth Man" played to its end, then a reco was chained onto it under
        mopidy_box, then another, with every box off). Called on
        track_playback_started; True when it stopped the track."""
        try:
            if self.mopidyHandler.playback.get_current_tlid() != tlid:
                return False   # a late event: something else plays by now
            if self.mopidyHandler.tracklist.index(tlid=tlid) is not None:
                return False
            self._mark_interrupted()
            self.mopidyHandler.playback.stop()
            print(f"tlid {tlid} started outside the tracklist: stopped")
            return True
        except Exception as e:
            print(f"stop_orphan_playback: {e}")
            return False


    def deactivate_box(self, box):
        """Take a box out of activeboxs and remove its tracks — or neither.

        box_action_remove must run AFTER the box has left the list (with none
        left it clears the tracklist instead of picking tracks out), so the two
        steps cannot simply be swapped. What must not happen is the state
        between them: a box forgotten while its tracks are still queued, owned by
        a uid no deactivation will ever name again. So a failed removal puts the
        box back, and the caller's error describes a box that is still active —
        which is true, and can be retried."""
        # Read before box_action_remove, which forgets the lineage.
        children = [b for b in self.activeboxs
                    if self._box_parent.get(b.uid) == box.uid and b.uid in self._cascade_owned]
        self.activeboxs.remove(box)
        try:
            self.box_action_remove(box, box)
        except Exception:
            if box not in self.activeboxs:
                self.activeboxs.append(box)
            raise
        # A cascade is one object: switching it off switches off the boxes it
        # switched on (and theirs). It used to leave them playing — "Auto music"
        # off kept its two included boxes and their 20 tracks. A box that was
        # already on when the cascade included it was put down on its own, and
        # stays.
        for child in children:
            if child in self.activeboxs:
                try:
                    self.deactivate_box(child)
                except Exception as e:
                    print(f"deactivate_box: included box {child.uid}: {e}")

    """
    Daemon function called when change in active boxes
    """

    def active_boxs_changed(self):
        seeds_genres = []
        seeds_artists = []
        seeds_tracks = []
        # local_uris = []
        for box in self.activeboxs:
            if "genre:" in box.data:
                seeds_genres += self.parse_box_data(box.data)
            elif "spotify:artist:" in box.data:
                seeds_artists += self.parse_box_data(box.data)
            elif "spotify:album:" in box.data:
                print(
                    "spotify album not ready yet : need to get all tracks of album or playlist then feed the seed"
                )
            # else:
            # si le box non compatible -> récupérer les utis et les ajouter à local_uris

        if len(seeds_artists) > 0 or len(seeds_genres) > 0 or len(seeds_tracks) > 0:
            tracks_uris = self.spotifyHandler.get_recommendations(
                seeds_genres, seeds_artists, limit=self.max_results, discover_level=self.discover_level
            )
            self.add_tracks_after(
                tracks_uris
            )  # ajouter les local_uris (merge des deux listes d'uris)
        else:
            # TODO : Aucune carte compatible pour la reco : Decider du comportement
            print("Carte non compatible avec la recommandation spotify!")

    def parse_box_data(self, data):
        data_string = data.split(":")[-1]
        return data_string.split(",")

    """
    Function called when a new box is detected and operating in remote control mode
     A box -> an action -> a set of content:
         Recommendations:
             - Genres: Recommendation on the genre(s) included in the box
             - Artists: Recommendation on the artist(s) ...
         m3u: Hybrid playlist parsing
         spotify:
             - artist: Top tracks or all tracks of the artist
             - scrapbook
             - track
         local :
             - artist
             - scrapbook
             - track
         podcast:
             - show
             - channel / album
    """

#O2M CORE / TRACKLIST INIT 
    def one_box_changed(self, box, max_results=None):

        #print(f"\nNew box added: {box}")
        if (box.uid != self.last_box_uid):  # If different from last box added - for NFC mode only
            with self._box_ops_lock(), self._deferred_replacements(), self._ordering_batch(), self.progress.nesting():
                uri = "box:"+box.uid
                self.update_stat_raw(uri)

                # Variables
                if max_results is None and self._parent_box(box) is not None:
                    # A cascade's child rebuilt on its own (a mood change) keeps the
                    # share its parent gave it, or it would come back at full quota.
                    max_results = self._box_share.get(box.uid)
                if max_results is None:
                    max_results = self.max_results
                    if box.option_max_results: max_results = box.option_max_results
                elif box.option_max_results:
                    # A caller-supplied budget (meta_fill's per-box share) used to bypass
                    # the box's own Max results entirely, so the editor field had no
                    # effect in auto mode. Honour it as a ceiling on the share.
                    max_results = min(max_results, box.option_max_results)
                    #print (f"Max results : {max_results}")
                
                self.progress.enter_box(self.box_label(box.uid) or getattr(box, 'description', ''), max_results)
                prev_tl_length = self.mopidyHandler.tracklist.get_length()
                # plan_out: tracklistappend_box no longer adds anything itself on
                # this path. The four patterns that used to add inline now
                # describe what to add, and we apply it here — each with its own
                # library_link and bypass_remove_filter, which a flat uri list
                # cannot carry. directly_added below still measures the tracklist
                # delta, so it accounts for these exactly as before.
                plan = []
                tracklist_uris = self.tracklistappend_box(box, max_results, plan_out=plan)
                self.apply_fill_plan(box, plan)
                #Flatten
                tracklist_uris = list(util.flatten_list(tracklist_uris))
                #Remove '' items
                tracklist_uris = list(filter(('').__ne__, tracklist_uris))
                #Shorten following lenght0
                lenght0 = len(tracklist_uris)
                tracklist_uris = tracklist_uris[:lenght0]
                #print(f"\nLenght {len(tracklist_uris)} & tracklist_uris: {tracklist_uris}")

                #Let's go to play — account for tracks already directly added in tracklistappend_box
                if len(tracklist_uris)>0:
                    directly_added = self.mopidyHandler.tracklist.get_length() - prev_tl_length
                    remaining = max(0, max_results - directly_added)
                    if remaining > 0:
                        self.progress.step('Adding to the queue', min(remaining, lenght0))
                        self.add_tracks(box, tracklist_uris, remaining)

                #Shuffle if new tracks were added — regardless of direct vs. indirect add in tracklistappend_box
                current_tl_length = self.mopidyHandler.tracklist.get_length()
                wants = (((self.shuffle == "true" and box.option_sort != "desc" and box.option_sort != "asc") or box.option_sort == "shuffle" or box.option_sort == "smart")
                         and (current_tl_length > prev_tl_length))
                if self._order_nested():
                    # A cascade's child or an actuator's source: the outermost
                    # fill reorders once and sets the lead after it.
                    if wants:
                        self._order_pending = True
                else:
                    self._flush_order(force=wants)
                    if current_tl_length > prev_tl_length:
                        self.lead_unfinished([box])

        # Next option
        else:
            print(f"Box : {box.uid} & last_box_uid : {self.last_box_uid}")
            self.launch_next()  # Le box détecté est aussi le dernier détecté donc on passe à la chanson suivante
            return

        if self.mopidyHandler.tracklist.get_length() > 0:
            self.play_or_resume()

    def quicklaunch_auto(self,max_results=1,discover_level=5,box=None):
        window = int(round(discover_level / 2))
        if box == None:
            box = self.dbHandler.get_box_by_option_type('new_mopidy')
        #Common tracks :launch quickly auto with one track
        go = self.add_tracks(box, self.get_common_tracks(self.stats_hour(),window,max_results), max_results, "library","o2m:history")
        #go += self.add_tracks(box, self.lastinfos(box,max_results), 1, "info","o2m:info")
        if go > 0:
            self.play_or_resume()

#TRACKLIST FILL / ADD
    # Adding tracks to tracklist and associate them to active_box infos
    def add_tracks(self, active_box, uris, max_results=15, force_option_type=None, library_link='', bypass_remove_filter=False):
        #Set variables
        option_type = active_box.option_type
        if force_option_type != None: 
            option_type=force_option_type
        # 'radio' says what the BOX is (the Radio actuator's), not a track's
        # lifecycle: what a radio box plays is filed as before the type existed,
        # when such boxes were typed library.
        if option_type == 'radio':
            option_type = 'library'
        length = 0

        # Compute a default library_link when not provided to ensure robust tracking
        try:
            if (not library_link or library_link == '') and active_box is not None:
                # If favorites box and user has Spotify, mark favorites
                if getattr(active_box, 'option_type', '') == 'favorites' and getattr(self, 'username', None) is not None:
                    library_link = 'o2m:favorites'
                else:
                    # Try to extract a playlist URI from the box data (first spotify:playlist found)
                    lib_box = self.get_spotify_playlist_from_box(active_box)
                    if lib_box:
                        library_link = lib_box

                # If still empty, try to derive a meaningful link from box data
                if (not library_link or library_link == '') and getattr(active_box, 'data', None):
                    try:
                        for line in str(active_box.data).split("\n"):
                            line = line.replace("\r", "").strip()
                            if not line or line.startswith('#'):
                                continue
                            # Prefer concrete spotify:* identifiers when present
                            if line.startswith('spotify:playlist:') or line.startswith('spotify:album:') or line.startswith('spotify:artist:'):
                                library_link = line
                                break
                            # Fallback to any spotify:/o2m:/tag: link-like value — a
                            # tag is what an activated tag box holds, and it is the
                            # only name its tracks' Source line can give.
                            if line.startswith(('spotify:', 'o2m:', 'tag:')):
                                library_link = line
                                break
                    except Exception:
                        pass
        except Exception as e:
            print(f"Error computing default library_link: {e}")

        if isinstance(uris, list) and max_results > 0:
            if len(uris) > 0:
                #Inits
                uris = util.flatten_list(uris)
                #uris = self.flatten(uris)
                if None in uris: uris.remove(None)
                if "None" in uris: uris.remove("None")
                # Ensure URIs is a list of non-empty strings; filter out blanks
                if isinstance(uris, str):
                    uris = [uris]
                try:
                    uris = [u for u in uris if isinstance(u, str) and u.strip() != ""]
                except Exception:
                    pass
                if not isinstance(uris, list):
                    print("Warning: URIs is not a list after normalization; skipping add_tracks")
                    return 0
                if len(uris) == 0:
                    print("Warning: No valid URIs to add (after filtering); skipping add_tracks")
                    return 0

                # A spoken item still to come is not queued a second time, whichever
                # box or feed brings it (episodeid.item_key). Before the cap, so the
                # place goes to the next one.
                if any(episodeid.item_key(u) for u in uris):
                    _before = len(uris)
                    uris = episodeid.not_queued(uris, self._upcoming_uris())
                    if len(uris) < _before:
                        print(f"add_tracks: {_before - len(uris)} spoken item(s) already queued")
                    if not uris:
                        return 0

                # Enforce the budget. max_results was only ever used as a `> 0` guard
                # here, so the whole list was added whatever the caller asked for:
                # every caller passes a computed budget (meta_fill's per-box share,
                # `remaining` in one_box_changed, the auto mix's base_counts) and a
                # source that returns more than its share — a long YouTube playlist,
                # a full podcast feed — silently blew past it. That is how a 30-track
                # podcast actuator ended up queueing 142.
                if len(uris) > max_results:
                    print(f"add_tracks: capping {len(uris)} uris to max_results={max_results}")
                    uris = uris[:max_results]

                prev_length = self.mopidyHandler.tracklist.get_length()
                if self.mopidyHandler.tracklist.index():
                    current_index = self.mopidyHandler.tracklist.index()
                else: 
                    current_index = 0 
                
                #Adding tracks trought mopidy handler
                tltracks_added = self._add_resolved(uris)
                length = len(tltracks_added)
                print (f"Lenght added {len(tltracks_added)}")

                if len(tltracks_added)>0:
                    uris_rem = []

                    #****DISLIKED***
                    # Asked on what Mopidy actually ADDED, not on what it was asked
                    # for, and that is the whole reason this is here rather than in
                    # front of the call: a line naming an album or an artist hands
                    # over ONE uri and comes back as fifteen tracks, so a rejected
                    # track inside it is visible nowhere else. This is also the only
                    # guard for the box patterns that do not go through the samplers
                    # (now:library, o2m:favorites, spotify:library, newrecent…, which
                    # append their uris straight to the fill) — _selection_pool covers
                    # the AUTO mix and the smart expansion, and nothing else.
                    # Canonical uri to ask, played uri to remove: the tracklist is
                    # keyed on what Mopidy was handed.
                    _canon_added = {t.track.uri: self.get_spotify_uri(t.track.uri)
                                    for t in tltracks_added}
                    _rejected = self.dbHandler.disliked_uris(set(_canon_added.values()))
                    if _rejected:
                        uris_rem += [played for played, canon in _canon_added.items()
                                     if canon in _rejected]
                        print(f"add_tracks: dropping {len(_rejected)} disliked track(s)")

                    #****REMOVE***
                    # Exclude tracks already read when option is new
                    # bypass_remove_filter=True skips this for pre-filtered sources (newrecent, newnotcompleted)
                    if option_type == 'new' and not bypass_remove_filter:
                        for t in tltracks_added:
                            # Mopidy hands back the uri it was GIVEN, which _resolve_uris
                            # may have substituted (a downloaded Spotify file, an 'web:'
                            # media's signed url). Ask the database under the canonical
                            # one — but keep removing by the played uri, since that is
                            # what the tracklist is keyed on.
                            _canon = self.get_spotify_uri(t.track.uri)
                            if self.dbHandler.stat_exists(_canon):
                                stat = self.dbHandler.get_stat_by_uri(_canon)
                                if self._not_new_anymore(stat):
                                    uris_rem.append(t.track.uri)
                            #Removing double tracks in trackslit
                            #if t.track.uri in self.mopidyHandler.tracklist.get_tracks().uri:uris_rem.append(t.track.uri)

                    else:
                        #Removing trash and hidden : too long
                        for t in tltracks_added:
                            #Option_type fixing (to be improved)
                            if self.fix_stats==True:
                                # uri_override, for the same reason: without it this
                                # OPENS a Track row keyed on the substituted uri —
                                # measured, 15 rows on signed CDN addresses that stop
                                # meaning anything within hours, one per track served.
                                self.update_stat_track(t.track, 0, option_type, '', True,
                                                       uri_override=self.get_spotify_uri(t.track.uri))
                            
                            '''if self.dbHandler.stat_exists(t.track.uri):
                                stat = self.dbHandler.get_stat_by_uri(t.track.uri)
                                if (stat.option_type == 'trash' or stat.option_type == 'hidden'):
                                    uris_rem.append(t.track.uri)'''

                            #print (self.mopidyHandler.tracklist.get_tracks())
                            #Removing double tracks in trackslit
                            #if t.track.uri in self.mopidyHandler.tracklist.get_tracks().uri:uris_rem.append(t.track.uri)

                    if len(uris_rem)>0:
                        print (f"Removing {len(uris_rem)} track(s) just added (already read, or disliked)")
                        self.mopidyHandler.tracklist.remove({"uri": uris_rem})

                    #***SLICE***
                    new_length = self.mopidyHandler.tracklist.get_length()
                    #print(f"Length {new_length}")

                    # Shuffle new tracks if necessary : global shuffle or box option : now in card 
                    if (self.shuffle == "true" and active_box.option_sort != "desc" and active_box.option_sort != "asc") or active_box.option_sort == "shuffle" or active_box.option_sort == "smart":
                        if new_length > prev_length:
                            print(f"Shuffling")
                            self.smart_shuffle_tracklist(prev_length, new_length)
                    
                    #if (active_box.option_sort == "asc") :
                    #    self.mopidyHandler.tracklist.slice

                    # Slice added tracks to max_results
                    if (new_length - prev_length) > max_results:
                        slice1 = self.mopidyHandler.tracklist.slice(prev_length + max_results, new_length)
                        self.mopidyHandler.tracklist.remove(
                            {"tlid": [x.tlid for x in slice1]}
                        )  # to be optimized ?

                    # Update Box Values : Tldis and Uris
                    new_length = self.mopidyHandler.tracklist.get_length()
                    slice2 = self.mopidyHandler.tracklist.slice(prev_length, new_length)
                    #print(f"Adding {new_length - prev_length} tracks")
                    self.progress.kept(len(slice2))

                    #***REPLACE AND DISCOVER IF OPTION ON***
                    #Calculate init values
                    discover_level = self.calculate_discover_level(track_uri='',push_discover_level=None)
                    #if discover_level < 10: new_type ='new' else: new_type = 'new_mopidy' #If max discover level, infinite loop of recommandations
                    window_replace = (10 - discover_level)+1
                    replaced_tlids = set()  # Track which tlids were replaced

                    #Exclude if DL is on extreme values which has special behaviours and other cases
                    # 'new' excluded: the new context must play unheard tracks, not recommendations.
                    # podcast/info excluded: they are spoken content — never inject music recos there.
                    _replace_wanted = (discover_level > 0 and discover_level < 10 and self.option_add_reco_after_track and window_replace < len(slice2) and option_type not in ['hidden','trash','new','podcast','info'])
                    if _replace_wanted and self._defer_replacements_here():
                        # Done after playback starts — see _deferred_replacements.
                        self._replace_jobs.append({
                            'tracks': [(t.tlid, t.track.uri) for t in slice2],
                            'window': window_replace, 'dl': discover_level,
                            'library_link': library_link, 'box_uid': active_box.uid,
                        })
                    elif _replace_wanted:
                        try:
                            #TODO check library_link
                            for i in range(1, len(slice2), window_replace):
                                #print (f"i : {i}")
                                tlid = slice2[i].tlid
                                uri = slice2[i].track.uri
                                if "spotify:track" in uri:
                                    uris = self.get_track_recommandation(uri,discover_level,1,library_link)

                                    if len(uris) > 0 :
                                        index = self.mopidyHandler.tracklist.index(tlid=tlid)
                                        slice3 = self._add_resolved(uris, at_position=index)
                                        if slice3:
                                            slice4 = self.mopidyHandler.tracklist.remove({'tlid': [tlid]})
                                            if slice4: 
                                                print (f"Replacing at index {index} uri {uri} by uri {uris[0]}")
                                                replaced_tlids.add(slice3[0].tlid)  # Track the new tlid
                                            else: 
                                                print (f"Error when Replacing at index {index} uri {uri} by uri {uris[0]}")

                            #update values if replacements
                            new_length = self.mopidyHandler.tracklist.get_length()
                            slice2 = self.mopidyHandler.tracklist.slice(prev_length, new_length)
                        except Exception as val_e: 
                            print(f"Erreur : {val_e}")

                    #***UPDATE VALUES***
                    # Register each added track in the central _track_info dict
                    option_types_list = ['new' if x.tlid in replaced_tlids else option_type for x in slice2]
                    _enrich_items = []  # feature-less tracks to enrich preemptively (async)
                    for tl_track, track_option_type in zip(slice2, option_types_list):
                        track_uri = tl_track.track.uri
                        if tl_track.tlid in replaced_tlids:
                            library_display = 'Reco'
                        else:
                            try:
                                hinted = self._source_hint.pop(
                                    (active_box.uid, self.get_spotify_uri(track_uri)), None)
                                effective_link = hinted or self.get_library_link_for_track(
                                    track_uri, library_link, mopidy_track=tl_track.track)
                                library_display = self.get_library_display(effective_link) if effective_link else ''
                            except Exception:
                                library_display = ''
                        self._track_info[tl_track.tlid] = {
                            'uri':             track_uri,
                            'option_type':     track_option_type,
                            'library_link':    library_link,
                            'library_display': library_display,
                            'box_id':          active_box.uid,
                            'queued_at':       datetime.datetime.utcnow(),
                        }
                        self._note_membership(self._track_info[tl_track.tlid])
                        # The row is the CANONICAL uri's: Mopidy hands back what it was
                        # given, a signed CDN url for a `web:` item or a file:// for a
                        # download. Asked under that, the row was created on an address
                        # that is dead by evening — or refused outright, a signed
                        # Dailymotion url being longer than the column (1406, seen
                        # 2026-12-02 on six items of one fill).
                        stat_uri = self.get_spotify_uri(track_uri) or track_uri
                        try:
                            if self.dbHandler.stat_exists(stat_uri):
                                stat = self.dbHandler.get_stat_by_uri(stat_uri)
                            else:
                                stat = self.dbHandler.create_stat(stat_uri)

                            # Queue feature-less, unlocked tracks for preemptive enrichment.
                            if (stat is not None and getattr(stat, 'mood_edited_at', None) is None
                                    and (stat.mood is None or stat.mood == '_' or stat.energy is None)):
                                _enrich_items.append((tl_track.track, stat_uri))

                            # Spoken content: fill what makes an episode readable in the
                            # panel — title, publication date and the channel it belongs
                            # to. Done HERE because this is where the row is created; the
                            # earlier attempt ran before that and updated nothing. Episodes
                            # reaching the tracklist outside the catalogue warmup (a news
                            # flash from 'infos:library', a resumed item) had no metadata
                            # at all as a result.
                            if self._is_spoken_uri(stat_uri):
                                try:
                                    self._fill_spoken_meta(stat, tl_track.track, stat_uri)
                                except Exception as e:
                                    print(f"spoken meta ({stat_uri}): {e}")

                            if (not getattr(stat, 'option_type', None)) and track_option_type:
                                # Spoken content never takes a music lifecycle — the
                                # rule update_stat_track applies at the end of a play,
                                # applied here too: a video drawn from a 'new' box was
                                # filed 'new' until it was played, and sat in the
                                # music news bucket meanwhile.
                                if self._is_spoken_uri(stat_uri) and track_option_type in (
                                        'new', 'new_mopidy', 'library', 'favorites', 'incoming', 'normal'):
                                    track_option_type = self._spoken_type_for_uri(
                                        stat_uri, getattr(tl_track.track, 'length', None))
                                stat.option_type = track_option_type

                            if library_display:
                                stat.in_library = library_display

                            stat.save()
                        except Exception as e:
                            print(f"Error saving stats for {stat_uri}: {e}")

                    # Preemptive mood enrichment for the just-added feature-less tracks
                    # (one background worker, sequential in play order, rate-limit aware).
                    self._enrich_tracks_preemptive(_enrich_items)

                    # Shuffle complete computed tracklist if more than two boxs —
                    # UNLESS this box asked for an order. 'asc'/'desc' is the one
                    # explicit statement a box makes about sequence, and a second
                    # active box (mopidy_box joins the list on its own as soon as
                    # a track plays) silently overrode it. one_box_changed's own
                    # shuffle already excludes the two; this one had drifted from
                    # it. It is what makes an activated album play as a record
                    # rather than as a bag of its tracks.
                    #self.shuffle_tracklist(current_index + 1, new_length)
                    _sort = getattr(active_box, 'option_sort', None)
                    if (_sort not in ("asc", "desc")
                            and (len(self.activeboxs) > 1 or _sort == "shuffle" or _sort == "smart")
                            and not((option_type == "info") and (new_length - prev_length==1) and (current_index <= 1))):
                        if new_length > current_index + 1:
                            if self._order_batched():
                                self._order_pending = True   # the batch owner reorders once
                            else:
                                print ("shuffling")
                                self.smart_shuffle_tracklist(current_index + 1, new_length)
                   
                    #Move at next place the lastinfo content
                    if ((option_type == "info") and (new_length - prev_length==1)):
                        index = self.mopidyHandler.tracklist.index(tl_track=tltracks_added[0])
                        # Read the position now: the one read before the add may
                        # be a track ago, and "next" would land behind the track playing.
                        now = self.mopidyHandler.tracklist.index()
                        self.mopidyHandler.tracklist.move(index, index, (now if now is not None else current_index)+1)
                    
                    #print(f"\nTracks added to Box {box} with option_types {box.option_types} and library_link {box.library_link} \n")
        return (length)

    # ── Read-only resolution ──────────────────────────────────────────────────
    # Everything above mutates the tracklist as it resolves: tracklistappend_box
    # dispatches every box pattern and calls add_tracks inline rather than
    # returning uris, and tracklistfill_auto does the same across its seven
    # sources. So there was no way to ask "what would this box play?" without
    # playing it — which is why the Mopidy extension cannot browse a box.
    #
    # Rather than restructure 331 + 138 lines of the most load-bearing logic in
    # the product, this exploits an invariant that actually holds: on the fill
    # path every tracklist mutation funnels through add_tracks. The only
    # tracklist.add/remove calls a fill can reach are inside it — the others
    # belong to deactivation, startup and the reco-after-track path, none of
    # which a fill enters. Swapping add_tracks for a recorder therefore makes a
    # whole fill read-only, whatever pattern it takes.

    # A uri Mopidy expands into many tracks. Fine as a line of a box one taps
    # (the whole album IS what was asked for), wrong as ONE candidate among the
    # tracks of an AUTO bucket, where the budget counts uris.
    _CONTAINER_URI_RE = re.compile(r'^spotify:(?:playlist|album|artist|user|show):')

    def _auto_bucket_from_box(self, active_box, box1, n, pool_n, energy, valence, radius,
                              discover_level, option_type, library_link):
        """One AUTO bucket drawn from another box (incoming, favorites, news): at
        most `n` tracks, whatever the lines of that box are.

        Two leaks this closes, both measured on one fill that asked 30 and queued
        48 (2026-09-24):

        * The box is read with an oversampled budget (`pool_n`, 3x) so the mood
          pick has a choice. But the patterns that describe their adds as a PLAN
          (newnotcompleted:library, newrecent:library, spotify:library,
          albums:spotify) were applied as such — with the oversampled budget and
          no pick: `newnotcompleted:library` alone put 18 tracks into a bucket of
          6. Their tracks now join the one candidate pool, and only what the
          single pick keeps is added, with the plan's own library_link and
          bypass_remove_filter (those tracks are pre-filtered in the DB, and the
          REMOVE filter of a `new` add would otherwise drop them all).
        * A playlist line whose content is not cached returns its raw uri. In the
          pool it competes as one "track" of neutral weight, and when drawn Mopidy
          expands it whole: one pick, 73 tracks. Container uris are dropped from
          the pool; a playlist that cannot be read contributes nothing to this
          fill rather than everything.
        """
        plan = []
        uris = self.tracklistappend_box(box1, pool_n, attribute_to=active_box, plan_out=plan)
        cands = [u for u in util.flatten_list(list(uris or [])) if isinstance(u, str) and u]
        planned = {}
        for entry in plan:
            for u in util.flatten_list(list(entry.get('uris') or [])):
                if isinstance(u, str) and u:
                    planned.setdefault(u, entry)
                    cands.append(u)
        pool = [u for u in dict.fromkeys(cands) if not self._CONTAINER_URI_RE.match(u)]
        dropped = len(set(cands)) - len(pool)
        if dropped:
            print(f"AUTO bucket {option_type}: {dropped} playlist/album/artist uri(s) left out of the pool")
        # A `new` add removes, AFTER the add, whatever is not new any more
        # (already heard, skipped, promoted). Picked first and removed second, those
        # tracks took a slot for nothing: the Pi's news bucket kept 0 of 3, then 1 of
        # 3. The same rule is applied to the pool instead, so the pick only spends
        # its slots on tracks that will stay. Plan tracks that bypass that filter
        # (pre-filtered in the DB) are left alone, as add_tracks leaves them.
        if option_type == 'new':
            subject = [u for u in pool
                       if not (planned.get(u) or {}).get('bypass_remove_filter')]
            stale = self._stale_for_new(subject, 'AUTO bucket new')
            if stale:
                pool = [u for u in pool if u not in stale]
                print(f"AUTO bucket new: {len(stale)} track(s) no longer new left out before the pick")
        picked = self._mood_pick(pool, n, energy, valence, radius, discover_level)
        # Plan tracks go in with their own classification, grouped so each group
        # is one add_tracks call; the rest go in as the bucket's.
        groups = {}
        for u in picked:
            e = planned.get(u)
            if e is not None:
                groups.setdefault((e.get('library_link', ''), bool(e.get('bypass_remove_filter'))), []).append(u)
        for (link, bypass), group in groups.items():
            self.add_tracks(active_box, group, len(group), library_link=link, bypass_remove_filter=bypass)
        rest = [u for u in picked if u not in planned]
        if rest:
            self.add_tracks(active_box, rest, len(rest), option_type, library_link)

    def apply_fill_plan(self, tag_box, plan):
        """Add what a plan_out fill described, each entry with its own flags.

        The counterpart of tracklistappend_box(plan_out=...). Kept in one place
        because the classification is the whole point: a per-source
        library_link, and bypass_remove_filter for the branches whose uris are
        pre-filtered in the DB and which add_tracks' REMOVE logic would
        otherwise drop entirely.
        """
        added = 0
        for entry in plan or []:
            added += self.add_tracks(
                tag_box, entry['uris'], entry['max_results'],
                library_link=entry['library_link'],
                bypass_remove_filter=entry['bypass_remove_filter'],
            ) or 0
        return added

    @contextlib.contextmanager
    def capture_fill(self, timeout=None):
        """Run a fill without touching the tracklist; collect what it would add.

        Yields the list of captured entries, each a dict with the uris and the
        classification add_tracks was given.

        Takes the box lock STRICTLY, unlike _box_ops_lock which proceeds without
        it on timeout. That is right for a fill (better late than never) and
        wrong here: the recorder is installed on the instance, so a real fill
        running concurrently would be captured instead of applied and its tracks
        silently dropped. If the lock cannot be had, this refuses.
        """
        captured = []
        wait = self._capture_lock_timeout if timeout is None else timeout
        if not self._box_lock.acquire(timeout=wait):
            raise RuntimeError(f"capture_fill: box lock not acquired within {wait}s")
        real_add_tracks = self.add_tracks
        # Also swap the player out. The fill *reads* it (tracklist.get_length as
        # a budget check, library.get_distinct), and those reads deadlocked the
        # Mopidy extension: its backend actor asked o2m to resolve, o2m called
        # back into Mopidy's core, and core was already blocked waiting for that
        # backend to return from browse(). An inert player removes the re-entry.
        from o2m_core.player import InertPlayer
        real_player = self.mopidyHandler

        def _recorder(active_box, uris=None, max_results=15, force_option_type=None,
                      library_link='', bypass_remove_filter=False):
            items = [u for u in (uris or []) if u]
            captured.append({
                'uris': items,
                'max_results': max_results,
                'option_type': force_option_type or getattr(active_box, 'option_type', None),
                'library_link': library_link,
                'bypass_remove_filter': bypass_remove_filter,
            })
            # add_tracks returns how many it added; callers that read it use it
            # as a budget. Approximate rather than lie with 0, which would make
            # a caller think nothing landed and over-fetch.
            return min(len(items), max_results or len(items))

        # A `box:` line runs a real box_action on the child: it joins activeboxs,
        # records its cascade, and logs a play. Resolving is asking, so none of it
        # may outlive the capture, or listing a cascade would switch its children on.
        real_stat_raw = self.update_stat_raw
        state = (list(self.activeboxs), set(self._cascade_owned),
                 dict(self._box_parent), dict(self._box_share))
        served = dict(getattr(self, '_served_at', None) or {})   # a draw, not a serving
        self.add_tracks = _recorder
        self.update_stat_raw = lambda *a, **k: None
        self.mopidyHandler = InertPlayer()
        try:
            yield captured
        finally:
            self.add_tracks = real_add_tracks
            self.update_stat_raw = real_stat_raw
            self.mopidyHandler = real_player
            self.activeboxs, self._cascade_owned, self._box_parent, self._box_share = state
            self._served_at = served
            self._box_lock.release()

    def resolve_box_plan(self, box, max_results=None):
        """Like resolve_box_uris, but keeps the classification each uri would get.

        Returns (entries, returned_uris): the add_tracks calls a fill would make,
        with their library_link and bypass_remove_filter, plus the uris it hands
        back to its caller. Diagnostic — it is what makes an attribution change
        visible, which a uri list alone cannot show.
        """
        if box is None:
            return [], []
        if max_results is None:
            max_results = getattr(box, 'option_max_results', None) or self.max_results
        try:
            # Both mechanisms, side by side: plan_out is what the apply paths use,
            # capture_fill catches anything still adding inline (tracklistfill_auto
            # reached through auto:library). Comparing them is how the plan_out
            # migration was checked — they must describe the same adds.
            plan = []
            with self.capture_fill() as captured:
                returned = self.tracklistappend_box(box, max_results,
                                                    attribute_to=box, plan_out=plan)
            captured = list(plan) + list(captured)
        except Exception as e:
            print(f"resolve_box_plan({getattr(box, 'uid', '?')}): {e}")
            return [], []
        flat = [u for u in util.flatten_list(returned or []) if isinstance(u, str) and u]
        return captured, flat

    def resolve_box_uris(self, box, max_results=None, discover_level=None):
        """The uris this box WOULD add, in order, without adding them.

        Goes through tracklistappend_box, which is the single dispatcher for box
        data patterns (auto:library, meta_*, playlists, feeds, rf:show:, tags…),
        so this covers every kind of box rather than a hand-picked subset.

        Returns [] rather than raising if the fill fails: a caller browsing a box
        wants an empty listing, not a traceback.

        Note it OVER-reports compared to what a real fill would add. Resolution
        runs against InertPlayer, whose tracklist always reads empty, so the
        per-source budget never gets consumed: two sources sharing a budget of
        30 will each offer 30 here, where a real fill gives the second one
        nothing left. This is a listing, not a prediction of the tracklist.
        """
        if box is None:
            return []
        if max_results is None:
            max_results = getattr(box, 'option_max_results', None) or self.max_results
        try:
            with self.capture_fill() as captured:
                returned = self.tracklistappend_box(box, max_results, attribute_to=box)
        except Exception as e:
            print(f"resolve_box_uris({getattr(box, 'uid', '?')}): {e}")
            return []
        # Both halves matter, and missing the second one made every box except
        # the auto one resolve to nothing. tracklistappend_box RETURNS most uris
        # for its caller to add — box_action flattens and adds them after the
        # call — and only four branches (spotify:library, newnotcompleted,
        # newrecent, albums:spotify) add inline. The auto box looked fine only
        # because tracklistfill_auto adds all seven of its sources inline.
        # Order mirrors box_action: inline adds happen during the call, the
        # returned ones after.
        candidates = [u for entry in captured for u in entry['uris']]
        candidates += [u for u in util.flatten_list(returned or []) if u]
        seen, out = set(), []
        for uri in candidates:
            if isinstance(uri, str) and uri and uri not in seen:
                seen.add(uri)
                out.append(uri)
        return out[:max_results]

    def _enrich_track_features_sync(self, track, uri, stat=None):
        """Enrich (mood/energy/valence) one track via Last.fm if it lacks them.
        Blocking — call from a background thread. Skips already-enriched, non-music,
        and manually-locked tracks (update_track_features also refuses locked ones)."""
        try:
            if stat is None and self.dbHandler.stat_exists(uri):
                stat = self.dbHandler.get_stat_by_uri(uri)
        except Exception:
            stat = None
        if stat is not None and getattr(stat, 'mood_edited_at', None) is not None:
            return  # manually locked
        needs = (stat is None or stat.mood is None or stat.mood == '_'
                 or (stat.energy is None and stat.mood not in (None, '_')))
        if not needs:
            return
        name = getattr(track, 'name', None)
        artists = getattr(track, 'artists', None) or []
        artist = next((a.name for a in artists if getattr(a, 'name', None)), None)
        album = getattr(track, 'album', None)
        album_name = getattr(album, 'name', None)
        album_uri = getattr(album, 'uri', None) or ''
        album_id = album_uri.split(':')[-1] if ':' in album_uri else None
        if not (name and artist) or any(s in uri for s in ('podcast', 'rss', 'http://', 'https://')):
            return
        try:
            mood, energy, valence = self.spotifyHandler._lastfm_get_track_mood(
                artist, name, album_name, track_uri=uri, album_id=album_id)
            if mood or energy is not None:
                self.dbHandler.update_track_features(uri, mood=mood, energy=energy, valence=valence)
                print(f"deferred mood: {artist} – {name} → mood={mood} e={energy} v={valence}")
            else:
                self.dbHandler.update_track_features(uri, mood='_')
        except Exception as e:
            print(f"deferred mood error ({name}): {e}")

    def _enrich_track_features_async(self, track, uri, stat=None):
        """Background single-track enrichment (deferred, on playback end)."""
        threading.Thread(target=self._enrich_track_features_sync,
                         args=(track, uri, stat), daemon=True).start()

    def _enrich_tracks_preemptive(self, items):
        """Enrich a batch of just-added feature-less tracks in ONE background worker,
        sequentially in play order and rate-limit aware — so queued tracks get their
        mood/energy/valence before playback, without a burst of concurrent Last.fm
        calls. items = [(track, uri), ...]. Non-blocking."""
        if not items:
            return
        def _worker():
            for track, uri in items:
                try:
                    if self.spotifyHandler._is_rate_limited():
                        break
                    self._enrich_track_features_sync(track, uri)
                    time.sleep(0.25)
                except Exception as e:
                    print(f"preemptive enrich error: {e}")
        threading.Thread(target=_worker, daemon=True).start()

    def tracklistfill_auto(self,active_box,max_results=20,discover_level=5,mode='normal'):
        #box is the active box in memory and box1,2.. the database contents of boxes
        try:
            # Measured, not summed from the buckets: what the fill really left in
            # the tracklist, after every filter and every refusal (see the summary
            # at the end).
            try:
                _len_at_start = self.mopidyHandler.tracklist.get_length()
            except Exception:
                _len_at_start = None
            print (f"DL AUTO : {discover_level}")
            #GO QUICKLY
            self.quicklaunch_auto(1,discover_level,active_box)

            #Variables
            window = int(round(discover_level / 2))
            tracklist_uris= []

            # Effective mood criteria — see effective_mood for the precedence
            # (dial gesture > box directive > box column > session default).
            energy, valence = self.effective_mood(active_box)
            radius = discover_level / 20.0 + 0.05   # DL=0 → 0.05, DL=10 → 0.55 (same as apply_mood_settings)
            OVERSAMPLE, POOL_CAP = 3, 60
            def _pool(c): return min(c * OVERSAMPLE, POOL_CAP)   # oversampled fetch size for an entry
            print(f"AUTO mood criteria: energy={energy} valence={valence} radius={round(radius,2)}")

            # Calculate track counts based on linear formulas that respect the limits
            # Base values for discover_level 0 and 10, with linear interpolation
            # favorites: 10 → 2 (linear: -0.8*dl + 10)
            # common: 8 → 5 (linear: -0.3*dl + 8)  
            # playlists: 8 → 5 (linear: -0.3*dl + 8)
            # albums: 4 → 5 (linear: 0.1*dl + 4)
            # incoming: 0 → 3 (linear: 0.3*dl + 0)
            # news: 0 → 10 (linear: 1.0*dl + 0)
            # Total: 30 → 30 (always 30)
            
            base_proportions = {
                'favorites': -0.8 * discover_level + 10,
                'common': -0.3 * discover_level + 8,
                'playlists': -0.3 * discover_level + 8,
                'albums_artists': 0.1 * discover_level + 4,
                'incoming': 0.3 * discover_level,
                'news': 1.0 * discover_level
            }
            
            # Add podcast proportion if in podcast mode
            if mode == 'podcast':
                base_proportions['podcasts'] = 0.9 * discover_level
            
            # Largest remainder, every positive source kept at one place at least
            # (boxbudget.split): rounding each source on its own dropped incoming
            # to 0 up to DL 5 in a 10-track mix, and gave the rounding error to news.
            base_counts = boxbudget.split(base_proportions, max_results)

            print(f"Track distribution: {base_counts} (total: {sum(base_counts.values())})")

            #ADD_TRACKS        
            #Common tracks
            if base_counts.get('common', 0) > 0:
                print(f"\nAUTO : Common {base_counts['common']} tracks\n")
                self.progress.step('Habits', base_counts['common'])
                common = self.get_common_tracks(self.stats_hour(),window,_pool(base_counts['common']))
                common = self._mood_pick(common, base_counts['common'], energy, valence, radius, discover_level)
                self.add_tracks(active_box, common, base_counts['common'], "library","o2m:history")

            # Incoming and News draw from the install's `incoming` / `new` boxes.
            # An install may have neither (o2m_5 has only `library` boxes), and a
            # None box raised inside this one try — which silently dropped every
            # bucket after it: favourites, albums, playlists, news. So each is
            # skipped when its box is missing, as the podcast bucket already was.
            #Incoming
            box1 = self.dbHandler.get_box_by_option_type('incoming') if base_counts.get('incoming', 0) > 0 else None
            if box1 is not None:
                print(f"\nAUTO : Incoming {base_counts['incoming']} tracks\n")
                self.progress.step('Incoming', base_counts['incoming'])
                library_link = self.get_spotify_playlist_from_box(box1)
                self._auto_bucket_from_box(active_box, box1, base_counts['incoming'], _pool(base_counts['incoming']),
                                           energy, valence, radius, discover_level, "incoming", library_link)

            #Favorites
            if base_counts.get('favorites', 0) > 0:
                print(f"\nAUTO : Fav {base_counts['favorites']} tracks\n")
                self.progress.step('Favorites', base_counts['favorites'])
                box1 = self.dbHandler.get_box_by_option_type('favorites')
                # Two sources, ONE budget. Each used to take the whole count, so the
                # bucket served it twice (5 + 6 for a budget of 6, measured
                # 2026-09-24). It is shared now — the liked tracks get the odd one —
                # and a source that is missing leaves its share to the other.
                n_fav = base_counts['favorites']
                has_liked, has_box = self.username is not None, box1 is not None
                # The odd place goes to either half at random: given to the liked
                # tracks every time, a 1-place bucket (a small mix, a high DL) never
                # drew from the favorites box at all.
                n_liked = (n_fav + random.randint(0, 1)) // 2 if (has_liked and has_box) else (n_fav if has_liked else 0)
                n_box = n_fav - n_liked if has_box else 0
                #Using spotify favs
                if n_liked > 0:
                    fav = self.spotifyHandler.get_library_favorite_tracks(_pool(n_liked))
                    fav = self._mood_pick(fav, n_liked, energy, valence, radius, discover_level)
                    self.add_tracks(active_box, fav, n_liked, "favorites", 'o2m:favorites')
                #Using the favorites box
                if n_box > 0:
                    library_link = self.get_spotify_playlist_from_box(box1)
                    self._auto_bucket_from_box(active_box, box1, n_box, _pool(n_box),
                                               energy, valence, radius, discover_level, "favorites", library_link)

            #Podcasts (only in podcast mode)
            if mode=='podcast' and base_counts.get('podcasts', 0) > 0:
                box1 = self.dbHandler.get_box_by_option_type('podcast')
                if box1:
                    print(f"\nAUTO : Podcasts {base_counts['podcasts']} tracks\n")                
                    self.progress.step('Podcasts', base_counts['podcasts'])
                    _plan = []
                    _pods = self.tracklistappend_box(box1,base_counts['podcasts'],attribute_to=active_box,plan_out=_plan)
                    self.apply_fill_plan(active_box, _plan)
                    self.add_tracks(active_box, _pods, base_counts['podcasts'], "podcast","o2m:podcast")
            
            #Albums/Artists
            # A container uri drawn here hands Mopidy the whole thing: an artist put
            # 1,769 tracks in a bucket of 4 (Pi, 2026-10-04, DL0 — the DL is passed
            # as `unit`, and unit=0 used to mean "the artist's uri"), and add_tracks
            # wrote a stat row for each before slicing — 2m20s holding the fill
            # flag, so every mood change on every screen was refused meanwhile.
            # The sources return tracks only now; this is the same net as
            # _auto_bucket_from_box, for the day one does not.
            if base_counts.get('albums_artists', 0) > 0:
                self.progress.step('Albums & artists', base_counts['albums_artists'])
                if (random.choice([1,2])) == 1:
                    print(f"\nAUTO : Albums {base_counts['albums_artists']} tracks\n")
                    aa = self.spotifyHandler.get_my_albums_tracks(_pool(base_counts['albums_artists']),discover_level)
                    aa = [u for u in (aa or []) if not self._CONTAINER_URI_RE.match(u)]
                    aa = self._mood_pick(aa, base_counts['albums_artists'], energy, valence, radius, discover_level)
                    self.add_tracks(active_box, aa, base_counts['albums_artists'], "library","spotify:album")
                else:
                    print(f"\nAUTO : Artists {base_counts['albums_artists']} tracks\n")
                    aa = self.spotifyHandler.get_my_artists_tracks(_pool(base_counts['albums_artists']),discover_level)
                    aa = [u for u in (aa or []) if not self._CONTAINER_URI_RE.match(u)]
                    aa = self._mood_pick(aa, base_counts['albums_artists'], energy, valence, radius, discover_level)
                    self.add_tracks(active_box, aa, base_counts['albums_artists'], "library","spotify:artist")

            #Playlists
            if base_counts.get('playlists', 0) > 0:
                self.progress.step('Playlists', base_counts['playlists'])
                pl_tracks,lib_link = self.spotifyHandler.get_playlists_tracks(_pool(base_counts['playlists']),discover_level)
                # Mood-bias the playlist pool while keeping each uri paired with its library link
                link_by_uri = dict(zip(pl_tracks, lib_link))
                pl_tracks = self._mood_pick(pl_tracks, base_counts['playlists'], energy, valence, radius, discover_level)
                print(f"\nAUTO : Playlist {base_counts['playlists']} tracks and {len(pl_tracks)} size \n")
                for u in pl_tracks:
                    self.add_tracks(active_box, uris=[u], max_results=1, force_option_type="library", library_link=link_by_uri.get(u, ''))

            #News
            box1 = self.dbHandler.get_news_source_box() if base_counts.get('news', 0) > 0 else None
            if box1 is not None:
                print(f"\nAUTO : News {base_counts['news']} tracks\n")
                self.progress.step('New', base_counts['news'])
                self._auto_bucket_from_box(active_box, box1, base_counts['news'], _pool(base_counts['news']),
                                           energy, valence, radius, discover_level, "new", "o2m:new")

            # One line to read a fill by: whether a shortfall is still a pattern
            # decides whether a final top-up is worth having.
            if _len_at_start is not None:
                try:
                    _queued = self.mopidyHandler.tracklist.get_length() - _len_at_start
                    print(f"AUTO: {_queued} tracks queued for a target of {max_results}")
                except Exception:
                    pass

        except Exception as val_e: 
            print(f"Erreur : {val_e}")

#TRACKLIST APPEND / MANAGEMENT 
    
    #Tracklist filling from box
#BASIC CATEGORIES (shared by /api/basic_boxes, /api/basic_toggle and the meta_* box patterns)
    _META_PATTERNS = {'meta_podcasts': 'podcast', 'meta_infos': 'info', 'meta_radios': 'radio'}

    @staticmethod
    def _content_lines(data):
        """A box's lines as classification reads them: `#` lines dropped (a
        disabled stream or include is not there), time windows stripped (a box's
        category does not change with the hour), block braces gone."""
        return [p.strip() for _, p in bdir.iter_lines(data or '')
                if p and not p.strip().startswith('#')]

    @classmethod
    def _is_cascade(cls, data):
        return any(l.startswith('box:') for l in cls._content_lines(data))

    def _box_category(self, data, option_type):
        """Classify any box (pinned or not) into a basic-view category, given its
        data/option_type. 'music' = an AUTO box (an `auto:` line) — even when it
        also includes other boxes: a cascade that holds the auto mix IS the music
        source, and excluding it left the Music actuator with nothing to drive
        (the install's 'Auto music' gained time-windowed includes and vanished
        from Basic). None = any other cascade or meta scenario box (not a direct
        source of any kind — leave it alone). 'other' = a direct, non-cascade box
        that isn't podcast/info/radio (e.g. a plain library/new box) — not one of
        the 4 actuators' fill sources, but counted as music when the actuators
        read what is ON, and swept up by Music OFF's catch-all (see meta_remove)
        so it doesn't get orphaned once activated some other way (Full view, NFC,
        cascade). Commented lines are ignored throughout.

        'radio' is the box's TYPE (option_type='radio', migration v35), set by
        hand like podcast and info. It used to be guessed from the content — any
        line looking like a stream — so a playlist box holding one stream
        ("P Vava": a playlist + Mon Petit France Inter, typed hidden) was a
        radio, and ALL drew it as the Radio source about one time in three."""
        lines = self._content_lines(data)
        if any(l.startswith('auto:') for l in lines):
            return 'music'
        if any(l.startswith('box:') or l.startswith('meta_') for l in lines):
            return None
        if option_type == 'podcast':
            return 'podcast'
        if option_type == 'info':
            return 'info'
        if option_type == 'radio':
            return 'radio'
        return 'other'

    def _live_category(self, box):
        """The actuator an ACTIVE box lights: its category, 'other' counting as
        music — the same rule Music OFF already applied when sweeping."""
        cat = self._box_category(getattr(box, 'data', ''), getattr(box, 'option_type', ''))
        return 'music' if cat == 'other' else cat

    def active_categories(self):
        """Which of the four actuators are ON, read from what is actually active —
        not from the pinned boxes of each category. A playlist box put down from
        the Full view, an album, the children of a cascade: each lights the tile
        that would switch it off. Internal boxes (`mopidy_box`, which joins as
        soon as anything plays) light nothing."""
        out = set()
        for b in list(self.activeboxs or []):
            if getattr(b, 'uid', None) in vbox.INTERNAL_UIDS:
                continue
            c = self._live_category(b)
            if c in self._ALL_CATS:
                out.add(c)
        return out

    def get_basic_categories(self):
        """Pinned boxes grouped into the basic-view categories (direct sources only).
        music: data has an 'auto:' line · podcast/info/radio: by option_type. Cascade boxes ('box:' lines), meta boxes
        ('meta_*' lines) and anything else uncategorized ('other') are excluded —
        they are scenarios or not a fill source, not one of the 4 direct sources."""
        cats = {'music': [], 'podcast': [], 'info': [], 'radio': []}
        for b in self.dbHandler.get_boxes_pinned():
            cat = self._box_category(b.get('data'), b.get('option_type'))
            if cat in cats:
                cats[cat].append(b)
        return cats

    def search_radio_stations(self, query):
        """Keyword search over the names of the stations o2m knows — the
        content-search feature's radio source (list_radio_stations)."""
        q = (query or '').lower()
        if not q:
            return []
        return [r for r in self.list_radio_stations() if q in r['name'].lower()]

    def list_radio_stations(self):
        """Every radio stream named in a box — the Browse view's "Your radios".
        Stations aren't Track-backed the way a played track is; their name is the
        '#Label' comment line immediately preceding the stream line (the
        established convention — see e.g. the 'Radios' box), else the name a play
        stored on its Track row, else the host. Read over EVERY box, not only the
        pinned radio ones: a station included in a music box is still yours.
        Disabled ('#http…') lines are skipped; deduped by uri, first label wins."""
        results, seen, unnamed = [], set(), []
        for box in Box.select(Box.uid, Box.data):
            label = None
            # iter_lines resolves both window shapes: a gated stream is still listed.
            for _, line in bdir.iter_lines(box.data or ''):
                line = (line or '').strip()
                if not line:
                    continue
                if line.startswith('#'):
                    label = line.lstrip('#').strip()
                    continue
                if self.is_radio_uri(line) and line not in seen:
                    seen.add(line)
                    results.append({'uri': line, 'name': label or '', 'box_uid': box.uid})
                    if not label:
                        unnamed.append(results[-1])
                label = None
        if unnamed:
            names = {t.uri: t.name for t in Track.select(Track.uri, Track.name)
                     .where(Track.uri.in_([r['uri'] for r in unnamed]))}
            for r in unnamed:
                r['name'] = names.get(r['uri']) or parse.urlparse(r['uri']).netloc or r['uri']
        results.sort(key=lambda r: r['name'].lower())
        return results

    _YT_PLAYLIST_RE = re.compile(r'^(?:yt|youtube):playlist:([\w-]+)$')
    _YT_PLAYLIST_URL_RE = re.compile(r'^(?:yt|youtube|web):.*youtube\.com/playlist\?(?:.*&)?list=([\w-]+)')

    def _scan_box_channels(self, boxes):
        """Every channel line of the boxes → {'label', 'type', 'boxes', 'title'}.

        A channel is a podcast feed (`podcast+<feed>`, O2M's ?max_results= hint
        dropped), a Radio France show (`rf:show:<page>`) or a YouTube channel —
        its uploads playlist (`yt:playlist:UU…`), any other playlist, spelled as a
        line or as its address, or a channel ADDRESS typed as a
        line, converted the way the box builder converts it (webmedia.
        youtube_channel; an @handle costs one page read, memoised 6 h). Its
        label is the '#Label' line right before it; `type` is 'info' when ANY
        news box names it — sticky, like an episode's classification. Time
        windows are read through (a window says when a line plays, not whether
        the box refers to it); disabled lines are skipped."""
        found = {}
        for uid, data, option_type in boxes:
            label = None
            for _, line in bdir.iter_lines(data or ''):
                line = (line or '').strip()
                if not line:
                    continue
                if line.startswith('#'):
                    low = line.lower()
                    label = (None if ('podcast+' in low or 'yt:' in low or 'youtube' in low)
                             else line.lstrip('#').strip() or None)
                    continue
                key, title = None, ''
                if line.startswith(('podcast+', 'rf:show:')) and '#' not in line:
                    key = re.sub(r'[?&]max_results=\d+', '', line)
                else:
                    m = self._YT_PLAYLIST_RE.match(line) or self._YT_PLAYLIST_URL_RE.match(line)
                    if m:
                        key = 'yt:playlist:' + m.group(1)
                    elif 'youtube.com/' in line and line.startswith(('web:', 'yt:', 'youtube:')):
                        ch = webmedia.youtube_channel(re.sub(r'^web:', '', line))
                        key, title = ch.get('uri'), ch.get('name') or ''
                if key:
                    f = found.setdefault(key, {'label': None, 'type': 'podcast',
                                               'boxes': [], 'title': ''})
                    f['label'] = f['label'] or label
                    f['title'] = f['title'] or title
                    if option_type == 'info' and not key.startswith('yt'):
                        f['type'] = 'info'
                    if uid not in f['boxes']:
                        f['boxes'].append(uid)
                label = None
        return found

    def sync_box_channels(self, force=False):
        """Bring the channel table's box index up to date with the boxes
        (DatabaseHandler.sync_box_channels). Cheap when nothing changed: the
        boxes are read and hashed (a few ms), and the scan only runs when the
        hash moved — which also catches a box written by another instance on
        older code, or by hand in the database. Returns True when it wrote."""
        import hashlib
        boxes = list(Box.select(Box.uid, Box.data, Box.option_type).tuples())
        sig = hashlib.md5(repr(boxes).encode('utf-8', 'ignore')).hexdigest()
        lock = self.__dict__.setdefault('_channels_lock', threading.Lock())
        with lock:
            if not force and sig == getattr(self, '_channels_sig', None):
                return False
            self.dbHandler.sync_box_channels(self._scan_box_channels(boxes))
            self._channels_sig = sig
            return True

    def _box_channels(self):
        try:
            self.sync_box_channels()
        except Exception as e:
            print(f"sync_box_channels: {e}")
        return self.dbHandler.box_channel_rows()

    @staticmethod
    def _channel_name(ch):
        if not (ch.label or ch.title) and (ch.box_line or '').startswith('yt'):
            return 'YouTube playlist'
        return (ch.label or ch.title
                or parse.urlparse(ch.url or ch.feed_url or '').netloc or ch.box_line)

    def list_youtube_channels(self):
        """Every YouTube channel named in a box — the Browse view's counterpart
        of list_podcast_channels. Read from the channel table's box index."""
        rows = [{'uri': ch.box_line, 'name': self._channel_name(ch),
                 'box_uid': (ch.in_boxes or '').split(',')[0]}
                for ch in self._box_channels() if ch.box_line.startswith('yt')]
        rows.sort(key=lambda r: r['name'].lower())
        return rows

    def list_podcast_channels(self):
        """Every podcast channel named in a box — a feed or a Radio France show,
        as the box line that plays it (browse it into episodes, or play it).
        Read from the channel table's box index (see sync_box_channels)."""
        rows = [{'uri': ch.box_line, 'name': self._channel_name(ch),
                 'box_uid': (ch.in_boxes or '').split(',')[0]}
                for ch in self._box_channels() if not ch.box_line.startswith('yt')]
        rows.sort(key=lambda c: c['name'].lower())
        return rows

    def list_channel_objects(self):
        """The Boxes column's Channels shelf: every channel the boxes name, in
        the tile shape (uri/name/sub/image) plus `type` ('podcast' | 'info'),
        which the activation passes on (see virtualbox.spec)."""
        rows = []
        for ch in self._box_channels():
            yt = ch.box_line.startswith('yt')
            typ = 'info' if ch.spoken_type == 'info' else 'podcast'
            rows.append({'uri': ch.box_line, 'name': self._channel_name(ch), 'type': typ,
                         'sub': 'YouTube' if yt else ('News' if typ == 'info' else 'Podcast'),
                         'image': ch.image_url or ''})
        rows.sort(key=lambda r: r['name'].lower())
        return rows

    def search_podcast_channels(self, query):
        """Keyword search over podcast channel labels — the podcast half of the
        content-search feature (see list_podcast_channels)."""
        q = (query or '').lower()
        if not q:
            return []
        return [c for c in self.list_podcast_channels() if q in c['name'].lower()][:20]

    def _pick_box_by_recency(self, boxes):
        """Recency × chance: rank by last_read_date, halving weights per rank."""
        def ts(b):
            lr = b.get('last_read_date')
            try:
                return lr.timestamp() if hasattr(lr, 'timestamp') else float(lr or 0)
            except Exception:
                return 0
        ranked = sorted(boxes, key=ts, reverse=True)
        weights = [2 ** -i for i in range(len(ranked))]
        return random.choices(ranked, weights=weights, k=1)[0]

    def meta_fill(self, cat, max_results=None):
        """Activate a category's sources within a max_results budget. music/radio
        are single-source (the mood engine sizes itself / a stream is endless) —
        one pick by recency×chance, unchanged. podcast/info activate ALL their
        (not-yet-active) sources at once, each asked for an equal share of the
        budget (limit // N); a source that can't fill its share (e.g. a 1-track
        news box) has its shortfall carried forward and redistributed equally
        across the sources processed after it, so a thin source doesn't leave the
        category under-filled when richer sources could have covered it. Runs
        server-side so an actuator tap is atomic — no client loop to interrupt.
        Locked (reentrant) around the whole read-modify-write of activeboxs: without
        it, tapping two actuators quickly (or racing the check_active_boxes_health
        watchdog) let two threads mutate the shared activeboxs list concurrently —
        a remove() on one thread's stale snapshot could raise/skip while another
        thread's box_action_remove never ran, leaving that box's tracks stuck in
        the tracklist even though the box looked deactivated."""
        with self._box_ops_lock(), self._ordering_batch():
            limit = max_results or self.max_results
            boxes = self.get_basic_categories().get(cat) or []
            if not boxes:
                return 0
            try:
                start = self.mopidyHandler.tracklist.get_length()
            except Exception:
                start = 0

            if cat in ('music', 'radio'):
                # Single-source: one pick by recency×chance, as before.
                pool = [b for b in boxes if not any(a.uid == b['uid'] for a in self.activeboxs)]
                if not pool:
                    return 0
                meta = self._pick_box_by_recency(pool)
                sub = self.dbHandler.get_box_by_uid(meta['uid'])
                if sub is None:
                    return 0
                self.activeboxs.append(sub)
                try:
                    self.box_action(sub)
                except Exception as e:
                    print(f"meta_fill({cat}) on {sub.uid}: {e}")
                if not self._order_nested():   # inside ALL, all_on orders once
                    self.interleave_tracklist(shuffle_first=self._take_order_pending())
                    self.lead_unfinished([sub])
                try:
                    return self.mopidyHandler.tracklist.get_length() - start
                except Exception:
                    return limit

            # Multi-source: equal split across every not-yet-active source, with
            # a running budget so an underfilled source's shortfall rolls forward.
            pool = [b for b in boxes if not any(a.uid == b['uid'] for a in self.activeboxs)]
            if not pool:
                return 0
            # Thinnest sources first. A shortfall only rolls forward, so a thin
            # source served LAST gave its unused places to nobody: the Info
            # actuator (Radio Infos, 25 feeds, then Radio Infos last, a single
            # infos:library bulletin) queued 15 + 1 = 16 of 30. Served first, the
            # bulletin takes its one place and the rich box the 29 left. Fewer
            # content lines is a proxy for fewer items, not a measure — a wrong
            # guess only gives back today's order. Stable sort: ties keep the
            # pinned order.
            subs = [s for s in (self.dbHandler.get_box_by_uid(m['uid']) for m in pool)
                    if s is not None]
            subs.sort(key=lambda s: len([l for l in self._content_lines(s.data)
                                         if not bdir.is_directive(l)]))
            gained_total = 0
            budget = limit
            for i, sub in enumerate(subs):
                share = max(1, round(budget / (len(subs) - i)))
                self.activeboxs.append(sub)
                try:
                    before = self.mopidyHandler.tracklist.get_length()
                except Exception:
                    before = None
                try:
                    self.one_box_changed(sub, max_results=share)
                except Exception as e:
                    print(f"meta_fill({cat}) on {sub.uid}: {e}")
                try:
                    got = self.mopidyHandler.tracklist.get_length() - before if before is not None else share
                except Exception:
                    got = share
                gained_total += got
                budget -= got   # a shortfall (got < share) rolls forward; a surplus tightens the rest
                if budget <= 0:
                    break
            if not self._order_nested():   # inside ALL, all_on orders once
                self.interleave_tracklist(shuffle_first=self._take_order_pending())
                self.lead_unfinished(subs)
            return gained_total

    def meta_remove(self, cat):
        """Deactivate every active box of a category (mirror of meta_fill). See
        meta_fill's docstring for why this needs the same lock.

        Music is the catch-all bucket: it ALSO sweeps up any currently-active box
        that isn't podcast/info/radio/cascade/meta either (checked directly on the
        live box, not just the pinned list, so an unpinned one — Full view, NFC,
        cascade — isn't missed). Without this, a plain library/new-style box
        activated some other way than the Music actuator (e.g. a pinned
        'newnotcompleted:library' box tapped in the Full view's Boxes panel) has
        no category claiming it, so no actuator — including Music OFF — could
        ever remove its tracks; they'd sit in the tracklist forever."""
        with self._box_ops_lock():
            uids = {b['uid'] for b in (self.get_basic_categories().get(cat) or [])}
            # Every active box this actuator shows as ON, pinned or not — the tile
            # must switch off exactly what lit it (active_categories).
            for b in self.activeboxs:
                if self._live_category(b) == cat:
                    uids.add(b.uid)
            removed = 0
            for b in [x for x in self.activeboxs if x.uid in uids]:
                try:
                    if b not in self.activeboxs:
                        continue   # already removed by a concurrent call in this same lock window
                    self.deactivate_box(b)
                    removed += 1
                except Exception as e:
                    print(f"meta_remove({cat}) on {b.uid}: {e}")
            return removed

    # The Basic view's ALL, in the core: the button, /api/basic_all (the IR
    # remote) and a box holding only `meta_all` (an NFC card) are one gesture and
    # must agree on what it does.
    _ALL_CATS = ('music', 'podcast', 'info', 'radio')

    def _all_categories(self):
        """Categories that have at least one box, and the categories now on — read
        from what is active, like the tiles (active_categories): a category can be
        on without a pinned box of its own."""
        cats = {c: b for c, b in self.get_basic_categories().items() if c in self._ALL_CATS and b}
        on = [c for c in self._ALL_CATS if c in self.active_categories()]
        return cats, on

    def all_on(self, max_results=None):
        """Turn on every category not on yet, in a random order (a fixed one
        always opened on music). Returns the categories turned on. Its alternation
        has the last word, over the lead a category's fill may have set."""
        with self._box_ops_lock(), self._ordering_batch():
            cats, on = self._all_categories()
            order = [c for c in cats if c not in on]
            random.shuffle(order)
            for c in order:
                self.meta_fill(c, max_results)
            self.interleave_tracklist(shuffle_first=self._take_order_pending())
            return order

    def toggle_all(self, mode='toggle'):
        """ALL. `toggle`: every category on -> everything off; otherwise the
        categories still off are turned on, then playback started — ALL is lit
        only when everything is on, so a press while it is unlit must never turn
        off what is playing (music alone on used to be switched off). `on` / `off` state the wanted
        result. Categories with no box are left out, as the button leaves them.
        One operation under one hold of the box lock, and a toggle repeated
        within a second (a remote key held down, a card read twice) is dropped."""
        guard = self.trigger('basic_all') if mode == 'toggle' else contextlib.nullcontext(True)
        with guard as go:
            if not go:
                return {'ok': True, 'action': 'ignored', 'reason': 'repeat'}
            with self._box_ops_lock(), self.filling():
                cats, on = self._all_categories()
                all_on = bool(on) and all(c in on for c in cats)
                if mode == 'off' or (mode == 'toggle' and all_on):
                    order = list(on)
                    random.shuffle(order)
                    for c in order:
                        self.meta_remove(c)
                    return {'ok': True, 'action': 'off', 'cats': on}
                turned = self.all_on()
                self.play_or_resume()
                return {'ok': True, 'action': 'on', 'cats': turned}

    def tracklistappend_box(self,box,max_results,attribute_to=None,plan_out=None):
        # attribute_to: the box that dynamically-added tracks (skip badge, box_id
        # in _track_info, and hence deactivation cleanup) get tagged under.
        # Defaults to `box` itself (the normal case: a box's own data is being
        # read to fill ITS OWN tracklist entry). Some content patterns below
        # (spotify:library / newnotcompleted:library / newrecent:library /
        # albums:spotify) call add_tracks internally rather than returning URIs
        # to the caller — when tracklistappend_box is instead called to borrow
        # ANOTHER box's content on behalf of a currently-active box (e.g.
        # tracklistfill_auto's "News" component reads the option_type='new' box
        # to mix a few of its tracks into Music/Auto's own mix), those internal
        # calls used to tag tracks under `box` (the box being READ) instead of
        # the box actually being activated — so turning that active box off
        # could never find/remove them (observed: Music off left "Newnotcompleted"
        # tracks stuck when other actuators were still active and the box-count
        # never dropped to 0, which is when a separate blanket-clear fallback
        # would otherwise have masked the issue). Pass attribute_to to fix that.
        tag_box = attribute_to or box
        #Variables
        tracklist_uris = []
        tl_length_at_start = self.mopidyHandler.tracklist.get_length()
        # Four content patterns (spotify:library, newnotcompleted:library,
        # newrecent:library, albums:spotify) carry a per-source library_link, and
        # two of them bypass_remove_filter because their uris are pre-filtered in
        # the DB — the REMOVE logic in add_tracks would otherwise drop them all.
        # A flat uri list cannot express either, which is why they used to add
        # inline while every other branch returned uris to the caller.
        #
        # plan_out turns them into "describe what to add" instead. Passing None
        # keeps the historic inline behaviour verbatim, so a caller not yet
        # migrated is untouched.
        _planned = [0]
        _box_total = max_results   # the line loop rebinds max_results to each line's share

        def _plan_or_add(uris, remaining, library_link='', bypass_remove_filter=False):
            items = [u for u in (uris or []) if u]
            if not items:
                return 0
            if plan_out is None:
                return self.add_tracks(tag_box, items, remaining,
                                       library_link=library_link,
                                       bypass_remove_filter=bypass_remove_filter)
            plan_out.append({'uris': items, 'max_results': remaining,
                             'option_type': getattr(tag_box, 'option_type', None),
                             'library_link': library_link,
                             'bypass_remove_filter': bypass_remove_filter})
            added = min(len(items), remaining or len(items))
            _planned[0] += added
            return added

        # The owner add_tracks will register these tracks under — the same box
        # tracklistfill_auto passes as active_box when it fills through box1.
        _owner = getattr(attribute_to or box, 'uid', None)

        def _from_line(uris, line):
            """Record which line drew these uris, for their Source (see _source_hint)."""
            if _owner and line:
                if len(self._source_hint) > 5000:   # never consumed: a fill cut short
                    self._source_hint.clear()
                for u in util.flatten_list(uris or []):
                    if isinstance(u, str) and u:
                        self._source_hint[(_owner, u)] = line
            return uris

        def _remaining():
            # Budget consumed so far: what actually landed in the tracklist (the
            # historic measure) plus what has only been planned. One of the two
            # is always zero, so on the legacy path this is the old expression.
            # Never more than this line's share, never more than what is left of
            # the box's total.
            live = self.mopidyHandler.tracklist.get_length() - tl_length_at_start
            return max(0, min(max_results, _box_total - live - _planned[0]))
        if max_results>0:
            
            # Discover level and mood — see effective_dl / effective_mood for the
            # precedence (dial gesture > box directive > box column > session default).
            discover_level = self.effective_dl(box)
            energy, valence = self.effective_mood(box)

            # Smart selection (popularity/mood/cooldown via _expand_pick) is the DEFAULT:
            # it applies when option_sort is 'smart' OR unspecified (NULL/empty).
            # Only an explicit basic mode (shuffle/asc/desc) opts out to the legacy path.
            smart = ((getattr(box, 'option_sort', None) or 'smart') == 'smart')

            #DB Regulation (tmp)
            #self.reg_box_db(box)
            content = 0

            # Looping on hybrid playlist (delimited by \n)
            # Resolve time windows once, here: iter_lines handles both the inline
            # form and blocks, and hands back plain stripped payloads. Everything
            # below — the prefetch pools as well as the dispatch — then works on
            # lines that apply right now, with no prefix and no block indentation
            # left to trip a startswith().
            data = [p for ok, p in bdir.iter_lines(box.data)
                    if ok and p and not p.startswith('#')]
            data = [x.replace('\r', '') for x in data]

            # Podcast feeds share the box's budget instead of each taking all of it.
            # Without this, every 'podcast+' line was handed the SAME max_results, so
            # a long feed (Banzaii, 24 episodes) flooded the tracklist while a short
            # one (Very good trip, 6 published) contributed a fraction — the mix was
            # driven by feed length, not by any intent. Same rolling-budget rule as
            # meta_fill uses across boxes: an equal share each, and the shortfall of a
            # thin feed rolls forward to the ones processed after it.
            _pod_feeds = [x for x in data if 'podcast+' in x and '#' not in x]
            _pod_left = len(_pod_feeds)
            _pod_budget = max_results

            # Same rolling budget for the experimental 'web:' pages.
            _web_left = len([x for x in data if x.strip().startswith(('web:', 'web:'))])
            _web_budget = max_results

            # Warm the Radio France episode cache for every 'rf:sujet:' line at once.
            # Each line costs one API call per station, and the loop below is
            # sequential, so a box holding a dozen subjects took ~55s to activate —
            # long enough that the UI looks like it did nothing. The lookups are
            # independent and IO-bound, so run them concurrently here; the loop then
            # hits radiofrance's short-lived cache and returns immediately.
            _rf_lines = [x.strip() for x in data
                         if x.strip().startswith(('rf:sujet:', 'rf:subject:'))]
            _rf_done = {}
            if len(_rf_lines) > 1 and self.rf_enabled():
                import concurrent.futures as _cf
                def _warm(line):
                    try:
                        value, _sep, st = line.split(':', 2)[2].partition('@')
                        picked = [rf.STATIONS.get(x.strip().lower(), x.strip().upper())
                                  for x in st.split(',') if x.strip()]
                        return line, self.rf_subject_episodes(value.strip(), max_results,
                                                              picked or None)
                    except Exception as e:
                        print(f"rf:sujet prefetch ({line}): {e}")
                        return line, []
                try:
                    with _cf.ThreadPoolExecutor(max_workers=min(8, len(_rf_lines))) as _ex:
                        for _line, _uris in _ex.map(_warm, _rf_lines):
                            _rf_done[_line] = _uris
                except Exception as e:
                    print(f"rf:sujet prefetch pool: {e}")

            # Same for the podcast feeds: fetched together here, the dispatch below
            # then reads them from the memo (_feed_items). Same test as the dispatch.
            self.prefetch_feeds([x.strip().split('+')[1] for x in _pod_feeds])

            # ONE budget for the whole box, shared between its lines (boxbudget:
            # without it the first playlist of a box took all of it, and a cascade
            # queued one quota per included box on top of its own).
            # Not when BORROWING another box's content (tracklistfill_auto reading
            # the incoming / new box): that is a candidate pool the mood pick draws
            # from, oversampled on purpose — splitting it would only shrink the
            # choice. Feeds and pages keep their own rolling budget there, as before.
            _sharing = attribute_to is None or attribute_to is box
            if _sharing:
                _pod_left = _web_left = 0   # the shared budget already splits them
            _budget = boxbudget.BoxBudget(
                max_results, [x for x in data if not bdir.is_directive(x)])
            _open = None   # counts before the line being served, settled at the next
            _line_step = None

            def _counts():
                n = sum(len(x) if isinstance(x, list) else (1 if x else 0)
                        for x in tracklist_uris)
                return n + self.mopidyHandler.tracklist.get_length() + _planned[0]

            for content in data:
                # Settle the previous line here rather than after its branch: several
                # branches leave with `continue`.
                if _open is not None:
                    _line_got = _counts() - _open
                    _budget.spent(_line_got)
                    self.progress.got(_line_step, _line_got)
                    _open = None
                # Windows were already resolved above. Directives (dl:/mood:) were
                # read by the pre-pass in effective_dl / effective_mood, so they must
                # not fall through to the branches and be mistaken for content.
                if bdir.is_directive(content):
                    continue
                _share = _budget.take(content) if _sharing else None
                if _share is not None:
                    max_results = _share
                    if max_results <= 0:
                        print(f"box {box.uid}: budget spent, '{content.strip()[:60]}' skipped")
                        continue
                    _open = _counts()
                    _line_step = None
                    if 'box:' not in content:   # an included box announces itself
                        # The AUTO mix announces its own buckets, each with its count.
                        _line_step = self.progress.step(self._fill_line_label(content),
                                                        0 if content.strip().startswith('auto') else max_results)

                # A tag: every track carrying it, drawn like an artist is — through
                # _expand_pick (popularity, mood, cooldown), since a tag is a body of
                # work far larger than a tracklist. First in the chain on purpose: the
                # branches below test SUBSTRINGS ("library", "podcast+", "spotify"),
                # and a tag is free text that can contain any of them.
                if content.strip().startswith('tag:'):
                    _tag = content.strip()[4:].strip()
                    _pool = self.dbHandler.get_tag_track_uris(_tag)
                    if _pool:
                        tracklist_uris.append(_from_line(self._expand_pick(_pool, max_results, energy, valence, discover_level, exclude_hidden=(getattr(box, 'option_type', '') not in ('hidden', 'trash')), only_new=self._is_new_box(box)), 'tag:' + _tag))
                    else:
                        print(f"tag:{_tag}: no track carries it — skipped")

                # tv: — a video cast to the TV. A box holding only tv: lines never
                # gets here (/api/box hands it to tvcast); one mixed into a music
                # box has nothing to add to the tracklist.
                elif content.startswith('tv:'):
                    pass

                #Other box called (cascade include)
                elif "box:" in content :
                    box_uid = content.split(":", 1)[1].strip()
                    sub_box = self.dbHandler.get_box_by_uid(box_uid)
                    if sub_box is None:
                        print(f"box include: unknown box uid '{box_uid}' — skipped")
                        continue
                    # Dedup: don't register the same included box twice (it made activeboxs
                    # grow and double-loaded on the next reload).
                    if not any(b.uid == sub_box.uid for b in self.activeboxs):
                        self.activeboxs.append(sub_box)  #adding box to list
                        self._cascade_owned.add(sub_box.uid)
                    # During a full reload, load each box at most once per cycle so a cascade
                    # include + a direct reload don't double it.
                    seen = getattr(self, '_reload_seen', None)
                    if seen is not None:
                        if sub_box.uid in seen:
                            continue
                        seen.add(sub_box.uid)
                    print(f"added box {sub_box}")
                    self.note_box_include(box, sub_box)
                    # The child fills with its SHARE of this box, not its own quota;
                    # remembered so a later rebuild of the child alone (a mood change)
                    # keeps it.
                    if _sharing:
                        self._box_share[sub_box.uid] = max_results
                    self.box_action(sub_box, max_results=self._box_share.get(sub_box.uid))
                
                # Recommandation
                elif "recommendation" in content:
                    media_parts = content.split(":")
                    if media_parts[3] == "genres":  # si les seeds sont des genres
                        genres = media_parts[4].split(",")  # on sépare les genres et on les ajoute un par un dans une liste
                        tracks_uris = self.spotifyHandler.get_recommendations(seed_genres=genres, limit=max_results, discover_level=self.discover_level)  # Envoie les paramètres au recoHandler pour récupérer les uris recommandées
                        #self.add_tracks(box, tracks_uris, max_results)  # Envoie les uris au mopidy Handler pour modifier la tracklist
                        tracklist_uris.append(tracks_uris)
                    elif media_parts[3] == "artists":  # si les seeds sont des artistes
                        artists = media_parts[4].split(",")  # on sépare les artistes et on les ajoute un par un dans une liste
                        tracks_uris = self.spotifyHandler.get_recommendations(seed_artists=artists, limit=max_results, discover_level=self.discover_level)  # Envoie les paramètres au recoHandler pour récupérer les uris recommandées
                        #self.add_tracks(box, tracks_uris, max_results)  # Envoie les uris au mopidy Handler pour modifier la tracklist
                        tracklist_uris.append(tracks_uris)

                # here&now:library (daily habits + library auto extract)
                elif "herenow:library" in content :
                    window = int(round(discover_level / 2))
                    max_result1 = int(round(max_results/2))
                    tracklist_uris.append(self.get_common_tracks(self.stats_hour(),window,max_result1))
                    tracklist_uris.append(self.spotifyHandler.get_my_albums_tracks(max_result1,1))

                # auto:library testing (daily habits + library auto extract)
                elif "auto:library" in content :
                    tracklist_uris.append(self.tracklistfill_auto(box,max_results,discover_level))

                # meta_podcasts / meta_infos / meta_radios — category fills (the basic-view
                # actuators as box patterns): sources drawn recency × chance until the
                # limit is reached. Music's equivalent is auto:library above.
                elif content.strip() in self._META_PATTERNS:
                    self.meta_fill(self._META_PATTERNS[content.strip()], max_results)

                # meta_all — every category at once. A box holding ONLY this line is
                # a trigger and never gets here: /api/box runs toggle_all for it, so
                # the card switches everything off as well as on. Mixed with other
                # lines, or reached through a box: include, it only fills — like
                # the other meta_ lines, it turns things on.
                elif content.strip() == 'meta_all':
                    self.all_on(max_results)

                # auto:library testing (daily habits + library auto extract)
                elif "auto_podcast:library" in content :
                    tracklist_uris.append(self.tracklistfill_auto(box,max_results,discover_level,'podcast'))

                # spotify:library (library random extract)
                elif "spotify:library" in content:
                    print("spotify:library")
                    max_result1 = int(round(max_results / 2))
                    album_pairs = self.spotifyHandler.get_my_albums_tracks(max_result1, 1, return_pairs=True)
                    artist_pairs = self.spotifyHandler.get_my_artists_tracks(max_result1, 1, return_pairs=True)
                    for uri, source in album_pairs + artist_pairs:
                        remaining = _remaining()
                        if remaining <= 0:
                            break
                        _plan_or_add([uri], remaining, library_link=source or '')

                # spotify:library (library random extract)
                elif "spotify:library2" in content :
                    print ("spotify:library2")
                    max_result1 = int(round(max_results/3))
                    tracklist_uris.append(self.spotifyHandler.get_my_albums_tracks(max_result1,1))
                    tracklist_uris.append(self.spotifyHandler.get_my_artists_tracks(max_result1,1))
                    tracklist_uris.append(self.spotifyHandler.get_library_favorite_tracks(max_result1))

                # o2m:favorites (favorites only)
                elif "o2m:favorites" in content :
                    print ("o2m:favorites")
                    tracklist_uris.append(self.spotifyHandler.get_library_favorite_tracks(max_results))

                # Backward compatibility: legacy spotify:favorites
                elif "spotify:favorites" in content:
                    print ("spotify:favorites (legacy) -> o2m:favorites")
                    tracklist_uris.append(self.spotifyHandler.get_library_favorite_tracks(max_results))

                # now:library (daily habits)
                elif "now:library" in content :
                    print ("now:library")
                    window = int(round(discover_level / 2))
                    tracklist_uris.append(self.get_common_tracks(self.stats_hour(),window,max_results))

                # infos:library (more recent news podcasts (to be updated))
                elif "infos:library" in content :
                    tracklist_uris.append(self.lastinfos(box,max_results))

                # newnotcompleted:library — pre-filtered in DB, bypass REMOVE in add_tracks
                elif "newnotcompleted:library" in content:
                    remaining = _remaining()
                    if remaining > 0:
                        uri_new = self.get_new_tracks_notread(remaining)
                        if uri_new:
                            _plan_or_add(uri_new, remaining, library_link='o2m:newnotcompleted', bypass_remove_filter=True)

                # newrecent:library — pre-filtered in DB, bypass REMOVE in add_tracks
                elif "newrecent:library" in content:
                    remaining = _remaining()
                    if remaining > 0:
                        days = 60
                        uri_new = self.get_newrecent_tracks(remaining, days)
                        if uri_new:
                            _plan_or_add(uri_new, remaining, library_link='o2m:newrecent', bypass_remove_filter=True)

                # album:local
                elif "albums:local" in content :
                    #list_album = self.mopidyHandler.library.search({'album': ['a']})
                    list_album = self.mopidyHandler.library.get_distinct("albumartist")
                    print(f"List albums{list_album}")
                    random.shuffle(list_album)
                    list_album = list_album[0]['id']
                    print(f"List albums{list_album}")
                    #list_album = list_album[0]['id']
                    if len(list_album)>0:
                        tracklist_uris.append(uri_new)
                        #self.add_tracks(box, uri_new, max_results) # Envoie les uris en lecture
                        print(f"Adding : {uri_new} tracks")
                        content += 1

                # albums:spotify — direct call to carry the selected album/artist as library_link
                elif "albums:spotify" in content :
                    remaining = _remaining()
                    if remaining > 0:
                        if (random.choice([1,2])) == 1:
                            uris, source = self.spotifyHandler.get_my_albums_tracks(1, 0, return_source=True)
                        else:
                            # An artist is a body of work, not a record: its pool is
                            # drawn from like a spotify:artist: line, not played in order.
                            uris, source = self.spotifyHandler.get_my_artists_tracks(1, 0, return_source=True)
                            if uris:
                                uris = self._expand_pick(uris, remaining, energy, valence, discover_level,
                                                         exclude_hidden=(getattr(box, 'option_type', '') not in ('hidden', 'trash')),
                                                         only_new=self._is_new_box(box))
                        if uris:
                            _plan_or_add(uris, remaining, library_link=source or '')

                # Autos mode (to be optimized with the above code)
                elif "auto:library" in content:
                    tracklist_uris.append(self.tracklistfill_auto(box,max_results,discover_level))

                elif "auto_simple:library" in content:
                    tracklist_uris.append(self.tracklistfill_auto(box,max_results,discover_level,'simple'))

                elif "infos:library" in content:
                    tracklist_uris.append(self.lastinfos(box,max_results))

                # Unfinished podcasts
                elif "podcasts:unfinished" in content:
                    uris = self.dbHandler.get_uris_podcasts_notread(max_results, discover_level)
                    if uris:
                        tracklist_uris.append(uris)

                # Radio France (OpenAPI). 'rf:show:<page url>' = one show, latest
                # unheard episodes; 'rf:sujet:<theme|tag>' (alias 'rf:subject:')
                # = a DYNAMIC box, whatever the stations published on that
                # subject over the API's 7-day window. RF's RSS is broken
                # server-side, so both expand through the API into plain https
                # mp3 URIs, which mopidy plays directly.
                elif content.strip().startswith('rf:'):
                    rf_line = content.strip()
                    if rf_line.startswith('rf:show:'):
                        tracklist_uris.append(
                            self.rf_show_episodes(rf_line[len('rf:show:'):], max_results))
                    elif rf_line.startswith(('rf:sujet:', 'rf:subject:')):
                        if rf_line in _rf_done:
                            tracklist_uris.append((_rf_done[rf_line] or [])[:max_results])
                        else:
                            value, _sep, stations = rf_line.split(':', 2)[2].partition('@')
                            picked = [rf.STATIONS.get(x.strip().lower(), x.strip().upper())
                                      for x in stations.split(',') if x.strip()]
                            tracklist_uris.append(
                                self.rf_subject_episodes(value.strip(), max_results, picked or None))

                # web:<url> — experimental: read a web page, play what it holds.
                # 'xp:' is the prefix this shipped under for a few days; still read,
                # never written (see webmedia.LEGACY_PREFIX).
                # Shares the box budget between several pages exactly as the feeds
                # above do: one replay listing holding three hour-long conferences
                # must not crowd out the other lines of the box.
                elif content.strip().startswith(('web:', 'web:')):
                    _share = max(1, round(_web_budget / _web_left)) if _web_left > 0 else max_results
                    _got = self.web_page_tracks(
                        box, webmedia.media_url(content.strip()), _share)
                    _web_left = max(0, _web_left - 1)
                    _web_budget = max(0, _web_budget - len(_got or []))
                    tracklist_uris.append(_got)

                # Podcast channel
                elif "podcast+" in content and "#" not in content:
                    print(f"Podcast channel : {content}")
                    self.update_stat_raw(content)
                    _share = max(1, round(_pod_budget / _pod_left)) if _pod_left > 0 else max_results
                    _got = self.add_podcast_from_channel(box, content, _share)
                    _pod_left = max(0, _pod_left - 1)
                    _pod_budget = max(0, _pod_budget - len(_got or []))
                    tracklist_uris.append(_got)
                    # On doit rechercher un index de dernier épisode lu dans une bdd de statistiques puis lancer les épisodes non lus
                    # tracklist_uris += self.get_unread_podcasts(shows)

                # Podcast episode
                elif "podcast+" in content and "#" in content:
                    feedurl = content.split("+")[1]
                    tracklist_uris.append(self.get_podcast_from_url(feedurl))

                # Podcast:channel
                elif "podcasts:channel" in box.data:
                    self.update_stat_raw(box.data)
                    #self.add_podcast_from_channel(box,content,max_results)
                    tracklist_uris.append(self.add_podcast_from_channel(box,box.data,max_results))    

                # Spotify
                elif "spotify" in content:
                    #print ([data])
                    #self.update_stat_raw([data])
                    media_parts = content.split(":")
                    if media_parts[1] == "artist":
                        # Smart only: expand the artist's cached tracks and stochastically pick.
                        cached = self.dbHandler.get_artist_track_uris(media_parts[2]) if smart else None
                        if cached:
                            tracklist_uris.append(_from_line(self._expand_pick(cached, max_results, energy, valence, discover_level, exclude_hidden=self._named_line_exclusion(box), only_new=self._is_new_box(box)), content.strip()))
                        else:
                            # Basic / cache-miss: legacy top + all tracks (may hit the API)
                            tracks_uris = self.spotifyHandler.get_artist_top_tracks(media_parts[2])  # 10 tops tracks of artist
                            tracklist_uris.append(_from_line(self.spotifyHandler.get_artist_all_tracks(media_parts[2], limit=max(1, max_results - 10)), content.strip()))  # all tracks of artist with no specific order
                    elif media_parts[1] == "album":
                        # Smart only: expand album sub-tracks from AlbumTrack and stochastically pick.
                        cached = self.dbHandler.get_album_tracks(media_parts[2]) if smart else None
                        if cached:
                            tracklist_uris.append(_from_line(self._expand_pick(cached, max_results, energy, valence, discover_level, exclude_hidden=self._named_line_exclusion(box), only_new=self._is_new_box(box)), content.strip()))
                        else:
                            tracklist_uris.append(content)  # basic: raw URI, Mopidy resolves the whole album
                    elif media_parts[1] == "playlist":
                        if smart:
                            # Cache playlist content if not already fresh (cache-first, 1 API call max)
                            self.spotifyHandler.cache_playlist_by_id(media_parts[2])
                            cached = self.dbHandler.get_playlist_track_uris(media_parts[2])
                        else:
                            cached = None
                        if cached:
                            tracklist_uris.append(_from_line(self._expand_pick(cached, max_results, energy, valence, discover_level, exclude_hidden=self._named_line_exclusion(box), only_new=self._is_new_box(box)), content.strip()))
                        else:
                            tracklist_uris.append(content)  # basic: raw URI, Mopidy resolves the whole playlist
                    else:
                        tracklist_uris.append(content)

                # Other contents in the playlist
                else : 
                    if "playlist" in content: self.update_stat_raw(content)
                    tracklist_uris.append(content)  # Recupère l'uri de chaque track pour l'ajouter dans une liste

            if _open is not None:
                self.progress.got(_line_step, _counts() - _open)   # the last line

            #print (f"AUTO : Box : {tracklist_uris}")
            #tracklist_uris = util.flatten_list(tracklist_uris)

        return tracklist_uris  

    def lastinfos(self,box,max_results):
        # The French broadcast grid below is in local time, so ask for it that way
        # rather than trusting the container's clock (see bdir.local_now).
        _now = bdir.local_now()
        hour = _now.hour
        minute = _now.minute
        day = datetime.datetime.today().weekday() #0 : Monday - 6 : Sunday
        info_url = ""
        print (f"infos:library {day} {hour} {minute}")
        #Week
        if day < 5:
            if hour <= 7 : info_url = "rss_10055.xml" #FC 7h
            if hour ==8 and minute <= 20 : info_url = "rss_10055.xml" #FC 7h30
            if (hour == 8 and minute > 20) or (hour >=9 and hour < 14) : info_url = "rss_12495.xml" #FI 8h
            #if hour >= 10 and hour < 14: info_url= "rss_12735.xml" #FI 9h
            if hour >= 14 and hour < 19: info_url = "rss_11673.xml" #FI 13h
            if (hour == 18 and minute > 20): info_url = "rss_11731.xml" #FI 18h
            if (hour == 19 and minute > 20) or hour >= 20 : info_url = "rss_11736.xml" #FI 19h
            if hour < 8 and day == 0: info_url = "rss_18911.xml" #FI Week end 19h
        #Week-end
        else:
            if (hour >= 8 and hour < 10) : info_url = "rss_18835.xml" #FI Week end 7h
            if (hour >= 10 and hour < 14) or (hour == 9 and minute >= 25): info_url= "rss_12735.xml" #FI 9h
            if hour >= 14 and hour <= 19: info_url = "rss_18909.xml" #FI Week end 13h
            #if hour >= 14 and hour <= 19: info_url = "rss_12735.xml" #FI Week end 13h
            if ((hour == 18 and minute > 20) and hour < 20) or (hour <= 9 and day == 6) : info_url = "rss_18910.xml" #FI Week end 18h
            if (hour == 19 and minute > 20)  or (hour <= 9 and minute < 25) or hour > 19: info_url = "rss_18911.xml" #FI Week end 19h
            if  day == 5 and ((hour < 9) or (hour == 9 and minute < 25)) : info_url = "rss_11736.xml" #FI 19h
        
        try:
            if info_url != "":
                info_url = "podcast+https://radiofrance-podcast.net/podcast09/" + info_url + "?max_results=1"
                print (info_url)
                # The latest edition or nothing: once it has been heard, the one
                # behind it is yesterday's.
                tracklist_uris = self.add_podcast_from_channel(box,info_url, max_results, latest_only=True)
                return tracklist_uris
        except Exception as val_e: 
            print(f"Erreur : {val_e}")
            #return []

    def web_page_tracks(self, box, page_url, max_results):
        """`web:<url>` — whatever a web page holds that o2m can play.

        The experimental line. Every other source announces what it is; a page
        announces nothing, so this one goes and looks (see `webmedia`). What
        comes back already wears the right uri: a YouTube video as `yt:video:`,
        an mp3 as itself, an RSS feed expanded through the normal podcast path,
        and only what nothing else can carry stays `web:`.

        The page is registered as a CHANNEL. That is not bookkeeping — it is
        where the Referer lives, without which an embed-only Vimeo is refused,
        and it is what lets the panel name the source instead of showing a url.
        """
        page_url = (page_url or '').strip()
        if not page_url:
            return []
        found = webmedia.find_media(page_url, limit=max(10, max_results or 10))
        items = found.get('items') or []
        if found.get('reason'):
            # 'challenge' is worth its own sentence: the page was not empty, we
            # were refused. No header gets past it, so there is nothing to retry.
            print(f"web: {page_url} -> {found['reason']}"
                  + (" (the site refuses automated readers)" if found['reason'] == 'challenge' else ""))
            return []

        try:
            self.dbHandler.upsert_podcast_channel(
                page_url, 'web', title=found.get('title') or page_url, url=page_url)
        except Exception as e:
            print(f"web: channel {page_url}: {e}")

        uris, episodes = [], []
        for it in items:
            uri = it['uri']
            # A feed found on the page is a podcast, not a one-off: hand it to the
            # subsystem that knows about episodes, resume and unread.
            if uri.startswith('podcast+'):
                uris += self.add_podcast_from_channel(box, uri, max_results) or []
                continue
            self._web_pages[uri] = page_url
            uris.append(uri)
            # The row is opened WITHOUT a name on purpose. What the page calls a
            # link ("Lire le replay …") is a button label, not a title, and
            # upsert_episodes never overwrites a name once set — so writing the
            # provisional one here would lock the real title out for good. The
            # extractor knows it ("Les mots des transitions - cycle 8 — Problème
            # systémique") and fills it at resolution, a moment later.
            episodes.append({'uri': uri, 'name': '', 'length': None, 'day': None})

        if episodes:
            try:
                # Classified from the PAGE, like a feed is classified as a whole:
                # the box referencing it is what says 'info' or 'podcast'.
                self.dbHandler.upsert_episodes(
                    episodes, channel_id=page_url,
                    option_type=self._spoken_type_for_uri(page_url))
            except Exception as e:
                print(f"web: store {page_url}: {e}")

        # Same unread rule as every other spoken source: a replay already watched
        # to the end does not come back.
        uris = self._unread_spoken_uris(uris)
        print(f"web: {page_url} -> {len(uris)} playable / {len(items)} found")
        return uris[:max_results] if max_results else uris

    def add_podcast_from_channel(self,box,uri, max_results, latest_only=False):
        feedurl = uri.split("+")[1]
        #parsing url ?
        par = parse.parse_qs(parse.urlparse(feedurl).query)
        print(f"par : {par} and uri : {uri}")
        # '?max_results=N' on the feed is a CEILING combined with the share the box
        # allocated — it used to REPLACE it, which let one feed ignore the budget
        # entirely (and silently defeated meta_fill's equal split in auto mode).
        if 'max_results' in par : max_results_pod = min(int(par['max_results'][0]), max_results)
        else : max_results_pod = max_results
        #volume=parse.parse_qs(parse.urlparse(feedurl).query)['volume'][0]

        shows = self.get_unread_podcasts(uri, 0, max_results_pod, latest_only=latest_only)
        #print(f'Shows : {shows}')
        #print(f'max_results_pod : {max_results_pod}')
        #self.add_tracks(box, shows, max_results_pod)
        return shows

    # A parsed feed is kept this long. Long enough for one fill to read each feed
    # once — the prefetch in tracklistappend_box, then the dispatch — short enough
    # that a new episode is seen on the next activation.
    _FEED_TTL = 120

    def _feed_items(self, url):
        """The items of one feed, fetched and parsed, memoised _FEED_TTL seconds.
        Failures raise and are not cached: a timeout is an accident of the minute.

        Every fetch shares ONE SSLContext. Building one loads the whole CA store,
        which costs 0.64s on the Raspberry Pi 3B (OpenSSL 3.0) — urllib builds a
        fresh one per request, so a box of 23 feeds spent ~15s on that alone."""
        key = (url, self.option_sort)
        cache = self.__dict__.setdefault('_feed_cache', {})
        hit = cache.get(key)
        if hit and time.time() - hit[0] < self._FEED_TTL:
            return hit[1]
        opener = self.__dict__.get('_feed_opener')
        if opener is None:
            import ssl
            from urllib.request import HTTPSHandler, build_opener
            opener = build_opener(HTTPSHandler(context=ssl.create_default_context()))
            # Same User-Agent as mopidy-podcast's own opener.
            opener.addheaders = Extension.get_url_opener({"proxy": {}}).addheaders
            self._feed_opener = opener
        f = opener.open(url, timeout=10)
        with contextlib.closing(f) as source:
            feed = feeds.parse(source)
        items = list(feed.items(self.option_sort))
        cache[key] = (time.time(), items)
        return items

    def prefetch_feeds(self, urls):
        """Fetch several feeds at once into the _feed_items memo. Each costs about
        1.4s on the Pi, nearly all of it TLS, so 23 feeds read one after the other
        took ~35s before the first episode was queued. Errors are left for the
        sequential read to report, feed by feed, as before."""
        urls = list(dict.fromkeys(urls))
        if len(urls) < 2:
            return
        import concurrent.futures as _cf
        def _one(u):
            try:
                self._feed_items(u)
            except Exception:
                pass
        try:
            with _cf.ThreadPoolExecutor(max_workers=min(8, len(urls))) as ex:
                list(ex.map(_one, urls))
        except Exception as e:
            print(f"feed prefetch pool: {e}")

    def get_podcast_from_url(self, url):
        try:
            shows = list(self._feed_items(url))
            # Keep the first max_results episodes
            del shows[self.max_results :]
            return shows
        except (url_error.HTTPError, url_error.URLError) as e:
            print(f"Podcast feed unavailable ({url}): {e}")
            return []
        except Exception as e:
            # Read timeout ('The read operation timed out'), malformed feed, etc. Skip THIS
            # feed instead of letting it bubble up to box_action, which would swallow it and
            # drop the whole podcast/info half of a cascade (intermittent 'no podcasts').
            print(f"Podcast feed skipped ({url}): {e}")
            return []

    def get_unread_podcasts(self, data, last_track_played, max_results=15, latest_only=False):
        uris = []
        feedurl = data.split("+")[1]

        shows = self.get_podcast_from_url(feedurl)
        if latest_only:
            # Feeds are read newest first (option_sort 'desc').
            shows = [i for i in shows if "app_rf_promotion" not in i.uri][:1]
        done = self.dbHandler.episodes_done([i.uri for i in shows])
        # Filter first, cut after. The feed used to be cut to max_results BEFORE the
        # read episodes were dropped, so a feed whose share is 1 gave nothing as
        # soon as its latest episode had been heard, however many unread ones
        # stood behind it — and in a box of 25 feeds every share is about 1.
        for item in shows:
            if max_results and len(uris) >= max_results:
                break
            if episodeid.item_key(item.uri) in done:
                continue   # finished or rejected, in this feed or another
            stat_pod = self.dbHandler.get_stat_by_uri(item.uri)
            if (stat_pod):
                #An explicit dislike drops the episode before any other rule
                if stat_pod.disliked: continue
                #Keep podcasts when
                #This is a podcast, never finished (read_count_end == 0), last listen < 0.9, not a promo
                if (stat_pod.option_type == "podcast" and not stat_pod.read_count_end > 0 and stat_pod.read_end < 0.9 and "app_rf_promotion" not in item.uri): uris.append(item.uri)
                #This is an info and podcast and read_end proportion < 0.9 and not a promotion podcast
                elif (not stat_pod.read_count_end > 0 and "app_rf_promotion" not in item.uri): uris.append(item.uri)
            elif ("app_rf_promotion" not in item.uri): uris.append(item.uri)
        #print(f"Show {shows}")
        #print(f"Unread Show {unread_shows}")
        return uris

    def _unread_spoken_uris(self, uris):
        """Keep only episodes not already finished/abandoned, and never promos.
        Extracted from get_unread_podcasts so RSS podcasts and Radio France
        OpenAPI episodes (plain https mp3, no 'podcast+' marker) share one rule."""
        out = []
        done = self.dbHandler.episodes_done(uris)
        for uri in uris or []:
            if not uri or "app_rf_promotion" in uri or episodeid.item_key(uri) in done:
                continue
            stat = self.dbHandler.get_stat_by_uri(uri)
            if stat is None:
                out.append(uri)
            # An explicitly rejected episode is done with, whatever its progress.
            elif stat.disliked:
                continue
            elif not stat.read_count_end > 0 and (stat.read_end or 0) < 0.9:
                out.append(uri)
        return out

    # ── Radio France (OpenAPI) ────────────────────────────────────────────────

    def rf_enabled(self):
        return bool(self._rf_api_key)

    def rf_stations(self):
        """Stations scanned by 'rf:sujet:' when the line names none. Spoken
        content lives on Culture/Inter; overridable in o2m.conf."""
        raw = (self.configO2M.get('radiofrance_stations', '') or '').strip()
        if raw:
            picked = [rf.STATIONS.get(x.strip().lower().replace(' ', ''), x.strip().upper())
                      for x in raw.split(',') if x.strip()]
            if picked:
                return picked
        return list(rf.DEFAULT_STATIONS)

    def search_rf_shows(self, query, limit=15, offset=0):
        """RF show catalogue keyword search. DB-only: the OpenAPI has no keyword
        search over shows, the catalogue is indexed by warmup_rf_shows."""
        return self.dbHandler.search_rf_shows(query, limit=limit, offset=offset)

    def rf_resolve_url(self, url):
        """A pasted radiofrance.fr URL -> {'show': <channel row>, 'episodes': [...]}.
        Show pages resolve directly; an EPISODE page resolves its parent show
        (showByUrl answers 'Not a show' for one) and pins that episode first."""
        if not self.rf_enabled():
            return None
        info = rf.parse_rf_url(url)
        if not info:
            return None
        show = rf.show_by_url(self._rf_api_key, info['show_url'])
        episodes = rf.episodes_of_show(self._rf_api_key, info['show_url'], first=20)
        if info.get('kind') == 'episode' and (info.get('episode_slug') or info.get('episode_id')):
            slug, eid = info.get('episode_slug') or '', info.get('episode_id') or ''
            def _is_target(e):
                page = e.get('page_url') or ''
                return (slug and slug in page) or (eid and eid in page)
            episodes.sort(key=lambda e: 0 if _is_target(e) else 1)
        if not show and not episodes:
            return None
        return {'show': show, 'episodes': episodes}

    def rf_show_episodes(self, show_url, max_results=15):
        """Latest unheard episodes of an RF show — the RSS-less equivalent of
        add_podcast_from_channel (RF's Show.podcast{rss} faults server-side)."""
        if not show_url:
            return []
        cached = self.dbHandler.get_episodes_by_channel(show_url, limit=max(max_results * 3, 30))
        ready = self._unread_spoken_uris(cached)[:max_results]
        if ready or self._podcast_cache_fresh():
            return ready
        if self.rf_enabled():
            eps = self._rf_convert(
                rf.episodes_of_show(self._rf_api_key, show_url, first=max(max_results * 2, 20)))
            for e in eps:
                self._remember_rf_published(e)
            ready = self._unread_spoken_uris([e['uri'] for e in eps])[:max_results]
            if ready:
                return ready
        # The API can list a show and carry no audio for any of it (Recto-Verso:
        # every diffusion has podcastEpisode null) while its feed holds them all.
        feed = self._rf_feed_for_show(show_url)
        return self.add_podcast_from_channel(None, 'podcast+' + feed, max_results) if feed else []

    def _remember_rf_published(self, episode):
        """Stash an RF episode's publication date. Their URIs are plain mp3 links,
        so mopidy resolves no metadata for them — the API is the only source.
        published_date is a unix timestamp; normalise it to the 'YYYY-MM-DD' the
        feed-based path already stores."""
        try:
            raw = episode.get('published')
            if not raw:
                return
            day = datetime.datetime.utcfromtimestamp(int(raw)).strftime('%Y-%m-%d')
            self._rf_published[episode['uri']] = day
            self.dbHandler.set_track_published(episode['uri'], day)
        except Exception:
            pass

    def rf_taxonomy_ids(self, value):
        """Keyword or raw taxonomy id -> filters for diffusions(), bucketed by the
        theme's DEPTH in its path: diffusions takes themes / subthemes /
        subsubthemes as separate arguments, and a depth-2 theme such as
        'arts-divertissements/cinema' matches nothing when passed as `themes`.
        Tags have no hierarchy and always go to `tags`."""
        hits = self.dbHandler.find_rf_taxonomy(value)
        buckets = {'themes': [], 'subthemes': [], 'subsubthemes': [], 'tags': []}
        # ONE id only. diffusions() INTERSECTS the ids it is given (verified:
        # Climat alone 7 episodes, Géopolitique alone 4, both together 0), so
        # passing every fuzzy match for a keyword would reliably return nothing.
        # find_rf_taxonomy already ranks exact before partial and THEME before TAG,
        # so the first hit is the best match.
        for h in hits[:1]:
            if (h.get('kind') or '') == 'TAG':
                buckets['tags'].append(h['id'])
                continue
            depth = (h.get('path') or '').count('/') + 1 if h.get('path') else 1
            key = 'themes' if depth <= 1 else ('subthemes' if depth == 2 else 'subsubthemes')
            buckets[key].append(h['id'])
        return buckets

    def rf_subject_episodes(self, keyword, max_results=15, stations=None):
        """Dynamic subject box: what the stations published on a theme/tag over
        the API's 7-day window, merged and de-duplicated."""
        if not self.rf_enabled() or not keyword:
            return []
        f = self.rf_taxonomy_ids(keyword)
        if not any(f.values()):
            print(f"rf:sujet: no Radio France subject matches {keyword!r}")
            return []
        # Cache first: the warmup keeps these episodes fresh, and reading them
        # locally is what makes activation instant AND repeatable — querying live
        # meant losing a few subjects to timeouts on every cold fill.
        cached = self.dbHandler.get_episodes_by_taxonomy(
            [i for v in f.values() for i in v], limit=max(max_results * 3, 30))
        ready = self._unread_spoken_uris(cached)[:max_results]
        if ready or self._podcast_cache_fresh():
            return ready
        import concurrent.futures as _cf
        targets = list(stations or self.rf_stations())
        def _one(station):
            try:
                return rf.diffusions(self._rf_api_key, station,
                                     themes=f['themes'], tags=f['tags'],
                                     subthemes=f['subthemes'], subsubthemes=f['subsubthemes'],
                                     days=rf.MAX_WINDOW_DAYS, first=50)
            except Exception as e:
                print(f"rf:sujet {keyword!r} on {station}: {e}")
                return []
        # One request per station, run together: they are independent and IO-bound.
        if len(targets) > 1:
            with _cf.ThreadPoolExecutor(max_workers=len(targets)) as ex:
                results = list(ex.map(_one, targets))
        else:
            results = [_one(t) for t in targets]
        seen, uris = set(), []
        for batch in results:
            for ep in self._rf_convert(batch):
                if ep['uri'] not in seen:
                    seen.add(ep['uri'])
                    uris.append(ep['uri'])
                    self._remember_rf_published(ep)
        return self._unread_spoken_uris(uris)[:max_results]

    # ── Podcast catalogue warmup ──────────────────────────────────────────
    # Box activation used to query Radio France live, once per subject per
    # station. That made it slow AND unstable: on a cold cache a burst of ~28
    # requests routinely lost several to timeouts, so the same box yielded
    # anywhere from 7 to 30 episodes. The catalogue is refreshed in the
    # background instead, and filling reads the DB.

    def _boxes_podcast_sources(self):
        """What the boxes actually reference: RSS feeds, RF shows, RF subjects.
        Scoped to referenced sources on purpose — the point is to preload what
        this install listens to, not to mirror Radio France."""
        feeds, shows, subjects = set(), set(), set()
        for b in Box.select():
            for raw in (b.data or '').splitlines():
                line = bdir.split_condition(raw)[1]   # see the note above: when ≠ whether
                if not line or line.startswith('#'):
                    continue
                if line.startswith('podcast+'):
                    feeds.add(re.sub(r'[?&]max_results=\d+', '', line.split('+', 1)[1]).strip())
                elif line.startswith('rf:show:'):
                    shows.add(line[len('rf:show:'):].strip())
                elif line.startswith(('rf:sujet:', 'rf:subject:')):
                    subjects.add(line.split(':', 2)[2].partition('@')[0].strip())
        return feeds, shows, subjects

    def warmup_podcast_catalogue(self, purge_days=365):
        """Refresh the episodes of every referenced source. Never raises."""
        self._rf_feed_keys = {}   # re-read each feed once per run, not stale ones
        feeds, shows, subjects = self._boxes_podcast_sources()
        try:
            self.sync_box_channels()
        except Exception as e:
            print(f"warmup_podcast_catalogue(sync_box_channels): {e}")
        total = 0
        for feed in feeds:
            try:
                title, image = self._feed_head(feed)
                self.dbHandler.upsert_podcast_channel(
                    feed, 'rss', title=title, url=feed, image_url=image)
                total += self._warm_feed(feed, feed)
            except Exception as e:
                print(f"warmup_podcast_catalogue(feed {feed}): {e}")
        for url in shows:
            try:
                eps = (self._rf_convert(rf.episodes_of_show(self._rf_api_key, url, first=40))
                       if self.rf_enabled() else [])
                if eps:
                    feed = self._rf_feed_for_show(url)
                    self.dbHandler.upsert_podcast_channel(
                        url, 'rf', title=eps[0].get('show_title', ''), url=url,
                        feed_url=feed, image_url=self._feed_head(feed)[1] if feed else '')
                    self.dbHandler.upsert_episodes(eps, channel_id=url, dedup=True)
                    total += len(eps)
                else:
                    # No playable episode from the API (or no key): the show's
                    # feed, filed under the SHOW so rf_show_episodes finds it.
                    feed = self._rf_feed_for_show(url)
                    if feed:
                        total += self._warm_feed(feed, url)
            except Exception as e:
                print(f"warmup_podcast_catalogue(show {url}): {e}")
        if self.rf_enabled():
            for subject in subjects:
                try:
                    total += self._warm_subject(subject)
                except Exception as e:
                    print(f"warmup_podcast_catalogue(subject {subject}): {e}")
        try:
            self.dbHandler.set_cache_meta('warmup_podcasts_at', 1)
        except Exception:
            pass
        try:
            self.dbHandler.purge_old_episodes(purge_days)
        except Exception as e:
            print(f"warmup_podcast_catalogue(purge): {e}")
        print(f"warmup_podcast_catalogue: {total} episodes refreshed "
              f"({len(feeds)} feeds, {len(shows)} shows, {len(subjects)} subjects)")
        return total

    def _warm_feed(self, feed, channel_id):
        """Store a feed's episodes under channel_id; returns how many."""
        items = self.get_podcast_from_url(feed)
        # mopidy's Refs give a uri and a title but no date, and the date is
        # both what the Details panel shows and what makes an episode
        # identifiable across sources — so read it from the feed itself.
        dates = self._feed_pubdates(feed)
        eps = []
        for it in items:
            guid = (it.uri or '').split('#', 1)[-1]
            day, ekey = dates.get(guid, ('', ''))
            eps.append({'uri': it.uri, 'name': getattr(it, 'name', ''),
                        'day': day, 'key': ekey})
        return self.dbHandler.upsert_episodes(eps, channel_id=channel_id,
                                              option_type=self._spoken_type_for_uri(feed))

    def _podcast_cache_fresh(self, hours=6):
        """True while the catalogue warmup is recent enough to be believed —
        INCLUDING when it holds nothing for a subject. Without this the fill
        cannot tell 'not cached yet' from 'cached, and there is genuinely
        nothing this week', and re-queries the API for every empty subject —
        which is most of them, and exactly what made activation slow."""
        try:
            _v, at = self.dbHandler.get_cache_meta('warmup_podcasts_at')
            if not at:
                return False
            if isinstance(at, (int, float)):
                at = datetime.datetime.utcfromtimestamp(at)
            return (datetime.datetime.utcnow() - at).total_seconds() < hours * 3600
        except Exception:
            return False

    def _feed_title(self, feed_url):
        """The feed's own <title> — what the Details panel shows as the channel."""
        return self._feed_head(feed_url)[0]

    def _feed_head(self, feed_url):
        """(title, picture) of a feed, from its channel header: the picture is
        <itunes:image href>, else <image><url>. What the Channels shelf shows as
        the tile's cover. ('', '') when the feed cannot be read."""
        try:
            import urllib.request as _u, html as _h
            raw = _u.urlopen(_u.Request(feed_url, headers={'User-Agent': 'o2m/1.0'}),
                             timeout=15).read(200000).decode('utf-8', 'ignore')
            head = raw.split('<item', 1)[0]
            m = re.search(r'<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>', head, re.S)
            i = (re.search(r'<itunes:image[^>]*href=["\']([^"\']+)', head)
                 or re.search(r'<image>.*?<url>(?:<!\[CDATA\[)?\s*([^<\]\s]+)', head, re.S))
            return ((m.group(1).strip() if m else '')[:255],
                    _h.unescape(i.group(1).strip()) if i else '')
        except Exception:
            return '', ''

    def _feed_index(self, feed_url):
        """Parse a feed once into what the catalogue needs:
          guid -> (day, page_key)   and   page_key -> guid
        mopidy exposes neither the date nor the <link> from a browse Ref, and the
        <link> carries Radio France's episode id — the only exact join between a
        feed item and the same episode served by the API."""
        by_guid, by_key = {}, {}
        try:
            import email.utils, urllib.request as _u
            raw = _u.urlopen(_u.Request(feed_url, headers={'User-Agent': 'o2m/1.0'}),
                             timeout=15).read().decode('utf-8', 'ignore')
            for item in re.findall(r'<item>(.*?)</item>', raw, re.S):
                g = re.search(r'<guid[^>]*>([^<]+)</guid>', item)
                d = re.search(r'<pubDate>([^<]+)</pubDate>', item)
                lk = re.search(r'<link>([^<]+)</link>', item)
                if not g:
                    continue
                guid = g.group(1).strip()
                day = ''
                if d:
                    try:
                        day = email.utils.parsedate_to_datetime(
                            d.group(1).strip()).strftime('%Y-%m-%d')
                    except Exception:
                        day = ''
                pkey = rf.episode_key(lk.group(1) if lk else '')
                by_guid[guid] = (day, pkey)
                if pkey:
                    by_key[pkey] = guid
        except Exception as e:
            print(f"_feed_index({feed_url}): {e}")
        return by_guid, by_key

    def _feed_pubdates(self, feed_url):
        return self._feed_index(feed_url)[0]

    def _rf_feed_for_show(self, show_url):
        """Cached feed of a show; discovered from its page the first time."""
        if not show_url:
            return ''
        feed = self.dbHandler.get_channel_feed(show_url)
        if feed:
            return feed
        feed = rf.discover_feed(show_url)
        if feed:
            self.dbHandler.upsert_podcast_channel(show_url, 'rf', url=show_url, feed_url=feed)
        return feed

    def _rf_as_podcast_uri(self, ep):
        """A Radio France episode expressed the way every other podcast is:
        'podcast+<feed>#<guid>'.

        Both sources describe the same broadcast but ship different audio files
        (their ITEMA ids differ), so they used to produce two unrelated Track
        rows for one episode — split history, and a pile of special cases for the
        bare mp3 form. They do agree on the episode PAGE, whose id joins them
        exactly. Returns '' when the show has no discoverable feed or the episode
        is not in it yet (just published): the mp3 url is then kept as a fallback.
        """
        try:
            key = ep.get('key')
            show = ep.get('show_url')
            if not key or not show:
                return ''
            feed = self._rf_feed_for_show(show)
            if not feed:
                return ''
            cache = getattr(self, '_rf_feed_keys', None)
            if cache is None:
                cache = self._rf_feed_keys = {}
            if feed not in cache:
                cache[feed] = self._feed_index(feed)[1]
            guid = cache[feed].get(str(key))
            return f"podcast+{feed}#{guid}" if guid else ''
        except Exception as e:
            print(f"_rf_as_podcast_uri: {e}")
            return ''

    def _rf_convert(self, episodes):
        """Swap in the podcast+ form wherever it exists. Idempotent."""
        for ep in episodes or []:
            if not ep or not (ep.get('uri') or '').startswith('http'):
                continue
            alt = self._rf_as_podcast_uri(ep)
            if alt:
                ep['uri'] = alt
        return episodes

    def _warm_subject(self, subject):
        """Cache one subject's recent episodes, with their show and their subjects
        — the pivot is what lets the fill answer 'rf:sujet:' from the DB."""
        f = self.rf_taxonomy_ids(subject)
        if not any(f.values()):
            return 0
        n = 0
        for station in self.rf_stations():
            for ep in self._rf_convert(rf.diffusions(
                    self._rf_api_key, station,
                    themes=f['themes'], tags=f['tags'],
                    subthemes=f['subthemes'], subsubthemes=f['subsubthemes'],
                    days=rf.MAX_WINDOW_DAYS, first=50)):
                cid = ep.get('show_url') or ''
                if cid:
                    self.dbHandler.upsert_podcast_channel(
                        cid, 'rf', title=ep.get('show_title', ''), url=cid, station=station)
                self.dbHandler.upsert_episodes([ep], channel_id=cid or None, dedup=True)
                n += 1
        return n

    _RF_WARMUP_TTL = {'rf_shows': 7, 'rf_taxonomies': 30}   # days

    def _rf_should_warmup(self, entity_type):
        """TTL gate on CacheMeta. Deliberately simpler than
        SpotifyHandler.should_warmup: there is no reference total to compare a
        third-party catalogue against."""
        try:
            _v, updated_at = self.dbHandler.get_cache_meta(f'warmup_{entity_type}_at')
            if not updated_at:
                return True
            if isinstance(updated_at, (int, float)):
                updated_at = datetime.datetime.utcfromtimestamp(updated_at)
            return (datetime.datetime.utcnow() - updated_at).days >= self._RF_WARMUP_TTL.get(entity_type, 7)
        except Exception:
            return True

    def warmup_rf_shows(self, stations=None, max_pages=30):
        """Index the RF show catalogue station by station, 100/page (server cap),
        following the edge cursor — `shows` exposes no pageInfo, so a short page
        means the end."""
        total = 0
        for station in (stations or self.rf_stations()):
            after, pages = None, 0
            while pages < max_pages:
                rows, cursor = rf.list_shows(self._rf_api_key, station, first=rf.MAX_PAGE, after=after)
                if not rows:
                    break
                total += self.dbHandler.upsert_rf_shows(rows)
                pages += 1
                if not cursor:
                    break
                after = cursor
                time.sleep(0.25)
        print(f"warmup_rf_shows: {total} shows indexed")
        return total

    def warmup_rf_taxonomies(self, max_pages=12):
        """Index themes then tags — the vocabulary behind 'rf:sujet:'."""
        total = 0
        for kind in ('THEME', 'TAG'):
            after, pages = None, 0
            while pages < max_pages:
                rows, cursor = rf.list_taxonomies(self._rf_api_key, kinds=(kind,),
                                                  first=rf.MAX_PAGE, after=after)
                if not rows:
                    break
                total += self.dbHandler.upsert_rf_taxonomies(rows)
                pages += 1
                if not cursor:
                    break
                after = cursor
                time.sleep(0.25)
        print(f"warmup_rf_taxonomies: {total} subjects indexed")
        return total

    def warmup_radiofrance(self, force=False):
        """Refresh the RF catalogue caches. Never raises: Radio France being
        down must not take the rest of the warmup with it."""
        if not self.rf_enabled():
            print("warmup_radiofrance: no radiofrance_api_key, skipping")
            return
        for entity_type, method in (('rf_taxonomies', self.warmup_rf_taxonomies),
                                    ('rf_shows', self.warmup_rf_shows)):
            try:
                if force or self._rf_should_warmup(entity_type):
                    method()
                    self.dbHandler.set_cache_meta(f'warmup_{entity_type}_at', 1)
            except Exception as e:
                print(f"warmup_radiofrance({entity_type}) error: {e}")

    def get_unfinished_podcasts(self, max_results=15):
        uris = []
        self.dbHandler.get_unfinished_pattern("")
        #shows = self.get_podcast_from_url(self.uri)
        '''for item in shows:
            if self.dbHandler.get_end_stat(item.uri) == 0:
                uris.append(item.uri)'''
        return uris

#MOPIDY LIVE CONTROL
    def reload_active_boxes(self):
        """Rebuild the tracklist by re-running box_action on EVERY active box.
        In discover mode a single call rebuilds from all active boxes at once;
        otherwise each box is refilled in turn. Used by starting_mode(start=True);
        a live mood change (apply_mood_settings) rebuilds the music boxes only.
        Locked (reentrant): `self._reload_seen` is shared instance state reset to
        None in a finally at the end of the method — two overlapping calls (e.g.
        two /api/mood POSTs firing close together, both reaching
        apply_mood_settings) raced on it: one call's finally could null it out
        while the other was still mid-loop, crashing with 'argument of type
        NoneType is not iterable'. The lock serializes the whole method, matching
        the pattern already used for box_action/meta_fill/meta_remove."""
        with self._box_ops_lock():
            if not self.activeboxs:
                return
            if ("discover" in self.configO2M and self.configO2M["discover"] == "true"):
                self.box_action(self.activeboxs[0])
            else:
                # Dedup active boxes by uid (cascade `box:` includes can append duplicates).
                seen_uids = set()
                unique = []
                for b in list(self.activeboxs):
                    if b.uid not in seen_uids:
                        seen_uids.add(b.uid)
                        unique.append(b)
                self.activeboxs = unique
                # Boxes included by a cascade (box:<uid>) are loaded by their parent — don't also
                # reload them directly (that double-loaded them → 120 instead of 60).
                included = set()
                for b in unique:
                    for line in (b.data or '').split('\n'):
                        line = line.strip()
                        if line.startswith('box:'):
                            included.add(line.split(':', 1)[1].strip())
                # Reset the NFC "same tag = next song" guard so every box actually reloads, and
                # track boxes loaded this cycle so a cascade child isn't loaded twice.
                self.last_box_uid = None
                self._reload_seen = set()
                try:
                    for b in unique:
                        if b.uid in included or b.uid in self._reload_seen:
                            continue  # loaded via its parent's cascade
                        self._reload_seen.add(b.uid)
                        try:
                            self.box_action(b)
                        except Exception as e:
                            print(f"reload_active_boxes error: {e}")
                finally:
                    self._reload_seen = None

    def check_active_boxes_health(self):
        """Transitional watchdog (2026-07-20 incident): o2m's `activeboxs` lives in
        process memory and survives a mopidy restart, but mopidy's tracklist does
        not (no persisted state) — so an independent mopidy restart leaves boxes
        marked active in the UI with an empty tracklist and no playback, looking
        stuck. If active boxes exist but the tracklist is empty, auto-refill by
        replaying reload_active_boxes(). The cooldown only gates the REFILL
        attempt (15s) — the cheap emptiness check itself always runs, so a
        healthy poll never suppresses the next, actually-empty one."""
        # mopidy_box is bookkeeping, not something put down: it has nothing to
        # reload, and alone it made this fire every 20 s for ever after ALL off.
        if not any(b.uid != 'mopidy_box' for b in self.activeboxs):
            return
        # A fill in progress is an empty tracklist with an active box by
        # definition: its first box is in activeboxs before its first track lands.
        # Reloading then would queue behind it and add the same boxes twice.
        if self.is_filling():
            return
        try:
            length = self.mopidyHandler.tracklist.get_length()
        except Exception:
            return
        if length:
            self._health_empty = None
            return
        now = time.time()
        if now - self._health_check_last < 15:
            return   # a refill was already attempted recently; don't hammer mopidy
        # Boxes that a refill left empty have nothing to play (a bulletin already
        # heard): asked again after 10 min, not at every poll.
        uids = frozenset(b.uid for b in self.activeboxs)
        if self._health_empty == uids and now - self._health_check_last < 600:
            return
        self._health_check_last = now
        print(f"check_active_boxes_health: {len(self.activeboxs)} active box(es) but empty "
              f"tracklist (mopidy restarted independently?) — auto-refilling")
        try:
            with self.filling():
                self.reload_active_boxes()
            if not self.mopidyHandler.tracklist.get_length():
                self._health_empty = uids
        except Exception as e:
            print(f"check_active_boxes_health: reload error: {e}")

    def _mark_interrupted(self):
        """Flag the current track as stopped by o2m (see _interrupted_tlids)."""
        try:
            if self.mopidyHandler.playback.get_state() != 'stopped':
                tlid = self.mopidyHandler.playback.get_current_tlid()
                if tlid is not None:
                    self._interrupted_tlids.add(tlid)
        except Exception as e:
            print(f"_mark_interrupted: {e}")

    def consume_interrupted(self, tlid):
        """Whether this tlid's 'ended' event comes from an o2m interruption (once)."""
        if tlid in self._interrupted_tlids:
            self._interrupted_tlids.discard(tlid)
            return True
        return False

    def starting_mode(self,clear=False,start=False,uid=None):
        #Cleaning 
        if clear == True:
            print("Clearing tracklist and active boxs")
            self._mark_interrupted()
            self.mopidyHandler.playback.stop()
            self.mopidyHandler.tracklist.clear()
            self._track_info.clear()

        # Default volume setting at beginning (or in main ?)
        self.mopidyHandler.tracklist.set_random(False)
        self.mopidyHandler.mixer.set_mute(False)
        self.mopidyHandler.mixer.set_volume(self.default_volume)

        #Restart with active boxs if actived
        if start == True:
            self.reload_active_boxes()
            if uid != None:
                box = self.dbHandler.get_box_by_uid(uid)
                if box != None:
                    self.activeboxs.append(box)
                    self.box_action(box)

    # Launch next song
    def launch_next(self):
        self.mopidyHandler.playback.next()
        self.mopidyHandler.playback.play()

    def drop_track_from_tracklist(self, uri):
        """Remove every entry of *uri* from the running tracklist, skipping to the
        next track first when it is the one playing.

        This is what makes a dislike an ACT rather than a preference filed for
        later: the selection will not serve it again, but the copy already queued
        would still play tonight, which is exactly the thing the gesture is asking
        to stop. Matching is done on the CANONICAL uri (get_spotify_uri): Mopidy
        holds a downloaded Spotify track under its file path and an 'web:' item
        under a signed CDN url, so comparing raw uris would silently match nothing
        for the two kinds of content most likely to be disliked."""
        try:
            tl = self.mopidyHandler.tracklist.get_tl_tracks() or []
        except Exception as e:
            print(f"drop_track_from_tracklist: {e}")
            return {'removed': 0, 'skipped': False}
        key = episodeid.item_key(uri)   # the same episode queued from another feed goes too
        doomed = [t for t in tl for c in [self.get_spotify_uri(t.track.uri)]
                  if c == uri or (key and episodeid.item_key(c) == key)]
        if not doomed:
            return {'removed': 0, 'skipped': False}
        skipped = False
        try:
            cur = self.mopidyHandler.playback.get_current_tl_track()
            if cur is not None and any(t.tlid == cur.tlid for t in doomed):
                self.launch_next()
                skipped = True
        except Exception as e:
            print(f"drop_track_from_tracklist skip: {e}")
        try:
            self.mopidyHandler.tracklist.remove({'tlid': [t.tlid for t in doomed]})
        except Exception as e:
            print(f"drop_track_from_tracklist remove: {e}")
            return {'removed': 0, 'skipped': skipped}
        return {'removed': len(doomed), 'skipped': skipped}

    def _upcoming_uris(self):
        """Canonical uris of the track playing and of everything after it."""
        try:
            tl = self.mopidyHandler.tracklist.get_tl_tracks() or []
            idx = self.mopidyHandler.tracklist.index()
            return [self.get_spotify_uri(t.track.uri) for t in tl[idx or 0:]]
        except Exception as e:
            print(f"_upcoming_uris: {e}")
            return []

    def drop_heard_elsewhere(self):
        """Take out of the queue the spoken items finished (or rejected) SINCE they
        were queued. The unread filters only run at fill time, and the database is
        shared: an episode heard on another instance, on a phone offline or through
        another feed stayed queued here for hours.

        Run at each track start, on what comes AFTER it: the item playing is never
        touched, so a row played by hand plays, heard or not. Only what a fill
        queued counts (`queued_at`), and only a listen later than that — an episode
        a box names on purpose, finished long ago, keeps its place."""
        if self.is_filling() or not self._box_lock.acquire(timeout=1):
            return 0                                # the next track start will do it
        try:
            idx = self.mopidyHandler.tracklist.index()
            if idx is None:
                return 0
            queued = {}
            for t in (self.mopidyHandler.tracklist.get_tl_tracks() or [])[idx + 1:]:
                since = (self._track_info.get(t.tlid) or {}).get('queued_at')
                uri = self.get_spotify_uri(t.track.uri)
                if since and episodeid.item_key(uri):
                    queued[t.tlid] = (uri, since)
            done = self.dbHandler.episodes_done([u for u, _ in queued.values()])
            doomed = [tlid for tlid, (u, since) in queued.items()
                      if (done.get(episodeid.item_key(u)) or since) > since]
            if doomed:
                self.mopidyHandler.tracklist.remove({'tlid': doomed})
                for tlid in doomed:
                    self._track_info.pop(tlid, None)
                print(f"queue: {len(doomed)} spoken item(s) heard since they were queued, removed")
            return len(doomed)
        except Exception as e:
            print(f"drop_heard_elsewhere: {e}")
            return 0
        finally:
            self._box_lock.release()

    def _shuffle_start(self, start_index):
        """A shuffle never reaches the track playing or anything before it.

        Callers compute the slice from an index read BEFORE their adds, and a fill
        can take tens of seconds: if the track ends meanwhile, the next one plays
        from inside the slice, and reordering it moved it — say from 9 to 40 —
        so playback carried on from 41 and the 31 tracks put before it were never
        heard (o2m_1, 2026-10-20, an ALL filled across a track change)."""
        s = start_index if start_index is not None else 0
        try:
            cur = self.mopidyHandler.tracklist.index()
        except Exception:
            cur = None
        return max(s, cur + 1) if cur is not None else s

    # Shuffling the tracklist
    def shuffle_tracklist(self, start_index, stop_index):
        try:
            s = self._shuffle_start(start_index)
            if stop_index is None or stop_index - s > 1:
                self.mopidyHandler.tracklist.shuffle(s, stop_index)
        except:
            print(f"error")

    def smart_shuffle_tracklist(self, start_index, stop_index):
        """Default ordering: popularity-weighted reorder of the tracklist slice
        [start,stop). Temperature follows discover_level — low DL surfaces popular
        tracks first, DL=10 → uniform (identical to a plain random shuffle). Before
        the first popularity recompute (all scores NULL) weights are uniform, so
        behaviour matches the previous shuffle. Any failure falls back to it."""
        try:
            s = self._shuffle_start(start_index)
            tl = self.mopidyHandler.tracklist.get_tl_tracks()
            slice_tl = tl[s:stop_index]
            if len(slice_tl) <= 1:
                return
            self._apply_tl_order(s, slice_tl, self._smart_order(slice_tl), 'smart_shuffle')
        except Exception as e:
            print(f"smart_shuffle error: {e}; falling back to plain shuffle")
            self.shuffle_tracklist(start_index, stop_index)

    def _smart_order(self, slice_tl):
        """The popularity-weighted order of `slice_tl` (tlids), computed in
        memory: smart_shuffle_tracklist applies it, interleave_tracklist folds it
        into its own pass so a fill's end costs one reorder, not two."""
        uris = [t.track.uri for t in slice_tl]
        pop = {}
        try:
            for r in (Track.select(Track.uri, Track.popularity)
                          .where(Track.uri << uris).namedtuples()):
                if r.popularity is not None:
                    pop[r.uri] = r.popularity
        except Exception as e:
            print(f"smart_shuffle lookup error: {e}")
        # Temperature: DL=0 → k=2 (favor popular), DL=5 → 1, DL=10 → 0 (uniform)
        k = max(0.0, (10 - self.discover_level) / 5.0)
        # Efraimidis-Spirakis weighted order over tl_tracks (NULL → neutral 0.5)
        keyed = []
        for t in slice_tl:
            w = pop.get(t.track.uri, 0.5) ** k
            if w <= 0:
                w = 1e-9
            keyed.append((random.random() ** (1.0 / w), t.tlid))
        keyed.sort(reverse=True)
        return [tlid for _, tlid in keyed]

    def _apply_tl_order(self, s, slice_tl, ordered, who):
        """Reorder the tracklist slice starting at `s` to `ordered` (tlids), with
        selection-style moves mirrored locally."""
        cur = [t.tlid for t in slice_tl]
        for p, desired in enumerate(ordered):
            c = cur.index(desired, p)
            if c != p:
                # The moves take a while: if playback has stepped into the
                # slice since, stop here rather than move the track playing.
                now = self.mopidyHandler.tracklist.index()
                if now is not None and now >= s:
                    print(f"{who}: playback reached the slice, stopped after {p} moves")
                    return
                self.mopidyHandler.tracklist.move(s + c, s + c + 1, s + p)
                cur.insert(p, cur.pop(c))

    def interleave_tracklist(self, shuffle_first=False):
        """Alternate the types of what is queued after the track playing — music,
        podcast, info, radio — by the category of the box each entry belongs to
        (selection.interleave). The fills shuffle by popularity, which knows
        nothing of types: spoken items carry no score and drew together, six or
        seven in a row at the head of an ALL. A news item standing next keeps its
        place: it was put there on purpose (add_tracks)."""
        try:
            s = self._shuffle_start(0)
            tl = self.mopidyHandler.tracklist.get_tl_tracks()
            slice_tl = tl[s:]
            if len(slice_tl) <= 2:
                if shuffle_first:
                    self.smart_shuffle_tracklist(s, None)
                return
            cat_of = {b.uid: self._live_category(b) for b in list(self.activeboxs or [])}
            def cat(t):
                info = self._track_info.get(t.tlid) or {}
                return cat_of.get(info.get('box_id')) or 'music'
            cats = [(t.tlid, cat(t)) for t in slice_tl]
            lead = []
            if cats[0][1] == 'info':
                lead, cats = [cats[0][0]], cats[1:]
            if shuffle_first:
                # The fill's owed reorder (_flush_order), folded into this pass:
                # the popularity order sets each category's own sequence, the
                # interleave then spreads the categories — one set of moves.
                by_tlid = dict(cats)
                body = [t for t in slice_tl if t.tlid in by_tlid]
                cats = [(tlid, by_tlid[tlid]) for tlid in self._smart_order(body)]
            if len({c for _, c in cats}) < 2:
                if shuffle_first:
                    self._apply_tl_order(s, slice_tl, lead + [t for t, _ in cats], 'smart_shuffle')
                return
            ordered = lead + selection.interleave(cats)
            self._apply_tl_order(s, slice_tl, ordered, 'interleave')
        except Exception as e:
            print(f"interleave_tracklist error: {e}")
 
    def lead_unfinished(self, arrived):
        """Put one unfinished item at the head of what is queued, when the boxes that
        just `arrived` include a spoken one on the smart order holding one
        (bdir.is_spoken_smart, selection.lead_move).

        The last box to arrive decides, and nothing more: a later fill reshuffles
        the queue and the lead goes with it, a podcast box put down last takes the
        head over whatever came before, and ALL has the last word on its own fills
        (all_on). A cascade arrives whole: its parent's shuffle runs after its
        children's fills, so the children count as arriving with it."""
        try:
            boxes = list(self.activeboxs or [])
            known = {b.uid: b for b in boxes + list(arrived)}
            uids = {b.uid for b in arrived}
            while True:
                kids = {u for u in known if self._box_parent.get(u) in uids} - uids
                if not kids:
                    break
                uids |= kids
            spoken = {u for u in uids if bdir.is_spoken_smart(
                getattr(known[u], 'data', ''), getattr(known[u], 'option_type', ''),
                getattr(known[u], 'option_sort', None))}
            if not spoken:
                return
            cat_of = {b.uid: self._live_category(b) for b in boxes}
            tl = self.mopidyHandler.tracklist
            s = self._shuffle_start(0)
            queued = tl.get_tl_tracks()[s:]
            entries = []
            for t in queued:
                owner = (self._track_info.get(t.tlid) or {}).get('box_id')
                # Mopidy holds a cached item under its file and a web: one under a
                # signed url: the stats are on the canonical uri.
                entries.append((self.get_spotify_uri(t.track.uri) if owner in spoken else None,
                                cat_of.get(owner) or 'music'))
            unfinished = self.dbHandler.unfinished_among(
                [u for u, _ in entries if u], self.discover_level)
            move = selection.lead_move(entries, unfinished)
            if move:
                tl.move(s + move[0], s + move[0] + 1, s + move[1])
                print(f"Unfinished first: {entries[move[0]][0]}")
        except Exception as e:
            print(f"lead_unfinished error: {e}")

    _PLAY_PENDING_S = 20

    def _play_pending_tlid(self):
        """The tlid play_or_resume asked Mopidy to start less than _PLAY_PENDING_S
        ago, while Mopidy still reports no current track — i.e. still loading."""
        req = getattr(self, '_play_requested', None)
        if not req or time.monotonic() - req[1] > self._PLAY_PENDING_S:
            return None
        return req[0]

    def play_or_resume(self):
        state = self.mopidyHandler.playback.get_state()
        print(f"play_or_resume: state={state}")
        if state not in ("stopped", "paused"):
            print(f"play_or_resume: already playing or unknown state, no action")
            return
        # Nothing loaded means nothing to resume, whatever the state says. Mopidy
        # can sit at 'paused' with no current track — its paused track was removed
        # from under it (a box deactivated, the tracklist cleared) — and resume()
        # then does nothing at all: the box fills, the page shows a tracklist, and
        # the room stays silent. Only the 'stopped' branch used to check.
        current_tl_track = self.mopidyHandler.playback.get_current_tl_track()
        if current_tl_track is None:
            current_tracks = self.mopidyHandler.tracklist.get_tl_tracks()
            print(f"play_or_resume: no current track, tracklist size={len(current_tracks)}")
            if len(current_tracks) > 0:
                tlid = current_tracks[0].tlid
                # A Spotify track takes seconds to start (15 s measured on a lossy
                # line), and until it does Mopidy reports no current track. A second
                # call meanwhile — a box fill ends with one, the deferred
                # replacements with another — used to play() the same tlid again,
                # which restarts the load it was waiting for.
                if self._play_pending_tlid() == tlid:
                    print(f"play_or_resume: tlid={tlid} already starting, no action")
                    return
                self._play_requested = (tlid, time.monotonic())
                self.mopidyHandler.playback.play(tlid=tlid)
                print(f"play_or_resume: playing tlid={tlid}")
        elif state == "paused":
            self.mopidyHandler.playback.resume()
            print(f"play_or_resume: resuming from pause")
        else:
            self.mopidyHandler.playback.play()
            print(f"play_or_resume: resuming current track")

    def apply_mood_settings(self):
        """Apply a mood / discover-level change coming from the interface.

        Only the boxes whose content DEPENDS on the mood or the discover level are
        rebuilt (bdir.depends_on_mood): the AUTO mixes, a `tag:`, a Spotify artist,
        album or playlist on the smart path. A box of fixed content — an album in
        order, a radio, a feed, a bulletin — would come back identical, and
        rebuilding it only stopped the music for nothing. It used to be all or
        nothing: one `auto:` box active and EVERY music box was emptied and
        refilled; none, and not even a tag box followed the dials.

        And the track being played is kept. The rest of a rebuilt box's tracks
        are replaced; the new ones follow it, so the change is heard from the next
        track on instead of cutting the one playing.

        - Some active box depends on the mood → those boxes are refilled with the
          new settings, everything else stays in place. Returns tracks added.
        - Music box(es) active, none of them mood-driven → no rebuild (-1); the
          new mood biases their future live recommendations.
        - Only spoken/radio boxes active → nothing to rebuild (None): the settings
          are stored for the next Music launch.
        - Nothing active → self-activate the auto box (DB 'auto:library' or a
          simulated fill).
        """
        with self._box_ops_lock():
            if not self.activeboxs:
                box = self.dbHandler.get_box_by_data_contains('auto:library')
                if box is not None:
                    self.activeboxs.append(box)
                    self.box_action(box)
                else:
                    fallback = self.dbHandler.get_box_by_option_type('new_mopidy') or Box(
                        uid='auto_sim', option_type='new_mopidy', data='auto:library', option_sort=None)
                    self.tracklistfill_auto(fallback, self.max_results, self.discover_level)
                added = self.mopidyHandler.tracklist.get_length()
                self._start_if_stopped()
                print(f"apply_mood_settings: started the auto mix, added {added} "
                      f"(e={self.mood_energy} v={self.mood_valence} dl={self.discover_level})")
                return max(0, added)

            # A cascade parent is judged on its OWN lines (a `box:` line never
            # depends on the mood) and rebuilt without its includes below: each
            # active child is in activeboxs itself and judged on its own lines.
            # It used to be left out whole, so 'Auto music' — auto:library plus
            # time-windowed includes — put down while its includes were gated
            # off had no active child and its own auto mix never followed the
            # dials (2026-11-26).
            candidates = [b for b in self.activeboxs
                          if self._box_category(getattr(b, 'data', ''), getattr(b, 'option_type', ''))
                          in ('music', 'other')]
            driven = [b for b in candidates
                      if bdir.depends_on_mood(getattr(b, 'data', ''), getattr(b, 'option_sort', None))]
            if not driven:
                if not candidates:
                    print("apply_mood_settings: only spoken/radio boxes active → nothing to rebuild")
                    return None
                print("apply_mood_settings: no active box depends on the mood → no rebuild")
                return -1

            driven_uids = {b.uid for b in driven}
            try:
                before = {t.tlid for t in self.mopidyHandler.tracklist.get_tl_tracks()}
                cur_tlid = self.mopidyHandler.playback.get_current_tlid()
            except Exception:
                before, cur_tlid = set(), None

            # Remove what those boxes had queued — except the track being played,
            # which finishes. Done here rather than through box_action_remove: that
            # is a DEACTIVATION, which stops the playing track and forgets the
            # box's cascade lineage, and these boxes stay active.
            stale = [t for t, info in self._track_info.items()
                     if info.get('box_id') in driven_uids and t != cur_tlid and t in before]
            stale_count = {}
            for t in stale:
                u = self._track_info[t].get('box_id')
                stale_count[u] = stale_count.get(u, 0) + 1
            if stale:
                try:
                    self.mopidyHandler.tracklist.remove({"tlid": stale})
                    for t in stale:
                        self._track_info.pop(t, None)
                except Exception as e:
                    print(f"apply_mood_settings: remove: {e}")
            self.last_box_uid = None   # one_box_changed's NFC "same tag = next song" guard
            for b in driven:
                try:
                    if self._is_cascade(getattr(b, 'data', '')):
                        # Its own lines only, and as many tracks as it had queued:
                        # with its includes gone the budget is no longer shared, so
                        # a full quota would grow the box at every gesture.
                        fields = dict(b.__data__)
                        fields['data'] = bdir.without_includes(fields.get('data') or '')
                        self.box_action(Box(**fields), max_results=stale_count.get(b.uid) or None)
                    else:
                        self.box_action(b)
                except Exception as e:
                    print(f"apply_mood_settings: refill {b.uid}: {e}")

            try:
                after = self.mopidyHandler.tracklist.get_tl_tracks()
            except Exception:
                after = []
            fresh = [t for t in after if t.tlid not in before]
            self._start_if_stopped()

            print(f"apply_mood_settings: rebuilt {len(driven)} of {len(candidates)} music box(es), "
                  f"replaced {len(stale)}, added {len(fresh)}, kept {len(after) - len(fresh)} "
                  f"(e={self.mood_energy} v={self.mood_valence} dl={self.discover_level})")
            return len(fresh)

    def _start_if_stopped(self):
        """Start playback from the top of the tracklist if nothing is playing."""
        try:
            if self.mopidyHandler.playback.get_state() == "stopped":
                tl = self.mopidyHandler.tracklist.get_tl_tracks()
                if tl:
                    self.mopidyHandler.playback.play(tlid=tl[0].tlid)
        except Exception as e:
            print(f"_start_if_stopped: {e}")

    def initialize_playback(self, window=1, allow_box=True):
        """
        Initialize playback according to rules:
        1) If there is a track in the tracklist and playback is paused, resume playback.
        2) If there is no track in the tracklist, look into the `stats_raw` table for a
           'box:' URI usually played at this hour and launch that box.
        In all cases, ensure audio is not muted and unmute the mixer.

        Parameters:
            window (int): hour window around the current hour used when querying stats_raw
        """
        # Only allow initialize_playback to run if option_add_reco_after_track is enabled
        if not getattr(self, 'option_add_reco_after_track', False):
            return False

        try:
            # 1) Always unmute first
            try:
                self.mopidyHandler.mixer.set_mute(False)
            except Exception as e:
                print(f"Error while unmuting mixer: {e}")

            # Check if there are tracks in the tracklist
            try:
                tl_length = self.mopidyHandler.tracklist.get_length()
            except Exception as e:
                print(f"Error getting tracklist length: {e}")
                tl_length = 0

            # If there are tracks and state is paused -> resume/play
            try:
                state = self.mopidyHandler.playback.get_state()
            except Exception as e:
                print(f"Error getting playback state: {e}")
                state = None

            if tl_length and tl_length > 0 and state == 'paused':
                try:
                    self.mopidyHandler.playback.play()
                    return True
                except Exception as e:
                    print(f"Error starting existing playback: {e}")

            # 2) If no tracks in the tracklist -> use default box if configured, else fall back to stats_raw history
            if not tl_length or tl_length == 0:
                box = None

                # Two ways to skip the box auto-launch (unmute + resume-if-paused
                # still apply): the caller passes allow_box=False, or
                # default_box_uid is the sentinel 'none'. An EMPTY default_box_uid
                # falls back to the stats_raw history box instead. Saying "start
                # nothing" belongs to the configuration, not to a view: the /basic
                # view used to pass allow_box=False and then start a mix all of its
                # own, which is the opposite of what the setting asks for.
                if not allow_box:
                    return False
                if self.default_box_uid and self.default_box_uid.lower() == 'none':
                    return False

                if self.default_box_uid:
                    try:
                        box = self.dbHandler.get_box_by_uid(self.default_box_uid)
                        if box is None:
                            print(f"initialize_playback: default_box_uid '{self.default_box_uid}' not found in DB")
                    except Exception as e:
                        print(f"initialize_playback: error fetching default box: {e}")

                if box is None:
                    # Fallback: pick a box from stats_raw history matching current hour
                    hour = self.stats_hour()   # keyed on read_hour, which is UTC
                    try:
                        uris = self.dbHandler.get_stat_raw_by_hour(hour, window, 1, 'box:')
                    except Exception as e:
                        print(f"Error querying stats_raw: {e}")
                        uris = None

                    if uris and len(uris) > 0:
                        uri = uris[0]
                        try:
                            if uri.startswith('box:'):
                                uid = uri.split(':', 1)[1]
                                box = self.dbHandler.get_box_by_uid(uid)
                        except Exception as e:
                            print(f"Error parsing box uri from stats_raw: {e}")

                if box is not None:
                    try:
                        self.box_action(box)
                        self.activeboxs.append(box)
                    except Exception as e:
                        print(f"Error launching box in initialize_playback: {e}")

            # Nothing to do
            return False
        except Exception as e:
            print(f"Error in initialize_playback: {e}")
            return False

    # Vide la tracklist sauf la chanson en cours de lecture puis ajoute des uris à la suite
    @util.RateLimited(
        1
    )  # Limite l'execution de la fonction : une fois par seconde (à vérifier)
    def add_tracks_after(self, uris):
        print("ADDING SONGS SILENTLY IN TRACKLIST")
        self.clear_tracklist_except_current_song()
        self._add_resolved(uris)

    def clear_tracklist_except_current_song(self):
        all_tracklist_tracks = self.mopidyHandler.tracklist.get_tl_tracks()
        current_tlid = self.mopidyHandler.playback.get_current_tlid()
        for (tlid, _) in all_tracklist_tracks:
            if tlid != current_tlid:
                self.mopidyHandler.tracklist.remove({"tlid": [tlid]})

#   SONGS RECOMMANDATION MANAGEMENT
    def add_reco_after_track_read(self, track_uri, library_link='', data='', mode='add', seed_tlid=None):
        if self.option_add_reco_after_track:
            #self.mopidyHandler.playback.pause()
            if "spotify:track" in track_uri:

                # A seed o2m took out of the tracklist (a box switched off, the
                # tracklist cleared) has nothing left to be continued: its
                # _track_info is gone too, so it would otherwise read as a track
                # added from outside and get a reco under mopidy_box — one after
                # another, with every box off.
                if seed_tlid is not None:
                    try:
                        if self.mopidyHandler.tracklist.index(tlid=seed_tlid) is None:
                            print(f"reco: none after {track_uri}, no longer in the tracklist")
                            return
                    except Exception:
                        pass

                # A reco belongs to the box that served the track just heard, so that
                # releasing that box takes the reco with it. Asked by the ENDED tlid:
                # the current tlid, which this used to ask, is by now the NEXT track —
                # a Bashung reco after a Bashung track from the Auto box was filed
                # under the classical tag that happened to play next, and survived
                # the Auto box. When the box that served the seed is no longer
                # active, there is nothing to attach a reco to: none is added. A seed
                # with no recorded owner (added from outside o2m) keeps the old
                # fallback, mopidy_box.
                if seed_tlid is not None and seed_tlid in self._track_info:
                    target_box = self.get_active_box_by_tlid(seed_tlid)
                    if target_box is None:
                        print(f"reco: none after {track_uri}, its box "
                              f"{self._track_info[seed_tlid].get('box_id')} is no longer active")
                        return
                else:
                    target_box = self.get_active_box_for_playback(track_uri, None)

                #Calculate init values
                discover_level = self.ambient_settings(track_uri, seed_tlid)[2]
                if discover_level < 10: 
                    new_type ='new'
                    limit = int(round(discover_level * 0.25)) #Fixing number of new tracks
                else: 
                    new_type = 'new_mopidy' #If max discover level, infinite loop of recommandations
                    limit = 1 #Extreme mode : continusly autofill until next song is launched

                uris = self.get_track_recommandation(track_uri,discover_level,limit,data)

                # End-of-track recommendations do not all go through the samplers —
                # a Spotify reco, an album's own next track and the history path add
                # their uris straight to the tracklist — so the rejection has to be
                # applied here too, or a disliked track comes back through the one
                # door the pools do not cover.
                if uris:
                    rejected = self.dbHandler.disliked_uris(uris)
                    if rejected:
                        uris = [u for u in uris if u not in rejected]
                        print(f"reco: dropped {len(rejected)} disliked track(s)")

                # Calculate insertion index depending of discover_level
                tl_length = self.mopidyHandler.tracklist.get_length()
                if self.mopidyHandler.tracklist.index():
                    current_index = self.mopidyHandler.tracklist.index()
                else:
                    current_index = tl_length
                
                new_index = current_index 
                if discover_level ==10:
                    new_index = current_index #adding reco just after track
                else:
                    if 'album' in data:
                        new_index = tl_length #at the end
                    else:
                        new_index = int(round(current_index+ ((tl_length - current_index) * (10 - discover_level) / 10))) #somewhere in the middle of the tracklist

                if uris:
                    slice = self._add_resolved(uris, at_position=new_index)
                    # Updating box infos
                    # if 'box' in locals():
                    if slice:
                        try:
                            box = target_box or self.get_active_box_by_uri(track_uri)
                            box_id = box.uid if box is not None else 'mopidy_box'
                            if box is None:
                                print(f"Warning: Could not identify box for reco from {track_uri} — registering under mopidy_box")

                            # Register each reco track in _track_info (keyed by unique tlid)
                            reco_display = 'Reco'
                            for x in slice:
                                try:
                                    reco_uri = x.track.uri if (hasattr(x, "track") and x.track) else (uris[0] if uris else '')
                                    self._track_info[x.tlid] = {
                                        'uri':             reco_uri,
                                        'option_type':     new_type,
                                        'library_link':    library_link,
                                        'library_display': reco_display,
                                        'box_id':          box_id,
                                    }
                                    self._note_membership(self._track_info[x.tlid])
                                except Exception as e:
                                    print(f"Error registering reco track in _track_info: {e}")

                        except Exception as e:
                            print(f"Erreur : {e}")
                        
                        print(f"\nAdding reco new tracks at index {str(new_index)} with uris {uris} & tlid {slice[0].tlid}\n")
                        
                        if new_index == current_index:
                            #playing a track added just forward (jumping a step ahead)
                            self.mopidyHandler.playback.play(None,slice[0].tlid)
                        else:
                            self.mopidyHandler.playback.play(None)

            #self.play_or_resume()

    def ambient_settings(self, track_uri='', tlid=None):
        """(energy, valence, dl) for what is added AROUND the track being played.

        Several boxes can be active at once with different settings, so there is no
        single ambient mood: the one that applies is the one belonging to the track
        you are actually hearing. Everything added on its heels — the end-of-track
        recommendations — is chosen under those, through the same ladder as the fill
        (see effective_mood / effective_dl), not under a different one.

        Before this, the two disagreed: the recommendation took the owning box's DL
        COLUMN but the SESSION mood, so a box forcing 'calm' filled calm and then had
        neutral tracks appended to it."""
        box = None
        try:
            box = self.get_active_box_for_playback(track_uri or None, tlid)
        except Exception:
            box = None
        if box is None:
            box = self.activeboxs[0] if self.activeboxs else None
        if box is None:
            return self.mood_energy, self.mood_valence, int(self.discover_level)
        e, v = self.effective_mood(box)
        return e, v, self.effective_dl(box)

    def calculate_discover_level(self,track_uri='',push_discover_level=None):
        # Discover level for what is added around a played track. push_discover_level
        # is an explicit caller override; otherwise the ambient settings decide.
        if push_discover_level and not self.discover_level_on:
            return int(push_discover_level)
        return self.ambient_settings(track_uri)[2]

    def get_track_recommandation(self,track_uri, discover_level=5, limit=1, data=''):
        # Get tracks recommandations
        if "spotify:track" not in track_uri:
            return []

        track_data = track_uri.split(":")
        track_seed = [track_data[2]]

        # Build a candidate pool (wider than `limit`) from same-album / same-artist /
        # Spotify reco, then mood+popularity-select it via _expand_pick so live recos
        # follow the current mood matrix + discover_level (and the cooldown avoids
        # re-recommending what was just played/served). Context: an album box leans on
        # the artist + reco rather than re-serving the same album.
        #
        # Tags carry two roles. A SOURCE: library tracks sharing the seed's rarest
        # tags (get_same_tag_tracks) — until then tags only reached a recommendation
        # through the artist fallback of get_recommendations, scoring ten random
        # artists by a raw count of shared tags. And a WEIGHT: _expand_pick is given
        # the seed, so every candidate, whatever its source, is favoured by how
        # close its tags are to the track just heard (selection.TAG_BONUS).
        n_fetch = max(6, limit * 4)
        pool = []
        if 'album' in data:
            pool += self.get_same_artist_tracks(track_uri, n_fetch) or []
            pool += self.get_same_tag_tracks(track_uri, n_fetch) or []
            pool += self.get_spotify_reco(track_seed, n_fetch) or []
        else:
            pool += self.get_same_album_tracks(track_uri, n_fetch) or []
            pool += self.get_same_artist_tracks(track_uri, n_fetch) or []
            pool += self.get_same_tag_tracks(track_uri, n_fetch) or []
            pool += self.get_spotify_reco(track_seed, n_fetch) or []

        # Dedup (keep order), drop the seed.
        seen, candidates = {track_uri}, []
        for u in pool:
            if u and u not in seen:
                seen.add(u)
                candidates.append(u)
        if not candidates:
            return []

        # Mood of the box the played track belongs to, not the session's — see
        # ambient_settings for why those two used to disagree.
        _e, _v, _ = self.ambient_settings(track_uri)
        uris = self._expand_pick(candidates, limit, _e, _v, discover_level, tag_seed=track_uri)

        return uris


#  TRACKS AND STATS MANAGEMENT

    def get_spotify_playlist_from_box(self,box):
        library_link = ''

        # Playlist extraction: do NOT lookup arbitrary box.data in Mopidy.
        # Some legacy values (e.g. 'spotify:favorites') are not valid Spotify URIs for Mopidy.
        data = box.data.split("\n")
        data = [x for x in data if not x.startswith('#')]
        data = [x for x in data if not x.startswith('\r')]
        # Strip any time-window prefix: the substring test below would otherwise
        # match and hand back a "08:00-10:00 > spotify:playlist:…" as the uri.
        data = [bdir.split_condition(x)[1] for x in data]
        #Loop on lines containing the playlist uris
        for content in data:
            #Taking the first one. Pb if manies ?
            if 'spotify:playlist' in content:
                # strip() is essential: box data uses \r\n line endings and we split on
                # \n, so each line keeps a trailing \r. An unstripped 'spotify:playlist:ID\r'
                # is rejected by the Spotify API ("Unsupported URL / URI.", 400) — this
                # silently broke the radio auto-save add (the manual editor builds the URI
                # from a clean id, which is why only the auto path failed).
                library_link = content.strip()
                break
        return library_link

    def get_library_link_for_track(self, track_uri, library_link_hint, mopidy_track=None):
        """Derive a full library URI for a specific track when the hint is generic.

        Examples:
        - hint 'spotify:album'  -> 'spotify:album:<id>' based on the track
        - hint 'spotify:artist' -> 'spotify:artist:<id>' based on the track
        Otherwise returns the hint as-is.
        """
        try:
            if not library_link_hint:
                return ''
            if not track_uri or not isinstance(track_uri, str):
                return library_link_hint

            cache_key = (track_uri, library_link_hint)
            if cache_key in self.library_link_from_track_cache:
                return self.library_link_from_track_cache[cache_key]

            # Only possible for Spotify tracks
            if not track_uri.startswith('spotify:track:'):
                self.library_link_from_track_cache[cache_key] = library_link_hint
                return library_link_hint

            track_id = track_uri.split(':', 2)[2]

            resolved = library_link_hint
            if library_link_hint == 'spotify:album':
                resolved = self.spotifyHandler.get_track_album(track_id) or library_link_hint
            elif library_link_hint == 'spotify:artist':
                artist_id = self.spotifyHandler.get_track_artist(track_id)
                if artist_id:
                    resolved = f'spotify:artist:{artist_id}'
            if resolved == library_link_hint and mopidy_track is not None:
                # Neither the cache nor the Web API knew (a track with no artist
                # link yet, the API rate-limited): Mopidy's own track object names
                # its album and artists, uris included — no call needed.
                try:
                    if library_link_hint == 'spotify:album':
                        u = getattr(getattr(mopidy_track, 'album', None), 'uri', '') or ''
                    else:
                        u = (getattr((getattr(mopidy_track, 'artists', None) or [None])[0], 'uri', '') or '')
                    if u.startswith(library_link_hint + ':'):
                        resolved = u
                except Exception:
                    pass

            # A generic hint left unresolved is not remembered: it was a miss of
            # the moment (a rate limit), and caching it pinned the bare
            # 'spotify:artist' on that track for the life of the process.
            if resolved != library_link_hint:
                self.library_link_from_track_cache[cache_key] = resolved
            return resolved
        except Exception as e:
            print(f"Error deriving library_link from track {track_uri} hint {library_link_hint}: {e}")
            return library_link_hint

    def get_library_display(self, library_link):
        """Return human-readable name for a library link with simple caching."""
        try:
            if not library_link:
                return ''
            if library_link in self.library_name_cache:
                return self.library_name_cache[library_link]
            # A tag names itself; asking Spotify for 'tag:jazz' is a wasted round trip.
            if isinstance(library_link, str) and library_link.startswith('tag:'):
                return library_link
            # A generic hint nothing could resolve to one album or artist is the
            # AUTO mix's albums & artists bucket: say that, not 'Artist: spotify:artist'.
            if library_link in ('spotify:artist', 'spotify:album'):
                return 'Albums & artists'

            display = library_link
            prefix = ''

            # If this is a Spotify URI, prefix with its type for readability
            if isinstance(library_link, str) and library_link.startswith('spotify:'):
                parts = library_link.split(':')
                if len(parts) >= 2:
                    resource_type = parts[1]
                    if resource_type in {'playlist', 'album', 'artist'}:
                        prefix = f"{resource_type}:"

            try:
                display = self.spotifyHandler.get_resource_name(library_link)
            except Exception as e:
                print(f"Error resolving library display for {library_link}: {e}")

            # If resolution failed and we still have a Spotify URI, shorten it to the ID
            # so we store 'playlist:<id>' instead of 'playlist:spotify:playlist:<id>'.
            if isinstance(display, str) and display.startswith('spotify:'):
                try:
                    dparts = display.split(':')
                    if len(dparts) >= 3:
                        display = dparts[2]
                except Exception:
                    pass

            # Avoid double-prefixing if the resolved name already contains a prefix
            if prefix and isinstance(display, str):
                if not (display.startswith('playlist:') or display.startswith('album:') or display.startswith('artist:')):
                    display = prefix + display

            self.library_name_cache[library_link] = display
            return display
        except Exception as e:
            print(f"Error in get_library_display: {e}")
            return library_link

    def get_spotify_reco(self, track_seed, limit):
        uris = self.spotifyHandler.get_recommendations(
            seed_genres=None, seed_artists=None, seed_tracks=track_seed, limit=limit, discover_level=self.discover_level)
        return uris

    def get_same_artist_tracks(self, track_uri, limit):
        artist_id = self.spotifyHandler.get_track_artist(track_uri)
        if not artist_id:
            return []
        uris = self.spotifyHandler.get_artist_all_tracks(artist_id, limit)
        return uris

    def get_same_album_tracks(self, track_uri, limit):
        album_uri = self.spotifyHandler.get_track_album(track_uri)
        if not album_uri:
            return []
        uris = self.spotifyHandler.get_album_all_tracks(album_uri, limit)
        return uris

    def get_spotify_library(self,limit):
        return self.spotifyHandler.get_library_tracks(limit)

    def get_common_tracks(self,read_hour,window,limit):
        pattern = "track:"
        if not self.local and self.username != None: pattern = "spotify:track"
        if self.local and self.username == None : pattern = "local:local"
        return self.dbHandler.get_stat_raw_by_hour(read_hour,window,limit,pattern)

    def _tunables(self):
        """The selection knobs this instance is running with.

        Rebuilt per call rather than cached: expand_pick_mode is switched at
        runtime (A/B testing) and a cached copy would ignore the switch.
        """
        return selection.Tunables(
            cooldown_mult=self.cooldown_mult,
            cooldown_days=self.cooldown_days,
            cooldown_rc_ref=self.cooldown_rc_ref,
            cooldown_plays=self.cooldown_plays,
            cooldown_curve=self.cooldown_curve,
            exploit_sharpness=self.exploit_sharpness,
            served_cooldown_min=self.served_cooldown_min,
            served_mult=self.served_mult,
            expand_pick_mode=getattr(self, 'expand_pick_mode', 'hybrid'),
        )

    def _served_map(self):
        """The intra-session "just served" stamps, shared across a whole fill."""
        served = getattr(self, '_served_at', None)
        if served is None:
            self._served_at = served = {}
        return served

    @staticmethod
    def _named_line_exclusion(box):
        """What a line NAMING a playlist, album or artist drops from it.

        Naming the object is asking for it, so `hidden` stays in: that status is
        left by whichever box played the track last, not by the object. "Vava" is
        named by a hidden box (P Vava) and by "Auto Family"; played from the first,
        63 of its 68 tracks read hidden, and the second drew its share from the 5
        left — "A dada" came back every fill, cooldown or not, since a sampler asked
        for as many tracks as the pool holds takes them all. `trash` is a rejection
        and stays out, except in a box made of it."""
        return False if getattr(box, 'option_type', '') in ('hidden', 'trash') else 'trash'

    def _selection_pool(self, uris, exclude_hidden, label):
        """Everything the samplers need about `uris`, in one query.

        Returns None when the lookup fails, so the caller falls back to the raw
        list rather than selecting from an empty pool. hidden/trash are dropped
        when `exclude_hidden`, so explicitly rejected tracks never resurface —
        but a directly-tapped box whose OWN tracks are hidden or trash passes
        False, or the exclusion would gut it (bug: 60/66 hidden -> 6 playable).
        """
        self.progress.examined(len(uris))
        feat, pop, last_read, rc, seq, excluded = {}, {}, {}, {}, {}, set()
        # The rotation ruler, read once for the whole pool (see recent_music_play_seq).
        seq_tail = self.dbHandler.recent_music_play_seq(self.cooldown_seq_window)
        # A version merged into another is the same recording: one ticket, not
        # two, and judged by the recording's row (its plays, its cooldown, its
        # dislike) — the merged-away row was zeroed and would look never played.
        aliases = self.dbHandler.track_alias_map()
        canon = {u: aliases[u] for u in uris if u in aliases}
        if canon:
            present = set(uris)
            uris = [u for u in dict.fromkeys(uris) if not (u in canon and canon[u] in present)]
        try:
            for t in (Track.select(Track.uri, Track.energy, Track.valence, Track.popularity,
                                   Track.option_type, Track.last_read_date, Track.read_count,
                                   Track.last_play_seq, Track.disliked)
                          .where(Track.uri << list(set(uris) | set(canon.values()))).namedtuples()):
                # A dislike is dropped whatever the caller asked, `exclude_hidden`
                # included: hidden/trash are a lifecycle a box may legitimately be
                # made OF, while a dislike is one deliberate gesture on one track —
                # nothing it can be part of makes it wanted again.
                if t.disliked:
                    excluded.add(t.uri)
                    continue
                # exclude_hidden: True drops hidden and trash, 'trash' trash only.
                if exclude_hidden and t.option_type in (
                        ('trash',) if exclude_hidden == 'trash' else ('hidden', 'trash')):
                    excluded.add(t.uri)
                    continue
                if t.energy is not None and t.valence is not None:
                    feat[t.uri] = (t.energy, t.valence)
                if t.popularity is not None:
                    pop[t.uri] = t.popularity
                if t.last_read_date is not None:
                    last_read[t.uri] = t.last_read_date
                if t.read_count is not None:
                    rc[t.uri] = t.read_count
                if t.last_play_seq is not None:
                    seq[t.uri] = t.last_play_seq
        except Exception as e:
            print(f"{label} lookup error: {e}")
            return None
        for u, c in canon.items():
            if u not in uris:
                continue
            if c in excluded:
                excluded.add(u)
                continue
            for d in (feat, pop, last_read, rc, seq):
                if c in d:
                    d[u] = d[c]

        if excluded:
            uris = [u for u in uris if u not in excluded]
        return selection.Pool(uris=list(uris), feat=feat, pop=pop, last_read=last_read,
                              read_count=rc, seq=seq, seq_tail=seq_tail)

    def _mood_pick(self, uris, n, energy, valence, radius, discover_level=5):
        """Bias a candidate list towards (energy, valence) AND track popularity.

        Adapter over o2m_core.selection.mood_pick, which holds the algorithm and
        is unit-tested there: this reads the pool and supplies the clock.
        """
        if not uris:
            return []
        # Some auto-fill sources hand in nested lists (e.g. News) — flatten to flat
        # scalar URIs, else the `uri IN (...)` lookup raises "Operand should contain
        # 1 column(s)" and the whole mood/popularity selection silently falls back.
        uris = [u for u in util.flatten_list(list(uris)) if isinstance(u, str) and u]
        if not uris:
            return []
        pool = self._selection_pool(uris, exclude_hidden=True, label='_mood_pick')
        if pool is None:
            return uris[:min(n, len(uris))]
        return selection.mood_pick(pool, n, energy, valence, radius, discover_level,
                                   self._served_map(), datetime.datetime.utcnow(),
                                   time.time(), self._tunables())

    def _stale_for_new(self, uris, label):
        """The uris whose Track row says they no longer belong in a `new` fill
        (_not_new_anymore). One query; a failure filters nothing, as add_tracks'
        REMOVE filter still stands behind it."""
        stale = set()
        if not uris:
            return stale
        try:
            for t in (Track.select(Track.uri, Track.skipped_count, Track.option_type,
                                   Track.read_count_end)
                      .where(Track.uri << list(uris))):
                if self._not_new_anymore(t):
                    stale.add(t.uri)
        except Exception as e:
            print(f"{label}: pre-filter skipped ({e})")
        return stale

    def _expand_pick(self, uris, n, energy, valence, discover_level, exclude_hidden=True, tag_seed=None,
                     only_new=False):
        """STOCHASTIC filter of a tapped object's cached tracks, weighted toward a
        DL-controlled popularity target. Only invoked when the box's option_sort is
        'smart' (shuffle/asc/desc keep the basic legacy path).

        Adapter over o2m_core.selection.expand_pick, which holds the three
        variants (hybrid / temp / band) and is unit-tested there.

        `only_new` (a `new` box): what add_tracks' REMOVE filter would drop after
        the add is left out of the pool BEFORE the pick. Picked first and removed
        second, those tracks took the line's share for nothing - "C1 Nouveautes"
        queued 30 and kept 14 (2026-11-15): its genre playlists were 95% already
        heard. A line with nothing new left now draws nothing, and its share rolls
        forward to the lines after it.
        """
        if only_new and uris:
            stale = self._stale_for_new(uris, '_expand_pick')
            if stale:
                uris = [u for u in uris if u not in stale]
                print(f"_expand_pick: {len(stale)} track(s) no longer new left out before the pick")
        if not uris:
            return []
        pool = self._selection_pool(uris, exclude_hidden=exclude_hidden, label='_expand_pick')
        if pool is None:
            return list(uris[:min(n, len(uris))])
        if tag_seed:
            pool.tag_sim = self._tag_similarities(tag_seed, pool.uris)
        return selection.expand_pick(pool, n, energy, valence, discover_level,
                                     self._served_map(), datetime.datetime.utcnow(),
                                     time.time(), self._tunables(), on_debug=print)



    def _seed_tags(self, track_uri):
        """The seed track's tags and the idf table, or ({}, set()) when untagged."""
        idf = self.dbHandler.get_tag_idf()
        tags = self.dbHandler.get_tags_for_tracks([track_uri]).get(track_uri, set())
        return idf, {t for t in tags if t in idf}

    def _tag_similarities(self, seed_uri, uris):
        """{uri: tag similarity to seed_uri} over the candidates — see
        selection.tag_similarity. Empty when the seed carries no usable tag."""
        try:
            idf, seed = self._seed_tags(seed_uri)
            if not seed:
                return {}
            cand = self.dbHandler.get_tags_for_tracks(uris)
            return {u: selection.tag_similarity(seed, cand.get(u), idf) for u in uris if u in cand}
        except Exception as e:
            print(f"_tag_similarities({seed_uri}): {e}")
            return {}

    def get_same_tag_tracks(self, track_uri, limit, n_tags=3):
        """Library tracks sharing the seed's most SPECIFIC tags.

        The rarest `n_tags` of the seed's tags (highest idf — 'shoegaze' before
        'rock'), and a random slice of each tag's tracks. DB only: no Last.fm, no
        Spotify, so it answers even when both are down or rate-limited. The
        weighting among them is left to _expand_pick's tag bonus.

        `limit` is the SOURCE's share, split between its tags — like the album,
        artist and Spotify sources beside it. It used to be per tag, so this one
        source brought 18 candidates against 6 + 6 for the same album and artist
        and decided two thirds of what followed a track (2026-11-03)."""
        try:
            idf, seed = self._seed_tags(track_uri)
            if not seed:
                return []
            tags = sorted(seed, key=lambda t: -idf[t])[:n_tags]
            per = max(1, -(-limit // len(tags)))   # ceil
            out, seen = [], {track_uri}
            for tag in tags:
                pool = [u for u in self.dbHandler.get_tag_track_uris(tag, cap=max(limit * 4, 40))
                        if u not in seen]
                pick = random.sample(pool, min(per, len(pool)))
                seen.update(pick)
                out += pick
            return out[:limit]
        except Exception as e:
            print(f"get_same_tag_tracks({track_uri}): {e}")
            return []

    def get_new_tracks_notread(self, limit):
        return self.dbHandler.get_uris_new_notread(limit)

    def get_newrecent_tracks(self, limit, days=60):
        return self.dbHandler.get_uris_newrecent(limit, days)

    def _fill_line_label(self, line):
        """The name of a box line for the fill's journal, from what is cached: the
        network is never asked, this runs inside the fill."""
        line = (line or '').strip()
        known = self.library_name_cache
        if line.startswith('spotify:playlist:') and line not in known:
            try:
                row = Playlist.get_or_none(Playlist.id == line.split(':')[2].split('?')[0])
                known = {line: row.name} if row and row.name else {}
            except Exception:
                known = {}
        return line_label(line, known)

    def track_info_for_uri(self, uri):
        """The live entry (tlid, info) of a track in the tracklist, or (None, None).

        Matched on the CANONICAL uri, because the two sides do not spell a track
        the same way: _track_info records what Mopidy was handed (a download's
        file://, a web: item's signed url), while every caller asks with the uri the
        track is known by. Compared raw, a downloaded track was never found — its
        details panel lost its Source, and a reco after it lost its box."""
        if not uri:
            return None, None
        for tlid, info in list(self._track_info.items()):
            played = info.get('uri')
            if played == uri or (played and self.get_spotify_uri(played) == uri):
                return tlid, info
        return None, None

    def get_active_box_by_uri(self, uri):
        """Return the active box that owns a track with the given URI."""
        for info in self._track_info.values():
            played = info.get('uri')
            if played == uri or (played and self.get_spotify_uri(played) == uri):
                box_id = info.get('box_id')
                for box in self.activeboxs:
                    if box.uid == box_id:
                        return box
        # Track not registered (added externally via Iris) — fall back to mopidy_box
        return self._get_or_create_mopidy_box()

    def get_active_box_by_tlid(self, tlid):
        """Return the active box that owns the given tlid."""
        if tlid is None:
            return None
        info = self._track_info.get(tlid)
        if info:
            box_id = info.get('box_id')
            for box in self.activeboxs:
                if box.uid == box_id:
                    return box
        return None

    def _get_or_create_mopidy_box(self):
        """Return the persistent in-memory mopidy_box, fetching from DB once if needed."""
        try:
            for box in self.activeboxs:
                if box.uid == 'mopidy_box':
                    return box
            mopidy_box = self.dbHandler.get_box_by_uid('mopidy_box')
            if mopidy_box:
                self.activeboxs.append(mopidy_box)
                return mopidy_box
        except Exception as e:
            print(f"Error getting/creating mopidy_box: {e}")
        return None

    def get_active_box_for_playback(self, track_uri=None, tlid=None):
        box = self.get_active_box_by_tlid(tlid)
        if box:
            return box
        if track_uri:
            return self.get_active_box_by_uri(track_uri)
        return None

    def get_option_for_box_uri(self, uri, optionName):
        box = self.get_active_box_by_uri(uri)
        if box is not None:
            attr = getattr(box, optionName)
            if attr is not None:
                if attr != '':
                    return getattr(box, optionName, None)
        return getattr(self, optionName, None)

    def get_option_for_box(self, box, optionName):
        if box is not None:
            attr = getattr(box, optionName)
            if attr is not None:
                if attr != '':
                    return getattr(box, optionName, None)
        return getattr(self, optionName, None)

    def get_option_discover_level_for_box(self, uri):
        box = self.get_active_box_by_uri(uri)
        if box is not None:
            if box.option_discover_level is not None:
                if box.option_discover_level != '':
                    return box.option_discover_level
        return self.discover_level


    # Track DB Regulation (tmp)
    def reg_stat_track(self, stat):
        if (stat.read_count - stat.read_count_end) > stat.skipped_count:
            stat.skipped_count = stat.read_count - stat.read_count_end
        if stat.read_count_end > 0 and (
            stat.day_time_average == None or stat.day_time_average == 0
        ):
            stat.day_time_average = stat.last_read_date.hour
        stat.update()
        stat.save()

    # Box DB Regulation (tmp)
    def reg_box_db(self, box):
        if box.option_type == '': box.option_type='library'
        box.update()
        box.save()

    # Update raw stat when finished, skipped or system stopped (if possible)
    def update_stat_raw(self, uri):
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        self.dbHandler.create_stat_raw(
            uri,
            now_utc,
            now_utc.hour,   # UTC hour, consistent with the UTC read_date (was local .now().hour)
            self.username
        )

    def _log_playlist_change(self, track_uri, playlist_uri, action, from_type, to_type, track_name=None):
        try:
            playlist_name = self.get_library_display(playlist_uri) if playlist_uri else None
            self.dbHandler.create_playlist_log(
                track_uri=track_uri,
                playlist_uri=playlist_uri,
                action=action,
                from_option_type=from_type,
                to_option_type=to_type,
                username=self.username,
                track_name=track_name,
                playlist_name=playlist_name,
            )
        except Exception as e:
            print(f"playlist log error: {e}")

    # Update tracks stat when finished, skipped or system stopped (if possible)
    def update_stat_track(self, track, pos=0, option_type='', library_link='', fix=False, uri_override=None, interrupted=False):
        # Populate metadata cache from Mopidy track object (no API call)
        self.spotifyHandler.cache_track_from_mopidy(track)

        # uri_override allows callers to record stats under the canonical Spotify URI
        # even when the track was played from a local file (file:// URI)
        uri = uri_override or track.uri

        #Harmonize option_type if new
        if 'new' in option_type: option_type='new'
        # Spoken content (podcast/video URI) must NEVER carry a music tag, whatever box
        # or bucket it was drawn from (auto→'library', news→'new', Iris search→'new'…):
        # force it to a non-music type so it stays resumable and out of the music
        # removal/reco/promotion flow. The sticky rule below keeps an existing 'info'
        # classification (info-box episodes) when we pass the generic 'podcast'.
        if self._is_spoken_uri(uri) \
                and option_type in ('new', 'new_mopidy', 'library', 'favorites', 'incoming', 'normal', ''):
            option_type = self._spoken_type_for_uri(uri, getattr(track, 'length', None))
        new_stat = False

        #Get stats
        if self.dbHandler.stat_exists(uri):
            stat = self.dbHandler.get_stat_by_uri(uri)
        else:
            new_stat = True
            stat = self.dbHandler.create_stat(uri)

        # Garde-fou : si la stat n'a pu être ni récupérée ni créée, on sort
        # proprement plutôt que de crasher le thread d'événements Mopidy
        if stat is None:
            print(f"update_stat_track: no stat for {uri}, skipping")
            return None
        # The mirror case: MUSIC drawn by a podcast or news box ("Auto Family" is
        # typed info and includes playlists) must not be filed as spoken — it
        # left the music scoring, the rotation and the music pools. It keeps the
        # music status it had, else library (as a radio box's tracks are filed).
        if option_type in ('podcast', 'info') and uri.startswith(('spotify:track:', 'local:', 'file:')):
            option_type = stat.option_type if stat.option_type not in (None, '', 'podcast', 'info') else 'library'

        #Using rate reading average instead of bool
        track_finished = False
        rate = 0.5
        stat.username = self.username

        if hasattr(track, "length") and track.length:
            rate = pos / track.length
            if rate > 0.9: track_finished = True
            # Persist duration from the Mopidy track (podcasts carry .length here even
            # though the metadata cache skips non-spotify URIs) → fills duration_ms
            # incrementally on each playback, enabling proportion-based logic later.
            try:
                if not stat.duration_ms:
                    stat.duration_ms = int(track.length)
            except Exception:
                pass
            # Same reason for the title: cache_track_from_mopidy is spotify-only, so
            # Track.name stayed NULL for every episode and search_local's
            # 'podcasts'/'info' buckets (which match on name) could never return
            # anything. Set it once, never overwrite, and only for spoken content so
            # the richer Spotify path stays the source of truth for music.
            try:
                if not stat.name and self._is_spoken_uri(uri):
                    _nm = (getattr(track, 'name', '') or '').strip()
                    if _nm and not _nm.startswith(('http://', 'https://')):
                        stat.name = _nm[:512]
            except Exception:
                pass
            #Probably an artefact of auto adding track : so no adding stat needed and exit function
            #if (rate < 0.05) and (new_stat==False): 
            if (rate < 0.05) : 
                print (f"No Stat : skip artefact {rate}")
                return None

        # Stopped by o2m (a box deactivated, the tracklist cleared): not a play and
        # not a skip — nobody chose to stop listening. Only a spoken item's
        # bookmark is kept, so it still resumes where it was cut.
        if interrupted:
            # Not a play nor a skip — but it WAS heard (past the 5% artefact
            # threshold above), so the date moves: the anti-repeat cooldown reads
            # last_read_date, and a track cut by a box change after three minutes
            # must not come back as if never played.
            stat.last_read_date = datetime.datetime.now(datetime.timezone.utc)
            if self._is_spoken_uri(uri):
                stat.read_position = pos
            stat.save()
            return None

        if fix==False:
            stat.last_read_date = datetime.datetime.now(datetime.timezone.utc)
            stat.read_count += 1
            stat.read_position = pos
        else:
            stat.skipped_count = stat.read_count - stat.read_count_end #Fix

        #Avoid downgrade of option types in DB
        #Due to many possibilities of change, we remove it and follow the flow !
        # Keep an 'info' classification sticky: an info-box item (handled by the news/actuality
        # window) must not be silently downgraded to 'podcast'/'new' by a later casual replay.
        if not(stat.option_type == 'info' and option_type in ('new', 'podcast')):
            if not(option_type == 'new' and (stat.option_type == 'library' or stat.option_type == 'favorites' or stat.option_type == 'incoming' or stat.option_type == 'hidden' or stat.option_type == 'trash')):
                #if not(option_type == 'library' and (stat.option_type == 'favorites' or stat.option_type == 'incoming')):
                if not(option_type == 'incoming' and (stat.option_type == 'library' or stat.option_type == 'favorites')):
                    _was_option_type = stat.option_type
                    stat.option_type = option_type
                    # A track can also reach 'favorites' through the BOX context (a box
                    # tagged favorites stamps its type on what it serves), not only
                    # through threshold_adding_favorites — and that path never touched
                    # Spotify, which is why statuses and the ♥ could disagree. Mirror
                    # the like so the two stay in sync, exactly like the threshold path.
                    if (option_type == 'favorites' and _was_option_type != 'favorites'
                            and str(uri).startswith('spotify:track:') and not stat.liked):
                        try:
                            self.spotifyHandler.set_track_saved(uri, True)
                            stat.liked = 1
                            stat.liked_at = datetime.datetime.now(datetime.timezone.utc)
                            print(f"favorites sync: liked {uri} on Spotify")
                        except SpotifyRateLimited:
                            # Not a refusal, a "not now": like it here and let the
                            # queue reach Spotify when the quota is back.
                            self.spotifyHandler.queue_pending_write(uri, True)
                            stat.liked = 1
                            stat.liked_at = datetime.datetime.now(datetime.timezone.utc)
                            print(f"favorites sync: Spotify rate-limited, like queued for {uri}")
                        except Exception as e:
                            # Never let a refused Spotify write break stat recording;
                            # the status still stands, the ♥ simply stays off.
                            print(f"favorites sync: Spotify like failed for {uri}: {e}")
        #stat.option_type = option_type
        
        # Store library_link in the in_library field (repurposed from obsolete boolean)
        if library_link and library_link != '':
            try:
                effective_link = self.get_library_link_for_track(uri, library_link, mopidy_track=track)
            except Exception:
                effective_link = library_link
            stat.in_library = self.get_library_display(effective_link)
        
        #Check if there is a stat pb to fix 
        if (stat.read_end == 0): stat.read_end = 0.01
        if (stat.read_count == 0): stat.read_count = 0.01
        gap = stat.read_count_end / stat.read_count / stat.read_end #Gap evaluates integrity of data to check if fix is needed

        #If meta fix activated do not include actual rate
        if stat.read_count <=1:
            stat.read_end = rate
        else:            
            if (fix == False):
                '''if (gap > 1.5 ) or (gap < 0.6): 
                    print ("Fix forced due to high gap")
                    stat.read_end = ((stat.read_end * (stat.read_count - stat.read_count_end))+ stat.read_count_end + rate) / (stat.read_count + 1)
                else:'''
                #old_stat_read_end = stat.read_end
                stat.read_end = ((stat.read_end * stat.read_count) + rate) / (stat.read_count + 1)
                #print (f"Rate {rate}, Read_count {stat.read_count}, , Read_end {old_stat_read_end}  New stat Read_end : {stat.read_end}")
            else:
                if (gap > 1.5 ) or (gap < 0.6): 
                    stat.read_end = ((stat.read_end * (stat.read_count - stat.read_count_end))+ stat.read_count_end) / (stat.read_count)
            #stat.read_end = ((stat.read_end * stat.read_count_end) + rate) / (stat.read_count_end + 1)

        #Update stats
        if track_finished:
            #stat.read_end = True
            stat.read_count_end += 1
            # Finishing RETIRES the bookmark. read_position is written on every
            # report, including the one that says "it ended", and track_started_event
            # seeks to read_position - 10s on the next start: an item that kept the
            # position it ended at replayed as its own last ten seconds and handed
            # over to the next track — which is what "an info bulletin cannot be
            # played again" actually was. Being read as a resume, it also skipped the
            # fresh-start ad-skip. The offline player has always done this, for this
            # exact reason; only the server never did.
            #
            # Spoken only: resume is guarded by _is_spoken_uri, and a music track
            # legitimately ends carrying read_position == its own duration. This does
            # NOT put the item back in the automatic pools — those read read_count_end,
            # not the bookmark, so yesterday's bulletin still never comes back by
            # itself. It only makes an explicitly chosen one play from its start.
            if fix == False and self._is_spoken_uri(uri):
                stat.read_position = 0
            if stat.read_count_end > 0 and stat.day_time_average != None:
                # Same frame as read_hour (UTC): this averages listening hours and is
                # only ever compared against them, never shown to anyone.
                stat.day_time_average = (
                    self.stats_hour()
                    + stat.day_time_average * (stat.read_count_end - 1)
                ) / (stat.read_count_end)
            else:
                stat.day_time_average = self.stats_hour()
        elif (fix == False):
            #if stat.read_end != True: stat.read_end = False
            stat.skipped_count += 1

        #Add / remove the track to playlist(s) if played above/below discover level
        if self.option_autofill_playlists and (fix == False):
            # The canonical uri, not track.uri: a downloaded track plays as file://,
            # which no Spotify playlist accepts.
            uri = [uri]
            _from_option_type = stat.option_type
            _track_name = getattr(track, 'name', None)

            #TRACK FINISHED
            if track_finished == True :
                print("Finished : autofill and remove activated")
                # NEW > INCOMING, and only there. Promotion used to try the playlist
                # the track was last played from first (library_link): that playlist
                # was a reco, the history or someone else's playlist, so the add
                # failed and Incoming took it — 161 times against 2 real adds — or it
                # was one of ours already holding the track, and 'already in' flipped
                # the status to 'library' silently, leaving the track in its inbox.
                # Incoming is the one place a promoted track waits to be filed.
                if stat.option_type == 'new' and self.threshold_playing_count_new(stat.read_count_end,self.discover_level)==True :
                    incoming = self._incoming_playlist()
                    # No loop: a track that already LEFT Incoming (skipped out, see
                    # threshold_leave_incoming) is not let back in by a few more plays.
                    # Nor one the trash playlist took (a library track skipped out:
                    # 'Dahomey Dance' went round to the trash three times).
                    trash = self._trash_playlist()
                    if (incoming and not self.dbHandler.playlist_log_has(uri[0], incoming, 'remove')
                            and not (trash and self.dbHandler.playlist_log_has(uri[0], trash, 'add'))):
                        print(f"Autofilling Incoming : {incoming}")
                        result3 = self.autofill_spotify_playlist(incoming, uri)
                        if result3: stat.option_type = 'incoming'
                        if result3 and result3 != 'already in': self._log_playlist_change(uri[0], incoming, 'add', _from_option_type, 'incoming', _track_name)

                    # Transfer, not duplicate: a track promoted out of 'new' is
                    # removed from the 'new' box's editable inbox playlists
                    # (non-editable/Spotify-owned playlists fail silently).
                    if _from_option_type == 'new' and stat.option_type == 'incoming':
                        self._remove_from_new_playlists(uri, None, _from_option_type, _track_name)

                #NORMAL > FAVORITES : Adding any track to favorites if played many times
                if self.threshold_adding_favorites(stat,self.discover_level)==True :
                    print(f"Autofilling Favorites")
                    if self.username !=None:
                        result5 = self.spotifyHandler.sp.current_user_saved_tracks_add(tracks=uri)
                        if result5: stat.option_type = 'favorites'
                        if result5: self._log_playlist_change(uri[0], 'spotify:saved', 'add', _from_option_type, 'favorites', _track_name)
                    else:
                        box_favorites = self.dbHandler.get_box_by_option_type('favorites')
                        if box_favorites:
                            if 'spotify:playlist' in box_favorites.data:
                                result6 = self.autofill_spotify_playlist(box_favorites.data,uri)
                                if result6: stat.option_type = 'favorites'
                                if result6 and result6 != 'already in': self._log_playlist_change(uri[0], box_favorites.data, 'add', _from_option_type, 'favorites', _track_name)
                            if 'm3u' in box_favorites.data :
                                playlist = self.mopidyHandler.playlists.lookup(box_favorites.data)
                                #for track in playlist.tracks:
                                #    if 'spotify:playlist' in track.uri :
                                #        result = self.autofill_spotify_playlist(track.uri,uri)
                                #        if result: stat.option_type = 'favorites'
                                if 'spotify:playlist' in playlist.tracks[0].uri :
                                    result7 = self.autofill_spotify_playlist(playlist.tracks[0].uri,uri)
                                    if result7: stat.option_type = 'favorites'
                                    if result7 and result7 != 'already in': self._log_playlist_change(uri[0], playlist.tracks[0].uri, 'add', _from_option_type, 'favorites', _track_name)

            #TRACK SKIPPED
            else:
                # INCOMING > out, whichever box or reco the skip happened in: the old
                # path only removed a track from the playlist it was PLAYED from, so
                # an Incoming track skipped while served by a reco never left.
                if stat.option_type == 'incoming' and self.threshold_leave_incoming(stat):
                    self._leave_incoming(stat, uri, _from_option_type, _track_name)

                #Remove track from playlist if skipped many times
                # library_link is where the track was played FROM — and when the
                # event knows nothing better, main.py falls back to the first
                # playlist of the box, which need not hold the track at all. A
                # removal from a playlist the track is not in still "succeeds"
                # (Spotify returns a snapshot), and used to log a removal that never
                # happened and reset the status. So: only a playlist that holds it.
                _link = (library_link or '').strip()
                if (self.threshold_remove_track_playlist(stat,self.discover_level)==True
                        and _link.startswith('spotify:playlist:')
                        and self._track_in_playlist(uri[0], _link)):
                    print (f"0. Trying to Trash track {stat.uri} from {_link}")
                    trash = self._trash_playlist()
                    if trash:
                        result = self.autofill_spotify_playlist(trash,uri)
                        if result and result != 'already in': self._log_playlist_change(uri[0], trash, 'add', _from_option_type, 'trash', _track_name)
                        #If trashed, let's trash it really
                        if result:
                            result2 = self.remove_spotify_playlist(_link,uri)
                            if result2:
                                # Back to 'new'; the promotion's log guard keeps it
                                # from coming round again.
                                stat.option_type = 'new'
                                self._log_playlist_change(uri[0], _link, 'remove', _from_option_type, 'new', _track_name)
                                print (f"Track trashed {stat.uri} from {_link}")

                #Remove track from favorites if skipped many times
                if self.threshold_removing_favorites(stat,self.discover_level)==True:
                    print(f"Removing Favorites")
                    if self.username !=None:
                        result3 = self.spotifyHandler.sp.current_user_saved_tracks_delete(tracks=uri)
                        if result3: stat.option_type = 'library'
                        if result3: self._log_playlist_change(uri[0], 'spotify:saved', 'remove', _from_option_type, 'library', _track_name)
                    else:
                        box_favorites = self.dbHandler.get_box_by_option_type('favorites')
                        if box_favorites:
                            if 'spotify:playlist' in box_favorites.data:
                                result4 = self.remove_spotify_playlist(box_favorites.data,uri)
                                if result4: stat.option_type = 'library'
                                if result4: self._log_playlist_change(uri[0], box_favorites.data, 'remove', _from_option_type, 'library', _track_name)
                            if 'm3u' in box_favorites.data :
                                playlist = self.mopidyHandler.playlists.lookup(box_favorites.data)
                                #for track in playlist.tracks:
                                #    if 'spotify:playlist' in track.uri :
                                #        result = self.autofill_spotify_playlist(track.uri,uri)
                                #        if result: stat.option_type = 'favorites'
                                if 'spotify:playlist' in playlist.tracks[0].uri :
                                    result5 = self.remove_spotify_playlist(playlist.tracks[0].uri,uri)
                                    if result5: stat.option_type = 'library'
                                    if result5: self._log_playlist_change(uri[0], playlist.tracks[0].uri, 'remove', _from_option_type, 'library', _track_name)

        # Deferred mood enrichment on playback end (mood=NULL / '_' / energy=NULL).
        self._enrich_track_features_async(track, uri, stat)

        print(f"\n\nUpdate and Fix {fix} stat track {stat}\n\n")
        stat.update()
        stat.save()

    # Any non-music spoken item: RSS podcast, YouTube, or a Radio France OpenAPI
    # episode. RF episodes are plain https mp3 URLs with no 'podcast+' marker to
    # key on, so every spoken-content test has to know these hosts too.
    _SPOKEN_URI_RE = re.compile(
        r'podcast\+|youtube:video|(?:^|:)yt:|^(?:web|xp):'
        r'|proxycast\.radiofrance\.fr|radiofrance-podcast\.net', re.I)

    def _fill_spoken_meta(self, stat, mopidy_track, uri):
        """Title, date and channel for a spoken item, written once.

        The channel needs no lookup: a podcast uri already carries its feed
        ('podcast+<feed>#<guid>'). Registering it here means every episode gets a
        Channel row in the panel, not only those the catalogue warmup happened to
        index."""
        if not stat:
            return
        if not getattr(stat, 'name', None):
            nm = (getattr(mopidy_track, 'name', '') or '').strip()
            if nm and not nm.startswith(('http://', 'https://')):
                stat.name = nm[:512]
        if not getattr(stat, 'published_at', None):
            day = getattr(mopidy_track, 'date', None) or self._rf_published.get(uri)
            if day:
                stat.published_at = str(day)[:32]
        if not getattr(stat, 'channel_id', None) and uri.startswith('podcast+'):
            feed = re.sub(r'[?&]max_results=\d+', '', uri.split('+', 1)[1].split('#')[0]).strip()
            if feed:
                stat.channel_id = feed
                # Register the channel so the panel can name it rather than show a url.
                try:
                    if not self.dbHandler.get_channel_feed(feed):
                        self.dbHandler.upsert_podcast_channel(
                            feed, 'rss', title=self._feed_title(feed), url=feed, feed_url=feed)
                except Exception:
                    pass
        # A YouTube video: its channel is the artist Mopidy-YouTube names
        # ('yt:channel:UC…'), stored as the line that plays its uploads — the id
        # the channel's row already has when a box names it, so the channel's
        # settings (Skip intro, Volume boost) reach its videos through
        # Track.channel_id. Mopidy gives no date: it is read in the background.
        if webmedia.youtube_video_id(uri) and uri.startswith(('yt:', 'youtube:')):
            if not getattr(stat, 'channel_id', None):
                artists = list(getattr(mopidy_track, 'artists', None) or [])
                a = artists[0] if artists else None
                line, title = webmedia.youtube_channel_of(getattr(a, 'uri', ''), getattr(a, 'name', ''))
                if line:
                    stat.channel_id = line
                    self.dbHandler.register_yt_channel(line, title)
            if not getattr(stat, 'published_at', None):
                self._queue_yt_date(uri)

    def _queue_yt_date(self, uri):
        """Read a YouTube video's publication date off the main path: one
        worker, one page read a second, each video asked at most once per run."""
        lock = self.__dict__.setdefault('_yt_date_lock', threading.Lock())
        with lock:
            asked = self.__dict__.setdefault('_yt_date_asked', set())
            if uri in asked:
                return
            asked.add(uri)
            q = self.__dict__.setdefault('_yt_date_q', [])
            q.append(uri)
            if self.__dict__.get('_yt_date_running'):
                return
            self._yt_date_running = True

        def work():
            while True:
                with lock:
                    if not q:
                        self._yt_date_running = False
                        return
                    u = q.pop(0)
                try:
                    day = webmedia.youtube_published(u)
                    if day:
                        Track.update(published_at=day).where(
                            (Track.uri == u) & (Track.published_at.is_null(True))).execute()
                except Exception as e:
                    print(f"youtube date ({u}): {e}")
                time.sleep(1)
        threading.Thread(target=work, daemon=True, name='yt-dates').start()

    # Pre-roll ads. Neither Radio France nor the BBC marks them: no chapters
    # (psc:/podcast:), no wording in the description, and itunes:duration already
    # includes the ad (measured: announced == actual, to the second). So this can
    # only be a fixed skip — and it is set PER CHANNEL (PodcastChannel.ad_skip_s,
    # edited in the channel view), 0 by default. It was a per-host table (30 s for
    # every radiofrance-podcast.net feed) and that was wrong both ways: some shows
    # of a host carry no pre-roll and lost their first 30 s, others elsewhere have one.
    def ad_skip_ms(self, uri):
        """Milliseconds of pre-roll to skip for the channel of this episode, 0 if
        none is set."""
        if not uri:
            return 0
        try:
            return max(0, int(self.dbHandler.get_channel_ad_skip(uri) or 0)) * 1000
        except Exception:
            return 0

    # Volume boost: the same kind of setting at the other knob. Some sources are
    # mastered quieter than music (a podcast recorded at -20 LUFS beside a track
    # at -9), so a channel or a radio can be set to play N% louder: the mixer is
    # raised when one of its items STARTS and lowered back when it ends. It was a
    # hard-coded +50% for three podcast hosts, raised on start and lowered by
    # x0.67 on a natural end only — a skip, a stop or a pause-then-switch left the
    # room 50% louder, and a boost capped at 100 came back lower than it began.
    def volume_boost_pct(self, uri):
        """How much louder, in %, this item plays: a radio's own setting, or its
        channel's for a spoken item. 0 when none is set."""
        if not uri:
            return 0
        try:
            if self.is_radio_uri(uri):
                return self.dbHandler.get_radio_volume_boost(uri)
            if self._is_spoken_uri(uri):
                return self.dbHandler.get_channel_setting(uri, 'volume_boost_pct')
        except Exception as e:
            print(f"volume_boost_pct: {e}")
        return 0

    def apply_volume_boost(self, tlid, uri):
        """On a track start: hand back any boost still held (an end that never
        reported), then raise the mixer for this one if it asks for it."""
        self.restore_volume_boost()
        pct = self.volume_boost_pct(uri)
        if not pct:
            return
        try:
            base = self.mopidyHandler.mixer.get_volume()
            if base is None:
                return
            target = min(100, int(round(base * (1 + pct / 100))))
            if target == base:
                return
            self.mopidyHandler.mixer.set_volume(target)
            self._volume_boost = {'tlid': tlid, 'base': base, 'set': target}
            print(f"Volume boost +{pct}%: {base} -> {target}")
        except Exception as e:
            print(f"apply_volume_boost: {e}")

    def restore_volume_boost(self, tlid=None):
        """On its end (any end: finished, skipped, stopped): lower the mixer back.
        Untouched meanwhile → exactly the volume it had. Moved by hand during the
        item → the same move kept, in proportion (60 boosted to 90, then turned
        down to 75, comes back at 50), rather than undone."""
        b = self._volume_boost
        if not b or (tlid is not None and b['tlid'] != tlid):
            return
        self._volume_boost = None
        try:
            cur = self.mopidyHandler.mixer.get_volume()
            back = b['base'] if (cur is None or cur == b['set']) \
                else int(round(cur * b['base'] / b['set']))
            self.mopidyHandler.mixer.set_volume(max(0, min(100, back)))
            print(f"Volume boost ended: {cur} -> {back}")
        except Exception as e:
            print(f"restore_volume_boost: {e}")

    def auto_merge_duplicates(self, fetch_max=100):
        """Merge the duplicates that are certain: same recording by ISRC.

        Reads the proposed groups (o2m_core/duplicates.py), asks Spotify the ISRC
        of the members that have none yet (paced, `fetch_max` calls at most — the
        rest waits for the next run), then merges every subset sharing one ISRC
        into its most read member. Groups a person dismissed are left alone. What
        stays on the /duplicates page is what Spotify cannot settle: a live take,
        a remaster with its own ISRC, a track with no code.

        `fetch_max` is small on purpose. The app is in Development Mode, which
        has a request QUOTA, not only a rate: the first run (600 calls, 0.5 s
        apart, 2026-10-11) got 517 in, then a 429 QUOTA_EXCEEDED with a 17 h
        Retry-After — for the whole app, so every instance's Web API went dark
        with it (playback, which goes through other identities, did not). One
        hundred a run, one run a start, is a few days to clear the backlog.

        Every instance runs it at startup on the one shared database, so a run
        marks itself running (CacheMeta, 1 while it runs, 0 once done) and a
        second instance skips — unless the mark is over 30 min old (a run that
        died without clearing it)."""
        from o2m_core import duplicates as dup
        db = self.dbHandler
        running, at = db.get_cache_meta('duplicates_auto_at')
        if running and at and (datetime.datetime.utcnow() - at).total_seconds() < 1800:
            return {'skipped': 'another run is in progress'}
        db.set_cache_meta('duplicates_auto_at', 1)
        try:
            return self._auto_merge_duplicates(dup, db, fetch_max)
        finally:
            db.set_cache_meta('duplicates_auto_at', 0)

    def _auto_merge_duplicates(self, dup, db, fetch_max):
        rows = db.duplicate_rows()
        groups = dup.find_groups(rows, aliased=db.track_alias_map(ttl=0).keys(),
                                 dismissed=db.dismissed_duplicate_keys())
        isrc = {r['uri']: r['isrc'] for r in rows if r.get('isrc') is not None}
        ask = [m['uri'] for g in groups for m in g if m['uri'] not in isrc]
        # At most one batch of Spotify calls a DAY per database: every instance
        # restarts daily and all of them share one app — and one quota (seven
        # instances × 100 would be the 17 h lock-out again). The merge of what is
        # already known still runs on every start.
        today = int(datetime.date.today().strftime('%Y%m%d'))
        day, _ = db.get_cache_meta('duplicates_isrc_day')
        fetched = {}
        if ask and day != today:
            db.set_cache_meta('duplicates_isrc_day', today)
            fetched = self.spotifyHandler.fetch_isrcs(ask, max_calls=fetch_max)
        isrc.update(fetched)
        merged = []
        for keep, others in dup.certain_merges(groups, isrc):
            try:
                db.merge_tracks(keep, others)
                merged.append((keep, others))
            except Exception as e:
                print(f"auto_merge_duplicates: {keep} <- {others}: {e}")
        print(f"auto_merge_duplicates: {len(fetched)} ISRC read, {len(ask) - len(fetched)} left "
              f"for later, {len(merged)} groups merged")
        return {'fetched': len(fetched), 'pending': len(ask) - len(fetched),
                'merged': [{'keep': k, 'others': o} for k, o in merged]}

    def is_radio_uri(self, uri):
        """A live stream: http(s) or tunein, and neither a downloadable episode
        (a bare Radio France mp3 is http too) nor a 'web:' media. Asked of the
        CANONICAL uri — a 'web:' item plays under a signed http url."""
        u = str(uri or '')
        return (u.startswith(('http:', 'https:', 'tunein:'))
                and not self._is_spoken_uri(u) and not webmedia.is_web_uri(u))

    # Radio play limit: the mirror of the pre-roll skip. A stream never ends, so a
    # radio set to N seconds (Track.play_limit_s, edited in its details) is moved
    # on from by o2m once it has PLAYED that long. The check reads Mopidy's own
    # playback position rather than trusting a wall clock, so a pause does not
    # count; and a token per tlid makes a replay of the same entry restart the
    # count instead of running two checks side by side.
    def arm_play_limit(self, tlid, uri):
        if tlid is None or not self.is_radio_uri(uri):
            return
        secs = self.dbHandler.get_play_limit(uri)
        if not secs:
            return
        token = object()
        self._play_limit_tokens[tlid] = token
        print(f"Play limit: {uri} moves on after {secs} s")
        self._play_limit_later(tlid, token, secs * 1000, secs)

    def _play_limit_later(self, tlid, token, limit_ms, delay_s):
        t = threading.Timer(delay_s, self._play_limit_check, args=(tlid, token, limit_ms))
        t.daemon = True
        t.start()

    def _play_limit_check(self, tlid, token, limit_ms):
        if self._play_limit_tokens.get(tlid) is not token:
            return                                   # replayed since: a newer check owns it
        try:
            pb = self.mopidyHandler.playback
            state = pb.get_state()
            if state == 'stopped' or pb.get_current_tlid() != tlid:
                self._play_limit_tokens.pop(tlid, None)
                return
            left = limit_ms - (pb.get_time_position() or 0)
            if left <= 1000 and self.is_filling():
                # Not in the middle of a fill: the next track may be about to go.
                self._play_limit_later(tlid, token, limit_ms, 2)
                return
            if state == 'paused' or left > 1000:
                self._play_limit_later(tlid, token, limit_ms,
                                       30 if state == 'paused' else max(left / 1000, 1))
                return
            self._play_limit_tokens.pop(tlid, None)
            print(f"Play limit reached (tlid {tlid}): next track")
            # o2m moving on is not a skip (see _mark_interrupted).
            self._mark_interrupted()
            pb.next()
        except Exception as e:
            print(f"_play_limit_check: {e}")

    # A Spotify track that fails to load stays PLAYING at 0:00, in silence.
    # gst-plugin-spotify (the Pi's spotifyaudiosrc) sometimes gets a 403 or a
    # 404 from Spotify's CDN ("GStreamer error: Forbidden" / "Resource not
    # found" in Mopidy's log); Mopidy reports nothing else, never moves on,
    # and asking for the same track again plays it. That second ask is what
    # this does: 2 attempts, then the next track.
    START_STALL_S = 8
    START_RETRIES = 2

    def arm_start_watch(self, tlid, played_uri):
        if tlid is None or not str(played_uri or '').startswith('spotify:'):
            return
        prev = self._start_watch.get(tlid)
        restarts = prev[1] if prev else 0
        token = object()
        self._start_watch[tlid] = (token, restarts)
        t = threading.Timer(self.START_STALL_S, self._start_watch_check, args=(tlid, token))
        t.daemon = True
        t.start()

    def _start_watch_check(self, tlid, token):
        entry = self._start_watch.get(tlid)
        if not entry or entry[0] is not token:
            return                                   # restarted since: a newer check owns it
        restarts = entry[1]
        try:
            pb = self.mopidyHandler.playback
            if pb.get_state() != 'playing' or pb.get_current_tlid() != tlid:
                self._start_watch.pop(tlid, None)    # paused, stopped or moved on: not ours
                return
            if (pb.get_time_position() or 0) >= 1000:
                self._start_watch.pop(tlid, None)    # it plays
                return
            self._mark_interrupted()                 # o2m restarting it is not a skip
            if restarts < self.START_RETRIES:
                self._start_watch[tlid] = (token, restarts + 1)
                print(f"tlid {tlid} stuck at 0:00 for {self.START_STALL_S} s: playing it again")
                pb.play(tlid=tlid)
            else:
                self._start_watch.pop(tlid, None)
                print(f"tlid {tlid} still stuck at 0:00 after {restarts} restarts: next track")
                pb.next()
        except Exception as e:
            print(f"_start_watch_check: {e}")

    def _is_spoken_uri(self, uri):
        return bool(uri and self._SPOKEN_URI_RE.search(str(uri)))

    def _spoken_type_for_uri(self, uri, length_ms=None):
        """Classify spoken content (podcast+/youtube URI) as 'info' or 'podcast' when
        the box context is lost. Resolution order:
          1. HERITAGE — the type of the box whose data references this feed ('info'
             wins over 'podcast': actuality is the stronger claim).
          2. DURATION — short (< 20 min) → 'info', long → 'podcast' (live only; old
             stats have no duration).
          3. Fallback → 'podcast' (generic spoken; at least out of the music flow)."""
        try:
            # Accepts a 'podcast+<feed>#<guid>' uri OR a bare feed url: the catalogue
            # warmup classifies a whole feed at once and passed the bare url, which
            # silently skipped the box heritage below and tagged every info episode
            # as a generic podcast.
            # 'web:<media url>' too: a box line may name the media directly rather
            # than the page that holds it, and the heritage lookup below works on
            # whatever string the box actually contains.
            uri = webmedia.media_url(uri) if webmedia.is_web_uri(uri) else uri
            if 'podcast+' in uri or (uri or '').startswith('http'):
                raw = uri.split('podcast+', 1)[1] if 'podcast+' in uri else uri
                feed = re.sub(r'[?&]max_results=\d+', '', raw.split('#')[0]).strip().rstrip('/')
                if feed:
                    found = None
                    for b in Box.select().where(Box.data.contains(feed)):
                        if b.option_type == 'info':
                            return 'info'
                        if b.option_type == 'podcast':
                            found = 'podcast'
                    if found:
                        return found
        except Exception:
            pass
        try:
            if length_ms and int(length_ms) < 20 * 60 * 1000:
                return 'info'
        except Exception:
            pass
        return 'podcast'

    # Auto Filling playlist
    def _new_discovery_boxes(self):
        """The DISCOVERY 'new' boxes — those carrying the newrecent/newnotcompleted
        directives (e.g. 'Nouveautés'), i.e. the real "new inbox". Excludes ad-hoc
        'new'-tagged mood boxes ('0 Party'/'0 Chill') whose Spotify playlists must
        never be edited. get_box_by_option_type('new') can't be used — it returns a
        RANDOM 'new' box."""
        out = []
        for b in (self.dbHandler.get_boxes_by_option_type('new') or []):
            d = getattr(b, 'data', '') or ''
            if 'newrecent' in d or 'newnotcompleted' in d:
                out.append(b)
        return out

    def _new_discovery_playlists(self):
        """All spotify:playlist uris across the discovery 'new' boxes (ToListen,
        Shazam, …) — the editable inboxes a 'new' track can come from."""
        seen, out = set(), []
        for b in self._new_discovery_boxes():
            for line in (getattr(b, 'data', '') or '').split('\n'):
                line = line.strip()
                if line.startswith('spotify:playlist:') and line not in seen:
                    seen.add(line)
                    out.append(line)
        return out

    def _new_target_box(self):
        """Canonical discovery box (first), or any 'new' box as a fallback."""
        boxes = self._new_discovery_boxes()
        if boxes:
            return boxes[0]
        allnew = self.dbHandler.get_boxes_by_option_type('new') or []
        return allnew[0] if allnew else None

    def _new_target_playlist(self):
        """The canonical 'new' editable playlist uri for the ADD (ToListen perso)."""
        box = self._new_target_box()
        return self.get_spotify_playlist_from_box(box) if box else ''

    def _incoming_playlist(self):
        """The Spotify playlist behind the install's `incoming` box ('' if none):
        a spotify:playlist line, or the first entry of an m3u holding one."""
        box = self.dbHandler.get_box_by_option_type('incoming')
        if not box:
            return ''
        link = self.get_spotify_playlist_from_box(box)
        if link:
            return link
        if 'm3u' in (box.data or ''):
            try:
                playlist = self.mopidyHandler.playlists.lookup(box.data.strip())
                if playlist and playlist.tracks and 'spotify:playlist' in playlist.tracks[0].uri:
                    return playlist.tracks[0].uri
            except Exception as e:
                print(f"_incoming_playlist m3u lookup error: {e}")
        return ''

    def _track_in_playlist(self, track_uri, playlist_uri):
        """Whether a Spotify playlist really holds this track (live read; False on
        any doubt, so a removal is never attempted blind)."""
        try:
            if 'spotify:track:' not in track_uri or 'spotify:playlist:' not in playlist_uri:
                return False
            return bool(self.spotifyHandler.is_track_in_playlist(
                self.username, track_uri.split(':')[2], playlist_uri.strip().split(':')[2]))
        except Exception:
            return False

    def _trash_playlist(self):
        """The Spotify playlist behind the install's `trash` box ('' if none)."""
        box = self.dbHandler.get_box_by_option_type('trash')
        return self.get_spotify_playlist_from_box(box) if box else ''

    def _leave_incoming(self, stat, uri, from_type, track_name):
        """Skipped out of Incoming: removed from it, copied to the trash playlist,
        status 'trash'. Only when the track is really IN Incoming — its status says
        'incoming' long after a manual tidy-up moved it elsewhere, and that tidy-up
        is the user's answer, not something a skip should overrule."""
        incoming = self._incoming_playlist()
        if not incoming or 'spotify:track' not in uri[0]:
            return
        if not self._track_in_playlist(uri[0], incoming):
            return
        if not self.remove_spotify_playlist(incoming, uri):
            return
        print(f"Leaving Incoming (skipped): {stat.uri}")
        # 'trash', not back to 'new': a track returned to 'new' could be promoted
        # straight back (the log guard at promotion stops that too).
        stat.option_type = 'trash'
        self._log_playlist_change(uri[0], incoming, 'remove', from_type, 'trash', track_name)
        trash = self._trash_playlist()
        if trash:
            result = self.autofill_spotify_playlist(trash, uri)
            if result and result != 'already in':
                self._log_playlist_change(uri[0], trash, 'add', from_type, 'trash', track_name)

    def _remove_from_new_playlists(self, uri, exclude_uri, from_type, track_name):
        """Transfer, not duplicate: remove a promoted track from EVERY discovery-'new'
        playlist that actually CONTAINS it (ToListen, Shazam, …) — tied to where the
        'new' track really lives, robust to several editable inboxes. Only removes
        where present (is_track_in_playlist), skips the playlist just added to
        (exclude_uri, library case); non-editable playlists fail silently."""
        try:
            if not uri or 'spotify:track' not in uri[0]:
                return
            track_id = uri[0].split(':')[2]
            for pl in self._new_discovery_playlists():
                if exclude_uri and pl == exclude_uri:
                    continue
                pid = pl.split(':')[2]
                try:
                    inside = self.spotifyHandler.is_track_in_playlist(self.username, track_id, pid)
                except Exception:
                    inside = False
                if not inside:
                    continue
                res = self.remove_spotify_playlist(pl, uri)
                if res:
                    self._log_playlist_change(uri[0], pl, 'remove', from_type, 'new', track_name)
        except Exception as e:
            print(f"_remove_from_new_playlists error: {e}")

    def remove_spotify_playlist(self, playlist_uri,uri):
        # Defensive: strip control chars and whitespace, then delegate to SpotifyHandler normalizer
        try:
            if isinstance(playlist_uri, str):
                playlist_uri = playlist_uri.replace("\r", "").replace("\n", "").strip()
                # remove stray '#015' artifacts if present
                playlist_uri = playlist_uri.replace("#015", "").strip()

            # delegate to SpotifyHandler which already normalizes playlist id and tracks
            print(f"Trying remove from playlist uri {playlist_uri} - tracks {uri}")
            return self.spotifyHandler.remove_tracks_playlist(playlist_uri, uri)
        except Exception as val_e:
            print(f"Erreur removing from playlist: {val_e}")        



    # Auto Filling playlist 
    def autofill_spotify_playlist0(self, playlist_uri,uri):
        try: 
            #Toadd : test if writable
            print(f"Autofill, playlist_uri : {playlist_uri} uri : {uri}")
            if 'spotify:playlist' in playlist_uri and ('spotify:track' in uri[0]) :
                playlist_id = playlist_uri.split(":")[2]
                track_id = uri[0].split(":")[2]
                if self.spotifyHandler.is_track_in_playlist(self.username,track_id,playlist_id) == False:
                    print (f"Auto Filling playlist with self.username: {self.username}, playlist: {playlist_uri}, track.uri: {uri}")
                    result = self.spotifyHandler.sp.user_playlist_add_tracks(self.username, playlist_id, uri)
                else: result = 'already in'
                return (result)
        except Exception as val_e: 
            print(f"Erreur : {val_e}")

    # Auto Filling playlist 
    # ── Radio now-playing + auto-save ────────────────────────────────────────
    def start_radio_watcher(self):
        """Spawn the background radio watcher (once)."""
        if getattr(self, '_radio_watcher_started', False):
            return
        self._radio_watcher_started = True
        import threading
        threading.Thread(target=self._radio_watch_loop, daemon=True).start()

    def _radio_watch_loop(self):
        """While a radio stream is playing, poll its now-playing metadata. When the
        current track changes, the PREVIOUS one just finished on air ("terminé en
        lecture") → if it's a music radio and discover_level ≥ radio_save_min_dl,
        auto-save it to the library."""
        import time as _t
        _t.sleep(20)  # let startup settle
        while True:
            try:
                playing = False
                try:
                    playing = (self.mopidyHandler.playback.get_state() == 'playing')
                except Exception:
                    playing = False
                if not playing:
                    # Genuinely stopped → clear pending state (no finish to save).
                    self._radio_np = None
                    self._radio_last_key = None
                    self._radio_last_meta = None
                else:
                    np = self.radio_now_playing()
                    if np and np.get('key'):
                        self._radio_np = np
                        if np['key'] != self._radio_last_key:
                            # Track changed → the previous track played through to its end.
                            prev = self._radio_last_meta
                            if prev and prev.get('is_music'):
                                try:
                                    self._on_radio_track_finished(prev)
                                except Exception as e:
                                    print(f"radio auto-save error: {e}", flush=True)
                            self._radio_last_key = np['key']
                            self._radio_last_meta = np
                    # else: still playing but a transient metadata fetch failed
                    # (network blip / rate limit) → KEEP the pending key/meta so the
                    # in-progress track's finish isn't lost on the next real change.
            except Exception as e:
                print(f"_radio_watch_loop error: {e}")
            _t.sleep(self.radio_poll_sec)

    def _rf_station_for_uri(self, uri):
        """(station_id|None, is_music, full_name, logo_url, live_enum|None) for a Radio France stream
        URI, else None. Matches the EXACT stream slug (…/<slug>-hifi.aac) — not a
        substring — so 'monpetitfranceinter' ≠ 'franceinter'."""
        if not uri or 'radiofrance' not in uri.lower():
            return None
        tail = uri.lower().split('?')[0].rsplit('/', 1)[-1]
        for suf in ('.aac', '.mp3', '.ogg'):
            if tail.endswith(suf):
                tail = tail[:-len(suf)]
        for suf in ('-hifi', '-midfi', '-lofi', '-hbr', '-lbr'):
            if tail.endswith(suf):
                tail = tail[:-len(suf)]
        st = self._RF_STATIONS.get(tail)
        if not st:
            return None
        return (st[0], st[1], st[2], self._RF_LOGOS.get(tail, ''), self._RF_LIVE_ENUM.get(tail))

    _RF_LIVEMETA_GAP_S = 10 * 60   # how long a finished livemeta step may still stand for now

    def _rf_livemeta(self, sid):
        """Current on-air track for a Radio France station via the livemeta API."""
        import urllib.request, json, time
        try:
            req = urllib.request.Request(f'https://api.radiofrance.fr/livemeta/pull/{sid}',
                                         headers={'User-Agent': 'Mozilla/5.0'})
            d = json.load(urllib.request.urlopen(req, timeout=6))
        except Exception as e:
            print(f"_rf_livemeta({sid}) error: {e}")
            return None
        steps = d.get('steps') or {}
        now = int(time.time())
        cur = None
        for s in steps.values():
            if s.get('title') and s.get('start', 0) <= now <= s.get('end', 10 ** 12):
                cur = s
                break
        if not cur:
            # No exact window match → the most recent titled step, but only across
            # a gap between two steps (a jingle, a flash). The feed can FREEZE for
            # hours: on 2026-10-18 France Inter's still ended at 03:00 at 09:00,
            # and its last step was shown as what was on air.
            titled = [s for s in steps.values() if s.get('title')
                      and s.get('end', 0) >= now - self._RF_LIVEMETA_GAP_S]
            cur = max(titled, key=lambda s: s.get('start', 0)) if titled else None
        if not cur:
            return None
        # embedType 'song' = a real music track; anything else (expression, …) is a
        # show/segment. Artist/album only make sense for songs.
        kind = 'song' if (cur.get('embedType') or '').lower() == 'song' else 'show'
        if kind == 'song':
            artist = (cur.get('authors') or (cur.get('highlightedArtists') or [''])[0]
                      or cur.get('performers') or '').strip()
            album = (cur.get('titreAlbum') or '').strip()
        else:
            # A show: the item is the episode, the programme goes on the album line.
            artist = ''
            album = (cur.get('titleConcept') or '').strip()
            if album == (cur.get('title') or '').strip():
                album = ''
        # Radio France 'visual' is sometimes a full URL (songs) and sometimes a bare
        # UUID (shows) that we can't turn into an image URL — keep only usable URLs.
        vis = str(cur.get('visual') or '')
        if not vis.startswith('http'):
            vis = ''
        return {'title': (cur.get('title') or '').strip(), 'artist': artist, 'album': album,
                'kind': kind,
                'key': cur.get('stepId') or cur.get('uuid') or f"{artist}-{cur.get('title')}",
                'visual': vis, 'source': 'radiofrance'}

    def radio_now_playing(self):
        """Current track on the active radio. Radio France stations → livemeta API;
        any other radio → ICY stream title (get_stream_title, 'Artist - Title')."""
        try:
            cur = self.mopidyHandler.playback.get_current_track()
        except Exception:
            cur = None
        uri = getattr(cur, 'uri', '') if cur else ''
        # "Is this a radio?" was asked of the uri MOPIDY reports, and an 'web:'
        # media reports a signed CDN url — which starts with http, so a replay
        # from a web page was answered as a live stream: the header looked for an
        # ICY title and the item was presented as a station. The question belongs
        # to the canonical uri, where 'web:' is plainly not a stream.
        canonical = self.get_spotify_uri(uri)
        if webmedia.is_web_uri(canonical):
            return None
        if not uri or not (uri.startswith('http') or uri.startswith('tunein:')):
            return None
        # Friendly station name (kept visible in the UI even when a song plays).
        station = (getattr(cur, 'name', '') or '')
        if station.startswith('http') or station.startswith('tunein:'):
            station = ''
        st = self._rf_station_for_uri(uri)
        if st:
            sid, is_music, name, logo, live_enum = st
            meta = self._rf_livemeta(sid) if sid else None
            if not (meta and meta.get('title')) and live_enum and self._rf_api_key:
                # livemeta has nothing covering now: ask the OpenAPI's live grid.
                meta = rf.live_now(self._rf_api_key, live_enum)
            if not (meta and meta.get('title')):
                # Known station but no usable live item → still surface the station name.
                meta = {'title': '', 'artist': '', 'album': '', 'kind': 'radio', 'visual': '',
                        'key': 'station:' + name, 'source': 'radiofrance'}
            meta['is_music'] = is_music
            meta['station'] = name   # full sub-station name (e.g. 'FIP Groove')
            meta['station_logo'] = logo   # brand-logo fallback cover (repli 1)
            return meta
        # Fallback: ICY stream title (other Icecast/Shoutcast radios).
        try:
            title = self.mopidyHandler.playback.get_stream_title()
        except Exception:
            title = None
        if title:
            artist, sep, track = title.partition(' - ')
            if sep:
                return {'title': track.strip(), 'artist': artist.strip(), 'album': '', 'kind': 'song',
                        'key': title, 'is_music': True, 'source': 'icy', 'station': station,
                        'station_logo': ''}
            return {'title': title.strip(), 'artist': '', 'album': '', 'kind': 'song',
                    'key': title, 'is_music': True, 'source': 'icy', 'station': station,
                    'station_logo': ''}
        # Non-RF stream with no ICY → at least show the stream/station name.
        if station:
            return {'title': '', 'artist': '', 'album': '', 'kind': 'radio', 'visual': '',
                    'key': 'station:' + station, 'source': 'stream', 'station': station,
                    'station_logo': ''}
        return None

    def _on_radio_track_finished(self, meta):
        """A music-radio track just played through. Three discover_level tiers:
          - lower third (DL < 10/3 ≈ 3.3): no tracking at all;
          - middle third (10/3 ≤ DL < 20/3 ≈ 6.7): DB only (record the stat);
          - upper third (DL ≥ 20/3): DB + add to the 'new' playlist."""
        frac = (self.discover_level or 0) / 10.0
        if frac < 1.0 / 3.0:
            return  # tier 1 — no tracking
        title = (meta.get('title') or '').strip()
        if not title:
            return
        to_playlist = frac >= 2.0 / 3.0  # tier 3 → playlist too; tier 2 → DB only
        self._save_radio_track((meta.get('artist') or '').strip(), title, to_playlist=to_playlist)

    def _save_radio_track(self, artist, title, to_playlist=True):
        """Resolve a radio track to Spotify and record it in the DB as a 'new' track
        played once through (always). When `to_playlist` (upper DL tier), also add it
        to the canonical 'new' playlist (ToListen). Returns the resolved uri or None."""
        query = (artist + ' ' + title).strip()
        try:
            res = self.spotifyHandler.search_music(query, limit=5)
        except Exception as e:
            print(f"radio save: search error for {query!r}: {e}")
            return None
        tracks = (res or {}).get('tracks') or []
        if not tracks:
            print(f"radio save: no Spotify match for {query!r}")
            return None
        top = tracks[0]
        uri = top['uri']
        # DB tracking (tiers 2 & 3): record as a 'new' track completed once.
        self._record_new_once(uri, top)
        if not to_playlist:
            print(f"radio save: {query!r} → {uri} recorded in DB (tier 2, no playlist)", flush=True)
            return uri
        # Upper tier (DL ≥ 2/3, to_playlist=True): also log the listen in stats_raw as a
        # track play, so radio plays feed the raw stats like a normal completed track
        # (Radio France HTTP streams never reach the track_playback_ended stats path).
        # Restricted to this tier per the 3-tier design (lower/middle tiers don't log raw).
        try:
            self.update_stat_raw(uri)
        except Exception as e:
            print(f"radio save: stats_raw log error: {e!r}", flush=True)
        # Playlist (tier 3): add to the canonical 'new' playlist (ToListen) via the
        # EXACT same path as the manual editor (POST /api/track_playlist) —
        # add_tracks_playlist → sp.playlist_add_items — which is proven to work, plus
        # the local DB mirror (save_playlist_track) so the track shows as in-playlist
        # immediately. The old autofill_spotify_playlist used sp.user_playlist_add_tracks
        # with self.username (the streaming account, not the playlist owner) → 403/refused.
        playlist, added = '', None
        try:
            playlist = (self._new_target_playlist() or '').strip()  # defensive: never a trailing \r
            print(f"radio save: target 'new' playlist = {playlist!r}", flush=True)
            if playlist:
                pid = playlist.split(':')[-1]
                # Dedup against the LOCAL mirror (reliable) rather than a Spotify
                # is_track_in_playlist READ, which 403s/429s under the shared-token
                # rate limits and — in the old autofill path — raised and aborted the
                # whole add. The mirror is populated by save_playlist_track below and
                # by the manual editor, so it reflects what we've added.
                already = False
                try:
                    already = uri in set(self.dbHandler.get_playlist_track_uris(pid))
                except Exception:
                    already = False
                if already:
                    added = 'already in (mirror)'
                else:
                    added = self.spotifyHandler.add_tracks_playlist(self.username, playlist, [uri])
                    try:
                        self.dbHandler.save_playlist_track(pid, uri)
                    except Exception as e:
                        print(f"radio save: local playlist mirror error: {e!r}", flush=True)
        except Exception as e:
            print(f"radio save: playlist add error: {e!r}", flush=True)
        if playlist and added:
            print(f"radio save: {query!r} → {uri} recorded in DB + added to {playlist} ({added})", flush=True)
        elif playlist:
            print(f"radio save: {query!r} → {uri} recorded in DB but NOT added to "
                  f"{playlist} (Spotify write failed/refused)", flush=True)
        else:
            print(f"radio save: {query!r} → {uri} recorded in DB (no 'new' playlist configured)", flush=True)
        return uri

    def _record_new_once(self, uri, tinfo):
        """Persist a stat identical to a first complete play: option_type 'new'
        (never downgrading a stronger existing type), one completed read."""
        stat = self.dbHandler.get_stat_by_uri(uri)
        if stat is None:
            stat = self.dbHandler.create_stat(uri)
        if stat is None:
            return
        try:
            if not getattr(stat, 'name', None):
                stat.name = tinfo.get('name')
            if not getattr(stat, 'duration_ms', None) and tinfo.get('length'):
                stat.duration_ms = int(tinfo['length'])
        except Exception:
            pass
        rate = 1.0  # heard through to the end on the radio
        prev_count = stat.read_count or 0
        if prev_count <= 1:
            stat.read_end = rate
        else:
            stat.read_end = ((stat.read_end * prev_count) + rate) / (prev_count + 1)
        stat.read_count = prev_count + 1
        stat.read_count_end = (stat.read_count_end or 0) + 1
        stat.last_read_date = datetime.datetime.now(datetime.timezone.utc)
        stat.username = self.username
        # Only set 'new' when unset — never downgrade a promoted/rejected status.
        if not stat.option_type or stat.option_type in ('', 'normal'):
            stat.option_type = 'new'
        try:
            stat.save()
        except Exception as e:
            print(f"radio save: stat save error: {e}")

    def autofill_spotify_playlist(self, playlist_uri,uri):
        try: 
            #Toadd : test if writable
            print(f"Autofill, playlist_uri : {playlist_uri} uri : {uri}")
            if 'spotify:playlist' in playlist_uri and ('spotify:track' in uri[0]) :
                playlist_id = playlist_uri.split(":")[2]
                track_id = uri[0].split(":")[2]
                if self.spotifyHandler.is_track_in_playlist(self.username,track_id,playlist_id) == False:
                    print (f"Auto Filling playlist with self.username: {self.username}, playlist: {playlist_uri}, track.uri: {uri}")
                    result = self.spotifyHandler.sp.user_playlist_add_tracks(self.username, playlist_id, uri)
                else: result = 'already in'
                return (result)
        except Exception as val_e: 
            print(f"Erreur : {val_e}")
            
#   THRESHOLDS MANAGEMENT

    #Threshold NEW : stopping playing and autofilling new tracks (add_tracks or autofill)
    #discover_level = 5 : read_count_end>=3
    @staticmethod
    def _is_new_box(box):
        """A box whose fill add_tracks runs through the `new` REMOVE filter."""
        return getattr(box, 'option_type', '') == 'new'

    def _not_new_anymore(self, stat):
        """Whether a track with this Track row no longer belongs in a `new` fill:
        skipped once, already classified out of `new`, or played past the
        promotion threshold. ONE definition, read by both places that apply it —
        add_tracks' REMOVE filter (after the add) and the AUTO news bucket's pool
        (before the pick, _auto_bucket_from_box) — so the two cannot drift."""
        return bool(
            (stat.skipped_count or 0) > 0
            or stat.option_type in ('trash', 'hidden', 'library', 'incoming')
            or self.threshold_playing_count_new((stat.read_count_end or 0) - 1, self.discover_level))

    def threshold_playing_count_new(self,read_count_end,discover_level):
        # Complete plays before a 'new' track is promoted (→ incoming / library).
        # Gentler slope (/4) so the "3 plays" plateau spans DL 5–8 instead of DL7
        # dropping to 2 — loosens the incoming inflow at high discover levels.
        # Effective (ceil): DL0-4→4-5, DL5-8→3, DL9-10→2.
        threshold = (17 - discover_level) / 4.0
        return float(read_count_end) >= threshold

    #Threshold FAVORITES : for adding or removing tracks to favorites (autofill)
    #discover_level = 5 : read_count_end>=12 // if float(read_count_end) >= ((11-discover_level)*2):
    def threshold_adding_favorites(self,stat,discover_level):
        result = False
        ratio = 1+(1-discover_level/20)
        print (f"Favorite test Ratio:{ratio}")
        #if stat.option_type=="library" and (stat.read_end > self.avg_stats['favorites']['read_end']) and (stat.read_count >= self.avg_stats['favorites']['read_count']): 
        if (stat.option_type=="library" 
            and (stat.read_end*stat.read_count > ratio*float(self.avg_stats['favorites']['read_end'])*float(self.avg_stats['favorites']['read_count'])) 
            and (stat.read_end > ratio*float(self.avg_stats['favorites']['read_end'])) 
            and (stat.read_count > ratio*float(self.avg_stats['favorites']['read_count'])) 
            and (stat.read_count >= self.avg_stats['favorites']['read_count'])) : 
            result=True
        return result
    
    def threshold_removing_favorites(self,stat,discover_level):
        result = False
        if stat.option_type=="favorites" and (stat.read_end < self.avg_stats['favorites']['read_end']) and (stat.read_count >= self.avg_stats['favorites']['read_count']): 
            result=True
        return result

    #Threshold INCOMING : leaving Incoming on skips (see _leave_incoming)
    def threshold_leave_incoming(self, stat):
        """At least two skips, and at least one skip for every two complete plays.
        Meant to act at the margin — filing Incoming is a manual job. Relative to
        the completions, so a track that earned its promotion (3+ full plays) is
        not thrown out by two skips in a row; two skips against two completions is
        enough. Unlike the old rule it ignores read_end averages, which flagged a
        track with zero skips. Checked on a skip, after skipped_count moved."""
        skips = stat.skipped_count or 0
        return skips >= 2 and 2 * skips >= (stat.read_count_end or 0)

    #Threshold TRACK PLAYLIST : removing a track from a playlist if too many skip
    def threshold_remove_track_playlist(self,stat,discover_level):
        """A library/hidden track leaves the playlist it was played from (and goes
        to the trash playlist) when skips clearly dominate: at least 3, and at
        least twice its complete plays. Never a liked track.

        It used to compare the track's lifetime completion with the category
        AVERAGE (read_end < avg, read_count >= avg): half the library sits below
        an average by construction, so 327 tracks were one skip from the trash —
        17 of them liked, 110 played to the end 5 times or more — and it trashed
        'Au revoir mon amour' (15 complete plays) and 'Ginger Bread' (liked).
        Replayed over the 26 non-Incoming trashings logged May–Sept 2026, this
        rule keeps 7 (all clear rejections) and spares the other 19."""
        if stat.option_type not in ("library", "hidden") or stat.liked:
            return False
        skips = stat.skipped_count or 0
        return skips >= 3 and skips >= 2 * (stat.read_count_end or 0)

#   MISC FUNCTIONS
    # Appelle ou rappelle la fonction de recommandation pour allonger la tracklist et poursuivre la lecture de manière transparente
    def update_tracks(self):
        print("should update tracks")

    # Pour le debug, print en console dans le détail les boxs détectés et retirés
    # TODO : Déplacer dans la partie NFCreader, plus très utile ici ?
    def pretty_print_nfc_data(self, addedCards, removedCards):
        print("-------")
        print("NFC TAGS CHANGED!")
        print(
            "COUNT : \n     ADDED : {}  \n     REMOVED : {} ".format(
                len(addedCards), len(removedCards)
            )
        )
        print("ACTIONS : ")
        print(
            "     ADDED : {} \n     REMOVED : {}".format(
                [x.reader + " : " + x.id for x in addedCards],
                [x.reader + " : " + x.id for x in removedCards],
            )
        )

        print("CURRENT CARDS ACTIVED : ")
        for key, card in self.activecards.items():
            print("     Reader : {} with card : {} ".format(key, card.id))
        print("-------")
