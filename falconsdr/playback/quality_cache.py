"""Persistent cache of quality-analysis results, so it doesn't get
recomputed on every program launch for recordings that haven't changed."""
from __future__ import annotations

import json
import logging
import threading
from dataclasses import fields
from pathlib import Path
from typing import Dict

from falconsdr.config import atomic_write_json_map, quarantine
from falconsdr.playback.config import QUALITY_CACHE_FILE
from falconsdr.playback.models import QualityMetrics

logger = logging.getLogger(__name__)
_QUALITY_FIELDS = {f.name for f in fields(QualityMetrics)}


def _quality_to_dict(entry: QualityMetrics | dict) -> dict:
    if isinstance(entry, dict):
        return entry
    return {
        "noise_floor": entry.noise_floor,
        "signal_level": entry.signal_level,
        "snr_db": entry.snr_db,
        "clipping_ratio": entry.clipping_ratio,
        "quality_score": entry.quality_score,
        "duration_sec": entry.duration_sec,
        "readable": entry.readable,
        "speech_prob": entry.speech_prob,
        "version": entry.version,
    }


def _dict_to_quality(raw: dict) -> QualityMetrics | None:
    try:
        return QualityMetrics(**{k: v for k, v in raw.items() if k in _QUALITY_FIELDS})
    except (TypeError, ValueError):
        return None


class QualityCache:
    def __init__(self, cache_file: Path = QUALITY_CACHE_FILE):
        self.cache_file = cache_file
        self._lock = threading.Lock()
        self._save_lock = threading.Lock()
        # Stores slotted QualityMetrics directly (shared with Recording.quality) so
        # 140k+ entries are never duplicated as both raw dicts and dataclasses.
        self._data: Dict[str, QualityMetrics | dict] = {}
        self._version = 0        # bumped by every change
        self._saved_version = 0  # ...and what the file on disk has
        self._load()

    def _load(self) -> None:
        if self.cache_file.exists():
            try:
                with self.cache_file.open("r", encoding="utf-8") as f:
                    raw = json.load(f)
                if not isinstance(raw, dict):
                    raise ValueError("quality cache is not a JSON object")
                data: Dict[str, QualityMetrics | dict] = {}
                while raw:
                    k, v = raw.popitem()
                    if isinstance(v, dict):
                        qm = _dict_to_quality(v)
                        data[k] = qm if qm is not None else v
                self._data = data
            except (ValueError, OSError):
                logger.warning("Failed to load the quality cache, starting fresh")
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
                atomic_write_json_map(self.cache_file, snapshot, encode_value=_quality_to_dict)
                with self._lock:
                    self._saved_version = max(self._saved_version, version)
            except OSError as exc:
                logger.warning("Failed to save the quality cache: %s", exc)

    def get(self, key: str) -> QualityMetrics | None:
        with self._lock:
            raw = self._data.get(key)
        if isinstance(raw, QualityMetrics):
            return raw
        if not isinstance(raw, dict):
            return None
        return _dict_to_quality(raw)

    def put(self, key: str, quality: QualityMetrics) -> None:
        with self._lock:
            self._version += 1
            self._data[key] = quality

    def remove(self, key: str) -> None:
        """Removes a single entry (e.g. right after the user manually deletes a recording)."""
        with self._lock:
            if self._data.pop(key, None) is not None:
                self._version += 1
