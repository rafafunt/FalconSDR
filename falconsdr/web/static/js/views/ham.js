// Amateur-radio decoders on the Messages page (addons/ham.py): what is being received right now (text as it comes,
// a picture line by line) and the gallery of SSTV pictures.
import { api, confirmDialog, copyText, errorToast, fmtBytes, fmtChannel, fmtDate, fmtTime, h, icon, modal, mount, t, toast } from '../core.js';
import { S, cfg } from '../state.js';

export const HAM = ['sstv', 'cw', 'rtty', 'psk'];
export const hamOn = () => cfg().addons.enabled.some((id) => HAM.includes(id))
  || ((S.live && S.live.schedule_now) || []).some((r) => (r.decoders || []).some((id) => HAM.includes(id)));
const iso = (ts) => new Date(ts * 1000).toISOString();
const pictureUrl = (id) => `/api/addons/picture?id=${encodeURIComponent(id)}`;

export function thumbnail(id) {
  return h('img.sstv-thumb', { src: pictureUrl(id), alt: t('SSTV picture'), loading: 'lazy', onerror: (e) => e.target.remove() });
}

// The panel above the messages. Its elements are kept between polls, so a text being selected is not lost.
export function livePanel(box, names) {
  const cards = new Map();
  let timer = null;
  let dead = false;

  function build(d) {
    const head = h('div.row.wrap', { style: { gap: '8px' } });
    const text = h('pre.msg-detail.live-text', { class: d.addon === 'sstv' ? 'hidden' : '' });
    const image = h('img.sstv-live.hidden', { alt: t('Picture being received') });
    return { el: h('div.live-decoder', head, text, image), head, text, image, shown: '' };
  }

  function update(c, d) {
    const speed = d.addon === 'cw' ? t('{n} WPM', { n: Math.round(d.speed) }) : t('{n} baud', { n: +d.speed.toFixed(2) });
    const receiving = d.addon === 'sstv' ? !!d.image : d.locked;
    mount(c.head, h('b', names()[d.addon]), h('span.mono.small.muted', `${fmtChannel(d.freq_hz)} MHz`), h('span.chip.warn', t('experimental')),
      receiving ? h('span.chip.good.live', h('span.dot'), t('receiving')) : h('span.chip', t('looking for a signal')),
      d.image ? h('span.chip', `${d.image.mode} · ${t('line {n} of {all}', { n: d.image.rows, all: d.image.height })}`) : null,
      d.addon !== 'sstv' && d.locked ? h('span.small.muted', [d.mode, `${d.tone_hz} Hz`, speed, `${t('quality')} ${Math.round(d.quality * 100)}%`].join(' · ')) : null);
    const s = window.getSelection();
    if (d.text !== c.text.textContent && !(s && !s.isCollapsed && c.text.contains(s.anchorNode))) {
      const atEnd = c.text.scrollTop + c.text.clientHeight >= c.text.scrollHeight - 8;
      c.text.textContent = d.text;
      if (atEnd) c.text.scrollTop = c.text.scrollHeight;
    }
    c.image.classList.toggle('hidden', !d.image);
    const key = d.image ? `${d.since}-${d.image.rows}` : '';
    if (key && key !== c.shown) { c.shown = key; c.image.src = `/api/addons/live-picture?freq=${d.freq_hz}&v=${key}`; }
  }

  async function poll() {
    if (!hamOn()) { box.classList.add('hidden'); return; }
    let live = [];
    try { live = (await api.get('/api/addons/live')).decoders; } catch { return; }
    if (dead) return;
    const seen = new Set();
    for (const d of live) {
      const key = `${d.addon}-${d.freq_hz}-${d.since}`;
      seen.add(key);
      if (!cards.has(key)) { const c = build(d); cards.set(key, c); box.append(c.el); }
      update(cards.get(key), d);
    }
    for (const [key, c] of cards) if (!seen.has(key)) { c.el.remove(); cards.delete(key); }
    box.classList.toggle('hidden', !cards.size);
  }
  poll();
  timer = setInterval(poll, 1500);
  return () => { dead = true; clearInterval(timer); };
}

// "Copy" and "Save as a file" of the decoded text that is on the screen, with times and frequencies.
export function textExport(events) {
  const lines = events.filter((e) => e.kind === 'text').map((e) => `${iso(e.ts).slice(0, 19).replace('T', ' ')}Z  ${fmtChannel(e.freq_hz)} MHz  ${e.mode}  ${e.text}`);
  if (!lines.length) return null;
  const save = () => {
    const url = URL.createObjectURL(new Blob([lines.join('\n') + '\n'], { type: 'text/plain;charset=utf-8' }));
    h('a', { href: url, download: `falconsdr-text-${iso(Date.now() / 1000).slice(0, 19).replace(/[:T]/g, '-')}.txt` }).click();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
  };
  return h('div.row.wrap', { style: { gap: '8px' } },
    h('button.ghost', { onclick: () => copyText(lines.join('\n')) }, icon('text'), t('Copy the text')),
    h('button.ghost', { onclick: save }, icon('download'), t('Save the text')));
}

export function gallery(box) {
  let pictures = [];
  let sig = null;
  let dead = false;

  async function remove(p) {
    if (!await confirmDialog(t('Delete the picture?'), t('It is removed from the disk.'), t('Delete'), true)) return;
    try { await api.post('/api/addons/delete-pictures', { ids: [p.id] }); toast(t('Deleted'), 'good'); } catch (e) { errorToast(e); }
    load();
  }

  const details = (p) => [p.mode, `${fmtChannel(p.freq_hz)} MHz`, `${fmtDate(iso(p.ts))} ${fmtTime(iso(p.ts))}`, `${p.width}×${p.height}`,
    p.sig_level !== undefined ? `${p.sig_level} dBFS` : '', `${t('quality')} ${Math.round(p.quality * 100)}%`, fmtBytes(p.size)].filter(Boolean).join(' · ');

  function show(p) {
    modal(`SSTV ${p.mode}`, h('div.col', { style: { gap: '10px' } },
      h('img.sstv-full', { src: pictureUrl(p.id), alt: t('SSTV picture') }),
      h('p.small.muted', { style: { margin: 0 } }, details(p)),
      h('a.btn', { href: `${pictureUrl(p.id)}&download=1`, download: '' }, icon('download'), t('Download'))));
  }

  function draw() {
    mount(box, h('h3', { style: { margin: '14px 0 8px' } }, `${t('Received pictures')} · ${pictures.length}`),
      pictures.length ? h('div.sstv-grid', ...pictures.map((p) => h('div.sstv-card',
        h('button.sstv-open', { onclick: () => show(p), 'aria-label': `${t('Show the picture')} ${p.mode} ${fmtTime(iso(p.ts))}` },
          h('img', { src: pictureUrl(p.id), alt: '', loading: 'lazy' })),
        h('div.row.wrap', { style: { gap: '6px' } }, h('b', p.mode), p.complete ? null : h('span.chip.warn', t('incomplete')), h('span.spacer'),
          h('a.btn.icon.ghost', { href: `${pictureUrl(p.id)}&download=1`, download: '', title: t('Download'), 'aria-label': t('Download') }, icon('download')),
          h('button.icon.ghost.danger', { onclick: () => remove(p), title: t('Delete'), 'aria-label': t('Delete') }, icon('trash'))),
        h('div.small.muted', `${fmtChannel(p.freq_hz)} MHz · ${fmtDate(iso(p.ts))} ${fmtTime(iso(p.ts))}`))))
        : h('div.empty', t('No picture received yet.')));
  }

  async function load() {
    try { pictures = (await api.get('/api/addons/pictures')).pictures; } catch { return; }
    const next = pictures.map((p) => p.id).join();
    if (dead || next === sig) return;
    sig = next;
    draw();
  }
  load();
  const timer = setInterval(load, 5000);
  return () => { dead = true; clearInterval(timer); };
}
