"""Audit logging and transactional undo for the Context-Aware Scheduling Core."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from scheduler.models import (
    DEFAULT_EVENT_REMINDER_OFFSETS,
    DEFAULT_REMINDER_HORIZON_DAYS,
    DEFAULT_TASK_REMINDER_OFFSETS,
    AuditLogEntry,
    Item,
    format_utc,
)
from scheduler.store import SchedulerStore

_ITEM_RESTORE_COLUMNS = (
    "kind",
    "title",
    "context_tag",
    "status",
    "hardness",
    "flexibility",
    "priority",
    "duration_min",
    "start_utc",
    "end_utc",
    "is_all_day",
    "date_local",
    "rrule",
    "dtstart_local",
    "tz",
    "exdates",
    "travel_before_min",
    "travel_after_min",
    "reminder_offsets_json",
    "earliest_utc",
    "deadline_utc",
)


def _serialize_audit_obj(obj: Any) -> Optional[str]:
    if obj is None:
        return None
    if isinstance(obj, str):
        return obj
    if isinstance(obj, Item):
        return json.dumps(SchedulerStore.item_to_dict(obj), ensure_ascii=False)
    if isinstance(obj, dict):
        return json.dumps(obj, ensure_ascii=False)
    return json.dumps(obj, ensure_ascii=False, default=str)


def _dict_to_item(data: Dict[str, Any]) -> Item:
    return Item(
        id=data.get("id"),
        kind=data["kind"],
        title=data["title"],
        context_tag=data["context_tag"],
        status=data.get("status", "SCHEDULED"),
        hardness=data.get("hardness", "STRICT"),
        flexibility=data.get("flexibility", "FIXED"),
        priority=int(data.get("priority", 3)),
        duration_min=int(data.get("duration_min", 30)),
        start_utc=data.get("start_utc"),
        end_utc=data.get("end_utc"),
        is_all_day=bool(data.get("is_all_day", False)),
        date_local=data.get("date_local"),
        rrule=data.get("rrule"),
        dtstart_local=data.get("dtstart_local"),
        tz=data.get("tz", "Asia/Ho_Chi_Minh"),
        exdates=list(data.get("exdates") or []),
        travel_before_min=int(data.get("travel_before_min", 0)),
        travel_after_min=int(data.get("travel_after_min", 0)),
        reminder_offsets=(
            list(data["reminder_offsets"])
            if data.get("reminder_offsets") is not None
            else None
        ),
        earliest_utc=data.get("earliest_utc"),
        deadline_utc=data.get("deadline_utc"),
        version=int(data.get("version", 1)),
        created_at=data.get("created_at", ""),
        updated_at=data.get("updated_at", ""),
    )


def record_audit(
    conn: sqlite3.Connection,
    *,
    actor: str,
    action: str,
    item_id: Optional[int],
    before_obj: Any,
    after_obj: Any,
    reason: Optional[str] = None,
) -> int:
    """Insert an audit_log entry within an existing transaction and return its id."""
    ts_utc = format_utc(datetime.now(timezone.utc))
    before_json = _serialize_audit_obj(before_obj)
    after_json = _serialize_audit_obj(after_obj)
    cur = conn.execute(
        """
        INSERT INTO audit_log (
            ts_utc, actor, action, item_id, before_json, after_json, reason, undone
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0)
        """,
        (ts_utc, actor, action, item_id, before_json, after_json, reason),
    )
    return int(cur.lastrowid)


def list_audit(
    store: SchedulerStore | sqlite3.Connection,
    *,
    item_id: Optional[int] = None,
    limit: int = 50,
) -> List[AuditLogEntry]:
    """List recent audit log entries (newest first), optionally filtered by item_id."""
    lim = max(1, int(limit))

    def _query(conn: sqlite3.Connection) -> List[AuditLogEntry]:
        if item_id is not None:
            rows = conn.execute(
                "SELECT * FROM audit_log WHERE item_id = ? ORDER BY id DESC LIMIT ?",
                (int(item_id), lim),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?",
                (lim,),
            ).fetchall()
        return [SchedulerStore.row_to_audit(row) for row in rows]

    if isinstance(store, sqlite3.Connection):
        return _query(store)
    with store.read() as conn:
        return _query(conn)


def _restore_item_override(
    conn: sqlite3.Connection,
    item_id: int,
    before_override: Optional[Dict[str, Any]],
    after_override: Optional[Dict[str, Any]],
) -> None:
    """Restore an item_overrides record if an audit entry recorded occurrence override state."""
    if before_override is None and after_override is None:
        return
    if before_override is not None:
        conn.execute(
            """
            INSERT INTO item_overrides (
                item_id, recurrence_id, cancelled, new_start_utc, new_end_utc
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(item_id, recurrence_id) DO UPDATE SET
                cancelled = excluded.cancelled,
                new_start_utc = excluded.new_start_utc,
                new_end_utc = excluded.new_end_utc
            """,
            (
                item_id,
                before_override["recurrence_id"],
                int(bool(before_override.get("cancelled", False))),
                before_override.get("new_start_utc"),
                before_override.get("new_end_utc"),
            ),
        )
    elif after_override is not None:
        conn.execute(
            "DELETE FROM item_overrides WHERE item_id = ? AND recurrence_id = ?",
            (item_id, after_override["recurrence_id"]),
        )


def undo_audit(
    store: SchedulerStore,
    audit_id: int,
    *,
    actor: str = "user",
) -> Dict[str, Any]:
    """Undo an audit_log entry in a single transaction if the item was not modified afterwards."""
    from scheduler.reminders import sync_reminders_for_item

    now_dt = datetime.now(timezone.utc)
    now_str = format_utc(now_dt)

    with store.write() as conn:
        row = conn.execute(
            "SELECT * FROM audit_log WHERE id = ?",
            (int(audit_id),),
        ).fetchone()
        if row is None:
            return {
                "ok": False,
                "status": "not_found",
                "error": "audit_not_found",
                "audit_id": audit_id,
                "reason": f"Không tìm thấy bản ghi nhật ký #{audit_id}.",
            }
        if bool(row["undone"]):
            return {
                "ok": False,
                "status": "already_undone",
                "error": "already_undone",
                "audit_id": audit_id,
                "reason": f"Thao tác #{audit_id} đã được hoàn tác trước đó.",
            }

        item_id = int(row["item_id"]) if row["item_id"] is not None else None
        before_obj = json.loads(row["before_json"]) if row["before_json"] else None
        after_obj = json.loads(row["after_json"]) if row["after_json"] else None

        if item_id is None:
            # Handle day_override undo if recorded
            if row["action"] == "set_day_override" and after_obj and "id" in after_obj:
                conn.execute("DELETE FROM day_overrides WHERE id = ?", (int(after_obj["id"]),))
                conn.execute("UPDATE audit_log SET undone = 1 WHERE id = ?", (int(audit_id),))
                undo_log_id = record_audit(
                    conn,
                    actor=actor,
                    action="undo",
                    item_id=None,
                    before_obj=after_obj,
                    after_obj=None,
                    reason=f"Undo audit #{audit_id}",
                )
                return {
                    "ok": True,
                    "status": "undone",
                    "audit_id": int(audit_id),
                    "undo_audit_id": undo_log_id,
                    "item_id": None,
                    "item": None,
                }
            return {
                "ok": False,
                "status": "unsupported",
                "error": "no_item_to_undo",
                "audit_id": int(audit_id),
                "reason": f"Bản ghi #{audit_id} không gắn với mục lịch nào để hoàn tác.",
            }

        cur_row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        cur_dict = (
            SchedulerStore.item_to_dict(SchedulerStore.row_to_item(cur_row))
            if cur_row is not None
            else None
        )

        # Case 1: Original action created the item (before_obj is None, after_obj is not None)
        if before_obj is None and after_obj is not None:
            expected_version = after_obj.get("version")
            if cur_row is None:
                return {
                    "ok": False,
                    "status": "conflict",
                    "error": "item_missing",
                    "audit_id": int(audit_id),
                    "item_id": item_id,
                    "reason": f"Mục #{item_id} không còn tồn tại để hoàn tác.",
                }
            if expected_version is not None and int(cur_row["version"]) != int(expected_version):
                return {
                    "ok": False,
                    "status": "conflict",
                    "error": "version_mismatch",
                    "audit_id": int(audit_id),
                    "item_id": item_id,
                    "expected_version": int(expected_version),
                    "actual_version": int(cur_row["version"]),
                    "reason": (
                        f"Không thể hoàn tác vì mục #{item_id} đã bị sửa sau đó "
                        f"(version {cur_row['version']} != {expected_version})."
                    ),
                }
            conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
            conn.execute("UPDATE audit_log SET undone = 1 WHERE id = ?", (int(audit_id),))
            undo_log_id = record_audit(
                conn,
                actor=actor,
                action="undo",
                item_id=item_id,
                before_obj=cur_dict,
                after_obj=None,
                reason=f"Undo audit #{audit_id}",
            )
            return {
                "ok": True,
                "status": "undone",
                "audit_id": int(audit_id),
                "undo_audit_id": undo_log_id,
                "item_id": item_id,
                "item": None,
            }

        # Case 2: Original action updated/moved/cancelled/completed an existing item
        if before_obj is not None and after_obj is not None:
            expected_version = after_obj.get("version")
            if cur_row is None:
                return {
                    "ok": False,
                    "status": "conflict",
                    "error": "item_missing",
                    "audit_id": int(audit_id),
                    "item_id": item_id,
                    "reason": f"Mục #{item_id} không còn tồn tại để hoàn tác.",
                }
            if expected_version is not None and int(cur_row["version"]) != int(expected_version):
                return {
                    "ok": False,
                    "status": "conflict",
                    "error": "version_mismatch",
                    "audit_id": int(audit_id),
                    "item_id": item_id,
                    "expected_version": int(expected_version),
                    "actual_version": int(cur_row["version"]),
                    "reason": (
                        f"Không thể hoàn tác vì mục #{item_id} đã bị sửa sau đó "
                        f"(version {cur_row['version']} != {expected_version})."
                    ),
                }

            new_version = int(cur_row["version"]) + 1
            exdates_json = json.dumps(list(before_obj.get("exdates") or []), ensure_ascii=False)
            offsets_val = before_obj.get("reminder_offsets")
            offsets_json = (
                json.dumps(list(offsets_val), ensure_ascii=False)
                if offsets_val is not None
                else None
            )

            conn.execute(
                """
                UPDATE items SET
                    kind = ?, title = ?, context_tag = ?, status = ?,
                    hardness = ?, flexibility = ?, priority = ?, duration_min = ?,
                    start_utc = ?, end_utc = ?, is_all_day = ?, date_local = ?,
                    rrule = ?, dtstart_local = ?, tz = ?, exdates = ?,
                    travel_before_min = ?, travel_after_min = ?, reminder_offsets_json = ?,
                    earliest_utc = ?, deadline_utc = ?, version = ?, updated_at = ?
                WHERE id = ? AND version = ?
                """,
                (
                    before_obj["kind"],
                    before_obj["title"],
                    before_obj["context_tag"],
                    before_obj.get("status", "SCHEDULED"),
                    before_obj.get("hardness", "STRICT"),
                    before_obj.get("flexibility", "FIXED"),
                    int(before_obj.get("priority", 3)),
                    int(before_obj.get("duration_min", 30)),
                    before_obj.get("start_utc"),
                    before_obj.get("end_utc"),
                    int(bool(before_obj.get("is_all_day", False))),
                    before_obj.get("date_local"),
                    before_obj.get("rrule"),
                    before_obj.get("dtstart_local"),
                    before_obj.get("tz", "Asia/Ho_Chi_Minh"),
                    exdates_json,
                    int(before_obj.get("travel_before_min", 0)),
                    int(before_obj.get("travel_after_min", 0)),
                    offsets_json,
                    before_obj.get("earliest_utc"),
                    before_obj.get("deadline_utc"),
                    new_version,
                    now_str,
                    item_id,
                    int(cur_row["version"]),
                ),
            )

            _restore_item_override(
                conn,
                item_id,
                before_obj.get("_item_override"),
                after_obj.get("_item_override"),
            )

            restored_row = conn.execute(
                "SELECT * FROM items WHERE id = ?", (item_id,)
            ).fetchone()
            restored_item = SchedulerStore.row_to_item(restored_row)
            restored_dict = SchedulerStore.item_to_dict(restored_item)

            sync_reminders_for_item(
                conn,
                restored_item,
                now_utc=now_dt,
                horizon_days=DEFAULT_REMINDER_HORIZON_DAYS,
                default_task_offsets=DEFAULT_TASK_REMINDER_OFFSETS,
                default_event_offsets=DEFAULT_EVENT_REMINDER_OFFSETS,
            )

            conn.execute("UPDATE audit_log SET undone = 1 WHERE id = ?", (int(audit_id),))
            undo_log_id = record_audit(
                conn,
                actor=actor,
                action="undo",
                item_id=item_id,
                before_obj=cur_dict,
                after_obj=restored_dict,
                reason=f"Undo audit #{audit_id}",
            )
            return {
                "ok": True,
                "status": "undone",
                "audit_id": int(audit_id),
                "undo_audit_id": undo_log_id,
                "item_id": item_id,
                "item": restored_dict,
            }

        # Case 3: Original action deleted the item (before_obj is not None, after_obj is None)
        if before_obj is not None and after_obj is None:
            if cur_row is not None:
                return {
                    "ok": False,
                    "status": "conflict",
                    "error": "item_already_exists",
                    "audit_id": int(audit_id),
                    "item_id": item_id,
                    "reason": f"Mục #{item_id} đã tồn tại lại, không thể khôi phục.",
                }
            exdates_json = json.dumps(list(before_obj.get("exdates") or []), ensure_ascii=False)
            offsets_val = before_obj.get("reminder_offsets")
            offsets_json = (
                json.dumps(list(offsets_val), ensure_ascii=False)
                if offsets_val is not None
                else None
            )
            new_version = int(before_obj.get("version", 1)) + 1
            conn.execute(
                """
                INSERT INTO items (
                    id, kind, title, context_tag, status, hardness, flexibility,
                    priority, duration_min, start_utc, end_utc, is_all_day, date_local,
                    rrule, dtstart_local, tz, exdates, travel_before_min, travel_after_min,
                    reminder_offsets_json, earliest_utc, deadline_utc, version,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item_id,
                    before_obj["kind"],
                    before_obj["title"],
                    before_obj["context_tag"],
                    before_obj.get("status", "SCHEDULED"),
                    before_obj.get("hardness", "STRICT"),
                    before_obj.get("flexibility", "FIXED"),
                    int(before_obj.get("priority", 3)),
                    int(before_obj.get("duration_min", 30)),
                    before_obj.get("start_utc"),
                    before_obj.get("end_utc"),
                    int(bool(before_obj.get("is_all_day", False))),
                    before_obj.get("date_local"),
                    before_obj.get("rrule"),
                    before_obj.get("dtstart_local"),
                    before_obj.get("tz", "Asia/Ho_Chi_Minh"),
                    exdates_json,
                    int(before_obj.get("travel_before_min", 0)),
                    int(before_obj.get("travel_after_min", 0)),
                    offsets_json,
                    before_obj.get("earliest_utc"),
                    before_obj.get("deadline_utc"),
                    new_version,
                    before_obj.get("created_at") or now_str,
                    now_str,
                ),
            )
            restored_row = conn.execute(
                "SELECT * FROM items WHERE id = ?", (item_id,)
            ).fetchone()
            restored_item = SchedulerStore.row_to_item(restored_row)
            restored_dict = SchedulerStore.item_to_dict(restored_item)
            sync_reminders_for_item(conn, restored_item, now_utc=now_dt)
            conn.execute("UPDATE audit_log SET undone = 1 WHERE id = ?", (int(audit_id),))
            undo_log_id = record_audit(
                conn,
                actor=actor,
                action="undo",
                item_id=item_id,
                before_obj=None,
                after_obj=restored_dict,
                reason=f"Undo audit #{audit_id}",
            )
            return {
                "ok": True,
                "status": "undone",
                "audit_id": int(audit_id),
                "undo_audit_id": undo_log_id,
                "item_id": item_id,
                "item": restored_dict,
            }

        return {
            "ok": False,
            "status": "unsupported",
            "error": "empty_audit",
            "audit_id": int(audit_id),
            "reason": f"Bản ghi #{audit_id} thiếu dữ liệu before/after để hoàn tác.",
        }
