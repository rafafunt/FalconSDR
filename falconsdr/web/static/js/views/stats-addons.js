// Statistics of the add-ons: an overview that compares how busy each one was (the only comparison that means
// something - an aircraft and a thermometer are not alike), and one page per add-on with figures that fit its data.
import { api, errorToast, fmtAgo, fmtChannel, fmtHour, h, icon, mount, qs, seg, select, t } from '../core.js';
import { RANGES, columns } from '../charts.js';
import { cfg } from '../state.js';
import { HAM } from './ham.js';
import { NAMES } from './messages.js';

const ORDER = ['vdl2', 'acars', 'aprs', 'rtl_433', 'wmbusmeters', ...HAM];
// In ORDER, never by rank; the ninth is grey rather than a colour that looks like another one.
const COLORS = Object.fromEntries(ORDER.map((id, i) => [id, i < 8 ? `var(--s${i + 1})` : 'var(--secondary)']));
const iso = (ts) => new Date(ts * 1000).toISOString();
const num = (n) => Number(n).toLocaleString();
const pad = (n) => String(n).padStart(2, '0');

const isoDay = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
const dayEpoch = (s, end = false, utc = false) => {
  if (!s) return null;
  const d = new Date(utc ? `${s}T00:00:00Z` : `${s}T00:00:00`);
  if (Number.isNaN(d.getTime())) return null;
  return d.getTime() / 1000 + (end ? 86400 : 0);
};

export function addonStats({ body, sub, utc }) {
  let days = +(localStorage.getItem('statsDays') ?? 30);
  let custom = localStorage.getItem('statsCustom') === '1';
  let from = localStorage.getItem('statsFrom') || '';
  let to = localStorage.getItem('statsTo') || '';
  const defaultFrom = () => { const d = new Date(); d.setDate(d.getDate() - 6); return isoDay(d); };
  const defaultTo = () => isoDay(new Date());
  const isHourly = () => {
    if (custom && from && to) {
      const a = dayEpoch(from, false, utc), b = dayEpoch(to, true, utc);
      return a !== null && b !== null && Math.abs(b - a) <= 2 * 86400;
    }
    return !custom && days && days <= 2;
  };
  let snap = null;
  let selectedMeter = '';
  let reloadTimer = null;

  // -- time helpers (UTC or local, as the page's switch says) ----------------------------------------------
  const hourOf = (ts) => (utc ? new Date(ts * 1000).getUTCHours() : new Date(ts * 1000).getHours());
  const dayKey = (ts) => { const d = new Date(ts * 1000); return utc ? d.toISOString().slice(0, 10) : `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`; };
  const hourLabel = (ts) => fmtHour(hourOf(ts));
  const fmtInterval = (sec) => {
    if (sec === null || sec === undefined) return '–';
    if (sec < 90) return t('~{n} s', { n: Math.max(1, Math.round(sec)) });
    if (sec < 5400) return t('~{n} min', { n: Math.round(sec / 60) });
    return t('~{n} h', { n: +(sec / 3600).toFixed(1) });
  };
  const fmtDelta = (delta, unit) => {
    if (delta === null || delta === undefined) return '–';
    const r = Math.round(delta * 10000) / 10000;
    if (!r) return t('no change');
    const sign = r > 0 ? '+' : '';
    const base = `${sign}${r}${unit ? ' ' + unit : ''}`;
    if (unit === 'm³' && Math.abs(r) < 1) return `${base} (${sign}${Math.round(r * 1000)} L)`;
    return base;
  };
  const fmtChanges = (s) => (s.changes > 0
    ? t('{c} / {n}', { c: num(s.changes), n: num(s.n) })
    : t('0 / {n}', { n: num(s.n) }));

  const chart = (title, items, opts, extraHead = null) => h('section.card', h('div.card-head', h('h2', title), extraHead), columns(items, { name: title, ...opts }));
  function bars(values, labels, title, color = 'var(--accent)', unit = '', extraHead = null) {
    const fmtVal = (v) => (unit ? `${+v.toFixed(3)} ${unit}` : num(v));
    return chart(title, values.map((v, i) => ({ value: v, label: labels[i], tip: [fmtVal(v), labels[i]] })), { color, format: (v) => (unit ? `${+v.toFixed(3)} ${unit}` : num(v)) }, extraHead);
  }

  function computeMeterUsage(meter) {
    if (!Array.isArray(meter.series) || !meter.series.length) return { pts: [], total: 0 };
    const hourly = isHourly();
    const map = new Map();
    let prev = null;
    for (const [hour, vf, vl] of meter.series) {
      const inc = prev === null ? Math.max(0, vl - vf) : Math.max(0, vl - prev);
      prev = vl;
      const key = hourly ? hour : dayKey(hour);
      const s = map.get(key) || { key, label: hourly ? hourLabel(hour) : String(key).slice(5), val: 0 };
      s.val += inc;
      map.set(key, s);
    }
    const pts = [...map.values()].sort((a, b) => (a.key < b.key ? -1 : 1));
    return { pts, total: pts.reduce((a, p) => a + p.val, 0) };
  }

  function meterUsageCard(meters, color) {
    const active = meters.map((m) => ({ meter: m, ...computeMeterUsage(m) }))
      .filter((x) => x.total > 0)
      .sort((a, b) => b.total - a.total || (b.meter.changes || 0) - (a.meter.changes || 0));
    if (!active.length) return null;
    const entry = active.find((x) => x.meter.device === selectedMeter) || active[0];
    const current = entry.meter;
    selectedMeter = current.device;
    const hourly = isHourly();
    const useLitres = current.unit === 'm³' && Math.max(...entry.pts.map((p) => p.val)) < 1;
    const scale = useLitres ? 1000 : 1;
    const unit = useLitres ? 'L' : (current.unit || '');
    const headRight = h('div.row.wrap', { style: { gap: '8px', alignItems: 'center' } },
      active.length > 1
        ? select(active.map((x) => [x.meter.device, x.meter.device]), current.device, (v) => { selectedMeter = v; draw(); }, { style: { width: 'auto' }, 'aria-label': t('Meter') })
        : h('span.mono.small.muted', current.device),
      h('span.chip.accent', fmtDelta(entry.total, current.unit)));
    return bars(entry.pts.map((p) => p.val * scale), entry.pts.map((p) => p.label),
      hourly ? t('Meter usage per hour') : t('Meter usage per day'), color, unit, headRight);
  }

  // One column per slot, split by add-on (the overview's comparison of activity).
  function stacked(slots, ids, title) {
    return chart(title, slots.map((s) => ({ label: s.label, parts: ids.map((id) => [s.values[id] || 0, COLORS[id]]),
      tip: [num(ids.reduce((a, id) => a + (s.values[id] || 0), 0)), s.label, ...ids.filter((id) => s.values[id]).map((id) => `${NAMES()[id]}: ${num(s.values[id])}`)] })), {},
    h('div.row.wrap', ids.map((id) => h('span.small.muted', h('span.swatch', { style: { background: COLORS[id] } }), NAMES()[id]))));
  }

  function table(head, rows, onRow) {
    return h('div.table-wrap', h('table', h('thead', h('tr', head.map(([label, cls]) => h(`th${cls ? '.' + cls : ''}`, label)))),
      h('tbody', rows.map((r) => h('tr', onRow ? { style: { cursor: 'pointer' }, title: t('Click to see its messages'), onclick: () => onRow(r) } : {}, r.cells)))));
  }
  const toMessages = (query) => () => { sessionStorage.setItem('msgQuery', query); location.hash = '#/messages'; };

  // -- slots of the timeline: hours for a day or two, days beyond ------------------------------------------
  function slotsFor(addons) {
    const hourly = isHourly();
    const map = new Map();
    for (const [id, a] of Object.entries(addons)) {
      for (const [hour, n] of a.timeline) {
        const key = hourly ? hour : dayKey(hour);
        const s = map.get(key) || { key, label: hourly ? hourLabel(hour) : String(key).slice(5), values: {} };
        s.values[id] = (s.values[id] || 0) + n;
        map.set(key, s);
      }
    }
    return [...map.values()].sort((a, b) => (a.key < b.key ? -1 : 1));
  }

  const hoursOfDay = (a) => {
    const v = Array(24).fill(0);
    for (const [hour, n] of a.timeline) v[hourOf(hour)] += n;
    return v;
  };

  // -- overview ----------------------------------------------------------------------------------------------
  function overview(shown) {
    const tiles = shown.map((id) => {
      const a = snap.addons[id] || { n: 0, link: 0, last: 0, distinct: 0 };
      return h('div.kpi.clickable', { tabindex: 0, role: 'button', onclick: () => { location.hash = `#/stats/addons/${id}`; },
        onkeydown: (e) => { if (e.key === 'Enter') location.hash = `#/stats/addons/${id}`; } },
      h('span', h('span.swatch', { style: { background: COLORS[id] } }), NAMES()[id]),
      h('b', num(a.n)),
      h('small', a.last ? t('last {when}', { when: fmtAgo(iso(a.last)) }) : t('nothing yet')),
      id === 'vdl2' && a.link ? h('small', { style: { display: 'block' } }, t('{n} acknowledgements and polls not counted', { n: num(a.link) })) : null);
    });
    const slots = slotsFor(Object.fromEntries(shown.map((id) => [id, snap.addons[id]]).filter(([, a]) => a)));
    return [h('div.kpis', ...tiles),
      slots.length ? stacked(slots, shown.filter((id) => snap.addons[id]), isHourly() ? t('Messages per hour') : t('Messages per day')) : null];
  }

  // -- one add-on ----------------------------------------------------------------------------------------------
  function detail(id) {
    const a = snap.addons[id];
    if (!a) return [h('div.card', h('div.empty', t('Nothing decoded by {name} in this period.', { name: NAMES()[id] })))];
    const hod = hoursOfDay(a);
    const busiest = hod.indexOf(Math.max(...hod));
    const slots = slotsFor({ [id]: a });
    const out = [];
    const kpis = [h('div.kpi', h('span', t('Messages')), h('b', num(a.n)))];
    if (id === 'vdl2' || id === 'acars') {
      kpis.push(h('div.kpi', h('span', t('Aircraft')), h('b', num(a.distinct))),
        h('div.kpi', h('span', t('Frequencies')), h('b', num(a.freq.length))),
        h('div.kpi', h('span', t('Busiest hour')), h('b', fmtHour(busiest))));
      if (id === 'vdl2') kpis.push(h('div.kpi', h('span', t('Acknowledgements and polls')), h('b', num(a.link))));
    } else if (HAM.includes(id)) {
      kpis.push(h('div.kpi', h('span', t('Frequencies')), h('b', num(a.freq.length))), h('div.kpi', h('span', t('Busiest hour')), h('b', fmtHour(busiest))));
    } else if (id === 'aprs') {
      kpis.push(h('div.kpi', h('span', t('Stations')), h('b', num(a.distinct))), h('div.kpi', h('span', t('Positions')), h('b', num(a.pos))),
        h('div.kpi', h('span', t('Farthest')), h('b', a.farthest ? `${a.farthest.km} km` : '–'), a.farthest ? h('small', a.farthest.who) : h('small', t('set your location in Settings'))));
    } else {
      const meters = a.sensors.filter((s) => s.category === 'meter');
      const withT = a.sensors.filter((s) => s.unit === '°C' && s.vmax !== null);
      const hot = withT.length ? withT.reduce((x, y) => (y.vmax > x.vmax ? y : x)) : null;
      const cold = withT.length ? withT.reduce((x, y) => (y.vmin < x.vmin ? y : x)) : null;
      const kinds = new Set(a.sensors.map((s) => s.category));
      kpis.push(h('div.kpi', h('span', t('Devices')), h('b', num(a.sensors.length))));
      if (meters.length) {
        const ranked = meters.map((m) => ({ m, usage: computeMeterUsage(m).total }))
          .sort((x, y) => y.usage - x.usage || (y.m.changes || 0) - (x.m.changes || 0));
        const top = ranked[0];
        const shownDelta = top.usage > 0 ? top.usage : top.m.vdelta;
        kpis.push(h('div.kpi', h('span', t('Utility meters')), h('b', num(meters.length))),
          h('div.kpi', h('span', t('Most active meter')), h('b', fmtDelta(shownDelta, top.m.unit)), h('small', top.m.device)));
      } else {
        kpis.push(h('div.kpi', h('span', t('Kinds of device')), h('b', num(kinds.size))));
      }
      if (hot) kpis.push(h('div.kpi', h('span', t('Warmest')), h('b', `${hot.vmax} °C`), h('small', hot.device)),
        h('div.kpi', h('span', t('Coldest')), h('b', `${cold.vmin} °C`), h('small', cold.device)));
    }
    out.push(h('div.kpis', ...kpis));
    if (id !== 'vdl2' && id !== 'acars' && id !== 'aprs' && !HAM.includes(id)) {
      const usage = meterUsageCard(a.sensors.filter((s) => s.category === 'meter'), COLORS[id]);
      if (usage) out.push(usage);
    }
    if (slots.length > 1) out.push(bars(slots.map((s) => s.values[id] || 0), slots.map((s) => s.label), days && days <= 2 ? t('Per hour') : t('Per day'), COLORS[id]));
    out.push(bars(hod, hod.map((_, i) => fmtHour(i, true)), t('By hour of day'), COLORS[id]));

    if (id === 'vdl2' || id === 'acars') {
      out.push(h('div.grid.two',
        h('section.card', h('div.card-head', h('h2', t('Aircraft')), h('span.faint.small', t('Click a row to see its messages'))),
          table([[t('Aircraft')], [t('Messages'), 'num'], [t('Last heard')]], a.who.slice(0, 30).map(([name, n, last]) => ({ name, cells: [h('td.mono', name), h('td.num', num(n)), h('td.small.muted', fmtAgo(iso(last)))] })),
            (r) => toMessages(r.name)())),
        h('section.card', h('div.card-head', h('h2', t('Frequencies'))),
          table([[t('MHz')], [t('Messages'), 'num'], [t('Share')], [t('Level')]], a.freq.map(([f, n, lvl]) => ({ cells: [h('td.mono', fmtChannel(f)), h('td.num', num(n)),
            h('td', h('div.chan-bar', h('div', { style: { width: `${Math.max(3, 100 * n / a.freq[0][1])}%` } }))), h('td.small.muted', lvl === null ? '–' : `${lvl} dB`)] }))))));
      if (a.labels.length) {
        out.push(h('section.card', h('div.card-head', h('h2', t('Message labels')), h('span.faint.small', t('The two-character ACARS label says what kind of message it is'))),
          h('div.row.wrap', a.labels.map(([label, n]) => h('span.chip', `${label} · ${num(n)}`)))));
      }
    } else if (HAM.includes(id)) {
      out.push(h('div.grid.two',
        h('section.card', h('div.card-head', h('h2', t('Frequencies'))),
          table([[t('MHz')], [t('Messages'), 'num'], [t('Level')]], a.freq.map(([f, n, lvl]) => ({ cells: [h('td.mono', fmtChannel(f)), h('td.num', num(n)), h('td.small.muted', lvl === null ? '–' : `${lvl} dB`)] })))),
        h('section.card', h('div.card-head', h('h2', t('Modes'))),
          table([[t('Mode')], [t('Messages'), 'num']], a.types.map(([mode, n]) => ({ cells: [h('td', mode), h('td.num', num(n))] }))))));
    } else if (id === 'aprs') {
      out.push(h('div.grid.two',
        h('section.card', h('div.card-head', h('h2', t('Stations')), h('span.faint.small', t('Click a row to see its messages'))),
          table([[t('Station')], [t('Packets'), 'num'], [t('Last heard')]], a.who.slice(0, 30).map(([name, n, last]) => ({ name, cells: [h('td.mono', name), h('td.num', num(n)), h('td.small.muted', fmtAgo(iso(last)))] })),
            (r) => toMessages(r.name)())),
        h('section.card', h('div.card-head', h('h2', t('Packet types'))),
          table([[t('Type')], [t('Packets'), 'num']], a.types.map(([ty, n]) => ({ cells: [h('td', ty), h('td.num', num(n))] }))))));
    } else {
      const cat = { thermometer: t('Thermometer'), weather: t('Weather station'), tpms: t('Tyre pressure'), energy: t('Power and energy'), meter: t('Utility meter'),
        security: t('Door, motion or alarm'), remote: t('Remote control'), tank: t('Tank level'), soil: t('Soil'), air: t('Air quality'), lightning: t('Lightning'), other: t('Device') };
      const meters = a.sensors.filter((s) => s.category === 'meter')
        .sort((x, y) => ((y.changes || 0) > 0 ? 1 : 0) - ((x.changes || 0) > 0 ? 1 : 0) || Math.abs(y.vdelta || 0) - Math.abs(x.vdelta || 0) || (y.changes || 0) - (x.changes || 0) || y.n - x.n);
      const others = a.sensors.filter((s) => s.category !== 'meter');
      const battCell = (s) => h('td', s.batt === null || s.batt === undefined ? '–' : h('span.chip', { class: s.batt ? 'good' : 'warn' }, s.batt ? t('battery OK') : t('battery low')));
      if (meters.length) {
        out.push(h('section.card', h('div.card-head', h('h2', t('Utility meters')), h('span.faint.small', t('Sorted by real usage · click a row to see its readings'))),
          table([[t('Meter')], [t('Start → Latest')], [t('Usage')], [t('Changes / readings'), 'num'], [t('Interval')], [t('Battery')], [t('Last heard')]],
            meters.map((s) => ({
              name: s.device,
              cells: [
                h('td.mono', s.device),
                h('td.mono', s.vfirst === null || s.vfirst === undefined ? '–' : `${s.vfirst} → ${s.vlast}${s.unit ? ' ' + s.unit : ''}`),
                h('td.mono', (s.vdelta || 0) > 0 ? h('span.chip.accent', fmtDelta(s.vdelta, s.unit)) : h('span.faint', fmtDelta(s.vdelta, s.unit))),
                h('td.num.small', fmtChanges(s)),
                h('td.small.muted', fmtInterval(s.interval_s)),
                battCell(s),
                h('td.small.muted', fmtAgo(iso(s.last))),
              ],
            })), (r) => toMessages(r.name)())));
      }
      if (others.length) {
        out.push(h('section.card', h('div.card-head', h('h2', meters.length ? t('Other sensors') : t('Devices')), h('span.faint.small', t('Click a row to see its readings'))),
          table([[t('Device')], [t('Kind')], [t('Main reading: min / average / max')], [t('Changes / readings'), 'num'], [t('Interval')], [t('Battery')], [t('Last heard')]],
            others.map((s) => ({
              name: s.device,
              cells: [
                h('td.mono', s.device),
                h('td.small.muted', cat[s.category] || ''),
                h('td.mono', s.vmin === null ? '–' : `${s.label ? t(s.label) + ': ' : ''}${s.vmin} / ${s.vavg} / ${s.vmax}${s.unit ? ' ' + s.unit : ''}`),
                h('td.num.small', fmtChanges(s)),
                h('td.small.muted', fmtInterval(s.interval_s)),
                battCell(s),
                h('td.small.muted', fmtAgo(iso(s.last))),
              ],
            })), (r) => toMessages(r.name)())));
      }
    }
    return out;
  }

  // -- page --------------------------------------------------------------------------------------------------
  const queryParams = () => {
    if (custom && (from || to)) {
      let a = dayEpoch(from, false, utc);
      let b = dayEpoch(to, true, utc);
      if (a !== null && b !== null && a >= b) {
        a = dayEpoch(to, false, utc);
        b = dayEpoch(from, true, utc);
      }
      return { days: 0, since: a, until: b };
    }
    return { days };
  };

  function draw() {
    if (!snap) return;
    const ids = ORDER.filter((id) => snap.addons[id] || cfg().addons.enabled.includes(id));
    const current = sub && ids.includes(sub) ? sub : '';
    const chips = h('div.row.wrap', { style: { gap: '8px' } },
      h('button', { class: !current ? 'primary' : 'ghost', onclick: () => { location.hash = '#/stats/addons'; } }, t('Overview')),
      ...ids.map((id) => h('button', { class: id === current ? 'primary' : 'ghost', onclick: () => { location.hash = `#/stats/addons/${id}`; } },
        h('span.swatch', { style: { background: COLORS[id] } }), NAMES()[id])),
      );
    const customBox = custom ? h('div.row.wrap.small.range-custom',
      h('label.row', h('span.muted', t('From')), h('input', { type: 'date', value: from, 'aria-label': t('From'), onchange: (e) => { from = e.target.value; localStorage.setItem('statsFrom', from); load(); } })),
      h('label.row', h('span.muted', t('To')), h('input', { type: 'date', value: to, 'aria-label': t('To'), onchange: (e) => { to = e.target.value; localStorage.setItem('statsTo', to); load(); } }))) : null;
    const csvHref = '/api/addons/stats/csv' + qs({ ...queryParams(), addon: current, utc: utc ? 1 : '' });
    const range = h('div.stats-filters', seg(RANGES(), custom ? 'custom' : String(days), (v) => {
      if (v === 'custom') {
        custom = true;
        localStorage.setItem('statsCustom', '1');
        if (!from) { from = defaultFrom(); localStorage.setItem('statsFrom', from); }
        if (!to) { to = defaultTo(); localStorage.setItem('statsTo', to); }
      } else {
        custom = false;
        localStorage.setItem('statsCustom', '0');
        days = +v;
        localStorage.setItem('statsDays', v);
      }
      load();
    }), customBox, h('a.btn.ghost', { href: csvHref, title: t('Export statistics as CSV') }, icon('download'), ' ', t('Export CSV')));
    const any = Object.values(snap.addons).some((a) => a.n || a.link);
    mount(body, range, chips,
      ...(!any && !current ? [h('div.card', h('div.empty', t('Nothing decoded in this period.'), ' ', h('a', { href: '#/addons' }, t('Add-ons'))))]
        : current ? detail(current) : overview(ids)),
      h('p.faint.small', { style: { margin: 0 } }, t('Counts of what was decoded, kept for up to {n} days (the messages themselves for a few days).', { n: 90 }),
        snap.days_available ? ' ' + t('Stored so far: {n} days.', { n: snap.days_available }) : ''));
  }

  async function load() {
    try { snap = await api.get('/api/addons/stats' + qs(queryParams())); } catch (e) { errorToast(e); return; }
    draw();
  }

  load();
  reloadTimer = setInterval(load, 15000);
  return { reload: draw, destroy: () => clearInterval(reloadTimer) };
}
