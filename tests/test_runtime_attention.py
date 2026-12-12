"""Tests for 2-stage AttentionDispatcher & closed Attention policy table."""

from datetime import datetime, timezone
import threading
import time

from features.salm.intervention import InterventionGate
from features.salm.models import (
    ActivityKind,
    ActivitySnapshot,
    Confidence,
    DerivedState,
    DisplayState,
    Presence,
)
from runtime.attention import AttentionDispatcher
from runtime.audio import AudioChannelArbiter
from utils.attention import Intervention


def _present_gate():
    gate = InterventionGate(salm_enabled=True)
    snap = ActivitySnapshot(
        monotonic=1.0,
        wall_time=datetime.now(timezone.utc),
        idle_seconds=0.0,
        foreground_app="code",
        foreground_fullscreen=False,
        display=DisplayState.ON,
        session_locked=False,
        meeting_open=False,
    )
    state = DerivedState(
        presence=Presence.PRESENT,
        display=DisplayState.ON,
        activity=ActivityKind.ACTIVE_INTERACTIVE,
        media="none",
        primary_app="code",
        confidence=Confidence.HIGH,
        evidence=(),
        since_monotonic=1.0,
        since_wall=snap.wall_time,
        meeting_open=False,
    )
    gate.update_activity(snap, state, now=1.0)
    return gate


def test_zero_llm_reminder_bypasses_slow_prepare_worker():
    gate = _present_gate()
    dispatcher = AttentionDispatcher(gate)
    prep_started = threading.Event()
    prep_release = threading.Event()
    reminder_done = threading.Event()
    order = []

    dispatcher.start()
    try:
        assert dispatcher.submit(Intervention(
            kind="welcome_back",
            prepare=lambda: (prep_started.set(), prep_release.wait(1.0), "slow")[2],
            present=lambda msg: order.append(("slow", msg)),
        ))
        assert prep_started.wait(1.0)

        assert dispatcher.submit(Intervention(
            kind="scheduled_reminder",
            present=lambda: (order.append("reminder"), reminder_done.set()),
        ))
        assert reminder_done.wait(1.0)
        assert order[0] == "reminder"
    finally:
        prep_release.set()
        dispatcher.stop()


def test_valid_if_and_ttl_drop_stale_with_reason():
    gate = _present_gate()
    dispatcher = AttentionDispatcher(gate)
    reasons = []
    done = threading.Event()

    dispatcher.start()
    try:
        assert not dispatcher.submit(Intervention(
            kind="scheduled_reminder",
            present=lambda: None,
            valid_if=lambda: False,
            on_drop=lambda r: reasons.append(("invalid", r)),
        ))
        assert reasons == [("invalid", "stale")]

        expired = Intervention(
            kind="scheduled_reminder",
            present=lambda: None,
            ttl_s=0.01,
            created_at=time.monotonic() - 1.0,
            on_drop=lambda r: (reasons.append(("ttl", r)), done.set()),
        )
        assert not dispatcher.submit(expired)
        assert done.wait(0.5)
        assert ("ttl", "stale") in reasons
    finally:
        dispatcher.stop()


def test_unknown_kind_fails_closed_under_break_care_and_listening_blocks_voice():
    gate = InterventionGate()
    audio = AudioChannelArbiter()
    dispatcher = AttentionDispatcher(gate, audio=audio)
    dropped = []

    assert not dispatcher.submit(Intervention(
        kind="unregistered_experimental_kind",
        present=lambda: None,
        on_drop=lambda r: dropped.append(r),
    ))
    assert dropped == ["presence_unknown"]

    gate_ready = _present_gate()
    gate_ready.set_listening(True)
    dispatcher2 = AttentionDispatcher(gate_ready, audio=audio)
    dropped2 = []
    assert not dispatcher2.submit(Intervention(
        kind="scheduled_reminder",
        present=lambda: None,
        on_drop=lambda r: dropped2.append(r),
    ))
    assert dropped2 == ["listening"]


def test_gate_change_during_stop_has_no_hang():
    gate = _present_gate()
    dispatcher = AttentionDispatcher(gate)
    dispatcher.start()
    for i in range(15):
        dispatcher.submit(Intervention(
            kind="scheduled_reminder",
            present=lambda: None,
            on_drop=lambda _r=None: None,
        ))
    t = threading.Thread(target=lambda: [gate.set_work_mode(i % 2 == 0) for i in range(20)])
    t.start()
    dispatcher.stop(timeout=1.5)
    t.join(1.0)
    assert not t.is_alive()
