// "Notifications" add-on card (bottom of the Add-ons page): rules that say when something is worth a message, and the
// channels it goes to (ntfy, Telegram, a webhook, MQTT). Everything is saved through /api/notify (channels hold secrets).
import { api, confirmDialog, errorToast, fmtExact, fmtHm, fmtTime, h, seg, select, t, toast, toggle } from '../core.js';

const SOURCES = () => [['recording', t('A transmission is recorded')], ['transcript', t('Words in a transcript')], ['message', t('A decoded message or sensor reading')], ['system', t('Something needs attention')]];
const SYSTEM_EVENTS = () => [['receiver_lost', t('A receiver loses its connection')], ['addon_failed', t('An add-on stops by itself')],
  ['disk_low', t('The recordings disk is almost full')], ['worker_offline', t('A transcribing computer stops responding')]];
const IMPORTANCE = () => [['low', t('Silent')], ['normal', t('Normal')], ['high', t('Important')]];
const DELIVERIES = () => [['now', t('Right away')], ['hourly', t('In a summary every hour')], ['daily', t('In the daily summary')]];
const TRANSCRIPT_WAITS = () => [['0', t('No')], ['60', t('Yes - wait up to 1 minute')], ['300', t('Yes - wait up to 5 minutes')], ['900', t('Yes - wait up to 15 minutes')]];
const DURATIONS = () => [['0', t('any length')], ['2', t('at least 2 s')], ['5', t('at least 5 s')], ['10', t('at least 10 s')], ['30', t('at least 30 s')]];
const ADDONS = () => [['vdl2', 'VDL2'], ['acars', 'ACARS'], ['aprs', 'APRS'], ['rtl_433', t('Sensors')], ['sstv', 'SSTV'], ['cw', 'CW'], ['rtty', 'RTTY'], ['psk', 'PSK']];
const COOLDOWNS = () => [['30', t('30 seconds')], ['60', t('1 minute')], ['300', t('5 minutes')], ['3600', t('1 hour')], ['21600', t('6 hours')], ['86400', t('24 hours')]];
const CHANNEL_TYPES = () => [['ntfy', 'ntfy'], ['telegram', 'Telegram'], ['webhook', t('Webhook')], ['mqtt', 'MQTT']];
// A webhook's format (notifier.py WEBHOOK_FORMATS): what JSON it sends.
const WEBHOOK_FORMATS = () => [['auto', t('Automatic (Discord and Slack by the address, otherwise FalconSDR JSON)')], ['falconsdr', t('FalconSDR JSON')],
  ['slack', t('Slack, Mattermost, Rocket.Chat, Google Chat')], ['discord', 'Discord'], ['teams', 'Microsoft Teams'], ['pagerduty', 'PagerDuty'], ['template', t('Your own JSON template')]];
// The add menu lists the services by name (nobody looks for PagerDuty under "Webhook"); they are webhooks with a format.
const ADD_CHANNEL = () => [['ntfy', 'ntfy'], ['telegram', 'Telegram'], ['webhook:discord', 'Discord'], ['webhook:slack', t('Slack, Mattermost, Rocket.Chat, Google Chat')],
  ['webhook:teams', 'Microsoft Teams'], ['webhook:pagerduty', 'PagerDuty'], ['webhook:auto', t('Webhook (Home Assistant, n8n, Node-RED…)')],
  ['webhook:template', t('Webhook with your own JSON (Gotify, Pushover, Signal…)')], ['mqtt', 'MQTT']];
const PAGERDUTY_URL = 'https://events.pagerduty.com/v2/enqueue';
const TEMPLATE_FIELDS = ['title', 'message', 'rule', 'source', 'frequency_mhz', 'time', 'event', 'link', 'importance', 'secret'];
// Templates to start from; the address and header are filled in only where they are empty or still an example's.
const TEMPLATE_EXAMPLES = () => [
  ['Gotify', { url: 'https://gotify.example.com/message', header_name: 'X-Gotify-Key', template: { title: '{{title}}', message: '{{message}}', priority: 5 } }],
  ['Pushover', { url: 'https://api.pushover.net/1/messages.json', template: { token: '{{secret}}', user: 'YOUR-USER-KEY', title: '{{title}}', message: '{{message}}' } }],
  ['Pushbullet', { url: 'https://api.pushbullet.com/v2/pushes', header_name: 'Access-Token', template: { type: 'note', title: '{{title}}', body: '{{message}}' } }],
  [t('Signal (signal-cli-rest-api)'), { url: 'http://signal.local:8080/v2/send', template: { message: '{{title}}\n{{message}}', number: 'YOUR-NUMBER', recipients: ['THEIR-NUMBER'] } }],
  [t('Apprise API (100+ services)'), { url: 'http://apprise.local:8000/notify/apprise', template: { title: '{{title}}', body: '{{message}}' } }],
  ['Home Assistant', { url: 'http://homeassistant.local:8123/api/webhook/falconsdr', template: { title: '{{title}}', message: '{{message}}', frequency_mhz: '{{frequency_mhz}}', time: '{{time}}', details: '{{event}}' } }],
];
const EXAMPLE_URLS = () => new Set(TEMPLATE_EXAMPLES().map(([, e]) => e.url));

// Rules to start from: a name for the list and the rule's title, the settings, and the field to fill in first.
const TEMPLATES = () => [
  [t('Speech on a chosen frequency, with the recording'), { source: 'recording', freqs: [121.5], speech_only: true, attach_audio: true, cooldown_s: 60 }, 'freqs'],
  [t('Activity on chosen frequencies'), { source: 'recording', freqs: [121.5], speech_only: true, cooldown_s: 300 }, 'freqs'],
  [t('Daily summary of what was heard'), { source: 'recording', speech_only: true, delivery: 'daily', importance: 'low' }, ''],
  [t('Chosen words in a transcript'), { source: 'transcript', text_any: 'mayday, pan pan', attach_audio: true, importance: 'high', cooldown_s: 300 }, 'text_any'],
  [t('Words in ACARS / VDL2 messages'), { source: 'message', addons: ['vdl2', 'acars'], text_any: 'MAYDAY, PAN PAN, FUEL', cooldown_s: 300 }, 'text_any'],
  [t('A particular aircraft, station or device'), { source: 'message', addons: ['vdl2', 'acars'], who: '', cooldown_s: 3600 }, 'who'],
  [t('An APRS station within a distance'), { source: 'message', addons: ['aprs'], within_km: 50, cooldown_s: 3600 }, 'within_km'],
  [t('A callsign in CW, RTTY or PSK'), { source: 'message', addons: ['cw', 'rtty', 'psk'], text_any: '', cooldown_s: 300 }, 'text_any'],
  [t('A new SSTV picture'), { source: 'message', addons: ['sstv'], cooldown_s: 0 }, ''],
  [t('A sensor reading crosses a limit'), { source: 'message', addons: ['rtl_433'], metric: 'temperature_C', op: '<', value: 0, cooldown_s: 3600 }, 'value'],
  [t('A sensor battery is low'), { source: 'message', addons: ['rtl_433'], metric: 'battery_ok', op: '<', value: 1, cooldown_s: 86400 }, ''],
  [t('A receiver loses its connection'), { source: 'system', event: 'receiver_lost', cooldown_s: 600, importance: 'high' }, ''],
  [t('The recordings disk is almost full'), { source: 'system', event: 'disk_low', disk_gb: 5, cooldown_s: 21600 }, 'disk_gb'],
  [t('A transcribing computer stops responding'), { source: 'system', event: 'worker_offline', cooldown_s: 3600 }, ''],
  [t('An add-on stops by itself'), { source: 'system', event: 'addon_failed', cooldown_s: 600 }, ''],
];

const FIELDS = {
  ntfy: [['server', 'Server', 'https://ntfy.sh', 'text'], ['topic', 'Topic', 'falconsdr-yourname', 'text'], ['token', 'Access token (if the topic is protected)', '', 'password']],
  telegram: [['token', 'Bot token', '123456:ABC…', 'password'], ['chat_id', 'Chat id', '', 'text']],
  webhook: [['url', 'Address', 'https://…', 'text'], ['header_name', 'Header (optional)', 'Authorization', 'text'], ['header_value', 'Header value', '', 'password']],
  mqtt: [['host', 'Broker', '192.168.1.10', 'text'], ['port', 'Port', '1883', 'number'], ['username', 'User name', '', 'text'], ['password', 'Password', '', 'password'], ['topic', 'Topic', 'falconsdr/notify', 'text']],
};
const WEBHOOK_FIELDS = {
  slack: [['url', 'Webhook address', 'https://hooks.slack.com/services/…', 'text']],
  discord: [['url', 'Webhook address', 'https://discord.com/api/webhooks/…', 'text']],
  teams: [['url', 'Workflow address (HTTP POST URL)', 'https://…', 'text']],
  pagerduty: [['secret', 'Integration key (routing key)', '', 'password'], ['url', 'Events API address', PAGERDUTY_URL, 'text']],
  template: [...FIELDS.webhook, ['secret', 'Secret (optional) - use it as {{secret}}', '', 'password']],
};
const WEBHOOK_HINTS = () => ({
  auto: t('Sends title, message, rule, source and the event details as JSON - Home Assistant, n8n, Node-RED and Zapier take it as it is.'),
  falconsdr: t('Sends title, message, rule, source and the event details as JSON - Home Assistant, n8n, Node-RED and Zapier take it as it is.'),
  slack: t('An incoming webhook. Mattermost, Rocket.Chat, Google Chat and Zulip accept the same format.'),
  discord: t('Server settings → Integrations → Webhooks → New webhook → Copy webhook URL.'),
  teams: t('In Teams: Workflows → "Post to a channel when a webhook request is received", then paste the address it gives.'),
  pagerduty: t('In PagerDuty: a service → Integrations → Events API v2, then paste its integration key. Every notice opens an alert; the test too (severity info).'),
  template: t('The JSON you write here is sent with the fields filled in. Put a key or token in Secret, not in the template: the template is visible to anyone who opens this page.'),
});
const fieldsOf = (c) => (c.type === 'webhook' && WEBHOOK_FIELDS[c.settings.format]) || FIELDS[c.type];
const typeName = (c) => (c.type === 'webhook' && !['auto', 'falconsdr', 'template', undefined].includes(c.settings.format)
  ? WEBHOOK_FORMATS().find(([v]) => v === c.settings.format)[1] : CHANNEL_TYPES().find(([v]) => v === c.type)[1]);

// Can a channel carry the recording itself (notifier._attach_target)? The others get the link.
const takesAudio = (c) => c.type === 'telegram' || c.type === 'ntfy' || (c.type === 'webhook' && (c.settings.format === 'discord'
  || ((c.settings.format || 'auto') === 'auto' && /^https:\/\/(\w+\.)?discord(app)?\.com\/api\/webhooks\//.test(c.settings.url || ''))));
const fmtMhz = (f) => fmtExact(Number(f) * 1e6);

// A template's problem in words, or '' - the same checks the server makes when saving (notifier.check_template).
function templateProblem(text) {
  if (!text.trim()) return t('The template is empty.');
  try { JSON.parse(text); } catch (e) { return t('Not valid JSON: {error}', { error: e.message }); }
  const unknown = [...text.matchAll(/\{\{\s*([A-Za-z_]+)\s*\}\}/g)].map((m) => m[1]).filter((n) => !TEMPLATE_FIELDS.includes(n));
  return unknown.length ? t('Unknown field: {name}', { name: unknown.map((n) => `{{${n}}}`).join(', ') }) : '';
}

export function notifyCard(box) {
  let state = { enabled: false, channels: [], rules: [], options: {}, recent: [], counts: {}, link_auto: {}, folders: [] };
  let metrics = [];
  let timer = null;
  let dead = false;
  const opened = new Set();          // rules (by id) and channels (the objects) shown with their editor
  const focusNext = { el: null };     // the field a rule made from an example starts in
  const recentBox = h('div.col', { style: { gap: '6px' } });
  const countEls = new Map();         // rule id -> its "today" line, refreshed by the poll

  // A channel that is still being filled in is kept here and not sent (the server refuses an incomplete one).
  const REQUIRED = { ntfy: ['topic'], telegram: ['token', 'chat_id'], webhook: ['url'], mqtt: ['host'], pagerduty: ['secret'], template: ['url', 'template'] };
  const required = (c) => (c.type === 'webhook' && REQUIRED[c.settings.format]) || REQUIRED[c.type];
  const ready = (c) => c.id || (required(c).every((k) => String(c.settings[k] || '').trim()) && !(c.settings.format === 'template' && templateProblem(c.settings.template || '')));

  // The editors' handlers hold the rule, channel and options objects themselves, so a save never swaps them for the
  // server's copies: it copies the server's answer into them. One save at a time; edits made meanwhile are sent by the
  // next round, and an answer that is already older than the page keeps only the ids it gave to new items.
  let saving = false, again = false, wantRender = false, edits = 0;
  async function save(rerender = false) {
    edits += 1;
    wantRender = wantRender || rerender;
    if (saving) { again = true; return; }
    saving = true;
    try {
      do {
        again = false;
        const sentAt = edits, channels = state.channels.filter(ready), rules = [...state.rules];
        let r;
        try {
          r = await api.post('/api/notify/save', { enabled: state.enabled, channels, rules, options: state.options });
        } catch (e) { errorToast(e); break; }
        const current = sentAt === edits;
        rules.forEach((rule, i) => adopt(rule, r.rules[i], current));
        channels.forEach((c, i) => adopt(c, r.channels[i], current));
        if (current) Object.assign(state.options, r.options);
        Object.assign(state, { counts: r.counts, link_auto: r.link_auto, folders: r.folders, transcription: r.transcription, transcriber_online: r.transcriber_online });
      } while (again && !dead);
    } finally { saving = false; }
    if (wantRender && !dead) { wantRender = false; render(); }
  }
  function adopt(local, saved, current) {
    if (!saved) return;
    const isNew = !local.id;
    if (current) Object.assign(local, saved);
    else if (isNew) local.id = saved.id;
    if (isNew) { opened.delete(local); opened.add(local.id); }       // a new rule or channel stays open while it is being filled in
  }
  const isOpen = (r) => opened.has(r.id || r);
  const setOpen = (r, open) => { const key = r.id || r; if (open) opened.add(key); else opened.delete(key); };

  // -- channels ---------------------------------------------------------------------------------------------
  function lastResult(c) {
    for (let i = state.recent.length - 1; i >= 0; i--) {
      const res = state.recent[i].results && state.recent[i].results[c.name];
      if (res) return [res, state.recent[i].ts];
    }
    return null;
  }

  function channelCard(c) {
    const open = isOpen(c) || !c.id;
    const testBtn = h('button.small', { onclick: async () => {
      testBtn.disabled = true;
      try {
        const r = await api.post('/api/notify/test', { id: c.id, channel: c });          // the draft itself: no need to save first
        toast(r.error ? t('The test failed: {error}', { error: r.error }) : t('Test sent - did it arrive?'), r.error ? 'bad' : undefined);
      } catch (e) { errorToast(e); }
      testBtn.disabled = false;
    } }, t('Send a test'));
    const last = lastResult(c);
    const sent = last && last[0].startsWith('ok');
    const status = last ? h('span.chip', { class: sent ? 'good' : 'warn', title: last[0].replace(/^(ok|error|retry): /, '') },
      `${sent ? t('sent') : last[0].startsWith('retry') ? t('failed, will try again') : t('failed')} ${fmtTime(new Date(last[1] * 1000).toISOString(), false)}`) : null;
    const head = h('div.row.wrap', { style: { gap: '8px', alignItems: 'center' } },
      open ? h('input', { value: c.name, style: { flex: '1 1 160px' }, 'aria-label': t('Name'), onchange: (e) => { c.name = e.target.value; save(false); } })
        : h('b', { style: { flex: '1 1 auto' } }, c.name),
      h('span.chip', typeName(c)), status,
      toggle(t('On'), c.enabled, (v) => { c.enabled = v; save(false); }),
      testBtn,
      h('button.small.ghost', { 'aria-expanded': String(open), onclick: () => { setOpen(c, !open); render(); } }, open ? t('Done') : t('Edit')));
    if (!open) return h('div.notify-box', head);
    const fields = fieldsOf(c).map(([key, label, ph, type]) => h('label.field', t(label),
      h('input', { type, value: c.settings[key] ?? '', placeholder: ph, autocomplete: 'off',
        onchange: (e) => { const hadId = !!c.id; c.settings[key] = type === 'number' ? +e.target.value : e.target.value; save(!hadId && ready(c)); } })));
    const extras = c.type === 'mqtt' ? [h('label.switch', h('input', { type: 'checkbox', checked: !!c.settings.tls, onchange: (e) => { c.settings.tls = e.target.checked; save(false); } }), h('span.label', t('Encrypted connection (TLS)')))] : [];
    const [whead, tail] = c.type === 'webhook' ? webhookExtras(c) : [[], []];      // the format decides which fields there are: it goes first
    return h('div.notify-box', head, ...whead, h('div.grid.two', ...fields), ...extras, ...tail,
      h('p.faint.small', { style: { margin: 0 } }, takesAudio(c) ? t('This channel can carry the recording itself when a rule attaches it.') : t('This channel gets the text and the link to listen; it cannot carry a recording.')),
      h('div.row', h('span.spacer'), h('button.ghost.danger.small', { onclick: async () => {
        if (c.id && !(await confirmDialog(t('Remove this channel?'), t('Rules that send to it will no longer do so.'), t('Remove'), true))) return;
        state.channels = state.channels.filter((x) => x !== c); state.rules.forEach((r) => { r.channels = r.channels.filter((id) => id !== c.id); }); save(true);
      } }, t('Remove channel'))));
  }

  // A webhook's format, its hint and what that format needs beyond the fields (PagerDuty severity, the JSON template).
  function webhookExtras(c) {
    const fmt = c.settings.format || 'auto';
    const head = [h('div.row.wrap', { style: { gap: '8px', alignItems: 'center' } }, h('b', t('Format')),
      select(WEBHOOK_FORMATS(), fmt, (v) => { setFormat(c, v); render(); save(false); }, { style: { width: 'auto', maxWidth: '100%' } })),
    h('p.faint.small', { style: { margin: 0 } }, WEBHOOK_HINTS()[fmt])];
    const out = [];
    if (fmt === 'pagerduty') {
      out.push(h('div.row.wrap', { style: { gap: '8px', alignItems: 'center' } }, h('b', t('Severity')),
        select([['info', t('Info')], ['warning', t('Warning')], ['error', t('Error')], ['critical', t('Critical')]], c.settings.severity || 'warning',
          (v) => { c.settings.severity = v; save(false); }, { style: { width: 'auto' } })));
    }
    if (fmt === 'template') {
      const status = h('p.small', { style: { margin: 0 } });
      const area = h('textarea.mono', { value: c.settings.template || '', rows: 8, spellcheck: false, 'aria-label': t('JSON template'), style: { width: '100%' },
        oninput: () => check(), onchange: () => { const hadId = !!c.id; c.settings.template = area.value; if (!templateProblem(area.value)) save(!hadId && ready(c)); } });
      const check = () => { const why = templateProblem(area.value); status.textContent = why || t('Valid JSON'); status.style.color = why ? 'var(--red)' : 'var(--green)'; };
      const insert = (name) => { area.setRangeText(`{{${name}}}`, area.selectionStart, area.selectionEnd, 'end'); area.focus(); check(); area.dispatchEvent(new Event('change')); };
      const pick = select([['', t('Start from an example…')], ...TEMPLATE_EXAMPLES().map(([name], i) => [String(i), name])], '', (v) => {
        if (v === '') return;
        const ex = TEMPLATE_EXAMPLES()[+v][1], urls = EXAMPLE_URLS();
        if (!c.settings.url || urls.has(c.settings.url)) c.settings.url = ex.url;
        if (!c.settings.header_name || ['X-Gotify-Key', 'Access-Token'].includes(c.settings.header_name)) c.settings.header_name = ex.header_name || '';
        c.settings.template = JSON.stringify(ex.template, null, 2);
        render(); save(false);
      }, { style: { width: 'auto' } });
      out.push(h('div.row.wrap', { style: { gap: '8px', alignItems: 'center' } }, h('b', t('JSON template')), h('span.spacer'), pick), area, status,
        h('div.row.wrap', { style: { gap: '6px', alignItems: 'center' } }, h('span.faint.small', t('Insert a field:')),
          ...TEMPLATE_FIELDS.map((f) => h('button.small.day', { title: fieldHelp()[f], onclick: () => insert(f) }, `{{${f}}}`))),
        h('p.faint.small', { style: { margin: 0 } }, t('Write a field inside quotes. A value that is only one field keeps its type: a number for the frequency, an object for the event. Quotes in a decoded message cannot break the JSON.')));
      check();
    }
    return [head, out];
  }

  const fieldHelp = () => ({ title: t('The rule name'), message: t('The notice text'), rule: t('The rule name'), source: t('message, recording, transcript or system'),
    frequency_mhz: t('Frequency in MHz (a number), empty if none'), time: t('Date and time (ISO 8601)'), event: t('Every detail of the event, as an object'),
    link: t('The address to listen in FalconSDR, empty when links are off'), importance: t('low, normal or high'), secret: t('The Secret field above') });

  function setFormat(c, fmt) {
    c.settings.format = fmt;
    if (fmt === 'pagerduty' && !c.settings.url) c.settings.url = PAGERDUTY_URL;
    if (fmt === 'template' && !String(c.settings.template || '').trim()) c.settings.template = JSON.stringify({ title: '{{title}}', message: '{{message}}' }, null, 2);
  }

  function addChannel(pick) {
    const [type, fmt] = pick.split(':');
    const settings = Object.fromEntries(FIELDS[type].map(([k]) => [k, '']));
    if (type === 'ntfy') settings.server = 'https://ntfy.sh';
    if (type === 'mqtt') { settings.port = 1883; settings.tls = false; settings.topic = 'falconsdr/notify'; }
    const c = { id: '', type, name: '', enabled: true, settings };
    if (fmt) { settings.severity = 'warning'; settings.secret = ''; setFormat(c, fmt); }
    c.name = fmt && !['auto', 'template'].includes(fmt) ? typeName(c) : CHANNEL_TYPES().find(([v]) => v === type)[1];
    state.channels.push(c);
    render();         // saved when the fields are filled in (the server rejects an empty one)
  }

  // -- rules ----------------------------------------------------------------------------------------------------
  const freqText = (r) => [...(r.freqs || []).map((f) => `${fmtMhz(f)} MHz`), r.folder && t('folder {name}', { name: r.folder })].filter(Boolean).join(', ');

  function sentence(r) {
    const where = r.channels.length ? state.channels.filter((c) => r.channels.includes(c.id)).map((c) => c.name).join(', ') : t('only in the app');
    const what = {
      message: () => [r.addons.length ? r.addons.map((a) => (ADDONS().find(([v]) => v === a) || [0, a])[1]).join(', ') : t('any add-on'),
        r.text_any && t('containing {words}', { words: r.text_any }), r.who && t('about {who}', { who: r.who }), r.label && t('label {label}', { label: r.label }),
        freqText(r), r.metric && `${t((metrics.find((m) => m.key === r.metric) || { label: r.metric }).label)} ${r.op} ${r.value}`,
        r.within_km && t('within {km} km', { km: r.within_km })].filter(Boolean).join(' · '),
      recording: () => [freqText(r) ? t('a recording on {f}', { f: freqText(r) }) : t('any recording'), r.speech_only && t('with speech'),
        r.min_duration_s && t('at least {s} s', { s: r.min_duration_s })].filter(Boolean).join(' · '),
      transcript: () => [r.text_any ? t('containing {words}', { words: r.text_any }) : t('any transcript'), freqText(r)].filter(Boolean).join(' · '),
      system: () => (SYSTEM_EVENTS().find(([v]) => v === r.event) || [0, ''])[1],
    }[r.source]();
    return `${what} → ${where}`;
  }

  function badges(r) {
    const out = [];
    if (r.attach_audio && ['recording', 'transcript'].includes(r.source)) out.push(t('with the recording'));
    if (r.transcript_wait_s && r.source === 'recording') out.push(t('with the transcript'));
    if (r.delivery === 'hourly') out.push(t('hourly summary'));
    if (r.delivery === 'daily') out.push(t('daily summary'));
    if (r.importance === 'high') out.push(t('important'));
    if (r.importance === 'low') out.push(t('silent'));
    return out.map((b) => h('span.chip', b));
  }

  function countText(r) {
    const c = state.counts[r.id];
    if (!c || !c.matched) return t('Today: nothing yet');
    return r.delivery !== 'now' && r.source !== 'system' ? t('Today: {n} for the summary', { n: c.matched }) : t('Today: matched {m}, sent {s}', { m: c.matched, s: c.sent });
  }

  function ruleCard(r) {
    const open = isOpen(r);
    const countEl = h('span.small.faint', countText(r));
    countEls.set(r.id, [r, countEl]);
    const summaryEl = h('span.small.muted', sentence(r));
    const set = (key, value, rerender = false) => { r[key] = value; summaryEl.textContent = sentence(r); if (rerender) render(); save(false); };
    const head = h('div.row.wrap', { style: { gap: '8px', alignItems: 'center' } },
      toggle(t('On'), r.enabled, (v) => set('enabled', v)),
      open ? h('input', { value: r.name, style: { flex: '1 1 200px' }, 'aria-label': t('Name'), onchange: (e) => set('name', e.target.value) })
        : h('b', { style: { flex: '1 1 auto' } }, r.name),
      h('button.small.ghost', { 'aria-expanded': String(open), onclick: () => { setOpen(r, !open); render(); } }, open ? t('Done') : t('Edit')));
    const line = h('div.row.wrap', { style: { gap: '6px', alignItems: 'center' } }, summaryEl, ...badges(r), h('span.spacer'), countEl);
    if (!open) return h('div.notify-box', { style: { gap: '4px' }, 'data-rule': r.id }, head, line);
    return h('div.notify-box.editing', { 'data-rule': r.id }, head, line, ...ruleEditor(r, set));
  }

  const section = (title, ...rows) => h('div.col', { style: { gap: '8px' } }, h('div.notify-sec', title), ...rows);
  const rowOf = (...kids) => h('div.row.wrap', { style: { gap: '12px', alignItems: 'end' } }, ...kids);

  function ruleEditor(r, set) {
    const text = (key, label, ph = '', width = '220px') => h('label.field', label, h('input', { value: r[key] ?? '', placeholder: ph, style: { width }, 'data-key': key, onchange: (e) => set(key, e.target.value) }));
    const num = (key, label, width = '110px') => h('label.field', label, h('input', { type: 'number', min: 0, step: 'any', value: r[key] || '', style: { width }, 'data-key': key, onchange: (e) => set(key, +e.target.value || 0) }));
    const freqs = () => h('label.field', t('Frequencies (MHz)'), h('input', { value: (r.freqs || []).map(fmtMhz).join(', '), placeholder: t('any - or e.g. 121.5, 126.8'), style: { width: '220px' }, 'data-key': 'freqs',
      onchange: (e) => { const list = [...e.target.value.matchAll(/\d+(?:[.,]\d+)?/g)].map((m) => +m[0].replace(',', '.')).filter((f) => f > 0); e.target.value = list.map(fmtMhz).join(', '); set('freqs', list); } }));
    const folder = () => (state.folders.length ? h('label.field', t('or a Memory List folder'), select([['', t('(none)')], ...state.folders.map((f) => [f, f])], r.folder || '', (v) => set('folder', v), { style: { width: 'auto' } })) : null);

    // 1. When
    const when = [h('div.row.wrap', { style: { gap: '8px', alignItems: 'center' } }, h('b', t('What')),
      select(SOURCES(), r.source, (v) => { r.source = v; if (v === 'system') r.delivery = 'now'; set('source', v, true); }, { style: { width: 'auto' } }))];
    if (r.source === 'recording') {
      when.push(rowOf(freqs(), folder()));
      when.push(h('div.row.wrap', { style: { gap: '12px', alignItems: 'center' } },
        toggle(t('Only with speech'), r.speech_only, (v) => set('speech_only', v), { hint: t('skips recordings of noise and data bursts') }),
        h('label.row', { style: { gap: '6px', alignItems: 'center' } }, h('span.small', t('Length')),
          select(DURATIONS(), String(r.min_duration_s || 0), (v) => set('min_duration_s', +v), { style: { width: 'auto' } }))));
    } else if (r.source === 'transcript') {
      when.push(rowOf(text('text_any', t('Contains any of'), 'mayday, pan pan'), freqs(), folder()));
    } else if (r.source === 'message') {
      when.push(h('div.row.wrap', { style: { gap: '6px' } }, h('span.small', t('From')), ...ADDONS().map(([id, name]) => h('button.small.day', { class: r.addons.includes(id) ? 'on' : '', 'aria-pressed': String(r.addons.includes(id)),
        onclick: () => set('addons', r.addons.includes(id) ? r.addons.filter((x) => x !== id) : [...r.addons, id], true) }, name)), h('span.faint.small', t('none selected = any'))));
      when.push(rowOf(text('text_any', t('Contains any of'), 'MAYDAY, FUEL'), text('who', t('Aircraft, station or device'), 'SP-LWA, LO123, Nexus-T #7'),
        text('label', t('ACARS label'), 'H1', '80px'), freqs(), num('within_km', t('Within (km)'))));
      when.push(h('div.row.wrap', { style: { gap: '8px', alignItems: 'center' } }, h('span.small', t('Sensor reading')),
        select([['', t('(any)')], ...metrics.map((m) => [m.key, `${t(m.label)}${m.unit ? ' (' + m.unit + ')' : ''}`])], r.metric, (v) => set('metric', v, true), { style: { width: 'auto' } }),
        r.metric ? select([['<', t('below')], ['>', t('above')]], r.op, (v) => set('op', v), { style: { width: 'auto' } }) : null,
        r.metric ? h('input', { type: 'number', step: 'any', value: r.value, style: { width: '110px' }, 'data-key': 'value', onchange: (e) => set('value', +e.target.value) }) : null));
    } else {
      when.push(h('div.row.wrap', { style: { gap: '8px', alignItems: 'center' } }, select(SYSTEM_EVENTS(), r.event, (v) => set('event', v, true), { style: { width: 'auto' } }),
        r.event === 'disk_low' ? h('label.row', { style: { gap: '6px', alignItems: 'center' } }, h('span.small', t('below')),
          h('input', { type: 'number', min: 0.1, step: 'any', value: r.disk_gb ?? 5, style: { width: '90px' }, 'data-key': 'disk_gb', onchange: (e) => set('disk_gb', +e.target.value || 5) }), h('span.small', t('GB free'))) : null,
        ['receiver_lost', 'worker_offline'].includes(r.event) ? toggle(t('Also when it is back'), r.also_back !== false, (v) => set('also_back', v)) : null));
    }
    const out = [section(t('When'), ...when)];

    // 2. What goes with it (recordings and transcripts have a sound to send)
    if (r.source === 'recording' || r.source === 'transcript') {
      const picked = state.channels.filter((c) => r.channels.includes(c.id));
      const withAudio = picked.filter(takesAudio).map((c) => c.name), linkOnly = picked.filter((c) => !takesAudio(c)).map((c) => c.name);
      const attachHint = !r.attach_audio ? t('Telegram, ntfy and Discord can carry it; you can then listen anywhere, also away from home.')
        : [withAudio.length && t('Goes to: {names}', { names: withAudio.join(', ') }), linkOnly.length && t('Only the link goes to: {names}', { names: linkOnly.join(', ') }),
          !picked.length && t('Pick a channel below.')].filter(Boolean).join(' · ');
      const rows = [toggle(t('Attach the recording'), r.attach_audio, async (v, e) => {
        if (v && !(await confirmDialog(t('Send recordings out of this computer?'), t('The recording goes to the service of the channel (Telegram, ntfy, Discord) and is stored there. In many countries passing on radio traffic you heard to other people is not allowed - send it only to yourself.'), t('Attach recordings')))) {
          e.target.checked = false; return;
        }
        set('attach_audio', v, true);
      }, { hint: attachHint })];
      if (r.source === 'recording') {
        const why = !state.transcription ? t('Transcription is off (Settings → Transcription).')
          : !state.transcriber_online ? t('No computer is transcribing right now - the notice then goes without waiting.')
            : r.transcript_wait_s ? t('The notice waits for the transcript, at most this long.') : '';
        rows.push(h('div.row.wrap', { style: { gap: '8px', alignItems: 'center' } }, h('span.small', t('Add the transcript')),
          select(TRANSCRIPT_WAITS(), String(r.transcript_wait_s || 0), (v) => set('transcript_wait_s', +v, true), { style: { width: 'auto' }, disabled: !state.transcription }),
          h('span.faint.small', why)));
      }
      rows.push(h('p.faint.small', { style: { margin: 0 } }, linkHint()));
      out.push(section(t('Include'), ...rows));
    }

    // 3. Where and how
    const channelsRow = h('div.row.wrap', { style: { gap: '10px' } },
      ...(state.channels.length ? state.channels.map((c) => h('label.switch', { title: c.id ? null : t('Fill in this channel above first.') }, h('input', { type: 'checkbox', checked: r.channels.includes(c.id), disabled: !c.id,
        onchange: (e) => set('channels', e.target.checked ? [...r.channels, c.id] : r.channels.filter((x) => x !== c.id), true) }), h('span.label', c.name))) : [h('span.faint.small', t('no channel yet - add one above'))]),
      h('span.faint.small', t('It always appears in the app as well.')));
    const how = [channelsRow];
    if (r.source !== 'system') {
      how.push(h('div.row.wrap', { style: { gap: '8px', alignItems: 'center' } }, h('span.small', t('Send')),
        select(DELIVERIES(), r.delivery || 'now', (v) => set('delivery', v, true), { style: { width: 'auto' } }),
        r.delivery === 'daily' ? h('span.faint.small', t('at {time} (Options below)', { time: fmtHm(state.options.digest_at || '08:00') })) : null));
    }
    if ((r.delivery || 'now') === 'now' || r.source === 'system') {
      how.push(h('div.row.wrap', { style: { gap: '8px', alignItems: 'center' } }, h('span.small', t('At most once per')), select(COOLDOWNS(), String(r.cooldown_s), (v) => set('cooldown_s', +v), { style: { width: 'auto' } }),
        h('span.faint.small', t('for the same aircraft, station, device or frequency; more matches in that time are counted in the next notice'))));
    }
    how.push(h('div.row.wrap', { style: { gap: '8px', alignItems: 'center' } }, h('span.small', t('Importance')), seg(IMPORTANCE(), r.importance || 'normal', (v) => set('importance', v)),
      h('span.faint.small', t('Silent: no sound on the phone. Important: with sound even in quiet hours.'))));
    out.push(section(t('Where and how'), ...how));

    // 4. Try it, remove it
    const result = h('div.col.small', { style: { gap: '4px' } });
    const tryBtn = h('button.small', { onclick: async () => {
      tryBtn.disabled = true;
      try { showPreview(result, r, await api.post('/api/notify/preview', { rule: r })); } catch (e) { errorToast(e); }
      tryBtn.disabled = false;
    } }, t('Try it on the last 24 hours'));
    out.push(h('div.row.wrap', { style: { gap: '8px', alignItems: 'center' } }, tryBtn, h('span.spacer'),
      h('button.ghost.danger.small', { onclick: async () => {
        if (r.id && !(await confirmDialog(t('Remove this rule?'), r.name, t('Remove'), true))) return;
        state.rules = state.rules.filter((x) => x !== r); save(true);
      } }, t('Remove rule'))), result);
    return out;
  }

  function showPreview(el, r, p) {
    if (!p.available) { el.replaceChildren(h('span.faint', t('There is no history to try this kind of rule on.'))); return; }
    const summary = !p.matched ? t('In the last 24 hours nothing matched ({n} checked).', { n: p.events })
      : (r.delivery || 'now') === 'now' ? t('In the last 24 hours it matched {m} times; that would have been {s} notifications.', { m: p.matched, s: p.sent })
        : t('In the last 24 hours it matched {m} times; all of them would have gone into the summary.', { m: p.matched });
    el.replaceChildren(h('b', summary), ...p.examples.map((x) => h('div.row', { style: { gap: '8px', alignItems: 'baseline' } },
      h('span.mono.faint', fmtTime(new Date(x.ts * 1000).toISOString(), false)),
      x.rel ? h('a', { href: `#/recordings?play=${encodeURIComponent(x.rel)}` }, x.text) : h('span', x.text))));
  }

  function linkHint() {
    const o = state.options;
    if (o.link === 'off') return t('No link to listen in FalconSDR (turned off in Options below).');
    if (o.link === 'custom' && o.link_url) return t('With a link to listen in FalconSDR: {url}', { url: o.link_url });
    const a = state.link_auto || {};
    if (!a.url) return t('No link to listen in FalconSDR: its address in your network is not known.');
    return a.mode === 'server' ? t('With a link to listen in FalconSDR ({url}) - it opens where your phone reaches this server: at home or over a VPN.', { url: a.url })
      : t('With a link to listen in FalconSDR - it opens only on this computer.');
  }

  function addRule(index) {
    const [name, base, focusKey] = TEMPLATES()[index];
    const r = { id: '', name, enabled: true, source: 'recording', channels: state.channels.filter((c) => c.enabled && c.id).map((c) => c.id), cooldown_s: 300,
      addons: [], text_any: '', who: '', label: '', freqs: [], folder: '', metric: '', op: '<', value: 0, within_km: 0, event: 'receiver_lost',
      also_back: true, disk_gb: 5, speech_only: false, min_duration_s: 0, attach_audio: false, transcript_wait_s: 0, importance: 'normal', delivery: 'now', ...base };
    state.rules.push(r);
    opened.add(r);
    focusNext.key = focusKey;
    save(true);
  }

  // -- options: quiet hours, links, daily summary ---------------------------------------------------------------
  function optionsBox() {
    const o = state.options;
    const setO = (key, value, rerender = false) => { o[key] = value; save(rerender); };
    const time = (key) => h('input', { type: 'time', value: o[key] || '', style: { width: 'auto' }, onchange: (e) => setO(key, e.target.value) });
    const a = state.link_auto || {};
    const autoText = !a.url ? t('Automatic - not known here') : a.mode === 'server' ? t('Automatic - {url}', { url: a.url }) : t('Automatic - this computer only');
    const linkExplain = o.link === 'off' ? t('Notifications carry no link.')
      : o.link === 'custom' ? t('Enter the address your phone reaches FalconSDR at - e.g. its address in a VPN (Tailscale, WireGuard). Then the link works away from home too.')
        : a.mode === 'server' ? t('The link opens FalconSDR on any device in your home network. Away from home it will not open (unless you use a VPN) - an attached recording still plays anywhere.')
          : t('FalconSDR runs in local mode: only this computer can open it, so a link on your phone will not work. Run it as a server to listen from other devices, or attach the recording.');
    return h('div.notify-box', { style: { gap: '12px' } },
      h('div.row.wrap', { style: { gap: '8px', alignItems: 'center' } },
        toggle(t('Quiet hours'), o.quiet, (v) => setO('quiet', v, true)),
        o.quiet ? h('span.row', { style: { gap: '6px', alignItems: 'center' } }, t('from'), time('quiet_from'), t('to'), time('quiet_to')) : null,
        o.quiet ? select([['silent', t('send without sound')], ['skip', t('do not send (only in the app)')]], o.quiet_mode || 'silent', (v) => setO('quiet_mode', v), { style: { width: 'auto' } }) : null),
      o.quiet ? h('p.faint.small', { style: { margin: 0 } }, t('Rules marked Important still ring. Summaries wait until the quiet hours end.')) : null,
      h('div.row.wrap', { style: { gap: '8px', alignItems: 'center' } }, h('span', t('Link to listen')),
        select([['auto', autoText], ['custom', t('My own address')], ['off', t('Off')]], o.link || 'auto', (v) => setO('link', v, true), { style: { width: 'auto', maxWidth: '100%' } }),
        o.link === 'custom' ? h('input', { value: o.link_url || '', placeholder: 'http://falcon.tailnet.ts.net:8765', style: { flex: '1 1 240px' }, onchange: (e) => setO('link_url', e.target.value.trim(), true) }) : null),
      h('p.faint.small', { style: { margin: 0 } }, linkExplain),
      h('div.row.wrap', { style: { gap: '8px', alignItems: 'center' } }, h('span', t('Daily summary at')), time('digest_at'),
        h('span.faint.small', t('for rules set to "In the daily summary"'))));
  }

  // -- the whole card ---------------------------------------------------------------------------------------
  function render() {
    countEls.clear();
    const pickChannel = select([['', t('Add a channel…')], ...ADD_CHANNEL()], '', (v) => { if (v) addChannel(v); }, { style: { width: 'auto' } });
    const pickRule = select([['', t('Add a rule…')], ...TEMPLATES().map(([name], i) => [String(i), name])], '', (v) => { if (v !== '') addRule(+v); }, { style: { width: 'auto' } });
    box.replaceChildren(h('section.addon-card',
      h('div.row.wrap.addon-head', h('b.addon-name', t('Notifications')), h('span.chip', t('built in')), h('span.spacer'),
        toggle(state.enabled ? t('On') : t('Off'), state.enabled, (v) => { state.enabled = v; save(true); })),
      h('p.muted', { style: { margin: 0 } }, t('Tells you when something is worth knowing: speech on a frequency, a word in a transcript, a message that matches, a sensor reading, a receiver that fell off - with the recording to listen to, if you like.')),
      !state.enabled && (state.rules.length || state.channels.length) ? h('p.small', { style: { margin: 0, color: 'var(--orange, var(--red))' } }, t('Notifications are off - turn them on above.')) : null,
      h('h4.addon-sub', t('1. Where to send')),
      h('p.faint.small', { style: { margin: 0 } }, t('Nothing leaves this computer until you add a channel. The text (and a recording, if a rule attaches it) then goes to that service - use your own server if that matters.')),
      ...state.channels.map(channelCard), h('div.row', pickChannel),
      h('h4.addon-sub', t('2. When to send')),
      ...(state.rules.length ? state.rules.map(ruleCard) : [h('p.faint.small', { style: { margin: 0 } }, t('No rules yet. Start from one of the examples.'))]), h('div.row', pickRule),
      h('h4.addon-sub', t('Options')), optionsBox(),
      h('h4.addon-sub', t('Recent notifications')), recentBox));
    renderRecent();
    if (focusNext.key !== undefined && state.rules.length) {
      const card = box.querySelector(`[data-rule="${CSS.escape(state.rules[state.rules.length - 1].id)}"]`);
      const el = card && (card.querySelector(`[data-key="${focusNext.key}"]`) || card.querySelector('input:not([type=checkbox])'));
      if (el) { el.scrollIntoView({ block: 'center' }); el.focus(); if (el.select) el.select(); }
      focusNext.key = undefined;
    }
  }

  function resultChip(name, res) {
    const ok = res === 'ok' || res.startsWith('ok:');
    const label = res === 'ok' ? t('sent') : ok ? t('sent without the recording') : res.startsWith('retry') ? t('failed, will try again') : t('failed');
    return h('span.chip', { class: res === 'ok' ? 'good' : 'warn', title: res.replace(/^(ok|error|retry): /, '') }, `${name}: ${label}`);
  }

  function renderRecent() {
    const items = [...state.recent].reverse().slice(0, 15);
    recentBox.replaceChildren(...(items.length ? items.map((i) => h('div.col', { style: { gap: '2px' } },
      h('div.row.wrap', { style: { gap: '8px', alignItems: 'baseline' } },
        h('span.mono.small.muted', fmtTime(new Date(i.ts * 1000).toISOString())), h('b', i.title),
        i.audio ? h('span.chip', t('with the recording')) : null,
        i.quiet ? h('span.chip', { title: t('Quiet hours: shown here only') }, t('quiet hours')) : null,
        ...Object.entries(i.results).map(([name, res]) => resultChip(name, res)),
        i.link && i.link.includes('#/recordings?play=') ? h('a.small', { href: i.link.slice(i.link.indexOf('#')) }, t('Listen to it')) : null),
      h('span.small', { style: { whiteSpace: 'pre-line' } }, i.message)))
      : [h('span.faint.small', t('Nothing yet.'))]));
  }

  let first = true;
  async function load() {
    try {
      const r = await api.get('/api/notify');
      if (first) {
        first = false;
        metrics = (await api.get('/api/addons/metrics')).metrics;
        if (dead) return;
        state = r;
        render();
      } else if (!dead) {               // the settings change only here: the recent list and today's counts move
        state.recent = r.recent;
        state.counts = r.counts;
        renderRecent();
        countEls.forEach(([rule, el]) => { el.textContent = countText(rule); });
      }
    } catch { /* the next poll tries again */ }
  }

  load();
  timer = setInterval(load, 5000);
  return () => { dead = true; clearInterval(timer); };
}
