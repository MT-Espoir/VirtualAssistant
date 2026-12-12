"""Hợp đồng kết quả R1.3: `Task`, `aggregate`, và các entry point Agent (E1/E2), fast path
(E3), routine (E7). Xem `docs/alice_result_contract_spec.md` §3.2, §6."""

from types import SimpleNamespace

import pytest

from agent.agent import Agent
from agent.results import ActionResult, Task, aggregate
from agent.tools import Tool, ToolRegistry
from llm.client import AssistantTurn, ToolCall


def _r(status, reason=None, legacy=False):
    reason = reason or {"verified": "ok", "dispatched": "accepted_unverified",
                        "unknown": "deadline_exceeded", "failed": "remote_error",
                        "refused": "policy_refused", "declined": "user_declined",
                        "not_attempted": "target_changed"}[status]
    return ActionResult("x", name="t", status=status, reason=reason, layer="local",
                        legacy=legacy)


# --------------------------- aggregate (spec §3.2) --------------------------- #

@pytest.mark.parametrize("statuses, expected", [
    ([], ("answered", "ok")),
    (["declined", "declined"], ("declined", "user_declined")),
    (["verified", "failed"], ("partial", "remote_error")),
    (["verified", "declined"], ("partial", "user_declined")),
    # Có lỗi thật thì nêu lỗi, không che bằng lần từ chối đứng trước nó.
    (["verified", "declined", "failed"], ("partial", "remote_error")),
    (["unknown", "failed"], ("unknown", "deadline_exceeded")),
    (["failed", "refused"], ("failed", "remote_error")),
    (["declined", "failed"], ("failed", "remote_error")),
    (["verified", "dispatched"], ("dispatched", "accepted_unverified")),
    (["verified", "verified"], ("verified", "ok")),
])
def test_aggregate_follows_contract_table(statuses, expected):
    assert aggregate([_r(s) for s in statuses]) == expected


def test_cancelled_wins_over_actions():
    assert aggregate([_r("verified")], "superseded_by_new_request") == (
        "cancelled", "superseded_by_new_request")


def test_legacy_actions_do_not_count():
    legacy = _r("unknown", "legacy_unclassified", legacy=True)
    assert aggregate([legacy]) == ("unknown", "legacy_unclassified")
    assert aggregate([legacy, _r("verified")]) == ("verified", "ok")
    task = Task("agent", [legacy, _r("verified")])
    assert task.legacy and task.status == "verified"


def test_task_rejects_cancel_reason_outside_catalog():
    with pytest.raises(ValueError):
        Task("agent").cancel("vi_sao_cung_duoc")


# --------------------------- Agent E1/E2 --------------------------- #

class _ScriptLLM:
    def __init__(self, turns):
        self.turns = list(turns)

    def generate(self, *, system, messages, tools):
        return self.turns.pop(0)


def _registry(handler, **options):
    reg = ToolRegistry()
    reg.register(Tool("luu", "lưu", {"type": "object", "properties": {}}, handler,
                      **options))
    return reg


def _call():
    return AssistantTurn(tool_calls=[ToolCall("c1", "luu", {})])


def test_agent_turn_returns_task_with_its_actions():
    agent = Agent(_ScriptLLM([_call(), AssistantTurn(text="Xong.")]),
                  _registry(lambda: "Đã lưu.", evidence_policy="local_commit"))
    reply = agent.run("lưu giúp tôi")
    assert reply.task.entry_point == "agent"
    assert (reply.task.status, [a.name for a in reply.task.actions]) == ("verified", ["luu"])


def test_chat_only_turn_is_answered():
    reply = Agent(_ScriptLLM([AssistantTurn(text="Chào bạn.")]), ToolRegistry()).run("chào")
    assert reply.task.status == "answered"


def test_failed_tool_makes_task_failed_even_if_model_sounds_happy():
    def boom():
        raise OSError("đĩa đầy")
    agent = Agent(_ScriptLLM([_call(), AssistantTurn(text="Đã lưu rồi nhé!")]),
                  _registry(boom, evidence_policy="local_commit"))
    assert agent.run("lưu giúp tôi").task.status == "failed"


def _confirm_agent():
    reg = _registry(lambda: "Đã xóa.", destructive=True, evidence_policy="local_commit")
    return Agent(_ScriptLLM([_call()]), reg)


def test_confirmation_continues_the_same_task():
    agent = _confirm_agent()
    asked = agent.run("xóa đi")
    assert agent.pending is not None and asked.task.status == "answered"
    done = agent.run("có")
    assert done.task.task_id == asked.task.task_id and done.task.status == "verified"


def test_saying_no_records_declined_on_the_pending_task():
    agent = _confirm_agent()
    asked = agent.run("xóa đi")
    reply = agent.run("không")
    assert reply.task is asked.task
    assert (reply.task.status, reply.task.reason) == ("declined", "user_declined")


def test_panel_no_also_declines_and_closes_the_turn():
    agent = _confirm_agent()
    asked = agent.run("xóa đi")
    agent.confirm_pending("no")
    assert asked.task.status == "declined" and agent._luot is None


def test_changing_topic_cancels_the_pending_task():
    agent = _confirm_agent()
    agent.llm.turns.append(AssistantTurn(text="Đã mở."))
    asked = agent.run("xóa đi")
    agent.run("mở notepad")
    assert (asked.task.status, asked.task.reason) == ("cancelled", "superseded_by_new_request")


# --------------------------- fast path E3 --------------------------- #

def _fast_agent(handler, **options):
    return SimpleNamespace(registry=_registry(handler, **options))


def test_fast_path_returns_structured_result_and_task():
    import app
    agent = _fast_agent(lambda: "Đã đặt âm lượng 35%.", evidence_policy="local_commit")
    out = app._run_fast(agent, ("luu", {}))
    assert out == "Đã đặt âm lượng 35%." and out.status == "verified"


def test_fast_path_hides_exception_text_but_keeps_failed_status():
    import app

    def boom():
        raise RuntimeError("chi tiết nội bộ")
    out = app._run_fast(_fast_agent(boom), ("luu", {}))
    assert out == "Xin lỗi, có lỗi khi thực hiện." and out.status == "failed"


def test_dispatch_wraps_fast_result_in_fast_task(monkeypatch):
    import app
    from unittest.mock import MagicMock
    from utils.config import config
    monkeypatch.setattr(config, "FAST_COMMANDS", True)
    agent = _fast_agent(lambda: "Đã tạm dừng.", evidence_policy="dispatch_only")
    text, emotion, task = app._dispatch(agent, "tạm dừng", MagicMock(),
                                        fast_match=lambda _t: ("luu", {}))
    assert text == "Đã tạm dừng." and task.entry_point == "fast"
    assert task.status == "unknown"        # dispatch_only trả chuỗi: không tự thành verified


# --------------------------- routine E7 --------------------------- #

def _run_routine(monkeypatch, outcomes, pending_after=None):
    """Chạy routine với `_dispatch` giả trả lần lượt các task cho sẵn."""
    import app
    said = []
    agent = SimpleNamespace(pending=None)
    queue = list(outcomes)

    def fake_dispatch(_agent, step, _bus, _fast=None, **_kw):
        task = queue.pop(0)
        if step == pending_after:
            agent.pending = {"name": "luu"}
        return f"bước {step}", None, task

    monkeypatch.setattr(app, "_dispatch", fake_dispatch)
    monkeypatch.setattr(app, "_say", lambda _s, _b, text, _e: said.append(text))
    routines = SimpleNamespace(get=lambda _n: {"name": "sáng", "steps": ["a", "b", "c"]})
    app._run_routine(agent, routines, "sáng", None, None, None)
    return said


def test_routine_with_a_returned_error_does_not_say_done(monkeypatch):
    said = _run_routine(monkeypatch, [Task("fast", [_r("verified")]),
                                      Task("fast", [_r("failed")]),
                                      Task("fast", [_r("verified")])])
    assert "xong" not in said[-1] and "bước 2" in said[-1]


def test_routine_with_only_legacy_steps_keeps_old_tail(monkeypatch):
    legacy = _r("unknown", "legacy_unclassified", legacy=True)
    said = _run_routine(monkeypatch, [Task("agent", [legacy])] * 3)
    assert said[-1] == "Đã chạy xong routine sáng."


def test_routine_stops_at_a_step_waiting_for_confirmation(monkeypatch):
    said = _run_routine(monkeypatch, [Task("agent"), Task("agent")], pending_after="b")
    assert said == ["bước a", "bước b",
                    "Routine sáng tạm dừng ở đây để chờ bạn trả lời; còn 1 bước sau."]


def _paused_routine(monkeypatch):
    """Routine 3 bước dừng ở bước b; trả (app, agent, paused, said, task chờ)."""
    import app
    said, waiting = [], Task("agent")
    agent = SimpleNamespace(pending=None)
    queue = [Task("fast", [_r("verified")]), waiting, Task("fast", [_r("verified")])]

    def fake_dispatch(_agent, step, _bus, _fast=None, **_kw):
        if step == "b":
            agent.pending = {"name": "luu"}
        return f"bước {step}", None, queue.pop(0)

    monkeypatch.setattr(app, "_dispatch", fake_dispatch)
    monkeypatch.setattr(app, "_say", lambda _s, _b, text, _e: said.append(text))
    routines = SimpleNamespace(get=lambda _n: {"name": "sáng", "steps": ["a", "b", "c"]})
    paused = app._run_routine(agent, routines, "sáng", None, None, None)
    return app, agent, paused, said, waiting


def test_routine_resumes_after_yes_and_counts_the_confirmed_step(monkeypatch):
    app, agent, paused, said, waiting = _paused_routine(monkeypatch)
    agent.pending = None                      # người dùng nói "có", bước b chạy xong
    waiting.add(_r("verified"))
    assert app._resume_routine(agent, paused, waiting, None, None, None) is None
    assert said[-2:] == ["bước c", "Đã chạy xong routine sáng."]


def test_routine_stops_after_no(monkeypatch):
    app, agent, paused, said, waiting = _paused_routine(monkeypatch)
    agent.pending = None
    waiting.add(_r("declined"))
    assert app._resume_routine(agent, paused, waiting, None, None, None) is None
    assert said[-1] == "Routine sáng dừng theo ý bạn. 1 bước sau chưa chạy."


def test_routine_is_dropped_when_user_changes_topic(monkeypatch):
    app, agent, paused, said, waiting = _paused_routine(monkeypatch)
    agent.pending = None
    waiting.cancel("superseded_by_new_request")
    count = len(said)
    assert app._resume_routine(agent, paused, Task("agent"), None, None, None) is None
    assert len(said) == count                 # không chạy bước c, không nói thêm


# --------------------------- lịch E8 --------------------------- #

def _scheduler(tmp_path, delivered, stale, actions_out=None):
    from scheduler.reminders import ReminderEngine
    from scheduler.service import SchedulerService
    from scheduler.store import SchedulerStore
    store = SchedulerStore(tmp_path / "r.db")
    engine = ReminderEngine(
        store,
        on_fire=lambda _rem, _item: delivered,
        on_dnd_missed=lambda _rem, item: stale.append(item.title),
        on_action=lambda item: actions_out.append(item.action_command) if actions_out is not None else None,
    )
    svc = SchedulerService(store, reminder_engine=engine)
    return store, svc, engine


def test_reminder_blocked_by_dnd_is_postponed_without_spending_retries(tmp_path):
    from datetime import datetime, timedelta, timezone
    stale = []
    store, svc, engine = _scheduler(tmp_path, False, stale)
    now = datetime(2030, 1, 1, 8, 0, tzinfo=timezone.utc)
    svc.create_item(
        kind="TASK", title="uống thuốc", context_tag="personal",
        status="SCHEDULED", start_utc=now, reminder_offsets=[0], now_utc=now - timedelta(minutes=5),
    )
    res = engine.process_due(now)
    assert res["fired"] == [] and stale == []
    with store.read() as conn:
        rem = conn.execute("SELECT * FROM reminders").fetchone()
    assert rem["status"] == "PENDING"
    assert rem["next_attempt_utc"] is not None


def test_reminder_blocked_past_sixty_minutes_is_dropped_quietly(tmp_path):
    from datetime import datetime, timedelta, timezone
    stale = []
    store, svc, engine = _scheduler(tmp_path, False, stale)
    due = datetime(2030, 1, 1, 8, 0, tzinfo=timezone.utc)
    item = svc.create_item(
        kind="TASK", title="uống thuốc", context_tag="personal",
        status="SCHEDULED", start_utc=due, reminder_offsets=[0], now_utc=due - timedelta(minutes=5),
    )
    with store.read() as conn:
        rem_id = int(conn.execute("SELECT id FROM reminders WHERE item_id = ?", (item.id,)).fetchone()["id"])
    assert engine.defer_due_to_dnd(rem_id, now_utc=due + timedelta(minutes=61)) == "missed_dnd"
    with store.read() as conn:
        row = conn.execute("SELECT status, missed_reason FROM reminders WHERE id = ?", (rem_id,)).fetchone()
    assert row["status"] == "MISSED" and row["missed_reason"] == "dnd"


def test_blocked_do_command_is_not_postponed(tmp_path):
    """Lệnh ACTION đã claim (DONE) thì không retry dù callback báo chưa nói."""
    from datetime import datetime, timedelta, timezone
    actions = []
    store, svc, engine = _scheduler(tmp_path, False, [], actions_out=actions)
    now = datetime(2030, 1, 1, 8, 0, tzinfo=timezone.utc)
    svc.schedule_action("tắt đèn", now, now_utc=now - timedelta(minutes=5))
    res = engine.process_due(now)
    assert len(res["actions"]) == 1
    assert actions == ["tắt đèn"]
    assert svc.list_actions(include_done=False) == []
    assert engine.process_due(now + timedelta(minutes=1))["actions"] == []


def test_old_entries_without_due_at_use_fire_at(tmp_path):
    import json
    from scheduler.store import SchedulerStore
    path = tmp_path / "r.json"
    path.write_text(json.dumps([{"id": "a1", "message": "x", "kind": "remind",
                                 "fire_at": "2030-01-01T08:00:00"}]), encoding="utf-8")
    store = SchedulerStore(tmp_path / "r.db")
    imported = store.migrate_legacy_json(reminders_path=str(path))
    assert imported["reminders"] == 1
    with store.read() as conn:
        items = conn.execute("SELECT title, start_utc FROM items").fetchall()
    assert len(items) == 1 and items[0]["title"] == "x" and items[0]["start_utc"] is not None


# --------------------------- SALM E6 --------------------------- #

def test_care_style_write_failure_keeps_old_values(tmp_path, monkeypatch):
    from features.salm import care_style
    store = care_style.CareStyleStore(tmp_path / "style.json")
    before = store.snapshot()

    def broken(*_a, **_k):
        raise OSError("đĩa đầy")
    monkeypatch.setattr(care_style, "write_json", broken)
    with pytest.raises(OSError):
        store.update({"length": "concise"})
    assert store.snapshot() == before


# --------------------------- webcam E5, panel E10 --------------------------- #

def test_turn_off_webcam_failure_is_not_reported_as_done():
    from features.camera.commands import turn_off_webcam

    class Camera:
        def pause(self):
            raise RuntimeError("driver")
    result = turn_off_webcam(Camera())
    assert result.status == "failed" and "chưa tắt" in result
    ok = turn_off_webcam(SimpleNamespace(pause=lambda: None))
    assert (ok, ok.status) == ("Đã tắt webcam.", "verified")


def test_panel_callback_goes_through_the_adapter():
    import app

    def boom():
        raise RuntimeError("x")
    agent = SimpleNamespace(registry=_registry(boom))
    assert app._run_from_panel(agent, "khong_co", {}) is None
    task = app._run_from_panel(agent, "luu", {})
    assert task.entry_point == "panel" and task.status == "failed"


# --------------------------- âm lượng / độ sáng --------------------------- #

class _Endpoint:
    def __init__(self, sticks_at=None):
        self.value, self.sticks_at = 0.5, sticks_at

    def GetMasterVolumeLevelScalar(self):
        return self.value

    def SetMasterVolumeLevelScalar(self, value, _ctx):
        self.value = self.sticks_at if self.sticks_at is not None else value


def _fake_pycaw(monkeypatch, endpoint):
    import sys
    from types import ModuleType
    from actions.system import system_control
    module = ModuleType("pycaw.pycaw")
    module.AudioUtilities = SimpleNamespace(
        GetSpeakers=lambda: SimpleNamespace(EndpointVolume=endpoint))
    monkeypatch.setitem(sys.modules, "pycaw", ModuleType("pycaw"))
    monkeypatch.setitem(sys.modules, "pycaw.pycaw", module)
    monkeypatch.setattr(system_control.os, "name", "nt")
    monkeypatch.setattr(system_control, "_co_initialize", lambda: None)
    return system_control


def test_volume_is_verified_only_when_read_back_matches(monkeypatch):
    system_control = _fake_pycaw(monkeypatch, _Endpoint())
    ok = system_control.control_volume(level=30)
    assert (ok, ok.status) == ("Đã đặt âm lượng 30%.", "verified")
    relative = system_control.control_volume(change=-10)
    assert (relative, relative.status) == ("Đã chỉnh âm lượng về 20%.", "verified")


def test_volume_read_back_mismatch_is_unknown(monkeypatch):
    system_control = _fake_pycaw(monkeypatch, _Endpoint(sticks_at=0.5))
    result = system_control.control_volume(level=30)
    assert (result.status, result.reason) == ("unknown", "unexpected_response")
    assert "đọc lại thấy 50%" in result
