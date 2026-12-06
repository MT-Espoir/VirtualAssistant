"""LLM adapter helpers: raw_args -> TaskIntent, output formatting, and §10.3 turn verification."""

from __future__ import annotations

import contextvars
import re
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from scheduler.calendar_sources import (
    collect_legacy_do_items,
    fetch_google_calendar_safe,
    format_google_schedule_section,
)
from scheduler.llm_contract import (
    _WEEKDAY_VI,
    CandidateSlotOutput,
    Decision,
    ResolvedDateOutput,
    TaskIntent,
    allowed_times_from_decision,
    extract_clock_times,
    render_decision_fallback,
)
from scheduler.models import Item, parse_utc
from scheduler.service import ConcurrencyError, PolicyValidationError, SchedulerService
from scheduler.target import normalize_vi

MUTATING_INTENTS = frozenset({
    "add_task",
    "add_event",
    "move_item",
    "cancel_item",
    "set_day_override",
    "snooze_reminder",
    "undo",
    "complete_task",
})

_DEFAULT_INTENT_FIELDS = (
    "duration_min",
    "context_tag",
    "flexibility",
    "priority",
    "travel_before_min",
    "travel_after_min",
    "is_all_day",
    "confirm_sleep_override",
)

_WINDOW_LABELS = frozenset({
    "early_morning",
    "morning",
    "noon",
    "afternoon",
    "evening",
    "night",
})


class _TurnDecisionBucket(list):
    """List of Decisions collected in a turn, plus extra grounded HH:MM times from companion tools."""

    def __init__(self) -> None:
        super().__init__()
        self.allowed_times: set[str] = set()


_TURN_DECISIONS: contextvars.ContextVar[Optional[_TurnDecisionBucket]] = contextvars.ContextVar(
    "alice_scheduler_turn_decisions",
    default=None,
)


@contextmanager
def turn_decision_scope():
    """Collect Decision objects emitted by scheduling tools during a single Agent turn."""
    bucket = _TurnDecisionBucket()
    token = _TURN_DECISIONS.set(bucket)
    try:
        yield bucket
    finally:
        _TURN_DECISIONS.reset(token)


def record_turn_decision(decision: Optional[Decision]) -> None:
    """Record a Decision for §10.3 response-time verification if inside a turn scope."""
    if decision is None:
        return
    bucket = _TURN_DECISIONS.get()
    if bucket is not None:
        bucket.append(decision)


def record_turn_allowed_times(text: str) -> None:
    """Record grounded HH:MM times from companion read-only schedule tools in the active turn."""
    bucket = _TURN_DECISIONS.get()
    if bucket is None or not text:
        return
    for hhmm in extract_clock_times(text):
        bucket.allowed_times.add(hhmm)


def current_turn_decisions() -> List[Decision]:
    bucket = _TURN_DECISIONS.get()
    return list(bucket) if bucket else []


def verify_turn_response_times(
    response_text: str,
    decisions: Sequence[Decision],
    extra_allowed_times: Optional[Iterable[str]] = None,
) -> bool:
    """Validate response clock times against recorded Decisions and companion schedule tools."""
    if not decisions:
        return True
    mentioned = extract_clock_times(response_text)
    if not mentioned:
        return True
    allowed: set[str] = set()
    for decision in decisions:
        allowed.update(allowed_times_from_decision(decision))
    bucket_times = getattr(decisions, "allowed_times", None)
    if bucket_times:
        allowed.update(bucket_times)
    if extra_allowed_times:
        allowed.update(extra_allowed_times)
    return all(t in allowed for t in mentioned)


def fallback_for_turn_decisions(decisions: Sequence[Decision]) -> str:
    """Return deterministic Vietnamese fallback when LLM invents an ungrounded time."""
    return render_decision_fallback(decisions[-1])


_WEEKDAY_ALIASES = {
    "mon": "mon", "monday": "mon", "thu hai": "mon", "thu 2": "mon", "t2": "mon",
    "tue": "tue", "tuesday": "tue", "thu ba": "tue", "thu 3": "tue", "t3": "tue",
    "wed": "wed", "wednesday": "wed", "thu tu": "wed", "thu 4": "wed", "t4": "wed",
    "thu": "thu", "thursday": "thu", "thu nam": "thu", "thu 5": "thu", "t5": "thu",
    "fri": "fri", "friday": "fri", "thu sau": "fri", "thu 6": "fri", "t6": "fri",
    "sat": "sat", "saturday": "sat", "thu bay": "sat", "thu 7": "sat", "t7": "sat",
    "sun": "sun", "sunday": "sun", "chu nhat": "sun", "cn": "sun",
}


def _to_int(val: Any) -> Optional[int]:
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float) and val.is_integer():
        return int(val)
    if isinstance(val, str) and re.fullmatch(r"-?\d+", val.strip()):
        return int(val.strip())
    return None


def _normalize_date_arg(val: Any) -> Any:
    if isinstance(val, dict):
        d = {k: v for k, v in val.items() if v is not None}
        dtype = str(d.get("type") or "").strip().lower()
        year = _to_int(d.get("year"))
        month = _to_int(d.get("month"))
        day = _to_int(d.get("day"))
        if year is not None and month is not None and day is not None:
            return {"type": "absolute", "iso": f"{year:04d}-{month:02d}-{day:02d}"}
        if month is not None and day is not None and dtype in ("", "month_day"):
            return {"type": "month_day", "month": month, "day": day}
        iso_cand = d.get("iso") or d.get("date") or d.get("value")
        if isinstance(iso_cand, str) and iso_cand.strip() and dtype in ("", "absolute"):
            return _normalize_date_arg(iso_cand)
        if "weekday" in d and dtype in ("", "weekday"):
            wd_key = _WEEKDAY_ALIASES.get(normalize_vi(str(d["weekday"])))
            out: Dict[str, Any] = {"type": "weekday", "weekday": wd_key or d["weekday"]}
            if "week_offset" in d:
                out["week_offset"] = d["week_offset"]
            return out
        if ("n" in d or "day_offset" in d or "offset" in d) and dtype in ("", "day_offset"):
            n_val = d["n"] if "n" in d else d.get("day_offset", d.get("offset"))
            return {"type": "day_offset", "n": n_val}
        return d

    if not isinstance(val, str):
        return val
    raw = val.strip()
    if not raw:
        return None
    low = normalize_vi(raw)
    if low in ("hom nay", "today"):
        return {"type": "day_offset", "n": 0}
    if low in ("ngay mai", "mai", "tomorrow"):
        return {"type": "day_offset", "n": 1}
    if low in ("ngay kia", "mot"):
        return {"type": "day_offset", "n": 2}
    if low in ("hom qua", "yesterday"):
        return {"type": "day_offset", "n": -1}
    if low in _WEEKDAY_ALIASES:
        return {"type": "weekday", "weekday": _WEEKDAY_ALIASES[low]}
    m_ymd = re.fullmatch(r"(\d{4})[/\-](\d{1,2})[/\-](\d{1,2})", raw)
    if m_ymd:
        yyyy, mm, dd = int(m_ymd.group(1)), int(m_ymd.group(2)), int(m_ymd.group(3))
        return {"type": "absolute", "iso": f"{yyyy:04d}-{mm:02d}-{dd:02d}"}
    m_dmy = re.fullmatch(r"(\d{1,2})[/\-](\d{1,2})(?:[/\-](\d{4}))?", raw)
    if m_dmy:
        dd, mm, yyyy = int(m_dmy.group(1)), int(m_dmy.group(2)), m_dmy.group(3)
        if yyyy:
            return {"type": "absolute", "iso": f"{int(yyyy):04d}-{mm:02d}-{dd:02d}"}
        return {"type": "month_day", "month": mm, "day": dd}
    try:
        date.fromisoformat(raw)
        return {"type": "absolute", "iso": raw}
    except ValueError:
        return val


def _apply_vi_period(hh: int, period: str) -> int:
    p = normalize_vi(period or "")
    if p in ("chieu", "toi", "pm") and 1 <= hh <= 11:
        return hh + 12
    if p in ("dem", "sang", "am") and hh == 12:
        return 0
    if p == "dem" and 10 <= hh <= 11:
        return hh + 12
    return hh


def _normalize_time_arg(val: Any) -> Any:
    if isinstance(val, dict):
        d = {k: v for k, v in val.items() if v is not None}
        ttype = str(d.get("type") or "").strip().lower()
        str_cand = d.get("time") or d.get("clock") or d.get("value")
        if isinstance(str_cand, str) and ttype in ("", "clock", "window"):
            parsed = _normalize_time_arg(str_cand)
            if isinstance(parsed, dict):
                return parsed
        hh = _to_int(d.get("hh") if "hh" in d else d.get("hour"))
        mm = _to_int(d.get("mm") if "mm" in d else d.get("minute", d.get("min")))
        if hh is not None and ttype in ("", "clock"):
            per = d.get("period") or d.get("ampm")
            if isinstance(per, str):
                hh = _apply_vi_period(hh, per)
            return {"type": "clock", "hh": hh, "mm": 0 if mm is None else mm}
        label = d.get("label") or d.get("window")
        if isinstance(label, str) and ttype in ("", "window"):
            return {"type": "window", "label": label.strip().lower()}
        if "anchor_item" in d and "offset_min" in d and ttype in ("", "relative_to"):
            return {
                "type": "relative_to",
                "anchor_item": d["anchor_item"],
                "offset_min": d["offset_min"],
            }
        return d

    if not isinstance(val, str):
        return val
    raw = val.strip()
    if not raw:
        return None
    low = normalize_vi(raw)
    if low in _WINDOW_LABELS:
        return {"type": "window", "label": low}
    m = re.match(
        r"^(\d{1,2})\s*(?:[:hg]|gio)\s*(\d{1,2})?(?:\s*(?:phut|p))?"
        r"(?:\s*(chieu|toi|dem|trua|sang|pm|am))?$",
        low,
    )
    if m:
        hh = _apply_vi_period(int(m.group(1)), m.group(3) or "")
        return {"type": "clock", "hh": hh, "mm": int(m.group(2) or 0)}
    m_iso = re.fullmatch(r"(\d{1,2}):(\d{2}):(\d{2})", low)
    if m_iso:
        return {"type": "clock", "hh": int(m_iso.group(1)), "mm": int(m_iso.group(2))}
    return val


def _clock_minutes(spec: Any) -> Optional[int]:
    if not isinstance(spec, dict) or spec.get("type") != "clock":
        return None
    hh = _to_int(spec.get("hh"))
    mm = _to_int(spec.get("mm", 0))
    if hh is None or mm is None or not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return hh * 60 + mm


_RANGE_STR_RE = re.compile(
    r"^(?:tu\s+)?(.+?)(?:\s*[-–~]\s*|\s+(?:cho\s+den|den|toi|to)\s+)(.+)$"
)


def _unwrap_time_range(val: Any) -> tuple[Any, Optional[int]]:
    """Normalize a time arg or {start_time, end_time} range into (TimeSpec dict, duration_min)."""
    if isinstance(val, dict):
        d = {k: v for k, v in val.items() if v is not None}
        ttype = str(d.get("type") or "").strip().lower()
        if ("start_time" in d or "start" in d) and ttype in ("", "clock", "clock_range", "range", "time_range"):
            start_raw = d["start_time"] if "start_time" in d else d["start"]
            end_raw = d["end_time"] if "end_time" in d else d.get("end")
            start_norm = _normalize_time_arg(start_raw)
            if end_raw is None:
                return start_norm, None
            end_norm = _normalize_time_arg(end_raw)
            s_min = _clock_minutes(start_norm)
            e_min = _clock_minutes(end_norm)
            if s_min is not None and e_min is not None:
                dur = e_min - s_min
                if dur > 0:
                    return start_norm, dur
                return {**dict(start_norm), "end_time": end_norm}, None
            return d, None
    elif isinstance(val, str):
        norm_str = normalize_vi(val)
        m_rng = _RANGE_STR_RE.fullmatch(norm_str)
        if m_rng:
            start_norm = _normalize_time_arg(m_rng.group(1))
            end_norm = _normalize_time_arg(m_rng.group(2))
            s_min = _clock_minutes(start_norm)
            e_min = _clock_minutes(end_norm)
            if s_min is not None and e_min is not None:
                if e_min > s_min:
                    return start_norm, e_min - s_min
                return {**dict(start_norm), "end_time": end_norm}, None
    return _normalize_time_arg(val), None


_TARGET_TEXT_KEYS = (
    "title", "keyword", "keywords", "query", "name", "item", "item_title",
    "event", "task", "text", "q",
)
_LAST_REF_ALIASES = frozenset({"last", "previous", "vua roi", "vua xong", "gan nhat"})


def _normalize_target_arg(val: Any) -> Any:
    if isinstance(val, str):
        kw = val.strip()
        return {"title_keywords": [kw]} if kw else None
    if isinstance(val, dict):
        out: Dict[str, Any] = {}
        kws = val.get("title_keywords")
        if isinstance(kws, str):
            kws = [kws.strip()] if kws.strip() else []
        elif isinstance(kws, (list, tuple)):
            kws = [str(x).strip() for x in kws if str(x).strip()]
        else:
            kws = []
        if not kws:
            for key in _TARGET_TEXT_KEYS:
                raw = val.get(key)
                if isinstance(raw, str) and raw.strip():
                    kws = [raw.strip()]
                    break
                if isinstance(raw, (list, tuple)):
                    kws = [str(x).strip() for x in raw if str(x).strip()]
                    if kws:
                        break
        if kws:
            out["title_keywords"] = kws
        if val.get("date") is not None:
            out["date"] = _normalize_date_arg(val["date"])
        ref = val.get("reference") if "reference" in val else val.get("ref")
        if isinstance(ref, str) and normalize_vi(ref) in _LAST_REF_ALIASES:
            out["reference"] = "last"
        return out or None
    return val


def build_task_intent(raw_args: Dict[str, Any]) -> TaskIntent:
    """Normalize LLM tool arguments and validate them into a TaskIntent."""
    data = dict(raw_args or {})
    for field_name in _DEFAULT_INTENT_FIELDS:
        if field_name in data and data[field_name] is None:
            data.pop(field_name)
    for key in ("date", "new_date"):
        if key in data:
            data[key] = _normalize_date_arg(data[key])
    for key in ("time", "new_time"):
        if key in data:
            norm_t, inferred_dur = _unwrap_time_range(data[key])
            data[key] = norm_t
            if inferred_dur is not None and data.get("duration_min") is None:
                data["duration_min"] = inferred_dur
    if "target_query" in data:
        data["target_query"] = _normalize_target_arg(data["target_query"])
    if data.get("intent") in ("list_schedule", "query_free_slots") and data.get("date") is None:
        tq_existing = data.get("target_query")
        if isinstance(tq_existing, dict) and tq_existing.get("date") is not None:
            data["date"] = tq_existing["date"]
    if data.get("intent") in ("move_item", "cancel_item", "complete_task"):
        tq_existing = data.get("target_query")
        if not tq_existing:
            tq: Dict[str, Any] = {}
            title_val = str(data.get("title") or "").strip()
            if title_val:
                tq["title_keywords"] = [title_val]
            if data.get("date") is not None and data.get("new_date") is not None:
                tq["date"] = data.pop("date")
            if tq:
                data["target_query"] = tq
        elif (
            isinstance(tq_existing, dict)
            and tq_existing.get("date") is None
            and data.get("date") is not None
            and data.get("new_date") is not None
        ):
            tq_existing["date"] = data.pop("date")
    return TaskIntent.model_validate(data)


def _build_intent_for_core(
    core: Optional[SchedulerService],
    raw_args: Dict[str, Any],
) -> TaskIntent:
    """Build TaskIntent, filling target_query={'reference': 'last'} on move_item if memory is valid."""
    args = dict(raw_args or {})
    if (
        args.get("intent") == "move_item"
        and not args.get("target_query")
        and not str(args.get("title") or "").strip()
        and core is not None
        and core.target_resolver.has_valid_memory()
    ):
        args["target_query"] = {"reference": "last"}
    return build_task_intent(args)


def dry_run_smart_schedule(core: SchedulerService, raw_args: Dict[str, Any]) -> Optional[Decision]:
    """Evaluate a smart_schedule call without mutating state."""
    try:
        intent = _build_intent_for_core(core, raw_args)
    except ValidationError:
        return None
    return core.handle_intent(intent, commit=False)


def smart_schedule_needs_confirm(core: Optional[SchedulerService], raw_args: Dict[str, Any]) -> bool:
    """Return True only when smart_schedule has a committable OK/WARN mutation."""
    intent_name = (raw_args or {}).get("intent")
    if intent_name not in MUTATING_INTENTS:
        return False
    if core is None:
        return True
    decision = dry_run_smart_schedule(core, raw_args)
    if decision is None:
        return False
    return decision.status in ("OK", "WARN") and bool(decision.needs_confirmation)


def format_confirm_phrase(core: Optional[SchedulerService], raw_args: Dict[str, Any]) -> str:
    """Build Vietnamese echo-back phrase for the ToolRegistry confirmation gate."""
    intent_name = (raw_args or {}).get("intent") or "smart_schedule"
    if core is None:
        return f"thực hiện {intent_name}"
    decision = dry_run_smart_schedule(core, raw_args)
    if decision is None:
        return f"thực hiện {intent_name}"
    record_turn_decision(decision)
    echo = (decision.echo_back or decision.message or f"thực hiện {intent_name}").strip()
    for suffix in (", đúng không?", " đúng không?", "?"):
        if echo.endswith(suffix):
            echo = echo[: -len(suffix)].strip()
            break
    prefix_map = {
        "add_task": "thêm việc ",
        "add_event": "đặt lịch ",
        "move_item": "dời ",
    }
    body = prefix_map.get(intent_name, "") + echo
    if decision.status == "WARN" and decision.conflicts:
        reasons = ", ".join(c.with_title for c in decision.conflicts)
        return f"{body} (lưu ý trùng ngữ cảnh: {reasons})"
    return body


def format_decision_output(decision: Decision) -> str:
    """Format a Decision returned by SchedulerService.handle_intent into Vietnamese text."""
    if decision.message:
        return decision.message
    if decision.status == "OK" and not decision.needs_confirmation and decision.candidate_slots:
        slots_txt = "; ".join(
            f"{(s.weekday + ' ' + s.date + ' ') if s.date and s.weekday else ''}{s.range}"
            + (f" (lưu ý: {s.warning_reason})" if s.warning_reason else "")
            for s in decision.candidate_slots
        )
        return f"Các khung giờ trống gợi ý: {slots_txt}."
    return render_decision_fallback(decision)


def run_smart_schedule(
    core: Optional[SchedulerService],
    raw_args: Dict[str, Any],
    mcp: Any = None,
) -> str:
    """Execute smart_schedule via TaskIntent + SchedulerService.handle_intent."""
    if core is None:
        return "Tính năng lịch thông minh chưa được bật."
    try:
        intent = _build_intent_for_core(core, raw_args)
    except ValidationError as exc:
        err = exc.errors()[0]
        loc = ".".join(str(p) for p in err.get("loc") or ()) or "args"
        return (
            f"Tham số lịch chưa hợp lệ ({loc}: {err.get('msg', exc)}). "
            "Dùng date={'type':'absolute','iso':'YYYY-MM-DD'} hoặc {'type':'day_offset','n':0}; "
            "time/new_time={'type':'clock','hh':0..23,'mm':0..59}; duration_min=150; "
            "target_query={'title_keywords':['từ khóa']}."
        )

    commit = intent.intent in MUTATING_INTENTS
    try:
        decision = core.handle_intent(intent, commit=commit)
    except (ConcurrencyError, PolicyValidationError) as exc:
        return f"Không thực hiện được yêu cầu lịch: {exc}"

    output = format_decision_output(decision)
    if intent.intent == "list_schedule" and mcp is not None:
        tz_name = core.config.tz if getattr(core, "config", None) else "Asia/Ho_Chi_Minh"
        target_d = None
        if decision.resolved and decision.resolved.date:
            try:
                target_d = date.fromisoformat(decision.resolved.date)
            except ValueError:
                target_d = None
        if target_d is None:
            target_d = datetime.now(ZoneInfo(tz_name)).date()
        include_upcoming = (raw_args or {}).get("date") is None
        gcal = fetch_google_calendar_safe(
            mcp,
            tz_name=tz_name,
            target_date=target_d,
            include_upcoming=include_upcoming,
        )
        gcal_section = format_google_schedule_section(
            gcal,
            target_date=target_d,
            include_upcoming=include_upcoming,
        )
        if gcal.clock_times:
            decision = decision.model_copy(
                update={"listed_ranges": list(decision.listed_ranges) + list(gcal.clock_times)}
            )
            record_turn_allowed_times(" ".join(gcal.clock_times))
        if gcal_section:
            output = f"{output} {gcal_section}".strip()
            decision = decision.model_copy(update={"message": output})

    record_turn_decision(decision)
    return output


def schedule_core_reminder(
    core: SchedulerService,
    message: str,
    fire_dt: datetime,
) -> str:
    """Create a scheduled reminder Item in SchedulerService and record a Decision."""
    title = (message or "").strip()
    if not title:
        return "Bạn muốn nhắc việc gì?"
    tz = ZoneInfo(core.config.tz)
    local_fire = fire_dt.replace(tzinfo=tz) if fire_dt.tzinfo is None else fire_dt.astimezone(tz)
    local_end = local_fire + timedelta(minutes=15)
    created = core.create_item(
        kind="TASK",
        title=title,
        context_tag="personal",
        status="SCHEDULED",
        flexibility="MOVABLE",
        duration_min=15,
        start_utc=local_fire,
        end_utc=local_end,
        reminder_offsets=[0],
        actor="llm",
    )
    msg = f"Đã đặt nhắc lúc {local_fire.strftime('%H:%M %d/%m')}: \"{created.title}\" (mã {created.id})."
    record_turn_decision(
        Decision(
            status="OK",
            resolved=ResolvedDateOutput(
                date=local_fire.date().isoformat(),
                weekday=_WEEKDAY_VI[local_fire.weekday()],
                range=f"{local_fire:%H:%M}-{local_end:%H:%M}",
            ),
            message=msg,
        )
    )
    return msg


def list_core_reminders(core: SchedulerService, legacy_scheduler=None) -> str:
    """List pending reminders from SchedulerService plus any legacy kind='do' actions."""
    tz = ZoneInfo(core.config.tz)
    lines: List[str] = []
    slots: List[CandidateSlotOutput] = []
    seen_items: List[tuple[int, int]] = []

    with core.store.read() as conn:
        rows = conn.execute(
            """
            SELECT r.id AS rem_id, r.fire_at_utc, i.id AS item_id, i.title
            FROM reminders r
            JOIN items i ON i.id = r.item_id
            WHERE r.status = 'PENDING' AND i.status = 'SCHEDULED'
            ORDER BY r.fire_at_utc ASC, r.id ASC
            """
        ).fetchall()

    for row in rows:
        fire_loc = parse_utc(row["fire_at_utc"], default_tz=core.config.tz).astimezone(tz)
        lines.append(f"- [{row['item_id']}] {fire_loc:%H:%M %d/%m}: {row['title']}")
        slots.append(
            CandidateSlotOutput(
                range=f"{fire_loc:%H:%M}-{fire_loc:%H:%M}",
                date=fire_loc.date().isoformat(),
                weekday=_WEEKDAY_VI[fire_loc.weekday()],
                tier=1,
            )
        )
        seen_items.append((int(row["item_id"]), int(row["rem_id"])))

    for task in collect_legacy_do_items(legacy_scheduler, tz):
        when = task["fire_local"]
        lines.append(f"- [{task['id']}] {when:%H:%M %d/%m}: (tự làm) {task['message']}")
        slots.append(
            CandidateSlotOutput(
                range=f"{when:%H:%M}-{when:%H:%M}",
                date=when.date().isoformat(),
                weekday=_WEEKDAY_VI[when.weekday()],
                tier=1,
            )
        )

    if len(seen_items) == 1:
        core.target_resolver.remember(item_id=seen_items[0][0], reminder_id=seen_items[0][1])

    if not lines:
        return "Hiện không có lịch nhắc nào."

    out = "Các lịch nhắc:\n" + "\n".join(lines)
    record_turn_decision(Decision(status="OK", candidate_slots=slots, message=out))
    return out


def cancel_core_reminder(
    core: SchedulerService,
    task_id: str,
    legacy_scheduler=None,
) -> str:
    """Cancel a reminder by item id (core) or legacy task_id (ReminderScheduler)."""
    raw = str(task_id or "").strip()
    if raw.isdigit():
        try:
            core.cancel_item(int(raw), actor="llm")
            return "Đã hủy lịch nhắc."
        except LookupError:
            pass
    if legacy_scheduler is not None and legacy_scheduler.cancel(raw):
        return "Đã hủy lịch nhắc."
    return f"Không tìm thấy lịch nhắc mã '{task_id}'."


def _match_tasks(items: Iterable[Item], keyword: str) -> List[Item]:
    raw = (keyword or "").strip()
    key = normalize_vi(raw)
    if not key:
        return []
    return [
        it for it in items
        if str(it.id) == raw or key in normalize_vi(it.title)
    ]


def add_core_task(core: SchedulerService, text: str, due: Optional[str] = None) -> str:
    title = (text or "").strip()
    if not title:
        return "Bạn muốn thêm việc gì? Hãy nói nội dung việc cần làm."
    due_clean = str(due).strip() if due is not None and str(due).strip() else None
    created = core.create_item(
        kind="TASK",
        title=title,
        context_tag="personal",
        status="UNSCHEDULED",
        flexibility="MOVABLE",
        duration_min=30,
        date_local=due_clean,
        actor="llm",
    )
    return f'Đã thêm việc: "{created.title}".'


def list_core_tasks(core: SchedulerService, include_done: bool = False) -> str:
    allowed = ("UNSCHEDULED", "SCHEDULED", "DONE") if include_done else ("UNSCHEDULED", "SCHEDULED")
    items = [it for it in core.list_items(kind="TASK") if it.status in allowed]
    if not items:
        return "Hiện không có việc nào cần làm."
    lines = "\n".join(
        f'- {"(xong) " if it.status == "DONE" else ""}{it.title}'
        for it in items
    )
    return f"Có {len(items)} việc:\n{lines}"


def complete_core_task(core: SchedulerService, keyword: str) -> str:
    open_tasks = [
        it for it in core.list_items(kind="TASK")
        if it.status in ("UNSCHEDULED", "SCHEDULED")
    ]
    matches = _match_tasks(open_tasks, keyword)
    if not matches:
        return f"Không thấy việc nào chưa xong giống '{keyword}'."
    if len(matches) > 1:
        names = ", ".join(f'"{m.title}"' for m in matches)
        return f"Có {len(matches)} việc khớp: {names}. Bạn muốn hoàn thành việc nào?"
    done = core.complete_item(matches[0].id, expected_version=matches[0].version, actor="llm")
    return f'Đã đánh dấu xong: "{done.title}".'


def remove_core_task(core: SchedulerService, keyword: str) -> str:
    active_tasks = [
        it for it in core.list_items(kind="TASK")
        if it.status != "CANCELLED"
    ]
    matches = _match_tasks(active_tasks, keyword)
    if not matches:
        return f"Không thấy việc nào giống '{keyword}'."
    if len(matches) > 1:
        names = ", ".join(f'"{m.title}"' for m in matches)
        return f"Có {len(matches)} việc khớp: {names}. Bạn muốn xoá việc nào?"
    removed = core.cancel_item(matches[0].id, expected_version=matches[0].version, actor="llm")
    return f'Đã xoá việc: "{removed.title}".'
