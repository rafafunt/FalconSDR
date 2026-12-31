// "Recordings": the library on the server - browse by frequency/band/language,
// search transcripts, play with a seekable waveform, edit transcripts, and
// favorite/transcribe/delete one or many.
import {
  LANGUAGE_NAMES, api, carrierHz, copyText, fmtChannel, confirmDialog, debounce, errorToast, fmtBytes, fmtDate, fmtDateShort, fmtDuration, fmtKhz, fmtTime,
  formDialog, h, icon, modal, mount, prefs, qs, qualityBadge, select, seg, slider, t, toast, toggle,
} from '../core.js';
import { liveAudio, makeLoudnessChain } from '../live-audio.js';
import { S, cfg, on, patchConfig } from '../state.js';
import { saveFrequencyDialog } from './bands.js';

const PAGE = 100;
const PLAY_RATES = [0.75, 1, 1.25, 1.5, 2];
const VALID_RANGES = new Set(['all', '30m', '1h', 'today', '24h', '7d', '30d', 'day', 'custom']);
const VALID_SORTS = new Set(['new', 'old', 'quality', 'worst', 'long']);
const VALID_CONTENT = new Set(['', 'transcript', 'no_transcript', 'note', 'speech', 'noise']);
const isIsoDay = (s) => /^\d{4}-\d\d-\d\d$/.test(s || '');

function readPlayRate() {
  const v = parseFloat(localStorage.getItem('playRate') || '1');
  return PLAY_RATES.includes(v) ? v : 1;
}

// Kept across visits to the tab.
const F = {
  mode: 'frequencies', sel: [], q: '', range: 'all', from: '', to: '', day: '', minq: 0, content: '', mindur: 0, sort: 'new', page: 1,
  facetSort: 'count', facetQ: '', autoNext: localStorage.getItem('autonext') !== '0', playRate: readPlayRate(),
};

function fmtLocalInput(d, utc) {
  const pad = (n) => String(n).padStart(2, '0');
  const y = utc ? d.getUTCFullYear() : d.getFullYear();
  const m = (utc ? d.getUTCMonth() : d.getMonth()) + 1;
  const day = utc ? d.getUTCDate() : d.getDate();
  const hh = utc ? d.getUTCHours() : d.getHours();
  const mm = utc ? d.getUTCMinutes() : d.getMinutes();
  return `${y}-${pad(m)}-${pad(day)}T${pad(hh)}:${pad(mm)}`;
}

function parseInputTs(val, utc, endOfMinute = false) {
  if (!val) return undefined;
  const d = new Date(utc ? `${val}Z` : val);
  if (Number.isNaN(d.getTime())) return undefined;
  const base = d.getTime() / 1000;
  return endOfMinute && val.length === 16 ? base + 59.999 : base;
}

function rangeSince(range) {
  const now = Date.now() / 1000;
  if (range === 'custom') return parseInputTs(F.from, prefs.utc, false);
  if (range === 'day') return parseInputTs(F.day && `${F.day}T00:00`, prefs.utc);
  if (range === 'today') { const d = new Date(); d.setHours(0, 0, 0, 0); return d.getTime() / 1000; }
  return { '30m': now - 1800, '1h': now - 3600, '24h': now - 86400, '7d': now - 7 * 86400, '30d': now - 30 * 86400 }[range];
}

function rangeUntil(range) {
  if (range === 'day') return parseInputTs(F.day && `${F.day}T23:59`, prefs.utc, true);
  return range === 'custom' ? parseInputTs(F.to, prefs.utc, true) : undefined;
}

// Flight replays only make sense for aircraft voice: civil airband and NATO military UHF.
const isAviation = (khz) => (khz >= 118000 && khz <= 138000) || (khz >= 225000 && khz <= 400000);

const freqHz = (x) => (x.freq_hz !== undefined ? x.freq_hz : x.freq_khz * 1000);

function freqLabel(item) {
  return item.manual ? t('Manual recording') : `${fmtChannel(freqHz(item))} MHz`;
}

export function transcriptStatus(tr, queued) {
  if (!tr) return queued ? t('Waiting for transcription…') : t('Not transcribed yet');
  return {
    no_speech: t('No speech detected (just noise)'), skipped_short: t('Too short to transcribe'),
    error: t('Transcription failed - try again'),
  }[tr.status] || '';
}

function hashForFilters() {
  return '#/recordings' + qs({
    sel: F.sel,
    q: F.q.trim(),
    range: F.range !== 'all' ? F.range : '',
    from: F.range === 'custom' ? F.from : '',
    to: F.range === 'custom' ? F.to : '',
    day: F.range === 'day' ? F.day : '',
    minq: F.minq || '',
    content: F.content || '',
    mindur: F.mindur || '',
    sort: F.sort !== 'new' ? F.sort : '',
    page: F.page > 1 ? String(F.page) : '',
  });
}

function applyHashFilters(hash) {
  const raw = hash.includes('?') ? hash.slice(hash.indexOf('?') + 1) : '';
  if (!raw) return false;
  const p = new URLSearchParams(raw);
  if (p.has('play')) return false;
  const sel = p.getAll('sel').filter(Boolean);
  const q = p.get('q') || '';
  const day = isIsoDay(p.get('day')) ? p.get('day') : '';
  const from = p.get('from') || '';
  const to = p.get('to') || '';
  let range = p.get('range') || '';
  if (!VALID_RANGES.has(range)) range = day ? 'day' : (from || to) ? 'custom' : 'all';
  const minq = Math.max(0, Math.min(100, Math.round((+p.get('minq') || 0) / 5) * 5));
  const rawContent = p.get('content') || '';
  const content = VALID_CONTENT.has(rawContent) ? rawContent : '';
  const mindur = [2, 5, 15].includes(+p.get('mindur')) ? +p.get('mindur') : 0;
  const sort = VALID_SORTS.has(p.get('sort')) ? p.get('sort') : 'new';
  const page = Math.max(1, parseInt(p.get('page') || '1', 10) || 1);
  Object.assign(F, { sel, q, range, from, to, day, minq, content, mindur, sort, page });
  if (sel.length === 1) {
    F.mode = sel[0].startsWith('band:') ? 'bands' : sel[0].startsWith('lang:') ? 'languages' : 'frequencies';
  }
  return true;
}

function pageNumbers(cur, totalPages) {
  if (totalPages <= 7) return Array.from({ length: totalPages }, (_, i) => i + 1);
  const out = [1];
  const lo = Math.max(2, cur - 1);
  const hi = Math.min(totalPages - 1, cur + 1);
  if (lo > 2) out.push('…');
  for (let p = lo; p <= hi; p += 1) out.push(p);
  if (hi < totalPages - 1) out.push('…');
  out.push(totalPages);
  return out;
}

export function recordingsView(root, hash = location.hash) {
  const offs = [];
  const resetFilters = () => Object.assign(F, { sel: [], q: '', range: 'all', from: '', to: '', day: '', minq: 0, content: '', mindur: 0, sort: 'new', page: 1 });
  // #/recordings?play=<id>: a notification's "listen" link - this recording, at the top of an unfiltered list.
  const playId = (hash.match(/[?&]play=([^&]+)/) || [])[1];
  if (playId) {
    resetFilters();
    history.replaceState({ recFilters: true }, '', '#/recordings');
  } else {
    const preset = JSON.parse(sessionStorage.getItem('openRecordings') || 'null');  // from Statistics: the same scope and time, no older filters
    if (preset) {
      const { sel, from, day, to } = preset;
      Object.assign(F, { sel: sel ? [sel] : [], q: '', minq: 0, content: '', mindur: 0, page: 1, range: day ? 'day' : (from || to) ? 'custom' : 'all', day: day || '',
        from: from ? `${from.slice(0, 10)}T${from.slice(11) || '00:00'}`.slice(0, 16) : '',
        to: to ? `${to.slice(0, 10)}T${to.slice(11) || '23:59'}`.slice(0, 16) : '' });
      F.mode = sel && sel.startsWith('band:') ? 'bands' : sel && sel.startsWith('lang:') ? 'languages' : 'frequencies';
      sessionStorage.removeItem('openRecordings');
      history.replaceState({ recFilters: true }, '', hashForFilters());
    } else if (applyHashFilters(hash)) {
      history.replaceState({ recFilters: true }, '', hashForFilters());
    } else if (history.state && history.state.recFilters) {
      // Browser Back/Forward landed on an unfiltered #/recordings entry we pushed earlier.
      resetFilters();
    } else {
      history.replaceState({ recFilters: true }, '', hashForFilters());
    }
  }

  let items = [], total = 0, paging = false, loadSeq = 0, current = null, selected = new Set(), facets = null, anchor = null, lastRes = null;
  let dead = false;
  let playerExpanded = false;
  const audio = new Audio();
  audio.preload = 'metadata';

  function syncUrl(push = false) {
    const next = hashForFilters();
    if (next === location.hash && history.state && history.state.recFilters) return;
    if (push && next !== location.hash) history.pushState({ recFilters: true }, '', next);
    else history.replaceState({ recFilters: true }, '', next);
  }

  // ---------------------------------------------------------- layout
  const facetList = h('div.list');
  const facetSearch = h('input', { type: 'search', placeholder: t('Filter…'), value: F.facetQ, 'aria-label': t('Filter frequencies'), oninput: (e) => { F.facetQ = e.target.value; renderFacets(); } });
  const aside = h('aside.card',
    seg([['frequencies', t('Frequencies')], ['bands', t('Bands')], ['languages', t('Languages')]], F.mode, (v) => { F.mode = v; renderFacets(); }),
    h('div.row', h('div.grow', facetSearch), select([['count', t('Most')], ['recent', t('Latest')], ['freq', t('A–Z')], ['quality', t('Best')]], F.facetSort, (v) => { F.facetSort = v; renderFacets(); }, { style: { width: 'auto' }, 'aria-label': t('Sort list') })),
    facetList);

  // On phones / narrow screens (< 980px), the facet sidebar collapses behind a toggle button so the list starts on screen.
  const facetToggleBadge = h('span.chip.accent.hidden');
  const facetToggleBtn = h('button.ghost.facet-toggle', {
    'aria-expanded': 'false',
    onclick: () => {
      const open = aside.classList.toggle('open');
      facetToggleBtn.setAttribute('aria-expanded', String(open));
    },
  }, icon('filter'), t('Frequencies & bands'), facetToggleBadge);

  const onFilterChange = (push = false) => { F.page = 1; syncUrl(push); reload(); };
  const search = h('input', { type: 'search', placeholder: t('Search frequency, name, date, transcript or note…'), value: F.q, oninput: debounce((e) => { if (dead) return; F.q = e.target.value; onFilterChange(false); }, 300) });
  const fromIn = h('input', { type: 'datetime-local', value: F.from, 'aria-label': t('From'), onchange: (e) => { F.from = e.target.value; onFilterChange(true); } });
  const toIn = h('input', { type: 'datetime-local', value: F.to, 'aria-label': t('To'), onchange: (e) => { F.to = e.target.value; onFilterChange(true); } });
  const customRange = h('div.row.wrap.small.range-custom', { class: F.range === 'custom' ? '' : 'hidden' },
    h('label.row', h('span.muted', t('From')), fromIn),
    h('label.row', h('span.muted', t('To')), toIn));
  // One day from a calendar, with arrows to its neighbours.
  const dayIn = h('input', { type: 'date', value: F.day, 'aria-label': t('Day'), onchange: (e) => { F.day = e.target.value; onFilterChange(true); } });
  const moveDay = (by) => {
    const d = new Date(`${F.day || fmtLocalInput(new Date(), prefs.utc).slice(0, 10)}T12:00Z`);
    d.setUTCDate(d.getUTCDate() + by);
    F.day = d.toISOString().slice(0, 10);
    dayIn.value = F.day;
    onFilterChange(true);
  };
  const oneDay = h('div.row.wrap.small.range-custom', { class: F.range === 'day' ? '' : 'hidden' },
    h('button.ghost', { title: t('Previous day'), onclick: () => moveDay(-1) }, icon('prev')), dayIn,
    h('button.ghost', { title: t('Next day'), onclick: () => moveDay(1) }, icon('next')));
  const RANGE_OPTIONS = () => [
    ['all', t('Any time')],
    ['30m', t('Last 30 minutes')],
    ['1h', t('Last hour')],
    ['today', t('Today')],
    ['24h', t('Last 24 h')],
    ['7d', t('Last 7 days')],
    ['30d', t('Last 30 days')],
    ['day', t('Choose a day…')],
    ['custom', t('From – to…')],
  ];
  const rangeSel = select(RANGE_OPTIONS(), F.range, (v) => {
    F.range = v;
    if (v === 'custom' && !F.from && !F.to) {
      const now = new Date();
      F.from = fmtLocalInput(new Date(now.getTime() - 3600_000), prefs.utc);
      F.to = fmtLocalInput(now, prefs.utc);
      fromIn.value = F.from;
      toIn.value = F.to;
    }
    if (v === 'day' && !F.day) {
      F.day = fmtLocalInput(new Date(), prefs.utc).slice(0, 10);
      dayIn.value = F.day;
    }
    customRange.classList.toggle('hidden', v !== 'custom');
    oneDay.classList.toggle('hidden', v !== 'day');
    onFilterChange(true);
  }, { 'aria-label': t('Time range') });
  const CONTENT_OPTIONS = () => [
    ['', t('All content')],
    ['transcript', t('With transcript')],
    ['no_transcript', t('Without transcript')],
    ['note', t('With note')],
    ['speech', t('Speech only')],
    ['noise', t('Noise only')],
  ];
  const MINDUR_OPTIONS = () => [
    ['0', t('Any length')],
    ['2', '≥ 2 s'],
    ['5', '≥ 5 s'],
    ['15', '≥ 15 s'],
  ];
  const contentSel = select(CONTENT_OPTIONS(), F.content, (v) => { F.content = v; onFilterChange(true); }, { 'aria-label': t('Content') });
  const minDurSel = select(MINDUR_OPTIONS(), String(F.mindur || 0), (v) => { F.mindur = +v || 0; onFilterChange(true); }, { 'aria-label': t('Length') });
  const minqSlider = slider({ name: t('Quality'), min: 0, max: 100, step: 5, value: F.minq, format: (v) => (+v ? `${v}+` : t('Any quality')), oninput: debounce((v) => { if (dead) return; F.minq = v; onFilterChange(false); }, 300) });
  const sortSel = select([['new', t('Newest first')], ['old', t('Oldest first')], ['quality', t('Best quality')], ['worst', t('Lowest quality')], ['long', t('Longest')]], F.sort, (v) => { F.sort = v; onFilterChange(false); }, { 'aria-label': t('Sort') });
  const toolbar = h('div.toolbar',
    h('div.search', icon('search'), search),
    rangeSel,
    contentSel,
    minDurSel,
    h('div.minq', minqSlider),
    sortSel);
  const activeFilters = h('div.row.wrap.active-filters.hidden');
  const statusLine = h('div.row.wrap.small.muted');
  const recordingNow = h('div.row.wrap.small.hidden');
  const freshNotice = h('div.row.wrap.fresh-notice.hidden');
  const bulk = h('div.bulk.hidden');
  const list = h('div.rec-list');
  const pager = h('nav.pager.hidden', { 'aria-label': t('Pages') });
  const player = h('div.player.hidden');
  const main = h('section.card', toolbar, customRange, oneDay, activeFilters, statusLine, recordingNow, freshNotice, bulk, list, pager, player);

  mount(root, h('div.page', h('div.page-head', h('h1', t('Recordings')), facetToggleBtn), h('div.library', aside, main)));

  if (playId) {
    api.get('/api/library/item' + qs({ id: decodeURIComponent(playId) }))
      .then((it) => { if (dead || !document.contains(list)) return; if (!list.querySelector(`.rec[data-id="${CSS.escape(it.id)}"]`)) list.prepend(row(it)); open(it); })
      .catch(() => toast(t('This recording is no longer in the library.')));
  }

  // ---------------------------------------------------------- active filter chips
  function selLabel(key) {
    if (key === 'fav') return `★ ${t('Favorites')}`;
    if (key.startsWith('freq:')) {
      const khz = parseFloat(key.slice(5));
      const f = facets && facets.frequencies.find((x) => x.key === key);
      const hz = f ? freqHz(f) : Math.round(khz * 1000);
      if (!hz) return t('Manual recording');
      return f && f.name ? `${fmtChannel(hz)} MHz · ${f.name}` : `${fmtChannel(hz)} MHz`;
    }
    if (key.startsWith('band:')) {
      const b = facets && facets.bands.find((x) => x.key === key);
      return b ? t(b.label) : key.slice(5);
    }
    if (key.startsWith('lang:')) return key.length > 5 ? (LANGUAGE_NAMES[key.slice(5)] || key.slice(5).toUpperCase()) : t('(no transcript)');
    return key;
  }

  function hasFilters() {
    return !!(F.sel.length || F.q.trim() || F.range !== 'all' || F.minq > 0 || F.content || F.mindur > 0);
  }

  function clearAllFilters() {
    Object.assign(F, { sel: [], q: '', range: 'all', from: '', to: '', day: '', minq: 0, content: '', mindur: 0, page: 1 });
    search.value = '';
    rangeSel.value = 'all';
    contentSel.value = '';
    minDurSel.value = '0';
    fromIn.value = '';
    toIn.value = '';
    dayIn.value = '';
    customRange.classList.add('hidden');
    oneDay.classList.add('hidden');
    minqSlider.set(0);
    renderFacets();
    syncUrl(true);
    reload();
  }

  function renderActiveFilters() {
    facetToggleBadge.classList.toggle('hidden', !F.sel.length);
    if (F.sel.length) facetToggleBadge.textContent = String(F.sel.length);
    const chips = [];
    const chip = (label, onRemove) => h('button.filter-chip', { type: 'button', title: t('Remove filter'), onclick: onRemove },
      h('span', label), icon('x'));
    for (const key of F.sel) {
      chips.push(chip(selLabel(key), () => {
        F.sel = F.sel.filter((k) => k !== key);
        renderFacets();
        onFilterChange(true);
      }));
    }
    if (F.q.trim()) {
      chips.push(chip(`“${F.q.trim()}”`, () => { F.q = ''; search.value = ''; onFilterChange(false); }));
    }
    if (F.range !== 'all') {
      const rlabel = F.range === 'day' && F.day ? F.day
        : F.range === 'custom' ? [F.from.replace('T', ' '), F.to.replace('T', ' ')].filter(Boolean).join(' – ') || t('From – to…')
          : (RANGE_OPTIONS().find(([v]) => v === F.range) || [0, F.range])[1];
      chips.push(chip(rlabel, () => {
        F.range = 'all'; rangeSel.value = 'all';
        customRange.classList.add('hidden'); oneDay.classList.add('hidden');
        onFilterChange(true);
      }));
    }
    if (F.minq > 0) {
      chips.push(chip(t('Quality {v}+', { v: F.minq }), () => { F.minq = 0; minqSlider.set(0); onFilterChange(false); }));
    }
    if (F.content) {
      const clabel = (CONTENT_OPTIONS().find(([v]) => v === F.content) || [0, F.content])[1];
      chips.push(chip(clabel, () => { F.content = ''; contentSel.value = ''; onFilterChange(true); }));
    }
    if (F.mindur > 0) {
      chips.push(chip(`≥ ${F.mindur} s`, () => { F.mindur = 0; minDurSel.value = '0'; onFilterChange(true); }));
    }
    activeFilters.classList.toggle('hidden', !chips.length);
    if (chips.length) {
      mount(activeFilters, ...chips,
        h('button.ghost.small', { onclick: clearAllFilters }, t('Clear filters')));
    }
  }

  // ---------------------------------------------------------- data
  function params(extra = {}) {
    return { sel: F.sel, q: F.q, since: rangeSince(F.range), until: rangeUntil(F.range), minq: F.minq || '', content: F.content || '', mindur: F.mindur || '', ...extra };
  }

  async function goToPage(p, openEdge = null) {
    const totalPages = Math.max(1, Math.ceil(total / PAGE));
    const clamped = Math.max(1, Math.min(totalPages, Math.round(p)));
    if (clamped === F.page && !openEdge) return;
    F.page = clamped;
    freshNotice.classList.add('hidden');
    syncUrl(true);
    if (!(await reload(true)) || dead || !items.length) return;
    if (openEdge === 'first') open(items[0]);
    else if (openEdge === 'last') open(items[items.length - 1]);
  }

  function renderPager() {
    const totalPages = Math.max(1, Math.ceil(total / PAGE));
    pager.classList.toggle('hidden', totalPages <= 1);
    if (totalPages <= 1) return;
    const nums = pageNumbers(F.page, totalPages).map((n) => (n === '…'
      ? h('span.pager-gap.muted', '…')
      : h('button', {
        class: n === F.page ? 'primary' : 'ghost',
        'aria-current': n === F.page ? 'page' : null,
        onclick: () => goToPage(n),
      }, String(n))));
    const jumpMobile = h('button.ghost.pager-jump.narrow-only', {
      onclick: async () => {
        const v = await formDialog(t('Go to page'), [
          { key: 'page', label: t('Page (1–{max})', { max: totalPages.toLocaleString() }), type: 'number', value: F.page },
        ], t('Go'));
        if (v && v.page >= 1) goToPage(v.page);
      },
    }, t('Page {p} of {total}', { p: F.page.toLocaleString(), total: totalPages.toLocaleString() }));
    mount(pager,
      h('button.ghost', { disabled: F.page <= 1, onclick: () => goToPage(F.page - 1) }, icon('prev'), h('span.lbl', t('Previous'))),
      h('div.pager-nums.wide-only', ...nums),
      jumpMobile,
      h('button.ghost', { disabled: F.page >= totalPages, onclick: () => goToPage(F.page + 1) }, h('span.lbl', t('Next')), icon('next')));
  }

  async function reload(scrollTop = false) {
    renderActiveFilters();
    freshNotice.classList.add('hidden');
    anchor = null;
    selected.clear();
    renderBulk();
    if (!items.length && !lastRes) list.replaceChildren(h('div.empty', t('Loading…')));
    else list.classList.add('stale');
    return load(scrollTop);
  }

  async function load(scrollTop = false) {
    const seq = ++loadSeq;
    const offset = (F.page - 1) * PAGE;
    paging = true;
    try {
      const res = await api.get('/api/library' + qs(params({ sort: F.sort, offset, limit: PAGE })));
      if (dead || seq !== loadSeq) return false;
      const totalPages = Math.max(1, Math.ceil(res.total / PAGE));
      if (F.page > totalPages) {
        F.page = totalPages;
        syncUrl(false);
        paging = false;
        return load(scrollTop);
      }
      list.classList.remove('stale');
      items = res.items;
      total = res.total;
      list.replaceChildren(...items.map((it) => row(it)));
      if (!items.length) {
        list.replaceChildren(h('div.empty', icon('library'),
          h('div', hasFilters() ? t('Nothing matches these filters.') : t('No recordings yet. They appear here as soon as a transmission ends.')),
          hasFilters() ? h('button.ghost', { onclick: clearAllFilters }, t('Clear filters')) : null));
      }
      lastRes = res;
      renderStatus();
      renderPager();
      renderBulk();
      if (scrollTop) {
        const scroller = root.closest('main');
        if (scroller) scroller.scrollTo({ top: 0, behavior: 'smooth' });
      }
      return true;
    } catch (e) {
      if (!dead && seq === loadSeq) { list.classList.remove('stale'); errorToast(e); }
      return false;
    } finally {
      if (seq === loadSeq) paging = false;
    }
  }

  function renderStatus() {
    const res = lastRes;
    if (!res) return;
    const csvHref = '/api/library/csv' + qs(params({ sort: F.sort, utc: prefs.utc ? '1' : '0' }));
    mount(statusLine,
      h('span', t('{n} recordings', { n: total.toLocaleString() })), '·', h('span', fmtBytes(res.total_bytes)),
      res.pending ? h('span.chip.accent', t('{n} waiting for transcription', { n: res.pending.toLocaleString() })) : null,
      total ? h('a.btn.ghost.small', { href: csvHref, title: t('Export the current list as CSV') }, icon('download'), ' ', t('Export CSV')) : null,
      h('span.spacer'),
      toggle(t('Auto-transcribe'), cfg().transcription.enabled, (v) => patchConfig({ transcription: { enabled: v } })),
      toggle(t('UTC'), prefs.utc, (v) => { prefs.utc = v; reload(); }),
      toggle(t('Auto-play next'), F.autoNext, (v) => { F.autoNext = v; localStorage.setItem('autonext', v ? '1' : '0'); }));
  }

  async function loadFacets() {
    try {
      facets = await api.get('/api/library/facets');
      if (dead) return;
      renderFacets();
      renderActiveFilters();
    } catch (e) { errorToast(e); }
  }

  // ---------------------------------------------------------- sidebar
  function facetRow(key, label, sub, count, quality) {
    const active = key === 'all' ? !F.sel.length : F.sel.includes(key);
    const choose = (e) => {
      if (key === 'all') F.sel = [];
      else if (e.ctrlKey || e.metaKey) F.sel = F.sel.includes(key) ? F.sel.filter((k) => k !== key) : [...F.sel, key];
      else F.sel = F.sel.length === 1 && F.sel[0] === key ? [] : [key];
      renderFacets();
      if (!(e.ctrlKey || e.metaKey) && aside.classList.contains('open')) {
        aside.classList.remove('open');
        facetToggleBtn.setAttribute('aria-expanded', 'false');
      }
      onFilterChange(true);
    };
    return h('div.facet', {
      class: active ? 'active' : '',
      tabindex: 0,
      role: 'button',
      'aria-pressed': String(active),
      onclick: choose,
      onkeydown: (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); choose(e); } },
      title: t('Ctrl+click to pick several'),
    }, quality === undefined ? h('span') : qualityBadge(quality), h('div.label', label, sub ? h('small', sub) : null), h('span.count', count.toLocaleString()));
  }

  function renderFacets() {
    if (!facets) return;
    let rows = facets[F.mode].map((f) => {
      if (F.mode === 'frequencies') {
        const hz = freqHz(f);
        return { ...f, label: hz === 0 ? h('span', t('Manual recording')) : h('b', fmtChannel(hz)), sub: f.name || '', text: `${fmtChannel(hz)} ${fmtKhz(f.freq_khz)} ${f.name}`, sortv: hz };
      }
      if (F.mode === 'bands') return { ...f, label: h('span', t(f.label)), sub: '', text: t(f.label), sortv: f.start_hz };
      return { ...f, label: h('span', f.language ? (LANGUAGE_NAMES[f.language] || f.language.toUpperCase()) : t('(no transcript)')), sub: '', text: f.language, sortv: f.language };
    });
    const q = F.facetQ.trim().toLowerCase();
    if (q) rows = rows.filter((r) => r.text.toLowerCase().includes(q));
    const by = {
      count: (a, b) => b.count - a.count, recent: (a, b) => b.last.localeCompare(a.last),
      freq: (a, b) => (a.sortv > b.sortv ? 1 : -1), quality: (a, b) => (b.quality ?? -1) - (a.quality ?? -1),
    }[F.facetSort];
    rows.sort(by);
    mount(facetList,
      facetRow('all', h('span', t('All recordings')), '', facets.total, undefined),
      facets.favorites ? facetRow('fav', h('span', '★ ', t('Favorites')), '', facets.favorites, undefined) : null,
      h('div.divider'),
      rows.map((r) => facetRow(r.key, r.label, r.sub, r.count, r.quality)));
  }

  // ---------------------------------------------------------- list
  function row(it) {
    const tr = it.transcript;
    const text = tr && tr.text ? tr.text : transcriptStatus(tr, it.queued);
    const el = h('div.rec', {
      class: [current && current.id === it.id ? 'active' : '', selected.has(it.id) ? 'selected' : '', it.favorite ? 'fav' : ''].filter(Boolean).join(' '),
      tabindex: 0,
      role: 'button',
      onclick: (e) => pick(it, e),
      onkeydown: (e) => {
        if (e.target !== el) return;
        if (e.key === 'Enter') { e.preventDefault(); pick(it, e); }
      },
    },
      h('input.chk', { type: 'checkbox', checked: selected.has(it.id), 'aria-label': t('Select'), onclick: (e) => { e.stopPropagation(); pick(it, e, true); } }),
      h('div.when', h('b', fmtTime(it.time)), fmtDateShort(it.time)),
      h('div.what',
        h('b', freqLabel(it)),
        it.name ? h('span.name', it.name) : null,
        it.note ? h('span.note-tag', it.note) : null,
        h('p', { class: tr && tr.text ? '' : 'none' }, text)),
      h('span.dur', fmtDuration(it.duration)),
      h('span.qcell', qualityBadge(it.quality, it.speech)),
      h('button.star', { class: it.favorite ? 'on' : '', title: t('Favorite'), onclick: (e) => { e.stopPropagation(); setFavorite([it.id], !it.favorite); } }, icon('star')));
    el.dataset.id = it.id;
    return el;
  }

  // Finder-style selection: click opens, Ctrl/Cmd+click toggles, Shift+click selects a range.
  function pick(it, e, fromCheckbox = false) {
    if (e.shiftKey && anchor) {
      const a = items.findIndex((x) => x.id === anchor), b = items.findIndex((x) => x.id === it.id);
      if (a >= 0 && b >= 0) items.slice(Math.min(a, b), Math.max(a, b) + 1).forEach((x) => selected.add(x.id));
      else { selected.add(it.id); anchor = it.id; }
    } else if (e.ctrlKey || e.metaKey || fromCheckbox) {
      selected.has(it.id) ? selected.delete(it.id) : selected.add(it.id);
      anchor = it.id;
    } else {
      selected.clear();
      anchor = it.id;
      open(it);
    }
    syncSelection();
  }

  function syncSelection() {
    list.querySelectorAll('.rec').forEach((r) => {
      const on = selected.has(r.dataset.id);
      r.classList.toggle('selected', on);
      r.querySelector('input').checked = on;
    });
    renderBulk();
  }

  function refreshRow(it) {
    const old = list.querySelector(`.rec[data-id="${CSS.escape(it.id)}"]`);
    if (old) old.replaceWith(row(it));
  }

  // Whether the whole selection is favorite. Loaded recordings say so themselves; a selection that reaches past
  // them (Select all) is asked of the server. bulkFav stays false until the answer arrives.
  let bulkFav = false, bulkFavAsk = 0;
  function updateBulkFav() {
    const ids = [...selected];
    const byId = new Map(items.map((i) => [i.id, i]));
    if (ids.length && ids.every((id) => byId.has(id))) { bulkFav = ids.every((id) => byId.get(id).favorite); return; }
    bulkFav = false;
    if (!ids.length) return;
    const ask = ++bulkFavAsk;
    api.post('/api/library/favorite_state', { ids }).then((r) => {
      if (dead || ask !== bulkFavAsk) return;
      const now = r.count > 0 && r.favorites === r.count;
      if (now !== bulkFav) { bulkFav = now; renderBulk(false); }
    }).catch(() => {});
  }

  function renderBulk(refresh = true) {
    bulk.classList.toggle('hidden', !selected.size);
    if (!selected.size) return;
    if (refresh) updateBulkFav();
    mount(bulk, h('div.row.wrap',
      h('b', t('{n} selected', { n: selected.size.toLocaleString() })),
      selected.size < total ? h('button.ghost', { onclick: selectAll }, t('Select all {n}', { n: total.toLocaleString() })) : null,
      h('span.spacer'),
      // One toggle: filled star when every selected recording is a favorite, and a click then removes them.
      h('button.fav', { class: bulkFav ? 'on' : '', title: bulkFav ? t('Remove from favorites') : t('Add to favorites'), onclick: () => setFavorite([...selected], !bulkFav) }, icon('star'), t('Favorite')),
      h('button', { onclick: () => download([...selected]) }, icon('download'), t('Download')),
      h('button', { onclick: () => transcribe([...selected]) }, icon('text'), t('Transcribe')),
      h('button.danger', { onclick: () => remove([...selected]) }, icon('trash'), t('Delete')),
      h('button.ghost', { onclick: () => { selected.clear(); syncSelection(); } }, t('Clear'))));
  }

  async function selectAll() {
    try {
      const ids = await api.get('/api/library/ids' + qs(params()));
      ids.forEach((id) => selected.add(id));
      syncSelection();
    } catch (e) { errorToast(e); }
  }

  // ---------------------------------------------------------- actions
  async function setFavorite(ids, favorite) {
    try {
      await api.post('/api/library/favorite', { ids, favorite });
      items.filter((i) => ids.includes(i.id)).forEach((i) => { i.favorite = favorite; refreshRow(i); });
      if (current && ids.includes(current.id)) renderPlayer();
      loadFacets();
      if (!favorite && F.sel.includes('fav')) reload();   // they no longer belong to the Favorites view
      else renderBulk();
    } catch (e) { errorToast(e); }
  }

  // One file goes as it is; several as one ZIP the server streams (a selection can be thousands of recordings).
  async function download(ids) {
    const save = (href) => { const a = h('a', { href, download: '' }); document.body.append(a); a.click(); a.remove(); };
    if (ids.length === 1) return save(`/api/recording?id=${encodeURIComponent(ids[0])}&download=1`);
    try {
      const job = await api.post('/api/library/zip', { ids });
      toast(t('Downloading {n} recordings ({size}) as one ZIP…', { n: job.count.toLocaleString(), size: fmtBytes(job.bytes) }));
      save('/api/library/zip?token=' + encodeURIComponent(job.token));
    } catch (e) { errorToast(e); }
  }

  async function transcribe(ids, language) {
    try {
      await api.post('/api/library/transcribe', { ids, language: language || null });
      items.filter((i) => ids.includes(i.id)).forEach((i) => { i.queued = true; refreshRow(i); });
      toast(ids.length === 1 ? t('Queued for transcription') : t('{n} recordings queued for transcription', { n: ids.length }));
      if (current && ids.includes(current.id)) { current.queued = true; renderPlayer(); }
    } catch (e) { errorToast(e); }
  }

  async function remove(ids) {
    const ok = await confirmDialog(t('Delete recordings'), ids.length === 1 ? t('Permanently delete this recording?') : t('Permanently delete {n} recordings?', { n: ids.length.toLocaleString() }), t('Delete'), true);
    if (!ok) return;
    try {
      const res = await api.post('/api/library/delete', { ids });
      toast(t('Deleted {n}', { n: res.deleted }), 'good');
      if (current && ids.includes(current.id)) closePlayer();
      ids.forEach((id) => selected.delete(id));
      reload();
      loadFacets();
    } catch (e) { errorToast(e); }
  }

  // ---------------------------------------------------------- player
  // Playback goes through the same boost + compressor as live audio, with one more gain per recording:
  // the library knows how loud each file is (it.level, dBFS), so quiet old files and loud ones sound alike.
  const LEVEL_TARGET_DB = -18;
  let chain = null;
  const evenOut = () => localStorage.getItem('evenOut') !== '0';
  function ensureChain() {
    if (chain) return chain;
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) return null;
    try {
      const ctx = new Ctx();
      const c = makeLoudnessChain(ctx, 0);
      ctx.createMediaElementSource(audio).connect(c.input);
      c.output.connect(ctx.destination);
      chain = { ...c, ctx };
    } catch (e) { console.warn('playback leveling unavailable:', e); }
    return chain;
  }
  function applyGain(it) {
    if (!chain) return;
    let db = liveAudio.boostDb;
    if (evenOut() && it && it.level != null) db += Math.max(-12, Math.min(30, LEVEL_TARGET_DB - it.level));
    chain.boost.gain.value = 10 ** (db / 20);
  }
  function applyRate() {
    audio.defaultPlaybackRate = F.playRate;
    audio.playbackRate = F.playRate;
  }
  audio.addEventListener('play', () => { applyRate(); if (chain) chain.ctx.resume().catch(() => {}); });
  audio.addEventListener('loadedmetadata', applyRate);

  let peaks = [];
  const wave = h('canvas');
  const waveBox = h('div.wave', { onclick: (e) => { const r = waveBox.getBoundingClientRect(); if (audio.duration) audio.currentTime = ((e.clientX - r.left) / r.width) * audio.duration; } }, wave);
  const playBtn = h('button.primary.icon', { title: t('Play or pause (Space)'), onclick: () => (audio.paused ? audio.play() : audio.pause()) });
  const timeText = h('span.mono.small.muted.time');

  function open(it, autoplay = true) {
    current = it;
    list.querySelectorAll('.rec.active').forEach((r) => r.classList.remove('active'));
    const el = list.querySelector(`.rec[data-id="${CSS.escape(it.id)}"]`);
    if (el) { el.classList.add('active'); el.scrollIntoView({ block: 'nearest' }); }
    audio.src = '/api/recording?id=' + encodeURIComponent(it.id);
    applyRate();
    ensureChain();
    applyGain(it);
    if (autoplay) audio.play().catch(() => {});
    if ('mediaSession' in navigator) navigator.mediaSession.metadata = new MediaMetadata({ title: [freqLabel(it), it.name].filter(Boolean).join(' · '), artist: `${fmtDateShort(it.time)} ${fmtTime(it.time)}`, album: 'FalconSDR' });
    peaks = [];
    api.get('/api/recording/peaks?id=' + encodeURIComponent(it.id)).then((p) => { if (!dead && current === it) { peaks = p; drawWave(); } }).catch(() => {});
    renderPlayer();
  }

  function closePlayer() {
    audio.pause();
    current = null;
    player.classList.add('hidden');
    list.querySelectorAll('.rec.active').forEach((r) => r.classList.remove('active'));
  }

  function step(dir) {
    if (!current) return;
    const i = items.findIndex((x) => x.id === current.id);
    const next = items[i + dir];
    if (next) open(next);
    else if (dir > 0 && F.page < Math.ceil(total / PAGE)) goToPage(F.page + 1, 'first');
    else if (dir < 0 && F.page > 1) goToPage(F.page - 1, 'last');
  }

  function seekBy(deltaSec) {
    if (!current || !Number.isFinite(audio.duration)) return;
    audio.currentTime = Math.max(0, Math.min(audio.duration, audio.currentTime + deltaSec));
    drawWave();
  }

  function drawWave() {
    const dpr = window.devicePixelRatio || 1;
    const W = (wave.width = waveBox.clientWidth * dpr), H = (wave.height = waveBox.clientHeight * dpr);
    const ctx = wave.getContext('2d');
    ctx.clearRect(0, 0, W, H);
    const pos = audio.duration ? audio.currentTime / audio.duration : 0;
    const styles = getComputedStyle(document.documentElement);
    const played = styles.getPropertyValue('--accent').trim();
    const ahead = styles.getPropertyValue('--secondary').trim();  // must stay visible on the card in both themes
    const n = peaks.length || 1;
    const bw = W / n;
    for (let i = 0; i < peaks.length; i++) {
      const v = Math.max(0.02, peaks[i]);
      ctx.fillStyle = (i + 1) / n <= pos ? played : ahead;
      ctx.fillRect(i * bw, (H - v * H * 0.92) / 2, Math.max(1, bw - dpr * 0.6), v * H * 0.92);
    }
    if (!peaks.length) {
      ctx.fillStyle = ahead;
      ctx.fillRect(0, H / 2 - dpr, W, 2 * dpr);
    }
    // playhead
    ctx.fillStyle = played;
    ctx.fillRect(Math.min(W - 2 * dpr, W * pos), 0, 2 * dpr, H);
    const timeStr = `${fmtDuration(audio.currentTime)} / ${fmtDuration(audio.duration || current?.duration)}`;
    timeText.textContent = timeStr;
    miniTimeText.textContent = timeStr;
  }

  const miniPlayBtn = h('button.primary.icon.player-mini-play.narrow-only', { title: t('Play or pause (Space)'), onclick: () => (audio.paused ? audio.play() : audio.pause()) });
  const miniTimeText = h('span.mono.small.muted.player-mini-time.narrow-only');

  function renderPlayer() {
    const it = current;
    if (!it) return;
    player.classList.remove('hidden');
    player.classList.toggle('compact', !playerExpanded);
    const tr = it.transcript;
    const loc = cfg().location;
    const when = new Date(it.time);
    const pad = (n) => String(n).padStart(2, '0');
    const ymd = `${when.getUTCFullYear()}-${pad(when.getUTCMonth() + 1)}-${pad(when.getUTCDate())}`;
    const hm = `${pad(when.getUTCHours())}:${pad(when.getUTCMinutes())}`;
    const langSel = select([['', t('Detect language')], ['pl', 'Polski'], ['en', 'English']], '', () => {}, { 'aria-label': t('Language') });
    const rateSel = select(PLAY_RATES.map((r) => [String(r), `${r}×`]), String(F.playRate), (v) => {
      F.playRate = parseFloat(v) || 1;
      localStorage.setItem('playRate', String(F.playRate));
      applyRate();
    }, { style: { width: 'auto' }, title: t('Playback speed'), 'aria-label': t('Playback speed') });
    const trText = tr && tr.text ? tr.text : transcriptStatus(tr, it.queued);
    const textBox = h('div.transcript', { class: tr && tr.text ? '' : 'none' }, trText);
    const noteInput = h('input', {
      type: 'text',
      value: it.note || '',
      placeholder: t('Add a note…'),
      'aria-label': t('Note'),
      onkeydown: (e) => { if (e.key === 'Enter') { e.preventDefault(); saveNote(it, noteInput.value); } },
      onblur: () => { if (noteInput.value.trim() !== (it.note || '')) saveNote(it, noteInput.value); },
    });
    const toggleExpand = () => {
      playerExpanded = !playerExpanded;
      player.classList.toggle('compact', !playerExpanded);
      expandBtn.setAttribute('aria-expanded', String(playerExpanded));
      expandBtn.title = playerExpanded ? t('Collapse player') : t('Expand player');
      expandBtn.setAttribute('aria-label', expandBtn.title);
      requestAnimationFrame(drawWave);
    };
    const expandBtn = h('button.icon.ghost.player-toggle.narrow-only', {
      'aria-expanded': String(playerExpanded),
      title: playerExpanded ? t('Collapse player') : t('Expand player'),
      onclick: toggleExpand,
    }, icon('chevron'));
    const shareUrl = `${location.origin}${location.pathname}#/recordings?play=${encodeURIComponent(it.id)}`;
    mount(player,
      h('div.row.player-head',
        miniPlayBtn,
        h('div.grow.player-title', { onclick: () => { if (window.matchMedia('(max-width: 680px)').matches) toggleExpand(); } },
          h('div.player-title-line', h('b.mono', { style: { fontSize: '16px' } }, freqLabel(it)), it.name ? h('span.muted', ` · ${it.name}`) : null),
          h('div.small.muted.player-meta', `${fmtDate(it.time)} ${fmtTime(it.time)}${prefs.utc ? ' UTC' : ''}`, ' · ', fmtDuration(it.duration),
            it.snr !== null ? ` · SNR ${it.snr} dB` : '',
            it.clipping !== null && it.clipping >= 0.005 ? ` · ${t('clipped {pct}%', { pct: (it.clipping * 100).toFixed(1) })}` : '')),
        miniTimeText,
        h('span.wide-only', qualityBadge(it.quality, it.speech)),
        h('button.icon.ghost.wide-only', { title: t('Copy link to this recording'), onclick: () => copyText(shareUrl) }, icon('link')),
        h('button.icon.star.wide-only', { class: it.favorite ? 'on' : '', title: t('Favorite'), onclick: () => setFavorite([it.id], !it.favorite) }, icon('star')),
        expandBtn,
        h('button.icon.ghost', { title: t('Close'), onclick: closePlayer }, icon('x'))),
      waveBox,
      tr && tr.text ? h('div.small.muted.player-mini-tr.narrow-only', { onclick: toggleExpand }, tr.text) : null,
      h('div.col.player-extra', { style: { gap: '10px' } },
        h('div.row.wrap',
          h('button.icon', { title: t('Previous (↑ / K)'), 'aria-label': t('Previous'), onclick: () => step(-1) }, icon('prev')),
          playBtn,
          h('button.icon', { title: t('Next (↓ / J)'), 'aria-label': t('Next'), onclick: () => step(1) }, icon('next')),
          timeText,
          rateSel,
          h('span.spacer'),
          h('span', { title: t('Plays quiet recordings louder and loud ones softer, so they all sound alike. The files are not changed.') }, toggle(t('Even out volume'), evenOut(), (v) => { localStorage.setItem('evenOut', v ? '1' : '0'); applyGain(current); })),
          it.manual ? null : act(icon('plus'), t('Save frequency'), () => saveFrequency(it), t('Add this frequency to the Memory List')),
          // Plain names, no logos: both are trademarks (Flightradar24 terms 10.3; ADS-B Exchange forbids using
          // its icon without the wordmark). The name stays visible on phones too - two same icons would be indistinguishable.
          ...(isAviation(it.freq_khz) ? [
            site('Flightradar24', `https://www.flightradar24.com/${ymd}/${hm}/20x/${loc.home_lat},${loc.home_lon}/9`),
            site('ADS-B Exchange', `https://globe.adsbexchange.com/?replay=${ymd}-${hm}&lat=${loc.home_lat}&lon=${loc.home_lon}&zoom=8.8`)] : []),
          h('button.icon.ghost.narrow-only', { title: t('Copy link to this recording'), onclick: () => copyText(shareUrl) }, icon('link')),
          h('button.icon.star.narrow-only', { class: it.favorite ? 'on' : '', title: t('Favorite'), onclick: () => setFavorite([it.id], !it.favorite) }, icon('star')),
          h('a.btn.ghost', { href: `/api/recording?id=${encodeURIComponent(it.id)}&download=1`, title: t('Download'), 'aria-label': t('Download') }, icon('download')),
          h('button.icon.ghost.danger', { title: t('Delete'), 'aria-label': t('Delete'), onclick: () => remove([it.id]) }, icon('trash'))),
        h('div.row.note-row',
          h('span.small.muted', t('Note')),
          h('div.grow', noteInput),
          h('button.ghost', { onclick: () => saveNote(it, noteInput.value) }, t('Save'))),
        h('div.col', { style: { gap: '8px' } },
          h('div.row.wrap', h('h3', t('Transcript')),
            tr && tr.language && ['ok', 'low_confidence'].includes(tr.status) ? h('span.chip', LANGUAGE_NAMES[tr.language] || tr.language) : null,
            tr && tr.status === 'low_confidence' ? h('span.chip.warn', t('low confidence')) : null,
            tr && tr.engine === 'manual' ? h('span.chip', t('edited')) : null,
            h('span.spacer'),
            tr && tr.text ? act(icon('copy'), t('Copy'), () => copyText(tr.text), t('Copy transcript')) : null,
            act(icon('edit'), t('Edit'), () => editTranscript(it)),
            langSel,
            act(icon('refresh'), tr ? t('Re-transcribe') : t('Transcribe'), () => transcribe([it.id], langSel.value))),
          textBox),
        h('div.faint.small.wide-only.kbd-hint', t('Keys: Space play · ↑/↓ prev/next · ←/→ seek ±5 s · Del delete'))));
    updatePlayButton();
    requestAnimationFrame(drawWave);
  }

  function openMap(url) {
    const loc = cfg().location;
    if (loc.home_lat === null || loc.home_lon === null) {
      toast(t('Set your receiver location in Settings first.'));
      location.hash = '#/settings/location';
      return;
    }
    window.open(url, '_blank', 'noopener');
  }

  function site(name, url) {
    return h('button.ghost.site', { onclick: () => openMap(url), title: `${name} - ${t('Flight replay at this moment')}`, 'aria-label': name },
      icon('external'), h('span.lbl.keep', name));
  }

  // Icon + label; on phones only the icon shows (the label stays for screen readers and the tooltip).
  function act(iconEl, label, onclick, title) {
    return h('button.ghost', { onclick, title: title || label, 'aria-label': label }, iconEl, h('span.lbl', label));
  }

  function updatePlayButton() {
    const ic = audio.paused ? 'play' : 'pause';
    mount(playBtn, icon(ic));
    mount(miniPlayBtn, icon(ic));
  }

  async function saveNote(it, value) {
    const clean = value.trim();
    if (clean === (it.note || '')) return;
    try {
      const r = await api.post('/api/library/note', { id: it.id, note: clean });
      it.note = r.note || '';
      refreshRow(it);
      toast(it.note ? t('Note saved') : t('Note cleared'), 'good');
    } catch (e) { errorToast(e); }
  }

  async function editTranscript(it) {
    const area = h('textarea', { value: it.transcript ? it.transcript.text : '', rows: 6, style: { width: '100%' } });
    const ok = await modal(t('Edit transcript'), area, [[t('Cancel'), false, 'ghost'], [t('Save'), true, 'primary']]);
    if (!ok) return;
    try {
      await api.post('/api/library/transcript', { id: it.id, text: area.value });
      it.transcript = { ...(it.transcript || { language: '' }), text: area.value.trim(), status: 'ok', engine: 'manual' };
      refreshRow(it);
      renderPlayer();
    } catch (e) { errorToast(e); }
  }

  async function saveFrequency(it) {
    const hz = it.freq_hz || carrierHz(it.freq_khz / 1000);  // exact Hz when stored, else back onto the raster
    const saved = await saveFrequencyDialog(hz);
    if (!saved) return;
    items.filter((x) => freqHz(x) === freqHz(it)).forEach((x) => { x.name = saved.name; refreshRow(x); });
    renderPlayer();
  }

  audio.addEventListener('play', updatePlayButton);
  audio.addEventListener('pause', updatePlayButton);
  audio.addEventListener('timeupdate', drawWave);
  audio.addEventListener('ended', () => { updatePlayButton(); if (F.autoNext) step(1); });
  // Lock screen / headset / notification controls (Android keeps playing in the background).
  const MEDIA_ACTIONS = { play: () => audio.play(), pause: () => audio.pause(), nexttrack: () => step(1), previoustrack: () => step(-1) };
  const setMediaActions = (on) => { if ('mediaSession' in navigator) for (const [a, fn] of Object.entries(MEDIA_ACTIONS)) { try { navigator.mediaSession.setActionHandler(a, on ? fn : null); } catch { /* unsupported action */ } } };
  audio.addEventListener('play', () => setMediaActions(true));

  const onKey = (e) => {
    const active = document.activeElement;
    if ((active && active.matches('textarea, select, input:not([type=checkbox])')) || document.querySelector('.modal-back')) return;
    if (e.key === 'Delete' || e.key === 'Backspace') {
      const ids = selected.size ? [...selected] : current ? [current.id] : [];
      if (ids.length) { e.preventDefault(); remove(ids); }
      return;
    }
    if (e.key === 'Escape' && selected.size) { selected.clear(); syncSelection(); return; }
    if (e.key === 'a' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); selectAll(); return; }
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    if (!current) return;
    if (e.key === ' ') {
      if (active && active.matches('button, a, input, [role=button]:not(.rec)')) return;
      e.preventDefault(); audio.paused ? audio.play() : audio.pause();
    } else if (e.key === 'ArrowDown' || e.key === 'j') { e.preventDefault(); step(1); }
    else if (e.key === 'ArrowUp' || e.key === 'k') { e.preventDefault(); step(-1); }
    else if (e.key === 'ArrowLeft') { e.preventDefault(); seekBy(e.shiftKey ? -1 : -5); }
    else if (e.key === 'ArrowRight') { e.preventDefault(); seekBy(e.shiftKey ? 1 : 5); }
  };
  document.addEventListener('keydown', onKey);

  // New recordings slide in at the top while page 1 (newest) is shown; on later pages show a non-disruptive banner.
  const freshTimer = setInterval(async () => {
    if (F.sort !== 'new' || paging || !lastRes || document.hidden) return;
    const seq = loadSeq;
    try {
      const res = await api.get('/api/library' + qs(params({ sort: 'new', offset: 0, limit: F.page === 1 ? 40 : 1 })));
      if (dead || seq !== loadSeq) return;
      if (F.page > 1) {
        if (res.total > total) {
          freshNotice.classList.remove('hidden');
          mount(freshNotice, h('button.ghost.small', { onclick: () => goToPage(1) }, icon('refresh'), t('Newer recordings on page 1')));
        }
        return;
      }
      const known = new Map(items.map((x) => [x.id, x]));
      // Quality (seconds after closing) and transcripts (later) land on rows already shown.
      res.items.forEach((x) => {
        const it = known.get(x.id);
        if (it && (it.quality !== x.quality || it.note !== x.note || JSON.stringify(it.transcript) !== JSON.stringify(x.transcript))) {
          Object.assign(it, { quality: x.quality, snr: x.snr, duration: x.duration, transcript: x.transcript, queued: x.queued, note: x.note });
          refreshRow(it);
          const editingNote = player.contains(document.activeElement) && document.activeElement.tagName === 'INPUT';
          if (current === it && !editingNote) renderPlayer();
        }
      });
      const fresh = res.items.filter((x) => !known.has(x.id) && (!items.length || x.time > items[0].time));
      if (!fresh.length) return;
      if (!items.length) list.replaceChildren();
      items.unshift(...fresh);
      total = res.total;
      lastRes = { ...lastRes, total_bytes: res.total_bytes, pending: res.pending };
      [...fresh].reverse().forEach((x) => { const r = row(x); r.classList.add('fresh'); list.prepend(r); });
      // Keep page 1 capped at PAGE rows so the DOM stays light.
      while (items.length > PAGE) {
        const dropped = items.pop();
        const el = list.querySelector(`.rec[data-id="${CSS.escape(dropped.id)}"]`);
        if (el) el.remove();
      }
      renderStatus();
      renderPager();
      loadFacets();
    } catch { /* offline */ }
  }, 4000);

  // Files still being written aren't in the list yet (they appear once the
  // transmission's hold time ends) - say what's being recorded right now.
  const renderRecordingNow = () => {
    const live = S.live;
    const freqs = live && live.recording && ['SIGNAL_DETECTED', 'LINGER'].includes(live.state) ? live.frequencies : [];
    recordingNow.classList.toggle('hidden', !freqs.length);
    if (freqs.length) {
      mount(recordingNow, h('span.chip.bad.live', h('span.dot'), t('Recording now')),
        freqs.map(([f, n]) => h('span.chip', h('b.mono', fmtChannel(f)), n ? ` ${n}` : '')),
        h('span.muted', t('appears in the list when the transmission ends')));
    }
  };
  offs.push(on('live', renderRecordingNow));
  offs.push(on('settings', () => current && renderPlayer()));
  reload();
  loadFacets();
  return {
    destroy() {
      dead = true;
      // removeAttribute + load(): `audio.src = ''` would load the page itself
      audio.pause(); audio.removeAttribute('src'); audio.load();
      clearInterval(freshTimer); setMediaActions(false);
      if (chain) chain.ctx.close().catch(() => {});
      document.removeEventListener('keydown', onKey); offs.forEach((f) => f());
    },
  };
}
