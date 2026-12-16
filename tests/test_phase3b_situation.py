"""Phase 3B tests: flat SituationState, monotonic epoch, check-at-use, and Shadow Mode."""

from pathlib import Path
import threading
import time

from features.salm import InterventionGate
from runtime.attention import AttentionDispatcher
from runtime.situation import SituationSnapshot, SituationState
from utils.attention import Intervention


def test_situation_state_monotonic_epoch_and_no_op_stability():
    state = SituationState()
    s0 = state.snapshot()
    assert isinstance(s0, SituationSnapshot) and s0.epoch == 0

    # No-op update must not bump epoch
    s_noop = state.update(assistant_state="idle", listening=False)
    assert s_noop.epoch == 0

    s1 = state.update(assistant_state="thinking", listening=True)
    assert s1.epoch == 1 and s1.assistant_state == "thinking" and s1.listening is True

    # Identical repeated values do not bump epoch
    s1_again = state.update(assistant_state="thinking")
    assert s1_again.epoch == 1

    s2 = state.update(assistant_state="idle", speaking=False)
    assert s2.epoch == 2 and state.epoch() == 2


def test_situation_state_thread_safety_and_p95_lock_budget():
    state = SituationState()
    errors = []

    def worker(idx: int):
        try:
            for step in range(40):
                state.update(idle_seconds=float((idx * 40 + step) % 10), work_mode=(step % 2 == 0))
                snap = state.snapshot()
                assert snap.epoch >= 0
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    report = state.shadow_report()
    assert report["updates"] > 0 and report["epoch"] == report["updates"]
    assert report["lock_wait_p95_ms"] < 5.0
    assert report["bus_upgrade_needed"] is False


def test_situation_check_at_use_catches_epoch_and_store_disagreement():
    state = SituationState()
    ep0 = state.epoch()
    assert state.is_fresh(ep0, valid_if=lambda: True) == (True, "fresh")

    # Authoritative store returns False even though epoch matches -> shadow_disagreements
    assert state.is_fresh(ep0, valid_if=lambda: False) == (False, "store_disagreed")

    state.update(work_mode=True)
    assert state.is_fresh(ep0, valid_if=lambda: True) == (False, "epoch_changed")

    report = state.shadow_report()
    assert report["shadow_checks"] == 3
    assert report["shadow_disagreements"] == 1
    assert report["shadow_stale_drops"] == 2


def test_attention_dispatcher_shadow_mode_tracks_gate_and_drops():
    gate = InterventionGate(salm_enabled=True)
    situation = SituationState()
    dispatcher = AttentionDispatcher(gate, poll_seconds=0.01, situation=situation)
    dispatcher.start()
    try:
        gate.set_work_mode(True)
        assert situation.snapshot().work_mode is True

        dropped = []
        assert dispatcher.submit(Intervention(
            kind="welcome_back",
            present=lambda: None,
            on_drop=dropped.append,
        )) is False
        assert dropped == ["work_mode"]

        gate.set_work_mode(False)
        assert situation.snapshot().work_mode is False

        assert dispatcher.submit(Intervention(
            kind="startup_greeting",
            scope="global",
            present=lambda: None,
            valid_if=lambda: False,
            on_drop=dropped.append,
        )) is False
        assert "stale" in dropped

        done = threading.Event()
        assert dispatcher.submit(Intervention(
            kind="startup_greeting",
            scope="global",
            present=lambda: done.set(),
        )) is True
        assert done.wait(timeout=1.5)
    finally:
        dispatcher.stop(timeout=1.0)

    report = situation.shadow_report()
    assert report["total_drops"] >= 2
    assert report["stale_drops"] >= 1
    assert report["lock_wait_p95_ms"] < 5.0


def test_micro_lanes_do_not_import_situation_state():
    root = Path(__file__).resolve().parent.parent / "src" / "features"
    for sub in ("salm", "camera"):
        for py_file in (root / sub).rglob("*.py"):
            txt = py_file.read_text(encoding="utf-8")
            assert "runtime.situation" not in txt and "SituationState" not in txt
