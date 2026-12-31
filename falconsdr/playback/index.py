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

from array import array
from bisect import bisect_left, bisect_right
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
        self._time_struct_ver = 0
        self._facets_ver = 0
        self._facets_cache: tuple[int, tuple, dict] | None = None
        self._facets_agg: dict | None = None
        self._stats_cache: dict[tuple, dict] = {}
        # Sorted oldest-first time index + O(1) counters for fast query()/stats()/pending_count().
        self._time_ver = -1
        self._by_time: list[tuple[str, Recording]] = []
        self._by_time_ts: array = array("d")
        self._total_bytes = 0
        self._untranscribed = 0
        self._counts_valid = False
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

    def _make(
        self,
        path: Optional[Path],
        *,
        name: str = "",
        rel: str = "",
        root: Optional[Path] = None,
        st: Optional[os.stat_result] = None,
    ) -> Optional[Recording]:
        fname = name or (path.name if path is not None else "")
        parsed = parse_filename(fname)
        if parsed is None:
            return None
        if st is None:
            if path is None:
                return None
            try:
                st = path.stat()
            except OSError:
                return None
        snapped_hz = snap_airband_hz(parsed.freq_hz)
        key = f"{rel}|{st.st_size}|{int(st.st_mtime)}" if rel else self._key(path, st)
        rec = Recording(
            path=None if (root is not None and rel) else path,
            dt_local=parsed.dt_local,
            dt_utc=None,
            freq_khz=round(snapped_hz / 1000),
            freq_hz=snapped_hz,
            size=st.st_size,
            key=key,
            _root=root,
            _rel=rel,
            _ts=parsed.dt_local.timestamp(),
        )
        rec.quality = self.quality.get(key)
        rec.transcript = self.transcripts.get(key)
        if rec.transcript is not None and rec.transcript.status == "error":
            # Errors (a model still downloading, a broken install) are only
            # held back for the session that hit them (_failed) - retry after a restart.
            rec.transcript = None
        rec.is_favorite = self.favorites.is_favorite(key)
        rec.note = self.notes.get(key)
        return rec

    def _folder_id(self) -> tuple | None:
        """The recordings folder as a place, not a name: a disk that is not mounted leaves an empty folder of the same name."""
        try:
            st = self.root.stat()
        except OSError:
            return None
        return str(self.root), st.st_dev, st.st_ino

    def _invalidate_derived_locked(self) -> None:
        self._time_struct_ver += 1
        self._time_ver = -1
        self._by_time = []
        self._by_time_ts = array("d")
        self._facets_ver += 1
        self._facets_agg = None
        self._counts_valid = False

    def rescan(self) -> None:
        root = self.root
        folder_id = self._folder_id()
        same_folder = folder_id is not None and folder_id == self._scanned
        self._scanned = folder_id
        if not root.is_dir():
            with self._lock:
                had = bool(self._recs)
                self._recs = {}
                if had:
                    self._invalidate_derived_locked()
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
            try:
                with os.scandir(folder) as it:
                    entries = [e for e in it if e.name.lower().endswith((".wav", ".mp3"))]
            except OSError:
                continue
            entries.sort(key=lambda e: e.name)
            for entry in entries:
                name = entry.name
                if name in open_names and Path(entry.path).resolve() in open_now:
                    complete = False  # look again next time: it is listed once closed
                    continue
                rel = f"{prefix}/{name}" if prefix else name
                old = known.get(rel)
                try:
                    st = entry.stat()
                except OSError:
                    continue
                key = f"{rel}|{st.st_size}|{int(st.st_mtime)}"
                if old is not None and old.key == key:
                    found[rel] = old
                    continue
                rec = self._make(None, name=name, rel=rel, root=root, st=st)
                if rec is not None:
                    found[rel] = rec
            if complete:
                mtimes[folder] = mtime
        # Compute totals outside self._lock so pending_count() never scans 140k items under lock.
        found_bytes = sum(r.size for r in found.values())
        found_untrans = sum(1 for r in found.values() if r.transcript is None)
        with self._lock:
            for rel, rec in self._recs.items():  # a file that closed while we were scanning
                if rel not in known and rel not in found:
                    found[rel] = rec
                    found_bytes += rec.size
                    if rec.transcript is None:
                        found_untrans += 1
            self._recs = found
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
                self._invalidate_derived_locked()
                self._total_bytes = found_bytes
                self._untranscribed = found_untrans
                self._counts_valid = True
                self._version += 1
                self._stats_version += 1
        self._dir_mtimes = mtimes

    def add_file(self, path: Path) -> None:
        """A recording just closed (engine) or arrived (upload)."""
        p = Path(path)
        root = self.root
        try:
            rel = self._rel(p)
        except ValueError:
            rel = ""
        rec = self._make(p, rel=rel, root=root if rel else None)
        if rec is None:
            return
        with self._lock:
            if not rel:
                rel = self._rel(rec.path)
            old = self._recs.get(rel)
            self._recs[rel] = rec
            if old is None:
                if self._counts_valid:
                    self._total_bytes += rec.size
                    if rec.transcript is None:
                        self._untranscribed += 1
                self._time_struct_ver += 1
                if self._time_ver == self._time_struct_ver - 1:
                    if not self._by_time_ts or rec.ts >= self._by_time_ts[-1]:
                        # Append ts BEFORE _by_time so a lock-free reader using len(_by_time)
                        # can never overshoot _by_time_ts in bisect_left/bisect_right.
                        self._by_time_ts.append(rec.ts)
                        self._by_time.append((rel, rec))
                        self._time_ver = self._time_struct_ver
                    else:
                        self._time_ver = -1
                        self._by_time = []
                        self._by_time_ts = array("d")
                self._facets_ver += 1
                if self._facets_agg is not None:
                    self._facets_agg_add_locked(rec)
            else:
                self._invalidate_derived_locked()
            self._version += 1
            self._stats_version += 1

    def _analyze_some(self, budget_s: float) -> None:
        deadline = time.monotonic() + budget_s
        with self._lock:
            # Never measured first, then results of an older scoring version (they keep showing until re-measured),
            # newest recordings first within each group.
            todo = [r for r in self._recs.values() if r.quality is None or r.quality.version < ANALYSIS_VERSION]
        todo = heapq.nsmallest(256, todo, key=lambda r: (r.quality is not None, -r.ts))   # no full sort of tens of thousands
        analyzed = 0
        for rec in todo:
            if time.monotonic() > deadline or self._stop.is_set():
                break
            quality = analyze_wav(rec.path)
            with self._lock:
                old_q = rec.quality
                rec.quality = quality
                self.quality.put(rec.key, quality)
                self._facets_ver += 1
                if self._facets_agg is not None:
                    self._facets_agg_quality_locked(rec, old_q, quality)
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
                old_q = rec.quality
                rec.quality = q
                self.quality.put(rec.key, q)
                self._facets_ver += 1
                if self._facets_agg is not None:
                    self._facets_agg_quality_locked(rec, old_q, q)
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
        by_time, ts_arr, _, n = self._ensure_time_index()
        lo = bisect_left(ts_arr, since, 0, n)
        out = []
        for i in range(lo, n):
            rel, r = by_time[i]
            if r.freq_khz == MANUAL_FREQ_KHZ:
                continue
            e = {"freq_hz": r.freq_hz, "rel": rel}
            if r.quality is not None and r.quality.readable:
                e.update(duration=r.quality.duration_sec, speech=r.quality.speech_prob)
            if r.transcript is not None and r.transcript.status in ("ok", "low_confidence"):
                e["transcript"] = r.transcript.text
            out.append((r.ts, e))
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
            self._version += 1
            self._stats_version += 1

    def _ensure_time_index(self) -> tuple[list[tuple[str, Recording]], array, int, int]:
        with self._lock:
            if self._time_ver == self._time_struct_ver:
                n = min(len(self._by_time), len(self._by_time_ts))
                return self._by_time, self._by_time_ts, self._total_bytes, n
            sver = self._time_struct_ver
            items = list(self._recs.items())
        # Sort outside self._lock so add_file() never stalls (gotcha 50).
        items.sort(key=lambda kv: kv[1].ts)
        ts_arr = array("d", (r.ts for _, r in items))
        total_bytes = sum(r.size for _, r in items)
        untranscribed = sum(1 for _, r in items if r.transcript is None)
        n = len(items)
        with self._lock:
            if self._time_struct_ver == sver:
                self._by_time = items
                self._by_time_ts = ts_arr
                self._total_bytes = total_bytes
                if not self._counts_valid:
                    self._untranscribed = untranscribed
                    self._counts_valid = True
                self._time_ver = sver
        return items, ts_arr, total_bytes, n

    @staticmethod
    def _matches_token(rec: Recording, tok: str, ftxt: str, tr_text: str, note: str, fname: str,
                       dt_cache: list[str]) -> bool:
        if tok in ftxt or (tr_text and tok in tr_text) or (note and tok in note) or tok in fname:
            return True
        if any(ch in tok for ch in "0123456789-:"):
            if not dt_cache:
                dt_cache.append(rec.dt_local.strftime("%Y-%m-%d %H:%M:%S"))
                dt_cache.append(rec.dt_utc.strftime("%Y-%m-%d %H:%M"))
            if tok in dt_cache[0] or tok in dt_cache[1]:
                return True
        return False

    @classmethod
    def _matches_query(cls, rec: Recording, q: str, freq_cache: dict[int, str], names: dict[int, str],
                       tokens: tuple[str, ...]) -> bool:
        hz = rec.freq_hz
        ftxt = freq_cache.get(hz)
        if ftxt is None:
            ftxt = (
                f"{hz / 1_000_000:.5f}" if hz % 100 else f"{hz / 1_000_000:.4f}"
            ) + f" {rec.freq_khz / 1000:.3f} {airband_channel(hz, ch833=True)} {lookup_freq_name(names, hz)}".lower()
            freq_cache[hz] = ftxt
        tr = rec.transcript
        tr_text = tr.text.lower() if tr and tr.text else ""
        note = rec.note.lower() if rec.note else ""
        fname = rec.filename.lower()
        dt_cache: list[str] = []
        if len(tokens) == 1:
            return cls._matches_token(rec, q, ftxt, tr_text, note, fname, dt_cache)
        # Fast path for exact phrase inside a single field, else AND every whitespace token across fields.
        if cls._matches_token(rec, q, ftxt, tr_text, note, fname, dt_cache):
            return True
        return all(cls._matches_token(rec, tok, ftxt, tr_text, note, fname, dt_cache) for tok in tokens)

    @staticmethod
    def _parse_sel(sel: Iterable[str]):
        sel_list = [s for s in sel if s and s != "all"]
        bands = [tuple(int(x) for x in s[5:].split("-")) for s in sel_list if s.startswith("band:")]
        freqs_hz = {round(float(s[5:]) * 1000) for s in sel_list if s.startswith("freq:")}
        langs = {s[5:] for s in sel_list if s.startswith("lang:")}
        fav = "fav" in sel_list
        return bool(sel_list), bands, freqs_hz, langs, fav

    @staticmethod
    def _matches_content(rec: Recording, content: str) -> bool:
        if not content:
            return True
        if content == "transcript":
            return bool(rec.transcript and rec.transcript.text)
        if content == "no_transcript":
            return not (rec.transcript and rec.transcript.text)
        if content == "note":
            return bool(rec.note)
        if content == "speech":
            return rec.quality is not None and rec.quality.readable and rec.quality.speech_prob >= 0.35
        if content == "noise":
            return rec.quality is not None and rec.quality.readable and rec.quality.speech_prob < 0.35
        return True

    def _select(self, sel: Iterable[str], q: str, since: Optional[float], until: Optional[float],
                min_quality: float, content: str = "", min_duration: float = 0.0) -> list[tuple[str, Recording]]:
        has_sel, bands, freqs_hz, langs, fav = self._parse_sel(sel)
        q = q.strip().lower()
        names = self._freq_names() if q else {}
        freq_cache: dict[int, str] = {}
        tokens = tuple(q.split()) if q else ()
        by_time, ts_arr, _, n = self._ensure_time_index()
        lo = bisect_left(ts_arr, since, 0, n) if since is not None else 0
        hi = bisect_right(ts_arr, until, lo, n) if until is not None else n
        if not has_sel and not q and min_quality <= 0 and not content and min_duration <= 0:
            return by_time[lo:hi]
        out = []
        for i in stats.with_breaks(range(lo, hi)):
            rel, rec = by_time[i]
            if has_sel:
                lang = rec.transcript.language if rec.transcript and rec.transcript.language else ""
                if not ((fav and rec.is_favorite) or rec.freq_hz in freqs_hz or lang in langs
                        or any(lo_b <= rec.freq_hz <= hi_b for lo_b, hi_b in bands)):
                    continue
            if min_quality > 0 and (rec.quality is None or rec.quality.quality_score < min_quality):
                continue
            if content and not self._matches_content(rec, content):
                continue
            if min_duration > 0 and (rec.quality is None or rec.quality.duration_sec < min_duration):
                continue
            if q and not self._matches_query(rec, q, freq_cache, names, tokens):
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
        elif sort == "worst":
            rows.sort(key=lambda r: (r[1].quality.quality_score if r[1].quality and r[1].quality.readable else 101.0, -r[1].ts))
        elif sort == "old":
            rows.sort(key=lambda r: r[1].ts)
        elif sort == "long":
            rows.sort(key=lambda r: (r[1].quality.duration_sec if r[1].quality else 0), reverse=True)
        else:
            rows.sort(key=lambda r: r[1].ts, reverse=True)

    def query(self, sel=(), q: str = "", since=None, until=None, min_quality: float = 0.0,
              sort: str = "new", offset: int = 0, limit: int = 100,
              content: str = "", min_duration: float = 0.0) -> dict:
        offset = max(0, offset)
        limit = max(0, limit)
        has_sel, bands, freqs_hz, langs, fav = self._parse_sel(sel)
        q_clean = q.strip().lower()
        by_time, ts_arr, all_bytes, n = self._ensure_time_index()
        lo = bisect_left(ts_arr, since, 0, n) if since is not None else 0
        hi = bisect_right(ts_arr, until, lo, n) if until is not None else n
        names = self._freq_names()
        metric_sort = sort in ("quality", "worst", "long")

        # Fast path: unfiltered time-sorted queries need zero full scan and zero sort (O(limit)).
        if not has_sel and not q_clean and min_quality <= 0 and not content and min_duration <= 0 and not metric_sort:
            total = hi - lo
            total_bytes = all_bytes if (lo == 0 and hi == n) else sum(by_time[i][1].size for i in range(lo, hi))
            if sort == "old":
                p0 = min(hi, lo + offset)
                p1 = min(hi, p0 + limit)
                page = by_time[p0:p1]
            else:
                start = hi - 1 - offset
                stop = max(lo - 1, start - limit)
                page = [by_time[i] for i in range(start, stop, -1)] if start >= lo else []
            return {
                "total": total,
                "total_bytes": total_bytes,
                "items": [self.item(rel, rec, names) for rel, rec in page],
            }

        freq_cache: dict[int, str] = {}
        tokens = tuple(q_clean.split()) if q_clean else ()
        total = 0
        total_bytes = 0
        page: list[tuple[str, Recording]] = []
        end_offset = offset + limit

        if not metric_sort:
            # Already in timestamp order: scan in desired direction without sorting or allocating all matches.
            indices = range(lo, hi) if sort == "old" else range(hi - 1, lo - 1, -1)
            for i in stats.with_breaks(indices):
                rel, rec = by_time[i]
                if has_sel:
                    lang = rec.transcript.language if rec.transcript and rec.transcript.language else ""
                    if not ((fav and rec.is_favorite) or rec.freq_hz in freqs_hz or lang in langs
                            or any(lo_b <= rec.freq_hz <= hi_b for lo_b, hi_b in bands)):
                        continue
                if min_quality > 0 and (rec.quality is None or rec.quality.quality_score < min_quality):
                    continue
                if content and not self._matches_content(rec, content):
                    continue
                if min_duration > 0 and (rec.quality is None or rec.quality.duration_sec < min_duration):
                    continue
                if q_clean and not self._matches_query(rec, q_clean, freq_cache, names, tokens):
                    continue
                if offset <= total < end_offset:
                    page.append((rel, rec))
                total += 1
                total_bytes += rec.size
        elif end_offset <= 2000:
            # Top-K min-heap avoids O(N log N) full sort of 140k items for quality/duration sorts.
            heap: list[tuple[float, int, str, Recording]] = []
            for i in stats.with_breaks(range(lo, hi)):
                rel, rec = by_time[i]
                if has_sel:
                    lang = rec.transcript.language if rec.transcript and rec.transcript.language else ""
                    if not ((fav and rec.is_favorite) or rec.freq_hz in freqs_hz or lang in langs
                            or any(lo_b <= rec.freq_hz <= hi_b for lo_b, hi_b in bands)):
                        continue
                if min_quality > 0 and (rec.quality is None or rec.quality.quality_score < min_quality):
                    continue
                if content and not self._matches_content(rec, content):
                    continue
                if min_duration > 0 and (rec.quality is None or rec.quality.duration_sec < min_duration):
                    continue
                if q_clean and not self._matches_query(rec, q_clean, freq_cache, names, tokens):
                    continue
                total += 1
                total_bytes += rec.size
                if end_offset > 0:
                    if sort == "quality":
                        score = rec.quality.quality_score if rec.quality else -1.0
                    elif sort == "worst":
                        score = -(rec.quality.quality_score if rec.quality and rec.quality.readable else 101.0)
                    else:
                        score = rec.quality.duration_sec if rec.quality else 0.0
                    entry = (score, i, rel, rec)
                    if len(heap) < end_offset:
                        heapq.heappush(heap, entry)
                    elif entry > heap[0]:
                        heapq.heapreplace(heap, entry)
            heap.sort(key=lambda x: (x[0], x[1]), reverse=True)
            page = [(rel, rec) for _, _, rel, rec in heap[offset:end_offset]]
        else:
            rows = self._select(sel, q, since, until, min_quality, content=content, min_duration=min_duration)
            self._sort_rows(rows, sort)
            total = len(rows)
            total_bytes = sum(r.size for _, r in rows)
            page = rows[offset:end_offset]

        return {
            "total": total,
            "total_bytes": total_bytes,
            "items": [self.item(rel, rec, names) for rel, rec in page],
        }

    @staticmethod
    def _csv_safe(val: str) -> str:
        """Guards text cells against spreadsheet formula execution when opened in Excel."""
        if val and val[0] in ("=", "+", "-", "@", "\t", "\r"):
            return "'" + val
        return val

    def export_csv(self, sel=(), q: str = "", since=None, until=None, min_quality: float = 0.0,
                   sort: str = "new", utc: bool = False, content: str = "", min_duration: float = 0.0) -> str:
        """Exports the filtered, sorted recording list as a UTF-8 CSV radio log."""
        rows = self._select(sel, q, since, until, min_quality, content=content, min_duration=min_duration)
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
                rec.filename,
            ])
        return buf.getvalue()

    def ids(self, sel=(), q: str = "", since=None, until=None, min_quality: float = 0.0,
            content: str = "", min_duration: float = 0.0) -> list[str]:
        return [rel for rel, _ in self._select(sel, q, since, until, min_quality, content=content, min_duration=min_duration)]

    def _facets_agg_add_locked(self, rec: Recording) -> None:
        agg = self._facets_agg
        if agg is None:
            return
        agg["total"] += 1
        if rec.is_favorite:
            agg["favorites"] += 1
        hz, ts = rec.freq_hz, rec.ts
        qm = rec.quality
        q_ok = qm is not None and qm.readable
        q_val = qm.quality_score if q_ok else 0.0
        f = agg["by_freq"].get(hz)
        if f is None:
            agg["by_freq"][hz] = [1, q_val, 1 if q_ok else 0, ts]
        else:
            f[0] += 1
            if q_ok:
                f[1] += q_val
                f[2] += 1
            if ts > f[3]:
                f[3] = ts
        first = agg["first_by_freq"].get(hz)
        if first is None or ts < first:
            agg["first_by_freq"][hz] = ts
        lang = rec.transcript.language if rec.transcript and rec.transcript.language else ""
        lg = agg["by_lang"].get(lang)
        if lg is None:
            agg["by_lang"][lang] = [1, q_val, 1 if q_ok else 0, ts]
        else:
            lg[0] += 1
            if q_ok:
                lg[1] += q_val
                lg[2] += 1
            if ts > lg[3]:
                lg[3] = ts

    def _facets_agg_quality_locked(self, rec: Recording, old_q: Optional[QualityMetrics], new_q: Optional[QualityMetrics]) -> None:
        agg = self._facets_agg
        if agg is None:
            return
        dq = (new_q.quality_score if new_q and new_q.readable else 0.0) - (old_q.quality_score if old_q and old_q.readable else 0.0)
        dn = (1 if new_q and new_q.readable else 0) - (1 if old_q and old_q.readable else 0)
        if not dq and not dn:
            return
        f = agg["by_freq"].get(rec.freq_hz)
        if f is not None:
            f[1] += dq
            f[2] += dn
        lang = rec.transcript.language if rec.transcript and rec.transcript.language else ""
        lg = agg["by_lang"].get(lang)
        if lg is not None:
            lg[1] += dq
            lg[2] += dn

    def _facets_agg_lang_locked(self, rec: Recording, old_lang: str, new_lang: str) -> None:
        agg = self._facets_agg
        if agg is None or old_lang == new_lang:
            return
        old_entry = agg["by_lang"].get(old_lang)
        if old_entry is None or old_entry[0] <= 1 or rec.ts >= old_entry[3]:
            # Removing the newest item in a language bucket requires recomputing max_ts.
            self._facets_agg = None
            return
        qm = rec.quality
        q_ok = qm is not None and qm.readable
        q_val = qm.quality_score if q_ok else 0.0
        old_entry[0] -= 1
        if q_ok:
            old_entry[1] -= q_val
            old_entry[2] -= 1
        lg = agg["by_lang"].get(new_lang)
        if lg is None:
            agg["by_lang"][new_lang] = [1, q_val, 1 if q_ok else 0, rec.ts]
        else:
            lg[0] += 1
            if q_ok:
                lg[1] += q_val
                lg[2] += 1
            if rec.ts > lg[3]:
                lg[3] = rec.ts

    def _ensure_facets_agg(self) -> tuple[int, dict]:
        with self._lock:
            ver = self._version
            fver = self._facets_ver
            if self._facets_agg is not None:
                snap = {
                    "total": self._facets_agg["total"],
                    "favorites": self._facets_agg["favorites"],
                    "by_freq": {k: tuple(v) for k, v in self._facets_agg["by_freq"].items()},
                    "by_lang": {k: tuple(v) for k, v in self._facets_agg["by_lang"].items()},
                    "first_by_freq": dict(self._facets_agg["first_by_freq"]),
                }
                return ver, snap
            recs = list(self._recs.values())
        # Single-pass aggregation outside the lock (with GIL yields).
        by_freq: dict[int, list] = {}
        by_lang: dict[str, list] = {}
        first_by_freq: dict[int, float] = {}
        favorites = 0
        for r in stats.with_breaks(recs):
            if r.is_favorite:
                favorites += 1
            hz = r.freq_hz
            ts = r.ts
            qm = r.quality
            q_ok = qm is not None and qm.readable
            q_val = qm.quality_score if q_ok else 0.0
            f = by_freq.get(hz)
            if f is None:
                by_freq[hz] = [1, q_val, 1 if q_ok else 0, ts]
                first_by_freq[hz] = ts
            else:
                f[0] += 1
                if q_ok:
                    f[1] += q_val
                    f[2] += 1
                if ts > f[3]:
                    f[3] = ts
                if ts < first_by_freq[hz]:
                    first_by_freq[hz] = ts
            lang = r.transcript.language if r.transcript and r.transcript.language else ""
            lg = by_lang.get(lang)
            if lg is None:
                by_lang[lang] = [1, q_val, 1 if q_ok else 0, ts]
            else:
                lg[0] += 1
                if q_ok:
                    lg[1] += q_val
                    lg[2] += 1
                if ts > lg[3]:
                    lg[3] = ts
        built = {
            "total": len(recs),
            "favorites": favorites,
            "by_freq": by_freq,
            "by_lang": by_lang,
            "first_by_freq": first_by_freq,
        }
        with self._lock:
            if self._facets_ver == fver:
                self._facets_agg = built
        snap = {
            "total": built["total"],
            "favorites": built["favorites"],
            "by_freq": {k: tuple(v) for k, v in by_freq.items()},
            "by_lang": {k: tuple(v) for k, v in by_lang.items()},
            "first_by_freq": dict(first_by_freq),
        }
        return ver, snap

    def facets(self) -> dict:
        """Sidebar groups: frequencies, band presets and languages, each with
        a count and average quality (same idea as the old Playback sidebar)."""
        presets = get_all_presets()
        preset_sig = tuple((p.id, p.start_hz, p.stop_hz, p.label) for p in presets)
        with self._lock:
            ver = self._version
            if self._facets_cache is not None and self._facets_cache[0] == ver and self._facets_cache[1] == preset_sig:
                return self._facets_cache[2]
        ver, agg_data = self._ensure_facets_agg()
        names = self._freq_names()
        by_freq = agg_data["by_freq"]
        by_lang = agg_data["by_lang"]

        def fmt_agg(count: int, q_sum: float, q_n: int, max_ts: float) -> dict:
            return {
                "count": count,
                "quality": round(q_sum / q_n, 1) if q_n else None,
                "last": datetime.fromtimestamp(max_ts, UTC_TZ).isoformat(),
            }

        bands = []
        for preset in presets:
            c = q_n = 0
            q_sum = 0.0
            max_ts = float("-inf")
            for f, (fc, fq, fqn, fts) in by_freq.items():
                if preset.start_hz <= f <= preset.stop_hz:
                    c += fc
                    q_sum += fq
                    q_n += fqn
                    if fts > max_ts:
                        max_ts = fts
            if c:
                bands.append({
                    "key": f"band:{preset.start_hz}-{preset.stop_hz}",
                    "label": preset.label,
                    "start_hz": preset.start_hz,
                    **fmt_agg(c, q_sum, q_n, max_ts),
                })
        out = {
            "total": agg_data["total"],
            "favorites": agg_data["favorites"],
            "frequencies": [
                {
                    "key": f"freq:{'0' if f == 0 else format_freq_tag(f)}",
                    "freq_khz": round(f / 1000),
                    "freq_hz": f,
                    "name": lookup_freq_name(names, f),
                    **fmt_agg(*vals),
                }
                for f, vals in by_freq.items()
            ],
            "bands": bands,
            "languages": [
                {"key": f"lang:{lang}", "language": lang, **fmt_agg(*vals)}
                for lang, vals in by_lang.items()
            ],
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
        by_time, ts_arr, _, n = self._ensure_time_index()
        oldest_ts = ts_arr[0] if n else None
        now = time.time()
        p_since, p_until, p_before, *_ = stats.period_bounds(
            days=days, day=day, since_day=since, until_day=until,
            utc=utc, library_since=oldest_ts, now=now,
        )
        slice_since = p_before[0] if p_before is not None else p_since
        _, agg_data = self._ensure_facets_agg()
        first_by_freq = agg_data["first_by_freq"]
        if sel_key:
            recs = [rec for _, rec in self._select(sel_key, "", slice_since, p_until, 0.0)]
        else:
            lo = bisect_left(ts_arr, slice_since, 0, n) if slice_since is not None else 0
            hi = bisect_right(ts_arr, p_until, lo, n)
            recs = [by_time[i][1] for i in range(lo, hi)]
        out = stats.overview(
            recs, days=days, day=day, since_day=since, until_day=until, utc=utc,
            library_since=oldest_ts, now=now, first_by_freq=first_by_freq,
        )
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
        oldest_ts = min((r.ts for _, r in items), default=None)
        return {
            "root": str(self.root),
            "count": len(items),
            "bytes": sum(r.size for _, r in items),
            "oldest": datetime.fromtimestamp(oldest_ts, UTC_TZ).isoformat() if oldest_ts is not None else None,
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
            delta = 0
            for rel in rels:
                rec = self._recs.get(rel)
                if rec is not None:
                    if rec.is_favorite != favorite:
                        delta += 1 if favorite else -1
                    rec.is_favorite = favorite
                    self.favorites.set_favorite(rec.key, favorite)
            if delta:
                self._facets_ver += 1
                if self._facets_agg is not None:
                    self._facets_agg["favorites"] += delta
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
                self._peaks.pop(rel, None)
                self._requests.pop(rel, None)
                self._leases.pop(rel, None)
                deleted += 1
            if deleted:
                self._invalidate_derived_locked()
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
            self._dirty = True
        self.notes.save()
        return clean

    def set_transcript_text(self, rel: str, text: str) -> None:
        with self._lock:
            rec = self._recs.get(rel)
            if rec is None:
                raise FileNotFoundError(rel)
            old = rec.transcript
            old_lang = old.language if old and old.language else ""
            rec.transcript = TranscriptionResult(
                text=text.strip(), language=old.language if old else "", language_probability=1.0,
                status="ok", engine="manual", transcribed_at=datetime.now(timezone.utc).isoformat(),
            )
            if old is None and self._counts_valid:
                self._untranscribed = max(0, self._untranscribed - 1)
            self.transcripts.put(rec.key, rec.transcript)
            self._facets_ver += 1
            self._facets_agg_lang_locked(rec, old_lang, rec.transcript.language or "")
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
        if not auto:
            with self._lock:
                return len(self._requests)
        with self._lock:
            valid = self._counts_valid
            ver = self._version
            snapshot = None if valid else list(self._recs.values())
        untrans = 0
        if not valid and snapshot is not None:
            # Compute outside self._lock so add_file() on the scan thread never stalls (gotcha 50).
            untrans = sum(1 for r in snapshot if r.transcript is None)
            tbytes = sum(r.size for r in snapshot)
            with self._lock:
                if self._version == ver and not self._counts_valid:
                    self._untranscribed = untrans
                    self._total_bytes = tbytes
                    self._counts_valid = True
        with self._lock:
            base_untrans = self._untranscribed if self._counts_valid else untrans
            requests = self._requests
            excluded = set(requests) | self._failed
            overlap = sum(1 for rel in excluded if (r := self._recs.get(rel)) is not None and r.transcript is None)
            return len(requests) + max(0, base_untrans - overlap)

    def claim_job(self, worker: str) -> Optional[dict]:
        now = time.monotonic()
        with self._lock:
            self._leases = {rel: v for rel, v in self._leases.items() if v[1] > now}
            rel = next((r for r in self._requests if r not in self._leases and r in self._recs), None)
            if rel is None and self.config.transcription.enabled:
                best_ts = float("-inf")
                for r_rel, r in self._recs.items():
                    if r.transcript is None and r_rel not in self._leases and r_rel not in self._failed:
                        if r.ts > best_ts:
                            best_ts = r.ts
                            rel = r_rel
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
            old_tr = rec.transcript
            old_lang = old_tr.language if old_tr and old_tr.language else ""
            rec.transcript = _from_fields(TranscriptionResult, result)
            if old_tr is None and self._counts_valid:
                self._untranscribed = max(0, self._untranscribed - 1)
            if rec.transcript.status == "error":
                self._failed.add(rel)
            self.transcripts.put(rec.key, rec.transcript)
            new_lang = rec.transcript.language if rec.transcript.language else ""
            if new_lang != old_lang:
                self._facets_ver += 1
                self._facets_agg_lang_locked(rec, old_lang, new_lang)
            self._dirty = True
            if rec.transcript.status != "error" and new_lang != old_lang:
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
                    n += 1
                if item.get("quality") and rec.quality is None:
                    rec.quality = _from_fields(QualityMetrics, item["quality"])
                    self.quality.put(rec.key, rec.quality)
                if item.get("favorite") and not rec.is_favorite:
                    rec.is_favorite = True
                    self.favorites.set_favorite(rec.key, True)
            self._invalidate_derived_locked()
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
        by_time, _, _, n = self._ensure_time_index()
        with self._lock:
            mirrored = set(self._mirrored)
        recs = by_time[:n]
        eligible = [
            (rel, r) for rel, r in recs
            if not (cfg.retention_keep_favorites and r.is_favorite)
            and not (cfg.retention_require_mirrored and rel not in mirrored)
        ]
        victims: list[str] = []
        if cfg.retention_days > 0:
            cutoff_ts = (datetime.now(timezone.utc) - timedelta(days=cfg.retention_days)).timestamp()
            victims = [rel for rel, r in eligible if r.ts < cutoff_ts]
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
