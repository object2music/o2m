"""Choosing tracks: the candidate pools, the two samplers, end-of-track recommendations."""

import datetime
import random
import time

import o2m_core.util as util
from o2m_core import boxdirectives as bdir, selection
from o2m_core.o2mmodels import Track


class PicksMixin:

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
