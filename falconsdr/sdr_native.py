"""Experimental native SDR backends loaded with ctypes (no SoapySDR required).

All supported libraries are GPL-3.0-compatible:
- libhackrf, libairspy, libairspyhf, libhydrasdr: BSD-3-Clause
- libbladeRF, libiio (0.x): LGPL-2.1

Only libhackrf and libairspy are bundled unconditionally in release builds (with full licence notices);
the other libraries are loaded dynamically when installed by the user (or via distro packages / Homebrew /
vendor installers / next to the executable / FALCONSDR_LIB* env vars).
"""
from __future__ import annotations

import ctypes
import ctypes.util
import json
import os
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

import numpy as np

from .sdr_backend import SdrBackend, SoapyBackend

HACKRF_NATIVE_DRIVER = "hackrf_native"
AIRSPY_NATIVE_DRIVER = "airspy_native"
AIRSPYHF_NATIVE_DRIVER = "airspyhf_native"
HYDRASDR_NATIVE_DRIVER = "hydrasdr_native"
BLADERF_NATIVE_DRIVER = "bladerf_native"
PLUTOSDR_NATIVE_DRIVER = "plutosdr_native"

_HACKRF_SAMPLE_RATES_HZ = (2_000_000.0, 20_000_000.0)   # what the board is specified for
_HACKRF_GAIN_RANGE_DB = (0.0, 116.0)                    # LNA 40 + VGA 62 + AMP 14, nominal
_AIRSPY_GAIN_RANGE_DB = (0.0, 21.0)                     # the library's linearity/sensitivity index
_AIRSPYHF_GAIN_RANGE_DB = (0.0, 54.0)                   # 0..48 dB inverse att (6 dB steps) + 6 dB LNA
_HYDRASDR_GAIN_RANGE_DB = (0.0, 21.0)                   # same 0..21 sensitivity index as Airspy
_BLADERF_GAIN_RANGE_DB = (0.0, 60.0)                    # nominal overall RX gain range
_PLUTOSDR_GAIN_RANGE_DB = (0.0, 73.0)                   # AD9361 hardwaregain range
_SETTLE_S = 0.003                                       # the PLLs after hackrf_set_freq() returns


def _load_cdll(name: str) -> ctypes.CDLL:
    """Load a shared library, adding its parent folder to Windows' DLL search path when needed (Python 3.8+)."""
    add_dir = getattr(os, "add_dll_directory", None)
    if sys.platform == "win32" and add_dir is not None:
        p = Path(name)
        if p.is_absolute() and p.parent.is_dir():
            with add_dir(str(p.parent)):
                return ctypes.CDLL(name)
    return ctypes.CDLL(name)


def _find_library(names: tuple[str, ...], env: str, find_name: str, extra_paths: tuple[str, ...] = ()) -> ctypes.CDLL | None:
    candidates: list[str] = []
    if os.environ.get(env):
        candidates.append(os.environ[env])
    folders = [Path(sys.executable).parent, Path(__file__).resolve().parent.parent]
    if getattr(sys, "frozen", False) and getattr(sys, "_MEIPASS", None):
        folders.insert(0, Path(sys._MEIPASS))
    if sys.platform == "darwin":
        # A macOS .app launched from Finder does not inherit Homebrew's lib dirs.
        folders += [Path("/opt/homebrew/lib"), Path("/usr/local/lib")]
    for folder in folders:
        candidates += [str(folder / n) for n in names if (folder / n).exists()]
    candidates += [p for p in extra_paths if Path(p).exists()]
    candidates += list(names)
    found = ctypes.util.find_library(find_name)
    if found:
        candidates.append(found)
    for name in candidates:
        try:
            return _load_cdll(name)
        except OSError:
            continue
    return None


def _hold_default_usb_context() -> None:
    """Keeps libusb's default context alive for the life of the process.

    libhackrf/libairspy create their own context; SoapySDR's modules and librtlsdr call libusb_init(NULL) and
    libusb_exit(NULL) around every enumeration. With no default context of its own, libusb treats the first context
    created as the implicit default ("API misuse! Using non-default context as implicit default") - and the next
    libusb_exit(NULL) destroys libhackrf's, which still holds the pointer: hackrf_device_list() then crashed the
    whole server in pthread_mutex_lock (reproduced both ways: 4 rounds of SoapySDR + libhackrf crash without this and
    pass with it). Called before a library is initialised, with the libusb that library loaded."""
    for name in ("libusb-1.0.so.0", "libusb-1.0.dll", "libusb-1.0.0.dylib", "libusb-1.0.dylib"):
        try:
            usb = ctypes.CDLL(name)
            usb.libusb_init.argtypes = [ctypes.c_void_p]
            usb.libusb_init(None)
            return
        except (OSError, AttributeError):
            continue


# --------------------------------------------------------------------------------- the stream
class CallbackStream:
    """The bytes a vendor library hands to its callback, given back to read() in the size it asks for.

    The libraries stream by themselves and queue transfers, so after a retune the next few
    transfers still hold the old frequency (measured on SoapySDR: 3.9 blocks, the whole dwell read as
    the previous window). ``begin_retune`` marks the instant the tuner moved; a transfer counts only
    when all of it was produced after that (it arrives when full, so its first byte is one transfer
    older than its arrival), plus one more as margin for a callback delayed by the GIL. Nothing here
    needs hardware, which is the point: the arithmetic is tested with made-up arrival times.
    """

    STALE_MARGIN_CHUNKS = 1

    def __init__(self, bytes_per_sample: int, sample_rate: float, max_buffer_s: float = 2.0, timeout_s: float = 1.0):
        self.bytes_per_sample = bytes_per_sample
        self.sample_rate = sample_rate
        self._max_bytes = int(max_buffer_s * sample_rate * bytes_per_sample)
        self._timeout_s = timeout_s
        self._cond = threading.Condition()
        self._chunks: deque[bytes] = deque()
        self._buffered = 0
        self._error: str | None = None
        self._drop_until = 0.0
        self.received_samples = 0
        self.lost_samples = 0           # our own overflow plus whatever the library reports
        self.stale_samples = 0          # thrown away after a retune - not a loss

    def push(self, data: bytes, now: float) -> None:
        samples = len(data) // self.bytes_per_sample
        seconds = samples / self.sample_rate
        with self._cond:
            if now - seconds * (1 + self.STALE_MARGIN_CHUNKS) < self._drop_until:
                self.stale_samples += samples
                return
            self.received_samples += samples
            self._chunks.append(data)
            self._buffered += len(data)
            while self._buffered > self._max_bytes and len(self._chunks) > 1:
                old = self._chunks.popleft()
                self._buffered -= len(old)
                self.lost_samples += len(old) // self.bytes_per_sample
            self._cond.notify()

    def add_lost(self, samples: int) -> None:
        with self._cond:
            self.lost_samples += max(0, samples)

    def begin_retune(self, at: float) -> None:
        with self._cond:
            self._drop_until = at + _SETTLE_S
            self._chunks.clear()
            self._buffered = 0

    def clear(self) -> None:
        with self._cond:
            self._chunks.clear()
            self._buffered = 0
            self._cond.notify_all()

    def fail(self, message: str) -> None:
        with self._cond:
            self._error = message
            self._cond.notify_all()

    def read(self, num_samples: int) -> np.ndarray:
        """Exactly ``num_samples`` as bytes (a uint8 array), or RuntimeError (gotcha 8)."""
        need = num_samples * self.bytes_per_sample
        out = np.empty(need, dtype=np.uint8)
        got = 0
        deadline = time.monotonic() + self._timeout_s
        with self._cond:
            while got < need:
                if self._error:
                    raise RuntimeError(self._error)
                if not self._chunks:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise RuntimeError(
                            f"SDR stream is delivering too little data ({got // self.bytes_per_sample}/{num_samples} "
                            "samples) - device disconnected or not responding")
                    self._cond.wait(remaining)
                    continue
                chunk = self._chunks[0]
                take = min(len(chunk), need - got)
                out[got:got + take] = np.frombuffer(chunk, dtype=np.uint8, count=take)
                got += take
                self._buffered -= take
                if take == len(chunk):
                    self._chunks.popleft()
                else:
                    self._chunks[0] = chunk[take:]
        return out

    def stats(self) -> tuple[float, float]:
        """(seconds lost, seconds received) since the stream began."""
        return self.lost_samples / self.sample_rate, self.received_samples / self.sample_rate


class _NativeStreamBackend(SdrBackend):
    """What HackRF and Airspy share: a library that streams into a callback, kept running all the time."""
    streaming = True        # AcquisitionThread: the spacing of reads says nothing about lost samples
    bytes_per_sample = 8

    def __init__(self, sample_rate: float):
        self.sample_rate = sample_rate
        self.bias_tee = False
        self._stream = CallbackStream(self.bytes_per_sample, sample_rate)
        self._cb = None          # the ctypes callback must outlive the stream
        self._closed = False

    def read_raw(self, num_samples: int) -> np.ndarray:
        return self._stream.read(num_samples)

    def read(self, num_samples: int) -> np.ndarray:
        return self.to_iq(self.read_raw(num_samples))

    def stream_stats(self) -> tuple[float, float]:
        return self._stream.stats()

    @property
    def stale_samples(self) -> int:
        return self._stream.stale_samples


# --------------------------------------------------------------------------------------- HackRF
class _HackrfTransfer(ctypes.Structure):
    _fields_ = [("device", ctypes.c_void_p), ("buffer", ctypes.POINTER(ctypes.c_uint8)),
                ("buffer_length", ctypes.c_int), ("valid_length", ctypes.c_int),
                ("rx_ctx", ctypes.c_void_p), ("tx_ctx", ctypes.c_void_p)]


class _HackrfDeviceList(ctypes.Structure):
    _fields_ = [("serial_numbers", ctypes.POINTER(ctypes.c_char_p)), ("usb_board_ids", ctypes.POINTER(ctypes.c_int)),
                ("usb_device_index", ctypes.POINTER(ctypes.c_int)), ("devicecount", ctypes.c_int),
                ("usb_devices", ctypes.POINTER(ctypes.c_void_p)), ("usb_devicecount", ctypes.c_int)]


_HACKRF_CB = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.POINTER(_HackrfTransfer))
_HACKRF_BOARDS = {0x604B: "HackRF Jawbreaker", 0x6089: "HackRF One", 0xCC15: "rad1o"}

_hackrf_lib: ctypes.CDLL | None = None
_hackrf_tried = False
_lib_lock = threading.Lock()


def hackrf_library() -> ctypes.CDLL | None:
    """libhackrf with its prototypes declared and hackrf_init() done (it is left initialised for the life
    of the process: hackrf_exit() with a device open fails and a second init is a no-op), or None."""
    global _hackrf_lib, _hackrf_tried
    with _lib_lock:
        if _hackrf_tried:
            return _hackrf_lib
        _hackrf_tried = True
        lib = _find_library(("libhackrf.so.0", "libhackrf.so", "hackrf-0.dll", "hackrf.dll", "libhackrf.dll", "libhackrf.dylib"),
                            "FALCONSDR_LIBHACKRF", "hackrf")
        if lib is None:
            return None
        _hold_default_usb_context()
        c = ctypes
        try:
            sig = {
                "hackrf_init": ([], c.c_int), "hackrf_exit": ([], c.c_int),
                "hackrf_open": ([c.POINTER(c.c_void_p)], c.c_int),
                "hackrf_open_by_serial": ([c.c_char_p, c.POINTER(c.c_void_p)], c.c_int),
                "hackrf_close": ([c.c_void_p], c.c_int),
                "hackrf_device_list": ([], c.POINTER(_HackrfDeviceList)),
                "hackrf_device_list_free": ([c.POINTER(_HackrfDeviceList)], None),
                "hackrf_start_rx": ([c.c_void_p, _HACKRF_CB, c.c_void_p], c.c_int),
                "hackrf_stop_rx": ([c.c_void_p], c.c_int),
                "hackrf_set_sample_rate": ([c.c_void_p, c.c_double], c.c_int),
                "hackrf_set_freq": ([c.c_void_p, c.c_uint64], c.c_int),
                "hackrf_set_lna_gain": ([c.c_void_p, c.c_uint32], c.c_int),
                "hackrf_set_vga_gain": ([c.c_void_p, c.c_uint32], c.c_int),
                "hackrf_set_amp_enable": ([c.c_void_p, c.c_uint8], c.c_int),
                "hackrf_set_antenna_enable": ([c.c_void_p, c.c_uint8], c.c_int),
                "hackrf_error_name": ([c.c_int], c.c_char_p),
            }
            for name, (args, res) in sig.items():
                fn = getattr(lib, name)
                fn.argtypes, fn.restype = args, res
            if hasattr(lib, "hackrf_device_list_open"):
                lib.hackrf_device_list_open.argtypes = [c.POINTER(_HackrfDeviceList), c.c_int, c.POINTER(c.c_void_p)]
                lib.hackrf_device_list_open.restype = c.c_int
            if lib.hackrf_init() != 0:
                return None
        except (AttributeError, OSError):
            return None
        _hackrf_lib = lib
        return lib


def _hackrf_error(lib, code: int) -> str:
    try:
        return f"{lib.hackrf_error_name(code).decode()} ({code})"
    except Exception:  # noqa: BLE001
        return str(code)


def hackrf_gain_split(gain_db: float) -> tuple[int, int, bool]:
    """One gain number -> (LNA dB, VGA dB, AMP on). LNA moves in 8 dB steps (0-40), VGA in 2 dB steps
    (0-62); the 14 dB amp only above what those two give together (102 dB). LNA gets the larger share
    (40:62) - the front end's noise figure is set before the VGA. Totals are exact to within 1 dB; the
    library would otherwise round each stage down silently."""
    g = max(0.0, min(_HACKRF_GAIN_RANGE_DB[1], float(gain_db)))
    amp = g > 102.0
    if amp:
        g -= 14.0
    lna = int(min(40, max(0, round(g * 40.0 / 102.0 / 8.0) * 8)))
    vga = int(min(62, max(0, round((g - lna) / 2.0) * 2)))
    return lna, vga, amp


class HackRfBackend(_NativeStreamBackend):
    label = HACKRF_NATIVE_DRIVER
    bytes_per_sample = 2

    def __init__(self, device_args: str, sample_rate: float, gain_mode: str, gain_db: float, bias_tee: bool = False):
        lib = hackrf_library()
        if lib is None:
            raise RuntimeError("libhackrf was not found (Debian/Ubuntu: sudo apt install libhackrf0; Windows: hackrf.dll next to the program). Or install SoapySDR with soapysdr-module-hackrf")
        lo, hi = _HACKRF_SAMPLE_RATES_HZ
        if not lo <= sample_rate <= hi:
            raise RuntimeError(f"HackRF captures 2 to 20 MS/s - set the capture width to 2..20 MHz (now {sample_rate / 1e6:.2f})")
        super().__init__(sample_rate)
        self._lib = lib
        self.gain_range_db = _HACKRF_GAIN_RANGE_DB
        SoapyBackend._wait_for_reopen_cooldown()
        args = {k.strip(): v.strip() for k, v in (kv.split("=", 1) for kv in (device_args or "").split(",") if "=" in kv)}
        dev = ctypes.c_void_p()
        serial = args.get("serial")
        index_str = args.get("index", "")
        if serial:
            rc = lib.hackrf_open_by_serial(serial.encode(), ctypes.byref(dev))
        elif index_str.isdigit() and hasattr(lib, "hackrf_device_list_open"):
            lst = lib.hackrf_device_list()
            if not lst:
                raise RuntimeError("Could not list HackRF devices")
            try:
                idx = int(index_str)
                if not 0 <= idx < lst.contents.devicecount:
                    raise RuntimeError(f"HackRF device #{idx + 1} is not connected")
                rc = lib.hackrf_device_list_open(lst, idx, ctypes.byref(dev))
            finally:
                lib.hackrf_device_list_free(lst)
        else:
            rc = lib.hackrf_open(ctypes.byref(dev))
        if rc != 0:
            raise RuntimeError(f"Could not open the HackRF: {_hackrf_error(lib, rc)}")
        self._dev = dev
        self._open = True
        try:
            self._check(lib.hackrf_set_sample_rate(dev, sample_rate), "set_sample_rate")   # also sets the baseband filter
            lib.hackrf_set_antenna_enable(dev, 0)      # not every board has it: the answer does not matter when off
            self.set_gain(gain_mode, gain_db)
            self._cb = _HACKRF_CB(self._on_data)
            self._check(lib.hackrf_start_rx(dev, self._cb, None), "start_rx")
            if bias_tee:
                self._check(lib.hackrf_set_antenna_enable(dev, 1), "antenna power")
                self.bias_tee = True
        except Exception:
            self.close()
            raise

    def _check(self, rc: int, what: str) -> None:
        if rc != 0:
            raise RuntimeError(f"HackRF {what} failed: {_hackrf_error(self._lib, rc)}")

    def _on_data(self, transfer_p) -> int:
        try:
            t = transfer_p.contents
            if t.valid_length > 0:
                self._stream.push(ctypes.string_at(t.buffer, t.valid_length), time.monotonic())
        except Exception as exc:  # noqa: BLE001 - never let an exception unwind into C
            self._stream.fail(f"HackRF callback failed: {exc}")
            return 1
        return 0

    def set_frequency(self, freq_hz: float) -> None:
        self._check(self._lib.hackrf_set_freq(self._dev, int(freq_hz)), "set_freq")
        self._stream.begin_retune(time.monotonic())

    def set_gain(self, gain_mode: str, gain_db: float) -> None:
        # No hardware AGC on this board: "auto" keeps the last manual setting.
        lna, vga, amp = hackrf_gain_split(gain_db)
        self._check(self._lib.hackrf_set_lna_gain(self._dev, lna), "set_lna_gain")
        self._check(self._lib.hackrf_set_vga_gain(self._dev, vga), "set_vga_gain")
        self._check(self._lib.hackrf_set_amp_enable(self._dev, 1 if amp else 0), "set_amp_enable")
        if getattr(self, "_cb", None) is not None:
            self._stream.begin_retune(time.monotonic())    # a gain step moves the level inside the queued transfers too

    @staticmethod
    def to_iq(raw: np.ndarray) -> np.ndarray:
        """Signed 8-bit I/Q -> CF32, full scale = 128 (the same dBFS reference as the RTL-SDR paths)."""
        return (raw.view(np.int8).astype(np.float32) * np.float32(1 / 128)).view(np.complex64)

    def close(self) -> None:
        if not getattr(self, "_open", False):
            return
        self._open = False
        lib, dev = self._lib, self._dev
        for call in (lambda: lib.hackrf_stop_rx(dev), lambda: lib.hackrf_set_antenna_enable(dev, 0),
                     lambda: lib.hackrf_set_amp_enable(dev, 0)):
            try:
                call()
            except Exception:  # noqa: BLE001
                pass
        lib.hackrf_close(dev)
        self._cb = None
        self._stream.clear()
        SoapyBackend._record_close_time()

    @staticmethod
    def enumerate_devices() -> list[dict]:
        lib = hackrf_library()
        if lib is None:
            return []
        out: list[dict] = []
        try:
            lst = lib.hackrf_device_list()
            if not lst:
                return []
            try:
                for i in range(lst.contents.devicecount):
                    serial = lst.contents.serial_numbers[i]
                    board = _HACKRF_BOARDS.get(lst.contents.usb_board_ids[i], "HackRF")
                    if serial:
                        text = serial.decode()
                        out.append({"driver": HACKRF_NATIVE_DRIVER, "label": f"{board} (libhackrf) SN {text[-8:]}", "serial": text})
                    else:   # busy or unreadable: only the USB order tells it apart
                        out.append({"driver": HACKRF_NATIVE_DRIVER, "label": f"{board} #{i + 1} (libhackrf)", "index": str(i)})
            finally:
                lib.hackrf_device_list_free(lst)
        except Exception:  # noqa: BLE001
            return []
        return out


# --------------------------------------------------------------------------------------- Airspy
class _AirspyTransfer(ctypes.Structure):
    _fields_ = [("device", ctypes.c_void_p), ("ctx", ctypes.c_void_p), ("samples", ctypes.c_void_p),
                ("sample_count", ctypes.c_int), ("dropped_samples", ctypes.c_uint64), ("sample_type", ctypes.c_int)]


_AIRSPY_CB = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.POINTER(_AirspyTransfer))
_AIRSPY_FLOAT32_IQ = 0

_airspy_lib: ctypes.CDLL | None = None
_airspy_tried = False


def airspy_library() -> ctypes.CDLL | None:
    global _airspy_lib, _airspy_tried
    with _lib_lock:
        if _airspy_tried:
            return _airspy_lib
        _airspy_tried = True
        lib = _find_library(("libairspy.so.0", "libairspy.so", "airspy.dll", "libairspy.dll", "libairspy.dylib"),
                            "FALCONSDR_LIBAIRSPY", "airspy")
        if lib is None:
            return None
        _hold_default_usb_context()
        c = ctypes
        try:
            sig = {
                "airspy_open": ([c.POINTER(c.c_void_p)], c.c_int),
                "airspy_open_sn": ([c.POINTER(c.c_void_p), c.c_uint64], c.c_int),
                "airspy_close": ([c.c_void_p], c.c_int),
                "airspy_list_devices": ([c.POINTER(c.c_uint64), c.c_int], c.c_int),
                "airspy_get_samplerates": ([c.c_void_p, c.POINTER(c.c_uint32), c.c_uint32], c.c_int),
                "airspy_set_samplerate": ([c.c_void_p, c.c_uint32], c.c_int),
                "airspy_set_sample_type": ([c.c_void_p, c.c_int], c.c_int),
                "airspy_start_rx": ([c.c_void_p, _AIRSPY_CB, c.c_void_p], c.c_int),
                "airspy_stop_rx": ([c.c_void_p], c.c_int),
                "airspy_set_freq": ([c.c_void_p, c.c_uint32], c.c_int),
                "airspy_set_sensitivity_gain": ([c.c_void_p, c.c_uint8], c.c_int),
                "airspy_set_lna_agc": ([c.c_void_p, c.c_uint8], c.c_int),
                "airspy_set_mixer_agc": ([c.c_void_p, c.c_uint8], c.c_int),
                "airspy_set_rf_bias": ([c.c_void_p, c.c_uint8], c.c_int),
                "airspy_error_name": ([c.c_int], c.c_char_p),
            }
            for name, (args, res) in sig.items():
                fn = getattr(lib, name)
                fn.argtypes, fn.restype = args, res
        except (AttributeError, OSError):
            return None
        _airspy_lib = lib
        return lib


def _airspy_error(lib, code: int) -> str:
    try:
        return f"{lib.airspy_error_name(code).decode()} ({code})"
    except Exception:  # noqa: BLE001
        return str(code)


class AirspyBackend(_NativeStreamBackend):
    label = AIRSPY_NATIVE_DRIVER
    bytes_per_sample = 8        # FLOAT32_IQ: already complex64 in the dBFS scale (+-1.0 = full scale)

    def __init__(self, device_args: str, sample_rate: float, gain_mode: str, gain_db: float, bias_tee: bool = False):
        lib = airspy_library()
        if lib is None:
            raise RuntimeError("libairspy was not found (Debian/Ubuntu: sudo apt install libairspy0; Windows: airspy.dll next to the program). Or install SoapySDR with soapysdr-module-airspy")
        super().__init__(sample_rate)
        self._lib = lib
        self.gain_range_db = _AIRSPY_GAIN_RANGE_DB
        SoapyBackend._wait_for_reopen_cooldown()
        args = {k.strip(): v.strip() for k, v in (kv.split("=", 1) for kv in (device_args or "").split(",") if "=" in kv)}
        dev = ctypes.c_void_p()
        serial = args.get("serial")
        rc = lib.airspy_open_sn(ctypes.byref(dev), int(serial, 16)) if serial else lib.airspy_open(ctypes.byref(dev))
        if rc != 0:
            raise RuntimeError(f"Could not open the Airspy: {_airspy_error(lib, rc)}")
        self._dev = dev
        self._open = True
        try:
            self._check(lib.airspy_set_sample_type(dev, _AIRSPY_FLOAT32_IQ), "set_sample_type")
            rates = self._supported_rates()
            if not rates:
                raise RuntimeError("This Airspy reports no sample rates")
            # The board has a few fixed rates (R2: 2.5 and 10 MS/s, Mini: 3, 6, 10): the nearest one is used and
            # the engine plans with backend.sample_rate - so a 2.4 MHz setting made for an RTL-SDR still works.
            sample_rate = min(rates, key=lambda r: abs(r - sample_rate))
            if sample_rate != self.sample_rate:
                self.sample_rate = sample_rate
                self._stream = CallbackStream(self.bytes_per_sample, sample_rate)
            self._check(lib.airspy_set_samplerate(dev, int(round(sample_rate))), "set_samplerate")
            lib.airspy_set_rf_bias(dev, 0)
            self.set_gain(gain_mode, gain_db)
            self._lost_seen = 0
            self._cb = _AIRSPY_CB(self._on_data)
            self._check(lib.airspy_start_rx(dev, self._cb, None), "start_rx")
            if bias_tee:
                self._check(lib.airspy_set_rf_bias(dev, 1), "bias tee")
                self.bias_tee = True
        except Exception:
            self.close()
            raise

    def _check(self, rc: int, what: str) -> None:
        if rc != 0:
            raise RuntimeError(f"Airspy {what} failed: {_airspy_error(self._lib, rc)}")

    def _supported_rates(self) -> list[float]:
        count = ctypes.c_uint32(0)
        self._check(self._lib.airspy_get_samplerates(self._dev, ctypes.byref(count), 0), "get_samplerates")
        buf = (ctypes.c_uint32 * max(1, count.value))()
        self._check(self._lib.airspy_get_samplerates(self._dev, buf, count.value), "get_samplerates")
        return [float(r) for r in buf[:count.value]]

    def _on_data(self, transfer_p) -> int:
        try:
            t = transfer_p.contents
            if t.sample_count > 0 and t.sample_type == _AIRSPY_FLOAT32_IQ:
                self._stream.push(ctypes.string_at(t.samples, t.sample_count * 8), time.monotonic())
            if t.dropped_samples > self._lost_seen:     # cumulative, per the library's tools
                self._stream.add_lost(t.dropped_samples - self._lost_seen)
                self._lost_seen = t.dropped_samples
        except Exception as exc:  # noqa: BLE001
            self._stream.fail(f"Airspy callback failed: {exc}")
            return 1
        return 0

    def set_frequency(self, freq_hz: float) -> None:
        self._check(self._lib.airspy_set_freq(self._dev, int(freq_hz)), "set_freq")
        self._stream.begin_retune(time.monotonic())

    def set_gain(self, gain_mode: str, gain_db: float) -> None:
        lib, dev = self._lib, self._dev
        if gain_mode == "auto":     # the receiver's own AGC (LNA + mixer)
            self._check(lib.airspy_set_lna_agc(dev, 1), "set_lna_agc")
            self._check(lib.airspy_set_mixer_agc(dev, 1), "set_mixer_agc")
        else:                       # sets all three stages from the library's sensitivity table, AGC off
            index = int(round(max(_AIRSPY_GAIN_RANGE_DB[0], min(_AIRSPY_GAIN_RANGE_DB[1], gain_db))))
            self._check(lib.airspy_set_sensitivity_gain(dev, index), "set_sensitivity_gain")
        if getattr(self, "_cb", None) is not None:
            self._stream.begin_retune(time.monotonic())

    @staticmethod
    def to_iq(raw: np.ndarray) -> np.ndarray:
        return raw.view(np.complex64)

    def close(self) -> None:
        if not getattr(self, "_open", False):
            return
        self._open = False
        lib, dev = self._lib, self._dev
        for call in (lambda: lib.airspy_stop_rx(dev), lambda: lib.airspy_set_rf_bias(dev, 0)):
            try:
                call()
            except Exception:  # noqa: BLE001
                pass
        lib.airspy_close(dev)
        self._cb = None
        self._stream.clear()
        SoapyBackend._record_close_time()

    @staticmethod
    def enumerate_devices() -> list[dict]:
        lib = airspy_library()
        if lib is None:
            return []
        try:
            count = lib.airspy_list_devices(None, 0)
            if count <= 0:
                return []
            serials = (ctypes.c_uint64 * count)()
            count = lib.airspy_list_devices(serials, count)
        except Exception:  # noqa: BLE001
            return []
        return [{"driver": AIRSPY_NATIVE_DRIVER, "label": f"Airspy (libairspy) SN {serials[i]:016X}",
                 "serial": f"{serials[i]:016X}"} for i in range(max(0, count))]


# --------------------------------------------------------------------------------------- Airspy HF+ (libairspyhf)
class _AirspyHfTransfer(ctypes.Structure):
    _fields_ = [("device", ctypes.c_void_p), ("ctx", ctypes.c_void_p),
                ("samples", ctypes.c_void_p), ("sample_count", ctypes.c_int),
                ("dropped_samples", ctypes.c_uint64)]


_AIRSPYHF_CB = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.POINTER(_AirspyHfTransfer))
_airspyhf_lib: ctypes.CDLL | None = None
_airspyhf_tried = False


def airspyhf_library() -> ctypes.CDLL | None:
    """libairspyhf (BSD-3-Clause) with prototypes declared, or None."""
    global _airspyhf_lib, _airspyhf_tried
    with _lib_lock:
        if _airspyhf_tried:
            return _airspyhf_lib
        _airspyhf_tried = True
        _hold_default_usb_context()
        names = ("airspyhf.dll", "libairspyhf.dll") if sys.platform == "win32" else (
            ("libairspyhf.dylib", "libairspyhf.0.dylib") if sys.platform == "darwin" else ("libairspyhf.so.0", "libairspyhf.so"))
        lib = _find_library(names, "FALCONSDR_LIBAIRSPYHF", "airspyhf")
        if lib is None:
            return None
        c_vp, c_u32, c_u64, c_u8 = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint64, ctypes.c_uint8
        try:
            for fn, argtypes, restype in (
                ("airspyhf_list_devices", [ctypes.POINTER(c_u64), ctypes.c_int], ctypes.c_int),
                ("airspyhf_open", [ctypes.POINTER(c_vp)], ctypes.c_int),
                ("airspyhf_open_sn", [ctypes.POINTER(c_vp), c_u64], ctypes.c_int),
                ("airspyhf_close", [c_vp], ctypes.c_int),
                ("airspyhf_get_samplerates", [c_vp, ctypes.POINTER(c_u32), c_u32], ctypes.c_int),
                ("airspyhf_set_samplerate", [c_vp, c_u32], ctypes.c_int),
                ("airspyhf_set_freq", [c_vp, c_u32], ctypes.c_int),
                ("airspyhf_set_hf_agc", [c_vp, c_u8], ctypes.c_int),
                ("airspyhf_set_hf_att", [c_vp, c_u8], ctypes.c_int),
                ("airspyhf_set_hf_lna", [c_vp, c_u8], ctypes.c_int),
                ("airspyhf_start", [c_vp, _AIRSPYHF_CB, c_vp], ctypes.c_int),
                ("airspyhf_stop", [c_vp], ctypes.c_int),
            ):
                f = getattr(lib, fn)
                f.argtypes, f.restype = argtypes, restype
            if hasattr(lib, "airspyhf_set_bias_tee"):
                lib.airspyhf_set_bias_tee.argtypes = [c_vp, ctypes.c_int8]
                lib.airspyhf_set_bias_tee.restype = ctypes.c_int
        except AttributeError:
            return None
        _airspyhf_lib = lib
        return lib


class AirspyHfBackend(_NativeStreamBackend):
    """Experimental native Airspy HF+ / HF+ Discovery backend via libairspyhf (BSD-3-Clause)."""
    label = AIRSPYHF_NATIVE_DRIVER
    bytes_per_sample = 8        # airspyhf_complex_float_t == complex64

    def __init__(self, device_args: str, sample_rate: float, gain_mode: str, gain_db: float, bias_tee: bool = False):
        lib = airspyhf_library()
        if lib is None:
            raise RuntimeError("libairspyhf was not found (Debian/Ubuntu: sudo apt install libairspyhf1; macOS: brew install airspyhf; Windows: airspyhf.dll next to the program).")
        super().__init__(sample_rate)
        self._lib = lib
        self.gain_range_db = _AIRSPYHF_GAIN_RANGE_DB
        SoapyBackend._wait_for_reopen_cooldown()
        args = {k.strip(): v.strip() for k, v in (kv.split("=", 1) for kv in (device_args or "").split(",") if "=" in kv)}
        dev = ctypes.c_void_p()
        serial = args.get("serial")
        rc = lib.airspyhf_open_sn(ctypes.byref(dev), int(serial, 16)) if serial else lib.airspyhf_open(ctypes.byref(dev))
        if rc != 0:
            raise RuntimeError(f"Could not open the Airspy HF+ (error {rc})")
        self._dev = dev
        self._open = True
        try:
            rates = self._supported_rates()
            if not rates:
                raise RuntimeError("This Airspy HF+ reports no sample rates")
            sample_rate = min(rates, key=lambda r: abs(r - sample_rate))
            if sample_rate != self.sample_rate:
                self.sample_rate = sample_rate
                self._stream = CallbackStream(self.bytes_per_sample, sample_rate)
            self._check(lib.airspyhf_set_samplerate(dev, int(round(sample_rate))), "set_samplerate")
            self.set_gain(gain_mode, gain_db)
            self._lost_seen = 0
            self._cb = _AIRSPYHF_CB(self._on_data)
            self._check(lib.airspyhf_start(dev, self._cb, None), "start")
            if bias_tee and hasattr(lib, "airspyhf_set_bias_tee"):
                self._check(lib.airspyhf_set_bias_tee(dev, 1), "bias tee")
                self.bias_tee = True
        except Exception:
            self.close()
            raise

    def _check(self, rc: int, what: str) -> None:
        if rc != 0:
            raise RuntimeError(f"Airspy HF+ {what} failed (error {rc})")

    def _supported_rates(self) -> list[float]:
        count = ctypes.c_uint32(0)
        self._check(self._lib.airspyhf_get_samplerates(self._dev, ctypes.byref(count), 0), "get_samplerates")
        buf = (ctypes.c_uint32 * max(1, count.value))()
        self._check(self._lib.airspyhf_get_samplerates(self._dev, buf, count.value), "get_samplerates")
        return [float(r) for r in buf[:count.value]]

    def _on_data(self, transfer_p) -> int:
        try:
            t = transfer_p.contents
            if t.sample_count > 0:
                self._stream.push(ctypes.string_at(t.samples, t.sample_count * 8), time.monotonic())
            if t.dropped_samples > self._lost_seen:
                self._stream.add_lost(t.dropped_samples - self._lost_seen)
                self._lost_seen = t.dropped_samples
        except Exception as exc:  # noqa: BLE001
            self._stream.fail(f"Airspy HF+ callback failed: {exc}")
            return 1
        return 0

    def set_frequency(self, freq_hz: float) -> None:
        self._check(self._lib.airspyhf_set_freq(self._dev, int(freq_hz)), "set_freq")
        self._stream.begin_retune(time.monotonic())

    def set_gain(self, gain_mode: str, gain_db: float) -> None:
        lib, dev = self._lib, self._dev
        if gain_mode == "auto":
            self._check(lib.airspyhf_set_hf_agc(dev, 1), "set_hf_agc")
        else:
            self._check(lib.airspyhf_set_hf_agc(dev, 0), "set_hf_agc")
            g = max(0.0, min(54.0, float(gain_db)))
            lna = 1 if g > 48.0 else 0
            att_idx = 0 if lna else max(0, min(8, int(round((48.0 - g) / 6.0))))
            self._check(lib.airspyhf_set_hf_lna(dev, lna), "set_hf_lna")
            self._check(lib.airspyhf_set_hf_att(dev, att_idx), "set_hf_att")
        if getattr(self, "_cb", None) is not None:
            self._stream.begin_retune(time.monotonic())

    @staticmethod
    def to_iq(raw: np.ndarray) -> np.ndarray:
        return raw.view(np.complex64)

    def close(self) -> None:
        if not getattr(self, "_open", False):
            return
        self._open = False
        lib, dev = self._lib, self._dev
        for call in (lambda: lib.airspyhf_stop(dev),
                     lambda: lib.airspyhf_set_bias_tee(dev, 0) if hasattr(lib, "airspyhf_set_bias_tee") else None):
            try:
                call()
            except Exception:  # noqa: BLE001
                pass
        lib.airspyhf_close(dev)
        self._cb = None
        self._stream.clear()
        SoapyBackend._record_close_time()

    @staticmethod
    def enumerate_devices() -> list[dict]:
        lib = airspyhf_library()
        if lib is None:
            return []
        try:
            count = lib.airspyhf_list_devices(None, 0)
            if count <= 0:
                return []
            serials = (ctypes.c_uint64 * count)()
            count = lib.airspyhf_list_devices(serials, count)
        except Exception:  # noqa: BLE001
            return []
        return [{"driver": AIRSPYHF_NATIVE_DRIVER, "label": f"Airspy HF+ (libairspyhf) SN {serials[i]:016X}",
                 "serial": f"{serials[i]:016X}"} for i in range(max(0, count))]


# --------------------------------------------------------------------------------------- HydraSDR RFOne (libhydrasdr)
class _HydraSdrTransfer(ctypes.Structure):
    _fields_ = [("device", ctypes.c_void_p), ("ctx", ctypes.c_void_p),
                ("samples", ctypes.c_void_p), ("sample_count", ctypes.c_int),
                ("dropped_samples", ctypes.c_uint64), ("sample_type", ctypes.c_int)]


_HYDRASDR_CB = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.POINTER(_HydraSdrTransfer))
_HYDRASDR_FLOAT32_IQ = 0
_hydrasdr_lib: ctypes.CDLL | None = None
_hydrasdr_tried = False


def hydrasdr_library() -> ctypes.CDLL | None:
    """libhydrasdr (BSD-3-Clause) with prototypes declared, or None."""
    global _hydrasdr_lib, _hydrasdr_tried
    with _lib_lock:
        if _hydrasdr_tried:
            return _hydrasdr_lib
        _hydrasdr_tried = True
        _hold_default_usb_context()
        names = ("hydrasdr.dll", "libhydrasdr.dll") if sys.platform == "win32" else (
            ("libhydrasdr.dylib", "libhydrasdr.0.dylib") if sys.platform == "darwin" else ("libhydrasdr.so.0", "libhydrasdr.so"))
        lib = _find_library(names, "FALCONSDR_LIBHYDRASDR", "hydrasdr")
        if lib is None:
            return None
        c_vp, c_u32, c_u64, c_u8 = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint64, ctypes.c_uint8
        try:
            for fn, argtypes, restype in (
                ("hydrasdr_list_devices", [ctypes.POINTER(c_u64), ctypes.c_int], ctypes.c_int),
                ("hydrasdr_open", [ctypes.POINTER(c_vp)], ctypes.c_int),
                ("hydrasdr_open_sn", [ctypes.POINTER(c_vp), c_u64], ctypes.c_int),
                ("hydrasdr_close", [c_vp], ctypes.c_int),
                ("hydrasdr_get_samplerates", [c_vp, ctypes.POINTER(c_u32), c_u32], ctypes.c_int),
                ("hydrasdr_set_samplerate", [c_vp, c_u32], ctypes.c_int),
                ("hydrasdr_set_sample_type", [c_vp, ctypes.c_int], ctypes.c_int),
                ("hydrasdr_set_freq", [c_vp, c_u64], ctypes.c_int),
                ("hydrasdr_set_lna_agc", [c_vp, c_u8], ctypes.c_int),
                ("hydrasdr_set_mixer_agc", [c_vp, c_u8], ctypes.c_int),
                ("hydrasdr_set_sensitivity_gain", [c_vp, c_u8], ctypes.c_int),
                ("hydrasdr_set_rf_bias", [c_vp, c_u8], ctypes.c_int),
                ("hydrasdr_start_rx", [c_vp, _HYDRASDR_CB, c_vp], ctypes.c_int),
                ("hydrasdr_stop_rx", [c_vp], ctypes.c_int),
                ("hydrasdr_error_name", [ctypes.c_int], ctypes.c_char_p),
            ):
                f = getattr(lib, fn)
                f.argtypes, f.restype = argtypes, restype
        except AttributeError:
            return None
        _hydrasdr_lib = lib
        return lib


class HydraSdrBackend(_NativeStreamBackend):
    """Experimental native HydraSDR RFOne backend via libhydrasdr (BSD-3-Clause)."""
    label = HYDRASDR_NATIVE_DRIVER
    bytes_per_sample = 8

    def __init__(self, device_args: str, sample_rate: float, gain_mode: str, gain_db: float, bias_tee: bool = False):
        lib = hydrasdr_library()
        if lib is None:
            raise RuntimeError("libhydrasdr was not found (install libhydrasdr from github.com/hydrasdr/rfone_host, or set FALCONSDR_LIBHYDRASDR).")
        super().__init__(sample_rate)
        self._lib = lib
        self.gain_range_db = _HYDRASDR_GAIN_RANGE_DB
        SoapyBackend._wait_for_reopen_cooldown()
        args = {k.strip(): v.strip() for k, v in (kv.split("=", 1) for kv in (device_args or "").split(",") if "=" in kv)}
        dev = ctypes.c_void_p()
        serial = args.get("serial")
        rc = lib.hydrasdr_open_sn(ctypes.byref(dev), int(serial, 16)) if serial else lib.hydrasdr_open(ctypes.byref(dev))
        if rc != 0:
            raise RuntimeError(f"Could not open the HydraSDR: {self._err(rc)}")
        self._dev = dev
        self._open = True
        try:
            self._check(lib.hydrasdr_set_sample_type(dev, _HYDRASDR_FLOAT32_IQ), "set_sample_type")
            rates = self._supported_rates()
            if not rates:
                raise RuntimeError("This HydraSDR reports no sample rates")
            sample_rate = min(rates, key=lambda r: abs(r - sample_rate))
            if sample_rate != self.sample_rate:
                self.sample_rate = sample_rate
                self._stream = CallbackStream(self.bytes_per_sample, sample_rate)
            self._check(lib.hydrasdr_set_samplerate(dev, int(round(sample_rate))), "set_samplerate")
            lib.hydrasdr_set_rf_bias(dev, 0)
            self.set_gain(gain_mode, gain_db)
            self._lost_seen = 0
            self._cb = _HYDRASDR_CB(self._on_data)
            self._check(lib.hydrasdr_start_rx(dev, self._cb, None), "start_rx")
            if bias_tee:
                self._check(lib.hydrasdr_set_rf_bias(dev, 1), "bias tee")
                self.bias_tee = True
        except Exception:
            self.close()
            raise

    def _err(self, rc: int) -> str:
        try:
            s = self._lib.hydrasdr_error_name(rc)
            return s.decode("utf-8", "replace") if s else str(rc)
        except Exception:  # noqa: BLE001
            return str(rc)

    def _check(self, rc: int, what: str) -> None:
        if rc != 0:
            raise RuntimeError(f"HydraSDR {what} failed: {self._err(rc)}")

    def _supported_rates(self) -> list[float]:
        count = ctypes.c_uint32(0)
        self._check(self._lib.hydrasdr_get_samplerates(self._dev, ctypes.byref(count), 0), "get_samplerates")
        buf = (ctypes.c_uint32 * max(1, count.value))()
        self._check(self._lib.hydrasdr_get_samplerates(self._dev, buf, count.value), "get_samplerates")
        return [float(r) for r in buf[:count.value]]

    def _on_data(self, transfer_p) -> int:
        try:
            t = transfer_p.contents
            if t.sample_count > 0 and t.sample_type == _HYDRASDR_FLOAT32_IQ:
                self._stream.push(ctypes.string_at(t.samples, t.sample_count * 8), time.monotonic())
            if t.dropped_samples > self._lost_seen:
                self._stream.add_lost(t.dropped_samples - self._lost_seen)
                self._lost_seen = t.dropped_samples
        except Exception as exc:  # noqa: BLE001
            self._stream.fail(f"HydraSDR callback failed: {exc}")
            return 1
        return 0

    def set_frequency(self, freq_hz: float) -> None:
        self._check(self._lib.hydrasdr_set_freq(self._dev, int(freq_hz)), "set_freq")
        self._stream.begin_retune(time.monotonic())

    def set_gain(self, gain_mode: str, gain_db: float) -> None:
        lib, dev = self._lib, self._dev
        if gain_mode == "auto":
            self._check(lib.hydrasdr_set_lna_agc(dev, 1), "set_lna_agc")
            self._check(lib.hydrasdr_set_mixer_agc(dev, 1), "set_mixer_agc")
        else:
            index = int(round(max(_HYDRASDR_GAIN_RANGE_DB[0], min(_HYDRASDR_GAIN_RANGE_DB[1], gain_db))))
            self._check(lib.hydrasdr_set_sensitivity_gain(dev, index), "set_sensitivity_gain")
        if getattr(self, "_cb", None) is not None:
            self._stream.begin_retune(time.monotonic())

    @staticmethod
    def to_iq(raw: np.ndarray) -> np.ndarray:
        return raw.view(np.complex64)

    def close(self) -> None:
        if not getattr(self, "_open", False):
            return
        self._open = False
        lib, dev = self._lib, self._dev
        for call in (lambda: lib.hydrasdr_stop_rx(dev), lambda: lib.hydrasdr_set_rf_bias(dev, 0)):
            try:
                call()
            except Exception:  # noqa: BLE001
                pass
        lib.hydrasdr_close(dev)
        self._cb = None
        self._stream.clear()
        SoapyBackend._record_close_time()

    @staticmethod
    def enumerate_devices() -> list[dict]:
        lib = hydrasdr_library()
        if lib is None:
            return []
        try:
            count = lib.hydrasdr_list_devices(None, 0)
            if count <= 0:
                return []
            serials = (ctypes.c_uint64 * count)()
            count = lib.hydrasdr_list_devices(serials, count)
        except Exception:  # noqa: BLE001
            return []
        return [{"driver": HYDRASDR_NATIVE_DRIVER, "label": f"HydraSDR (libhydrasdr) SN {serials[i]:016X}",
                 "serial": f"{serials[i]:016X}"} for i in range(max(0, count))]


# --------------------------------------------------------------------------------------- bladeRF (libbladeRF)
class _BladeRfDevInfo(ctypes.Structure):
    _fields_ = [("backend", ctypes.c_int), ("serial", ctypes.c_char * 33),
                ("usb_bus", ctypes.c_uint8), ("usb_addr", ctypes.c_uint8),
                ("instance", ctypes.c_uint), ("manufacturer", ctypes.c_char * 33),
                ("product", ctypes.c_char * 33)]


_BLADERF_CH_RX0 = 0
_BLADERF_RX_X1 = 0
_BLADERF_FMT_SC16_Q11 = 0
_BLADERF_GAIN_DEFAULT = 0
_BLADERF_GAIN_MGC = 1
_bladerf_lib: ctypes.CDLL | None = None
_bladerf_tried = False


def bladerf_library() -> ctypes.CDLL | None:
    """libbladeRF (LGPL-2.1) with prototypes declared, or None."""
    global _bladerf_lib, _bladerf_tried
    with _lib_lock:
        if _bladerf_tried:
            return _bladerf_lib
        _bladerf_tried = True
        _hold_default_usb_context()
        names = ("bladeRF.dll", "libbladeRF.dll") if sys.platform == "win32" else (
            ("libbladeRF.dylib", "libbladeRF.2.dylib") if sys.platform == "darwin" else ("libbladeRF.so.2", "libbladeRF.so"))
        extra = (r"C:\Program Files\bladeRF\x64\bladeRF.dll",) if sys.platform == "win32" else ()
        lib = _find_library(names, "FALCONSDR_LIBBLADERF", "bladeRF", extra)
        if lib is None:
            return None
        c_vp, c_int, c_u, c_u64 = ctypes.c_void_p, ctypes.c_int, ctypes.c_uint, ctypes.c_uint64
        try:
            for fn, argtypes, restype in (
                ("bladerf_get_device_list", [ctypes.POINTER(ctypes.POINTER(_BladeRfDevInfo))], c_int),
                ("bladerf_free_device_list", [ctypes.POINTER(_BladeRfDevInfo)], None),
                ("bladerf_open", [ctypes.POINTER(c_vp), ctypes.c_char_p], c_int),
                ("bladerf_close", [c_vp], None),
                ("bladerf_set_sample_rate", [c_vp, c_int, c_u, ctypes.POINTER(c_u)], c_int),
                ("bladerf_set_bandwidth", [c_vp, c_int, c_u, ctypes.POINTER(c_u)], c_int),
                ("bladerf_set_frequency", [c_vp, c_int, c_u64], c_int),
                ("bladerf_set_gain_mode", [c_vp, c_int, c_int], c_int),
                ("bladerf_set_gain", [c_vp, c_int, c_int], c_int),
                ("bladerf_sync_config", [c_vp, c_int, c_int, c_u, c_u, c_u, c_u], c_int),
                ("bladerf_enable_module", [c_vp, c_int, ctypes.c_bool], c_int),
                ("bladerf_sync_rx", [c_vp, c_vp, c_u, c_vp, c_u], c_int),
                ("bladerf_strerror", [c_int], ctypes.c_char_p),
            ):
                f = getattr(lib, fn)
                f.argtypes, f.restype = argtypes, restype
            if hasattr(lib, "bladerf_set_bias_tee"):
                lib.bladerf_set_bias_tee.argtypes = [c_vp, c_int, ctypes.c_bool]
                lib.bladerf_set_bias_tee.restype = c_int
        except AttributeError:
            return None
        _bladerf_lib = lib
        return lib


class BladeRfBackend(SdrBackend):
    """Experimental native Nuand bladeRF backend via libbladeRF (LGPL-2.1, synchronous SC16_Q11)."""
    label = BLADERF_NATIVE_DRIVER

    def __init__(self, device_args: str, sample_rate: float, gain_mode: str, gain_db: float, bias_tee: bool = False):
        lib = bladerf_library()
        if lib is None:
            raise RuntimeError("libbladeRF was not found (Debian/Ubuntu: sudo apt install libbladerf2; macOS: brew install libbladerf; Windows: bladeRF.dll next to the program).")
        self._lib = lib
        self.sample_rate = float(sample_rate)
        self.bias_tee = False
        self.gain_range_db = _BLADERF_GAIN_RANGE_DB
        SoapyBackend._wait_for_reopen_cooldown()
        args = {k.strip(): v.strip() for k, v in (kv.split("=", 1) for kv in (device_args or "").split(",") if "=" in kv)}
        ident = f"*:serial={args['serial']}".encode("ascii") if args.get("serial") else None
        dev = ctypes.c_void_p()
        rc = lib.bladerf_open(ctypes.byref(dev), ident)
        if rc != 0:
            raise RuntimeError(f"Could not open the bladeRF: {self._err(rc)}")
        self._dev = dev
        self._open = True
        try:
            actual_sr = ctypes.c_uint(0)
            self._check(lib.bladerf_set_sample_rate(dev, _BLADERF_CH_RX0, int(round(sample_rate)), ctypes.byref(actual_sr)), "set_sample_rate")
            if actual_sr.value:
                self.sample_rate = float(actual_sr.value)
            actual_bw = ctypes.c_uint(0)
            lib.bladerf_set_bandwidth(dev, _BLADERF_CH_RX0, int(round(self.sample_rate * 0.85)), ctypes.byref(actual_bw))
            self.set_gain(gain_mode, gain_db)
            self._check(lib.bladerf_sync_config(dev, _BLADERF_RX_X1, _BLADERF_FMT_SC16_Q11, 16, 16384, 8, 3500), "sync_config")
            self._check(lib.bladerf_enable_module(dev, _BLADERF_CH_RX0, True), "enable_module")
            if bias_tee and hasattr(lib, "bladerf_set_bias_tee"):
                self._check(lib.bladerf_set_bias_tee(dev, _BLADERF_CH_RX0, True), "bias tee")
                self.bias_tee = True
        except Exception:
            self.close()
            raise

    def _err(self, rc: int) -> str:
        try:
            s = self._lib.bladerf_strerror(rc)
            return s.decode("utf-8", "replace") if s else str(rc)
        except Exception:  # noqa: BLE001
            return str(rc)

    def _check(self, rc: int, what: str) -> None:
        if rc != 0:
            raise RuntimeError(f"bladeRF {what} failed: {self._err(rc)}")

    def set_frequency(self, freq_hz: float) -> None:
        self._check(self._lib.bladerf_set_frequency(self._dev, _BLADERF_CH_RX0, int(round(freq_hz))), "set_frequency")

    def set_gain(self, gain_mode: str, gain_db: float) -> None:
        lib, dev = self._lib, self._dev
        if gain_mode == "auto":
            self._check(lib.bladerf_set_gain_mode(dev, _BLADERF_CH_RX0, _BLADERF_GAIN_DEFAULT), "set_gain_mode")
        else:
            self._check(lib.bladerf_set_gain_mode(dev, _BLADERF_CH_RX0, _BLADERF_GAIN_MGC), "set_gain_mode")
            g = int(round(max(_BLADERF_GAIN_RANGE_DB[0], min(_BLADERF_GAIN_RANGE_DB[1], gain_db))))
            self._check(lib.bladerf_set_gain(dev, _BLADERF_CH_RX0, g), "set_gain")

    def read(self, num_samples: int) -> np.ndarray:
        buf = np.empty(num_samples * 2, dtype="<i2")
        rc = self._lib.bladerf_sync_rx(self._dev, buf.ctypes.data, int(num_samples), None, 3500)
        if rc != 0:
            raise RuntimeError(f"bladeRF sync_rx failed: {self._err(rc)}")
        return (buf.astype(np.float32) * np.float32(1.0 / 2048.0)).view(np.complex64)

    def close(self) -> None:
        if not getattr(self, "_open", False):
            return
        self._open = False
        lib, dev = self._lib, self._dev
        for call in (lambda: lib.bladerf_enable_module(dev, _BLADERF_CH_RX0, False),
                     lambda: lib.bladerf_set_bias_tee(dev, _BLADERF_CH_RX0, False) if hasattr(lib, "bladerf_set_bias_tee") else None):
            try:
                call()
            except Exception:  # noqa: BLE001
                pass
        lib.bladerf_close(dev)
        SoapyBackend._record_close_time()

    @staticmethod
    def enumerate_devices() -> list[dict]:
        lib = bladerf_library()
        if lib is None:
            return []
        dev_list = ctypes.POINTER(_BladeRfDevInfo)()
        try:
            count = lib.bladerf_get_device_list(ctypes.byref(dev_list))
            if count <= 0:
                return []
            out = []
            for i in range(count):
                info = dev_list[i]
                serial = info.serial.decode("ascii", "replace").strip()
                prod = info.product.decode("ascii", "replace").strip() or "bladeRF"
                out.append({"driver": BLADERF_NATIVE_DRIVER, "label": f"{prod} (libbladeRF) SN {serial[:12]}",
                            "serial": serial})
            return out
        except Exception:  # noqa: BLE001
            return []
        finally:
            if dev_list:
                lib.bladerf_free_device_list(dev_list)


# --------------------------------------------------------------------------------------- ADALM-Pluto / PlutoSDR (libiio 0.x)
_iio_lib: ctypes.CDLL | None = None
_iio_tried = False


def iio_library() -> ctypes.CDLL | None:
    """libiio 0.x (LGPL-2.1) with opaque-pointer prototypes declared, or None."""
    global _iio_lib, _iio_tried
    with _lib_lock:
        if _iio_tried:
            return _iio_lib
        _iio_tried = True
        names = ("libiio.dll", "iio.dll") if sys.platform == "win32" else (
            ("libiio.dylib", "libiio.0.dylib") if sys.platform == "darwin" else ("libiio.so.0", "libiio.so"))
        extra = (
            (r"C:\Program Files\IIO\libiio.dll",) if sys.platform == "win32"
            else ("/Library/Frameworks/iio.framework/iio",) if sys.platform == "darwin" else ()
        )
        lib = _find_library(names, "FALCONSDR_LIBIIO", "iio", extra)
        if lib is None or not hasattr(lib, "iio_create_context_from_uri"):
            return None   # guard against libiio 1.0's incompatible C API
        c_vp, c_cp, c_int, c_ss = ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_ssize_t
        try:
            for fn, argtypes, restype in (
                ("iio_create_scan_context", [c_cp, ctypes.c_uint], c_vp),
                ("iio_scan_context_get_info_list", [c_vp, ctypes.POINTER(ctypes.POINTER(c_vp))], c_ss),
                ("iio_context_info_get_description", [c_vp], c_cp),
                ("iio_context_info_get_uri", [c_vp], c_cp),
                ("iio_context_info_list_free", [ctypes.POINTER(c_vp)], None),
                ("iio_scan_context_destroy", [c_vp], None),
                ("iio_create_context_from_uri", [c_cp], c_vp),
                ("iio_context_destroy", [c_vp], None),
                ("iio_context_find_device", [c_vp, c_cp], c_vp),
                ("iio_device_find_channel", [c_vp, c_cp, ctypes.c_bool], c_vp),
                ("iio_channel_attr_write", [c_vp, c_cp, c_cp], c_ss),
                ("iio_channel_attr_write_longlong", [c_vp, c_cp, ctypes.c_longlong], c_int),
                ("iio_channel_attr_write_double", [c_vp, c_cp, ctypes.c_double], c_int),
                ("iio_channel_attr_write_bool", [c_vp, c_cp, ctypes.c_bool], c_int),
                ("iio_channel_enable", [c_vp], None),
                ("iio_channel_disable", [c_vp], None),
                ("iio_device_create_buffer", [c_vp, ctypes.c_size_t, ctypes.c_bool], c_vp),
                ("iio_buffer_destroy", [c_vp], None),
                ("iio_buffer_refill", [c_vp], c_ss),
                ("iio_buffer_first", [c_vp, c_vp], c_vp),
            ):
                f = getattr(lib, fn)
                f.argtypes, f.restype = argtypes, restype
        except AttributeError:
            return None
        _iio_lib = lib
        return lib


class PlutoSdrBackend(SdrBackend):
    """Experimental native ADALM-Pluto (PlutoSDR) backend via libiio 0.x (LGPL-2.1, matching SDR++ plutosdr_source)."""
    label = PLUTOSDR_NATIVE_DRIVER

    def __init__(self, device_args: str, sample_rate: float, gain_mode: str, gain_db: float, bias_tee: bool = False):
        lib = iio_library()
        if lib is None:
            raise RuntimeError("libiio (0.x) was not found (Debian/Ubuntu: sudo apt install libiio0; macOS: brew install libiio; Windows: libiio.dll next to the program).")
        self._lib = lib
        self.bias_tee = False
        self.gain_range_db = _PLUTOSDR_GAIN_RANGE_DB
        # AD9361 supports 2.084..61.44 MS/s natively without loading custom FIR taps.
        self.sample_rate = float(max(2_100_000, min(61_440_000, int(round(sample_rate)))))
        self._buf_bytes = bytearray()
        args = {k.strip(): v.strip() for k, v in (kv.split("=", 1) for kv in (device_args or "").split(",") if "=" in kv)}
        uri = args.get("uri") or args.get("serial") or ""
        if not uri:
            found = self.enumerate_devices()
            uri = found[0]["uri"] if found else "ip:192.168.2.1"
        ctx = lib.iio_create_context_from_uri(uri.encode("utf-8"))
        if not ctx:
            raise RuntimeError(f"Could not connect to PlutoSDR at {uri}")
        self._ctx = ctx
        self._rxbuf = None
        self._rx0_i = None
        self._rx0_q = None
        self._open = True
        try:
            phy = lib.iio_context_find_device(ctx, b"ad9361-phy")
            dev = lib.iio_context_find_device(ctx, b"cf-ad9361-lpc")
            if not phy or not dev:
                raise RuntimeError(f"IIO device at {uri} is not an AD9361 / PlutoSDR")
            self._rx_chan = lib.iio_device_find_channel(phy, b"voltage0", False)
            self._rx_lo = lib.iio_device_find_channel(phy, b"altvoltage0", True)
            tx_lo = lib.iio_device_find_channel(phy, b"altvoltage1", True)
            if not self._rx_chan or not self._rx_lo:
                raise RuntimeError("PlutoSDR RX channels not found on ad9361-phy")
            if tx_lo:
                lib.iio_channel_attr_write_bool(tx_lo, b"powerdown", True)
            lib.iio_channel_attr_write_bool(self._rx_lo, b"powerdown", False)
            lib.iio_channel_attr_write(self._rx_chan, b"rf_port_select", b"A_BALANCED")
            lib.iio_channel_attr_write_longlong(self._rx_chan, b"sampling_frequency", int(round(self.sample_rate)))
            lib.iio_channel_attr_write_longlong(self._rx_chan, b"rf_bandwidth", int(min(52_000_000, round(self.sample_rate * 0.85))))
            self.set_gain(gain_mode, gain_db)

            self._rx0_i = lib.iio_device_find_channel(dev, b"voltage0", False)
            self._rx0_q = lib.iio_device_find_channel(dev, b"voltage1", False)
            if not self._rx0_i or not self._rx0_q:
                raise RuntimeError("PlutoSDR IQ channels not found on cf-ad9361-lpc")
            lib.iio_channel_enable(self._rx0_i)
            lib.iio_channel_enable(self._rx0_q)
            self._block_samples = 65_536
            self._rxbuf = lib.iio_device_create_buffer(dev, self._block_samples, False)
            if not self._rxbuf:
                raise RuntimeError("PlutoSDR could not allocate IIO RX buffer")
        except Exception:
            self.close()
            raise

    def set_frequency(self, freq_hz: float) -> None:
        rc = self._lib.iio_channel_attr_write_longlong(self._rx_lo, b"frequency", int(round(freq_hz)))
        if rc < 0:
            raise RuntimeError(f"PlutoSDR set_frequency failed (error {rc})")
        self._buf_bytes.clear()

    def set_gain(self, gain_mode: str, gain_db: float) -> None:
        if gain_mode == "auto":
            self._lib.iio_channel_attr_write(self._rx_chan, b"gain_control_mode", b"slow_attack")
        else:
            self._lib.iio_channel_attr_write(self._rx_chan, b"gain_control_mode", b"manual")
            g = max(_PLUTOSDR_GAIN_RANGE_DB[0], min(_PLUTOSDR_GAIN_RANGE_DB[1], float(gain_db)))
            self._lib.iio_channel_attr_write_double(self._rx_chan, b"hardwaregain", g)

    def read(self, num_samples: int) -> np.ndarray:
        need = num_samples * 4   # 2 * int16 per sample
        while len(self._buf_bytes) < need:
            nbytes = self._lib.iio_buffer_refill(self._rxbuf)
            if nbytes <= 0:
                raise RuntimeError(f"PlutoSDR iio_buffer_refill failed (code {nbytes})")
            ptr = self._lib.iio_buffer_first(self._rxbuf, self._rx0_i)
            if not ptr:
                raise RuntimeError("PlutoSDR returned empty IIO buffer")
            self._buf_bytes.extend(ctypes.string_at(ptr, int(nbytes)))
        raw = bytes(self._buf_bytes[:need])
        del self._buf_bytes[:need]
        return (np.frombuffer(raw, dtype="<i2").astype(np.float32) * np.float32(1.0 / 2048.0)).view(np.complex64)

    def close(self) -> None:
        if not getattr(self, "_open", False):
            return
        self._open = False
        lib = self._lib
        if self._rxbuf:
            lib.iio_buffer_destroy(self._rxbuf)
            self._rxbuf = None
        for ch in (self._rx0_i, self._rx0_q):
            if ch:
                try:
                    lib.iio_channel_disable(ch)
                except Exception:  # noqa: BLE001
                    pass
        if self._ctx:
            lib.iio_context_destroy(self._ctx)
            self._ctx = None

    @staticmethod
    def enumerate_devices() -> list[dict]:
        lib = iio_library()
        if lib is None:
            return []
        sctx = lib.iio_create_scan_context(b"usb", 0)
        if not sctx:
            return []
        info_list = ctypes.POINTER(ctypes.c_void_p)()
        try:
            count = lib.iio_scan_context_get_info_list(sctx, ctypes.byref(info_list))
            if count <= 0:
                return []
            out = []
            for i in range(count):
                desc_b = lib.iio_context_info_get_description(info_list[i])
                uri_b = lib.iio_context_info_get_uri(info_list[i])
                desc = desc_b.decode("utf-8", "replace") if desc_b else ""
                uri = uri_b.decode("utf-8", "replace") if uri_b else ""
                if uri and ("pluto" in desc.lower() or "adalm" in desc.lower() or "0456:b673" in desc.lower()):
                    out.append({"driver": PLUTOSDR_NATIVE_DRIVER, "label": f"PlutoSDR (libiio) {uri}",
                                "serial": uri, "uri": uri})
            return out
        except Exception:  # noqa: BLE001
            return []
        finally:
            if info_list:
                lib.iio_context_info_list_free(info_list)
            lib.iio_scan_context_destroy(sctx)


def enumerate_here() -> dict:
    """What native SDR libraries and the SDRplay API report, asked IN THIS PROCESS."""
    from . import sdr_sdrplay
    devices = (
        HackRfBackend.enumerate_devices()
        + AirspyBackend.enumerate_devices()
        + AirspyHfBackend.enumerate_devices()
        + HydraSdrBackend.enumerate_devices()
        + BladeRfBackend.enumerate_devices()
        + PlutoSdrBackend.enumerate_devices()
        + sdr_sdrplay.enumerate_devices()
    )
    return {
        "hackrf": hackrf_library() is not None,
        "airspy": airspy_library() is not None,
        "airspyhf": airspyhf_library() is not None,
        "hydrasdr": hydrasdr_library() is not None,
        "bladerf": bladerf_library() is not None,
        "plutosdr": iio_library() is not None,
        "sdrplay": sdr_sdrplay.api_status(),
        "devices": devices,
    }


_status_lock = threading.Lock()
_status: tuple[float, dict] | None = None
_EMPTY_STATUS = {
    "hackrf": False, "airspy": False, "airspyhf": False, "hydrasdr": False, "bladerf": False, "plutosdr": False,
    "sdrplay": {"loads": False, "version": "", "error": ""}, "devices": [],
}


def self_command(*args: str) -> list[str]:
    """This program run again as a child with ``args`` (a frozen build's executable is the app itself, gotcha 35)."""
    if getattr(sys, "frozen", False):
        return [sys.executable, *args]
    return [sys.executable, str(Path(__file__).resolve().parent.parent / "main.py"), *args]


def native_status(max_age_s: float = 15.0) -> dict:
    """enumerate_here() answered by a child process (``main.py --list-native-sdr``), cached for a few seconds.

    Calling libhackrf inside the server process segfaulted on the first /api/settings after a switch to SoapySDR
    (hackrf_device_list, 2026-10-31, three crashes): SoapySDR/librtlsdr already hold libusb there ("API misuse!
    Using non-default context as implicit default"), and the same call is fine alone. A crash in a child costs
    nothing - the answer is then "nothing found". Opening a chosen HackRF/Airspy to scan with is still in-process
    (do not mix them with an RTL-SDR dongle in extra_devices until someone has tried that on real hardware)."""
    global _status
    with _status_lock:
        if _status is not None and time.monotonic() - _status[0] < max_age_s:
            return _status[1]
    try:
        out = subprocess.run(self_command("--list-native-sdr"), capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=15, stdin=subprocess.DEVNULL,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        data = json.loads(next(line for line in reversed(out.splitlines()) if line.startswith("{")))
        status = {
            "hackrf": bool(data.get("hackrf")), "airspy": bool(data.get("airspy")),
            "airspyhf": bool(data.get("airspyhf")), "hydrasdr": bool(data.get("hydrasdr")),
            "bladerf": bool(data.get("bladerf")), "plutosdr": bool(data.get("plutosdr")),
            "devices": list(data.get("devices") or ()),
            "sdrplay": dict(data.get("sdrplay") or _EMPTY_STATUS["sdrplay"]),
        }
    except (OSError, subprocess.SubprocessError, StopIteration, ValueError, KeyError, TypeError):
        status = dict(_EMPTY_STATUS)
    with _status_lock:
        _status = (time.monotonic(), status)
    return status


# USB ids of receivers that need more than the built-in RTL-SDR path; "*" = every product of that vendor.
_USB_IDS = {
    ("1d50", "6089"): "hackrf", ("1d50", "604b"): "hackrf", ("1d50", "cc15"): "hackrf",
    ("1d50", "60a1"): "airspy", ("03eb", "800c"): "airspyhf",
    ("38af", "0001"): "hydrasdr",
    ("2cf0", "5246"): "bladerf", ("2cf0", "5250"): "bladerf",
    ("0456", "b673"): "plutosdr",
    ("1df7", "*"): "sdrplay",
}


def usb_family(vid: str, pid: str) -> str:
    return _USB_IDS.get((vid, pid)) or _USB_IDS.get((vid, "*"), "")


def _usb_ids_linux() -> list[tuple[str, str]]:
    out = []
    try:
        for dev in Path("/sys/bus/usb/devices").iterdir():
            try:
                out.append(((dev / "idVendor").read_text().strip().lower(), (dev / "idProduct").read_text().strip().lower()))
            except OSError:
                continue
    except OSError:
        pass
    return out


def _usb_ids_windows() -> list[tuple[str, str]]:
    """Present USB devices from the configuration manager (cfgmgr32, no driver needed): "USB\\VID_1DF7&PID_3010\\..."."""
    import re
    cfg = ctypes.WinDLL("cfgmgr32")
    flags = 0x2 | 0x100        # CM_GETIDLIST_FILTER_ENUMERATOR | CM_GETIDLIST_FILTER_PRESENT
    size = ctypes.c_ulong(0)
    if cfg.CM_Get_Device_ID_List_SizeW(ctypes.byref(size), "USB", flags) != 0 or size.value == 0:
        return []
    buf = ctypes.create_unicode_buffer(size.value)
    if cfg.CM_Get_Device_ID_ListW("USB", buf, size, flags) != 0:
        return []
    ids = ctypes.wstring_at(ctypes.addressof(buf), size.value).split("\0")
    return [(m[1].lower(), m[2].lower()) for i in ids if (m := re.search(r"VID_([0-9A-Fa-f]{4})&PID_([0-9A-Fa-f]{4})", i))]


def usb_receivers_seen() -> list[str]:
    """Families of plugged-in receivers, from /sys/bus/usb (Linux) or the configuration manager (Windows) - so the UI
    can say "a HackRF / an SDRplay is plugged in but nothing can drive it" instead of an empty list (issue #9). macOS:
    unknown, empty."""
    try:
        ids = _usb_ids_windows() if sys.platform == "win32" else _usb_ids_linux()
    except (OSError, AttributeError, ValueError):
        ids = []
    return sorted({f for vid, pid in ids if (f := usb_family(vid, pid))})
