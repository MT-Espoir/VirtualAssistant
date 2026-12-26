"""Unit tests for OpenRouter LLM client and config/factory integration."""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from llm.client import Message, ToolCall, ToolResult, build_default_llm_client  # noqa: E402
from llm.openrouter import OpenRouterClient, build_openrouter_client            # noqa: E402
from utils.config import Config                                                  # noqa: E402


class _FakeResp:
    def __init__(self, status_code=200, data=None, raise_json=False):
        self.status_code = status_code
        self._data = data
        self._raise_json = raise_json

    def json(self):
        if self._raise_json:
            raise ValueError("invalid json")
        return self._data


def test_text_only_response_omits_empty_tools():
    captured = {}

    def fake_post(url, payload, headers):
        captured["url"] = url
        captured["payload"] = payload
        captured["headers"] = headers
        return _FakeResp(
            200,
            {"choices": [{"message": {"role": "assistant", "content": "Xin chào!"}}]},
        )

    client = OpenRouterClient(
        api_key="sk-or-test",
        model="google/gemini-3.5-flash-lite",
        http_post=fake_post,
    )
    turn = client.generate(
        system="Bạn là Alice.",
        messages=[Message(role="user", text="Chào bạn")],
        tools=[],
    )

    assert captured["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer sk-or-test"
    assert captured["payload"]["provider"] == {"sort": "price"}
    assert "tools" not in captured["payload"]
    assert captured["payload"]["messages"] == [
        {"role": "system", "content": "Bạn là Alice."},
        {"role": "user", "content": "Chào bạn"},
    ]
    assert turn.text == "Xin chào!"
    assert turn.tool_calls == []


def test_tool_calling_round_trip():
    captured = {}

    def fake_post(url, payload, headers):
        captured["payload"] = payload
        return _FakeResp(
            200,
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_abc",
                                    "type": "function",
                                    "function": {
                                        "name": "open_app",
                                        "arguments": '{"app_name": "Notepad"}',
                                    },
                                }
                            ],
                        }
                    }
                ]
            },
        )

    client = OpenRouterClient(
        api_key="sk-or-test",
        model="google/gemini-3.5-flash-lite",
        http_post=fake_post,
    )
    tools = [
        {
            "name": "open_app",
            "description": "Mở ứng dụng",
            "input_schema": {
                "type": "object",
                "properties": {"app_name": {"type": "string"}},
                "required": ["app_name"],
            },
        }
    ]
    messages = [
        Message(role="user", text="Mở Notepad"),
        Message(
            role="assistant",
            text="",
            tool_calls=[ToolCall(id="call_prev", name="list_windows", arguments={})],
        ),
        Message(
            role="user",
            tool_results=[ToolResult(tool_call_id="call_prev", content="[]", name="list_windows")],
        ),
    ]

    turn = client.generate(system="Sys", messages=messages, tools=tools)

    assert captured["payload"]["tools"][0]["type"] == "function"
    assert captured["payload"]["tools"][0]["function"]["name"] == "open_app"
    assert captured["payload"]["messages"][2]["tool_calls"][0]["function"]["arguments"] == "{}"
    assert captured["payload"]["messages"][3] == {
        "role": "tool",
        "tool_call_id": "call_prev",
        "content": "[]",
    }
    assert turn.text == ""
    assert len(turn.tool_calls) == 1
    assert turn.tool_calls[0].id == "call_abc"
    assert turn.tool_calls[0].name == "open_app"
    assert turn.tool_calls[0].arguments == {"app_name": "Notepad"}


def test_malformed_tool_arguments_fallback_to_empty_dict():
    def fake_post(url, payload, headers):
        return _FakeResp(
            200,
            {
                "choices": [
                    {
                        "message": {
                            "content": "Đang mở",
                            "tool_calls": [
                                {
                                    "type": "function",
                                    "function": {"name": "set_volume", "arguments": "{bad-json"},
                                }
                            ],
                        }
                    }
                ]
            },
        )

    client = OpenRouterClient(api_key="sk-or-test", http_post=fake_post)
    turn = client.generate(system="", messages=[Message(role="user", text="test")], tools=[])
    assert turn.text == "Đang mở"
    assert turn.tool_calls[0].id == "call_0"
    assert turn.tool_calls[0].arguments == {}


@pytest.mark.parametrize(
    "resp",
    [
        _FakeResp(503, {"error": {"message": "Upstream unavailable"}}),
        _FakeResp(401, {"error": "Invalid API key"}),
        _FakeResp(200, {"choices": []}),
        _FakeResp(502, None, raise_json=True),
    ],
)
def test_http_and_payload_errors_raise_runtime_error(resp):
    client = OpenRouterClient(api_key="sk-or-test", http_post=lambda u, p, h: resp)
    with pytest.raises(RuntimeError, match="OpenRouter"):
        client.generate(system="", messages=[Message(role="user", text="hi")], tools=[])


def test_build_openrouter_client_uses_demo_model_and_validates_key():
    with pytest.raises(RuntimeError, match="OPENROUTER_API_KEY"):
        build_openrouter_client(SimpleNamespace(OPENROUTER_API_KEY=""))

    client = build_openrouter_client(
        SimpleNamespace(
            OPENROUTER_API_KEY="sk-or-demo",
            OPENROUTER_MODEL="",
            DEMO_MODEL="google/gemini-3.5-flash-lite",
            OPENROUTER_BASE_URL="https://openrouter.ai/api/v1",
            LLM_MAX_TOKENS=1024,
            OPENROUTER_REQUEST_TIMEOUT=12.0,
            OPENROUTER_PROVIDER_SORT="latency",
        )
    )
    assert isinstance(client, OpenRouterClient)
    assert client.model == "google/gemini-3.5-flash-lite"
    assert client.timeout == 12.0
    assert client.provider_sort == "latency"


def test_empty_provider_sort_omits_provider_object():
    captured = {}

    def fake_post(url, payload, headers):
        captured["payload"] = payload
        return _FakeResp(
            200,
            {"choices": [{"message": {"role": "assistant", "content": "OK"}}]},
        )

    client = OpenRouterClient(api_key="sk-or-test", provider_sort="", http_post=fake_post)
    client.generate(system="", messages=[Message(role="user", text="hi")], tools=[])
    assert "provider" not in captured["payload"]


def test_config_and_factory_support_openrouter(monkeypatch):
    from utils.config import config

    monkeypatch.setattr(config, "LLM_PROVIDER", "openrouter")
    monkeypatch.setattr(config, "OPENROUTER_API_KEY", "sk-or-factory")
    monkeypatch.setattr(config, "OPENROUTER_MODEL", "google/gemini-3.5-flash-lite")

    client = build_default_llm_client()
    assert isinstance(client, OpenRouterClient)
    assert client.model == "google/gemini-3.5-flash-lite"

    c = Config()
    c.LLM_PROVIDER = "openrouter"
    c.ROUTER_MODE = "auto"
    c.TOOL_SURFACE = "auto"
    assert c.use_router() is False
    assert c.surface_mode() == "all"
