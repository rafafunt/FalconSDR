"""Where decoded messages go: a ring in memory for the UI and one JSON-lines file per day on disk."""
from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict, deque
from datetime import date, timedelta
from pathlib import Path


_SENSOR_HISTORY = 20        # per-sensor readings kept even when a chatty neighbour floods the ring / 500-event window
_MAX_TRACKED_SENSORS = 500  # LRU cap so passing TPMS / noise IDs cannot grow RAM or since(0) unbounded on 24/7 servers


def _sensor_key(event: dict) -> tuple | None:
    if event.get("kind") != "sensor" or not event.get("model"):
        return None
    return (event.get("addon"), event.get("model"), event.get("device_id"), event.get("channel"))


def _refresh_sensor(event: dict) -> None:
    if event.get("kind") == "sensor" and isinstance(event.get("fields"), dict) and event.get("model"):
        from .sensors import format_summary, interpret
        info = interpret(str(event["model"]), event["fields"])
        event.update(category=info["category"], readings=info["readings"], status=info["status"],
                     primary=info["primary"], summary=format_summary(str(event["model"]), event.get("device_id"), info))


class EventHub:
    def __init__(self, directory: Path | None, keep_days: int = 7, ring: int = 3000, stats=None):
        self._dir = directory
        self.stats = stats          # StatsStore: every event is counted there, link frames too
        self.on_event = None        # called with every message worth reading (not link frames): the Notifier
        self._keep_days = keep_days
        self._lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._ring: deque[dict] = deque(maxlen=ring)
        self._link_ring: deque[dict] = deque(maxlen=600)    # link-layer frames flood the ring: they get a small one of their own
        self._sensor_history: OrderedDict[tuple, deque[dict]] = OrderedDict()  # LRU per-sensor history (capped at _MAX_TRACKED_SENSORS)
        self._next_id = int(time.time() * 1000)      # a page open across a restart must not wait for the new numbers to pass its old ones
        self._pruned_on: date | None = None
        self._load_recent()

    def _remember_sensor(self, key: tuple, event: dict) -> None:
        hist = self._sensor_history.get(key)
        if hist is None:
            hist = deque(maxlen=_SENSOR_HISTORY)
            self._sensor_history[key] = hist
        else:
            self._sensor_history.move_to_end(key)
        hist.append(event)
        while len(self._sensor_history) > _MAX_TRACKED_SENSORS:
            self._sensor_history.popitem(last=False)

    def _load_recent(self) -> None:
        """The last keep_days of messages go back into the ring: after a restart (or a quiet day) the page still shows its history."""
        if self._dir is None:
            return
        lines: deque[str] = deque(maxlen=self._ring.maxlen)
        seen_sensors: dict[tuple, deque[dict]] = {}
        today = date.today()
        for back in range(self._keep_days, -1, -1):
            path = self._dir / f"events-{(today - timedelta(days=back)).isoformat()}.jsonl"
            try:
                with path.open("r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        lines.append(line)
                        if '"sensor"' in line:
                            try:
                                ev = json.loads(line)
                            except ValueError:
                                continue
                            if isinstance(ev, dict):
                                key = _sensor_key(ev)
                                if key is not None:
                                    seen_sensors.setdefault(key, deque(maxlen=_SENSOR_HISTORY)).append(ev)
            except OSError:
                continue
        ring_events: list[dict] = []
        ring_sensor_counts: dict[tuple, int] = {}
        for line in lines:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            _refresh_sensor(event)
            ring_events.append(event)
            key = _sensor_key(event)
            if key is not None:
                ring_sensor_counts[key] = ring_sensor_counts.get(key, 0) + 1
        # Sensor readings evicted from the ring still keep their recent history for the Messages view.
        older: list[dict] = []
        for key, hist in seen_sensors.items():
            in_ring = ring_sensor_counts.get(key, 0)
            evicted = list(hist) if in_ring == 0 else (list(hist)[:-in_ring] if in_ring < len(hist) else [])
            older.extend(evicted)
        older.sort(key=lambda e: float(e.get("ts") or 0.0))
        for event in older:
            _refresh_sensor(event)
            event["id"] = self._next_id
            self._next_id += 1
            key = _sensor_key(event)
            if key is not None:
                self._remember_sensor(key, event)
        for event in ring_events:
            event["id"] = self._next_id
            self._next_id += 1
            self._ring.append(event)
            key = _sensor_key(event)
            if key is not None:
                self._remember_sensor(key, event)

    def publish(self, addon: str, event: dict, summary: str) -> dict:
        event = {**event, "addon": addon, "ts": round(time.time(), 3), "summary": summary}
        if self.stats is not None:
            self.stats.record(event)
        # Link-layer frames (VDL2 acknowledgements and polls) are most of the traffic and nobody reads them: they are
        # counted in the statistics but neither kept on disk nor shown beyond the live ring.
        persist = not (event.get("kind") == "vdl2" and event.get("layer") == "link")
        with self._lock:
            event["id"] = self._next_id
            self._next_id += 1
            (self._ring if persist else self._link_ring).append(event)
            if persist:
                key = _sensor_key(event)
                if key is not None:
                    self._remember_sensor(key, event)
        if persist:
            self._append(event)
            if self.on_event is not None:
                try:
                    self.on_event(event)
                except Exception:  # noqa: BLE001 - a listener must never stop a decoder
                    pass
        return event

    def since(self, after_id: int = 0, addon: str = "", limit: int = 500) -> list[dict]:
        with self._lock:
            rows = [e for e in (*self._ring, *self._link_ring) if e["id"] > after_id and (not addon or e["addon"] == addon)]
            history = [e for hist in self._sensor_history.values() for e in hist] if after_id == 0 else []
        rows.sort(key=lambda e: e["id"])
        tail = rows[-limit:]
        if history:
            seen = {e["id"] for e in tail}
            extra = [e for e in history if e["id"] not in seen and (not addon or e["addon"] == addon)]
            if extra:
                cap = max(limit * 4, 2000)
                if len(extra) > cap:
                    extra = sorted(extra, key=lambda e: e["id"])[-cap:]
                tail = sorted(extra + tail, key=lambda e: e["id"])
        return tail

    def _append(self, event: dict) -> None:
        if self._dir is None:
            return
        line = json.dumps({k: v for k, v in event.items() if k != "id"}, ensure_ascii=False) + "\n"
        with self._io_lock:
            try:
                self._dir.mkdir(parents=True, exist_ok=True)
                with open(self._dir / f"events-{date.today().isoformat()}.jsonl", "a", encoding="utf-8") as f:
                    f.write(line)
                self._prune()
            except OSError:
                pass     # a full disk must not stop the decoder

    def _prune(self) -> None:
        today = date.today()
        if self._pruned_on == today or self._dir is None:
            return
        self._pruned_on = today
        oldest = today - timedelta(days=self._keep_days)
        cutoff_ts = time.time() - (self._keep_days + 1) * 86400
        with self._lock:
            stale = [k for k, h in self._sensor_history.items() if not h or float(h[-1].get("ts") or 0.0) < cutoff_ts]
            for k in stale:
                self._sensor_history.pop(k, None)
        for path in self._dir.glob("events-*.jsonl"):
            try:
                if date.fromisoformat(path.stem[7:]) < oldest:
                    path.unlink()
            except (ValueError, OSError):
                pass
