"""Silero VAD: nạp được, im lặng/tiếng ồn không phải giọng nói, và lùi về RMS khi thiếu model."""

import sys
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

pytest.importorskip("pyaudio", reason="Thiếu pyaudio")

from voice.recorder import Recorder                     # noqa: E402
from voice.silero_vad import SileroVAD                  # noqa: E402


def _recorder(**kw):
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Recorder, "calibrate_noise", lambda self, force=False: None)
        mp.setattr("pyaudio.PyAudio", MagicMock())
        return Recorder(rate=16000, chunk=1024, **kw)


def test_missing_model_falls_back_to_rms():
    assert SileroVAD.load(16000, model_path="khong_ton_tai.onnx") is None
    rec = _recorder(vad_engine="silero", vad_model_path="khong_ton_tai.onnx")
    assert rec.vad is None and rec.vad_engine == "rms"


def test_unsupported_rate_falls_back_to_rms():
    assert SileroVAD.load(44100) is None


def test_rms_is_default_for_direct_recorder():
    assert _recorder().vad_engine == "rms"


def test_silero_rejects_silence_and_white_noise():
    vad = SileroVAD.load(16000)
    if vad is None:
        pytest.skip("Chưa cài silero-vad/onnxruntime")
    silence = np.zeros(1024, dtype=np.int16).tobytes()
    assert vad.probability(silence) < 0.5
    rng = np.random.default_rng(0)
    noise = (rng.normal(0, 3000, 4096)).astype(np.int16).tobytes()
    vad.reset()
    assert vad.probability(noise) < 0.5


def test_odd_chunk_sizes_are_buffered():
    vad = SileroVAD.load(16000)
    if vad is None:
        pytest.skip("Chưa cài silero-vad/onnxruntime")
    for _ in range(10):
        assert 0.0 <= vad.probability(np.zeros(160, dtype=np.int16).tobytes()) <= 1.0
