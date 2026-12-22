"""Single-writer scheduling service with optimistic locking, audit, and intent handling."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence
from zoneinfo import ZoneInfo

from scheduler.audit import list_audit, record_audit, undo_audit
from scheduler.llm_contract import (
    CandidateSlotOutput,
    ConflictOutput,
    DateSpec,
    Decision,
    ResolvedDateOutput,
    TargetQuery,
    TaskIntent,
)
from scheduler.models import (
    VALID_FLEXIBILITY,
    VALID_HARDNESS,
    VALID_ITEM_KINDS,
    VALID_ITEM_STATUSES,
    VALID_OVERRIDE_MODES,
    ConflictReport,
    DayOverride,
    Item,
    ItemOverride,
    Routine,
    SchedulerConfig,
    SlotCandidate,
    ensure_aware_utc,
    format_utc,
    parse_utc,
)
from scheduler.reminders import ReminderEngine, SnoozeLimitError, sync_reminders_for_item
from scheduler.store import SchedulerStore
from scheduler.target import TargetResolver

_WEEKDAY_VI = (
    "Thứ Hai",
    "Thứ Ba",
    "Thứ Tư",
    "Thứ Năm",
    "Thứ Sáu",
    "Thứ Bảy",
    "Chủ Nhật",
)


class ConcurrencyError(Exception):
    """Raised when optimistic locking detects a concurrent item modification."""


class PolicyValidationError(Exception):
    """Raised when a scheduling or override request violates core policy invariants."""


def _to_utc_str(value: Optional[datetime | str], default_tz: str) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return format_utc(value, default_tz=default_tz)
    return format_utc(parse_utc(value, default_tz=default_tz), default_tz=default_tz)


def _format_range_local(start_utc: datetime, end_utc: datetime, tz: ZoneInfo) -> str:
    s_loc = start_utc.astimezone(tz)
    e_loc = end_utc.astimezone(tz)
    return f"{s_loc:%H:%M}-{e_loc:%H:%M}"


def _format_echo_back_vi(
    start_utc: datetime,
    end_utc: datetime,
    tz: ZoneInfo,
    *,
    title: Optional[str] = None,
    is_all_day: bool = False,
) -> str:
    from scheduler.resolver import format_echo_back

    return format_echo_back(
        start_utc,
        end_utc,
        title=title,
        tz_name=tz.key or str(tz),
        is_all_day=is_all_day,
    )


def _conflicts_to_output(report: ConflictReport, tz: ZoneInfo) -> List[ConflictOutput]:
    return [
        ConflictOutput(
            with_title=c.blocker_title,
            severity=c.severity,
            range=_format_range_local(c.start_utc, c.end_utc, tz),
        )
        for c in report.conflicts
    ]


def _slots_to_output(slots: Sequence[SlotCandidate], tz: ZoneInfo) -> List[CandidateSlotOutput]:
    out: List[CandidateSlotOutput] = []
    for slot in slots:
        s_loc = slot.start_utc.astimezone(tz)
        out.append(
            CandidateSlotOutput(
                range=_format_range_local(slot.start_utc, slot.end_utc, tz),
                date=s_loc.date().isoformat(),
                weekday=_WEEKDAY_VI[s_loc.weekday()],
                tier=slot.tier,
                warning_reason=slot.warning_reason,
            )
        )
    return out


class SchedulerService:
    """Single-writer transactional service for items, routines, overrides, and LLM intents."""

    def __init__(
        self,
        store: SchedulerStore,
        config: Optional[SchedulerConfig] = None,
        reminder_engine: Optional[ReminderEngine] = None,
    ) -> None:
        self.store = store
        self.config = config or SchedulerConfig()
        self.reminder_engine = reminder_engine
        self.target_resolver = TargetResolver(store, config=self.config)

    def _wake_reminders(self) -> None:
        if self.reminder_engine is not None:
            self.reminder_engine.wake()

    def _sync_reminders_in_tx(
        self,
        conn: sqlite3.Connection,
        item: Item,
        *,
        now_utc: Optional[datetime] = None,
    ) -> int:
        return sync_reminders_for_item(
            conn,
            item,
            now_utc=now_utc,
            horizon_days=self.config.reminder_horizon_days,
            default_task_offsets=self.config.task_reminder_offsets,
            default_event_offsets=self.config.event_reminder_offsets,
        )

    def _get_item_or_raise(self, conn: sqlite3.Connection, item_id: int) -> Item:
        row = conn.execute("SELECT * FROM items WHERE id = ?", (int(item_id),)).fetchone()
        if row is None:
            raise LookupError(f"Không tìm thấy mục lịch #{item_id}.")
        return SchedulerStore.row_to_item(row)

    def get_item(self, item_id: int) -> Item:
        """Fetch a single Item by id or raise LookupError."""
        with self.store.read() as conn:
            return self._get_item_or_raise(conn, item_id)

    @staticmethod
    def _check_version(item: Item, expected_version: Optional[int]) -> None:
        if expected_version is not None and int(item.version) != int(expected_version):
            raise ConcurrencyError(
                f"Xung đột phiên bản cho mục #{item.id}: "
                f"hiện tại {item.version} != kỳ vọng {expected_version}."
            )

    def create_item(
        self,
        item: Optional[Item] = None,
        *,
        kind: Optional[str] = None,
        title: Optional[str] = None,
        context_tag: Optional[str] = None,
        status: str = "SCHEDULED",
        hardness: Optional[str] = None,
        flexibility: str = "MOVABLE",
        priority: int = 3,
        duration_min: int = 30,
        start_utc: Optional[datetime | str] = None,
        end_utc: Optional[datetime | str] = None,
        is_all_day: bool = False,
        date_local: Optional[str] = None,
        rrule: Optional[str] = None,
        dtstart_local: Optional[str] = None,
        tz: Optional[str] = None,
        exdates: Optional[List[str]] = None,
        travel_before_min: int = 0,
        travel_after_min: int = 0,
        reminder_offsets: Optional[List[int]] = None,
        earliest_utc: Optional[datetime | str] = None,
        deadline_utc: Optional[datetime | str] = None,
        action_command: Optional[str] = None,
        tainted_at_schedule: bool = True,
        action_task_id: Optional[str] = None,
        frozen_intent: Optional[Dict[str, Any]] = None,
        actor: str = "user",
        reason: Optional[str] = None,
        now_utc: Optional[datetime] = None,
    ) -> Item:
        """Create an Item, record audit_log, and sync reminders in one transaction."""
        from scheduler.policy import PolicyEngine

        if item is not None:
            kind_val = item.kind
            title_val = item.title
            context_val = item.context_tag
            status_val = item.status
            flex_val = item.flexibility
            hard_val = item.hardness
            priority_val = item.priority
            dur_val = item.duration_min
            start_val = item.start_utc
            end_val = item.end_utc
            all_day_val = item.is_all_day
            date_local_val = item.date_local
            rrule_val = item.rrule
            dtstart_val = item.dtstart_local
            tz_val = item.tz or self.config.tz
            exdates_val = list(item.exdates)
            tb_val = item.travel_before_min
            ta_val = item.travel_after_min
            offsets_val = list(item.reminder_offsets) if item.reminder_offsets is not None else None
            earliest_val = item.earliest_utc
            deadline_val = item.deadline_utc
            action_cmd_val = item.action_command
            tainted_val = bool(item.tainted_at_schedule)
            action_tid_val = item.action_task_id
            frozen_val = item.frozen_intent
        else:
            if not kind or not title:
                raise PolicyValidationError("create_item yêu cầu 'kind' và 'title'.")
            kind_val = kind
            title_val = title
            context_val = context_tag or "personal"
            status_val = status
            flex_val = flexibility
            hard_val = hardness
            priority_val = priority
            dur_val = duration_min
            start_val = start_utc
            end_val = end_utc
            all_day_val = is_all_day
            date_local_val = date_local
            rrule_val = rrule
            dtstart_val = dtstart_local
            tz_val = tz or self.config.tz
            exdates_val = list(exdates or [])
            tb_val = travel_before_min
            ta_val = travel_after_min
            offsets_val = list(reminder_offsets) if reminder_offsets is not None else None
            earliest_val = earliest_utc
            deadline_val = deadline_utc
            action_cmd_val = action_command
            tainted_val = bool(tainted_at_schedule)
            action_tid_val = action_task_id
            frozen_val = frozen_intent

        kind_norm = str(kind_val).strip().upper()
        if kind_norm not in VALID_ITEM_KINDS:
            raise PolicyValidationError(f"kind không hợp lệ: {kind_val}")
        title_clean = str(title_val).strip()
        if not title_clean:
            raise PolicyValidationError("title không được để trống.")
        context_clean = str(context_val).strip()
        if not context_clean:
            raise PolicyValidationError("context_tag không được để trống.")
        status_norm = str(status_val).strip().upper()
        if status_norm not in VALID_ITEM_STATUSES:
            raise PolicyValidationError(f"status không hợp lệ: {status_val}")
        flex_norm = str(flex_val).strip().upper()
        if flex_norm not in VALID_FLEXIBILITY:
            raise PolicyValidationError(f"flexibility không hợp lệ: {flex_val}")
        explicit_hard = str(hard_val).strip().upper() if hard_val else None
        if explicit_hard is not None and explicit_hard not in VALID_HARDNESS:
            raise PolicyValidationError(f"hardness không hợp lệ: {hard_val}")

        dur_int = int(dur_val)
        if dur_int <= 0:
            raise PolicyValidationError("duration_min phải > 0.")

        start_str = _to_utc_str(start_val, tz_val)
        end_str = _to_utc_str(end_val, tz_val)
        if start_str is not None and end_str is None and not rrule_val and not all_day_val:
            end_str = format_utc(parse_utc(start_str) + timedelta(minutes=dur_int))
        earliest_str = _to_utc_str(earliest_val, tz_val)
        deadline_str = _to_utc_str(deadline_val, tz_val)

        now_dt = ensure_aware_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        now_str = format_utc(now_dt)
        exdates_json = json.dumps(exdates_val, ensure_ascii=False) if exdates_val else None
        offsets_json = json.dumps(offsets_val, ensure_ascii=False) if offsets_val is not None else None
        frozen_json = json.dumps(frozen_val, ensure_ascii=False, sort_keys=True) if frozen_val is not None else None

        with self.store.write() as conn:
            policy = PolicyEngine(conn)
            derived_hard = policy.derive_hardness(kind_norm, flex_norm, explicit_hard)

            cur = conn.execute(
                """
                INSERT INTO items (
                    kind, title, context_tag, status, hardness, flexibility,
                    priority, duration_min, start_utc, end_utc, is_all_day, date_local,
                    rrule, dtstart_local, tz, exdates, travel_before_min, travel_after_min,
                    reminder_offsets_json, earliest_utc, deadline_utc,
                    action_command, tainted_at_schedule, action_task_id, frozen_intent_json,
                    version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    kind_norm,
                    title_clean,
                    context_clean,
                    status_norm,
                    derived_hard,
                    flex_norm,
                    int(priority_val),
                    dur_int,
                    start_str,
                    end_str,
                    int(bool(all_day_val)),
                    date_local_val,
                    rrule_val,
                    dtstart_val,
                    tz_val,
                    exdates_json,
                    int(tb_val),
                    int(ta_val),
                    offsets_json,
                    earliest_str,
                    deadline_str,
                    action_cmd_val,
                    int(bool(tainted_val)),
                    action_tid_val,
                    frozen_json,
                    now_str,
                    now_str,
                ),
            )
            created = self._get_item_or_raise(conn, int(cur.lastrowid))
            record_audit(
                conn,
                actor=actor,
                action="create",
                item_id=created.id,
                before_obj=None,
                after_obj=created,
                reason=reason,
            )
            self._sync_reminders_in_tx(conn, created, now_utc=now_dt)

        self._wake_reminders()
        self.target_resolver.remember(item_id=created.id, now=now_dt)
        return created

    def update_item(
        self,
        item_id: int,
        *,
        expected_version: Optional[int] = None,
        actor: str = "user",
        reason: Optional[str] = None,
        now_utc: Optional[datetime] = None,
        **fields: Any,
    ) -> Item:
        """Update fields of an Item with optimistic locking, audit logging, and reminder sync."""
        now_dt = ensure_aware_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        now_str = format_utc(now_dt)

        column_map: Dict[str, str] = {
            "kind": "kind",
            "title": "title",
            "context_tag": "context_tag",
            "status": "status",
            "hardness": "hardness",
            "flexibility": "flexibility",
            "priority": "priority",
            "duration_min": "duration_min",
            "start_utc": "start_utc",
            "end_utc": "end_utc",
            "is_all_day": "is_all_day",
            "date_local": "date_local",
            "rrule": "rrule",
            "dtstart_local": "dtstart_local",
            "tz": "tz",
            "exdates": "exdates",
            "travel_before_min": "travel_before_min",
            "travel_after_min": "travel_after_min",
            "reminder_offsets": "reminder_offsets_json",
            "earliest_utc": "earliest_utc",
            "deadline_utc": "deadline_utc",
        }
        unknown = set(fields.keys()) - set(column_map.keys())
        if unknown:
            raise PolicyValidationError(f"Trường không hợp lệ trong update_item: {sorted(unknown)}")

        with self.store.write() as conn:
            before_item = self._get_item_or_raise(conn, item_id)
            self._check_version(before_item, expected_version)
            tz_name = str(fields.get("tz") or before_item.tz or self.config.tz)

            assignments: List[str] = []
            params: List[Any] = []
            for key, value in fields.items():
                col = column_map[key]
                if key in ("kind", "status", "hardness", "flexibility") and value is not None:
                    value = str(value).strip().upper()
                elif key in ("start_utc", "end_utc", "earliest_utc", "deadline_utc"):
                    value = _to_utc_str(value, tz_name)
                elif key == "is_all_day":
                    value = int(bool(value))
                elif key == "exdates":
                    value = json.dumps(list(value or []), ensure_ascii=False)
                elif key == "reminder_offsets":
                    value = json.dumps(list(value), ensure_ascii=False) if value is not None else None
                assignments.append(f"{col} = ?")
                params.append(value)

            assignments.append("version = ?")
            params.append(before_item.version + 1)
            assignments.append("updated_at = ?")
            params.append(now_str)

            params.extend([int(item_id), int(before_item.version)])
            cur = conn.execute(
                f"UPDATE items SET {', '.join(assignments)} WHERE id = ? AND version = ?",
                params,
            )
            if cur.rowcount != 1:
                raise ConcurrencyError(f"Xung đột ghi đồng thời trên mục #{item_id}.")

            after_item = self._get_item_or_raise(conn, item_id)
            record_audit(
                conn,
                actor=actor,
                action="update",
                item_id=after_item.id,
                before_obj=before_item,
                after_obj=after_item,
                reason=reason,
            )
            self._sync_reminders_in_tx(conn, after_item, now_utc=now_dt)

        self._wake_reminders()
        self.target_resolver.remember(item_id=after_item.id, now=now_dt)
        return after_item

    def move_item(
        self,
        item_id: int,
        new_start_utc: datetime | str,
        new_end_utc: Optional[datetime | str] = None,
        *,
        expected_version: Optional[int] = None,
        actor: str = "user",
        reason: Optional[str] = None,
        now_utc: Optional[datetime] = None,
    ) -> Item:
        """Reschedule an Item to [new_start_utc, new_end_utc) with audit & reminder sync."""
        now_dt = ensure_aware_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        now_str = format_utc(now_dt)

        with self.store.write() as conn:
            before_item = self._get_item_or_raise(conn, item_id)
            self._check_version(before_item, expected_version)

            start_dt = (
                ensure_aware_utc(new_start_utc, before_item.tz)
                if isinstance(new_start_utc, datetime)
                else parse_utc(new_start_utc, default_tz=before_item.tz)
            )
            if new_end_utc is not None:
                end_dt = (
                    ensure_aware_utc(new_end_utc, before_item.tz)
                    if isinstance(new_end_utc, datetime)
                    else parse_utc(new_end_utc, default_tz=before_item.tz)
                )
            else:
                end_dt = start_dt + timedelta(minutes=before_item.duration_min)

            if end_dt <= start_dt:
                raise PolicyValidationError("Thời gian kết thúc phải sau thời gian bắt đầu.")

            dur_min = max(1, int(round((end_dt - start_dt).total_seconds() / 60.0)))
            new_dtstart = before_item.dtstart_local
            start_str = before_item.start_utc
            end_str = before_item.end_utc

            if before_item.rrule:
                loc = start_dt.astimezone(ZoneInfo(before_item.tz))
                new_dtstart = loc.strftime("%Y-%m-%dT%H:%M")
            else:
                start_str = format_utc(start_dt)
                end_str = format_utc(end_dt)

            cur = conn.execute(
                """
                UPDATE items
                SET start_utc = ?, end_utc = ?, dtstart_local = ?, duration_min = ?,
                    is_all_day = 0, date_local = NULL, status = 'SCHEDULED',
                    version = ?, updated_at = ?
                WHERE id = ? AND version = ?
                """,
                (
                    start_str,
                    end_str,
                    new_dtstart,
                    dur_min,
                    before_item.version + 1,
                    now_str,
                    int(item_id),
                    int(before_item.version),
                ),
            )
            if cur.rowcount != 1:
                raise ConcurrencyError(f"Xung đột ghi đồng thời khi dời mục #{item_id}.")

            after_item = self._get_item_or_raise(conn, item_id)
            record_audit(
                conn,
                actor=actor,
                action="move",
                item_id=after_item.id,
                before_obj=before_item,
                after_obj=after_item,
                reason=reason,
            )
            self._sync_reminders_in_tx(conn, after_item, now_utc=now_dt)

        self._wake_reminders()
        self.target_resolver.remember(item_id=after_item.id, now=now_dt)
        return after_item

    def move_occurrence(
        self,
        item_id: int,
        recurrence_id: str,
        new_start_utc: datetime | str,
        new_end_utc: Optional[datetime | str] = None,
        *,
        expected_version: Optional[int] = None,
        actor: str = "user",
        reason: Optional[str] = None,
        now_utc: Optional[datetime] = None,
    ) -> ItemOverride:
        """Move a single occurrence of a recurring Item via item_overrides."""
        now_dt = ensure_aware_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        now_str = format_utc(now_dt)

        with self.store.write() as conn:
            before_item = self._get_item_or_raise(conn, item_id)
            self._check_version(before_item, expected_version)

            start_dt = (
                ensure_aware_utc(new_start_utc, before_item.tz)
                if isinstance(new_start_utc, datetime)
                else parse_utc(new_start_utc, default_tz=before_item.tz)
            )
            end_dt = (
                ensure_aware_utc(new_end_utc, before_item.tz)
                if isinstance(new_end_utc, datetime)
                else (
                    parse_utc(new_end_utc, default_tz=before_item.tz)
                    if new_end_utc is not None
                    else start_dt + timedelta(minutes=before_item.duration_min)
                )
            )
            if end_dt <= start_dt:
                raise PolicyValidationError("Thời gian kết thúc phải sau thời gian bắt đầu.")

            prev_ov_row = conn.execute(
                "SELECT * FROM item_overrides WHERE item_id = ? AND recurrence_id = ?",
                (int(item_id), recurrence_id),
            ).fetchone()
            prev_ov_dict = (
                {
                    "item_id": int(prev_ov_row["item_id"]),
                    "recurrence_id": prev_ov_row["recurrence_id"],
                    "cancelled": bool(prev_ov_row["cancelled"]),
                    "new_start_utc": prev_ov_row["new_start_utc"],
                    "new_end_utc": prev_ov_row["new_end_utc"],
                }
                if prev_ov_row is not None
                else None
            )

            start_str = format_utc(start_dt)
            end_str = format_utc(end_dt)

            conn.execute(
                """
                INSERT INTO item_overrides (
                    item_id, recurrence_id, cancelled, new_start_utc, new_end_utc
                ) VALUES (?, ?, 0, ?, ?)
                ON CONFLICT(item_id, recurrence_id) DO UPDATE SET
                    cancelled = 0,
                    new_start_utc = excluded.new_start_utc,
                    new_end_utc = excluded.new_end_utc
                """,
                (int(item_id), recurrence_id, start_str, end_str),
            )
            cur = conn.execute(
                "UPDATE items SET version = ?, updated_at = ? WHERE id = ? AND version = ?",
                (before_item.version + 1, now_str, int(item_id), int(before_item.version)),
            )
            if cur.rowcount != 1:
                raise ConcurrencyError(f"Xung đột ghi đồng thời trên mục #{item_id}.")

            after_item = self._get_item_or_raise(conn, item_id)
            after_ov_dict = {
                "item_id": int(item_id),
                "recurrence_id": recurrence_id,
                "cancelled": False,
                "new_start_utc": start_str,
                "new_end_utc": end_str,
            }
            before_audit = SchedulerStore.item_to_dict(before_item)
            before_audit["_item_override"] = prev_ov_dict
            after_audit = SchedulerStore.item_to_dict(after_item)
            after_audit["_item_override"] = after_ov_dict

            record_audit(
                conn,
                actor=actor,
                action="move_occurrence",
                item_id=after_item.id,
                before_obj=before_audit,
                after_obj=after_audit,
                reason=reason,
            )
            self._sync_reminders_in_tx(conn, after_item, now_utc=now_dt)

            ov_row = conn.execute(
                "SELECT * FROM item_overrides WHERE item_id = ? AND recurrence_id = ?",
                (int(item_id), recurrence_id),
            ).fetchone()
            override = SchedulerStore.row_to_item_override(ov_row)

        self._wake_reminders()
        self.target_resolver.remember(item_id=after_item.id, now=now_dt)
        return override

    def cancel_item(
        self,
        item_id: int,
        *,
        expected_version: Optional[int] = None,
        actor: str = "user",
        reason: Optional[str] = None,
        now_utc: Optional[datetime] = None,
    ) -> Item:
        """Cancel an Item (status='CANCELLED'), audit, and prune PENDING reminders."""
        return self._transition_status(
            item_id,
            new_status="CANCELLED",
            action="cancel",
            expected_version=expected_version,
            actor=actor,
            reason=reason,
            now_utc=now_utc,
        )

    def complete_item(
        self,
        item_id: int,
        *,
        expected_version: Optional[int] = None,
        actor: str = "user",
        reason: Optional[str] = None,
        now_utc: Optional[datetime] = None,
    ) -> Item:
        """Mark an Item as DONE, audit, and prune PENDING reminders."""
        return self._transition_status(
            item_id,
            new_status="DONE",
            action="complete",
            expected_version=expected_version,
            actor=actor,
            reason=reason,
            now_utc=now_utc,
        )

    def _transition_status(
        self,
        item_id: int,
        *,
        new_status: str,
        action: str,
        expected_version: Optional[int],
        actor: str,
        reason: Optional[str],
        now_utc: Optional[datetime],
    ) -> Item:
        now_dt = ensure_aware_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        now_str = format_utc(now_dt)

        with self.store.write() as conn:
            before_item = self._get_item_or_raise(conn, item_id)
            self._check_version(before_item, expected_version)
            cur = conn.execute(
                "UPDATE items SET status = ?, version = ?, updated_at = ? WHERE id = ? AND version = ?",
                (new_status, before_item.version + 1, now_str, int(item_id), int(before_item.version)),
            )
            if cur.rowcount != 1:
                raise ConcurrencyError(f"Xung đột ghi đồng thời trên mục #{item_id}.")

            after_item = self._get_item_or_raise(conn, item_id)
            record_audit(
                conn,
                actor=actor,
                action=action,
                item_id=after_item.id,
                before_obj=before_item,
                after_obj=after_item,
                reason=reason,
            )
            self._sync_reminders_in_tx(conn, after_item, now_utc=now_dt)

        self._wake_reminders()
        return after_item

    def cancel_occurrence(
        self,
        item_id: int,
        recurrence_id: str,
        *,
        expected_version: Optional[int] = None,
        actor: str = "user",
        reason: Optional[str] = None,
        now_utc: Optional[datetime] = None,
    ) -> ItemOverride:
        """Cancel a single occurrence of a recurring Item via item_overrides."""
        now_dt = ensure_aware_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        now_str = format_utc(now_dt)

        with self.store.write() as conn:
            before_item = self._get_item_or_raise(conn, item_id)
            self._check_version(before_item, expected_version)

            prev_ov_row = conn.execute(
                "SELECT * FROM item_overrides WHERE item_id = ? AND recurrence_id = ?",
                (int(item_id), recurrence_id),
            ).fetchone()
            prev_ov_dict = (
                {
                    "item_id": int(prev_ov_row["item_id"]),
                    "recurrence_id": prev_ov_row["recurrence_id"],
                    "cancelled": bool(prev_ov_row["cancelled"]),
                    "new_start_utc": prev_ov_row["new_start_utc"],
                    "new_end_utc": prev_ov_row["new_end_utc"],
                }
                if prev_ov_row is not None
                else None
            )

            conn.execute(
                """
                INSERT INTO item_overrides (
                    item_id, recurrence_id, cancelled, new_start_utc, new_end_utc
                ) VALUES (?, ?, 1, NULL, NULL)
                ON CONFLICT(item_id, recurrence_id) DO UPDATE SET
                    cancelled = 1,
                    new_start_utc = NULL,
                    new_end_utc = NULL
                """,
                (int(item_id), recurrence_id),
            )
            cur = conn.execute(
                "UPDATE items SET version = ?, updated_at = ? WHERE id = ? AND version = ?",
                (before_item.version + 1, now_str, int(item_id), int(before_item.version)),
            )
            if cur.rowcount != 1:
                raise ConcurrencyError(f"Xung đột ghi đồng thời trên mục #{item_id}.")

            after_item = self._get_item_or_raise(conn, item_id)
            before_audit = SchedulerStore.item_to_dict(before_item)
            before_audit["_item_override"] = prev_ov_dict
            after_audit = SchedulerStore.item_to_dict(after_item)
            after_audit["_item_override"] = {
                "item_id": int(item_id),
                "recurrence_id": recurrence_id,
                "cancelled": True,
                "new_start_utc": None,
                "new_end_utc": None,
            }

            record_audit(
                conn,
                actor=actor,
                action="cancel_occurrence",
                item_id=after_item.id,
                before_obj=before_audit,
                after_obj=after_audit,
                reason=reason,
            )
            self._sync_reminders_in_tx(conn, after_item, now_utc=now_dt)

            ov_row = conn.execute(
                "SELECT * FROM item_overrides WHERE item_id = ? AND recurrence_id = ?",
                (int(item_id), recurrence_id),
            ).fetchone()
            override = SchedulerStore.row_to_item_override(ov_row)

        self._wake_reminders()
        return override

    def list_items(
        self,
        *,
        status: Optional[str] = None,
        context_tag: Optional[str] = None,
        kind: Optional[str] = None,
    ) -> List[Item]:
        """List stored items with optional status, context_tag, and kind filters."""
        clauses: List[str] = []
        params: List[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status.upper())
        if context_tag is not None:
            clauses.append("context_tag = ?")
            params.append(context_tag)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind.upper())

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM items {where} ORDER BY COALESCE(start_utc, dtstart_local, created_at) ASC, id ASC"
        with self.store.read() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [SchedulerStore.row_to_item(r) for r in rows]

    def schedule_action(
        self,
        command: str,
        fire_at: datetime | str,
        *,
        tainted_at_schedule: bool = True,
        task_id: Optional[str] = None,
        frozen_intent: Optional[Dict[str, Any]] = None,
        actor: str = "user",
        now_utc: Optional[datetime] = None,
    ) -> Item:
        """Schedule a deferred ACTION item (isolated execution, 0 reminders rows)."""
        cmd = str(command or "").strip()
        if not cmd:
            raise PolicyValidationError("schedule_action yêu cầu nội dung lệnh.")
        tid = (str(task_id).strip() if task_id is not None else "") or uuid.uuid4().hex[:8]
        return self.create_item(
            kind="ACTION",
            title=cmd,
            context_tag="personal",
            status="SCHEDULED",
            hardness="SOFT",
            flexibility="FIXED",
            priority=2,
            duration_min=5,
            start_utc=fire_at,
            action_command=cmd,
            tainted_at_schedule=bool(tainted_at_schedule),
            action_task_id=tid,
            frozen_intent=frozen_intent,
            actor=actor,
            now_utc=now_utc,
        )

    def list_actions(self, *, include_done: bool = False) -> List[Item]:
        """List scheduled (or all) deferred ACTION items."""
        items = self.list_items(kind="ACTION")
        if include_done:
            return items
        return [it for it in items if it.status == "SCHEDULED"]

    def cancel_action(self, ref: int | str, *, actor: str = "user") -> bool:
        """Cancel a scheduled ACTION by numeric item id or legacy action_task_id."""
        raw = str(ref or "").strip()
        if not raw:
            return False
        if raw.isdigit():
            try:
                it = self.get_item(int(raw))
                if it.kind == "ACTION" and it.status == "SCHEDULED":
                    self.cancel_item(it.id, actor=actor)
                    return True
            except LookupError:
                pass
        for it in self.list_actions():
            if it.action_task_id == raw or str(it.id) == raw:
                self.cancel_item(it.id, actor=actor)
                return True
        return False

    def create_routine(
        self,
        *,
        title: str,
        context_tag: str,
        rrule: str,
        dtstart_local: str,
        duration_min: int,
        tz: Optional[str] = None,
        active: bool = True,
    ) -> Routine:
        """Create a recurring background Routine."""
        title_clean = str(title).strip()
        context_clean = str(context_tag).strip()
        if not title_clean or not context_clean:
            raise PolicyValidationError("Routine yêu cầu title và context_tag hợp lệ.")
        if int(duration_min) <= 0:
            raise PolicyValidationError("Routine duration_min phải > 0.")
        tz_val = tz or self.config.tz

        with self.store.write() as conn:
            cur = conn.execute(
                """
                INSERT INTO routines (
                    title, context_tag, rrule, dtstart_local, duration_min, tz, active
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    title_clean,
                    context_clean,
                    rrule,
                    dtstart_local,
                    int(duration_min),
                    tz_val,
                    int(bool(active)),
                ),
            )
            row = conn.execute(
                "SELECT * FROM routines WHERE id = ?", (int(cur.lastrowid),)
            ).fetchone()
            return SchedulerStore.row_to_routine(row)

    def list_routines(self, *, active_only: bool = True) -> List[Routine]:
        """List configured routines."""
        sql = (
            "SELECT * FROM routines WHERE active = 1 ORDER BY id ASC"
            if active_only
            else "SELECT * FROM routines ORDER BY id ASC"
        )
        with self.store.read() as conn:
            rows = conn.execute(sql).fetchall()
            return [SchedulerStore.row_to_routine(r) for r in rows]

    def set_day_override(
        self,
        *,
        date_from: str,
        date_to: Optional[str] = None,
        context_tag: Optional[str],
        mode: str,
        replace_with_context: Optional[str] = None,
        note: Optional[str] = None,
        confirm_sleep_override: bool = False,
        actor: str = "user",
        reason: Optional[str] = None,
    ) -> DayOverride:
        """Create a DayOverride, rejecting empty/NULL context_tag and unconfirmed sleep disable."""
        if context_tag is None or not str(context_tag).strip():
            raise PolicyValidationError(
                "context_tag của DayOverride là bắt buộc và không được rỗng/NULL."
            )
        ctx_clean = str(context_tag).strip()
        mode_clean = str(mode).strip().lower()
        if mode_clean not in VALID_OVERRIDE_MODES:
            raise PolicyValidationError(f"mode không hợp lệ: {mode}")

        if mode_clean == "disable" and ctx_clean.lower() == "sleep" and not confirm_sleep_override:
            raise PolicyValidationError(
                "Không thể tắt routine 'sleep' nếu chưa có xác nhận từ người dùng "
                "(confirm_sleep_override=True)."
            )

        end_date_str = date_to or date_from
        try:
            d_from = date.fromisoformat(date_from)
            d_to = date.fromisoformat(end_date_str)
        except ValueError as exc:
            raise PolicyValidationError(f"Ngày DayOverride không hợp lệ: {exc}") from exc
        if d_to < d_from:
            raise PolicyValidationError("date_to không được nhỏ hơn date_from.")

        replace_clean = (
            str(replace_with_context).strip()
            if replace_with_context is not None and str(replace_with_context).strip()
            else None
        )

        with self.store.write() as conn:
            cur = conn.execute(
                """
                INSERT INTO day_overrides (
                    date_from, date_to, context_tag, mode, replace_with_context, note
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    d_from.isoformat(),
                    d_to.isoformat(),
                    ctx_clean,
                    mode_clean,
                    replace_clean if mode_clean == "replace" else None,
                    note,
                ),
            )
            row = conn.execute(
                "SELECT * FROM day_overrides WHERE id = ?", (int(cur.lastrowid),)
            ).fetchone()
            override = SchedulerStore.row_to_day_override(row)
            record_audit(
                conn,
                actor=actor,
                action="set_day_override",
                item_id=None,
                before_obj=None,
                after_obj={
                    "id": override.id,
                    "date_from": override.date_from,
                    "date_to": override.date_to,
                    "context_tag": override.context_tag,
                    "mode": override.mode,
                    "replace_with_context": override.replace_with_context,
                    "note": override.note,
                },
                reason=reason,
            )
        return override

    def undo(self, audit_id: int, *, actor: str = "user") -> Dict[str, Any]:
        """Undo an audit entry transactionally and wake reminder engine."""
        result = undo_audit(self.store, audit_id, actor=actor)
        if result.get("ok"):
            self._wake_reminders()
        return result

    # ------------------------- LLM Intent Handling ------------------------- #

    def handle_intent(
        self,
        intent: TaskIntent | Dict[str, Any],
        *,
        commit: bool = False,
        now: Optional[datetime] = None,
    ) -> Decision:
        """Process a validated TaskIntent into a deterministic Decision."""
        from scheduler.resolver import TimeResolutionError

        parsed = intent if isinstance(intent, TaskIntent) else TaskIntent.model_validate(intent)
        tz = ZoneInfo(self.config.tz)
        now_dt = ensure_aware_utc(now, self.config.tz) if now is not None else datetime.now(timezone.utc)

        try:
            if parsed.intent in ("add_task", "add_event"):
                return self._handle_add(parsed, commit=commit, now_dt=now_dt, tz=tz)
            if parsed.intent == "move_item":
                return self._handle_move(parsed, commit=commit, now_dt=now_dt, tz=tz)
            if parsed.intent == "cancel_item":
                return self._handle_cancel(parsed, commit=commit, now_dt=now_dt, tz=tz)
            if parsed.intent == "complete_task":
                return self._handle_complete(parsed, commit=commit, now_dt=now_dt, tz=tz)
            if parsed.intent == "query_free_slots":
                return self._handle_query_free_slots(parsed, now_dt=now_dt, tz=tz)
            if parsed.intent == "set_day_override":
                return self._handle_day_override(parsed, commit=commit, now_dt=now_dt)
            if parsed.intent == "snooze_reminder":
                return self._handle_snooze(parsed, commit=commit, now_dt=now_dt, tz=tz)
            if parsed.intent == "list_schedule":
                return self._handle_list_schedule(parsed, now_dt=now_dt, tz=tz)
            if parsed.intent == "undo":
                return self._handle_undo(parsed, commit=commit)
        except TimeResolutionError as err:
            return Decision(
                status="NEEDS_CLARIFICATION",
                needs_confirmation=True,
                message=err.message,
            )

        return Decision(
            status="NEEDS_CLARIFICATION",
            needs_confirmation=True,
            message=f"Intent chưa được hỗ trợ: {parsed.intent}",
        )

    def _resolve_date_or_today(
        self, date_spec: Optional[DateSpec], now_dt: datetime
    ) -> tuple[date, bool]:
        from scheduler.resolver import resolve_date

        if date_spec is None:
            return resolve_date(
                DateSpec(type="day_offset", n=0),
                now=now_dt,
                tz_name=self.config.tz,
                week_start=self.config.week_start,
            )[0], True
        return resolve_date(
            date_spec,
            now=now_dt,
            tz_name=self.config.tz,
            week_start=self.config.week_start,
        )

    def _handle_add(
        self,
        intent: TaskIntent,
        *,
        commit: bool,
        now_dt: datetime,
        tz: ZoneInfo,
    ) -> Decision:
        from scheduler.conflicts import check_conflicts
        from scheduler.resolver import resolve_time_spec
        from scheduler.suggest import suggest_slots

        kind = "EVENT" if intent.intent == "add_event" else "TASK"
        target_date, _ = self._resolve_date_or_today(intent.date, now_dt)

        if intent.is_all_day:
            start_dt = datetime.combine(target_date, time(0, 0), tzinfo=tz).astimezone(timezone.utc)
            end_dt = start_dt + timedelta(days=1)
            return self._evaluate_and_maybe_commit_add(
                intent,
                kind=kind,
                target_date=target_date,
                start_dt=start_dt,
                end_dt=end_dt,
                commit=commit,
                now_dt=now_dt,
                tz=tz,
            )

        if intent.time is None:
            suggest_res = suggest_slots(
                self.store,
                duration_min=intent.duration_min,
                context_tag=intent.context_tag,
                preferred_date=target_date,
                config=self.config,
                count=self.config.default_slots_count,
                tz_name=self.config.tz,
            )
            resolved_out = ResolvedDateOutput(
                date=target_date.isoformat(),
                weekday=_WEEKDAY_VI[target_date.weekday()],
            )
            if suggest_res.no_slot or not suggest_res.slots:
                return Decision(
                    status="NO_SLOT",
                    resolved=resolved_out,
                    needs_confirmation=True,
                    message="Không tìm thấy khung giờ phù hợp trong chân trời tìm kiếm.",
                )
            top = suggest_res.slots[0]
            return self._evaluate_and_maybe_commit_add(
                intent,
                kind=kind,
                target_date=top.start_utc.astimezone(tz).date(),
                start_dt=top.start_utc,
                end_dt=top.end_utc,
                commit=commit,
                now_dt=now_dt,
                tz=tz,
                candidate_slots=suggest_res.slots,
            )

        spec_start, spec_end, _, _ = resolve_time_spec(
            intent.time,
            target_date,
            intent.duration_min,
            conn_or_store=self.store,
            config=self.config,
            tz_name=self.config.tz,
        )

        if intent.time.type == "window":
            suggest_res = suggest_slots(
                self.store,
                duration_min=intent.duration_min,
                context_tag=intent.context_tag,
                preferred_date=target_date,
                preferred_start_utc=spec_start,
                earliest_utc=spec_start,
                deadline_utc=spec_end,
                config=self.config,
                count=self.config.default_slots_count,
                tz_name=self.config.tz,
            )
            if suggest_res.no_slot or not suggest_res.slots:
                # Widen search across horizon to suggest alternatives
                fallback_end = min(
                    spec_start + timedelta(minutes=intent.duration_min),
                    spec_end,
                )
                if fallback_end <= spec_start:
                    fallback_end = spec_start + timedelta(minutes=intent.duration_min)
                report = check_conflicts(
                    self.store, spec_start, fallback_end, intent.context_tag
                )
                wider = suggest_slots(
                    self.store,
                    duration_min=intent.duration_min,
                    context_tag=intent.context_tag,
                    preferred_date=target_date,
                    preferred_start_utc=spec_start,
                    config=self.config,
                    count=self.config.default_slots_count,
                    tz_name=self.config.tz,
                )
                if wider.no_slot or not wider.slots:
                    return Decision(
                        status="NO_SLOT",
                        resolved=ResolvedDateOutput(
                            date=target_date.isoformat(),
                            weekday=_WEEKDAY_VI[target_date.weekday()],
                        ),
                        conflicts=_conflicts_to_output(report, tz),
                        needs_confirmation=True,
                        message="Không tìm thấy khung giờ trống phù hợp.",
                    )
                return Decision(
                    status="CONFLICT",
                    resolved=ResolvedDateOutput(
                        date=target_date.isoformat(),
                        weekday=_WEEKDAY_VI[target_date.weekday()],
                        range=_format_range_local(spec_start, fallback_end, tz),
                    ),
                    conflicts=_conflicts_to_output(report, tz),
                    candidate_slots=_slots_to_output(wider.slots, tz),
                    needs_confirmation=True,
                )

            top = suggest_res.slots[0]
            return self._evaluate_and_maybe_commit_add(
                intent,
                kind=kind,
                target_date=top.start_utc.astimezone(tz).date(),
                start_dt=top.start_utc,
                end_dt=top.end_utc,
                commit=commit,
                now_dt=now_dt,
                tz=tz,
                candidate_slots=suggest_res.slots,
            )

        return self._evaluate_and_maybe_commit_add(
            intent,
            kind=kind,
            target_date=target_date,
            start_dt=spec_start,
            end_dt=spec_end,
            commit=commit,
            now_dt=now_dt,
            tz=tz,
        )

    def _evaluate_and_maybe_commit_add(
        self,
        intent: TaskIntent,
        *,
        kind: str,
        target_date: date,
        start_dt: datetime,
        end_dt: datetime,
        commit: bool,
        now_dt: datetime,
        tz: ZoneInfo,
        candidate_slots: Optional[Sequence[SlotCandidate]] = None,
    ) -> Decision:
        from scheduler.conflicts import check_conflicts
        from scheduler.suggest import suggest_slots

        check_start = start_dt - timedelta(minutes=intent.travel_before_min)
        check_end = end_dt + timedelta(minutes=intent.travel_after_min)
        report = check_conflicts(self.store, check_start, check_end, intent.context_tag)

        loc_date = start_dt.astimezone(tz).date()
        resolved_out = ResolvedDateOutput(
            date=loc_date.isoformat(),
            weekday=_WEEKDAY_VI[loc_date.weekday()],
            range=_format_range_local(start_dt, end_dt, tz),
        )
        echo_back = _format_echo_back_vi(start_dt, end_dt, tz, title=intent.title)

        if report.status == "CONFLICT":
            suggest_res = suggest_slots(
                self.store,
                duration_min=intent.duration_min,
                context_tag=intent.context_tag,
                preferred_date=target_date,
                preferred_start_utc=start_dt,
                config=self.config,
                count=self.config.default_slots_count,
                tz_name=self.config.tz,
            )
            return Decision(
                status="CONFLICT",
                resolved=resolved_out,
                conflicts=_conflicts_to_output(report, tz),
                candidate_slots=_slots_to_output(suggest_res.slots, tz),
                needs_confirmation=True,
                echo_back=echo_back,
            )

        slots_out = _slots_to_output(candidate_slots, tz) if candidate_slots else []
        if not commit:
            return Decision(
                status=report.status,
                resolved=resolved_out,
                conflicts=_conflicts_to_output(report, tz),
                candidate_slots=slots_out,
                needs_confirmation=True,
                echo_back=echo_back,
            )

        dtstart_local = None
        if intent.rrule:
            dtstart_local = start_dt.astimezone(tz).strftime("%Y-%m-%dT%H:%M")

        created = self.create_item(
            kind=kind,
            title=intent.title or "",
            context_tag=intent.context_tag,
            hardness=intent.hardness,
            flexibility=intent.flexibility,
            priority=intent.priority,
            duration_min=intent.duration_min,
            start_utc=None if intent.rrule or intent.is_all_day else start_dt,
            end_utc=None if intent.rrule or intent.is_all_day else end_dt,
            is_all_day=intent.is_all_day,
            date_local=loc_date.isoformat() if intent.is_all_day else None,
            rrule=intent.rrule,
            dtstart_local=dtstart_local,
            tz=self.config.tz,
            travel_before_min=intent.travel_before_min,
            travel_after_min=intent.travel_after_min,
            actor="llm",
            now_utc=now_dt,
        )
        return Decision(
            status=report.status,
            resolved=resolved_out,
            conflicts=_conflicts_to_output(report, tz),
            candidate_slots=slots_out,
            needs_confirmation=False,
            echo_back=echo_back,
            message=f"Đã thêm '{created.title}' ({resolved_out.weekday} {resolved_out.date}, {resolved_out.range}).",
        )

    def _handle_move(
        self,
        intent: TaskIntent,
        *,
        commit: bool,
        now_dt: datetime,
        tz: ZoneInfo,
    ) -> Decision:
        from scheduler.conflicts import check_conflicts
        from scheduler.resolver import resolve_time_spec
        from scheduler.suggest import suggest_slots

        if intent.target_query is None:
            if not self.target_resolver.has_valid_memory(now=now_dt):
                return Decision(
                    status="NEEDS_CLARIFICATION",
                    needs_confirmation=True,
                    message="Cần xác định mục lịch muốn dời.",
                )
            target = self.target_resolver.resolve(TargetQuery(reference="last"), now=now_dt)
            if target.status != "found":
                return Decision(
                    status="NEEDS_CLARIFICATION",
                    needs_confirmation=True,
                    message="Cần xác định mục lịch muốn dời.",
                )
        else:
            target = self.target_resolver.resolve(intent.target_query, now=now_dt)
        if target.status == "not_found":
            return Decision(
                status="NOT_FOUND",
                message="Không tìm thấy mục lịch phù hợp để dời.",
            )
        if target.status == "needs_clarification" or target.item is None:
            titles = ", ".join(it.title for it in target.candidates)
            return Decision(
                status="NEEDS_CLARIFICATION",
                needs_confirmation=True,
                message=f"Có nhiều mục lịch phù hợp ({titles}), bạn muốn dời mục nào?",
            )

        item = target.item
        dur_min = (
            intent.duration_min
            if "duration_min" in intent.model_fields_set
            else item.duration_min
        )

        date_spec = intent.new_date or intent.date
        time_spec = intent.new_time or intent.time
        if date_spec is None and time_spec is None:
            return Decision(
                status="NEEDS_CLARIFICATION",
                needs_confirmation=True,
                message=f"Bạn muốn dời '{item.title}' sang ngày/giờ nào?",
            )

        if date_spec is not None:
            target_date, _ = self._resolve_date_or_today(date_spec, now_dt)
        elif item.start_utc:
            target_date = parse_utc(item.start_utc).astimezone(tz).date()
        else:
            target_date = now_dt.astimezone(tz).date()

        if time_spec is None:
            if item.start_utc:
                orig_loc = parse_utc(item.start_utc).astimezone(tz).time()
                start_dt = datetime.combine(target_date, orig_loc, tzinfo=tz).astimezone(timezone.utc)
                end_dt = start_dt + timedelta(minutes=dur_min)
            else:
                suggest_res = suggest_slots(
                    self.store,
                    duration_min=dur_min,
                    context_tag=item.context_tag,
                    preferred_date=target_date,
                    exclude_item_id=item.id,
                    config=self.config,
                    count=self.config.default_slots_count,
                    tz_name=self.config.tz,
                )
                if suggest_res.no_slot or not suggest_res.slots:
                    return Decision(
                        status="NO_SLOT",
                        resolved=ResolvedDateOutput(
                            date=target_date.isoformat(),
                            weekday=_WEEKDAY_VI[target_date.weekday()],
                        ),
                        needs_confirmation=True,
                        message="Không tìm thấy khung giờ phù hợp để dời.",
                    )
                start_dt = suggest_res.slots[0].start_utc
                end_dt = suggest_res.slots[0].end_utc
        elif time_spec.type == "window":
            win_start, win_end, _, _ = resolve_time_spec(
                time_spec,
                target_date,
                dur_min,
                conn_or_store=self.store,
                config=self.config,
                tz_name=self.config.tz,
            )
            suggest_res = suggest_slots(
                self.store,
                duration_min=dur_min,
                context_tag=item.context_tag,
                preferred_date=target_date,
                preferred_start_utc=win_start,
                earliest_utc=win_start,
                deadline_utc=win_end,
                exclude_item_id=item.id,
                config=self.config,
                count=self.config.default_slots_count,
                tz_name=self.config.tz,
            )
            if suggest_res.no_slot or not suggest_res.slots:
                fallback_end = min(win_start + timedelta(minutes=dur_min), win_end)
                report = check_conflicts(
                    self.store,
                    win_start,
                    fallback_end,
                    item.context_tag,
                    exclude_item_id=item.id,
                )
                wider = suggest_slots(
                    self.store,
                    duration_min=dur_min,
                    context_tag=item.context_tag,
                    preferred_date=target_date,
                    preferred_start_utc=win_start,
                    exclude_item_id=item.id,
                    config=self.config,
                    count=self.config.default_slots_count,
                    tz_name=self.config.tz,
                )
                return Decision(
                    status="CONFLICT" if wider.slots else "NO_SLOT",
                    resolved=ResolvedDateOutput(
                        date=target_date.isoformat(),
                        weekday=_WEEKDAY_VI[target_date.weekday()],
                        range=_format_range_local(win_start, fallback_end, tz),
                    ),
                    conflicts=_conflicts_to_output(report, tz),
                    candidate_slots=_slots_to_output(wider.slots, tz),
                    needs_confirmation=True,
                )
            start_dt = suggest_res.slots[0].start_utc
            end_dt = suggest_res.slots[0].end_utc
        else:
            start_dt, end_dt, _, _ = resolve_time_spec(
                time_spec,
                target_date,
                dur_min,
                conn_or_store=self.store,
                config=self.config,
                tz_name=self.config.tz,
            )

        check_start = start_dt - timedelta(minutes=item.travel_before_min)
        check_end = end_dt + timedelta(minutes=item.travel_after_min)
        report = check_conflicts(
            self.store, check_start, check_end, item.context_tag, exclude_item_id=item.id
        )
        loc_date = start_dt.astimezone(tz).date()
        resolved_out = ResolvedDateOutput(
            date=loc_date.isoformat(),
            weekday=_WEEKDAY_VI[loc_date.weekday()],
            range=_format_range_local(start_dt, end_dt, tz),
        )
        echo_back = _format_echo_back_vi(start_dt, end_dt, tz, title=item.title)

        if report.status == "CONFLICT":
            suggest_res = suggest_slots(
                self.store,
                duration_min=dur_min,
                context_tag=item.context_tag,
                preferred_date=loc_date,
                preferred_start_utc=start_dt,
                exclude_item_id=item.id,
                config=self.config,
                count=self.config.default_slots_count,
                tz_name=self.config.tz,
            )
            return Decision(
                status="CONFLICT",
                resolved=resolved_out,
                conflicts=_conflicts_to_output(report, tz),
                candidate_slots=_slots_to_output(suggest_res.slots, tz),
                needs_confirmation=True,
                echo_back=echo_back,
            )

        if not commit:
            return Decision(
                status=report.status,
                resolved=resolved_out,
                conflicts=_conflicts_to_output(report, tz),
                needs_confirmation=True,
                echo_back=echo_back,
            )

        assert item.id is not None
        moved = self.move_item(
            item.id,
            start_dt,
            end_dt,
            expected_version=item.version,
            actor="llm",
            reason=f"Dời sang {resolved_out.date} {resolved_out.range}",
            now_utc=now_dt,
        )
        return Decision(
            status=report.status,
            resolved=resolved_out,
            conflicts=_conflicts_to_output(report, tz),
            needs_confirmation=False,
            echo_back=echo_back,
            message=f"Đã dời '{moved.title}' sang {resolved_out.weekday} {resolved_out.date}, {resolved_out.range}.",
        )

    def _handle_cancel(
        self,
        intent: TaskIntent,
        *,
        commit: bool,
        now_dt: datetime,
        tz: ZoneInfo,
    ) -> Decision:
        if intent.target_query is None:
            return Decision(
                status="NEEDS_CLARIFICATION",
                needs_confirmation=True,
                message="Cần xác định mục lịch muốn hủy.",
            )
        target = self.target_resolver.resolve(intent.target_query, now=now_dt)
        if target.status == "not_found":
            return Decision(
                status="NOT_FOUND",
                message="Không tìm thấy mục lịch phù hợp để hủy.",
            )
        if target.status == "needs_clarification" or target.item is None:
            titles = ", ".join(it.title for it in target.candidates)
            return Decision(
                status="NEEDS_CLARIFICATION",
                needs_confirmation=True,
                message=f"Có nhiều mục lịch phù hợp ({titles}), bạn muốn hủy mục nào?",
            )

        item = target.item
        resolved_out: Optional[ResolvedDateOutput] = None
        echo_back = f"Hủy '{item.title}', đúng không?"
        if item.start_utc and item.end_utc:
            s_dt = parse_utc(item.start_utc)
            e_dt = parse_utc(item.end_utc)
            loc_d = s_dt.astimezone(tz).date()
            resolved_out = ResolvedDateOutput(
                date=loc_d.isoformat(),
                weekday=_WEEKDAY_VI[loc_d.weekday()],
                range=_format_range_local(s_dt, e_dt, tz),
            )
            echo_back = f"Hủy '{item.title}' ({resolved_out.weekday} {loc_d:%d/%m/%Y}, {resolved_out.range}), đúng không?"

        if not commit:
            return Decision(
                status="OK",
                resolved=resolved_out,
                needs_confirmation=True,
                echo_back=echo_back,
            )

        assert item.id is not None
        cancelled = self.cancel_item(
            item.id, expected_version=item.version, actor="llm", now_utc=now_dt
        )
        return Decision(
            status="OK",
            resolved=resolved_out,
            needs_confirmation=False,
            echo_back=echo_back,
            message=f"Đã hủy '{cancelled.title}'.",
        )

    def _handle_complete(
        self,
        intent: TaskIntent,
        *,
        commit: bool,
        now_dt: datetime,
        tz: ZoneInfo,
    ) -> Decision:
        if intent.target_query is None:
            return Decision(
                status="NEEDS_CLARIFICATION",
                needs_confirmation=True,
                message="Cần xác định công việc muốn đánh dấu hoàn thành.",
            )
        target = self.target_resolver.resolve(intent.target_query, now=now_dt)
        if target.status == "not_found":
            return Decision(
                status="NOT_FOUND",
                message="Không tìm thấy công việc phù hợp.",
            )
        if target.status == "needs_clarification" or target.item is None:
            titles = ", ".join(it.title for it in target.candidates)
            return Decision(
                status="NEEDS_CLARIFICATION",
                needs_confirmation=True,
                message=f"Có nhiều công việc phù hợp ({titles}), bạn muốn chọn việc nào?",
            )

        item = target.item
        resolved_out: Optional[ResolvedDateOutput] = None
        if item.start_utc and item.end_utc:
            s_dt = parse_utc(item.start_utc)
            e_dt = parse_utc(item.end_utc)
            loc_d = s_dt.astimezone(tz).date()
            resolved_out = ResolvedDateOutput(
                date=loc_d.isoformat(),
                weekday=_WEEKDAY_VI[loc_d.weekday()],
                range=_format_range_local(s_dt, e_dt, tz),
            )

        echo_back = f"Đánh dấu hoàn thành '{item.title}', đúng không?"
        if not commit:
            return Decision(
                status="OK",
                resolved=resolved_out,
                needs_confirmation=True,
                echo_back=echo_back,
            )

        assert item.id is not None
        done_item = self.complete_item(
            item.id, expected_version=item.version, actor="llm", now_utc=now_dt
        )
        return Decision(
            status="OK",
            resolved=resolved_out,
            needs_confirmation=False,
            echo_back=echo_back,
            message=f"Đã hoàn thành '{done_item.title}'.",
        )

    def _handle_query_free_slots(
        self,
        intent: TaskIntent,
        *,
        now_dt: datetime,
        tz: ZoneInfo,
    ) -> Decision:
        from scheduler.resolver import resolve_time_spec
        from scheduler.suggest import suggest_slots

        target_date, _ = self._resolve_date_or_today(intent.date, now_dt)
        preferred_start: Optional[datetime] = None
        earliest: Optional[datetime] = None
        deadline: Optional[datetime] = None

        if intent.time is not None:
            t_start, t_end, _, _ = resolve_time_spec(
                intent.time,
                target_date,
                intent.duration_min,
                conn_or_store=self.store,
                config=self.config,
                tz_name=self.config.tz,
            )
            preferred_start = t_start
            if intent.time.type == "window":
                earliest = t_start
                deadline = t_end

        suggest_res = suggest_slots(
            self.store,
            duration_min=intent.duration_min,
            context_tag=intent.context_tag,
            preferred_date=target_date,
            preferred_start_utc=preferred_start,
            earliest_utc=earliest,
            deadline_utc=deadline,
            config=self.config,
            count=self.config.default_slots_count,
            tz_name=self.config.tz,
        )
        resolved_out = ResolvedDateOutput(
            date=target_date.isoformat(),
            weekday=_WEEKDAY_VI[target_date.weekday()],
        )
        if suggest_res.no_slot or not suggest_res.slots:
            return Decision(
                status="NO_SLOT",
                resolved=resolved_out,
                message="Không tìm thấy khung giờ trống phù hợp.",
            )
        return Decision(
            status="OK",
            resolved=resolved_out,
            candidate_slots=_slots_to_output(suggest_res.slots, tz),
            needs_confirmation=False,
        )

    def _handle_day_override(
        self,
        intent: TaskIntent,
        *,
        commit: bool,
        now_dt: datetime,
    ) -> Decision:
        if intent.date is None or intent.override_mode is None:
            return Decision(
                status="NEEDS_CLARIFICATION",
                needs_confirmation=True,
                message="Cần ngày và chế độ ghi đè (disable/replace).",
            )
        target_date, _ = self._resolve_date_or_today(intent.date, now_dt)
        resolved_out = ResolvedDateOutput(
            date=target_date.isoformat(),
            weekday=_WEEKDAY_VI[target_date.weekday()],
        )

        if (
            intent.override_mode == "disable"
            and intent.context_tag.strip().lower() == "sleep"
            and not intent.confirm_sleep_override
        ):
            return Decision(
                status="CONFLICT",
                resolved=resolved_out,
                needs_confirmation=False,
                message="Từ chối tắt khung giờ ngủ ('sleep') khi chưa có xác nhận rõ.",
            )

        echo_back = (
            f"Áp dụng ghi đè '{intent.override_mode}' cho '{intent.context_tag}' "
            f"vào {resolved_out.weekday} {target_date:%d/%m/%Y}, đúng không?"
        )
        if not commit:
            return Decision(
                status="OK",
                resolved=resolved_out,
                needs_confirmation=True,
                echo_back=echo_back,
            )

        self.set_day_override(
            date_from=target_date.isoformat(),
            context_tag=intent.context_tag,
            mode=intent.override_mode,
            replace_with_context=intent.replace_with_context,
            confirm_sleep_override=intent.confirm_sleep_override,
            actor="llm",
        )
        return Decision(
            status="OK",
            resolved=resolved_out,
            needs_confirmation=False,
            echo_back=echo_back,
            message=f"Đã lưu ghi đè '{intent.override_mode}' cho '{intent.context_tag}' ngày {resolved_out.date}.",
        )

    def _handle_snooze(
        self,
        intent: TaskIntent,
        *,
        commit: bool,
        now_dt: datetime,
        tz: ZoneInfo,
    ) -> Decision:
        query = intent.target_query or TargetQuery(reference="last")
        target = self.target_resolver.resolve(query, now=now_dt, for_reminder=True)
        if target.status == "not_found":
            return Decision(
                status="NOT_FOUND",
                message="Không tìm thấy nhắc nhở phù hợp để hoãn.",
            )
        if target.status == "needs_clarification" or target.item is None or target.reminder is None:
            titles = ", ".join(it.title for it in target.candidates)
            return Decision(
                status="NEEDS_CLARIFICATION",
                needs_confirmation=True,
                message=f"Có nhiều nhắc nhở phù hợp ({titles}), bạn muốn hoãn mục nào?",
            )

        snooze_min = intent.snooze_minutes or 10
        until_dt = now_dt + timedelta(minutes=snooze_min)
        until_loc = until_dt.astimezone(tz)
        resolved_out = ResolvedDateOutput(
            date=until_loc.date().isoformat(),
            weekday=_WEEKDAY_VI[until_loc.weekday()],
            range=f"{until_loc:%H:%M}-{until_loc:%H:%M}",
        )
        echo_back = (
            f"Hoãn nhắc nhở '{target.item.title}' đến {until_loc:%H:%M} "
            f"({resolved_out.weekday} {until_loc:%d/%m/%Y}), đúng không?"
        )

        if not commit:
            return Decision(
                status="OK",
                resolved=resolved_out,
                needs_confirmation=True,
                echo_back=echo_back,
            )

        engine = self.reminder_engine or ReminderEngine(self.store, config=self.config)
        assert target.reminder.id is not None
        try:
            engine.snooze(target.reminder.id, until_dt)
        except SnoozeLimitError as err:
            return Decision(
                status="CONFLICT",
                resolved=resolved_out,
                needs_confirmation=True,
                message=str(err),
            )
        if self.reminder_engine is not None:
            self._wake_reminders()
        return Decision(
            status="OK",
            resolved=resolved_out,
            needs_confirmation=False,
            echo_back=echo_back,
            message=f"Đã hoãn nhắc nhở '{target.item.title}' đến {until_loc:%H:%M}.",
        )

    def _handle_list_schedule(
        self,
        intent: TaskIntent,
        *,
        now_dt: datetime,
        tz: ZoneInfo,
    ) -> Decision:
        from scheduler.expander import expand_items

        target_date, _ = self._resolve_date_or_today(intent.date, now_dt)
        day_start = datetime.combine(target_date, time(0, 0), tzinfo=tz).astimezone(timezone.utc)
        day_end = day_start + timedelta(days=1)
        occs = sorted(
            expand_items(self.store, day_start, day_end, include_statuses=("SCHEDULED",)),
            key=lambda occ: (occ.raw_start_utc, occ.item_id),
        )
        resolved_out = ResolvedDateOutput(
            date=target_date.isoformat(),
            weekday=_WEEKDAY_VI[target_date.weekday()],
        )

        upcoming_all = []
        if intent.date is None:
            seen_keys = {
                (occ.item_id, occ.recurrence_id, occ.raw_start_utc) for occ in occs
            }
            raw_upcoming = expand_items(
                self.store,
                day_end,
                day_end + timedelta(days=14),
                include_statuses=("SCHEDULED",),
            )
            upcoming_all = sorted(
                (
                    occ
                    for occ in raw_upcoming
                    if (occ.item_id, occ.recurrence_id, occ.raw_start_utc) not in seen_keys
                ),
                key=lambda occ: (occ.raw_start_utc, occ.item_id),
            )

        # Remember only when the full un-truncated result resolves unambiguously to 1 item;
        # otherwise clear any stale reference so ambiguous follow-ups don't target the wrong item.
        total_items = occs + upcoming_all
        distinct_ids = {occ.item_id for occ in total_items}
        if len(total_items) == 1 and len(distinct_ids) == 1:
            self.target_resolver.remember(item_id=total_items[0].item_id, now=now_dt)
        else:
            self.target_resolver.clear_memory()

        listed_ranges: List[str] = []
        today_lines: List[str] = []
        for occ in occs:
            rng = _format_range_local(occ.raw_start_utc, occ.raw_end_utc, tz)
            listed_ranges.append(rng)
            today_lines.append(f"{rng} {occ.title}")

        upcoming_limit = 5
        shown_upcoming = upcoming_all[:upcoming_limit]
        extra_upcoming = max(0, len(upcoming_all) - len(shown_upcoming))
        up_lines: List[str] = []
        for occ in shown_upcoming:
            loc_d = occ.raw_start_utc.astimezone(tz).date()
            wd = _WEEKDAY_VI[loc_d.weekday()]
            rng = _format_range_local(occ.raw_start_utc, occ.raw_end_utc, tz)
            listed_ranges.append(rng)
            up_lines.append(f"{wd} {loc_d:%d/%m/%Y} {rng} {occ.title}")

        extra_suffix = f" (còn {extra_upcoming} mục khác)" if extra_upcoming else ""
        if not occs:
            msg = f"Không có lịch nào vào {resolved_out.weekday} {target_date:%d/%m/%Y}."
            if up_lines:
                msg += " Sắp tới: " + "; ".join(up_lines) + extra_suffix + "."
        elif up_lines:
            msg = (
                f"Hôm nay ({resolved_out.weekday} {target_date:%d/%m/%Y}): "
                + "; ".join(today_lines)
                + ". Sắp tới: "
                + "; ".join(up_lines)
                + extra_suffix
                + "."
            )
        else:
            msg = "; ".join(today_lines)

        return Decision(
            status="OK",
            resolved=resolved_out,
            listed_ranges=listed_ranges,
            message=msg,
        )

    def _handle_undo(self, intent: TaskIntent, *, commit: bool) -> Decision:
        audit_id = intent.audit_id
        if audit_id is None:
            entries = [e for e in list_audit(self.store, limit=20) if not e.undone]
            if not entries or entries[0].id is None:
                return Decision(
                    status="NOT_FOUND",
                    message="Không có thao tác nào gần đây để hoàn tác.",
                )
            audit_id = entries[0].id

        echo_back = f"Hoàn tác thao tác #{audit_id}, đúng không?"
        if not commit:
            return Decision(
                status="OK",
                needs_confirmation=True,
                echo_back=echo_back,
            )

        res = self.undo(audit_id, actor="llm")
        if res.get("ok"):
            return Decision(
                status="OK",
                needs_confirmation=False,
                message=f"Đã hoàn tác thao tác #{audit_id}.",
            )
        return Decision(
            status="CONFLICT",
            needs_confirmation=False,
            message=res.get("reason") or f"Không thể hoàn tác thao tác #{audit_id}.",
        )
