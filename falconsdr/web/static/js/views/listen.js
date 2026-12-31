// "Listen": the live scanner - what's on air now, controls, spectrum, quick
// settings, the scanned bands and the activity feed.
import { NETWORK, isNetwork, groupDevices, groupOf, groupOfExtra, heldGroups, isTwice, nextGroup, takenByExtra, usableFor } from './dongles.js';
import { airbandChannel, api, confirmDialog, errorToast, fmtChannel, fmtExact, fmtMHz, fmtTime, h, icon, modal, mount, select, seg, slider, t, toast, toggle } from '../core.js';
import { BOOST_STEPS_DB, liveAudio } from '../live-audio.js';
import { S, cfg, confirmRecording, loadSettings, on, patchConfig, setFastPolling } from '../state.js';
import { NAMES, eventLine, fold, isAcarsLink, levelControl, passes, whoOf } from './messages.js';
import { analog, askCustomRange, askSingleFrequency, bandEditor, bandRange, clearOverrides, hasOverrides, isDigitalMod, knownAntennas, modulationAt, presetBand, presetPicker, saveFrequencyDialog, supportsAntennaSwitch } from './bands.js';

// Windows needs the WinUSB driver on the dongle (SDR++, SDR# and friends need the
// same one, so most users already have it) - without it the device never opens.
const isWindows = () => S.settings.capabilities.platform === 'win32';

// How a receiver is opened (config.device.driver): the label is chosen here, at the point of use, so it follows the language.
const methodLabel = (m) => ({
  soapy: t('SoapySDR'), librtlsdr: t('librtlsdr'), rtl_tcp: t('rtl_tcp'), spyserver: t('SpyServer (experimental)'),
  libhackrf: t('libhackrf (experimental)'), libairspy: t('libairspy (experimental)'),
  libairspyhf: t('libairspyhf (experimental)'), libhydrasdr: t('libhydrasdr (experimental)'),
  libbladeRF: t('libbladeRF (experimental)'), libiio: t('libiio (experimental)'),
  sdrplay_api: t('SDRplay API (experimental)'),
}[m] || m);
const stripMethod = (label) => label.replace(/ \((librtlsdr|libhackrf|libairspy|libairspyhf|libhydrasdr|libbladeRF|libiio|SDRplay API)\)/, '');
const FAMILY_NAMES = { hackrf: 'HackRF', airspy: 'Airspy', airspyhf: 'Airspy HF+', hydrasdr: 'HydraSDR', bladerf: 'bladeRF', plutosdr: 'PlutoSDR', sdrplay: 'SDRplay' };
// The SDRplay API's installer brings its own WinUSB driver: Zadig on an RSP would replace it.
const isSdrplay = (driver) => /^sdrplay/.test(driver || '');
export function driverHelp() {
  return modal(t('RTL-SDR driver for Windows'), h('div.col', { style: { gap: '10px' } },
    h('p', t('Windows only talks to an RTL-SDR dongle through the WinUSB driver, installed once with the free Zadig tool. If SDR++, SDR# or another SDR program already works with this dongle, the driver is already there.')),
    h('ol', { style: { margin: 0, paddingLeft: '20px', display: 'flex', flexDirection: 'column', gap: '6px' } },
      h('li', t('Plug in the dongle (skip the driver Windows offers to install).')),
      h('li', t('Download Zadig from '), h('a', { href: 'https://zadig.akeo.ie/', target: '_blank', rel: 'noopener' }, 'zadig.akeo.ie'), t(' and run it (allow the administrator prompt).')),
      h('li', t('Menu Options → List All Devices.')),
      h('li', t('Pick “Bulk-In, Interface (Interface 0)” or “RTL2838UHIDIR” from the list - not Interface 1, and not your keyboard, mouse or headset.')),
      h('li', t('Make sure the target driver on the right is WinUSB, then click Replace Driver (or Install Driver) and wait.')),
      h('li', t('Unplug the dongle, plug it back in and press Start here.'))),
    h('p.small', t('The driver is tied to the USB port - plugging the dongle into a different port may need the same steps again.'))));
}

export function stateLabel(state) {
  return {
    IDLE: t('Stopped'), CALCULATE_NEXT_FREQ: t('Scanning'), TUNING: t('Scanning'), SCANNING: t('Scanning'),
    SIGNAL_DETECTED: t('Signal'), LINGER: t('Linger'), RECONNECTING: t('Reconnecting'),
  }[state] || state;
}

function stateClass(live) {
  if (!live.running) return '';
  if (live.state === 'SIGNAL_DETECTED') return 'good live';
  if (live.state === 'LINGER') return 'warn';
  if (live.state === 'RECONNECTING') return 'bad';
  return 'accent';
}

export function listenView(root) {
  let dead = false;
  setFastPolling(true);
  const offs = [];
  const page = h('div.page');
  mount(root, page);

  // ---------------------------------------------------------- hero
  const stateChip = h('span.chip.state');
  const freqEl = h('div.freq', '—');
  const nameEl = h('div.freq-name');
  const others = h('div.others');
  const driverHint = h('div.row.wrap.hidden', { style: { gap: '8px', color: 'var(--orange)' } },
    t('Is the dongle connected? On Windows it needs the WinUSB driver.'),
    h('button.small', { onclick: () => driverHelp() }, t('How to install it')));
  const methodHint = h('div.row.wrap.hidden', { style: { gap: '8px', color: 'var(--orange)' } });
  const meterFill = h('div.fill');
  const meterMark = h('div.mark');
  const levelText = h('span.mono');
  const cycleText = h('span.faint.small');

  const startBtn = h('button.big.primary', { onclick: () => toggleScan() });
  const listenBtn = h('button.big', { title: t('Listen live (M)'), onclick: () => liveAudio.toggle().catch(errorToast) });
  const volume = h('input', { type: 'range', min: 0, max: 1.5, step: 0.05, value: liveAudio.volume, oninput: (e) => liveAudio.setVolume(+e.target.value), title: t('Volume') });
  const boost = select(BOOST_STEPS_DB.map((db) => [db, db ? `+${db} dB` : t('No boost')]), liveAudio.boostDb, (v) => liveAudio.setBoost(+v),
    { style: { width: 'auto' }, title: t('Louder quiet voices on a phone or a weak speaker - loud peaks are still held back') });
  const skipBtn = h('button', { onclick: () => command('skip'), title: t('Leave this frequency for now (S)') }, icon('skip'), t('Skip'));
  const blBtn = h('button', { onclick: () => command('blacklist'), title: t('Leave it and never stop on it again (adds it to the blacklist) (B)') }, icon('ban'), t('Skip + blacklist'));
  const toggleHold = () => {
    const next = !(S.live && S.live.hold);
    if (!next) {
      if (liveAudio.tap) liveAudio.setTap(null);
      S.tapHeldReceiver = null;
      lastSpectrumBarKey = '';
      renderSpectrumBar();
      spectrum.redraw();
    }
    command('hold', { enabled: next });
  };
  const holdBtn = h('button', { onclick: toggleHold, title: t('Stay on this frequency - the scanner stops moving on (H)') }, icon('pause'), t('Hold'));
  const saveFreqBtn = h('button', {
    onclick: async () => {
      const live = S.live;
      const active = live && (live.state === 'SIGNAL_DETECTED' || live.state === 'LINGER');
      const primary = live && live.running && active && !live.nothing_to_scan && (live.frequencies || [])[0];
      if (!primary) return;
      const saved = await saveFrequencyDialog(primary[0], { name: primary[1] || '' });
      if (saved) { lastSpectrumBarKey = ''; renderSpectrumBar(); renderLive(); }
    },
    title: t('Add this frequency to the Memory List'),
  }, icon('plus'), t('Save'));
  const recBtn = h('button.recbtn', { onclick: () => toggleManualRecord(), title: t('Continuous recording of what you hear, including silence') }, icon('record'), t('Record'));
  const iqBtn = h('button.ghost.small', { onclick: () => toggleRawIq(), title: t('Raw wideband IQ (SigMF) - about 19 MB per second') }, t('Raw IQ'));
  const autoRec = toggle(t('Auto-record transmissions'), cfg().recording.enabled, async (v, e) => {
    if (v && !(await confirmRecording())) { e.target.checked = false; return; }
    patchConfig({ recording: { enabled: v } });
  });

  const dongleRow = h('div.row.wrap', { style: { gap: '6px' } });
  // Bands/channels that no dongle's antenna range reaches (live.uncovered, antenna_range.py).
  const rangeNotice = h('div.notice.hidden', { role: 'status' }, icon('ban'), h('span', { style: { flex: '1 1 260px' } }));
  const nothingNotice = h('div.notice.hidden', { role: 'status' }, icon('ban'), h('span', { style: { flex: '1 1 260px' } }));
  const hero = h('section.card.hero',
    h('div.hero-display',
      h('div.row', stateChip, h('span.spacer'), cycleText),
      dongleRow,
      h('div', freqEl, nameEl),
      others,
      h('div.col', { style: { gap: '4px' } },
        h('div.meter', meterFill, meterMark),
        h('div.meter-legend', h('span', '-100'), levelText, h('span', '0 dBFS')))),
    driverHint,
    methodHint,
    rangeNotice,
    nothingNotice,
    h('div.controls', startBtn, h('div.row', listenBtn, h('div.volume', icon('volume'), volume)), skipBtn, blBtn, holdBtn, saveFreqBtn, recBtn),
    h('div.row.wrap', autoRec, h('span.spacer'), h('span.faint.small', t('Boost')), boost, iqBtn),
    h('div.faint.small.wide-only.kbd-hint', t('Keys: S skip · B blacklist · H hold · M listen')));

  // ---------------------------------------------------------- an external add-on (rtl_433, VDL2) holds the receiver
  // The scanner is paused then, and there is no spectrum (the program owns the dongle): show that, what the
  // program decodes right now, and the way back.
  const addonRecent = h('div.col');
  const addonTitle = h('div.row.wrap');
  const addonTuner = h('div.addon-tuner.hidden');
  const addonNote = h('p.muted', { style: { margin: '4px 0 8px' } });
  const addonFilter = h('div.row.wrap');
  const addonBars = h('div.col', { style: { gap: '4px' } });
  const addonPanel = h('section.card.addon-panel.hidden',
    addonTitle,
    addonTuner,
    addonNote,
    h('div.row.wrap', h('button.primary.big', { onclick: async () => { try { await api.post('/api/addons/stop', {}); } catch (e) { errorToast(e); } } }, icon('stop'), t('Stop and resume scanning')),
      h('a.btn.ghost', { href: '#/messages' }, t('Open Messages'))),
    addonFilter, addonBars, addonRecent);
  let addonPoll = null;
  let addonLastId = 0;
  let addonSeen = [];
  let addonName = '';

  async function pollAddon() {
    const ids = ((S.live && S.live.addons) || []).map((a) => a.id);
    if (!ids.length) return;
    try {
      const r = await api.get(`/api/addons/events?since=${addonLastId}`);
      if (r.events.length) {
        addonLastId = r.events[r.events.length - 1].id;
        addonSeen = addonSeen.concat(r.events.filter((e) => ids.includes(e.addon) && e.ts >= (S.live.addon_since || 0))).slice(-200);     // not what an earlier run left in the list
      }
    } catch { return; }
    drawAddon();
  }

  function drawAddon() {
    const live = S.live;
    if (!live || !live.addon) return;
    const names = NAMES();
    const since = live.addon_since ? Math.max(0, Math.round(Date.now() / 1000 - live.addon_since)) : 0;
    const clock = `${Math.floor(since / 60)}:${String(since % 60).padStart(2, '0')}`;
    const shown = addonSeen.filter(passes);
    addonNote.textContent = live.running
      ? t('This program has one receiver; the others keep scanning. What it decodes appears here and in Messages.')
      : t('The scanner is paused: this program has the receiver. What it decodes appears here and in Messages.');
    mount(addonFilter, live.addon === 'vdl2' ? levelControl(drawAddon) : null);
    // Which channels are busy (a small stand-in for a spectrum): messages per frequency in the last 5 minutes.
    const recent = addonSeen.filter((e) => e.freq_hz && e.ts > Date.now() / 1000 - 300);
    const perFreq = new Map();
    for (const e of recent) {
      const c = perFreq.get(e.freq_hz) || { n: 0, sum: 0, levels: 0 };
      c.n += 1;
      if (typeof e.sig_level === 'number') { c.sum += e.sig_level; c.levels += 1; }
      perFreq.set(e.freq_hz, c);
    }
    const top = Math.max(1, ...[...perFreq.values()].map((c) => c.n));
    mount(addonBars, ...[...perFreq.entries()].sort((a, b) => a[0] - b[0]).map(([f, c]) => h('div.row', { style: { gap: '10px' } },
      h('span.mono.small.muted', { style: { width: '70px' } }, fmtChannel(f)),
      h('div.chan-bar', h('div', { style: { width: `${Math.max(3, 100 * c.n / top)}%` } })),
      h('span.small.muted', { style: { minWidth: '90px', textAlign: 'right' } }, c.levels ? `${c.n} · ${(c.sum / c.levels).toFixed(0)} dB` : String(c.n)))));
    const running = (live.addons || []).map((a) => names[a.id] || a.id);
    const lost = (live.addons || []).filter((a) => a.waiting).map((a) => names[a.id] || a.id);
    mount(addonTitle, lost.length ? h('span.chip.warn', t('{name}: receiver disconnected - it goes on when it is back', { name: lost.join(', ') })) : h('span.chip.good.live', h('span.dot'), running.length > 1 ? t('{name} are using receivers', { name: running.join(', ') }) : t('{name} is using the receiver', { name: names[live.addon] || live.addon })),
      h('span.faint.small', t('running for {time}', { time: clock })), h('span.spacer'),
      h('span.faint.small', t('{n} messages decoded', { n: addonSeen.length })));
    const tun = live.addon_tuning;
    const activeFreqs = (tun && Array.isArray(tun.active_freqs_hz)) ? tun.active_freqs_hz : [];
    addonTuner.classList.toggle('hidden', !activeFreqs.length);
    if (activeFreqs.length) {
      const fmtF = (hz) => fmtChannel(hz);
      const allFreqs = Array.isArray(tun.all_freqs_hz) ? tun.all_freqs_hz : activeFreqs;
      const waiting = allFreqs.filter((f) => !activeFreqs.includes(f));
      const mainReadout = activeFreqs.length === 1
        ? h('div.freq', fmtF(activeFreqs[0]), h('small', 'MHz'))
        : h('div.addon-freqs', ...activeFreqs.map((f, i) => [i ? h('span.sep', '·') : null, h('span.freq', fmtF(f), h('small', 'MHz'))]).flat());
      const subParts = [];
      if (activeFreqs.length > 1) {
        subParts.push(tun.center_hz
          ? t('Simultaneous capture · center {f} MHz', { f: fmtMHz(tun.center_hz, 3) })
          : t('Simultaneous capture'));
      }
      if (tun.window_count > 1) {
        const left = typeof tun.next_hop_in_s === 'number' ? tun.next_hop_in_s : (tun.hop_s || 30);
        subParts.push(t('Window {i}/{n} · next switch in {s} s', { i: (tun.window_index || 0) + 1, n: tun.window_count, s: left }));
      }
      mount(addonTuner,
        mainReadout,
        subParts.length ? h('div.faint.small', subParts.join(' · ')) : null,
        waiting.length ? h('div.row.wrap', { style: { gap: '6px' } },
          h('span.faint.small', t('Next:')),
          ...waiting.map((f) => h('span.chip.mono', `${fmtF(f)} MHz`))) : null);
    }
    const groups = fold(shown).slice(-8).reverse();
    mount(addonRecent, ...(groups.length ? groups.map((g) => eventLine(g.last, g.count))
      : [h('div.empty', t('Waiting for the first message…'))]));
  }

  function syncAddonPanel() {
    const id = S.live && S.live.addon;
    // Several receivers: the others keep scanning, so the scanner stays on screen next to the panel.
    const paused = !!id && !(S.live && S.live.running);
    hero.classList.toggle('hidden', paused);
    spectrumCard.classList.toggle('hidden', paused);
    addonPanel.classList.toggle('hidden', !id);
    if (id && !addonPoll) { addonLastId = 0; addonSeen = []; addonName = id; pollAddon(); addonPoll = setInterval(pollAddon, 2000); }
    if (!id && addonPoll) { clearInterval(addonPoll); addonPoll = null; }
    if (id) drawAddon();
    drawLiveMsgs();
  }

  // ---------------------------------------------------------- compact live decoded messages (built-in decoders)
  // Shows the latest 5 decoded messages from built-in scanner decoders (ACARS, APRS, TETRA, CW, RTTY, PSK, SSTV)
  // directly below the Spectrum card while scanning. Completely hidden when idle or no decoder is enabled.
  const BUILTIN_MSG_DECODERS = new Set(['acars', 'aprs', 'tetra', 'sstv', 'cw', 'rtty', 'psk']);
  const LIVE_MSG_WINDOW_S = 3600;
  let liveMsgTimer = null;
  let liveMsgBusy = false;
  let liveMsgLastId = 0;
  let liveMsgInitialDone = false;
  let liveMsgEvents = [];
  let liveMsgFlashId = 0;
  let liveMsgRenderKey = '';
  let liveMsgCollapsed = (() => { try { return localStorage.getItem('listenMsgsCollapsed') === '1'; } catch { return false; } })();

  const liveMsgCount = h('span.chip');
  const liveMsgList = h('div.live-msgs-list');
  const liveMsgToggle = h('button.icon.ghost.small.live-msgs-toggle', {
    'aria-expanded': String(!liveMsgCollapsed),
    title: t('Collapse'),
    onclick: () => {
      liveMsgCollapsed = !liveMsgCollapsed;
      try { localStorage.setItem('listenMsgsCollapsed', liveMsgCollapsed ? '1' : '0'); } catch { /* private window */ }
      drawLiveMsgs();
    },
  }, icon('chevron'));
  const liveMsgsCard = h('section.card.live-msgs-card.hidden',
    h('div.card-head.wrap',
      h('h2', t('Decoded messages')),
      liveMsgCount,
      h('span.spacer'),
      h('a.small', { href: '#/messages' }, t('Open Messages')),
      liveMsgToggle),
    liveMsgList);

  const hasBuiltinDecoder = () => {
    const en = (cfg().addons && cfg().addons.enabled) || [];
    return en.some((id) => BUILTIN_MSG_DECODERS.has(id));
  };
  const isTickerWorthy = (e) => BUILTIN_MSG_DECODERS.has(e.addon) && !isAcarsLink(e);

  function drawLiveMsgs(animateNew = false) {
    const paused = !!(S.live && S.live.addon) && !(S.live && S.live.running);
    const hasDec = hasBuiltinDecoder();
    const since = Date.now() / 1000 - LIVE_MSG_WINDOW_S;
    const recent = hasDec ? liveMsgEvents.filter((e) => e.ts >= since && isTickerWorthy(e)) : [];
    const show = !paused && hasDec && recent.length > 0;
    const groups = show && !liveMsgCollapsed ? fold(recent).slice(-5).reverse() : [];
    const key = `${show ? 1 : 0}|${liveMsgCollapsed ? 1 : 0}|${recent.length}|${groups.map((g) => `${g.last.id}:${g.count}`).join(',')}`;
    if (!animateNew && key === liveMsgRenderKey) return;
    liveMsgRenderKey = key;

    liveMsgsCard.classList.toggle('hidden', !show);
    if (!show) return;
    liveMsgsCard.classList.toggle('collapsed', liveMsgCollapsed);
    liveMsgToggle.setAttribute('aria-expanded', String(!liveMsgCollapsed));
    liveMsgToggle.title = liveMsgCollapsed ? t('Expand') : t('Collapse');
    liveMsgCount.textContent = String(recent.length);
    if (liveMsgCollapsed) {
      liveMsgList.classList.add('hidden');
      return;
    }
    liveMsgList.classList.remove('hidden');
    const flashAfter = animateNew ? liveMsgFlashId : 0;
    liveMsgFlashId = liveMsgLastId;
    mount(liveMsgList, ...groups.map((g) => {
      const e = g.last;
      const who = whoOf(e);
      const target = who
        ? `#/messages?addon=${encodeURIComponent(e.addon)}&q=${encodeURIComponent(who)}`
        : `#/messages?addon=${encodeURIComponent(e.addon)}`;
      const isFresh = flashAfter > 0 && e.id > flashAfter;
      const openTarget = () => { location.hash = target; };
      return h('div.live-msg-row', {
        role: 'link',
        tabindex: 0,
        class: isFresh ? 'fresh' : '',
        onclick: (ev) => { if (!ev.target.closest('a, button')) openTarget(); },
        onkeydown: (ev) => { if ((ev.key === 'Enter' || ev.key === ' ') && !ev.target.closest('a, button')) { ev.preventDefault(); openTarget(); } },
      }, eventLine(e, g.count));
    }));
  }

  async function pollLiveMsgs() {
    if (dead || liveMsgBusy || document.hidden || !hasBuiltinDecoder()) return;
    liveMsgBusy = true;
    try {
      const r = await api.get(`/api/addons/events?since=${liveMsgLastId}`);
      if (dead) return;
      const incoming = (r.events || []).filter((e) => e.id > liveMsgLastId);
      if (incoming.length) {
        const prevMax = liveMsgLastId;
        liveMsgLastId = incoming[incoming.length - 1].id;
        liveMsgEvents = liveMsgEvents.concat(incoming.filter((e) => BUILTIN_MSG_DECODERS.has(e.addon))).slice(-300);
        const animate = liveMsgInitialDone;
        liveMsgFlashId = animate ? prevMax : liveMsgLastId;
        liveMsgInitialDone = true;
        drawLiveMsgs(animate);
      } else if (!liveMsgInitialDone) {
        liveMsgInitialDone = true;
        drawLiveMsgs(false);
      }
    } catch { /* retry on next tick */ }
    finally { liveMsgBusy = false; }
  }

  function syncLiveMsgsPolling() {
    if (hasBuiltinDecoder()) {
      if (!liveMsgTimer) {
        pollLiveMsgs();
        liveMsgTimer = setInterval(pollLiveMsgs, 2500);
      }
    } else if (liveMsgTimer) {
      clearInterval(liveMsgTimer);
      liveMsgTimer = null;
      drawLiveMsgs();
    }
  }

  // The tuner's centre or a spot on the waterfall is no channel: to the kHz, unless it is one somebody entered.
  const entered = (hz) => S.settings.channels.some((c) => c.freq_hz === hz) || cfg().bands.some((b) => b.start_hz === hz && b.stop_hz === hz);
  const fmtTuned = (hz) => (entered(hz) ? fmtChannel(hz) : airbandChannel(hz) || fmtMHz(hz, 3));

  // ---------------------------------------------------------- spectrum
  const ANALOG_MODS = ['AM', 'NFM', 'FM', 'WFM', 'SSB', 'USB', 'LSB'];
  function lookupFreqInfo(hz) {
    let best = null, bestDiff = 6250;
    for (const ch of (S.settings?.channels || [])) {
      const diff = Math.abs(ch.freq_hz - hz);
      if (diff <= bestDiff) { best = ch; bestDiff = diff; }
    }
    if (best) return { name: best.name || '', mod: analog(best.modulation), snapHz: bestDiff <= 4000 ? best.freq_hz : hz };
    return { name: '', mod: analog(modulationAt(hz)), snapHz: hz };
  }

  function releaseTap(releaseHold = true) {
    liveAudio.setTap(null);
    if (releaseHold && S.tapHeldReceiver !== null) {
      const r = S.tapHeldReceiver;
      S.tapHeldReceiver = null;
      command('hold', { enabled: false, receiver: r, auto: true });
    } else {
      S.tapHeldReceiver = null;
    }
    lastSpectrumBarKey = '';
    renderSpectrumBar();
    spectrum.redraw();
  }

  function clickWaterfall(hz) {
    const live = S.live;
    if (!live || !live.running) return;
    const recv = S.spectrumReceiver !== null ? S.spectrumReceiver : (live.spectrum_receiver ?? 0);
    const info = lookupFreqInfo(hz);
    const targetHz = Math.round(info.snapHz);
    if (S.tapHeldReceiver !== null && S.tapHeldReceiver !== recv) {
      const prev = S.tapHeldReceiver;
      S.tapHeldReceiver = null;
      command('hold', { enabled: false, receiver: prev, auto: true });
    }
    liveAudio.setTap({ receiver: recv, freq: targetHz, mod: info.mod });
    if (!liveAudio.playing) liveAudio.start().catch(errorToast);
    const d = live.dongles && live.dongles[recv];
    const winCount = d ? d.window_count : (live.window_count || 0);
    const alreadyHeld = d ? d.hold : !!live.hold;
    if (winCount > 1 && !alreadyHeld) {
      S.tapHeldReceiver = recv;
      command('hold', { enabled: true, receiver: recv, auto: true });
    }
    renderSpectrumBar();
    spectrum.redraw();
  }

  const canvas = h('canvas', { height: 260, role: 'img', 'aria-label': t('Live spectrum and waterfall of the scanned band. Click to listen to a frequency.') });
  const tip = h('div.spectrum-tip.hidden');
  const axis = h('div.spectrum-axis');
  const specRecvBox = h('div.row.small');
  const spectrumBar = h('div.notice.spectrum-bar.hidden', { role: 'status' });
  const spectrumCard = h('section.card.spectrum-card',
    h('div.card-head', h('h2', t('Spectrum')), specRecvBox, h('span.faint.small', t('Click to listen · Yellow line: trigger level'))),
    h('div.spectrum-wrap', canvas, tip), axis, spectrumBar);
  const spectrum = spectrumPainter(canvas, axis, tip, {
    lookup: lookupFreqInfo,
    onClick: clickWaterfall,
    getTapFreq: () => {
      if (!liveAudio.tap || !S.live) return null;
      const viewed = S.spectrumReceiver !== null ? S.spectrumReceiver : (S.live.spectrum_receiver ?? 0);
      return liveAudio.tap.receiver === viewed ? liveAudio.tap.freq : null;
    },
  });

  function tapStepHz(hz, mod) {
    if (mod === 'WFM' || (hz >= 87.5e6 && hz <= 108e6)) return 100000;
    if (hz >= 118e6 && hz <= 137e6) return 25000 / 3;
    if (hz < 30e6) return 1000;
    return 12500;
  }

  function nudgeTap(dir) {
    const tap = liveAudio.tap;
    const live = S.live;
    if (!tap || !live || !live.running) return;
    const step = tapStepHz(tap.freq, tap.mod);
    let nextHz = Math.round(tap.freq + dir * step);
    const viewed = S.spectrumReceiver !== null ? S.spectrumReceiver : (live.spectrum_receiver ?? 0);
    const sp = live.spectrum;
    if (viewed === tap.receiver && sp && sp.f1 > sp.f0) nextHz = Math.max(Math.round(sp.f0), Math.min(Math.round(sp.f1), nextHz));
    liveAudio.setTap({ ...tap, freq: nextHz });
    lastSpectrumBarKey = '';
    renderSpectrumBar();
    spectrum.redraw();
  }

  let lastSpectrumBarKey = '';
  function renderSpectrumBar() {
    const live = S.live;
    const tap = liveAudio.tap;
    const viewed = S.spectrumReceiver !== null ? S.spectrumReceiver : (live?.spectrum_receiver ?? 0);
    const d = live?.dongles && live.dongles[viewed];
    const isHeld = d ? !!d.hold : !!live?.hold;
    const pausedWin = d ? (d.paused_windows || 0) : (live?.paused_windows || 0);
    const pausedLabels = d ? (d.paused_labels || []) : (live?.paused_labels || []);
    const multi = (live?.dongles?.length || 0) > 1;

    if (!tap && !(isHeld && pausedWin > 0)) {
      lastSpectrumBarKey = '';
      spectrumBar.classList.add('hidden');
      return;
    }
    const info = tap ? lookupFreqInfo(tap.freq) : null;
    // Rebuild only on state change so 4 Hz live polls don't destroy the open modulation <select> or flicker buttons.
    const barKey = JSON.stringify([tap ? [tap.receiver, tap.freq, tap.mod, info.name] : null, multi, viewed, isHeld, pausedWin, pausedLabels]);
    if (barKey === lastSpectrumBarKey) return;
    lastSpectrumBarKey = barKey;
    spectrumBar.classList.remove('hidden');
    const parts = [];
    if (tap) {
      const who = `${fmtTuned(tap.freq)} MHz${info.name ? ` · ${info.name}` : ''}${multi ? ` (SDR ${tap.receiver + 1})` : ''}`;
      const stepKhz = +(tapStepHz(tap.freq, tap.mod) / 1000).toFixed(2);
      parts.push(h('div.row.wrap', { style: { width: '100%' } },
        h('span.chip.accent', t('Listening')),
        h('div.row', { style: { gap: '4px' } },
          h('button.icon.ghost.small', { title: t('Step down ({k} kHz)', { k: stepKhz }), onclick: () => nudgeTap(-1) }, '−'),
          h('b.mono', who),
          h('button.icon.ghost.small', { title: t('Step up ({k} kHz)', { k: stepKhz }), onclick: () => nudgeTap(1) }, '+')),
        select(ANALOG_MODS.map((m) => [m, m]), tap.mod, (m) => { liveAudio.setTap({ ...tap, mod: m }); renderSpectrumBar(); }, { style: { width: 'auto' }, 'aria-label': t('Modulation') }),
        h('button.ghost.small', {
          title: t('Add this frequency to the Memory List'),
          onclick: async () => {
            const saved = await saveFrequencyDialog(tap.freq, { modulation: tap.mod, name: info.name });
            if (saved) { lastSpectrumBarKey = ''; renderSpectrumBar(); spectrum.redraw(); }
          },
        }, icon('plus'), ' ', t('Save')),
        h('span.spacer'),
        h('button.ghost.small', { title: t('Release (Esc)'), onclick: () => releaseTap(true) }, icon('x'), ' ', t('Release'))));
    }
    if (isHeld && pausedWin > 0) {
      const what = pausedLabels.length ? pausedLabels.join(', ') : t('{n} other windows', { n: pausedWin });
      const msg = pausedLabels.length
        ? t('Holding this window — not scanning: {what} ({n} other windows)', { what, n: pausedWin })
        : t('Holding this window — not scanning {n} other windows', { n: pausedWin });
      parts.push(h('div.row.wrap.small', { style: { width: '100%' } },
        h('span.muted', msg)));
    }
    mount(spectrumBar, h('div.col', { style: { gap: '6px', width: '100%' } }, ...parts));
  }

  // ---------------------------------------------------------- bands
  const bandsBody = h('div.col');
  const bandsCard = h('section.card', h('div.card-head', h('h2', t('What to scan'))), bandsBody);
  const renderBands = () => mount(bandsBody, bandsSection());

  // ---------------------------------------------------------- right column
  const quick = h('section.card');
  const device = h('section.card');
  const feed = h('div.feed');
  let feedQ = '';
  const feedSearch = h('input.feed-search', {
    type: 'search',
    placeholder: t('Filter activity…'),
    'aria-label': t('Filter activity…'),
    oninput: (e) => { feedQ = e.target.value; lastFeedId = -1; renderFeed(); },
  });
  const feedCard = h('section.card', h('div.card-head.wrap', h('h2', t('Activity')), feedSearch), feed);

  mount(page, h('div.page-head', h('h1', t('Listen'))), h('div.grid.listen',
    h('div.col', { style: { gap: '16px' } }, addonPanel, hero, spectrumCard, liveMsgsCard, bandsCard),
    h('div.col', { style: { gap: '16px' } }, quick, device, feedCard)));

  // ---------------------------------------------------------- behaviour
  async function toggleScan() {
    try {
      if (S.live && S.live.running) await api.post('/api/scanner/stop');
      else {
        if (nothingChosen()) {       // a new installation: ask instead of scanning nothing
          toast(t('First choose what to listen to.'));
          bandsCard.scrollIntoView({ behavior: 'smooth', block: 'center' });
          return;
        }
        await api.post('/api/scanner/start');
        if (!liveAudio.playing && localStorage.getItem('autolisten') !== '0') liveAudio.start().catch(() => {});
      }
    } catch (e) { errorToast(e); }
  }

  async function command(name, body = {}) {
    try { await api.post('/api/scanner/' + name, body); } catch (e) { errorToast(e); }
  }

  async function toggleManualRecord() {
    const active = S.live && S.live.manual_recording;
    if (!active && !(await confirmRecording())) return;
    command('manual_record', { enabled: !active });
  }

  async function toggleRawIq() {
    const active = S.live && S.live.raw_iq;
    if (!active && !(await confirmRecording())) return;
    command('raw_iq', { enabled: !active });
  }

  function renderRangeNotice(live) {
    const items = (live && live.uncovered) || [];
    rangeNotice.classList.toggle('hidden', !items.length);
    if (!items.length) return;
    const parts = items.map((it) => {
      if (it.kind === 'channels') return t('Memory List channels: {n} (e.g. {freq} MHz)', { n: it.count, freq: it.examples.map((f) => fmtChannel(f)).join(', ') });
      const whole = it.gaps.length === 1 && it.gaps[0][0] === it.start_hz && it.gaps[0][1] === it.stop_hz;
      if (it.label && whole) return it.label;  // the name usually carries the range already
      const gaps = it.gaps.map(([a, b]) => `${fmtMHz(a, 3)}–${fmtMHz(b, 3)}`).join(', ');
      return it.label ? `${it.label} (${gaps} MHz)` : `${gaps} MHz`;
    });
    rangeNotice.querySelector('span').textContent =
      `${t('Not scanned - outside the antenna range of every receiver:')} ${parts.join('; ')}. ${t('Change the range under SDR device.')}`;
  }

  function renderLive() {
    const live = S.live;
    if (!live) return;
    syncAddonPanel();
    stateChip.className = 'chip state ' + stateClass(live);
    driverHint.classList.toggle('hidden', !(live.state === 'RECONNECTING' && isWindows() && !isSdrplay(cfg().device.driver)));
    const here = S.settings.devices.find((d) => d.driver === S.settings.config.device.driver && d.args === S.settings.config.device.device_args);
    const other = here && live.state === 'RECONNECTING' ? S.settings.devices.find((d) => d.group && d.group === here.group && d !== here) : null;
    methodHint.classList.toggle('hidden', !other);
    if (other) methodHint.textContent = t('The receiver did not open with {method}. Stop the scanner and try {other} under SDR device → Access method.', { method: methodLabel(here.method), other: methodLabel(other.method) });
    renderRangeNotice(live);
    // Running with nothing to visit: say so and why (outside the antenna range has its own notice).
    const nothing = live.running && live.nothing_to_scan;
    nothingNotice.classList.toggle('hidden', !nothing || !!(live.uncovered || []).length);
    if (nothing) {
      nothingNotice.querySelector('span').textContent = nothing === 'blacklist'
        ? t('Everything selected here is on the blacklist. Remove it from the list under Channels → Blacklist.')
        : t('No band or channel is selected right now. Choose one under "What to scan" or check the schedule.');
    }
    mount(stateChip, h('span.dot'), live.stopping ? t('Stopping…') : nothing ? t('Nothing to scan') : stateLabel(live.state));
    const [primary, ...rest] = nothing ? [] : live.frequencies || [];
    const active = live.state === 'SIGNAL_DETECTED' || live.state === 'LINGER';
    if (primary) {
      mount(freqEl, (active ? fmtChannel : fmtTuned)(primary[0]), h('small', 'MHz'));
      freqEl.title = `${fmtExact(primary[0])} MHz`;  // the carrier, for the curious
      nameEl.textContent = primary[1] || '';
    } else {
      mount(freqEl, '—');
      nameEl.textContent = live.running ? '' : nothingChosen() ? t('Choose below what to listen to, then press Start') : t('Press Start to begin scanning');
    }
    // Several dongles: each one's own state, so a stuck or idle one is visible; click to view its waterfall.
    const dongles = live.dongles || [];
    const viewed = S.spectrumReceiver !== null ? S.spectrumReceiver : (live.spectrum_receiver ?? 0);
    mount(dongleRow, dongles.map((d, i) => h('button.chip', {
      class: [stateClass({ ...d, running: true }), i === viewed ? 'viewed' : ''].filter(Boolean).join(' '),
      title: t('Show waterfall for SDR {n}', { n: i + 1 }),
      onclick: () => { S.spectrumReceiver = S.spectrumReceiver === i ? null : i; setFastPolling(true); renderLive(); },
    }, `SDR ${i + 1}: ${stateLabel(d.state)}${d.hold ? ' · ' + t('Hold') : ''}`)));
    if (dongles.length > 1) {
      const opts = [['auto', t('Auto')], ...dongles.map((_, i) => [String(i), `SDR ${i + 1}`])];
      const cur = S.spectrumReceiver === null ? 'auto' : String(S.spectrumReceiver);
      if (specRecvBox.dataset.count !== String(dongles.length) || specRecvBox.dataset.val !== cur) {
        specRecvBox.dataset.count = String(dongles.length);
        specRecvBox.dataset.val = cur;
        mount(specRecvBox, select(opts, cur, (v) => {
          S.spectrumReceiver = v === 'auto' ? null : +v;
          setFastPolling(true);
        }, { style: { width: 'auto' }, 'aria-label': t('Waterfall receiver') }));
      }
    } else if (specRecvBox.childElementCount) {
      specRecvBox.dataset.count = '1';
      specRecvBox.replaceChildren();
    }
    if (!live.running && liveAudio.tap) releaseTap(false);
    mount(others, active ? rest.map(([f, n]) => h('span.chip', h('b.mono', fmtChannel(f)), n ? ` ${n}` : '')) : []);
    const pct = (v) => Math.max(0, Math.min(100, (v + 100)));
    meterFill.style.width = `${pct(live.level)}%`;
    const trig = live.spectrum ? live.spectrum.trigger : cfg().trigger_level_dbfs;
    meterMark.style.left = `${pct(trig)}%`;
    levelText.textContent = live.running ? `${live.level.toFixed(1)} dBFS` : '';
    cycleText.textContent = live.running && live.cycle_time ? t('Back to this window: {s} s ago', { s: live.cycle_time.toFixed(1) }) : '';
    mount(startBtn, icon(live.running ? 'stop' : 'play'), live.running ? t('Stop') : t('Start'));
    startBtn.className = 'big ' + (live.running ? 'danger' : 'primary');
    startBtn.disabled = !!live.stopping;
    [skipBtn, blBtn, holdBtn, recBtn, iqBtn].forEach((b) => { b.disabled = !live.running; });
    saveFreqBtn.disabled = !(live.running && active && primary);
    holdBtn.classList.toggle('on', !!live.hold);
    mount(holdBtn, icon(live.hold ? 'play' : 'pause'), live.hold ? t('Resume scanning') : t('Hold'));
    recBtn.classList.toggle('on', !!live.manual_recording);
    mount(recBtn, icon('record'), live.manual_recording ? t('Stop recording') : t('Record'));
    iqBtn.textContent = live.raw_iq ? t('Stop raw IQ') : t('Raw IQ');
    iqBtn.classList.toggle('on', !!live.raw_iq);
    spectrum.draw(live.spectrum);
    renderSpectrumBar();
    gainSlider && gainSlider.input && (gainSlider.input.min = live.gain_range[0], gainSlider.input.max = live.gain_range[1]);
    lockDevice(live.running, live.state === 'RECONNECTING');
    renderFeed();
  }

  function renderAudio() {
    listenBtn.classList.toggle('on', liveAudio.playing);
    mount(listenBtn, icon(liveAudio.playing ? 'headphones' : 'mute'), liveAudio.playing ? t('Listening') : t('Listen'));
  }

  function feedTextNodes(text) {
    const out = [];
    const re = /\b(\d{2,4}\.\d{3,5})\s*MHz\b/g;
    let pos = 0, m;
    while ((m = re.exec(text)) !== null) {
      if (m.index > pos) out.push(text.slice(pos, m.index));
      const mhz = m[1];
      out.push(h('a.mono', { href: `#/recordings?q=${encodeURIComponent(mhz)}`, title: t('Open its recordings') }, m[0]));
      pos = re.lastIndex;
    }
    if (pos < text.length) out.push(text.slice(pos));
    return out.length ? out : [text];
  }

  let lastFeedId = -1;
  function renderFeed() {
    const last = S.log.length ? S.log[S.log.length - 1].id : 0;
    if (last === lastFeedId) return;
    lastFeedId = last;
    feedSearch.classList.toggle('hidden', S.log.length < 4 && !feedQ);
    const q = feedQ.trim().toLowerCase();
    const entries = [...S.log].reverse().filter((e) => !q || e.text.toLowerCase().includes(q)).slice(0, 40);
    mount(feed, entries.length
      ? entries.map((e) => h('div', h('time', fmtTime(new Date(e.time * 1000).toISOString())), h('span', ...feedTextNodes(e.text))))
      : [h('span.faint.small', q ? t('Nothing matches these filters.') : t('No activity yet.'))]);
  }

  // ---------------------------------------------------------- quick settings
  let gainSlider = null;
  // On phones/touch screens, collapse rarely-changed timing & filter sliders so scrolling never bumps Tuning time.
  let moreOpen = !(window.matchMedia && window.matchMedia('(max-width: 720px), (pointer: coarse)').matches);
  function renderQuick() {
    const c = cfg();
    const gainMode = c.device.gain_mode;
    const range = S.live ? S.live.gain_range : [0, 50];
    gainSlider = slider({ name: gainMode === 'sw_auto' ? t('Starting gain') : t('Gain'), min: range[0], max: range[1], step: 0.1, value: c.device.gain_db, unit: 'dB', oninput: (v) => patchConfig({ device: { gain_db: v } }) });
    const squelch = slider({ name: t('Squelch below trigger'), min: -40, max: 0, step: 1, value: c.squelch_offset_db, unit: 'dB', oninput: (v) => patchConfig({ squelch_offset_db: v }) });
    squelch.input.disabled = !c.squelch_enabled;
    const nr = slider({ name: t('Noise reduction strength'), min: 0, max: 100, step: 1, value: Math.round(c.noise_reduction.strength * 100), unit: '%', oninput: (v) => patchConfig({ noise_reduction: { strength: v / 100 } }) });
    nr.input.disabled = !c.noise_reduction.enabled;
    const ownTrigger = c.bands.filter((b) => b.enabled && b.trigger_level_dbfs != null);
    const more = h('details.quick-more', { open: moreOpen, ontoggle: (e) => { moreOpen = e.target.open; } },
      h('summary', t('Scan timing and filters')),
      h('div.col', { style: { gap: '12px' } },
        slider({ name: t('Tuning time'), min: 0, max: 1000, step: 10, value: c.timing.tuning_time_ms, unit: 'ms', oninput: (v) => patchConfig({ timing: { tuning_time_ms: v } }) }),
        slider({ name: t('Hold after a transmission'), min: 0, max: 30000, step: 100, value: c.timing.linger_time_ms, format: (v) => `${(v / 1000).toFixed(1)} s`, oninput: (v) => patchConfig({ timing: { linger_time_ms: v } }) }),
        h('div.col', { style: { gap: '6px' } },
          toggle(t('Noise reduction'), c.noise_reduction.enabled, (v) => { patchConfig({ noise_reduction: { enabled: v } }); nr.input.disabled = !v; },
            { hint: (c.addons && c.addons.enabled && c.addons.enabled.includes('nr_gtcrn')) ? t('GTCRN AI active — configured in Add-ons') : t('Adaptive filter for weak, noisy voice') }),
          nr),
        recencyBoost(c.recency_boost)));
    mount(quick,
      h('div.card-head', h('h2', t('Receiver')), h('span.faint.small', t('Changes apply live'))),
      slider({ name: t('Trigger level'), min: -90, max: 0, step: 1, value: c.trigger_level_dbfs, unit: 'dBFS', oninput: (v) => patchConfig({ trigger_level_dbfs: v }) }),
      ownTrigger.length ? h('p.faint.small', t('Bands with their own trigger level ignore this slider: {names}.', { names: ownTrigger.map((b) => b.label || bandRange(b)).join(', ') })) : null,
      h('div.col', { style: { gap: '6px' } },
        toggle(t('Squelch'), c.squelch_enabled, (v) => { patchConfig({ squelch_enabled: v }); squelch.input.disabled = !v; }, { hint: t('Mutes the noise tail after a transmission ends') }),
        squelch),
      h('div.col', { style: { gap: '6px' } },
        h('span.small.muted', t('Gain')),
        seg([['manual', t('Manual')], ['auto', t('Auto (hardware)')], ['sw_auto', t('Auto (software)')]], gainMode, (v) => { patchConfig({ device: { gain_mode: v } }); renderQuick(); }),
        gainMode === 'auto' ? h('span.faint.small', t('The tuner sets its own gain. Can overload on very strong stations - try software auto then.')) : gainSlider),
      more);
  }

  function recencyBoost(rb) {
    const duration = slider({ name: t('For how long'), min: 0, max: 600, step: 5, value: rb.duration_s, format: (v) => `${v} s`, oninput: (v) => patchConfig({ recency_boost: { duration_s: v } }) });
    const interval = slider({ name: t('Extra visit every'), min: 0.5, max: 60, step: 0.5, value: rb.interval_s, format: (v) => `${(+v).toFixed(1)} s`, oninput: (v) => patchConfig({ recency_boost: { interval_s: v } }) });
    const lock = (on) => { duration.input.disabled = interval.input.disabled = !on; };
    lock(rb.enabled);
    return h('div.col', { style: { gap: '6px' } },
      toggle(t('Recency boost'), rb.enabled, (v) => { patchConfig({ recency_boost: { enabled: v } }); lock(v); },
        { hint: t('Come back sooner after a transmission') }),
      duration, interval);
  }

  // ---------------------------------------------------------- device
  // A receiver that is plugged in (USB ids, Linux) but that nothing here can drive: say why instead of an empty list.
  function missingReceiverNotice(devices) {
    const caps = S.settings.capabilities;
    const listed = new Set(devices.filter((d) => !d.missing).map((d) => d.family));
    const missing = (caps.usb_seen || []).filter((f) => !listed.has(f) && f !== 'sdrplay');   // SDRplay: sdrplayNotice()
    if (!missing.length) return null;
    const name = missing.map((f) => FAMILY_NAMES[f] || f).join(', ');
    return h('span.small', { style: { color: 'var(--orange)' } }, caps.soapy
      ? t('{name} is plugged in but not listed. Install its SoapySDR module (e.g. soapysdr-module-hackrf), allow USB access (udev rules or the plugdev group), then reload this page.', { name })
      : t('{name} is plugged in, but SoapySDR is not available to FalconSDR (the Python module python3-soapysdr is not visible to it). Install python3-soapysdr and soapysdr-module-<your receiver>, then reinstall with install.sh --from-source, or install libhackrf0 / libairspy0 for the experimental native access.', { name }));
  }

  // SDRplay works through the SDRplay API, installed once from sdrplay.com (sdr_sdrplay.py): say so when an RSP is
  // plugged in but cannot be listed, or when the API is there but refuses (too old, service not running).
  function sdrplayNotice(devices) {
    const caps = S.settings.capabilities;
    const api = (caps.native || {}).sdrplay || {};
    const plugged = (caps.usb_seen || []).includes('sdrplay') || isSdrplay(cfg().device.driver);
    const listed = devices.some((d) => d.family === 'sdrplay' && !d.missing);
    if (!api.error && (listed || !plugged)) return null;
    const text = api.error || (api.loads
      ? t('The SDRplay API is installed but lists no receiver. Is the RSP connected, and not open in another program (SDRconnect, SDR++)?')
      : t('An SDRplay receiver is plugged in. FalconSDR talks to it through the free SDRplay API: install it once from sdrplay.com (it brings the driver too, no Zadig needed), then reload this page.'));
    return h('div.notice', icon('external'), h('span', { style: { flex: '1 1 240px' } }, text),
      h('a.btn.small', { href: 'https://www.sdrplay.com/api/', target: '_blank', rel: 'noopener' }, t('Download the SDRplay API')));
  }

  let deviceInputs = [];
  let deviceExpanded = null;  // null = auto (collapsed while scanning cleanly, open when stopped or on warning)
  let lastDeviceRunning = null;
  function renderDevice() {
    const c = cfg();
    const devices = S.settings.devices;
    const current = devices.findIndex((d) => d.driver === c.device.driver && d.args === c.device.device_args);
    const here = devices[current >= 0 ? current : 0];
    // One entry per physical receiver, and - when there is more than one way to open it - a second choice.
    const groups = groupDevices(devices);
    const myGroup = groups.find((g) => g.group === groupOf(here));
    const missingNotice = missingReceiverNotice(devices);
    const rspNotice = sdrplayNotice(devices);
    const extra = c.device.extra_devices || [];
    const hasTwice = extra.some((_, i) => isTwice(c.device, extra, i));
    const running = !!(S.live && S.live.running);
    const reconnecting = !!(S.live && S.live.state === 'RECONNECTING');
    lastDeviceRunning = `${running}:${reconnecting}`;
    const hasWarning = !!(missingNotice || rspNotice || hasTwice || reconnecting);
    const isOpen = deviceExpanded !== null ? deviceExpanded : (!running || hasWarning);
    const summaryLabel = stripMethod(myGroup ? myGroup.entries[0].label : (here ? here.label : c.device.driver || t('Receiver')));
    const biasOn = !!c.device.bias_tee || extra.some((x) => x.bias_tee);
    const toggleBtn = h('button.ghost.small', {
      'aria-expanded': String(isOpen),
      onclick: () => { deviceExpanded = !isOpen; renderDevice(); },
    }, isOpen ? t('Hide') : t('Configure'));
    if (!isOpen) {
      deviceInputs = [];
      mount(device,
        h('div.card-head', h('h2', t('SDR device')), toggleBtn),
        h('div.row.wrap.small', { style: { gap: '8px' } },
          h('span', { style: { fontWeight: 500 } }, summaryLabel),
          h('span.chip.mono', `${(c.device.sample_rate_hz / 1e6).toFixed(2)} MHz`),
          extra.length ? h('span.chip', t('+{n} dongles', { n: extra.length })) : null,
          biasOn ? h('span.chip.warn', 'Bias-T') : null,
          c.device.range_start_hz || c.device.range_stop_hz ? h('span.chip.mono', `${c.device.range_start_hz ? fmtMHz(c.device.range_start_hz, 1) : '0'}–${c.device.range_stop_hz ? fmtMHz(c.device.range_stop_hz, 1) : '∞'} MHz`) : null),
        running ? h('span.faint.small.lockhint', t('Stop the scanner to change the device or capture width.')) : null);
      return;
    }
    const patchDevice = (d) => {
      // Another dongle may sit on another antenna - its Bias-T starts off again.
      const patch = { driver: d.driver, device_args: d.args, bias_tee: false };
      if (d.default_rate_hz && (d.family === 'airspyhf' ? c.device.sample_rate_hz > 912e3 : ![2.5e6, 3e6, 6e6, 10e6].includes(c.device.sample_rate_hz))) patch.sample_rate_hz = d.default_rate_hz;
      patchConfig({ device: patch });
      renderDevice();
    };
    const sel = select(groups.map((g, i) => [i, stripMethod(g.entries[0].label)]), groups.indexOf(myGroup), (v) => {
      if (takenByExtra(groups[+v], c.device.extra_devices || [])) { toast(t('An extra dongle already uses this receiver.'), 'bad'); renderDevice(); return; }
      patchDevice(groups[+v].entries[0]);
    });
    const methods = myGroup.entries.length > 1
      ? select(myGroup.entries.map((d, i) => [i, methodLabel(d.method)]), myGroup.entries.indexOf(here), (v) => patchDevice(myGroup.entries[+v]))
      : null;
    const bias = biasTeeToggle(c.device.bias_tee, (v) => { patchConfig({ device: { bias_tee: v } }); renderDevice(); });
    // Network receivers (rtl_tcp and SpyServer): nothing to detect, so their address is typed here.
    const netEntry = devices.find((d) => d.driver === c.device.driver && isNetwork(d.driver));
    const netArgsOf = (args) => Object.fromEntries((args || '').split(',').filter((kv) => kv.includes('=')).map((kv) => kv.split(/=(.*)/s).slice(0, 2)));
    const showAddr = (driver, args) => {
      if (driver === 'spyserver') return (args || '').trim();
      const a = netArgsOf(args);
      return a.host ? `${a.host.includes(':') ? `[${a.host}]` : a.host}${a.port && a.port !== '1234' ? ':' + a.port : ''}` : '';
    };
    const parseAddr = (driver, text) => {
      const raw = text.trim().replace(/^(tcp|sdr):\/\//, '');
      if (driver === 'spyserver') return raw;
      const m = raw.match(/^\[(.+)\](?::(\d+))?$/) || (raw.split(':').length > 2 ? [raw, raw] : raw.match(/^(.*?)(?::(\d+))?$/));
      return m && m[1] ? `host=${m[1]},port=${m[2] || 1234}` : '';
    };
    const addrInput = (driver, args, onset) => h('input', {
      type: 'text', placeholder: driver === 'spyserver' ? '192.168.1.20:5555' : '192.168.1.20:1234',
      spellcheck: false, autocapitalize: 'off', value: showAddr(driver, args),
      onchange: (e) => onset(parseAddr(driver, e.target.value)),
    });
    const addrLabel = (driver) => (driver === 'spyserver' ? t('SpyServer address') : t('rtl_tcp address'));
    const addr = isNetwork(c.device.driver) ? addrInput(c.device.driver, c.device.device_args, (args) => { if (netEntry) netEntry.args = args; patchConfig({ device: { device_args: args } }); }) : null;
    const bw = h('input', { type: 'number', min: 0.25, max: 61.44, step: 0.01, value: (c.device.sample_rate_hz / 1e6).toFixed(2), onchange: (e) => patchConfig({ device: { sample_rate_hz: +e.target.value * 1e6 } }) });
    const ants = knownAntennas();
    const showAnt = supportsAntennaSwitch(c.device.driver) || !!c.device.antenna;
    const antInput = showAnt
      ? (ants.length
        ? select([['', t('Driver default')], ...[...new Set([...ants, c.device.antenna].filter(Boolean))].map((a) => [a, a])], c.device.antenna || '', (v) => patchConfig({ device: { antenna: v } }))
        : h('input', { value: c.device.antenna || '', placeholder: t('Driver default'), onchange: (e) => patchConfig({ device: { antenna: e.target.value.trim() } }) }))
      : null;
    // Experimental: more dongles scanning together - each takes its share of the capture windows.
    // An extra dongle must be a specific one - and never a simulation next to real hardware (fake
    // transmissions in the library, part of the band no longer really listened to).
    const sim = c.device.driver === 'simulated';
    const usable = usableFor(sim);
    const extraGroups = groups.filter((g) => g.entries.some(usable));
    const setExtra = (list) => { patchConfig({ device: { extra_devices: list } }); renderDevice(); };
    const extraInputs = [];
    const extraRows = extra.map((x, i) => {
      const mine = groupOfExtra(extraGroups, x);
      const taken = heldGroups(extraGroups, myGroup.group, extra, i);
      const options = extraGroups.filter((g) => g === mine || !taken.has(g.group));
      const setMine = (patch) => setExtra(extra.map((e, j) => (j === i ? { ...e, ...patch } : e)));
      const pickGroup = (g) => {
        const d = g.entries.find(usable);
        setMine({ driver: d.driver, device_args: isNetwork(d.driver) ? '' : d.args, bias_tee: false });
      };
      const s = select([...(mine ? [] : [[-1, t('(not connected)')]]), ...options.map((g) => [extraGroups.indexOf(g), stripMethod(g.entries[0].label)])],
        mine ? extraGroups.indexOf(mine) : -1, (v) => pickGroup(extraGroups[+v]));
      const entries = mine ? mine.entries.filter(usable) : [];
      const xMethod = entries.length > 1
        ? select(entries.map((d, k) => [k, methodLabel(d.method)]), Math.max(0, entries.findIndex((d) => d.driver === x.driver)), (v) => setMine({ driver: entries[+v].driver, device_args: entries[+v].args }))
        : null;
      const xAddr = isNetwork(x.driver) ? addrInput(x.driver, x.device_args, (args) => setMine({ device_args: args })) : null;
      const del = h('button.icon.ghost', { title: t('Remove'), onclick: () => setExtra(extra.filter((_, j) => j !== i)) }, icon('x'));
      const xBias = biasTeeToggle(!!x.bias_tee, (v) => setMine({ bias_tee: v }));
      extraInputs.push(s, ...(xMethod ? [xMethod] : []), ...(xAddr ? [xAddr] : []), del, xBias.querySelector('input'));
      const xRange = rangeFields(x.range_start_hz || 0, x.range_stop_hz || 0, (p) => setMine(p));
      // Receivers differ: a HackRF can capture 10 MHz where an RTL-SDR takes 2.4. Empty = the same as the first one.
      const xWidth = h('input', {
        type: 'number', min: 0.25, max: 61.44, step: 0.01, placeholder: t('same as the first'), value: x.sample_rate_hz ? (x.sample_rate_hz / 1e6).toFixed(2) : '',
        onchange: (e) => setMine({ sample_rate_hz: e.target.value ? Math.round(+e.target.value * 1e6) : 0 }),
      });
      extraInputs.push(xWidth);
      const twice = isTwice(c.device, extra, i);
      return h('div.col', { style: { gap: '6px' } }, h('label.field', t('Dongle {n}', { n: i + 2 }), h('div.row', s, del)),
        xMethod ? h('label.field', t('Access method'), xMethod) : null,
        xAddr ? h('label.field', addrLabel(x.driver), xAddr) : null,
        twice ? h('span.small', { style: { color: 'var(--orange)' } }, t('This receiver is already used above - it can only be opened once.')) : null,
        h('label.field', t('Capture width (MHz)'), xWidth), xBias, xRange);
    });
    const add = h('button.ghost.small', {
      onclick: () => {
        const g = nextGroup(extraGroups, myGroup.group, c.device, extra);
        if (!g) { toast(t('No other SDR device found - plug it in, then reload this page.'), 'bad'); return; }
        const d = g.entries.find(usable);
        setExtra([...extra, { driver: d.driver, device_args: isNetwork(d.driver) ? '' : d.args }]);
      },
    }, icon('plus'), t('Scan with another dongle (experimental)'));
    const refreshBtn = h('button.icon.ghost', {
      title: t('Refresh devices'),
      onclick: async () => {
        refreshBtn.disabled = true;
        try { await loadSettings({ refreshDevices: true }); renderDevice(); } catch (e) { errorToast(e); refreshBtn.disabled = false; }
      },
    }, icon('refresh'));
    deviceInputs = [sel, ...(methods ? [methods] : []), ...(addr ? [addr] : []), bw, ...(antInput ? [antInput] : []), bias.querySelector('input'), add, refreshBtn, ...extraInputs];
    mount(device,
      h('div.card-head', h('h2', t('SDR device')), refreshBtn, toggleBtn),
      h('div.fields',
        h('label.field', t('Device'), sel),
        methods ? h('label.field', t('Access method'), methods) : null,
        addr ? h('label.field', addrLabel(c.device.driver), addr) : null,
        h('label.field', t('Capture width (MHz)'), bw),
        antInput ? h('label.field', t('Antenna input'), antInput) : null),
      addr ? h('span.faint.small', c.device.driver === 'spyserver'
        ? t('A remote Airspy, Airspy HF+ or RTL-SDR through SpyServer (host or host:port, default port 5555). Works without local drivers; retuning over the network is slower than with a local dongle.')
        : t('The RTL-SDR on another computer, through its rtl_tcp server (host or host:port, default port 1234). It serves one program at a time, the stream is not encrypted - use it on a trusted network. Retuning takes longer than with a local dongle, so scanning many windows is slower.')) : null,
      methods ? h('span.faint.small', t('How FalconSDR talks to this receiver. The first choice is the default; the other one is the fallback when it will not open, and a way to compare.')) : null,
      missingNotice,
      rspNotice,
      bias,
      rangeFields(c.device.range_start_hz || 0, c.device.range_stop_hz || 0, (p) => { patchConfig({ device: p }); renderDevice(); }),
      ...extraRows,
      extra.length ? h('span.faint.small', t('The scan plan is split between all dongles - each scans its own share of the windows, so a full cycle is that much shorter. You hear one dongle at a time; the others keep recording.')) : null,
      extra.some((x) => x.sample_rate_hz && x.sample_rate_hz !== c.device.sample_rate_hz)
        ? h('span.faint.small', t('Receivers with different capture widths split the scan in proportion to their width, and a wide one joins neighbouring windows into one. The processor must keep up: a 30 ms block of a 10 MHz capture takes about 20 ms to analyse.')) : null,
      add,
      h('span.faint.small.lockhint', t('Stop the scanner to change the device or capture width.')),
      // Picked by USB order (no serial of its own) - that order can change when dongles are replugged.
      devices.some((d) => /(^|,)index=/.test(d.args)) ? h('span.faint.small', t('Some dongles share a serial number (often 00000001) and are told apart only by USB order, which can change after replugging. To keep your choice for good, give each one its own serial with rtl_eeprom -s.')) : null,
      isWindows() && !isSdrplay(c.device.driver) ? h('button.ghost.small', { onclick: () => driverHelp() }, t('Dongle not detected? Driver (Zadig) instructions')) : null);
    lockDevice(S.live && S.live.running, !!(S.live && S.live.state === 'RECONNECTING'));
  }
  // Antenna range: optional and per dongle; 0 in the config = no limit on that side. Applies live
  // (the scan plan is rebuilt), so unlike the device itself it stays editable while scanning.
  function rangeFields(startHz, stopHz, set) {
    const mhz = (hz) => (hz ? String(+(hz / 1e6).toFixed(6)) : '');
    const field = (hz, label, key) => h('input', {
      type: 'number', min: 0, step: 0.001, placeholder: t('no limit'), 'aria-label': `${t('Antenna range (MHz)')}: ${label}`, value: mhz(hz),
      onchange: (e) => set({ [key]: Math.max(0, Math.round((+e.target.value || 0) * 1e6)) }),
    });
    return h('div.col', { style: { gap: '4px' } },
      h('label.field', t('Antenna range (MHz)'), h('div.row', field(startHz, t('From'), 'range_start_hz'), h('span.faint', '–'), field(stopHz, t('To'), 'range_stop_hz'))),
      h('span.faint.small', t('Optional. This dongle scans only inside this range - for one on an antenna made for a single band, e.g. 144 to 146 for 2 m. Empty = no limit.')));
  }

  // Off by default: DC on the antenna cable can damage what's on it.
  function biasTeeToggle(on, set) {
    return toggle(t('Bias-T (antenna power)'), on, async (v, e) => {
      if (v && !(await confirmBiasTee())) { e.target.checked = false; return; }
      set(v);
    }, { hint: on ? t('On while scanning - powers an LNA or active antenna') : null });
  }

  async function confirmBiasTee() {
    return (await modal(t('Turn on Bias-T?'), h('div.col', { style: { gap: '10px' } },
      h('p', t('Bias-T sends about 4.5 V DC up the antenna cable to power an LNA or an active antenna.')),
      h('p', t('Turn it on only when such a device is connected and your dongle supports it (e.g. RTL-SDR Blog V3/V4). A DC-shorted antenna, a splitter or other equipment on the cable can be damaged - and so can the dongle.')),
      h('p.small.muted', t('FalconSDR switches it off whenever scanning stops.'))),
    // The safe choice is the prominent one, and last - the button a dialog focuses (Enter):
    // people click the highlighted button, and here that must not be the risky one.
    [[t('Turn on'), true, 'ghost'], [t('Cancel'), false, 'primary']])) === true;
  }

  function lockDevice(running, reconnecting = false) {
    const stateKey = `${!!running}:${!!reconnecting}`;
    if (lastDeviceRunning !== stateKey) {
      lastDeviceRunning = stateKey;
      if (deviceExpanded === null) { renderDevice(); return; }
    }
    deviceInputs.forEach((el) => { el.disabled = !!running; });
    const hint = device.querySelector('.lockhint');
    if (hint) hint.classList.toggle('hidden', !running);
  }

  // ---------------------------------------------------------- bands
  function bandsSection() {
    const c = cfg();
    const scheduled = c.schedule.enabled;
    const locked = scheduleLocked();
    const enabledChannels = S.settings.channels.filter((ch) => ch.enabled).length;
    const custom = c.bands.filter(hasOverrides).length;
    return [
      scheduled ? h('div.notice', icon('clock'), h('span', { style: { flex: '1 1 220px' } }, locked
        ? t('Schedule mode is on - the schedule decides what is scanned.')
        : t('Schedule mode is on - these switches apply only outside its time ranges.')),
        h('a', { href: '#/schedule' }, t('Open the schedule →'))) : null,
      custom ? h('div.row.wrap.small.muted',
        t('{n} of {total} bands use their own settings instead of the Receiver panel.', { n: custom, total: c.bands.length }),
        h('button.ghost.small', {
          onclick: async () => {
            if (!(await confirmDialog(t('Use the general settings everywhere'), t('Remove the own settings (trigger, times, gain, noise reduction) of all {n} bands? From then on every band follows the Receiver panel.', { n: custom }), t('Use general settings')))) return;
            c.bands.forEach(clearOverrides);
            patchConfig({ bands: c.bands });
            renderBands();
          },
        }, icon('refresh'), t('Use general settings in all bands'))) : null,
      c.bands.length ? c.bands.map((b, i) => bandRow(b, i)) : nothingChosen() ? firstChoice() : h('div.empty', t('Nothing to scan yet - add a band preset or a frequency below.')),
      h('div.row.wrap', presetPicker(addBand),
        h('button', { onclick: async () => addBand(await askCustomRange()) }, icon('plus'), t('Custom range')),
        h('button', { onclick: async () => addBand(await askSingleFrequency()) }, icon('plus'), t('Single frequency')),
        h('a', { href: '#/settings/presets', style: { marginLeft: 'auto' } }, t('Edit band presets →'))),
      h('div.setting',
        h('div', toggle(t('Memory List'), c.memory_list_enabled, (v) => patchConfig({ memory_list_enabled: v }),
          { hint: t('{n} enabled channels', { n: enabledChannels }), disabled: locked })),
        h('a', { href: '#/channels' }, t('Edit channels →'))),
    ];
  }

  const nothingChosen = () => !cfg().bands.length && !cfg().schedule.enabled && !(cfg().memory_list_enabled && S.settings.channels.some((ch) => ch.enabled));

  // Nothing chosen yet (a new installation): the presets as buttons instead of an empty list.
  function firstChoice() {
    return h('div.col', { style: { gap: '10px' } },
      h('p', { style: { margin: 0 } }, h('b', t('What do you want to listen to?')), ' ', h('span.muted', t('Pick a band to start with - you can add more any time.'))),
      h('div.band-picks', { style: { justifyContent: 'flex-start', flex: 'none' } }, S.settings.presets.filter((p) => !isDigitalMod(p.modulation)).map((p) => {
        const [, name, range] = t(p.label).match(/^(.*?)\s*\(([^()]*)\)$/) || [null, t(p.label), `${fmtExact(p.start_hz)} – ${fmtExact(p.stop_hz)} MHz`];
        return h('button.band-pick', { type: 'button', title: t(p.tooltip), onclick: () => addBand(presetBand(p)) }, h('b', name), h('span', range));
      })));
  }

  // The switches only matter while the schedule can fall back to them.
  function scheduleLocked() {
    const s = cfg().schedule;
    return s.enabled && s.outside !== 'normal';
  }

  function addBand(b) {
    if (!b) return;
    cfg().bands.push(b);
    patchConfig({ bands: cfg().bands });
    renderBands();
  }

  const expanded = new Set();

  // Moves a band; the solo choice is an index on the server, so it follows the band.
  async function moveBand(from, to) {
    const bands = cfg().bands;
    if (from === to || to < 0 || to >= bands.length) return;
    const solo = S.live && S.live.solo_band;
    const soloBand = solo != null ? bands[solo] : null;
    bands.splice(to, 0, bands.splice(from, 1)[0]);
    expanded.clear();
    await patchConfig({ bands });
    if (soloBand) api.post('/api/scanner/solo', { band: bands.indexOf(soloBand) }).catch(errorToast);
    renderBands();
    const grip = bandsBody.querySelectorAll('.grip')[to];
    if (grip && document.activeElement === document.body) grip.focus();
  }

  // Drag by the handle with pointer events (mouse and touch alike); arrows move it from the keyboard.
  function bandGrip(i) {
    let gap = null;
    const row = () => grip.closest('.band');   // the row does not exist yet while its parts are built
    const rows = () => [...bandsBody.querySelectorAll('.band')];
    const clear = () => rows().forEach((r) => r.classList.remove('drop-before', 'drop-after'));
    const grip = h('button.icon.ghost.grip', {
      title: t('Drag to change the order'),
      onpointerdown: (e) => {
        if (e.button) return;
        grip.setPointerCapture(e.pointerId);
        row().classList.add('dragging');
        gap = i;
      },
      onpointermove: (e) => {
        if (gap === null) return;
        const all = rows();
        gap = all.findIndex((r) => { const b = r.getBoundingClientRect(); return e.clientY < b.top + b.height / 2; });
        if (gap < 0) gap = all.length;
        clear();
        if (gap < all.length) all[gap].classList.add('drop-before'); else all[all.length - 1].classList.add('drop-after');
      },
      onpointerup: () => {
        if (gap === null) return;
        const to = gap > i ? gap - 1 : gap;
        gap = null; clear(); row().classList.remove('dragging');
        moveBand(i, to);
      },
      onpointercancel: () => { gap = null; clear(); row().classList.remove('dragging'); },
      onkeydown: (e) => {
        const d = e.key === 'ArrowUp' ? -1 : e.key === 'ArrowDown' ? 1 : 0;
        if (d) { e.preventDefault(); moveBand(i, i + d); }
      },
    }, icon('grip'));
    return grip;
  }

  function bandRow(b, i) {
    const save = () => patchConfig({ bands: cfg().bands });
    const solo = S.live && S.live.solo_band === i;
    const custom = hasOverrides(b);
    const row = h('div.band', { class: (b.enabled ? '' : 'disabled') + (solo ? ' solo' : '') },
      h('div.band-main',
        cfg().bands.length > 1 ? bandGrip(i) : null,
        h('label.switch', h('input', {
          type: 'checkbox', checked: b.enabled, disabled: scheduleLocked(),
          title: scheduleLocked() ? t('Schedule mode is on') : t('Scan this band'),
          onchange: (e) => { b.enabled = e.target.checked; save(); row.classList.toggle('disabled', !b.enabled); },
        })),
        h('div.grow',
          h('div.title.ellipsis', b.label || t('(unnamed)'), custom ? h('span.chip.accent', { style: { marginLeft: '8px' } }, t('own settings')) : null),
          h('div.range', bandRange(b))),
        h('button.icon.ghost', { class: solo ? 'on' : '', title: solo ? t('Back to scanning everything') : t('Scan only this band for now'), onclick: () => api.post('/api/scanner/solo', { band: solo ? null : i }).catch(errorToast) }, icon('headphones')),
        h('button.icon.ghost', { title: t('Edit'), onclick: () => { expanded.has(i) ? expanded.delete(i) : expanded.add(i); renderBands(); } }, icon(expanded.has(i) ? 'chevron' : 'edit')),
        h('button.icon.ghost', {
          title: t('Remove'), onclick: async () => {
            if (!(await confirmDialog(t('Remove band'), t('Remove “{name}” from the scan list?', { name: b.label || t('(unnamed)') }), t('Remove'), true))) return;
            cfg().bands.splice(i, 1); expanded.clear(); save(); renderBands();
          },
        }, icon('trash'))));
    if (expanded.has(i)) row.append(bandEditor(b, save, renderBands));
    return row;
  }

  // ---------------------------------------------------------- keyboard shortcuts
  const onKey = (e) => {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.repeat && !e.key.startsWith('Arrow')) return;
    const active = document.activeElement;
    if ((active && active.matches('textarea, select, input:not([type=checkbox])')) || document.querySelector('.modal-back')) return;
    const k = e.key.toLowerCase();
    const running = !!(S.live && S.live.running);
    if (k === 'm') { e.preventDefault(); liveAudio.toggle().catch(errorToast); }
    else if (k === 's' && running) { e.preventDefault(); command('skip'); }
    else if (k === 'b' && running) { e.preventDefault(); command('blacklist'); }
    else if (k === 'h' && running) { e.preventDefault(); toggleHold(); }
    else if (e.key === 'Escape' && liveAudio.tap) { e.preventDefault(); releaseTap(true); }
    else if (e.key === 'ArrowLeft' && liveAudio.tap) { e.preventDefault(); nudgeTap(-1); }
    else if (e.key === 'ArrowRight' && liveAudio.tap) { e.preventDefault(); nudgeTap(1); }
  };
  document.addEventListener('keydown', onKey);

  // ---------------------------------------------------------- wiring
  renderQuick();
  renderDevice();
  renderBands();
  renderAudio();
  renderLive();
  syncLiveMsgsPolling();
  offs.push(on('live', renderLive), on('audio', renderAudio), on('settings', () => { renderQuick(); renderDevice(); renderBands(); syncLiveMsgsPolling(); }));
  let lastSolo = S.live && S.live.solo_band;
  offs.push(on('live', (live) => { if (live.solo_band !== lastSolo) { lastSolo = live.solo_band; renderBands(); } }));
  return { destroy() { dead = true; offs.forEach((f) => f()); document.removeEventListener('keydown', onKey); setFastPolling(false); spectrum.destroy(); clearInterval(addonPoll); clearInterval(liveMsgTimer); } };
}

// Spectrum line + scrolling waterfall of the current capture window.
function spectrumPainter(canvas, axis, tip, { lookup, onClick, getTapFreq }) {
  const SPEC_H = 140;
  const ctx = canvas.getContext('2d');
  const water = document.createElement('canvas');
  const wctx = water.getContext('2d');
  let lo = -100, hi = -20, window_ = '';
  let last = null;
  let hoverFrac = null;

  function resize() {
    const dpr = window.devicePixelRatio || 1;
    // Rounded: a canvas width is whole pixels - at 125% zoom an unrounded one never
    // matched, so every frame "resized" and wiped the waterfall.
    const w = Math.round(Math.max(200, canvas.clientWidth) * dpr);
    if (canvas.width !== w) {
      canvas.width = w; canvas.height = 260 * dpr;
      water.width = w; water.height = (260 - SPEC_H) * dpr;
    }
    return dpr;
  }
  const ro = new ResizeObserver(() => { resize(); draw(last, true); });
  ro.observe(canvas);

  function fracFromEvent(e) {
    const rect = canvas.getBoundingClientRect();
    if (!rect.width) return null;
    return Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
  }

  function updateTip(e, frac) {
    if (!last || frac === null) { tip.classList.add('hidden'); return; }
    const hz = last.f0 + frac * (last.f1 - last.f0);
    const info = lookup ? lookup(hz) : { name: '' };
    const text = airbandChannel(hz) || fmtMHz(hz, 3);
    tip.textContent = info.name ? `${text} MHz · ${info.name}` : `${text} MHz`;
    tip.classList.remove('hidden');
    const rect = canvas.getBoundingClientRect();
    const px = frac * rect.width;
    const flip = px > rect.width * 0.65;
    tip.style.left = flip ? 'auto' : `${Math.round(px + 10)}px`;
    tip.style.right = flip ? `${Math.round(rect.width - px + 10)}px` : 'auto';
    if (e) tip.style.top = `${Math.max(6, Math.min(rect.height - 28, Math.round(e.clientY - rect.top - 14)))}px`;
  }

  const onMove = (e) => {
    hoverFrac = fracFromEvent(e);
    updateTip(e, hoverFrac);
    if (last) draw(last, true);
  };
  const onLeave = () => {
    hoverFrac = null;
    tip.classList.add('hidden');
    if (last) draw(last, true);
  };
  const onCanvasClick = (e) => {
    if (!last || !onClick) return;
    const frac = fracFromEvent(e);
    if (frac === null) return;
    onClick(last.f0 + frac * (last.f1 - last.f0));
  };
  canvas.addEventListener('pointermove', onMove);
  canvas.addEventListener('pointerleave', onLeave);
  canvas.addEventListener('click', onCanvasClick);

  let lastDark = null;
  function isDarkTheme() {
    const th = document.documentElement.dataset.theme;
    return th === 'dark' || (th !== 'light' && window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches);
  }

  function color(v, dark) {
    const stops = dark
      ? [[5, 9, 30], [20, 60, 140], [30, 170, 220], [250, 220, 70], [250, 70, 50]]
      : [[236, 241, 248], [147, 197, 253], [29, 111, 216], [234, 112, 12], [215, 25, 32]];
    const x = Math.max(0, Math.min(0.999, v)) * (stops.length - 1);
    const i = Math.floor(x), f = x - i;
    return stops[i].map((c, k) => Math.round(c + (stops[i + 1][k] - c) * f));
  }

  function draw(sp, redrawOnly = false) {
    const dpr = resize();
    const dark = isDarkTheme();
    if (lastDark !== null && lastDark !== dark) wctx.clearRect(0, 0, water.width, water.height);
    lastDark = dark;
    const W = canvas.width, SH = SPEC_H * dpr;
    ctx.fillStyle = dark ? '#050913' : '#f6f7fb';
    ctx.fillRect(0, 0, W, canvas.height);
    if (!sp || !sp.db.length) {
      ctx.fillStyle = dark ? '#5f6b85' : '#636366';
      ctx.font = `${12 * dpr}px system-ui`;
      ctx.fillText(t('No data - start the scanner'), 14 * dpr, 24 * dpr);
      axis.replaceChildren();
      tip.classList.add('hidden');
      return;
    }
    last = sp;
    const db = sp.db;
    const key = `${sp.f0}-${sp.f1}`;
    if (key !== window_) { window_ = key; wctx.clearRect(0, 0, water.width, water.height); }
    const mn = Math.min(...db), mx = Math.max(...db, sp.trigger);
    lo += ((mn - 6) - lo) * 0.2;
    hi += ((mx + 8) - hi) * 0.2;
    const y = (v) => SH - ((v - lo) / (hi - lo)) * SH;
    // grid
    ctx.strokeStyle = dark ? 'rgba(120,140,180,.12)' : 'rgba(30,41,59,.09)';
    ctx.lineWidth = 1;
    for (let g = Math.ceil(lo / 10) * 10; g < hi; g += 10) { ctx.beginPath(); ctx.moveTo(0, y(g)); ctx.lineTo(W, y(g)); ctx.stroke(); }
    // clicked/monitored frequency guide behind the spectrum so narrow AM peaks stay unobstructed
    const tapFreq = getTapFreq ? getTapFreq() : null;
    const tx = (tapFreq !== null && sp.f1 > sp.f0 && tapFreq >= sp.f0 && tapFreq <= sp.f1)
      ? ((tapFreq - sp.f0) / (sp.f1 - sp.f0)) * W : null;
    if (tx !== null) {
      ctx.save();
      ctx.strokeStyle = dark ? 'rgba(52,211,153,.35)' : 'rgba(5,150,105,.45)';
      ctx.lineWidth = 1.2 * dpr;
      ctx.setLineDash([3 * dpr, 3 * dpr]);
      ctx.beginPath(); ctx.moveTo(tx, 0); ctx.lineTo(tx, SH); ctx.stroke();
      ctx.restore();
    }
    // spectrum fill + line
    const accent = dark ? (sp.custom ? '#c084fc' : '#38bdf8') : (sp.custom ? '#7c3aed' : '#0066cc');
    const grad = ctx.createLinearGradient(0, 0, 0, SH);
    if (dark) {
      grad.addColorStop(0, sp.custom ? 'rgba(192,132,252,.45)' : 'rgba(56,189,248,.45)');
      grad.addColorStop(1, 'rgba(56,189,248,0)');
    } else {
      grad.addColorStop(0, sp.custom ? 'rgba(124,58,237,.22)' : 'rgba(0,102,204,.22)');
      grad.addColorStop(1, 'rgba(0,102,204,.02)');
    }
    ctx.beginPath();
    ctx.moveTo(0, SH);
    db.forEach((v, i) => ctx.lineTo((i / (db.length - 1)) * W, y(v)));
    ctx.lineTo(W, SH);
    ctx.fillStyle = grad;
    ctx.fill();
    ctx.beginPath();
    db.forEach((v, i) => (i ? ctx.lineTo : ctx.moveTo).call(ctx, (i / (db.length - 1)) * W, y(v)));
    ctx.strokeStyle = accent;
    ctx.lineWidth = 1.5 * dpr;
    ctx.stroke();
    // trigger
    ctx.setLineDash([6 * dpr, 4 * dpr]);
    ctx.strokeStyle = dark ? '#fbbf24' : '#d97706';
    ctx.lineWidth = 1.3 * dpr;
    ctx.beginPath(); ctx.moveTo(0, y(sp.trigger)); ctx.lineTo(W, y(sp.trigger)); ctx.stroke();
    ctx.setLineDash([]);
    // waterfall: shift down one row, paint the new one on top
    if (!redrawOnly) {
      const row = wctx.createImageData(water.width, 1);
      for (let x = 0; x < water.width; x++) {
        const v = db[Math.floor((x / water.width) * db.length)];
        const [r, g, b] = color((v - lo) / (hi - lo), dark);
        row.data.set([r, g, b, 255], x * 4);
      }
      wctx.drawImage(water, 0, 1 * dpr);
      for (let k = 0; k < Math.max(1, Math.round(dpr)); k++) wctx.putImageData(row, 0, k);
    }
    // In light mode, keep the unwritten lower waterfall area clean pale slate matching noise floor
    if (!dark) {
      ctx.fillStyle = '#ecf1f8';
      ctx.fillRect(0, SH, W, canvas.height - SH);
    }
    ctx.drawImage(water, 0, SH);
    // clicked/monitored frequency edge ticks + faint waterfall guide (signal curve stays clear above)
    if (tx !== null) {
      ctx.save();
      ctx.strokeStyle = dark ? 'rgba(52,211,153,.28)' : 'rgba(5,150,105,.38)';
      ctx.lineWidth = 1 * dpr;
      ctx.setLineDash([3 * dpr, 4 * dpr]);
      ctx.beginPath(); ctx.moveTo(tx, SH); ctx.lineTo(tx, canvas.height); ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = dark ? '#34d399' : '#059669';
      ctx.beginPath(); ctx.moveTo(tx - 4.5 * dpr, 0); ctx.lineTo(tx + 4.5 * dpr, 0); ctx.lineTo(tx, 6.5 * dpr); ctx.closePath(); ctx.fill();
      ctx.beginPath(); ctx.moveTo(tx - 4.5 * dpr, canvas.height); ctx.lineTo(tx + 4.5 * dpr, canvas.height); ctx.lineTo(tx, canvas.height - 6.5 * dpr); ctx.closePath(); ctx.fill();
      ctx.restore();
    }
    // hover crosshair
    if (hoverFrac !== null) {
      const hx = hoverFrac * W;
      ctx.strokeStyle = dark ? 'rgba(255,255,255,.55)' : 'rgba(29,29,31,.45)';
      ctx.lineWidth = 1 * dpr;
      ctx.beginPath(); ctx.moveTo(hx, 0); ctx.lineTo(hx, canvas.height); ctx.stroke();
    }
    const mid = (sp.f0 + sp.f1) / 2;
    axis.replaceChildren(...[sp.f0, mid, sp.f1].map((f) => h('span', `${fmtMHz(f, 3)} MHz`)));
  }

  return {
    draw: (sp) => draw(sp),
    redraw: () => last && draw(last, true),
    destroy: () => {
      ro.disconnect();
      canvas.removeEventListener('pointermove', onMove);
      canvas.removeEventListener('pointerleave', onLeave);
      canvas.removeEventListener('click', onCanvasClick);
    },
  };
}
