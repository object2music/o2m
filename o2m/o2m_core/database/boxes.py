"""The boxes: one, many, by content, and the names of the lines they hold."""

import datetime
import random

from peewee import IntegrityError

from o2m_core import boximage, tvcast, virtualbox
from o2m_core.o2mmodels import Album, Artist, Box, BoxImage, BoxRefusal, Playlist, PodcastChannel, Track


class BoxesMixin:

    #BOX
    def create_box(self, uid, media_url):
        try:
            self.log.info('Creating Box with uid : {} and media url {}'.format(uid, media_url))
            print('Creating Box with uid : {} and media url {}'.format(uid, media_url))
            # box = Box(uid=uid)
            # response = box.save()
            box = Box.create(uid=uid)
            print(box)
            return box
            # if response == 1:
            #     self.log.info('Box created : {}'.format(box))
            #     return box
            # else:
            #     print('error')
            #     print(response)
        except IntegrityError as err:
            self.log.error(err)

    
    def get_all_boxs(self):
        query = Box.select()
        return self.transform_query_to_list(query)

    def new_box(self, uid):
        """Create an empty box with the given uid. Unlike create_box, lets
        IntegrityError propagate — callers must check box_exists first."""
        return Box.create(uid=uid)

    def delete_box(self, uid):
        """Delete one box. Returns the number of rows removed (0 = unknown uid)."""
        BoxRefusal.delete().where(BoxRefusal.box_uid == uid).execute()
        return Box.delete().where(Box.uid == uid).execute()

    def count_boxes_referencing(self, uid):
        """How many OTHER boxes cascade-include this one via a 'box:<uid>' line.
        Those lines keep working (the cascade skips unknown uids) but the user
        deserves to know the include will go dead."""
        return (Box.select()
                .where((Box.uid != uid) & (Box.data.contains('box:' + uid)))
                .count())

    def resolve_uris(self, uris):
        """Batch-resolve data-line uris to display names, cache-only (never hits
        Spotify). Returns {uri: {'name', 'kind', 'sub'}}; unresolved uris are absent."""
        out = {}
        for uri in uris:
            if not isinstance(uri, str):
                continue
            try:
                if uri.startswith('spotify:track:'):
                    t = Track.get_or_none(Track.uri == uri)
                    if t and t.name:
                        out[uri] = {'name': t.name, 'kind': 'track', 'sub': None}
                elif uri.startswith('spotify:album:'):
                    a = Album.get_or_none(Album.id == uri.rsplit(':', 1)[1])
                    if a and a.name:
                        out[uri] = {'name': a.name, 'kind': 'album', 'sub': a.artist_name}
                elif uri.startswith('spotify:artist:'):
                    a = Artist.get_or_none(Artist.id == uri.rsplit(':', 1)[1])
                    if a and a.name:
                        out[uri] = {'name': a.name, 'kind': 'artist', 'sub': None}
                elif uri.startswith('spotify:playlist:'):
                    p = Playlist.get_or_none(Playlist.id == uri.rsplit(':', 1)[1])
                    if p and p.name:
                        out[uri] = {'name': p.name, 'kind': 'playlist', 'sub': None}
                elif uri.startswith('box:'):
                    b = Box.get_or_none(Box.uid == uri[4:])
                    if b:
                        out[uri] = {'name': b.description or b.uid, 'kind': 'box',
                                    'sub': b.option_type}
                elif uri.startswith(('web:', 'xp:')):
                    # Two different things wear this prefix, and the editor shows
                    # both: a box line names a PAGE (registered as a web channel
                    # when it was first read), while a line naming a single media
                    # is a Track like any episode. Ask for the page first — it is
                    # the shape a person types — then fall back to the item.
                    # Look the row up under the CURRENT spelling: a legacy
                    # 'xp:' line still plays, so it should still be named, and
                    # the rows it points at were migrated to 'web:'.
                    target = uri.split(':', 1)[1]
                    uri_key = 'web:' + target
                    host = ''
                    try:
                        from urllib.parse import urlparse
                        host = (urlparse(target).hostname or '')
                        if host.startswith('www.'):
                            host = host[4:]      # not lstrip(): it strips CHARACTERS,
                                                 # and would turn wired.com into ired.com
                    except Exception:
                        pass
                    ch = PodcastChannel.get_or_none(PodcastChannel.id == target)
                    if ch and (ch.title or '').strip():
                        out[uri] = {'name': ch.title.strip(), 'kind': 'web', 'sub': host}
                    else:
                        t = (Track.get_or_none(Track.uri == uri_key)
                             or Track.get_or_none(Track.uri == uri))
                        if t and t.name:
                            out[uri] = {'name': t.name, 'kind': 'web', 'sub': host}
            except Exception as err:
                self.log.error(f'resolve_uris: {uri}: {err}')
        return out

    def find_box_by_uid(self, uid):
        """The stored box with this uid, or None — WITHOUT creating one.

        `get_box_by_uid` below opens a box for any uid it does not know, which is
        right where it comes from (an unseen NFC tag IS a new box) and wrong
        everywhere else. Every read-only path — displaying the name of the box
        that owns a track, testing existence — asks this one instead."""
        if not uid:
            return None
        results = self.transform_query_to_list(Box.select().where(Box.uid == uid))
        return results[0] if results else None

    def get_box_by_uid(self, uid):
        #self.log.info('searching for box : {} '.format(uid))
        # A virtual object's uid (obj:<uri>, see o2m_core/virtualbox.py) is not a
        # box and must never become one: it reaches here through the uid-keyed
        # paths — /api/track_info resolving the owner of the playing track, most
        # quietly — and the auto-create below would open a junk row per tap on a
        # mosaic tile.
        if virtualbox.is_virtual(uid):
            return None
        box = self.find_box_by_uid(uid)
        if box is not None:
            return box
        return self.create_box('mopidy_box', '')

    def get_boxes_pinned(self):
        #results = Box.select().where(Box.favorite == 1).get()
        results = list(Box.select().where(Box.favorite == 1).order_by(Box.description).dicts())
        #results = list(Box.select().where(Box.favorite == 1).order_by(Box.description.desc()).dicts())
        if len(results) > 0:
            return results
        else:
            return []

    def get_boxes_all(self):
        """Every stored box, pinned or not, named first then by name — what the
        box editor's Browse > Your boxes offers to include (box:<uid>). An NFC
        tag that was never pinned is a box too, and is often what one includes."""
        try:
            rows = list(Box.select().dicts())
        except Exception as e:
            self.log.error(f"get_boxes_all: {e}")
            return []
        rows.sort(key=lambda b: (not (b.get('description') or '').strip(),
                                 (b.get('description') or b.get('uid') or '').lower()))
        return rows

    def get_box_by_option_type(self, option_type):
        #self.log.info(f'searching for box with option_type: {option_type}')
        query = Box.select().where(Box.option_type == option_type)
        results = self.transform_query_to_list(query)
        if len(results) > 0:
            r = random.randint(0, len(results)-1)
            return results[r]

    def get_news_source_box(self):
        """The `new` box an AUTO mix draws its news bucket from, at random among
        those that hold something for the tracklist. A `tv:` box typed `new`
        resolves to no track, so drawing it left the whole bucket empty."""
        boxes = [b for b in self.get_boxes_by_option_type('new')
                 if not tvcast.is_tv_box(b.data)]
        return random.choice(boxes) if boxes else None

    def get_boxes_by_option_type(self, option_type):
        """All boxes with this option_type (deterministic list — unlike
        get_box_by_option_type which returns a RANDOM one)."""
        return self.transform_query_to_list(
            Box.select().where(Box.option_type == option_type))

    def get_box_by_data_contains(self, needle):
        """Return the first box whose data field contains `needle` (e.g. 'auto:library')."""
        query = Box.select().where(Box.data.contains(needle))
        results = self.transform_query_to_list(query)
        if len(results) > 0:
            return results[0]
        return None

    def box_exists(self, uid):
        if len(Box.select().where(Box.uid == uid)) > 0:
            return True
        else:
            return False

    def transform_query_to_list(self, query):
        boxs = []
        for box in query:
            boxs.append(box)
        return boxs

    # ── Box pictures (o2m_core/boximage.py) ───────────────────────────────────

    def save_box_image(self, data, mime):
        """Store a checked picture and return its sha1. The same bytes twice
        are one row: the second upload only finds the first."""
        h = boximage.digest(data)
        if not BoxImage.select(BoxImage.sha1).where(BoxImage.sha1 == h).exists():
            BoxImage.insert({
                'sha1': h, 'mime': mime, 'data': data, 'size': len(data),
                'created_at': datetime.datetime.utcnow(),
            }).on_conflict_ignore().execute()
        return h

    def get_box_image(self, sha1):
        """(mime, bytes) or None."""
        row = BoxImage.get_or_none(BoxImage.sha1 == sha1)
        return (row.mime, bytes(row.data)) if row else None

    def sweep_box_images(self):
        """Delete the pictures no box points at any more, once past the grace
        period (an upload happens before the box is saved — or created). The
        references are read from every box, pinned or not, and a box that
        refers to a picture keeps it whatever instance wrote it. Returns the
        number deleted."""
        used = boximage.referenced(
            b.image_url for b in Box.select(Box.image_url).where(Box.image_url.is_null(False)))
        cutoff = datetime.datetime.utcnow() - datetime.timedelta(hours=boximage.ORPHAN_GRACE_HOURS)
        q = BoxImage.select(BoxImage.sha1).where(BoxImage.created_at < cutoff)
        stale = [r.sha1 for r in q if r.sha1 not in used]
        if stale:
            BoxImage.delete().where(BoxImage.sha1.in_(stale)).execute()
            print(f"[box_image] swept {len(stale)} unreferenced picture(s)")
        return len(stale)
