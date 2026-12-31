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

// How much of VDL2/ACARS to show: only messages with real content, or link-layer pings/ACKs too.
const LEVELS = () => [['acars', t('Messages')], ['data', t('Messages and data')], ['all', t('All frames')]];
const ACARS_LEVELS = () => [['text', t('Messages')], ['all', t('All frames')]];
export const vdl2Level = () => { try { return localStorage.getItem('vdl2Level') || 'acars'; } catch { return 'acars'; } };
export const acarsLevel = () => { try { return localStorage.getItem('acarsLevel') || 'text'; } catch { return 'text'; } };
export const isAcarsLink = (e) => e.kind === 'acars' && (e.layer === 'link' || (!e.text && ['_?', 'Q0', '5V'].includes(e.label || '')) || e.label === 'SA');
export const passes = (e) => {
  if (e.kind === 'vdl2') return vdl2Level() === 'all' || (vdl2Level() === 'data' ? e.layer !== 'link' : e.layer === 'acars');
  if (e.kind === 'acars') return acarsLevel() === 'all' || !isAcarsLink(e);
  return true;
};
export function levelControl(onchange) {
  return seg(LEVELS(), vdl2Level(), (v) => { try { localStorage.setItem('vdl2Level', v); } catch { /* private window */ } onchange(); });
}
function acarsLevelControl(onchange) {
  return seg(ACARS_LEVELS(), acarsLevel(), (v) => { try { localStorage.setItem('acarsLevel', v); } catch { /* private window */ } onchange(); });
}

// Client-side ACARS enrichment so both newly decoded and older stored ACARS messages get
// readable ARINC 620 labels, coordinates (OSM map link), flight levels, and ICAO routes.
const _ACARS_POS_DEC = /(?:^|[^A-Z0-9])([NS])\s*(\d{1,2}\.\d{2,5})\s*[,/\s]+(?:LON\s*)?([EW])\s*(\d{1,3}\.\d{2,5})(?![0-9])/;
const _ACARS_POS_DM = /(?:FPO|POS)([NS])(\d{2})(\d{2})(\d)([EW])(\d{3})(\d{2})(\d)/;
const _ACARS_ALT_TAG = /\bALT\s+(\d{4,5})\b/;
const _ACARS_ALT_CSV = /(?:^|[,/])\s*(\d{5})\s*(?=[,/]|$)/g;
const _ACARS_ALT_POS = /,\d{6},(\d{3}),/;
const _ACARS_ROUTE_CSV = /,G,([A-Z]{4}),([A-Z]{4}),/;
const _ACARS_ROUTE_JOINED = /(?:^|[\s_])[A-Z0-9-]{4,8}\s+([A-Z]{4})([A-Z]{4})(?=\d{3,6})/;
const _ICAO_FIRST = new Set('BCDEFGHKLMNOPRSTUVWYZ');

function acarsCategory(label, text) {
  const tx = text || '';
  if (label === '80') return { name: t('Crew'), cls: 'good' };
  if (['14', '16', '18', '58'].includes(label)) return { name: t('Position'), cls: 'accent' };
  if (['21', '22', '24'].includes(label)) return { name: t('Ground'), cls: '' };
  if (label === '37') return { name: t('Flight report'), cls: '' };
  if (label === 'B0') return { name: t('AFN / CPDLC'), cls: 'accent' };
  if (label === 'B6') return { name: 'ADS-C', cls: 'accent' };
  if (label === 'SA') return { name: t('Media advisory'), cls: '' };
  if (label === '_?') return { name: 'ACK', cls: '' };
  if (label === 'Q0') return { name: t('Link test'), cls: '' };
  if (label === '5V') return { name: t('Poll'), cls: '' };
  if (label === 'H1') {
    if (tx.startsWith('#CFB')) return { name: t('Faults (CFDS)'), cls: 'warn' };
    if (tx.startsWith('#DFB')) return { name: t('Telemetry'), cls: '' };
    if (tx.startsWith('#M1BPOS')) return { name: t('Position'), cls: 'accent' };
    if (tx.startsWith('#M1BPRG')) return { name: t('Flight progress'), cls: 'accent' };
    if (tx.startsWith('#M1B')) return { name: 'FMS', cls: '' };
    if (tx.startsWith('#10B')) return { name: t('Telemetry'), cls: '' };
  }
  return null;
}

const acarsMetaCache = new WeakMap();
export function acarsMeta(e) {
  if (e.kind !== 'acars' && e.kind !== 'vdl2') return null;
  let m = acarsMetaCache.get(e);
  if (m !== undefined) return m;
  const text = e.text || '';
  const label = e.label || '';
  let lat = e.lat, lon = e.lon, alt = e.altitude_ft, route = e.route || '';
  if (lat === undefined && text) {
    const dm = _ACARS_POS_DEC.exec(text);
    if (dm) {
      const la = +dm[2] * (dm[1] === 'S' ? -1 : 1);
      const lo = +dm[4] * (dm[3] === 'W' ? -1 : 1);
      if (Math.abs(la) <= 90 && Math.abs(lo) <= 180) { lat = Math.round(la * 1e5) / 1e5; lon = Math.round(lo * 1e5) / 1e5; }
    } else {
      const pm = _ACARS_POS_DM.exec(text);
      if (pm) {
        const mLa = +pm[3] + +pm[4] / 10, mLo = +pm[7] + +pm[8] / 10;
        if (mLa < 60 && mLo < 60) {
          const la = (+pm[2] + mLa / 60) * (pm[1] === 'S' ? -1 : 1);
          const lo = (+pm[6] + mLo / 60) * (pm[5] === 'W' ? -1 : 1);
          if (Math.abs(la) <= 90 && Math.abs(lo) <= 180) { lat = Math.round(la * 1e5) / 1e5; lon = Math.round(lo * 1e5) / 1e5; }
        }
      }
    }
  }
  if (alt === undefined && text) {
    const am = _ACARS_ALT_TAG.exec(text);
    if (am && +am[1] >= 1000 && +am[1] <= 60000) alt = +am[1];
    else if (['16', '18', '58'].includes(label)) {
      _ACARS_ALT_CSV.lastIndex = 0;
      let cm;
      while ((cm = _ACARS_ALT_CSV.exec(text))) {
        const v = +cm[1];
        if (v >= 5000 && v <= 50000) { alt = v; break; }
      }
    } else if (text.startsWith('#M1BPOS')) {
      const pm = _ACARS_ALT_POS.exec(text);
      if (pm && +pm[1] >= 50 && +pm[1] <= 550) alt = +pm[1] * 100;
    }
  }
  if (!route && text) {
    const rm = _ACARS_ROUTE_CSV.exec(text) || _ACARS_ROUTE_JOINED.exec(text);
    if (rm && rm[1] !== rm[2] && _ICAO_FIRST.has(rm[1][0]) && _ICAO_FIRST.has(rm[2][0])) {
      route = `${rm[1]} → ${rm[2]}`;
    }
  }
  const fl = alt ? `FL${Math.round(alt / 100)}` : '';
  const fir = label === 'B0' ? (text.match(/^\/([A-Z]{4})\.AFN/) || [])[1] || '' : '';
  const cat = acarsCategory(label, text);
  m = { lat, lon, alt, fl, route, fir, cat };
  acarsMetaCache.set(e, m);
  return m;
}

// Distance and 8-point compass bearing from home location (if configured).
const COMPASS = ['N', 'NE', 'E', 'SE', 'S', 'SW', 'W', 'NW'];
const compassOf = (deg) => COMPASS[Math.round((((deg % 360) + 360) % 360) / 45) % 8];
export const hasCoords = (o) => !!(o && o.lat != null && o.lon != null && Number.isFinite(+o.lat) && Number.isFinite(+o.lon));
export function distFromHome(lat, lon, loc = cfg().location) {
  if (!loc || loc.home_lat == null || loc.home_lon == null) return '';
  const hLat = +loc.home_lat, hLon = +loc.home_lon;
  if (!Number.isFinite(hLat) || !Number.isFinite(hLon) || (hLat === 0 && hLon === 0)) return '';
  if (lat == null || lon == null) return '';
  const tLat = +lat, tLon = +lon;
  if (!Number.isFinite(tLat) || !Number.isFinite(tLon)) return '';
  const toRad = (d) => (d * Math.PI) / 180;
  const lat1 = toRad(hLat), lon1 = toRad(hLon);
  const lat2 = toRad(tLat), lon2 = toRad(tLon);
  const dlat = lat2 - lat1, dlon = lon2 - lon1;
  const a = Math.sin(dlat / 2) ** 2 + Math.cos(lat1) * Math.cos(lat2) * Math.sin(dlon / 2) ** 2;
  const km = 6371 * 2 * Math.atan2(Math.sqrt(a), Math.sqrt(Math.max(0, 1 - a)));
  if (!Number.isFinite(km) || km > 20050) return '';
  const y = Math.sin(dlon) * Math.cos(lat2);
  const x = Math.cos(lat1) * Math.sin(lat2) - Math.sin(lat1) * Math.cos(lat2) * Math.cos(dlon);
  const brg = ((Math.atan2(y, x) * 180) / Math.PI + 360) % 360;
  const distStr = km < 10 ? km.toFixed(1) : String(Math.round(km));
  return `${distStr} km ${compassOf(brg)}`;
}

// APRS symbols (primary / overlay tables -> readable station kind).
const APRS_SYMBOLS = () => ({
  '/>': t('Car'), '/-': t('House'), '/_': t('Weather station'), '/#': t('Digipeater'), '\\#': t('Digipeater'),
  '/O': t('Balloon'), '/^': t('Airplane'), '\\^': t('Airplane'), '/S': t('Satellite'), '/&': 'IGate', '\\&': 'IGate',
  '/r': t('Repeater'), '/k': t('Truck'), '/b': t('Bicycle'), '/[': t('Hiker'), '/Y': t('Boat'),
  '/a': t('Ambulance'), '/f': t('Fire'), '/!': t('Police'),
});
export function aprsWeatherParts(e) {
  const w = e.weather || (e.type === 'weather' ? e : null);
  if (!w) return [];
  const out = [];
  if (typeof w.temp_c === 'number') out.push(`${w.temp_c.toFixed(1)} °C`);
  if (typeof w.humidity === 'number') out.push(`${w.humidity === 0 ? 100 : w.humidity}%`);
  if (typeof w.pressure_hpa === 'number') out.push(`${w.pressure_hpa.toFixed(1)} hPa`);
  if (typeof w.wind_mph === 'number') {
    const kmh = Math.round(w.wind_mph * 1.60934);
    const gust = typeof w.gust_mph === 'number' && w.gust_mph > w.wind_mph ? ` (${Math.round(w.gust_mph * 1.60934)})` : '';
    const dir = typeof w.wind_dir === 'number' ? ` ${compassOf(w.wind_dir)}` : '';
    out.push(`${kmh}${gust} km/h${dir}`);
  }
  if (typeof w.rain_24h_hin === 'number' && w.rain_24h_hin > 0) out.push(`${(w.rain_24h_hin * 0.254).toFixed(1)} mm/24h`);
  return out;
}

// ITU E.212 Mobile Country Codes commonly seen on European/global TETRA networks.
const TETRA_MCC = {
  202: 'GR', 204: 'NL', 206: 'BE', 208: 'FR', 214: 'ES', 216: 'HU', 218: 'BA', 219: 'HR', 220: 'RS',
  222: 'IT', 226: 'RO', 228: 'CH', 230: 'CZ', 231: 'SK', 232: 'AT', 234: 'GB', 238: 'DK', 240: 'SE',
  242: 'NO', 244: 'FI', 246: 'LT', 247: 'LV', 248: 'EE', 255: 'UA', 257: 'BY', 260: 'PL', 262: 'DE',
  268: 'PT', 270: 'LU', 272: 'IE', 284: 'BG', 286: 'TR', 293: 'SI', 302: 'CA', 310: 'US', 311: 'US',
  505: 'AU', 530: 'NZ',
};
export const tetraMccLabel = (mcc) => (TETRA_MCC[mcc] ? `MCC ${mcc} (${TETRA_MCC[mcc]})` : `MCC ${mcc}`);
// EventHub overwrites event.ts with Unix epoch seconds; read timeslot from e.timeslot or fall back to summary ("TS N") for older logs.
export const tetraTimeslot = (e) => {
  if (Number.isInteger(e.timeslot) && e.timeslot >= 1 && e.timeslot <= 4) return e.timeslot;
  if (Number.isInteger(e.ts) && e.ts >= 1 && e.ts <= 4) return e.ts;
  const m = /\bTS\s+([1-4])\b/.exec(e.summary || '');
  return m ? Number(m[1]) : 1;
};

// Amateur radio (CW / RTTY / PSK): callsign and Maidenhead grid locator extraction.
const _HAM_CALL_DE = /\b(?:DE|CQ(?:\s+DX)?)\s+([A-Z0-9]{1,2}\d[A-Z]{1,4}(?:\/[A-Z0-9]{1,4})?)\b/;
const _HAM_GRID = /\b([A-R]{2}\d{2}(?:[a-xA-X]{2})?)\b/;
export function maidenheadToLatLon(grid) {
  const g = grid.toUpperCase();
  if (!/^[A-R]{2}\d{2}([A-X]{2})?$/.test(g)) return null;
  let lon = (g.charCodeAt(0) - 65) * 20 - 180 + Number(g[2]) * 2;
  let lat = (g.charCodeAt(1) - 65) * 10 - 90 + Number(g[3]) * 1;
  if (g.length === 6) {
    lon += (g.charCodeAt(4) - 65) * (2 / 24) + (1 / 24);
    lat += (g.charCodeAt(5) - 65) * (1 / 24) + (1 / 48);
  } else {
    lon += 1.0;
    lat += 0.5;
  }
  return { lat: Math.round(lat * 1e4) / 1e4, lon: Math.round(lon * 1e4) / 1e4 };
}
const hamMetaCache = new WeakMap();
function hamMeta(e) {
  if (e.kind !== 'text') return null;
  let m = hamMetaCache.get(e);
  if (m !== undefined) return m;
  const txt = String(e.text || '').toUpperCase();
  const cm = _HAM_CALL_DE.exec(txt);
  const call = cm ? cm[1] : '';
  const gm = _HAM_GRID.exec(call ? txt.replace(call, ' ') : txt);
  const grid = gm ? gm[1] : '';
  const pos = grid ? maidenheadToLatLon(grid) : null;
  m = { call, grid, lat: pos ? pos.lat : undefined, lon: pos ? pos.lon : undefined };
  hamMetaCache.set(e, m);
  return m;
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
    e.issi ? `issi ${e.issi}` : '', e.mcc !== undefined ? `mcc ${e.mcc} mnc ${e.mnc} ${TETRA_MCC[e.mcc] || ''}` : '',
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
  return Object.fromEntries(Object.entries(e).filter(([k]) => !['id', 'summary', '_parts', '_partIds'].includes(k)));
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
const mapLink = (e) => {
  if (!hasCoords(e)) return null;
  const lat = Number(e.lat), lon = Number(e.lon);
  return h('a', { href: `https://www.openstreetmap.org/?mlat=${lat}&mlon=${lon}#map=12/${lat}/${lon}`, target: '_blank', rel: 'noopener', onclick: (ev) => ev.stopPropagation() }, t('Map'));
};

const APRS_TYPE = () => ({ position: t('position'), 'position (Mic-E)': t('position'), status: t('status'), message: t('message'), weather: t('weather'), object: t('object') });

function body(e) {
  if (e.kind === 'sensor') {
    return [h('b', deviceName(e)), ...readingsOf(e).slice(0, 4).map((r) => h('span', isPlain(r) ? readingText(r) : `${t(r.label)} ${readingText(r)}`)),
      ...(e.status || []).filter(newsworthy).slice(0, 3).map(statusChip), batteryChip(e)];
  }
  if ((e.kind === 'acars' || e.kind === 'vdl2') && (e.registration || e.text)) {
    const m = acarsMeta(e);
    const hasPos = hasCoords(m);
    const dist = hasPos ? distFromHome(m.lat, m.lon) : '';
    return [
      h('b', e.registration || ''),
      e.flight ? h('span.muted', e.flight) : null,
      m && m.cat ? h('span.chip', { class: m.cat.cls, title: e.label ? `ARINC 620 [${e.label}]` : '' }, m.cat.name) : (e.label ? h('span.chip', e.label) : null),
      m && m.route ? h('span.chip.mono', m.route) : null,
      m && m.fl ? h('span.chip.mono', m.fl) : null,
      m && m.fir ? h('span.chip.mono', m.fir) : null,
      dist ? h('span.chip.mono', dist) : null,
      e._parts > 1 ? h('span.chip', t('{n} parts', { n: e._parts })) : null,
      hasPos ? mapLink(m) : null,
      e.text ? h('span.mono.msg-text', e.text.replace(/\s*\n\s*/g, ' · ')) : null,
    ];
  }
  if (e.kind === 'vdl2') return [h('span.muted', `${e.src || '?'} → ${e.dst || '?'}`), h('span.chip', e.frame_type || '?')];
  if (e.kind === 'aprs') {
    const sym = e.symbol ? APRS_SYMBOLS()[e.symbol] || '' : '';
    const wx = aprsWeatherParts(e);
    const hasPos = hasCoords(e);
    const dist = hasPos ? distFromHome(e.lat, e.lon) : '';
    const spd = typeof e.speed_kn === 'number' && e.speed_kn > 0
      ? `${Math.round(e.speed_kn * 1.852)} km/h${typeof e.course === 'number' ? ' ' + compassOf(e.course) : ''}` : '';
    const alt = typeof e.altitude_m === 'number' ? `${e.altitude_m} m` : '';
    const where = hasPos ? `${(+e.lat).toFixed(4)}, ${(+e.lon).toFixed(4)}` : '';
    return [
      h('b', e.source),
      sym ? h('span.chip', sym) : (e.type ? h('span.muted', APRS_TYPE()[e.type] || e.type) : null),
      ...wx.slice(0, 4).map((w) => h('span.chip.mono', w)),
      spd ? h('span.chip.mono', spd) : null,
      alt ? h('span.chip.mono', alt) : null,
      dist ? h('span.chip.mono', dist) : (where ? h('span.mono.small.muted', where) : null),
      e.comment || e.text ? h('span', e.comment || e.text) : null,
      mapLink(e),
    ];
  }
  if (e.kind === 'text') {
    const hm = hamMeta(e);
    const hasPos = hasCoords(hm);
    const dist = hasPos ? distFromHome(hm.lat, hm.lon) : '';
    return [
      hm && hm.call ? h('b', hm.call) : null,
      h('span.chip', e.mode),
      hm && hm.grid ? h('span.chip.mono', hm.grid) : null,
      dist ? h('span.chip.mono', dist) : null,
      hasPos ? mapLink(hm) : null,
      h('span.mono.msg-text', e.text),
    ];
  }
  if (e.kind === 'sstv') {
    return [h('b', e.mode), e.complete ? null : h('span.chip.warn', t('incomplete')), e.image ? thumbnail(e.image) : null];
  }
  if (e.kind === 'tetra') {
    const sub = e.subtype || '';
    const slot = tetraTimeslot(e);
    if (sub === 'sync') {
      return [h('b', `${tetraMccLabel(e.mcc)} / MNC ${e.mnc}`), h('span.chip', `CC ${e.cc}`), h('span.muted', `TS ${slot}`)];
    }
    if (sub === 'sysinfo') {
      return [h('b', `${tetraMccLabel(e.mcc)} / MNC ${e.mnc}`), h('span.chip', `LA ${e.la}`),
        h('span.chip', { class: e.encrypted ? 'warn' : 'good' }, e.encrypted ? t('Encrypted network') : t('Clear network'))];
    }
    if (sub === 'call') {
      return [h('b', `GSSI ${e.gssi || 0}`), e.issi ? h('span.muted', `← ISSI ${e.issi}`) : null,
        h('span.chip.good', e.event || 'call'), h('span.muted', `TS ${slot}`)];
    }
    if (sub === 'encrypted') {
      return [h('b', e.gssi ? `GSSI ${e.gssi}` : t('Encrypted')), h('span.chip.warn', t('Encrypted (muted)')),
        h('span.muted', `TS ${slot}`)];
    }
    if (sub === 'sds') {
      return [h('b', `ISSI ${e.src || 0}`), h('span.muted', `→ ${e.dst || 0}`), h('span.chip.accent', 'SDS'),
        e.text ? h('span.mono.msg-text', e.text) : null];
    }
    if (sub === 'lip') {
      const hasPos = hasCoords(e);
      const dist = hasPos ? distFromHome(e.lat, e.lon) : '';
      const where = hasPos ? `${(+e.lat).toFixed(4)}, ${(+e.lon).toFixed(4)}` : '';
      return [h('b', `ISSI ${e.src || 0}`), h('span.chip.accent', 'LIP'),
        dist ? h('span.chip.mono', dist) : null,
        where ? h('span.mono.small.muted', where) : null, mapLink(e)];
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
  if (e.kind === 'text') return hamMeta(e)?.call || '';
  return e.registration || e.source || e.src || e.model || '';
}

// What a message says, as a table a person can read. Everything else the decoder reported is in the raw data.
function facts(e, count, times) {
  const time = (ts) => new Date(ts * 1000).toLocaleString();
  const am = acarsMeta(e);
  const hm = hamMeta(e);
  const posObj = hasCoords(e) ? e : (hasCoords(am) ? am : (hasCoords(hm) ? hm : null));
  const dist = posObj ? distFromHome(posObj.lat, posObj.lon) : '';
  const wx = e.kind === 'aprs' ? aprsWeatherParts(e) : [];
  const labelVal = (e.kind === 'acars' || e.kind === 'vdl2') && e.label
    ? (am && am.cat ? `${e.label} — ${am.cat.name}` : e.label) : '';
  const altStr = am && am.fl ? `${am.fl} (${am.alt.toLocaleString()} ft)`
    : (typeof e.altitude_m === 'number' ? `${e.altitude_m} m` : '');
  const speedStr = typeof e.speed_kn === 'number' && e.speed_kn > 0
    ? `${Math.round(e.speed_kn * 1.852)} km/h (${e.speed_kn} kn)${typeof e.course === 'number' ? ` · ${e.course}° ${compassOf(e.course)}` : ''}`
    : (e.kind === 'text' && e.speed ? `${e.speed} ${e.addon === 'cw' ? 'WPM' : 'Bd'}` : '');
  const rows = [
    [t('Received'), count > 1 ? t('{n} times: {list}', { n: count, list: times.map((x) => fmtTime(new Date(x * 1000).toISOString())).join(', ') }) : time(e.ts)],
    [t('Decoder'), NAMES()[e.addon] || e.addon],
    [t('Frequency'), e.freq_hz ? `${fmtChannel(e.freq_hz)} MHz` : ''],
    [t('Sender'), e.kind === 'sensor' ? deviceName(e) : (e.kind === 'text' ? '' : whoOf(e))],
    [t('Recipient'), e.to || (e.kind === 'vdl2' || e.kind === 'tetra' ? e.dst : '')],
    [t('Callsign'), hm && hm.call ? hm.call : ''],
    [t('Grid locator'), hm && hm.grid ? hm.grid : ''],
    [t('Flight'), e.flight],
    [t('Route'), am && am.route ? am.route : ''],
    [t('Altitude'), altStr],
    [t('Speed'), speedStr],
    [t('Tone'), e.kind === 'text' && e.tone_hz ? `${e.tone_hz} Hz` : ''],
    [t('Weather'), wx.length ? wx.join(' · ') : ''],
    [t('Message label'), labelVal],
    [t('Text'), e.text ? (e.text.includes('\n') ? h('pre.msg-text-block', e.text) : e.text) : ''],
    [t('Comment'), e.comment],
    [t('Position'), posObj ? [`${(+posObj.lat).toFixed(5)}, ${(+posObj.lon).toFixed(5)} `, mapLink(posObj)] : ''],
    [t('Distance'), dist],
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

// Reassemble consecutive multi-block ACARS downlinks (same registration, label, and 3-char msg_no prefix
// with ascending suffix A -> B -> C within 90 s), stripping the repeated 4-char sublabel (#CFB/#DFB/#10B/#M1B).
const _ACARS_SUB = /^#(?:CFB|DFB|M1B|10B)/;
export function reassembleAcars(events) {
  const out = [];
  const active = new Map(); // "reg|label|prefix" -> { ev, lastSuffix }
  for (const e of events) {
    if (e.kind === 'acars' && e.registration && e.label && e.msg_no && /^[A-Z0-9]{3}[A-Z]$/.test(e.msg_no) && e.text) {
      const prefix = e.msg_no.slice(0, 3);
      const suffix = e.msg_no[3];
      const key = `${e.registration}|${e.label}|${prefix}`;
      const prev = active.get(key);
      if (prev && e.ts - prev.ev.ts <= 90 && suffix > prev.lastSuffix) {
        let piece = e.text;
        const sub = prev.ev.text.match(_ACARS_SUB);
        if (sub && piece.startsWith(sub[0])) piece = piece.slice(sub[0].length);
        const mergedText = prev.ev.text + piece;
        prev.ev = {
          ...prev.ev,
          id: e.id,
          ts: e.ts,
          text: mergedText,
          summary: `${prev.ev.registration} ${prev.ev.flight || ''} [${prev.ev.label}] ${mergedText.replace(/\s*\n\s*/g, ' ')}`.trim(),
          _parts: (prev.ev._parts || 1) + 1,
          _partIds: [...(prev.ev._partIds || [prev.ev.id]), e.id],
        };
        prev.lastSuffix = suffix;
        out[prev.idx] = prev.ev;
        continue;
      }
      const entry = { ev: e, lastSuffix: suffix, idx: out.length };
      active.set(key, entry);
      out.push(e);
      continue;
    }
    out.push(e);
  }
  return out;
}

// -- grouping --------------------------------------------------------------------------------------------
export function fold(events) {
  const merged = reassembleAcars(events);
  const open = new Map();
  const groups = [];
  for (const e of merged) {   // oldest first
    const key = `${e.addon}|${e.summary}|${e.image || ''}`;      // two pictures in one mode are not a repeat
    const g = open.get(key);
    if (g && e.ts - g.last.ts <= REPEAT_WINDOW_S) { g.count += 1; g.last = e; g.times.push(e.ts); g.ids.push(...(e._partIds || [e.id])); continue; }
    const fresh = { last: e, count: 1, times: [e.ts], ids: [...(e._partIds || [e.id])] };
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
    const hasAcars = rows.some((r) => r.kind === 'acars') && (!filter || filter === 'acars');
    mount(levelRow,
      hasAcars ? h('div.row', h('span.small.muted', 'ACARS'), acarsLevelControl(() => { resetLimit(); draw(); })) : null,
      hasVdl2 ? h('div.row', h('span.small.muted', 'VDL2'), levelControl(() => { resetLimit(); draw(); })) : null);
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
    const reg = (e.kind === 'acars' || e.kind === 'vdl2') && e.registration ? e.registration.replace(/[^A-Za-z0-9-]/g, '') : '';
    const icaoHex = e.kind === 'vdl2' && /^[0-9A-Fa-f]{6}$/.test(String(e.src || '')) ? String(e.src).toLowerCase() : '';
    const aprsCall = e.kind === 'aprs' && e.source ? e.source.trim() : '';
    const hm = hamMeta(e);
    const qrzCall = hm && hm.call ? hm.call.split('/')[0] : '';
    return h('div.row.wrap.msg-actions',
      copyVal ? h('button.ghost.small', { onclick: () => copyText(copyVal) }, icon('text'), t('Copy text')) : null,
      h('button.ghost.small', { onclick: () => copyText(JSON.stringify(cleanRawEvent(e), null, 2)) }, icon('copy'), t('Copy JSON')),
      who && query !== who.toLowerCase() ? h('button.ghost.small', { onclick: () => pick(who) }, t('Only this sender')) : null,
      reg ? h('a.btn.ghost.small', { href: `https://www.flightradar24.com/data/aircraft/${encodeURIComponent(reg.toLowerCase())}`, target: '_blank', rel: 'noopener' }, 'Flightradar24') : null,
      icaoHex ? h('a.btn.ghost.small', { href: `https://globe.adsbexchange.com/?icao=${encodeURIComponent(icaoHex)}`, target: '_blank', rel: 'noopener' }, 'ADS-B Exchange') : null,
      aprsCall ? h('a.btn.ghost.small', { href: `https://aprs.fi/#!call=a/${encodeURIComponent(aprsCall)}`, target: '_blank', rel: 'noopener' }, 'aprs.fi') : null,
      qrzCall ? h('a.btn.ghost.small', { href: `https://www.qrz.com/db/${encodeURIComponent(qrzCall)}`, target: '_blank', rel: 'noopener' }, 'QRZ.com') : null,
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
