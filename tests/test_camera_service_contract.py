"""Contract tests for CameraService, VisualConfirmationArbiter, and CameraCallBudget (F08)."""

import sqlite3
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np

from features.camera.call_budget import CameraCallBudget
from features.camera.pipeline import DetectionPacket, FramePacket
from features.camera.service import CameraService
from features.camera.visual_confirmation import VisualConfirmationArbiter


def _make_service(tmp_path):
    iot = MagicMock()
    prox_calls = []
    service = CameraService(
        iot,
        room_id="bedroom",
        template_store=MagicMock(exists=lambda: False),
        proximity_handler=lambda **kw: prox_calls.append(kw),
    )
    return service, iot, prox_calls


def test_generation_guard_increments_and_rejects_stale_packets(tmp_path, monkeypatch):
    import sys

    service, _iot, prox_calls = _make_service(tmp_path)
    g0 = service._generation
    service.pause()
    g1 = service._generation
    assert g1 > g0
    service._offline("unavailable", "lost")
    g2 = service._generation
    assert g2 > g1

    fake_cv2 = SimpleNamespace(
        setNumThreads=lambda *_: None,
        data=SimpleNamespace(haarcascades=""),
        FaceDetectorYN=SimpleNamespace(create=lambda *a, **k: object()),
    )
    monkeypatch.setitem(sys.modules, "cv2", fake_cv2)
    monkeypatch.setattr("features.camera.service.model_path", lambda *_: "fake.onnx")

    with service._lock:
        service._state = "available"
    service._paused.clear()
    stale_pkt = FramePacket(
        sequence=2, generation=g2, captured_at="2030-01-01T00:00:00Z",
        captured_monotonic=time.monotonic(), pixels=np.zeros((64, 64, 3), dtype=np.uint8),
    )

    calls = [0]

    def fake_wait_next(_seq, timeout=0.5):
        calls[0] += 1
        if calls[0] == 1:
            return stale_pkt
        service._stop.set()
        return None

    def fake_detect(_det, _pixels):
        # Advance generation mid-flight without setting _stop or _paused
        with service._lock:
            service._generation += 1
        return [[0, 0, 50, 50]]

    monkeypatch.setattr(service._frames, "wait_next", fake_wait_next)
    monkeypatch.setattr("features.camera.service.detect_yunet", fake_detect)
    service._presence_loop()
    assert service._generation == g2 + 1
    assert service._present is None
    assert prox_calls == []


def test_freshness_ttl_gesture_emotion_and_visual_confirmation(tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("features.camera.service.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("features.camera.visual_confirmation.time.monotonic", lambda: clock[0])

    service, _iot, _ = _make_service(tmp_path)
    with service._lock:
        service._gesture_state = "ready"
        service._gesture_quality = "good"
        service._gesture_label = "thumbs_up"
        service._gesture_basic_pose = "thumbs_up"
        service._gesture_hand_count = 1
        service._gesture_at = 100.0

        service._emotion_enabled = True
        service._emotion_state = "ready"
        service._emotion_quality = "good"
        service._emotion_label = "happy"
        service._emotion_at = 100.0

    # Within 2.0s gesture TTL & 3.0s emotion TTL
    clock[0] = 101.9
    g_ok = service.gesture_status()
    assert g_ok["state"] == "ready" and g_ok["label"] == "thumbs_up" and g_ok["hand_count"] == 1
    e_ok = service.emotion_status()
    assert e_ok["state"] == "ready" and e_ok["label"] == "happy"

    # Past 2.0s -> gesture stale
    clock[0] = 102.1
    g_stale = service.gesture_status()
    assert g_stale["state"] == "stale"
    assert g_stale["label"] == "unknown"
    assert g_stale["hand_count"] == 0
    assert service.emotion_status()["state"] == "ready"  # <= 3.0s still fresh

    # Past 3.0s -> emotion stale
    clock[0] = 103.1
    e_stale = service.emotion_status()
    assert e_stale["state"] == "stale"
    assert e_stale["label"] == "unknown"

    # VisualConfirmationArbiter TTL (>5.0s) and pose_started_at < _camera_gesture_ready_at
    agent = SimpleNamespace(pending={"_camera_gesture_ready_at": 100.0}, confirm_pending=MagicMock())
    arbiter = VisualConfirmationArbiter(agent, threading.Lock())
    clock[0] = 102.0
    assert arbiter.submit("hand", "yes", pose_started_at=99.5) is False  # before ready_at
    assert arbiter.submit("hand", "yes", pose_started_at=96.0) is False  # age 6.0 > 5.0s


def test_pause_clears_buffers_resets_state_and_emits_presence_false(tmp_path):
    service, _iot, _ = _make_service(tmp_path)
    cancelled = []
    service.set_visual_cancel_handler(lambda: cancelled.append(True))
    service._outbox.submit = MagicMock()
    pkt = FramePacket(1, 0, "2030-01-01T00:00:00Z", 1.0, np.zeros((2, 2, 3), dtype=np.uint8))
    service._frames.publish(pkt)
    service._detections.publish(DetectionPacket(pkt, (), "fake", 1.0))
    service._enroll_samples.append([1.0])
    service._proximity.reset = MagicMock()
    service._head_motion.reset = MagicMock()
    gen_before = service._generation

    service.pause()

    assert cancelled == [True]
    assert service._generation == gen_before + 1
    assert service._frames._packet is None
    assert service._detections._detection is None
    assert service._enroll_samples == []
    service._proximity.reset.assert_called_once()
    service._head_motion.reset.assert_called_once()
    service._outbox.submit.assert_called_once_with(False)


def test_visual_confirmation_head_hand_conflict_locks_pending():
    pending = {"_camera_gesture_ready_at": 1.0}
    confirm_calls = []
    agent = SimpleNamespace(
        pending=pending,
        confirm_pending=lambda d: confirm_calls.append(d) or "done",
    )
    arbiter = VisualConfirmationArbiter(agent, threading.Lock(), conflict_window=0.25)
    now = time.monotonic()

    assert arbiter.submit("hand", "yes", pose_started_at=now) is True
    # Conflicting head signal within conflict_window
    assert arbiter.submit("head", "no", pose_started_at=now) is False
    assert arbiter._conflicted_pending is pending

    time.sleep(0.32)
    assert confirm_calls == []
    # Further submissions on the same conflicted pending are blocked
    assert arbiter.submit("hand", "yes", pose_started_at=time.monotonic()) is False


def test_camera_call_budget_high_water_and_fail_closed(tmp_path):
    now = [10000.0]
    db_path = tmp_path / "budget.db"
    budget = CameraCallBudget(db_path, min_interval_seconds=900, max_per_hour=2, max_per_day=3,
                              clock=lambda: now[0])

    ok, info = budget.reserve("ep-1")
    assert ok is True and info["reason"] == "reserved"

    # Clock rollback rejected fail-closed
    now[0] = 9999.0
    ok_rb, info_rb = budget.reserve("ep-2")
    assert ok_rb is False and info_rb["reason"] == "clock_rollback"

    # Min interval enforced
    now[0] = 10050.0
    ok_int, info_int = budget.reserve("ep-2")
    assert ok_int is False and info_int["reason"] == "min_interval"

    # Hourly limit enforced (max_per_hour=2)
    now[0] = 11000.0
    assert budget.reserve("ep-2")[0] is True
    now[0] = 12000.0
    ok_hr, info_hr = budget.reserve("ep-3")
    assert ok_hr is False and info_hr["reason"] == "hourly_limit"

    # High water stored monotonically
    with sqlite3.connect(db_path) as conn:
        hw = conn.execute("SELECT high_water FROM camera_welcome_clock WHERE id=1").fetchone()[0]
    assert hw == 12000.0

    # Unavailable / broken DB path -> fail-closed budget_unavailable
    broken = CameraCallBudget(None)
    ok_none, info_none = broken.reserve("ep-x")
    assert ok_none is False and info_none["reason"] == "budget_unavailable"


def test_camera_service_stop_shared_deadline_and_degraded_diagnostics(tmp_path):
    service, _iot, _ = _make_service(tmp_path)
    release = threading.Event()
    service._outbox.stop = MagicMock()
    service._threads = [
        threading.Thread(target=lambda: release.wait(2.0), name=name, daemon=True)
        for name in (
            "alice-webcam", "alice-camera-preview", "alice-camera-presence",
            "alice-camera-face", "alice-camera-emotion", "alice-camera-gesture",
        )
    ]
    for t in service._threads:
        t.start()

    try:
        t0 = time.monotonic()
        service.stop(timeout=0.25)
        elapsed = time.monotonic() - t0
        # Shared deadline across all 6 threads (must NOT take 6 * 0.25s = 1.5s)
        assert elapsed < 0.65
        st = service.diagnostics()["status"]
        assert st["degraded"] is True
        assert st["state"] == "degraded"
        assert len(st["stuck_threads"]) == 6
    finally:
        release.set()
        for t in service._threads:
            t.join(timeout=1.0)

    # Clean stop clears degraded state
    done_ev = threading.Event()
    service._threads = [threading.Thread(target=done_ev.wait, args=(0.01,), name="alice-webcam", daemon=True)]
    service._threads[0].start()
    service.stop(timeout=1.0)
    st_clean = service.diagnostics()["status"]
    assert st_clean["degraded"] is False
    assert st_clean["state"] == "stopped"
    assert st_clean["stuck_threads"] == []
