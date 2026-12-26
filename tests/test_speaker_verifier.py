"""Unit & integration tests cho Sherpa-ONNX Speaker Verification và listen_voice."""

import subprocess
import sys
import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from runtime.audio import NO_INPUT, listen_voice        # noqa: E402
from voice.recorder import CaptureInfo                  # noqa: E402
from voice.speaker_verifier import (                    # noqa: E402
    SpeakerEmbeddingBackend,
    SpeakerVerifier,
    load_voiceprint,
    save_voiceprint,
)


def _pcm_seconds(seconds, freq=220.0, rate=16000, amp=5000.0):
    n = int(seconds * rate)
    t = np.arange(n, dtype=np.float32) / float(rate)
    sig = amp * (0.7 * np.sin(2.0 * np.pi * freq * t) + 0.3 * np.sin(2.0 * np.pi * freq * 2.0 * t))
    return np.clip(np.rint(sig), -32768.0, 32767.0).astype(np.int16).tobytes()


class _StubBackend:
    def __init__(self, vec, dim=4, fail=False):
        self.vec = np.asarray(vec, dtype=np.float32)
        self.dim = dim
        self.fail = fail
        self.calls = 0

    def extract(self, samples, sample_rate=16000):  # noqa: ARG002
        self.calls += 1
        if self.fail:
            raise RuntimeError("extractor boom")
        norm = float(np.linalg.norm(self.vec))
        return self.vec / norm if norm > 0 else self.vec


def test_save_and_load_voiceprint(tmp_path):
    vp_path = tmp_path / "owner.json"
    save_voiceprint(
        vp_path,
        [np.array([1.0, 0.0, 0.0, 0.0]), np.array([0.8, 0.6, 0.0, 0.0])],
        speaker="min",
        model_name="test.onnx",
        denoise_engine="gtcrn",
        hpf_enabled=True,
    )
    loaded = load_voiceprint(vp_path)
    assert loaded is not None
    assert loaded["speaker"] == "min"
    assert loaded["denoise_engine"] == "gtcrn"
    assert loaded["num_samples"] == 2
    assert np.isclose(np.linalg.norm(loaded["centroid"]), 1.0, atol=1e-4)


def test_loader_fail_open_on_missing_voiceprint_or_model(tmp_path):
    assert SpeakerVerifier.load(voiceprint_path=str(tmp_path / "missing.json")) is None

    vp_path = tmp_path / "owner.json"
    save_voiceprint(vp_path, [np.array([1.0, 0.0, 0.0, 0.0])])
    assert SpeakerVerifier.load(
        model_path=str(tmp_path / "missing.onnx"),
        voiceprint_path=str(vp_path),
    ) is None


def test_verify_accept_reject_short_bypass_and_error_bypass():
    centroid = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
    pcm = _pcm_seconds(2.0)

    # Khớp giọng -> accepted
    ok_backend = _StubBackend([0.9, 0.1, 0.0, 0.0])
    v_ok = SpeakerVerifier(ok_backend, centroid, threshold=0.55, min_speech_s=0.8)
    res_ok = v_ok.verify(pcm, speech_seconds=2.0, trailing_silence_s=0.5)
    assert res_ok.accepted is True
    assert res_ok.reason == "matched"
    assert res_ok.score is not None and res_ok.score > 0.9

    # Không khớp -> rejected
    bad_backend = _StubBackend([0.1, 0.99, 0.0, 0.0])
    v_bad = SpeakerVerifier(bad_backend, centroid, threshold=0.55, min_speech_s=0.8)
    res_bad = v_bad.verify(pcm, speech_seconds=2.0, trailing_silence_s=0.5)
    assert res_bad.accepted is False
    assert res_bad.reason == "rejected"
    assert res_bad.score is not None and res_bad.score < 0.2

    # Câu thực tế quá ngắn sau khi trừ trailing_silence -> too_short_bypass (không gọi backend)
    short_backend = _StubBackend([0.0, 1.0, 0.0, 0.0])
    v_short = SpeakerVerifier(short_backend, centroid, threshold=0.55, min_speech_s=0.8)
    res_short = v_short.verify(pcm, speech_seconds=2.0, trailing_silence_s=1.5)
    assert res_short.accepted is True
    assert res_short.reason == "too_short_bypass"
    assert short_backend.calls == 0

    # Lỗi runtime trong extractor -> fail-open error_bypass
    err_backend = _StubBackend([1.0, 0.0, 0.0, 0.0], fail=True)
    v_err = SpeakerVerifier(err_backend, centroid, threshold=0.55, min_speech_s=0.8)
    res_err = v_err.verify(pcm, speech_seconds=2.0, trailing_silence_s=0.0)
    assert res_err.accepted is True
    assert res_err.reason == "error_bypass"


def test_listen_voice_rejects_non_owner_without_calling_stt():
    pcm = _pcm_seconds(2.0)

    class _FakeRecorder:
        rate = 16000
        last_capture = CaptureInfo(
            speech_detected=True,
            speech_seconds=2.5,
            trailing_silence_seconds=1.0,
            pre_roll_seconds=0.35,
            ended_by_silence=True,
        )

        def listen_once(self):
            return pcm

        def reset(self):
            pass

    class _FakeRecognizer:
        engine = "google"
        last_result = SimpleNamespace(confidence=0.95, alternatives=("mở đèn",), engine="google")

        def __init__(self):
            self.called = 0

        def recognize_speech_from_data(self, _audio):
            self.called += 1
            return "mở đèn"

    class _FakeBus:
        def __init__(self):
            self.states = []
            self.debugs = []

        def emit(self, **kw):
            self.states.append(kw)

        def emit_debug(self, channel, message, payload=None, level="INFO"):
            self.debugs.append((channel, message, payload or {}, level))

    centroid = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)

    # 1. Rejected -> trả NO_INPUT, KHÔNG gọi STT
    rec = _FakeRecorder()
    rec.speaker_verifier = SpeakerVerifier(_StubBackend([0.0, 1.0, 0.0, 0.0]), centroid, threshold=0.55)
    stt = _FakeRecognizer()
    bus = _FakeBus()
    res = listen_voice(rec, stt, bus)
    assert res is NO_INPUT
    assert stt.called == 0
    assert any(d[2].get("event_code") == "speaker_rejected" for d in bus.debugs)

    # 2. Accepted -> gọi STT bình thường và ghi speaker_score
    rec2 = _FakeRecorder()
    rec2.speaker_verifier = SpeakerVerifier(_StubBackend([0.98, 0.2, 0.0, 0.0]), centroid, threshold=0.55)
    stt2 = _FakeRecognizer()
    bus2 = _FakeBus()
    res2 = listen_voice(rec2, stt2, bus2)
    assert str(res2) == "mở đèn"
    assert stt2.called == 1
    assert any(d[2].get("speaker_reason") == "matched" for d in bus2.debugs)


def test_real_sherpa_onnx_model_and_enroll_cli(tmp_path):
    backend = SpeakerEmbeddingBackend.load()
    if backend is None:
        pytest.skip("Chưa cài sherpa-onnx hoặc chưa tải model speaker verification")

    wav1 = tmp_path / "u1.wav"
    wav2 = tmp_path / "u2.wav"
    pcm1 = _pcm_seconds(2.0, freq=210.0)
    pcm2 = _pcm_seconds(2.0, freq=215.0)
    for path, data in ((wav1, pcm1), (wav2, pcm2)):
        with wave.open(str(path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(data)

    vp_out = tmp_path / "owner.json"
    repo_root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [
            sys.executable,
            str(repo_root / "scripts" / "enroll_speaker.py"),
            "--wavs", str(wav1), str(wav2),
            "--output", str(vp_out),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert vp_out.is_file()

    verifier = SpeakerVerifier.load(voiceprint_path=str(vp_out), threshold=0.55, min_speech_s=0.5)
    assert verifier is not None
    res = verifier.verify(pcm1, speech_seconds=2.0, trailing_silence_s=0.0)
    assert res.accepted is True
    assert res.score is not None and res.score > 0.85
