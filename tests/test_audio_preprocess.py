"""Unit & integration tests cho HighPassFilter (HPF) và GTCRN 16 kHz denoiser."""

import sys
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from voice.audio_filters import HighPassFilter          # noqa: E402
from voice.denoiser import GTCRNDenoiser                # noqa: E402
from voice.recorder import Recorder                     # noqa: E402


def _sine(freq, samples=16000, amp=4000.0, dc=0.0, rate=16000):
    t = np.arange(samples, dtype=np.float32) / float(rate)
    sig = dc + amp * np.sin(2.0 * np.pi * freq * t)
    return np.clip(np.rint(sig), -32768.0, 32767.0).astype(np.int16).tobytes()


def _recorder(**kw):
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Recorder, "calibrate_noise", lambda self, force=False: None)
        mp.setattr("pyaudio.PyAudio", MagicMock())
        return Recorder(rate=16000, chunk=1024, **kw)


# --------------------------- HighPassFilter --------------------------- #

def test_hpf_removes_dc_and_50hz_but_keeps_1khz():
    hpf = HighPassFilter(cutoff_hz=90.0, sample_rate=16000)
    low_pcm = _sine(50.0, samples=16000, amp=4000.0, dc=5000.0)
    low_out = np.frombuffer(hpf.process(low_pcm), dtype=np.int16)[4000:].astype(np.float32)
    assert abs(float(np.mean(low_out))) < 30.0
    assert float(np.sqrt(np.mean(low_out ** 2))) < 1100.0

    hpf.reset()
    hi_pcm = _sine(1000.0, samples=16000, amp=4000.0, dc=0.0)
    hi_in = np.frombuffer(hi_pcm, dtype=np.int16)[4000:].astype(np.float32)
    hi_out = np.frombuffer(hpf.process(hi_pcm), dtype=np.int16)[4000:].astype(np.float32)
    in_rms = float(np.sqrt(np.mean(hi_in ** 2)))
    out_rms = float(np.sqrt(np.mean(hi_out ** 2)))
    assert abs(out_rms - in_rms) / in_rms < 0.02


def test_hpf_streaming_chunks_match_oneshot():
    pcm = _sine(300.0, samples=4096, amp=6000.0, dc=1500.0)
    oneshot = HighPassFilter(90.0, 16000).process(pcm)

    hpf = HighPassFilter(90.0, 16000)
    chunked = b"".join(hpf.process(pcm[i : i + 1024]) for i in range(0, len(pcm), 1024))
    assert chunked == oneshot


def test_hpf_rejects_invalid_cutoff():
    with pytest.raises(ValueError):
        HighPassFilter(cutoff_hz=0.0, sample_rate=16000)
    with pytest.raises(ValueError):
        HighPassFilter(cutoff_hz=8000.0, sample_rate=16000)


# --------------------------- GTCRNDenoiser --------------------------- #

def test_gtcrn_missing_model_and_unsupported_rate_fallback():
    assert GTCRNDenoiser.load(16000, model_path="khong_ton_tai.onnx") is None
    assert GTCRNDenoiser.load(44100) is None
    rec = _recorder(denoise_engine="gtcrn", denoise_model_path="khong_ton_tai.onnx")
    assert rec.denoiser is None
    assert rec.denoise_engine == "none"


def test_gtcrn_suppresses_white_noise_and_handles_aligned_and_odd_chunks():
    dn = GTCRNDenoiser.load(16000)
    if dn is None:
        pytest.skip("Chưa tải src/models/audio/gtcrn_simple.onnx")

    rng = np.random.default_rng(7)
    noise = np.clip(rng.normal(0.0, 2500.0, 16384), -32768, 32767).astype(np.int16).tobytes()

    chunks_1024 = [dn.process(noise[i : i + 2048]) for i in range(0, len(noise), 2048)]
    assert all(len(c) == 2048 for c in chunks_1024)
    out = np.frombuffer(b"".join(chunks_1024), dtype=np.int16)[4000:].astype(np.float32)
    in_ref = np.frombuffer(noise, dtype=np.int16)[4000:].astype(np.float32)
    in_rms = float(np.sqrt(np.mean(in_ref ** 2)))
    out_rms = float(np.sqrt(np.mean(out ** 2)))
    assert out_rms < in_rms * 0.2   # giảm tối thiểu ~14 dB với nhiễu trắng

    # Reset phải cho kết quả lặp lại hoàn toàn nhất quán.
    dn.reset()
    again = b"".join(dn.process(noise[i : i + 2048]) for i in range(0, len(noise), 2048))
    assert again == b"".join(chunks_1024)

    # Chunk kích thước lẻ (160 mẫu = 320 bytes) vẫn trả đúng chiều dài.
    dn.reset()
    for i in range(0, 320 * 12, 320):
        piece = dn.process(noise[i : i + 320])
        assert len(piece) == 320


# --------------------------- Recorder integration --------------------------- #

class _FakeStream:
    def __init__(self, chunks):
        self._chunks = list(chunks)
        self._idx = 0

    def read(self, _n, exception_on_overflow=False):  # noqa: ARG002
        if self._idx < len(self._chunks):
            out = self._chunks[self._idx]
            self._idx += 1
            return out
        return b"\x00\x00" * 1024

    def close(self):
        pass


def test_recorder_denoise_for_stt_switch_and_runtime_fallback():
    tone = _sine(600.0, samples=1024, amp=7000.0)
    silence = b"\x00\x00" * 1024
    marker = _sine(1200.0, samples=1024, amp=7000.0)

    class _StubDenoiser:
        def __init__(self, out_chunk):
            self.out_chunk = out_chunk
            self.resets = 0

        def reset(self):
            self.resets += 1

        def process(self, _pcm):
            return self.out_chunk

    # denoise_for_stt=False: VAD dùng output của denoiser, nhưng frame thu giữ lại audio gốc (hoặc HPF).
    rec = _recorder(silence_duration=0.15, speech_start_timeout_s=0.5, pre_roll_s=0.0)
    rec.silence_threshold = 500
    rec.denoiser = _StubDenoiser(marker)
    rec.denoise_engine = "gtcrn"
    rec.denoise_for_stt = False
    rec.stream = _FakeStream([tone, tone, silence, silence, silence, silence])
    # Khi hết speech, stub trả silence cho 4 chunk cuối để kết thúc.
    seq = [marker, marker, silence, silence, silence, silence]
    it = iter(seq)
    rec.denoiser.process = lambda _pcm: next(it, silence)

    audio = rec.listen_once()
    assert audio is not None
    assert rec.last_capture.denoise_engine == "gtcrn"
    assert audio[: len(tone)] == tone

    # Runtime error trong denoiser -> tự động fallback về "none" không crash.
    rec2 = _recorder(silence_duration=0.15, speech_start_timeout_s=0.5, pre_roll_s=0.0)
    rec2.silence_threshold = 500

    class _BrokenDenoiser:
        def reset(self):
            pass

        def process(self, _pcm):
            raise RuntimeError("boom")

    rec2.denoiser = _BrokenDenoiser()
    rec2.denoise_engine = "gtcrn"
    rec2.stream = _FakeStream([tone, tone, silence, silence, silence, silence])
    audio2 = rec2.listen_once()
    assert audio2 is not None
    assert rec2.denoiser is None
    assert rec2.denoise_engine == "none"
    assert rec2.last_capture.denoise_engine == "none"


def test_recorder_full_hpf_gtcrn_silero_rejects_noise():
    if GTCRNDenoiser.load(16000) is None:
        pytest.skip("Chưa tải src/models/audio/gtcrn_simple.onnx")
    rec = _recorder(
        hpf_enabled=True,
        hpf_cutoff_hz=90.0,
        denoise_engine="gtcrn",
        vad_engine="silero",
        silence_duration=0.2,
        speech_start_timeout_s=0.35,
    )
    assert rec.hpf_enabled is True
    assert rec.denoise_engine == "gtcrn"
    rng = np.random.default_rng(123)
    # Nhiễu trắng kèm DC offset + 50 Hz hum (mô phỏng INMP441 trong phòng ồn)
    t = np.arange(1024, dtype=np.float32) / 16000.0
    hum = 3000.0 + 3000.0 * np.sin(2.0 * np.pi * 50.0 * t)
    chunks = [
        np.clip(hum + rng.normal(0.0, 2000.0, 1024), -32768, 32767).astype(np.int16).tobytes()
        for _ in range(8)
    ]
    rec.stream = _FakeStream(chunks)
    audio = rec.listen_once()
    assert audio is None
    assert rec.last_capture.speech_detected is False
    assert rec.last_capture.hpf_enabled is True
    assert rec.last_capture.denoise_engine == "gtcrn"
