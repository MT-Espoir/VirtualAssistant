"""Unit tests for runtime.lifecycle (LifecycleSupervisor), BrowserBridge.stop(timeout), and Agent.dump_pending_turns."""

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

from runtime.lifecycle import (
    TOTAL_SHUTDOWN_BUDGET_S,
    LifecycleDeps,
    LifecycleSupervisor,
    ShutdownTarget,
)
from services.browser_bridge import BrowserBridge


def test_shutdown_within_budget_and_zero_llm_calls():
    closing = threading.Event()
    ui_q = MagicMock()
    turn_ctrl = MagicMock()
    llm_calls = []

    fake_agent = SimpleNamespace(
        dump_pending_turns=MagicMock(return_value=["t1", "t2"]),
        flush_memory=lambda: llm_calls.append("flush_called"),
    )
    stop_calls = []

    def stop_cam(timeout):
        stop_calls.append(("camera", timeout))
        time.sleep(0.05)

    def stop_browser(timeout):
        stop_calls.append(("browser", timeout))

    cleaned = []
    supervisor = LifecycleSupervisor(LifecycleDeps(
        app_closing=closing,
        ui_commands=ui_q,
        turn_controller=turn_ctrl,
        agent=fake_agent,
        stop_targets=(
            ShutdownTarget("camera", stop_cam, 2.0, accepts_timeout=True),
            ShutdownTarget("browser", stop_browser, 1.0, accepts_timeout=True),
        ),
        on_final_cleanup=lambda: cleaned.append(True),
    ))

    report = supervisor.shutdown(deadline_s=TOTAL_SHUTDOWN_BUDGET_S)
    assert closing.is_set()
    assert ui_q.drain_and_stop.called
    assert turn_ctrl.join.called
    assert fake_agent.dump_pending_turns.called
    assert llm_calls == []
    assert [c[0] for c in stop_calls] == ["camera", "browser"]
    assert cleaned == [True]
    assert report["within_budget"] is True
    assert report["elapsed_s"] < 5.0
    assert report["dumped_turns"] == 2
    assert report["errors"] == []


def test_can_restart_checks_camera_and_browser():
    cam_ok = SimpleNamespace(diagnostics=lambda: {"status": {"degraded": False, "stuck_threads": []}})
    cam_bad = SimpleNamespace(diagnostics=lambda: {"status": {"degraded": True, "stuck_threads": ["cam-cap"]}})
    br_ok = SimpleNamespace(is_stopped=True)
    br_busy = SimpleNamespace(is_stopped=False)

    assert LifecycleSupervisor(LifecycleDeps(app_closing=threading.Event(), camera=cam_ok, browser=br_ok)).can_restart() == (True, [])
    ok, reasons = LifecycleSupervisor(LifecycleDeps(app_closing=threading.Event(), camera=cam_bad, browser=br_ok)).can_restart()
    assert ok is False and "camera_degraded" in reasons

    ok2, reasons2 = LifecycleSupervisor(LifecycleDeps(app_closing=threading.Event(), camera=cam_ok, browser=br_busy)).can_restart()
    assert ok2 is False and "browser_port_busy" in reasons2


def test_browser_bridge_stop_transitions_is_stopped():
    bridge = BrowserBridge(host="127.0.0.1", port=0)
    assert bridge.is_stopped is True
    if not bridge.start():
        return
    try:
        assert bridge.is_stopped is False or bridge.loop is not None
    finally:
        assert bridge.stop(timeout=1.5) is True
        assert bridge.is_stopped is True


def test_agent_dump_pending_turns_respects_disabled_and_taint(tmp_path):
    from agent.agent import Agent

    stm = SimpleNamespace(path=None, messages=lambda: [SimpleNamespace(role="user", text="hi")])
    written = []

    ag_off = object.__new__(Agent)
    ag_off._flushed = False
    ag_off.auto_extract = False
    ag_off.auto_tune = False
    ag_off._turn_tainted = False
    ag_off._forced_taint = False
    ag_off._evicted = [SimpleNamespace(role="user", text="secret")]
    ag_off.stm = stm
    assert ag_off.dump_pending_turns(sink=written.append) == []
    assert written == []

    ag_tainted = object.__new__(Agent)
    ag_tainted._flushed = False
    ag_tainted.auto_extract = True
    ag_tainted.auto_tune = False
    ag_tainted._turn_tainted = False
    ag_tainted._forced_taint = True
    ag_tainted._evicted = [SimpleNamespace(role="user", text="injected")]
    ag_tainted.stm = stm
    assert ag_tainted.dump_pending_turns(sink=written.append) == []
    assert written == []

    ag_ok = object.__new__(Agent)
    ag_ok._flushed = False
    ag_ok.auto_extract = True
    ag_ok.auto_tune = False
    ag_ok._turn_tainted = False
    ag_ok._forced_taint = False
    ag_ok._evicted = [SimpleNamespace(role="user", text="evicted")]
    ag_ok.stm = stm
    dumped = ag_ok.dump_pending_turns(sink=written.append)
    assert len(dumped) == 2
    assert len(written) == 1
