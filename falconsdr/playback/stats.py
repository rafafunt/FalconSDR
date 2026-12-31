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


def period_bounds(
    *,
    days: int = 0,
    day: str = "",
    since_day: str = "",
    until_day: str = "",
    utc: bool = False,
    library_since: float | None = None,
    now: float | None = None,
) -> tuple[float | None, float, tuple[float, float] | None, date | None, date | None, datetime]:
    """Computes (since, until, before, start_d, end_d, now_dt) for a statistics period."""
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
    before = (
        (since - length, until - length)
        if since is not None and length and library_since is not None and library_since <= since - length
        else None
    )
    return since, until, before, start_d, end_d, now_dt


def overview(
    recordings: Iterable[Recording],
    *,
    days: int = 0,
    day: str = "",
    since_day: str = "",
    until_day: str = "",
    utc: bool = False,
    library_since: float | None = None,
    now: float | None = None,
    first_by_freq: dict[int, float] | None = None,
) -> dict:
    """``recordings``: everything in the chosen scope (or the time-bounded slice when ``first_by_freq`` is provided).
    ``days``: 1 = the last 24 hours, n = today and the n-1 days before, 0 = everything; ``day`` ("2026-12-26") wins over it,
    and ``since_day``/``until_day`` (inclusive YYYY-MM-DD bounds) give a custom range."""
    since, until, before, start_d, end_d, now_dt = period_bounds(
        days=days, day=day, since_day=since_day, until_day=until_day,
        utc=utc, library_since=library_since, now=now,
    )

    hourly = bool(day) or days == 1 or (start_d is not None and end_d is not None and start_d == end_d)
    slots: dict[object, list[float]] = {}
    heat = [[0] * 24 for _ in range(7)]
    freqs: dict[int, list] = {}  # hz -> [count, duration, last_ts, last_dt, q_sum, q_n]
    first: dict[int, float] = dict(first_by_freq) if first_by_freq is not None else {}
    prev: dict[int, list[float]] = {}
    first_ts = float("inf")
    last_ts = float("-inf")
    first_dt = last_dt = None
    q_sum = 0.0
    q_n = 0
    before_lo = before[0] if before is not None else 0.0
    before_hi = before[1] if before is not None else 0.0
    has_before = before is not None
    has_since = since is not None
    since_val = since if since is not None else 0.0
    inf = float("inf")

    for r in with_breaks(recordings):
        ts = r.ts
        hz = r.freq_hz
        if ts < first.get(hz, inf):
            first[hz] = ts
        if ts >= until:
            continue
        qm = r.quality
        dur = qm.duration_sec if qm is not None else 0.0
        if has_since and ts < since_val:
            if has_before and before_lo <= ts < before_hi:
                p = prev.get(hz)
                if p is None:
                    prev[hz] = [1, dur]
                else:
                    p[0] += 1
                    p[1] += dur
            continue
        dt = r.dt_utc if utc else r.dt_local
        if ts < first_ts:
            first_ts = ts
            first_dt = dt
        if ts > last_ts:
            last_ts = ts
            last_dt = dt
        heat[dt.weekday()][dt.hour] += 1
        skey = (dt.toordinal(), dt.hour) if hourly else dt.toordinal()
        slot = slots.get(skey)
        if slot is None:
            slots[skey] = [1, dur]
        else:
            slot[0] += 1
            slot[1] += dur
        f = freqs.get(hz)
        if f is None:
            freqs[hz] = f = [1, dur, ts, dt, 0.0, 0]
        else:
            f[0] += 1
            f[1] += dur
            if ts > f[2]:
                f[2] = ts
                f[3] = dt
        if qm is not None and qm.readable:
            qs = qm.quality_score
            f[4] += qs
            f[5] += 1
            q_sum += qs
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
        {
            "freq_hz": hz,
            "count": f[0],
            "prev": int(prev.get(hz, (0,))[0]) if before else None,
            "new": known and first[hz] >= since,
            "quality": round(f[4] / f[5], 1) if f[5] else 0.0,
            "duration": f[1],
            "last": f[3].isoformat(),
        }
        for hz, f in freqs.items()
    ), key=lambda f: -f["count"])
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
            "prev": {
                "count": int(sum(p[0] for p in prev.values())),
                "duration": sum(p[1] for p in prev.values()),
                "frequencies": len(prev),
            } if before else None,
        },
        "unit": unit,
        "timeline": timeline,
        "heat": None if hourly else [[[n, hours[w][hr]] for hr, n in enumerate(row)] for w, row in enumerate(heat)],
        "frequencies": frequencies,
    }
