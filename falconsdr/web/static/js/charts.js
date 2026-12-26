// The charts of the Statistics pages: columns over time and the hours of the week. Plain HTML, a readout on hover,
// touch and with the arrow keys (one tab stop per chart, not one per column).
import { fmtHour, h, mount, t } from './core.js';

// The periods both statistics pages offer, in days (0 = everything, custom = date range).
export const RANGES = () => [['1', t('24 h')], ['7', t('7 days')], ['30', t('30 days')], ['90', t('90 days')], ['0', t('Everything')], ['custom', t('Custom…')]];

const num = (n) => Number(n).toLocaleString();

// 0, half and a round number at or above the highest column.
function ticks(max) {
  if (!(max > 0)) return [0, 1];
  const p = 10 ** Math.floor(Math.log10(max));
  const top = [1, 2, 3, 4, 5, 6, 8, 10].map((k) => k * p).find((v) => v >= max * 0.999);
  return Number.isInteger(top) && top % 2 ? [0, top] : [0, top / 2, top];
}

// Pointer, focus and arrow keys show the same readout. marks: elements in order; perRow: how far up/down moves.
function readout(box, marks, tip, text, { onPick, perRow = 0 } = {}) {
  let at = -1;
  const show = (i) => {
    if (marks[at]) marks[at].classList.remove('on');
    at = i;
    const m = marks[i];
    if (!m) { tip.classList.add('hidden'); return; }
    m.classList.add('on');
    mount(tip, text(i));
    tip.classList.remove('hidden');
    const b = box.getBoundingClientRect(), r = m.getBoundingClientRect(), w = tip.offsetWidth;
    tip.style.left = `${Math.max(0, Math.min(b.width - w, r.left - b.left + r.width / 2 - w / 2))}px`;
    tip.style.top = `${(m.dataset.top ? r.top - b.top : 0) - tip.offsetHeight - 6}px`;
  };
  marks.forEach((m, i) => {
    m.addEventListener('pointerenter', () => show(i));
    if (onPick) m.addEventListener('click', () => onPick(i));
  });
  box.addEventListener('pointerleave', () => show(-1));
  box.addEventListener('focus', () => { if (at < 0 && box.matches(':focus-visible')) show(marks.length - 1); });
  box.addEventListener('blur', () => show(-1));
  box.addEventListener('keydown', (e) => {
    const by = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -perRow, ArrowDown: perRow }[e.key];
    if (by) { e.preventDefault(); show(Math.max(0, Math.min(marks.length - 1, at + by))); }
    else if (e.key === 'Enter' && onPick && at >= 0) onPick(at);
  });
}

// items: [{ label, tip, value }] or, stacked, [{ label, tip, parts: [[value, color], ...] }]. tip: lines, the first one bold.
export function columns(items, { color = 'var(--accent)', format = num, onPick, name = '' } = {}) {
  const totals = items.map((x) => (x.parts ? x.parts.reduce((a, [v]) => a + v, 0) : x.value));
  const scale = ticks(Math.max(0, ...totals));
  const top = scale[scale.length - 1];
  const cols = items.map((x, i) => h('div.slot', { class: onPick ? 'pick' : '' },
    h('div.fill', { style: { height: `${(totals[i] / top) * 100}%`, minHeight: totals[i] ? '2px' : '0' } },
      (x.parts || [[x.value, color]]).filter(([v]) => v).map(([v, c]) => h('i', { style: { flex: v, background: c } })))));
  const every = Math.ceil(items.length / (innerWidth < 680 ? 6 : 12));
  const tip = h('div.chart-tip.hidden', { role: 'status' });
  const grid = { gridTemplateColumns: `repeat(${items.length}, minmax(0, 1fr))` };
  const box = h('div.chart', { tabindex: 0, role: 'group', 'aria-label': name },
    h('div.chart-y', h('div.widest', format(top)), scale.map((v) => h('span', { style: { bottom: `${(v / top) * 100}%` } }, format(v)))),
    h('div.plot', scale.map((v) => h('div.line', { style: { bottom: `${(v / top) * 100}%` } })), h('div.cols', { style: grid }, cols)),
    h('div.chart-x', { style: grid }, items.map((x, i) => h('span', i % every ? '' : x.label))),
    tip);
  readout(box, cols, tip, (i) => items[i].tip.map((line, n) => h(n ? 'div' : 'b', line)), { onPick });
  return box;
}

// rows: 7 x 24 of [count, how many times that hour occurred]; days: the names of the weekdays from Monday.
export function weekHeat(rows, days, { name = '' } = {}) {
  const avg = rows.map((row) => row.map(([n, times]) => (times ? n / times : 0)));
  const top = Math.max(1e-9, ...avg.flat());
  const shade = (v) => (v ? String(0.14 + 0.86 * (v / top)) : '0');
  const cells = avg.flatMap((row) => row.map((v) => h('div.cell', { 'data-top': '1' }, h('i', { style: { opacity: shade(v) } }))));
  const tip = h('div.chart-tip.hidden', { role: 'status' });
  const box = h('div.chart.heat', { tabindex: 0, role: 'group', 'aria-label': name },
    days.map((d, w) => [h('span.day', d), cells.slice(w * 24, w * 24 + 24)]),
    h('span'), Array.from({ length: 24 }, (_, hr) => h('span.hour', hr % 3 ? '' : fmtHour(hr, true))), tip);
  readout(box, cells, tip, (i) => {
    const w = Math.floor(i / 24), hr = i % 24, [n] = rows[w][hr], v = avg[w][hr];
    return [h('b', t('{n} on average', { n: v >= 10 ? num(Math.round(v)) : num(+v.toFixed(1)) })),
      h('div', `${days[w]} ${fmtHour(hr)}–${fmtHour((hr + 1) % 24)}`), h('div', t('{n} in total', { n: num(n) }))];
  }, { perRow: 24 });
  return box;
}

// The busiest hour of the week as [weekday, hour], null when there is too little to say so.
export function busiestHour(rows) {
  let best = null, top = 0, total = 0;
  rows.forEach((row, w) => row.forEach(([n, times]) => { total += n; if (times && n / times > top) top = n / times; }));
  if (total < 100) return null;
  rows.forEach((row, w) => row.forEach(([n, times], hr) => { if (!best && times && n / times === top) best = [w, hr]; }));
  return best;
}
