"""Bridge helpers connecting ALICE features/Agent/app with src/scheduler/."""

from __future__ import annotations

import contextvars
import re
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from scheduler.llm_contract import (
    _WEEKDAY_VI,
    CandidateSlotOutput,
    Decision,
    ResolvedDateOutput,
    TaskIntent,
    allowed_times_from_decision,
    extract_clock_times,
    render_decision_fallback,
    verify_response_times,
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

_TURN_DECISIONS: contextvars.ContextVar[Optional[List[Decision]]] = contextvars.ContextVar(
    "alice_scheduler_turn_decisions",
    default=None,
)


@contextmanager
def turn_decision_scope():
    """Collect Decision objects emitted by scheduling tools during a single Agent turn."""
    bucket: List[Decision] = []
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


def current_turn_decisions() -> List[Decision]:
    bucket = _TURN_DECISIONS.get()
    return list(bucket) if bucket else []


def verify_turn_response_times(response_text: str, decisions: Sequence[Decision]) -> bool:
    """Validate response clock times against one or more recorded Decisions."""
    if not decisions:
        return True
    if len(decisions) == 1:
        return verify_response_times(response_text, decisions[0])
    mentioned = extract_clock_times(response_text)
    if not mentioned:
        return True
    allowed: set[str] = set()
    for decision in decisions:
        allowed.update(allowed_times_from_decision(decision))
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


def run_smart_schedule(core: Optional[SchedulerService], raw_args: Dict[str, Any]) -> str:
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
    record_turn_decision(decision)
    return format_decision_output(decision)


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

    if legacy_scheduler is not None:
        try:
            legacy_tasks = legacy_scheduler.list()
        except Exception:
            legacy_tasks = []
        for task in legacy_tasks:
            if task.get("kind") != "do":
                continue
            when = datetime.fromisoformat(task["fire_at"])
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


# -------------------- Schedule / Timeline / Tasklist HUD -------------------- #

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


class ScheduleHudController:
    """Data aggregator, async Google Calendar cacher, and GUI CRUD controller for Schedule HUD."""

    GOOGLE_CACHE_TTL_S = 60.0

    def __init__(
        self,
        core: Optional[SchedulerService],
        *,
        legacy_scheduler=None,
        mcp=None,
        bus=None,
        google_ttl_s: float = GOOGLE_CACHE_TTL_S,
    ) -> None:
        import threading
        import time

        self.core = core
        self.legacy_scheduler = legacy_scheduler
        self.mcp = mcp
        self.bus = bus
        self.google_ttl_s = float(google_ttl_s)
        self._lock = threading.RLock()
        self._state_lock = threading.RLock()
        self._visible = False
        self._view = "today"
        self._target_date: Optional[date] = None
        self._include_done = False
        self._sub_view: Optional[str] = None
        self._selected_item_id: Optional[int] = None
        self._selected_source: Optional[str] = None
        self._pending_draft: Optional[Dict[str, Any]] = None
        self._suggested_slots: Optional[List[Dict[str, Any]]] = None
        self._conflict_report: Optional[Dict[str, Any]] = None
        self._notice: Optional[str] = None
        self._error: Optional[str] = None

        self._google_events: List[Dict[str, Any]] = []
        self._google_status: str = "disabled" if mcp is None else "idle"
        self._google_error: Optional[str] = None
        self._google_fetched_at: float = 0.0
        self._google_synced_label: Optional[str] = None
        self._google_fetching = False
        self._threading = threading
        self._time = time

    def set_visible(self, visible: bool) -> None:
        with self._state_lock:
            self._visible = bool(visible)
            if not self._visible:
                self._sub_view = None
                self._pending_draft = None
                self._suggested_slots = None
                self._conflict_report = None
                self._notice = None
                self._error = None

    def is_visible(self) -> bool:
        with self._state_lock:
            return self._visible

    def _tz(self) -> ZoneInfo:
        tz_name = self.core.config.tz if self.core is not None else "Asia/Ho_Chi_Minh"
        return ZoneInfo(tz_name)

    def _trigger_google_refresh(self, *, force: bool = False) -> None:
        if self.mcp is None:
            return
        now_m = self._time.monotonic()
        with self._lock:
            fresh = (now_m - self._google_fetched_at) < self.google_ttl_s
            if not force and fresh and self._google_status == "ready":
                return
            if self._google_fetching:
                return
            self._google_fetching = True
            self._google_status = "loading"
            self._google_error = None

        def _worker():
            tz = self._tz()
            try:
                raw = str(self.mcp.call_tool("gws_calendar_upcoming", {"days": 7}))
                parsed = parse_google_calendar_lines(raw, tz_name=tz.key or str(tz))
                synced_lbl = datetime.now(tz).strftime("%H:%M")
                with self._lock:
                    self._google_events = parsed
                    self._google_status = "ready"
                    self._google_error = None
                    self._google_fetched_at = self._time.monotonic()
                    self._google_synced_label = f"đồng bộ {synced_lbl} ({len(parsed)} sự kiện)"
                    self._google_fetching = False
            except Exception as exc:
                with self._lock:
                    self._google_status = "error"
                    self._google_error = str(exc)[:120]
                    self._google_fetching = False
            self.refresh_if_open(force_google=False)

        self._threading.Thread(target=_worker, name="alice-gcal-hud", daemon=True).start()

    def build_snapshot(
        self,
        *,
        view: Optional[str] = None,
        target_date: Optional[date] = None,
        include_done: Optional[bool] = None,
        now: Optional[datetime] = None,
        fetch_google: bool = True,
    ) -> Dict[str, Any]:
        from scheduler.expander import expand_items, expand_routines
        from scheduler.models import ensure_aware_utc

        tz = self._tz()
        now_local = (now.astimezone(tz) if (now and now.tzinfo) else
                     (now.replace(tzinfo=tz) if now else datetime.now(tz)))
        today = now_local.date()

        with self._state_lock:
            if view is not None:
                self._view = view
            if target_date is not None:
                self._target_date = target_date
            elif self._target_date is None:
                self._target_date = today
            if include_done is not None:
                self._include_done = bool(include_done)

            cur_view = self._view
            cur_date = self._target_date
            cur_include_done = self._include_done
            cur_sub_view = self._sub_view
            sel_id = self._selected_item_id
            sel_src = self._selected_source
            pending_draft = dict(self._pending_draft) if self._pending_draft else None
            suggested_slots = list(self._suggested_slots) if self._suggested_slots is not None else None
            conflict_report = dict(self._conflict_report) if self._conflict_report else None
            notice = self._notice
            error = self._error

        if fetch_google and self.mcp is not None:
            self._trigger_google_refresh(force=False)

        with self._lock:
            google_events = list(self._google_events)
            g_status = self._google_status
            g_error = self._google_error
            g_synced = self._google_synced_label

        last_audit_id = None
        if self.core is not None:
            with self.core.store.read() as conn:
                row = conn.execute(
                    "SELECT id FROM audit_log WHERE undone = 0 ORDER BY id DESC LIMIT 1"
                ).fetchone()
                if row is not None:
                    last_audit_id = int(row["id"])

        detail_item = None
        if cur_sub_view == "detail" and sel_id is not None:
            detail_item = self._load_detail_item(sel_id, sel_src, tz)
            if detail_item is None:
                cur_sub_view = None

        snapshot: Dict[str, Any] = {
            "view": cur_view,
            "target_date": cur_date.isoformat(),
            "day_label": f"{_WEEKDAY_VI[cur_date.weekday()]} {cur_date:%d/%m/%Y}",
            "is_today": cur_date == today,
            "now_minute": (now_local.hour * 60 + now_local.minute) if cur_date == today else None,
            "include_done": cur_include_done,
            "sub_view": cur_sub_view,
            "detail_item": detail_item,
            "pending_draft": pending_draft,
            "suggested_slots": suggested_slots,
            "conflict_report": conflict_report,
            "notice": notice,
            "error": error,
            "last_audit_id": last_audit_id,
            "google_status": g_status,
            "google_error": g_error,
            "google_synced_label": g_synced,
            "all_day_events": [],
            "timeline_events": [],
            "timeline_routines": [],
            "upcoming_days": [],
            "tasks": [],
        }

        if cur_view == "today" or cur_sub_view is None:
            self._populate_today(snapshot, cur_date, tz, google_events, expand_items, expand_routines, ensure_aware_utc)
        if cur_view == "upcoming":
            self._populate_upcoming(snapshot, today, tz, google_events, expand_items, ensure_aware_utc)
        if cur_view == "tasks":
            self._populate_tasks(snapshot, cur_include_done, tz)

        return snapshot

    def _populate_today(self, snapshot, cur_date, tz, google_events, expand_items, expand_routines, ensure_aware_utc):
        day_start_loc = datetime.combine(cur_date, datetime.min.time(), tzinfo=tz)
        day_end_loc = day_start_loc + timedelta(days=1)
        win_start = ensure_aware_utc(day_start_loc)
        win_end = ensure_aware_utc(day_end_loc)

        all_day: List[Dict[str, Any]] = []
        tl_events: List[Dict[str, Any]] = []
        tl_routines: List[Dict[str, Any]] = []

        if self.core is not None:
            items = expand_items(self.core.store, win_start, win_end, include_statuses=("SCHEDULED",))
            routines = expand_routines(self.core.store, win_start, win_end)
            item_lookup: Dict[int, Item] = {}
            for it in self.core.list_items():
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
        if self.legacy_scheduler is not None:
            try:
                legacy_rows = self.legacy_scheduler.list()
            except Exception:
                legacy_rows = []
            for row in legacy_rows:
                if row.get("kind") != "do":
                    continue
                try:
                    dt = datetime.fromisoformat(row["fire_at"])
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=tz)
                    else:
                        dt = dt.astimezone(tz)
                except (KeyError, ValueError):
                    continue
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
        snapshot["all_day_events"] = all_day
        snapshot["timeline_events"] = tl_events
        snapshot["timeline_routines"] = tl_routines

    def _populate_upcoming(self, snapshot, today, tz, google_events, expand_items, ensure_aware_utc):
        end_date = today + timedelta(days=7)
        win_start = ensure_aware_utc(datetime.combine(today, datetime.min.time(), tzinfo=tz))
        win_end = ensure_aware_utc(datetime.combine(end_date, datetime.min.time(), tzinfo=tz))

        grouped: Dict[str, List[Dict[str, Any]]] = {}

        if self.core is not None:
            occs = expand_items(self.core.store, win_start, win_end, include_statuses=("SCHEDULED",))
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

        if self.legacy_scheduler is not None:
            try:
                legacy_rows = self.legacy_scheduler.list()
            except Exception:
                legacy_rows = []
            for row in legacy_rows:
                if row.get("kind") != "do":
                    continue
                try:
                    dt = datetime.fromisoformat(row["fire_at"])
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=tz)
                    else:
                        dt = dt.astimezone(tz)
                except (KeyError, ValueError):
                    continue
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

        snapshot["upcoming_days"] = days_out

    def _populate_tasks(self, snapshot, include_done, tz):
        if self.core is None:
            return
        allowed = ("UNSCHEDULED", "SCHEDULED", "DONE") if include_done else ("UNSCHEDULED", "SCHEDULED")
        tasks_out = []
        for it in self.core.list_items(kind="TASK"):
            if it.status not in allowed:
                continue
            sched_lbl = None
            if it.status == "SCHEDULED" and it.start_utc:
                s_loc = parse_utc(it.start_utc, default_tz=self.core.config.tz).astimezone(tz)
                sched_lbl = f"{s_loc:%H:%M %d/%m}"
            dl_lbl = None
            if it.deadline_utc:
                d_loc = parse_utc(it.deadline_utc, default_tz=self.core.config.tz).astimezone(tz)
                dl_lbl = f"{d_loc:%d/%m}"
            elif it.date_local and it.status == "UNSCHEDULED":
                dl_lbl = it.date_local
            tasks_out.append({
                "item_id": it.id,
                "title": it.title,
                "status": it.status,
                "context_tag": it.context_tag,
                "priority": it.priority,
                "schedule_label": sched_lbl,
                "deadline_label": dl_lbl,
            })
        tasks_out.sort(key=lambda t: (1 if t["status"] == "DONE" else 0, t["priority"], t["item_id"] or 0))
        snapshot["tasks"] = tasks_out

    def _load_detail_item(self, item_id, source, tz) -> Optional[Dict[str, Any]]:
        if source == "legacy_do" and self.legacy_scheduler is not None:
            for row in self.legacy_scheduler.list():
                if str(row.get("id")) == str(item_id) and row.get("kind") == "do":
                    dt = datetime.fromisoformat(row["fire_at"])
                    return {
                        "item_id": row["id"],
                        "source": "legacy_do",
                        "kind": "ACTION",
                        "status": "SCHEDULED",
                        "title": row["message"],
                        "time_label": f"{dt:%H:%M %d/%m/%Y}",
                    }
            return None

        if self.core is None:
            return None
        try:
            it = self.core.get_item(int(item_id))
        except (LookupError, TypeError, ValueError):
            return None

        time_label = None
        if it.is_all_day and it.date_local:
            time_label = f"Cả ngày ({it.date_local})"
        elif it.start_utc and it.end_utc:
            s_loc = parse_utc(it.start_utc, default_tz=self.core.config.tz).astimezone(tz)
            e_loc = parse_utc(it.end_utc, default_tz=self.core.config.tz).astimezone(tz)
            time_label = f"{_WEEKDAY_VI[s_loc.weekday()]} {s_loc:%d/%m/%Y} · {s_loc:%H:%M}-{e_loc:%H:%M}"
        elif it.date_local:
            time_label = f"Hạn: {it.date_local}"

        pending_rem_id = None
        with self.core.store.read() as conn:
            rem_row = conn.execute(
                "SELECT id FROM reminders WHERE item_id = ? AND status IN ('PENDING', 'FIRED') "
                "ORDER BY fire_at_utc ASC LIMIT 1",
                (it.id,),
            ).fetchone()
            if rem_row is not None:
                pending_rem_id = int(rem_row["id"])

        return {
            "item_id": it.id,
            "source": "local",
            "kind": it.kind,
            "status": it.status,
            "title": it.title,
            "time_label": time_label,
            "context_tag": it.context_tag,
            "hardness": it.hardness,
            "flexibility": it.flexibility,
            "priority": it.priority,
            "duration_min": it.duration_min,
            "start_local_iso": (
                parse_utc(it.start_utc, default_tz=self.core.config.tz).astimezone(tz).strftime("%Y-%m-%d %H:%M")
                if it.start_utc else ""
            ),
            "pending_reminder_id": pending_rem_id,
        }

    def open_hud(self, *, view: Optional[str] = None, target_date: Optional[date] = None) -> None:
        with self._state_lock:
            self._visible = True
            self._sub_view = None
            self._notice = None
            self._error = None
        snap = self.build_snapshot(view=view, target_date=target_date, fetch_google=True)
        if self.bus is not None:
            self.bus.emit_schedule_hud(snap)

    def hide_hud(self) -> None:
        self.set_visible(False)
        if self.bus is not None:
            self.bus.emit_schedule_hud({"action": "hide"})

    def refresh_if_open(self, *, force_google: bool = False) -> None:
        if not self.is_visible() or self.bus is None:
            return
        if force_google and self.mcp is not None:
            self._trigger_google_refresh(force=True)
        snap = self.build_snapshot(fetch_google=False)
        self.bus.emit_schedule_hud(snap)

    def _check_and_suggest(
        self,
        *,
        start_utc: datetime,
        end_utc: datetime,
        context_tag: str,
        duration_min: int,
        exclude_item_id: Optional[int] = None,
    ):
        from scheduler.conflicts import check_conflicts
        from scheduler.suggest import suggest_slots

        tz = self._tz()
        report = check_conflicts(
            self.core.store, start_utc, end_utc, context_tag, exclude_item_id=exclude_item_id
        )
        if report.status == "OK":
            return report, []
        pref_loc = start_utc.astimezone(tz)
        res = suggest_slots(
            self.core.store,
            duration_min=duration_min,
            context_tag=context_tag,
            preferred_date=pref_loc.date(),
            preferred_start_utc=start_utc,
            config=self.core.config,
            exclude_item_id=exclude_item_id,
        )
        slots = [
            {
                "start_utc": s.start_utc.isoformat(),
                "end_utc": s.end_utc.isoformat(),
                "date": s.start_utc.astimezone(tz).date().isoformat(),
                "weekday": _WEEKDAY_VI[s.start_utc.astimezone(tz).weekday()],
                "range": f"{s.start_utc.astimezone(tz):%H:%M}-{s.end_utc.astimezone(tz):%H:%M}",
                "tier": s.tier,
                "warning_reason": s.warning_reason,
            }
            for s in res.slots
        ]
        rep_dict = {
            "status": report.status,
            "conflicts": [
                {
                    "severity": c.severity,
                    "title": c.blocker_title,
                    "range": f"{c.start_utc.astimezone(tz):%H:%M}-{c.end_utc.astimezone(tz):%H:%M}",
                }
                for c in report.conflicts
            ],
        }
        return rep_dict, slots

    def handle_action(
        self,
        request: Dict[str, Any],
        *,
        dialog_callbacks: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Handle HUD button/card clicks and return refreshed snapshot."""
        if not isinstance(request, dict):
            return self.build_snapshot(fetch_google=False)

        action = request.get("action")
        tz = self._tz()
        cbs = dialog_callbacks or {}

        with self._state_lock:
            self._notice = None
            self._error = None

        try:
            if action == "switch_view":
                with self._state_lock:
                    self._sub_view = None
                    self._suggested_slots = None
                    self._conflict_report = None
                    self._pending_draft = None
                return self.build_snapshot(view=request.get("view", "today"), fetch_google=True)

            if action == "shift_day":
                delta = int(request.get("delta", 0))
                today = datetime.now(tz).date()
                with self._state_lock:
                    base = self._target_date or today
                    self._target_date = today if delta == 0 else (base + timedelta(days=delta))
                    self._sub_view = None
                return self.build_snapshot(view="today", fetch_google=False)

            if action == "toggle_done":
                with self._state_lock:
                    self._include_done = not self._include_done
                return self.build_snapshot(view="tasks", fetch_google=False)

            if action == "refresh":
                if self.mcp is not None:
                    self._trigger_google_refresh(force=True)
                return self.build_snapshot(fetch_google=False)

            if action == "back_main":
                with self._state_lock:
                    self._sub_view = None
                    self._selected_item_id = None
                    self._selected_source = None
                    self._suggested_slots = None
                    self._conflict_report = None
                    self._pending_draft = None
                return self.build_snapshot(fetch_google=False)

            if action == "select_item":
                if request.get("source") == "google" or request.get("item_id") is None:
                    with self._state_lock:
                        self._error = "Sự kiện Google Calendar chỉ đọc."
                    return self.build_snapshot(fetch_google=False)
                with self._state_lock:
                    self._sub_view = "detail"
                    self._selected_item_id = request.get("item_id")
                    self._selected_source = request.get("source", "local")
                    self._suggested_slots = None
                    self._conflict_report = None
                return self.build_snapshot(fetch_google=False)

            if self.core is None:
                with self._state_lock:
                    self._error = "Lõi lập lịch chưa sẵn sàng."
                return self.build_snapshot(fetch_google=False)

            if action == "complete_item":
                it = self.core.get_item(int(request["item_id"]))
                self.core.complete_item(it.id, expected_version=it.version, actor="user")
                with self._state_lock:
                    self._sub_view = None
                    self._notice = f"Đã hoàn thành: {it.title}."

            elif action == "snooze_item":
                mins = int(request.get("minutes", 10))
                rem_id = int(request["reminder_id"])
                until_utc = datetime.now(tz) + timedelta(minutes=mins)
                self.core.reminder_engine.snooze(rem_id, until_utc)
                with self._state_lock:
                    self._sub_view = None
                    self._notice = f"Đã hoãn nhắc {mins} phút."

            elif action == "cancel_item":
                it = self.core.get_item(int(request["item_id"]))
                confirm_fn = cbs.get("confirm_cancel")
                if confirm_fn and not confirm_fn(it.title):
                    return self.build_snapshot(fetch_google=False)
                self.core.cancel_item(it.id, expected_version=it.version, actor="user")
                with self._state_lock:
                    self._sub_view = None
                    self._notice = f"Đã huỷ: {it.title}."

            elif action == "cancel_legacy_do":
                if self.legacy_scheduler is not None:
                    self.legacy_scheduler.cancel(str(request["item_id"]))
                with self._state_lock:
                    self._sub_view = None
                    self._notice = "Đã huỷ lệnh hẹn tự làm."

            elif action == "undo":
                res = self.core.undo(int(request["audit_id"]), actor="user")
                with self._state_lock:
                    self._sub_view = None
                    if res.get("ok") or res.get("undone"):
                        self._notice = "Đã hoàn tác thay đổi gần nhất."
                    else:
                        self._error = str(res.get("reason") or "Không thể hoàn tác.")

            elif action == "suggest_for_item":
                from scheduler.suggest import suggest_slots

                it = self.core.get_item(int(request["item_id"]))
                pref_date = (
                    parse_utc(it.start_utc, default_tz=self.core.config.tz).astimezone(tz).date()
                    if it.start_utc else datetime.now(tz).date()
                )
                pref_start = parse_utc(it.start_utc, default_tz=self.core.config.tz) if it.start_utc else None
                res = suggest_slots(
                    self.core.store,
                    duration_min=it.duration_min,
                    context_tag=it.context_tag,
                    preferred_date=pref_date,
                    preferred_start_utc=pref_start,
                    config=self.core.config,
                    exclude_item_id=it.id,
                )
                slots = [
                    {
                        "start_utc": s.start_utc.isoformat(),
                        "end_utc": s.end_utc.isoformat(),
                        "date": s.start_utc.astimezone(tz).date().isoformat(),
                        "weekday": _WEEKDAY_VI[s.start_utc.astimezone(tz).weekday()],
                        "range": f"{s.start_utc.astimezone(tz):%H:%M}-{s.end_utc.astimezone(tz):%H:%M}",
                        "tier": s.tier,
                        "warning_reason": s.warning_reason,
                    }
                    for s in res.slots
                ]
                with self._state_lock:
                    self._sub_view = "detail"
                    self._selected_item_id = it.id
                    self._selected_source = "local"
                    self._suggested_slots = slots

            elif action == "apply_slot":
                it = self.core.get_item(int(request["item_id"]))
                s_dt = parse_utc(request["start_utc"], default_tz=self.core.config.tz)
                e_dt = parse_utc(request["end_utc"], default_tz=self.core.config.tz)
                if it.status == "UNSCHEDULED":
                    self.core.update_item(
                        it.id,
                        expected_version=it.version,
                        status="SCHEDULED",
                        start_utc=s_dt,
                        end_utc=e_dt,
                        actor="user",
                        reason="Xếp giờ qua HUD",
                    )
                else:
                    self.core.move_item(
                        it.id,
                        s_dt,
                        e_dt,
                        expected_version=it.version,
                        actor="user",
                        reason="Dời qua slot gợi ý HUD",
                    )
                with self._state_lock:
                    self._sub_view = None
                    self._suggested_slots = None
                    self._target_date = s_dt.astimezone(tz).date()
                    self._notice = f"Đã dời '{it.title}' sang {s_dt.astimezone(tz):%H:%M %d/%m}."

            elif action == "open_edit_time":
                it = self.core.get_item(int(request["item_id"]))
                prompt_edit = cbs.get("prompt_edit_time")
                if not prompt_edit:
                    return self.build_snapshot(fetch_google=False)
                edited = prompt_edit(self._load_detail_item(it.id, "local", tz))
                if not edited:
                    return self.build_snapshot(fetch_google=False)
                s_loc = datetime.strptime(edited["start_local"], "%Y-%m-%d %H:%M").replace(tzinfo=tz)
                dur = max(1, int(edited.get("duration_min") or it.duration_min))
                e_loc = s_loc + timedelta(minutes=dur)
                res_check, slots = self._check_and_suggest(
                    start_utc=s_loc, end_utc=e_loc, context_tag=it.context_tag,
                    duration_min=dur, exclude_item_id=it.id,
                )
                if not isinstance(res_check, dict):  # ConflictReport with OK
                    self.core.move_item(
                        it.id, s_loc, e_loc, expected_version=it.version, actor="user", reason="Sửa giờ trên HUD"
                    )
                    with self._state_lock:
                        self._sub_view = None
                        self._target_date = s_loc.date()
                        self._notice = f"Đã cập nhật giờ cho '{it.title}'."
                else:
                    with self._state_lock:
                        self._sub_view = "conflict"
                        self._pending_draft = {
                            "mode": "edit",
                            "item_id": it.id,
                            "version": it.version,
                            "title": it.title,
                            "kind": it.kind,
                            "context_tag": it.context_tag,
                            "duration_min": dur,
                            "start_utc": s_loc.isoformat(),
                            "end_utc": e_loc.isoformat(),
                            "time_label": f"{s_loc:%d/%m/%Y %H:%M}-{e_loc:%H:%M}",
                        }
                        self._conflict_report = res_check
                        self._suggested_slots = slots

            elif action == "open_create":
                prompt_create = cbs.get("prompt_create")
                if not prompt_create:
                    return self.build_snapshot(fetch_google=False)
                draft = prompt_create(self._target_date or datetime.now(tz).date())
                if not draft or not (draft.get("title") or "").strip():
                    return self.build_snapshot(fetch_google=False)
                title = draft["title"].strip()
                kind = draft.get("kind", "TASK")
                ctx_tag = draft.get("context_tag", "personal")
                flex = draft.get("flexibility", "MOVABLE")
                dur = max(1, int(draft.get("duration_min") or 30))
                start_raw = (draft.get("start_local") or "").strip()
                if not start_raw:
                    self.core.create_item(
                        kind="TASK", title=title, context_tag=ctx_tag, status="UNSCHEDULED",
                        flexibility=flex, duration_min=dur, actor="user",
                    )
                    with self._state_lock:
                        self._sub_view = None
                        self._view = "tasks"
                        self._notice = f"Đã thêm việc: {title}."
                else:
                    s_loc = datetime.strptime(start_raw, "%Y-%m-%d %H:%M").replace(tzinfo=tz)
                    e_loc = s_loc + timedelta(minutes=dur)
                    res_check, slots = self._check_and_suggest(
                        start_utc=s_loc, end_utc=e_loc, context_tag=ctx_tag, duration_min=dur
                    )
                    if not isinstance(res_check, dict):
                        self.core.create_item(
                            kind=kind, title=title, context_tag=ctx_tag, status="SCHEDULED",
                            flexibility=flex, duration_min=dur, start_utc=s_loc, end_utc=e_loc, actor="user",
                        )
                        with self._state_lock:
                            self._sub_view = None
                            self._target_date = s_loc.date()
                            self._notice = f"Đã tạo: {title}."
                    else:
                        with self._state_lock:
                            self._sub_view = "conflict"
                            self._pending_draft = {
                                "mode": "create",
                                "title": title,
                                "kind": kind,
                                "context_tag": ctx_tag,
                                "flexibility": flex,
                                "duration_min": dur,
                                "start_utc": s_loc.isoformat(),
                                "end_utc": e_loc.isoformat(),
                                "time_label": f"{s_loc:%d/%m/%Y %H:%M}-{e_loc:%H:%M}",
                            }
                            self._conflict_report = res_check
                            self._suggested_slots = slots

            elif action in ("commit_draft_slot", "force_commit_draft"):
                with self._state_lock:
                    draft = dict(self._pending_draft or {})
                if not draft:
                    return self.build_snapshot(fetch_google=False)
                s_dt = parse_utc(
                    request["start_utc"] if action == "commit_draft_slot" else draft["start_utc"],
                    default_tz=self.core.config.tz,
                )
                e_dt = parse_utc(
                    request["end_utc"] if action == "commit_draft_slot" else draft["end_utc"],
                    default_tz=self.core.config.tz,
                )
                if draft.get("mode") == "edit":
                    self.core.move_item(
                        int(draft["item_id"]), s_dt, e_dt,
                        expected_version=int(draft["version"]), actor="user", reason="Cập nhật qua HUD",
                    )
                else:
                    self.core.create_item(
                        kind=draft.get("kind", "TASK"),
                        title=draft["title"],
                        context_tag=draft.get("context_tag", "personal"),
                        status="SCHEDULED",
                        flexibility=draft.get("flexibility", "MOVABLE"),
                        duration_min=int(draft.get("duration_min", 30)),
                        start_utc=s_dt,
                        end_utc=e_dt,
                        actor="user",
                    )
                with self._state_lock:
                    self._sub_view = None
                    self._pending_draft = None
                    self._conflict_report = None
                    self._suggested_slots = None
                    self._target_date = s_dt.astimezone(tz).date()
                    self._notice = f"Đã lưu '{draft['title']}'."

        except Exception as exc:
            with self._state_lock:
                self._error = str(exc)

        return self.build_snapshot(fetch_google=False)

