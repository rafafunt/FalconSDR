"""Advanced neural radio noise reduction powered by GTCRN (Grouped Temporal
Convolutional Recurrent Network, MIT license, ~523 KB streaming ONNX model).

Runs natively at 16 kHz (ideal for narrowband AM/NFM/SSB radio speech) via
ONNX Runtime with 1-thread per-slot inference (GIL released during ``run()``),
sharing one read-only ``InferenceSession`` across all concurrent scanner slots
and waterfall taps. When disabled or not installed, ``SwitchableNoiseReducer``
falls back transparently to the built-in Python ``NoiseReducer``.
"""
from __future__ import annotations

import hashlib
import importlib
import importlib.util
import logging
import os
import shutil
import sys
import threading
from pathlib import Path

import numpy as np
from scipy.signal import butter, sosfilt

from ..digital_voice import _urlopen
from ..dsp import NoiseReducer, StreamResampler
from ..i18n import tr
from ..playback.transcription_install import (
    ADDONS_DIR,
    _EXTERNALLY_MANAGED_MARKER,
    _REMOVE_MARKER,
    _run_streamed,
    enable_addons,
)
from ..venv_paths import VENV_DIR, VENV_PYTHON
from .external import BIN_DIR

log = logging.getLogger(__name__)

GTCRN_RATE = 16_000
_N_FFT = 512
_HOP = 256
# Periodic sqrt-Hann window: sum of squared halves == 1.0 identically (exact COLA).
_WIN_SQRT_HANN = np.sqrt(np.hanning(_N_FFT + 1)[:-1]).astype(np.float32)

GTCRN_FILENAME = "gtcrn_simple.onnx"
GTCRN_MODEL_URL = (
    "https://raw.githubusercontent.com/Xiaobin-Rong/gtcrn/"
    "9202557caa577baf2ec2220bef82ba9f4b589dc1/stream/onnx_models/gtcrn_simple.onnx"
)
GTCRN_MODEL_SHA256 = "b4718df6228e7bdf1a8a435cf98f838636eb2fd331acabf86ba87c5192ebcb87"

NR_BIN_DIR = BIN_DIR / "nr_gtcrn"
# Voice pre-bandpass removes sub-300 Hz AM carrier hum / CTCSS rumble and >3.4 kHz hiss before GTCRN.
_VOICE_BP_LOW_HZ = 300.0
_VOICE_BP_HIGH_HZ = 3400.0


_ort_available: bool | None = None


def has_onnxruntime(*, refresh: bool = False) -> bool:
    global _ort_available
    if refresh or _ort_available is None or _ort_available is False:
        if refresh:
            importlib.invalidate_caches()
        _ort_available = importlib.util.find_spec("onnxruntime") is not None
    return _ort_available


def nr_model_path(custom_path: str = "") -> Path | None:
    """Single source of truth for locating the GTCRN ``gtcrn_simple.onnx`` model."""
    if custom_path:
        p = Path(custom_path).expanduser()
        if p.is_file():
            return p
    default = NR_BIN_DIR / GTCRN_FILENAME
    return default if default.is_file() else None


def is_nr_installed(custom_path: str = "") -> bool:
    return nr_model_path(custom_path) is not None and has_onnxruntime()


def can_install_nr() -> bool:
    return True


# ---------------------------------------------------------------- shared ONNX session & runtime state
_sess_lock = threading.Lock()
_sess_cache: dict[str, object] = {}
_warming_keys: set[str] = set()


def _get_cached_session(path: Path):
    key = str(path.resolve())
    with _sess_lock:
        return _sess_cache.get(key)


def _is_warming(path: Path) -> bool:
    key = str(path.resolve())
    with _sess_lock:
        return key in _warming_keys


def _load_session(path: Path):
    key = str(path.resolve())
    with _sess_lock:
        cached = _sess_cache.get(key)
        if cached is not None:
            return cached
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        sess = ort.InferenceSession(key, sess_options=opts, providers=["CPUExecutionProvider"])
        # Quick sanity check on model I/O signature
        in_names = {i.name for i in sess.get_inputs()}
        required = {"mix", "conv_cache", "tra_cache", "inter_cache"}
        if not required.issubset(in_names):
            raise RuntimeError(f"Unexpected GTCRN model inputs: {sorted(in_names)}")
        if len(sess.get_outputs()) < 4:
            raise RuntimeError(f"Unexpected GTCRN model outputs: {len(sess.get_outputs())}")
        _sess_cache[key] = sess
        return sess


def _warm_session_async(path: Path) -> None:
    key = str(path.resolve())
    with _sess_lock:
        if key in _sess_cache or key in _warming_keys:
            return
        _warming_keys.add(key)

    def _run() -> None:
        try:
            _load_session(path)
        except Exception as exc:  # noqa: BLE001
            log.warning("GTCRN background model load failed (%s)", exc)
        finally:
            with _sess_lock:
                _warming_keys.discard(key)
            _bump_runtime_gen()

    threading.Thread(target=_run, daemon=True, name="nr-gtcrn-warm").start()


_runtime_lock = threading.Lock()
_runtime_gen = 0
_runtime_cfg: dict[str, object] = {
    "enabled": False,
    "path": "",
    "bandpass": True,
}


def _bump_runtime_gen() -> None:
    global _runtime_gen
    with _runtime_lock:
        _runtime_gen += 1


def sync_runtime(enabled: bool, custom_path: str = "", options: dict | None = None, *, warm: bool = False) -> None:
    """Update the live noise-reducer settings used by active scanner slots & waterfall taps."""
    global _runtime_gen
    opts = options or {}
    bandpass = bool(opts.get("bandpass", True))
    clean_path = str(custom_path or "").strip()
    with _runtime_lock:
        _runtime_cfg["enabled"] = bool(enabled)
        _runtime_cfg["path"] = clean_path
        _runtime_cfg["bandpass"] = bandpass
        _runtime_gen += 1
    if warm and enabled:
        model = nr_model_path(clean_path)
        if model is not None and has_onnxruntime():
            _warm_session_async(model)


def _runtime_snapshot() -> tuple[int, bool, str, bool]:
    with _runtime_lock:
        return (
            _runtime_gen,
            bool(_runtime_cfg["enabled"]),
            str(_runtime_cfg["path"]),
            bool(_runtime_cfg["bandpass"]),
        )


def perceptual_dry_mix(strength: float) -> float:
    """Map UI strength [0, 1] to dry bleed ratio so 75-85% stays clean (-26 to -31 dB)
    and 100% is pure neural output (0.0 dry bleed, zero hiss leakage)."""
    s = float(np.clip(strength, 0.0, 1.0))
    if s >= 0.99:
        return 0.0
    if s <= 0.0:
        return 1.0
    return float((1.0 - s) ** 2.2)


# ---------------------------------------------------------------- streaming GTCRN reducer
class GtcrnNoiseReducer:
    """Streaming GTCRN neural noise reducer with the same interface as ``NoiseReducer``."""

    def __init__(self, sample_rate: int, session, *, bandpass: bool = True) -> None:
        self.sample_rate = int(sample_rate)
        self._sess = session
        self._bandpass = bool(bandpass)
        nyq = self.sample_rate / 2.0
        lo = min(max(_VOICE_BP_LOW_HZ / nyq, 0.005), 0.45)
        hi = min(max(_VOICE_BP_HIGH_HZ / nyq, lo + 0.05), 0.95)
        self._bp_sos = butter(4, [lo, hi], btype="bandpass", output="sos")
        self._up: StreamResampler | None = None
        self._down: StreamResampler | None = None
        self.reset()

    def set_params(self, *, bandpass: bool) -> None:
        new_bp = bool(bandpass)
        if new_bp and not self._bandpass:
            self._bp_zi = np.zeros((self._bp_sos.shape[0], 2), dtype=np.float64)
        self._bandpass = new_bp

    def reset(self) -> None:
        self._bp_zi = np.zeros((self._bp_sos.shape[0], 2), dtype=np.float64)
        self._up = StreamResampler(self.sample_rate, GTCRN_RATE) if self.sample_rate != GTCRN_RATE else None
        self._down = StreamResampler(GTCRN_RATE, self.sample_rate) if self.sample_rate != GTCRN_RATE else None
        self._in16 = np.zeros(0, dtype=np.float32)
        self._ola = np.zeros(_N_FFT, dtype=np.float32)
        self._mix = np.empty((1, 257, 1, 2), dtype=np.float32)
        self._conv_cache = np.zeros((2, 1, 16, 16, 33), dtype=np.float32)
        self._tra_cache = np.zeros((2, 3, 1, 1, 16), dtype=np.float32)
        self._inter_cache = np.zeros((2, 1, 33, 16), dtype=np.float32)

    def process(self, audio: np.ndarray, strength: float = 1.0) -> np.ndarray:
        if audio.size == 0:
            return np.zeros(0, dtype=np.float32)
        x = np.nan_to_num(np.asarray(audio, dtype=np.float32), nan=0.0, posinf=0.0, neginf=0.0)
        if self._bandpass:
            x_f64, self._bp_zi = sosfilt(self._bp_sos, x.astype(np.float64), zi=self._bp_zi)
            x = x_f64.astype(np.float32)

        x16 = self._up.process(x).astype(np.float32, copy=False) if self._up is not None else x
        if x16.size == 0:
            return np.zeros(0, dtype=np.float32)

        self._in16 = np.concatenate((self._in16, x16)) if self._in16.size else x16
        n_hops = (self._in16.size - _N_FFT) // _HOP + 1
        if n_hops <= 0:
            return np.zeros(0, dtype=np.float32)

        dry = perceptual_dry_mix(strength)
        wet_w = 1.0 - dry
        out16 = np.empty(n_hops * _HOP, dtype=np.float32)
        buf = self._in16
        ola = self._ola
        mix = self._mix
        conv_c = self._conv_cache
        tra_c = self._tra_cache
        inter_c = self._inter_cache
        sess = self._sess

        for h_idx in range(n_hops):
            off = h_idx * _HOP
            frame = buf[off:off + _HOP + _HOP]
            spec = np.fft.rfft(frame * _WIN_SQRT_HANN)
            mix[0, :, 0, 0] = spec.real
            mix[0, :, 0, 1] = spec.imag
            enh, conv_c, tra_c, inter_c = sess.run(
                None,
                {"mix": mix, "conv_cache": conv_c, "tra_cache": tra_c, "inter_cache": inter_c},
            )
            c_enh = enh[0, :, 0, 0] + 1j * enh[0, :, 0, 1]
            y_frame = np.fft.irfft(c_enh, n=_N_FFT).astype(np.float32) * _WIN_SQRT_HANN
            ola += y_frame
            # Exact 0-sample phase alignment: ola[:_HOP] aligns identically with frame[:_HOP].
            if dry > 0.0:
                out16[off:off + _HOP] = wet_w * ola[:_HOP] + dry * frame[:_HOP]
            else:
                out16[off:off + _HOP] = ola[:_HOP]
            ola[:_HOP] = ola[_HOP:]
            ola[_HOP:] = 0.0

        if not np.all(np.isfinite(out16)):
            log.warning("GTCRN produced non-finite samples; resetting state and passing dry audio")
            dry_fallback = buf[:n_hops * _HOP].copy()
            self.reset()
            y = self._down.process(dry_fallback) if self._down is not None else dry_fallback
            return np.clip(y, -1.0, 1.0).astype(np.float32) if y.size else np.zeros(0, dtype=np.float32)

        self._in16 = buf[n_hops * _HOP:].copy()
        self._conv_cache = conv_c
        self._tra_cache = tra_c
        self._inter_cache = inter_c

        y = self._down.process(out16) if self._down is not None else out16
        if y.size == 0:
            return np.zeros(0, dtype=np.float32)
        return np.clip(y, -1.0, 1.0).astype(np.float32)

    def close(self) -> None:
        pass


class SwitchableNoiseReducer:
    """Drop-in noise reducer for scanner slots and waterfall taps.

    Uses the GTCRN neural add-on whenever it is enabled and installed, and
    switches live (without restarting the scanner) if the user toggles the
    add-on or adjusts its options. Falls back silently to built-in Python
    ``NoiseReducer`` if the model or ``onnxruntime`` is missing or fails to load.
    """

    def __init__(self, sample_rate: int) -> None:
        self.sample_rate = int(sample_rate)
        self._gen = -1
        self._model_key = ""
        self._gtcrn: GtcrnNoiseReducer | None = None
        self._python: NoiseReducer | None = None
        self._sync()

    @property
    def engine_name(self) -> str:
        return "nr_gtcrn" if self._gtcrn is not None else "builtin"

    def _sync(self) -> None:
        gen, enabled, custom_path, bandpass = _runtime_snapshot()
        if gen == self._gen:
            return
        self._gen = gen
        had_gtcrn = self._gtcrn is not None
        if enabled:
            model = nr_model_path(custom_path)
            if model is not None and has_onnxruntime():
                key = str(model.resolve())
                if self._gtcrn is not None and self._model_key == key:
                    self._gtcrn.set_params(bandpass=bandpass)
                    return
                sess = _get_cached_session(model)
                if sess is None and _is_warming(model):
                    # Background warm-up in progress: keep scan loop unblocked on built-in until ready.
                    pass
                else:
                    try:
                        if sess is None:
                            sess = _load_session(model)
                        self._gtcrn = GtcrnNoiseReducer(self.sample_rate, sess, bandpass=bandpass)
                        self._model_key = key
                        return
                    except Exception as exc:  # noqa: BLE001
                        log.warning("GTCRN noise reducer unavailable (%s); falling back to built-in", exc)
        self._gtcrn = None
        self._model_key = ""
        if self._python is None:
            self._python = NoiseReducer(self.sample_rate)
        elif had_gtcrn:
            self._python.reset()

    def reset(self) -> None:
        self._sync()
        if self._gtcrn is not None:
            self._gtcrn.reset()
        elif self._python is not None:
            self._python.reset()

    def process(self, audio: np.ndarray, strength: float = 1.0) -> np.ndarray:
        self._sync()
        if self._gtcrn is not None:
            try:
                return self._gtcrn.process(audio, strength=strength)
            except Exception as exc:  # noqa: BLE001 - neural inference error must never crash the scanner
                log.warning("GTCRN inference failed (%s); falling back to built-in noise reduction", exc)
                self._gtcrn = None
                self._model_key = ""
                if self._python is None:
                    self._python = NoiseReducer(self.sample_rate)
                else:
                    self._python.reset()
        if self._python is None:
            self._python = NoiseReducer(self.sample_rate)
        return self._python.process(audio, strength=strength)

    def close(self) -> None:
        self._gtcrn = None


def make_noise_reducer(sample_rate: int) -> SwitchableNoiseReducer:
    return SwitchableNoiseReducer(sample_rate)


# ---------------------------------------------------------------- installer (523 KB ONNX + onnxruntime)
_install_lock = threading.Lock()
_install_state = {"running": False, "log": [], "error": "", "hint": ""}


def install_state() -> dict:
    with _install_lock:
        return {**_install_state, "log": list(_install_state["log"][-12:])}


def start_install() -> None:
    with _install_lock:
        if _install_state["running"]:
            return
        _install_state.update(running=True, log=[], error="", hint="")
    threading.Thread(target=_install_thread, daemon=True, name="nr-gtcrn-install").start()


def uninstall_nr() -> None:
    with _install_lock:
        if _install_state["running"]:
            raise RuntimeError(tr("Installation is in progress - wait for it to finish."))
        _install_state.update(log=[], error="", hint="")
    shutil.rmtree(NR_BIN_DIR, ignore_errors=True)
    with _sess_lock:
        _sess_cache.clear()
    _bump_runtime_gen()


def _say(line: str) -> None:
    with _install_lock:
        _install_state["log"].append(line)


def _install_onnxruntime() -> None:
    """Install onnxruntime into the right environment (PyInstaller ADDONS_DIR,
    existing VENV_PYTHON, active interpreter, or PEP-668 VENV_DIR fallback)."""
    pkg_args = ["--only-binary=:all:", "--disable-pip-version-check", "onnxruntime"]
    if getattr(sys, "frozen", False):
        if _REMOVE_MARKER.exists():
            raise RuntimeError(tr("Restart FalconSDR to finish removing packages, then install again."))
        enable_addons()
        ok, out = _run_streamed([sys.executable, "--pip", "install", "--target", str(ADDONS_DIR), *pkg_args], _say)
        if not ok:
            raise RuntimeError(tr("Could not install onnxruntime automatically."))
        if not has_onnxruntime(refresh=True):
            raise RuntimeError("onnxruntime installed but still not importable")
        return

    def pip_with(python_exe: str) -> tuple[bool, str]:
        return _run_streamed([python_exe, "-m", "pip", "install", *pkg_args], _say)

    if VENV_PYTHON.exists():
        ok, _ = pip_with(str(VENV_PYTHON))
        if not ok:
            with _install_lock:
                _install_state["hint"] = f"{VENV_PYTHON} -m pip install onnxruntime"
            raise RuntimeError(tr("Could not install onnxruntime automatically."))
        if Path(sys.prefix).resolve() != VENV_DIR.resolve():
            _say("Installed into FalconSDR venv — restart FalconSDR to activate.")
        elif not has_onnxruntime(refresh=True):
            raise RuntimeError("onnxruntime installed but still not importable")
        return

    ok, output = pip_with(sys.executable)
    if ok:
        if not has_onnxruntime(refresh=True):
            raise RuntimeError("onnxruntime installed but still not importable")
        return
    if _EXTERNALLY_MANAGED_MARKER not in output:
        with _install_lock:
            _install_state["hint"] = f"{sys.executable} -m pip install onnxruntime"
        raise RuntimeError(tr("Could not install onnxruntime automatically."))

    _say("System Python is externally managed (PEP 668) — creating FalconSDR venv…")
    ok, _ = _run_streamed([sys.executable, "-m", "venv", "--system-site-packages", str(VENV_DIR)], _say)
    if not ok:
        shutil.rmtree(VENV_DIR, ignore_errors=True)
        with _install_lock:
            _install_state["hint"] = "sudo apt install python3-venv"
        raise RuntimeError(tr("Could not create a Python virtual environment for onnxruntime."))
    ok, _ = pip_with(str(VENV_PYTHON))
    if not ok:
        with _install_lock:
            _install_state["hint"] = f"{VENV_PYTHON} -m pip install onnxruntime"
        raise RuntimeError(tr("Could not install onnxruntime automatically."))
    _say("Installed into FalconSDR venv — restart FalconSDR to activate.")


def _install_thread() -> None:
    try:
        # 1. Ensure onnxruntime is installed in the active Python environment
        if not has_onnxruntime(refresh=True):
            _say("Installing onnxruntime…")
            _install_onnxruntime()

        # 2. Download pinned GTCRN ONNX model (523 KB) and verify SHA-256
        NR_BIN_DIR.mkdir(parents=True, exist_ok=True)
        dest = NR_BIN_DIR / GTCRN_FILENAME
        tmp = dest.with_suffix(".onnx.tmp")
        _say("Downloading GTCRN model (523 KB)…")
        digest = hashlib.sha256()
        try:
            with _urlopen(GTCRN_MODEL_URL) as resp, open(tmp, "wb") as out:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    digest.update(chunk)
                    out.write(chunk)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        if digest.hexdigest() != GTCRN_MODEL_SHA256:
            tmp.unlink(missing_ok=True)
            raise RuntimeError("GTCRN model checksum mismatch — not installed")
        os.replace(tmp, dest)

        # 3. Verify streaming inference works (when onnxruntime is already importable in this process)
        if has_onnxruntime(refresh=True):
            _say("Running self-test…")
            try:
                sess = _load_session(dest)
                red = GtcrnNoiseReducer(12_500, sess, bandpass=True)
                probe = red.process(np.zeros(1024, dtype=np.float32), strength=1.0)
                if not np.all(np.isfinite(probe)):
                    raise RuntimeError("GTCRN self-test produced non-finite output")
            except Exception:
                dest.unlink(missing_ok=True)
                with _sess_lock:
                    _sess_cache.pop(str(dest.resolve()), None)
                raise

        _bump_runtime_gen()
        _say("Done.")
    except Exception as exc:  # noqa: BLE001
        with _install_lock:
            _install_state["error"] = str(exc)
    finally:
        with _install_lock:
            _install_state["running"] = False
