// App-wide state: server settings (config, Memory List, blacklist, presets...),
// the live scanner snapshot (polled), and tiny pub/sub so views can react.
import { api, errorToast, h, lang, modal, setCh833, t } from './core.js';

export const S = {
  settings: null,   // GET /api/settings
  live: null,       // GET /api/live
  log: [],
  logId: 0,
  spectrumReceiver: null,  // null = follow active/audible receiver, else 0..N-1
  tapHeldReceiver: null,   // receiver index auto-held by click-to-listen (survives tab switches)
};

const listeners = {};
export function on(event, fn) { (listeners[event] ||= new Set()).add(fn); return () => listeners[event].delete(fn); }
export function emit(event, data) { (listeners[event] || []).forEach((fn) => fn(data)); }

export const cfg = () => S.settings.config;

// Airband carriers somebody typed as 8.33 names - in the Memory List or as a single frequency - are shown as typed.
const nameChannels = () => {
  const typed = [...S.settings.channels, ...cfg().bands.filter((b) => b.start_hz === b.stop_hz).map((b) => ({ freq_hz: b.start_hz, ch833: b.ch833 }))];
  const { acars_frequencies_hz: acars = [], vdl2_frequencies_hz: vdl2 = [] } = cfg().addons;       // data: never 8.33 channels
  setCh833(typed, cfg().airband_names === '833' ? [...acars, ...vdl2, ...typed.filter((c) => !c.ch833 && c.freq_hz % 25000 === 0).map((c) => c.freq_hz)] : null);
};

export async function loadSettings({ refreshDevices = false } = {}) {
  S.settings = await api.get('/api/settings' + (refreshDevices ? '?refresh_devices=1' : ''));
  nameChannels();
  emit('settings');
  return S.settings;
}

// Merge a partial config change locally right away (UI stays snappy), then
// persist; sliders call the debounced variant while dragging.
function mergeLocal(target, patch) {
  for (const [k, v] of Object.entries(patch)) {
    if (v && typeof v === 'object' && !Array.isArray(v) && target[k] && typeof target[k] === 'object') mergeLocal(target[k], v);
    else target[k] = v;
  }
}

let pending = {};
let flushTimer = null;
async function sendPending() {
  clearTimeout(flushTimer);
  flushTimer = null;
  if (!Object.keys(pending).length) return;
  const patch = pending;
  pending = {};
  try { await api.post('/api/config', patch); } catch (e) { errorToast(e); }
}

export function patchConfig(patch) {
  mergeLocal(S.settings.config, patch);
  mergeLocal(pending, JSON.parse(JSON.stringify(patch)));
  if (patch.bands) { pending.bands = S.settings.config.bands; }  // bands always go as a whole list
  nameChannels();
  emit('config');
  clearTimeout(flushTimer);
  flushTimer = setTimeout(sendPending, 350);
}

export async function patchConfigNow(patch) {
  mergeLocal(S.settings.config, patch);
  mergeLocal(pending, JSON.parse(JSON.stringify(patch)));
  if (patch.bands) { pending.bands = S.settings.config.bands; }
  nameChannels();
  emit('config');
  await sendPending();
}

export async function saveChannels(channels) {
  const prev = S.settings.channels;
  S.settings.channels = channels;
  nameChannels();
  emit('channels');
  try {
    await api.put('/api/channels', channels);
    return true;
  } catch (e) {
    S.settings.channels = prev;
    nameChannels();
    emit('channels');
    errorToast(e);
    return false;
  }
}

export async function saveBlacklist(blacklist) {
  const prev = S.settings.blacklist;
  S.settings.blacklist = blacklist;
  emit('blacklist');
  try {
    await api.put('/api/blacklist', blacklist);
    return true;
  } catch (e) {
    S.settings.blacklist = prev;
    emit('blacklist');
    errorToast(e);
    return false;
  }
}

export function channelName(freqKhz) {
  const c = S.settings.channels.find((ch) => Math.round(ch.freq_hz / 1000) === freqKhz);
  return c ? c.name : '';
}

// ---------------------------------------------------------------- live polling
let fast = false;
let timer = null;
export function setFastPolling(v) { fast = v; schedule(0); }

async function poll() {
  try {
    const q = S.spectrumReceiver !== null ? `&receiver=${S.spectrumReceiver}` : '';
    const live = await api.get('/api/live?since_log=' + S.logId + q);
    S.live = live;
    // Two polls can overlap (setFastPolling) - append each entry once.
    const fresh = live.log.filter((e) => e.id > S.logId);
    if (fresh.length) {
      S.log = [...S.log, ...fresh].slice(-100);
      S.logId = fresh[fresh.length - 1].id;
    }
    emit('live', live);
  } catch { /* server restarting - keep trying */ }
  schedule(fast ? 250 : 1500);
}

function schedule(ms) { clearTimeout(timer); timer = setTimeout(poll, ms); }
export function startPolling() { poll(); }

// ---------------------------------------------------------------- legal notices
const LAUNCH_TEXT = () => t('FalconSDR can tune to a wide range of radio frequencies, some of which may be restricted or illegal to listen to or record where you live.\n\nUsing this software does not authorize you to listen to or record any transmission. Radio monitoring and recording laws vary significantly between countries - some places allow listening to most frequencies but restrict recording or sharing what you hear; others restrict listening to non-public or certain public-safety/aviation communications entirely.\n\nYou are solely responsible for knowing and following the laws that apply to you. If you\'re unsure, check your local telecommunications regulations before using the scanning or recording features.');

export async function maybeShowLaunchNotice() {
  const seen = cfg().legal_disclaimer.launch_seen_languages;
  if (seen.includes(lang)) return;
  await modal(t('Before you start'), LAUNCH_TEXT(), [[t('I understand'), true, 'primary']]);
  seen.push(lang);
  api.post('/api/disclaimer', { kind: 'launch', lang }).catch(() => {});
}

// Asked once per installation (config.updates.check is null until answered), after the launch notice - never on
// top of it. An update to a newer version keeps the answer; Settings -> Updates changes it any time.
export async function maybeAskUpdates() {
  if (cfg().updates.check !== null || S.settings.mode === 'client') return;
  const yes = await modal(t('Check for updates?'), h('div.col', { style: { gap: '10px' } },
    h('p', t('FalconSDR can check once a day whether a new version is out and tell you here.')),
    h('p.small.muted', t('It only asks GitHub (github.com) for the number of the latest version - nothing about you, your receiver or your recordings is sent. You can change this any time in Settings → Updates.'))),
  [[t("Don't check"), false, 'ghost'], [t('Check for updates'), true, 'primary']]);
  if (yes === null) return;   // closed with Esc: ask again next time
  await patchConfigNow({ updates: { check: yes } }).catch(errorToast);
}

// Gate shared by every recording-starting action; false = user declined.
export async function confirmRecording() {
  const seen = cfg().legal_disclaimer.recording_seen_languages;
  if (seen.includes(lang)) return true;
  const ok = await modal(t('Before you record'), t("You're about to record for the first time.\n\nRecording radio transmissions can be more restricted than simply listening to them, depending on your country's laws - even where monitoring itself is legal. Make sure you've checked the rules that apply where you live before continuing."),
    [[t('Cancel'), false, 'ghost'], [t('I understand, continue'), true, 'primary']]);
  if (!ok) return false;
  seen.push(lang);
  await api.post('/api/disclaimer', { kind: 'recording', lang });
  return true;
}

// Are the add-ons relevant to this user (one is on, one is running, or something was decoded)? Messages and the
// add-on statistics are only offered then; the Add-ons page is always there to show what exists.
export function addonsInUse() {
  const live = S.live;
  const scheduled = (S.settings.config.schedule.entries || []).some((e) => e.addon || (e.decoders && e.decoders.length));
  return S.settings.config.addons.enabled.some((id) => id !== 'nr_gtcrn') || scheduled || !!(live && live.addon) || !!S.settings.capabilities.addon_messages;
}
