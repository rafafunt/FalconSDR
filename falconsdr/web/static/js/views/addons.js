// "Add-ons" page, the decoders and tools card: ACARS and APRS (our own decoders on the scanner's channels)
// and rtl_433 / VDL2 (external programs that take the receiver for themselves). Transcription and digital
// voice live on the same page (settings.js, scope 'addons').
import { api, errorToast, fmtExact, h, icon, select, t, toast, toggle } from '../core.js';
import { S, cfg, loadSettings, patchConfigNow, saveBlacklist } from '../state.js';
import { newBand } from './bands.js';
import { HAM } from './ham.js';

const mhz = (hz) => fmtExact(hz);
// "131.525, 131.725" separates (comma and space); "131,525" (comma between digits) is a decimal comma.
const parseMhz = (text) => text.replace(/,\s+/g, ' ').split(/[\s;]+/).filter(Boolean).map((v) => Math.round(parseFloat(v.replace(',', '.')) * 1e6)).filter((v) => v > 0);

const gcd = (a, b) => (b ? gcd(b, a % b) : a);
// Is this frequency inside a scanned band or a Memory List channel? (A schedule may still switch it off.)
const scanned = (hz) => cfg().bands.some((b) => b.enabled !== false && hz >= b.start_hz - 5000 && hz <= b.stop_hz + 5000)
  || (S.settings.channels || []).some((c) => c.enabled !== false && Math.abs(c.freq_hz - hz) <= 5000);

// Is this frequency actively blocked by the Blacklist?
const blacklisted = (hz) => (S.settings.blacklist || []).some(
  (b) => b.enabled !== false && Math.abs(b.freq_hz - hz) <= (b.margin_hz ?? 5000),
);
async function unblockAddonFreqs(freqs) {
  const next = (S.settings.blacklist || []).map((b) => (
    b.enabled !== false && freqs.some((f) => Math.abs(b.freq_hz - f) <= (b.margin_hz ?? 5000))
      ? { ...b, enabled: false } : b
  ));
  return saveBlacklist(next);
}

// The amateur decoders need the scanner on the very dial frequency when it is SSB: the tones move with it.
const hamDemod = (a, hz) => (a.demods || [])[a.frequencies.indexOf(hz)] || 'NFM';
const hamScanned = (a, hz) => (hamDemod(a, hz) === 'NFM' ? scanned(hz)
  : cfg().bands.some((b) => b.enabled !== false && hz >= b.start_hz - 100 && hz <= b.stop_hz + 100 && Math.abs((hz - b.start_hz) - Math.round((hz - b.start_hz) / b.step_hz) * b.step_hz) <= 100)
    || (S.settings.channels || []).some((c) => c.enabled !== false && Math.abs(c.freq_hz - hz) <= 100));

function addToScan(a) {
  if (HAM.includes(a.id)) {          // far apart (HF and VHF): one frequency each, not a range
    const bands = a.frequencies.filter((f) => !hamScanned(a, f)).map((f) => newBand({ start_hz: f, stop_hz: f, modulation: hamDemod(a, f),
      step_hz: hamDemod(a, f) === 'NFM' ? 12500 : 3000, label: `${a.name} ${mhz(f)}` }));
    return patchConfigNow({ bands: [...cfg().bands, ...bands] });
  }
  const f = [...a.frequencies].sort((x, y) => x - y);
  const step = a.id === 'tetra' ? 25000 : (f.length > 1 ? f.slice(1).reduce((g, v, i) => gcd(g, v - f[i]), 0) : 12500);
  const mod = a.id === 'acars' ? 'AM' : a.id === 'tetra' ? 'TETRA' : 'NFM';
  const band = newBand({ start_hz: f[0], stop_hz: f[f.length - 1], step_hz: step, modulation: mod, label: a.name });
  return patchConfigNow({ bands: [...cfg().bands, band] });
}

const devName = (d) => {
  const args = String(d.device_args || '');
  return (args.match(/label=([^,]+)/) || args.match(/serial=([^,]+)/) || [])[1] || d.driver || '';
};
export const receiverName = (i) => {
  if (i === 0) return t('Receiver 1 (main)');
  const extra = (cfg().device.extra_devices || [])[i - 1];
  return extra ? `${t('Receiver {n}', { n: i + 1 })} (${devName(extra)})` : t('Receiver {n}', { n: i + 1 });
};

function setting(title, desc, control) {
  if (control && control.querySelector) {
    const field = control.matches('input, select') ? control : control.querySelector('input, select');
    if (field && !field.getAttribute('aria-label')) field.setAttribute('aria-label', title);
  }
  return h('div.setting', h('div', h('b', title), desc ? h('p', desc) : null), control);
}

export function decodersCard(box, onRender = null) {
  let rows = [];
  let busy = false;
  let starting = '';   // the add-on being started: stopping the scanner and waiting for the receiver takes seconds
  let timer = null;
  let dead = false;
  let wmbusDrivers = null;   // lazy-loaded from /api/addons/wmbus-drivers when wmbusmeters is installed
  const opened = new Set();  // cards and folds the user opened: the page is drawn anew every few seconds
  let editingMeter = null;   // { idx, name, id, driver, keySet } while editing a saved meter

  async function act(path, body) {
    busy = true;
    if (path === '/api/addons/run') {
      starting = body.id;
      toast(t('Starting… the scanner stops first and the receiver needs a moment.'));
      render();
    }
    let ok = false;
    try {
      const r = await api.post(path, body);
      rows = r.addons;
      await loadSettings();     // the navigation shows "Messages" as soon as something is on
      ok = true;
    } catch (e) { errorToast(e); }
    busy = false;
    starting = '';
    if (!dead) render();
    return ok;
  }

  const fold = (key, title, ...content) => h('details.addon-advanced', { open: opened.has(key), ontoggle: (e) => { if (e.target.open) opened.add(key); else opened.delete(key); } },
    h('summary', title), ...content);

  // The TETRA speech codec: ETSI's own code, fetched from etsi.org and compiled here - never shipped by FalconSDR.
  function codecInstall(a) {
    const st = a.codec_install;
    if (!st) return null;
    const parts = [];
    if (a.codec_installed) {
      parts.push(h('div.row.wrap', h('span.chip.good', t('Speech codec installed')),
        h('button.ghost.danger', { onclick: () => act('/api/addons/uninstall', { id: 'tetra_codec' }) }, icon('trash'), t('Remove the codec'))));
    } else {
      parts.push(h('p.faint.small', { style: { margin: 0 } },
        t('Clear (unencrypted) calls need ETSI\'s speech codec. FalconSDR does not contain it: one click downloads it from etsi.org to this computer and compiles it here (a C compiler is needed). ETSI publishes this code for implementers of TETRA, but that covers the code only, not patents - the codec may be patented in your country, check before you use it. Encrypted calls are never decoded.')),
        h('div.row.wrap',
          st.running ? h('span.chip.accent.live', h('span.dot'), t('Installing…'))
            : h('button.primary', { onclick: () => act('/api/addons/install', { id: 'tetra_codec' }) }, icon('download'), t('Download the speech codec from ETSI'))));
    }
    if (st.log && st.log.length && !a.codec_installed) parts.push(h('pre.msg-detail', st.log.join('\n')));
    if (st.error) parts.push(h('span', { style: { color: 'var(--red)' } }, t('Installation failed: {error}', { error: st.error })));
    if (st.hint) parts.push(h('div.col', { style: { gap: '4px' } },
      h('span.small', t('Install what the build needs first (this needs administrator rights, so FalconSDR does not run it):')), h('code', st.hint)));
    if (st.link) parts.push(h('a', { href: st.link, target: '_blank', rel: 'noopener' }, st.link));
    return h('div.col', { style: { gap: '8px', margin: '8px 0' } }, ...parts);
  }

  async function load() {
    try { rows = (await api.get('/api/addons')).addons; } catch { return; }
    if (dead) return;
    const a = document.activeElement;
    const editing = editingMeter !== null || (box.contains(a) && ['INPUT', 'SELECT', 'SUMMARY'].includes(a.tagName));   // a refresh would wipe what is being typed
    if (!busy && !editing) render();
    const wmb = rows.find((r) => r.id === 'wmbusmeters');
    if (wmb && wmb.installed && wmbusDrivers === null) {
      wmbusDrivers = [];
      api.get('/api/addons/wmbus-drivers').then((r) => { wmbusDrivers = r.drivers || []; if (!dead && !busy && editingMeter === null) render(); }).catch(() => {});
    }
    if (rows.some((r) => (r.install && r.install.running) || (r.codec_install && r.codec_install.running))) { clearInterval(timer); timer = setInterval(load, 1500); } else { clearInterval(timer); timer = setInterval(load, 3000); }
  }

  function frequencyEditor(a) {
    const input = h('input', { value: a.frequencies.map(mhz).join(', '), style: { width: '260px' }, 'aria-label': t('Channels (MHz)') });
    const save = h('button', { onclick: () => act('/api/addons/configure', { id: a.id, frequencies: parseMhz(input.value) }) }, t('Save'));
    return h('div.row.wrap', input, save);
  }

  // With several receivers each add-on gets its own: an external program holds that one while the others
  // keep scanning; a built-in decoder only decodes what that one hears.
  function receiverPicker(a) {
    const extras = cfg().device.extra_devices || [];
    if (!extras.length) return null;
    const options = [...(a.kind === 'builtin' ? [['-1', t('Any receiver')]] : []), ...[0, ...extras.map((_, i) => i + 1)].map((i) => [String(i), receiverName(i)])];
    return setting(t('Receiver'), a.kind === 'builtin' ? t('Decode only what this receiver hears.') : t('This program takes this receiver; the others keep scanning.'),
      select(options, String(a.receiver), (v) => act('/api/addons/configure', { id: a.id, receiver: +v }), { style: { width: 'auto' }, disabled: a.running }));
  }

  // -- settings of an external program: friendly controls that the server turns into the program's flags ------
  const BANDS = () => [
    ['433', '433.92 MHz', t('most sensors')],
    ['868', '868.3 MHz', t('European 868 MHz')],
    ['wmbus', '868.95 MHz', t('wM-Bus (water, heat)')],
    ['315', '315 MHz', t('US & tyre pressure')],
    ['345', '345 MHz', t('security sensors')],
    ['915', '915 MHz', t('US meters & sensors')],
  ];
  const BAND_MHZ = { '433': 433.92, '868': 868.3, wmbus: 868.95, '315': 315, '345': 345, '915': 915 };
  const countWindows = (mhzList) => {
    const sorted = [...new Set(mhzList.map(Number).filter((x) => x > 0))].sort((a, b) => a - b);
    let n = 0;
    for (let i = 0; i < sorted.length;) {
      const start = sorted[i];
      n += 1;
      while (i < sorted.length && sorted[i] - start <= 1.8) i += 1;
    }
    return n;
  };
  const selectedBands = (o) => {
    if (Array.isArray(o.bands)) return o.bands;
    if (o.band === '433+868') return ['433', '868'];
    if (o.band === 'custom') return [];
    return o.band ? [o.band] : ['433'];
  };
  const setOption = (a, key, value) => act('/api/addons/configure', { id: a.id, options: { [key]: value } });
  const numberOption = (a, key, attrs) => h('input', { type: 'number', value: a.options[key], style: { width: '110px' }, ...attrs,
    onchange: (e) => setOption(a, key, e.target.value) });

  // The decoders rtl_433 keeps off by default (too many false alarms): listed by the program itself, tick the ones you have.
  // The element is built once and reused by every render of the card (the page refreshes every few seconds and after each
  // change), otherwise it would close, reload and lose its scroll position under the user's hand; ticking saves quietly.
  const pickers = new Map();
  function decoderPicker(a) {
    const cached = pickers.get(a.id);
    if (cached) { requestAnimationFrame(() => { cached.list.scrollTop = cached.top; }); return cached.details; }
    const list = h('div.col', { style: { gap: '4px', maxHeight: '320px', overflow: 'auto' } });
    const chosen = new Set(a.options.extra_decoders);
    const summary = h('summary');
    const details = h('details.addon-advanced', summary, list);
    const entry = { details, list, top: 0 };
    list.addEventListener('scroll', () => { entry.top = list.scrollTop; });
    const label = () => { summary.textContent = t('Extra decoders ({n} switched on)', { n: chosen.size }); };
    let timer = null;
    const save = () => {
      label();
      clearTimeout(timer);
      timer = setTimeout(() => api.post('/api/addons/configure', { id: a.id, options: { extra_decoders: [...chosen] } }).catch(errorToast), 400);
    };
    label();
    let loaded = false;
    details.addEventListener('toggle', async () => {
      if (!details.open || loaded) return;
      loaded = true;
      list.replaceChildren(h('span.faint.small', t('Loading…')));
      let known = [];
      try { known = (await api.get('/api/addons/protocols')).protocols.filter((p) => !p.default); } catch { /* shown as empty below */ }
      const boxes = known.map((p) => h('input', { type: 'checkbox', checked: chosen.has(p.id), onchange: (e) => { if (e.target.checked) chosen.add(p.id); else chosen.delete(p.id); save(); } }));
      const setAll = (on) => { boxes.forEach((x, i) => { x.checked = on; if (on) chosen.add(known[i].id); else chosen.delete(known[i].id); }); save(); };
      list.replaceChildren(
        known.length ? h('div.row.wrap', { style: { gap: '8px' } }, h('button.small', { onclick: () => setAll(true) }, t('Select all')), h('button.small', { onclick: () => setAll(false) }, t('Clear')),
          h('span.faint.small', t('These decoders are off by default because they report false alarms more often.'))) : h('span.faint.small', t('The program did not list its decoders.')),
        ...known.map((p, i) => h('label.switch', boxes[i], h('span.label', p.name))));
    });
    pickers.set(a.id, entry);
    return details;
  }

  function optionRows(a) {
    const o = a.options;
    const rowsOut = [];
    if (a.id === 'rtl_433') {
      const active = selectedBands(o);
      const custom = (o.custom_mhz || '').split(/\s+/).filter(Boolean);
      const toggleBand = (id) => {
        const next = active.includes(id) ? active.filter((x) => x !== id) : [...active, id];
        if (!next.length && !custom.length) {
          toast(t('Keep at least one band or enter your own frequency.'));
          return;
        }
        setOption(a, 'bands', next);
      };
      const picks = h('div.band-picks', ...BANDS().map(([id, freq, hint]) => {
        const on = active.includes(id);
        return h('button.band-pick', { type: 'button', class: on ? 'on' : '', 'aria-pressed': String(on), onclick: () => toggleBand(id) },
          h('b', freq), h('span', hint));
      }));
      rowsOut.push(setting(t('Bands'), t('Select one or more bands. Nearby bands (like 868.3 and 868.95 MHz) are received simultaneously in one capture window; distant bands switch automatically.'), picks));
      const allMhz = [...active.map((id) => BAND_MHZ[id]).filter(Boolean), ...custom.map((v) => parseFloat(v.replace(',', '.'))).filter((x) => x > 0)];
      const uniqueMhz = [...new Set(allMhz)];
      const winCount = countWindows(uniqueMhz);
      if (uniqueMhz.length > 1 && winCount === 1) {
        rowsOut.push(h('p.faint.small', { style: { margin: 0 } },
          t('All selected frequencies fit in one capture window — received simultaneously without switching.')));
      }
      const wmb = rows.find((r) => r.id === 'wmbusmeters');
      const wmbCount = wmb && wmb.installed && wmb.options && Array.isArray(wmb.options.meters) ? wmb.options.meters.length : 0;
      const hasWmbusBand = active.includes('wmbus') || uniqueMhz.some((f) => Math.abs(f - 868.95) < 0.05);
      if (wmb && !wmb.installed && hasWmbusBand) {
        rowsOut.push(h('p.faint.small', { style: { margin: 0 } },
          t('Install wM-Bus meters below to decode your own water, heat or gas meters automatically inside rtl_433.')));
      } else if (wmb && wmb.installed && !wmbCount && hasWmbusBand) {
        rowsOut.push(h('p.faint.small', { style: { margin: 0 } },
          t('wM-Bus meters is installed — add your own meter IDs in its card below to decode them automatically here.')));
      } else if (wmbCount && hasWmbusBand) {
        rowsOut.push(h('p.faint.small', { style: { margin: 0 } },
          t('Your configured wM-Bus meters ({n}) are also decoded automatically here when 868.95 MHz is selected.', { n: wmbCount })));
      } else if (wmbCount) {
        rowsOut.push(h('p.faint.small', { style: { margin: 0 } },
          t('Select 868.95 MHz above to also decode your {n} configured wM-Bus meters here.', { n: wmbCount })));
      }
      const input = h('input', { value: o.custom_mhz, placeholder: '868.5, 433.42', style: { width: '220px' }, 'aria-label': t('Extra frequencies (MHz)') });
      rowsOut.push(setting(t('Extra frequencies (MHz)'), t('Optional: added alongside the selected bands (separated by spaces or "comma and space").'),
        h('div.row.wrap', input, h('button', { onclick: () => setOption(a, 'custom_mhz', input.value) }, t('Save')))));
      if (winCount > 1) {
        rowsOut.push(setting(t('Switch every (seconds)'),
          uniqueMhz.length > winCount
            ? t('Switches between {n} capture windows; nearby frequencies inside a window are received simultaneously.', { n: winCount })
            : t('With several frequencies the receiver listens to each in turn.'),
          numberOption(a, 'hop_s', { min: 1, max: 3600 })));
      }
    }
    if (a.id === 'wmbusmeters') {
      const meters = Array.isArray(o.meters) ? o.meters : [];
      const ed = editingMeter;
      const removeMeter = (idx) => { editingMeter = null; setOption(a, 'meters', meters.filter((_, i) => i !== idx)); };
      const startEdit = (idx) => {
        const m = meters[idx];
        editingMeter = { idx, name: m.name, id: m.id, driver: m.driver || 'auto', keySet: !!(m.key_set || (m.key && m.key !== 'NOKEY')) };
        render();
      };
      const nameIn = h('input', { value: ed ? ed.name : '', placeholder: t('Name (e.g. Water meter)'), style: { width: '160px' }, 'aria-label': t('Meter name') });
      const idIn = h('input', { value: ed ? ed.id : '', placeholder: t('ID (hex, e.g. 2198715e)'), style: { width: '150px' }, 'aria-label': t('Meter ID') });
      const drvList = h('datalist', { id: 'wmbus-drivers' },
        ...(wmbusDrivers || [{ name: 'auto', type: 'Auto' }]).map((d) => h('option', { value: d.name }, d.type ? `${d.name} (${d.type})` : d.name)));
      const drvIn = h('input', { value: ed ? ed.driver : 'auto', list: 'wmbus-drivers', placeholder: 'auto', style: { width: '110px' }, 'aria-label': t('Driver') });
      const keyIn = h('input', {
        type: 'password', autocomplete: 'off',
        placeholder: ed && ed.keySet ? t('Leave empty to keep saved key, or NOKEY') : t('AES key (32 hex, or empty / NOKEY)'),
        style: { width: '240px' }, 'aria-label': t('AES key'),
      });
      const saveMeter = async () => {
        const mid = idIn.value.trim();
        if (!mid) { toast(t('Enter the meter ID first.')); return; }
        const rawKey = keyIn.value.trim();
        const key = rawKey ? rawKey : (ed && ed.keySet ? '••••••••' : 'NOKEY');
        const entry = { name: nameIn.value.trim() || t('Meter'), id: mid, driver: drvIn.value.trim() || 'auto', key };
        if (ed) editingMeter = { ...ed, name: entry.name, id: mid, driver: entry.driver };
        const next = ed ? meters.map((m, i) => (i === ed.idx ? entry : m)) : [...meters, entry];
        if (await setOption(a, 'meters', next)) {
          editingMeter = null;
          if (!dead) render();
        }
      };
      const rowsList = meters.length
        ? h('div.col', { style: { gap: '6px', width: '100%' } }, ...meters.map((m, i) => h('div.row.wrap', { style: { gap: '8px', alignItems: 'center' } },
          h('b', m.name),
          h('span.chip.mono', `#${m.id}`),
          h('span.chip', m.driver),
          h('span.faint.small', (m.key_set || (m.key && m.key !== 'NOKEY')) ? t('AES key set') : t('no key')),
          h('span.spacer'),
          h('button.ghost.small', { onclick: () => startEdit(i) }, t('Edit')),
          h('button.ghost.small.danger', { onclick: () => removeMeter(i) }, icon('trash'), t('Remove')))))
        : h('p.faint.small', { style: { margin: 0 } }, t('No meters configured yet.'));
      rowsOut.push(h('div.col', { style: { gap: '8px', paddingTop: '12px', borderTop: '1px solid var(--separator)' } },
        h('div', h('b', t('Your meters')), h('p.faint.small', { style: { margin: '2px 0 0' } },
          t('Only the exact meter IDs listed here are decoded — use only for your own meters. Encrypted meters require the 32-character AES-128 key from your utility or vendor; keys are stored masked and never guessed.'))),
        rowsList, drvList,
        h('div.row.wrap', { style: { gap: '6px' } }, nameIn, idIn, drvIn, keyIn,
          h('button', { onclick: saveMeter }, ed ? t('Save meter') : t('Add meter')),
          ed ? h('button.ghost', { onclick: () => { editingMeter = null; render(); } }, t('Cancel')) : null)));
    }
    if (a.id === 'rtl_433') {
      rowsOut.push(setting(t('Capture width'), t('Wider is needed by some meters and tyre sensors; automatic is right for most.'),
        select([['', t('Automatic')], ['1000k', '1000 kHz'], ['1200k', '1200 kHz'], ['2048k', '2048 kHz']], o.sample_rate, (v) => setOption(a, 'sample_rate', v), { style: { width: 'auto' } })));
    }
    rowsOut.push(setting(t('Gain (dB)'), t('Leave empty for automatic gain.'), numberOption(a, 'gain', { min: 0, max: 80, step: 'any', placeholder: t('auto') })));
    rowsOut.push(setting(t('Frequency correction (ppm)'), t('For a receiver whose frequency is off. 0 for most.'), numberOption(a, 'ppm', { min: -500, max: 500 })));
    if (a.id === 'rtl_433') {
      rowsOut.push(setting(t('Show remote controls and key fobs'), t('Off by default: they belong to somebody\'s car, garage or door. Their codes are never stored, even when this is on.'),
        toggle('', !!o.remotes, (v) => setOption(a, 'remotes', v))));
      rowsOut.push(decoderPicker(a));
      rowsOut.push(setting(t('Units'), '', select([['native', t('As the sensor reports')], ['si', t('Metric (°C, km/h)')], ['customary', t('Imperial (°F, mph)')]],
        o.units, (v) => setOption(a, 'units', v), { style: { width: 'auto' } })));
    }
    return rowsOut;
  }

  // "" = found automatically. The program is started for each transmission, so a change works from the next one.
  function hamOptions(a) {
    const o = a.options;
    const choice = (key, options) => select(options, o[key], (v) => setOption(a, key, v), { style: { width: 'auto' } });
    const auto = (key, attrs) => numberOption(a, key, { placeholder: t('auto'), ...attrs });
    const out = [setting(t('Demodulation'), t('Automatic: FM above 30 MHz for SSTV and RTTY; below, the sideband amateurs use for this mode.'),
      choice('demod', [['auto', t('Automatic')], ['NFM', 'NFM'], ['USB', 'USB'], ['LSB', 'LSB']]))];
    if (a.id === 'cw') {
      out.push(setting(t('Speed (WPM)'), t('Empty: measured from the signal.'), auto('wpm', { min: 5, max: 60 })),
        setting(t('Detection threshold (%)'), t('How far above the noise a tone counts as a key press. Lower for weak signals, higher when noise is decoded.'), numberOption(a, 'threshold', { min: 20, max: 80 })));
    }
    if (a.id === 'rtty') {
      out.push(setting(t('Speed (baud)'), t('Empty: found among the usual ones (45.45, 50, 75).'), auto('baud', { min: 40, max: 110, step: 'any' })),
        setting(t('Shift (Hz)'), t('Empty: measured from the signal; amateurs use 170 Hz.'), auto('shift', { min: 60, max: 1000 })),
        setting(t('Polarity'), '', choice('polarity', [['auto', t('Automatic')], ['normal', t('Normal')], ['reverse', t('Reversed')]])));
    }
    if (a.id === 'psk') out.push(setting(t('Mode'), '', choice('mode', [['auto', t('Automatic')], ['31', 'PSK31'], ['63', 'PSK63']])));
    if (a.id !== 'sstv') out.push(setting(t('Tone (Hz)'), a.id === 'rtty' ? t('The middle between the two tones. Empty: the strongest signal in the channel.') : t('Empty: the strongest signal in the channel.'), auto('tone', { min: 300, max: 2800 })));
    return fold(`${a.id}-decoder`, t('Decoder settings'), h('p.faint.small', { style: { margin: '6px 0' } }, t('Changes work from the next transmission.')), ...out);
  }

  // The button or switch that turns an add-on on, always in the same place: next to its name.
  function mainControl(a, external) {
    const st = a.install || {};
    if (!a.installed) {
      if (!a.can_install) return null;
      return st.running ? h('span.chip.accent.live', h('span.dot'), t('Installing…'))
        : h('button', { onclick: () => act('/api/addons/install', { id: a.id }) }, icon('download'),
          (external || a.kind === 'audio') ? t('Install') : t('Build decoder'));
    }
    if (!external) {
      return toggle(a.enabled ? t('On') : t('Off'), a.enabled, (v) => {
        if (v) opened.add(a.id);       // what it needs to be set up is in there
        act('/api/addons/configure', { id: a.id, enabled: v });
      });
    }
    if (starting === a.id) return h('button.primary', { disabled: true }, h('span.spinner'), t('Starting…'));
    if (a.running) return h('button', { onclick: () => act('/api/addons/stop', { id: a.id }) }, icon('stop'), t('Stop'));
    return h('button.primary', { disabled: !!starting, onclick: () => act('/api/addons/run', { id: a.id }) }, icon('play'), t('Start'));
  }

  function installProblems(a) {
    const st = a.install || {};
    return [st.log && st.log.length ? h('pre.msg-detail', st.log.join('\n')) : null,
      st.error ? h('span', { style: { color: 'var(--red)' } }, t('Installation failed: {error}', { error: st.error })) : null,
      st.hint ? h('div.col', { style: { gap: '4px' } },
        h('span.small', t('Install what the build needs first (this needs administrator rights, so FalconSDR does not run it):')), h('code', st.hint)) : null];
  }

  function pathSetting(a) {
    const input = h('input', { placeholder: t('Path of the program'), value: a.path, style: { width: 'min(320px, 100%)' }, 'aria-label': t('Path of the program') });
    return setting(t('Program'), t('Where it is installed, if FalconSDR does not find it by itself.'),
      h('div.row.wrap', input, h('button', { onclick: () => act('/api/addons/configure', { id: a.id, path: input.value }) }, t('Save'))));
  }

  const uninstall = (a, label) => h('div.row', h('button.ghost.danger', { onclick: () => act('/api/addons/uninstall', { id: a.id }) }, icon('trash'), label));

  // One add-on: name, state, what it does and its switch; everything else is behind "Settings".
  function card(a) {
    const external = a.kind === 'external';
    const audio = a.kind === 'audio';
    const status = [
      a.experimental ? h('span.chip.warn', t('experimental')) : null,
      a.waiting ? h('span.chip.warn', t('receiver disconnected - waiting')) : a.running ? h('span.chip.good.live', h('span.dot'), t('running')) : null,
      audio && a.installed && a.enabled ? h('span.chip.good', t('active')) : null,
      !a.installed ? h('span.chip.bad', t('not installed')) : null,
    ];
    const top = [
      h('div.row.wrap.addon-head', h('b.addon-name', t(a.name)), ...status, h('span.spacer'), mainControl(a, external)),
      h('p.muted', { style: { margin: 0 } }, t(a.summary)),
    ];
    const more = [];
    if (!a.installed) {
      top.push(h('p.faint.small', { style: { margin: 0 } }, t(a.install_hint)), ...installProblems(a));
      more.push(pathSetting(a));
    } else if (audio) {
      const o = a.options || {};
      if (a.enabled) {
        top.push(h('p.faint.small', { style: { margin: 0 } },
          t('Replaces the built-in noise reduction for live audio and recordings. Recommended strength in Listen → Receiver → Scan timing and filters: 85–100% (100% = silent pauses).')));
      }
      more.push(
        setting(t('Voice bandpass filter (300–3400 Hz)'), t('Cuts sub-300 Hz carrier hum/CTCSS rumble and >3.4 kHz hiss before the neural model. Recommended for AM/NFM/SSB voice.'),
          toggle('', o.bandpass !== false, (v) => setOption(a, 'bandpass', v))),
        fold(`${a.id}-advanced`, t('Advanced'),
          h('p.faint.small', { style: { margin: '6px 0' } }, t('Found: {path}', { path: a.program })),
          pathSetting(a),
          a.managed ? uninstall(a, t('Uninstall')) : null),
      );
    } else if (external) {
      if (a.error) top.push(h('span', { style: { color: 'var(--red)' } }, a.error));
      if (a.running) more.push(h('p.faint.small', { style: { margin: 0 } }, t('Changes apply the next time it starts.')));
      if (a.id === 'wmbusmeters') {
        more.push(h('p.faint.small', { style: { margin: 0 } },
          t('Once installed, you do not need to run this separately: your saved meters are also decoded automatically inside rtl_433 whenever 868.95 MHz is selected (alongside 868.3 or 433 MHz sensors).')));
      }
      if (a.frequencies.length) more.push(setting(t('Channels (MHz)'), '', frequencyEditor(a)));
      more.push(...optionRows(a), receiverPicker(a));
      const args = h('input', { value: a.extra_args, placeholder: t('Extra options, for example -g 40'), style: { width: 'min(320px, 100%)' }, 'aria-label': t('Extra options') });
      more.push(fold(`${a.id}-advanced`, t('Advanced'),
        h('p.faint.small', { style: { margin: '6px 0' } }, t('Found: {path}', { path: a.program })),
        setting(t('Extra options'), t('Added to the command line.'),
          h('div.row.wrap', args, h('button', { onclick: () => act('/api/addons/configure', { id: a.id, extra_args: args.value }) }, t('Save')))),
        a.managed && !a.running ? uninstall(a, t('Uninstall')) : null));
    } else {
      const amateur = HAM.includes(a.id);
      const missing = a.enabled ? a.frequencies.filter((f) => !(amateur ? hamScanned(a, f) : scanned(f))) : [];
      if (missing.length) {
        top.push(h('div.notice', { role: 'status' }, icon('ban'),
          h('span', { style: { flex: '1 1 260px' } }, t('The scanner does not visit {list} MHz yet, so nothing can be decoded.', { list: missing.map(mhz).join(', ') })),
          h('button', { onclick: async () => { await addToScan(a); await loadSettings(); render(); } }, t('Add to scanned bands'))));
      }
      const blocked = a.enabled ? a.frequencies.filter((f) => blacklisted(f)) : [];
      if (blocked.length) {
        top.push(h('div.notice', { role: 'status' }, icon('ban'),
          h('span', { style: { flex: '1 1 260px' } }, t('{list} MHz is on the Blacklist, so this add-on cannot receive it.', { list: blocked.map(mhz).join(', ') })),
          h('button', { onclick: async () => { if (await unblockAddonFreqs(blocked)) { toast(t('Unblocked on the Blacklist.')); render(); } } }, t('Unblock'))));
      }
      if (a.enabled) {
        top.push(h('div.row.wrap', h('span.faint.small', t('Channels heard: {slots} · messages decoded: {events}', { slots: a.stats.slots, events: a.stats.events })),
          h('a.small', { href: '#/messages' }, t('Open Messages'))));
      }
      if (a.id === 'tetra') {
        more.push(h('p.faint.small', { style: { margin: 0 } }, t('Clear-mode only: encrypted networks and calls are detected and muted, never decrypted. You can also choose TETRA directly as the modulation of any band or Memory List channel.')),
          codecInstall(a));
      } else more.push(h('p.faint.small', { style: { margin: 0 } }, t('While scanning, a transmission on one of these channels is decoded instead of being played or recorded.')));
      if (a.experimental) more.push(h('p.faint.small', { style: { margin: 0 } }, t('Experimental, tested on few real signals so far. If channels are heard but nothing is decoded, please report it.')));
      more.push(setting(t('Channels (MHz)'), a.id === 'tetra' ? t('Optional: automatically decode these carriers as TETRA even inside an NFM band.')
        : amateur ? t('Below 30 MHz: the dial frequency of an SSB receiver. Your receiver must cover it.') : '', frequencyEditor(a)));
      if (amateur) more.push(hamOptions(a));
      more.push(receiverPicker(a));
      if (amateur && a.managed) more.push(uninstall(a, t('Uninstall (all four amateur decoders)')));
      if (a.id === 'tetra') {
        const codecInput = h('input', { value: a.codec_path || '', placeholder: t('Optional path to external ACELP speech codec helper'), style: { width: 'min(320px, 100%)' }, 'aria-label': t('External ACELP voice codec (optional)') });
        more.push(fold('tetra-advanced', t('Advanced'),
          h('p.faint.small', { style: { margin: '6px 0' } }, t('Found: {path}', { path: a.program })),
          setting(t('External ACELP voice codec (optional)'), t('FalconSDR does not ship a TETRA speech codec. Without one, control channels, SDS text and LIP GPS still decode.'),
            h('div.row.wrap', codecInput, h('button', { onclick: () => act('/api/addons/configure', { id: a.id, codec_path: codecInput.value }) }, t('Save')))),
          a.managed ? uninstall(a, t('Uninstall')) : null));
      }
    }
    more.push(h('p.faint.small', { style: { margin: 0 } }, t('Licence: {license}', { license: t(a.license) }),
      a.homepage ? [' · ', h('a', { href: a.homepage, target: '_blank', rel: 'noopener' }, t('Project page'))] : null));
    const isOpen = opened.has(a.id);
    top.push(h('button.ghost.small.addon-more', { 'aria-expanded': String(isOpen), onclick: () => { if (isOpen) { opened.delete(a.id); editingMeter = null; } else opened.add(a.id); render(); } },
      icon('chevron'), t('Settings')));
    return h('section.addon-card', { id: `addon-${a.id}`, 'data-addon-id': a.id }, ...top, isOpen ? h('div.addon-settings', ...more) : null);
  }

  // By what one wants to receive, not by how the decoder is built.
  const GROUPS = () => [
    [t('Audio processing'), ['nr_gtcrn']],
    [t('Sensors and meters'), ['rtl_433', 'wmbusmeters']],
    [t('Amateur radio'), ['aprs', 'sstv', 'cw', 'rtty', 'psk']],
    [t('Aircraft'), ['acars', 'vdl2']],
    [t('Radio networks'), ['tetra']],
  ];

  function render() {
    const listen = cfg().addons.listen_to_data;
    const several = (cfg().device.extra_devices || []).length > 0;
    const groups = GROUPS();
    const known = groups.flatMap(([, ids]) => ids);
    groups.push([t('Other'), rows.map((a) => a.id).filter((id) => !known.includes(id))]);
    box.replaceChildren(
      h('p.muted', { style: { margin: 0 } }, t('Decoders turn signals into text, readings and pictures; what they find appears in Messages. Those with a switch work while the scanner scans.'), ' ',
        several ? t('Those with a Start button take one receiver for themselves while they run; the others keep scanning.')
          : t('Those with a Start button take the receiver for themselves: the scanner pauses until you stop them.')),
      ...groups.flatMap(([title, ids]) => {
        const cards = ids.map((id) => rows.find((a) => a.id === id)).filter(Boolean).map(card);
        return cards.length ? [h('h3.addon-group', title), ...cards] : [];
      }),
      h('h3.addon-group', t('For all decoders')),
      h('section.addon-card',
        h('div.row.wrap.addon-head', h('b.addon-name', t('Hear and record data channels too')), h('span.spacer'),
          toggle(listen ? t('On') : t('Off'), listen, async (v) => { await act('/api/addons/configure', { id: 'acars', listen_to_data: v }); })),
        h('p.faint.small', { style: { margin: 0 } }, t('Normally the channels of these decoders are only decoded - their buzz is not played or recorded.'))));
    if (onRender) onRender();
  }

  load();
  timer = setInterval(load, 3000);
  return () => { dead = true; clearInterval(timer); };
}
