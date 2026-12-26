"""What boxnear.py compares: everything heard, a box's own tracks, and what was refused."""

import datetime
import re
import threading
import time

from o2m_core import boxdirectives, boxmood, boxnear
from o2m_core.o2mmodels import Artist, Box, BoxRefusal, Playlist, PlaylistTrack, Track, db

_COLS = 'uri, name, read_count_end, skipped_count, energy, valence, duration_ms, option_type, disliked'


class NearbyMixin:

    # Everything heard, with its tags: four scans, 0.3 s here and more over a distant
    # database, for something that moves by a few plays an hour.
    _NEAR_TTL = 1800
    _near_memo = (0.0, None)
    # {uid: (the corpus and the lines it was made from, Profile, uris)}
    _near_boxes = {}
    _near_lock = threading.Lock()

    def _near_rows(self, where, args, tags):
        """{uri: row} for the tracks of a WHERE on `track` (aliased t)."""
        out = {}
        for r in db.execute_sql(
                f"SELECT {', '.join('t.' + c.strip() for c in _COLS.split(','))} "
                f"FROM track t WHERE {where}", args).fetchall():
            out[r[0]] = {'uri': r[0], 'name': r[1] or '', 'ends': r[2] or 0, 'skips': r[3] or 0,
                         'energy': r[4], 'valence': r[5], 'length': r[6] or 0, 'artist': None,
                         'tags': set(), 'aside': r[7] in ('trash', 'hidden') or bool(r[8])}
        # The two first artists: past them, a compilation's crowd.
        for uri, aid, pos in db.execute_sql(
                "SELECT ta.track_uri, ta.artist_id, ta.position FROM trackartist ta "
                f"JOIN track t ON t.uri = ta.track_uri WHERE ta.position < 2 AND {where}", args).fetchall():
            row = out.get(uri)
            if row is not None:
                row['tags'] |= tags.get(aid, set())
                if not pos:
                    row['artist'] = aid
        return out

    def _near_corpus(self):
        """({uri: row} heard to the end twice or more, {artist: tags})."""
        at, memo = NearbyMixin._near_memo
        if memo and time.monotonic() - at < self._NEAR_TTL:
            return memo
        known = self.get_tag_idf() or {}          # leaves the noise tags out
        tags = {}
        for aid, name in db.execute_sql(
                "SELECT ag.artist_id, g.name FROM artistgenre ag "
                "JOIN genre g ON g.id = ag.genre_id").fetchall():
            if name in known:
                tags.setdefault(aid, set()).add(name)
        rows = self._near_rows("t.read_count_end >= 2 AND t.uri LIKE %s", ('spotify:track:%',), tags)
        memo = (rows, tags)
        NearbyMixin._near_memo = (time.monotonic(), memo)
        return memo

    def _filed_uris(self, username):
        """The tracks that have their place, or are kept out: in a playlist of this account,
        or named by a hidden or trash box. An inbox is not a place: a playlist only `new` and
        `incoming` boxes name holds what is still to be filed."""
        kinds = {}
        for b in Box.select(Box.data, Box.option_type):
            for _applies, line in boxdirectives.iter_lines(b.data or ''):
                m = re.match(r'spotify:playlist:([A-Za-z0-9]+)', line or '')
                if m:
                    kinds.setdefault(m.group(1), set()).add(b.option_type)
        inbox = {p for p, k in kinds.items() if k <= {'new', 'incoming'}}
        mine = {p.id for p in Playlist.select(Playlist.id).where(Playlist.owner_id == str(username or ''))}
        ids = (mine - inbox) | self.get_hidden_playlist_ids()
        if not ids:
            return set()
        return {r[0] for r in PlaylistTrack.select(PlaylistTrack.track_uri)
                .where(PlaylistTrack.playlist_id.in_(list(ids))).tuples()}

    def _content_uris(self, kind, key):
        """The tracks a content line stands for, from the cache."""
        return {'track': lambda: ['spotify:track:' + key],
                'album': lambda: self.get_album_tracks(key),
                'artist': lambda: self.get_artist_track_uris(key),
                'playlist': lambda: self.get_playlist_track_uris(key),
                'tag': lambda: self.get_tag_track_uris(key)}[kind]() or []

    def box_targets(self, box, username):
        """The playlists of this account the box names: where an added track can go. A
        `spotify:track:` line would do for any box, but it takes a place in EVERY fill."""
        ids = [key for kind, key in map(boxmood.classify, boxmood.content_lines(box.data))
               if kind == 'playlist']
        if not ids or not username:
            return []
        own = {p.id: p.name or p.id for p in Playlist.select(Playlist.id, Playlist.name).where(
            Playlist.id.in_(ids), Playlist.owner_id == str(username),
            (Playlist.in_library.is_null()) | (Playlist.in_library == True))}  # noqa: E712
        return [{'id': i, 'name': own[i]} for i in dict.fromkeys(ids) if i in own]

    def box_nearby_rows(self, box, username):
        """(members, heard, refused), as boxnear.propose takes them."""
        heard, tags = self._near_corpus()
        alias = self.track_alias_map()
        uris = set()
        for line in boxmood.content_lines(box.data):
            kind, key = boxmood.classify(line)
            if kind:
                uris.update(alias.get(u, u) for u in self._content_uris(kind, key) if u)
        members = [heard[u] for u in uris if u in heard]
        others = sorted(u for u in uris if u not in heard)
        for i in range(0, len(others), 500):
            chunk = others[i:i + 500]
            members += self._near_rows(f"t.uri IN ({','.join(['%s'] * len(chunk))})", chunk, tags).values()
        filed = {alias.get(u, u) for u in self._filed_uris(username)}
        rows = [dict(r, free=not r['aside'] and u not in filed) for u, r in heard.items()]
        refused = {r[0] for r in BoxRefusal.select(BoxRefusal.track_uri)
                   .where(BoxRefusal.box_uid == box.uid).tuples()}
        return members, rows, refused

    @staticmethod
    def is_near_box(box):
        """A box with a character of its own, one can file into. Not an inbox, nor what is set
        aside, nor a mix: a box of boxes, or an AUTO one, is made of everything."""
        return (box.option_type or 'library') == 'library' and not any(
            line.startswith(('box:', 'auto', 'meta_')) for line in boxmood.content_lines(box.data))

    def near_profiles(self, username):
        """{uid: (box, Profile, uris)} for the pinned boxes, what a track is compared with.
        2 s for ten boxes here, so each is kept while its lines and the corpus are the same."""
        with NearbyMixin._near_lock:
            self._near_corpus()
            corpus = NearbyMixin._near_memo[0]
            memo, out = NearbyMixin._near_boxes, {}
            for box in Box.select().where(Box.favorite == True):  # noqa: E712
                if not self.is_near_box(box):
                    continue
                kept = memo.get(box.uid)
                if not kept or kept[0] != (corpus, box.data):
                    members, heard, _ = self.box_nearby_rows(box, username)
                    kept = memo[box.uid] = ((corpus, box.data), boxnear.Profile(members, heard),
                                            {m['uri'] for m in members})
                out[box.uid] = (box, kept[1], kept[2])
            return out

    def forget_near_box(self, uid):
        """Its content has just changed."""
        NearbyMixin._near_boxes.pop(uid, None)

    def near_track(self, uri):
        """The row of one track, heard or not, as boxnear takes it."""
        _, tags = self._near_corpus()
        return self._near_rows('t.uri = %s', (uri,), tags).get(uri)

    def set_track_status(self, uri, status):
        Track.update(option_type=status).where(Track.uri == uri).execute()

    def refused_boxes(self, uri):
        return {r[0] for r in BoxRefusal.select(BoxRefusal.box_uid)
                .where(BoxRefusal.track_uri == uri).tuples()}

    def artist_names(self, ids):
        ids = [i for i in ids if i]
        return {a.id: a.name or '' for a in Artist.select(Artist.id, Artist.name)
                .where(Artist.id.in_(ids))} if ids else {}

    def refuse_for_box(self, box_uid, uri, refused=True):
        """This track is not for this box. It says nothing of the track elsewhere, which is
        what `disliked` is for."""
        if refused:
            BoxRefusal.insert(box_uid=box_uid, track_uri=uri,
                              refused_at=datetime.datetime.utcnow()).on_conflict_ignore().execute()
        else:
            BoxRefusal.delete().where(BoxRefusal.box_uid == box_uid,
                                      BoxRefusal.track_uri == uri).execute()
