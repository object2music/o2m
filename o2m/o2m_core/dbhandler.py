import math
import logging, pprint, datetime, random, json, re as _re, threading, time, unicodedata as _unicodedata

from peewee import IntegrityError, fn, JOIN
from playhouse.migrate import SqliteDatabase, SqliteMigrator
from playhouse.reflection import generate_models, print_model
from playhouse.shortcuts import model_to_dict, dict_to_model


from o2m_core import virtualbox
from o2m_core import boxdirectives
from o2m_core import boximage
from o2m_core import tvcast
from o2m_core import episodeid
import functools
import operator
from o2m_core.dbstate import DbState
import hashlib
from o2m_core.o2mmodels import (
    Box, Track, Stats_Raw, PlaylistLog, db, ChannelVideo,
    Album, Artist, Genre, TrackArtist, AlbumArtist, ArtistGenre,
    TrackGenre, AlbumGenre, TagFeature,
    Playlist, PlaylistTrack, AlbumTrack, CacheMeta,
    RfTaxonomy, PodcastChannel, EpisodeTaxonomy, OfflineRequest, BoxImage,
    OfflineClaim, LocalFile,
    TrackAlias, DuplicateDismissed,
    setup_database,
    probe_reachable,
)

# ── Genre normalization ────────────────────────────────────────────────────────

_GENRE_NOISE = frozenset({
    'seen live', 'favorites', 'favourite', 'favourites', 'love', 'loved',
    'my favorite', 'favourite albums', 'favourite songs', 'my favourites',
    'wishlist', 'to buy', 'owned',
    'good', 'best', 'awesome', 'cool', 'great', 'amazing', 'beautiful',
    'perfect', 'classic', 'all', 'under 2000',
    'american', 'british', 'english', 'german', 'swedish', 'norwegian',
    'japanese', 'australian', 'canadian', 'irish', 'scottish', 'italian', 'spanish',
    'female vocalists', 'male vocalists',
    'various artists', 'unknown', 'albums i own', 'check', 'spotify',
})
_GENRE_NOISE_RE = _re.compile(r'^\d+s?$')

# ── Spoken content: the uri shapes the heart can reach ─────────────────────────

# `_is_spoken_uri` (o2mtomopidy) is the authority on what counts as spoken; this
# is the same list as prefixes, because a LIKE is what a query can ask. Kept here
# rather than imported to avoid a cycle, and deliberately a prefix list: a browse
# row is chosen by what the uri STARTS with, never by a regex over 80k rows.
SPOKEN_URI_PREFIXES = ('podcast+', 'youtube:video:', 'yt:', 'web:', 'xp:')


def _uri_starts_with_any(prefixes):
    """A peewee expression matching any of `prefixes`, OR-ed."""
    cond = None
    for p in prefixes:
        c = Track.uri.startswith(p)
        cond = c if cond is None else (cond | c)
    return cond


def _spoken_source_label(uri):
    """Where a spoken item comes from, when no channel names it."""
    u = str(uri or '')
    if u.startswith('youtube:') or u.startswith('yt:'):
        return 'YouTube'
    if u.startswith('web:') or u.startswith('xp:'):
        host = u.split(':', 1)[1]
        host = host.split('//', 1)[-1].split('/', 1)[0]
        return host[4:] if host.startswith('www.') else host
    return ''


def _normalize_genre(name):
    """Lowercase, strip accents, replace hyphens with spaces, collapse whitespace."""
    n = name.lower().strip()
    n = _unicodedata.normalize('NFKD', n)
    n = ''.join(c for c in n if not _unicodedata.combining(c))
    n = n.replace('-', ' ')
    return ' '.join(n.split())


_RF_STATION_LABELS = {
    'FRANCECULTURE': 'France Culture', 'FRANCEINTER': 'France Inter',
    'FRANCEINFO': 'France Info', 'FRANCEMUSIQUE': 'France Musique',
    'MOUV': 'Mouv', 'FIP': 'FIP',
}


def _is_noise_genre(name):
    return name in _GENRE_NOISE or bool(_GENRE_NOISE_RE.match(name))
from peewee import IntegrityError as PeeweeIntegrityError

'''
Database & Tables creation
Used only one time from the terminal
Usage :
python3
>>> import dbhandler
>>> dbhandler.create_tables()
>>> quit()
'''

CACHE_TTL = {'track': 30, 'artist': 7, 'album': 30, 'playlist': 7, 'album_track': 100}  # days

def create_tables():
    with db:
        db.create_tables([Box, Track, Stats_Raw, Album, Artist, Genre,
                          TrackArtist, AlbumArtist, ArtistGenre,
                          Playlist, PlaylistTrack])

# One migration run at a time: main.py builds a handler per start attempt, and each
# one built without a database leaves a thread behind, waiting for it.
_SCHEMA_LOCK = threading.Lock()


class DatabaseHandler():

    def __init__(self):
        self.log = logging.getLogger(__name__)
        self.log.info('DATABASE HANDLER INITIALIZATION')
        # Is the database reachable? On every instance that holds its own it is,
        # once, and nothing here is paid again. pi1 and pi2 read theirs over the
        # internet, and for them this is the difference between starting and not:
        # both calls below query, so a failure used to leave main.py's retry loop
        # sleeping ten seconds for ever and Flask never came up — a machine
        # holding every byte it needs, unable to play one of them.
        self.state = DbState(probe_reachable)
        # The probe first, because it is the cheap question: a 2s socket against
        # the host, where each of the calls below would instead pay
        # `db_connect_timeout` (15s by default) to learn the same thing. A
        # degraded start is then seconds rather than a minute, and an instance
        # whose database answers pays one socket connect, once, at startup.
        if not self.state.available():
            print("[DB] not reachable at startup: starting in degraded mode")
            self.boxs = []
            self._schema_ready = False
            self._catch_up_later()
            return
        try:
            with _SCHEMA_LOCK:
                setup_database()
        except Exception as e:
            # Not fatal, and deliberately not retried here: the schema is a
            # thing to catch up on when the link returns, not a reason to
            # refuse to start. Nothing below writes, so nothing can land on a
            # schema this process could not verify.
            self.state.note_failure(e)
            print(f"[DB] schema not verified, degraded mode: {e}")
        try:
            self.boxs = self.get_all_boxs()
            self.state.note_success()
        except Exception as e:
            self.state.note_failure(e)
            self.boxs = []
        self._schema_ready = not self.state.degraded
        if not self._schema_ready:
            self._catch_up_later()

    # ── the database's reachability ──────────────────────────────────────────

    def db_available(self):
        """Can the database be reached right now? Probes at most once a cadence.

        What the degraded paths ask before choosing to read the disk instead —
        and the reason the question is asked HERE and not by each of them: the
        verdict has to be shared, or the first caller's timeout is paid again by
        the next.
        """
        return self.state.available()

    def db_degraded(self):
        """Is the database KNOWN to be away? Never probes — a status line, a
        header or a log may read it as often as it likes."""
        return self.state.degraded

    def db_note_failure(self, exc=None):
        """A query just failed with what looks like an unreachable database."""
        self.state.note_failure(exc)

    def catch_up_schema(self):
        """Apply the migrations that were skipped because the link was down.

        A process that started degraded never verified the schema, so it must
        do it once the database answers — and before anything it writes lands
        on a schema it has not checked. Idempotent, and a no-op on the
        overwhelming case of a process that started normally.
        """
        if self._schema_ready or not self.db_available():
            return self._schema_ready
        try:
            with _SCHEMA_LOCK:
                setup_database()
            self._schema_ready = True
            self.boxs = self.get_all_boxs()
            self.state.note_success()
            print("[DB] schema verified after the link came back")
        except Exception as e:
            self.state.note_failure(e)
        return self._schema_ready

    def _catch_up_later(self, first_s=5, max_s=60):
        """Keep trying `catch_up_schema` in the background until it succeeds.

        Without it, an o2m started before its database (a first installation,
        where MySQL is still creating its files) never made its tables and
        answered 500 until someone restarted it.
        """
        def run():
            wait = first_s
            while not self.catch_up_schema():
                time.sleep(wait)
                wait = min(wait * 2, max_s)
        threading.Thread(target=run, name='schema-catch-up', daemon=True).start()

    #MISC Functions

    #Manage Podcasts url
    def podcast_uri_remove_max_results(self,uri):
        # Canonical podcast/episode URI: strip the feed-level ?max_results=N param so the
        # same episode (identified by its #guid) maps to ONE stat row, however it was played.
        # No-op for any URI without ?max_results= (radio/tunein http://, spotify, local…),
        # so non-podcast lookups are never altered.
        if not uri:
            return uri
        # Episode media files are keyed on the file itself: the '?project=' Radio
        # France appends identifies the calling app, not the episode, so keeping it
        # would split one episode's history the day it changes. Live streams keep
        # their query — it can carry a real parameter.
        if '?' in uri and uri.split('?', 1)[0].lower().endswith(('.mp3', '.m4a')):
            return uri.split('?', 1)[0]
        if "?max_results=" not in uri:
            return uri
        if "http://" in uri:
            uri = uri.replace("http://", "https://")
        uri1 = uri.split("?max_results=")
        if "#" in uri1[1]:
            uri2 = uri1[1].split("#")
            track_uri = str(uri1[0]) + "#" + str(uri2[1])
        else:
            track_uri = str(uri1[0])
        return track_uri

    #BOX
    def create_box(self, uid, media_url):
        try:
            self.log.info('Creating Box with uid : {} and media url {}'.format(uid, media_url))
            print('Creating Box with uid : {} and media url {}'.format(uid, media_url))
            # box = Box(uid=uid)
            # response = box.save()
            box = Box.create(uid=uid)
            print(box)
            return box
            # if response == 1:
            #     self.log.info('Box created : {}'.format(box))
            #     return box
            # else:
            #     print('error')
            #     print(response)
        except IntegrityError as err:
            self.log.error(err)
    
    def get_all_boxs(self):
        query = Box.select()
        return self.transform_query_to_list(query)

    def box_exists(self, uid):
        return Box.select().where(Box.uid == uid).exists()

    def new_box(self, uid):
        """Create an empty box with the given uid. Unlike create_box, lets
        IntegrityError propagate — callers must check box_exists first."""
        return Box.create(uid=uid)

    def delete_box(self, uid):
        """Delete one box. Returns the number of rows removed (0 = unknown uid)."""
        return Box.delete().where(Box.uid == uid).execute()

    def count_boxes_referencing(self, uid):
        """How many OTHER boxes cascade-include this one via a 'box:<uid>' line.
        Those lines keep working (the cascade skips unknown uids) but the user
        deserves to know the include will go dead."""
        return (Box.select()
                .where((Box.uid != uid) & (Box.data.contains('box:' + uid)))
                .count())

    def resolve_uris(self, uris):
        """Batch-resolve data-line uris to display names, cache-only (never hits
        Spotify). Returns {uri: {'name', 'kind', 'sub'}}; unresolved uris are absent."""
        out = {}
        for uri in uris:
            if not isinstance(uri, str):
                continue
            try:
                if uri.startswith('spotify:track:'):
                    t = Track.get_or_none(Track.uri == uri)
                    if t and t.name:
                        out[uri] = {'name': t.name, 'kind': 'track', 'sub': None}
                elif uri.startswith('spotify:album:'):
                    a = Album.get_or_none(Album.id == uri.rsplit(':', 1)[1])
                    if a and a.name:
                        out[uri] = {'name': a.name, 'kind': 'album', 'sub': a.artist_name}
                elif uri.startswith('spotify:artist:'):
                    a = Artist.get_or_none(Artist.id == uri.rsplit(':', 1)[1])
                    if a and a.name:
                        out[uri] = {'name': a.name, 'kind': 'artist', 'sub': None}
                elif uri.startswith('spotify:playlist:'):
                    p = Playlist.get_or_none(Playlist.id == uri.rsplit(':', 1)[1])
                    if p and p.name:
                        out[uri] = {'name': p.name, 'kind': 'playlist', 'sub': None}
                elif uri.startswith('box:'):
                    b = Box.get_or_none(Box.uid == uri[4:])
                    if b:
                        out[uri] = {'name': b.description or b.uid, 'kind': 'box',
                                    'sub': b.option_type}
                elif uri.startswith(('web:', 'xp:')):
                    # Two different things wear this prefix, and the editor shows
                    # both: a box line names a PAGE (registered as a web channel
                    # when it was first read), while a line naming a single media
                    # is a Track like any episode. Ask for the page first — it is
                    # the shape a person types — then fall back to the item.
                    # Look the row up under the CURRENT spelling: a legacy
                    # 'xp:' line still plays, so it should still be named, and
                    # the rows it points at were migrated to 'web:'.
                    target = uri.split(':', 1)[1]
                    uri_key = 'web:' + target
                    host = ''
                    try:
                        from urllib.parse import urlparse
                        host = (urlparse(target).hostname or '')
                        if host.startswith('www.'):
                            host = host[4:]      # not lstrip(): it strips CHARACTERS,
                                                 # and would turn wired.com into ired.com
                    except Exception:
                        pass
                    ch = PodcastChannel.get_or_none(PodcastChannel.id == target)
                    if ch and (ch.title or '').strip():
                        out[uri] = {'name': ch.title.strip(), 'kind': 'web', 'sub': host}
                    else:
                        t = (Track.get_or_none(Track.uri == uri_key)
                             or Track.get_or_none(Track.uri == uri))
                        if t and t.name:
                            out[uri] = {'name': t.name, 'kind': 'web', 'sub': host}
            except Exception as err:
                self.log.error(f'resolve_uris: {uri}: {err}')
        return out

    def find_box_by_uid(self, uid):
        """The stored box with this uid, or None — WITHOUT creating one.

        `get_box_by_uid` below opens a box for any uid it does not know, which is
        right where it comes from (an unseen NFC tag IS a new box) and wrong
        everywhere else. Every read-only path — displaying the name of the box
        that owns a track, testing existence — asks this one instead."""
        if not uid:
            return None
        results = self.transform_query_to_list(Box.select().where(Box.uid == uid))
        return results[0] if results else None

    def get_box_by_uid(self, uid):
        #self.log.info('searching for box : {} '.format(uid))
        # A virtual object's uid (obj:<uri>, see o2m_core/virtualbox.py) is not a
        # box and must never become one: it reaches here through the uid-keyed
        # paths — /api/track_info resolving the owner of the playing track, most
        # quietly — and the auto-create below would open a junk row per tap on a
        # mosaic tile.
        if virtualbox.is_virtual(uid):
            return None
        box = self.find_box_by_uid(uid)
        if box is not None:
            return box
        return self.create_box('mopidy_box', '')

    def get_boxes_pinned(self):
        #results = Box.select().where(Box.favorite == 1).get()
        results = list(Box.select().where(Box.favorite == 1).order_by(Box.description).dicts())
        #results = list(Box.select().where(Box.favorite == 1).order_by(Box.description.desc()).dicts())
        if len(results) > 0:
            return results
        else:
            return []

    def get_boxes_all(self):
        """Every stored box, pinned or not, named first then by name — what the
        box editor's Browse > Your boxes offers to include (box:<uid>). An NFC
        tag that was never pinned is a box too, and is often what one includes."""
        try:
            rows = list(Box.select().dicts())
        except Exception as e:
            self.log.error(f"get_boxes_all: {e}")
            return []
        rows.sort(key=lambda b: (not (b.get('description') or '').strip(),
                                 (b.get('description') or b.get('uid') or '').lower()))
        return rows

    def get_box_by_data(self, data):
        self.log.info(f'searching for box with data: {data}')
        query = Box.select().where(Box.data == data)
        results = self.transform_query_to_list(query)
        if len(results) > 0:
            return results[0] 

    def get_box_by_option_type(self, option_type):
        #self.log.info(f'searching for box with option_type: {option_type}')
        query = Box.select().where(Box.option_type == option_type)
        results = self.transform_query_to_list(query)
        if len(results) > 0:
            r = random.randint(0, len(results)-1)
            return results[r]

    def get_news_source_box(self):
        """The `new` box an AUTO mix draws its news bucket from, at random among
        those that hold something for the tracklist. A `tv:` box typed `new`
        resolves to no track, so drawing it left the whole bucket empty."""
        boxes = [b for b in self.get_boxes_by_option_type('new')
                 if not tvcast.is_tv_box(b.data)]
        return random.choice(boxes) if boxes else None

    def get_boxes_by_option_type(self, option_type):
        """All boxes with this option_type (deterministic list — unlike
        get_box_by_option_type which returns a RANDOM one)."""
        return self.transform_query_to_list(
            Box.select().where(Box.option_type == option_type))

    def get_box_by_data_contains(self, needle):
        """Return the first box whose data field contains `needle` (e.g. 'auto:library')."""
        query = Box.select().where(Box.data.contains(needle))
        results = self.transform_query_to_list(query)
        if len(results) > 0:
            return results[0]
        return None

    def get_media_box(self, uid):
        results = self.get_box_by_uid(uid)
        if len(results > 0):
            box = results[0]
            return box.data
    
    def box_exists(self, uid):
        if len(Box.select().where(Box.uid == uid)) > 0:
            return True
        else:
            return False

    def transform_query_to_list(self, query):
        boxs = []
        for box in query:
            boxs.append(box)
        return boxs

    #STATS
    def create_stat(self, uri):
        uri = self.podcast_uri_remove_max_results(uri)
        try:
            stat = Track.create(uri=uri)
            return stat
        except IntegrityError as err:
            # Course (stat_exists/create concurrents, ex. paused+ended du même
            # podcast) : la ligne vient d'être insérée ailleurs → on la récupère
            # au lieu de renvoyer None (ce None faisait crasher le thread WSListener)
            self.log.error(err)
            return self.get_stat_by_uri(uri)
    
    def get_all_stats(self):
        query = Track.select()
        return self.transform_query_to_list(query)
    
    def get_stat_by_uri(self, uri):
        # Match the canonical (no ?max_results) URI OR the raw one, so lookups work whether
        # or not the row has been migrated yet (safe rollout on un-migrated DBs).
        canon = self.podcast_uri_remove_max_results(uri)
        if canon != uri:
            query = Track.select().where((Track.uri == canon) | (Track.uri == uri))
        else:
            query = Track.select().where(Track.uri == uri)
        results = self.transform_query_to_list(query)
        if len(results) > 0:
            #print (results[0])
            return results[0] 
    
    '''def get_stat_by_data(self, data):
        self.log.info(f'searching for stat with data: {data}')
        query = Track.select().where(Track.data == data)
        results = self.transform_query_to_list(query)
        if len(results) > 0:
            return results[0] '''

    def get_end_stat(self, uri):
        end = 0
        results = self.get_stat_by_uri(uri)
        if results:
            end = results.read_end
        return end

    def get_pos_stat(self, uri):
        pos = 0
        results = self.get_stat_by_uri(uri)
        if results:
            pos = results.read_position
        return pos

    
    def stat_exists(self, uri):
        canon = self.podcast_uri_remove_max_results(uri)
        if canon != uri:
            q = Track.select().where((Track.uri == canon) | (Track.uri == uri))
        else:
            q = Track.select().where(Track.uri == uri)
        return len(q) > 0

    def get_avg_stat(self, option_type='', column='read_end'):
        if option_type != '':
            query = Track.select(fn.AVG(getattr(Track, column))).where(Track.option_type == option_type).scalar()
        else:
            query = Track.select(fn.AVG(getattr(Track, column))).scalar()
        #results = self.transform_query_to_list(query)
        return query

    # ── Popularity score (stats_v2) ──────────────────────────────────────────────
    def get_completion_prior(self):
        """Cohort completion mean over *played* tracks (read_count_end >= 1).

        Used as the Bayesian prior in the popularity score. Restricting to played
        tracks avoids the 0.5-default contamination from never-played tracks, which
        otherwise drags the global AVG(read_end) toward the median."""
        try:
            val = (Track.select(fn.AVG(Track.read_end))
                   .where(Track.read_count_end >= 1).scalar())
            return float(val) if val is not None else None
        except Exception as e:
            print(f"get_completion_prior error: {e}")
            return None

    def recompute_popularity(self, chunk_size=500):
        """Recompute Track.popularity for every track and persist it in batch.

        Pure scoring lives in src.popularity; this method only wires the cohort
        prior, iterates the table and bulk-updates rows whose score changed.
        Non-music content (podcasts/infos/radios) is left unscored (NULL).
        Returns the number of tracks updated. Cheap enough to run on demand or
        on a periodic TTL."""
        from o2m_core.popularity import compute_popularity, is_scorable, DEFAULT_PRIOR_COMPLETION
        prior = self.get_completion_prior() or DEFAULT_PRIOR_COMPLETION
        now = datetime.datetime.utcnow()
        updated = 0
        batch = []

        # Aux signals computed once (not per-row): first-play anchor (novelty) from
        # stats_raw, and playlist-membership count (endorsement).
        first_seen, pl_count = {}, {}
        try:
            for r in db.execute_sql("SELECT uri, MIN(read_date) FROM stats_raw "
                                    "WHERE uri LIKE %s GROUP BY uri", ('spotify:track:%',)):
                first_seen[r[0]] = r[1]
        except Exception as e:
            print(f"recompute_popularity first_seen error: {e}")
        try:
            # Only playlists still in the library endorse a track: one that left the
            # library is no longer drawn from, so it must not keep crediting either.
            # LEFT JOIN + IS NULL: a link whose playlist row is unknown, or never
            # assessed, still counts (see Playlist.in_library).
            for r in db.execute_sql(
                    "SELECT pt.track_uri, COUNT(DISTINCT pt.playlist_id) "
                    "FROM playlisttrack pt "
                    "LEFT JOIN playlist p ON p.id = pt.playlist_id "
                    "WHERE p.in_library IS NULL OR p.in_library <> 0 "
                    "GROUP BY pt.track_uri"):
                pl_count[r[0]] = r[1]
        except Exception as e:
            print(f"recompute_popularity playlist_count error: {e}")

        def _flush(rows):
            if not rows:
                return 0
            try:
                Track.bulk_update(rows, fields=[Track.popularity])
                return len(rows)
            except Exception as e:
                print(f"recompute_popularity flush error: {e}")
                return 0

        for t in Track.select():
            if is_scorable(t.uri, t.option_type):
                new = round(compute_popularity(
                    t.read_end, t.read_count, t.read_count_end, t.skipped_count,
                    last_read_date=t.last_read_date, liked=t.liked,
                    option_type=t.option_type, disliked=t.disliked, prior_completion=prior,
                    first_played_at=first_seen.get(t.uri),
                    playlist_count=pl_count.get(t.uri, 0), now=now), 4)
            else:
                new = None  # non-music: leave unscored
            # Only persist rows whose score actually changed (cheap re-runs).
            if new != t.popularity:
                t.popularity = new
                batch.append(t)
            if len(batch) >= chunk_size:
                updated += _flush(batch)
                batch = []
        updated += _flush(batch)

        try:
            self.set_cache_meta('popularity_at', updated or 1)
        except Exception:
            pass
        print(f"recompute_popularity: {updated} tracks scored (prior={round(prior, 3)})")
        return updated

    def recompute_popularity_if_stale(self, ttl_hours=24):
        """Recompute popularity only if the last run is older than ttl_hours (or never).
        A cheap ~daily refresh keeps the time-varying terms (recency, and later the
        add-novelty term) current without a per-selection cost. Returns True if it ran."""
        try:
            _, updated = self.get_cache_meta('popularity_at')
            if updated is not None:
                if isinstance(updated, (int, float)):
                    updated = datetime.datetime.utcfromtimestamp(updated)
                age_h = (datetime.datetime.utcnow() - updated).total_seconds() / 3600.0
                if age_h < ttl_hours:
                    return False  # still fresh
        except Exception as e:
            print(f"recompute_popularity_if_stale check error: {e}")
        self.recompute_popularity()
        return True

    #STATS_RAW
    def clear_today_stats_raw(self):
        """Delete raw listening rows recorded since the start of the current day
        (00:00). The server runs in UTC and read_date/read_hour are stored in UTC,
        so 'today' is the UTC calendar day — consistent with the rest of the app."""
        start_of_day = datetime.datetime.now(datetime.timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0)
        deleted = Stats_Raw.delete().where(Stats_Raw.read_date >= start_of_day).execute()
        print(f"clear_today_stats_raw: {deleted} rows deleted (since {start_of_day.isoformat()})")
        return deleted

    # ── Podcast catalogue (channels + episodes-as-tracks + subject pivot) ──

    def upsert_podcast_channel(self, cid, kind, title='', url='', station='', image_url='', feed_url=''):
        """Register a podcast source (RSS feed or Radio France show)."""
        if not cid:
            return
        feed_url = feed_url or (cid if kind == 'rss' else '')
        # An existing row takes only the values this call actually has. Callers
        # that know one thing about a channel (its feed, discovered from the show
        # page) pass nothing else, and used to blank its title with it — which
        # took the show out of search (title_norm), Recto-Verso on 2026-10-10.
        update = {PodcastChannel.kind: kind,
                  PodcastChannel.cached_at: datetime.datetime.utcnow()}
        if title:
            update[PodcastChannel.title] = title
            update[PodcastChannel.title_norm] = _normalize_genre(title)[:255]
        for field, value in ((PodcastChannel.url, url), (PodcastChannel.station, station),
                             (PodcastChannel.image_url, image_url),
                             (PodcastChannel.feed_url, feed_url)):
            if value:
                update[field] = value
        try:
            PodcastChannel.insert({
                'id': cid, 'kind': kind, 'title': title or '',
                'title_norm': _normalize_genre(title or '')[:255],
                'url': url or '', 'station': station or '', 'image_url': image_url or '',
                'feed_url': feed_url,
                'cached_at': datetime.datetime.utcnow(),
            }).on_conflict(update=update).execute()
        except Exception as e:
            print(f"upsert_podcast_channel error: {e}")

    def find_episode_twin(self, key, name=None, day=None):
        """An episode already stored under ANOTHER uri.

        The same broadcast reaches us twice — once as an RSS item, once as a
        Radio France API episode — under two unrelated uris and two different
        audio files (their ITEMA ids differ). But both reference the same
        episode PAGE, and its numeric id is an exact join: the feed's <link> and
        the API's url end with it. Falls back to title + date, which is only
        trusted when unambiguous — a wrong pairing would fuse two distinct
        episodes and lose one's history."""
        if key:
            try:
                row = Track.select().where(Track.episode_key == str(key)).first()
                if row:
                    return row.uri
            except Exception:
                pass
        n = _re.sub(r'\s+', ' ', (name or '').strip()).lower()
        if not n or not day:
            return None
        try:
            rows = [t for t in Track.select().where(Track.published_at == day)
                    if _re.sub(r'\s+', ' ', (t.name or '').strip()).lower() == n]
            return rows[0].uri if len(rows) == 1 else None
        except Exception:
            return None

    def upsert_episodes(self, episodes, channel_id=None, option_type='podcast', dedup=False):
        """Store episodes as Track rows — the catalogue and the stats share that
        table by design. Existing rows keep their listening history: only the
        descriptive columns are filled, and never overwritten once set."""
        saved = 0
        for ep in episodes or []:
            uri = ep.get('uri')
            if not uri:
                continue
            try:
                uri = self.podcast_uri_remove_max_results(uri)
                if dedup and not self.stat_exists(uri):
                    twin = self.find_episode_twin(ep.get('key'), ep.get('name'), ep.get('day'))
                    if twin:
                        # Already known through the other source: keep that row and its
                        # history rather than opening a second one for the same episode.
                        if ep.get('taxonomies'):
                            self.link_episode_taxonomies(twin, ep['taxonomies'])
                        continue
                if not self.stat_exists(uri):
                    self.create_stat(uri)
                upd = {}
                row = self.get_stat_by_uri(uri)
                if row is None:
                    continue
                if not row.name and ep.get('name'):
                    upd[Track.name] = ep['name'][:512]
                if not row.duration_ms and ep.get('length'):
                    upd[Track.duration_ms] = int(ep['length'])
                if not row.published_at and ep.get('day'):
                    upd[Track.published_at] = ep['day']
                if not row.channel_id and channel_id:
                    upd[Track.channel_id] = channel_id
                if not row.episode_key and ep.get('key'):
                    upd[Track.episode_key] = str(ep['key'])
                # Only claim an unset/neutral type: never downgrade a promoted episode.
                if option_type and (not row.option_type or row.option_type in ('', 'new', 'normal')):
                    upd[Track.option_type] = option_type
                if upd:
                    Track.update(upd).where(Track.uri == uri).execute()
                saved += 1
                if ep.get('taxonomies'):
                    self.link_episode_taxonomies(uri, ep['taxonomies'])
            except Exception as e:
                print(f"upsert_episodes({uri}): {e}")
        return saved

    def link_episode_taxonomies(self, uri, taxonomy_ids):
        """An episode carries SEVERAL themes/tags, so the link is a pivot table —
        this is what answers 'rf:sujet:<subject>' from the DB."""
        rows = [{'track_uri': uri, 'taxonomy_id': t} for t in (taxonomy_ids or []) if t]
        if not rows:
            return
        try:
            EpisodeTaxonomy.insert_many(rows).on_conflict_ignore().execute()
        except Exception as e:
            print(f"link_episode_taxonomies error: {e}")

    def get_episodes_by_channel(self, channel_id, limit=50):
        """Cached episodes of one channel, newest first."""
        try:
            q = (Track.select(Track.uri)
                 .where((Track.channel_id == channel_id))
                 .order_by(Track.published_at.desc(), Track.uri)
                 .limit(limit))
            return [t.uri for t in q]
        except Exception as e:
            print(f"get_episodes_by_channel error: {e}")
            return []

    def count_episodes_by_channel(self, channel_id):
        """How many episodes that listing holds in all."""
        try:
            return Track.select().where(Track.channel_id == channel_id).count()
        except Exception as e:
            print(f"count_episodes_by_channel error: {e}")
            return 0

    def get_episodes_by_taxonomy(self, taxonomy_ids, limit=50):
        """Cached episodes carrying ANY of these subjects, newest first. A union,
        deliberately: the API intersects its filters, the local cache must not."""
        ids = [t for t in (taxonomy_ids or []) if t]
        if not ids:
            return []
        try:
            uris = [r.track_uri for r in
                    EpisodeTaxonomy.select(EpisodeTaxonomy.track_uri)
                    .where(EpisodeTaxonomy.taxonomy_id.in_(ids))]
            if not uris:
                return []
            q = (Track.select(Track.uri).where(Track.uri.in_(list(set(uris))))
                 .order_by(Track.published_at.desc(), Track.uri).limit(limit))
            return [t.uri for t in q]
        except Exception as e:
            print(f"get_episodes_by_taxonomy error: {e}")
            return []

    def purge_old_episodes(self, days=365):
        """Drop never-started episodes published longer than `days` ago. Anything
        ever listened to is kept: its row carries history and stats — and so is
        anything hearted, which is a trace of its own."""
        cutoff = (datetime.datetime.utcnow() - datetime.timedelta(days=days)).strftime('%Y-%m-%d')
        try:
            gone = [t.uri for t in Track.select(Track.uri).where(
                (Track.channel_id.is_null(False)) & (Track.published_at < cutoff)
                & (Track.read_count == 0) & (Track.read_position == 0)
                # A heart is the one trace that does not need a play behind it.
                # Everything else here is "never started", which a favourite may
                # legitimately be — kept for something one day, then dropped.
                & ((Track.liked != 1) | Track.liked.is_null()))]
            if not gone:
                return 0
            for i in range(0, len(gone), 500):
                chunk = gone[i:i + 500]
                EpisodeTaxonomy.delete().where(EpisodeTaxonomy.track_uri.in_(chunk)).execute()
                Track.delete().where(Track.uri.in_(chunk)).execute()
            print(f"purge_old_episodes: {len(gone)} episodes dropped (older than {days}d, never played)")
            return len(gone)
        except Exception as e:
            print(f"purge_old_episodes error: {e}")
            return 0

    def set_track_published(self, uri, published):
        """Record an episode's publication date (spoken content). Written once —
        the feed is the authority and the value never changes."""
        if not uri or not published:
            return
        try:
            uri = self.podcast_uri_remove_max_results(uri)
            (Track.update(published_at=str(published)[:32])
                  .where((Track.uri == uri)
                         & ((Track.published_at.is_null()) | (Track.published_at == '')))
                  .execute())
        except Exception as e:
            print(f"set_track_published error: {e}")

    def create_stat_raw(self, uri, read_time, read_hour, username):
        uri = self.podcast_uri_remove_max_results(uri)
        # read_time maps to the model's `read_date` TimestampField (there is no
        # `read_time` field — the old kwarg was silently dropped, so read_date fell
        # back to the field default). Passing it explicitly records the event time.
        stat_raw = Stats_Raw.create(uri=uri, read_date=read_time, read_hour=read_hour, username=username)
        # Remember WHERE in the play sequence this happened, so the selector can ask
        # "how much other music has gone by since?" and not only "how long ago?".
        try:
            Track.update(last_play_seq=stat_raw.id).where(Track.uri == uri).execute()
        except Exception as e:
            print(f"create_stat_raw(last_play_seq): {e}")
        return stat_raw

    def create_playlist_log(self, track_uri, playlist_uri, action, from_option_type=None, to_option_type=None, username=None, track_name=None, playlist_name=None):
        return PlaylistLog.create(
            event_date=datetime.datetime.now(datetime.timezone.utc),
            track_uri=track_uri,
            track_name=track_name,
            playlist_uri=playlist_uri,
            playlist_name=playlist_name,
            action=action,
            from_option_type=from_option_type,
            to_option_type=to_option_type,
            username=username,
        )

    def playlist_log_has(self, track_uri, playlist_uri, action):
        """Whether the audit log records this action on this track in this playlist."""
        try:
            return (PlaylistLog.select(PlaylistLog.track_uri)
                    .where((PlaylistLog.track_uri == track_uri)
                           & (PlaylistLog.playlist_uri == playlist_uri)
                           & (PlaylistLog.action == action))
                    .limit(1).count() > 0)
        except Exception as e:
            print(f"playlist_log_has error: {e}")
            return False

    def get_favorite_rows(self, spoken=False, limit=50, offset=0):
        """Favourites in the browser's row shape, music or spoken.

        Two notions of "favourite" coexist and the heart already merges them, so
        this does too: `liked` is what the heart sets (and what Spotify saved-tracks
        sync writes), `option_type='favorites'` is the lifecycle state the
        `o2m:favorites` pattern plays. Showing only one would hide rows the interface
        calls favourite.

        Spoken favourites are near-zero today — the heart writes `liked` for any uri,
        including an episode, so the row fills in as they are marked rather than
        needing a separate mechanism.

        The spoken side is every uri shape the heart can reach that is not a Spotify
        track (`SPOKEN_URI_PREFIXES`), not `podcast+` alone: a YouTube video and a
        `web:` page item are listened to, resumed and retired exactly like an
        episode, and a heart put on one was landing in no list at all."""
        try:
            cond = ((Track.liked == 1) | (Track.option_type == 'favorites'))
            cond = cond & (_uri_starts_with_any(SPOKEN_URI_PREFIXES) if spoken
                           else Track.uri.startswith('spotify:track:'))
            q = (Track.select(Track.uri, Track.name, Track.album_id, Track.channel_id)
                 .where(cond)
                 .order_by(Track.last_read_date.desc(), Track.uri)
                 .limit(limit + 1).offset(offset))
            rows = list(q)
            more = len(rows) > limit
            out = []
            for t in rows[:limit]:
                sub = ''
                if spoken:
                    if t.channel_id:
                        ch = PodcastChannel.get_or_none(PodcastChannel.id == t.channel_id)
                        sub = (ch.title or '') if ch else ''
                    # A feed names its channel; a bare video has nobody to name it,
                    # so say where it comes from rather than leave the line blank —
                    # that is the one thing the uri does tell.
                    sub = sub or _spoken_source_label(t.uri)
                elif t.album_id:
                    al = Album.get_or_none(Album.id == t.album_id)
                    sub = (al.artist_name or '') if al else ''
                out.append({'uri': t.uri, 'name': t.name or t.uri, 'sub': sub, 'image': ''})
            return out, more
        except Exception as e:
            print(f"get_favorite_rows: {e}")
            return [], False

    def get_favorite_episodes(self):
        """Every favourite episode for the export, last liked first: the same set
        as the Favourite episodes list (get_favorite_rows), with what a file needs.
        Raises on a database error: an empty export would read as "no favourites"."""
        cond = (((Track.liked == 1) | (Track.option_type == 'favorites'))
                & _uri_starts_with_any(SPOKEN_URI_PREFIXES))
        rows = list(Track.select().where(cond)
                    .order_by(Track.liked_at.desc(), Track.uri))
        ids = {t.channel_id for t in rows if t.channel_id}
        titles = ({c.id: c.title for c in PodcastChannel
                   .select(PodcastChannel.id, PodcastChannel.title)
                   .where(PodcastChannel.id << list(ids))} if ids else {})
        return [{'uri': t.uri, 'name': t.name or t.uri,
                 'channel': titles.get(t.channel_id) or _spoken_source_label(t.uri),
                 'type': t.option_type, 'published_at': t.published_at,
                 'duration_ms': t.duration_ms, 'liked_at': t.liked_at,
                 'read_count': t.read_count, 'episode_key': t.episode_key} for t in rows]

    def get_offline_item_meta(self, uris):
        """{uri: name, artist, album, length} for what a device is about to fetch
        with no tracklist row to read it from. A spoken item's artist is its channel."""
        uris = [u for u in uris if u]
        if not uris:
            return {}
        rows = list(Track.select(Track.uri, Track.name, Track.duration_ms,
                                 Track.album_id, Track.channel_id).where(Track.uri << uris))
        albums = {a.id: a.name for a in Album.select(Album.id, Album.name)
                  .where(Album.id << [t.album_id for t in rows if t.album_id])} \
            if any(t.album_id for t in rows) else {}
        channels = {c.id: c.title for c in PodcastChannel.select(PodcastChannel.id, PodcastChannel.title)
                    .where(PodcastChannel.id << [t.channel_id for t in rows if t.channel_id])} \
            if any(t.channel_id for t in rows) else {}
        artists = {r.track_uri: r.artist.name for r in TrackArtist
                   .select(TrackArtist.track_uri, Artist.name)
                   .join(Artist, on=(TrackArtist.artist_id == Artist.id), attr='artist')
                   .where((TrackArtist.track_uri << uris) & (TrackArtist.position == 0))}
        return {t.uri: {'name': t.name or '', 'length': t.duration_ms or 0,
                        'artist': artists.get(t.uri) or channels.get(t.channel_id) or '',
                        'album': albums.get(t.album_id) or ''} for t in rows}

    def get_recent_episode_rows(self, limit=50, offset=0):
        """The episodes actually LISTENED to, most recent first, in the browser's
        row shape.

        Played is not listened: a fill serves far more spoken items than anyone
        stays with, so a plain "recently played" list is mostly things that went by.
        The bar is half the episode — either a logged completion (`read_count_end`,
        only written past 90%) or a bookmark past the midpoint.

        `read_end` is deliberately NOT a criterion despite being the obvious column:
        it is a running average across every read, and its column default is 0.5, so
        it cannot tell a half-listened episode from one nothing ever touched.

        This is the nearest thing to a record of which episodes mattered — likes on
        episodes were being wiped by the Spotify reconciliation, and listening is the
        only trace that survived. The subtitle therefore carries what a person needs
        to recognise one: channel, when, how far in, how long."""
        from o2m_core import boxdirectives
        try:
            substantial = ((Track.read_count_end > 0)
                           | ((Track.duration_ms > 0)
                              & (Track.read_position >= Track.duration_ms / 2)))
            q = (Track.select(Track.uri, Track.name, Track.channel_id,
                              Track.last_read_date, Track.read_position,
                              Track.duration_ms, Track.read_count_end)
                 .where(Track.uri.startswith('podcast+')
                        & (Track.read_count > 0)
                        & Track.last_read_date.is_null(False)
                        & substantial)
                 .order_by(Track.last_read_date.desc(), Track.uri)
                 .limit(limit + 1).offset(offset))
            rows = list(q)
            more = len(rows) > limit
            chans, out = {}, []
            for t in rows[:limit]:
                if t.channel_id not in chans:
                    ch = PodcastChannel.get_or_none(PodcastChannel.id == t.channel_id)
                    chans[t.channel_id] = (ch.title or '') if ch else ''
                dur = t.duration_ms or 0
                pct = round(100.0 * t.read_position / dur) if (dur and t.read_position) else 0
                if t.read_count_end and pct < 90:
                    pct = 100          # a completion was logged; the bookmark lagged
                when = boxdirectives.to_local(t.last_read_date)
                bits = [chans[t.channel_id],
                        when.strftime('%d %b %H:%M') if when else '',
                        f"{min(pct, 100)}%" if pct else '',
                        f"{round(dur / 60000)} min" if dur else '']
                out.append({'uri': t.uri, 'name': t.name or t.uri,
                            'sub': ' · '.join(b for b in bits if b), 'image': ''})
            return out, more
        except Exception as e:
            print(f"get_recent_episode_rows: {e}")
            return [], False

    def backfill_last_play_seq(self):
        """Give every already-played track the sequence position of its last play.

        Without this the rotation-depth cooldown is inert on an existing install:
        last_play_seq is only written when a track ENDS, so on the day the column
        was added it protected 25 tracks out of 22,733 already played — 0.1%. The
        whole history is right there in stats_raw, which is why "no backfill needed"
        was the wrong call: the rule would have taken weeks of listening to mean
        anything, and would have silently let exactly the popular tracks it exists
        to slow down through.

        One statement, only touching rows that have no value yet, so it is safe to
        call again; a CacheMeta flag keeps it from re-scanning at every startup."""
        done, _ = self.get_cache_meta('backfill_last_play_seq')
        if done:
            return 0
        try:
            db.execute_sql("""
              UPDATE track t
                JOIN (SELECT uri, MAX(id) AS m FROM stats_raw
                      WHERE uri LIKE 'spotify:track:%%' GROUP BY uri) s ON s.uri = t.uri
                 SET t.last_play_seq = s.m
               WHERE t.last_play_seq IS NULL
            """)
            n = Track.select().where(Track.last_play_seq.is_null(False)).count()
            self.set_cache_meta('backfill_last_play_seq', 1)
            print(f"backfill_last_play_seq: {n} tracks now carry a play position")
            return n
        except Exception as e:
            print(f"backfill_last_play_seq: {e}")
            return 0

    def retire_finished_bookmarks(self):
        """Clear the resume position of spoken items that were finished.

        `update_stat_track` writes read_position on every report and, until now,
        never took it back: an item played to the end kept the position it ENDED
        at. `track_started_event` then seeks to read_position - 10s on the next
        start, so a finished bulletin replayed as its own last ten seconds and
        handed straight over to the next track — and, being read as a resume, it
        skipped the fresh-start ad-skip too. Measured before the repair: 3,718
        finished `info` rows carrying a bookmark, average 98.2% of the duration,
        many exactly equal to it.

        The rule itself is not new. The offline player has always retired the
        bookmark on completion, for this exact reason; only the server never did.
        This closes the asymmetry for rows that were written before it was fixed.

        Spoken only — resume is spoken-only (`_is_spoken_uri` guards it), and a
        music track legitimately ends carrying read_position == its own duration.
        Guarded by a CacheMeta flag, and idempotent anyway: it only touches rows
        that still carry a position."""
        done, _ = self.get_cache_meta('retire_finished_bookmarks')
        if done:
            return 0
        try:
            cond = ((Track.read_count_end > 0) & (Track.read_position > 0)
                    & (_uri_starts_with_any(SPOKEN_URI_PREFIXES)
                       | Track.uri.contains('proxycast.radiofrance.fr')
                       | Track.uri.contains('radiofrance-podcast.net')))
            n = Track.update(read_position=0).where(cond).execute()
            self.set_cache_meta('retire_finished_bookmarks', 1)
            print(f"retire_finished_bookmarks: {n} finished episodes can be replayed again")
            return n
        except Exception as e:
            print(f"retire_finished_bookmarks: {e}")
            return 0

    def realign_track_moods(self):
        """Put the categorical mood back in line with energy/valence.

        Since 2026-07-04 every write derives `mood` from the point
        (util.mood_from_energy_valence: the quadrant on Russell's circumplex),
        but rows written before kept the mood the tag vote gave them — so a
        track could sit in the energetic quadrant of the matrix and read
        'calm' in its details ("El Beach": e=0.64, v=0.39, mood calm).
        Measured on 2026-10-17: 155 of 41,515 rows with energy disagreed, 144
        of them unlocked. A locked row (mood_edited_at set) is left alone: its
        mood may have been chosen by hand, apart from the point.

        One statement, the quadrant rule written as SQL so both databases
        evaluate it the same way. Guarded by a CacheMeta flag."""
        done, _ = self.get_cache_meta('realign_track_moods')
        if done:
            return 0
        try:
            from peewee import Case
            v = fn.COALESCE(Track.valence, 0.5)
            derived = Case(None, [
                ((Track.energy > 0.5) & (v > 0.5), 'happy'),
                (Track.energy > 0.5, 'energetic'),
                (v > 0.5, 'calm'),
            ], 'dark')
            n = (Track.update(mood=derived)
                 .where(Track.energy.is_null(False)
                        & Track.mood_edited_at.is_null()
                        & (Track.mood.is_null() | (Track.mood != derived)))
                 .execute())
            self.set_cache_meta('realign_track_moods', 1)
            print(f"realign_track_moods: {n} moods now match their energy/valence")
            return n
        except Exception as e:
            print(f"realign_track_moods: {e}")
            return 0

    # ── Box pictures (o2m_core/boximage.py) ───────────────────────────────────

    def save_box_image(self, data, mime):
        """Store a checked picture and return its sha1. The same bytes twice
        are one row: the second upload only finds the first."""
        h = boximage.digest(data)
        if not BoxImage.select(BoxImage.sha1).where(BoxImage.sha1 == h).exists():
            BoxImage.insert({
                'sha1': h, 'mime': mime, 'data': data, 'size': len(data),
                'created_at': datetime.datetime.utcnow(),
            }).on_conflict_ignore().execute()
        return h

    def get_box_image(self, sha1):
        """(mime, bytes) or None."""
        row = BoxImage.get_or_none(BoxImage.sha1 == sha1)
        return (row.mime, bytes(row.data)) if row else None

    def sweep_box_images(self):
        """Delete the pictures no box points at any more, once past the grace
        period (an upload happens before the box is saved — or created). The
        references are read from every box, pinned or not, and a box that
        refers to a picture keeps it whatever instance wrote it. Returns the
        number deleted."""
        used = boximage.referenced(
            b.image_url for b in Box.select(Box.image_url).where(Box.image_url.is_null(False)))
        cutoff = datetime.datetime.utcnow() - datetime.timedelta(hours=boximage.ORPHAN_GRACE_HOURS)
        q = BoxImage.select(BoxImage.sha1).where(BoxImage.created_at < cutoff)
        stale = [r.sha1 for r in q if r.sha1 not in used]
        if stale:
            BoxImage.delete().where(BoxImage.sha1.in_(stale)).execute()
            print(f"[box_image] swept {len(stale)} unreferenced picture(s)")
        return len(stale)

    def recent_music_play_seq(self, limit=200):
        """Ids of the last `limit` MUSIC plays, ascending — the rotation ruler.

        Music only: 55% of stats_raw is podcasts, radios and box activations, and an
        evening of podcasts is not other music having gone by. Counting them would
        inflate the depth and lift the anti-repeat cooldown early, which is exactly
        the failure it exists to prevent.

        One query per fill, then bisect per candidate — cheaper than asking "how many
        plays since" once per track, which is the same question asked N times."""
        try:
            rows = db.execute_sql(
                "SELECT id FROM stats_raw WHERE uri LIKE 'spotify:track:%%' "
                "ORDER BY id DESC LIMIT %s", (int(limit),)).fetchall()
            return sorted(r[0] for r in rows)
        except Exception as e:
            print(f"recent_music_play_seq: {e}")
            return []

    def get_stat_raw_by_hour(self, read_hour, window=0, limit=1, uri_pattern='track:'):
        print (f"Get stat raw by hour {read_hour} {window} {limit} {uri_pattern}")
        # DISTINCT uri: Stats_Raw logs one row PER play, so a track played N times
        # in this hour-window otherwise gets N tickets in the random draw and
        # over-recurs (comfort-track bias). Dedup so each track counts once — the
        # popularity/cooldown weighting in _mood_pick then does the ranking.
        if window > 0:
            query = Stats_Raw.select(Stats_Raw.uri).where((Stats_Raw.read_hour.between(read_hour - window, read_hour + window))&(Stats_Raw.uri.contains(uri_pattern))).distinct().order_by(fn.Rand()).limit(limit)
        else:
            query = Stats_Raw.select(Stats_Raw.uri).where((Stats_Raw.read_hour == read_hour)&(Stats_Raw.uri.contains(uri_pattern))).distinct().order_by(fn.Rand()).limit(limit)
        results = self.transform_query_to_list(query)
        #print (results)
        if len(results) > 0:
            uris = [o.uri for o in results]
            return uris

    def get_stat_raw_by_hour1(self, read_hour, window=0, limit=1):
        if window > 0:
            query = Stats_Raw.select().where((Stats_Raw.read_hour.between(read_hour - window, read_hour + window))&(Stats_Raw.uri.contains("local"))).order_by(fn.Rand()).limit(limit)
        else:
            query = Stats_Raw.select().where((Stats_Raw.read_hour == read_hour)&(Stats_Raw.uri.contains("local"))).order_by(fn.Rand()).limit(limit)
        results = self.transform_query_to_list(query)
        if len(results) > 0:
            uris = [o.uri for o in results]
            return uris

    def get_uris_new_notread(self, limit=1):
        # Tracks tagged 'new', completed at least once, never skipped — no time constraint
        query = Track.select().where(
            (Track.uri % '%spotify:track%')
            & (Track.read_count_end >= 1)
            & (Track.skipped_count == 0)
            & (Track.option_type == 'new')
        ).order_by(fn.Rand()).limit(limit)
        results = self.transform_query_to_list(query)
        if results:
            uris = [o.uri for o in results]
            print(f"newnotcompleted:library {len(uris)} tracks")
            return uris
        return []

    def get_uris_newrecent(self, limit=10, days=60):
        """Spotify tracks from the user's LIBRARY that have never been played — the
        'newrecent:library' novelty source (auto-launch / nouveauté).

        Library membership is the signal, not cache recency: a track counts as
        library if it's a liked track (Track.liked == 1) OR belongs to a saved album
        (Album.saved == 1). This deliberately EXCLUDES albums merely browsed/searched
        (lazy backfill sets neither flag), so casual exploration doesn't pollute the
        novelty pool. Podcasts are excluded implicitly by the spotify:track filter.

        `days` is kept for signature compatibility but no longer constrains the query
        (the old cached_at window starved the pool — warmup caches library albums once,
        so their cached_at quickly ages out even though they're still fresh, unplayed
        library content).
        """
        saved_albums = Album.select(Album.id).where(Album.saved == 1)
        query = Track.select().where(
            (Track.uri % '%spotify:track%')
            & (Track.read_count == 0)
            & (Track.skipped_count == 0)
            & ((Track.liked == 1) | (Track.album_id.in_(saved_albums)))
        ).order_by(fn.Rand()).limit(limit)
        results = self.transform_query_to_list(query)
        if results:
            uris = [o.uri for o in results]
            print(f"newrecent:library {len(uris)} unplayed library tracks")
            return uris
        return []

    # Absolute position (ms) marking a "real engagement" with an episode. read_end is
    # unreliable for podcasts (duration unknown → it stays ~0), so progress is measured
    # by read_position, NOT by proportion.
    PODCAST_RESUME_POS_MS = 120000   # 2 minutes
    # What makes a video or a web-page item "long media", i.e. a podcast.
    LONG_MEDIA_MS = 600000           # 10 minutes

    def _unfinished_query(self, discover_level, with_info=False):
        # UNFINISHED podcast/video episodes, most worth resuming first. Eligibility +
        # ranking are driven by the absolute read_position (ms), which is the only
        # reliable progress signal for podcasts.
        skip_penalty = max(1, 8 - discover_level) * 86400  # seconds of recency lost per skip
        # Engagement (position ≥ 2 min) = a genuine resume → exempt from the skip penalty
        # so it ranks by recency (fixes Sismique/Védrine: the old read_end≥0.15 exemption
        # never fired because read_end stays ~0 for podcasts). Below 2 min, skips push it back.
        from peewee import Case
        RES = self.PODCAST_RESUME_POS_MS
        penalized_skips = Case(None, [(Track.read_position >= RES, 0)], Track.skipped_count)
        effective_recency = Track.last_read_date - (penalized_skips * skip_penalty)
        # Two families of long spoken media. Episodes are long by nature.
        episode = ((Track.uri % '%podcast+%')
                   # Radio France OpenAPI episodes are plain https mp3 URLs with no
                   # 'podcast+' marker, so they need their hosts listed explicitly or
                   # 'podcasts:unfinished' would silently ignore every one of them.
                   | (Track.uri % '%proxycast.radiofrance.fr%')
                   | (Track.uri % '%radiofrance-podcast.net%'))
        if not with_info:
            # An info-typed one is a bulletin and goes through the news window instead.
            episode = episode & (Track.option_type != "info")
        # A video (YouTube, a channel's uploads) or a page item (web:, Vimeo,
        # Dailymotion…) is only a podcast when it is LONG: the same scheme carries
        # songs and sound effects. Long = a known duration past LONG_MEDIA_MS, or,
        # when none was ever read, a position already past the resume mark.
        video = (((Track.uri % 'youtube:%') | (Track.uri % 'yt:%')
                  | (Track.uri % 'web:%') | (Track.uri % 'xp:%'))
                 & ((Track.duration_ms >= self.LONG_MEDIA_MS)
                    | (Track.duration_ms.is_null() & (Track.read_position >= RES))))
        return Track.select().where(
            (episode | video)
            # read_count_end == 0 → finished at least once = DONE, never re-served.
            & (Track.read_count_end == 0)
            & (Track.read_end < 0.9)
            & (Track.read_position > 0)
            # REPEATED EARLY-SKIP = rejection: started ≥2 times, never got past 2 min →
            # the user keeps dropping it, don't resurface it (a single early skip is
            # tolerated — could be accidental).
            & ~((Track.skipped_count >= 2) & (Track.read_position < RES))
            # An explicit dislike does in one gesture what the rule above needs
            # two skips to infer.
            & (Track.disliked == 0)
            & (Track.option_type != "library")
        ).order_by(effective_recency.desc())

    def unfinished_among(self, uris, discover_level=5):
        """Which of these uris are unfinished, the one most worth resuming first.
        Bulletins count: an item already in the list was chosen, whatever its type."""
        if not uris:
            return []
        query = self._unfinished_query(discover_level, with_info=True).where(Track.uri << list(uris))
        return [o.uri for o in query]

    def get_uris_podcasts_notread(self, limit=15, discover_level=5):
        # Resume pool of unfinished episodes and long videos.
        pool_size = min(max(limit, 1) * 4, 60)
        query = self._unfinished_query(discover_level).limit(pool_size)
        pool = [o.uri for o in self.transform_query_to_list(query)]
        # Left halfway in one feed and finished in another is finished.
        done = self.episodes_done(pool)
        pool = [u for u in pool if episodeid.item_key(u) not in done]
        if not pool:
            return []
        # DL-scaled stochastic pick over the recency-ranked pool (Efraimidis-Spirakis):
        # weight = exp(-rank * alpha), alpha = (10-DL)/10 * 0.7 → DL0 sharp (resume the
        # newest unfinished, alpha=0.7), DL5 moderate, DL10 alpha=0 → uniform (pure
        # hasard among unfinished episodes). Randomness grows linearly with DL.
        alpha = (10 - discover_level) / 10.0 * 0.7
        keyed = []
        for i, uri in enumerate(pool):
            w = math.exp(-i * alpha)
            keyed.append((random.random() ** (1.0 / max(w, 1e-9)), uri))
        keyed.sort(reverse=True)
        return [u for _, u in keyed[:limit]]

    # ─── Cache helpers ─────────────────────────────────────────────────────────

    def is_cache_fresh(self, cached_at, entity_type='track'):
        """Return True if *cached_at* is within the TTL for *entity_type*."""
        if cached_at is None:
            return False
        ttl_days = CACHE_TTL.get(entity_type, 30)
        if isinstance(cached_at, (int, float)):
            cached_at = datetime.datetime.utcfromtimestamp(cached_at)
        return (datetime.datetime.utcnow() - cached_at).days < ttl_days

    # ─── Artist cache ──────────────────────────────────────────────────────────

    def get_artist(self, artist_id):
        """Return Artist from cache, or None if missing/stale."""
        try:
            a = Artist.get_by_id(artist_id)
            if self.is_cache_fresh(a.cached_at, 'artist'):
                return a
        except Artist.DoesNotExist:
            pass
        return None

    def save_artist(self, artist_data):
        """Upsert an artist from a Spotify API artist dict.
        Never overwrites followed/followed_at flags."""
        if not artist_data or not artist_data.get('id'):
            return None
        artist_id = artist_data['id']
        images = artist_data.get('images') or []
        followers = artist_data.get('followers') or {}
        row = {
            'id':         artist_id,
            'uri':        artist_data.get('uri', f'spotify:artist:{artist_id}'),
            'name':       artist_data.get('name'),
            'popularity': artist_data.get('popularity'),
            'followers':  followers.get('total'),
            'image_url':  images[0]['url'] if images else None,
            'storage':    'sp',
            'cached_at':  datetime.datetime.utcnow(),
        }
        update_fields = {k: v for k, v in row.items() if k != 'id'}
        Artist.insert(row).on_conflict(action='update', update=update_fields).execute()
        if artist_data.get('genres'):
            self.save_artist_genres(artist_id, artist_data['genres'])
        return artist_id

    def mark_artist_followed(self, artist_id, followed_at=None):
        """Set followed=1 on an artist row (create it if needed)."""
        updates = {
            'followed':    1,
            'followed_at': followed_at or datetime.datetime.utcnow(),
        }
        Artist.insert({**updates, 'id': artist_id}).on_conflict(
            action='update', update=updates,
        ).execute()

    def mark_artist_unfollowed(self, artist_id):
        """Clear followed=0 on an artist row (no-op if the row doesn't exist)."""
        Artist.update(followed=0, followed_at=None).where(Artist.id == artist_id).execute()

    def get_followed_artist_ids(self):
        """Return list of artist IDs where followed=1."""
        return [a.id for a in Artist.select(Artist.id).where(Artist.followed == 1)]

    def save_artist_genres(self, artist_id, genres):
        """Upsert normalized genre list and link them to *artist_id*."""
        for genre_name in genres:
            n = _normalize_genre(genre_name)
            if not n or _is_noise_genre(n):
                continue
            genre, _ = Genre.get_or_create(name=n)
            try:
                ArtistGenre.insert(
                    {'artist_id': artist_id, 'genre_id': genre.id}
                ).on_conflict_ignore().execute()
            except Exception:
                pass

    def get_artist_genres(self, artist_id):
        """Return list of genre name strings for *artist_id*."""
        rows = (Genre
                .select()
                .join(ArtistGenre, on=(Genre.id == ArtistGenre.genre_id))
                .where(ArtistGenre.artist_id == artist_id))
        return [g.name for g in rows]

    def save_track_genres(self, track_uri, tags_wc):
        """Persist [(tag_name, weight)] for a track (from track.getTopTags). Normalizes names."""
        for tag_name, weight in tags_wc:
            n = _normalize_genre(tag_name)
            if not n or _is_noise_genre(n):
                continue
            genre, _ = Genre.get_or_create(name=n)
            try:
                TrackGenre.insert({'track_uri': track_uri, 'genre_id': genre.id, 'weight': weight}
                                  ).on_conflict_replace().execute()
            except Exception:
                pass

    def save_album_genres(self, album_id, tags_wc):
        """Persist [(tag_name, weight)] for an album (from album.getTopTags). Normalizes names."""
        for tag_name, weight in tags_wc:
            n = _normalize_genre(tag_name)
            if not n or _is_noise_genre(n):
                continue
            genre, _ = Genre.get_or_create(name=n)
            try:
                AlbumGenre.insert({'album_id': album_id, 'genre_id': genre.id, 'weight': weight}
                                  ).on_conflict_replace().execute()
            except Exception:
                pass

    def get_track_genres(self, track_uri):
        """Return [(name, weight)] for a track, or [] if not cached."""
        try:
            rows = (Genre
                    .select(Genre.name, TrackGenre.weight)
                    .join(TrackGenre, on=(Genre.id == TrackGenre.genre_id))
                    .where(TrackGenre.track_uri == track_uri))
            return [(r.name, r.trackgenre.weight) for r in rows]
        except Exception:
            return []

    def get_album_genres(self, album_id):
        """Return [(name, weight)] for an album, or [] if not cached."""
        try:
            rows = (Genre
                    .select(Genre.name, AlbumGenre.weight)
                    .join(AlbumGenre, on=(Genre.id == AlbumGenre.genre_id))
                    .where(AlbumGenre.album_id == album_id))
            return [(r.name, r.albumgenre.weight) for r in rows]
        except Exception:
            return []

    def get_tracks_without_mood(self, limit=50):
        """Return [(uri, track_name, artist_name, album_name, album_id), ...] for tracks that
        have a name but no mood yet (mood IS NULL), ordered by most-listened first.
        Tracks marked mood='_' (no Last.fm data found) are excluded.
        Falls back to album.artist_name when the artist row is missing from the artist table."""
        try:
            rows = db.execute_sql("""
                SELECT t.uri, t.name,
                       COALESCE(a.name, al.artist_name) AS artist_name,
                       al.name AS album_name,
                       al.id   AS album_id
                FROM track t
                JOIN trackartist ta ON ta.track_uri = t.uri AND ta.position = 0
                LEFT JOIN artist a ON a.id = ta.artist_id
                LEFT JOIN album al ON al.id = t.album_id
                WHERE t.mood IS NULL
                  AND t.mood_edited_at IS NULL
                  AND t.name IS NOT NULL
                  AND COALESCE(a.name, al.artist_name) IS NOT NULL
                ORDER BY t.read_count_end DESC
                LIMIT %s
            """, (limit,))
            return [(r[0], r[1], r[2], r[3], r[4]) for r in rows]
        except Exception as e:
            print(f"get_tracks_without_mood error: {e}")
            return []

    def count_tracks_without_mood(self):
        """Return count of tracks with no mood data (NULL only, excludes '_' sentinel).
        Uses the same logic as get_tracks_without_mood (COALESCE artist fallback)."""
        try:
            row = db.execute_sql("""
                SELECT COUNT(DISTINCT t.uri)
                FROM track t
                JOIN trackartist ta ON ta.track_uri = t.uri AND ta.position = 0
                LEFT JOIN artist a ON a.id = ta.artist_id
                LEFT JOIN album al ON al.id = t.album_id
                WHERE t.mood IS NULL
                  AND t.mood_edited_at IS NULL
                  AND t.name IS NOT NULL
                  AND COALESCE(a.name, al.artist_name) IS NOT NULL
            """).fetchone()
            return row[0] if row else 0
        except Exception as e:
            print(f"count_tracks_without_mood error: {e}")
            return -1

    def get_sentinel_tracks_with_artist_genres(self, limit=50):
        """Return [(uri, track_name, artist_name, album_name, album_id)] for tracks with mood='_'
        whose primary artist now has genres in ArtistGenre — eligible for a retry."""
        try:
            rows = (
                Track.select(Track.uri, Track.name, Artist.name.alias('artist_name'),
                             Album.name.alias('album_name'), Album.id.alias('album_id'))
                .join(TrackArtist, on=(Track.uri == TrackArtist.track_uri))
                .join(Artist, on=(TrackArtist.artist_id == Artist.id))
                .join(ArtistGenre, on=(ArtistGenre.artist_id == Artist.id))
                .switch(Track)
                .join(Album, JOIN.LEFT_OUTER, on=(Track.album_id == Album.id))
                .where(
                    (Track.mood == '_') &
                    Track.mood_edited_at.is_null() &
                    Track.name.is_null(False) &
                    Artist.name.is_null(False) &
                    (TrackArtist.position == 0)
                )
                .order_by(Track.read_count_end.desc())
                .limit(limit)
                .namedtuples()
            )
            return [(r.uri, r.name, r.artist_name,
                     getattr(r, 'album_name', None),
                     getattr(r, 'album_id', None)) for r in rows]
        except Exception as e:
            print(f"get_sentinel_tracks_with_artist_genres error: {e}")
            return []

    def get_all_sentinel_tracks(self, limit=50):
        """Return [(uri, track_name, artist_name, album_name, album_id)] for ALL mood='_' tracks
        with a name and artist — no filter on ArtistGenre existence."""
        try:
            rows = db.execute_sql("""
                SELECT t.uri, t.name,
                       COALESCE(a.name, al.artist_name) AS artist_name,
                       al.name AS album_name,
                       al.id   AS album_id
                FROM track t
                JOIN trackartist ta ON ta.track_uri = t.uri AND ta.position = 0
                LEFT JOIN artist a ON a.id = ta.artist_id
                LEFT JOIN album al ON al.id = t.album_id
                WHERE t.mood = '_'
                  AND t.mood_edited_at IS NULL
                  AND t.name IS NOT NULL
                  AND COALESCE(a.name, al.artist_name) IS NOT NULL
                ORDER BY t.read_count_end DESC
                LIMIT %s
            """, (limit,))
            return [(r[0], r[1], r[2], r[3], r[4]) for r in rows]
        except Exception as e:
            print(f"get_all_sentinel_tracks error: {e}")
            return []

    def get_artist_genres_for_track(self, track_uri):
        """Return genre name strings for the primary artist of a track (ArtistGenre fallback)."""
        try:
            rows = db.execute_sql("""
                SELECT g.name FROM genre g
                JOIN artistgenre ag ON ag.genre_id = g.id
                JOIN trackartist ta ON ta.artist_id = ag.artist_id
                WHERE ta.track_uri = %s AND ta.position = 0
                ORDER BY g.name
            """, (track_uri,))
            return [r[0] for r in rows]
        except Exception as e:
            print(f"get_artist_genres_for_track error: {e}")
            return []

    def get_spotify_tracks_without_features(self, limit=100):
        """Return list of spotify:track: URIs where energy IS NULL or mood='_', ordered by play count."""
        try:
            rows = db.execute_sql("""
                SELECT t.uri FROM track t
                WHERE t.uri LIKE 'spotify:track:%%'
                  AND (t.energy IS NULL OR t.mood = '_')
                ORDER BY t.read_count_end DESC
                LIMIT %s
            """, (limit,))
            return [r[0] for r in rows]
        except Exception as e:
            print(f"get_spotify_tracks_without_features error: {e}")
            return []

    def count_spotify_tracks_without_features(self):
        try:
            row = db.execute_sql("""
                SELECT COUNT(*) FROM track
                WHERE uri LIKE 'spotify:track:%%'
                  AND (energy IS NULL OR mood = '_')
            """).fetchone()
            return row[0] if row else 0
        except Exception as e:
            print(f"count_spotify_tracks_without_features error: {e}")
            return -1

    def update_track_mood(self, uri, mood):
        Track.update(mood=mood).where(Track.uri == uri).execute()

    def update_track_features(self, uri, mood=None, energy=None, valence=None):
        updates = {}
        if mood is not None:
            updates[Track.mood] = mood
        if energy is not None:
            updates[Track.energy] = energy
        if valence is not None:
            updates[Track.valence] = valence
        if updates:
            # Never overwrite a manually-edited (locked) track.
            Track.update(updates).where(
                (Track.uri == uri) & (Track.mood_edited_at.is_null())
            ).execute()

    def upsert_track_features(self, uri, mood=None, energy=None, valence=None):
        """Comme update_track_features mais crée la ligne si absente (édition manuelle).
        Pose mood_edited_at = now → verrouille la track contre tout écrasement futur
        par le warmup (même si seuls energy/valence sont édités, mood restant NULL)."""
        updates = {}
        if mood is not None:
            updates['mood'] = mood
        if energy is not None:
            updates['energy'] = energy
        if valence is not None:
            updates['valence'] = valence
        if not updates:
            return
        updates['mood_edited_at'] = datetime.datetime.utcnow()
        Track.insert({**updates, 'uri': uri}).on_conflict(
            action='update', update=updates,
        ).execute()

    def set_track_liked(self, uri, liked):
        """Set/clear the local favourite flag (creates the row if absent).

        Liking clears a dislike: the two are the same judgement with opposite
        signs, and a row holding both would make every query that reads one of
        them depend on which was asked first."""
        import datetime as _dt
        updates = {'liked': 1 if liked else 0,
                   'liked_at': _dt.datetime.utcnow() if liked else None}
        if liked:
            updates['disliked'] = 0
            updates['disliked_at'] = None
            # Lifting a dislike releases the score with it, exactly as
            # set_track_disliked does on its own way out — and here it matters more:
            # `dislike -> like` is ONE step of the rating cycle, and leaving the
            # forced 0 behind would have kept a freshly declared favourite out of
            # every low-DL draw until the next daily recompute.
            try:
                row = Track.get_or_none(Track.uri == uri)
                if row is not None and row.disliked and row.popularity is not None:
                    updates['popularity'] = None
            except Exception as e:
                self.log.error(f"set_track_liked popularity: {e}")
        Track.insert({**updates, 'uri': uri}).on_conflict(
            action='update', update=updates,
        ).execute()

    def set_track_disliked(self, uri, disliked):
        """Set/clear the explicit rejection flag (creates the row if absent).

        Symmetrical to set_track_liked, and clears the like for the same reason.
        This is the signal the selection reads FIRST: a disliked track is dropped
        from every pool, whatever its popularity, its box or its source.

        The score moves with the flag rather than waiting for the next batch.
        recompute_popularity runs at most daily (TTL 24h), and a cleared dislike
        left behind a persisted 0 — which is NOT what an unscored track is worth:
        the samplers read a missing score as 0.5 (`pool.pop.get(u, 0.5)`, neutral)
        and a stored 0 as "never draw this", since the weight is popularity**k.
        Un-disliking a track would have left it invisible at low DL for up to a
        day. So: forced to 0 on the way in, back to NULL on the way out, and the
        batch puts the real number back. NULL is also what non-music carries, so
        a track that had no score never gains one here."""
        import datetime as _dt
        updates = {'disliked': 1 if disliked else 0,
                   'disliked_at': _dt.datetime.utcnow() if disliked else None}
        if disliked:
            updates['liked'] = 0
            updates['liked_at'] = None
        try:
            row = Track.get_or_none(Track.uri == uri)
            if disliked:
                if row is not None and row.popularity is not None:
                    updates['popularity'] = 0.0
            elif row is not None and row.popularity is not None:
                updates['popularity'] = None
        except Exception as e:
            self.log.error(f"set_track_disliked popularity: {e}")
        Track.insert({**updates, 'uri': uri}).on_conflict(
            action='update', update=updates,
        ).execute()

    def is_track_liked_local(self, uri):
        try:
            t = Track.get_or_none(Track.uri == uri)
            return bool(t and t.liked)
        except Exception:
            return False

    def is_track_disliked(self, uri):
        try:
            t = Track.get_or_none(Track.uri == uri)
            return bool(t and t.disliked)
        except Exception:
            return False

    def episodes_done(self, uris):
        """{episodeid.item_key: when (naive UTC) or None} for the spoken items among
        *uris* that were finished or rejected, under THIS uri or under any other
        carrying the same episode (see o2m_core/episodeid.py). One query."""
        uris = [u for u in (uris or []) if u and episodeid.item_key(u)]
        if not uris:
            return {}
        guids = {g for g in map(episodeid.guid_of, uris) if g}
        exact = [self.podcast_uri_remove_max_results(u) for u in uris if not episodeid.guid_of(u)]
        same = []
        if exact:
            same.append(Track.uri << exact)
        if guids:
            # The prefix keeps this on the primary key's range, and finished rows
            # are a fraction of it: ~30 ms for 40 episodes over 14,000.
            same.append(Track.uri.startswith('podcast+')
                        & functools.reduce(operator.or_, [Track.uri.endswith('#' + g) for g in guids]))
        out = {}
        try:
            for t in Track.select(Track.uri, Track.last_read_date, Track.disliked, Track.disliked_at).where(
                    ((Track.read_count_end > 0) | (Track.disliked == 1))
                    & functools.reduce(operator.or_, same)):
                k = episodeid.item_key(t.uri)
                whens = [w for w in (t.last_read_date, t.disliked_at if t.disliked else None, out.get(k)) if w]
                out[k] = max(whens) if whens else None
        except Exception as e:
            print(f"episodes_done: {e}")
        return out

    def disliked_uris(self, uris):
        """The subset of *uris* explicitly rejected — one query, for the filters
        that run over a whole candidate list."""
        uris = [u for u in (uris or []) if u]
        if not uris:
            return set()
        try:
            return {t.uri for t in Track.select(Track.uri)
                                        .where((Track.uri << uris) & (Track.disliked == 1))}
        except Exception as e:
            self.log.error(f"disliked_uris: {e}")
            return set()

    def get_tracks_by_mood_features(self, energy_target, valence_target, radius, genre_names=None, limit=25):
        """Return shuffled URIs of tracks within [energy_target±radius, valence_target±radius].

        Optionally restricts to tracks whose primary artist belongs to one of genre_names.
        Excludes tracks with NULL energy/valence.
        """
        try:
            q = (Track.select(Track.uri)
                 .where(
                     Track.energy.is_null(False) &
                     Track.valence.is_null(False) &
                     (fn.ABS(Track.energy - energy_target) <= radius) &
                     (fn.ABS(Track.valence - valence_target) <= radius)
                 ))

            if genre_names:
                genre_ids = [g.id for g in Genre.select().where(Genre.name << genre_names)]
                if genre_ids:
                    artist_ids = [ag.artist_id for ag in
                                  ArtistGenre.select(ArtistGenre.artist_id)
                                  .where(ArtistGenre.genre_id << genre_ids)]
                    if artist_ids:
                        track_uris_in_genre = [ta.track_uri for ta in
                                               TrackArtist.select(TrackArtist.track_uri)
                                               .where(TrackArtist.artist_id << artist_ids,
                                                      TrackArtist.position == 0)]
                        q = q.where(Track.uri << track_uris_in_genre)

            uris = [r.uri for r in q.namedtuples()]
            random.shuffle(uris)
            return uris[:limit]
        except Exception as e:
            print(f"get_tracks_by_mood_features error: {e}")
            return []

    def get_mood_distribution(self):
        """Return energy/valence stats for UI calibration: count, mean, std per axis."""
        try:
            rows = (Track.select(Track.energy, Track.valence)
                    .where(Track.energy.is_null(False) & Track.valence.is_null(False))
                    .namedtuples())
            energies = [r.energy for r in rows]
            valences = [r.valence for r in rows]
            if not energies:
                return {'count': 0}
            count = len(energies)
            e_mean = sum(energies) / count
            v_mean = sum(valences) / count
            return {
                'count': count,
                'energy': {'mean': round(e_mean, 3), 'min': round(min(energies), 3), 'max': round(max(energies), 3)},
                'valence': {'mean': round(v_mean, 3), 'min': round(min(valences), 3), 'max': round(max(valences), 3)},
            }
        except Exception as e:
            print(f"get_mood_distribution error: {e}")
            return {}

    def get_genres_with_counts(self, limit=100):
        """Return [{name, count}] genres sorted by number of associated tracks."""
        try:
            rows = (Genre.select(Genre.name, fn.COUNT(ArtistGenre.artist_id).alias('cnt'))
                    .join(ArtistGenre, on=(Genre.id == ArtistGenre.genre_id))
                    .group_by(Genre.id)
                    .order_by(fn.COUNT(ArtistGenre.artist_id).desc())
                    .limit(limit)
                    .namedtuples())
            return [{'name': r.name, 'count': r.cnt} for r in rows]
        except Exception as e:
            print(f"get_genres_with_counts error: {e}")
            return []

    def get_top_tags(self, limit=300, min_tracks=20, min_artists=3):
        """The tags worth offering as something to put on: [{name, count}], most
        tracks first. Counted in TRACKS rather than artists (get_genres_with_counts)
        because a tag is activated for what it will play, and one prolific artist
        and one single are not the same weight there.

        A tag reaches a track through its artist (see search_by_genre). The join
        stops at trackartist on purpose: going on to `track` to drop unnamed rows
        took 8.5 s against 0.44 s, for a count that only orders a list. Tags the
        scoring already treats as noise ("favorites", "seen live", nationalities…)
        are left out — nobody activates "awesome".

        So are tags carried by fewer than `min_artists` artists. A tag one artist
        carries IS that artist, already on the Artists shelf — and that is where
        the junk lives: 169 of 439 tags here were single-artist, among them "the",
        "of", "and", artist names ("serge gainsbourg") and private labels
        ("cooljazzgdchill"). Three artists keeps 204, with no list to maintain."""
        try:
            noise = set(_GENRE_NOISE) | {t.tag for t in TagFeature.select(TagFeature.tag).where(TagFeature.is_noise == 1)}
            cnt = fn.COUNT(TrackArtist.track_uri.distinct())
            n_artists = fn.COUNT(ArtistGenre.artist_id.distinct())
            rows = (Genre.select(Genre.name, cnt.alias('cnt'))
                    .join(ArtistGenre, on=(Genre.id == ArtistGenre.genre_id))
                    .join(TrackArtist, on=(TrackArtist.artist_id == ArtistGenre.artist_id))
                    .group_by(Genre.id)
                    .having((cnt >= min_tracks) & (n_artists >= min_artists))
                    .order_by(cnt.desc())
                    .limit(limit + len(noise))
                    .namedtuples())
            return [{'name': r.name, 'count': r.cnt} for r in rows if r.name not in noise][:limit]
        except Exception as e:
            print(f"get_top_tags error: {e}")
            return []

    _TAG_IDF_TTL = 3600
    _tag_idf_memo = (0.0, {})

    def get_tag_idf(self, min_artists=3):
        """{tag: idf} — how much sharing a tag says, log(artists / artists carrying it).

        Leaves out what get_top_tags leaves out, for the same reasons: the noise
        tags, and tags fewer than `min_artists` artists carry (at one or two they
        are mostly an artist's own name or a private label, and would make two
        tracks of the same artist look like a strong tag match). Memoised an hour:
        it is one grouped scan of artistgenre, and asked on every recommendation."""
        import time as _time
        at, memo = DatabaseHandler._tag_idf_memo
        if memo and _time.time() - at < self._TAG_IDF_TTL:
            return memo
        try:
            noise = set(_GENRE_NOISE) | {t.tag for t in TagFeature.select(TagFeature.tag)
                                         .where(TagFeature.is_noise == 1)}
            rows = list(db.execute_sql(
                "SELECT g.name, COUNT(DISTINCT ag.artist_id) FROM genre g "
                "JOIN artistgenre ag ON ag.genre_id = g.id GROUP BY g.id, g.name"))
            n = db.execute_sql("SELECT COUNT(DISTINCT artist_id) FROM artistgenre").fetchone()[0] or 0
            idf = {name: math.log(n / df) for name, df in rows
                   if df >= min_artists and name not in noise and not _is_noise_genre(name) and n > df}
        except Exception as e:
            print(f"get_tag_idf error: {e}")
            return memo
        DatabaseHandler._tag_idf_memo = (_time.time(), idf)
        return idf

    def get_tags_for_tracks(self, uris):
        """{uri: set of tag names} through every artist of each track, in one query.
        (TrackGenre is empty — a tag reaches a track through its artist; see
        search_by_genre.) A uri with no tagged artist is simply absent."""
        uris = [u for u in dict.fromkeys(uris or []) if u]
        out = {}
        if not uris:
            return out
        try:
            for i in range(0, len(uris), 500):
                chunk = uris[i:i + 500]
                marks = ','.join(['%s'] * len(chunk))
                for uri, name in db.execute_sql(
                        "SELECT ta.track_uri, g.name FROM trackartist ta "
                        "JOIN artistgenre ag ON ag.artist_id = ta.artist_id "
                        "JOIN genre g ON g.id = ag.genre_id "
                        f"WHERE ta.track_uri IN ({marks})", chunk):
                    out.setdefault(uri, set()).add(name)
        except Exception as e:
            print(f"get_tags_for_tracks error: {e}")
        return out

    def get_tag_track_uris(self, name, cap=2000):
        """Every Spotify track carrying this tag, directly or through its artist —
        the candidate pool a `tag:` box line is drawn from.

        Capped by a RANDOM sample, not by rank: 'jazz' holds ~11k tracks here, and
        the selection pool is one IN(...) query over whatever this returns. Taking
        the most-played would fix which 2000 a tag can ever reach; sampling lets
        _expand_pick weigh popularity itself, per discover level, over a different
        slice each fill."""
        key = _normalize_genre(name or '')
        if not key:
            return []
        try:
            gids = [g.id for g in Genre.select(Genre.id).where(Genre.name == key)]
            if not gids:
                return []
            uris = {r.track_uri for r in
                    TrackGenre.select(TrackGenre.track_uri).where(TrackGenre.genre_id.in_(gids))}
            aids = ArtistGenre.select(ArtistGenre.artist_id).where(ArtistGenre.genre_id.in_(gids))
            uris.update(r.track_uri for r in
                        TrackArtist.select(TrackArtist.track_uri).where(TrackArtist.artist_id.in_(aids)))
            uris = [u for u in uris if u.startswith('spotify:track:')]
            return random.sample(uris, cap) if len(uris) > cap else uris
        except Exception as e:
            print(f"get_tag_track_uris({name}) error: {e}")
            return []

    def search_by_genre(self, name, limit=25):
        """Everything carrying a genre/tag, in the search view's row shapes.

        A tag reaches a track through its ARTIST, not directly: trackgenre and
        albumgenre exist but are empty — nothing populates them — while artistgenre
        carries 6k+ rows. That is also why /api/track_tags falls back to artist
        genres, so the chips shown on a track are already its artist's. The direct
        link is still queried first, so this starts working per-track the day
        save_track_genres is actually fed.

        Matching is on the normalised name, the key tags are stored under, so the
        chip on screen and the lookup agree."""
        out = {'tracks': [], 'albums': [], 'artists': []}
        key = _normalize_genre(name or '')
        if not key:
            return out
        try:
            gids = [g.id for g in Genre.select(Genre.id).where(Genre.name == key)]
            if not gids:
                return out
            aids = [r.artist_id for r in
                    ArtistGenre.select(ArtistGenre.artist_id).where(ArtistGenre.genre_id.in_(gids))]

            seen = set()
            for t in (Track.select(Track.uri, Track.name, Track.duration_ms)
                      .join(TrackGenre, on=(Track.uri == TrackGenre.track_uri))
                      .where(TrackGenre.genre_id.in_(gids) & Track.name.is_null(False))
                      .order_by(TrackGenre.weight.desc(), Track.uri)
                      .limit(limit)):
                seen.add(t.uri)
                out['tracks'].append({'uri': t.uri, 'name': t.name, 'length': t.duration_ms})
            if aids and len(out['tracks']) < limit:
                # Most-played first: a tag browse is only useful if it opens on
                # something recognisable rather than the deepest corner of the library.
                for t in (Track.select(Track.uri, Track.name, Track.duration_ms)
                          .join(TrackArtist, on=(Track.uri == TrackArtist.track_uri))
                          .where(TrackArtist.artist_id.in_(aids) & Track.name.is_null(False))
                          .order_by(Track.read_count_end.desc(), Track.popularity.desc(), Track.uri)
                          .limit(limit * 3)):
                    if t.uri in seen:
                        continue
                    seen.add(t.uri)
                    out['tracks'].append({'uri': t.uri, 'name': t.name, 'length': t.duration_ms})
                    if len(out['tracks']) >= limit:
                        break

            seen_al = set()
            for al in (Album.select()
                       .join(AlbumGenre, on=(Album.id == AlbumGenre.album_id))
                       .where(AlbumGenre.genre_id.in_(gids))
                       .order_by(AlbumGenre.weight.desc(), Album.id)
                       .limit(limit)):
                seen_al.add(al.id)
                out['albums'].append({
                    'uri': al.uri or f'spotify:album:{al.id}', 'name': al.name,
                    'artist': al.artist_name, 'image': al.image_url,
                })
            if aids and len(out['albums']) < limit:
                for al in (Album.select()
                           .join(AlbumArtist, on=(Album.id == AlbumArtist.album_id))
                           .where(AlbumArtist.artist_id.in_(aids))
                           .order_by(Album.name, Album.id)
                           .limit(limit * 3)):
                    if al.id in seen_al:
                        continue
                    seen_al.add(al.id)
                    out['albums'].append({
                        'uri': al.uri or f'spotify:album:{al.id}', 'name': al.name,
                        'artist': al.artist_name, 'image': al.image_url,
                    })
                    if len(out['albums']) >= limit:
                        break

            for a in (Artist.select().where(Artist.id.in_(aids))
                      .order_by(Artist.name, Artist.id).limit(limit)):
                out['artists'].append({
                    'uri': a.uri or f'spotify:artist:{a.id}', 'name': a.name,
                    'image': a.image_url,
                })
        except Exception as e:
            print(f"search_by_genre({name}) error: {e}")
        return out

    def get_artist_ids_without_genres(self, max_count=500):
        """Return artist IDs that have a name in the Artist table but no genre entry yet.

        Only returns artists with a stored name so warmup_artist_genres can search
        by name. Artists from TrackArtist/AlbumArtist without an Artist row are
        ignored — they'd need a separate fetch step to get their name first.
        Randomizes and caps at max_count to stay within a single warmup run.
        """
        already = {ag.artist_id for ag in ArtistGenre.select(ArtistGenre.artist_id)}
        named_ids = {
            a.id
            for a in Artist.select(Artist.id, Artist.name).where(Artist.name.is_null(False))
            if a.id and a.name
        }
        without = list(named_ids - already)
        if max_count and len(without) > max_count:
            random.shuffle(without)
            without = without[:max_count]
        return without

    # ─── TagFeature — data-driven tag scoring ─────────────────────────────────

    def get_all_tag_features(self, filter_type=None):
        """Return all TagFeature rows as list of dicts.
        filter_type: None=all, 'noise'=is_noise=1, 'mood'=has mood, 'feature'=has energy+valence
        """
        try:
            q = TagFeature.select()
            if filter_type == 'noise':
                q = q.where(TagFeature.is_noise == 1)
            elif filter_type == 'mood':
                q = q.where(TagFeature.mood.is_null(False))
            elif filter_type == 'feature':
                q = q.where(TagFeature.energy.is_null(False))
            return [{'tag': t.tag, 'energy': t.energy, 'valence': t.valence,
                     'mood': t.mood, 'is_noise': t.is_noise} for t in q.order_by(TagFeature.tag)]
        except Exception as e:
            print(f"get_all_tag_features error: {e}")
            return []

    def upsert_tag_feature(self, tag, energy=None, valence=None, mood=None, is_noise=0):
        """Insert or replace a TagFeature entry. Tag is normalized before save."""
        n = _normalize_genre(tag)
        if not n:
            return False
        try:
            TagFeature.insert({'tag': n, 'energy': energy, 'valence': valence,
                               'mood': mood, 'is_noise': is_noise}
                              ).on_conflict_replace().execute()
            return True
        except Exception as e:
            print(f"upsert_tag_feature error: {e}")
            return False

    def delete_tag_feature(self, tag):
        n = _normalize_genre(tag)
        try:
            TagFeature.delete().where(TagFeature.tag == n).execute()
            return True
        except Exception as e:
            print(f"delete_tag_feature error: {e}")
            return False

    def get_unknown_tags(self, limit=100):
        """Return tag names that appear in TrackGenre/AlbumGenre/ArtistGenre
        but have no entry in TagFeature — candidates for manual classification."""
        try:
            known = {t.tag for t in TagFeature.select(TagFeature.tag)}
            rows = db.execute_sql("""
                SELECT DISTINCT g.name FROM genre g
                WHERE EXISTS (
                    SELECT 1 FROM trackgenre tg WHERE tg.genre_id = g.id
                    UNION ALL
                    SELECT 1 FROM albumgenre ag WHERE ag.genre_id = g.id
                    UNION ALL
                    SELECT 1 FROM artistgenre agi WHERE agi.genre_id = g.id
                )
                ORDER BY g.name
                LIMIT %s
            """, (limit * 3,))
            unknown = [r[0] for r in rows if r[0] not in known]
            return unknown[:limit]
        except Exception as e:
            print(f"get_unknown_tags error: {e}")
            return []

    # ─── Album cache ───────────────────────────────────────────────────────────

    def get_album(self, album_id):
        """Return Album from cache, or None if missing/stale."""
        try:
            a = Album.get_by_id(album_id)
            if self.is_cache_fresh(a.cached_at, 'album'):
                return a
        except Album.DoesNotExist:
            pass
        return None

    def save_album(self, album_data):
        """Upsert an album from a Spotify API album dict.
        Never overwrites saved/saved_at flags."""
        if not album_data or not album_data.get('id'):
            return None
        album_id = album_data['id']
        images = album_data.get('images') or []
        artists = album_data.get('artists') or []
        artist_name = artists[0].get('name') if artists else None
        row = {
            'id':           album_id,
            'uri':          album_data.get('uri', f'spotify:album:{album_id}'),
            'name':         album_data.get('name'),
            'artist_name':  artist_name,
            'album_type':   album_data.get('album_type'),
            'release_date': album_data.get('release_date'),
            'total_tracks': album_data.get('total_tracks'),
            'image_url':    images[0]['url'] if images else None,
            'storage':      'sp',
            'cached_at':    datetime.datetime.utcnow(),
        }
        # Skip None values on update: a partial source (e.g. a playlist read through
        # Mopidy, which carries no release date or artwork) must enrich the cached row,
        # never blank fields a richer fetch already filled.
        update_fields = {k: v for k, v in row.items() if k != 'id' and v is not None}
        Album.insert(row).on_conflict(action='update', update=update_fields).execute()
        # Link album → artists
        for pos, artist in enumerate(album_data.get('artists') or []):
            if artist.get('id'):
                try:
                    AlbumArtist.insert(
                        {'album_id': album_id, 'artist_id': artist['id'], 'position': pos}
                    ).on_conflict_ignore().execute()
                except Exception:
                    pass
        return album_id

    def mark_album_saved(self, album_id, saved_at=None):
        """Set saved=1 on an album row (create it if needed)."""
        updates = {
            'saved':    1,
            'saved_at': saved_at or datetime.datetime.utcnow(),
        }
        Album.insert({**updates, 'id': album_id}).on_conflict(
            action='update', update=updates,
        ).execute()

    def mark_album_unsaved(self, album_id):
        """Clear saved=0 on an album row (no-op if the row doesn't exist)."""
        Album.update(saved=0, saved_at=None).where(Album.id == album_id).execute()

    def is_album_saved_local(self, album_id):
        """True if the album row is marked saved (local cache)."""
        try:
            a = Album.get_or_none(Album.id == album_id)
            return bool(a and a.saved)
        except Exception:
            return False

    def is_artist_followed_local(self, artist_id):
        """True if the artist row is marked followed (local mirror)."""
        try:
            a = Artist.get_or_none(Artist.id == artist_id)
            return bool(a and a.followed)
        except Exception:
            return False

    def reconcile_saved_albums(self, seen_ids):
        """Clear `saved` on every album Spotify no longer lists, and say which.

        **The caller must have swept the WHOLE library and checked its own count
        against Spotify's `total` before calling this.** It is the one operation in
        the cache that removes something nobody asked to remove, and a half-read
        page looks exactly like an emptied library — a rate limit in the middle of
        the paging would otherwise unsave everything. An empty set is refused for
        the same reason: it is far more likely to mean "the sweep failed" than
        "you own no albums".

        Returns the ids it cleared, so the caller can log a change of this weight
        rather than make it silently."""
        seen = {i for i in (seen_ids or []) if i}
        if not seen:
            return []
        gone = [a.id for a in Album.select(Album.id)
                .where((Album.saved == 1) & Album.id.not_in(list(seen)))]
        if gone:
            Album.update(saved=0, saved_at=None).where(Album.id.in_(gone)).execute()
        return gone

    def reconcile_followed_artists(self, seen_ids):
        """Clear `followed` on every artist Spotify no longer lists. Same contract
        and same danger as reconcile_saved_albums above."""
        seen = {i for i in (seen_ids or []) if i}
        if not seen:
            return []
        gone = [a.id for a in Artist.select(Artist.id)
                .where((Artist.followed == 1) & Artist.id.not_in(list(seen)))]
        if gone:
            Artist.update(followed=0, followed_at=None).where(Artist.id.in_(gone)).execute()
        return gone

    def get_saved_album_ids(self):
        """Return list of album IDs where saved=1."""
        return [a.id for a in Album.select(Album.id).where(Album.saved == 1)]

    def get_saved_albums(self, limit=200, offset=0):
        """Saved albums as picker rows (uri/name/sub/image), paged.

        Returns (rows, has_more) — the extra row probed beyond `limit` is what
        says whether there is a next page, the same shape get_favorite_rows uses.
        Paged because the mosaic in the Full view lists the lot (248 here), where
        the box editor only ever showed a capped picker."""
        rows = list(Album.select().where(Album.saved == 1)
                    .order_by(Album.name, Album.id).limit(limit + 1).offset(offset))
        more = len(rows) > limit
        return ([{'uri': a.uri or f'spotify:album:{a.id}',
                  'name': a.name or a.id,
                  'sub': a.artist_name or '',
                  'image': a.image_url or ''} for a in rows[:limit]], more)

    def get_followed_artists(self, limit=200, offset=0):
        """Followed artists as picker rows (uri/name/image), paged like above."""
        rows = list(Artist.select().where(Artist.followed == 1)
                    .order_by(Artist.name, Artist.id).limit(limit + 1).offset(offset))
        more = len(rows) > limit
        return ([{'uri': a.uri or f'spotify:artist:{a.id}',
                  'name': a.name or a.id,
                  'sub': '',
                  'image': a.image_url or ''} for a in rows[:limit]], more)

    def save_album_track(self, album_id, track_uri, position=0):
        """Link a track_uri to an album_id in AlbumTrack cache."""
        if not album_id or not track_uri:
            return
        try:
            AlbumTrack.insert(
                {'album_id': album_id, 'track_uri': track_uri, 'position': position}
            ).on_conflict_ignore().execute()
        except Exception:
            pass

    def get_album_tracks(self, album_id):
        """Return ordered list of track URIs for album_id from AlbumTrack cache, or None."""
        if not album_id:
            return None
        try:
            rows = list(
                AlbumTrack.select(AlbumTrack.track_uri)
                .where(AlbumTrack.album_id == album_id)
                .order_by(AlbumTrack.position)
            )
            if rows:
                return [r.track_uri for r in rows]
        except Exception:
            pass
        return None

    def get_track_mood_points(self, uris):
        """{uri: {energy, valence, popularity, name, artist, artist_uri, length}}
        for the uris that carry BOTH
        values — what the box editor's mood section plots (boxmood.measure).
        The artist is the track's main one (TrackArtist position 0). Chunked,
        since a tag line hands over up to 2000 uris."""
        out = {}
        uris = [u for u in dict.fromkeys(uris or []) if u]
        for i in range(0, len(uris), 500):
            chunk = uris[i:i + 500]
            try:
                rows = (Track.select(Track.uri, Track.name, Track.energy, Track.valence,
                                     Track.popularity, Track.duration_ms)
                        .where(Track.uri.in_(chunk), Track.energy.is_null(False),
                               Track.valence.is_null(False)).tuples())
                for uri, name, e, v, pop, dur in rows:
                    out[uri] = {'energy': float(e), 'valence': float(v),
                                'popularity': None if pop is None else float(pop),
                                'name': name or '', 'artist': '', 'artist_uri': '',
                                'length': dur or 0}
                if out:
                    found = [u for u in chunk if u in out]
                    q = (TrackArtist.select(TrackArtist.track_uri, Artist.name, Artist.id)
                         .join(Artist, on=(TrackArtist.artist_id == Artist.id))
                         .where(TrackArtist.track_uri.in_(found), TrackArtist.position == 0)
                         .tuples()) if found else []
                    for uri, aname, aid in q:
                        out[uri]['artist'] = aname or ''
                        out[uri]['artist_uri'] = f'spotify:artist:{aid}' if aid else ''
                    # No artist link (about a third of a playlist here): the
                    # album's denormalized artist is the next best name.
                    bare = [u for u in found if not out[u]['artist']]
                    if bare:
                        q = (AlbumTrack.select(AlbumTrack.track_uri, Album.artist_name)
                             .join(Album, on=(AlbumTrack.album_id == Album.id))
                             .where(AlbumTrack.track_uri.in_(bare)).tuples())
                        for uri, aname in q:
                            if aname and not out[uri]['artist']:
                                out[uri]['artist'] = aname
            except Exception as e:
                self.log.error(f"get_track_mood_points: {e}")
        return out

    def get_artist_track_uris(self, artist_id):
        """Return cached track URIs linked to artist_id via TrackArtist (cache-only)."""
        if not artist_id:
            return None
        try:
            rows = list(TrackArtist.select(TrackArtist.track_uri)
                        .where(TrackArtist.artist_id == artist_id))
            if rows:
                return [r.track_uri for r in rows]
        except Exception as e:
            print(f"get_artist_track_uris error: {e}")
        return None

    def search_local(self, query, limit=15, offset=0):
        """Keyword search across cached content — the DB-first half of the
        content-search feature. Tracks/artists/albums by name; podcast/info
        episodes by name (Track.option_type). Radio isn't Track-backed (a live
        stream is never logged like a played track) — see
        O2mToMopidy.search_radio_stations for that one.

        Every query is explicitly ordered: `offset` powers the UI's "load more",
        and OFFSET without ORDER BY is undefined in MySQL, so pages would
        silently overlap or skip rows."""
        results = {'tracks': [], 'artists': [], 'albums': [], 'playlists': [], 'podcasts': [], 'info': [], 'boxes': []}
        for b in (Box.select().where(Box.description.contains(query))
                  .order_by(Box.description, Box.uid).limit(limit).offset(offset)):
            results['boxes'].append({
                'uid': b.uid, 'description': b.description,
                'option_type': b.option_type, 'image': b.image_url,
            })
        for t in (Track.select()
                  .where(Track.name.contains(query) & ~(Track.option_type.in_(['podcast', 'info'])))
                  .order_by(Track.last_read_date.desc(), Track.uri)
                  .limit(limit).offset(offset)):
            results['tracks'].append({
                'uri': t.uri, 'name': t.name, 'length': t.duration_ms,
                'artists': self._track_artists(t.uri),
            })
        for ot, bucket in (('podcast', 'podcasts'), ('info', 'info')):
            for t in (Track.select()
                      .where((Track.option_type == ot) & Track.name.contains(query))
                      .order_by(Track.last_read_date.desc(), Track.uri)
                      .limit(limit).offset(offset)):
                results[bucket].append({'uri': t.uri, 'name': t.name, 'length': t.duration_ms})
        for a in (Artist.select().where(Artist.name.contains(query))
                  .order_by(Artist.name, Artist.id).limit(limit).offset(offset)):
            results['artists'].append({
                'uri': a.uri or f'spotify:artist:{a.id}', 'name': a.name, 'image': a.image_url,
            })
        for al in (Album.select().where(Album.name.contains(query))
                   .order_by(Album.name, Album.id).limit(limit).offset(offset)):
            results['albums'].append({
                'uri': al.uri or f'spotify:album:{al.id}', 'name': al.name,
                'artist': al.artist_name, 'image': al.image_url,
            })
        # Library playlists first, then the ones o2m only caches because a box
        # names them (Discover Weekly, someone else's): those start
        # in_library=False and were left out, so a playlist a box plays could
        # not be found by its name.
        _in_lib = (Playlist.in_library.is_null()) | (Playlist.in_library == True)  # noqa: E712
        for pl in (Playlist.select()
                   .where(Playlist.name.contains(query))
                   .order_by(_in_lib.desc(), Playlist.name, Playlist.id)
                   .limit(limit).offset(offset)):
            results['playlists'].append({
                'uri': pl.uri or f'spotify:playlist:{pl.id}', 'name': pl.name or pl.id,
                'image': pl.image_url,
            })
        return results

    def _track_artists(self, track_uri):
        """Artist(s) of a track from the TrackArtist join, cache-only:
        [{'uri', 'name'}, ...] ordered by TrackArtist.position (0 = main artist).

        The URI is what makes each name clickable on its own in the UI — a
        collaboration is several artists, and a list of bare names could only ever
        link to one of them. Position is the order Spotify gave, and it is the only
        place it survives: mopidy carries `Track.artists` as a frozenset.

        An artist_id with no Artist row (the catalogue cache is filled lazily) has
        no name to show, so it is skipped — as it already was."""
        try:
            rows = (TrackArtist
                    .select(TrackArtist.artist_id, Artist.name, Artist.uri)
                    .join(Artist, JOIN.LEFT_OUTER, on=(Artist.id == TrackArtist.artist_id))
                    .where(TrackArtist.track_uri == track_uri)
                    .order_by(TrackArtist.position)
                    .objects())
            return [{'uri': r.uri or f'spotify:artist:{r.artist_id}', 'name': r.name}
                    for r in rows if r.name]
        except Exception:
            return []

    def get_album_detail(self, album_id):
        """DB-cached album detail (metadata + ordered tracks). None if nothing cached."""
        if not album_id:
            return None
        a = Album.get_or_none(Album.id == album_id)
        tracks = list(Track.select()
                      .where(Track.album_id == album_id)
                      .order_by(Track.track_number))
        if a is None and not tracks:
            return None
        # "Cached" has to mean COMPLETE, not non-empty. With no total_tracks to
        # compare against, the count was compared with itself — always equal, so a
        # handful of played tracks passed as a whole record and shadowed the live
        # lookup. 2,057 of 8,284 album rows carry no total; they are partial until
        # the backfill gives them one.
        known_total = a.total_tracks if a else None
        total = known_total or len(tracks)
        return {
            'source':  'db',
            'name':    a.name if a else None,
            'artist':  a.artist_name if a else None,
            'image':   a.image_url if a else None,
            'total':   total,
            # Partial = the DB only has some of the album's tracks (not a full catalog);
            # the client falls back to a live lookup for a complete listing.
            'partial': bool(not known_total or len(tracks) < known_total),
            'release': a.release_date if a else None,
            'tracks': [self._track_dict(t) for t in tracks],
        }

    def _track_dict(self, t):
        """Normalized track dict with the O2M per-track cache fields (status/mood/…)."""
        return {
            'uri': t.uri, 'name': t.name, 'length': t.duration_ms,
            'track_number': t.track_number,
            'artists': self._track_artists(t.uri),
            'local': bool(t.local_uri),
            'option_type': t.option_type,
            'mood': (t.mood if (t.mood and t.mood != '_') else None),
            'energy': t.energy, 'valence': t.valence,
            # Same field set as /api/track_info, so a track row renders identically
            # whether the list came from here or from the now-playing tracklist.
            'popularity': t.popularity,
            'liked': bool(t.liked),
            'disliked': bool(t.disliked),
        }

    def get_artist_detail(self, artist_id):
        """DB-cached artist detail (metadata + genres + known tracks + albums). None if empty."""
        if not artist_id:
            return None
        a = Artist.get_or_none(Artist.id == artist_id)
        track_uris = [r.track_uri for r in TrackArtist.select(TrackArtist.track_uri)
                      .where(TrackArtist.artist_id == artist_id)]
        tracks = []
        if track_uris:
            rows = list(Track.select().where(Track.uri.in_(track_uris[:300])))
            rows.sort(key=lambda t: ((t.popularity or 0), (t.read_count_end or 0)), reverse=True)
            tracks = rows[:50]
        album_ids = [r.album_id for r in AlbumArtist.select(AlbumArtist.album_id)
                     .where(AlbumArtist.artist_id == artist_id)]
        albums = []
        if album_ids:
            for al in Album.select().where(Album.id.in_(album_ids)):
                albums.append({'uri': al.uri or f'spotify:album:{al.id}', 'name': al.name})
        genres = self.get_artist_genres(artist_id) or []
        if a is None and not tracks and not albums:
            return None
        return {
            'source':     'db',
            'name':       a.name if a else None,
            'image':      a.image_url if a else None,
            'popularity': a.popularity if a else None,
            'followers':  a.followers if a else None,
            'genres':     genres,
            'tracks':     [self._track_dict(t) for t in tracks],
            'albums':     albums,
        }

    # ─── Track (stats) cache ───────────────────────────────────────────────────

    def get_track(self, uri):
        """Return Stats row with fresh cache metadata, or None."""
        try:
            t = Track.get_by_id(uri)
            if self.is_cache_fresh(t.cached_at, 'track'):
                return t
        except Track.DoesNotExist:
            pass
        return None

    def get_cached_album_id(self, track_uri):
        """Return album_id for track_uri from DB (any freshness), or None."""
        try:
            t = Track.get_by_id(track_uri)
            if t.album_id:
                return t.album_id
        except Exception:
            pass
        return None

    def get_cached_artist_id(self, track_uri):
        """Return a random artist_id for track_uri from TrackArtist table, or None."""
        try:
            rows = list(TrackArtist.select().where(TrackArtist.track_uri == track_uri))
            if rows:
                return random.choice(rows).artist_id
        except Exception:
            pass
        return None

    def save_track_metadata(self, track_data):
        """Update (or create) a Stats row with Spotify track metadata.

        *track_data* is the Spotify API track dict (full or simplified).
        Playback stats (read_count etc.) are never overwritten.
        """
        if not track_data or not track_data.get('uri'):
            return None
        uri = track_data['uri']
        album = track_data.get('album') or {}
        album_id = album.get('id')

        updates = {
            'name':         track_data.get('name'),
            'duration_ms':  track_data.get('duration_ms'),
            'track_number': track_data.get('track_number'),
            'album_id':     album_id,
            'preview_url':  track_data.get('preview_url'),
            'cached_at':    datetime.datetime.utcnow(),
            'storage':      'local' if uri.startswith('local:') else 'sp',
        }

        # Upsert: create stat row if not present, update metadata fields otherwise.
        # Same rule as save_album — a partial source must not blank fields already filled.
        Track.insert({**updates, 'uri': uri}).on_conflict(
            action='update',
            update={k: v for k, v in updates.items() if v is not None},
        ).execute()

        # Cache album when present
        if album and album_id:
            self.save_album(album)

        # Link track → album
        if album_id:
            self.save_album_track(album_id, uri, track_data.get('track_number') or 0)

        # Link track → artists
        for pos, artist in enumerate(track_data.get('artists') or []):
            if artist.get('id'):
                try:
                    TrackArtist.insert(
                        {'track_uri': uri, 'artist_id': artist['id'], 'position': pos}
                    ).on_conflict_ignore().execute()
                except Exception:
                    pass

        return uri

    # ─── Playlist cache ────────────────────────────────────────────────────────

    def save_playlist(self, playlist_data):
        """Upsert a playlist from a Spotify API playlist dict."""
        if not playlist_data or not playlist_data.get('id'):
            return None
        pl_id = playlist_data['id']
        images = playlist_data.get('images') or []
        owner = playlist_data.get('owner') or {}
        row = {
            'id':           pl_id,
            'uri':          playlist_data.get('uri', f'spotify:playlist:{pl_id}'),
            'name':         playlist_data.get('name'),
            'description':  playlist_data.get('description'),
            'owner_id':     owner.get('id'),
            'total_tracks': (playlist_data.get('tracks') or {}).get('total'),
            'snapshot_id':  playlist_data.get('snapshot_id'),
            'image_url':    images[0]['url'] if images else None,
            'storage':      'sp',
            'cached_at':    datetime.datetime.utcnow(),
        }
        # An update, not a REPLACE: REPLACE deletes and re-inserts the row, which
        # silently put `in_library` back to its default on every re-cache — a
        # playlist that had left the library came back as in it.
        update_fields = {k: v for k, v in row.items() if k != 'id'}
        Playlist.insert(row).on_conflict(action='update', update=update_fields).execute()
        return pl_id

    def touch_playlist(self, playlist_id, name=None):
        """Mark a playlist as just cached when its content came from somewhere
        other than the Web API (Mopidy), which has no metadata dict to save.
        Creates a minimal row if needed; never touches what it does not know."""
        updates = {'cached_at': datetime.datetime.utcnow()}
        # A row created here was met through a box line, not the library listing:
        # it starts OUT of the library (the column's default says in), or the
        # AUTO playlists source would draw from it when it falls back to the
        # cache. The listing (set_playlists_in_library) corrects it if it is in.
        row = {**updates, 'id': playlist_id, 'uri': f'spotify:playlist:{playlist_id}',
               'storage': 'sp', 'in_library': False}
        if name:
            row['name'] = name
        Playlist.insert(row).on_conflict(action='update', update=updates).execute()

    def replace_playlist_tracks(self, playlist_id, uris, added_at=None, prune=True):
        """Store `uris` as the cached content of a playlist, in that order; with
        `prune`, drop the links that are no longer in it.

        Appending alone was not enough for a playlist whose content is
        regenerated (Discover Weekly, a daily mix): it would have accumulated
        every past week. Pruning is the caller's call, because it is only safe
        against a source that is current — the Web API, or Mopidy for a playlist
        o2m never writes to. Mopidy's view of a playlist o2m DOES write to lags
        behind (see cache_all_playlists), and pruning against it would drop a
        track added a moment ago. Nothing happens on an empty list: a fetch that
        found nothing is not proof the playlist is empty."""
        uris = [u for u in dict.fromkeys(uris or []) if u]
        if not uris:
            return 0
        with db.atomic():
            if prune:
                (PlaylistTrack.delete()
                 .where((PlaylistTrack.playlist_id == playlist_id)
                        & (PlaylistTrack.track_uri.not_in(uris)))
                 .execute())
            for position, u in enumerate(uris):
                # added_at only when the source knows it (the Web API does, Mopidy
                # does not): an existing link keeps the date it already had.
                when = self._parse_added_at((added_at or {}).get(u))
                update = {'position': position}
                if when:
                    update['added_at'] = when
                PlaylistTrack.insert({'playlist_id': playlist_id, 'track_uri': u,
                                      'position': position, 'added_at': when}).on_conflict(
                    action='update', update=update).execute()
        return len(uris)

    def playlist_needs_refresh(self, playlist_id):
        """True when a playlist's cached content should be fetched again.

        Three horizons. A playlist with NO cached tracks is retried daily: its
        last fetch failed, and a failure is not a verdict. A DYNAMIC playlist —
        owned by Spotify, whose content is regenerated (Discover Weekly, the
        daily mixes, editorial ones) — is refreshed daily too. Everything else
        keeps the 7-day playlist TTL."""
        try:
            p = Playlist.get_by_id(playlist_id)
        except Playlist.DoesNotExist:
            return True
        if p.cached_at is None:
            return True
        cached_at = p.cached_at
        if isinstance(cached_at, (int, float)):
            cached_at = datetime.datetime.utcfromtimestamp(cached_at)
        age_days = (datetime.datetime.utcnow() - cached_at).total_seconds() / 86400
        has_tracks = PlaylistTrack.select().where(PlaylistTrack.playlist_id == playlist_id).exists()
        if not has_tracks or self.is_dynamic_playlist(playlist_id, p.owner_id):
            return age_days >= 1
        return age_days >= CACHE_TTL['playlist']

    @staticmethod
    def is_dynamic_playlist(playlist_id, owner_id=None):
        """Owned by Spotify: its content is generated, not curated. `37i9dQZ` is
        the prefix of every Spotify-generated id (editorial, Discover Weekly, the
        mixes), and it is what identifies one when the owner is unknown — the
        Web API answers 404 on them, so the owner often never reaches us."""
        return (owner_id == 'spotify') or str(playlist_id or '').startswith('37i9dQZ')

    @staticmethod
    def _parse_added_at(value):
        if isinstance(value, str):
            try:
                return datetime.datetime.strptime(value, '%Y-%m-%dT%H:%M:%SZ')
            except Exception:
                return None
        return value

    def save_playlist_track(self, playlist_id, track_uri, position=0, added_at=None):
        """Link a track to a playlist (upsert)."""
        import datetime
        if isinstance(added_at, str):
            try:
                added_at = datetime.datetime.strptime(added_at, '%Y-%m-%dT%H:%M:%SZ')
            except Exception:
                added_at = None
        try:
            PlaylistTrack.insert({
                'playlist_id': playlist_id,
                'track_uri':   track_uri,
                'position':    position,
                'added_at':    added_at,
            }).on_conflict_ignore().execute()
        except Exception as e:
            print(f"save_playlist_track error: {e}")

    def get_playlist(self, playlist_id):
        """Return Playlist from cache, or None if missing/stale (TTL 7 days)."""
        try:
            p = Playlist.get_by_id(playlist_id)
            if self.is_cache_fresh(p.cached_at, 'playlist'):
                return p
        except Playlist.DoesNotExist:
            pass
        return None

    def get_playlist_track_uris(self, playlist_id):
        """Return cached track URIs for a playlist, or empty list if none."""
        rows = list(PlaylistTrack.select(PlaylistTrack.track_uri)
                    .where(PlaylistTrack.playlist_id == playlist_id))
        return [r.track_uri for r in rows]

    def drop_playlist(self, playlist_id):
        """Forget a playlist entirely — its track links and its metadata row.
        For playlists that disappeared from the account (deleted or unfollowed);
        leaving them behind would let selection draw from a playlist that is gone."""
        try:
            links = PlaylistTrack.delete().where(PlaylistTrack.playlist_id == playlist_id).execute()
            Playlist.delete().where(Playlist.id == playlist_id).execute()
            return links
        except Exception as e:
            self.log.error(f"drop_playlist {playlist_id}: {e}")
            return 0

    def get_hidden_playlist_ids(self):
        """Ids of the Spotify playlists a `hidden` or `trash` box names.

        Being in the account's library says nothing about whether a playlist is
        meant to be mixed in: a box marked hidden is the statement that its
        content is kept OUT of the general mix. The AUTO `playlists` source drew
        from every library playlist regardless, so a hidden box's playlist
        surfaced in the auto mix (observed with "Liv", 2026-09-24). Time windows
        are ignored on purpose — a window says when the box plays a line, not
        whether the box claims it — and so are `#`-disabled lines."""
        ids = set()
        for b in Box.select(Box.data).where(Box.option_type.in_(('hidden', 'trash'))):
            for _applies, payload in boxdirectives.iter_lines(b.data or ''):
                m = _re.match(r'spotify:playlist:([A-Za-z0-9]+)', payload or '')
                if m:
                    ids.add(m.group(1))
        return ids

    def get_all_cached_playlist_ids(self, in_library_only=False):
        """Return IDs of all playlists that have at least one cached track.
        With *in_library_only*, skip the ones that left the account's library —
        their cache is kept, but nothing should be played from them any more."""
        rows = (PlaylistTrack.select(PlaylistTrack.playlist_id)
                .group_by(PlaylistTrack.playlist_id))
        ids = [r.playlist_id for r in rows]
        if not in_library_only:
            return ids
        gone = {p.id for p in Playlist.select(Playlist.id)
                .where(Playlist.id.in_(ids) & (Playlist.in_library == False))}  # noqa: E712
        return [i for i in ids if i not in gone]

    def set_playlists_in_library(self, library_ids):
        """Flag which cached playlists are still in the account's library.
        *library_ids* must come from a COMPLETE listing — a truncated one would
        mark half the library as gone."""
        if not library_ids:
            return 0
        try:
            Playlist.update(in_library=True).where(Playlist.id.in_(list(library_ids))).execute()
            return (Playlist.update(in_library=False)
                    .where(Playlist.id.not_in(list(library_ids)))
                    .where((Playlist.in_library.is_null()) | (Playlist.in_library == True))  # noqa: E712
                    .execute())
        except Exception as e:
            self.log.error(f"set_playlists_in_library: {e}")
            return 0

    def get_playlists_for_select(self, owner_id=None):
        """Cached playlists for the edition picker. owned=True if owner_id matches.

        Playlists explicitly known to have left the account (in_library False) are
        hidden: the cache keeps their rows so their tracks stay attributable, but
        offering a deleted playlist as an edition target is a dead end. NULL means
        'not assessed yet' and is kept."""
        rows = list(Playlist.select(Playlist.id, Playlist.name, Playlist.uri, Playlist.owner_id)
                    .where((Playlist.in_library.is_null()) | (Playlist.in_library == True))  # noqa: E712
                    .order_by(Playlist.name))
        out = []
        for p in rows:
            out.append({
                'id':   p.id,
                'name': p.name or p.id,
                'uri':  p.uri or f'spotify:playlist:{p.id}',
                'owned': bool(owner_id) and p.owner_id == owner_id,
            })
        return out

    def get_playlists_with_track(self, track_uri):
        """Names/ids of cached playlists currently containing the track."""
        rows = list(PlaylistTrack.select(PlaylistTrack.playlist_id)
                    .where(PlaylistTrack.track_uri == track_uri))
        ids = [r.playlist_id for r in rows]
        if not ids:
            return []
        names = {p.id: (p.name or p.id)
                 for p in Playlist.select(Playlist.id, Playlist.name)
                 .where(Playlist.id.in_(ids)
                        & ((Playlist.in_library.is_null()) | (Playlist.in_library == True)))}  # noqa: E712
        # Only playlists still in the account: a deleted one must not show as a
        # current membership (its link rows are kept for history).
        return [{'id': i, 'name': names[i]} for i in ids if i in names]

    def remove_playlist_track(self, playlist_id, track_uri):
        PlaylistTrack.delete().where(
            (PlaylistTrack.playlist_id == playlist_id) & (PlaylistTrack.track_uri == track_uri)
        ).execute()

    def reconcile_playlist_tracks(self, playlist_id, current_uris):
        """Drop playlist↔track links no longer present in the Spotify playlist
        (tracks removed directly on Spotify). `current_uris` = the FULL current
        set of the playlist — callers MUST pass it only after a complete fetch.
        An empty set legitimately means the playlist was emptied."""
        try:
            cond = (PlaylistTrack.playlist_id == playlist_id)
            if current_uris:
                cond = cond & (PlaylistTrack.track_uri.not_in(list(current_uris)))
            return PlaylistTrack.delete().where(cond).execute()
        except Exception as e:
            self.log.error(f"reconcile_playlist_tracks: {e}")
            return 0

    def get_random_played_track_uris(self, limit):
        """Last-resort fallback: random spotify tracks from play history."""
        rows = list(Track.select(Track.uri)
                    .where((Track.read_count > 0) & (Track.storage == 'sp')))
        uris = [r.uri for r in rows]
        if not uris:
            return []
        random.shuffle(uris)
        return uris[:limit]

    # ─── Liked tracks ──────────────────────────────────────────────────────────

    # ─── Which disk am I? (the cache pool) ────────────────────────────────────
    # Every method from here to the end of the offline section has two answers,
    # and one question decides between them: does this instance share the music
    # volume with the others? `shared` — the default — keeps every pre-existing
    # behaviour, so these branches only change the case they exist for. See
    # `offline.cache_pool`.

    @property
    def _pool(self):
        from o2m_core import offline
        return offline.cache_pool()

    def _pool_is_shared(self):
        from o2m_core import offline
        return offline.is_shared_pool()

    def cache_place(self, uri, spoken=False, video=False):
        """(folder, stem) an item's file is given in the offline cache — the
        facts it is named after, read here, the naming in o2m_core/cachelayout.py."""
        from o2m_core import cachelayout
        row, album, artist, channel = None, None, '', ''
        try:
            row = (Track.select(Track.name, Track.album_id, Track.channel_id,
                                Track.track_number, Track.published_at)
                   .where(Track.uri == uri).first())
            if row is not None and row.album_id and not spoken:
                album = Album.select(Album.name, Album.artist_name).where(Album.id == row.album_id).first()
            if row is not None and not spoken and not (album and album.artist_name):
                a = (Artist.select(Artist.name)
                     .join(TrackArtist, on=(TrackArtist.artist_id == Artist.id))
                     .where(TrackArtist.track_uri == uri)
                     .order_by(TrackArtist.position).first())
                artist = a.name if a else ''
            if spoken:
                ids = self._channels_for(uri) or ([row.channel_id] if row is not None and row.channel_id else [])
                if ids:
                    ch = (PodcastChannel.select(PodcastChannel.title)
                          .where(PodcastChannel.id.in_(ids)).first())
                    channel = (ch.title if ch else '') or ''
        except Exception as e:
            print(f"cache_place({uri}): {e}")
        title = (row.name if row is not None else '') or ''
        if spoken:
            return cachelayout.spoken_place(uri, channel, getattr(row, 'published_at', '') or '',
                                            title, video=video)
        return cachelayout.music_place((album.artist_name if album else '') or artist,
                                       (album.name if album else '') or '',
                                       getattr(row, 'track_number', 0), title)

    def record_cache_membership(self, pairs):
        """(uri, view path) pairs a fill served — CacheMembership. Re-serving
        moves `served_at`, which orders a box's playlists newest first."""
        from o2m_core.o2mmodels import CacheMembership
        import hashlib
        now = datetime.datetime.utcnow()
        rows = {}
        for uri, path in pairs:
            if uri and path:
                key = hashlib.sha1(f"{uri}\n{path}".encode('utf-8')).hexdigest()
                rows[key] = {'key': key, 'uri': uri, 'path': path, 'served_at': now}
        if not rows:
            return 0
        (CacheMembership.insert_many(list(rows.values()))
         .on_conflict(update={CacheMembership.served_at: now}).execute())
        return len(rows)

    def _held_files(self):
        """{uri: local_uri} of everything this pool holds a file for."""
        if not self._pool_is_shared():
            return {r.uri: r.path for r in LocalFile.select(LocalFile.uri, LocalFile.path)
                    .where(LocalFile.pool == self._pool) if r.path}
        return {r.uri: r.local_uri for r in Track.select(Track.uri, Track.local_uri)
                .where(Track.local_uri.is_null(False) & (Track.local_uri != '')) if r.local_uri}

    def _static_memberships(self, held):
        """(view path, uri) for the held tracks a PINNED box names outright — a
        playlist, an album, an artist line. What the nightly pass downloads for
        the box: it belongs to the box whether or not it has been served yet."""
        from o2m_core import cachelayout
        out = []
        for box in Box.select(Box.uid, Box.description, Box.data).where(Box.favorite == 1):
            folder = cachelayout.box_folder(box.description, box.uid)
            for _now, line in boxdirectives.iter_lines(box.data or ''):
                parts = line.split(':')
                if len(parts) < 3 or parts[0] != 'spotify':
                    continue
                kind, cid = parts[1], parts[2]
                try:
                    if kind == 'playlist':
                        pl = Playlist.get_or_none(Playlist.id == cid)
                        name = pl.name if pl else ''
                        uris = [r.track_uri for r in PlaylistTrack.select(PlaylistTrack.track_uri)
                                .where(PlaylistTrack.playlist_id == cid).order_by(PlaylistTrack.position)]
                    elif kind == 'album':
                        al = Album.get_or_none(Album.id == cid)
                        name = al.name if al else ''
                        uris = [r.track_uri for r in AlbumTrack.select(AlbumTrack.track_uri)
                                .where(AlbumTrack.album_id == cid).order_by(AlbumTrack.position)]
                    elif kind == 'artist':
                        ar = Artist.get_or_none(Artist.id == cid)
                        name = ar.name if ar else ''
                        uris = [r.track_uri for r in TrackArtist.select(TrackArtist.track_uri)
                                .where(TrackArtist.artist_id == cid)]
                    elif kind == 'track':
                        name, uris = '', [line]
                    else:
                        continue
                except Exception as e:
                    print(f"_static_memberships({line}): {e}")
                    continue
                path = cachelayout.view_path([folder], cachelayout.source_label('', '', name))
                out.extend((path, u) for u in uris if u in held)
        return out

    def _box_labels(self):
        """`{uid: name}` for every stored box — what a view folder is called
        today. One query: a cache may hold a hundred memberships over a dozen
        boxes, and the name is the one part of a view path that can move."""
        try:
            return {b.uid: (b.description or '')
                    for b in Box.select(Box.uid, Box.description)}
        except Exception as e:
            print(f"_box_labels: {e}")
            return {}

    def cache_views(self, static_only=False):
        """The offline cache's box views: {'playlists': {path under Boxes/: [uri]},
        'items': {uri: {local_uri, title, seconds}}} — every playlist over what
        THIS pool holds. Served first is listed first; a box's static lines
        (what the nightly pass fetched for it) after what it served.

        `static_only`: the static lines alone — what spotdl stamps as still
        wanted before a nightly pass, since what a box once SERVED accumulates
        and stamping it would keep every file for ever."""
        from o2m_core import cachelayout
        from o2m_core.o2mmodels import CacheMembership
        held = self._held_files()
        pairs = []
        uris = [] if static_only else list(held)
        # A stored path carries the box's label as it was when the item was
        # served, so a renamed box would answer under BOTH names, each folder
        # holding only its own era's memberships. The current name is read
        # once and the paths are re-decorated with it; the static half below
        # already uses `box.description`, i.e. the name today.
        label_for = self._box_labels().get if uris else (lambda _uid: '')
        for i in range(0, len(uris), 500):
            for m in (CacheMembership.select(CacheMembership.uri, CacheMembership.path)
                      .where(CacheMembership.uri.in_(uris[i:i + 500]))
                      .order_by(CacheMembership.served_at.desc())):
                pairs.append((cachelayout.relabel_view_path(m.path, label_for), m.uri))
        pairs.extend(self._static_memberships(held))
        lists = cachelayout.playlists(pairs)
        listed = {u for lst in lists.values() for u in lst}
        items = {}
        listed = list(listed)
        for i in range(0, len(listed), 500):
            for t in (Track.select(Track.uri, Track.name, Track.duration_ms)
                      .where(Track.uri.in_(listed[i:i + 500]))):
                items[t.uri] = {'local_uri': held.get(t.uri), 'title': t.name or '',
                                'seconds': int((t.duration_ms or 0) / 1000)}
        for u in listed:
            items.setdefault(u, {'local_uri': held.get(u), 'title': '', 'seconds': 0})
        return {'playlists': lists, 'items': items}

    def get_local_uri(self, spotify_uri):
        """Return the local file URI for a spotify:track: URI, or None.

        A named pool answers from its OWN registry and deliberately does not
        fall back to `Track.local_uri`: that column holds whatever disk wrote
        last, and reading another instance's path is exactly what made a Pi
        report a track as held and then fail to open it.
        """
        if not self._pool_is_shared():
            row = LocalFile.get_or_none(
                (LocalFile.pool == self._pool) & (LocalFile.uri == spotify_uri))
            return (row.path or None) if row else None
        try:
            t = Track.get_by_id(spotify_uri)
            return t.local_uri or None
        except Track.DoesNotExist:
            return None

    def spotify_uri_for_local(self, local_uri):
        """The spotify:track: uri whose download is `local_uri`, or None — the
        reverse of get_local_uri, for when the in-memory map has been lost."""
        if not self._pool_is_shared():
            row = LocalFile.get_or_none(
                (LocalFile.pool == self._pool) & (LocalFile.path == local_uri))
            return row.uri if row else None
        try:
            t = Track.get_or_none(Track.local_uri == local_uri)
            if t:
                return t.uri
            # The same download can exist in several box folders of the cache
            # (…/cache/<box uid>/X.mp3 and …/cache/Chill_Work/X.mp3) while
            # local_uri names only one, so a play of the other copy mapped to
            # nothing and its stats went to a row keyed on the file (found on
            # "View From The Other Side", 2026-10-11: 115 such file rows). The file
            # NAME is the track: match on it. RIGHT() rather than LIKE, since the
            # url-escaped name is full of '%'.
            name = '/' + str(local_uri).rsplit('/', 1)[-1]
            if len(name) > 8:
                row = db.execute_sql(
                    "SELECT uri FROM track WHERE local_uri IS NOT NULL AND uri LIKE %s "
                    "AND RIGHT(local_uri, %s) = %s LIMIT 1",
                    ('spotify:track:%', len(name), name)).fetchone()
                if row:
                    return row[0]
            return None
        except Exception:
            return None

    def set_local_uri(self, spotify_uri, local_uri):
        """Store (or clear) the local file URI for a spotify:track: URI.

        A named pool writes its own row and never touches `Track.local_uri`:
        that path is substituted into the Mopidy tracklist by `_resolve_uri`, so
        writing this disk's path there would make the OTHER instances fail to
        play a track they would have streamed.
        """
        if not self._pool_is_shared():
            if not local_uri:
                LocalFile.delete().where(
                    (LocalFile.pool == self._pool)
                    & (LocalFile.uri == spotify_uri)).execute()
                return
            # REPLACE rather than update-or-insert: the row has no column this
            # could reset (the caution learned on `save_playlist` and
            # `in_library` does not apply), and one statement cannot race.
            LocalFile.replace(pool=self._pool, uri=spotify_uri, path=local_uri,
                              at=datetime.datetime.utcnow()).execute()
            return
        Track.insert({'uri': spotify_uri, 'local_uri': local_uri}).on_conflict(
            action='update', update={'local_uri': local_uri}
        ).execute()

    def clear_local_uri_by_file(self, local_uri):
        """Forget a file that has been deleted — in THIS pool only.

        Unregistering is not tidiness: a row outliving its file makes
        `_resolve_uri` substitute a path that is not there. A named pool must
        therefore drop its own row and leave every other pool's alone.
        """
        if not self._pool_is_shared():
            LocalFile.delete().where(
                (LocalFile.pool == self._pool)
                & (LocalFile.path == local_uri)).execute()
            return
        Track.update(local_uri=None).where(Track.local_uri == local_uri).execute()

    # ─── Offline: the queue between a device and spotdl ───────────────────────
    # A device can only hold a track the server holds as a file. These four
    # methods are the whole hand-off: the UI asks, spotdl serves, `local_uri`
    # says it landed. Nothing here decides WHAT to download — that is the UI's
    # tracklist — and nothing here downloads; spotdl remains the only thing that
    # runs spotdl.

    OFFLINE_MAX_TRIES = 3
    # Spoken items (episodes, YouTube videos) wait under their own state. The
    # database is shared with instances on older code, whose spotdl worker takes
    # every 'pending' row and hands it to spotdl — which would SEARCH Spotify
    # for a podcast uri and download whatever came back.
    SPOKEN_PENDING = 'pending_spoken'

    @staticmethod
    def _is_spoken_cacheable(uri):
        from o2m_core import offline
        return (offline.is_spoken_uri(uri) and '#' in uri) or offline.is_youtube_uri(uri)

    def request_offline(self, uris, retry_failed=False):
        """Queue the Spotify tracks we have no file for. Returns those queued.

        `retry_failed` is off by default, and that default is the whole point.
        A client polls this endpoint while it waits, so resurrecting every
        'failed' row on each poll made the give-up decision unreachable: spotdl
        re-downloaded the same unfetchable tracks every 30s for ever, the tries
        counter climbing, the UI reporting 'being fetched by the server' with no
        end. Retrying is a deliberate act (the person presses download again),
        and even then it stops at OFFLINE_MAX_TRIES.

        A 'done' row whose file has since been swept by the cache cleaner IS
        re-queued: what is asked is whether the bytes are on THIS instance's
        disk, not whether some instance once registered them."""
        from o2m_core import offline
        wanted = []
        for uri in uris or []:
            if not uri or not (uri.startswith('spotify:track:')
                               or self._is_spoken_cacheable(uri)):
                continue
            # A registered row is not a file HERE. `local_uri` is one global column
            # over several disks — the numbered instances share a music volume, the
            # Raspberry Pi shares none — so a track the server downloaded reads as
            # held by everyone. A device on an instance without that file was then
            # never queued at all: describe() answered 'pending' and nothing ever
            # fetched it. file_present keeps today's answer wherever the volume is
            # not mounted, so this only changes the case it is meant to change.
            local = self.get_local_uri(uri)
            if local and offline.file_present(local):
                continue
            # A row nothing will ever read is not a queue, it is a leak: the
            # device re-asks every minute and the counter never moves. An
            # instance with no music downloader says `unavailable` through
            # describe() instead, so refuse the row here too.
            if (uri.startswith('spotify:track:')
                    and not offline.music_downloader_present()):
                continue
            wanted.append(uri)
        if not wanted:
            return []
        rows = self._queue_rows(wanted)
        now = datetime.datetime.utcnow()
        fresh, revive = [], {}
        for u in wanted:
            r = rows.get(u)
            waiting = self.SPOKEN_PENDING if self._is_spoken_cacheable(u) else 'pending'
            if r is None:
                fresh.append({'uri': u, 'requested_at': now, 'state': waiting, 'tries': 0})
            elif r.state in ('pending', self.SPOKEN_PENDING):
                pass                                   # already waiting; leave it alone
            elif r.state == 'done':
                revive[u] = waiting                    # the file went away, fetch it again
            elif retry_failed and (r.tries or 0) < self.OFFLINE_MAX_TRIES:
                revive[u] = waiting
        if fresh:
            self._queue_insert(fresh)
        for waiting in set(revive.values()):
            self._queue_revive([u for u, w in revive.items() if w == waiting], waiting, now)
        return [r['uri'] for r in fresh] + list(revive)

    # The queue has two stores, and which one is used is the pool's answer:
    # `OfflineRequest` keyed on the uri alone for the shared pool — what spotdl
    # and every older image poll — and `OfflineClaim` keyed `(pool, uri)` for an
    # instance with its own disk. Three operations, so three one-line branches
    # rather than three copies of `request_offline`.

    def _queue_rows(self, uris):
        """`uri -> row` for those of `uris` already queued in this pool."""
        if not self._pool_is_shared():
            return {r.uri: r for r in OfflineClaim.select().where(
                OfflineClaim.pool == self._pool, OfflineClaim.uri.in_(list(uris)))}
        return {r.uri: r for r in OfflineRequest.select().where(
            OfflineRequest.uri.in_(list(uris)))}

    def _queue_insert(self, fresh):
        """Add rows this pool now waits for. `fresh` is dicts without `pool`."""
        if not self._pool_is_shared():
            pool = self._pool
            OfflineClaim.insert_many(
                [dict(r, pool=pool) for r in fresh]).on_conflict_ignore().execute()
            return
        OfflineRequest.insert_many(fresh).on_conflict_ignore().execute()

    def _queue_revive(self, uris, waiting, now):
        """Put rows back in the waiting state — the file went away, or a retry."""
        if not self._pool_is_shared():
            OfflineClaim.update(state=waiting, requested_at=now).where(
                OfflineClaim.pool == self._pool,
                OfflineClaim.uri.in_(list(uris))).execute()
            return
        OfflineRequest.update(state=waiting, requested_at=now).where(
            OfflineRequest.uri.in_(list(uris))).execute()

    def offline_queue(self, limit=25, spoken=False):
        """Pending requests, oldest first — what spotdl polls for. Music and
        spoken items are two queues: two downloaders, see SPOKEN_PENDING.

        A named pool serves only its OWN rows, and that is the half that stops
        the theft: this query is what the server's spotdl reaches through its
        own API, and asked on the shared store it returned the Pi's requests
        too — which is how a track the Pi queued ended up on the server's disk.
        An isolated pool likewise never takes a shared row: the file would land
        where the asker cannot read it."""
        waiting = self.SPOKEN_PENDING if spoken else 'pending'
        if not self._pool_is_shared():
            rows = (OfflineClaim.select()
                    .where(OfflineClaim.pool == self._pool,
                           OfflineClaim.state == waiting)
                    .order_by(OfflineClaim.requested_at.asc())
                    .limit(limit))
        else:
            rows = (OfflineRequest.select()
                    .where(OfflineRequest.state == waiting)
                    .order_by(OfflineRequest.requested_at.asc())
                    .limit(limit))
        return [{'uri': r.uri, 'tries': r.tries or 0} for r in rows]

    def offline_request_done(self, uri, ok=True, note=None):
        """Close one request. A failure keeps the row: it is the only trace of
        a track spotdl cannot find, and the UI reads it to stop waiting."""
        if not self._pool_is_shared():
            OfflineClaim.update(
                state='done' if ok else 'failed',
                tries=OfflineClaim.tries + 1,
                note=(note or None),
            ).where(OfflineClaim.pool == self._pool,
                    OfflineClaim.uri == uri).execute()
            return
        OfflineRequest.update(
            state='done' if ok else 'failed',
            tries=OfflineRequest.tries + 1,
            note=(note or None),
        ).where(OfflineRequest.uri == uri).execute()

    def count_local_tracks(self):
        """How many tracks THIS instance holds as a file — its offline pool."""
        if not self._pool_is_shared():
            return (LocalFile.select()
                    .where(LocalFile.pool == self._pool,
                           LocalFile.path.is_null(False), LocalFile.path != '')
                    .count())
        return (Track.select()
                .where(Track.local_uri.is_null(False), Track.local_uri != '')
                .count())

    def offline_request_states(self, uris):
        """`uri -> state` for the subset that is queued at all."""
        if not uris:
            return {}
        if not self._pool_is_shared():
            rows = OfflineClaim.select().where(
                OfflineClaim.pool == self._pool, OfflineClaim.uri.in_(list(uris)))
        else:
            rows = OfflineRequest.select().where(OfflineRequest.uri.in_(list(uris)))
        return {r.uri: ('pending' if r.state == self.SPOKEN_PENDING else r.state)
                for r in rows}

    def finished_local_files(self, local_uris):
        """The subset of `local_uris` whose track is a spoken item heard to the
        end — what the cache drops first. Music has no such state: a song heard
        to the end is a song one may want again."""
        local_uris = [u for u in (local_uris or []) if u]
        if not local_uris:
            return []
        from o2m_core import offline
        out = []
        for i in range(0, len(local_uris), 500):
            for r in (Track.select(Track.uri, Track.local_uri)
                      .where(Track.local_uri.in_(local_uris[i:i + 500]),
                             Track.read_count_end > 0)):
                if offline.is_spoken_uri(r.uri) or offline.is_youtube_uri(r.uri):
                    out.append(r.local_uri)
        return out

    def mark_track_liked(self, uri, liked_at=None):
        """Set liked=1 on a track row (create it if needed)."""
        if isinstance(liked_at, str):
            try:
                liked_at = datetime.datetime.strptime(liked_at, '%Y-%m-%dT%H:%M:%SZ')
            except Exception:
                liked_at = None
        updates = {
            'liked':    1,
            'liked_at': liked_at or datetime.datetime.utcnow(),
        }
        Track.insert({**updates, 'uri': uri}).on_conflict(
            action='update',
            update=updates,
        ).execute()

    def reconcile_liked(self, liked_uris):
        """Clear liked=1 on SPOTIFY tracks no longer in the Spotify liked set
        (un-likes done directly on Spotify). `liked_uris` = the COMPLETE set
        currently liked. Callers MUST pass it only after a complete fetch, and skip
        the call when the set is empty (guarded here too) so a transient empty API
        response can never wipe every like.

        Scoped to `spotify:track:` deliberately. The heart writes `liked` for ANY
        uri — a podcast episode included, which is what makes "Favourite episodes"
        possible — and an episode can never appear in Spotify's saved set. Without
        the scope this reconciliation silently un-liked every episode on the next
        sync: verified, a freshly liked episode came back at liked=0."""
        if not liked_uris:
            return 0
        try:
            return (Track.update(liked=0, liked_at=None)
                    .where((Track.liked == 1)
                           & Track.uri.startswith('spotify:track:')
                           & (Track.uri.not_in(list(liked_uris))))
                    .execute())
        except Exception as e:
            self.log.error(f"reconcile_liked: {e}")
            return 0

    def get_liked_track_uris(self):
        """Return the liked MUSIC uris. Every caller fills a music mix (the AUTO
        favorites bucket, spotify:library2), and a liked episode or video is a like
        too: it reached 'Auto music' 12 times and was skipped 12 times. Spoken
        content has its own lines (infos:library, podcasts:unfinished, meta_*)."""
        return [t.uri for t in Track.select(Track.uri).where(
            (Track.liked == 1)
            & (Track.uri.startswith('spotify:track:') | Track.uri.startswith('local:'))
            & ((Track.option_type.is_null()) | ~(Track.option_type << ['podcast', 'info'])))]

    # ─── CacheMeta ─────────────────────────────────────────────────────────────

    # Static fallback thresholds when no Spotify total reference is available
    _CACHE_STATIC_MIN = {
        'liked':           20,
        'artists':         10,
        'albums':           5,
        'playlist_tracks': 50,
    }

    def get_cache_meta(self, key):
        """Return (value_int, updated_at) for *key*, or (None, None) if absent."""
        try:
            row = CacheMeta.get_by_id(key)
            return row.value_int, row.updated_at
        except CacheMeta.DoesNotExist:
            return None, None
        except (ValueError, OverflowError):
            # Corrupt updated_at (e.g. MySQL DATETIME int stored in a BIGINT/TimestampField).
            # Reset the row so warmup re-runs cleanly.
            self.set_cache_meta(key, 0)
            return 0, None

    def get_cache_meta_prefixed(self, prefix):
        """{key-without-prefix: bool(value_int)} for every CacheMeta key under *prefix*."""
        try:
            return {r.key[len(prefix):]: bool(r.value_int)
                    for r in CacheMeta.select().where(CacheMeta.key.startswith(prefix))}
        except Exception as e:
            self.log.error(f"get_cache_meta_prefixed({prefix}): {e}")
            return {}

    def delete_cache_meta(self, key):
        CacheMeta.delete().where(CacheMeta.key == key).execute()

    def set_cache_meta(self, key, value_int):
        """Upsert a CacheMeta entry with current timestamp."""
        CacheMeta.insert({
            'key':        key,
            'value_int':  value_int,
            'updated_at': datetime.datetime.utcnow(),
        }).on_conflict_replace().execute()

    # ── Radio France cache (shows + taxonomies) ────────────────────────────

    def upsert_rf_shows(self, rows):
        """Index Radio France shows for keyword search — into PodcastChannel, the
        single channel table. Keyed by the show page url, which is also what
        Track.channel_id points at, so a show is described in exactly one place."""
        rows = [r for r in (rows or []) if (r.get('url') or '').strip() and r.get('name')]
        if not rows:
            return 0
        now = datetime.datetime.utcnow()
        payload = [{
            'id': r['url'].strip(), 'kind': 'rf', 'rf_id': r.get('rf_id'),
            'title': r['name'], 'title_norm': _normalize_genre(r['name'])[:255],
            'url': r['url'].strip(), 'station': r.get('station') or '',
            'image_url': '', 'cached_at': now,
        } for r in rows]
        saved = 0
        for i in range(0, len(payload), 200):
            chunk = payload[i:i + 200]
            try:
                # feed_url is deliberately NOT preserved: it is discovered separately
                # and a catalogue refresh must never wipe it.
                PodcastChannel.insert_many(chunk).on_conflict(
                    action='update',
                    update={PodcastChannel.title: PodcastChannel.title},
                    preserve=[PodcastChannel.title, PodcastChannel.title_norm,
                              PodcastChannel.url, PodcastChannel.station,
                              PodcastChannel.rf_id, PodcastChannel.kind,
                              PodcastChannel.cached_at],
                ).execute()
                saved += len(chunk)
            except Exception as e:
                print(f"upsert_rf_shows error: {e}")
        return saved

    def merge_rfshow_into_channels(self):
        """Fold the retired rfshow table into podcastchannel, once.

        Kept as raw SQL and tolerant of the table being gone: this instance has
        already migrated and dropped it, but another one on the same schema may
        still carry it."""
        try:
            rows = list(db.execute_sql(
                "SELECT id, title, url, station FROM rfshow WHERE url IS NOT NULL AND url != ''"
            ).fetchall())
        except Exception:
            return 0          # table already dropped — nothing to do
        if not rows:
            return 0
        n = self.upsert_rf_shows([{'rf_id': r[0], 'name': r[1], 'url': r[2], 'station': r[3]}
                                  for r in rows])
        print(f"merge_rfshow_into_channels: {n} shows folded into podcastchannel")
        return n

    def upsert_rf_taxonomies(self, rows):
        """Index RF themes/tags — the vocabulary behind 'rf:sujet:'."""
        rows = [r for r in (rows or []) if r.get('id') and r.get('title')]
        if not rows:
            return 0
        now = datetime.datetime.utcnow()
        payload = [{
            'id': r['id'], 'kind': (r.get('kind') or '').upper(), 'title': r['title'],
            'title_norm': _normalize_genre(r['title'])[:255],
            'path': r.get('path') or '', 'cached_at': now,
        } for r in rows]
        saved = 0
        for i in range(0, len(payload), 200):
            chunk = payload[i:i + 200]
            try:
                RfTaxonomy.insert_many(chunk).on_conflict(
                    action='update',
                    update={RfTaxonomy.title: RfTaxonomy.title},
                    preserve=[RfTaxonomy.title, RfTaxonomy.title_norm,
                              RfTaxonomy.kind, RfTaxonomy.path, RfTaxonomy.cached_at],
                ).execute()
                saved += len(chunk)
            except Exception as e:
                print(f"upsert_rf_taxonomies error: {e}")
        return saved

    def get_channel_feed(self, cid):
        """The feed backing a channel, if known."""
        try:
            ch = PodcastChannel.get_or_none(PodcastChannel.id == cid)
            return (ch.feed_url or '') if ch else ''
        except Exception:
            return ''

    @staticmethod
    def _channel_ref(uri):
        """What a channel is known by, from any uri that names it or one of its
        episodes: 'podcast+<feed>[#guid]' → the feed (O2M's ?max_results= hint
        dropped), 'rf:show:<page>' and 'web:<page>' → the page, anything else
        as it is."""
        ref = (uri or '').strip()
        if ref.startswith('podcast+'):
            ref = ref[len('podcast+'):].split('#', 1)[0]
            ref = _re.sub(r'[?&]max_results=\d+$', '', ref)
        elif ref.startswith('rf:show:'):
            ref = ref[len('rf:show:'):]
        elif ref.startswith(('web:', 'xp:')):
            ref = ref.split(':', 1)[1]
        return ref

    def _channels_for(self, uri):
        """Every PodcastChannel row that stands for this channel. Usually one, but
        a Radio France show can be registered twice — under its show id or page
        (kind 'rf', the feed in feed_url) and under its feed (kind 'rss') — and a
        setting has to hold whichever of the two an episode resolves to."""
        ref = self._channel_ref(uri)
        ids, feeds = set(), set()
        try:
            if ref:
                # 'rf:show:<page>' names the show by its page: the row's id when
                # the box path registered it, its url when the catalogue did.
                for ch in PodcastChannel.select(PodcastChannel.id, PodcastChannel.feed_url).where(
                        (PodcastChannel.id == ref) | (PodcastChannel.feed_url == ref)
                        | (PodcastChannel.url == ref)):
                    ids.add(ch.id)
                    if ch.feed_url:
                        feeds.add(ch.feed_url)
                # ...and the twin registered under the feed itself.
                feeds.discard(ref)
                if feeds:
                    for ch in PodcastChannel.select(PodcastChannel.id).where(
                            PodcastChannel.id.in_(list(feeds)) | PodcastChannel.feed_url.in_(list(feeds))):
                        ids.add(ch.id)
            # An episode whose uri does not carry its feed (a 'web:' media, a bare
            # Radio France mp3) points at its channel through Track.channel_id.
            if uri and not ids:
                row = Track.select(Track.channel_id).where(Track.uri == uri).first()
                if row and row.channel_id:
                    ids.add(row.channel_id)
                # A video also answers to the playlists holding it.
                if uri.startswith(('yt:', 'youtube:')):
                    ids.update(v.channel for v in ChannelVideo.select(ChannelVideo.channel)
                               .where(ChannelVideo.uri == uri))
        except Exception as e:
            print(f"_channels_for error: {e}")
        return sorted(ids)

    _CHANNEL_SETTINGS = ('ad_skip_s', 'volume_boost_pct')

    def get_channel_setting(self, uri, field):
        """A channel's own setting (ad_skip_s, volume_boost_pct) for this uri — a
        channel or one of its episodes. 0 when unset or unknown; the largest when
        several rows stand for the channel."""
        assert field in self._CHANNEL_SETTINGS
        ids = self._channels_for(uri)
        if not ids:
            return 0
        col = getattr(PodcastChannel, field)
        try:
            vals = [getattr(ch, field) or 0 for ch in
                    PodcastChannel.select(col).where(PodcastChannel.id.in_(ids))]
            return max(vals) if vals else 0
        except Exception:
            return 0

    def set_channel_setting(self, uri, field, value, title=''):
        """Store a channel setting on every row standing for this channel. A feed
        listed from a box but never registered gets its row here: the setting
        must not depend on a warmup having happened to pass by."""
        assert field in self._CHANNEL_SETTINGS
        value = max(0, int(value or 0)) or None
        ids = self._channels_for(uri)
        if not ids:
            # Only a feed or a YouTube line can be registered from its uri alone: a
            # show page or a web page is not a feed, and a row claiming it is would
            # be wrong.
            ref = self._channel_ref(uri)
            if (uri or '').startswith(('yt:playlist:', 'youtube:playlist:')):
                self.register_yt_channel(uri, title)
                ids = [uri]
            elif not (uri or '').startswith('podcast+') or not ref.startswith('http'):
                return []
            else:
                self.upsert_podcast_channel(ref, 'rss', title=title or '', url=ref, feed_url=ref)
                ids = [ref]
        PodcastChannel.update({field: value}).where(PodcastChannel.id.in_(ids)).execute()
        return ids

    def sync_box_channels(self, found):
        """Write which channels the boxes name onto the channel table.

        `found`: box line → {'label', 'type', 'boxes', 'title'}, as scanned by
        O2mToMopidy._scan_box_channels. Each line is matched to EVERY row standing
        for its channel (`_channels_for`: a Radio France show can be registered
        under its page and under its feed); a line with none gets one — a feed
        under its feed url, a show under its page, a YouTube channel under its
        line. Rows no box names any more lose `in_boxes`, and with it their place
        in the listings; their settings and episodes stay. Returns the number of
        lines written."""
        touched = set()
        for line, f in found.items():
            ids = self._channels_for(line)
            if not ids:
                ref = self._channel_ref(line)
                if line.startswith('podcast+') and ref.startswith('http'):
                    self.upsert_podcast_channel(ref, 'rss', title=f.get('title') or f.get('label') or '',
                                                url=ref, feed_url=ref)
                    ids = [ref]
                elif line.startswith('rf:show:') and ref.startswith('http'):
                    self.upsert_podcast_channel(ref, 'rf', title=f.get('title') or f.get('label') or '',
                                                url=ref)
                    ids = [ref]
                elif line.startswith(('yt:playlist:', 'youtube:playlist:')):
                    pid = line.split(':', 2)[2]
                    self.upsert_podcast_channel(line, 'yt', title=f.get('title') or f.get('label') or '',
                                                url='https://www.youtube.com/playlist?list=' + pid)
                    ids = [line]
                else:
                    continue
            PodcastChannel.update({
                PodcastChannel.box_line: line,
                PodcastChannel.label: f.get('label') or None,
                PodcastChannel.spoken_type: f.get('type') or 'podcast',
                PodcastChannel.in_boxes: ','.join(f.get('boxes') or []) or None,
            }).where(PodcastChannel.id.in_(list(ids))).execute()
            touched.update(ids)
        stale = PodcastChannel.update({PodcastChannel.in_boxes: None}).where(
            PodcastChannel.in_boxes.is_null(False))
        if touched:
            stale = stale.where(PodcastChannel.id.not_in(list(touched)))
        stale.execute()
        return len(found)

    def box_channel_rows(self):
        """The channels the boxes name, one per box line: the rows `in_boxes`
        marks, a channel registered twice folded into one (the row with a
        picture and a title wins)."""
        by_line = {}
        for ch in (PodcastChannel.select().where(PodcastChannel.in_boxes.is_null(False))
                   .order_by(PodcastChannel.id)):
            cur = by_line.get(ch.box_line)
            if cur is None or (bool(ch.image_url), bool(ch.title)) > (bool(cur.image_url), bool(cur.title)):
                by_line[ch.box_line] = ch
        return list(by_line.values())

    def register_yt_channel(self, line, title=''):
        """Make sure a YouTube channel (its uploads line) has a row, so its
        videos can point at it and it can carry settings. An existing row keeps
        its title: a box's label or an earlier read is not overwritten."""
        if not line:
            return
        try:
            if PodcastChannel.get_or_none(PodcastChannel.id == line) is None:
                self.upsert_podcast_channel(
                    line, 'yt', title=title or '',
                    url='https://www.youtube.com/playlist?list=' + line.split(':', 2)[2])
        except Exception as e:
            print(f"register_yt_channel: {e}")

    def link_channel_videos(self, line, uris):
        """File these videos under a YouTube playlist, so its settings reach them."""
        rows = [{'key': hashlib.sha1(f'{line}\n{u}'.encode()).hexdigest(), 'channel': line, 'uri': u}
                for u in uris if u]
        if rows:
            ChannelVideo.insert_many(rows).on_conflict_ignore().execute()

    def get_channel_ad_skip(self, uri):
        """Seconds of pre-roll to skip for the channel of this uri."""
        return self.get_channel_setting(uri, 'ad_skip_s')

    def set_channel_ad_skip(self, uri, seconds, title=''):
        return self.set_channel_setting(uri, 'ad_skip_s', seconds, title)

    # ── Duplicate tracks (o2m_core/duplicates.py) ────────────────────────────
    _alias_memo = (0.0, {})

    def track_alias_map(self, ttl=60):
        """{merged-away uri: canonical uri}. Memoised briefly: every instance
        shares the table and asks on each played uri; a merge made on another
        instance is honoured within a minute."""
        import time as _t
        at, m = DatabaseHandler._alias_memo
        if _t.monotonic() - at < ttl:
            return m
        try:
            m = {a.uri: a.canonical for a in TrackAlias.select(TrackAlias.uri, TrackAlias.canonical)}
        except Exception:
            m = {}
        DatabaseHandler._alias_memo = (_t.monotonic(), m)
        return m

    def _forget_aliases(self):
        DatabaseHandler._alias_memo = (0.0, {})

    def duplicate_rows(self):
        """Every Spotify track with a name, its main artist and its length — what
        duplicates.find_groups reads. One query, ~80k rows."""
        out = []
        cur = db.execute_sql(
            "SELECT t.uri, t.name, t.duration_ms, t.read_count, t.read_count_end, "
            "t.last_read_date, t.album_id, ta.artist_id, t.liked, t.isrc "
            "FROM track t JOIN trackartist ta ON ta.track_uri = t.uri AND ta.position = 0 "
            "WHERE t.uri LIKE %s AND t.name IS NOT NULL", ('spotify:track:%',))
        for uri, name, ms, rc, rce, last, album, artist, liked, isrc in cur.fetchall():
            out.append({'uri': uri, 'name': name, 'duration_ms': ms, 'read_count': rc or 0,
                        'read_count_end': rce or 0, 'last_read_date': last,
                        'album_id': album, 'artist': artist, 'liked': liked or 0, 'isrc': isrc})
        return out

    def set_isrc(self, uri, code):
        Track.update(isrc=(code or '')[:32]).where(Track.uri == uri).execute()

    def dismissed_duplicate_keys(self):
        try:
            return {d.key for d in DuplicateDismissed.select(DuplicateDismissed.key)}
        except Exception:
            return set()

    def dismiss_duplicates(self, uris):
        from o2m_core import duplicates as _dup
        key = _dup.group_key(uris)
        DuplicateDismissed.insert(key=key, dismissed_at=datetime.datetime.utcnow()).on_conflict_ignore().execute()
        return key

    def names_for(self, album_ids=(), artist_ids=()):
        albums, artists = {}, {}
        if album_ids:
            albums = {a.id: a.name for a in Album.select(Album.id, Album.name).where(Album.id << list(album_ids))}
        if artist_ids:
            artists = {a.id: a.name for a in Artist.select(Artist.id, Artist.name).where(Artist.id << list(artist_ids))}
        return albums, artists

    _MERGE_FIELDS = ('read_count', 'read_count_end', 'skipped_count', 'last_read_date',
                     'last_play_seq', 'read_end', 'liked', 'disliked')

    @staticmethod
    def _epoch(v):
        if isinstance(v, datetime.datetime):
            if v.tzinfo is None:
                v = v.replace(tzinfo=datetime.timezone.utc)
            return int(v.timestamp())
        return v

    def merge_tracks(self, keep, others):
        """Fold `others` into `keep`: counters summed into keep's row (see
        duplicates.merged_counters), their play log re-pointed to keep, their own
        counters zeroed, and an alias recorded so their future plays count on
        keep. Each alias keeps a snapshot for unmerge_track. Returns the merged
        counters."""
        from o2m_core import duplicates as _dup
        others = [u for u in dict.fromkeys(others) if u and u != keep]
        aliases = self.track_alias_map(ttl=0)
        if not others or keep in aliases:
            raise ValueError('nothing to merge, or the kept track is itself merged away')
        k = Track.get_or_none(Track.uri == keep)
        rows = [Track.get_or_none(Track.uri == u) for u in others]
        if k is None or any(r is None for r in rows):
            raise ValueError('unknown track')
        as_dict = lambda t: {f: getattr(t, f) for f in self._MERGE_FIELDS}
        merged = _dup.merged_counters(as_dict(k), [as_dict(r) for r in rows])
        now = datetime.datetime.utcnow()
        with db.atomic():
            for r in rows:
                raw_ids = [x[0] for x in db.execute_sql(
                    "SELECT Id FROM stats_raw WHERE uri = %s", (r.uri,)).fetchall()]
                if raw_ids:
                    db.execute_sql("UPDATE stats_raw SET uri = %s WHERE uri = %s", (keep, r.uri))
                snap = {f: self._epoch(getattr(r, f)) for f in self._MERGE_FIELDS}
                snap['raw_ids'] = raw_ids
                TrackAlias.insert(uri=r.uri, canonical=keep, merged_at=now,
                                  snapshot=json.dumps(snap)).on_conflict(
                    action='update', update={TrackAlias.canonical: keep, TrackAlias.merged_at: now,
                                             TrackAlias.snapshot: json.dumps(snap)}).execute()
                # Earlier merges INTO this one now point at keep too.
                TrackAlias.update(canonical=keep).where(TrackAlias.canonical == r.uri).execute()
                Track.update(read_count=0, read_count_end=0, skipped_count=0,
                             last_play_seq=None).where(Track.uri == r.uri).execute()
            Track.update(**merged).where(Track.uri == keep).execute()
        self._forget_aliases()
        try:
            self._rescore(keep)
        except Exception as e:
            print(f"merge_tracks rescore: {e}")
        return merged

    def unmerge_track(self, uri):
        """Undo one merge: the version's counters and play log come back, and are
        taken off the canonical row (plays made since stay where they landed)."""
        a = TrackAlias.get_or_none(TrackAlias.uri == uri)
        if a is None:
            raise ValueError('not merged')
        snap = json.loads(a.snapshot or '{}')
        keep = a.canonical
        with db.atomic():
            ids = snap.get('raw_ids') or []
            if ids:
                db.execute_sql("UPDATE stats_raw SET uri = %s WHERE Id IN (" + ','.join(['%s'] * len(ids)) + ")",
                               [uri] + list(ids))
            k = Track.get_or_none(Track.uri == keep)
            if k is not None:
                Track.update(**{f: max(0, (getattr(k, f) or 0) - int(snap.get(f) or 0))
                                for f in ('read_count', 'read_count_end', 'skipped_count')}
                             ).where(Track.uri == keep).execute()
            restore = {f: snap.get(f) for f in ('read_count', 'read_count_end', 'skipped_count',
                                                 'last_play_seq', 'read_end')}
            if snap.get('last_read_date'):
                restore['last_read_date'] = datetime.datetime.utcfromtimestamp(snap['last_read_date'])
            Track.update(**restore).where(Track.uri == uri).execute()
            a.delete_instance()
        self._forget_aliases()
        for u in (keep, uri):
            try:
                self._rescore(u)
            except Exception as e:
                print(f"unmerge_track rescore: {e}")
        return keep

    def _rescore(self, uri):
        """Popularity of one track now, rather than at the next daily batch."""
        from o2m_core.popularity import compute_popularity, is_scorable, DEFAULT_PRIOR_COMPLETION
        t = Track.get_or_none(Track.uri == uri)
        if t is None or not is_scorable(t.uri, t.option_type):
            return
        first = db.execute_sql("SELECT MIN(read_date) FROM stats_raw WHERE uri = %s", (uri,)).fetchone()
        pl = db.execute_sql("SELECT COUNT(DISTINCT playlist_id) FROM playlisttrack WHERE track_uri = %s",
                            (uri,)).fetchone()
        score = round(compute_popularity(
            t.read_end, t.read_count, t.read_count_end, t.skipped_count,
            last_read_date=t.last_read_date, liked=t.liked, option_type=t.option_type,
            disliked=t.disliked, prior_completion=self.get_completion_prior() or DEFAULT_PRIOR_COMPLETION,
            first_played_at=first[0] if first else None, playlist_count=(pl[0] if pl else 0) or 0,
            now=datetime.datetime.utcnow()), 4)
        Track.update(popularity=score).where(Track.uri == uri).execute()

    def get_play_limit(self, uri):
        """Seconds this radio plays before moving on (Track.play_limit_s), 0 = no limit."""
        try:
            row = Track.select(Track.play_limit_s).where(Track.uri == uri).first()
            return int(row.play_limit_s or 0) if row else 0
        except Exception:
            return 0

    def set_play_limit(self, uri, seconds):
        """Store a radio's play limit (0 clears it). Creates the row if absent: a
        station is set up before it has ever been played."""
        val = max(0, int(seconds or 0)) or None
        Track.insert({'uri': uri, 'play_limit_s': val}).on_conflict(
            action='update', update={'play_limit_s': val},
        ).execute()

    def get_radio_volume_boost(self, uri):
        """How much louder, in %, this radio plays (Track.volume_boost_pct), 0 = none."""
        try:
            row = Track.select(Track.volume_boost_pct).where(Track.uri == uri).first()
            return int(row.volume_boost_pct or 0) if row else 0
        except Exception:
            return 0

    def set_radio_volume_boost(self, uri, pct):
        """Store a radio's volume boost (0 clears it). Creates the row if absent,
        like set_play_limit."""
        val = max(0, int(pct or 0)) or None
        Track.insert({'uri': uri, 'volume_boost_pct': val}).on_conflict(
            action='update', update={'volume_boost_pct': val},
        ).execute()

    def count_rf_shows(self):
        try:
            return PodcastChannel.select(PodcastChannel.id).where(PodcastChannel.kind == 'rf').count()
        except Exception:
            return 0

    def count_rf_taxonomies(self):
        try:
            return RfTaxonomy.select(RfTaxonomy.id).count()
        except Exception:
            return 0

    def search_rf_shows(self, query, limit=15, offset=0):
        """Keyword search over the RF show catalogue, in directory row shape.
        Ordered so OFFSET paging is stable (MySQL OFFSET without ORDER BY is
        undefined and would overlap/skip rows between pages)."""
        q = _normalize_genre(query or '')
        if not q:
            return []
        try:
            rows = (PodcastChannel.select()
                    .where((PodcastChannel.kind == 'rf')
                           & PodcastChannel.title_norm.contains(q))
                    .order_by(PodcastChannel.title_norm, PodcastChannel.id)
                    .limit(limit).offset(offset))
            out = []
            for s in rows:
                if not s.url:
                    continue
                out.append({'name': s.title, 'uri': 'rf:show:' + s.url,
                            'image': '', 'sub': _RF_STATION_LABELS.get(s.station or '', 'Radio France'),
                            'source': 'radiofrance'})
            return out
        except Exception as e:
            print(f"search_rf_shows error: {e}")
            return []

    def find_rf_taxonomy(self, keyword):
        """Resolve a user keyword to RF taxonomy ids. Accepts a raw id. Exact
        title match first, then 'contains'; THEME wins over TAG (broader)."""
        kw = (keyword or '').strip()
        if not kw:
            return []
        if _re.match(r'^[0-9a-f-]{30,}_\d+$', kw, _re.I):
            return [{'id': kw, 'kind': 'THEME', 'title': kw, 'path': ''}]
        n = _normalize_genre(kw)
        try:
            hits = list(RfTaxonomy.select().where(RfTaxonomy.title_norm == n))
            if not hits:
                hits = list(RfTaxonomy.select()
                            .where(RfTaxonomy.title_norm.contains(n))
                            .order_by(fn.CHAR_LENGTH(RfTaxonomy.title_norm))
                            .limit(5))
            hits.sort(key=lambda t: 0 if (t.kind or '').upper() == 'THEME' else 1)
            return [{'id': t.id, 'kind': (t.kind or '').upper(), 'title': t.title,
                     'path': getattr(t, 'path', '') or ''} for t in hits]
        except Exception as e:
            print(f"find_rf_taxonomy error: {e}")
            return []

    def list_rf_theme_children(self, parent_path=None):
        """Direct children of a theme path — the browsable half of the subject
        vocabulary. Only THEMES form a hierarchy (12 roots / 89 / 242); the 1146
        tags carry no path at all, so they are flat and stay searchable only."""
        parent = (parent_path or '').strip('/')
        depth = parent.count('/') + 1 if parent else 0
        out = []
        try:
            sel = RfTaxonomy.select().where((RfTaxonomy.kind == 'THEME')
                                            & (RfTaxonomy.path.is_null(False))
                                            & (RfTaxonomy.path != ''))
            if parent:
                sel = sel.where(RfTaxonomy.path.startswith(parent + '/'))
            rows = [t for t in sel if (t.path or '').count('/') == depth]
            paths = {(t.path or '') for t in
                     RfTaxonomy.select(RfTaxonomy.path).where(RfTaxonomy.kind == 'THEME')}
            for t in sorted(rows, key=lambda x: (x.title or '').lower()):
                pfx = (t.path or '') + '/'
                out.append({'id': t.id, 'title': t.title, 'path': t.path,
                            'has_children': any(p.startswith(pfx) for p in paths)})
        except Exception as e:
            print(f"list_rf_theme_children error: {e}")
        return out

    def get_rf_taxonomy_by_path(self, path):
        try:
            t = RfTaxonomy.get_or_none((RfTaxonomy.kind == 'THEME') & (RfTaxonomy.path == (path or '').strip('/')))
            return {'id': t.id, 'title': t.title, 'path': t.path} if t else None
        except Exception:
            return None

    def list_rf_taxonomies(self, kind=None, query='', limit=200):
        """Subjects for the box-editor selector."""
        try:
            sel = RfTaxonomy.select()
            if kind:
                sel = sel.where(RfTaxonomy.kind == kind.upper())
            q = _normalize_genre(query or '')
            if q:
                sel = sel.where(RfTaxonomy.title_norm.contains(q))
            return [{'id': t.id, 'title': t.title, 'kind': (t.kind or '').upper()}
                    for t in sel.order_by(RfTaxonomy.title_norm).limit(limit)]
        except Exception as e:
            print(f"list_rf_taxonomies error: {e}")
            return []

    def count_cached(self, entity_type):
        """Count locally cached entries for *entity_type*."""
        try:
            if entity_type == 'liked':
                return Track.select().where(Track.liked == 1).count()
            if entity_type == 'artists':
                return Artist.select().where(Artist.followed == 1).count()
            if entity_type == 'albums':
                return Album.select().where(Album.saved == 1).count()
            if entity_type == 'playlist_tracks':
                return PlaylistTrack.select().count()
            if entity_type == 'genres':
                return ArtistGenre.select(ArtistGenre.artist_id).distinct().count()
        except Exception:
            pass
        return 0

    def is_cache_rich(self, entity_type, fill_rate=0.5):
        """True if cached count >= fill_rate * Spotify total (or static min fallback)."""
        count = self.count_cached(entity_type)
        total_ref, _ = self.get_cache_meta(f'total_{entity_type}')
        if total_ref and total_ref > 0:
            return count >= total_ref * fill_rate
        # Static fallback
        return count >= self._CACHE_STATIC_MIN.get(entity_type, 10)

    def is_album_track_cache_fresh(self, album_id):
        """True if AlbumTrack count matches album.total_tracks AND cache is within TTL."""
        try:
            album = Album.get_by_id(album_id)
            cached_count = AlbumTrack.select().where(AlbumTrack.album_id == album_id).count()
            if cached_count == 0:
                return False
            # If we know the total, require a full cache before considering it fresh
            if album.total_tracks and cached_count < album.total_tracks:
                return False
            return self.is_cache_fresh(album.cached_at, 'album_track')
        except Exception:
            return False

    # ─── Stats dashboard ───────────────────────────────────────────────────────

    def get_stats_mood(self):
        """Return mood tag distribution and scatter data for the stats dashboard."""
        try:
            mood_counts = {}
            for row in db.execute_sql(
                "SELECT COALESCE(mood, 'null') AS m, COUNT(*) AS cnt FROM track GROUP BY m"
            ):
                mood_counts[row[0]] = row[1]

            scatter = []
            rows = db.execute_sql(
                """
                SELECT t.energy, t.valence, COALESCE(t.mood, 'unknown') AS mood,
                       t.name, a.name AS artist_name
                FROM track t
                LEFT JOIN trackartist ta ON ta.track_uri = t.uri AND ta.position = 0
                LEFT JOIN artist a ON a.id = ta.artist_id
                WHERE t.energy IS NOT NULL AND t.valence IS NOT NULL
                ORDER BY t.read_count_end DESC
                LIMIT 2000
                """
            )
            for r in rows:
                scatter.append({
                    'energy': r[0],
                    'valence': r[1],
                    'mood': r[2],
                    'name': r[3] or '',
                    'artist': r[4] or '',
                })
            return {'mood_distribution': mood_counts, 'scatter': scatter}
        except Exception as e:
            print(f"get_stats_mood error: {e}")
            return {'mood_distribution': {}, 'scatter': []}

    def get_stats_tracks(self):
        """Return histogram data for read_end, read_count, read_count_end, last_read_date."""
        result = {
            'read_end_hist': [],
            'read_count_hist': [],
            'read_count_end_hist': [],
            'last_read_hist': [],
        }
        try:
            buckets_20 = [i / 20 for i in range(21)]
            read_end_counts = [0] * 20
            for row in db.execute_sql(
                "SELECT read_end FROM track WHERE read_end > 0 AND read_end IS NOT NULL"
            ):
                v = float(row[0])
                idx = min(int(v * 20), 19)
                read_end_counts[idx] += 1
            result['read_end_hist'] = [
                [round(buckets_20[i], 2), round(buckets_20[i + 1], 2), read_end_counts[i]]
                for i in range(20)
            ]
        except Exception as e:
            print(f"get_stats_tracks read_end error: {e}")

        count_buckets = [(0, 5), (5, 10), (10, 20), (20, 50), (50, None)]
        for col, key in [('read_count', 'read_count_hist'), ('read_count_end', 'read_count_end_hist')]:
            try:
                hist = []
                for lo, hi in count_buckets:
                    if hi is None:
                        row = db.execute_sql(
                            f"SELECT COUNT(*) FROM track WHERE {col} >= {lo}"
                        ).fetchone()
                        hist.append([lo, None, row[0]])
                    else:
                        row = db.execute_sql(
                            f"SELECT COUNT(*) FROM track WHERE {col} >= {lo} AND {col} < {hi}"
                        ).fetchone()
                        hist.append([lo, hi, row[0]])
                result[key] = hist
            except Exception as e:
                print(f"get_stats_tracks {col} error: {e}")

        try:
            months = []
            for row in db.execute_sql(
                """
                SELECT DATE_FORMAT(FROM_UNIXTIME(last_read_date), '%%Y-%%m') AS month,
                       COUNT(*) AS cnt
                FROM track
                WHERE last_read_date IS NOT NULL
                  AND last_read_date > UNIX_TIMESTAMP(DATE_SUB(NOW(), INTERVAL 12 MONTH))
                GROUP BY month
                ORDER BY month ASC
                """
            ):
                months.append({'month': row[0], 'count': row[1]})
            result['last_read_hist'] = months
        except Exception:
            try:
                months = []
                for row in db.execute_sql(
                    """
                    SELECT strftime('%%Y-%%m', datetime(last_read_date, 'unixepoch')) AS month,
                           COUNT(*) AS cnt
                    FROM track
                    WHERE last_read_date IS NOT NULL
                      AND last_read_date > strftime('%%s', date('now', '-12 months'))
                    GROUP BY month
                    ORDER BY month ASC
                    """
                ):
                    months.append({'month': row[0], 'count': row[1]})
                result['last_read_hist'] = months
            except Exception as e:
                print(f"get_stats_tracks last_read error: {e}")

        return result

    # Map every raw Track.option_type onto a display category bucket.
    # Library-side (real tracks) vs adjacent/new vs sidelined vs media.
    _STATS_CATEGORY_MAP = {
        'library':     'library',
        'normal':      'library',
        'favorites':   'favorites',
        'incoming':    'incoming',
        'new':         'new',
        '':            'new',
        'new_mopidy':  'new',
        'hidden':      'hidden_trash',
        'trash':       'hidden_trash',
        'podcast':     'podcast_info',
        'info':        'podcast_info',
    }
    # Display order of categories in the comparative dashboard.
    _STATS_CATEGORY_ORDER = [
        'library', 'favorites', 'incoming', 'new', 'hidden_trash', 'podcast_info', 'other',
    ]

    def get_stats_breakdown(self):
        """Comparative track stats split by option_type category and by provenance.

        Library-side categories (library/favorites/incoming) hold the tracks really
        kept in the user's albums & playlists; `new` holds the adjacent tracks fed by
        history and album/artist warmups. For every category we expose popularity
        (read_end), play counts (read_count / read_count_end), skips, liked & mood
        fill rates, plus a provenance split (playlist > album > artist > unknown).
        """
        # One pass over `track`, grouped by (option_type, provenance). We aggregate
        # SUM + COUNT (not AVG) so several option_types can be merged into one display
        # bucket with correct weighted averages afterwards. Provenance priority:
        #   playlist (in a PlaylistTrack) > album (album_id set) > artist (TrackArtist) > unknown.
        # CASE / EXISTS are standard SQL → works on both MySQL and SQLite.
        sql = """
            SELECT t.option_type AS otype,
                   CASE
                     WHEN EXISTS (SELECT 1 FROM playlisttrack pt WHERE pt.track_uri = t.uri) THEN 'playlist'
                     WHEN t.album_id IS NOT NULL AND t.album_id <> '' THEN 'album'
                     WHEN EXISTS (SELECT 1 FROM trackartist ta WHERE ta.track_uri = t.uri) THEN 'artist'
                     ELSE 'unknown'
                   END AS prov,
                   COUNT(*)                                                     AS cnt,
                   SUM(t.read_end)                                              AS s_read_end,
                   SUM(t.read_count)                                            AS s_read_count,
                   SUM(t.read_count_end)                                        AS s_read_count_end,
                   SUM(t.skipped_count)                                         AS s_skipped,
                   SUM(CASE WHEN t.liked = 1 THEN 1 ELSE 0 END)                 AS n_liked,
                   SUM(CASE WHEN t.mood IS NOT NULL AND t.mood <> '_' THEN 1 ELSE 0 END) AS n_mood
            FROM track t
            GROUP BY t.option_type, prov
        """

        # Accumulator per category bucket.
        def _blank():
            return {
                'count': 0, 's_read_end': 0.0, 's_read_count': 0, 's_read_count_end': 0,
                's_skipped': 0, 'liked': 0, 'mood_filled': 0,
                'provenance': {'playlist': 0, 'album': 0, 'artist': 0, 'unknown': 0},
            }

        cats = {}
        try:
            for row in db.execute_sql(sql):
                otype, prov, cnt = (row[0] or ''), row[1], int(row[2] or 0)
                cat = self._STATS_CATEGORY_MAP.get(otype, 'other')
                acc = cats.setdefault(cat, _blank())
                acc['count']            += cnt
                acc['s_read_end']       += float(row[3] or 0)
                acc['s_read_count']     += int(row[4] or 0)
                acc['s_read_count_end'] += int(row[5] or 0)
                acc['s_skipped']        += int(row[6] or 0)
                acc['liked']            += int(row[7] or 0)
                acc['mood_filled']      += int(row[8] or 0)
                if prov not in acc['provenance']:
                    prov = 'unknown'
                acc['provenance'][prov] += cnt
        except Exception as e:
            print(f"get_stats_breakdown error: {e}")
            return {'categories': [], 'totals': {}}

        def _finalize(cat, acc):
            n = acc['count'] or 1
            return {
                'category':         cat,
                'count':            acc['count'],
                'avg_read_end':     round(acc['s_read_end'] / n, 3),
                'avg_read_count':   round(acc['s_read_count'] / n, 2),
                'avg_read_count_end': round(acc['s_read_count_end'] / n, 2),
                'avg_skipped':      round(acc['s_skipped'] / n, 2),
                'liked':            acc['liked'],
                'liked_pct':        round(100 * acc['liked'] / n, 1),
                'mood_filled':      acc['mood_filled'],
                'mood_pct':         round(100 * acc['mood_filled'] / n, 1),
                'provenance':       acc['provenance'],
            }

        categories = []
        for cat in self._STATS_CATEGORY_ORDER:
            if cat in cats:
                categories.append(_finalize(cat, cats[cat]))
        # Any unexpected bucket not in the predefined order.
        for cat in cats:
            if cat not in self._STATS_CATEGORY_ORDER:
                categories.append(_finalize(cat, cats[cat]))

        # Grand totals (all tracks combined).
        grand = _blank()
        for acc in cats.values():
            for k in ('count', 's_read_end', 's_read_count', 's_read_count_end',
                      's_skipped', 'liked', 'mood_filled'):
                grand[k] += acc[k]
            for p in grand['provenance']:
                grand['provenance'][p] += acc['provenance'][p]
        totals = _finalize('all', grand)

        return {'categories': categories, 'totals': totals}

    def get_playlist_log(self, limit=100):
        """Recent hard playlist mutations from the dedicated PlaylistLog table.

        Each row is a real add/remove of a track to/from a playlist (or saved
        tracks), recorded by `_log_playlist_change` whenever update_stat_track
        promotes/demotes a track between option_type buckets.
        """
        rows = []
        try:
            cur = db.execute_sql(
                "SELECT event_date, action, from_option_type, to_option_type, "
                "track_name, track_uri, playlist_name, playlist_uri, username "
                "FROM playlistlog ORDER BY event_date DESC LIMIT %d" % int(limit)
            )
            for r in cur:
                rows.append({
                    'event_date':       int(r[0]) if r[0] is not None else None,
                    'action':           r[1],
                    'from_option_type': r[2],
                    'to_option_type':   r[3],
                    'track_name':       r[4],
                    'track_uri':        r[5],
                    'playlist_name':    r[6],
                    'playlist_uri':     r[7],
                    'username':         r[8],
                })
        except Exception as e:
            print(f"get_playlist_log error: {e}")
        return {'log': rows}


if __name__ == "__main__":

    models = generate_models(db)
    print('MODEL TAG')
    print_model(models['box'])

    mydb = DatabaseHandler()

    print('ALL TAGS')
    boxs = mydb.get_all_boxs()
    pprint.pprint(boxs)

    print('creating')
    mydb.create_box('super_uid2', 'super_media')

    print('searching')
    for box in Box.select().where(Box.uid.contains('super')):
        print(box)

        print('removing')
        box.delete_instance() 
    
    print('searching')
    for box in Box.select().where(Box.uid.contains('super')):
        print(box)
    
    # create_tables()