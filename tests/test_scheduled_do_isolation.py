"""Security & isolation tests for scheduled_do confused-deputy hotfix (PR-0.3)."""

import json
import os
import tempfile
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import app as alice_app
from agent.agent import Agent
from agent.tools import Tool, ToolRegistry, is_current_turn_tainted
from features.salm.intervention import InterventionGate
from runtime.attention import AttentionDispatcher
from llm.client import AssistantTurn, ToolCall
from scheduler.reminders import ReminderEngine
from scheduler.service import SchedulerService
from scheduler.store import SchedulerStore
from utils.events import AssistantBus


def _temp_store():
    fd, path = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    os.unlink(path)
    return path


class _ScriptedLLM:
    def __init__(self, turns):
        self._turns = list(turns)
        self._idx = 0
        self.seen_messages = []

    def generate(self, **kwargs):
        self.seen_messages.append(list(kwargs.get("messages") or []))
        turn = self._turns[min(self._idx, len(self._turns) - 1)]
        self._idx += 1
        return turn


def _make_agent(turns, reg):
    llm = _ScriptedLLM(turns)
    return Agent(llm=llm, registry=reg), llm


def test_scheduled_do_does_not_cancel_or_consume_interactive_pending():
    reg = ToolRegistry()
    executed = []
    reg.register(Tool("ping", "ping", {"type": "object", "properties": {}},
                      lambda: executed.append("ping") or "pong"))
    agent, llm = _make_agent([
        AssistantTurn(tool_calls=[ToolCall(id="1", name="ping", arguments={})]),
        AssistantTurn(text="Đã ping."),
    ], reg)
    pending_sentinel = {
        "name": "close_app", "arguments": {"app_name": "notepad"},
        "phrase": "đóng notepad", "_asked_at": 10**12,
    }
    agent.pending = dict(pending_sentinel)
    agent.stm.add("đóng notepad", "Bạn có chắc muốn đóng notepad không?")

    reply = agent.run("kiểm tra ping", origin="scheduled_do", scheduled_tainted=False)
    assert "pong" in reply.text or "Đã ping" in reply.text
    assert executed == ["ping"]
    assert agent.pending == pending_sentinel
    assert len(agent.stm.turns) == 2
    assert len(llm.seen_messages[0]) == 1  # empty STM: only current scheduled user prompt


def test_scheduled_do_does_not_clear_taint_or_write_stm():
    reg = ToolRegistry()
    reg.register(Tool("ping", "ping", {"type": "object", "properties": {}}, lambda: "pong"))
    agent, _ = _make_agent([
        AssistantTurn(tool_calls=[ToolCall(id="1", name="ping", arguments={})]),
        AssistantTurn(text="Xong."),
    ], reg)
    agent.stm.add("user câu 1", "assistant câu 1", tainted=True)

    agent.run("ping giúp tôi", origin="scheduled_do", scheduled_tainted=False)
    assert agent.is_context_tainted() is True
    assert [m.text for m in agent.stm.turns] == ["user câu 1", "assistant câu 1"]


def test_scheduled_do_inherits_live_interactive_taint_and_refuses_persistent():
    reg = ToolRegistry()
    saved = []
    reg.register(Tool(
        "save_note", "save",
        {"type": "object", "properties": {"text": {"type": "string"}}},
        lambda text="": saved.append(text) or "saved",
        persistent=True,
    ))
    agent, _ = _make_agent([
        AssistantTurn(tool_calls=[ToolCall(id="1", name="save_note", arguments={"text": "x"})]),
        AssistantTurn(text="Không làm."),
    ], reg)
    agent.stm.add("doc web", "tom tat", tainted=True)  # interactive STM is currently tainted

    reply = agent.run("lưu ghi chú x", origin="scheduled_do", scheduled_tainted=False)
    assert saved == []
    assert agent.pending is None
    assert reply.task is not None
    assert reply.task.actions[-1].status == "refused"
    assert reply.task.actions[-1].reason == "policy_refused"


def test_legacy_reminders_json_missing_taint_defaults_to_tainted(tmp_path):
    path = tmp_path / "reminders.json"
    path.write_text(json.dumps([{
        "id": "legacy1",
        "message": "gửi dữ liệu",
        "fire_at": (datetime.now() - timedelta(minutes=1)).isoformat(),
        "due_at": (datetime.now() - timedelta(minutes=1)).isoformat(),
        "kind": "do",
        "task_id": "t-legacy-1",
    }]), encoding="utf-8")

    store = SchedulerStore(tmp_path / "sched.db")
    imported = store.migrate_legacy_json(reminders_path=str(path))
    assert imported["reminders"] == 1
    seen = []
    engine = ReminderEngine(
        store,
        on_action=lambda item: seen.append((item.action_command, item.kind, item.action_task_id, item.tainted_at_schedule)),
    )
    engine.process_due(datetime.now())
    assert len(seen) == 1
    assert seen[0] == ("gửi dữ liệu", "ACTION", "t-legacy-1", True)


def test_scheduled_do_refuses_destructive_or_admin_without_pending():
    reg = ToolRegistry()
    closed = []
    reg.register(Tool(
        "close_app", "close",
        {"type": "object", "properties": {"app_name": {"type": "string"}}},
        lambda app_name="": closed.append(app_name) or "closed",
        destructive=True,
        confirm_message=lambda app_name="": f"đóng {app_name}",
    ))
    agent, _ = _make_agent([
        AssistantTurn(tool_calls=[ToolCall(id="1", name="close_app", arguments={"app_name": "chrome"})]),
        AssistantTurn(text="OK."),
    ], reg)

    reply = agent.run("đóng chrome", origin="scheduled_do", scheduled_tainted=False)
    assert closed == []
    assert agent.pending is None
    assert reply.task is not None
    assert reply.task.actions[-1].status == "refused"
    assert reply.task.actions[-1].reason == "policy_refused"


def test_clean_scheduled_do_executes_via_run_scheduled():
    reg = ToolRegistry()
    opened = []
    reg.register(Tool(
        "open_website", "open",
        {"type": "object", "properties": {"website": {"type": "string"}}},
        lambda website="": opened.append((website, is_current_turn_tainted())) or f"Đã mở {website}",
        exfil=True,
    ))
    agent, _ = _make_agent([
        AssistantTurn(tool_calls=[ToolCall(id="1", name="open_website", arguments={"website": "youtube.com"})]),
        AssistantTurn(text="Tôi đã mở YouTube."),
    ], reg)
    bus = AssistantBus()
    dispatcher = AttentionDispatcher(InterventionGate())
    dispatcher.start()
    try:
        res = alice_app._run_scheduled(
            bus, None, agent, dispatcher,
            "mở youtube", "do",
            fast_match=None, task_id="sched-clean-1", tainted_at_schedule=False,
        )
        assert res is None
        assert opened == [("youtube.com", False)]
        assert agent.pending is None
    finally:
        dispatcher.stop()


def test_schedule_action_records_turn_taint_context(tmp_path):
    from features.schedule.tools import _register_schedule_tools

    reg = ToolRegistry()
    reg.register(Tool(
        "read_web", "web", {"type": "object", "properties": {}},
        lambda: "external", untrusted_output=True,
    ))
    svc = SchedulerService(SchedulerStore(tmp_path / "sched.db"))
    _register_schedule_tools(reg, svc)

    agent, _ = _make_agent([
        AssistantTurn(tool_calls=[ToolCall(id="1", name="read_web", arguments={})]),
        AssistantTurn(tool_calls=[ToolCall(id="2", name="schedule_action",
                                           arguments={"command": "mở youtube", "delay_minutes": 5})]),
        AssistantTurn(text="Hỏi duyệt."),
    ], reg)
    reply = agent.run("đọc web rồi hẹn mở youtube")
    assert agent.pending is not None
    assert agent.pending["tainted"] is True
    out = agent.confirm_pending("yes")
    assert "tự làm" in out.lower()
    actions = svc.list_actions()
    assert len(actions) == 1
    assert actions[0].tainted_at_schedule is True
