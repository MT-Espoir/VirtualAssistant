"""Unit tests for runtime.turn (TurnController & ConfirmationSlot)."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent.results import ActionResult, Task
from runtime import turn as turn_mod
from runtime.audio import AudioIO
from runtime.turn import ConfirmationSlot, TurnController, TurnDeps, _LoopState


def _make_controller(*, hooks=None, agent=None, bus=None):
    bus = bus or MagicMock()
    agent = agent or SimpleNamespace(
        pending=None,
        task_sink=MagicMock(),
        run=MagicMock(return_value=SimpleNamespace(text="ok", emotion="happy", task=Task("agent", []))),
    )
    io = AudioIO(bus=bus, synth=None, voice_io=[])
    deps = TurnDeps(
        agent=agent,
        agent_lock=__import__("threading").RLock(),
        bus=bus,
        audio_io=io,
        hooks=hooks or {},
    )
    return TurnController(deps), agent, bus


def test_confirmation_slot_rejects_non_interactive_origins():
    ctrl, _, _ = _make_controller()
    with pytest.raises(PermissionError):
        ctrl.open_slot("scheduled_do", "p1", payload="x")
    with pytest.raises(PermissionError):
        ctrl.open_slot("background", "p2", payload="y")

    slot = ctrl.open_slot("interactive", "p3", payload="do something", ttl_s=60.0)
    assert isinstance(slot, ConfirmationSlot)
    assert ctrl.active_slot("scheduled_do") is None
    assert ctrl.resolve_slot("scheduled_do") == (None, False)
    assert ctrl.active_slot("interactive") == slot


def test_confirmation_slot_ttl_expiry_and_supersede(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(turn_mod.time, "monotonic", lambda: now[0])
    ctrl, _, _ = _make_controller()

    ctrl.open_slot("interactive", "voice_cmd", payload="tắt đèn", ttl_s=60.0)
    assert ctrl.cancel_slot_if_superseded("có", "interactive") is False
    assert ctrl.active_slot("interactive") is not None

    now[0] = 1061.0
    slot, expired = ctrl.resolve_slot("interactive")
    assert slot is not None and slot.payload == "tắt đèn"
    assert expired is True
    assert ctrl.active_slot("interactive") is None

    ctrl.open_slot("interactive", "voice_cmd", payload="mở cửa", ttl_s=60.0)
    assert ctrl.cancel_slot_if_superseded("mấy giờ rồi", "interactive") is True
    assert ctrl.active_slot("interactive") is None


def test_consume_slot_expired_declined_and_confirmed(monkeypatch):
    now = [500.0]
    monkeypatch.setattr(turn_mod.time, "monotonic", lambda: now[0])
    spoken = []
    ctrl, agent, _ = _make_controller()
    monkeypatch.setattr(ctrl, "_say_idle", lambda text, emo="happy": spoken.append((text, emo)) or now[0])
    state = _LoopState(gate_wake=False, wake_words=(), bargein=False, follow_up_s=0.0)

    # Expired yes -> tells user and aborts
    ctrl.open_slot("interactive", "voice_cmd", payload="xóa lịch", ttl_s=60.0)
    now[0] = 561.0
    handled, payload = ctrl._consume_slot("có", state)
    assert handled is True and payload is None
    assert "60 giây" in spoken[-1][0]

    # Declined -> records declined task and aborts
    ctrl.open_slot("interactive", "voice_cmd", payload="xóa lịch", ttl_s=60.0)
    handled, payload = ctrl._consume_slot("không", state)
    assert handled is True and payload is None
    assert agent.task_sink.record.called

    # Valid yes -> releases payload
    ctrl.open_slot("interactive", "voice_cmd", payload="bật đèn", ttl_s=60.0)
    handled, payload = ctrl._consume_slot("có", state)
    assert handled is False and payload == "bật đèn"


def test_dispatch_and_run_scheduled_isolation():
    spoken = []
    agent = SimpleNamespace(
        pending=None,
        task_sink=MagicMock(),
        run=MagicMock(
            return_value=SimpleNamespace(
                text="đã xong",
                emotion="happy",
                task=Task("agent", [ActionResult("ok", name="demo", status="verified", reason="ok", layer="local")]),
            )
        ),
    )
    ctrl, _, _ = _make_controller(
        agent=agent,
        hooks={"proactive_say": lambda d, s, b, txt, emo, kind: spoken.append((txt, emo, kind)) or True},
    )

    ctrl.run_scheduled("nhắc uống nước", "remind", frame_fn=lambda m: f"Nhắc: {m}")
    assert spoken[-1] == ("Nhắc: nhắc uống nước", "happy", "scheduled_reminder")

    # Default tainted_at_schedule must be True (fail-closed)
    ctrl.run_scheduled("bật điều hòa", "do", task_id="sched-1")
    _, kwargs = agent.run.call_args
    assert kwargs["origin"] == "scheduled_do"
    assert kwargs["scheduled_tainted"] is True
    assert kwargs["parent_task_id"] == "sched-1"
    recorded = agent.task_sink.record.call_args[0][0]
    assert recorded.task_id == "sched-1"
    assert spoken[-1] == ("đã xong", "happy", "scheduled_result")
