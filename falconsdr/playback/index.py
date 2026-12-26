"""The recording library as the web UI sees it: one in-memory index of every
closed recording under the output folder, with its quality analysis,
transcript, favorite flag and "a computer holds a copy" (mirrored) flag.

Also the server side of the worker protocol (see worker.py): handing out
transcription jobs with a lease, accepting results, importing a client's
existing library metadata - and disk retention.

Files the scanner is still writing are never listed (``open_paths``) - a
listed file may be downloaded, mirrored or deleted, which must never happen
mid-recording.
"""
from __future__ import annotations

import csv
import heapq
import io
import json
import logging
import math
import os
import threading
import time
from dataclasses import asdict, fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional

from falconsdr.config import AppConfig, atomic_write_text
from falconsdr.military_presets import get_all_presets
from falconsdr.models import airband_channel, snap_airband_hz
from falconsdr.playback import stats
from falconsdr.playback.audio_analysis import ANALYSIS_VERSION, analyze_wav, cleanup_temp_decodes, compute_waveform_peaks
from falconsdr.playback.config import APP_DATA_DIR, UTC_TZ
from falconsdr.playback.favorites_store import FavoritesStore
from falconsdr.playback.models import MANUAL_FREQ_KHZ, QualityMetrics, Recording, TranscriptionResult
from falconsdr.playback.notes_store import NotesStore
from falconsdr.playback.organizer import format_freq_tag, lookup_freq_name, organize, parse_filename
from falconsdr.playback.quality_cache import QualityCache
from falconsdr.playback.transcription_cache import TranscriptionCache

logger = logging.getLogger(__name__)

MIRRORED_FILE = APP_DATA_DIR / "mirrored.json"
_LEASE_S = 15 * 60
_RESCAN_INTERVAL_S = 120.0
_RETENTION_INTERVAL_S = 600.0
_SAVE_INTERVAL_S = 5.0
# The quality cache is derived data (re-measured from the recordings): rewriting 46k entries after every new file
# was ~17% of the receiver's CPU, so it is written at most this often (and at shutdown; after a crash the missing
# entries are simply measured again). Transcripts and
# favorites are the user's work and are written as soon as they change.
_DERIVED_SAVE_INTERVAL_S = 300.0
_SAVE_RETRY_S = 60.0        # after a failed write (a full disk)


def _from_fields(cls, raw: dict):
    known = {f.name for f in fields(cls)}
    return cls(**{k: v for k, v in raw.items() if k in known})


def transcript_dict(result: Optional[TranscriptionResult]) -> Optional[dict]:
    return asdict(result) if result else None


class Library:
    def __init__(
        self,
        config: AppConfig,
        open_paths: Callable[[], set[Path]],
        freq_names: Callable[[], dict[int, str]],
    ) -> None:
        self.config = config
        self.on_transcript = None     # (freq_hz, text, relative path, status) of every finished transcription: the Notifier
        self._open_paths = open_paths
        self._freq_names = freq_names
        self._lock = threading.RLock()
        self._recs: dict[str, Recording] = {}   # relpath (posix) -> Recording
        self._blobs: dict[str, str] = {}        # relpath -> lowercased search text
        self.quality = QualityCache()
        self.transcripts = TranscriptionCache()
        self.favorites = FavoritesStore()
        self.notes = NotesStore()
        self._mirrored: set[str] = self._load_mirrored()
        self._migrate_keys()
        self._requests: dict[str, Optional[str]] = {}   # relpath -> forced language (None = auto)
        self._leases: dict[str, tuple[str, float]] = {}  # relpath -> (worker, expires monotonic)
        self._failed: set[str] = set()   # errored this session - not re-queued automatically
        self._dirty = False
        self._quality_saved_at = time.monotonic()
        self._dir_mtimes: dict[Path, int] = {}  # folder -> st_mtime_ns at the last rescan
        self._scanned: tuple | None = None      # which folder that was: (path, device, inode)
        self._peaks: dict[str, list[float]] = {}
        # Generation counters for facets()/stats() caches - bumped on library mutations.
        # _stats_version ignores transcript updates (which don't affect non-language stats).
        self._version = 0
        self._stats_version = 0
        self._facets_cache: tuple[int, tuple, dict] | None = None
        self._stats_cache: dict[tuple, dict] = {}
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # -- lifecycle --------------------------------------------------------
    @property
    def root(self) -> Path:
        return Path(self.config.recording.output_dir)

    def start(self) -> None:
        cleanup_temp_decodes()
        try:
            organize(self.root)  # legacy loose files -> date folders (never touches open files: those are in date folders)
        except OSError:
            logger.exception("organize() failed")
        try:
            self.rescan()
        except Exception:  # noqa: BLE001 - the maintenance thread below retries
            logger.exception("first rescan failed")
        self._thread = threading.Thread(target=self._maintain, daemon=True, name="library")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.save(force=True)

    _retry_at = 0.0

    def save(self, force: bool = False) -> None:
        with self._lock:
            if not self._dirty or (not force and time.monotonic() < self._retry_at):
                return
            quality_due = force or time.monotonic() - self._quality_saved_at >= _DERIVED_SAVE_INTERVAL_S
            # Stays dirty until the quality cache has been written too.
            self._dirty = self.quality.changed and not quality_due
            mirrored = sorted(self._mirrored)
        # Outside the lock: serializing the caches takes a while, and add_file()
        # (called from the scan engine) waits for the lock.
        self.transcripts.save()   # each cache writes only if something changed
        if quality_due:
            self._quality_saved_at = time.monotonic()
            self.quality.save()
        self.favorites.save()
        self.notes.save()
        try:
            atomic_write_text(MIRRORED_FILE, json.dumps(mirrored))
            failed = False
        except OSError as exc:  # like the two caches' own save(): a full disk must not stop the library
            failed = True
            logger.warning("Failed to save the mirrored list: %s", exc)
        # What could not be written is tried again later - else a star set on a full disk is gone after a restart.
        if failed or self.transcripts.changed or self.favorites.changed or self.notes.changed:
            with self._lock:
                self._dirty = True
                self._retry_at = time.monotonic() + _SAVE_RETRY_S

    def _load_mirrored(self) -> set[str]:
        try:
            return set(json.loads(MIRRORED_FILE.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return set()

    def _maintain(self) -> None:
        last_rescan = last_retention = time.monotonic()
        while not self._stop.wait(_SAVE_INTERVAL_S):
            # One failing step (a bad cache entry, a full disk) must not end
            # the thread - retention is what frees the disk again.
            try:
                self.save()
                self._analyze_some(budget_s=2.0)
                now = time.monotonic()
                if now - last_rescan >= _RESCAN_INTERVAL_S:
                    last_rescan = now
                    self.rescan()
                if now - last_retention >= _RETENTION_INTERVAL_S:
                    last_retention = now
                    self.apply_retention()
            except Exception:  # noqa: BLE001
                logger.exception("library maintenance step failed")

    # -- indexing ---------------------------------------------------------
    def _rel(self, path: Path) -> str:
        return path.resolve().relative_to(self.root.resolve()).as_posix()

    def _key(self, path: Path, st: os.stat_result) -> str:
        """Cache key of a file: its path *below the library folder* + size + mtime. An absolute
        path would orphan every star and transcript the moment the folder moves or is remounted."""
        try:
            where = path.relative_to(self.root).as_posix()
        except ValueError:
            where = path.as_posix()
        return f"{where}|{st.st_size}|{int(st.st_mtime)}"

    def _migrate_keys(self) -> None:
        """One-time: keys written by older versions start with the absolute folder path."""
        roots = {str(self.root).rstrip("/\\"), str(self.root.resolve()).rstrip("/\\")}
        prefixes = tuple(dict.fromkeys(
            p + sep for r in roots if r for p in (r, r.replace("\\", "/")) for sep in ("/", "\\")
        ))
        def relative(key: str) -> str:
            for prefix in prefixes:
                if key.startswith(prefix):
                    return key[len(prefix):].replace("\\", "/")
            return key
        changed = False
        for cache in (self.quality, self.transcripts):
            for key in [k for k in cache._data if k.startswith(prefixes)]:
                cache._data[relative(key)] = cache._data.pop(key)
                cache.mark_changed()
                changed = True
        old_favorites = {k for k in self.favorites._keys if k.startswith(prefixes)}
        if old_favorites:
            self.favorites._keys = {relative(k) if k in old_favorites else k for k in self.favorites._keys}
            self.favorites._rebuild_index()
            self.favorites._changed = True
            changed = True
        old_notes = [k for k in self.notes._notes if k.startswith(prefixes)]
        if old_notes:
            for k in old_notes:
                self.notes._notes[relative(k)] = self.notes._notes.pop(k)
            self.notes._rebuild_index()
            self.notes._changed = True
            changed = True
        if changed:
            self._dirty = True
            self.favorites.save()
            self.notes.save()
            self.quality.save()      # one-time, and __init__ resets _dirty below: write now, not at some later change
            self.transcripts.save()

    def _make(self, path: Path) -> Optional[Recording]:
        parsed = parse_filename(path.name)
        if parsed is None:
            return None
        try:
            st = path.stat()
        except OSError:
            return None
        snapped_hz = snap_airband_hz(parsed.freq_hz)
        rec = Recording(
            path=path, dt_local=parsed.dt_local, dt_utc=parsed.dt_local.astimezone(UTC_TZ),
            freq_khz=round(snapped_hz / 1000), freq_hz=snapped_hz, size=st.st_size,
        )
        rec.key = self._key(path, st)
        rec.quality = self.quality.get(rec.key)
        rec.transcript = self.transcripts.get(rec.key)
        if rec.transcript is not None and rec.transcript.status == "error":
            # Errors (a model still downloading, a broken install) are only
            # held back for the session that hit them (_failed) - retry after a restart.
            rec.transcript = None
        rec.is_favorite = self.favorites.is_favorite(rec.key)
        rec.note = self.notes.get(rec.key)
        return rec

    def _folder_id(self) -> tuple | None:
        """The recordings folder as a place, not a name: a disk that is not mounted leaves an empty folder of the same name."""
        try:
            st = self.root.stat()
        except OSError:
            return None
        return str(self.root), st.st_dev, st.st_ino

    def rescan(self) -> None:
        root = self.root
        folder_id = self._folder_id()
        same_folder = folder_id is not None and folder_id == self._scanned
        self._scanned = folder_id
        if not root.is_dir():
            with self._lock:
                had = bool(self._recs)
                self._recs, self._blobs = {}, {}
                if had:
                    self._version += 1
                    self._stats_version += 1
            return
        open_now = {p.resolve() for p in self._open_paths()}
        open_names = {p.name for p in open_now}
        found: dict[str, Recording] = {}
        with self._lock:
            known = dict(self._recs)
        known_by_dir: dict[str, list[str]] = {}
        for rel in known:
            known_by_dir.setdefault(rel.rpartition("/")[0], []).append(rel)
        # Only folders whose listing changed (a file added, removed or renamed changes the folder's
        # mtime) are read file by file - usually just today's. A full pass over 46k files every
        # 2 minutes took ~3 s of CPU and starved the scan loop: a series of gaps in live audio.
        mtimes: dict[Path, int] = {}
        # At any depth, like the old glob("**/*.wav"): recordings a user filed under archive/2026-10/ stay listed.
        folders = [Path(dirpath) for dirpath, _dirs, _files in os.walk(root)]
        folders.sort()
        for folder in folders:
            try:
                mtime = folder.stat().st_mtime_ns
            except OSError:
                continue
            prefix = "" if folder == root else folder.relative_to(root).as_posix()
            if self._dir_mtimes.get(folder) == mtime:
                found.update((rel, known[rel]) for rel in known_by_dir.get(prefix, []))
                mtimes[folder] = mtime
                continue
            complete = True
            for path in sorted([*folder.glob("*.wav"), *folder.glob("*.mp3")]):
                if path.name in open_names and path.resolve() in open_now:
                    complete = False  # look again next time: it is listed once closed
                    continue
                rel = path.relative_to(root).as_posix()
                old = known.get(rel)
                try:
                    st = path.stat()
                except OSError:
                    continue
                if old is not None and old.key == self._key(path, st):
                    found[rel] = old
                    continue
                rec = self._make(path)
                if rec is not None:
                    found[rel] = rec
            if complete:
                mtimes[folder] = mtime
        with self._lock:
            for rel, rec in self._recs.items():  # a file that closed while we were scanning
                if rel not in known and rel not in found:
                    found[rel] = rec
            self._recs = found
            self._blobs = {rel: b for rel, b in self._blobs.items() if rel in found}
            # Forget the stars, notes and transcripts of files that disappeared since the last scan of this very folder
            # (deleted by hand, moved away). Never of files merely not seen: a disk that was unplugged for a while or
            # another recordings folder must not wipe them - nor a scan that lost most of the library (a share half-mounted).
            if same_folder and found and len(found) * 2 >= len(known):
                for rel, rec in known.items():
                    now = found.get(rel)
                    if now is not None and now.key == rec.key:
                        continue
                    self.quality.remove(rec.key)
                    self.transcripts.remove(rec.key)
                    if now is None:              # a star and a note follow the file name, also when its time changed
                        self.favorites.remove(rec.key)
                        self.notes.remove(rec.key)
                    self._dirty = True
            self._dirty = self._dirty or self.favorites.changed or self.notes.changed
            if found.keys() != known.keys() or any(found[k] is not known.get(k) for k in found):
                self._version += 1
                self._stats_version += 1
        self._dir_mtimes = mtimes

    def add_file(self, path: Path) -> None:
        """A recording just closed (engine) or arrived (upload)."""
        rec = self._make(Path(path))
        if rec is None:
            return
        with self._lock:
            rel = self._rel(rec.path)
            self._recs[rel] = rec
            self._blobs.pop(rel, None)
            self._version += 1
            self._stats_version += 1

    def _analyze_some(self, budget_s: float) -> None:
        deadline = time.monotonic() + budget_s
        with self._lock:
            # Never measured first, then results of an older scoring version (they keep showing until re-measured),
            # newest recordings first within each group.
            todo = [r for r in self._recs.values() if r.quality is None or r.quality.version < ANALYSIS_VERSION]
        todo = heapq.nsmallest(256, todo, key=lambda r: (r.quality is not None, -r.dt_utc.timestamp()))   # no full sort of tens of thousands
        analyzed = 0
        for rec in todo:
            if time.monotonic() > deadline or self._stop.is_set():
                break
            quality = analyze_wav(rec.path)
            with self._lock:
                rec.quality = quality
                self.quality.put(rec.key, quality)
                self._dirty = True
            analyzed += 1
        if analyzed:
            with self._lock:
                self._version += 1
                self._stats_version += 1

    # -- for notifications (notifier.py) ------------------------------------------
    def relative(self, path: Path) -> str:
        """A recording's library id; ValueError if it is not under the recordings folder."""
        return self._rel(path)

    def recording_info(self, path: str, measure: bool) -> dict:
        """duration/speech (measured now when `measure` and not yet done - a notification rule waits for it) and the
        transcript status/text if there is one. Called on the notifier's thread, never the engine's."""
        try:
            rel = self._rel(Path(path))
        except (ValueError, OSError):
            return {}
        with self._lock:
            rec = self._recs.get(rel)
        if rec is None:
            return {}
        q = rec.quality
        if measure and (q is None or q.version < ANALYSIS_VERSION):
            q = analyze_wav(rec.path)
            with self._lock:
                rec.quality = q
                self.quality.put(rec.key, q)
                self._dirty = True
                self._version += 1
                self._stats_version += 1
        out: dict = {}
        if q is not None and q.readable:
            out.update(duration=q.duration_sec, speech=q.speech_prob)
        t = rec.transcript
        if t is not None:
            out.update(transcript_status=t.status, transcript=t.text if t.status in ("ok", "low_confidence") else "")
        return out

    def recent_events(self, since: float) -> list[tuple[float, dict]]:
        """Recordings since a unix time as notification events (a rule's "try it on the last 24 hours")."""
        with self._lock:
            recs = [(rel, r) for rel, r in self._recs.items() if r.dt_utc.timestamp() >= since and r.freq_khz != MANUAL_FREQ_KHZ]
        out = []
        for rel, r in recs:
            e = {"freq_hz": r.freq_hz, "rel": rel}
            if r.quality is not None and r.quality.readable:
                e.update(duration=r.quality.duration_sec, speech=r.quality.speech_prob)
            if r.transcript is not None and r.transcript.status in ("ok", "low_confidence"):
                e["transcript"] = r.transcript.text
            out.append((r.dt_utc.timestamp(), e))
        return out

    # -- reading ----------------------------------------------------------
    def get(self, rel: str) -> Optional[Recording]:
        with self._lock:
            return self._recs.get(rel)

    def path_of(self, rel: str) -> Path:
        """Validated absolute path of a listed recording, else FileNotFoundError."""
        rec = self.get(rel)
        if rec is None or not rec.path.is_file():
            raise FileNotFoundError(rel)
        return rec.path

    def invalidate_search(self) -> None:
        with self._lock:
            self._blobs.clear()
            self._version += 1
            self._stats_version += 1

    def _blob(self, rel: str, rec: Recording, names: dict[int, str]) -> str:
        with self._lock:
            blob = self._blobs.get(rel)
        if blob is None:
            blob = " ".join((
                f"{rec.freq_hz / 1_000_000:.5f}" if rec.freq_hz % 100 else f"{rec.freq_hz / 1_000_000:.4f}",
                f"{rec.freq_khz / 1000:.3f}", airband_channel(rec.freq_hz, ch833=True), lookup_freq_name(names, rec.freq_hz),
                rec.dt_local.strftime("%Y-%m-%d %H:%M:%S"), rec.dt_utc.strftime("%Y-%m-%d %H:%M"),
                rec.path.name, rec.transcript_text, rec.note,
            )).lower()
            with self._lock:
                self._blobs[rel] = blob
        return blob

    def _select(self, sel: Iterable[str], q: str, since: Optional[float], until: Optional[float],
                min_quality: float) -> list[tuple[str, Recording]]:
        sel = [s for s in sel if s and s != "all"]
        bands = [tuple(int(x) for x in s[5:].split("-")) for s in sel if s.startswith("band:")]
        freqs_hz = {round(float(s[5:]) * 1000) for s in sel if s.startswith("freq:")}
        langs = {s[5:] for s in sel if s.startswith("lang:")}
        fav = "fav" in sel
        q = q.strip().lower()
        names = self._freq_names() if q else {}
        out = []
        # Filter a snapshot, not under the lock: with tens of thousands of files this takes
        # 100 ms+, and the scan thread waits for the lock in add_file() (a gap in the audio).
        with self._lock:
            snapshot = list(self._recs.items())
        for rel, rec in stats.with_breaks(snapshot):
            if sel:
                lang = rec.transcript.language if rec.transcript and rec.transcript.language else ""
                if not ((fav and rec.is_favorite) or rec.freq_hz in freqs_hz or lang in langs
                        or any(lo <= rec.freq_hz <= hi for lo, hi in bands)):
                    continue
            ts = rec.dt_utc.timestamp()
            if since is not None and ts < since:
                continue
            if until is not None and ts > until:
                continue
            if min_quality > 0 and (rec.quality is None or rec.quality.quality_score < min_quality):
                continue
            if q and q not in self._blob(rel, rec, names):
                continue
            out.append((rel, rec))
        return out

    def item(self, rel: str, rec: Recording, names: dict[int, str]) -> dict:
        qm = rec.quality
        with self._lock:
            leased = rel in self._leases or rel in self._requests
        return {
            "id": rel,
            "freq_khz": rec.freq_khz,
            "freq_hz": rec.freq_hz,
            "name": lookup_freq_name(names, rec.freq_hz),
            "manual": rec.freq_hz == 0,
            "time": rec.dt_utc.isoformat(),
            "size": rec.size,
            "duration": qm.duration_sec if qm else None,
            "quality": round(qm.quality_score, 1) if qm and qm.readable else None,
            "snr": round(qm.snr_db, 1) if qm and qm.readable else None,
            "speech": round(qm.speech_prob, 2) if qm and qm.readable else None,
            # Voice level in dBFS (the library's signal level is on the 16-bit scale): the player evens it out.
            "level": round(20.0 * math.log10(qm.signal_level / 32768.0), 1) if qm and qm.readable and qm.signal_level > 0 else None,
            "clipping": round(qm.clipping_ratio, 4) if qm and qm.readable else None,
            "transcript": transcript_dict(rec.transcript),
            "queued": leased,
            "favorite": rec.is_favorite,
            "note": rec.note,
            "mirrored": rel in self._mirrored,
        }

    @staticmethod
    def _sort_rows(rows: list[tuple[str, Recording]], sort: str) -> None:
        if sort == "quality":
            rows.sort(key=lambda r: (r[1].quality.quality_score if r[1].quality else -1), reverse=True)
        elif sort == "old":
            rows.sort(key=lambda r: r[1].dt_utc)
        elif sort == "long":
            rows.sort(key=lambda r: (r[1].quality.duration_sec if r[1].quality else 0), reverse=True)
        else:
            rows.sort(key=lambda r: r[1].dt_utc, reverse=True)

    def query(self, sel=(), q: str = "", since=None, until=None, min_quality: float = 0.0,
              sort: str = "new", offset: int = 0, limit: int = 100) -> dict:
        rows = self._select(sel, q, since, until, min_quality)
        self._sort_rows(rows, sort)
        names = self._freq_names()
        page = rows[offset:offset + limit]
        return {
            "total": len(rows),
            "total_bytes": sum(r.size for _, r in rows),
            "items": [self.item(rel, rec, names) for rel, rec in page],
        }

    @staticmethod
    def _csv_safe(val: str) -> str:
        """Guards text cells against spreadsheet formula execution when opened in Excel."""
        if val and val[0] in ("=", "+", "-", "@", "\t", "\r"):
            return "'" + val
        return val

    def export_csv(self, sel=(), q: str = "", since=None, until=None, min_quality: float = 0.0,
                   sort: str = "new", utc: bool = False) -> str:
        """Exports the filtered, sorted recording list as a UTF-8 CSV radio log."""
        rows = self._select(sel, q, since, until, min_quality)
        self._sort_rows(rows, sort)
        names = self._freq_names()
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["time", "frequency", "channel_name", "duration", "transcript", "note", "file_name"])
        for _rel, rec in rows:
            dt_val = rec.dt_utc if utc else rec.dt_local
            time_str = dt_val.strftime("%Y-%m-%d %H:%M:%S") + (" UTC" if utc else "")
            freq_str = "manual" if rec.freq_hz == 0 else (
                f"{rec.freq_hz / 1_000_000:.5f}" if rec.freq_hz % 100 else f"{rec.freq_hz / 1_000_000:.4f}"
            )
            dur_str = f"{rec.quality.duration_sec:.1f}" if rec.quality is not None else ""
            tr_text = rec.transcript.text if rec.transcript and rec.transcript.text else ""
            writer.writerow([
                time_str,
                freq_str,
                self._csv_safe(lookup_freq_name(names, rec.freq_hz)),
                dur_str,
                self._csv_safe(tr_text),
                self._csv_safe(rec.note),
                rec.path.name,
            ])
        return buf.getvalue()

    def ids(self, sel=(), q: str = "", since=None, until=None, min_quality: float = 0.0) -> list[str]:
        return [rel for rel, _ in self._select(sel, q, since, until, min_quality)]

    def facets(self) -> dict:
        """Sidebar groups: frequencies, band presets and languages, each with
        a count and average quality (same idea as the old Playback sidebar)."""
        presets = get_all_presets()
        preset_sig = tuple((p.id, p.start_hz, p.stop_hz, p.label) for p in presets)
        with self._lock:
            ver = self._version
            if self._facets_cache is not None and self._facets_cache[0] == ver and self._facets_cache[1] == preset_sig:
                return self._facets_cache[2]
            recs = list(self._recs.values())
        names = self._freq_names()

        def agg(group: list[Recording]) -> dict:
            q = [r.quality.quality_score for r in stats.with_breaks(group) if r.quality and r.quality.readable]
            return {
                "count": len(group),
                "quality": round(sum(q) / len(q), 1) if q else None,
                "last": max(r.dt_utc for r in stats.with_breaks(group)).isoformat(),
            }

        by_freq: dict[int, list[Recording]] = {}
        by_lang: dict[str, list[Recording]] = {}
        for r in stats.with_breaks(recs):
            by_freq.setdefault(r.freq_hz, []).append(r)
            lang = r.transcript.language if r.transcript and r.transcript.language else ""
            by_lang.setdefault(lang, []).append(r)
        bands = []
        for preset in presets:
            members = [r for f, group in by_freq.items() if preset.start_hz <= f <= preset.stop_hz for r in group]
            if members:
                bands.append({"key": f"band:{preset.start_hz}-{preset.stop_hz}", "label": preset.label,
                              "start_hz": preset.start_hz, **agg(members)})
        out = {
            "total": len(recs),
            "favorites": sum(1 for r in recs if r.is_favorite),
            "frequencies": [{"key": f"freq:{'0' if f == 0 else format_freq_tag(f)}", "freq_khz": round(f / 1000),
                             "freq_hz": f, "name": lookup_freq_name(names, f), **agg(g)}
                            for f, g in by_freq.items()],
            "bands": bands,
            "languages": [{"key": f"lang:{lang}", "language": lang, **agg(g)} for lang, g in by_lang.items()],
        }
        with self._lock:
            if self._version == ver:
                self._facets_cache = (ver, preset_sig, out)
        return out

    def stats(self, sel=(), utc: bool = False, days: int = 0, day: str = "", since: str = "", until: str = "") -> dict:
        sel_key = tuple(sel)
        needs_lang = any(s.startswith("lang:") for s in sel_key)
        with self._lock:
            ver = self._version if needs_lang else self._stats_version
            # The hour: "the last 7 days" move on also when nothing is recorded.
            cache_key = (needs_lang, ver, sel_key, bool(utc), days, day, since, until, int(time.time() // 3600))
            cached = self._stats_cache.get(cache_key)
            if cached is not None:
                return cached
            everything = list(self._recs.values())
        recs = [rec for _, rec in self._select(sel_key, "", None, None, 0.0)] if sel_key else everything
        oldest = min((r.dt_utc for r in everything), default=None)
        out = stats.overview(recs, days=days, day=day, since_day=since, until_day=until, utc=utc,
                             library_since=oldest.timestamp() if oldest else None)
        names = self._freq_names()
        by_freq = {f["freq_hz"]: f for f in out["frequencies"]}
        for hz, f in by_freq.items():
            f.update(key=f"freq:{'0' if hz == 0 else format_freq_tag(hz)}", freq_khz=round(hz / 1000), name=lookup_freq_name(names, hz))
        if any(s == "fav" or s.startswith("lang:") for s in sel_key):       # the first favourite is not the first time it was heard
            out["summary"]["new"] = 0
            for f in out["frequencies"]:
                f["new"] = False
        out["bands"] = sorted((
            {"key": f"band:{p.start_hz}-{p.stop_hz}", "label": p.label, "count": sum(f["count"] for f in inside), "duration": sum(f["duration"] for f in inside)}
            for p in get_all_presets() if (inside := [f for hz, f in by_freq.items() if p.start_hz <= hz <= p.stop_hz])), key=lambda b: -b["count"])
        with self._lock:
            cur_ver = self._version if needs_lang else self._stats_version
            if cur_ver == ver:
                if len(self._stats_cache) >= 32:
                    self._stats_cache = {
                        k: v for k, v in self._stats_cache.items()
                        if k[1] == (self._version if k[0] else self._stats_version)
                    }
                    if len(self._stats_cache) >= 32:
                        self._stats_cache.clear()
                self._stats_cache[cache_key] = out
        return out

    def export_stats_csv(self, sel=(), utc: bool = False, days: int = 0, day: str = "", since: str = "", until: str = "",
                         q: str = "", only_new: bool = False) -> str:
        """Exports statistics for the active scope, period, and table filters as UTF-8 CSV."""
        s = self.stats(sel=sel, utc=utc, days=days, day=day, since=since, until=until)
        summary = s["summary"]
        prev = summary.get("prev")
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["section", "key", "label", "count", "previous_count", "change_pct", "new", "duration_s", "quality", "last_heard"])

        def pct(cur: int, before) -> str:
            return str(round((cur / before - 1) * 100)) if before else ""

        if since and until and since > until:
            since, until = until, since
        period_key = day or (f"{since}..{until}" if (since or until) else (f"{days}d" if days else "all"))
        period_label = f"{summary['from']}..{summary['to']}" if summary["from"] or summary["to"] else ""
        writer.writerow([
            "summary", period_key, self._csv_safe(period_label), summary["count"],
            prev["count"] if prev is not None else "",
            pct(summary["count"], prev["count"]) if prev is not None else "",
            summary["new"], f"{summary['duration']:.1f}", f"{summary['quality']:.1f}", summary["to"] or "",
        ])

        needle = q.strip().lower()
        if not needle and not only_new:
            for b in s["bands"]:
                writer.writerow(["band", b["key"], self._csv_safe(b["label"]), b["count"], "", "", "", f"{b['duration']:.1f}", "", ""])

        for f in s["frequencies"]:
            if only_new and not f["new"]:
                continue
            freq_label = "manual" if f["freq_hz"] == 0 else (
                f"{f['freq_hz'] / 1_000_000:.5f}" if f["freq_hz"] % 100 else f"{f['freq_hz'] / 1_000_000:.4f}"
            )
            if needle and needle not in f"{freq_label} {f['name'] or ''}".lower():
                continue
            writer.writerow([
                "frequency", freq_label, self._csv_safe(f["name"] or ""), f["count"],
                f["prev"] if f["prev"] is not None else "",
                pct(f["count"], f["prev"]) if prev is not None else "",
                "1" if f["new"] else "0", f"{f['duration']:.1f}", f"{f['quality']:.1f}", f["last"],
            ])

        if not needle and not only_new:
            for slot_key, n, dur in s["timeline"]:
                writer.writerow(["timeline", slot_key, s["unit"], n, "", "", "", f"{dur:.1f}", "", ""])
        return buf.getvalue()

    def peaks(self, rel: str) -> list[float]:
        with self._lock:
            cached = self._peaks.get(rel)
        if cached is None:
            values = compute_waveform_peaks(self.path_of(rel), 600)
            cached = [round(float(v), 3) for v in values] if values is not None else []
            with self._lock:
                if len(self._peaks) > 300:
                    self._peaks.clear()
                self._peaks[rel] = cached
        return cached

    def storage(self) -> dict:
        import shutil
        with self._lock:
            items = list(self._recs.items())
            mirrored_set = set(self._mirrored)
        try:
            disk = shutil.disk_usage(self.root if self.root.exists() else self.root.parent)
            disk_info = {"total": disk.total, "free": disk.free}
        except OSError:
            disk_info = {"total": None, "free": None}
        oldest = min((r.dt_utc for _, r in items), default=None)
        return {
            "root": str(self.root),
            "count": len(items),
            "bytes": sum(r.size for _, r in items),
            "oldest": oldest.isoformat() if oldest else None,
            "mirrored": sum(1 for rel, _ in items if rel in mirrored_set),
            "favorites": sum(1 for _, r in items if r.is_favorite),
            **disk_info,
        }

    def _rel_safe(self, rec: Recording) -> str:
        try:
            return self._rel(rec.path)
        except ValueError:
            return ""

    # -- writing ----------------------------------------------------------
    def favorite_count(self, rels: Iterable[str]) -> tuple[int, int]:
        """(favorites, listed) among ``rels`` - the Recordings page needs it for a selection it has not loaded."""
        with self._lock:
            recs = [r for r in (self._recs.get(rel) for rel in rels) if r is not None]
        return sum(1 for r in recs if r.is_favorite), len(recs)

    def set_favorite(self, rels: Iterable[str], favorite: bool) -> None:
        with self._lock:
            for rel in rels:
                rec = self._recs.get(rel)
                if rec is not None:
                    rec.is_favorite = favorite
                    self.favorites.set_favorite(rec.key, favorite)
            self._dirty = True
            self._version += 1
            self._stats_version += 1
        self.favorites.save()  # once, and not while holding the lock the scan thread waits on

    def delete(self, rels: Iterable[str]) -> int:
        with self._lock:
            targets = [(rel, self._recs.get(rel)) for rel in rels]
        # Unlink files outside self._lock so bulk deletes don't stall ScannerEngine.add_file() (gotcha 50).
        removed: list[tuple[str, Recording]] = []
        for rel, rec in targets:
            if rec is None:
                continue
            try:
                rec.path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                logger.exception("Could not delete %s", rec.path)
                continue
            removed.append((rel, rec))
        deleted = 0
        with self._lock:
            for rel, rec in removed:
                if self._recs.get(rel) is not rec:
                    continue
                self._recs.pop(rel, None)
                self.quality.remove(rec.key)
                self.transcripts.remove(rec.key)
                self.favorites.remove(rec.key)
                self.notes.remove(rec.key)
                self._mirrored.discard(rel)
                self._blobs.pop(rel, None)
                self._peaks.pop(rel, None)
                self._requests.pop(rel, None)
                self._leases.pop(rel, None)
                deleted += 1
            if deleted:
                self._dirty = True
                self._version += 1
                self._stats_version += 1
        if deleted:
            self.favorites.save()
            self.notes.save()
        return deleted

    def set_note(self, rel: str, text: str) -> str:
        with self._lock:
            rec = self._recs.get(rel)
            if rec is None:
                raise FileNotFoundError(rel)
            clean = self.notes.set(rec.key, text)
            rec.note = clean
            self._blobs.pop(rel, None)
            self._dirty = True
        self.notes.save()
        return clean

    def set_transcript_text(self, rel: str, text: str) -> None:
        with self._lock:
            rec = self._recs.get(rel)
            if rec is None:
                raise FileNotFoundError(rel)
            old = rec.transcript
            rec.transcript = TranscriptionResult(
                text=text.strip(), language=old.language if old else "", language_probability=1.0,
                status="ok", engine="manual", transcribed_at=datetime.now(timezone.utc).isoformat(),
            )
            self.transcripts.put(rec.key, rec.transcript)
            self._blobs.pop(rel, None)
            self._dirty = True
            self._version += 1

    def request_transcription(self, rels: Iterable[str], language: Optional[str] = None) -> None:
        with self._lock:
            for rel in rels:
                if rel in self._recs:
                    self._requests[rel] = language or None
                    self._failed.discard(rel)

    def mark_mirrored(self, rels: Iterable[str]) -> None:
        with self._lock:
            for rel in rels:
                if rel in self._recs:
                    self._mirrored.add(rel)
            self._dirty = True

    # -- worker protocol ----------------------------------------------------
    def pending_count(self) -> int:
        """Recordings still waiting for a transcript (what an auto-transcribing
        worker would work through), for the UI's progress line."""
        auto = self.config.transcription.enabled
        with self._lock:
            requests, failed = set(self._requests), set(self._failed)
            snapshot = list(self._recs.items()) if auto else []
        return len(requests) + sum(
            1 for rel, r in snapshot if r.transcript is None and rel not in failed and rel not in requests
        )

    def claim_job(self, worker: str) -> Optional[dict]:
        now = time.monotonic()
        with self._lock:
            self._leases = {rel: v for rel, v in self._leases.items() if v[1] > now}
            rel = next((r for r in self._requests if r not in self._leases and r in self._recs), None)
            if rel is None and self.config.transcription.enabled:
                candidates = [
                    (r.dt_utc, rel) for rel, r in self._recs.items()
                    if r.transcript is None and rel not in self._leases and rel not in self._failed
                ]
                rel = max(candidates)[1] if candidates else None
            if rel is None:
                return None
            rec = self._recs[rel]
            self._leases[rel] = (worker, now + _LEASE_S)
            return {
                "id": rel, "key": rec.key, "size": rec.size,
                "duration": rec.quality.duration_sec if rec.quality else 0.0,
                "language": self._requests.get(rel), "path": str(rec.path),
            }

    def submit_result(self, rel: str, key: str, result: dict) -> bool:
        with self._lock:
            self._leases.pop(rel, None)
            self._requests.pop(rel, None)
            rec = self._recs.get(rel)
            if rec is None or rec.key != key:
                return False  # deleted or rewritten meanwhile
            old_lang = rec.transcript.language if rec.transcript else ""
            rec.transcript = _from_fields(TranscriptionResult, result)
            if rec.transcript.status == "error":
                self._failed.add(rel)
            self.transcripts.put(rec.key, rec.transcript)
            self._blobs.pop(rel, None)
            self._dirty = True
            if rec.transcript.status != "error" and rec.transcript.language != old_lang:
                self._version += 1
            done = (rec.freq_hz, rec.transcript.text, rec.transcript.status) if self.on_transcript else None
        if done:
            try:
                self.on_transcript(done[0], done[1], rel, done[2])
            except Exception:  # noqa: BLE001 - a listener must never break the worker protocol
                pass
        return True

    def release_job(self, rel: str) -> None:
        with self._lock:
            self._leases.pop(rel, None)

    def files(self) -> list[dict]:
        """Every listed recording with its size - what a mirroring worker diffs against."""
        with self._lock:
            return [{"id": rel, "size": r.size, "mtime": int(r.key.rsplit("|", 1)[1])}
                    for rel, r in self._recs.items()]

    def import_metadata(self, items: list[dict]) -> int:
        """A client's own transcripts/quality/favorites for files the server
        also has (matched by relative path + size) - only fills in what the
        server is missing, never overwrites."""
        n = 0
        with self._lock:
            for item in items:
                rec = self._recs.get(str(item.get("id", "")))
                if rec is None or rec.size != item.get("size"):
                    continue
                if item.get("transcript") and rec.transcript is None:
                    rec.transcript = _from_fields(TranscriptionResult, item["transcript"])
                    self.transcripts.put(rec.key, rec.transcript)
                    self._blobs.pop(str(item["id"]), None)
                    n += 1
                if item.get("quality") and rec.quality is None:
                    rec.quality = _from_fields(QualityMetrics, item["quality"])
                    self.quality.put(rec.key, rec.quality)
                if item.get("favorite") and not rec.is_favorite:
                    rec.is_favorite = True
                    self.favorites.set_favorite(rec.key, True)
            self._dirty = True
            self._version += 1
            self._stats_version += 1
        self.favorites.save()
        return n

    def upload_target(self, rel: str) -> Path:
        """Where an uploaded file with this relative path goes - validated to
        stay inside the output folder and to be a recognized recording name."""
        root = self.root.resolve()
        target = (root / rel).resolve()
        if root not in target.parents or parse_filename(target.name) is None:
            raise ValueError("Invalid recording path")
        return target

    # -- retention ----------------------------------------------------------
    def retention_victims(self) -> list[str]:
        cfg = self.config.recording
        if cfg.retention_days <= 0 and cfg.retention_max_gb <= 0:
            return []
        with self._lock:   # sort outside the lock: add_file() on the scan thread waits for it (gotcha 50)
            recs = list(self._recs.items())
            mirrored = set(self._mirrored)
        recs.sort(key=lambda kv: kv[1].dt_utc)
        eligible = [
            (rel, r) for rel, r in recs
            if not (cfg.retention_keep_favorites and r.is_favorite)
            and not (cfg.retention_require_mirrored and rel not in mirrored)
        ]
        victims: list[str] = []
        if cfg.retention_days > 0:
            cutoff = datetime.now(timezone.utc) - timedelta(days=cfg.retention_days)
            victims = [rel for rel, r in eligible if r.dt_utc < cutoff]
        if cfg.retention_max_gb > 0:
            limit = cfg.retention_max_gb * 1e9
            chosen = set(victims)
            remaining = sum(r.size for _, r in recs) - sum(r.size for rel, r in eligible if rel in chosen)
            for rel, r in eligible:
                if remaining <= limit:
                    break
                if rel not in chosen:
                    victims.append(rel)
                    remaining -= r.size
        return victims

    def apply_retention(self) -> int:
        victims = self.retention_victims()
        n = self.delete(victims) if victims else 0
        if n:
            logger.info("Retention removed %d recordings", n)
        return n
