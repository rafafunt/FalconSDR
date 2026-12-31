"""Advanced radio noise reduction (MMSE-LSA + Gerkmann-Hendriks SPP + auto-notch
+ AM impulse de-clicker) backed by the zero-dependency Rust shared library
``libfalconsdr_nr`` (``nr-rs/``).

Loaded via ``ctypes.CDLL`` (which releases Python's GIL during processing), so
multiple concurrent scanner slots and waterfall audio taps run in parallel with
minimal CPU overhead even on Raspberry Pi servers. When disabled or not built,
``SwitchableNoiseReducer`` falls back transparently to ``falconsdr.dsp.NoiseReducer``.
"""
from __future__ import annotations

import ctypes
import logging
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import numpy as np

from ..audio_transcode import NO_WINDOW, system_env
from ..dsp import NoiseReducer
from ..i18n import tr
from .external import BIN_DIR, tool_path, which

log = logging.getLogger(__name__)

NR_ABI_VERSION = 1
NR_BIN_DIR = BIN_DIR / "nr_mmse"
_REPO_NR_DIR = Path(__file__).resolve().parents[2] / "nr-rs"

# Profile name -> (gain_floor, over_est)
PROFILES: dict[str, tuple[float, float]] = {
    "balanced": (0.055, 1.25),
    "strong": (0.025, 1.45),
}


def lib_filename() -> str:
    if sys.platform == "win32":
        return "falconsdr_nr.dll"
    if sys.platform == "darwin":
        return "libfalconsdr_nr.dylib"
    return "libfalconsdr_nr.so"


def nr_library(custom_path: str = "") -> Path | None:
    """Single source of truth for locating the compiled ``falconsdr_nr`` shared library."""
    if custom_path:
        p = Path(custom_path).expanduser()
        if p.is_file():
            return p
    name = lib_filename()
    candidates = (
        NR_BIN_DIR / name,
        _REPO_NR_DIR / "target" / "release" / name,
    )
    for path in candidates:
        if path.is_file():
            return path
    return None


def is_nr_installed(custom_path: str = "") -> bool:
    return nr_library(custom_path) is not None


def _cargo_bin() -> str | None:
    found = which("cargo")
    if found:
        return found
    home_cargo = Path.home() / ".cargo" / "bin" / ("cargo.exe" if sys.platform == "win32" else "cargo")
    return str(home_cargo) if home_cargo.is_file() else None


def can_build_nr() -> bool:
    return (_REPO_NR_DIR / "Cargo.toml").is_file()


# ---------------------------------------------------------------- ctypes loader & runtime state
_lib_lock = threading.Lock()
_lib_cache: dict[str, ctypes.CDLL] = {}


def _bind_library(path: Path) -> ctypes.CDLL:
    key = str(path.resolve())
    with _lib_lock:
        cached = _lib_cache.get(key)
        if cached is not None:
            return cached
        lib = ctypes.CDLL(key)
        lib.falconsdr_nr_abi_version.argtypes = []
        lib.falconsdr_nr_abi_version.restype = ctypes.c_uint32
        lib.falconsdr_nr_new.argtypes = [ctypes.c_uint32]
        lib.falconsdr_nr_new.restype = ctypes.c_void_p
        lib.falconsdr_nr_free.argtypes = [ctypes.c_void_p]
        lib.falconsdr_nr_free.restype = None
        lib.falconsdr_nr_reset.argtypes = [ctypes.c_void_p]
        lib.falconsdr_nr_reset.restype = None
        lib.falconsdr_nr_set_params.argtypes = [
            ctypes.c_void_p, ctypes.c_float, ctypes.c_float, ctypes.c_uint8, ctypes.c_uint8,
        ]
        lib.falconsdr_nr_set_params.restype = None
        lib.falconsdr_nr_process.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_float),
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_float),
            ctypes.c_size_t,
            ctypes.c_float,
        ]
        lib.falconsdr_nr_process.restype = ctypes.c_size_t
        lib.falconsdr_nr_selftest.argtypes = []
        lib.falconsdr_nr_selftest.restype = ctypes.c_int32

        abi = int(lib.falconsdr_nr_abi_version())
        if abi != NR_ABI_VERSION:
            raise RuntimeError(f"falconsdr_nr ABI mismatch: expected {NR_ABI_VERSION}, got {abi}")
        rc = int(lib.falconsdr_nr_selftest())
        if rc != 0:
            raise RuntimeError(f"falconsdr_nr selftest failed (code {rc})")
        _lib_cache[key] = lib
        return lib


_runtime_lock = threading.Lock()
_runtime_gen = 0
_runtime_cfg: dict[str, object] = {
    "enabled": False,
    "path": "",
    "profile": "balanced",
    "notch": True,
    "declick": True,
}


def sync_runtime(enabled: bool, custom_path: str = "", options: dict | None = None) -> None:
    """Update the live noise-reducer backend settings used by active scanner slots & taps."""
    global _runtime_gen
    opts = options or {}
    profile = str(opts.get("profile", "balanced"))
    if profile not in PROFILES:
        profile = "balanced"
    notch = bool(opts.get("notch", True))
    declick = bool(opts.get("declick", True))
    with _runtime_lock:
        _runtime_cfg["enabled"] = bool(enabled)
        _runtime_cfg["path"] = str(custom_path or "").strip()
        _runtime_cfg["profile"] = profile
        _runtime_cfg["notch"] = notch
        _runtime_cfg["declick"] = declick
        _runtime_gen += 1


def _runtime_snapshot() -> tuple[int, bool, str, str, bool, bool]:
    with _runtime_lock:
        return (
            _runtime_gen,
            bool(_runtime_cfg["enabled"]),
            str(_runtime_cfg["path"]),
            str(_runtime_cfg["profile"]),
            bool(_runtime_cfg["notch"]),
            bool(_runtime_cfg["declick"]),
        )


def active_backend_name() -> str:
    _, enabled, custom_path, _, _, _ = _runtime_snapshot()
    if enabled and nr_library(custom_path) is not None:
        return "nr_mmse"
    return "builtin"


# ---------------------------------------------------------------- streaming reducer classes
class RustMmseNoiseReducer:
    """Streaming Rust MMSE-LSA noise reducer with the same interface as ``NoiseReducer``."""

    def __init__(
        self,
        sample_rate: int,
        lib: ctypes.CDLL,
        *,
        gain_floor: float = 0.055,
        over_est: float = 1.25,
        notch: bool = True,
        declick: bool = True,
    ) -> None:
        self.sample_rate = int(sample_rate)
        self._lib = lib
        self._handle = int(lib.falconsdr_nr_new(ctypes.c_uint32(max(4000, self.sample_rate))))
        if not self._handle:
            raise RuntimeError("falconsdr_nr_new returned null")
        self._out_buf = np.empty(2048, dtype=np.float32)
        self.set_params(gain_floor=gain_floor, over_est=over_est, notch=notch, declick=declick)

    def set_params(self, *, gain_floor: float, over_est: float, notch: bool, declick: bool) -> None:
        if self._handle:
            self._lib.falconsdr_nr_set_params(
                ctypes.c_void_p(self._handle),
                ctypes.c_float(gain_floor),
                ctypes.c_float(over_est),
                ctypes.c_uint8(1 if notch else 0),
                ctypes.c_uint8(1 if declick else 0),
            )

    def reset(self) -> None:
        if self._handle:
            self._lib.falconsdr_nr_reset(ctypes.c_void_p(self._handle))

    def process(self, audio: np.ndarray, strength: float = 1.0) -> np.ndarray:
        if audio.size == 0 or not self._handle:
            return np.zeros(0, dtype=np.float32)
        arr = np.ascontiguousarray(audio, dtype=np.float32)
        need = arr.size + 256
        if self._out_buf.size < need:
            self._out_buf = np.empty(need, dtype=np.float32)
        n = int(self._lib.falconsdr_nr_process(
            ctypes.c_void_p(self._handle),
            arr.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            ctypes.c_size_t(arr.size),
            self._out_buf.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            ctypes.c_size_t(self._out_buf.size),
            ctypes.c_float(float(np.clip(strength, 0.0, 1.0))),
        ))
        if n <= 0:
            return np.zeros(0, dtype=np.float32)
        return self._out_buf[:n].copy()

    def close(self) -> None:
        handle = self._handle
        self._handle = 0
        if handle and self._lib is not None:
            try:
                self._lib.falconsdr_nr_free(ctypes.c_void_p(handle))
            except Exception:  # noqa: BLE001
                pass

    def __del__(self) -> None:
        self.close()


class SwitchableNoiseReducer:
    """Drop-in noise reducer for scanner slots and waterfall taps.

    Uses the Rust MMSE-LSA add-on whenever it is enabled and installed, and
    switches live (without restarting the scanner) if the user toggles the
    add-on or adjusts its options. Falls back silently to built-in Python
    ``NoiseReducer`` if the shared library is missing or fails to load.
    """

    def __init__(self, sample_rate: int) -> None:
        self.sample_rate = int(sample_rate)
        self._gen = -1
        self._lib_key = ""
        self._rust: RustMmseNoiseReducer | None = None
        self._python: NoiseReducer | None = None
        self._sync()

    def _sync(self) -> None:
        gen, enabled, custom_path, profile, notch, declick = _runtime_snapshot()
        if gen == self._gen:
            return
        self._gen = gen
        gain_floor, over_est = PROFILES.get(profile, PROFILES["balanced"])
        if enabled:
            lib_path = nr_library(custom_path)
            if lib_path is not None:
                key = str(lib_path.resolve())
                if self._rust is not None and self._lib_key == key:
                    self._rust.set_params(gain_floor=gain_floor, over_est=over_est, notch=notch, declick=declick)
                    return
                try:
                    lib = _bind_library(lib_path)
                    new_rust = RustMmseNoiseReducer(
                        self.sample_rate, lib,
                        gain_floor=gain_floor, over_est=over_est, notch=notch, declick=declick,
                    )
                    if self._rust is not None:
                        self._rust.close()
                    self._rust = new_rust
                    self._lib_key = key
                    return
                except Exception as exc:  # noqa: BLE001
                    log.warning("Rust MMSE noise reducer unavailable (%s); falling back to built-in", exc)
        if self._rust is not None:
            self._rust.close()
            self._rust = None
            self._lib_key = ""
        if self._python is None:
            self._python = NoiseReducer(self.sample_rate)

    def reset(self) -> None:
        self._sync()
        if self._rust is not None:
            self._rust.reset()
        elif self._python is not None:
            self._python.reset()

    def process(self, audio: np.ndarray, strength: float = 1.0) -> np.ndarray:
        self._sync()
        if self._rust is not None:
            return self._rust.process(audio, strength=strength)
        if self._python is None:
            self._python = NoiseReducer(self.sample_rate)
        return self._python.process(audio, strength=strength)

    def close(self) -> None:
        if self._rust is not None:
            self._rust.close()
            self._rust = None

    def __del__(self) -> None:
        self.close()


def make_noise_reducer(sample_rate: int) -> SwitchableNoiseReducer:
    return SwitchableNoiseReducer(sample_rate)


# ---------------------------------------------------------------- building from source
_build_lock = threading.Lock()
_build_state = {"running": False, "log": [], "error": "", "hint": ""}


def install_state() -> dict:
    with _build_lock:
        return {**_build_state, "log": list(_build_state["log"][-12:])}


def start_build() -> None:
    if not can_build_nr():
        raise RuntimeError(tr("Noise reducer source code (nr-rs/) is not present in this installation."))
    with _build_lock:
        if _build_state["running"]:
            return
        _build_state.update(running=True, log=[], error="", hint="")
    threading.Thread(target=_build_thread, daemon=True, name="nr-build").start()


def uninstall_nr() -> None:
    with _build_lock:
        if _build_state["running"]:
            raise RuntimeError(tr("Installation is in progress - wait for it to finish."))
        _build_state.update(log=[], error="", hint="")
    shutil.rmtree(NR_BIN_DIR, ignore_errors=True)
    with _runtime_lock:
        enabled = bool(_runtime_cfg["enabled"])
        path = str(_runtime_cfg["path"])
        opts = {
            "profile": _runtime_cfg["profile"],
            "notch": _runtime_cfg["notch"],
            "declick": _runtime_cfg["declick"],
        }
    sync_runtime(enabled, path, opts)


def _say(line: str) -> None:
    with _build_lock:
        _build_state["log"].append(line)


def _build_thread() -> None:
    try:
        cargo = _cargo_bin()
        if not cargo:
            with _build_lock:
                _build_state["hint"] = (
                    "sudo apt install cargo rustc"
                    if sys.platform.startswith("linux")
                    else "curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh"
                )
            raise RuntimeError(tr("Rust compiler (cargo) was not found."))
        env = dict(system_env() or os.environ)
        env["PATH"] = tool_path()
        cargo_dir = str(Path(cargo).parent)
        if cargo_dir not in env["PATH"].split(os.pathsep):
            env["PATH"] = cargo_dir + os.pathsep + env["PATH"]
        _say("Building falconsdr-nr (Rust, release)…")
        cmd = [cargo, "build", "--release"]
        if os.name == "posix" and shutil.which("nice"):
            cmd = ["nice", "-n", "15", *cmd]
        proc = subprocess.run(
            cmd, cwd=str(_REPO_NR_DIR),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            env=env, creationflags=NO_WINDOW,
        )
        if proc.returncode != 0:
            for line in proc.stdout.decode("utf-8", "replace").strip().splitlines()[-8:]:
                _say(line)
            raise RuntimeError("cargo build --release failed")
        built = _REPO_NR_DIR / "target" / "release" / lib_filename()
        if not built.is_file():
            raise RuntimeError(f"{lib_filename()} was built but not found")
        NR_BIN_DIR.mkdir(parents=True, exist_ok=True)
        dest = NR_BIN_DIR / lib_filename()
        tmp = dest.with_suffix(dest.suffix + ".tmp")
        shutil.copy2(built, tmp)
        os.replace(tmp, dest)
        _say("Running self-test…")
        _bind_library(dest)
        # Bump generation so active scanner slots pick up the newly built library if already enabled.
        with _runtime_lock:
            enabled = bool(_runtime_cfg["enabled"])
            path = str(_runtime_cfg["path"])
            opts = {
                "profile": _runtime_cfg["profile"],
                "notch": _runtime_cfg["notch"],
                "declick": _runtime_cfg["declick"],
            }
        sync_runtime(enabled, path, opts)
        _say("Done.")
    except Exception as exc:  # noqa: BLE001
        with _build_lock:
            _build_state["error"] = str(exc)
    finally:
        with _build_lock:
            _build_state["running"] = False
