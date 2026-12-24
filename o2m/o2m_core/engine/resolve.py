"""A uri as o2m knows it, and as Mopidy can play it: the local cache, web pages, playing\nfrom the disk when the database is away."""

from o2m_core import webmedia
from o2m_core.player import InertPlayer


class ResolveMixin:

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
