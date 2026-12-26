"""Unit tests for webcam CPU optimizations, shared detections, and TTS audio yield."""

import queue
import sys
import threading
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from features.camera.pipeline import DetectionPacket, FramePacket, LatestDetection
from features.camera.service import CameraService


def test_detect_yunet_downscales_to_320_and_rescales_boxes_and_landmarks():
    from features.camera.face_auth import detect_yunet

    seen_shapes = []
    seen_sizes = []

    class _FakeDetector:
        def setInputSize(self, size):
            seen_sizes.append(size)

        def detect(self, img):
            seen_shapes.append(img.shape[:2])
            row = np.array([[
                50.0, 30.0, 60.0, 80.0,
                65.0, 50.0, 95.0, 50.0,
                80.0, 70.0,
                68.0, 90.0, 92.0, 90.0,
                0.98,
            ]], dtype=np.float32)
            return 1, row

    frame = np.zeros((480, 640, 3), dtype=np.uint8)
    faces = detect_yunet(_FakeDetector(), frame)

    assert seen_sizes == [(320, 240)]
    assert seen_shapes == [(240, 320)]
    assert faces is not None and faces.shape == (1, 15)
    # 640x480 / 320x240 = 2.0x in both axes; score at col 14 must stay untouched.
    np.testing.assert_allclose(
        faces[0],
        [100.0, 60.0, 120.0, 160.0, 130.0, 100.0, 190.0, 100.0,
         160.0, 140.0, 136.0, 180.0, 184.0, 180.0, 0.98],
    )


def test_face_and_emotion_engines_reuse_pre_detected_faces(monkeypatch):
    from features.camera import emotion as emotion_mod
    from features.camera import face_auth as face_mod

    monkeypatch.setattr(face_mod, "detect_yunet",
                        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("YuNet should not run")))
    monkeypatch.setattr(emotion_mod, "detect_yunet",
                        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("YuNet should not run")))

    # FaceEngine with load_detector=False and shared empty faces=()
    fake_recognizer = MagicMock()
    face_engine = face_mod.FaceEngine.__new__(face_mod.FaceEngine)
    face_engine.detector = None
    face_engine.recognizer = fake_recognizer
    frame = np.zeros((480, 640, 3), dtype=np.uint8)

    assert face_engine.embedding(frame, faces=()) == ("no_face", None)
    fake_recognizer.alignCrop.assert_not_called()

    # Provided face skips YuNet and goes straight to SFace alignCrop/feature
    fake_recognizer.alignCrop.return_value = np.zeros((112, 112, 3), dtype=np.uint8)
    fake_recognizer.feature.return_value = np.ones((1, 128), dtype=np.float32)
    valid_face = np.array([[100.0, 80.0, 120.0, 120.0] + [0.0] * 11], dtype=np.float32)
    quality, emb = face_engine.embedding(frame, faces=valid_face)
    assert quality == "ok"
    assert emb is not None and emb.shape == (128,)
    fake_recognizer.alignCrop.assert_called_once()

    # EmotionEngine with load_detector=False and shared empty faces=()
    import cv2
    emo_engine = emotion_mod.EmotionEngine.__new__(emotion_mod.EmotionEngine)
    emo_engine._cv2 = cv2
    emo_engine._detector = None
    emo_engine._session = MagicMock()
    emo_engine._input_name = "input"
    emo_engine._output_name = "output"

    assert emo_engine.estimate(frame, faces=()) == ("no_face", "unknown", None)
    emo_engine._session.run.assert_not_called()

    logits = np.array([[0.0, 0.0, 0.0, 0.0, 5.0, 0.0, 0.0, 0.0]], dtype=np.float32)
    emo_engine._session.run.return_value = [logits]
    q, label, conf = emo_engine.estimate(frame, faces=valid_face)
    assert q == "ok" and label == "happiness" and conf > 0.9
    emo_engine._session.run.assert_called_once()


def test_emotion_loop_stays_in_standby_when_debug_panel_hidden(monkeypatch):
    created = []
    estimated = []

    class _FakeEmotionEngine:
        def __init__(self, load_detector=True):
            created.append(load_detector)

        def estimate(self, frame, faces=None):
            estimated.append(faces)
            return "ok", "neutral", 0.9

    fake_mod = ModuleType("features.camera.emotion")
    fake_mod.EmotionEngine = _FakeEmotionEngine
    monkeypatch.setitem(sys.modules, "features.camera.emotion", fake_mod)

    camera = CameraService(None, template_store=MagicMock())
    camera.set_emotion_control_visible(True)
    camera.set_emotion_enabled(True)
    assert camera.emotion_status()["state"] == "standby"

    # Run _emotion_loop briefly while debug panel is hidden -> never loads EmotionEngine
    t = threading.Thread(target=camera._emotion_loop, daemon=True)
    t.start()
    time.sleep(0.15)
    assert created == []
    assert estimated == []
    assert camera.emotion_status()["state"] == "standby"

    # Open debug panel and publish a frame -> EmotionEngine loads (load_detector=False) and runs
    camera.set_emotion_debug_visible(True)
    camera._frames.publish(FramePacket(
        sequence=1, generation=0, captured_at="2026-01-01T00:00:00Z",
        captured_monotonic=time.monotonic(),
        pixels=np.zeros((480, 640, 3), dtype=np.uint8),
    ))
    deadline = time.monotonic() + 2.0
    while not estimated and time.monotonic() < deadline:
        time.sleep(0.05)

    camera._stop.set()
    t.join(timeout=2.0)

    assert created == [False]
    assert len(estimated) >= 1
    assert camera.emotion_status()["label"] == "neutral"


def test_camera_cpu_yield_pauses_gesture_and_tts_activity_listeners(monkeypatch):
    # 1. CameraService cpu_yield pauses gesture inference and surfaces in diagnostics()
    recognized = []

    class _FakeHandEngine:
        last_landmarks = ()
        last_features = None

        def recognize(self, bgr_frame, timestamp_ms, include_landmarks=False):
            recognized.append(timestamp_ms)
            return "no_hand", "unknown", 0, None, {}

        def close(self):
            pass

    fake_gesture = ModuleType("features.camera.gesture")
    fake_gesture.PROVIDER = "fake"
    fake_gesture.GestureDebouncer = lambda: SimpleNamespace(
        reset=lambda: None, observe=lambda _l, _t: None, candidate_started_at=0.0)
    fake_gesture.HandGestureEngine = _FakeHandEngine
    monkeypatch.setitem(sys.modules, "features.camera.gesture", fake_gesture)

    camera = CameraService(None, template_store=MagicMock())
    camera._state = "available"
    camera.set_cpu_yield(True)
    assert camera.diagnostics()["status"]["cpu_yield"] is True

    t = threading.Thread(target=camera._gesture_loop, daemon=True)
    t.start()
    camera._frames.publish(FramePacket(
        sequence=1, generation=0, captured_at="2026-01-01T00:00:00Z",
        captured_monotonic=time.monotonic(),
        pixels=np.zeros((480, 640, 3), dtype=np.uint8),
    ))
    time.sleep(0.25)
    assert recognized == []

    camera.set_cpu_yield(False)
    assert camera.diagnostics()["status"]["cpu_yield"] is False
    camera._frames.publish(FramePacket(
        sequence=2, generation=0, captured_at="2026-01-01T00:00:00Z",
        captured_monotonic=time.monotonic(),
        pixels=np.zeros((480, 640, 3), dtype=np.uint8),
    ))
    deadline = time.monotonic() + 2.0
    while not recognized and time.monotonic() < deadline:
        time.sleep(0.05)
    camera._stop.set()
    t.join(timeout=2.0)
    assert len(recognized) >= 1

    # 2. SpeechSynthesizer activity listeners fire True -> False even on errors
    from voice import speech_synthesizer as ss
    synth = ss.SpeechSynthesizer.__new__(ss.SpeechSynthesizer)
    synth.engine_type = "gtts"
    synth.stop_requested = False
    synth.is_speaking = False
    synth._activity_lock = threading.Lock()
    synth._activity_listeners = []
    synth._activity_count = 0

    events = []
    synth.add_activity_listener(events.append)
    monkeypatch.setattr(synth, "_speak_with_gtts", lambda _t: events.append("spoke"))
    assert synth.speak_sync("Xin chào") is True
    assert events == [True, "spoke", False]

    events.clear()
    def _boom(_t):
        raise RuntimeError("tts failure")

    monkeypatch.setattr(synth, "_speak_with_gtts", _boom)
    with pytest.raises(RuntimeError):
        synth._speak_queued_text("Xin chào")
    assert events == [True, False]


def test_speak_stream_coalesces_ready_chunks_without_losing_done(monkeypatch):
    from voice import speech_synthesizer as ss

    synth = ss.SpeechSynthesizer.__new__(ss.SpeechSynthesizer)
    synth.engine_type = "vieneu"
    synth._speak_gen = 0
    synth.robot = False
    synth.speed = 1.0
    synth.volume = 1.0
    synth._stream_channel = None

    played = []

    class _StreamVoice:
        san_sang = True

        def stream_pcm(self, text, should_stop=None):
            # Lead >=160ms @ 48kHz, followed by 3 burst chunks produced together
            yield np.ones(9600, dtype=np.int16), 48000
            yield np.ones(1200, dtype=np.int16), 48000
            yield np.ones(1200, dtype=np.int16), 48000
            yield np.ones(1200, dtype=np.int16), 48000

    class _FakeChannel:
        def __init__(self):
            self._busy = False

        def set_volume(self, _v):
            pass

        def play(self, sound):
            played.append(("play", len(sound)))
            self._busy = True
            # Pause briefly so producer puts all 3 trailing chunks into pcm_q before next get
            time.sleep(0.05)

        def queue(self, sound):
            played.append(("queue", len(sound)))
            self._busy = False

        def get_busy(self):
            return self._busy

        def get_queue(self):
            return None

        def stop(self):
            self._busy = False

    synth._giong_rieng = _StreamVoice()
    monkeypatch.setattr(synth, "_get_stream_channel", lambda: _FakeChannel())
    monkeypatch.setattr(synth, "_to_mixer_sound", lambda pcm, sr: pcm)

    assert synth._speak_stream("Xin chào bạn.", 0) is True
    assert played[0] == ("play", 9600)
    # Trailing chunks were coalesced into a single queue call of 3600 samples
    assert played[1] == ("queue", 3600)
    assert len(played) == 2


def test_gesture_engine_downscales_large_frame_preserving_aspect():
    from features.camera.gesture import HandGestureEngine

    seen = []

    class _FakeLandmarker:
        def detect_for_video(self, image, _stamp):
            seen.append((image.data.shape[1], image.data.shape[0]))
            return SimpleNamespace(hand_landmarks=[], hand_world_landmarks=[], handedness=[])

        def close(self):
            pass

    class _FakeImage:
        def __init__(self, image_format, data):
            self.image_format = image_format
            self.data = data

    engine = HandGestureEngine.__new__(HandGestureEngine)
    engine._mp = SimpleNamespace(Image=_FakeImage, ImageFormat=SimpleNamespace(SRGB="SRGB"))
    engine._landmarker = _FakeLandmarker()
    engine._last_timestamp_ms = -1
    engine.last_features = None
    engine.last_landmarks = ()

    frame = np.zeros((480, 640, 3), dtype=np.uint8)
    result = engine.recognize(frame, 1000)
    assert result == ("no_hand", "unknown", 0, None, {})
    assert seen == [(320, 240)]


def test_latest_detection_keeps_only_latest_slot():
    slot = LatestDetection()
    p1 = FramePacket(1, 0, "t1", 1.0, None)
    p2 = FramePacket(2, 0, "t2", 2.0, None)
    slot.publish(DetectionPacket(p1, (), "yunet", 1.1))
    slot.publish(DetectionPacket(p2, (), "yunet", 2.1))
    got = slot.wait_next(-1, timeout=0.1)
    assert got is not None and got.packet.sequence == 2
    assert slot.wait_next(2, timeout=0.05) is None
    slot.clear()
    assert slot.wait_next(-1, timeout=0.05) is None
