"""Regression tests for the online demo (demo/build.py, demo/site/sw.js, demo/site/demo/demo.js)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class DemoTest(unittest.TestCase):
    def test_fixtures_scrub_host_paths_and_installer_state(self) -> None:
        sys.path.insert(0, str(ROOT / "demo"))
        import build as demo_build  # type: ignore

        fx = demo_build.fixtures()
        raw = json.dumps(fx)
        self.assertNotIn(str(ROOT), raw)
        self.assertNotIn("/home/" + os.environ.get("USER", "rafafunt"), raw)
        for a in fx["addons"]["status"]:
            self.assertEqual(a["program"], "", f"Leaked program path in {a['id']}")
            self.assertIsNone(a["install"])
            self.assertIsNone(a.get("codec_install"))

    def test_demo_sw_inpage_runtime(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        for f in (ROOT / "demo/site/sw.js", ROOT / "demo/site/demo/demo.js"):
            r = subprocess.run([node, "--check", str(f)], capture_output=True, text=True, check=False)
            self.assertEqual(r.returncode, 0, r.stderr or r.stdout)

        # Run sw.js in a minimal in-page environment (no self.registration) and exercise key 1.12.0 endpoints.
        sys.path.insert(0, str(ROOT / "demo"))
        import build as demo_build  # type: ignore

        fx_json = json.dumps(demo_build.fixtures())
        clips_json = json.dumps({
            "clips": {
                "c1": {"conv": "tower", "lang": "en", "samples": 25000, "text": "Cleared for takeoff"},
                "c2": {"conv": "approach", "lang": "en", "samples": 30000, "text": "Descend flight level 100"},
                "m1": {"loop": "music", "lang": "", "samples": 40000, "text": ""},
                "t1": {"loop": "talk", "lang": "en", "samples": 40000, "text": "Weather report"},
            }
        })
        script = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');

const fx = JSON.parse(fs.readFileSync(process.env.DEMO_FX, 'utf8'));
const clips = JSON.parse(fs.readFileSync(process.env.DEMO_CLIPS, 'utf8'));
const cacheMap = new Map();

const ctx = {
  console, URL, URLSearchParams, Response, Request, Headers, ReadableStream, TextEncoder, AbortController,
  Int16Array, Float32Array, Float64Array, Uint8Array, Uint32Array, ArrayBuffer, DataView,
  Map, Set, Date, Math, JSON, Object, Array, Number, String, Boolean, Error, Promise,
  performance: { now: () => Date.now() },
  location: { origin: 'https://falconsdr.com' },
  setTimeout, clearTimeout,
  setInterval: () => 1, clearInterval: () => {},
  addEventListener: () => {},
  caches: { open: async () => ({ match: async (k) => cacheMap.get(k), put: async (k, v) => cacheMap.set(k, v) }) },
  fetch: async (u) => {
    if (String(u).includes('fixtures.json')) return new Response(JSON.stringify(fx), { status: 200 });
    if (String(u).includes('clips.json')) return new Response(JSON.stringify(clips), { status: 200 });
    return new Response(new Uint8Array(50000), { status: 200 });
  },
};
ctx.self = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.env.SW_PATH, 'utf8'), ctx);

async function api(method, path, body) {
  const init = { method, headers: { 'X-FalconSDR': '1' } };
  if (body !== undefined) { init.body = JSON.stringify(body); init.headers['Content-Type'] = 'application/json'; }
  const req = new Request('https://falconsdr.com' + path, init);
  const res = await ctx.handle(req, new URL(req.url));
  assert.equal(res.status, 200, `${method} ${path} -> ${res.status}`);
  return res.json();
}

(async () => {
  // 1. Settings & pre-seeded home location + ACARS/APRS enabled
  const s = await api('GET', '/api/settings');
  assert.ok(s.config.location.home_lat && s.config.location.home_lon);
  assert.ok(s.config.addons.enabled.includes('acars'));

  // 2. Recordings filters: content (transcript/no_transcript/note/speech/noise), mindur, sort=worst, /api/library/item
  const all = await api('GET', '/api/library?sort=worst&limit=50');
  assert.ok(all.total > 0);
  assert.ok(all.items[0].quality <= all.items[all.items.length - 1].quality);
  const one = await api('GET', '/api/library/item?id=' + encodeURIComponent(all.items[0].id));
  assert.equal(one.id, all.items[0].id);
  const noise = await api('GET', '/api/library?content=noise');
  assert.ok(noise.total >= 1);
  const notes = await api('GET', '/api/library?content=note');
  assert.ok(notes.total >= 1);

  // 3. Notifications in inPage() mode (no self.registration) + preview over recordings & transcripts (catches names() crash)
  const nf = await api('GET', '/api/notify');
  assert.ok(nf);
  const prevRec = await api('POST', '/api/notify/preview', { rule: { source: 'recording', speech_only: false } });
  assert.equal(prevRec.available, true);
  assert.ok(prevRec.matched >= 1);
  const prevTx = await api('POST', '/api/notify/preview', { rule: { source: 'transcript' } });
  assert.equal(prevTx.available, true);

  // 4. Add-ons: nr_gtcrn + TETRA frequencies & codec_path + APRS farthest + CW/PSK types in stats
  const addons = await api('POST', '/api/addons/configure', { id: 'tetra', frequencies: [392500000], codec_path: '/opt/codec' });
  const tetra = addons.addons.find((a) => a.id === 'tetra');
  assert.deepEqual(tetra.frequencies, [392500000]);
  assert.equal(tetra.codec_path, '/opt/codec');
  assert.equal(tetra.codec_install, null);
  const nr = addons.addons.find((a) => a.id === 'nr_gtcrn');
  assert.equal(nr.installed, true);
  const stats = await api('GET', '/api/addons/stats?days=7');
  assert.ok(stats.addons.aprs.farthest && stats.addons.aprs.farthest.km > 0);
  assert.ok(stats.addons.cw.types.some(([m, n]) => m === 'CW' && n >= 1));
  assert.ok(stats.addons.psk.types.some(([m, n]) => m === 'PSK31' && n >= 1));

  // 5. Audio stream abort cleans up listeners (no leak in inPage mode)
  const ac = new AbortController();
  const req = new Request('https://falconsdr.com/api/audio?freq=118100000&mod=AM', { signal: ac.signal });
  const res = await ctx.handle(req, new URL(req.url));
  assert.equal(res.status, 200);
  ac.abort();

  // 6. Demo reset persists synchronously via saveNow()
  await api('POST', '/api/demo/reset');
  assert.ok(cacheMap.has('/demo/state.json'));
  console.log('DEMO SW INPAGE HARNESS PASSED');
})().catch((e) => { console.error(e); process.exit(1); });
"""
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            fx_path = Path(td) / "fixtures.json"
            clips_path = Path(td) / "clips.json"
            fx_path.write_text(fx_json, encoding="utf-8")
            clips_path.write_text(clips_json, encoding="utf-8")
            env = {**os.environ, "SW_PATH": str(ROOT / "demo/site/sw.js"), "DEMO_FX": str(fx_path), "DEMO_CLIPS": str(clips_path)}
            res = subprocess.run([node, "-e", script], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
