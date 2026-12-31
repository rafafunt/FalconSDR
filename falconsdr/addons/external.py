"""External decoder programs (rtl_433, dumpvdl2): FalconSDR starts them, hands them the dongle (it stops
scanning first) and reads their JSON lines. Nothing of theirs is bundled or linked - they are separate
programs the user installs, so their licences stay theirs (AGENTS.md gotcha 58)."""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from collections import deque
from pathlib import Path
from typing import Callable

from ..audio_transcode import NO_WINDOW, system_env
from ..config import CONFIG_DIR

BIN_DIR = CONFIG_DIR / "addons" / "bin"


def tool_path() -> str:
    """PATH for finding and running tools. A macOS app started from the Finder gets only /usr/bin:/bin, without Homebrew."""
    path = os.environ.get("PATH", "")
    if sys.platform == "darwin":
        path = os.pathsep.join(filter(None, [path, "/opt/homebrew/bin", "/usr/local/bin"]))
    return path


def tool_env() -> dict | None:
    """Environment for external add-on tools: strips PyInstaller's LD/DYLD overrides and keeps Homebrew on macOS PATH."""
    env = system_env()
    if sys.platform == "darwin":
        env = dict(env if env is not None else os.environ)
        env["PATH"] = tool_path()
    return env


def which(name: str) -> str | None:
    return shutil.which(name, path=tool_path())


def find_program(names: tuple[str, ...], override: str = "", addon_id: str = "") -> str | None:
    """The user's explicit path, else the copy FalconSDR installed (or the user put in its folder), else the program on PATH."""
    if override:
        return override if Path(override).is_file() else None
    for name in names:
        for candidate in (BIN_DIR / addon_id / name, BIN_DIR / addon_id / "prefix" / "bin" / name):
            if candidate.is_file():
                return str(candidate)
    for name in names:
        found = which(name)
        if found:
            return found
    return None


class ExternalRunner:
    """One running program; ``on_line`` gets every line of its stdout, ``on_exit`` the exit code."""

    def __init__(self, argv: list[str], on_line: Callable[[str], None], on_exit: Callable[[int], None]):
        self.argv = argv
        self._on_line = on_line
        self._on_exit = on_exit
        self._proc: subprocess.Popen | None = None
        self._stderr_lock = threading.Lock()
        self.stderr_tail: deque[str] = deque(maxlen=40)
        self._stderr_thread: threading.Thread | None = None
        self._stopping = False

    def stderr_lines(self) -> list[str]:
        with self._stderr_lock:
            return list(self.stderr_tail)

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self) -> None:
        kwargs = {"creationflags": NO_WINDOW} if sys.platform == "win32" else {"start_new_session": True}
        self._proc = subprocess.Popen(
            self.argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
            env=tool_env(), text=True, encoding="utf-8", errors="replace", bufsize=1, **kwargs)
        self._stderr_thread = threading.Thread(target=self._read_stderr, name="addon-stderr", daemon=True)
        self._stderr_thread.start()
        threading.Thread(target=self._read_stdout, name="addon-stdout", daemon=True).start()

    def _read_stdout(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if line:
                try:
                    self._on_line(line)
                except Exception:   # noqa: BLE001 - a bad line must not end the reader
                    pass
        code = proc.wait()
        proc.stdout.close()
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=2.0)  # let stderr drain before on_exit inspects stderr_tail
        self._on_exit(0 if self._stopping else code)

    def _read_stderr(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stderr is not None
        for line in proc.stderr:
            with self._stderr_lock:
                self.stderr_tail.append(line.rstrip())
        proc.stderr.close()

    def stop(self, timeout: float = 5.0) -> None:
        self._stopping = True
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        if os.name != "nt":
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                proc.terminate()
        else:
            proc.terminate()
        try:
            proc.wait(timeout)
        except subprocess.TimeoutExpired:
            if os.name != "nt":
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
            else:
                proc.kill()
            try:
                proc.wait(2.0)
            except subprocess.TimeoutExpired:
                pass


# -- what the programs print -------------------------------------------------------------------------

_PROTOCOLS: dict[tuple, list[dict]] = {}       # keyed by the program file too: a newer rtl_433 numbers its decoders differently
_WMBUS_DRIVERS: dict[tuple, list[dict]] = {}


def list_wmbus_drivers(program: str) -> list[dict]:
    """Drivers compiled into the installed wmbusmeters: [{"name", "type"}]. Asked via ``--listdrivers`` (never touches SDR)."""
    try:
        key = (program, os.stat(program).st_mtime_ns)
    except OSError:
        key = (program, 0)
    if key in _WMBUS_DRIVERS:
        return _WMBUS_DRIVERS[key]
    kwargs = {"creationflags": NO_WINDOW} if sys.platform == "win32" else {}
    try:
        out = subprocess.run([program, "--listdrivers"], capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=10, env=tool_env(), stdin=subprocess.DEVNULL, **kwargs)
        text = out.stdout + "\n" + out.stderr
    except (OSError, subprocess.SubprocessError):
        return []
    found: list[dict] = []
    seen: set[str] = set()
    for line in text.splitlines():
        m = re.match(r"^\s*([A-Za-z0-9_-]{2,32})\s+([A-Za-z0-9_]+)\s+\(", line)
        if m and m.group(1) != "unknown" and m.group(1) not in seen:
            seen.add(m.group(1))
            found.append({"name": m.group(1), "type": m.group(2)})
    if found:
        _WMBUS_DRIVERS[key] = found
    return found


def list_rtl433_protocols(program: str) -> list[dict]:
    """The decoders of the installed rtl_433: [{"id", "name", "default"}] (default False = off unless asked for). Asked
    of the program itself (``rtl_433 -R help``, which does not open the receiver), so numbers always fit its version."""
    try:
        key = (program, os.stat(program).st_mtime_ns)
    except OSError:
        key = (program, 0)
    if key in _PROTOCOLS:
        return _PROTOCOLS[key]
    kwargs = {"creationflags": NO_WINDOW} if sys.platform == "win32" else {}
    try:
        out = subprocess.run([program, "-R", "help"], capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=15, env=tool_env(), stdin=subprocess.DEVNULL, **kwargs)
        text = out.stderr + out.stdout
    except (OSError, subprocess.SubprocessError):
        return []
    found = []
    for line in text.splitlines():
        m = re.match(r"^\s*\[(\d+)\](\*?)\s*(.+?)\s*$", line)
        if m:
            found.append({"id": int(m.group(1)), "name": m.group(3), "default": not m.group(2) and not m.group(3).startswith("*")})
    if found:
        _PROTOCOLS[key] = found
    return found


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _wmbus_hex_id(raw_hex: str) -> str:
    """Extract the 8-char hex meter ID (bytes 4..7, little-endian) from a Wireless M-Bus DLL frame."""
    h = raw_hex.strip()
    if len(h) < 16 or not re.fullmatch(r"[0-9A-Fa-f]+", h):
        return ""
    return "".join(reversed([h[i:i + 2] for i in range(8, 16, 2)])).lower()


def decode_wmbus_telegram(program: str, raw_hex: str, meter: dict) -> tuple[dict, str] | None:
    """Decode one raw Wireless M-Bus hex telegram offline via wmbusmeters (never touches the SDR hardware).
    Uses a private 0700 temp dir + 0600 meter config file with --useconfig so AES keys never appear in argv/ps."""
    h = raw_hex.strip()
    if not (20 <= len(h) <= 512) or len(h) % 2 or not re.fullmatch(r"[0-9A-Fa-f]+", h):
        return None
    kwargs = {"creationflags": NO_WINDOW} if sys.platform == "win32" else {}
    try:
        with tempfile.TemporaryDirectory(prefix="falcon-wmbus-") as tmp:
            root = Path(tmp)
            sim = root / "simulation_falcon.txt"
            sim.write_text(f"telegram={h}\n", encoding="utf-8")
            (root / "wmbusmeters.conf").write_text(
                f"format=json\nloglevel=silent\ndevice={sim}\n", encoding="utf-8")
            meters_dir = root / "wmbusmeters.d"
            meters_dir.mkdir()
            meter_file = meters_dir / "m0"
            mname = re.sub(r"[\r\n=]+", " ", str(meter.get("name") or "Meter")).strip() or "Meter"
            meter_file.write_text(
                f"name={mname}\ndriver={meter.get('driver') or 'auto'}\n"
                f"id={meter['id']}\nkey={meter.get('key') or 'NOKEY'}\n",
                encoding="utf-8",
            )
            if os.name != "nt":
                meter_file.chmod(0o600)
            res = subprocess.run([program, f"--useconfig={root}"], capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=5, env=tool_env(),
                                 stdin=subprocess.DEVNULL, **kwargs)
    except (OSError, subprocess.SubprocessError):
        return None
    for out_line in res.stdout.splitlines():
        parsed = parse_wmbusmeters(out_line.strip())
        if parsed is not None:
            return parsed
    return None


def parse_rtl_433(line: str, allow_remotes: bool = False, *,
                  wmbus_program: str | None = None, wmbus_meters: list[dict] | None = None) -> tuple[dict, str] | None:
    """One JSON line of rtl_433 -> (event, summary). The kind of device and what it measures come from sensors.py;
    remote controls and key fobs (somebody's car or garage) are dropped unless asked for, and never keep their codes.
    When wmbusmeters is installed and a Wireless-MBus frame matches a whitelisted meter, decode it via wmbusmeters."""
    from .sensors import ALIASES, format_summary, interpret, redact
    try:
        data = json.loads(line)
    except ValueError:
        return None
    if not isinstance(data, dict) or "model" not in data:
        return None
    reported = str(data["model"])
    data["model"] = ALIASES.get(reported, reported)
    if wmbus_program and wmbus_meters and isinstance(data.get("data"), str) and re.search(r"m-?bus|wmbus", data["model"], re.I):
        hex_id = _wmbus_hex_id(data["data"])
        dec_id = str(data.get("id", "")).strip().lower()
        match = next((m for m in wmbus_meters if str(m.get("id", "")).lower() in (hex_id, dec_id) and m.get("id")), None)
        if match is not None:
            decoded = decode_wmbus_telegram(wmbus_program, data["data"], match)
            if decoded is not None:
                return decoded
    info = interpret(data["model"], data)
    if info["category"] == "remote" and not allow_remotes:
        return None
    fields = redact({k: v for k, v in data.items() if k not in ("time", "model")})
    if reported != data["model"]:
        fields["model_reported"] = reported
    event = {"kind": "sensor", "model": data["model"], "device_id": data.get("id"), "channel": data.get("channel"),
             "category": info["category"], "readings": info["readings"], "status": info["status"], "primary": info["primary"], "fields": fields}
    return event, format_summary(data["model"], data.get("id"), info)


def parse_vdl2(line: str) -> tuple[dict, str] | None:
    """One JSON line of dumpvdl2 -> (event, summary). Fields are read defensively: the format has grown."""
    try:
        data = json.loads(line)
    except ValueError:
        return None
    v = data.get("vdl2") if isinstance(data, dict) else None
    if not isinstance(v, dict):
        return None
    avlc = v.get("avlc") if isinstance(v.get("avlc"), dict) else {}
    src = avlc.get("src").get("addr", "") if isinstance(avlc.get("src"), dict) else ""
    dst = avlc.get("dst").get("addr", "") if isinstance(avlc.get("dst"), dict) else ""
    acars = avlc.get("acars") if isinstance(avlc.get("acars"), dict) else {}
    # "layer" lets the UI hide the link-layer chatter (acknowledgements, polls) that is most of what VDL2 carries:
    # an ACARS block, or any application payload next to the control fields, is "data"; the rest is "link".
    control = {"src", "dst", "cr", "frame_type", "cmd", "rseq", "sseq", "poll", "pf", "retransmission", "sig_level"}
    layer = "acars" if acars else ("data" if any(k not in control for k in avlc) else "link")
    event = {"kind": "vdl2", "layer": layer, "freq_hz": v.get("freq"), "src": src, "dst": dst, "frame_type": avlc.get("frame_type"),
             "sig_level": v.get("sig_level"), "fields": {k: acars[k] for k in acars}}
    if acars:
        from .acars import enrich_acars
        reg = str(acars.get("reg") or "").lstrip(".")
        event.update(registration=reg, label=acars.get("label"), flight=acars.get("flight"),
                     text=acars.get("msg_text"))
        enrich_acars(event)
        summary = " ".join(x for x in (event["registration"], str(event.get("flight") or ""), f"[{acars.get('label') or ''}]") if x)
        if acars.get("msg_text"):
            summary += " " + str(acars["msg_text"]).replace("\n", " ")[:120]
        return event, summary
    return event, f"{src} → {dst} {avlc.get('frame_type', '')}".strip()


_WMBUS_MEDIA = {
    "water": "Water", "cold water": "Cold Water", "warm water": "Warm Water",
    "heat": "Heat", "heat/cooling load": "Heat", "cooling": "Cooling",
    "gas": "Gas", "electricity": "Electricity", "heat cost allocator": "Heat Cost Allocator",
    "smoke detector": "Smoke Detector", "room sensor": "Room Sensor",
}

_WMBUS_FIELDS: list[tuple[str, str, str, str]] = [
    ("total_m3", "Meter total", "m³", "meter"),
    ("total_kwh", "Heat energy", "kWh", "meter"),
    ("total_mwh", "Heat energy", "MWh", "meter"),
    ("total_gj", "Heat energy", "GJ", "meter"),
    ("total_energy_consumption_kwh", "Energy", "kWh", "meter"),
    ("target_m3", "Previous period", "m³", "meter"),
    ("last_month_total_m3", "Previous period", "m³", "meter"),
    ("target_kwh", "Previous period", "kWh", "meter"),
    ("flow_m3h", "Flow rate", "m³/h", "meter"),
    ("max_flow_m3h", "Max flow", "m³/h", "meter"),
    ("current_power_kw", "Power", "kW", "energy"),
    ("power_kw", "Power", "kW", "energy"),
    ("power_w", "Power", "W", "energy"),
    ("flow_temperature_c", "Flow temperature", "°C", "temperature"),
    ("return_temperature_c", "Return temperature", "°C", "temperature"),
    ("external_temperature_c", "External temperature", "°C", "temperature"),
    ("temperature_c", "Temperature", "°C", "temperature"),
    ("battery_y", "Battery", "yr", "battery"),
    ("remaining_battery_life_y", "Battery", "yr", "battery"),
]


def parse_wmbusmeters(line: str) -> tuple[dict, str] | None:
    """One JSON line from wmbusmeters (--format=json) -> (event, summary)."""
    from .sensors import _format_number, format_summary
    try:
        data = json.loads(line)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("_") != "telegram":
        return None
    name = str(data.get("name") or data.get("driver") or "wM-Bus").strip()
    meter_id = str(data.get("id") or "").strip() or None
    readings: list[dict] = []
    seen_keys: set[str] = set()
    for key, label, unit, group in _WMBUS_FIELDS:
        val = data.get(key)
        if _num(val):
            readings.append({"key": key, "label": label, "unit": unit, "value": _format_number(val), "group": group})
            seen_keys.add(key)
    status: list[dict] = []
    media_raw = str(data.get("media") or "").strip().lower()
    if media_raw:
        status.append({"key": "meter_type", "value": _WMBUS_MEDIA.get(media_raw, media_raw.title())})
    meter_status = str(data.get("status") or "").strip()
    if meter_status:
        status.append({"key": "meter_status", "value": meter_status})
    target_date = str(data.get("target_date") or data.get("last_month_measure_date") or "").strip()
    if target_date:
        status.append({"key": "billing_date", "value": target_date})
    serial = f"{data.get('prefix') or ''}{data.get('serial_number') or ''}".strip()
    if serial:
        status.append({"key": "serial_no", "value": serial})
    fields = {k: v for k, v in data.items() if k not in ("_", "device") and not (k == "rssi_dbm" and v == 999)}
    batt_y = data.get("battery_y", data.get("remaining_battery_life_y"))
    if _num(batt_y):
        fields["battery_ok"] = 1 if batt_y > 1 else 0
    primary = next((k for k in ("total_m3", "total_kwh", "total_mwh", "total_gj", "total_energy_consumption_kwh") if k in seen_keys),
                   readings[0]["key"] if readings else "")
    info = {"category": "meter", "readings": readings, "status": status, "primary": primary}
    event = {"kind": "sensor", "decoder": "wmbusmeters", "model": name, "device_id": meter_id, "channel": None,
             "category": "meter", "readings": readings, "status": status, "primary": primary, "fields": fields}
    return event, format_summary(name, meter_id, info)
