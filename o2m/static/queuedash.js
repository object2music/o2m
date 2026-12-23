/* ══ The queue's dashboard — what is playing, and what a fill is doing ═════════
   Head of the Mood section, above the matrix. One dot per entry of the queue, in
   four readings that share the same dots: status, source, played before or not,
   and time. The four figures on top are the tabs; a tab sorts and colours the
   dots, the bar and the legend under them.

   While a fill runs, the empty places it was asked for show as rings and the
   legend gives way to the fill's own journal: which box, which ingredient, how
   many candidates it weighed, how many it kept. Every figure comes from the
   server (/api/fill_progress, o2m_core/fillprogress.py) — nothing is animated to
   look busy.

   Settings → Queue dashboard has a second form, "Rows of squares": the readings
   one under the other instead of behind tabs, each row being the WHOLE queue, so
   that widths compare from one row to the next. One square per entry, sorted by the
   row's own groups; the entry playing, or under the pointer, is marked in every row.
   Mood is the one row that is not the whole queue: it counts the music alone.
   Under Time a square is an equal slice of the minutes, not an entry. `stack` is the
   same rows joined, their legends together underneath. A legend never takes a second
   line (fitKeys): words shorten, then the smallest groups keep only colour and
   figure; pointing at one, or tapping it, says it in full on the line of words.
   `named` has no legend: the row's title stands before it and each figure under its own
   squares (placeKeys). `single` holds a section on ONE line: title, squares, and each
   figure written on its own squares; what does not fit is combined (paintSingle). In all, pointing at a group leaves its entries alone lit in
   EVERY row (markPick): what the new ones are, where they come from, how long they last.

   It asks only while it can be SEEN (IntersectionObserver): a phone shows one
   section at a time, and the Basic view has no Mood section at all.

   Colours: the categorical palette of queuedash.css, one slot per entity and
   never per rank, in the order it was checked for colour blindness — so statuses
   and slots are listed in that order. The rows have a scale of their own, one hue
   each (shades), or by `o2m-dash-colours` one hue for all (heat), or the theme's
   two inks (INK). `o2m-dash`, per device: 1 the dots, rows, stack,
   named, single, 0 hidden.

   Loaded in <head> like objgrid.js: nothing runs at load, the page's globals are
   read at call time. */

const QDASH = (() => {
  const KEY = 'o2m-dash', LENS_KEY = 'o2m-dash-lens';
  const COLOURS_KEY = 'o2m-dash-colours', COLOURS = ['hues', 'heat', 'ink'];
  const LENSES = ['status', 'source', 'known', 'time'];
  const OTHER = 'var(--qd-other)';
  const slot = (n) => `var(--qd-${n})`;
  const GROUPS = {
    status: [['library', 'Library', slot(1)], ['new', 'New', slot(2)], ['favorites', 'Favorites', slot(3)],
             ['incoming', 'Incoming', slot(4)], ['podcast', 'Podcast', slot(5)], ['info', 'News', slot(6)],
             ['radio', 'Radio', slot(7)], ['hidden', 'Hidden', 'var(--qd-hidden)'], ['trash', 'Trash', slot(8)],
             ['other', 'Other', OTHER]],
    origin: [['playlists', 'Playlists', slot(1)], ['albums', 'Albums & artists', slot(2)],
             ['favorites', 'Favorites', slot(3)], ['tags', 'Tags', slot(4)], ['spoken', 'Spoken', slot(5)],
             ['habits', 'Habits', slot(6)], ['radio', 'Radio', slot(7)], ['discovery', 'Discovery', slot(8)],
             ['other', 'Other', OTHER]],
    // The order of the Mood dial. The last is an absence, not a mood: music no one has
    // tagged yet. Voice and radio are not in this row at all.
    mood: [['dark', 'Intense', slot(7)], ['calm', 'Calm', slot(3)], ['happy', 'Happy', slot(4)],
           ['energetic', 'Energetic', slot(5)], ['none', 'No mood', 'var(--qd-none)']],
    // An ordered scale: one hue, the strongest step for what was never played.
    known: [['never', 'Never played', 'var(--qd-k1)'], ['old', 'Over 3 months ago', 'var(--qd-k2)'],
            ['mid', 'Last 3 months', 'var(--qd-k3)'], ['recent', 'Last 2 weeks', 'var(--qd-k4)']],
    time: [['music', 'Music', slot(1)], ['voice', 'Voice', slot(5)], ['radio', 'Radio', slot(7)]],
  };
  const VIEWS = ['1', 'rows', 'stack', 'named', 'single', '0'];
  const ROWS = [['status', 'Status'], ['origin', 'Type'], ['mood', 'Mood'], ['known', 'Played'], ['time', 'Time']];
  /* A row is ONE hue, from strong to faint in the order of its groups: the hue says
     which row, the shade which group. The three stops (--r1 to --r3) are in
     queuedash.css. The shades are spread over the groups PRESENT: with one fixed shade
     per group, a queue of library, new and favorites drew its three neighbours alike,
     the rest of the scale kept for six groups that were not there. */
  function shades(groups) {
    const g = groups.filter(x => x.key !== 'none');         // an absence stays grey
    g.forEach((x, i) => {
      const t = g.length === 1 ? .4 : g.length === 2 ? [.15, .8][i] : i / (g.length - 1);
      const [a, b, u] = t < .5 ? [1, 2, t * 2] : [2, 3, t * 2 - 1];
      x.color = `color-mix(in oklab, var(--r${b}) ${Math.round(100 * u)}%, var(--r${a}))`;
    });
    return groups;
  }
  /* The other palette, `ink`: the theme's accent and its ink, nothing else, and borders
     for the rest. It says one thing in every row: the ACCENT is what is new to you, grey
     what you know, an outline what is set aside or missing (Mood has no such sense: its
     accent is the bright, lively side). A group always looks the same, in the order
     that keeps neighbours apart. a = accent, g = ink, o = outline; queuedash.css. */
  const INK = {
    status: { library: 'g1', new: 'a1', favorites: 'g2', incoming: 'a2', podcast: 'g3', info: 'g4', radio: 'a3', hidden: 'o1', trash: 'o2' },
    origin: { playlists: 'g1', albums: 'g2', favorites: 'g3', tags: 'a2', spoken: 'g4', habits: 'o1', radio: 'a3', discovery: 'a1' },
    mood: { dark: 'g1', calm: 'g3', happy: 'a2', energetic: 'a1', none: 'o1' },
    known: { never: 'a1', old: 'a2', mid: 'g3', recent: 'g1' },
    time: { music: 'g2', voice: 'g4' },
  };
  const INKS = ['a1', 'a2', 'a3', 'g1', 'g2', 'g3', 'g4', 'o1', 'o2'];
  function dress(el, look) {
    for (const k of INKS) el.classList.toggle(k, k === look);
  }
  // Under the title "Played", short: a phone has to hold the four on a line or so.
  const SHORT = { albums: 'Albums', never: 'Never', old: '> 3 months', mid: '< 3 months', recent: '< 2 weeks' };
  // What a narrow legend says before it says nothing (fitKeys).
  const TINY = { library: 'Lib', favorites: 'Fav', incoming: 'Inc', podcast: 'Pod', playlists: 'Lists', albums: 'Alb',
                 spoken: 'Voice', habits: 'Hab', discovery: 'Disc', hidden: 'Hid', trash: 'Tr',
                 dark: 'Int', energetic: 'Ener', none: 'None', old: '> 3 m', mid: '< 3 m', recent: '< 2 w' };
  const MAX_SOURCES = 7;
  const POLL_MS = 700;

  const read = (k, d) => { try { return localStorage.getItem(k) ?? d; } catch (e) { return d; } };
  const state = {
    view: VIEWS.includes(read(KEY, '1')) ? read(KEY, '1') : '1',
    get on() { return this.view !== '0'; },
    lens: LENSES.includes(read(LENS_KEY, '')) ? read(LENS_KEY, '') : 'status',
    colours: COLOURS.includes(read(COLOURS_KEY, '')) ? read(COLOURS_KEY, '') : 'hues',
    items: [], index: null, fill: null, busy: false, visible: false,
    sourceSlot: new Map(),     // source name → palette slot, kept for the page's life
    hover: null, pick: null,   // an entry; a group, as { row, key }
  };
  let root = null, timer = null, statsBusy = false, statsAgain = false;
  const $ = (s) => root.querySelector(s);
  const esc = (s) => String(s ?? '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

  /* ── Reading an entry ──────────────────────────────────────────────────── */

  function groupOf(it, lens = state.lens) {
    if (lens === 'status' || lens === 'origin') return it[lens];
    if (lens === 'mood') return it.mood || 'none';
    if (lens === 'time') return it.kind;
    if (lens === 'known') return it.days == null ? 'never' : it.days > 90 ? 'old' : it.days > 14 ? 'mid' : 'recent';
    return it.source;
  }
  function sourceGroups() {
    const n = new Map();
    for (const it of state.items) n.set(it.source, (n.get(it.source) || 0) + 1);
    const ranked = [...n].sort((a, b) => b[1] - a[1]).map(x => x[0]);
    const shown = ranked.length > MAX_SOURCES + 1 ? ranked.slice(0, MAX_SOURCES) : ranked;
    const taken = new Set(shown.map(s => state.sourceSlot.get(s)).filter(Boolean));
    const out = shown.map(s => {
      let k = state.sourceSlot.get(s);
      if (!k) {
        k = [1, 2, 3, 4, 5, 6, 7, 8].find(i => !taken.has(i));
        if (k) { taken.add(k); state.sourceSlot.set(s, k); }
      }
      return [s, s, k ? slot(k) : OTHER, k || 9];
    }).sort((a, b) => a[3] - b[3]);        // slot order: the one checked side by side
    if (shown.length < ranked.length) out.push(['\0', `${ranked.length - shown.length} others`, OTHER]);
    return out;
  }
  /* The groups of the current reading, with their entries, empty ones left out. */
  function grouped(lens = state.lens, items = state.items) {
    const defs = lens === 'source' ? sourceGroups() : GROUPS[lens];
    const known = new Set(defs.map(d => d[0])), last = defs[defs.length - 1][0];
    const by = new Map(defs.map(d => [d[0], []]));
    for (const it of items) { const g = groupOf(it, lens); by.get(known.has(g) ? g : last).push(it); }
    return defs.map(([key, label, color]) => ({ key, label, color, items: by.get(key) })).filter(g => g.items.length);
  }
  const sumMs = (l) => l.reduce((n, it) => n + it.ms, 0);
  function dur(ms) {
    const m = Math.round(ms / 60000);
    return m < 60 ? `${m} min` : `${Math.floor(m / 60)} h ${String(m % 60).padStart(2, '0')}`;
  }
  const upcoming = () => state.index == null ? state.items : state.items.filter((_, i) => i >= state.index);

  /* ── DOM ───────────────────────────────────────────────────────────────── */

  function mount() {
    const host = document.getElementById('matrix-section');
    if (!host || root) return;
    root = document.createElement('section');
    root.id = 'queue-dash';
    root.setAttribute('aria-label', 'What the queue is made of');
    root.innerHTML = `
      <div class="qd-tabs" role="tablist">${[['status', 'New'], ['source', 'Sources'], ['known', 'Unplayed'], ['time', 'To come']].map(
        ([k, l]) => `<button type="button" role="tab" class="qd-tab" data-lens="${k}"><b>–</b><span>${l}</span></button>`).join('')}</div>
      <div class="qd-dots" aria-hidden="true"></div>
      <div class="qd-bar" aria-hidden="true"></div>
      <div class="qd-detail"></div>
      <div class="qd-rows">${ROWS.map(([k, l]) => `<div class="qd-row" data-row="${k}">
        <div class="qd-keys"><span class="qd-name">${l}</span></div><div class="qd-strip" aria-hidden="true"></div></div>`).join('')}</div>
      <div class="qd-line" aria-live="off"></div>`;
    host.parentNode.insertBefore(root, host);
    root.querySelector('.qd-tabs').addEventListener('click', (e) => {
      const b = e.target.closest('[data-lens]');
      if (!b) return;
      state.lens = b.dataset.lens;
      try { localStorage.setItem(LENS_KEY, state.lens); } catch (err) {}
      paint();
    });
    dots = grid($('.qd-dots'));
    root.querySelectorAll('.qd-row').forEach(el => { strips[el.dataset.row] = grid(el.querySelector('.qd-strip')); });
    for (const g of [dots, ...Object.values(strips)]) {
      g.box.addEventListener('pointermove', (e) => { if (e.pointerType === 'mouse') setHover(itemAt(g, e)); });
      g.box.addEventListener('pointerleave', () => setHover(null));
      g.box.addEventListener('click', (e) => {
        const it = itemAt(g, e);
        if (it && typeof openTrackDetailSheet === 'function') openTrackDetailSheet(it.uri, { name: it.name });
      });
    }
    const rows = $('.qd-rows'), keyAt = (e) => {
      const k = e.target.closest('.qd-key');
      return k && { row: k.closest('.qd-row').dataset.row, key: k.dataset.key };
    };
    let forget = null;
    rows.addEventListener('pointerover', (e) => { if (e.pointerType === 'mouse') setPick(keyAt(e)); });
    rows.addEventListener('pointerleave', (e) => { if (e.pointerType === 'mouse') setPick(null); });
    rows.addEventListener('click', (e) => {
      const pick = keyAt(e);
      if (!pick) return;
      setPick(pick);
      clearTimeout(forget);
      forget = setTimeout(() => setPick(null), 8000);
    });
    // A theme brings its own font, and with it other word widths.
    document.fonts?.addEventListener('loadingdone', () => {
      root.querySelectorAll('.qd-keys').forEach(k => { k._w = 0; });
      layout();
    });
    new IntersectionObserver((es) => {
      const v = es[es.length - 1].isIntersecting;
      if (v === state.visible) return;
      state.visible = v;
      if (v) { refresh(); poll(); }
    }).observe(root);
    new ResizeObserver(() => layout()).observe(root);
    document.addEventListener('visibilitychange', () => { if (!document.hidden) { refresh(); poll(); } });
    apply();
  }
  function apply() {
    if (!root) return;
    root.hidden = !state.on;
    root.classList.toggle('rows', inRows());
    root.classList.toggle('stack', state.view === 'stack');
    root.classList.toggle('named', state.view === 'named');
    root.classList.toggle('single', state.view === 'single');
    root.classList.toggle('ink', state.colours === 'ink');
    root.classList.toggle('heat', state.colours === 'heat');
  }
  function setView(v) {
    const was = state.view;
    state.view = VIEWS.includes(v) ? v : '1';
    // One line keys its squares by place, the other rows by entry: start clean between them.
    if (root && (was === 'single') !== (state.view === 'single'))
      for (const g of Object.values(strips)) { g.box.textContent = ''; g.els.clear(); g.order = []; g.parts = null; }
    try { localStorage.setItem(KEY, state.view); } catch (e) {}
    apply();
    paint();
  }

  function setColours(v) {
    state.colours = COLOURS.includes(v) ? v : 'hues';
    try { localStorage.setItem(COLOURS_KEY, state.colours); } catch (e) {}
    apply();
    paint();
  }

  /* ── Data ──────────────────────────────────────────────────────────────── */

  const live = () => root && state.on && state.visible && !document.hidden && !(typeof OFF !== 'undefined' && OFF.on);

  /* One request at a time: during a fill the tracklist moves faster than Mopidy
     answers, and the last state asked for is the only one worth having. */
  async function refresh() {
    if (!live()) return;
    if (statsBusy) { statsAgain = true; return; }
    statsBusy = true;
    try {
      const d = await fetch(API + '/queue_stats').then(r => r.json());
      if (d && Array.isArray(d.items)) { state.items = d.items; state.index = d.index; paint(); }
    } catch (e) {} finally {
      statsBusy = false;
      if (statsAgain) { statsAgain = false; setTimeout(refresh, 250); }
    }
  }
  /* The page's tracklist, as last drawn: asked again only when it moved. */
  let _sig = null;
  function note(sig) { if (sig !== _sig) { _sig = sig; refresh(); } }
  async function poll() {
    clearTimeout(timer);
    if (!live()) return;
    try {
      const f = await fetch(API + '/fill_progress').then(r => r.json());
      const grew = state.fill && f.id === state.fill.id && f.kept !== state.fill.kept;
      const ended = state.fill && state.fill.busy && !f.busy;
      state.fill = f;
      if (grew || ended) refresh();
      paint();
    } catch (e) {}
    clearTimeout(timer);
    // `busy` is the page's word (a gesture made here), the journal's the server's:
    // either one keeps the question alive, and neither keeps it alive for ever.
    if (state.busy || (state.fill && state.fill.busy)) timer = setTimeout(poll, POLL_MS);
  }
  function setBusy(on) {
    if (on === state.busy) return;
    state.busy = on;
    poll();
    if (!on) refresh();
  }

  /* ── Paint ─────────────────────────────────────────────────────────────── */

  const inRows = () => ['rows', 'stack', 'named', 'single'].includes(state.view);
  const filling = () => !!(state.fill && state.fill.busy);
  /* Places the running fill was asked for and has not filled yet. */
  const missing = () => filling() ? Math.max(0, Math.min(120, state.fill.target - state.fill.kept)) : 0;

  function paint() {
    if (!root || !state.on) return;
    root.classList.toggle('filling', filling());
    if (inRows()) { paintRows(); paintLine(); return; }
    const n = state.items.length, pct = (k) => n ? Math.round(100 * k / n) + '%' : '–';
    const news = state.items.filter(it => it.status === 'new').length;
    const never = state.items.filter(it => it.days == null).length;
    const fig = { status: pct(news), source: n ? new Set(state.items.map(it => it.source)).size : '–',
                  known: pct(never), time: n ? dur(sumMs(upcoming())) : '–' };
    root.querySelectorAll('.qd-tab').forEach(b => {
      const k = b.dataset.lens;
      b.classList.toggle('active', k === state.lens);
      b.setAttribute('aria-selected', k === state.lens);
      const v = b.firstElementChild;
      if (v.textContent !== String(fig[k])) v.textContent = fig[k];
    });
    const groups = grouped();
    paintDots(dots, groups);
    layoutDots();
    paintBar(groups);
    paintDetail(groups);
    paintLine();
  }

  /* A set of marks: its elements by key, and what sits at each place — entries,
     then rings. The dots are one; each row of squares is another. */
  const grid = (box) => ({ box, els: new Map(), order: [], cols: 1, lines: 1, cw: 0, ch: 0 });
  let dots = null;
  const strips = {};
  function paintDots(g_, groups) {
    const { box, els } = g_, seen = new Set(), order = g_.order = [];
    const curTlid = state.index != null ? state.items[state.index]?.tlid : null;
    const past = new Set(state.index != null ? state.items.slice(0, state.index).map(it => it.tlid) : []);
    for (const g of groups) for (const it of g.items) {
      let el = els.get(it.tlid);
      if (!el) {
        el = document.createElement('i');
        el.className = 'qd-dot entering';
        box.appendChild(el);
        els.set(it.tlid, el);
      }
      if (g.look) el.style.removeProperty('--c'); else el.style.setProperty('--c', g.color);
      dress(el, g.look);
      el.classList.toggle('past', past.has(it.tlid));
      el.classList.toggle('now', it.tlid === curTlid);
      el.classList.toggle('cut', it === g.items[0] && g !== groups[0]);
      seen.add(it.tlid);
      order.push({ el, it });
    }
    for (const [tlid, el] of els) if (!seen.has(tlid)) { el.remove(); els.delete(tlid); }
    const rings = [...box.querySelectorAll('.qd-ring')], want = missing();
    for (let i = 0; i < Math.max(rings.length, want); i++) {
      if (i >= want) { rings[i].remove(); continue; }
      const el = rings[i] || box.appendChild(Object.assign(document.createElement('i'), { className: 'qd-ring' }));
      order.push({ el, it: null });
    }
  }
  function settle(box) {
    const fresh = box.querySelectorAll('.entering');
    if (fresh.length) { box.offsetWidth; fresh.forEach(el => el.classList.remove('entering')); }
  }
  const layout = () => state.view === 'single' ? paintSingle() : inRows() ? layoutRows() : layoutDots();
  /* A grid laid out by transform, so a dot that changes place TRAVELS there. The
     cell shrinks as the queue grows: about four rows, never under 9px. */
  function layoutDots() {
    const { box, order } = dots, w = box.clientWidth, n = order.length;
    if (!w) return;
    const ui = parseFloat(getComputedStyle(box).getPropertyValue('--ui')) || 1;
    let cell = Math.max(9 * ui, Math.min(18 * ui, Math.sqrt(w * 66 * ui / Math.max(n, 1))));
    const cols = Math.max(1, Math.floor(w / cell));
    cell = Math.min(18 * ui, w / cols);
    Object.assign(dots, { cols, lines: Math.max(1, Math.ceil(n / cols)), cw: cell, ch: cell });
    box.style.height = dots.lines * cell + 'px';
    box.style.setProperty('--cell', cell + 'px');
    order.forEach(({ el }, i) => {
      el.style.transform = `translate(${(i % cols) * cell}px, ${Math.floor(i / cols) * cell}px)`;
    });
    settle(box);
  }
  function itemAt(g, e) {
    const r = g.box.getBoundingClientRect();
    const c = Math.floor((e.clientX - r.left) / g.cw), l = Math.floor((e.clientY - r.top) / g.ch);
    if (c < 0 || c >= g.cols || l < 0 || l >= g.lines) return null;
    return g.order[g === dots ? l * g.cols + c : c * g.lines + l]?.it || null;
  }

  /* ── The rows of squares ───────────────────────────────────────────────── */

  /* `n` equal slices shared between groups by their minutes: largest remainder,
     and a group that has any keeps one. */
  const slices = (groups, n) => shareOut(groups.map(g => ({ g, size: sumMs(g.items) })).filter(p => p.size > 0), n);
  function shareOut(parts, n) {
    const all = parts.reduce((s, p) => s + p.size, 0);
    for (const p of parts) { p.min ||= 1; p.exact = n * p.size / all; p.n = Math.max(p.min, Math.floor(p.exact)); }
    for (let left = n - parts.reduce((s, p) => s + p.n, 0); left && parts.length; left -= Math.sign(left)) {
      const by = (p) => p.exact - p.n;
      const pick = parts.filter(p => left > 0 || p.n > p.min).sort((a, b) => left > 0 ? by(b) - by(a) : by(a) - by(b))[0];
      if (!pick) break;
      pick.n += Math.sign(left);
    }
    return parts;
  }
  /* The groups of one row, coloured; null when the row has no place here. */
  function rowGroups(k) {
    const row = root.querySelector(`[data-row="${k}"]`);
    // A server older than this page does not say the type or the mood: no row, not a false one.
    row.hidden = (k === 'origin' || k === 'mood') && state.items.length > 0 && !(k in state.items[0]);
    const of = k === 'mood' ? state.items.filter(it => it.kind === 'music') : state.items;
    if (state.items.length && !of.length && !missing()) row.hidden = true;     // no music: no moods
    if (row.hidden) return null;
    // A radio has no minutes: Status and Type already count it.
    const groups = shades(grouped(k, of).filter(x => k !== 'time' || x.key !== 'radio'));
    if (state.colours === 'ink') groups.forEach(x => { x.look = INK[k][x.key] || 'g4'; });
    return { row, of, groups };
  }
  function paintRows() {
    if (state.view === 'single') { paintSingle(); return; }
    for (const [k, title] of ROWS) {
      const g = strips[k], { row, groups } = rowGroups(k) || {};
      if (!row) continue;
      const parts = k === 'time' ? slices(groups, state.items.length) : groups.map(x => ({ g: x, n: x.items.length }));
      if (k === 'time') paintSlices(g, parts); else paintDots(g, groups);
      g.parts = parts;
      const val = (x) => k === 'time' ? dur(sumMs(x.items)) : x.items.length;
      const size = (x) => k === 'time' ? sumMs(x.items) : x.items.length;
      const all = groups.reduce((s, x) => s + size(x), 0) || 1;
      const html = `<span class="qd-name">${title}</span>` + groups.map(x =>
        `<span class="qd-key" data-key="${x.key}" data-n="${size(x)}" data-word="${esc(SHORT[x.key] || x.label)}" data-tiny="${esc(TINY[x.key] || SHORT[x.key] || x.label)}" data-say="${esc(`${title}: ${x.label} · ${val(x)} · ${Math.round(100 * size(x) / all)}%${k !== 'time' && sumMs(x.items) ? ' · ' + dur(sumMs(x.items)) : ''}`)}"><i class="${x.look || ''}"${x.look ? '' : ` style="--c:${x.color}"`}></i><em>${esc(SHORT[x.key] || x.label)}</em><b>${val(x)}</b></span>`).join('');
      const keys = row.firstElementChild;
      if (keys._html !== html) { keys._html = html; keys._w = 0; keys.innerHTML = html; }
    }
    layoutRows();
    markHover();
    markPick();
  }
  function paintSlices(g, parts) {
    const flat = parts.flatMap(p => Array(p.n).fill(p.g)), rings = missing();
    const want = flat.length + rings, had = g.els.size;
    g.order = [];
    for (let i = 0; i < Math.max(want, had); i++) {
      let el = g.els.get(i);
      if (i >= want) { el.remove(); g.els.delete(i); continue; }
      if (!el) { el = g.box.appendChild(document.createElement('i')); g.els.set(i, el); }
      el.className = flat[i] ? 'qd-dot' + (i && flat[i] !== flat[i - 1] ? ' cut' : '') : 'qd-ring';
      if (flat[i]?.look) el.classList.add(flat[i].look);
      if (flat[i] && !flat[i].look) el.style.setProperty('--c', flat[i].color); else el.style.removeProperty('--c');
      g.order.push({ el, it: null });
    }
  }
  /* One line per legend, always. When the words do not fit, the largest groups get
     theirs first, Hidden and Trash (always few, and looked for) right after the top two: a short one each, then the full one where there is room left. */
  function fitKeys(keys) {
    const w = keys.clientWidth;
    const fit = w + getComputedStyle(keys).fontFamily;
    if (!w || keys._w === fit) return;
    keys._w = fit;
    const all = [...keys.querySelectorAll('.qd-key')].map(el => ({ el, em: el.querySelector('em') }));
    const over = () => keys.scrollWidth > w;
    all.forEach(k => { k.em.textContent = k.el.dataset.word; });
    if (!over()) return;
    all.forEach(k => { k.em.textContent = ''; });
    all.sort((a, b) => b.el.dataset.n - a.el.dataset.n);
    const wanted = all.slice(2).filter(k => /^(Hidden|Trash)$/.test(k.el.dataset.word));
    all.splice(2, all.length, ...wanted, ...all.slice(2).filter(k => !wanted.includes(k)));
    for (const form of ['tiny', 'word']) for (const k of all) {
      const was = k.em.textContent;
      if (form === 'word' && !was) continue;
      k.em.textContent = k.el.dataset[form];
      if (over()) k.em.textContent = was;
    }
  }
  /* `named`: each figure under the first of its squares, with the group's name while
     there is room before the next one. The largest groups get theirs first; a label may
     slide sideways to make room, and then carries its colour (.off). */
  function placeKeys(row, g) {
    const keys = row.firstElementChild, w = g.box.clientWidth, ui = parseFloat(getComputedStyle(row).getPropertyValue('--ui')) || 1;
    const els = [...keys.querySelectorAll('.qd-key')];
    if (!w || !els.length) return;
    let at = 0;
    const start = new Map(g.parts.map(p => { const x = Math.floor(at / g.lines) * g.cw; at += p.n; return [p.g.key, x]; }));
    const x = els.map(el => start.get(el.dataset.key) ?? w);
    const fit = [w, getComputedStyle(keys).fontFamily, ...x.map(Math.round)].join();
    if (keys._w === fit) return;
    keys._w = fit;
    const words = { none: () => '', tiny: el => el.dataset.tiny, word: el => el.dataset.word };
    const wide = {};
    for (const [form, of] of Object.entries(words)) {
      els.forEach(el => { el.style.marginLeft = 0; el.querySelector('em').textContent = of(el); });
      wide[form] = els.map(el => el.getBoundingClientRect().width);
    }
    const form = els.map(() => 'none'), gap = 11 * ui, slide = 46 * ui;
    const place = () => {
      const p = [];
      els.forEach((_, i) => { p[i] = i ? Math.max(x[i], p[i - 1] + wide[form[i - 1]][i - 1] + gap) : x[i]; });
      for (let i = els.length - 1, end = w; i >= 0; i--) { p[i] = Math.min(p[i], end - wide[form[i]][i]); end = p[i] - gap; }
      return p;
    };
    const good = p => p[0] >= -1 && p.every((v, i) => Math.abs(v - x[i]) <= slide);
    const rank = els.map((el, i) => i).sort((a, b) => els[b].dataset.n - els[a].dataset.n);
    for (const f of ['tiny', 'word']) for (const i of rank) {
      if (f === 'word' && form[i] === 'none') continue;
      const was = form[i];
      form[i] = f;
      if (!good(place())) form[i] = was;
    }
    let end = 0;
    place().forEach((p, i) => {
      const el = els[i];
      el.querySelector('em').textContent = words[form[i]](el);
      el.style.marginLeft = p - end + 'px';
      el.classList.toggle('off', Math.abs(p - x[i]) > 3 * ui);
      end = p + wide[form[i]][i];
    });
  }
  /* Every row spans the full width, whatever the queue holds, in SQUARES: one line of
     them while they are a fair size, else as many lines as it takes, within a row's
     height, filled column by column so that a group's width is still its share. Only
     a handful of entries make them wider than high. Mood, which has fewer than the
     others, takes the same height in lines of its own. The space between two squares
     and the radius of their corners follow their size. */
  function layoutRows() {
    const named = state.view === 'named', ui = parseFloat(getComputedStyle(root).getPropertyValue('--ui')) || 1;
    const w = strips.status.box.clientWidth;      // the one row never left out
    if (!w) return;
    if (!named) root.querySelectorAll('.qd-keys').forEach(k => {
      if (k._named) { k._named = false; k._w = 0; k.querySelectorAll('.qd-key').forEach(el => { el.style.marginLeft = ''; el.classList.remove('off'); }); }
      fitKeys(k);
    });
    const n = Math.max(...Object.values(strips).map(g => g.order.length), 1);
    const tall = Math.max(1, Math.floor(Math.sqrt(31 * ui * n / w)));      // squares, 31px a row at most
    // The titles take a fifth of a phone: there, slightly smaller squares keep one line.
    const lines = Math.min(tall, Math.max(1, Math.ceil((named && w < 320 * ui ? 7 : 9) * ui * n / w)));
    const cols = Math.ceil(n / lines), side = Math.min(w / cols, 22 * ui);
    const gap = Math.max(1, Math.min(3, Math.round(side * .11)));
    const height = Math.round(lines * Math.max(side, lines === 1 ? 8 * ui : 0));
    root.style.setProperty('--gap', gap + 'px');
    root.style.setProperty('--rad', Math.max(1, Math.min(4, side * .17)).toFixed(1) + 'px');
    root.style.setProperty('--edge', side > 11 ? '1.5px' : '1px');
    for (const [k, g] of Object.entries(strips)) {
      const m = g.order.length || 1;
      const own = k === 'mood' ? Math.max(1, Math.min(lines, Math.round(Math.sqrt(height * m / w)))) : lines;
      // The last column's space falls outside: the squares end where the row does.
      const across = k === 'mood' ? Math.ceil(m / own) : cols, cw = (w + gap) / across, ch = (height + gap) / own;
      Object.assign(g, { cols: across, lines: own, cw, ch });
      g.box.style.height = height + 'px';
      g.box.classList.toggle('one', own === 1);
      g.order.forEach(({ el }, i) => {
        const c = Math.floor(i / own), x = Math.round(c * cw), y = Math.round((i % own) * ch);
        el.style.width = Math.round((c + 1) * cw) - x + 'px';
        el.style.height = Math.round((i % own + 1) * ch) - y + 'px';
        el.style.transform = `translate(${x}px, ${y}px)`;
      });
      settle(g.box);
      const row = g.box.parentNode;
      if (named && !row.hidden && g.parts) {
        if (!row.firstElementChild._named) { row.firstElementChild._named = true; row.firstElementChild._w = 0; }
        placeKeys(row, g);
      }
    }
  }
  /* `single`: one line per section and nothing else — the title, the squares, and each
     figure written on the first squares of its group, joined to carry it. The squares keep
     their size, so what does not fit is COMBINED: a square stands for several entries, and
     the groups too small to hold their own figure share one outlined block at the end,
     whose content is said when it is pointed at. One such group alone is widened instead:
     there is nothing to combine it with. Hence widths are shares, to the nearest square. */
  const ruler = document.createElement('canvas').getContext('2d');
  function paintSingle() {
    const w = strips.status.box.clientWidth, css = getComputedStyle(strips.status.box.parentNode.firstElementChild);
    if (!w) return;
    const ui = parseFloat(css.getPropertyValue('--ui')) || 1, gap = 2, rings = missing(), pad = 7 * ui;
    const wide = (txt, weight) => { ruler.font = `${weight} ${css.fontSize} ${css.fontFamily}`; return ruler.measureText(txt).width; };
    const most = Math.max(1, Math.floor((w + gap) / (20 * ui)));
    const height = Math.round(Math.min((w + gap) / Math.min(most, state.items.length + rings || 1), 22 * ui)) - gap;
    root.style.setProperty('--gap', gap + 'px');
    root.style.setProperty('--rad', (3 * ui).toFixed(1) + 'px');
    root.style.setProperty('--edge', '1.5px');
    const playing = state.index != null ? state.items[state.index] : null;
    for (const [k, title] of ROWS) {
      const g = strips[k], { row, of, groups } = rowGroups(k) || {};
      if (!row) { g.parts = null; continue; }
      const size = (x) => k === 'time' ? sumMs(x.items) : x.items.length;
      const val = (x) => k === 'time' ? dur(size(x)) : String(size(x));
      const n = of.length + rings, cols = Math.min(most, Math.max(1, n)), cw = (w + gap) / cols;
      const ringCols = rings ? Math.min(cols, Math.max(1, Math.round(cols * rings / n))) : 0;
      const room = groups.length ? Math.max(1, cols - ringCols) : 0;
      const holds = (px) => Math.ceil((px + pad + gap) / cw);
      const all = groups.reduce((s, x) => s + size(x), 0) || 1;
      let parts = groups.filter(x => size(x) > 0).map(x => ({ g: x, size: size(x), min: holds(wide(val(x), 700)) }));
      const small = parts.filter(p => room * p.size / all < .6 * p.min);
      let mixed = small.length > 1 ? small : [];
      const block = () => {
        const x = { key: '+', look: 'mix', of: mixed.map(p => p.g), items: mixed.flatMap(p => p.g.items) };
        return { g: x, size: size(x), min: holds(wide(val(x), 700)) };
      };
      const kept = () => parts.filter(p => !mixed.includes(p));
      const need = () => kept().reduce((s, p) => s + p.min, mixed.length ? block().min : 0);
      while (kept().length && (mixed.length === 1 || (need() > room && parts.length > 1)))
        mixed = [...mixed, kept().sort((a, b) => a.size - b.size)[0]];
      if (mixed.length) { mixed = parts.filter(p => mixed.includes(p)); parts = [...kept(), block()]; }
      if (parts.length === 1) parts[0].min = 1;
      g.parts = shareOut(parts, room);

      const flat = g.parts.flatMap(p => Array.from({ length: p.n }, (_, j) => ({ p, j })));
      const at = (c) => Math.round(c * cw), want = flat.length + ringCols;
      g.order = [];
      for (let i = 0, had = g.els.size; i < Math.max(want, had); i++) {
        let el = g.els.get(i);
        if (i >= want) { el.remove(); g.els.delete(i); continue; }
        if (!el) { el = g.box.appendChild(document.createElement('i')); g.els.set(i, el); }
        const c = flat[i], x = c?.p.g, len = x?.items.length;
        el.className = c ? 'qd-dot ' + (x.look || '') : 'qd-ring';
        if (c && !x.look) el.style.setProperty('--c', x.color); else el.style.removeProperty('--c');
        if (c && k !== 'time' && playing) {
          const from = Math.floor(c.j * len / c.p.n), to = Math.max(from + 1, Math.floor((c.j + 1) * len / c.p.n));
          // A widened group has more squares than entries: mark the first only.
          el.classList.toggle('now', x.items.slice(from, to).includes(playing)
            && !(c.j && Math.floor((c.j - 1) * len / c.p.n) === from));
        }
        el.style.width = at(i + 1) - at(i) + 'px';
        el.style.height = height + gap + 'px';
        el.style.transform = `translate(${at(i)}px, 0)`;
        g.order.push({ el, it: null });
      }
      Object.assign(g, { cols, lines: 1, cw, ch: height + gap });
      g.box.style.height = height + 'px';
      g.box.classList.remove('one');

      const word = (x) => x.of ? x.of.map(o => TINY[o.key] || SHORT[o.key] || o.label).join('+') : SHORT[x.key] || x.label;
      const share = (x) => Math.round(100 * size(x) / all) + '%';
      const say = (x) => `${title}: ` + (x.of ? x.of.map(o => `${o.label} ${val(o)}`).join(' · ')
        : `${x.label} · ${val(x)} · ${share(x)}${k !== 'time' && sumMs(x.items) ? ' · ' + dur(sumMs(x.items)) : ''}`);
      let from = 0;
      const html = `<span class="qd-name">${title}</span>` + g.parts.map(({ g: x, n: m }) => {
        const left = at(from), px = at(from + m) - left;
        from += m;
        return `<span class="qd-key ${x.look || ''}${x.key === 'none' ? ' plain' : ''}" data-key="${esc(x.key)}" data-word="${esc(word(x))}" data-tiny="${esc(x.of ? 'more' : TINY[x.key] || '')}" data-say="${esc(say(x))}"`
          + ` style="left:${left}px;width:${px}px${x.look ? '' : `;--c:${x.color}`}"><i></i><b></b><em></em></span>`;
      }).join('');
      const keys = row.firstElementChild;
      if (keys._html !== html) { keys._html = html; keys._w = 0; keys.innerHTML = html; }
      g.write = (lit) => {
        let i = 0;
        const els = [...keys.querySelectorAll('.qd-key')];
        g.parts.forEach(({ g: x, n: m }, r) => {
          const some = lit ? { items: x.items.filter(it => lit.has(it.tlid)) } : x, on = !lit ? m : litOf(some, x, size, m);
          const num = on ? val(some) : '', el = els[r];
          let txt = '', cells = holds(wide(num, 700));
          if (on && cells > on && on < m) cells = 0;               // no room on what stays lit
          else if (on) for (const f of [el.dataset.word, el.dataset.tiny]) {
            const c = f ? holds(wide(num, 700) + 4 * ui + wide(f, 400)) : Infinity;
            if (c <= on) { txt = f; cells = c; break; }
          }
          cells = on ? Math.min(cells, on) : 0;
          el.children[1].textContent = cells ? num : '';
          el.children[2].textContent = cells ? txt : '';
          el.firstElementChild.style.width = cells ? at(i + cells) - at(i) - gap + 'px' : 0;
          for (let j = 0; j < m; j++, i++) {
            g.order[i].el.classList.toggle('under', j < cells);
            g.order[i].el.classList.toggle('dim', j >= on);
          }
        });
      };
    }
    markPick();
  }
  /* How many of a group's `n` squares stay lit for the entries `some` of it. */
  function litOf(some, x, size, n) {
    const v = size(some);
    return v ? Math.max(1, Math.round(n * v / size(x))) : 0;
  }
  /* The entries of the group pointed at stay lit in every row, the others fade. Under
     Time, where a square is no entry, each group lights its share of their minutes. On
     one line every row does so, and its figures count what is lit. */
  function markPick() {
    const p = state.pick, group = p && strips[p.row].parts?.find(x => x.g.key === p.key)?.g;
    const lit = group && new Set(group.items.map(it => it.tlid));
    root.querySelectorAll('.qd-key').forEach(el => el.classList.toggle('picked',
      !!group && el.dataset.key === p.key && el.closest('.qd-row').dataset.row === p.row));
    for (const [k, g] of Object.entries(strips)) {
      if (state.view === 'single') { if (g.parts) g.write(lit); continue; }
      if (k !== 'time') { g.order.forEach(({ el, it }) => el.classList.toggle('dim', !!lit && !!it && !lit.has(it.tlid))); continue; }
      let i = 0;
      for (const { g: x, n } of g.parts || []) {
        const on = !lit ? n : litOf({ items: x.items.filter(it => lit.has(it.tlid)) }, x, y => sumMs(y.items), n);
        for (let j = 0; j < n; j++) g.order[i++]?.el.classList.toggle('dim', j >= on);
      }
    }
  }
  /* The entry under the pointer, found in the other rows too. */
  function markHover() {
    root.querySelectorAll('.qd-strip .hot').forEach(el => el.classList.remove('hot'));
    if (state.hover) for (const [k, g] of Object.entries(strips)) if (k !== 'time') g.els.get(state.hover.tlid)?.classList.add('hot');
  }

  /* The bar measures entries, except under Time, where it measures minutes — a
     radio has none, so it is in the legend and not in the bar. */
  function paintBar(groups) {
    const bar = $('.qd-bar'), size = (g) => state.lens === 'time' ? sumMs(g.items) : g.items.length;
    const have = new Map([...bar.children].map(el => [el.dataset.k, el]));
    for (const g of groups) {
      const v = size(g), k = state.lens + ':' + g.key;
      if (!v) continue;
      let el = have.get(k);
      if (!el) { el = document.createElement('i'); el.dataset.k = k; el.style.flexGrow = 0; }
      have.delete(k);
      el.style.background = g.color;
      el.title = `${g.label} — ${state.lens === 'time' ? dur(v) : v}`;
      bar.appendChild(el);
      requestAnimationFrame(() => { el.style.flexGrow = v; });
    }
    have.forEach(el => el.remove());
  }

  /* The legend — it carries every figure in words, the dots and the bar being
     colour only — or, during a fill, the fill's steps. */
  function paintDetail(groups) {
    const el = $('.qd-detail');
    let html;
    if (filling()) {
      const f = state.fill, merged = [];
      for (const s of [...f.done, ...(f.step ? [f.step] : [])]) {
        if (s.source === 'Adding to the queue') continue;
        const live = s === f.step, m = merged.find(x => x.source === s.source && x.box === s.box);
        if (m) { m.got += s.got; m.target += s.target; m.live = m.live || live; } else merged.push({ ...s, live });
      }
      html = merged.slice(-8).map(s => `<span class="qd-key${s.live ? ' live' : ''}">`
        + `<em>${esc(s.source)}</em><b>${s.got}${s.target ? '/' + s.target : ''}</b></span>`).join('');
    } else {
      html = groups.map(g => `<span class="qd-key"><i style="background:${g.color}"></i><em>${esc(g.label)}</em>`
        + `<b>${state.lens === 'time' ? (g.key === 'radio' ? g.items.length : dur(sumMs(g.items))) : g.items.length}</b></span>`).join('');
    }
    if (el._html !== html) { el._html = html; el.innerHTML = html; }
  }

  /* One line of words: the entry under the pointer, else the fill's present
     step, else what the reading adds that the dots cannot show. */
  function paintLine() {
    const el = $('.qd-line');
    let txt = '';
    const it = state.hover, f = state.fill;
    const picked = state.pick && $(`[data-row="${state.pick.row}"] .qd-key[data-key="${state.pick.key}"]`);
    if (picked) {
      txt = picked.dataset.say;
    } else if (it) {
      const last = it.days == null ? 'never played' : it.days === 0 ? 'played today' : `played ${it.days} d ago`;
      const st = GROUPS.status.find(g => g[0] === it.status);
      txt = [it.name || it.uri, st && st[1], it.source, last].filter(Boolean).join(' · ');
    } else if (filling()) {
      const s = f.step;
      txt = [s ? [s.box, s.source].filter(Boolean).join(' › ') : 'Preparing',
             f.examined ? `${f.examined.toLocaleString('en')} weighed` : '',
             `${f.kept}${f.target ? '/' + f.target : ''} queued`].filter(Boolean).join(' · ');
    } else if (!state.items.length) {
      txt = 'The queue is empty';
    } else if (inRows()) {
      const per = state.view === 'single' && strips.status.cols ? state.items.length / strips.status.cols : 1;
      txt = `${state.items.length} in the queue · ${dur(sumMs(upcoming()))} to come`
        + (per > 1.2 ? ` · a square is about ${+per.toFixed(per < 3 ? 1 : 0)}` : '')
        + (f && f.examined ? ` · chosen from ${f.examined.toLocaleString('en')}` : '');
    } else if (state.lens === 'known') {
      const p = state.items.filter(x => x.pop != null);
      txt = p.length ? `Average popularity ${Math.round(100 * p.reduce((n, x) => n + x.pop, 0) / p.length)} / 100` : 'No scored music';
    } else if (state.lens === 'time') {
      const all = sumMs(state.items);
      txt = `${dur(all)} in all · ${dur(all - sumMs(upcoming()))} behind`;
    } else if (f && f.id && f.kept) {
      txt = `Last fill: ${f.kept} queued`
        + (f.examined ? ` out of ${f.examined.toLocaleString('en')} weighed` : '') + ` in ${Math.round(f.elapsed)} s`;
    } else {
      txt = `${state.items.length} in the queue`;
    }
    if (el.textContent !== txt) { el.textContent = txt; el.title = txt; }
  }
  function setPick(p) {
    if (p?.row === state.pick?.row && p?.key === state.pick?.key) return;
    state.pick = p;
    paintLine();
    markPick();
  }
  function setHover(it) { if (it !== state.hover) { state.hover = it; paintLine(); markHover(); } }

  return { mount, refresh, note, setBusy, setView, setColours,
           get view() { return state.view; }, get colours() { return state.colours; } };
})();
