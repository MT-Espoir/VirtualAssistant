"""Integration & unit tests cho đầu nhận WebSocket audio (ESP32 + INMP441)."""

import asyncio
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

websockets = pytest.importorskip("websockets", reason="Thiếu websockets")
from websockets.asyncio.client import connect           # noqa: E402
from websockets.exceptions import ConnectionClosed      # noqa: E402

from voice.recorder import Recorder                     # noqa: E402
from voice.recovery import make_voice_input             # noqa: E402
from voice.ws_audio_source import WsAudioSource         # noqa: E402


def _run_async(coro):
    return asyncio.run(coro)


def _tone_pcm(amplitude=5000, samples=1024, freq=440.0, rate=16000):
    t = np.arange(samples, dtype=np.float32) / rate
    wave = (amplitude * np.sin(2.0 * np.pi * freq * t)).astype(np.int16)
    return wave.tobytes()


def test_ws_audio_receives_raw_pcm_and_preserves_alignment():
    src = WsAudioSource(host="127.0.0.1", port=0, path="/ws/audio")
    src.start()
    try:
        stream = src.open(channels=1, rate=16000, input=True, frames_per_buffer=512)
        payload = _tone_pcm(amplitude=4000, samples=1024)

        async def _send():
            async with connect(f"ws://127.0.0.1:{src.port}/ws/audio") as ws:
                # Chia lẻ byte cố tình để kiểm tra căn chỉnh int16.
                await ws.send(payload[:513])
                await ws.send(payload[513:])
                await asyncio.sleep(0.05)

        _run_async(_send())
        assert stream.get_read_available() == 1024
        got = stream.read(512) + stream.read(512)
        assert got == payload
        stream.close()
    finally:
        src.stop()


def test_ws_audio_token_and_path_validation():
    src = WsAudioSource(host="127.0.0.1", port=0, path="/ws/audio", token="secret123")
    src.start()
    try:
        async def _check_reject(uri):
            async with connect(uri) as ws:
                with pytest.raises(ConnectionClosed) as exc_info:
                    await ws.recv()
                assert exc_info.value.rcvd.code == 1008

        _run_async(_check_reject(f"ws://127.0.0.1:{src.port}/wrong"))
        _run_async(_check_reject(f"ws://127.0.0.1:{src.port}/ws/audio?token=bad"))

        sample = _tone_pcm(amplitude=3000, samples=512)

        async def _check_accept_query():
            async with connect(f"ws://127.0.0.1:{src.port}/ws/audio?token=secret123") as ws:
                await ws.send(sample)
                await asyncio.sleep(0.05)

        _run_async(_check_accept_query())
        stream = src.open(channels=1, rate=16000)
        assert stream.read(512) == sample

        async def _check_accept_header():
            async with connect(
                f"ws://127.0.0.1:{src.port}/ws/audio",
                additional_headers={"Authorization": "Bearer secret123"},
            ) as ws:
                await ws.send(sample)
                await asyncio.sleep(0.05)

        _run_async(_check_accept_header())
        assert stream.read(512) == sample
        stream.close()
    finally:
        src.stop()


def test_ws_audio_ring_buffer_drops_oldest_on_overflow():
    # max_buffer_seconds=0.1 @16kHz int16 = 3200 bytes (min floor 1024 bytes)
    src = WsAudioSource(host="127.0.0.1", port=0, max_buffer_seconds=0.1)
    src.start()
    try:
        old_chunk = _tone_pcm(amplitude=1000, samples=1600)   # 3200 bytes
        new_chunk = _tone_pcm(amplitude=9000, samples=1600)   # 3200 bytes

        async def _send():
            async with connect(f"ws://127.0.0.1:{src.port}/ws/audio") as ws:
                await ws.send(old_chunk)
                await ws.send(new_chunk)
                await asyncio.sleep(0.05)

        _run_async(_send())
        assert src.stats["bytes_dropped"] >= len(old_chunk)
        stream = src.open(channels=1, rate=16000)
        assert stream.read(1600) == new_chunk
        stream.close()
    finally:
        src.stop()


def test_ws_audio_offline_recorder_does_not_hang_and_captures_when_esp32_streams():
    src = WsAudioSource(host="127.0.0.1", port=0, read_timeout_s=0.2)
    src.start()
    rec = None
    try:
        # ESP32 chưa kết nối: calibrate_noise vẫn hoàn tất nhanh, không bị treo.
        t0 = time.monotonic()
        rec = Recorder(
            channels=1, rate=16000, chunk=512,
            calibration_duration=0.1,
            silence_duration=0.25,
            speech_start_timeout_s=2.0,
            max_utterance_s=2.0,
            pre_roll_s=0.064,
            audio_source=src,
            vad_engine="rms",
        )
        assert time.monotonic() - t0 < 1.5

        speech = _tone_pcm(amplitude=6000, samples=512)
        silence = np.zeros(512, dtype=np.int16).tobytes()

        def _esp32_sender():
            async def _stream():
                await asyncio.sleep(0.05)
                async with connect(f"ws://127.0.0.1:{src.port}/ws/audio") as ws:
                    for _ in range(6):
                        await ws.send(speech)
                        await asyncio.sleep(0.015)
                    for _ in range(12):
                        await ws.send(silence)
                        await asyncio.sleep(0.015)
            _run_async(_stream())

        sender = threading.Thread(target=_esp32_sender, daemon=True)
        sender.start()
        audio = rec.listen_once()
        sender.join(timeout=3.0)

        assert audio is not None
        assert rec.last_capture.speech_detected is True
        assert rec.last_capture.ended_by_silence is True
        assert len(audio) >= len(speech) * 6
    finally:
        if rec is not None:
            rec.close()
        else:
            src.stop()


def test_make_voice_input_wires_websocket_source():
    cfg = SimpleNamespace(
        INPUT_MODE="voice",
        AUDIO_INPUT_SOURCE="websocket",
        WS_AUDIO_HOST="127.0.0.1",
        WS_AUDIO_PORT=0,
        WS_AUDIO_PATH="/ws/audio",
        WS_AUDIO_TOKEN="",
        CHANNELS=1,
        SAMPLE_RATE=16000,
        CHUNK_SIZE=1024,
        SPEECH_THRESHOLD_RATIO=1.2,
        SILENCE_DURATION=1.5,
        MAX_UTTERANCE_SECONDS=15.0,
        SPEECH_START_TIMEOUT_SECONDS=15.0,
        SPEECH_PRE_ROLL_SECONDS=0.35,
        VAD_ENGINE="rms",
        VAD_THRESHOLD=0.5,
        VAD_MODEL_PATH="",
        STT_LANGUAGE="vi-VN",
        STT_ENGINE="google",
    )
    pair = make_voice_input(cfg)
    assert pair is not None
    recorder, _ = pair
    try:
        assert isinstance(recorder.audio, WsAudioSource)
        assert recorder.audio.port > 0
    finally:
        recorder.close()
        assert recorder.audio.is_stopped
