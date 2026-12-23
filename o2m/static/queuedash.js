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

   It asks only while it can be SEEN (IntersectionObserver): a phone shows one
   section at a time, and the Basic view has no Mood section at all.

   Colours: the categorical palette of queuedash.css, one slot per entity and
   never per rank, in the order it was checked for colour blindness — so statuses
   and slots are listed in that order. Settings → Queue dashboard turns it off
   (`o2m-dash`, per device).

   Loaded in <head> like objgrid.js: nothing runs at load, the page's globals are
   read at call time. */

const QDASH = (() => {
  const KEY = 'o2m-dash', LENS_KEY = 'o2m-dash-lens';
  const LENSES = ['status', 'source', 'known', 'time'];
  const OTHER = 'var(--qd-other)';
  const slot = (n) => `var(--qd-${n})`;
  const GROUPS = {
    status: [['library', 'Library', slot(1)], ['new', 'New', slot(2)], ['favorites', 'Favorites', slot(3)],
             ['incoming', 'Incoming', slot(4)], ['podcast', 'Podcast', slot(5)], ['info', 'News', slot(6)],
             ['radio', 'Radio', slot(7)], ['other', 'Other', OTHER]],
    // An ordered scale: one hue, the strongest step for what was never played.
    known: [['never', 'Never played', 'var(--qd-k1)'], ['old', 'Over 3 months ago', 'var(--qd-k2)'],
            ['mid', 'Last 3 months', 'var(--qd-k3)'], ['recent', 'Last 2 weeks', 'var(--qd-k4)']],
    time: [['music', 'Music', slot(1)], ['voice', 'Voice', slot(5)], ['radio', 'Radio', slot(7)]],
  };
  const MAX_SOURCES = 7;
  const POLL_MS = 700;

  const read = (k, d) => { try { return localStorage.getItem(k) ?? d; } catch (e) { return d; } };
  const state = {
    on: read(KEY, '1') !== '0',
    lens: LENSES.includes(read(LENS_KEY, '')) ? read(LENS_KEY, '') : 'status',
    items: [], index: null, fill: null, busy: false, visible: false,
    sourceSlot: new Map(),     // source name → palette slot, kept for the page's life
    dots: new Map(),           // tlid → element
    hover: null,
  };
  let root = null, timer = null, statsBusy = false, statsAgain = false;
  const $ = (s) => root.querySelector(s);
  const esc = (s) => String(s ?? '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

  /* ── Reading an entry ──────────────────────────────────────────────────── */

  function groupOf(it, lens = state.lens) {
    if (lens === 'status') return it.status;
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
  function grouped() {
    const defs = state.lens === 'source' ? sourceGroups() : GROUPS[state.lens];
    const known = new Set(defs.map(d => d[0])), last = defs[defs.length - 1][0];
    const by = new Map(defs.map(d => [d[0], []]));
    for (const it of state.items) { const g = groupOf(it); by.get(known.has(g) ? g : last).push(it); }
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
      <div class="qd-line" aria-live="off"></div>`;
    host.parentNode.insertBefore(root, host);
    root.querySelector('.qd-tabs').addEventListener('click', (e) => {
      const b = e.target.closest('[data-lens]');
      if (!b) return;
      state.lens = b.dataset.lens;
      try { localStorage.setItem(LENS_KEY, state.lens); } catch (err) {}
      paint();
    });
    const dots = $('.qd-dots');
    dots.addEventListener('pointermove', (e) => { if (e.pointerType === 'mouse') setHover(itemAt(e)); });
    dots.addEventListener('pointerleave', () => setHover(null));
    dots.addEventListener('click', (e) => {
      const it = itemAt(e);
      if (it && typeof openTrackDetailSheet === 'function') openTrackDetailSheet(it.uri, { name: it.name });
    });
    new IntersectionObserver((es) => {
      const v = es[es.length - 1].isIntersecting;
      if (v === state.visible) return;
      state.visible = v;
      if (v) { refresh(); poll(); }
    }).observe(root);
    new ResizeObserver(() => layout()).observe(dots);
    document.addEventListener('visibilitychange', () => { if (!document.hidden) { refresh(); poll(); } });
    apply();
  }
  function apply() { if (root) root.hidden = !state.on; }
  function setOn(on) {
    state.on = !!on;
    try { localStorage.setItem(KEY, on ? '1' : '0'); } catch (e) {}
    apply();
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

  const filling = () => !!(state.fill && state.fill.busy);
  /* Places the running fill was asked for and has not filled yet. */
  const missing = () => filling() ? Math.max(0, Math.min(120, state.fill.target - state.fill.kept)) : 0;

  function paint() {
    if (!root || !state.on) return;
    root.classList.toggle('filling', filling());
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
    paintDots(groups);
    paintBar(groups);
    paintDetail(groups);
    paintLine();
  }

  let _order = [];           // what sits at each place of the grid: entries, then rings
  function paintDots(groups) {
    const box = $('.qd-dots'), seen = new Set();
    _order = [];
    const curTlid = state.index != null ? state.items[state.index]?.tlid : null;
    const past = new Set(state.index != null ? state.items.slice(0, state.index).map(it => it.tlid) : []);
    for (const g of groups) for (const it of g.items) {
      let el = state.dots.get(it.tlid);
      if (!el) {
        el = document.createElement('i');
        el.className = 'qd-dot entering';
        box.appendChild(el);
        state.dots.set(it.tlid, el);
      }
      el.style.setProperty('--c', g.color);
      el.classList.toggle('past', past.has(it.tlid));
      el.classList.toggle('now', it.tlid === curTlid);
      seen.add(it.tlid);
      _order.push({ el, it });
    }
    for (const [tlid, el] of state.dots) if (!seen.has(tlid)) { el.remove(); state.dots.delete(tlid); }
    const rings = [...box.querySelectorAll('.qd-ring')], want = missing();
    for (let i = 0; i < Math.max(rings.length, want); i++) {
      if (i >= want) { rings[i].remove(); continue; }
      const el = rings[i] || box.appendChild(Object.assign(document.createElement('i'), { className: 'qd-ring' }));
      _order.push({ el, it: null });
    }
    layout();
  }
  /* A grid laid out by transform, so a dot that changes place TRAVELS there. The
     cell shrinks as the queue grows: about four rows, never under 9px. */
  let _cell = 0, _cols = 1;
  function layout() {
    if (!root) return;
    const box = $('.qd-dots'), w = box.clientWidth, n = _order.length;
    if (!w) return;
    const ui = parseFloat(getComputedStyle(box).getPropertyValue('--ui')) || 1;
    _cell = Math.max(9 * ui, Math.min(18 * ui, Math.sqrt(w * 66 * ui / Math.max(n, 1))));
    _cols = Math.max(1, Math.floor(w / _cell));
    _cell = Math.min(18 * ui, w / _cols);
    box.style.height = Math.max(1, Math.ceil(n / _cols)) * _cell + 'px';
    box.style.setProperty('--cell', _cell + 'px');
    _order.forEach(({ el }, i) => {
      el.style.transform = `translate(${(i % _cols) * _cell}px, ${Math.floor(i / _cols) * _cell}px)`;
    });
    const fresh = box.querySelectorAll('.entering');
    if (fresh.length) { box.offsetWidth; fresh.forEach(el => el.classList.remove('entering')); }
  }
  function itemAt(e) {
    const r = $('.qd-dots').getBoundingClientRect();
    const c = Math.floor((e.clientX - r.left) / _cell), l = Math.floor((e.clientY - r.top) / _cell);
    return c < 0 || c >= _cols ? null : _order[l * _cols + c]?.it || null;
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
    if (it) {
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
  function setHover(it) { if (it !== state.hover) { state.hover = it; paintLine(); } }

  return { mount, refresh, note, setBusy, setOn, get on() { return state.on; } };
})();
