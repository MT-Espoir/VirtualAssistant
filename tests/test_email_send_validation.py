"""Regressions for email alias normalization, required-arg retry before confirm, and MCP errors."""

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from agent.agent import Agent
from conftest import registry_with
from llm.client import AssistantTurn, ToolCall
from services.mcp_bridge import _extract_text


_GMAIL_SEND_SPEC = {
    "name": "gws_gmail_send",
    "description": "Gửi email",
    "input_schema": {
        "type": "object",
        "properties": {
            "to": {"type": "string"},
            "subject": {"type": "string"},
            "body": {"type": "string"},
            "user_email": {"type": "string"},
        },
        "required": ["to", "subject", "body"],
    },
}

_GMAIL_DRAFT_SPEC = {
    "name": "gws_gmail_draft",
    "description": "Lưu nháp email",
    "input_schema": {
        "type": "object",
        "properties": {
            "to": {"type": "string"},
            "subject": {"type": "string"},
            "body": {"type": "string"},
            "user_email": {"type": "string"},
        },
        "required": ["to", "subject", "body"],
    },
}


class _FakeMCP:
    def __init__(self, tools):
        self._tools = list(tools)
        self.calls = []

    def list_tools(self):
        return list(self._tools)

    def call_tool(self, name, arguments):
        self.calls.append((name, dict(arguments or {})))
        return f"Đã gửi email tới {arguments.get('to')}."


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


def test_email_alias_content_is_normalized_to_body_for_preview_and_mcp_call():
    mcp = _FakeMCP([_GMAIL_SEND_SPEC])
    reg = registry_with(mcp=mcp)
    previews = []
    llm = _ScriptedLLM([
        AssistantTurn(tool_calls=[ToolCall(
            "t1",
            "gws_gmail_send",
            {
                "to": "lanhsuong230@gmail.com",
                "subject": "Nhắc giờ họp ngày mai",
                "content": "Chào bạn, ngày mai mình họp lúc 9h nhé.",
            },
        )]),
    ])
    ag = Agent(llm, reg, on_pending=previews.append)

    reply = ag.run("gửi mail cho lanhsuong230@gmail.com nhắc giờ họp ngày mai")
    assert ag.pending is not None
    assert ag.pending["arguments"] == {
        "to": "lanhsuong230@gmail.com",
        "subject": "Nhắc giờ họp ngày mai",
        "body": "Chào bạn, ngày mai mình họp lúc 9h nhé.",
    }
    assert previews[-1] == ag.pending["arguments"]
    assert "gửi email tới lanhsuong230@gmail.com" in reply.text
    assert mcp.calls == []

    done = ag.run("có")
    assert "Đã gửi email" in done.text
    assert mcp.calls == [(
        "gws_gmail_send",
        {
            "to": "lanhsuong230@gmail.com",
            "subject": "Nhắc giờ họp ngày mai",
            "body": "Chào bạn, ngày mai mình họp lúc 9h nhé.",
        },
    )]


def test_missing_body_triggers_llm_retry_before_confirmation_and_sends_after_yes():
    mcp = _FakeMCP([_GMAIL_SEND_SPEC])
    reg = registry_with(mcp=mcp)
    previews = []
    llm = _ScriptedLLM([
        AssistantTurn(tool_calls=[ToolCall(
            "t1",
            "gws_gmail_send",
            {
                "to": "lanhsuong230@gmail.com",
                "subject": "Nhắc giờ họp ngày mai",
            },
        )]),
        AssistantTurn(tool_calls=[ToolCall(
            "t2",
            "gws_gmail_send",
            {
                "to": "lanhsuong230@gmail.com",
                "subject": "Nhắc giờ họp ngày mai",
                "body": "Chào bạn,\n\nNhắc bạn lịch họp vào ngày mai nhé.\n\nTrân trọng.",
            },
        )]),
    ])
    ag = Agent(llm, reg, on_pending=previews.append)

    reply = ag.run("gửi mail cho lanhsuong230@gmail.com nhắc giờ họp ngày mai")
    # Iteration 1 returned missing-body error to LLM instead of asking broken confirmation
    assert len(llm.seen_messages) == 2
    retry_msg = llm.seen_messages[1][-1]
    assert retry_msg.tool_results[0].is_error is True
    assert "body" in retry_msg.tool_results[0].content

    # Iteration 2 properly paused at confirmation with preview panel
    assert ag.pending is not None
    assert ag.pending["preview"]["body"].startswith("Chào bạn")
    assert previews[-1] == ag.pending["preview"]
    assert "lanhsuong230@gmail.com" in reply.text
    assert mcp.calls == []

    done = ag.run("có")
    assert "Đã gửi email" in done.text
    assert len(mcp.calls) == 1
    assert mcp.calls[0][1]["body"].startswith("Chào bạn")


def test_gws_gmail_draft_allows_empty_recipient_while_still_requiring_body():
    mcp = _FakeMCP([_GMAIL_DRAFT_SPEC])
    reg = registry_with(mcp=mcp)
    previews = []
    llm = _ScriptedLLM([
        AssistantTurn(tool_calls=[ToolCall(
            "t1",
            "gws_gmail_draft",
            {"to": "", "subject": "Xin nghỉ phép", "body": "Kính gửi anh..."},
        )]),
    ])
    ag = Agent(llm, reg, on_pending=previews.append)
    ag.run("soạn mail xin nghỉ phép")
    assert ag.pending is not None
    assert ag.pending["name"] == "gws_gmail_draft"
    assert previews[-1] == {"to": "", "subject": "Xin nghỉ phép", "body": "Kính gửi anh..."}


def test_extract_text_cleans_pydantic_validation_error_for_tts():
    raw_err = (
        "1 validation error for call[gws_gmail_send]\n"
        "body\n"
        "  Missing required argument [type=missing_argument, "
        "input_value={'to': 'lanhsuong230@gmail.com', 'subject': 'Nhắc giờ họp ngày mai'}, "
        "input_type=dict]\n"
        "    For further information visit https://errors.pydantic.dev/2.13/v/missing_argument"
    )
    res = SimpleNamespace(content=[SimpleNamespace(text=raw_err)], isError=True)
    cleaned = _extract_text(res)
    assert cleaned == "(MCP báo lỗi) Thiếu hoặc sai tham số bắt buộc: body."
    assert "pydantic.dev" not in cleaned
    assert "input_value" not in cleaned


def test_mcp_server_gws_gmail_send_guards_empty_body(monkeypatch):
    mcp_dir = str(Path(__file__).resolve().parents[1] / "mcp_servers")
    if mcp_dir not in sys.path:
        sys.path.insert(0, mcp_dir)
    import google_personal

    called = []
    monkeypatch.setattr(google_personal, "_gmail", lambda *_a: called.append(True))
    out = google_personal.gws_gmail_send(to="a@b.com", subject="Test", body="   ")
    assert "body" in out.lower()
    assert called == []
