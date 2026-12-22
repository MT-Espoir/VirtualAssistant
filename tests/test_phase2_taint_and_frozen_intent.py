"""Phase 2 tests: Data-Lineage Taint, frozen_intent 0-LLM, Tool hooks, and SchedulerTurnGuard."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from agent.agent import Agent
from agent.tools import Tool, ToolRegistry, make_frozen_intent, verify_frozen_intent
from conftest import registry_with
from features.salm import InterventionGate
from llm.gateway import AssistantTurn, ToolCall
from memory.short_term import ShortTermMemory
from runtime.attention import AttentionDispatcher
from runtime.audio import AudioIO
from runtime.turn import TurnController, TurnDeps
from scheduler.service import SchedulerService
from scheduler.store import SCHEMA_VERSION, SchedulerStore
from utils.events import AssistantBus


def test_stm_data_lineage_taint_and_legacy_fail_closed(tmp_path):
    path = tmp_path / "stm.json"
    stm = ShortTermMemory(max_turns=3, path=str(path))
    stm.add("chào", "chào bạn")
    assert stm.turns[0].source_trust == "user" and stm.turns[0].tainted is False
    assert stm.turns[1].source_trust == "local_verified" and stm.turns[1].tainted is False

    stm.add("đọc web", "tóm tắt trang", tainted=True)
    assert stm.turns[3].source_trust == "external_untrusted" and stm.turns[3].tainted is True

    reloaded = ShortTermMemory(max_turns=3, path=str(path))
    assert [m.tainted for m in reloaded.turns] == [False, False, False, True]
    assert [m.source_trust for m in reloaded.turns] == [
        "user", "local_verified", "user", "external_untrusted",
    ]

    legacy_path = tmp_path / "legacy_stm.json"
    legacy_path.write_text(json.dumps([
        {"role": "user", "text": "x"},
        {"role": "assistant", "text": "old reply"},
    ]), encoding="utf-8")
    legacy_stm = ShortTermMemory(max_turns=3, path=str(legacy_path))
    assert all(m.source_trust == "legacy_unknown" and m.tainted is True for m in legacy_stm.turns)


def test_agent_lineage_taint_propagates_until_cleared():
    reg = ToolRegistry()
    reg.register(Tool(
        "web_fetch", "fetch", {"type": "object", "properties": {}},
        lambda: "nội dung ngoài", untrusted_output=True,
    ))
    llm = MagicMock()
    llm.generate.side_effect = [
        AssistantTurn(tool_calls=[ToolCall("t1", "web_fetch", {})]),
        AssistantTurn(text="Trang viết gì đó."),
        AssistantTurn(text="Câu trả lời kế tiếp."),
    ]
    agent = Agent(llm, reg, max_history_turns=3)
    assert agent.is_context_tainted() is False

    agent.run("đọc trang")
    assert agent.is_context_tainted() is True
    assert agent.stm.turns[-1].tainted is True
    assert agent.stm.turns[-1].source_trust == "external_untrusted"

    agent.run("nói tiếp đi")
    assert agent.is_context_tainted() is True
    assert agent.stm.turns[-1].tainted is True

    agent.clear_memory()
    assert agent.is_context_tainted() is False


def test_frozen_intent_executes_without_llm_and_blocks_tamper_or_taint():
    import threading

    ran = []
    reg = ToolRegistry()
    reg.register(Tool(
        "open_app", "open",
        {"type": "object", "properties": {"app_name": {"type": "string"}}},
        lambda app_name="": ran.append(app_name) or f"Đã mở {app_name}.",
        speakable=True,
    ))
    reg.register(Tool(
        "close_app", "close",
        {"type": "object", "properties": {"app_name": {"type": "string"}}},
        lambda app_name="": ran.append(("close", app_name)) or f"Đã đóng {app_name}.",
        destructive=True,
    ))
    llm = MagicMock()
    agent = Agent(llm, reg)
    tc = TurnController(TurnDeps(
        agent=agent, agent_lock=threading.Lock(), bus=AssistantBus(),
        audio_io=AudioIO(synth=None, bus=AssistantBus()),
        dispatcher=AttentionDispatcher(gate=InterventionGate(salm_enabled=False)),
    ))

    # 1. Clean deterministic frozen_intent executes with 0 LLM calls
    frozen_clean = make_frozen_intent("open_app", {"app_name": "notepad"})
    assert verify_frozen_intent(frozen_clean) is True
    tc.run_scheduled(
        "mở notepad", "do", task_id="sched-1",
        tainted_at_schedule=False, frozen_intent=frozen_clean,
    )
    assert ran == ["notepad"]
    llm.generate.assert_not_called()

    # 2. Tampered args rejected (SHA-256 mismatch)
    tampered = dict(frozen_clean, args={"app_name": "powershell"})
    tc.run_scheduled(
        "mở notepad", "do", task_id="sched-2",
        tainted_at_schedule=False, frozen_intent=tampered,
    )
    assert ran == ["notepad"]
    assert agent.pending is None
    llm.generate.assert_not_called()

    # 3. Tainted destructive frozen_intent refuses fail-closed and leaves pending None
    frozen_destructive = make_frozen_intent("close_app", {"app_name": "notepad"})
    tc.run_scheduled(
        "đóng notepad", "do", task_id="sched-3",
        tainted_at_schedule=True, frozen_intent=frozen_destructive,
    )
    assert ran == ["notepad"]
    assert agent.pending is None


def test_schedule_action_freezes_intent_into_scheduler_store(tmp_path):
    store = SchedulerStore(tmp_path / "sched.db")
    svc = SchedulerService(store)
    reg = registry_with(actions=MagicMock(), scheduler_core=svc)
    prep = reg.get("schedule_action").prepare_confirmation(
        command="đặt âm lượng 50", delay_minutes=5,
    )
    frozen = prep["arguments"].get("_frozen_intent")
    assert frozen is not None and verify_frozen_intent(frozen)
    assert frozen["tool_name"] == "set_volume" and frozen["args"] == {"level": 50}

    fire_utc = datetime(2030, 5, 1, 9, 0, tzinfo=timezone.utc)
    item = svc.schedule_action(
        "đặt âm lượng 50", fire_utc, tainted_at_schedule=False,
        frozen_intent=frozen, actor="llm",
    )
    reloaded = next(it for it in svc.list_items(kind="ACTION") if it.id == item.id)
    assert SCHEMA_VERSION >= 4
    assert reloaded.frozen_intent == frozen
    assert verify_frozen_intent(reloaded.frozen_intent)


def test_tool_hooks_and_three_method_scheduler_turn_guard(tmp_path):
    from scheduler.alice_bridge import SchedulerTurnGuard

    guard = SchedulerTurnGuard()
    methods = [m for m in dir(SchedulerTurnGuard) if not m.startswith("_")]
    assert sorted(methods) == ["prompt_suffix", "scope", "verify"]
    assert guard.prompt_suffix([{"name": "open_app"}]) == ""
    assert guard.prompt_suffix([{"name": "schedule_action"}]).strip()

    store = SchedulerStore(tmp_path / "sched_hooks.db")
    svc = SchedulerService(store)
    client = MagicMock()
    client.status.return_value = {"devices": [{"room_id": "bedroom", "capabilities": ["climate.power"]}]}
    client.command.return_value = {"status": "scheduled", "run_until": "2026-09-26T11:30:00+00:00"}

    reg = registry_with(actions=MagicMock(), iot=client, scheduler_core=svc)
    assert reg.turn_guard is not None
    # normalize_args works identically on both clean and tainted contexts
    gate_taint = reg.gate("control_room_ac", {"action": "on"}, nhiem=True, user_text="mở máy lạnh trong 30 phút")
    assert gate_taint["arguments"]["timer_minutes"] == 30
    res_clean = reg.run_result("control_room_ac", {"action": "on"}, nhiem=False, user_text="mở máy lạnh trong 30 phút")
    assert not res_clean.is_error
    client.command.assert_called_once_with("bedroom", "on", 30, None, None)
    # format_direct_reply formats output cleanly without mutating raw JSON JSON output for LLM
    fmt = reg.get("control_room_ac").format_direct_reply
    assert "tắt máy lạnh" in fmt(json.dumps({"status": "scheduled", "run_until_local": "2026-09-26T18:30:00+07:00"}), {"action": "schedule_off"})
