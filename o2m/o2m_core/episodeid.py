"""One spoken item, whatever uri it reached us by.

A radio publishes one broadcast in several feeds — Radio France files a column
under its own show AND under the programme it is part of — each with its own feed
url, often its own title, and the SAME guid. o2m keys everything on the uri, so
the two read as two episodes: heard under one, it came back under the other
(2026-12-23: "Le courage et la joie" played whole at 09:21 and again at 10:34).
Pure: no database, no Mopidy.
"""

# A guid is only an identity when nobody else can have written it: a feed that
# numbers its items "12" would otherwise be matched with every other such feed.
MIN_GUID = 16


def guid_of(uri):
    """The guid of a `podcast+<feed>#<guid>` uri when it can identify the episode
    across feeds, else ''."""
    uri = str(uri or '')
    if not uri.startswith('podcast+') or '#' not in uri:
        return ''
    guid = uri.split('#', 1)[1].strip()
    return guid if len(guid) >= MIN_GUID else ''


def item_key(uri):
    """What two uris of the same spoken ITEM share, or None for anything that is
    not one: music, a stream, a whole feed or playlist."""
    uri = str(uri or '')
    guid = guid_of(uri)
    if guid:
        return 'guid:' + guid
    if uri.startswith('podcast+'):
        if '#' not in uri:
            return None
        feed, guid = uri.split('#', 1)
        return feed.split('?max_results=')[0] + '#' + guid
    for prefix in ('yt:video:', 'youtube:video:'):
        if uri.startswith(prefix):
            vid = uri[len(prefix):]
            # What Mopidy-YouTube calls every video it could not read.
            return None if vid in ('', 'unknown') else 'yt:' + vid
    if uri.startswith(('web:', 'xp:')):
        return 'web:' + uri.split(':', 1)[1]
    return None


def not_queued(uris, queued):
    """*uris* without the spoken items already in *queued*, nor twice the same one.
    Everything else goes through untouched, order kept."""
    seen = {k for k in map(item_key, queued) if k}
    out = []
    for u in uris:
        k = item_key(u)
        if k:
            if k in seen:
                continue
            seen.add(k)
        out.append(u)
    return out
