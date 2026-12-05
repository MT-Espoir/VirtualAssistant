"""Pydantic LLM contracts, privacy calendar context, and response verification."""

import re
import unicodedata
from datetime import datetime, timedelta
from typing import Any, Dict, List, Literal, Optional
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator

from scheduler.models import DEFAULT_TZ

_WEEKDAY_VI = (
    "Thứ Hai",
    "Thứ Ba",
    "Thứ Tư",
    "Thứ Năm",
    "Thứ Sáu",
    "Thứ Bảy",
    "Chủ Nhật",
)

_WEEKDAY_CODES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

_CLOCK_TIME_RE = re.compile(
    r"(?<!\d)(\d{1,2})\s*(?::(?=\d{2})\s*(\d{2})|(?:giờ|h|g)(?![^\W\d_])\s*(\d{2})?)"
    r"(?:\s*(chiều|tối|đêm|trưa|sáng|pm|am)(?![^\W\d_]))?(?!\d)",
    re.IGNORECASE,
)


class DateSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["absolute", "day_offset", "weekday", "month_day"]
    iso: Optional[str] = None
    n: Optional[int] = None
    weekday: Optional[Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]] = None
    week_offset: Optional[int] = 0
    month: Optional[int] = Field(default=None, ge=1, le=12)
    day: Optional[int] = Field(default=None, ge=1, le=31)

    @model_validator(mode="after")
    def _validate_shape(self) -> "DateSpec":
        if self.type == "absolute" and not self.iso:
            raise ValueError("DateSpec type='absolute' requires 'iso'")
        if self.type == "day_offset" and self.n is None:
            raise ValueError("DateSpec type='day_offset' requires 'n'")
        if self.type == "weekday" and not self.weekday:
            raise ValueError("DateSpec type='weekday' requires 'weekday'")
        if self.type == "month_day" and (self.month is None or self.day is None):
            raise ValueError("DateSpec type='month_day' requires 'month' and 'day'")
        return self


class TimeSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["clock", "window", "relative_to"]
    hh: Optional[int] = Field(default=None, ge=0, le=23)
    mm: Optional[int] = Field(default=0, ge=0, le=59)
    label: Optional[
        Literal["early_morning", "morning", "noon", "afternoon", "evening", "night"]
    ] = None
    anchor_item: Optional[str] = None
    offset_min: Optional[int] = None

    @model_validator(mode="after")
    def _validate_shape(self) -> "TimeSpec":
        if self.type == "clock" and self.hh is None:
            raise ValueError("TimeSpec type='clock' requires 'hh'")
        if self.type == "window" and not self.label:
            raise ValueError("TimeSpec type='window' requires 'label'")
        if self.type == "relative_to" and (
            not self.anchor_item or self.offset_min is None
        ):
            raise ValueError(
                "TimeSpec type='relative_to' requires 'anchor_item' and 'offset_min'"
            )
        return self


class TargetQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title_keywords: List[str] = Field(default_factory=list)
    date: Optional[DateSpec] = None
    reference: Optional[Literal["last"]] = None

    @model_validator(mode="after")
    def _validate_target(self) -> "TargetQuery":
        if not self.title_keywords and self.date is None and self.reference is None:
            raise ValueError(
                "TargetQuery requires at least one of title_keywords, date, or reference"
            )
        return self


class TaskIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: Literal[
        "add_task",
        "add_event",
        "move_item",
        "cancel_item",
        "query_free_slots",
        "set_day_override",
        "snooze_reminder",
        "complete_task",
        "list_schedule",
        "undo",
    ]
    title: Optional[str] = None
    date: Optional[DateSpec] = None
    time: Optional[TimeSpec] = None
    duration_min: int = Field(default=30, ge=1, le=24 * 60)
    context_tag: str = "personal"
    flexibility: Literal["fixed", "movable", "FIXED", "MOVABLE"] = "movable"
    hardness: Optional[Literal["strict", "soft", "STRICT", "SOFT"]] = None
    priority: int = Field(default=3, ge=1, le=5)
    travel_before_min: int = Field(default=0, ge=0, le=360)
    travel_after_min: int = Field(default=0, ge=0, le=360)
    is_all_day: bool = False
    rrule: Optional[str] = None
    target_query: Optional[TargetQuery] = None
    new_date: Optional[DateSpec] = None
    new_time: Optional[TimeSpec] = None
    override_mode: Optional[Literal["disable", "replace"]] = None
    replace_with_context: Optional[str] = None
    confirm_sleep_override: bool = False
    snooze_minutes: Optional[int] = Field(default=None, ge=1, le=24 * 60)
    audit_id: Optional[int] = None

    @model_validator(mode="after")
    def _validate_intent_fields(self) -> "TaskIntent":
        if self.intent in ("add_task", "add_event") and not (self.title or "").strip():
            raise ValueError(f"intent '{self.intent}' requires non-empty 'title'")
        if self.intent in ("move_item", "cancel_item", "complete_task") and self.target_query is None:
            raise ValueError(f"intent '{self.intent}' requires 'target_query'")
        if self.intent == "set_day_override":
            if self.date is None or self.override_mode is None:
                raise ValueError("intent 'set_day_override' requires 'date' and 'override_mode'")
        return self


class ResolvedDateOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    date: str
    weekday: str
    range: Optional[str] = None


class ConflictOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    with_title: str = Field(alias="with")
    severity: Literal["OK", "WARN", "CONFLICT"]
    range: str

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class CandidateSlotOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    range: str
    date: Optional[str] = None
    weekday: Optional[str] = None
    tier: Literal[1, 2]
    warning_reason: Optional[str] = None


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["OK", "WARN", "CONFLICT", "NEEDS_CLARIFICATION", "NOT_FOUND", "NO_SLOT"]
    resolved: Optional[ResolvedDateOutput] = None
    conflicts: List[ConflictOutput] = Field(default_factory=list)
    candidate_slots: List[CandidateSlotOutput] = Field(default_factory=list)
    listed_ranges: List[str] = Field(default_factory=list)
    needs_confirmation: bool = False
    echo_back: Optional[str] = None
    message: Optional[str] = None


def build_14day_calendar_context(
    now: Optional[datetime] = None,
    tz_name: str = DEFAULT_TZ,
) -> Dict[str, Any]:
    """Privacy-preserving 14-day calendar context (no personal events)."""
    tz = ZoneInfo(tz_name)
    current = (now or datetime.now(tz))
    if current.tzinfo is None:
        current = current.replace(tzinfo=tz)
    else:
        current = current.astimezone(tz)

    mapping: List[Dict[str, str]] = []
    for offset in range(14):
        day = (current + timedelta(days=offset)).date()
        mapping.append(
            {
                "date": day.isoformat(),
                "weekday": _WEEKDAY_VI[day.weekday()],
                "code": _WEEKDAY_CODES[day.weekday()],
            }
        )
    return {
        "now_local": current.isoformat(timespec="minutes"),
        "today_date": current.date().isoformat(),
        "today_weekday": _WEEKDAY_VI[current.weekday()],
        "tz": tz_name,
        "calendar_14_days": mapping,
    }


def format_14day_calendar_prompt(
    now: Optional[datetime] = None,
    tz_name: str = DEFAULT_TZ,
) -> str:
    ctx = build_14day_calendar_context(now=now, tz_name=tz_name)
    lines = [
        f"Hiện tại: {ctx['now_local']} ({ctx['today_weekday']}, tz={ctx['tz']}).",
        "Bảng ngày -> thứ (14 ngày tới):",
    ]
    for row in ctx["calendar_14_days"]:
        lines.append(f"- {row['date']}: {row['weekday']} ({row['code']})")
    return "\n".join(lines)


def _normalize_hhmm(hh: int, mm: int) -> Optional[str]:
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return f"{hh:02d}:{mm:02d}"


def extract_clock_times(text: str) -> List[str]:
    """Extract HH:MM strings mentioned in text (NFC-normalized, avoiding non-time units)."""
    norm_text = unicodedata.normalize("NFC", text or "")
    found: List[str] = []
    for match in _CLOCK_TIME_RE.finditer(norm_text):
        hh = int(match.group(1))
        mm_raw = match.group(2) if match.group(2) is not None else match.group(3)
        mm = int(mm_raw or 0)
        period = (match.group(4) or "").lower()
        if period in ("chiều", "tối", "pm") and 1 <= hh <= 11:
            hh += 12
        elif period in ("đêm", "sáng", "am") and hh == 12:
            hh = 0
        elif period == "đêm" and 10 <= hh <= 11:
            hh += 12
        norm = _normalize_hhmm(hh, mm)
        if norm and norm not in found:
            found.append(norm)
    return found


def allowed_times_from_decision(decision: Decision) -> set[str]:
    allowed: set[str] = set()
    sources: List[str] = []
    if decision.resolved and decision.resolved.range:
        sources.append(decision.resolved.range)
    for c in decision.conflicts:
        sources.append(c.range)
    for s in decision.candidate_slots:
        sources.append(s.range)
    sources.extend(decision.listed_ranges)
    for src in sources:
        for t in extract_clock_times(src):
            allowed.add(t)
    return allowed


def verify_response_times(response_text: str, decision: Decision) -> bool:
    """Section 10.3: ensure LLM response does not invent any clock time absent from Decision."""
    mentioned = extract_clock_times(response_text)
    if not mentioned:
        return True
    allowed = allowed_times_from_decision(decision)
    return all(t in allowed for t in mentioned)


def render_decision_fallback(decision: Decision) -> str:
    """Deterministic Vietnamese response when LLM fails or violates time rules."""
    if decision.echo_back and decision.needs_confirmation and decision.status in ("OK", "WARN"):
        if decision.status == "WARN" and decision.conflicts:
            reasons = ", ".join(c.with_title for c in decision.conflicts)
            return f"Lưu ý trùng ngữ cảnh ({reasons}). {decision.echo_back}"
        return decision.echo_back

    if decision.status == "CONFLICT":
        parts = []
        if decision.conflicts:
            c_txt = "; ".join(f"{c.with_title} ({c.range})" for c in decision.conflicts)
            parts.append(f"Khung giờ bị trùng với: {c_txt}.")
        if decision.candidate_slots:
            s_txt = "; ".join(
                f"{(s.weekday + ' ' + s.date + ' ') if s.date and s.weekday else ''}{s.range}"
                + (f" (lưu ý: {s.warning_reason})" if s.warning_reason else "")
                for s in decision.candidate_slots
            )
            parts.append(f"Các khung giờ gợi ý: {s_txt}.")
        else:
            parts.append("Không tìm thấy khung giờ trống phù hợp.")
        return " ".join(parts)

    if decision.status == "NO_SLOT":
        return decision.message or "Không tìm thấy khung giờ phù hợp trong chân trời tìm kiếm."

    if decision.status in ("NEEDS_CLARIFICATION", "NOT_FOUND"):
        return decision.message or "Tôi cần thêm thông tin rõ hơn để thực hiện."

    return decision.message or decision.echo_back or "Đã xử lý yêu cầu lịch."
