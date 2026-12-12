"""Tests for UiCommandQueue & non-blocking UI decoupling (R04)."""

import threading
import time
from unittest.mock import MagicMock

from runtime.ui_commands import UiCommand, UiCommandQueue
from utils.events import AssistantBus


def test_submit_is_non_blocking_when_agent_lock_is_held():
    agent_lock = threading.Lock()
    entered = threading.Event()
    finished = threading.Event()
    bus = AssistantBus()

    def handle_draft(decision):
        entered.set()
        with agent_lock:
            bus.emit_draft({})
            bus.emit_debug("ui", f"draft={decision}")
            finished.set()

    q = UiCommandQueue({"decide_draft": handle_draft})
    q.start()
    try:
        with agent_lock:
            t0 = time.perf_counter()
            assert q.submit(UiCommand("decide_draft", "yes", "draft")) is True
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert elapsed_ms < 50.0
            assert entered.wait(1.0)
            time.sleep(0.15)
            assert not finished.is_set()
        assert finished.wait(1.0)
        events = bus.drain()
        assert any(ev.draft == {} for ev in events)
    finally:
        q.drain_and_stop(timeout=1.0)


def test_ui_command_queue_survives_handler_exception_and_bounds_queue():
    seen = []
    errors = []
    done = threading.Event()

    def bad(_p):
        raise RuntimeError("boom")

    def ok(p):
        seen.append(p)
        done.set()

    q = UiCommandQueue(
        {"bad": bad, "ok": ok},
        maxsize=2,
        on_error=lambda cmd, exc: errors.append((cmd.kind, type(exc).__name__)),
    )
    assert q.submit(UiCommand("bad", 1)) is True
    assert q.submit(UiCommand("ok", 2)) is True
    assert q.submit(UiCommand("ok", 3)) is False  # full at maxsize=2

    q.start()
    assert done.wait(1.0)
    q.drain_and_stop(timeout=1.0)
    assert errors == [("bad", "RuntimeError")]
    assert seen == [2]
    assert q.submit(UiCommand("ok", 4)) is False  # rejected after stop


def test_avatar_activity_pick_ignores_duplicate_clicks_while_pending():
    from ui.avatar import AvatarWindow

    win = object.__new__(AvatarWindow)
    win._pending_panels = set()
    win._panels = {"activity": MagicMock()}
    win._activity_payload = {"period": "7_days", "view": "apps"}
    win.on_activity_action = MagicMock(return_value=True)
    win._show_activity = MagicMock()

    win._activity_panel_pick({"action": "classify", "app_id": "code", "category": "work"})
    win._activity_panel_pick({"action": "classify", "app_id": "chrome", "category": "work"})

    assert win.on_activity_action.call_count == 1
    win._show_activity.assert_not_called()

    # Bus update clears pending lock so subsequent click proceeds.
    win._panels["activity"] = MagicMock()
    AvatarWindow._show_activity(win, {"period": "7_days", "view": "apps", "data_quality": {}})
    win._activity_panel_pick({"action": "classify", "app_id": "chrome", "category": "work"})
    assert win.on_activity_action.call_count == 2
