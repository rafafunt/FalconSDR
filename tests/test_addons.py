"""Run: python -m unittest tests/test_addons.py

The built-in add-on decoders (APRS, ACARS) against signals made here from the public format descriptions,
the event hub and the external-program runner."""
from __future__ import annotations

import os
import sys
import tempfile
import threading
from pathlib import Path
import unittest
from unittest import mock

import numpy as np

# Every path the app derives from ~ must land in a scratch home (same as test_core.py).
_HOME = tempfile.mkdtemp(prefix="falconsdr-addon-test-")
os.environ["HOME"] = _HOME
os.environ["USERPROFILE"] = _HOME

RATE = 12500


def _fm(freqs: np.ndarray, amp: float = 0.5) -> np.ndarray:
    """Continuous-phase tone sequence: one frequency (Hz) per sample."""
    return (amp * np.sin(2 * np.pi * np.cumsum(freqs) / RATE)).astype(np.float32)


def _per_symbol(values: list[float], baud: float) -> np.ndarray:
    n = int(len(values) * RATE / baud)
    idx = np.minimum((np.arange(n) * baud / RATE).astype(int), len(values) - 1)
    return np.asarray(values, dtype=float)[idx]


# -- APRS --------------------------------------------------------------------------------------------

def _ax25(src: str, dest: str, path: list[str], info: bytes) -> bytes:
    def addr(call: str, last: bool) -> bytes:
        name, _, ssid = call.partition("-")
        return bytes((ord(c) << 1) for c in name.ljust(6)) + bytes([0x60 | (int(ssid or 0) << 1) | (1 if last else 0)])
    calls = [dest, src] + path
    body = b"".join(addr(c, i == len(calls) - 1) for i, c in enumerate(calls)) + b"\x03\xf0" + info
    from falconsdr.addons.aprs import fcs16
    crc = fcs16(body)
    return body + bytes([crc & 0xFF, crc >> 8])


def _afsk(frame: bytes, lead_flags: int = 40, tail_flags: int = 6) -> np.ndarray:
    bits: list[int] = []
    flag = [0, 1, 1, 1, 1, 1, 1, 0]
    data = [(byte >> i) & 1 for byte in frame for i in range(8)]
    stuffed, ones = [], 0
    for b in data:
        stuffed.append(b)
        ones = ones + 1 if b else 0
        if ones == 5:
            stuffed.append(0)
            ones = 0
    bits = flag * lead_flags + stuffed + flag * tail_flags
    tone, nrzi = 1, []
    for b in bits:                       # NRZI: a 0 changes the tone
        if b == 0:
            tone ^= 1
        nrzi.append(tone)
    freqs = _per_symbol([2200.0 if t else 1200.0 for t in nrzi], 1200)
    return np.concatenate([np.zeros(500, np.float32), _fm(freqs), np.zeros(500, np.float32)])


def _decode_aprs(audio: np.ndarray) -> list[dict]:
    from falconsdr.addons.aprs import AprsDecoder
    dec = AprsDecoder()
    out: list[dict] = []
    for i in range(0, audio.size, 375):          # the engine's 30 ms blocks
        out += dec.feed(audio[i:i + 375])
    return out


class AprsTest(unittest.TestCase):
    def test_a_position_packet_survives_the_whole_chain(self) -> None:
        info = b"!4903.50N/07201.75W-Test 001234"
        ev = _decode_aprs(_afsk(_ax25("SP9ABC-9", "APRS", ["WIDE1-1", "WIDE2-1"], info)))
        self.assertEqual(len(ev), 1, ev)
        e = ev[0]
        self.assertEqual((e["source"], e["dest"], e["path"]), ("SP9ABC-9", "APRS", ["WIDE1-1", "WIDE2-1"]))
        self.assertAlmostEqual(e["lat"], 49.05833, places=4)
        self.assertAlmostEqual(e["lon"], -72.02917, places=4)
        self.assertEqual((e["symbol"], e["comment"]), ("/-", "Test 001234"))

    def test_packets_with_stuffed_bits_and_in_a_row_are_found_and_noise_is_survived(self) -> None:
        rng = np.random.default_rng(1)
        frames = [_ax25("SP9AAA", "APRS", [], b">status \xff\xff\xff\xfe text"), _ax25("SP9BBB-7", "APRS", [], b"=5009.00N/02157.00E>Mobile")]
        audio = np.concatenate([_afsk(f) for f in frames])
        audio = audio + rng.normal(0, 0.05, audio.size).astype(np.float32)
        ev = _decode_aprs(audio)
        self.assertEqual([e["source"] for e in ev], ["SP9AAA", "SP9BBB-7"])
        self.assertEqual(ev[0]["type"], "status")

    def test_a_damaged_frame_is_dropped_by_the_check(self) -> None:
        frame = bytearray(_ax25("SP9ABC", "APRS", [], b"!4903.50N/07201.75W-x"))
        frame[12] ^= 0x10                                        # one bit flipped inside the frame
        self.assertEqual(_decode_aprs(_afsk(bytes(frame))), [])

    def test_the_information_field_parser(self) -> None:
        from falconsdr.addons.aprs import parse_aprs
        c = parse_aprs("APRS", b"=/5L!!<*e7>7P[")                  # compressed position (the APRS 1.0 example)
        self.assertAlmostEqual(c["lat"], 49.5, places=3)
        self.assertAlmostEqual(c["lon"], -72.75, places=3)
        m = parse_aprs("APRS", b":SP9ABC-9 :Hello there{42")
        self.assertEqual((m["type"], m["to"], m["text"], m["msg_no"]), ("message", "SP9ABC-9", "Hello there", "42"))
        w = parse_aprs("APRS", b"!4903.50N/07201.75W_220/004g005t077r000p000P000h50b09900")
        self.assertEqual((w["weather"]["wind_dir"], w["weather"]["temp_f"], w["weather"]["humidity"]), (220, 77, 50))
        self.assertAlmostEqual(w["weather"]["pressure_hpa"], 990.0)
        o = parse_aprs("APRS", b";LEADER   *092345z4903.50N/07201.75W>088/036")
        self.assertEqual((o["type"], o["name"], o["course"], o["speed_kn"]), ("object", "LEADER", 88, 36))

    def test_mic_e(self) -> None:
        from falconsdr.addons.aprs import parse_aprs
        # Made with the Mic-E rules: 33 deg 25.64' N, 112 deg 07.74' W, 36 kn at 251 deg.
        dest, info = "SUQ5V4", bytes([0x60, 112 - 100 + 28 + 100 - 100 + 0, 7 + 28, 74 + 28, 3 + 28, 2 * 10 + 28 + 5, 1 + 28, ord("j"), ord("/")])
        # lat digits 3 3 2 5 6 4 -> 'S' '3'->'3' ... built below instead of by hand
        digits = [3, 3, 2, 5, 6, 4]
        flags = [False, False, False, True, True, True]               # N, +100 deg lon offset, West
        dest = "".join(chr((0x50 if f else 0x30) + d) for d, f in zip(digits, flags))
        speed, course = 36, 251
        info = bytes([0x60, 112 - 100 + 28, 7 + 28, 74 + 28, (speed // 10) + 28, ((speed % 10) * 10 + course // 100) + 28, (course % 100) + 28, ord("j"), ord("/")])
        p = parse_aprs(dest, info)
        self.assertAlmostEqual(p["lat"], 33 + 25.64 / 60, places=4)
        self.assertAlmostEqual(p["lon"], -(112 + 7.74 / 60), places=4)
        self.assertEqual((p["speed_kn"], p["course"]), (36, 251))


# -- ACARS -------------------------------------------------------------------------------------------

def _acars_block(text: bytes, registration: str = ".SP-LWA", label: str = "H1", block_id: str = "2") -> bytes:
    from falconsdr.addons import acars
    body = (b"2" + registration.encode().ljust(7, b".")[:7] + b"\x15" + label.encode() + block_id.encode()
            + bytes([acars.STX]) + text + bytes([acars.ETX]))
    chars = bytes(acars.with_parity(c) for c in body)
    crc = acars.crc16(chars)
    return chars + bytes([crc & 0xFF, crc >> 8])


def _acars_audio(block: bytes, start_level: int = 1) -> np.ndarray:
    """NRZI like the real thing: the 1200 Hz tone flips the bit level, 2400 Hz keeps it."""
    from falconsdr.addons import acars
    head = [b for c in (0x2B, 0x2A, acars.SYN, acars.SYN, acars.SOH) for b in acars.char_bits(acars.with_parity(c))]
    bits = [1] * 16 + head + [b for byte in block for b in acars.char_bits(byte)] + [b for b in acars.char_bits(acars.DEL)]
    tones, level = [], start_level
    for b in bits:
        tones.append(1 if b == level else 0)
        level = b
    freqs = _per_symbol([2400.0 if t else 1200.0 for t in tones], 2400)
    return np.concatenate([np.zeros(300, np.float32), _fm(freqs), np.zeros(300, np.float32)])


def _decode_acars(audio: np.ndarray, **kw) -> list[dict]:
    from falconsdr.addons.acars import AcarsDecoder
    dec = AcarsDecoder(**kw)
    out: list[dict] = []
    for i in range(0, audio.size, 375):
        out += dec.feed(audio[i:i + 375])
    return out


class AcarsTest(unittest.TestCase):
    def test_a_block_is_decoded_whatever_level_the_stream_starts_at(self) -> None:
        block = _acars_block(b"M01AAB1234HELLO FROM THE COCKPIT\r\n")
        for level in (0, 1):
            ev = _decode_acars(_acars_audio(block, level))
            self.assertEqual(len(ev), 1, level)
            e = ev[0]
            self.assertTrue(e["crc_ok"], level)
            self.assertEqual((e["registration"], e["label"], e["msg_no"], e["flight"]), ("SP-LWA", "H1", "M01A", "AB1234"), level)
            self.assertIn("HELLO FROM THE COCKPIT", e["text"])

    def test_a_real_burst_from_131_825_mhz_is_decoded(self) -> None:
        # 0.25 s of audio recorded by a real receiver (a short acknowledgement block). The synthetic signals
        # above once agreed with a wrong tone mapping, so the real thing has to stay in the tests.
        import wave
        from pathlib import Path
        with wave.open(str(Path(__file__).parent / "data" / "acars_real_131825.wav")) as w:
            audio = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768
        ev = _decode_acars(audio)
        self.assertEqual(len(ev), 1)
        self.assertTrue(ev[0]["crc_ok"])
        self.assertEqual((ev[0]["registration"], ev[0]["flight"]), ("TC-JHM", "TK07DB"))

    def test_noise_and_a_damaged_block_give_nothing(self) -> None:
        rng = np.random.default_rng(3)
        self.assertEqual(_decode_acars(rng.normal(0, 0.2, RATE * 3).astype(np.float32)), [])
        block = bytearray(_acars_block(b"M01AAB1234TEXT"))
        parity = bytearray(block)
        parity[20] ^= 0x01                                       # a character with a parity error: not a block
        self.assertEqual(_decode_acars(_acars_audio(bytes(parity)), check_crc=False), [])
        block[-1] ^= 0x01                                        # only the check sequence is wrong
        self.assertEqual(_decode_acars(_acars_audio(bytes(block))), [])
        shown = _decode_acars(_acars_audio(bytes(block)), check_crc=False)    # kept when asked (diagnostics)
        self.assertEqual((len(shown), shown[0]["crc_ok"]), (1, False))

    def test_crc16_matches_the_known_check_value(self) -> None:
        from falconsdr.addons.acars import crc16
        self.assertEqual(crc16(b"123456789"), 0x2189)          # CRC-16/KERMIT


# -- hub, manager, external programs, engine ---------------------------------------------------------

class HubTest(unittest.TestCase):
    def test_events_get_ids_survive_a_restart_and_old_days_are_pruned(self) -> None:
        from datetime import date, timedelta
        from pathlib import Path
        from falconsdr.addons.events import EventHub
        folder = Path(tempfile.mkdtemp(dir=_HOME))
        old = folder / f"events-{(date.today() - timedelta(days=30)).isoformat()}.jsonl"
        old.write_text("{}\n", encoding="utf-8")
        hub = EventHub(folder, keep_days=7)
        a = hub.publish("aprs", {"kind": "aprs"}, "one")
        b = hub.publish("acars", {"kind": "acars"}, "two")
        self.assertEqual(b["id"], a["id"] + 1)
        self.assertEqual([e["summary"] for e in hub.since(a["id"])], ["two"])
        self.assertEqual([e["summary"] for e in hub.since(0, addon="aprs")], ["one"])
        self.assertFalse(old.exists())
        again = EventHub(folder, keep_days=7)                     # what is on disk comes back
        self.assertEqual([e["summary"] for e in again.since(0)], ["one", "two"])

    def test_earlier_days_come_back_after_a_restart_not_only_today(self) -> None:
        import json
        from datetime import date, timedelta
        from pathlib import Path
        from falconsdr.addons.events import EventHub
        folder = Path(tempfile.mkdtemp(dir=_HOME))
        for back, text in ((3, "three days ago"), (1, "yesterday")):
            day = folder / f"events-{(date.today() - timedelta(days=back)).isoformat()}.jsonl"
            day.write_text(json.dumps({"addon": "acars", "ts": 1.0, "summary": text}) + "\n", encoding="utf-8")
        hub = EventHub(folder, keep_days=7)                        # nothing received today
        self.assertEqual([e["summary"] for e in hub.since(0)], ["three days ago", "yesterday"])

    def test_rare_sensor_survives_chatty_neighbour_in_since_and_across_restart(self) -> None:
        from pathlib import Path
        from falconsdr.addons.events import EventHub
        folder = Path(tempfile.mkdtemp(dir=_HOME))
        hub = EventHub(folder, keep_days=7, ring=30)
        rare1 = hub.publish("rtl_433", {"kind": "sensor", "model": "WaterMeter", "device_id": "01133593", "channel": None, "fields": {"volume_m3": 0.047}}, "WaterMeter #01133593 (1)")
        for i in range(40):                                        # evicts rare1 from ring=30
            hub.publish("rtl_433", {"kind": "sensor", "model": "Neighbour", "device_id": "2198715e", "channel": None, "fields": {"volume_m3": 0.268}}, f"Neighbour {i}")
        rare2 = hub.publish("rtl_433", {"kind": "sensor", "model": "WaterMeter", "device_id": "01133593", "channel": None, "fields": {"volume_m3": 0.051}}, "WaterMeter #01133593 (2)")
        for i in range(15):                                        # overflows limit=10
            hub.publish("rtl_433", {"kind": "sensor", "model": "Neighbour", "device_id": "2198715e", "channel": None, "fields": {"volume_m3": 0.268}}, f"Neighbour b{i}")
        got = hub.since(0, limit=10)
        rare_ids = [e["id"] for e in got if e.get("device_id") == "01133593"]
        self.assertEqual(rare_ids, [rare1["id"], rare2["id"]])
        self.assertEqual(len(hub.since(got[-1]["id"], limit=10)), 0)
        reloaded = EventHub(folder, keep_days=7, ring=30)          # both readings survive restart without duplication
        got2 = reloaded.since(0, limit=10)
        rare_vals = [e["fields"]["volume_m3"] for e in got2 if e.get("device_id") == "01133593"]
        self.assertEqual(rare_vals, [0.047, 0.051])
        # LRU cap prevents unbounded RAM / since(0) growth from passing one-off sensors (e.g. TPMS).
        from unittest import mock
        from falconsdr.addons import events as ev_mod
        with mock.patch.object(ev_mod, "_MAX_TRACKED_SENSORS", 4):
            capped = EventHub(None, keep_days=7, ring=10)
            for i in range(10):
                capped.publish("rtl_433", {"kind": "sensor", "model": "TPMS", "device_id": f"car{i}", "channel": None, "fields": {}}, f"car{i}")
            self.assertEqual(len(capped._sensor_history), 4)
            self.assertEqual([k[2] for k in capped._sensor_history], ["car6", "car7", "car8", "car9"])


class ManagerTest(unittest.TestCase):
    def _manager(self):
        from falconsdr.addons.manager import AddonManager
        from falconsdr.config import AppConfig
        return AddonManager(AppConfig())

    def test_a_channel_is_claimed_only_by_an_enabled_add_on_and_only_the_nearest_grid_point(self) -> None:
        from falconsdr.models import Modulation
        m = self._manager()
        self.assertIsNone(m.claim(131_725_000))                    # off by default
        m.configure("acars", {"enabled": True})
        claim = m.claim(131_724_000)                               # the 8.333 kHz grid is never exactly on it
        self.assertEqual((claim.addon_id, claim.modulation), ("acars", Modulation.AM))
        self.assertIsNone(m.claim(131_716_667))                    # the neighbouring grid point is a voice channel
        m.configure("aprs", {"enabled": True})
        self.assertEqual(m.claim(144_800_000).modulation, Modulation.NFM)    # whatever the band says
        m.configure("acars", {"enabled": False, "frequencies": [131_550_000]})
        self.assertIsNone(m.claim(131_725_000))
        self.assertTrue(m.status()[0]["frequencies"] == [131_550_000])

    def test_external_programs_are_found_or_reported_missing(self) -> None:
        m = self._manager()
        rows = {r["id"]: r for r in m.status()}
        self.assertTrue(rows["acars"]["installed"])
        self.assertEqual(rows["vdl2"]["installed"], bool(rows["vdl2"]["program"]))
        m.configure("vdl2", {"path": "/no/such/dumpvdl2"})
        self.assertFalse({r["id"]: r for r in m.status()}["vdl2"]["installed"])
        with self.assertRaises(RuntimeError):
            m.start_external("vdl2", {"driver": "auto", "device_args": ""})
        import sys
        m.configure("rtl_433", {"path": sys.executable})           # any existing file: only the receiver is checked now
        with self.assertRaises(RuntimeError):
            m.start_external("rtl_433", {"driver": "simulated", "device_args": ""})
        spec, _ = m._runner_spec("rtl_433", sys.executable, {"driver": "hackrf_native", "device_args": ""})
        self.assertTrue(callable(spec))                            # non-RTL-SDR receivers run through the IQ pipe runner

    def test_the_command_line_names_the_dongle_and_the_channels(self) -> None:
        m = self._manager()
        self.assertEqual(m._device_args("vdl2", {"driver": "auto", "device_args": "serial=0001"}), ["--rtlsdr", "0001"])
        self.assertEqual(m._device_args("rtl_433", {"driver": "rtlsdr", "device_args": "serial=0001"}), ["-d", ":0001"])
        self.assertEqual(m._device_args("rtl_433", {"driver": "rtlsdr", "device_args": "index=1"}), ["-d", "1"])
        self.assertEqual(m._device_args("rtl_433", {"driver": "auto", "device_args": ""}), [])


class ExternalTest(unittest.TestCase):
    def test_lines_are_read_and_the_exit_is_reported(self) -> None:
        import sys
        import threading
        from falconsdr.addons.external import ExternalRunner
        code = "import json;print(json.dumps({'model':'Acurite-Tower','id':7,'temperature_C':21.5,'humidity':55}),flush=True);print('noise')"
        lines, done = [], threading.Event()
        runner = ExternalRunner([sys.executable, "-c", code], lines.append, lambda c: (lines.append(f"exit {c}"), done.set()))
        runner.start()
        self.assertTrue(done.wait(10))
        self.assertEqual(lines[-1], "exit 0")
        self.assertEqual(len(lines), 3)

    def test_stop_ends_a_running_program(self) -> None:
        import sys
        import threading
        from falconsdr.addons.external import ExternalRunner
        done = threading.Event()
        runner = ExternalRunner([sys.executable, "-c", "import time;print('x',flush=True);time.sleep(60)"], lambda l: None, lambda c: done.set())
        runner.start()
        self.assertTrue(runner.alive)
        runner.stop()
        self.assertTrue(done.wait(10))
        self.assertFalse(runner.alive)

    def test_what_rtl_433_and_dumpvdl2_print(self) -> None:
        from falconsdr.addons.external import parse_rtl_433, parse_vdl2
        event, summary = parse_rtl_433('{"time":"2026-11-16 10:00:00","model":"Acurite-Tower","id":7,"channel":"A","temperature_C":21.5,"humidity":55,"battery_ok":1}')
        self.assertEqual((event["kind"], event["device_id"]), ("sensor", 7))
        self.assertIn("21.5 °C", summary)
        self.assertIsNone(parse_rtl_433("not json"))
        line = ('{"vdl2":{"freq":136975000,"sig_level":-30.1,"avlc":{"src":{"addr":"48AF12","type":"Aircraft"},"dst":{"addr":"2B1234","type":"Ground station"},'
                '"frame_type":"I","acars":{"reg":".SP-LWA","label":"H1","flight":"LO123","msg_text":"POS N5000.1E02100.2"}}}}')
        event, summary = parse_vdl2(line)
        self.assertEqual((event["kind"], event["registration"], event["freq_hz"]), ("vdl2", "SP-LWA", 136975000))
        self.assertIn("LO123", summary)
        event, summary = parse_vdl2('{"vdl2":{"freq":136725000,"avlc":{"src":{"addr":"AAAAAA"},"dst":{"addr":"BBBBBB"},"frame_type":"S"}}}')
        self.assertEqual(summary, "AAAAAA → BBBBBB S")


class EngineSlotTest(unittest.TestCase):
    """A claimed channel is decoded, not played or recorded - and a voice channel keeps the speaker."""
    def _setup(self, listen: bool):
        from types import SimpleNamespace
        from unittest import mock
        from falconsdr.addons.aprs import AprsDecoder
        from falconsdr.addons.manager import AddonManager
        from falconsdr.config import AppConfig
        from falconsdr.models import Modulation
        from falconsdr.scanner_engine import ScannerEngine
        cfg = AppConfig()
        cfg.addons.enabled, cfg.addons.listen_to_data = ["aprs"], listen
        mgr = AddonManager(cfg)
        audio = _afsk(_ax25("SP9ABC-9", "APRS", ["WIDE1-1"], b"!4903.50N/07201.75W-engine"))
        blocks = iter([audio[i:i + 375] for i in range(0, audio.size, 375)])
        slot = SimpleNamespace(dsd=None, data_decoder=AprsDecoder(), data_addon="aprs", freq_hz=144_800_000, offset_hz=0.0,
                               modulation=Modulation.NFM, demod=SimpleNamespace(demod=lambda iq, mod, off: next(blocks)))
        fake = SimpleNamespace(addons=mgr, _play_and_record_slot=mock.Mock(), signals=SimpleNamespace(log=SimpleNamespace(emit=lambda m: None)))
        fake._is_silent_data = lambda s: ScannerEngine._is_silent_data(fake, s)
        fake._decode_data = lambda s, a: ScannerEngine._decode_data(fake, s, a)
        return ScannerEngine, fake, slot, mgr, audio

    def test_data_channel_is_decoded_and_stays_off_the_speaker(self) -> None:
        engine, fake, slot, mgr, audio = self._setup(listen=False)
        for _ in range(-(-audio.size // 375)):
            engine._process_one_slot(fake, slot, None, False)
        rows = mgr.hub.since(0, addon="aprs")                      # the hub reads today's file: other tests' events are in it
        self.assertEqual([r["source"] for r in rows][-1:], ["SP9ABC-9"])
        rows = rows[-1:]
        self.assertEqual((rows[0]["addon"], rows[0]["freq_hz"]), ("aprs", 144_800_000))
        self.assertIn("49.0583", rows[0]["summary"])
        fake._play_and_record_slot.assert_not_called()

    def test_listen_to_data_plays_it_too(self) -> None:
        engine, fake, slot, mgr, audio = self._setup(listen=True)
        engine._process_one_slot(fake, slot, None, False)
        fake._play_and_record_slot.assert_called_once()


def _script(folder, body: str) -> str:
    """An executable Python script standing in for rtl_433."""
    import stat
    import sys
    path = os.path.join(folder, "fake_program")
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"#!{sys.executable}\n{body}")
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
    return path


@unittest.skipIf(os.name == "nt", "the stand-in program is a shebang script")
class LostReceiverTest(unittest.TestCase):
    """A stand-in program that ends like the real one when `here` (the "receiver") disappears."""

    def _run(self, addon="rtl_433", code=3, driver="auto"):
        from unittest import mock
        from falconsdr.addons import manager as mgr
        from falconsdr.config import AppConfig
        folder = tempfile.mkdtemp(dir=_HOME)
        here, runs = Path(folder) / "here", Path(folder) / "runs"
        here.touch()
        program = _script(folder, f"""import json, os, sys, time
open({str(runs)!r}, 'a').write('x')
print(json.dumps({{'model': 'Test', 'id': 1, 'temperature_C': 20.0}}), flush=True)
while os.path.exists({str(here)!r}): time.sleep(0.02)
sys.exit({code})
""")
        ended, events = [], []
        m = mgr.AddonManager(AppConfig(), on_stopped=ended.append)
        m.on_receiver = lambda event, _text, _id: events.append(event)
        m.on_failed = lambda _id, _why: events.append("failed")
        for name, value in (("_ESTABLISHED_S", 0.3), ("_LOST_RETRY_S", 0.05)):
            self.enterContext(mock.patch.object(mgr, name, value))
        self.enterContext(mock.patch.object(mgr.SoapyBackend, "_wait_for_reopen_cooldown", lambda: None))
        self.enterContext(mock.patch.object(mgr.AddonManager, "_receiver_present", staticmethod(lambda _d: here.exists() if driver == "auto" else None)))
        self.enterContext(mock.patch.object(m, "_runner_spec", lambda *_a: ([program], mgr.parse_rtl_433)))
        self.enterContext(mock.patch.object(m, "program", lambda _id: program))
        self.addCleanup(m.stop_external)
        m.start_external(addon, {"driver": driver, "device_args": ""})
        return m, here, (lambda: len(runs.read_text()) if runs.exists() else 0), ended, events

    def _until(self, check) -> None:
        import time
        until = time.monotonic() + 10
        while not check() and time.monotonic() < until:
            time.sleep(0.02)
        self.assertTrue(check())

    def test_the_add_on_goes_on_when_its_receiver_is_plugged_in_again(self) -> None:
        import time
        for addon, code, driver in (("rtl_433", 3, "auto"), ("wmbusmeters", 0, "auto"), ("vdl2", 0, "auto"), ("rtl_433", 1, "hackrf_native")):
            with self.subTest(addon=addon, driver=driver):
                m, here, runs, ended, events = self._run(addon, code, driver)
                self._until(lambda: runs() == 1)
                time.sleep(0.4)
                here.unlink()
                self._until(lambda: m.waiting(addon))
                time.sleep(0.3)
                self.assertEqual((m.running_ids, ended, events), ([addon], [], ["receiver_lost"]))      # the scanner does not take the receiver
                here.touch()
                self._until(lambda: not m.waiting(addon))
                self.assertEqual((m.running_ids, events), ([addon], ["receiver_lost", "receiver_back"]))
                m.stop_external(addon)
                self.assertEqual(m.running_ids, [])

    def test_stopping_it_while_it_waits_ends_the_waiting(self) -> None:
        import time
        m, here, runs, _ended, _events = self._run()
        self._until(lambda: runs() == 1)
        time.sleep(0.4)
        here.unlink()
        self._until(lambda: m.waiting("rtl_433"))
        m.stop_external("rtl_433")
        here.touch()
        time.sleep(0.3)
        self.assertEqual((m.running_ids, runs()), ([], 1))

    def test_a_program_that_keeps_ending_with_its_receiver_in_place_is_given_up(self) -> None:
        import time
        from falconsdr.addons import manager as mgr
        m, here, runs, ended, events = self._run()
        self._until(lambda: runs() == 1)
        time.sleep(0.4)
        here.unlink()
        self._until(lambda: m.waiting("rtl_433"))
        m._receiver_present = lambda _d: True               # plugged in, and still it ends at once
        self._until(lambda: ended == ["rtl_433"])
        self.assertEqual(events, ["receiver_lost", "failed"])
        self.assertLessEqual(runs(), mgr._MAX_RESTARTS + 1)

    def test_a_program_told_to_stop_after_a_while_is_finished(self) -> None:
        import time
        m, here, runs, ended, events = self._run(code=0)
        m._receiver_present = lambda _d: True
        self._until(lambda: runs() == 1)
        time.sleep(0.4)
        here.unlink()
        self._until(lambda: ended == ["rtl_433"])
        self.assertEqual((m.running_ids, events), ([], []))


@unittest.skipIf(os.name == "nt", "the stand-in program is a shebang script")
class BusyReceiverTest(unittest.TestCase):
    def test_a_receiver_that_is_still_busy_is_retried_and_then_works(self) -> None:
        import time
        from unittest import mock
        from falconsdr.addons import manager as mgr
        from falconsdr.config import AppConfig
        folder = tempfile.mkdtemp(dir=_HOME)
        counter = os.path.join(folder, "runs")
        program = _script(folder, f"""import sys, json, time
n = len(open({counter!r}).read()) if __import__('os').path.exists({counter!r}) else 0
open({counter!r}, 'a').write('x')
if n == 0:
    sys.stderr.write('usb_claim_interface error -6\\n'); sys.exit(2)
print(json.dumps({{'model': 'Test', 'id': 1, 'temperature_C': 20.0}}), flush=True)
time.sleep(30)
""")
        cfg = AppConfig()
        m = mgr.AddonManager(cfg)
        m.configure("rtl_433", {"path": program})
        with mock.patch.object(mgr, "_BUSY_RETRY_S", 0.1), mock.patch.object(mgr.SoapyBackend, "_wait_for_reopen_cooldown", lambda: None):
            m.start_external("rtl_433", {"driver": "auto", "device_args": ""})
            for _ in range(100):
                if m.hub.since(0):
                    break
                time.sleep(0.1)
            self.assertEqual(len(open(counter).read()), 2)               # started twice: the first said "busy"
            self.assertEqual(m.hub.since(0)[0]["model"], "Test")
            self.assertEqual(m.running_external, "rtl_433")
            m.stop_external()
        self.assertEqual(m.running_external, "")
        self.assertEqual(m.last_error, "")

    def test_a_program_that_fails_for_another_reason_is_reported_not_retried(self) -> None:
        import time
        from unittest import mock
        from falconsdr.addons import manager as mgr
        from falconsdr.config import AppConfig
        folder = tempfile.mkdtemp(dir=_HOME)
        program = _script(folder, "import sys\nsys.stderr.write('unknown option\\n'); sys.exit(3)\n")
        m = mgr.AddonManager(AppConfig())
        m.configure("rtl_433", {"path": program})
        with mock.patch.object(mgr.SoapyBackend, "_wait_for_reopen_cooldown", lambda: None):
            m.start_external("rtl_433", {"driver": "auto", "device_args": ""})
            for _ in range(100):
                if not m.running_external:
                    break
                time.sleep(0.1)
        self.assertIn("exit 3", m.last_error)
        self.assertIn("unknown option", m.last_error)


@unittest.skipIf(os.name == "nt", "the stand-in program is a shebang script")
class TwoReceiversTest(unittest.TestCase):
    """With several receivers an external add-on takes one; the others keep scanning."""
    def test_only_the_chosen_receiver_pauses_and_comes_back(self) -> None:
        import time
        from unittest import mock
        from falconsdr.addons import manager as mgr
        from falconsdr.config import AppConfig
        from falconsdr.controller import Controller
        folder = tempfile.mkdtemp(dir=_HOME)
        program = _script(folder, "import time\ntime.sleep(60)\n")
        cfg = AppConfig()
        cfg.debug_mode, cfg.device.driver = True, "simulated"
        cfg.device.extra_devices = [{"driver": "simulated", "device_args": "serial=2"}]
        ctl = Controller(cfg)
        ctl.addons.configure("rtl_433", {"path": program})
        try:
            with (mock.patch.object(mgr.SoapyBackend, "_wait_for_reopen_cooldown", lambda: None),
                  mock.patch.object(mgr.AddonManager, "_device_args", lambda self, a, d: [])):     # the receivers here are simulated
                ctl.start()
                self.assertEqual(len(ctl._engines), 2)
                first, second = ctl._engines
                ctl.run_addon("rtl_433", dongle=1)
                self.assertFalse(second.is_alive())
                self.assertTrue(first.is_alive())                        # the main receiver keeps scanning
                self.assertEqual(ctl.live()["addon"], "rtl_433")
                ctl.start()                                              # a no-op: the main receiver already scans
                self.assertTrue(first.is_alive())
                ctl.stop_addon()
                self.assertEqual(ctl.live()["addon"], "")
                time.sleep(0.5)
                self.assertTrue(ctl._engines[1].is_alive())
                self.assertIsNot(ctl._engines[1], second)                # a new engine took the receiver back
                self.assertIs(ctl._engines[0], first)
        finally:
            ctl.addons.stop_external()
            ctl.shutdown()

    def test_the_scanner_can_start_while_an_add_on_holds_the_other_receiver(self) -> None:
        import time
        from unittest import mock
        from falconsdr.addons import manager as mgr
        from falconsdr.antenna_range import OPEN_END_HZ, device_ranges
        from falconsdr.config import AppConfig
        from falconsdr.controller import Controller
        folder = tempfile.mkdtemp(dir=_HOME)
        program = _script(folder, "import time\ntime.sleep(60)\n")
        cfg = AppConfig()
        cfg.debug_mode, cfg.device.driver = True, "simulated"
        cfg.device.extra_devices = [{"driver": "simulated", "device_args": "serial=2"}]
        ctl = Controller(cfg)
        ctl.addons.configure("rtl_433", {"path": program, "receiver": 1})        # the add-on's own receiver
        try:
            with (mock.patch.object(mgr.SoapyBackend, "_wait_for_reopen_cooldown", lambda: None),
                  mock.patch.object(mgr.AddonManager, "_device_args", lambda self, a, d: [])):
                ctl.run_addon("rtl_433")                                 # no scanner running yet; receiver 1 from the setting
                self.assertEqual(device_ranges(cfg)[1], (OPEN_END_HZ, OPEN_END_HZ))      # it scans nothing
                ctl.start()
                self.assertEqual(len(ctl._engines), 2)
                self.assertTrue(ctl._engines[0].is_alive())
                self.assertFalse(ctl._engines[1].is_alive())             # its place is kept, not started
                self.assertTrue(ctl.live()["running"])
                ctl.stop_addon()
                time.sleep(0.5)
                self.assertTrue(ctl._engines[1].is_alive())              # the receiver is back in the scan
                self.assertNotIn(1, ctl._held)
                ctl.stop()
        finally:
            ctl.addons.stop_external()
            ctl.shutdown()

    def test_a_program_that_ends_by_itself_gives_its_receiver_back(self) -> None:
        import time
        from unittest import mock
        from falconsdr.addons import manager as mgr
        from falconsdr.config import AppConfig
        from falconsdr.controller import Controller
        folder = tempfile.mkdtemp(dir=_HOME)
        program = _script(folder, "import time\ntime.sleep(1.5)\n")             # exits 0 after a moment
        cfg = AppConfig()
        cfg.debug_mode, cfg.device.driver = True, "simulated"
        cfg.device.extra_devices = [{"driver": "simulated", "device_args": "serial=2"}]
        ctl = Controller(cfg)
        ctl.addons.configure("rtl_433", {"path": program, "receiver": 1})
        try:
            with (mock.patch.object(mgr.SoapyBackend, "_wait_for_reopen_cooldown", lambda: None),
                  mock.patch.object(mgr.AddonManager, "_device_args", lambda self, a, d: [])):
                ctl.start()
                ctl.run_addon("rtl_433")
                self.assertIn(1, ctl._held)
                for _ in range(100):
                    if 1 not in ctl._held:
                        break
                    time.sleep(0.1)
                self.assertNotIn(1, ctl._held)
                time.sleep(0.5)
                self.assertTrue(ctl._engines[1].is_alive())
        finally:
            ctl.addons.stop_external()
            ctl.shutdown()

    def test_with_one_receiver_the_scanner_cannot_start_while_an_add_on_holds_it(self) -> None:
        from unittest import mock
        from falconsdr.addons import manager as mgr
        from falconsdr.config import AppConfig
        from falconsdr.controller import Controller
        folder = tempfile.mkdtemp(dir=_HOME)
        program = _script(folder, "import time\ntime.sleep(60)\n")
        cfg = AppConfig()
        cfg.debug_mode, cfg.device.driver = True, "simulated"
        ctl = Controller(cfg)
        ctl.addons.configure("rtl_433", {"path": program})
        try:
            with (mock.patch.object(mgr.SoapyBackend, "_wait_for_reopen_cooldown", lambda: None),
                  mock.patch.object(mgr.AddonManager, "_device_args", lambda self, a, d: [])):
                ctl.run_addon("rtl_433")
                with self.assertRaises(RuntimeError):
                    ctl.start()
        finally:
            ctl.addons.stop_external()
            ctl.shutdown()

    def test_a_built_in_decoder_listens_only_on_its_receiver(self) -> None:
        from falconsdr.addons.manager import AddonManager
        from falconsdr.config import AppConfig
        m = AddonManager(AppConfig())
        m.configure("aprs", {"enabled": True, "receiver": 1})
        self.assertIsNone(m.claim(144_800_000, 0))
        self.assertIsNotNone(m.claim(144_800_000, 1))
        m.configure("aprs", {"receiver": -1})                        # any receiver again
        self.assertIsNotNone(m.claim(144_800_000, 0))


    def test_with_one_receiver_the_scanner_pauses_and_resumes(self) -> None:
        import time
        from unittest import mock
        from falconsdr.addons import manager as mgr
        from falconsdr.config import AppConfig
        from falconsdr.controller import Controller
        folder = tempfile.mkdtemp(dir=_HOME)
        program = _script(folder, "import time\ntime.sleep(60)\n")
        cfg = AppConfig()
        cfg.debug_mode, cfg.device.driver = True, "simulated"
        ctl = Controller(cfg)
        ctl.addons.configure("rtl_433", {"path": program})
        try:
            with (mock.patch.object(mgr.SoapyBackend, "_wait_for_reopen_cooldown", lambda: None),
                  mock.patch.object(mgr.AddonManager, "_device_args", lambda self, a, d: [])):     # the receivers here are simulated
                ctl.start()
                engine = ctl._engines[0]
                ctl.run_addon("rtl_433")
                self.assertFalse(engine.is_alive())
                ctl.stop_addon()
                time.sleep(0.5)
                self.assertTrue(ctl.live()["running"])
        finally:
            ctl.addons.stop_external()
            ctl.shutdown()


class InstallerTest(unittest.TestCase):
    """Installing from the author's release: only the tested file, checked, unpacked into FalconSDR's own folder."""

    def _fake_zip(self) -> bytes:
        import io
        import sys
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("rtl_433.exe" if sys.platform == "win32" else "rtl_433", "#!/bin/sh\n")
        return buf.getvalue()

    def _run(self, data: bytes, sha: str, start_output: str = "rtl_433 version 25.12"):
        import contextlib
        import io
        import time
        from pathlib import Path
        from unittest import mock
        from falconsdr.addons import install
        folder = Path(tempfile.mkdtemp(dir=_HOME))

        @contextlib.contextmanager
        def fake_urlopen(url):
            yield io.BytesIO(data)
        import types
        starts = types.SimpleNamespace(stdout="", stderr=start_output, returncode=0)
        with (mock.patch.object(install, "BIN_DIR", folder), mock.patch.object(install, "_urlopen", fake_urlopen),
              mock.patch.object(install.subprocess, "run", lambda *a, **k: starts),          # the check that the program starts (-V)
              mock.patch.object(install, "_rtl433_asset", lambda: ("https://example.invalid/rtl_433.zip", sha))):
            install.start("rtl_433")
            for _ in range(100):
                if not install.state("rtl_433")["running"]:
                    break
                time.sleep(0.05)
            return install.state("rtl_433"), folder / "rtl_433"

    def test_the_tested_download_is_unpacked_and_made_executable(self) -> None:
        import hashlib
        import os
        import sys
        data = self._fake_zip()
        st, where = self._run(data, hashlib.sha256(data).hexdigest())
        self.assertEqual(st["error"], "", st)
        exe = where / ("rtl_433.exe" if sys.platform == "win32" else "rtl_433")
        self.assertTrue(exe.is_file())
        if sys.platform != "win32":
            self.assertTrue(os.access(exe, os.X_OK))

    def test_a_download_that_does_not_start_is_reported_at_install_time(self) -> None:
        import hashlib
        data = self._fake_zip()
        st, _ = self._run(data, hashlib.sha256(data).hexdigest(), "dyld: Library not loaded: /opt/homebrew/opt/librtlsdr/lib/librtlsdr.0.dylib")
        self.assertIn("does not start", st["error"])
        self.assertIn("Library not loaded", st["error"])

    def test_another_file_than_the_tested_one_is_refused(self) -> None:
        st, where = self._run(self._fake_zip(), "0" * 64)
        self.assertIn("not the tested version", st["error"])
        self.assertFalse((where / "rtl_433").exists())

    def test_the_build_asks_for_what_is_missing_instead_of_failing_obscurely(self) -> None:
        import sys
        import time
        from unittest import mock
        from falconsdr.addons import install
        if sys.platform == "win32":
            self.skipTest("dumpvdl2 is built on Linux and macOS")
        with mock.patch.object(install, "which", lambda name: None):
            install.start("vdl2")
            for _ in range(100):
                if not install.state("vdl2")["running"]:
                    break
                time.sleep(0.05)
        st = install.state("vdl2")
        self.assertIn("Missing for the build", st["error"])
        self.assertTrue(st["hint"])
        install.uninstall("vdl2")

    def test_the_pinned_sources_are_the_ones_named_in_the_docs(self) -> None:
        from falconsdr.addons import install
        for name, url, sha in install._VDL2_SOURCES:
            self.assertIn("/tags/v", url)
            self.assertEqual(len(sha), 64)
        self.assertFalse(install.can_install("acars"))


class OptionsTest(unittest.TestCase):
    """The friendly settings become the program's flags - and only valid ones do."""
    def _manager(self):
        from falconsdr.addons.manager import AddonManager
        from falconsdr.config import AppConfig
        return AddonManager(AppConfig())

    def test_rtl_433_flags_follow_the_settings(self) -> None:
        m = self._manager()
        argv, _ = m._argv("rtl_433", "/x/rtl_433", {"driver": "auto", "device_args": ""})
        self.assertEqual(argv, ["/x/rtl_433", "-F", "json", "-F", "log", "-f", "433.92M", "-Y", "autolevel", "-Y", "magest"])
        m.configure("rtl_433", {"options": {"band": "433+868", "hop_s": 45, "gain": "28,5", "ppm": -3, "units": "si"}})
        argv, _ = m._argv("rtl_433", "/x/rtl_433", {"driver": "auto", "device_args": ""})
        self.assertEqual(argv[5:], ["-f", "433.92M", "-f", "868.3M", "-H", "45", "-g", "28.5", "-p", "-3", "-C", "si", "-Y", "autolevel", "-Y", "magest"])
        m.configure("rtl_433", {"extra_args": "-Y classic"})
        argv, _ = m._argv("rtl_433", "/x/rtl_433", {"driver": "auto", "device_args": ""})
        self.assertNotIn("autolevel", argv)
        self.assertEqual(argv[-2:], ["-Y", "classic"])
        m.configure("rtl_433", {"extra_args": "-Yclassic"})
        argv, _ = m._argv("rtl_433", "/x/rtl_433", {"driver": "auto", "device_args": ""})
        self.assertNotIn("autolevel", argv)
        # Mux runner path also gets -Y autolevel -Y magest by default and respects -Yclassic.
        m.configure("rtl_433", {"extra_args": "", "options": {"bands": ["wmbus", "868"]}})
        factory, _ = m._runner_spec("rtl_433", "/x/rtl_433", {"driver": "auto", "device_args": ""})
        mux = factory(lambda *_a: None, lambda *_a: None)
        self.assertIn("autolevel", mux._child_flags)
        self.assertIn("magest", mux._child_flags)
        m.configure("rtl_433", {"extra_args": "-Yclassic"})
        factory2, _ = m._runner_spec("rtl_433", "/x/rtl_433", {"driver": "auto", "device_args": ""})
        self.assertNotIn("autolevel", factory2(lambda *_a: None, lambda *_a: None)._child_flags)
        m.configure("rtl_433", {"extra_args": "", "options": {"band": "custom", "custom_mhz": "868,95 915"}})
        argv, _ = m._argv("rtl_433", "/x/rtl_433", {"driver": "auto", "device_args": ""})
        self.assertIn("868.95M", argv)
        self.assertEqual(argv.count("-f"), 2)

    def test_live_tuning_keeps_started_frequencies_when_bands_change_mid_run(self) -> None:
        m = self._manager()
        m.configure("rtl_433", {"options": {"bands": ["wmbus"]}})
        with m._lock:
            m._runs["rtl_433"] = {"runner": None, "since": 100.0, "cancelled": False, "timer": None,
                                  "freqs_hz": [868_950_000], "hop_s": 29}
        m.configure("rtl_433", {"options": {"bands": ["wmbus", "868"]}})
        lt = m.live_tuning("rtl_433")
        self.assertEqual(lt["active_freqs_hz"], [868_950_000])
        self.assertEqual(lt["all_freqs_hz"], [868_950_000])

    def test_vdl2_gets_gain_and_correction_before_the_channels(self) -> None:
        m = self._manager()
        m.configure("vdl2", {"options": {"gain": 40, "ppm": 12}})
        argv, _ = m._argv("vdl2", "/x/dumpvdl2", {"driver": "auto", "device_args": ""})
        i = argv.index("--gain")
        self.assertEqual(argv[i:i + 4], ["--gain", "40", "--correction", "12"])
        self.assertEqual(argv[-1], "136975000")

    def test_bad_values_are_refused_and_unknown_keys_ignored(self) -> None:
        m = self._manager()
        for bad in ({"band": "12"}, {"gain": 500}, {"ppm": "x"}, {"units": "furlongs"}, {"hop_s": 0}, {"custom_mhz": "433.92 abc"}):
            with self.assertRaises(ValueError, msg=bad):
                m.configure("rtl_433", {"options": bad})
        m.configure("rtl_433", {"options": {"; rm -rf /": "1", "ppm": 2}})            # not an option: dropped
        self.assertEqual(m.status()[2]["options"]["ppm"], 2)
        self.assertNotIn("; rm -rf /", m.status()[2]["options"])


class StatsTest(unittest.TestCase):
    def _store(self, home=(50.0, 21.0)):
        from pathlib import Path
        from falconsdr.addons.stats import StatsStore
        folder = Path(tempfile.mkdtemp(dir=_HOME))
        return StatsStore(folder, lambda: home), folder

    def test_counts_who_where_and_the_link_frames_apart(self) -> None:
        st, _ = self._store()
        t0 = 1_800_000_000.0
        for i in range(3):
            st.record({"addon": "vdl2", "kind": "vdl2", "layer": "acars", "registration": "SP-LWA", "label": "H1", "freq_hz": 136725000, "sig_level": -30.0, "ts": t0 + i})
        st.record({"addon": "vdl2", "kind": "vdl2", "layer": "acars", "registration": "OH-LXK", "label": "_d", "freq_hz": 136775000, "sig_level": -40.0, "ts": t0 + 4000})
        for i in range(5):
            st.record({"addon": "vdl2", "kind": "vdl2", "layer": "link", "freq_hz": 136725000, "ts": t0 + i})
        v = st.snapshot(0, now=t0 + 8000)["addons"]["vdl2"]
        self.assertEqual((v["n"], v["link"], v["distinct"]), (4, 5, 2))
        self.assertEqual(v["who"][0][:2], ["SP-LWA", 3])
        self.assertEqual(v["freq"][0], [136725000, 3, -30.0])
        self.assertEqual(dict(v["labels"]), {"H1": 3, "_d": 1})
        self.assertEqual(len(v["timeline"]), 2)                           # two different hours

    def test_range_aprs_distance_and_sensor_extremes(self) -> None:
        st, _ = self._store(home=(50.0, 21.0))
        now = 1_800_000_000.0
        st.record({"addon": "aprs", "kind": "aprs", "source": "SP9NEAR", "type": "position", "lat": 50.1, "lon": 21.0, "ts": now - 100})
        st.record({"addon": "aprs", "kind": "aprs", "source": "SP9FAR", "type": "position", "lat": 51.0, "lon": 21.0, "ts": now - 50})
        st.record({"addon": "aprs", "kind": "aprs", "source": "OLD", "type": "message", "ts": now - 40 * 86400})
        a = st.snapshot(1, now=now)["addons"]["aprs"]
        self.assertEqual((a["n"], a["pos"]), (2, 2))                       # the 40-day-old packet is outside 1 day
        bounded = st.snapshot(0, now=now, since=now - 41 * 86400, until=now - 39 * 86400)["addons"]["aprs"]
        self.assertEqual((bounded["n"], bounded["pos"]), (1, 0))            # custom bounds include only the old packet
        self.assertEqual(a["farthest"]["who"], "SP9FAR")
        self.assertAlmostEqual(a["farthest"]["km"], 111.2, delta=0.5)
        from falconsdr.addons.external import parse_rtl_433
        import json
        for temp, batt in ((20.0, 1), (24.0, 0)):
            ev, _ = parse_rtl_433(json.dumps({"model": "Nexus-T", "id": 7, "temperature_C": temp, "humidity": 50, "battery_ok": batt}))
            st.record({"addon": "rtl_433", "kind": "sensor", **ev, "ts": now})
        ev, _ = parse_rtl_433(json.dumps({"model": "Honeywell-Security", "id": 9, "state": "open", "tamper": 0, "battery_ok": 1}))
        st.record({"addon": "rtl_433", "kind": "sensor", **ev, "ts": now})
        sensors = {x["device"]: x for x in st.snapshot(1, now=now)["addons"]["rtl_433"]["sensors"]}
        s = sensors["Nexus-T #7"]
        self.assertEqual((s["n"], s["vmin"], s["vmax"], s["vavg"], s["batt"], s["category"], s["unit"]), (2, 20.0, 24.0, 22.0, 0, "thermometer", "°C"))
        self.assertEqual((sensors["Honeywell-Security #9"]["category"], sensors["Honeywell-Security #9"]["vmin"]), ("security", None))   # no number to chart

    def test_it_survives_a_restart_and_a_hub_keeps_link_frames_off_the_disk(self) -> None:
        from falconsdr.addons.events import EventHub
        from falconsdr.addons.stats import StatsStore
        st, folder = self._store()
        hub = EventHub(folder / "events", keep_days=7, stats=st)
        hub.publish("vdl2", {"kind": "vdl2", "layer": "link", "freq_hz": 136975000}, "link")
        hub.publish("vdl2", {"kind": "vdl2", "layer": "acars", "registration": "SP-LWA", "freq_hz": 136975000}, "msg")
        st.flush(force=True)
        again = StatsStore(folder, lambda: (0, 0)).snapshot(0)["addons"]["vdl2"]
        self.assertEqual((again["n"], again["link"]), (1, 1))
        lines = [line for f in (folder / "events").glob("events-*.jsonl") for line in f.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(lines), 1)                                   # only the message was written
        self.assertEqual(len(hub.since(0)), 2)                            # both are in the live list

    def test_the_first_start_counts_the_messages_already_on_disk(self) -> None:
        import json
        from pathlib import Path
        from falconsdr.addons.stats import StatsStore
        folder = Path(tempfile.mkdtemp(dir=_HOME))
        (folder / "events-2026-11-10.jsonl").write_text("\n".join(json.dumps(e) for e in (
            {"addon": "aprs", "kind": "aprs", "source": "SP9ABC", "type": "position", "ts": 1_800_000_000.0},
            {"addon": "aprs", "kind": "aprs", "source": "SP9ABC", "type": "message", "ts": 1_800_000_100.0})) + "\n", encoding="utf-8")
        st = StatsStore(folder / "stats")
        self.assertTrue(st.empty)
        self.assertEqual(st.backfill(folder), 2)
        self.assertEqual(st.snapshot(0)["addons"]["aprs"]["n"], 2)
        self.assertFalse(StatsStore(folder / "stats").empty)             # and it is kept on disk

    def test_statistics_written_before_sensors_were_classified_still_load(self) -> None:
        import json
        from pathlib import Path
        from falconsdr.addons.stats import StatsStore
        folder = Path(tempfile.mkdtemp(dir=_HOME))
        old = {"1800000000": {"rtl_433": {"n": 2, "link": 0, "last": 1800000001.0, "freq": {}, "lvl": {}, "who": {}, "labels": {}, "types": {}, "pos": 0,
               "sensors": {"Nexus-T #7": {"n": 2, "tn": 2, "tsum": 40.0, "last": 1800000001.0, "tmin": 19.0, "tmax": 21.0, "batt": 1}}}}}
        (folder / "stats-2027-01-15.json").write_text(json.dumps(old), encoding="utf-8")
        s = StatsStore(folder).snapshot(0)["addons"]["rtl_433"]["sensors"][0]
        self.assertEqual((s["device"], s["vmin"], s["vmax"], s["vavg"], s["unit"]), ("Nexus-T #7", 19.0, 21.0, 20.0, "°C"))

    def test_a_flood_of_link_frames_does_not_push_messages_out_of_the_list(self) -> None:
        from falconsdr.addons.events import EventHub
        hub = EventHub(None, ring=50)
        hub.publish("vdl2", {"kind": "vdl2", "layer": "acars", "registration": "SP-LWA"}, "msg")
        for _ in range(2000):
            hub.publish("vdl2", {"kind": "vdl2", "layer": "link"}, "link")
        self.assertTrue(any(e.get("registration") == "SP-LWA" for e in hub.since(0, limit=5000)))


class ScheduleTest(unittest.TestCase):
    """The schedule with several receivers and add-ons (schedule.assignments and what the engines make of it)."""
    MON_10 = None

    def _config(self):
        from falconsdr.config import AppConfig, ScheduleEntry, VfoRangeConfig
        cfg = AppConfig()
        cfg.bands = [VfoRangeConfig(id="a", start_hz=118_000_000, stop_hz=118_200_000, step_hz=25_000, label="A"),
                     VfoRangeConfig(id="b", start_hz=130_000_000, stop_hz=130_200_000, step_hz=25_000, label="B")]
        cfg.schedule.enabled = True
        cfg.schedule.entries = [ScheduleEntry(start="08:00", end="16:00", band_ids=["a"], name="day"),
                                ScheduleEntry(start="00:00", end="00:00", receivers=[1], band_ids=["b"], name="b on 2"),
                                ScheduleEntry(start="20:00", end="06:00", addon="vdl2", receivers=[2], name="night")]
        return cfg

    def test_each_receiver_gets_its_own_plan(self) -> None:
        import datetime as dt
        from falconsdr import schedule
        cfg = self._config()
        day = schedule.assignments(cfg, 3, now=dt.datetime(2026, 11, 16, 10, 0))             # Monday 10:00
        self.assertEqual([[b.id for b in p.bands] for p in day], [["a"], ["b"], ["a"]])
        self.assertEqual([p.group for p in day], [(0, 2), (1,), (0, 2)])                    # 0 and 2 split A; 1 scans B alone
        night = schedule.assignments(cfg, 3, now=dt.datetime(2026, 11, 16, 22, 0))
        self.assertEqual([p.addon for p in night], ["", "", "vdl2"])
        self.assertEqual([[b.id for b in p.bands] for p in night], [[], ["b"], []])          # outside the day range: nothing shared
        self.assertEqual(night[0].group, (0,))

    def test_an_add_on_that_cannot_run_does_not_waste_the_receiver(self) -> None:
        import datetime as dt
        from falconsdr import schedule
        cfg = self._config()
        plans = schedule.assignments(cfg, 3, now=dt.datetime(2026, 11, 16, 22, 0), addon_ok=lambda a: False)
        self.assertEqual([p.addon for p in plans], ["", "", ""])
        cfg.schedule.outside = "normal"
        again = schedule.assignments(cfg, 3, now=dt.datetime(2026, 11, 16, 22, 0), addon_ok=lambda a: False)
        self.assertEqual([b.id for b in again[2].bands], ["a", "b"])                         # follows "as usual"

    def test_without_receivers_named_the_add_on_goes_to_its_own_receiver_and_the_first_entry_wins(self) -> None:
        import datetime as dt
        from falconsdr import schedule
        from falconsdr.config import ScheduleEntry
        cfg = self._config()
        cfg.schedule.entries = [ScheduleEntry(start="00:00", end="00:00", addon="rtl_433"), ScheduleEntry(start="00:00", end="00:00", addon="vdl2")]
        plans = schedule.assignments(cfg, 2, now=dt.datetime(2026, 11, 16, 12, 0), addon_receiver=lambda a: 1)
        self.assertEqual([p.addon for p in plans], ["", "rtl_433"])                           # both want receiver 1: the first wins
        held = schedule.assignments(cfg, 2, held={1}, now=dt.datetime(2026, 11, 16, 12, 0), addon_receiver=lambda a: 1)
        self.assertTrue(held[1].held and not held[1].addon)

    def test_an_old_schedule_behaves_as_before(self) -> None:
        import datetime as dt
        from falconsdr import schedule
        cfg = self._config()
        cfg.schedule.entries = cfg.schedule.entries[:1]                                      # only "day", for everyone
        plans = schedule.assignments(cfg, 2, now=dt.datetime(2026, 11, 16, 10, 0))
        bands, memory = schedule.scan_selection(cfg, dt.datetime(2026, 11, 16, 10, 0))
        self.assertEqual([b.id for b in plans[0].bands], [b.id for b in bands])
        self.assertEqual(plans[0].group, (0, 1))
        cfg.schedule.enabled = False
        self.assertEqual([b.id for b in schedule.assignments(cfg, 2)[1].bands], ["a", "b"])

    def test_the_engines_scan_what_their_receiver_was_given(self) -> None:
        from falconsdr.scanner_engine import ScannerEngine, SharedFrequencies
        cfg = self._config()
        cfg.schedule.entries = cfg.schedule.entries[:2]                                      # "day" may be off at test time: use all-day ones
        cfg.schedule.entries[0].start = cfg.schedule.entries[0].end = "00:00"
        cfg.device.extra_devices = [{"driver": "simulated"}]
        shared = SharedFrequencies()
        engines = [ScannerEngine(cfg, [], [], share=(k, 2), shared=shared) for k in range(2)]
        for e in engines:
            e._rebuild_windows()
        freqs = [sorted(f for w in e._default_lane.windows for f in w.freqs) for e in engines]
        # (edge probes reach a little past a band's ends, so "near" is enough)
        self.assertTrue(freqs[0] and all(117_500_000 <= f <= 118_700_000 for f in freqs[0]))   # A on the first receiver only
        self.assertTrue(freqs[1] and all(129_500_000 <= f <= 130_700_000 for f in freqs[1]))   # B on the second only

    def test_scheduled_builtin_decoders_scan_and_claim_without_global_toggle(self) -> None:
        import datetime as dt
        from unittest import mock
        from falconsdr import schedule
        from falconsdr.addons.manager import AddonManager
        from falconsdr.config import AppConfig, ScheduleEntry
        from falconsdr.controller import Controller
        from falconsdr.models import Modulation
        from falconsdr.scanner_engine import ScannerEngine

        cfg = AppConfig()
        cfg.bands = []
        cfg.memory_list_enabled = False
        cfg.addons.enabled = []
        cfg.addons.receivers = {"aprs": 0}
        cfg.addons.aprs_frequencies_hz = [144_800_000]
        cfg.addons.sstv_frequencies_hz = [144_500_000, 14_230_000]
        cfg.device.extra_devices = [{"driver": "simulated"}]
        cfg.schedule.enabled = True
        cfg.schedule.entries = [
            ScheduleEntry(start="00:00", end="00:00", receivers=[1], decoders=["aprs", "sstv", "cw"], name="ham"),
        ]

        # schedule.assignments filters decoders through decoder_ok and includes them in plan_signature.
        plans = schedule.assignments(cfg, 2, now=dt.datetime(2026, 11, 16, 12, 0), decoder_ok=lambda d: d != "cw")
        self.assertEqual(plans[0].decoders, ())
        self.assertEqual(plans[1].decoders, ("aprs", "sstv"))
        sig_with = schedule.plan_signature(plans)
        cfg.schedule.entries[0].decoders = ["aprs"]
        self.assertNotEqual(sig_with, schedule.plan_signature(schedule.assignments(cfg, 2, decoder_ok=lambda d: d != "cw")))
        cfg.schedule.entries[0].decoders = ["aprs", "sstv", "cw"]

        # AddonManager.decoder_bands gives single-frequency entries with the right modulation.
        addons = AddonManager(cfg, lambda _m: None)
        self.assertTrue(addons.can_decode("aprs"))
        sstv_bands = addons.decoder_bands("sstv")
        self.assertEqual([(b.start_hz, b.stop_hz, b.modulation) for b in sstv_bands],
                         [(144_500_000, 144_500_000, Modulation.NFM), (14_230_000, 14_230_000, Modulation.USB)])

        # claim() activates a scheduled decoder even while globally off and assigned to another receiver.
        self.assertIsNone(addons.claim(144_800_000, 1))
        claim = addons.claim(144_800_000, 1, extra_enabled=("aprs",))
        self.assertIsNotNone(claim)
        self.assertEqual((claim.addon_id, claim.modulation), ("aprs", Modulation.NFM))

        # Engine rebuilds windows with scheduled decoder frequencies when it has no bands of its own.
        eng = ScannerEngine(cfg, [], [], share=(1, 2))
        eng.addons = addons
        with mock.patch.object(addons, "can_decode", side_effect=lambda d: d == "aprs"):
            eng._rebuild_windows()
        freqs = sorted(f for w in eng._default_lane.windows for f in w.freqs)
        self.assertEqual(freqs, [144_800_000])
        self.assertEqual(eng._scheduled_decoders, ("aprs",))

        # Controller.schedule_now reports active decoders and marks the receiver as scanning.
        ctl = Controller(cfg)
        try:
            with mock.patch.object(ctl.addons, "can_decode", side_effect=lambda d: d == "aprs"):
                now = {r["receiver"]: r for r in ctl.schedule_now()}
            self.assertFalse(now[0]["scanning"])
            self.assertTrue(now[1]["scanning"])
            self.assertEqual(now[1]["decoders"], ["aprs"])
        finally:
            ctl.shutdown()

    @unittest.skipIf(os.name == "nt", "the stand-in program is a shebang script")
    def test_the_controller_starts_and_stops_a_scheduled_add_on_and_respects_a_manual_stop(self) -> None:
        import time
        from unittest import mock
        from falconsdr.addons import manager as mgr
        from falconsdr.config import AppConfig, ScheduleEntry
        from falconsdr.controller import Controller
        folder = tempfile.mkdtemp(dir=_HOME)
        program = _script(folder, "import time\ntime.sleep(60)\n")
        cfg = AppConfig()
        cfg.debug_mode, cfg.device.driver = True, "simulated"
        cfg.device.extra_devices = [{"driver": "simulated", "device_args": "serial=2"}]
        cfg.schedule.enabled = True
        cfg.schedule.entries = [ScheduleEntry(start="00:00", end="00:00", addon="rtl_433", receivers=[1], name="always")]
        ctl = Controller(cfg)
        ctl.addons.configure("rtl_433", {"path": program})
        try:
            with (mock.patch.object(mgr.SoapyBackend, "_wait_for_reopen_cooldown", lambda: None),
                  mock.patch.object(mgr.AddonManager, "_device_args", lambda self, a, d: [])):
                ctl.start()
                ctl.reconcile_schedule()
                self.assertEqual(ctl.addons.running_ids, ["rtl_433"])
                self.assertEqual(ctl._addon_dongles, {"rtl_433": 1})
                self.assertTrue(ctl._engines[0].is_alive() and not ctl._engines[1].is_alive())
                now = {r["receiver"]: r for r in ctl.schedule_now()}
                self.assertEqual((now[1]["addon"], now[1]["by_schedule"]), ("rtl_433", True))
                ctl.stop_addon("rtl_433")                                    # the user stops it
                ctl.reconcile_schedule()
                self.assertEqual(ctl.addons.running_ids, [])                 # and the schedule leaves it stopped...
                cfg.schedule.entries[0].end = "00:01"
                ctl.reconcile_schedule()
                ctl.reconcile_schedule()                                     # ...until its range is over
                self.assertEqual(ctl._sched_suppressed, {})
                cfg.schedule.enabled = False
                ctl.reconcile_schedule()
                self.assertEqual(ctl.addons.running_ids, [])
        finally:
            ctl.addons.stop_external()
            ctl.shutdown()

    @unittest.skipIf(os.name == "nt", "the stand-in program is a shebang script")
    def test_two_add_ons_run_at_once_on_different_receivers(self) -> None:
        from unittest import mock
        from falconsdr.addons import manager as mgr
        from falconsdr.config import AppConfig
        from falconsdr.controller import Controller
        folder = tempfile.mkdtemp(dir=_HOME)
        program = _script(folder, "import time\ntime.sleep(60)\n")
        cfg = AppConfig()
        cfg.debug_mode, cfg.device.driver = True, "simulated"
        cfg.device.extra_devices = [{"driver": "simulated", "device_args": "serial=2"}]
        ctl = Controller(cfg)
        ctl.addons.configure("rtl_433", {"path": program, "receiver": 0})
        ctl.addons.configure("vdl2", {"path": program, "receiver": 1})
        try:
            with (mock.patch.object(mgr.SoapyBackend, "_wait_for_reopen_cooldown", lambda: None),
                  mock.patch.object(mgr.AddonManager, "_device_args", lambda self, a, d: [])):
                ctl.run_addon("rtl_433")
                ctl.run_addon("vdl2")
                self.assertEqual(sorted(ctl.addons.running_ids), ["rtl_433", "vdl2"])
                with self.assertRaises(RuntimeError):
                    ctl.run_addon("rtl_433")
                ctl.stop_addon("rtl_433")
                self.assertEqual(ctl.addons.running_ids, ["vdl2"])
                self.assertEqual(ctl._held, {1})
        finally:
            ctl.addons.stop_external()
            ctl.shutdown()


class NotifyTest(unittest.TestCase):
    def _rule(self, **kw):
        from falconsdr.notifier import clean_rule
        base = {"name": "r", "source": "message", "channels": ["c1"], "cooldown_s": 0}
        return clean_rule({**base, **kw}, {"c1"})

    def test_matching(self) -> None:
        from falconsdr.notifier import matches
        sensor = {"addon": "rtl_433", "kind": "sensor", "model": "Nexus-T", "device_id": 7, "fields": {"temperature_C": -2.5, "battery_ok": 0}, "summary": "Nexus-T #7"}
        self.assertTrue(matches(self._rule(metric="temperature_C", op="<", value=0), "message", sensor))
        self.assertFalse(matches(self._rule(metric="temperature_C", op=">", value=0), "message", sensor))
        self.assertTrue(matches(self._rule(metric="battery_ok", op="<", value=1), "message", sensor))
        self.assertFalse(matches(self._rule(metric="humidity", op="<", value=99), "message", sensor))      # no such reading
        acars = {"addon": "acars", "kind": "acars", "registration": "SP-LWA", "flight": "LO123", "label": "H1", "text": "FUEL LOW", "freq_hz": 131_725_000,
                 "summary": "SP-LWA LO123 [H1] FUEL LOW"}
        self.assertTrue(matches(self._rule(addons=["acars"], text_any="mayday, fuel low"), "message", acars))
        self.assertFalse(matches(self._rule(addons=["vdl2"]), "message", acars))
        self.assertTrue(matches(self._rule(who="sp-lwa", label="H1", freq_mhz=131.725), "message", acars))
        self.assertFalse(matches(self._rule(freq_mhz=131.825), "message", acars))
        self.assertFalse(matches(self._rule(source="recording"), "message", acars))                        # another source
        aprs = {"addon": "aprs", "kind": "aprs", "source": "SP9ABC", "lat": 50.0, "lon": 21.5, "summary": "x"}
        self.assertTrue(matches(self._rule(within_km=100), "message", aprs, home=(50.0, 21.0)))           # about 36 km
        self.assertFalse(matches(self._rule(within_km=10), "message", aprs, home=(50.0, 21.0)))
        self.assertFalse(matches(self._rule(within_km=100), "message", aprs, home=(0.0, 0.0)))            # no home set: cannot know
        self.assertTrue(matches(self._rule(source="system", event="addon_failed"), "system", {"event": "addon_failed"}))
        self.assertTrue(matches(self._rule(source="transcript", text_any="mayday"), "transcript", {"text": "Mayday mayday", "freq_hz": 121_500_000}))

    def _notifier(self, cooldown=0):
        from falconsdr.config import AppConfig
        from falconsdr.notifier import Notifier, clean_channel
        cfg = AppConfig()
        cfg.notify.enabled = True
        cfg.notify.channels = [clean_channel({"id": "c1", "type": "webhook", "name": "hook", "settings": {"url": "http://127.0.0.1:9/x"}})]
        cfg.notify.rules = [self._rule(id="r1", name="Frost", metric="temperature_C", op="<", value=0, cooldown_s=cooldown)]
        sent = []
        import threading
        done = threading.Event()
        def sender(channel, title, message, payload, extras=None):
            sent.append((channel["name"], title, message))
            done.set()
            return ""
        return cfg, Notifier(cfg, sender=sender), sent, done

    def test_a_match_is_sent_once_per_cooldown_and_per_device(self) -> None:
        import time
        cfg, n, sent, done = self._notifier(cooldown=3600)
        ev = {"addon": "rtl_433", "kind": "sensor", "model": "Nexus-T", "device_id": 7, "fields": {"temperature_C": -3}, "summary": "Nexus-T #7: -3 °C"}
        n.on_message(ev)
        n.on_message(ev)                                                    # same device inside the cooldown: dropped
        n.on_message({**ev, "device_id": 8, "summary": "Nexus-T #8: -3 °C"})   # another device: its own
        self.assertTrue(done.wait(5))
        time.sleep(0.2)
        self.assertEqual(len(n.since(0)), 2)
        self.assertEqual([m for _, _, m in sent][0], "Nexus-T #7: -3 °C")
        self.assertEqual(n.since(0)[0]["results"], {"hook": "ok"})

    def _failing(self, *failures, after=0.05):
        """A notifier whose first sends fail with `failures`, with one notification handed in."""
        import time
        from unittest import mock
        from falconsdr import notifier
        self.enterContext(mock.patch.object(notifier, "_RETRY_AFTER_S", (after,) * 3))
        cfg, n, sent, _ = self._notifier()
        tries, left = [], list(failures)
        def sender(channel, title, message, payload, extras=None):
            tries.append(dict(channel["settings"]))
            if left:
                raise left.pop(0)
            return ""
        n._send = sender
        n.on_message({"addon": "rtl_433", "kind": "sensor", "model": "N", "device_id": 1, "fields": {"temperature_C": -3}, "summary": "cold"})
        def result(want: str) -> str:
            until = time.monotonic() + 5
            while time.monotonic() < until and not n.since(0)[0]["results"].get("hook", "").startswith(want):
                time.sleep(0.01)
            return n.since(0)[0]["results"].get("hook", "")
        return cfg, n, tries, result

    def test_a_notification_is_tried_again_after_a_temporary_failure(self) -> None:
        from falconsdr.notifier import SendError
        _, n, tries, result = self._failing(SendError("timed out"), SendError("HTTP 503", 503))
        self.assertEqual(result("ok"), "ok")
        self.assertEqual((len(tries), n._retrying), (3, 0))

    def test_retries_end_and_a_refusal_is_not_repeated(self) -> None:
        import time
        from falconsdr.notifier import SendError
        _, n, tries, result = self._failing(*[SendError("timed out")] * 9)
        self.assertEqual(result("error"), "error: timed out")
        self.assertEqual((len(tries), n._retrying), (4, 0))
        _, n, tries, result = self._failing(SendError("HTTP 401", 401))
        self.assertEqual(result("error"), "error: HTTP 401")
        time.sleep(0.2)
        self.assertEqual(len(tries), 1)

    def test_a_retry_uses_the_channel_as_it_is_by_then(self) -> None:
        import time
        from falconsdr.notifier import SendError
        cfg, n, tries, result = self._failing(SendError("timed out"), after=0.6)
        self.assertEqual(result("retry"), "retry: timed out")
        cfg.notify.channels[0] = {**cfg.notify.channels[0], "enabled": False}
        self.assertEqual(result("error"), "error: timed out")
        time.sleep(0.2)
        self.assertEqual((len(tries), n._retrying), (1, 0))

    def test_nothing_is_sent_when_off_or_when_nothing_matches(self) -> None:
        cfg, n, sent, done = self._notifier()
        ev = {"addon": "rtl_433", "kind": "sensor", "model": "N", "device_id": 1, "fields": {"temperature_C": 5}, "summary": "warm"}
        n.on_message(ev)
        cfg.notify.enabled = False
        n.on_message({**ev, "fields": {"temperature_C": -9}})
        self.assertEqual(n.since(0), [])

    def test_a_rule_cannot_flood(self) -> None:
        cfg, n, sent, done = self._notifier()
        for i in range(60):
            n.on_message({"addon": "rtl_433", "kind": "sensor", "model": "N", "device_id": i, "fields": {"temperature_C": -1}, "summary": f"d{i}"})
        self.assertLessEqual(len(n.since(0)), 6)                           # at most 6 a minute per rule

    def test_a_burst_on_one_frequency_is_one_notice_and_the_next_one_says_how_many_were_held_back(self) -> None:
        from falconsdr.config import AppConfig
        from falconsdr.notifier import MIN_COOLDOWN_S, Notifier
        cfg = AppConfig()
        cfg.notify.enabled = True
        cfg.notify.rules = [self._rule(id="r1", name="Alert", source="recording", freq_mhz=121.5, cooldown_s=0)]   # "no limit" is clamped
        self.assertEqual(cfg.notify.rules[0]["cooldown_s"], MIN_COOLDOWN_S)
        n = Notifier(cfg, sender=lambda *a: None)
        for _ in range(8):                                                  # eight transmissions in a few seconds
            n.on_recording(121_500_000, "", "/x.wav")
        n.settle()
        self.assertEqual(len(n.since(0)), 1)
        for key in list(n._cooldown):                                       # the quiet period passes
            n._cooldown[key] -= MIN_COOLDOWN_S + 1
        n.on_recording(121_500_000, "", "/x.wav")
        n.settle()
        items = n.since(0)
        self.assertEqual(len(items), 2)
        self.assertIn("+7 ", items[1]["message"])             # in whichever language is set

    def test_discord_and_slack_webhooks_get_their_own_json(self) -> None:
        from falconsdr.notifier import webhook_body
        d = webhook_body("https://discord.com/api/webhooks/123/abc", "Alert", "SP-LWA fuel", {"rule": "x"})
        self.assertEqual(d["content"], "**Alert**\nSP-LWA fuel")
        self.assertEqual(d["allowed_mentions"], {"parse": []})                          # @everyone in a radio message must not ping
        self.assertEqual(len(webhook_body("https://discord.com/api/webhooks/1/a", "t", "x" * 5000, {})["content"]), 2000)
        self.assertIn("text", webhook_body("https://hooks.slack.com/services/T/B/x", "Alert", "m", {}))
        own = webhook_body("http://192.168.1.5:8123/hook", "Alert", "m", {"rule": "x"})
        self.assertEqual((own["title"], own["rule"]), ("Alert", "x"))
        self.assertIn("title", webhook_body("https://discord.com.evil.example/api/webhooks/1/a", "t", "m", {}))   # not Discord
        self.assertIn("text", webhook_body("https://chat.example.org/hooks/x", "t", "m", {}, {"format": "slack"}))   # Mattermost etc.
        self.assertIn("title", webhook_body("https://hooks.slack.com/services/x", "t", "m", {}, {"format": "falconsdr"}))
        card = webhook_body("https://x.example/wf", "Alert", "m", {}, {"format": "teams"})["attachments"][0]
        self.assertEqual((card["contentType"], card["content"]["body"][1]["text"]), ("application/vnd.microsoft.card.adaptive", "m"))

    def test_pagerduty_channel(self) -> None:
        from falconsdr.notifier import PAGERDUTY_URL, clean_channel, webhook_body
        with self.assertRaises(ValueError):
            clean_channel({"type": "webhook", "settings": {"format": "pagerduty"}})            # no integration key
        c = clean_channel({"type": "webhook", "settings": {"format": "pagerduty", "secret": "R0UT", "severity": "bogus"}})
        self.assertEqual((c["settings"]["url"], c["settings"]["severity"]), (PAGERDUTY_URL, "warning"))
        body = webhook_body(c["settings"]["url"], "Fuel", "SP-LWA", {"rule": "r", "source": "message", "event": {"x": 1}}, c["settings"])
        self.assertEqual((body["routing_key"], body["event_action"], body["payload"]["summary"], body["payload"]["severity"]),
                         ("R0UT", "trigger", "Fuel: SP-LWA", "warning"))
        self.assertEqual(webhook_body("u", "t", "m", {"source": "test"}, c["settings"])["payload"]["severity"], "info")

    def test_json_template_is_checked_and_filled_safely(self) -> None:
        from falconsdr.notifier import clean_channel, webhook_body
        for bad in ("", "{not json", '{"a": "{{nope}}"}'):
            with self.assertRaises(ValueError, msg=bad):
                clean_channel({"type": "webhook", "settings": {"url": "http://h/x", "format": "template", "template": bad}})
        s = clean_channel({"type": "webhook", "settings": {"url": "http://h/x", "format": "template", "secret": "K",
                           "template": '{"t": "{{title}}: {{message}}", "f": "{{frequency_mhz}}", "e": "{{event}}", "k": ["{{ secret }}"]}'}})["settings"]
        body = webhook_body("http://h/x", 'A "quote" }', "{{secret}}", {"rule": "r", "source": "recording", "event": {"freq_hz": 121_500_000}}, s)
        self.assertEqual(body, {"t": 'A "quote" }: {{secret}}', "f": 121.5, "e": {"freq_hz": 121_500_000}, "k": ["K"]})   # a message never expands a field

    def test_channels_are_checked_and_secrets_stay_masked(self) -> None:
        from falconsdr.notifier import MASK, clean_channel, mask
        for bad in ({"type": "ntfy", "settings": {"topic": "bad topic!"}}, {"type": "webhook", "settings": {"url": "ftp://x"}},
                    {"type": "telegram", "settings": {"token": "", "chat_id": "1"}}, {"type": "mqtt", "settings": {"host": ""}}, {"type": "carrier-pigeon", "settings": {}}):
            with self.assertRaises(ValueError, msg=bad):
                clean_channel(bad)
        saved = clean_channel({"type": "telegram", "settings": {"token": "123:ABC", "chat_id": "42"}})
        shown = mask([saved])[0]
        self.assertEqual(shown["settings"]["token"], MASK)
        again = clean_channel({**shown}, saved)                            # the browser sends the mask back unchanged
        self.assertEqual(again["settings"]["token"], "123:ABC")
        self.assertEqual(clean_channel({**shown, "settings": {**shown["settings"], "token": "999:NEW"}}, saved)["settings"]["token"], "999:NEW")
        pd = clean_channel({"type": "webhook", "settings": {"format": "pagerduty", "secret": "R0UT"}})
        self.assertEqual(mask([pd])[0]["settings"]["secret"], MASK)
        self.assertEqual(clean_channel(mask([pd])[0], pd)["settings"]["secret"], "R0UT")

    def test_the_http_channels_post_what_the_service_expects(self) -> None:
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from falconsdr.notifier import clean_channel, send
        got = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                got.append((self.path, dict(self.headers), json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
            def log_message(self, *a): pass
        srv = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            send(clean_channel({"type": "ntfy", "settings": {"server": base, "topic": "falcon", "token": "tk"}}), "T", "Zażółć gęślą", {})
            send(clean_channel({"type": "telegram", "settings": {"token": "1:AB", "chat_id": "42", "api_base": base}}), "T", "M", {})
            send(clean_channel({"type": "webhook", "settings": {"url": base + "/hook", "header_name": "X-Key", "header_value": "s3"}}), "T", "M", {"rule": "r"})
        finally:
            srv.shutdown()
        (p1, h1, b1), (p2, h2, b2), (p3, h3, b3) = got
        self.assertEqual((p1, b1["topic"], b1["message"], h1["Authorization"]), ("/", "falcon", "Zażółć gęślą", "Bearer tk"))
        self.assertEqual((p2, b2["chat_id"], b2["text"]), ("/bot1:AB/sendMessage", "42", "T\nM"))
        self.assertEqual((p3, b3["rule"], h3["X-Key"]), ("/hook", "r", "s3"))

    def test_rules_of_older_versions_and_typed_frequencies(self) -> None:
        from falconsdr.models import fmt_channel
        from falconsdr.notifier import matches, parse_freqs
        old = self._rule(name="Odczyt czujnika przekracza wartość (ustaw ją poniżej)", freq_mhz=121.5)
        self.assertEqual((old["name"], old["freqs"], old["delivery"], old["importance"]), ("Odczyt czujnika przekracza wartość", [121.5], "now", "normal"))
        self.assertEqual(self._rule(name="Activity (set it below)")["name"], "Activity")
        self.assertEqual(parse_freqs("121,5; 126.8, 130.875"), [121.5, 126.8, 130.875])
        self.assertEqual((fmt_channel(121_500_000), fmt_channel(118_008_333), fmt_channel(446_006_250)), ("121.500", "118.010", "446.00625"))
        r = self._rule(source="recording", freqs=[121.5], folder="TWR")
        folders = {"TWR": [126_800_000]}
        self.assertTrue(matches(r, "recording", {"freq_hz": 126_801_000}, folders=folders))      # a folder's channel
        self.assertTrue(matches(r, "recording", {"freq_hz": 121_500_000}, folders=folders))      # or a listed frequency
        self.assertFalse(matches(r, "recording", {"freq_hz": 130_000_000}, folders=folders))
        disk = self._rule(source="system", event="disk_low", disk_gb=5)
        self.assertTrue(matches(disk, "system", {"event": "disk_low", "free_gb": 3}))
        self.assertFalse(matches(disk, "system", {"event": "disk_low", "free_gb": 30}))
        lost = self._rule(source="system", event="receiver_lost")
        self.assertTrue(matches(lost, "system", {"event": "receiver_back"}))
        self.assertFalse(matches({**lost, "also_back": False}, "system", {"event": "receiver_back"}))

    def _live(self, rules, **kw):
        from falconsdr.config import AppConfig
        from falconsdr.notifier import Notifier, clean_channel
        cfg = AppConfig()
        cfg.notify.enabled = True
        cfg.notify.channels = [clean_channel({"id": "c1", "type": "webhook", "name": "hook", "settings": {"url": "http://127.0.0.1:9/x"}})]
        cfg.notify.rules = rules
        sent = []
        return cfg, Notifier(cfg, sender=lambda c, title, msg, payload, extras=None: sent.append((title, msg, extras)) or "", **kw), sent

    def test_speech_filter_and_waiting_for_the_transcript(self) -> None:
        import time
        info = {"/a.wav": {"duration": 6.0, "speech": 0.9}, "/noise.wav": {"duration": 9.0, "speech": 0.1}}
        rule = self._rule(id="r1", name="Speech", source="recording", speech_only=True, transcript_wait_s=60, attach_audio=True)
        cfg, n, sent = self._live([rule], recording_info=lambda path, measure: info.get(path, {}), transcriber_ready=lambda: True)
        n.on_recording(121_500_000, "TWR", "/noise.wav", "noise.wav")
        n.on_recording(121_500_000, "TWR", "/a.wav", "a.wav")
        n.settle()
        self.assertEqual(n.since(0), [])                                   # noise dropped, speech waits for its transcript
        n.on_transcript(121_500_000, "LOT123 cleared to land", "/a.wav", "a.wav", "ok", "TWR")
        time.sleep(0.2)
        [item] = n.since(0)
        self.assertIn("TWR · 121.500 MHz · 6 s", item["message"])
        self.assertIn("LOT123 cleared to land", item["message"])
        self.assertTrue(item["audio"])
        self.assertEqual(sent[0][2]["audio"], "/a.wav")
        n._cooldown.clear()                                                # the quiet period passes
        n.on_recording(121_500_000, "TWR", "/a.wav", "b.wav")              # a transcript that never comes: sent when the wait ends
        n.settle()
        for waits in n._pending.values():
            waits[0] = (*waits[0][:4], 0.0)
        n._expire_waits(time.monotonic())
        self.assertEqual(len(n.since(0)), 2)
        from falconsdr.i18n import tr
        self.assertIn(tr("(no transcript in time)"), n.since(0)[-1]["message"])
        n._cooldown.clear()                                                # Whisper answered "no speech": not "late"
        n.on_recording(121_500_000, "TWR", "/a.wav", "c.wav")
        n.settle()
        n.on_transcript(121_500_000, "", "/a.wav", "c.wav", "no_speech", "TWR")
        self.assertNotIn(tr("(no transcript in time)"), n.since(0)[-1]["message"])

    def test_quiet_hours_importance_and_summaries(self) -> None:
        import time
        from datetime import datetime
        from falconsdr.notifier import in_quiet_hours
        night = {"quiet": True, "quiet_from": "22:00", "quiet_to": "07:00", "quiet_mode": "skip"}
        self.assertTrue(in_quiet_hours(night, datetime(2026, 1, 1, 23, 30)))
        self.assertTrue(in_quiet_hours(night, datetime(2026, 1, 1, 6, 59)))
        self.assertFalse(in_quiet_hours(night, datetime(2026, 1, 1, 7, 0)))
        normal, high = self._rule(id="n", name="N", text_any="fuel"), self._rule(id="h", name="H", text_any="mayday", importance="high")
        cfg, n, sent = self._live([normal, high])
        cfg.notify.options = {**night, "quiet_from": "00:00", "quiet_to": "23:59"}
        n.on_message({"addon": "acars", "text": "FUEL LOW", "summary": "a"})
        n.on_message({"addon": "acars", "text": "MAYDAY", "summary": "b"})
        time.sleep(0.2)
        self.assertEqual([i["quiet"] for i in n.since(0)], [True, False])    # only the important one leaves the app
        self.assertEqual([s[0] for s in sent], ["H"])
        self.assertEqual(n.counts()["n"], {"matched": 1, "sent": 0})       # kept in the app is not "sent"
        disk = self._rule(id="disk", name="Disk", source="system", event="disk_low", cooldown_s=3600)
        cfg.notify.rules, cfg.notify.options = [disk], {}
        for _minute in range(3):                                           # checked every minute while the disk stays low
            n._dispatch("system", {"event": "disk_low", "free_gb": 1.0, "name": "disk"})
        self.assertEqual(n.counts()["disk"], {"matched": 1, "sent": 1})
        cfg.notify.options = {}
        daily = self._rule(id="d", name="Activity", source="recording", delivery="daily")
        cfg.notify.rules = [daily]
        for f in (121_500_000, 121_500_000, 126_800_000):
            n.on_recording(f, "", "/x.wav", "x.wav")
        n.settle()
        self.assertEqual(len(n.since(0)), 3)                                # counted, not sent one by one
        self.assertTrue(n._flush_digest("daily", "Daily summary"))
        time.sleep(0.2)
        self.assertIn("Activity: 3× - 121.500 MHz ×2, 126.800 MHz", n.since(0)[-1]["message"])
        self.assertIn("121.500 MHz ×2", sent[-1][2]["text"])

    def test_a_long_recording_is_never_read_to_be_attached(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest import mock
        from falconsdr.notifier import TooLarge, audio_file
        with tempfile.TemporaryDirectory() as d:
            big = Path(d) / "2026-12-07_121500.wav"
            with open(big, "wb") as f:
                f.truncate(200 << 20)                                      # sparse: 200 MB on paper, nothing on disk
            with mock.patch.object(Path, "read_bytes", side_effect=AssertionError("read whole")), \
                    mock.patch("falconsdr.audio_transcode.ffmpeg_exe", return_value=None), \
                    mock.patch("subprocess.run", side_effect=AssertionError("transcoded")):
                with self.assertRaises(TooLarge):
                    audio_file(str(big), want_mp3=True, limit=50 << 20)

    def test_a_refused_recording_still_sends_the_text(self) -> None:
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from falconsdr.notifier import _test_tone, clean_channel, send
        got = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                got.append((self.path, self.headers["Content-Type"], body))
                refuse = self.path.endswith("sendAudio") or self.path.endswith("sendDocument")
                self.send_response(413 if refuse else 200); self.end_headers(); self.wfile.write(b"too big" if refuse else b"{}")
            def log_message(self, *a): pass
        srv = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            ch = clean_channel({"type": "telegram", "settings": {"token": "1:AB", "chat_id": "42", "api_base": f"http://127.0.0.1:{srv.server_address[1]}"}})
            note = send(ch, "T", "M", {}, {"audio": ("x.wav", _test_tone()), "link": "http://h:8765/#/recordings?play=a", "link_label": "Listen", "silent": True})
        finally:
            srv.shutdown()
            srv.server_close()
        (p1, t1, b1), (p2, _t2, b2) = got
        self.assertTrue(t1.startswith("multipart/form-data") and b'name="chat_id"' in b1)
        self.assertIn("413", note)                                          # said in the results, the text went anyway
        text = json.loads(b2)
        self.assertEqual((p2, text["disable_notification"]), ("/bot1:AB/sendMessage", True))
        self.assertIn("Listen: http://h:8765/#/recordings?play=a", text["text"])

    def test_trying_a_rule_on_the_past(self) -> None:
        from falconsdr.notifier import preview
        rule = self._rule(source="recording", freqs=[121.5], speech_only=True, cooldown_s=300)
        history = [(t, {"freq_hz": 121_500_000, "speech": s, "summary": "121.500 MHz", "rel": f"{t}.wav"})
                   for t, s in ((0, 0.9), (60, 0.9), (120, 0.1), (400, 0.8))]
        p = preview(rule, history)
        self.assertEqual((p["matched"], p["sent"]), (3, 2))                 # noise out; the second one inside the cooldown
        self.assertEqual(p["examples"][0]["rel"], "400.wav")

    def test_mqtt_publish_speaks_enough_of_the_protocol(self) -> None:
        import socket
        import threading
        from falconsdr.notifier import mqtt_publish
        got = {}
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0)); srv.listen(1)

        def broker():
            conn, _ = srv.accept()
            data = conn.recv(256)                                           # CONNECT
            got["connect"] = data
            conn.sendall(bytes([0x20, 0x02, 0x00, 0x00]))                    # CONNACK accepted
            got["publish"] = conn.recv(512)
            conn.close()
        t = threading.Thread(target=broker, daemon=True)
        t.start()
        mqtt_publish("127.0.0.1", srv.getsockname()[1], False, "user", "pw", "falconsdr/notify", b'{"a":1}')
        t.join(5)
        srv.close()
        self.assertEqual(got["connect"][0], 0x10)
        self.assertIn(b"MQTT", got["connect"])
        self.assertIn(b"user", got["connect"])
        pub = got["publish"]
        self.assertEqual(pub[0], 0x30)
        self.assertIn(b"falconsdr/notify", pub)
        self.assertTrue(pub.rstrip(b"\xe0\x00").endswith(b'{"a":1}'))

    def test_the_controller_fires_rules_from_decoded_messages_and_new_transcripts(self) -> None:
        import time
        from pathlib import Path
        from falconsdr.config import AppConfig
        from falconsdr.controller import Controller
        cfg = AppConfig()
        cfg.notify.enabled = True
        cfg.notify.rules = [self._rule(id="m", name="Fuel", text_any="fuel", channels=[]), self._rule(id="t", name="Mayday", source="transcript", text_any="mayday", channels=[])]
        ctl = Controller(cfg)
        ctl.addons.hub.publish("acars", {"kind": "acars", "registration": "SP-LWA", "text": "FUEL LOW", "freq_hz": 131_725_000}, "SP-LWA FUEL LOW")
        ctl.addons.hub.publish("vdl2", {"kind": "vdl2", "layer": "link", "text": "fuel"}, "link frame")         # link frames never notify
        self.assertEqual([n["rule"] for n in ctl.notifier.since(0)], ["Fuel"])
        root = Path(_HOME) / "rec-notify"
        root.mkdir(exist_ok=True)
        (root / "2026-01-01_10-00-00_121500.wav").write_bytes(b"\0" * 100)
        cfg.recording.output_dir = str(root)
        ctl.library.rescan()
        rel, rec = next(iter(ctl.library._recs.items()))
        ctl.library.submit_result(rel, rec.key, {"text": "Mayday mayday", "language": "en", "language_probability": 1.0, "status": "ok", "engine": "x", "transcribed_at": ""})
        self.assertIn("Mayday", [n["rule"] for n in ctl.notifier.since(0)])
        ctl.notify_save({"enabled": True, "channels": [{"type": "telegram", "name": "tg", "settings": {"token": "1:AB", "chat_id": "9"}}], "rules": []})
        self.assertEqual(ctl.notify_state()["channels"][0]["settings"]["token"], "••••••••")
        ctl.shutdown()



class SensorCatalogTest(unittest.TestCase):
    def _parse(self, d, allow=False):
        import json
        from falconsdr.addons.external import parse_rtl_433
        return parse_rtl_433(json.dumps(d), allow)

    def test_the_kind_of_device_and_its_readings_are_recognised(self) -> None:
        cases = {
            "thermometer": {"model": "Nexus-T", "id": 1, "temperature_C": 7.0, "humidity": 60, "battery_ok": 0},
            "weather": {"model": "Fineoffset-WH1080", "id": 2, "temperature_C": 8, "wind_avg_m_s": 1.2, "wind_dir_deg": 90, "rain_mm": 3.4},
            "tpms": {"model": "Toyota", "type": "TPMS", "id": "ab", "pressure_kPa": 220.5, "temperature_C": 21, "status": 128},
            "energy": {"model": "CurrentCost-TX", "id": 4, "power0_W": 420},
            "tank": {"model": "Oil-SonicStd", "id": 8, "depth_cm": 42},
            "lightning": {"model": "Fineoffset-WH57", "id": 1, "strike_count": 4, "strike_distance": 12},
            "security": {"model": "Honeywell-Security", "id": 5, "state": "open", "tamper": 0, "alarm": 1},
            "meter": {"model": "Neptune-R900", "id": 9, "consumption": 4567},
            "air": {"model": "Fineoffset-WH45", "id": 3, "pm2_5_ug_m3": 11, "co2_ppm": 600},
        }
        for category, raw in cases.items():
            event, summary = self._parse(raw)
            self.assertEqual(event["category"], category, raw)
            self.assertTrue(event["readings"] or event["status"], raw)
        event, _ = self._parse(cases["weather"])
        labels = {r["label"]: r["unit"] for r in event["readings"]}
        self.assertEqual((labels["Wind"], labels["Rain"], labels["Wind direction"]), ("m/s", "mm", "°"))
        self.assertEqual(self._parse(cases["tpms"])[0]["primary"], "pressure_kPa")
        self.assertEqual({x["key"] for x in self._parse(cases["security"])[0]["status"]}, {"state", "tamper", "alarm"})

    def test_remote_controls_and_key_fobs_are_not_published_and_never_keep_their_codes(self) -> None:
        fob = {"model": "Ford-CarRemote", "id": "1234", "code": "AABBCC", "button": 2, "rolling": "99"}
        self.assertIsNone(self._parse(fob))                                   # off unless asked for
        event, _ = self._parse(fob, allow=True)
        self.assertEqual(event["category"], "remote")
        self.assertNotIn("code", event["fields"])
        self.assertNotIn("rolling", event["fields"])
        self.assertIn("button", event["fields"])
        doorbell = {"model": "Honeywell-ActivLink", "id": 3, "event": "ring"}
        self.assertIsNone(self._parse(doorbell))

    def test_one_sensor_that_rtl_433_names_two_ways_stays_one_device(self) -> None:
        nexus, _ = self._parse({"model": "Nexus-T", "id": 246, "channel": 1, "battery_ok": 0, "temperature_C": 7.0})
        rubicson, summary = self._parse({"model": "Rubicson-Temperature", "id": 246, "channel": 1, "battery_ok": 0, "temperature_C": 6.6})
        self.assertEqual((rubicson["model"], rubicson["device_id"], rubicson["channel"]), (nexus["model"], nexus["device_id"], nexus["channel"]))
        self.assertTrue(summary.startswith("Nexus-T #246"))
        self.assertEqual(rubicson["fields"]["model_reported"], "Rubicson-Temperature")          # what the program said is not lost

    def test_a_thermometer_with_a_test_button_is_not_a_remote(self) -> None:
        event, _ = self._parse({"model": "Eurochron-TH", "id": 246, "temperature_C": -25.6, "humidity": 64, "button": 0})
        self.assertEqual(event["category"], "thermometer")
        self.assertIsNone(self._parse({"model": "Ford-CarRemote", "id": "1", "button": 2}))       # no reading: still a remote

    def test_decoder_noise_is_not_kept(self) -> None:
        event, _ = self._parse({"model": "X", "id": 1, "temperature_C": 1, "flags": 3, "unknown1": 5, "raw": "ff", "counter": 7})
        self.assertEqual(sorted(event["fields"]), ["id", "temperature_C"])

    def test_wireless_mbus_encrypted_and_unencrypted_meters(self) -> None:
        # Proprietary/encrypted wM-Bus frame (CI 0xA2 = 162, Diehl/Sappel Heat meter): bogus DIF/VIF parses must be dropped.
        raw_enc = {
            "model": "Wireless-MBus", "M": "SAP", "id": 21987164, "type_string": "Heat",
            "C": 68, "data_length": 26, "CI": 162, "AC": 0, "ST": 0, "CW": 0,
            "max_volume_flow_min_0": "0.030 m3/min", "inst_temperature_return_1": "5021987.100 C",
            "inst_ontime_h_0": "-770506722.000 hours", "err_mass_flow_0": "8199422336612.700 kkg/h",
        }
        ev, summary = self._parse(raw_enc)
        self.assertEqual(ev["category"], "meter")
        self.assertEqual(ev["readings"], [])
        self.assertEqual([(s["key"], s["value"]) for s in ev["status"]],
                         [("meter_type", "Heat"), ("manufacturer", "Diehl/Sappel"), ("encryption", "proprietary")])
        self.assertIn("Diehl/Sappel", summary)
        self.assertIn("Heat", summary)
        # Standard unencrypted wM-Bus frame (CI 0x7A = 122, CW 0): real readings are parsed and units normalised.
        raw_clear = {
            "model": "Wireless-MBus", "M": "APA", "id": 998877, "type_string": "Cold Water",
            "C": 68, "CI": 0x7A, "CW": 0,
            "inst_volume_m3_0": "123.450 m3", "inst_temperature_flow_0": "14.200 C",
        }
        ev2, summary2 = self._parse(raw_clear)
        self.assertEqual(ev2["category"], "meter")
        by_label = {r["label"]: (r["value"], r["unit"]) for r in ev2["readings"]}
        self.assertEqual(by_label["Meter volume"], (123.45, "m³"))
        self.assertEqual(by_label["Flow temperature"], (14.2, "°C"))
        self.assertEqual([(s["key"], s["value"]) for s in ev2["status"]],
                         [("meter_type", "Cold Water"), ("manufacturer", "Apator")])
        self.assertIn("123.45 m³", summary2)

    def test_generic_unknown_sensors_format_automatically(self) -> None:
        # Unknown model using rtl_433's _<unit> naming convention and string "value unit" fields.
        ev, summary = self._parse({"model": "BrandNew-Probe", "id": 12, "pool_temp_C": 26.4, "pump_power_W": 180, "filter_bar": "1.25 bar"})
        by_key = {r["key"]: (r["label"], r["value"], r["unit"]) for r in ev["readings"]}
        self.assertEqual(by_key["pool_temp_C"], ("Pool temp", 26.4, "°C"))
        self.assertEqual(by_key["pump_power_W"], ("Pump power", 180, "W"))
        self.assertEqual(by_key["filter_bar"], ("Filter bar", 1.25, "bar"))
        self.assertIn("26.4 °C", summary)
        # Unknown model with only a plain unitless numeric field still produces a reading.
        ev_plain, _ = self._parse({"model": "CustomCounter", "id": 3, "total_pulses": 42})
        self.assertEqual(ev_plain["readings"][0]["label"], "Total pulses")
        self.assertEqual(ev_plain["readings"][0]["value"], 42)


class Rtl433OptionsTest(unittest.TestCase):
    def test_sample_rate_wm_bus_and_extra_decoders(self) -> None:
        from unittest import mock
        from falconsdr.addons import manager as mgr
        from falconsdr.config import AppConfig
        m = mgr.AddonManager(AppConfig())
        dev = {"driver": "auto", "device_args": ""}
        m.configure("rtl_433", {"options": {"band": "wmbus"}})
        argv, _ = m._argv("rtl_433", "/x/rtl_433", dev)
        self.assertEqual(argv[argv.index("-f"):argv.index("-f") + 4], ["-f", "868.95M", "-s", "1200k"])      # wireless M-Bus needs a wide capture
        m.configure("rtl_433", {"options": {"band": "433", "sample_rate": "1000k"}})
        argv, _ = m._argv("rtl_433", "/x/rtl_433", dev)
        self.assertEqual(argv[argv.index("-s") + 1], "1000k")
        protocols = [{"id": 1, "name": "A", "default": True}, {"id": 2, "name": "B", "default": False}, {"id": 3, "name": "C", "default": True}]
        m.configure("rtl_433", {"options": {"extra_decoders": [2]}})
        with mock.patch.object(mgr, "list_rtl433_protocols", lambda p: protocols):
            argv, _ = m._argv("rtl_433", "/x/rtl_433", dev)
        self.assertEqual([argv[i + 1] for i, a in enumerate(argv) if a == "-R"], ["1", "2", "3"])             # the defaults plus the extra
        with self.assertRaises(ValueError):
            m.configure("rtl_433", {"options": {"sample_rate": "7k"}})
        # Multi-band selection: 868.3 + wM-Bus hops between both and widens capture automatically.
        m.configure("rtl_433", {"options": {"bands": ["868", "wmbus"], "sample_rate": "", "custom_mhz": "", "extra_decoders": []}})
        argv, _ = m._argv("rtl_433", "/x/rtl_433", dev)
        self.assertEqual(argv[argv.index("-f"):argv.index("-f") + 8], ["-f", "868.3M", "-f", "868.95M", "-H", "30", "-s", "1200k"])
        # Preset bands plus an extra custom frequency combine cleanly.
        m.configure("rtl_433", {"options": {"bands": ["433", "868"], "custom_mhz": "868.95"}})
        argv, _ = m._argv("rtl_433", "/x/rtl_433", dev)
        self.assertEqual([argv[i + 1] for i, a in enumerate(argv) if a == "-f"], ["433.92M", "868.3M", "868.95M"])
        self.assertEqual(argv[argv.index("-s") + 1], "1200k")
        with self.assertRaises(ValueError):
            m.configure("rtl_433", {"options": {"bands": ["nope"]}})

    def test_rtl433_mux_window_planning_selection_and_ddc_isolation(self) -> None:
        from falconsdr.addons import manager as mgr
        from falconsdr.addons.rtl433_mux import ChannelDDC, channel_decimation, plan_rtl433_windows, should_use_mux
        from falconsdr.config import AppConfig

        # Single frequency or all-distant frequencies stay on direct rtl_433 (zero extra CPU).
        self.assertFalse(should_use_mux([433.92]))
        self.assertFalse(should_use_mux([868.95]))
        self.assertFalse(should_use_mux([433.92, 868.95]))
        # Nearby 868.3 + 868.95 share one window -> simultaneous DDC without hopping.
        self.assertTrue(should_use_mux([868.3, 868.95]))
        wins = plan_rtl433_windows([868.3, 868.95])
        self.assertEqual(len(wins), 1)
        self.assertEqual(wins[0].center_hz, 868_625_000)
        self.assertEqual(wins[0].freqs_hz, (868_300_000, 868_950_000))
        # Adding distant 433.92 makes 2 windows: 433.92 alone + simultaneous [868.3, 868.95].
        wins3 = plan_rtl433_windows([433.92, 868.3, 868.95])
        self.assertEqual([w.freqs_hz for w in wins3], [(433_920_000,), (868_300_000, 868_950_000)])
        self.assertEqual(channel_decimation(868_950_000, 2_400_000), (2, 1_200_000))
        self.assertEqual(channel_decimation(433_920_000, 2_400_000), (8, 300_000))

        # Manager picks direct argv vs mux runner factory accordingly.
        m = mgr.AddonManager(AppConfig())
        dev = {"driver": "auto", "device_args": ""}
        m.configure("rtl_433", {"options": {"bands": ["433", "wmbus"]}})
        spec_far, _ = m._runner_spec("rtl_433", "/x/rtl_433", dev)
        self.assertIsInstance(spec_far, list)
        m.configure("rtl_433", {"options": {"bands": ["868", "wmbus"]}})
        spec_near, _ = m._runner_spec("rtl_433", "/x/rtl_433", dev)
        self.assertTrue(callable(spec_near))

        # DDC isolation: tone at -325 kHz (868.3) vs +325 kHz (868.95) across two chunks (continuous phase).
        fs = 2_400_000
        n = 4096
        t = np.arange(2 * n, dtype=np.float64) / fs
        sig_8683 = (0.5 * np.exp(1j * 2 * np.pi * (-325_000.0) * t)).astype(np.complex64)
        sig_86895 = (0.5 * np.exp(1j * 2 * np.pi * (+325_000.0) * t)).astype(np.complex64)
        ddc_a = ChannelDDC(868_300_000, 868_625_000, fs, decim=2, neighbor_gap_hz=650_000)
        ddc_b = ChannelDDC(868_950_000, 868_625_000, fs, decim=2, neighbor_gap_hz=650_000)
        # Feed sig_8683 (only 868.3 active) split into two blocks -> a keeps it, b rejects it by > 45 dB.
        out_a = np.concatenate([ddc_a.process(sig_8683[:n]), ddc_a.process(sig_8683[n:])])[200:]
        out_b = np.concatenate([ddc_b.process(sig_8683[:n]), ddc_b.process(sig_8683[n:])])[200:]
        pwr_a = float(np.mean(np.abs(out_a) ** 2))
        pwr_b = float(np.mean(np.abs(out_b) ** 2))
        self.assertGreater(10 * np.log10(pwr_a / max(pwr_b, 1e-12)), 45.0)
        # Feed sig_86895 -> b keeps it, CS16 output has exact expected byte length.
        ddc_b.reset()
        raw = ddc_b.process_cs16(sig_86895[:n])
        self.assertEqual(len(raw), (n // 2) * 4)

        # live_tuning reports both simultaneous channels in mux mode and exact tuned freq in direct hopping mode.
        from types import SimpleNamespace
        mux_runner = spec_near(lambda *a: None, lambda c: None)
        m._runs["rtl_433"] = {"runner": mux_runner, "since": 0.0, "cancelled": False, "timer": None}
        lt = m.live_tuning("rtl_433")
        self.assertEqual(lt["active_freqs_hz"], [868_300_000, 868_950_000])
        self.assertEqual(lt["center_hz"], 868_625_000)
        self.assertEqual(lt["window_count"], 1)
        m.configure("rtl_433", {"options": {"bands": ["433", "wmbus"]}})
        fake_direct = SimpleNamespace(stderr_lines=lambda: ["Tuned to 868.950MHz."])
        m._runs["rtl_433"] = {"runner": fake_direct, "since": 0.0, "cancelled": False, "timer": None}
        lt2 = m.live_tuning("rtl_433")
        self.assertEqual(lt2["active_freqs_hz"], [868_950_000])
        self.assertEqual((lt2["window_index"], lt2["window_count"]), (1, 2))
        m._runs.clear()

    def test_wmbusmeters_options_argv_and_parser(self) -> None:
        import json
        import sys
        from falconsdr.addons import external, manager as mgr
        from falconsdr.config import AppConfig
        m = mgr.AddonManager(AppConfig())
        m.configure("rtl_433", {"path": sys.executable})
        dev = {"driver": "rtlsdr_native", "device_args": "serial=00000001"}
        with self.assertRaises(RuntimeError):
            m._argv("wmbusmeters", "/usr/local/bin/wmbusmeters", dev)            # requires at least one meter
        m.configure("wmbusmeters", {"options": {"meters": [{"name": "Wodomierz", "id": "2198715E", "driver": "auto", "key": "NOKEY"}], "gain": 30}})
        argv, parse = m._argv("wmbusmeters", "/usr/local/bin/wmbusmeters", dev)
        self.assertEqual(argv[:4], ["/usr/local/bin/wmbusmeters", "--format=json", "--silent", "--nodeviceexit"])
        self.assertIn("rtl433:CMD(", argv[4])
        self.assertIn("-F csv -f 868.95M -s 1200k -R 104 -d :00000001 -g 30 -Y autolevel -Y magest", argv[4])
        self.assertEqual(argv[-4:], ["Wodomierz", "auto", "2198715e", "NOKEY"])
        # AES keys are masked in status(), preserved when the masked sentinel is echoed back, and reject wildcards/duplicates.
        aes = "0123456789abcdef0123456789abcdef"
        m.configure("wmbusmeters", {"options": {"meters": [{"name": "Wodomierz", "id": "2198715E", "driver": "apator162", "key": aes.upper()}]}})
        wmb_status = next(a for a in m.status() if a["id"] == "wmbusmeters")
        self.assertEqual(wmb_status["options"]["meters"][0]["key"], mgr.METER_KEY_MASK)
        self.assertTrue(wmb_status["options"]["meters"][0]["key_set"])
        m.configure("wmbusmeters", {"options": {"meters": [{"name": "Wodomierz dom", "id": "2198715e", "driver": "apator162", "key": mgr.METER_KEY_MASK}]}})
        argv2, _ = m._argv("wmbusmeters", "/usr/local/bin/wmbusmeters", dev)
        self.assertEqual(argv2[-4:], ["Wodomierz dom", "apator162", "2198715e", aes])
        for bad in (
            {"meters": [{"id": "zz"}]},
            {"meters": [{"id": "*"}]},
            {"meters": [{"id": "2198715e", "driver": "-bad"}]},
            {"meters": [{"id": "2198715e", "key": "1234"}]},
            {"meters": [{"id": "deadbeef", "key": mgr.METER_KEY_MASK}]},
            {"meters": [{"id": "2198715e"}, {"id": "2198715E"}]},
        ):
            with self.assertRaises(ValueError, msg=bad):
                m.configure("wmbusmeters", {"options": bad})
        # Leading '-' in meter names is stripped so wmbusmeters never treats it as a CLI flag.
        m.configure("wmbusmeters", {"options": {"meters": [{"name": "--Wodomierz", "id": "2198715e", "driver": "apator162", "key": mgr.METER_KEY_MASK}]}})
        self.assertEqual(m._config.addons.options["wmbusmeters"]["meters"][0]["name"], "Wodomierz")
        # decode_wmbus_telegram passes --useconfig= and never exposes the AES key on argv.
        seen_argv = []
        class _FakeRes:
            stdout = ""
        def _fake_run(cmd, **_kw):
            seen_argv.append(list(cmd))
            return _FakeRes()
        from unittest import mock as _mock
        with _mock.patch("subprocess.run", side_effect=_fake_run):
            external.decode_wmbus_telegram("/usr/local/bin/wmbusmeters", "1744304c5e7198215004a2711e0013d26cb510f968e0e9a8f640cc62",
                                           {"name": "Wodomierz", "id": "2198715e", "driver": "auto", "key": aes})
        self.assertEqual(len(seen_argv), 1)
        self.assertTrue(any(a.startswith("--useconfig=") for a in seen_argv[0]))
        self.assertFalse(any(aes in a for a in seen_argv[0]))
        line = json.dumps({
            "_": "telegram", "media": "water", "driver": "izarv2", "name": "Wodomierz", "id": "2198715e",
            "battery_y": 15, "target_m3": 0.101, "target_date": "2026-11-30", "total_m3": 0.268,
            "prefix": "H26TA", "serial_number": "767710", "status": "OK", "rssi_dbm": 999,
        })
        ev, summary = parse(line)
        self.assertEqual((ev["kind"], ev["model"], ev["device_id"], ev["category"], ev["primary"]),
                         ("sensor", "Wodomierz", "2198715e", "meter", "total_m3"))
        by_key = {r["key"]: (r["label"], r["value"], r["unit"]) for r in ev["readings"]}
        self.assertEqual(by_key["total_m3"], ("Meter total", 0.268, "m³"))
        self.assertEqual(by_key["target_m3"], ("Previous period", 0.101, "m³"))
        self.assertEqual(by_key["battery_y"], ("Battery", 15, "yr"))
        self.assertEqual(ev["fields"]["battery_ok"], 1)
        self.assertNotIn("rssi_dbm", ev["fields"])
        self.assertIn("0.268 m³", summary)
        self.assertIsNone(external.parse_wmbusmeters("not json"))
        # Inside parse_rtl_433: hex ID extracted from raw wM-Bus bytes matches whitelisted meter, others stay raw/encrypted.
        self.assertEqual(external._wmbus_hex_id("1744304c5e7198215004a2711e0013d26cb510f968e0e9a8f640cc62"), "2198715e")
        rtl_line = json.dumps({
            "model": "Wireless-MBus", "M": "SAP", "id": 21987164, "type_string": "Heat", "CI": 162, "CW": 0,
            "data": "1744304c5e7198215004a2711e0013d26cb510f968e0e9a8f640cc62",
        })
        from unittest import mock
        with mock.patch.object(external, "decode_wmbus_telegram", return_value=(ev, summary)) as dec:
            got_ev, got_sum = external.parse_rtl_433(
                rtl_line, wmbus_program="/usr/local/bin/wmbusmeters",
                wmbus_meters=[{"name": "Wodomierz", "id": "2198715e", "driver": "auto", "key": "NOKEY"}],
            )
            dec.assert_called_once()
            self.assertEqual((got_ev["model"], got_ev["decoder"]), ("Wodomierz", "wmbusmeters"))
            # An unlisted meter is never passed to wmbusmeters.
            dec.reset_mock()
            other_ev, _ = external.parse_rtl_433(
                rtl_line, wmbus_program="/usr/local/bin/wmbusmeters",
                wmbus_meters=[{"name": "Other", "id": "deadbeef", "driver": "auto", "key": "NOKEY"}],
            )
            dec.assert_not_called()
            self.assertEqual(other_ev["model"], "Wireless-MBus")

    def test_the_protocol_list_is_read_from_the_program(self) -> None:
        import stat
        import sys
        from falconsdr.addons import external
        folder = tempfile.mkdtemp(dir=_HOME)
        path = os.path.join(folder, "fake_433")
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"#!{sys.executable}\nimport sys\nsys.stderr.write('Supported device protocols:\\n    [01]  Silvercrest Remote Control\\n    [02]  Rubicson Temperature Sensor\\n    [03]* ELV EM 1000\\n')\n")
        os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
        if os.name == "nt":
            self.skipTest("a shebang script")
        found = external.list_rtl433_protocols(path)
        self.assertEqual([(p["id"], p["default"]) for p in found], [(1, True), (2, True), (3, False)])

    def test_wmbus_driver_list_and_deduplicated_sensor_history_and_meter_stats(self) -> None:
        import stat
        import sys
        from pathlib import Path
        from falconsdr.addons import external
        from falconsdr.addons.events import EventHub
        from falconsdr.addons.stats import StatsStore
        folder = Path(tempfile.mkdtemp(dir=_HOME))
        # list_wmbus_drivers parses --listdrivers and skips 'unknown'.
        if os.name != "nt":
            fake = folder / "fake_wmbus"
            fake.write_text(f"#!{sys.executable}\nprint('auto           AutoMeter (c++)')\nprint('unknown        UnknownMeter (c++)')\nprint('apator162      WaterMeter (builtin) APA,05,06')\n", encoding="utf-8")
            os.chmod(fake, os.stat(fake).st_mode | stat.S_IEXEC)
            self.assertEqual(external.list_wmbus_drivers(str(fake)), [
                {"name": "auto", "type": "AutoMeter"},
                {"name": "apator162", "type": "WaterMeter"},
            ])
        # Deduplicated _sensor_history keeps value transitions instead of 20 copies of the latest plateau.
        hub = EventHub(folder / "events", keep_days=7, ring=15)
        def meter_ev(name, mid, val):
            return {"kind": "sensor", "decoder": "wmbusmeters", "model": name, "device_id": mid, "category": "meter",
                    "primary": "total_m3", "readings": [{"key": "total_m3", "label": "Meter total", "unit": "m³", "value": val}],
                    "status": [], "fields": {"battery_ok": 1}}
        for v in (0.100, 0.110, 0.120):
            hub.publish("rtl_433", meter_ev("Neighbour", "aaaa1111", v), f"Neighbour: {v}")
        for _ in range(30):
            hub.publish("rtl_433", meter_ev("Neighbour", "aaaa1111", 0.120), "Neighbour: 0.120")
        reloaded = EventHub(folder / "events", keep_days=7, ring=15)
        vals = [e["readings"][0]["value"] for e in reloaded.since(0, limit=10) if e.get("device_id") == "aaaa1111"]
        self.assertIn(0.100, vals)
        self.assertIn(0.110, vals)
        self.assertIn(0.120, vals)
        # StatsStore tracks vfirst/vlast/vdelta/changes/interval_s/series across hours.
        st = StatsStore(folder / "stats")
        t0 = 1_800_000_000.0
        for i, v in enumerate((0.047, 0.049, 0.051)):
            st.record({"addon": "rtl_433", **meter_ev("MyWater", "01133593", v), "ts": t0 + i * 3600})
        for i in range(10):
            st.record({"addon": "rtl_433", **meter_ev("Neighbour", "aaaa1111", 0.268), "ts": t0 + i * 8})
        sensors = {s["device"]: s for s in st.snapshot(0, now=t0 + 10000)["addons"]["rtl_433"]["sensors"]}
        mine = sensors["MyWater #01133593"]
        self.assertEqual((mine["vfirst"], mine["vlast"], mine["vdelta"], mine["changes"], mine["interval_s"]),
                         (0.047, 0.051, 0.004, 2, 3600.0))
        self.assertEqual(len(mine["series"]), 3)
        neigh = sensors["Neighbour #aaaa1111"]
        self.assertEqual((neigh["vfirst"], neigh["vlast"], neigh["vdelta"], neigh["changes"], neigh["interval_s"]),
                         (0.268, 0.268, 0.0, 0, 8.0))
        # Non-meter sensors omit hourly series so /api/addons/stats stays compact across 90 days.
        for i in range(3):
            st.record({"addon": "rtl_433", "kind": "sensor", "model": "Nexus-T", "device_id": 7, "category": "thermometer",
                       "primary": "temperature_C", "readings": [{"key": "temperature_C", "label": "Temperature", "unit": "°C", "value": 20.0 + i}],
                       "status": [], "fields": {}, "ts": t0 + i * 3600})
        sensors2 = {s["device"]: s for s in st.snapshot(0, now=t0 + 10000)["addons"]["rtl_433"]["sensors"]}
        self.assertEqual(sensors2["Nexus-T #7"]["series"], [])


class ReviewFixesTest(unittest.TestCase):
    def test_program_path_and_arguments_need_this_computer_or_a_password(self) -> None:
        from falconsdr.controller import Controller
        from falconsdr.web.server import may_change_command_line
        self.assertTrue(may_change_command_line("", "127.0.0.1"))
        self.assertTrue(may_change_command_line("", "::1"))
        self.assertTrue(may_change_command_line("secret", "192.168.1.50"))              # authenticated by the password
        self.assertFalse(may_change_command_line("", "192.168.1.50"))                   # anybody on the network, no password
        self.assertFalse(may_change_command_line("", "10.0.0.7"))
        ctl = Controller()
        try:       # the generic config endpoint never takes a command line, whoever asks
            ctl.patch_config({"addons": {"paths": {"rtl_433": "/bin/sh"}, "extra_args": {"rtl_433": "-c x"},
                                         "options": {"wmbusmeters": {"meters": []}}, "listen_to_data": True}})
            self.assertEqual((ctl.config.addons.paths.get("rtl_433"), ctl.config.addons.extra_args.get("rtl_433")), (None, None))
            self.assertNotIn("wmbusmeters", ctl.config.addons.options)
            self.assertTrue(ctl.config.addons.listen_to_data)                         # the rest of the patch still applies
            # /api/settings also masks stored wM-Bus AES keys.
            from falconsdr.addons.manager import METER_KEY_MASK, mask_options
            aes = "0123456789abcdef0123456789abcdef"
            ctl.addons.configure("wmbusmeters", {"options": {"meters": [{"name": "W", "id": "01133593", "driver": "apator162", "key": aes}]}})
            masked = mask_options("wmbusmeters", ctl.config.addons.options["wmbusmeters"])
            self.assertEqual(masked["meters"][0]["key"], METER_KEY_MASK)
            self.assertNotIn(aes, str(masked))
        finally:
            ctl.shutdown()

    def test_a_scheduled_add_on_that_dies_is_not_started_again_by_the_schedule(self) -> None:
        import sys
        import time
        from falconsdr.addons.external import parse_rtl_433
        from falconsdr.addons.manager import AddonManager
        from falconsdr.config import AppConfig
        failures = []
        m = AddonManager(AppConfig(), lambda *_: None, lambda _id: None)
        m.on_failed = lambda addon, why: failures.append(addon)
        self.assertTrue(m.schedule_failed == set())
        m._runs["rtl_433"] = {"runner": None, "since": time.time(), "cancelled": False}       # what start_external sets up
        m._launch("rtl_433", [sys.executable, "-c", "import sys; sys.exit(3)"], parse_rtl_433, tries=0)     # starts, then dies by itself
        for _ in range(100):
            if failures:
                break
            time.sleep(0.05)
        self.assertEqual(failures, ["rtl_433"])
        self.assertIn("rtl_433", m.schedule_failed)                                 # the schedule's loop skips it now (can_run is False)
        self.assertFalse(m.can_run("rtl_433"))

    def test_ids_keep_counting_up_across_a_restart_and_vdl2_cooldown_is_per_aircraft(self) -> None:
        from falconsdr.addons.events import EventHub
        from falconsdr.config import AppConfig
        from falconsdr.notifier import Notifier, _who
        first = EventHub(None).publish("acars", {"kind": "acars"}, "x")["id"]
        import time
        time.sleep(0.01)
        self.assertGreater(EventHub(None).publish("acars", {"kind": "acars"}, "x")["id"], first)   # a page that remembers `first` still gets news
        self.assertNotEqual(_who({"kind": "vdl2", "src": "4840D6", "freq_hz": 136_975_000}), _who({"kind": "vdl2", "src": "4840D7", "freq_hz": 136_975_000}))
        self.assertGreater(Notifier(AppConfig(), sender=lambda *a: None).seq, 1_000_000_000_000)

    def test_telegram_api_base_must_be_http_and_results_are_copied(self) -> None:
        from falconsdr.config import AppConfig
        from falconsdr.notifier import Notifier, clean_channel
        with self.assertRaises(ValueError):
            clean_channel({"type": "telegram", "settings": {"token": "1:A", "chat_id": "2", "api_base": "file:///etc/passwd"}})
        self.assertEqual(clean_channel({"type": "telegram", "settings": {"token": "1:A", "chat_id": "2"}})["settings"]["api_base"], "https://api.telegram.org")
        n = Notifier(AppConfig(), sender=lambda *a: None)
        n.recent.append({"id": 1, "results": {}})
        copy = n.since(0)[0]
        n.recent[0]["results"]["x"] = "ok"
        self.assertEqual(copy["results"], {})                                       # the worker thread can no longer change what is being serialised

    def test_the_decoder_list_is_asked_again_when_the_program_changes(self) -> None:
        import os
        import stat
        import sys
        from falconsdr.addons import external
        if os.name == "nt":
            self.skipTest("a shebang script")
        folder = tempfile.mkdtemp(dir=_HOME)
        path = os.path.join(folder, "fake_433")
        def write(name: str) -> None:
            with open(path, "w", encoding="utf-8") as f:
                f.write(f"#!{sys.executable}\nimport sys\nsys.stderr.write('Supported device protocols:\\n    [01]  {name}\\n')\n")
            os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
        write("Old decoder")
        self.assertEqual(external.list_rtl433_protocols(path)[0]["name"], "Old decoder")
        write("New decoder")
        os.utime(path, ns=(2_000_000_000_000_000_000, 2_000_000_000_000_000_000))
        self.assertEqual(external.list_rtl433_protocols(path)[0]["name"], "New decoder")


class DongleChoiceTest(unittest.TestCase):
    def test_the_extra_dongle_rules_of_the_listen_page(self) -> None:
        import shutil
        import subprocess
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        script = Path(__file__).resolve().parent / "test_dongles.mjs"
        out = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr[-1500:])


class AuditAddonsRegressionsTest(unittest.TestCase):
    def test_clean_options_validates_stored_current_values(self) -> None:
        from falconsdr.addons.manager import clean_options

        cleaned = clean_options("rtl_433", {"gain": "; rm -rf /", "sample_rate": "99999k", "hop_s": -5}, {"band": "433"})
        self.assertEqual(cleaned["gain"], "")
        self.assertEqual(cleaned["sample_rate"], "")
        self.assertGreaterEqual(cleaned["hop_s"], 1)

    def test_stats_store_distinct_counts_past_60(self) -> None:
        import time
        from falconsdr.addons.stats import StatsStore

        store = StatsStore(Path(tempfile.mkdtemp(dir=_HOME)) / "stats.json")
        now = time.time()
        for i in range(75):
            store.record({"addon": "acars", "kind": "acars", "ts": now, "registration": f"SP-{i:03d}"})
        snap = store.snapshot(days=1)["addons"]["acars"]
        self.assertEqual(len(snap["who"]), 60)
        self.assertEqual(snap["distinct"], 75)

    def test_aprs_rejects_bad_base91_and_out_of_range_coords(self) -> None:
        from falconsdr.addons.aprs import _position

        # Invalid base-91 compressed characters (< 33) must return None instead of bogus coordinates.
        self.assertIsNone(_position("!\x01\x01\x01\x01\x01\x01\x01\x01/000"))
        # Out-of-range uncompressed latitude (95 deg N).
        self.assertIsNone(_position("!9500.00N/02100.00E-"))

    def test_schedule_dedups_external_addons_across_receivers(self) -> None:
        from datetime import datetime
        from falconsdr.config import AppConfig, ScheduleConfig, ScheduleEntry
        from falconsdr.schedule import assignments

        cfg = AppConfig()
        cfg.schedule = ScheduleConfig(
            enabled=True,
            entries=[
                ScheduleEntry(start="00:00", end="23:59", days=[0, 1, 2, 3, 4, 5, 6], addon="rtl_433", receivers=[0]),
                ScheduleEntry(start="00:00", end="23:59", days=[0, 1, 2, 3, 4, 5, 6], addon="rtl_433", receivers=[1]),
            ],
        )
        got = assignments(cfg, count=2, now=datetime(2026, 1, 5, 12, 0), addon_receiver=lambda _: 0, addon_ok=lambda _: True)
        addons = [r.addon for r in got if r.addon]
        self.assertEqual(addons, ["rtl_433"])

    def test_addon_manager_log_runs_outside_lock(self) -> None:
        from unittest import mock
        from falconsdr.addons import manager as mgr_mod
        from falconsdr.config import AppConfig

        seen_unlocked = []
        captured_exit = []
        mgr = None

        def check_log(_msg: str) -> None:
            # Must be able to acquire mgr._lock without deadlocking (non-reentrant Lock).
            acquired = mgr._lock.acquire(blocking=False)
            if acquired:
                mgr._lock.release()
            seen_unlocked.append(acquired)

        class FakeRunner:
            def __init__(self, argv, on_line, on_exit):
                captured_exit.append(on_exit)
            def stderr_lines(self): return ["fatal error"]
            def start(self): pass
            def stop(self): pass

        mgr = mgr_mod.AddonManager(AppConfig(), log=check_log)
        with mock.patch.object(mgr, "program", lambda _id: "/usr/bin/rtl_433"), \
             mock.patch.object(mgr_mod, "ExternalRunner", FakeRunner), \
             mock.patch.object(mgr_mod.SoapyBackend, "_wait_for_reopen_cooldown", lambda: None):
            mgr.start_external("rtl_433", {"driver": "auto", "device_args": ""})
            captured_exit[0](1)
        self.assertGreaterEqual(len(seen_unlocked), 2)
        self.assertTrue(all(seen_unlocked))


class TetraDecoderTest(unittest.TestCase):
    def test_channelize_iq_shifts_and_decimates_to_72k(self) -> None:
        from falconsdr.dsp import Demodulator
        fs = 2_400_000
        offset = 150_000.0
        n = 48_000
        t = np.arange(n, dtype=np.float64) / fs
        iq = np.exp(2j * np.pi * (offset + 5_000.0) * t).astype(np.complex64)
        dem = Demodulator(fs, 12500)
        out = dem.channelize_iq(iq, offset_hz=offset, rate=72_000)
        self.assertEqual(out.dtype, np.complex64)
        self.assertGreater(out.size, 1000)
        # Peak FFT bin of channelized baseband should sit right at +5 kHz.
        spec = np.abs(np.fft.fft(out[-1024:]))
        freqs = np.fft.fftfreq(1024, d=1.0 / 72_000)
        peak_hz = float(freqs[int(np.argmax(spec))])
        self.assertAlmostEqual(peak_hz, 5_000.0, delta=250.0)

    def test_summarize_and_manager_catalog_for_tetra(self) -> None:
        from falconsdr.addons.manager import AddonManager, summarize
        from falconsdr.config import AppConfig
        self.assertIn("MCC 260 / MNC 42", summarize({"kind": "tetra", "subtype": "sync", "mcc": 260, "mnc": 42, "cc": 7, "ts": 1}))
        self.assertIn("Encrypted", summarize({"kind": "tetra", "subtype": "sysinfo", "mcc": 260, "mnc": 42, "la": 101, "encrypted": True}))
        self.assertIn("GSSI 1001", summarize({"kind": "tetra", "subtype": "call", "event": "setup", "gssi": 1001, "issi": 2601111, "ts": 2}))
        self.assertIn("muted", summarize({"kind": "tetra", "subtype": "encrypted", "gssi": 9999, "ts": 3}))
        self.assertIn("TEST CLEAR SDS", summarize({"kind": "tetra", "subtype": "sds", "src": 2602222, "dst": 1001, "text": "TEST CLEAR SDS"}))
        self.assertIn("50.0619", summarize({"kind": "tetra", "subtype": "lip", "src": 2603333, "lat": 50.0619, "lon": 19.9368}))

        cfg = AppConfig()
        mgr = AddonManager(cfg)
        mgr.configure("tetra", {"enabled": True, "frequencies": [392_412_500], "codec_path": "/tmp/fake-codec"})
        self.assertIn("tetra", cfg.addons.enabled)
        self.assertEqual(cfg.addons.tetra_frequencies_hz, [392_412_500])
        self.assertEqual(cfg.addons.paths.get("tetra_codec"), "/tmp/fake-codec")
        entry = next(a for a in mgr.status() if a["id"] == "tetra")
        self.assertTrue(entry["experimental"])
        self.assertEqual(entry["codec_path"], "/tmp/fake-codec")

    def test_tetra_slot_decoder_end_to_end_pipe_and_encrypted_silence(self) -> None:
        import subprocess
        import time
        from falconsdr.addons import tetra as tetra_mod
        from falconsdr.addons.manager import AddonManager
        from falconsdr.config import AppConfig
        exe = tetra_mod.tetra_executable()
        if exe is None:
            self.skipTest("falconsdr-tetra binary not built")
        raw = subprocess.check_output([str(exe), "--emit-test-iq"], timeout=15)
        iq = np.frombuffer(raw, dtype="<c8")
        self.assertGreater(iq.size, 4000)

        dec = tetra_mod.TetraSlotDecoder(392_412_500, out_rate=12500)
        try:
            for i in range(0, iq.size, 2160):
                dec.feed(iq[i:i + 2160])
            # Give the subprocess pipe a moment to flush stdout JSON lines.
            events = []
            for _ in range(40):
                events.extend(dec.drain_events())
                if len(events) >= 6:
                    break
                time.sleep(0.05)
            audio = dec.read(500)
        finally:
            dec.close()

        # Without a clear-mode vocoder (and on encrypted slots), output audio MUST be exact silence.
        self.assertEqual(audio.shape, (500,))
        self.assertFalse(bool(audio.any()))
        self.assertEqual((dec.mcc, dec.mnc, dec.cc, dec.la), (260, 42, 7, 101))
        self.assertTrue(dec.encrypted)

        subtypes = {e["subtype"] for e in events}
        self.assertTrue({"sync", "sysinfo", "call", "encrypted", "sds", "lip"}.issubset(subtypes), f"got {subtypes}")
        sds = next(e for e in events if e["subtype"] == "sds")
        self.assertEqual(sds["text"], "TEST CLEAR SDS")
        lip = next(e for e in events if e["subtype"] == "lip")
        self.assertAlmostEqual(lip["lat"], 50.0619, places=3)
        self.assertAlmostEqual(lip["lon"], 19.9368, places=3)

        # Verify AddonManager publishes them cleanly into EventHub + StatsStore.
        mgr = AddonManager(AppConfig())
        mgr.publish_decoded("tetra", 392_412_500, events)
        rows = mgr.hub.since(0, addon="tetra")
        self.assertGreaterEqual(len(rows), 6)
        self.assertTrue(any("TEST CLEAR SDS" in r["summary"] for r in rows))

    def test_codec_path_requires_local_or_password_on_addons_configure(self) -> None:
        from unittest import mock
        from falconsdr.web import server
        # Simulate a non-local client trying to set tetra codec_path without an access password.
        self.assertFalse(server.may_change_command_line("", "192.168.50.99"))
        self.assertTrue(server.may_change_command_line("secret", "192.168.50.99"))
        self.assertTrue(server.may_change_command_line("", "127.0.0.1"))
        # Verify server.Handler.addons actually returns 403 for codec_path from a remote IP.
        errors = []
        app = mock.Mock(token="", controller=mock.Mock())
        Handler = server.make_handler(app)
        h = Handler.__new__(Handler)
        h.path = "/api/addons/configure"
        h.command = "POST"
        h.client_address = ("192.168.50.99", 12345)
        h._body = lambda: {"id": "tetra", "codec_path": "/bin/sh"}
        h._error = lambda code, msg: errors.append((code, msg))
        h._json = mock.Mock()
        h.addons({})
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0][0], 403)
        app.controller.addons.configure.assert_not_called()

    def test_tetra_scanner_integration_visit_cap_recording_limit_and_reflections(self) -> None:
        import time
        from types import SimpleNamespace
        from falconsdr.channelizer import ScanWindow
        from falconsdr.config import AppConfig
        from falconsdr.models import Modulation
        from falconsdr.scanner_engine import ScannerEngine, _TETRA_SCAN_VISIT_S

        cfg = AppConfig()
        cfg.recording.enabled = True
        cfg.recording.max_concurrent_recordings = 2
        eng = ScannerEngine(cfg, [], [])
        # Two windows -> multi-window scan mode
        w1 = ScanWindow(center_hz=391_000_000, freqs=[390_337_500, 392_037_500])
        w2 = ScanWindow(center_hz=426_000_000, freqs=[426_087_500, 426_112_500])
        eng._default_lane.windows = [w1, w2]
        eng._channel_mod_map = {
            390_337_500: Modulation.TETRA,
            392_037_500: Modulation.TETRA,
            392_237_500: Modulation.TETRA,
            121_500_000: Modulation.AM,
        }

        def fake_tetra_slot(freq, age_s, active_voice=False, has_codec=False):
            tetra = SimpleNamespace(has_codec=has_codec, has_active_voice=lambda: active_voice)
            return SimpleNamespace(
                freq_hz=freq, modulation=Modulation.TETRA, tetra=tetra, data_decoder=None,
                opened_at=time.monotonic() - age_s, level_history=[-35.0] * 30,
            )

        # 1. Codec-less TETRA slots must NOT consume max_concurrent_recordings (2).
        eng._slots[390_337_500] = fake_tetra_slot(390_337_500, age_s=1.0)
        eng._slots[392_037_500] = fake_tetra_slot(392_037_500, age_s=1.0)
        self.assertFalse(eng._at_recording_capacity(392_237_500))  # 3rd TETRA slot allowed
        self.assertFalse(eng._at_recording_capacity(121_500_000))  # voice channel still allowed!

        # 2. Multi-window TETRA visit completes after _TETRA_SCAN_VISIT_S, unless Held or active voice.
        self.assertFalse(eng._tetra_visit_done())
        eng._slots[390_337_500].opened_at = time.monotonic() - (_TETRA_SCAN_VISIT_S + 0.5)
        self.assertTrue(eng._tetra_visit_done())
        eng._hold = True
        self.assertFalse(eng._tetra_visit_done())
        eng._hold = False
        eng._slots[390_337_500] = fake_tetra_slot(390_337_500, age_s=_TETRA_SCAN_VISIT_S + 1.0, active_voice=True, has_codec=True)
        self.assertFalse(eng._tetra_visit_done())

        # Single-window scan stays parked indefinitely on TETRA.
        eng._slots[390_337_500] = fake_tetra_slot(390_337_500, age_s=_TETRA_SCAN_VISIT_S + 5.0)
        eng._default_lane.windows = [w1]
        self.assertFalse(eng._tetra_visit_done())


if __name__ == "__main__":
    unittest.main()


class TetraCodecExtractTest(unittest.TestCase):
    def test_extract_keeps_only_lowercased_c_code_files(self) -> None:
        import tempfile
        import zipfile
        from falconsdr.addons import tetra_codec
        with tempfile.TemporaryDirectory() as d:
            z = Path(d) / "c.zip"
            with zipfile.ZipFile(z, "w") as zf:
                zf.writestr("C-CODE/SDEC_TET.C", "a")
                zf.writestr("C-CODE/../evil.c", "b")        # a path that tries to leave the folder
                zf.writestr("AMR-CODE/x.c", "c")            # not needed
            out = Path(d) / "out"
            out.mkdir()
            tetra_codec._extract(z, out)
            self.assertEqual([p.name for p in out.iterdir()], ["sdec_tet.c"])
            self.assertFalse((Path(d) / "evil.c").exists())


class UniversalAddonsTest(unittest.TestCase):
    """External add-ons (rtl_433, wmbusmeters, vdl2) work on every supported SDR via IQ stdin piping."""

    def test_non_rtlsdr_drivers_route_all_external_addons_to_pipe_runners(self) -> None:
        from unittest import mock
        from falconsdr.addons.manager import AddonManager
        from falconsdr.addons.rtl433_mux import Rtl433MuxRunner, Vdl2PipeRunner
        from falconsdr.config import AppConfig

        m = AddonManager(AppConfig())
        m.configure("wmbusmeters", {"options": {"meters": [{"name": "W", "id": "2198715e", "driver": "auto", "key": "NOKEY"}]}})
        for driver in ("hackrf_native", "airspy_native", "airspyhf_native", "hydrasdr_native",
                       "bladerf_native", "plutosdr_native", "sdrplay_native", "rtl_tcp", "spyserver"):
            dev = {"driver": driver, "device_args": "host=127.0.0.1,port=5555" if driver in ("rtl_tcp", "spyserver") else ""}
            f_rtl, _ = m._runner_spec("rtl_433", "/bin/rtl_433", dev)
            self.assertTrue(callable(f_rtl), driver)
            self.assertIsInstance(f_rtl(lambda *_: None, lambda *_: None), Rtl433MuxRunner)

            f_vdl, _ = m._runner_spec("vdl2", "/bin/dumpvdl2", dev)
            self.assertTrue(callable(f_vdl), driver)
            vdl = f_vdl(lambda *_: None, lambda *_: None)
            self.assertIsInstance(vdl, Vdl2PipeRunner)
            self.assertGreaterEqual(vdl._oversample, 10)
            self.assertTrue(all(abs(f - vdl._center_hz) >= 25_000 for f in vdl._freqs_hz))

            with mock.patch.object(m, "program", side_effect=lambda aid: f"/bin/{aid}"):
                f_wmb, parse_wmb = m._runner_spec("wmbusmeters", "/bin/wmbusmeters", dev)
                self.assertTrue(callable(f_wmb), driver)
                r_wmb = f_wmb(lambda *_: None, lambda *_: None)
                self.assertIsInstance(r_wmb, Rtl433MuxRunner)
                self.assertEqual(r_wmb._freqs_mhz, [868.95])
                self.assertIn("-R", r_wmb._child_flags)
                self.assertIn("104", r_wmb._child_flags)
                # Standalone wM-Bus parser ignores non-wmbusmeters JSON lines.
                self.assertIsNone(parse_wmb('{"model":"Nexus-T","id":1,"temperature_C":20.5}'))

    @unittest.skipIf(os.name == "nt", "uses a shebang stand-in script")
    def test_vdl2_pipe_runner_resamples_and_pipes_s16le_iq(self) -> None:
        import threading
        import time
        from unittest import mock
        import numpy as np
        from falconsdr.addons import rtl433_mux
        from falconsdr.sdr_backend import SdrBackend

        folder = tempfile.mkdtemp(dir=_HOME)
        # Reads 1024 bytes of S16_LE IQ from stdin and prints the passed CLI flags as a line.
        prog = _script(folder, "import sys\ndata = sys.stdin.buffer.read(1024)\nprint('GOT:' + str(len(data)) + ':' + ' '.join(sys.argv[1:]), flush=True)\n")

        class _FakeBackend(SdrBackend):
            def __init__(self):
                self.sample_rate = 2_500_000.0     # Airspy R2 rate -> forces resampling to 105k * oversample
                self.freq = 0.0
                self.closed = False
            def set_frequency(self, f: float) -> None:
                self.freq = f
            def set_gain(self, mode: str, db: float) -> None:
                pass
            def read(self, n: int) -> np.ndarray:
                time.sleep(0.005)
                return np.full(n, 0.25 - 0.25j, dtype=np.complex64)
            def close(self) -> None:
                self.closed = True

        backend = _FakeBackend()
        lines: list[str] = []
        done = threading.Event()
        with mock.patch.object(rtl433_mux, "open_real_backend", return_value=backend):
            runner = rtl433_mux.Vdl2PipeRunner(
                prog, {"driver": "airspy_native", "device_args": ""}, [136_725_000, 136_975_000],
                on_line=lambda s: (lines.append(s), done.set()), on_exit=lambda _c: done.set(),
            )
            runner.start()
            done.wait(timeout=5.0)
            runner.stop()
        self.assertTrue(backend.closed)
        self.assertTrue(lines, runner.stderr_lines())
        self.assertIn("GOT:1024:", lines[0])
        self.assertIn("--iq-file - --sample-format S16_LE", lines[0])
        self.assertIn(f"--centerfreq {runner._center_hz}", lines[0])
        self.assertAlmostEqual(backend.freq, runner._center_hz, delta=1.0)


from falconsdr.models import Modulation  # noqa: E402


class HamTest(unittest.TestCase):
    """SSTV, CW, RTTY and PSK (addons/ham.py). The decoding itself is tested in ham-rs (cargo test)."""

    def setUp(self) -> None:
        import tempfile
        from falconsdr.addons import ham
        from falconsdr.addons.manager import AddonManager
        from falconsdr.config import AppConfig
        self.ham, self.cfg = ham, AppConfig()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.gallery = ham.Gallery(Path(tmp.name))
        self.manager = AddonManager(self.cfg)
        self.manager.gallery = self.gallery

    def _info(self, ts: float) -> dict:
        return {"ts": ts, "freq_hz": 14_230_000, "mode": "Robot 36", "width": 4, "height": 3, "rows": 3, "complete": True, "quality": 0.9}

    def test_demodulation_and_arguments(self) -> None:
        d, a = self.ham.demodulation, self.ham.arguments
        self.assertEqual([d("sstv", 145_800_000), d("sstv", 14_230_000), d("sstv", 3_730_000), d("rtty", 14_085_000), d("cw", 7_030_000), d("psk", 144_138_000)],
                         [Modulation.NFM, Modulation.USB, Modulation.LSB, Modulation.LSB, Modulation.USB, Modulation.USB])
        self.assertEqual(d("sstv", 14_230_000, "NFM"), Modulation.NFM)
        self.assertEqual(a("cw", {"wpm": 20, "tone": "", "threshold": 45}, Modulation.USB), ["--mode", "cw", "--wpm", "20", "--threshold", "0.45"])
        self.assertEqual(a("psk", {"mode": "63", "tone": ""}, Modulation.USB), ["--mode", "psk", "--baud", "62.5"])
        self.assertEqual(a("rtty", {"polarity": "normal"}, Modulation.USB)[-1], "no")
        self.assertEqual(a("rtty", {"polarity": "normal"}, Modulation.LSB)[-1], "yes")

    def test_options_are_checked(self) -> None:
        self.manager.configure("cw", {"options": {"wpm": "18", "threshold": 60, "nonsense": 1}})
        self.assertEqual(self.cfg.addons.options["cw"]["wpm"], 18)
        self.assertNotIn("nonsense", self.cfg.addons.options["cw"])
        for bad in ({"wpm": 900}, {"demod": "XYZ"}, {"tone": "; rm"}):
            with self.assertRaises(ValueError):
                self.manager.configure("cw", {"options": bad})

    def test_claims_only_the_dial_frequency_on_ssb(self) -> None:
        self.cfg.addons.enabled = ["sstv", "cw"]
        with mock.patch.object(self.manager, "program", return_value="/bin/false"):
            self.assertIsNone(self.manager.claim(14_231_000))
            self.assertEqual(self.manager.claim(14_230_000).modulation, Modulation.USB)
            self.assertEqual(self.manager.claim(145_802_000).addon_id, "sstv")
        with mock.patch.object(self.manager, "program", return_value=None):       # not built: the channel is played as usual
            self.assertIsNone(self.manager.claim(14_230_000))

    def test_gallery_keeps_details_and_refuses_paths(self) -> None:
        first = self.gallery.save(bytes(range(36)), self._info(1_790_000_000.0))
        second = self.gallery.save(bytes(36), self._info(1_790_000_100.0))
        self.assertEqual([p["id"] for p in self.gallery.list()], [second, first])
        self.assertEqual(self.gallery.list()[1]["mode"], "Robot 36")
        self.assertTrue(self.gallery.path(first).read_bytes().startswith(b"\x89PNG"))
        for bad in ("../config", "a/b", "", "x" * 90, first + ".png"):
            self.assertIsNone(self.gallery.path(bad))
        self.assertEqual(self.gallery.delete([first, "../config"]), 1)
        with mock.patch.object(self.ham, "MAX_PICTURES", 2):
            for i in range(3):
                self.gallery.save(bytes(36), self._info(1_790_001_000.0 + i))
        self.assertEqual(len(self.gallery.list()), 2)

    def test_png_holds_the_same_pixels(self) -> None:
        import zlib
        rgb = np.random.default_rng(3).integers(0, 256, 5 * 7 * 3, dtype=np.uint8)
        data = self.ham.png(rgb.tobytes(), 7)
        at = data.index(b"IDAT")
        raw = np.frombuffer(zlib.decompress(data[at + 4:at + 4 + int.from_bytes(data[at - 4:at], "big")]), dtype=np.uint8).reshape(5, 22)
        self.assertTrue((raw[:, 0] == 1).all())
        pixels = np.cumsum(raw[:, 1:].reshape(5, 7, 3), axis=1, dtype=np.uint8)
        self.assertTrue((pixels.reshape(-1) == rgb).all())

    def _decode(self, addon_id: str, *generate: str) -> list[dict]:
        import subprocess
        exe = self.ham.ham_executable()
        if exe is None:
            self.skipTest("falconsdr-ham is not built (cargo build --release in ham-rs/)")
        audio = np.frombuffer(subprocess.run([str(exe), "--generate", *generate], stdout=subprocess.PIPE, check=True).stdout, dtype="<f4")
        got: list[dict] = []
        dec = self.ham.HamSlotDecoder(addon_id, 14_070_000, exe, ["--mode", addon_id], got.append, self.gallery)
        for i in range(0, audio.size, 12_500):
            while dec._queue.qsize() > 32:       # faster than real time: do not overrun the queue
                threading.Event().wait(0.002)
            self.assertEqual(dec.feed(audio[i:i + 12_500]), [])
        dec.note_level(-42.0)
        dec.close()
        dec.join(20)
        self.assertTrue(dec.ended)
        return got

    def test_text_through_the_program(self) -> None:
        got = self._decode("psk", "psk31", "CQ DE SP0ABC PSE K")
        self.assertEqual((got[0]["kind"], got[0]["mode"], got[0]["sig_level"]), ("text", "PSK31", -42.0))
        self.assertIn("CQ DE SP0ABC PSE K", " ".join(e["text"] for e in got))

    def test_picture_through_the_program(self) -> None:
        got = self._decode("sstv", "Robot 36")
        self.assertEqual([(e["kind"], e["mode"], e["complete"]) for e in got], [("sstv", "Robot 36", True)])
        self.assertIsNotNone(self.gallery.path(got[0]["image"]))

    def test_a_program_that_dies_does_not_hurt(self) -> None:
        ended: list = []
        dec = self.ham.HamSlotDecoder("cw", 1, Path(sys.executable), ["-c", "print('not json')"], self.fail, self.gallery, ended.append)
        for _ in range(100):
            dec.feed(np.zeros(1000, dtype=np.float32))
        dec.close()
        dec.join(20)
        self.assertEqual(ended, [dec])


class NrGtcrnAddonTest(unittest.TestCase):
    """GTCRN neural noise reduction add-on: catalog, perceptual curve, streaming attenuation and live switching."""

    def tearDown(self) -> None:
        from falconsdr.addons import nr
        nr.sync_runtime(False)

    def test_manager_catalog_and_options(self) -> None:
        from falconsdr.addons import manager as mgr_mod, nr
        from falconsdr.config import AppConfig
        cfg = AppConfig()
        mgr = mgr_mod.AddonManager(cfg)
        status = {a["id"]: a for a in mgr.status()}
        self.assertIn("nr_gtcrn", status)
        a = status["nr_gtcrn"]
        self.assertEqual(a["kind"], "audio")
        self.assertFalse(mgr.can_run("nr_gtcrn"))
        self.assertFalse(mgr.can_decode("nr_gtcrn"))
        self.assertIsNone(mgr.claim(125_450_000))
        self.assertEqual(a["options"], {"bandpass": True})

        with mock.patch.object(cfg, "save"):
            mgr.configure("nr_gtcrn", {"enabled": True, "options": {"bandpass": False}})
        self.assertIn("nr_gtcrn", cfg.addons.enabled)
        self.assertEqual(cfg.addons.options["nr_gtcrn"], {"bandpass": False})
        # Perceptual dry mix curve: 100% -> 0.0 (no hiss leak), 80% < 0.04, 0% -> 1.0
        self.assertEqual(nr.perceptual_dry_mix(1.0), 0.0)
        self.assertLess(nr.perceptual_dry_mix(0.8), 0.04)
        self.assertEqual(nr.perceptual_dry_mix(0.0), 1.0)

    def test_switchable_reducer_attenuates_noise_and_toggles_live(self) -> None:
        from falconsdr.addons import nr
        env_model = os.environ.get("FALCONSDR_GTCRN_TEST_MODEL", "")
        model = nr.nr_model_path(env_model)
        if model is None or not nr.has_onnxruntime():
            self.skipTest("GTCRN model or onnxruntime not installed")
        rng = np.random.default_rng(42)
        noise = rng.normal(0.0, 0.12, RATE * 2).astype(np.float32)
        noise[500] = np.nan

        nr.sync_runtime(True, custom_path=str(model), options={"bandpass": True})
        red = nr.make_noise_reducer(RATE)
        self.addCleanup(red.close)
        chunks = [red.process(noise[i:i + 375], strength=1.0) for i in range(0, noise.size, 375)]
        out = np.concatenate(chunks)
        self.assertGreater(out.size, RATE)
        self.assertTrue(np.all(np.isfinite(out)))
        in_rms = float(np.sqrt(np.mean(np.nan_to_num(noise)[RATE // 2:out.size] ** 2)))
        out_rms = float(np.sqrt(np.mean(out[RATE // 2:] ** 2)))
        # Expect > 20 dB stationary noise suppression on pure white noise
        self.assertLess(out_rms, in_rms * 0.10, f"in_rms={in_rms:.4f} out_rms={out_rms:.4f}")
        self.assertIsNotNone(red._gtcrn)

        # Toggle off live: switches cleanly back to built-in Python NoiseReducer
        nr.sync_runtime(False)
        out2 = red.process(np.nan_to_num(noise[:1024]), strength=0.75)
        self.assertIsNone(red._gtcrn)
        self.assertIsNotNone(red._python)
        self.assertEqual(red.engine_name, "builtin")
        self.assertTrue(np.all(np.isfinite(out2)))

    def test_mock_gtcrn_streaming_nan_fallback_and_checksum(self) -> None:
        import io
        from falconsdr.addons import nr

        class _IdentitySess:
            def __init__(self, mode: str = "id") -> None:
                self.mode = mode

            def run(self, _out, feeds):
                mix = feeds["mix"]
                if self.mode == "nan":
                    mix = np.full_like(mix, np.nan)
                elif self.mode == "boom":
                    raise RuntimeError("simulated onnx crash")
                return mix, feeds["conv_cache"], feeds["tra_cache"], feeds["inter_cache"]

        # 1. Exact COLA reconstruction & short chunks at 16 kHz with identity mock session
        red = nr.GtcrnNoiseReducer(16_000, _IdentitySess("id"), bandpass=False)
        t = np.arange(4096, dtype=np.float32) / 16_000.0
        sig = (0.4 * np.sin(2.0 * np.pi * 1000.0 * t)).astype(np.float32)
        chunks = [red.process(sig[i:i + 123], strength=1.0) for i in range(0, sig.size, 123)]
        out = np.concatenate(chunks)
        self.assertGreater(out.size, 3000)
        self.assertTrue(np.all(np.isfinite(out)))
        # After 1-frame startup latency, identity STFT/ISTFT matches input closely
        err = float(np.max(np.abs(out[512:2560] - sig[512:2560])))
        self.assertLess(err, 1e-4)

        # 2. NaN from ONNX resets state and returns finite dry audio instead of poisoning OLA forever
        nan_red = nr.GtcrnNoiseReducer(16_000, _IdentitySess("nan"), bandpass=False)
        nan_out = nan_red.process(sig[:1024], strength=1.0)
        self.assertTrue(np.all(np.isfinite(nan_out)))
        self.assertTrue(np.all(np.isfinite(nan_red._ola)))

        # 3. Runtime inference exception in SwitchableNoiseReducer falls back to built-in instead of crashing scanner
        with tempfile.TemporaryDirectory() as td:
            fake_model = Path(td) / "gtcrn_simple.onnx"
            fake_model.write_bytes(b"fake")
            boom_sess = _IdentitySess("boom")
            with mock.patch.object(nr, "has_onnxruntime", return_value=True), \
                 mock.patch.object(nr, "_get_cached_session", return_value=boom_sess), \
                 mock.patch.object(nr, "_load_session", return_value=boom_sess):
                nr.sync_runtime(True, custom_path=str(fake_model), options={"bandpass": False})
                sw = nr.make_noise_reducer(16_000)
                self.assertEqual(sw.engine_name, "nr_gtcrn")
                res = sw.process(sig[:1024], strength=0.8)
                self.assertEqual(sw.engine_name, "builtin")
                self.assertTrue(np.all(np.isfinite(res)))

        # 4. Installer rejects checksum mismatch and leaves no model or .tmp file behind
        with tempfile.TemporaryDirectory() as td:
            bin_dir = Path(td) / "nr_gtcrn"
            with mock.patch.object(nr, "NR_BIN_DIR", bin_dir), \
                 mock.patch.object(nr, "has_onnxruntime", return_value=True), \
                 mock.patch.object(nr, "_urlopen", return_value=io.BytesIO(b"corrupt-model")):
                nr._install_state.update(running=True, log=[], error="", hint="")
                nr._install_thread()
            st = nr.install_state()
            self.assertIn("checksum mismatch", st["error"].lower())
            self.assertFalse((bin_dir / nr.GTCRN_FILENAME).exists())
            self.assertFalse((bin_dir / "gtcrn_simple.onnx.tmp").exists())


class AcarsEnrichTest(unittest.TestCase):
    """ACARS structured enrichment: coordinates, flight level, route, and link-layer tagging."""

    def test_enriches_real_position_route_and_link_patterns(self) -> None:
        import json
        from falconsdr.addons.acars import enrich_acars
        from falconsdr.addons.external import parse_vdl2
        from falconsdr.addons.manager import summarize
        # Label 16 decimal position + altitude (including adjacent 5-digit fields like 01234,37012)
        e1 = enrich_acars({"label": "16", "text": "152148,01234,37012,0005,1070,N 49.255,E 19.676"})
        self.assertAlmostEqual(e1["lat"], 49.255, places=3)
        self.assertAlmostEqual(e1["lon"], 19.676, places=3)
        self.assertEqual(e1["altitude_ft"], 37012)
        # Label B0 ARINC DDMM.m position
        e2 = enrich_acars({"label": "B0", "text": "/EPWW.AFN/FMHQTR719,.A7-BAI,06A063,042430/FPON49445E020351,1"})
        self.assertAlmostEqual(e2["lat"], 49.74167, places=3)
        self.assertAlmostEqual(e2["lon"], 20.58500, places=3)
        # Label H1 #M1BPOS + FL365
        e3 = enrich_acars({"label": "H1", "text": "#M1BPOSN50104E021072,N50097E021074,054555,365,N50365E021006"})
        self.assertAlmostEqual(e3["lat"], 50.17333, places=3)
        self.assertAlmostEqual(e3["lon"], 21.12000, places=3)
        self.assertEqual(e3["altitude_ft"], 36500)
        # Route extraction without false-positive on normal English words or glued digits
        e4 = enrich_acars({"label": "H1", "text": "#10BSB0122BA_A6-EGM  OMDBEPWA375\n 49487"})
        self.assertEqual(e4["route"], "OMDB → EPWA")
        e5 = enrich_acars({"label": "37", "text": "59,G,EPWA,LRCL,25/-"})
        self.assertEqual(e5["route"], "EPWA → LRCL")
        e6 = enrich_acars({"label": "80", "text": "FLTWATCH:HELLO. COMMUNICATION123 REGISTRATION456"})
        self.assertNotIn("route", e6)
        self.assertNotIn("layer", e6)
        # Empty link pings tagged as link layer
        self.assertEqual(enrich_acars({"label": "_?", "text": ""}).get("layer"), "link")
        self.assertEqual(enrich_acars({"label": "Q0", "text": ""}).get("layer"), "link")
        # VDL2 ACARS payload also gets enriched server-side
        vdl_line = json.dumps({"vdl2": {"freq": 136975000, "avlc": {
            "src": {"addr": "48ad01"}, "dst": {"addr": "2196f7"}, "frame_type": "I",
            "acars": {"reg": ".SP-LVA", "label": "16", "flight": "LO001", "msg_text": "01234,35000,N 52.100,E 20.900"},
        }}})
        vdl_ev, _ = parse_vdl2(vdl_line)
        self.assertEqual(vdl_ev["altitude_ft"], 35000)
        self.assertAlmostEqual(vdl_ev["lat"], 52.1, places=3)
        # TETRA timeslot does not collide with EventHub Unix timestamp
        self.assertIn("TS 3", summarize({"kind": "tetra", "subtype": "call", "timeslot": 3, "ts": 1767210623.5, "gssi": 100}))
