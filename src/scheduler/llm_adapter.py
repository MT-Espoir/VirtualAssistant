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
    collect_action_items,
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
    return bucket if bucket is not None else []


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
    m_ruoi = re.match(
        r"^(\d{1,2})(?:\s*(?:gio|h|g)\s*|\s+)ruoi"
        r"(?:\s*(chieu|toi|dem|trua|sang|pm|am))?$",
        low,
    )
    if m_ruoi:
        hh = _apply_vi_period(int(m_ruoi.group(1)), m_ruoi.group(2) or "")
        return {"type": "clock", "hh": hh, "mm": 30}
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


def _resolve_clock_pair_duration(
    start_norm: Any,
    end_norm: Any,
    fallback: Any,
) -> tuple[Any, Optional[int]]:
    s_min = _clock_minutes(start_norm)
    e_min = _clock_minutes(end_norm)
    if s_min is not None and e_min is not None:
        if e_min > s_min:
            return start_norm, e_min - s_min
        return {**dict(start_norm), "end_time": end_norm}, None
    return fallback, None


_RANGE_STR_RE = re.compile(
    r"^(?:tu\s+)?(.+?)(?:\s*[-–~]\s*|\s+(?:cho\s+den|den|toi|to)\s+)(.+)$"
)
_RANGE_START_KEYS = ("start_time", "start", "from")
_RANGE_END_KEYS = ("end_time", "end", "to")
_ATTACHED_END_KEYS = (
    "end_time", "end", "to", "end_hh", "end_hour",
    "end_mm", "end_minute", "end_min", "end_period", "end_ampm",
)
_RANGE_TYPES = ("", "clock", "clock_range", "range", "time_range")


def _first_present(d: Dict[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        if key in d:
            return d[key]
    return None


def _unwrap_time_range(val: Any) -> tuple[Any, Optional[int]]:
    """Normalize a time arg or {start_time, end_time} range into (TimeSpec dict, duration_min)."""
    if isinstance(val, dict):
        d = {k: v for k, v in val.items() if v is not None}
        ttype = str(d.get("type") or "").strip().lower()
        if ttype in _RANGE_TYPES and any(k in d for k in _RANGE_START_KEYS):
            start_raw = _first_present(d, _RANGE_START_KEYS)
            end_raw = _first_present(d, _RANGE_END_KEYS)
            start_norm = _normalize_time_arg(start_raw)
            if end_raw is None:
                return start_norm, None
            end_norm = _normalize_time_arg(end_raw)
            return _resolve_clock_pair_duration(start_norm, end_norm, d)
        if ttype in _RANGE_TYPES and any(
            k in d for k in ("end_time", "end", "to", "end_hh", "end_hour")
        ):
            start_dict = {k: v for k, v in d.items() if k not in _ATTACHED_END_KEYS}
            if ttype in ("clock_range", "range", "time_range"):
                start_dict["type"] = "clock"
            start_norm = _normalize_time_arg(start_dict)
            end_raw = _first_present(d, _RANGE_END_KEYS)
            if end_raw is not None:
                end_norm = _normalize_time_arg(end_raw)
            else:
                end_dict: Dict[str, Any] = {
                    "hh": d["end_hh"] if "end_hh" in d else d.get("end_hour"),
                }
                end_mm = _first_present(d, ("end_mm", "end_minute", "end_min"))
                if end_mm is not None:
                    end_dict["mm"] = end_mm
                end_per = _first_present(d, ("end_period", "end_ampm"))
                if end_per is not None:
                    end_dict["period"] = end_per
                end_norm = _normalize_time_arg(end_dict)
            return _resolve_clock_pair_duration(start_norm, end_norm, d)
        str_cand = d.get("time") or d.get("clock") or d.get("value")
        if (
            isinstance(str_cand, str)
            and ttype in ("", "clock", "window")
            and "hh" not in d
            and "hour" not in d
        ):
            parsed, inferred_dur = _unwrap_time_range(str_cand)
            if isinstance(parsed, dict):
                return parsed, inferred_dur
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


_PERIOD_PAT = r"(?:chieu|toi|dem|trua|sang|pm|am)\b"
_EXPLICIT_CLOCK_PAT = (
    rf"(?:"
    rf"\d{{1,2}}:\d{{2}}(?:\s*{_PERIOD_PAT})?"
    rf"|\d{{1,2}}\s*(?:gio|h|g)(?:\b|(?=\d|ruoi\b))(?:\s*(?:\d{{1,2}}(?:\s*(?:phut|p)\b)?|ruoi\b))?(?:\s*{_PERIOD_PAT})?"
    rf"|\d{{1,2}}\s+ruoi\b(?:\s*{_PERIOD_PAT})?"
    rf"|\d{{1,2}}\s*{_PERIOD_PAT}"
    rf")"
)
_TEXT_RANGE_RE = re.compile(
    rf"(?<![\d/])"
    rf"(?:"
    rf"\btu\s+(?P<start_bare>\d{{1,2}})"
    rf"|(?:\btu\s+)?(?P<start>{_EXPLICIT_CLOCK_PAT})"
    rf")"
    rf"(?:\s*[-–~]\s*|\s+(?:cho\s+den|den|toi|to)\s+)"
    rf"(?P<end>{_EXPLICIT_CLOCK_PAT})"
    rf"(?![\d/])"
)


def _parse_vi_clock_token(tok: str) -> Optional[tuple[int, int, str]]:
    """Parse a normalized Vietnamese clock token into (raw_hh, mm, period)."""
    s = tok.strip()
    m = re.fullmatch(r"(\d{1,2}):(\d{2})(?:\s*(chieu|toi|dem|trua|sang|pm|am))?", s)
    if m:
        return int(m.group(1)), int(m.group(2)), m.group(3) or ""
    m = re.fullmatch(
        r"(\d{1,2})\s*(?:gio|h|g)\s*(?:(\d{1,2})(?:\s*(?:phut|p))?|(ruoi))?"
        r"(?:\s*(chieu|toi|dem|trua|sang|pm|am))?",
        s,
    )
    if m:
        mm = 30 if m.group(3) else int(m.group(2) or 0)
        return int(m.group(1)), mm, m.group(4) or ""
    m = re.fullmatch(r"(\d{1,2})\s+ruoi(?:\s*(chieu|toi|dem|trua|sang|pm|am))?", s)
    if m:
        return int(m.group(1)), 30, m.group(2) or ""
    m = re.fullmatch(r"(\d{1,2})(?:\s*(chieu|toi|dem|trua|sang|pm|am))?", s)
    if m:
        return int(m.group(1)), 0, m.group(2) or ""
    return None


def enrich_smart_schedule_args_from_text(
    raw_args: Dict[str, Any],
    user_text: str,
) -> Dict[str, Any]:
    """Preserve explicit user time-range duration when LLM omits duration_min on smart_schedule."""
    if not isinstance(raw_args, dict) or not user_text:
        return raw_args
    intent = raw_args.get("intent")
    if intent not in ("add_task", "add_event", "move_item"):
        return raw_args
    if raw_args.get("duration_min") is not None:
        return raw_args
    if raw_args.get("end_time") is not None or raw_args.get("new_end_time") is not None:
        return raw_args

    raw_time = (
        raw_args.get("new_time")
        if intent == "move_item" and raw_args.get("new_time") is not None
        else raw_args.get("time")
    )
    norm_time, inferred_dur = _unwrap_time_range(raw_time)
    if inferred_dur is not None:
        return raw_args
    args_start_min = _clock_minutes(norm_time)
    if args_start_min is None:
        return raw_args

    norm_text = normalize_vi(user_text)
    valid_ranges: List[tuple[int, int]] = []
    for match in _TEXT_RANGE_RE.finditer(norm_text):
        start_tok = match.group("start_bare") or match.group("start")
        end_tok = match.group("end")
        if not start_tok or not end_tok:
            continue
        parsed_start = _parse_vi_clock_token(start_tok)
        parsed_end = _parse_vi_clock_token(end_tok)
        if parsed_start is None or parsed_end is None:
            continue

        s_hh_raw, s_mm, s_period = parsed_start
        e_hh_raw, e_mm, e_period = parsed_end
        s_hh = _apply_vi_period(s_hh_raw, s_period)
        e_hh = _apply_vi_period(e_hh_raw, e_period)
        if not (0 <= s_hh <= 23 and 0 <= s_mm <= 59 and 0 <= e_hh <= 23 and 0 <= e_mm <= 59):
            continue

        s_min = s_hh * 60 + s_mm
        if (
            not s_period
            and e_period in ("chieu", "toi", "pm")
            and 1 <= s_hh_raw <= e_hh_raw <= 11
        ):
            pm_start = (s_hh_raw + 12) * 60 + s_mm
            if args_start_min == pm_start:
                s_min = pm_start

        e_min = e_hh * 60 + e_mm
        if e_min <= s_min and not e_period and 1 <= e_hh_raw <= 11:
            cand_end = (e_hh_raw + 12) * 60 + e_mm
            if cand_end > s_min:
                e_min = cand_end

        if 0 <= s_min < e_min < 24 * 60:
            valid_ranges.append((s_min, e_min))

    if len(valid_ranges) == 1 and valid_ranges[0][0] == args_start_min:
        raw_args["duration_min"] = valid_ranges[0][1] - valid_ranges[0][0]
    return raw_args


_TARGET_TEXT_KEYS = (
    "title", "keyword", "keywords", "query", "name", "item", "item_title",
    "event", "task", "text", "q",
)
_LAST_REF_ALIASES = frozenset({"last", "previous", "vua roi", "vua xong", "gan nhat"})
_WILDCARD_TARGET_KEYWORDS = frozenset({"*", "**", ".*", "all", "any", "tat ca", "toan bo"})


def _is_wildcard_keyword(text: str) -> bool:
    return normalize_vi(text) in _WILDCARD_TARGET_KEYWORDS or text.strip() in _WILDCARD_TARGET_KEYWORDS


def _normalize_target_arg(val: Any) -> Any:
    if isinstance(val, str):
        kw = val.strip()
        return {"title_keywords": [kw]} if kw and not _is_wildcard_keyword(kw) else None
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
        kws = [k for k in kws if not _is_wildcard_keyword(k)]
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
    for end_key in ("new_end_time", "end_time"):
        if end_key in data:
            target_time_key = (
                "new_time"
                if (end_key == "new_end_time" or data.get("new_time") is not None)
                else "time"
            )
            s_min = _clock_minutes(data.get(target_time_key))
            e_min = _clock_minutes(_normalize_time_arg(data[end_key]))
            if s_min is not None and e_min is not None and e_min > s_min:
                data.pop(end_key)
                if data.get("duration_min") is None:
                    data["duration_min"] = e_min - s_min
    if "target_query" in data:
        data["target_query"] = _normalize_target_arg(data["target_query"])
    if data.get("intent") in ("list_schedule", "query_free_slots") and data.get("date") is None:
        tq_existing = data.get("target_query")
        if isinstance(tq_existing, dict) and tq_existing.get("date") is not None:
            data["date"] = tq_existing["date"]
    intent_name = data.get("intent")
    if intent_name in ("move_item", "cancel_item", "complete_task"):
        tq_existing = data.get("target_query")
        can_pop_date_to_target = (
            data.get("date") is not None
            and (intent_name != "move_item" or data.get("new_date") is not None)
        )
        if not tq_existing:
            tq: Dict[str, Any] = {}
            title_val = str(data.get("title") or "").strip()
            if title_val and not _is_wildcard_keyword(title_val):
                tq["title_keywords"] = [title_val]
            if can_pop_date_to_target:
                tq["date"] = data.pop("date")
            if tq:
                data["target_query"] = tq
        elif (
            isinstance(tq_existing, dict)
            and tq_existing.get("date") is None
            and can_pop_date_to_target
        ):
            tq_existing["date"] = data.pop("date")
    return TaskIntent.model_validate(data)


def _build_intent_for_core(
    core: Optional[SchedulerService],
    raw_args: Dict[str, Any],
) -> TaskIntent:
    """Build TaskIntent, filling target_query={'reference': 'last'} when memory is valid."""
    args = dict(raw_args or {})
    intent_name = args.get("intent")
    has_explicit_target = bool(args.get("target_query")) or bool(str(args.get("title") or "").strip())
    has_source_date = (
        args.get("date") is not None
        if intent_name in ("cancel_item", "complete_task")
        else (args.get("date") is not None and args.get("new_date") is not None)
    )
    if (
        intent_name in ("move_item", "cancel_item", "complete_task")
        and not has_explicit_target
        and not has_source_date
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
            "target_query={'title_keywords':['từ khóa']} hoặc {'date':{'type':'absolute','iso':'YYYY-MM-DD'}} hoặc {'reference':'last'}."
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


def list_core_reminders(core: SchedulerService) -> str:
    """List pending reminders and scheduled ACTION items from SchedulerService."""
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

    for task in collect_action_items(core, tz):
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


def cancel_core_reminder(core: SchedulerService, task_id: str) -> str:
    """Cancel a reminder or scheduled ACTION by item id or action_task_id."""
    raw = str(task_id or "").strip()
    if raw.isdigit():
        try:
            core.cancel_item(int(raw), actor="llm")
            return "Đã hủy lịch nhắc."
        except LookupError:
            pass
    if core.cancel_action(raw, actor="llm"):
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


_SCHEDULE_TOOL_NAMES = frozenset({
    "schedule_reminder",
    "schedule_action",
    "list_reminders",
    "cancel_reminder",
    "smart_schedule",
})


class SchedulerTurnGuard:
    """Fixed 3-method turn guard keeping schedule prompt/verification out of Agent."""

    def prompt_suffix(self, tools) -> str:
        from scheduler.llm_contract import format_14day_calendar_prompt
        has_sched = any(spec.get("name") in _SCHEDULE_TOOL_NAMES for spec in (tools or ()))
        return ("\n\n" + format_14day_calendar_prompt()) if has_sched else ""

    def scope(self):
        return turn_decision_scope()

    def verify(self, reply: str) -> str:
        decs = current_turn_decisions()
        if decs and not verify_turn_response_times(reply, decs):
            return fallback_for_turn_decisions(decs)
        return reply
