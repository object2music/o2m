"""Track rows and the play log: statistics, popularity, what was heard when."""

import datetime

from peewee import IntegrityError, fn

from o2m_core.o2mmodels import Album, PlaylistLog, Stats_Raw, Track, db
from o2m_core.database.common import SPOKEN_URI_PREFIXES, _uri_starts_with_any


class PlaysMixin:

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

    def create_stat_raw(self, uri, read_time, read_hour, username, origin=None):
        uri = self.podcast_uri_remove_max_results(uri)
        # read_time maps to the model's `read_date` TimestampField (there is no
        # `read_time` field — the old kwarg was silently dropped, so read_date fell
        # back to the field default). Passing it explicitly records the event time.
        stat_raw = Stats_Raw.create(uri=uri, read_date=read_time, read_hour=read_hour, username=username,
                                    origin=origin)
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

    def unlock_untouched_moods(self):
        """Take the lock off tracks nobody edited: `mood_edited_at` set, and no mood, no
        energy, no valence. A hand edit writes at least one of the three.

        `mood_edited_at` used to be stamped when a row was opened (see the model), which
        shut the track out of every enrichment: 25,000 rows on 2026-12-24. Run at every
        start, not once: an instance on older code sharing the database goes on
        stamping them."""
        try:
            n = (Track.update(mood_edited_at=None)
                 .where(Track.mood_edited_at.is_null(False)
                        & (Track.mood.is_null() | (Track.mood == '_'))
                        & Track.energy.is_null() & Track.valence.is_null())
                 .execute())
            if n:
                print(f"unlock_untouched_moods: {n} tracks can get a mood again")
            return n
        except Exception as e:
            print(f"unlock_untouched_moods: {e}")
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
