"""Spotify playlists as cached: content, membership, freshness."""

import re as _re
import datetime
import random

from o2m_core import boxdirectives
from o2m_core.o2mmodels import Box, Playlist, PlaylistTrack, Track, db
from o2m_core.database.common import CACHE_TTL


class PlaylistsMixin:

    # ─── Playlist cache ────────────────────────────────────────────────────────

    def save_playlist(self, playlist_data):
        """Upsert a playlist from a Spotify API playlist dict."""
        if not playlist_data or not playlist_data.get('id'):
            return None
        pl_id = playlist_data['id']
        images = playlist_data.get('images') or []
        owner = playlist_data.get('owner') or {}
        row = {
            'id':           pl_id,
            'uri':          playlist_data.get('uri', f'spotify:playlist:{pl_id}'),
            'name':         playlist_data.get('name'),
            'description':  playlist_data.get('description'),
            'owner_id':     owner.get('id'),
            'total_tracks': (playlist_data.get('tracks') or {}).get('total'),
            'snapshot_id':  playlist_data.get('snapshot_id'),
            'image_url':    images[0]['url'] if images else None,
            'storage':      'sp',
            'cached_at':    datetime.datetime.utcnow(),
        }
        # An update, not a REPLACE: REPLACE deletes and re-inserts the row, which
        # silently put `in_library` back to its default on every re-cache — a
        # playlist that had left the library came back as in it.
        update_fields = {k: v for k, v in row.items() if k != 'id'}
        Playlist.insert(row).on_conflict(action='update', update=update_fields).execute()
        return pl_id

    def touch_playlist(self, playlist_id, name=None):
        """Mark a playlist as just cached when its content came from somewhere
        other than the Web API (Mopidy), which has no metadata dict to save.
        Creates a minimal row if needed; never touches what it does not know."""
        updates = {'cached_at': datetime.datetime.utcnow()}
        # A row created here was met through a box line, not the library listing:
        # it starts OUT of the library (the column's default says in), or the
        # AUTO playlists source would draw from it when it falls back to the
        # cache. The listing (set_playlists_in_library) corrects it if it is in.
        row = {**updates, 'id': playlist_id, 'uri': f'spotify:playlist:{playlist_id}',
               'storage': 'sp', 'in_library': False}
        if name:
            row['name'] = name
        Playlist.insert(row).on_conflict(action='update', update=updates).execute()

    def replace_playlist_tracks(self, playlist_id, uris, added_at=None, prune=True):
        """Store `uris` as the cached content of a playlist, in that order; with
        `prune`, drop the links that are no longer in it.

        Appending alone was not enough for a playlist whose content is
        regenerated (Discover Weekly, a daily mix): it would have accumulated
        every past week. Pruning is the caller's call, because it is only safe
        against a source that is current — the Web API, or Mopidy for a playlist
        o2m never writes to. Mopidy's view of a playlist o2m DOES write to lags
        behind (see cache_all_playlists), and pruning against it would drop a
        track added a moment ago. Nothing happens on an empty list: a fetch that
        found nothing is not proof the playlist is empty."""
        uris = [u for u in dict.fromkeys(uris or []) if u]
        if not uris:
            return 0
        with db.atomic():
            if prune:
                (PlaylistTrack.delete()
                 .where((PlaylistTrack.playlist_id == playlist_id)
                        & (PlaylistTrack.track_uri.not_in(uris)))
                 .execute())
            for position, u in enumerate(uris):
                # added_at only when the source knows it (the Web API does, Mopidy
                # does not): an existing link keeps the date it already had.
                when = self._parse_added_at((added_at or {}).get(u))
                update = {'position': position}
                if when:
                    update['added_at'] = when
                PlaylistTrack.insert({'playlist_id': playlist_id, 'track_uri': u,
                                      'position': position, 'added_at': when}).on_conflict(
                    action='update', update=update).execute()
        return len(uris)

    def playlist_needs_refresh(self, playlist_id):
        """True when a playlist's cached content should be fetched again.

        Three horizons. A playlist with NO cached tracks is retried daily: its
        last fetch failed, and a failure is not a verdict. A DYNAMIC playlist —
        owned by Spotify, whose content is regenerated (Discover Weekly, the
        daily mixes, editorial ones) — is refreshed daily too. Everything else
        keeps the 7-day playlist TTL."""
        try:
            p = Playlist.get_by_id(playlist_id)
        except Playlist.DoesNotExist:
            return True
        if p.cached_at is None:
            return True
        cached_at = p.cached_at
        if isinstance(cached_at, (int, float)):
            cached_at = datetime.datetime.utcfromtimestamp(cached_at)
        age_days = (datetime.datetime.utcnow() - cached_at).total_seconds() / 86400
        has_tracks = PlaylistTrack.select().where(PlaylistTrack.playlist_id == playlist_id).exists()
        if not has_tracks or self.is_dynamic_playlist(playlist_id, p.owner_id):
            return age_days >= 1
        return age_days >= CACHE_TTL['playlist']

    @staticmethod
    def is_dynamic_playlist(playlist_id, owner_id=None):
        """Owned by Spotify: its content is generated, not curated. `37i9dQZ` is
        the prefix of every Spotify-generated id (editorial, Discover Weekly, the
        mixes), and it is what identifies one when the owner is unknown — the
        Web API answers 404 on them, so the owner often never reaches us."""
        return (owner_id == 'spotify') or str(playlist_id or '').startswith('37i9dQZ')

    @staticmethod
    def _parse_added_at(value):
        if isinstance(value, str):
            try:
                return datetime.datetime.strptime(value, '%Y-%m-%dT%H:%M:%SZ')
            except Exception:
                return None
        return value

    def save_playlist_track(self, playlist_id, track_uri, position=0, added_at=None):
        """Link a track to a playlist (upsert)."""
        import datetime
        if isinstance(added_at, str):
            try:
                added_at = datetime.datetime.strptime(added_at, '%Y-%m-%dT%H:%M:%SZ')
            except Exception:
                added_at = None
        try:
            PlaylistTrack.insert({
                'playlist_id': playlist_id,
                'track_uri':   track_uri,
                'position':    position,
                'added_at':    added_at,
            }).on_conflict_ignore().execute()
        except Exception as e:
            print(f"save_playlist_track error: {e}")

    def get_playlist_track_uris(self, playlist_id):
        """Return cached track URIs for a playlist, or empty list if none."""
        rows = list(PlaylistTrack.select(PlaylistTrack.track_uri)
                    .where(PlaylistTrack.playlist_id == playlist_id))
        return [r.track_uri for r in rows]

    def drop_playlist(self, playlist_id):
        """Forget a playlist entirely — its track links and its metadata row.
        For playlists that disappeared from the account (deleted or unfollowed);
        leaving them behind would let selection draw from a playlist that is gone."""
        try:
            links = PlaylistTrack.delete().where(PlaylistTrack.playlist_id == playlist_id).execute()
            Playlist.delete().where(Playlist.id == playlist_id).execute()
            return links
        except Exception as e:
            self.log.error(f"drop_playlist {playlist_id}: {e}")
            return 0

    def get_hidden_playlist_ids(self):
        """Ids of the Spotify playlists a `hidden` or `trash` box names.

        Being in the account's library says nothing about whether a playlist is
        meant to be mixed in: a box marked hidden is the statement that its
        content is kept OUT of the general mix. The AUTO `playlists` source drew
        from every library playlist regardless, so a hidden box's playlist
        surfaced in the auto mix (observed with "Liv", 2026-09-24). Time windows
        are ignored on purpose — a window says when the box plays a line, not
        whether the box claims it — and so are `#`-disabled lines."""
        ids = set()
        for b in Box.select(Box.data).where(Box.option_type.in_(('hidden', 'trash'))):
            for _applies, payload in boxdirectives.iter_lines(b.data or ''):
                m = _re.match(r'spotify:playlist:([A-Za-z0-9]+)', payload or '')
                if m:
                    ids.add(m.group(1))
        return ids

    def get_all_cached_playlist_ids(self, in_library_only=False):
        """Return IDs of all playlists that have at least one cached track.
        With *in_library_only*, skip the ones that left the account's library —
        their cache is kept, but nothing should be played from them any more."""
        rows = (PlaylistTrack.select(PlaylistTrack.playlist_id)
                .group_by(PlaylistTrack.playlist_id))
        ids = [r.playlist_id for r in rows]
        if not in_library_only:
            return ids
        gone = {p.id for p in Playlist.select(Playlist.id)
                .where(Playlist.id.in_(ids) & (Playlist.in_library == False))}  # noqa: E712
        return [i for i in ids if i not in gone]

    def set_playlists_in_library(self, library_ids):
        """Flag which cached playlists are still in the account's library.
        *library_ids* must come from a COMPLETE listing — a truncated one would
        mark half the library as gone."""
        if not library_ids:
            return 0
        try:
            Playlist.update(in_library=True).where(Playlist.id.in_(list(library_ids))).execute()
            return (Playlist.update(in_library=False)
                    .where(Playlist.id.not_in(list(library_ids)))
                    .where((Playlist.in_library.is_null()) | (Playlist.in_library == True))  # noqa: E712
                    .execute())
        except Exception as e:
            self.log.error(f"set_playlists_in_library: {e}")
            return 0

    def get_playlists_for_select(self, owner_id=None):
        """Cached playlists for the edition picker. owned=True if owner_id matches.

        Playlists explicitly known to have left the account (in_library False) are
        hidden: the cache keeps their rows so their tracks stay attributable, but
        offering a deleted playlist as an edition target is a dead end. NULL means
        'not assessed yet' and is kept."""
        rows = list(Playlist.select(Playlist.id, Playlist.name, Playlist.uri, Playlist.owner_id)
                    .where((Playlist.in_library.is_null()) | (Playlist.in_library == True))  # noqa: E712
                    .order_by(Playlist.name))
        out = []
        for p in rows:
            out.append({
                'id':   p.id,
                'name': p.name or p.id,
                'uri':  p.uri or f'spotify:playlist:{p.id}',
                'owned': bool(owner_id) and p.owner_id == owner_id,
            })
        return out

    def get_playlists_with_track(self, track_uri):
        """Names/ids of cached playlists currently containing the track."""
        rows = list(PlaylistTrack.select(PlaylistTrack.playlist_id)
                    .where(PlaylistTrack.track_uri == track_uri))
        ids = [r.playlist_id for r in rows]
        if not ids:
            return []
        names = {p.id: (p.name or p.id)
                 for p in Playlist.select(Playlist.id, Playlist.name)
                 .where(Playlist.id.in_(ids)
                        & ((Playlist.in_library.is_null()) | (Playlist.in_library == True)))}  # noqa: E712
        # Only playlists still in the account: a deleted one must not show as a
        # current membership (its link rows are kept for history).
        return [{'id': i, 'name': names[i]} for i in ids if i in names]

    def remove_playlist_track(self, playlist_id, track_uri):
        PlaylistTrack.delete().where(
            (PlaylistTrack.playlist_id == playlist_id) & (PlaylistTrack.track_uri == track_uri)
        ).execute()

    def reconcile_playlist_tracks(self, playlist_id, current_uris):
        """Drop playlist↔track links no longer present in the Spotify playlist
        (tracks removed directly on Spotify). `current_uris` = the FULL current
        set of the playlist — callers MUST pass it only after a complete fetch.
        An empty set legitimately means the playlist was emptied."""
        try:
            cond = (PlaylistTrack.playlist_id == playlist_id)
            if current_uris:
                cond = cond & (PlaylistTrack.track_uri.not_in(list(current_uris)))
            return PlaylistTrack.delete().where(cond).execute()
        except Exception as e:
            self.log.error(f"reconcile_playlist_tracks: {e}")
            return 0

    def get_random_played_track_uris(self, limit):
        """Last-resort fallback: random spotify tracks from play history."""
        rows = list(Track.select(Track.uri)
                    .where((Track.read_count > 0) & (Track.storage == 'sp')))
        uris = [r.uri for r in rows]
        if not uris:
            return []
        random.shuffle(uris)
        return uris[:limit]
