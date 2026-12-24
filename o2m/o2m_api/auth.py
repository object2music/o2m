"""Who may edit: the signed cookie, the allowlist, and `require_edit_auth`.

Reading is open; every route that writes to the library or the boxes is wrapped by
`require_edit_auth`, which other modules take from the context.
"""

import os

import requests
from flask import request


def register(api, ctx):
    o2mConf = ctx.o2mConf

    # ─── Édition : auth par identité Spotify (proxy Iris public, TEMPORAIRE — migrer en HTTPS) ───
    import functools
    from itsdangerous import URLSafeTimedSerializer

    _EDIT_COOKIE = 'o2m_edit'
    _EDIT_MAX_AGE = 30 * 24 * 3600  # 30 jours

    def _edit_secret():
        """Secret de signature du cookie, auto-généré et persisté (pas de .env requis)."""
        # Beside main.py, where it has always been: a new secret would sign everyone out
        # and break the public link of the favourite episodes.
        # O2M_DATA_DIR: an installed package cannot be written to, and an upgrade
        # would take the secret away.
        path = os.path.join(os.environ.get('O2M_DATA_DIR')
                            or os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            '.edit_cookie_secret')
        try:
            with open(path) as f:
                s = f.read().strip()
            if s:
                return s
        except Exception:
            pass
        import secrets
        s = secrets.token_hex(32)
        try:
            with open(path, 'w') as f:
                f.write(s)
            os.chmod(path, 0o600)
        except Exception:
            pass
        return s

    _edit_serializer = URLSafeTimedSerializer(_edit_secret(), salt='o2m-edit')

    def _edit_allowlist():
        """IDs Spotify autorisés : O2M_EDIT_SPOTIFY_IDS (csv) + défaut SPOTIFY_USERNAME.
        Hors Docker les variables d'env n'existent pas → fallback sur o2m.conf [spotify] username."""
        sources = [os.environ.get('O2M_EDIT_SPOTIFY_IDS', ''),
                   os.environ.get('SPOTIFY_USERNAME', '')]
        try:
            sources.append(o2mConf.get('spotify', 'username', fallback=''))
        except Exception:
            pass
        ids = set()
        for src in sources:
            for part in src.replace(';', ',').split(','):
                p = part.strip().lower()
                if p:
                    ids.add(p)
        return ids

    def _spotify_me(access_token):
        """/v1/me for a raw access token → (me_dict, None) or (None, message).

        The message is meant to be READ: the 403 it most often carries says nothing
        about what to do, and the thing to do is not obvious."""
        if not access_token:
            return None, "No Spotify token on this instance."
        try:
            r = requests.get('https://api.spotify.com/v1/me',
                             headers={'Authorization': f'Bearer {access_token}'}, timeout=8)
        except Exception as e:
            return None, f"Spotify unreachable: {e}"
        if r.status_code == 403:
            return None, ("This Spotify account is not registered for O2M's Spotify "
                          "application. The application runs in Development Mode, where "
                          "every account has to be added by hand in the Spotify dashboard "
                          "(User Management) \u2014 until then Spotify refuses it on every "
                          "endpoint, not just this page. Either add the account there, or "
                          "sign in with one that is already registered.")
        if r.status_code != 200:
            return None, f"Spotify refused the account (HTTP {r.status_code})."
        return r.json(), None

    # Editing is unlocked by a Spotify sign-in, so an install with no Spotify could play
    # but never create a box. `edit_open = true` in o2m.conf (or O2M_EDIT_OPEN) leaves
    # editing to whoever reaches the page, as playing already is. Off unless asked for.
    _EDIT_OPEN = (os.environ.get('O2M_EDIT_OPEN') or o2mConf.get('o2m', 'edit_open', fallback='')
                  ).strip().lower() in ('1', 'true', 'yes')
    _EDIT_ANYONE = 'local'

    def _edit_current_user():
        anyone = _EDIT_ANYONE if _EDIT_OPEN else None
        tok = request.cookies.get(_EDIT_COOKIE)
        if not tok:
            return anyone
        try:
            return _edit_serializer.loads(tok, max_age=_EDIT_MAX_AGE).get('id')
        except Exception:
            return anyone

    def require_edit_auth(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            from flask import jsonify
            if _edit_current_user() is None:
                return jsonify({'error': 'edit_auth_required'}), 401
            return fn(*args, **kwargs)
        return wrapper

    @api.route('/api/edit_auth', methods=['POST'])
    def api_edit_auth():
        """Reçoit un access_token Spotify (obtenu via le proxy Iris), revérifie l'identité
        côté serveur via /v1/me, et pose un cookie signé si l'id est dans l'allowlist."""
        from flask import jsonify, make_response
        data = request.get_json(silent=True) or {}
        token = (data.get('access_token') or '').strip()
        if not token:
            return jsonify({'ok': False, 'error': 'access_token required'}), 400
        try:
            r = requests.get('https://api.spotify.com/v1/me',
                             headers={'Authorization': f'Bearer {token}'}, timeout=8)
        except Exception as e:
            return jsonify({'ok': False, 'error': f'spotify unreachable: {e}'}), 502
        if r.status_code != 200:
            return jsonify({'ok': False, 'error': 'invalid spotify token'}), 401
        me = r.json()
        uid = (me.get('id') or '').strip()
        name = me.get('display_name') or uid
        if uid.lower() not in _edit_allowlist():
            return jsonify({'ok': False, 'id': uid, 'display_name': name,
                            'reason': 'not_in_allowlist'}), 403
        resp = make_response(jsonify({'ok': True, 'id': uid, 'display_name': name}))
        resp.set_cookie(_EDIT_COOKIE, _edit_serializer.dumps({'id': uid}),
                        max_age=_EDIT_MAX_AGE, httponly=True, samesite='Lax')
        return resp

    @api.route('/api/edit_status')
    def api_edit_status():
        from flask import jsonify
        uid = _edit_current_user()
        return jsonify({'unlocked': uid is not None, 'id': uid})

    @api.route('/api/edit_logout', methods=['POST'])
    def api_edit_logout():
        from flask import jsonify, make_response
        resp = make_response(jsonify({'ok': True}))
        resp.delete_cookie(_EDIT_COOKIE)
        return resp

    # Used by the modules registered after this one
    ctx._EDIT_COOKIE = _EDIT_COOKIE
    ctx._EDIT_ANYONE = _EDIT_ANYONE
    ctx._EDIT_MAX_AGE = _EDIT_MAX_AGE
    ctx._edit_allowlist = _edit_allowlist
    ctx._edit_current_user = _edit_current_user
    ctx._edit_secret = _edit_secret
    ctx._edit_serializer = _edit_serializer
    ctx._spotify_me = _spotify_me
    ctx.require_edit_auth = require_edit_auth
