"""Tags into energy, valence and mood: the tables, and the scoring."""

import time
from urllib.parse import quote, urlencode

import requests

import o2m_core.util as util
from o2m_core.audiofeatures import AudioFeatures
from o2m_core.opentags import OpenTags, Unavailable, wikidata_genres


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

    # ── Where tags come from ─────────────────────────────────────────────────
    # Last.fm with a key it accepts, else open data that needs none (opentags): Wikidata
    # for an artist, ListenBrainz for the rest.
    # Last.fm keeps its API for Pro accounts since 2026-12-01: a key that worked for
    # years answers "Pro Required", and it is asked again once a day.

    _LASTFM_RETRY = 86400
    _LASTFM_REFUSED = (10, 26, 33)   # invalid key, suspended key, Pro required

    @property
    def _open(self):
        source = self.__dict__.get('_open_tags')
        if source is None:
            source = self._open_tags = OpenTags()
        return source

    @property
    def _sound(self):
        source = self.__dict__.get('_audio_features')
        if source is None:
            source = self._audio_features = AudioFeatures()
        return source

    def learn_sound(self, uris):
        """Ask the sound of these tracks and store it as it comes. Returns (how many are
        known, how many got a mood); those a silent service left out stay to be asked."""
        known = given = 0
        try:
            for found, asked in self._sound.of(uris):
                given += self._db.save_sound(found, asked)
                known += len(found)
        except Unavailable as e:
            print(f"sound: {e}")
        return known, given

    def _lastfm_usable(self):
        return bool(self._lastfm_api_key) and \
            time.time() - self.__dict__.get('_lastfm_refused_at', 0) > self._LASTFM_RETRY

    def _lastfm_call(self, method, timeout=8, **params):
        """Last.fm's answer, a dict; {} when it does not know. None when it refuses the
        key, and `_lastfm_usable` says no from then on. Raises Unavailable when it does
        not answer: that is not "nothing known"."""
        query = urlencode({**params, 'api_key': self._lastfm_api_key, 'format': 'json'}, quote_via=quote)
        try:
            data = requests.get(f'https://ws.audioscrobbler.com/2.0/?method={method}&{query}',
                                timeout=timeout).json()
        except (requests.RequestException, ValueError) as e:
            raise Unavailable(f'Last.fm: {type(e).__name__}')
        error = data.get('error')
        if error in self._LASTFM_REFUSED:
            self._lastfm_refused_at = time.time()
            print(f"Last.fm refuses the key ({data.get('message')}): tags come from open data")
            return None
        if error and error != 6:   # 6: no such artist, album or track
            raise Unavailable(f"Last.fm: {data.get('message')}")
        return data

    def _tags_of(self, level, artist, track=None, album=None, artist_id=None):
        """[(tag, count)] of a 'track', an 'album' or an 'artist', noise left out."""
        if self._lastfm_usable():
            if level == 'album' and not album:
                return []
            what = {'artist': artist}
            if level != 'artist':
                what[level] = track if level == 'track' else album
            if level != 'track':
                what['autocorrect'] = 1
            data = self._lastfm_call(f'{level}.getTopTags', **what)
            if data is not None:
                rows = (data.get('toptags') or {}).get('tag') or []
                rows = [rows] if isinstance(rows, dict) else rows
                least = 5 if level == 'artist' else 2
                tags = [((t.get('name') or '').strip(), int(t.get('count') or 0)) for t in rows]
                return [(n, c) for n, c in tags if n and c >= least and not self._is_noise_tag(n)]
        if level == 'artist' and artist_id:
            try:
                genres = wikidata_genres([artist_id]).get(artist_id, [])
            except Unavailable:
                genres = []
            genres = [(g, 1) for g in genres if not self._is_noise_tag(g)]
            if genres:
                return genres
        return [(n, c) for n, c in self._open.tags(level, artist, track) if not self._is_noise_tag(n)]

    def _lastfm_accepts(self):
        """Whether Last.fm takes the key, by asking it: `_lastfm_usable` says yes until
        the first refusal, and a pass that trusted it left Wikidata out at every start."""
        if self._lastfm_usable():
            try:
                self._lastfm_call('artist.getTopTags', artist='Miles Davis')
            except Unavailable:
                return False
        return self._lastfm_usable()

    def _prime_tags(self, pairs):
        """Fetch the tags of [(artist, track)] together, when the source takes several."""
        if pairs and not self._lastfm_accepts():
            self._open.prime(pairs)

    def _artist_top_tags(self, artist_name, titles=(), max_tags=8):
        """The names of an artist's main tags. ListenBrainz finds an artist through a
        song of theirs, hence `titles`."""
        titles = list(titles) or [None]
        for title in titles[:1] if self._lastfm_usable() else titles:
            tags = self._tags_of('artist', artist_name, title)
            if tags:
                return [n.lower() for n, _count in tags[:max_tags]]
        return []

    def _score_mood(self, tags_wc):
        """The mood category most of the tags [(name, weight)] speak for, else None."""
        scores = {'calm': 0, 'energetic': 0, 'dark': 0, 'happy': 0}
        for tag, weight in tags_wc:
            cat = self._tag_mood_map.get(self._normalize_tag(tag))
            if cat in scores:
                scores[cat] += weight
        best = max(scores, key=scores.get)
        return best if scores[best] > 0 else None

    def _score_features(self, tags_wc):
        """(energy, valence): the weighted average of the tags that have one."""
        matches = [(*self._TAG_FEATURES[n], w) for n, w in
                   ((self._normalize_tag(tag), w) for tag, w in tags_wc) if n in self._TAG_FEATURES]
        total = sum(w for _, _, w in matches)
        if not total:
            return None, None
        return (round(sum(e * w for e, _, w in matches) / total, 3),
                round(sum(v * w for _, v, w in matches) / total, 3))

    def _get_track_mood(self, artist_name, track_name, album_name=None,
                        track_uri=None, album_id=None):
        """Return (mood, energy, valence) for a track, from its tags, else its album's,
        else its artist's. At each step the database first, then the source, whose
        answer is stored. (None, None, None) when nothing is known of it; raises
        Unavailable when that could not be established."""
        db = self._db
        artist_id = None
        if db:
            try:
                artist_id = self._resolve_artist_spotify_id(artist_name, allow_api=False)
            except Exception:
                pass
        steps = (
            ('track', track_uri, 'get_track_genres', 'save_track_genres'),
            ('album', album_id, 'get_album_genres', 'save_album_genres'),
            ('artist', artist_id, 'get_artist_genres', 'save_artist_genres'),
        )
        failed = None
        for level, key, read, write in steps:
            for cached in (True, False):
                try:
                    if cached:
                        tags = getattr(db, read)(key) if db and key else []
                    else:
                        tags = self._tags_of(level, artist_name, track_name, album_name, artist_id)
                except Unavailable as e:
                    failed = e
                    continue
                if level == 'artist':   # equal weights: the database keeps names alone
                    names = [t if isinstance(t, str) else t[0] for t in tags][:None if cached else 8]
                    tags = [(n, 1) for n in names]
                if not tags:
                    continue
                if not cached and db and key:
                    getattr(db, write)(key, names if level == 'artist' else tags)
                energy, valence = self._score_features(tags)
                if energy is not None:
                    # 4-quadrant Russell circumplex: mood = f(energy, valence)
                    return util.mood_from_energy_valence(energy, valence), energy, valence
                mood = self._score_mood(tags)
                if mood:
                    return mood, None, None
        if failed:
            raise failed
        return None, None, None
