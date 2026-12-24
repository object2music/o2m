"""The one error every Spotify caller has to know."""


class SpotifyRateLimited(Exception):
    """Spotify refused for rate or quota (429), or the API is cooling down after one."""
