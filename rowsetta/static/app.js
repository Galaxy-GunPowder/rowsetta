/* Rowsetta viewer front end — vanilla JS, no framework.
 *
 * The server (viewer.py) hands us JSON; this file turns it into the page. Filters, tiles and
 * charts are all built from the columns the table has: there is no per-dataset special case.
 */
'use strict';

// ── tiny helpers ─────────────────────────────────────────────────────────────
const $ = (sel, root = document) => root.querySelector(sel);

//: SVG elements only exist in their own namespace. `document.createElement('svg')` returns an
//: HTMLUnknownElement that the browser parses, styles and reports a size for, but never paints —
//: so every chart in this file rendered as an invisible 21px sliver with its legend intact beside
//: it, which reads as "the chart is missing" rather than "the chart is the wrong kind of element".
//: These are the tags the chart builders below use; anything else stays an HTML element.
const SVG_NS = 'http://www.w3.org/2000/svg';
const SVG_TAGS = new Set(['svg', 'g', 'rect', 'circle', 'ellipse', 'line', 'path', 'polyline',
                          'polygon', 'text', 'tspan', 'defs', 'title']);
const el = (tag, attrs = {}, ...kids) => {
  const isSvg = SVG_TAGS.has(tag);
  const n = isSvg ? document.createElementNS(SVG_NS, tag) : document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    // `className` on an SVG element is a read-only SVGAnimatedString — assigning to it silently
    // does nothing, so `class` has to go through setAttribute there.
    if (k === 'class') { if (isSvg) n.setAttribute('class', v); else n.className = v; }
    else if (k === 'html') n.innerHTML = v;
    else if (k.startsWith('on') && typeof v === 'function') n.addEventListener(k.slice(2), v);
    else if (v !== null && v !== undefined && v !== false) n.setAttribute(k, v);
  }
  for (const kid of kids.flat()) {
    if (kid == null || kid === false) continue;
    n.appendChild(typeof kid === 'string' ? document.createTextNode(kid) : kid);
  }
  return n;
};
const fmt = (n) => (n == null ? '—' : Number(n).toLocaleString());

//: `45s`, `3m`, `1h 20m`, `12d 4h`. A mirror of `pace.human_duration`, and the only thing about a
//: pass's cost that lives on this side: the RATE comes from the server (`pace.payload`), because it
//: is a fact about the app and must exist once, while the projection is recomputed on every tick of a
//: checkbox and is not worth a request. So if the two ever drift it is about how a duration is
//: worded, never about how long a run takes.
function humanDuration(value) {
  const total = Math.floor(value);
  if (total < 60) return `${total}s`;
  const mins = Math.floor(total / 60), secs = total % 60;
  if (mins < 60) return (mins >= 10 || !secs) ? `${mins}m` : `${mins}m ${secs}s`;
  const hours = Math.floor(mins / 60), restMins = mins % 60;
  if (hours < 24) return restMins ? `${hours}h ${restMins}m` : `${hours}h`;
  const days = Math.floor(hours / 24), restHours = hours % 24;
  return restHours ? `${days}d ${restHours}h` : `${days}d`;
}

//: The one thing that makes this page's requests OURS.
//:
//: Rowsetta opens the browser at `/?t=<token>`, generated fresh per launch (`gate.TOKEN`). Any
//: other page in the same browser can reach 127.0.0.1 on a guessed port; none of them can read
//: this URL. It moves to sessionStorage and out of the address bar immediately — a token sitting
//: in the location field survives into history, screenshots and "copy the link" — and out of
//: sessionStorage it also survives the reload the gate does on the way in.
const TOKEN = (() => {
  const fromUrl = new URLSearchParams(location.search).get('t');
  if (fromUrl) {
    sessionStorage.setItem('rowsetta.token', fromUrl);
    history.replaceState(null, '', location.pathname);
  }
  return sessionStorage.getItem('rowsetta.token') || '';
})();

async function api(path, opts) {
  const o = Object.assign({}, opts);
  o.headers = Object.assign({}, o.headers, { 'X-Rowsetta-Token': TOKEN });
  const res = await fetch(path, o);
  const ct = res.headers.get('content-type') || '';
  if (ct.includes('application/json')) {
    const data = await res.json();
    if (data && data.gated) {
      // Not an error to show in a toast: the server is still in setup, so show that instead.
      showGate();
      throw new Error(data.error);
    }
    if (data && data.error) {
      // An endpoint this page knows about and the server does not means the two halves are out of
      // step, and it is worth saying so rather than passing on a bare "not found". The server
      // reads static files from disk on every request, so a reload picks up a NEW front end while
      // the running Python keeps whatever routes it started with — an update that is not followed
      // by a restart shows a panel that draws correctly and then 404s the moment it asks for
      // anything.
      if (res.status === 404 && data.error === 'not found' && path.startsWith('/api/'))
        throw new Error('This page is newer than the server running it — restart Rowsetta.');
      throw new Error(data.error);
    }
    return data;
  }
  return res;
}
const getJSON = (p) => api(p);
const postJSON = (p, body) =>
  api(p, { method: 'POST', headers: { 'Content-Type': 'application/json' },
           body: JSON.stringify(body || {}) });

let toastTimer;
function toast(msg, isErr) {
  const t = $('#toast');
  t.textContent = msg;
  t.className = 'toast' + (isErr ? ' err' : '');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.add('hidden'), 3200);
}
function debounce(fn, ms) {
  let h;
  return (...a) => { clearTimeout(h); h = setTimeout(() => fn(...a), ms); };
}

// ── the one loading state ────────────────────────────────────────────────────
//: A COUNTER, not a flag. Opening a source is `loadSources` and then `queryData`, and a filter change
//: can land while the last query is still in the air — with a boolean the first one to finish takes
//: the veil down while the second is still running, which is the flicker this replaces.
//:
//: The passes strip goes away while it is up. It is a row of controls that is NOT rebuilt by a query
//: (see index.html), so it used to sit there fully drawn above a page dissolving into spinners,
//: inviting a click into a form whose columns were about to change under it. A run in progress is the
//: exception and keeps the strip: its progress log is the thing being watched, and hiding it mid-run
//: to report that a table reloaded is answering a question nobody asked.
let busyDepth = 0;
function busy(on, text) {
  busyDepth = Math.max(0, busyDepth + (on ? 1 : -1));
  const active = busyDepth > 0;
  if (on && text) $('#busy-text').textContent = text;
  document.body.classList.toggle('busy', active);
  $('#busy').classList.toggle('hidden', !active);
  const strip = $('.passes');
  if (strip) strip.classList.toggle('busy-hidden', active && !state.passRunning);
}

// ── page + tab routing ───────────────────────────────────────────────────────
function showPage(name) {
  for (const b of document.querySelectorAll('.page-tab'))
    b.classList.toggle('active', b.dataset.page === name);
  $('#page-home').classList.toggle('active', name === 'home');
  $('#page-data').classList.toggle('active', name === 'data');
  if (name === 'home') loadHome();
  if (name === 'data') loadSources();
}
document.querySelectorAll('.page-tab').forEach((b) =>
  b.addEventListener('click', () => showPage(b.dataset.page)));

function wireTabs(container, onShow) {
  const tabs = container.querySelectorAll('.tab');
  tabs.forEach((tab) => tab.addEventListener('click', () => {
    tabs.forEach((t) => t.classList.toggle('active', t === tab));
    onShow(tab.dataset.tab);
  }));
}

// ═══════════════════════════════════════════════════════════════════════════
//  DATA PAGE
// ═══════════════════════════════════════════════════════════════════════════
const state = { sourceId: null, table: null, filters: {}, chart: {}, meta: null,
                sort: { key: null, dir: 1 }, colWidths: {}, hiddenCols: new Set(),
                //: Which pass's tab is open (`null` for neither), and whether one is running — the
                //: run is what keeps the strip on screen through a reload. See `busy`.
                openPass: null, passRunning: false };
//: The last table payload the server sent, kept so clicking a header can re-sort and redraw
//: without a round trip — the rows are already on the client, up to `_TABLE_ROW_CAP`.
let lastTable = null;

let sourcesLoad = 0;      // the newest call; an older one that answers late draws nothing
async function loadSources() {
  const load = ++sourcesLoad;
  const panel = $('#source-panel');
  panel.innerHTML = '';
  panel.append(el('h3', {}, 'Data source'));

  // Open a file (path or upload)
  const open = el('details', { class: 'expander' });
  open.append(el('summary', {}, 'Open a file…'));
  const ob = el('div', { class: 'body' });
  ob.append(el('p', { class: 'muted', style: 'font-size:12px;margin:0 0 8px' },
    'SQLite .db, .csv, .tsv, .json, .jsonl — any table at all. Filters, charts and tiles '
    + 'are built from whatever columns your file actually has; nothing is added to it.'));
  const upl = el('input', { type: 'file' });
  upl.addEventListener('change', () => uploadFile(upl.files[0]));
  ob.append(upl);
  const pathIn = el('input', { type: 'text', placeholder: 'Or paste a full path' });
  const pathBtn = el('button', { class: 'btn wide', style: 'margin-top:8px',
    onclick: () => openPath(pathIn.value) }, 'Open path');
  ob.append(pathIn, pathBtn);
  open.append(ob);
  panel.append(open);

  // The veil goes up here and comes down at the END of this function — after `pickSource` has
  // started the query, which raises it again before it awaits anything. Handing it over that way is
  // what keeps one spinner across "list the sources, then read the first one" instead of two.
  let data;
  busy(true, 'Loading…');
  try { data = await getJSON('/api/sources'); }
  catch (e) { if (load !== sourcesLoad) return busy(false); panel.append(el('div', { class: 'note err' }, e.message)); busy(false); return; }

  if (load !== sourcesLoad) return busy(false);
  const sources = data.sources || [];
  if (!sources.length) {
    panel.append(el('div', { class: 'note info' },
      'No data sources found. Open a file above — any table will do.'));
    open.open = true;
    $('#filter-panel').innerHTML = '';
    $('#data-header').innerHTML = '';
    $('#data-summary').innerHTML = '';
    $('#data-grid').innerHTML = '';
    // Both panels, and the strip itself. Only the translate one used to be cleared, which left the
    // enrich panel sitting under a "no data sources found" message offering to run a model on
    // nothing — invisible enough at the top of the page, obvious now that the strip sits in the
    // middle of one.
    clearPassPanels();
    busy(false);
    return;
  }

  panel.append(el('label', {}, 'Open'));
  const sel = el('select', { onchange: () => pickSource(sel.value) });
  for (const s of sources) sel.append(el('option', { value: s.id }, s.label));
  panel.append(sel);

  // No currency picker: prices are shown in the currency the post stated, never converted.
  panel.append(el('button', { class: 'btn wide', style: 'margin-top:12px',
    onclick: () => queryData(true) }, 'Reload from disk'));

  window.__sources = sources;
  const chosen = state.sourceId && sources.find((s) => s.id === state.sourceId)
    ? state.sourceId : sources[0].id;
  sel.value = chosen;
  pickSource(chosen);
  busy(false);
}

function pickSource(id) {
  state.sourceId = id;
  state.table = null;
  state.filters = {};
  state.chart = {};       // the dimension/measure/agg picker resets with the source
  state.colWidths = {};   // a different source has different columns — do not carry widths over
  state.hiddenCols = new Set();   // and a column hidden in one source means nothing in the next
  const src = (window.__sources || []).find((s) => s.id === id);

  // table picker for multi-table sqlite
  const panel = $('#source-panel');
  const old = $('#table-pick', panel);
  if (old) old.remove();
  if (src && src.tables && src.tables.length > 1) {
    const wrap = el('div', { id: 'table-pick' });
    wrap.append(el('label', {}, 'Table'));
    const t = el('select', { onchange: () => { state.table = t.value; queryData(true); } });
    for (const name of src.tables) t.append(el('option', { value: name }, name));
    wrap.append(t);
    state.table = src.tables[0];
    panel.append(wrap);
  }
  queryData(true);
}

async function openPath(path) {
  if (!path.trim()) return;
  try { window.__sources = (await postJSON('/api/open', { path })).sources; }
  catch (e) { return toast(e.message, true); }
  loadSources();
}
async function uploadFile(file) {
  if (!file) return;
  try {
    await api('/api/upload', { method: 'POST',
      headers: { 'X-Filename': file.name, 'Content-Type': 'application/octet-stream' },
      body: file });
    toast('Uploaded ' + file.name);
    loadSources();
  } catch (e) { toast(e.message, true); }
}

async function queryData(rebuildFilters) {
  if (!state.sourceId) return;
  // The two regions this rebuilds are emptied, and the page-wide veil says why — see `busy`. They
  // used to carry a "Loading…" line each, which put two spinners on screen for one wait. The passes
  // strip between them is not rebuilt at all (see index.html); the veil hides it, and puts it back.
  const summary = $('#data-summary'), grid = $('#data-grid');
  busy(true, 'Reading your table…');
  summary.innerHTML = '';
  grid.innerHTML = '';
  let resp;
  try {
    resp = await postJSON('/api/query', {
      id: state.sourceId, table: state.table,
      filters: state.filters, chart: state.chart });
  } catch (e) { return toast(e.message, true); }
  finally { busy(false); }

  state.meta = resp.meta;
  renderHeader(resp);
  renderPassPanels();
  if (rebuildFilters) buildFilters(resp.meta || {});

  // "rows", always. There is one render path now, so there is no mode to branch on and no
  // reason to call the reader's data "listings" unless they told us that is what it is.
  if (resp.empty) { summary.innerHTML = '<div class="note warn">This source has no rows in it yet.</div>'; return; }
  if (resp.no_match) { summary.innerHTML = '<div class="note warn">No rows match the current filters.</div>'; return; }
  summary.innerHTML = '';
  summary.append(renderHeadline(resp.headline || []));
  summary.append(renderCharts(resp.charts || {}, (resp.meta || {}).profile || {}));
  const tableHost = el('div', { id: 'table-host' });
  tableHost.append(renderTable(resp.table || {}));
  grid.append(tableHost);
}

//: Re-render just the table in place, after a header click changes `state.sort` — no server
//: round trip, since the rows are already on the client.
function refreshTable() {
  const host = $('#table-host');
  if (!host || !lastTable) return;
  host.innerHTML = '';
  host.append(renderTable(lastTable));
}

//: `rows`, ordered by `sort` — nulls always last regardless of direction, since an unpriced or
//: untitled row sorting to the top on every click would be more distracting than useful.
function sortRows(rows, cols, sort) {
  if (!sort || !sort.key) return rows;
  const numeric = (cols.find((c) => c.key === sort.key) || {}).type === 'number';
  const copy = rows.slice();
  copy.sort((a, b) => {
    const av = a[sort.key], bv = b[sort.key];
    if (av == null && bv == null) return 0;
    if (av == null) return 1;
    if (bv == null) return -1;
    return (numeric ? (av - bv) : String(av).localeCompare(String(bv))) * sort.dir;
  });
  return copy;
}

function renderHeader(resp) {
  const h = $('#data-header');
  h.innerHTML = '';
  h.append(el('h1', {}, resp.title || 'Rowsetta'));
  const bits = [];
  if (resp.note) bits.push(resp.note);
  if (bits.length) h.append(el('p', { class: 'muted' }, bits.join(' · ')));
  const src = (window.__sources || []).find((s) => s.id === state.sourceId);
  if (src && src.origin) h.append(renderSaveBar(src));
}

// ── the working copy, and where it ends up ───────────────────────────────────
//: `origin` is set only for a working copy — the file a pass wrote to instead of yours. The bar
//: exists to say two things that are easy to assume the wrong way round: your file has not been
//: touched, and the work you are watching is already saved (into the copy). Save is therefore not
//: "commit or lose it" but "decide where this ends up" — over the original, or beside it.
function renderSaveBar(src) {
  const bar = el('div', { class: 'savebar' });
  bar.append(el('div', {},
    el('strong', {}, 'Working copy — your original has not been changed.'),
    el('div', { class: 'muted', style: 'font-size:12px;margin-top:3px' },
      'New columns are written here and saved as they are filled in. ',
      el('code', {}, src.origin), ' is exactly as you left it.')));

  const asRow = el('div', { class: 'row hidden', style: 'margin-top:10px' });
  const asPath = el('input', { type: 'text', value: suggestSaveName(src.origin) });
  asRow.append(asPath,
    el('button', { class: 'btn', style: 'flex:0 0 auto',
      onclick: () => saveWorkspace(asPath.value.trim()) }, 'Save here'),
    el('button', { class: 'linkbtn', style: 'flex:0 0 auto',
      onclick: () => asRow.classList.add('hidden') }, 'cancel'));

  bar.append(el('div', { class: 'btn-row' },
    el('button', { class: 'btn primary', onclick: () => {
      if (window.confirm(`Replace ${src.origin} with this version?`)) saveWorkspace('');
    } }, 'Save over the original'),
    el('button', { class: 'btn', onclick: () => {
      asRow.classList.toggle('hidden');
      if (!asRow.classList.contains('hidden')) asPath.focus();
    } }, 'Save as a new file…'),
    el('button', { class: 'btn', onclick: () => {
      if (window.confirm('Throw away this working copy and everything the passes wrote into it?'))
        discardWorkspace();
    } }, 'Discard')));
  bar.append(asRow);
  return bar;
}

//: A default target for Save as: the original's name with a tag before the extension, in the
//: folder it came from. The extension is kept because the server refuses to save a `.csv` as a
//: `.db` — the bytes would not be readable as what the name claims.
function suggestSaveName(origin) {
  const dot = origin.lastIndexOf('.');
  const slash = Math.max(origin.lastIndexOf('\\'), origin.lastIndexOf('/'));
  return dot > slash ? `${origin.slice(0, dot)} (rowsetta)${origin.slice(dot)}`
                     : `${origin} (rowsetta)`;
}

async function saveWorkspace(path) {
  let r;
  try { r = await postJSON('/api/workspace/save', { id: state.sourceId, path: path || '' }); }
  catch (e) { return toast(e.message, true); }
  toast('Saved to ' + r.saved);
  if (r.id) state.sourceId = r.id;
  loadSources();
}

async function discardWorkspace() {
  let r;
  try { r = await postJSON('/api/workspace/discard', { id: state.sourceId }); }
  catch (e) { return toast(e.message, true); }
  toast('Working copy discarded — your file is untouched.');
  state.sourceId = r.id || null;
  loadSources();
}

// ── filters ──────────────────────────────────────────────────────────────────
// The only filter builder. It reads `meta.profile` — filter definitions derived from the
// frame's own columns by profile.py — and knows nothing about what any column means. The
// marketplace version that used to live here hard-coded Category, Intent, Price and
// 'Posted between', so a file without those columns got an empty panel.
function buildFilters(meta) {
  const p = $('#filter-panel');
  p.innerHTML = '';
  p.append(el('h3', {}, 'Filters'));
  return buildColumnFilters(p, meta.profile || {});
}

function addChecklist(parent, label, options, onChange, help) {
  parent.append(el('label', {}, label));
  if (help) parent.append(el('p', { class: 'muted', style: 'font-size:11px;margin:-2px 0 4px' }, help));
  const list = el('div', { class: 'checklist' });
  const boxes = [];
  const emit = () => {
    const chosen = boxes.filter((b) => b.checked).map((b) => b.value);
    onChange(chosen.length === options.length ? null : chosen);
    queryData(false);
  };
  const tools = el('div', { class: 'checklist-tools' },
    el('button', { class: 'linkbtn', onclick: () => { boxes.forEach((b) => b.checked = true); emit(); } }, 'all'),
    el('button', { class: 'linkbtn', onclick: () => { boxes.forEach((b) => b.checked = false); emit(); } }, 'none'));
  for (const opt of options) {
    const cb = el('input', { type: 'checkbox', value: opt, checked: true });
    cb.addEventListener('change', emit);
    boxes.push(cb);
    list.append(el('label', { class: 'checkline' }, cb, document.createTextNode(' ' + opt)));
  }
  parent.append(tools, list);
  return 1;
}

// ── filters, built from whatever columns the frame has (see profile.py) ──────
function buildColumnFilters(p, prof) {
  // buildFilters only runs on a rebuild (source change / reload), so resetting here gives the
  // new source a clean filter state in the shape profile.apply_filters expects.
  state.filters = { multi: {}, range: {}, date: {}, search: '' };
  let offered = 0;

  for (const f of prof.filters || []) {
    if (f.kind === 'date') {
      offered++;
      p.append(el('label', {}, f.label));
      const lo = f.lo.slice(0, 10), hi = f.hi.slice(0, 10);
      const from = el('input', { type: 'date', min: lo, max: hi, value: lo });
      const to = el('input', { type: 'date', min: lo, max: hi, value: hi });
      const change = () => { state.filters.date[f.column] = [from.value, to.value]; queryData(false); };
      from.addEventListener('change', change); to.addEventListener('change', change);
      p.append(el('div', { class: 'row' }, from, to));
    } else if (f.kind === 'range') {
      offered++;
      p.append(el('label', {}, f.label));
      const lo = el('input', { type: 'number', value: Math.floor(f.min), min: f.min, max: f.max });
      const hi = el('input', { type: 'number', value: Math.ceil(f.max), min: f.min, max: f.max });
      const change = () => { state.filters.range[f.column] = [lo.value, hi.value]; queryData(false); };
      lo.addEventListener('change', change); hi.addEventListener('change', change);
      p.append(el('div', { class: 'row' }, lo, hi));
    } else if (f.kind === 'multi') {
      offered += addChecklist(p, f.label, f.options, (vals) => {
        if (vals) state.filters.multi[f.column] = vals; else delete state.filters.multi[f.column]; });
    }
  }

  if ((prof.searchable || []).length) {
    offered++;
    p.append(el('label', {}, 'Search text'));
    const s = el('input', { type: 'text', placeholder: 'filter across text columns…' });
    s.addEventListener('input', debounce(() => { state.filters.search = s.value; queryData(false); }, 350));
    p.append(s);
  }

  if (!offered)
    p.append(el('p', { class: 'muted', style: 'font-size:12px' },
      'No columns to filter on — showing every row.'));
}

// ── headline ───────────────────────────────────────────────────────────────
//: ONE SECTION PER QUESTION, on this page as on the pass forms. The tiles, the breakdown picker, the
//: charts and the table are four different things to look at, and they used to be one continuous
//: column of boxes and numbers with nothing but a gap between them — so where the summary ended and
//: the charts began was something you worked out from the content. Each gets an outline and room of
//: its own; `.section` is the whole of it (see app.css).
function section(...kids) {
  return el('div', { class: 'section' }, ...kids);
}

function renderHeadline(tiles) {
  const wrap = el('div', { class: 'tiles' });
  for (const t of tiles)
    wrap.append(el('div', { class: 'tile' }, el('div', { class: 'k' }, t.label),
      el('div', { class: 'v' }, t.value)));
  return section(wrap);
}

// ── charts (SVG, from scratch) ───────────────────────────────────────────────
const CAT_COLORS = ['var(--c1)', 'var(--c2)', 'var(--c3)', 'var(--c4)', 'var(--c5)',
                    'var(--c6)', 'var(--c7)', 'var(--c8)'];

function svgBars(series, labels, opts = {}) {
  // series: [{name, color, data:[...]}]; stacked when more than one.
  const W = 460, H = 180, padL = 40, padB = 30, padT = 8, padR = 8;
  const iw = W - padL - padR, ih = H - padT - padB;
  const n = labels.length || 1;
  const totals = labels.map((_, i) => series.reduce((s, ser) => s + (ser.data[i] || 0), 0));
  const max = Math.max(1, ...totals);
  const bw = iw / n * 0.7, gap = iw / n;
  const svg = el('svg', { viewBox: `0 0 ${W} ${H}`, xmlns: 'http://www.w3.org/2000/svg' });
  // y gridlines
  for (let g = 0; g <= 4; g++) {
    const y = padT + ih - (ih * g / 4);
    svg.append(el('line', { x1: padL, y1: y, x2: W - padR, y2: y,
      style: 'stroke:var(--grid-line)', 'stroke-width': 1 }));
    svg.append(el('text', { x: 4, y: y + 3, class: 'axis-label' },
      String(Math.round(max * g / 4))));
  }
  labels.forEach((lab, i) => {
    let yBase = padT + ih;
    const x = padL + gap * i + (gap - bw) / 2;
    series.forEach((ser, si) => {
      const v = ser.data[i] || 0;
      if (!v) return;
      const bh = ih * v / max;
      yBase -= bh;
      svg.append(el('rect', { x, y: yBase, width: bw, height: bh, rx: 2,
        style: 'fill:' + (ser.color || CAT_COLORS[si % CAT_COLORS.length]) }));
    });
    // x labels — thin them out so they don't collide
    const step = Math.ceil(n / 8);
    if (i % step === 0)
      svg.append(el('text', { x: x + bw / 2, y: H - 18, class: 'axis-label',
        'text-anchor': 'middle' }, opts.xfmt ? opts.xfmt(lab) : String(lab)));
  });
  return svg;
}

//: A pie from `slices` ([{name, count}]). Built with the same `el` helper the bar charts use, so
//: it renders by exactly the same path. A single slice is drawn as a full circle rather than a
//: degenerate zero-length arc, which most SVG renderers drop entirely.
function svgPie(slices, opts = {}) {
  const S = 200, cx = 100, cy = 100, R = 92;
  const total = slices.reduce((s, x) => s + (x.count || 0), 0) || 1;
  const svg = el('svg', { viewBox: `0 0 ${S} ${S}`, xmlns: 'http://www.w3.org/2000/svg' });
  let a0 = -Math.PI / 2;
  slices.forEach((s, i) => {
    const frac = (s.count || 0) / total;
    if (frac <= 0) return;
    const color = s.color || CAT_COLORS[i % CAT_COLORS.length];
    if (frac >= 0.9999) {
      svg.append(el('circle', { cx, cy, r: R, style: 'fill:' + color }));
      return;
    }
    const a1 = a0 + frac * 2 * Math.PI;
    const large = frac > 0.5 ? 1 : 0;
    const x0 = cx + R * Math.cos(a0), y0 = cy + R * Math.sin(a0);
    const x1 = cx + R * Math.cos(a1), y1 = cy + R * Math.sin(a1);
    svg.append(el('path', { d: `M ${cx} ${cy} L ${x0.toFixed(2)} ${y0.toFixed(2)} ` +
      `A ${R} ${R} 0 ${large} 1 ${x1.toFixed(2)} ${y1.toFixed(2)} Z`,
      style: 'fill:' + color + ';stroke:var(--surface)', 'stroke-width': 1.5 }));
    a0 = a1;
  });
  return svg;
}


// ── charts: the reader picks a column, a measure and an aggregation ──────────
const _cap = (s) => (s ? s.charAt(0).toUpperCase() + s.slice(1) : s);
//: A column key as a heading, the way profile._label writes it server-side: `description__en`
//: reads as "Description en". Used only for a column the server never sent a label for, which is
//: what a table-clicked breakdown outside the Dimension list is.
const _label = (col) => _cap(String(col).replace(/__/g, ' ').replace(/_/g, ' ').trim());
const _labeled = (text, node) =>
  el('label', { class: 'ctl' }, el('span', { class: 'muted' }, text), node);
const _dimLabel = (dims, col) =>
  ((dims || []).find((d) => d.column === col) || {}).label || col;

//: TWO SECTIONS, not one grid. The picker is a question you answer ("break these rows down by what?")
//: and the charts are the answer, and they were the same grid with the picker stretched across the top
//: of it — three boxes of the same shade in one block, where the only control on the page that
//: re-queries sat wearing a chart's clothes. It gets its own section above the charts now.
function renderCharts(charts, prof) {
  const out = document.createDocumentFragment();
  const wrap = el('div', { class: 'charts' });
  const dims = prof.dimensions || [];
  const measures = prof.measures || [];
  const aggs = prof.aggs || [{ code: 'count', label: 'Count of rows' }];
  const spec = charts.spec || prof.defaults || {};

  // Picker: which column to break down by, and how to aggregate.
  if (dims.length || measures.length) {
    const ctl = section();
    ctl.append(el('div', { class: 'cap' }, 'Break down by'));
    const row = el('div', { class: 'row wrap' });

    if (dims.length) {
      const dsel = el('select', { onchange: () => { state.chart.dim = dsel.value; queryData(false); } });
      for (const d of dims) dsel.append(el('option', { value: d.column }, d.label));
      // A column clicked in the table is a valid breakdown even when the picker did not list it
      // (free text, a high-cardinality id). Without an option to hold it the select would fall
      // back to its first entry and silently disagree with the chart beside it.
      const chosen = spec.dim || dims[0].column;
      if (chosen && !dims.some((d) => d.column === chosen))
        dsel.append(el('option', { value: chosen }, `${_label(chosen)} (from the table)`));
      dsel.value = chosen;
      row.append(_labeled('Dimension', dsel));
    }

    const asel = el('select', { onchange: () => {
      state.chart.agg = asel.value;
      if (asel.value !== 'count' && !state.chart.measure && measures.length)
        state.chart.measure = measures[0].column;
      queryData(false); } });
    for (const a of aggs) asel.append(el('option', { value: a.code }, a.label));
    asel.value = spec.agg || 'count';
    row.append(_labeled('Aggregation', asel));

    if (measures.length) {
      const msel = el('select', {
        disabled: asel.value === 'count',
        onchange: () => { state.chart.measure = msel.value; queryData(false); } });
      for (const m of measures) msel.append(el('option', { value: m.column }, m.label));
      if (spec.measure) msel.value = spec.measure;
      row.append(_labeled('of column', msel));
    }
    ctl.append(row);
    out.append(ctl);
  }

  const b = charts.breakdown;
  if (b && (b.bars || []).length) {
    const box = el('div', { class: 'chart-box' });
    box.append(el('div', { class: 'cap' }, `${_cap(b.unit)} by ${_dimLabel(dims, b.dim)}`));
    const chart = el('div', { class: 'chart' });
    chart.append(svgBars([{ name: b.unit, color: 'var(--c1)', data: b.bars.map((x) => x.value) }],
      b.bars.map((x) => x.name), { xfmt: (s) => String(s) }));
    box.append(chart);
    if (b.groups > b.bars.length)
      box.append(el('div', { class: 'cap', style: 'margin-top:6px' }, `${b.groups} groups in all.`));
    wrap.append(box);

    const pieBox = el('div', { class: 'chart-box' });
    pieBox.append(el('div', { class: 'cap' }, 'Share'));
    const slices = b.bars.map((x) => ({ name: x.name, count: x.value }));
    const pieRow = el('div', { class: 'pie-row' });
    pieRow.append(el('div', { class: 'chart pie' }, svgPie(slices)));
    const leg = el('div', { class: 'legend pie-legend' });
    slices.forEach((s, i) => {
      const pct = b.total ? Math.round((s.count / b.total) * 100) : 0;
      leg.append(el('span', {},
        el('span', { class: 'sw', style: `background:${CAT_COLORS[i % CAT_COLORS.length]}` }),
        `${s.name} — ${fmt(s.count)} (${pct}%)`));
    });
    pieRow.append(leg);
    pieBox.append(pieRow);
    wrap.append(pieBox);
  }

  if (wrap.children.length) out.append(section(wrap));
  else if (!out.childNodes.length)
    out.append(section(el('div', { class: 'note info' },
      'Nothing to chart — no categorical, numeric or dated columns found.')));
  return out;
}

// ── the table ────────────────────────────────────────────────────────────────
//: One row's cells. Kept separate so lazy rendering can build rows a chunk at a time without
//: duplicating the cell logic.
function renderRow(row, cols) {
  return el('tr', {}, cols.map((c) => {
    const v = row[c.key];
    if (c.type === 'link' && v)
      return el('td', {}, el('a', { href: v, target: '_blank', rel: 'noopener' }, 'post'));
    if (c.type === 'number')
      return el('td', { class: 'num' }, v == null ? '—' : fmt(Math.round(v)));
    const cls = c.type === 'text-wide' ? 'wide' : '';
    const text = v == null ? '' : String(v);
    // A table cell cannot clamp lines, so wide text rides in a block box that can (see app.css).
    if (cls) return el('td', { class: cls, title: text }, el('div', { class: 'cellclamp' }, text));
    return el('td', { class: cls, title: text }, text);
  }));
}

//: How many rows to lay into the DOM at once. The rest are appended as the user scrolls near the
//: bottom, so a 2000-row source builds ~60 rows up front instead of all of them — the whole reason
//: sorting a large table used to hang for a second on every click.
const _TABLE_CHUNK = 60;

//: The column picker. Every column the source has is listed; unticking one hides it from the
//: table only. Nothing is dropped from the data, the filters or the charts — a hidden column is
//: still filterable in the sidebar and still chartable, because hiding is about what you want to
//: read, not about what the frame contains.
function renderColumnPicker(allCols, onChange) {
  // `refreshTable` rebuilds this node on every tick, so the open/closed state has to live outside
  // it — otherwise the panel snaps shut after each column you toggle.
  const box = el('details', { class: 'colpick',
    ontoggle: () => { state.colPickOpen = box.open; } });
  box.open = !!state.colPickOpen;
  const shown = allCols.length - state.hiddenCols.size;
  box.append(el('summary', {}, `Columns — ${shown} of ${allCols.length} shown`));
  const body = el('div', { class: 'colpick-body' });

  const setAll = (hide) => {
    state.hiddenCols = new Set(hide ? allCols.map((c) => c.key) : []);
    onChange();
  };
  body.append(el('div', { class: 'row wrap', style: 'margin-bottom:8px' },
    el('button', { class: 'btn', onclick: () => setAll(false) }, 'all'),
    el('button', { class: 'btn', onclick: () => setAll(true) }, 'none')));

  const list = el('div', { class: 'colpick-list' });
  for (const c of allCols) {
    const cb = el('input', { type: 'checkbox', onchange: () => {
      if (cb.checked) state.hiddenCols.delete(c.key); else state.hiddenCols.add(c.key);
      onChange();
    } });
    cb.checked = !state.hiddenCols.has(c.key);
    list.append(el('label', {}, cb, c.label));
  }
  body.append(list);
  box.append(body);
  return box;
}

function renderTable(t) {
  lastTable = t;
  // The last section of the page, and the one everything above it is about: the caption, the column
  // picker, the grid itself and the two download buttons are one thing and are boxed as one.
  const wrap = section();
  wrap.append(el('p', { class: 'muted', style: 'font-size:12px;margin:0 0 4px' },
    'Click a column to sort by it and break the charts down by it. '
    + 'Drag a column edge to resize it.'));

  const allCols = t.columns || [];
  wrap.append(renderColumnPicker(allCols, refreshTable));
  const cols = allCols.filter((c) => !state.hiddenCols.has(c.key));
  if (!cols.length) {
    wrap.append(el('div', { class: 'note info' },
      'Every column is hidden — tick one in Columns above to see the table.'));
    return wrap;
  }
  const box = el('div', { class: 'tablewrap' });
  const table = el('table', { class: 'grid' });

  // A <col> per column so a drag can set an exact, honoured width (auto table layout treats a
  // width as a mere suggestion; the fixed layout locked in below obeys it).
  const colgroup = el('colgroup');
  cols.forEach(() => colgroup.append(el('col')));
  table.append(colgroup);

  let widths = [];   // filled once the header has been measured, then mutated by a drag
  const headCells = cols.map((c, ci) => {
    const active = state.sort.key === c.key;
    const arrow = active ? (state.sort.dir === 1 ? ' ▲' : ' ▼') : '';
    const grip = el('span', { class: 'grip' });
    grip.addEventListener('mousedown',
      (e) => startResize(e, ci, widths, table, colgroup, c.key));
    // A click that ends a drag must not also sort — the grip swallows its own clicks.
    grip.addEventListener('click', (e) => e.stopPropagation());
    const charted = state.chart.dim === c.key;
    return el('th', { class: 'sortable' + (active ? ' sorted' : '') + (charted ? ' charted' : ''),
      title: `Sort by ${c.label}, and break the charts down by it`,
      onclick: () => {
        state.sort = active ? { key: c.key, dir: -state.sort.dir } : { key: c.key, dir: 1 };
        // Clicking a column also aims the charts at it. `profile._breakdown` groups any column —
        // it stringifies the values and keeps the top groups plus an "other" — so this is not
        // limited to the columns the Dimension picker chose to list.
        if (state.chart.dim === c.key) { refreshTable(); return; }
        state.chart.dim = c.key;
        queryData(false);
      } }, c.label + arrow, grip);
  });
  table.append(el('thead', {}, el('tr', {}, headCells)));

  const tb = el('tbody');
  table.append(tb);
  box.append(table);
  wrap.append(box);

  // Lazy fill: lay in the first chunk, then append as the scroll nears the end.
  const ordered = sortRows(t.rows || [], cols, state.sort);
  let cursor = 0;
  const appendChunk = () => {
    const end = Math.min(cursor + _TABLE_CHUNK, ordered.length);
    const frag = document.createDocumentFragment();
    for (; cursor < end; cursor++) frag.append(renderRow(ordered[cursor], cols));
    tb.append(frag);
  };
  appendChunk();
  box.addEventListener('scroll', () => {
    if (cursor >= ordered.length) return;
    if (box.scrollTop + box.clientHeight >= box.scrollHeight - 400) appendChunk();
  });

  // Freeze the columns at their natural (capped) widths once laid out, so dragging has a concrete
  // starting point and later chunks line up with the header. Deferred with setTimeout, not
  // requestAnimationFrame: the table is attached to the document by the time this runs (the caller
  // has appended it), and setTimeout still fires when the tab is backgrounded, where rAF is paused.
  setTimeout(() => {
    if (!table.isConnected) return;
    const ths = table.querySelectorAll('thead th');
    const colEls = colgroup.querySelectorAll('col');
    let total = 0;
    ths.forEach((th, i) => {
      // A width the user dragged earlier wins over the natural one, so a resize survives a re-sort.
      const w = state.colWidths[cols[i].key] || Math.ceil(th.getBoundingClientRect().width);
      widths[i] = w; colEls[i].style.width = w + 'px'; total += w;
    });
    table.style.tableLayout = 'fixed';
    table.style.width = total + 'px';
  }, 0);

  const note = t.shown < t.total
    ? `Showing ${fmt(t.shown)} of ${fmt(t.total)} rows — download for the full set.`
    : `${fmt(t.total)} rows.`;
  wrap.append(el('p', { class: 'muted', style: 'font-size:12px;margin:6px 0' }, note));

  wrap.append(el('div', { class: 'btn-row downloads' },
    el('button', { class: 'btn', onclick: () => download('csv') }, 'Download CSV'),
    el('button', { class: 'btn', onclick: () => download('json') }, 'Download JSON')));
  return wrap;
}

//: Drag a column's right edge to resize it. Works on the shared `widths` array and the <colgroup>,
//: so it survives the lazy row appends — new chunks inherit the same fixed column widths.
function startResize(e, ci, widths, table, colgroup, key) {
  e.preventDefault(); e.stopPropagation();
  const colEls = colgroup.querySelectorAll('col');
  const startX = e.clientX;
  const startW = widths[ci] || Math.ceil(
    table.querySelectorAll('thead th')[ci].getBoundingClientRect().width);
  document.body.classList.add('col-resizing');
  const move = (ev) => {
    widths[ci] = Math.max(48, startW + (ev.clientX - startX));
    state.colWidths[key] = widths[ci];   // remembered, so a later re-sort keeps this width
    let total = 0;
    widths.forEach((w, i) => { colEls[i].style.width = w + 'px'; total += w; });
    table.style.width = total + 'px';
  };
  const up = () => {
    document.removeEventListener('mousemove', move);
    document.removeEventListener('mouseup', up);
    document.body.classList.remove('col-resizing');
  };
  document.addEventListener('mousemove', move);
  document.addEventListener('mouseup', up);
}

//: A FORM SUBMIT, not a fetch, and that is the difference between a download that streams and one
//: that has to fit in memory twice. `fetch` + `res.blob()` reads the entire response into the
//: browser before a link can save it, so an export of a gigabyte-sized group needed a gigabyte in
//: Chrome even after the server stopped needing one. Submitting a form navigates to the response,
//: and the browser writes it to disk as it arrives — the filename comes from the server's
//: Content-Disposition header instead of from the anchor's `download` attribute.
//:
//: The filters are POSTed as one JSON field because they are a nested object and a query string is
//: not the place for one — nor for however long a search term is.
function download(fmtKind) {
  // The token rides in the query string here alone. A navigation cannot carry the header every
  // other request uses, and this is a navigation on purpose (see above).
  const action = `/api/export?t=${encodeURIComponent(TOKEN)}`;
  const form = el('form', { method: 'POST', action, style: 'display:none' });
  form.append(el('input', { type: 'hidden', name: 'payload',
    value: JSON.stringify({ id: state.sourceId, table: state.table,
      filters: state.filters, fmt: fmtKind }) }));
  document.body.append(form);
  form.submit();
  form.remove();
}

// ── the two passes: ONE panel, a tab each ────────────────────────────────────
//: Offered for every source, because every source is a file now. This used to bail out on
//: `src.adapter` — sources contributed by a registered loader rather than found on disk — which
//: meant the datasets Rowsetta captures itself were the only ones whose columns it would not
//: translate. There is no adapter any more, so there is nothing to check: if it opened, it can
//: be translated.
//:
//: ONE ROW, TWO TABS — `🌐 Translate | ✨ Label & enrich` — and one space that opens under them.
//: They were two stacked expanders, and that was two rows of shut panel above every table for two
//: things nobody does at once: you are translating a column or you are asking a model for a new one,
//: never filling in both forms. Two rows also meant the second pass sat wherever the first one's
//: height had pushed it, so "where is the AI one" had a different answer depending on what was open.
//: Side by side they are visibly the alternatives they are, the row above the data stays one row, and
//: whichever pass you pick gets the full width its form needs.
//:
//: BOTH PANES STAY MOUNTED once loaded — the inactive one is hidden, never thrown away — and the
//: strip as a whole is not rebuilt while it is in use. `queryData` runs on every filter change, and a
//: rebuild would wipe a form half filled in, or the progress log of a run still going.
//:
//: `#translate-panel` / `#enrich-panel` survive as the pane ids: app.css hangs each pass's colour off
//: them, and that is the only thing telling you which of the two you are looking at once a form is
//: open and filling the space.
const PASSES = [
  { key: 'translate', id: 'translate-panel', label: 'Translate', load: loadTranslateForm },
  //: "Populate data by AI" said what the machinery does, not what the job is called. What people come
  //: here to do has names — labelling rows, extracting a field out of prose, deriving a feature — and
  //: none of them is "populate". The tab names the job; the tip gives the one example that makes it
  //: concrete, because a category name alone still leaves "yes, but on my table?" unanswered.
  { key: 'enrich', id: 'enrich-panel', label: 'Label with AI', load: loadEnrichForm,
    tip: 'Label rows, pull a field out of text, or derive a new feature — each as a new column '
      + 'filled in row by row by a model on this machine. For example: point it at your description '
      + 'column and ask for “the city named in the text”, and you get a city column beside your '
      + 'data. Your own columns are only read, never changed.' },
];

function renderPassPanels() {
  const strip = $('.passes');
  const src = (window.__sources || []).find((s) => s.id === state.sourceId);
  if (!src) return clearPassPanels();
  strip.classList.remove('hidden');

  const key = state.sourceId + '|' + (state.table || '');
  // Already built for this table — leave it exactly as the user left it. And a pass that just
  // started moved the page onto a working copy of the same data (see `followWorkingCopy`): a new
  // source id, so a new key, but the same form for the same run.
  const keep = strip.firstChild && (strip.dataset.key === key || state.followingCopy);
  // Consumed: the next redraw is an ordinary one and should rebuild normally.
  state.followingCopy = false;
  strip.dataset.key = key;
  if (keep) return;
  buildPassStrip(strip);
}

//: The tab row and the space under it. A tab loads its form the first time it is opened, and clicking
//: the open tab again shuts the space — the collapse the two expanders used to give, kept because the
//: form is tall and the table below it is the reason the page exists.
function buildPassStrip(strip) {
  strip.innerHTML = '';
  const tabs = el('div', { class: 'pass-tabs' });
  const open = el('div', { class: 'pass-open hidden' });
  const panes = {};

  const show = (wanted) => {
    state.openPass = state.openPass === wanted ? null : wanted;
    for (const p of PASSES) {
      panes[p.key].tab.classList.toggle('active', p.key === state.openPass);
      panes[p.key].pane.classList.toggle('hidden', p.key !== state.openPass);
    }
    open.classList.toggle('hidden', !state.openPass);
    if (!state.openPass) return;
    const cur = panes[state.openPass];
    if (cur.loaded) return;
    cur.loaded = true;
    cur.pass.load(cur.pane, state.table);
  };

  for (const p of PASSES) {
    const tab = el('button', { class: 'pass-tab', 'data-pass': p.key,
      onclick: () => show(p.key) }, p.label);
    if (p.tip) {
      const dot = infoDot(p.tip);
      // The dot explains what the pass does; reading the explanation must not open the panel.
      dot.addEventListener('click', (e) => { e.preventDefault(); e.stopPropagation(); });
      tab.append(dot);
    }
    const pane = el('div', { id: p.id, class: 'pass-pane hidden' });
    tabs.append(tab);
    open.append(pane);
    panes[p.key] = { pass: p, tab, pane, loaded: false };
  }
  strip.append(tabs, open);
  state.openPass = null;
}

//: Take the strip away entirely when there is no source to act on. Hidden AND emptied: hidden because
//: an empty strip is a margin's worth of nothing between the charts and the table, which reads as a
//: rendering fault rather than as an absence; emptied because whatever form was in it described a
//: table that is no longer open.
function clearPassPanels() {
  const strip = $('.passes');
  strip.classList.add('hidden');
  strip.innerHTML = '';
  strip.dataset.key = '';
  state.openPass = null;
}

//: A pass never writes to the file you opened — the server takes a working copy first and the new
//: columns land there (`viewer._writable_copy`). So the moment a run starts, the page is looking
//: at the wrong file, and this moves it onto the copy the columns are actually appearing in.
function followWorkingCopy(resp) {
  const moved = resp && resp.source_id;
  if (!moved || moved === state.sourceId) return;
  state.sourceId = moved;
  state.followingCopy = true;
  loadSources();
}

async function loadTranslateForm(body, table) {
  body.innerHTML = '';
  body.append(el('div', { class: 'spinner' }, 'Reading columns…'));
  try {
    const d = await getJSON(`/api/translate/describe?id=${state.sourceId}` +
      (table ? `&table=${encodeURIComponent(table)}` : ''));
    buildTranslateForm(body, d);
  } catch (e) { body.innerHTML = ''; body.append(el('div', { class: 'note warn' }, e.message)); }
}

//: The "i" beside a label. `data-tip` is the text; app.css shows it on hover and on focus, so it
//: is reachable without a mouse and does not need a click handler.
//:
//: `wide` is for the tips that are a list of lines rather than a sentence — newlines in `data-tip`
//: survive in that variant. Use `setTip` when the explanation depends on what is currently selected.
function infoDot(tip, wide = false) {
  const dot = el('span', { class: 'infodot' + (wide ? ' tip-wide' : ''), tabindex: '0',
                           'data-tip': tip, 'aria-label': tip, role: 'note' }, 'i');
  dot.setTip = (text) => { dot.dataset.tip = text; dot.setAttribute('aria-label', text); };
  return dot;
}

//: One line of a checkbox list. The name goes in a span rather than straight into the label because
//: the grid layout (`.checklist.cols`) has to be able to ellipsis it — a bare text node cannot be
//: clipped, so a long column name would widen its grid cell and drag the layout with it.
function checkLine(cb, text) {
  return el('label', { class: 'checkline', title: text }, cb,
    el('span', { class: 'cl-t' }, text));
}

//: ONE QUESTION OF A PASS FORM, in its own outlined block: the heading, the "i" that explains it, and
//: the controls that answer it.
//:
//: Both forms used to be a flat run of `<label>` + control, six of them down a panel in the same grey
//: on the same background — so "which table", "which columns", "into what", "how much of it" and "go"
//: all read as one long single question, and the only thing marking where one ended was a slightly
//: bigger gap. Boxing each one is what makes the form countable: you can see that there are five
//: things to fill in, which of them you have done, and that the buttons at the bottom are not another
//: field. The two passes use the same helper, so a part of one looks like a part of the other.
//:
//: `tip` takes a node as well as a string, for the one dot whose text depends on what is selected
//: (the model picker's — see `buildEnrichForm`).
function part(label, tip, ...kids) {
  const box = el('div', { class: 'part' });
  if (label) {
    const head = el('label', {}, label);
    if (tip) head.append(typeof tip === 'string' ? infoDot(tip) : tip);
    box.append(head);
  }
  for (const kid of kids.flat()) if (kid) box.append(kid);
  return box;
}

function buildTranslateForm(body, d) {
  body.innerHTML = '';
  const info = d.info || {};
  body.append(el('p', { class: 'muted lede' },
    "Chrome's built-in on-device translator — no API key, no per-word cost, and the text never " +
    'leaves this machine.'));

  // Which table gets the new columns. A translation is an ALTER TABLE, so this list is real
  // tables only — never the views the reader's own table picker offers.
  if ((d.tables || []).length > 1) {
    const t = el('select', { onchange: () => loadTranslateForm(body, t.value) });
    for (const name of d.tables) t.append(el('option', { value: name, selected: name === d.table },
      name));
    t.value = d.table;
    body.append(part('Table', null, t));
  }

  if (!info.columns || !info.columns.length) {
    body.append(el('div', { class: 'note info' }, 'This table has no columns to translate.'));
    return;
  }
  // Nothing pre-ticked. `info.suggested` is a prose heuristic, and a translation is a slow,
  // billed-in-minutes pass that writes new columns: guessing three of them for the user means the
  // cost of not reading the list is a translation nobody asked for, while the cost of reading it
  // is one click. The enrich panel still pre-ticks, because there it picks the column a model
  // READS and reading the wrong column writes nothing.
  const chosenCols = new Set();
  // Declared before the checklists so their handlers can call it; filled in below, once the row
  // limit it also has to read exists.
  let pace = { sync() {} };
  // Across the strip, not down it: this list is the tallest thing on the form, and in one narrow
  // column a table with thirty columns hid the last twenty behind a scrollbar. How many across, and
  // the rules drawn between them, are `app.css`'s — see `.checklist.cols`.
  const list = el('div', { class: 'checklist cols' });
  for (const c of info.columns) {
    const cb = el('input', { type: 'checkbox', value: c, checked: chosenCols.has(c) });
    cb.addEventListener('change', () => {
      cb.checked ? chosenCols.add(c) : chosenCols.delete(c);
      pace.sync();
    });
    list.append(checkLine(cb, c));
  }
  body.append(part('Columns to translate',
    'Your column is never overwritten. Each language you tick adds a new column beside '
      + 'it, named <column>__<language> — translating "description" into Japanese writes '
      + 'description__ja, and the original stays exactly as it was.', list));

  // ── INTO ON THE LEFT, THE WHOLE REST OF THE FORM ON THE RIGHT ──
  // "From" and "Into" used to share this row half and half, which read as two equal questions and
  // they are not. The source language answers itself: Chrome detects it, "Detect automatically" is
  // the default, and it is right on every file anybody has opened — so it is a thing to OVERRIDE on
  // the rare occasion detection is wrong, not a thing to fill in. Meanwhile the languages you are
  // translating into are the one choice on this form that cannot be defaulted at all, and they were
  // a fifteen-row scrollbox squeezed into half the strip while a single select sat in the other half.
  //
  // So the target list takes the left half on its own, and EVERYTHING ELSE goes down the right beside
  // it, in the order you meet it: the source override, the estimate, how much of the table to do, then
  // Translate and Stop with the bar and the log under them. The options row and the Run button used to
  // sit full width below both halves, which put the button a language list's height away from the last
  // thing you touched and left the right column ending in blank space. One column now reads as one
  // sequence — pick your languages on the left, work down the right, press Translate at the bottom of
  // it — and the height the language list creates is filled by the form rather than by nothing.
  const toWrap = el('div', { class: 'checklist' });
  const targets = new Set();
  for (const o of d.targets) {
    const cb = el('input', { type: 'checkbox', value: o.code });
    cb.addEventListener('change', () => {
      cb.checked ? targets.add(o.code) : targets.delete(o.code);
      pace.sync();
    });
    toWrap.append(el('label', { class: 'checkline' }, cb, document.createTextNode(' ' + o.name)));
  }

  const fromSel = el('select', {});
  for (const o of d.sources) fromSel.append(el('option', { value: o.code }, o.name));

  const opts = passOptions('Redo cells that already have a translation', () => pace.sync());

  // One cell per language per column per row — the same count `columns.translate_table` denominates
  // its progress bar in, so the estimate and the bar are about the same run.
  pace = paceLine(d.pace, () => (Math.min(info.rows || 0, opts.value() || Infinity)
    * chosenCols.size * targets.size));

  const runner = passRunner('translate', 'Translate', () => {
    if (!chosenCols.size || !targets.size) { toast('Choose a column and a language', true); return null; }
    return { id: state.sourceId, table: d.table, columns: [...chosenCols],
             from: fromSel.value, targets: [...targets], retranslate: opts.redo(),
             limit: opts.value() };
  });

  body.append(el('div', { class: 'row split' },
    el('div', {}, part('Into',
      'One new column per language, per column you ticked above. Two columns into three '
        + 'languages is six new columns — and six times the work, which the estimate accounts for.',
      toWrap)),
    el('div', {},
      part('From',
        'Chrome detects the language of the text itself, which is what "Detect '
          + 'automatically" leaves it to do. Name a language only when detection gets it wrong — on a '
          + 'column of very short values, say, where there is little to go on.', fromSel),
      part('How much of the table', null, opts.node),
      // No heading, because this is the only part of the form that is not a question. The estimate
      // sits inside it rather than up beside the pickers: it is the last thing to read before
      // pressing the button, and it is about the run, not about any one field.
      part(null, null, pace.node, runner))));
}

// ── what a run will cost ─────────────────────────────────────────────────────
//: The line above the Run button that says how much work the form as filled in amounts to, and turns
//: into a warning when the answer stops being a wait and becomes a commitment.
//:
//: It exists because the reader's ceiling and the passes' ceiling are different numbers and the page
//: used to show one Run button for both. `sqlread` and `ingest` made an 800,000-row file open as
//: comfortably as a small one — so a table that is perfectly pleasant to filter, chart and export is
//: also a table nobody can translate, and until this line appeared nothing said so until an hour into
//: the run. See `pace.py`.
//:
//: `cells` is a function, not a number, because everything it counts is still being decided: a column
//: ticked, a language added, a row limit typed. `sync()` is called from each of those.
function paceLine(pace, cells) {
  const node = el('div', {});
  function sync() {
    const n = cells();
    const rate = (pace && pace.cells_per_sec) || 0;
    if (!n || !rate) { node.className = 'hidden'; node.textContent = ''; return; }
    const secs = n / rate;
    const long = secs >= (pace.confirm_after_seconds || Infinity);
    node.className = long ? 'note warn' : 'muted';
    if (!long) node.style.cssText = 'font-size:12px;margin:10px 0 0';
    else node.style.cssText = '';
    // "Roughly", and never a range: this is a projection over a table nobody has read yet, and a
    // cell already filled in is skipped without being translated — so it is an upper bound on the
    // work. Once the run starts, the progress bar reports the rate it is actually going at.
    node.textContent = long
      ? `${fmt(n)} cells — roughly ${humanDuration(secs)} of work at this pass's usual pace. `
        + 'It writes as it goes and Stop keeps everything already filled in, but this will not '
        + 'finish while you wait. Put a row limit on it, see what comes back, then run the rest.'
      : `${fmt(n)} cells — roughly ${humanDuration(secs)}.`;
  }
  sync();
  return { node, sync };
}

//: The "try it on the first N rows" box, on both passes. It is the only answer either of them has to
//: "this table is too big for this", so the panel that can warn about the size has to be the panel
//: that offers the way out — a warning about a six-week run with nothing to do about it is just bad
//: news. A second run skips the cells the first one filled, so a trial is a real head start and not
//: work thrown away.
//: ONE ROW FOR BOTH, and they belong on one row: each answers "how much of the table" — the redo
//: switch decides whether cells that already hold something count, the limit decides how far down the
//: table to go. Stacked, the limit took three lines of its own (a block label, a field, the word
//: "rows") for one number, and read as a section rather than as the qualifier it is.
//:
//: A RULE BETWEEN THEM, drawn by `.passopts` in app.css — `redo | first N rows`, the same divided-row
//: shape the two pass tabs have. On one row with nothing between them the switch's label ran straight
//: into "Try it on the first" and the pair read as one sentence about one thing; they are two
//: independent answers, and the line is what says so.
function passOptions(redoText, onChange) {
  const redo = el('input', { type: 'checkbox' });
  const input = el('input', { type: 'number', min: '1', placeholder: 'all' });
  input.addEventListener('input', onChange);
  const node = el('div', { class: 'passopts' },
    el('label', { class: 'checkline' }, redo, el('span', {}, redoText)),
    // A label, so the words are part of the field: clicking "Try it on the first" puts the cursor in
    // the box, which is how the rest of this form behaves.
    el('label', { class: 'checkline trial' }, el('span', {}, 'Try it on the first'), input,
      el('span', {}, 'rows')),
    infoDot('Both passes cost time per cell, so a full table can run for a very long time. Fill a '
      + 'few hundred rows first, look at what you got, then run the rest — a second run skips the '
      + 'cells already filled in.'));
  return { node, redo: () => redo.checked,
           value: () => (input.value ? Number(input.value) : null) };
}

// ── running a pass ───────────────────────────────────────────────────────────
//: Run / Stop / progress / log, for both passes. `gather` returns the body to POST, or null when
//: the form is not filled in — it is the only part that differs between them.
//:
//: The Stop button is not decoration. Either pass is a commitment made from one button — a model
//: filling 900 rows at two seconds each is half an hour — and the server turns Stop into a break
//: signal the child unwinds through, flushing what it has. So stopping keeps the work done so far,
//: and re-running resumes rather than restarts.
function passRunner(kind, label, gather) {
  const bar = el('div', { class: 'progress' }, el('i'));
  const barText = el('div', { class: 'muted', style: 'font-size:12px' });
  const log = el('div', { class: 'logbox hidden' });
  const stop = el('button', { class: 'btn', disabled: true, onclick: () => {
    stop.disabled = true;
    barText.textContent = 'Stopping…';
    postJSON(`/api/${kind}/stop`).catch((e) => toast(e.message, true));
  } }, 'Stop');
  const go = el('button', { class: 'btn primary', onclick: async () => {
    const body = gather();
    if (!body) return;
    running(true);
    try {
      let r = await postJSON(`/api/${kind}/start`, body);
      // The one irreversible thing either pass can do is overwrite a column that already held
      // something. The server does not decide that on the user's behalf — it asks.
      if (r && r.needs_confirm) {
        if (!window.confirm(r.needs_confirm)) { running(false); return; }
        r = await postJSON(`/api/${kind}/start`, { ...body, confirm: true });
      }
      followWorkingCopy(r);
    } catch (e) { running(false); return toast(e.message, true); }
    poll();
  } }, label);

  function running(on) {
    go.disabled = on;
    stop.disabled = !on;
    if (on) log.classList.remove('hidden');
    // The strip stays on screen through the reload a finished run triggers, because this log is
    // what the reader is watching — see `busy`.
    state.passRunning = on;
  }

  async function poll() {
    let p;
    try { p = await getJSON(`/api/${kind}/progress`); } catch { return; }
    bar.querySelector('i').style.width = Math.round((p.fraction || 0) * 100) + '%';
    barText.textContent = p.text || '';
    if (p.tail && p.tail.length) log.textContent = p.tail.join('\n');
    if (p.running) { setTimeout(poll, 800); return; }
    // 130 is the stop path — the pass was called off and saved its work, which is a success
    // message, not an error one.
    if (p.code === 0 || p.code === 130) {
      const failed = Number((/· (\d+) failed/.exec((p.tail || []).join('\n')) || [])[1] || 0);
      if (failed) toast(`${fmt(failed)} cells failed. Run it again to fill them.`, true);
      else toast(p.code === 0 ? 'Done — the new columns are in the table below.' : p.text);
      // BEFORE `running(false)`, so the run is still marked live while the reload it caused goes
      // through and the log of what just finished is not hidden by it — see `busy`.
      queryData(false);
    } else if (p.code != null) toast(p.text || 'Stopped.', true);
    running(false);
  }

  // A pass survives the panel that started it — switching source and back rebuilds this form
  // while the child process is still running. Pick the run back up rather than showing an idle
  // button that answers "already running" when pressed.
  getJSON(`/api/${kind}/progress`).then((p) => {
    if (p && p.running) { running(true); poll(); }
  }).catch(() => {});

  return el('div', { class: 'runner' }, el('div', { class: 'btn-row' }, go, stop), bar, barText, log);
}

// ── AI enrich panel ──────────────────────────────────────────────────────────
//: The general form of the AI pass: you name a column that does not exist, say in one sentence
//: what belongs in it, and pick which existing columns the model reads to decide. Every rule is
//: one you wrote — nothing here is shipped, because a shipped rule would be a guess about your
//: table dressed up as a suggestion.
async function loadEnrichForm(body, table) {
  body.innerHTML = '';
  body.append(el('div', { class: 'spinner' }, 'Reading columns…'));
  try {
    const d = await getJSON(`/api/enrich/describe?id=${state.sourceId}` +
      (table ? `&table=${encodeURIComponent(table)}` : ''));
    buildEnrichForm(body, d);
  } catch (e) { body.innerHTML = ''; body.append(el('div', { class: 'note warn' }, e.message)); }
}

//: One line of the model picker. A model that is not here yet says so and says how big the
//: download is; one whose size nothing knows says nothing at all rather than "0 MB" — a wrong
//: number about a multi-gigabyte download is worse than an absent one.
function modelOption(m) {
  if (m.installed) return `${m.title}  — ready`;
  return `${m.title}  — not downloaded${m.approx_mb ? ` (${fmt(m.approx_mb)} MB)` : ''}`;
}

function buildEnrichForm(body, d) {
  body.innerHTML = '';
  const info = d.info || {};
  body.append(el('p', { class: 'muted lede' },
    'A model on this machine reads the columns you point it at and writes the columns you '
    + 'describe. Nothing is uploaded and there is no API key.'));

  // ── row 1: which model, download it, stop the run ──
  //: EVERYTHING ABOUT THE MODEL IS ON THE ICON, and nothing about it is on the page. What used to
  //: sit under this row was a paragraph of advice about the model currently picked ("fastest, and
  //: the weakest…") plus an expander naming the folders that were searched for weights — two blocks
  //: of prose between the picker and the actual job, both of which you read once and then scroll
  //: past forever. They are answers to questions ("is this one good enough?", "why does it say my
  //: model is not downloaded?"), so they belong where a question gets asked.
  const dirs = d.model_dirs || [];
  const modelDot = infoDot('', true);
  const models = d.models || [];
  const modelSel = el('select', {});
  for (const m of models) modelSel.append(el('option', { value: m.path }, modelOption(m)));
  if (!models.length) modelSel.append(el('option', { value: '' }, 'No model available'));
  const chosen = () => models.find((m) => m.path === modelSel.value) || null;

  const dl = el('button', { class: 'btn', onclick: () => installModel(chosen(), dl, body, d) },
    'Download');
  const modelRow = el('div', { class: 'row' }, modelSel, dl);
  modelRow.querySelector('select').style.flex = '3';
  dl.style.flex = '1';
  // The dot is passed in rather than made by `part`, because its text changes with the model picked.
  const modelPart = part('Model', modelDot, modelRow);
  body.append(modelPart);

  // Line-per-item, which is why this dot is the `wide` variant: the folder list is a list, and
  // reflowed into a paragraph it stops being readable as paths.
  const modelTip = (m) => {
    const lines = ['Every model this build can load, biggest last — all of them running on your own '
      + 'machine, from a file on your disk.'];
    if (m && m.note) lines.push('', `${m.title}: ${m.note}`);
    if (dirs.length) {
      lines.push('', dirs.length === 1 ? 'Looked for models in:' : 'Looked for models in, in order:');
      for (const dir of dirs) lines.push(`• ${dir.path}${dir.exists ? '' : '  (not found right now)'}`);
      lines.push('', 'Already have weights somewhere else? Add that folder under “AI model folders” '
        + 'on the Settings page and they appear here without being downloaded again.');
    }
    return lines.join('\n');
  };

  // THE RUNTIME, which is not the model: llama.cpp plus its CUDA libraries, and no model will load
  // without it. It used to be installed from an Addons tab that no longer exists, so the panel that
  // needs it asks for it — otherwise the only symptom is every run failing at load time.
  const rt = d.runtime || {};
  if (!rt.importable) {
    const bar = el('div', { class: 'progress hidden' }, el('i'));
    const line = el('div', { class: 'muted', style: 'font-size:12px' });
    const install = el('button', { class: 'btn primary', onclick: async () => {
      install.disabled = true;
      try { await postJSON('/api/addons/install', { key: 'llm' }); }
      catch (e) { install.disabled = false; return toast(e.message, true); }
      follow();
    } }, rt.runtime_ready ? 'Repair the AI runtime' : `Install the AI runtime${d.runtime_mb ? ` (${fmt(d.runtime_mb)} MB)` : ''}`);
    const follow = () => {
      install.disabled = true;
      bar.classList.remove('hidden');
      const tick = async () => {
        if (!bar.isConnected) return;
        let p;
        try { p = await getJSON('/api/addons/progress'); } catch { return; }
        bar.querySelector('i').style.width = Math.round((p.fraction || 0) * 100) + '%';
        line.textContent = p.log || '';
        if (p.running) return setTimeout(tick, 900);
        install.disabled = false;
        if (p.error) return toast(p.error, true);
        toast('AI runtime installed.');
        loadEnrichForm(body, d.table);
      };
      tick();
    };
    // The setup page may have started this download already.
    getJSON('/api/addons/progress').then((p) => { if (p.running) follow(); }).catch(() => {});
    // Inside the Model part, not under it: the runtime is what the model needs in order to load, so
    // the missing-runtime warning belongs in the same box as the picker it makes useless.
    modelPart.append(el('div', { class: 'note warn' },
      rt.runtime_ready
        ? 'The AI runtime is downloaded but will not load: ' + (rt.import_error || 'unknown error')
        : 'The AI runtime is not installed yet. A model cannot run without it.'),
      el('div', { class: 'btn-row', style: 'margin-top:8px' }, install), bar, line);
  }

  // One you already have beats one you would have to wait for, and the model marked default in the
  // catalogue beats an arbitrary first entry.
  const preferred = models.find((m) => m.installed && m.default)
    || models.find((m) => m.installed) || models.find((m) => m.default) || models[0];
  if (preferred) modelSel.value = preferred.path;

  const syncDl = () => {
    const m = chosen();
    dl.disabled = !m || m.installed;
    dl.textContent = !m ? 'Download'
      : m.installed ? 'Installed' : `Download${m.approx_mb ? ` ${fmt(m.approx_mb)} MB` : ''}`;
    modelDot.setTip(modelTip(m));
  };
  modelSel.addEventListener('change', syncDl);
  syncDl();

  // ── which table gets the new column ──
  if ((d.tables || []).length > 1) {
    const t = el('select', { onchange: () => loadEnrichForm(body, t.value) });
    for (const name of d.tables) t.append(el('option', { value: name }, name));
    t.value = d.table;
    body.append(part('Table', null, t));
  }

  if (!info.columns || !info.columns.length) {
    body.append(el('div', { class: 'note info' }, 'This table has no columns to read.'));
    return;
  }

  let pace = { sync() {} };

  // ── STEP 1: what the model reads. Chosen ONCE, for every column it writes. ──
  //: This selection used to be repeated inside every rule, and that was the wrong shape for the
  //: job. Each rule is a different question, but they are all asked of the same row of the same
  //: table — the columns holding the answer are the same set nearly every time. Repeating the list
  //: meant a run that adds three columns made you tick the same boxes three times, in three
  //: scrollboxes, and left the form long enough that "+ Add another column" was below the fold.
  //:
  //: The wire format is unchanged: the server reads `sources` per rule (`enrich.enrich_table`
  //: builds one prompt per rule from its own list), and every rule is simply sent this same list.
  //: So a future per-rule override is an addition here, not a protocol change.
  const picked = new Set((info.suggested || []).slice(0, 1));
  // Same layout as the translate panel's column list, and deliberately the same: both passes open by
  // asking which of your columns they act on, and two different-shaped answers to one question read
  // as two unrelated forms. See `.checklist.cols`.
  const srcList = el('div', { class: 'checklist cols' });
  for (const c of info.columns) {
    const cb = el('input', { type: 'checkbox', value: c, checked: picked.has(c) });
    cb.addEventListener('change', () => {
      cb.checked ? picked.add(c) : picked.delete(c);
      pace.sync();
    });
    srcList.append(checkLine(cb, c));
  }
  body.append(part('Columns the model reads',
    'The existing columns the model is shown, one row at a time. Tick the ones that '
      + 'actually contain the answer and nothing else — everything ticked here is text it has to '
      + 'read again on every single row, so an extra column is an extra cost per row. Your own '
      + 'columns are only ever read; they are never changed.', srcList));

  // ── STEP 2: the columns to write. One instruction each, because each is a different job. ──
  const rulesHost = el('div', { id: 'enrich-rules' });

  const rules = [];
  const renumber = () => rules.forEach((r, i) => r.setIndex(i + 1));
  const addRule = () => {
    const rule = enrichRuleRow(() => {
      const i = rules.indexOf(rule);
      if (i >= 0) rules.splice(i, 1);
      rule.node.remove();
      renumber();
      pace.sync();
    }, () => pace.sync());
    rules.push(rule);
    rulesHost.append(rule.node);
    renumber();
    pace.sync();
    return rule;
  };

  // The "+ Add another" button is INSIDE this part, because it is the only way to a second column and
  // that is a fact about this question rather than a step after it — "where do I add more columns" is
  // what the old preset bar left unanswered. Nothing is offered above it: a starter rule would be an
  // opinion about what this table holds, and this panel does not have one.
  body.append(part('New columns to write',
    'One new column per box below, each with its own instruction — they are separate '
      + 'questions put to the model about the same row, not one instruction split up. Adding a '
      + 'second column doubles the work: every row is read once per column.',
    rulesHost,
    el('div', { class: 'btn-row', style: 'margin-top:8px' },
      el('button', { class: 'btn wide', onclick: () => addRule() }, '+ Add another column'))));

  // One box to begin with, so the form is a thing to fill in rather than an empty area with a
  // button under it.
  addRule();

  // The same row, in the same part, with the same heading over it, as the translate panel's — see
  // `passOptions`. Two passes that ask the same question should not ask it in two shapes.
  const opts = passOptions('Refill cells that already have a value', () => pace.sync());
  body.append(part('How much of the table', null, opts.node));

  // One cell per rule per row — `enrich.enrich_table`'s own denominator. Counted from the rules that
  // are actually complete, so a form half typed prices nothing rather than pricing a run that could
  // not be started. With nothing ticked to read, no rule can run and the cost is zero.
  pace = paceLine(d.pace, () => (picked.size
    ? Math.min(info.rows || 0, opts.value() || Infinity) * rules.filter((r) => r.value()).length
    : 0));

  const runner = passRunner('enrich', 'Run the model', () => {
    const m = chosen();
    if (!m) { toast('No model available', true); return null; }
    if (!m.installed) { toast('Download the model first', true); return null; }
    if (!picked.size) { toast('Tick at least one column for the model to read', true); return null; }
    // Every rule carries the one shared selection. The server has always taken `sources` per rule;
    // this form just no longer asks for it per rule.
    const payload = rules.map((r) => r.value()).filter(Boolean)
      .map((r) => ({ ...r, sources: [...picked] }));
    if (!payload.length) {
      toast('Name a new column and say what goes in it', true);
      return null;
    }
    return { id: state.sourceId, table: d.table, rules: payload, model: m.path,
             redo: opts.redo(), limit: opts.value() };
  });

  // Unlabelled, and last, exactly as on the translate form: the estimate to read, then the button.
  body.append(part(null, null, pace.node, runner));
}

//: ONE new column: its name, and the one sentence that says what goes in it. Always blank — the only
//: thing that ever pre-filled it was a shipped preset, and there are none.
//:
//: What it does NOT hold any more is the list of columns the model reads. That is asked once for the
//: whole form (see `buildEnrichForm`), which is what makes these boxes small enough to read as a
//: numbered list of separate jobs — the point the form has to get across, because a second box is a
//: second pass over every row, not a second field of one instruction.
function enrichRuleRow(onRemove, onChange = () => {}) {
  const name = el('input', { type: 'text', placeholder: 'new column name — e.g. city' });
  const instruction = el('textarea', { rows: '2',
    placeholder: 'What belongs in this column? e.g. "the city named in the text, or empty"' });
  // A rule counts towards the estimate only once it is complete enough to run (see `value` below),
  // so every field that can complete it has to say when it changed.
  name.addEventListener('input', onChange);
  instruction.addEventListener('input', onChange);

  const num = el('span', { class: 'rule-n' }, '1');
  const node = el('div', { class: 'rule' },
    el('div', { class: 'rule-head' }, num, name,
      el('button', { class: 'linkbtn', onclick: onRemove }, 'remove')),
    el('div', { class: 'muted', style: 'font-size:11px;margin:8px 0 0' },
      'what to write in it, in one sentence'),
    instruction);

  return {
    node,
    setIndex(i) { num.textContent = String(i); },
    value() {
      const column = name.value.trim();
      const text = instruction.value.trim();
      if (!column || !text) return null;
      return { column, instruction: text };
    },
  };
}

//: Downloading a model is the addon install that already exists — same endpoint, same progress,
//: reached from where you needed the model rather than from the Addons page you would have had to
//: know about first.
async function installModel(model, button, body, d) {
  if (!model || !model.addon) {
    return toast('That model was added by hand — nothing to download.', true);
  }
  button.disabled = true;
  // `component` names WHICH model. Without it the server installs the addon's default set, so
  // picking "Gemma 2 9B" and pressing Download would fetch the 1.5B and report success.
  try { await postJSON('/api/addons/install', { key: model.addon, component: model.key }); }
  catch (e) { button.disabled = false; return toast(e.message, true); }

  const tick = async () => {
    let p;
    try { p = await getJSON('/api/addons/progress'); } catch { return; }
    button.textContent = `Downloading ${Math.round((p.fraction || 0) * 100)}%`;
    if (p.running) return setTimeout(tick, 900);
    if (p.error) { button.disabled = false; button.textContent = 'Download'; return toast(p.error, true); }
    toast('Model ready.');
    loadEnrichForm(body, d.table);   // redraw so the picker says "Installed"
  };
  tick();
}

// ═══════════════════════════════════════════════════════════════════════════
//  SETTINGS PAGE
// ═══════════════════════════════════════════════════════════════════════════
//: What an extension's script is given to work with. `settingsCards` are functions that draw a card
//: on this page; see extensions.py.
window.Rowsetta = { el, getJSON, postJSON, toast, settingsCards: [] };

async function loadHome() {
  const host = $('#settings-panel');
  let d;
  try { d = await getJSON('/api/settings'); }
  catch (e) { host.replaceChildren(el('div', { class: 'note err' }, e.message)); return; }
  host.replaceChildren();
  renderPaths(host, d);
  for (const card of window.Rowsetta.settingsCards) await card(host);
  host.append(el('p', { class: 'muted', style: 'font-size:12px;margin-top:12px' }, ...aboutLinks(d)));
}

const aboutLinks = (d) => [
  `Rowsetta ${d.version}, free and open source · `,
  el('a', { href: d.source_url, target: '_blank', rel: 'noreferrer' }, 'Source code'), ' · ',
  el('a', { href: d.site, target: '_blank', rel: 'noreferrer' }, 'Website')];

//: Where to look for model files the user already has.
function renderPaths(host, d) {
  // Extra model folders. One per line, because a path is allowed to contain almost anything and a
  // comma-separated list of Windows paths is a guessing game.
  const modelDirs = el('textarea', { rows: '3', value: d.values.model_dirs || '',
    placeholder: 'D:\\LMStudio\\models\n(one folder per line — Rowsetta’s own is always searched)' });

  const save = el('button', { class: 'btn primary', onclick: async () => {
    save.disabled = true;
    try {
      await postJSON('/api/settings', { model_dirs: modelDirs.value });
      toast('Saved.');
      loadHome();
    } catch (e) { save.disabled = false; toast(e.message, true); }
  } }, 'Save folders');

  const searched = el('ul', { style: 'margin:6px 0 0' });
  for (const dir of d.searched_model_dirs || []) {
    searched.append(el('li', { class: 'muted', style: 'font-size:12px' },
      el('code', {}, dir.path),
      document.createTextNode(dir.own ? ' — downloaded by Rowsetta'
        : dir.exists ? ' — yours' : ' — not found right now')));
  }

  host.append(el('div', { class: 'card' },
    el('h3', { style: 'margin-top:0' }, 'AI model folders'),
    el('label', {}, 'Extra folders to find AI models in',
      infoDot('Rowsetta looks for .gguf model files in its own download folder first, then in '
        + 'these. Point it at a library you already have — LM Studio, llama.cpp, anything — and '
        + 'those models appear in the AI panel without being downloaded again. Read-only folders '
        + 'are fine.')),
    modelDirs,
    el('p', { class: 'muted', style: 'font-size:12px;margin:6px 0 0' }, 'Searched, in order:'),
    searched,
    el('div', { style: 'margin-top:12px' }, save)));
}

// ═══════════════════════════════════════════════════════════════════════════
//  SETUP
// ═══════════════════════════════════════════════════════════════════════════
//: First run: Chrome, then an AI model. This half only draws and polls; `gate.py` decides.

const GATE_MARK = { wait: '○', run: '◐', ok: '✓', fail: '!', ask: '?', skip: '–' };
const GATE_POLL_MS = 700;
let gateTimer = null;
let appStarted = false;

function showGate() {
  document.body.classList.add('gated');
  if (gateTimer === null) pollGate();
}

async function pollGate() {
  clearTimeout(gateTimer);
  let d;
  try {
    d = await getJSON('/api/gate');
  } catch (e) {
    // The gate's own endpoint failing is the server going away under us — the one state this page
    // cannot fix and must not spin silently on.
    renderGateError(e.message);
    gateTimer = setTimeout(pollGate, 2000);
    return;
  }
  renderGate(d);
  if (d.open) {
    gateTimer = null;
    document.body.classList.remove('gated');
    enterApp();
    return;
  }
  gateTimer = setTimeout(pollGate, GATE_POLL_MS);
}

function renderGateError(msg) {
  $('#gate-hint').textContent = msg + ' — retrying.';
}

function renderGate(d) {
  const steps = $('#gate-steps');
  steps.innerHTML = '';
  for (const s of d.steps) {
    steps.append(el('li', { class: `gate-step ${s.state}` },
      el('span', { class: 'mark' }, GATE_MARK[s.state] || '○'),
      el('span', { class: 'name' }, s.label),
      el('span', { class: 'detail' }, s.detail)));
  }

  const running = d.steps.find((s) => s.state === 'run' && s.progress != null);
  const bar = $('.gate-progress');
  bar.classList.toggle('hidden', !running);
  if (running) $('.gate-progress > i').style.width = `${Math.round(running.progress * 100)}%`;

  $('#gate-hint').textContent = d.hint || '';

  renderSetupChoice(d);

  const links = $('#gate-links');
  links.innerHTML = '';
  links.append(...aboutLinks(d));
}

//: WHAT THERE IS TO DECIDE NOW: the first step that is asking, or that failed. Redrawn only when that
//: changes, because this runs on every poll and a redraw would throw away the model just picked.
let setupKey = '';
function renderSetupChoice(d) {
  const step = d.steps.find((s) => s.state === 'ask' || s.state === 'fail'
    || (s.key === 'ai' && s.state === 'run' && s.progress != null));
  const key = step ? `${step.key}:${step.state}` : '';
  if (key === setupKey) return;
  setupKey = key;
  const actions = $('#gate-actions'), list = $('#gate-models');
  actions.replaceChildren();
  list.replaceChildren();
  if (!step) return;

  const btn = (label, onclick, primary) =>
    el('button', { class: 'btn' + (primary ? ' primary' : ''), onclick }, label);
  const send = (path, body) => async (ev) => {
    ev.target.disabled = true;
    try { renderGate(await postJSON(path, body && body())); }
    catch (e) { ev.target.disabled = false; toast(e.message, true); }
  };
  const finish = send('/api/gate/finish');

  if (step.key === 'chrome') {
    actions.append(
      el('a', { class: 'btn primary', href: d.chrome_url, target: '_blank', rel: 'noreferrer',
                style: 'text-align:center' }, 'Download Chrome'),
      btn('Skip', send('/api/gate/chrome/skip')));
    return;
  }
  if (step.state === 'run') { actions.append(btn('Start now', finish, true)); return; }

  const ai = d.ai || {};
  if ((ai.blocked || []).length) {
    list.append(el('div', { class: 'note warn' }, ai.blocked[0]),
      el('p', { class: 'muted', style: 'font-size:12px' }, 'Translation works without it.'));
    actions.append(btn('Continue', finish, true));
    return;
  }
  const box = el('div', { class: 'model-list', role: 'radiogroup', 'aria-label': 'AI model' });
  for (const m of ai.models || []) {
    box.append(el('label', { class: 'model-pick' },
      el('input', { type: 'radio', name: 'ai-model', value: m.key, checked: m.default && 'checked' }),
      el('span', { class: 'about' }, el('span', { class: 'title' }, m.title),
        el('span', { class: 'why' }, m.note)),
      el('span', { class: 'size' }, m.installed ? 'On this PC' : `${fmt(m.approx_mb)} MB`)));
  }
  list.append(box);
  if (ai.runtime_mb) list.append(el('p', { class: 'muted', style: 'font-size:12px;margin:8px 0 0' },
    `Plus ${fmt(ai.runtime_mb)} MB, once, for the software that runs it.`));
  actions.append(
    btn(step.state === 'fail' ? 'Try again' : 'Download and continue', send('/api/gate/ai',
      () => ({ model: (box.querySelector('input:checked') || {}).value })), true),
    btn('Skip', finish));
}

// ── boot ─────────────────────────────────────────────────────────────────────
//: Setup first, then the app, built once.
async function enterApp() {
  if (appStarted) return;
  appStarted = true;
  try {
    const { extensions } = await getJSON('/api/bootstrap');
    for (const name of extensions || [])
      document.head.append(el('script',
        { src: `/api/ext/${name}/script?t=${encodeURIComponent(TOKEN)}` }));
  } catch { /* extensions are optional */ }
  showPage('data');
}

showGate();
