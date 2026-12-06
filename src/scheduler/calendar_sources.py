"""Multi-source calendar aggregation helpers (Google Calendar + local SchedulerService).

Keeps external Google Calendar reads bounded by a short timeout, isolates failures so
local schedule reads never abort when Google is unavailable, and exposes exact HH:MM
clock times for §10.3 response-time verification.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from scheduler.expander import expand_items, expand_routines
from scheduler.llm_contract import _WEEKDAY_VI
from scheduler.models import Item, ensure_aware_utc
from scheduler.service import SchedulerService

DEFAULT_GOOGLE_READ_TIMEOUT_S = 8.0


@dataclass
class GoogleCalendarResult:
    status: str  # "ready" | "unavailable" | "error"
    events: List[Dict[str, Any]] = field(default_factory=list)
    error: Optional[str] = None
    clock_times: List[str] = field(default_factory=list)


def _mcp_supports_tool(mcp: Any, tool_name: str) -> bool:
    list_fn = getattr(mcp, "list_tools", None)
    if not callable(list_fn):
        return True
    try:
        specs = list_fn() or []
    except Exception:
        return True
    if not isinstance(specs, (list, tuple, set, frozenset)) or not specs:
        return True
    return any(isinstance(s, dict) and s.get("name") == tool_name for s in specs)


def _call_mcp_with_timeout(mcp: Any, tool_name: str, arguments: Dict[str, Any], timeout_s: float) -> str:
    box: Dict[str, Any] = {}

    def _worker() -> None:
        try:
            box["result"] = mcp.call_tool(tool_name, arguments)
        except BaseException as exc:
            box["error"] = exc

    t = threading.Thread(target=_worker, daemon=True, name="gcal-read")
    t.start()
    t.join(max(0.1, float(timeout_s)))
    if t.is_alive():
        raise TimeoutError(f"Google Calendar quá thời gian chờ ({timeout_s:g}s)")
    if "error" in box:
        raise box["error"]
    return str(box.get("result") or "")


def fetch_google_calendar_safe(
    mcp: Any,
    *,
    tz_name: str = "Asia/Ho_Chi_Minh",
    target_date: Optional[date] = None,
    include_upcoming: bool = False,
    timeout_s: float = DEFAULT_GOOGLE_READ_TIMEOUT_S,
    now: Optional[datetime] = None,
    filter_window: bool = True,
) -> GoogleCalendarResult:
    """Fetch read-only Google Calendar events safely with bounded timeout and error isolation."""
    if mcp is None or not callable(getattr(mcp, "call_tool", None)):
        return GoogleCalendarResult(status="unavailable")
    if getattr(mcp, "connected", True) is False:
        return GoogleCalendarResult(status="error", error="MCP chưa kết nối")

    tz = ZoneInfo(tz_name)
    now_local = (
        now.astimezone(tz)
        if (now is not None and now.tzinfo is not None)
        else (now.replace(tzinfo=tz) if now is not None else datetime.now(tz))
    )
    today = now_local.date()
    ref_date = target_date or today

    use_today_tool = (not include_upcoming) and (ref_date == today) and _mcp_supports_tool(mcp, "gws_calendar_today")
    if use_today_tool:
        tool_name, args = "gws_calendar_today", {}
    elif _mcp_supports_tool(mcp, "gws_calendar_upcoming"):
        days_ahead = max(7, (ref_date - today).days + 2)
        tool_name, args = "gws_calendar_upcoming", {"days": min(days_ahead, 30)}
    elif _mcp_supports_tool(mcp, "gws_calendar_today") and ref_date == today:
        tool_name, args = "gws_calendar_today", {}
    else:
        return GoogleCalendarResult(status="unavailable")

    try:
        raw = _call_mcp_with_timeout(mcp, tool_name, args, timeout_s=timeout_s)
    except Exception as exc:
        short_err = str(exc).splitlines()[0].strip()[:120] or type(exc).__name__
        return GoogleCalendarResult(status="error", error=short_err)

    parsed = parse_google_calendar_lines(raw, tz_name=tz_name)
    if not filter_window:
        filtered = parsed
    elif include_upcoming:
        end_date = ref_date + timedelta(days=7)
        filtered = [
            ev for ev in parsed
            if ref_date.isoformat() <= str(ev.get("date_local") or "") <= end_date.isoformat()
        ]
    else:
        filtered = [ev for ev in parsed if str(ev.get("date_local") or "") == ref_date.isoformat()]

    clock_times: List[str] = []
    for ev in filtered:
        if ev.get("is_all_day"):
            continue
        start_local = ev.get("start_local")
        end_local = ev.get("end_local")
        if isinstance(start_local, datetime):
            s_hhmm = f"{start_local:%H:%M}"
            if s_hhmm not in clock_times:
                clock_times.append(s_hhmm)
        if isinstance(end_local, datetime):
            e_hhmm = f"{end_local:%H:%M}"
            if e_hhmm not in clock_times:
                clock_times.append(e_hhmm)

    return GoogleCalendarResult(status="ready", events=filtered, clock_times=clock_times)


def format_google_schedule_section(
    result: GoogleCalendarResult,
    *,
    target_date: date,
    include_upcoming: bool = False,
) -> str:
    """Format Google Calendar events or degraded error notice to append to list_schedule."""
    if result.status == "unavailable":
        return ""
    if result.status == "error":
        detail = f" ({result.error})" if result.error else ""
        return f"Lưu ý: Google Calendar hiện không khả dụng{detail}, đây là lịch nội bộ."
    if not result.events:
        return ""

    entries: List[str] = []
    for ev in result.events[:8]:
        title = ev.get("title") or "(không tiêu đề)"
        date_str = str(ev.get("date_local") or "")
        if ev.get("is_all_day"):
            when = "Cả ngày"
        else:
            start_local = ev.get("start_local")
            when = f"{start_local:%H:%M}" if isinstance(start_local, datetime) else str(ev.get("time_label") or "")
        if include_upcoming and date_str and date_str != target_date.isoformat():
            try:
                d_obj = date.fromisoformat(date_str)
                wd = _WEEKDAY_VI[d_obj.weekday()]
                entries.append(f"{wd} {d_obj:%d/%m/%Y} {when} {title}")
            except ValueError:
                entries.append(f"{date_str} {when} {title}")
        else:
            entries.append(f"{when} {title}")

    extra = max(0, len(result.events) - 8)
    extra_txt = f" (còn {extra} sự kiện khác)" if extra else ""
    return "Trên Google Calendar: " + "; ".join(entries) + extra_txt + "."


_GCAL_LINE_RE = re.compile(r"^-\s*([^:]+(?::\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?)\s*:\s*(.+)$")
_GCAL_DT_LINE_RE = re.compile(
    r"^-\s*(\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?)\s*:\s*(.+)$"
)


def parse_google_calendar_lines(
    raw_text: str,
    *,
    tz_name: str = "Asia/Ho_Chi_Minh",
) -> List[Dict[str, Any]]:
    """Parse read-only Google Calendar MCP output (`- <iso_or_date>: <summary>`)."""
    tz = ZoneInfo(tz_name)
    events: List[Dict[str, Any]] = []
    for raw_line in (raw_text or "").splitlines():
        line = raw_line.strip()
        if not line.startswith("-"):
            continue
        match = _GCAL_DT_LINE_RE.match(line) or _GCAL_LINE_RE.match(line)
        if not match:
            continue
        when_raw = match.group(1).strip()
        title = match.group(2).strip() or "(không tiêu đề)"
        if "T" in when_raw:
            try:
                dt = datetime.fromisoformat(when_raw.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=tz)
                else:
                    dt = dt.astimezone(tz)
                end_dt = dt + timedelta(minutes=60)
                events.append({
                    "item_id": None,
                    "source": "google",
                    "readonly": True,
                    "is_all_day": False,
                    "date_local": dt.date().isoformat(),
                    "start_local": dt,
                    "end_local": end_dt,
                    "start_min": dt.hour * 60 + dt.minute,
                    "end_min": min(1440, (dt.hour * 60 + dt.minute) + 60),
                    "time_label": f"{dt:%H:%M}-{end_dt:%H:%M}",
                    "title": title,
                    "context_tag": "google",
                    "tone": "google",
                    "hardness": None,
                    "travel_before_min": 0,
                    "travel_after_min": 0,
                })
            except ValueError:
                continue
        else:
            try:
                day = date.fromisoformat(when_raw[:10])
                events.append({
                    "item_id": None,
                    "source": "google",
                    "readonly": True,
                    "is_all_day": True,
                    "date_local": day.isoformat(),
                    "start_local": datetime.combine(day, datetime.min.time(), tzinfo=tz),
                    "end_local": datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=tz),
                    "start_min": 0,
                    "end_min": 1440,
                    "time_label": "Cả ngày",
                    "title": title,
                    "context_tag": "google",
                    "tone": "google",
                    "hardness": None,
                    "travel_before_min": 0,
                    "travel_after_min": 0,
                })
            except ValueError:
                continue
    return events


def collect_legacy_do_items(legacy_scheduler: Any, tz: ZoneInfo) -> List[Dict[str, Any]]:
    """Read and parse legacy `kind='do'` actions from ReminderScheduler safely."""
    if legacy_scheduler is None:
        return []
    try:
        legacy_rows = legacy_scheduler.list()
    except Exception:
        return []
    out: List[Dict[str, Any]] = []
    for row in legacy_rows:
        if row.get("kind") != "do":
            continue
        try:
            dt = datetime.fromisoformat(row["fire_at"])
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=tz)
            else:
                dt = dt.astimezone(tz)
            item_id = row["id"]
            message = row["message"]
        except (KeyError, ValueError):
            continue
        out.append({"id": item_id, "message": message, "fire_local": dt})
    return out


def collect_day_sources(
    core: Optional[SchedulerService],
    legacy_scheduler: Any,
    google_events: Sequence[Dict[str, Any]],
    cur_date: date,
    tz: ZoneInfo,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Aggregate all-day events, timeline events, and routines for a single local date."""
    day_start_loc = datetime.combine(cur_date, datetime.min.time(), tzinfo=tz)
    day_end_loc = day_start_loc + timedelta(days=1)
    win_start = ensure_aware_utc(day_start_loc)
    win_end = ensure_aware_utc(day_end_loc)

    all_day: List[Dict[str, Any]] = []
    tl_events: List[Dict[str, Any]] = []
    tl_routines: List[Dict[str, Any]] = []

    if core is not None:
        items = expand_items(core.store, win_start, win_end, include_statuses=("SCHEDULED",))
        routines = expand_routines(core.store, win_start, win_end)
        item_lookup: Dict[int, Item] = {}
        for it in core.list_items():
            if it.id is not None:
                item_lookup[it.id] = it

        for rt in routines:
            rs = rt.start_utc.astimezone(tz)
            re_dt = rt.end_utc.astimezone(tz)
            s_min = max(0, int((rs - day_start_loc).total_seconds() // 60))
            e_min = min(1440, int((re_dt - day_start_loc).total_seconds() // 60))
            if e_min > s_min:
                tl_routines.append({"start_min": s_min, "end_min": e_min, "label": rt.context_tag, "title": rt.title})

        for occ in items:
            if occ.is_all_day:
                all_day.append({
                    "item_id": occ.item_id,
                    "source": "local",
                    "readonly": False,
                    "title": occ.title,
                    "context_tag": occ.context_tag,
                })
                continue
            raw_s = occ.raw_start_utc.astimezone(tz)
            raw_e = occ.raw_end_utc.astimezone(tz)
            s_min = max(0, int((raw_s - day_start_loc).total_seconds() // 60))
            e_min = min(1440, int((raw_e - day_start_loc).total_seconds() // 60))
            if e_min <= 0 or s_min >= 1440:
                continue
            src_item = item_lookup.get(occ.item_id)
            tb = src_item.travel_before_min if src_item else 0
            ta = src_item.travel_after_min if src_item else 0
            tone = "strict" if occ.hardness == "STRICT" else "local"
            tl_events.append({
                "item_id": occ.item_id,
                "source": "local",
                "readonly": False,
                "start_min": s_min,
                "end_min": max(s_min + 10, e_min),
                "travel_before_min": tb,
                "travel_after_min": ta,
                "title": occ.title,
                "time_label": f"{raw_s:%H:%M}-{raw_e:%H:%M}",
                "context_tag": occ.context_tag,
                "tone": tone,
            })

    # Legacy kind='do'
    for row in collect_legacy_do_items(legacy_scheduler, tz):
        dt = row["fire_local"]
        if dt.date() != cur_date:
            continue
        s_min = dt.hour * 60 + dt.minute
        tl_events.append({
            "item_id": row["id"],
            "source": "legacy_do",
            "readonly": False,
            "start_min": s_min,
            "end_min": min(1440, s_min + 20),
            "travel_before_min": 0,
            "travel_after_min": 0,
            "title": f"(tự làm) {row['message']}",
            "time_label": f"{dt:%H:%M}",
            "context_tag": "action",
            "tone": "action",
        })

    # Google Calendar events
    cur_iso = cur_date.isoformat()
    for gev in google_events:
        if gev.get("date_local") != cur_iso:
            continue
        if gev.get("is_all_day"):
            all_day.append(dict(gev))
        else:
            tl_events.append(dict(gev))

    tl_events.sort(key=lambda e: (e.get("start_min", 0), e.get("title", "")))
    return all_day, tl_events, tl_routines


def collect_upcoming_sources(
    core: Optional[SchedulerService],
    legacy_scheduler: Any,
    google_events: Sequence[Dict[str, Any]],
    today: date,
    tz: ZoneInfo,
    *,
    days: int = 7,
) -> List[Dict[str, Any]]:
    """Aggregate upcoming multi-source schedule entries across the next `days` days."""
    end_date = today + timedelta(days=days)
    win_start = ensure_aware_utc(datetime.combine(today, datetime.min.time(), tzinfo=tz))
    win_end = ensure_aware_utc(datetime.combine(end_date, datetime.min.time(), tzinfo=tz))

    grouped: Dict[str, List[Dict[str, Any]]] = {}

    if core is not None:
        occs = expand_items(core.store, win_start, win_end, include_statuses=("SCHEDULED",))
        for occ in occs:
            rs = occ.raw_start_utc.astimezone(tz)
            re_dt = occ.raw_end_utc.astimezone(tz)
            d_iso = rs.date().isoformat()
            grouped.setdefault(d_iso, []).append({
                "sort_key": (0 if occ.is_all_day else 1, rs.isoformat()),
                "item_id": occ.item_id,
                "source": "local",
                "readonly": False,
                "title": occ.title,
                "time_label": "Cả ngày" if occ.is_all_day else f"{rs:%H:%M}-{re_dt:%H:%M}",
                "context_tag": occ.context_tag,
                "hardness": occ.hardness,
            })

    for row in collect_legacy_do_items(legacy_scheduler, tz):
        dt = row["fire_local"]
        if today <= dt.date() < end_date:
            d_iso = dt.date().isoformat()
            grouped.setdefault(d_iso, []).append({
                "sort_key": (1, dt.isoformat()),
                "item_id": row["id"],
                "source": "legacy_do",
                "readonly": False,
                "title": f"(tự làm) {row['message']}",
                "time_label": f"{dt:%H:%M}",
                "context_tag": "action",
                "hardness": "STRICT",
            })

    for gev in google_events:
        d_iso = gev.get("date_local")
        if not d_iso:
            continue
        try:
            d_obj = date.fromisoformat(d_iso)
        except ValueError:
            continue
        if today <= d_obj < end_date:
            grouped.setdefault(d_iso, []).append({
                "sort_key": (0 if gev.get("is_all_day") else 1, gev["start_local"].isoformat()),
                "item_id": None,
                "source": "google",
                "readonly": True,
                "title": gev["title"],
                "time_label": gev["time_label"],
                "context_tag": "google",
                "hardness": None,
            })

    days_out = []
    for d_iso in sorted(grouped):
        d_obj = date.fromisoformat(d_iso)
        evs = sorted(grouped[d_iso], key=lambda x: x["sort_key"])
        label = f"{_WEEKDAY_VI[d_obj.weekday()]} {d_obj:%d/%m/%Y}"
        if d_obj == today:
            label = f"Hôm nay · {label}"
        elif d_obj == today + timedelta(days=1):
            label = f"Ngày mai · {label}"
        days_out.append({"date": d_iso, "label": label, "events": evs})

    return days_out
