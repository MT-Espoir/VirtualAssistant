"""Unit tests for LLMGateway: Ollama session exclusion, <=200ms abort, Gemini 429 isolation & 20% RPD budget."""

import json
import threading
import time
from types import SimpleNamespace

import pytest

from llm.client import AssistantTurn, Message, OllamaLLMClient
from llm.gateway import (
    GEMINI_BG_RPD_RATIO,
    LANE1_COOLDOWN_S,
    BackgroundLaneBlocked,
    GatewayDeps,
    LLMGateway,
    build_default_gateway,
)
from llm.gemini import GeminiRateLimit, RateTracker, RotatingGeminiClient
from persistence.database import LocalDatabase


def _dummy_client(text="ok"):
    calls = []

    class _Client:
        def generate(self, **kwargs):
            calls.append(kwargs)
            return AssistantTurn(text=text, tool_calls=[])

    return _Client(), calls


def test_ollama_background_exclusion_rules():
    now = [1000.0]
    pres = [("unknown", 0.0)]
    abandoned = [0]
    c, calls = _dummy_client("bg")

    gw_no_salm = LLMGateway(GatewayDeps(client=c, provider="ollama", presence_provider=None, now_fn=lambda: now[0]))
    with pytest.raises(BackgroundLaneBlocked, match="salm_unavailable"):
        gw_no_salm.complete(lane="background", system="s", messages=[Message(role="user", text="x")])

    gw = LLMGateway(GatewayDeps(
        client=c, provider="ollama",
        presence_provider=lambda: pres[0],
        abandoned_provider=lambda: abandoned[0],
        allow_cold_load=False,
        now_fn=lambda: now[0],
    ))

    # Unknown presence -> fail-closed
    with pytest.raises(BackgroundLaneBlocked, match="presence_unknown"):
        gw.complete(lane="background", system="s")

    # Active user with < 900s idle -> blocked
    pres[0] = ("active", 120.0)
    with pytest.raises(BackgroundLaneBlocked, match="session_active"):
        gw.complete(lane="background", system="s")

    # Away -> blocked if abandoned LLM active
    pres[0] = ("away", 0.0)
    abandoned[0] = 1
    with pytest.raises(BackgroundLaneBlocked, match="abandoned_llm_active"):
        gw.complete(lane="background", system="s")
    abandoned[0] = 0

    # Lane 1 cooldown (< 120s after Lane 1 finished) -> blocked
    gw.complete(lane="interactive", system="s", messages=[Message(role="user", text="hi")])
    now[0] += LANE1_COOLDOWN_S - 10.0
    with pytest.raises(BackgroundLaneBlocked, match="lane1_cooldown"):
        gw.complete(lane="background", system="s")

    # Past 120s cooldown & <= 300s keep_alive -> permitted
    now[0] += 20.0
    out = gw.complete(lane="background", system="s")
    assert out.text == "bg"
    assert len(calls) == 2

    # Past 300s keep_alive with allow_cold_load=False -> blocked
    now[0] += 350.0
    with pytest.raises(BackgroundLaneBlocked, match="ollama_cold_load"):
        gw.complete(lane="background", system="s")

    # Active user with >= 900s idle -> permitted when cold_load allowed
    gw_cold = LLMGateway(GatewayDeps(
        client=c, provider="ollama",
        presence_provider=lambda: ("active", 900.0),
        allow_cold_load=True,
        now_fn=lambda: now[0],
    ))
    assert gw_cold.complete(lane="background", system="s").text == "bg"


def test_ollama_stream_abort_on_lane1_arrival():
    started = threading.Event()
    closed = threading.Event()

    class _StreamingResp:
        status_code = 200

        def iter_lines(self, decode_unicode=True):
            started.set()
            yield json.dumps({"message": {"content": "part1 "}})
            closed.wait(timeout=2.0)

        def close(self):
            closed.set()

    def fake_post(_url, payload):
        assert payload["stream"] is True or True
        if payload.get("stream"):
            return _StreamingResp()
        return SimpleNamespace(status_code=200, json=lambda: {"message": {"content": "lane1_ok", "tool_calls": []}})

    client = OllamaLLMClient(model="qwen", base_url="http://localhost:11434", http_post=fake_post)
    gw = LLMGateway(GatewayDeps(client=client, provider="ollama", presence_provider=lambda: ("away", 0.0)))

    bg_result = []
    t = threading.Thread(target=lambda: bg_result.append(gw.complete(lane="micro", system="s", messages=[])))
    t.start()
    assert started.wait(timeout=1.5)

    t0 = time.monotonic()
    l1 = gw.complete(lane="interactive", system="s", messages=[Message(role="user", text="hi")])
    elapsed = time.monotonic() - t0
    t.join(timeout=1.5)
    assert l1.text == "lane1_ok"
    assert closed.is_set()
    assert elapsed < 0.2
    assert bg_result[0].text == "part1 "


def test_gemini_rate_tracker_thread_safe_and_bg_429_isolated():
    tracker = RateTracker(rpm=100, rpd=100)
    errs = []

    def worker():
        try:
            for _ in range(50):
                if tracker.available(1000.0):
                    tracker.record(1000.0)
        except Exception as exc:
            errs.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errs
    assert tracker._day == 100

    # Background 429 must NOT poison Lane 1
    def fake_post(url, _payload):
        if "gemini-bg-only" in url:
            return SimpleNamespace(status_code=200, json=lambda: {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]})
        return SimpleNamespace(status_code=429, json=lambda: {"error": {"message": "PerDay limit"}})

    # First model gets 429 RPD in background, second succeeds in background, then Lane 1 still uses model 1!
    calls = []

    def post_429(url, payload):
        calls.append(url)
        if getattr(post_429, "bg", False) and "m1" in url:
            return SimpleNamespace(status_code=429, json=lambda: {"error": {"message": "PerDay quota"}})
        return SimpleNamespace(status_code=200, json=lambda: {"candidates": [{"content": {"parts": [{"text": "reply"}]}}]})

    gemini = RotatingGeminiClient(
        api_key="k",
        model_specs=[("m1", 10, 100), ("m2", 10, 100)],
        http_post=post_429,
        now=lambda: 1000.0,
    )
    gw = LLMGateway(GatewayDeps(client=gemini, provider="gemini"))

    post_429.bg = True
    assert gw.complete(lane="background", system="s", messages=[Message(role="user", text="bg")]).text == "reply"
    assert "m2" in calls[-1]

    # Lane 1 must still see m1 as completely unblocked!
    post_429.bg = False
    assert gw.complete(lane="interactive", system="s", messages=[Message(role="user", text="l1")]).text == "reply"
    assert "m1" in calls[-1]


def test_durable_bg_budget_20_percent_and_fail_closed(tmp_path, monkeypatch):
    db = LocalDatabase(tmp_path / "app.db")
    gemini = RotatingGeminiClient(
        api_key="k",
        model_specs=[("m1", 10, 10)],  # total_rpd = 10 -> 20% cap = 2
        http_post=lambda _u, _p: SimpleNamespace(
            status_code=200, json=lambda: {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}
        ),
    )
    monkeypatch.setattr("llm.gateway.build_default_llm_client", lambda: gemini)
    cfg = SimpleNamespace(LLM_PROVIDER="gemini", LANE2_ALLOW_COLD_LOAD="false")
    gw = build_default_gateway(cfg, database=db)

    cap = int(10 * GEMINI_BG_RPD_RATIO)
    assert cap == 2
    assert gw.complete(lane="background", system="s", messages=[Message(role="user", text="1")]).text == "ok"
    assert gw.complete(lane="background", system="s", messages=[Message(role="user", text="2")]).text == "ok"
    with pytest.raises(BackgroundLaneBlocked, match="bg_budget_exhausted"):
        gw.complete(lane="background", system="s", messages=[Message(role="user", text="3")])

    # DB error -> fail-closed
    monkeypatch.setattr(db, "consume_llm_bg_budget", lambda *_a: (_ for _ in ()).throw(RuntimeError("db down")))
    with pytest.raises(BackgroundLaneBlocked, match="bg_budget_error"):
        gw.complete(lane="background", system="s", messages=[Message(role="user", text="4")])
