"""Deterministic date/time resolver, validation, and Vietnamese echo-back."""

import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple, Union
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from scheduler.expander import expand_items, expand_routines
from scheduler.llm_contract import (
    _WEEKDAY_CODES,
    _WEEKDAY_VI,
    DateSpec,
    TaskIntent,
    TimeSpec,
)
from scheduler.models import DEFAULT_TZ, SchedulerConfig, ensure_aware_utc
from scheduler.store import SchedulerStore


class TimeResolutionError(Exception):
    """Structured error raised when a date/time specification cannot be resolved."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ResolvedTime:
    """Deterministic UTC resolution of a DateSpec + TimeSpec (or TaskIntent)."""

    target_date: date
    start_utc: Optional[datetime] = None
    end_utc: Optional[datetime] = None
    is_all_day: bool = False
    is_window: bool = False
    window_start_utc: Optional[datetime] = None
    window_end_utc: Optional[datetime] = None
    inferred: bool = False
    date_inferred: bool = False
    time_inferred: bool = False
    tz: str = DEFAULT_TZ


def _normalize_vi(text: str) -> str:
    s = unicodedata.normalize("NFD", (text or "").strip().lower())
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return s.replace("đ", "d")


def _coerce_date_spec(date_spec: Union[DateSpec, Dict[str, Any]]) -> DateSpec:
    if isinstance(date_spec, DateSpec):
        return date_spec
    if isinstance(date_spec, dict):
        try:
            return DateSpec.model_validate(date_spec)
        except ValidationError as exc:
            raise TimeResolutionError(
                "needs_clarification",
                f"Thông tin ngày không hợp lệ: {exc}",
            ) from exc
    raise TimeResolutionError("needs_clarification", "Thiếu thông tin ngày hợp lệ.")


def _coerce_time_spec(time_spec: Union[TimeSpec, Dict[str, Any]]) -> TimeSpec:
    if isinstance(time_spec, TimeSpec):
        return time_spec
    if isinstance(time_spec, dict):
        try:
            return TimeSpec.model_validate(time_spec)
        except ValidationError as exc:
            raise TimeResolutionError(
                "needs_clarification",
                f"Thông tin giờ không hợp lệ: {exc}",
            ) from exc
    raise TimeResolutionError("needs_clarification", "Thiếu thông tin giờ hợp lệ.")


def _now_local(now: Optional[datetime], tz: ZoneInfo) -> datetime:
    if now is None:
        return datetime.now(tz)
    if now.tzinfo is None:
        return now.replace(tzinfo=tz)
    return now.astimezone(tz)


def resolve_date(
    date_spec: Union[DateSpec, Dict[str, Any]],
    *,
    now: Optional[datetime] = None,
    tz_name: str = DEFAULT_TZ,
    week_start: int = 0,
) -> Tuple[date, bool]:
    """Resolve a DateSpec into `(resolved_date, inferred)`.

    `week_start` uses Python weekday numbering (Monday = 0 .. Sunday = 6).
    Raises `TimeResolutionError` if the calendar date does not exist or fails validation.
    """
    if not (0 <= week_start <= 6):
        raise TimeResolutionError("needs_clarification", f"week_start không hợp lệ: {week_start}")

    spec = _coerce_date_spec(date_spec)
    tz = ZoneInfo(tz_name)
    current = _now_local(now, tz)
    today = current.date()

    if spec.type == "absolute":
        raw_iso = (spec.iso or "").strip()
        try:
            resolved = date.fromisoformat(raw_iso)
        except ValueError as exc:
            raise TimeResolutionError(
                "needs_clarification",
                f"Ngày '{raw_iso}' không tồn tại hoặc sai định dạng YYYY-MM-DD.",
            ) from exc
        inferred = False
    elif spec.type == "day_offset":
        if spec.n is None:
            raise TimeResolutionError("needs_clarification", "Thiếu số ngày bù (n).")
        resolved = today + timedelta(days=int(spec.n))
        inferred = True
    elif spec.type == "weekday":
        if not spec.weekday or spec.weekday not in _WEEKDAY_CODES:
            raise TimeResolutionError("needs_clarification", f"Thứ không hợp lệ: {spec.weekday}")
        target_wd = _WEEKDAY_CODES.index(spec.weekday)
        today_wd = today.weekday()
        week_offset = int(spec.week_offset or 0)
        current_week_start = today - timedelta(days=(today_wd - week_start) % 7)
        target_week_start = current_week_start + timedelta(weeks=week_offset)
        resolved = target_week_start + timedelta(days=(target_wd - week_start) % 7)
        inferred = True
    elif spec.type == "month_day":
        if spec.month is None or spec.day is None:
            raise TimeResolutionError("needs_clarification", "Thiếu tháng hoặc ngày.")
        m = int(spec.month)
        d = int(spec.day)
        try:
            candidate = date(today.year, m, d)
        except ValueError as exc:
            raise TimeResolutionError(
                "needs_clarification",
                f"Ngày {d:02d}/{m:02d} không tồn tại trong lịch.",
            ) from exc
        if candidate < today:
            try:
                candidate = date(today.year + 1, m, d)
            except ValueError as exc:
                raise TimeResolutionError(
                    "needs_clarification",
                    f"Ngày {d:02d}/{m:02d}/{today.year + 1} không tồn tại trong lịch.",
                ) from exc
        resolved = candidate
        inferred = True
    else:
        raise TimeResolutionError("needs_clarification", f"Loại ngày không hỗ trợ: {spec.type}")

    if spec.weekday and spec.type != "weekday":
        actual_code = _WEEKDAY_CODES[resolved.weekday()]
        if actual_code != spec.weekday:
            raise TimeResolutionError(
                "needs_clarification",
                f"Ngày {resolved.strftime('%d/%m/%Y')} là {_WEEKDAY_VI[resolved.weekday()]}, "
                f"không khớp với thứ được nêu.",
            )

    return resolved, inferred


def _resolve_relative_anchor(
    anchor_item: str,
    target_date: date,
    conn_or_store: Optional[Union[sqlite3.Connection, SchedulerStore]],
    tz: ZoneInfo,
) -> datetime:
    if conn_or_store is None:
        raise TimeResolutionError(
            "needs_clarification",
            f"Không thể tra mốc '{anchor_item}' khi thiếu dữ liệu lịch.",
        )

    day_start_local = datetime(target_date.year, target_date.month, target_date.day, 0, 0, 0, tzinfo=tz)
    day_end_local = day_start_local + timedelta(days=1)
    day_start_utc = day_start_local.astimezone(timezone.utc)
    day_end_utc = day_end_local.astimezone(timezone.utc)

    raw = anchor_item.strip()
    edge = "start"
    base_name = raw
    if raw.endswith("_start"):
        edge = "start"
        base_name = raw[:-6]
    elif raw.endswith("_end"):
        edge = "end"
        base_name = raw[:-4]

    # 1. Try matching routine context_tag when _start / _end is specified (e.g. work_start, sleep_end)
    if raw.endswith("_start") or raw.endswith("_end"):
        routines = expand_routines(conn_or_store, day_start_utc, day_end_utc)
        norm_tag = _normalize_vi(base_name)
        matched_rws = [
            rw for rw in routines if _normalize_vi(rw.context_tag) == norm_tag
        ]
        if matched_rws:
            if edge == "start":
                interior = [rw for rw in matched_rws if rw.start_utc > day_start_utc]
                chosen = interior[0] if interior else matched_rws[0]
                return chosen.start_utc
            interior = [rw for rw in matched_rws if rw.end_utc < day_end_utc]
            chosen = interior[-1] if interior else matched_rws[-1]
            return chosen.end_utc

    # 2. Try matching a scheduled Item on target_date
    items = expand_items(conn_or_store, day_start_utc, day_end_utc)
    norm_query = _normalize_vi(base_name)
    if norm_query:
        matched_occs = [
            occ for occ in items if norm_query in _normalize_vi(occ.title)
        ]
        distinct_ids = {occ.item_id for occ in matched_occs}
        if len(distinct_ids) > 1:
            raise TimeResolutionError(
                "needs_clarification",
                f"Có nhiều sự kiện khớp với '{anchor_item}' vào ngày {target_date.strftime('%d/%m/%Y')}, "
                "vui lòng chỉ rõ hơn.",
            )
        if len(distinct_ids) == 1:
            occ = matched_occs[0]
            return occ.raw_end_utc if edge == "end" else occ.raw_start_utc

    raise TimeResolutionError(
        "needs_clarification",
        f"Không tìm thấy mốc tham chiếu '{anchor_item}' vào ngày {target_date.strftime('%d/%m/%Y')}.",
    )


def resolve_time_spec(
    time_spec: Union[TimeSpec, Dict[str, Any]],
    target_date: date,
    duration_min: int,
    *,
    conn_or_store: Optional[Union[sqlite3.Connection, SchedulerStore]] = None,
    config: Optional[SchedulerConfig] = None,
    tz_name: str = DEFAULT_TZ,
) -> Tuple[datetime, datetime, bool, bool]:
    """Resolve a TimeSpec on `target_date` into `(start_utc, end_utc, inferred, is_window)`.

    - For `clock`: `(start_utc, start_utc + duration_min, False, False)`.
    - For `window`: `(window_start_utc, window_end_utc, True, True)` from routines or `config.window_hours`.
    - For `relative_to`: `(anchor_utc + offset_min, end_utc, True, False)`.
    """
    if duration_min <= 0:
        raise TimeResolutionError("needs_clarification", "Thời lượng phải lớn hơn 0 phút.")

    spec = _coerce_time_spec(time_spec)
    cfg = config or SchedulerConfig()
    tz = ZoneInfo(tz_name)

    if spec.type == "clock":
        if spec.hh is None:
            raise TimeResolutionError("needs_clarification", "Thiếu giờ cụ thể.")
        hh = int(spec.hh)
        mm = int(spec.mm or 0)
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise TimeResolutionError("needs_clarification", f"Giờ không hợp lệ: {hh:02d}:{mm:02d}")
        start_local = datetime(target_date.year, target_date.month, target_date.day, hh, mm, 0, tzinfo=tz)
        start_utc = start_local.astimezone(timezone.utc)
        end_utc = start_utc + timedelta(minutes=int(duration_min))
        return start_utc, end_utc, False, False

    if spec.type == "window":
        label = (spec.label or "").strip()
        if not label:
            raise TimeResolutionError("needs_clarification", "Thiếu nhãn khung giờ.")

        day_start_local = datetime(target_date.year, target_date.month, target_date.day, 0, 0, 0, tzinfo=tz)
        day_end_local = day_start_local + timedelta(days=1)

        if conn_or_store is not None:
            rws = expand_routines(
                conn_or_store,
                day_start_local.astimezone(timezone.utc),
                day_end_local.astimezone(timezone.utc),
            )
            matching_rws = [rw for rw in rws if rw.context_tag == label]
            if matching_rws:
                win_start = min(rw.start_utc for rw in matching_rws)
                win_end = max(rw.end_utc for rw in matching_rws)
                return win_start, win_end, True, True

        hours = cfg.window_hours.get(label)
        if hours is None:
            raise TimeResolutionError("needs_clarification", f"Không có cấu hình cho khung giờ '{label}'.")
        h_start, h_end = hours
        win_start_local = datetime(target_date.year, target_date.month, target_date.day, h_start, 0, 0, tzinfo=tz)
        win_end_local = datetime(target_date.year, target_date.month, target_date.day, h_end, 0, 0, tzinfo=tz)
        if h_end <= h_start:
            win_end_local += timedelta(days=1)
        return (
            win_start_local.astimezone(timezone.utc),
            win_end_local.astimezone(timezone.utc),
            True,
            True,
        )

    if spec.type == "relative_to":
        if not spec.anchor_item or spec.offset_min is None:
            raise TimeResolutionError(
                "needs_clarification",
                "Thiếu mốc tham chiếu hoặc độ lệch phút cho thời gian tương đối.",
            )
        anchor_utc = _resolve_relative_anchor(spec.anchor_item, target_date, conn_or_store, tz)
        start_utc = anchor_utc + timedelta(minutes=int(spec.offset_min))
        end_utc = start_utc + timedelta(minutes=int(duration_min))
        return start_utc, end_utc, True, False

    raise TimeResolutionError("needs_clarification", f"Loại thời gian không hỗ trợ: {spec.type}")


def resolve_intent_datetime(
    intent: Optional[TaskIntent] = None,
    *,
    date_spec: Optional[Union[DateSpec, Dict[str, Any]]] = None,
    time_spec: Optional[Union[TimeSpec, Dict[str, Any]]] = None,
    duration_min: Optional[int] = None,
    is_all_day: Optional[bool] = None,
    now: Optional[datetime] = None,
    conn_or_store: Optional[Union[sqlite3.Connection, SchedulerStore]] = None,
    config: Optional[SchedulerConfig] = None,
    tz_name: Optional[str] = None,
) -> ResolvedTime:
    """Resolve date and time specs (from a TaskIntent or explicit arguments) into `ResolvedTime`."""
    cfg = config or SchedulerConfig()
    tz_str = tz_name or cfg.tz

    d_spec = date_spec if date_spec is not None else (intent.date if intent is not None else None)
    t_spec = time_spec if time_spec is not None else (intent.time if intent is not None else None)
    dur = duration_min if duration_min is not None else (intent.duration_min if intent is not None else 30)
    all_day = is_all_day if is_all_day is not None else (intent.is_all_day if intent is not None else False)

    if d_spec is None:
        raise TimeResolutionError("needs_clarification", "Cần biết ngày cụ thể để xử lý lịch.")

    target_date, date_inferred = resolve_date(
        d_spec,
        now=now,
        tz_name=tz_str,
        week_start=cfg.week_start,
    )

    if all_day:
        tz = ZoneInfo(tz_str)
        start_local = datetime(target_date.year, target_date.month, target_date.day, 0, 0, 0, tzinfo=tz)
        end_local = start_local + timedelta(days=1)
        return ResolvedTime(
            target_date=target_date,
            start_utc=start_local.astimezone(timezone.utc),
            end_utc=end_local.astimezone(timezone.utc),
            is_all_day=True,
            is_window=False,
            inferred=date_inferred,
            date_inferred=date_inferred,
            time_inferred=False,
            tz=tz_str,
        )

    if t_spec is None:
        return ResolvedTime(
            target_date=target_date,
            start_utc=None,
            end_utc=None,
            is_all_day=False,
            is_window=False,
            inferred=date_inferred,
            date_inferred=date_inferred,
            time_inferred=False,
            tz=tz_str,
        )

    t_start, t_end, time_inferred, is_window = resolve_time_spec(
        t_spec,
        target_date,
        dur,
        conn_or_store=conn_or_store,
        config=cfg,
        tz_name=tz_str,
    )

    if is_window:
        window_start_utc = t_start
        window_end_utc = t_end
        start_utc = t_start
        end_utc = t_start + timedelta(minutes=int(dur))
    else:
        window_start_utc = None
        window_end_utc = None
        start_utc = t_start
        end_utc = t_end

    return ResolvedTime(
        target_date=target_date,
        start_utc=start_utc,
        end_utc=end_utc,
        is_all_day=False,
        is_window=is_window,
        window_start_utc=window_start_utc,
        window_end_utc=window_end_utc,
        inferred=(date_inferred or time_inferred),
        date_inferred=date_inferred,
        time_inferred=time_inferred,
        tz=tz_str,
    )


def format_echo_back(
    resolved_or_start: Union[ResolvedTime, datetime, date],
    end_utc: Optional[datetime] = None,
    *,
    title: Optional[str] = None,
    tz_name: str = DEFAULT_TZ,
    is_all_day: bool = False,
    ask_confirmation: bool = True,
) -> str:
    """Format mandatory Vietnamese echo-back with weekday and date (e.g. 'Thứ Sáu 11/12/2026, 14:00-15:30, đúng không?')."""
    if isinstance(resolved_or_start, ResolvedTime):
        tz_name = resolved_or_start.tz or tz_name
        is_all_day = resolved_or_start.is_all_day
        target_date = resolved_or_start.target_date
        s_utc = resolved_or_start.start_utc
        e_utc = resolved_or_start.end_utc
    elif isinstance(resolved_or_start, datetime):
        s_utc = ensure_aware_utc(resolved_or_start, default_tz=tz_name)
        e_utc = ensure_aware_utc(end_utc, default_tz=tz_name) if end_utc is not None else None
        target_date = s_utc.astimezone(ZoneInfo(tz_name)).date()
    elif isinstance(resolved_or_start, date):
        target_date = resolved_or_start
        s_utc = None
        e_utc = None
    else:
        raise TypeError(f"Unsupported type for format_echo_back: {type(resolved_or_start)!r}")

    weekday_vi = _WEEKDAY_VI[target_date.weekday()]
    date_str = target_date.strftime("%d/%m/%Y")

    if is_all_day:
        body = f"{weekday_vi} {date_str} (cả ngày)"
    elif s_utc is not None:
        tz = ZoneInfo(tz_name)
        s_local = s_utc.astimezone(tz)
        if e_utc is not None:
            e_local = e_utc.astimezone(tz)
            time_part = f"{s_local.strftime('%H:%M')}-{e_local.strftime('%H:%M')}"
        else:
            time_part = s_local.strftime("%H:%M")
        body = f"{weekday_vi} {date_str}, {time_part}"
    else:
        body = f"{weekday_vi} {date_str}"

    if title:
        body = f"{title} vào {body}"
    if ask_confirmation:
        return f"{body}, đúng không?"
    return body
