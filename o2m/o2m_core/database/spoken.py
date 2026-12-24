"""Episodes and channels: the catalogue, the unfinished ones, Radio France's vocabulary."""

import re as _re
import datetime
import functools
import math
import operator
import random

from peewee import fn

from o2m_core import episodeid
from o2m_core.o2mmodels import (
    Album, Artist, EpisodeTaxonomy, PodcastChannel, RfTaxonomy, Track, TrackArtist, db,
)
from o2m_core.database.common import SPOKEN_URI_PREFIXES, _RF_STATION_LABELS, _normalize_genre, _spoken_source_label, _uri_starts_with_any


class SpokenMixin:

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
