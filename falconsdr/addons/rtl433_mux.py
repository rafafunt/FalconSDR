"""Multi-channel IQ channelizer for rtl_433.

When several chosen frequencies fit inside one SDR capture window (for example
868.3 MHz and 868.95 MHz, 650 kHz apart inside a 2.4 MS/s capture), FalconSDR
opens the receiver once via ``AcquisitionThread``, digitally shifts, filters and
decimates each channel to baseband (DDC), and pipes clean CS16 IQ to one
``rtl_433 -r cs16:-`` process per channel simultaneously.

Distant windows (e.g. 433.92 MHz vs 868.3+868.95 MHz) hop on ``hop_s``, just
like the main scanner. Single-frequency or all-distant setups keep running
``rtl_433`` directly with zero extra CPU overhead.
"""
from __future__ import annotations

import math
import os
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable

import numpy as np
from scipy.signal import firwin, lfilter, lfilter_zi, resample_poly

from ..audio_transcode import NO_WINDOW
from ..sdr_backend import AcquisitionThread, open_real_backend
from .external import tool_env

DEFAULT_CAPTURE_RATE_HZ = 2_400_000
_USABLE_SPAN_FRACTION = 0.75         # keep channels >= 300 kHz from +-Nyquist edges at 2.4 MS/s
_DC_AVOID_HZ = 60_000                # avoid placing a channel on the tuner's DC spike
_DC_NUDGE_HZ = 100_000
_CHUNK_SIZE = 65_536                 # ~27.3 ms per block at 2.4 MS/s
_FILTER_TAPS = 47


@dataclass(frozen=True)
class CaptureWindow:
    """One SDR tuner position covering one or more rtl_433 channel frequencies."""
    center_hz: int
    freqs_hz: tuple[int, ...]


def plan_rtl433_windows(freqs_mhz: list[float], capture_rate_hz: float = DEFAULT_CAPTURE_RATE_HZ) -> list[CaptureWindow]:
    """Group frequencies greedily into the fewest SDR capture windows."""
    unique_hz = sorted({int(round(f * 1_000_000)) for f in freqs_mhz if f > 0})
    if not unique_hz:
        return []
    max_span = int(capture_rate_hz * _USABLE_SPAN_FRACTION)
    windows: list[CaptureWindow] = []
    i = 0
    while i < len(unique_hz):
        start = unique_hz[i]
        group = [start]
        j = i + 1
        while j < len(unique_hz) and unique_hz[j] - start <= max_span:
            group.append(unique_hz[j])
            j += 1
        if len(group) == 1:
            center = start + _DC_NUDGE_HZ
        else:
            center = (group[0] + group[-1]) // 2
            if any(abs(f - center) < _DC_AVOID_HZ for f in group):
                # Nudge off DC only if edges remain comfortably inside usable span.
                half_limit = int(capture_rate_hz * 0.42)
                for shift in (_DC_NUDGE_HZ, -_DC_NUDGE_HZ):
                    cand = center + shift
                    if all(abs(f - cand) <= half_limit for f in group) and all(abs(f - cand) >= _DC_AVOID_HZ for f in group):
                        center = cand
                        break
        windows.append(CaptureWindow(center_hz=center, freqs_hz=tuple(group)))
        i = j
    return windows


def should_use_mux(freqs_mhz: list[float], capture_rate_hz: float = DEFAULT_CAPTURE_RATE_HZ) -> bool:
    """Only engage the IQ channelizer when >= 2 frequencies actually share a capture window."""
    if len(freqs_mhz) < 2:
        return False
    return any(len(w.freqs_hz) >= 2 for w in plan_rtl433_windows(freqs_mhz, capture_rate_hz))


def channel_decimation(freq_hz: int, capture_rate_hz: int, explicit_rate: str = "") -> tuple[int, int]:
    """Choose an integer decimation factor and output sample rate (Hz) for one rtl_433 channel."""
    want_wide = (
        abs(freq_hz - 868_950_000) < 50_000
        or freq_hz >= 800_000_000
        or explicit_rate in ("1000k", "1200k", "2048k")
    )
    target = 1_200_000 if want_wide else 300_000
    if explicit_rate == "250k":
        target = 250_000
    decim = max(1, int(round(capture_rate_hz / target)))
    # Prefer an exact divisor of capture_rate_hz so rtl_433 gets an exact integer rate.
    while decim > 1 and capture_rate_hz % decim != 0:
        decim -= 1
    return decim, capture_rate_hz // decim


class ChannelDDC:
    """Stateful digital down-converter: continuous-phase LO mix -> FIR lowpass -> decimate -> CS16 bytes."""

    def __init__(self, freq_hz: int, center_hz: int, capture_rate_hz: int, decim: int, neighbor_gap_hz: float | None = None):
        self.freq_hz = freq_hz
        self.offset_hz = float(freq_hz - center_hz)
        self.capture_rate_hz = int(capture_rate_hz)
        self.decim = max(1, int(decim))
        self.out_rate_hz = self.capture_rate_hz // self.decim
        # Passband wide enough for wM-Bus (100 kbps FSK) and 868 MHz sensors, while rejecting neighbours > 60 dB.
        max_bw = min(0.42 * self.out_rate_hz, 240_000.0)
        cutoff = max_bw if neighbor_gap_hz is None else min(max_bw, max(40_000.0, neighbor_gap_hz * 0.35))
        norm = min(0.95, max(0.01, cutoff / (self.capture_rate_hz / 2.0)))
        self._taps = firwin(_FILTER_TAPS, norm, window="hamming").astype(np.float32)
        self._zi_template = lfilter_zi(self._taps, 1.0).astype(np.complex64) * 0.0
        self._zi = self._zi_template.copy()
        self._phase = 0.0
        self._decim_rem = 0

    def reset(self) -> None:
        self._zi = self._zi_template.copy()
        self._phase = 0.0
        self._decim_rem = 0

    def process(self, iq: np.ndarray) -> np.ndarray:
        """Mix to baseband, lowpass-filter and decimate one complex64 IQ chunk."""
        n = iq.size
        if n == 0:
            return np.empty(0, dtype=np.complex64)
        if self.offset_hz != 0.0:
            step = -2.0 * np.pi * self.offset_hz / self.capture_rate_hz
            phases = (self._phase + step * np.arange(n, dtype=np.float64)).astype(np.float32)
            self._phase = float((self._phase + step * n) % (2.0 * np.pi))
            mixed = iq * np.exp(1j * phases)
        else:
            mixed = iq
        filtered, self._zi = lfilter(self._taps, 1.0, mixed, zi=self._zi)
        if self.decim == 1:
            return filtered.astype(np.complex64, copy=False)
        out = filtered[self._decim_rem::self.decim]
        self._decim_rem = (self._decim_rem - n) % self.decim
        return out.astype(np.complex64, copy=False)

    def process_cs16(self, iq: np.ndarray) -> bytes:
        """Process one IQ chunk and encode as interleaved little-endian int16 (rtl_433 ``cs16:-``)."""
        out = np.ascontiguousarray(self.process(iq), dtype=np.complex64)
        if out.size == 0:
            return b""
        return np.clip(out.view(np.float32) * 32767.0, -32768.0, 32767.0).astype("<i2").tobytes()


class Rtl433MuxRunner:
    """ExternalRunner-compatible runner that feeds several rtl_433 processes from one SDR via DDC."""

    def __init__(
        self,
        program: str,
        device: dict,
        freqs_mhz: list[float],
        *,
        hop_s: int = 30,
        gain: str | float = "",
        ppm: int = 0,
        explicit_rate: str = "",
        child_flags: list[str] | None = None,
        on_line: Callable[[str], None],
        on_exit: Callable[[int], None],
        capture_rate_hz: int = DEFAULT_CAPTURE_RATE_HZ,
    ):
        self.program = program
        self._device = dict(device)
        self._freqs_mhz = list(freqs_mhz)
        self._capture_rate_hz = int(capture_rate_hz)
        self.windows = plan_rtl433_windows(self._freqs_mhz, self._capture_rate_hz)
        self._hop_s = max(1, int(hop_s))
        self._gain = gain
        self._ppm = int(ppm)
        self._explicit_rate = explicit_rate
        self._child_flags = list(child_flags or [])
        self._on_line = on_line
        self._on_exit = on_exit

        self._stop_evt = threading.Event()
        self._stopping = False
        self._stderr_lock = threading.Lock()
        self.stderr_tail: deque[str] = deque(maxlen=40)
        self._procs: dict[int, subprocess.Popen] = {}
        self._ddcs: dict[int, ChannelDDC] = {}
        self._thread: threading.Thread | None = None
        self._acq: AcquisitionThread | None = None
        self._cur_win_idx = 0
        self._switched_at = 0.0
        self._exited = False
        self._exit_lock = threading.Lock()

    def live_tuning(self) -> dict:
        """Currently tuned capture window and active channel frequencies (for the Listen UI)."""
        if not self.windows:
            return {"active_freqs_hz": [], "all_freqs_hz": [], "center_hz": 0, "window_index": 0, "window_count": 0, "hop_s": self._hop_s, "next_hop_in_s": 0}
        idx = self._cur_win_idx % len(self.windows)
        win = self.windows[idx]
        all_f = [f for w in self.windows for f in w.freqs_hz]
        rem = max(0, int(round(self._hop_s - (time.monotonic() - self._switched_at)))) if len(self.windows) > 1 and self._switched_at else 0
        return {
            "active_freqs_hz": list(win.freqs_hz),
            "all_freqs_hz": all_f,
            "center_hz": win.center_hz,
            "window_index": idx,
            "window_count": len(self.windows),
            "hop_s": self._hop_s,
            "next_hop_in_s": rem,
        }

    def stderr_lines(self) -> list[str]:
        with self._stderr_lock:
            return list(self.stderr_tail)

    def _note_err(self, line: str) -> None:
        line = line.rstrip()
        if line:
            with self._stderr_lock:
                self.stderr_tail.append(line)

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="rtl433-mux", daemon=True)
        self._thread.start()

    def _finish(self, code: int) -> None:
        with self._exit_lock:
            if self._exited:
                return
            self._exited = True
        self._on_exit(0 if self._stopping else code)

    def _spawn_children(self) -> None:
        kwargs = {"creationflags": NO_WINDOW} if sys.platform == "win32" else {"start_new_session": True}
        for win in self.windows:
            for f in win.freqs_hz:
                others = [abs(x - f) for x in win.freqs_hz if x != f]
                gap = min(others) if others else None
                decim, out_rate = channel_decimation(f, self._capture_rate_hz, self._explicit_rate)
                self._ddcs[f] = ChannelDDC(f, win.center_hz, self._capture_rate_hz, decim, neighbor_gap_hz=gap)
                argv = [
                    self.program, "-F", "json", "-F", "log",
                    "-s", str(out_rate), "-f", str(f), "-r", "cs16:-",
                    *self._child_flags,
                ]
                proc = subprocess.Popen(
                    argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    env=tool_env(), **kwargs,
                )
                self._procs[f] = proc
                threading.Thread(target=self._read_stdout, args=(proc, f), name=f"rtl433-out-{f}", daemon=True).start()
                threading.Thread(target=self._read_stderr, args=(proc,), name=f"rtl433-err-{f}", daemon=True).start()

    def _read_stdout(self, proc: subprocess.Popen, freq_hz: int) -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.decode("utf-8", errors="replace").strip()
            if line:
                try:
                    self._on_line(line, freq_hz)
                except TypeError:
                    self._on_line(line)
                except Exception:  # noqa: BLE001
                    pass
        proc.stdout.close()

    def _read_stderr(self, proc: subprocess.Popen) -> None:
        assert proc.stderr is not None
        for raw in proc.stderr:
            self._note_err(raw.decode("utf-8", errors="replace"))
        proc.stderr.close()

    def _close_children(self) -> None:
        procs = list(self._procs.values())
        self._procs.clear()
        for proc in procs:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except OSError:
                pass
        for proc in procs:
            if proc.poll() is None:
                if os.name != "nt":
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except OSError:
                        proc.terminate()
                else:
                    proc.terminate()
        for proc in procs:
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                if os.name != "nt":
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        proc.kill()
                else:
                    proc.kill()
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    pass

    def _tuned_center(self, center_hz: int) -> float:
        return float(center_hz) * (1.0 + self._ppm * 1e-6)

    def _run(self) -> None:
        code = 0
        try:
            driver = str(self._device.get("driver", "auto"))
            device_args = str(self._device.get("device_args", ""))
            gain_mode = "manual" if self._gain != "" else "auto"
            gain_db = float(self._gain) if self._gain != "" else 30.0
            backend = open_real_backend(
                driver, device_args, float(self._capture_rate_hz), gain_mode, gain_db,
                bias_tee=bool(self._device.get("bias_tee", False)),
                async_read=bool(self._device.get("async_read", True)),
                antenna=str(self._device.get("antenna", "")),
            )
            # Some hardware snaps to fixed rates (Airspy R2: 2.5 MS/s, Mini: 3 MS/s, HF+: 768 kHz):
            # re-plan DDC windows and child decimation against the actual rate the hardware opened with.
            actual_rate = int(round(backend.sample_rate))
            if actual_rate > 0 and actual_rate != self._capture_rate_hz:
                self._capture_rate_hz = actual_rate
                self.windows = plan_rtl433_windows(self._freqs_mhz, self._capture_rate_hz)
            self._acq = AcquisitionThread(backend, chunk_size=_CHUNK_SIZE, max_queued=64)
            self._spawn_children()

            win_idx = 0
            cur_win = self.windows[win_idx]
            self._cur_win_idx = win_idx
            self._acq.set_frequency(self._tuned_center(cur_win.center_hz))
            switched_at = time.monotonic()
            self._switched_at = switched_at

            while not self._stop_evt.is_set():
                if len(self.windows) > 1 and time.monotonic() - switched_at >= self._hop_s:
                    win_idx = (win_idx + 1) % len(self.windows)
                    cur_win = self.windows[win_idx]
                    self._cur_win_idx = win_idx
                    for f in cur_win.freqs_hz:
                        self._ddcs[f].reset()
                    self._acq.set_frequency(self._tuned_center(cur_win.center_hz))
                    switched_at = time.monotonic()
                    self._switched_at = switched_at
                iq = self._acq.read(_CHUNK_SIZE)
                if iq.size == 0:
                    continue
                for f in cur_win.freqs_hz:
                    proc = self._procs.get(f)
                    if proc is None or proc.poll() is not None or proc.stdin is None:
                        code = proc.returncode if proc is not None and proc.returncode else 1
                        self._note_err(f"rtl_433 channel {f / 1e6:g} MHz exited (code {code})")
                        self._stop_evt.set()
                        break
                    raw = self._ddcs[f].process_cs16(iq)
                    if raw:
                        try:
                            proc.stdin.write(raw)
                            proc.stdin.flush()
                        except (BrokenPipeError, OSError):
                            code = 1
                            self._note_err(f"rtl_433 channel {f / 1e6:g} MHz pipe closed")
                            self._stop_evt.set()
                            break
        except Exception as exc:  # noqa: BLE001
            self._note_err(str(exc))
            code = 1
        finally:
            if self._acq is not None:
                try:
                    self._acq.close()
                except Exception:  # noqa: BLE001
                    pass
                self._acq = None
            self._close_children()
            self._finish(code)

    def stop(self, timeout: float = 5.0) -> None:
        self._stopping = True
        self._stop_evt.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._close_children()


class Vdl2PipeRunner:
    """ExternalRunner-compatible runner that feeds ``dumpvdl2 --iq-file -`` from any FalconSDR backend.

    Lets VDL2 run on HackRF, Airspy, SDRplay, BladeRF, PlutoSDR, HydraSDR, rtl_tcp, SpyServer and SoapySDR
    without needing dumpvdl2 compiled against each hardware SDK.
    """

    _BASE_RATE_HZ = 105_000   # VDL2 symbol rate (10,500) * 10 samples/symbol

    def __init__(
        self,
        program: str,
        device: dict,
        freqs_hz: list[int],
        *,
        gain: str | float = "",
        ppm: int = 0,
        extra_args: list[str] | None = None,
        on_line: Callable[[str], None],
        on_exit: Callable[[int], None],
    ):
        self.program = program
        self._device = dict(device)
        self._freqs_hz = sorted({int(f) for f in freqs_hz if int(f) > 0})
        self._gain = gain
        self._ppm = int(ppm)
        self._extra = list(extra_args or [])
        self._on_line = on_line
        self._on_exit = on_exit

        span = (self._freqs_hz[-1] - self._freqs_hz[0]) if len(self._freqs_hz) > 1 else 0
        self._oversample = max(10, int(math.ceil((span + 200_000) / (self._BASE_RATE_HZ * 0.8))))
        self._target_rate_hz = self._BASE_RATE_HZ * self._oversample
        center = (self._freqs_hz[0] + self._freqs_hz[-1]) // 2 if self._freqs_hz else 136_975_000
        if any(abs(f - center) < 25_000 for f in self._freqs_hz):
            center += 50_000   # nudge off DC spike
        self._center_hz = center

        self._stop_evt = threading.Event()
        self._stopping = False
        self._stderr_lock = threading.Lock()
        self.stderr_tail: deque[str] = deque(maxlen=40)
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._acq: AcquisitionThread | None = None
        self._exited = False
        self._exit_lock = threading.Lock()

    def live_tuning(self) -> dict:
        return {
            "active_freqs_hz": list(self._freqs_hz),
            "all_freqs_hz": list(self._freqs_hz),
            "center_hz": self._center_hz,
            "window_index": 0,
            "window_count": 1 if self._freqs_hz else 0,
            "hop_s": 0,
            "next_hop_in_s": 0,
        }

    def stderr_lines(self) -> list[str]:
        with self._stderr_lock:
            return list(self.stderr_tail)

    def _note_err(self, line: str) -> None:
        line = line.rstrip()
        if line:
            with self._stderr_lock:
                self.stderr_tail.append(line)

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="vdl2-pipe", daemon=True)
        self._thread.start()

    def _finish(self, code: int) -> None:
        with self._exit_lock:
            if self._exited:
                return
            self._exited = True
        self._on_exit(0 if self._stopping else code)

    def _close_child(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
        if proc.poll() is None:
            if os.name != "nt":
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except OSError:
                    proc.terminate()
            else:
                proc.terminate()
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            if os.name != "nt":
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
            else:
                proc.kill()
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                pass

    def _run(self) -> None:
        code = 0
        try:
            driver = str(self._device.get("driver", "auto"))
            device_args = str(self._device.get("device_args", ""))
            gain_mode = "manual" if self._gain != "" else "auto"
            gain_db = float(self._gain) if self._gain != "" else 30.0
            backend = open_real_backend(
                driver, device_args, float(self._target_rate_hz), gain_mode, gain_db,
                bias_tee=bool(self._device.get("bias_tee", False)),
                async_read=bool(self._device.get("async_read", True)),
                antenna=str(self._device.get("antenna", "")),
            )
            actual_rate = int(round(backend.sample_rate))
            # If the hardware picked a higher rate (e.g. Airspy R2 2.5 MS/s), choose a matching resample ratio.
            up = max(1, int(round(self._target_rate_hz / 1000)))
            down = max(1, int(round(actual_rate / 1000)))
            g = math.gcd(up, down)
            up, down = up // g, down // g
            need_resample = abs(actual_rate - self._target_rate_hz) > 500

            self._acq = AcquisitionThread(backend, chunk_size=_CHUNK_SIZE, max_queued=64)
            self._acq.set_frequency(float(self._center_hz) * (1.0 + self._ppm * 1e-6))

            argv = [
                self.program, "--output", "decoded:json:file:path=-",
                "--iq-file", "-", "--sample-format", "S16_LE",
                "--oversample", str(self._oversample),
                "--centerfreq", str(self._center_hz),
                *self._extra,
                *[str(f) for f in self._freqs_hz],
            ]
            kwargs = {"creationflags": NO_WINDOW} if sys.platform == "win32" else {"start_new_session": True}
            proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    env=tool_env(), **kwargs)
            self._proc = proc
            threading.Thread(target=self._read_stdout, args=(proc,), name="vdl2-pipe-out", daemon=True).start()
            threading.Thread(target=self._read_stderr, args=(proc,), name="vdl2-pipe-err", daemon=True).start()

            while not self._stop_evt.is_set():
                if proc.poll() is not None or proc.stdin is None:
                    code = proc.returncode or 1
                    self._note_err(f"dumpvdl2 exited (code {code})")
                    break
                iq = self._acq.read(_CHUNK_SIZE)
                if iq.size == 0:
                    continue
                if need_resample:
                    iq = resample_poly(iq, up, down).astype(np.complex64, copy=False)
                iq = np.ascontiguousarray(iq, dtype=np.complex64)
                raw = np.clip(iq.view(np.float32) * 32767.0, -32768.0, 32767.0).astype("<i2").tobytes()
                try:
                    proc.stdin.write(raw)
                    proc.stdin.flush()
                except (BrokenPipeError, OSError):
                    code = 1
                    self._note_err("dumpvdl2 IQ pipe closed")
                    break
        except Exception as exc:  # noqa: BLE001
            self._note_err(str(exc))
            code = 1
        finally:
            if self._acq is not None:
                try:
                    self._acq.close()
                except Exception:  # noqa: BLE001
                    pass
                self._acq = None
            self._close_child()
            self._finish(code)

    def _read_stdout(self, proc: subprocess.Popen) -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.decode("utf-8", errors="replace").strip()
            if line:
                try:
                    self._on_line(line)
                except Exception:  # noqa: BLE001
                    pass
        proc.stdout.close()

    def _read_stderr(self, proc: subprocess.Popen) -> None:
        assert proc.stderr is not None
        for raw in proc.stderr:
            self._note_err(raw.decode("utf-8", errors="replace"))
        proc.stderr.close()

    def stop(self, timeout: float = 5.0) -> None:
        self._stopping = True
        self._stop_evt.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._close_child()
