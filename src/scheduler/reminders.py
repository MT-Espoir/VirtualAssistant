"""Reminder generation, misfire coalescing, snooze control, and next-wakeup engine."""

from __future__ import annotations

import asyncio
import inspect
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from scheduler.models import (
    DEFAULT_EVENT_REMINDER_OFFSETS,
    DEFAULT_REMINDER_HORIZON_DAYS,
    DEFAULT_TASK_REMINDER_OFFSETS,
    Item,
    Reminder,
    SchedulerConfig,
    ensure_aware_utc,
    format_utc,
    parse_utc,
)
from scheduler.store import SchedulerStore


DND_RETRY_BACKOFF_SEC = 60


class SnoozeLimitError(ValueError):
    """Raised when a reminder has reached max_snooze consecutive snoozes."""


def _bind_callback_args(cb: Callable[..., Any], args: Tuple[Any, ...]) -> Tuple[Any, ...]:
    try:
        sig = inspect.signature(cb)
        params = list(sig.parameters.values())
        accepts_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        positional_count = sum(
            1
            for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        )
        return args if (accepts_varargs or positional_count >= len(args)) else args[:positional_count]
    except (TypeError, ValueError):
        return args[:1]


def _invoke_callback(cb: Optional[Callable[..., Any]], *args: Any) -> Any:
    if cb is None:
        return None
    result = cb(*_bind_callback_args(cb, args))
    if inspect.isawaitable(result):
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(result)
            return None
        except RuntimeError:
            return asyncio.run(result)
    return result


async def _invoke_callback_async(cb: Optional[Callable[..., Any]], *args: Any) -> Any:
    if cb is None:
        return None
    result = cb(*_bind_callback_args(cb, args))
    if inspect.isawaitable(result):
        return await result
    return result


def sync_reminders_for_item(
    conn: sqlite3.Connection,
    item: Item,
    *,
    now_utc: Optional[datetime] = None,
    horizon_days: int = DEFAULT_REMINDER_HORIZON_DAYS,
    default_task_offsets: Sequence[int] = DEFAULT_TASK_REMINDER_OFFSETS,
    default_event_offsets: Sequence[int] = DEFAULT_EVENT_REMINDER_OFFSETS,
) -> int:
    """Synchronize PENDING reminders for a single Item inside an active transaction.

    Expands occurrences in [now_utc, now_utc + horizon_days], deletes obsolete PENDING
    reminders, and inserts missing ones idempotently via INSERT OR IGNORE.
    Returns the number of newly inserted reminders.
    """
    from scheduler.expander import expand_items

    if item.id is None:
        return 0

    now_dt = ensure_aware_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    if item.status != "SCHEDULED" or item.kind not in ("EVENT", "TASK"):
        conn.execute(
            "DELETE FROM reminders WHERE item_id = ? AND status = 'PENDING'",
            (item.id,),
        )
        return 0

    window_end = now_dt + timedelta(days=int(horizon_days))

    # Preserve pending reminders from past occurrences that are still valid in the schedule
    # (e.g. waiting to be processed as fired/missed) while pruning truly obsolete ones.
    min_pending_row = conn.execute(
        "SELECT MIN(occurrence_start_utc) AS min_occ FROM reminders WHERE item_id = ? AND status = 'PENDING'",
        (item.id,),
    ).fetchone()
    expand_start = now_dt
    if min_pending_row is not None and min_pending_row["min_occ"]:
        min_pending_dt = parse_utc(min_pending_row["min_occ"])
        if min_pending_dt < expand_start:
            expand_start = min_pending_dt

    occurrences = [
        occ
        for occ in expand_items(conn, expand_start, window_end, include_statuses=("SCHEDULED",))
        if occ.item_id == item.id
    ]

    raw_offsets = (
        item.reminder_offsets
        if item.reminder_offsets is not None
        else (default_event_offsets if item.kind == "EVENT" else default_task_offsets)
    )
    offsets: List[int] = []
    for off in raw_offsets:
        off_int = int(off)
        if off_int not in offsets:
            offsets.append(off_int)

    valid_pairs: set[Tuple[str, int]] = set()
    to_insert: List[Tuple[int, str, int, str]] = []

    for occ in occurrences:
        occ_start = occ.raw_start_utc
        occ_start_str = format_utc(occ_start)
        for offset_int in offsets:
            fire_dt = occ_start - timedelta(minutes=offset_int)
            valid_pairs.add((occ_start_str, offset_int))
            if occ_start >= now_dt and fire_dt < now_dt:
                continue
            to_insert.append((item.id, occ_start_str, offset_int, format_utc(fire_dt)))

    existing_rows = conn.execute(
        "SELECT id, occurrence_start_utc, offset_min FROM reminders WHERE item_id = ? AND status = 'PENDING'",
        (item.id,),
    ).fetchall()
    obsolete_ids = [
        int(r["id"])
        for r in existing_rows
        if (r["occurrence_start_utc"], int(r["offset_min"])) not in valid_pairs
    ]
    if obsolete_ids:
        placeholders = ",".join("?" for _ in obsolete_ids)
        conn.execute(
            f"DELETE FROM reminders WHERE id IN ({placeholders})",
            obsolete_ids,
        )

    inserted = 0
    for row_vals in to_insert:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO reminders (
                item_id, occurrence_start_utc, offset_min, next_fire_utc, status
            ) VALUES (?, ?, ?, ?, 'PENDING')
            """,
            row_vals,
        )
        if cur.rowcount and cur.rowcount > 0:
            inserted += int(cur.rowcount)

    return inserted


def sync_all_reminders(
    store: SchedulerStore | sqlite3.Connection,
    *,
    now_utc: Optional[datetime] = None,
    config: Optional[SchedulerConfig] = None,
) -> int:
    """Synchronize reminders across all SCHEDULED items."""
    cfg = config or SchedulerConfig()
    now_dt = ensure_aware_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)

    def _run(conn: sqlite3.Connection) -> int:
        conn.execute(
            "DELETE FROM reminders WHERE status = 'PENDING' "
            "AND item_id IN (SELECT id FROM items WHERE status != 'SCHEDULED')"
        )
        rows = conn.execute("SELECT * FROM items WHERE status = 'SCHEDULED'").fetchall()
        total = 0
        for row in rows:
            item = SchedulerStore.row_to_item(row)
            total += sync_reminders_for_item(
                conn,
                item,
                now_utc=now_dt,
                horizon_days=cfg.reminder_horizon_days,
                default_task_offsets=cfg.task_reminder_offsets,
                default_event_offsets=cfg.event_reminder_offsets,
            )
        return total

    if isinstance(store, sqlite3.Connection):
        return _run(store)
    with store.write() as conn:
        return _run(conn)


class ReminderEngine:
    """Next-wakeup reminder processor supporting deterministic ticks, asyncio, and threading."""

    def __init__(
        self,
        store: SchedulerStore,
        *,
        on_fire: Optional[Callable[..., Any]] = None,
        on_missed_summary: Optional[Callable[..., Any]] = None,
        on_dnd_missed: Optional[Callable[..., Any]] = None,
        on_action: Optional[Callable[[Item], Any]] = None,
        config: Optional[SchedulerConfig] = None,
    ) -> None:
        self.store = store
        self.config = config or SchedulerConfig()
        self.on_fire = on_fire
        self.on_missed_summary = on_missed_summary
        self.on_dnd_missed = on_dnd_missed
        self.on_action = on_action
        self.wake_event = threading.Event()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._async_loop: Optional[asyncio.AbstractEventLoop] = None
        self._async_wake: Optional[asyncio.Event] = None

    def wake(self) -> None:
        """Signal the reminder loop to recompute SELECT MIN(fire_at_utc)."""
        self.wake_event.set()
        if self._async_loop is not None and self._async_wake is not None:
            try:
                self._async_loop.call_soon_threadsafe(self._async_wake.set)
            except RuntimeError:
                pass

    def next_fire_utc(self) -> Optional[datetime]:
        """Return the earliest pending reminder or scheduled ACTION timestamp or None."""
        with self.store.read() as conn:
            rem_row = conn.execute(
                "SELECT MIN(COALESCE(next_attempt_utc, fire_at_utc)) AS nxt FROM reminders WHERE status = 'PENDING'"
            ).fetchone()
            act_row = conn.execute(
                "SELECT MIN(start_utc) AS nxt FROM items WHERE kind = 'ACTION' AND status = 'SCHEDULED' AND start_utc IS NOT NULL"
            ).fetchone()
        candidates = [
            parse_utc(r["nxt"])
            for r in (rem_row, act_row)
            if r is not None and r["nxt"]
        ]
        return min(candidates) if candidates else None

    def _claim_due_actions_in_tx(self, now_dt: datetime) -> List[Item]:
        """Atomically transition due ACTION items SCHEDULED -> DONE (single-shot, no retry)."""
        now_str = format_utc(now_dt)
        claimed: List[Item] = []
        with self.store.write() as conn:
            rows = conn.execute(
                "SELECT id FROM items WHERE kind = 'ACTION' AND status = 'SCHEDULED' "
                "AND start_utc IS NOT NULL AND start_utc <= ? ORDER BY start_utc ASC, id ASC",
                (now_str,),
            ).fetchall()
            for r in rows:
                cur = conn.execute(
                    "UPDATE items SET status = 'DONE', updated_at = ? "
                    "WHERE id = ? AND kind = 'ACTION' AND status = 'SCHEDULED'",
                    (now_str, int(r["id"])),
                )
                if cur.rowcount == 1:
                    updated = conn.execute("SELECT * FROM items WHERE id = ?", (int(r["id"]),)).fetchone()
                    if updated is not None:
                        claimed.append(SchedulerStore.row_to_item(updated))
        return claimed

    def mark_fired(self, reminder_id: int) -> Optional[Reminder]:
        """Atomically transition PENDING -> FIRED after presentation succeeds."""
        with self.store.write() as conn:
            cur = conn.execute(
                "UPDATE reminders SET status = 'FIRED', snoozed_until_utc = NULL, "
                "snooze_count = 0, next_attempt_utc = NULL WHERE id = ? AND status = 'PENDING'",
                (int(reminder_id),),
            )
            if cur.rowcount <= 0:
                return None
            row = conn.execute("SELECT * FROM reminders WHERE id = ?", (int(reminder_id),)).fetchone()
        return SchedulerStore.row_to_reminder(row) if row is not None else None

    def defer_due_to_dnd(
        self,
        reminder_id: int,
        now_utc: Optional[datetime] = None,
        backoff_sec: int = DND_RETRY_BACKOFF_SEC,
    ) -> str:
        """Back off a DND-blocked PENDING reminder or mark MISSED(dnd) past grace window."""
        now_dt = ensure_aware_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        with self.store.write() as conn:
            row = conn.execute("SELECT * FROM reminders WHERE id = ?", (int(reminder_id),)).fetchone()
            if row is None or row["status"] != "PENDING":
                return "ignored"
            lag_min = (now_dt - parse_utc(row["fire_at_utc"])).total_seconds() / 60.0
            if lag_min <= float(self.config.misfire_grace_min):
                next_str = format_utc(now_dt + timedelta(seconds=int(backoff_sec)))
                cur = conn.execute(
                    "UPDATE reminders SET next_attempt_utc = ? WHERE id = ? AND status = 'PENDING'",
                    (next_str, int(reminder_id)),
                )
                status = "deferred" if cur.rowcount > 0 else "ignored"
            else:
                cur = conn.execute(
                    "UPDATE reminders SET status = 'MISSED', missed_reason = 'dnd', "
                    "next_attempt_utc = NULL WHERE id = ? AND status = 'PENDING'",
                    (int(reminder_id),),
                )
                status = "missed_dnd" if cur.rowcount > 0 else "ignored"
        if status == "deferred":
            self.wake()
        return status

    def _collect_due_in_tx(
        self, now_dt: datetime
    ) -> Tuple[List[Tuple[Reminder, Item]], List[Tuple[Reminder, Item]], Optional[str], List[Tuple[Reminder, Item]]]:
        now_str = format_utc(now_dt)
        due: List[Tuple[Reminder, Item]] = []
        raw_missed: List[Tuple[Reminder, Item]] = []
        dnd_missed: List[Tuple[Reminder, Item]] = []

        with self.store.write() as conn:
            rows = conn.execute(
                """
                SELECT r.*, i.id AS i_id, i.kind AS i_kind, i.title AS i_title,
                       i.context_tag AS i_context_tag, i.status AS i_status,
                       i.hardness AS i_hardness, i.flexibility AS i_flexibility,
                       i.priority AS i_priority, i.duration_min AS i_duration_min,
                       i.start_utc AS i_start_utc, i.end_utc AS i_end_utc,
                       i.is_all_day AS i_is_all_day, i.date_local AS i_date_local,
                       i.rrule AS i_rrule, i.dtstart_local AS i_dtstart_local,
                       i.tz AS i_tz, i.exdates AS i_exdates,
                       i.travel_before_min AS i_travel_before_min,
                       i.travel_after_min AS i_travel_after_min,
                       i.reminder_offsets_json AS i_reminder_offsets_json,
                       i.earliest_utc AS i_earliest_utc, i.deadline_utc AS i_deadline_utc,
                       i.version AS i_version, i.created_at AS i_created_at,
                       i.updated_at AS i_updated_at
                FROM reminders r
                JOIN items i ON i.id = r.item_id
                WHERE r.status = 'PENDING' AND COALESCE(r.next_attempt_utc, r.fire_at_utc) <= ?
                ORDER BY COALESCE(r.next_attempt_utc, r.fire_at_utc) ASC, r.id ASC
                """,
                (now_str,),
            ).fetchall()

            for row in rows:
                if row["i_status"] != "SCHEDULED":
                    conn.execute("DELETE FROM reminders WHERE id = ?", (int(row["id"]),))
                    continue

                rem = SchedulerStore.row_to_reminder(row)
                item = Item(
                    id=int(row["i_id"]),
                    kind=row["i_kind"],
                    title=row["i_title"],
                    context_tag=row["i_context_tag"],
                    status=row["i_status"],
                    hardness=row["i_hardness"],
                    flexibility=row["i_flexibility"],
                    priority=int(row["i_priority"]),
                    duration_min=int(row["i_duration_min"]),
                    start_utc=row["i_start_utc"],
                    end_utc=row["i_end_utc"],
                    is_all_day=bool(row["i_is_all_day"]),
                    date_local=row["i_date_local"],
                    rrule=row["i_rrule"],
                    dtstart_local=row["i_dtstart_local"],
                    tz=row["i_tz"],
                    travel_before_min=int(row["i_travel_before_min"] or 0),
                    travel_after_min=int(row["i_travel_after_min"] or 0),
                    earliest_utc=row["i_earliest_utc"],
                    deadline_utc=row["i_deadline_utc"],
                    version=int(row["i_version"]),
                    created_at=row["i_created_at"],
                    updated_at=row["i_updated_at"],
                )

                lag_min = (now_dt - parse_utc(rem.fire_at_utc)).total_seconds() / 60.0
                if lag_min <= float(self.config.misfire_grace_min):
                    due.append((rem, item))
                else:
                    reason = "dnd" if rem.next_attempt_utc is not None else "offline"
                    conn.execute(
                        "UPDATE reminders SET status = 'MISSED', missed_reason = ?, "
                        "next_attempt_utc = NULL WHERE id = ? AND status = 'PENDING'",
                        (reason, rem.id),
                    )
                    updated_row = conn.execute("SELECT * FROM reminders WHERE id = ?", (rem.id,)).fetchone()
                    updated_rem = SchedulerStore.row_to_reminder(updated_row)
                    (dnd_missed if reason == "dnd" else raw_missed).append((updated_rem, item))

        coalesced = self._coalesce_missed(raw_missed)
        summary_text: Optional[str] = None
        if coalesced:
            titles = ", ".join(item.title for _, item in coalesced)
            summary_text = f"Bạn đã lỡ {len(coalesced)} nhắc nhở: {titles}"

        return due, coalesced, summary_text, dnd_missed

    @staticmethod
    def _coalesce_missed(
        raw_missed: List[Tuple[Reminder, Item]]
    ) -> List[Tuple[Reminder, Item]]:
        """Coalesce missed reminders: for each recurring item keep only the latest occurrence."""
        latest_recurring: Dict[int, Tuple[Reminder, Item]] = {}
        non_recurring: List[Tuple[Reminder, Item]] = []

        for rem, item in raw_missed:
            if item.rrule:
                assert item.id is not None
                prev = latest_recurring.get(item.id)
                if prev is None or (rem.occurrence_start_utc, rem.fire_at_utc, rem.id or 0) >= (
                    prev[0].occurrence_start_utc,
                    prev[0].fire_at_utc,
                    prev[0].id or 0,
                ):
                    latest_recurring[item.id] = (rem, item)
            else:
                non_recurring.append((rem, item))

        combined = non_recurring + list(latest_recurring.values())
        combined.sort(key=lambda pair: (pair[0].fire_at_utc, pair[0].id or 0))
        return combined

    def _handle_due_result(
        self, rem: Reminder, item: Item, res: Any, now_dt: datetime, fired: List[Reminder]
    ) -> bool:
        if res is False:
            return self.defer_due_to_dnd(rem.id, now_utc=now_dt) == "missed_dnd"
        if res != "deferred_async":
            updated = self.mark_fired(rem.id)
            fired.append(updated if updated is not None else rem)
        return False

    def process_due(self, now_utc: Optional[datetime] = None) -> Dict[str, Any]:
        """Deterministically process all due reminders and scheduled ACTION items at now_utc."""
        now_dt = ensure_aware_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        due, coalesced, summary_text, dnd_missed = self._collect_due_in_tx(now_dt)
        actions = self._claim_due_actions_in_tx(now_dt)
        fired: List[Reminder] = []

        for rem, item in due:
            res = _invoke_callback(self.on_fire, rem, item)
            if self._handle_due_result(rem, item, res, now_dt, fired):
                _invoke_callback(self.on_dnd_missed, rem, item)

        for action_item in actions:
            _invoke_callback(self.on_action, action_item)

        for rem, item in dnd_missed:
            _invoke_callback(self.on_dnd_missed, rem, item)

        if coalesced and summary_text is not None:
            _invoke_callback(self.on_missed_summary, summary_text, [rem for rem, _ in coalesced])

        return {
            "fired": fired,
            "missed": [rem for rem, _ in coalesced],
            "missed_summary": summary_text,
            "dnd_missed": [rem for rem, _ in dnd_missed],
            "actions": actions,
        }

    async def process_due_async(self, now_utc: Optional[datetime] = None) -> Dict[str, Any]:
        """Async variant of process_due awaiting async callbacks."""
        now_dt = ensure_aware_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        due, coalesced, summary_text, dnd_missed = self._collect_due_in_tx(now_dt)
        actions = self._claim_due_actions_in_tx(now_dt)
        fired: List[Reminder] = []

        for rem, item in due:
            res = await _invoke_callback_async(self.on_fire, rem, item)
            if self._handle_due_result(rem, item, res, now_dt, fired):
                await _invoke_callback_async(self.on_dnd_missed, rem, item)

        for action_item in actions:
            await _invoke_callback_async(self.on_action, action_item)

        for rem, item in dnd_missed:
            await _invoke_callback_async(self.on_dnd_missed, rem, item)

        if coalesced and summary_text is not None:
            await _invoke_callback_async(
                self.on_missed_summary, summary_text, [rem for rem, _ in coalesced]
            )

        return {
            "fired": fired,
            "missed": [rem for rem, _ in coalesced],
            "missed_summary": summary_text,
            "dnd_missed": [rem for rem, _ in dnd_missed],
            "actions": actions,
        }

    def snooze(self, reminder_id: int, until_utc: datetime | str) -> Reminder:
        """Snooze a reminder until until_utc, enforcing max_snooze."""
        until_dt = (
            ensure_aware_utc(until_utc)
            if isinstance(until_utc, datetime)
            else parse_utc(until_utc)
        )
        until_str = format_utc(until_dt)

        with self.store.write() as conn:
            row = conn.execute(
                "SELECT * FROM reminders WHERE id = ?", (int(reminder_id),)
            ).fetchone()
            if row is None:
                raise ValueError(f"Không tìm thấy nhắc nhở #{reminder_id}.")
            rem = SchedulerStore.row_to_reminder(row)
            if rem.status == "DISMISSED":
                raise ValueError(f"Nhắc nhở #{reminder_id} đã bị hủy.")
            if rem.snooze_count >= int(self.config.max_snooze):
                raise SnoozeLimitError(
                    f"Nhắc nhở #{reminder_id} đã đạt giới hạn hoãn tối đa "
                    f"({self.config.max_snooze} lần). Bạn muốn dời mốc hay hủy nhắc?"
                )
            conn.execute(
                """
                UPDATE reminders
                SET snoozed_until_utc = ?, snooze_count = snooze_count + 1,
                    status = 'PENDING', next_attempt_utc = NULL
                WHERE id = ?
                """,
                (until_str, int(reminder_id)),
            )
            updated = conn.execute(
                "SELECT * FROM reminders WHERE id = ?", (int(reminder_id),)
            ).fetchone()

        self.wake()
        return SchedulerStore.row_to_reminder(updated)

    def cancel_snooze(self, reminder_id: int) -> Reminder:
        """Clear snoozed_until_utc without touching next_fire_utc or occurrence_start_utc."""
        with self.store.write() as conn:
            row = conn.execute(
                "SELECT * FROM reminders WHERE id = ?", (int(reminder_id),)
            ).fetchone()
            if row is None:
                raise ValueError(f"Không tìm thấy nhắc nhở #{reminder_id}.")
            conn.execute(
                "UPDATE reminders SET snoozed_until_utc = NULL WHERE id = ?",
                (int(reminder_id),),
            )
            updated = conn.execute(
                "SELECT * FROM reminders WHERE id = ?", (int(reminder_id),)
            ).fetchone()

        self.wake()
        return SchedulerStore.row_to_reminder(updated)

    def dismiss(self, reminder_id: int) -> Reminder:
        """Dismiss a reminder and reset snooze_count to 0."""
        with self.store.write() as conn:
            row = conn.execute(
                "SELECT * FROM reminders WHERE id = ?", (int(reminder_id),)
            ).fetchone()
            if row is None:
                raise ValueError(f"Không tìm thấy nhắc nhở #{reminder_id}.")
            conn.execute(
                """
                UPDATE reminders
                SET status = 'DISMISSED', snoozed_until_utc = NULL, snooze_count = 0
                WHERE id = ?
                """,
                (int(reminder_id),),
            )
            updated = conn.execute(
                "SELECT * FROM reminders WHERE id = ?", (int(reminder_id),)
            ).fetchone()

        self.wake()
        return SchedulerStore.row_to_reminder(updated)

    async def run_async(self, *, stop_event: Optional[asyncio.Event] = None) -> None:
        """Asyncio next-wakeup loop waiting on MIN(fire_at_utc) or wake_event."""
        self._async_loop = asyncio.get_running_loop()
        self._async_wake = asyncio.Event()
        last_horizon_sync = datetime.now(timezone.utc)

        try:
            while not (stop_event and stop_event.is_set()):
                self._async_wake.clear()
                self.wake_event.clear()

                now_dt = datetime.now(timezone.utc)
                if (now_dt - last_horizon_sync).total_seconds() >= 86400:
                    sync_all_reminders(self.store, now_utc=now_dt, config=self.config)
                    last_horizon_sync = now_dt

                await self.process_due_async(now_utc=now_dt)
                nxt = self.next_fire_utc()

                wait_tasks = [asyncio.create_task(self._async_wake.wait())]
                if stop_event is not None:
                    wait_tasks.append(asyncio.create_task(stop_event.wait()))

                timeout: Optional[float] = None
                if nxt is not None:
                    timeout = max(0.0, (nxt - datetime.now(timezone.utc)).total_seconds())

                try:
                    done, pending = await asyncio.wait(
                        wait_tasks,
                        timeout=timeout,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in pending:
                        task.cancel()
                    for task in done:
                        task.result()
                except asyncio.CancelledError:
                    for task in wait_tasks:
                        task.cancel()
                    raise
        finally:
            self._async_loop = None
            self._async_wake = None

    def _thread_loop(self) -> None:
        last_horizon_sync = datetime.now(timezone.utc)
        while not self._stop_event.is_set():
            self.wake_event.clear()
            now_dt = datetime.now(timezone.utc)
            if (now_dt - last_horizon_sync).total_seconds() >= 86400:
                sync_all_reminders(self.store, now_utc=now_dt, config=self.config)
                last_horizon_sync = now_dt

            self.process_due(now_utc=now_dt)
            nxt = self.next_fire_utc()
            timeout: Optional[float] = None
            if nxt is not None:
                timeout = max(0.0, (nxt - datetime.now(timezone.utc)).total_seconds())
            self.wake_event.wait(timeout=timeout)

    def start_thread(self) -> threading.Thread:
        """Start background daemon thread running the next-wakeup loop."""
        if self._thread is not None and self._thread.is_alive():
            return self._thread
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._thread_loop, name="ReminderEngineLoop", daemon=True
        )
        self._thread.start()
        return self._thread

    def stop_thread(self, timeout: float = 2.0) -> None:
        """Stop the background reminder thread cleanly."""
        self._stop_event.set()
        self.wake()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None
