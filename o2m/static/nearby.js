/* ══ Close to… — tracks proposed for a box, boxes proposed for a track ══════════
   The server compares (o2m_core/boxnear.py), the listener files: nothing enters a box
   by itself. Two places, the same three answers (POST /api/box_nearby):

   - a box's page: what is heard, filed nowhere, and close to it. One closed line with
     its count, absent when there is nothing to say;
   - a track's details: the boxes a `new` or `incoming` track is close to. A track that
     has its place is not asked about, so the row is absent.

   Add goes to the box's first playlist that is ours to write, named on the button; with
   several, a menu asks. No is for THIS box: the track stays everywhere else, which is what
   the struck heart is not.

   Loaded in <head> before mood.html's inline script, whose helpers (API, ICON, objEsc,
   setFeedback…) are read when called. One delegated handler: the modal's back and forward
   restore markup alone. */
const NEARBY = (() => {
  const $ = id => document.getElementById(id);
  let boxSeq = 0;

  /* The reasons, in words. */
  function why(w) {
    const out = [];
    if (w.artist) out.push('artist already there');
    if (w.tags && w.tags.length) out.push(w.tags.join(', '));
    if (w.sound) out.push('close in sound');
    return out.join(' · ');
  }
  const targetsAttr = t => objEsc(JSON.stringify(t || []));
  const place = (targets, box) => targets && targets.length ? targets[0].name : box;
  const attrs = (act, uid, uri) => `data-near="${act}" data-uid="${objEsc(uid)}" data-uri="${objEsc(uri)}"`;

  /* ── A box's page ── */
  function boxSection() { return '<div id="nb-box"></div>'; }

  async function loadBox(uid, open) {
    const host = $('nb-box');
    if (!host) return;
    const seq = ++boxSeq;
    let d = null;
    try { d = await fetch(API + '/box_nearby?uid=' + encodeURIComponent(uid)).then(r => r.json()); } catch (e) {}
    if (seq !== boxSeq || !host.isConnected) return;
    const items = (d && d.items) || [];
    if (!items.length) { host.innerHTML = ''; return; }
    const box = ($('obj-title') || {}).textContent || 'this box';
    host.innerHTML = `<details class="bxm nb"${open ? ' open' : ''}><summary>Close to this box · ${items.length}</summary>`
      + '<p class="nb-note">You play these, and they are still to be filed.</p>'
      + items.map(i => {
          const heard = `played ${i.why.plays} times`;
          return '<div class="nb-item">'
            + objRenderTracks([{ index: '', uri: i.uri, name: i.name, length: i.length,
                artists: i.artist ? [{ name: i.artist, uri: i.artist_uri }] : [] }], '', true)
            + `<div class="nb-acts"><span class="nb-why">${objEsc([why(i.why), heard].filter(Boolean).join(' · '))}</span>`
            + `<button type="button" class="bx-foot-btn" ${attrs('add', uid, i.uri)} data-targets="${targetsAttr(d.targets)}">`
            +   `${ICON.plus}<span>Add to ${objEsc(place(d.targets, box))}</span></button>`
            + `<button type="button" class="bx-foot-btn ghost" ${attrs('refuse', uid, i.uri)}>Not here</button></div></div>`;
        }).join('') + '</details>';
  }

  /* ── A track's details ── */
  async function track(p, uri, info) {
    const cell = p.el('nearby'), row = cell && cell.closest('[data-row]');
    if (!row) return;
    row.style.display = 'none';
    if (!uri || !info || !['new', 'incoming'].includes(info.option_type) || info.disliked
        || !/^(spotify:track:|file:)/.test(uri) || (typeof OFF !== 'undefined' && OFF.on)) return;
    let d = null;
    try { d = await fetch(API + '/track_nearby?uri=' + encodeURIComponent(uri)).then(r => r.json()); } catch (e) {}
    const items = (d && d.items) || [];
    if (!items.length || p.getUri() !== uri || !cell.isConnected) return;
    cell.classList.add('nb-chips');
    cell.innerHTML = items.map(i => {
      const reasons = why(i.why);
      return '<span class="nb-chip">'
        + `<button type="button" ${attrs('add', i.uid, uri)} data-targets="${targetsAttr(i.targets)}"`
        +   ` title="${objEsc('Add to ' + place(i.targets, i.name) + (reasons ? ' — ' + reasons : ''))}">`
        +   `${ICON.plus}<span>${objEsc(i.name)}</span></button>`
        + `<button type="button" class="nb-no" ${attrs('refuse', i.uid, uri)} title="${objEsc('Not for ' + i.name)}"`
        +   ` aria-label="${objEsc('Not for ' + i.name)}">${ICON.x}</button></span>`;
    }).join('');
    row.style.display = '';
  }

  /* ── The answers ── */
  async function answer(btn, act, playlist) {
    const { uid, uri } = btn.dataset, host = btn.closest('.nb-chip, .nb-acts');
    if (!host || host.classList.contains('busy')) return;
    host.classList.add('busy');
    let d = {}, ok = false;
    try {
      const r = await fetch(API + '/box_nearby', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ uid, uri, action: act, playlist_id: playlist || undefined }),
      });
      d = await r.json().catch(() => ({}));
      ok = r.ok && !!d.ok;
      if (!ok) setFeedback(r.status === 401 ? 'Editing not authorized' : String(d.error || 'Not saved').slice(0, 90));
    } catch (e) { setFeedback('Not saved'); }
    host.classList.remove('busy');
    if (!ok) return;
    if (act === 'restore') { host.innerHTML = host._before; return; }
    if (act === 'add') {
      setFeedback('Added to ' + d.where + (d.left_incoming ? ', out of Incoming' : ''));
      host.innerHTML = `<span class="nb-done">${ICON.check}Added to ${objEsc(d.where)}</span>`;
      // A track that has found its place is not proposed elsewhere.
      host.parentElement.querySelectorAll('.nb-chip').forEach(c => { if (c !== host) c.remove(); });
      refreshPlaylistEditors(uri);
    } else {
      host._before = host.innerHTML;
      host.innerHTML = `<span class="nb-done">Not proposed here again</span>`
        + `<button type="button" class="nb-undo" ${attrs('restore', uid, uri)}>Undo</button>`;
    }
    // Every proposal answered: what comes next takes the answers into account.
    const list = $('nb-box');
    if (list && list.contains(host) && !list.querySelector('[data-near="add"]')) setTimeout(() => {
      if (list.isConnected && !list.querySelector('[data-near="add"]')) loadBox(uid, true);
    }, 2500);
  }

  document.addEventListener('click', e => {
    const btn = e.target.closest && e.target.closest('[data-near]');
    if (!btn) return;
    e.preventDefault(); e.stopPropagation();
    if (!editUnlocked) { setFeedback('Enable editing first'); return; }
    const act = btn.dataset.near;
    let targets = [];
    try { targets = JSON.parse(btn.dataset.targets || '[]'); } catch (err) {}
    if (act === 'add' && targets.length > 1)
      openActionMenu(btn, targets.map(t => ({ label: 'Add to ' + t.name, icon: ICON.plus,
                                              action: () => answer(btn, 'add', t.id) })));
    else answer(btn, act);
  }, true);

  return { boxSection, loadBox, track };
})();
