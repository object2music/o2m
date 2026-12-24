"""The first launch: what is missing, and the starter boxes.
"""

import os

from flask import request

from o2m_core import spotifyauth, virtualbox


def register(api, ctx):
    o2mHandler = ctx.o2mHandler
    _apply_box_fields = ctx._apply_box_fields
    _EDIT_ANYONE = ctx._EDIT_ANYONE
    _edit_current_user = ctx._edit_current_user
    api_box_action = ctx.api_box_action
    require_edit_auth = ctx.require_edit_auth

    @api.route('/api/onboarding')
    def api_onboarding():
        """First-launch state for the welcome flow. `first_launch` is derived from the
        DB itself (no Spotify library ever synced) rather than a stored flag — this is
        per-DB, so an already-populated instance (incl. the o2m_0/o2m_1 shared prod DB)
        is never treated as fresh, and there's nothing to keep in sync."""
        from flask import jsonify, request
        from o2m_core.o2mmodels import Box, Playlist
        try:
            liked = o2mHandler.dbHandler.count_cached('liked')
            albums = o2mHandler.dbHandler.count_cached('albums')
            playlists = Playlist.select().count()
        except Exception:
            liked = albums = playlists = 0
        # Boxes are what a PERSON made; the library counts are what the server fetched by
        # itself. An instance wired to the house account caches a thousand liked tracks at
        # its first warmup, so the library test alone declared a brand-new instance
        # "populated" within minutes and the welcome flow closed before anyone was
        # welcomed — measured on o2m_5: 0 boxes, 1087 liked, no wizard, and no way to
        # reach the starter-box setup it is the only entry point to.
        # `mopidy_box` is o2m's own bookkeeping row (created the first time something plays
        # outside a box), never something a person made, hence INTERNAL_UIDS.
        # Seeds are excluded on top of that: a freshly provisioned instance arrives with ten
        # of them AND syncs its library within minutes, so counting either would have shut
        # the wizard mid-onboarding — a reload was enough to lose it. `onboarding/setup`
        # recognises the same foreign-playlist boxes (_ONBOARDING_FOREIGN) and is what
        # clears them, so the two tests read the instance the same way.
        # 'o2m_onboarding' is the marker row the setup writes to remember it ran (read as
        # `onboarding_done` below) — bookkeeping like mopidy_box, not a box anyone made.
        ignored = set(virtualbox.INTERNAL_UIDS) | set(_ONBOARDING_SEED_UIDS) | {'o2m_onboarding'}
        try:
            boxes = sum(1 for b in Box.select(Box.uid, Box.data)
                        if b.uid not in ignored
                        and not any(f in (b.data or '') for f in _ONBOARDING_FOREIGN)
                        and 'spotify:recommendation:seeds' not in (b.data or ''))
        except Exception:
            boxes = 0
        # Spotify OAuth redirect sanity: the configured SPOTIPY_REDIRECT_URI must point at the
        # host the user is actually on, or the login round-trip lands on another instance and
        # the "connect" step can never complete. We only DETECT + report (never edit secrets).
        host = (request.headers.get('X-Forwarded-Host') or request.host).split(':')[0]
        proto = 'https' if request.headers.get('X-Forwarded-Proto', '') == 'https' else request.scheme
        cfg_redirect = (os.getenv('SPOTIPY_REDIRECT_URI') or '').strip()
        cfg_host = cfg_redirect.split('://', 1)[-1].split('/', 1)[0].lower() if cfg_redirect else ''
        expected_redirect = f'{proto}://{host}/api/spotipy_init'
        # host-only comparison; a local 127.0.0.1 access is treated as unknown (not a mismatch)
        redirect_ok = bool(cfg_host) and (host.lower() in ('127.0.0.1', 'localhost') or cfg_host == host.lower())
        # A SECOND, independent question: the comparison above only asks whether the redirect
        # points at the host being browsed, so a redirect can match perfectly and still be one
        # Spotify will not register — which is what the sample config shipped for years
        # (`http://localhost:…`, refused because the loopback form needs the IP literal). This
        # endpoint reported redirect_ok=true on exactly that value while the login could never
        # complete. Shape only, and offline on purpose: the dashboard's allowlist cannot be read
        # from here. See o2m_core/spotifyauth.
        redirect_problem = spotifyauth.redirect_uri_problem(cfg_redirect)
        # Playback needs its OWN Spotify authorisation since 2026-08-10 (login5 refuses
        # tokens minted by a third-party client_id). Report it: an instance can otherwise
        # look perfectly connected and still be unable to play a single track.
        try:
            streaming_paired = bool(o2mHandler.spotifyHandler.stream_identity())
        except Exception:
            streaming_paired = False
        return jsonify({
            'first_launch': boxes == 0 or (liked == 0 and albums == 0 and playlists == 0),
            'onboarding_done': o2mHandler.dbHandler.box_exists('o2m_onboarding'),
            'spotify_connected': _edit_current_user() not in (None, _EDIT_ANYONE),
            'streaming_paired': streaming_paired,
            'counts': {'liked': liked, 'albums': albums, 'playlists': playlists, 'boxes': boxes},
            'redirect_ok': redirect_ok,
            'redirect_configured': cfg_redirect,
            'redirect_expected': expected_redirect,
            'redirect_problem': redirect_problem,
            'redirect_loopback': spotifyauth.suggested_loopback(),
        })

    # Seed boxes pointing to the ORIGINAL owner's playlists (foreign to a new user) +
    # the deprecated Spotify-recommendation seed box.
    _ONBOARDING_FOREIGN = (
        'spotify:playlist:4CAjrciXNfqiDdr757UwBx', 'spotify:playlist:0zM5DUb7FYRVvVjBg3ULp3',
        'spotify:playlist:4oXELBuV9B6QtxYwMdzsoE', 'spotify:playlist:2YndOajMlJlkj7x6WyevW6',
    )
    # The boxes `o2m/samples/mysql/dump.sql` seeds into a brand-new database. They are the
    # instance's factory content, not something a person made, and counting them as "this
    # instance is in use" closed the welcome flow on an instance nobody had touched yet —
    # the very case it exists for. Kept as uids because two of them (an auto box, an albums
    # box) carry perfectly generic data and cannot be told apart by their content.
    _ONBOARDING_SEED_UIDS = frozenset({
        'trash_demo', 'albums_spotify', '04AD43D2204B80', 'discover_demo', 'incoming_demo',
        'favorites_demo', '045340D2204B80', 'podcast_unfinished', 'recommandation_genre_demo',
    })
    # Generic starter boxes that work for any authenticated user (no foreign content).
    _ONBOARDING_EXAMPLES = [
        {'description': 'Auto',        'data': 'auto:library\ninfos:library', 'option_type': 'library', 'option_sort': 'smart'},
        {'description': 'Auto albums', 'data': 'albums:spotify',              'option_type': 'library', 'option_sort': 'asc'},
        {'description': 'New',         'data': 'newrecent:library\nnewnotcompleted:library', 'option_type': 'new_mopidy'},
        {'description': 'Podcasts',    'data': 'podcasts:unfinished',          'option_type': 'podcast'},
        {'description': 'Radio France Inter', 'data': 'tunein:station:s24875', 'option_type': 'library'},
    ]

    @api.route('/api/onboarding/setup', methods=['POST'])
    @require_edit_auth
    def api_onboarding_setup():
        """First-launch box setup (idempotent). Sanitizes the foreign-playlist seed
        boxes, creates the user's own writable playlists (Incoming/Trash) + wires the
        system boxes to them, and creates the generic starter boxes. Pass dry_run=1 to
        get the plan without side effects. A marker box makes it a no-op once done."""
        from flask import jsonify
        from o2m_core.o2mmodels import Box, Playlist
        data = request.get_json(silent=True) or {}
        dry = bool(data.get('dry_run'))
        db = o2mHandler.dbHandler

        if db.box_exists('o2m_onboarding') and not dry:
            return jsonify({'ok': True, 'skipped': 'already_done'})

        # 1. Sanitize: seed boxes pointing to foreign playlists / deprecated reco seeds.
        to_delete = [{'uid': b.uid, 'description': b.description} for b in Box.select()
                     if any(f in (b.data or '') for f in _ONBOARDING_FOREIGN)
                     or 'spotify:recommendation:seeds' in (b.data or '')]
        # 2. Writable playlists to create for the system boxes (skip if a same-name one exists).
        existing_pl = {(p.name or '').strip() for p in Playlist.select(Playlist.name)}
        want_pl = [('O2M Incoming', 'incoming'), ('O2M Trash', 'trash')]
        to_create_pl = [{'name': n, 'option_type': ot} for n, ot in want_pl if n not in existing_pl]
        # 3. Starter boxes to create (skip existing by description).
        have_boxes = {(b.description or '').strip() for b in Box.select(Box.description)}
        to_create_boxes = [ex for ex in _ONBOARDING_EXAMPLES if ex['description'] not in have_boxes]

        if dry:
            return jsonify({'dry_run': True, 'plan': {
                'delete': to_delete,
                'create_playlists': to_create_pl,
                'create_boxes': [b['description'] for b in to_create_boxes],
            }})

        result = {'deleted': [], 'playlists': [], 'boxes': [], 'errors': []}
        # --- execute: sanitize ---
        for b in to_delete:
            try:
                api_box_action(uid=b['uid'], mode='remove')
                db.delete_box(b['uid'])
                result['deleted'].append(b['uid'])
            except Exception as e:
                result['errors'].append(f"delete {b['uid']}: {e}")
        # --- create writable playlists + wire the system box of that option_type ---
        sp = getattr(o2mHandler.spotifyHandler, 'sp', None)
        username = getattr(o2mHandler, 'username', None)
        for pl in to_create_pl:
            try:
                uri = None
                if sp and username:
                    created = sp.user_playlist_create(username, pl['name'], public=False,
                                                       description='O2M — auto-managed')
                    uri = created.get('uri')
                if uri:
                    box = db.get_box_by_option_type(pl['option_type'])
                    if box is None:
                        box = db.new_box('o2m_' + pl['option_type'])
                        box.option_type = pl['option_type']; box.description = pl['name']; box.favorite = 0
                    box.data = uri
                    box.save()
                    result['playlists'].append({'name': pl['name'], 'uri': uri, 'box': box.uid})
            except Exception as e:
                result['errors'].append(f"playlist {pl['name']}: {e}")
        # --- create starter boxes ---
        import secrets
        for ex in to_create_boxes:
            try:
                uid = secrets.token_hex(8)
                while db.box_exists(uid):
                    uid = secrets.token_hex(8)
                box = db.new_box(uid)
                _apply_box_fields(box, ex)
                box.favorite = 1
                box.save()
                result['boxes'].append(ex['description'])
            except Exception as e:
                result['errors'].append(f"box {ex['description']}: {e}")
        # --- mark done (marker box, ignored by selection) ---
        try:
            m = db.new_box('o2m_onboarding')
            m.description = 'onboarding'; m.option_type = 'hidden'; m.data = 'done'; m.favorite = 0; m.public = 0
            m.save()
        except Exception as e:
            result['errors'].append(f"marker: {e}")
        return jsonify({'ok': True, **result})
