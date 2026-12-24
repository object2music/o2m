"""The offline cache: which disk, what it holds, the download queue, its views."""

import datetime

from o2m_core import boxdirectives
from o2m_core.o2mmodels import (
    Album, AlbumTrack, Artist, Box, LocalFile, OfflineClaim, OfflineRequest, Playlist,
    PlaylistTrack, PodcastChannel, Track, TrackArtist, db,
)


class OfflineMixin:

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
