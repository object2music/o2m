"""Spotify, and Last.fm for what Spotify no longer says.

`SpotifyHandler` is assembled from the mixins of `o2m_core/spotify/`, one per domain;
this file keeps its construction.
"""

import os
import threading

import o2m_core.util as util
from o2m_core.spotify.auth import AuthMixin
from o2m_core.spotify.library import LibraryMixin
from o2m_core.spotify.playlists import PlaylistsMixin
from o2m_core.spotify.catalogue import CatalogueMixin
from o2m_core.spotify.recommend import RecommendMixin
from o2m_core.spotify.tagging import TaggingMixin
from o2m_core.spotify.warmups import WarmupsMixin


class SpotifyHandler(AuthMixin,
                     LibraryMixin,
                     PlaylistsMixin,
                     CatalogueMixin,
                     RecommendMixin,
                     TaggingMixin,
                     WarmupsMixin):
    def __init__(self):
        self.spotipy_config = util.get_config_file("o2m.conf")["spotipy"]
        o2m_config = util.get_config_file("o2m.conf")["o2m"]
        self._lastfm_api_key = o2m_config.get("lastfm_api_key", "").strip() or None
        self.cache_path = ".cache_spotipy"
        # Instance baseline = the fixed "house" account. Streaming (librespot blob) is pinned
        # to it, and the Web API falls back to it when no per-user overlay is signed in.
        self.instance_cache_path = ".cache_spotify_instance"
        # Streaming identity (librespot/login5) — separate PKCE token, see below.
        self.stream_cache_path = ".cache_spotify_stream"
        self.stream_pending_path = ".cache_spotify_stream_pending"
        # Unified scope: Web API (Spotipy) + streaming (librespot/mopidy-spotify) + identity (edit-auth /v1/me)
        self.scope = "user-library-read playlist-modify-private playlist-modify-public user-read-recently-played user-top-read user-follow-modify user-follow-read playlist-read-private playlist-read-collaborative user-library-modify streaming user-read-private user-read-email"
        os.environ['SPOTIPY_REDIRECT_URI'] = self.spotipy_config["spotipy_redirect_uri"]
        os.environ['SPOTIPY_CLIENT_ID'] = self.spotipy_config["client_id_spotipy"]
        os.environ['SPOTIPY_CLIENT_SECRET'] = self.spotipy_config["client_secret_spotipy"]
        self._rate_limit_file = ".spotify_rate_limit"
        self._rate_limited_until = self._load_rate_limit()
        self._last_retry_after = None  # captured from Retry-After response header
        self._db = None  # set via set_db_handler() after DatabaseHandler is ready
        self._mopidy = None  # set via set_mopidy_handler(); fallback source for playlists
        self._tag_mood_map = self._build_tag_mood_map_from_class()
        # No Web API client until reload_sp() finds a valid token. Several call
        # sites test `self.sp is None`, so the attribute has to exist even when
        # every cache is revoked.
        self.sp = None
        self._sp_lock = threading.RLock()      # one token refresh at a time
        self._reconnect_thread = None
        self.init_token_sp()

    def set_db_handler(self, db_handler):
        """Inject the DatabaseHandler to enable local cache read/write."""
        self._db = db_handler
        self._init_tag_features()

    def set_mopidy_handler(self, mopidy_handler):
        """Inject the Mopidy client, used as a fallback source for playlist content.

        Mopidy reaches Spotify through its own quota-approved application, so it still
        serves the playlists our app is refused on (403 on playlists owned by someone
        else, 404 on Spotify's editorial ones)."""
        self._mopidy = mopidy_handler
