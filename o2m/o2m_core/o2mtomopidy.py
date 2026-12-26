"""The engine: which boxes are on, what fills the tracklist, what a play teaches.

`O2mToMopidy` is assembled from the mixins of `o2m_core/engine/`, one per domain; this
file keeps its settings and its construction. A box's `option_type` is one of library,
favorites, new, incoming, hidden, trash, podcast, info, radio.
"""

import threading

from o2m_core.engine.resolve import ResolveMixin
from o2m_core.engine.dials import DialsMixin
from o2m_core.engine.activation import ActivationMixin
from o2m_core.engine.ordering import OrderingMixin
from o2m_core.engine.fill import FillMixin
from o2m_core.engine.basic import BasicMixin
from o2m_core.engine.channels import ChannelsMixin
from o2m_core.engine.spoken import SpokenMixin
from o2m_core.engine.playback import PlaybackMixin
from o2m_core.engine.picks import PicksMixin
from o2m_core.engine.stats import StatsMixin
from o2m_core.engine.filing import FilingMixin
from o2m_core.engine.nearby import NearbyMixin
from o2m_core.engine.radio import RadioMixin
from o2m_core.dbhandler import DatabaseHandler
from o2m_core.fairlock import FairRLock
from o2m_core.fillprogress import FillProgress
from o2m_core.spotifyhandler import SpotifyHandler


class O2mToMopidy(ResolveMixin,
                  DialsMixin,
                  ActivationMixin,
                  OrderingMixin,
                  FillMixin,
                  BasicMixin,
                  ChannelsMixin,
                  SpokenMixin,
                  PlaybackMixin,
                  PicksMixin,
                  StatsMixin,
                  FilingMixin,
                  NearbyMixin,
                  RadioMixin):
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
        self._asked = {}   # tlids added by hand (Play now / Play next), see origin.py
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
