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
import subprocess
import sys
import threading
from pathlib import Path

import numpy as np
from scipy.signal import butter, sosfilt

from ..audio_transcode import NO_WINDOW, system_env
from ..digital_voice import _urlopen
from ..dsp import NoiseReducer, StreamResampler
from ..i18n import tr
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


def has_onnxruntime() -> bool:
    importlib.invalidate_caches()
    return importlib.util.find_spec("onnxruntime") is not None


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
        _sess_cache[key] = sess
        return sess


_runtime_lock = threading.Lock()
_runtime_gen = 0
_runtime_cfg: dict[str, object] = {
    "enabled": False,
    "path": "",
    "bandpass": True,
}


def sync_runtime(enabled: bool, custom_path: str = "", options: dict | None = None) -> None:
    """Update the live noise-reducer settings used by active scanner slots & waterfall taps."""
    global _runtime_gen
    opts = options or {}
    bandpass = bool(opts.get("bandpass", True))
    with _runtime_lock:
        _runtime_cfg["enabled"] = bool(enabled)
        _runtime_cfg["path"] = str(custom_path or "").strip()
        _runtime_cfg["bandpass"] = bandpass
        _runtime_gen += 1


def _runtime_snapshot() -> tuple[int, bool, str, bool]:
    with _runtime_lock:
        return (
            _runtime_gen,
            bool(_runtime_cfg["enabled"]),
            str(_runtime_cfg["path"]),
            bool(_runtime_cfg["bandpass"]),
        )


def active_backend_name() -> str:
    _, enabled, custom_path, _ = _runtime_snapshot()
    if enabled and is_nr_installed(custom_path):
        return "nr_gtcrn"
    return "builtin"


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
        self._bandpass = bool(bandpass)

    def reset(self) -> None:
        self._bp_zi = np.zeros((self._bp_sos.shape[0], 2), dtype=np.float64)
        self._up = StreamResampler(self.sample_rate, GTCRN_RATE) if self.sample_rate != GTCRN_RATE else None
        self._down = StreamResampler(GTCRN_RATE, self.sample_rate) if self.sample_rate != GTCRN_RATE else None
        self._in16 = np.zeros(0, dtype=np.float32)
        self._ola = np.zeros(_N_FFT, dtype=np.float32)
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
        conv_c = self._conv_cache
        tra_c = self._tra_cache
        inter_c = self._inter_cache
        sess = self._sess

        for h_idx in range(n_hops):
            off = h_idx * _HOP
            frame = buf[off:off + _N_FFT]
            spec = np.fft.rfft(frame * _WIN_SQRT_HANN)
            mix = np.empty((1, 257, 1, 2), dtype=np.float32)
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

    def _sync(self) -> None:
        gen, enabled, custom_path, bandpass = _runtime_snapshot()
        if gen == self._gen:
            return
        self._gen = gen
        if enabled:
            model = nr_model_path(custom_path)
            if model is not None and has_onnxruntime():
                key = str(model.resolve())
                if self._gtcrn is not None and self._model_key == key:
                    self._gtcrn.set_params(bandpass=bandpass)
                    return
                try:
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

    def reset(self) -> None:
        self._sync()
        if self._gtcrn is not None:
            self._gtcrn.reset()
        elif self._python is not None:
            self._python.reset()

    def process(self, audio: np.ndarray, strength: float = 1.0) -> np.ndarray:
        self._sync()
        if self._gtcrn is not None:
            return self._gtcrn.process(audio, strength=strength)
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
    with _runtime_lock:
        enabled = bool(_runtime_cfg["enabled"])
        path = str(_runtime_cfg["path"])
        opts = {"bandpass": _runtime_cfg["bandpass"]}
    sync_runtime(enabled, path, opts)


def _say(line: str) -> None:
    with _install_lock:
        _install_state["log"].append(line)


def _install_thread() -> None:
    try:
        # 1. Ensure onnxruntime is installed in the active Python environment
        if not has_onnxruntime():
            _say("Installing onnxruntime…")
            cmd = [
                sys.executable, "-m", "pip", "install",
                "--only-binary=:all:", "--disable-pip-version-check", "onnxruntime",
            ]
            if os.name == "posix" and shutil.which("nice"):
                cmd = ["nice", "-n", "15", *cmd]
            proc = subprocess.run(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                env=system_env(), creationflags=NO_WINDOW,
            )
            if proc.returncode != 0:
                out = proc.stdout.decode("utf-8", "replace").strip()
                for line in out.splitlines()[-6:]:
                    _say(line)
                with _install_lock:
                    _install_state["hint"] = f"{sys.executable} -m pip install onnxruntime"
                raise RuntimeError(tr("Could not install onnxruntime automatically."))
            if not has_onnxruntime():
                raise RuntimeError("onnxruntime installed but still not importable")

        # 2. Download pinned GTCRN ONNX model (523 KB) and verify SHA-256
        NR_BIN_DIR.mkdir(parents=True, exist_ok=True)
        dest = NR_BIN_DIR / GTCRN_FILENAME
        tmp = dest.with_suffix(".onnx.tmp")
        _say("Downloading GTCRN model (523 KB)…")
        digest = hashlib.sha256()
        with _urlopen(GTCRN_MODEL_URL) as resp, open(tmp, "wb") as out:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                digest.update(chunk)
                out.write(chunk)
        if digest.hexdigest() != GTCRN_MODEL_SHA256:
            tmp.unlink(missing_ok=True)
            raise RuntimeError("GTCRN model checksum mismatch — not installed")
        os.replace(tmp, dest)

        # 3. Verify streaming inference works
        _say("Running self-test…")
        sess = _load_session(dest)
        red = GtcrnNoiseReducer(12_500, sess, bandpass=True)
        probe = red.process(np.zeros(1024, dtype=np.float32), strength=1.0)
        if not np.all(np.isfinite(probe)):
            raise RuntimeError("GTCRN self-test produced non-finite output")

        # Notify live slots if already enabled
        with _runtime_lock:
            enabled = bool(_runtime_cfg["enabled"])
            path = str(_runtime_cfg["path"])
            opts = {"bandpass": _runtime_cfg["bandpass"]}
        sync_runtime(enabled, path, opts)
        _say("Done.")
    except Exception as exc:  # noqa: BLE001
        with _install_lock:
            _install_state["error"] = str(exc)
    finally:
        with _install_lock:
            _install_state["running"] = False
