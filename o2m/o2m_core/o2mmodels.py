import sys, datetime
from peewee import (
    AutoField,
    CharField,
    IntegerField,
    TextField,
    TimestampField,
    FloatField,
    BooleanField,
    BlobField,
    CompositeKey,
    Model,
    InterfaceError,
    MySQLDatabase,
    SQL,
)
from playhouse.migrate import migrate, MySQLMigrator, SqliteDatabase, SqliteMigrator
from playhouse.shortcuts import ReconnectMixin

sys.path.append(".")
import o2m_core.util as util
from o2m_core.sqlitedb import O2mSqlite


class ReconnectMySQLDatabase(ReconnectMixin, MySQLDatabase):
    """MySQL, with one close-and-retry when the connection turns out to be dead.

    `reconnect_errors` is widened with `InterfaceError` because the mixin's own
    list — 2006, 2013, 2014, 4031 — does not cover the state it leaves behind
    when its retry ALSO fails: peewee then keeps a dead connection it believes
    is open, and every later query raises `InterfaceError(0, '')` for ever.
    Reproduced on the Pi: after a stalled query, `SELECT 1` raised that, and the
    same `SELECT 1` succeeded the moment the handle was closed. An empty
    fragment matches any InterfaceError, which is what we want — it means "this
    handle is not usable", and the answer to that is always to open a new one.
    The mixin retries once and then propagates, so this cannot loop.
    """

    reconnect_errors = ReconnectMixin.reconnect_errors + ((InterfaceError, ''),)


"""
DATABASE INIT
TODO 
    * Verifier la structure de la base et mettre à jour ou créer le schéma si nécessaire

"""
config_o2m = util.get_config_file("o2m.conf")["o2m"]


def _db_timeout(key, default):
    """A socket timeout for the database connection, in seconds; 0 waits for ever.

    Without one, pymysql reads with no deadline, and that is not a theoretical
    risk. Measured on the Raspberry Pi (2026-10-23): a response that never
    arrived left the client blocked in recv() while the server reported that very
    connection as `Sleep`, having already answered — so o2m never finished
    starting, and no restart could get past it. `ReconnectMixin`, which exists to
    recover from exactly a lost connection, could never fire either: a hang
    raises nothing to recover from. A timeout turns it into
    `OperationalError(2013, 'Lost connection ... (timed out)')`, and '2013' is in
    that mixin's own list, so the reconnect-and-retry it was built for happens.

    The default is deliberately generous rather than tight. This value is shared
    with the instances whose database is a container on the same host, where a
    batch pass can hold a cursor for a while, and a timeout shorter than a real
    query would invent a failure where there was none. It is a net under a dead
    socket, not a deadline on the work.
    """
    try:
        value = int(str(config_o2m[key]).strip()) if key in config_o2m else default
    except (TypeError, ValueError):
        value = default
    return value if value > 0 else None


if "db_type" in config_o2m:
    db_type = config_o2m["db_type"]
    if db_type == "mysql":
        db_username = config_o2m["db_username"]
        db_password = config_o2m["db_password"]
        db_host = config_o2m["db_host"]
        db_port = int(config_o2m["db_port"])
        db_name = config_o2m["db_name"]
        db = ReconnectMySQLDatabase(
            db_name, host=db_host, user=db_username, password=db_password, port=db_port,
            connect_timeout=_db_timeout("db_connect_timeout", 15),
            read_timeout=_db_timeout("db_read_timeout", 180),
            write_timeout=_db_timeout("db_write_timeout", 180),
        )
    elif db_type == "sqlite":
        database_path = config_o2m["db_sqlite_path"]
        db = O2mSqlite(database_path)

# Si rien n'est spécifié -> base par défaut
if db == None:
    db = O2mSqlite("data.db")


# Where the database is, for the one question that must be answerable without
# connecting to it: is it reachable at all. None for sqlite, which is a file.
DB_ENDPOINT = ((db_host, db_port)
               if isinstance(db, MySQLDatabase) else None)

# A probe must be BOUNDED, and `connect_timeout` is 15s by default — a net
# under a dead socket, deliberately generous because it is shared with the
# instances whose database is a container on the same host. Paying that on a
# request path, every cadence, is not acceptable, so the probe asks the only
# question it needs: can this host be reached. A plain socket, no driver, no
# credentials. If the host answers but MySQL is broken, the first real query
# says so (`DbState.note_failure`) — which is the better witness anyway.
PROBE_TIMEOUT = 2.0


def probe_reachable(timeout=PROBE_TIMEOUT):
    """Raise unless the database can be reached. Cheap, bounded, silent."""
    if DB_ENDPOINT is None:
        return True                     # a local file: there is no link to lose
    import socket
    host, port = DB_ENDPOINT
    with socket.create_connection((host, int(port)), timeout=timeout):
        return True


"""
    MODEL STRUCTURE
"""


class BaseModel(Model):
    class Meta:
        database = db

class Box(BaseModel):
    uid = CharField(
        unique=True,
        index=True,
        primary_key=True,
    )  # Unique nfc or box id
    user = TextField(null=True)  # user text
    data = TextField(null=True)  # media uri or option
    data_alt = TextField(null=True)  # media uri or option
    description = TextField(null=True)  # description text
    read_count = IntegerField(default=0)  # Increment each time a tag is used
    last_read_date = TimestampField(null=True, utc=True)  # timestamp of last used date
    option_type = CharField(default='library')  # option card type : library (default), new (discover card:only play new tracks), favorites (preferred tracks), hidden (not considered by stats)
    option_sort = CharField(null=True)  # shuffle, (asc, desc : date of tracks/podcasts)
    option_duration = IntegerField(null=True)  # max duration of a media : mostly useful for radios
    option_max_results = IntegerField(null=True)  # Max results associated to tag
    option_discover_level = IntegerField(default=5)  # Discover level (0-10) associated to tag
    option_energy = FloatField(null=True)   # Target energy 0.0-1.0 (NULL = inherit global mood context)
    option_valence = FloatField(null=True)  # Target valence/ambiance 0.0-1.0 (NULL = inherit global mood context)
    favorite= IntegerField(default=0) #Bool (is the box pinned or not)
    public= IntegerField(default=0) #Bool (is the content shared or not)
    image_url = TextField(null=True)  # optional cover/thumbnail URL for the box

    '''def __str__(self):
        #return "TAG UID : {} | MEDIA : {} | DESCRIPTION : {} | READ COUNT : {}| OPTION_TYPE : {}".format(self.uid, self.data, self.description, self.read_count, self.option_type)
        json_data = "{uid : "+self.uid+" , media : "+self.data+", description : "+self.description+" , read_count : "+self.read_count+" , option_type : "+self.option_type+" }"
        #json_data = json.dumps(model_to_dict(user_obj))
        json_data = json.dumps(json_data)
        return json_data'''
    
    def add_count(self):
        if self.read_count != None:
            self.read_count += 1
        else:
            self.read_count = 1
        self.last_read_date = datetime.datetime.utcnow()
        self.update()
        self.save()


class Track(BaseModel):
    uri = CharField(unique=True, index=True, primary_key=True)  # Unique uri
    last_read_date = TimestampField(null=True, utc=True)  # date
    read_position = IntegerField(default=0)  # description text
    read_end = FloatField(default=0.5)  # Rate average
    read_count = IntegerField(default=0)  # int
    read_count_end = IntegerField(default=0)  # int
    skipped_count = IntegerField(default=0)  # int
    in_library = TextField(default='')  # Uri track if exist
    day_time_average = IntegerField(default=0)  # int
    option_type = CharField(default='new')  # option card type : normal (default), new (discover card:only play new tracks), favorites (preferred tracks), hidden (not considered by stats)
    username = TextField(null=True)  # user text
    # Cache Spotify metadata
    name = TextField(null=True)          # track title
    duration_ms = IntegerField(null=True)
    track_number = IntegerField(null=True)
    album_id = CharField(null=True, index=True)  # → Album.id
    preview_url = TextField(null=True)
    cached_at = TimestampField(null=True, utc=True)
    storage = CharField(default='sp')    # 'sp' or 'local'
    liked = IntegerField(default=0)      # 1 = in liked tracks
    liked_at = TimestampField(null=True, utc=True)
    # The other pole of the heart: an EXPLICIT rejection, and the only signal that
    # takes effect on the first gesture. Skips are read statistically (a threshold
    # over several plays, see get_uris_podcasts_notread) because one skip may be an
    # accident; a dislike says it outright, so selection drops the track for good.
    # Kept apart from option_type='trash': that column is a lifecycle state, and
    # for spoken content it carries the podcast/info classification the whole
    # subsystem reads — overwriting it to reject one episode would break it.
    disliked = IntegerField(default=0)   # 1 = explicitly rejected, never selected again
    disliked_at = TimestampField(null=True, utc=True)
    local_uri = TextField(null=True)     # file:// URI if downloaded via spotdl
    mood = TextField(null=True)          # Last.fm mood: calm/energetic/dark/happy
    energy = FloatField(null=True)       # 0.0 (calm/sleep) → 1.0 (intense/metal)
    valence = FloatField(null=True)      # 0.0 (dark/sad) → 1.0 (joyful/euphoric)
    popularity = FloatField(null=True)   # composite popularity score [0,1], recomputed in batch (stats_v2)
    # default=None, or peewee stamps every new row with the time (its default for this
    # field): from June to December 2026 all tracks were born locked, so none was enriched.
    mood_edited_at = TimestampField(null=True, utc=True, default=None)  # set on MANUAL mood/energy/valence edit → locks the track against warmup overwrite
    mood_source = CharField(null=True, max_length=16)  # where mood/energy/valence come from: sound, tags, hand (NULL: before v39)
    tempo = FloatField(null=True)        # beats per minute, measured on the sound (audiofeatures)
    major = IntegerField(null=True)      # 1 major, 0 minor
    music_key = IntegerField(null=True)  # 0 = C … 11 = B
    sound_at = TimestampField(null=True, utc=True, default=None)  # when the sound was asked for, known or not
    published_at = CharField(null=True)  # episode publication date 'YYYY-MM-DD' (spoken content; feed/API formats vary)
    channel_id = CharField(null=True, index=True)  # → PodcastChannel.id (spoken content; one episode has exactly one channel)
    episode_key = CharField(null=True, index=True)  # Radio France episode-page id: the SAME episode reaches us as an RSS item and as an API episode, under different audio files
    # stats_raw.id of this track's last play — a monotonic sequence, so the number of
    # OTHER tracks played since is a rotation depth, which a mere elapsed time is not.
    last_play_seq = IntegerField(null=True)
    # Radios only: seconds a live stream plays before o2m moves to the next track
    # (the mirror of PodcastChannel.ad_skip_s, which skips the START of an
    # episode). A stream has no end of its own; NULL = it plays until stopped.
    play_limit_s = IntegerField(null=True)
    # The recording's international code, from the Web API (external_ids.isrc).
    # Two uris with the same ISRC are the same recording, published twice: that
    # is what lets duplicates be merged without asking (o2m_core/duplicates.py).
    # '' = asked, Spotify has none; NULL = never asked.
    isrc = CharField(null=True)
    # Radios only: how much louder, in %, the stream plays — the mixer is raised
    # when it starts and lowered back when it ends (PodcastChannel has the same
    # setting for the episodes of a channel). NULL = 0.
    volume_boost_pct = IntegerField(null=True)

    def __str__(self):
        return "URI : {} | LAST READ : {} | READ COUNT END : {}| SKIP COUNT : {} | READ POSITION : {} | READ END : {}| OPTION_TYPE : {}".format(
            self.uri,
            self.last_read_date,
            self.read_count_end,
            self.skipped_count,
            self.read_position,
            self.read_end,
            self.option_type
        )

    """def add_count(self):
        if self.read_count != None:
            self.read_count += 1
        else:
            self.read_count = 1
        self.last_read_date = datetime.datetime.utcnow()
        self.update()
        self.save()"""


class Stats_Raw(BaseModel):
    # The physical primary key is the auto-increment `Id` column (see SHOW CREATE
    # TABLE); read_date is a plain indexed timestamp, NOT the PK. Declaring read_date
    # primary_key=True here misled the ORM (a second-resolution "PK" that isn't unique
    # in the DB). Map the real PK so .save()/get_by_id behave correctly.
    id = AutoField()
    read_date = TimestampField(
        index=True, null=True, utc=True
    )  # date
    uri = CharField(default=0)
    read_hour = IntegerField(default=0)  # int
    username = TextField(null=True)  # user text
    origin = CharField(null=True, max_length=16)  # who chose it, see origin.py (NULL: unknown, or before v40)

    def __str__(self):
        return "URI : {} | LAST READ : {} | READ Hur : {}".format(
            self.uri, self.read_date, self.read_hour
        )


class PlaylistLog(BaseModel):
    """Audit log of playlist add/remove operations triggered by update_stat_track."""
    id = AutoField()
    event_date = TimestampField(utc=True)
    track_uri = CharField(index=True)
    track_name = TextField(null=True)
    playlist_uri = CharField()
    playlist_name = TextField(null=True)
    action = CharField()            # 'add' or 'remove'
    from_option_type = CharField(null=True)
    to_option_type = CharField(null=True)
    username = TextField(null=True)


# ─── Spotify local cache ───────────────────────────────────────────────────────

class Album(BaseModel):
    id = CharField(unique=True, index=True, primary_key=True)  # Spotify album ID
    uri = CharField(null=True)
    name = TextField(null=True)
    artist_name = TextField(null=True)  # denormalized main artist name
    album_type = CharField(null=True)   # album / single / compilation
    release_date = CharField(null=True) # kept as string (Spotify format varies)
    total_tracks = IntegerField(null=True)
    image_url = TextField(null=True)
    storage = CharField(default='sp')   # 'sp' or 'local'
    cached_at = TimestampField(null=True, utc=True)
    saved = IntegerField(default=0)     # 1 = in user's saved albums
    saved_at = TimestampField(null=True, utc=True)


class Artist(BaseModel):
    id = CharField(unique=True, index=True, primary_key=True)  # Spotify artist ID
    uri = CharField(null=True)
    name = TextField(null=True)
    popularity = IntegerField(null=True)
    followers = IntegerField(null=True)
    image_url = TextField(null=True)
    storage = CharField(default='sp')   # 'sp' or 'local'
    cached_at = TimestampField(null=True, utc=True)
    followed = IntegerField(default=0)  # 1 = user follows this artist
    followed_at = TimestampField(null=True, utc=True)


class Genre(BaseModel):
    id = AutoField()
    name = CharField(unique=True, index=True)


# ─── Join tables ───────────────────────────────────────────────────────────────

class MoodBefore(BaseModel):
    """The mood a track had before the sound replaced it: what an undo reads."""
    uri = CharField(primary_key=True)
    mood = CharField(null=True, max_length=16)
    energy = FloatField(null=True)
    valence = FloatField(null=True)


class TrackArtist(BaseModel):
    """N:N  track.uri ↔ artist.id"""
    track_uri = CharField(index=True)   # → Track.uri
    artist_id = CharField(index=True)   # → Artist.id
    position = IntegerField(default=0)  # 0 = main artist

    class Meta:
        indexes = ((('track_uri', 'artist_id'), True),)


class AlbumArtist(BaseModel):
    """N:N  album.id ↔ artist.id"""
    album_id = CharField(index=True)    # → Album.id
    artist_id = CharField(index=True)   # → Artist.id
    position = IntegerField(default=0)

    class Meta:
        indexes = ((('album_id', 'artist_id'), True),)


class ArtistGenre(BaseModel):
    """N:N  artist.id ↔ genre.id"""
    artist_id = CharField(index=True)   # → Artist.id
    genre_id = IntegerField(index=True) # → Genre.id

    class Meta:
        indexes = ((('artist_id', 'genre_id'), True),)


class TrackGenre(BaseModel):
    """N:N  track.uri ↔ genre.id — persists Last.fm track.getTopTags with weight."""
    track_uri = CharField(index=True)   # → Track.uri
    genre_id  = IntegerField(index=True) # → Genre.id
    weight    = IntegerField(default=0)  # Last.fm count

    class Meta:
        indexes = ((('track_uri', 'genre_id'), True),)


class AlbumGenre(BaseModel):
    """N:N  album.id ↔ genre.id — persists Last.fm album.getTopTags with weight."""
    album_id = CharField(index=True)    # → Album.id
    genre_id = IntegerField(index=True) # → Genre.id
    weight   = IntegerField(default=0)  # Last.fm count

    class Meta:
        indexes = ((('album_id', 'genre_id'), True),)


class TagFeature(BaseModel):
    """Data-driven tag → (energy, valence, mood) mapping. Replaces hardcoded dicts.
    Seeded at startup from SpotifyHandler class constants, then editable via UI."""
    tag      = CharField(primary_key=True, max_length=100)  # normalized tag name
    energy   = FloatField(null=True)    # 0.0–1.0
    valence  = FloatField(null=True)    # 0.0–1.0
    mood     = CharField(null=True, max_length=20)   # calm / energetic / dark / happy
    is_noise = IntegerField(default=0)  # 1 = filter this tag from scoring


class Playlist(BaseModel):
    id = CharField(unique=True, index=True, primary_key=True)  # Spotify playlist ID
    uri = CharField(null=True)
    name = TextField(null=True)
    description = TextField(null=True)
    owner_id = CharField(null=True)
    total_tracks = IntegerField(null=True)
    snapshot_id = CharField(null=True)  # used to detect playlist changes
    image_url = TextField(null=True)
    storage = CharField(default='sp')   # 'sp' or 'local'
    cached_at = TimestampField(null=True, utc=True)
    # False once the playlist has left the account's library. Spotify keeps a removed
    # playlist alive (and fetchable by id) for ~90 days, so its absence from the listing
    # is not a deletion: we stop drawing from it instead of erasing what we know of it.
    # NULL = never assessed, treated as in-library.
    in_library = BooleanField(null=True, default=True)


class PlaylistTrack(BaseModel):
    """N:N  playlist.id ↔ track.uri"""
    playlist_id = CharField(index=True)  # → Playlist.id
    track_uri = CharField(index=True)    # → Track.uri
    position = IntegerField(default=0)
    added_at = TimestampField(null=True, utc=True)

    class Meta:
        indexes = ((('playlist_id', 'track_uri'), True),)


class AlbumTrack(BaseModel):
    """N:N  album.id ↔ track.uri — ordered tracklist cache"""
    album_id = CharField(index=True)   # → Album.id
    track_uri = CharField(index=True)  # → Track.uri
    position = IntegerField(default=0)

    class Meta:
        indexes = ((('album_id', 'track_uri'), True),)


class OfflineRequest(BaseModel):
    """A track a listening device wants offline and the server has no file for.

    O2M already had an offline path and it is the OTHER one: spotdl downloads
    the pinned boxes into the music volume and writes `Track.local_uri`, which
    the fill substitutes for the Spotify uri. That cache only ever fed Mopidy.
    A browser cannot be fed a Spotify uri at all — librespot decrypts into
    GStreamer, never into a file — so the only music a device can hold is music
    the server holds as an actual file. This table is the hand-off: the UI posts
    what it is missing, the spotdl service polls it and downloads, and
    `local_uri` (written by the existing register endpoint) is what says the
    bytes arrived.

    Persisted rather than kept in memory: the wait is minutes to hours, and the
    two processes restart independently of each other and of the phone.
    """
    uri = CharField(primary_key=True)                  # the spotify:track: uri asked for
    requested_at = TimestampField(null=True, utc=True)
    state = CharField(default='pending', index=True)   # pending | done | failed
    tries = IntegerField(default=0)
    note = TextField(null=True)                        # last failure, for diagnosis


class OfflineClaim(BaseModel):
    """What one cache POOL wants — `OfflineRequest` for an instance that does
    not share the music volume.

    `OfflineRequest.uri` is the primary key, so the installation holds exactly
    one queue row per track, and over several disks that is wrong in both
    directions (measured 2026-10-23). The server already wanting a track means
    a Raspberry Pi cannot ask for it at all, the key colliding. And when the Pi
    asks first, the SERVER's spotdl drains the row — it polls its own API, which
    reads every `pending` row — so the file lands on the server's disk and the
    Pi is left with `state=done` pointing at a path it cannot open.

    Changing that key is not available: o2m_0 runs an older image against this
    same database and migrations here are additive only. Hence a second table
    keyed `(pool, uri)`. An older image cannot see it, which is precisely the
    property wanted — it keeps polling `OfflineRequest` and keeps serving the
    shared pool, while an instance with its own disk keeps its queue to itself.

    See `offline.cache_pool`: the default pool is `shared`, and for it nothing
    here is used at all.
    """
    pool = CharField()                                 # offline.cache_pool()
    uri = CharField()
    requested_at = TimestampField(null=True, utc=True)
    state = CharField(default='pending', index=True)   # pending | pending_spoken | done | failed
    tries = IntegerField(default=0)
    note = TextField(null=True)

    class Meta:
        primary_key = CompositeKey('pool', 'uri')


class LocalFile(BaseModel):
    """Where ONE pool holds the bytes behind a uri — `Track.local_uri` per disk.

    `local_uri` is a single column on a row shared by every instance, holding
    the path as MOPIDY sees it. Two instances with different disks cannot both
    answer through it: the last writer wins and everyone else reads a path that
    is not there. Worse than useless, because `_resolve_uri` substitutes that
    path into the Mopidy tracklist — so a Pi registering its own download there
    would make the SERVER fail to play a track it would otherwise have streamed.

    `Track.local_uri` stays the answer for the shared pool. It is what spotdl,
    the cache cleaner, `enforce_cache_cap` and every older image read and write,
    and the numbered instances sharing /home/o2m/music are right to share it.
    """
    pool = CharField()                                 # offline.cache_pool()
    uri = CharField()
    path = CharField(index=True)                       # Mopidy-shaped, like Track.local_uri
    at = TimestampField(null=True, utc=True)

    class Meta:
        primary_key = CompositeKey('pool', 'uri')


class ChannelVideo(BaseModel):
    """A YouTube video held by a playlist that is not its own channel's uploads.
    Track.channel_id says whose video it is, and a video sits in any number of
    playlists besides, so a playlist's settings (Skip intro, Volume boost) reach
    it through here. Written when the playlist's view is opened."""
    key = CharField(primary_key=True)                  # sha1(channel + '\n' + uri)
    channel = CharField()                              # PodcastChannel.id: the line
    uri = CharField(index=True)


class CacheMembership(BaseModel):
    """One item served by one box, from one source — what the offline cache's
    box views are written from (o2m_core/cachelayout.py, scenario B).

    A file lives ONCE in the cache (`Library/Artist/Album/…`); which boxes hold
    it is a graph, not a tree, so it is said by `.m3u8` playlists under
    `Boxes/`, and this table is what they list. `path` is the playlist's place:
    the box chain as folders (an included box under the box that included it)
    and the source last — `Auto music [A]/Chansons [C]/Playlist X`, or the box
    chain alone when the line names no source. Accumulates: a box holds what it
    ever served that is still in the cache; the expiry of the FILE is what makes
    an item leave every view."""
    key = CharField(primary_key=True)                  # sha1(uri + '\n' + path)
    uri = CharField(index=True)
    path = TextField()
    served_at = TimestampField(null=True, utc=True)


class CacheMeta(BaseModel):
    """Key/value store for cache health metrics and schema versioning.
    Reserved key: 'schema_version' (value_int = current schema version).
    Cache keys: total_liked, total_artists, total_albums, total_playlists
                warmup_liked_at, warmup_artists_at, warmup_albums_at, warmup_playlist_tracks_at
    """
    key = CharField(unique=True, index=True, primary_key=True)
    value_int = IntegerField(null=True)
    updated_at = TimestampField(null=True, utc=True)


class RfTaxonomy(BaseModel):
    """Radio France themes/tags (OpenAPI `taxonomies`) — the vocabulary behind
    the dynamic 'rf:sujet:<keyword>' box. `diffusions` filters take taxonomy
    IDs, never paths, so the id is the payload — but the path's DEPTH decides
    WHICH argument the id belongs to (themes / subthemes / subsubthemes), so it
    is stored too. Only themes carry one: for some tags it is null and the API
    raises on the field, so it is requested for THEME queries only.
    """
    id         = CharField(primary_key=True)        # "<uuid>_0"
    kind       = CharField(null=True, index=True)   # THEME | TAG
    title      = TextField(null=True)
    title_norm = CharField(null=True, index=True)
    path       = TextField(null=True)               # 'arts-divertissements/cinema'
    cached_at  = TimestampField(null=True, utc=True)


class PodcastChannel(BaseModel):
    """A podcast source: an RSS feed or a Radio France show.

    Episodes themselves stay in `Track` — that table is already a catalogue +
    stats hybrid (most of its rows have never been played) and it is what the
    lifecycle, the resume pool and the search buckets already read. What was
    missing is the SOURCE they belong to: an RSS episode carries its feed in its
    own uri, but a Radio France episode is a bare mp3 link that says nothing
    about its show — hence Track.channel_id.
    """
    id         = CharField(primary_key=True)        # feed url (rss) or RF show id
    kind       = CharField(null=True, index=True)   # 'rss' | 'rf' | 'yt' (a YouTube channel's uploads)
    title      = TextField(null=True)
    title_norm = CharField(null=True, index=True)
    url        = TextField(null=True)               # feed url, or the RF show page
    # The RSS feed backing this channel. For 'rss' it is the id itself; for 'rf'
    # it is discovered from the show page, and is what lets an API episode be
    # served as a normal 'podcast+<feed>#<guid>' uri.
    feed_url   = TextField(null=True)
    rf_id      = CharField(null=True, index=True)   # Radio France show uuid, when the channel is one
    station    = CharField(null=True)
    image_url  = TextField(null=True)
    cached_at  = TimestampField(null=True, utc=True)
    # Seconds of pre-roll to skip on a fresh start of one of its episodes. Set by
    # hand per channel (the channel view): no feed marks its ads, and a per-HOST
    # rule was wrong both ways — not every Radio France show carries one. NULL = 0.
    ad_skip_s  = IntegerField(null=True)
    # How much louder, in %, its episodes play: the mixer is raised on their start
    # and lowered back on their end. Replaces a hard-coded +50% for three podcast
    # hosts, seeded from it by migration v33. NULL = 0.
    volume_boost_pct = IntegerField(null=True)
    # Which channels the BOXES name, kept by DatabaseHandler.sync_box_channels
    # from the box lines (v34) — an index of the boxes, never edited by hand:
    # the box line is what plays. `box_line` is that line ('podcast+<feed>',
    # 'rf:show:<page>', 'yt:playlist:UU…'), `label` the '#Label' above it,
    # `spoken_type` 'info' when a news box names it (else 'podcast'), `in_boxes`
    # the uids of the boxes naming it — NULL when none does any more.
    box_line    = TextField(null=True)
    label       = TextField(null=True)
    spoken_type = CharField(null=True)
    in_boxes    = TextField(null=True)


class EpisodeTaxonomy(BaseModel):
    """Episode ↔ Radio France subject. Many-to-many on purpose: one episode
    routinely carries several themes AND tags, so a column on Track could not
    express it — this is what lets 'rf:sujet:<subject>' be answered from the DB
    instead of re-querying the API on every box activation."""
    track_uri   = CharField(index=True)
    taxonomy_id = CharField(index=True)

    class Meta:
        primary_key = False
        indexes = ((('track_uri', 'taxonomy_id'), True),)


class MediumBlobField(BlobField):
    """BLOB in MySQL stops at 64 KB, under a phone picture even downscaled.
    MEDIUMBLOB holds 16 MB; SQLite takes the type name as it is."""
    field_type = 'MEDIUMBLOB'


class BoxImage(BaseModel):
    """A picture uploaded for a box, addressed by the sha1 of its bytes — see
    o2m_core/boximage.py. Kept out of `box` so listing the boxes never drags
    the pictures along; a box points at one through its `image_url`."""
    sha1       = CharField(primary_key=True, max_length=40)
    mime       = CharField(max_length=32)
    data       = MediumBlobField()
    size       = IntegerField(default=0)
    created_at = TimestampField(null=True, utc=True)


class TrackAlias(BaseModel):
    """Two uris for one recording, merged by hand (the /duplicates page; see
    o2m_core/duplicates.py). Spotify serves the same song under several uris — an
    album and a compilation, a remaster, a regional release — and each kept its
    own counters, so a track played fifty times could read "last played two
    weeks ago" under the uri on screen. `uri` is the merged-away version, read
    from then on as `canonical` (O2mToMopidy.get_spotify_uri); `snapshot` keeps
    its counters as they were, so a wrong merge can be undone."""
    uri       = CharField(primary_key=True)
    canonical = CharField(index=True)
    merged_at = TimestampField(null=True, utc=True)
    snapshot  = TextField(null=True)


class DuplicateDismissed(BaseModel):
    """A group of uris the duplicates finder proposed and was told are NOT one
    recording (a live take, a re-recording of the same length). Keyed by the
    sorted uris, so a new version joining the group proposes it again."""
    key          = CharField(primary_key=True)
    dismissed_at = TimestampField(null=True, utc=True)


class BoxRefusal(BaseModel):
    """A track proposed for a box (boxnear.py) and refused THERE. Apart from
    Track.disliked, which takes the track out everywhere."""
    box_uid    = CharField(max_length=191)
    track_uri  = CharField(max_length=191)
    refused_at = TimestampField(null=True, utc=True, default=None)

    class Meta:
        primary_key = CompositeKey('box_uid', 'track_uri')


# ─── Database versioning ───────────────────────────────────────────────────────
#
# SCHEMA_VERSION is the target version.  setup_database() applies every
# migration whose version number is above the stored 'schema_version' key.
# Each migration function must be fully idempotent (IF NOT EXISTS / try-except).
#
# To add a new migration:
#   1. Write  _migration_vN(migrator)
#   2. Append (N, "short_description", _migration_vN)  to  _MIGRATIONS
#   3. Bump   SCHEMA_VERSION = N

def _get_schema_version():
    try:
        row = CacheMeta.get_by_id('schema_version')
        return row.value_int or 0
    except Exception:
        return 0


def _set_schema_version(version):
    CacheMeta.insert({
        'key':        'schema_version',
        'value_int':  version,
        'updated_at': datetime.datetime.utcnow(),
    }).on_conflict_replace().execute()


def _add_column_safe(migrator, table, column, field):
    """Add a column to *table* only if it does not already exist."""
    try:
        migrate(migrator.add_column(table, column, field))
    except Exception:
        pass  # column already exists


# ── Migration v1 ───────────────────────────────────────────────────────────────
# Adds all Spotify cache tables and new columns on track / artist / album.
# Corresponds to the state documented in dump.sql as of 2026-04-26.

def _migration_v1(migrator):
    db.create_tables([
        Album, Artist, Genre, TrackArtist, AlbumArtist, ArtistGenre,
        Playlist, PlaylistTrack, AlbumTrack,
    ], safe=True)

    for col, field in [
        ('name',         TextField(null=True)),
        ('duration_ms',  IntegerField(null=True)),
        ('track_number', IntegerField(null=True)),
        ('album_id',     CharField(null=True, index=True)),
        ('preview_url',  TextField(null=True)),
        ('cached_at',    TimestampField(null=True, utc=True)),
        ('storage',      CharField(default='sp')),
        ('liked',        IntegerField(default=0)),
        ('liked_at',     TimestampField(null=True, utc=True)),
    ]:
        _add_column_safe(migrator, 'track', col, field)

    for col, field in [
        ('followed',    IntegerField(default=0)),
        ('followed_at', TimestampField(null=True, utc=True)),
    ]:
        _add_column_safe(migrator, 'artist', col, field)

    for col, field in [
        ('saved',    IntegerField(default=0)),
        ('saved_at', TimestampField(null=True, utc=True)),
    ]:
        _add_column_safe(migrator, 'album', col, field)


def _migration_v2(migrator):
    _add_column_safe(migrator, 'track', 'local_uri', TextField(null=True))


def _migration_v3(migrator):
    # Remove duplicate (album_id, track_uri) rows keeping the earliest inserted row
    try:
        db.execute_sql("""
            DELETE FROM albumtrack
            WHERE id NOT IN (
                SELECT id FROM (
                    SELECT MIN(id) AS id
                    FROM albumtrack
                    GROUP BY album_id, track_uri
                ) AS tmp
            )
        """)
    except Exception as e:
        print(f"migration_v3 AlbumTrack dedup: {e}")
    # Ensure unique index exists (no-op if already present)
    try:
        migrate(migrator.add_index('albumtrack', ('album_id', 'track_uri'), unique=True))
    except Exception:
        pass  # index already exists


def _migration_v4(migrator):
    db.create_tables([PlaylistLog], safe=True)


def _migration_v5(migrator):
    _add_column_safe(migrator, 'track', 'mood', TextField(null=True))


def _migration_v6(migrator):
    _add_column_safe(migrator, 'track', 'energy', FloatField(null=True))
    _add_column_safe(migrator, 'track', 'valence', FloatField(null=True))
    # Backfill approximate energy/valence from existing categorical mood
    try:
        db.execute_sql("""
            UPDATE track SET
                energy = CASE mood
                    WHEN 'calm'      THEN 0.2
                    WHEN 'energetic' THEN 0.8
                    WHEN 'dark'      THEN 0.3
                    WHEN 'happy'     THEN 0.6
                    ELSE NULL
                END,
                valence = CASE mood
                    WHEN 'calm'      THEN 0.6
                    WHEN 'energetic' THEN 0.7
                    WHEN 'dark'      THEN 0.2
                    WHEN 'happy'     THEN 0.9
                    ELSE NULL
                END
            WHERE mood IS NOT NULL
        """)
    except Exception as e:
        print(f"migration_v6 backfill: {e}")


def _migration_v7(migrator):
    db.create_tables([TrackGenre, AlbumGenre], safe=True)


def _migration_v8(migrator):
    db.create_tables([TagFeature], safe=True)


def _migration_v9(migrator):
    _add_column_safe(migrator, 'box', 'option_energy', FloatField(null=True))
    _add_column_safe(migrator, 'box', 'option_valence', FloatField(null=True))


def _migration_v10(migrator):
    # Rename the 'normal' option_type value to 'library' (clearer) on existing rows
    for table in ('box', 'track'):
        try:
            db.execute_sql(f"UPDATE {table} SET option_type='library' WHERE option_type='normal'")
        except Exception as e:
            print(f"migration_v10 {table}: {e}")


def _migration_v11(migrator):
    _add_column_safe(migrator, 'track', 'popularity', FloatField(null=True))


def _migration_v12(migrator):
    _add_column_safe(migrator, 'track', 'mood_edited_at', TimestampField(null=True, utc=True))


def _migration_v13(migrator):
    _add_column_safe(migrator, 'box', 'image_url', TextField(null=True))


def _migration_v24(migrator):
    # constraints=[SQL('DEFAULT 0')] is NOT decoration on a NOT NULL column: peewee's
    # `default` is a Python-side value and emits no SQL DEFAULT, so an image whose
    # model predates the column INSERTs without it and MySQL in STRICT_TRANS_TABLES
    # rejects the row outright. o2m_0 and o2m_1 share one database — see v25, which
    # repairs the databases that applied this migration before the constraint was here.
    _add_column_safe(migrator, 'track', 'disliked',
                     IntegerField(default=0, constraints=[SQL('DEFAULT 0')]))
    _add_column_safe(migrator, 'track', 'disliked_at', TimestampField(null=True, utc=True))


def _migration_v25(migrator):
    """Repair v24 where it already ran: `disliked` was added NOT NULL with no SQL
    DEFAULT, and under STRICT_TRANS_TABLES that breaks every INSERT that omits the
    column — which is every INSERT from an older image. Metadata-only (SET DEFAULT
    never rewrites the table). SQLite is skipped: it has no ALTER COLUMN, and its
    tables come from create_tables, not from that ALTER."""
    if isinstance(db, SqliteDatabase):
        return
    try:
        db.execute_sql("ALTER TABLE track ALTER COLUMN disliked SET DEFAULT 0")
    except Exception as e:
        print(f"[DB] v25 disliked default: {e}")


def _migration_v26(migrator):
    """Relax `username` to NULL DEFAULT NULL on track and stats_raw, where a
    legacy schema made it NOT NULL with no default.

    The model has always declared it `null=True`, and a database created by
    create_tables has it nullable. The shared o2m_0/o2m_1 database does not:
    `track` IS the 2023 `stats` table, renamed by migrate_cache.sql, and kept
    its `varchar(255) NOT NULL`. Under STRICT_TRANS_TABLES every INSERT that
    omits the column is rejected — and every metadata upsert
    (`Track.insert(...).on_conflict(...)`, used by save_track_metadata,
    upsert_episodes, the like/dislike and mood writes) omits it, even when the
    row exists, because MySQL checks the INSERT half first. A stale-cached track
    therefore could not have its play recorded, and a box removed while it was
    playing failed halfway.

    Relaxing a constraint is additive in the sense that matters: an older image
    reads and writes the column exactly as before. The type is kept; only
    columns that are actually NOT NULL are touched, so this is a no-op on a
    database created by the current code. SQLite is skipped (no MODIFY, and its
    tables come from create_tables)."""
    if isinstance(db, SqliteDatabase):
        return
    for table in ('track', 'stats_raw'):
        try:
            row = db.execute_sql(
                "SELECT column_type, is_nullable FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = %s AND column_name = 'username'",
                (table,)).fetchone()
            if row and row[1] == 'NO':
                db.execute_sql(f"ALTER TABLE `{table}` MODIFY `username` {row[0]} NULL DEFAULT NULL")
                print(f"[DB] v26 {table}.username relaxed to NULL ({row[0]})")
        except Exception as e:
            print(f"[DB] v26 {table}.username: {e}")


def _migration_v27(migrator):
    """Make `stats_raw.Id` the auto-increment primary key where a legacy schema
    left it a bare `int NOT NULL`.

    The model maps it as an AutoField and every database create_tables built has
    it so. A database seeded from samples/mysql/dump.sql does not (o2m_5, found
    2026-09-23): the dump creates the column with no AUTO_INCREMENT and no key,
    so under STRICT_TRANS_TABLES every `Stats_Raw.create` is rejected ("Field
    'Id' doesn't have a default value"). That is not only lost stats — logging
    is the first thing a box activation does, so the exception aborted the fill
    and nothing could be played at all.

    Rows written before strict mode all carry Id 0; turning the column into an
    AUTO_INCREMENT renumbers them 1..n (verified on a copy). A no-op where the
    column already auto-increments, which is the shared o2m_0/o2m_1 database and
    every fresh instance. SQLite is skipped (its tables come from create_tables)."""
    if isinstance(db, SqliteDatabase):
        return
    try:
        row = db.execute_sql(
            "SELECT column_type, extra, column_key FROM information_schema.columns "
            "WHERE table_schema = DATABASE() AND table_name = 'stats_raw' AND column_name = 'Id'"
        ).fetchone()
        if not row or 'auto_increment' in (row[1] or '').lower():
            return
        if row[2] == 'PRI':
            db.execute_sql(f"ALTER TABLE stats_raw MODIFY `Id` {row[0]} NOT NULL AUTO_INCREMENT")
        else:
            other_pk = db.execute_sql(
                "SELECT COUNT(*) FROM information_schema.table_constraints "
                "WHERE table_schema = DATABASE() AND table_name = 'stats_raw' "
                "AND constraint_type = 'PRIMARY KEY'").fetchone()[0]
            if other_pk:
                print("[DB] v27 stats_raw has a primary key on another column; left alone")
                return
            db.execute_sql(f"ALTER TABLE stats_raw MODIFY `Id` {row[0]} NOT NULL AUTO_INCREMENT, "
                           "ADD PRIMARY KEY (`Id`)")
        print("[DB] v27 stats_raw.Id is now the auto-increment primary key")
    except Exception as e:
        print(f"[DB] v27 stats_raw.Id: {e}")


def _migration_v28(migrator):
    db.create_tables([BoxImage], safe=True)


def _migration_v35(migrator):
    # 'radio' becomes a box option_type, set by hand: the Basic view's Radio
    # actuator reads it instead of guessing from stream-looking lines. The boxes
    # that ARE radios get it here, so the actuator does not come up empty:
    # typed library (or untyped), no auto:/box:/meta_ line, and every source
    # line a stream. A box mixing a stream with other content ("P Vava") keeps
    # its type. Older code reads 'radio' as before: not podcast/info, streams.
    import re
    import o2m_core.boxdirectives as bdir
    stream = re.compile(r'^(?:https?://\S+\.(?:aac|mp3|m3u8)\b|https?://\S*icecast|tunein:)', re.I)
    try:
        for b in Box.select(Box.uid, Box.data, Box.option_type):
            if (b.option_type or 'library') != 'library':
                continue
            lines = [p.strip() for _, p in bdir.iter_lines(b.data or '')
                     if p and p.strip() and not p.strip().startswith('#')
                     and not bdir.is_directive(p.strip())]
            if lines and all(stream.search(l) for l in lines):
                Box.update(option_type='radio').where(Box.uid == b.uid).execute()
                print(f"migration v35: box {b.uid} typed radio")
    except Exception as e:
        print(f"migration v35: {e}")


# The hosts the old hard-coded boost (+50% on start, x0.67 on end) applied to.
_LEGACY_BOOST_HOSTS = ('radiofrance-podcast.net', 'podcasts.nova.fr',
                       '9851446c-d9b9-47a2-99a9-26d0a4968cc3')


def _migration_v34(migrator):
    # The channels the boxes name, as columns of the channel table (see the
    # model). All nullable: an older image's INSERT omits them.
    _add_column_safe(migrator, 'podcastchannel', 'box_line', TextField(null=True))
    _add_column_safe(migrator, 'podcastchannel', 'label', TextField(null=True))
    _add_column_safe(migrator, 'podcastchannel', 'spoken_type', CharField(null=True))
    _add_column_safe(migrator, 'podcastchannel', 'in_boxes', TextField(null=True))


def _migration_v33(migrator):
    # Nullable, so no SQL DEFAULT is needed: an older image's INSERT omits it.
    _add_column_safe(migrator, 'track', 'volume_boost_pct', IntegerField(null=True))
    _add_column_safe(migrator, 'podcastchannel', 'volume_boost_pct', IntegerField(null=True))
    # The channels the old per-host rule boosted keep their +50%, now as a setting.
    cond = None
    for h in _LEGACY_BOOST_HOSTS:
        c = (PodcastChannel.feed_url.contains(h) | PodcastChannel.id.contains(h))
        cond = c if cond is None else (cond | c)
    try:
        PodcastChannel.update(volume_boost_pct=50).where(
            cond & PodcastChannel.volume_boost_pct.is_null()).execute()
    except Exception as e:
        print(f"migration v33 seed: {e}")


def _migration_v32(migrator):
    _add_column_safe(migrator, 'track', 'isrc', CharField(null=True))


def _migration_v31(migrator):
    db.create_tables([TrackAlias, DuplicateDismissed], safe=True)


def _migration_v30(migrator):
    # Nullable, so no SQL DEFAULT is needed: an older image's INSERT omits it.
    _add_column_safe(migrator, 'track', 'play_limit_s', IntegerField(null=True))


def _migration_v29(migrator):
    # Nullable, so no SQL DEFAULT is needed: an older image's INSERT omits it.
    _add_column_safe(migrator, 'podcastchannel', 'ad_skip_s', IntegerField(null=True))


def _migration_v23(migrator):
    db.create_tables([OfflineRequest], safe=True)


def _migration_v22(migrator):
    _add_column_safe(migrator, 'track', 'last_play_seq', IntegerField(null=True))


def _migration_v21(migrator):
    # One channel table. PodcastChannel already held the sources in use (RSS and
    # RF); it now also carries the searchable RF catalogue that RfShow held, so
    # a show is described in exactly one place. Copy is done by the app on
    # startup (see DatabaseHandler.merge_rfshow_into_channels): a migration
    # cannot be re-run, and the copy has to be idempotent.
    _add_column_safe(migrator, 'podcastchannel', 'rf_id', CharField(null=True))


def _migration_v20(migrator):
    _add_column_safe(migrator, 'podcastchannel', 'feed_url', TextField(null=True))


def _migration_v19(migrator):
    _add_column_safe(migrator, 'track', 'episode_key', CharField(null=True))


def _migration_v18(migrator):
    db.create_tables([PodcastChannel, EpisodeTaxonomy], safe=True)
    _add_column_safe(migrator, 'track', 'channel_id', CharField(null=True))


def _migration_v17(migrator):
    _add_column_safe(migrator, 'track', 'published_at', CharField(null=True))


def _migration_v16(migrator):
    _add_column_safe(migrator, 'rftaxonomy', 'path', TextField(null=True))


def _migration_v15(migrator):
    db.create_tables([RfTaxonomy], safe=True)


def _migration_v14(migrator):
    _add_column_safe(migrator, 'playlist', 'in_library', BooleanField(null=True, default=True))


SCHEMA_VERSION = 41

def _migration_v36(migrator):
    """Per-pool offline queue and file registry — see OfflineClaim / LocalFile.

    Purely additive, and deliberately so: two NEW tables rather than a column or
    a new primary key, because o2m_0 runs an older image against this database.
    That image cannot see these tables, so it keeps serving the shared pool
    exactly as before, and an instance with its own disk stops being drained by
    it. Nothing is migrated INTO them: the shared pool keeps using
    `OfflineRequest` and `Track.local_uri`, which is what every existing row is.
    """
    db.create_tables([OfflineClaim, LocalFile], safe=True)


def _migration_v37(migrator):
    """The offline cache's box views — see CacheMembership. A new table: an
    older image cannot see it and loses nothing."""
    db.create_tables([CacheMembership], safe=True)


def _migration_v38(migrator):
    """YouTube playlists carrying settings — see ChannelVideo. A new table: an
    older image never reads it."""
    db.create_tables([ChannelVideo], safe=True)


def _migration_v39(migrator):
    """What is measured on a track's sound, and where its mood comes from. Nullable
    columns, which an older image neither reads nor has to fill."""
    for name, field in (('mood_source', CharField(null=True, max_length=16)),
                        ('tempo', FloatField(null=True)),
                        ('major', IntegerField(null=True)),
                        ('music_key', IntegerField(null=True)),
                        ('sound_at', TimestampField(null=True, utc=True, default=None))):
        _add_column_safe(migrator, 'track', name, field)
    db.create_tables([MoodBefore], safe=True)


def _migration_v40(migrator):
    """Who chose a play: the listener, a box, the AUTO mix, a recommendation (see
    origin.py). Nullable: an older image writes its rows without it."""
    _add_column_safe(migrator, 'stats_raw', 'origin', CharField(null=True, max_length=16))


def _migration_v41(migrator):
    """What was refused for a box. A new table: an older image does not see it."""
    db.create_tables([BoxRefusal], safe=True)


_MIGRATIONS = [
    (1, "cache_tables_and_columns", _migration_v1),
    (2, "track_local_uri", _migration_v2),
    (3, "albumtrack_dedup_unique_index", _migration_v3),
    (4, "playlist_log_table", _migration_v4),
    (5, "track_mood_column", _migration_v5),
    (6, "track_energy_valence_columns", _migration_v6),
    (7, "track_album_genre_tables", _migration_v7),
    (8, "tagfeature_table", _migration_v8),
    (9, "box_energy_valence_options", _migration_v9),
    (10, "option_type_normal_to_library", _migration_v10),
    (11, "track_popularity_column", _migration_v11),
    (12, "track_mood_edited_at_column", _migration_v12),
    (13, "box_image_url_column", _migration_v13),
    (14, "playlist_in_library_column", _migration_v14),
    (15, "radiofrance_show_taxonomy_tables", _migration_v15),
    (16, "rftaxonomy_path_column", _migration_v16),
    (17, "track_published_at_column", _migration_v17),
    (18, "podcast_channel_episode_taxonomy", _migration_v18),
    (19, "track_episode_key_column", _migration_v19),
    (20, "podcastchannel_feed_url_column", _migration_v20),
    (21, "podcastchannel_rf_id_column", _migration_v21),
    (22, "track_last_play_seq_column", _migration_v22),
    (23, "offline_request_table", _migration_v23),
    (24, "track_disliked_columns", _migration_v24),
    (25, "track_disliked_sql_default", _migration_v25),
    (26, "username_nullable", _migration_v26),
    (27, "stats_raw_id_auto_increment", _migration_v27),
    (28, "box_image_table", _migration_v28),
    (29, "podcastchannel_ad_skip_column", _migration_v29),
    (30, "track_play_limit_column", _migration_v30),
    (31, "track_alias_and_dismissed_duplicates", _migration_v31),
    (32, "track_isrc_column", _migration_v32),
    (33, "volume_boost_columns", _migration_v33),
    (34, "podcastchannel_box_index", _migration_v34),
    (35, "box_type_radio", _migration_v35),
    (36, "offline_pool_tables", _migration_v36),
    (37, "cache_membership_table", _migration_v37),
    (38, "channel_video_table", _migration_v38),
    (39, "track_sound_columns", _migration_v39),
    (40, "stats_raw_origin", _migration_v40),
    (41, "box_refusal_table", _migration_v41),
]


def setup_database():
    """Create base tables, then apply all pending schema migrations.
    Safe to call at every startup — all operations are idempotent."""

    # Bootstrap: base tables + CacheMeta must exist before we can read the version
    db.create_tables([Box, Track, Stats_Raw, CacheMeta], safe=True)

    migrator = SqliteMigrator(db) if isinstance(db, SqliteDatabase) else MySQLMigrator(db)
    current = _get_schema_version()

    for version, name, fn in _MIGRATIONS:
        if version > current:
            print(f"[DB] applying migration v{version}: {name}")
            fn(migrator)
            _set_schema_version(version)
            print(f"[DB] schema version is now v{version}")

    if current == 0 and isinstance(db, SqliteDatabase):
        # A new file has no history to read the last plays back from, and the
        # statement that does it is MySQL's.
        CacheMeta.insert(key='backfill_last_play_seq', value_int=1).on_conflict_ignore().execute()

    if current >= SCHEMA_VERSION:
        print(f"[DB] schema up to date (v{SCHEMA_VERSION})")
    _track_name_utf8mb4()


def _track_name_utf8mb4():
    """Give `track.name` the charset of every other name. The shared database's table
    is the 2023 one, latin1: a "ō" was refused, which emptied the box being filled.

    Asked of the column at each start rather than numbered: it says by itself whether
    it is done, and a fresh database has nothing to do. An older image reads the same
    strings. The table is copied (seconds), so a busy one is left for the next start
    rather than queueing every query behind the wait."""
    if not isinstance(db, MySQLDatabase):
        return
    row = db.execute_sql(
        "SELECT character_set_name FROM information_schema.columns WHERE table_schema = "
        "DATABASE() AND table_name = 'track' AND column_name = 'name'").fetchone()
    if not row or row[0] == 'utf8mb4':
        return
    wait = db.execute_sql("SELECT @@SESSION.lock_wait_timeout").fetchone()[0]
    db.execute_sql("SET SESSION lock_wait_timeout = 10")
    try:
        db.execute_sql("ALTER TABLE track MODIFY name TEXT "
                       "CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci NULL")
        print("[DB] track.name is now utf8mb4")
    except Exception as e:
        print(f"[DB] track.name left as it is, next start: {e}")
    finally:
        db.execute_sql(f"SET SESSION lock_wait_timeout = {int(wait)}")
