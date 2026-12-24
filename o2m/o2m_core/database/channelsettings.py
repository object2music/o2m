"""What a channel or a radio is set to: ad skip, volume boost, play limit."""

import re as _re
import hashlib

from o2m_core.o2mmodels import ChannelVideo, PodcastChannel, Track


class ChannelSettingsMixin:

    @staticmethod
    def _channel_ref(uri):
        """What a channel is known by, from any uri that names it or one of its
        episodes: 'podcast+<feed>[#guid]' → the feed (O2M's ?max_results= hint
        dropped), 'rf:show:<page>' and 'web:<page>' → the page, anything else
        as it is."""
        ref = (uri or '').strip()
        if ref.startswith('podcast+'):
            ref = ref[len('podcast+'):].split('#', 1)[0]
            ref = _re.sub(r'[?&]max_results=\d+$', '', ref)
        elif ref.startswith('rf:show:'):
            ref = ref[len('rf:show:'):]
        elif ref.startswith(('web:', 'xp:')):
            ref = ref.split(':', 1)[1]
        return ref

    def _channels_for(self, uri):
        """Every PodcastChannel row that stands for this channel. Usually one, but
        a Radio France show can be registered twice — under its show id or page
        (kind 'rf', the feed in feed_url) and under its feed (kind 'rss') — and a
        setting has to hold whichever of the two an episode resolves to."""
        ref = self._channel_ref(uri)
        ids, feeds = set(), set()
        try:
            if ref:
                # 'rf:show:<page>' names the show by its page: the row's id when
                # the box path registered it, its url when the catalogue did.
                for ch in PodcastChannel.select(PodcastChannel.id, PodcastChannel.feed_url).where(
                        (PodcastChannel.id == ref) | (PodcastChannel.feed_url == ref)
                        | (PodcastChannel.url == ref)):
                    ids.add(ch.id)
                    if ch.feed_url:
                        feeds.add(ch.feed_url)
                # ...and the twin registered under the feed itself.
                feeds.discard(ref)
                if feeds:
                    for ch in PodcastChannel.select(PodcastChannel.id).where(
                            PodcastChannel.id.in_(list(feeds)) | PodcastChannel.feed_url.in_(list(feeds))):
                        ids.add(ch.id)
            # An episode whose uri does not carry its feed (a 'web:' media, a bare
            # Radio France mp3) points at its channel through Track.channel_id.
            if uri and not ids:
                row = Track.select(Track.channel_id).where(Track.uri == uri).first()
                if row and row.channel_id:
                    ids.add(row.channel_id)
                # A video also answers to the playlists holding it.
                if uri.startswith(('yt:', 'youtube:')):
                    ids.update(v.channel for v in ChannelVideo.select(ChannelVideo.channel)
                               .where(ChannelVideo.uri == uri))
        except Exception as e:
            print(f"_channels_for error: {e}")
        return sorted(ids)

    _CHANNEL_SETTINGS = ('ad_skip_s', 'volume_boost_pct')
    def get_channel_setting(self, uri, field):
        """A channel's own setting (ad_skip_s, volume_boost_pct) for this uri — a
        channel or one of its episodes. 0 when unset or unknown; the largest when
        several rows stand for the channel."""
        assert field in self._CHANNEL_SETTINGS
        ids = self._channels_for(uri)
        if not ids:
            return 0
        col = getattr(PodcastChannel, field)
        try:
            vals = [getattr(ch, field) or 0 for ch in
                    PodcastChannel.select(col).where(PodcastChannel.id.in_(ids))]
            return max(vals) if vals else 0
        except Exception:
            return 0

    def set_channel_setting(self, uri, field, value, title=''):
        """Store a channel setting on every row standing for this channel. A feed
        listed from a box but never registered gets its row here: the setting
        must not depend on a warmup having happened to pass by."""
        assert field in self._CHANNEL_SETTINGS
        value = max(0, int(value or 0)) or None
        ids = self._channels_for(uri)
        if not ids:
            # Only a feed or a YouTube line can be registered from its uri alone: a
            # show page or a web page is not a feed, and a row claiming it is would
            # be wrong.
            ref = self._channel_ref(uri)
            if (uri or '').startswith(('yt:playlist:', 'youtube:playlist:')):
                self.register_yt_channel(uri, title)
                ids = [uri]
            elif not (uri or '').startswith('podcast+') or not ref.startswith('http'):
                return []
            else:
                self.upsert_podcast_channel(ref, 'rss', title=title or '', url=ref, feed_url=ref)
                ids = [ref]
        PodcastChannel.update({field: value}).where(PodcastChannel.id.in_(ids)).execute()
        return ids

    def sync_box_channels(self, found):
        """Write which channels the boxes name onto the channel table.

        `found`: box line → {'label', 'type', 'boxes', 'title'}, as scanned by
        O2mToMopidy._scan_box_channels. Each line is matched to EVERY row standing
        for its channel (`_channels_for`: a Radio France show can be registered
        under its page and under its feed); a line with none gets one — a feed
        under its feed url, a show under its page, a YouTube channel under its
        line. Rows no box names any more lose `in_boxes`, and with it their place
        in the listings; their settings and episodes stay. Returns the number of
        lines written."""
        touched = set()
        for line, f in found.items():
            ids = self._channels_for(line)
            if not ids:
                ref = self._channel_ref(line)
                if line.startswith('podcast+') and ref.startswith('http'):
                    self.upsert_podcast_channel(ref, 'rss', title=f.get('title') or f.get('label') or '',
                                                url=ref, feed_url=ref)
                    ids = [ref]
                elif line.startswith('rf:show:') and ref.startswith('http'):
                    self.upsert_podcast_channel(ref, 'rf', title=f.get('title') or f.get('label') or '',
                                                url=ref)
                    ids = [ref]
                elif line.startswith(('yt:playlist:', 'youtube:playlist:')):
                    pid = line.split(':', 2)[2]
                    self.upsert_podcast_channel(line, 'yt', title=f.get('title') or f.get('label') or '',
                                                url='https://www.youtube.com/playlist?list=' + pid)
                    ids = [line]
                else:
                    continue
            PodcastChannel.update({
                PodcastChannel.box_line: line,
                PodcastChannel.label: f.get('label') or None,
                PodcastChannel.spoken_type: f.get('type') or 'podcast',
                PodcastChannel.in_boxes: ','.join(f.get('boxes') or []) or None,
            }).where(PodcastChannel.id.in_(list(ids))).execute()
            touched.update(ids)
        stale = PodcastChannel.update({PodcastChannel.in_boxes: None}).where(
            PodcastChannel.in_boxes.is_null(False))
        if touched:
            stale = stale.where(PodcastChannel.id.not_in(list(touched)))
        stale.execute()
        return len(found)

    def box_channel_rows(self):
        """The channels the boxes name, one per box line: the rows `in_boxes`
        marks, a channel registered twice folded into one (the row with a
        picture and a title wins)."""
        by_line = {}
        for ch in (PodcastChannel.select().where(PodcastChannel.in_boxes.is_null(False))
                   .order_by(PodcastChannel.id)):
            cur = by_line.get(ch.box_line)
            if cur is None or (bool(ch.image_url), bool(ch.title)) > (bool(cur.image_url), bool(cur.title)):
                by_line[ch.box_line] = ch
        return list(by_line.values())

    def register_yt_channel(self, line, title=''):
        """Make sure a YouTube channel (its uploads line) has a row, so its
        videos can point at it and it can carry settings. An existing row keeps
        its title: a box's label or an earlier read is not overwritten."""
        if not line:
            return
        try:
            if PodcastChannel.get_or_none(PodcastChannel.id == line) is None:
                self.upsert_podcast_channel(
                    line, 'yt', title=title or '',
                    url='https://www.youtube.com/playlist?list=' + line.split(':', 2)[2])
        except Exception as e:
            print(f"register_yt_channel: {e}")

    def link_channel_videos(self, line, uris):
        """File these videos under a YouTube playlist, so its settings reach them."""
        rows = [{'key': hashlib.sha1(f'{line}\n{u}'.encode()).hexdigest(), 'channel': line, 'uri': u}
                for u in uris if u]
        if rows:
            ChannelVideo.insert_many(rows).on_conflict_ignore().execute()

    def get_channel_ad_skip(self, uri):
        """Seconds of pre-roll to skip for the channel of this uri."""
        return self.get_channel_setting(uri, 'ad_skip_s')

    def set_channel_ad_skip(self, uri, seconds, title=''):
        return self.set_channel_setting(uri, 'ad_skip_s', seconds, title)

    def get_play_limit(self, uri):
        """Seconds this radio plays before moving on (Track.play_limit_s), 0 = no limit."""
        try:
            row = Track.select(Track.play_limit_s).where(Track.uri == uri).first()
            return int(row.play_limit_s or 0) if row else 0
        except Exception:
            return 0

    def set_play_limit(self, uri, seconds):
        """Store a radio's play limit (0 clears it). Creates the row if absent: a
        station is set up before it has ever been played."""
        val = max(0, int(seconds or 0)) or None
        Track.insert({'uri': uri, 'play_limit_s': val}).on_conflict(
            action='update', update={'play_limit_s': val},
        ).execute()

    def get_radio_volume_boost(self, uri):
        """How much louder, in %, this radio plays (Track.volume_boost_pct), 0 = none."""
        try:
            row = Track.select(Track.volume_boost_pct).where(Track.uri == uri).first()
            return int(row.volume_boost_pct or 0) if row else 0
        except Exception:
            return 0

    def set_radio_volume_boost(self, uri, pct):
        """Store a radio's volume boost (0 clears it). Creates the row if absent,
        like set_play_limit."""
        val = max(0, int(pct or 0)) or None
        Track.insert({'uri': uri, 'volume_boost_pct': val}).on_conflict(
            action='update', update={'volume_boost_pct': val},
        ).execute()
