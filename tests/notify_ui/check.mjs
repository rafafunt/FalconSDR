// Drives the Add-ons page over the DevTools protocol (run.sh starts the server). Exit code 1 = an edit was lost.
import { spawn } from 'node:child_process';
const [,, base, profile] = process.argv;
const port = 9400 + Math.floor(Math.random() * 90);
const chrome = spawn('google-chrome', ['--headless=new', `--remote-debugging-port=${port}`, `--user-data-dir=${profile}`, '--no-first-run', 'about:blank'], { stdio: 'ignore' });
process.on('exit', () => { try { chrome.kill('SIGKILL'); } catch { /* gone */ } });
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
let url;
for (let i = 0; i < 50 && !url; i++) { try { url = (await (await fetch(`http://127.0.0.1:${port}/json`)).json()).find((x) => x.type === 'page').webSocketDebuggerUrl; } catch { await sleep(200); } }
const sock = new WebSocket(url); await new Promise((r) => { sock.onopen = r; });
let id = 0; const pending = new Map(); const errors = [];
sock.onmessage = (m) => {
  const d = JSON.parse(m.data);
  if (d.id) pending.get(d.id)(d);
  else if (d.method === 'Runtime.exceptionThrown') errors.push(d.params.exceptionDetails.exception?.description || d.params.exceptionDetails.text);
};
const send = (method, params = {}) => new Promise((r) => { const i = ++id; pending.set(i, r); sock.send(JSON.stringify({ id: i, method, params })); });
const run = async (body) => (await send('Runtime.evaluate', { expression: `(async()=>{${body}})()`, awaitPromise: true, returnByValue: true })).result;
await send('Runtime.enable');
await send('Page.navigate', { url: `${base}/#/addons` });
await sleep(2500);

const helpers = `
  const card = () => document.querySelector('[data-rule="r1"]');
  const sw = (label) => [...card().querySelectorAll('label.switch')].find((l) => l.textContent.trim().startsWith(label)).querySelector('input');
  const pick = (value) => { const s = [...card().querySelectorAll('select')].find((x) => [...x.options].some((o) => o.value === value)); s.value = value; s.dispatchEvent(new Event('change')); };`;
const steps = [
  `[...card().querySelectorAll('button')].find((b) => b.textContent === 'Edit').click();`,
  // The user's report: speech off, recording on (confirmed), wait for the transcript, a second channel - one after another.
  `sw('Only with speech').click(); sw('Attach the recording').click();`,
  `document.querySelector('.modal .actions button.primary').click();`,
  `pick('60'); sw('Home').click(); [...card().querySelectorAll('.seg button')].find((b) => b.textContent === 'Important').click(); pick('3600');`,
];
for (const s of steps) {
  const r = await run(helpers + s);
  if (r.exceptionDetails) { console.error('step failed:', s, r.exceptionDetails.exception?.description); process.exit(1); }
  await sleep(300);
}
await sleep(1500);
const got = (await run(helpers + `
  const r = (await (await fetch('/api/notify')).json()).rules.find((x) => x.id === 'r1');
  return { server: [r.speech_only, r.attach_audio, r.transcript_wait_s, r.channels.join(), r.importance, r.cooldown_s],
           page: [sw('Only with speech').checked, sw('Attach the recording').checked, sw('Home').checked] };`)).result.value;
const want = { server: [false, true, 60, 'c1,c2', 'high', 3600], page: [false, true, true] };
const ok = JSON.stringify(got) === JSON.stringify(want) && !errors.length;
console.log(ok ? 'OK: every edit saved and shown' : `FAIL\n  got  ${JSON.stringify(got)}\n  want ${JSON.stringify(want)}\n  errors ${JSON.stringify(errors)}`);
sock.close();
process.exit(ok ? 0 : 1);
