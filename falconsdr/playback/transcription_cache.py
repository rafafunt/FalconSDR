"""Persistent cache of transcription results, so recordings that were
already processed once don't get run through Whisper again (transcription is
many times slower than quality analysis, so caching matters even more here
than in QualityCache)."""
from __future__ import annotations

import json
import logging
import sys
import threading
from dataclasses import fields
from pathlib import Path
from typing import Dict

from falconsdr.config import atomic_write_json_map, quarantine
from falconsdr.playback.config import TRANSCRIPTION_CACHE_FILE
from falconsdr.playback.models import TranscriptionResult

logger = logging.getLogger(__name__)
_TRANSCRIPTION_FIELDS = {f.name for f in fields(TranscriptionResult)}


def _transcript_to_dict(entry: TranscriptionResult | dict) -> dict:
    if isinstance(entry, dict):
        return entry
    return {
        "text": entry.text,
        "language": entry.language,
        "language_probability": entry.language_probability,
        "status": entry.status,
        "engine": entry.engine,
        "transcribed_at": entry.transcribed_at,
    }


def _dict_to_transcript(raw: dict) -> TranscriptionResult | None:
    try:
        res = TranscriptionResult(**{k: v for k, v in raw.items() if k in _TRANSCRIPTION_FIELDS})
    except (TypeError, ValueError):
        return None
    if isinstance(res.language, str):
        res.language = sys.intern(res.language)
    if isinstance(res.status, str):
        res.status = sys.intern(res.status)
    if isinstance(res.engine, str):
        res.engine = sys.intern(res.engine)
    return res


class TranscriptionCache:
    def __init__(self, cache_file: Path = TRANSCRIPTION_CACHE_FILE):
        self.cache_file = cache_file
        self._lock = threading.Lock()
        self._save_lock = threading.Lock()
        # Stores slotted TranscriptionResult directly (shared with Recording.transcript)
        # so 135k+ entries are never duplicated as both raw dicts and dataclasses.
        self._data: Dict[str, TranscriptionResult | dict] = {}
        self._version = 0        # bumped by every change
        self._saved_version = 0  # ...and what the file on disk has
        self._load()

    def _load(self) -> None:
        if self.cache_file.exists():
            try:
                with self.cache_file.open("r", encoding="utf-8") as f:
                    raw = json.load(f)
                if not isinstance(raw, dict):
                    raise ValueError("transcription cache is not a JSON object")
                data: Dict[str, TranscriptionResult | dict] = {}
                while raw:
                    k, v = raw.popitem()
                    if isinstance(v, dict):
                        tr = _dict_to_transcript(v)
                        data[k] = tr if tr is not None else v
                self._data = data
            except (ValueError, OSError):
                logger.warning("Failed to load the transcription cache, starting fresh")
                quarantine(self.cache_file)      # also when it only could not be read: the next save must not replace it
                self._data = {}

    @property
    def changed(self) -> bool:
        with self._lock:
            return self._version != self._saved_version

    def mark_changed(self) -> None:
        """For code that edits ``_data`` directly."""
        with self._lock:
            self._version += 1

    def save(self) -> None:
        """Stream-writes the file if anything changed since the last write."""
        with self._save_lock:
            with self._lock:
                if self._version == self._saved_version:
                    return
                version = self._version
                snapshot = list(self._data.items())
            try:
                atomic_write_json_map(
                    self.cache_file, snapshot, encode_value=_transcript_to_dict, ensure_ascii=False,
                )
                with self._lock:
                    self._saved_version = max(self._saved_version, version)
            except OSError as exc:
                logger.warning("Failed to save the transcription cache: %s", exc)

    def get(self, key: str) -> TranscriptionResult | None:
        with self._lock:
            raw = self._data.get(key)
        if isinstance(raw, TranscriptionResult):
            return raw
        if not isinstance(raw, dict):
            return None
        return _dict_to_transcript(raw)

    def put(self, key: str, result: TranscriptionResult) -> None:
        if isinstance(result.language, str):
            result.language = sys.intern(result.language)
        if isinstance(result.status, str):
            result.status = sys.intern(result.status)
        if isinstance(result.engine, str):
            result.engine = sys.intern(result.engine)
        with self._lock:
            self._version += 1
            self._data[key] = result

    def remove(self, key: str) -> None:
        """Removes a single entry (e.g. right after the user manually deletes a recording)."""
        with self._lock:
            if self._data.pop(key, None) is not None:
                self._version += 1
