"""Persistent per-recording notes - keyed by `cache_key()` (relpath+size+mtime),
with relative-path fallback so mtime shifts or folder moves never drop notes."""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

from falconsdr.config import atomic_write_text, dumps_chunked, quarantine
from falconsdr.playback.config import NOTES_FILE
from falconsdr.playback.favorites_store import _rel_from_key

logger = logging.getLogger(__name__)


class NotesStore:
    def __init__(self, notes_file: Path = NOTES_FILE):
        self.notes_file = notes_file
        self._lock = threading.Lock()
        self._save_lock = threading.Lock()
        self._notes: dict[str, str] = {}
        self._by_rel: dict[str, str] = {}
        self._changed = False
        self._load()

    def _rebuild_index(self) -> None:
        self._by_rel = {_rel_from_key(k): k for k in self._notes}

    def _load(self) -> None:
        if self.notes_file.exists():
            try:
                raw = json.loads(self.notes_file.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError("notes file is not a JSON object")
                self._notes = {str(k): str(v) for k, v in raw.items() if str(v).strip()}
                self._rebuild_index()
            except (ValueError, OSError) as exc:
                logger.warning("Failed to load recording notes, starting fresh")
                if isinstance(exc, ValueError):
                    quarantine(self.notes_file)
                self._notes = {}
                self._by_rel = {}

    @property
    def changed(self) -> bool:
        with self._lock:
            return self._changed

    def save(self) -> None:
        with self._save_lock:
            with self._lock:
                if not self._changed:
                    return
                snapshot = dict(self._notes)
                self._changed = False
            try:
                atomic_write_text(self.notes_file, dumps_chunked(snapshot))
            except OSError as exc:
                with self._lock:
                    self._changed = True
                logger.warning("Failed to save recording notes: %s", exc)

    def get(self, key: str) -> str:
        with self._lock:
            note = self._notes.get(key)
            if note is not None:
                return note
            rel = _rel_from_key(key)
            old = self._by_rel.get(rel)
            if old is None:
                return ""
            note = self._notes.pop(old)
            self._notes[key] = note
            self._by_rel[rel] = key
            self._changed = True
            return note

    def set(self, key: str, note: str) -> str:
        """Sets or clears (when blank) the note for a recording; caller saves."""
        clean = note.strip()
        rel = _rel_from_key(key)
        with self._lock:
            old = self._by_rel.get(rel)
            if old is not None and old != key:
                self._notes.pop(old, None)
            if clean:
                self._notes[key] = clean
                self._by_rel[rel] = key
            else:
                self._notes.pop(key, None)
                self._by_rel.pop(rel, None)
            self._changed = True
        return clean

    def prune(self, valid_keys: set[str]) -> int:
        """Forgets notes of files that no longer exist; returns how many (caller saves)."""
        valid_rels = {_rel_from_key(k) for k in valid_keys}
        with self._lock:
            stale = [k for k in self._notes if k not in valid_keys and _rel_from_key(k) not in valid_rels]
            if stale:
                for k in stale:
                    del self._notes[k]
                self._rebuild_index()
                self._changed = True
            return len(stale)

    def remove(self, key: str) -> None:
        self.set(key, "")
