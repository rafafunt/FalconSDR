// FalconSDR online demo: a virtual receiver living in this service worker.
// It answers the unchanged web UI's /api/* calls the way falconsdr/web/server.py
// does - scanner state machine, spectrum, live audio stream, recordings
// library, statistics - from synthetic transmissions (demo/audio.py).
// State stays in this browser (Cache Storage), nothing is sent anywhere.

const RATE = 12500;
const STATE_KEY = '/demo/state.json';
const STATE_VERSION = 7;  // bump when saved state stops matching the code (clip ids, defaults)
// Virtual receivers; picking one sets its capture width (demo.js).
const DEVICES = [
  { driver: 'demo-rtl', label: 'Demo RTL-SDR (simulated, 2.4 MHz)', rate: 2.4e6, gain: [0, 49.6] },
  { driver: 'demo-wide', label: 'Demo wideband SDR (simulated, 10 MHz)', rate: 10e6, gain: [0, 59] },
  // The app's network receivers: the address field is real UI, nothing is contacted - they scan like the first one.
  { driver: 'rtl_tcp', label: 'Network receiver (rtl_tcp)', rate: 2.4e6, gain: [0, 49.6] },
  { driver: 'spyserver', label: 'Network receiver (SpyServer, experimental)', rate: 2.5e6, gain: [0, 21] },
];
const KEEPALIVE_S = 5;

const DEMO_TEXT = {
  pl: {
    'Demo RTL-SDR (simulated, 2.4 MHz)': 'Demo RTL-SDR (symulowany, 2,4 MHz)',
    'Demo wideband SDR (simulated, 10 MHz)': 'Demo SDR szerokopasmowy (symulowany, 10 MHz)',
    'Not available in the online demo - download FalconSDR to use it.': 'Niedostępne w demo online - pobierz FalconSDR, żeby z tego skorzystać.',
  },
};

// Fictional stations (demo/audio.py). level = dBFS at the default gain.
const SOURCES = [
  { f: 118100000, conv: 'tower', level: -17, gap: [5, 12] },
  { f: 125350000, conv: 'approach', level: -24, gap: [8, 20] },
  { f: 132850000, conv: 'radar', level: -37, gap: [8, 18] },
  { f: 446031250, conv: 'pmr3', level: -21, gap: [12, 30] },
  { f: 446081250, conv: 'pmr7', level: -28, gap: [15, 35] },
  { f: 145500000, conv: 'ham', level: -22, gap: [15, 35] },
  { f: 138775000, conv: 'milvhf', level: -26, gap: [15, 35] },
  { f: 251150000, conv: 'miluhf', level: -23, gap: [12, 30] },
  { f: 156800000, conv: 'marine16', level: -20, gap: [25, 50] },
  { f: 156625000, conv: 'marine72', level: -22, after: 'marine16' },  // they move to 72 when told so on 16
  { f: 438725000, conv: 'rpt', level: -24, gap: [15, 35] },
  { f: 99900000, loop: 'music', level: -12 },
  { f: 103700000, loop: 'talk', level: -16 },
  { f: 124800000, birdie: true, level: -27 },
  { f: 144000000, birdie: true, level: -25 },
];

let FX = null;      // fixtures.json (built from the real app by demo/build.py)
let CLIPS = null;   // audio/clips.json
const pcm = {};     // clip id -> Int16Array
let st = null;      // persisted state
let uiLang = 'en';
const log = [];
let logId = 0;

// One tuner per dongle (config.device + device.extra_devices), like the app's
// one ScannerEngine per dongle: each scans every n-th window. Slots are shared,
// so a transmission is recorded once; the speaker follows sim.primary.
const sim = {
  running: false, windows: [], tuners: [],
  slots: new Map(), primary: null, firstStart: null, solo: null, manual: null, rawIq: false, schedSig: '', schedAt: 0,
  capLogged: new Map(),
};
const newTuner = (k) => ({ k, windows: [], win: -1, winUntil: 0, lastVisit: new Map(), cycle: null, hold: false, ignored: new Set(), on: new Set(), state: 'SCANNING' });
const STATE_RANK = ['SIGNAL_DETECTED', 'LINGER', 'SCANNING'];
const sdrPrefix = (T) => (sim.tuners.length > 1 ? `SDR ${T.k + 1}: ` : '');
// The dongle whose status, spectrum, Skip and Hold the UI means: the one being heard.
const shownTuner = () => (sim.slots.get(sim.primary) || {}).tuner || sim.tuners[0];
const listeners = new Set();
let audioT = 0, keepaliveT = 0;

// ------------------------------------------------------------------ utils
const json = (data, status = 200, headers = {}) => new Response(JSON.stringify(data), { status, headers: { 'Content-Type': 'application/json', 'Cache-Control': 'no-store', ...headers } });
const fail = (status, error) => json({ error }, status);
const nowS = () => performance.now() / 1000;
const rand = (a, b) => a + Math.random() * (b - a);
const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
const clone = (o) => JSON.parse(JSON.stringify(o));
const pad = (n) => String(n).padStart(2, '0');

function currentLang() {
  const l = st && st.config.language;
  return l && l !== 'auto' ? l : uiLang;
}
// Same catalog as the app; Python-style {name} / {name:.4f} placeholders.
function tr(text, vals = {}) {
  const lang = currentLang();
  const s = (FX.i18n[lang] || {})[text] || (DEMO_TEXT[lang] || {})[text] || text;
  return s.replace(/\{(\w+)(?::\.(\d)f)?\}/g, (m, k, d) => (k in vals ? (d ? Number(vals[k]).toFixed(+d) : String(vals[k])) : m));
}

function addLog(text) {
  if (log.length && log[log.length - 1].text === text) return;
  log.push({ id: ++logId, time: Date.now() / 1000, text });
  if (log.length > 100) log.shift();
}

let saveTimer = null;
async function saveNow() {
  clearTimeout(saveTimer);
  saveTimer = null;
  if (!st) return;
  st.running = sim.running;
  try {
    const cache = await caches.open('falconsdr-demo');
    await cache.put(STATE_KEY, new Response(JSON.stringify(st), { headers: { 'Content-Type': 'application/json' } }));
  } catch { /* no Cache Storage (some in-app browsers): the demo just starts fresh next time */ }
}
function save() {
  clearTimeout(saveTimer);
  saveTimer = setTimeout(() => { saveNow(); }, 400);
}

// ------------------------------------------------------------------ init
let ready = null;
function init() {
  ready ||= (async () => {
    [FX, CLIPS] = await Promise.all(['/demo/fixtures.json', '/demo/audio/clips.json'].map((u) => fetch(u, { cache: 'no-cache' }).then((r) => {
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      return r.json();
    })));
    st = null;
    try {
      const saved = await (await caches.open('falconsdr-demo')).match(STATE_KEY);
      if (saved) st = await saved.json();
    } catch { st = null; /* corrupt or unavailable Cache Storage */ }
    if (!st || st.version !== `${FX.version}/${STATE_VERSION}`) st = freshState();
    addLog(tr('Ready.'));
    axSeed();
    setInterval(tick, 50);
    if (st.running) startScanner();
  })().catch((e) => { ready = null; throw e; });
  return ready;
}

// Fetched when first needed (a source loads its next line ahead), not all upfront.
const loading = {};
function loadClip(id) {
  return (loading[id] ||= fetch(`/demo/audio/${id}.pcm`).then((r) => r.arrayBuffer()).then((b) => (pcm[id] = new Int16Array(b)))
    .catch((e) => { delete loading[id]; throw e; }));
}

const preset = (id) => FX.presets.find((p) => p.id === id);
const bandFrom = (id, enabled) => {
  const p = preset(id);
  return {
    id: Math.random().toString(36).slice(2, 10), start_hz: p.start_hz, stop_hz: p.stop_hz, step_hz: p.step_hz, label: tr(p.label),
    enabled, modulation: p.modulation, weight: 0, trigger_level_dbfs: null, tuning_time_ms: null, linger_time_ms: null,
    gain_mode: null, gain_db: null, noise_reduction_enabled: null, noise_reduction_strength: null, squelch_enabled: null, squelch_offset_db: null,
  };
};

function defaultConfig() {
  const c = clone(FX.config);
  delete c.access_token;
  c.device.driver = DEVICES[0].driver;
  c.device.sample_rate_hz = DEVICES[0].rate;
  c.recording.output_dir = '/home/demo/FalconSDR/recordings';
  c.bands = [bandFrom('civil_air', true), bandFrom('pmr446', true), bandFrom('ham_2m', true), bandFrom('fm_broadcast', false)];
  c.workers = {};
  // Nothing real can be heard or recorded here - the app shows its legal notices once it's installed.
  const langs = FX.languages.map((l) => l.code);
  c.legal_disclaimer = { launch_seen_languages: langs, recording_seen_languages: langs };
  c.squelch_enabled = true;
  c.squelch_offset_db = -3;
  // The question would stack on the demo's welcome dialog, and there is nothing to update here: Settings -> Updates says so.
  c.updates = { check: true };
  // Pre-seed a demo home location matching the simulated APRS/ACARS region so distance/bearing chips work out of the box.
  c.location = { home_lat: 49.85, home_lon: 21.95 };
  // Enable ACARS and APRS by default so Listen's compact live Decoded messages card works immediately.
  c.addons.enabled = ['acars', 'aprs'];
  // Pre-seed one fictional home water meter so wM-Bus meters works out of the box in the demo.
  c.addons.options = {
    ...(c.addons.options || {}),
    nr_gtcrn: { bandpass: true },
    rtl_433: { band: '433', bands: ['433', '868', 'wmbus'], custom_mhz: '', hop_s: 30, gain: '', ppm: 0, units: 'native', sample_rate: '', remotes: false, extra_decoders: [] },
    wmbusmeters: { meters: [{ name: 'Home water meter', id: '01133593', driver: 'auto', key: '' }], gain: '', ppm: 0 },
  };
  return c;
}

// Off by default: an enabled channel is scanned even with every band switched off.
const channel = (mhz, name, modulation, enabled = false) => ({ freq_hz: Math.round(mhz * 1e6), name, modulation, enabled, folder: '', weight: 0, ch833: false });

function freshState() {
  const s = {
    version: `${FX.version}/${STATE_VERSION}`,
    config: defaultConfig(),
    channels: [
      channel(121.5, 'Guard', 'AM'), channel(118.1, 'Falcon Tower', 'AM'), channel(125.35, 'Falcon Approach', 'AM'),
      channel(132.85, 'Falcon Radar', 'AM'), channel(446.03125, 'PMR 3', 'NFM'), channel(145.5, '2 m calling', 'NFM'),
      channel(99.9, 'Radio Demo FM', 'WFM'), channel(103.7, 'Falcon FM', 'WFM'),
      channel(138.775, 'Range Control', 'AM'), channel(251.15, 'Falcon Ops', 'AM'),
      channel(156.8, 'Marine 16', 'FM'), channel(156.625, 'Marine 72', 'FM'), channel(438.725, 'SR0DEMO repeater', 'NFM'),
    ],
    blacklist: [],
    presets: clone(FX.presets),
    worker: { transcribe: true, mirror: false, mirror_dir: '' },
    library: [],
    running: false,
  };
  seedLibrary(s);
  return s;
}

// A week of past traffic so Recordings and Statistics have something to show.
function seedLibrary(s) {
  const weights = [['tower', 5], ['approach', 4], ['radar', 1], ['pmr3', 2], ['pmr7', 1], ['ham', 1], ['milvhf', 1], ['miluhf', 1], ['marine16', 1], ['marine72', 1], ['rpt', 1], ['music', 1], ['talk', 1]];
  const total = weights.reduce((a, [, w]) => a + w, 0);
  const now = Date.now();
  for (let d = 6; d >= 0; d--) {
    for (let k = 0, n = 4 + Math.floor(Math.random() * 5); k < n; k++) {
      let r = Math.random() * total, conv = 'tower';
      for (const [c, w] of weights) { if ((r -= w) < 0) { conv = c; break; } }
      const src = SOURCES.find((x) => x.conv === conv || x.loop === conv);
      const day = new Date(now - d * 86400e3);
      day.setHours(Math.floor(rand(6, 22)), Math.floor(rand(0, 60)), Math.floor(rand(0, 60)), 0);
      if (day.getTime() > now - 120e3) continue;
      const lines = src.loop ? [] : convLines(conv);
      const from = Math.floor(Math.random() * Math.max(1, lines.length - 1));
      const parts = lines.slice(from, from + 2 + Math.floor(Math.random() * 2));
      const e = makeEntry(src, src.f, day.getTime(), parts, src.loop ? rand(8, 25) : 0, rand(-4, 3));
      if (Math.random() < 0.12) e.favorite = true;
      if (Math.random() < 0.12) e.note = ['Clear copy', 'Weak signal near edge', 'Routine traffic', 'Check callsign'][Math.floor(Math.random() * 4)];
      if (!src.loop && Math.random() < 0.85) e.transcript = transcriptFor(e);
      else if (src.loop && Math.random() < 0.4) e.transcript = transcriptFor(e);
      s.library.push(e);
    }
  }
  // Seed a couple of low-quality / noise-only captures so "Noise/data" and "Worst quality" filters return realistic items.
  const birdieSrc = SOURCES.find((x) => x.birdie);
  if (birdieSrc) {
    for (let k = 0; k < 3; k++) {
      const e = makeEntry(birdieSrc, birdieSrc.f, now - (k + 2) * 3600e3, [], rand(1.4, 3.2), -14);
      e.quality = Math.round(rand(4, 14) * 10) / 10;
      e.speech = 0.05;
      e.note = k === 0 ? 'Carrier / interference' : '';
      s.library.push(e);
    }
  }
}

// PMR and ham chatter in the UI language when there is a version in it; airband is English only.
function convLines(conv) {
  const ids = Object.keys(CLIPS.clips).filter((id) => CLIPS.clips[id].conv === conv);
  const lang = [currentLang(), 'en'].find((l) => ids.some((id) => CLIPS.clips[id].lang === l));
  return lang ? ids.filter((id) => CLIPS.clips[id].lang === lang) : ids;
}

// ------------------------------------------------------------------ sources
const sourceState = new Map();  // source -> {line, playing: {clip, t0, len}, nextAt}
function srcState(src) {
  let s = sourceState.get(src);
  if (!s) sourceState.set(src, (s = { line: 0, playing: null, nextAt: src.after ? Infinity : nowS() + rand(1, 8) }));
  return s;
}

function advanceSources(t) {
  for (const src of SOURCES) {
    if (!src.conv) continue;
    const s = srcState(src);
    if (s.playing && t >= s.playing.t0 + s.playing.len) {
      s.playing = null;
      const lines = convLines(src.conv);
      s.line++;
      if (s.line < lines.length) s.nextAt = t + rand(0.7, 1.6);
      else {
        s.line = 0;
        s.nextAt = src.after ? Infinity : t + rand(...src.gap);
        for (const next of SOURCES) if (next.after === src.conv) srcState(next).nextAt = t + rand(2, 4);
      }
    }
    if (!s.playing) loadClip(convLines(src.conv)[s.line] || convLines(src.conv)[0]).catch(() => {});
    if (!s.playing && t >= s.nextAt) {
      const lines = convLines(src.conv);
      if (s.line >= lines.length) s.line = 0;  // the language switched to a shorter version
      const clip = lines[s.line];
      s.playing = { clip, t0: t, len: CLIPS.clips[clip].samples / RATE };
      for (const slot of sim.slots.values()) if (slot.src === src) addPart(slot, s.playing);
      if (sim.manual && sim.primary && sim.slots.get(sim.primary)?.src === src) { addPart(sim.manual, s.playing); sim.manual.firstF ||= sim.primary; }
    }
  }
}

function addPart(target, playing) {
  const key = `${playing.clip}@${playing.t0}`;
  if (target.keys.has(key)) return;
  target.keys.add(key);
  target.parts.push(playing.clip);
}

// Birdies show up only a minute after the first Start, so a newcomer hears real traffic first.
const BIRDIE_DELAY_S = 60;
const onAir = (src) => !!(src.loop || (src.birdie ? sim.firstStart !== null && nowS() - sim.firstStart >= BIRDIE_DELAY_S : srcState(src).playing));
const loopClip = (src) => convLines(src.loop)[0];

// ------------------------------------------------------------------ schedule (falconsdr/schedule.py)
const minutes = (hhmm) => { const [h, m] = hhmm.split(':').map(Number); return h * 60 + m; };
function isActive(e, d) {
  if (e.enabled === false) return false;
  const start = minutes(e.start), end = minutes(e.end), t = d.getHours() * 60 + d.getMinutes(), day = (d.getDay() + 6) % 7;
  if (start === end) return e.days.includes(day);
  if (start < end) return e.days.includes(day) && start <= t && t < end;
  return (t >= start && e.days.includes(day)) || (t < end && e.days.includes((day + 6) % 7));
}
const activeIndices = (c) => c.schedule.entries.map((e, i) => (isActive(e, new Date()) ? i : -1)).filter((i) => i >= 0);
function scanSelection(c) {
  const entries = c.schedule.enabled ? activeIndices(c).map((i) => c.schedule.entries[i]) : [];
  if (!entries.length && (!c.schedule.enabled || c.schedule.outside === 'normal')) return [c.bands.filter((b) => b.enabled), c.memory_list_enabled];
  const ids = new Set(entries.flatMap((e) => e.band_ids));
  return [c.bands.filter((b) => ids.has(b.id)), entries.some((e) => e.memory_list)];
}

function scheduleCheck(t) {
  if (t - sim.schedAt < 5) return;
  sim.schedAt = t;
  const c = st.config;
  const sig = c.schedule.enabled ? `${c.schedule.outside}|${activeIndices(c)}` : '';
  if (sig === sim.schedSig) return;
  sim.schedSig = sig;
  if (!sim.running) return;
  if (c.schedule.enabled) {
    const names = activeIndices(c).map((i) => { const e = c.schedule.entries[i]; return e.name || `${e.start}–${e.end}`; });
    addLog(names.length ? tr('Schedule: now {names}.', { names: names.join(', ') })
      : c.schedule.outside === 'normal' ? tr('Schedule: outside the time ranges - scanning as usual.') : tr('Schedule: nothing planned right now - scanning paused.'));
  }
  rebuild(false);
}

// ------------------------------------------------------------------ scanner
const blacklisted = (f) => st.blacklist.some((b) => b.enabled !== false && Math.abs(b.freq_hz - f) <= b.margin_hz);
const opt = (band, key, global) => (band && band[key] !== null && band[key] !== undefined ? band[key] : global);

function scanList() {
  const c = st.config;
  let [bands, ml] = scanSelection(c);
  if (sim.solo !== null) { bands = c.bands[sim.solo] ? [c.bands[sim.solo]] : []; ml = false; }
  const out = [];
  for (const b of bands) {
    if (b.start_hz === b.stop_hz) out.push({ f: b.start_hz, half: 6250, band: b });
    else for (let f = b.start_hz; f <= b.stop_hz; f += b.step_hz || 25000) out.push({ f, half: (b.step_hz || 25000) / 2, band: b });
  }
  if (ml) for (const ch of st.channels) if (ch.enabled) out.push({ f: ch.freq_hz, half: c.memory_channel_bandwidth_hz / 2, band: null });
  // A Memory List channel inside a scanned band is the same channel.
  return out.filter((x) => !blacklisted(x.f)).sort((a, b) => a.f - b.f).filter((x, i, a) => !i || x.f - a[i - 1].f > 1000);
}

// ------------------------------------------------------------------ antenna range (falconsdr/antenna_range.py)
const OPEN_END = 2 ** 40;
const rangeOf = (d) => {
  const lo = Math.max(0, +d.range_start_hz || 0), hi = +d.range_stop_hz > 0 ? +d.range_stop_hz : OPEN_END;
  return hi < lo ? [hi, lo] : [lo, hi];
};
const deviceRanges = () => [st.config.device, ...(st.config.device.extra_devices || [])].map(rangeOf);
const isLimited = (rs) => rs.some(([lo, hi]) => lo > 0 || hi < OPEN_END);

// What the user wants scanned that no dongle's range reaches (only when every dongle has a range).
function uncovered() {
  const rs = deviceRanges();
  if (!isLimited(rs) || rs.some(([lo, hi]) => lo === 0 && hi === OPEN_END)) return [];
  const merged = [];
  for (const [lo, hi] of [...rs].sort((x, y) => x[0] - y[0])) {
    const last = merged[merged.length - 1];
    if (last && lo <= last[1]) last[1] = Math.max(last[1], hi); else merged.push([lo, hi]);
  }
  const gaps = (start, stop) => {
    const out = [];
    let at = start;
    for (const [lo, hi] of merged) {
      if (hi < at) continue;
      if (lo > stop) break;
      if (lo > at) out.push([at, lo - 1]);
      at = Math.max(at, hi + 1);
    }
    if (at <= stop) out.push([at, stop]);
    return out;
  };
  const [bands, ml] = scanSelection(st.config);
  const items = [];
  for (const b of bands) {
    const [start, stop] = [b.start_hz, b.stop_hz].sort((x, y) => x - y), missing = gaps(start, stop);
    if (missing.length) items.push({ kind: 'band', label: b.label, start_hz: start, stop_hz: stop, gaps: missing });
  }
  if (ml) {
    const outside = st.channels.filter((c) => c.enabled && !merged.some(([lo, hi]) => lo <= c.freq_hz && c.freq_hz <= hi)).map((c) => c.freq_hz).sort((x, y) => x - y);
    if (outside.length) items.push({ kind: 'channels', count: outside.length, examples: outside.slice(0, 3) });
  }
  return items;
}

function makeWindow(chans) {
  const w = { lo: chans[0].f, hi: chans[chans.length - 1].f, chans, matches: [] };
  w.center = (w.lo + w.hi) / 2;
  w.band = chans[0].band;
  for (const src of SOURCES) {
    const ch = chans.find((x) => Math.abs(x.f - src.f) <= x.half);
    if (ch) w.matches.push({ src, ch });
  }
  return w;
}

function rebuild(logIt = true) {
  const chans = scanList();
  const width = st.config.device.sample_rate_hz, usable = width * 0.9;
  const groups = [];
  for (const ch of chans) {
    const g = groups[groups.length - 1];
    if (g && ch.f - g[0].f <= usable) g.push(ch); else groups.push([ch]);
  }
  const n = 1 + (st.config.device.extra_devices || []).length;
  const ranges = deviceRanges();
  const limited = isLimited(ranges);
  const share = Array.from({ length: n }, () => []);  // each dongle's groups of channels
  if (limited) {
    // Like split_by_range: a channel goes to one dongle whose range holds it (taking turns, window by
    // window, if several do), to none otherwise; a half-owned window keeps just its channels.
    const turn = new Map();
    for (const g of groups) {
      const by = new Map();
      for (const ch of g) {
        const who = ranges.map((r, k) => (r[0] <= ch.f && ch.f <= r[1] ? k : -1)).filter((k) => k >= 0);
        if (!who.length) continue;
        const key = who.join();
        if (!by.has(key)) by.set(key, { who, chans: [] });
        by.get(key).chans.push(ch);
      }
      for (const [key, { who, chans: cs }] of by) {
        const k = turn.get(key) || 0;
        turn.set(key, k + 1);
        share[who[k % who.length]].push(cs);
      }
    }
  } else groups.forEach((g, i) => share[i % n].push(g));  // every n-th window, like the app
  closeAllSlots();
  sim.tuners = share.map((gs, k) => {
    const T = newTuner(k);
    T.windows = gs.map(makeWindow);
    return T;
  });
  sim.windows = sim.tuners.flatMap((T) => T.windows);
  if (logIt || sim.running) {
    for (const T of sim.tuners) {
      addLog(sdrPrefix(T) + tr('Wideband scanning: {channels} channels in {windows} capture window(s) ({mhz:.2f} MHz each){extra}.', { channels: chans.length, windows: T.windows.length, mhz: width / 1e6, extra: '' }));
      const [low, high] = ranges[T.k];
      if (limited && !T.windows.length && (low > 0 || high < OPEN_END)) {
        addLog(sdrPrefix(T) + tr('Nothing for this receiver to scan inside its antenna range ({low}-{high} MHz).', { low: +(low / 1e6).toPrecision(6), high: high >= OPEN_END ? '...' : +(high / 1e6).toPrecision(6) }));
      }
    }
  }
}

function level(src, ch) {
  const c = st.config, band = ch.band;
  const mode = opt(band, 'gain_mode', c.device.gain_mode);
  const gain = opt(band, 'gain_db', c.device.gain_db);
  const off = mode === 'manual' ? (gain - 30) * 0.8 : mode === 'auto' ? 3 : 0;
  return src.level + off + Math.sin(nowS() * 1.7 + src.f % 97) * 1.2;
}
const trigger = (ch) => opt(ch.band, 'trigger_level_dbfs', st.config.trigger_level_dbfs);

function actives(T, w) {
  return w.matches.filter(({ src, ch }) => !T.ignored.has(ch.f) && onAir(src) && level(src, ch) >= trigger(ch));
}

function nextWindow(T, t) {
  T.ignored.clear();
  if (!T.windows.length) { T.win = -1; return; }
  T.win = (T.win + 1) % T.windows.length;
  const last = T.lastVisit.get(T.win);
  T.cycle = last ? t - last : null;
  T.lastVisit.set(T.win, t);
  const w = T.windows[T.win];
  T.winUntil = t + (opt(w.band, 'tuning_time_ms', st.config.timing.tuning_time_ms) + st.config.timing.scanning_dwell_ms) / 1000;
  T.state = 'SCANNING';
}

function openSlot(m, t, T) {
  const c = st.config;
  const recording = c.recording.enabled && (c.recording.max_concurrent_recordings === 0 || [...sim.slots.values()].filter((s) => s.rec).length < c.recording.max_concurrent_recordings);
  if (c.recording.enabled && !recording && Date.now() - (sim.capLogged.get(m.ch.f) || 0) > 30e3) {
    sim.capLogged.set(m.ch.f, Date.now());
    addLog(tr('Limit of {n} simultaneous recordings reached - {freq:.4f} MHz not recorded', { n: c.recording.max_concurrent_recordings, freq: m.ch.f / 1e6 }));
  }
  const slot = { tuner: T, f: m.ch.f, src: m.src, ch: m.ch, rec: recording, start: Date.now(), startT: t, lastOn: t, parts: [], keys: new Set(), lvl: level(m.src, m.ch) };
  const p = m.src.conv && srcState(m.src).playing;
  if (p) addPart(slot, p);
  sim.slots.set(slot.f, slot);
  return slot;
}

function closeSlot(slot) {
  sim.slots.delete(slot.f);
  if (sim.primary === slot.f) sim.primary = null;
  if (!slot.rec) return;
  const dur = (Date.now() - slot.start) / 1000;
  if (slot.src.conv && !slot.parts.length) return;
  if (dur < 0.5) return;
  const e = makeEntry(slot.src, slot.src.f, slot.start, slot.parts, Math.min(dur, slot.src.loop ? 60 : 20), slot.lvl - slot.src.level);
  if (slot.src.loop) e.offset = Math.floor((slot.startT * RATE) % CLIPS.clips[e.loopClip].samples);
  st.library.push(e);
  queueTranscript(e);
  axRecorded(e);
  save();
}

function closeAllSlots() { [...sim.slots.values()].forEach(closeSlot); }

function stepTuner(T, t) {
  T.on = new Set();
  if (!T.windows.length) { T.state = 'SCANNING'; return; }  // more dongles than windows: this one idles
  if (T.win < 0) nextWindow(T, t);
  const w = T.windows[T.win];
  const mine = () => [...sim.slots.values()].filter((s) => s.tuner === T);
  const found = actives(T, w).filter((m) => !sim.slots.has(m.ch.f));  // never a second dongle on the same transmission
  if (!mine().length) {
    if (t < T.winUntil) return;
    if (!found.length) { if (!T.hold) nextWindow(T, t); return; }
  }
  found.forEach((m) => openSlot(m, t, T));
  T.on = new Set(actives(T, w).map((m) => m.ch.f));
  for (const slot of mine()) {
    if (T.on.has(slot.f)) { slot.lastOn = t; slot.lvl = level(slot.src, slot.ch); }
    else if (t - slot.lastOn > opt(slot.ch.band, 'linger_time_ms', st.config.timing.linger_time_ms) / 1000) closeSlot(slot);
  }
  if (!mine().length) { if (T.hold) T.state = 'SCANNING'; else nextWindow(T, t); return; }
  T.state = mine().some((s) => T.on.has(s.f)) ? 'SIGNAL_DETECTED' : 'LINGER';
}

function step(t) {
  for (const T of sim.tuners) stepTuner(T, t);
  // The speaker keeps its transmission while it lasts, then goes to whatever is on air - on any dongle.
  const slots = [...sim.slots.values()];
  if (!slots.length) return;
  const onAirNow = (s) => s.tuner.on.has(s.f);
  const cur = sim.slots.get(sim.primary);
  if (!cur || (!onAirNow(cur) && slots.some(onAirNow))) {
    const best = slots.sort((a, b) => (onAirNow(b) - onAirNow(a)) || (b.lvl - a.lvl))[0];
    sim.primary = best.f;
    const p = best.src.conv && srcState(best.src).playing;
    if (sim.manual && p) { addPart(sim.manual, p); sim.manual.firstF ||= best.f; }
  }
}

function simState() {
  if (!sim.running) return 'IDLE';
  return sim.tuners.map((T) => T.state).sort((a, b) => STATE_RANK.indexOf(a) - STATE_RANK.indexOf(b))[0] || 'SCANNING';
}

function startScanner() {
  if (sim.running) return;
  if (ax.running) throw new Error(tr('An add-on is using the receiver - stop it first.'));
  if (probeState().running) throw new Error(tr('The receiver test is still running - wait for it to finish.'));
  sim.running = true;
  sim.runSince = nowS();       // Settings -> Receiver health counts from here
  sim.firstStart ??= nowS();
  rebuild(true);
  const devs = [st.config.device, ...(st.config.device.extra_devices || [])];
  sim.tuners.forEach((T) => {
    if (devs[T.k] && devs[T.k].bias_tee) addLog(sdrPrefix(T) + tr('Bias-T is on: the dongle powers its antenna input (until scanning stops).'));
  });
  save();
}

function stopScanner() {
  closeAllSlots();
  if (sim.manual) stopManual();
  sim.running = false;
  sim.tuners.forEach((T) => { T.win = -1; T.hold = false; });
  sim.rawIq = false;
  save();
}

// Skip acts on the channel being listened to; other transmissions in the window
// carry on. A skipped channel is ignored until the scanner leaves the window.
function skip(lockout) {
  if (!sim.running) throw new Error(tr('Scanner is not running'));
  const slot = sim.slots.get(sim.primary);
  const T = slot ? slot.tuner : sim.tuners[0];
  if (!T) return;
  T.hold = false;  // Skip means "leave", as in the app
  if (!slot) { nextWindow(T, nowS()); return; }
  closeSlot(slot);
  T.ignored.add(slot.f);
  if (lockout) {
    const today = new Date();
    const stamp = `${today.getFullYear()}-${pad(today.getMonth() + 1)}-${pad(today.getDate())}`;
    const idx = st.blacklist.findIndex((b) => b.freq_hz === slot.f);
    if (idx >= 0) {
      const prev = st.blacklist[idx];
      st.blacklist = [
        ...st.blacklist.slice(0, idx),
        { ...prev, enabled: true, margin_hz: Math.max(prev.margin_hz, st.config.default_blacklist_margin_hz), date_added: stamp },
        ...st.blacklist.slice(idx + 1),
      ];
    } else {
      st.blacklist = [...st.blacklist, { freq_hz: slot.f, margin_hz: st.config.default_blacklist_margin_hz, label: 'Auto-lockout (SKIP)', date_added: stamp, enabled: true, folder: '' }];
    }
    for (const w of sim.windows) w.matches = w.matches.filter((m) => !blacklisted(m.ch.f));
    save();
  }
  if (sim.slots.size) sim.primary = [...sim.slots.values()].sort((a, b) => b.lvl - a.lvl)[0].f;
  if (![...sim.slots.values()].some((s) => s.tuner === T)) nextWindow(T, nowS());
}

function stopManual() {
  const m = sim.manual;
  sim.manual = null;
  const dur = (Date.now() - m.start) / 1000;
  const src = SOURCES.find((s) => s.f === m.firstF) || null;
  const e = makeEntry(src, m.firstF || 0, m.start, m.parts, m.parts.length ? 0 : Math.min(dur, 30), 0);
  st.library.push(e);
  queueTranscript(e);
  save();
}

// ------------------------------------------------------------------ audio
function noiseAmp(lvl) { return clamp(0.25 * 10 ** ((-45 - lvl) / 20), 0.015, 0.35); }

// Live audio of a given source (primary slot or click-to-listen waterfall tap) for [t0, t0 + n/RATE).
function renderSource(t0, n, src, lvl, band, ignoreSquelch = false) {
  const c = st.config;
  const nr = opt(band, 'noise_reduction_enabled', c.noise_reduction.enabled) ? 1 - 0.85 * opt(band, 'noise_reduction_strength', c.noise_reduction.strength) : 1;
  const squelch = !ignoreSquelch && opt(band, 'squelch_enabled', c.squelch_enabled);
  const out = new Float32Array(n);
  const s = src && src.conv ? srcState(src) : null;
  const amp = src ? noiseAmp(lvl) * nr : 0.16 * nr;
  const loopPcm = src && src.loop && pcm[loopClip(src)];
  if (src && src.loop && !loopPcm) loadClip(loopClip(src)).catch(() => {});
  for (let i = 0; i < n; i++) {
    const t = t0 + i / RATE;
    let v = 0, live = !!src;
    if (!src) live = false;
    else if (src.loop) v = loopPcm ? loopPcm[Math.floor(t * RATE) % loopPcm.length] / 32768 : 0;
    else if (src.birdie) v = 0.05 * Math.sin(2 * Math.PI * 740 * t) + 0.02 * Math.sin(2 * Math.PI * 1480 * t);
    else if (s.playing && t >= s.playing.t0) {
      const d = pcm[s.playing.clip], k = Math.floor((t - s.playing.t0) * RATE);
      v = d && k < d.length ? d[k] / 32768 : 0;
    } else live = false;
    if (!live && squelch) { out[i] = 0; continue; }
    out[i] = v + (Math.random() * 2 - 1) * (live ? amp : 0.18 * nr);
  }
  return out;
}

function renderLive(t0, n) {
  const slot = sim.primary && sim.slots.get(sim.primary);
  if (!sim.running || !slot) return null;
  return renderSource(t0, n, slot.src, slot.lvl, slot.ch.band, false);
}

function renderTap(t0, n, freqHz) {
  if (!sim.running) return null;
  const src = SOURCES.find((s) => Math.abs(s.f - freqHz) <= 12500) || null;
  return renderSource(t0, n, src, src ? src.level : -60, null, true);
}

function toPcm16(f) {
  const out = new Int16Array(f.length);
  for (let i = 0; i < f.length; i++) out[i] = clamp(f[i], -1, 1) * 32767;
  return new Uint8Array(out.buffer);
}

function pumpAudio(t) {
  if (t - audioT > 0.5) audioT = t - 0.05;
  const n = Math.floor((t - audioT) * RATE);
  if (n <= 0) return;
  const start = audioT;
  audioT += n / RATE;
  if (!listeners.size) { audioT = t; return; }
  let primaryChunk = null;
  let primaryBuilt = false;
  const tapCache = new Map();
  for (const entry of [...listeners]) {
    let chunk = null;
    if (entry.freq) {
      if (!tapCache.has(entry.freq)) {
        const tap = renderTap(start, n, entry.freq);
        tapCache.set(entry.freq, tap ? toPcm16(tap) : null);
      }
      chunk = tapCache.get(entry.freq);
    } else {
      if (!primaryBuilt) {
        primaryBuilt = true;
        const live = renderLive(start, n);
        if (live) { primaryChunk = toPcm16(live); keepaliveT = t; }
        else if (t - keepaliveT > KEEPALIVE_S) { primaryChunk = new Uint8Array(Math.round(RATE * 0.01) * 2); keepaliveT = t; }
      }
      chunk = primaryChunk;
    }
    if (!chunk) continue;
    try { entry.ctrl.enqueue(chunk); } catch { entry.cleanup(); }
  }
}

function audioStream(req, q) {
  const freq = q && q.get('freq') ? +q.get('freq') : 0;
  let entry = null;
  const body = new ReadableStream({
    start(ctrl) {
      const cleanup = () => {
        if (!entry) return;
        listeners.delete(entry);
        if (req && req.signal) req.signal.removeEventListener('abort', onAbort);
        entry = null;
      };
      const onAbort = () => {
        cleanup();
        try { ctrl.close(); } catch { /* already closed */ }
      };
      entry = { ctrl, freq: Number.isFinite(freq) && freq > 0 ? freq : 0, cleanup };
      if (req && req.signal) {
        if (req.signal.aborted) { try { ctrl.close(); } catch {} return; }
        req.signal.addEventListener('abort', onAbort, { once: true });
      }
      listeners.add(entry);
    },
    cancel() { if (entry) entry.cleanup(); },
  });
  return new Response(body, { headers: { 'Content-Type': 'application/octet-stream', 'Cache-Control': 'no-store', 'X-Sample-Rate': String(RATE) } });
}

function tick() {
  const t = nowS();
  advanceSources(t);
  scheduleCheck(t);
  if (sim.running) step(t);
  axTick(Date.now() / 1000);
  pumpAudio(t);
  finishTranscripts();
}

// ------------------------------------------------------------------ library
function makeEntry(src, f, ts, parts, seconds, dLevel) {
  const d = new Date(ts);
  const stamp = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  const time = `${pad(d.getHours())}-${pad(d.getMinutes())}-${pad(d.getSeconds())}`;
  const name = f ? `${(f / 1e6).toFixed(4)}MHz_${stamp}_${time}` : `${stamp}_${time}_session`;
  const samples = parts.reduce((a, id) => a + CLIPS.clips[id].samples + 0.5 * RATE, 0) + Math.round(seconds * RATE);
  const lvl = (src ? src.level : -40) + dLevel;
  const speech = src && src.birdie ? 0.06 : src && src.loop === 'music' ? 0.18 : Math.round(rand(0.72, 0.96) * 100) / 100;
  return {
    id: `${stamp}/${name}.wav`, f, ts, parts, seconds, offset: 0, kind: src && src.loop ? 'loop' : src && src.birdie ? 'tone' : 'clips', loopClip: src && src.loop ? loopClip(src) : null,
    lvl, samples, quality: Math.round(clamp(42 + (lvl + 45) * 1.6 + rand(-3, 3), 18, 97) * 10) / 10,
    snr: Math.round(clamp(lvl + 62 + rand(-2, 2), 3, 45) * 10) / 10, speech, favorite: false, transcript: null, queuedAt: 0, lang: null,
  };
}

function transcriptFor(e) {
  const ids = e.loopClip ? [e.loopClip] : e.parts;
  const text = ids.map((id) => CLIPS.clips[id].text).join(' ').trim();
  const lang = e.lang || (ids.length ? CLIPS.clips[ids[0]].lang : '');
  return {
    text, language: text ? lang : '', language_probability: text ? 0.97 : 0, status: text ? 'ok' : 'no_speech',
    engine: 'demo', transcribed_at: new Date().toISOString(),
  };
}

function queueTranscript(e) {
  if (st.config.transcription.enabled && st.worker.transcribe) e.queuedAt = Date.now();
}

function finishTranscripts() {
  let changed = false;
  for (const e of st.library) {
    if (e.queuedAt && Date.now() - e.queuedAt > 3500) { e.queuedAt = 0; e.transcript = transcriptFor(e); changed = true; axTranscribed(e); }
  }
  axExpireWaits();
  if (changed) save();
}

const freqTag = (hz) => {
  const n = Math.round(hz);
  if (!n) return '0';
  return n % 1000 === 0 ? String(Math.round(n / 1000)) : (n / 1000).toFixed(3).replace(/0+$/, '');
};
const parseFreqTagHz = (tag) => {
  const n = Number(tag);
  return Number.isFinite(n) && n >= 0 ? Math.round(n * 1000) : null;
};
const lookupName = (hz) => {
  if (!hz) return '';
  let best = '', dist = 501;
  for (const c of st.channels) {
    const d = Math.abs(c.freq_hz - hz);
    if (d < dist) { dist = d; best = c.name; }
  }
  return best;
};
const khz = (e) => Math.round(e.f / 1000);
const iso = (ts) => new Date(ts).toISOString().replace('Z', '+00:00');
const sizeOf = (e) => 44 + e.samples * 2;

const csvSafe = (val) => {
  const s = val === null || val === undefined ? '' : String(val);
  return s && ['=', '+', '-', '@', '\t', '\r'].includes(s[0]) ? "'" + s : s;
};
const csvCell = (val) => {
  const s = val === null || val === undefined ? '' : String(val);
  return /[",\r\n]/.test(s) ? '"' + s.replaceAll('"', '""') + '"' : s;
};
function csvResponse(rows, filename) {
  const safe = String(filename).replace(/[^A-Za-z0-9._-]+/g, '-').replace(/^-+|-+$/g, '') || 'falconsdr.csv';
  const text = '\ufeff' + rows.map((r) => r.map(csvCell).join(',')).join('\r\n') + '\r\n';
  return new Response(text, {
    headers: {
      'Content-Type': 'text/csv; charset=utf-8',
      'Content-Disposition': `attachment; filename="${safe}"`,
      'Cache-Control': 'no-store',
    },
  });
}

const speechOf = (e) => (typeof e.speech === 'number' ? e.speech : (e.kind === 'tone' ? 0.06 : 0.85));

function item(e) {
  return {
    id: e.id, freq_khz: khz(e), freq_hz: e.f, name: lookupName(e.f), manual: e.f === 0, time: iso(e.ts), size: sizeOf(e),
    duration: Math.round((e.samples / RATE) * 100) / 100, quality: e.quality, snr: e.snr, speech: speechOf(e),
    level: Math.round(clamp((e.lvl ?? -25), -45, -6) * 10) / 10, clipping: 0,
    transcript: e.transcript, note: e.note || '', queued: !!e.queuedAt, favorite: e.favorite, mirrored: false,
  };
}

function select(q) {
  const sel = q.getAll('sel').filter((s) => s && s !== 'all');
  const bands = sel.filter((s) => s.startsWith('band:')).map((s) => s.slice(5).split('-').map(Number));
  const freqsHz = new Set(sel.filter((s) => s.startsWith('freq:')).map((s) => parseFreqTagHz(s.slice(5))).filter((x) => x !== null));
  const langs = new Set(sel.filter((s) => s.startsWith('lang:')).map((s) => s.slice(5)));
  const fav = sel.includes('fav');
  const text = (q.get('q') || '').trim().toLowerCase();
  const since = q.get('since') ? +q.get('since') : null, until = q.get('until') ? +q.get('until') : null;
  const minq = +(q.get('minq') || 0);
  const content = (q.get('content') || '').trim();
  const mindur = +(q.get('mindur') || 0);
  return st.library.filter((e) => {
    if (sel.length) {
      const lang = (e.transcript && e.transcript.language) || '';
      if (!((fav && e.favorite) || freqsHz.has(e.f) || langs.has(lang) || bands.some(([lo, hi]) => lo <= e.f && e.f <= hi))) return false;
    }
    if (since !== null && e.ts / 1000 < since) return false;
    if (until !== null && e.ts / 1000 > until) return false;
    if (minq > 0 && e.quality < minq) return false;
    if (mindur > 0 && e.samples / RATE < mindur) return false;
    if (content) {
      const hasTx = !!(e.transcript && e.transcript.text && e.transcript.text.trim());
      if (content === 'transcript' && !hasTx) return false;
      if (content === 'no_transcript' && hasTx) return false;
      if (content === 'note' && !(e.note && e.note.trim())) return false;
      if (content === 'speech' && speechOf(e) < 0.35) return false;
      if (content === 'noise' && speechOf(e) >= 0.35) return false;
    }
    if (text && !`${e.id} ${(e.f / 1e6).toFixed(5)} ${(e.f / 1e6).toFixed(3)} ${lookupName(e.f)} ${(e.transcript && e.transcript.text) || ''} ${e.note || ''}`.toLowerCase().includes(text)) return false;
    return true;
  });
}

const fmtCsvTs = (ms, utc) => {
  if (!ms) return '';
  const d = new Date(ms);
  return utc
    ? `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())} UTC`
    : `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
};

const sortBy = (sort) => ({
  quality: (a, b) => b.quality - a.quality,
  worst: (a, b) => (a.quality - b.quality) || (b.ts - a.ts),
  old: (a, b) => a.ts - b.ts,
  long: (a, b) => b.samples - a.samples,
}[sort] || ((a, b) => b.ts - a.ts));

function libraryCsv(q) {
  const rows = select(q);
  rows.sort(sortBy(q.get('sort') || 'new'));
  const utc = q.get('utc') === '1';
  const out = [['time', 'frequency', 'channel_name', 'duration', 'transcript', 'note', 'file_name']];
  for (const e of rows) {
    const freqStr = e.f === 0 ? 'manual' : (e.f % 100 ? (e.f / 1e6).toFixed(5) : (e.f / 1e6).toFixed(4));
    out.push([fmtCsvTs(e.ts, utc), freqStr, csvSafe(lookupName(e.f)), (e.samples / RATE).toFixed(1), csvSafe((e.transcript && e.transcript.text) || ''), csvSafe(e.note || ''), e.id.split('/').pop()]);
  }
  return csvResponse(out, 'falconsdr-demo-log.csv');
}

function query(q) {
  const rows = select(q);
  rows.sort(sortBy(q.get('sort') || 'new'));
  const offset = +(q.get('offset') || 0), limit = Math.min(+(q.get('limit') || 100), 500);
  return {
    total: rows.length, total_bytes: rows.reduce((a, e) => a + sizeOf(e), 0),
    items: rows.slice(offset, offset + limit).map((e) => item(e)),
    pending: st.library.filter((e) => e.queuedAt).length,
  };
}

function agg(group) {
  const q = group.map((e) => e.quality);
  return { count: group.length, quality: q.length ? Math.round((q.reduce((a, b) => a + b, 0) / q.length) * 10) / 10 : null, last: iso(Math.max(...group.map((e) => e.ts))) };
}

function groupBy(list, key) {
  const m = new Map();
  for (const e of list) { const k = key(e); if (!m.has(k)) m.set(k, []); m.get(k).push(e); }
  return m;
}

function facets() {
  const lib = st.library;
  return {
    total: lib.length,
    favorites: lib.filter((e) => e.favorite).length,
    frequencies: [...groupBy(lib, (e) => e.f)].map(([f, g]) => ({ key: `freq:${freqTag(f)}`, freq_khz: Math.round(f / 1000), freq_hz: f, name: lookupName(f), ...agg(g) })),
    bands: st.presets.map((p) => [p, lib.filter((e) => p.start_hz <= e.f && e.f <= p.stop_hz)]).filter(([, g]) => g.length)
      .map(([p, g]) => ({ key: `band:${p.start_hz}-${p.stop_hz}`, label: p.label, start_hz: p.start_hz, ...agg(g) })),
    languages: [...groupBy(lib, (e) => (e.transcript && e.transcript.language) || '')].map(([l, g]) => ({ key: `lang:${l}`, language: l, ...agg(g) })),
  };
}

// The same figures as falconsdr/playback/stats.py.
function stats(q) {
  const all = new URLSearchParams(q); ['since', 'until', 'days', 'day', 'q', 'only_new'].forEach((k) => all.delete(k));
  const recs = select(all), utc = q.get('utc') === '1', days = +(q.get('days') || 0), day = q.get('day') || '';
  const sinceDay = q.get('since') || '', untilDay = q.get('until') || '';
  const H = 3600e3, D = 24 * H, now = Date.now();
  // Times as UTC of a shifted clock, so that the getUTC... functions below give the wanted day and hour.
  const shift = (ts) => (utc ? ts : ts - new Date(ts).getTimezoneOffset() * 60e3);
  const real = (wall) => (utc ? wall : wall + new Date(wall).getTimezoneOffset() * 60e3);
  const dayOf = (wall) => Math.floor(wall / D), name = (d) => new Date(d * D).toISOString().slice(0, 10), weekday = (d) => (d + 3) % 7;
  const parseDay = (s) => { const v = Date.parse(`${s}T00:00Z`); if (Number.isNaN(v)) throw new Error('Invalid date'); return v; };
  const today = dayOf(shift(now));
  let since = null, until = now + 1000, length = null, startD = null, endD = null;
  if (day) { const d = parseDay(day); since = real(d); until = Math.min(until, real(d + D)); length = D; }
  else if (sinceDay || untilDay) {
    startD = sinceDay ? dayOf(parseDay(sinceDay)) : null;
    endD = untilDay ? dayOf(parseDay(untilDay)) : today;
    if (startD !== null && startD > endD) [startD, endD] = [endD, startD];
    since = startD !== null ? real(startD * D) : null;
    until = Math.min(until, real((endD + 1) * D));
    length = since !== null ? Math.max(0, until - since) : null;
  } else if (days === 1) { since = Math.floor(now / H) * H - 23 * H; length = D; }
  else if (days > 1) { since = real((today - days + 1) * D); length = days * D; }
  const hourly = !!day || days === 1 || (startD !== null && endD !== null && startD === endD);
  const oldest = Math.min(...st.library.map((e) => e.ts));
  const before = since !== null && length && oldest <= since - length ? [since - length, until - length] : null;
  const dur = (g) => g.reduce((a, e) => a + e.samples / RATE, 0);
  const inside = recs.filter((e) => e.ts < until && (since === null || e.ts >= since));
  const prev = before ? recs.filter((e) => e.ts >= before[0] && e.ts < before[1]) : [];
  const first = new Map([...groupBy(recs, (e) => e.f)].map(([f, g]) => [f, Math.min(...g.map((e) => e.ts))]));
  const marks = q.getAll('sel').some((s) => s === 'fav' || s.startsWith('lang:'));
  const freqs = [...groupBy(inside, (e) => e.f)].map(([f, g]) => ({
    key: `freq:${freqTag(f)}`, freq_khz: Math.round(f / 1000), freq_hz: f, name: lookupName(f), count: g.length, quality: agg(g).quality, duration: dur(g), last: agg(g).last,
    prev: before ? prev.filter((e) => e.f === f).length : null, new: !marks && since !== null && oldest < since && first.get(f) >= since,
  })).sort((a, b) => b.count - a.count);
  const ts = inside.map((e) => e.ts);
  const timeline = [], heat = Array.from({ length: 7 }, () => Array.from({ length: 24 }, () => [0, 0]));
  let unit = 'hour';
  if (hourly) {
    const by = groupBy(inside, (e) => Math.floor(e.ts / H));
    const endH = day || (startD !== null && endD !== null && startD === endD) ? since + D : until;
    for (let x = since; x < endH; x += H) { const g = by.get(Math.floor(x / H)) || []; timeline.push([new Date(shift(x)).toISOString().slice(0, 13), g.length, dur(g)]); }
  } else if (ts.length) {
    const from = startD !== null ? startD : (since === null ? dayOf(shift(Math.min(...ts))) : today - days + 1);
    const to = endD !== null ? Math.max(from, Math.min(today, endD)) : today;
    const by = groupBy(inside, (e) => dayOf(shift(e.ts)));
    unit = to - from < 100 ? 'day' : 'week';
    const step = unit === 'day' ? 1 : 7;
    for (let d = unit === 'day' ? from : from - weekday(from); d <= to; d += step) {
      const g = Array.from({ length: step }, (_, i) => by.get(d + i) || []).flat();
      timeline.push([name(d), g.length, dur(g)]);
    }
    for (const e of inside) heat[weekday(dayOf(shift(e.ts)))][new Date(shift(e.ts)).getUTCHours()][0] += 1;
    for (let d = from; d <= to; d++) heat[weekday(d)].forEach((c, hr) => { if (d < today || hr <= new Date(shift(now)).getUTCHours()) c[1] += 1; });
  }
  return {
    summary: {
      count: inside.length, duration: dur(inside), from: ts.length ? iso(Math.min(...ts)) : null, to: ts.length ? iso(Math.max(...ts)) : null,
      quality: inside.length ? Math.round((inside.reduce((a, e) => a + e.quality, 0) / inside.length) * 10) / 10 : 0,
      frequencies: freqs.length, new: freqs.filter((f) => f.new).length, busiest_hz: freqs.length ? freqs[0].freq_hz : null,
      prev: before ? { count: prev.length, duration: dur(prev), frequencies: new Set(prev.map((e) => e.f)).size } : null,
    },
    unit, timeline, heat: hourly ? null : heat, frequencies: freqs,
    bands: st.presets.map((p) => [p, inside.filter((e) => p.start_hz <= e.f && e.f <= p.stop_hz)]).filter(([, g]) => g.length)
      .map(([p, g]) => ({ key: `band:${p.start_hz}-${p.stop_hz}`, label: p.label, count: g.length, duration: dur(g) })).sort((a, b) => b.count - a.count),
  };
}

function statsCsv(q) {
  const s = stats(q);
  const sum = s.summary, prev = sum.prev;
  const pct = (cur, bef) => (bef ? String(Math.round((cur / bef - 1) * 100)) : '');
  const day = q.get('day') || '', days = +(q.get('days') || 0);
  let since = q.get('since') || '', until = q.get('until') || '';
  if (since && until && since > until) [since, until] = [until, since];
  const periodKey = day || (since || until ? `${since}..${until}` : (days ? `${days}d` : 'all'));
  const periodLabel = sum.from || sum.to ? `${sum.from || ''}..${sum.to || ''}` : '';
  const needle = (q.get('q') || '').trim().toLowerCase(), onlyNew = q.get('only_new') === '1';
  const rows = [['section', 'key', 'label', 'count', 'previous_count', 'change_pct', 'new', 'duration_s', 'quality', 'last_heard']];
  rows.push(['summary', periodKey, csvSafe(periodLabel), sum.count, prev ? prev.count : '', prev ? pct(sum.count, prev.count) : '', sum.new, sum.duration.toFixed(1), sum.quality.toFixed(1), sum.to || '']);
  if (!needle && !onlyNew) for (const b of s.bands) rows.push(['band', b.key, csvSafe(b.label), b.count, '', '', '', b.duration.toFixed(1), '', '']);
  for (const f of s.frequencies) {
    if (onlyNew && !f.new) continue;
    const fl = f.freq_hz === 0 ? 'manual' : (f.freq_hz % 100 ? (f.freq_hz / 1e6).toFixed(5) : (f.freq_hz / 1e6).toFixed(4));
    if (needle && !`${fl} ${f.name || ''}`.toLowerCase().includes(needle)) continue;
    rows.push(['frequency', fl, csvSafe(f.name || ''), f.count, f.prev !== null ? f.prev : '', f.prev !== null ? pct(f.count, f.prev) : '', f.new ? '1' : '0', f.duration.toFixed(1), f.quality.toFixed(1), f.last]);
  }
  if (!needle && !onlyNew) for (const [k, n, d] of s.timeline) rows.push(['timeline', k, s.unit, n, '', '', '', d.toFixed(1), '', '']);
  return csvResponse(rows, 'falconsdr-demo-stats.csv');
}

// The recording's audio, rebuilt from its clips (nothing is stored).
async function samplesOf(e) {
  const out = new Float32Array(e.samples);
  const amp = noiseAmp(e.lvl);
  let k = 0;
  for (const id of e.parts) {
    const d = await loadClip(id);
    for (let i = 0; i < d.length && k < out.length; i++) out[k++] = d[i] / 32768;
    k += Math.round(0.5 * RATE);
  }
  if (e.kind === 'loop') {
    const m = await loadClip(e.loopClip);
    for (let i = 0; k < out.length; i++) out[k++] = m[(e.offset + i) % m.length] / 32768;
  } else if (e.kind === 'tone') {
    for (let i = 0; k < out.length; i++, k++) out[k] = 0.05 * Math.sin((2 * Math.PI * 740 * i) / RATE);
  }
  if (e.f) for (let i = 0; i < out.length; i++) out[i] += (Math.random() * 2 - 1) * amp;
  return out;
}

const wavCache = new Map();
async function wavOf(e) {
  if (wavCache.has(e.id)) return wavCache.get(e.id);
  const data = toPcm16(await samplesOf(e));
  const buf = new ArrayBuffer(44 + data.length), v = new DataView(buf);
  const str = (o, s) => [...s].forEach((ch, i) => v.setUint8(o + i, ch.charCodeAt(0)));
  str(0, 'RIFF'); v.setUint32(4, 36 + data.length, true); str(8, 'WAVEfmt ');
  v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
  v.setUint32(24, RATE, true); v.setUint32(28, RATE * 2, true); v.setUint16(32, 2, true); v.setUint16(34, 16, true);
  str(36, 'data'); v.setUint32(40, data.length, true);
  new Uint8Array(buf, 44).set(data);
  const bytes = new Uint8Array(buf);
  if (wavCache.size > 20) wavCache.clear();
  wavCache.set(e.id, bytes);
  return bytes;
}

async function recording(req, q) {
  const e = st.library.find((x) => x.id === q.get('id'));
  if (!e) return fail(404, 'Not found');
  const bytes = await wavOf(e), size = bytes.length;
  const headers = { 'Content-Type': 'audio/wav', 'Accept-Ranges': 'bytes' };
  if (q.get('download')) headers['Content-Disposition'] = `attachment; filename="${e.id.split('/').pop()}"`;
  const m = (req.headers.get('Range') || '').match(/^bytes=(\d*)-(\d*)/);
  if (!m) return new Response(bytes, { headers: { ...headers, 'Content-Length': String(size) } });
  let start = m[1] ? +m[1] : Math.max(0, size - +m[2]);
  let end = m[1] && m[2] ? Math.min(+m[2], size - 1) : size - 1;
  if (start > end) return new Response(null, { status: 416, headers: { 'Content-Range': `bytes */${size}` } });
  return new Response(bytes.slice(start, end + 1), { status: 206, headers: { ...headers, 'Content-Range': `bytes ${start}-${end}/${size}`, 'Content-Length': String(end - start + 1) } });
}

async function peaks(q) {
  const e = st.library.find((x) => x.id === q.get('id'));
  if (!e) return [];
  const s = await samplesOf(e), n = 600, step = Math.max(1, Math.floor(s.length / n)), out = [];
  for (let b = 0; b < n && b * step < s.length; b++) {
    let m = 0;
    for (let i = b * step; i < Math.min(s.length, (b + 1) * step); i++) m = Math.max(m, Math.abs(s[i]));
    out.push(m);
  }
  const top = Math.max(...out, 1e-9);
  return out.map((v) => Math.round((v / top) * 1000) / 1000);
}

// ------------------------------------------------------------------ live snapshot
function spectrum(tuner = shownTuner()) {
  const T = tuner;
  const w = T && T.windows[T.win];
  if (!sim.running || !w) return null;
  const sr = st.config.device.sample_rate_hz, f0 = w.center - sr / 2, f1 = w.center + sr / 2, n = 512;
  const p = new Float64Array(n);
  for (let i = 0; i < n; i++) p[i] = 10 ** ((-62 + (Math.random() - 0.5) * 4 + 1.5 * Math.cos((i / n) * Math.PI * 2)) / 10);
  for (const src of SOURCES) {
    if (src.f < f0 || src.f > f1 || !onAir(src)) continue;
    const ch = w.matches.find((m) => m.src === src)?.ch || { band: w.band };
    const lvl = level(src, ch), x = ((src.f - f0) / (f1 - f0)) * (n - 1);
    const width = Math.max(0.4, (src.loop ? 85e3 : src.birdie ? 1e3 : 6.5e3) / ((f1 - f0) / n));  // half-width in bins
    for (let i = Math.max(0, Math.floor(x - width * 4)); i <= Math.min(n - 1, Math.ceil(x + width * 4)); i++) {
      const shape = src.loop ? (Math.abs(i - x) < width ? 0 : -((Math.abs(i - x) - width) * 3)) : -((i - x) ** 2) / (2 * width * width) * 4.3;
      p[i] += 10 ** ((lvl + shape + (Math.random() - 0.5) * 2) / 10);
    }
  }
  const db = Array.from(p, (v) => Math.round(10 * Math.log10(v) * 10) / 10);
  const trig = opt(w.band, 'trigger_level_dbfs', st.config.trigger_level_dbfs);
  return { f0, f1, db, trigger: trig, custom: !!(w.band && ['trigger_level_dbfs', 'tuning_time_ms', 'linger_time_ms', 'gain_mode', 'gain_db', 'noise_reduction_enabled', 'noise_reduction_strength', 'squelch_enabled', 'squelch_offset_db'].some((k) => w.band[k] !== null && w.band[k] !== undefined)) };
}

function live(since = Infinity, recvOpt = null) {
  const nm = new Map(st.channels.map((c) => [c.freq_hz, c.name]));
  const nameOf = (f) => nm.get(f) || [...nm].find(([cf]) => Math.abs(cf - f) < 2000)?.[1] || '';
  const slots = [...sim.slots.values()].sort((a, b) => (b.f === sim.primary) - (a.f === sim.primary));
  const T = (recvOpt !== null && sim.tuners[recvOpt]) ? sim.tuners[recvOpt] : shownTuner();
  const w = T && T.windows[T.win];
  const placeholder = (W) => [[W.chans[0].f, W.chans.length > 1 ? tr('{count} channels in window', { count: W.chans.length }) : nameOf(W.chans[0].f)]];
  const primary = sim.slots.get(sim.primary);
  let lvl = -60 + Math.random() * 2;
  if (primary) lvl = onAir(primary.src) ? primary.lvl : lvl;  // the hold after a transmission shows the noise
  else if (w) for (const { src, ch } of w.matches) if (onAir(src)) lvl = Math.max(lvl, level(src, ch));
  const d = new Date();
  const holdInfo = (x) => {
    if (!x) return { window_count: 0, paused_windows: 0, paused_labels: [] };
    const total = x.windows.length;
    if (!x.hold || total <= 1) return { window_count: total, paused_windows: 0, paused_labels: [] };
    const cur = x.windows[x.win];
    const skipped = x.windows.filter((W) => W !== cur);
    const labels = [...new Set(skipped.map((W) => (W.band && W.band.label) || tr('Memory List')))];
    return { window_count: total, paused_windows: skipped.length, paused_labels: labels };
  };
  const hi = holdInfo(T);
  return {
    state: simState(), level: Math.round(lvl * 10) / 10,
    frequencies: sim.running ? (slots.length ? slots.map((s) => [s.f, nameOf(s.f)]) : w ? placeholder(w) : []) : [],
    recording: slots.some((s) => s.rec), manual_recording: !!sim.manual, raw_iq: sim.rawIq, hold: sim.tuners.some((x) => x.hold),
    spectrum_receiver: sim.running && T ? sim.tuners.indexOf(T) : 0,
    window_count: hi.window_count, paused_windows: hi.paused_windows, paused_labels: hi.paused_labels,
    nothing_to_scan: sim.running && !sim.tuners.some((x) => x.windows.length) ? (st.config.bands.some((b) => b.enabled) || st.channels.some((c) => c.enabled) ? 'blacklist' : 'empty') : '',
    ...(sim.running && sim.tuners.length > 1 ? { dongles: sim.tuners.map((x) => {
      const own = slots.filter((s) => s.tuner === x);
      const W = x.windows[x.win];
      return { state: x.state, frequencies: own.length ? own.map((s) => [s.f, nameOf(s.f)]) : W ? placeholder(W) : [], hold: !!x.hold, ...holdInfo(x) };
    }) } : {}),
    cycle_time: sim.running && T ? T.cycle : null, gain_range: (DEVICES.find((d) => d.driver === st.config.device.driver) || DEVICES[0]).gain, running: sim.running, stopping: false,
    solo_band: sim.solo, schedule_active: activeIndices(st.config), uncovered: uncovered(), clock: `${pad(d.getHours())}:${pad(d.getMinutes())}`,
    spectrum: spectrum(T), log: log.filter((e) => e.id > since), audio_rate: RATE,
    demo_birdie: !!(primary && primary.src.birdie),
    addon: ax.running || '', addons: ax.running ? [{ id: ax.running, receiver: 0 }] : [], addon_tuning: ax.running ? axLiveTuning(ax.running) : null, addon_since: ax.since, notify_seq: ax.seq, schedule_now: axScheduleNow(),
    update: '',     // the demo always is the newest version
  };
}

// ------------------------------------------------------------------ settings
function settings() {
  return {
    version: FX.version, config: st.config, channels: st.channels, blacklist: st.blacklist, presets: st.presets,
    // Like Controller.devices(): network entries carry the typed address while chosen, or the UI loses it.
    devices: DEVICES.map((d) => ({ driver: d.driver, args: (d.driver === 'rtl_tcp' || d.driver === 'spyserver') && st.config.device.driver === d.driver ? st.config.device.device_args || '' : '', label: tr(d.label), rate: d.rate })),
    languages: FX.languages,
    capabilities: { demo: true, addon_messages: true, ffmpeg: true, transcription_installed: true, digital: false, platform: 'linux', autostart: null,
      soapy: false, usb_seen: [], native: { hackrf: false, airspy: false, airspyhf: false, hydrasdr: false, bladerf: false, plutosdr: false, sdrplay: { loads: false, version: '', error: '' } } },
    curated: FX.curated, mode: 'local', password_set: false,
  };
}

function mergePatch(target, patch) {
  for (const [k, v] of Object.entries(patch)) {
    if (k === 'access_token' || k === 'workers' || !(k in target)) continue;
    if (v && typeof v === 'object' && !Array.isArray(v) && target[k] && typeof target[k] === 'object' && !Array.isArray(target[k])) mergePatch(target[k], v);
    else target[k] = v;
  }
}

function presetId(label) {
  const base = (label || 'preset').toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_|_$/g, '') || 'preset';
  let id = base, i = 2;
  while (st.presets.some((p) => p.id === id)) id = `${base}_${i++}`;
  return id;
}

const notInDemo = () => { throw new Error(tr('Not available in the online demo - download FalconSDR to use it.')); };

// ------------------------------------------------------------------ receiver health, receiver test, updates (1.7.0)
const DEMO_SYSTEM = 'FalconSDR online demo - simulated receiver, the figures are made up';

// Like AcquisitionThread.health(): a healthy simulated receiver, counting from the scanner's start.
function health() {
  if (!sim.running) return { receivers: [], system: DEMO_SYSTEM };
  const s = Math.max(0, nowS() - (sim.runSince || nowS()));
  const devs = [st.config.device, ...(st.config.device.extra_devices || [])];
  return {
    system: DEMO_SYSTEM,
    receivers: sim.tuners.map((T) => ({
      receiver: T.k, backend: (devs[T.k] && devs[T.k].driver) || 'demo-rtl', rt_priority: 'ok',
      chunks_read: Math.floor(s / 0.03), chunks_dropped: 0, slow_reads: Math.floor(s / 9), chunk_ms: 30,
      read_max_ms: Math.round((31 + 4 * Math.random()) * 10) / 10, queue: 0, max_queued: 64,
      gap_s: 0, steady_s: Math.round(s * 0.4), stream_lost_s: 0, stream_s: 0, extra: {},
    })),
  };
}

// Like main.py --probe-sdr run by sdr_probe.py: steps and lines appear over ~10 s, computed when asked (no timers).
const probe = { running: false, started: 0, lines: [], code: null, step: 0, steps: 0 };
function probeScript() {
  const dev = DEVICES.find((d) => d.driver === st.config.device.driver) || DEVICES[0];
  const rate = dev.rate / 1e6;
  const g = st.config.device;
  return [
    [0.4, 0, [`FalconSDR ${FX.version} | ${DEMO_SYSTEM}`, `Devices found: ['${dev.label}']`,
      `Settings: gain ${g.gain_mode} ${g.gain_db} dB, continuous reading ${g.async_read ? 'on' : 'off'}, bias-T ${g.bias_tee ? 'on' : 'off'}, extra receivers ${(g.extra_devices || []).length}`,
      `Probing driver '${dev.driver}' at ${rate} MS/s (stop the scanner first)`]],
    [1.0, 1, []],
    [3.2, 2, ['Noise floor (dBFS) per requested gain: {5.0: -52.1, 12.4: -51.8, 19.8: -50.9, 27.3: -48.6, 34.7: -45.2, 42.2: -41.7}']],
    [4.0, 3, ['DC spike at the window centre: +2.3 dB over the median floor']],
    [7.5, 4, ['Retune: set_frequency() 61 ms; blocks of the OLD window afterwards: mean 0.00, max 0; time to the first clean block 94 ms']],
    [10.0, 4, [`Throughput: 8.01 s of IQ in 8.01 s of wall time; read() max 38 ms (chunk 30 ms); reported lost 0.000 s`,
      `RESULT {"driver": "${dev.driver}", "rate_hz": ${dev.rate}, "version": "${FX.version}", "demo": true, "lost_seconds": 0.0}`]],
  ];
}
function probeState() {
  if (probe.running) {
    const t = nowS() - probe.started;
    const script = probeScript();
    probe.lines = [];
    for (const [at, step, lines] of script) {
      if (t < at) break;
      probe.lines.push(...lines);
      if (step) { probe.step = step; probe.steps = 4; }
    }
    if (t >= script[script.length - 1][0]) { probe.running = false; probe.code = 0; }
  }
  return { running: probe.running, lines: [...probe.lines], code: probe.code, step: probe.step, steps: probe.steps,
    elapsed_s: probe.running ? Math.round(nowS() - probe.started) : null };
}
function startProbe() {
  if (sim.running || ax.running) throw new Error(tr('Stop the scanner first'));
  if (probe.running) throw new Error(tr('The receiver test is already running.'));
  Object.assign(probe, { running: true, started: nowS(), lines: [], code: null, step: 0, steps: 0 });
  return probeState();
}

// Like updates.UpdateChecker.status(): the demo is built from the newest release.
function updatesStatus() {
  return {
    check: st.config.updates ? st.config.updates.check : true, current: FX.version, kind: 'source',
    latest: { version: FX.version, notes: '', url: 'https://github.com/rafafunt/FalconSDR/releases/latest', published: '' },
    available: false, action: null, checked_at: Date.now() / 1000, error: '', install: { state: 'idle', progress: 0, error: '' },
  };
}

// ------------------------------------------------------------------ add-ons (simulated)
// Fictional traffic in the shapes the real decoders produce (build.py runs the program's own parsers for rtl_433 and APRS;
// the aircraft messages are written here the way acars.py / external.parse_vdl2 return them). A seeded history fills
// Messages and Statistics; new messages appear while an add-on is on. Nothing is received and nothing is sent anywhere.
const AX_FIELD = { acars: 'acars_frequencies_hz', aprs: 'aprs_frequencies_hz', vdl2: 'vdl2_frequencies_hz', tetra: 'tetra_frequencies_hz', sstv: 'sstv_frequencies_hz', cw: 'cw_frequencies_hz', rtty: 'rtty_frequencies_hz', psk: 'psk_frequencies_hz' };
const hamDemod = (id, o, hz) => (o.demod !== 'auto' ? o.demod : hz >= 30e6 && (id === 'sstv' || id === 'rtty') ? 'NFM' : id === 'rtty' || (id === 'sstv' && hz < 10e6) ? 'LSB' : 'USB');
const AX_FLEET = [['SP-XQA', 'FS', 1204], ['SP-XQC', 'FS', 78], ['D-AXQB', 'QD', 4412], ['G-XQAB', 'QD', 213], ['OE-XQA', 'QD', 8801], ['PH-XQA', 'FS', 602],
  ['HA-XQA', 'XW', 3320], ['OK-XQA', 'XW', 115], ['LN-XQA', 'XW', 940], ['SE-XQA', 'FS', 2750], ['OO-XQA', 'QD', 1066], ['F-GXQA', 'FS', 1830], ['EI-XQA', 'XW', 77], ['TF-XQA', 'QD', 335]];
const AX_AIRPORTS = ['EPWA', 'EPKK', 'EPRZ', 'EPGD', 'EPWR', 'EPPO', 'EGLL', 'EDDF', 'LOWW', 'LFPG', 'EHAM', 'LKPR', 'LHBP', 'EKCH'];
const AX_WAYPOINTS = ['TEMDI', 'GOBAS', 'SOLAN', 'RIDAV', 'BEKLA', 'LAPSU', 'NOVEM', 'DOKAD', 'MIRKO', 'PEPIK'];
const AX_ACARS_HZ = [131725000, 131825000, 131525000];
const AX_VDL2_HZ = [136725000, 136775000, 136875000, 136975000];
const AX_PROTOCOLS = [
  { id: 1, name: 'Silvercrest Remote Control', default: true }, { id: 2, name: 'Rubicson, TFA 30.3197 or InFactory PT-310 Temperature Sensor', default: true },
  { id: 3, name: 'Prologue, FreeTec NC-7104, NC-7159-675 temperature sensor', default: true }, { id: 19, name: 'Nexus, FreeTec NC-7345, NX-3980, Solight TE82S, TFA 30.3209 temperature/humidity sensor', default: true },
  { id: 129, name: 'Eurochron temperature and humidity sensor', default: false }, { id: 133, name: 'Rubicson 48659 Thermometer', default: true },
  { id: 141, name: 'Auriol HG02832, HG05124A-DCF, Rubicson 48957 temperature/humidity sensor', default: true }, { id: 152, name: 'Eurochron EFTH-800 temperature and humidity sensor', default: true },
  { id: 222, name: 'Rubicson Pool Thermometer 48942', default: true }, { id: 242, name: 'Baldr / RainPoint rain gauge.', default: false },
];

const ax = { ring: [], link: [], nextId: Date.now(), hours: new Map(), running: null, since: 0, byTimer: false, resume: false, genAt: 0, next: [], counts: {}, notices: [], seq: Date.now(), cool: new Map(), sensors: null, ncounts: {}, waits: [] };

function axRng(seed) {   // mulberry32: the same history every time the worker starts
  let a = seed >>> 0;
  return () => { a = (a + 0x6D2B79F5) >>> 0; let t = a; t = Math.imul(t ^ (t >>> 15), t | 1); t ^= t + Math.imul(t ^ (t >>> 7), t | 61); return ((t ^ (t >>> 14)) >>> 0) / 4294967296; };
}
const axPick = (r, list) => list[Math.floor(r() * list.length)];
const axPad = (n, w = 2) => String(Math.floor(n)).padStart(w, '0');

// -- messages -----------------------------------------------------------------------------------------------------------
function axAcarsFields(r, now) {
  const [reg, airline, base] = axPick(r, AX_FLEET);
  const flight = `${airline}${axPad(base + Math.floor(r() * 4), 4)}`;
  const dep = axPick(r, AX_AIRPORTS);
  let arr = axPick(r, AX_AIRPORTS);
  if (arr === dep) arr = 'EPWA';
  const d = new Date(now * 1000);
  // Valid ARINC DDMM.m (minutes 00..59) and decimal coordinates over central/southern Poland.
  const latDeg = 49 + Math.floor(r() * 3), latMin = Math.floor(r() * 60), latTenth = Math.floor(r() * 10);
  const lonDeg = 19 + Math.floor(r() * 4), lonMin = Math.floor(r() * 60), lonTenth = Math.floor(r() * 10);
  const latDm = `${axPad(latDeg)}${axPad(latMin)}${latTenth}`;
  const lonDm = `${axPad(lonDeg, 3)}${axPad(lonMin)}${lonTenth}`;
  const latDec = (latDeg + (latMin + latTenth / 10) / 60).toFixed(3);
  const lonDec = (lonDeg + (lonMin + lonTenth / 10) / 60).toFixed(3);
  const flNum = 300 + Math.floor(r() * 11) * 10;
  const c = {
    reg, flight, dep, arr, wp: axPick(r, AX_WAYPOINTS), wp2: axPick(r, AX_WAYPOINTS), wp3: axPick(r, AX_WAYPOINTS),
    latDm, lonDm, latDec, lonDec,
    hms: `${axPad(d.getUTCHours())}${axPad(d.getUTCMinutes())}${axPad(d.getUTCSeconds())}`, hm: `${axPad(d.getUTCHours())}${axPad(d.getUTCMinutes())}`,
    hms2: `${axPad((d.getUTCHours() + (d.getUTCMinutes() > 50 ? 1 : 0)) % 24)}${axPad((d.getUTCMinutes() + 9) % 60)}00`,
    fl: `${axPad(flNum, 3)}`, altFt: `${flNum * 100 + Math.floor(r() * 40)}`, temp: axPad(40 + r() * 20), wind: `${axPad(r() * 359, 3)}${axPad(5 + r() * 30, 3)}`,
    day: axPad(d.getUTCDate()), mon: axPad(d.getUTCMonth() + 1), rwy: axPick(r, ['9', '27', '33', '15']), atis: axPick(r, ['A', 'B', 'C', 'D', 'E', 'F']),
    qnh: 1000 + Math.floor(r() * 30), vdl: axPick(r, ['725', '775', '875', '975']),
  };
  // [label, downlink (aircraft sends), text]
  const T = [
    ['H1', true, `#M1BPOSN${c.latDm}E${c.lonDm},${c.wp},${c.hms},${c.fl},${c.wp2},${c.hms2},${c.wp3},M${c.temp},${c.wind}`],
    ['16', true, `${c.hms},${c.altFt},0005,1070,N ${c.latDec},E ${c.lonDec}`],
    ['B0', true, `/EPWW.AFN/FMH${flight},.${c.reg},06A063,${c.hms}/FPON${c.latDm}E${c.lonDm},1`],
    ['80', true, `3N01 POSRPT ${c.day}${c.mon}/${c.dep}/${c.arr} .${c.reg}\nN ${c.latDec}, E ${c.lonDec}\nALT ${c.altFt}  SPD 0.${78 + Math.floor(r() * 4)}`],
    ['37', true, `59,G,${c.dep},${c.arr},25/-`],
    ['H1', true, `#M1BPRG/DT${c.arr},${c.rwy},${c.hm},${c.hms2},182`],
    ['10', false, `PDC ${flight}\n${c.dep} TO ${c.arr}\nCLEARED TO ${c.arr} VIA ${c.wp}1A\nRWY ${c.rwy} QNH ${c.qnh}`],
    ['15', false, `${c.arr} ATIS ${c.atis} ${c.hm}Z\nRWY ${c.rwy} QNH ${c.qnh} WIND ${c.wind.slice(0, 3)}/${c.wind.slice(3).replace(/^0/, '')}KT`],
    ['SA', true, `0EV136${c.vdl}`], ['Q0', true, ''], ['_?', false, ''],
    ['80', false, `DISPATCH: EXPECT ${c.wp} ARRIVAL ${c.hm}Z, STAND 14`],
  ];
  const [label, down, text] = axPick(r, T);
  const f = { mode: '2', registration: reg, ack: down ? String.fromCharCode(65 + Math.floor(r() * 26)) : '!', label, block_id: down ? String(1 + Math.floor(r() * 9)) : String.fromCharCode(65 + Math.floor(r() * 8)), text };
  if (down && text) { f.msg_no = `M${axPad(r() * 90)}${String.fromCharCode(65 + Math.floor(r() * 26))}`; f.flight = flight; }
  if ((!text && ['_?', 'Q0', '5V'].includes(label)) || label === 'SA') f.layer = 'link';
  return f;
}
const axAcarsSummary = (e) => `${[e.registration, e.flight, `[${e.label}]`].filter(Boolean).join(' ')} ${e.text || ''}`.replace(/\n/g, ' ').trim();

function axAcars(r, now) {
  const f = axAcarsFields(r, now);
  const ev = { kind: 'acars', ...f, crc_ok: true, mapping: 'normal', freq_hz: axPick(r, AX_ACARS_HZ) };
  return [ev, axAcarsSummary(ev)];
}

function axVdl2(r, now, layer) {
  const addr = () => axPad(r() * 0xFFFFFF, 6).replace(/./g, () => '0123456789ABCDEF'[Math.floor(r() * 16)]);
  const ev = { kind: 'vdl2', layer, freq_hz: axPick(r, AX_VDL2_HZ), src: addr(), dst: addr(), sig_level: Math.round((-38 + r() * 24) * 10) / 10 };
  if (layer === 'acars') {
    const f = axAcarsFields(r, now);
    const reg = f.registration;
    Object.assign(ev, { frame_type: 'I', fields: { reg: `.${reg}`, label: f.label, msg_text: f.text, mode: f.mode, ack: f.ack, blk_id: f.block_id, ...(f.flight ? { flight: f.flight } : {}) },
      registration: reg, label: f.label, flight: f.flight, text: f.text });
    return [ev, axAcarsSummary(ev)];
  }
  ev.frame_type = layer === 'data' ? 'I' : axPick(r, ['RR', 'RR', 'RR', 'XID', 'UA', 'SABM', 'RNR']);
  ev.fields = {};
  return [ev, `${ev.src} → ${ev.dst} ${ev.frame_type}`];
}

function axAprs(r) {
  const s = axPick(r, FX.addons.aprs);
  return [{ ...clone(s.event), freq_hz: 144800000 }, s.summary];
}

function axSensors() {
  ax.sensors ||= FX.addons.sensors.map((d) => ({ ...d, every: d.every }));
  return ax.sensors;
}
// The value of one field at time `now` (a daily swing plus noise), or one of a list of choices.
function axValue(spec, r, now) {
  if (spec.length > 4 || typeof spec[0] === 'string') return axPick(r, spec);
  const [base, swing, noise, dec] = spec;
  const h = (now / 3600) % 24;      // warmest in the afternoon (UTC)
  const v = base + swing * Math.sin(((h - 9) / 24) * 2 * Math.PI) + (r() - 0.5) * 2 * noise;
  return +v.toFixed(dec);
}
function axSensor(dev, r, now) {
  const ev = clone(dev.event);
  if (!ev.freq_hz) ev.freq_hz = (ev.model === 'Toyota' || ev.model === 'Fineoffset-WH51') ? 868300000 : 433920000;
  for (const [key, spec] of Object.entries(dev.gen)) {
    const v = axValue(spec, r, now);
    if (key in ev.fields) ev.fields[key] = v;
    const reading = ev.readings.find((x) => x.key === key);
    if (reading) reading.value = v;
    const status = ev.status.find((x) => x.key === key);
    if (status) status.value = v;
  }
  const who = `${ev.model}${ev.device_id !== undefined && ev.device_id !== null ? ` #${ev.device_id}` : ''}`;
  let shown = ev.readings.slice(0, 3).map((x) => `${x.label.split(' ')[0] === 'Temperature' || x.label.split(' ')[0] === 'Humidity' ? '' : `${x.label} `}${x.value}${x.unit ? ` ${x.unit}` : ''}`).join(', ');
  if (!shown && ev.status.length) shown = ev.status.slice(0, 3).map((x) => `${x.key} ${x.value}`).join(', ');
  return [ev, shown ? `${who}: ${shown}` : who];
}

// -- statistics: the same hourly buckets as addons/stats.py ----------------------------------------------------------------
function axBucket(hour, addon) {
  let h = ax.hours.get(hour);
  if (!h) ax.hours.set(hour, h = {});
  return h[addon] ||= { n: 0, link: 0, last: 0, freq: {}, lvl: {}, who: {}, labels: {}, types: {}, pos: 0, sensors: {} };
}
function axHaversineKm(lat1, lon1, lat2, lon2) {
  const toRad = (d) => (d * Math.PI) / 180;
  const dlat = toRad(lat2 - lat1), dlon = toRad(lon2 - lon1);
  const a = Math.sin(dlat / 2) ** 2 + Math.cos(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.sin(dlon / 2) ** 2;
  return 6371 * 2 * Math.atan2(Math.sqrt(a), Math.sqrt(Math.max(0, 1 - a)));
}
function axRecord(e) {
  const b = axBucket(Math.floor(e.ts / 3600) * 3600, e.addon);
  b.last = Math.max(b.last, e.ts);
  if (e.kind === 'vdl2' && e.layer === 'link') { b.link += 1; return; }
  b.n += 1;
  if (e.freq_hz) {
    const k = String(Math.round(e.freq_hz));
    b.freq[k] = (b.freq[k] || 0) + 1;
    if (typeof e.sig_level === 'number') { const s = (b.lvl[k] ||= [0, 0]); s[0] += e.sig_level; s[1] += 1; }
  }
  const who = e.kind === 'sensor' ? `${e.model || '?'} #${e.device_id}` : String(e.registration || e.source || '');
  if (who && (who in b.who || Object.keys(b.who).length < 300)) { const w = (b.who[who] ||= [0, 0]); w[0] += 1; w[1] = Math.max(w[1], e.ts); }
  if (e.label) b.labels[e.label] = (b.labels[e.label] || 0) + 1;
  if (e.kind === 'text' || e.kind === 'sstv') {
    const mode = String(e.mode || '?');
    b.types[mode] = (b.types[mode] || 0) + 1;
  }
  if (e.kind === 'aprs') {
    const k = String(e.type || '?');
    b.types[k] = (b.types[k] || 0) + 1;
    if (e.lat != null && e.lon != null && Number.isFinite(+e.lat) && Number.isFinite(+e.lon)) {
      b.pos += 1;
      const loc = st && st.config && st.config.location;
      if (loc && (loc.home_lat || loc.home_lon)) {
        const km = Math.round(axHaversineKm(+loc.home_lat, +loc.home_lon, +e.lat, +e.lon) * 10) / 10;
        if (km > (b.dist || 0)) { b.dist = km; b.dist_who = String(e.source || ''); }
      }
    }
  }
  if (e.kind === 'sensor') {
    const s = (b.sensors[who] ||= { n: 0, first: e.ts, last: 0, vn: 0, vsum: 0, changes: 0 });
    s.n += 1; s.first = Math.min(s.first ?? e.ts, e.ts); s.last = Math.max(s.last, e.ts); s.cat = e.category || 'other';
    const main = (e.readings || []).find((x) => x.key === e.primary);
    if (main && typeof main.value === 'number') {
      s.pl = main.label; s.pu = main.unit;
      s.vmin = Math.min(s.vmin ?? main.value, main.value); s.vmax = Math.max(s.vmax ?? main.value, main.value);
      s.vn += 1; s.vsum += main.value;
      if (s.vfirstAt === undefined || e.ts < s.vfirstAt) { s.vfirst = main.value; s.vfirstAt = e.ts; }
      if (s.vlastAt === undefined || e.ts >= s.vlastAt) {
        if (s.vlast !== undefined && main.value !== s.vlast) s.changes = (s.changes || 0) + 1;
        s.vlast = main.value; s.vlastAt = e.ts;
      }
    }
    const batt = (e.fields || {}).battery_ok;
    if (batt !== undefined && batt !== null) s.batt = batt ? 1 : 0;
  }
}
function axSnapshot(days, sinceOpt = null, untilOpt = null) {
  const now = Date.now() / 1000;
  const lo = sinceOpt !== null ? sinceOpt : (days ? now - days * 86400 : 0);
  const hi = untilOpt !== null ? untilOpt : Infinity;
  const out = {};
  const dayOf = (h) => new Date(h * 1000).toISOString().slice(0, 10);
  const available = new Set();
  for (const hour of [...ax.hours.keys()].sort((a, b) => a - b)) {
    available.add(dayOf(hour));
    if (hour + 3600 <= lo || hour >= hi) continue;
    for (const [addon, b] of Object.entries(ax.hours.get(hour))) {
      const a = (out[addon] ||= { n: 0, link: 0, last: 0, timeline: [], who: {}, freq: {}, lvl: {}, labels: {}, types: {}, pos: 0, farthest: null, sensors: {} });
      a.n += b.n; a.link += b.link; a.last = Math.max(a.last, b.last); a.pos += b.pos;
      a.timeline.push([hour, b.n, b.link]);
      for (const [name, [n, last]] of Object.entries(b.who)) { const w = (a.who[name] ||= [0, 0]); w[0] += n; w[1] = Math.max(w[1], last); }
      for (const key of ['freq', 'labels', 'types']) for (const [k, n] of Object.entries(b[key])) a[key][k] = (a[key][k] || 0) + n;
      for (const [k, [s, n]] of Object.entries(b.lvl)) { const t = (a.lvl[k] ||= [0, 0]); t[0] += s; t[1] += n; }
      if (b.dist && (!a.farthest || b.dist > a.farthest.km)) a.farthest = { km: b.dist, who: b.dist_who || '' };
      for (const [name, s] of Object.entries(b.sensors)) {
        const t = (a.sensors[name] ||= { n: 0, vn: 0, vsum: 0, first: s.first ?? s.last, last: 0, changes: 0, series: [] });
        t.n += s.n; t.vn += s.vn; t.vsum += s.vsum;
        t.first = Math.min(t.first, s.first ?? s.last);
        t.last = Math.max(t.last, s.last);
        if (s.last >= (t.seenAt || 0)) { t.seenAt = s.last; for (const k of ['cat', 'pl', 'pu']) if (k in s) t[k] = s[k]; }
        if ('vmin' in s) {
          t.vmin = Math.min(t.vmin ?? s.vmin, s.vmin); t.vmax = Math.max(t.vmax ?? s.vmax, s.vmax);
          const vf = s.vfirst ?? s.vmin, vl = s.vlast ?? s.vmax;
          const vfa = s.vfirstAt ?? s.first ?? s.last, vla = s.vlastAt ?? s.last;
          if (t.vfirstAt === undefined || vfa < t.vfirstAt) { t.vfirst = vf; t.vfirstAt = vfa; }
          if (t.vlastAt === undefined || vla >= t.vlastAt) { t.vlast = vl; t.vlastAt = vla; }
          if (t.prevVlast !== undefined && vf !== t.prevVlast) t.changes += 1;
          t.changes += (s.changes || 0);
          t.prevVlast = vl;
          t.series.push([hour, vf, vl, s.vmin, s.vmax, s.n]);
        }
        if ('batt' in s && s.last >= (t.battAt || 0)) { t.batt = s.batt; t.battAt = s.last; }
      }
    }
  }
  for (const a of Object.values(out)) {
    a.distinct = Object.keys(a.who).length;
    a.who = Object.entries(a.who).sort((x, y) => y[1][0] - x[1][0]).slice(0, 60).map(([n, [c, last]]) => [n, c, last]);
    a.freq = Object.entries(a.freq).sort((x, y) => y[1] - x[1]).map(([f, n]) => [+f, n, a.lvl[f] ? Math.round((a.lvl[f][0] / a.lvl[f][1]) * 10) / 10 : null]);
    delete a.lvl;
    a.labels = Object.entries(a.labels).sort((x, y) => y[1] - x[1]).slice(0, 20);
    a.types = Object.entries(a.types).sort((x, y) => y[1] - x[1]);
    a.sensors = Object.entries(a.sensors).sort((x, y) => y[1].n - x[1].n).map(([device, s]) => {
      const span = s.last - (s.first ?? s.last);
      return {
        device, n: s.n, first: s.first ?? s.last, last: s.last, category: s.cat || 'other', label: s.pl || '', unit: s.pu || '',
        vmin: s.vmin ?? null, vmax: s.vmax ?? null, vavg: s.vn ? Math.round((s.vsum / s.vn) * 100) / 100 : null,
        vfirst: s.vfirst ?? null, vlast: s.vlast ?? null,
        vdelta: s.vfirst !== undefined && s.vlast !== undefined ? Math.round((s.vlast - s.vfirst) * 10000) / 10000 : null,
        changes: s.changes || 0, interval_s: s.n >= 2 && span > 0 ? Math.round((span / (s.n - 1)) * 10) / 10 : null,
        series: s.cat === 'meter' ? s.series : [], batt: s.batt ?? null,
      };
    });
  }
  return { days, days_available: available.size, addons: out };
}

// -- publishing, history ------------------------------------------------------------------------------------------------------
function axPublish(addon, pair, ts) {
  const [ev, summary] = pair;
  const e = { ...ev, addon, ts: Math.round(ts * 1000) / 1000, summary, id: ax.nextId++ };
  axRecord(e);
  const ring = e.kind === 'vdl2' && e.layer === 'link' ? ax.link : ax.ring;
  ring.push(e);
  if (ring.length > (ring === ax.ring ? 3000 : 600)) ring.shift();
  (ax.counts[addon] ||= { slots: 0, events: 0 }).events += 1;
  if (e.kind === 'aprs' || e.kind === 'acars') ax.counts[addon].slots = Math.max(ax.counts[addon].slots, Math.ceil(ax.counts[addon].events / 3));
  axNotify(e);
  return e;
}

// A week of past traffic and the last hours as messages, so Messages and Statistics have something to show from the first visit.
function axWmbusMeter(ts, originTs) {
  const base = (FX.addons.wmbus && FX.addons.wmbus[0]) || null;
  if (!base) return null;
  const ev = clone(base.event);
  const meters = (st.config.addons.options && st.config.addons.options.wmbusmeters && st.config.addons.options.wmbusmeters.meters) || [];
  const first = meters[0];
  if (first) {
    if (first.name) ev.model = first.name;
    if (first.id) ev.device_id = first.id;
  }
  ev.freq_hz = 868950000;
  // Realistic household water consumption: stepped ~0.005..0.025 m3 bursts during daytime hours.
  const elapsedHours = Math.max(0, (ts - originTs) / 3600);
  const day = Math.floor(elapsedHours / 24), h = elapsedHours % 24;
  const diurnal = h < 6 ? 0.0 : h < 9 ? (h - 6) * 0.015 : h < 18 ? 0.045 + (h - 9) * 0.004 : h < 22 ? 0.081 + (h - 18) * 0.012 : 0.129;
  const total = +(141.400 + day * 0.130 + diurnal).toFixed(3);
  const rTotal = (ev.readings || []).find((x) => x.key === 'total_m3');
  if (rTotal) rTotal.value = total;
  if (ev.fields) ev.fields.total_m3 = total;
  return [ev, `${ev.model} #${ev.device_id}: ${total.toFixed(3)} m³`];
}
const AX_RTL433_BANDS = { '433': [433.92], '868': [868.3], wmbus: [868.95], '315': [315.0], '345': [345.0], '915': [915.0], '433+868': [433.92, 868.3] };
function axLiveTuning(id) {
  const now = Date.now() / 1000;
  if (id === 'wmbusmeters') {
    return { active_freqs_hz: [868950000], all_freqs_hz: [868950000], center_hz: 868950000, window_index: 0, window_count: 1, hop_s: 0, next_hop_in_s: 0 };
  }
  if (id === 'vdl2') {
    const fs = (st.config.addons.vdl2_frequencies_hz || [136725000, 136975000]).map(Number);
    const center = fs.length ? Math.round((Math.min(...fs) + Math.max(...fs)) / 2) : 136975000;
    return { active_freqs_hz: fs, all_freqs_hz: fs, center_hz: center, window_index: 0, window_count: fs.length ? 1 : 0, hop_s: 0, next_hop_in_s: 0 };
  }
  const opts = (st.config.addons.options && st.config.addons.options.rtl_433) || {};
  const bands = Array.isArray(opts.bands) ? opts.bands : ['433'];
  const mhz = [];
  for (const b of bands) for (const f of (AX_RTL433_BANDS[b] || [])) if (!mhz.includes(f)) mhz.push(f);
  for (const tok of String(opts.custom_mhz || '').split(/[\s,;]+/).filter(Boolean)) {
    const f = Number(tok.replace(',', '.'));
    if (Number.isFinite(f) && f >= 10 && f <= 6000 && !mhz.includes(f)) mhz.push(f);
  }
  const allHz = (mhz.length ? mhz : [433.92]).map((f) => Math.round(f * 1e6)).sort((a, b) => a - b);
  // Group nearby channels within 75% of the active receiver's capture width into one simultaneous DDC window.
  const maxSpan = Math.max(1.8e6, (st.config.device.sample_rate_hz || 2.4e6) * 0.75);
  const wins = [];
  for (const f of allHz) {
    const w = wins[wins.length - 1];
    if (w && f - w[0] <= maxSpan) w.push(f);
    else wins.push([f]);
  }
  const hop = Math.max(5, Number(opts.hop_s) || 30);
  const elapsed = Math.max(0, now - (ax.since || now));
  const idx = wins.length > 1 ? Math.floor(elapsed / hop) % wins.length : 0;
  const active = wins[idx] || [];
  const center = active.length ? Math.round((active[0] + active[active.length - 1]) / 2) : 0;
  const rem = wins.length > 1 ? Math.max(0, Math.ceil(hop - (elapsed % hop))) : 0;
  return { active_freqs_hz: active, all_freqs_hz: allHz, center_hz: center, window_index: idx, window_count: wins.length, hop_s: hop, next_hop_in_s: rem };
}

function axSeed() {
  const now = Date.now() / 1000, r = axRng(20261116);
  const origin = Math.floor(now / 3600) * 3600 - AX_HISTORY_DAYS * 86400;
  ax.origin = origin;
  const traffic = (hour) => { const h = (hour / 3600) % 24; return 0.3 + 0.7 * Math.max(0, Math.sin((Math.PI * (h - 4)) / 16)); };
  const keepFrom = now - 3 * 3600;
  const add = (addon, pair, ts) => {     // history goes straight to the statistics; only the last hours become messages
    const e = { ...pair[0], addon, ts, summary: pair[1], id: 0 };
    axRecord(e);
    if (ts >= keepFrom && !(e.kind === 'vdl2' && e.layer === 'link')) { e.id = ax.nextId++; ax.ring.push(e); }
  };
  for (let t = origin; t < now; t += 3600) {
    const f = traffic(t), end = Math.min(t + 3600, now);
    const times = (perHour) => Array.from({ length: Math.round(perHour * f * (0.7 + r() * 0.6)) }, () => t + r() * (end - t)).sort((a, b) => a - b);
    times(16).forEach((ts) => add('acars', axAcars(r, ts), ts));
    times(22).forEach((ts) => add('aprs', axAprs(r), ts));
    times(50).forEach((ts) => add('vdl2', axVdl2(r, ts, 'acars'), ts));
    times(30).forEach((ts) => add('vdl2', axVdl2(r, ts, 'data'), ts));
    axBucket(t, 'vdl2').link += Math.round(260 * f * (0.7 + r() * 0.6));
    axBucket(t, 'vdl2').last = Math.max(axBucket(t, 'vdl2').last, end - 30);
    // rtl_433 ran at night (plus a recent run ending 10 minutes ago so Sensors appear in Messages' default 1-hour view)
    const hourOfDay = (t / 3600) % 24;
    const night = hourOfDay >= 22 || hourOfDay < 2, lastRun = t > now - 2 * 3600;
    const limit = Math.min(end, now - 600);
    if (night || lastRun) for (const dev of axSensors()) for (let ts = t + r() * dev.every; ts < limit; ts += dev.every * (0.85 + r() * 0.3)) add('rtl_433', axSensor(dev, r, ts), ts);
    // Home water meter (wM-Bus): a few readings per hour across the week so Statistics shows usage & hourly chart.
    for (let ts = t + 600 + r() * 300; ts < end; ts += 1800) {
      const m = axWmbusMeter(ts, origin);
      if (m) add('wmbusmeters', m, ts);
    }
  }
  // Seed a recent multi-block ACARS report (reassembled as 2 parts in Messages), plus sample TETRA and ham (CW/PSK) frames.
  const tRecent = now - 90;
  const partA = { kind: 'acars', mode: '2', registration: 'SP-XQA', flight: 'FS1204', ack: 'A', label: 'H1', block_id: '1', msg_no: 'C72A', crc_ok: true, mapping: 'normal', freq_hz: 131725000, text: '#CFB/WRN/ENG1 BLEED TEMP ADVISORY\n' };
  const partB = { kind: 'acars', mode: '2', registration: 'SP-XQA', flight: 'FS1204', ack: 'B', label: 'H1', block_id: '2', msg_no: 'C72B', crc_ok: true, mapping: 'normal', freq_hz: 131725000, text: '#CFBSTATUS NORMAL AFTER RESET' };
  add('acars', [partA, axAcarsSummary(partA)], tRecent);
  add('acars', [partB, axAcarsSummary(partB)], tRecent + 4);
  add('tetra', [{ kind: 'tetra', subtype: 'sysinfo', mcc: 260, mnc: 10, cc: 12, la: 4, encrypted: false, freq_hz: 392500000 }, 'SYSINFO · MCC 260 / MNC 10 · LA 4 · Clear'], now - 420);
  add('tetra', [{ kind: 'tetra', subtype: 'call', event: 'setup', timeslot: 2, gssi: 1040, issi: 260114, mcc: 260, mnc: 10, freq_hz: 392500000 }, 'Call setup · GSSI 1040 ← ISSI 260114 · TS 2'], now - 360);
  add('tetra', [{ kind: 'tetra', subtype: 'lip', timeslot: 3, src: 260114, dst: 260001, lat: 49.9125, lon: 21.8412, mcc: 260, mnc: 10, freq_hz: 392500000 }, 'LIP · 260114: 49.9125, 21.8412'], now - 310);
  add('cw', [{ kind: 'text', mode: 'CW', text: 'CQ CQ DE SP9XQA/P KN09uv PSE K', speed: 22, tone_hz: 700, quality: 0.92, freq_hz: 144050000 }, 'CW: CQ CQ DE SP9XQA/P KN09uv PSE K'], now - 540);
  add('psk', [{ kind: 'text', mode: 'PSK31', text: 'CQ DE SQ9XQB KO02lf 599', speed: 31.25, tone_hz: 1500, quality: 0.95, freq_hz: 14070000 }, 'PSK31: CQ DE SQ9XQB KO02lf 599'], now - 480);

  ax.ring.sort((a, b) => a.ts - b.ts);
  ax.ring.forEach((e) => { e.id = ax.nextId++; });
  ax.link = [];
}
const AX_HISTORY_DAYS = 7;

// -- running, new messages while on --------------------------------------------------------------------------------------------------
const axOn = (id) => st.config.addons.enabled.includes(id);
function axTick(now) {
  if (!ax.genAt) { ax.genAt = now; return; }
  const dt = Math.min(now - ax.genAt, 60);
  ax.genAt = now;
  if (dt <= 0) return;
  axSchedule();
  const r = Math.random;
  if (sim.running) {      // the built-in decoders hear only what the scanner stops on
    if (axOn('acars') && r() < dt / 40) axPublish('acars', axAcars(r, now), now);
    if (axOn('aprs') && r() < dt / 30) axPublish('aprs', axAprs(r), now);
  }
  if (ax.running === 'vdl2') {
    if (r() < dt / 14) axPublish('vdl2', axVdl2(r, now, 'acars'), now);
    if (r() < dt / 9) axPublish('vdl2', axVdl2(r, now, 'data'), now);
    if (r() < dt / 0.9) axPublish('vdl2', axVdl2(r, now, 'link'), now);
  }
  if (ax.running === 'rtl_433') {
    axSensors().forEach((dev, i) => {
      if (ax.next[i] === undefined) ax.next[i] = now + r() * Math.min(dev.every, 12);
      if (now >= ax.next[i]) { axPublish('rtl_433', axSensor(dev, r, now), now); ax.next[i] = now + dev.every * (0.85 + r() * 0.3); }
    });
    const rOpts = (st.config.addons.options && st.config.addons.options.rtl_433) || {};
    const wMeters = (st.config.addons.options && st.config.addons.options.wmbusmeters && st.config.addons.options.wmbusmeters.meters) || [];
    const hasWmbus = wMeters.length > 0 && ((Array.isArray(rOpts.bands) && rOpts.bands.includes('wmbus')) || /\b868[.,]95\b/.test(String(rOpts.custom_mhz || '')));
    if (hasWmbus && r() < dt / 18) {
      const m = axWmbusMeter(now, ax.origin || (now - 7 * 86400));
      if (m) axPublish('rtl_433', m, now);
    }
  }
  if (ax.running === 'wmbusmeters') {
    if (ax.next[0] === undefined) ax.next[0] = now + 2 + r() * 4;
    if (now >= ax.next[0]) {
      const m = axWmbusMeter(now, ax.origin || (now - 7 * 86400));
      if (m) axPublish('wmbusmeters', m, now);
      ax.next[0] = now + 8 + r() * 6;
    }
  }
}

function axRun(id, byTimer = false) {
  const spec = FX.addons.status.find((s) => s.id === id);
  if (!spec || spec.kind !== 'external') throw new Error('No such add-on');
  if (ax.running) throw new Error(tr('Another add-on is running - stop it first.'));
  if (id === 'wmbusmeters') {
    const meters = (st.config.addons.options && st.config.addons.options.wmbusmeters && st.config.addons.options.wmbusmeters.meters) || [];
    if (!meters.length) throw new Error(tr('Add at least one meter ID in wM-Bus meters settings first.'));
  }
  ax.resume = sim.running;
  if (sim.running) stopScanner();
  ax.running = id; ax.since = Date.now() / 1000; ax.next = []; ax.byTimer = byTimer;
  addLog(tr('{name} started - the scanner is paused while it runs.', { name: spec.name }));
}
function axStop(bySchedule = false) {
  if (!ax.running) return;
  if (ax.byTimer && !bySchedule) ax.suppressed = true;
  ax.running = null; ax.since = 0; ax.byTimer = false;
  if (ax.resume) { ax.resume = false; startScanner(); }
}
// A schedule entry can run an add-on instead of scanning.
function axSchedule() {
  const c = st.config;
  const wanted = c.schedule.enabled ? (activeIndices(c).map((i) => c.schedule.entries[i]).find((e) => e.addon) || {}).addon || '' : '';
  if (wanted && !ax.running && !ax.suppressed) { try { axRun(wanted, true); } catch { ax.suppressed = true; } }
  if (!wanted) ax.suppressed = false;
  if (ax.running && ax.byTimer && ax.running !== wanted) axStop(true);
}

const AX_EXT_BIN = { vdl2: '/usr/bin/dumpvdl2', rtl_433: '/usr/bin/rtl_433', wmbusmeters: '/usr/bin/wmbusmeters', tetra: 'falconsdr-tetra (demo)', sstv: 'falconsdr-ham (demo)', cw: 'falconsdr-ham (demo)', rtty: 'falconsdr-ham (demo)', psk: 'falconsdr-ham (demo)', nr_gtcrn: 'gtcrn_simple.onnx (demo)' };
function axStatus() {
  const a = st.config.addons;
  return FX.addons.status.map((s) => {
    const ext = s.kind === 'external';
    const opts = { ...s.options, ...(a.options[s.id] || {}) };
    if (s.id === 'wmbusmeters' && Array.isArray(opts.meters)) {
      opts.meters = opts.meters.map((m) => ({ ...m, key: m.key ? AX_MASK : '', key_set: !!m.key }));
    }
    const demods = s.demods ? { demods: a[AX_FIELD[s.id]].map((f) => hamDemod(s.id, opts, f)) } : {};
    const tetraExtra = s.id === 'tetra' ? { codec_path: a.paths.tetra_codec || '', codec_installed: false, codec_install: null } : {};
    return { ...s, ...demods, ...tetraExtra, summary: tr(s.summary), license: tr(s.license), enabled: a.enabled.includes(s.id), installed: true,
      program: AX_EXT_BIN[s.id] || (ext ? `/usr/bin/${s.id}` : ''),
      running: ax.running === s.id, frequencies: AX_FIELD[s.id] ? [...a[AX_FIELD[s.id]]] : [], receiver: a.receivers[s.id] ?? (ext ? 0 : -1),
      options: opts, path: a.paths[s.id] || '', extra_args: a.extra_args[s.id] || '', install_hint: '', managed: false,
      can_install: false, install: null, stats: { slots: 0, events: 0, ...(ax.counts[s.id] || {}) }, error: '' };
  });
}
const axResponse = () => ({ addons: axStatus(), running: ax.running || '' });

function axConfigure(id, patch) {
  const spec = FX.addons.status.find((s) => s.id === id);
  if (!spec) throw new Error('No such add-on');
  const a = st.config.addons;
  if ('enabled' in patch) a.enabled = [...a.enabled.filter((x) => x !== id), ...(patch.enabled ? [id] : [])];
  if ('frequencies' in patch && AX_FIELD[id]) a[AX_FIELD[id]] = [...new Set(patch.frequencies.map(Math.round).filter((f) => f >= 1e6 && f <= 6e9))].sort((x, y) => x - y);
  if ('options' in patch && spec.options && Object.keys(spec.options).length) {
    const known = Object.keys(spec.options), out = { ...(a.options[id] || {}) };
    const prevMeters = new Map(((out.meters) || []).map((m) => [String(m.id || '').toLowerCase(), m]));
    for (const [k, v] of Object.entries(patch.options)) {
      if (!known.includes(k)) continue;
      if (id === 'wmbusmeters' && k === 'meters' && Array.isArray(v)) {
        const seen = new Set();
        const cleaned = [];
        for (const m of v) {
          const mid = String(m.id || '').trim().toLowerCase();
          if (!/^[0-9a-f]{4,16}$/.test(mid)) throw new Error('Meter ID must be 4-16 hex characters.');
          if (seen.has(mid)) throw new Error(`Duplicate meter ID: ${mid}`);
          seen.add(mid);
          const drv = String(m.driver || 'auto').trim() || 'auto';
          if (!/^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$/.test(drv)) throw new Error(`Invalid driver: ${drv}`);
          const prev = prevMeters.get(mid);
          const rawKey = String(m.key || '').trim();
          let key = '';
          if (rawKey === AX_MASK) {
            if (!prev || !prev.key) throw new Error('Enter the 32-hex AES key (or leave empty).');
            key = prev.key;
          } else if (rawKey && rawKey.toUpperCase() !== 'NOKEY') {
            if (!/^[0-9a-fA-F]{32}$/.test(rawKey)) throw new Error('AES key must be 32 hex characters (or empty).');
            key = rawKey.toLowerCase();
          }
          cleaned.push({ name: String(m.name || '').replace(/^-+/, '').trim() || 'Meter', id: mid, driver: drv, key });
        }
        out[k] = cleaned;
      } else {
        out[k] = v;
      }
    }
    a.options = { ...a.options, [id]: out };
  }
  if ('receiver' in patch) a.receivers = { ...a.receivers, [id]: +patch.receiver };
  if ('path' in patch) a.paths = { ...a.paths, [id]: String(patch.path).trim() };
  if ('codec_path' in patch && id === 'tetra') a.paths = { ...a.paths, tetra_codec: String(patch.codec_path).trim() };
  if ('extra_args' in patch) a.extra_args = { ...a.extra_args, [id]: String(patch.extra_args).trim() };
  if ('listen_to_data' in patch) a.listen_to_data = !!patch.listen_to_data;
  save();
}

function axSince(after, addon) {
  return [...ax.ring, ...ax.link].filter((e) => e.id > after && (!addon || e.addon === addon)).sort((a, b) => a.id - b.id).slice(-500);
}

// -- notifications: rules are checked like the app's (notifier.py) against simulated messages, recordings and transcripts,
// but nothing ever leaves the browser -----------------------------------------------------------------------------------------
const AX_MASK = '••••••••', AX_SECRETS = ['token', 'password', 'header_value', 'secret'];
const AX_SPEECH = 0.5, AX_NOT_HERE = () => tr('Not available in the online demo - download FalconSDR to use it.');
const axBase = () => (self.registration ? self.registration.scope : location.origin).replace(/\/$/, '');
const axMhz = (hz) => { const s = (hz / 1e6).toFixed(4); return s.endsWith('0') ? s.slice(0, -1) : s; };
const axPlace = (hz, name) => (name ? `${name} · ${axMhz(hz)} MHz` : `${axMhz(hz)} MHz`);
// Rules saved by an older demo: one freq_mhz, and an example's "(set it below)" left in the name (notifier.clean_rule).
const axRule = (r) => ({ folder: '', speech_only: false, min_duration_s: 0, attach_audio: false, transcript_wait_s: 0, importance: 'normal', delivery: 'now',
  event: 'receiver_lost', also_back: true, disk_gb: 5, ...r, freqs: Array.isArray(r.freqs) ? r.freqs : r.freq_mhz ? [+r.freq_mhz] : [],
  name: String(r.name || '').replace(/\s*\([^)]*(?:below|poniżej)\)\s*$/, '') });
const axOptions = () => ({ quiet: false, quiet_from: '22:00', quiet_to: '07:00', quiet_mode: 'silent', link: 'auto', link_url: '', digest_at: '08:00', ...(st.config.notify.options || {}) });
const axNotifyMasked = (channels) => channels.map((c) => ({ ...c, settings: Object.fromEntries(Object.entries(c.settings).map(([k, v]) => [k, AX_SECRETS.includes(k) && v ? AX_MASK : v])) }));
function axFolders() {
  const out = {};
  for (const c of st.channels) if (c.folder) (out[c.folder] ||= []).push(c.freq_hz);
  return out;
}
function axCounts() {
  const day = new Date().toDateString();
  return Object.fromEntries(Object.entries(ax.ncounts).filter(([, c]) => c.day === day).map(([id, c]) => [id, { matched: c.matched, sent: c.sent }]));
}
const axNotifyState = () => ({ enabled: st.config.notify.enabled, channels: axNotifyMasked(st.config.notify.channels), rules: st.config.notify.rules.map(axRule),
  recent: ax.notices.slice(-30), options: axOptions(), counts: axCounts(), link_auto: { url: axBase(), label: tr('Listen in FalconSDR'), mode: 'server' },
  folders: Object.keys(axFolders()).sort((a, b) => a.toLowerCase().localeCompare(b.toLowerCase())),
  transcription: !!st.config.transcription.enabled, transcriber_online: !!(st.config.transcription.enabled && st.worker.transcribe) });
function axNotifySave(body) {
  const n = st.config.notify, old = Object.fromEntries(n.channels.map((c) => [c.id, c]));
  const rnd = () => Math.random().toString(16).slice(2, 10);
  n.channels = (body.channels || []).slice(0, 20).map((c) => ({ ...c, id: c.id || rnd(), settings: Object.fromEntries(Object.entries(c.settings || {}).map(([k, v]) => [k, v === AX_MASK && old[c.id] ? old[c.id].settings[k] : v])) }));
  const ids = new Set(n.channels.map((c) => c.id));
  n.rules = (body.rules || []).slice(0, 50).map((r) => axRule({ ...r, id: r.id || rnd(), channels: (r.channels || []).filter((id) => ids.has(id)), cooldown_s: Math.min(86400, Math.max(30, +r.cooldown_s || 300)) }));
  n.enabled = !!body.enabled;
  if (body.options && typeof body.options === 'object') n.options = { ...body.options };
  save();
  return axNotifyState();
}
function axFreqOk(rule, hz) {
  const targets = rule.freqs.map((f) => f * 1e6);
  if (rule.folder) targets.push(...(axFolders()[rule.folder] || []));
  else if (!targets.length) return true;
  return targets.some((f) => Math.abs(hz - f) <= 4200);
}
const axWho = (e) => String(e.registration || e.source || e.model || e.name || e.freq_hz || '');
function axMatches(rule, source, e) {
  if (rule.source !== source) return false;
  if (source === 'message' && rule.addons.length && !rule.addons.includes(e.addon)) return false;
  if (!axFreqOk(rule, e.freq_hz || 0)) return false;
  if (source === 'message' || source === 'transcript') {
    const text = source === 'message' ? [e.summary, e.text, e.registration, e.flight, e.source, e.model, e.label, e.src, e.dst].filter(Boolean).join(' ').toLowerCase() : String(e.text || '').toLowerCase();
    const words = (rule.text_any || '').toLowerCase().split(',').map((w) => w.trim()).filter(Boolean);
    if (words.length && !words.some((w) => text.includes(w))) return false;
  }
  if (source === 'message') {
    if (rule.who && !`${e.registration || ''} ${e.flight || ''} ${e.source || ''} ${e.model || ''} #${e.device_id} ${e.src || ''}`.toLowerCase().includes(rule.who.toLowerCase())) return false;
    if (rule.label && e.label !== rule.label) return false;
    if (rule.metric) {
      const v = e.kind === 'sensor' ? (e.fields || {})[rule.metric] : undefined;
      if (typeof v !== 'number' || !(rule.op === '<' ? v < rule.value : v > rule.value)) return false;
    }
  }
  if (source === 'recording') {
    if (rule.min_duration_s && (e.duration || 0) < rule.min_duration_s) return false;
    if (rule.speech_only && (e.speech || 0) < AX_SPEECH) return false;
  }
  return true;
}
// A demo recording as the notifier sees it: speech = a recording made of voice clips (the app measures it).
function axRecEvent(e) {
  const name = lookupName(e.f);
  const spoken = e.transcript && ['ok', 'low_confidence'].includes(e.transcript.status) ? e.transcript.text : '';
  return { freq_hz: e.f, name, rel: e.id, duration: e.samples / RATE, speech: speechOf(e), transcript: spoken, summary: axPlace(e.f, name) };
}
function axCount(id, matched, sent) {
  const day = new Date().toDateString();
  const c = ax.ncounts[id] && ax.ncounts[id].day === day ? ax.ncounts[id] : (ax.ncounts[id] = { day, matched: 0, sent: 0 });
  c.matched += matched;
  c.sent += sent;
}
function axQuiet(o) {
  if (!o.quiet) return false;
  const d = new Date(), now = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  return o.quiet_from <= o.quiet_to ? o.quiet_from <= now && now < o.quiet_to : now >= o.quiet_from || now < o.quiet_to;
}
function axDispatch(source, e) {
  const n = st.config.notify;
  if (!n.enabled) return;
  for (const rule of n.rules.map(axRule)) {
    if (!rule.enabled || !axMatches(rule, source, e)) continue;
    axCount(rule.id, 1, 0);
    if (rule.delivery !== 'now') continue;                 // counted for the hourly/daily summary, which the demo does not send
    const key = `${rule.id}|${axWho(e)}`;
    if ((ax.cool.get(key) || 0) + rule.cooldown_s * 1000 > Date.now()) continue;
    ax.cool.set(key, Date.now());
    if (source === 'recording' && rule.transcript_wait_s && !e.transcript && st.config.transcription.enabled && st.worker.transcribe) {
      ax.waits.push({ rule, e: { ...e }, until: Date.now() + rule.transcript_wait_s * 1000 });
      continue;
    }
    axFire(rule, source, { ...e });
  }
}
function axFire(rule, source, e) {
  let message = String(e.summary || e.text || '').slice(0, 500);
  if (source === 'recording' && e.duration) message += ` · ${Math.round(e.duration)} s`;
  if (e.transcript) message += `\n${tr('Transcript')}: ${String(e.transcript).slice(0, 600)}`;
  else if (source === 'recording' && rule.transcript_wait_s && e.waited) message += `\n${tr('(no transcript in time)')}`;
  const o = axOptions();
  const skip = rule.importance !== 'high' && axQuiet(o) && o.quiet_mode === 'skip';
  const base = o.link === 'off' ? '' : o.link === 'custom' && o.link_url ? o.link_url : axBase();
  const link = base && base + (source !== 'message' && e.rel ? `/#/recordings?play=${encodeURIComponent(e.rel)}` : source === 'message' ? '/#/messages' : '/#/listen');
  const results = skip ? {} : Object.fromEntries(st.config.notify.channels.filter((c) => rule.channels.includes(c.id) && c.enabled).map((c) => [c.name, `error: ${AX_NOT_HERE()}`]));
  ax.notices.push({ id: ++ax.seq, ts: Math.round(Date.now()) / 1000, rule: rule.name, rule_id: rule.id, title: rule.name, message, source, link,
    audio: !!(rule.attach_audio && source !== 'message'), quiet: skip, results });
  if (ax.notices.length > 100) ax.notices.shift();
  if (!skip) axCount(rule.id, 0, 1);
}
const axNotify = (e) => axDispatch('message', e);
function axRecorded(entry) {
  if (entry.f) axDispatch('recording', axRecEvent(entry));
}
// A finished transcription releases the notices waiting for it and is an event of its own for transcript rules.
function axTranscribed(entry) {
  const ev = axRecEvent(entry);
  ax.waits = ax.waits.filter((w) => {
    if (w.e.rel !== entry.id) return true;
    axFire(w.rule, 'recording', { ...w.e, transcript: ev.transcript });
    return false;
  });
  if (ev.transcript) axDispatch('transcript', { ...ev, text: ev.transcript, summary: `${ev.summary}: ${ev.transcript.slice(0, 200)}` });
}
function axExpireWaits() {
  const now = Date.now();
  ax.waits = ax.waits.filter((w) => (w.until > now ? true : (axFire(w.rule, 'recording', { ...w.e, waited: true }), false)));
}
// "Try it on the last 24 hours": notifier.preview() over the simulated messages and the demo's recordings.
function axPreview(raw) {
  const rule = axRule({ ...raw, enabled: true, addons: raw.addons || [], cooldown_s: Math.min(86400, Math.max(30, +raw.cooldown_s || 300)) });
  const since = Date.now() / 1000 - 86400;
  let hist;
  if (rule.source === 'message') hist = ax.ring.filter((e) => e.ts >= since).map((e) => [e.ts, e]);
  else if (rule.source === 'recording' || rule.source === 'transcript') {
    hist = st.library.filter((e) => e.f && e.ts / 1000 >= since).map((e) => [e.ts / 1000, axRecEvent(e)]);
    if (rule.source === 'transcript') hist = hist.filter(([, e]) => e.transcript).map(([ts, e]) => [ts, { ...e, text: e.transcript, summary: `${e.summary}: ${e.transcript.slice(0, 200)}` }]);
  } else return { available: false, hours: 24 };
  hist.sort((a, b) => a[0] - b[0]);
  let matched = 0, sent = 0;
  const examples = [], last = new Map(), minute = [];
  for (const [ts, e] of hist) {
    if (!axMatches(rule, rule.source, e)) continue;
    matched += 1;
    const key = axWho(e);
    while (minute.length && ts - minute[0] > 60) minute.shift();
    if (ts - (last.has(key) ? last.get(key) : -1e12) < rule.cooldown_s || minute.length >= 6) continue;
    last.set(key, ts);
    minute.push(ts);
    sent += 1;
    examples.push({ ts, text: String(e.summary || e.text || '').slice(0, 160), rel: e.rel || '' });
  }
  return { available: true, hours: 24, events: hist.length, matched, sent: rule.delivery === 'now' ? sent : 0, examples: examples.slice(-5).reverse() };
}

function axStatsCsv(q) {
  const days = +(q.get('days') || 7);
  const since = q.get('since') ? +q.get('since') : null;
  const until = q.get('until') ? +q.get('until') : null;
  const addon = q.get('addon') || '';
  const utc = q.get('utc') === '1';
  const snap = axSnapshot(days, since, until);
  const chosen = addon ? (snap.addons[addon] ? { [addon]: snap.addons[addon] } : {}) : snap.addons;
  const hourly = (since !== null && until !== null && Math.abs(until - since) <= 2 * 86400) || (since === null && until === null && days > 0 && days <= 2);
  const fmtTs = (ts) => fmtCsvTs(ts ? ts * 1000 : 0, utc);
  const slotKey = (hr) => {
    const full = fmtCsvTs(hr * 1000, utc);
    return hourly ? `${full.slice(0, 10)}T${full.slice(11, 13)}` : full.slice(0, 10);
  };
  const rows = [['addon', 'section', 'key', 'label', 'count', 'unit', 'min', 'avg', 'max', 'delta', 'changes', 'last_heard']];
  for (const aid of Object.keys(chosen).sort()) {
    const a = chosen[aid];
    rows.push([aid, 'summary', 'total', '', a.n, '', '', '', '', '', '', fmtTs(a.last)]);
    if (a.link) rows.push([aid, 'summary', 'link', '', a.link, '', '', '', '', '', '', '']);
    if (a.distinct) rows.push([aid, 'summary', 'distinct', '', a.distinct, '', '', '', '', '', '', '']);
    const buckets = new Map();
    for (const [hr, n] of a.timeline) { const k = slotKey(hr); buckets.set(k, (buckets.get(k) || 0) + n); }
    for (const k of [...buckets.keys()].sort()) rows.push([aid, 'timeline', k, hourly ? 'hour' : 'day', buckets.get(k), '', '', '', '', '', '', '']);
    for (const [hz, n, lvl] of a.freq) rows.push([aid, 'frequency', (hz / 1e6).toFixed(4), lvl !== null ? `${lvl} dB` : '', n, 'MHz', '', '', '', '', '', '']);
    for (const [nm, c, last] of a.who) rows.push([aid, 'who', csvSafe(nm), '', c, '', '', '', '', '', '', fmtTs(last)]);
    for (const s of a.sensors) rows.push([aid, 'sensor', csvSafe(s.device), csvSafe(s.label || s.category), s.n, csvSafe(s.unit), s.vmin ?? '', s.vavg ?? '', s.vmax ?? '', s.vdelta ?? '', s.changes, fmtTs(s.last)]);
  }
  return csvResponse(rows, addon ? `falconsdr-demo-addon-stats-${addon}.csv` : 'falconsdr-demo-addon-stats.csv');
}

// What every receiver does now, for the Schedule page.
function axScheduleNow() {
  const c = st.config;
  if (!c.schedule.enabled) return [];
  const devs = 1 + (c.device.extra_devices || []).length;
  const idx = activeIndices(c);
  const entries = idx.map((i) => c.schedule.entries[i]).filter(Boolean);
  const names = entries.map((e) => e.name || `${e.start}–${e.end}`);
  const decoders = [...new Set(entries.flatMap((e) => e.decoders || []))];
  const [selBands, selMem] = scanSelection(c);
  const bands = selBands.map((b) => b.label);
  return Array.from({ length: devs }, (_, k) => {
    const addon = ax.running && k === 0 ? ax.running : '';
    const memory = !addon && !!selMem;
    return { receiver: k, addon, by_schedule: !!(addon && ax.byTimer), scanning: !addon && !!(bands.length || memory || decoders.length), memory, decoders: addon ? [] : decoders, bands: addon ? [] : bands, entries: names };
  });
}

// Minimal stored-only ZIP builder for multi-file downloads in the online demo.
const zipJobs = new Map();
const CRC_TABLE = (() => {
  const t = new Uint32Array(256);
  for (let i = 0; i < 256; i++) {
    let c = i;
    for (let k = 0; k < 8; k++) c = (c & 1) ? (0xedb88320 ^ (c >>> 1)) : (c >>> 1);
    t[i] = c >>> 0;
  }
  return t;
})();
function crc32(bytes) {
  let c = 0xffffffff;
  for (let i = 0; i < bytes.length; i++) c = CRC_TABLE[(c ^ bytes[i]) & 0xff] ^ (c >>> 8);
  return (c ^ 0xffffffff) >>> 0;
}
function buildZip(entries) {
  const enc = new TextEncoder();
  const locals = [];
  const centrals = [];
  let offset = 0;
  for (const { name, data } of entries) {
    const nb = enc.encode(name);
    const crc = crc32(data);
    const lh = new ArrayBuffer(30 + nb.length);
    const lv = new DataView(lh);
    lv.setUint32(0, 0x04034b50, true); lv.setUint16(4, 20, true);
    lv.setUint32(14, crc, true); lv.setUint32(18, data.length, true); lv.setUint32(22, data.length, true);
    lv.setUint16(26, nb.length, true);
    new Uint8Array(lh, 30).set(nb);
    locals.push(new Uint8Array(lh), data);
    const ch = new ArrayBuffer(46 + nb.length);
    const cv = new DataView(ch);
    cv.setUint32(0, 0x02014b50, true); cv.setUint16(4, 20, true); cv.setUint16(6, 20, true);
    cv.setUint32(16, crc, true); cv.setUint32(20, data.length, true); cv.setUint32(24, data.length, true);
    cv.setUint16(28, nb.length, true); cv.setUint32(42, offset, true);
    new Uint8Array(ch, 46).set(nb);
    centrals.push(new Uint8Array(ch));
    offset += 30 + nb.length + data.length;
  }
  const cdSize = centrals.reduce((a, b) => a + b.length, 0);
  const eocd = new ArrayBuffer(22);
  const ev = new DataView(eocd);
  ev.setUint32(0, 0x06054b50, true);
  ev.setUint16(8, entries.length, true); ev.setUint16(10, entries.length, true);
  ev.setUint32(12, cdSize, true); ev.setUint32(16, offset, true);
  const out = new Uint8Array(offset + cdSize + 22);
  let pos = 0;
  for (const p of [...locals, ...centrals, new Uint8Array(eocd)]) { out.set(p, pos); pos += p.length; }
  return out;
}

// ------------------------------------------------------------------ routes
async function body(req) { try { return await req.json(); } catch { return {}; } }

const ROUTES = {
  'GET /api/session': () => ({ authenticated: true, mode: 'local', remote: '' }),
  'GET /api/i18n': (req, q) => {
    const want = (q.get('lang') || 'en').slice(0, 2).toLowerCase();
    uiLang = FX.i18n[want] ? want : 'en';
    const lang = currentLang();
    // Band names were stored translated (like the app does) - follow a language switch.
    for (const b of st.config.bands) {
      const p = FX.presets.find((x) => [x.label, ...Object.values(FX.i18n).map((c) => c[x.label])].includes(b.label));
      if (p) b.label = tr(p.label);
    }
    return { lang, catalog: FX.i18n[lang] || {} };
  },
  'POST /api/login': () => ({ ok: true }),
  'POST /api/logout': () => ({ ok: true }),
  'GET /api/live': (req, q) => live(+(q.get('since_log') || 0), q.has('receiver') ? +q.get('receiver') : null),
  'GET /api/audio': (req, q) => audioStream(req, q),
  'POST /api/scanner/start': () => { startScanner(); return live(); },
  'POST /api/scanner/stop': () => { stopScanner(); return live(); },
  'POST /api/scanner/skip': () => { skip(false); return live(); },
  'POST /api/scanner/blacklist': () => { skip(true); return live(); },
  'POST /api/scanner/hold': async (req) => {
    if (!sim.running) throw new Error(tr('Scanner is not running'));
    const b = await body(req), on = !!b.enabled, auto = !!b.auto;
    const target = b.receiver !== undefined && b.receiver !== null ? sim.tuners[+b.receiver] : shownTuner();
    if (on) {
      if (target) {
        if (!target.hold) target.holdAuto = auto;
        else if (!auto) target.holdAuto = false;
        target.hold = true;
      }
    } else if (b.receiver !== undefined && b.receiver !== null) {
      if (target && (!auto || target.holdAuto)) { target.hold = false; target.holdAuto = false; }
    } else {
      sim.tuners.forEach((T) => { T.hold = false; T.holdAuto = false; });
    }
    return live();
  },
  'POST /api/scanner/manual_record': async (req) => {
    if (!sim.running) throw new Error(tr('Scanner is not running'));
    const on = !!(await body(req)).enabled;
    if (on && !sim.manual) {
      sim.manual = { start: Date.now(), parts: [], keys: new Set(), firstF: 0 };
      const slot = sim.slots.get(sim.primary), p = slot && slot.src.conv && srcState(slot.src).playing;
      if (p) { addPart(sim.manual, p); sim.manual.firstF = slot.f; }
    }
    else if (!on && sim.manual) stopManual();
    return live();
  },
  'POST /api/scanner/raw_iq': async (req) => {
    if (!sim.running) throw new Error(tr('Scanner is not running'));
    sim.rawIq = !!(await body(req)).enabled;
    return live();
  },
  'POST /api/scanner/solo': async (req) => {
    const b = (await body(req)).band;
    sim.solo = b === null || b === undefined ? null : +b;
    if (sim.running) rebuild(false);
    return live();
  },
  'GET /api/addons': () => axResponse(),
  'GET /api/addons/events': (req, q) => ({ events: axSince(+(q.get('since') || 0), q.get('addon') || '') }),
  'GET /api/addons/stats': (req, q) => axSnapshot(+(q.get('days') || 7), q.get('since') ? +q.get('since') : null, q.get('until') ? +q.get('until') : null),
  'GET /api/addons/stats/csv': (req, q) => axStatsCsv(q),
  'GET /api/addons/protocols': () => ({ protocols: AX_PROTOCOLS }),
  'GET /api/addons/wmbus-drivers': () => ({ drivers: [{ name: 'auto', type: 'AutoMeter' }, { name: 'apator162', type: 'WaterMeter' }, { name: 'izar', type: 'WaterMeter' }] }),
  'GET /api/addons/metrics': () => ({ metrics: FX.addons.metrics }),
  'POST /api/addons/configure': async (req) => { const b = await body(req); axConfigure(String(b.id || ''), b); return axResponse(); },
  'POST /api/addons/run': async (req) => { axRun(String((await body(req)).id || '')); return axResponse(); },
  'POST /api/addons/stop': () => { axStop(); return axResponse(); },
  'GET /api/addons/live': () => ({ decoders: [] }),
  'GET /api/addons/pictures': () => ({ pictures: [] }),
  'POST /api/addons/delete-pictures': notInDemo,
  'POST /api/addons/install': notInDemo,
  'POST /api/addons/uninstall': notInDemo,
  'GET /api/notify': () => axNotifyState(),
  'GET /api/notify/recent': (req, q) => ({ items: ax.notices.filter((n) => n.id > +(q.get('since') || 0)) }),
  'POST /api/notify/save': async (req) => axNotifySave(await body(req)),
  'POST /api/notify/test': () => ({ error: tr('Not available in the online demo - download FalconSDR to use it.') }),
  'POST /api/notify/preview': async (req) => axPreview((await body(req)).rule || {}),
  'GET /api/settings': () => settings(),
  'GET /api/health': () => health(),
  'GET /api/probe': () => probeState(),
  'POST /api/probe': () => startProbe(),
  'GET /api/updates': () => updatesStatus(),
  'POST /api/updates/check': () => updatesStatus(),
  'POST /api/updates/install': notInDemo,
  'POST /api/config': async (req) => {
    const patch = await body(req);
    mergePatch(st.config, patch);
    if (sim.running && ['bands', 'memory_list_enabled', 'schedule', 'device', 'memory_channel_bandwidth_hz'].some((k) => k in patch)) rebuild(false);
    if ('language' in patch) await saveNow();
    else save();
    return { ok: true };
  },
  'PUT /api/channels': async (req) => { st.channels = await body(req); if (sim.running) rebuild(false); save(); return { ok: true }; },
  'PUT /api/blacklist': async (req) => {
    st.blacklist = (await body(req)).map((d) => ({
      freq_hz: +d.freq_hz, margin_hz: +(d.margin_hz ?? 5000), label: String(d.label || ''),
      date_added: String(d.date_added || ''), enabled: d.enabled !== false, folder: String(d.folder || ''),
    }));
    if (sim.running) rebuild(false);
    save();
    return { ok: true };
  },
  'POST /api/presets/save': async (req) => {
    const d = await body(req);
    const p = { id: d.id || presetId(d.label), label: d.label, tooltip: d.tooltip || '', start_hz: +d.start_hz, stop_hz: +d.stop_hz, step_hz: +d.step_hz, modulation: d.modulation || 'AM', user: true };
    const i = st.presets.findIndex((x) => x.id === p.id);
    if (i >= 0) st.presets[i] = p; else st.presets.push(p);
    save();
    return p;
  },
  'POST /api/presets/delete': async (req) => { const { id } = await body(req); st.presets = st.presets.filter((p) => p.id !== id); save(); return { ok: true }; },
  'POST /api/presets/import': async (req) => {
    const list = await body(req);
    if (!Array.isArray(list)) throw new Error('Expected a list of presets');
    for (const d of list) st.presets.push({ ...d, id: st.presets.some((p) => p.id === d.id) || !d.id ? presetId(d.label) : d.id, user: true });
    save();
    return { count: list.length };
  },
  'POST /api/disclaimer': async (req) => {
    const { kind, lang } = await body(req);
    const seen = st.config.legal_disclaimer[`${kind}_seen_languages`];
    if (seen && !seen.includes(lang)) seen.push(lang);
    save();
    return { ok: true };
  },
  'POST /api/reset': () => {
    const keep = st.config.legal_disclaimer;
    st.config = defaultConfig();
    st.config.legal_disclaimer = keep;
    if (sim.running) rebuild(false);
    save();
    return { ok: true };
  },
  'GET /api/backup': notInDemo,
  'POST /api/backup/restore': notInDemo,
  'POST /api/access': notInDemo,
  'POST /api/quit': notInDemo,
  'POST /api/autostart': notInDemo,
  'GET /api/digital': () => ({ installed: false, running: false, log: [], error: '', hint: '' }),
  'POST /api/digital/install': notInDemo,
  'POST /api/digital/uninstall': notInDemo,
  'POST /api/client/connect': notInDemo,
  'GET /api/library': (req, q) => query(q),
  'GET /api/library/ids': (req, q) => select(q).map((e) => e.id),
  'GET /api/library/item': (req, q) => { const e = st.library.find((x) => x.id === q.get('id')); if (!e) throw new Error('No such recording'); return item(e); },
  'GET /api/library/facets': () => facets(),
  'GET /api/library/csv': (req, q) => libraryCsv(q),
  'GET /api/library/stats': (req, q) => stats(q),
  'GET /api/library/stats/csv': (req, q) => statsCsv(q),
  'POST /api/library/note': async (req) => {
    const b = await body(req), e = st.library.find((x) => x.id === b.id);
    if (!e) throw new Error('No such recording');
    e.note = String(b.note || '').slice(0, 500);
    save();
    return { ok: true, note: e.note };
  },
  'GET /api/library/storage': () => {
    const lib = st.library;
    return {
      root: st.config.recording.output_dir, count: lib.length, bytes: lib.reduce((a, e) => a + sizeOf(e), 0),
      oldest: lib.length ? iso(Math.min(...lib.map((e) => e.ts))) : null, mirrored: 0, favorites: lib.filter((e) => e.favorite).length,
      total: 256e9, free: 180e9, retention_pending: 0, retention_bytes: 0,
    };
  },
  'GET /api/dirs': (req, q) => {
    const path = q.get('path') || '/home/demo';
    const kids = { '/': ['home'], '/home': ['demo'], '/home/demo': ['FalconSDR', 'Music'], '/home/demo/FalconSDR': ['recordings'] }[path] || [];
    return { path, parent: path === '/' ? null : path.replace(/\/[^/]+$/, '') || '/', dirs: kids.map((n) => ({ name: n, path: `${path === '/' ? '' : path}/${n}` })), roots: ['/'] };
  },
  'POST /api/library/delete': async (req) => {
    const ids = new Set((await body(req)).ids);
    const before = st.library.length;
    st.library = st.library.filter((e) => !ids.has(e.id));
    save();
    return { deleted: before - st.library.length };
  },
  'POST /api/library/retention': () => ({ deleted: 0 }),
  'POST /api/library/favorite': async (req) => {
    const b = await body(req), ids = new Set(b.ids);
    st.library.forEach((e) => { if (ids.has(e.id)) e.favorite = b.favorite !== false; });
    save();
    return { ok: true };
  },
  'POST /api/library/favorite_state': async (req) => {
    const ids = new Set((await body(req)).ids || []);
    const matched = st.library.filter((e) => ids.has(e.id));
    return { count: matched.length, favorites: matched.filter((e) => e.favorite).length };
  },
  'POST /api/library/zip': async (req) => {
    const ids = new Set((await body(req)).ids || []);
    const matched = st.library.filter((e) => ids.has(e.id));
    if (!matched.length) throw new Error('No recordings selected');
    const token = Math.random().toString(16).slice(2) + Date.now().toString(16);
    if (zipJobs.size > 8) zipJobs.clear();
    zipJobs.set(token, matched.map((e) => e.id));
    return { token, count: matched.length, bytes: matched.reduce((a, e) => a + sizeOf(e), 0) };
  },
  'GET /api/library/zip': async (req, q) => {
    const ids = zipJobs.get(q.get('token') || '');
    if (!ids) return fail(404, 'Not found');
    zipJobs.delete(q.get('token'));
    const entries = [];
    for (const id of ids) {
      const e = st.library.find((x) => x.id === id);
      if (e) entries.push({ name: e.id.split('/').pop(), data: await wavOf(e) });
    }
    const zip = buildZip(entries);
    return new Response(zip, { headers: { 'Content-Type': 'application/zip', 'Content-Disposition': 'attachment; filename="falconsdr-recordings.zip"', 'Content-Length': String(zip.length) } });
  },
  'POST /api/library/transcript': async (req) => {
    const b = await body(req), e = st.library.find((x) => x.id === b.id);
    if (e) { e.transcript = { ...(e.transcript || transcriptFor(e)), text: String(b.text || ''), status: 'ok' }; save(); }
    return { ok: true };
  },
  'POST /api/library/transcribe': async (req) => {
    const b = await body(req), ids = new Set(b.ids);
    st.library.forEach((e) => { if (ids.has(e.id)) { e.transcript = null; e.lang = b.language || null; e.queuedAt = Date.now(); } });
    save();
    return { ok: true };
  },
  'GET /api/recording/peaks': (req, q) => peaks(q),
  'GET /api/workers': () => ({
    workers: [{
      name: 'demo-pc', online: true,
      info: { embedded: true, status: st.library.some((e) => e.queuedAt) ? 'transcribing' : 'idle', installed: true, gpu: '', log: ['connected'], local_only: 0, mirror_root: '', last_seen: Date.now() / 1000 },
      settings: st.worker,
    }],
    pending: st.library.filter((e) => e.queuedAt).length,
  }),
  'POST /api/workers/update': async (req) => { Object.assign(st.worker, (await body(req)).settings || {}); save(); return { ok: true }; },
  'POST /api/workers/command': () => ({ ok: true }),
  'POST /api/workers/forget': () => ({ ok: true }),
};

async function handle(req, url) {
  if (!ready && url.pathname === '/api/i18n') uiLang = (url.searchParams.get('lang') || 'en').slice(0, 2).toLowerCase();
  await init();
  if (url.pathname === '/api/recording') return recording(req, url.searchParams);
  if (url.pathname === '/api/demo/reset') {
    axStop(true);
    stopScanner();
    st = freshState();
    log.length = 0;
    wavCache.clear();
    zipJobs.clear();
    ax.ring.length = 0;
    ax.link.length = 0;
    ax.hours.clear();
    ax.notices.length = 0;
    ax.ncounts = {};
    ax.waits = [];
    ax.counts = {};
    ax.cool.clear();
    ax.suppressed = false;
    axSeed();
    await saveNow();
    return json({ ok: true });
  }
  const route = ROUTES[`${req.method} ${url.pathname}`];
  if (!route) return fail(404, 'Not found');
  try {
    const res = await route(req, url.searchParams);
    return res instanceof Response ? res : json(res);
  } catch (e) {
    return fail(400, e.message || String(e));
  }
}

// Also loaded as a plain page script where service workers aren't available
// (demo.js inPage()): the listeners below then never fire and handle() is
// called directly.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));
// A hard reload bypasses the worker - the page then asks to be taken over again.
self.addEventListener('message', (e) => { if (e.data === 'claim') self.clients.claim(); });
self.addEventListener('fetch', (e) => {
  const url = new URL(e.request.url);
  if (url.origin === location.origin && url.pathname.startsWith('/api/')) e.respondWith(handle(e.request, url));
});
