"""Kiểm thử gộp bước LLM liên tiếp khi chạy routine (ROUTINE_BATCH_LLM)."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent.agent import Agent
from agent.results import ActionResult, Task
from agent.surface import AllTools
from agent.tools import Tool, ToolRegistry
from llm.client import AssistantTurn, ToolCall
from utils.config import config


class _ScriptLLM:
    def __init__(self, turns):
        self._turns = list(turns)
        self.calls = []

    def generate(self, system="", messages=None, tools=None):
        self.calls.append({"system": system, "messages": list(messages or []), "tools": list(tools or [])})
        return self._turns.pop(0)


class _Sink:
    def __init__(self):
        self.tasks = []

    def record(self, task, **_kw):
        self.tasks.append(task)


def _make_morning_agent(turns):
    ran = []
    reg = ToolRegistry()
    for name in ("get_weather", "list_schedule", "list_tasks", "gws_gmail_unread"):
        def _handler(n=name):
            ran.append(n)
            return ActionResult(f"ok:{n}", name=n, status="verified", reason="ok", layer="local")
        reg.register(Tool(
            name=name,
            description=f"tool {name}",
            input_schema={"type": "object", "properties": {}},
            handler=_handler,
        ))
    def _remove_task(keyword=""):
        ran.append(f"remove_task:{keyword}")
        return ActionResult(
            f"đã xoá {keyword}", name="remove_task", status="verified", reason="ok", layer="local")

    reg.register(Tool(
        name="remove_task",
        description="xoá việc",
        input_schema={"type": "object", "properties": {"keyword": {"type": "string"}}},
        handler=_remove_task,
        destructive=True,
        confirm_message=lambda keyword="": f"xoá việc '{keyword}'",
    ))

    def _volume_up():
        ran.append("volume_up")
        return ActionResult("Đã tăng âm lượng.", name="volume_up",
                            status="verified", reason="ok", layer="local")

    reg.register(Tool(
        name="volume_up",
        description="tăng âm lượng",
        input_schema={"type": "object", "properties": {}},
        handler=_volume_up,
    ))
    llm = _ScriptLLM(turns)
    sink = _Sink()
    agent = Agent(llm, reg, surface=AllTools("system"), task_sink=sink)
    return agent, llm, ran, sink


def test_four_step_morning_routine_batches_into_two_llm_calls(monkeypatch):
    import app
    monkeypatch.setattr(config, "ROUTINE_BATCH_LLM", True)
    monkeypatch.setattr(config, "FAST_COMMANDS", True)
    said = []
    monkeypatch.setattr(app, "_say", lambda _s, _b, text, _e: said.append(text))

    turns = [
        AssistantTurn(tool_calls=[
            ToolCall(id="1", name="get_weather", arguments={}),
            ToolCall(id="2", name="list_schedule", arguments={}),
            ToolCall(id="3", name="list_tasks", arguments={}),
            ToolCall(id="4", name="gws_gmail_unread", arguments={}),
        ]),
        AssistantTurn(text="Trời mát, lịch trống, chưa có việc mới và chưa có mail chưa đọc."),
    ]
    agent, llm, ran, sink = _make_morning_agent(turns)
    routines = SimpleNamespace(get=lambda _n: {
        "name": "buổi sáng",
        "steps": [
            "xem thời tiết hôm nay",
            "hôm nay tôi có lịch gì",
            "liệt kê việc cần làm",
            "hôm nay có email nào chưa đọc",
        ],
    })

    paused = app._run_routine(agent, routines, "buổi sáng", MagicMock(), None, None)

    assert paused is None
    assert len(llm.calls) == 2
    assert ran == ["get_weather", "list_schedule", "list_tasks", "gws_gmail_unread"]
    assert "4 bước" not in " ".join(said)
    assert "buổi sáng" in llm.calls[0]["messages"][-1].text
    assert "1. xem thời tiết hôm nay" in llm.calls[0]["messages"][-1].text
    assert "4. hôm nay có email nào chưa đọc" in llm.calls[0]["messages"][-1].text
    assert said[-1] == "Đã chạy xong routine buổi sáng."
    assert sink.tasks[-1].entry_point == "routine"
    assert sink.tasks[-1].status == "verified"


def test_mixed_routine_fast_batch_barrier_pause_and_resume(monkeypatch):
    import app
    monkeypatch.setattr(config, "ROUTINE_BATCH_LLM", True)
    monkeypatch.setattr(config, "FAST_COMMANDS", True)
    said = []
    monkeypatch.setattr(app, "_say", lambda _s, _b, text, _e: said.append(text))

    turns = [
        # Batch bước 2-3: 1 lần gọi tool song song + 1 lần tóm tắt
        AssistantTurn(tool_calls=[
            ToolCall(id="1", name="get_weather", arguments={}),
            ToolCall(id="2", name="list_tasks", arguments={}),
        ]),
        AssistantTurn(text="Thời tiết đẹp và có 1 việc."),
        # Bước 4 (barrier): gọi remove_task -> pending xác nhận
        AssistantTurn(tool_calls=[
            ToolCall(id="3", name="remove_task", arguments={"keyword": "sữa"}),
        ]),
    ]
    agent, llm, ran, sink = _make_morning_agent(turns)

    def fast_match(text):
        if text == "tăng âm lượng":
            return ("volume_up", {})
        if text == "tăng âm lượng cuối":
            return ("volume_up", {})
        return None

    routines = SimpleNamespace(get=lambda _n: {
        "name": "hỗn hợp",
        "steps": [
            "tăng âm lượng",
            "xem thời tiết hôm nay",
            "liệt kê việc cần làm",
            "xoá việc mua sữa",
            "tăng âm lượng cuối",
        ],
    })

    paused = app._run_routine(agent, routines, "hỗn hợp", MagicMock(), None, None,
                              fast_match=fast_match)

    assert paused is not None
    assert agent.pending is not None
    assert paused["todo"] == ["tăng âm lượng cuối"]
    assert paused["next_step"] == 5
    # Bước 1 fast-path (0 LLM), bước 2-3 batch (2 LLM), bước 4 barrier (1 LLM tới pending)
    assert len(llm.calls) == 3
    assert ran == ["volume_up", "get_weather", "list_tasks"]

    # Người dùng xác nhận "có" -> bước 4 xong, _resume_routine chạy tiếp bước 5 cục bộ
    reply = agent.run("có")
    assert agent.pending is None
    assert app._resume_routine(agent, paused, reply.task, MagicMock(), None, None,
                                fast_match=fast_match) is None
    assert len(llm.calls) == 3
    assert ran == ["volume_up", "get_weather", "list_tasks", "remove_task:sữa", "volume_up"]
    assert said[-1] == "Đã chạy xong routine hỗn hợp."
    assert sink.tasks[-1].entry_point == "routine"
    assert sink.tasks[-1].status == "verified"


def test_router_surface_does_not_batch(monkeypatch):
    import app
    monkeypatch.setattr(config, "ROUTINE_BATCH_LLM", True)
    monkeypatch.setattr(config, "FAST_COMMANDS", True)

    dispatched = []
    monkeypatch.setattr(
        app, "_dispatch",
        lambda _a, step, *_args, **_kw: (
            dispatched.append(step) or (f"ok {step}", "neutral", Task("agent", [
                ActionResult("ok", name="t", status="verified", reason="ok", layer="local")
            ]))
        ),
    )
    monkeypatch.setattr(app, "_say", lambda *_a, **_k: None)

    router_like_surface = SimpleNamespace(classify=lambda _t: "weather")
    agent = SimpleNamespace(pending=None, run=lambda *_a, **_k: None,
                            surface=router_like_surface, task_sink=None)
    routines = SimpleNamespace(get=lambda _n: {"name": "sáng", "steps": ["a", "b", "c"]})

    app._run_routine(agent, routines, "sáng", MagicMock(), None, None)
    assert dispatched == ["a", "b", "c"]


def test_routine_batch_flag_false_disables_batching(monkeypatch):
    import app
    monkeypatch.setattr(config, "ROUTINE_BATCH_LLM", False)
    monkeypatch.setattr(config, "FAST_COMMANDS", True)

    dispatched = []
    monkeypatch.setattr(
        app, "_dispatch",
        lambda _a, step, *_args, **_kw: (
            dispatched.append(step) or (f"ok {step}", "neutral", Task("agent", [
                ActionResult("ok", name="t", status="verified", reason="ok", layer="local")
            ]))
        ),
    )
    monkeypatch.setattr(app, "_say", lambda *_a, **_k: None)

    agent = SimpleNamespace(pending=None, run=lambda *_a, **_k: None,
                            surface=AllTools("sys"), task_sink=None)
    routines = SimpleNamespace(get=lambda _n: {"name": "sáng", "steps": ["a", "b", "c"]})

    app._run_routine(agent, routines, "sáng", MagicMock(), None, None)
    assert dispatched == ["a", "b", "c"]


def test_batched_step_failure_reports_range_in_tail(monkeypatch):
    import app
    monkeypatch.setattr(config, "ROUTINE_BATCH_LLM", True)
    monkeypatch.setattr(config, "FAST_COMMANDS", True)
    said = []
    monkeypatch.setattr(app, "_say", lambda _s, _b, text, _e: said.append(text))

    agent = SimpleNamespace(pending=None, run=lambda *_a, **_k: None,
                            surface=AllTools("sys"), registry=ToolRegistry(), task_sink=None)
    monkeypatch.setattr(
        app, "_run_agent",
        lambda *_a, **_k: (
            "một bước lỗi", "sad",
            Task("agent", [
                ActionResult("ok", name="get_weather", status="verified", reason="ok", layer="local"),
                ActionResult("lỗi", name="list_tasks", status="failed", reason="remote_error", layer="local"),
            ]),
        ),
    )
    routines = SimpleNamespace(get=lambda _n: {
        "name": "buổi sáng",
        "steps": ["xem thời tiết", "liệt kê việc cần làm", "xem lịch hôm nay"],
    })

    app._run_routine(agent, routines, "buổi sáng", MagicMock(), None, None)
    assert "xong" not in said[-1]
    assert "bước 1-3" in said[-1]


@pytest.mark.parametrize("step, expected", [
    ("đóng Chrome", True),
    ("xoá việc mua sữa", True),
    ("xóa routine cũ", True),
    ("gửi mail cho sếp", True),
    ("hủy lời nhắc uống nước", True),
    ("tắt máy ngay", True),
    ("xem hợp đồng hôm nay", False),
    ("xem thời tiết hôm nay", False),
    ("hôm nay có email nào chưa đọc", False),
    ("liệt kê việc cần làm", False),
])
def test_barrier_routine_step_detection(step, expected):
    import app
    assert app._is_barrier_routine_step(step) is expected
