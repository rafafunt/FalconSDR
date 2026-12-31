// "Messages": what the add-on decoders found - ACARS and APRS from the scanner, rtl_433 sensors and VDL2
// from their programs. Newest first; repeats are folded into one row with a counter; VDL2 link-layer chatter
// is hidden unless asked for; sensors are shown as one card per device. Also used by the Listen page while an
// external program holds the receiver (eventLine).
import { api, copyText, debounce, fmtChannel, fmtExact, fmtTime, h, icon, mount, qs, select, seg, t } from '../core.js';
import { S, cfg, on } from '../state.js';
import { csvCell, freqSelKey } from './channels-csv.js';
import { gallery, livePanel, textExport, thumbnail } from './ham.js';

export const NAMES = () => ({ acars: 'ACARS', aprs: 'APRS', tetra: 'TETRA', rtl_433: t('Sensors'), wmbusmeters: 'wM-Bus', vdl2: 'VDL2', sstv: 'SSTV', cw: 'CW', rtty: 'RTTY', psk: 'PSK' });
const MAX_ROWS = 800;
const RENDER_STEP = 100;
const REPEAT_WINDOW_S = 180;
const VALID_RANGES = new Set(['300', '3600', '86400', '0']);
const VALID_SORTS = new Set(['new', 'old', 'count']);
const VALID_VIEWS = new Set(['items', 'who']);

// How much of VDL2 to show: only ACARS messages (the text), those and other data frames, or everything
// including the acknowledgements and polls that make up most of the traffic.
const LEVELS = () => [['acars', t('Messages')], ['data', t('Messages and data')], ['all', t('All frames')]];
export const vdl2Level = () => { try { return localStorage.getItem('vdl2Level') || 'acars'; } catch { return 'acars'; } };
export const passes = (e) => e.kind !== 'vdl2' || vdl2Level() === 'all' || (vdl2Level() === 'data' ? e.layer !== 'link' : e.layer === 'acars');
export function levelControl(onchange) {
  return seg(LEVELS(), vdl2Level(), (v) => { try { localStorage.setItem('vdl2Level', v); } catch { /* private window */ } onchange(); });
}

const pref = (k, d) => { try { const v = localStorage.getItem(k); return v === null ? d : v === '1'; } catch { return d; } };
const setPref = (k, v) => { try { localStorage.setItem(k, v ? '1' : '0'); } catch { /* private window */ } };

// Precomputed lowercase search text per event (WeakMap avoids mutating event objects or running JSON.stringify per keystroke).
const searchCache = new WeakMap();
function searchTextOf(e) {
  let txt = searchCache.get(e);
  if (txt !== undefined) return txt;
  const parts = [
    e.addon, e.kind, e.summary, e.text, e.comment, e.registration, e.flight, e.label,
    e.source, e.to, e.src, e.dst, e.model, e.device_id !== undefined && e.device_id !== null ? `#${e.device_id}` : '',
    e.channel !== undefined && e.channel !== null ? `ch ${e.channel}` : '',
    e.category, e.mode, e.frame_type, e.type, e.subtype, e.gssi ? `gssi ${e.gssi}` : '',
    e.issi ? `issi ${e.issi}` : '', e.mcc !== undefined ? `mcc ${e.mcc} mnc ${e.mnc}` : '',
    e.freq_hz ? `${fmtChannel(e.freq_hz)} ${fmtExact(e.freq_hz)}` : '',
  ];
  if (Array.isArray(e.readings)) {
    for (const r of e.readings) parts.push(r.label, r.key, r.value, r.unit);
  }
  if (Array.isArray(e.status)) {
    for (const s of e.status) parts.push(s.key, s.value);
  }
  if (e.fields && typeof e.fields === 'object') {
    for (const [k, v] of Object.entries(e.fields)) parts.push(k, v);
  }
  txt = parts.filter((x) => x !== undefined && x !== null && x !== '').join(' ').toLowerCase();
  searchCache.set(e, txt);
  return txt;
}

const csvSafe = (val) => {
  const s = val === null || val === undefined ? '' : String(val);
  return s && ['=', '+', '-', '@', '\t', '\r'].includes(s[0]) ? "'" + s : s;
};

function cleanRawEvent(e) {
  return Object.fromEntries(Object.entries(e).filter(([k]) => !['id', 'summary'].includes(k)));
}

function downloadBlob(text, mime, filename) {
  const url = URL.createObjectURL(new Blob([text], { type: mime }));
  h('a', { href: url, download: filename }).click();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
}

// -- readings of a sensor, with units ------------------------------------------------------------------
// The server names and classifies what a device measures (addons/sensors.py): e.readings = [{key, label, unit, value}],
// e.status = [{key, value}] (door open, alarm...), e.category, e.primary. Older stored events only have e.fields.
const LEGACY_UNITS = { temperature_C: ['Temperature', '°C'], temperature_F: ['Temperature', '°F'], humidity: ['Humidity', '%'], pressure_kPa: ['Pressure', 'kPa'],
  pressure_hPa: ['Pressure', 'hPa'], wind_avg_km_h: ['Wind', 'km/h'], wind_dir_deg: ['Wind direction', '°'], rain_mm: ['Rain', 'mm'] };
const CATEGORY = () => ({ thermometer: t('Thermometer'), weather: t('Weather station'), tpms: t('Tyre pressure'), energy: t('Power and energy'),
  meter: t('Utility meter'), security: t('Door, motion or alarm'), remote: t('Remote control'), tank: t('Tank level'), soil: t('Soil'),
  air: t('Air quality'), lightning: t('Lightning'), other: t('Device') });
const readingText = (r) => `${r.value}${r.unit ? ' ' + (r.unit === 'yr' ? t('yr') : r.unit) : ''}`;
const isPlain = (r) => ['Temperature', 'Humidity'].includes(r.label.split(' ')[0]);
const fmtSignedDelta = (delta, unit) => {
  const rounded = Math.round(delta * 10000) / 10000;
  if (!rounded) return '';
  const sign = rounded > 0 ? '+' : '';
  const base = `${sign}${rounded}${unit ? ' ' + unit : ''}`;
  if (unit === 'm³' && Math.abs(rounded) < 1) return `${base} (${sign}${Math.round(rounded * 1000)} L)`;
  return base;
};
const sensorSig = (e) => `${readingsOf(e).map((r) => `${r.key}=${r.value}`).join('|')}#${(e.status || []).map((s) => `${s.key}=${s.value}`).join('|')}`;
function collapseHistory(events) {
  const runs = [];
  for (const e of events) {
    const sig = sensorSig(e);
    const prev = runs[runs.length - 1];
    if (prev && prev.sig === sig) { prev.last = e; prev.count += 1; }
    else runs.push({ sig, first: e, last: e, count: 1 });
  }
  return runs;
}

export function readingsOf(e) {
  if (Array.isArray(e.readings)) return e.readings;
  return Object.entries(LEGACY_UNITS).filter(([k]) => (e.fields || {})[k] !== undefined)
    .map(([k, [label, unit]]) => ({ key: k, label, unit, value: e.fields[k] }));
}
const WARN_STATUS = new Set(['alarm', 'tamper', 'leaking', 'leak', 'water', 'flood', 'smoke', 'fire', 'freeze', 'frost', 'panic', 'sos', 'fault', 'fast_leak', 'burst']);
const statusText = (x) => {
  if (x.key === 'meter_type' || x.key === 'manufacturer') return t(String(x.value));
  if (x.key === 'meter_status' || x.key === 'billing_date' || x.key === 'serial_no') return String(x.value);
  if (x.key === 'encryption') return x.value === 'encrypted' ? t('Encrypted') : t('Manufacturer format (encrypted)');
  if (x.key === 'state' || x.key === 'event') return STATE()[String(x.value)] || String(x.value);
  if (ALARM()[x.key]) return ALARM()[x.key];
  return `${x.key} ${x.value}`;
};
const STATE = () => ({ open: t('open'), closed: t('closed'), motion: t('motion'), heartbeat: t('check-in') });
const ALARM = () => ({ alarm: t('alarm'), tamper: t('tampering'), leak: t('leak'), leaking: t('leak'), water: t('water'), flood: t('flood'), smoke: t('smoke'), fire: t('fire'), motion: t('motion') });
// "alarm 0" is no news: such a chip appears only when it says something.
const newsworthy = (x) => !(ALARM()[x.key] && [0, '0', false].includes(x.value));
const statusChip = (x) => {
  let cls = '';
  if (x.key === 'meter_status') cls = String(x.value).toUpperCase() === 'OK' ? 'good' : 'warn';
  else if (WARN_STATUS.has(x.key) && +x.value) cls = 'warn';
  return h('span.chip', { class: cls }, statusText(x));
};
const batteryChip = (e) => {
  const v = (e.fields || {}).battery_ok;
  return v === undefined ? null : h('span.chip', { class: v ? 'good' : 'warn' }, v ? t('battery OK') : t('battery low'));
};
const deviceName = (e) => `${e.model}${e.device_id !== undefined && e.device_id !== null ? ` #${e.device_id}` : ''}${e.channel !== undefined && e.channel !== null ? ` · ${t('ch')} ${e.channel}` : ''}`;

// -- one line --------------------------------------------------------------------------------------------
const mapLink = (e) => (e.lat !== undefined && e.lon !== undefined
  ? h('a', { href: `https://www.openstreetmap.org/?mlat=${e.lat}&mlon=${e.lon}#map=12/${e.lat}/${e.lon}`, target: '_blank', rel: 'noopener', onclick: (ev) => ev.stopPropagation() }, t('Map')) : null);

const APRS_TYPE = () => ({ position: t('position'), 'position (Mic-E)': t('position'), status: t('status'), message: t('message'), weather: t('weather'), object: t('object') });

function body(e) {
  if (e.kind === 'sensor') {
    return [h('b', deviceName(e)), ...readingsOf(e).slice(0, 4).map((r) => h('span', isPlain(r) ? readingText(r) : `${t(r.label)} ${readingText(r)}`)),
      ...(e.status || []).filter(newsworthy).slice(0, 3).map(statusChip), batteryChip(e)];
  }
  if ((e.kind === 'acars' || e.kind === 'vdl2') && (e.registration || e.text)) {
    return [h('b', e.registration || ''), e.flight ? h('span.muted', e.flight) : null, e.label ? h('span.chip', e.label) : null,
      e.text ? h('span.mono.msg-text', e.text) : null];
  }
  if (e.kind === 'vdl2') return [h('span.muted', `${e.src || '?'} → ${e.dst || '?'}`), h('span.chip', e.frame_type || '?')];
  if (e.kind === 'aprs') {
    const where = e.lat !== undefined ? `${(+e.lat).toFixed(4)}, ${(+e.lon).toFixed(4)}` : '';
    return [h('b', e.source), h('span.muted', APRS_TYPE()[e.type] || e.type || ''), where ? h('span', where) : null, e.comment || e.text ? h('span', e.comment || e.text) : null, mapLink(e)];
  }
  if (e.kind === 'text') return [h('span.chip', e.mode), h('span.mono.msg-text', e.text)];
  if (e.kind === 'sstv') {
    return [h('b', e.mode), e.complete ? null : h('span.chip.warn', t('incomplete')), e.image ? thumbnail(e.image) : null];
  }
  if (e.kind === 'tetra') {
    const sub = e.subtype || '';
    if (sub === 'sync') {
      return [h('b', `MCC ${e.mcc} / MNC ${e.mnc}`), h('span.chip', `CC ${e.cc}`), h('span.muted', `TS ${e.ts || 1}`)];
    }
    if (sub === 'sysinfo') {
      return [h('b', `MCC ${e.mcc} / MNC ${e.mnc}`), h('span.chip', `LA ${e.la}`),
        h('span.chip', { class: e.encrypted ? 'warn' : 'good' }, e.encrypted ? t('Encrypted network') : t('Clear network'))];
    }
    if (sub === 'call') {
      return [h('b', `GSSI ${e.gssi || 0}`), e.issi ? h('span.muted', `← ISSI ${e.issi}`) : null,
        h('span.chip', e.event || 'call'), h('span.muted', `TS ${e.ts || 1}`)];
    }
    if (sub === 'encrypted') {
      return [h('b', e.gssi ? `GSSI ${e.gssi}` : t('Encrypted')), h('span.chip.warn', t('Encrypted (muted)')),
        h('span.muted', `TS ${e.ts || 1}`)];
    }
    if (sub === 'sds') {
      return [h('b', `ISSI ${e.src || 0}`), h('span.muted', `→ ${e.dst || 0}`), h('span.chip', 'SDS'),
        e.text ? h('span.mono.msg-text', e.text) : null];
    }
    if (sub === 'lip') {
      const where = e.lat !== undefined ? `${(+e.lat).toFixed(4)}, ${(+e.lon).toFixed(4)}` : '';
      return [h('b', `ISSI ${e.src || 0}`), h('span.chip', 'LIP'), where ? h('span', where) : null, mapLink(e)];
    }
  }
  return [h('span', e.summary)];
}

export function whoOf(e) {
  if (e.kind === 'sensor') return `${e.model} #${e.device_id}`;      // as the summary spells it, so the search finds it
  if (e.kind === 'tetra') {
    if (e.gssi) return `GSSI ${e.gssi}`;
    if (e.src) return `ISSI ${e.src}`;
    if (e.mcc !== undefined) return `MCC ${e.mcc} / MNC ${e.mnc}`;
  }
  return e.registration || e.source || e.src || e.model || '';
}

// What a message says, as a table a person can read. Everything else the decoder reported is in the raw data.
function facts(e, count, times) {
  const time = (ts) => new Date(ts * 1000).toLocaleString();
  const rows = [
    [t('Received'), count > 1 ? t('{n} times: {list}', { n: count, list: times.map((x) => fmtTime(new Date(x * 1000).toISOString())).join(', ') }) : time(e.ts)],
    [t('Decoder'), NAMES()[e.addon] || e.addon],
    [t('Frequency'), e.freq_hz ? `${fmtChannel(e.freq_hz)} MHz` : ''],
    [t('Sender'), e.kind === 'sensor' ? deviceName(e) : whoOf(e)],
    [t('Recipient'), e.to || (e.kind === 'vdl2' || e.kind === 'tetra' ? e.dst : '')],
    [t('Flight'), e.flight],
    [t('Message label'), e.kind === 'acars' || e.kind === 'vdl2' ? e.label : ''],
    [t('Text'), e.text],
    [t('Comment'), e.comment],
    [t('Position'), e.lat !== undefined && e.lon !== undefined ? [`${(+e.lat).toFixed(5)}, ${(+e.lon).toFixed(5)} `, mapLink(e)] : ''],
    ...(e.kind === 'sensor' ? readingsOf(e).map((r) => [t(r.label), readingText(r)]) : []),
    [t('Signal level'), typeof e.sig_level === 'number' ? `${e.sig_level.toFixed(1)} dB` : ''],
  ];
  return h('dl.msg-facts', ...rows.filter(([, v]) => v !== undefined && v !== null && v !== '').flatMap(([k, v]) => [h('dt', k), h('dd', v)]));
}

// onPick(text): clicking the sender's or the sensor's name filters by it (Messages page).
export function eventLine(e, count = 1, onPick = null) {
  const names = NAMES();
  const parts = body(e);
  const who = whoOf(e);
  if (onPick && who && parts[0] && parts[0].tagName === 'B') {
    parts[0] = h('b.pick', { title: t('Show only this'), tabindex: 0, role: 'button', onclick: (ev) => { ev.stopPropagation(); onPick(who); },
      onkeydown: (ev) => { if (ev.key === 'Enter') { ev.stopPropagation(); onPick(who); } } }, parts[0].textContent);
  }
  return h('div.row.msg-line', { style: { gap: '10px', alignItems: 'baseline', flexWrap: 'wrap' } },
    h('span.mono.small.muted', fmtTime(new Date(e.ts * 1000).toISOString())),
    h('span.chip', names[e.addon] || e.addon),
    e.freq_hz ? h('span.mono.small.muted', fmtChannel(e.freq_hz)) : null,
    ...parts, count > 1 ? h('span.chip.accent', `×${count}`) : null);
}

// -- grouping --------------------------------------------------------------------------------------------
export function fold(events) {
  const open = new Map();
  const groups = [];
  for (const e of events) {   // oldest first
    const key = `${e.addon}|${e.summary}|${e.image || ''}`;      // two pictures in one mode are not a repeat
    const g = open.get(key);
    if (g && e.ts - g.last.ts <= REPEAT_WINDOW_S) { g.count += 1; g.last = e; g.times.push(e.ts); g.ids.push(e.id); continue; }
    const fresh = { last: e, count: 1, times: [e.ts], ids: [e.id] };
    open.set(key, fresh);
    groups.push(fresh);
  }
  return groups;
}

const prefS = (k, d) => { try { return localStorage.getItem(k) || d; } catch { return d; } };
const setPrefS = (k, v) => { try { localStorage.setItem(k, v); } catch { /* private window */ } };

export function messagesView(root, hash = location.hash) {
  let rows = [];
  let lastId = 0;
  let filter = '';
  let query = '';
  let rawQuery = '';
  let paused = false;
  let timer = null;
  let fold_ = pref('msgFold', true);
  let range = +prefS('msgRange', '3600');        // seconds back; 0 = everything
  let sort = prefS('msgSort', 'new');            // new | old | count
  let view = prefS('msgView', 'items');          // items | who
  let freq = '';
  let clearedAt = +prefS('msgClearedAt', '0');   // "Clear list" hides what came before, here only - nothing is deleted
  let freqSig = '';
  let renderLimit = RENDER_STEP;
  const open = new Set();
  const resetLimit = () => { renderLimit = RENDER_STEP; };

  // Restore URL filters (shareable links & browser Back/Forward support).
  const rawHash = hash.includes('?') ? hash.slice(hash.indexOf('?') + 1) : '';
  if (rawHash) {
    // Reset omitted URL defaults so Back/Forward and shared links aren't skewed by localStorage.
    range = 3600;
    sort = 'new';
    view = 'items';
    fold_ = true;
    const p = new URLSearchParams(rawHash);
    if (p.has('addon')) filter = p.get('addon') || '';
    if (p.has('q')) { rawQuery = p.get('q') || ''; query = rawQuery.trim().toLowerCase(); }
    const rawFreq = p.get('freq') || '';
    if (/^\d+$/.test(rawFreq)) freq = rawFreq;
    if (VALID_RANGES.has(p.get('range'))) range = +p.get('range');
    if (VALID_SORTS.has(p.get('sort'))) sort = p.get('sort');
    if (VALID_VIEWS.has(p.get('view'))) view = p.get('view');
    if (p.has('fold')) fold_ = p.get('fold') !== '0';
  } else if (history.state && history.state.msgFilters) {
    // Browser Back/Forward landed on an unfiltered #/messages entry we pushed earlier.
    range = 3600;
    sort = 'new';
    view = 'items';
    fold_ = true;
  }
  const handed = sessionStorage.getItem('msgQuery');       // from the statistics: "show me this one"
  if (handed) {
    sessionStorage.removeItem('msgQuery');
    range = 0;
    rawQuery = handed;
    query = handed.trim().toLowerCase();
  }

  function hashForFilters() {
    return '#/messages' + qs({
      addon: filter || '',
      q: rawQuery.trim(),
      freq: freq || '',
      range: range !== 3600 ? String(range) : '',
      sort: sort !== 'new' ? sort : '',
      view: view !== 'items' ? view : '',
      fold: !fold_ ? '0' : '',
    });
  }

  function syncUrl(push = false) {
    const next = hashForFilters();
    if (next === location.hash && history.state && history.state.msgFilters) return;
    if (push && next !== location.hash) history.pushState({ msgFilters: true }, '', next);
    else history.replaceState({ msgFilters: true }, '', next);
  }
  syncUrl(false);

  let alive = true;
  const list = h('div.msg-list');
  const chips = h('div.row.msg-chips');
  const activeBar = h('div.row.wrap.small.muted.msg-active');
  const levelRow = h('div.row.wrap');
  const hidden = h('div');
  const debouncedSearch = debounce(() => { if (!alive) return; resetLimit(); syncUrl(false); draw(); }, 150);
  const search = h('input', {
    type: 'search', placeholder: t('Search…'), value: rawQuery,
    oninput: (e) => { rawQuery = e.target.value; query = rawQuery.trim().toLowerCase(); debouncedSearch(); },
  });
  const pauseBtn = h('button.ghost', {
    onclick: () => {
      paused = !paused;
      pauseBtn.textContent = paused ? t('Resume') : t('Pause');
      pauseBtn.classList.toggle('on', paused);
    },
  }, t('Pause'));
  const clearBtn = h('button.ghost', { title: t('Hides the messages received so far from this list. Nothing is deleted.'),
    onclick: () => { clearedAt = Date.now(); setPrefS('msgClearedAt', String(clearedAt)); resetLimit(); draw(); } }, t('Clear list'));
  const rangeLabels = () => ({ '300': t('Last 5 minutes'), '3600': t('Last hour'), '86400': t('Last 24 hours'), '0': t('Everything') });
  const rangeSel = select([['300', t('Last 5 minutes')], ['3600', t('Last hour')], ['86400', t('Last 24 hours')], ['0', t('Everything')]], String(range),
    (v) => { range = +v; setPrefS('msgRange', v); resetLimit(); syncUrl(true); draw(); }, { style: { width: 'auto' }, 'aria-label': t('Time range') });
  const sortSel = select([['new', t('Newest first')], ['old', t('Oldest first')], ['count', t('Most messages first')]], sort,
    (v) => { sort = v; setPrefS('msgSort', v); resetLimit(); syncUrl(false); draw(); }, { style: { width: 'auto' }, 'aria-label': t('Sort') });
  const viewSeg = seg([['items', t('Messages')], ['who', t('By sender')]], view, (v) => { view = v; setPrefS('msgView', v); resetLimit(); syncUrl(true); draw(); });
  let freqSel = h('span');
  const foldInput = h('input', { type: 'checkbox', checked: fold_, onchange: (e) => { fold_ = e.target.checked; setPref('msgFold', fold_); resetLimit(); syncUrl(false); draw(); } });
  const foldBox = h('label.switch.small', foldInput, h('span.label', t('Fold repeats')));
  const banner = h('div');
  const toolbar = h('div.row.wrap.msg-filters', { style: { gap: '10px' } }, rangeSel, sortSel, freqSel, foldBox, levelRow);
  // On a phone the filters are behind a button: they took more room than the messages.
  const filterBtn = h('button.ghost.msg-filter-btn', { 'aria-expanded': 'false', onclick: () => filterBtn.setAttribute('aria-expanded', String(toolbar.classList.toggle('open'))) }, t('Filters'));
  const controls = h('div.col.msg-controls', { style: { gap: '12px' } }, chips,
    h('div.row.wrap', { style: { gap: '10px' } }, viewSeg, search, h('span.spacer'), filterBtn, pauseBtn, clearBtn), toolbar, activeBar, hidden);
  const intro = h('div.msg-intro');
  const live = h('div.col.hidden', { style: { gap: '8px', margin: '0 0 12px' } });
  const exportRow = h('div');
  const pictures = h('div');
  let stopGallery = null;
  mount(root, h('div.page', h('div.page-head', h('h1', t('Messages'))),
    h('section.card.msg-page', banner, live, controls, exportRow, pictures, intro, list)));
  const stopLive = livePanel(live, NAMES);

  // Nothing received yet: say what this page is and where to switch the decoders on.
  function drawIntro() {
    const names = NAMES();
    const on_ = cfg().addons.enabled.filter((id) => names[id]).map((id) => names[id]);
    mount(intro,
      h('h2', { style: { margin: '0 0 6px' } }, t('What is this page?')),
      h('p', { style: { margin: '0 0 8px' } }, t('Whatever the add-on decoders read appears here: readings of weather stations, sensors and meters, text messages, positions and pictures.')),
      h('p.muted', { style: { margin: '0 0 12px' } }, on_.length
        ? t('Switched on: {list}. Waiting for the first message - the scanner has to visit their channels.', { list: on_.join(', ') })
        : t('No add-on is switched on yet.')),
      h('button.primary', { onclick: () => { location.hash = '#/addons'; } }, icon('addons'), on_.length ? t('Add-on settings') : t('Go to Add-ons and switch one on')));
  }

  const pick = (who) => { rawQuery = who; query = who.trim().toLowerCase(); search.value = who; resetLimit(); syncUrl(true); draw(); };

  function clearFilters() {
    filter = '';
    rawQuery = '';
    query = '';
    search.value = '';
    freq = '';
    if (freqSel.tagName === 'SELECT') freqSel.value = '';
    range = 3600;
    rangeSel.value = '3600';
    setPrefS('msgRange', '3600');
    resetLimit();
    syncUrl(true);
    draw();
  }

  function exportCsv(events) {
    if (!events.length) return;
    const names = NAMES();
    const lines = [['time_utc', 'decoder', 'frequency_mhz', 'sender', 'summary', 'text'].join(',')];
    for (const e of events) {
      const iso = new Date(e.ts * 1000).toISOString().slice(0, 19).replace('T', ' ') + ' UTC';
      const freqMhz = e.freq_hz ? fmtExact(e.freq_hz) : '';
      lines.push([
        iso, names[e.addon] || e.addon, freqMhz, csvSafe(whoOf(e)),
        csvSafe(e.summary || ''), csvSafe(e.text || e.comment || ''),
      ].map(csvCell).join(','));
    }
    const stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-');
    downloadBlob('\ufeff' + lines.join('\r\n') + '\r\n', 'text/csv;charset=utf-8', `falconsdr-messages-${stamp}.csv`);
  }

  function exportJson(events) {
    if (!events.length) return;
    const stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-');
    downloadBlob(JSON.stringify(events.map(cleanRawEvent), null, 2) + '\n', 'application/json;charset=utf-8', `falconsdr-messages-${stamp}.json`);
  }

  // -- what is shown ---------------------------------------------------------------------------------------
  function selected() {
    const since = range ? Date.now() / 1000 - range : 0;
    return rows.filter((e) => passes(e) && e.ts * 1000 > clearedAt && e.ts >= since && (!filter || e.addon === filter)
      && (!freq || String(e.freq_hz) === freq) && (!query || searchTextOf(e).includes(query)));
  }

  function drawChips(base) {
    const names = NAMES();
    const counts = {};
    for (const r of base) counts[r.addon] = (counts[r.addon] || 0) + 1;
    const ids = Object.keys(names).filter((id) => counts[id] || cfg().addons.enabled.includes(id) || filter === id);
    mount(chips, ...['', ...ids].map((id) => h('button', { class: id === filter ? 'primary' : 'ghost', onclick: () => { filter = id; resetLimit(); syncUrl(true); draw(); } },
      id ? `${names[id]}${counts[id] ? ` · ${counts[id]}` : ''}` : t('All'))));
  }

  function drawToolbar() {
    // The frequency list follows what has been received; rebuilt only when it changes (an open list must not close).
    const freqs = [...new Set(rows.filter((e) => e.freq_hz).map((e) => e.freq_hz))].sort((a, b) => a - b);
    const sig = freqs.join(',');
    if (sig !== freqSig) {
      freqSig = sig;
      const next = select([['', t('All frequencies')], ...freqs.map((f) => [String(f), fmtChannel(f)])], freq,
        (v) => { freq = v; resetLimit(); syncUrl(true); draw(); }, { style: { width: 'auto' }, 'aria-label': t('Frequency') });
      freqSel.replaceWith(next);
      freqSel = next;
    }
    freqSel.classList.toggle('hidden', freqs.length < 2);
    const hasVdl2 = rows.some((r) => r.kind === 'vdl2') && (!filter || filter === 'vdl2');
    mount(levelRow, hasVdl2 ? h('div.row', h('span.small.muted', 'VDL2'), levelControl(draw)) : null);
    foldBox.classList.toggle('hidden', filter === 'rtl_433' || filter === 'wmbusmeters' || view === 'who');
    const n = rows.filter((e) => e.ts * 1000 <= clearedAt).length;
    mount(hidden, n ? h('p.small.muted', { style: { margin: '8px 0 0' } }, t('{n} earlier messages are hidden.', { n }), ' ',
      h('a', { href: '#', onclick: (ev) => { ev.preventDefault(); clearedAt = 0; setPrefS('msgClearedAt', '0'); draw(); } }, t('Show them'))) : null);
  }

  function drawActiveBar(base, shownLabel) {
    const names = NAMES();
    const pills = [];
    if (filter) pills.push(h('button.chip.accent', { onclick: () => { filter = ''; resetLimit(); syncUrl(true); draw(); } }, `${names[filter] || filter} ×`));
    if (freq) pills.push(h('button.chip.accent', { onclick: () => { freq = ''; if (freqSel.tagName === 'SELECT') freqSel.value = ''; resetLimit(); syncUrl(true); draw(); } }, `${fmtChannel(+freq)} MHz ×`));
    if (query) pills.push(h('button.chip.accent', { onclick: () => { rawQuery = ''; query = ''; search.value = ''; resetLimit(); syncUrl(true); draw(); } }, `“${rawQuery.trim()}” ×`));
    if (range !== 3600) {
      pills.push(h('button.chip.accent', { onclick: () => { range = 3600; rangeSel.value = '3600'; setPrefS('msgRange', '3600'); resetLimit(); syncUrl(true); draw(); } }, `${rangeLabels()[String(range)] || ''} ×`));
    }
    const exportBtns = base.length ? [
      h('button.ghost.small', { onclick: () => exportCsv(base), title: t('Export filtered messages as CSV') }, icon('download'), t('Export CSV')),
      h('button.ghost.small', { onclick: () => exportJson(base), title: t('Export filtered messages as JSON') }, icon('download'), t('Export JSON')),
    ] : [];
    mount(activeBar,
      h('span', shownLabel),
      ...pills,
      pills.length ? h('button.ghost.small', { onclick: clearFilters }, t('Clear filters')) : null,
      h('span.spacer'),
      ...exportBtns);
  }

  function sensorCards(events) {
    const devices = new Map();
    for (const e of events) {
      const key = deviceName(e) + e.model;
      const d = devices.get(key) || { last: e, count: 0, history: [] };
      d.last = e; d.count += 1; d.history.push(e);
      devices.set(key, d);
    }
    const order = { new: (a, b) => b.last.ts - a.last.ts, old: (a, b) => a.history[0].ts - b.history[0].ts, count: (a, b) => b.count - a.count };
    const cards = [...devices.values()].sort(order[sort]).map((d) => {
      const e = d.last;
      const readings = readingsOf(e);
      const main = readings.find((r) => r.key === e.primary) || readings[0];
      const rest = readings.filter((r) => r !== main).slice(0, 4);
      const runs = collapseHistory(d.history);
      const primaryNum = (ev) => {
        const r = readingsOf(ev).find((x) => x.key === ev.primary) || readingsOf(ev)[0];
        return r && typeof r.value === 'number' ? r : null;
      };
      const firstMain = primaryNum(d.history[0]);
      const lastMain = primaryNum(e);
      const totalDelta = firstMain && lastMain && firstMain.key === lastMain.key ? lastMain.value - firstMain.value : 0;
      const deltaLabel = totalDelta ? fmtSignedDelta(totalDelta, lastMain.unit) : '';
      const changes = Math.max(0, runs.length - 1);
      const id = `s${e.model}${e.device_id}${e.channel}`;
      const toggleSensor = () => { if (open.has(id)) open.delete(id); else open.add(id); draw(); };
      const footer = changes > 0
        ? t('last {time} · {n} readings · {c} changes', { time: fmtTime(new Date(e.ts * 1000).toISOString()), n: d.count, c: changes })
        : (d.count >= 5
          ? t('last {time} · {n} readings · unchanged', { time: fmtTime(new Date(e.ts * 1000).toISOString()), n: d.count })
          : t('last {time} · {n} readings', { time: fmtTime(new Date(e.ts * 1000).toISOString()), n: d.count }));
      const shownRuns = runs.slice(-12);
      return h('div.sensor', { tabindex: 0, role: 'button', onclick: toggleSensor,
        onkeydown: (ev) => { if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); toggleSensor(); } } },
        h('div.row', h('b', deviceName(e)), h('span.spacer'), deltaLabel ? h('span.chip.accent', deltaLabel) : null, batteryChip(e)),
        h('div.faint.small', CATEGORY()[e.category || 'other'] || ''),
        main ? h('div.big', `${isPlain(main) ? '' : t(main.label) + ' '}${readingText(main)}`) : h('div.row.wrap', { style: { gap: '4px', minHeight: '34px' } }, ...(e.status || []).filter(newsworthy).map(statusChip)),
        h('div.small.muted', rest.map((r) => `${isPlain(r) ? '' : t(r.label) + ' '}${readingText(r)}`).join(' · ')),
        main && (e.status || []).some(newsworthy) ? h('div.row.wrap', { style: { gap: '4px' } }, ...e.status.filter(newsworthy).map(statusChip)) : null,
        h('div.faint.small', footer),
        open.has(id) ? h('div.sensor-history', { onclick: (ev) => ev.stopPropagation() }, ...shownRuns.map((run, idx) => {
          const prevRun = idx > 0 ? shownRuns[idx - 1] : null;
          const prevM = prevRun ? primaryNum(prevRun.last) : null;
          const curM = primaryNum(run.last);
          const stepDelta = prevM && curM && prevM.key === curM.key ? fmtSignedDelta(curM.value - prevM.value, '') : '';
          const vals = readingsOf(run.last).map(readingText).join(' · ');
          const st = (run.last.status || []).map(statusText).join(' · ');
          const tFirst = fmtTime(new Date(run.first.ts * 1000).toISOString());
          const tLast = fmtTime(new Date(run.last.ts * 1000).toISOString());
          const when = run.count > 1 && tFirst !== tLast ? `${tFirst}–${tLast}` : tLast;
          return h('div.small.mono', `${when}  ${[vals, stepDelta ? `(${stepDelta})` : '', run.count > 1 ? `×${run.count}` : '', st].filter(Boolean).join(' · ')}`);
        }).reverse()) : null);
    });
    return { el: h('div.sensor-grid', ...cards), devices: devices.size };
  }

  function moreBar(shown, total, older = false) {
    const left = total - shown;
    if (left <= 0) return null;
    const step = Math.min(RENDER_STEP, left);
    return h('div.row.wrap', { style: { justifyContent: 'center', gap: '8px', padding: '12px 0 4px' } },
      h('span.small.muted', t('Showing {shown} of {total}', { shown, total })),
      h('button.ghost', { onclick: () => { renderLimit += RENDER_STEP; draw(); } },
        older ? t('Show older (+{n})', { n: step }) : t('Show more (+{n})', { n: step })),
      left > RENDER_STEP ? h('button.ghost', { onclick: () => { renderLimit = total; draw(); } }, t('Show all {n}', { n: total })) : null);
  }

  // One row per sender: how many messages, the latest one, and the whole thread on a click.
  function whoRows(events, limit) {
    const people = new Map();
    for (const e of events) {
      const who = whoOf(e) || NAMES()[e.addon];
      const g = people.get(who) || { who, events: [], addons: new Set() };
      g.events.push(e); g.addons.add(e.addon);
      people.set(who, g);
    }
    const order = { new: (a, b) => b.events[b.events.length - 1].ts - a.events[a.events.length - 1].ts, old: (a, b) => a.events[0].ts - b.events[0].ts, count: (a, b) => b.events.length - a.events.length };
    const sorted = [...people.values()].sort(order[sort]).slice(0, MAX_ROWS);
    const els = sorted.slice(0, limit).map((g) => {
      const last = g.events[g.events.length - 1];
      const said = body(last).slice(1).filter(Boolean);      // the last message, without the name that stands above it
      const id = `w${g.who}`;
      const toggleOpen = () => { if (open.has(id)) open.delete(id); else open.add(id); draw(); };
      return h('div.msg', { class: open.has(id) ? 'open' : '', tabindex: 0, role: 'button', onclick: toggleOpen,
        onkeydown: (ev) => { if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); toggleOpen(); } } },
      h('div.row', { style: { gap: '10px', alignItems: 'baseline', flexWrap: 'wrap' } },
        h('b', g.who), ...[...g.addons].map((x) => h('span.chip', NAMES()[x] || x)),
        h('span.chip.accent', { title: t('{n} messages', { n: g.events.length }) }, `×${g.events.length}`), h('span.spacer'),
        h('span.mono.small.muted', fmtTime(new Date(last.ts * 1000).toISOString()))),
      h('div.row.muted.small.msg-last', ...(said.length ? said : [t('no text')])),
      open.has(id) ? h('div.col', { style: { gap: '2px', marginTop: '6px' }, onclick: (ev) => ev.stopPropagation() }, ...fold(g.events).slice(-30).reverse().map((x) => eventLine(x.last, x.count))) : null);
    });
    return { els, senders: people.size, totalCapped: sorted.length };
  }

  function detailActions(e) {
    const who = whoOf(e);
    const copyVal = e.text || e.comment || e.summary || '';
    const freqKey = e.freq_hz ? freqSelKey(e.freq_hz) : '';
    return h('div.row.wrap.msg-actions',
      copyVal ? h('button.ghost.small', { onclick: () => copyText(copyVal) }, icon('text'), t('Copy text')) : null,
      h('button.ghost.small', { onclick: () => copyText(JSON.stringify(cleanRawEvent(e), null, 2)) }, icon('copy'), t('Copy JSON')),
      who && query !== who.toLowerCase() ? h('button.ghost.small', { onclick: () => pick(who) }, t('Only this sender')) : null,
      freqKey ? h('a.btn.ghost.small', { href: `#/recordings?sel=${encodeURIComponent(freqKey)}` }, icon('library'), t('Open recordings')) : null,
      freqKey ? h('a.btn.ghost.small', { href: `#/stats?sel=${encodeURIComponent(freqKey)}` }, icon('stats'), t('Statistics')) : null);
  }

  function draw() {
    const empty = !rows.length;
    controls.classList.toggle('hidden', empty);
    intro.classList.toggle('hidden', !empty);
    if (filter === 'sstv' && !empty) { if (!stopGallery) stopGallery = gallery(pictures); } else if (stopGallery) { stopGallery(); stopGallery = null; mount(pictures); }
    if (empty) { drawIntro(); mount(list); return; }
    const base = selected();
    mount(exportRow, ['cw', 'rtty', 'psk'].includes(filter) ? textExport(base) : null);
    drawChips(rows.filter((e) => passes(e) && e.ts * 1000 > clearedAt));
    drawToolbar();
    if (!base.length) {
      drawActiveBar(base, t('{n} messages', { n: 0 }));
      // Something was received, only not in the chosen time range: say so and offer the way out.
      const older = range && !filter && !query && !freq ? rows.filter((e) => passes(e) && e.ts * 1000 > clearedAt).length : 0;
      mount(list, older
        ? h('div.empty', h('p', t('Nothing in this time range, but {n} older messages are stored.', { n: older })),
          h('button.primary', { onclick: () => { range = 0; rangeSel.value = '0'; setPrefS('msgRange', '0'); syncUrl(true); draw(); } }, t('Show everything')))
        : h('div.empty', rows.length ? t('Nothing matches the filters.') : t('Nothing decoded yet. Turn an add-on on in Add-ons and scan a band that contains its channels.')));
      return;
    }
    if (filter === 'rtl_433' || filter === 'wmbusmeters') {
      const { el, devices } = sensorCards(base);
      drawActiveBar(base, t('{d} devices · {n} readings', { d: devices, n: base.length }));
      mount(list, el);
      return;
    }
    if (view === 'who') {
      const { els, senders, totalCapped } = whoRows(base, renderLimit);
      drawActiveBar(base, t('{s} senders · {n} messages', { s: senders, n: base.length }));
      mount(list, ...els, moreBar(els.length, totalCapped, sort === 'new'));
      return;
    }
    let groups = fold_ ? fold(base) : base.map((e) => ({ last: e, count: 1, times: [e.ts], ids: [e.id] }));
    const totalGroups = groups.length;
    if (sort === 'count') groups = [...groups].sort((a, b) => b.count - a.count || b.last.ts - a.last.ts);
    else if (sort === 'new') groups = [...groups].sort((a, b) => b.last.id - a.last.id);      // a repeat brings its row back to the top
    groups = groups.slice(0, MAX_ROWS);
    const visible = groups.slice(0, renderLimit);
    const label = fold_ && totalGroups !== base.length
      ? t('{g} groups · {n} messages', { g: totalGroups, n: base.length })
      : t('{n} messages', { n: base.length });
    drawActiveBar(base, label);
    mount(list, ...visible.map((g) => {
      const e = g.last;
      // Folded groups replace g.last with a new event id on each repeat; carry the open state forward so the expanded JSON stays open.
      const isOpen = g.ids.some((id) => open.has(id));
      if (isOpen && !open.has(e.id)) {
        for (const id of g.ids) open.delete(id);
        open.add(e.id);
      }
      const toggleOpen = () => {
        if (g.ids.some((id) => open.has(id))) { for (const id of g.ids) open.delete(id); }
        else open.add(e.id);
        draw();
      };
      const raw = `raw${[...g.ids][0]}`;
      const detail = isOpen ? h('div.msg-more', { onclick: (ev) => ev.stopPropagation() },
        detailActions(e),
        facts(e, g.count, g.times),
        h('details', { open: open.has(raw), ontoggle: (ev) => { if (ev.target.open) open.add(raw); else open.delete(raw); } },
          h('summary', t('Raw data')),
          h('pre.msg-detail', JSON.stringify(cleanRawEvent(e), null, 2)))) : null;
      return h('div.msg', { class: isOpen ? 'open' : '', tabindex: 0, role: 'button', onclick: toggleOpen,
        onkeydown: (ev) => { if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); toggleOpen(); } } },
      eventLine(e, g.count, pick), detail);
    }), moreBar(visible.length, groups.length, sort === 'new'));
  }

  let pendingDraw = false;
  async function poll() {
    if (!alive || paused) return;
    if (pendingDraw) {            // the selection was let go: show what arrived meanwhile
      const sel = window.getSelection();
      if (!sel || sel.isCollapsed || !list.contains(sel.anchorNode)) { pendingDraw = false; draw(); }
    }
    try {
      const r = await api.get(`/api/addons/events?since=${lastId}`);
      if (r.events.length) {
        const all = rows.concat(r.events);
        if (all.length > MAX_ROWS * 3) {
          // Keep up to 20 distinct value transitions per sensor (capped overall so passing TPMS IDs can't grow rows unbounded).
          const tail = all.slice(-MAX_ROWS * 3);
          const perSensor = new Map();
          for (const e of all.slice(0, all.length - tail.length)) {
            if (e.kind !== 'sensor') continue;
            const k = `${e.addon}|${deviceName(e)}`;
            const hist = perSensor.get(k) || [];
            const sig = sensorSig(e);
            if (hist.length >= 2 && sensorSig(hist[hist.length - 1]) === sig && sensorSig(hist[hist.length - 2]) === sig) {
              hist[hist.length - 1] = e;
            } else {
              hist.push(e);
              if (hist.length > 20) hist.shift();
            }
            perSensor.set(k, hist);
          }
          const saved = [...perSensor.values()].flat().sort((a, b) => a.id - b.id).slice(-MAX_ROWS);
          rows = [...saved, ...tail];
        } else {
          rows = all;
        }
        lastId = r.events[r.events.length - 1].id;
        const sel = window.getSelection();
        if (sel && !sel.isCollapsed && list.contains(sel.anchorNode)) pendingDraw = true;      // a redraw would drop what is being selected/copied
        else draw();
      }
    } catch { /* the next poll tries again */ }
  }

  const drawBanner = () => mount(banner, S.live && S.live.addon
    ? h('p', { style: { margin: '0 0 8px' } }, h('span.chip.good.live', h('span.dot'), t('{name} is using the receiver', { name: NAMES()[S.live.addon] || S.live.addon })), ' ',
      h('a', { href: '#/addons' }, t('Stop it in Add-ons'))) : null);
  const off = on('live', drawBanner);
  draw();
  drawBanner();
  poll();
  timer = setInterval(poll, 2000);
  return { destroy() { alive = false; clearInterval(timer); stopLive(); if (stopGallery) stopGallery(); if (off) off(); } };
}
