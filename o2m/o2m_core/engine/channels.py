"""Radio stations, podcast feeds, shows and YouTube channels the boxes name."""

import re
import threading
from urllib import parse

from o2m_core import boxdirectives as bdir, webmedia
from o2m_core.o2mmodels import Box, Track


class ChannelsMixin:

    def search_radio_stations(self, query):
        """Keyword search over the names of the stations o2m knows — the
        content-search feature's radio source (list_radio_stations)."""
        q = (query or '').lower()
        if not q:
            return []
        return [r for r in self.list_radio_stations() if q in r['name'].lower()]

    def list_radio_stations(self):
        """Every radio stream named in a box — the Browse view's "Your radios".
        Stations aren't Track-backed the way a played track is; their name is the
        '#Label' comment line immediately preceding the stream line (the
        established convention — see e.g. the 'Radios' box), else the name a play
        stored on its Track row, else the host. Read over EVERY box, not only the
        pinned radio ones: a station included in a music box is still yours.
        Disabled ('#http…') lines are skipped; deduped by uri, first label wins."""
        results, seen, unnamed = [], set(), []
        for box in Box.select(Box.uid, Box.data):
            label = None
            # iter_lines resolves both window shapes: a gated stream is still listed.
            for _, line in bdir.iter_lines(box.data or ''):
                line = (line or '').strip()
                if not line:
                    continue
                if line.startswith('#'):
                    label = line.lstrip('#').strip()
                    continue
                if self.is_radio_uri(line) and line not in seen:
                    seen.add(line)
                    results.append({'uri': line, 'name': label or '', 'box_uid': box.uid})
                    if not label:
                        unnamed.append(results[-1])
                label = None
        if unnamed:
            names = {t.uri: t.name for t in Track.select(Track.uri, Track.name)
                     .where(Track.uri.in_([r['uri'] for r in unnamed]))}
            for r in unnamed:
                r['name'] = names.get(r['uri']) or parse.urlparse(r['uri']).netloc or r['uri']
        results.sort(key=lambda r: r['name'].lower())
        return results

    _YT_PLAYLIST_RE = re.compile(r'^(?:yt|youtube):playlist:([\w-]+)$')
    _YT_PLAYLIST_URL_RE = re.compile(r'^(?:yt|youtube|web):.*youtube\.com/playlist\?(?:.*&)?list=([\w-]+)')
    def _scan_box_channels(self, boxes):
        """Every channel line of the boxes → {'label', 'type', 'boxes', 'title'}.

        A channel is a podcast feed (`podcast+<feed>`, O2M's ?max_results= hint
        dropped), a Radio France show (`rf:show:<page>`) or a YouTube channel —
        its uploads playlist (`yt:playlist:UU…`), any other playlist, spelled as a
        line or as its address, or a channel ADDRESS typed as a
        line, converted the way the box builder converts it (webmedia.
        youtube_channel; an @handle costs one page read, memoised 6 h). Its
        label is the '#Label' line right before it; `type` is 'info' when ANY
        news box names it — sticky, like an episode's classification. Time
        windows are read through (a window says when a line plays, not whether
        the box refers to it); disabled lines are skipped."""
        found = {}
        for uid, data, option_type in boxes:
            label = None
            for _, line in bdir.iter_lines(data or ''):
                line = (line or '').strip()
                if not line:
                    continue
                if line.startswith('#'):
                    low = line.lower()
                    label = (None if ('podcast+' in low or 'yt:' in low or 'youtube' in low)
                             else line.lstrip('#').strip() or None)
                    continue
                key, title = None, ''
                if line.startswith(('podcast+', 'rf:show:')) and '#' not in line:
                    key = re.sub(r'[?&]max_results=\d+', '', line)
                else:
                    m = self._YT_PLAYLIST_RE.match(line) or self._YT_PLAYLIST_URL_RE.match(line)
                    if m:
                        key = 'yt:playlist:' + m.group(1)
                    elif 'youtube.com/' in line and line.startswith(('web:', 'yt:', 'youtube:')):
                        ch = webmedia.youtube_channel(re.sub(r'^web:', '', line))
                        key, title = ch.get('uri'), ch.get('name') or ''
                if key:
                    f = found.setdefault(key, {'label': None, 'type': 'podcast',
                                               'boxes': [], 'title': ''})
                    f['label'] = f['label'] or label
                    f['title'] = f['title'] or title
                    if option_type == 'info' and not key.startswith('yt'):
                        f['type'] = 'info'
                    if uid not in f['boxes']:
                        f['boxes'].append(uid)
                label = None
        return found

    def sync_box_channels(self, force=False):
        """Bring the channel table's box index up to date with the boxes
        (DatabaseHandler.sync_box_channels). Cheap when nothing changed: the
        boxes are read and hashed (a few ms), and the scan only runs when the
        hash moved — which also catches a box written by another instance on
        older code, or by hand in the database. Returns True when it wrote."""
        import hashlib
        boxes = list(Box.select(Box.uid, Box.data, Box.option_type).tuples())
        sig = hashlib.md5(repr(boxes).encode('utf-8', 'ignore')).hexdigest()
        lock = self.__dict__.setdefault('_channels_lock', threading.Lock())
        with lock:
            if not force and sig == getattr(self, '_channels_sig', None):
                return False
            self.dbHandler.sync_box_channels(self._scan_box_channels(boxes))
            self._channels_sig = sig
            return True

    def _box_channels(self):
        try:
            self.sync_box_channels()
        except Exception as e:
            print(f"sync_box_channels: {e}")
        return self.dbHandler.box_channel_rows()

    @staticmethod
    def _channel_name(ch):
        if not (ch.label or ch.title) and (ch.box_line or '').startswith('yt'):
            return 'YouTube playlist'
        return (ch.label or ch.title
                or parse.urlparse(ch.url or ch.feed_url or '').netloc or ch.box_line)

    def list_youtube_channels(self):
        """Every YouTube channel named in a box — the Browse view's counterpart
        of list_podcast_channels. Read from the channel table's box index."""
        rows = [{'uri': ch.box_line, 'name': self._channel_name(ch),
                 'box_uid': (ch.in_boxes or '').split(',')[0]}
                for ch in self._box_channels() if ch.box_line.startswith('yt')]
        rows.sort(key=lambda r: r['name'].lower())
        return rows

    def list_podcast_channels(self):
        """Every podcast channel named in a box — a feed or a Radio France show,
        as the box line that plays it (browse it into episodes, or play it).
        Read from the channel table's box index (see sync_box_channels)."""
        rows = [{'uri': ch.box_line, 'name': self._channel_name(ch),
                 'box_uid': (ch.in_boxes or '').split(',')[0]}
                for ch in self._box_channels() if not ch.box_line.startswith('yt')]
        rows.sort(key=lambda c: c['name'].lower())
        return rows

    def list_channel_objects(self):
        """The Boxes column's Channels shelf: every channel the boxes name, in
        the tile shape (uri/name/sub/image) plus `type` ('podcast' | 'info'),
        which the activation passes on (see virtualbox.spec)."""
        rows = []
        for ch in self._box_channels():
            yt = ch.box_line.startswith('yt')
            typ = 'info' if ch.spoken_type == 'info' else 'podcast'
            rows.append({'uri': ch.box_line, 'name': self._channel_name(ch), 'type': typ,
                         'sub': 'YouTube' if yt else ('News' if typ == 'info' else 'Podcast'),
                         'image': ch.image_url or ''})
        rows.sort(key=lambda r: r['name'].lower())
        return rows

    def search_podcast_channels(self, query):
        """Keyword search over podcast channel labels — the podcast half of the
        content-search feature (see list_podcast_channels)."""
        q = (query or '').lower()
        if not q:
            return []
        return [c for c in self.list_podcast_channels() if q in c['name'].lower()][:20]
