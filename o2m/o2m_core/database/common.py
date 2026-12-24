"""What several parts of the database layer share: genre names, spoken uris, cache ages."""

import re as _re
import unicodedata as _unicodedata

from o2m_core.o2mmodels import Track


# ── Genre normalization ────────────────────────────────────────────────────────

_GENRE_NOISE = frozenset({
    'seen live', 'favorites', 'favourite', 'favourites', 'love', 'loved',
    'my favorite', 'favourite albums', 'favourite songs', 'my favourites',
    'wishlist', 'to buy', 'owned',
    'good', 'best', 'awesome', 'cool', 'great', 'amazing', 'beautiful',
    'perfect', 'classic', 'all', 'under 2000',
    'american', 'british', 'english', 'german', 'swedish', 'norwegian',
    'japanese', 'australian', 'canadian', 'irish', 'scottish', 'italian', 'spanish',
    'female vocalists', 'male vocalists',
    'various artists', 'unknown', 'albums i own', 'check', 'spotify',
})

_GENRE_NOISE_RE = _re.compile(r'^\d+s?$')

# ── Spoken content: the uri shapes the heart can reach ─────────────────────────

# `_is_spoken_uri` (o2mtomopidy) is the authority on what counts as spoken; this
# is the same list as prefixes, because a LIKE is what a query can ask. Kept here
# rather than imported to avoid a cycle, and deliberately a prefix list: a browse
# row is chosen by what the uri STARTS with, never by a regex over 80k rows.
SPOKEN_URI_PREFIXES = ('podcast+', 'youtube:video:', 'yt:', 'web:', 'xp:')

def _uri_starts_with_any(prefixes):
    """A peewee expression matching any of `prefixes`, OR-ed."""
    cond = None
    for p in prefixes:
        c = Track.uri.startswith(p)
        cond = c if cond is None else (cond | c)
    return cond


def _spoken_source_label(uri):
    """Where a spoken item comes from, when no channel names it."""
    u = str(uri or '')
    if u.startswith('youtube:') or u.startswith('yt:'):
        return 'YouTube'
    if u.startswith('web:') or u.startswith('xp:'):
        host = u.split(':', 1)[1]
        host = host.split('//', 1)[-1].split('/', 1)[0]
        return host[4:] if host.startswith('www.') else host
    return ''


def _normalize_genre(name):
    """Lowercase, strip accents, replace hyphens with spaces, collapse whitespace."""
    n = name.lower().strip()
    n = _unicodedata.normalize('NFKD', n)
    n = ''.join(c for c in n if not _unicodedata.combining(c))
    n = n.replace('-', ' ')
    return ' '.join(n.split())


_RF_STATION_LABELS = {
    'FRANCECULTURE': 'France Culture', 'FRANCEINTER': 'France Inter',
    'FRANCEINFO': 'France Info', 'FRANCEMUSIQUE': 'France Musique',
    'MOUV': 'Mouv', 'FIP': 'FIP',
}

def _is_noise_genre(name):
    return name in _GENRE_NOISE or bool(_GENRE_NOISE_RE.match(name))


CACHE_TTL = {'track': 30, 'artist': 7, 'album': 30, 'playlist': 7, 'album_track': 100}  # days
