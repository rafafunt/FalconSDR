"""The add-on catalog, what is switched on, which channels the built-in decoders claim, and the one
external program that may hold the dongle. Owned by the Controller (see AGENTS.md gotcha 58)."""
from __future__ import annotations

import re
import os
import shlex
import sys
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from ..config import CONFIG_DIR, AppConfig, VfoRangeConfig
from ..i18n import tr
from ..models import Modulation
from .acars import AcarsDecoder
from .aprs import AprsDecoder
from . import ham, nr as nr_addon, tetra as tetra_addon
from .events import EventHub
from .stats import StatsStore
from ..sdr_backend import HAVE_RTLSDR_NATIVE, RtlSdrBackend, SoapyBackend
from . import install as installer
from .external import BIN_DIR, ExternalRunner, find_program, list_rtl433_protocols, parse_rtl_433, parse_vdl2, parse_wmbusmeters
from .rtl433_mux import Rtl433MuxRunner, Vdl2PipeRunner, should_use_mux

_LOCAL_RTLSDR_DRIVERS = ("", "auto", "rtlsdr", "rtlsdr_native")

_BUSY_RETRY_S = 3.0               # pause before starting a program again after "receiver busy"
_ESTABLISHED_S = 10.0             # a program that ran this long did work: when it ends by itself, its receiver was lost
_LOST_RETRY_S = 5.0               # how often to look whether the receiver is back
_MAX_RESTARTS = 5                 # ...but a program that keeps ending with its receiver in place is given up
_RESTARTS_FORGOTTEN_S = 600.0
CLAIM_TOLERANCE_HZ = 4200          # half the 8.333 kHz airband grid: one grid point per claimed channel
METER_KEY_MASK = "••••••••"        # AES-128 keys are secrets: stored in config.json, masked towards the browser


@dataclass(frozen=True)
class AddonSpec:
    id: str
    name: str
    kind: str                      # "builtin" (our code, on a scanner slot) or "external" (a program the user installs)
    summary: str
    license: str
    homepage: str = ""
    modulation: Modulation | None = None   # builtin: what the slot's demodulator must do
    frequencies: str = ""          # AddonsConfig field with the channels
    exe: tuple[str, ...] = ()
    experimental: bool = False


CATALOG: tuple[AddonSpec, ...] = (
    AddonSpec("acars", "ACARS", "builtin",
              "Reads aircraft text messages (ACARS, 131.5-131.9 MHz) from the channels the scanner stops on, instead of recording their buzz.",
              "FalconSDR, GPL-3.0-or-later", modulation=Modulation.AM, frequencies="acars_frequencies_hz", experimental=True),
    AddonSpec("aprs", "APRS", "builtin",
              "Reads amateur-radio position reports, weather and messages (APRS, 144.800 MHz) from the channels the scanner stops on.",
              "FalconSDR, GPL-3.0-or-later", modulation=Modulation.NFM, frequencies="aprs_frequencies_hz"),
    AddonSpec("rtl_433", "rtl_433 sensors", "external",
              "Weather stations, thermometers and other 433/868 MHz sensors, decoded by rtl_433. Needs the receiver for itself while it runs.",
              "rtl_433: GPL-2.0", homepage="https://github.com/merbanan/rtl_433", exe=("rtl_433", "rtl_433.exe")),
    AddonSpec("wmbusmeters", "wM-Bus meters", "external",
              "Decodes your own Wireless M-Bus water, heat or gas meters via wmbusmeters (using rtl_433). Needs the receiver for itself while it runs.",
              "wmbusmeters: GPL-3.0-or-later", homepage="https://github.com/wmbusmeters/wmbusmeters",
              exe=("wmbusmeters", "wmbusmeters.exe"), experimental=True),
    AddonSpec("vdl2", "VDL2", "external",
              "Reads VDL Mode 2 aircraft data link (136.7-137 MHz) with dumpvdl2. Needs the receiver for itself while it runs.",
              "dumpvdl2: GPL-3.0, libacars: MIT", homepage="https://github.com/szpajder/dumpvdl2",
              frequencies="vdl2_frequencies_hz", exe=("dumpvdl2", "dumpvdl2.exe")),
    AddonSpec("tetra", "TETRA (clear-mode)", "builtin",
              "Decodes unencrypted TETRA downlink control channels (MCC/MNC/LA, clear calls, SDS text, LIP GPS). Encrypted networks and calls stay muted and are never decrypted.",
              "FalconSDR, GPL-3.0-or-later", modulation=Modulation.TETRA, frequencies="tetra_frequencies_hz",
              exe=("falconsdr-tetra", "falconsdr-tetra.exe"), experimental=True),
    AddonSpec("sstv", "SSTV pictures", "builtin",
              "Receives pictures sent by radio amateurs and the space station (SSTV: Robot, Martin, Scottie and PD modes) and keeps them in a gallery.",
              "FalconSDR, GPL-3.0-or-later", frequencies="sstv_frequencies_hz", exe=("falconsdr-ham", "falconsdr-ham.exe"), experimental=True),
    AddonSpec("cw", "Morse code (CW)", "builtin",
              "Turns Morse code into text. Finds the tone and the speed by itself, or uses the ones you set.",
              "FalconSDR, GPL-3.0-or-later", frequencies="cw_frequencies_hz", exe=("falconsdr-ham", "falconsdr-ham.exe"), experimental=True),
    AddonSpec("rtty", "RTTY", "builtin",
              "Reads amateur radioteletype (RTTY, usually 45.45 baud with a 170 Hz shift). Finds shift, speed and polarity by itself, or uses the ones you set.",
              "FalconSDR, GPL-3.0-or-later", frequencies="rtty_frequencies_hz", exe=("falconsdr-ham", "falconsdr-ham.exe"), experimental=True),
    AddonSpec("psk", "PSK31 / PSK63", "builtin",
              "Reads amateur keyboard chats in PSK31 and PSK63.",
              "FalconSDR, GPL-3.0-or-later", frequencies="psk_frequencies_hz", exe=("falconsdr-ham", "falconsdr-ham.exe"), experimental=True),
    AddonSpec("nr_mmse", "Advanced noise reduction (MMSE-LSA)", "audio",
              "Fast Rust radio noise reducer (Ephraim-Malah MMSE-LSA, speech-presence noise tracker, auto-notch and AM de-clicker). Replaces the built-in noise reduction for live audio and recordings when switched on.",
              "FalconSDR, GPL-3.0-or-later", exe=("libfalconsdr_nr.so", "libfalconsdr_nr.dylib", "falconsdr_nr.dll")),
)
SPECS = {s.id: s for s in CATALOG}


# What can be set for an external program. Everything is checked and turned into flags here (never passed through
# as text), so a typo cannot become a command line. rtl_433: -f/-H/-g/-p/-C; dumpvdl2: --gain/--correction.
RTL433_BANDS = {"433": [433.92], "868": [868.3], "wmbus": [868.95], "315": [315.0], "345": [345.0], "915": [915.0], "433+868": [433.92, 868.3]}
RTL433_PRESET_BANDS = ("433", "868", "wmbus", "315", "345", "915")
RTL433_SAMPLE_RATES = ("", "250k", "1000k", "1200k", "2048k")     # "" = rtl_433's own 250k; wM-Bus and some TPMS need more
OPTION_DEFAULTS: dict[str, dict] = {
    "rtl_433": {"band": "433", "bands": ["433"], "custom_mhz": "", "hop_s": 30, "gain": "", "ppm": 0, "units": "native", "sample_rate": "",
                "remotes": False, "extra_decoders": []},
    "wmbusmeters": {"meters": [], "gain": "", "ppm": 0},
    "vdl2": {"gain": "", "ppm": 0},
    # Amateur radio: "" = found automatically (addons/ham.py turns these into the program's arguments).
    "sstv": {"demod": "auto"},
    "cw": {"demod": "auto", "wpm": "", "tone": "", "threshold": 45},
    "rtty": {"demod": "auto", "baud": "", "shift": "", "polarity": "auto", "tone": ""},
    "psk": {"demod": "auto", "mode": "auto", "tone": ""},
    "nr_mmse": {"profile": "balanced", "notch": True, "declick": True},
}
_CHOICES = {"demod": ("auto", "NFM", "USB", "LSB"), "polarity": ("auto", "normal", "reverse"), "mode": ("auto", "31", "63"), "profile": ("balanced", "strong")}
_AUTO_NUMBERS = {"wpm": (5, 60), "tone": (300, 2800), "baud": (40, 110), "shift": (60, 1000)}


def _bands_from_band(band: str) -> list[str]:
    if band == "433+868":
        return ["433", "868"]
    if band == "custom":
        return []
    return [band] if band in RTL433_PRESET_BANDS else ["433"]


def _band_from_bands(bands: list[str], custom_mhz: str) -> str:
    if custom_mhz:
        return "custom"
    if bands in (["433", "868"], ["868", "433"]):
        return "433+868"
    return bands[0] if len(bands) == 1 else "custom"


def _number(value, low: float, high: float, name: str) -> float:
    try:
        number = float(str(value).replace(",", "."))
    except ValueError as exc:
        raise ValueError(f"{name}: not a number") from exc
    if not low <= number <= high:
        raise ValueError(f"{name}: must be between {low:g} and {high:g}")
    return number


def _validate_option(key: str, value):
    if key == "band":
        if value not in (*RTL433_BANDS, "custom"):
            raise ValueError("band: unknown")
        return value
    if key == "bands":
        if not isinstance(value, (list, tuple, set)):
            raise ValueError("bands: must be a list")
        cleaned: list[str] = []
        for item in value:
            if item not in RTL433_PRESET_BANDS:
                raise ValueError(f"bands: unknown {item!r}")
            if item not in cleaned:
                cleaned.append(item)
        return cleaned
    if key == "custom_mhz":
        # "433.92, 868.3" (a comma and a space) separates; "868,95" (a comma between digits) is a decimal comma.
        tokens = re.split(r"[\s;]+", re.sub(r",\s+", " ", str(value).strip()))
        return " ".join(f"{_number(v, 1, 6000, 'frequency'):g}" for v in tokens if v)
    if key == "hop_s":
        return int(_number(value, 1, 3600, "hop"))
    if key == "gain":
        return "" if str(value).strip() == "" else _number(value, 0, 80, "gain")
    if key == "ppm":
        return int(_number(value, -500, 500, "ppm"))
    if key == "units":
        if value not in ("native", "si", "customary"):
            raise ValueError("units: unknown")
        return value
    if key == "sample_rate":
        if value not in RTL433_SAMPLE_RATES:
            raise ValueError("sample rate: unknown")
        return value
    if key in _CHOICES:
        if value not in _CHOICES[key]:
            raise ValueError(f"{key}: unknown")
        return value
    if key in _AUTO_NUMBERS:
        return "" if str(value).strip() == "" else _number(value, *_AUTO_NUMBERS[key], key)
    if key == "threshold":
        return int(_number(value, 20, 80, "threshold"))
    if key in ("remotes", "notch", "declick"):
        return bool(value)
    if key == "extra_decoders":
        if not isinstance(value, (list, tuple, set)):
            raise ValueError("decoder: must be a list")
        return sorted({int(_number(v, 1, 999, "decoder")) for v in value})[:80]
    if key == "meters":
        if not isinstance(value, (list, tuple)):
            raise ValueError("meters: must be a list")
        cleaned_meters: list[dict] = []
        seen_ids: set[str] = set()
        for item in value[:32]:
            if not isinstance(item, dict):
                raise ValueError("meter: must be an object")
            meter_id = str(item.get("id", "")).strip()
            if not re.fullmatch(r"[0-9A-Fa-f]{4,16}", meter_id):
                raise ValueError("meter id: must be 4-16 hex characters")
            mid = meter_id.lower()
            if mid in seen_ids:
                raise ValueError(f"meter id: duplicate {mid}")
            seen_ids.add(mid)
            name = re.sub(r"[\r\n\t]+", " ", str(item.get("name") or "Meter")).strip().lstrip("-").strip()[:40] or "Meter"
            driver = str(item.get("driver") or "auto").strip() or "auto"
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}", driver):
                raise ValueError("meter driver: invalid")
            mkey = str(item.get("key") or "NOKEY").strip() or "NOKEY"
            if mkey.upper() == "NOKEY":
                mkey = "NOKEY"
            elif not re.fullmatch(r"[0-9A-Fa-f]{32}", mkey):
                raise ValueError("meter key: must be NOKEY or 32 hex characters")
            else:
                mkey = mkey.lower()
            cleaned_meters.append({"name": name, "id": mid, "driver": driver, "key": mkey})
        return cleaned_meters
    return value


def mask_options(addon_id: str, opts: dict) -> dict:
    """Return a copy of add-on options safe to send to the browser (masks stored wM-Bus AES keys)."""
    if addon_id != "wmbusmeters" or not isinstance(opts, dict):
        return dict(opts) if isinstance(opts, dict) else {}
    out = dict(opts)
    meters = opts.get("meters")
    if isinstance(meters, list):
        out["meters"] = [
            {**m, "key": METER_KEY_MASK if m.get("key") and str(m.get("key")).upper() != "NOKEY" else "NOKEY",
             "key_set": bool(m.get("key") and str(m.get("key")).upper() != "NOKEY")}
            for m in meters if isinstance(m, dict)
        ]
    return out


def clean_options(addon_id: str, current: dict, patch: dict) -> dict:
    """``current`` updated with the valid keys of ``patch``; validates stored values too
    (bad values already on disk/via /api/config fall back to defaults, bad values in ``patch`` raise ValueError)."""
    defaults = OPTION_DEFAULTS.get(addon_id, {})
    out = dict(defaults)
    if isinstance(current, dict):
        for key, value in current.items():
            if key not in defaults:
                continue
            try:
                out[key] = _validate_option(key, value)
            except (ValueError, TypeError):
                pass
        if addon_id == "rtl_433" and "bands" not in current:
            out["bands"] = _bands_from_band(out["band"]) or ([] if out["custom_mhz"] else ["433"])
    for key, value in patch.items():
        if key not in defaults:
            continue
        if addon_id == "wmbusmeters" and key == "meters" and isinstance(value, (list, tuple)):
            # Preserve existing stored AES keys whenever the browser echoes back the masked placeholder.
            stored_keys = {m["id"].lower(): m["key"] for m in out.get("meters", []) if isinstance(m, dict) and m.get("id")}
            resolved = []
            for item in value:
                if isinstance(item, dict) and str(item.get("key", "")).strip() == METER_KEY_MASK:
                    mid = str(item.get("id", "")).strip().lower()
                    if mid in stored_keys:
                        item = {**item, "key": stored_keys[mid]}
                resolved.append(item)
            value = resolved
        out[key] = _validate_option(key, value)
    if addon_id == "rtl_433":
        if "band" in patch and "bands" not in patch:
            out["bands"] = _bands_from_band(out["band"])
            if out["band"] != "custom" and "custom_mhz" not in patch:
                out["custom_mhz"] = ""
        elif "bands" in patch or "custom_mhz" in patch:
            out["band"] = _band_from_bands(out["bands"], out["custom_mhz"])
    return out


def _install_hint(spec: AddonSpec) -> str:
    if spec.id in ham.IDS:
        if installer.can_install(spec.id):
            return tr("FalconSDR can compile its own decoder for SSTV, CW, RTTY and PSK here (needs cargo/rustc) - once for all four.")
        return tr("Put falconsdr-ham in {folder} or set its path below.").format(folder=ham.HAM_BIN_DIR)
    if spec.id == "tetra":
        if installer.can_install("tetra"):
            return tr("FalconSDR can compile the bundled Rust TETRA decoder locally (needs cargo/rustc), or put falconsdr-tetra in {folder}.").format(folder=BIN_DIR / "tetra")
        return tr("Put falconsdr-tetra in {folder} or set its path below.").format(folder=BIN_DIR / "tetra")
    if spec.id == "nr_mmse":
        if installer.can_install("nr_mmse"):
            return tr("FalconSDR can compile the bundled Rust MMSE-LSA noise reducer locally (needs cargo/rustc, zero external dependencies).").format()
        return tr("Put {name} in {folder} or set its path below.").format(name=nr_addon.lib_filename(), folder=nr_addon.NR_BIN_DIR)
    if spec.id == "rtl_433":
        if installer.can_install("rtl_433"):
            return tr("FalconSDR can download the ready build the author publishes for this system.")
        return tr("Install it from your distribution (for example: sudo apt install rtl-433), or put the program in {folder} or set its path below.").format(folder=BIN_DIR / "rtl_433")
    if spec.id == "wmbusmeters":
        if installer.can_install("wmbusmeters"):
            return tr("FalconSDR can build wmbusmeters for you from the author's source code (a couple of minutes). Once installed, your meters are also decoded automatically inside rtl_433.")
        return tr("wmbusmeters has no ready Windows build: install it in Linux or put the program in {folder} or set its path below.").format(folder=BIN_DIR / "wmbusmeters")
    if spec.id == "vdl2":
        if installer.can_install("vdl2"):
            return tr("FalconSDR can build dumpvdl2 for you from the author's source code (a few minutes).")
        return tr("dumpvdl2 has no ready Windows build: build it from its source (needs libacars) or use Linux, then put it in {folder} or set its path below.").format(folder=BIN_DIR / "vdl2")
    return ""


def summarize(event: dict) -> str:
    kind = event.get("kind")
    if kind == "aprs":
        where = f" {event['lat']:.4f}, {event['lon']:.4f}" if "lat" in event and "lon" in event else ""
        text = event.get("comment") or event.get("text") or ""
        return f"{event.get('source', '')} → {event.get('dest', '')}: {event.get('type', '')}{where} {text}".strip()
    if kind == "acars":
        head = " ".join(x for x in (event.get("registration"), event.get("flight"), f"[{event.get('label', '')}]") if x)
        return f"{head} {event.get('text', '')}".replace("\n", " ").strip()
    if kind == "text":
        return f"{event.get('mode', '')}: {event.get('text', '')}"
    if kind == "sstv":
        part = "" if event.get("complete") else f" ({event.get('rows', 0)}/{event.get('height', 0)})"
        return f"{event.get('mode', '')}{part}"
    if kind == "tetra":
        sub = event.get("subtype", "")
        if sub == "sync":
            return f"SYNC · MCC {event.get('mcc', 0)} / MNC {event.get('mnc', 0)} · CC {event.get('cc', 0)} · TS {event.get('ts', 1)}"
        if sub == "sysinfo":
            enc = "Encrypted" if event.get("encrypted") else "Clear"
            return f"SYSINFO · MCC {event.get('mcc', 0)} / MNC {event.get('mnc', 0)} · LA {event.get('la', 0)} · {enc}"
        if sub == "call":
            ev = event.get("event", "call")
            who = f"GSSI {event.get('gssi', 0)}" + (f" ← ISSI {event.get('issi')}" if event.get("issi") else "")
            return f"Call {ev} · {who} · TS {event.get('ts', 1)}"
        if sub == "encrypted":
            who = f"GSSI {event.get('gssi', 0)}" if event.get("gssi") else "Encrypted call"
            return f"Encrypted · {who} · TS {event.get('ts', 1)} (muted)"
        if sub == "sds":
            return f"SDS · {event.get('src', 0)} → {event.get('dst', 0)}: {event.get('text', '')}".strip()
        if sub == "lip":
            return f"LIP · {event.get('src', 0)}: {float(event.get('lat', 0.0)):.4f}, {float(event.get('lon', 0.0)):.4f}"
    return event.get("summary", "")


@dataclass
class Claim:
    addon_id: str
    modulation: Modulation
    make: Callable[[], object]


class AddonManager:
    def __init__(self, config: AppConfig, log: Callable[[str], None] = lambda _m: None,
                 on_stopped: Callable[[str], None] = lambda _id: None):
        self._config = config
        self._log = log
        self.on_failed: Callable[[str, str], None] = lambda _id, _why: None      # an external program died by itself (the Notifier)
        self.on_receiver: Callable[[str, str, str], None] = lambda _event, _text, _id: None      # its receiver was lost / is back
        self._on_stopped = on_stopped     # an external program ended (by itself or stopped): the Controller gives its receiver back
        home = lambda: (float(config.location.home_lat or 0), float(config.location.home_lon or 0))   # noqa: E731
        self.stats = StatsStore(CONFIG_DIR / "addons" / "stats", home)
        if self.stats.empty:
            self.stats.backfill(CONFIG_DIR / "addons")       # the days of messages already on disk
        self.hub = EventHub(CONFIG_DIR / "addons", config.addons.keep_days, stats=self.stats)
        self.gallery = ham.Gallery(CONFIG_DIR / "addons" / "sstv")
        self._decoders: list[ham.HamSlotDecoder] = []        # receiving right now (what Messages shows live)
        self._lock = threading.Lock()
        self._stats: dict[str, dict[str, int]] = defaultdict(lambda: {"slots": 0, "events": 0})
        # Several external programs may run at once, each on its own receiver: id -> {"runner", "since", "cancelled"}.
        self._runs: dict[str, dict] = {}
        self.last_error = ""
        self.schedule_failed: set[str] = set()      # add-ons the schedule tried and could not start (Controller keeps it)
        self._sync_nr_runtime()

    def _sync_nr_runtime(self) -> None:
        cfg = self._config.addons
        opts = clean_options("nr_mmse", cfg.options.get("nr_mmse", {}), {})
        nr_addon.sync_runtime(
            enabled="nr_mmse" in cfg.enabled,
            custom_path=str(cfg.paths.get("nr_mmse", "")),
            options=opts,
        )

    @property
    def running_external(self) -> str:
        """The first running external program ('' = none): what the single-add-on parts of the UI show."""
        with self._lock:
            return next(iter(self._runs), "")

    @property
    def running_ids(self) -> list[str]:
        with self._lock:
            return list(self._runs)

    @property
    def started_at(self) -> float:
        with self._lock:
            return next((r["since"] for r in self._runs.values()), 0.0)

    def live_tuning(self, addon_id: str = "") -> dict | None:
        """Live frequency info for a running external add-on (for the Listen page readout)."""
        with self._lock:
            aid = addon_id or next(iter(self._runs), "")
            run = self._runs.get(aid) if aid else None
            runner = run["runner"] if run else None
            since = run["since"] if run else 0.0
        if not aid or run is None:
            return None
        if runner is not None and hasattr(runner, "live_tuning"):
            info = runner.live_tuning()
            return {"addon": aid, **info}
        cfg = self._config.addons
        if aid == "rtl_433":
            freqs_hz = list(run.get("freqs_hz") or ())
            hop_s = max(1, int(run.get("hop_s") or 1))
            if not freqs_hz:
                opts = clean_options("rtl_433", cfg.options.get("rtl_433", {}), {})
                freqs_hz = [int(round(f * 1_000_000)) for f in self._rtl433_freqs(opts)]
                hop_s = max(1, int(opts["hop_s"]))
            active = freqs_hz[:1]
            idx = 0
            if len(freqs_hz) > 1:
                # Prefer the exact frequency rtl_433 itself logged ("Tuned to 433.920MHz."), else estimate from hop_s.
                tuned = None
                if runner is not None:
                    for line in reversed(runner.stderr_lines()):
                        m = re.search(r"Tuned to\s+([0-9.]+)\s*(MHz|kHz|Hz)", line, re.I)
                        if m:
                            val = float(m.group(1))
                            unit = m.group(2).lower()
                            tuned = int(round(val * (1_000_000 if unit == "mhz" else 1_000 if unit == "khz" else 1)))
                            break
                if tuned is not None:
                    idx = min(range(len(freqs_hz)), key=lambda i: abs(freqs_hz[i] - tuned))
                else:
                    idx = int(max(0.0, time.time() - since) // hop_s) % len(freqs_hz)
                active = [freqs_hz[idx]]
            rem = max(0, int(round(hop_s - (max(0.0, time.time() - since) % hop_s)))) if len(freqs_hz) > 1 else 0
            return {"addon": aid, "active_freqs_hz": active, "all_freqs_hz": freqs_hz,
                    "center_hz": active[0] if active else 0, "window_index": idx, "window_count": len(freqs_hz),
                    "hop_s": hop_s, "next_hop_in_s": rem}
        if aid == "wmbusmeters":
            return {"addon": aid, "active_freqs_hz": [868_950_000], "all_freqs_hz": [868_950_000],
                    "center_hz": 868_950_000, "window_index": 0, "window_count": 1, "hop_s": 0, "next_hop_in_s": 0}
        if aid == "vdl2":
            freqs_hz = [int(f) for f in cfg.vdl2_frequencies_hz]
            return {"addon": aid, "active_freqs_hz": freqs_hz, "all_freqs_hz": freqs_hz,
                    "center_hz": (min(freqs_hz) + max(freqs_hz)) // 2 if freqs_hz else 0,
                    "window_index": 0, "window_count": 1 if freqs_hz else 0, "hop_s": 0}
        return None

    def can_run(self, addon_id: str) -> bool:
        """Could the schedule start this add-on? (An installed external program that did not just fail.)"""
        spec = SPECS.get(addon_id)
        return bool(spec and spec.kind == "external" and self.program(addon_id) and addon_id not in self.schedule_failed)

    def can_decode(self, addon_id: str) -> bool:
        """Could the schedule activate this built-in decoder? (Installed if it uses an external binary.)"""
        spec = SPECS.get(addon_id)
        return bool(spec and spec.kind == "builtin" and (not spec.exe or self.program(addon_id) is not None))

    def decoder_bands(self, addon_id: str) -> list[VfoRangeConfig]:
        """Single-frequency scan entries for a scheduled built-in decoder's configured channels."""
        spec = SPECS.get(addon_id)
        if spec is None or spec.kind != "builtin" or not spec.frequencies:
            return []
        out: list[VfoRangeConfig] = []
        for raw_f in getattr(self._config.addons, spec.frequencies):
            freq = int(raw_f)
            if freq <= 0:
                continue
            mod = self._ham_demod(addon_id, freq) if addon_id in ham.IDS else (spec.modulation or Modulation.NFM)
            step = 25000 if addon_id == "tetra" else (12500 if mod in (Modulation.NFM, Modulation.AM) else 3000)
            out.append(VfoRangeConfig(id=f"addon:{addon_id}:{freq}", start_hz=freq, stop_hz=freq,
                                      step_hz=step, modulation=mod, label=spec.name, enabled=True))
        return out

    # -- state ----------------------------------------------------------------------------------
    def enabled(self, addon_id: str) -> bool:
        return addon_id in self._config.addons.enabled

    @property
    def listen_to_data(self) -> bool:
        return bool(self._config.addons.listen_to_data)

    def program(self, addon_id: str) -> str | None:
        spec = SPECS[addon_id]
        if addon_id in ham.IDS:
            exe = ham.ham_executable(str(self._config.addons.paths.get(addon_id, "")))
            return str(exe) if exe is not None else None
        if addon_id == "tetra":
            exe = tetra_addon.tetra_executable(str(self._config.addons.paths.get("tetra", "")))
            return str(exe) if exe is not None else None
        if addon_id == "nr_mmse":
            lib = nr_addon.nr_library(str(self._config.addons.paths.get("nr_mmse", "")))
            return str(lib) if lib is not None else None
        return find_program(spec.exe, str(self._config.addons.paths.get(addon_id, "")), addon_id) if spec.exe else None

    def status(self) -> list[dict]:
        cfg = self._config.addons
        out = []
        for spec in CATALOG:
            program = self.program(spec.id) if spec.exe else None
            installed = (program is not None) if spec.exe else (spec.kind == "builtin")
            entry = {
                "id": spec.id, "name": spec.name, "kind": spec.kind, "summary": tr(spec.summary), "license": tr(spec.license),
                "homepage": spec.homepage, "enabled": self.enabled(spec.id), "experimental": spec.experimental,
                "installed": installed, "program": program or "",
                "running": spec.id in self.running_ids, "waiting": self.waiting(spec.id),
                "frequencies": list(getattr(cfg, spec.frequencies)) if spec.frequencies else [],
                "receiver": self.receiver(spec.id, 0 if spec.kind == "external" else -1),
                "options": mask_options(spec.id, clean_options(spec.id, cfg.options.get(spec.id, {}), {})) if spec.id in OPTION_DEFAULTS else {},
                "path": str(cfg.paths.get(spec.id, "")), "extra_args": str(cfg.extra_args.get(spec.id, "")),
                "install_hint": _install_hint(spec) if spec.exe and program is None else "",
                "managed": bool(program) and Path(program).is_relative_to(BIN_DIR),
                "can_install": installer.can_install(spec.id), "install": installer.state(spec.id) if installer.can_install(spec.id) else None,
                "stats": dict(self._stats[spec.id]),
                "error": self.last_error if self.last_error.startswith(spec.id + ":") else "",
            }
            if spec.id in ham.IDS:
                entry["demods"] = [self._ham_demod(spec.id, f).value for f in entry["frequencies"]]      # as "frequencies"
            if spec.id == "tetra":
                from . import tetra_codec
                entry["codec_path"] = str(cfg.paths.get("tetra_codec", ""))
                entry["codec_installed"] = tetra_codec.codec_executable() is not None
                entry["codec_install"] = tetra_codec.install_state() if tetra_codec.can_install() else None
            out.append(entry)
        return out

    def configure(self, addon_id: str, patch: dict) -> None:
        spec = SPECS.get(addon_id)
        if spec is None:
            raise ValueError("No such add-on")
        cfg = self._config.addons
        if "enabled" in patch:
            enabled = [x for x in cfg.enabled if x != addon_id]
            if patch["enabled"]:
                enabled.append(addon_id)
            cfg.enabled = enabled
        if "frequencies" in patch and spec.frequencies:
            freqs = sorted({int(f) for f in patch["frequencies"] if 1_000_000 <= int(f) <= 6_000_000_000})
            setattr(cfg, spec.frequencies, freqs)
        if "options" in patch and spec.id in OPTION_DEFAULTS:
            cfg.options = {**cfg.options, addon_id: clean_options(addon_id, cfg.options.get(addon_id, {}), patch["options"])}
        if "receiver" in patch:
            cfg.receivers = {**cfg.receivers, addon_id: int(patch["receiver"])}
        if "path" in patch:
            cfg.paths = {**cfg.paths, addon_id: str(patch["path"]).strip()}
        if "codec_path" in patch and addon_id == "tetra":
            cfg.paths = {**cfg.paths, "tetra_codec": str(patch["codec_path"]).strip()}
        if "extra_args" in patch:
            raw_extra = str(patch["extra_args"]).strip()
            shlex.split(raw_extra, posix=os.name != "nt")  # reject unclosed quotes before saving
            cfg.extra_args = {**cfg.extra_args, addon_id: raw_extra}
        if "listen_to_data" in patch:
            cfg.listen_to_data = bool(patch["listen_to_data"])
        if addon_id == "nr_mmse":
            self._sync_nr_runtime()
        self._config.save()

    # -- built-in decoders on scanner slots --------------------------------------------------------
    def receiver(self, addon_id: str, default: int = -1) -> int:
        """The receiver chosen for an add-on (index; -1 = any)."""
        value = self._config.addons.receivers.get(addon_id, default)
        return value if isinstance(value, int) else default

    def note_slot(self, addon_id: str) -> None:
        self._stats[addon_id]["slots"] += 1

    def _ham_demod(self, addon_id: str, freq_hz: int) -> Modulation:
        options = clean_options(addon_id, self._config.addons.options.get(addon_id, {}), {})
        return ham.demodulation(addon_id, freq_hz, options["demod"])

    def _claim_ham(self, freq_hz: int, receiver: int, extra_enabled: Iterable[str] = ()) -> Claim | None:
        """The nearest channel of the amateur decoders. On SSB the frequency decides where the tones land, so there only
        the very channel counts; on FM the scanner's grid may be a little off, as for ACARS and APRS."""
        cfg, extra, best = self._config.addons, set(extra_enabled), None
        for addon_id in ham.IDS:
            scheduled = addon_id in extra
            if not scheduled and (addon_id not in cfg.enabled or self.receiver(addon_id) not in (-1, receiver)):
                continue
            for f in getattr(cfg, SPECS[addon_id].frequencies):
                modulation = self._ham_demod(addon_id, int(f))
                away = abs(freq_hz - int(f))
                if away <= (CLAIM_TOLERANCE_HZ if modulation == Modulation.NFM else 100) and (best is None or away < best[0]):
                    best = (away, addon_id, modulation)
        exe = self.program(best[1]) if best else None
        if exe is None:
            return None
        _, addon_id, modulation = best

        def make() -> ham.HamSlotDecoder:
            options = clean_options(addon_id, cfg.options.get(addon_id, {}), {})
            decoder = ham.HamSlotDecoder(addon_id, freq_hz, Path(exe), ham.arguments(addon_id, options, modulation),
                                         lambda event: self.publish_decoded(addon_id, freq_hz, [event]), self.gallery, self._decoder_ended)
            with self._lock:
                self._decoders.append(decoder)
            if decoder.ended:            # it ended before it was listed
                self._decoder_ended(decoder)
            return decoder
        self._stats[addon_id]["slots"] += 1
        return Claim(addon_id, modulation, make)

    def _decoder_ended(self, decoder: ham.HamSlotDecoder) -> None:
        with self._lock:
            self._decoders = [d for d in self._decoders if d is not decoder]

    def live_decoders(self) -> list[dict]:
        with self._lock:
            decoders = list(self._decoders)
        return [d.live() for d in decoders]

    def live_picture(self, freq_hz: int) -> bytes | None:
        with self._lock:
            decoder = next((d for d in self._decoders if d.addon_id == "sstv" and d.freq_hz == freq_hz), None)
        return decoder.live_png() if decoder else None

    def claim(self, freq_hz: int, receiver: int = 0, extra_enabled: Iterable[str] = ()) -> Claim | None:
        cfg, extra = self._config.addons, set(extra_enabled)
        for spec in CATALOG:
            if spec.kind != "builtin" or spec.id in ham.IDS:
                continue
            scheduled = spec.id in extra
            if not scheduled and (spec.id not in cfg.enabled or self.receiver(spec.id) not in (-1, receiver)):
                continue          # off globally and not scheduled on this receiver
            if spec.id == "tetra" and self.program("tetra") is None:
                continue
            if any(abs(freq_hz - int(f)) <= CLAIM_TOLERANCE_HZ for f in getattr(cfg, spec.frequencies)):
                make = (lambda: None) if spec.id == "tetra" else (AcarsDecoder if spec.id == "acars" else AprsDecoder)
                self._stats[spec.id]["slots"] += 1
                return Claim(spec.id, spec.modulation, make)
        return self._claim_ham(freq_hz, receiver, extra)

    def publish_decoded(self, addon_id: str, freq_hz: int, events: list[dict]) -> None:
        for event in events:
            event = {**event, "freq_hz": freq_hz}
            self.hub.publish(addon_id, event, summarize(event))
            self._stats[addon_id]["events"] += 1

    # -- an external program holding the dongle -----------------------------------------------------
    def _device_args(self, addon_id: str, device: dict) -> list[str]:
        driver = str(device.get("driver", "auto"))
        if driver == "simulated":
            raise RuntimeError(tr("{name} needs a real SDR receiver.").format(name=SPECS[addon_id].name))
        if driver not in ("auto", "rtlsdr", "rtlsdr_native"):
            raise RuntimeError(tr("{name} works with RTL-SDR receivers only.").format(name=SPECS[addon_id].name))
        args = {k.strip(): v.strip() for k, v in (kv.split("=", 1) for kv in str(device.get("device_args", "")).split(",") if "=" in kv)}
        ident = args.get("serial") or args.get("index") or ""
        if addon_id == "vdl2":
            return ["--rtlsdr", ident or "0"]
        return ["-d", (":" + ident) if args.get("serial") else ident] if ident else []

    def _rtl433_freqs(self, opts: dict) -> list[float]:
        freqs: list[float] = []
        for b in opts["bands"]:
            for f in RTL433_BANDS.get(b, ()):
                if f not in freqs:
                    freqs.append(f)
        for v in opts["custom_mhz"].split():
            f = float(v)
            if f not in freqs:
                freqs.append(f)
        return freqs or list(RTL433_BANDS["433"])

    def _rtl433_decoders(self, program: str, opts: dict) -> list[str]:
        if not opts["extra_decoders"]:   # -R means "only these", so the default set is named too (from the program itself)
            return []
        known = list_rtl433_protocols(program)
        if not known:
            return []
        ids = sorted({p["id"] for p in known if p["default"]} | set(opts["extra_decoders"]))
        return [x for n in ids for x in ("-R", str(n))]

    @staticmethod
    def _rtl433_autolevel(extra: list[str]) -> list[str]:
        # Auto-adjust the pulse detector floor to the real noise floor (-Y autolevel needs -Y magest so it doesn't stall);
        # skipped if the user passed any -Y flag (either "-Y classic" or "-Yclassic") in extra_args.
        return [] if any(a.startswith("-Y") for a in extra) else ["-Y", "autolevel", "-Y", "magest"]

    def _argv(self, addon_id: str, program: str, device: dict):
        cfg = self._config.addons
        opts = clean_options(addon_id, cfg.options.get(addon_id, {}), {})
        extra = shlex.split(str(cfg.extra_args.get(addon_id, "")), posix=os.name != "nt")      # posix mode would eat the backslashes of a Windows path
        gain = [] if opts["gain"] == "" else [("--gain" if addon_id == "vdl2" else "-g"), f"{float(opts['gain']):g}"]
        ppm = [] if not opts["ppm"] else [("--correction" if addon_id == "vdl2" else "-p"), str(int(opts["ppm"]))]
        if addon_id == "vdl2":
            return [program, "--output", "decoded:json:file:path=-", *self._device_args(addon_id, device), *gain, *ppm, *extra,
                    *[str(int(f)) for f in cfg.vdl2_frequencies_hz]], parse_vdl2
        if addon_id == "wmbusmeters":
            meters = opts["meters"]
            if not meters:
                raise RuntimeError(tr("Add at least one meter ID in wM-Bus meters settings first."))
            rtl433 = self.program("rtl_433")
            if rtl433 is None:
                raise RuntimeError(tr("wM-Bus meters needs rtl_433 installed to read from the RTL-SDR receiver."))
            inner = shlex.join([rtl433, "-F", "csv", "-f", "868.95M", "-s", "1200k", "-R", "104",
                                *self._device_args("rtl_433", device), *gain, *ppm, "-Y", "autolevel", "-Y", "magest"])
            meter_args = [arg for m in meters for arg in (m["name"], m["driver"], m["id"], m["key"] or "NOKEY")]
            return ([program, "--format=json", "--silent", "--nodeviceexit", f"rtl433:CMD({inner})", *extra, *meter_args],
                    parse_wmbusmeters)
        freqs = self._rtl433_freqs(opts)
        band = [x for f in freqs for x in ("-f", f"{f:g}M")] + (["-H", str(int(opts["hop_s"]))] if len(freqs) > 1 else [])
        units = [] if opts["units"] == "native" else ["-C", opts["units"]]
        needs_wide = "wmbus" in opts["bands"] or any(abs(f - 868.95) < 0.05 for f in freqs)
        rate = opts["sample_rate"] or ("1200k" if needs_wide else "")        # wireless M-Bus needs a wide capture
        sample = ["-s", rate] if rate else []
        decoders = self._rtl433_decoders(program, opts)
        allow = bool(opts["remotes"])
        autolevel = self._rtl433_autolevel(extra)
        # "-F log" as well: without it rtl_433 says nothing about why it failed
        return ([program, "-F", "json", "-F", "log", *self._device_args(addon_id, device), *band, *sample, *gain, *ppm, *units, *autolevel, *decoders, *extra],
                self._rtl433_parser(allow))

    def _rtl433_parser(self, allow: bool):
        cfg = self._config.addons
        wmbus_prog = self.program("wmbusmeters")
        cache: list = [None, None]  # [raw_options_obj, cleaned_meters] - avoids re-running regex validation on every packet

        def _parse(line: str):
            meters = None
            if wmbus_prog:
                raw = cfg.options.get("wmbusmeters")
                if raw is not cache[0]:
                    cache[0] = raw
                    cache[1] = clean_options("wmbusmeters", raw or {}, {})["meters"]
                meters = cache[1]
            return parse_rtl_433(line, allow, wmbus_program=wmbus_prog, wmbus_meters=meters)

        return _parse

    def _runner_spec(self, addon_id: str, program: str, device: dict):
        """Return (argv_or_factory, parse).

        Local RTL-SDR receivers run rtl_433/wmbusmeters/dumpvdl2 directly (except multi-channel rtl_433
        which shares one capture window via Rtl433MuxRunner). Every other receiver (HackRF, Airspy,
        SDRplay, BladeRF, HydraSDR, PlutoSDR, rtl_tcp, SpyServer, SoapySDR) streams IQ from FalconSDR's
        own backend over stdin so all external add-ons work on any supported SDR with zero extra drivers.
        """
        cfg = self._config.addons
        driver = str(device.get("driver", "auto"))
        if driver == "simulated":
            return self._argv(addon_id, program, device)
        local_rtl = driver in _LOCAL_RTLSDR_DRIVERS
        if addon_id == "rtl_433":
            opts = clean_options("rtl_433", cfg.options.get("rtl_433", {}), {})
            freqs = self._rtl433_freqs(opts)
            if should_use_mux(freqs) or not local_rtl:
                extra = shlex.split(str(cfg.extra_args.get("rtl_433", "")), posix=os.name != "nt")
                units = [] if opts["units"] == "native" else ["-C", opts["units"]]
                decoders = self._rtl433_decoders(program, opts)
                allow = bool(opts["remotes"])
                autolevel = self._rtl433_autolevel(extra)
                child_flags = [*units, *autolevel, *decoders, *extra]
                factory = lambda on_line, on_exit: Rtl433MuxRunner(  # noqa: E731
                    program, device, freqs, hop_s=int(opts["hop_s"]), gain=opts["gain"],
                    ppm=int(opts["ppm"]), explicit_rate=opts["sample_rate"],
                    child_flags=child_flags, on_line=on_line, on_exit=on_exit,
                )
                return factory, self._rtl433_parser(allow)
        elif addon_id == "wmbusmeters" and not local_rtl:
            opts = clean_options("wmbusmeters", cfg.options.get("wmbusmeters", {}), {})
            meters = opts["meters"]
            if not meters:
                raise RuntimeError(tr("Add at least one meter ID in wM-Bus meters settings first."))
            rtl433 = self.program("rtl_433")
            if rtl433 is None:
                raise RuntimeError(tr("wM-Bus meters needs rtl_433 installed to read from the RTL-SDR receiver."))
            extra = shlex.split(str(cfg.extra_args.get("rtl_433", "")), posix=os.name != "nt")
            child_flags = ["-R", "104", *self._rtl433_autolevel(extra)]
            factory = lambda on_line, on_exit: Rtl433MuxRunner(  # noqa: E731
                rtl433, device, [868.95], hop_s=30, gain=opts["gain"],
                ppm=int(opts["ppm"]), explicit_rate="1200k",
                child_flags=child_flags, on_line=on_line, on_exit=on_exit,
            )
            base_parse = self._rtl433_parser(False)
            def _only_wmbus(line: str):
                res = base_parse(line)
                return res if (res is not None and res[0].get("decoder") == "wmbusmeters") else None
            return factory, _only_wmbus
        elif addon_id == "vdl2" and not local_rtl:
            opts = clean_options("vdl2", cfg.options.get("vdl2", {}), {})
            extra = shlex.split(str(cfg.extra_args.get("vdl2", "")), posix=os.name != "nt")
            freqs_hz = [int(f) for f in cfg.vdl2_frequencies_hz]
            factory = lambda on_line, on_exit: Vdl2PipeRunner(  # noqa: E731
                program, device, freqs_hz, gain=opts["gain"], ppm=int(opts["ppm"]),
                extra_args=extra, on_line=on_line, on_exit=on_exit,
            )
            return factory, parse_vdl2
        return self._argv(addon_id, program, device)

    def start_external(self, addon_id: str, device: dict) -> None:
        spec = SPECS.get(addon_id)
        if spec is None or spec.kind != "external":
            raise ValueError("No such add-on")
        program = self.program(addon_id)
        if program is None:
            raise RuntimeError(tr("{name} is not installed.").format(name=spec.name))
        argv, parse = self._runner_spec(addon_id, program, device)
        run_meta: dict = {}
        if addon_id == "rtl_433" and not callable(argv):
            opts = clean_options("rtl_433", self._config.addons.options.get("rtl_433", {}), {})
            run_meta = {"freqs_hz": [int(round(f * 1_000_000)) for f in self._rtl433_freqs(opts)], "hop_s": max(1, int(opts["hop_s"]))}
        with self._lock:
            if addon_id in self._runs:
                raise RuntimeError(tr("{name} is already running.").format(name=spec.name))
            self.last_error = ""
            self._runs[addon_id] = {"runner": None, "since": time.time(), "cancelled": False, "timer": None, "device": device, **run_meta}
        # The dongle that the scanner just closed is not free for a moment (usb_claim_interface -6): the same
        # cooldown the backends keep between a close and the next open.
        SoapyBackend._wait_for_reopen_cooldown()
        try:
            launched = self._launch(addon_id, argv, parse, tries=3)
        except OSError as exc:      # the program could not even be started
            with self._lock:
                self._runs.pop(addon_id, None)
            raise RuntimeError(f"{spec.name}: {exc}") from exc
        if launched:
            self._log(tr("{name} started - the scanner is paused while it runs.").format(name=spec.name))

    def _launch(self, addon_id: str, argv: list[str], parse, tries: int) -> bool:
        spec = SPECS[addon_id]
        started = time.monotonic()

        def on_line(line: str, freq_hz: int = 0) -> None:
            parsed = parse(line)
            if parsed is not None:
                event, summary = parsed
                if "freq_hz" not in event:
                    if freq_hz:
                        event = {**event, "freq_hz": int(freq_hz)}
                    else:
                        lt = self.live_tuning(addon_id)
                        if lt and len(lt.get("active_freqs_hz") or ()) == 1:
                            event = {**event, "freq_hz": int(lt["active_freqs_hz"][0])}
                self.hub.publish(addon_id, event, summary)
                self._stats[addon_id]["events"] += 1

        def on_exit(code: int) -> None:
            SoapyBackend._record_close_time()       # the next open (the scanner's) keeps the cooldown too
            with self._lock:
                run = self._runs.get(addon_id)
                runner = run["runner"] if run else None
                cancelled = run is None or run["cancelled"]
            tail = runner.stderr_lines() if runner else []
            busy = (bool(code) and tries > 0 and not cancelled and time.monotonic() - started < 10
                    and any(re.search(r"claim|busy|-6\b", line, re.I) for line in tail))
            if busy:    # the receiver was not yet free: wait and try again, quietly
                self._log(tr("The receiver was still busy - trying again."))
                retry_timer = threading.Timer(_BUSY_RETRY_S, lambda: self._retry(addon_id, argv, parse, tries - 1))
                retry_timer.daemon = True
                with self._lock:
                    cur = self._runs.get(addon_id)
                    if cur is not None and not cur["cancelled"]:
                        cur["timer"] = retry_timer
                        retry_timer.start()
                        return
            if not cancelled and self._wait_for_receiver(addon_id, argv, parse, code, time.monotonic() - started):
                return
            log_msg = ""
            with self._lock:
                self._runs.pop(addon_id, None)
                if code:
                    shown = " ".join(tail[-3:])
                    self.last_error = f"{addon_id}: exit {code} {shown}".strip()
                    log_msg = tr("{name} stopped by itself (exit {code}) {tail}").format(name=spec.name, code=code, tail=shown)
            if log_msg:
                # Never call self._log (Controller._lock) while holding self._lock (AB-BA deadlock with Controller.live()).
                self._log(log_msg)
            if code and not cancelled:
                self.schedule_failed.add(addon_id)      # the schedule must not restart it every 5 s (cleared when its range is over)
                self.on_failed(addon_id, f"{spec.name} stopped by itself (exit {code})")
            self._on_stopped(addon_id)

        runner = argv(on_line, on_exit) if callable(argv) else ExternalRunner(argv, on_line, on_exit)
        with self._lock:
            run = self._runs.get(addon_id)
            if run is None or run["cancelled"]:
                return False
            run["runner"] = runner
            waiting = run.get("waiting")
        runner.start()
        if waiting:
            confirm = threading.Timer(_ESTABLISHED_S, self._receiver_is_back, [addon_id, runner])
            confirm.daemon = True
            confirm.start()
        return True

    # -- the receiver was unplugged while a program had it ------------------------------------------
    @staticmethod
    def _receiver_present(device: dict) -> bool | None:
        """Is the program's receiver plugged in? None = cannot tell (not an RTL-SDR on this computer)."""
        if str(device.get("driver", "auto")) not in _LOCAL_RTLSDR_DRIVERS or not HAVE_RTLSDR_NATIVE:
            return None
        found = RtlSdrBackend.enumerate_devices()
        args = dict(kv.split("=", 1) for kv in str(device.get("device_args") or "").split(",") if "=" in kv)
        if args.get("serial"):
            if any(d.get("serial") == args["serial"] for d in found):
                return True
            return None if any("serial" not in d for d in found) else False      # one whose serial cannot be read may be it
        return len(found) > (int(args["index"]) if args.get("index", "").isdigit() else 0)

    def _wait_for_receiver(self, addon_id: str, argv, parse, code: int, lasted: float) -> bool:
        """The program ended by itself. When it had been working its receiver was lost: the add-on keeps the receiver and
        goes on when it is back, like the scanner does. False = really over (never worked, finished, keeps failing)."""
        with self._lock:
            run = self._runs.get(addon_id)
            if run is None or run["cancelled"]:
                return False
            waiting = bool(run.get("waiting"))
        if not waiting and lasted < _ESTABLISHED_S:
            return False
        present = self._receiver_present(run.get("device") or {})
        # rtl_433 ends with an error then, wmbusmeters and dumpvdl2 with 0 - which is also how one told to stop after a while ends.
        if not code and not waiting and present is not False and addon_id != "wmbusmeters":
            return False
        with self._lock:
            if run["cancelled"]:
                return False
            if lasted >= _RESTARTS_FORGOTTEN_S:
                run["restarts"] = 0
            if present or not waiting:
                run["restarts"] = run.get("restarts", 0) + 1
                if run["restarts"] > _MAX_RESTARTS:
                    return False
            run["waiting"] = True
            self._look_again(addon_id, run, argv, parse)
        if not waiting:
            text = tr("{name} lost the receiver - it goes on when the receiver is back.").format(name=SPECS[addon_id].name)
            self._log(text)
            self.on_receiver("receiver_lost", text, addon_id)
        return True

    def _look_again(self, addon_id: str, run: dict, argv, parse) -> None:
        """Arms the next look for the receiver (call with the lock held)."""
        run["timer"] = threading.Timer(_LOST_RETRY_S, self._look_for_receiver, [addon_id, run, argv, parse])
        run["timer"].daemon = True
        run["timer"].start()

    def _look_for_receiver(self, addon_id: str, run: dict, argv, parse) -> None:
        present = self._receiver_present(run.get("device") or {})
        with self._lock:
            if self._runs.get(addon_id) is not run or run["cancelled"]:
                return
            if present is False:
                self._look_again(addon_id, run, argv, parse)
                return
        self._retry(addon_id, argv, parse, 0)

    def _receiver_is_back(self, addon_id: str, runner) -> None:
        with self._lock:
            run = self._runs.get(addon_id)
            if run is None or run["cancelled"] or run["runner"] is not runner or not runner.alive:
                return
            run["waiting"] = False
        text = tr("{name} has its receiver again.").format(name=SPECS[addon_id].name)
        self._log(text)
        self.on_receiver("receiver_back", text, addon_id)

    def waiting(self, addon_id: str) -> bool:
        """Running, but its receiver is gone."""
        with self._lock:
            return bool(self._runs.get(addon_id, {}).get("waiting"))

    def _retry(self, addon_id: str, argv: list[str], parse, tries: int) -> None:
        with self._lock:
            run = self._runs.get(addon_id)
            if run is None or run["cancelled"]:
                return
            run["timer"] = None
        try:
            self._launch(addon_id, argv, parse, tries)
        except OSError as exc:
            spec = SPECS[addon_id]
            with self._lock:
                self._runs.pop(addon_id, None)
                self.last_error = f"{addon_id}: {exc}"
            self._log(f"{spec.name}: {exc}")
            self.schedule_failed.add(addon_id)
            self.on_failed(addon_id, f"{spec.name}: {exc}")
            self._on_stopped(addon_id)

    def stop_external(self, addon_id: str = "") -> None:
        """Stops one external program, or all of them."""
        with self._lock:
            ids = [addon_id] if addon_id else list(self._runs)
            runners = []
            for i in ids:
                run = self._runs.get(i)
                if run:
                    run["cancelled"] = True
                    if run.get("timer") is not None:
                        run["timer"].cancel()
                        run["timer"] = None
                    runners.append((i, run["runner"]))
        for i, runner in runners:
            if runner is not None:
                runner.stop()
            with self._lock:
                run = self._runs.get(i)
                if run and not (run["runner"] is not None and run["runner"].alive):
                    self._runs.pop(i, None)
        SoapyBackend._record_close_time()
