"""Episodes: feeds, Radio France shows and subjects, their catalogue."""

import contextlib
import datetime
import re
import time
from urllib import error as url_error, parse

from mopidy_podcast import Extension, feeds

from o2m_core import boxdirectives as bdir, episodeid, radiofrance as rf
from o2m_core.o2mmodels import Box


class SpokenMixin:

    def add_podcast_from_channel(self,box,uri, max_results, latest_only=False):
        feedurl = uri.split("+")[1]
        #parsing url ?
        par = parse.parse_qs(parse.urlparse(feedurl).query)
        print(f"par : {par} and uri : {uri}")
        # '?max_results=N' on the feed is a CEILING combined with the share the box
        # allocated — it used to REPLACE it, which let one feed ignore the budget
        # entirely (and silently defeated meta_fill's equal split in auto mode).
        if 'max_results' in par : max_results_pod = min(int(par['max_results'][0]), max_results)
        else : max_results_pod = max_results
        #volume=parse.parse_qs(parse.urlparse(feedurl).query)['volume'][0]

        shows = self.get_unread_podcasts(uri, 0, max_results_pod, latest_only=latest_only)
        #print(f'Shows : {shows}')
        #print(f'max_results_pod : {max_results_pod}')
        #self.add_tracks(box, shows, max_results_pod)
        return shows

    # A parsed feed is kept this long. Long enough for one fill to read each feed
    # once — the prefetch in tracklistappend_box, then the dispatch — short enough
    # that a new episode is seen on the next activation.
    _FEED_TTL = 120
    # A HOST that did not answer is left alone this long. A failure used to be
    # forgotten at once, so a dead host cost its timeout again for each of its feeds,
    # after the prefetch had already paid it: 40 s per reading of a box holding three
    # feeds of podcasts.nova.fr, down on 2026-12-24.
    _FEED_DOWN_TTL = 300
    def _feed_items(self, url):
        """The items of one feed, fetched and parsed, memoised _FEED_TTL seconds.
        Failures raise. Only a host that did not answer is remembered
        (_FEED_DOWN_TTL): an HTTP error or a malformed feed is about one address,
        and comes back at once.

        Every fetch shares ONE SSLContext. Building one loads the whole CA store,
        which costs 0.64s on the Raspberry Pi 3B (OpenSSL 3.0) — urllib builds a
        fresh one per request, so a box of 23 feeds spent ~15s on that alone."""
        key = (url, self.option_sort)
        cache = self.__dict__.setdefault('_feed_cache', {})
        hit = cache.get(key)
        if hit and time.time() - hit[0] < self._FEED_TTL:
            return hit[1]
        host = parse.urlsplit(url).netloc
        down = self.__dict__.setdefault('_feed_down', {})
        if time.time() < down.get(host, 0):
            raise url_error.URLError(f"{host} is not answering")
        opener = self.__dict__.get('_feed_opener')
        if opener is None:
            import ssl
            from urllib.request import HTTPSHandler, build_opener
            opener = build_opener(HTTPSHandler(context=ssl.create_default_context()))
            # Same User-Agent as mopidy-podcast's own opener.
            opener.addheaders = Extension.get_url_opener({"proxy": {}}).addheaders
            self._feed_opener = opener
        try:
            f = opener.open(url, timeout=10)
            with contextlib.closing(f) as source:
                feed = feeds.parse(source)
        except url_error.HTTPError:
            raise
        except OSError:   # refused, unreachable, timed out (URLError included)
            down[host] = time.time() + self._FEED_DOWN_TTL
            raise
        down.pop(host, None)
        items = list(feed.items(self.option_sort))
        cache[key] = (time.time(), items)
        return items

    def prefetch_feeds(self, urls):
        """Fetch several feeds at once into the _feed_items memo. Each costs about
        1.4s on the Pi, nearly all of it TLS, so 23 feeds read one after the other
        took ~35s before the first episode was queued. Errors are left for the
        sequential read to report, feed by feed, as before."""
        urls = list(dict.fromkeys(urls))
        if len(urls) < 2:
            return
        import concurrent.futures as _cf
        def _one(u):
            try:
                self._feed_items(u)
            except Exception:
                pass
        try:
            with _cf.ThreadPoolExecutor(max_workers=min(8, len(urls))) as ex:
                list(ex.map(_one, urls))
        except Exception as e:
            print(f"feed prefetch pool: {e}")

    def get_podcast_from_url(self, url):
        try:
            shows = list(self._feed_items(url))
            # Keep the first max_results episodes
            del shows[self.max_results :]
            return shows
        except (url_error.HTTPError, url_error.URLError) as e:
            print(f"Podcast feed unavailable ({url}): {e}")
            return []
        except Exception as e:
            # Read timeout ('The read operation timed out'), malformed feed, etc. Skip THIS
            # feed instead of letting it bubble up to box_action, which would swallow it and
            # drop the whole podcast/info half of a cascade (intermittent 'no podcasts').
            print(f"Podcast feed skipped ({url}): {e}")
            return []

    def get_unread_podcasts(self, data, last_track_played, max_results=15, latest_only=False):
        uris = []
        feedurl = data.split("+")[1]

        shows = self.get_podcast_from_url(feedurl)
        if latest_only:
            # Feeds are read newest first (option_sort 'desc').
            shows = [i for i in shows if "app_rf_promotion" not in i.uri][:1]
        done = self.dbHandler.episodes_done([i.uri for i in shows])
        # Filter first, cut after. The feed used to be cut to max_results BEFORE the
        # read episodes were dropped, so a feed whose share is 1 gave nothing as
        # soon as its latest episode had been heard, however many unread ones
        # stood behind it — and in a box of 25 feeds every share is about 1.
        for item in shows:
            if max_results and len(uris) >= max_results:
                break
            if episodeid.item_key(item.uri) in done:
                continue   # finished or rejected, in this feed or another
            stat_pod = self.dbHandler.get_stat_by_uri(item.uri)
            if (stat_pod):
                #An explicit dislike drops the episode before any other rule
                if stat_pod.disliked: continue
                #Keep podcasts when
                #This is a podcast, never finished (read_count_end == 0), last listen < 0.9, not a promo
                if (stat_pod.option_type == "podcast" and not stat_pod.read_count_end > 0 and stat_pod.read_end < 0.9 and "app_rf_promotion" not in item.uri): uris.append(item.uri)
                #This is an info and podcast and read_end proportion < 0.9 and not a promotion podcast
                elif (not stat_pod.read_count_end > 0 and "app_rf_promotion" not in item.uri): uris.append(item.uri)
            elif ("app_rf_promotion" not in item.uri): uris.append(item.uri)
        #print(f"Show {shows}")
        #print(f"Unread Show {unread_shows}")
        return uris

    def _unread_spoken_uris(self, uris):
        """Keep only episodes not already finished/abandoned, and never promos.
        Extracted from get_unread_podcasts so RSS podcasts and Radio France
        OpenAPI episodes (plain https mp3, no 'podcast+' marker) share one rule."""
        out = []
        done = self.dbHandler.episodes_done(uris)
        for uri in uris or []:
            if not uri or "app_rf_promotion" in uri or episodeid.item_key(uri) in done:
                continue
            stat = self.dbHandler.get_stat_by_uri(uri)
            if stat is None:
                out.append(uri)
            # An explicitly rejected episode is done with, whatever its progress.
            elif stat.disliked:
                continue
            elif not stat.read_count_end > 0 and (stat.read_end or 0) < 0.9:
                out.append(uri)
        return out

    # ── Radio France (OpenAPI) ────────────────────────────────────────────────

    def rf_enabled(self):
        return bool(self._rf_api_key)

    def rf_stations(self):
        """Stations scanned by 'rf:sujet:' when the line names none. Spoken
        content lives on Culture/Inter; overridable in o2m.conf."""
        raw = (self.configO2M.get('radiofrance_stations', '') or '').strip()
        if raw:
            picked = [rf.STATIONS.get(x.strip().lower().replace(' ', ''), x.strip().upper())
                      for x in raw.split(',') if x.strip()]
            if picked:
                return picked
        return list(rf.DEFAULT_STATIONS)

    def search_rf_shows(self, query, limit=15, offset=0):
        """RF show catalogue keyword search. DB-only: the OpenAPI has no keyword
        search over shows, the catalogue is indexed by warmup_rf_shows."""
        return self.dbHandler.search_rf_shows(query, limit=limit, offset=offset)

    def rf_resolve_url(self, url):
        """A pasted radiofrance.fr URL -> {'show': <channel row>, 'episodes': [...]}.
        Show pages resolve directly; an EPISODE page resolves its parent show
        (showByUrl answers 'Not a show' for one) and pins that episode first."""
        if not self.rf_enabled():
            return None
        info = rf.parse_rf_url(url)
        if not info:
            return None
        show = rf.show_by_url(self._rf_api_key, info['show_url'])
        episodes = rf.episodes_of_show(self._rf_api_key, info['show_url'], first=20)
        if info.get('kind') == 'episode' and (info.get('episode_slug') or info.get('episode_id')):
            slug, eid = info.get('episode_slug') or '', info.get('episode_id') or ''
            def _is_target(e):
                page = e.get('page_url') or ''
                return (slug and slug in page) or (eid and eid in page)
            episodes.sort(key=lambda e: 0 if _is_target(e) else 1)
        if not show and not episodes:
            return None
        return {'show': show, 'episodes': episodes}

    def rf_show_episodes(self, show_url, max_results=15):
        """Latest unheard episodes of an RF show — the RSS-less equivalent of
        add_podcast_from_channel (RF's Show.podcast{rss} faults server-side)."""
        if not show_url:
            return []
        cached = self.dbHandler.get_episodes_by_channel(show_url, limit=max(max_results * 3, 30))
        ready = self._unread_spoken_uris(cached)[:max_results]
        if ready or self._podcast_cache_fresh():
            return ready
        if self.rf_enabled():
            eps = self._rf_convert(
                rf.episodes_of_show(self._rf_api_key, show_url, first=max(max_results * 2, 20)))
            for e in eps:
                self._remember_rf_published(e)
            ready = self._unread_spoken_uris([e['uri'] for e in eps])[:max_results]
            if ready:
                return ready
        # The API can list a show and carry no audio for any of it (Recto-Verso:
        # every diffusion has podcastEpisode null) while its feed holds them all.
        feed = self._rf_feed_for_show(show_url)
        return self.add_podcast_from_channel(None, 'podcast+' + feed, max_results) if feed else []

    def _remember_rf_published(self, episode):
        """Stash an RF episode's publication date. Their URIs are plain mp3 links,
        so mopidy resolves no metadata for them — the API is the only source.
        published_date is a unix timestamp; normalise it to the 'YYYY-MM-DD' the
        feed-based path already stores."""
        try:
            raw = episode.get('published')
            if not raw:
                return
            day = datetime.datetime.utcfromtimestamp(int(raw)).strftime('%Y-%m-%d')
            self._rf_published[episode['uri']] = day
            self.dbHandler.set_track_published(episode['uri'], day)
        except Exception:
            pass

    def rf_taxonomy_ids(self, value):
        """Keyword or raw taxonomy id -> filters for diffusions(), bucketed by the
        theme's DEPTH in its path: diffusions takes themes / subthemes /
        subsubthemes as separate arguments, and a depth-2 theme such as
        'arts-divertissements/cinema' matches nothing when passed as `themes`.
        Tags have no hierarchy and always go to `tags`."""
        hits = self.dbHandler.find_rf_taxonomy(value)
        buckets = {'themes': [], 'subthemes': [], 'subsubthemes': [], 'tags': []}
        # ONE id only. diffusions() INTERSECTS the ids it is given (verified:
        # Climat alone 7 episodes, Géopolitique alone 4, both together 0), so
        # passing every fuzzy match for a keyword would reliably return nothing.
        # find_rf_taxonomy already ranks exact before partial and THEME before TAG,
        # so the first hit is the best match.
        for h in hits[:1]:
            if (h.get('kind') or '') == 'TAG':
                buckets['tags'].append(h['id'])
                continue
            depth = (h.get('path') or '').count('/') + 1 if h.get('path') else 1
            key = 'themes' if depth <= 1 else ('subthemes' if depth == 2 else 'subsubthemes')
            buckets[key].append(h['id'])
        return buckets

    def rf_subject_episodes(self, keyword, max_results=15, stations=None):
        """Dynamic subject box: what the stations published on a theme/tag over
        the API's 7-day window, merged and de-duplicated."""
        if not self.rf_enabled() or not keyword:
            return []
        f = self.rf_taxonomy_ids(keyword)
        if not any(f.values()):
            print(f"rf:sujet: no Radio France subject matches {keyword!r}")
            return []
        # Cache first: the warmup keeps these episodes fresh, and reading them
        # locally is what makes activation instant AND repeatable — querying live
        # meant losing a few subjects to timeouts on every cold fill.
        cached = self.dbHandler.get_episodes_by_taxonomy(
            [i for v in f.values() for i in v], limit=max(max_results * 3, 30))
        ready = self._unread_spoken_uris(cached)[:max_results]
        if ready or self._podcast_cache_fresh():
            return ready
        import concurrent.futures as _cf
        targets = list(stations or self.rf_stations())
        def _one(station):
            try:
                return rf.diffusions(self._rf_api_key, station,
                                     themes=f['themes'], tags=f['tags'],
                                     subthemes=f['subthemes'], subsubthemes=f['subsubthemes'],
                                     days=rf.MAX_WINDOW_DAYS, first=50)
            except Exception as e:
                print(f"rf:sujet {keyword!r} on {station}: {e}")
                return []
        # One request per station, run together: they are independent and IO-bound.
        if len(targets) > 1:
            with _cf.ThreadPoolExecutor(max_workers=len(targets)) as ex:
                results = list(ex.map(_one, targets))
        else:
            results = [_one(t) for t in targets]
        seen, uris = set(), []
        for batch in results:
            for ep in self._rf_convert(batch):
                if ep['uri'] not in seen:
                    seen.add(ep['uri'])
                    uris.append(ep['uri'])
                    self._remember_rf_published(ep)
        return self._unread_spoken_uris(uris)[:max_results]

    # ── Podcast catalogue warmup ──────────────────────────────────────────
    # Box activation used to query Radio France live, once per subject per
    # station. That made it slow AND unstable: on a cold cache a burst of ~28
    # requests routinely lost several to timeouts, so the same box yielded
    # anywhere from 7 to 30 episodes. The catalogue is refreshed in the
    # background instead, and filling reads the DB.

    def _boxes_podcast_sources(self):
        """What the boxes actually reference: RSS feeds, RF shows, RF subjects.
        Scoped to referenced sources on purpose — the point is to preload what
        this install listens to, not to mirror Radio France."""
        feeds, shows, subjects = set(), set(), set()
        for b in Box.select():
            for raw in (b.data or '').splitlines():
                line = bdir.split_condition(raw)[1]   # see the note above: when ≠ whether
                if not line or line.startswith('#'):
                    continue
                if line.startswith('podcast+'):
                    feeds.add(re.sub(r'[?&]max_results=\d+', '', line.split('+', 1)[1]).strip())
                elif line.startswith('rf:show:'):
                    shows.add(line[len('rf:show:'):].strip())
                elif line.startswith(('rf:sujet:', 'rf:subject:')):
                    subjects.add(line.split(':', 2)[2].partition('@')[0].strip())
        return feeds, shows, subjects

    def warmup_podcast_catalogue(self, purge_days=365):
        """Refresh the episodes of every referenced source. Never raises."""
        self._rf_feed_keys = {}   # re-read each feed once per run, not stale ones
        feeds, shows, subjects = self._boxes_podcast_sources()
        try:
            self.sync_box_channels()
        except Exception as e:
            print(f"warmup_podcast_catalogue(sync_box_channels): {e}")
        total = 0
        for feed in feeds:
            try:
                title, image = self._feed_head(feed)
                self.dbHandler.upsert_podcast_channel(
                    feed, 'rss', title=title, url=feed, image_url=image)
                total += self._warm_feed(feed, feed)
            except Exception as e:
                print(f"warmup_podcast_catalogue(feed {feed}): {e}")
        for url in shows:
            try:
                eps = (self._rf_convert(rf.episodes_of_show(self._rf_api_key, url, first=40))
                       if self.rf_enabled() else [])
                if eps:
                    feed = self._rf_feed_for_show(url)
                    self.dbHandler.upsert_podcast_channel(
                        url, 'rf', title=eps[0].get('show_title', ''), url=url,
                        feed_url=feed, image_url=self._feed_head(feed)[1] if feed else '')
                    self.dbHandler.upsert_episodes(eps, channel_id=url, dedup=True)
                    total += len(eps)
                else:
                    # No playable episode from the API (or no key): the show's
                    # feed, filed under the SHOW so rf_show_episodes finds it.
                    feed = self._rf_feed_for_show(url)
                    if feed:
                        total += self._warm_feed(feed, url)
            except Exception as e:
                print(f"warmup_podcast_catalogue(show {url}): {e}")
        if self.rf_enabled():
            for subject in subjects:
                try:
                    total += self._warm_subject(subject)
                except Exception as e:
                    print(f"warmup_podcast_catalogue(subject {subject}): {e}")
        try:
            self.dbHandler.set_cache_meta('warmup_podcasts_at', 1)
        except Exception:
            pass
        try:
            self.dbHandler.purge_old_episodes(purge_days)
        except Exception as e:
            print(f"warmup_podcast_catalogue(purge): {e}")
        print(f"warmup_podcast_catalogue: {total} episodes refreshed "
              f"({len(feeds)} feeds, {len(shows)} shows, {len(subjects)} subjects)")
        return total

    def _warm_feed(self, feed, channel_id):
        """Store a feed's episodes under channel_id; returns how many."""
        items = self.get_podcast_from_url(feed)
        # mopidy's Refs give a uri and a title but no date, and the date is
        # both what the Details panel shows and what makes an episode
        # identifiable across sources — so read it from the feed itself.
        dates = self._feed_pubdates(feed)
        eps = []
        for it in items:
            guid = (it.uri or '').split('#', 1)[-1]
            day, ekey = dates.get(guid, ('', ''))
            eps.append({'uri': it.uri, 'name': getattr(it, 'name', ''),
                        'day': day, 'key': ekey})
        return self.dbHandler.upsert_episodes(eps, channel_id=channel_id,
                                              option_type=self._spoken_type_for_uri(feed))

    def _podcast_cache_fresh(self, hours=6):
        """True while the catalogue warmup is recent enough to be believed —
        INCLUDING when it holds nothing for a subject. Without this the fill
        cannot tell 'not cached yet' from 'cached, and there is genuinely
        nothing this week', and re-queries the API for every empty subject —
        which is most of them, and exactly what made activation slow."""
        try:
            _v, at = self.dbHandler.get_cache_meta('warmup_podcasts_at')
            if not at:
                return False
            if isinstance(at, (int, float)):
                at = datetime.datetime.utcfromtimestamp(at)
            return (datetime.datetime.utcnow() - at).total_seconds() < hours * 3600
        except Exception:
            return False

    def _feed_title(self, feed_url):
        """The feed's own <title> — what the Details panel shows as the channel."""
        return self._feed_head(feed_url)[0]

    def _feed_head(self, feed_url):
        """(title, picture) of a feed, from its channel header: the picture is
        <itunes:image href>, else <image><url>. What the Channels shelf shows as
        the tile's cover. ('', '') when the feed cannot be read."""
        try:
            import urllib.request as _u, html as _h
            raw = _u.urlopen(_u.Request(feed_url, headers={'User-Agent': 'o2m/1.0'}),
                             timeout=15).read(200000).decode('utf-8', 'ignore')
            head = raw.split('<item', 1)[0]
            m = re.search(r'<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>', head, re.S)
            i = (re.search(r'<itunes:image[^>]*href=["\']([^"\']+)', head)
                 or re.search(r'<image>.*?<url>(?:<!\[CDATA\[)?\s*([^<\]\s]+)', head, re.S))
            return ((m.group(1).strip() if m else '')[:255],
                    _h.unescape(i.group(1).strip()) if i else '')
        except Exception:
            return '', ''

    def _feed_index(self, feed_url):
        """Parse a feed once into what the catalogue needs:
          guid -> (day, page_key)   and   page_key -> guid
        mopidy exposes neither the date nor the <link> from a browse Ref, and the
        <link> carries Radio France's episode id — the only exact join between a
        feed item and the same episode served by the API."""
        by_guid, by_key = {}, {}
        try:
            import email.utils, urllib.request as _u
            raw = _u.urlopen(_u.Request(feed_url, headers={'User-Agent': 'o2m/1.0'}),
                             timeout=15).read().decode('utf-8', 'ignore')
            for item in re.findall(r'<item>(.*?)</item>', raw, re.S):
                g = re.search(r'<guid[^>]*>([^<]+)</guid>', item)
                d = re.search(r'<pubDate>([^<]+)</pubDate>', item)
                lk = re.search(r'<link>([^<]+)</link>', item)
                if not g:
                    continue
                guid = g.group(1).strip()
                day = ''
                if d:
                    try:
                        day = email.utils.parsedate_to_datetime(
                            d.group(1).strip()).strftime('%Y-%m-%d')
                    except Exception:
                        day = ''
                pkey = rf.episode_key(lk.group(1) if lk else '')
                by_guid[guid] = (day, pkey)
                if pkey:
                    by_key[pkey] = guid
        except Exception as e:
            print(f"_feed_index({feed_url}): {e}")
        return by_guid, by_key

    def _feed_pubdates(self, feed_url):
        return self._feed_index(feed_url)[0]

    def _rf_feed_for_show(self, show_url):
        """Cached feed of a show; discovered from its page the first time."""
        if not show_url:
            return ''
        feed = self.dbHandler.get_channel_feed(show_url)
        if feed:
            return feed
        feed = rf.discover_feed(show_url)
        if feed:
            self.dbHandler.upsert_podcast_channel(show_url, 'rf', url=show_url, feed_url=feed)
        return feed

    def _rf_as_podcast_uri(self, ep):
        """A Radio France episode expressed the way every other podcast is:
        'podcast+<feed>#<guid>'.

        Both sources describe the same broadcast but ship different audio files
        (their ITEMA ids differ), so they used to produce two unrelated Track
        rows for one episode — split history, and a pile of special cases for the
        bare mp3 form. They do agree on the episode PAGE, whose id joins them
        exactly. Returns '' when the show has no discoverable feed or the episode
        is not in it yet (just published): the mp3 url is then kept as a fallback.
        """
        try:
            key = ep.get('key')
            show = ep.get('show_url')
            if not key or not show:
                return ''
            feed = self._rf_feed_for_show(show)
            if not feed:
                return ''
            cache = getattr(self, '_rf_feed_keys', None)
            if cache is None:
                cache = self._rf_feed_keys = {}
            if feed not in cache:
                cache[feed] = self._feed_index(feed)[1]
            guid = cache[feed].get(str(key))
            return f"podcast+{feed}#{guid}" if guid else ''
        except Exception as e:
            print(f"_rf_as_podcast_uri: {e}")
            return ''

    def _rf_convert(self, episodes):
        """Swap in the podcast+ form wherever it exists. Idempotent."""
        for ep in episodes or []:
            if not ep or not (ep.get('uri') or '').startswith('http'):
                continue
            alt = self._rf_as_podcast_uri(ep)
            if alt:
                ep['uri'] = alt
        return episodes

    def _warm_subject(self, subject):
        """Cache one subject's recent episodes, with their show and their subjects
        — the pivot is what lets the fill answer 'rf:sujet:' from the DB."""
        f = self.rf_taxonomy_ids(subject)
        if not any(f.values()):
            return 0
        n = 0
        for station in self.rf_stations():
            for ep in self._rf_convert(rf.diffusions(
                    self._rf_api_key, station,
                    themes=f['themes'], tags=f['tags'],
                    subthemes=f['subthemes'], subsubthemes=f['subsubthemes'],
                    days=rf.MAX_WINDOW_DAYS, first=50)):
                cid = ep.get('show_url') or ''
                if cid:
                    self.dbHandler.upsert_podcast_channel(
                        cid, 'rf', title=ep.get('show_title', ''), url=cid, station=station)
                self.dbHandler.upsert_episodes([ep], channel_id=cid or None, dedup=True)
                n += 1
        return n

    _RF_WARMUP_TTL = {'rf_shows': 7, 'rf_taxonomies': 30}   # days
    def _rf_should_warmup(self, entity_type):
        """TTL gate on CacheMeta. Deliberately simpler than
        SpotifyHandler.should_warmup: there is no reference total to compare a
        third-party catalogue against."""
        try:
            _v, updated_at = self.dbHandler.get_cache_meta(f'warmup_{entity_type}_at')
            if not updated_at:
                return True
            if isinstance(updated_at, (int, float)):
                updated_at = datetime.datetime.utcfromtimestamp(updated_at)
            return (datetime.datetime.utcnow() - updated_at).days >= self._RF_WARMUP_TTL.get(entity_type, 7)
        except Exception:
            return True

    def warmup_rf_shows(self, stations=None, max_pages=30):
        """Index the RF show catalogue station by station, 100/page (server cap),
        following the edge cursor — `shows` exposes no pageInfo, so a short page
        means the end."""
        total = 0
        for station in (stations or self.rf_stations()):
            after, pages = None, 0
            while pages < max_pages:
                rows, cursor = rf.list_shows(self._rf_api_key, station, first=rf.MAX_PAGE, after=after)
                if not rows:
                    break
                total += self.dbHandler.upsert_rf_shows(rows)
                pages += 1
                if not cursor:
                    break
                after = cursor
                time.sleep(0.25)
        print(f"warmup_rf_shows: {total} shows indexed")
        return total

    def warmup_rf_taxonomies(self, max_pages=12):
        """Index themes then tags — the vocabulary behind 'rf:sujet:'."""
        total = 0
        for kind in ('THEME', 'TAG'):
            after, pages = None, 0
            while pages < max_pages:
                rows, cursor = rf.list_taxonomies(self._rf_api_key, kinds=(kind,),
                                                  first=rf.MAX_PAGE, after=after)
                if not rows:
                    break
                total += self.dbHandler.upsert_rf_taxonomies(rows)
                pages += 1
                if not cursor:
                    break
                after = cursor
                time.sleep(0.25)
        print(f"warmup_rf_taxonomies: {total} subjects indexed")
        return total

    def warmup_radiofrance(self, force=False):
        """Refresh the RF catalogue caches. Never raises: Radio France being
        down must not take the rest of the warmup with it."""
        if not self.rf_enabled():
            print("warmup_radiofrance: no radiofrance_api_key, skipping")
            return
        for entity_type, method in (('rf_taxonomies', self.warmup_rf_taxonomies),
                                    ('rf_shows', self.warmup_rf_shows)):
            try:
                if force or self._rf_should_warmup(entity_type):
                    method()
                    self.dbHandler.set_cache_meta(f'warmup_{entity_type}_at', 1)
            except Exception as e:
                print(f"warmup_radiofrance({entity_type}) error: {e}")
