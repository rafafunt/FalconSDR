"""Statistics over the recording collection (Statistics page).

One pass over the recordings with short breaks: with 130 000 of them the former several passes kept the interpreter
busy for 1.5 s, and the scan thread lost received blocks meanwhile."""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone
from typing import Iterable, Iterator, TypeVar

from falconsdr.playback.models import Recording

T = TypeVar("T")
_BREAK_EVERY = 2000
_BREAK_S = 0.004
_MAX_DAY_BARS = 100          # more days than this are shown by week


def with_breaks(items: Iterable[T]) -> Iterator[T]:
    """Lets other threads (the scan loop) run now and then during a long loop."""
    for i, item in enumerate(items, 1):
        yield item
        if not i % _BREAK_EVERY:
            time.sleep(_BREAK_S)


def _ts(naive: datetime, utc: bool) -> float:
    return (naive.replace(tzinfo=timezone.utc) if utc else naive).timestamp()


def overview(recordings: list[Recording], *, days: int = 0, day: str = "", since_day: str = "", until_day: str = "",
             utc: bool = False, library_since: float | None = None, now: float | None = None) -> dict:
    """``recordings``: everything in the chosen scope, of any time - the period before and "heard for the first time" need it.
    ``days``: 1 = the last 24 hours, n = today and the n-1 days before, 0 = everything; ``day`` ("2026-12-26") wins over it,
    and ``since_day``/``until_day`` (inclusive YYYY-MM-DD bounds) give a custom range."""
    now = time.time() if now is None else now
    now_dt = datetime.fromtimestamp(now, timezone.utc).replace(tzinfo=None) if utc else datetime.fromtimestamp(now)
    until = now + 1
    start_d: date | None = None
    end_d: date | None = None
    if day:
        start = datetime.combine(date.fromisoformat(day), datetime.min.time())
        since, until = _ts(start, utc), min(until, _ts(start + timedelta(days=1), utc))
        length = 86400.0
    elif since_day or until_day:
        start_d = date.fromisoformat(since_day) if since_day else None
        end_d = date.fromisoformat(until_day) if until_day else now_dt.date()
        if start_d is not None and start_d > end_d:
            start_d, end_d = end_d, start_d
        since = _ts(datetime.combine(start_d, datetime.min.time()), utc) if start_d is not None else None
        until = min(until, _ts(datetime.combine(end_d + timedelta(days=1), datetime.min.time()), utc))
        length = max(0.0, until - since) if since is not None else None
    elif days == 1:
        since = _ts(now_dt.replace(minute=0, second=0, microsecond=0), utc) - 23 * 3600
        length = 86400.0
    elif days > 1:
        since = _ts(datetime.combine(now_dt.date() - timedelta(days=days - 1), datetime.min.time()), utc)
        length = days * 86400.0
    else:
        since = length = None
    # The same stretch of time before: a day that has only begun is compared with the same part of the earlier one.
    before = (since - length, until - length) if since is not None and length and library_since is not None and library_since <= since - length else None

    hourly = bool(day) or days == 1 or (start_d is not None and end_d is not None and start_d == end_d)
    slots: dict[object, list[float]] = {}
    heat = [[0] * 24 for _ in range(7)]
    freqs: dict[int, dict] = {}
    first: dict[int, float] = {}
    prev: dict[int, list[float]] = {}
    first_dt = last_dt = None
    q_sum = q_n = 0.0
    for r in with_breaks(recordings):
        ts, hz = r.dt_utc.timestamp(), r.freq_hz
        if ts < first.get(hz, float("inf")):
            first[hz] = ts
        if ts >= until:
            continue
        dur = r.quality.duration_sec if r.quality is not None else 0.0
        if since is not None and ts < since:
            if before is not None and before[0] <= ts < before[1]:
                p = prev.setdefault(hz, [0, 0.0])
                p[0] += 1
                p[1] += dur
            continue
        dt = r.dt_utc if utc else r.dt_local
        if first_dt is None or dt < first_dt:
            first_dt = dt
        if last_dt is None or dt > last_dt:
            last_dt = dt
        heat[dt.weekday()][dt.hour] += 1
        slot = slots.setdefault((dt.toordinal(), dt.hour) if hourly else dt.toordinal(), [0, 0.0])
        slot[0] += 1
        slot[1] += dur
        f = freqs.get(hz)
        if f is None:
            f = freqs[hz] = {"count": 0, "duration": 0.0, "last": dt, "q": 0.0, "qn": 0}
        f["count"] += 1
        f["duration"] += dur
        if dt > f["last"]:
            f["last"] = dt
        if r.quality is not None and r.quality.readable:
            f["q"] += r.quality.quality_score
            f["qn"] += 1
            q_sum += r.quality.quality_score
            q_n += 1

    unit, timeline = "hour", []
    from_day = to_day = None
    if hourly:
        t = since
        end_h = (since + 86400) if (day or (start_d is not None and end_d is not None and start_d == end_d)) else until
        while t < end_h:
            d = datetime.fromtimestamp(t, timezone.utc) if utc else datetime.fromtimestamp(t)
            timeline.append([f"{d:%Y-%m-%dT%H}", *slots.get((d.toordinal(), d.hour), (0, 0.0))])
            t += 3600
    elif first_dt is not None:
        if start_d is not None:
            from_day = start_d.toordinal()
        elif since is None:
            from_day = first_dt.toordinal()
        else:
            from_day = (now_dt.date() - timedelta(days=days - 1)).toordinal()
        if end_d is not None:
            to_day = max(from_day, min(now_dt.toordinal(), end_d.toordinal()))
        else:
            to_day = max(now_dt.toordinal(), last_dt.toordinal())
        unit = "day" if to_day - from_day < _MAX_DAY_BARS else "week"
        step = 1 if unit == "day" else 7
        for o in range(from_day if step == 1 else from_day - date.fromordinal(from_day).weekday(), to_day + 1, step):
            group = [slots.get(o + i, (0, 0.0)) for i in range(step)]
            timeline.append([date.fromordinal(o).isoformat(), sum(g[0] for g in group), sum(g[1] for g in group)])

    # How many times each hour of the week occurred: 30 days have five of some weekdays and four of others.
    hours = [[0] * 24 for _ in range(7)]
    if from_day is not None:
        for o in range(from_day, to_day + 1):
            row = hours[date.fromordinal(o).weekday()]
            for hour in range(24 if o < now_dt.toordinal() else now_dt.hour + 1):
                row[hour] += 1

    known = since is not None and library_since is not None and library_since < since
    frequencies = sorted((
        {"freq_hz": hz, "count": f["count"], "prev": int(prev.get(hz, (0,))[0]) if before else None, "new": known and first[hz] >= since,
         "quality": round(f["q"] / f["qn"], 1) if f["qn"] else 0.0, "duration": f["duration"], "last": f["last"].isoformat()}
        for hz, f in freqs.items()), key=lambda f: -f["count"])
    return {
        "summary": {
            "count": sum(f["count"] for f in frequencies),
            "duration": sum(f["duration"] for f in frequencies),
            "from": first_dt.isoformat() if first_dt else None,
            "to": last_dt.isoformat() if last_dt else None,
            "quality": round(q_sum / q_n, 1) if q_n else 0.0,
            "frequencies": len(frequencies),
            "new": sum(f["new"] for f in frequencies),
            "busiest_hz": frequencies[0]["freq_hz"] if frequencies else None,
            "prev": {"count": int(sum(p[0] for p in prev.values())), "duration": sum(p[1] for p in prev.values()), "frequencies": len(prev)} if before else None,
        },
        "unit": unit,
        "timeline": timeline,
        "heat": None if hourly else [[[n, hours[w][hr]] for hr, n in enumerate(row)] for w, row in enumerate(heat)],
        "frequencies": frequencies,
    }
