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

    def fake_dispatch(_agent, step, _bus, _fast=None):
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
    assert "xong" not in said[-1] and "1 bước" in said[-1]


def test_routine_with_only_legacy_steps_keeps_old_tail(monkeypatch):
    legacy = _r("unknown", "legacy_unclassified", legacy=True)
    said = _run_routine(monkeypatch, [Task("agent", [legacy])] * 3)
    assert said[-1] == "Đã chạy xong routine sáng."


def test_routine_stops_at_a_step_waiting_for_confirmation(monkeypatch):
    said = _run_routine(monkeypatch, [Task("agent"), Task("agent")], pending_after="b")
    assert said == ["bước a", "bước b",
                    "Routine sáng tạm dừng ở đây để chờ bạn trả lời; 1 bước sau chưa chạy."]
