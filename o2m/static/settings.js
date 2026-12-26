/* The Settings sheet: four sections behind tabs, one on screen at a time.
   It only presents choices. What each one does lives with the feature: the pictures, the
   mark, the themes and offline in mood.html, QDASH and OBJGRID in their own files.
   A choice is SHOWN wherever it has a look (stTile). Everything is kept on this device
   (localStorage); a block that acts on the server says so (its scope). */

const ST_SECTIONS = [
  ['look', 'Appearance', '<circle cx="12" cy="12" r="9"/><path d="M3 12h18"/><path d="M12 7a5 5 0 0 1 5 5"/>'],
  ['listen', 'Listening', '<path d="M3 18v-6a9 9 0 0 1 18 0v6"/><path d="M21 19a2 2 0 0 1-2 2h-1a2 2 0 0 1-2-2v-3a2 2 0 0 1 2-2h3zM3 19a2 2 0 0 0 2 2h1a2 2 0 0 0 2-2v-3a2 2 0 0 0-2-2H3z"/>'],
  ['store', 'Storage', '<line x1="22" y1="12" x2="2" y2="12"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/><line x1="6" y1="16" x2="6.01" y2="16"/><line x1="10" y1="16" x2="10.01" y2="16"/>'],
  ['care', 'Maintenance', '<path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94z"/>'],
];
const ST_THEMES = [['dark', 'Dark'], ['overprint', 'Overprint'], ['invert', 'Invert'],
                   ['creme', 'Bulletin'], ['bulletin2', 'Bulletin2'], ['mono', 'Mono']];
let stSection = 'look';

function openSettings() { renderSettings(); setSheet('settings', true); }

const stSvg = (inner, box = '0 0 24 24') => `<svg viewBox="${box}" fill="none" stroke="currentColor"
  stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${inner}</svg>`;

/* One block: its name, a sentence, who it is for, and its controls. */
const stBlock = (name, note, scope, controls) => `<section class="st-block">
  <header><h3 class="st-h">${name}</h3><p class="st-note">${note}</p>
    ${scope ? `<span class="st-scope">${scope}</span>` : ''}</header>
  <div class="st-ctl">${controls}</div></section>`;

/* A choice that shows what it gives. `set` names the setting, handled by ST_SET. */
const stTile = (set, val, on, label, art, sub = '') =>
  `<button type="button" class="st-tile${on ? ' on' : ''}" role="radio" aria-checked="${!!on}"
     data-set="${set}" data-val="${objEsc(val)}">
     ${art}<span class="st-tag">${objEsc(label)}</span>${sub ? `<span class="st-sub">${sub}</span>` : ''}</button>`;
const stTiles = (label, html, cls = '') => `<div class="st-tiles ${cls}" role="radiogroup" aria-label="${label}">${html}</div>`;

/* The theme's own tokens draw its miniature: data-theme works on any element. */
function stThemeArt(t) {
  const skin = t === 'bulletin2';
  return `<span class="st-art st-mini${skin ? ' st-mini--pic' : ''}" data-theme="${skin ? 'creme' : t}">
    <span class="st-mini-top"><i class="o2m-mark"></i><span><b></b><b></b></span></span>
    <span class="st-mini-bar"></span>
    <span class="st-mini-tiles"><i></i><i></i><i></i><i></i></span></span>`;
}

function stDashArt(view) {
  const px = [];
  const sq = (x, y, s, o, round) => px.push(`<rect x="${x}" y="${y}" width="${s}" height="${s}" rx="${round ? s / 2 : 1}" opacity="${o}"/>`);
  const shade = [1, 1, 1, 1, .55, .55, .55, .25, .25];
  if (view === '1') for (let i = 0; i < 27; i++) sq(6 + (i % 9) * 10, 10 + Math.floor(i / 9) * 11, 7, shade[Math.floor(i / 3)], true);
  if (view === 'rows' || view === 'stack') {
    const step = view === 'rows' ? 16 : 10, top = view === 'rows' ? 6 : 13;
    for (let r = 0; r < 3; r++) {
      if (view === 'rows') px.push(`<rect x="6" y="${top + r * step}" width="${26 - r * 5}" height="2" opacity=".5"/>`);
      for (let i = 0; i < 9; i++) sq(6 + i * 10, top + r * step + (view === 'rows' ? 4 : 0), 8, shade[Math.min(8, i + r)]);
    }
  }
  if (view === 'named') for (let r = 0; r < 3; r++) {
    const y = 6 + r * 16;
    px.push(`<rect x="6" y="${y + 2}" width="14" height="3"/>`);
    for (let i = 0; i < 7; i++) sq(26 + i * 10, y, 8, shade[Math.min(8, i + r)]);
    [0, 4 - r, 7 - r].forEach(i => i < 7 && px.push(`<rect x="${26 + i * 10}" y="${y + 10}" width="6" height="2" opacity=".5"/>`));
  }
  if (view === 'single') for (let r = 0; r < 3; r++) {
    const y = 9 + r * 14, wide = [28, 18, 38][r];
    px.push(`<rect x="6" y="${y + 3}" width="14" height="3"/><rect x="26" y="${y}" width="${wide}" height="8" rx="1"/>`);
    for (let i = wide / 10 + .2; i < 7; i++) sq(26 + i * 10, y, 8, shade[Math.min(8, Math.floor(i) + 2)]);
  }
  if (view === 'figures') ['74757', '71747', '51245'].forEach((g, n) => [...g].forEach((r, y) => {        // 62%
    for (let x = 0; x < 3; x++) if (r >> (2 - x) & 1) sq(20 + n * 22 + x * 6, 12 + y * 6, 5, n < 2 ? .9 : .5);
  }));
  if (view === '0') px.push('<path d="M34 41 66 13" fill="none" stroke="currentColor" stroke-width="2.5" opacity=".5"/>');
  return `<span class="st-art st-px"><svg viewBox="0 0 100 54" fill="currentColor" aria-hidden="true">${px.join('')}</svg></span>`;
}

/* The palettes are the dashboard's own, read off it: they change with the theme. */
function stPaletteArt(p) {
  const dash = document.getElementById('queue-dash');
  const v = k => dash ? getComputedStyle(dash).getPropertyValue(k).trim() : '';
  const three = p === 'hues' ? null : p === 'heat' ? [v('--h1'), v('--h2'), v('--h3')]
    : [v('--qd-a'), 'color-mix(in srgb, var(--text) 74%, transparent)', 'color-mix(in srgb, var(--text) 27%, transparent)'];
  return `<span class="st-art st-pal">${['status', 'origin', 'mood', 'known'].map(r =>
    `<span class="qd-row" data-row="${r}"${three ? ` style="--r1:${three[0]};--r2:${three[1]};--r3:${three[2]}"` : ''}>${
      [1, 1, 2, 2, 2, 3, 3].map(n => `<i style="background:var(--r${n})"></i>`).join('')}</span>`).join('')}</span>`;
}

/* What heads a mosaic: its own kind alone, or every kind that is on. */
function stHeadArt(all) {
  const on = all ? '<rect x="8" y="7" width="15" height="15"/><circle cx="35.5" cy="14.5" r="7.5"/><path d="M50 14.5 57.5 7 65 14.5 57.5 22z"/>'
                 : '<rect x="8" y="7" width="15" height="15"/>';
  return `<span class="st-art st-px"><svg viewBox="0 0 100 54" fill="currentColor" aria-hidden="true">
    <g class="st-hot">${on}</g><rect x="8" y="26.5" width="84" height="1" opacity=".4"/>
    <g opacity=".3">${[0, 1, 2, 3].map(i => `<rect x="${8 + i * 20}" y="32" width="15" height="15"/>`).join('')}</g></svg></span>`;
}

const ST_CURVES = {
  hybrid: '<path d="M8 44V14h40v30M52 44V32h40v12"/>',
  temp: '<path d="M8 10C24 38 50 43 92 44"/>',
  band: '<path d="M8 44c26 0 28-32 42-32s16 32 42 32"/>',
};
const stCurveArt = m => `<span class="st-art st-px"><svg viewBox="0 0 100 54" fill="none" stroke="currentColor"
  stroke-width="2.5" aria-hidden="true">${ST_CURVES[m]}</svg></span>`;

/* ── The sections ────────────────────────────────────────────────────────── */

function stLook() {
  const theme = document.documentElement.dataset.skin || document.documentElement.dataset.theme;
  const bulletin = document.documentElement.dataset.theme === 'creme';
  const custom = _lsGet(BASIC_BG_DATA), bg = basicBgChoice(), mark = markChoice();
  const view = typeof QDASH !== 'undefined' ? QDASH.view : '0';
  const colours = typeof QDASH !== 'undefined' ? QDASH.colours : '';
  const all = typeof OBJGRID !== 'undefined' && OBJGRID.showAll;
  const pretty = n => { const w = n.replace(/^wave-|\.jpg$/g, '').replace(/-/g, ' '); return w[0].toUpperCase() + w.slice(1); };
  const pic = url => `<span class="st-art st-pic" style="background-image:url('${url}')"></span>`;
  const disc = ([a, b]) => `<span class="st-disc" style="--ma:${a};--mb:${b}"></span>`;

  return stBlock('Theme', bulletin ? 'The colours and the type of the whole page.'
      : 'The colours and the type of the whole page. Bulletin and Bulletin2 also take a background picture.', '',
      stTiles('Theme', ST_THEMES.map(([k, l]) => stTile('theme', k, theme === k, l, stThemeArt(k))).join('')))

    + (bulletin ? stBlock('Background', theme === 'bulletin2'
        ? 'Behind the whole page, which takes its colours from it. Your own picture stays on this device.'
        : 'Behind the Basic view. Your own picture stays on this device.', '',
      stTiles('Background',
        stTile('bg', '', !bg, 'Random', `<span class="st-art st-pics">${BASIC_BGS.map(n =>
          `<i style="background-image:url('/static/basic-bg/${n}')"></i>`).join('')}</span>`)
        + BASIC_BGS.map(n => stTile('bg', '/static/basic-bg/' + n, bg === '/static/basic-bg/' + n, pretty(n), pic('/static/basic-bg/' + n))).join('')
        + (custom ? stTile('bg', 'custom', bg === 'custom', 'Yours', pic(custom)) : '')
        + `<label class="st-tile st-add"><span class="st-art">${ICON.plus}</span><span class="st-tag">${custom ? 'Replace yours' : 'Your picture'}</span>
             <input id="set-bg-file" type="file" accept="image/*" class="st-file"></label>`)
      + (custom ? '<div class="st-row"><button type="button" class="wc-btn" id="set-bg-clear">Remove my picture</button></div>' : '')) : '')

    + (theme === 'creme' ? stBlock('Logo', 'Follow takes the colours of the background.', '',
      stTiles('Logo', stTile('mark', '', !mark, 'Follow', disc(MARK_SWATCH[resolvedMark()]))
        + ['original', ...MARK_PALETTES].map(k => stTile('mark', k, mark === k, pretty(k), disc(MARK_SWATCH[k]))).join(''), 'st-discs')) : '')

    + stBlock('Queue dashboard', 'What the queue is made of, at the head of the Mood section, and what a fill is doing while it runs.', '',
      stTiles('Queue dashboard', [['1', 'Dots'], ['rows', 'Rows'], ['stack', 'Joined'], ['named', 'Titled'], ['single', 'One line'], ['figures', 'Figures'], ['0', 'Hidden']]
        .map(([k, l]) => stTile('dash', k, view === k, l, stDashArt(k))).join(''))
      + (['rows', 'stack', 'named', 'single', 'figures'].includes(view) ? `<h4 class="st-h4">Colours of the rows</h4>`
        + stTiles('Colours of the rows', [['hues', 'One each', ''], ['heat', 'One for all', ''],
            ['ink', 'Accent and grey', 'Accent: new to you. Grey: what you know.']]
          .map(([k, l, s]) => stTile('dashcol', k, colours === k, l, stPaletteArt(k), s)).join('')) : ''))

    + stBlock('Boxes column', 'What the head of each view shows as playing.', '',
      stTiles('Boxes column', stTile('ogall', '0', !all, 'Its own kind', stHeadArt(false))
        + stTile('ogall', '1', all, 'All that is on', stHeadArt(true))));
}

function stListen() {
  const mb = offQuotaMB(), used = offUsed(), n = Object.keys(offInv()).length;
  const full = Math.min(1, used / (mb * 1024 * 1024)), cells = 32;
  const lit = used ? Math.max(1, Math.round(full * cells)) : 0;
  return stBlock('Track selection', 'How tracks are drawn when a playlist, an album or an artist is played. Discovery sets how far each one goes.',
      'Everyone, until o2m restarts',
      stTiles('Track selection', [
        ['hybrid', 'Hybrid', 'Part favourites, part chance. The default.'],
        ['temp', 'Temperature', 'Favourites first, fading to chance.'],
        ['band', 'Band', 'Around one level of popularity.'],
      ].map(([k, l, s]) => stTile('pick', k, false, l, stCurveArt(k), s)).join('')))

    + stBlock('Offline downloads', 'The room this device keeps for playing without the server. Podcasts and news download at once; a Spotify track follows a few minutes later.',
      '',
      `<div class="st-quota" role="radiogroup" aria-label="Room for downloads">${[256, 512, 1024, 2048, 4096, 8192].map(v =>
        `<button type="button" role="radio" aria-checked="${mb === v}" class="${mb === v ? 'on' : ''}" data-set="quota" data-val="${v}">
           <b>${v >= 1024 ? v / 1024 : v}</b><span>${v >= 1024 ? 'GB' : 'MB'}</span></button>`).join('')}</div>
       <div class="st-meter" aria-hidden="true">${Array.from({ length: cells }, (_, i) => `<i${i < lit ? ' class="on"' : ''}></i>`).join('')}</div>
       <p class="st-fact" id="off-usage">${offSizeText(used)} used · ${n} item${n === 1 ? '' : 's'}</p>
       <div class="st-row"><button type="button" class="wc-btn" id="off-dl-now">Download the tracklist</button>
         <button type="button" class="wc-btn" id="off-clear">Clear downloads</button></div>`)

    + stBlock('Box subscriptions', 'Boxes kept ready on this device, chosen from a box’s page. They share 75% of the room above and fill over Wi-Fi while this page is open.',
      '',
      `<div class="o2m-seg" role="radiogroup" aria-label="Box subscriptions">${[['0', 'Off'], ['1', 'On']].map(([v, l]) => {
        const on = offSubsOn() === (v === '1');
        return `<button type="button" role="radio" aria-checked="${on}" class="${on ? 'is-active' : ''}" data-set="subs" data-val="${v}">${l}</button>`;
      }).join('')}</div>
       <div class="set-store" id="off-subs-list"></div>
       <div class="st-row"${offSubsActive() ? '' : ' hidden'}><button type="button" class="wc-btn" id="off-subs-now">Refresh now</button></div>`);
}

function stStore() {
  return stBlock('On this device', 'The browser decides where its files go. It can be asked not to drop them when the disk fills up.', '',
      `<p class="st-fact" id="off-store-device">…</p>
       <div class="st-row"><button type="button" class="wc-btn" id="off-persist">Keep when storage runs low</button></div>`)
    + stBlock('Copy to a folder', offDirSupported()
        ? 'Each download is also written as a plain audio file in a folder of this computer. Clearing the downloads removes the copies too, except your favourite episodes.'
        : objEsc(offDirWhyNot()) + ' The downloads stay playable offline either way.', '',
      offDirSupported() ? `<p class="st-fact" id="off-dir-state">…</p><div class="st-row">
         <button type="button" class="wc-btn" id="off-dir-pick">Choose a folder</button>
         <button type="button" class="wc-btn" id="off-dir-reconnect" hidden>Reconnect the folder</button>
         <button type="button" class="wc-btn" id="off-dir-stop" hidden>Stop copying</button></div>`
        : '<p class="st-fact">Not available here</p>')
    + stBlock('Offline listening', 'What you played offline, sent to the server when it is back.', '',
      `<p class="st-fact" id="off-store-stats">…</p>
       <details class="set-details"><summary>See the list</summary><div class="set-store-v" id="off-stats-list"></div></details>`)
    + stBlock('On the server', 'Files the server has downloaded, shared by every device.', 'Everyone',
      '<p class="st-fact" id="off-store-server">…</p>');
}

function stCare() {
  return stBlock('Statistics and tags', 'What has been played, and what each tag says of a mood.', '',
      '<div class="st-row"><a class="wc-btn" href="/stats">Stats</a><a class="wc-btn" href="/tag_features">Tags</a></div>')
    + stBlock('Moods and genres', 'Looked up in the background by themselves. These start a pass now.', 'Everyone',
      `<div class="st-row"><button type="button" class="wc-btn" id="set-warm-moods">Find moods</button>
         <button type="button" class="wc-btn" id="set-warm-genres">Find genres</button>
         <button type="button" class="wc-btn" id="set-warm-retry">Retry tracks without a mood</button></div>`)
    + stBlock('Listening history', 'Removes today’s plays from the statistics, for good. Editing has to be unlocked.', 'Everyone',
      '<div class="st-row"><button type="button" class="wc-btn" id="set-clear-today">Clear today’s history</button></div>');
}

/* ── Render ──────────────────────────────────────────────────────────────── */

function renderSettings() {
  const sheet = document.getElementById('settings'), body = sheet?.querySelector('.wc-body');
  if (!body) return;
  // A choice redraws the section: the reader keeps the place and the keyboard its button.
  const top = sheet.scrollTop, had = document.activeElement?.closest?.('#settings [data-set], #settings [data-st]');
  const key = had && (had.dataset.st ? `[data-st="${had.dataset.st}"]`
                                     : `[data-set="${had.dataset.set}"][data-val="${CSS.escape(had.dataset.val)}"]`);
  const sections = { look: stLook, listen: stListen, store: stStore, care: stCare };
  body.innerHTML = `<div class="st-top">${sheetHead('Settings').replace('<button', '<span class="st-lead">On this device, unless marked Everyone</span><button')}
      <div class="st-tabs" role="tablist">${ST_SECTIONS.map(([k, l, ico]) =>
        `<button type="button" role="tab" id="st-tab-${k}" aria-controls="st-panel" aria-selected="${k === stSection}"
           class="${k === stSection ? 'on' : ''}" data-st="${k}">${stSvg(ico)}<span>${l}</span></button>`).join('')}</div></div>
    <div id="st-panel" role="tabpanel" aria-labelledby="st-tab-${stSection}">${sections[stSection]()}</div>`;
  sheet.scrollTop = top;
  if (key) body.querySelector(key)?.focus({ preventScroll: true });
  wireSettings(body);
}

const ST_SET = {
  theme: v => applyTheme(v),
  bg: v => { try { localStorage.setItem(BASIC_BG_KEY, v); } catch (e) {} initBasicBackground(); },
  mark: v => { try { localStorage.setItem(MARK_KEY, v); } catch (e) {} applyMark(); },
  dash: v => QDASH.setView(v),
  dashcol: v => QDASH.setColours(v),
  ogall: v => OBJGRID.setShowAll(v === '1'),
  quota: v => {
    try { localStorage.setItem(OFF_QUOTA_KEY, String(parseInt(v, 10) || OFF_DEFAULT_QUOTA_MB)); } catch (e) {}
    offSubsAsk(); offPaintToggle();
  },
  subs: v => offSubsEnable(v === '1'),
};

function wireSettings(body) {
  const on = (id, fn) => body.querySelector('#' + id)?.addEventListener('click', fn);
  body.querySelectorAll('[data-st]').forEach(b => b.addEventListener('click', () => {
    stSection = b.dataset.st;
    document.getElementById('settings').scrollTop = 0;
    renderSettings();
  }));
  body.querySelectorAll('[data-set]').forEach(b => b.addEventListener('click', async () => {
    if (b.dataset.set === 'pick') { await setPickMode(b.dataset.val); initPickMode(); return; }
    ST_SET[b.dataset.set](b.dataset.val);
    renderSettings();
  }));

  body.querySelector('#set-bg-file')?.addEventListener('change', e => {
    _setBgUpload(e.target.files && e.target.files[0]);
    e.target.value = '';   // so re-picking the same file fires change again
  });
  on('set-bg-clear', () => {
    try { localStorage.removeItem(BASIC_BG_DATA); localStorage.setItem(BASIC_BG_KEY, ''); } catch (e) {}
    initBasicBackground(); renderSettings(); setFeedback('Background reset');
  });

  on('off-dl-now', () => offSync((matrixTlItems || []).slice(), { retry: true }).then(renderSettings));
  on('off-clear', async () => { await offClearAll(); setFeedback('Offline downloads cleared'); renderSettings(); });
  on('off-subs-now', () => offSubsAsk());
  on('off-persist', async () => {
    // Asked, never forced: Chrome grants it on engagement, Firefox prompts. Say what happened.
    try {
      if (await navigator.storage.persisted()) { setFeedback('Already kept under pressure'); return; }
      const ok = await navigator.storage.persist();
      setFeedback(ok ? 'The browser will keep these downloads'
                     : 'The browser declined — it may evict them if storage runs low');
    } catch (e) { setFeedback('This browser cannot pin storage'); }
    offFillStorage();
  });
  wireSettingsFolder(body, on);

  on('set-warm-moods', () => triggerWarmup('moods'));
  on('set-warm-genres', () => triggerWarmup('genres'));
  on('set-warm-retry', () => triggerWarmup('retry_sentinels'));
  on('set-clear-today', () => clearTodayHistory());

  if (stSection === 'listen') { offSubsPaintList(); initPickMode(); }
  if (stSection === 'store') offFillStorage();
}

function wireSettingsFolder(body, on) {
  const state = body.querySelector('#off-dir-state');
  if (!state) return;
  const paint = async () => {
    const h = await offDirHandle(), ds = await offDirState();
    state.textContent = !h ? 'No folder' : ds === 'granted' ? 'Copying to “' + h.name + '”'
                      : '“' + h.name + '” — access lapsed, reconnect it';
    body.querySelector('#off-dir-pick').textContent = h ? 'Change folder' : 'Choose a folder';
    body.querySelector('#off-dir-reconnect').hidden = !h || ds === 'granted';
    body.querySelector('#off-dir-stop').hidden = !h;
  };
  paint();
  on('off-dir-pick', async () => {
    let h;
    try { h = await window.showDirectoryPicker({ id: 'o2m-offline', mode: 'readwrite', startIn: 'music' }); }
    catch (e) { return; }   // cancelled
    await offDirSet(h); paint();
    const n = Object.keys(offInv()).length;
    if (n) setFeedback('Copying ' + n + ' file' + (n === 1 ? '' : 's') + ' to “' + h.name + '”…');
    const done = await offDirCopyAll();
    setFeedback(done + ' file' + (done === 1 ? '' : 's') + ' in “' + h.name + '”');
  });
  on('off-dir-reconnect', async () => {
    const h = await offDirHandle();
    try { if (h && (await h.requestPermission({ mode: 'readwrite' })) === 'granted') setFeedback('Folder reconnected'); }
    catch (e) {}
    paint();
  });
  on('off-dir-stop', async () => { await offDirSet(null); paint(); setFeedback('No longer copying to a folder'); });
}
