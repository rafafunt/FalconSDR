"""Persistent configuration for FalconSDR.

Saved to ~/.config/FalconSDR/config.json.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import ClassVar

logger = logging.getLogger(__name__)

CONFIG_DIR = Path.home() / ".config" / "FalconSDR"
CONFIG_PATH = CONFIG_DIR / "config.json"
LAST_GOOD_PATH = CONFIG_DIR / "config.last-good.json"
CHANNELS_CSV = CONFIG_DIR / "channels.csv"
BLACKLIST_CSV = CONFIG_DIR / "blacklist.csv"
DEFAULT_RECORDINGS_DIR = str(Path.home() / "FalconSDR" / "recordings")


def _migrate_from_smartscanatc() -> None:
    """The app was called SmartScanATC until 2026-10: carry its settings
    over once (copy - the old folder stays as a backup), keeping the old
    default recordings folder so the library doesn't come up empty."""
    old = Path.home() / ".config" / "SmartScanATC"
    if CONFIG_DIR.exists() or not old.is_dir():
        return
    import shutil
    shutil.copytree(old, CONFIG_DIR)
    path = CONFIG_DIR / "config.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw.setdefault("recording", {}).setdefault("output_dir", str(Path.home() / "SmartScanATC" / "recordings"))
        atomic_write_text(path, json.dumps(raw, indent=2))
    except (OSError, ValueError):
        pass


def dumps_chunked(data: dict, **kwargs) -> str:
    """json.dumps of a big dict, one entry per call. A single json.dumps() runs
    in C with the GIL held for the whole dump: ~200 ms for 46k recordings, which
    stalled the scan loop and the audio (the gaps in live listening)."""
    return "{" + ",".join(json.dumps(k, **kwargs) + ":" + json.dumps(v, **kwargs) for k, v in list(data.items())) + "}"


def _atomic_write(path: Path, write_fn, private: bool = False) -> None:
    """Write-then-rename under a per-path lock with Windows rename retry, so a
    crash/power cut mid-write never leaves a truncated file behind."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # Unique per thread: two HTTP threads saving the same file at once must not
    # write into (or rename away) each other's temporary file. One at a time per
    # file as well: Windows refuses to replace a file another thread is replacing.
    temporary = path.with_name(f"{path.name}.{os.getpid()}-{threading.get_ident()}.tmp")
    with _write_lock(path):
        try:
            # newline="": csv already writes its own "\r\n" - no second translation on Windows.
            with temporary.open("w", encoding="utf-8", newline="") as f:
                write_fn(f)
            if private:
                temporary.chmod(0o600)  # no-op on Windows; keeps other local users out of the password
            for attempt in range(5):
                try:
                    temporary.replace(path)
                    break
                except PermissionError:
                    # Windows: a virus scanner or indexer can hold the file for a moment.
                    if sys.platform != "win32" or attempt == 4:
                        raise
                    time.sleep(0.05 * (attempt + 1))
        finally:
            temporary.unlink(missing_ok=True)


def atomic_write_json_map(path: Path, items, encode_value=None, ensure_ascii: bool = True, private: bool = False) -> None:
    """Stream-write a large JSON object atomically in small buffered chunks.
    Avoids allocating a 40+ MB joined string + 40+ MB UTF-8 bytes buffer in RAM
    (critical on Raspberry Pi) and yields briefly between chunks so the scan
    loop's live audio never stalls."""
    def _write(f) -> None:
        f.write("{")
        buf: list[str] = []
        first = True
        for i, (k, v) in enumerate(items, 1):
            val = encode_value(v) if encode_value is not None else v
            entry = json.dumps(k, ensure_ascii=ensure_ascii) + ":" + json.dumps(val, ensure_ascii=ensure_ascii)
            buf.append(entry if first else "," + entry)
            first = False
            if len(buf) >= 512:
                f.write("".join(buf))
                buf.clear()
            if not i % 2000:
                time.sleep(0.002)
        if buf:
            f.write("".join(buf))
        f.write("}")

    _atomic_write(path, _write, private=private)


_write_locks: dict[str, threading.Lock] = {}
_write_locks_guard = threading.Lock()


def _write_lock(path: Path) -> threading.Lock:
    with _write_locks_guard:
        return _write_locks.setdefault(str(path), threading.Lock())


def atomic_write_text(path: Path, text: str, private: bool = False) -> None:
    """Write-then-rename, so a crash/power cut mid-write never leaves a
    truncated file behind - a half-written config.json used to load as
    "corrupt" -> silent defaults, which the next save() then made permanent."""
    _atomic_write(path, lambda f: f.write(text), private=private)


def quarantine(path: Path) -> None:
    """Moves an unreadable file aside (``.bad``) so the next save() can't overwrite
    the only copy - a typo in config.json must not turn into silent defaults
    (no password!) and then into a permanent reset."""
    try:
        path.replace(path.with_name(path.name + ".bad"))
    except OSError:
        pass


_migrate_from_smartscanatc()


def _read_retrying(path: Path) -> str:
    """The file's text; a file another program holds for a moment (a virus scanner, a sync client) is tried again."""
    for attempt in range(5):
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise
        except OSError:
            if attempt == 4:
                raise
            time.sleep(0.2)
    raise AssertionError


def _default_candidate_languages() -> list[str]:
    """English (aviation's language) plus the user's own system language."""
    from .i18n import system_language_code
    own = system_language_code()
    return ["en"] + ([own] if own and own != "en" else [])


def _from_dict(cls, raw: dict):
    """Builds a config dataclass ignoring keys it doesn't know - a config.json
    written by a newer/older version (or pushed by a newer desktop client to
    a remote receiver) must never crash load() with an unexpected-keyword
    TypeError. Also covers stale keys of removed options ("mode",
    "insert_marker", "audio_format")."""
    known = {f.name: str(f.type) for f in fields(cls)}
    # A null where the setting cannot be empty means "not set": the default, not a crash later on.
    return cls(**{k: v for k, v in raw.items() if k in known and (v is not None or "None" in known[k])})


def _schedule_from_dict(raw: dict) -> "ScheduleConfig":
    sched = _from_dict(ScheduleConfig, raw)
    sched.entries = [_from_dict(ScheduleEntry, e) for e in sched.entries if isinstance(e, dict)]
    return sched


@dataclass
class DeviceConfig:
    driver: str = "auto"          # "auto", "rtlsdr", "simulated", or a SoapySDR driver key
    device_args: str = ""         # extra SoapySDR device args, e.g. "serial=00000001"
    sample_rate_hz: float = 2_400_000.0  # capture bandwidth; RTL-SDR handles ~2.4 MSPS
    # "manual" (gain_db), "auto" (hardware AGC) or "sw_auto" (agc.py) - the
    # default, since hardware AGC overdrives on strong stations (gotcha 27).
    gain_mode: str = "sw_auto"

    gain_db: float = 30.0
    # DC power on the antenna input for an LNA/active antenna.
    # Off by default; only while scanning - sdr_backend switches it off on close.
    bias_tee: bool = False
    # Antenna port name for multi-port SoapySDR receivers (e.g. SDRplay "Antenna A"/"Antenna B"/"Hi-Z").
    # Empty = leave the driver's default port.
    antenna: str = ""
    # RTL-SDR through librtlsdr (Windows, macOS, the packaged Linux build): once the scanner has
    # stayed on one frequency for a few reads, keep USB transfers queued (rtlsdr_read_async)
    # instead of one blocking read at a time - between two blocking reads the dongle drops
    # samples (see sdr_backend.RtlSdrBackend). SoapySDR streams like this on its own.
    async_read: bool = True
    # Antenna range (antenna_range.py): scan only inside [range_start_hz, range_stop_hz].
    # 0 = no limit on that side, so by default there is none. Per dongle - an extra
    # dongle's dict carries the same two keys.
    range_start_hz: int = 0
    range_stop_hz: int = 0
    # Experimental: more dongles scanning at the same time, each
    # {"driver", "device_args", "bias_tee", "range_start_hz", "range_stop_hz"} like the
    # fields above; the scan plan is split between all of them
    # (scanner_engine._partition_windows, or antenna_range.split_by_range with a range).
    extra_devices: list = field(default_factory=list)


@dataclass
class VfoRangeConfig:
    # Stable id - schedule entries refer to bands by it.
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    start_hz: int = 118_000_000
    stop_hz: int = 136_000_000
    step_hz: int = 25_000
    label: str = ""       # display name in the band list (preset name or user-entered)
    enabled: bool = True  # unchecked bands stay in the list but are skipped while scanning
    modulation: str = "AM"  # Modulation.value used to demod this band's channels
    ch833: bool = False   # a single frequency typed as an 8.33 kHz channel name ("126.805"): shown as typed (models.Channel)
    # Scan priority, as Channel.weight; 0 = plain round-robin.
    weight: float = 0.0
    # Per-band overrides of the global settings (None = use the global one) -
    # e.g. a noisy airband needs a different trigger than a quiet one.
    trigger_level_dbfs: float | None = None
    tuning_time_ms: int | None = None
    linger_time_ms: int | None = None
    gain_mode: str | None = None
    gain_db: float | None = None
    noise_reduction_enabled: bool | None = None
    noise_reduction_strength: float | None = None
    squelch_enabled: bool | None = None
    squelch_offset_db: float | None = None
    antenna: str | None = None

    @property
    def has_advanced_overrides(self) -> bool:
        """True when any override is set - the spectrum then draws the
        trigger line in an accent color."""
        return any((
            self.trigger_level_dbfs is not None, self.tuning_time_ms is not None,
            self.linger_time_ms is not None, self.gain_mode is not None,
            self.gain_db is not None, self.noise_reduction_enabled is not None,
            self.noise_reduction_strength is not None, self.squelch_enabled is not None,
            self.squelch_offset_db is not None, bool(self.antenna),
        ))


@dataclass
class TimingConfig:
    tuning_time_ms: int = 60
    scanning_dwell_ms: int = 45
    linger_time_ms: int = 5000


@dataclass
class RecordingConfig:
    # Off until the user opts in - nothing is written to disk before that.
    enabled: bool = False
    output_dir: str = DEFAULT_RECORDINGS_DIR
    # "wav" or "mp3" - a transcode after the WAV closes; without ffmpeg the
    # WAV is kept (gotcha 14).
    output_format: str = "wav"
    # Simultaneous auto-recordings, 0 = unlimited (gotcha 24). A capped
    # channel opens on a later tick once a slot frees up.
    max_concurrent_recordings: int = 3
    # Disk retention (see playback/index.py's Library.apply_retention) - 0 = off.
    retention_days: int = 0
    retention_max_gb: float = 0.0
    retention_keep_favorites: bool = True
    # Only ever auto-delete a recording some connected computer already
    # holds a verified copy of (see worker.py's mirroring).
    retention_require_mirrored: bool = False


@dataclass
class LocationConfig:
    """Receiver location, only for the FlightRadar24/ADSBExchange links on
    the Recordings page - approximate is enough. None = not set; no default
    on purpose."""
    home_lat: float | None = None
    home_lon: float | None = None


@dataclass
class RecencyBoostConfig:
    """After a transmission ends naturally its window is revisited more
    often for a while - replies (ATC back-and-forth) follow within seconds.
    Unlike a longer linger, the rest of the scan keeps running."""
    enabled: bool = True
    duration_s: float = 90.0   # after the transmission ends
    interval_s: float = 8.0    # one extra visit this often


@dataclass
class ScheduleEntry:
    """A time range ("HH:MM", end < start crosses midnight, equal = all day)
    on the given weekdays (0 = Monday) and what is scanned during it. A range
    crossing midnight belongs to the day it starts on."""
    start: str = "08:00"
    end: str = "16:00"
    days: list[int] = field(default_factory=lambda: list(range(7)))
    name: str = ""
    band_ids: list[str] = field(default_factory=list)
    memory_list: bool = False
    # Which receivers (index: 0 = the main one, then the extra dongles) the entry is for; empty = all of them, which then
    # split what it selects. A named receiver scans only its own entries (schedule.assignments).
    receivers: list[int] = field(default_factory=list)
    # "" = scan the bands / Memory List above; else the id of an external add-on (rtl_433, vdl2) to run in this range
    # on the receiver(s) above (empty = the one chosen for the add-on).
    addon: str = ""
    # Built-in decoders (acars, aprs, tetra, sstv, cw, rtty, psk) active during this scanning range; their configured
    # frequencies are scanned automatically without turning their global Add-ons switches on.
    decoders: list[str] = field(default_factory=list)
    # Allows pausing a single schedule entry without deleting it or unchecking all its days.
    enabled: bool = True


@dataclass
class ScheduleConfig:
    """When enabled, the entries active right now decide what is scanned
    instead of each band's and the Memory List's own switch (schedule.py).
    Overlapping entries scan everything any of them selects. ``outside``:
    "off" = nothing is scanned between entries, "normal" = the usual switches."""
    enabled: bool = False
    outside: str = "off"
    entries: list[ScheduleEntry] = field(default_factory=list)


@dataclass
class NoiseReductionConfig:
    enabled: bool = False
    strength: float = 0.6        # 0..1, blend between dry (0) and fully gated (1) spectrum


@dataclass
class TranscriptionConfig:
    enabled: bool = True         # automatic background transcription of new recordings (see worker.py)
    generic_model: str = "large-v3"  # transcribes every language, and detects which one it is
    # Optional: a model for English only (e.g. "jacktol/whisper-medium.en-fine-tuned-for-ATC-faster-whisper",
    # tuned for aviation). Empty = generic_model does English too: one download, one model in memory.
    english_atc_model: str = ""
    device: str = "auto"         # "auto" | "cuda" | "cpu"
    compute_type: str = "auto"   # "auto" -> int8_float16 on GPU, int8 on CPU
    # Languages an uncertain detection is limited to, so radio noise can't
    # pick an exotic one (transcription_engine._resolve_language).
    candidate_languages: list[str] = field(default_factory=lambda: _default_candidate_languages())
    # "" = detect the language of every recording (right for air traffic control, where
    # languages mix on one frequency). An ISO code ("pl") = always that language, no
    # detection: roughly 40 % less CPU time, and no random language picked out of noise.
    fixed_language: str = ""
    min_duration_sec: float = 0.6  # shorter recordings (e.g. just a squelch crackle) are skipped


@dataclass
class RemoteReceiverConfig:
    """Client mode: this computer doesn't scan itself, it works for a
    FalconSDR server elsewhere - transcribing locally and/or keeping a
    local copy of its recordings (see worker.py). Off = local mode."""
    enabled: bool = False
    url: str = ""  # e.g. "http://receiver.local:8765"
    token: str = ""


@dataclass
class LegalDisclaimerConfig:
    """UI languages each legal notice has been shown in (gotcha 20) -
    switching language shows them again."""
    launch_seen_languages: list[str] = field(default_factory=list)
    recording_seen_languages: list[str] = field(default_factory=list)


@dataclass
class UpdatesConfig:
    """Update check (updates.py, gotcha 61). None = not asked yet: the UI asks once, right after the launch notice."""
    check: bool | None = None


@dataclass
class AddonsConfig:
    """Add-ons (falconsdr/addons, AGENTS.md gotcha 58). Transcription and digital voice keep their own settings."""
    enabled: list = field(default_factory=list)   # ids of the add-ons that are switched on
    # Channels the built-in decoders listen on while scanning (a slot there decodes instead of playing/recording).
    acars_frequencies_hz: list = field(default_factory=lambda: [131_525_000, 131_725_000, 131_825_000])
    aprs_frequencies_hz: list = field(default_factory=lambda: [144_800_000])
    tetra_frequencies_hz: list = field(default_factory=list)
    # Amateur radio (addons/ham.py). Below 30 MHz these are the dial frequencies of an SSB receiver.
    sstv_frequencies_hz: list = field(default_factory=lambda: [14_230_000, 144_500_000, 145_800_000])
    cw_frequencies_hz: list = field(default_factory=lambda: [14_099_300])     # the IBP beacons on 14.100, heard at 700 Hz
    rtty_frequencies_hz: list = field(default_factory=lambda: [14_085_000])
    psk_frequencies_hz: list = field(default_factory=lambda: [14_070_000])
    vdl2_frequencies_hz: list = field(default_factory=lambda: [136_725_000, 136_775_000, 136_825_000, 136_875_000, 136_975_000])
    # Which receiver (index in the Controller's order: 0 = the main one, then the extra dongles) an add-on uses.
    # External programs hold that one receiver while the others keep scanning; a built-in decoder only decodes
    # what that receiver hears (no entry = any receiver).
    receivers: dict = field(default_factory=dict)
    # Settings of an add-on's program, id -> {name: value} (see addons/manager.py OPTION_DEFAULTS): the options are
    # turned into the program's flags there, so nobody has to know them.
    options: dict = field(default_factory=dict)
    listen_to_data: bool = False                  # hear (and record) the data channels like any other
    paths: dict = field(default_factory=dict)     # id -> explicit path of an external program ("" = find it)
    extra_args: dict = field(default_factory=dict)  # id -> extra command line of an external program
    keep_days: int = 7                            # how long decoded messages are kept on disk


@dataclass
class NotifyConfig:
    """Notifications with rules (notifier.py). Edited only through /api/notify - it holds secrets."""
    enabled: bool = False
    channels: list = field(default_factory=list)    # {id, type, name, enabled, settings}
    rules: list = field(default_factory=list)       # {id, name, enabled, source, channels, cooldown_s, ...}
    options: dict = field(default_factory=dict)     # quiet hours, links, daily summary time (notifier.clean_options)


# What reading a damaged config.json can raise: not JSON, a value of the wrong kind, no access to the file.
_UNUSABLE = (OSError, ValueError, TypeError, AttributeError, KeyError)


@dataclass
class AppConfig:
    problem: ClassVar[str] = ""      # "restored" / "lost": what load() had to do, for the log on the page
    device: DeviceConfig = field(default_factory=DeviceConfig)
    # Bands scanned together with the Memory List: presets, custom ranges and
    # single frequencies (start_hz == stop_hz).
    # A new installation has none: the Listen page asks what to scan.
    bands: list[VfoRangeConfig] = field(default_factory=list)
    timing: TimingConfig = field(default_factory=TimingConfig)
    recording: RecordingConfig = field(default_factory=RecordingConfig)
    recency_boost: RecencyBoostConfig = field(default_factory=RecencyBoostConfig)
    schedule: ScheduleConfig = field(default_factory=ScheduleConfig)
    noise_reduction: NoiseReductionConfig = field(default_factory=NoiseReductionConfig)
    transcription: TranscriptionConfig = field(default_factory=TranscriptionConfig)
    remote_receiver: RemoteReceiverConfig = field(default_factory=RemoteReceiverConfig)
    location: LocationConfig = field(default_factory=LocationConfig)
    addons: AddonsConfig = field(default_factory=AddonsConfig)
    notify: NotifyConfig = field(default_factory=NotifyConfig)
    trigger_level_dbfs: float = -30.0
    # Squelch: an offset (<= 0) from trigger_level_dbfs, never an absolute
    # level (gotcha 6). Acts only during LINGER, cutting the noise burst after
    # PTT release from live audio and the recording.
    squelch_enabled: bool = False
    squelch_offset_db: float = -6.0
    default_blacklist_margin_hz: int = 5000
    memory_channel_bandwidth_hz: int = 12_500  # per-channel power window used to watch Memory List channels
    # Master switch for the whole Memory List, above each channel's own flag.
    memory_list_enabled: bool = True
    # Memory List folders, kept so empty ones don't disappear.
    channel_folders: list[str] = field(default_factory=list)
    # Blacklist folders, kept so empty ones don't disappear.
    blacklist_folders: list[str] = field(default_factory=list)
    # "auto" (the browser's/OS's language), "en" or a code with a
    # falconsdr/locale/<code>.po file.
    language: str = "auto"
    legal_disclaimer: LegalDisclaimerConfig = field(default_factory=LegalDisclaimerConfig)
    updates: UpdatesConfig = field(default_factory=UpdatesConfig)
    # Offers the simulated device and enables diagnostics (gotcha 8/32).
    debug_mode: bool = False
    # Airband channels on the 25 kHz grid that nobody typed: "entered" = 126.800, "833" = 126.805 (what pilots say).
    airband_names: str = "entered"
    # Optional password for the web UI and workers (Settings → Access).
    # Empty = anyone who can reach the server can use it.
    access_token: str = ""
    # The settings, and with them the password, were lost: only this computer gets in until the password has been
    # set (or left empty) again in Settings -> Access.
    local_only: bool = False
    # Per-computer worker settings, keyed by worker name - see worker.py:
    # {"transcribe": bool, "mirror": bool, "mirror_dir": str}
    workers: dict = field(default_factory=dict)

    @staticmethod
    def load() -> "AppConfig":
        if not CONFIG_PATH.exists():
            cfg = AppConfig()
            cfg.save()
            return cfg
        try:
            raw, cfg = AppConfig._read(CONFIG_PATH)
        except _UNUSABLE as exc:
            return AppConfig._recover(exc)
        if not raw.get("bands") or any("id" not in b for b in raw["bands"]) or not LAST_GOOD_PATH.exists():
            cfg.save()  # persist the new band ids, or they'd change on every start
        return cfg

    @staticmethod
    def _read(path: Path) -> "tuple[dict, AppConfig]":
        raw = json.loads(_read_retrying(path))
        if not isinstance(raw, dict):
            raise ValueError("not a JSON object")
        return raw, AppConfig.from_raw(raw)

    @staticmethod
    def _recover(why: Exception) -> "AppConfig":
        """config.json is damaged or cannot be read: it is kept aside and the copy of the last good settings takes over.
        Without one the defaults do - and as those have no password, only this computer gets in (local_only)."""
        quarantine(CONFIG_PATH)
        try:
            cfg = AppConfig._read(LAST_GOOD_PATH)[1]
            cfg.problem = "restored"
        except _UNUSABLE:
            cfg = AppConfig(local_only=True)
            cfg.problem = "lost"
        logger.error("config.json could not be used (%s) - it is kept as config.json.bad; %s", why,
                     "the last good settings are back" if cfg.problem == "restored" else "starting with the defaults, reachable from this computer only")
        try:
            cfg.save()
        except OSError:
            pass
        return cfg

    @staticmethod
    def from_raw(raw: dict) -> "AppConfig":
        raw = {k: v for k, v in raw.items() if v is not None}
        if "bands" in raw:
            bands = [_from_dict(VfoRangeConfig, b) for b in raw["bands"]]
        else:
            # Migrate pre-band-list configs (single "vfo_range" + "extra_vfo_ranges").
            legacy_primary = raw.get("vfo_range")
            bands = [_from_dict(VfoRangeConfig, legacy_primary)] if legacy_primary else AppConfig().bands
            bands += [_from_dict(VfoRangeConfig, r) for r in raw.get("extra_vfo_ranges", [])]
        cfg = AppConfig(
            device=_from_dict(DeviceConfig, raw.get("device", {})),
            bands=bands,
            timing=_from_dict(TimingConfig, raw.get("timing", {})),
            recording=_from_dict(RecordingConfig, raw.get("recording", {})),
            recency_boost=_from_dict(RecencyBoostConfig, raw.get("recency_boost", {})),
            schedule=_schedule_from_dict(raw.get("schedule", {})),
            noise_reduction=_from_dict(NoiseReductionConfig, raw.get("noise_reduction", {})),
            transcription=_from_dict(TranscriptionConfig, raw.get("transcription", {})),
            remote_receiver=_from_dict(RemoteReceiverConfig, raw.get("remote_receiver", {})),
            location=_from_dict(LocationConfig, raw.get("location", {})),
            addons=_from_dict(AddonsConfig, raw.get("addons", {})),
            notify=_from_dict(NotifyConfig, raw.get("notify", {})),
            trigger_level_dbfs=raw.get("trigger_level_dbfs", -30.0),
            squelch_enabled=raw.get("squelch_enabled", False),
            squelch_offset_db=raw.get("squelch_offset_db", -6.0),
            default_blacklist_margin_hz=raw.get("default_blacklist_margin_hz", 5000),
            memory_channel_bandwidth_hz=raw.get("memory_channel_bandwidth_hz", 12_500),
            channel_folders=list(raw.get("channel_folders", [])),
            blacklist_folders=list(raw.get("blacklist_folders", [])),
            memory_list_enabled=raw.get("memory_list_enabled", True),
            language=raw.get("language", "auto"),
            legal_disclaimer=_from_dict(LegalDisclaimerConfig, raw.get("legal_disclaimer", {})),
            updates=_from_dict(UpdatesConfig, raw.get("updates", {})),
            debug_mode=raw.get("debug_mode", False),
            airband_names="833" if raw.get("airband_names") == "833" else "entered",
            access_token=raw.get("access_token", ""),
            local_only=bool(raw.get("local_only", False)) and not raw.get("access_token"),    # a password typed into the file decides it too
            workers=dict(raw.get("workers", {})),
        )
        cfg.recording.output_dir = cfg.recording.output_dir.strip() or DEFAULT_RECORDINGS_DIR
        return cfg

    def save(self) -> None:
        text = json.dumps(asdict(self), indent=2, ensure_ascii=False)
        atomic_write_text(CONFIG_PATH, text, private=True)
        try:
            atomic_write_text(LAST_GOOD_PATH, text, private=True)     # what load() falls back to
        except OSError:
            pass
