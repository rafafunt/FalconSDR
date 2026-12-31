// Adding, describing and editing bands - shared by Listen ("What to scan") and Schedule.
import { carrierHz, fmtChannel, fmtExact, formDialog, h, icon, mount, select, slider, t, toast, toggle, typedAs833 } from '../core.js';
import { S, cfg, patchConfig, saveChannels } from '../state.js';

export const MODULATIONS = ['AM', 'NFM', 'FM', 'WFM', 'SSB', 'DMR', 'YSF', 'TETRA'];
const DIGITAL = ['DMR', 'YSF'];
export const isDigitalMod = (m) => ['DMR', 'YSF', 'TETRA'].includes(m);
export const modLabel = (m) => (m === 'YSF' ? 'C4FM (YSF)' : m === 'FM' ? t('FM (wide)') : m === 'TETRA' ? t('TETRA (experimental)') : m);

// Digital voice is an optional add-on (Settings → Digital voice): until it is
// installed DMR/C4FM show greyed out, and picking one leads there instead.
// Same for the experimental clear-mode TETRA decoder (Add-ons).
export function modOptions() {
  const ready = S.settings.capabilities.digital;
  const tetraReady = S.settings.capabilities.tetra;
  return MODULATIONS.map((m) => {
    if (DIGITAL.includes(m) && !ready) return [m, `${modLabel(m)} · ${t('optional download')}`, offerDigital];
    if (m === 'TETRA' && !tetraReady) return [m, `${modLabel(m)} · ${t('build in Add-ons')}`, offerAddons];
    return [m, modLabel(m)];
  });
}

function offerDigital() {
  document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));  // closes the form dialog it was picked in
  location.hash = '#/addons/digital';
}

function offerAddons() {
  document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
  location.hash = '#/addons';
}
// The modulation for a frequency nobody chose one for: what is scanned there now, else what the band presets say, else
// AM for aircraft and below 30 MHz and NFM for everything else. Digital bands count as NFM (`analog`: for listening).
const covers = (b, hz) => hz >= b.start_hz && hz <= b.stop_hz;
export function defaultMod(hz) {
  const preset = S.settings.presets.find((p) => covers(p, hz) && !isDigitalMod(p.modulation));
  return preset ? preset.modulation : hz < 30e6 || (hz >= 108e6 && hz <= 137e6) ? 'AM' : 'NFM';
}
export function modulationAt(hz) {
  const bands = cfg().bands || [];
  const band = bands.find((b) => b.enabled && covers(b, hz)) || bands.find((b) => covers(b, hz));
  return band ? band.modulation : defaultMod(hz);
}
export const analog = (mod) => (isDigitalMod(mod) ? 'NFM' : mod);
export const autoModOptions = () => [['', t('Automatic (by frequency)')], ...modOptions()];

export const OVERRIDES = ['trigger_level_dbfs', 'tuning_time_ms', 'linger_time_ms', 'gain_mode', 'gain_db', 'noise_reduction_enabled', 'noise_reduction_strength', 'squelch_enabled', 'squelch_offset_db', 'antenna'];
export const hasOverrides = (b) => OVERRIDES.some((k) => b[k] !== null && b[k] !== undefined && b[k] !== '');
export const clearOverrides = (b) => OVERRIDES.forEach((k) => { b[k] = null; });

// Known SoapySDR antenna ports reported by the receiver (live or cached).
export function knownAntennas() {
  const live = (S.live && S.live.antennas && S.live.antennas.length) ? S.live.antennas : [];
  const saved = (S.settings && S.settings.antennas && S.settings.antennas.length) ? S.settings.antennas : [];
  return live.length ? live : saved;
}

const NON_SOAPY = new Set(['', 'auto', 'rtlsdr_native', 'rtl_tcp', 'spyserver', 'simulated', 'hackrf_native', 'airspy_native', 'airspyhf_native', 'hydrasdr_native', 'bladerf_native', 'plutosdr_native']);
export const supportsAntennaSwitch = (driver) => knownAntennas().length > 1 || (!!driver && !NON_SOAPY.has(driver));

// The id is made here, not by the server: a schedule entry refers to the band right away.
export function newBand(fields) {
  return { id: Math.random().toString(36).slice(2, 10), enabled: true, modulation: defaultMod(fields.start_hz || 0), weight: 0, label: '',
    trigger_level_dbfs: null, tuning_time_ms: null, linger_time_ms: null,
    gain_mode: null, gain_db: null, noise_reduction_enabled: null, noise_reduction_strength: null, antenna: null, ...fields };
}

export function bandRange(b) {
  if (b.start_hz === b.stop_hz) return `${fmtChannel(b.start_hz)} MHz · ${modLabel(b.modulation)}`;
  return `${fmtExact(b.start_hz)} – ${fmtExact(b.stop_hz)} MHz · ${(b.step_hz / 1000).toFixed(b.step_hz % 1000 ? 3 : 0)} kHz · ${modLabel(b.modulation)}${b.weight ? ` · W ${b.weight}` : ''}`;
}

export const presetBand = (p) => newBand({ start_hz: p.start_hz, stop_hz: p.stop_hz, step_hz: p.step_hz, label: t(p.label), modulation: p.modulation });

export function presetPicker(onAdd) {
  const presets = S.settings.presets;
  return select([['', t('Add a band preset…')], ...presets.map((p) => [p.id, t(p.label)])], '', (id) => {
    const p = presets.find((x) => x.id === id);
    if (p) onAdd(presetBand(p));
  });
}

export async function askCustomRange() {
  const v = await formDialog(t('Custom range'), [
    { key: 'label', label: t('Name'), value: '' },
    { key: 'start', label: t('Start (MHz)'), type: 'number', placeholder: '144' },
    { key: 'stop', label: t('Stop (MHz)'), type: 'number', placeholder: '146' },
    { key: 'step', label: t('Step (kHz)'), type: 'number', value: 12.5 },
    { key: 'mod', label: t('Modulation'), type: 'select', value: '', options: autoModOptions() },
  ], t('Add'));
  if (!v) return null;
  if (!(v.start > 0) || !(v.stop > v.start) || !(v.step > 0)) { toast(t('Enter a start, a higher stop and a step.'), 'bad'); return null; }
  return newBand({ label: v.label || t('Custom range'), start_hz: Math.round(v.start * 1e6), stop_hz: Math.round(v.stop * 1e6), step_hz: Math.round(v.step * 1e3), modulation: v.mod || defaultMod(v.start * 1e6) });
}

export async function askSingleFrequency() {
  const v = await formDialog(t('Single frequency'), [
    { key: 'freq', label: t('Frequency (MHz)'), type: 'number', placeholder: '145.500', hint: t('Watched alongside the bands.') },
    { key: 'label', label: t('Name'), value: '' },
    { key: 'mod', label: t('Modulation'), type: 'select', value: '', options: autoModOptions() },
  ], t('Add'));
  if (!v) return null;
  if (!(v.freq > 0)) { toast(t('Enter a frequency.'), 'bad'); return null; }
  const hz = carrierHz(v.freq);
  // Named as typed: the carrier of "126.805" is 126.800, and 446.00625 has five decimals.
  const ch833 = typedAs833(v.freq);
  return newBand({ label: v.label || `${ch833 ? v.freq.toFixed(3) : fmtChannel(hz)} MHz`, start_hz: hz, stop_hz: hz, step_hz: 25000, modulation: v.mod || defaultMod(hz), ch833 });
}

// Snap an airband frequency within 1.5 kHz of the 8.33 kHz raster (mirrors models.snap_airband_hz).
function snapAirbandHz(hz) {
  if (hz < 118e6 || hz > 137e6 || Math.abs(hz - 121_500_000) < 1500) return Math.round(hz);
  const block = Math.floor(hz / 25000) * 25000;
  const snapped = Math.round(block + Math.round((hz - block) / (25000 / 3)) * (25000 / 3));
  return Math.abs(snapped - hz) <= 1500 ? snapped : Math.round(hz);
}

// Save a frequency to the Memory List (shared by Recordings and Listen). Returns the saved channel or null.
export async function saveFrequencyDialog(rawHz, { modulation = '', name = '' } = {}) {
  const hz = snapAirbandHz(rawHz);
  const channels = S.settings.channels;
  const existing = channels.find((c) => c.freq_hz === hz);
  const folders = [...new Set([...cfg().channel_folders, ...channels.map((c) => c.folder).filter(Boolean)])].sort((a, b) => a.localeCompare(b));
  const v = await formDialog(t('Save {f} MHz', { f: fmtChannel(hz) }), [
    { key: 'name', label: t('Name'), value: existing ? existing.name : name, placeholder: t('e.g. City repeater') },
    { key: 'folder', label: t('Folder'), type: 'select', value: existing ? existing.folder : '', options: [['', t('(no folder)')], ...folders.map((f) => [f, f])] },
    { key: 'newFolder', label: t('New folder'), hint: t('Optional - a name typed here is used instead of the folder above.') },
  ]);
  if (!v) return null;
  const folder = v.newFolder.trim() || v.folder;
  const cleanName = v.name.trim();
  const normMod = modulation === 'USB' || modulation === 'LSB' ? 'SSB' : modulation;
  const mod = MODULATIONS.includes(normMod) ? normMod : modulationAt(hz);
  const saved = existing ? { ...existing, name: cleanName, folder } : { freq_hz: hz, modulation: mod, enabled: true, weight: 0, name: cleanName, folder };
  const next = existing ? channels.map((c) => (c === existing ? saved : c)) : [...channels, saved];
  if (!(await saveChannels(next))) return null;
  if (folder && !cfg().channel_folders.includes(folder)) patchConfig({ channel_folders: [...cfg().channel_folders, folder] });
  toast(t('Saved to the Memory List'), 'good');
  return saved;
}

// Name/range/modulation/weight plus the per-band overrides of the global settings.
export function bandEditor(b, save, rerender) {
  const single = b.start_hz === b.stop_hz;
  // An emptied field is not a zero: put the last value back (a step of 0 made the server list millions of channels).
  const num = (label, value, onchange, attrs = {}) => {
    let last = value;
    return h('label.field', label, h('input', { type: 'number', value, step: 'any', ...attrs, onchange: (e) => {
      const v = +e.target.value;
      if (e.target.value === '' || !(attrs.min === undefined ? v > 0 : v >= attrs.min)) { e.target.value = last; return; }
      last = e.target.value;
      onchange(v);
      save();
    } }));
  };
  const fields = h('div.band-edit',
    h('label.field', t('Name'), h('input', { value: b.label, onchange: (e) => { b.label = e.target.value; save(); rerender(); } })),
    single
      ? num(t('Frequency (MHz)'), fmtChannel(b.start_hz), (v) => { b.start_hz = b.stop_hz = carrierHz(v); b.ch833 = typedAs833(v); })
      : num(t('Start (MHz)'), fmtExact(b.start_hz), (v) => { b.start_hz = Math.round(v * 1e6); }),
    single ? null : num(t('Stop (MHz)'), fmtExact(b.stop_hz), (v) => { b.stop_hz = Math.round(v * 1e6); }),
    single ? null : num(t('Step (kHz)'), b.step_hz / 1000, (v) => { b.step_hz = Math.round(v * 1000); }),
    h('label.field', t('Modulation'), select(modOptions(), b.modulation, (v) => { b.modulation = v; syncAnalogOnly(); save(); })),
    num(t('Priority weight'), b.weight, (v) => { b.weight = v; }, { min: 0, max: 20, step: 0.5, title: t('0 = normal. Higher = visited more often than other weighted bands (1 vs 2 = twice as often).') }));
  // Per-band overrides: unticked = follow the global setting. Values that
  // only make sense together (on/off + strength, mode + gain) share one tile.
  const c = cfg();
  const defaults = {
    trigger_level_dbfs: c.trigger_level_dbfs, tuning_time_ms: c.timing.tuning_time_ms, linger_time_ms: c.timing.linger_time_ms,
    gain_mode: c.device.gain_mode, gain_db: c.device.gain_db,
    noise_reduction_enabled: c.noise_reduction.enabled, noise_reduction_strength: c.noise_reduction.strength,
    squelch_enabled: c.squelch_enabled, squelch_offset_db: c.squelch_offset_db,
    antenna: c.device.antenna || knownAntennas()[0] || '',
  };
  const ov = (keys, label, makeInput, globalValue) => {
    const own = () => keys.some((k) => b[k] !== null && b[k] !== undefined);
    const holder = h('div.col', { style: { gap: '8px' } });
    const draw = () => mount(holder, own() ? makeInput(draw) : h('span.faint.small', t('Global: {v}', { v: globalValue })));
    draw();
    return h('div.override',
      h('label.switch', h('input', {
        type: 'checkbox', checked: own(), title: t('Own value for this band'),
        onchange: (e) => { keys.forEach((k) => { b[k] = e.target.checked ? defaults[k] : null; }); save(); draw(); },
      }), h('span.label', label)),
      holder);
  };
  const rangeInput = (key, min, max, step, fmt, scale = 1) => slider({ name: '', min, max, step, value: (b[key] ?? defaults[key]) * scale, format: fmt, oninput: (v) => { b[key] = v / scale; save(); } });
  const gainModes = [['manual', t('Manual')], ['auto', t('Auto (hardware)')], ['sw_auto', t('Auto (software)')]];
  const sqTile = ov(['squelch_enabled', 'squelch_offset_db'], t('Squelch'), (redraw) => {
      const on = b.squelch_enabled ?? defaults.squelch_enabled;
      const offset = rangeInput('squelch_offset_db', -40, 0, 1, (v) => `${v} dB`);
      offset.input.disabled = !on;
      return [toggle(t('On'), on, (v) => { b.squelch_enabled = v; save(); redraw(); }), offset];
    }, c.squelch_enabled ? `${t('On')}, ${c.squelch_offset_db} dB` : t('Off'));
  const nrTile = ov(['noise_reduction_enabled', 'noise_reduction_strength'], t('Noise reduction'), (redraw) => {
      const on = b.noise_reduction_enabled ?? defaults.noise_reduction_enabled;
      const strength = rangeInput('noise_reduction_strength', 0, 100, 1, (v) => `${v}%`, 100);
      strength.input.disabled = !on;
      return [toggle(t('On'), on, (v) => { b.noise_reduction_enabled = v; save(); redraw(); }), strength];
    }, c.noise_reduction.enabled ? `${t('On')}, ${Math.round(c.noise_reduction.strength * 100)}%` : t('Off'));
  const syncAnalogOnly = () => {
    const hide = isDigitalMod(b.modulation);
    sqTile.classList.toggle('hidden', hide);
    nrTile.classList.toggle('hidden', hide);
  };
  syncAnalogOnly();
  const overrides = h('div.overrides',
    ov(['trigger_level_dbfs'], t('Trigger level'), () => rangeInput('trigger_level_dbfs', -90, 0, 1, (v) => `${v} dBFS`), `${c.trigger_level_dbfs} dBFS`),
    sqTile,
    ov(['tuning_time_ms'], t('Tuning time'), () => rangeInput('tuning_time_ms', 0, 1000, 10, (v) => `${v} ms`), `${c.timing.tuning_time_ms} ms`),
    ov(['linger_time_ms'], t('Hold after a transmission'), () => rangeInput('linger_time_ms', 0, 30000, 100, (v) => `${(v / 1000).toFixed(1)} s`), `${(c.timing.linger_time_ms / 1000).toFixed(1)} s`),
    ov(['gain_mode', 'gain_db'], t('Gain'), (redraw) => [
      select(gainModes, b.gain_mode ?? defaults.gain_mode, (v) => { b.gain_mode = v; save(); redraw(); }),
      (b.gain_mode ?? defaults.gain_mode) === 'auto' ? null : rangeInput('gain_db', 0, 50, 0.1, (v) => `${(+v).toFixed(1)} dB`),
    ], `${gainModes.find(([k]) => k === c.device.gain_mode)?.[1] ?? c.device.gain_mode}, ${c.device.gain_db} dB`),
    nrTile,
    (supportsAntennaSwitch(c.device.driver) || b.antenna) ? ov(['antenna'], t('Antenna input'), () => {
      const ants = knownAntennas();
      if (ants.length) {
        const opts = [...new Set([...ants, b.antenna].filter(Boolean))].map((a) => [a, a]);
        return select(opts, b.antenna ?? ants[0], (v) => { b.antenna = v || null; save(); });
      }
      return h('input', { value: b.antenna || '', placeholder: t('e.g. Antenna A, Antenna B, Hi-Z'), onchange: (e) => { b.antenna = e.target.value.trim() || null; save(); } });
    }, c.device.antenna || t('Driver default')) : null);
  return h('div.col', fields,
    h('div.row.wrap', h('h3', t('Own settings for this band')), h('span.spacer'),
      hasOverrides(b) ? h('button.ghost.small', { onclick: () => { clearOverrides(b); save(); rerender(); } }, icon('refresh'), t('Restore general settings')) : null),
    overrides);
}
