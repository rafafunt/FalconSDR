// "Statistics": what was heard, when and how well. One rule: a click here stays in the statistics (a band, a frequency
// or a day narrows the page down, "Back" returns); only buttons that say "Recordings" leave for the Recordings page.
import {
  LANGUAGE_NAMES, api, errorToast, fmtAgo, fmtChannel, fmtDuration, fmtHour, h, icon, lang, mount, prefs, qs, qualityBadge, seg, select, t, tabs, toggle,
} from '../core.js';
import { RANGES, busiestHour, columns, weekHeat } from '../charts.js';
import { addonsInUse } from '../state.js';
import { addonStats } from './stats-addons.js';

const num = (n) => Number(n).toLocaleString();
const hzOf = (key) => (key.startsWith('freq:') ? Math.round(parseFloat(key.slice(5)) * 1000) : null);
const dayDate = (key) => new Date(`${key.slice(0, 10)}T12:00`);
const fmtDay = (key, opts = { weekday: 'short', day: 'numeric', month: 'short' }) => dayDate(key).toLocaleDateString(lang, opts);

// Kept across visits to the tab.
let sort = { key: 'count', dir: -1 };
let measure = 'count';
const scrolls = new Map();     // hash -> where that page was left

const hashOf = ({ sel, day, from, to }) => { const q = qs({ sel, day, from, to }); return `#/stats${q}`; };

function openRecordings(sel, from = '', day = '', to = '') {
  sessionStorage.setItem('openRecordings', JSON.stringify({ sel, from, day, to }));
  location.hash = '#/recordings';
}

const isoDay = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
const isIsoDay = (s) => /^\d{4}-\d\d-\d\d$/.test(s || '');

// Two scopes: what was heard on the air (recordings) and what the add-ons decoded. #/stats is the first,
// #/stats/addons[/<id>] the second - offered only when add-ons are in use.
export function statsView(root, hash = '') {
  const m = hash.match(/^#\/stats\/addons(?:\/(\w+))?/);
  const hasAddons = addonsInUse();
  const scope = m && hasAddons ? 'addons' : 'voice';
  const query = new URLSearchParams(hash.split('?')[1] || '');
  const at = {
    sel: query.get('sel') || '',
    day: isIsoDay(query.get('day')) ? query.get('day') : '',
    from: isIsoDay(query.get('from')) ? query.get('from') : '',
    to: isIsoDay(query.get('to')) ? query.get('to') : '',
  };
  let days = +(localStorage.getItem('statsDays') ?? 30);
  let freqQ = '', onlyNew = false, showAll = false;
  let custom = !!(at.from || at.to) || localStorage.getItem('statsCustom') === '1';
  if (custom && !at.from && !at.to) {
    const savedFrom = localStorage.getItem('statsFrom') || '';
    const savedTo = localStorage.getItem('statsTo') || '';
    if (isIsoDay(savedFrom)) at.from = savedFrom;
    if (isIsoDay(savedTo)) at.to = savedTo;
  }
  const defaultFrom = () => { const d = new Date(); d.setDate(d.getDate() - 6); return isoDay(d); };
  const defaultTo = () => isoDay(new Date());
  const filterBar = h('div.stats-filters');
  const body = h('div.col.stats-body', h('div.empty', t('Loading…')));
  let utc = prefs.utc;
  let addons = null;
  let facets = null;
  let last = null;
  let asked = 0;
  mount(root, h('div.page',
    h('div.page-head', h('h1', t('Statistics')),
      toggle(t('UTC'), utc, (v) => { utc = prefs.utc = v; if (addons) { addons.destroy(); addons = addonStats({ body, sub: m && m[1], utc }); } else load(); })),
    hasAddons ? tabs([['voice', t('Voice: what was heard')], ['addons', t('Add-ons: what was decoded')]], scope, (v) => { location.hash = v === 'addons' ? '#/stats/addons' : '#/stats'; }) : null,
    scope === 'voice' ? filterBar : null,
    body));
  if (scope === 'addons') {
    addons = addonStats({ body, sub: m[1], utc });
    return { destroy() { addons.destroy(); } };
  }

  const page = root.closest('main') || root;
  const leave = () => scrolls.set(hashOf(at), page.scrollTop);
  // A step deeper or back out: its own entry in the browser's history, without building the page anew.
  function go(patch) {
    leave();
    Object.assign(at, patch);
    history.pushState(null, '', hashOf(at));
    page.scrollTop = 0;
    renderFilter();
    load();
  }
  const link = (patch, attrs, ...kids) => h('a', { ...attrs, href: hashOf({ ...at, ...patch }),
    onclick: (e) => { if (e.metaKey || e.ctrlKey || e.shiftKey) return; e.preventDefault(); e.stopPropagation(); go(patch); } }, ...kids);
  const toRecordings = (sel) => {
    leave();
    if (at.day) return openRecordings(sel, '', at.day, '');
    if (custom && (at.from || at.to)) return openRecordings(sel, at.from ? `${at.from}T00:00` : '', '', at.to ? `${at.to}T23:59` : '');
    openRecordings(sel, days && last ? last.timeline[0][0] : '', '', '');
  };

  function scopeName(key) {
    const hz = hzOf(key);
    if (hz !== null) return hz ? `${fmtChannel(hz)} MHz` : t('Manual recording');
    if (key === 'fav') return t('Favorites');
    if (key.startsWith('lang:')) return key.length > 5 ? LANGUAGE_NAMES[key.slice(5)] || key.slice(5).toUpperCase() : t('(no transcript)');
    const band = facets && facets.bands.find((b) => b.key === key);
    return band ? t(band.label) : key.slice(5).split('-').map((x) => fmtChannel(+x)).join(' – ') + ' MHz';
  }

  const periodParams = () => (at.day
    ? { utc: utc ? 1 : '', sel: at.sel ? [at.sel] : [], day: at.day }
    : custom && (at.from || at.to)
      ? { utc: utc ? 1 : '', sel: at.sel ? [at.sel] : [], since: at.from, until: at.to }
      : { utc: utc ? 1 : '', sel: at.sel ? [at.sel] : [], days: days || '' });
  const csvHref = () => '/api/library/stats/csv' + qs({ ...periodParams(), q: freqQ.trim(), only_new: onlyNew ? 1 : '' });
  const csvLink = h('a.btn.ghost', { href: csvHref(), title: t('Export statistics as CSV') }, icon('download'), ' ', t('Export CSV'));
  const syncCsv = () => { csvLink.href = csvHref(); };

  function renderFilter() {
    const moveDay = (by) => { const d = new Date(`${at.day}T12:00Z`); d.setUTCDate(d.getUTCDate() + by); go({ day: d.toISOString().slice(0, 10) }); };
    const range = at.day
      ? h('div.row.day-nav', h('button.icon.ghost', { title: t('Previous day'), onclick: () => moveDay(-1) }, icon('chevron', 'left')),
        h('b', fmtDay(at.day, { weekday: 'short', day: 'numeric', month: 'long', year: 'numeric' })),
        h('button.icon.ghost', { title: t('Next day'), onclick: () => moveDay(1) }, icon('chevron', 'right')),
        h('button.ghost', { onclick: () => go({ day: '' }) }, icon('x'), t('All days')))
      : seg(RANGES(), custom ? 'custom' : String(days), (v) => {
        if (v === 'custom') {
          custom = true;
          localStorage.setItem('statsCustom', '1');
          const f = at.from || localStorage.getItem('statsFrom') || defaultFrom();
          const to = at.to || localStorage.getItem('statsTo') || defaultTo();
          localStorage.setItem('statsFrom', f);
          localStorage.setItem('statsTo', to);
          go({ from: f, to });
        } else {
          custom = false;
          localStorage.setItem('statsCustom', '0');
          days = +v;
          localStorage.setItem('statsDays', v);
          go({ from: '', to: '' });
        }
      });
    const customBox = !at.day && custom ? h('div.row.wrap.small.range-custom',
      h('label.row', h('span.muted', t('From')), h('input', { type: 'date', value: at.from, 'aria-label': t('From'), onchange: (e) => {
        const v = e.target.value; localStorage.setItem('statsFrom', v); go({ from: v });
      } })),
      h('label.row', h('span.muted', t('To')), h('input', { type: 'date', value: at.to, 'aria-label': t('To'), onchange: (e) => {
        const v = e.target.value; localStorage.setItem('statsTo', v); go({ to: v });
      } }))) : null;
    let pick = null;
    if (facets && facets.total) {
      const opt = (key, label) => h('option', { value: key, selected: at.sel === key }, label);
      const most = (list) => [...list].sort((a, b) => b.count - a.count);
      pick = h('select', { 'aria-label': t('Filter statistics'), onchange: (e) => go({ sel: e.target.value }) },
        opt('', t('All recordings')),
        facets.favorites ? opt('fav', `★ ${t('Favorites')}`) : null,
        hzOf(at.sel) !== null ? opt(at.sel, scopeName(at.sel)) : null,
        facets.bands.length ? h('optgroup', { label: t('Bands') }, most(facets.bands).map((b) => opt(b.key, t(b.label)))) : null,
        facets.languages.length > 1 ? h('optgroup', { label: t('Languages') }, most(facets.languages).map((l) => opt(l.key, scopeName(l.key)))) : null);
    }
    syncCsv();
    mount(filterBar, range, customBox, pick, csvLink);
  }

  const change = (now, before) => (before ? Math.round((now / before - 1) * 100) : null);
  function delta(now, before) {
    if (before === undefined || before === null) return null;
    const c = change(now, before);
    const text = c === null ? t('nothing in the period before') : c === 0 ? t('as in the period before') : t('{n}% vs the period before', { n: `${c > 0 ? '+' : '−'}${num(Math.abs(c))}` });
    return h('small', text);
  }
  const tile = (label, value, ...rest) => h('div.kpi', h('span', label), h('b', value), ...rest);

  function draw() {
    const s = last, sum = s.summary, hz = at.sel ? hzOf(at.sel) : null, one = hz !== null;
    const name = one && s.frequencies[0] ? s.frequencies[0].name : '';
    const head = at.sel ? h('section.card.stats-scope',
      h('div.grow', h('h2', { class: one && hz ? 'mono' : '' }, scopeName(at.sel)), name ? h('div.muted', name) : null),
      h('button', { onclick: () => toRecordings(at.sel) }, icon('library'), t('Recordings')),
      h('button.ghost', { onclick: () => go({ sel: '' }) }, icon('x'), t('All recordings'))) : null;
    if (!sum.count) {
      const any = facets ? facets.total : 0;
      mount(body, head, h('div.card', h('div.empty', !any && !at.sel && !at.day
        ? t('No recordings yet - statistics appear once something has been recorded.') : t('Nothing was recorded in this period.'), ' ',
      any && !at.day && (days || custom) ? h('button.ghost', { onclick: () => { custom = false; localStorage.setItem('statsCustom', '0'); days = 0; localStorage.setItem('statsDays', '0'); go({ from: '', to: '' }); } }, t('Show everything')) : null)));
      return;
    }
    const prev = sum.prev;
    const top = s.frequencies[0];
    const tiles = h('div.kpis',
      tile(t('Recordings'), num(sum.count), delta(sum.count, prev && prev.count)),
      tile(t('Time on air'), fmtDuration(sum.duration), delta(sum.duration, prev && prev.duration)),
      one ? tile(t('Average length'), fmtDuration(sum.duration / sum.count))
        : tile(t('Frequencies'), num(sum.frequencies), sum.new ? h('small', t('{n} heard for the first time', { n: num(sum.new) })) : delta(sum.frequencies, prev && prev.frequencies)),
      one ? tile(t('Last heard'), fmtAgo(top.last))
        : link({ sel: top.key }, { class: 'kpi clickable', title: t('Show statistics for this frequency') }, h('span', t('Busiest')),
          h('b', top.freq_hz ? fmtChannel(top.freq_hz) : t('Manual recording')), h('small', top.name || (top.freq_hz ? 'MHz' : ''))),
      tile(t('Average quality'), Math.round(sum.quality), h('small', t('out of 100'))));

    const inTime = measure === 'time';
    const unitTitle = { hour: t('Hour by hour'), day: t('Day by day'), week: t('Week by week') }[s.unit];
    const label = (key) => (s.unit === 'hour' ? fmtHour(+key.slice(11), true) : fmtDay(key, { day: 'numeric', month: 'short' }));
    const when = (key) => (s.unit === 'hour' ? `${fmtDay(key)}, ${fmtHour(+key.slice(11))}` : s.unit === 'week' ? t('Week from {day}', { day: fmtDay(key) }) : fmtDay(key));
    const timeline = h('section.card',
      h('div.card-head', h('h2', unitTitle), s.unit === 'day' ? h('span.faint.small.wide-only', t('Click a day to look at its hours')) : null,
        seg([['count', t('Recordings')], ['time', t('Time on air')]], measure, (v) => { measure = v; draw(); })),
      columns(s.timeline.map(([key, n, dur]) => ({ label: label(key), value: inTime ? dur / 60 : n,
        tip: [inTime ? fmtDuration(dur) : t('Recordings: {n}', { n: num(n) }), when(key), inTime ? t('Recordings: {n}', { n: num(n) }) : fmtDuration(dur)] })), {
        name: unitTitle, format: inTime ? (v) => t('{n} min', { n: num(+v.toFixed(1)) }) : num,
        onPick: s.unit === 'day' ? (i) => go({ day: s.timeline[i][0] }) : undefined }));

    const weekdays = [t('Mon'), t('Tue'), t('Wed'), t('Thu'), t('Fri'), t('Sat'), t('Sun')];
    const best = s.heat && busiestHour(s.heat);
    const heat = s.heat && s.timeline.length > 1 ? h('section.card',
      h('div.card-head', h('h2', t('Hours of the week')),
        h('span.heat-key.small.muted', t('quiet'), [0.14, 0.4, 0.7, 1].map((o) => h('span.cell', h('i', { style: { opacity: o } }))), t('busy'))),
      weekHeat(s.heat, weekdays, { name: t('Hours of the week') }),
      best ? h('div.small.muted', t('Most happens on {day} {from}–{to}.', { day: weekdays[best[0]], from: fmtHour(best[1]), to: fmtHour((best[1] + 1) % 24) })) : null) : null;
    const bands = !one && s.bands.length > 1 ? h('section.card',
      h('div.card-head', h('h2', t('Bands'))),
      h('div.col.share-list', s.bands.slice(0, 8).map((b) => link({ sel: b.key }, { class: 'share', title: t('Show statistics for this band') },
        h('span.row', h('span.grow', t(b.label)), h('span.mono', num(b.count))),
        h('span.share-bar', h('i', { style: { width: `${Math.max(1, 100 * b.count / s.bands[0].count)}%` } })))))) : null;
    mount(body, head, tiles, timeline, heat && bands ? h('div.grid.heat-bands', heat, bands) : heat || bands, one ? null : freqTable(s));
  }

  // -- the table of frequencies ----------------------------------------------------------------------------------
  function freqTable(s) {
    const host = h('div.col', { style: { gap: '10px' } });
    const hasPrev = !!s.summary.prev;
    const cols = {
      freq: [t('Frequency'), (f) => f.freq_hz, 1], count: [t('Recordings'), (f) => f.count, -1], change: [t('Change'), (f) => (f.prev ? f.count / f.prev : f.new ? 1e9 : 1e8), -1],
      time: [t('Time on air'), (f) => f.duration, -1], quality: [t('Quality'), (f) => f.quality, -1], last: [t('Last heard'), (f) => new Date(f.last).getTime(), -1],
    };
    const labelOf = (f) => (f.freq_hz ? fmtChannel(f.freq_hz) : t('Manual recording'));
    const changeOf = (f) => {
      if (f.new) return h('span.chip.accent', t('new'));
      const c = change(f.count, f.prev);
      return c === null ? h('span.faint', '–') : h('span.muted', c ? `${c > 0 ? '+' : '−'}${num(Math.abs(c))}%` : '0%');
    };
    const render = () => {
      const q = freqQ.trim().toLowerCase();
      const [, value] = cols[sort.key === 'change' && !hasPrev ? 'count' : sort.key];
      const rows = s.frequencies.filter((f) => (!onlyNew || f.new) && (!q || `${labelOf(f)} ${f.name || ''}`.toLowerCase().includes(q)))
        .sort((a, b) => (value(a) - value(b)) * sort.dir || b.count - a.count);
      const most = Math.max(1, ...s.frequencies.map((f) => f.count));
      const visible = showAll || q ? rows : rows.slice(0, 50);
      const th = (key, cls = '') => {
        const on = sort.key === key;
        return h('th', { class: cls, 'aria-sort': on ? (sort.dir === 1 ? 'ascending' : 'descending') : 'none' },
          h('button.sort', { class: on ? 'on' : '', title: t('Sort by {col}', { col: cols[key][0] }), onclick: () => { sort = on ? { key, dir: -sort.dir } : { key, dir: cols[key][2] }; render(); } },
            cols[key][0], h('span.arrow', on ? (sort.dir === 1 ? '▲' : '▼') : '↕')));
      };
      mount(host, visible.length ? h('div.table-wrap', h('table.freqs',
        h('thead', h('tr', th('freq'), th('count'), hasPrev ? th('change', 'wide-only') : null, th('time', 'wide-only'), th('quality', 'wide-only'), th('last'), h('th', ''))),
        h('tbody', visible.map((f) => h('tr.pick', { onclick: () => go({ sel: f.key }) },
          h('td', link({ sel: f.key }, { class: 'mono' }, labelOf(f)), f.name ? h('div.small.muted', f.name) : null),
          h('td', h('div.count', h('span.mono', num(f.count)), h('span.share-bar', h('i', { style: { width: `${Math.max(1, 100 * f.count / most)}%` } })))),
          hasPrev ? h('td.small.wide-only', changeOf(f)) : null,
          h('td.mono.wide-only', fmtDuration(f.duration)),
          h('td.wide-only', qualityBadge(f.quality)),
          h('td.small.muted', fmtAgo(f.last)),
          h('td', h('div.actions', h('button.ghost.small', { title: t('Open its recordings'), 'aria-label': t('Open its recordings'), onclick: (e) => { e.stopPropagation(); toRecordings(f.key); } },
            icon('library'), h('span.wide-only', t('Recordings')))))))))) : h('div.empty', t('Nothing matches these filters.')),
      rows.length > visible.length ? h('div.row', { style: { justifyContent: 'center' } },
        h('button.ghost', { onclick: () => { showAll = true; render(); } }, t('Show all {n}', { n: num(rows.length) }))) : null);
    };
    if (!s.summary.new) onlyNew = false;
    render();
    return h('section.card', h('div.card-head.wrap', h('h2', t('Frequencies')),
      s.summary.new ? seg([['', t('All')], ['new', t('New: {n}', { n: num(s.summary.new) })]], onlyNew ? 'new' : '', (v) => { onlyNew = !!v; syncCsv(); render(); }) : null,
      h('input', { type: 'search', placeholder: t('Filter…'), value: freqQ, style: { width: 'min(220px, 100%)' }, oninput: (e) => { freqQ = e.target.value; syncCsv(); render(); } })), host);
  }

  async function load() {
    const mine = ++asked;
    body.classList.add('stale');        // the previous figures stay, dimmed, until the new ones are here
    let s;
    syncCsv();
    try {
      s = await api.get('/api/library/stats' + qs(periodParams()));
    }
    catch (e) { if (mine === asked) { body.classList.remove('stale'); errorToast(e); } return; }
    if (mine !== asked) return;
    const firstTime = !last;
    last = s;
    body.classList.remove('stale');
    draw();
    if (firstTime && scrolls.has(hashOf(at))) { page.scrollTop = scrolls.get(hashOf(at)); scrolls.delete(hashOf(at)); }
  }
  renderFilter();
  api.get('/api/library/facets').then((f) => { facets = f; renderFilter(); if (last) draw(); }).catch(() => {});
  load();
  return {};
}
