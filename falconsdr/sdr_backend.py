"""SDR hardware: SoapySDR, native librtlsdr (Windows/macOS) and a simulated
device for testing without hardware.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import os
import socket
import struct
import subprocess
import sys
import threading
import time
import types
from abc import ABC, abstractmethod
from collections import deque
from pathlib import Path

import numpy as np

from .config import CONFIG_DIR
from .i18n import tr
from .io_diag_log import SdrIoDiagLogger

try:
    import SoapySDR
    from SoapySDR import SOAPY_SDR_CF32, SOAPY_SDR_RX
    HAVE_SOAPY = True
except ImportError:
    HAVE_SOAPY = False


def _librtlsdr_tier(path: Path) -> int:
    """2 = RTL-SDR Blog V4 Lite (V4L) + V4, 1 = Blog V4 only, 0 = legacy pre-V4 (e.g. distro 0.6.0)."""
    try:
        with path.open("rb") as f:
            data = f.read(8 * 1024 * 1024)
    except OSError:
        return 0
    if b"Blog V4L" in data:
        return 2
    if b"Blog V4" in data:
        return 1
    return 0


_LINUX_LOCAL_LIB_DIRS = ("/usr/local/lib", "/usr/local/lib64", "/usr/local/lib/x86_64-linux-gnu", "/usr/local/lib/aarch64-linux-gnu")
_LINUX_SYS_LIB_DIRS = ("/usr/lib/x86_64-linux-gnu", "/usr/lib/aarch64-linux-gnu", "/usr/lib64", "/usr/lib")


def _rtlsdr_lib_names() -> tuple[str, ...]:
    if sys.platform == "win32":
        return ("rtlsdr.dll", "librtlsdr.dll")
    if sys.platform == "darwin":
        return ("librtlsdr.dylib",)
    # Upstream osmocom/rtl-sdr 2.0.x (incl. 2.0.3 with V4L) bumped SONAME from .so.0 to .so.2.
    return ("librtlsdr.so.2", "librtlsdr.so.0", "librtlsdr.so")


def _resolve_linux_soname(name: str) -> Path | None:
    p = Path(name)
    if p.is_file():
        return p
    for d in (*_LINUX_LOCAL_LIB_DIRS, *_LINUX_SYS_LIB_DIRS):
        cand = Path(d) / name
        if cand.is_file():
            return cand
    try:
        out = subprocess.check_output(["ldconfig", "-p"], text=True, stderr=subprocess.DEVNULL, timeout=3)
        for line in out.splitlines():
            if line.strip().startswith(name + " ") and " => " in line:
                cand = Path(line.rsplit(" => ", 1)[-1].strip())
                if cand.is_file():
                    return cand
    except Exception:  # noqa: BLE001
        pass
    return None


def _discover_librtlsdr_candidates(pyrtlsdrlib_mod=None) -> list[tuple[int, Path]]:
    """Collect (priority, path) candidates for librtlsdr, deduplicated by realpath.

    Priority 0: bundled/app folder, LD_LIBRARY_PATH, /usr/local/lib (user builds from source - issue #20).
    Priority 1: system paths (find_library, /usr/lib, Homebrew).
    Priority 2: pyrtlsdrlib's bundled wheels (fallback; ships v0.9.0 from 2024 without V4L).
    """
    names = _rtlsdr_lib_names()
    raw: list[tuple[int, Path]] = []

    app_dirs: list[Path] = []
    if getattr(sys, "frozen", False) and getattr(sys, "_MEIPASS", None):
        app_dirs.append(Path(sys._MEIPASS))
    app_dirs += [Path(sys.executable).parent, Path(__file__).resolve().parent.parent]
    for folder in app_dirs:
        for n in names:
            p = folder / n
            if p.is_file():
                raw.append((0, p))

    if sys.platform != "win32":
        local_dirs = [Path(d) for d in os.environ.get("LD_LIBRARY_PATH", "").split(":") if d.strip()]
        local_dirs += [Path(d) for d in _LINUX_LOCAL_LIB_DIRS]
        for folder in local_dirs:
            for n in names:
                p = folder / n
                if p.is_file():
                    raw.append((0, p))

        if sys.platform == "darwin":
            for p in (Path("/opt/homebrew/lib/librtlsdr.dylib"), Path("/usr/local/lib/librtlsdr.dylib")):
                if p.is_file():
                    raw.append((1, p))
        else:
            for d in _LINUX_SYS_LIB_DIRS:
                for n in names:
                    p = Path(d) / n
                    if p.is_file():
                        raw.append((1, p))

    found = ctypes.util.find_library("rtlsdr")
    if found:
        resolved = _resolve_linux_soname(found) if sys.platform.startswith("linux") else Path(found)
        if resolved is not None and resolved.is_file():
            raw.append((1, resolved))

    if pyrtlsdrlib_mod is not None:
        try:
            for p in pyrtlsdrlib_mod.get_library_files():
                pp = Path(p)
                if pp.is_file():
                    raw.append((2, pp))
        except Exception:  # noqa: BLE001
            pass

    best: dict[str, tuple[int, Path]] = {}
    for prio, path in raw:
        try:
            real = os.path.realpath(str(path))
        except OSError:
            real = str(path)
        prev = best.get(real)
        if prev is None or prio < prev[0]:
            best[real] = (prio, path)
    return list(best.values())


def _load_rtlsdr_cdll(path_str: str, loader=ctypes.CDLL):
    add_dir = getattr(os, "add_dll_directory", None)
    if sys.platform == "win32" and loader is ctypes.CDLL and add_dir is not None:
        p = Path(path_str)
        if p.is_absolute() and p.parent.is_dir():
            with add_dir(str(p.parent)):
                return loader(path_str)
    return loader(path_str)


def _select_librtlsdr(candidates: list[tuple[int, Path]], *, env_override: str = "", loader=ctypes.CDLL) -> tuple[ctypes.CDLL | None, str]:
    """Load the most capable librtlsdr (V4L > V4 > legacy), preferring user/system builds over pyrtlsdrlib (issue #20).

    Comparing capability tiers prevents regressing to an ancient distro package (e.g. Debian 12 / Ubuntu 22.04
    librtlsdr0 0.6.0, which lacks even Blog V4) while letting a user's /usr/local/lib 2.0.3 or modern distro
    package win over pyrtlsdrlib's March-2024 build.
    """
    if env_override:
        # Explicit user override: never silently fall back to another library on error (gotcha 8/16).
        return _load_rtlsdr_cdll(env_override, loader), env_override
    ranked = sorted(candidates, key=lambda item: (-_librtlsdr_tier(item[1]), item[0]))
    for _prio, path in ranked:
        try:
            return _load_rtlsdr_cdll(str(path), loader), str(path)
        except OSError:
            continue
    return None, ""


# Fork-only librtlsdr symbols that pyrtlsdr 0.4.x binds unconditionally and calls in RtlSdr.open(),
# but that upstream osmocom/rtl-sdr (including 2.0.1 and 2.0.3 with V4L support) does not export.
# Bandwidth symbols are intentionally omitted: every pyrtlsdr version catches AttributeError there so
# set_bandwidth() can fall back to the real rtlsdr_set_tuner_bandwidth.
_OPTIONAL_RTLSDR_SYMS = frozenset({
    "rtlsdr_set_dithering", "rtlsdr_set_gpio_output", "rtlsdr_set_gpio_input",
    "rtlsdr_set_gpio_bit", "rtlsdr_get_gpio_bit", "rtlsdr_set_gpio_byte",
    "rtlsdr_get_gpio_byte", "rtlsdr_set_gpio_status",
})


class _CompatStub:
    restype = None
    argtypes = None

    def __call__(self, *_args) -> int:
        return 0


class _CompatRtlSdrDll:
    """Wraps a standard osmocom/rtl-sdr CDLL so pyrtlsdr works even when fork-only symbols are absent."""

    def __init__(self, dll: ctypes.CDLL):
        self._dll = dll

    def __getattr__(self, name: str):
        try:
            return getattr(self._dll, name)
        except AttributeError:
            if name in _OPTIONAL_RTLSDR_SYMS:
                stub = _CompatStub()
                setattr(self, name, stub)
                return stub
            raise


def _import_rtlsdr():
    """Import pyrtlsdr.RtlSdr using our ranked librtlsdr loader instead of letting pyrtlsdrlib always shadow system libs."""
    try:
        import pyrtlsdrlib as _pyrtlsdrlib
    except ImportError:
        _pyrtlsdrlib = None
    dll, lib_path = _select_librtlsdr(
        _discover_librtlsdr_candidates(_pyrtlsdrlib),
        env_override=os.environ.get("FALCONSDR_LIBRTLSDR", "").strip(),
    )
    if dll is None:
        from rtlsdr import RtlSdr as _RtlSdr
        return _RtlSdr, ""
    wrapped = _CompatRtlSdrDll(dll)
    if _pyrtlsdrlib is not None:
        orig_loader = _pyrtlsdrlib.load_librtlsdr
        _pyrtlsdrlib.load_librtlsdr = lambda: wrapped
        try:
            from rtlsdr import RtlSdr as _RtlSdr
            return _RtlSdr, lib_path
        finally:
            _pyrtlsdrlib.load_librtlsdr = orig_loader
    shim = types.ModuleType("pyrtlsdrlib")
    shim.load_librtlsdr = lambda: wrapped
    sys.modules["pyrtlsdrlib"] = shim
    try:
        from rtlsdr import RtlSdr as _RtlSdr
        return _RtlSdr, lib_path
    finally:
        if sys.modules.get("pyrtlsdrlib") is shim:
            del sys.modules["pyrtlsdrlib"]


# Native librtlsdr via pyrtlsdr (+ ranked system/bundled/pyrtlsdrlib loader - gotcha 16, issue #20).
# Broad except: a missing shared library raises OSError, not ImportError.
RTLSDR_LIB_PATH = ""
try:
    RtlSdr, RTLSDR_LIB_PATH = _import_rtlsdr()
    HAVE_RTLSDR_NATIVE = True
except Exception:  # noqa: BLE001
    HAVE_RTLSDR_NATIVE = False

#: config.device.driver value selecting RtlSdrBackend - deliberately distinct
#: from SoapySDR's own "rtlsdr" driver key, so both can coexist on Linux.
RTLSDR_NATIVE_DRIVER = "rtlsdr_native"

#: config.device.driver value selecting RtlTcpBackend: an RTL-SDR served over the network by rtl_tcp
#: (device_args "host=...,port=..."), gotcha 56.
RTLTCP_DRIVER = "rtl_tcp"
SPYSERVER_DRIVER = "spyserver"


# Reopening the dongle within seconds of closing it has crashed the process
# natively (segfault in the C driver, no traceback). The close time is kept in
# a file - the next open may be a new process - and a too-early open waits.
LAST_CLOSE_FILE = CONFIG_DIR / "sdr_last_close.txt"
_REOPEN_COOLDOWN_S = 3.0


#: RF gain range (dB) until a real device reports its own.
DEFAULT_GAIN_RANGE_DB = (0.0, 50.0)


class SdrBackend(ABC):
    @abstractmethod
    def set_frequency(self, freq_hz: float) -> None: ...

    @abstractmethod
    def set_gain(self, gain_mode: str, gain_db: float) -> None: ...

    @abstractmethod
    def read(self, num_samples: int) -> np.ndarray: ...

    @abstractmethod
    def close(self) -> None: ...

    label = "unknown"
    gain_range_db: tuple[float, float] = DEFAULT_GAIN_RANGE_DB
    antennas: tuple[str, ...] = ()

    def set_antenna(self, antenna: str) -> None:
        """Selects an antenna port on multi-port receivers (no-op when unsupported)."""
        pass


# Bias-tee powers the antenna input - only when the user switched it on for
# this dongle (DeviceConfig.bias_tee, off by default), and off again on
# close: on the RTL-SDR Blog V4 the state persists across opens. Off = all
# three keys (names differ between SoapyRTLSDR versions; on the V4 "offset
# tuning" is the bias-tee line) on every (re)configure; on = the two real
# bias-tee keys - offset tuning changes how other tuners tune.
_BIAS_TEE_ARG_KEYS = ("biastee", "bias_tee", "offset_tuning")
_BIAS_TEE_ON_KEYS = ("biastee", "bias_tee")


# SoapyRTLSDR stream args ("bufflen" = bytes per USB transfer, "buffers" = how many; other drivers ignore
# them). The driver streams through a retune, so what it queued meanwhile - and the transfer it was filling
# when the tuner moved - is the old frequency. With ~100 ms transfers that was ~250 ms (3.9 blocks) after
# every hop: the whole dwell read as the previous window, i.e. ghost peaks and slots that linger for
# nothing. Small transfers keep that to a few ms; many of them keep the ~220 ms of slack a stalled
# consumer needs (15 small ones overflowed 7 times in 12 s with 150 ms stalls, 64 never).
_SOAPY_TRANSFER_S = 0.0034
_SOAPY_SLACK_S = 0.22
_SOAPY_TIMEOUT = -1   # SOAPY_SDR_TIMEOUT

# The R820T/R828D tuner's gain steps (librtlsdr's table). pyrtlsdr snaps a requested gain to the nearest
# one, SoapyRTLSDR hands it over as is and librtlsdr rounds *up*: 30.4 dB was 29.7 on one path and 32.8
# on the other - about 1.2 dB more noise in every channel, against the same dBFS trigger. SoapyBackend
# snaps the same way. shortcut: SoapyRTLSDR reports neither tuner nor steps, so the table is applied to
# an "rtlsdr" device with a 49.6 dB maximum; other tuners (E4000...) pass through - read the steps from
# the device if Soapy ever exposes them.
_R82XX_GAINS_DB = (0.0, 0.9, 1.4, 2.7, 3.7, 7.7, 8.7, 12.5, 14.4, 15.7, 16.6, 19.7, 20.7, 22.9, 25.4,
                   28.0, 29.7, 32.8, 33.8, 36.4, 37.2, 38.6, 40.2, 42.1, 43.4, 43.9, 44.5, 48.0, 49.6)


def _soapy_stream_args(sample_rate: float) -> dict[str, str]:
    bufflen = min(262144, max(4096, round(sample_rate * _SOAPY_TRANSFER_S * 2 / 512) * 512))  # 2 bytes per sample, x512
    buffers = max(15, round(_SOAPY_SLACK_S * sample_rate * 2 / bufflen))
    return {"bufflen": str(bufflen), "buffers": str(buffers)}


class SoapyBackend(SdrBackend):
    label = "soapysdr"

    def __init__(self, driver: str, device_args: str, sample_rate: float, gain_mode: str, gain_db: float,
                 bias_tee: bool = False, antenna: str = ""):
        if not HAVE_SOAPY:
            raise RuntimeError("The python3-soapysdr module is not installed")
        self._wait_for_reopen_cooldown()
        # "auto" always opens with an explicit rtlsdr filter, never {}: that
        # gave ~10 dB different power on the same dongle (gotcha 16).
        args = {"driver": driver if driver and driver != "auto" else "rtlsdr"}
        if device_args:
            for kv in device_args.split(","):
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    k = k.strip()
                    if k in _BIAS_TEE_ARG_KEYS:
                        # Only the bias_tee setting powers the antenna - see _BIAS_TEE_ARG_KEYS.
                        continue
                    args[k] = v.strip()
        # A "k=v,k=v" string, not a dict: Ubuntu 26.04's python3-soapysdr
        # (0.8.1-7build1) silently matches no device when given a dict.
        args_str = ",".join(f"{k}={v}" for k, v in args.items())
        self.device = SoapySDR.Device(args_str)
        self.stream = None
        self.bias_tee = False  # on only once the device is fully set up (end of __init__)
        try:
            self._apply_bias_tee()
            self.sample_rate = sample_rate
            self.device.setSampleRate(SOAPY_SDR_RX, 0, sample_rate)
            try:
                actual_rate = float(self.device.getSampleRate(SOAPY_SDR_RX, 0) or 0)
                if actual_rate > 0:
                    self.sample_rate = actual_rate
            except Exception:
                pass
            self._gain_steps: tuple[float, ...] | None = None
            try:
                rng = self.device.getGainRange(SOAPY_SDR_RX, 0)
                self.gain_range_db = (rng.minimum(), rng.maximum())
                if args["driver"] == "rtlsdr" and abs(rng.maximum() - _R82XX_GAINS_DB[-1]) < 0.05:
                    self._gain_steps = _R82XX_GAINS_DB
            except Exception:
                pass
            try:
                self.antennas = tuple(str(a) for a in (self.device.listAntennas(SOAPY_SDR_RX, 0) or ()))
            except Exception:
                self.antennas = ()
            if antenna:
                try:
                    self.device.setAntenna(SOAPY_SDR_RX, 0, antenna)
                except Exception:
                    pass
            self.set_gain(gain_mode, gain_db)
            try:
                self.stream = self.device.setupStream(SOAPY_SDR_RX, SOAPY_SDR_CF32, [0], _soapy_stream_args(self.sample_rate))
            except Exception:
                # A driver that rejects the args still opens - they only shape latency and slack.
                self.stream = self.device.setupStream(SOAPY_SDR_RX, SOAPY_SDR_CF32)
            self.device.activateStream(self.stream)
            try:
                self.stream_mtu = self.device.getStreamMTU(self.stream)
            except Exception:
                self.stream_mtu = None
            # Grown in read() so a whole chunk fits in one readStream() call.
            self._buf = np.empty(65536, dtype=np.complex64)
            self._io_diag = SdrIoDiagLogger()
            if bias_tee:
                self.bias_tee = True
                self._apply_bias_tee()
        except Exception:
            self.close()
            raise

    def _apply_bias_tee(self, on: bool | None = None) -> None:
        on = self.bias_tee if on is None else on
        for key in _BIAS_TEE_ON_KEYS if on else _BIAS_TEE_ARG_KEYS:
            try:
                self.device.writeSetting(key, "true" if on else "false")
            except Exception:
                pass

    def set_frequency(self, freq_hz: float) -> None:
        self.device.setFrequency(SOAPY_SDR_RX, 0, freq_hz)
        # Some driver builds re-derive the bias-tee on retune - re-assert it.
        self._apply_bias_tee()
        self._flush_stream()

    def set_antenna(self, antenna: str) -> None:
        if not antenna:
            return
        self.device.setAntenna(SOAPY_SDR_RX, 0, antenna)
        self._apply_bias_tee()
        self._flush_stream()

    def _flush_stream(self) -> None:
        """Drops the old frequency's samples (see _SOAPY_TRANSFER_S): everything the driver has queued,
        then the two transfers that were in flight while the tuner moved."""
        buf = self._buf[:16384]
        for _ in range(256):  # bounded: a driver answering errors forever must not hang the retune
            if self.device.readStream(self.stream, [buf], buf.size, timeoutUs=0).ret in (0, _SOAPY_TIMEOUT):
                break
        skip = min(2 * (self.stream_mtu or 8192), int(self.sample_rate * 0.1))
        deadline = time.monotonic() + 1.0
        while skip > 0 and time.monotonic() < deadline:
            n = min(skip, buf.size)
            sr = self.device.readStream(self.stream, [buf[:n]], n, timeoutUs=200_000)
            if sr.ret > 0:
                skip -= sr.ret

    def set_gain(self, gain_mode: str, gain_db: float) -> None:
        if gain_mode == "auto":
            try:
                self.device.setGainMode(SOAPY_SDR_RX, 0, True)
                return
            except Exception:
                pass
        try:
            self.device.setGainMode(SOAPY_SDR_RX, 0, False)
        except Exception:
            pass
        if self._gain_steps:
            gain_db = min(self._gain_steps, key=lambda step: abs(step - gain_db))
        self.device.setGain(SOAPY_SDR_RX, 0, gain_db)

    def read(self, num_samples: int) -> np.ndarray:
        """Reads exactly ``num_samples`` or raises. The buffer grows to fit
        the whole chunk: a second readStream() call per tick doubled the read
        time (measured ~54 ms against a 30 ms budget).
        """
        if num_samples > self._buf.size:
            self._buf = np.empty(num_samples, dtype=np.complex64)
        out = np.empty(num_samples, dtype=np.complex64)
        got = 0
        calls = 0
        read_start = time.monotonic()
        deadline = read_start + 1.0
        while got < num_samples and time.monotonic() < deadline:
            chunk = min(num_samples - got, self._buf.size)
            sr = self.device.readStream(self.stream, [self._buf[:chunk]], chunk, timeoutUs=200_000)
            calls += 1
            if sr.ret > 0:
                out[got:got + sr.ret] = self._buf[:sr.ret]
                got += sr.ret
            elif sr.ret < 0:
                # Error code (e.g. overflow): what follows may not be contiguous
                # with what we have. Only logged for now (io_diag_log.py).
                self._io_diag.record_error(sr.ret, calls, got, num_samples)
        self._io_diag.record_read(time.monotonic() - read_start, calls)
        if got < num_samples:
            # Short after 1 s for a ~30 ms chunk: dead or starved stream. Raise
            # (gotcha 8), so a trickling dongle reconnects too instead of
            # scanning a truncated buffer forever.
            raise RuntimeError(
                f"SDR stream is delivering too little data ({got}/{num_samples} samples) "
                "- device disconnected or not responding"
            )
        return out[:got]

    def close(self) -> None:
        if self.stream is not None:
            try:
                self.device.deactivateStream(self.stream)
                self.device.closeStream(self.stream)
            except Exception:
                pass
            self.stream = None
        self._apply_bias_tee(False)  # never leave the antenna powered once FalconSDR lets go
        # Closing the stream leaves the device itself open, and so the USB interface claimed: the same
        # process could not open it again another way (Access method) - librtlsdr failed with "busy".
        # Device.close() unmakes once and flags the object, so its __del__ doesn't do it a second time (older
        # bindings have no close(): unmake directly).
        try:
            close = getattr(self.device, "close", None)
            close() if close else SoapySDR.Device.unmake(self.device)
        except Exception:
            pass
        self._record_close_time()

    @staticmethod
    def _record_close_time() -> None:
        """Best-effort: stores the close time for the next open's cooldown."""
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            LAST_CLOSE_FILE.write_text(str(time.time()), encoding="utf-8")
        except OSError:
            pass

    @staticmethod
    def _wait_for_reopen_cooldown() -> None:
        try:
            last_close = float(LAST_CLOSE_FILE.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return  # no record - nothing to wait for
        remaining = _REOPEN_COOLDOWN_S - (time.time() - last_close)
        if remaining > 0:
            time.sleep(remaining)

    @staticmethod
    def enumerate_devices() -> list[dict]:
        if not HAVE_SOAPY:
            return []
        try:
            devices = [dict(r) for r in SoapySDR.Device.enumerate()]
        except Exception:
            return []
        # soapysdr-module-audio lists sound cards as SDRs (gotcha 4).
        return [d for d in devices if d.get("driver") != "audio"]


# SoapyRTLSDR's own CF32 mapping, so dBFS levels (and every tuned threshold)
# match across backends - pyrtlsdr's (i / 127.5 - 1) differs slightly.
_RTLSDR_LUT = ((np.arange(256, dtype=np.float32) - 127.4) / 128.0).astype(np.float32)

# Bulk transfers not a multiple of the 512 B USB packet cause overflows on
# some libusb backends; read() rounds up and carries the remainder over.
_RTLSDR_READ_GRANULE_BYTES = 512
_ASYNC_BUFFERS = 15                # 15 transfers = ~200 ms of IQ may wait in the USB queue
_ASYNC_BUFFER_S = 0.0136           # one transfer = this much IQ (65536 bytes at 2.4 MS/s)
_STREAM_STOP_TIMEOUT_S = 3.0
_ASYNC_AFTER_READS = 8             # blocking reads on one frequency before the stream takes over


class _StreamNotStarted(RuntimeError):
    """The async stream ended before it delivered anything."""


class StreamFault(RuntimeError):
    """librtlsdr's continuous stream crashed inside the native code (on Windows ctypes turns an
    access violation into an OSError). The engine switches the stream off and reopens the dongle."""


# "The continuous stream is (or was) running in process <pid>": written when a stream first starts, removed
# when the backend closes cleanly. One still there when the next run opens the dongle means that run died
# while streaming (a segfault no exception shows) - the stream then stays off for the new run, which breaks a
# crash loop. A kill or power cut looks the same: that costs one run without the stream, never more.
_STREAM_MARKER = CONFIG_DIR / "rtlsdr_stream.active"


def _stream_marker_stale() -> bool:
    try:
        return _STREAM_MARKER.read_text(encoding="utf-8").strip() != str(os.getpid())
    except OSError:
        return False


def _stream_marker_set() -> None:
    try:
        _STREAM_MARKER.parent.mkdir(parents=True, exist_ok=True)
        _STREAM_MARKER.write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pass


def _stream_marker_clear() -> None:
    try:
        _STREAM_MARKER.unlink(missing_ok=True)
    except OSError:
        pass


class _StreamStats:
    """How much of a stream's wall time its samples cover. A late callback is not a loss (the data
    waits in the USB queue), so the lag - wall time since the first callback minus the time the
    samples received so far span - is taken as its minimum per 2 s block, and the loss is how far
    that minimum has risen since the first block."""

    def __init__(self, sample_rate: float):
        self.rate = max(1.0, sample_rate)
        self.t0: float | None = None
        self.samples = 0
        self.first_min: float | None = None
        self.block_min = float("inf")
        self.block_end = 0.0
        self.lost_s = 0.0
        self.streamed_s = 0.0

    def add(self, now: float, nbytes: int) -> None:
        if self.t0 is None:
            self.t0, self.block_end = now, now + 2.0
        self.samples += nbytes // 2
        self.block_min = min(self.block_min, (now - self.t0) - self.samples / self.rate)
        if now >= self.block_end:
            if self.first_min is None:
                self.first_min = self.block_min
            else:
                self.lost_s = max(self.lost_s, self.block_min - self.first_min)
            self.streamed_s = now - self.t0
            self.block_min, self.block_end = float("inf"), now + 2.0


class RtlSdrBackend(SdrBackend):
    """RTL-SDR through librtlsdr directly (gotcha 16). Same contract as
    SoapyBackend: bias-tee off on open and every retune, reopen cooldown,
    read() raises instead of returning short. AcquisitionThread calls read_raw() back to back.

    Blocking reads (rtlsdr_read_sync) leave the dongle without a pending USB transfer between two
    calls, and it drops samples then (~1-3 % of the time, a splice every 30 ms: a buzz, and a voice
    pitched up by the lost fraction). So once the scanner has stayed on one frequency for
    _ASYNC_AFTER_READS reads - a transmission, a recording - a stream (rtlsdr_read_async: 15 x 64 KiB
    transfers always queued, ~200 ms of slack for a stalled process) takes over. It is stopped at
    every retune and gain step, which also throws away data of the old frequency; while hopping
    between windows the plain reads are kept, so scan speed is unchanged.
    """
    label = RTLSDR_NATIVE_DRIVER
    _stream_fault: BaseException | None = None   # an exception that ended the stream thread
    _manual_gain = False                         # the tuner is in manual gain mode
    _faulted = False                             # the native stream code crashed: close() must not trust it
    async_disabled_reason = ""                   # set when the stream was switched off at open (engine tells the user)

    def __init__(self, device_args: str, sample_rate: float, gain_mode: str, gain_db: float,
                 bias_tee: bool = False, async_read: bool = True):
        if not HAVE_RTLSDR_NATIVE:
            raise RuntimeError("The pyrtlsdr/pyrtlsdrlib modules are not installed")
        self._async = bool(async_read)
        if self._async and _stream_marker_stale():
            self._async = False
            self.async_disabled_reason = "previous run ended while streaming"
            _stream_marker_clear()
        self._sync_reads = 0             # blocking reads since the last retune/gain step
        self._stream_thread: threading.Thread | None = None
        self._stream_cb = None           # the ctypes callback must outlive the stream
        self._stream_cond = threading.Condition()
        self._stream_chunks: deque[bytes] = deque()
        self._stream_buffered = 0
        self._stream_max_bytes = max(256 * 1024, int(sample_rate * 2 * 2.0))  # cap at ~2 s of raw IQ
        self._stream_error: int | None = None
        self._stream_stopping = False
        self._stream_stats = _StreamStats(sample_rate)
        SoapyBackend._wait_for_reopen_cooldown()
        args = dict(kv.split("=", 1) for kv in (device_args or "").split(",") if "=" in kv)
        args = {k.strip(): v.strip() for k, v in args.items()}
        if args.get("index", "").isdigit():  # dongles without a serial of their own (enumerate_devices)
            self.device = RtlSdr(device_index=int(args["index"]))
        elif args.get("serial"):
            self.device = RtlSdr(serial_number=args["serial"])
        else:
            self.device = RtlSdr()
        # pyrtlsdr <= 0.5.2 defines num_bytes_read as a class attribute; with two
        # dongles reading concurrently they overwrite each other's count (issue #22).
        self.device.num_bytes_read = ctypes.c_int32(0)
        self.bias_tee = False  # on only once the device is fully set up (below)
        try:
            self.device.set_bias_tee(False)
            self.sample_rate = sample_rate
            self.device.sample_rate = sample_rate
            gains = self.device.get_gains()  # tenths of a dB
            if gains:
                self.gain_range_db = (min(gains) / 10.0, max(gains) / 10.0)
            self.set_gain(gain_mode, gain_db)
        except Exception:
            self.device.close()
            raise
        self._carry = np.empty(0, dtype=np.uint8)
        self._io_diag = SdrIoDiagLogger()
        if bias_tee:
            self.bias_tee = True
            self.device.set_bias_tee(True)

    def set_frequency(self, freq_hz: float) -> None:
        was_streaming = self._stream_thread is not None
        try:
            self._stop_stream()
            self.device.center_freq = int(freq_hz)
            # See SoapyBackend.set_frequency() - re-asserted on every retune.
            self.device.set_bias_tee(self.bias_tee)
        except OSError as exc:  # a native crash right after a stream ran (issue #14: access violation, Windows)
            # LibUSBError subclasses OSError; only a plain OSError (ctypes access violation) after an active stream is a StreamFault.
            if not (self._async and was_streaming and type(exc) is OSError):
                raise
            self._faulted = True
            raise StreamFault(str(exc)) from exc
        # Leftover bytes belong to the previous frequency.
        self._carry = np.empty(0, dtype=np.uint8)

    def set_gain(self, gain_mode: str, gain_db: float) -> None:
        was_streaming = self._stream_thread is not None
        try:
            if was_streaming and gain_mode != "auto" and self._manual_gain:
                self._step_gain(gain_db)
                return
            self._stop_stream()
            # pyrtlsdr's set_gain() already picks the nearest supported step.
            self.device.set_gain("auto" if gain_mode == "auto" else gain_db)
            self._manual_gain = gain_mode != "auto"
        except OSError as exc:
            if not (self._async and was_streaming and type(exc) is OSError):
                raise
            self._faulted = True
            raise StreamFault(str(exc)) from exc

    def _step_gain(self, gain_db: float) -> None:
        """Another manual gain while the stream runs on, as rtl_tcp does it: stopping the stream for it cut ~100 ms out of
        the voice. Not pyrtlsdr's set_gain(): it switches to manual mode again, which drops the gain to 0 dB for a moment."""
        from rtlsdr.librtlsdr import librtlsdr
        tenths = min(self.device.get_gains(), key=lambda g: abs(g - 10 * gain_db))
        if librtlsdr.rtlsdr_set_tuner_gain(self.device.dev_p, int(tenths)) < 0:
            raise RuntimeError("RTL-SDR did not take the gain - device disconnected or not responding")

    def read(self, num_samples: int) -> np.ndarray:
        return self.to_iq(self.read_raw(num_samples))

    @staticmethod
    def to_iq(raw: np.ndarray) -> np.ndarray:
        """Raw unsigned 8-bit I/Q bytes -> CF32 (the same scaling as SoapyBackend)."""
        return _RTLSDR_LUT[raw].view(np.complex64)

    def read_raw(self, num_samples: int) -> np.ndarray:
        """The next 2 * num_samples bytes, unconverted. AcquisitionThread calls this and converts on
        the consumer's side: the conversion takes ~0.4 ms, and during that time no transfer is
        outstanding, so the dongle's FIFO overflows - ~1.5 % of the samples lost, a splice in the IQ
        every 30 ms (audible as a buzz, and the audio stream runs short of real time)."""
        if self._async and self._stream_thread is None and self._sync_reads >= _ASYNC_AFTER_READS:
            try:
                self._start_stream()
            except OSError as exc:  # a crash inside the library, not a refusal: the handle can't be trusted
                self._faulted = True
                raise StreamFault(str(exc)) from exc
            except Exception as exc:  # e.g. the library can't do it: keep scanning with blocking reads
                self._give_up_streaming(exc)
        need = 2 * num_samples - self._carry.size
        read_start = time.monotonic()
        if need > 0:
            raw = None
            if self._stream_thread is not None:
                try:
                    raw = self._read_stream(need)
                except _StreamNotStarted as exc:
                    self._give_up_streaming(exc)
            if raw is None:
                self._sync_reads += 1
                request = -(-need // _RTLSDR_READ_GRANULE_BYTES) * _RTLSDR_READ_GRANULE_BYTES
                try:
                    # Raises on an unplugged device or a short read, like SoapyBackend.
                    raw = np.ctypeslib.as_array(self.device.read_bytes(request)).copy()
                except Exception as exc:
                    raise RuntimeError(f"RTL-SDR read failed - device disconnected or not responding ({exc})") from exc
            data = np.concatenate((self._carry, raw)) if self._carry.size else raw
        else:
            data = self._carry
        self._io_diag.record_read(time.monotonic() - read_start, 1)
        used = 2 * num_samples
        self._carry = data[used:]
        return data[:used]

    # -- async stream ----------------------------------------------------
    def _give_up_streaming(self, reason: Exception) -> None:
        """The stream could not start (it never delivered a byte): from now on blocking reads only.
        Raising instead would make the engine reconnect and fail again, forever, on such a machine."""
        print(f"[rtlsdr] async stream unavailable ({reason}) - using blocking reads", flush=True)
        self._async = False
        self._stream_thread = None
        self._stream_cb = None
        with self._stream_cond:
            self._stream_chunks.clear()
            self._stream_buffered = 0

    @staticmethod
    def _async_buffer_bytes(sample_rate: float) -> int:
        """One transfer = ~13.6 ms of IQ whatever the rate (a multiple of 512): fixed 64 KiB would
        make 250 kS/s arrive in 131 ms bursts."""
        return max(4096, min(262144, round(sample_rate * 2 * _ASYNC_BUFFER_S / 512) * 512))

    def _start_stream(self) -> None:
        from rtlsdr.librtlsdr import librtlsdr, rtlsdr_read_async_cb_t
        dev_p = self.device.dev_p
        with self._stream_cond:
            self._stream_chunks.clear()
            self._stream_buffered = 0
            self._stream_error, self._stream_stopping = None, False
            self._stream_fault = None
        self._stream_stats = _StreamStats(self.sample_rate)
        stats = self._stream_stats
        buffer_bytes = self._async_buffer_bytes(self.sample_rate)
        max_bytes = getattr(self, "_stream_max_bytes", max(256 * 1024, int(self.sample_rate * 2 * 2.0)))

        def on_data(buf, length, _ctx):  # runs in the stream thread, GIL held: copy and queue only
            data = ctypes.string_at(buf, length)
            stats.add(time.monotonic(), length)
            with self._stream_cond:
                self._stream_chunks.append(data)
                self._stream_buffered += len(data)
                while self._stream_buffered > max_bytes and len(self._stream_chunks) > 1:
                    self._stream_buffered -= len(self._stream_chunks.popleft())
                self._stream_cond.notify()

        self._stream_cb = rtlsdr_read_async_cb_t(on_data)
        callback = self._stream_cb

        def run() -> None:
            try:
                result = librtlsdr.rtlsdr_read_async(dev_p, callback, self, _ASYNC_BUFFERS, buffer_bytes)
            except Exception as exc:  # noqa: BLE001 - an access violation in the library: tell the reader
                with self._stream_cond:
                    self._stream_fault = exc
                    self._stream_cond.notify_all()
                return
            with self._stream_cond:
                if not self._stream_stopping:
                    self._stream_error = result if result < 0 else -1  # ended by itself = the device is gone
                self._stream_cond.notify_all()

        librtlsdr.rtlsdr_reset_buffer(dev_p)
        _stream_marker_set()
        self._stream_thread = threading.Thread(target=run, name="rtlsdr-stream", daemon=True)
        self._stream_thread.start()

    def _stop_stream(self) -> None:
        thread = getattr(self, "_stream_thread", None)
        self._sync_reads = 0
        if thread is None:
            return
        from rtlsdr.librtlsdr import librtlsdr
        with self._stream_cond:
            self._stream_stopping = True
        deadline = time.monotonic() + _STREAM_STOP_TIMEOUT_S
        while thread.is_alive() and time.monotonic() < deadline:
            try:
                librtlsdr.rtlsdr_cancel_async(self.device.dev_p)  # fails until the stream is really running: retry
            except OSError as exc:
                self._faulted = True
                self._stream_thread = None
                self._stream_cb = None
                raise StreamFault(str(exc)) from exc
            thread.join(0.05)
        with self._stream_cond:
            self._stream_chunks.clear()
            self._stream_buffered = 0
        if thread.is_alive():
            # Keep self._stream_thread set so close() also sees the stuck stream and refuses to free dev_p underneath it.
            raise RuntimeError("RTL-SDR stream did not stop - device not responding")
        self._stream_thread = None
        self._stream_cb = None

    def _read_stream(self, need: int) -> np.ndarray:
        parts: list[bytes] = []
        got = 0
        deadline = time.monotonic() + 1.0
        with self._stream_cond:
            while got < need:
                if self._stream_fault is not None:
                    self._faulted = True
                    raise StreamFault(str(self._stream_fault)) from self._stream_fault
                if self._stream_chunks:
                    chunk = self._stream_chunks.popleft()
                    self._stream_buffered = max(0, self._stream_buffered - len(chunk))
                    parts.append(chunk)
                    got += len(chunk)
                    continue
                if self._stream_error is not None and self._stream_stats.samples == 0:
                    raise _StreamNotStarted(f"error {self._stream_error}")
                if self._stream_error is not None:
                    raise RuntimeError(f"RTL-SDR stream failed - device disconnected or not responding ({self._stream_error})")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError("RTL-SDR stream delivered no data - device disconnected or not responding")
                self._stream_cond.wait(remaining)
        return np.frombuffer(b"".join(parts), dtype=np.uint8)

    @property
    def streaming(self) -> bool:
        return self._stream_thread is not None

    def stream_stats(self) -> tuple[float, float]:
        """(seconds of the last/current stream that no sample covers, seconds it ran)."""
        return self._stream_stats.lost_s, self._stream_stats.streamed_s

    def close(self) -> None:
        try:
            if not self._faulted:  # after a crash in the library, asking it to stop the stream would crash again
                self._stop_stream()
            stream_stuck = False
        except Exception:
            stream_stuck = True
        if not stream_stuck and not self._faulted and getattr(self.device, "device_opened", True):
            try:
                self.device.set_bias_tee(False)  # never leave the antenna powered once FalconSDR lets go
            except Exception:
                pass
        if not stream_stuck:  # freeing the device under a running rtlsdr_read_async could crash the process
            try:
                self.device.close()
            except Exception:
                pass
            _stream_marker_clear()
        SoapyBackend._record_close_time()

    @staticmethod
    def enumerate_devices() -> list[dict]:
        if not HAVE_RTLSDR_NATIVE:
            return []
        try:
            from rtlsdr.librtlsdr import librtlsdr
            count = librtlsdr.rtlsdr_get_device_count()
        except Exception:
            return []
        # One by one: pyrtlsdr's get_device_serial_addresses() fails as a whole
        # when one dongle can't be opened (in use, no WinUSB driver) - reported
        # with 10 dongles on Windows, none could be picked.
        serials: list[str | None] = []
        for i in range(count):
            try:
                serials.append(_read_serial(librtlsdr, i))
            except Exception:
                serials.append(None)
        devices = []
        for i, serial in enumerate(serials):
            # No commas in the label - Controller.devices() joins every key into one
            # "k=v,k=v" device_args string.
            if serial and serials.count(serial) == 1:  # by serial: survives replugging
                devices.append({"driver": RTLSDR_NATIVE_DRIVER, "label": f"RTL-SDR (librtlsdr) SN {serial}", "serial": serial})
                continue
            # Most dongles ship with serial 00000001 - only the USB order tells them apart.
            label = (tr("RTL-SDR #{n} (librtlsdr) SN {serial} - same serial as another dongle").format(n=i + 1, serial=serial)
                     if serial else tr("RTL-SDR #{n} (librtlsdr) - in use or no WinUSB driver").format(n=i + 1))
            devices.append({"driver": RTLSDR_NATIVE_DRIVER, "label": label, "index": str(i)})
        return devices


# ---------------------------------------------------------------- rtl_tcp (network RTL-SDR)
RTLTCP_DEFAULT_PORT = 1234
_RTLTCP_MAGIC = b"RTL0"
_RTLTCP_CONNECT_S = 5.0
_RTLTCP_READ_TIMEOUT_S = 2.0
# rtl_tcp commands: 1 byte code + 4 bytes big-endian value.
_RTLTCP_FREQ, _RTLTCP_RATE, _RTLTCP_GAIN_MODE, _RTLTCP_GAIN, _RTLTCP_BIAS_TEE = 0x01, 0x02, 0x03, 0x04, 0x0E
# Tuner gains (tenths of a dB) by the tuner id of the greeting (librtlsdr's tables).
_RTLTCP_R82XX_GAINS = (0, 9, 14, 27, 37, 77, 87, 125, 144, 157, 166, 197, 207, 229, 254, 280, 297, 328, 338, 364,
                       372, 386, 402, 421, 434, 439, 445, 480, 496)
_RTLTCP_GAINS = {1: (-10, 15, 40, 65, 90, 115, 140, 165, 190, 215, 240, 290, 340, 420),   # E4000
                 2: (-99, -40, 71, 179, 192),                                              # FC0012
                 5: _RTLTCP_R82XX_GAINS, 6: _RTLTCP_R82XX_GAINS}                           # R820T, R828D (RTL-SDR Blog V4)
#: IQ that arrives after a retune command still belongs to the old frequency: the command runs on the server and a USB
#: transfer (~55 ms at 2.4 MS/s) plus the network's queues are in front of the first clean sample. Everything that
#: arrives within this many seconds of the command is dropped (by the clock, not by byte count: a backlog the server
#: built up while this side was stalled arrives faster than real time and would slip past a byte count). Measured on a
#: V4 over a LAN: nothing dropped = up to 3 old 30 ms blocks, 0.1 s = none; 0.15 s keeps a margin for Wi-Fi (gotcha 56).
_RTLTCP_STALE_S = 0.15
#: The sample rates librtlsdr takes; rtl_tcp ignores a refusal and goes on at the old rate, so check here.
_RTLTCP_RATE_RANGES_HZ = ((225_001, 300_000), (900_001, 3_200_000))


def parse_rtl_tcp_args(device_args: str) -> tuple[str, int]:
    """("host=192.168.1.5,port=1234") -> (host, port); the port defaults to 1234."""
    args = dict(kv.split("=", 1) for kv in (device_args or "").split(",") if "=" in kv)
    host = args.get("host", "").strip()
    if not host:
        raise RuntimeError(tr("No rtl_tcp address set - enter the host (and port) of the rtl_tcp server."))
    try:
        port = int(args.get("port", "") or RTLTCP_DEFAULT_PORT)
    except ValueError:
        port = 0
    if not 0 < port < 65536:
        raise RuntimeError(tr("The rtl_tcp port must be a number between 1 and 65535."))
    return host, port


class RtlTcpBackend(SdrBackend):
    """An RTL-SDR on another computer, through its rtl_tcp server (gotcha 56). Same contract as RtlSdrBackend:
    raw 8-bit IQ from read_raw() (AcquisitionThread converts it with to_iq()), bias-tee only when the user switched
    it on and off again on close, read() raises instead of returning short.

    rtl_tcp streams continuously and runs retune/gain commands on its own thread, so set_frequency() returns at
    once and the IQ already received - and the next _RTLTCP_STALE_S of it - is the old frequency: it is dropped.
    The server takes one client at a time; the stream is plain, unauthenticated TCP (a trusted LAN only)."""
    label = RTLTCP_DRIVER
    to_iq = staticmethod(RtlSdrBackend.to_iq)

    def __init__(self, device_args: str, sample_rate: float, gain_mode: str, gain_db: float, bias_tee: bool = False):
        host, port = parse_rtl_tcp_args(device_args)
        if not any(lo <= sample_rate <= hi for lo, hi in _RTLTCP_RATE_RANGES_HZ):
            raise RuntimeError(tr("An RTL-SDR captures 0.23-0.30 or 0.90-3.20 MHz; {rate:g} MHz is not possible - change the capture width.")
                               .format(rate=sample_rate / 1e6))
        self.addr = f"{host}:{port}"
        self.sample_rate = sample_rate
        self.bias_tee = False  # on only once everything else is set up, like the other backends
        self._discard_until = 0.0  # time.monotonic() until which the IQ is still the old frequency's
        self._discard_odd = False  # keeps 2-byte (I, Q) alignment across arbitrary TCP recv() sizes while discarding
        self._gains: tuple[int, ...] | None = None
        self._sock: socket.socket | None = None
        try:
            self._sock = socket.create_connection((host, port), timeout=_RTLTCP_CONNECT_S)
        except OSError as exc:
            raise RuntimeError(tr("Can't connect to rtl_tcp at {addr} ({error}).").format(addr=self.addr, error=exc)) from exc
        try:
            self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 21)
            self._sock.settimeout(_RTLTCP_CONNECT_S)
            try:
                greeting = self._recv_exact(12)
            except (OSError, RuntimeError) as exc:  # a second client waits unanswered in the server's backlog
                raise RuntimeError(tr("rtl_tcp at {addr} didn't answer - it serves one program at a time; is another one connected?")
                                   .format(addr=self.addr)) from exc
            if greeting[:4] != _RTLTCP_MAGIC:
                raise RuntimeError(tr("{addr} is not an rtl_tcp server (wrong greeting).").format(addr=self.addr))
            self.tuner_type = struct.unpack(">I", greeting[4:8])[0]
            self._gains = _RTLTCP_GAINS.get(self.tuner_type)
            if self._gains:
                self.gain_range_db = (min(self._gains) / 10.0, max(self._gains) / 10.0)
            self._sock.settimeout(_RTLTCP_READ_TIMEOUT_S)
            self._send(_RTLTCP_RATE, int(sample_rate))
            self.set_gain(gain_mode, gain_db)
            if bias_tee:
                self.bias_tee = True
                self._send(_RTLTCP_BIAS_TEE, 1)
        except BaseException:
            self._close_socket()
            raise

    # -- commands --------------------------------------------------------
    def _send(self, command: int, value: int) -> None:
        try:
            self._sock.sendall(struct.pack(">BI", command, value & 0xFFFFFFFF))
        except OSError as exc:
            raise RuntimeError(tr("rtl_tcp connection lost ({error})").format(error=exc)) from exc

    def set_frequency(self, freq_hz: float) -> None:
        self._send(_RTLTCP_FREQ, int(freq_hz))
        if self.bias_tee:  # like the other backends: some drivers re-derive the bias-tee on a retune
            self._send(_RTLTCP_BIAS_TEE, 1)
        self._drain()  # what already arrived is the old frequency; so is the next _RTLTCP_STALE_S of the stream
        self._discard_until = time.monotonic() + _RTLTCP_STALE_S

    def set_gain(self, gain_mode: str, gain_db: float) -> None:
        if gain_mode == "auto":
            self._send(_RTLTCP_GAIN_MODE, 0)
            return
        tenths = round(gain_db * 10)
        if self._gains:  # the nearest step the tuner has, like pyrtlsdr's set_gain()
            tenths = min(self._gains, key=lambda g: abs(g - tenths))
        self._send(_RTLTCP_GAIN_MODE, 1)
        self._send(_RTLTCP_GAIN, tenths)

    # -- samples ---------------------------------------------------------
    @property
    def streaming(self) -> bool:
        """Always: the spacing of reads says nothing about lost samples here (what a late read finds is waiting in
        the socket, not lost), so AcquisitionThread must not report it as IQ loss. Loss on the server side
        (rtl_tcp drops buffers when a client is too slow) is not visible from here."""
        return True

    def read(self, num_samples: int) -> np.ndarray:
        return self.to_iq(self.read_raw(num_samples))

    def read_raw(self, num_samples: int) -> np.ndarray:
        """Exactly 2 * num_samples bytes of IQ (unconverted); raises when the stream stops."""
        try:
            while time.monotonic() < self._discard_until:
                dropped = self._sock.recv(1 << 16)
                if not dropped:
                    raise RuntimeError(tr("rtl_tcp closed the connection"))
                if len(dropped) & 1:
                    self._discard_odd = not self._discard_odd
            if self._discard_odd:
                # Re-align to a 2-byte (I, Q) sample boundary; otherwise I and Q stay swapped (mirrored spectrum).
                self._recv_exact(1)
                self._discard_odd = False
            return np.frombuffer(self._recv_exact(2 * num_samples), dtype=np.uint8)
        except socket.timeout as exc:
            raise RuntimeError(tr("rtl_tcp sent no data for {s:g} s - connection lost or the server is not responding").format(
                s=_RTLTCP_READ_TIMEOUT_S)) from exc
        except OSError as exc:
            raise RuntimeError(tr("rtl_tcp connection lost ({error})").format(error=exc)) from exc

    def _recv_exact(self, n: int) -> bytes:
        buf = bytearray(n)
        view, got = memoryview(buf), 0
        while got < n:
            k = self._sock.recv_into(view[got:])
            if k == 0:
                raise RuntimeError(tr("rtl_tcp closed the connection"))
            got += k
        return buf

    def _drain(self) -> None:
        """Throws away everything already received (not blocking)."""
        self._sock.setblocking(False)
        try:
            for _ in range(64):  # a bound, in case a fast source never lets the buffer run empty
                dropped = self._sock.recv(1 << 20)
                if not dropped:
                    break
                if len(dropped) & 1:
                    self._discard_odd = not self._discard_odd
        except (BlockingIOError, InterruptedError):
            pass
        except OSError:
            pass  # the next read reports it
        finally:
            self._sock.settimeout(_RTLTCP_READ_TIMEOUT_S)

    def _close_socket(self) -> None:
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()

    def close(self) -> None:
        if self._sock is not None and self.bias_tee:
            try:
                self._send(_RTLTCP_BIAS_TEE, 0)  # never leave the antenna powered once FalconSDR lets go
                # Closing with unread stream data sends a reset, which can discard that command before the
                # server reads it (Windows did): end our side, read until the server hangs up (<= 1 s).
                self._sock.shutdown(socket.SHUT_WR)
                self._sock.settimeout(0.2)
                deadline = time.monotonic() + 1.0
                while self._sock.recv(65536) and time.monotonic() < deadline:
                    pass
            except (RuntimeError, OSError):
                pass
        self._close_socket()


# ---------------------------------------------------------------- SpyServer (network Airspy / RTL-SDR)
_SPYSERVER_DEFAULT_PORT = 5555
_SPYSERVER_PROTOCOL_VERSION = (2 << 24) | (0 << 16) | 1700
_SPYSERVER_CMD_HELLO = 0
_SPYSERVER_CMD_SET_SETTING = 2
_SPYSERVER_SETTING_STREAMING_MODE = 0
_SPYSERVER_SETTING_STREAMING_ENABLED = 1
_SPYSERVER_SETTING_GAIN = 2
_SPYSERVER_SETTING_IQ_FORMAT = 100
_SPYSERVER_SETTING_IQ_FREQUENCY = 101
_SPYSERVER_SETTING_IQ_DECIMATION = 102
_SPYSERVER_SETTING_IQ_DIGITAL_GAIN = 103
_SPYSERVER_STREAM_MODE_IQ_ONLY = 1
_SPYSERVER_FORMAT_UINT8 = 1
_SPYSERVER_FORMAT_INT16 = 2
_SPYSERVER_FORMAT_FLOAT = 4
_SPYSERVER_MSG_DEVICE_INFO = 0
_SPYSERVER_MSG_CLIENT_SYNC = 1
_SPYSERVER_MSG_UINT8_IQ = 100
_SPYSERVER_MSG_INT16_IQ = 101
_SPYSERVER_MSG_FLOAT_IQ = 103
_SPYSERVER_MAX_BODY = 4 * 1024 * 1024


def parse_spyserver_args(device_args: str) -> tuple[str, int]:
    """``host``, ``host:port``, ``[ipv6]:port``, or ``host=...,port=...`` -> (host, port). Default port 5555."""
    s = (device_args or "").strip()
    if not s:
        raise RuntimeError(tr("No SpyServer address set - enter the host (and port) of the SpyServer."))
    if "=" in s:
        kv = {k.strip(): v.strip() for k, v in (p.split("=", 1) for p in s.split(",") if "=" in p)}
        host, port_s, sep = kv.get("host", ""), kv.get("port", ""), ("port" in kv)
    else:
        host, sep, port_s = (s[1:].partition("]:") if s.startswith("[") and "]:" in s
                             else (s.strip("[]"), "", "") if s.startswith("[")
                             else s.rpartition(":") if s.count(":") == 1
                             else (s, "", ""))
    if not host.strip():
        raise RuntimeError(tr("No SpyServer address set - enter the host (and port) of the SpyServer."))
    if not sep:
        return host.strip(), _SPYSERVER_DEFAULT_PORT
    try:
        port = int(port_s)
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError as exc:
        raise RuntimeError(tr("The SpyServer port must be a number between 1 and 65535.")) from exc
    return host.strip(), port


class SpyServerBackend(SdrBackend):
    """Network receiver speaking the Airspy SpyServer TCP protocol (experimental).

    Zero native libraries or drivers needed on any OS (pure Python TCP, matching SDR++ spyserver_source).
    Supports UINT8, INT16 and FLOAT IQ streams from remote Airspy, Airspy HF+ and RTL-SDR servers.
    """
    label = SPYSERVER_DRIVER
    streaming = True

    def __init__(self, device_args: str, sample_rate: float, gain_mode: str, gain_db: float, bias_tee: bool = False):
        host, port = parse_spyserver_args(device_args)
        self.addr = f"{host}:{port}"
        self.bias_tee = False
        self._buf = bytearray()
        self._sock: socket.socket | None = None
        try:
            self._sock = socket.create_connection((host, port), timeout=_RTLTCP_CONNECT_S)
            self._sock.settimeout(_RTLTCP_READ_TIMEOUT_S)
            try:
                self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        except OSError as exc:
            raise RuntimeError(tr("Can't connect to SpyServer at {addr} ({error}).").format(addr=self.addr, error=exc)) from exc

        try:
            hello = struct.pack("<I", _SPYSERVER_PROTOCOL_VERSION) + b"FalconSDR"
            self._send_cmd(_SPYSERVER_CMD_HELLO, hello)
            info = self._wait_device_info()
            max_rate = max(1, info["max_rate"])
            min_decim = max(0, min(info["min_decim"], 24))
            max_decim = max(min_decim, min(info["decim_stages"], 24))
            decim = min(range(min_decim, max_decim + 1), key=lambda d: abs((max_rate / (1 << d)) - sample_rate))
            self.sample_rate = float(max_rate) / (1 << decim)
            max_gain = max(1, info["max_gain_index"])
            self.gain_range_db = (0.0, float(max_gain))
            self._center_hz = max(info["min_freq"], min(info["max_freq"], 121_500_000)) if info["max_freq"] > 0 else 121_500_000

            fmt = info["forced_format"] if info["forced_format"] in (_SPYSERVER_FORMAT_UINT8, _SPYSERVER_FORMAT_INT16, _SPYSERVER_FORMAT_FLOAT) else _SPYSERVER_FORMAT_INT16
            self._set_setting(_SPYSERVER_SETTING_STREAMING_MODE, _SPYSERVER_STREAM_MODE_IQ_ONLY)
            self._set_setting(_SPYSERVER_SETTING_IQ_FORMAT, fmt)
            self._set_setting(_SPYSERVER_SETTING_IQ_DECIMATION, decim)
            self._set_setting(_SPYSERVER_SETTING_IQ_DIGITAL_GAIN, 0)
            self._set_setting(_SPYSERVER_SETTING_IQ_FREQUENCY, int(self._center_hz))
            self.set_gain(gain_mode, gain_db)
            self._set_setting(_SPYSERVER_SETTING_STREAMING_ENABLED, 1)
        except Exception:
            self.close()
            raise

    def _send_cmd(self, cmd_type: int, body: bytes) -> None:
        if self._sock is None:
            raise RuntimeError(tr("SpyServer connection is closed"))
        try:
            self._sock.sendall(struct.pack("<II", cmd_type, len(body)) + body)
        except OSError as exc:
            raise RuntimeError(tr("SpyServer connection lost ({error})").format(error=exc)) from exc

    def _set_setting(self, setting: int, value: int) -> None:
        self._send_cmd(_SPYSERVER_CMD_SET_SETTING, struct.pack("<II", int(setting), int(value)))

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        out = bytearray(n)
        view = memoryview(out)
        got = 0
        while got < n:
            try:
                k = self._sock.recv_into(view[got:])
            except socket.timeout as exc:
                raise RuntimeError(tr("SpyServer sent no data for {s:g} s - connection lost or not responding").format(
                    s=_RTLTCP_READ_TIMEOUT_S)) from exc
            except OSError as exc:
                raise RuntimeError(tr("SpyServer connection lost ({error})").format(error=exc)) from exc
            if k == 0:
                raise RuntimeError(tr("SpyServer closed the connection"))
            got += k
        return bytes(out)

    def _recv_message(self) -> tuple[int, int, bytes]:
        hdr = self._recv_exact(20)
        _proto, msg_type_raw, _stream_type, _seq, body_size = struct.unpack("<5I", hdr)
        if body_size > _SPYSERVER_MAX_BODY:
            raise RuntimeError(tr("{addr} is not a SpyServer (unexpected packet size).").format(addr=self.addr))
        body = self._recv_exact(body_size) if body_size else b""
        return msg_type_raw & 0xFFFF, (msg_type_raw >> 16) & 0xFFFF, body

    def _wait_device_info(self) -> dict:
        deadline = time.monotonic() + _RTLTCP_CONNECT_S
        while time.monotonic() < deadline:
            mtype, _mflags, body = self._recv_message()
            if mtype == _SPYSERVER_MSG_DEVICE_INFO and len(body) >= 48:
                vals = struct.unpack("<12I", body[:48])
                return {
                    "device_type": vals[0], "serial": vals[1], "max_rate": vals[2], "max_bw": vals[3],
                    "decim_stages": vals[4], "gain_stages": vals[5], "max_gain_index": vals[6],
                    "min_freq": vals[7], "max_freq": vals[8], "resolution": vals[9],
                    "min_decim": vals[10], "forced_format": vals[11],
                }
        raise RuntimeError(tr("SpyServer at {addr} did not send device info.").format(addr=self.addr))

    def set_frequency(self, freq_hz: float) -> None:
        self._center_hz = int(round(freq_hz))
        self._set_setting(_SPYSERVER_SETTING_IQ_FREQUENCY, self._center_hz)
        self._buf.clear()

    def set_gain(self, gain_mode: str, gain_db: float) -> None:
        hi = int(self.gain_range_db[1])
        idx = hi // 2 if gain_mode == "auto" else max(0, min(hi, int(round(gain_db))))
        self._set_setting(_SPYSERVER_SETTING_GAIN, idx)

    def read(self, num_samples: int) -> np.ndarray:
        need_bytes = num_samples * 8
        while len(self._buf) < need_bytes:
            mtype, mflags, body = self._recv_message()
            if not body:
                continue
            gain = 10.0 ** (mflags / 20.0) if mflags else 1.0
            if mtype == _SPYSERVER_MSG_INT16_IQ:
                arr = np.frombuffer(body, dtype="<i2").astype(np.float32) * np.float32(1.0 / (32768.0 * gain))
                self._buf.extend(arr.tobytes())
            elif mtype == _SPYSERVER_MSG_UINT8_IQ:
                arr = (np.frombuffer(body, dtype=np.uint8).astype(np.float32) - np.float32(128.0)) * np.float32(1.0 / (128.0 * gain))
                self._buf.extend(arr.tobytes())
            elif mtype == _SPYSERVER_MSG_FLOAT_IQ:
                arr = np.frombuffer(body, dtype="<f4")
                if gain != 1.0:
                    arr = arr * np.float32(1.0 / gain)
                self._buf.extend(arr.astype(np.float32, copy=False).tobytes())
        chunk = bytes(self._buf[:need_bytes])
        del self._buf[:need_bytes]
        return np.frombuffer(chunk, dtype=np.complex64).copy()

    def close(self) -> None:
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.sendall(struct.pack("<IIII", _SPYSERVER_CMD_SET_SETTING, 8, _SPYSERVER_SETTING_STREAMING_ENABLED, 0))
            except OSError:
                pass
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()


def _read_serial(lib, index: int) -> str:
    """One dongle's USB serial string (raises if it can't be opened)."""
    from ctypes import c_ubyte
    buf = (c_ubyte * 256)()
    if lib.rtlsdr_get_device_usb_strings(index, None, None, buf) != 0:
        raise OSError(f"can't read RTL-SDR #{index + 1}")
    return bytes(b for b in buf if b).decode("ascii", "replace")


#: Per hardware family: the driver values that open it - the one tried first, then the other ways.
#: RTL-SDR is native first (librtlsdr, the path used and measured most); HackRF/Airspy go through
#: SoapySDR first and have the experimental native backend (sdr_native.py) as the alternative.
_NATIVE_ONLY_FAMILIES = {
    "hackrf_native": "hackrf",
    "airspy_native": "airspy",
    "airspyhf_native": "airspyhf",
    "hydrasdr_native": "hydrasdr",
    "bladerf_native": "bladerf",
    "plutosdr_native": "plutosdr",
    "sdrplay_native": "sdrplay",
}


def device_family(driver: str) -> str:
    """"rtl", "hackrf", "airspy" or the driver name itself - one physical receiver can be listed once per
    way of opening it, and the UI groups those by family + serial."""
    if driver in ("rtlsdr", RTLSDR_NATIVE_DRIVER):
        return "rtl"
    return _NATIVE_ONLY_FAMILIES.get(driver, driver)


def device_method(driver: str) -> str:
    return {
        RTLSDR_NATIVE_DRIVER: "librtlsdr", RTLTCP_DRIVER: "rtl_tcp", SPYSERVER_DRIVER: "spyserver",
        "hackrf_native": "libhackrf", "airspy_native": "libairspy", "airspyhf_native": "libairspyhf",
        "hydrasdr_native": "libhydrasdr", "bladerf_native": "libbladeRF", "plutosdr_native": "libiio",
        "sdrplay_native": "sdrplay_api",
    }.get(driver, "soapy")


def enumerate_devices() -> list[dict]:
    """Every real device to offer, one entry per way to open it: RTL-SDR natively (librtlsdr) and through
    SoapySDR, HackRF/Airspy through SoapySDR and - experimental - through libhackrf/libairspy. The first
    entry of a receiver is the default."""
    from .sdr_native import native_status
    soapy = SoapyBackend.enumerate_devices()
    native = native_status()["devices"]
    rtl_native = RtlSdrBackend.enumerate_devices()
    return rtl_native + [d for d in soapy if d.get("driver") == "rtlsdr"] \
        + [d for d in soapy if d.get("driver") not in ("rtlsdr",)] + native


def open_real_backend(driver: str, device_args: str, sample_rate: float, gain_mode: str, gain_db: float,
                      bias_tee: bool = False, async_read: bool = True, antenna: str = "") -> SdrBackend:
    """Opens real hardware only - never falls back to SimulatedBackend.

    "auto" means an RTL-SDR: librtlsdr first, SoapySDR if that fails or isn't installed. A config saved
    with SoapySDR's "rtlsdr" driver opens through librtlsdr on a machine without SoapySDR, and likewise
    "hackrf"/"airspy"/... through their native libraries, so the same config.json works across machines. An
    explicitly chosen way that fails raises (gotcha 8): the UI offers the other way, nothing switches
    silently."""
    if driver == RTLTCP_DRIVER:
        return RtlTcpBackend(device_args, sample_rate, gain_mode, gain_db, bias_tee)
    if driver == SPYSERVER_DRIVER:
        return SpyServerBackend(device_args, sample_rate, gain_mode, gain_db, bias_tee)
    if driver == "sdrplay_native" or (driver == "sdrplay" and not HAVE_SOAPY):     # the SDRplay API (sdr_sdrplay.py)
        from .sdr_sdrplay import SdrplayBackend
        return SdrplayBackend(device_args, sample_rate, gain_mode, gain_db, bias_tee, antenna)
    if driver in _NATIVE_ONLY_FAMILIES or (driver in ("hackrf", "airspy", "airspyhf", "hydrasdr", "bladerf", "plutosdr") and not HAVE_SOAPY):
        from . import sdr_native
        fam = _NATIVE_ONLY_FAMILIES.get(driver, driver)
        cls = {
            "hackrf": sdr_native.HackRfBackend,
            "airspy": sdr_native.AirspyBackend,
            "airspyhf": sdr_native.AirspyHfBackend,
            "hydrasdr": sdr_native.HydraSdrBackend,
            "bladerf": sdr_native.BladeRfBackend,
            "plutosdr": sdr_native.PlutoSdrBackend,
        }[fam]
        return cls(device_args, sample_rate, gain_mode, gain_db, bias_tee)
    if driver == RTLSDR_NATIVE_DRIVER or (driver == "rtlsdr" and not HAVE_SOAPY):
        return RtlSdrBackend(device_args, sample_rate, gain_mode, gain_db, bias_tee, async_read)
    if driver and driver != "auto":
        return SoapyBackend(driver, device_args, sample_rate, gain_mode, gain_db, bias_tee, antenna=antenna)
    if not HAVE_RTLSDR_NATIVE:
        return SoapyBackend(driver, device_args, sample_rate, gain_mode, gain_db, bias_tee, antenna=antenna)
    try:
        return RtlSdrBackend(device_args, sample_rate, gain_mode, gain_db, bias_tee, async_read)
    except Exception as native_exc:
        if not HAVE_SOAPY:
            raise
        try:
            return SoapyBackend(driver, device_args, sample_rate, gain_mode, gain_db, bias_tee, antenna=antenna)
        except Exception:
            raise native_exc


class SimulatedBackend(SdrBackend):
    """Generates noise plus occasional synthetic AM bursts so the whole
    scan/detect/record pipeline can be exercised without real hardware.
    """
    label = "simulated"

    # Frequencies (Hz) that will "transmit" a fake burst when tuned to.
    _ACTIVE_FREQS = {121_500_000, 118_100_000, 124_000_000}
    _PERIOD_S = 5.0
    _ON_DURATION_S = 2.5

    def __init__(self, sample_rate: float):
        self.sample_rate = sample_rate
        self.freq_hz = 0.0
        self._rng = np.random.default_rng()
        self._t = 0.0
        self._start_time = time.monotonic()
        self._gain_scale = 1.0

    def set_frequency(self, freq_hz: float) -> None:
        self.freq_hz = freq_hz

    def set_gain(self, gain_mode: str, gain_db: float) -> None:
        # Scale the fake signal so the gain control visibly does something.
        reference_db = 30.0
        self._gain_scale = 10 ** ((gain_db - reference_db) / 20.0)

    def _bursting_now(self, active_freq: int) -> bool:
        # A function of wall-clock time only (gotcha 3) - retuning can't cut a burst short.
        offset = (hash(active_freq) % 97) / 97.0 * self._PERIOD_S
        elapsed = time.monotonic() - self._start_time + offset
        return (elapsed % self._PERIOD_S) < self._ON_DURATION_S

    def read(self, num_samples: int) -> np.ndarray:
        # Real-time pacing, like a real device (gotcha 3).
        dur = num_samples / self.sample_rate
        time.sleep(dur)

        noise = (self._rng.normal(size=num_samples) + 1j * self._rng.normal(size=num_samples)).astype(np.complex64)
        noise *= 0.01

        # Any active frequency inside the tuned window appears at its offset (gotcha 9).
        half_bw = self.sample_rate / 2.0 * 0.95
        tt = self._t + np.arange(num_samples) / self.sample_rate
        for active_freq in self._ACTIVE_FREQS:
            offset_hz = active_freq - self.freq_hz
            if abs(offset_hz) > half_bw or not self._bursting_now(active_freq):
                continue
            tone = 0.6 * np.sin(2 * np.pi * 800 * tt)
            envelope = (1.0 + tone) * 0.5
            carrier = np.exp(1j * 2 * np.pi * offset_hz * tt)
            signal = 0.5 * envelope * carrier
            noise = noise + signal.astype(np.complex64)
        self._t += dur
        return (noise * self._gain_scale).astype(np.complex64)

    def close(self) -> None:
        pass


class AcquisitionThread:
    """Reads the backend back-to-back on its own thread into a bounded queue
    (gotcha 11), so slow processing can never delay the next hardware read.
    A late read lets the driver's ~100 ms ring buffer overflow and silently
    splice non-contiguous IQ - audible clicks in live audio and recordings
    (measured: 14 overflows in 35 s on a busy FM band). read() keeps the
    SdrBackend contract.

    ``max_queued`` bounds the queue (several seconds): if the consumer falls
    that far behind, the oldest chunk is dropped and counted.
    """

    def __init__(self, backend: "SdrBackend", chunk_size: int, max_queued: int = 64, debug: bool = False):
        self._backend = backend
        # A backend whose conversion to IQ is worth keeping out of the read loop (RtlSdrBackend)
        # offers read_raw()/to_iq(); the queue then holds raw chunks and read() converts them.
        self._read_chunk = getattr(backend, "read_raw", backend.read)
        self._to_iq = getattr(backend, "to_iq", None) if hasattr(backend, "read_raw") else None
        self._chunk_size = chunk_size
        self._max_queued = max_queued
        # Prints the RT-priority outcome and health summary (gotcha 29/32).
        self._debug = debug
        self._queue: deque[np.ndarray] = deque()
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._stop_evt = threading.Event()
        self._error: BaseException | None = None
        # Always-on health counters - a dropped chunk is real data loss that
        # nothing downstream can detect (gotcha 30).
        self._chunks_read = 0
        self._chunks_dropped = 0
        self._read_slow_count = 0  # read() calls that took > one chunk's own duration
        self._read_max_s = 0.0
        self.rt_priority = "unavailable"   # "ok" / "refused" once _boost_priority() ran (gotcha 29)
        self._chunk_duration_s = chunk_size / max(1.0, backend.sample_rate)
        self._health_reported_at = time.monotonic()
        # Wall time that no IQ covers. A sync read leaves the dongle with no transfer pending
        # between two calls, so it drops samples then: the time from one read's start to the next
        # minus the chunk's own duration is what was lost. A retune/gain step restarts the chain.
        self._prev_read_start: float | None = None
        self._reads_since_cmd = 0
        self._settle_lost_s = 0.0
        self._iq_lost_s = 0.0
        self._iq_streamed_s = 0.0
        # Bumped on every applied retune - see _run().
        self._generation = 0
        # Only this thread touches the backend: set_frequency()/set_gain()
        # hand it a command. A lock shared with this SCHED_FIFO thread starved
        # a retune for 11.7 s (priority inversion).
        self._pending_command: tuple | None = None
        self._command_done = threading.Event()
        self._thread = threading.Thread(target=self._run, name="sdr-acquisition", daemon=True)
        self._thread.start()

    def _boost_priority(self) -> None:
        """Best-effort SCHED_FIFO, like ScannerEngine._maybe_boost_priority().
        Always attempted; in debug mode the outcome is printed - a refused
        boost (no rtprio limit, common when started from a desktop icon) is
        otherwise invisible (gotcha 29)."""
        if not hasattr(os, "sched_setscheduler"):
            if self._debug:
                print("[sdr-acquisition] real-time priority: unavailable on this platform", flush=True)
            return
        try:
            tid = threading.get_native_id()
            os.sched_setscheduler(tid, os.SCHED_FIFO, os.sched_param(10))
        except (PermissionError, OSError) as exc:
            self.rt_priority = "refused"
            if self._debug:
                print(
                    f"[sdr-acquisition] real-time priority NOT granted ({exc}) - running at normal "
                    "priority; check `ulimit -r` (needs >0) if live audio/scan speed seems inconsistent",
                    flush=True,
                )
        else:
            self.rt_priority = "ok"
            if self._debug:
                print("[sdr-acquisition] real-time priority: OK (SCHED_FIFO)", flush=True)

    @property
    def chunks_dropped(self) -> int:
        return self._chunks_dropped

    def health(self) -> dict:
        """The always-on counters for the UI's receiver-health card. Plain reads, never this thread's lock (gotcha 11)."""
        stats = getattr(self._backend, "stream_stats", None)
        stream_lost, stream_s = stats() if stats is not None else (0.0, 0.0)
        return {
            "backend": self._backend.label, "rt_priority": self.rt_priority,
            "chunks_read": self._chunks_read, "chunks_dropped": self._chunks_dropped, "slow_reads": self._read_slow_count,
            "chunk_ms": round(self._chunk_duration_s * 1000, 1), "read_max_ms": round(self._read_max_s * 1000, 1),
            "queue": len(self._queue), "max_queued": self._max_queued,
            "gap_s": round(self._iq_lost_s, 3), "steady_s": round(self._iq_streamed_s, 1),     # blocking reads, parked on a frequency
            "stream_lost_s": round(stream_lost, 3), "stream_s": round(stream_s, 1),           # the current async stream (gotcha 54)
            "extra": dict(getattr(self._backend, "extra_health", dict)()),                  # a backend's own figures (SDRplay)
        }

    _HEALTH_REPORT_INTERVAL_S = 20.0

    def _maybe_report_health(self) -> None:
        """Debug mode: periodic read-timing and drop counters (gotcha 30).
        chunks_DROPPED tells real data loss apart from mere timing jitter.
        Cumulative, so a single drop never ages out of view."""
        if not self._debug:
            return
        now = time.monotonic()
        if now - self._health_reported_at < self._HEALTH_REPORT_INTERVAL_S:
            return
        self._health_reported_at = now
        print(
            f"[sdr-acquisition] health: chunks_read={self._chunks_read} "
            f"chunks_DROPPED={self._chunks_dropped} slow_reads={self._read_slow_count} "
            f"(budget {self._chunk_duration_s * 1000:.0f}ms) max_read={self._read_max_s * 1000:.0f}ms "
            f"queue_depth={len(self._queue)}/{self._max_queued} "
            f"iq_uncovered(steady)={self._iq_lost_s:.2f}s of {self._iq_streamed_s:.0f}s "
            f"({100.0 * self._iq_lost_s / max(1e-9, self._iq_streamed_s):.2f}%) "
            f"retune_settling={self._settle_lost_s:.1f}s"
            f"{self._stream_report()}",
            flush=True,
        )

    def _stream_report(self) -> str:
        stats = getattr(self._backend, "stream_stats", None)
        if stats is None:
            return ""
        lost, streamed = stats()
        return f" async_stream(last)={lost:.2f}s of {streamed:.0f}s ({100.0 * lost / max(1e-9, streamed):.2f}%)"

    _SETTLE_READS = 8  # ~240 ms after a retune/gain step the dongle is still catching up

    def _note_read_start(self, read_start: float) -> None:
        """Debug-mode bookkeeping for the time between two reads (see __init__). Only a steady
        stream (the scanner parked on one frequency: a transmission, a recording) is reported -
        scanning retunes all the time and every retune costs ~100 ms by design."""
        if getattr(self._backend, "streaming", False):
            # Reads come out of the stream's queue in 13.6 ms steps: their spacing says nothing
            # about lost samples (the backend's stream_stats() does).
            self._prev_read_start = None
            return
        prev, self._prev_read_start = self._prev_read_start, read_start
        self._reads_since_cmd = 1 if prev is None else self._reads_since_cmd + 1
        if prev is None:
            return
        lost = max(0.0, read_start - prev - self._chunk_duration_s)
        if self._reads_since_cmd <= self._SETTLE_READS:
            self._settle_lost_s += lost
            return
        self._iq_lost_s += lost
        self._iq_streamed_s += self._chunk_duration_s

    def _run(self) -> None:
        self._boost_priority()
        while not self._stop_evt.is_set():
            # Apply a pending retune/gain change before the next read.
            with self._cond:
                command = self._pending_command
                self._pending_command = None
                my_generation = self._generation
            if command is not None:
                kind, args = command
                try:
                    if kind == "freq":
                        self._backend.set_frequency(*args)
                    elif kind == "antenna":
                        self._backend.set_antenna(*args)
                    else:
                        self._backend.set_gain(*args)
                except BaseException as exc:  # noqa: BLE001 - propagated to the waiting caller below
                    with self._cond:
                        self._error = exc
                        self._cond.notify_all()
                    self._command_done.set()
                    return
                with self._cond:
                    if kind != "gain":      # what was read before a gain step is still the same frequency, seamless
                        self._queue.clear()
                        self._generation += 1
                        my_generation = self._generation
                    self._prev_read_start = None  # the retune/gain step itself is no loss to report
                self._command_done.set()
            try:
                read_start = time.monotonic()
                self._note_read_start(read_start)
                block = self._read_chunk(self._chunk_size)
                read_elapsed = time.monotonic() - read_start
            except BaseException as exc:  # noqa: BLE001 - propagated verbatim to read(), see there
                with self._cond:
                    self._error = exc
                    self._cond.notify_all()
                # Wake a waiting set_frequency()/set_gain() with the real error.
                self._command_done.set()
                return
            with self._cond:
                if self._stop_evt.is_set():
                    return
                if my_generation != self._generation:
                    # Read before a retune landed: the previous window's IQ.
                    # Kept, it caused false detections in the new window.
                    continue
                self._chunks_read += 1
                if read_elapsed > self._chunk_duration_s:
                    self._read_slow_count += 1
                self._read_max_s = max(self._read_max_s, read_elapsed)
                self._queue.append(block)
                if len(self._queue) > self._max_queued:
                    self._queue.popleft()
                    self._chunks_dropped += 1
                self._cond.notify_all()
            self._maybe_report_health()

    def read(self, num_samples: int, timeout: float = 1.5) -> np.ndarray:
        """SdrBackend.read() contract: blocks for the next chunk, re-raises
        whatever killed the thread (so reconnect works unchanged).
        ``num_samples`` must equal the chunk size it was started with."""
        if num_samples != self._chunk_size:
            raise ValueError(
                f"AcquisitionThread was started with chunk_size={self._chunk_size}, "
                f"but read({num_samples}) was requested - these must match."
            )
        deadline = time.monotonic() + timeout
        with self._cond:
            while not self._queue and self._error is None and not self._stop_evt.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError(
                        "SDR acquisition thread didn't deliver data in time - "
                        "device disconnected or not responding"
                    )
                self._cond.wait(remaining)
            if self._error is not None:
                raise self._error
            if not self._queue:
                raise RuntimeError("SDR acquisition thread stopped")
            block = self._queue.popleft()
        return self._to_iq(block) if self._to_iq is not None else block

    def _submit_command(self, kind: str, args: tuple, timeout: float = 4.5) -> None:
        """Hands a retune/gain change to the acquisition thread (see
        __init__) and waits until it's applied - about one read() - or
        raises on timeout or a dead device. Timeout stays above
        RtlSdrBackend._STREAM_STOP_TIMEOUT_S (3 s) plus one read."""
        self._command_done.clear()
        with self._cond:
            if self._error is not None:
                raise self._error
            self._pending_command = (kind, args)
            self._cond.notify_all()
        if not self._command_done.wait(timeout) and self._error is None:
            raise RuntimeError(
                "SDR acquisition thread didn't respond to the frequency/gain change in time"
            )
        if self._error is not None:
            raise self._error

    def set_frequency(self, freq_hz: float) -> None:
        self._submit_command("freq", (freq_hz,))

    def set_gain(self, gain_mode: str, gain_db: float) -> None:
        self._submit_command("gain", (gain_mode, gain_db))

    def set_antenna(self, antenna: str) -> None:
        self._submit_command("antenna", (antenna,))

    def close(self) -> None:
        self._stop_evt.set()
        with self._cond:
            self._cond.notify_all()
        self._thread.join(timeout=4.5)
        if not self._thread.is_alive():
            # Single-owner invariant (gotcha 11): never free C device handles while the acquisition thread is still inside I/O.
            self._backend.close()

    @property
    def label(self) -> str:
        return self._backend.label

    @property
    def gain_range_db(self) -> tuple[float, float]:
        return self._backend.gain_range_db

    @property
    def antennas(self) -> tuple[str, ...]:
        return getattr(self._backend, "antennas", ())

    @property
    def stream_mtu(self):
        return getattr(self._backend, "stream_mtu", None)


def create_backend(
    driver: str, device_args: str, sample_rate: float, gain_mode: str, gain_db: float,
    debug_mode: bool = False, bias_tee: bool = False, async_read: bool = True, antenna: str = "",
) -> SdrBackend:
    if driver == "simulated":
        backend = SimulatedBackend(sample_rate)
        backend.set_gain(gain_mode, gain_db)
        return backend

    if not driver or driver == "auto":
        # Simulate only in debug mode (gotcha 8): a device that failed to open
        # must show an error, not look like a working scan.
        try:
            return open_real_backend(driver, device_args, sample_rate, gain_mode, gain_db, bias_tee, async_read, antenna=antenna)
        except Exception:
            if not debug_mode:
                raise
            backend = SimulatedBackend(sample_rate)
            backend.set_gain(gain_mode, gain_db)
            return backend

    # An explicitly chosen device that fails must always raise.
    return open_real_backend(driver, device_args, sample_rate, gain_mode, gain_db, bias_tee, async_read, antenna=antenna)
