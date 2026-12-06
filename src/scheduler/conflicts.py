"""Context-aware conflict detection over half-open UTC intervals."""

import sqlite3
from datetime import datetime, timedelta
from typing import Iterable, List, Optional, Union

from scheduler.models import (
    SEVERITY_RANK,
    ConflictDetail,
    ConflictReport,
    ItemOccurrence,
    RoutineWindow,
    ensure_aware_utc,
    parse_utc,
)
from scheduler.policy import PolicyEngine
from scheduler.store import SchedulerStore

ConnOrStore = Union[sqlite3.Connection, SchedulerStore]
_RANK_TO_STATUS = {rank: status for status, rank in SEVERITY_RANK.items()}


def _to_utc(value: Union[datetime, str]) -> datetime:
    if isinstance(value, datetime):
        return ensure_aware_utc(value)
    return parse_utc(value)


def evaluate_interval(
    start_utc: Union[datetime, str],
    end_utc: Union[datetime, str],
    task_context: str,
    item_occurrences: Iterable[ItemOccurrence],
    routine_windows: Iterable[RoutineWindow],
    policy: PolicyEngine,
    *,
    exclude_item_id: Optional[int] = None,
) -> ConflictReport:
    """Evaluate conflicts for [start_utc, end_utc) against pre-expanded occurrences and routines.

    Uses half-open [start, end) overlap (adjacent intervals do not conflict).
    Aggregates severity by max(CONFLICT > WARN > OK) and returns the blockers
    responsible for that highest non-OK severity in deterministic order.
    """
    s = _to_utc(start_utc)
    e = _to_utc(end_utc)
    if e <= s:
        return ConflictReport(status="OK", conflicts=[])

    details: List[ConflictDetail] = []

    for occ in item_occurrences:
        if exclude_item_id is not None and occ.item_id == exclude_item_id:
            continue
        occ_s = _to_utc(occ.start_utc)
        occ_e = _to_utc(occ.end_utc)
        if occ_e <= occ_s or not (s < occ_e and occ_s < e):
            continue
        blocker_type = "ITEM_STRICT" if str(occ.hardness).upper() == "STRICT" else "ITEM_SOFT"
        sev = policy.severity_for(task_context, blocker_type, occ.context_tag)
        details.append(
            ConflictDetail(
                blocker_type=blocker_type,
                blocker_id=occ.item_id,
                blocker_title=occ.title,
                blocker_context=occ.context_tag,
                severity=sev,
                start_utc=occ_s,
                end_utc=occ_e,
            )
        )

    for rw in routine_windows:
        rw_s = _to_utc(rw.start_utc)
        rw_e = _to_utc(rw.end_utc)
        if rw_e <= rw_s or not (s < rw_e and rw_s < e):
            continue
        sev = policy.severity_for(task_context, "ROUTINE", rw.context_tag)
        details.append(
            ConflictDetail(
                blocker_type="ROUTINE",
                blocker_id=rw.routine_id,
                blocker_title=rw.title,
                blocker_context=rw.context_tag,
                severity=sev,
                start_utc=rw_s,
                end_utc=rw_e,
            )
        )

    if not details:
        return ConflictReport(status="OK", conflicts=[])

    max_rank = max(SEVERITY_RANK.get(d.severity, 1) for d in details)
    max_status = _RANK_TO_STATUS.get(max_rank, "WARN")
    if max_status == "OK":
        return ConflictReport(status="OK", conflicts=[])

    causing = sorted(
        (d for d in details if d.severity == max_status),
        key=lambda d: (d.start_utc, d.end_utc, d.blocker_type, d.blocker_id or 0, d.blocker_title),
    )
    return ConflictReport(status=max_status, conflicts=causing)


def check_conflicts(
    conn_or_store: ConnOrStore,
    start_utc: Union[datetime, str],
    end_utc: Union[datetime, str],
    task_context: str,
    *,
    exclude_item_id: Optional[int] = None,
    policy: Optional[PolicyEngine] = None,
) -> ConflictReport:
    """Expand scheduled items and routines covering [start_utc, end_utc) and return a ConflictReport."""
    s = _to_utc(start_utc)
    e = _to_utc(end_utc)
    if e <= s:
        return ConflictReport(status="OK", conflicts=[])

    from scheduler.expander import expand_window

    active_policy = policy if policy is not None else PolicyEngine(conn_or_store)
    # Pad the expansion window by 1 day on each side so blockers spanning beyond
    # [s, e) retain their full occupied bounds (e.g., item + travel time) in ConflictDetail.
    pad = timedelta(days=1)
    item_occurrences, routine_windows = expand_window(conn_or_store, s - pad, e + pad)
    return evaluate_interval(
        s,
        e,
        task_context,
        item_occurrences,
        routine_windows,
        active_policy,
        exclude_item_id=exclude_item_id,
    )
