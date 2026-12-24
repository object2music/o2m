"""Tags into energy, valence and mood: the tables, and the scoring."""

import requests

import o2m_core.util as util


class TaggingMixin:

    def _init_tag_features(self):
        """Seed TagFeature table if empty, then load into instance attributes."""
        if not self._db:
            return
        try:
            from o2m_core.o2mmodels import TagFeature
            if TagFeature.select().count() == 0:
                self._seed_tag_features()
            self._reload_tag_features()
        except Exception as e:
            print(f"_init_tag_features error: {e} — falling back to hardcoded dicts")
            self._tag_mood_map = self._build_tag_mood_map_from_class()

    def _seed_tag_features(self):
        """Populate TagFeature from hardcoded class-level dicts (runs once on first startup)."""
        from o2m_core.o2mmodels import TagFeature, db as _db
        entries = {}  # tag → {energy, valence, mood, is_noise}

        for tag, (energy, valence) in self.__class__._TAG_FEATURES.items():
            entries[tag] = {'energy': energy, 'valence': valence, 'mood': None, 'is_noise': 0}

        for cat, tags in self.__class__._MOOD_TAGS.items():
            for tag in tags:
                if tag not in entries:
                    entries[tag] = {'energy': None, 'valence': None, 'mood': cat, 'is_noise': 0}
                elif entries[tag]['mood'] is None:
                    entries[tag]['mood'] = cat

        for cat, tags in self.__class__._GENRE_MOOD.items():
            for tag in tags:
                if tag not in entries:
                    entries[tag] = {'energy': None, 'valence': None, 'mood': cat, 'is_noise': 0}
                elif entries[tag]['mood'] is None:
                    entries[tag]['mood'] = cat

        for tag in self.__class__._NOISE_TAGS:
            if tag not in entries:
                entries[tag] = {'energy': None, 'valence': None, 'mood': None, 'is_noise': 1}
            else:
                entries[tag]['is_noise'] = 1

        with _db.atomic():
            for tag, data in entries.items():
                TagFeature.insert({'tag': tag, **data}).on_conflict_ignore().execute()
        print(f"_seed_tag_features: {len(entries)} entries seeded to DB")

    def _reload_tag_features(self):
        """Load TagFeature table into instance attributes, replacing hardcoded dicts."""
        from o2m_core.o2mmodels import TagFeature
        tag_features = {}
        tag_mood_map = {}
        noise_tags = set()

        for tf in TagFeature.select():
            if tf.is_noise:
                noise_tags.add(tf.tag)
                continue
            if tf.energy is not None and tf.valence is not None:
                tag_features[tf.tag] = (tf.energy, tf.valence)
            if tf.mood:
                tag_mood_map[tf.tag] = tf.mood

        self._TAG_FEATURES = tag_features
        self._tag_mood_map = tag_mood_map
        self._NOISE_TAGS   = frozenset(noise_tags)
        print(f"_reload_tag_features: {len(tag_features)} features, "
              f"{len(tag_mood_map)} mood mappings, {len(noise_tags)} noise tags")

    def _build_tag_mood_map_from_class(self):
        """Fallback: build {tag: mood_cat} from hardcoded class constants."""
        m = {}
        for cat, tags in self.__class__._MOOD_TAGS.items():
            for t in tags:
                m[t] = cat
        for cat, tags in self.__class__._GENRE_MOOD.items():
            for t in tags:
                if t not in m:
                    m[t] = cat
        return m

    _MOOD_TAGS = {
        'calm':      {'ambient', 'calm', 'chill', 'chillout', 'relaxing', 'peaceful', 'mellow',
                      'soft', 'gentle', 'background', 'meditation', 'sleep', 'quiet', 'downtempo',
                      'lo fi', 'lofi', 'slow', 'new age', 'nature', 'atmospheric'},
        'energetic': {'energetic', 'energy', 'upbeat', 'dance', 'workout', 'intense', 'driving',
                      'fast', 'exciting', 'party', 'power', 'aggressive', 'hard', 'loud',
                      'high energy', 'adrenaline', 'pump up'},
        'dark':      {'sad', 'melancholic', 'melancholy', 'dark', 'gloomy', 'depressing',
                      'emotional', 'heartbreak', 'sorrow', 'lonely', 'tears', 'grief',
                      'bittersweet', 'introspective'},
        'happy':     {'happy', 'feel good', 'feelgood', 'cheerful', 'uplifting', 'positive',
                      'joyful', 'fun', 'summer', 'sunshine', 'optimistic', 'euphoric'},
    }
    # Genre tags that can infer mood when track-level tags are absent
    _GENRE_MOOD = {
        'calm':      {'classical', 'piano', 'jazz', 'folk', 'acoustic', 'ambient', 'new age',
                      'chamber', 'baroque', 'bossa nova', 'easy listening', 'smooth jazz',
                      'instrumental', 'world', 'meditation',
                      'chanson', 'chanson francaise', 'french pop',
                      'singer songwriter',
                      'contemporary jazz', 'jazz manouche', 'cool jazz', 'nu jazz',
                      'lo fi', 'lofi', 'neo soul'},
        'energetic': {'metal', 'punk', 'hardcore', 'edm', 'techno', 'house', 'drum and bass',
                      'dubstep', 'electro', 'trance', 'breakbeat', 'industrial',
                      'rock', 'alternative', 'alternative rock', 'indie rock', 'hard rock',
                      'progressive rock', 'post rock', 'classic rock',
                      'post punk', 'new wave', 'jangle pop', 'britpop', 'indie pop',
                      'synthpop', 'art pop', 'psychedelic pop', 'psychedelic', 'neo psychedelia',
                      'hip hop', 'rap', 'electronic', 'r&b', 'indie',
                      'bebop', 'post bop', 'free jazz', 'acid jazz', 'jazz fusion', 'fusion'},
        'dark':      {'blues', 'gothic', 'black metal', 'doom metal', 'darkwave',
                      'experimental', 'noise', 'avant garde', 'drone metal', 'shoegaze',
                      'dark folk', 'dark ambient', 'emo', 'grunge',
                      'drone', 'trip hop'},
        'happy':     {'pop', 'reggae', 'funk', 'soul', 'disco', 'ska',
                      'african', 'afrobeat', 'afropop', 'latin', 'cumbia', 'salsa', 'samba',
                      'swing', 'big band', 'dance', 'pop rock', 'world music'},
    }
    # Numeric (energy, valence) per Last.fm tag — weighted average across matching tags.
    # energy: 0.0 = silence/sleep  → 1.0 = extreme metal
    # valence: 0.0 = grief/despair → 1.0 = euphoria/joy
    # Instruments (trumpet, guitar…) intentionally absent — they describe timbre, not mood.
    _TAG_FEATURES = {
        # ── Very low energy ───────────────────────────────────────────────────────
        'sleep':          (0.05, 0.50), 'ambient':        (0.10, 0.52),
        'meditation':     (0.08, 0.62), 'drone':          (0.08, 0.38),
        'nature':         (0.10, 0.65),
        # ── Low energy — ambiance calme ───────────────────────────────────────────
        'calm':           (0.18, 0.62), 'chill':          (0.22, 0.62),
        'chillout':       (0.22, 0.60), 'relaxing':       (0.18, 0.65),
        'peaceful':       (0.15, 0.70), 'mellow':         (0.25, 0.58),
        'soft':           (0.18, 0.62), 'gentle':         (0.15, 0.65),
        'background':     (0.12, 0.55), 'quiet':          (0.12, 0.58),
        'downtempo':      (0.28, 0.48), 'lo fi':          (0.22, 0.55),
        'lofi':           (0.22, 0.55), 'slow':           (0.18, 0.48),
        'new age':        (0.10, 0.65), 'atmospheric':    (0.18, 0.48),
        # ── Low-medium energy — acoustique / classique ────────────────────────────
        'classical':      (0.32, 0.55), 'piano':          (0.30, 0.55),
        'acoustic':       (0.38, 0.62), 'folk':           (0.38, 0.65),
        'instrumental':   (0.32, 0.55), 'easy listening': (0.25, 0.62),
        'chamber':        (0.28, 0.55), 'baroque':        (0.30, 0.55),
        'chanson':        (0.35, 0.58),
        # ── Jazz — famille ────────────────────────────────────────────────────────
        # Jazz = présence, swing, sophistication — PAS lounge (0.35 était trop bas)
        'jazz':           (0.52, 0.60), 'smooth jazz':    (0.35, 0.62),
        'cool jazz':      (0.40, 0.60), 'bossa nova':     (0.45, 0.72),
        'nu jazz':        (0.50, 0.58), 'jazz manouche':  (0.55, 0.68),
        'acid jazz':      (0.62, 0.65), 'jazz fusion':    (0.65, 0.55),
        'bebop':          (0.72, 0.58), 'post-bop':       (0.65, 0.55),
        'swing':          (0.68, 0.78), 'big band':       (0.65, 0.72),
        'electro jazz':   (0.60, 0.62), 'groovy':         (0.68, 0.75),
        # ── Medium energy ─────────────────────────────────────────────────────────
        'world':          (0.50, 0.62), 'country':        (0.55, 0.68),
        'blues':          (0.50, 0.28), 'soul':           (0.58, 0.70),
        'r&b':            (0.60, 0.65), 'indie':          (0.62, 0.55),
        'alternative':    (0.65, 0.48), 'pop':            (0.65, 0.72),
        'reggae':         (0.58, 0.78), 'funk':           (0.72, 0.78),
        'disco':          (0.75, 0.80), 'ska':            (0.72, 0.78),
        'rock':           (0.72, 0.50), 'hip hop':        (0.70, 0.52),
        'rap':            (0.72, 0.50),
        'trip hop':       (0.35, 0.42), 'shoegaze':       (0.60, 0.32),
        # rock / pop sous-genres
        'indie rock':     (0.70, 0.50), 'indie pop':      (0.62, 0.65),
        'jangle pop':     (0.65, 0.60), 'britpop':        (0.68, 0.55),
        'new wave':       (0.68, 0.45), 'post punk':      (0.70, 0.28),
        'synthpop':       (0.72, 0.62), 'art pop':        (0.58, 0.60),
        'psychedelic pop':(0.62, 0.65), 'psychedelic':    (0.60, 0.58),
        'neo psychedelia':(0.58, 0.55),
        'alternative rock': (0.68, 0.48), 'hard rock':    (0.80, 0.42),
        'progressive rock': (0.72, 0.50), 'classic rock':  (0.70, 0.50),
        'grunge':         (0.75, 0.30), 'emo':            (0.65, 0.22),
        'metalcore':      (0.88, 0.30), 'post rock':      (0.62, 0.42),
        # ── Dark/sad ──────────────────────────────────────────────────────────────
        'sad':            (0.30, 0.12), 'melancholic':    (0.28, 0.15),
        'melancholy':     (0.28, 0.15), 'dark':           (0.42, 0.18),
        'gloomy':         (0.28, 0.15), 'depressing':     (0.22, 0.10),
        'emotional':      (0.35, 0.28), 'heartbreak':     (0.28, 0.12),
        'sorrow':         (0.25, 0.15), 'lonely':         (0.22, 0.20),
        'grief':          (0.18, 0.08), 'bittersweet':    (0.38, 0.38),
        'introspective':  (0.30, 0.38), 'gothic':         (0.55, 0.20),
        'darkwave':       (0.58, 0.22),
        # ── Happy/positive ────────────────────────────────────────────────────────
        'happy':          (0.68, 0.90), 'feel good':      (0.65, 0.88),
        'feelgood':       (0.65, 0.88), 'cheerful':       (0.62, 0.88),
        'uplifting':      (0.65, 0.85), 'positive':       (0.62, 0.85),
        'joyful':         (0.68, 0.90), 'fun':            (0.70, 0.88),
        'summer':         (0.70, 0.85), 'sunshine':       (0.65, 0.88),
        'optimistic':     (0.62, 0.85), 'euphoric':       (0.82, 0.92),
        # ── High energy ───────────────────────────────────────────────────────────
        'energetic':      (0.85, 0.70), 'energy':         (0.85, 0.70),
        'upbeat':         (0.80, 0.80), 'dance':          (0.80, 0.78),
        'workout':        (0.85, 0.68), 'intense':        (0.85, 0.55),
        'driving':        (0.78, 0.58), 'fast':           (0.82, 0.58),
        'exciting':       (0.80, 0.75), 'party':          (0.82, 0.80),
        'power':          (0.82, 0.60), 'high energy':    (0.88, 0.68),
        'adrenaline':     (0.90, 0.60), 'pump up':        (0.88, 0.70),
        'electronic':     (0.68, 0.60), 'electro':        (0.72, 0.60),
        'edm':            (0.85, 0.70), 'house':          (0.80, 0.68),
        'techno':         (0.85, 0.55), 'trance':         (0.85, 0.65),
        'drum and bass':  (0.88, 0.58), 'dubstep':        (0.85, 0.50),
        'breakbeat':      (0.82, 0.58),
        # ── Very high energy ──────────────────────────────────────────────────────
        'punk':           (0.85, 0.52), 'metal':          (0.90, 0.35),
        'hardcore':       (0.92, 0.40), 'black metal':    (0.90, 0.18),
        'doom metal':     (0.72, 0.18), 'industrial':     (0.85, 0.28),
        'aggressive':     (0.88, 0.35), 'hard':           (0.82, 0.45),
        'loud':           (0.85, 0.50),
    }
    # Tags Last.fm sans valeur musicale pour le scoring mood/energy/valence.
    # Complété par _is_noise_tag() qui filtre aussi les tags décennie/année (80s, 1986…).
    _NOISE_TAGS = frozenset({
        # Personnel / collection
        'seen live', 'favorites', 'favourite', 'favourites', 'love', 'loved',
        'my favorite', 'favourite albums', 'favourite songs', 'my favourites',
        'wishlist', 'to buy', 'owned',
        # Qualité générique
        'good', 'best', 'awesome', 'cool', 'great', 'amazing', 'beautiful',
        'perfect', 'classic', 'all', 'under 2000',
        # Nationalité (non-genre)
        'american', 'british', 'english', 'german', 'swedish', 'norwegian',
        'japanese', 'australian', 'canadian', 'irish', 'scottish',
        'italian', 'spanish',
        # Artiste utilisé comme tag
        'manu chao', 'miles', 'the smiths', 'nirvana',
        # Bruit divers
        'various artists', 'unknown', 'albums i own', 'check', 'spotify',
    })
    import re as _re
    _NOISE_TAG_RE = _re.compile(r'^\d+s?$')  # 80s, 1986, 00s, 2000s…
    @staticmethod
    def _normalize_tag(name):
        """Lowercase, strip accents, hyphens→spaces, collapse whitespace."""
        import unicodedata as _ud
        n = name.lower().strip()
        n = _ud.normalize('NFKD', n)
        n = ''.join(c for c in n if not _ud.combining(c))
        n = n.replace('-', ' ')
        return ' '.join(n.split())

    def _is_noise_tag(self, name):
        n = self._normalize_tag(name)
        return n in self._NOISE_TAGS or bool(self._NOISE_TAG_RE.match(n))

    def _lastfm_get_top_tags(self, artist_name, max_tags=8, min_count=5):
        """Fetch top tags for an artist from Last.fm API.

        Returns a list of tag name strings (up to max_tags), or None on error.
        """
        import requests as req
        if not self._lastfm_api_key:
            return None
        try:
            resp = req.get(
                'https://ws.audioscrobbler.com/2.0/',
                params={
                    'method': 'artist.getTopTags',
                    'artist': artist_name,
                    'api_key': self._lastfm_api_key,
                    'autocorrect': 1,
                    'format': 'json',
                },
                timeout=8,
            )
            if resp.status_code != 200:
                return None
            data = resp.json()
            tags = (data.get('toptags') or {}).get('tag') or []
            if isinstance(tags, dict):
                tags = [tags]
            result = []
            for t in tags:
                name = (t.get('name') or '').strip().lower()
                count = int(t.get('count') or 0)
                if name and count >= min_count and not self._is_noise_tag(name):
                    result.append(name)
                if len(result) >= max_tags:
                    break
            return result
        except Exception as e:
            print(f"lastfm_get_top_tags({artist_name}): {e}")
            return None

    def _lastfm_get_track_mood(self, artist_name, track_name, album_name=None,
                               track_uri=None, album_id=None):
        """Return (mood, energy, valence) for a track via Last.fm tags.

        Fallback chain: track.getTopTags → album.getTopTags → artist genre cache → artist.getTopTags
        track_uri / album_id: when provided, DB cache (TrackGenre / AlbumGenre) is checked before
        calling the API, and results are persisted after a successful API call.
        Returns (None, None, None) if Last.fm key absent or no signal found.
        """
        if not self._lastfm_api_key:
            return None, None, None

        def _score_mood(tags_wc):
            # tags_wc: [(name, weight), ...] — weight = Last.fm count or 1 for equal weight
            # Uses self._tag_mood_map: {normalized_tag: mood_cat} loaded from DB
            scores = {'calm': 0, 'energetic': 0, 'dark': 0, 'happy': 0}
            for tag, weight in tags_wc:
                tn = self._normalize_tag(tag)
                cat = self._tag_mood_map.get(tn)
                if cat and cat in scores:
                    scores[cat] += weight
            best_cat = max(scores, key=scores.get)
            return best_cat if scores[best_cat] > 0 else None

        def _score_features(tags_wc):
            # tags_wc: [(name, weight), ...] — weighted average of (energy, valence)
            matches = [(e, v, w) for tag, w in tags_wc
                       for k, (e, v) in self._TAG_FEATURES.items()
                       if self._normalize_tag(tag) == k]
            if not matches:
                return None, None
            total_w = sum(w for _, _, w in matches)
            return (
                round(sum(e * w for e, _, w in matches) / total_w, 3),
                round(sum(v * w for _, v, w in matches) / total_w, 3),
            )

        def _finalize(mood, energy, valence):
            """Derive mood from quadrant when energy/valence are available; tag-mood as fallback only."""
            if energy is not None:
                # 4-quadrant Russell circumplex: mood = f(energy, valence)
                mood = util.mood_from_energy_valence(energy, valence)
            # else: no features found → keep tag-based mood as fallback
            return mood, energy, valence

        # --- Primary: track.getTopTags (DB cache first) ---
        if track_uri and self._db:
            cached = self._db.get_track_genres(track_uri)
            if cached:
                energy, valence = _score_features(cached)
                mood = None if energy is not None else _score_mood(cached)
                if energy is not None or mood:
                    return _finalize(mood, energy, valence)

        try:
            url = (
                f"https://ws.audioscrobbler.com/2.0/?method=track.getTopTags"
                f"&artist={requests.utils.quote(artist_name)}"
                f"&track={requests.utils.quote(track_name)}"
                f"&api_key={self._lastfm_api_key}&format=json"
            )
            resp = requests.get(url, timeout=5)
            data = resp.json()
            raw_tags = (data.get('toptags') or {}).get('tag') or []
            if isinstance(raw_tags, dict):
                raw_tags = [raw_tags]
            tags_wc = [(t['name'], int(t.get('count', 0)))
                       for t in raw_tags
                       if int(t.get('count', 0)) >= 2
                       and not self._is_noise_tag(t.get('name', ''))]
            if tags_wc:
                if track_uri and self._db:
                    self._db.save_track_genres(track_uri, tags_wc)
                energy, valence = _score_features(tags_wc)
                mood = None if energy is not None else _score_mood(tags_wc)
                if energy is not None or mood:
                    return _finalize(mood, energy, valence)
        except Exception:
            pass

        # --- Fallback 1: album.getTopTags (DB cache first) ---
        if album_id and self._db:
            cached = self._db.get_album_genres(album_id)
            if cached:
                energy, valence = _score_features(cached)
                mood = None if energy is not None else _score_mood(cached)
                if energy is not None or mood:
                    return _finalize(mood, energy, valence)

        if album_name:
            try:
                url = (
                    f"https://ws.audioscrobbler.com/2.0/?method=album.getTopTags"
                    f"&artist={requests.utils.quote(artist_name)}"
                    f"&album={requests.utils.quote(album_name)}"
                    f"&autocorrect=1&api_key={self._lastfm_api_key}&format=json"
                )
                resp = requests.get(url, timeout=5)
                data = resp.json()
                raw_tags = (data.get('toptags') or {}).get('tag') or []
                if isinstance(raw_tags, dict):
                    raw_tags = [raw_tags]
                tags_wc = [(t['name'], int(t.get('count', 0)))
                           for t in raw_tags
                           if int(t.get('count', 0)) >= 2
                           and not self._is_noise_tag(t.get('name', ''))]
                if tags_wc:
                    if album_id and self._db:
                        self._db.save_album_genres(album_id, tags_wc)
                    energy, valence = _score_features(tags_wc)
                    mood = None if energy is not None else _score_mood(tags_wc)
                    if energy is not None or mood:
                        return _finalize(mood, energy, valence)
            except Exception:
                pass

        # --- Fallback 2: artist genre cache DB (poids égaux) ---
        try:
            artist_id = self._resolve_artist_spotify_id(artist_name, allow_api=False)
            if artist_id and self._db:
                genres = self._db.get_artist_genres(artist_id)
                if genres:
                    genres_wc = [(g, 1) for g in genres]
                    energy, valence = _score_features(genres_wc)
                    mood = None if energy is not None else _score_mood(genres_wc)
                    if energy is not None or mood:
                        return _finalize(mood, energy, valence)
        except Exception:
            pass

        # --- Fallback 3: artist.getTopTags direct Last.fm (poids égaux) ---
        try:
            artist_tags = self._lastfm_get_top_tags(artist_name, min_count=5) or []
            if artist_tags:
                # Store in ArtistGenre for future cache hits, regardless of mood result
                try:
                    a_id = self._resolve_artist_spotify_id(artist_name, allow_api=False)
                    if a_id and self._db:
                        self._db.save_artist_genres(a_id, artist_tags)
                except Exception:
                    pass
                artist_wc = [(t, 1) for t in artist_tags]
                energy, valence = _score_features(artist_wc)
                mood = None if energy is not None else _score_mood(artist_wc)
                if energy is not None or mood:
                    return _finalize(mood, energy, valence)
        except Exception:
            pass

        return None, None, None
