"""Integration tests for Context-Aware Scheduling Core within ALICE."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

from conftest import registry_with

from agent.agent import Agent
from agent.tools import NeedsConfirmation
from llm.client import AssistantTurn, ToolCall
from scheduler.models import DEFAULT_TZ, SchedulerConfig, format_utc
from scheduler.reminders import ReminderEngine
from scheduler.service import SchedulerService
from scheduler.store import SchedulerStore
from services.scheduler import ReminderScheduler

VN_TZ = ZoneInfo(DEFAULT_TZ)


def _future_local(days_ahead: int, hh: int, mm: int = 0) -> datetime:
    d = (datetime.now(VN_TZ) + timedelta(days=days_ahead)).date()
    return datetime(d.year, d.month, d.day, hh, mm, 0, tzinfo=VN_TZ)


def _make_core(tmp_path: Path):
    store = SchedulerStore(tmp_path / "scheduler.db")
    cfg = SchedulerConfig()
    engine = ReminderEngine(store, config=cfg)
    svc = SchedulerService(store, config=cfg, reminder_engine=engine)
    return store, engine, svc


# =============================================================================
# 1. One-time idempotent migration from tasks.json & reminders.json
# =============================================================================


def test_legacy_json_migration_idempotent_and_excludes_kind_do(tmp_path: Path):
    """migrate_legacy_json imports tasks + kind='remind', skips kind='do', and is idempotent."""
    tasks_path = tmp_path / "tasks.json"
    reminders_path = tmp_path / "reminders.json"

    tasks_path.write_text(
        json.dumps(
            [
                {"id": "t1", "text": "Mua sữa", "done": False, "created_at": "2026-12-01T08:00:00"},
                {"id": "t2", "text": "Đọc sách", "done": True, "created_at": "2026-12-01T09:00:00"},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    reminders_path.write_text(
        json.dumps(
            [
                {
                    "id": "r1",
                    "message": "Uống nước",
                    "fire_at": "2026-12-10T09:00:00",
                    "due_at": "2026-12-10T09:00:00",
                    "kind": "remind",
                },
                {
                    "id": "r2",
                    "message": "mở youtube",
                    "fire_at": "2026-12-10T22:30:00",
                    "due_at": "2026-12-10T22:30:00",
                    "kind": "do",
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    store = SchedulerStore(tmp_path / "scheduler.db")
    first = store.migrate_legacy_json(tasks_path=tasks_path, reminders_path=reminders_path)
    assert first == {"tasks": 2, "reminders": 1}

    with store.read() as conn:
        items = conn.execute("SELECT title, status, kind FROM items ORDER BY id ASC").fetchall()
        assert [(r["title"], r["status"], r["kind"]) for r in items] == [
            ("Mua sữa", "UNSCHEDULED", "TASK"),
            ("Đọc sách", "DONE", "TASK"),
            ("Uống nước", "SCHEDULED", "TASK"),
        ]
        # kind='do' must NOT appear in core DB
        assert all(r["title"] != "mở youtube" for r in items)
        rems = conn.execute("SELECT * FROM reminders").fetchall()
        assert len(rems) == 1

    # Second run is a strict no-op (idempotent)
    second = store.migrate_legacy_json(tasks_path=tasks_path, reminders_path=reminders_path)
    assert second == {"tasks": 0, "reminders": 0}


# =============================================================================
# 2. schedule_action (kind='do') preserves ReminderScheduler + destructive=True
# =============================================================================


def test_schedule_action_preserves_legacy_scheduler_and_destructive_gate(tmp_path: Path):
    """schedule_action routes kind='do' to ReminderScheduler and enforces destructive=True."""
    _, _, svc = _make_core(tmp_path)
    legacy_sched = ReminderScheduler(
        notify=lambda *a, **kw: None,
        store_path=str(tmp_path / "legacy_rem.json"),
    )
    reg = registry_with(scheduler=legacy_sched, scheduler_core=svc)

    tool = reg.get("schedule_action")
    assert tool is not None
    assert tool.destructive is True

    # Must block without confirmed=True
    try:
        reg.run("schedule_action", {"command": "mở youtube", "delay_minutes": 10})
        raise AssertionError("Expected NeedsConfirmation")
    except NeedsConfirmation as err:
        assert "mở youtube" in err.phrase

    # Confirmed execution saves kind='do' in legacy ReminderScheduler, NOT in core DB
    out = reg.run(
        "schedule_action",
        {"command": "mở youtube", "delay_minutes": 10},
        confirmed=True,
    )
    assert "tự làm" in out.lower()
    legacy_items = legacy_sched.list()
    assert len(legacy_items) == 1
    assert legacy_items[0]["kind"] == "do"
    assert legacy_items[0]["message"] == "mở youtube"
    assert svc.list_items() == []


# =============================================================================
# 3. smart_schedule intents + echo-back confirmation (agent.pending)
# =============================================================================


def test_smart_schedule_intents_and_agent_echo_back_confirmation(tmp_path: Path):
    """smart_schedule commits via echo-back confirmation (agent.pending) and runs intents."""
    _, _, svc = _make_core(tmp_path)
    legacy_sched = ReminderScheduler(
        notify=lambda *a, **kw: None,
        store_path=str(tmp_path / "legacy_rem.json"),
    )
    reg = registry_with(scheduler=legacy_sched, scheduler_core=svc)

    future_day = (datetime.now(VN_TZ) + timedelta(days=2)).date()
    future_iso = future_day.isoformat()

    class _ConfirmingLLM:
        def __init__(self):
            self.calls = 0

        def generate(self, *, system, messages, tools):
            self.calls += 1
            if self.calls == 1:
                return AssistantTurn(
                    tool_calls=[
                        ToolCall(
                            id="c1",
                            name="smart_schedule",
                            arguments={
                                "intent": "add_task",
                                "title": "Đọc tài liệu",
                                "date": {"type": "absolute", "iso": future_iso},
                                "time": {"type": "clock", "hh": 19, "mm": 0},
                                "duration_min": 60,
                                "context_tag": "personal",
                            },
                        )
                    ]
                )
            return AssistantTurn(text="Tôi đã thêm lịch Đọc tài liệu lúc 19:00-20:00 rồi.")

    agent = Agent(_ConfirmingLLM(), reg)
    reply1 = agent.run("Thêm việc đọc tài liệu lúc 19h")
    # Echo-back confirmation triggers agent.pending before DB write
    assert agent.pending is not None
    assert future_day.strftime("%d/%m/%Y") in reply1.text
    assert "19:00-20:00" in reply1.text
    assert svc.list_items() == []

    # User confirms -> executes smart_schedule, writes DB, clears pending
    reply2 = agent.run("có")
    assert agent.pending is None
    assert "19:00-20:00" in reply2.text
    items = svc.list_items(status="SCHEDULED")
    assert len(items) == 1
    assert items[0].title == "Đọc tài liệu"

    # Read-only intents work directly without confirmation gate
    slots_out = reg.run(
        "smart_schedule",
        {
            "intent": "query_free_slots",
            "date": {"type": "absolute", "iso": future_iso},
            "duration_min": 60,
            "context_tag": "personal",
        },
    )
    assert "khung giờ trống gợi ý" in slots_out.lower()

    list_out = reg.run(
        "smart_schedule",
        {"intent": "list_schedule", "date": {"type": "absolute", "iso": future_iso}},
    )
    assert "Đọc tài liệu" in list_out

    # Add a STRICT event at 10:00-11:00; an overlapping add_event is CONFLICT (not gated)
    svc.create_item(
        kind="EVENT",
        title="Họp cố định",
        context_tag="work",
        hardness="STRICT",
        flexibility="FIXED",
        start_utc=datetime(future_day.year, future_day.month, future_day.day, 10, 0, tzinfo=VN_TZ),
        end_utc=datetime(future_day.year, future_day.month, future_day.day, 11, 0, tzinfo=VN_TZ),
    )
    conflict_out = reg.run(
        "smart_schedule",
        {
            "intent": "add_event",
            "title": "Họp trùng giờ",
            "date": {"type": "absolute", "iso": future_iso},
            "time": {"type": "clock", "hh": 10, "mm": 15},
            "duration_min": 45,
            "context_tag": "work",
        },
    )
    assert "trùng" in conflict_out.lower() or "gợi ý" in conflict_out.lower()


# =============================================================================
# 4. Agent §7.5 14-day calendar privacy & §10.3 time verification + fallback
# =============================================================================


def test_agent_14day_calendar_privacy_and_10_3_time_fallback(tmp_path: Path):
    """Agent injects 14-day weekday table without leaking events, and falls back on hallucinated times."""
    _, _, svc = _make_core(tmp_path)
    secret_dt = _future_local(2, 10, 0)
    svc.create_item(
        kind="EVENT",
        title="Khám bệnh mật XYZ",
        context_tag="personal",
        start_utc=secret_dt,
        end_utc=secret_dt + timedelta(hours=1),
    )

    legacy_sched = ReminderScheduler(
        notify=lambda *a, **kw: None,
        store_path=str(tmp_path / "legacy_rem.json"),
    )
    reg = registry_with(scheduler=legacy_sched, scheduler_core=svc)

    captured_systems = []

    class _HallucinatingLLM:
        def __init__(self):
            self.step = 0

        def generate(self, *, system, messages, tools):
            captured_systems.append(system)
            self.step += 1
            if self.step == 1:
                return AssistantTurn(
                    tool_calls=[
                        ToolCall(
                            id="q1",
                            name="smart_schedule",
                            arguments={
                                "intent": "query_free_slots",
                                "date": {"type": "day_offset", "n": 2},
                                "duration_min": 60,
                                "context_tag": "personal",
                            },
                        )
                    ]
                )
            # LLM invents ungrounded clock time 21:45 absent from Decision
            return AssistantTurn(text="Bạn có thể đặt vào lúc 21:45 nhé.")

    agent = Agent(_HallucinatingLLM(), reg)
    reply = agent.run("Ngày kia tôi rảnh lúc nào?")

    # §7.5: 14-day table injected, zero personal event leakage
    assert captured_systems
    assert "Bảng ngày -> thứ (14 ngày tới):" in captured_systems[0]
    assert "Khám bệnh mật XYZ" not in captured_systems[0]

    # §10.3: ungrounded 21:45 rejected and replaced by deterministic fallback
    assert "21:45" not in reply.text
    assert reply.text == "Đã xử lý yêu cầu lịch."

    # Also test §10.3 fallback on a CONFLICT Decision (renders conflict + grounded slots)
    class _ConflictHallucinatingLLM:
        def __init__(self):
            self.step = 0

        def generate(self, *, system, messages, tools):
            self.step += 1
            if self.step == 1:
                return AssistantTurn(
                    tool_calls=[
                        ToolCall(
                            id="q1b",
                            name="smart_schedule",
                            arguments={
                                "intent": "add_event",
                                "title": "Họp mới",
                                "date": {"type": "day_offset", "n": 2},
                                "time": {"type": "clock", "hh": 10, "mm": 15},
                                "duration_min": 30,
                                "context_tag": "work",
                            },
                        )
                    ]
                )
            return AssistantTurn(text="Bị trùng, bạn chuyển sang 21:45 nhé.")

    reply_conflict_fb = Agent(_ConflictHallucinatingLLM(), reg).run("Đặt họp lúc 10:15 ngày kia")
    assert "21:45" not in reply_conflict_fb.text
    assert "Khung giờ bị trùng với:" in reply_conflict_fb.text
    assert "10:00-11:00" in reply_conflict_fb.text

    # Now verify grounded time in LLM response is preserved
    class _GroundedLLM:
        def __init__(self):
            self.step = 0

        def generate(self, *, system, messages, tools):
            self.step += 1
            if self.step == 1:
                return AssistantTurn(
                    tool_calls=[
                        ToolCall(
                            id="q2",
                            name="smart_schedule",
                            arguments={
                                "intent": "add_event",
                                "title": "Họp mới",
                                "date": {"type": "day_offset", "n": 2},
                                "time": {"type": "clock", "hh": 10, "mm": 15},
                                "duration_min": 30,
                                "context_tag": "work",
                            },
                        )
                    ]
                )
            return AssistantTurn(text="Khung 10:00-11:00 bị trùng với Khám bệnh mật XYZ rồi.")

    agent_ok = Agent(_GroundedLLM(), reg)
    reply_ok = agent_ok.run("Đặt họp lúc 10:15 ngày kia")
    assert "10:00-11:00" in reply_ok.text

    # When schedule tools are absent, 14-day calendar prompt is omitted
    reg_no_sched = registry_with()
    seen_no_sched = []

    class _SimpleLLM:
        def generate(self, *, system, messages, tools):
            seen_no_sched.append(system)
            return AssistantTurn(text="Xin chào.")

    Agent(_SimpleLLM(), reg_no_sched).run("Chào bạn")
    assert "Bảng ngày -> thứ (14 ngày tới):" not in seen_no_sched[0]


# =============================================================================
# 5. Reminder fire / gate-block / snooze flow with TargetResolver memory
# =============================================================================


def test_app_reminder_fire_gate_block_and_last_ref_snooze(tmp_path: Path):
    """_fire_core_reminder respects gate, remembers target, and enables 'reference=last' snooze."""
    import app as alice_app

    store, engine, svc = _make_core(tmp_path)
    fire_dt = datetime.now(timezone.utc).replace(second=0, microsecond=0) + timedelta(minutes=5)
    item = svc.create_item(
        kind="TASK",
        title="Uống thuốc huyết áp",
        context_tag="personal",
        start_utc=fire_dt,
        end_utc=fire_dt + timedelta(minutes=15),
        reminder_offsets=[0],
        now_utc=fire_dt - timedelta(minutes=10),
    )

    # Clear memory to ensure _fire_core_reminder itself populates TargetResolver
    svc.target_resolver.clear_memory()
    res = engine.process_due(now_utc=fire_dt)
    assert len(res["fired"]) == 1
    rem = res["fired"][0]

    bus = MagicMock()
    synth = MagicMock()

    # Case A: Gate allows speech (gate.reasons('global') is empty)
    dispatcher_open = SimpleNamespace(
        gate=SimpleNamespace(reasons=MagicMock(return_value=[])),
        submit=MagicMock(return_value=True),
    )
    spoken = alice_app._fire_core_reminder(dispatcher_open, synth, bus, svc, rem, item)
    assert spoken is True
    assert svc.target_resolver.last_referenced_item_id == item.id
    assert svc.target_resolver.last_referenced_reminder_id == rem.id

    # Case B: Gate blocks (global reasons non-empty) -> returns False, still remembers target
    svc.target_resolver.clear_memory()
    dispatcher_dnd = SimpleNamespace(
        gate=SimpleNamespace(reasons=MagicMock(return_value=["work_mode"])),
        submit=MagicMock(return_value=False),
    )
    blocked = alice_app._fire_core_reminder(dispatcher_dnd, synth, bus, svc, rem, item)
    assert blocked is False
    assert svc.target_resolver.last_referenced_item_id == item.id
    assert svc.target_resolver.last_referenced_reminder_id == rem.id

    # Missed summary handler emits proactive=True to bus and remembers last missed reminder
    svc.target_resolver.clear_memory()
    alice_app._handle_missed_core_reminders(
        dispatcher_open,
        synth,
        bus,
        svc,
        "Bạn đã lỡ 1 nhắc nhở: Uống thuốc huyết áp",
        missed_reminders=[rem],
    )
    bus.emit.assert_any_call(text="Bạn đã lỡ 1 nhắc nhở: Uống thuốc huyết áp", proactive=True)
    assert svc.target_resolver.last_referenced_item_id == item.id
    assert svc.target_resolver.last_referenced_reminder_id == rem.id

    # Follow-up voice "hoãn 15 phút" via smart_schedule snoozes via TargetResolver reference='last'
    legacy_sched = ReminderScheduler(
        notify=lambda *a, **kw: None,
        store_path=str(tmp_path / "legacy_rem.json"),
    )
    reg = registry_with(scheduler=legacy_sched, scheduler_core=svc)
    snooze_out = reg.run(
        "smart_schedule",
        {"intent": "snooze_reminder", "snooze_minutes": 15},
        confirmed=True,
    )
    assert "Đã hoãn nhắc nhở" in snooze_out
    assert "Uống thuốc huyết áp" in snooze_out

    with store.read() as conn:
        row = conn.execute("SELECT status, snooze_count, snoozed_until_utc FROM reminders WHERE id = ?", (rem.id,)).fetchone()
    assert row["status"] == "PENDING"
    assert row["snooze_count"] == 1
    assert row["snoozed_until_utc"] is not None
