"""Background refreshes asked for by hand, and their diagnostics.
"""

import threading

from flask import request


def register(api, ctx):
    o2mHandler = ctx.o2mHandler

    @api.route('/api/warmup_podcasts')
    def api_warmup_podcasts():
        """Manual trigger for the podcast catalogue refresh."""
        threading.Thread(target=o2mHandler.warmup_podcast_catalogue, daemon=True).start()
        return ("warmup_podcasts started")

    @api.route('/api/warmup_rf')
    def api_warmup_rf():
        """Manual trigger for the Radio France catalogue warmup."""
        threading.Thread(target=lambda: o2mHandler.warmup_radiofrance(force=True),
                         daemon=True).start()
        return ("warmup_rf started")

    @api.route('/api/cache_playlists')
    def api_cache_playlists():
        """Trigger bulk cache of all user playlists and their tracks."""
        count = o2mHandler.spotifyHandler.cache_all_playlists()
        return f"cached {count} tracks"

    @api.route('/api/warmup_names')
    def api_warmup_names():
        """Name the tracks and artists that have no name, now (background)."""
        threading.Thread(target=lambda: o2mHandler.spotifyHandler.warmup_names(force=True),
                         daemon=True).start()
        return "naming started"

    @api.route('/api/warmup_genres')
    def api_warmup_genres():
        """Force an immediate genre warmup run (bypasses TTL): `?limit=` artists."""
        limit = max(1, min(request.args.get('limit', 2000, type=int), 20000))
        import threading
        o2mHandler.dbHandler.set_cache_meta('warmup_genres_at', 0)
        def _run():
            try:
                o2mHandler.spotifyHandler.warmup_artist_genres(limit)
            except Exception as e:
                print(f"api_warmup_genres error: {e}")
        threading.Thread(target=_run, daemon=True).start()
        return "genre warmup started"

    @api.route('/api/warmup_library')
    def api_warmup_library():
        """Re-read the Spotify library — saved albums and followed artists — and
        RECONCILE it: what Spotify no longer lists is unsaved/unfollowed here.

        The nightly warmup does the same thing on its TTL; this is the button for
        when you have just tidied your library on Spotify and want it to land now.
        It answers with what it cleared, because unsaving something the user did
        not unsave here is exactly the kind of change that should not be silent.
        Synchronous on purpose, for the same reason."""
        from flask import jsonify
        sp, db = o2mHandler.spotifyHandler, o2mHandler.dbHandler
        before_a = set(db.get_saved_album_ids())
        before_f = set(db.get_followed_artist_ids())
        try:
            db.set_cache_meta('warmup_albums_at', 0)
            sp.warmup_saved_albums()
            sp.sync_followed_artists()
        except Exception as e:
            return jsonify({'error': str(e)}), 500
        after_a = set(db.get_saved_album_ids())
        after_f = set(db.get_followed_artist_ids())
        return jsonify({
            'albums':  {'kept': len(after_a), 'unsaved': sorted(before_a - after_a),
                        'added': sorted(after_a - before_a)},
            'artists': {'kept': len(after_f), 'unfollowed': sorted(before_f - after_f),
                        'added': sorted(after_f - before_f)},
        })

    @api.route('/api/diag/genres')
    def api_diag_genres():
        """Synchronous genre diagnostic — runs warmup and returns JSON results."""
        from flask import jsonify
        try:
            o2mHandler.dbHandler.set_cache_meta('warmup_genres_at', 0)
            result = o2mHandler.spotifyHandler.warmup_artist_genres()
            return jsonify(result or {'error': 'no result'})
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @api.route('/api/warmup_moods')
    def api_warmup_moods():
        """Trigger mood/energy/valence warmup for tracks missing features (background, up to 1000 tracks)."""
        import threading
        o2mHandler.dbHandler.set_cache_meta('warmup_moods_at', 0)
        def _run():
            try:
                o2mHandler.spotifyHandler.warmup_track_moods(batch_size=50, max_batches=20)
            except Exception as e:
                print(f"api_warmup_moods error: {e}")
        threading.Thread(target=_run, daemon=True).start()
        pending = o2mHandler.dbHandler.count_tracks_without_mood()
        from flask import jsonify
        return jsonify({'status': 'started', 'tracks_pending': pending})

    @api.route('/api/warmup_sound')
    def api_warmup_sound():
        """Measure tracks on their sound now (background): `?limit=`, 5,000 at most."""
        from flask import jsonify
        limit = max(1, min(request.args.get('limit', 1000, type=int), 5000))
        threading.Thread(target=o2mHandler.spotifyHandler.warmup_sound, args=(limit,),
                         daemon=True).start()
        return jsonify({'status': 'started',
                        'tracks_pending': o2mHandler.dbHandler.count_tracks_without_sound()})

    @api.route('/api/recompute_popularity')
    def api_recompute_popularity():
        """Recompute the composite popularity score for all tracks (background, stats_v2)."""
        import threading
        from flask import jsonify
        def _run():
            try:
                o2mHandler.dbHandler.recompute_popularity()
            except Exception as e:
                print(f"api_recompute_popularity error: {e}")
        threading.Thread(target=_run, daemon=True).start()
        return jsonify({'status': 'started'})

    @api.route('/api/expand_pick_mode')
    def api_expand_pick_mode():
        """Get or set the _expand_pick selection variant (A/B testing, in-memory).
        ?mode=hybrid|weighted|topm sets it; no arg returns the current value."""
        from flask import jsonify
        valid = ('hybrid', 'temp', 'band')
        mode = request.args.get('mode')
        if mode:
            if mode not in valid:
                return jsonify({'error': 'invalid mode', 'valid': list(valid)}), 400
            o2mHandler.expand_pick_mode = mode
        return jsonify({'mode': getattr(o2mHandler, 'expand_pick_mode', 'hybrid'),
                        'valid': list(valid)})

    @api.route('/api/warmup_retry_sentinels')
    def api_warmup_retry_sentinels():
        """Trigger full retry of all sentinel tracks (background)."""
        import threading
        def _run():
            try:
                o2mHandler.spotifyHandler.warmup_retry_sentinels(batch_size=50, max_batches=200)
            except Exception as e:
                print(f"api_warmup_retry_sentinels error: {e}")
        threading.Thread(target=_run, daemon=True).start()
        from flask import jsonify
        return jsonify({'status': 'started'})

    @api.route('/api/warmup_spotify_features')
    def api_warmup_spotify_features():
        """Trigger Spotify audio_features warmup (background, up to 10k tracks per call)."""
        import threading
        o2mHandler.dbHandler.set_cache_meta('warmup_spotify_features_at', 0)
        def _run():
            try:
                o2mHandler.spotifyHandler.warmup_spotify_features(batch_size=100, max_batches=100)
            except Exception as e:
                print(f"api_warmup_spotify_features error: {e}")
        threading.Thread(target=_run, daemon=True).start()
        pending = o2mHandler.dbHandler.count_spotify_tracks_without_features()
        from flask import jsonify
        return jsonify({'status': 'started', 'tracks_pending': pending})
