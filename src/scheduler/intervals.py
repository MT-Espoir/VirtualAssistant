"""Half-open UTC TimeInterval algebra (union, intersect, subtract, clip)."""

from datetime import datetime
from typing import Iterable, List, Optional

from scheduler.models import DEFAULT_TZ, TimeInterval, ensure_aware_utc


def _merge_source(a: Optional[object], b: Optional[object]) -> Optional[object]:
    if a == b:
        return a
    if a is None:
        return b
    if b is None:
        return a
    return None


def union_intervals(intervals: Iterable[TimeInterval]) -> List[TimeInterval]:
    """Return sorted, disjoint, non-empty half-open intervals covering the union."""
    valid = [iv for iv in intervals if not iv.is_empty]
    if not valid:
        return []
    valid.sort(key=lambda iv: (iv.start, iv.end))

    merged: List[TimeInterval] = [valid[0]]
    for curr in valid[1:]:
        prev = merged[-1]
        if curr.start <= prev.end:
            new_end = max(prev.end, curr.end)
            new_source = prev.source if prev.source == curr.source else None
            merged[-1] = TimeInterval(start=prev.start, end=new_end, source=new_source)
        else:
            merged.append(curr)
    return merged


def intersect_intervals(
    a: Iterable[TimeInterval],
    b: Iterable[TimeInterval],
) -> List[TimeInterval]:
    """Return sorted, disjoint half-open intervals in the intersection of `a` and `b`."""
    ua = union_intervals(a)
    ub = union_intervals(b)
    if not ua or not ub:
        return []

    out: List[TimeInterval] = []
    i = 0
    j = 0
    while i < len(ua) and j < len(ub):
        ia = ua[i]
        ib = ub[j]
        s = max(ia.start, ib.start)
        e = min(ia.end, ib.end)
        if s < e:
            out.append(
                TimeInterval(
                    start=s,
                    end=e,
                    source=_merge_source(ia.source, ib.source),
                )
            )
        if ia.end <= ib.end:
            i += 1
        else:
            j += 1
    return out


def subtract_intervals(
    base: Iterable[TimeInterval],
    cut: Iterable[TimeInterval],
) -> List[TimeInterval]:
    """Return sorted, disjoint half-open intervals representing `base \\ cut`."""
    ubase = union_intervals(base)
    if not ubase:
        return []
    ucut = union_intervals(cut)
    if not ucut:
        return ubase

    out: List[TimeInterval] = []
    j = 0
    n_cut = len(ucut)
    for iv in ubase:
        cursor = iv.start
        while j < n_cut and ucut[j].end <= cursor:
            j += 1
        k = j
        while k < n_cut and ucut[k].start < iv.end:
            c = ucut[k]
            if c.start > cursor:
                out.append(TimeInterval(start=cursor, end=c.start, source=iv.source))
            if c.end > cursor:
                cursor = c.end
            if cursor >= iv.end:
                break
            k += 1
        if cursor < iv.end:
            out.append(TimeInterval(start=cursor, end=iv.end, source=iv.source))
    return out


def clip_intervals(
    intervals: Iterable[TimeInterval],
    start: datetime,
    end: datetime,
    *,
    default_tz: str = DEFAULT_TZ,
) -> List[TimeInterval]:
    """Clip intervals to half-open `[start, end)` in UTC, preserving source."""
    bound_start = ensure_aware_utc(start, default_tz=default_tz)
    bound_end = ensure_aware_utc(end, default_tz=default_tz)
    if bound_end <= bound_start:
        return []

    clipped: List[TimeInterval] = []
    for iv in intervals:
        if iv.is_empty:
            continue
        s = max(iv.start, bound_start)
        e = min(iv.end, bound_end)
        if s < e:
            clipped.append(TimeInterval(start=s, end=e, source=iv.source))
    clipped.sort(key=lambda iv: (iv.start, iv.end))
    return clipped
