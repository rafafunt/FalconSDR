"""The scanner: a background thread running the state machine
(CALCULATE_NEXT_FREQ -> TUNING -> SCANNING -> SIGNAL_DETECTED <-> LINGER) that
writes audio only for transmissions it actually stops on.

Wideband: the channels are grouped into as few capture windows as fit the
SDR's bandwidth (channelizer.plan_windows) and every channel in a window is
measured from one FFT per block. Several active channels in a window are
serviced at once, each in its own _Slot.
"""
from __future__ import annotations

import bisect
import datetime as dt
import gc
import math
import os
import queue
import shutil
import sys
import threading
import time
import traceback
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from .agc import SoftwareAgc
from .antenna_range import OPEN_END_HZ, device_ranges, device_rates, is_limited, split_by_range, widen_windows
from .audio_transcode import transcode_to_mp3
from .calibration_log import CalibrationLogger
from .edge_compensation import EdgeCompensation
from .channelizer import (
    USABLE_FRACTION, ScanWindow, channel_bin_bounds, channel_powers_dbfs, channel_powers_from_spectrum,
    extend_boundary_window, plan_windows, spectrum_cumsum, spectrum_snapshot_from_cumsum,
)
from .config import AppConfig, CONFIG_DIR, RecordingConfig, VfoRangeConfig
from . import digital_voice
from .addons import nr as nr_addon, tetra as tetra_addon
from .dsp import Demodulator, NoiseReducer
from .i18n import tr
from . import schedule
from .iq_recorder import IQRecorder
from .models import BlacklistEntry, Channel, Modulation, ScannerState, fmt_channel, resolve_ssb_sideband
from .recorder import FileFull, Recorder
from .sdr_backend import AcquisitionThread, StreamFault, create_backend, open_real_backend
from .wav_metadata import append_metadata_chunk

AUDIO_RATE = 12500
# Below this much free space on the recordings disk nothing new is recorded
# (live listening goes on): a full disk must never take the scanner down.
_MIN_FREE_BYTES = 1 << 30
_DISK_LOG_EVERY_S = 60.0
CHUNK_SECONDS = 0.03
MAX_VFO_CHANNELS = 20_000

# Channels closer than this to an active WFM slot are its own sidebands
# (a broadcast station is ~200 kHz wide; same-area stations sit >=200 kHz apart).
_WFM_GUARD_HZ = 200_000
# A TETRA carrier is ~22 kHz wide: guard ±18 kHz so a 12.5 kHz grid doesn't
# open duplicate slots on sidebands, while real adjacent 25 kHz carriers both open.
_TETRA_GUARD_HZ = 18_000
# TETRA base stations transmit 24/7 (MCCH): during multi-window scanning, visit
# signalling-only TETRA slots for ~4 s (~3.9 multiframes) then move on unless Held.
_TETRA_SCAN_VISIT_S = 4.0
_MAX_TETRA_SLOTS = 8

# Reflection detection (_detect_reflections): a strong channel can produce a
# correlated, 10-25 dB weaker copy on another channel of the same window
# (intermod/image/splatter) - measured on real recordings.
_REFLECTION_HISTORY_TICKS = 50  # ~1.5 s of level history per slot
# Both slots must have been active this long (~450 ms): two real transmissions
# can start in the same tick just because the scanner tuned onto both.
_REFLECTION_MIN_OVERLAP_TICKS = 15
# Pearson correlation of the two level histories - unrelated signals
# practically never reach it, a receiver artifact does.
_REFLECTION_CORR_THRESHOLD = 0.92
# Mean level gap, so two comparably strong real signals are never merged.
_REFLECTION_MIN_GAP_DB = 8.0
# The check is O(n^2) per tick: above this many slots it is skipped (gotcha 30).
_REFLECTION_MAX_SLOTS_CHECKED = 8
# FALCONSDR_DEBUG_LIVE_AUDIO=1: once a second, print how many SCANNING ticks
# overran CHUNK_SECONDS - a CPU deficit, not the scheduling starvation
# _maybe_boost_priority deals with.
_DEBUG_TIMING = os.environ.get("FALCONSDR_DEBUG_LIVE_AUDIO") == "1"
if _DEBUG_TIMING:
    _gc_started = [0.0]

    def _log_gc_pause(phase: str, info: dict) -> None:
        """A collection stops every thread (GIL): on a big heap one is a gap in the audio."""
        if phase == "start":
            _gc_started[0] = time.perf_counter()
        elif (time.perf_counter() - _gc_started[0]) * 1000 >= 20:
            print(f"[gc {time.strftime('%H:%M:%S')}] gen{info['generation']} pause "
                  f"{(time.perf_counter() - _gc_started[0]) * 1000:.0f}ms collected={info['collected']}", flush=True)

    gc.callbacks.append(_log_gc_pause)


class _StallSampler(threading.Thread):
    """Debug (_DEBUG_TIMING): every 5 ms notes where the engine thread - and the
    slot pool's threads - are, so a tick that overruns can say what it was doing.
    Far fewer samples than elapsed/5 ms means something held the GIL in C code."""

    def __init__(self, target_ident: int):
        super().__init__(name="stall-sampler", daemon=True)
        self._target = target_ident
        self._samples: deque = deque(maxlen=800)  # (t, engine stack, pool frames)

    @staticmethod
    def _stack(frame, depth: int) -> tuple:
        out = []
        while frame is not None and len(out) < depth:
            out.append(f"{os.path.basename(frame.f_code.co_filename)}:{frame.f_lineno}:{frame.f_code.co_name}")
            frame = frame.f_back
        return tuple(out)

    def run(self) -> None:
        me = threading.get_ident()
        while True:
            time.sleep(0.005)
            frames, now = sys._current_frames(), time.monotonic()
            pool_ids = [t.ident for t in threading.enumerate() if t.name.startswith("ThreadPoolExecutor")]
            pool = tuple(self._stack(frames[i], 1)[0] for i in pool_ids if i in frames and i != me)
            self._samples.append((now, self._stack(frames.get(self._target), 4), pool))

    def report(self, since: float, elapsed: float) -> None:
        from collections import Counter
        taken = [s for s in list(self._samples) if s[0] >= since]
        eng = Counter(" < ".join(s[1][:3]) for s in taken)
        pool = Counter(f for s in taken for f in s[2])
        print(f"[stall {time.strftime('%H:%M:%S')}] tick {elapsed * 1000:.0f}ms, {len(taken)} samples (expected ~{elapsed / 0.005:.0f}); "
              f"engine: {eng.most_common(4)} pool: {pool.most_common(3)}", flush=True)
# A single backend.read() this slow is logged on its own line: real stalls
# were rare and discrete (up to 8 s), which the per-second summary washes out.
_READ_STALL_LOG_THRESHOLD_S = 0.5

_STARTUP_CHECKPOINT_PATH = CONFIG_DIR / "startup_checkpoints.log"


def _checkpoint(msg: str) -> None:
    """Best-effort breadcrumb trail through scanner startup, truncated at
    each run(). Kept for a still-unexplained case: the process vanished a few
    seconds after Start (no traceback, no OOM kill, only when launched from
    the .desktop file) - the file shows the last checkpoint reached."""
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        with _STARTUP_CHECKPOINT_PATH.open("a", encoding="utf-8") as f:
            f.write(f"{time.time():.3f} {msg}\n")
    except OSError:
        pass


# Constant 2 s retry, so replugging the dongle reconnects quickly.
RECONNECT_BACKOFF_S = [2]
# _next_window() skips fully blacklisted windows; bounded in case all are.
MAX_PICK_ATTEMPTS = 64
# Background-noise snapshots of one window (CalibrationLogger) at most this often.
_FLOOR_LOG_INTERVAL_S = 30.0


class _Lane:
    """One schedulable unit for the weighted scanner: either a whole band
    sweeping through its own windows in turn (``is_range=True``), or one
    (possibly merged) set of priority Memory List frequencies. Lanes with
    weight 0 don't get their own _Lane - they're pooled into the flat
    "default lane" instead (see ScannerEngine._rebuild_windows).
    """

    __slots__ = ("weight", "windows", "is_range", "index", "current", "just_wrapped")

    def __init__(self, weight: float, windows: list[ScanWindow], is_range: bool):
        self.weight = weight
        self.windows = windows
        self.is_range = is_range
        self.index = 0
        self.current = 0.0  # _WeightedScheduler's running credit for this lane
        self.just_wrapped = False

    def advance(self) -> ScanWindow | None:
        """Returns this lane's next window and moves its own internal
        rotation forward by one step, so consecutive turns for the same lane
        resume exactly where the previous one left off."""
        if not self.windows:
            self.just_wrapped = False
            return None
        window = self.windows[self.index]
        self.index += 1
        if self.index >= len(self.windows):
            self.index = 0
            self.just_wrapped = True
        else:
            self.just_wrapped = False
        return window


class _WeightedScheduler:
    """Smooth weighted round robin over lanes with weight > 0 (same
    algorithm nginx uses for upstream weights): a lane with twice the weight
    of another gets picked twice as often, interleaved evenly rather than in
    bursts - e.g. weights (1, 1) alternate A,B,A,B,... and (2, 1) come out
    roughly A,B,A,A,B,A,...
    """

    def __init__(self, lanes: list[_Lane]):
        self.lanes = lanes
        self.total_weight = sum(l.weight for l in lanes)

    def pick(self) -> _Lane:
        for lane in self.lanes:
            lane.current += lane.weight
        best = max(self.lanes, key=lambda l: l.current)
        best.current -= self.total_weight
        return best


def _raster(band_lo: int, start: float, end: float, step_hz: int, limit: int = 0) -> tuple[list[int], int]:
    """The band's channel raster (band_lo + k * step) inside [start, end].
    Always anchored at the band's own start, never at a window edge (that
    once put channels at arbitrary offsets - e.g. 131.3996 instead of
    131.400), and step 8333/8334 means the airband's 8.33 kHz raster,
    i.e. exactly 25000/3 Hz (an integer 8333 drifted 416 Hz by 131.4 MHz).
    With a ``limit`` only every n-th channel is listed (never all of them first: 118-137 MHz at 1 Hz took 1.2 GB).
    Returns the channels and how many there are in all."""
    step = 25000 / 3 if step_hz in (8333, 8334) else float(max(1, step_hz))
    k0 = max(0, math.ceil((start - band_lo) / step - 1e-9))
    k1 = math.floor((end - band_lo) / step + 1e-9)
    total = max(0, k1 + 1 - k0)
    every = -(-total // limit) if limit and total > limit else 1
    return [int(round(band_lo + k * step)) for k in range(k0, k1 + 1, every)], total


def _band_grid(vr: VfoRangeConfig) -> tuple[list[int], Modulation, int]:
    """The channel frequencies a band/range sweeps at its own step (thinned to MAX_VFO_CHANNELS), the single
    modulation it demodulates all of them with, and how many channels there would be without the thinning."""
    lo, hi = min(vr.start_hz, vr.stop_hz), max(vr.start_hz, vr.stop_hz)
    band_mod = Modulation(vr.modulation) if vr.modulation in Modulation._value2member_map_ else Modulation.AM
    freqs, total = _raster(lo, lo, hi, vr.step_hz, limit=MAX_VFO_CHANNELS)
    return freqs or [lo], band_mod, total


def _overlapping_band(freqs: list[int], bands: list[VfoRangeConfig]) -> VfoRangeConfig | None:
    """The first enabled band (weighted or not) whose range contains any of
    ``freqs`` - used to decide whether a priority Memory List frequency gets
    the "wide anchored window" treatment (rule: a weighted channel inside an
    actively-scanned band should keep covering its neighbours too)."""
    for vr in bands:
        lo, hi = min(vr.start_hz, vr.stop_hz), max(vr.start_hz, vr.stop_hz)
        if any(lo <= f <= hi for f in freqs):
            return vr
    return None


def _wide_anchor_windows(freqs: list[int], band: VfoRangeConfig, sample_rate: float) -> list[ScanWindow]:
    """Two full-width capture windows for a priority frequency (or small
    merged group of them) that lies inside ``band``: one anchoring the group
    near the left edge of the capture, one near the right edge, each filled
    out with that band's own grid so a priority "visit" doubles as an
    ordinary wide sweep of the surrounding channels (this is what lets
    detections on a neighbouring frequency still work normally, and lets the
    band's own rotation skip nothing - it just doesn't need to dwell here as
    often). Alternating which edge is anchored on successive visits sweeps
    fresh neighbouring spectrum each time instead of always re-covering the
    same span. Returns a single window if both edges end up identical (band
    narrower than one capture)."""
    capture_bw = sample_rate * USABLE_FRACTION
    lo_band, hi_band = min(band.start_hz, band.stop_hz), max(band.start_hz, band.stop_hz)
    anchor_lo, anchor_hi = min(freqs), max(freqs)

    def _variant(edge: str) -> ScanWindow:
        if edge == "left":
            win_start = max(lo_band, anchor_lo - capture_bw * 0.1)
            win_end = min(hi_band, win_start + capture_bw)
            win_start = max(lo_band, win_end - capture_bw)
        else:
            win_end = min(hi_band, anchor_hi + capture_bw * 0.1)
            win_start = max(lo_band, win_end - capture_bw)
            win_end = min(hi_band, win_start + capture_bw)
        grid = _raster(lo_band, win_start, win_end, band.step_hz, limit=MAX_VFO_CHANNELS)[0]
        for f in freqs:
            if f not in grid:
                grid.append(f)
        grid.sort()
        center = (grid[0] + grid[-1]) // 2
        return ScanWindow(center_hz=center, freqs=grid)

    left, right = _variant("left"), _variant("right")
    return [left] if left.freqs == right.freqs else [left, right]


class _SpectrumWorker:
    """Downsamples the tick's already-computed spectrum_cumsum() on its own
    thread and emits it to the UI (no duplicate 72k FFT). Keeps only the
    latest job: a dropped spectrum frame is invisible, dropped audio isn't.
    """

    def __init__(self, signals: "ScannerSignals"):
        self._signals = signals
        self._lock = threading.Lock()
        self._pending: tuple | None = None
        self._wake = threading.Event()
        self._stop_evt = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def submit(
        self, spectrum: tuple | None, sample_rate: float, center_hz: float, trigger_dbfs: float, custom: bool = False,
    ) -> None:
        with self._lock:
            self._pending = (spectrum, sample_rate, center_hz, trigger_dbfs, custom)
        self._wake.set()

    def stop(self) -> None:
        self._stop_evt.set()
        self._wake.set()
        self._thread.join(timeout=1.0)

    def _run(self) -> None:
        while True:
            self._wake.wait()
            self._wake.clear()
            if self._stop_evt.is_set():
                return
            with self._lock:
                job = self._pending
                self._pending = None
            if job is None:
                continue
            spectrum, sample_rate, center_hz, trigger_dbfs, custom = job
            try:
                freqs, db = spectrum_snapshot_from_cumsum(spectrum, sample_rate, center_hz)
                self._signals.spectrum_ready.emit(freqs, db, trigger_dbfs, custom)
            except Exception:
                pass


_MAX_MONITOR_TAPS = 8
_TAP_QUEUE_SIZE = 50
_TAP_RELEASE_GRACE_S = 3.0
_TAP_RELEASE_ASKED_S = 1.0  # "Release" was pressed and the closed stream is noticed only now


class _MonitorTap:
    """One per-listener waterfall audio tap: demodulates a chosen frequency
    directly from the window IQ without triggering, squelching, or recording."""

    def __init__(self, freq_hz: int, modulation: Modulation, sample_rate: float) -> None:
        self.freq_hz = freq_hz
        self.modulation = modulation
        self.sample_rate = float(sample_rate)
        self.demod = Demodulator(self.sample_rate, AUDIO_RATE)
        # carrier_floor stays 0.0 so weak signals below the trigger level remain audible.
        self.nr = nr_addon.make_noise_reducer(AUDIO_RATE)
        self.queues: list[queue.Queue] = []


_SQUELCH_HANG_S = 0.3        # 9 of 10 dips measured in recordings were shorter
_SQUELCH_FM_DROP_DB = 6.0
_GAIN_STEP_MAX_BLOCKS = 4


class _Slot:
    """One transmission being demodulated/recorded. Each slot owns its own
    Demodulator/NoiseReducer/Recorder, so simultaneous channels never share
    filter state. ``linger_deadline`` is None while the level is above the
    trigger, else the monotonic time the slot closes unless it comes back."""

    def __init__(
        self, freq_hz: int, name: str, modulation: Modulation, offset_hz: float,
        demod: Demodulator, noise_reducer: NoiseReducer, recorder: Recorder,
    ):
        self.freq_hz = freq_hz
        self.name = name
        self.modulation = modulation
        self.offset_hz = offset_hz
        self.demod = demod
        self.noise_reducer = noise_reducer
        self.recorder = recorder
        self.linger_deadline: float | None = None
        # Previous block was squelched: the noise reducer is reset when audio resumes.
        self.was_squelched = False
        self._squelch_dips_since: float | None = None     # below the squelch level since then, still heard (squelched())
        # WAV metadata (wav_metadata.py): filled in _open_slot(), completed in _close_slot().
        self.meta: dict = {}
        self.opened_at = time.monotonic()
        self.file_opened_at = self.opened_at     # later than opened_at once a full file was followed by another
        # Window it was opened from - selects the band's own overrides, if any.
        self.window: ScanWindow | None = None
        # Per-tick levels for _detect_reflections(); every slot appends in the
        # same tick, so the histories are time-aligned without timestamps.
        self.level_history: deque[float] = deque(maxlen=_REFLECTION_HISTORY_TICKS)
        # Digital voice (DMR/YSF): its dsd-fme process, None for analog - or
        # when the add-on is missing, then it plays as NFM.
        self.dsd: digital_voice.DsdDecoder | None = None
        # Experimental clear-mode TETRA decoder (falconsdr-tetra subprocess).
        self.tetra: tetra_addon.TetraSlotDecoder | None = None
        # Add-on data decoder (ACARS, APRS - falconsdr/addons): reads this slot's audio instead of playing/recording it.
        self.data_decoder = None
        self.data_addon = ""
        self.announced_call: tuple[str, str] = ("", "")
        # A write failed (or the disk is nearly full): listened to, not recorded.
        self.recording_failed = False

    def squelched(self, level: float, squelch_dbfs: float | None) -> bool:
        """Mute this block? A weak voice dips under the squelch level for a few blocks at a time; muting each dip chopped
        it up (18 % of the recordings of a busy receiver had such holes, 70 ms typically). So the squelch closes only
        after _SQUELCH_HANG_S - on FM at once when the carrier is clearly gone, or its loud hiss would follow every call."""
        if squelch_dbfs is None or level >= squelch_dbfs:
            self._squelch_dips_since = None
            return False
        if self.was_squelched:
            return True
        now = time.monotonic()
        if self._squelch_dips_since is None:
            self._squelch_dips_since = now
        fm = self.modulation not in (Modulation.AM, Modulation.SSB, Modulation.USB, Modulation.LSB)
        if now - self._squelch_dips_since < _SQUELCH_HANG_S and not (fm and level < squelch_dbfs - _SQUELCH_FM_DROP_DB):
            return False
        self._squelch_dips_since = None
        return True


class Signal:
    """Plain synchronous callbacks (gotcha 36): handlers run on the
    emitting thread (engine loop, slot pool, spectrum worker), so every
    handler must be thread-safe and quick. A failing handler is logged,
    never allowed to kill the engine thread."""

    def __init__(self) -> None:
        self._handlers: list = []

    def connect(self, handler) -> None:
        self._handlers.append(handler)

    def emit(self, *args) -> None:
        for handler in list(self._handlers):
            try:
                handler(*args)
            except Exception:  # noqa: BLE001
                traceback.print_exc()


class ScannerSignals:
    def __init__(self) -> None:
        self.state_changed = Signal()      # str
        self.level_changed = Signal()      # float
        # list[tuple[freq_hz, name]] - one entry per currently active channel,
        # primary (the one actually audible live) first, or a single placeholder
        # entry for the tuned window while nothing's active yet.
        self.freq_changed = Signal()
        self.recording_changed = Signal()  # (active, path)
        self.recording_finished = Signal()  # path of a just-closed per-transmission file
        self.manual_recording_changed = Signal()  # (active, path)
        self.hold_changed = Signal()       # bool
        # (active, path); never goes through recording_finished - not audio.
        self.raw_iq_recording_changed = Signal()
        self.blacklisted = Signal()        # freq_hz
        # freqs_hz, db, trigger_dbfs, custom (True = this window's band has its
        # own "advanced" overrides - drawn in an accent color)
        self.spectrum_ready = Signal()
        # Mono float32 audio (AUDIO_RATE) of the primary slot - what the
        # browser's live player streams (see controller.Controller).
        self.live_audio_ready = Signal()
        # Measured seconds since this window was last tuned (from the second visit on).
        self.cycle_time_changed = Signal()
        self.gain_range_changed = Signal()  # (lo_db, hi_db)
        self.antennas_changed = Signal()    # tuple[str, ...]
        self.log = Signal()                # str
        # The continuous RTL-SDR stream crashed or ended the last run: DeviceConfig.async_read was switched
        # off for good - the Controller saves it.
        self.async_read_disabled = Signal()
        self.finished = Signal()


class SharedFrequencies:
    """Frequencies some engine has an open slot on - with several dongles
    (Controller), one transmission is demodulated and recorded once, even
    when it falls inside two dongles' windows (edge probes, overlapping
    bands). Never touched by an AcquisitionThread (gotcha 11)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._taken: dict[int, object] = {}
        self._rates: dict[int, float] = {}
        self.rates_version = 0   # bumped when a receiver reports a width other than the one planned with

    def set_rate(self, index: int, rate_hz: float) -> bool:
        """An engine's real capture width, once its receiver is open. True if that changed the plan."""
        with self._lock:
            if self._rates.get(index) == rate_hz:
                return False
            self._rates[index] = rate_hz
            self.rates_version += 1
            return True

    def rates(self) -> dict[int, float]:
        with self._lock:
            return dict(self._rates)

    def claim(self, freq_hz: int, owner: object) -> bool:
        with self._lock:
            return self._taken.setdefault(freq_hz, owner) is owner

    def release(self, freq_hz: int, owner: object) -> None:
        with self._lock:
            if self._taken.get(freq_hz) is owner:
                del self._taken[freq_hz]

    def release_all(self, owner: object) -> None:
        with self._lock:
            for freq_hz in [f for f, o in self._taken.items() if o is owner]:
                del self._taken[freq_hz]

    def taken_by_other(self, freq_hz: int, owner: object) -> bool:
        holder = self._taken.get(freq_hz)  # a dict read is atomic - no lock in the per-tick path
        return holder is not None and holder is not owner


def _partition_windows(
    default_windows: list[ScanWindow], lanes: list[_Lane], index: int, count: int,
) -> tuple[list[ScanWindow], list[_Lane]]:
    """This engine's share of the scan plan when ``count`` dongles scan
    together: every engine builds the same plan from the same config and
    keeps every count-th window by frequency, so the shares never overlap
    and each dongle's cycle is ~count times shorter. A dongle left with one
    window parks on it - no retuning at all."""
    every = sorted({w.center_hz for w in default_windows} | {w.center_hz for lane in lanes for w in lane.windows})
    mine = {c for i, c in enumerate(every) if i % count == index}
    kept_lanes = []
    for lane in lanes:
        windows = [w for w in lane.windows if w.center_hz in mine]
        if windows:
            kept_lanes.append(_Lane(weight=lane.weight, windows=windows, is_range=lane.is_range))
    return [w for w in default_windows if w.center_hz in mine], kept_lanes


class ScannerEngine(threading.Thread):
    def __init__(
        self, config: AppConfig, channels: list[Channel], blacklist: list[BlacklistEntry],
        device: dict | None = None, share: tuple[int, int] = (0, 1), shared: SharedFrequencies | None = None,
    ):
        """``device`` ({"driver", "device_args"}) overrides config.device's
        for an extra dongle; ``share`` = (this engine's index, engine count)
        splits the scan plan between them (_partition_windows)."""
        super().__init__(daemon=True)
        self.signals = ScannerSignals()
        self.config = config
        self._device = device
        self._share = share
        self._shared = shared
        self.channels = channels
        self.blacklist = blacklist
        # Vectorized mirror of self.blacklist - see _rebuild_blacklist_arrays().
        # (frequencies, margins) as one object: the scan loop reads it while another thread replaces it.
        self._bl_arrays = (np.empty(0, dtype=np.float64), np.empty(0, dtype=np.float64))
        self._bl_version = 0
        self._bl_cache_ver = -1
        self._bl_mask_cache: dict[int, np.ndarray] = {}
        self._bw_version = 0
        self._bw_cache_ver = -1
        self._bin_bounds_cache: dict[int, tuple[int, float, tuple[np.ndarray, np.ndarray]]] = {}
        self._rebuild_blacklist_arrays()

        self._stop_evt = threading.Event()
        self._skip_evt = threading.Event()          # "Skip" - move on now, frequency stays scannable
        self._skip_lockout_evt = threading.Event()   # "Skip + Blacklist" - move on now, permanently blacklist it
        self._hold = False  # "Hold" - stay on the current window; a plain bool, read once per tick

        self._backend = None
        self._spectrum_worker: _SpectrumWorker | None = None
        self._last_spectrum_submit_at = 0.0
        self._edge_compensation: EdgeCompensation | None = None
        self._actual_rate: float | None = None   # what the open receiver really captures (backend.sample_rate)
        self._seen_rates_version = 0
        self._logged_checkpoints: set[str] = set()  # see _checkpoint_once()
        self._dsd_warned = False
        self._tetra_warned = False

        # Guards the scheduling state below: _rebuild_windows() replaces it
        # from the API thread while _next_window() reads it on this thread.
        self._lock = threading.Lock()
        # Listen page's "scan only this band" (set_solo_band).
        self._solo_band: VfoRangeConfig | None = None
        # schedule.signature() the windows were last built for, checked every few seconds.
        self._schedule_sig: tuple | None = None
        self._schedule_logged: tuple | None = None  # last state told to the Activity feed
        self._schedule_check_at = 0.0
        self._scheduled_decoders: tuple[str, ...] = ()
        self._priority_lanes: list[_Lane] = []
        self._default_lane = _Lane(weight=0.0, windows=[], is_range=False)
        self._scheduler: _WeightedScheduler | None = None
        self._macro_cycle_counter = 0.0
        self._default_due = False
        self._channel_bw_map: dict[int, float] = {}
        self._channel_name_map: dict[int, str] = {}
        self._channel_name_by_khz: dict[int, str] = {}  # fallback lookup - see _rebuild_windows
        self._channel_mod_map: dict[int, Modulation] = {}
        self._channel_weight_map: dict[int, float] = {}
        self._channel_map: dict[int, Channel] = {}

        self._cur_window: ScanWindow | None = None
        # center_hz -> monotonic time of the last tune, for cycle_time_changed.
        self._window_last_visit: dict[int, float] = {}
        # Lets _main_loop skip retuning to the window it's already on.
        self._last_tuned_center_hz: float | None = None
        self._slots: dict[int, _Slot] = {}
        self._primary_freq: int | None = None  # which slot's audio is on the live speaker
        self._primary_weight = -1.0
        # Per-listener waterfall audio taps (independent of _slots / Recorder / AcquisitionThread).
        self._tap_lock = threading.Lock()
        self._taps: dict[tuple[int, str], _MonitorTap] = {}
        self._hold_auto = False  # True only when Hold was started by click-to-listen
        self._tap_release_grace_s = _TAP_RELEASE_GRACE_S
        self._tap_release_timer: threading.Timer | None = None
        self._tap_release_asked = float("-inf")  # monotonic: when a page last pressed "Release"
        self.nothing_to_scan = ""  # "empty" / "blacklist" while there is no window to visit (the page says why)

        self._applied_gain_mode = ""
        self._applied_gain_db = None
        self._applied_antenna = ""
        self._default_antenna = ""
        self._failed_antennas: set[str] = set()
        # Only while the effective gain mode is "sw_auto" (agc.py).
        self._software_agc: SoftwareAgc | None = None
        # A gain step on its way: [linear factor, its dB, level before it, blocks to wait at most] (_gain_step_landed()).
        self._gain_step: list[float] | None = None
        self._plans: list = []
        self.addons = None   # the Controller's AddonManager (decoders for claimed channels); None in tests
        self._had_real_hardware = False

        # Manual recording: used from the API thread, this loop and the slot
        # pool, hence its own lock.
        self._manual_recorder: Recorder | None = None
        self._manual_recorder_lock = threading.Lock()
        # WAVs closed but not yet replaced by their mp3: still "open" to the library (gotcha 37) - a rescan in
        # that window listed a WAV the transcode then deleted, and workers got 404 for it.
        self._transcoding: set[Path] = set()
        # First frequency heard during a manual recording; the file is renamed
        # to it when the recording stops (gotcha 13).
        self._manual_recording_first_freq: int | None = None

        self._iq_recorder: IQRecorder | None = None
        self._iq_recorder_lock = threading.Lock()
        self._iq_disk_checked = 0.0
        self._disk_logged = 0.0  # monotonic time of the last disk-trouble log line

        # Parallel per-slot demod/noise reduction/writes (gotcha 12) - measured
        # 3-4.6x faster, resample_poly/FFT release the GIL.
        self._slot_pool = ThreadPoolExecutor(
            max_workers=min(32, (os.cpu_count() or 4) + 4), thread_name_prefix="slot-demod",
        )

        self._calibration_log = CalibrationLogger()
        self._last_floor_log: dict[int, float] = {}
        # freq_hz -> monotonic time of the last "recording limit reached" log line
        self._capacity_logged: dict[int, float] = {}
        # center_hz -> boost state (_register_recency_boost); this thread only.
        self._recency_boosts: dict[int, dict] = {}

        # FALCONSDR_DEBUG_LIVE_AUDIO-gated timing stats - see _DEBUG_TIMING.
        self._tick_n = 0
        self._tick_over_budget = 0
        self._tick_max_s = 0.0
        self._tick_report_at = 0.0
        self._read_n = 0
        self._read_over_budget = 0
        self._read_max_s = 0.0

        self._last_emitted_state: ScannerState | None = None

    # -- public control (safe to call from other threads) -----------
    def request_stop(self) -> None:
        self._stop_evt.set()

    def request_skip(self) -> None:
        """Leave the current transmission(s) now, without blacklisting."""
        self._skip_evt.set()

    def request_skip_and_blacklist(self) -> None:
        """request_skip() that also blacklists every active frequency. No
        confirmation on purpose: it must be fast, and undoing it is one click."""
        self._skip_lockout_evt.set()

    def set_hold(self, enabled: bool, *, auto: bool = False) -> None:
        """Stay on the window being scanned now: its channels keep opening,
        recording and closing as usual, the scanner just doesn't move on.
        auto=True marks a click-to-listen hold (released when the last tap
        listener disconnects, and never overrides a manual Hold)."""
        enabled = bool(enabled)
        with self._tap_lock:
            if self._tap_release_timer is not None:
                self._tap_release_timer.cancel()
                self._tap_release_timer = None
            if enabled:
                if not self._hold:
                    self._hold_auto = bool(auto)
                elif not auto:
                    self._hold_auto = False  # manual Hold upgrades an auto-hold
            else:
                if auto and (self._taps or not self._hold_auto):
                    self._tap_release_asked = time.monotonic()  # its own stream may not be gone yet
                    return
                self._hold_auto = False
            self._hold = enabled
            if enabled and self._hold_auto and not self._taps:
                self._arm_tap_release_locked()  # the listener never came, or has already left
            state = self._hold
        self.signals.hold_changed.emit(state)

    def _arm_tap_release_locked(self) -> None:
        """Ends an auto-hold nobody listens to, after a grace period (changing the modulation reopens the stream)."""
        if self._tap_release_timer is not None:
            self._tap_release_timer.cancel()
        asked = time.monotonic() - self._tap_release_asked < _TAP_RELEASE_ASKED_S
        timer = threading.Timer(0.0 if asked else self._tap_release_grace_s, self._release_auto_hold)
        timer.daemon = True
        self._tap_release_timer = timer
        timer.start()

    def _release_auto_hold(self) -> None:
        self.set_hold(False, auto=True)

    def hold_status(self) -> dict:
        """Reports total windows on this engine and which bands/windows are
        paused while Hold is active."""
        with self._lock:
            all_windows = list(self._default_lane.windows)
            for lane in self._priority_lanes:
                all_windows.extend(lane.windows)
            cur = self._cur_window
            held = self._hold
        total = len(all_windows)
        if not held or cur is None or total <= 1:
            return {"window_count": total, "paused_windows": 0, "paused_labels": []}
        skipped = [w for w in all_windows if w.center_hz != cur.center_hz]
        labels: list[str] = []
        seen: set[str] = set()
        for w in skipped:
            if w.band is not None:
                lbl = w.band.label or f"{w.band.start_hz / 1e6:.3f}–{w.band.stop_hz / 1e6:.3f} MHz"
            else:
                lbl = tr("Memory List")
            if lbl not in seen:
                seen.add(lbl)
                labels.append(lbl)
        return {"window_count": total, "paused_windows": len(skipped), "paused_labels": labels}

    def subscribe_tap(self, freq_hz: int, modulation: Modulation) -> queue.Queue:
        """Adds a per-listener audio tap for a frequency in this engine's window."""
        freq_hz = int(freq_hz)
        if freq_hz <= 0:
            raise ValueError("Invalid frequency")
        eff_mod = resolve_ssb_sideband(modulation, freq_hz)
        key = (freq_hz, eff_mod.value)
        q: queue.Queue = queue.Queue(maxsize=_TAP_QUEUE_SIZE)
        with self._tap_lock:
            if self._tap_release_timer is not None:
                self._tap_release_timer.cancel()
                self._tap_release_timer = None
            tap = self._taps.get(key)
            if tap is None:
                if len(self._taps) >= _MAX_MONITOR_TAPS:
                    raise ValueError(tr("Too many active waterfall listeners"))
                tap = _MonitorTap(freq_hz, eff_mod, self.sample_rate_hz)
                self._taps[key] = tap
            tap.queues.append(q)
        return q

    def unsubscribe_tap(self, q: queue.Queue) -> None:
        with self._tap_lock:
            for key, tap in list(self._taps.items()):
                if q in tap.queues:
                    tap.queues.remove(q)
                    if not tap.queues:
                        del self._taps[key]
                    break
            if not self._taps and self._hold and self._hold_auto:
                self._arm_tap_release_locked()

    def _close_all_taps(self) -> None:
        """Signals every active waterfall listener that this engine has stopped."""
        with self._tap_lock:
            if self._tap_release_timer is not None:
                self._tap_release_timer.cancel()
                self._tap_release_timer = None
            self._hold_auto = False
            taps = list(self._taps.values())
            self._taps.clear()
        for tap in taps:
            for q in tap.queues:
                try:
                    q.put_nowait(None)
                except queue.Full:
                    try:
                        q.get_nowait()
                        q.put_nowait(None)
                    except (queue.Empty, queue.Full):
                        pass

    @staticmethod
    def _process_one_tap(tap: _MonitorTap, iq, offset_hz: float, sample_rate: float, nr_on: bool, nr_strength: float) -> bytes:
        try:
            if tap.sample_rate != sample_rate:
                tap.sample_rate = float(sample_rate)
                tap.demod = Demodulator(tap.sample_rate, AUDIO_RATE)
            mono = tap.demod.demod(iq, tap.modulation, offset_hz)
            if nr_on and mono.size:
                mono = tap.nr.process(mono, strength=nr_strength)
            if mono.size == 0:
                return b""
            return (np.clip(np.asarray(mono, dtype=np.float32), -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
        except Exception:  # noqa: BLE001 - a listener tap must never break scanning
            return b""

    def _service_taps(self, iq, sample_rate: float, window: ScanWindow) -> None:
        if not self._taps:
            return
        with self._tap_lock:
            taps = [(tap, list(tap.queues)) for tap in self._taps.values() if tap.queues]
        if not taps:
            return
        half_bw = sample_rate / 2.0
        tasks = []
        for tap, queues in taps:
            offset_hz = float(tap.freq_hz - window.center_hz)
            if abs(offset_hz) > half_bw:
                continue
            nr_on, nr_strength = self._effective_noise_reduction(window, tap.freq_hz)
            fut = self._slot_pool.submit(self._process_one_tap, tap, iq, offset_hz, sample_rate, nr_on, nr_strength)
            tasks.append((queues, fut))
        for queues, fut in tasks:
            pcm16 = fut.result()
            if not pcm16:
                continue
            for q in queues:
                try:
                    q.put_nowait(pcm16)
                except queue.Full:
                    try:
                        q.get_nowait()
                        q.put_nowait(pcm16)
                    except (queue.Empty, queue.Full):
                        pass

    # -- manual continuous recording (gotcha 13) -------------------------
    # Independent of auto-recording: one continuous file for as long as it's
    # on, silence included and never trimmed. Fed with the primary slot's
    # audio (_play_and_record_slot) and with silence on idle ticks.
    def start_manual_recording(self) -> None:
        with self._manual_recorder_lock:
            if self._manual_recorder is not None:
                return
            try:
                recorder = self._open_manual_recorder()
            except OSError as exc:
                raise RuntimeError(tr("Can't start recording: {error}").format(error=exc)) from exc
            self._manual_recorder = recorder
            self._manual_recording_first_freq = None
        self.signals.manual_recording_changed.emit(True, recorder.current_path)

    def _open_manual_recorder(self) -> Recorder:
        recorder = Recorder(RecordingConfig(enabled=True, output_dir=self.config.recording.output_dir), AUDIO_RATE, single_file=True)
        recorder.start_session()
        return recorder

    def _continue_manual_recording(self, full: Recorder) -> Recorder | None:
        """The file is full (4 GB, about two days): goes on in a new one. Returns its recorder, None if stopped meanwhile."""
        with self._manual_recorder_lock:
            if self._manual_recorder is not full:
                return None
            recorder = self._open_manual_recorder()
            self._manual_recorder = recorder
            first_freq, self._manual_recording_first_freq = self._manual_recording_first_freq, None
        self.signals.manual_recording_changed.emit(True, recorder.current_path)
        self._finish_manual_file(full, first_freq)
        self.signals.log.emit(tr("Manual recording: the file reached 4 GB - continuing in a new one."))
        return recorder

    def stop_manual_recording(self) -> None:
        with self._manual_recorder_lock:
            recorder = self._manual_recorder
            if recorder is None:
                return
            self._manual_recorder = None
            first_freq = self._manual_recording_first_freq
            self._manual_recording_first_freq = None
        self.signals.manual_recording_changed.emit(False, "")
        self._finish_manual_file(recorder, first_freq)

    def _finish_manual_file(self, recorder: Recorder, first_freq: int | None) -> None:
        path = recorder.current_path
        recorder.stop_session()
        if path and first_freq is not None:
            renamed = Recorder.rename_session_file_with_frequency(Path(path), first_freq)
            if renamed is not None:
                path = str(renamed)
        if path:
            self._finish_recording(Path(path))

    def is_manual_recording(self) -> bool:
        with self._manual_recorder_lock:
            return self._manual_recorder is not None

    def open_recording_paths(self) -> set[Path]:
        """Audio files still being written - the library must not list (and
        so never sync, mirror or delete) these yet. Called from other threads."""
        recorders = [slot.recorder for slot in list(self._slots.values())]
        with self._manual_recorder_lock:
            if self._manual_recorder is not None:
                recorders.append(self._manual_recorder)
        return {Path(r.current_path) for r in recorders if r.current_path} | set(self._transcoding)

    def _feed_manual_recording(self, audio: np.ndarray, freq_hz: int | None = None) -> None:
        """Writes ``audio`` to the manual recording, if one is running.
        ``freq_hz`` (real audio only) names the file on stop."""
        with self._manual_recorder_lock:
            recorder = self._manual_recorder
        if recorder is not None:
            try:
                try:
                    recorder.write_audio(audio, real=True)
                except FileFull:
                    recorder = self._continue_manual_recording(recorder)
                    if recorder is not None:
                        recorder.write_audio(audio, real=True)
                with self._manual_recorder_lock:         # after the write: it names the file the audio went to
                    if freq_hz is not None and self._manual_recorder is recorder and self._manual_recording_first_freq is None:
                        self._manual_recording_first_freq = freq_hz
            except OSError as exc:
                self._log_disk_trouble(tr("Manual recording stopped: {error}").format(error=exc))
                self.stop_manual_recording()

    # -- raw wideband IQ recording (gotcha 15) ---------------------------
    # Fed only by SCANNING reads, never by TUNING (the tuner is settling).
    def start_raw_iq_recording(self) -> None:
        with self._iq_recorder_lock:
            if self._iq_recorder is not None:
                return
            try:
                recorder = IQRecorder(self.config.recording.output_dir, self.sample_rate_hz)
            except OSError as exc:
                raise RuntimeError(tr("Can't start recording: {error}").format(error=exc)) from exc
            self._iq_recorder = recorder
        self.signals.raw_iq_recording_changed.emit(True, recorder.current_path)

    def stop_raw_iq_recording(self) -> None:
        with self._iq_recorder_lock:
            recorder = self._iq_recorder
            if recorder is None:
                return
            self._iq_recorder = None
        try:
            recorder.close()
        except OSError:
            pass  # disk full: the data file stays, the .sigmf-meta may be missing
        self.signals.raw_iq_recording_changed.emit(False, "")

    def is_recording_raw_iq(self) -> bool:
        with self._iq_recorder_lock:
            return self._iq_recorder is not None

    def _feed_raw_iq(self, iq: np.ndarray, center_freq_hz: float) -> None:
        with self._iq_recorder_lock:
            recorder = self._iq_recorder
        if recorder is None:
            return
        now = time.monotonic()
        try:
            # Uncompressed IQ is ~19 MB/s: stop before it eats the last gigabyte.
            if now - self._iq_disk_checked > 5.0:
                self._iq_disk_checked = now
                if self._disk_low():
                    raise OSError(tr("disk almost full"))
            recorder.write(iq, center_freq_hz)
        except OSError as exc:
            self._log_disk_trouble(tr("Raw IQ recording stopped: {error}").format(error=exc))
            self.stop_raw_iq_recording()

    def _disk_low(self) -> bool:
        path = Path(self.config.recording.output_dir)
        while not path.exists() and path.parent != path:
            path = path.parent
        try:
            return shutil.disk_usage(path).free < _MIN_FREE_BYTES
        except OSError:
            return False

    def _log_disk_trouble(self, message: str) -> None:
        """At most once a minute - a full disk would otherwise log on every tick."""
        now = time.monotonic()
        if now - self._disk_logged >= _DISK_LOG_EVERY_S:
            self._disk_logged = now
            self.signals.log.emit(message)

    def _recording_failed(self, slot: _Slot, error: object) -> None:
        """The slot goes on being listened to, but its file is given up."""
        slot.recording_failed = True
        slot.recorder.abort()
        self._log_disk_trouble(
            tr("{freq} MHz: can't write the recording ({error}) - not recording").format(freq=fmt_channel(slot.freq_hz), error=error)
        )

    def update_channels(self, channels: list[Channel]) -> None:
        self.channels = channels
        self._rebuild_windows()

    def update_blacklist(self, blacklist: list[BlacklistEntry]) -> None:
        self.blacklist = blacklist
        self._rebuild_blacklist_arrays()

    def _rebuild_blacklist_arrays(self) -> None:
        """Numpy copy of enabled entries in self.blacklist for _blacklist_mask(),
        rebuilt only when the blacklist changes. Disabled entries stay saved in
        the list without blocking scanning."""
        entries = [e for e in self.blacklist if e.enabled]
        self._bl_arrays = (np.array([e.freq_hz for e in entries], dtype=np.float64),
                           np.array([e.margin_hz for e in entries], dtype=np.float64))
        self._bl_version += 1

    def _window_blacklist_mask(self, window: ScanWindow) -> np.ndarray:
        """Cached per-window blacklist mask (invalidated lazily on the scan thread
        when _bl_version changes - avoids cross-thread dict mutation and id() reuse)."""
        ver = self._bl_version
        if ver != self._bl_cache_ver:
            self._bl_mask_cache.clear()
            self._bl_cache_ver = ver
        wid = id(window)
        mask = self._bl_mask_cache.get(wid)
        if mask is not None:
            return mask
        mask = self._blacklist_mask(window.freqs)
        if len(self._bl_mask_cache) > 128:
            self._bl_mask_cache.clear()
        self._bl_mask_cache[wid] = mask
        return mask

    def _window_bin_bounds(
        self, window: ScanWindow, bin_freqs: np.ndarray, sample_rate: float,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Cached FFT (lo, hi) bin indices for ``window.freqs`` (scan-thread owned)."""
        ver = self._bw_version
        if ver != self._bw_cache_ver:
            self._bin_bounds_cache.clear()
            self._bw_cache_ver = ver
        wid = id(window)
        key = (bin_freqs.size, sample_rate)
        cached = self._bin_bounds_cache.get(wid)
        if cached is not None and cached[:2] == key:
            return cached[2]
        bounds = channel_bin_bounds(bin_freqs, window.center_hz, window.freqs, self._channel_bw_map)
        if len(self._bin_bounds_cache) > 128:
            self._bin_bounds_cache.clear()
        self._bin_bounds_cache[wid] = (*key, bounds)
        return bounds

    def _blacklist_mask(self, freqs: list[int]) -> np.ndarray:
        """Vectorized [self._is_blacklisted(f) for f in freqs]."""
        bl_freqs, bl_margins = self._bl_arrays
        if not freqs or bl_freqs.size == 0:
            return np.zeros(len(freqs), dtype=bool)
        arr = np.asarray(freqs, dtype=np.float64)[:, None]
        return np.any(np.abs(arr - bl_freqs[None, :]) <= bl_margins[None, :], axis=1)

    def request_rebuild(self) -> None:
        """Called after any change to what gets scanned, so a running scan
        picks it up without Stop/Start."""
        self._rebuild_windows()

    def set_solo_band(self, band: VfoRangeConfig | None) -> None:
        """Scan only this band (None = everything again). Safe to call
        before the thread starts."""
        self._solo_band = band
        self._rebuild_windows()

    # -- thread body ---------------------------------------------------
    def _maybe_boost_priority(self) -> None:
        """Best-effort SCHED_FIFO for this thread (like JACK/PipeWire), so
        desktop load doesn't cause live-audio dropouts. Linux only; needs root
        or an rtprio limit (often granted to the "audio" group), silently
        skipped otherwise."""
        if not hasattr(os, "sched_setscheduler"):
            return  # not Linux
        try:
            tid = threading.get_native_id()
            os.sched_setscheduler(tid, os.SCHED_FIFO, os.sched_param(10))
        except (PermissionError, OSError):
            pass

    def health(self) -> dict | None:
        """The acquisition counters (AcquisitionThread.health), None while no receiver is open."""
        backend = self._backend
        return backend.health() if backend is not None and hasattr(backend, "health") else None

    def _checkpoint_once(self, msg: str) -> None:
        """_checkpoint() once per run() - for points inside the per-tick loop."""
        if msg not in self._logged_checkpoints:
            self._logged_checkpoints.add(msg)
            _checkpoint(msg)

    def run(self) -> None:
        self._stall_sampler = None
        if _DEBUG_TIMING:
            self._stall_sampler = _StallSampler(threading.get_ident())
            self._stall_sampler.start()
        self._logged_checkpoints.clear()
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            _STARTUP_CHECKPOINT_PATH.write_text("", encoding="utf-8")  # fresh trail for this attempt - see _checkpoint()
        except OSError:
            pass
        _checkpoint("run() start")
        self._maybe_boost_priority()
        _checkpoint("priority boost attempted")
        self._setup_static()
        _checkpoint("_setup_static() done")
        connected = self._open_backend_with_retry(allow_simulated_fallback=True)
        _checkpoint(f"initial backend open done, connected={connected}")
        self._had_real_hardware = connected and self._backend.label != "simulated"

        while connected and not self._stop_evt.is_set():
            try:
                self._main_loop()
            except Exception as exc:
                # A bug in the loop lands here too, not only a lost device - keep its traceback.
                traceback.print_exc()
                error = str(exc) if isinstance(exc, (RuntimeError, OSError)) else f"{type(exc).__name__}: {exc}"
                if isinstance(exc, StreamFault) and self.config.device.async_read:
                    # Issue #14: librtlsdr's stream crashed (an access violation on some Windows dongles). Switch it
                    # off and reopen right away - the reconnect below starts at once, without a RECONNECTING state.
                    self.config.device.async_read = False
                    self.signals.async_read_disabled.emit()
                    self.signals.log.emit(tr("Continuous RTL-SDR reading failed on this receiver ({error}) - switched it off and reconnected.").format(error=error))
                else:
                    self.signals.log.emit(tr("SDR connection lost: {error}").format(error=error))
                # Nothing in here may raise: this handler is what keeps the engine alive.
                for freq_hz in list(self._slots.keys()):
                    try:
                        self._close_slot(freq_hz, reason="connection_lost")
                    except Exception:  # noqa: BLE001
                        traceback.print_exc()
                        self._slots.pop(freq_hz, None)
                if self._backend is not None:
                    try:
                        self._backend.close()
                    except Exception:  # noqa: BLE001
                        traceback.print_exc()
                    self._backend = None
                # Once real hardware has been proven present, never silently
                # drop back to fake data on reconnect - keep insisting on the
                # real device until it's actually back (or Stop is pressed).
                connected = self._open_backend_with_retry(allow_simulated_fallback=not self._had_real_hardware)
                if connected and self._backend.label != "simulated":
                    self._had_real_hardware = True

        # Stop during (re)connecting: _main_loop() never ran to emit IDLE.
        self._emit_state(ScannerState.IDLE)
        self._teardown()
        self.signals.finished.emit()

    def _setup_static(self) -> None:
        """Everything that doesn't depend on the SDR hardware being present."""
        self._spectrum_worker = _SpectrumWorker(self.signals)
        _checkpoint("_SpectrumWorker thread started")
        # Loaded once per start - the tuner's roll-off doesn't change.
        self._edge_compensation = EdgeCompensation(self.config.device.gain_mode)
        _checkpoint(f"EdgeCompensation loaded, buckets={self._edge_compensation.bucket_count}")
        if self._edge_compensation.has_data:
            self.signals.log.emit(
                tr("Edge roll-off compensation: active ({count} data buckets from listening history).").format(
                    count=self._edge_compensation.bucket_count,
                )
            )
        self._rebuild_windows()
        _checkpoint("_rebuild_windows() done")

    @property
    def driver(self) -> str:
        return str((self._device or {}).get("driver") or self.config.device.driver)

    @property
    def device_args(self) -> str:
        return str((self._device or {}).get("device_args", "")) if self._device else self.config.device.device_args

    @property
    def bias_tee(self) -> bool:
        return bool(self._device.get("bias_tee")) if self._device else self.config.device.bias_tee

    @property
    def antenna(self) -> str:
        return str((self._device or {}).get("antenna") or "") if self._device else self.config.device.antenna

    def _open_backend(self, allow_simulated_fallback: bool) -> None:
        dev = self.config.device
        driver, device_args = self.driver, self.device_args
        wanted_rate = device_rates(self.config)[self._share[0]] if self._share[0] < len(device_rates(self.config)) else dev.sample_rate_hz
        _checkpoint(f"_open_backend: constructing (driver={driver!r})")
        if allow_simulated_fallback or driver == "simulated":
            raw_backend = create_backend(
                driver, device_args, wanted_rate, dev.gain_mode, dev.gain_db,
                debug_mode=self.config.debug_mode, bias_tee=self.bias_tee, async_read=dev.async_read, antenna=self.antenna,
            )
        else:
            # Reconnect after real hardware was seen: keep failing, never fall
            # back to simulation (gotcha 8/10).
            raw_backend = open_real_backend(
                driver, device_args, wanted_rate, dev.gain_mode, dev.gain_db, self.bias_tee, dev.async_read, antenna=self.antenna,
            )
        # What the receiver really captures (an Airspy has a few fixed rates) is what everything below is built
        # on - and what the other engines plan with (SharedFrequencies).
        actual = float(getattr(raw_backend, "sample_rate", 0) or wanted_rate)
        self._actual_rate = actual
        if abs(actual - wanted_rate) > 1.0:
            self.signals.log.emit(tr("This receiver captures {actual:.2f} MHz, not {wanted:.2f} MHz - scanning with {actual:.2f} MHz.").format(
                actual=actual / 1e6, wanted=wanted_rate / 1e6))
        plan_changed = self._shared.set_rate(self._share[0], actual) if self._shared is not None else abs(actual - wanted_rate) > 1.0
        if getattr(raw_backend, "async_disabled_reason", ""):
            self.signals.log.emit(tr("The previous run ended while continuous RTL-SDR reading was on - it stays off for this run."))
        # Hardware reads happen on their own thread (gotcha 11), so nothing in
        # this loop can delay them; it proxies the backend's interface. A queue of 64 chunks is ~2 s at 2.4 MHz but
        # 300 MB at 20 MHz: bounded by memory as well.
        chunk = self._chunk_size()
        self._backend = AcquisitionThread(raw_backend, chunk, max_queued=int(min(64, max(8, 160e6 // (chunk * 8)))),
                                          debug=self.config.debug_mode)
        self._dropped_reported, self._dropped_reported_at = 0, 0.0
        _checkpoint(f"_open_backend: constructed (label={self._backend.label})")
        self._applied_gain_mode, self._applied_gain_db = dev.gain_mode, dev.gain_db
        key = self._calibration_key(dev.gain_mode)
        if key != dev.gain_mode or self._edge_compensation is None:   # its own roll-off history, see _calibration_key()
            self._edge_compensation = EdgeCompensation(key)
        if plan_changed:
            self._rebuild_windows()
        self.signals.gain_range_changed.emit(*self._backend.gain_range_db)
        antennas = getattr(self._backend, "antennas", ())
        self._default_antenna = self.antenna or (antennas[0] if antennas else "")
        self._applied_antenna = self._default_antenna
        self._failed_antennas = set()
        self.signals.antennas_changed.emit(antennas)
        if self.bias_tee and self._backend.label != "simulated":
            self.signals.log.emit(tr("Bias-T is on: the dongle powers its antenna input (until scanning stops)."))
        if self._backend.label == "simulated" and driver != "simulated":
            self.signals.log.emit(tr("SoapySDR not found/configured - running in SIMULATION mode."))
        # Whether one tick's worth of samples fits in a single readStream() call.
        mtu = getattr(self._backend, "stream_mtu", None)
        if mtu is not None:
            chunk = self._chunk_size()
            fits = tr("fits in one readStream() call") if mtu >= chunk else tr("STILL needs multiple calls per tick")
            self.signals.log.emit(
                tr("SDR stream MTU: {mtu} samples/call (tick = {chunk} samples - {fits}).").format(
                    mtu=mtu, chunk=chunk, fits=fits,
                )
            )

    def _open_backend_with_retry(self, allow_simulated_fallback: bool) -> bool:
        """Keep (re)trying to open the SDR until it works or Stop is pressed.
        Returns False only on Stop."""
        attempt = 0
        while True:
            try:
                self._open_backend(allow_simulated_fallback)
                if attempt > 0:
                    self.signals.log.emit(tr("Reconnected to the SDR - resuming scanning."))
                return True
            except Exception as exc:
                if self._stop_evt.is_set():
                    return False
                attempt += 1
                backoff = RECONNECT_BACKOFF_S[min(attempt - 1, len(RECONNECT_BACKOFF_S) - 1)]
                self.signals.log.emit(
                    tr("Failed to connect to the SDR ({error}) - retrying in {backoff}s (attempt {attempt})...").format(
                        error=exc, backoff=backoff, attempt=attempt,
                    )
                )
                self._emit_state(ScannerState.RECONNECTING)
                deadline = time.monotonic() + backoff
                while time.monotonic() < deadline:
                    if self._stop_evt.is_set():
                        return False
                    time.sleep(0.1)

    def _report_dropped_chunks(self) -> None:
        # Lost IQ = gaps in live audio and recordings - say so outside debug
        # mode too (gotcha 30: this counter is the only place that sees it).
        dropped = self._backend.chunks_dropped
        now = time.monotonic()
        if dropped > self._dropped_reported and now - self._dropped_reported_at >= 30.0:
            self.signals.log.emit(
                tr("This computer can't keep up with the SDR - {n} blocks of radio data lost (gaps in audio and recordings).")
                .format(n=dropped - self._dropped_reported)
            )
            self._dropped_reported, self._dropped_reported_at = dropped, now

    def _teardown(self) -> None:
        # Manual and raw IQ recordings can't outlive the engine that feeds them.
        self.stop_manual_recording()
        self.stop_raw_iq_recording()
        for freq_hz in list(self._slots.keys()):
            self._close_slot(freq_hz, reason="stopped")
        self._close_all_taps()
        if self._spectrum_worker is not None:
            self._spectrum_worker.stop()
        if self._backend is not None:
            self._backend.close()
        # Wait for in-flight writes/transcodes before a quick Stop/Start.
        self._slot_pool.shutdown(wait=True)
        if self._shared is not None:
            self._shared.release_all(self)

    @property
    def sample_rate_hz(self) -> float:
        """This receiver's capture width. Receivers differ (an RTL-SDR at 2.4 MHz next to a HackRF at 10), so it is
        per engine: the open receiver's real rate, else its own setting, else the main one (gotcha 46)."""
        if self._actual_rate:
            return self._actual_rate
        return self._engine_rates()[self._share[0]]

    def _engine_rates(self) -> list[float]:
        """Capture widths of all engines in engine order, as far as known: the real ones of receivers that are
        open, the configured ones otherwise. Every engine computes the same list."""
        rates = device_rates(self.config)
        if len(rates) != self._share[1]:   # the dongle list changed under a running scan: assume it was uniform
            rates = [rates[0]] * self._share[1]
        if self._shared is not None:
            for index, rate in self._shared.rates().items():
                if index < len(rates):
                    rates[index] = rate
        return rates

    def _calibration_key(self, gain_mode: str) -> str:
        """Edge roll-off is learned per kind of receiver. librtlsdr keeps the plain gain-mode key (its history is
        what the compensation was built from); another path or width - SoapySDR's different IF filter, a HackRF's
        flat passband - gets its own, so one receiver never corrects with another's curve."""
        label = getattr(self._backend, "label", "") if self._backend is not None else ""
        if label in ("", "rtlsdr_native", "rtl_tcp", "simulated"):  # rtl_tcp = the same dongle and IF filter, served over the network
            return gain_mode
        return f"{gain_mode}@{label}@{self.sample_rate_hz / 1e6:g}"

    def _rebuild_windows(self) -> None:
        """Rebuilds everything the weighted scanner needs to pick its next
        window.

        Bands and Memory List channels with weight 0 (the default) are
        pooled into one flat "default lane", scanned round-robin. Anything with
        weight > 0 becomes its own _Lane - either a "range lane" (a band,
        sweeping through its own windows turn by turn) or a "point lane" (one
        or more nearby weighted Memory List frequencies captured together in
        one window). Lanes compete via _WeightedScheduler, proportionally to
        their weight, so e.g. a band and a channel both weighted 1 alternate
        turns 50/50 regardless of how many windows the band itself has.

        The default lane gets a turn whenever a range-lane completes a full
        lap over its own windows (or, if priority lanes exist but none of
        them are range-lanes, once every full weighted-scheduler cycle) -
        that's what makes weight-0 items "wait their turn" and then get
        visited promptly once the weighted stuff has had a full sweep.
        """
        rates = self._engine_rates()
        # With receivers of different widths the plan is made for the narrowest, so every window fits every one.
        mixed = max(rates) - min(rates) > 1.0
        sample_rate = min(rates)
        if self._shared is not None:
            self._seen_rates_version = self._shared.rates_version
        mem_bw = float(self.config.memory_channel_bandwidth_hz)

        if self._solo_band is not None:
            # Solo band (set_solo_band): nothing else competes for airtime.
            channels = []
            enabled_channels: list[Channel] = []
            weighted_channels: list[Channel] = []
            plain_channels: list[Channel] = []
            enabled_bands = [self._solo_band] if self._solo_band.enabled else []
            self._scheduled_decoders = ()
        else:
            plan = self._schedule_plan()
            enabled_bands, memory_on = list(plan.bands), plan.memory
            self._scheduled_decoders = plan.decoders
            channels = list(self.channels) if memory_on else []
            enabled_channels = [c for c in channels if c.enabled]
            weighted_channels = [c for c in enabled_channels if c.weight > 0]
            plain_channels = [c for c in enabled_channels if c.weight <= 0]
            if self.addons is not None and plan.decoders:
                for dec_id in plan.decoders:
                    for dband in self.addons.decoder_bands(dec_id):
                        if any(b.start_hz <= dband.start_hz <= b.stop_hz for b in enabled_bands):
                            continue
                        if any(abs(c.freq_hz - dband.start_hz) <= 100 for c in enabled_channels):
                            continue
                        enabled_bands.append(dband)
        self._schedule_sig = schedule.plan_signature(self._plans)
        if self._solo_band is not None or self._share[0] >= len(self._plans):
            group = tuple(range(self._share[1]))                 # solo band: nothing from the schedule; all receivers share it
        else:
            group = self._plans[self._share[0]].group or (self._share[0],)

        weighted_bands = [b for b in enabled_bands if b.weight > 0]
        plain_bands = [b for b in enabled_bands if b.weight <= 0]

        bw_map: dict[int, float] = {}
        name_map: dict[int, str] = {}
        mod_map: dict[int, Modulation] = {}
        # Only used to decide which simultaneously-active channel gets the
        # live speaker when more than one is on at once - see _open_slot().
        weight_map: dict[int, float] = {}

        def _claim(freq: int, bw: float, mod: Modulation, name: str = "", weight: float = 0.0) -> None:
            bw_map[freq] = bw
            # SSB means "auto" to the user - resolved to USB/LSB per frequency.
            mod_map[freq] = resolve_ssb_sideband(mod, freq)
            weight_map[freq] = weight
            if name:
                name_map[freq] = name

        def _extend_edges(windows: list[ScanWindow], step_hz: float, band_freqs: set[int] | None = None) -> None:
            """Adds probe frequencies just past the lowest/highest window's
            edge, so a signal right at a band's boundary isn't lost in the
            unwatched margin (channelizer.extend_boundary_window - no extra
            retune). Probes inherit the edge channel's modulation/weight.

            ``band_freqs`` limits this to edges of a real swept band: a lone
            channel's "edge" is the channel itself, and extending it
            fabricated dozens of fake detections (gotcha 31)."""
            if not windows:
                return
            lowest = min(windows, key=lambda w: min(w.freqs))
            highest = max(windows, key=lambda w: max(w.freqs))
            for window, direction in ((lowest, "below"), (highest, "above")):
                edge_freq = min(window.freqs) if direction == "below" else max(window.freqs)
                if band_freqs is not None and edge_freq not in band_freqs:
                    continue
                mod = mod_map.get(edge_freq, Modulation.AM)
                weight = weight_map.get(edge_freq, 0.0)
                added = False
                for f in extend_boundary_window(window, sample_rate, step_hz, direction):
                    if f not in bw_map:
                        _claim(f, step_hz, mod, weight=weight)
                        window.freqs.append(f)
                        added = True
                if added:
                    window.freqs.sort()

        priority_lanes: list[_Lane] = []

        # -- priority point-lanes: weighted Memory List channels; nearby ones
        # share one window and the higher weight. ---------------------------
        if weighted_channels:
            weight_by_freq = {c.freq_hz: c.weight for c in weighted_channels}
            mod_by_freq = {c.freq_hz: c.modulation for c in weighted_channels}
            name_by_freq = {c.freq_hz: c.name for c in weighted_channels}
            bw_by_freq = {c.freq_hz: float(c.bandwidth_hz) if c.bandwidth_hz else mem_bw for c in weighted_channels}
            groups = plan_windows([c.freq_hz for c in weighted_channels], sample_rate, max(bw_by_freq.values(), default=mem_bw))
            for wgroup in groups:
                lane_weight = max(weight_by_freq[f] for f in wgroup.freqs)
                owning_band = _overlapping_band(wgroup.freqs, enabled_bands)
                if owning_band is not None:
                    # Inside a scanned band: go wide, so the visit also covers its neighbours.
                    windows = _wide_anchor_windows(wgroup.freqs, owning_band, sample_rate)
                    band_mod = (Modulation(owning_band.modulation)
                                if owning_band.modulation in Modulation._value2member_map_ else Modulation.AM)
                    for w in windows:
                        w.antenna = owning_band.antenna or ""
                        for f in w.freqs:
                            if f in mod_by_freq:
                                _claim(f, bw_by_freq.get(f, mem_bw), mod_by_freq[f], name_by_freq.get(f, ""), weight_by_freq[f])
                            elif f not in bw_map:
                                _claim(f, float(max(1, owning_band.step_hz)), band_mod, weight=owning_band.weight)
                else:
                    windows = [wgroup]
                    for f in wgroup.freqs:
                        _claim(f, bw_by_freq.get(f, mem_bw), mod_by_freq.get(f, Modulation.AM), name_by_freq.get(f, ""),
                               weight_by_freq.get(f, 0.0))
                priority_lanes.append(_Lane(weight=lane_weight, windows=windows, is_range=False))

        # A pooled window gets a band's overrides only if all its frequencies
        # come from that band; a window spanning two bands uses global settings.
        freq_to_band: dict[int, VfoRangeConfig] = {}

        # -- priority range-lanes: weighted bands, each sweeping its own
        # grid in its own internal rotation across turns. -------------------
        for vr in weighted_bands:
            freqs, band_mod, total = _band_grid(vr)
            if total > len(freqs):
                self.signals.log.emit(
                    tr("Too many channels in band \"{label}\" ({count}) - thinned every {every}.").format(
                        label=vr.label, count=total, every=-(-total // MAX_VFO_CHANNELS),
                    )
                )
            for f in freqs:
                if f not in bw_map:
                    _claim(f, float(max(1, vr.step_hz)), band_mod, weight=vr.weight)
                freq_to_band[f] = vr
            windows = plan_windows(freqs, sample_rate, max(1, vr.step_hz))
            # start == stop ("Single frequency" on Listen) is a point, not a
            # range - no edge to extend (gotcha 31).
            if vr.start_hz != vr.stop_hz:
                _extend_edges(windows, float(max(1, vr.step_hz)))
            for w in windows:
                w.band = vr  # unambiguous: this whole lane is one band's own grid
                w.antenna = vr.antenna or ""
            priority_lanes.append(_Lane(weight=vr.weight, windows=windows, is_range=True))

        # -- default lane: everything with weight 0, pooled together. -------
        default_freqs: list[int] = []
        # Real swept-band frequencies - the only edges _extend_edges() may extend.
        band_freqs: set[int] = set()
        for c in plain_channels:
            if c.freq_hz not in bw_map:
                _claim(c.freq_hz, float(c.bandwidth_hz) if c.bandwidth_hz else mem_bw, c.modulation, c.name, c.weight)
            default_freqs.append(c.freq_hz)
        for vr in plain_bands:
            freqs, band_mod, total = _band_grid(vr)
            if total > len(freqs):
                self.signals.log.emit(
                    tr("Too many channels in band \"{label}\" ({count}) - thinned every {every}.").format(
                        label=vr.label, count=total, every=-(-total // MAX_VFO_CHANNELS),
                    )
                )
            for f in freqs:
                if f not in bw_map:
                    _claim(f, float(max(1, vr.step_hz)), band_mod, weight=vr.weight)
                default_freqs.append(f)
                freq_to_band[f] = vr
                # Single-point "band": no edge to extend (gotcha 31).
                if vr.start_hz != vr.stop_hz:
                    band_freqs.add(f)

        default_grouping_bw = max((bw_map[f] for f in default_freqs), default=25_000.0)
        # Partition by requested antenna port so bands on different antenna ports
        # never share one capture window.
        by_ant: dict[str, list[int]] = {}
        for f in default_freqs:
            ant = (freq_to_band[f].antenna or "") if f in freq_to_band else ""
            by_ant.setdefault(ant, []).append(f)
        default_windows: list[ScanWindow] = []
        for ant, ant_freqs in by_ant.items():
            ant_bw = max((bw_map[f] for f in ant_freqs), default=default_grouping_bw)
            ant_windows = plan_windows(ant_freqs, sample_rate, ant_bw)
            _extend_edges(ant_windows, ant_bw, band_freqs)
            for w in ant_windows:
                w.antenna = ant
                # VfoRangeConfig is a plain (mutable, unhashable) dataclass, so
                # identity-compare (`is`) rather than building a set of them.
                owners = [freq_to_band[f] for f in w.freqs if f in freq_to_band]
                if owners and all(b is owners[0] for b in owners):
                    w.band = owners[0]
            default_windows.extend(ant_windows)

        # Display names from all channels, enabled or not, matched by rounded
        # kHz - like the Recordings page: a disabled channel can still be
        # caught by a band sweep, and a typed-in frequency rarely hits a
        # band's grid to the Hz.
        name_by_khz: dict[int, str] = {}
        for c in self.channels:
            if c.name:
                name_by_khz[round(c.freq_hz / 1000)] = c.name

        ranges = device_ranges(self.config)
        if len(ranges) != self._share[1]:  # the dongle list changed under a running scan: ignore ranges until restart
            ranges = [(0, OPEN_END_HZ)] * self._share[1]
        # Receivers outside this plan's group (held by an add-on, scanning something of their own) hold nothing here.
        eff = [r if j in group else (OPEN_END_HZ, OPEN_END_HZ) for j, r in enumerate(ranges)]
        if is_limited(eff) or mixed:
            default_windows, priority_lanes = split_by_range(
                default_windows, priority_lanes, self._share[0], eff, weights=rates if mixed else None)
            if mixed:   # a wider receiver joins its small windows instead of retuning for each
                own_rate = rates[self._share[0]]
                default_windows = widen_windows(default_windows, own_rate, bw_map, default_grouping_bw)
                priority_lanes = [_Lane(weight=lane.weight, is_range=lane.is_range,
                                        windows=widen_windows(lane.windows, own_rate, bw_map, default_grouping_bw) if lane.is_range else lane.windows)
                                  for lane in priority_lanes]
            low, high = ranges[self._share[0]]
            if not default_windows and not priority_lanes and (low > 0 or high < OPEN_END_HZ):
                self.signals.log.emit(tr("Nothing for this receiver to scan inside its antenna range ({low}-{high} MHz).").format(
                    low=f"{low / 1e6:g}", high="..." if high >= OPEN_END_HZ else f"{high / 1e6:g}"))
        elif self._share[1] > 1:
            default_windows, priority_lanes = _partition_windows(default_windows, priority_lanes, group.index(self._share[0]), len(group))

        # Include already-scanned channels that fall in each window's outer 5% IQ
        # skirt (between USABLE_FRACTION/2 and Nyquist - channel_bw). Window spacing
        # still keeps every channel in the clean inner 90% of its home window, while
        # parked windows no longer miss strong edge transmissions visible on the waterfall.
        own_rate = rates[self._share[0]]
        all_pool = sorted(bw_map)
        half_iq = own_rate / 2.0
        range_lo, range_hi = ranges[self._share[0]]

        def _attach_skirt_freqs(win_list: list[ScanWindow]) -> None:
            for w in win_list:
                lo_i = bisect.bisect_left(all_pool, int(w.center_hz - half_iq))
                hi_i = bisect.bisect_right(all_pool, int(w.center_hz + half_iq))
                if lo_i >= hi_i:
                    continue
                existing = set(w.freqs)
                # Track band objects already present in a mixed / bandless window by id()
                # (VfoRangeConfig is unhashable) so unrelated bands with their own overrides
                # are never pulled into a Memory List or mixed window.
                if w.band is None:
                    win_band_ids = {id(freq_to_band[wf]) for wf in w.freqs if wf in freq_to_band}
                    win_has_mem = any(wf not in freq_to_band for wf in w.freqs)
                else:
                    win_band_ids = set()
                    win_has_mem = False
                added = False
                for f in all_pool[lo_i:hi_i]:
                    if f in existing or f < range_lo or f > range_hi:
                        continue
                    guard = max(bw_map.get(f, 12_500.0), 12_500.0)
                    if abs(f - w.center_hz) > half_iq - guard:
                        continue
                    owner = freq_to_band.get(f)
                    if w.band is not None:
                        if owner is not w.band:
                            continue
                    else:
                        if ((owner.antenna or "") if owner is not None else "") != w.antenna:
                            continue
                        if owner is not None:
                            if id(owner) not in win_band_ids:
                                continue
                        elif not win_has_mem:
                            continue
                    w.freqs.append(f)
                    existing.add(f)
                    added = True
                if added:
                    w.freqs.sort()

        _attach_skirt_freqs(default_windows)
        for lane in priority_lanes:
            _attach_skirt_freqs(lane.windows)

        with self._lock:
            self._priority_lanes = priority_lanes
            self._default_lane = _Lane(weight=0.0, windows=default_windows, is_range=False)
            self._scheduler = _WeightedScheduler(priority_lanes) if priority_lanes else None
            self._macro_cycle_counter = 0.0
            self._default_due = False
            self._channel_bw_map = bw_map
            self._bw_version += 1
            self._bl_version += 1
            self._channel_name_map = name_map
            self._channel_name_by_khz = name_by_khz
            self._channel_mod_map = mod_map
            self._channel_weight_map = weight_map
            self._channel_map = {c.freq_hz: c for c in enabled_channels}

        total_windows = len(default_windows) + sum(len(lane.windows) for lane in priority_lanes)
        extra = (
            " " + tr("({count} priority-weighted entries)").format(count=len(priority_lanes))
            if priority_lanes else ""
        )
        self.signals.log.emit(
            tr("Wideband scanning: {channels} channels in {windows} capture window(s) ({mhz:.2f} MHz each){extra}.").format(
                channels=len(bw_map), windows=total_windows, mhz=rates[self._share[0]] / 1e6, extra=extra,
            )
        )

    def _chunk_size(self) -> int:
        return max(1, int(self.sample_rate_hz * CHUNK_SECONDS))

    def _is_blacklisted(self, freq_hz: int) -> bool:
        return any(e.contains(freq_hz) for e in self.blacklist)

    def _maybe_apply_gain(self, window: ScanWindow | None) -> None:
        """Applies the effective gain mode, polled every iteration (gotcha
        27): "manual" and "auto" (hardware AGC) go straight to the backend;
        entering "sw_auto" starts a SoftwareAgc at the configured gain, which
        _maybe_run_software_agc() then steps every tick."""
        mode, db = self._effective_gain(window)
        if mode == "sw_auto":
            if self._applied_gain_mode != "sw_auto" or self._software_agc is None:
                self._software_agc = SoftwareAgc(db)
                self._backend.set_gain("manual", db)
                self._applied_gain_mode, self._applied_gain_db = "sw_auto", db
            return
        self._software_agc = None
        if mode != self._applied_gain_mode or db != self._applied_gain_db:
            self._backend.set_gain(mode, db)
            self._applied_gain_mode, self._applied_gain_db = mode, db

    def _effective_antenna(self, window: ScanWindow | None) -> str:
        band = _live_band(self.config, window)
        if band is not None and band.antenna:
            return band.antenna
        if window is not None and window.antenna:
            return window.antenna
        return self._default_antenna

    def _maybe_apply_antenna(self, window: ScanWindow | None) -> None:
        want = self._effective_antenna(window)
        if not want or want == self._applied_antenna or want in self._failed_antennas:
            return
        if not hasattr(self._backend, "set_antenna"):
            return
        try:
            self._backend.set_antenna(want)
            self._applied_antenna = want
            self._last_tuned_center_hz = None  # force settle on the new antenna input
        except Exception as exc:  # noqa: BLE001 - an unsupported port name must not stop scanning
            self._failed_antennas.add(want)
            self.signals.log.emit(tr("Could not switch antenna to \"{antenna}\" ({error})").format(antenna=want, error=exc))

    def _maybe_run_software_agc(self, iq: np.ndarray) -> None:
        """Steps the SoftwareAgc from this tick's IQ peak; no-op unless "sw_auto"."""
        if self._software_agc is None or iq.size == 0:
            return
        # Power (real^2 + imag^2) avoids 72k complex sqrt() calls from np.abs(iq) on every tick.
        pwr = iq.real * iq.real + iq.imag * iq.imag
        level_db = 10.0 * math.log10(float(np.mean(pwr)) + 1e-18)
        if self._gain_step is not None:
            if not self._gain_step_landed(level_db):
                return
        peak = math.sqrt(float(np.max(pwr)))
        old_gain_db = self._software_agc.gain_db
        # Somebody is talking: only clipping or a really wrong level is worth a step now, the rest waits for the pause.
        busy = bool(self._taps) or any(s.linger_deadline is None for s in self._slots.values())
        new_gain = self._software_agc.step(peak, self._backend.gain_range_db, busy)
        if new_gain is not None:
            self._backend.set_gain("manual", new_gain)
            self._applied_gain_db = new_gain
            step_db = new_gain - old_gain_db
            self._gain_step = [10.0 ** (step_db / 20.0), step_db, level_db, _GAIN_STEP_MAX_BLOCKS]

    def _gain_step_landed(self, level_db: float) -> bool:
        """The stream runs on through a gain step, so one or two more blocks at the old gain come first (measured: 30-60 ms).
        Once the level has moved, pre-scales each slot's output AGC so the step isn't heard."""
        factor, step_db, before_db, left = self._gain_step
        moved = level_db - before_db
        if abs(moved - step_db) >= abs(moved) and left > 1:
            self._gain_step[3] -= 1
            return False
        self._gain_step = None
        for slot in self._slots.values():
            slot.demod.notify_rf_gain_change(factor)
            # A gain step moves every channel's dB level together -
            # left in the history it reads as "correlated" to
            # _detect_reflections() and got real signals discarded.
            slot.level_history.clear()
        if self._taps:
            with self._tap_lock:
                tap_list = list(self._taps.values())
            for tap in tap_list:
                tap.demod.notify_rf_gain_change(factor)
        return True

    def _schedule_plan(self) -> "schedule.Plan":
        """This receiver's plan now (schedule.assignments): what it scans, who it splits that with, or the add-on
        that holds it. Every engine computes all plans from the same config, so they agree without talking."""
        addons = self.addons
        self._plans = schedule.assignments(
            self.config, self._share[1], getattr(self.config, "_held_dongles", ()),
            addon_receiver=(lambda a: addons.receiver(a, 0)) if addons is not None else (lambda a: 0),
            addon_ok=addons.can_run if addons is not None else (lambda a: True),
            decoder_ok=addons.can_decode if addons is not None else (lambda a: True))
        return self._plans[self._share[0]]

    def _maybe_follow_schedule(self) -> None:
        """Rebuilds the windows when a schedule entry starts or ends."""
        now = time.monotonic()
        if now < self._schedule_check_at:
            return
        self._schedule_check_at = now + 5.0
        plan = self._schedule_plan()
        sig = schedule.plan_signature(self._plans)
        if sig != self._schedule_logged and self.config.schedule.enabled:
            entries = self.config.schedule.entries
            names = [entries[i].name or f"{entries[i].start}-{entries[i].end}" for i in plan.entries]
            if plan.addon:
                text = tr("Schedule: {addon} has this receiver now.").format(addon=plan.addon)
            elif names:
                text = tr("Schedule: now {names}.").format(names=", ".join(names))
                if plan.decoders:
                    text += " " + tr("Decoders: {names}.").format(names=", ".join(plan.decoders))
            elif self.config.schedule.outside == "normal":
                text = tr("Schedule: outside the time ranges - scanning as usual.")
            else:
                text = tr("Schedule: nothing planned right now - scanning paused.")
            self.signals.log.emit(text)
        self._schedule_logged = sig
        if sig != self._schedule_sig:
            self._rebuild_windows()

    def _next_window(self) -> ScanWindow | None:
        self._maybe_follow_schedule()
        with self._lock:
            for _ in range(MAX_PICK_ATTEMPTS):
                window = self._pick_next_locked()
                if window is None:
                    return None
                if not self._window_blacklist_mask(window).all():
                    return window
            return None

    def _due_recency_boost_locked(self) -> ScanWindow | None:
        """A boosted window whose extra visit is due, if any. Checked before
        the normal rotation, but only ever one extra pick in between."""
        if not self._recency_boosts:
            return None
        now = time.monotonic()
        expired = [k for k, b in self._recency_boosts.items() if now >= b["expires_at"]]
        for k in expired:
            del self._recency_boosts[k]
        if not self.config.recency_boost.enabled:
            return None
        for boost in self._recency_boosts.values():
            if now >= boost["next_due"]:
                boost["next_due"] = now + boost["interval"]
                return boost["window"]
        return None

    def _pick_next_locked(self) -> ScanWindow | None:
        """Call with self._lock held; rules in _rebuild_windows()."""
        boosted = self._due_recency_boost_locked()
        if boosted is not None:
            return boosted

        if self._default_due and self._default_lane.windows:
            self._default_due = False
            return self._default_lane.advance()

        if self._scheduler is not None and self._scheduler.lanes:
            lane = self._scheduler.pick()
            window = lane.advance()
            if lane.is_range and lane.just_wrapped:
                self._default_due = True
            elif not any(l.is_range for l in self._scheduler.lanes):
                # No range-lane to hook the "give weight-0 stuff a turn" event
                # onto - fall back to once per full weighted-scheduler cycle.
                self._macro_cycle_counter += 1
                if self._macro_cycle_counter >= self._scheduler.total_weight:
                    self._macro_cycle_counter = 0.0
                    self._default_due = True
            return window

        return self._default_lane.advance()

    def _emit_state(self, state: ScannerState) -> None:
        """Emits only actual changes - SCANNING re-derives it every tick."""
        if state == self._last_emitted_state:
            return
        self._last_emitted_state = state
        self.signals.state_changed.emit(state.value)

    def _display_state(self) -> ScannerState:
        """Status shown in the UI, derived from the slots; doesn't drive the loop."""
        if not self._slots:
            return ScannerState.SCANNING
        if any(s.linger_deadline is None for s in self._slots.values()):
            return ScannerState.SIGNAL_DETECTED
        return ScannerState.LINGER

    # A spectrum frame every tick (~33/s) once caused enough GIL contention
    # to overflow AcquisitionThread's queue (gotcha 30).
    _SPECTRUM_FPS = 10.0

    def _submit_spectrum(
        self, spectrum: tuple | None, sample_rate: float, center_hz: float, trigger_dbfs: float, custom: bool = False,
    ) -> None:
        """Hands the already-computed spectrum_cumsum() to _SpectrumWorker, at
        most _SPECTRUM_FPS times a second - a skipped frame only affects the display."""
        now = time.monotonic()
        if now - self._last_spectrum_submit_at < 1.0 / self._SPECTRUM_FPS:
            return
        self._last_spectrum_submit_at = now
        self._spectrum_worker.submit(spectrum, sample_rate, center_hz, trigger_dbfs, custom)

    def _emit_freqs(self) -> None:
        """What the frequency display shows: every
        currently active channel (primary - the audible one - first, the
        rest by descending weight), or a placeholder describing the tuned
        window while nothing's active yet."""
        order = sorted(
            self._slots.keys(),
            key=lambda f: (0 if f == self._primary_freq else 1, -self._channel_weight_map.get(f, 0.0)),
        )
        entries = [(f, self._slots[f].name) for f in order]
        if not entries and self._cur_window is not None:
            window = self._cur_window
            if len(window.freqs) == 1:  # the frequency as entered - the tuner sits a little beside it
                entries = [(window.freqs[0], self._channel_name_map.get(window.freqs[0], ""))]
            else:
                entries = [(window.center_hz, tr("{count} channels in window").format(count=len(window.freqs)))]
        self.signals.freq_changed.emit(entries)

    def _main_loop(self) -> None:
        _checkpoint("_main_loop() entered")
        state = ScannerState.CALCULATE_NEXT_FREQ
        self._emit_state(state)
        tuning_deadline = scanning_deadline = 0.0
        sample_rate = self.sample_rate_hz

        while not self._stop_evt.is_set():
            if self._shared is not None and self._shared.rates_version != self._seen_rates_version:
                self._rebuild_windows()   # a receiver turned out to capture another width: the shared plan changes
            self._maybe_apply_gain(self._cur_window)
            self._maybe_apply_antenna(self._cur_window)
            chunk = self._chunk_size()

            if state == ScannerState.CALCULATE_NEXT_FREQ:
                self._checkpoint_once("first CALCULATE_NEXT_FREQ")
                window = self._next_window()
                if window is None:
                    with self._lock:
                        planned = self._default_lane.windows or any(lane.windows for lane in self._priority_lanes)
                    self.nothing_to_scan = "blacklist" if planned else "empty"
                    time.sleep(0.3)
                    continue
                self.nothing_to_scan = ""
                self._cur_window = window
                self._maybe_apply_antenna(window)
                self._emit_freqs()  # no slots active here (guaranteed - see below) -> shows the window placeholder
                if window.center_hz == self._last_tuned_center_hz:
                    # Already tuned here (narrow or solo band): skip the
                    # retune, the settle wait and a bogus cycle time.
                    scanning_deadline = time.monotonic() + self.config.timing.scanning_dwell_ms / 1000.0
                    state = ScannerState.SCANNING
                    self._emit_state(state)
                else:
                    self._backend.set_frequency(window.center_hz)
                    self._last_tuned_center_hz = window.center_hz
                    self._checkpoint_once("first set_frequency() done")
                    now = time.monotonic()
                    last_visit = self._window_last_visit.get(window.center_hz)
                    self._window_last_visit[window.center_hz] = now
                    if last_visit is not None:
                        self.signals.cycle_time_changed.emit(now - last_visit)
                    tuning_deadline = time.monotonic() + self._effective_tuning_time_ms(window) / 1000.0
                    state = ScannerState.TUNING
                    self._emit_state(state)

            elif state == ScannerState.TUNING:
                self._checkpoint_once("first TUNING read() about to run")
                self._backend.read(chunk)  # discard: head is muted while the tuner settles
                self._checkpoint_once("first TUNING read() returned")
                self._skip_evt.clear()
                self._skip_lockout_evt.clear()
                if time.monotonic() >= tuning_deadline:
                    scanning_deadline = time.monotonic() + self.config.timing.scanning_dwell_ms / 1000.0
                    state = ScannerState.SCANNING
                    self._emit_state(state)

            elif state == ScannerState.SCANNING:
                self._checkpoint_once("first SCANNING read() about to run")
                read_start = time.monotonic() if _DEBUG_TIMING else 0.0
                iq = self._backend.read(chunk)
                self._report_dropped_chunks()
                self._checkpoint_once("first SCANNING read() returned")
                if _DEBUG_TIMING:
                    self._record_read_timing(time.monotonic() - read_start)
                tick_start = time.monotonic() if _DEBUG_TIMING else 0.0
                window = self._cur_window
                self._feed_raw_iq(iq, window.center_hz)
                self._maybe_run_software_agc(iq)

                # One FFT, shared by both steps below.
                spectrum = spectrum_cumsum(iq, sample_rate)

                # 1. Advance whatever's already active (demod/play/record,
                # decide continue/linger/close) - see _service_active_slots.
                primary_level = self._service_active_slots(iq, spectrum, sample_rate, window)
                self._service_taps(iq, sample_rate, window)
                any_active = bool(self._slots)
                if not any_active:
                    # Idle tick: keep a manual recording continuous with silence.
                    self._feed_manual_recording(
                        np.zeros(max(1, round(AUDIO_RATE * CHUNK_SECONDS)), dtype=np.float32)
                    )

                # 2. New activity - a first detection in this window, or one
                # more channel next to those already active.
                bl_mask = self._window_blacklist_mask(window)
                # A broadcast FM station fills ~±100 kHz, so the channels
                # next to an active WFM slot only see its sidebands - never
                # a second station (a constant-envelope FM sideband also
                # slips past _detect_reflections, which needs level swings).
                wfm_active = [
                    s.freq_hz for s in self._slots.values() if s.modulation == Modulation.WFM
                ]
                tetra_active = [
                    s.freq_hz for s in self._slots.values() if s.modulation == Modulation.TETRA
                ]
                use_all_bounds = (
                    not self._slots and self._shared is None and not bl_mask.any()
                )
                if use_all_bounds:
                    candidate_freqs = window.freqs
                    cand_indices = None
                else:
                    candidate_freqs = []
                    cand_indices = []
                    slots = self._slots
                    shared = self._shared
                    for idx, (f, blocked) in enumerate(zip(window.freqs, bl_mask)):
                        if (not blocked and f not in slots
                                and not any(abs(f - w) < _WFM_GUARD_HZ for w in wfm_active)
                                and not any(abs(f - t) < _TETRA_GUARD_HZ for t in tetra_active)
                                and not (shared and shared.taken_by_other(f, self))):
                            candidate_freqs.append(f)
                            cand_indices.append(idx)
                raw_powers: dict[int, float] = {}
                best_freq = best_level = None
                cand_freq = cand_level = cand_trigger = None
                if candidate_freqs:
                    if spectrum is not None and cand_indices is None:
                        bounds = self._window_bin_bounds(window, spectrum[0], sample_rate)
                        raw_powers = channel_powers_from_spectrum(
                            spectrum, window.center_hz, candidate_freqs, self._channel_bw_map, bin_bounds=bounds,
                        )
                    elif spectrum is not None and len(candidate_freqs) > 16:
                        # Slice precomputed window bin bounds in one pass (no searchsorted on 72k bins).
                        w_lo, w_hi = self._window_bin_bounds(window, spectrum[0], sample_rate)
                        raw_powers = channel_powers_from_spectrum(
                            spectrum, window.center_hz, candidate_freqs, self._channel_bw_map,
                            bin_bounds=(w_lo[cand_indices], w_hi[cand_indices]),
                        )
                    else:
                        raw_powers = channel_powers_from_spectrum(
                            spectrum, window.center_hz, candidate_freqs, self._channel_bw_map,
                        )
                    # Edge-corrected for triggering only; raw_powers go to logs/metadata.
                    corrected = self._apply_edge_compensation(raw_powers, window.center_hz)
                    best_freq, best_level = _strongest(corrected)
                    triggered = [
                        (f, lvl, self._effective_trigger_dbfs(window, f))
                        for f, lvl in corrected.items()
                        if lvl >= self._effective_trigger_dbfs(window, f)
                    ]
                    if triggered:
                        cand_freq, cand_level, cand_trigger = max(triggered, key=lambda x: x[1])

                effective_trigger = self._effective_trigger_dbfs(window)
                self.signals.level_changed.emit(
                    primary_level if primary_level is not None
                    else (best_level if best_level is not None else -120.0)
                )
                band = _live_band(self.config, window)
                self._submit_spectrum(
                    spectrum, sample_rate, window.center_hz, effective_trigger,
                    band is not None and band.has_advanced_overrides,
                )
                self._emit_state(self._display_state())

                if self._skip_evt.is_set() or self._skip_lockout_evt.is_set():
                    lockout = self._skip_lockout_evt.is_set()
                    if any_active:
                        self._skip_all_slots(lockout)
                    elif lockout and best_freq is not None:
                        self.signals.blacklisted.emit(best_freq)
                    self._skip_evt.clear()
                    self._skip_lockout_evt.clear()
                    if self._hold:  # Skip means "leave" - a hold would just reopen it next tick
                        self.set_hold(False)
                    state = ScannerState.CALCULATE_NEXT_FREQ
                    self._emit_state(state)
                elif self._tetra_visit_done():
                    # Continuous 24/7 TETRA base station beacon(s) with no active clear voice:
                    # release the window after _TETRA_SCAN_VISIT_S so multi-window scanning moves on.
                    for f in list(self._slots.keys()):
                        self._close_slot(f, reason="tetra_visit")
                    state = ScannerState.CALCULATE_NEXT_FREQ
                    self._emit_state(state)
                elif cand_freq is not None:
                    if self._at_recording_capacity(cand_freq):
                        now = time.monotonic()
                        if self._cand_records_audio(cand_freq) and now - self._capacity_logged.get(cand_freq, 0.0) > 30.0:
                            self._capacity_logged[cand_freq] = now
                            self.signals.log.emit(
                                tr("Limit of {n} simultaneous recordings reached - {freq} MHz not recorded").format(
                                    n=self.config.recording.max_concurrent_recordings, freq=fmt_channel(cand_freq),
                                )
                            )
                        if not any_active and not self._hold and now >= scanning_deadline:
                            state = ScannerState.CALCULATE_NEXT_FREQ
                            self._emit_state(state)
                    else:
                        raw_level = raw_powers[cand_freq]
                        self._calibration_log.log_detect(
                            cand_freq, window.center_hz, sample_rate, self._calibration_key(self._applied_gain_mode),
                            self._applied_gain_db, raw_level, cand_trigger,
                            self._channel_bw_map.get(cand_freq, 0.0),
                        )
                        self._open_slot(cand_freq, window, raw_level)
                elif not any_active and not self._hold and time.monotonic() >= scanning_deadline:
                    # Nothing active and the dwell is over - move on.
                    self._maybe_log_floor(iq, sample_rate, window)
                    state = ScannerState.CALCULATE_NEXT_FREQ
                    self._emit_state(state)

                if _DEBUG_TIMING:
                    self._record_tick_timing(time.monotonic() - tick_start)

        # Stop requested mid-transmission: make sure any open segment(s) are closed.
        for freq_hz in list(self._slots.keys()):
            self._close_slot(freq_hz, reason="stopped")
        self._close_all_taps()
        self._emit_state(ScannerState.IDLE)

    def _record_read_timing(self, elapsed: float) -> None:
        """Debug: how long backend.read() blocks; a stall gets its own line."""
        self._read_n += 1
        if elapsed > CHUNK_SECONDS:
            self._read_over_budget += 1
        self._read_max_s = max(self._read_max_s, elapsed)
        if elapsed > _READ_STALL_LOG_THRESHOLD_S:
            print(
                f"[scanner-timing STALL {time.strftime('%H:%M:%S')}] backend.read() blocked for "
                f"{elapsed * 1000:.0f}ms (budget {CHUNK_SECONDS * 1000:.0f}ms) - active_slots={len(self._slots)}",
                flush=True,
            )

    def _record_tick_timing(self, elapsed: float) -> None:
        """Debug: once a second, ticks and reads that overran CHUNK_SECONDS.
        Slow processing = too much work per tick; slow reads = the SDR/USB
        isn't delivering in real time."""
        self._tick_n += 1
        if elapsed > CHUNK_SECONDS:
            self._tick_over_budget += 1
        self._tick_max_s = max(self._tick_max_s, elapsed)
        now = time.monotonic()
        if elapsed > 0.15 and self._stall_sampler is not None:
            self._stall_sampler.report(now - elapsed, elapsed)
        if now - self._tick_report_at < 1.0:
            return
        print(
            f"[scanner-timing {time.strftime('%H:%M:%S')}] ticks={self._tick_n} "
            f"over_budget={self._tick_over_budget} max_tick={self._tick_max_s * 1000:.1f}ms "
            f"budget={CHUNK_SECONDS * 1000:.0f}ms active_slots={len(self._slots)} | "
            f"read_over_budget={self._read_over_budget}/{self._read_n} max_read={self._read_max_s * 1000:.1f}ms",
            flush=True,
        )
        self._tick_n = self._tick_over_budget = 0
        self._tick_max_s = 0.0
        self._read_n = self._read_over_budget = 0
        self._read_max_s = 0.0
        self._tick_report_at = now

    def _correction_db(self, offset_hz: float) -> float:
        """0 dB until there is a correction curve (edge_compensation.py), and
        always 0 dB for outer-skirt channels past USABLE_FRACTION/2 so roll-off
        noise is never boosted during trigger, active-slot hold, or metadata."""
        if self._edge_compensation is None:
            return 0.0
        if abs(offset_hz) > self.sample_rate_hz * USABLE_FRACTION / 2.0:
            return 0.0
        return self._edge_compensation.correction_db(offset_hz)

    def _apply_edge_compensation(self, powers: dict[int, float], center_hz: float) -> dict[int, float]:
        """Edge-corrected powers for triggering/the level meter only - logs and
        metadata stay raw, or the correction would feed back into its own data."""
        if self._edge_compensation is None or not self._edge_compensation.has_data:
            return powers
        return {f: v + self._correction_db(f - center_hz) for f, v in powers.items()}

    # -- per-channel and per-band overrides ------------------------------
    # Precedence: Memory List channel override -> Band override -> Global setting.
    def _effective_trigger_dbfs(self, window: ScanWindow | None, freq_hz: int | None = None) -> float:
        ch = getattr(self, "_channel_map", {}).get(freq_hz) if freq_hz is not None else None
        if ch is not None and ch.trigger_level_dbfs is not None:
            return ch.trigger_level_dbfs
        band = _live_band(self.config, window)
        if band is not None and band.trigger_level_dbfs is not None:
            return band.trigger_level_dbfs
        return self.config.trigger_level_dbfs

    def _effective_tuning_time_ms(self, window: ScanWindow | None) -> int:
        band = _live_band(self.config, window)
        if band is not None and band.tuning_time_ms is not None:
            return band.tuning_time_ms
        return self.config.timing.tuning_time_ms

    def _effective_linger_time_ms(self, window: ScanWindow | None, freq_hz: int | None = None) -> int:
        ch = getattr(self, "_channel_map", {}).get(freq_hz) if freq_hz is not None else None
        if ch is not None and ch.linger_time_ms is not None:
            return ch.linger_time_ms
        band = _live_band(self.config, window)
        if band is not None and band.linger_time_ms is not None:
            return band.linger_time_ms
        return self.config.timing.linger_time_ms

    def _effective_gain(self, window: ScanWindow | None) -> tuple[str, float]:
        band = _live_band(self.config, window)
        dev = self.config.device
        mode = band.gain_mode if band is not None and band.gain_mode is not None else dev.gain_mode
        db = band.gain_db if band is not None and band.gain_db is not None else dev.gain_db
        return mode, db

    def _effective_squelch_dbfs(self, window: ScanWindow | None, freq_hz: int | None = None) -> float | None:
        """None when squelch is off, else effective trigger + offset (offset
        clamped <= 0, so it can never mute during SIGNAL_DETECTED - gotcha 6).
        Mutes live audio and writes silence; never affects LINGER/closing."""
        ch = getattr(self, "_channel_map", {}).get(freq_hz) if freq_hz is not None else None
        band = _live_band(self.config, window)
        if ch is not None and ch.squelch_enabled is not None:
            enabled = ch.squelch_enabled
        elif band is not None and band.squelch_enabled is not None:
            enabled = band.squelch_enabled
        else:
            enabled = self.config.squelch_enabled
        if not enabled:
            return None
        if ch is not None and ch.squelch_offset_db is not None:
            offset = ch.squelch_offset_db
        elif band is not None and band.squelch_offset_db is not None:
            offset = band.squelch_offset_db
        else:
            offset = self.config.squelch_offset_db
        trigger = self._effective_trigger_dbfs(window) if freq_hz is None else self._effective_trigger_dbfs(window, freq_hz)
        return trigger + min(0.0, offset)

    def _effective_noise_reduction(self, window: ScanWindow | None, freq_hz: int | None = None) -> tuple[bool, float]:
        ch = getattr(self, "_channel_map", {}).get(freq_hz) if freq_hz is not None else None
        band = _live_band(self.config, window)
        nr = self.config.noise_reduction
        if ch is not None and ch.noise_reduction_enabled is not None:
            enabled = ch.noise_reduction_enabled
        elif band is not None and band.noise_reduction_enabled is not None:
            enabled = band.noise_reduction_enabled
        else:
            enabled = nr.enabled
        if ch is not None and ch.noise_reduction_strength is not None:
            strength = ch.noise_reduction_strength
        elif band is not None and band.noise_reduction_strength is not None:
            strength = band.noise_reduction_strength
        else:
            strength = nr.strength
        return enabled, strength

    def _maybe_log_floor(self, iq: np.ndarray, sample_rate: float, window: ScanWindow) -> None:
        """Background-noise snapshot of the window for CalibrationLogger,
        at most every _FLOOR_LOG_INTERVAL_S."""
        now = time.monotonic()
        if now - self._last_floor_log.get(window.center_hz, 0.0) < _FLOOR_LOG_INTERVAL_S:
            return
        self._last_floor_log[window.center_hz] = now
        usable_half = sample_rate * USABLE_FRACTION / 2.0
        usable_freqs = [f for f in window.freqs if abs(f - window.center_hz) <= usable_half]
        if not usable_freqs:
            return
        powers = channel_powers_dbfs(iq, sample_rate, window.center_hz, usable_freqs, self._channel_bw_map)
        self._calibration_log.log_floor(
            window.center_hz, sample_rate, self._calibration_key(self._applied_gain_mode), self._applied_gain_db, powers,
        )

    # -- slot management -----------------------------------------------
    def _service_active_slots(self, iq, spectrum, sample_rate: float, window: ScanWindow) -> float | None:
        """Advances every open slot by one IQ block. Returns the primary
        slot's level (for the level meter), or None if nothing is active."""
        if not self._slots:
            return None
        active_freqs = list(self._slots.keys())
        raw_powers = channel_powers_from_spectrum(spectrum, window.center_hz, active_freqs, self._channel_bw_map)
        primary_level = None

        # Non-primary slots run in parallel on _slot_pool (gotcha 12) - each
        # owns its DSP state and only reads the shared iq. The primary slot,
        # the only one heard live, runs first on this thread, so recording-
        # only slots never compete with it (gotcha 28).
        tasks = []
        for freq_hz, slot in list(self._slots.items()):
            # Edge-corrected, so a slot near the window edge doesn't linger out early.
            level = raw_powers.get(freq_hz, -120.0) + self._correction_db(slot.offset_hz)
            slot.level_history.append(level)
            slot_trigger = self._effective_trigger_dbfs(window, freq_hz)
            slot_squelch = self._effective_squelch_dbfs(window, freq_hz)
            # AM is divided by its carrier; below the trigger there is no carrier, only noise, which must stay quiet.
            slot.demod.carrier_floor = 10.0 ** ((slot_trigger - 6.0) / 20.0)
            # Squelch only mutes audio; LINGER below depends on the trigger alone.
            squelched = slot.squelched(level, slot_squelch)
            if freq_hz == self._primary_freq:
                primary_level = level
                self._process_one_slot(slot, iq, squelched)
                tasks.append((freq_hz, slot, level, None))
            else:
                future = self._slot_pool.submit(self._process_one_slot, slot, iq, squelched)
                tasks.append((freq_hz, slot, level, future))

        for freq_hz, slot, level, future in tasks:
            if future is not None:
                future.result()  # re-raises the slot's own exception
            slot_trigger = self._effective_trigger_dbfs(window, freq_hz)
            slot_linger = self._effective_linger_time_ms(window, freq_hz)
            if level >= slot_trigger:
                slot.linger_deadline = None
            elif slot.linger_deadline is None:
                slot.linger_deadline = time.monotonic() + slot_linger / 1000.0
            elif time.monotonic() >= slot.linger_deadline:
                self._close_slot(freq_hz)
        self._detect_reflections(tasks)
        return primary_level

    def _detect_reflections(self, tasks: list[tuple[int, "_Slot", float, object]]) -> None:
        """Closes and discards a slot whose level has tracked a much stronger
        active slot too closely, for too long, to be coincidence (thresholds:
        _REFLECTION_*). Runs every tick, so it is kept cheap by construction."""
        slots = [slot for _freq, slot, _level, _future in tasks]
        if len(slots) < 2 or len(slots) > _REFLECTION_MAX_SLOTS_CHECKED:
            return
        # Per-slot stats computed once, not once per pair.
        # TETRA carriers are CRC-verified digital downlinks; two real carriers on the same
        # mast can fade together and must not discard each other as reflections.
        prepared: dict[int, tuple[np.ndarray, float, float]] = {}
        for slot in slots:
            if slot.modulation == Modulation.TETRA:
                continue
            if len(slot.level_history) < _REFLECTION_MIN_OVERLAP_TICKS:
                continue
            arr = np.array(slot.level_history)
            std = float(np.std(arr))
            if std < 1e-6:
                continue  # near-constant level (e.g. a steady carrier) - correlation is meaningless here
            prepared[slot.freq_hz] = (arr, float(np.mean(arr)), std)

        to_close: list[tuple[int, int]] = []
        ready = [s for s in slots if s.freq_hz in prepared]
        for i, a in enumerate(ready):
            arr_a, mean_a, std_a = prepared[a.freq_hz]
            for b in ready[i + 1:]:
                arr_b, mean_b, std_b = prepared[b.freq_hz]
                n = min(len(arr_a), len(arr_b))
                la, lb = arr_a[-n:], arr_b[-n:]
                corr = np.corrcoef(la, lb)[0, 1]
                if not np.isfinite(corr) or corr < _REFLECTION_CORR_THRESHOLD:
                    continue
                gap = mean_a - mean_b
                if abs(gap) < _REFLECTION_MIN_GAP_DB:
                    continue
                weaker, stronger = (b, a) if gap > 0 else (a, b)
                to_close.append((weaker.freq_hz, stronger.freq_hz))
        for weak_freq, strong_freq in to_close:
            if weak_freq in self._slots:
                self.signals.log.emit(
                    tr("{weak} MHz looks like a reflection of {strong} MHz - discarding.").format(
                        weak=fmt_channel(weak_freq), strong=fmt_channel(strong_freq),
                    )
                )
                self._close_slot(weak_freq, reason="reflection")

    def _process_one_slot(self, slot: _Slot, iq: np.ndarray, squelched: bool) -> None:
        """Demodulates one slot from the shared, read-only ``iq`` (may run on
        the slot pool)."""
        if slot.dsd is not None:
            # The decoder decides what is voice. Squelch (RF level) would mute decoded speech in the gaps of a TDMA
            # carrier (30 ms on / 30 ms off with one slot in use) and leave single syllables.
            squelched = False
            slot.dsd.feed(slot.demod.discriminate(iq, slot.offset_hz, digital_voice.DISCRIMINATOR_RATE))
            audio = slot.dsd.read(round(iq.size * AUDIO_RATE / slot.demod.sample_rate))
            call = (slot.dsd.talkgroup, slot.dsd.source)
            if call[0] and call != slot.announced_call:
                slot.announced_call = call
                self.signals.log.emit(tr("{mod} {freq} MHz: to {tg} from {src}").format(
                    mod=slot.modulation.value, freq=fmt_channel(slot.freq_hz), tg=call[0], src=call[1]))
        elif getattr(slot, "tetra", None) is not None:
            squelched = False
            slot.tetra.feed(slot.demod.channelize_iq(iq, slot.offset_hz, tetra_addon.TETRA_IQ_RATE))
            audio = slot.tetra.read(round(iq.size * AUDIO_RATE / slot.demod.sample_rate))
            events = slot.tetra.drain_events()
            if events and self.addons is not None:
                self.addons.publish_decoded("tetra", slot.freq_hz, events)
            call = (slot.tetra.talkgroup, slot.tetra.source)
            if call[0] and call != slot.announced_call:
                slot.announced_call = call
                self.signals.log.emit(tr("{mod} {freq} MHz: to {tg} from {src}").format(
                    mod=slot.modulation.value, freq=fmt_channel(slot.freq_hz), tg=call[0], src=call[1] or "?"))
        else:
            mod = Modulation.NFM if slot.modulation in (*digital_voice.DIGITAL_MODULATIONS, Modulation.TETRA) else slot.modulation
            audio = slot.demod.demod(iq, mod, slot.offset_hz)
        if slot.data_decoder is not None:
            self._decode_data(slot, audio)
            if self._is_silent_data(slot):
                return      # decoded, not played and not recorded: nobody wants to hear (or keep) the data buzz
        self._play_and_record_slot(slot, audio, squelched=squelched)

    def _is_silent_data(self, slot: _Slot) -> bool:
        return slot.data_decoder is not None and not (self.addons is not None and self.addons.listen_to_data)

    def _decode_data(self, slot: _Slot, audio: np.ndarray) -> None:
        try:
            if hasattr(slot.data_decoder, "note_level") and slot.level_history:
                slot.data_decoder.note_level(slot.level_history[-1])
            events = slot.data_decoder.feed(audio)
        except Exception:  # noqa: BLE001 - a decoder bug must never stop the scanner
            traceback.print_exc()
            if hasattr(slot.data_decoder, "close"):
                slot.data_decoder.close()
            slot.data_decoder = None
            return
        if events and self.addons is not None:
            self.addons.publish_decoded(slot.data_addon, slot.freq_hz, events)

    def _has_multiple_windows(self) -> bool:
        with self._lock:
            n = len(self._default_lane.windows) + sum(len(l.windows) for l in self._priority_lanes)
        return n > 1

    def _tetra_visit_done(self) -> bool:
        """True when all open slots are signalling-only TETRA beacons and the
        multi-window visit budget has elapsed (so scanning moves on)."""
        if self._hold or not self._slots or not self._has_multiple_windows():
            return False
        for slot in self._slots.values():
            tetra = getattr(slot, "tetra", None)
            if tetra is None or tetra.has_active_voice():
                return False
        oldest = min(s.opened_at for s in self._slots.values())
        return (time.monotonic() - oldest) >= _TETRA_SCAN_VISIT_S

    def _slot_records_audio(self, slot: _Slot) -> bool:
        if self._is_silent_data(slot):
            return False
        tetra = getattr(slot, "tetra", None)
        if tetra is not None and not tetra.has_codec:
            return False
        return True

    def _has_tetra_codec(self) -> bool:
        paths = getattr(self.config, "addons", None)
        codec = str((paths.paths if paths is not None else {}).get("tetra_codec", "")).strip()
        return bool(codec and Path(codec).expanduser().is_file())

    def _cand_records_audio(self, freq_hz: int | None) -> bool:
        if freq_hz is None:
            return True
        if self._channel_mod_map.get(freq_hz) == Modulation.TETRA and not self._has_tetra_codec():
            return False
        return True

    def _at_recording_capacity(self, cand_freq: int | None = None) -> bool:
        """True when one more slot would exceed max_concurrent_recordings
        (0 = unlimited, gotcha 24). Only while auto-recording is on -
        otherwise it would limit live listening too. Purely signalling slots
        (ACARS/APRS, TETRA without a speech codec) do not consume recording slots."""
        if cand_freq is not None and self._channel_mod_map.get(cand_freq) == Modulation.TETRA:
            tetra_open = sum(1 for s in self._slots.values() if getattr(s, "tetra", None) is not None)
            if tetra_open >= _MAX_TETRA_SLOTS:
                return True
            if not self._has_tetra_codec():
                return False
        limit = self.config.recording.max_concurrent_recordings
        if not self.config.recording.enabled or limit <= 0:
            return False
        rec_slots = sum(1 for s in self._slots.values() if self._slot_records_audio(s))
        return rec_slots >= limit

    def _open_slot(self, freq_hz: int, window: ScanWindow, level_dbfs: float) -> None:
        if self._shared is not None and not self._shared.claim(freq_hz, self):
            return  # another dongle opened it between our check and now
        dev = self.config.device
        demod = Demodulator(self.sample_rate_hz, AUDIO_RATE)
        noise_reducer = nr_addon.make_noise_reducer(AUDIO_RATE)
        recorder = Recorder(self.config.recording, AUDIO_RATE)
        name = self._channel_name_map.get(freq_hz) or self._channel_name_by_khz.get(round(freq_hz / 1000), "")
        modulation = self._channel_mod_map.get(freq_hz, Modulation.AM)
        claim = self.addons.claim(freq_hz, self._share[0], extra_enabled=self._scheduled_decoders) if self.addons is not None else None
        if claim is not None:
            modulation = claim.modulation      # the decoder needs this demodulation whatever the band says
        offset_hz = float(freq_hz - window.center_hz)
        slot = _Slot(freq_hz, name, modulation, offset_hz, demod, noise_reducer, recorder)
        if claim is not None and claim.addon_id != "tetra":
            try:
                slot.data_decoder, slot.data_addon = claim.make(), claim.addon_id
            except OSError as exc:      # its program cannot be started: the channel is played like any other
                self.signals.log.emit(tr("{name} could not start: {error}").format(name=claim.addon_id.upper(), error=exc))
        slot.window = window  # remembered for _register_recency_boost on close
        if modulation in digital_voice.DIGITAL_MODULATIONS:
            try:
                slot.dsd = digital_voice.DsdDecoder(modulation, AUDIO_RATE)
            except (RuntimeError, OSError) as exc:
                if not self._dsd_warned:  # once per scan, not once per transmission
                    self._dsd_warned = True
                    self.signals.log.emit(tr("Digital voice is not available ({error}) - playing {mod} channels as NFM").format(
                        error=exc, mod=modulation.value))
        elif modulation == Modulation.TETRA:
            paths = getattr(self.config, "addons", None)
            paths_map = paths.paths if paths is not None else {}
            try:
                slot.tetra = tetra_addon.TetraSlotDecoder(
                    freq_hz, AUDIO_RATE,
                    custom_path=str(paths_map.get("tetra", "")),
                    codec_path=str(paths_map.get("tetra_codec", "")),
                )
                if claim is None and self.addons is not None:
                    self.addons.note_slot("tetra")
            except (RuntimeError, OSError) as exc:
                if not self._tetra_warned:
                    self._tetra_warned = True
                    self.signals.log.emit(tr("TETRA decoder is not available ({error}) - playing TETRA channels as NFM").format(error=exc))
        self._slots[freq_hz] = slot

        # Higher weight wins the live speaker; a tie keeps whichever slot
        # already had it ("first heard" - only a strictly higher weight
        # actually takes over).
        weight = self._channel_weight_map.get(freq_hz, 0.0)
        if self._is_silent_data(slot) or (slot.tetra is not None and not slot.tetra.has_codec):
            weight = -1.0                      # a silent data/signalling channel never takes the speaker from a voice channel
        if self._primary_freq is None or weight > self._primary_weight:
            self._primary_freq = freq_hz
            self._primary_weight = weight

        timing = self.config.timing
        nr_enabled, nr_strength = self._effective_noise_reduction(window, freq_hz)
        # WAV metadata (wav_metadata.py): the settings and RF conditions this
        # was captured with, per the window's effective settings. Written on close.
        slot.meta = {
            "app": "FalconSDR",
            "freq_hz": freq_hz,
            "name": name,
            "modulation": modulation.value,
            "channel_weight": weight,
            "window_center_hz": window.center_hz,
            "offset_from_center_hz": offset_hz,
            "sample_rate_hz": self.sample_rate_hz,
            "channel_bw_hz": self._channel_bw_map.get(freq_hz),
            "trigger_level_dbfs": self._effective_trigger_dbfs(window, freq_hz),
            "measured_dbfs_at_trigger": level_dbfs,
            "edge_correction_db": self._correction_db(offset_hz),
            "gain_mode": self._applied_gain_mode,
            "gain_db": self._applied_gain_db,
            "antenna": self._applied_antenna,
            "device_driver": self.driver,
            "scanning_dwell_ms": timing.scanning_dwell_ms,
            "tuning_time_ms": self._effective_tuning_time_ms(window),
            "linger_time_ms": self._effective_linger_time_ms(window, freq_hz),
            "noise_reduction_enabled": nr_enabled,
            "noise_reduction_strength": nr_strength,
            "noise_reduction_engine": slot.noise_reducer.engine_name if nr_enabled else "off",
            "opened_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        }

        if self.config.recording.enabled and self._slot_records_audio(slot):
            if self._disk_low():
                slot.recording_failed = True
                self._log_disk_trouble(tr("Less than 1 GB free on the recordings disk - not recording"))
            else:
                try:
                    recorder.start_session()
                    recorder.begin_transmission(freq_hz)
                except OSError as exc:
                    self._recording_failed(slot, exc)
        self._emit_recording_changed()
        self._emit_freqs()

    def _close_slot(self, freq_hz: int, reason: str = "linger") -> None:
        slot = self._slots.pop(freq_hz, None)
        if slot is None:
            return
        if self._shared is not None:
            self._shared.release(freq_hz, self)
        if slot.dsd is not None:
            slot.dsd.close()
            slot.meta.update(talkgroup=slot.dsd.talkgroup, source=slot.dsd.source, encrypted=slot.dsd.encrypted)
            if slot.dsd.encrypted:
                self.signals.log.emit(tr("{freq} MHz: encrypted - not decoded").format(freq=fmt_channel(freq_hz)))
        if hasattr(slot.data_decoder, "close"):
            slot.data_decoder.close()      # returns at once: the last line or picture is published by its own thread
        tetra = getattr(slot, "tetra", None)
        if tetra is not None:
            tetra.close()
            rem = tetra.drain_events()
            if rem and self.addons is not None:
                self.addons.publish_decoded("tetra", freq_hz, rem)
            slot.meta.update(
                talkgroup=tetra.talkgroup, source=tetra.source, encrypted=tetra.encrypted,
                mcc=tetra.mcc, mnc=tetra.mnc,
            )
            if tetra.encrypted:
                self.signals.log.emit(tr("{freq} MHz: encrypted - not decoded").format(freq=fmt_channel(freq_hz)))
        finished_path = None
        # Check whether this slot actually opened a file (not the current config flag:
        # toggling auto-recording off mid-transmission must still finalize the open WAV).
        if slot.recorder.is_writing:
            finished_path = slot.recorder.end_transmission()
            slot.recorder.stop_session()
            tetra_signalling_only = bool(tetra and (tetra.encrypted or tetra.events_seen > 0))
            if (finished_path is None and reason == "linger" and not slot.recording_failed
                    and not (slot.dsd and slot.dsd.encrypted) and not tetra_signalling_only
                    and not self._is_silent_data(slot)):
                # Recorder dropped it - say so, a silent loss looks like a bug.
                self.signals.log.emit(
                    (tr("{freq} MHz: no digital voice decoded - recording discarded") if (slot.dsd or tetra)
                     else tr("{freq} MHz: nothing above the squelch level - recording discarded")).format(freq=fmt_channel(freq_hz))
                )
            if finished_path is not None and reason == "reflection":
                # A reflection is never a real transmission. Renamed, not
                # deleted, so a false positive is recoverable; the suffix
                # keeps it out of the library.
                try:
                    Path(finished_path).rename(f"{finished_path}.rejected")
                except OSError:
                    pass
                finished_path = None
            elif finished_path is not None:
                self._write_metadata(slot, finished_path, reason)
        if finished_path is not None:
            self._finish_recording(Path(finished_path))
        if hasattr(slot.noise_reducer, "close"):
            slot.noise_reducer.close()
        if reason == "linger":
            # Only a natural end earns a boost - not a Skip, Stop or lost device.
            self._register_recency_boost(slot.window)
        if self._primary_freq == freq_hz:
            self._reassign_primary()
        self._emit_recording_changed()
        self._emit_freqs()

    @staticmethod
    def _write_metadata(slot: _Slot, path: Path, reason: str) -> None:
        """Optional - never lets it fail the recording. Must precede the mp3 transcode (gotcha 14)."""
        try:
            slot.meta["close_reason"] = reason
            slot.meta["closed_at_utc"] = dt.datetime.now(dt.timezone.utc).isoformat()
            slot.meta["duration_sec"] = round(time.monotonic() - slot.file_opened_at, 3)
            append_metadata_chunk(Path(path), slot.meta)
        except Exception:
            pass

    def _record(self, slot: _Slot, audio: np.ndarray, real: bool) -> None:
        """Automatic recording of one block; a full file (4 GB) is kept and the transmission goes on in a new one."""
        try:
            try:
                slot.recorder.write_audio(audio, real=real)
            except FileFull:
                self._continue_recording(slot)
                slot.recorder.write_audio(audio, real=real)
        except OSError as exc:
            self._recording_failed(slot, exc)

    def _continue_recording(self, slot: _Slot) -> None:
        full = slot.recorder.end_transmission()
        if full is not None:
            self._write_metadata(slot, full, "file_full")
            self._finish_recording(Path(full))
        if self._disk_low():
            raise OSError(tr("less than 1 GB free"))
        slot.recorder.begin_transmission(slot.freq_hz)
        slot.file_opened_at = time.monotonic()
        slot.meta["opened_at_utc"] = dt.datetime.now(dt.timezone.utc).isoformat()
        self.signals.log.emit(tr("{freq} MHz: the recording reached 4 GB - continuing in a new file.").format(freq=fmt_channel(slot.freq_hz)))

    def _finish_recording(self, path: Path) -> None:
        """Emits recording_finished for a closed file - after the mp3
        transcode, which runs on the slot pool, never on this thread (gotcha 14)."""
        if self.config.recording.output_format != "mp3":
            self.signals.recording_finished.emit(str(path))
            return

        def _transcode() -> None:
            try:
                self.signals.recording_finished.emit(str(transcode_to_mp3(path) or path))
            finally:
                self._transcoding.discard(path)

        self._transcoding.add(path)
        try:
            self._slot_pool.submit(_transcode)
        except RuntimeError:  # pool already shut down - engine has stopped, nothing left to stall
            _transcode()

    def _register_recency_boost(self, window: ScanWindow) -> None:
        """Starts (or refreshes) extra visits to this window after a
        transmission ends (RecencyBoostConfig). Reads the config live, so a
        settings change applies to the next transmission."""
        cfg = self.config.recency_boost
        if not cfg.enabled:
            return
        now = time.monotonic()
        self._recency_boosts[window.center_hz] = {
            "window": window,
            "expires_at": now + cfg.duration_s,
            "next_due": now + cfg.interval_s,
            "interval": cfg.interval_s,
        }

    def _reassign_primary(self) -> None:
        if not self._slots:
            self._primary_freq = None
            self._primary_weight = -1.0
            return
        def _slot_weight(f: int) -> float:
            return -1.0 if self._is_silent_data(self._slots[f]) else self._channel_weight_map.get(f, 0.0)
        freq_hz = max(self._slots, key=_slot_weight)
        self._primary_freq = freq_hz
        self._primary_weight = _slot_weight(freq_hz)

    def _emit_recording_changed(self) -> None:
        # An open slot is only a recording when a file is being written -
        # with auto-recording off it is just being listened to.
        path = self._active_recording_path()
        self.signals.recording_changed.emit(bool(path), path)

    def _active_recording_path(self) -> str:
        """Path for the REC indicator: the primary slot's, else any active one."""
        if self._primary_freq is not None and self._primary_freq in self._slots:
            return self._slots[self._primary_freq].recorder.current_path
        if self._slots:
            return next(iter(self._slots.values())).recorder.current_path
        return ""

    def _skip_all_slots(self, lockout: bool) -> None:
        for freq_hz in list(self._slots.keys()):
            self._close_slot(freq_hz, reason="blacklist_skip" if lockout else "skip")
            if lockout:
                self.signals.blacklisted.emit(freq_hz)

    def _play_and_record_slot(self, slot: _Slot, audio: np.ndarray, squelched: bool = False) -> None:
        # Squelched: mute live audio and record silence - a pause inside a
        # transmission stays a pause, not a jump cut. The Recorder drops it
        # if nothing real follows (gotcha 6).
        if squelched:
            slot.was_squelched = True
            if slot.freq_hz == self._primary_freq:
                # Manual recording gets what a listener hears: silence.
                self._feed_manual_recording(np.zeros(audio.shape[0], dtype=np.float32))
            if self.config.recording.enabled and not slot.recording_failed:
                # real=False: silence alone doesn't make a recording worth keeping.
                self._record(slot, np.zeros(audio.shape[0], dtype=np.float32), real=False)
            return
        if slot.was_squelched:
            # The noise reducer is stateful and was skipped during the gap -
            # reset it, or it splices the pre-gap frame onto new audio (an
            # audible click). The demodulator ran every tick and needs no reset.
            slot.noise_reducer.reset()
            slot.was_squelched = False
        # Vocoder output is already clean; a spectral gate only damages it.
        is_digital = slot.dsd is not None or getattr(slot, "tetra", None) is not None
        mono = audio if is_digital else self._apply_noise_reduction(slot, audio)
        if slot.freq_hz == self._primary_freq:
            self.signals.live_audio_ready.emit(mono)
        if slot.freq_hz == self._primary_freq:
            # Manual recording follows the primary slot regardless of mute.
            self._feed_manual_recording(mono, freq_hz=slot.freq_hz)
        if self.config.recording.enabled and not slot.recording_failed and slot.recorder.is_writing:
            # Digital: only decoded voice makes a recording worth keeping (not an encrypted call's silence).
            self._record(slot, mono, real=not is_digital or bool(mono.any()))

    def _apply_noise_reduction(self, slot: _Slot, audio):
        enabled, strength = self._effective_noise_reduction(slot.window, slot.freq_hz)
        if not enabled:
            return audio
        return slot.noise_reducer.process(audio, strength=strength)


def _live_band(config, window: ScanWindow | None):
    """The window's band as it is in the config *now*. window.band is the
    object from the last rebuild, and a config patch replaces the band
    objects - so an open transmission would keep the old overrides (trigger,
    squelch, linger...) until the scan moves to the next window."""
    band = window.band if window is not None else None
    if band is None or not band.id:
        return band
    return next((b for b in config.bands if b.id == band.id), band)


def _strongest(powers: dict[int, float]) -> tuple[int | None, float]:
    if not powers:
        return None, -120.0
    freq = max(powers, key=powers.get)
    return freq, powers[freq]
