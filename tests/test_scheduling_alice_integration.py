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


def test_smart_schedule_normalizes_llm_date_and_time_dicts(tmp_path: Path):
    """HỒI QUY: Gemini sinh {'day':8,'month':12,'year':2026} và {'hour':11,'minute':30}."""
    from scheduler.alice_bridge import build_task_intent, run_smart_schedule, smart_schedule_needs_confirm

    _, _, svc = _make_core(tmp_path)
    raw = {
        "intent": "add_event",
        "title": "Dự lễ tốt nghiệp của bạn",
        "date": {"day": 8, "year": 2026, "month": 12},
        "time": {"hour": 11, "minute": 30},
    }
    intent = build_task_intent(raw)
    assert intent.date.type == "absolute" and intent.date.iso == "2026-12-08"
    assert intent.time.type == "clock" and intent.time.hh == 11 and intent.time.mm == 30
    assert smart_schedule_needs_confirm(svc, raw) is True

    legacy_sched = ReminderScheduler(
        notify=lambda *a, **kw: None,
        store_path=str(tmp_path / "legacy_rem.json"),
    )
    reg = registry_with(scheduler=legacy_sched, scheduler_core=svc)

    class _LLM:
        def generate(self, *, system, messages, tools):
            return AssistantTurn(
                tool_calls=[ToolCall(id="c1", name="smart_schedule", arguments=raw)]
            )

    agent = Agent(_LLM(), reg)
    reply1 = agent.run("Đặt lịch 08/12/2026 lúc 11:30")
    assert agent.pending is not None
    assert "08/12/2026" in reply1.text and "11:30" in reply1.text

    reply2 = agent.run("có")
    assert agent.pending is None
    assert "11:30" in reply2.text
    assert len(svc.list_items(status="SCHEDULED")) == 1

    # Các biến thể phổ biến khác từ LLM + gợi ý schema khi lỗi
    alt1 = build_task_intent({"intent": "add_task", "title": "A", "date": {"date": "2026-12-08"}, "time": {"type": "clock", "time": "11:30"}})
    assert alt1.date.iso == "2026-12-08" and alt1.time.hh == 11 and alt1.time.mm == 30
    alt2 = build_task_intent({"intent": "add_task", "title": "B", "date": "08/12/2026", "time": "11 giờ 30"})
    assert alt2.date.iso == "2026-12-08" and alt2.time.hh == 11 and alt2.time.mm == 30
    alt3 = build_task_intent({"intent": "list_schedule", "date": "thứ ba"})
    assert alt3.date.type == "weekday" and alt3.date.weekday == "tue"

    err = run_smart_schedule(svc, {"intent": "add_task"})
    assert "iso" in err and "hh" in err


def test_smart_schedule_move_normalizes_target_query_and_lists_upcoming(tmp_path: Path):
    """HỒI QUY: Gemini sinh target_query={'title': ...} và list_schedule không truyền date."""
    from scheduler.alice_bridge import build_task_intent, run_smart_schedule, smart_schedule_needs_confirm

    _, _, svc = _make_core(tmp_path)
    future_day = (datetime.now(VN_TZ) + timedelta(days=3)).date()
    svc.create_item(
        kind="EVENT",
        title="Dự lễ tốt nghiệp của bạn",
        context_tag="personal",
        start_utc=datetime(future_day.year, future_day.month, future_day.day, 11, 30, tzinfo=VN_TZ),
        end_utc=datetime(future_day.year, future_day.month, future_day.day, 12, 0, tzinfo=VN_TZ),
    )

    # 1. list_schedule không truyền date -> vẫn thấy sự kiện sắp tới khi hôm nay trống
    upcoming_msg = run_smart_schedule(svc, {"intent": "list_schedule"})
    assert "Dự lễ tốt nghiệp của bạn" in upcoming_msg

    # 2. target_query={'title': ...} + new_time={'hour': 14, 'minute': 0}
    raw_move = {
        "intent": "move_item",
        "target_query": {"title": "Dự lễ tốt nghiệp của bạn"},
        "new_time": {"hour": 14, "minute": 0},
    }
    intent = build_task_intent(raw_move)
    assert intent.target_query.title_keywords == ["Dự lễ tốt nghiệp của bạn"]
    assert smart_schedule_needs_confirm(svc, raw_move) is True

    # 3. Top-level title (không có target_query) + khớp mờ nhiều từ khoá
    fuzzy = build_task_intent({
        "intent": "move_item",
        "title": "đi giữ lễ tốt nghiệp của người bạn",
        "new_time": {"hour": 14, "minute": 0},
    })
    assert fuzzy.target_query.title_keywords == ["đi giữ lễ tốt nghiệp của người bạn"]
    decision = svc.handle_intent(fuzzy, commit=True)
    assert decision.status in ("OK", "WARN")
    assert "14:00-14:30" in (decision.resolved.range or "")


def test_smart_schedule_add_without_time_commits_after_confirmation(tmp_path: Path):
    """HỒI QUY: add_task/add_event không có giờ phải ghi DB sau khi user xác nhận 'có' (kể cả Tier 2 WARN)."""
    _, _, svc = _make_core(tmp_path)
    legacy_sched = ReminderScheduler(
        notify=lambda *a, **kw: None,
        store_path=str(tmp_path / "legacy_rem.json"),
    )
    reg = registry_with(scheduler=legacy_sched, scheduler_core=svc)

    # Chọn ngày thứ Hai tương lai trong giờ work, context leisure -> Tier 2 WARN
    d = (datetime.now(VN_TZ) + timedelta(days=1)).date()
    while d.weekday() != 0:
        d = d + timedelta(days=1)

    class _NoTimeLLM:
        def generate(self, *, system, messages, tools):
            return AssistantTurn(
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="smart_schedule",
                        arguments={
                            "intent": "add_task",
                            "title": "Làm báo cáo",
                            "date": {"type": "absolute", "iso": d.isoformat()},
                            "context_tag": "leisure",
                        },
                    )
                ]
            )

    agent = Agent(_NoTimeLLM(), reg)
    reply1 = agent.run("Thêm việc làm báo cáo")
    assert agent.pending is not None
    assert svc.list_items() == []
    assert "đúng không" in reply1.text.lower() or "chắc chắn" in reply1.text.lower()

    # Cổng ToolRegistry vẫn chặn nếu gọi trực tiếp khi chưa confirmed=True
    import pytest
    from agent.tools import NeedsConfirmation
    with pytest.raises(NeedsConfirmation):
        reg.run(
            "smart_schedule",
            {
                "intent": "add_task",
                "title": "Làm báo cáo chưa duyệt",
                "date": {"type": "absolute", "iso": d.isoformat()},
            },
            confirmed=False,
        )
    assert svc.list_items() == []

    reply2 = agent.run("có")
    assert agent.pending is None
    assert "Đã thêm 'Làm báo cáo'" in reply2.text
    items = svc.list_items(status="SCHEDULED")
    assert len(items) == 1
    assert items[0].title == "Làm báo cáo"


def test_smart_schedule_window_add_message_and_list_schedule_10_3(tmp_path: Path):
    """HỒI QUY: window add không bị ghi đè message; list_schedule pass §10.3 verify_turn_response_times."""
    from scheduler.alice_bridge import (
        run_smart_schedule,
        turn_decision_scope,
        verify_turn_response_times,
    )

    _, _, svc = _make_core(tmp_path)
    d = (datetime.now(VN_TZ) + timedelta(days=1)).date()
    while d.weekday() != 0:
        d = d + timedelta(days=1)

    out_add = run_smart_schedule(
        svc,
        {
            "intent": "add_task",
            "title": "Họp đầu tuần",
            "date": {"type": "absolute", "iso": d.isoformat()},
            "time": {"type": "window", "label": "morning"},
            "context_tag": "work",
        },
    )
    assert out_add.startswith("Đã thêm 'Họp đầu tuần'")
    assert "khung giờ trống gợi ý" not in out_add.lower()

    # §10.3: list_schedule cung cấp listed_ranges hợp lệ mà không lạm dụng candidate_slots
    with turn_decision_scope() as decs:
        out_list = run_smart_schedule(
            svc, {"intent": "list_schedule", "date": {"type": "absolute", "iso": d.isoformat()}}
        )
        assert "08:00-08:30" in out_list
        assert decs[0].candidate_slots == []
        assert "08:00-08:30" in decs[0].listed_ranges
        assert verify_turn_response_times(f"Bạn có lịch {out_list}", decs) is True
        assert verify_turn_response_times("Bạn có lịch lúc 15:45", decs) is False

    out_free = run_smart_schedule(
        svc,
        {
            "intent": "query_free_slots",
            "date": {"type": "absolute", "iso": d.isoformat()},
            "context_tag": "work",
        },
    )
    assert out_free.startswith("Các khung giờ trống gợi ý:")


def test_smart_schedule_sleep_override_refusal_and_complete_task_and_aliases(tmp_path: Path):
    """HỒI QUY: tắt sleep khi chưa confirm không crash; complete_task nằm trong enum; move_item lọc nguồn."""
    from scheduler.alice_bridge import build_task_intent, run_smart_schedule, smart_schedule_needs_confirm

    _, _, svc = _make_core(tmp_path)
    legacy_sched = ReminderScheduler(
        notify=lambda *a, **kw: None,
        store_path=str(tmp_path / "legacy_rem.json"),
    )
    reg = registry_with(scheduler=legacy_sched, scheduler_core=svc)

    # 1. set_day_override disable sleep without confirm -> no PolicyValidationError crash
    args_sleep = {
        "intent": "set_day_override",
        "date": {"type": "day_offset", "n": 1},
        "context_tag": "sleep",
        "override_mode": "disable",
        "confirm_sleep_override": False,
    }
    assert smart_schedule_needs_confirm(svc, args_sleep) is False
    res_sleep = reg.run_result("smart_schedule", args_sleep, confirmed=True)
    assert res_sleep.status != "failed"
    assert "sleep" in res_sleep.render.lower()

    # 2. complete_task có trong schema enum và chạy được
    enum_vals = reg.get("smart_schedule").input_schema["properties"]["intent"]["enum"]
    assert "complete_task" in enum_vals

    # 3. move_item lọc theo date nguồn khi có cả date và new_date, kèm alias YYYY/MM/DD & 14h30p
    d1 = (datetime.now(VN_TZ) + timedelta(days=3)).date()
    d2 = d1 + timedelta(days=1)
    d3 = d1 + timedelta(days=2)
    for d in (d1, d2):
        svc.create_item(
            kind="EVENT",
            title="Họp nhóm",
            context_tag="work",
            start_utc=datetime(d.year, d.month, d.day, 9, 0, tzinfo=VN_TZ),
            end_utc=datetime(d.year, d.month, d.day, 9, 30, tzinfo=VN_TZ),
        )

    out_move = run_smart_schedule(
        svc,
        {
            "intent": "move_item",
            "target_query": {"title": "Họp nhóm"},
            "date": d1.strftime("%Y/%m/%d"),
            "new_date": d3.isoformat(),
            "new_time": "14h30p",
        },
    )
    assert "Đã dời 'Họp nhóm'" in out_move

    parsed_iso_time = build_task_intent(
        {
            "intent": "add_event",
            "title": "Test giây",
            "date": {"offset": 5},
            "time": "15:45:00",
        }
    )
    assert parsed_iso_time.date.type == "day_offset" and parsed_iso_time.date.n == 5
    assert parsed_iso_time.time.hh == 15 and parsed_iso_time.time.mm == 45


def test_clock_time_extraction_vietnamese_and_move_time_ranges(tmp_path: Path):
    """HỒI QUY: '11 giờ 30', '12 gồm', '2 giờ chiều' NFC/NFD & move_item với start_time/end_time."""
    import unicodedata
    import pytest
    from pydantic import ValidationError
    from scheduler.alice_bridge import build_task_intent, run_smart_schedule
    from scheduler.llm_contract import extract_clock_times

    # 1. Trích giờ tiếng Việt không khớp nhầm '12 gồm', giữ đúng '11 giờ 30' và '2 giờ chiều'
    sample = (
        "Thưa cậu chủ, lịch trình vào ngày 8 tháng 12 gồm một sự kiện là dự lễ tốt nghiệp "
        "diễn ra từ 11 giờ 30 đến 12 giờ trưa, sau đó dời đến 2 giờ chiều ạ."
    )
    assert extract_clock_times(sample) == ["11:30", "12:00", "14:00"]
    nfd_sample = unicodedata.normalize("NFD", "Lúc 11 giờ 30 đến 12 giờ trưa")
    assert extract_clock_times(nfd_sample) == ["11:30", "12:00"]
    assert extract_clock_times("Danh sách 12: gồm mục 8:5") == []

    # 2. Hỗ trợ các dạng range {start_time, end_time} trong move_item & ưu tiên duration_min tường minh
    r1 = build_task_intent({
        "intent": "move_item",
        "target_query": {"title": "Dự lễ tốt nghiệp của bạn"},
        "new_time": {"start_time": "11:30", "end_time": "14:00"},
    })
    assert r1.new_time.hh == 11 and r1.new_time.mm == 30 and r1.duration_min == 150

    r2 = build_task_intent({
        "intent": "move_item",
        "target_query": {"title_keywords": ["Dự lễ tốt nghiệp của bạn"]},
        "new_time": {
            "type": "clock_range",
            "start_time": {"type": "clock", "hh": 11, "mm": 30},
            "end_time": {"type": "clock", "hh": 14, "mm": 0},
        },
    })
    assert r2.new_time.hh == 11 and r2.new_time.mm == 30 and r2.duration_min == 150

    r3 = build_task_intent({
        "intent": "move_item",
        "target_query": "Dự lễ tốt nghiệp",
        "new_time": "11 giờ 30 - 2 giờ chiều",
    })
    assert r3.new_time.hh == 11 and r3.new_time.mm == 30 and r3.duration_min == 150

    # Nếu LLM truyền sẵn duration_min thì không bị range ghi đè
    r4 = build_task_intent({
        "intent": "move_item",
        "target_query": "Dự lễ tốt nghiệp",
        "new_time": {"start_time": "11:30", "end_time": "14:00"},
        "duration_min": 90,
    })
    assert r4.duration_min == 90

    # Khoảng giờ kết thúc <= bắt đầu phải báo ValidationError rõ
    with pytest.raises(ValidationError):
        build_task_intent({
            "intent": "move_item",
            "target_query": "Dự lễ tốt nghiệp",
            "new_time": {"start_time": "11:30", "end_time": "02:00"},
        })

    # End-to-end move_item đổi 11:30-12:00 thành 11:30-14:00
    _, _, svc = _make_core(tmp_path)
    d = (datetime.now(VN_TZ) + timedelta(days=3)).date()
    svc.create_item(
        kind="EVENT",
        title="Dự lễ tốt nghiệp của bạn",
        context_tag="personal",
        start_utc=datetime(d.year, d.month, d.day, 11, 30, tzinfo=VN_TZ),
        end_utc=datetime(d.year, d.month, d.day, 12, 0, tzinfo=VN_TZ),
    )
    out = run_smart_schedule(
        svc,
        {
            "intent": "move_item",
            "target_query": {"title": "Dự lễ tốt nghiệp của bạn", "date": d.isoformat()},
            "new_time": {"start_time": "11:30", "end_time": "14:00"},
        },
    )
    assert "11:30-14:00" in out
    moved_item = svc.list_items(status="SCHEDULED")[0]
    assert moved_item.duration_min == 150

    # list_schedule nhận date đặt nhầm bên trong target_query
    listed = run_smart_schedule(
        svc,
        {"intent": "list_schedule", "target_query": {"date": d.isoformat()}},
    )
    assert "11:30-14:00 Dự lễ tốt nghiệp của bạn" in listed
    assert "Không có lịch nào" not in listed


def test_list_schedule_includes_upcoming_when_today_has_events_and_dedups(tmp_path: Path):
    """HỒI QUY: list_schedule không truyền date phải trả cả hôm nay lẫn sắp tới, khử trùng & nhớ 1 mục."""
    from scheduler.alice_bridge import (
        run_smart_schedule,
        turn_decision_scope,
        verify_turn_response_times,
    )

    _, _, svc = _make_core(tmp_path)
    today = datetime.now(VN_TZ).date()

    # 1. Chỉ có duy nhất 1 mục sắp tới -> nhớ vào target_resolver để move_item không truyền target_query dùng được
    d1 = today + timedelta(days=2)
    single_evt = svc.create_item(
        kind="EVENT",
        title="Họp một mình",
        context_tag="work",
        start_utc=datetime(d1.year, d1.month, d1.day, 10, 0, tzinfo=VN_TZ),
        end_utc=datetime(d1.year, d1.month, d1.day, 10, 30, tzinfo=VN_TZ),
    )
    out_single = run_smart_schedule(svc, {"intent": "list_schedule"})
    assert "Sắp tới:" in out_single and "Họp một mình" in out_single
    assert svc.target_resolver.last_referenced_item_id == single_evt.id

    # move_item không truyền target_query nhưng memory còn hạn -> resolve thành công
    out_move = run_smart_schedule(
        svc,
        {"intent": "move_item", "new_time": "từ 11:30 cho đến 2 giờ chiều"},
    )
    assert "Đã dời 'Họp một mình'" in out_move
    assert "11:30-14:00" in out_move

    # 2. Thêm sự kiện hôm nay + sự kiện vắt qua nửa đêm + 6 sự kiện sắp tới -> khử trùng & cắt 5 + báo phần dư
    svc.create_item(
        kind="EVENT",
        title="Họp sáng nay",
        context_tag="work",
        start_utc=datetime(today.year, today.month, today.day, 9, 0, tzinfo=VN_TZ),
        end_utc=datetime(today.year, today.month, today.day, 9, 45, tzinfo=VN_TZ),
    )
    # Sự kiện vắt qua ranh giới ngày hôm nay -> ngày mai
    svc.create_item(
        kind="EVENT",
        title="Trực đêm",
        context_tag="work",
        start_utc=datetime(today.year, today.month, today.day, 23, 0, tzinfo=VN_TZ),
        end_utc=datetime((today + timedelta(days=1)).year, (today + timedelta(days=1)).month, (today + timedelta(days=1)).day, 1, 0, tzinfo=VN_TZ),
    )
    for k in range(1, 6):
        dk = today + timedelta(days=2 + k)
        svc.create_item(
            kind="EVENT",
            title=f"Sự kiện {k}",
            context_tag="work",
            start_utc=datetime(dk.year, dk.month, dk.day, 15, 0, tzinfo=VN_TZ),
            end_utc=datetime(dk.year, dk.month, dk.day, 16, 0, tzinfo=VN_TZ),
        )

    svc.target_resolver.clear_memory()
    with turn_decision_scope() as decs:
        out_both = run_smart_schedule(svc, {"intent": "list_schedule"})
        assert "Hôm nay" in out_both
        assert "09:00-09:45 Họp sáng nay" in out_both
        assert "Sắp tới:" in out_both
        assert "Họp một mình" in out_both
        assert out_both.count("Trực đêm") == 1
        assert "(còn 1 mục khác)" in out_both
        # Nhiều mục -> không ghi nhớ mơ hồ vào target_resolver
        assert svc.target_resolver.last_referenced_item_id is None
        assert verify_turn_response_times(out_both, decs) is True


def test_vietnamese_range_strings_and_prompts_dual_source_and_superseded_note(tmp_path: Path):
    """HỒI QUY: range 'từ...cho đến...', prompt kiểm tra 2 nguồn, và note khi pending bị hủy."""
    import pytest
    from pydantic import ValidationError
    from agent.agent import Agent
    from agent.tools import Tool, ToolRegistry
    from conftest import full_report
    from llm import prompts
    from llm.client import AssistantTurn, ToolCall
    from scheduler.alice_bridge import build_task_intent

    # 1. Range tiếng Việt hợp lệ & vẫn chặn khoảng lùi giờ
    parsed = build_task_intent({
        "intent": "move_item",
        "target_query": "Họp",
        "new_time": "từ 11:30 cho đến 2 giờ chiều",
    })
    assert parsed.new_time.hh == 11 and parsed.new_time.mm == 30 and parsed.duration_min == 150

    parsed2 = build_task_intent({
        "intent": "move_item",
        "target_query": "Họp",
        "new_time": "11h30 tới 14h",
    })
    assert parsed2.new_time.hh == 11 and parsed2.new_time.mm == 30 and parsed2.duration_min == 150

    parsed3 = build_task_intent({
        "intent": "move_item",
        "target_query": "Họp",
        "new_time": "11:30 – 14:00",
    })
    assert parsed3.new_time.hh == 11 and parsed3.new_time.mm == 30 and parsed3.duration_min == 150

    with pytest.raises(ValidationError):
        build_task_intent({
            "intent": "move_item",
            "target_query": "Họp",
            "new_time": "từ 11:30 cho đến 2 giờ",
        })

    # 2. Prompt merged chứa chỉ dẫn kiểm cả 2 nguồn và không dừng khi Google Calendar lỗi
    merged = prompts.merged(full_report())
    assert "list_schedule" in merged and "gws_calendar" in merged
    assert "KHÔNG dừng" in merged or "KHÔNG dừng lại" in merged

    # 3. Superseded pending: thêm note vào cuối system cho đúng lượt đó, không làm bẩn STM
    seen_systems = []

    class _FakeLLM:
        def __init__(self):
            self.step = 0

        def generate(self, *, system, messages, tools):
            seen_systems.append((system, list(messages)))
            self.step += 1
            if self.step == 1:
                return AssistantTurn(tool_calls=[ToolCall(id="c1", name="do_x", arguments={"v": "1"})])
            if self.step == 2:
                return AssistantTurn(tool_calls=[ToolCall(id="c2", name="do_x", arguments={"v": "2"})])
            return AssistantTurn(text="Đã hỏi lại xong.")

    reg = ToolRegistry()
    reg.register(Tool(
        name="do_x",
        description="test",
        input_schema={"type": "object", "properties": {"v": {"type": "string"}}},
        handler=lambda v="": f"ok {v}",
        destructive=True,
        confirm_message=lambda v="": f"chạy {v}",
    ))
    agent = Agent(_FakeLLM(), reg, system="BASE_STABLE")
    r1 = agent.run("chạy 1")
    assert agent.pending is not None and "chắc chắn" in r1.text.lower()

    # Người dùng sửa thông số thay vì nói 'có' -> hủy pending và gắn trạng thái lượt mới
    r2 = agent.run("đổi sang 2")
    assert agent.pending is not None and "chạy 2" in r2.text
    assert seen_systems[1][0].startswith("BASE_STABLE")
    assert "đã tự động hủy" in seen_systems[1][0]
    # Đảm bảo STM lưu câu gốc của user, không chèn note hệ thống vào user message
    assert seen_systems[1][1][-1].text == "đổi sang 2"
    assert all("đã tự động hủy" not in (m.text or "") for m in agent.stm.turns)


def test_cancel_item_with_top_level_date_and_wildcard_keywords(tmp_path: Path):
    """HỒI QUY: cancel_item/complete_task với date top-level, wildcard '*' và bộ nhớ phiên."""
    import pytest
    from pydantic import ValidationError
    from scheduler.alice_bridge import (
        build_task_intent,
        format_confirm_phrase,
        run_smart_schedule,
        smart_schedule_needs_confirm,
    )
    from scheduler.llm_contract import DateSpec, TargetQuery

    d = (datetime.now(VN_TZ) + timedelta(days=2)).date()

    # 1. Exact Call 1 payload: cancel_item chỉ truyền date ở top-level dạng {month, day, year}
    _, _, svc = _make_core(tmp_path / "c1")
    svc.create_item(
        kind="EVENT",
        title="Dự lễ tốt nghiệp của bạn",
        context_tag="personal",
        start_utc=datetime(d.year, d.month, d.day, 11, 30, tzinfo=VN_TZ),
        end_utc=datetime(d.year, d.month, d.day, 14, 0, tzinfo=VN_TZ),
    )
    raw_call1 = {
        "intent": "cancel_item",
        "date": {"month": d.month, "day": d.day, "year": d.year},
    }
    assert smart_schedule_needs_confirm(svc, raw_call1) is True
    assert "Dự lễ tốt nghiệp của bạn" in format_confirm_phrase(svc, raw_call1)
    out1 = run_smart_schedule(svc, raw_call1)
    assert "Đã hủy 'Dự lễ tốt nghiệp của bạn'" in out1
    assert svc.list_items(status="SCHEDULED") == []

    # 2. Exact Call 2 payload: cancel_item với date={type: absolute} + target_query={title_keywords: ["*"]}
    _, _, svc2 = _make_core(tmp_path / "c2")
    svc2.create_item(
        kind="EVENT",
        title="Dự lễ tốt nghiệp của bạn",
        context_tag="personal",
        start_utc=datetime(d.year, d.month, d.day, 11, 30, tzinfo=VN_TZ),
        end_utc=datetime(d.year, d.month, d.day, 14, 0, tzinfo=VN_TZ),
    )
    raw_call2 = {
        "intent": "cancel_item",
        "date": {"type": "absolute", "iso": d.isoformat()},
        "target_query": {"title_keywords": ["*"]},
    }
    assert smart_schedule_needs_confirm(svc2, raw_call2) is True
    out2 = run_smart_schedule(svc2, raw_call2)
    assert "Đã hủy 'Dự lễ tốt nghiệp của bạn'" in out2
    assert svc2.list_items(status="SCHEDULED") == []

    # 3. target_query={'title_keywords': ['tất cả'], 'date': iso} cũng bỏ wildcard và tìm theo ngày
    _, _, svc3 = _make_core(tmp_path / "c3")
    svc3.create_item(
        kind="EVENT",
        title="Khám răng",
        context_tag="personal",
        start_utc=datetime(d.year, d.month, d.day, 9, 0, tzinfo=VN_TZ),
        end_utc=datetime(d.year, d.month, d.day, 10, 0, tzinfo=VN_TZ),
    )
    out3 = run_smart_schedule(
        svc3,
        {
            "intent": "cancel_item",
            "target_query": {"title_keywords": ["tất cả"], "date": d.isoformat()},
        },
    )
    assert "Đã hủy 'Khám răng'" in out3

    # 4. Nhiều mục trong ngày d -> phải hỏi lại rõ tên các mục thay vì 'Không tìm thấy'
    _, _, svc4 = _make_core(tmp_path / "c4")
    svc4.create_item(
        kind="EVENT",
        title="Họp sáng",
        context_tag="work",
        start_utc=datetime(d.year, d.month, d.day, 9, 0, tzinfo=VN_TZ),
        end_utc=datetime(d.year, d.month, d.day, 10, 0, tzinfo=VN_TZ),
    )
    svc4.create_item(
        kind="EVENT",
        title="Họp chiều",
        context_tag="work",
        start_utc=datetime(d.year, d.month, d.day, 15, 0, tzinfo=VN_TZ),
        end_utc=datetime(d.year, d.month, d.day, 16, 0, tzinfo=VN_TZ),
    )
    raw_multi = {"intent": "cancel_item", "date": {"type": "absolute", "iso": d.isoformat()}}
    assert smart_schedule_needs_confirm(svc4, raw_multi) is False
    out_multi = run_smart_schedule(svc4, raw_multi)
    assert "Họp sáng" in out_multi and "Họp chiều" in out_multi
    assert "Không tìm thấy" not in out_multi

    # 5. cancel_item chỉ có wildcard '*' và KHÔNG có date -> ValidationError
    with pytest.raises(ValidationError):
        build_task_intent({"intent": "cancel_item", "target_query": {"title_keywords": ["*"]}})

    # 6. complete_task với date top-level (không có new_date) -> đưa date vào target_query.date
    _, _, svc6 = _make_core(tmp_path / "c6")
    svc6.create_item(
        kind="TASK",
        title="Nộp bài tập",
        context_tag="work",
        start_utc=datetime(d.year, d.month, d.day, 20, 0, tzinfo=VN_TZ),
        end_utc=datetime(d.year, d.month, d.day, 20, 30, tzinfo=VN_TZ),
    )
    out_done = run_smart_schedule(
        svc6,
        {"intent": "complete_task", "date": {"type": "absolute", "iso": d.isoformat()}},
    )
    assert "Đã hoàn thành 'Nộp bài tập'" in out_done

    # 7. cancel_item dùng bộ nhớ phiên ('last') khi không truyền target_query/date, nhưng ưu tiên date nếu có
    _, _, svc7 = _make_core(tmp_path / "c7")
    d2 = d + timedelta(days=1)
    evt_a = svc7.create_item(
        kind="EVENT",
        title="Sự kiện A",
        context_tag="personal",
        start_utc=datetime(d.year, d.month, d.day, 10, 0, tzinfo=VN_TZ),
        end_utc=datetime(d.year, d.month, d.day, 11, 0, tzinfo=VN_TZ),
    )
    evt_b = svc7.create_item(
        kind="EVENT",
        title="Sự kiện B",
        context_tag="personal",
        start_utc=datetime(d2.year, d2.month, d2.day, 10, 0, tzinfo=VN_TZ),
        end_utc=datetime(d2.year, d2.month, d2.day, 11, 0, tzinfo=VN_TZ),
    )
    svc7.target_resolver.remember(item_id=evt_a.id)
    out_explicit_date = run_smart_schedule(
        svc7,
        {"intent": "cancel_item", "date": {"type": "absolute", "iso": d2.isoformat()}},
    )
    assert "Đã hủy 'Sự kiện B'" in out_explicit_date

    svc7.target_resolver.remember(item_id=evt_a.id)
    out_mem = run_smart_schedule(svc7, {"intent": "cancel_item"})
    assert "Đã hủy 'Sự kiện A'" in out_mem

    # 8. TargetResolver.resolve trực tiếp với TargetQuery(title_keywords=['*'], date=...) vs không có date
    _, _, svc8 = _make_core(tmp_path / "c8")
    svc8.create_item(
        kind="EVENT",
        title="Lịch kiểm tra",
        context_tag="personal",
        start_utc=datetime(d.year, d.month, d.day, 14, 0, tzinfo=VN_TZ),
        end_utc=datetime(d.year, d.month, d.day, 15, 0, tzinfo=VN_TZ),
    )
    res_with_date = svc8.target_resolver.resolve(
        TargetQuery(title_keywords=["*"], date=DateSpec(type="absolute", iso=d.isoformat())),
    )
    assert res_with_date.status == "found" and res_with_date.item.title == "Lịch kiểm tra"
    res_no_date = svc8.target_resolver.resolve(TargetQuery(title_keywords=["*"]))
    assert res_no_date.status == "not_found"

    # 9. Hồi quy move_item: date đơn lẻ (không có new_date) vẫn là ngày ĐÍCH, không chuyển vào target_query.date
    moved_intent = build_task_intent(
        {
            "intent": "move_item",
            "target_query": {"title": "Lịch kiểm tra"},
            "date": d2.isoformat(),
        }
    )
    assert moved_intent.date is not None and moved_intent.date.iso == d2.isoformat()
    assert moved_intent.target_query is not None and moved_intent.target_query.date is None

