"""Run: python -m unittest tests/test_core.py

Covers the branches that touch data or access: config load/save, which
recording files the library exposes (and to whom), retention, the worker
job/copy protocol, and the HTTP layer's password/CSRF checks.
"""
from __future__ import annotations

import ctypes
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from unittest import mock
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

# Every path the app derives from ~ (config, caches) must land in a scratch
# home - set before importing falconsdr.
_HOME = tempfile.mkdtemp(prefix="falconsdr-test-")
os.environ["HOME"] = _HOME
os.environ["USERPROFILE"] = _HOME  # Path.home() on Windows

from falconsdr import config as config_mod  # noqa: E402
from falconsdr.config import AppConfig, VfoRangeConfig  # noqa: E402
from falconsdr.playback.index import Library  # noqa: E402

NAME = "2026-01-01_10-00-00_{khz}.wav"


def _wav(root: Path, rel: str, size: int = 100) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\0" * size)
    return path


def _start_server(testcase: unittest.TestCase, cfg: AppConfig, ctl, mode: str = "server") -> str:
    from http.server import ThreadingHTTPServer
    from falconsdr.web.server import App, make_handler
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(App(cfg, ctl, "", mode)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    testcase.addCleanup(httpd.server_close)
    testcase.addCleanup(httpd.shutdown)
    return f"http://127.0.0.1:{httpd.server_address[1]}"


class _LibCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(dir=_HOME))
        self.root = self.tmp / "rec"
        self.root.mkdir()
        self.cfg = AppConfig()
        self.cfg.recording.output_dir = str(self.root)
        self.open: set[Path] = set()
        self.lib = Library(self.cfg, lambda: self.open, lambda: {})


class ConfigTest(unittest.TestCase):
    def test_unknown_keys_are_ignored_and_save_is_atomic(self) -> None:
        config_mod.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        config_mod.CONFIG_PATH.write_text(json.dumps({
            "device": {"driver": "rtlsdr", "from_a_newer_version": 1},
            "recording": {"output_dir": "/x", "mode": "split"},
            "bands": [{"start_hz": 1, "stop_hz": 2, "future_field": True}],
        }))
        cfg = AppConfig.load()
        self.assertEqual((cfg.device.driver, cfg.recording.output_dir, cfg.bands[0].stop_hz), ("rtlsdr", "/x", 2))
        cfg.trigger_level_dbfs = -42.0
        cfg.save()
        self.assertEqual(AppConfig.load().trigger_level_dbfs, -42.0)
        self.assertFalse(list(config_mod.CONFIG_DIR.glob("*.tmp")))

    def test_a_corrupt_config_is_kept_aside_not_overwritten(self) -> None:
        config_mod.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        config_mod.CONFIG_PATH.write_text('{"access_token": "secret", ')
        config_mod.LAST_GOOD_PATH.unlink(missing_ok=True)
        cfg = AppConfig.load()
        self.assertEqual((cfg.access_token, cfg.local_only), ("", True))  # defaults for now, for this computer only ...
        self.assertTrue(AppConfig.load().local_only)                      # also after another restart
        self.assertFalse(AppConfig.from_raw({"local_only": True, "access_token": "typed by hand"}).local_only)
        bad = config_mod.CONFIG_PATH.with_name("config.json.bad")
        self.assertIn("secret", bad.read_text())  # ... but the original is still there
        bad.unlink()

    def test_the_last_good_settings_take_over_from_a_damaged_file(self) -> None:
        def protected() -> None:
            cfg = AppConfig()
            cfg.access_token, cfg.trigger_level_dbfs = "secret", -47.0
            cfg.save()
        for damage in ("{bad", "[]", "", json.dumps({"access_token": "x", "bands": 5}), json.dumps({"timing": "x"})):
            protected()
            config_mod.CONFIG_PATH.write_text(damage)
            cfg = AppConfig.load()
            self.assertEqual((cfg.access_token, cfg.trigger_level_dbfs, cfg.local_only, cfg.problem), ("secret", -47.0, False, "restored"), damage)
            self.assertEqual(AppConfig.load().problem, "")            # repaired on the disk too
        protected()
        with mock.patch.object(config_mod, "_read_retrying", side_effect=[PermissionError(13, "locked"), config_mod.LAST_GOOD_PATH.read_text()]):
            self.assertEqual(AppConfig.load().access_token, "secret")  # unreadable for longer than the retries
        self.assertEqual(AppConfig.load().access_token, "secret")

    def test_a_null_means_the_default(self) -> None:
        config_mod.CONFIG_PATH.write_text(json.dumps({"bands": None, "timing": None, "recording": {"output_dir": None}, "trigger_level_dbfs": -41.0,
                                                      "location": {"home_lat": None}}))
        cfg = AppConfig.load()
        self.assertEqual((len(cfg.bands), cfg.timing, cfg.recording.output_dir, cfg.trigger_level_dbfs, cfg.problem),
                         (0, AppConfig().timing, config_mod.DEFAULT_RECORDINGS_DIR, -41.0, ""))

    def test_concurrent_saves_do_not_corrupt_the_file(self) -> None:
        target = Path(tempfile.mkdtemp(dir=_HOME)) / "x.json"
        errors = []
        def hammer(n: int) -> None:
            try:
                for _ in range(200):
                    config_mod.atomic_write_text(target, json.dumps({"v": "x" * (n * 1000)}))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
        threads = [threading.Thread(target=hammer, args=(n,)) for n in (1, 5, 9)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        json.loads(target.read_text())
        self.assertFalse(list(target.parent.glob("*.tmp")))

    @unittest.skipIf(os.name == "nt", "POSIX permissions")
    def test_the_config_holding_the_password_is_private(self) -> None:
        cfg = AppConfig()
        cfg.access_token = "secret"
        cfg.save()
        self.assertEqual(config_mod.CONFIG_PATH.stat().st_mode & 0o077, 0)

    def test_empty_recordings_folder_means_default(self) -> None:
        config_mod.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        config_mod.CONFIG_PATH.write_text(json.dumps({"recording": {"output_dir": "  "}}))
        self.assertEqual(AppConfig.load().recording.output_dir, config_mod.DEFAULT_RECORDINGS_DIR)

    def test_non_ascii_files_load_on_any_locale(self) -> None:
        # Windows' default text encoding is cp1250/cp1252 - every reader must say utf-8.
        from falconsdr.playback.transcription_cache import TranscriptionCache
        cache = Path(tempfile.mkdtemp(dir=_HOME)) / "t.json"
        cache.write_text(json.dumps({"k": {"text": "Wieża Okęcie, dzień dobry ‘’"}}, ensure_ascii=False), encoding="utf-8")
        self.assertIn("Okęcie", TranscriptionCache(cache)._data["k"]["text"])
        config_mod.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        config_mod.CONFIG_PATH.write_text(json.dumps({"bands": [{"label": "Łączność ‘FM’"}]}, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(AppConfig.load().bands[0].label, "Łączność ‘FM’")

    def test_transcription_languages_follow_the_system(self) -> None:
        from unittest import mock
        from falconsdr.config import TranscriptionConfig
        for env, want in (("de_DE.UTF-8", ["en", "de"]), ("en_GB.UTF-8", ["en"]), ("Polish_Poland", None)):
            with mock.patch.dict(os.environ, {"LC_ALL": env}):
                langs = TranscriptionConfig().candidate_languages
                if want:
                    self.assertEqual(langs, want)
                else:  # a Windows-style name is never read as "po"
                    self.assertNotIn("po", langs)

    def test_list_dirs(self) -> None:
        from falconsdr.web.server import list_dirs
        root = Path(tempfile.mkdtemp(dir=_HOME))
        (root / "b").mkdir()
        (root / "A").mkdir()
        (root / ".hidden").mkdir()
        (root / "file.txt").write_text("x")
        out = list_dirs(str(root / "not" / "yet"))  # opens at the nearest existing parent
        self.assertEqual(Path(out["path"]), root.resolve())
        self.assertEqual([d["name"] for d in out["dirs"]], ["A", "b"])
        self.assertEqual(Path(out["dirs"][0]["path"]), root.resolve() / "A")


class AutostartTest(unittest.TestCase):
    def test_login_item_never_opens_the_browser_and_quotes_paths(self) -> None:
        from falconsdr import autostart
        self.assertEqual(autostart.command()[-1], "--no-browser")
        self.assertEqual(autostart._desktop_exec(["/opt/falcon sdr/x", "--no-browser"]), '"/opt/falcon sdr/x" --no-browser')
        self.assertEqual(autostart._desktop_exec(['/a"b$c']), r'"/a\"b\$c"')


class LibraryTest(_LibCase):
    def test_rescan_reads_only_folders_whose_listing_changed(self) -> None:
        import os
        from unittest import mock
        a = _wav(self.root, "2026-10-01/2026-10-01_12-00-00_130875.wav")
        _wav(self.root, "2026-10-02/2026-10-02_12-00-00_124625.wav")
        self.lib.rescan()
        self.assertEqual(len(self.lib._recs), 2)
        stat_calls = []
        real_stat = Path.stat
        with mock.patch.object(Path, "stat", lambda p, **kw: (stat_calls.append(p), real_stat(p, **kw))[1]):
            self.lib.rescan()  # nothing changed: folders are stat'ed, not their files
        self.assertEqual(len(self.lib._recs), 2)
        self.assertNotIn(a, stat_calls)
        b = _wav(self.root, "2026-10-02/2026-10-02_13-00-00_124625.wav")  # new file
        a.unlink()  # removed file
        for folder in (a.parent, b.parent):  # same-second changes: make the mtime differ for sure
            st = folder.stat()
            os.utime(folder, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        self.lib.rescan()
        self.assertEqual(sorted(self.lib._recs), ["2026-10-02/2026-10-02_12-00-00_124625.wav",
                                                  "2026-10-02/2026-10-02_13-00-00_124625.wav"])

    def test_item_reports_the_voice_level_in_dbfs(self) -> None:
        from falconsdr.playback.models import QualityMetrics
        _wav(self.root, "2026-10-01/2026-10-01_12-00-00_130875.wav")
        self.lib.rescan()
        rel, rec = next(iter(self.lib._recs.items()))
        rec.quality = QualityMetrics(100.0, 3276.8, 30.0, 0.0, 80.0, 5.0)    # signal 0.1 of the 16-bit scale
        self.assertEqual(self.lib.item(rel, rec, {})["level"], -20.0)
        rec.quality = QualityMetrics(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, readable=False)
        self.assertIsNone(self.lib.item(rel, rec, {})["level"])

    def test_recording_info_measures_and_reports_transcript(self) -> None:
        import math, struct, wave
        from falconsdr.playback.models import TranscriptionResult
        rel = "2026-10-01/2026-10-01_12-00-00_130875.wav"
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(8000)
            samples = [int(8000 * math.sin(2 * math.pi * 600 * i / 8000)) for i in range(4000)]
            w.writeframes(struct.pack("<" + "h" * len(samples), *samples))
        self.lib.rescan()
        self.assertEqual(self.lib.recording_info("/outside/file.wav", measure=True), {})
        self.assertEqual(self.lib.recording_info(str(self.root / "missing.wav"), measure=True), {})
        self.assertEqual(self.lib.recording_info(str(path), measure=False), {})
        info = self.lib.recording_info(str(path), measure=True)
        self.assertAlmostEqual(info["duration"], 0.5, delta=0.05)
        self.assertIn("speech", info)
        rec = self.lib.get(rel)
        rec.transcript = TranscriptionResult("cleared to land", "en", 0.95, "ok", "large-v3", "2026-10-01T12:00:00Z")
        info = self.lib.recording_info(str(path), measure=False)
        self.assertEqual((info["transcript_status"], info["transcript"]), ("ok", "cleared to land"))
        rec.transcript = TranscriptionResult("noise", "en", 0.1, "no_speech", "large-v3", "2026-10-01T12:00:00Z")
        info = self.lib.recording_info(str(path), measure=False)
        self.assertEqual((info["transcript_status"], info["transcript"]), ("no_speech", ""))

    def test_folders_at_any_depth_are_listed_and_follow_changes(self) -> None:
        import os
        nested = _wav(self.root, "archive/2026-10/2026-10-03_12-00-00_130875.wav")
        _wav(self.root, "2026-10-04/2026-10-04_12-00-00_124625.wav")
        self.lib.rescan()
        self.assertEqual(sorted(self.lib._recs), ["2026-10-04/2026-10-04_12-00-00_124625.wav",
                                                  "archive/2026-10/2026-10-03_12-00-00_130875.wav"])
        self.lib.rescan()  # unchanged: the nested recording is kept
        self.assertEqual(len(self.lib._recs), 2)
        _wav(self.root, "archive/2026-10/2026-10-03_13-00-00_130875.wav")
        st = nested.parent.stat()
        os.utime(nested.parent, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        self.lib.rescan()
        self.assertEqual(len(self.lib._recs), 3)

    def test_content_min_duration_and_worst_sort(self) -> None:
        from falconsdr.playback.models import QualityMetrics, TranscriptionResult
        r1 = "2026-10-01/2026-10-01_12-00-00_130875.wav"
        r2 = "2026-10-01/2026-10-01_12-01-00_130875.wav"
        r3 = "2026-10-01/2026-10-01_12-02-00_130875.wav"
        r4 = "2026-10-01/2026-10-01_12-03-00_130875.wav"
        r5 = "2026-10-01/2026-10-01_12-04-00_130875.wav"
        for rel in (r1, r2, r3, r4, r5):
            _wav(self.root, rel)
        self.lib.rescan()
        # r1: clear speech, transcript, long (10s), high quality (85)
        self.lib._recs[r1].quality = QualityMetrics(100.0, 2000.0, 30.0, 0.0, 85.0, 10.0, speech_prob=0.9)
        self.lib._recs[r1].transcript = TranscriptionResult("hello tower", "en", "ok", "whisper", "whisper", "2026-10-01T12:00:00Z")
        # r2: noise only, short (1.2s), very low quality (5), has note
        self.lib._recs[r2].quality = QualityMetrics(500.0, 600.0, 8.0, 0.0, 5.0, 1.2, speech_prob=0.05)
        self.lib._recs[r2].note = "interference"
        # r3: medium speech, no transcript, 4.0s, quality 45
        self.lib._recs[r3].quality = QualityMetrics(200.0, 1200.0, 20.0, 0.0, 45.0, 4.0, speech_prob=0.6)
        # r4: unanalyzed (quality=None); r5: unreadable quality metrics
        self.lib._recs[r4].quality = None
        self.lib._recs[r5].quality = QualityMetrics(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, readable=False, speech_prob=0.0)

        self.assertEqual([i["id"] for i in self.lib.query(content="transcript")["items"]], [r1])
        self.assertEqual(set(self.lib.ids(content="no_transcript")), {r2, r3, r4, r5})
        self.assertEqual([i["id"] for i in self.lib.query(content="note")["items"]], [r2])
        self.assertEqual(set(self.lib.ids(content="speech")), {r1, r3})
        self.assertEqual([i["id"] for i in self.lib.query(content="noise")["items"]], [r2])
        self.assertEqual(set(self.lib.ids(min_duration=3.0)), {r1, r3})
        # Worst-first puts readable lowest scores first, unanalyzed/unreadable last (newest first tie-break)
        self.assertEqual([i["id"] for i in self.lib.query(sort="worst")["items"]], [r2, r3, r1, r5, r4])
        csv_lines = [ln for ln in self.lib.export_csv(sort="worst").splitlines()[1:] if ln]
        self.assertEqual(len(csv_lines), 5)
        self.assertIn("12:01:00", csv_lines[0])
        self.assertIn("12:02:00", csv_lines[1])
        self.assertIn("12:00:00", csv_lines[2])

    def test_a_folder_with_an_open_recording_is_read_again_next_time(self) -> None:
        c = _wav(self.root, "2026-10-03/2026-10-03_12-00-00_130875.wav")
        self.open = {c}
        self.lib.rescan()
        self.assertEqual(self.lib._recs, {})
        self.open = set()  # closed - but the folder's listing did not change since
        self.lib.rescan()
        self.assertEqual(list(self.lib._recs), ["2026-10-03/2026-10-03_12-00-00_130875.wav"])

    def test_open_files_and_paths_outside_the_library_are_never_exposed(self) -> None:
        _wav(self.root, "2026-01-01/" + NAME.format(khz=121500))
        writing = _wav(self.root, "2026-01-01/" + NAME.format(khz=118000))
        _wav(self.tmp, NAME.format(khz=1))  # outside the root
        self.open = {writing}
        self.lib.rescan()
        self.assertEqual([f["id"] for f in self.lib.files()], ["2026-01-01/" + NAME.format(khz=121500)])
        for bad in ("../" + NAME.format(khz=1), "2026-01-01/" + NAME.format(khz=118000)):
            with self.assertRaises(FileNotFoundError):
                self.lib.path_of(bad)
        for bad in ("../" + NAME.format(khz=1), "2026-01-01/notes.txt", "/etc/x.wav"):
            with self.assertRaises(ValueError):
                self.lib.upload_target(bad)
        self.assertEqual(self.lib.upload_target("a/" + NAME.format(khz=5)), (self.root / "a" / NAME.format(khz=5)).resolve())

    def test_retention_keeps_favorites_and_unmirrored_copies(self) -> None:
        old = ["2020-01-0%d/2020-01-0%d_10-00-00_12150%d.wav" % (i, i, i) for i in range(1, 4)]
        for rel in old:
            _wav(self.root, rel)
        self.lib.rescan()
        self.cfg.recording.retention_days = 30
        self.lib.set_favorite([old[0]], True)
        self.lib.mark_mirrored([old[1]])
        self.cfg.recording.retention_require_mirrored = True
        self.assertEqual(self.lib.retention_victims(), [old[1]])
        self.cfg.recording.retention_require_mirrored = False
        self.assertEqual(sorted(self.lib.retention_victims()), [old[1], old[2]])
        self.assertEqual(self.lib.apply_retention(), 2)
        self.assertTrue((self.root / old[0]).exists())

    def test_jobs_are_leased_and_stale_results_rejected(self) -> None:
        rel = "2026-01-01/" + NAME.format(khz=121500)
        _wav(self.root, rel)
        self.lib.rescan()
        job = self.lib.claim_job("pc")
        self.assertEqual(job["id"], rel)
        self.assertIsNone(self.lib.claim_job("server"))  # leased to "pc"
        result = {"text": "hi", "language": "en", "language_probability": 1.0, "status": "ok",
                  "engine": "x", "transcribed_at": "now"}
        self.assertFalse(self.lib.submit_result(rel, "stale-key", result))
        self.assertTrue(self.lib.submit_result(rel, job["key"], result))
        self.assertEqual(self.lib.get(rel).transcript.text, "hi")

    def test_failed_transcription_waits_for_the_next_session_only(self) -> None:
        rel = "2026-01-01/" + NAME.format(khz=121500)
        _wav(self.root, rel)
        self.lib.rescan()
        job = self.lib.claim_job("pc")
        error = {"text": "", "language": "", "language_probability": 0.0, "status": "error",
                 "engine": "", "transcribed_at": "now"}
        self.assertTrue(self.lib.submit_result(rel, job["key"], error))
        self.assertIsNone(self.lib.claim_job("pc"))  # not retried in this session
        fresh = Library(self.cfg, lambda: self.open, lambda: {})  # program restarted
        fresh.rescan()
        self.assertEqual(fresh.claim_job("pc")["id"], rel)

    def test_packaged_uninstall_waits_for_a_restart_only_while_in_use(self) -> None:
        import sys
        from unittest import mock
        from falconsdr.playback import transcription_install as ti
        lines: list[str] = []
        with mock.patch.object(sys, "frozen", True, create=True):
            ti.enable_addons()
            (ti.ADDONS_DIR / "faster_whisper").mkdir(exist_ok=True)
            with mock.patch.object(ti, "_loaded", return_value=True):  # Windows: files locked
                self.assertEqual(ti.uninstall_transcription([], lines.append), (True, True, ""))
            self.assertTrue((ti.ADDONS_DIR / "faster_whisper").exists())
            ti.enable_addons()  # next start
            self.assertFalse((ti.ADDONS_DIR / "faster_whisper").exists())
            self.assertFalse(ti._REMOVE_MARKER.exists())
            (ti.ADDONS_DIR / "faster_whisper").mkdir()
            with mock.patch.object(ti, "_loaded", return_value=False):
                self.assertEqual(ti.uninstall_transcription([], lines.append), (True, False, ""))
            self.assertFalse((ti.ADDONS_DIR / "faster_whisper").exists())
            self.assertTrue(ti.ADDONS_DIR.is_dir())  # still there for a later install
            # Another process still holds a .pyd: rmtree leaves part of it - finish on restart.
            (ti.ADDONS_DIR / "faster_whisper").mkdir()
            with mock.patch.object(ti, "_loaded", return_value=False), \
                    mock.patch.object(ti.shutil, "rmtree"), mock.patch.object(ti.time, "sleep"):
                self.assertEqual(ti.uninstall_transcription([], lines.append), (True, True, ""))
                self.assertTrue(ti.removal_pending())
                sys.path.remove(str(ti.ADDONS_DIR))
                ti.enable_addons()  # restart while still locked: marker stays, broken files stay off sys.path
                self.assertNotIn(str(ti.ADDONS_DIR), sys.path)
            self.assertTrue(ti.removal_pending())
            ok, _, _ = ti.install_transcription(False, lines.append)  # never over half-removed files
            self.assertFalse(ok)
            ti.enable_addons()
            self.assertFalse((ti.ADDONS_DIR / "faster_whisper").exists())
            self.assertFalse(ti._REMOVE_MARKER.exists())

    def test_gpu_install_picks_nvidia_else_amd(self) -> None:
        import sys
        from unittest import mock
        from falconsdr.playback import transcription_install as ti
        self.assertEqual([ti._gfx_target(v) for v in (120001, 110501, 100300)], ["gfx1201", "gfx1151", "gfx1030"])
        amd = ("AMD Radeon (gfx1201)", "gfx120X-all")
        for nvidia_smi, expect_amd in (("/usr/bin/nvidia-smi", False), (None, True)):
            cmds: list = []
            with mock.patch.object(ti, "VENV_PYTHON", Path(sys.executable)), mock.patch.object(ti, "VENV_DIR", Path(sys.prefix)), \
                    mock.patch.object(ti.shutil, "which", return_value=nvidia_smi), mock.patch.object(ti, "amd_gpu", return_value=amd), \
                    mock.patch.object(ti, "_run_streamed", side_effect=lambda cmd, _l: (cmds.append(cmd), (True, ""))[1]), \
                    mock.patch.object(ti, "_install_rocm", return_value=(True, "")) as rocm, \
                    mock.patch.object(ti, "_loaded", return_value=True), mock.patch.object(ti.sys, "platform", "linux"):
                ok, restart, _ = ti.install_transcription(True, lambda _l: None)
            self.assertTrue(ok)
            self.assertEqual(restart, expect_amd)  # an already imported ctranslate2 stays the CPU/CUDA build
            self.assertEqual("nvidia-cublas-cu12" in cmds[0], not expect_amd)  # NVIDIA path unchanged
            self.assertEqual(rocm.call_args[0][1:2] if rocm.called else None, ("gfx120X-all",) if expect_amd else None)

    def test_uninstall_deletes_only_the_chosen_models(self) -> None:
        from unittest import mock
        from falconsdr.playback import transcription_install as ti
        cache = Path(tempfile.mkdtemp())
        for repo in ("Systran--faster-whisper-large-v3", "jacktol--atc", "someone--other"):
            (cache / f"models--{repo}" / "blobs").mkdir(parents=True)
            (cache / f"models--{repo}" / "blobs" / "x").write_bytes(b"0" * 10)
        lines: list[str] = []
        with mock.patch.dict(os.environ, {"HF_HUB_CACHE": str(cache)}):
            ti.delete_models(["large-v3", "jacktol/atc", "medium.en"], lines.append)
        self.assertEqual(sorted(p.name for p in cache.iterdir()), ["models--someone--other"])
        self.assertTrue(any("not downloaded" in line for line in lines))

    def test_model_load_failure_keeps_the_recording_queued(self) -> None:
        import sys
        import types
        from unittest import mock
        from falconsdr.playback import transcription_engine as te
        from falconsdr.playback.models import Recording
        fake = types.ModuleType("faster_whisper.audio")
        fake.decode_audio = lambda path: None
        rec = Recording(path=self.root / "x.wav", dt_local=None, dt_utc=None, freq_khz=0)
        with mock.patch.dict(sys.modules, {"faster_whisper": types.ModuleType("faster_whisper"), "faster_whisper.audio": fake}),                 mock.patch.object(te, "_get_models", side_effect=RuntimeError("Unable to open file 'model.bin'")):
            with self.assertRaises(te.ModelUnavailable):
                te.transcribe_recording(rec, AppConfig().transcription)

    def test_import_matches_by_size_and_never_overwrites(self) -> None:
        rel = "2026-01-01/" + NAME.format(khz=121500)
        _wav(self.root, rel, size=100)
        self.lib.rescan()
        tr = {"text": "a", "language": "pl", "language_probability": 1, "status": "ok", "engine": "x", "transcribed_at": "t"}
        self.assertEqual(self.lib.import_metadata([{"id": rel, "size": 99, "transcript": tr}]), 0)
        self.assertEqual(self.lib.import_metadata([{"id": rel, "size": 100, "transcript": tr, "favorite": True}]), 1)
        self.assertEqual(self.lib.import_metadata([{"id": rel, "size": 100, "transcript": {**tr, "text": "b"}}]), 0)
        rec = self.lib.get(rel)
        self.assertEqual((rec.transcript.text, rec.is_favorite), ("a", True))


class GridTest(unittest.TestCase):
    def test_airband_raster_is_exact_and_windows_stay_on_it(self) -> None:
        from falconsdr.config import VfoRangeConfig
        from falconsdr.scanner_engine import _band_grid, _wide_anchor_windows
        band = VfoRangeConfig(start_hz=121_000_000, stop_hz=136_800_000, step_hz=8333)
        grid = set(_band_grid(band)[0])
        for carrier in (131_400_000, 126_800_000, 126_808_333, 126_816_667):
            self.assertIn(carrier, grid)  # integer 8333 steps drifted to 131.399584
        for window in _wide_anchor_windows([131_400_000], band, 2.4e6):
            self.assertTrue(set(window.freqs) <= grid)


class AirbandChannelTest(unittest.TestCase):
    def test_carrier_to_published_channel_name(self) -> None:
        from falconsdr.models import airband_channel
        self.assertEqual(airband_channel(126_800_000, ch833=True), "126.805")
        self.assertEqual(airband_channel(130_875_000), "130.875")  # 25 kHz-grid carrier: 25 kHz name by default
        self.assertEqual(airband_channel(126_808_333), "126.810")
        self.assertEqual(airband_channel(126_817_000), "126.815")  # whole-kHz filename carrier (round(126816.667))
        self.assertEqual(airband_channel(121_500_000), "")         # guard stays 25 kHz
        self.assertEqual(airband_channel(148_750_000), "")         # not airband

    def test_near_duplicate_airband_frequencies_snap_to_one_channel(self) -> None:
        from falconsdr.models import snap_airband_hz
        self.assertEqual(snap_airband_hz(130_874_000), 130_875_000)
        self.assertEqual(snap_airband_hz(135_966_000), 135_966_667)
        self.assertEqual(snap_airband_hz(121_501_000), 121_501_000)  # guard untouched
        self.assertEqual(snap_airband_hz(149_162_000), 149_162_000)  # not airband

    def test_ch833_round_trips_through_csv_row(self) -> None:
        from falconsdr.models import Channel
        self.assertTrue(Channel.from_row(Channel(126_800_000, ch833=True).to_row()).ch833)
        self.assertFalse(Channel.from_row(["130875000", "x", "AM", "1", "", "0.0"]).ch833)  # old 6-column file


class SquelchTest(unittest.TestCase):
    def test_band_squelch_overrides_global_and_never_exceeds_trigger(self) -> None:
        from types import SimpleNamespace
        from falconsdr.config import VfoRangeConfig
        from falconsdr.scanner_engine import ScannerEngine
        cfg = AppConfig()
        cfg.squelch_enabled, cfg.squelch_offset_db = False, -6.0
        band = VfoRangeConfig(squelch_enabled=True, squelch_offset_db=4.0)  # positive offset must clamp to 0
        fake = SimpleNamespace(config=cfg, _effective_trigger_dbfs=lambda w: -48.0)
        win = SimpleNamespace(band=band)
        self.assertEqual(ScannerEngine._effective_squelch_dbfs(fake, win), -48.0)
        band.squelch_offset_db = -10.0
        self.assertEqual(ScannerEngine._effective_squelch_dbfs(fake, win), -58.0)
        self.assertIsNone(ScannerEngine._effective_squelch_dbfs(fake, SimpleNamespace(band=VfoRangeConfig())))
        cfg.squelch_enabled = True  # band without its own value follows the global one
        self.assertEqual(ScannerEngine._effective_squelch_dbfs(fake, SimpleNamespace(band=VfoRangeConfig())), -54.0)


class RawReadTest(unittest.TestCase):
    """RtlSdrBackend hands the dongle's bytes over unconverted: converting in the read thread left the
    dongle without an outstanding transfer for ~0.4 ms per block (1.5 % of the samples lost)."""

    def _backend(self, stream):
        import numpy as np
        from types import SimpleNamespace
        from falconsdr import sdr_backend as sb
        backend = object.__new__(sb.RtlSdrBackend)
        backend._carry = np.empty(0, dtype=np.uint8)
        backend._io_diag = SimpleNamespace(record_read=lambda *a: None)
        backend._async, backend._sync_reads, backend._stream_thread = False, 0, None
        pos = [0]

        def read_bytes(n):
            out = stream[pos[0]:pos[0] + n]
            pos[0] += n
            return out
        backend.device = SimpleNamespace(read_bytes=read_bytes)
        return backend

    def test_read_equals_convert_of_read_raw_and_carry_keeps_every_byte(self) -> None:
        import numpy as np
        rng = np.random.default_rng(0)
        stream = rng.integers(0, 256, size=4 * 1000 * 2 + 4096, dtype=np.uint8)
        a, b = self._backend(stream), self._backend(stream)
        for _ in range(4):  # 1000 samples = 2000 bytes: not a multiple of the 512-byte read granule
            raw = a.read_raw(1000)
            self.assertEqual((raw.dtype, raw.size), (np.uint8, 2000))
            np.testing.assert_array_equal(a.to_iq(raw), b.read(1000))
        np.testing.assert_array_equal(  # no byte lost or repeated across blocks
            np.concatenate([self._backend(stream).read_raw(1000) for _ in range(1)]), stream[:2000])

    def test_acquisition_thread_converts_on_the_consumer_side(self) -> None:
        import numpy as np
        from falconsdr.sdr_backend import AcquisitionThread
        calls = {"raw": 0, "iq": 0}

        class Fake:
            sample_rate, label, gain_range_db = 2_400_000.0, "fake", (0.0, 50.0)

            def read_raw(self, n):
                calls["raw"] += 1
                time.sleep(0.002)
                return np.full(2 * n, 200, dtype=np.uint8)

            def to_iq(self, raw):
                calls["iq"] += 1
                return raw.astype(np.float32).view(np.complex64)

            def read(self, n):
                raise AssertionError("the read loop must not use the converting read()")

            def close(self):
                pass

        thread = AcquisitionThread(Fake(), 100)
        try:
            iq = thread.read(100)
            self.assertEqual((iq.dtype, iq.size), (np.complex64, 100))
            time.sleep(0.05)
            self.assertGreater(calls["raw"], calls["iq"])  # read ahead of what was consumed, converted lazily
        finally:
            thread.close()


class _FakeRtlTcp:
    """A tiny rtl_tcp server: greeting, a paced stream of one repeated byte (7, switched to 9 by a frequency command)
    and a record of every command it received."""

    def __init__(self, tuner: int = 6, greeting: bytes | None = None, stream: bool = True, retune_delay: float = 0.0):
        import socket
        self.commands: list[tuple[int, int]] = []
        self.value = 7
        self._retune_delay, self._flip_at = retune_delay, None
        self._tuner, self._greeting, self._stream = tuner, greeting, stream
        self._stop = threading.Event()
        self._srv = socket.create_server(("127.0.0.1", 0))
        self.port = self._srv.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        import struct
        try:
            conn, _ = self._srv.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(0.002)
            if self._greeting is not None:
                conn.sendall(self._greeting)
            elif self._stream is not None:
                conn.sendall(b"RTL0" + struct.pack(">II", self._tuner, 29))
            buf = b""
            while not self._stop.is_set():
                try:
                    data = conn.recv(64)
                    if not data:
                        return
                    buf += data
                    while len(buf) >= 5:
                        cmd, val = struct.unpack(">BI", buf[:5])
                        buf = buf[5:]
                        self.commands.append((cmd, val))
                        if cmd == 0x01:  # a retune takes a moment on the real server: the old frequency keeps coming
                            self._flip_at = time.monotonic() + self._retune_delay
                except OSError:  # nothing to read just now
                    pass
                if self._flip_at is not None and time.monotonic() >= self._flip_at:
                    self.value = 9
                if self._stream:
                    try:
                        conn.sendall(bytes([self.value]) * 1000)
                    except OSError:
                        return
                    time.sleep(0.001)

    def close(self) -> None:
        self._stop.set()
        self._srv.close()
        time.sleep(0.1)  # lets the serving thread close its connection


class RtlTcpTest(unittest.TestCase):
    """RtlTcpBackend against a fake rtl_tcp server (gotcha 56)."""

    def _backend(self, server, **kw):
        from falconsdr import sdr_backend as sb
        args = dict(device_args=f"host=127.0.0.1,port={server.port}", sample_rate=1_000_000.0, gain_mode="manual", gain_db=30.0)
        args.update(kw)
        return sb.RtlTcpBackend(**args)

    def test_args(self) -> None:
        from falconsdr.sdr_backend import parse_rtl_tcp_args
        self.assertEqual(parse_rtl_tcp_args("host=192.168.1.5,port=4321"), ("192.168.1.5", 4321))
        self.assertEqual(parse_rtl_tcp_args("host=pi.local"), ("pi.local", 1234))
        for bad in ("", "port=1234", "host=x,port=0", "host=x,port=99999", "host=x,port=abc"):
            with self.assertRaises(RuntimeError, msg=bad):
                parse_rtl_tcp_args(bad)

    def test_open_sends_rate_and_nearest_gain_and_no_bias_unless_asked(self) -> None:
        import struct
        server = _FakeRtlTcp()
        backend = self._backend(server)
        try:
            backend.read_raw(100)
            time.sleep(0.1)
            self.assertEqual(server.commands, [(0x02, 1_000_000), (0x03, 1), (0x04, 297)])  # 30 dB -> the V4's 29.7 dB step
            self.assertEqual(backend.gain_range_db, (0.0, 49.6))
            backend.set_gain("auto", 0)
            backend.set_gain("manual", 49.0)
            time.sleep(0.1)
            self.assertEqual(server.commands[3:], [(0x03, 0), (0x03, 1), (0x04, 496)])
            self.assertFalse(any(c == 0x0E for c, _ in server.commands))      # the server's own bias-tee is left alone
        finally:
            backend.close()
            server.close()

    def test_bias_tee_on_last_and_off_on_close(self) -> None:
        server = _FakeRtlTcp()

        def last_command(expected):   # the fake server's thread may still be reading (slow Windows runners): wait, don't sleep
            deadline = time.monotonic() + 3.0
            while server.commands[-1:] != [expected] and time.monotonic() < deadline:
                time.sleep(0.02)
            return server.commands[-1]
        backend = self._backend(server, bias_tee=True)
        try:
            self.assertEqual(last_command((0x0E, 1)), (0x0E, 1))
        finally:
            backend.close()
        self.assertEqual(last_command((0x0E, 0)), (0x0E, 0))
        server.close()

    def test_a_rate_the_dongle_cannot_do_is_refused_before_connecting(self) -> None:
        from falconsdr import sdr_backend as sb
        for rate in (500_000.0, 3_600_000.0, 61_440_000.0):
            with self.assertRaises(RuntimeError, msg=rate):
                sb.RtlTcpBackend("host=127.0.0.1,port=9", rate, "manual", 30.0)  # nothing listens: it must not even try

    def test_bias_tee_is_asserted_again_after_a_retune_only_when_on(self) -> None:
        server = _FakeRtlTcp()
        backend = self._backend(server, bias_tee=True)
        try:
            backend.set_frequency(98_100_000)
            time.sleep(0.2)
            self.assertEqual(server.commands[-2:], [(0x01, 98_100_000), (0x0E, 1)])
        finally:
            backend.close()
            server.close()
        off = _FakeRtlTcp()
        backend = self._backend(off)
        try:
            backend.set_frequency(98_100_000)
            time.sleep(0.2)
            self.assertFalse(any(c == 0x0E for c, _ in off.commands))
        finally:
            backend.close()
            off.close()

    def test_reads_exact_blocks_and_converts_like_the_local_backend(self) -> None:
        import numpy as np
        from falconsdr import sdr_backend as sb
        server = _FakeRtlTcp()
        backend = self._backend(server)
        try:
            raw = backend.read_raw(3000)
            self.assertEqual((raw.dtype, raw.size), (np.uint8, 6000))
            iq = backend.read(500)
            self.assertEqual((iq.dtype, iq.size), (np.complex64, 500))
            self.assertAlmostEqual(float(iq[0].real), (7 - 127.4) / 128.0, places=5)
            self.assertEqual(iq.tolist(), sb.RtlSdrBackend.to_iq(np.full(1000, 7, np.uint8)).tolist())
        finally:
            backend.close()
            server.close()

    def test_retune_drops_what_belongs_to_the_old_frequency(self) -> None:
        import numpy as np
        from unittest import mock
        from falconsdr import sdr_backend as sb
        for stale, expect_all_new in ((0.4, True), (0.0, False)):  # the server needs 0.15 s to retune
            server = _FakeRtlTcp(retune_delay=0.15)
            backend = self._backend(server)
            try:
                backend.read_raw(1000)
                with mock.patch.object(sb, "_RTLTCP_STALE_S", stale):
                    backend.set_frequency(98_100_000)
                after = backend.read_raw(2000)
                self.assertIn((0x01, 98_100_000), server.commands)
                if expect_all_new:
                    self.assertTrue((after == 9).all(), np.unique(after))
                else:
                    self.assertTrue((after == 7).any(), "without the drop, old-frequency IQ comes through")
            finally:
                backend.close()
                server.close()

    def test_connection_problems_are_clear(self) -> None:
        from falconsdr import sdr_backend as sb
        import socket
        gone = socket.create_server(("127.0.0.1", 0))
        port = gone.getsockname()[1]
        gone.close()
        from falconsdr.i18n import tr  # the texts follow the language the other tests left set
        with self.assertRaises(RuntimeError) as ctx:
            sb.RtlTcpBackend(f"host=127.0.0.1,port={port}", 1_000_000.0, "manual", 30.0)
        self.assertTrue(str(ctx.exception).startswith(tr("Can't connect to rtl_tcp at {addr} ({error}).").split("{addr}")[0]))
        wrong = _FakeRtlTcp(greeting=b"SPYV" + bytes(8))
        with self.assertRaises(RuntimeError) as ctx:
            self._backend(wrong)
        self.assertEqual(str(ctx.exception), tr("{addr} is not an rtl_tcp server (wrong greeting).").format(addr=f"127.0.0.1:{wrong.port}"))
        wrong.close()

    def test_a_busy_server_that_never_greets_times_out(self) -> None:
        from unittest import mock
        from falconsdr import sdr_backend as sb
        silent = _FakeRtlTcp(stream=None)  # accepts, says nothing (another client holds the real one)
        with mock.patch.object(sb, "_RTLTCP_CONNECT_S", 0.3):
            with self.assertRaises(RuntimeError) as ctx:
                self._backend(silent)
            from falconsdr.i18n import tr
            self.assertEqual(str(ctx.exception), tr("rtl_tcp at {addr} didn't answer - it serves one program at a time; is another one connected?")
                             .format(addr=f"127.0.0.1:{silent.port}"))
        silent.close()

    def test_a_stream_that_stops_raises_and_works_under_the_acquisition_thread(self) -> None:
        import numpy as np
        from falconsdr import sdr_backend as sb
        server = _FakeRtlTcp()
        backend = self._backend(server)
        thread = sb.AcquisitionThread(backend, 300, max_queued=8)
        try:
            iq = thread.read(300)
            self.assertEqual((iq.dtype, iq.size), (np.complex64, 300))
            server._stream = False                                    # the server goes quiet
            backend._sock.settimeout(0.2)
            with self.assertRaises(RuntimeError):
                for _ in range(200):
                    thread.read(300, timeout=1.0)
        finally:
            thread.close()
            server.close()


class AsyncStreamTest(unittest.TestCase):
    """RtlSdrBackend keeps USB transfers queued once the scanner stays on a frequency."""

    def _backend(self, lib, async_read=True):
        import sys
        import threading
        from collections import deque
        from types import ModuleType, SimpleNamespace
        import numpy as np
        from falconsdr import sdr_backend as sb
        backend = object.__new__(sb.RtlSdrBackend)
        backend._carry = np.empty(0, dtype=np.uint8)
        backend._io_diag = SimpleNamespace(record_read=lambda *a: None)
        backend._async, backend._sync_reads, backend._stream_thread = async_read, 0, None
        backend._stream_cb, backend._stream_cond, backend._stream_chunks = None, threading.Condition(), deque()
        backend._stream_error, backend._stream_stopping = None, False
        backend.sample_rate, backend.bias_tee = 2_400_000.0, False
        backend._stream_stats = sb._StreamStats(2_400_000.0)
        backend.device = SimpleNamespace(dev_p=1, read_bytes=lambda n: np.full(n, 5, dtype=np.uint8),
                                         set_bias_tee=lambda on: None, set_gain=lambda g: None)
        fake = ModuleType("rtlsdr.librtlsdr")
        fake.librtlsdr = lib
        import ctypes
        fake.rtlsdr_read_async_cb_t = ctypes.CFUNCTYPE(None, ctypes.POINTER(ctypes.c_ubyte), ctypes.c_int, ctypes.py_object)
        return backend, {"rtlsdr": ModuleType("rtlsdr"), "rtlsdr.librtlsdr": fake}

    def _lib(self, result=0, fail_after_data=False, ignore_cancel=False):
        import ctypes
        import threading

        class Lib:
            def __init__(self):
                self.cancelled, self.release = threading.Event(), threading.Event()
                self.started, self.resets, self.lengths = 0, 0, []

            def rtlsdr_reset_buffer(self, dev):
                self.resets += 1

            def rtlsdr_read_async(self, dev, cb, ctx, num, length):
                self.started += 1
                self.lengths.append(length)
                if result < 0:
                    return result
                buf = (ctypes.c_ubyte * length).from_buffer_copy(bytes([7]) * length)
                if fail_after_data:
                    cb(ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)), length, ctx)
                    return -5
                stop = self.release if ignore_cancel else self.cancelled
                while not stop.is_set():
                    cb(ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)), length, ctx)
                    time.sleep(0.002)
                self.cancelled.clear()
                return 0

            def rtlsdr_cancel_async(self, dev):
                self.cancelled.set()
                return 0
        return Lib()

    def test_stream_starts_after_a_few_reads_and_stops_at_a_retune(self) -> None:
        import sys
        from unittest import mock
        lib = self._lib()
        backend, modules = self._backend(lib)
        with mock.patch.dict(sys.modules, modules):
            for _ in range(8):
                raw = backend.read_raw(1000)
                self.assertEqual((raw.size, int(raw[0])), (2000, 5))   # blocking reads while hopping
            self.assertEqual(lib.started, 0)
            raw = backend.read_raw(1000)                                # the 9th: the stream takes over
            self.assertEqual((raw.size, int(raw[0]), int(raw[-1])), (2000, 5, 7))  # carry of the blocking reads, then the stream
            self.assertEqual((lib.started, lib.resets), (1, 1))
            self.assertEqual(backend.read_raw(1000).size, 2000)
            backend.set_frequency(131_900_000)                          # retune: stream off, old data gone
            self.assertIsNone(backend._stream_thread)
            self.assertEqual(len(backend._stream_chunks), 0)
            self.assertEqual(int(backend.read_raw(1000)[0]), 5)         # hopping again: blocking reads

    def test_a_gain_step_does_not_interrupt_the_stream(self) -> None:
        import sys
        from unittest import mock
        lib, gains = self._lib(), []
        lib.rtlsdr_set_tuner_gain = lambda dev, tenths: gains.append(tenths) or 0
        backend, modules = self._backend(lib)
        backend.device.get_gains = lambda: [0, 87, 197, 297, 496]
        with mock.patch.dict(sys.modules, modules):
            backend.set_gain("manual", 49.6)                            # while hopping: as always
            for _ in range(9):
                backend.read_raw(1000)
            stream = backend._stream_thread
            backend.set_gain("manual", 20.0)
            self.assertEqual((gains, backend._stream_thread is stream, lib.started), ([197], True, 1))
            self.assertEqual(int(backend.read_raw(1000)[0]), 7)         # still the stream
            backend.set_gain("auto", 0.0)                               # another gain mode: a fresh start
            self.assertIsNone(backend._stream_thread)

    def _crashing(self, **where):
        """A librtlsdr whose calls raise what ctypes raises for an access violation (issue #14)."""
        lib = self._lib()
        for name in where:
            def boom(*a, _n=name):
                raise OSError("exception: access violation writing 0x0000000000000024")
            setattr(lib, name, boom)
        return lib

    def test_a_crash_while_stopping_the_stream_is_a_stream_fault_and_close_skips_the_stream(self) -> None:
        import sys
        from types import SimpleNamespace
        from unittest import mock
        from falconsdr.sdr_backend import StreamFault
        lib = self._crashing(rtlsdr_cancel_async=1)
        backend, modules = self._backend(lib)
        closed = []
        backend.device.close = lambda: closed.append(1)
        with mock.patch.dict(sys.modules, modules):
            for _ in range(9):
                backend.read_raw(1000)               # the stream is running
            with self.assertRaises(StreamFault):
                backend.set_frequency(131_900_000)
            backend.close()                          # must not ask the broken library to stop the stream again
        self.assertEqual(closed, [1])                # but the device is released, so the reopen finds it free

    def test_a_crash_inside_the_stream_thread_reaches_the_reader(self) -> None:
        import sys
        from unittest import mock
        from falconsdr.sdr_backend import StreamFault
        lib = self._crashing(rtlsdr_read_async=1)
        backend, modules = self._backend(lib)
        with mock.patch.dict(sys.modules, modules):
            for _ in range(8):
                backend.read_raw(1000)
            with self.assertRaises(StreamFault):
                backend.read_raw(1000)

    def test_a_crash_while_starting_the_stream_is_a_stream_fault(self) -> None:
        import sys
        from unittest import mock
        from falconsdr.sdr_backend import StreamFault
        backend, modules = self._backend(self._crashing(rtlsdr_reset_buffer=1))
        with mock.patch.dict(sys.modules, modules):
            for _ in range(8):
                backend.read_raw(1000)
            with self.assertRaises(StreamFault):
                backend.read_raw(1000)

    def test_without_the_stream_a_native_error_stays_what_it_was(self) -> None:
        """Only a receiver that was streaming gets the switch-off-and-reopen treatment."""
        from falconsdr.sdr_backend import StreamFault
        backend, _ = self._backend(self._lib(), async_read=False)

        def boom(_hz):
            raise OSError("usb error")
        backend._stop_stream = lambda: boom(0)
        with self.assertRaises(OSError) as ctx:
            backend.set_frequency(131_900_000)
        self.assertNotIsInstance(ctx.exception, StreamFault)

    def test_a_marker_left_by_an_earlier_run_is_stale_and_ours_is_not(self) -> None:
        from unittest import mock
        from falconsdr import sdr_backend as sb
        marker = Path(tempfile.mkdtemp(dir=_HOME)) / "rtlsdr_stream.active"
        with mock.patch.object(sb, "_STREAM_MARKER", marker):
            self.assertFalse(sb._stream_marker_stale())      # nothing there
            sb._stream_marker_set()
            self.assertFalse(sb._stream_marker_stale())      # written by this process
            marker.write_text("1", encoding="utf-8")         # another (dead) run's
            self.assertTrue(sb._stream_marker_stale())
            sb._stream_marker_clear()
            self.assertFalse(marker.exists())

    def test_the_engine_switches_the_stream_off_and_reconnects_without_reconnecting_state(self) -> None:
        from falconsdr.models import ScannerState
        from falconsdr.scanner_engine import ScannerEngine
        from falconsdr.sdr_backend import StreamFault
        cfg = AppConfig()
        cfg.debug_mode, cfg.device.driver = True, "simulated"
        engine = ScannerEngine(cfg, [], [])
        states, logs, saved = [], [], []
        engine.signals.state_changed.connect(states.append)
        engine.signals.log.connect(logs.append)
        engine.signals.async_read_disabled.connect(lambda: saved.append(cfg.device.async_read))
        calls = []
        real_loop = engine._main_loop

        def loop():
            calls.append(1)
            if len(calls) == 1:
                raise StreamFault("exception: access violation writing 0x0000000000000024")
            engine._stop_evt.set()
            return real_loop()
        engine._main_loop = loop
        engine.start()
        engine.join(30)
        self.assertFalse(engine.is_alive())
        self.assertEqual(len(calls), 2)                              # reconnected and carried on
        self.assertFalse(cfg.device.async_read)
        self.assertEqual(saved, [False])                             # the Controller was told to save it
        self.assertTrue(any("0x0000000000000024" in m for m in logs), logs)   # the language of the catalog varies between tests
        self.assertNotIn(ScannerState.RECONNECTING.value, [str(x) for x in states])

    def test_stream_off_when_disabled(self) -> None:
        import sys
        from unittest import mock
        lib = self._lib()
        backend, modules = self._backend(lib, async_read=False)
        with mock.patch.dict(sys.modules, modules):
            for _ in range(12):
                backend.read_raw(1000)
            self.assertEqual(lib.started, 0)

    def test_a_stream_that_cannot_start_falls_back_to_blocking_reads(self) -> None:
        import sys
        from unittest import mock
        lib = self._lib(result=-5)
        backend, modules = self._backend(lib)
        with mock.patch.dict(sys.modules, modules):
            for _ in range(8):
                backend.read_raw(1000)
            raw = backend.read_raw(1000)   # the stream fails at once: this read must still succeed
            self.assertEqual((raw.size, int(raw[-1])), (2000, 5))
            for _ in range(20):
                self.assertEqual(int(backend.read_raw(1000)[-1]), 5)
            self.assertEqual((lib.started, backend._async), (1, False))   # and it is not tried again

    def test_a_stream_that_dies_after_delivering_is_an_error(self) -> None:
        import sys
        from unittest import mock
        lib = self._lib(fail_after_data=True)   # one buffer, then the device is gone
        backend, modules = self._backend(lib)
        with mock.patch.dict(sys.modules, modules):
            for _ in range(8):
                backend.read_raw(1000)
            backend.read_raw(1000)
            with self.assertRaises(RuntimeError):
                for _ in range(200):
                    backend.read_raw(1000)

    def test_buffer_size_follows_the_sample_rate(self) -> None:
        import sys
        from unittest import mock
        for rate, expected in ((2_400_000.0, 65536), (250_000.0, 6656)):
            lib = self._lib()
            backend, modules = self._backend(lib)
            backend.sample_rate = rate
            with mock.patch.dict(sys.modules, modules):
                for _ in range(9):
                    backend.read_raw(1000)
                backend._stop_stream()
            self.assertEqual(lib.lengths, [expected])
            self.assertEqual(expected % 512, 0)

    def test_close_does_not_free_the_device_under_a_stuck_stream(self) -> None:
        import sys
        from types import SimpleNamespace
        from unittest import mock
        from falconsdr import sdr_backend as sb
        lib = self._lib(ignore_cancel=True)
        backend, modules = self._backend(lib)
        closed = []
        backend.device.close = lambda: closed.append(True)
        with mock.patch.dict(sys.modules, modules), mock.patch.object(sb, "_STREAM_STOP_TIMEOUT_S", 0.2):
            for _ in range(9):
                backend.read_raw(1000)
            backend.close()
            self.assertEqual(closed, [])   # the stream thread still runs: the handle stays
            lib.release.set()
            time.sleep(0.05)
            backend2, _ = self._backend(self._lib())
            backend2.device.close = lambda: closed.append(True)
            backend2.close()
            self.assertEqual(closed, [True])   # no stream: closed as usual

    def test_stats_tell_a_loss_from_a_late_callback(self) -> None:
        from falconsdr.sdr_backend import _StreamStats
        step = 65536 / 2 / 2_400_000.0   # one 64 KiB transfer
        ok, late, lossy = _StreamStats(2_400_000.0), _StreamStats(2_400_000.0), _StreamStats(2_400_000.0)
        t = 0.0
        for k in range(1000):            # ~13.6 s
            t += step
            ok.add(t, 65536)
            late.add(t + (0.15 if 400 < k < 410 else 0.0), 65536)   # a stalled process, data waited
            lossy.add(t + (k - 200) * step * 0.1 if k > 200 else t, 65536)  # from k=200 on: 10 % of the time lost
        self.assertLess(ok.lost_s, 0.005)
        self.assertLess(late.lost_s, 0.02)
        self.assertGreater(lossy.lost_s, 0.8)


class FixedLanguageTest(unittest.TestCase):
    def _run(self, fixed: str, speech_s: float = 2.0):
        import sys
        from types import ModuleType, SimpleNamespace
        from unittest import mock
        from falconsdr.config import TranscriptionConfig
        from falconsdr.playback import transcription_engine as te
        seen: dict = {"detect": 0, "language": None}

        def transcribe(audio, **kw):
            seen["language"] = kw.get("language")
            return [], SimpleNamespace(duration_after_vad=0.0)

        def detect(**kw):
            seen["detect"] += 1
            return "pl", 0.9, [("pl", 0.9)]
        model = SimpleNamespace(transcribe=transcribe, detect_language=detect)
        audio_mod = ModuleType("faster_whisper.audio")
        audio_mod.decode_audio = lambda path: "audio"
        with mock.patch.dict(sys.modules, {"faster_whisper": ModuleType("faster_whisper"), "faster_whisper.audio": audio_mod}), \
                mock.patch.object(te, "_get_models", lambda config: (model, None)), \
                mock.patch.object(te, "_speech_seconds", lambda audio: speech_s):
            te.transcribe_recording(SimpleNamespace(path="x.wav", duration_sec=5.0), TranscriptionConfig(fixed_language=fixed))
        return seen

    def test_empty_means_detect_as_before(self) -> None:
        self.assertEqual(self._run(""), {"detect": 1, "language": "pl"})

    def test_a_fixed_language_skips_detection(self) -> None:
        self.assertEqual(self._run(" PL "), {"detect": 0, "language": "pl"})

    def test_a_language_change_does_not_reload_the_models(self) -> None:
        from falconsdr.config import TranscriptionConfig
        from falconsdr.playback import transcription_engine as te
        base = TranscriptionConfig()
        self.assertEqual(te._model_key(base), te._model_key(TranscriptionConfig(fixed_language="pl", min_duration_sec=2.0)))
        self.assertNotEqual(te._model_key(base), te._model_key(TranscriptionConfig(generic_model="small")))


class NoSpeechPreCheckTest(unittest.TestCase):
    def _run(self, speech_s):
        import sys
        from types import ModuleType, SimpleNamespace
        from unittest import mock
        from falconsdr.config import TranscriptionConfig
        from falconsdr.playback import transcription_engine as te
        calls: list[str] = []

        def transcribe(audio, **kw):
            calls.append("transcribe")
            return [], SimpleNamespace(duration_after_vad=0.0)

        model = SimpleNamespace(
            transcribe=transcribe,
            detect_language=lambda **kw: calls.append("detect") or ("en", 0.9, [("en", 0.9)]),
        )
        audio_mod = ModuleType("faster_whisper.audio")
        audio_mod.decode_audio = lambda path: "audio"

        def speech(_audio):
            if isinstance(speech_s, Exception):
                raise speech_s
            return speech_s
        with mock.patch.dict(sys.modules, {"faster_whisper": ModuleType("faster_whisper"), "faster_whisper.audio": audio_mod}), \
                mock.patch.object(te, "_get_models", lambda config: (model, None)), \
                mock.patch.object(te, "_speech_seconds", speech):
            result = te.transcribe_recording(SimpleNamespace(path="x.wav", duration_sec=5.0), TranscriptionConfig())
        return result, calls

    def test_a_clip_without_speech_never_reaches_the_encoder(self) -> None:
        result, calls = self._run(0.1)
        self.assertEqual((result.status, calls), ("no_speech", []))

    def test_a_clip_with_speech_is_detected_and_transcribed(self) -> None:
        _result, calls = self._run(2.0)
        self.assertEqual(calls, ["detect", "transcribe"])

    def test_when_the_vad_itself_fails_the_normal_path_decides(self) -> None:
        _result, calls = self._run(RuntimeError("onnx"))
        self.assertEqual(calls, ["detect", "transcribe"])


class SingleModelTranscriptionTest(unittest.TestCase):
    """New installs use one model (large-v3) for every language; an English model is optional."""

    def _run(self, english_model: str, language: str) -> list[str]:
        import sys
        from types import ModuleType, SimpleNamespace
        from unittest import mock
        from falconsdr.config import TranscriptionConfig
        from falconsdr.playback import transcription_engine as te
        used: list[str] = []

        def fake_load(model_id, config):
            def transcribe(audio, **kw):
                used.append(model_id)
                return [], SimpleNamespace(duration_after_vad=1.0)
            return SimpleNamespace(transcribe=transcribe)

        audio_mod = ModuleType("faster_whisper.audio")
        audio_mod.decode_audio = lambda path: "audio"
        te.unload_models()
        try:
            with mock.patch.dict(sys.modules, {"faster_whisper": ModuleType("faster_whisper"), "faster_whisper.audio": audio_mod}), \
                    mock.patch.object(te, "_load_model", fake_load) as load:
                config = TranscriptionConfig(english_atc_model=english_model)
                te.transcribe_recording(SimpleNamespace(path="x.wav", duration_sec=5.0), config, forced_language=language)
                te._get_models(config)
        finally:
            te.unload_models()
        return used

    def test_default_is_one_model(self) -> None:
        from falconsdr.config import TranscriptionConfig
        self.assertEqual(TranscriptionConfig().english_atc_model, "")
        self.assertEqual(self._run("", "en"), ["large-v3"])
        self.assertEqual(self._run("", "pl"), ["large-v3"])

    def test_english_model_only_gets_english(self) -> None:
        self.assertEqual(self._run("atc-model", "en"), ["atc-model"])
        self.assertEqual(self._run("atc-model", "pl"), ["large-v3"])


class StaticJsTest(unittest.TestCase):
    def test_no_code_hidden_after_a_line_comment(self) -> None:
        """`stmt; // note io.disconnect(); clearInterval(t);` is valid JS and silently drops the rest
        (once left the Recordings page polling the server forever, ~3 requests/s after a few visits)."""
        import re
        root = Path(__file__).resolve().parent.parent / "falconsdr" / "web" / "static"
        bad = []
        for path in root.rglob("*.js"):
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                code = line.split("//", 1)
                if len(code) == 2 and "://" not in line and re.search(r"\w+\([^)]*\);\s+\w[\w.]*\(.*\);\s*$", code[1]):
                    bad.append(f"{path.name}:{number}")
        self.assertEqual(bad, [])

    def test_channels_csv_parser_and_freq_keys(self) -> None:
        import shutil, subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        script = Path(__file__).resolve().parent / "test_channels_csv.mjs"
        res = subprocess.run([node, str(script)], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)

    def test_messages_formatting_helpers(self) -> None:
        import shutil, subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        script = Path(__file__).resolve().parent / "test_messages_format.mjs"
        res = subprocess.run([node, str(script)], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)


class IqUncoveredTimeTest(unittest.TestCase):
    """The acquisition thread counts wall time that no IQ covers: reads are synchronous, so the
    time between two reads is time the dongle drops samples (found while hunting audible gaps)."""

    def test_ignores_reads_while_the_backend_streams(self) -> None:
        import numpy as np
        from falconsdr.sdr_backend import AcquisitionThread

        class Fake:
            sample_rate, label, gain_range_db, streaming = 100_000.0, "fake", (0.0, 50.0), True

            def read(self, n):
                time.sleep(0.030)  # a slow cycle that would count as lost time if it were not a stream
                return np.zeros(n, dtype=np.complex64)

            def close(self):
                pass

        thread = AcquisitionThread(Fake(), 1000, debug=False)
        try:
            for _ in range(10):
                thread.read(1000)
            self.assertEqual((thread._iq_lost_s, thread._iq_streamed_s), (0.0, 0.0))
        finally:
            thread.close()

    def test_counts_a_slow_cycle_but_not_a_retune(self) -> None:
        import numpy as np
        from falconsdr.sdr_backend import AcquisitionThread
        calls, settle = [0], [False]

        class Fake:
            sample_rate, label, gain_range_db = 100_000.0, "fake", (0.0, 50.0)  # 1000 samples = 10 ms

            def read(self, n):
                calls[0] += 1
                slow = calls[0] == 8 or settle[0]  # one hiccup, and the slow 1st read after the retune
                settle[0] = False
                time.sleep(0.010 + (0.080 if slow else 0.0))
                return np.zeros(n, dtype=np.complex64)

            def set_frequency(self, hz):
                time.sleep(0.150)  # a retune stalls the dongle on purpose
                settle[0] = True

            def close(self):
                pass

        thread = AcquisitionThread(Fake(), 1000, debug=False)
        try:
            for _ in range(14):
                thread.read(1000)
            thread.set_frequency(131_900_000)
            for _ in range(12):
                thread.read(1000)
            self.assertGreaterEqual(thread._iq_lost_s, 0.07)   # the hiccup...
            self.assertLess(thread._iq_lost_s, 0.15)           # ...but neither the retune nor its slow first read
            health = thread.health()                           # what Settings -> Receiver health shows
            self.assertEqual((health["backend"], health["chunks_dropped"], health["stream_s"]), ("fake", 0, 0.0))
            self.assertGreater(health["gap_s"], 0.0)
        finally:
            thread.close()



class UpdatesTest(unittest.TestCase):
    ASSETS = [{"name": n, "url": f"https://example/{n}", "size": 10} for n in (
        "falconsdr-1.7.0-1.x86_64.rpm", "FalconSDR-1.7.0-macos-arm64-experimental.zip", "FalconSDR-1.7.0-macos-x86_64-experimental.zip",
        "FalconSDR-1.7.0-windows-x64-portable.zip", "FalconSDR-1.7.0-windows-x64-setup.exe", "FalconSDR-1.7.0-x86_64.AppImage",
        "falconsdr_1.7.0_amd64.deb", "SHA256SUMS")]

    def test_versions_and_the_file_for_each_kind_of_install(self) -> None:
        from falconsdr import updates
        self.assertGreater(updates.parse_version("v1.10.0"), updates.parse_version("1.9.2"))
        self.assertEqual(updates.parse_version("garbage"), ())
        names = {k: (updates.pick_asset(k, self.ASSETS, "x86_64") or {}).get("name") for k in
                 ("windows-setup", "windows-zip", "appimage", "deb", "rpm", "macos", "git")}
        self.assertEqual(names, {"windows-setup": "FalconSDR-1.7.0-windows-x64-setup.exe", "windows-zip": "FalconSDR-1.7.0-windows-x64-portable.zip",
                                 "appimage": "FalconSDR-1.7.0-x86_64.AppImage", "deb": "falconsdr_1.7.0_amd64.deb",
                                 "rpm": "falconsdr-1.7.0-1.x86_64.rpm", "macos": "FalconSDR-1.7.0-macos-x86_64-experimental.zip", "git": None})
        self.assertIsNone(updates.pick_asset("deb", self.ASSETS, "armv7l"))       # a Raspberry Pi: the release page instead
        with mock.patch.object(updates, "_arch", return_value="x86_64"):          # whatever computer runs the tests
            self.assertEqual(updates.action_for("deb", {"assets": self.ASSETS})["command"], "sudo apt install ./falconsdr_1.7.0_amd64.deb")
        self.assertEqual(updates.checksum_for("ab" * 32 + "  a.exe\n" + "cd" * 32 + " *b.deb\n", "b.deb"), "cd" * 32)
        self.assertEqual(updates.checksum_for("x  a.exe", "a.exe"), "")

    def test_release_notes_are_plain_text_per_language(self) -> None:
        from falconsdr import updates
        body = ("**Downloads below** · **[Opis po Polsku](#po-polsku)**\n\n### What's new\n- **SDRplay** through the [API](https://x).\n"
                "- Fixes.\n\n**Server install** picks the latest release:\n```\ncurl ...\n```\n\n### Downloads\n| File |\n"
                "<details>\n<summary><b>Rozwiń</b></summary>\n\n#### Nowości\n- **SDRplay** przez [API](https://x).\n\n"
                " **Instalacja serwera** jedną komendą:\n\n#### Pliki do pobrania\n</details>\n")
        self.assertEqual(updates.release_notes(body), {"en": "- SDRplay through the API.\n- Fixes.", "pl": "- SDRplay przez API."})
        self.assertEqual(updates.release_notes("Just **text** and a [link](u)."), {"en": "Just text and a link."})
        self.assertEqual(updates.release_notes("### What's new\n- after *Later*, again"), {"en": "- after Later, again"})
        self.assertEqual(updates.action_for("server", {"assets": self.ASSETS}), {"type": "command", "command": updates.SERVER_INSTALL})

    def test_not_asked_yet_until_answered(self) -> None:
        cfg = AppConfig()
        self.assertIsNone(cfg.updates.check)        # the UI asks once
        cfg.updates.check = False
        cfg.save()
        self.assertIs(AppConfig.load().updates.check, False)

    def test_a_download_that_does_not_match_sha256sums_is_not_installed(self) -> None:
        import hashlib, io
        from unittest import mock
        from falconsdr import updates
        good = hashlib.sha256(b"the real installer").hexdigest()
        bodies = {"https://example/SHA256SUMS": f"{good}  FalconSDR-1.7.0-windows-x64-setup.exe\n".encode(),
                  "https://example/FalconSDR-1.7.0-windows-x64-setup.exe": b"something else"}
        checker = updates.UpdateChecker.__new__(updates.UpdateChecker)
        checker._lock, checker._install = threading.Lock(), {"state": "downloading", "progress": 0, "error": ""}
        started = mock.Mock()
        with mock.patch.object(updates, "urlopen", lambda req, timeout: io.BytesIO(bodies[req.full_url])), \
                mock.patch.object(updates, "_start_windows_installer", started), \
                mock.patch.object(updates.tempfile, "gettempdir", lambda: os.environ["HOME"]):
            checker._install_worker("windows-setup", self.ASSETS[4], self.ASSETS, quit_app=started, restart_app=started)
        self.assertEqual(checker._install["state"], "error")
        self.assertIn("SHA256SUMS", checker._install["error"])
        started.assert_not_called()
        self.assertFalse((Path(os.environ["HOME"]) / "falconsdr-update" / self.ASSETS[4]["name"]).exists())

    def test_windows_installer_uses_batch_file_without_cmd_quoting(self) -> None:
        from unittest import mock
        from falconsdr import updates
        upd_dir = Path(os.environ["HOME"]) / "falconsdr update 100%"
        upd_dir.mkdir(parents=True, exist_ok=True)
        setup = upd_dir / "FalconSDR-1.12.0-windows-x64-setup.exe"
        setup.write_bytes(b"MZ")
        with mock.patch.object(updates.subprocess, "Popen") as popen:
            updates._start_windows_installer(setup)
        popen.assert_called_once()
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd, ["cmd.exe", "/d", "/c", "update.cmd"])
        self.assertEqual(Path(popen.call_args.kwargs["cwd"]).resolve(), upd_dir.resolve())
        self.assertNotIn('\\"', updates.subprocess.list2cmdline(cmd))
        bat_text = (upd_dir / "update.cmd").read_text(encoding="utf-8")
        self.assertIn("chcp 65001 >nul", bat_text)
        self.assertIn("100%%", bat_text)
        self.assertIn("/SILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS", bat_text)
        self.assertIn('explorer.exe', bat_text)



class SdrplayTest(unittest.TestCase):
    """No RSP here: what can be checked without one (sdr_sdrplay.py, gotcha 62)."""

    @unittest.skipUnless(ctypes.sizeof(ctypes.c_void_p) == 8, "layout measured on 64-bit")
    def test_structures_match_the_3_15_headers(self) -> None:
        # Measured with gcc from SDRplay's own 3.15 headers (identical copies in SatDump and sdrtrunk); MSVC x64 lays
        # these out the same way. A wrong offset here writes into the API's memory at the wrong place.
        from falconsdr import sdr_sdrplay as s
        sizes = {s._DevParams: 64, s._RxChannelParams: 144, s._TunerParams: 72, s._ControlParams: 32, s._Device: 96,
                 s._DeviceParams: 24, s._StreamCbParams: 20, s._EventParams: 16, s._CallbackFns: 24, s._Gain: 24, s._Agc: 20,
                 s._RspDuoTunerParams: 16, s._Rsp2TunerParams: 16, s._RspDxParams: 12}
        self.assertEqual({k.__name__: ctypes.sizeof(k) for k in sizes}, {k.__name__: v for k, v in sizes.items()})
        offsets = [(s._DevParams.rspDxParams, 52), (s._DevParams.samplesPerPkt, 40), (s._RxChannelParams.ctrlParams, 72),
                   (s._RxChannelParams.rsp2TunerParams, 108), (s._RxChannelParams.rspDuoTunerParams, 124),
                   (s._RxChannelParams.rspDxTunerParams, 140), (s._TunerParams.rfFreq, 40), (s._ControlParams.agc, 8),
                   (s._Device.hwVer, 64), (s._Device.dev, 88), (s._StreamCbParams.rfChanged, 8)]
        self.assertEqual([o.offset for o, _ in offsets], [v for _, v in offsets])

    def test_gain_split_bandwidth_and_tables(self) -> None:
        from falconsdr import sdr_sdrplay as s
        # Each band's row has as many LNA states as the header says (RSPIA/RSPII/RSPDX_NUM_LNA_STATES*).
        self.assertEqual([len(s.lna_table(255, f)) for f in (30e6, 125e6, 450e6, 1500e6)], [7, 10, 10, 9])
        self.assertEqual([len(s.lna_table(4, f)) for f in (125e6, 300e6, 450e6, 1500e6)], [27, 28, 21, 19])
        self.assertEqual(len(s.lna_table(2, 125e6)), 9)
        for hw in s.MODELS:
            top = s.max_reduction(hw)
            lo, hi = s.gain_range(hw)
            for freq in (125e6, 450e6):
                for gain in range(int(lo), int(hi) + 1):
                    state, if_gr = s.gain_split(hw, freq, gain)
                    table = s.lna_table(hw, freq)
                    self.assertTrue(0 <= state < len(table) and 20 <= if_gr <= 59, (hw, freq, gain, state, if_gr))
                    achievable = min(table) + 20 <= top - gain <= max(table) + 59
                    if achievable:   # the same physical dB in every band, to the dB
                        self.assertLessEqual(abs((top - gain) - (table[state] + if_gr)), 1, (hw, freq, gain))
        self.assertEqual(s.gain_split(255, 125e6, 90), (0, 33))     # plenty of gain: LNA at full gain, the IF does the rest
        self.assertEqual(s.gain_split(255, 125e6, 30), (7, 55))     # little gain: the LNA reduces only what the IF cannot
        self.assertEqual([s.bandwidth_khz(r) for r in (2e6, 2.4e6, 6e6, 8e6, 10e6)], [1536, 1536, 5000, 6000, 8000])

    def test_open_stream_retune_and_close_against_a_fake_api(self) -> None:
        from unittest import mock
        import numpy as np
        from falconsdr import sdr_sdrplay as s
        from falconsdr.sdr_backend import SoapyBackend
        calls = []

        class FakeApi:
            def __init__(self):
                self.dev_params, self.rx_a, self.rx_b = s._DevParams(), s._RxChannelParams(), s._RxChannelParams()
                self.params = s._DeviceParams(ctypes.pointer(self.dev_params), ctypes.pointer(self.rx_a), ctypes.pointer(self.rx_b))
                self.fail_init = False

            def __getattr__(self, name):          # the calls whose answer does not matter: Success, and recorded
                return lambda *a: calls.append(name[12:]) or 0

            def sdrplay_api_ApiVersion(self, ver):
                ver._obj.value = 3.15
                return 0

            def sdrplay_api_GetDevices(self, devices, count, _max):
                devices[0].SerNo, devices[0].hwVer = b"1234567890", 255
                count._obj.value = 1
                return 0

            def sdrplay_api_GetDeviceParams(self, _dev, out):
                out._obj.contents = self.params
                return 0

            def sdrplay_api_Init(self, _dev, cbs, _ctx):
                calls.append("Init")
                self.cbs = cbs._obj
                return 1 if self.fail_init else 0

            def sdrplay_api_Update(self, _dev, _tuner, reason, ext):
                calls.append(("Update", reason, ext))
                return 0

            def sdrplay_api_GetErrorString(self, _code):
                return b"Fail"

        def feed(api, n, rf=0, value=1000):
            xi, xq = (ctypes.c_short * n)(*[value] * n), (ctypes.c_short * n)(*[-value] * n)
            api.cbs.StreamACbFn(xi, xq, ctypes.pointer(s._StreamCbParams(0, 0, rf, 0, n)), n, 0, None)

        api = FakeApi()
        with mock.patch.object(s, "sdrplay_library", lambda: api), mock.patch.object(s, "_api_users", 0), \
                mock.patch.object(SoapyBackend, "_wait_for_reopen_cooldown", lambda: None), \
                mock.patch.object(SoapyBackend, "_record_close_time", lambda: None):
            be = s.SdrplayBackend("serial=1234567890", 6e6, "manual", 30.0, bias_tee=True)
            self.assertEqual((be.model, api.dev_params.fsFreq.fsHz, api.rx_a.tunerParams.bwType), ("RSP1A", 6e6, 5000))
            self.assertEqual((api.rx_a.rsp1aTunerParams.biasTEnable, calls[-1]), (1, ("Update", 0x10, 0)))   # Bias-T last
            feed(api, 100)
            be.set_frequency(131.5e6)
            feed(api, 100)                       # still the old frequency: dropped
            feed(api, 100, rf=1)                 # the change happens inside this one: dropped too
            feed(api, 50, value=16384)
            iq = be.read(50)
            self.assertEqual((iq.dtype, iq[0]), (np.complex64, np.complex64(0.5 - 0.5j)))
            api.cbs.EventCbFn(1, 1, ctypes.pointer(s._EventParams()), None)       # overload detected: counted, acknowledged
            self.assertEqual((be.overloads, calls[-1]), (1, ("Update", 0x04000000, 0)))
            be.close()
            self.assertEqual(calls[-4:], [("Update", 0x10, 0), "Uninit", "ReleaseDevice", "Close"])   # Bias-T off first
            self.assertEqual(api.rx_a.rsp1aTunerParams.biasTEnable, 0)

            calls.clear()
            api.fail_init = True                 # a failed start must still let go of the RSP and the API
            with self.assertRaises(RuntimeError):
                s.SdrplayBackend("", 6e6, "manual", 30.0)
            self.assertEqual(calls[-2:], ["ReleaseDevice", "Close"])
            with self.assertRaises(RuntimeError):
                s.SdrplayBackend("", 2.4e5, "manual", 30.0)     # below 2 MS/s: said, not attempted

    def test_no_api_installed(self) -> None:
        from unittest import mock
        from falconsdr import sdr_backend, sdr_sdrplay as s
        with mock.patch.object(s, "sdrplay_library", lambda: None):
            self.assertEqual(s.enumerate_devices(), [])
            self.assertEqual(s.api_status(), {"loads": False, "version": "", "error": ""})
            with self.assertRaisesRegex(RuntimeError, "sdrplay.com"):
                sdr_backend.open_real_backend("sdrplay_native", "", 6e6, "manual", 30.0)


class ProbeRunTest(unittest.TestCase):
    def test_runs_the_probe_as_a_child_and_keeps_its_output(self) -> None:
        from unittest import mock
        import sys
        from falconsdr import sdr_native, sdr_probe
        child = [sys.executable, "-c", "import sys; print('Probing'); print('Step 1/4: gain'); "
                 "print('Allocating 15 zero-copy buffers', file=sys.stderr); print('RESULT {}')"]
        with mock.patch.object(sdr_native, "self_command", lambda *a: child):
            sdr_probe.start_in_background()
            with self.assertRaises(RuntimeError):   # one at a time: both would open the same receiver
                sdr_probe.start_in_background()
            deadline = time.monotonic() + 10
            while sdr_probe.state()["running"] and time.monotonic() < deadline:
                time.sleep(0.05)
        # Steps are progress, driver chatter on stderr is left out of a report that succeeded.
        self.assertEqual(sdr_probe.state(), {"running": False, "lines": ["Probing", "RESULT {}"], "code": 0,
                                             "step": 1, "steps": 4, "elapsed_s": None})


class DumpsChunkedTest(unittest.TestCase):
    def test_same_json_as_dumps_for_the_caches(self) -> None:
        from falconsdr.config import dumps_chunked
        data = {"a|1|2": {"text": "zażółć gęślą", "n": 1.5, "ok": True, "x": None}, "b": {}, 'q"uote': {"t": "\n"}}
        for kwargs in ({}, {"ensure_ascii": False}):
            self.assertEqual(json.loads(dumps_chunked(data, **kwargs)), data)
        self.assertEqual(dumps_chunked({}), "{}")


class AudioAnalysisStreamingTest(unittest.TestCase):
    """A recording can last hours; analysis reads it block by block (an 850 MB one was loaded
    whole, took ~8 GB and got the server OOM-killed on every start)."""

    def _wav(self, frames: int, channels: int = 1) -> Path:
        import wave
        import numpy as np
        rng = np.random.default_rng(3)
        x = (rng.normal(0, 2000, frames * channels) * np.repeat(1 + (np.arange(frames) // 3000 % 5), channels)).clip(-32768, 32767)
        x[5000:5400] = 32767  # some clipping
        path = Path(tempfile.mkdtemp()) / "t.wav"
        with wave.open(str(path), "wb") as w:
            w.setnchannels(channels); w.setsampwidth(2); w.setframerate(12500)
            w.writeframes(x.astype("<i2").tobytes())
        return path

    def test_block_size_does_not_change_the_result(self) -> None:
        from unittest import mock
        from falconsdr.playback import audio_analysis as aa
        for channels in (1, 2):
            path = self._wav(70_001, channels)
            whole = (aa.analyze_wav(path), aa.compute_waveform_peaks(path, 400))
            with mock.patch.object(aa, "BLOCK_FRAMES", 1300), mock.patch.object(aa, "PEAK_RESOLUTION", 70_001):
                blocks = (aa.analyze_wav(path), aa.compute_waveform_peaks(path, 400))
            self.assertEqual(whole[0], blocks[0])
            self.assertEqual(whole[1].tolist(), blocks[1].tolist())
            self.assertGreater(whole[0].clipping_ratio, 0)
            self.assertAlmostEqual(whole[0].duration_sec, 70_001 / 12500)

    def test_mp3_is_decoded_to_a_temp_file_that_is_removed(self) -> None:
        from falconsdr.audio_transcode import ffmpeg_exe, transcode_to_mp3
        from falconsdr.playback import audio_analysis as aa
        from falconsdr.playback.config import APP_DATA_DIR
        if ffmpeg_exe() is None:
            self.skipTest("no ffmpeg")
        mp3 = transcode_to_mp3(self._wav(25_000))
        self.assertIsNotNone(mp3)
        quality, peaks = aa.analyze_wav(mp3), aa.compute_waveform_peaks(mp3, 400)
        self.assertTrue(quality.readable)
        self.assertAlmostEqual(quality.duration_sec, 2.0, delta=0.15)
        self.assertEqual(peaks.size, 400)
        self.assertEqual(list(APP_DATA_DIR.glob("decode-*.wav")), [])  # nothing left behind
        broken = Path(tempfile.mkdtemp()) / "x.mp3"
        broken.write_bytes(b"not an mp3")
        self.assertFalse(aa.analyze_wav(broken).readable)
        self.assertEqual(list(APP_DATA_DIR.glob("decode-*.wav")), [])  # nor after a failed decode

    def test_only_one_block_is_in_memory(self) -> None:
        from unittest import mock
        from falconsdr.playback import audio_analysis as aa
        path = self._wav(70_001)
        with mock.patch.object(aa, "BLOCK_FRAMES", 1300):
            sizes = [len(block) for block, *_ in aa._stream_samples(path, aa.WINDOW_SEC)]
        self.assertLessEqual(max(sizes), 1300)
        self.assertEqual(sum(sizes), 70_001)


class SoftwareAgcTest(unittest.TestCase):
    """Fake clock, one peak per 30 ms tick like the scan loop."""

    def _run(self, peaks_db, seconds, gain=40.0):
        from unittest import mock
        from falconsdr.agc import SoftwareAgc
        clock = [1000.0]
        with mock.patch("falconsdr.agc.time.monotonic", lambda: clock[0]):
            agc, steps = SoftwareAgc(gain), []
            for i in range(int(seconds / 0.03)):
                clock[0] += 0.03
                new = agc.step(10 ** (peaks_db(i, agc.gain_db) / 20.0), (0.0, 49.6))
                if new is not None:
                    steps.append(round(clock[0] - 1000.0, 2))
        return steps, agc

    def test_noisy_but_steady_level_does_not_step(self) -> None:
        # Target -6 dBFS; single-chunk peaks swing between -1 and -11 dBFS around it.
        steps, _ = self._run(lambda i, g: -6.0 + (5.0 if i % 2 else -5.0), 20)
        self.assertEqual(steps, [])

    def test_sustained_error_is_corrected_within_about_a_second_each_step(self) -> None:
        # The station really is 10 dB too hot at gain 40: ends near target, in steps >= 1 s apart.
        steps, agc = self._run(lambda i, g: -6.0 + 10.0 + (g - 40.0), 8)
        self.assertTrue(steps and all(b - a >= 1.0 for a, b in zip(steps, steps[1:])))
        self.assertLess(agc.gain_db, 40.0)
        self.assertAlmostEqual(agc.gain_db, 30.0, delta=3.5)

    def test_near_full_scale_peak_is_acted_on_at_once(self) -> None:
        steps, _ = self._run(lambda i, g: -0.2, 1.2)  # clipping from the start
        self.assertTrue(steps and steps[0] <= 1.05)


    def test_a_transmission_is_not_cut_for_a_small_correction(self) -> None:
        from falconsdr.agc import SoftwareAgc
        from unittest import mock
        for level_db, busy, want in ((-14.0, False, True), (-14.0, True, False), (-25.0, True, True), (0.0, True, True)):
            clock = [1000.0]
            with self.subTest(level=level_db, busy=busy), mock.patch("falconsdr.agc.time.monotonic", lambda: clock[0]):
                agc, stepped = SoftwareAgc(30.0), False
                for _ in range(100):
                    clock[0] += 0.03
                    stepped = stepped or agc.step(10 ** (level_db / 20.0), (0.0, 49.6), busy) is not None
                self.assertEqual(stepped, want)

    def test_a_clipped_voice_is_corrected_within_half_a_second(self) -> None:
        # 15 dB over full scale: the peak reads 0 dBFS until the gain is low enough (issue #8).
        steps, agc = self._run(lambda i, g: min(0.0, 15.0 + g - 40.0), 3)
        self.assertLess(agc.gain_db, 25.5)
        self.assertLess(steps[2], 0.7)


class GainStepLandingTest(unittest.TestCase):
    def test_the_audio_is_rescaled_when_the_new_gain_arrives_not_before(self) -> None:
        from types import SimpleNamespace
        import numpy as np
        from falconsdr.scanner_engine import ScannerEngine
        for old_blocks, told_after in ((0, 1), (2, 3), (9, 4)):       # 9: the level never moves - told anyway
            with self.subTest(old_blocks=old_blocks):
                told, steps = [], iter([24.0])
                slot = SimpleNamespace(linger_deadline=None, level_history=[1], demod=SimpleNamespace(notify_rf_gain_change=told.append))
                engine = SimpleNamespace(_software_agc=SimpleNamespace(gain_db=30.0, step=lambda *a: next(steps, None)), _slots={1: slot}, _taps={}, _gain_step=None,
                                         _backend=SimpleNamespace(gain_range_db=(0, 50), set_gain=lambda *a: None), _applied_gain_db=30.0)
                engine._gain_step_landed = lambda level: ScannerEngine._gain_step_landed(engine, level)
                block = lambda amp: np.full(100, amp, np.complex64)
                ScannerEngine._maybe_run_software_agc(engine, block(0.9))
                self.assertEqual(told, [])
                when = []
                for i in range(6):
                    ScannerEngine._maybe_run_software_agc(engine, block(0.9 if i < old_blocks else 0.45))
                    when.append(len(told))
                self.assertEqual(when.index(1) + 1, told_after)
                self.assertEqual(len(told), 1)
                self.assertAlmostEqual(told[0], 0.501, places=3)
                self.assertEqual(slot.level_history, [])


class SquelchHangTest(unittest.TestCase):
    def _muted(self, modulation, levels):
        from types import SimpleNamespace
        from unittest import mock
        from falconsdr import scanner_engine
        slot = scanner_engine._Slot(1, "", modulation, 0.0, SimpleNamespace(), SimpleNamespace(), SimpleNamespace())
        clock, out = [1000.0], []
        with mock.patch.object(scanner_engine.time, "monotonic", lambda: clock[0]):
            for level in levels:
                clock[0] += 0.03
                slot.was_squelched = slot.squelched(level, -56.0)
                out.append(slot.was_squelched)
        return out

    def test_short_dips_of_a_weak_voice_are_not_muted_but_the_end_is(self) -> None:
        from falconsdr.models import Modulation
        voice = ([-54.0] * 5 + [-60.0] * 6) * 4
        for modulation in (Modulation.AM, Modulation.NFM):
            muted = self._muted(modulation, voice + [-60.0] * 30)
            self.assertFalse(any(muted[:len(voice)]))
            self.assertTrue(all(muted[-20:]))
        reopened = self._muted(Modulation.AM, [-54.0] + [-60.0] * 20 + [-54.0])
        self.assertEqual((reopened[-2], reopened[-1]), (True, False))

    def test_fm_is_muted_at_once_when_the_carrier_is_gone(self) -> None:
        from falconsdr.models import Modulation
        self.assertEqual(self._muted(Modulation.NFM, [-40.0, -80.0, -80.0]), [False, True, True])


class LiveBandOverrideTest(unittest.TestCase):
    def test_open_window_sees_a_patched_band(self) -> None:
        """merge_patch replaces config.bands with new objects; the window an
        open transmission sits on must still pick up the edited trigger."""
        from types import SimpleNamespace
        from falconsdr.config import VfoRangeConfig
        from falconsdr.controller import merge_patch
        from falconsdr.scanner_engine import ScannerEngine
        cfg = AppConfig()
        cfg.bands = [VfoRangeConfig(id="b1", trigger_level_dbfs=-47.0)]
        engine = SimpleNamespace(config=cfg)
        win = SimpleNamespace(band=cfg.bands[0])  # as _rebuild_windows() tags it
        self.assertEqual(ScannerEngine._effective_trigger_dbfs(engine, win), -47.0)
        merge_patch(cfg, {"bands": [{"id": "b1", "trigger_level_dbfs": -60.0}]})
        self.assertEqual(ScannerEngine._effective_trigger_dbfs(engine, win), -60.0)
        merge_patch(cfg, {"bands": []})  # band deleted meanwhile: keep what the window has
        self.assertEqual(ScannerEngine._effective_trigger_dbfs(engine, win), -47.0)

    def test_power_of_a_dropped_frequency_does_not_raise(self) -> None:
        import numpy as np
        from falconsdr.channelizer import channel_powers_from_spectrum
        bins = np.linspace(-1e6, 1e6, 2001)
        spectrum = (bins, np.concatenate(([0.0], np.cumsum(np.ones(2000)))))
        out = channel_powers_from_spectrum(spectrum, 100e6, [100_000_000, 100_050_000], {100_000_000: 12_500.0})
        self.assertEqual(set(out), {100_000_000, 100_050_000})

    def test_outer_skirt_channels_monitored_without_edge_boost(self) -> None:
        from types import SimpleNamespace
        from falconsdr.channelizer import USABLE_FRACTION
        from falconsdr.config import AppConfig, VfoRangeConfig
        from falconsdr.scanner_engine import ScannerEngine

        cfg = AppConfig()
        cfg.device.sample_rate_hz = 2_400_000.0
        cfg.bands = [VfoRangeConfig(id="air", label="air", start_hz=121_000_000, stop_hz=136_800_000, step_hz=8_333, enabled=True)]
        eng = ScannerEngine(cfg, [], [])
        eng._rebuild_windows()
        wins = eng._default_lane.windows
        self.assertGreaterEqual(len(wins), 6)
        # Middle window must also monitor neighbouring same-band channels inside the outer 5% IQ skirt
        mid = wins[len(wins) // 2]
        usable_half = cfg.device.sample_rate_hz * USABLE_FRACTION / 2.0
        half_iq = cfg.device.sample_rate_hz / 2.0
        self.assertLess(min(mid.freqs), mid.center_hz - usable_half)
        self.assertGreater(max(mid.freqs), mid.center_hz + usable_half)
        # Must stay strictly clear of Nyquist by at least 12.5 kHz
        self.assertGreaterEqual(min(mid.freqs), mid.center_hz - half_iq + 12_500)
        self.assertLessEqual(max(mid.freqs), mid.center_hz + half_iq - 12_500)

        # EdgeCompensation must boost inner channels but leave outer-skirt channels unboosted
        fake_ec = SimpleNamespace(has_data=True, correction_db=lambda _off: 4.5)
        eng._edge_compensation = fake_ec
        inner_f = mid.center_hz + 500_000
        skirt_f = mid.center_hz - int(usable_half + 60_000)
        comp = eng._apply_edge_compensation({inner_f: -60.0, skirt_f: -60.0}, mid.center_hz)
        self.assertAlmostEqual(comp[inner_f], -55.5)
        self.assertAlmostEqual(comp[skirt_f], -60.0)


class AmBlockEdgeTest(unittest.TestCase):
    """Demodulating in 30 ms blocks must equal demodulating the stream in one
    go - a per-block resample_poly sagged the AM envelope at every block edge
    (a 33 Hz buzz)."""

    def test_blockwise_equals_whole(self):
        import numpy as np
        from falconsdr.dsp import Demodulator
        from falconsdr.models import Modulation
        fs, chunk = 2_400_000, 72_000
        t = np.arange(fs) / fs
        iq = (0.3 * (1 + 0.5 * np.sin(2 * np.pi * 1000 * t))).astype(np.complex64)
        whole = np.abs(Demodulator(fs)._decimate(iq))
        d = Demodulator(fs)
        blocks = np.abs(np.concatenate([d._decimate(iq[i:i + chunk]) for i in range(0, fs, chunk)]))
        self.assertLess(np.abs(whole[1000:11000] - blocks[1000:11000]).max(), 1e-3)


class DigitalVoiceTest(unittest.TestCase):
    def test_stream_resampler_matches_one_call_on_the_whole_stream(self) -> None:
        import numpy as np
        from scipy.signal import resample_poly
        from falconsdr.dsp import StreamResampler
        rng = np.random.default_rng(1)
        for fs in (2_400_000, 2_048_000):
            x = (rng.standard_normal(fs // 4) + 1j * rng.standard_normal(fs // 4)).astype(np.complex64)
            g = np.gcd(48000, fs)
            whole = resample_poly(x, 48000 // g, fs // g)
            r, parts, i = StreamResampler(fs, 48000, predecimate=False), [], 0
            while i < x.size:  # odd block sizes, some shorter than the filter
                n = int(rng.integers(300, 80000))
                parts.append(r.process(x[i:i + n]))
                i += n
            y = np.concatenate(parts)
            self.assertGreater(y.size, whole.size - 50)  # only the last few samples still wait for more input
            np.testing.assert_allclose(y, whole[:y.size], atol=1e-5)

    def test_predecimation_gives_the_same_audio_for_a_fraction_of_the_work(self) -> None:
        import time
        import numpy as np
        from falconsdr.dsp import StreamResampler
        rng = np.random.default_rng(2)
        fs, to = 2_400_000, 12_500
        n = fs * 3 // 10
        t = np.arange(n) / fs
        wanted = 0.1 * (1 + 0.6 * np.sin(2 * np.pi * 1000 * t))                               # 1 kHz AM on the carrier, at 0 Hz
        loud = 3.0 * (1 + 0.5 * np.sin(2 * np.pi * 600 * t)) * np.exp(2j * np.pi * 25_000 * t)  # a neighbour 25 kHz away, 30 dB louder
        x = (wanted + loud + (rng.standard_normal(n) + 1j * rng.standard_normal(n)) * 0.002).astype(np.complex64)

        def run(pre, sizes):
            r, parts, i = StreamResampler(fs, to, predecimate=pre), [], 0
            while i < x.size:
                k = sizes if isinstance(sizes, int) else int(rng.integers(*sizes))
                parts.append(r.process(x[i:i + k]))
                i += k
            return np.concatenate(parts)
        two_stage = run(True, (700, 90_000))                    # odd block sizes, some shorter than the filters
        one_call = run(True, x.size)
        single = run(False, x.size)
        m = min(two_stage.size, one_call.size)
        np.testing.assert_allclose(two_stage[:m], one_call[:m], atol=1e-6)    # block edges leave no trace
        a, b = np.abs(single[400:-400]), np.abs(run(True, x.size)[400:-400])
        n_cmp = min(a.size, b.size)
        best = min(range(-6, 7), key=lambda s: float(np.linalg.norm(a[10:n_cmp - 10] - np.roll(b[:n_cmp], s)[10:n_cmp - 10])))
        err = np.linalg.norm(a[10:n_cmp - 10] - np.roll(b[:n_cmp], best)[10:n_cmp - 10]) / np.linalg.norm(a[10:n_cmp - 10])
        self.assertLess(20 * np.log10(err), -45)                              # the envelope (AM audio) is the same
        r = StreamResampler(fs, to)
        self.assertIsNotNone(r._pre)                                          # 192:1 gets the pre-stage...
        self.assertIsNone(StreamResampler(250_000, 48_000)._pre)               # ...a small ratio does not
        def best_of(predecimate: bool) -> float:
            times = []
            for _ in range(5):
                t0 = time.perf_counter()
                StreamResampler(fs, to, predecimate=predecimate).process(x)
                times.append(time.perf_counter() - t0)
            return min(times)
        slow, fast = best_of(False), best_of(True)
        self.assertLess(fast, slow / 1.8)                                      # measured 3.6x; min-of-5 avoids VM jitter on CI

    @staticmethod
    def _fsk4_iq(seconds, offset_hz, neighbour_db=None, fs=2_400_000):
        """4FSK (+-648/+-1944 Hz, 4800 baud) at fs, a carrier offset, optionally a neighbour 12.5 kHz up."""
        import numpy as np
        rng = np.random.default_rng(7)
        sps = fs // 4800
        freq = np.repeat(rng.choice([-3, -1, 1, 3], int(seconds * 4800)) * 648.0, sps)
        iq = np.exp(2j * np.pi * np.cumsum(freq + offset_hz) / fs)
        if neighbour_db is not None:
            other = np.repeat(rng.choice([-3, -1, 1, 3], freq.size // sps) * 648.0, sps)
            iq = iq + 10 ** (neighbour_db / 20) * np.exp(2j * np.pi * np.cumsum(other + 12500.0) / fs)
        return iq.astype(np.complex64), freq

    @staticmethod
    def _discriminated(iq, fs=2_400_000):
        import numpy as np
        from falconsdr.dsp import Demodulator
        demod, block = Demodulator(fs, 48000), int(fs * 0.03)
        return np.concatenate([demod.discriminate(iq[i:i + block], 0.0, 48000) for i in range(0, iq.size - block, block)])

    def test_discriminator_takes_out_the_carrier_offset(self) -> None:
        """A dongle's ppm error used to ride on the discriminator output (5200 int16 per kHz) and clip it."""
        import numpy as np
        for offset in (0.0, 5000.0, -8000.0, 20000.0):
            out = self._discriminated(self._fsk4_iq(0.6, offset)[0])[1000:]
            self.assertLess(abs(float(out.mean())), 0.03, offset)             # rad/sample; 0.03 = 230 Hz
            self.assertLess(float(np.abs(out).max()) * 40000, 32767, offset)  # what DsdDecoder.feed scales to int16

    def test_discriminator_rejects_a_neighbouring_channel(self) -> None:
        import numpy as np
        iq, freq = self._fsk4_iq(0.6, 0.0, neighbour_db=-10.0)
        out = self._discriminated(iq)[1000:]
        ref = (2 * np.pi * freq[::50] / 48000)[1000:1000 + out.size]
        out = out[:ref.size]
        best = max(float(np.corrcoef(out[max(lag, 0):out.size + min(lag, 0)], ref[max(-lag, 0):ref.size + min(-lag, 0)])[0, 1])
                   for lag in range(-80, 81, 2))                              # the channel filter delays by ~50 samples
        self.assertGreater(best, 0.9)                                         # 0.47 without the channel filter

    def test_digital_slot_ignores_squelch_analog_still_obeys(self) -> None:
        import numpy as np
        from types import SimpleNamespace
        from falconsdr.models import Modulation
        from falconsdr.scanner_engine import ScannerEngine
        played = []
        engine = SimpleNamespace(_play_and_record_slot=lambda slot, audio, squelched: played.append(squelched),
                                 signals=SimpleNamespace(log=SimpleNamespace(emit=lambda *a: None)))
        iq = np.zeros(1000, np.complex64)
        demod = SimpleNamespace(sample_rate=1000, discriminate=lambda *a: np.zeros(48, np.float32),
                                demod=lambda *a: np.zeros(12, np.float32))
        digital = SimpleNamespace(dsd=SimpleNamespace(feed=lambda x: None, read=lambda n: np.zeros(n, np.float32),
                                                      talkgroup="", source=""),
                                  demod=demod, offset_hz=0.0, modulation=Modulation.DMR, freq_hz=1, announced_call=None, data_decoder=None)
        analog = SimpleNamespace(dsd=None, demod=demod, offset_hz=0.0, modulation=Modulation.NFM, freq_hz=1, data_decoder=None)
        ScannerEngine._process_one_slot(engine, digital, iq, True)
        ScannerEngine._process_one_slot(engine, analog, iq, True)
        self.assertEqual(played, [False, True])

    def test_decoder_parses_calls_and_keeps_its_timeline(self) -> None:
        import numpy as np
        from falconsdr import digital_voice
        dec = digital_voice.DsdDecoder.__new__(digital_voice.DsdDecoder)  # no dsd-fme process
        dec.out_rate, dec._frac, dec._buf, dec._lock = 12500, 0.0, np.zeros(0, np.float32), threading.Lock()
        dec.talkgroup = dec.source = ""
        dec.encrypted = False
        dec._proc = type("P", (), {"stderr": [b"12:00 Sync: +DMR  slot1 | TGT=260 SRC=2601234 Group\n",
                                              b"Encrypted call\n"]})()
        dec._read_info()
        self.assertEqual((dec.talkgroup, dec.source, dec.encrypted), ("260", "2601234", True))
        dec._proc = type("P", (), {"stderr": [b"Sync: +YSF  DST: ALL        SRC: SP8ABC     \n"]})()
        dec._read_info()
        self.assertEqual((dec.talkgroup, dec.source), ("ALL", "SP8ABC"))
        # Silence while nothing is decoded, then voice - always exactly n samples per call.
        self.assertEqual(dec.read(375).tolist(), [0.0] * 375)
        dec._buf = np.full(800, 0.5, np.float32)
        out = np.concatenate([dec.read(375) for _ in range(10)])
        self.assertEqual(out.size, 3750)
        self.assertAlmostEqual(float(out[:1000].mean()), 0.5, places=3)  # 800 samples @ 8 kHz = 1250 @ 12.5 kHz


    def test_download_retries_only_certificate_errors_with_other_trust_stores(self) -> None:
        import ssl
        import urllib.error
        from unittest import mock
        from falconsdr import digital_voice
        seen = []

        def fake(url, timeout, context):
            seen.append(context)
            if context is None:  # the default store doesn't know the issuer
                raise urllib.error.URLError(ssl.SSLCertVerificationError("unable to get issuer certificate"))
            return "response"

        with mock.patch("urllib.request.urlopen", fake):
            self.assertEqual(digital_voice._urlopen("https://example.invalid/x"), "response")
        self.assertEqual(len(seen), 2)  # default, then the OS verifier
        seen.clear()

        def offline(url, timeout, context):
            seen.append(context)
            raise urllib.error.URLError(OSError("network unreachable"))

        with mock.patch("urllib.request.urlopen", offline), self.assertRaises(urllib.error.URLError):
            digital_voice._urlopen("https://example.invalid/x")
        self.assertEqual(seen, [None])  # not a certificate problem - no second try


class DigitalDownloadChecksumTest(unittest.TestCase):
    def _serve_bytes(self, data: bytes):
        import io
        from unittest import mock
        from falconsdr import digital_voice
        return digital_voice, mock.patch.object(digital_voice, "_urlopen", lambda url: io.BytesIO(data))

    def test_a_download_that_is_not_the_tested_one_is_removed_and_refused(self) -> None:
        import gzip, hashlib
        payload = b"tar-bytes"
        dv, patch = self._serve_bytes(gzip.compress(payload))
        dest = Path(tempfile.mkdtemp(dir=_HOME)) / "a.tar.gz"
        with patch:
            dv._download("https://github.com/x/y/z", dest, hashlib.sha256(payload).hexdigest(), gunzip=True)
            self.assertTrue(dest.exists())  # right bytes, even if re-compressed
            with self.assertRaises(RuntimeError):
                dv._download("https://github.com/x/y/z", dest, "0" * 64, gunzip=True)
        self.assertFalse(dest.exists())


class RtlSdrListTest(unittest.TestCase):
    def test_every_dongle_is_listed_and_shared_serials_go_by_usb_order(self) -> None:
        import sys
        import types
        from unittest import mock
        from falconsdr import sdr_backend
        serials = ["SDR-A", "00000001", "00000001", None]  # None: in use / no WinUSB driver

        def read(_lib, i):
            if serials[i] is None:
                raise OSError("busy")
            return serials[i]

        lib = types.SimpleNamespace(rtlsdr_get_device_count=lambda: len(serials))
        fake = types.ModuleType("rtlsdr.librtlsdr")
        fake.librtlsdr = lib
        with mock.patch.dict(sys.modules, {"rtlsdr": types.ModuleType("rtlsdr"), "rtlsdr.librtlsdr": fake}), \
                mock.patch.object(sdr_backend, "HAVE_RTLSDR_NATIVE", True), \
                mock.patch.object(sdr_backend, "_read_serial", read):
            devs = sdr_backend.RtlSdrBackend.enumerate_devices()
        self.assertEqual(len(devs), 4)  # one unreadable dongle no longer hides the others
        self.assertEqual(devs[0]["serial"], "SDR-A")  # unique serial: stable across replugging
        self.assertNotIn("index", devs[0])
        self.assertEqual([d.get("index") for d in devs[1:]], ["1", "2", "3"])
        self.assertTrue(all("," not in d["label"] for d in devs))  # Controller.devices() joins with commas


class BiasTeeTest(unittest.TestCase):
    """Bias-T powers the antenna: on only when asked, only once the device is
    fully set up, re-asserted on retune, and always off again on close."""

    def test_native_rtlsdr(self) -> None:
        from unittest import mock
        from falconsdr import sdr_backend
        calls = []

        class FakeRtl:
            fail_gains = False

            def __init__(self, **_kw):
                pass

            def set_bias_tee(self, on):
                calls.append(on)

            def get_gains(self):
                if FakeRtl.fail_gains:
                    raise OSError("usb gone")
                return [0, 496]

            def set_gain(self, _g):
                pass

            def close(self):
                calls.append("close")

        with mock.patch.object(sdr_backend, "HAVE_RTLSDR_NATIVE", True), \
                mock.patch.object(sdr_backend, "RtlSdr", FakeRtl, create=True), \
                mock.patch.object(sdr_backend.SoapyBackend, "_wait_for_reopen_cooldown", staticmethod(lambda: None)), \
                mock.patch.object(sdr_backend.SoapyBackend, "_record_close_time", staticmethod(lambda: None)):
            b = sdr_backend.RtlSdrBackend("", 2_400_000, "manual", 30.0)
            self.assertNotIn(True, calls)  # default: never on
            b.close()
            calls.clear()
            b = sdr_backend.RtlSdrBackend("", 2_400_000, "manual", 30.0, bias_tee=True)
            self.assertEqual(calls, [False, True])  # off while setting up, on at the very end
            b.set_frequency(121_500_000)
            self.assertEqual(calls[-1], True)
            b.close()
            self.assertEqual(calls[-2:], [False, "close"])
            calls.clear()
            FakeRtl.fail_gains = True  # a failed open must never leave it powered
            with self.assertRaises(OSError):
                sdr_backend.RtlSdrBackend("", 2_400_000, "manual", 30.0, bias_tee=True)
            self.assertNotIn(True, calls)

    def test_close_skips_bias_tee_when_already_closed_and_each_device_owns_counter(self) -> None:
        import ctypes
        from unittest import mock
        from falconsdr import sdr_backend
        calls = []

        class FakeRtl:
            num_bytes_read = ctypes.c_int32(0)  # mimics pyrtlsdr <= 0.5.2 class attribute

            def __init__(self, **_k):
                self.device_opened = True

            def set_bias_tee(self, on):
                calls.append(on)

            def get_gains(self):
                return [0, 496]

            def set_gain(self, _g):
                pass

            def close(self):
                self.device_opened = False
                calls.append("close")

        with mock.patch.object(sdr_backend, "HAVE_RTLSDR_NATIVE", True), \
                mock.patch.object(sdr_backend, "RtlSdr", FakeRtl, create=True), \
                mock.patch.object(sdr_backend.SoapyBackend, "_wait_for_reopen_cooldown", staticmethod(lambda: None)), \
                mock.patch.object(sdr_backend.SoapyBackend, "_record_close_time", staticmethod(lambda: None)):
            b1 = sdr_backend.RtlSdrBackend("index=0", 2_400_000, "manual", 30.0)
            b2 = sdr_backend.RtlSdrBackend("index=1", 2_400_000, "manual", 30.0)
            # Each backend must own its own c_int32 counter, never sharing FakeRtl.num_bytes_read.
            self.assertIsNot(b1.device.num_bytes_read, FakeRtl.num_bytes_read)
            self.assertIsNot(b1.device.num_bytes_read, b2.device.num_bytes_read)

            # Simulate pyrtlsdr closing the device on USB disconnect before RtlSdrBackend.close() runs.
            calls.clear()
            b1.device.device_opened = False
            b1.close()
            self.assertEqual(calls, ["close"])

            # Faulted backend must also skip set_bias_tee(False).
            calls.clear()
            b2._faulted = True
            b2.close()
            self.assertEqual(calls, ["close"])

    def test_soapy(self) -> None:
        from types import SimpleNamespace
        from unittest import mock
        from falconsdr import sdr_backend
        writes = []

        class FakeDevice:
            def __init__(self, _args):
                pass

            def writeSetting(self, k, v):
                writes.append((k, v))

            def readStream(self, *_a, **_k):
                return SimpleNamespace(ret=-1)  # nothing queued (the retune flush)

            def getStreamMTU(self, _stream):
                return 8192

            def __getattr__(self, name):  # every other Soapy call: accept and do nothing
                return lambda *a, **k: SimpleNamespace(minimum=lambda: 0.0, maximum=lambda: 49.6)

        soapy = SimpleNamespace(Device=FakeDevice)
        with mock.patch.object(sdr_backend, "HAVE_SOAPY", True), \
                mock.patch.object(sdr_backend, "SoapySDR", soapy, create=True), \
                mock.patch.object(sdr_backend, "SOAPY_SDR_RX", 0, create=True), \
                mock.patch.object(sdr_backend, "SOAPY_SDR_CF32", "CF32", create=True), \
                mock.patch.object(sdr_backend, "SdrIoDiagLogger", lambda: None), \
                mock.patch.object(sdr_backend.SoapyBackend, "_wait_for_reopen_cooldown", staticmethod(lambda: None)), \
                mock.patch.object(sdr_backend.SoapyBackend, "_record_close_time", staticmethod(lambda: None)):
            b = sdr_backend.SoapyBackend("rtlsdr", "biastee=true", 2_400_000, "manual", 30.0)
            self.assertNotIn("true", [v for _k, v in writes])  # neither by default nor smuggled in via device_args
            b.close()
            writes.clear()
            b = sdr_backend.SoapyBackend("rtlsdr", "", 2_400_000, "manual", 30.0, bias_tee=True)
            self.assertEqual(writes[-2:], [("biastee", "true"), ("bias_tee", "true")])
            self.assertNotIn(("offset_tuning", "true"), writes)
            writes.clear()
            b.set_frequency(121_500_000)
            self.assertEqual(writes, [("biastee", "true"), ("bias_tee", "true")])
            b.close()
            self.assertEqual(writes[-3:], [("biastee", "false"), ("bias_tee", "false"), ("offset_tuning", "false")])


class SoapyRetuneTest(unittest.TestCase):
    def test_an_rtlsdr_gain_snaps_to_the_nearest_tuner_step_like_the_native_backend(self) -> None:
        from types import SimpleNamespace
        from unittest import mock
        from falconsdr import sdr_backend
        sent: list[float] = []

        class FakeDevice:
            def __init__(self, _args):
                pass

            def setGain(self, _d, _c, value):
                sent.append(value)

            def readStream(self, *_a, **_k):
                return SimpleNamespace(ret=-1)

            def __getattr__(self, name):
                return lambda *a, **k: SimpleNamespace(minimum=lambda: 0.0, maximum=lambda: 49.6)

        with mock.patch.object(sdr_backend, "HAVE_SOAPY", True), \
                mock.patch.object(sdr_backend, "SoapySDR", SimpleNamespace(Device=FakeDevice), create=True), \
                mock.patch.object(sdr_backend, "SOAPY_SDR_RX", 0, create=True), \
                mock.patch.object(sdr_backend, "SOAPY_SDR_CF32", "CF32", create=True), \
                mock.patch.object(sdr_backend, "SdrIoDiagLogger", lambda: None), \
                mock.patch.object(sdr_backend.SoapyBackend, "_wait_for_reopen_cooldown", staticmethod(lambda: None)):
            b = sdr_backend.SoapyBackend("rtlsdr", "", 2_400_000, "manual", 30.4)
            for requested in (31.0, 31.4, 0.2, 60.0):
                b.set_gain("manual", requested)
            self.assertEqual(sent, [29.7, 29.7, 32.8, 0.0, 49.6])
            sent.clear()
            other = sdr_backend.SoapyBackend("hackrf", "", 2_400_000, "manual", 30.4)
            self.assertEqual(sent, [30.4])  # no table for other hardware: passed on as is

    def test_stream_args_keep_small_transfers_and_about_220_ms_of_slack(self) -> None:
        from falconsdr.sdr_backend import _soapy_stream_args
        self.assertEqual(_soapy_stream_args(2_400_000), {"bufflen": "16384", "buffers": "64"})
        low = _soapy_stream_args(250_000)
        self.assertEqual(int(low["bufflen"]) % 512, 0)
        self.assertGreaterEqual(int(low["bufflen"]), 4096)
        self.assertGreaterEqual(int(low["buffers"]), 15)

    def test_a_retune_drops_what_the_driver_queued_and_two_transfers_more(self) -> None:
        from types import SimpleNamespace
        from unittest import mock
        from falconsdr import sdr_backend
        state = {"queued": 5, "blocking_samples": 0, "calls": 0}

        class FakeDevice:
            def __init__(self, _args):
                pass

            def readStream(self, _stream, bufs, n, timeoutUs=0):
                state["calls"] += 1
                if timeoutUs == 0:  # a poll: data if some is queued, else a timeout
                    if state["queued"] > 0:
                        state["queued"] -= 1
                        return SimpleNamespace(ret=n)
                    return SimpleNamespace(ret=-1)
                state["blocking_samples"] += n  # a real-time read: fresh data
                return SimpleNamespace(ret=n)

            def getStreamMTU(self, _stream):
                return 8192

            def __getattr__(self, name):
                return lambda *a, **k: SimpleNamespace(minimum=lambda: 0.0, maximum=lambda: 49.6)

        with mock.patch.object(sdr_backend, "HAVE_SOAPY", True), \
                mock.patch.object(sdr_backend, "SoapySDR", SimpleNamespace(Device=FakeDevice), create=True), \
                mock.patch.object(sdr_backend, "SOAPY_SDR_RX", 0, create=True), \
                mock.patch.object(sdr_backend, "SOAPY_SDR_CF32", "CF32", create=True), \
                mock.patch.object(sdr_backend, "SdrIoDiagLogger", lambda: None), \
                mock.patch.object(sdr_backend.SoapyBackend, "_wait_for_reopen_cooldown", staticmethod(lambda: None)):
            b = sdr_backend.SoapyBackend("rtlsdr", "", 2_400_000, "manual", 30.0)
            b.set_frequency(121_500_000)
        self.assertEqual(state["queued"], 0)                  # the backlog is gone
        self.assertEqual(state["blocking_samples"], 16384)    # and two transfers (2 x MTU) of what was in flight


class NativeSdrTest(unittest.TestCase):
    """HackRF/Airspy through a stand-in for the vendor library - what the code does with the API, not
    what a real board does (nobody has run it on one yet: `main.py --probe-sdr` is for that)."""

    def test_stream_drops_what_was_queued_before_a_retune_and_one_transfer_more(self) -> None:
        from falconsdr.sdr_native import CallbackStream
        st = CallbackStream(bytes_per_sample=2, sample_rate=1_000_000)     # a 1000-sample chunk lasts 1 ms
        chunk = bytes(2000)
        st.push(chunk, now=10.000)
        self.assertEqual(st.received_samples, 1000)
        st.begin_retune(at=10.002)                                          # also forgets what was queued; settled at 10.005
        st.push(chunk, now=10.003)    # made before the retune landed
        st.push(chunk, now=10.006)    # made 10.005-10.006: after it, but the margin chunk (the callback may be late)
        st.push(chunk, now=10.008)    # made 10.007-10.008: clean even if the callback ran 1 ms late
        self.assertEqual(st.stale_samples, 2000)
        self.assertEqual(st.received_samples, 2000)
        self.assertEqual(len(st.read(1000)), 2000)

    def test_stream_hands_out_exact_sizes_across_chunks_and_raises_when_starved(self) -> None:
        from falconsdr.sdr_native import CallbackStream
        st = CallbackStream(bytes_per_sample=2, sample_rate=1_000_000, timeout_s=0.05)
        st.push(bytes(range(200)), now=1.0)
        st.push(bytes(range(200, 256)) + bytes(144), now=1.1)
        first, second = st.read(60), st.read(40)
        self.assertEqual(first.tobytes() + second.tobytes(), (bytes(range(256)) + bytes(144))[:200])
        with self.assertRaises(RuntimeError):
            st.read(1000)                                                   # 100 samples are left of 1000
        st.fail("boom")
        with self.assertRaisesRegex(RuntimeError, "boom"):
            st.read(1)

    def test_stream_counts_an_overflow_as_a_loss(self) -> None:
        from falconsdr.sdr_native import CallbackStream
        st = CallbackStream(bytes_per_sample=2, sample_rate=1000, max_buffer_s=1.0)     # holds 1 s = 2000 bytes
        for i in range(5):
            st.push(bytes(1000), now=10.0 + i)
        lost, received = st.stats()
        self.assertEqual((lost, received), (1.5, 2.5))              # 5 chunks of 0.5 s, room for 2

    def test_hackrf_gain_uses_the_real_steps_and_adds_up(self) -> None:
        from falconsdr.sdr_native import hackrf_gain_split
        for gain in range(0, 117):
            lna, vga, amp = hackrf_gain_split(gain)
            self.assertEqual(lna % 8, 0)
            self.assertEqual(vga % 2, 0)
            self.assertTrue(0 <= lna <= 40 and 0 <= vga <= 62)
            self.assertLessEqual(abs(lna + vga + (14 if amp else 0) - gain), 1, gain)
            self.assertEqual(amp, gain > 102)
        self.assertEqual(hackrf_gain_split(-5), (0, 0, False))
        self.assertEqual(hackrf_gain_split(500), (40, 62, True))

    def _fake_hackrf(self):
        import ctypes
        calls: list[tuple] = []

        class Lib:
            cb = None

            def __getattr__(self, name):
                def call(*args):
                    calls.append((name, *[getattr(a, "value", a) for a in args[1:]]))
                    if name in ("hackrf_open", "hackrf_open_by_serial"):
                        args[-1]._obj.value = 1234
                    if name == "hackrf_start_rx":
                        Lib.cb = args[1]
                    return 0
                return call
        return Lib(), calls, ctypes

    def test_hackrf_backend_opens_with_the_antenna_off_streams_and_closes_it_off_again(self) -> None:
        from unittest import mock
        import numpy as np
        from falconsdr import sdr_native
        lib, calls, ctypes = self._fake_hackrf()
        with mock.patch.object(sdr_native, "hackrf_library", lambda: lib), \
                mock.patch.object(sdr_native.SoapyBackend, "_wait_for_reopen_cooldown", staticmethod(lambda: None)), \
                mock.patch.object(sdr_native.SoapyBackend, "_record_close_time", staticmethod(lambda: None)):
            b = sdr_native.HackRfBackend("serial=0abc", 2_400_000, "manual", 30.0)
            names = [c[0] for c in calls]
            self.assertEqual(names[0], "hackrf_open_by_serial")
            self.assertEqual(calls[names.index("hackrf_set_antenna_enable")][1], 0)   # never powered unless asked for
            self.assertIn(("hackrf_set_lna_gain", 8), calls)
            self.assertIn(("hackrf_set_vga_gain", 22), calls)
            raw = bytes([127, 0, 128, 64]) * 10_000                                # +127, 0, -128, +64
            tr = sdr_native._HackrfTransfer(buffer_length=len(raw), valid_length=len(raw))
            buf = (ctypes.c_uint8 * len(raw)).from_buffer_copy(raw)
            tr.buffer = ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint8))
            self.assertEqual(sdr_native.HackRfBackend._on_data(b, ctypes.pointer(tr)), 0)
            iq = b.read(20_000)
            self.assertEqual(iq.dtype, np.complex64)
            self.assertAlmostEqual(float(iq[0].real), 127 / 128)
            self.assertAlmostEqual(float(iq[1].real), -1.0)
            b.close()
            self.assertEqual(calls[-1][0], "hackrf_close")
            self.assertIn(("hackrf_set_antenna_enable", 0), calls[-4:])
            with self.assertRaisesRegex(RuntimeError, "2 to 20"):
                sdr_native.HackRfBackend("", 1_000_000, "manual", 30.0)

    def test_airspy_backend_snaps_to_a_rate_the_board_has_and_passes_float_iq_through(self) -> None:
        from unittest import mock
        import numpy as np
        from falconsdr import sdr_native
        calls: list[tuple] = []

        class Lib:
            def __getattr__(self, name):
                def call(*args):
                    calls.append((name, *[getattr(a, "value", a) for a in args[1:]]))
                    if name in ("airspy_open", "airspy_open_sn"):
                        args[0]._obj.value = 99
                    if name == "airspy_get_samplerates" and args[2] == 0:
                        args[1]._obj.value = 2
                    if name == "airspy_get_samplerates" and args[2] == 2:
                        args[1][0], args[1][1] = 10_000_000, 2_500_000
                    return 0
                return call
        with mock.patch.object(sdr_native, "airspy_library", lambda: Lib()), \
                mock.patch.object(sdr_native.SoapyBackend, "_wait_for_reopen_cooldown", staticmethod(lambda: None)), \
                mock.patch.object(sdr_native.SoapyBackend, "_record_close_time", staticmethod(lambda: None)):
            odd = sdr_native.AirspyBackend("", 2_400_000, "manual", 12.0)             # an RTL-SDR's width: the nearest one the board has
            self.assertEqual(odd.sample_rate, 2_500_000)
            self.assertEqual(odd._stream.sample_rate, 2_500_000)                       # the stream counts in the real rate
            self.assertIn(("airspy_set_samplerate", 2_500_000), calls)
            odd.close()
            calls.clear()
            b = sdr_native.AirspyBackend("", 2_500_000, "manual", 30.0)
            self.assertIn(("airspy_set_sensitivity_gain", 21), calls)               # clamped to the table's end
            samples = np.array([0.5 + 0.25j, -1 + 0j], dtype=np.complex64)
            b._stream.push(samples.tobytes() * 5, now=time.monotonic())
            got = b.read(10)
            self.assertEqual(got.dtype, np.complex64)
            self.assertEqual(complex(got[0]), 0.5 + 0.25j)
            b.close()

    def test_every_way_to_open_a_receiver_is_grouped_and_rtl_defaults_to_librtlsdr(self) -> None:
        from falconsdr.controller import Controller
        native = Controller._device_entry("rtlsdr_native", {"serial": "00000001"}, "RTL-SDR (librtlsdr) SN 00000001")
        soapy = Controller._device_entry("rtlsdr", {"serial": "00000001", "label": "Generic RTL2832U OEM :: 00000001"}, "Generic RTL2832U OEM :: 00000001")
        self.assertEqual(native["group"], soapy["group"])
        self.assertEqual((native["method"], soapy["method"]), ("librtlsdr", "soapy"))
        hack = Controller._device_entry("hackrf_native", {"serial": "0000000000000000a1b2c3d4e5f60718"}, "HackRF One (libhackrf) SN e5f60718")
        hack_soapy = Controller._device_entry("hackrf", {"serial": "0000000000000000A1B2C3D4E5F60718"}, "HackRF One #0 0000000000000000a1b2c3d4e5f60718")
        self.assertEqual(hack["group"], hack_soapy["group"])
        self.assertNotEqual(hack["group"], native["group"])
        self.assertEqual(Controller._device_entry("airspy", {}, "Airspy")["default_rate_hz"], 2_500_000)

    def test_a_closed_soapy_backend_lets_go_of_the_device(self) -> None:
        from types import SimpleNamespace
        from unittest import mock
        from falconsdr import sdr_backend
        released: list[object] = []

        class FakeDevice:
            def __init__(self, _args):
                pass

            def close(self):
                released.append(self)

            def readStream(self, *_a, **_k):
                return SimpleNamespace(ret=-1)

            def __getattr__(self, name):
                return lambda *a, **k: SimpleNamespace(minimum=lambda: 0.0, maximum=lambda: 49.6)

        with mock.patch.object(sdr_backend, "HAVE_SOAPY", True), \
                mock.patch.object(sdr_backend, "SoapySDR", SimpleNamespace(Device=FakeDevice), create=True), \
                mock.patch.object(sdr_backend, "SOAPY_SDR_RX", 0, create=True), \
                mock.patch.object(sdr_backend, "SOAPY_SDR_CF32", "CF32", create=True), \
                mock.patch.object(sdr_backend, "SdrIoDiagLogger", lambda: None), \
                mock.patch.object(sdr_backend.SoapyBackend, "_wait_for_reopen_cooldown", staticmethod(lambda: None)), \
                mock.patch.object(sdr_backend.SoapyBackend, "_record_close_time", staticmethod(lambda: None)):
            b = sdr_backend.SoapyBackend("rtlsdr", "", 2_400_000, "manual", 30.0)
            b.close()
        self.assertEqual(released, [b.device])

    def test_a_saved_choice_replaces_its_twin_in_the_list_instead_of_doubling_it(self) -> None:
        from unittest import mock
        from falconsdr import controller as ctl
        from falconsdr.config import AppConfig
        listed = [{"driver": "rtlsdr_native", "serial": "00000001", "label": "RTL-SDR (librtlsdr) SN 00000001"},
                  {"driver": "rtlsdr", "serial": "00000001", "label": "Generic RTL2832U OEM :: 00000001"}]
        cfg = AppConfig()
        cfg.device.driver, cfg.device.device_args = "rtlsdr", "driver=rtlsdr,serial=00000001,label=Generic RTL2832U OEM :: 00000001,tuner=R828D"
        fake = type("C", (), {"config": cfg, "_device_entry": staticmethod(ctl.Controller._device_entry)})()
        with mock.patch.object(ctl, "enumerate_devices", lambda: listed):
            out = ctl.Controller.devices(fake)
        soapy = [e for e in out if e["driver"] == "rtlsdr"]
        self.assertEqual(len(soapy), 1)
        self.assertEqual(soapy[0]["args"], cfg.device.device_args)

    def test_a_hackrf_shows_up_in_the_list_whatever_is_installed_and_defaults_to_the_way_that_works(self) -> None:
        from unittest import mock
        from falconsdr import controller as ctl
        from falconsdr.config import AppConfig
        serial = "0000000000000000a1b2c3d4e5f60718"
        soapy_hackrf = {"driver": "hackrf", "serial": serial, "label": "HackRF One #0 " + serial}
        native_hackrf = {"driver": "hackrf_native", "serial": serial, "label": "HackRF One (libhackrf) SN e5f60718"}
        fake = type("C", (), {"config": AppConfig(), "_device_entry": staticmethod(ctl.Controller._device_entry)})()

        def listing(devices, usb):
            with mock.patch.object(ctl, "enumerate_devices", lambda: devices), \
                    mock.patch.object(ctl.sdr_native, "usb_receivers_seen", lambda: usb):
                return [e for e in ctl.Controller.devices(fake) if e.get("family") == "hackrf"]

        both = listing([soapy_hackrf, native_hackrf], ["hackrf"])           # SoapySDR with its module, libhackrf too
        self.assertEqual([e["method"] for e in both], ["soapy", "libhackrf"])   # one receiver, two ways, SoapySDR first
        self.assertEqual(len({e["group"] for e in both}), 1)
        only_native = listing([native_hackrf], ["hackrf"])                  # no SoapySDR: libhackrf is the only - so the default
        self.assertEqual([e["method"] for e in only_native], ["libhackrf"])
        only_soapy = listing([soapy_hackrf], ["hackrf"])
        self.assertEqual([e["method"] for e in only_soapy], ["soapy"])
        nothing = listing([], ["hackrf"])                                   # plugged in, nothing can open it
        self.assertEqual(len(nothing), 1)
        self.assertTrue(nothing[0]["missing"])
        self.assertEqual(nothing[0]["driver"], "hackrf_native")
        self.assertEqual(listing([], []), [])                               # not plugged in: nothing to show

    def test_native_libraries_are_asked_in_a_child_process_that_may_die(self) -> None:
        import subprocess
        from types import SimpleNamespace
        from unittest import mock
        from falconsdr import sdr_native
        good = json.dumps({"hackrf": True, "airspy": False, "devices": [{"driver": "hackrf_native", "serial": "ab"}]})
        cases = [
            (SimpleNamespace(stdout="library noise\n" + good + "\n"), True),            # the answer is the last JSON line
            (SimpleNamespace(stdout=""), False),                                          # killed by a segfault: nothing printed
            (SimpleNamespace(stdout="not json\n{broken"), False),
            (subprocess.TimeoutExpired("x", 15), False),
            (FileNotFoundError("no interpreter"), False),
        ]
        for outcome, ok in cases:
            sdr_native._status = None
            run = mock.Mock(side_effect=outcome) if isinstance(outcome, Exception) else mock.Mock(return_value=outcome)
            with mock.patch.object(sdr_native.subprocess, "run", run):
                status = sdr_native.native_status()
                again = sdr_native.native_status()                                        # cached: no second child
            self.assertEqual(run.call_count, 1)
            self.assertIs(status, again)
            self.assertEqual(status["hackrf"], ok)
            self.assertEqual(len(status["devices"]), 1 if ok else 0)
            self.assertIn("--list-native-sdr", run.call_args[0][0])
        sdr_native._status = None

    def test_open_real_backend_picks_the_way(self) -> None:
        from unittest import mock
        from falconsdr import sdr_backend as sb, sdr_native
        made: list[str] = []

        def fake(name):
            def make(*_a, **_k):
                made.append(name)
                return name
            return make
        args = ("", "", 2_400_000, "manual", 30.0)
        patches = [mock.patch.object(sb, "RtlSdrBackend", fake("rtl")), mock.patch.object(sb, "SoapyBackend", fake("soapy")),
                   mock.patch.object(sdr_native, "HackRfBackend", fake("hackrf")), mock.patch.object(sdr_native, "AirspyBackend", fake("airspy"))]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        for driver, soapy, native_rtl, expect in [
            ("auto", True, True, "rtl"), ("auto", True, False, "soapy"), ("auto", False, True, "rtl"),
            ("rtlsdr", True, True, "soapy"), ("rtlsdr", False, True, "rtl"), ("rtlsdr_native", True, True, "rtl"),
            ("hackrf", True, True, "soapy"), ("hackrf", False, True, "hackrf"), ("hackrf_native", True, True, "hackrf"),
            ("airspy", False, True, "airspy"), ("airspy_native", True, True, "airspy"),
        ]:
            made.clear()
            with mock.patch.object(sb, "HAVE_SOAPY", soapy), mock.patch.object(sb, "HAVE_RTLSDR_NATIVE", native_rtl):
                sb.open_real_backend(driver, *args[1:])
            self.assertEqual(made, [expect], (driver, soapy, native_rtl))
        # "auto": librtlsdr first, SoapySDR when it will not open
        made.clear()

        def boom(*_a, **_k):
            raise RuntimeError("busy")
        with mock.patch.object(sb, "HAVE_SOAPY", True), mock.patch.object(sb, "HAVE_RTLSDR_NATIVE", True), \
                mock.patch.object(sb, "RtlSdrBackend", boom):
            sb.open_real_backend("auto", *args[1:])
        self.assertEqual(made, ["soapy"])


class CacheSavingTest(unittest.TestCase):
    """The library's caches are rewritten only when they changed - the quality cache at most once a minute."""

    def test_unchanged_caches_are_not_rewritten_and_the_derived_one_waits(self) -> None:
        import shutil
        import tempfile
        from unittest import mock
        from falconsdr.playback import index
        from falconsdr.playback.quality_cache import QualityCache, QualityMetrics
        from falconsdr.playback.transcription_cache import TranscriptionCache
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        quality, transcripts = QualityCache(tmp / "q.json"), TranscriptionCache(tmp / "t.json")
        writes = []
        from falconsdr.playback import quality_cache, transcription_cache
        for module in (quality_cache, transcription_cache):
            self.enterContext(mock.patch.object(module, "atomic_write_json_map", lambda path, *a, w=writes, **k: w.append(Path(path).name)))
        self.assertFalse(quality.changed)
        quality.save(); transcripts.save()
        self.assertEqual(writes, [])                                             # nothing changed: nothing written
        quality.put("a|1|1", QualityMetrics(0.1, 0.5, 20.0, 0.0, 80.0, 3.0, True))
        quality.save(); quality.save()
        self.assertEqual(writes, ["q.json"])                                     # once, not twice
        quality.remove("gone")                                                    # removing what is not there changes nothing
        self.assertFalse(quality.changed)
        quality.remove("a|1|1")
        self.assertTrue(quality.changed)

        lib = object.__new__(index.Library)                                       # only the saving logic
        lib._lock = threading.Lock()
        lib._dirty = True
        lib._mirrored = set()
        lib.quality, lib.transcripts = quality, transcripts
        lib.favorites = mock.Mock(changed=False)
        lib.notes = mock.Mock(changed=False)
        lib._quality_saved_at = time.monotonic()                                  # saved a moment ago
        writes.clear()
        with mock.patch.object(index, "atomic_write_text", lambda *a, **k: None):
            lib.save()
            self.assertEqual(writes, [])                                         # quality is due only after a minute...
            self.assertTrue(lib._dirty)                                          # ...and stays pending
            lib._quality_saved_at = time.monotonic() - index._DERIVED_SAVE_INTERVAL_S - 1
            lib.save()
            self.assertEqual(writes, ["q.json"])
            self.assertFalse(lib._dirty)
            quality.put("b|1|1", QualityMetrics(0.1, 0.5, 20.0, 0.0, 80.0, 3.0, True))
            lib._dirty = True
            lib._quality_saved_at = time.monotonic()
            writes.clear()
            lib.save(force=True)                                                 # shutdown writes it at once
            self.assertEqual(writes, ["q.json"])


class MixedReceiversPlanTest(unittest.TestCase):
    """Receivers of different capture widths share one scan plan (antenna_range.py)."""

    def _plan(self):
        from falconsdr.channelizer import plan_windows
        freqs = list(range(118_000_000, 137_000_000, 8_333))
        return freqs, plan_windows(freqs, 2_400_000, 8_333)

    def _shares(self, rates):
        from falconsdr.antenna_range import OPEN_END_HZ, split_by_range, widen_windows
        freqs, plan = self._plan()
        ranges = [(0, OPEN_END_HZ)] * len(rates)
        bw = {f: 8_333.0 for f in freqs}
        shares = []
        for index, rate in enumerate(rates):
            windows, _ = split_by_range(list(plan), [], index, ranges, weights=rates)
            shares.append(widen_windows(windows, rate, bw, 8_333.0))
        return freqs, shares

    def test_every_frequency_goes_to_exactly_one_receiver_and_windows_fit_each_width(self) -> None:
        from falconsdr.channelizer import USABLE_FRACTION
        rates = [2_400_000.0, 10_000_000.0, 2_400_000.0]
        freqs, shares = self._shares(rates)
        owned = [sorted(f for w in share for f in w.freqs) for share in shares]
        self.assertEqual(sorted(f for o in owned for f in o), freqs)             # nothing lost, nothing twice
        for rate, share in zip(rates, shares):
            for w in share:
                self.assertLessEqual(max(w.freqs) - min(w.freqs) + 8_333, rate * USABLE_FRACTION + 1)
        # in proportion to the width (~16 % / 68 % / 16 %), and the wide one needs far fewer retunes per frequency
        total = len(freqs)
        self.assertAlmostEqual(len(owned[1]) / total, 10 / 14.8, delta=0.05)
        self.assertAlmostEqual(len(owned[0]) / total, 2.4 / 14.8, delta=0.05)
        self.assertLess(len(shares[1]) / len(owned[1]), len(shares[0]) / len(owned[0]) / 3)

    def test_equal_widths_split_exactly_like_before(self) -> None:
        from falconsdr.antenna_range import OPEN_END_HZ, split_by_range
        _freqs, plan = self._plan()
        ranges = [(0, 140_000_000), (0, OPEN_END_HZ), (120_000_000, OPEN_END_HZ)]
        old: dict[int, list[int]] = {}
        turn: dict[tuple, int] = {}
        for window in sorted(plan, key=lambda w: w.center_hz):                    # the plain alternation this replaced
            groups: dict[tuple, list[int]] = {}
            for freq in window.freqs:
                who = tuple(k for k, (low, high) in enumerate(ranges) if low <= freq <= high)
                groups.setdefault(who, []).append(freq)
            for who, fs in groups.items():
                n = turn.get(who, 0)
                turn[who] = n + 1
                old.setdefault(who[n % len(who)], []).extend(fs)
        for index in range(3):
            new, _ = split_by_range(list(plan), [], index, ranges)
            self.assertEqual(sorted(f for w in new for f in w.freqs), sorted(old.get(index, [])))

    def test_windows_of_other_bands_are_not_joined(self) -> None:
        from falconsdr.antenna_range import widen_windows
        from falconsdr.channelizer import ScanWindow
        a, b = object(), object()
        windows = [ScanWindow(100_000_000, [99_900_000, 100_000_000], band=a), ScanWindow(100_300_000, [100_300_000], band=b),
                   ScanWindow(100_600_000, [100_600_000], band=a)]
        out = widen_windows(windows, 10_000_000, {}, 25_000.0)
        self.assertEqual([w.band for w in out], [a, b, a])                        # neighbours of another band stay apart
        same = widen_windows([windows[0], ScanWindow(100_300_000, [100_300_000], band=a)], 10_000_000, {}, 25_000.0)
        self.assertEqual(len(same), 1)
        self.assertEqual(same[0].freqs, [99_900_000, 100_000_000, 100_300_000])

    def test_device_rates_follow_the_engine_order_and_default_to_the_main_width(self) -> None:
        from falconsdr.antenna_range import device_rates
        cfg = AppConfig()
        cfg.device.sample_rate_hz = 2_400_000
        cfg.device.extra_devices = [{"driver": "hackrf", "sample_rate_hz": 10_000_000}, {"driver": "rtlsdr"}, {"nodriver": 1}]
        self.assertEqual(device_rates(cfg), [2_400_000.0, 10_000_000.0, 2_400_000.0])

    def test_the_engine_adopts_the_rate_the_receiver_really_has_and_tells_the_others(self) -> None:
        from falconsdr.scanner_engine import ScannerEngine, SharedFrequencies
        cfg = AppConfig()
        cfg.device.sample_rate_hz = 2_400_000
        cfg.device.extra_devices = [{"driver": "airspy"}]
        shared = SharedFrequencies()
        main = ScannerEngine(cfg, [], [], share=(0, 2), shared=shared)
        other = ScannerEngine(cfg, [], [], device=cfg.device.extra_devices[0], share=(1, 2), shared=shared)
        self.assertEqual((main.sample_rate_hz, other.sample_rate_hz), (2_400_000, 2_400_000))
        self.assertTrue(shared.set_rate(1, 2_500_000))                            # the Airspy opened at its own 2.5 MHz
        self.assertEqual(main._engine_rates(), [2_400_000, 2_500_000])           # main now plans with both
        other._actual_rate = 2_500_000
        self.assertEqual(other.sample_rate_hz, 2_500_000)
        self.assertEqual(main.sample_rate_hz, 2_400_000)                          # and keeps its own width
        self.assertFalse(shared.set_rate(1, 2_500_000))

    def test_edge_roll_off_is_learned_per_kind_of_receiver(self) -> None:
        from types import SimpleNamespace
        from falconsdr.scanner_engine import ScannerEngine
        engine = ScannerEngine(AppConfig(), [], [])
        self.assertEqual(engine._calibration_key("sw_auto"), "sw_auto")            # nothing open yet: the old key
        engine._backend = SimpleNamespace(label="rtlsdr_native")
        self.assertEqual(engine._calibration_key("sw_auto"), "sw_auto")            # librtlsdr keeps its history
        engine._backend = SimpleNamespace(label="soapysdr")
        self.assertEqual(engine._calibration_key("sw_auto"), "sw_auto@soapysdr@2.4")
        engine._backend, engine._actual_rate = SimpleNamespace(label="hackrf_native"), 10_000_000
        self.assertEqual(engine._calibration_key("sw_auto"), "sw_auto@hackrf_native@10")

    def test_a_wav_being_transcoded_stays_open_for_the_library(self) -> None:
        from unittest import mock
        from falconsdr import scanner_engine as se
        cfg = AppConfig()
        cfg.recording.output_format = "mp3"
        engine = se.ScannerEngine(cfg, [], [])
        wav = Path("/rec/2026-11-25/a.wav")
        seen: list = []
        with mock.patch.object(se, "transcode_to_mp3", side_effect=lambda p: (seen.append(engine.open_recording_paths()), None)[1]), \
                mock.patch.object(engine, "_slot_pool", mock.Mock(submit=lambda f: f())):
            engine._finish_recording(wav)
        self.assertIn(wav, seen[0])                               # mid-transcode: a rescan must not list it
        self.assertNotIn(wav, engine.open_recording_paths())      # done: the mp3 (or the kept wav) is listed


class MultiDongleTest(unittest.TestCase):
    def test_scan_plan_is_split_without_overlap_and_lanes_keep_their_weight(self) -> None:
        from falconsdr.channelizer import plan_windows
        from falconsdr.scanner_engine import _Lane, _partition_windows
        freqs = list(range(118_000_000, 137_000_000, 25_000))
        default = plan_windows(freqs[:500], 2_400_000, 25_000)
        lane = _Lane(weight=2.0, windows=plan_windows(freqs[600:], 2_400_000, 25_000), is_range=True)
        everything = {w.center_hz for w in default} | {w.center_hz for w in lane.windows}
        shares = [_partition_windows(default, [lane], k, 3) for k in range(3)]
        seen = [{w.center_hz for w in d} | {w.center_hz for ln in lanes for w in ln.windows} for d, lanes in shares]
        self.assertEqual(set().union(*seen), everything)  # nothing left unscanned
        self.assertEqual(sum(len(s) for s in seen), len(everything))  # no window scanned twice
        self.assertLessEqual(max(map(len, seen)) - min(map(len, seen)), 1)  # even split
        for _d, lanes in shares:
            self.assertTrue(all(ln.weight == 2.0 and ln.is_range for ln in lanes))
        self.assertEqual(_partition_windows(default[:1], [], 1, 2), ([], []))  # more dongles than windows: idle

    def test_one_transmission_is_claimed_by_one_dongle(self) -> None:
        from falconsdr.scanner_engine import SharedFrequencies
        shared, a, b = SharedFrequencies(), object(), object()
        self.assertTrue(shared.claim(121_500_000, a))
        self.assertFalse(shared.claim(121_500_000, b))
        self.assertTrue(shared.taken_by_other(121_500_000, b))
        self.assertFalse(shared.taken_by_other(121_500_000, a))
        shared.release(121_500_000, b)  # not b's - stays a's
        self.assertTrue(shared.taken_by_other(121_500_000, b))
        shared.release_all(a)
        self.assertTrue(shared.claim(121_500_000, b))

    def test_live_status_merges_dongles_and_audio_follows_the_one_heard(self) -> None:
        from falconsdr.controller import Controller
        ctl = Controller(AppConfig())
        heard = []
        ctl._audio_subscribers = [type("Q", (), {"put_nowait": lambda self, pcm: heard.append(pcm)})()]
        idle = ctl._idle_live()
        ctl._lives = [{**idle, "state": "SCANNING", "frequencies": [[118_000_000, "window"]]},
                      {**idle, "state": "SIGNAL_DETECTED", "frequencies": [[124_000_000, "Tower"]], "recording": True}]
        ctl._engines = [object(), object()]
        ctl._audible = 1
        ctl._on_live_audio(0, [0.1])  # dongle 2 is mid-transmission - dongle 1 can't take the speaker
        self.assertEqual(len(heard), 0)
        ctl._on_live_audio(1, [0.1])
        self.assertEqual(len(heard), 1)
        with ctl._lock:
            live = ctl._merged_live_locked()
        self.assertEqual(live["state"], "SIGNAL_DETECTED")
        self.assertEqual(live["frequencies"][0][0], 124_000_000)
        self.assertTrue(live["recording"])
        self.assertEqual(len(live["dongles"]), 2)
        ctl._lives[1]["state"] = "SCANNING"  # its transmission ended - the next dongle that hears something takes over
        ctl._on_live_audio(0, [0.1])
        self.assertEqual(ctl._audible, 0)
        ctl._engines = []


class AntennaRangeTest(unittest.TestCase):
    def _plan(self, spans):
        from falconsdr.channelizer import plan_windows
        return [w for lo, hi in spans for w in plan_windows(list(range(lo, hi, 25_000)), 2_400_000, 25_000)]

    def test_no_limit_by_default_and_ends_are_normalised(self) -> None:
        from falconsdr.antenna_range import OPEN_END_HZ, device_range_hz, device_ranges, is_limited
        cfg = AppConfig()
        self.assertEqual(device_ranges(cfg), [(0, OPEN_END_HZ)])
        self.assertFalse(is_limited(device_ranges(cfg)))
        self.assertEqual(device_range_hz({"range_start_hz": 146_000_000, "range_stop_hz": 144_000_000}), (144_000_000, 146_000_000))
        self.assertEqual(device_range_hz({"range_start_hz": 430_000_000}), (430_000_000, OPEN_END_HZ))
        cfg.device.extra_devices = [{"driver": "rtlsdr", "range_stop_hz": 146_000_000}, {"device_args": "no driver"}]
        self.assertEqual(len(device_ranges(cfg)), 2)  # same filter as Controller._devices()

    def test_each_dongle_scans_only_its_range_and_every_frequency_once(self) -> None:
        from falconsdr.antenna_range import split_by_range
        m2, cm70 = (144_000_000, 146_000_000), (430_000_000, 440_000_000)
        plan = self._plan([(144_000_000, 146_000_000), (430_000_000, 440_000_000), (118_000_000, 120_000_000)])
        ranges = [m2, cm70]
        shares = [split_by_range(list(plan), [], k, ranges)[0] for k in range(2)]
        freqs = [sorted(f for w in share for f in w.freqs) for share in shares]
        self.assertTrue(freqs[0] and all(m2[0] <= f <= m2[1] for f in freqs[0]))
        self.assertTrue(freqs[1] and all(cm70[0] <= f <= cm70[1] for f in freqs[1]))
        wanted = {f for w in plan for f in w.freqs if m2[0] <= f <= m2[1] or cm70[0] <= f <= cm70[1]}
        self.assertEqual(set(freqs[0]) | set(freqs[1]), wanted)  # 118-120 MHz is in nobody's range: dropped
        for share in shares:  # a window trimmed to the range is re-centred on what is left
            for w in share:
                self.assertTrue(min(w.freqs) <= w.center_hz <= max(w.freqs))

    def test_overlapping_ranges_take_turns_and_unlimited_dongle_gets_the_rest(self) -> None:
        from falconsdr.antenna_range import OPEN_END_HZ, split_by_range
        plan = self._plan([(144_000_000, 150_000_000), (430_000_000, 432_000_000)])
        ranges = [(144_000_000, 150_000_000), (0, OPEN_END_HZ)]
        a = split_by_range(list(plan), [], 0, ranges)[0]
        b = split_by_range(list(plan), [], 1, ranges)[0]
        fa = {f for w in a for f in w.freqs}
        fb = {f for w in b for f in w.freqs}
        self.assertFalse(fa & fb)  # nothing scanned twice
        self.assertEqual(fa | fb, {f for w in plan for f in w.freqs})  # nothing lost
        self.assertTrue(all(f < 150_000_000 for f in fa) and any(f > 430_000_000 for f in fb))
        self.assertTrue(any(f < 150_000_000 for f in fb))  # the unlimited one helps inside the overlap

    def test_lane_keeps_weight_and_empty_lane_disappears(self) -> None:
        from falconsdr.antenna_range import split_by_range
        from falconsdr.scanner_engine import _Lane
        lane = _Lane(weight=3.0, windows=self._plan([(430_000_000, 431_000_000)]), is_range=True)
        _d, mine = split_by_range([], [lane], 1, [(144_000_000, 146_000_000), (430_000_000, 440_000_000)])
        _d, other = split_by_range([], [lane], 0, [(144_000_000, 146_000_000), (430_000_000, 440_000_000)])
        self.assertEqual([(ln.weight, ln.is_range) for ln in mine], [(3.0, True)])
        self.assertEqual(other, [])

    def test_uncovered_is_reported_only_when_every_dongle_is_limited(self) -> None:
        from falconsdr.antenna_range import uncovered
        from falconsdr.config import VfoRangeConfig
        from falconsdr.models import Channel
        cfg = AppConfig()
        cfg.device.range_start_hz, cfg.device.range_stop_hz = 144_000_000, 146_000_000
        airband = VfoRangeConfig(label="Airband", start_hz=118_000_000, stop_hz=136_000_000)
        two_m = VfoRangeConfig(label="2 m", start_hz=144_000_000, stop_hz=148_000_000)
        channels = [Channel(freq_hz=145_500_000, name="in"), Channel(freq_hz=433_000_000, name="out"),
                    Channel(freq_hz=434_000_000, name="off", enabled=False)]
        items = uncovered(cfg, channels, [airband, two_m], True)
        self.assertEqual([i["kind"] for i in items], ["band", "band", "channels"])
        self.assertEqual(items[0]["gaps"], [[118_000_000, 136_000_000]])
        self.assertEqual(items[1]["gaps"], [[146_000_001, 148_000_000]])  # partly covered: only the rest
        self.assertEqual((items[2]["count"], items[2]["examples"]), (1, [433_000_000]))
        self.assertEqual(uncovered(cfg, channels, [], False), [])
        cfg.device.extra_devices = [{"driver": "rtlsdr", "range_start_hz": 430_000_000, "range_stop_hz": 440_000_000}]
        self.assertEqual([i["kind"] for i in uncovered(cfg, channels, [airband], True)], ["band"])  # 70 cm channel now covered
        cfg.device.extra_devices = [{"driver": "rtlsdr"}]  # an unlimited second dongle reaches everything
        self.assertEqual(uncovered(cfg, channels, [airband], True), [])

    def test_controller_puts_the_uncovered_list_in_the_live_status(self) -> None:
        from falconsdr.controller import Controller
        from falconsdr.config import VfoRangeConfig
        cfg = AppConfig()
        cfg.bands = [VfoRangeConfig(start_hz=118_000_000, stop_hz=136_000_000)]
        ctl = Controller(cfg)
        self.assertEqual(ctl.live()["uncovered"], [])
        cfg.device.range_start_hz, cfg.device.range_stop_hz = 430_000_000, 440_000_000
        self.assertTrue(ctl.live()["uncovered"])  # the 118-136 MHz band is outside the 70 cm antenna


class ScheduleTest(unittest.TestCase):
    def test_active_entries_pick_bands_and_survive_a_config_patch(self) -> None:
        import datetime as dt
        from falconsdr import schedule
        from falconsdr.config import ScheduleEntry, VfoRangeConfig
        from falconsdr.controller import merge_patch
        cfg = AppConfig()
        day, night = VfoRangeConfig(label="day", enabled=False), VfoRangeConfig(label="night")
        cfg.bands = [day, night]
        cfg.memory_list_enabled = True
        cfg.schedule.entries = [
            ScheduleEntry(start="08:00", end="16:00", band_ids=[day.id]),
            ScheduleEntry(start="22:00", end="06:00", band_ids=[night.id], memory_list=True),  # crosses midnight
        ]
        at = lambda hh, mm: dt.datetime(2026, 1, 1, hh, mm)
        self.assertEqual(schedule.scan_selection(cfg, at(9, 0)), ([night], True))  # off: the bands' own switches
        cfg.schedule.enabled = True
        self.assertEqual(schedule.scan_selection(cfg, at(9, 0)), ([day], False))
        self.assertEqual(schedule.scan_selection(cfg, at(16, 0)), ([], False))   # end is exclusive, gaps scan nothing
        self.assertEqual(schedule.scan_selection(cfg, at(2, 30)), ([night], True))
        cfg.schedule.entries[0].end = "08:00"                                     # start == end: all day
        self.assertEqual(schedule.scan_selection(cfg, at(23, 0)), ([day, night], True))
        # Weekdays (2026-01-02 is a Friday): a range crossing midnight belongs to its start day.
        cfg.schedule.entries = [ScheduleEntry(start="22:00", end="06:00", days=[4], band_ids=[night.id])]
        fri, sat, sun = (lambda hh, d=d: dt.datetime(2026, 1, d, hh) for d in (2, 3, 4))
        self.assertEqual(schedule.scan_selection(cfg, fri(23))[0], [night])
        self.assertEqual(schedule.scan_selection(cfg, sat(5))[0], [night])   # Friday's night, continued
        self.assertEqual(schedule.scan_selection(cfg, sat(23))[0], [])
        self.assertEqual(schedule.scan_selection(cfg, sun(5))[0], [])
        cfg.schedule.outside = "normal"                                       # between ranges: the usual switches
        self.assertEqual(schedule.scan_selection(cfg, sat(23)), ([night], True))
        merge_patch(cfg, {"schedule": {"entries": [{"start": "07:00", "end": "09:00", "band_ids": [day.id]}]},
                          "bands": [{"id": day.id, "label": "day"}]})
        self.assertEqual(cfg.bands[0].id, day.id)
        self.assertEqual(schedule.scan_selection(cfg, at(8, 0))[0][0].id, day.id)
        # Disabled entries stay saved but are skipped by is_active / scan_selection / assignments.
        cfg.schedule.outside = "off"
        cfg.schedule.entries[0].enabled = False
        self.assertFalse(schedule.is_active(cfg.schedule.entries[0], at(8, 0)))
        self.assertEqual(schedule.scan_selection(cfg, at(8, 0)), ([], False))
        self.assertEqual(schedule.assignments(cfg, 1, now=at(8, 0))[0].bands, [])
        # Legacy backups/configs without `enabled` default to True; explicit `enabled: False` survives backup.parse.
        from falconsdr import backup
        from falconsdr.controller import channel_from_dict
        snap = backup.export(cfg, [], [])
        self.assertFalse(backup.parse(snap, channel_from_dict).config.schedule.entries[0].enabled)
        snap["config"]["schedule"]["entries"][0].pop("enabled", None)
        self.assertTrue(backup.parse(snap, channel_from_dict).config.schedule.entries[0].enabled)


class WorkerMirrorTest(unittest.TestCase):
    def test_reports_only_size_verified_copies(self) -> None:
        from falconsdr.worker import Worker

        class FakeApi:
            base = "http://x"
            mirrored: list[str] = []

            def get(self, _path):
                return [{"id": "d/" + NAME.format(khz=1), "size": 5}, {"id": "d/" + NAME.format(khz=2), "size": 9}]

            def download(self, rel, target):
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"12345")  # the second file arrives short

            def post(self, _path, body, timeout=30):
                self.mirrored += body["ids"]

        root = Path(tempfile.mkdtemp(dir=_HOME))
        w = Worker("http://x", "", local_root=root)
        w.api = FakeApi()
        w._settings = {"mirror": True, "mirror_dir": ""}
        w._mirror()
        self.assertEqual(w.api.mirrored, ["d/" + NAME.format(khz=1)])

    def test_worker_transcribe_end_to_end_updates_library_index(self) -> None:
        from falconsdr.config import TranscriptionConfig
        from falconsdr.playback import transcription_engine
        from falconsdr.playback.models import TranscriptionResult
        from falconsdr.worker import Worker

        root = Path(tempfile.mkdtemp(dir=_HOME))
        rel = "2026-12-31/" + NAME.format(khz=130875)
        _wav(root, rel, size=200)
        cfg = AppConfig()
        cfg.recording.output_dir = str(root)
        cfg.transcription.enabled = True
        lib = Library(cfg, lambda: set(), lambda: {})
        lib.rescan()

        class _Ctl:
            library = lib

        base = _start_server(self, cfg, _Ctl())
        w = Worker(base, "", local_root=root)
        w._settings = {"mirror": True, "mirror_dir": str(root)}
        w._tconfig = TranscriptionConfig(generic_model="large-v3", english_atc_model="")
        res = TranscriptionResult("Warsaw Radar contact", "en", 0.97, "ok", "large-v3", "2027-01-01T17:23:31Z")
        with mock.patch.object(transcription_engine, "transcribe_recording", return_value=res):
            self.assertTrue(w._transcribe_one())
        stored = lib.get(rel).transcript
        self.assertEqual(stored, res)


class WorkerProgressTest(unittest.TestCase):
    def _worker(self):
        from falconsdr.worker import Worker
        return Worker("http://x", "", local_root=Path(tempfile.mkdtemp(dir=_HOME)))

    def test_a_status_change_asks_for_an_immediate_heartbeat_and_is_timed(self) -> None:
        w = self._worker()
        w._hb_wake.clear()
        w._set_status("installing")
        self.assertTrue(w._hb_wake.is_set())
        self.assertEqual((w._info()["status"], w._info()["status_for_s"]), ("installing", 0))

    def test_every_install_line_is_published_and_kept(self) -> None:
        w = self._worker()
        w._hb_wake.clear()
        w._log_line("Downloading ctranslate2 (38 MB)")
        self.assertTrue(w._hb_wake.is_set())
        self.assertEqual(list(w._log)[-1], "Downloading ctranslate2 (38 MB)")

    def test_a_missing_model_is_reported_as_downloading_until_it_is_on_disk(self) -> None:
        from unittest import mock
        from falconsdr import worker as worker_mod
        from falconsdr.config import TranscriptionConfig
        w = self._worker()
        cached = {"large-v3": False}
        with mock.patch.object(worker_mod, "model_cached", lambda m: cached[m]), \
                mock.patch.object(worker_mod, "model_download_bytes", lambda m: 1_500_000_000):
            w._expect_model_download(TranscriptionConfig(generic_model="large-v3", english_atc_model=""))
            info = w._info()
            self.assertEqual((info["status"], info["download"]), ("downloading", {"model": "large-v3", "bytes": 1_500_000_000}))
            w._expect_model_download(TranscriptionConfig(generic_model="large-v3", english_atc_model=""))
            self.assertEqual(sum("downloading the model" in line for line in w._log), 1)  # said once
            cached["large-v3"] = True
            info = w._info()
            self.assertEqual((info["status"], info["download"]), ("idle", None))

    def test_upload_local_skips_existing_and_handles_http_errors(self) -> None:
        root = Path(tempfile.mkdtemp(dir=_HOME))
        r_exist = "2026-01-01/" + NAME.format(khz=118100)
        r_ok = "2026-01-01/" + NAME.format(khz=118200)
        r_fail = "2026-01-01/" + NAME.format(khz=118300)
        for rel in (r_exist, r_ok, r_fail):
            _wav(root, rel, size=50)
        uploaded = []

        class _Api:
            base = "http://x"
            def get(self, _path):
                return [{"id": r_exist, "size": 50}]
            def upload(self, rel, _path):
                if rel == r_fail:
                    raise HTTPError("http://x", 500, "boom", {}, None)
                uploaded.append(rel)

        w = self._worker()
        w.api = _Api()
        w._settings = {"mirror": True, "mirror_dir": str(root)}
        with mock.patch.object(w, "_import_local_metadata", lambda force=False: True):
            w._upload_local()
        self.assertEqual(uploaded, [r_ok])
        self.assertEqual(w._local_only, 1)
        self.assertEqual(w._info()["status"], "idle")

    def test_run_loop_executes_command_transcribes_and_survives_error(self) -> None:
        w = self._worker()
        w._connected = True
        w._installed = True
        w._settings = {"transcribe": True, "mirror": False, "mirror_dir": ""}
        w._commands = ["unknown_cmd"]
        w._last_mirror = time.monotonic()
        calls = []

        def fake_transcribe():
            calls.append(len(calls))
            if len(calls) == 1:
                raise RuntimeError("transient error")
            w.stop()
            return True

        with mock.patch.object(w, "_heartbeat_loop", lambda: None), \
                mock.patch.object(w, "_import_local_metadata", lambda: True), \
                mock.patch.object(w, "_transcribe_one", fake_transcribe), \
                mock.patch.object(w._stop, "wait", lambda _t=None: w._stop.is_set()):
            w.run()
        self.assertEqual(calls, [0, 1])
        self.assertEqual(w._commands, [])
        self.assertTrue(any("transient error" in line for line in w._log))

    def test_a_double_click_queues_a_command_once(self) -> None:
        from falconsdr import controller as controller_mod
        cfg = AppConfig()
        cfg.recording.output_dir = tempfile.mkdtemp(dir=_HOME)
        ctl = controller_mod.Controller(cfg)
        ctl.send_worker_command("pc", "install")
        ctl.send_worker_command("pc", "install")
        ctl.send_worker_command("pc", "restart")
        self.assertEqual(ctl.worker_commands["pc"], ["install", "restart"])

    def test_model_cache_probes(self) -> None:
        from falconsdr.playback import transcription_install as ti
        cache = Path(tempfile.mkdtemp(dir=_HOME))
        old = os.environ.get("HF_HUB_CACHE")
        os.environ["HF_HUB_CACHE"] = str(cache)
        try:
            self.assertFalse(ti.model_cached("large-v3"))
            snap = cache / "models--Systran--faster-whisper-large-v3" / "snapshots" / "abc"
            snap.mkdir(parents=True)
            (cache / "models--Systran--faster-whisper-large-v3" / "blobs").mkdir()
            (cache / "models--Systran--faster-whisper-large-v3" / "blobs" / "x.incomplete").write_bytes(b"0" * 1234)
            self.assertFalse(ti.model_cached("large-v3"))  # still downloading
            self.assertEqual(ti.model_download_bytes("large-v3"), 1234)
            (snap / "model.bin").write_bytes(b"w")
            self.assertTrue(ti.model_cached("large-v3"))
            self.assertTrue(ti.model_cached(str(cache)))  # a folder path
        finally:
            if old is None:
                os.environ.pop("HF_HUB_CACHE", None)
            else:
                os.environ["HF_HUB_CACHE"] = old


class WorkerSafeRelTest(unittest.TestCase):
    def test_paths_that_leave_the_folder_are_refused(self) -> None:
        from falconsdr.worker import safe_rel
        self.assertTrue(safe_rel("2026-01-01/" + NAME.format(khz=131000)))
        self.assertFalse(safe_rel("../../x/" + NAME.format(khz=131000)))
        self.assertFalse(safe_rel("/etc/" + NAME.format(khz=131000)))
        self.assertFalse(safe_rel("2026-01-01/.bashrc"))
        if os.name == "nt":  # a rooted or drive-relative path is not "absolute" there, but still leaves the folder
            self.assertFalse(safe_rel("\\etc\\" + NAME.format(khz=131000)))
            self.assertFalse(safe_rel("C:" + NAME.format(khz=131000)))
            self.assertFalse(safe_rel("C:\\x\\" + NAME.format(khz=131000)))

    def test_mirror_skips_a_hostile_id_but_copies_the_rest(self) -> None:
        from falconsdr.worker import Worker
        good, evil = "d/" + NAME.format(khz=1), "../" + NAME.format(khz=2)

        class FakeApi:
            base = "http://x"
            downloaded: list[str] = []

            def get(self, _path):
                return [{"id": good, "size": 5}, {"id": evil, "size": 5}]

            def download(self, rel, target):
                self.downloaded.append(rel)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"12345")

            def post(self, *_a, **_k):
                pass

        root = Path(tempfile.mkdtemp(dir=_HOME)) / "mirror"
        root.mkdir()
        w = Worker("http://x", "", local_root=root)
        w.api = FakeApi()
        w._settings = {"mirror": True, "mirror_dir": ""}
        w._mirror()
        self.assertEqual(w.api.downloaded, [good])
        self.assertFalse((root.parent / NAME.format(khz=2)).exists())


class HttpTest(unittest.TestCase):
    def _serve(self, mode: str, token: str, config: AppConfig | None = None):
        from falconsdr.web.server import App, _Server, make_handler

        class Ctl:  # only what the tested routes touch
            library = None

            def live(self, since_log=0):
                return {"ok": True}

            def stop(self):
                pass
        httpd = _Server(("127.0.0.1", 0), make_handler(App(config or AppConfig(), Ctl(), token, mode)))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def _status(self, url: str, method="GET", headers=None) -> int:
        try:
            with urlopen(Request(url, method=method, data=b"{}" if method == "POST" else None, headers=headers or {}), timeout=5) as r:
                return r.status
        except HTTPError as e:
            e.close()
            return e.code

    def test_password_is_optional_and_enforced_when_set(self) -> None:
        open_url = self._serve("server", "")
        self.assertEqual(self._status(open_url + "/api/live"), 200)
        locked = self._serve("server", "secret")
        self.assertEqual(self._status(locked + "/api/live"), 401)
        self.assertEqual(self._status(locked + "/api/live", headers={"Authorization": "Bearer nope"}), 401)
        self.assertEqual(self._status(locked + "/api/live", headers={"Authorization": "Bearer secret"}), 200)

    def test_an_unexpected_error_is_answered_with_500(self) -> None:
        from falconsdr.web.server import App, make_handler
        from http.server import ThreadingHTTPServer

        class Ctl:
            library = None

            def live(self, since_log=0):
                raise AttributeError("a bug")
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(App(AppConfig(), Ctl(), "", "server")))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        self.assertEqual(self._status(f"http://127.0.0.1:{httpd.server_address[1]}/api/live"), 500)

    def test_a_selection_downloads_as_one_streamed_zip(self) -> None:
        import io
        import shutil
        import tempfile
        import zipfile
        from falconsdr.web.server import App, make_handler
        from http.server import ThreadingHTTPServer
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "a").mkdir()
        (tmp / "b").mkdir()
        files = {"a/x.mp3": b"A" * 3_000_000, "b/x.mp3": b"B" * 10, "a/y.wav": b""}   # two share a name; one is empty
        for rel, data in files.items():
            (tmp / rel).write_bytes(data)

        class Lib:
            def path_of(self, rel):
                if rel not in files:
                    raise FileNotFoundError(rel)
                return tmp / rel

        class Ctl:
            library = Lib()
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(App(AppConfig(), Ctl(), "", "server")))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        url = f"http://127.0.0.1:{httpd.server_address[1]}"

        def post(ids):
            req = Request(url + "/api/library/zip", data=json.dumps({"ids": ids}).encode(), method="POST",
                          headers={"X-FalconSDR": "1", "Content-Type": "application/json"})
            with urlopen(req, timeout=5) as r:
                return json.loads(r.read())
        job = post(["a/x.mp3", "b/x.mp3", "a/y.wav", "gone.mp3"])        # the vanished one is skipped
        self.assertEqual((job["count"], job["bytes"]), (3, 3_000_010))
        with urlopen(url + "/api/library/zip?token=" + job["token"], timeout=10) as r:
            self.assertEqual(r.headers["Content-Type"], "application/zip")
            self.assertIn("attachment", r.headers["Content-Disposition"])
            data = r.read()
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            self.assertIsNone(z.testzip())
            self.assertEqual(sorted(z.namelist()), ["x-2.mp3", "x.mp3", "y.wav"])
            self.assertEqual(z.read("x.mp3"), b"A" * 3_000_000)
            self.assertEqual(z.read("x-2.mp3"), b"B" * 10)
        self.assertEqual(self._status(url + "/api/library/zip?token=" + job["token"]), 404)   # used once
        self.assertEqual(self._status(url + "/api/library/zip?token=nope"), 404)
        with self.assertRaises(HTTPError) as err:
            post(["gone.mp3"])
        self.assertEqual(err.exception.code, 404)
        err.exception.close()
        with self.assertRaises(HTTPError) as err:
            post([])
        self.assertEqual(err.exception.code, 400)
        err.exception.close()

    def test_the_favorite_state_of_a_selection_is_counted_by_the_server(self) -> None:
        from types import SimpleNamespace
        from falconsdr.playback.index import Library
        lib = object.__new__(Library)
        lib._lock = threading.Lock()
        lib._recs = {"a": SimpleNamespace(is_favorite=True), "b": SimpleNamespace(is_favorite=True), "c": SimpleNamespace(is_favorite=False)}
        self.assertEqual(lib.favorite_count(["a", "b"]), (2, 2))        # all favorite: the UI shows a filled star
        self.assertEqual(lib.favorite_count(["a", "c", "gone"]), (1, 2))  # mixed; a vanished one is not counted
        self.assertEqual(lib.favorite_count([]), (0, 0))

    def test_a_wrong_password_is_answered_slowly(self) -> None:
        from unittest import mock
        from falconsdr.web import server
        url = self._serve("server", "secret")
        def login(token: str) -> tuple[int, float]:
            began = time.monotonic()
            req = Request(url + "/api/login", data=json.dumps({"token": token}).encode(), method="POST",
                          headers={"X-FalconSDR": "1", "Content-Type": "application/json"})
            try:
                with urlopen(req) as r:
                    status = r.status
            except HTTPError as exc:
                status = exc.code
            return status, time.monotonic() - began
        with mock.patch.object(server, "_LOGIN_FAIL_DELAY_S", 0.4):
            self.assertEqual(login("secret")[0], 200)
            status, elapsed = login("wrong")
        self.assertEqual(status, 401)
        self.assertGreaterEqual(elapsed, 0.3)  # asked for 0.4; Windows timers are coarse and sleep() can return early

    def test_guessing_a_password_in_parallel_is_not_faster(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        from falconsdr.web import server
        url = self._serve("server", "secret")
        def guess(i: int) -> int:
            if i % 3 == 0:
                req = Request(url + "/api/login", data=json.dumps({"token": f"no{i}"}).encode(), method="POST", headers={"X-FalconSDR": "1"})
                try:
                    with urlopen(req, timeout=10) as r:
                        return r.status
                except HTTPError as exc:
                    exc.close()
                    return exc.code
            headers = {"Authorization": f"Bearer no{i}"} if i % 3 == 1 else {"Cookie": f"sst=no{i}"}     # both tell right from wrong too
            return self._status(url + "/api/live", headers=headers)
        with mock.patch.object(server, "_LOGIN_FAIL_DELAY_S", 0.1), mock.patch.object(server, "_MAX_WAITING_GUESSES", 6):
            began = time.monotonic()
            with ThreadPoolExecutor(6) as pool:
                self.assertEqual(set(pool.map(guess, range(12))), {401})
            self.assertGreaterEqual(time.monotonic() - began, 1.0)          # 12 one after another, not 12 at once
            with ThreadPoolExecutor(30) as pool:
                self.assertIn(429, set(pool.map(guess, range(30))))
        self.assertEqual(self._status(url + "/api/live", headers={"Authorization": "Bearer secret"}), 200)
        self.assertEqual(self._status(url + "/api/live"), 401)

    def test_the_settings_page_never_gets_another_servers_password(self) -> None:
        from falconsdr.controller import Controller
        from falconsdr.web.server import App, serve
        cfg = AppConfig()
        cfg.recording.output_dir = tempfile.mkdtemp(dir=_HOME)
        cfg.access_token, cfg.remote_receiver.token = "own-password", "other-password"
        ctl = Controller(cfg)
        self.addCleanup(ctl.shutdown)
        httpd = serve(App(cfg, ctl, "", "server"), "127.0.0.1", 0)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        with urlopen(f"http://127.0.0.1:{httpd.server_address[1]}/api/settings", timeout=10) as r:
            text = r.read().decode()
        self.assertNotIn("other-password", text)
        self.assertNotIn("own-password", text)

    def test_after_lost_settings_only_this_computer_gets_in(self) -> None:
        cfg = AppConfig(local_only=True)
        url = self._serve("server", "", cfg)
        self.assertEqual(self._status(url + "/api/live"), 200)
        away = {"X-Forwarded-For": "192.0.2.7"}                                  # through a proxy on the receiver itself
        self.assertEqual((self._status(url + "/api/live", headers=away), self._status(url + "/", headers=away)), (403, 403))
        self.assertEqual(self._status(url + "/api/access", "POST", {"X-FalconSDR": "1"}), 200)      # decided: no password
        self.assertFalse(cfg.local_only)
        self.assertEqual(self._status(url + "/api/live", headers=away), 200)

    def test_csrf_and_dns_rebinding_are_refused(self) -> None:
        url = self._serve("local", "")
        self.assertEqual(self._status(url + "/api/scanner/stop", "POST"), 403)
        self.assertEqual(self._status(url + "/api/scanner/stop", "POST", {"X-FalconSDR": "1"}), 200)
        self.assertEqual(self._status(url + "/api/live", headers={"Host": "evil.example:80"}), 403)
        client = self._serve("client", "")    # its status holds the server's password
        self.assertEqual(self._status(client + "/api/client/status", headers={"Host": "evil.example:80"}), 403)



class BlacklistWhileScanningTest(unittest.TestCase):
    def test_changing_the_blacklist_never_breaks_a_check_that_is_running(self) -> None:
        from falconsdr.models import BlacklistEntry
        from falconsdr.scanner_engine import ScannerEngine
        engine = ScannerEngine(AppConfig(), [], [])
        three = [BlacklistEntry(1000 + i) for i in range(3)]
        stop = threading.Event()
        def change() -> None:
            while not stop.is_set():
                engine.update_blacklist(three)
                engine.update_blacklist(three + [BlacklistEntry(9)])
        thread = threading.Thread(target=change)
        thread.start()
        try:
            until = time.monotonic() + 0.5
            while time.monotonic() < until:       # raised "could not be broadcast" at once: taken for a lost receiver
                self.assertTrue(engine._blacklist_mask([1000, 90_000_000])[0])
        finally:
            stop.set()
            thread.join()


class LongManualRecordingTest(unittest.TestCase):
    def _engine(self):
        from falconsdr.scanner_engine import ScannerEngine
        cfg = AppConfig()
        cfg.recording.output_dir = tempfile.mkdtemp(dir=_HOME)
        engine = ScannerEngine(cfg, [], [])
        finished, states = [], []
        engine.signals.recording_finished.connect(finished.append)
        engine.signals.manual_recording_changed.connect(lambda active, _path: states.append(active))
        return engine, finished, states

    def test_a_full_file_is_finished_and_the_recording_goes_on(self) -> None:
        import wave
        import numpy as np
        from falconsdr import recorder
        engine, finished, states = self._engine()
        audio = np.concatenate([np.full(1000, i / 10, dtype=np.float32) for i in range(1, 8)])
        with mock.patch.object(recorder, "_MAX_WAV_BYTES", 6000):         # three pieces of 1000 samples in each file
            engine.start_manual_recording()
            for i, part in enumerate(np.split(audio, 7)):
                engine._feed_manual_recording(part, freq_hz=131_425_000 if i < 3 else 118_100_000 if i == 5 else None)
            self.assertTrue(engine.is_manual_recording())
            engine.stop_manual_recording()
        self.assertEqual(len(finished), 3)
        got = []
        for path in finished:
            with wave.open(path) as w:
                got.append(np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16))
        self.assertEqual([len(g) for g in got], [3000, 3000, 1000])
        np.testing.assert_array_equal(np.concatenate(got), (audio * 32767.0).astype(np.int16))     # nothing lost in between
        self.assertEqual([Path(p).stem.split("_", 2)[2] for p in finished], ["131425", "118100", "session"])
        self.assertEqual(states, [True, True, True, False])

    def test_no_room_for_the_next_file_stops_the_recording_and_keeps_the_full_one(self) -> None:
        import numpy as np
        from falconsdr import recorder
        engine, finished, states = self._engine()
        with mock.patch.object(recorder, "_MAX_WAV_BYTES", 2000):
            engine.start_manual_recording()
            engine._feed_manual_recording(np.zeros(1000, dtype=np.float32))
            with mock.patch.object(engine, "_open_manual_recorder", side_effect=OSError(28, "No space left on device")):
                engine._feed_manual_recording(np.zeros(1000, dtype=np.float32))
        self.assertFalse(engine.is_manual_recording())
        self.assertEqual((len(finished), states), (1, [True, False]))
        self.assertTrue(Path(finished[0]).exists())


class StatisticsTest(unittest.TestCase):
    NOW = datetime(2026, 12, 26, 15, 30, tzinfo=timezone.utc).timestamp()      # a Saturday

    def _recs(self, *when):
        from falconsdr.playback.models import QualityMetrics, Recording
        out = []
        for text, hz, seconds in when:
            dt_utc = datetime.fromisoformat(text).replace(tzinfo=timezone.utc)
            out.append(Recording(Path(text), dt_utc.astimezone(), dt_utc, round(hz / 1000), QualityMetrics(1, 1, 1, 0, 40, seconds), freq_hz=hz))
        return out

    def _overview(self, recs, **kw):
        from falconsdr.playback import stats
        return stats.overview(recs, utc=True, now=self.NOW, library_since=min((r.dt_utc.timestamp() for r in recs), default=None), **kw)

    def test_a_period_is_whole_days_compared_with_the_same_stretch_before(self) -> None:
        a, b, c = 121_500_000, 130_875_000, 446_006_250
        recs = self._recs(("2026-12-01T10:00", a, 5), ("2026-12-13T12:00", a, 5), ("2026-12-19T15:00", a, 5), ("2026-12-19T16:00", a, 5),
                          ("2026-12-20T00:00", a, 10), ("2026-12-26T15:00", a, 20), ("2026-12-26T15:10", b, 2), ("2026-12-24T08:00", c, 4), ("2026-12-02T08:00", b, 1))
        s = self._overview(recs, days=7)
        self.assertEqual((s["summary"]["count"], s["summary"]["duration"], s["unit"]), (4, 36, "day"))
        self.assertEqual(s["timeline"], [["2026-12-20", 1, 10], ["2026-12-21", 0, 0], ["2026-12-22", 0, 0], ["2026-12-23", 0, 0], ["2026-12-24", 1, 4],
                                         ["2026-12-25", 0, 0], ["2026-12-26", 2, 22]])
        self.assertEqual(s["summary"]["prev"], {"count": 2, "duration": 10, "frequencies": 1})      # 19 Dec 16:00 is later than "now" a week ago
        by = {f["freq_hz"]: f for f in s["frequencies"]}
        self.assertEqual({hz: (f["count"], f["prev"], f["new"]) for hz, f in by.items()}, {a: (2, 2, False), b: (1, 0, False), c: (1, 0, True)})
        self.assertEqual(s["summary"]["new"], 1)
        self.assertEqual(s["heat"][5][15], [2, 1])       # Saturday 15:00, once in these days
        self.assertEqual(s["heat"][5][16], [0, 0])       # has not come yet
        self.assertEqual(sum(n for row in s["heat"] for n, _ in row), 4)

    def test_one_day_and_the_last_24_hours_are_shown_by_the_hour(self) -> None:
        recs = self._recs(("2026-12-25T16:10", 1_000_000, 1), ("2026-12-25T15:50", 1_000_000, 1), ("2026-12-26T15:10", 1_000_000, 1), ("2026-12-24T23:59", 1_000_000, 1))
        s = self._overview(recs, days=1)
        self.assertEqual((len(s["timeline"]), s["timeline"][0], s["timeline"][-1]), (24, ["2026-12-25T16", 1, 1], ["2026-12-26T15", 1, 1]))
        self.assertIsNone(s["heat"])
        s = self._overview(recs, day="2026-12-25")
        self.assertEqual((len(s["timeline"]), s["summary"]["count"], s["timeline"][15]), (24, 2, ["2026-12-25T15", 1, 1]))
        self.assertIsNone(s["summary"]["prev"])          # the library does not go back over the whole day before
        self.assertRaises(ValueError, self._overview, recs, day="yesterday")

    def test_everything_goes_by_weeks_when_it_is_long_and_nothing_is_no_error(self) -> None:
        s = self._overview(self._recs(("2026-07-23T10:00", 1_000_000, 1), ("2026-12-26T10:00", 1_000_000, 1)))
        self.assertEqual((s["unit"], s["timeline"][0][:2], s["timeline"][-1][:2], len(s["timeline"])), ("week", ["2026-07-20", 1], ["2026-12-21", 1], 23))
        self.assertFalse(s["frequencies"][0]["new"])     # there was no time before
        for kw in ({}, {"days": 1}, {"days": 7}, {"day": "2026-12-26"}, {"since_day": "2026-12-20", "until_day": "2026-12-22"}):
            self.assertEqual(self._overview([], **kw)["summary"]["count"], 0)

    def test_custom_day_range_swaps_bounds_and_handles_single_day(self) -> None:
        recs = self._recs(("2026-12-18T10:00", 1_000_000, 3), ("2026-12-20T10:00", 1_000_000, 5),
                          ("2026-12-22T15:00", 1_000_000, 7), ("2026-12-24T10:00", 1_000_000, 9))
        s = self._overview(recs, since_day="2026-12-22", until_day="2026-12-20")   # reversed bounds swapped
        self.assertEqual((s["summary"]["count"], s["summary"]["duration"], s["unit"]), (2, 12, "day"))
        self.assertEqual([t[0] for t in s["timeline"]], ["2026-12-20", "2026-12-21", "2026-12-22"])
        single = self._overview(recs, since_day="2026-12-22", until_day="2026-12-22")
        self.assertEqual((single["unit"], len(single["timeline"]), single["summary"]["count"], single["timeline"][15]),
                         ("hour", 24, 1, ["2026-12-22T15", 1, 7]))
        self.assertIsNone(single["heat"])

    def test_stats_csv_end_to_end_scenarios(self) -> None:
        import csv
        import io
        import threading
        import urllib.error
        import urllib.request
        from datetime import datetime, timezone
        from falconsdr.config import AppConfig
        from falconsdr.controller import Controller
        from falconsdr.models import Channel, Modulation
        from falconsdr.playback.models import QualityMetrics, Recording
        from http.server import ThreadingHTTPServer
        from falconsdr.web.server import App, make_handler

        def mk(ts_iso: str, hz: int, dur: float) -> Recording:
            d = datetime.fromisoformat(ts_iso).replace(tzinfo=timezone.utc)
            return Recording(Path(f"{ts_iso}-{hz}.wav"), d.astimezone(), d, round(hz / 1000),
                             QualityMetrics(1, 1, 1, 0, 55, dur), freq_hz=hz)

        cfg = AppConfig()
        ctl = Controller(cfg)
        ctl.channels = [
            Channel(freq_hz=121_500_000, modulation=Modulation.AM, name="=CMD|guard"),
            Channel(freq_hz=145_500_000, modulation=Modulation.NFM, name="2m calling"),
        ]
        recs = [
            mk("2026-12-10T09:00:00", 121_500_000, 10.0),
            mk("2026-12-20T10:00:00", 121_500_000, 5.0),
            mk("2026-12-21T11:00:00", 145_500_000, 8.0),
            mk("2026-12-22T15:00:00", 121_500_000, 12.0),
        ]
        ctl.library._recs = {f"r{i}.wav": r for i, r in enumerate(recs)}
        ctl.library._stats_version += 1

        # Add-on stats sample including formula-like sender name (isolated store so other test modules can't leak in)
        from falconsdr.addons.stats import StatsStore
        ctl.addons.stats = StatsStore(Path(tempfile.mkdtemp(dir=_HOME)))
        t_old = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc).timestamp()
        t_in = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc).timestamp()
        ctl.addons.stats.record({"addon": "aprs", "kind": "aprs", "source": "+BAD", "type": "position", "freq_hz": 144_800_000, "ts": t_in})
        ctl.addons.stats.record({"addon": "vdl2", "kind": "vdl2", "layer": "acars", "registration": "SP-TST", "freq_hz": 136_725_000, "ts": t_old})
        from falconsdr.addons.external import parse_rtl_433
        ev, _ = parse_rtl_433('{"model": "Nexus-T", "id": 7, "temperature_C": 21.5, "humidity": 50, "battery_ok": 1}')
        ctl.addons.stats.record({"addon": "rtl_433", "kind": "sensor", **ev, "ts": t_in})

        ctl.library._freq_names = lambda: {121_500_000: "=CMD|guard", 145_500_000: "2m calling"}
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(App(cfg, ctl, "", "local")))
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"

        def fetch_csv(path: str):
            with urllib.request.urlopen(base + path) as resp:
                raw = resp.read()
                self.assertEqual(resp.status, 200)
                self.assertTrue(resp.headers["Content-Type"].startswith("text/csv"))
                self.assertIn("attachment; filename=", resp.headers["Content-Disposition"])
                self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
                rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))
                return resp.headers, rows

        try:
            # 1. All recordings: summary + bands + frequencies + timeline + formula guard
            _, rows = fetch_csv("/api/library/stats/csv?utc=1&days=0")
            summ = [r for r in rows if r["section"] == "summary"][0]
            self.assertEqual((summ["key"], summ["count"]), ("all", "4"))
            freqs = {r["key"]: r for r in rows if r["section"] == "frequency"}
            self.assertEqual(freqs["121.5000"]["label"], "'=CMD|guard")
            self.assertEqual(freqs["145.5000"]["count"], "1")
            self.assertTrue(any(r["section"] == "timeline" for r in rows))

            # 2. Custom range & reversed bounds produce identical counts
            _, r1 = fetch_csv("/api/library/stats/csv?utc=1&since=2026-12-20&until=2026-12-22")
            _, r2 = fetch_csv("/api/library/stats/csv?utc=1&since=2026-12-22&until=2026-12-20")
            self.assertEqual(r1, r2)
            self.assertEqual([r for r in r1 if r["section"] == "summary"][0]["count"], "3")

            # 3. Single day uses hourly timeline
            _, r_day = fetch_csv("/api/library/stats/csv?utc=1&day=2026-12-22")
            self.assertEqual([r for r in r_day if r["section"] == "summary"][0]["count"], "1")
            tl = [r for r in r_day if r["section"] == "timeline"]
            self.assertEqual((len(tl), tl[15]["key"], tl[15]["count"]), (24, "2026-12-22T15", "1"))

            # 4. Frequency filter + search filter + only_new=1
            _, r_sel = fetch_csv("/api/library/stats/csv?utc=1&days=0&sel=freq:145500")
            self.assertEqual([r["key"] for r in r_sel if r["section"] == "frequency"], ["145.5000"])
            _, r_q = fetch_csv("/api/library/stats/csv?utc=1&days=0&q=calling")
            self.assertEqual([r["key"] for r in r_q if r["section"] == "frequency"], ["145.5000"])
            self.assertFalse(any(r["section"] == "timeline" for r in r_q))
            _, r_new = fetch_csv("/api/library/stats/csv?utc=1&since=2026-12-20&until=2026-12-22&only_new=1")
            self.assertEqual([r["key"] for r in r_new if r["section"] == "frequency"], ["145.5000"])

            # 5. Band filter (preset)
            _, r_band = fetch_csv("/api/library/stats/csv?utc=1&days=0&sel=band:118000000-137000000")
            self.assertEqual([r["key"] for r in r_band if r["section"] == "frequency"], ["121.5000"])

            # 6. Empty period -> header + summary count 0
            _, r_empty = fetch_csv("/api/library/stats/csv?utc=1&since=2020-01-01&until=2020-01-02")
            self.assertEqual([r for r in r_empty if r["section"] == "summary"][0]["count"], "0")
            self.assertFalse(any(r["section"] == "frequency" for r in r_empty))

            # 7. Invalid date -> HTTP 400
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(base + "/api/library/stats/csv?since=bad-date")
            self.assertEqual(ctx.exception.code, 400)
            ctx.exception.close()

            # 8. HEAD returns headers with empty body
            req = urllib.request.Request(base + "/api/library/stats/csv?days=0", method="HEAD")
            with urllib.request.urlopen(req) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.read(), b"")

            # 9. Add-ons CSV: overview, single add-on, custom range, formula guard, unknown add-on
            _, a_all = fetch_csv("/api/addons/stats/csv?days=0&utc=1")
            self.assertEqual({r["addon"] for r in a_all}, {"aprs", "vdl2", "rtl_433"})
            aprs_who = [r for r in a_all if r["addon"] == "aprs" and r["section"] == "who"][0]
            self.assertEqual(aprs_who["key"], "'+BAD")
            _, a_rng = fetch_csv(f"/api/addons/stats/csv?days=0&utc=1&since={t_in - 3600}&until={t_in + 3600}")
            self.assertEqual({r["addon"] for r in a_rng}, {"aprs", "rtl_433"})
            _, a_one = fetch_csv("/api/addons/stats/csv?days=0&utc=1&addon=rtl_433")
            self.assertEqual({r["addon"] for r in a_one}, {"rtl_433"})
            self.assertTrue(any(r["section"] == "sensor" and r["key"] == "Nexus-T #7" and r["min"] == "21.5" for r in a_one))
            _, a_none = fetch_csv("/api/addons/stats/csv?days=0&addon=nonexistent")
            self.assertEqual(a_none, [])
        finally:
            srv.shutdown()
            srv.server_close()
            ctl.shutdown()


class LongAutomaticRecordingTest(unittest.TestCase):
    def _run(self, blocks, *, low_from=None):
        import wave
        from types import SimpleNamespace
        import numpy as np
        from falconsdr import recorder
        from falconsdr.scanner_engine import ScannerEngine
        cfg = AppConfig()
        cfg.recording.output_dir = tempfile.mkdtemp(dir=_HOME)
        cfg.recording.output_format = "wav"
        engine = ScannerEngine(cfg, [], [])
        finished = []
        engine.signals.recording_finished.connect(finished.append)
        rec = recorder.Recorder(cfg.recording, 48_000)
        rec.start_session()
        rec.begin_transmission(131_425_000)
        slot = SimpleNamespace(recorder=rec, freq_hz=131_425_000, meta={}, opened_at=0.0, file_opened_at=0.0, recording_failed=False)
        with mock.patch.object(recorder, "_MAX_WAV_BYTES", 6000), mock.patch.object(engine, "_disk_low", return_value=bool(low_from)):
            for audio, real in blocks:
                if not slot.recording_failed:
                    engine._record(slot, audio, real)
        last = rec.end_transmission()
        got = []
        for path in [*finished, *([str(last)] if last else [])]:
            with wave.open(path) as w:
                got.append(np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16))
        return slot, finished, got

    def test_a_full_file_is_kept_and_the_transmission_goes_on_in_a_new_one(self) -> None:
        import numpy as np
        audio = np.concatenate([np.full(1000, i / 10, dtype=np.float32) for i in range(1, 8)])
        slot, finished, got = self._run([(part, True) for part in np.split(audio, 7)])
        self.assertEqual([len(g) for g in got], [3000, 3000, 1000])
        np.testing.assert_array_equal(np.concatenate(got), (audio * 32767.0).astype(np.int16))
        self.assertEqual(len(finished), 2)
        self.assertEqual(slot.meta["close_reason"], "file_full")
        self.assertFalse(slot.recording_failed)

    def test_a_full_disk_then_keeps_what_was_recorded(self) -> None:
        import numpy as np
        slot, finished, got = self._run([(np.full(1000, 0.5, dtype=np.float32), True)] * 5, low_from=1)
        self.assertEqual([len(g) for g in got], [3000])
        self.assertTrue(Path(finished[0]).exists())
        self.assertTrue(slot.recording_failed)


class ControllerStartTest(unittest.TestCase):
    def test_two_simultaneous_starts_start_one_set_of_engines(self) -> None:
        from unittest import mock
        from falconsdr import controller as controller_mod
        cfg = AppConfig()
        cfg.recording.output_dir = tempfile.mkdtemp(dir=_HOME)
        ctl = controller_mod.Controller(cfg)
        started = []
        real_connect = ctl._connect
        def slow_connect(*args):
            time.sleep(0.2)  # widen the window between "no engines yet" and "engines stored"
            real_connect(*args)
        with mock.patch.object(controller_mod.ScannerEngine, "start", lambda self: started.append(self)), \
                mock.patch.object(ctl, "_connect", slow_connect):
            threads = [threading.Thread(target=ctl.start) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(len(started), 1)


@unittest.skipUnless(hasattr(time, "tzset"), "needs time.tzset (not Windows)")
class FilenameTimeZoneTest(unittest.TestCase):
    def test_a_filename_is_local_time_of_this_computer_not_of_poland(self) -> None:
        from falconsdr.playback.organizer import parse_filename
        old = os.environ.get("TZ")
        try:
            os.environ["TZ"] = "America/New_York"
            time.tzset()
            parsed = parse_filename("2026-01-01_10-00-00_131000.wav")
            self.assertEqual(parsed.dt_local.astimezone(__import__("datetime").timezone.utc).hour, 15)
            os.environ["TZ"] = "UTC"
            time.tzset()
            self.assertEqual(parse_filename("2026-07-01_10-00-00_131000.wav").dt_local.utcoffset().total_seconds(), 0)
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()


class WorkerTokenTest(unittest.TestCase):
    def test_api_follows_a_password_changed_while_running(self) -> None:
        from falconsdr.worker import Api
        holder = {"token": ""}
        api = Api("http://x", lambda: holder["token"])
        self.assertEqual(api.token, "")
        holder["token"] = "secret"
        self.assertEqual(api.token, "secret")
        self.assertEqual(Api("http://x", "plain").token, "plain")


class UploadAndRangeTest(_LibCase):
    def test_upload_target_stays_inside_the_library_and_needs_a_recording_name(self) -> None:
        ok = self.lib.upload_target("2026-05-05/" + NAME.format(khz=131500))
        self.assertEqual(ok.parent.parent, self.root.resolve())
        for bad in ("../" + NAME.format(khz=131500), "/etc/" + NAME.format(khz=131500), "2026-05-05/notes.txt"):
            with self.assertRaises(ValueError, msg=bad):
                self.lib.upload_target(bad)

    def test_range_requests_are_answered_or_refused_cleanly(self) -> None:
        from falconsdr.web.server import App, make_handler
        from http.server import ThreadingHTTPServer
        rel = "2026-05-05/" + NAME.format(khz=131525)
        _wav(self.root, rel, size=100)
        self.lib.rescan()

        class Ctl:
            library = self.lib
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(App(AppConfig(), Ctl(), "", "server")))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        url = f"http://127.0.0.1:{httpd.server_address[1]}/api/recording?id={rel}"

        def get(rng=None):
            req = Request(url, headers={"Range": rng} if rng else {})
            try:
                with urlopen(req) as r:
                    return r.status, len(r.read())
            except HTTPError as exc:
                return exc.code, 0
        self.assertEqual(get(), (200, 100))
        self.assertEqual(get("bytes=0-9"), (206, 10))
        self.assertEqual(get("bytes=90-"), (206, 10))
        self.assertEqual(get("bytes=-20"), (206, 20))
        self.assertEqual(get("bytes=500-"), (416, 0))
        self.assertEqual(get("bytes=-0"), (416, 0))
        self.assertEqual(get("bytes=abc-"), (400, 0))

    def test_worker_upload_writes_preserves_mtime_and_skips_duplicates(self) -> None:
        import os

        class Ctl:
            library = self.lib

        base = _start_server(self, AppConfig(), Ctl())
        rel = "2026-05-06/" + NAME.format(khz=131525)
        url = f"{base}/api/worker/upload?id={rel}"

        req = Request(url, data=b"FIRST-BYTES", method="PUT", headers={"Content-Length": "11", "X-Mtime": "1700000000", "X-FalconSDR": "1"})
        with urlopen(req) as resp:
            self.assertEqual(json.loads(resp.read()), {"ok": True})
        dest = self.root / rel
        self.assertEqual(dest.read_bytes(), b"FIRST-BYTES")
        self.assertEqual(int(os.stat(dest).st_mtime), 1700000000)
        self.assertIsNotNone(self.lib.get(rel))

        # Duplicate upload must skip without overwriting
        req2 = Request(url, data=b"SECOND-DATA", method="PUT", headers={"Content-Length": "11", "X-FalconSDR": "1"})
        with urlopen(req2) as resp:
            self.assertEqual(json.loads(resp.read()), {"ok": True, "skipped": True})
        self.assertEqual(dest.read_bytes(), b"FIRST-BYTES")

    def test_audio_endpoint_head_and_streaming(self) -> None:
        import queue

        audio_q: queue.Queue = queue.Queue()
        audio_q.put(b"PCM1")
        audio_q.put(b"PCM2")
        audio_q.put(None)
        unsubscribed = []

        class Ctl:
            library = self.lib
            def live(self, _since=0):
                return {"audio_rate": 12500}
            def subscribe_audio(self):
                return audio_q
            def unsubscribe_audio(self, q):
                unsubscribed.append(q)

        url = f"{_start_server(self, AppConfig(), Ctl())}/api/audio"

        with urlopen(Request(url, method="HEAD")) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers["X-Sample-Rate"], "12500")
            self.assertEqual(resp.read(), b"")
        with urlopen(url) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.read(), b"PCM1PCM2")
        self.assertEqual(unsubscribed, [audio_q])


class MergePatchTest(unittest.TestCase):
    def _ctl(self):
        from falconsdr import controller as controller_mod
        cfg = AppConfig()
        cfg.recording.output_dir = tempfile.mkdtemp(dir=_HOME)
        return controller_mod.Controller(cfg)

    def test_a_bad_value_applies_nothing(self) -> None:
        ctl = self._ctl()
        before = (ctl.config.trigger_level_dbfs, ctl.config.default_blacklist_margin_hz)
        with self.assertRaises(ValueError):
            ctl.patch_config({"trigger_level_dbfs": -10.0, "default_blacklist_margin_hz": "abc"})
        self.assertEqual((ctl.config.trigger_level_dbfs, ctl.config.default_blacklist_margin_hz), before)

    def test_a_band_without_a_step_is_refused_and_a_tiny_one_is_thinned(self) -> None:
        from falconsdr.scanner_engine import MAX_VFO_CHANNELS, _band_grid
        ctl = self._ctl()
        band = {"start_hz": 118_000_000, "stop_hz": 137_000_000, "step_hz": 0}
        with self.assertRaises(ValueError):
            ctl.patch_config({"bands": [band]})
        ctl.patch_config({"bands": [{**band, "stop_hz": band["start_hz"]}]})      # a single frequency has no step
        began = time.monotonic()
        freqs, _mod, total = _band_grid(VfoRangeConfig(**{**band, "step_hz": 1}))
        self.assertLess(time.monotonic() - began, 0.5)
        self.assertEqual((total, freqs[0]), (19_000_001, 118_000_000))
        self.assertLessEqual(len(freqs), MAX_VFO_CHANNELS)

    def test_solo_of_a_band_that_does_not_exist_is_refused(self) -> None:
        ctl = self._ctl()
        with self.assertRaises(ValueError):
            ctl.command("solo", {"band": 99})
        self.assertIsNone(ctl._solo_band)

    def test_solo_follows_its_band_when_the_list_changes(self) -> None:
        from dataclasses import asdict
        ctl = self._ctl()
        ctl.config.bands = [VfoRangeConfig(start_hz=f, stop_hz=f + 100_000, step_hz=25_000, label=n) for n, f in (("A", 118_000_000), ("B", 124_000_000), ("C", 130_000_000))]
        bands = [asdict(b) for b in ctl.config.bands]
        ctl.command("solo", {"band": 1})
        ctl.patch_config({"bands": bands[1:]})
        self.assertEqual(ctl.config.bands[ctl._solo_band].label, "B")
        ctl.patch_config({"bands": bands[2:]})                       # B itself deleted
        self.assertIsNone(ctl._solo_band)

    def test_null_clears_only_fields_that_may_be_empty(self) -> None:
        ctl = self._ctl()
        ctl.patch_config({"location": {"home_lat": 49.5}})
        ctl.patch_config({"location": {"home_lat": None}})
        self.assertIsNone(ctl.config.location.home_lat)
        with self.assertRaises(ValueError):
            ctl.patch_config({"trigger_level_dbfs": None})
        self.assertIsInstance(ctl.config.trigger_level_dbfs, float)


class CacheKeyTest(_LibCase):
    def _lib_for(self, root: Path) -> Library:
        cfg = AppConfig()
        cfg.recording.output_dir = str(root)
        return Library(cfg, lambda: set(), lambda: {})

    def test_a_star_survives_moving_the_library_folder(self) -> None:
        import shutil
        rel = "2026-02-02/2026-02-02_10-00-00_131375.wav"
        path = _wav(self.root, rel)
        os.utime(path, (1_700_000_000, 1_700_000_000))
        self.lib.rescan()
        self.lib.set_favorite([rel], True)
        moved = self.tmp / "moved"
        shutil.copytree(self.root, moved)  # copy2 keeps the mtime
        lib2 = self._lib_for(moved)
        lib2.rescan()
        self.assertTrue(lib2.get(rel).is_favorite)

    def test_old_absolute_keys_are_converted_once(self) -> None:
        old = f"{self.root}{os.sep}2026-03-03/2026-03-03_10-00-00_131400.wav|100|1700000000"
        self.lib.favorites._keys.add(old)
        self.lib.quality._data[old] = {"x": 1}
        self.lib._migrate_keys()
        new = "2026-03-03/2026-03-03_10-00-00_131400.wav|100|1700000000"
        self.assertIn(new, self.lib.favorites._keys)
        self.assertIn(new, json.loads(self.lib.favorites.favorites_file.read_text()))
        self.assertNotIn(old, self.lib.favorites._keys)
        self.assertIn(new, self.lib.quality._data)

    def test_entries_of_vanished_files_are_pruned_but_not_after_a_scan_that_lost_everything(self) -> None:
        keep, gone = "2026-04-04/" + NAME.format(khz=131425), "2026-04-04/" + NAME.format(khz=131450)
        _wav(self.root, keep)
        _wav(self.root, gone)
        self.lib.rescan()
        self.lib.set_favorite([keep, gone], True)
        gone_key = self.lib.get(gone).key
        (self.root / gone).unlink()
        st = (self.root / gone).parent.stat()
        os.utime((self.root / gone).parent, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        self.lib.rescan()
        self.assertNotIn(gone_key, self.lib.favorites._keys)
        keep_key = self.lib.get(keep).key
        (self.root / keep).unlink()  # a share that came back empty must not wipe the stars
        st = (self.root / keep).parent.stat()
        os.utime((self.root / keep).parent, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
        self.lib.rescan()
        self.assertIn(keep_key, self.lib.favorites._keys)


    def _described(self, root: Path) -> str:
        """Three recordings in `root`, the first with a star, a note and a transcript."""
        rels = ["2026-04-04/" + NAME.format(khz=khz) for khz in (131425, 131450, 131475)]
        for rel in rels:
            _wav(root, rel)
        self.lib.rescan()
        self.lib.set_favorite(rels[:1], True)
        self.lib.set_note(rels[0], "my note")
        self.lib.set_transcript_text(rels[0], "hello")
        return rels[0]

    def _description(self, lib: Library, rel: str) -> tuple:
        rec = lib.get(rel)
        return rec.is_favorite, rec.note, rec.transcript_text

    def test_a_disk_that_was_away_for_a_while_keeps_its_descriptions(self) -> None:
        rel = self._described(self.root)
        away = self.tmp / "away"
        self.root.rename(away)                  # unplugged: an empty folder of the same name is left...
        self.root.mkdir()
        self.lib.add_file(_wav(self.root, "2026-04-05/" + NAME.format(khz=131500)))   # ...and the scanner records into it
        self.lib.rescan()
        self.lib.rescan()
        self.lib.save(force=True)
        self.root.rename(self.tmp / "fake")
        away.rename(self.root)
        self.lib.rescan()
        self.assertEqual(self._description(self.lib, rel), (True, "my note", "hello"))
        fresh = Library(self.cfg, lambda: set(), lambda: {})         # and after a restart
        fresh.rescan()
        self.assertEqual(self._description(fresh, rel), (True, "my note", "hello"))

    def test_another_recordings_folder_does_not_wipe_the_descriptions_of_the_first(self) -> None:
        rel = self._described(self.root)
        other = self.tmp / "other"
        for khz in (118000, 118025, 118050):
            _wav(other, "2026-04-06/" + NAME.format(khz=khz))
        self.cfg.recording.output_dir = str(other)
        self.lib.rescan()
        self.lib.rescan()
        self.cfg.recording.output_dir = str(self.root)
        self.lib.rescan()
        self.assertEqual(self._description(self.lib, rel), (True, "my note", "hello"))


class FavoritesBatchTest(_LibCase):
    def test_starring_many_recordings_saves_the_file_once(self) -> None:
        from unittest import mock
        rels = []
        for khz in range(131000, 131020):
            rels.append("2026-01-01/" + NAME.format(khz=khz))
            _wav(self.root, rels[-1])
        self.lib.rescan()
        with mock.patch.object(self.lib.favorites, "save") as save:
            self.lib.set_favorite(rels, True)
        self.assertEqual(save.call_count, 1)
        self.assertTrue(all(self.lib.get(r).is_favorite for r in rels))


    def test_a_star_that_could_not_be_saved_is_saved_later(self) -> None:
        from falconsdr.playback import index
        rel = "2026-01-01/" + NAME.format(khz=131000)
        _wav(self.root, rel)
        self.lib.rescan()
        full = OSError(28, "No space left on device")
        with mock.patch("falconsdr.playback.favorites_store.atomic_write_text", side_effect=full) as write:
            self.lib.set_favorite([rel], True)
            self.lib.save()
            self.assertEqual(write.call_count, 2)
            self.lib.save()                                          # not on every round of the maintenance thread
            self.assertEqual(write.call_count, 2)
        with mock.patch.object(index.time, "monotonic", return_value=time.monotonic() + index._SAVE_RETRY_S + 1):
            self.lib.save()                                          # there is room again
        self.assertFalse(self.lib.favorites.changed)
        fresh = Library(self.cfg, lambda: set(), lambda: {})
        fresh.rescan()
        self.assertTrue(fresh.get(rel).is_favorite)


class LibraryLockTest(_LibCase):
    def test_a_slow_query_does_not_hold_the_lock_the_scanner_needs(self) -> None:
        from unittest import mock
        for khz in (131000, 131025, 131050):
            _wav(self.root, "2026-01-01/" + NAME.format(khz=khz))
        self.lib.rescan()
        def slow_match(*_a):
            time.sleep(0.3)
            return True
        with mock.patch.object(self.lib, "_matches_query", slow_match):
            t = threading.Thread(target=lambda: self.lib.query(q="x"))
            t.start()
            time.sleep(0.05)
            began = time.monotonic()
            self.lib.get("2026-01-01/" + NAME.format(khz=131000))  # add_file() needs the same lock
            waited = time.monotonic() - began
            t.join()
        self.assertLess(waited, 0.5)  # held for the whole query it would be ~0.9 s


class LibraryMaintenanceTest(_LibCase):
    def test_a_failing_step_does_not_end_the_maintenance_thread(self) -> None:
        from unittest import mock
        from falconsdr.playback import index
        calls = []
        def broken() -> None:
            calls.append(1)
            raise TypeError("bad cache entry")
        with mock.patch.object(index, "_SAVE_INTERVAL_S", 0.01), mock.patch.object(self.lib, "save", broken):
            thread = threading.Thread(target=self.lib._maintain, daemon=True)
            thread.start()
            time.sleep(0.2)
            alive = thread.is_alive()
            self.lib._stop.set()
            thread.join(2)
        self.assertTrue(alive)
        self.assertGreater(len(calls), 1)

    def test_a_full_disk_while_saving_the_mirrored_list_is_not_fatal(self) -> None:
        from unittest import mock
        from falconsdr.playback import index
        self.lib._dirty = True
        with mock.patch.object(index, "atomic_write_text", side_effect=OSError(28, "No space left on device")):
            self.lib.save()


class RecorderTest(unittest.TestCase):
    def _recorder(self):
        from falconsdr.config import RecordingConfig
        from falconsdr.recorder import Recorder
        root = Path(tempfile.mkdtemp(dir=_HOME))
        rec = Recorder(RecordingConfig(enabled=True, output_dir=str(root)), 12500)
        rec.start_session()
        rec.begin_transmission(131_000_000)
        return rec

    def test_trailing_silence_is_dropped_but_a_mid_gap_is_kept(self) -> None:
        import numpy as np
        rec = self._recorder()
        tone, quiet = np.full(100, 0.5, dtype=np.float32), np.zeros(100, dtype=np.float32)
        rec.write_audio(tone)
        rec.write_audio(quiet, real=False)
        rec.write_audio(tone)
        rec.write_audio(quiet, real=False)
        path = rec.end_transmission()
        import wave
        with wave.open(str(path)) as w:
            self.assertEqual(w.getnframes(), 300)

    def test_abort_after_a_write_error_deletes_the_file_and_later_writes_are_noops(self) -> None:
        import numpy as np
        rec = self._recorder()
        path = Path(rec.current_path)
        rec.write_audio(np.full(100, 0.5, dtype=np.float32))
        rec.abort()
        self.assertFalse(path.exists())
        rec.write_audio(np.full(100, 0.5, dtype=np.float32))  # must not raise
        self.assertIsNone(rec.end_transmission())

    def test_a_failing_header_patch_on_close_does_not_raise(self) -> None:
        import numpy as np
        rec = self._recorder()
        rec.write_audio(np.full(100, 0.5, dtype=np.float32))

        class Broken:
            def close(self) -> None:
                raise OSError(28, "No space left on device")
        rec._wav = Broken()
        rec.end_transmission()  # a full disk is not an exception for the caller


class LevelingTest(unittest.TestCase):
    """Demodulator output level: the same loudness whatever the signal strength or modulation (gotchas 25, 57)."""
    # The level logic works on the audio after the first decimation, so 0.6 MS/s tests it as well as 2.4 MS/s did (checked: the
    # same mutants - no AGC, no carrier tracking - still fail it), in a quarter of the time.
    FS, BLK = 600_000, 18_000     # 30 ms blocks

    def _out(self, mod, carrier_db, depth=0.6, dev=3000.0, secs=8, noise_db=-75.0, floor_db=-66.0):
        import numpy as np
        from falconsdr.dsp import Demodulator
        rng = np.random.default_rng(1)
        n = int(self.FS * secs) // self.BLK * self.BLK
        t = np.arange(n) / self.FS
        env = np.clip(np.sin(2 * np.pi * 3.3 * t) + 0.2, 0, None) ** 1.5    # syllables
        v = (np.sin(2 * np.pi * 500 * t) + 0.6 * np.sin(2 * np.pi * 1200 * t + 1)) * env
        v /= np.abs(v).max()
        amp = 10 ** (carrier_db / 20)
        shift = 2 * np.pi * 5000 * t
        iq = amp * (1 + depth * v) * np.exp(1j * shift) if mod.value == "AM" else amp * np.exp(1j * (shift + 2 * np.pi * np.cumsum(dev * v) / self.FS))
        iq = iq + 10 ** (noise_db / 20) / np.sqrt(2) * (rng.standard_normal(n) + 1j * rng.standard_normal(n))
        iq = iq.astype(np.complex64)
        d = Demodulator(self.FS, 12500)
        d.carrier_floor = 10 ** (floor_db / 20)
        return d, np.concatenate([d.demod(iq[i:i + self.BLK], mod, 5000.0) for i in range(0, n, self.BLK)])

    @staticmethod
    def _speech_db(out, a, b):
        import numpy as np
        seg = out[int(a * 12500):int(b * 12500)]
        rms = np.sqrt((seg[:seg.size // 375 * 375].reshape(-1, 375) ** 2).mean(axis=1))
        db = 20 * np.log10(rms + 1e-9)
        return float(np.percentile(db[db > -55], 90))

    def test_am_level_does_not_depend_on_the_carrier(self) -> None:
        from falconsdr.models import Modulation
        # The recordings from the receiver differed by 27 dB inside the airband alone (distance).
        levels = [self._speech_db(self._out(Modulation.AM, db, secs=4)[1], 1, 4) for db in (-60, -45, -30, -15)]
        self.assertLess(max(levels) - min(levels), 1.0, levels)

    def test_weak_and_strong_voices_end_up_equally_loud(self) -> None:
        from falconsdr.models import Modulation
        cases = [(Modulation.AM, dict(carrier_db=-50, depth=0.15)), (Modulation.AM, dict(carrier_db=-30, depth=0.9)),
                 (Modulation.NFM, dict(carrier_db=-40, dev=600.0)), (Modulation.NFM, dict(carrier_db=-20, dev=5000.0))]
        levels = [self._speech_db(self._out(mod, secs=5, **kw)[1], 3, 5) for mod, kw in cases]
        self.assertLess(max(levels) - min(levels), 4.0, levels)    # was ~24 dB between AM and NFM

    def test_a_loud_burst_never_clips(self) -> None:
        import numpy as np
        from falconsdr.models import Modulation
        _, out = self._out(Modulation.NFM, -20, dev=9000.0, secs=3)
        self.assertLessEqual(float(np.abs(out).max()), 1.0)

    def test_pauses_are_not_pumped_up(self) -> None:
        """Speech, then a bare carrier (the noise between words): the gain must not climb and the noise stays quiet."""
        import numpy as np
        from falconsdr.dsp import Demodulator
        from falconsdr.models import Modulation
        d, speech = self._out(Modulation.AM, -40, secs=3)
        gain = d._agc_gain
        n = int(self.FS * 3) // self.BLK * self.BLK
        rng = np.random.default_rng(2)
        iq = (10 ** (-40 / 20) * np.exp(2j * np.pi * 5000 * np.arange(n) / self.FS)
              + 10 ** (-75 / 20) / np.sqrt(2) * (rng.standard_normal(n) + 1j * rng.standard_normal(n))).astype(np.complex64)
        pause = np.concatenate([d.demod(iq[i:i + self.BLK], Modulation.AM, 5000.0) for i in range(0, n, self.BLK)])
        self.assertLess(d._agc_gain, gain * 1.5)
        self.assertLess(self._rms_db(pause[-12500:]), self._speech_db(speech, 1, 3) - 30)    # measured: 50 dB below the speech

    @staticmethod
    def _rms_db(x):
        import numpy as np
        return float(20 * np.log10(np.sqrt(np.mean(x * x)) + 1e-9))

    def test_a_rf_gain_step_keeps_the_am_level(self) -> None:
        """SoftwareAgc steps the dongle's gain: the audio must not jump (notify_rf_gain_change)."""
        import numpy as np
        from falconsdr.models import Modulation
        d, _ = self._out(Modulation.AM, -40, secs=3)
        n = int(self.FS * 3) // self.BLK * self.BLK
        t = np.arange(n) / self.FS
        env = np.clip(np.sin(2 * np.pi * 3.3 * t) + 0.2, 0, None) ** 1.5
        v = (np.sin(2 * np.pi * 500 * t) + 0.6 * np.sin(2 * np.pi * 1200 * t + 1)) * env
        iq = (2.0 * 10 ** (-40 / 20) * (1 + 0.6 * v / np.abs(v).max()) * np.exp(2j * np.pi * 5000 * t)).astype(np.complex64)
        d.notify_rf_gain_change(2.0)
        out = np.concatenate([d.demod(iq[i:i + self.BLK], Modulation.AM, 5000.0) for i in range(0, n, self.BLK)])
        self.assertLess(abs(self._speech_db(out, 0, 1) - self._speech_db(out, 2, 3)), 2.0)


class AuditRegressionsTest(unittest.TestCase):
    def test_rtlsdr_stuck_stream_skips_device_close_and_libusb_error_is_not_stream_fault(self) -> None:
        import threading
        from unittest import mock
        from falconsdr.sdr_backend import RtlSdrBackend, StreamFault

        be = object.__new__(RtlSdrBackend)
        be._async = True
        be._streaming = True
        be._stream_fault = None
        be._stream_cb = lambda *a: None
        be._stream_chunks = []
        be._stream_bytes = 0
        be._stream_cond = threading.Condition()
        be._closed = False
        be._bias_tee = False
        be._gain_mode = "manual"
        be._gain_db = 20.0
        be._freq_hz = 120_000_000
        be._sample_rate_hz = 2_400_000
        dev = mock.MagicMock()
        be.device = dev

        # 1. A stuck async thread must keep _stream_thread set so close() skips device.close() (no UAF).
        release = threading.Event()
        stuck = threading.Thread(target=release.wait, args=(5.0,), daemon=True)
        stuck.start()
        be._stream_thread = stuck
        try:
            orig_join = stuck.join
            with mock.patch.object(stuck, "join", lambda timeout=None: orig_join(0.01)):
                be.close()
            self.assertFalse(dev.close.called)
        finally:
            release.set()
            stuck.join(timeout=2.0)

        # 2. Only exact OSError (Windows ctypes access violation) during an active async stream becomes StreamFault.
        class FakeLibUSBError(OSError):
            pass

        be2 = object.__new__(RtlSdrBackend)
        be2._async = True
        be2._streaming = True
        be2._stream_fault = None
        be2._stream_cb = None
        be2._stream_chunks = []
        be2._stream_bytes = 0
        be2._stream_cond = threading.Condition()
        be2.bias_tee = False
        be2.device = mock.MagicMock()

        def fake_thread():
            t = mock.MagicMock()
            t.is_alive.return_value = False
            return t

        be2._stream_thread = fake_thread()
        be2._stop_stream = lambda: None
        type(be2.device).center_freq = mock.PropertyMock(side_effect=FakeLibUSBError("usb busy"))
        with self.assertRaises(FakeLibUSBError):
            be2.set_frequency(121_500_000)

        be2._stream_thread = fake_thread()
        type(be2.device).center_freq = mock.PropertyMock(side_effect=OSError("access violation"))
        with self.assertRaises(StreamFault):
            be2.set_frequency(121_500_000)

    def test_rtltcp_odd_byte_drain_preserves_iq_alignment(self) -> None:
        import socket
        from falconsdr.sdr_backend import RtlTcpBackend

        a, b = socket.socketpair()
        try:
            be = object.__new__(RtlTcpBackend)
            be._sock = a
            be._discard_until = 0.0
            be._discard_odd = False
            be._closed = False
            # Send 3 stale bytes (odd) then aligned (I=200, Q=50) pairs.
            b.sendall(b"\x01\x02\x03")
            be._drain()
            self.assertTrue(be._discard_odd)
            # One stray byte to finish the stale pair, then 4 aligned IQ pairs (200, 50).
            b.sendall(b"\x99" + bytes([200, 50] * 4))
            iq = be.read(4)
            self.assertEqual(len(iq), 4)
            self.assertAlmostEqual(float(iq[0].real), (200 - 127.4) / 128.0, places=4)
            self.assertAlmostEqual(float(iq[0].imag), (50 - 127.4) / 128.0, places=4)
            self.assertFalse(be._discard_odd)
        finally:
            a.close()
            b.close()

    def test_demodulator_reset_and_empty_carrier_block(self) -> None:
        import numpy as np
        from falconsdr.dsp import Demodulator
        from falconsdr.models import Modulation

        d = Demodulator(sample_rate=2_400_000, audio_rate=12_500)
        iq = np.zeros(8192, dtype=np.complex64)
        for mod in (Modulation.AM, Modulation.NFM, Modulation.USB, Modulation.LSB):
            d.reset()
            out = d.demod(iq, mod, 5000.0)
            self.assertTrue(np.all(np.isfinite(out)))
        self.assertTrue(np.isfinite(d._track_carrier(np.array([], dtype=np.float32))))
        self.assertTrue(d._carrier is None or np.isfinite(d._carrier))

    def test_edge_compensation_ignores_dc_spike_and_boundary_window_respects_nyquist(self) -> None:
        from unittest import mock
        from falconsdr import edge_compensation as ec
        from falconsdr.channelizer import extend_boundary_window, plan_windows

        # 5 buckets: center DC spike at -52 dBFS (+8 dB above real passband -60 dBFS).
        fake_curve = {"sw_auto": {-400_000: -60.0, -200_000: -60.0, 0: -52.0, 200_000: -60.0, 400_000: -60.0}}
        with mock.patch.object(ec, "_load_floor_curve", lambda: fake_curve):
            comp = ec.EdgeCompensation(gain_mode="sw_auto")
        # 2nd-highest bucket (-60 dBFS) is the reference, so passband buckets stay at 0 dB (not +8 dB).
        self.assertAlmostEqual(comp.correction_db(200_000), 0.0, delta=0.5)

        # Malformed JSONL line in LOG_PATH must not crash _load_floor_curve().
        tmp = Path(tempfile.mkdtemp())
        bad_log = tmp / "detect.jsonl"
        bad_log.write_text("{not valid json\n", encoding="utf-8")
        with mock.patch.object(ec, "LOG_PATH", bad_log), mock.patch.object(ec, "_CACHE_PATH", tmp / "cache.json"):
            self.assertEqual(ec._load_floor_curve(), {})

        win = plan_windows([118_000_000], 1_000_000, 25_000)[0]
        ext = extend_boundary_window(win, 1_000_000, 25_000, "below")
        self.assertTrue(all(abs(f - win.center_hz) < 500_000 for f in ext))
        self.assertTrue(all(f > 0 for f in ext))

    def test_recorder_drops_leading_silence_and_caps_pending_silence(self) -> None:
        import numpy as np
        from falconsdr.config import RecordingConfig
        from falconsdr.recorder import Recorder

        tmp = tempfile.mkdtemp()
        rec = Recorder(RecordingConfig(enabled=True, output_dir=tmp), audio_rate=1000)
        rec.begin_transmission(121_500_000)
        try:
            silence = np.zeros(1000, dtype=np.float32)
            rec.write_audio(silence, real=False)
            self.assertEqual(len(rec._pending_silence), 0)
            rec.write_audio(np.full(100, 0.1, dtype=np.float32), real=True)
            for _ in range(70):
                rec.write_audio(silence, real=False)
            self.assertLessEqual(rec._pending_silence_samples, 60 * 1000)
        finally:
            rec.end_transmission()

    def test_parse_filename_invalid_calendar_date_and_short_waveform_peaks(self) -> None:
        import numpy as np
        import wave
        from falconsdr.playback.audio_analysis import compute_waveform_peaks
        from falconsdr.playback.organizer import parse_filename

        self.assertIsNone(parse_filename("2026-02-30_12-00-00_121500.wav"))
        self.assertIsNotNone(parse_filename("2026-02-28_12-00-00_121500.wav"))

        tmp = Path(tempfile.mkdtemp()) / "short.wav"
        samples = np.zeros(150, dtype=np.int16)
        samples[-1] = 20000
        with wave.open(str(tmp), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(12500)
            wf.writeframes(samples.tobytes())
        peaks = compute_waveform_peaks(tmp, n_buckets=100)
        self.assertIsNotNone(peaks)
        self.assertEqual(len(peaks), 100)
        self.assertGreater(float(peaks[-1]), 0.5)

    def test_sub_khz_recording_frequency_precision(self) -> None:
        """Issue #21: 12.5/6.25 kHz channels (e.g. 140.2375 MHz) must not round to whole kHz."""
        import numpy as np
        from falconsdr.config import AppConfig, RecordingConfig
        from falconsdr.playback.index import Library
        from falconsdr.playback.organizer import format_freq_tag, parse_filename
        from falconsdr.recorder import Recorder

        self.assertEqual(format_freq_tag(121_500_000), "121500")
        self.assertEqual(format_freq_tag(140_237_500), "140237.5")
        self.assertEqual(format_freq_tag(446_006_250), "446006.25")
        self.assertEqual(format_freq_tag(0), "session")

        out_dir = Path(tempfile.mkdtemp(dir=Path.home()))
        cfg = AppConfig(recording=RecordingConfig(enabled=True, output_dir=str(out_dir)))
        rec = Recorder(cfg.recording, audio_rate=12500)
        rec.start_session()
        tone = (np.sin(np.linspace(0, 20 * np.pi, 1000)) * 0.5).astype(np.float32)

        saved = []
        for hz in (140_237_500, 140_238_000, 446_006_250):
            rec.begin_transmission(hz)
            rec.write_audio(tone, real=True)
            p = rec.end_transmission()
            self.assertIsNotNone(p)
            saved.append(p)
        self.assertTrue(saved[0].name.endswith("_140237.5.wav"))
        self.assertTrue(saved[1].name.endswith("_140238.wav"))
        self.assertTrue(saved[2].name.endswith("_446006.25.wav"))
        self.assertEqual(parse_filename(saved[0].name).freq_hz, 140_237_500)
        self.assertEqual(parse_filename(saved[1].name).freq_hz, 140_238_000)
        self.assertEqual(parse_filename(saved[2].name).freq_hz, 446_006_250)

        # Manual session rename preserves sub-kHz precision too.
        sess = out_dir / "2026-12-12" / "2026-12-12_12-00-00-000001_session.wav"
        sess.parent.mkdir(parents=True, exist_ok=True)
        sess.write_bytes(saved[0].read_bytes())
        renamed = Recorder.rename_session_file_with_frequency(sess, 140_237_500)
        self.assertIsNotNone(renamed)
        self.assertTrue(renamed.name.endswith("_140237.5.wav"))

        # Library keeps 140.2375 MHz and 140.2380 MHz separate in facets, query, stats, and channel names.
        from falconsdr.playback.organizer import lookup_freq_name
        names = {140_237_500: "Fire", 140_238_000: "EMS", 140238: "Fire", 130875: "Tower"}
        self.assertEqual(lookup_freq_name(names, 140_237_500), "Fire")
        self.assertEqual(lookup_freq_name(names, 140_238_000), "EMS")
        self.assertEqual(lookup_freq_name(names, 130_875_000), "Tower")
        lib = Library(cfg, lambda: set(), lambda: names)
        try:
            lib.rescan()
            facets = lib.facets()["frequencies"]
            by_hz = {f["freq_hz"]: f for f in facets}
            self.assertEqual(set(by_hz), {140_237_500, 140_238_000, 446_006_250})
            self.assertEqual(by_hz[140_237_500]["key"], "freq:140237.5")
            self.assertEqual(by_hz[140_237_500]["name"], "Fire")
            self.assertEqual(by_hz[140_238_000]["name"], "EMS")
            self.assertEqual(by_hz[140_237_500]["count"], 2)
            self.assertEqual(by_hz[140_238_000]["count"], 1)
            q = lib.query(sel=("freq:140237.5",))
            self.assertEqual(q["total"], 2)
            self.assertTrue(all(it["freq_hz"] == 140_237_500 and it["name"] == "Fire" for it in q["items"]))
            st = lib.stats()
            self.assertEqual(st["summary"]["busiest_hz"], 140_237_500)
            self.assertEqual({f["freq_hz"] for f in st["frequencies"]}, {140_237_500, 140_238_000, 446_006_250})
        finally:
            lib.stop()

    def test_librtlsdr_loader_prefers_v4l_and_never_regresses_to_pre_v4(self) -> None:
        """Issue #20: prefer V4L-capable /usr/local or system librtlsdr over pyrtlsdrlib, without
        regressing to an old distro 0.6.0 that lacks even Blog V4."""
        from falconsdr.sdr_backend import _librtlsdr_tier, _select_librtlsdr

        tmp = Path(tempfile.mkdtemp(dir=Path.home()))
        old_sys = tmp / "sys_0_6.so"
        pyrtl_v4 = tmp / "pyrtlsdrlib_0_9.so"
        local_v4l = tmp / "local_2_0_3.so"
        old_sys.write_bytes(b"\x7fELF Found Rafael Micro R828D tuner")
        pyrtl_v4.write_bytes(b"\x7fELF RTLSDRBlog\x00Blog V4\x00RTL-SDR Blog V4 Detected")
        local_v4l.write_bytes(b"\x7fELF RTLSDRBlog\x00Blog V4\x00Blog V4L\x00RTL-SDR Blog V4 Lite Detected")

        self.assertEqual(_librtlsdr_tier(old_sys), 0)
        self.assertEqual(_librtlsdr_tier(pyrtl_v4), 1)
        self.assertEqual(_librtlsdr_tier(local_v4l), 2)

        # Old Debian/Ubuntu 0.6.0 in system paths must NOT beat pyrtlsdrlib's Blog V4 build.
        dll, picked = _select_librtlsdr([(1, old_sys), (2, pyrtl_v4)], loader=lambda p: ("DLL", p))
        self.assertEqual(picked, str(pyrtl_v4))

        # User-built /usr/local/lib 2.0.3 (V4L) MUST beat pyrtlsdrlib's March-2024 V4-only build.
        dll, picked = _select_librtlsdr([(2, pyrtl_v4), (0, local_v4l)], loader=lambda p: ("DLL", p))
        self.assertEqual(picked, str(local_v4l))

        # Explicit FALCONSDR_LIBRTLSDR override always wins and never silently falls back on error.
        dll, picked = _select_librtlsdr([(0, local_v4l), (2, pyrtl_v4)], env_override=str(old_sys), loader=lambda p: ("DLL", p))
        self.assertEqual(picked, str(old_sys))
        def _fail_bad(p):
            raise OSError(f"cannot load {p}")
        with self.assertRaises(OSError):
            _select_librtlsdr([(0, local_v4l)], env_override="/nonexistent/librtlsdr.so.2", loader=_fail_bad)

        # Discovery includes osmocom 2.0.x SONAME (librtlsdr.so.2) on Linux.
        import sys
        if sys.platform.startswith("linux"):
            from unittest import mock
            from falconsdr.sdr_backend import _discover_librtlsdr_candidates, _rtlsdr_lib_names
            self.assertIn("librtlsdr.so.2", _rtlsdr_lib_names())
            so2 = tmp / "librtlsdr.so.2"
            so2.write_bytes(b"\x7fELF Blog V4L")
            with mock.patch.dict(os.environ, {"LD_LIBRARY_PATH": str(tmp)}):
                found_paths = {os.path.realpath(str(p)) for _prio, p in _discover_librtlsdr_candidates(None)}
            self.assertIn(os.path.realpath(str(so2)), found_paths)

        # Same tier (both V4): system/local wins over pyrtlsdrlib.
        sys_v4 = tmp / "sys_2_0_1.so"
        sys_v4.write_bytes(b"\x7fELF RTLSDRBlog\x00Blog V4\x00")
        dll, picked = _select_librtlsdr([(2, pyrtl_v4), (1, sys_v4)], loader=lambda p: ("DLL", p))
        self.assertEqual(picked, str(sys_v4))

        # _CompatRtlSdrDll stubs optional dithering/gpio symbols, but does NOT fake bandwidth symbols
        # (so pyrtlsdr falls back cleanly to real rtlsdr_set_tuner_bandwidth on osmocom 2.0.x).
        from falconsdr.sdr_backend import _CompatRtlSdrDll
        class _MinimalDll:
            rtlsdr_open = staticmethod(lambda: 42)
        compat = _CompatRtlSdrDll(_MinimalDll())
        self.assertEqual(compat.rtlsdr_open(), 42)
        self.assertEqual(compat.rtlsdr_set_dithering(None, 1), 0)
        with self.assertRaises(AttributeError):
            _ = compat.rtlsdr_set_and_get_tuner_bandwidth
        with self.assertRaises(AttributeError):
            _ = compat.nonexistent_symbol

    def test_delete_models_rejects_traversal_and_empty_candidate_languages(self) -> None:
        from unittest import mock
        from falconsdr.playback import transcription_engine as te
        from falconsdr.playback import transcription_install as ti

        tmp = Path(tempfile.mkdtemp())
        cache = tmp / "hub"
        cache.mkdir()
        outside = tmp / "models--evil--escape"
        outside.mkdir()
        with mock.patch.object(ti, "_hf_cache_dir", lambda: cache):
            ti.delete_models(["..\\models--evil--escape", "../models--evil--escape"], lambda _: None)
        self.assertTrue(outside.exists())

        lang, prob = te._resolve_language("en", 0.9, [("en", 0.9)], [])
        self.assertEqual(lang, "en")
        self.assertAlmostEqual(prob, 0.9)

    def test_worker_import_local_metadata_accepts_relative_keys(self) -> None:
        from unittest import mock
        from falconsdr import worker as worker_mod
        from falconsdr.playback import favorites_store, quality_cache, transcription_cache

        tmp = Path(tempfile.mkdtemp())
        rec_dir = tmp / "recordings"
        sub = rec_dir / "2026-01-01"
        sub.mkdir(parents=True)
        wav = sub / "2026-01-01_12-00-00_121500.wav"
        wav.write_bytes(b"RIFF" + b"\x00" * 40)
        st = wav.stat()
        rel = "2026-01-01/2026-01-01_12-00-00_121500.wav"
        cache_key = f"{rel}|{st.st_size}|{st.st_mtime_ns}"

        w = worker_mod.Worker("http://127.0.0.1:8765", token="", local_root=rec_dir)
        sent = []
        w.api.get = lambda path, **kw: [{"id": rel, "size": st.st_size}]
        w.api.post = lambda path, data=None, **kw: sent.append((path, data)) or {"imported": 1}

        fake_tc = mock.MagicMock(_data={cache_key: {"text": "cleared to land", "language": "en", "status": "ok"}})
        fake_qc = mock.MagicMock(_data={cache_key: {"duration": 2.0, "snr": 15.0, "quality": 82.0}})
        fake_fav = mock.MagicMock(_keys={cache_key})
        with mock.patch.object(transcription_cache, "TranscriptionCache", lambda: fake_tc), \
             mock.patch.object(quality_cache, "QualityCache", lambda: fake_qc), \
             mock.patch.object(favorites_store, "FavoritesStore", lambda: fake_fav), \
             mock.patch.object(worker_mod, "_load_state", lambda: {}), \
             mock.patch.object(worker_mod, "_save_state", lambda _s: None):
            w._import_local_metadata(force=True)
        self.assertEqual(len(sent), 1)
        items = sent[0][1]["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], rel)
        self.assertEqual(items[0]["transcript"]["text"], "cleared to land")
        self.assertTrue(items[0]["favorite"])

    def test_http_ipv6_host_i18n_traversal_and_pl_po_no_duplicates(self) -> None:
        import re
        from collections import Counter
        from falconsdr.i18n import catalog_for
        from falconsdr.web.server import _host_without_port

        self.assertEqual(_host_without_port("[::1]:8765"), "[::1]")
        self.assertEqual(_host_without_port("[::1]"), "[::1]")
        self.assertEqual(_host_without_port("LocalHost:8765"), "localhost")
        self.assertEqual(catalog_for("../../etc/passwd"), {})

        po = (Path(__file__).resolve().parent.parent / "falconsdr" / "locale" / "pl.po").read_text(encoding="utf-8")
        msgids = [m for m in re.findall(r'^msgid "(.*)"$', po, re.M) if m]
        dups = {k: v for k, v in Counter(msgids).items() if v > 1}
        self.assertEqual(dups, {})


class ScannerSlotLifecycleTest(unittest.TestCase):
    def _engine(self):
        from falconsdr.models import Channel, Modulation
        from falconsdr.scanner_engine import ScannerEngine
        cfg = AppConfig()
        cfg.recording.output_dir = tempfile.mkdtemp(dir=_HOME)
        cfg.recording.enabled = True
        cfg.timing.linger_time_ms = 50
        cfg.trigger_level_dbfs = -50.0
        ch = Channel(freq_hz=130_875_000, name="Warszawa", modulation=Modulation.AM)
        ch2 = Channel(freq_hz=131_000_000, name="Image", modulation=Modulation.AM)
        engine = ScannerEngine(cfg, [ch, ch2], [])
        self.addCleanup(engine._slot_pool.shutdown, wait=True)
        self.addCleanup(lambda: [engine._close_slot(f) for f in list(engine._slots)])
        return engine

    def test_open_service_linger_and_close_slot(self) -> None:
        import numpy as np
        from falconsdr.channelizer import ScanWindow
        engine = self._engine()
        win = ScanWindow(center_hz=130_875_000, freqs=[130_875_000, 131_000_000])
        iq = np.zeros(1024, dtype=np.complex64)
        engine._open_slot(130_875_000, win, -30.0)
        self.assertIn(130_875_000, engine._slots)
        self.assertEqual(engine._primary_freq, 130_875_000)

        # Above trigger: slot stays open with no linger deadline
        with mock.patch("falconsdr.scanner_engine.channel_powers_from_spectrum", return_value={130_875_000: -25.0}):
            lvl = engine._service_active_slots(iq, None, 2_400_000.0, win)
        self.assertAlmostEqual(lvl, -25.0, delta=0.1)
        self.assertIsNone(engine._slots[130_875_000].linger_deadline)

        # Below trigger: starts linger timer, then closes once elapsed
        with mock.patch("falconsdr.scanner_engine.channel_powers_from_spectrum", return_value={130_875_000: -80.0}):
            engine._service_active_slots(iq, None, 2_400_000.0, win)
            self.assertIsNotNone(engine._slots[130_875_000].linger_deadline)
            engine._slots[130_875_000].linger_deadline = time.monotonic() - 1.0
            engine._service_active_slots(iq, None, 2_400_000.0, win)
        self.assertNotIn(130_875_000, engine._slots)
        self.assertIsNone(engine._primary_freq)

    def test_detect_reflections_closes_only_correlated_weaker_slot(self) -> None:
        from falconsdr.channelizer import ScanWindow
        engine = self._engine()
        win = ScanWindow(center_hz=130_875_000, freqs=[130_875_000, 131_000_000])
        engine._open_slot(130_875_000, win, -20.0)
        engine._open_slot(131_000_000, win, -35.0)
        strong = engine._slots[130_875_000]
        weak = engine._slots[131_000_000]
        wave = [-20.0 + (i % 5) * 2.0 for i in range(25)]
        strong.level_history.extend(wave)
        weak.level_history.extend([v - 15.0 for v in wave])
        engine._detect_reflections([(130_875_000, strong, -20.0, None), (131_000_000, weak, -35.0, None)])
        self.assertIn(130_875_000, engine._slots)
        self.assertNotIn(131_000_000, engine._slots)


class OrganizerTest(unittest.TestCase):
    def test_organize_moves_loose_files_and_handles_collisions(self) -> None:
        from falconsdr.playback.organizer import organize
        missing = Path(tempfile.mkdtemp(dir=_HOME)) / "nonexistent"
        self.assertEqual(organize(missing), [])

        root = Path(tempfile.mkdtemp(dir=_HOME))
        a = root / "2026-10-05_12-00-00_130875.wav"
        b = root / "2026-10-05_12-01-00_124625.mp3"
        skip = root / "notes.wav"
        existing = root / "2026-10-05" / a.name
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"ORIG")
        a.write_bytes(b"DUP")
        b.write_bytes(b"MP3")
        skip.write_bytes(b"SKIP")

        moved = organize(root)
        self.assertEqual(len(moved), 2)
        self.assertEqual(existing.read_bytes(), b"ORIG")
        self.assertTrue(skip.exists())
        self.assertTrue(any(p.name == "2026-10-05_12-00-00-000001_130875.wav" and p.read_bytes() == b"DUP" for p in moved))
        self.assertTrue((root / "2026-10-05" / b.name).exists())
        self.assertEqual(organize(root), [])  # idempotent


class BackupTest(unittest.TestCase):
    def setUp(self) -> None:
        from falconsdr import backup, military_presets
        from falconsdr.models import Channel, Modulation
        tmp = Path(tempfile.mkdtemp())
        self.tmp, self.backup = tmp, backup
        for target in (mock.patch.object(military_presets, "load_user_presets", lambda: []), mock.patch.object(military_presets, "load_hidden_builtin_ids", lambda: set()),
                       mock.patch.object(backup, "CONFIG_DIR", tmp)):
            target.start()
            self.addCleanup(target.stop)
        self.cfg = AppConfig()
        self.cfg.access_token = "PASSWORD"
        self.cfg.bands = [VfoRangeConfig(start_hz=126_800_000, stop_hz=126_800_000, ch833=True)]
        self.cfg.notify.channels = [{"id": "m", "type": "mqtt", "name": "mq", "enabled": True,
                                     "settings": {"host": "h", "port": 1883, "tls": False, "username": "u", "password": "SECRET", "topic": "t"}}]
        self.channels = [Channel(freq_hz=446_006_250, name="PMR", modulation=Modulation.NFM)]

    def _file(self, secrets: bool = False) -> dict:
        return json.loads(json.dumps(self.backup.export(self.cfg, self.channels, [], secrets)))

    def _parse(self, raw):
        from falconsdr.controller import channel_from_dict
        return self.backup.parse(raw, channel_from_dict)

    def test_everything_comes_back(self) -> None:
        data = self._file(secrets=True)
        got = self._parse(data)
        self.assertEqual(self.backup.adopt(got, AppConfig(), trusted=True), [])
        self.assertEqual((got.config.bands, got.channels, got.config.notify.channels), (self.cfg.bands, self.channels, self.cfg.notify.channels))
        self.assertEqual(got.config.access_token, "")             # this computer's own, never the file's

    def test_secrets_stay_out_unless_asked_for(self) -> None:
        self.assertNotIn("PASSWORD", json.dumps(self._file(secrets=True)))
        data = self._file()
        self.assertNotIn("SECRET", json.dumps(data))
        same = self._parse(data)
        self.assertEqual(self.backup.adopt(same, self.cfg, trusted=True), [])          # the same computer still has the key
        self.assertEqual(same.config.notify.channels[0]["settings"]["password"], "SECRET")
        other = self._parse(data)
        self.assertEqual(len(self.backup.adopt(other, AppConfig(), trusted=True)), 1)  # another one asks for it
        self.assertFalse(other.config.notify.channels[0]["enabled"])

    def test_a_command_line_needs_a_trusted_caller(self) -> None:
        data = self._file()
        data["config"]["addons"]["paths"] = {"rtl_433": "/tmp/evil"}
        got = self._parse(data)
        self.assertEqual(len(self.backup.adopt(got, self.cfg, trusted=False)), 1)
        self.assertEqual(got.config.addons.paths, {})

    def test_damaged_and_foreign_files_are_refused(self) -> None:
        good = self._file()
        bad = [None, [], {}, {**good, "app": "x"}, {**good, "format": 99}, {**good, "channels": [{}]}, {**good, "blacklist": None},
               {**good, "config": {"bands": [{"step_hz": 0}]}}, {**good, "config": {"timing": {"linger_time_ms": "x"}}},
               {**good, "config": {"notify": {"channels": [1]}}}, {**good, "config": {"trigger_level_dbfs": float("nan")}},
               {**good, "config": {"schedule": {"entries": [{"start": "9"}]}}}, {**good, "config": {"addons": {"options": {"cw": {"wpm": 999}}}}}]
        for raw in bad:
            with self.subTest(str(raw)[-80:]), self.assertRaises(ValueError):
                self._parse(raw)

    def test_controller_restore_preview_apply_and_guards(self) -> None:
        from falconsdr import controller as controller_mod
        from falconsdr.models import BlacklistEntry

        cfg = AppConfig()
        orig_out = str(self.tmp / "recs")
        cfg.recording.output_dir = orig_out
        ctl = controller_mod.Controller(cfg)
        self.addCleanup(ctl.stop)
        raw = self._file(secrets=False)
        raw["config"]["addons"]["paths"] = {"rtl_433": "/tmp/untrusted"}
        raw["blacklist"] = [{"freq_hz": 121_500_000, "margin_hz": 5000, "label": "Guard", "folder": "", "enabled": True}]

        preview = ctl.restore(raw, trusted=False, apply=False)
        self.assertIn("summary", preview)
        self.assertEqual(ctl.channels, [])  # preview did not mutate state

        real_mkdir = Path.mkdir
        foreign_out = str(self.tmp / "other_computer_disk")
        raw["config"]["recording"]["output_dir"] = foreign_out

        def fail_foreign(self_path, *args, **kwargs):
            if str(self_path) == foreign_out:
                raise OSError("missing disk")
            return real_mkdir(self_path, *args, **kwargs)

        with mock.patch.object(controller_mod.i18n, "set_language", lambda _l: None), \
                mock.patch.object(ctl.config, "save", lambda: None), \
                mock.patch.object(ctl.updates, "wake", lambda: None), \
                mock.patch.object(ctl.library, "rescan", lambda: None), \
                mock.patch.object(controller_mod.storage, "save_channels", lambda _c: None), \
                mock.patch.object(controller_mod.storage, "save_blacklist", lambda _b: None), \
                mock.patch.object(controller_mod.military_presets, "save_user_data", lambda _p, _h: None), \
                mock.patch.object(self.backup, "save_copy", lambda _d: None), \
                mock.patch.object(Path, "mkdir", fail_foreign):
            applied = ctl.restore(raw, trusted=False, apply=True)
        self.assertEqual(ctl.channels, self.channels)
        self.assertEqual(ctl.blacklist, [BlacklistEntry(freq_hz=121_500_000, margin_hz=5000, label="Guard")])
        self.assertEqual(ctl.config.addons.paths, {})
        self.assertEqual(ctl.config.recording.output_dir, orig_out)
        self.assertGreaterEqual(len(applied["notes"]), 2)

        with mock.patch.object(type(ctl.addons), "running_ids", new_callable=mock.PropertyMock, return_value=["rtl_433"]):
            with self.assertRaises(ValueError):
                ctl.restore(raw, trusted=True, apply=True)

    def test_a_file_of_another_version_is_read(self) -> None:
        data = self._file()
        data["config"]["from_the_future"] = {"x": 1}
        del data["config"]["schedule"]
        self.assertEqual(self._parse(data).config.schedule, AppConfig().schedule)

    def test_copies_before_a_restore_are_few_and_private(self) -> None:
        import stat
        for i in range(8):
            self.backup.save_copy({"n": i})
        files = sorted((self.tmp / "backups").glob("*.json"))
        self.assertEqual([json.loads(f.read_text())["n"] for f in files], [3, 4, 5, 6, 7])
        if sys.platform != "win32":
            self.assertEqual(stat.S_IMODE(files[0].stat().st_mode), 0o600)


class ShownFrequencyTest(unittest.TestCase):
    def test_typed_frequencies_are_shown_as_typed(self) -> None:
        from falconsdr.models import fmt_channel, set_ch833
        self.addCleanup(set_ch833, set())
        set_ch833(set())
        self.assertEqual([fmt_channel(f) for f in (126_800_000, 446_006_250, 145_500_000, 14_099_300)], ["126.800", "446.00625", "145.500", "14.0993"])
        set_ch833({126_800_000})
        self.assertEqual(fmt_channel(126_800_000), "126.805")
        # config.airband_names "833": what nobody typed gets the name pilots say, 130.875 (typed) and the guard keep theirs
        set_ch833([], keep_25=[130_875_000])
        self.assertEqual([fmt_channel(f) for f in (126_800_000, 130_875_000, 121_500_000, 145_500_000)], ["126.805", "130.875", "121.500", "145.500"])


class Discussion16FeaturesTest(unittest.TestCase):
    def test_favorites_survive_mtime_shift_legacy_paths_and_initial_rescan(self) -> None:
        from falconsdr.playback.favorites_store import FavoritesStore
        from falconsdr.playback.index import Library

        tmp = Path(tempfile.mkdtemp())
        root = tmp / "recordings"
        rel = "2026-08-15/2026-08-15_17-49-21_131900.wav"
        _wav(root, rel)
        fav_file = tmp / "favorites.json"

        # Simulate an old Windows/Linux absolute key with a completely different mtime and size.
        legacy_key = r"C:\Users\alice\SmartScanATC\recordings\2026-08-15\2026-08-15_17-49-21_131900.wav|999|1700000000"
        other_key = "2026-08-16/2026-08-16_09-00-00_121500.wav|123|1700000001"
        store = FavoritesStore(fav_file)
        store._keys = {legacy_key, other_key}
        store._rebuild_index()
        store._changed = True
        store.save()

        cfg = AppConfig()
        cfg.recording.output_dir = str(root)
        lib = Library(cfg, lambda: set(), lambda: {})
        lib.favorites = FavoritesStore(fav_file)
        lib._migrate_keys()
        lib.rescan()

        rec = lib.get(rel)
        self.assertIsNotNone(rec)
        self.assertTrue(rec.is_favorite)
        # Key was upgraded to the current file's key, and the unmatched star was NOT wiped on initial startup rescan.
        self.assertIn(rec.key, lib.favorites._keys)
        self.assertNotIn(legacy_key, lib.favorites._keys)
        self.assertIn(other_key, lib.favorites._keys)

        # Unstarring removes the entry cleanly.
        lib.set_favorite([rel], False)
        self.assertFalse(lib.get(rel).is_favorite)
        self.assertFalse(lib.favorites.is_favorite(rec.key))

    def test_quality_analysis_rewards_continuous_voice_and_penalizes_static_clicks(self) -> None:
        import wave
        import numpy as np
        from falconsdr.playback import audio_analysis as aa

        tmp = Path(tempfile.mkdtemp())
        fs = 12500
        t = np.arange(fs * 2) / fs

        # 1. Continuous clean voice-band signal (no quiet pause -> envelope SNR alone was ~0 dB).
        voice = (0.35 * np.sin(2 * np.pi * 650 * t) + 0.25 * np.sin(2 * np.pi * 1350 * t)) * 32767
        voice_wav = tmp / "voice.wav"
        with wave.open(str(voice_wav), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(fs)
            w.writeframes(voice.astype("<i2").tobytes())

        # 2. Broadband white static with a single loud squelch click (envelope SNR alone scored high).
        rng = np.random.default_rng(42)
        static = rng.normal(0, 1200, fs * 2)
        static[fs:fs + 2500] = rng.normal(0, 14000, 2500)
        static_wav = tmp / "static.wav"
        with wave.open(str(static_wav), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(fs)
            w.writeframes(np.clip(static, -32768, 32767).astype("<i2").tobytes())

        qv = aa.analyze_wav(voice_wav)
        qs = aa.analyze_wav(static_wav)
        self.assertGreater(qv.quality_score, 70.0)
        self.assertLess(qs.quality_score, 30.0)
        self.assertGreater(qv.quality_score, qs.quality_score + 40.0)

    def test_channel_overrides_csv_roundtrip_and_engine_precedence(self) -> None:
        from falconsdr.config import VfoRangeConfig
        from falconsdr.models import Channel, Modulation
        from falconsdr.scanner_engine import ScannerEngine
        from falconsdr.channelizer import ScanWindow

        ch_custom = Channel(
            freq_hz=145_500_000, name="Repeater", modulation=Modulation.NFM,
            enabled=True, folder="Ham", weight=2.0,
            bandwidth_hz=12_500, trigger_level_dbfs=-35.0,
            squelch_enabled=True, squelch_offset_db=-6.0,
            linger_time_ms=2500, noise_reduction_enabled=False, noise_reduction_strength=0.4,
        )
        ch_plain = Channel(freq_hz=121_500_000, name="Guard", modulation=Modulation.AM)
        # Backward compat with old 7-column CSV row (no overrides column).
        old_row = ["118100000", "Tower", "AM", "1", "", "0.0", "0"]
        parsed_old = Channel.from_row(old_row)
        self.assertFalse(parsed_old.has_overrides)
        self.assertIsNone(parsed_old.bandwidth_hz)

        # Round-trip custom + plain channel via to_row / from_row.
        rt = Channel.from_row(ch_custom.to_row())
        self.assertEqual(rt, ch_custom)
        self.assertTrue(rt.has_overrides)
        self.assertEqual(Channel.from_row(ch_plain.to_row()), ch_plain)

        # Engine precedence: Channel override -> Band override -> Global config.
        cfg = AppConfig()
        cfg.trigger_level_dbfs = -50.0
        cfg.squelch_enabled = False
        cfg.squelch_offset_db = -10.0
        cfg.timing.linger_time_ms = 5000
        cfg.noise_reduction.enabled = True
        cfg.noise_reduction.strength = 0.8
        cfg.bands = [VfoRangeConfig(
            start_hz=144_000_000, stop_hz=146_000_000, step_hz=25_000,
            trigger_level_dbfs=-42.0, linger_time_ms=4000,
        )]
        eng = ScannerEngine(cfg, [ch_custom, ch_plain], [])
        eng._rebuild_windows()
        win = ScanWindow(center_hz=145_000_000, freqs=[145_500_000, 145_000_000], band=cfg.bands[0])

        self.assertEqual(eng._channel_bw_map[145_500_000], 12_500.0)
        self.assertEqual(eng._effective_trigger_dbfs(win, 145_500_000), -35.0)
        self.assertEqual(eng._effective_trigger_dbfs(win, 145_000_000), -42.0)
        self.assertEqual(eng._effective_trigger_dbfs(None, 121_500_000), -50.0)
        self.assertEqual(eng._effective_squelch_dbfs(win, 145_500_000), -41.0)
        self.assertIsNone(eng._effective_squelch_dbfs(win, 145_000_000))
        self.assertEqual(eng._effective_linger_time_ms(win, 145_500_000), 2500)
        self.assertEqual(eng._effective_linger_time_ms(win, 145_000_000), 4000)
        self.assertEqual(eng._effective_noise_reduction(win, 145_500_000), (False, 0.4))
        self.assertEqual(eng._effective_noise_reduction(win, 145_000_000), (True, 0.8))

    def test_antenna_partitioning_and_switching(self) -> None:
        from unittest import mock
        from falconsdr.config import VfoRangeConfig
        from falconsdr.scanner_engine import ScannerEngine

        cfg = AppConfig()
        cfg.memory_list_enabled = False
        cfg.bands = [
            VfoRangeConfig(start_hz=118_000_000, stop_hz=118_500_000, step_hz=25_000, label="Air", antenna="Antenna A"),
            VfoRangeConfig(start_hz=118_600_000, stop_hz=119_000_000, step_hz=25_000, label="Air2", antenna="Antenna B"),
        ]
        eng = ScannerEngine(cfg, [], [])
        eng._rebuild_windows()
        # Even though both bands fit inside one 2.4 MHz window, different antennas must stay in separate windows.
        windows = eng._default_lane.windows
        self.assertEqual(len(windows), 2)
        self.assertEqual({w.antenna for w in windows}, {"Antenna A", "Antenna B"})

        fake_backend = mock.MagicMock()
        eng._backend = fake_backend
        eng._default_antenna = "Antenna A"
        eng._applied_antenna = "Antenna A"
        w_b = next(w for w in windows if w.antenna == "Antenna B")
        eng._maybe_apply_antenna(w_b)
        fake_backend.set_antenna.assert_called_once_with("Antenna B")
        self.assertEqual(eng._applied_antenna, "Antenna B")
        # Calling again on the same antenna is a no-op.
        eng._maybe_apply_antenna(w_b)
        self.assertEqual(fake_backend.set_antenna.call_count, 1)

    def test_controller_caches_device_enumeration_and_library_caches_facets_and_stats(self) -> None:
        from unittest import mock
        from falconsdr import controller as ctl
        from falconsdr.playback.index import Library

        tmp = Path(tempfile.mkdtemp())
        cfg = AppConfig()
        cfg.recording.output_dir = str(tmp / "rec")
        with mock.patch.object(ctl, "enumerate_devices", return_value=[]) as enum_mock, \
             mock.patch.object(ctl.sdr_native, "usb_receivers_seen", return_value=[]):
            c = ctl.Controller(cfg)
            c.settings()
            c.settings()
            self.assertEqual(enum_mock.call_count, 1)
            c.settings(refresh_devices=True)
            self.assertEqual(enum_mock.call_count, 2)

        root = tmp / "rec"
        rel1 = "2026-08-15/2026-08-15_12-00-00_121500.wav"
        rel2 = "2026-08-15/2026-08-15_12-01-00_131400.wav"
        _wav(root, rel1)
        lib = Library(cfg, lambda: set(), lambda: {})
        lib.rescan()
        f1 = lib.facets()
        f2 = lib.facets()
        self.assertIs(f1, f2)
        s1 = lib.stats()
        s2 = lib.stats()
        self.assertIs(s1, s2)
        self.assertEqual(s1["summary"]["count"], 1)

        # Mutation invalidates caches immediately.
        _wav(root, rel2)
        lib.add_file(root / rel2)
        s3 = lib.stats()
        self.assertIsNot(s3, s1)
        self.assertEqual(s3["summary"]["count"], 2)
        lib.set_favorite([rel1], True)
        f3 = lib.facets()
        self.assertIsNot(f3, f1)
        self.assertEqual(f3["favorites"], 1)

        # Removing the recordings root must invalidate facets/stats caches.
        import shutil
        shutil.rmtree(root)
        lib.rescan()
        self.assertEqual(lib.facets()["total"], 0)
        self.assertEqual(lib.stats()["summary"]["count"], 0)

    def test_antenna_switch_latches_failed_port_and_logs_once(self) -> None:
        from types import SimpleNamespace
        from falconsdr.channelizer import ScanWindow
        from falconsdr.config import AppConfig, VfoRangeConfig
        from falconsdr.scanner_engine import ScannerEngine

        calls = []
        logs = []

        class FakeBackend:
            def set_antenna(self, name: str) -> None:
                calls.append(name)
                if name == "BAD_PORT":
                    raise RuntimeError("no such port")

        cfg = AppConfig()
        eng = ScannerEngine(cfg, [], [])
        eng._backend = FakeBackend()
        eng._default_antenna = "ANT_A"
        eng._applied_antenna = "ANT_A"
        eng.signals.log.connect(logs.append)

        win_b = ScanWindow(center_hz=125_000_000, freqs=[125_000_000], band=VfoRangeConfig(antenna="ANT_B"), antenna="ANT_B")
        eng._maybe_apply_antenna(win_b)
        eng._maybe_apply_antenna(win_b)
        self.assertEqual(calls, ["ANT_B"])
        self.assertEqual(eng._applied_antenna, "ANT_B")

        win_bad = ScanWindow(center_hz=125_000_000, freqs=[125_000_000], band=VfoRangeConfig(antenna="BAD_PORT"), antenna="BAD_PORT")
        eng._maybe_apply_antenna(win_bad)
        eng._maybe_apply_antenna(win_bad)
        eng._maybe_apply_antenna(win_bad)
        # Must fail once and log once, not hammer set_antenna every 30 ms tick.
        self.assertEqual(calls, ["ANT_B", "BAD_PORT"])
        self.assertEqual(len(logs), 1)
        self.assertIn("BAD_PORT", logs[0])

class QualityScoreTest(_LibCase):
    FS = 12500

    def _write(self, name: str, samples) -> Path:
        import wave
        import numpy as np
        path = self.root / "2026-01-01" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(self.FS)
            w.writeframes(np.clip(samples, -32768, 32767).astype("<i2").tobytes())
        return path

    def test_a_loud_wideband_data_burst_does_not_score_like_speech(self) -> None:
        """A clean, loud, flat-spectrum burst between quiet gaps (a data transmission's buzz) has a high envelope SNR."""
        import numpy as np
        from falconsdr.playback import audio_analysis as aa
        rng = np.random.default_rng(7)
        x = rng.normal(0, 60, self.FS * 3)
        x[self.FS // 2:self.FS * 2] = rng.normal(0, 6000, self.FS * 3 // 2)
        path = self._write("2026-01-01_00-00-00_136975.wav", x)
        quality = aa.analyze_wav(path)
        self.assertGreater(quality.snr_db, 25.0)           # the old score would have rewarded exactly this
        self.assertLess(quality.speech_prob, 0.25)
        self.assertLess(quality.quality_score, 30.0)

    def test_results_of_an_older_scoring_version_are_measured_again_newest_first(self) -> None:
        import numpy as np
        from falconsdr.playback import audio_analysis as aa
        from falconsdr.playback.models import QualityMetrics
        t = np.arange(self.FS * 2) / self.FS
        voice = (0.3 * np.sin(2 * np.pi * 650 * t) + 0.2 * np.sin(2 * np.pi * 1350 * t)) * 32767
        for name in ("2026-01-01_00-00-01_131000.wav", "2026-01-01_00-00-02_132000.wav"):
            self._write(name, voice)
        self.lib.rescan()
        recs = list(self.lib._recs.values())
        for rec in recs:                                    # what an old cache holds: a score and no version
            rec.quality = QualityMetrics(10, 100, 20, 0, 12.0, 2.0)
        self.lib._analyze_some(budget_s=30)
        for rec in recs:
            self.assertEqual(rec.quality.version, aa.ANALYSIS_VERSION)
            self.assertGreater(rec.quality.quality_score, 50.0)
            self.assertEqual(self.lib.quality.get(rec.key).version, aa.ANALYSIS_VERSION)
        before = [r.quality for r in recs]
        self.lib._analyze_some(budget_s=30)                 # current results are left alone
        self.assertEqual([r.quality for r in recs], before)


class WideFmTest(unittest.TestCase):
    """FM (wide): discriminated at 25 kS/s behind a 16 kHz channel filter, so +/-5 kHz deviation (amateur, GMRS,
    marine) is not cut by NFM's 12.5 kS/s decimation; narrowband signals come out the same as NFM."""
    FS, BLK, AUDIO = 600_000, 18_000, 12500

    def _demod(self, mod, dev, secs=2.0, tone=1000.0, offset=5000.0, interferer=None):
        import numpy as np
        from falconsdr.dsp import Demodulator
        rng = np.random.default_rng(1)
        n = int(self.FS * secs) // self.BLK * self.BLK
        t = np.arange(n) / self.FS
        iq = 0.3 * np.exp(1j * (2 * np.pi * offset * t + (dev / tone) * np.sin(2 * np.pi * tone * t)))
        if interferer is not None:                          # (offset from the wanted carrier in Hz, amplitude)
            df, amp = interferer
            iq = iq + amp * np.exp(1j * (2 * np.pi * (offset + df) * t + (2500 / 700.0) * np.sin(2 * np.pi * 700.0 * t)))
        iq = (iq + 0.002 * (rng.standard_normal(n) + 1j * rng.standard_normal(n))).astype(np.complex64)
        d = Demodulator(self.FS, self.AUDIO)
        out = np.concatenate([d.demod(iq[i:i + self.BLK], mod, offset) for i in range(0, n, self.BLK)])
        return out[self.AUDIO // 2:]                        # skip the AGC settling

    @staticmethod
    def _thd(audio, tone=1000.0, rate=12500):
        import numpy as np
        spec = np.abs(np.fft.rfft(audio * np.hanning(audio.size))) ** 2
        f = np.fft.rfftfreq(audio.size, 1 / rate)
        band = lambda c: spec[np.abs(f - c) < 25].sum()
        return float(100 * np.sqrt(sum(band(k * tone) for k in range(2, 6)) / band(tone)))

    def test_wide_deviation_is_not_distorted(self) -> None:
        from falconsdr.models import Modulation
        nfm, fm = self._thd(self._demod(Modulation.NFM, 5000)), self._thd(self._demod(Modulation.FM, 5000))
        self.assertLess(fm, 1.0, (nfm, fm))
        self.assertGreater(nfm, 2 * fm, (nfm, fm))          # the case FM exists for

    def test_narrowband_sounds_the_same_as_nfm(self) -> None:
        import numpy as np
        from falconsdr.models import Modulation
        a, b = self._demod(Modulation.NFM, 2500), self._demod(Modulation.FM, 2500)
        self.assertLess(self._thd(b), 1.0)
        rms = lambda x: 20 * np.log10(np.sqrt(np.mean(x ** 2)))
        self.assertLess(abs(rms(a) - rms(b)), 1.0, (rms(a), rms(b)))   # same level after the AGC

    def test_a_channel_two_steps_away_stays_out(self) -> None:
        """A neighbour 25 kHz away, 10 dB stronger, must not capture the discriminator."""
        from falconsdr.models import Modulation
        clean = self._thd(self._demod(Modulation.FM, 5000))
        with_neighbour = self._thd(self._demod(Modulation.FM, 5000, interferer=(25_000, 0.95)))
        self.assertLess(with_neighbour, max(2.0, 3 * clean), (clean, with_neighbour))

    def test_silence_reset_and_switching_modulation_stay_finite(self) -> None:
        import numpy as np
        from falconsdr.dsp import Demodulator
        from falconsdr.models import Modulation
        d = Demodulator(2_400_000, 12_500)
        for mod in (Modulation.FM, Modulation.AM, Modulation.FM, Modulation.NFM, Modulation.FM):
            out = d.demod(np.zeros(8192, dtype=np.complex64), mod, 5000.0)
            self.assertTrue(np.all(np.isfinite(out)))
        d.reset()
        self.assertTrue(np.all(np.isfinite(d.demod(np.zeros(8192, dtype=np.complex64), Modulation.FM, 0.0))))

    def test_a_strong_neighbour_15_khz_away_does_no_worse_than_nfm(self) -> None:
        """US 2 m spacing: a neighbour 20 dB stronger must not hurt FM more than NFM (the filter cutoff trade-off)."""
        import numpy as np
        from falconsdr.models import Modulation

        def sinad(audio, tone=1000.0, rate=12500):
            spec = np.abs(np.fft.rfft(audio * np.hanning(audio.size))) ** 2
            f = np.fft.rfftfreq(audio.size, 1 / rate)
            fund = spec[np.abs(f - tone) < 25].sum()
            return float(10 * np.log10(fund / (spec[(f > 100) & (f < 3500)].sum() - fund)))
        nb = (15_000, 10.0)                                  # +20 dB
        nfm, fm = sinad(self._demod(Modulation.NFM, 5000, interferer=nb)), sinad(self._demod(Modulation.FM, 5000, interferer=nb))
        self.assertGreaterEqual(fm, nfm - 1.0, (nfm, fm))

    def test_switching_between_wfm_and_fm_keeps_block_lengths(self) -> None:
        """WFM and FM resample their audio from different rates: they must not share one resampler."""
        import numpy as np
        from falconsdr.dsp import Demodulator
        from falconsdr.models import Modulation
        fs, blk = 2_400_000, 72_000                          # 30 ms -> 375 audio samples
        iq = (0.3 * np.exp(1j * 2 * np.pi * 5000 * np.arange(blk * 8) / fs)).astype(np.complex64)
        d = Demodulator(fs, 12_500)
        lengths = [d.demod(iq[i * blk:(i + 1) * blk], mod, 5000.0).size
                   for i, mod in enumerate((Modulation.WFM,) * 2 + (Modulation.FM,) * 3 + (Modulation.WFM,) * 3)]
        # The first block after a switch is a little short while that resampler fills (as for any modulation change);
        # a shared resampler gave 47 or 3000 samples per block.
        self.assertTrue(all(abs(n - 375) <= 25 for n in lengths), lengths)
        self.assertTrue(all(abs(n - 375) <= 2 for n in lengths[3:5] + lengths[6:]), lengths)

    def test_a_tiny_block_returns_empty_audio(self) -> None:
        import numpy as np
        from falconsdr.dsp import Demodulator
        from falconsdr.models import Modulation
        d = Demodulator(2_400_000, 12_500)
        for n in (1, 50, 72_000, 1):
            out = d.demod(np.ones(n, dtype=np.complex64), Modulation.FM, 0.0)
            self.assertTrue(np.all(np.isfinite(out)))


class SpyServerTest(unittest.TestCase):
    """SpyServerBackend against a fake local TCP SpyServer."""

    def _start_server(self, msg_type: int = 102, mflags: int = 0, payload_samples=None):
        import socket
        import struct
        import threading

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        cmds: list[tuple[int, bytes]] = []
        stop = threading.Event()

        def _recv_exact(conn, n):
            buf = bytearray()
            while len(buf) < n:
                chunk = conn.recv(n - len(buf))
                if not chunk:
                    raise EOFError
                buf.extend(chunk)
            return bytes(buf)

        def _send_msg(conn, mtype, flags, seq, body):
            hdr = struct.pack("<5I", (2 << 24) | 1700, (flags << 16) | mtype, 1, seq, len(body))
            conn.sendall(hdr + body)

        def _serve():
            try:
                srv.settimeout(5.0)
                conn, _ = srv.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(2.0)
                seq = 0
                streaming = False
                try:
                    while not stop.is_set():
                        conn.settimeout(0.05)
                        try:
                            ch = _recv_exact(conn, 8)
                            ctype, clen = struct.unpack("<II", ch)
                            cbody = _recv_exact(conn, clen) if clen else b""
                            cmds.append((ctype, cbody))
                            if ctype == 0:   # HELLO -> DEVICE_INFO (Airspy R2: 10 MS/s, 8 decimation stages, max_gain=21)
                                info = struct.pack("<12I", 1, 0x1234, 10_000_000, 8_000_000, 8, 22,
                                                   21, 24_000_000, 1_750_000_000, 12, 0, 0)
                                _send_msg(conn, 0, 0, seq, info)
                                seq += 1
                            elif ctype == 2 and len(cbody) >= 8:
                                setting, val = struct.unpack("<II", cbody[:8])
                                if setting == 1:
                                    streaming = bool(val)
                        except socket.timeout:
                            pass
                        if streaming:
                            if payload_samples is not None:
                                body = payload_samples
                            elif msg_type == 100:     # UINT8_IQ
                                body = bytes([192, 64] * 256)
                            elif msg_type == 101:     # INT16_IQ
                                body = struct.pack("<512h", *([16384, -16384] * 256))
                            else:                     # FLOAT_IQ (103)
                                body = struct.pack("<512f", *([0.5, -0.25] * 256))
                            _send_msg(conn, msg_type, mflags, seq, body)
                            seq += 1
                            time.sleep(0.01)
                except (EOFError, OSError):
                    pass

        t = threading.Thread(target=_serve, daemon=True)
        t.start()
        return port, cmds, stop, srv, t

    def test_args_validation(self) -> None:
        from falconsdr.sdr_backend import parse_spyserver_args
        self.assertEqual(parse_spyserver_args("192.168.1.5"), ("192.168.1.5", 5555))
        self.assertEqual(parse_spyserver_args("sdr.local:6000"), ("sdr.local", 6000))
        self.assertEqual(parse_spyserver_args("host=192.168.1.5"), ("192.168.1.5", 5555))
        self.assertEqual(parse_spyserver_args("host=sdr.local,port=6000"), ("sdr.local", 6000))
        for bad in ("", "port=5555", "host=x,port=0", "host=x,port=70000", "host=x,port=nope", "x:0", "x:99999"):
            with self.assertRaises(RuntimeError, msg=bad):
                parse_spyserver_args(bad)

    def test_handshake_decimation_int16_gain_and_retune(self) -> None:
        import struct
        import numpy as np
        from falconsdr.sdr_backend import SpyServerBackend, open_real_backend
        port, cmds, stop, srv, t = self._start_server(msg_type=101, mflags=20)   # +20 dB server digital gain -> /10
        try:
            b = open_real_backend("spyserver", f"host=127.0.0.1,port={port}", 2_400_000.0, "manual", 15.0)
            self.assertIsInstance(b, SpyServerBackend)
            # 10 MS/s / 2^2 = 2.5 MS/s is closest to 2.4 MS/s
            self.assertEqual(b.sample_rate, 2_500_000.0)
            self.assertEqual(b.gain_range_db, (0.0, 21.0))
            iq = b.read(128)
            self.assertEqual((iq.dtype, iq.size), (np.complex64, 128))
            # (16384 / 32768) / 10^(20/20) = 0.5 / 10 = 0.05
            self.assertAlmostEqual(float(iq[0].real), 0.05, places=4)
            self.assertAlmostEqual(float(iq[0].imag), -0.05, places=4)
            b.set_frequency(121_500_000)
            b.set_gain("manual", 12.0)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not any(
                ctype == 2 and len(body) >= 8 and struct.unpack("<II", body[:8]) == (2, 12) for ctype, body in cmds
            ):
                time.sleep(0.02)
            b.close()
        finally:
            stop.set()
            srv.close()
            t.join(timeout=2.0)
        settings = [struct.unpack("<II", body[:8]) for ctype, body in cmds if ctype == 2 and len(body) >= 8]
        self.assertIn((101, 121_500_000), settings)   # IQ_FREQUENCY
        self.assertIn((2, 12), settings)              # GAIN

    def test_uint8_and_float_iq_formats(self) -> None:
        import numpy as np
        from falconsdr.sdr_backend import SpyServerBackend
        for mtype, expected_re, expected_im in ((100, (192 - 128) / 128.0, (64 - 128) / 128.0), (103, 0.5, -0.25)):
            port, _cmds, stop, srv, t = self._start_server(msg_type=mtype, mflags=0)
            try:
                b = SpyServerBackend(f"host=127.0.0.1,port={port}", 2_500_000.0, "manual", 10.0)
                iq = b.read(64)
                self.assertEqual(iq.dtype, np.complex64)
                self.assertAlmostEqual(float(iq[0].real), expected_re, places=4)
                self.assertAlmostEqual(float(iq[0].imag), expected_im, places=4)
                b.close()
            finally:
                stop.set()
                srv.close()
                t.join(timeout=2.0)


class ExtendedNativeSdrTest(unittest.TestCase):
    """Mocked-ctypes verification for Airspy HF+, HydraSDR RFOne, bladeRF and PlutoSDR native backends."""

    def test_airspyhf_backend_opens_maps_gain_and_streams_cf32(self) -> None:
        import ctypes
        from unittest import mock
        import numpy as np
        from falconsdr import sdr_native

        calls: list[tuple] = []
        class _Lib:
            cb = None
            def __getattr__(self, name):
                def fn(*args):
                    calls.append((name, *[getattr(a, "value", a) for a in args[1:]]))
                    if name in ("airspyhf_open", "airspyhf_open_sn"):
                        args[0]._obj.value = 11
                    elif name == "airspyhf_get_samplerates":
                        if args[2] == 0:
                            args[1]._obj.value = 2
                        else:
                            args[1][0], args[1][1] = 768_000, 384_000
                    elif name == "airspyhf_start":
                        _Lib.cb = args[1]
                    return 0
                return fn

        lib = _Lib()
        with mock.patch.object(sdr_native, "airspyhf_library", lambda: lib), \
                mock.patch.object(sdr_native.SoapyBackend, "_wait_for_reopen_cooldown", staticmethod(lambda: None)), \
                mock.patch.object(sdr_native.SoapyBackend, "_record_close_time", staticmethod(lambda: None)):
            b = sdr_native.AirspyHfBackend("", 768_000.0, "manual", 30.0)
            self.assertEqual(b.sample_rate, 768_000.0)
            self.assertIn(("airspyhf_set_hf_agc", 0), calls)
            self.assertIn(("airspyhf_set_hf_lna", 0), calls)
            self.assertIn(("airspyhf_set_hf_att", 3), calls)
            arr = np.array([0.25, -0.5, 0.75, -0.125], dtype=np.float32)
            xfer = sdr_native._AirspyHfTransfer(
                device=11, samples=arr.ctypes.data, sample_count=2, dropped_samples=0, ctx=0,
            )
            _Lib.cb(ctypes.byref(xfer))
            iq = b.read(2)
            self.assertAlmostEqual(float(iq[0].real), 0.25, places=5)
            self.assertAlmostEqual(float(iq[0].imag), -0.5, places=5)
            b.set_gain("manual", 54.0)
            self.assertIn(("airspyhf_set_hf_lna", 1), calls)
            b.set_gain("auto", 0.0)
            self.assertIn(("airspyhf_set_hf_agc", 1), calls)
            b.close()

    def test_hydrasdr_backend_opens_and_streams_float32(self) -> None:
        import ctypes
        from unittest import mock
        import numpy as np
        from falconsdr import sdr_native

        calls: list[tuple] = []
        class _Lib:
            cb = None
            def __getattr__(self, name):
                def fn(*args):
                    calls.append((name, *[getattr(a, "value", a) for a in args[1:]]))
                    if name in ("hydrasdr_open", "hydrasdr_open_sn"):
                        args[0]._obj.value = 22
                    elif name == "hydrasdr_get_samplerates":
                        if args[2] == 0:
                            args[1]._obj.value = 2
                        else:
                            args[1][0], args[1][1] = 10_000_000, 2_500_000
                    elif name == "hydrasdr_start_rx":
                        _Lib.cb = args[1]
                    return 0
                return fn

        lib = _Lib()
        with mock.patch.object(sdr_native, "hydrasdr_library", lambda: lib), \
                mock.patch.object(sdr_native.SoapyBackend, "_wait_for_reopen_cooldown", staticmethod(lambda: None)), \
                mock.patch.object(sdr_native.SoapyBackend, "_record_close_time", staticmethod(lambda: None)):
            b = sdr_native.HydraSdrBackend("", 2_500_000.0, "manual", 14.0)
            self.assertEqual(b.sample_rate, 2_500_000.0)
            self.assertIn(("hydrasdr_set_rf_bias", 0), calls)
            self.assertIn(("hydrasdr_set_sensitivity_gain", 14), calls)
            arr = np.array([0.5, 0.25, -0.5, 0.0], dtype=np.float32)
            xfer = sdr_native._HydraSdrTransfer(
                device=22, ctx=0, samples=arr.ctypes.data, sample_count=2, dropped_samples=0, sample_type=0,
            )
            _Lib.cb(ctypes.byref(xfer))
            iq = b.read(2)
            self.assertAlmostEqual(float(iq[0].real), 0.5, places=5)
            self.assertAlmostEqual(float(iq[1].real), -0.5, places=5)
            b.close()

    def test_bladerf_backend_scales_sc16_q11_and_sets_gain(self) -> None:
        import ctypes
        from unittest import mock
        import numpy as np
        from falconsdr import sdr_native

        calls: list[tuple] = []
        class _Lib:
            def __getattr__(self, name):
                def fn(*args):
                    calls.append((name, *[getattr(a, "value", a) for a in args[1:]]))
                    if name == "bladerf_open":
                        args[0]._obj.value = 33
                    elif name == "bladerf_set_sample_rate":
                        args[3]._obj.value = int(getattr(args[2], "value", args[2]))
                    elif name == "bladerf_sync_rx":
                        n = int(getattr(args[2], "value", args[2]))
                        buf = (ctypes.c_int16 * (n * 2)).from_address(getattr(args[1], "value", args[1]))
                        for i in range(n):
                            buf[2 * i] = 1024       # 1024 / 2048 = 0.5
                            buf[2 * i + 1] = -512   # -512 / 2048 = -0.25
                    return 0
                return fn

        lib = _Lib()
        with mock.patch.object(sdr_native, "bladerf_library", lambda: lib), \
                mock.patch.object(sdr_native.SoapyBackend, "_wait_for_reopen_cooldown", staticmethod(lambda: None)), \
                mock.patch.object(sdr_native.SoapyBackend, "_record_close_time", staticmethod(lambda: None)):
            b = sdr_native.BladeRfBackend("", 2_400_000.0, "manual", 40.0)
            iq = b.read(16)
            self.assertEqual((iq.dtype, iq.size), (np.complex64, 16))
            self.assertAlmostEqual(float(iq[0].real), 0.5, places=5)
            self.assertAlmostEqual(float(iq[0].imag), -0.25, places=5)
            self.assertIn(("bladerf_set_gain", 0, 40), calls)
            b.set_gain("auto", 0.0)
            self.assertIn(("bladerf_set_gain_mode", 0, sdr_native._BLADERF_GAIN_DEFAULT), calls)
            b.close()

    def test_plutosdr_backend_scales_12bit_and_guards_libiio_v1(self) -> None:
        import ctypes
        from unittest import mock
        import numpy as np
        from falconsdr import sdr_native

        raw = np.array([1024, -1024, 512, 0] * 4, dtype=np.int16)
        raw_ptr = raw.ctypes.data

        class _Lib:
            def iio_create_context_from_uri(self, uri): return 100
            def iio_context_find_device(self, ctx, name): return 200 if name == b"ad9361-phy" else 300
            def iio_device_find_channel(self, dev, name, output): return 400
            def iio_channel_attr_write_longlong(self, ch, attr, val): return 0
            def iio_channel_attr_write_double(self, ch, attr, val): return 0
            def iio_channel_attr_write_bool(self, ch, attr, val): return 0
            def iio_channel_attr_write(self, ch, attr, val): return 0
            def iio_channel_enable(self, ch): pass
            def iio_channel_disable(self, ch): pass
            def iio_device_create_buffer(self, dev, count, cyclic): return 500
            def iio_buffer_refill(self, buf): return raw.nbytes
            def iio_buffer_first(self, buf, ch): return raw_ptr
            def iio_buffer_destroy(self, buf): pass
            def iio_context_destroy(self, ctx): pass

        lib = _Lib()
        with mock.patch.object(sdr_native, "iio_library", lambda: lib), \
                mock.patch.object(sdr_native.SoapyBackend, "_wait_for_reopen_cooldown", staticmethod(lambda: None)), \
                mock.patch.object(sdr_native.SoapyBackend, "_record_close_time", staticmethod(lambda: None)):
            b = sdr_native.PlutoSdrBackend("uri=ip:192.168.2.1", 2_400_000.0, "manual", 35.0)
            iq = b.read(8)
            self.assertEqual((iq.dtype, iq.size), (np.complex64, 8))
            self.assertAlmostEqual(float(iq[0].real), 0.5, places=5)
            self.assertAlmostEqual(float(iq[0].imag), -0.5, places=5)
            b.close()

        # libiio 1.x lacks iio_create_context_from_uri -> iio_library() must safely return None.
        prev_tried, prev_lib = sdr_native._iio_tried, sdr_native._iio_lib
        sdr_native._iio_tried = False
        sdr_native._iio_lib = None
        try:
            with mock.patch.object(sdr_native, "_find_library", return_value=object()):
                self.assertIsNone(sdr_native.iio_library())
        finally:
            sdr_native._iio_tried = prev_tried
            sdr_native._iio_lib = prev_lib

    def test_usb_ids_cover_new_families(self) -> None:
        from falconsdr.sdr_native import usb_family
        self.assertEqual(usb_family("38af", "0001"), "hydrasdr")
        self.assertEqual(usb_family("2cf0", "5246"), "bladerf")
        self.assertEqual(usb_family("0456", "b673"), "plutosdr")
        self.assertEqual(usb_family("03eb", "800c"), "airspyhf")


class RadioLogAndWaterfallTest(_LibCase):
    """Issue #24 (radio log: notes, from-to, CSV export) and Issue #23 (multi-receiver waterfall, tap, hold status)."""

    def test_notes_persist_are_searchable_and_survive_mtime_shift(self) -> None:
        from unittest import mock
        rel = "2026-12-19/2026-12-19_14-15-00_121500.wav"
        p = _wav(self.root, rel)
        self.lib.rescan()

        self.assertEqual(self.lib.set_note(rel, "  Emergency drill  "), "Emergency drill")
        res = self.lib.query(q="drill")
        self.assertEqual(res["total"], 1)
        self.assertEqual(res["items"][0]["note"], "Emergency drill")

        # Shift mtime and reload a fresh Library -> note must survive via relative-path fallback.
        st = p.stat()
        os.utime(p, (st.st_atime, st.st_mtime + 10))
        lib2 = Library(self.cfg, lambda: set(), lambda: {})
        lib2.rescan()
        self.assertEqual(lib2.query(q="drill")["items"][0]["note"], "Emergency drill")

        # Clearing a note removes it from search.
        self.assertEqual(lib2.set_note(rel, "   "), "")
        self.assertEqual(lib2.query(q="drill")["total"], 0)

        # save() retries after OSError.
        self.lib.notes.set(f"{rel}|100|100", "Retry me")
        with mock.patch("falconsdr.playback.notes_store.atomic_write_text", side_effect=OSError("disk full")):
            self.lib.notes.save()
        self.assertTrue(self.lib.notes.changed)

    def test_csv_export_columns_filters_and_http_endpoint(self) -> None:
        import csv
        import io
        import urllib.request
        from http.server import ThreadingHTTPServer
        from falconsdr.web.server import App, make_handler

        _wav(self.root, "2026-12-19/2026-12-19_14-15-00_121500.wav")
        _wav(self.root, "2026-12-19/2026-12-19_14-50-00_session.wav")
        self.lib = Library(self.cfg, lambda: set(), lambda: {121_500_000: "Guard"})
        self.lib.rescan()
        rel1 = "2026-12-19/2026-12-19_14-15-00_121500.wav"
        self.lib.set_transcript_text(rel1, "Cleared to land")
        self.lib.set_note(rel1, "=SUM(A1)")

        t1 = self.lib.get(rel1).dt_utc.timestamp()
        raw = self.lib.export_csv(since=t1 - 60, until=t1 + 60, sort="old", utc=True)
        rows = list(csv.reader(io.StringIO(raw)))
        self.assertEqual(rows[0], ["time", "frequency", "channel_name", "duration", "transcript", "note", "file_name"])
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][1], "121.5000")
        self.assertEqual(rows[1][2], "Guard")
        self.assertEqual(rows[1][4], "Cleared to land")
        self.assertEqual(rows[1][5], "'=SUM(A1)")
        self.assertEqual(rows[1][6], "2026-12-19_14-15-00_121500.wav")

        # HTTP GET /api/library/csv and POST /api/library/note
        class _StubCtl:
            library = self.lib
            def live(self, since_log=0, receiver=None):
                return {"audio_rate": 12500}
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(App(self.cfg, _StubCtl(), "", "local")))
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/library/note",
                data=json.dumps({"id": rel1, "note": "Updated remark"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-FalconSDR": "1"},
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                self.assertEqual(json.loads(resp.read())["note"], "Updated remark")
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/library/csv?utc=1&sort=old") as resp:
                body = resp.read().decode("utf-8-sig")
                parsed = list(csv.reader(io.StringIO(body)))
                self.assertEqual(len(parsed), 3)
                self.assertEqual(parsed[1][5], "Updated remark")
                self.assertEqual(parsed[2][1], "manual")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_multi_receiver_spectrum_selection_and_hold_status(self) -> None:
        import numpy as np
        from falconsdr.channelizer import ScanWindow
        from falconsdr.config import VfoRangeConfig
        from falconsdr.controller import Controller
        from falconsdr.scanner_engine import ScannerEngine

        cfg = AppConfig()
        ctl = Controller(cfg)
        e0 = ScannerEngine(cfg, [], [])
        e1 = ScannerEngine(cfg, [], [])
        b1 = VfoRangeConfig(start_hz=118_000_000, stop_hz=120_000_000, step_hz=25_000, label="Airband Low")
        b2 = VfoRangeConfig(start_hz=144_000_000, stop_hz=146_000_000, step_hz=25_000, label="2m Amateur")
        w1 = ScanWindow(center_hz=119_000_000, freqs=[119_000_000], band=b1)
        w2 = ScanWindow(center_hz=145_000_000, freqs=[145_000_000], band=b2)
        e0._default_lane.windows = [w1, w2]
        e0._cur_window = w1
        e0.set_hold(True)
        hs = e0.hold_status()
        self.assertEqual(hs["window_count"], 2)
        self.assertEqual(hs["paused_windows"], 1)
        self.assertEqual(hs["paused_labels"], ["2m Amateur"])

        ctl._engines = [e0, e1]
        ctl._lives = [{**ctl._idle_live(), "hold": True}, {**ctl._idle_live(), "hold": False}]
        ctl._spectra = [None, None]
        ctl._audible = 0
        ctl._on_spectrum(0, np.array([118e6, 120e6]), np.array([-80.0, -75.0]), -50.0, False)
        ctl._on_spectrum(1, np.array([144e6, 146e6]), np.array([-70.0, -65.0]), -50.0, False)

        snap0 = ctl.live(receiver=0)
        snap1 = ctl.live(receiver=1)
        self.assertEqual(snap0["spectrum_receiver"], 0)
        self.assertEqual(snap0["spectrum"]["f0"], 118e6)
        self.assertEqual(snap0["paused_labels"], ["2m Amateur"])
        self.assertEqual(snap1["spectrum_receiver"], 1)
        self.assertEqual(snap1["spectrum"]["f0"], 144e6)
        self.assertEqual(snap1["paused_windows"], 0)

    def test_waterfall_tap_produces_audio_below_trigger_without_recording(self) -> None:
        import numpy as np
        from falconsdr.channelizer import ScanWindow
        from falconsdr.models import Modulation
        from falconsdr.scanner_engine import ScannerEngine, _MAX_MONITOR_TAPS

        cfg = AppConfig()
        cfg.trigger_level_dbfs = -10.0  # very high trigger
        cfg.noise_reduction.enabled = False
        eng = ScannerEngine(cfg, [], [])
        with self.assertRaises(ValueError):
            eng.subscribe_tap(0, Modulation.AM)
        q = eng.subscribe_tap(121_500_000, Modulation.AM)
        fs = 240_000.0
        n = int(fs * 0.03)
        t = np.arange(n, dtype=np.float32) / fs
        # Weak AM carrier + 1 kHz tone (~-46 dBFS, well below trigger -10 dBFS) at +20 kHz offset.
        iq = (0.005 * (1.0 + 0.5 * np.sin(2 * np.pi * 1000 * t)) * np.exp(1j * 2 * np.pi * 20_000 * t)).astype(np.complex64)
        win = ScanWindow(center_hz=121_480_000, freqs=[121_500_000], band=None)

        # With noise_reduction.enabled=False, even the very first block yields audio (no NR hop delay).
        eng._service_taps(iq, fs, win)
        self.assertEqual(len(eng._slots), 0)  # no normal slot opened, no recording
        pcm = q.get_nowait()
        self.assertGreater(len(pcm), 0)
        samples = np.frombuffer(pcm, dtype="<i2")
        self.assertGreater(int(np.max(np.abs(samples))), 100)  # clearly audible

        # Out-of-window tap produces no audio.
        far_win = ScanWindow(center_hz=145_000_000, freqs=[145_000_000], band=None)
        eng._service_taps(iq, fs, far_win)
        self.assertTrue(q.empty())

        # Cap at _MAX_MONITOR_TAPS distinct frequencies.
        extra_qs = [eng.subscribe_tap(121_500_000 + (i + 1) * 25_000, Modulation.AM) for i in range(_MAX_MONITOR_TAPS - 1)]
        with self.assertRaises(ValueError):
            eng.subscribe_tap(122_000_000, Modulation.AM)

        # _close_all_taps pushes None sentinel and clears all taps.
        eng._close_all_taps()
        self.assertIsNone(q.get_nowait())
        self.assertIsNone(extra_qs[0].get_nowait())
        self.assertEqual(len(eng._taps), 0)

    def test_auto_hold_releases_after_last_tap_listener_leaves(self) -> None:
        from falconsdr.models import Modulation
        from falconsdr.scanner_engine import ScannerEngine

        eng = ScannerEngine(AppConfig(), [], [])
        eng._tap_release_grace_s = 0.05

        # Auto-hold starts with click-to-listen; switching modulation cancels the timer.
        q1 = eng.subscribe_tap(121_500_000, Modulation.AM)
        eng.set_hold(True, auto=True)
        eng.unsubscribe_tap(q1)
        q2 = eng.subscribe_tap(121_500_000, Modulation.NFM)
        time.sleep(0.1)
        self.assertTrue(eng._hold)

        # Two listeners: one leaving (or pressing auto Release) keeps the hold for the other.
        q3 = eng.subscribe_tap(121_525_000, Modulation.AM)
        eng.set_hold(False, auto=True)
        self.assertTrue(eng._hold)
        eng.unsubscribe_tap(q2)
        time.sleep(0.1)
        self.assertTrue(eng._hold)

        # Last listener leaves -> auto-hold releases after the grace period.
        eng.unsubscribe_tap(q3)
        time.sleep(0.12)
        self.assertFalse(eng._hold)

        # Manual Hold (or upgrading an auto-hold to manual) survives tap disconnect.
        q4 = eng.subscribe_tap(121_500_000, Modulation.AM)
        eng.set_hold(True, auto=True)
        eng.set_hold(True, auto=False)
        eng.set_hold(False, auto=True)
        eng.unsubscribe_tap(q4)
        time.sleep(0.1)
        self.assertTrue(eng._hold)
        eng.set_hold(False)
        self.assertFalse(eng._hold)

    def test_auto_hold_without_a_listener_does_not_stay(self) -> None:
        from falconsdr.models import Modulation
        from falconsdr.scanner_engine import ScannerEngine
        eng = ScannerEngine(AppConfig(), [], [])
        eng._tap_release_grace_s = 0.05
        q = eng.subscribe_tap(121_500_000, Modulation.AM)     # gone before the hold arrives (or: the sound never started)
        eng.unsubscribe_tap(q)
        eng.set_hold(True, auto=True)
        self.assertTrue(eng._hold)
        time.sleep(0.15)
        self.assertFalse(eng._hold)

        eng._tap_release_grace_s = 30.0                       # "Release": no grace once the closed stream is noticed
        q = eng.subscribe_tap(121_500_000, Modulation.AM)
        eng.set_hold(True, auto=True)
        eng.set_hold(False, auto=True)
        eng.unsubscribe_tap(q)
        time.sleep(0.1)
        self.assertFalse(eng._hold)

        eng.set_hold(True)                                    # by hand: stays, listener or not
        time.sleep(0.1)
        self.assertTrue(eng._hold)

    def test_nothing_to_scan_says_why_and_one_frequency_shows_as_entered(self) -> None:
        from falconsdr.config import VfoRangeConfig
        from falconsdr.controller import Controller
        from falconsdr.models import BlacklistEntry
        for blacklisted, on, want in ((False, True, ""), (True, True, "blacklist"), (False, False, "empty")):
            cfg = AppConfig()
            cfg.device.driver = "simulated"
            cfg.bands = [VfoRangeConfig(start_hz=133_450_000, stop_hz=133_450_000, step_hz=8_333, label="x", enabled=on)]
            ctl = Controller(cfg)
            ctl.channels.clear()
            ctl.blacklist[:] = [BlacklistEntry(133_450_000)] if blacklisted else []
            ctl.start()
            try:
                for _ in range(60):
                    live = ctl.live(0)
                    if live["nothing_to_scan"] or live["frequencies"]:
                        break
                    time.sleep(0.05)
                self.assertEqual(live["nothing_to_scan"], want)
                if not want:
                    self.assertEqual(live["frequencies"][0][0], 133_450_000)
            finally:
                ctl.stop()
                ctl.shutdown()


class OptimizationAndBlacklistParityTest(unittest.TestCase):
    def test_blacklist_enabled_folder_csv_backup_and_engine_skip(self) -> None:
        from falconsdr import backup, storage
        from falconsdr.models import BlacklistEntry
        from falconsdr.scanner_engine import ScannerEngine

        # Legacy 4-column CSV loads with enabled=True, folder=""
        legacy = BlacklistEntry.from_row(["121500000", "5000", "Old spur", "2026-01-01"])
        self.assertTrue(legacy.enabled)
        self.assertEqual(legacy.folder, "")
        self.assertTrue(legacy.contains(121_503_000))

        # New 6-column CSV round-trip
        entries = [
            BlacklistEntry(121_500_000, 7500, "Active spur", "2026-10-01", enabled=True, folder="Home"),
            BlacklistEntry(125_000_000, 5000, "Paused spur", "2026-10-02", enabled=False, folder="Test"),
        ]
        storage.save_blacklist(entries)
        loaded = storage.load_blacklist()
        self.assertEqual(loaded, entries)
        self.assertFalse(loaded[1].contains(125_000_000))

        # Engine vectorized mask & _is_blacklisted ignore disabled entries
        eng = ScannerEngine(AppConfig(), [], loaded)
        mask = eng._blacklist_mask([121_500_000, 125_000_000, 130_000_000])
        self.assertEqual(mask.tolist(), [True, False, False])
        self.assertTrue(eng._is_blacklisted(121_500_000))
        self.assertFalse(eng._is_blacklisted(125_000_000))

        # Backup export & parse preserve enabled, folder, and blacklist_folders
        cfg = AppConfig(blacklist_folders=["Home", "Test"])
        blob = backup.export(cfg, [], entries)
        parsed = backup.parse(blob, lambda d: d)
        self.assertEqual(parsed.config.blacklist_folders, ["Home", "Test"])
        self.assertEqual(parsed.blacklist, entries)

    def test_slotted_models_and_streaming_cache_roundtrip(self) -> None:
        import tempfile
        from falconsdr.playback.models import QualityMetrics, Recording, TranscriptionResult
        from falconsdr.playback.quality_cache import QualityCache
        from falconsdr.playback.transcription_cache import TranscriptionCache

        qm = QualityMetrics(10.0, 500.0, 22.5, 0.0, 88.0, 4.2, True, 0.9, 2)
        tr = TranscriptionResult("Roger cleared", "en", 0.98, "ok", "large-v3", "2026-10-01T12:00:00Z")
        rec = Recording(None, datetime.now().astimezone(), None, 121500, quality=qm, transcript=tr, _root=Path("/tmp"), _rel="2026-10-01/a.wav")
        for obj in (qm, tr, rec):
            self.assertFalse(hasattr(obj, "__dict__"))
        self.assertEqual(rec.path, Path("/tmp/2026-10-01/a.wav"))
        self.assertIsNotNone(rec.dt_utc)

        tmp = Path(tempfile.mkdtemp(dir=_HOME))
        qc = QualityCache(tmp / "q.json")
        qc.put("k1", qm)
        qc.save()
        qc2 = QualityCache(tmp / "q.json")
        self.assertEqual(qc2.get("k1"), qm)
        self.assertIs(qc2.get("k1"), qc2.get("k1"))  # shared object, no per-call duplicate allocation

        tc = TranscriptionCache(tmp / "t.json")
        tc.put("k1", tr)
        tc.save()
        tc2 = TranscriptionCache(tmp / "t.json")
        self.assertEqual(tc2.get("k1"), tr)
        self.assertIs(tc2.get("k1"), tc2.get("k1"))

    def test_library_fast_query_incremental_facets_and_pending_count(self) -> None:
        import tempfile
        from falconsdr.playback.index import Library
        from falconsdr.playback.models import QualityMetrics

        tmp = Path(tempfile.mkdtemp(dir=_HOME))
        root = tmp / "recs"
        cfg = AppConfig()
        cfg.recording.output_dir = str(root)
        lib = Library(cfg, lambda: set(), lambda: {121_500_000: "Guard Tower"})
        for sec, khz in ((10, 121500), (20, 125000), (30, 121500)):
            _wav(root, f"2026-10-01/2026-10-01_12-00-{sec:02d}_{khz}.wav")
        lib.rescan()
        self.assertEqual(lib.pending_count(), 3)

        # Build facets, then mutate incrementally via add_file / set_favorite / submit_result
        f0 = lib.facets()
        self.assertEqual(f0["total"], 3)
        self.assertEqual(f0["favorites"], 0)

        p4 = _wav(root, "2026-10-01/2026-10-01_12-00-40_125000.wav")
        lib.add_file(p4)
        self.assertEqual(lib.pending_count(), 4)
        rel4 = "2026-10-01/2026-10-01_12-00-40_125000.wav"
        lib.set_favorite([rel4], True)
        rec4 = lib.get(rel4)
        lib.submit_result(rel4, rec4.key, {
            "text": "Warsaw approach", "language": "en", "language_probability": 0.99,
            "status": "ok", "engine": "test", "transcribed_at": "2026-10-01T12:01:00Z",
        })
        self.assertEqual(lib.pending_count(), 3)
        f1 = lib.facets()
        self.assertEqual(f1["total"], 4)
        self.assertEqual(f1["favorites"], 1)
        by_lang = {x["language"]: x["count"] for x in f1["languages"]}
        self.assertEqual(by_lang.get("en"), 1)

        # Query fast paths: newest, oldest, quality, cross-field search, and time bounds
        q_new = lib.query(sort="new", offset=0, limit=2)
        self.assertEqual(q_new["total"], 4)
        self.assertEqual(q_new["items"][0]["id"], rel4)
        q_old = lib.query(sort="old", offset=0, limit=2)
        self.assertTrue(q_old["items"][0]["id"].endswith("12-00-10_121500.wav"))
        q_search = lib.query(q="125.000 warsaw", sort="new")
        self.assertEqual(q_search["total"], 1)
        self.assertEqual(q_search["items"][0]["id"], rel4)
        q_name = lib.query(q="guard tower", sort="new")
        self.assertEqual(q_name["total"], 2)

        # Quality sort top-K heap
        rec1 = lib.get("2026-10-01/2026-10-01_12-00-10_121500.wav")
        rec1.quality = QualityMetrics(1.0, 100.0, 20.0, 0.0, 95.0, 8.5, True)
        q_qual = lib.query(sort="quality", offset=0, limit=2)
        self.assertEqual(q_qual["items"][0]["id"], "2026-10-01/2026-10-01_12-00-10_121500.wav")

    def test_spectrum_snapshot_from_cumsum_and_stream_resampler_accuracy(self) -> None:
        import numpy as np
        from scipy.signal import resample_poly
        from falconsdr.channelizer import spectrum_cumsum, spectrum_snapshot, spectrum_snapshot_from_cumsum
        from falconsdr.dsp import StreamResampler

        rng = np.random.default_rng(42)
        fs = 2_400_000.0
        iq = (rng.standard_normal(72_000) + 1j * rng.standard_normal(72_000)).astype(np.complex64) * 0.05
        f1, db1 = spectrum_snapshot(iq, fs, 125_000_000)
        f2, db2 = spectrum_snapshot_from_cumsum(spectrum_cumsum(iq, fs), fs, 125_000_000)
        self.assertTrue(np.allclose(f1, f2, atol=1e-6))
        self.assertLess(float(np.max(np.abs(db1 - db2))), 1e-4)

        # StreamResampler single-stage matches scipy.signal.resample_poly in the interior
        x = (rng.standard_normal(4096) + 1j * rng.standard_normal(4096)).astype(np.complex64)
        sr = StreamResampler(100_000.0, 12_500.0, predecimate=False)
        out = np.concatenate([sr.process(x[:2048]), sr.process(x[2048:])])
        ref = resample_poly(x, 1, 8)[:out.size]
        self.assertLess(float(np.max(np.abs(out[40:] - ref[40:]))), 1e-4)

    def test_stats_time_slicing_negative_offset_atomic_json_map_and_reblacklist(self) -> None:
        from datetime import timedelta
        import tempfile
        from falconsdr.config import atomic_write_json_map
        from falconsdr.controller import Controller
        from falconsdr.models import BlacklistEntry
        from falconsdr.playback import stats as stats_mod
        from falconsdr.playback.index import Library

        tmp = Path(tempfile.mkdtemp(dir=_HOME))
        # 1. atomic_write_json_map: empty map, non-ASCII + encode_value, and temp cleanup on error
        empty_p = tmp / "empty.json"
        atomic_write_json_map(empty_p, [])
        self.assertEqual(json.loads(empty_p.read_text(encoding="utf-8")), {})
        utf8_p = tmp / "utf8.json"
        atomic_write_json_map(utf8_p, [("a", "Łódź"), ("b", "Okęcie")], encode_value=lambda v: {"v": v}, ensure_ascii=False)
        self.assertEqual(json.loads(utf8_p.read_text(encoding="utf-8")), {"a": {"v": "Łódź"}, "b": {"v": "Okęcie"}})
        err_p = tmp / "err.json"
        with self.assertRaises(RuntimeError):
            atomic_write_json_map(err_p, [("k", "v")], encode_value=lambda _v: (_ for _ in ()).throw(RuntimeError("boom")))
        self.assertFalse(err_p.exists())
        self.assertFalse(list(tmp.glob("err.json.*.tmp")))

        # 2. Library.stats() time-slicing matches full-scan stats.overview() (new + prev)
        root = tmp / "stats_recs"
        cfg = AppConfig()
        cfg.recording.output_dir = str(root)
        lib = Library(cfg, lambda: set(), lambda: {})
        now_dt = datetime.now().astimezone()
        d_prev2 = (now_dt - timedelta(days=2)).strftime("%Y-%m-%d")
        d_yest = (now_dt - timedelta(days=1)).strftime("%Y-%m-%d")
        d_today = now_dt.strftime("%Y-%m-%d")
        _wav(root, f"{d_prev2}/{d_prev2}_10-00-00_121500.wav")
        _wav(root, f"{d_yest}/{d_yest}_10-00-00_121500.wav")
        _wav(root, f"{d_today}/{d_today}_00-05-00_121500.wav")  # seen earlier -> NOT new
        _wav(root, f"{d_today}/{d_today}_00-06-00_125000.wav")  # first time today -> NEW
        lib.rescan()
        # Negative offset & limit never crash Library.query()
        for sort_mode in ("new", "old", "quality", "long"):
            res = lib.query(sort=sort_mode, offset=-5, limit=2)
            self.assertEqual(res["total"], 4)
            self.assertEqual(len(res["items"]), 2)
        s_lib = lib.stats(day=d_today)
        all_recs = list(lib._recs.values())
        oldest_ts = min(r.ts for r in all_recs)
        s_ref = stats_mod.overview(all_recs, day=d_today, library_since=oldest_ts)
        self.assertEqual(s_lib["summary"]["count"], s_ref["summary"]["count"])
        self.assertEqual(s_lib["summary"]["new"], s_ref["summary"]["new"])
        self.assertEqual(s_lib["summary"]["prev"], s_ref["summary"]["prev"])
        by_f_lib = {f["freq_hz"]: (f["count"], f["new"], f["prev"]) for f in s_lib["frequencies"]}
        by_f_ref = {f["freq_hz"]: (f["count"], f["new"], f["prev"]) for f in s_ref["frequencies"]}
        self.assertEqual(by_f_lib, by_f_ref)

        # 3. Re-blacklisting a disabled entry re-enables it in place without creating duplicates
        ctl = Controller(cfg)
        try:
            ctl.set_blacklist([BlacklistEntry(121_500_000, 3000, "My spur", "2026-01-01", enabled=False, folder="Home")])
            ctl._on_blacklisted(121_500_000)
            self.assertEqual(len(ctl.blacklist), 1)
            self.assertTrue(ctl.blacklist[0].enabled)
            self.assertEqual(ctl.blacklist[0].folder, "Home")
            self.assertEqual(ctl.blacklist[0].label, "My spur")
            self.assertEqual(ctl.blacklist[0].margin_hz, cfg.default_blacklist_margin_hz)
        finally:
            ctl.shutdown()


if __name__ == "__main__":
    unittest.main()
