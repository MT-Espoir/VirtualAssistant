"""R3.A: cổng rủi ro lệnh giọng, deadline/trần thời gian model, hạn lời hỏi xác nhận.

Ma trận theo nền tảng §7 (hàng voice) và spec `alice_voice_intent_spec.md`.
"""

import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent.agent import Agent
from agent.tools import Tool, ToolRegistry
from llm.client import AssistantTurn, ToolCall
from voice.recovery import VoiceUtterance, voice_unsure, with_text


def _voice(text, confidence, alternatives=()):
    return VoiceUtterance(text, confidence=confidence, alternatives=alternatives,
                          engine="google")


# --------------------------- ngưỡng 0.70 --------------------------- #

@pytest.mark.parametrize("confidence, unsure", [(0.69, True), (0.70, False), (0.71, False),
                                                (None, True)])
def test_threshold_edges(confidence, unsure):
    assert voice_unsure(_voice("x", confidence)) is unsure


def test_keyboard_input_is_never_subject_to_stt_threshold():
    assert voice_unsure("bật nhắc khuya lúc 23:30") is False


def test_wake_word_cut_keeps_stt_metadata():
    cut = with_text(_voice("Alice nhớ giúp tôi", 0.6, ("a", "b")), "nhớ giúp tôi")
    assert isinstance(cut, VoiceUtterance) and cut.confidence == 0.6
    assert cut.alternatives == ("a", "b") and with_text("Alice x", "x") == "x"


# --------------------------- cổng ở registry (Agent) --------------------------- #

def _registry(calls, **flags):
    reg = ToolRegistry()
    reg.register(Tool("luu", "lưu", {"type": "object", "properties": {}},
                      lambda: calls.append(1) or "Đã lưu.", evidence_policy="local_commit",
                      confirm_message=lambda: "lưu điều này", **flags))
    return reg


@pytest.mark.parametrize("text, asks", [
    (_voice("nhớ giúp tôi", 0.69), "unsure"), (_voice("nhớ giúp tôi", None), "unsure"),
    (_voice("nhớ giúp tôi", 0.71), None), ("nhớ giúp tôi", None)])
def test_registry_gate_for_persistent_tool(text, asks):
    gate = _registry([], persistent=True).gate("luu", {}, user_text=text)
    assert (gate or {}).get("voice") == asks


def test_low_confidence_does_not_gate_reversible_tools():
    assert _registry([]).gate("luu", {}, user_text=_voice("x", 0.3)) is None


class _LLM:
    def __init__(self, delay=0.0):
        self.delay = delay

    def generate(self, **_):
        time.sleep(self.delay)
        return AssistantTurn(tool_calls=[ToolCall("c", "luu", {})])


def test_agent_asks_before_persisting_an_unsure_voice_command():
    calls = []
    agent = Agent(_LLM(), _registry(calls, persistent=True))
    reply = agent.run(_voice("nhớ giúp tôi số này", 0.5))
    assert calls == [] and reply.text.startswith("Tôi chưa chắc đã nghe đúng.")
    agent.run("có")
    assert calls == [1]


def test_late_model_result_for_risky_voice_command_is_asked_again(monkeypatch):
    from utils.config import config
    import agent.agent as agent_module
    monkeypatch.setattr(agent_module.config, "VOICE_DEADLINE_SECONDS", 0.05)
    calls = []
    reply = Agent(_LLM(delay=0.1), _registry(calls, persistent=True)).run(
        _voice("nhớ giúp tôi số này", 0.95))
    assert calls == [] and "xử lý hơi lâu" in reply.text
    # Cùng độ trễ nhưng gõ phím: không có deadline giọng, chạy bình thường.
    turns = [AssistantTurn(tool_calls=[ToolCall("c", "luu", {})]), AssistantTurn(text="Xong.")]
    slow = SimpleNamespace(generate=lambda **_: (time.sleep(0.1), turns.pop(0))[1])
    Agent(slow, _registry(calls, persistent=True)).run("nhớ giúp tôi số này")
    assert calls == [1]


def test_late_model_does_not_gate_clean_exfil_search_tool(monkeypatch):
    import agent.agent as agent_module
    monkeypatch.setattr(agent_module.config, "VOICE_DEADLINE_SECONDS", 0.05)
    calls = []
    reg = ToolRegistry()
    reg.register(Tool("research_places", "tìm địa điểm",
                      {"type": "object", "properties": {"need": {"type": "string"}}},
                      lambda need=None: calls.append(need) or "Đã tìm thấy.",
                      exfil=True, speakable=True,
                      confirm_message=lambda need=None, **_: f"tìm trên mạng về '{need}'"))
    turns = [AssistantTurn(tool_calls=[ToolCall("c", "research_places", {"need": "cà phê"})]),
             AssistantTurn(text="Xong.")]
    slow = SimpleNamespace(generate=lambda **_: (time.sleep(0.1), turns.pop(0))[1])
    reply = Agent(slow, reg).run(_voice("tìm quán cà phê nhiều cây", 0.95))
    assert calls == ["cà phê"]
    assert "xử lý hơi lâu" not in reply.text


def test_unsure_voice_still_gates_exfil_with_natural_phrase():
    reg = ToolRegistry()
    reg.register(Tool("research_places", "tìm địa điểm",
                      {"type": "object", "properties": {"need": {"type": "string"}}},
                      lambda need=None: "ok", exfil=True,
                      confirm_message=lambda need=None, **_: f"tìm trên mạng về '{need}'"))
    gate = reg.gate("research_places", {"need": "cà phê nhiều cây"},
                    user_text=_voice("tìm cà phê nhiều cây", 0.5), voice_late=True)
    assert gate["voice"] == "unsure"
    assert gate["phrase"] == "tìm trên mạng về 'cà phê nhiều cây'"


def test_model_over_turn_cap_is_abandoned_and_capped(monkeypatch):
    import agent.agent as agent_module
    monkeypatch.setattr(agent_module.config, "LLM_TURN_CAP_SECONDS", 0.05)
    calls = []
    agent = Agent(_LLM(delay=0.4), _registry(calls))
    first = agent.run("lưu đi")
    assert first.text == agent_module._SLOW_TEXT and calls == []
    agent.run("lưu đi")
    started = time.monotonic()
    third = agent.run("lưu đi")                       # đã có 2 lượt bỏ dở còn chạy
    assert third.text == agent_module._SLOW_TEXT and time.monotonic() - started < 0.04
    time.sleep(0.5)
    assert calls == []                                # kết quả muộn không bao giờ chạy tool


def test_post_tool_timeout_returns_clean_speakable_output(monkeypatch):
    """Tool speakable + untrusted đã xong nhưng LLM vòng 2 quá trần -> đọc thẳng render sạch."""
    import agent.agent as agent_module
    monkeypatch.setattr(agent_module.config, "LLM_TURN_CAP_SECONDS", 0.05)

    class _SlowOnSynthesisLLM:
        def __init__(self):
            self.n = 0

        def generate(self, **kw):
            self.n += 1
            if self.n == 1:
                return AssistantTurn(
                    text="",
                    tool_calls=[ToolCall("c1", "research_places", {"need": "quán cà phê nhiều cây xanh"})],
                )
            time.sleep(0.3)
            return AssistantTurn(text="Trả lời muộn", tool_calls=[])

    expected = "Tôi đọc 7 nguồn và có 1 chỗ: 1. Tiệm Cà Phê LÁ."
    reg = ToolRegistry()
    reg.register(Tool(
        "research_places", "tìm địa điểm",
        {"type": "object", "properties": {"need": {"type": "string"}}},
        lambda need=None: expected,
        speakable=True,
        untrusted_output=True,
        evidence_policy="read",
    ))

    reply = Agent(_SlowOnSynthesisLLM(), reg).run("tìm quán cà phê nhiều cây xanh")
    assert reply.text == expected
    assert "DỮ LIỆU NGOÀI" not in reply.text
    assert "[kết quả:" not in reply.text
    time.sleep(0.35)


def test_post_tool_timeout_after_non_speakable_action_does_not_claim_unexecuted(monkeypatch):
    """Tool không speakable đã chạy thành công rồi LLM vòng 2 timeout -> không nói 'chưa thực hiện'."""
    import agent.agent as agent_module
    monkeypatch.setattr(agent_module.config, "LLM_TURN_CAP_SECONDS", 0.05)

    class _SlowOnSecondTurn:
        def __init__(self):
            self.n = 0

        def generate(self, **kw):
            self.n += 1
            if self.n == 1:
                return AssistantTurn(text="", tool_calls=[ToolCall("c1", "control_ac", {})])
            time.sleep(0.3)
            return AssistantTurn(text="Trả lời muộn", tool_calls=[])

    reg = ToolRegistry()
    reg.register(Tool(
        "control_ac", "điều khiển máy lạnh",
        {"type": "object", "properties": {}},
        lambda: '{"status": "ir_sent", "temp": 25}',
        speakable=False,
        evidence_policy="dispatch_only",
    ))

    reply = Agent(_SlowOnSecondTurn(), reg).run("bật máy lạnh 25 độ")
    assert reply.text == agent_module._SLOW_AFTER_ACTION_TEXT
    assert "chưa thực hiện" not in reply.text
    assert '"status"' not in reply.text
    time.sleep(0.35)


def test_post_tool_timeout_after_failed_tool_reports_error_fallback(monkeypatch):
    """Tool lỗi rồi LLM vòng 2 timeout -> báo fallback lỗi thay vì 'chưa thực hiện thao tác nào'."""
    import agent.agent as agent_module
    from agent.results import ActionResult
    monkeypatch.setattr(agent_module.config, "LLM_TURN_CAP_SECONDS", 0.05)

    class _SlowOnSecondTurn:
        def __init__(self):
            self.n = 0

        def generate(self, **kw):
            self.n += 1
            if self.n == 1:
                return AssistantTurn(text="", tool_calls=[ToolCall("c1", "research_places", {})])
            time.sleep(0.3)
            return AssistantTurn(text="Trả lời muộn", tool_calls=[])

    reg = ToolRegistry()
    reg.register(Tool(
        "research_places", "tìm địa điểm",
        {"type": "object", "properties": {}},
        lambda: ActionResult("Không tìm thấy nguồn nào.", name="research_places",
                             status="failed", reason="remote_error", layer="provider"),
        speakable=True,
        evidence_policy="read",
    ))

    reply = Agent(_SlowOnSecondTurn(), reg).run("tìm quán cà phê")
    assert reply.text == agent_module._SLOW_AFTER_ERROR_TEXT
    time.sleep(0.35)


# --------------------------- hạn lời hỏi xác nhận --------------------------- #

def test_confirmation_expires_after_sixty_seconds():
    import agent.agent as agent_module
    calls = []
    agent = Agent(_LLM(), _registry(calls, destructive=True))
    asked = agent.run("xóa đi")
    agent.pending["_asked_at"] -= agent_module.CONFIRMATION_TTL_S + 1
    reply = agent.run("có")
    assert calls == [] and "quá 60 giây" in reply.text and agent.pending is None
    assert (asked.task.status, asked.task.reason) == ("cancelled", "confirmation_expired")


def test_panel_confirmation_also_expires():
    import agent.agent as agent_module
    calls = []
    agent = Agent(_LLM(), _registry(calls, destructive=True))
    agent.run("xóa đi")
    agent.pending["_asked_at"] -= agent_module.CONFIRMATION_TTL_S + 1
    assert "quá 60 giây" in agent.confirm_pending("yes") and calls == []


# --------------------------- cổng lệnh tất định (SALM, IoT) --------------------------- #

def _gate(text):
    import app
    agent = SimpleNamespace(registry=ToolRegistry())
    return app._voice_command_gate(text, agent, None)


@pytest.mark.parametrize("confidence, kind", [(0.69, "confirm"), (None, "confirm"),
                                              (0.70, None), (0.71, None)])
def test_late_night_command_threshold(confidence, kind):
    gate = _gate(_voice("bật nhắc khuya lúc 23:30", confidence))
    assert (gate[0] if gate else None) == kind


def test_two_interpretations_with_different_effect_ask_to_repeat_even_if_confident():
    gate = _gate(_voice("bật nhắc khuya lúc 23:30", 0.95,
                        ("bật nhắc khuya lúc 23:30", "bật nhắc khuya lúc 22:30")))
    assert gate[0] == "repeat"


def test_same_effect_transcripts_are_one_intent():
    assert _gate(_voice("bật nhắc khuya lúc 23:30", 0.9,
                        ("bật nhắc khuya lúc 23:30", "Bật nhắc khuya lúc 23 giờ 30"))) is None


@pytest.mark.parametrize("text", ["đừng bật nhắc khuya lúc 23:30",
                                  "hôm qua tôi đã bật nhắc khuya lúc 23:30",
                                  "bật nhắc khuya lúc 25:00"])
def test_negation_narrative_and_bad_time_are_not_risky_commands(text):
    # Đi tiếp tới SALM, nơi matcher trả no_change và không đổi gì (R0.2).
    assert _gate(_voice(text, 0.3)) is None


def test_iot_fast_command_uses_tool_persistence_flag():
    import app
    reg = ToolRegistry()
    reg.register(Tool("control_room_ac", "", {}, lambda **_: "ok", persistent=True))
    agent = SimpleNamespace(registry=reg)
    from utils.config import config
    match = lambda _t: ("control_room_ac", {"action": "off"})
    gate = app._voice_command_gate(_voice("tắt máy lạnh", 0.5), agent, match)
    assert gate[0] == "confirm" and app._voice_command_gate("tắt máy lạnh", agent, match) is None


def test_loop_confirms_unsure_salm_command_then_runs_it(monkeypatch):
    import app
    inputs = [_voice("bật nhắc khuya lúc 23:30", 0.5), "có", None]
    ran = []
    agent = MagicMock()
    agent.pending = agent.persona = None
    agent.task_sink = None
    app._assistant_loop(agent, MagicMock(), None, None,
                        salm_late_night_command=lambda t: ran.append((t, type(t))) or "Đã bật.",
                        input_reader=lambda *_: inputs.pop(0))
    assert ran == [("bật nhắc khuya lúc 23:30", str)]   # chạy đúng câu đã hỏi, dạng chữ
    agent.run.assert_not_called()
