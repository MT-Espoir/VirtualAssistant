"""Tests for unified SchedulerService reminders/ACTIONs, schema v3 migration, and schedule tools."""

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from agent.tools import ActionRefused
from conftest import registry_with
from features.schedule.tools import _parse_fire_time
from scheduler.expander import expand_items
from scheduler.models import SchedulerConfig
from scheduler.reminders import ReminderEngine
from scheduler.service import SchedulerService
from scheduler.store import SCHEMA_VERSION, SchedulerStore


def _make_env(tmp_path: Path, *, on_fire=None, on_action=None):
    store = SchedulerStore(tmp_path / "sched.db")
    cfg = SchedulerConfig()
    engine = ReminderEngine(store, config=cfg, on_fire=on_fire, on_action=on_action)
    svc = SchedulerService(store, config=cfg, reminder_engine=engine)
    return store, svc, engine


# --------------------------- Core Scheduler & ACTION --------------------------- #


def test_add_and_list(tmp_path: Path):
    _, svc, _ = _make_env(tmp_path)
    now = datetime(2030, 1, 1, 8, 0, tzinfo=timezone.utc)
    svc.create_item(
        kind="TASK", title="uống nước", context_tag="personal",
        start_utc=now, reminder_offsets=[0], now_utc=now - timedelta(minutes=5),
    )
    items = svc.list_items(kind="TASK")
    assert len(items) == 1 and items[0].title == "uống nước"


def test_due_only_returns_past(tmp_path: Path):
    notified = []
    now = datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc)
    _, svc, engine = _make_env(tmp_path, on_fire=lambda _r, it: notified.append(it.title) or True)
    svc.create_item(
        kind="TASK", title="đã tới hạn", context_tag="personal",
        start_utc=now - timedelta(minutes=1), reminder_offsets=[0],
        now_utc=now - timedelta(minutes=10),
    )
    svc.create_item(
        kind="TASK", title="chưa tới", context_tag="personal",
        start_utc=now + timedelta(minutes=10), reminder_offsets=[0],
        now_utc=now - timedelta(minutes=10),
    )
    engine.process_due(now)
    assert notified == ["đã tới hạn"]


def test_cancel(tmp_path: Path):
    _, svc, _ = _make_env(tmp_path)
    it = svc.schedule_action("họp", datetime(2030, 1, 1, 9, 0, tzinfo=timezone.utc))
    assert svc.cancel_action(it.action_task_id) is True
    assert svc.list_actions() == []
    assert svc.cancel_action("khong-co") is False


def test_persistence_reload(tmp_path: Path):
    db = tmp_path / "persist.db"
    svc1 = SchedulerService(SchedulerStore(db))
    svc1.create_item(
        kind="TASK", title="nhắc bền vững", context_tag="personal",
        start_utc=datetime(2030, 1, 1, 7, 0, tzinfo=timezone.utc), reminder_offsets=[0],
    )
    svc2 = SchedulerService(SchedulerStore(db))
    assert [it.title for it in svc2.list_items(kind="TASK")] == ["nhắc bền vững"]


def test_fire_due_marks_fired_and_calls_on_fire(tmp_path: Path):
    notified = []
    past = datetime.now(timezone.utc) - timedelta(seconds=1)
    store, svc, engine = _make_env(tmp_path, on_fire=lambda _r, it: notified.append((it.title, it.kind)) or True)
    svc.create_item(
        kind="TASK", title="việc quá hạn", context_tag="personal",
        start_utc=past, reminder_offsets=[0], now_utc=past - timedelta(minutes=5),
    )
    res = engine.process_due(datetime.now(timezone.utc))
    assert notified == [("việc quá hạn", "TASK")]
    assert len(res["fired"]) == 1
    with store.read() as conn:
        assert conn.execute("SELECT status FROM reminders").fetchone()["status"] == "FIRED"


def test_action_items_no_reminders_no_conflict_block_and_single_shot(tmp_path: Path):
    called = []

    def failing_action(item):
        called.append(item.action_command)
        raise RuntimeError("boom")

    now = datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc)
    store, svc, engine = _make_env(tmp_path, on_action=failing_action)
    act = svc.schedule_action("tắt máy lạnh", now - timedelta(seconds=1), now_utc=now - timedelta(minutes=5))
    assert act.kind == "ACTION" and act.tainted_at_schedule is True
    with store.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM reminders WHERE item_id = ?", (act.id,)).fetchone()[0] == 0

    assert expand_items(store, now - timedelta(hours=1), now + timedelta(hours=1)) == []

    with pytest.raises(RuntimeError):
        engine.process_due(now)
    # Single-shot CAS already marked DONE -> never re-fires even after failure
    assert svc.get_item(act.id).status == "DONE"
    assert engine.process_due(now + timedelta(hours=1))["actions"] == []
    assert called == ["tắt máy lạnh"]


def test_sqlite_v2_to_v3_migration_preserves_fk_and_children(tmp_path: Path):
    db = tmp_path / "v2.db"
    conn = sqlite3.connect(str(db))
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(
        """
        CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
        CREATE TABLE legacy_imports (source_path TEXT PRIMARY KEY, imported_at TEXT NOT NULL, rows_imported INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE routines (id INTEGER PRIMARY KEY, title TEXT NOT NULL, context_tag TEXT NOT NULL, rrule TEXT NOT NULL, dtstart_local TEXT NOT NULL, duration_min INTEGER NOT NULL, tz TEXT NOT NULL DEFAULT 'Asia/Ho_Chi_Minh', active INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE day_overrides (id INTEGER PRIMARY KEY, date_from TEXT NOT NULL, date_to TEXT NOT NULL, context_tag TEXT NOT NULL, mode TEXT NOT NULL CHECK (mode IN ('disable','replace')), replace_with_context TEXT, note TEXT);
        CREATE TABLE items (
          id INTEGER PRIMARY KEY,
          kind TEXT NOT NULL CHECK (kind IN ('EVENT','TASK')),
          title TEXT NOT NULL, context_tag TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'SCHEDULED' CHECK (status IN ('UNSCHEDULED','SCHEDULED','DONE','CANCELLED')),
          hardness TEXT NOT NULL DEFAULT 'STRICT' CHECK (hardness IN ('STRICT','SOFT')),
          flexibility TEXT NOT NULL DEFAULT 'FIXED' CHECK (flexibility IN ('FIXED','MOVABLE')),
          priority INTEGER NOT NULL DEFAULT 3, duration_min INTEGER NOT NULL,
          start_utc TEXT, end_utc TEXT, is_all_day INTEGER NOT NULL DEFAULT 0,
          date_local TEXT, rrule TEXT, dtstart_local TEXT,
          tz TEXT NOT NULL DEFAULT 'Asia/Ho_Chi_Minh', exdates TEXT,
          travel_before_min INTEGER NOT NULL DEFAULT 0, travel_after_min INTEGER NOT NULL DEFAULT 0,
          reminder_offsets_json TEXT, earliest_utc TEXT, deadline_utc TEXT,
          version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE INDEX idx_items_status_start ON items(status, start_utc);
        CREATE TABLE item_overrides (
          item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
          recurrence_id TEXT NOT NULL, cancelled INTEGER NOT NULL DEFAULT 0,
          new_start_utc TEXT, new_end_utc TEXT, PRIMARY KEY (item_id, recurrence_id)
        );
        CREATE TABLE policy_rules (task_context TEXT NOT NULL, blocker_kind TEXT NOT NULL CHECK (blocker_kind IN ('ITEM_STRICT','ITEM_SOFT','ROUTINE')), blocker_context TEXT NOT NULL DEFAULT '*', severity TEXT NOT NULL CHECK (severity IN ('OK','WARN','CONFLICT')), PRIMARY KEY (task_context, blocker_kind, blocker_context));
        CREATE TABLE reminders (
          id INTEGER PRIMARY KEY,
          item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
          occurrence_start_utc TEXT NOT NULL, offset_min INTEGER NOT NULL,
          next_fire_utc TEXT NOT NULL, snoozed_until_utc TEXT, snooze_count INTEGER NOT NULL DEFAULT 0,
          status TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING','FIRED','DISMISSED','MISSED')),
          fire_at_utc TEXT NOT NULL, next_attempt_utc TEXT, missed_reason TEXT
        );
        CREATE TABLE audit_log (id INTEGER PRIMARY KEY, ts_utc TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, item_id INTEGER, before_json TEXT, after_json TEXT, reason TEXT, undone INTEGER NOT NULL DEFAULT 0);
        INSERT INTO schema_migrations VALUES (1, '2030-01-01T00:00:00Z'), (2, '2030-01-01T00:00:00Z');
        INSERT INTO items(id, kind, title, context_tag, status, hardness, flexibility, priority, duration_min, start_utc, end_utc, created_at, updated_at)
        VALUES (10, 'EVENT', 'Họp cũ', 'work', 'SCHEDULED', 'STRICT', 'FIXED', 3, 60, '2030-01-02T09:00:00Z', '2030-01-02T10:00:00Z', '2030-01-01T00:00:00Z', '2030-01-01T00:00:00Z');
        INSERT INTO item_overrides VALUES (10, '2030-01-09T09:00', 1, NULL, NULL);
        INSERT INTO reminders VALUES (50, 10, '2030-01-02T09:00:00Z', 0, '2030-01-02T09:00:00Z', NULL, 0, 'PENDING', '2030-01-02T09:00:00Z', NULL, NULL);
        PRAGMA user_version = 2;
        """
    )
    conn.commit()
    conn.close()

    store = SchedulerStore(db)
    with store.read() as c:
        assert int(c.execute("PRAGMA user_version").fetchone()[0]) == SCHEMA_VERSION >= 4
        assert c.execute("PRAGMA foreign_key_check").fetchall() == []
        assert c.execute("SELECT title FROM items WHERE id = 10").fetchone()["title"] == "Họp cũ"
        assert c.execute("SELECT COUNT(*) FROM reminders WHERE item_id = 10").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM item_overrides WHERE item_id = 10").fetchone()[0] == 1

    svc = SchedulerService(store)
    act = svc.schedule_action("mở nhạc", datetime(2030, 1, 2, 11, 0, tzinfo=timezone.utc), tainted_at_schedule=False)
    assert act.kind == "ACTION" and act.tainted_at_schedule is False


def test_migrate_legacy_json_imports_do_with_fail_closed_taint(tmp_path: Path):
    rem_json = tmp_path / "reminders.json"
    rem_json.write_text(
        json.dumps([
            {"id": "d1", "message": "tắt đèn", "kind": "do", "fire_at": "2030-01-01T08:00:00"},
            {"id": "d2", "message": "mở nhạc", "kind": "do", "fire_at": "2030-01-01T09:00:00", "tainted_at_schedule": False},
            {"id": "r1", "message": "uống nước", "kind": "remind", "fire_at": "2030-01-01T10:00:00"},
        ]),
        encoding="utf-8",
    )
    store = SchedulerStore(tmp_path / "sched.db")
    imported = store.migrate_legacy_json(reminders_path=str(rem_json))
    assert imported["reminders"] == 3
    svc = SchedulerService(store)
    actions = {a.action_task_id: a for a in svc.list_actions()}
    assert set(actions) == {"d1", "d2"}
    assert actions["d1"].tainted_at_schedule is True
    assert actions["d2"].tainted_at_schedule is False
    with store.read() as c:
        rem_items = [r["item_id"] for r in c.execute("SELECT item_id FROM reminders").fetchall()]
    assert actions["d1"].id not in rem_items and actions["d2"].id not in rem_items


def test_write_error_raises_and_keeps_clean_db(tmp_path: Path, monkeypatch):
    _, svc, _ = _make_env(tmp_path)

    def boom():
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(svc.store, "write", boom)
    with pytest.raises(sqlite3.OperationalError):
        svc.schedule_action("họp", datetime(2030, 1, 1, 9, 0, tzinfo=timezone.utc))
    monkeypatch.undo()
    assert svc.list_actions() == []


# --------------------------- _parse_fire_time --------------------------- #


def test_parse_delay_minutes():
    now = datetime(2030, 1, 1, 10, 0)
    assert _parse_fire_time(delay_minutes=15, now=now) == now + timedelta(minutes=15)


def test_parse_at_hhmm_future():
    now = datetime(2030, 1, 1, 10, 0)
    assert _parse_fire_time(at="15:30", now=now) == datetime(2030, 1, 1, 15, 30)


def test_parse_at_hhmm_past_rolls_to_tomorrow():
    now = datetime(2030, 1, 1, 16, 0)
    assert _parse_fire_time(at="09:00", now=now) == datetime(2030, 1, 2, 9, 0)


def test_parse_none_when_no_input():
    assert _parse_fire_time() is None


def test_parse_delay_minutes_as_string_with_unit():
    now = datetime(2030, 1, 1, 10, 0)
    for v in ("5", "5 phút", "sau 5 phut", 5):
        assert _parse_fire_time(delay_minutes=v, now=now) == now + timedelta(minutes=5)


def test_parse_relative_leaked_into_at():
    now = datetime(2030, 1, 1, 10, 0)
    assert _parse_fire_time(at="5 phút", now=now) == now + timedelta(minutes=5)
    assert _parse_fire_time(at="2 tiếng", now=now) == now + timedelta(hours=2)
    assert _parse_fire_time(at="30 giây", now=now) == now + timedelta(seconds=30)


def test_parse_at_with_h_separator():
    now = datetime(2030, 1, 1, 10, 0)
    assert _parse_fire_time(at="15h30", now=now) == datetime(2030, 1, 1, 15, 30)


# --------------------------- Tool lập lịch --------------------------- #


def test_schedule_tools_registered_only_with_scheduler(tmp_path: Path):
    names_without = {s["name"] for s in registry_with(actions=MagicMock()).specs()}
    assert "schedule_reminder" not in names_without

    _, svc, _ = _make_env(tmp_path)
    names_with = {s["name"] for s in registry_with(actions=MagicMock(), scheduler_core=svc).specs()}
    assert {"schedule_reminder", "list_reminders", "cancel_reminder"} <= names_with


def test_schedule_reminder_tool_adds_task(tmp_path: Path):
    _, svc, _ = _make_env(tmp_path)
    reg = registry_with(actions=MagicMock(), scheduler_core=svc)
    out = reg.run("schedule_reminder", {"message": "gọi mẹ", "delay_minutes": 30})
    assert "Đã đặt nhắc" in out
    assert [it.title for it in svc.list_items(kind="TASK")] == ["gọi mẹ"]


def test_schedule_action_tool_adds_action_item(tmp_path: Path):
    _, svc, _ = _make_env(tmp_path)
    reg = registry_with(actions=MagicMock(), scheduler_core=svc)
    out = reg.run("schedule_action", {"command": "mở youtube", "at": "22:30"}, confirmed=True)
    assert "tự làm" in out.lower()
    act = svc.list_actions()[0]
    assert act.action_command == "mở youtube" and act.kind == "ACTION"


def test_schedule_action_refuses_late_night_care_collision_even_if_confirmed(tmp_path: Path):
    _, svc, _ = _make_env(tmp_path)
    reg = registry_with(actions=MagicMock(), scheduler_core=svc)

    with pytest.raises(ActionRefused):
        reg.run(
            "schedule_action",
            {"command": "cảnh báo thức khuya sau 23h30", "at": "23:30"},
            confirmed=True,
        )
    assert svc.list_actions() == []


def test_cancel_reminder_tool(tmp_path: Path):
    _, svc, _ = _make_env(tmp_path)
    reg = registry_with(actions=MagicMock(), scheduler_core=svc)
    item = svc.create_item(
        kind="TASK", title="việc", context_tag="personal",
        start_utc=datetime(2030, 1, 1, 9, 0, tzinfo=timezone.utc), reminder_offsets=[0],
    )
    out = reg.run("cancel_reminder", {"task_id": str(item.id)})
    assert "Đã hủy" in out
    assert svc.get_item(item.id).status == "CANCELLED"
