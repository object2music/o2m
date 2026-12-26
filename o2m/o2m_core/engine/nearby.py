"""Tracks proposed for a box, boxes proposed for a track (boxnear.py), and what the listener
answers. Nothing is filed by itself."""

from o2m_core import boxdirectives, boxnear


class NearbyMixin:

    # What is still to be filed. A track that has its place is not asked about.
    _TO_FILE = ('new', 'incoming')

    def _account(self):
        """Whose playlists are ours to write. No Spotify account configured: nobody's."""
        return getattr(self, 'username', None)

    def box_proposals(self, uid):
        """What is heard, filed nowhere, and close to this box."""
        db = self.dbHandler
        box = db.find_box_by_uid(uid)
        if box is None:
            return None
        if not db.is_near_box(box):
            return {'state': 'other', 'items': [], 'targets': []}
        state, items = boxnear.propose(*db.box_nearby_rows(box, self._account()))
        names = db.artist_names([i['artist'] for i in items])
        return {'state': state, 'targets': db.box_targets(box, self._account()), 'items': [
            {'uri': i['uri'], 'name': i['name'], 'artist': names.get(i['artist'], ''),
             'artist_uri': 'spotify:artist:' + i['artist'] if i['artist'] else '',
             'length': i['length'], 'why': i['why']} for i in items]}

    def track_proposals(self, uri):
        """The boxes a track still to be filed is close to. State: 'ok', 'placed' (it has its
        place, or is not music to file), 'untagged' (nothing to compare it by)."""
        db = self.dbHandler
        uri = db.track_alias_map().get(uri, uri)
        stat = db.get_stat_by_uri(uri) if (uri or '').startswith('spotify:track:') else None
        if (stat is None or stat.option_type not in self._TO_FILE or stat.disliked
                or uri in db._filed_uris(self._account())):
            return {'state': 'placed', 'items': []}
        row = db.near_track(uri)
        if not row or not row['tags']:
            return {'state': 'untagged', 'items': []}
        refused = db.refused_boxes(uri)
        boxes = {uid: b for uid, b in db.near_profiles(self._account()).items()
                 if uid not in refused and uri not in b[2]}
        items, taken = [], set()
        for _score, uid, why in boxnear.fits(row, {u: b[1] for u, b in boxes.items()}, limit=len(boxes)):
            box = boxes[uid][0]
            targets = db.box_targets(box, self._account())
            # Two boxes filling the same playlist are one answer, the closest.
            where = targets[0]['id'] if targets else uid
            if where in taken:
                continue
            taken.add(where)
            items.append({'uid': uid, 'name': box.description or uid, 'targets': targets, 'why': why})
            if len(items) == boxnear.MAX_BOXES:
                break
        return {'state': 'ok', 'items': items}

    def accept_for_box(self, uid, uri, playlist_id=None):
        """File a track in a box: in the playlist asked for, else in the first of the box's
        that is ours to write, else as a line of the box itself (the user's rule, 2026-12-26:
        a line takes a place in EVERY fill). Raises ValueError on what cannot be."""
        db = self.dbHandler
        box = db.find_box_by_uid(uid)
        if box is None:
            raise ValueError('box not found')
        if not (uri or '').startswith('spotify:track:'):
            raise ValueError('not a Spotify track')
        targets = db.box_targets(box, self._account())
        target = next((t for t in targets if t['id'] == playlist_id), None) if playlist_id \
            else (targets[0] if targets else None)
        if playlist_id and target is None:
            raise ValueError('this playlist is not one of the box')
        if target:
            if uri not in db.get_playlist_track_uris(target['id']):
                self.set_in_playlist(uri, target['id'], True)
            where = target['name']
        else:
            row = db.near_track(uri) or {}
            artist = db.artist_names([row.get('artist')]).get(row.get('artist'), '')
            label = ' — '.join(x for x in (row.get('name'), artist) if x)
            data, added = boxdirectives.append_line(box.data, uri, label)
            if added:
                box.data = data
                box.save()
            where = box.description or uid
        db.refuse_for_box(uid, uri, False)
        db.forget_near_box(uid)
        return {'ok': True, 'where': where, 'playlist': bool(target),
                'left_incoming': self._has_its_place(uri, target['id'] if target else None)}

    def _has_its_place(self, uri, playlist_id):
        """A track just filed is no longer waiting to be: it leaves the Incoming playlist, and its
        status becomes `library`, for a `new` one too, or a few more plays would send it to
        Incoming. Returns whether it left. When Spotify refuses, the filing stands and the track
        keeps the status that says where it still is."""
        stat = self.dbHandler.get_stat_by_uri(uri)
        if stat is None or stat.option_type not in self._TO_FILE:
            return False
        left = False
        if stat.option_type == 'incoming':
            incoming = self._incoming_playlist().strip()
            pid = incoming.split(':')[-1]
            if incoming and pid != playlist_id and (
                    uri in self.dbHandler.get_playlist_track_uris(pid) or self._track_in_playlist(uri, incoming)):
                try:
                    self.set_in_playlist(uri, pid, False)
                    left = True
                except Exception as e:
                    print(f"{uri} filed, but still in Incoming: {e}")
                    return False
        self.dbHandler.set_track_status(uri, 'library')
        return left

    def set_in_playlist(self, uri, playlist_id, inside):
        """Add a track to a playlist, or take it out: Spotify first, then the cache."""
        playlist_uri = f'spotify:playlist:{playlist_id}'
        if inside:
            self.spotifyHandler.add_tracks_playlist(self._account(), playlist_uri, [uri])
            self.dbHandler.save_playlist_track(playlist_id, uri)
        else:
            self.spotifyHandler.remove_tracks_playlist(playlist_uri, [uri])
            self.dbHandler.remove_playlist_track(playlist_id, uri)
        try:
            self.dbHandler.create_playlist_log(uri, playlist_uri, 'add' if inside else 'remove',
                                               username=self._account())
        except Exception as e:
            print(f"playlist log: {e}")
