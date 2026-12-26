"""Experimental amateur-radio decoders - SSTV pictures, CW, RTTY and PSK31/63 - backed by our own zero-dependency Rust
program ``falconsdr-ham`` (``ham-rs/``, written from the public mode specifications).

One process per scanner slot: the slot's 12.5 kHz audio goes to its stdin, JSON lines come back. Everything the program
says is handled on the reader thread, so neither the engine nor a slot worker ever waits for it."""
from __future__ import annotations

import base64
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import numpy as np

from ..audio_transcode import NO_WINDOW, system_env
from ..config import atomic_write_text
from ..i18n import tr
from ..models import Modulation, fmt_channel, resolve_ssb_sideband
from .external import BIN_DIR, tool_path
from .tetra import _cargo_bin

IDS = ("sstv", "cw", "rtty", "psk")          # one program, four add-ons
HAM_BIN_DIR = BIN_DIR / "ham"
_REPO_HAM_DIR = Path(__file__).resolve().parents[2] / "ham-rs"

_IDLE_FLUSH_S = 8.0          # a pause this long ends a message
_MAX_MESSAGE = 240           # characters; longer text is cut at a space
_LIVE_TEXT = 2000
_MAX_PIXELS = 1024 * 1024
MAX_PICTURES = 1000          # the oldest picture goes when the gallery is full
_ID_RE = re.compile(r"[0-9A-Za-z_-]{1,80}")


def _exe_name() -> str:
    return "falconsdr-ham.exe" if sys.platform == "win32" else "falconsdr-ham"


def ham_executable(custom_path: str = "") -> Path | None:
    if custom_path and Path(custom_path).expanduser().is_file():
        return Path(custom_path).expanduser()
    for path in (HAM_BIN_DIR / _exe_name(), _REPO_HAM_DIR / "target" / "release" / _exe_name()):
        if path.is_file():
            return path
    found = shutil.which("falconsdr-ham")
    return Path(found) if found else None


def demodulation(addon_id: str, freq_hz: float, choice: str = "auto") -> Modulation:
    """What the slot must do before the decoder: chosen by the user, or what these modes use at that frequency."""
    if choice in ("NFM", "USB", "LSB"):
        return Modulation(choice)
    if addon_id in ("sstv", "rtty") and freq_hz >= 30_000_000:
        return Modulation.NFM
    if addon_id == "sstv":
        return resolve_ssb_sideband(Modulation.SSB, freq_hz)
    return Modulation.LSB if addon_id == "rtty" else Modulation.USB


def arguments(addon_id: str, options: dict, modulation: Modulation) -> list[str]:
    argv = ["--mode", addon_id]
    for key in ("wpm", "baud", "shift", "tone"):
        if options.get(key) not in ("", None):
            argv += [f"--{key}", f"{float(options[key]):g}"]
    if addon_id == "cw":
        argv += ["--threshold", f"{options.get('threshold', 45) / 100:g}"]
    if addon_id == "psk" and options.get("mode", "auto") != "auto":
        argv += ["--baud", {"31": "31.25", "63": "62.5"}[options["mode"]]]
    if addon_id == "rtty" and options.get("polarity", "auto") != "auto":
        # The program means the audio tones: mark is the higher one on USB, but the lower one on LSB and in AFSK over FM.
        argv += ["--reverse", "yes" if (options["polarity"] == "reverse") != (modulation != Modulation.USB) else "no"]
    return argv


# ---------------------------------------------------------------- pictures
def png(rgb: bytes, width: int, text: str = "") -> bytes:
    rows = np.frombuffer(rgb, dtype=np.uint8).reshape(-1, width * 3)
    out = np.empty((rows.shape[0], width * 3 + 1), dtype=np.uint8)
    out[:, 0] = 1                                   # filter "Sub": photographs compress better
    out[:, 1:4] = rows[:, :3]
    out[:, 4:] = rows[:, 3:] - rows[:, :-3]         # uint8 wraps around, as the format wants

    def chunk(kind: bytes, data: bytes) -> bytes:
        return len(data).to_bytes(4, "big") + kind + data + zlib.crc32(kind + data).to_bytes(4, "big")
    header = width.to_bytes(4, "big") + rows.shape[0].to_bytes(4, "big") + bytes((8, 2, 0, 0, 0))
    comment = chunk(b"tEXt", b"Comment\0" + text.encode("latin-1", "replace")) if text else b""
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + comment + chunk(b"IDAT", zlib.compress(out.tobytes(), 6)) + chunk(b"IEND", b"")


class Gallery:
    """Received SSTV pictures: one PNG and one JSON file with its details each."""

    def __init__(self, directory: Path):
        self.dir = directory
        self._lock = threading.Lock()

    def path(self, picture_id: str) -> Path | None:
        """The picture's file, or None: the id comes from the browser, so it is only ever a plain name."""
        if not _ID_RE.fullmatch(picture_id):
            return None
        path = self.dir / f"{picture_id}.png"
        return path if path.is_file() else None

    def save(self, rgb: bytes, info: dict) -> str:
        ts = info["ts"]
        when = datetime.fromtimestamp(ts, timezone.utc)
        mode = re.sub(r"[^0-9A-Za-z]", "", info["mode"])
        picture_id = f"{when:%Y%m%d-%H%M%S}-{int(ts * 1000) % 1000:03d}_{info['freq_hz']}_{mode}"
        data = png(rgb, info["width"], f"SSTV {info['mode']}, {fmt_channel(info['freq_hz'])} MHz, {when:%Y-%m-%d %H:%M:%S} UTC, FalconSDR")
        with self._lock:
            self.dir.mkdir(parents=True, exist_ok=True)
            partial = self.dir / f"{picture_id}.part"
            partial.write_bytes(data)
            partial.replace(self.dir / f"{picture_id}.png")
            atomic_write_text(self.dir / f"{picture_id}.json", json.dumps({**info, "id": picture_id, "size": len(data)}, ensure_ascii=False))
            for old in sorted(self.dir.glob("*.png"))[:-MAX_PICTURES]:
                old.unlink(missing_ok=True)
                old.with_suffix(".json").unlink(missing_ok=True)
        return picture_id

    def list(self) -> list[dict]:
        """Newest first."""
        out = []
        for path in sorted(self.dir.glob("*.json"), reverse=True):
            try:
                info = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(info, dict) and info.get("id") == path.stem and self.path(path.stem):
                out.append(info)
        return out

    def delete(self, picture_ids: list[str]) -> int:
        n = 0
        with self._lock:
            for picture_id in picture_ids:
                path = self.path(str(picture_id))
                if path is not None:
                    path.unlink(missing_ok=True)
                    path.with_suffix(".json").unlink(missing_ok=True)
                    n += 1
        return n


# ---------------------------------------------------------------- slot decoder
class HamSlotDecoder:
    """``feed(audio)`` like the other data decoders, but what is decoded goes to ``publish`` from the reader thread - also
    after ``close()``, which returns at once while the program finishes its last line or picture."""

    def __init__(self, addon_id: str, freq_hz: int, exe: Path, argv: list[str], publish: Callable[[dict], None],
                 gallery: Gallery, on_end: Callable[["HamSlotDecoder"], None] = lambda _d: None):
        self.addon_id, self.freq_hz = addon_id, int(freq_hz)
        self.since = time.time()
        self.ended = False
        self._publish, self._gallery, self._on_end = publish, gallery, on_end
        self._lock = threading.Lock()
        self._levels = [0.0, 0]                # sum and count of the slot's levels since the last message
        self._status = {"mode": "", "locked": False, "tone_hz": 0, "speed": 0.0, "quality": 0.0}
        self._line = ""                        # text not published yet
        self._text = ""                        # the end of everything received, for the live window
        self._text_at = 0.0
        self._image: dict | None = None
        self._queue: queue.Queue[bytes | None] = queue.Queue(maxsize=64)
        self._proc = subprocess.Popen([str(exe), *argv], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                      env=system_env(), creationflags=NO_WINDOW)
        threading.Thread(target=self._write, daemon=True, name="ham-tx").start()
        self._reader = threading.Thread(target=self._read, daemon=True, name="ham-rx")
        self._reader.start()

    def _put(self, item: bytes | None) -> None:
        while True:
            try:
                return self._queue.put_nowait(item)
            except queue.Full:      # a stalled program: drop the oldest audio, never wait on the scan loop
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    pass

    def feed(self, audio: np.ndarray) -> list[dict]:
        if audio.size:
            self._put(np.ascontiguousarray(audio, dtype="<f4").tobytes())
        return []

    def note_level(self, dbfs: float) -> None:
        with self._lock:
            self._levels[0] += dbfs
            self._levels[1] += 1

    def close(self) -> None:
        self._put(None)

    def join(self, timeout: float) -> None:
        self._reader.join(timeout)

    # -- what the page shows while it is receiving --------------------------------------------------------------
    def live(self) -> dict:
        with self._lock:
            image = self._image
            return {"addon": self.addon_id, "freq_hz": self.freq_hz, "since": round(self.since, 3), **self._status, "text": self._text,
                    "image": {k: image[k] for k in ("mode", "width", "height", "rows")} if image else None}

    def live_png(self) -> bytes | None:
        with self._lock:
            if self._image is None:
                return None
            rgb, width = bytes(self._image["rgb"]), self._image["width"]
        return png(rgb, width)

    # -- threads -------------------------------------------------------------------------------------------------
    def _write(self) -> None:
        stdin = self._proc.stdin
        try:
            while (chunk := self._queue.get()) is not None:
                stdin.write(chunk)
                stdin.flush()
        except (OSError, ValueError):
            pass
        finally:
            try:
                stdin.close()
            except OSError:
                pass
        try:
            self._proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait()

    def _read(self) -> None:
        try:
            for raw in self._proc.stdout:
                try:
                    msg = json.loads(raw)
                    if isinstance(msg, dict):
                        self._handle(msg)
                except (ValueError, KeyError, TypeError):
                    continue
            self._flush()
        finally:
            self._proc.stdout.close()
            self.ended = True
            self._on_end(self)

    def _handle(self, msg: dict) -> None:
        kind = msg.get("type")
        if kind == "text":
            text = str(msg["text"])
            with self._lock:
                self._text = (self._text + text)[-_LIVE_TEXT:]
                self._line += text
                self._text_at = time.monotonic()
            if "\n" in self._line or len(self._line) >= _MAX_MESSAGE:
                self._flush(whole=False)
        elif kind == "status":
            with self._lock:
                self._status = {"mode": str(msg["mode"])[:40], "locked": bool(msg["locked"]), "tone_hz": round(float(msg["tone_hz"])),
                                "speed": float(msg["speed"]), "quality": float(msg["quality"])}
                idle = self._line and time.monotonic() - self._text_at > _IDLE_FLUSH_S
            if idle:
                self._flush()
        elif kind == "image_start":
            width, height = int(msg["w"]), int(msg["h"])
            if not 0 < width * height <= _MAX_PIXELS:
                raise ValueError("picture size")
            with self._lock:
                self._image = {"mode": str(msg["mode"])[:40], "width": width, "height": height, "rows": 0, "rgb": bytearray(width * height * 3)}
        elif kind == "row":
            row = base64.b64decode(msg["rgb"])
            with self._lock:
                image, y = self._image, int(msg["y"])
                if image and 0 <= y < image["height"] and len(row) == image["width"] * 3:
                    image["rgb"][y * len(row):(y + 1) * len(row)] = row
                    image["rows"] = max(image["rows"], y + 1)
        elif kind in ("image", "image_drop"):
            with self._lock:
                self._image = None
            if kind == "image":
                self._picture(msg)

    def _level(self) -> dict:
        with self._lock:
            total, n = self._levels
            self._levels = [0.0, 0]
        return {"sig_level": round(total / n, 1)} if n else {}

    def _picture(self, msg: dict) -> None:
        rgb, width = base64.b64decode(msg["rgb"]), int(msg["w"])
        info = {"ts": round(time.time(), 3), "freq_hz": self.freq_hz, "mode": str(msg["mode"])[:40], "width": width, "height": int(msg["h"]),
                "rows": int(msg["rows"]), "complete": bool(msg["complete"]), "quality": float(msg["quality"]), **self._level()}
        if len(rgb) != width * info["rows"] * 3:
            raise ValueError("picture data")
        try:
            picture_id = self._gallery.save(rgb, info)
        except OSError:          # a full disk must not end the decoder; the message still says a picture came
            picture_id = ""
        self._publish({"kind": "sstv", "image": picture_id, **{k: v for k, v in info.items() if k not in ("ts", "freq_hz")}})

    def _flush(self, whole: bool = True) -> None:
        """Publishes the collected text as messages; ``whole`` False keeps an unfinished last line."""
        with self._lock:
            text, self._line = self._line, ""
            status = dict(self._status)
        *lines, rest = text.split("\n")
        if not whole and len(rest) >= _MAX_MESSAGE:
            cut = rest.rfind(" ", _MAX_MESSAGE // 2) + 1 or len(rest)
            lines, rest = [*lines, rest[:cut]], rest[cut:]
        if whole:
            lines, rest = [*lines, rest], ""
        with self._lock:
            self._line = rest + self._line
        for line in lines:
            line = re.sub(r"\s+", " ", line).strip()
            letters = re.sub(r"[\W_]", "", line)
            # Noise keys as a few dots and dashes: E, T, I.
            if len(letters) < 3 or (self.addon_id == "cw" and not letters.strip("ETI")):
                continue
            self._publish({"kind": "text", "mode": status["mode"], "text": line, "tone_hz": status["tone_hz"],
                           "speed": round(status["speed"], 2), "quality": round(status["quality"], 2), **self._level()})


# ---------------------------------------------------------------- building from source
_lock = threading.Lock()
_state = {"running": False, "log": [], "error": "", "hint": ""}


def can_build() -> bool:
    return (_REPO_HAM_DIR / "Cargo.toml").is_file()


def install_state() -> dict:
    with _lock:
        return {**_state, "log": list(_state["log"][-12:])}


def start_build() -> None:
    if not can_build():
        raise RuntimeError(tr("The decoder's source code (ham-rs/) is not present in this installation."))
    with _lock:
        if _state["running"]:
            return
        _state.update(running=True, log=[], error="", hint="")
    threading.Thread(target=_build, daemon=True, name="ham-build").start()


def uninstall() -> None:
    with _lock:
        if _state["running"]:
            raise RuntimeError(tr("Installation is in progress - wait for it to finish."))
        _state.update(log=[], error="", hint="")
    shutil.rmtree(HAM_BIN_DIR, ignore_errors=True)


def _say(line: str) -> None:
    with _lock:
        _state["log"].append(line)


def _build() -> None:
    try:
        cargo = _cargo_bin()
        if not cargo:
            with _lock:
                _state["hint"] = "sudo apt install cargo rustc" if sys.platform.startswith("linux") else "curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh"
            raise RuntimeError(tr("Rust compiler (cargo) was not found."))
        env = dict(system_env() or os.environ)
        env["PATH"] = str(Path(cargo).parent) + os.pathsep + tool_path()
        _say("Building falconsdr-ham (Rust, release)…")
        cmd = [cargo, "build", "--release", "--locked"]
        if os.name == "posix" and shutil.which("nice"):
            cmd = ["nice", "-n", "15", *cmd]
        run = {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL, "env": env, "creationflags": NO_WINDOW}
        proc = subprocess.run(cmd, cwd=str(_REPO_HAM_DIR), **run)
        if proc.returncode != 0:
            for line in proc.stdout.decode("utf-8", "replace").strip().splitlines()[-8:]:
                _say(line)
            raise RuntimeError("cargo build --release failed")
        HAM_BIN_DIR.mkdir(parents=True, exist_ok=True)
        dest = HAM_BIN_DIR / _exe_name()
        shutil.copy2(_REPO_HAM_DIR / "target" / "release" / _exe_name(), dest)
        _say("Running --selftest…")
        if subprocess.run([str(dest), "--selftest"], timeout=60, **run).returncode != 0:
            raise RuntimeError("falconsdr-ham --selftest failed")
        _say("Done.")
    except Exception as exc:  # noqa: BLE001
        with _lock:
            _state["error"] = str(exc)
    finally:
        with _lock:
            _state["running"] = False
