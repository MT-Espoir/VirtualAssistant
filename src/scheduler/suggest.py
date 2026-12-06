"""Context-aware slot suggester with tiered filtering, scoring, and NMS diversity."""

import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union
from zoneinfo import ZoneInfo

from scheduler.conflicts import evaluate_interval
from scheduler.models import (
    DEFAULT_TZ,
    ConflictDetail,
    ItemOccurrence,
    RoutineWindow,
    SchedulerConfig,
    SlotCandidate,
    SuggestResult,
    TimeInterval,
    ensure_aware_utc,
    format_utc,
    parse_utc,
)
from scheduler.policy import PolicyEngine
from scheduler.store import SchedulerStore

ConnOrStore = Union[sqlite3.Connection, SchedulerStore]


def _to_utc(value: Union[datetime, str]) -> datetime:
    if isinstance(value, datetime):
        return ensure_aware_utc(value)
    return parse_utc(value)


def _to_local_date(value: Union[date, datetime, str], tz: ZoneInfo) -> date:
    if isinstance(value, datetime):
        dt = value.astimezone(tz) if value.tzinfo is not None else value.replace(tzinfo=tz)
        return dt.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip()[:10])


def _format_warning_reason(conflicts: Sequence[ConflictDetail]) -> str:
    parts: List[str] = []
    seen: set[Tuple[str, str]] = set()
    for c in conflicts:
        key = (c.blocker_type, c.blocker_title)
        if key in seen:
            continue
        seen.add(key)
        if c.blocker_type == "ROUTINE":
            parts.append(f"trong {c.blocker_title}")
        else:
            parts.append(f"giao với {c.blocker_title}")
    return "; ".join(parts)


def _routine_match_score(
    start_utc: datetime,
    end_utc: datetime,
    duration_min: float,
    context_tag: str,
    routine_windows: Sequence[RoutineWindow],
    config: SchedulerConfig,
    union_fn: Any,
) -> float:
    if duration_min <= 0:
        return 0.0
    preferred_tags = config.preferred_context_routines.get(context_tag, (context_tag,))
    total = 0.0
    for idx, tag in enumerate(preferred_tags):
        tag_weight = max(0.5, 1.0 - 0.15 * idx)
        overlaps = [
            TimeInterval(max(start_utc, rw.start_utc), min(end_utc, rw.end_utc))
            for rw in routine_windows
            if rw.context_tag == tag and rw.start_utc < end_utc and start_utc < rw.end_utc
        ]
        if not overlaps:
            continue
        merged = union_fn(overlaps)
        covered_min = sum(iv.duration_min for iv in merged)
        total += (covered_min / duration_min) * tag_weight
    return min(1.0, total)


def _buffer_score(
    start_utc: datetime,
    end_utc: datetime,
    occurrences: Sequence[ItemOccurrence],
) -> float:
    buf_before = 60.0
    buf_after = 60.0

    prev_ends = [o.end_utc for o in occurrences if o.end_utc <= start_utc]
    if prev_ends:
        buf_before = min(60.0, (start_utc - max(prev_ends)).total_seconds() / 60.0)

    next_starts = [o.start_utc for o in occurrences if o.start_utc >= end_utc]
    if next_starts:
        buf_after = min(60.0, (min(next_starts) - end_utc).total_seconds() / 60.0)

    for occ in occurrences:
        if occ.start_utc < end_utc and start_utc < occ.end_utc:
            if occ.start_utc <= start_utc < occ.end_utc:
                buf_before = 0.0
            if occ.start_utc < end_utc <= occ.end_utc:
                buf_after = 0.0

    return (buf_before + buf_after) / 120.0


def _score_candidate(
    *,
    start_utc: datetime,
    end_utc: datetime,
    duration_min: int,
    tier: int,
    ref_utc: datetime,
    context_tag: str,
    occurrences: Sequence[ItemOccurrence],
    routine_windows: Sequence[RoutineWindow],
    day_density: float,
    deadline_utc: Optional[datetime],
    config: SchedulerConfig,
    union_fn: Any,
) -> float:
    weights = config.weights
    w1 = float(weights.get("w1_proximity", 3.0))
    w2 = float(weights.get("w2_routine_match", 2.0))
    w3 = float(weights.get("w3_buffer", 1.0))
    w4 = float(weights.get("w4_density_deadline", 1.5))
    w5 = float(weights.get("w5_warn_penalty", 10.0))

    dist_hours = abs((start_utc - ref_utc).total_seconds()) / 3600.0
    proximity = 1.0 / (1.0 + dist_hours / 6.0)

    routine_match = _routine_match_score(
        start_utc,
        end_utc,
        float(duration_min),
        context_tag,
        routine_windows,
        config,
        union_fn,
    )

    buffer_val = _buffer_score(start_utc, end_utc, occurrences)

    if deadline_utc is not None:
        slack_hours = max(0.0, (deadline_utc - end_utc).total_seconds() / 3600.0)
        deadline_pressure = 1.0 / (1.0 + slack_hours / 12.0)
        density_deadline = 0.5 * day_density + 0.5 * deadline_pressure
    else:
        density_deadline = day_density

    warn_flag = 1.0 if tier == 2 else 0.0

    return (
        w1 * proximity
        + w2 * routine_match
        + w3 * buffer_val
        - w4 * density_deadline
        - w5 * warn_flag
    )


def _nms_select(
    candidates: Iterable[SlotCandidate],
    target_count: int,
    overlap_threshold: float,
    *,
    seed: Sequence[SlotCandidate] = (),
) -> List[SlotCandidate]:
    selected: List[SlotCandidate] = list(seed)
    if len(selected) >= target_count:
        return selected[:target_count]

    ordered = sorted(candidates, key=lambda c: (-c.score, c.start_utc))
    for cand in ordered:
        cand_sec = (cand.end_utc - cand.start_utc).total_seconds()
        overlaps_too_much = False
        for existing in selected:
            overlap_sec = max(
                0.0,
                (min(cand.end_utc, existing.end_utc) - max(cand.start_utc, existing.start_utc)).total_seconds(),
            )
            ratio = (overlap_sec / cand_sec) if cand_sec > 0 else 0.0
            if ratio > overlap_threshold + 1e-9:
                overlaps_too_much = True
                break
        if not overlaps_too_much:
            selected.append(cand)
            if len(selected) >= target_count:
                break
    return selected


def _generate_day_starts(
    *,
    day_start_utc: datetime,
    win_start: datetime,
    win_end: datetime,
    dur: timedelta,
    step_min: int,
    occurrences: Sequence[ItemOccurrence],
    routine_windows: Sequence[RoutineWindow],
    pref_start: Optional[datetime],
    day_d: date,
    tz: ZoneInfo,
    union_fn: Any,
    subtract_fn: Any,
) -> List[datetime]:
    max_start = win_end - dur
    if max_start < win_start:
        return []

    starts: set[datetime] = set()

    # Grid points aligned to local midnight.
    step = timedelta(minutes=max(1, step_min))
    if day_start_utc < win_start:
        offset_sec = (win_start - day_start_utc).total_seconds()
        step_sec = step.total_seconds()
        steps_ahead = int(-(-offset_sec // step_sec))  # ceiling division
        cursor = day_start_utc + steps_ahead * step
    else:
        cursor = day_start_utc

    while cursor <= max_start:
        if cursor >= win_start:
            starts.add(cursor)
        cursor += step

    # Boundary anchors.
    starts.add(win_start)
    starts.add(max_start)

    # Preferred start anchor (exact and same local time-of-day on overflow days).
    if pref_start is not None:
        if win_start <= pref_start <= max_start:
            starts.add(pref_start)
        pref_local = pref_start.astimezone(tz)
        projected = datetime(
            day_d.year,
            day_d.month,
            day_d.day,
            pref_local.hour,
            pref_local.minute,
            pref_local.second,
            tzinfo=tz,
        ).astimezone(timezone.utc)
        if win_start <= projected <= max_start:
            starts.add(projected)

    # Gap edges from occupied items.
    busy = union_fn([TimeInterval(o.start_utc, o.end_utc) for o in occurrences])
    gaps = subtract_fn([TimeInterval(win_start, win_end)], busy)
    for gap in gaps:
        if gap.end - gap.start >= dur:
            starts.add(gap.start)
            starts.add(gap.end - dur)

    # Routine edge anchors (e.g. right after sleep ends or work ends).
    for rw in routine_windows:
        for edge in (rw.start_utc, rw.end_utc, rw.start_utc - dur, rw.end_utc - dur):
            if win_start <= edge <= max_start:
                starts.add(edge)

    return sorted(starts)


def _collect_movable_items(
    occurrences: Sequence[ItemOccurrence],
    horizon_start: datetime,
    horizon_end: datetime,
) -> List[Dict[str, Any]]:
    seen: set[Tuple[int, datetime, datetime]] = set()
    movable: List[Tuple[datetime, int, Dict[str, Any]]] = []
    for occ in occurrences:
        if occ.flexibility != "MOVABLE":
            continue
        if occ.end_utc <= horizon_start or occ.start_utc >= horizon_end:
            continue
        key = (occ.item_id, occ.start_utc, occ.end_utc)
        if key in seen:
            continue
        seen.add(key)
        movable.append(
            (
                occ.start_utc,
                occ.item_id,
                {
                    "item_id": occ.item_id,
                    "title": occ.title,
                    "context_tag": occ.context_tag,
                    "hardness": occ.hardness,
                    "flexibility": occ.flexibility,
                    "start_utc": format_utc(occ.start_utc),
                    "end_utc": format_utc(occ.end_utc),
                    "recurrence_id": occ.recurrence_id,
                },
            )
        )
    movable.sort(key=lambda entry: (entry[0], entry[1]))
    return [entry[2] for entry in movable]


def _build_relaxation_hints(
    *,
    duration_min: int,
    earliest: Optional[datetime],
    deadline: Optional[datetime],
    movable_items: Sequence[Dict[str, Any]],
) -> List[str]:
    hints: List[str] = []
    if earliest is not None and deadline is not None and deadline <= earliest:
        hints.append("Khoảng earliest_utc và deadline_utc không hợp lệ (deadline <= earliest).")
        return hints
    if movable_items:
        hints.append(
            f"Có {len(movable_items)} mục linh hoạt (MOVABLE) có thể dời để tạo khoảng trống."
        )
    if deadline is not None:
        hints.append("Nới lỏng deadline_utc hoặc mở rộng chân trời tìm kiếm.")
    if earliest is not None:
        hints.append("Cho phép thời điểm bắt đầu sớm hơn (nới earliest_utc).")
    if duration_min > 30:
        hints.append("Chia nhỏ công việc hoặc giảm thời lượng để vừa các khoảng trống ngắn hơn.")
    if not hints:
        hints.append("Mở rộng chân trời tìm kiếm (slot_horizon_days) hoặc kiểm tra lịch cố định/routine.")
    return hints


def suggest_slots(
    conn_or_store: ConnOrStore,
    *,
    duration_min: int,
    context_tag: str,
    preferred_date: Union[date, datetime, str],
    preferred_start_utc: Optional[Union[datetime, str]] = None,
    earliest_utc: Optional[Union[datetime, str]] = None,
    deadline_utc: Optional[Union[datetime, str]] = None,
    config: Optional[SchedulerConfig] = None,
    exclude_item_id: Optional[int] = None,
    count: int = 3,
    tz_name: str = DEFAULT_TZ,
) -> SuggestResult:
    """Suggest up to `count` diverse non-conflicting slots starting on `preferred_date`.

    Searches day D first, expanding through D+1..D+slot_horizon_days (clamped by
    `deadline_utc`) until `count` Tier 1 (OK) slots are found. Falls back to Tier 2
    (WARN) slots only when Tier 1 < count. Returns `no_slot=True` with relaxation
    hints and movable items when no valid candidates exist.
    """
    if duration_min <= 0:
        raise ValueError(f"duration_min must be positive, got {duration_min}")

    cfg = config if config is not None else SchedulerConfig(tz=tz_name)
    effective_tz = tz_name if tz_name != DEFAULT_TZ else cfg.tz
    tz = ZoneInfo(effective_tz)

    target_count = int(count if count is not None else cfg.default_slots_count)
    if target_count <= 0:
        return SuggestResult(slots=[], no_slot=False)

    pref_date = _to_local_date(preferred_date, tz)
    pref_start = _to_utc(preferred_start_utc) if preferred_start_utc is not None else None
    earliest = _to_utc(earliest_utc) if earliest_utc is not None else None
    deadline = _to_utc(deadline_utc) if deadline_utc is not None else None

    ref_utc = (
        pref_start
        if pref_start is not None
        else datetime(pref_date.year, pref_date.month, pref_date.day, 0, 0, tzinfo=tz).astimezone(
            timezone.utc
        )
    )

    from scheduler.expander import expand_window
    from scheduler.intervals import subtract_intervals, union_intervals

    policy = PolicyEngine(conn_or_store)
    dur = timedelta(minutes=int(duration_min))
    horizon_days = max(0, int(cfg.slot_horizon_days))

    first_day_start = datetime(
        pref_date.year, pref_date.month, pref_date.day, 0, 0, tzinfo=tz
    ).astimezone(timezone.utc)
    last_day = pref_date + timedelta(days=horizon_days)
    last_day_end = (
        datetime(last_day.year, last_day.month, last_day.day, 0, 0, tzinfo=tz) + timedelta(days=1)
    ).astimezone(timezone.utc)

    horizon_start = max(first_day_start, earliest) if earliest is not None else first_day_start
    horizon_end = min(last_day_end, deadline) if deadline is not None else last_day_end

    tier1_candidates: List[SlotCandidate] = []
    tier2_candidates: List[SlotCandidate] = []
    seen_occurrences: List[ItemOccurrence] = []

    if horizon_end > horizon_start:
        for offset in range(horizon_days + 1):
            day_d = pref_date + timedelta(days=offset)
            day_start_utc = datetime(
                day_d.year, day_d.month, day_d.day, 0, 0, tzinfo=tz
            ).astimezone(timezone.utc)
            day_end_utc = (
                datetime(day_d.year, day_d.month, day_d.day, 0, 0, tzinfo=tz) + timedelta(days=1)
            ).astimezone(timezone.utc)

            if deadline is not None and day_start_utc >= deadline:
                break

            win_start = max(day_start_utc, earliest) if earliest is not None else day_start_utc
            win_end = min(day_end_utc, deadline) if deadline is not None else day_end_utc

            item_occurrences, routine_windows = expand_window(
                conn_or_store, day_start_utc, day_end_utc
            )
            active_occurrences = [
                occ
                for occ in item_occurrences
                if exclude_item_id is None or occ.item_id != exclude_item_id
            ]
            seen_occurrences.extend(active_occurrences)

            if win_end - win_start < dur:
                continue

            busy_merged = union_intervals(
                [TimeInterval(o.start_utc, o.end_utc) for o in active_occurrences]
            )
            busy_min = sum(iv.duration_min for iv in busy_merged)
            day_density = min(1.0, busy_min / 480.0)

            candidate_starts = _generate_day_starts(
                day_start_utc=day_start_utc,
                win_start=win_start,
                win_end=win_end,
                dur=dur,
                step_min=cfg.grid_step_min,
                occurrences=active_occurrences,
                routine_windows=routine_windows,
                pref_start=pref_start,
                day_d=day_d,
                tz=tz,
                union_fn=union_intervals,
                subtract_fn=subtract_intervals,
            )

            for cand_start in candidate_starts:
                cand_end = cand_start + dur
                report = evaluate_interval(
                    cand_start,
                    cand_end,
                    context_tag,
                    active_occurrences,
                    routine_windows,
                    policy,
                    exclude_item_id=exclude_item_id,
                )
                if report.status == "CONFLICT":
                    continue

                tier = 1 if report.status == "OK" else 2
                score = _score_candidate(
                    start_utc=cand_start,
                    end_utc=cand_end,
                    duration_min=duration_min,
                    tier=tier,
                    ref_utc=ref_utc,
                    context_tag=context_tag,
                    occurrences=active_occurrences,
                    routine_windows=routine_windows,
                    day_density=day_density,
                    deadline_utc=deadline,
                    config=cfg,
                    union_fn=union_intervals,
                )
                if tier == 1:
                    tier1_candidates.append(
                        SlotCandidate(
                            start_utc=cand_start,
                            end_utc=cand_end,
                            tier=1,
                            score=score,
                            warning_reason=None,
                            conflicts=(),
                        )
                    )
                else:
                    tier2_candidates.append(
                        SlotCandidate(
                            start_utc=cand_start,
                            end_utc=cand_end,
                            tier=2,
                            score=score,
                            warning_reason=_format_warning_reason(report.conflicts),
                            conflicts=tuple(report.conflicts),
                        )
                    )

            tier1_selected = _nms_select(
                tier1_candidates, target_count, cfg.nms_overlap_threshold
            )
            if len(tier1_selected) >= target_count:
                return SuggestResult(slots=tier1_selected[:target_count], no_slot=False)

    tier1_selected = _nms_select(tier1_candidates, target_count, cfg.nms_overlap_threshold)
    if len(tier1_selected) >= target_count:
        return SuggestResult(slots=tier1_selected[:target_count], no_slot=False)

    selected = _nms_select(
        tier2_candidates,
        target_count,
        cfg.nms_overlap_threshold,
        seed=tier1_selected,
    )
    if selected:
        return SuggestResult(slots=selected, no_slot=False)

    movable_items = _collect_movable_items(seen_occurrences, horizon_start, horizon_end)
    hints = _build_relaxation_hints(
        duration_min=duration_min,
        earliest=earliest,
        deadline=deadline,
        movable_items=movable_items,
    )
    return SuggestResult(
        slots=[],
        no_slot=True,
        relaxation_hints=hints,
        movable_items=movable_items,
    )
