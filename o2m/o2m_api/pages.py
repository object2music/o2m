"""The web pages, the service worker, and what the page must know to start.
"""

import os


def register(api, ctx):

    @api.route('/mood')
    def mood_ui():
        # Primary mood UI (design-system version, formerly mood2.html).
        from flask import send_from_directory
        return send_from_directory('static', 'mood.html')

    @api.route('/basic')
    def basic_ui():
        # Basic view (default on mobile): same page, the client switches to
        # basic mode based on the /basic path — no separate file to maintain.
        from flask import send_from_directory
        return send_from_directory('static', 'mood.html')

    @api.route('/mood2')
    def mood2_ui():
        # Transitional alias → same as /mood (kept so existing test links don't 404).
        from flask import send_from_directory
        return send_from_directory('static', 'mood.html')

    @api.route('/mood_legacy')
    def mood_legacy_ui():
        # Archived pre-design-system UI, unplugged from the default route but kept
        # reachable here if ever needed.
        from flask import send_from_directory
        return send_from_directory('static', 'mood_legacy.html')

    @api.route('/sw.js')
    def service_worker():
        # Servi depuis la racine pour que le scope du service worker couvre tout
        # le site (/mood inclus). Ne s'enregistrera qu'en HTTPS (cf. sw.js).
        from flask import send_from_directory
        resp = send_from_directory('static', 'sw.js')
        resp.headers['Content-Type'] = 'application/javascript'
        resp.headers['Service-Worker-Allowed'] = '/'
        resp.headers['Cache-Control'] = 'no-cache'
        return resp

    @api.route('/api/client_config')
    def api_client_config():
        from flask import jsonify, request as req
        # Behind Caddy (HTTPS): route the WebSockets through the domain as wss
        # (Mopidy under /mopidy/ws, Snapcast under /snapcast) to avoid mixed-content.
        # On direct LAN access (HTTP): keep the direct ports.
        host = (req.headers.get('X-Forwarded-Host') or req.host).split(':')[0]
        # Snapcast is only relevant when Mopidy's audio output is routed to the
        # snap fifo (AUDIO_OUTPUT contains 'snapfifo'/'snapcast'). Otherwise we omit
        # the snap_* URLs so the client hides the Snapcast button.
        audio_output = os.environ.get('AUDIO_OUTPUT', '').lower()
        snap_enabled = ('snapfifo' in audio_output) or ('snapcast' in audio_output)
        # Same env var the Iris sidebar uses (mopidy/entrypoint.sh O2M_BACKOFFICE_URI),
        # so the mood UI's footer link stays in sync with whatever this instance points to.
        backoffice_url = os.environ.get('O2M_BACKOFFICE_URI') or None
        if req.headers.get('X-Forwarded-Proto', '') == 'https':
            cfg = {'mopidy_ws_url': f'wss://{host}/mopidy/ws', 'backoffice_url': backoffice_url}
            if snap_enabled:
                cfg['snap_url']    = f'https://{host}/snapcast'
                cfg['snap_ws_url'] = f'wss://{host}/snapcast'
            return jsonify(cfg)
        snap_port = os.environ.get('PORT_SNAPSERVER_HTTP', '6693')
        mopidy_port = os.environ.get('PORT_MOPIDY', '6680')
        cfg = {'mopidy_ws_url': f'ws://{host}:{mopidy_port}/mopidy/ws', 'backoffice_url': backoffice_url}
        if snap_enabled:
            cfg['snap_url']    = f'http://{host}:{snap_port}'
            cfg['snap_ws_url'] = f'ws://{host}:{snap_port}'
        return jsonify(cfg)

    @api.route('/tag_features')
    def tag_features_ui():
        from flask import send_from_directory
        return send_from_directory('static', 'tag_features.html')

    @api.route('/stats')
    def stats_ui():
        from flask import send_from_directory
        return send_from_directory('static', 'stats.html')

    @api.route('/duplicates')
    def duplicates_ui():
        from flask import send_from_directory
        return send_from_directory('static', 'duplicates.html')

    #RESTART
    @api.route('/health')
    def health_check():
        return "OK", 200
