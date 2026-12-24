"""The Stats page's figures."""

from o2m_core.o2mmodels import db


class ReportsMixin:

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
                      AND last_read_date > CAST(strftime('%%s', date('now', '-12 months')) AS INTEGER)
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
