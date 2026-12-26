"""Tests for multi-source calendar aggregation and §10.3 time grounding."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path

from agent.agent import Agent
from agent.tools import Tool, ToolRegistry
from llm.client import AssistantTurn, ToolCall
from scheduler.alice_bridge import (
    run_smart_schedule,
    turn_decision_scope,
    verify_turn_response_times,
)
from scheduler.calendar_sources import fetch_google_calendar_safe
from scheduler.service import SchedulerService
from scheduler.store import SchedulerStore
from services.mcp_bridge import MCPError


class _FakeMCP:
    def __init__(self, responses=None, error=None, delay_s=0.0, connected=True):
        self.responses = responses or {}
        self.error = error
        self.delay_s = delay_s
        self.connected = connected
        self.calls = []

    def list_tools(self):
        return [
            {"name": "gws_calendar_today", "description": "", "input_schema": {"type": "object", "properties": {}}},
            {"name": "gws_calendar_upcoming", "description": "", "input_schema": {"type": "object", "properties": {}}},
        ]

    def call_tool(self, name, arguments=None):
        self.calls.append((name, arguments or {}))
        if self.delay_s:
            time.sleep(self.delay_s)
        if self.error is not None:
            raise self.error
        return self.responses.get(name, "")


def _make_core(tmp_path: Path) -> SchedulerService:
    store = SchedulerStore(tmp_path / "sched.db")
    return SchedulerService(store=store)


def test_list_schedule_merges_google_calendar_and_grounds_times(tmp_path: Path):
    core = _make_core(tmp_path)
    today_iso = datetime.now().date().isoformat()
    mcp = _FakeMCP(
        responses={
            "gws_calendar_today": f"Sự kiện hôm nay:\n- {today_iso}T09:30:00+07:00: Họp nhóm sản phẩm",
            "gws_calendar_upcoming": f"Sự kiện 7 ngày tới:\n- {today_iso}T09:30:00+07:00: Họp nhóm sản phẩm",
        }
    )

    with turn_decision_scope() as decisions:
        out = run_smart_schedule(core, {"intent": "list_schedule", "date": {"type": "day_offset", "n": 0}}, mcp=mcp)

    assert "Họp nhóm sản phẩm" in out
    assert "09:30" in out
    assert verify_turn_response_times("Hôm nay bạn có Họp nhóm sản phẩm lúc 09:30.", decisions) is True
    assert verify_turn_response_times("Hôm nay bạn có lịch bịa lúc 22:15.", decisions) is False


def test_list_schedule_degrades_gracefully_when_google_calendar_fails(tmp_path: Path):
    core = _make_core(tmp_path)
    mcp = _FakeMCP(error=MCPError("OAuth hết hạn"))

    with turn_decision_scope() as decisions:
        out = run_smart_schedule(core, {"intent": "list_schedule", "date": {"type": "day_offset", "n": 0}}, mcp=mcp)

    assert "Google Calendar hiện không khả dụng" in out
    assert "OAuth hết hạn" in out
    assert len(decisions) == 1


def test_fetch_google_calendar_safe_respects_timeout():
    mcp = _FakeMCP(delay_s=0.6, responses={"gws_calendar_today": "ok"})
    res = fetch_google_calendar_safe(mcp, timeout_s=0.1, include_upcoming=False)
    assert res.status == "error"
    assert res.error and "quá thời gian chờ" in res.error.lower()


def test_agent_preserves_google_calendar_times_alongside_smart_schedule(tmp_path: Path):
    core = _make_core(tmp_path)
    today_iso = datetime.now().date().isoformat()

    reg = ToolRegistry()
    reg.register(
        Tool(
            name="smart_schedule",
            description="Lịch nội bộ",
            input_schema={"type": "object", "properties": {"intent": {"type": "string"}}},
            handler=lambda **kw: run_smart_schedule(core, kw, mcp=None),
            group="schedule",
        )
    )
    reg.register(
        Tool(
            name="gws_calendar_today",
            description="Google Calendar hôm nay",
            input_schema={"type": "object", "properties": {}},
            handler=lambda: f"Sự kiện hôm nay:\n- {today_iso}T09:30:00+07:00: Họp với khách hàng",
            group="pim",
        )
    )

    class _ScriptedLLM:
        def __init__(self):
            self.step = 0

        def generate(self, *, system, messages, tools):
            self.step += 1
            if self.step == 1:
                return AssistantTurn(
                    tool_calls=[
                        ToolCall(id="c1", name="smart_schedule", arguments={"intent": "list_schedule"}),
                        ToolCall(id="c2", name="gws_calendar_today", arguments={}),
                    ]
                )
            return AssistantTurn(
                text="Hôm nay bạn có Họp với khách hàng trên Google Calendar lúc 09:30.\n#emotion: happy"
            )

    agent = Agent(_ScriptedLLM(), reg)
    reply = agent.run("hôm nay tôi có lịch gì")
    assert "09:30" in reply.text
    assert "Họp với khách hàng" in reply.text
