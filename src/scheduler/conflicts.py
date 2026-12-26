"""Context-aware conflict detection over half-open UTC intervals."""

import sqlite3
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union
from zoneinfo import ZoneInfo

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


def _resolve_target_date(raw_args: Dict[str, Any], tz: ZoneInfo) -> date:
    now_local = datetime.now(tz)
    d = (raw_args or {}).get("date")
    if d is None:
        return now_local.date()
    try:
        from scheduler.llm_adapter import _normalize_date_arg
        from scheduler.resolver import resolve_date
        norm_d = _normalize_date_arg(d)
        if isinstance(norm_d, dict):
            resolved, _ = resolve_date(norm_d, now=now_local, tz_name=tz.key)
            return resolved
    except Exception:
        pass
    if isinstance(d, dict):
        if d.get("type") == "absolute" and d.get("iso"):
            try:
                return date.fromisoformat(str(d["iso"]))
            except ValueError:
                pass
        if d.get("type") == "day_offset" and d.get("n") is not None:
            try:
                return now_local.date() + timedelta(days=int(d["n"]))
            except (TypeError, ValueError):
                pass
    return now_local.date()


def _requested_window_local(
    raw_args: Dict[str, Any], target_d: date, tz: ZoneInfo
) -> Tuple[Optional[datetime], Optional[datetime]]:
    t = (raw_args or {}).get("time")
    if t is not None and not isinstance(t, dict):
        try:
            from scheduler.llm_adapter import _normalize_time_arg
            t = _normalize_time_arg(t)
        except Exception:
            pass
    if not isinstance(t, dict) or t.get("hh") is None:
        return None, None
    try:
        hh, mm = int(t["hh"]), int(t.get("mm") or 0)
        start = datetime(target_d.year, target_d.month, target_d.day, hh % 24, mm % 60, tzinfo=tz)
        dur = max(15, int((raw_args or {}).get("duration_min") or 30))
        return start, start + timedelta(minutes=dur)
    except (TypeError, ValueError):
        return None, None


def collect_nearby_events(
    core: Any, raw_args: Dict[str, Any], *, mcp: Any = None, window_min: int = 60
) -> Tuple[List[Dict[str, Any]], List[str], bool]:
    """Collect local + Google Calendar events near requested date/time for soft-risk review."""
    if core is None:
        return [], [], False
    from scheduler.calendar_sources import fetch_google_calendar_safe
    from scheduler.expander import expand_window

    tz_name = core.config.tz if getattr(core, "config", None) else "Asia/Ho_Chi_Minh"
    tz = ZoneInfo(tz_name)
    target_d = _resolve_target_date(raw_args, tz)
    day_start = datetime(target_d.year, target_d.month, target_d.day, 0, 0, tzinfo=tz)
    day_end = day_start + timedelta(days=1)
    req_s, req_e = _requested_window_local(raw_args, target_d, tz)
    pad = timedelta(minutes=max(15, int(window_min)))

    occs, _ = expand_window(core.store, day_start, day_end)
    all_items = core.list_items() if callable(getattr(core, "list_items", None)) else ()
    items_by_id = {it.id: it for it in all_items if it.id is not None}
    events: List[Dict[str, Any]] = []
    allowed_times: List[str] = []
    if req_s is not None and req_e is not None:
        allowed_times.extend((req_s.strftime("%H:%M"), req_e.strftime("%H:%M")))

    for occ in occs:
        s_loc = _to_utc(occ.start_utc).astimezone(tz)
        e_loc = _to_utc(occ.end_utc).astimezone(tz)
        if req_s is not None and req_e is not None:
            if e_loc < req_s - pad or s_loc > req_e + pad:
                continue
        src_item = items_by_id.get(occ.item_id)
        tb = int(getattr(src_item, "travel_before_min", 0) or 0) if src_item is not None else 0
        ta = int(getattr(src_item, "travel_after_min", 0) or 0) if src_item is not None else 0
        act_s = s_loc + timedelta(minutes=tb) if (tb > 0 and s_loc + timedelta(minutes=tb) < e_loc) else s_loc
        act_e = e_loc - timedelta(minutes=ta) if (ta > 0 and e_loc - timedelta(minutes=ta) > act_s) else e_loc
        s_str, e_str = act_s.strftime("%H:%M"), act_e.strftime("%H:%M")
        allowed_times.extend((s_str, e_str, s_loc.strftime("%H:%M"), e_loc.strftime("%H:%M")))
        entry = {
            "title": occ.title,
            "start": s_str,
            "end": e_str,
            "context": occ.context_tag,
            "source": "local",
        }
        if tb > 0:
            entry["travel_before_min"] = tb
        if ta > 0:
            entry["travel_after_min"] = ta
        events.append(entry)

    has_untrusted = False
    if mcp is not None:
        gcal = fetch_google_calendar_safe(mcp, tz_name=tz_name, target_date=target_d, include_upcoming=False)
        if gcal.clock_times:
            allowed_times.extend(gcal.clock_times)
        for ev in (gcal.events or ()):
            has_untrusted = True
            s_dt = ev.get("start_local") or ev.get("start")
            e_dt = ev.get("end_local") or ev.get("end")
            s_str = s_dt.astimezone(tz).strftime("%H:%M") if isinstance(s_dt, datetime) else str(ev.get("time_label") or "")
            e_str = e_dt.astimezone(tz).strftime("%H:%M") if isinstance(e_dt, datetime) else ""
            if s_str:
                allowed_times.append(s_str)
            if e_str:
                allowed_times.append(e_str)
            events.append({
                "title": str(ev.get("title") or "(Google Calendar)"),
                "start": s_str,
                "end": e_str,
                "source": "google_calendar",
            })

    events.sort(key=lambda x: (x.get("start") or "", x.get("title") or ""))
    return events, allowed_times, has_untrusted


def format_nearby_confirm_warning(
    core: Any, raw_args: Dict[str, Any], *, mcp: Any = None, buffer_min: int = 30
) -> str:
    """Return a concise deterministic soft-risk warning when mutating schedule near another event."""
    if core is None or (raw_args or {}).get("intent") not in ("add_event", "add_task"):
        return ""
    tz_name = core.config.tz if getattr(core, "config", None) else "Asia/Ho_Chi_Minh"
    tz = ZoneInfo(tz_name)
    target_d = _resolve_target_date(raw_args, tz)
    req_s, req_e = _requested_window_local(raw_args, target_d, tz)
    if req_s is None or req_e is None:
        return ""
    try:
        events, _, _ = collect_nearby_events(core, raw_args, mcp=mcp, window_min=max(buffer_min, 60))
    except Exception:
        return ""
    for ev in events:
        if not ev.get("start"):
            continue
        try:
            eh, em = (int(x) for x in ev["start"].split(":")[:2])
            ev_s = datetime(target_d.year, target_d.month, target_d.day, eh, em, tzinfo=tz)
        except (ValueError, TypeError):
            continue
        gap_after = int((ev_s - req_e).total_seconds() // 60)
        tb = int(ev.get("travel_before_min") or 0)
        if 0 <= gap_after <= max(buffer_min, tb):
            prep = f", cần {tb} phút di chuyển/chuẩn bị" if tb > 0 else ""
            return f" (lưu ý: sát '{ev['title']}' lúc {ev['start']}, đệm {gap_after} phút{prep})"
    return ""
