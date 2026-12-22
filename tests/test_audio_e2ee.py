"""Unit & integration tests cho AES-256-GCM Audio E2EE tương thích firmware ESP32."""

import asyncio
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

pytest.importorskip("cryptography", reason="Thiếu cryptography")
pytest.importorskip("websockets", reason="Thiếu websockets")

from cryptography.hazmat.primitives.ciphers.aead import AESGCM      # noqa: E402
from websockets.asyncio.client import connect                       # noqa: E402
from websockets.exceptions import ConnectionClosed                  # noqa: E402

from voice.audio_e2ee import (                                      # noqa: E402
    HEADER_SIZE,
    OVERHEAD,
    AudioE2ee,
    AudioE2eeError,
    parse_e2ee_key,
)
from voice.ws_audio_source import WsAudioSource                     # noqa: E402

KEY_BYTES = bytes(range(1, 33))
KEY_HEX = KEY_BYTES.hex()


def _pcm(samples=512):
    t = np.arange(samples, dtype=np.float32) / 16000.0
    return (4500.0 * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.int16).tobytes()


def test_parse_e2ee_key_formats_and_validation():
    assert parse_e2ee_key(KEY_BYTES) == KEY_BYTES
    assert parse_e2ee_key(KEY_HEX) == KEY_BYTES
    assert parse_e2ee_key("0x" + KEY_HEX) == KEY_BYTES
    c_array = "{ " + ", ".join(f"0x{b:02x}" for b in KEY_BYTES) + " }"
    assert parse_e2ee_key(c_array) == KEY_BYTES
    colon_hex = ":".join(f"{b:02x}" for b in KEY_BYTES)
    assert parse_e2ee_key(colon_hex) == KEY_BYTES

    with pytest.raises(AudioE2eeError, match="1 dòng"):
        parse_e2ee_key("{")
    with pytest.raises(AudioE2eeError):
        parse_e2ee_key("00" * 32)
    with pytest.raises(AudioE2eeError):
        parse_e2ee_key(bytes(32))
    with pytest.raises(AudioE2eeError):
        parse_e2ee_key("01" * 16)
    with pytest.raises(AudioE2eeError):
        parse_e2ee_key("not-hex")


def test_esp32_wire_layout_aad_and_tamper_rejection():
    e2ee = AudioE2ee(KEY_HEX, version=1)
    pcm = _pcm(512)
    nonce = bytes(range(100, 112))

    # Mô phỏng chính xác mbedtls_gcm_crypt_and_tag bên ESP32:
    # packet = [version(1)] || [nonce(12)] || [ciphertext(N)] || [tag(16)], AAD = packet[:13]
    header = bytes([1]) + nonce
    expected_ct_tag = AESGCM(KEY_BYTES).encrypt(nonce, pcm, header)
    esp32_packet = header + expected_ct_tag

    assert len(esp32_packet) == len(pcm) + OVERHEAD
    assert e2ee.encrypt(pcm, nonce=nonce) == esp32_packet
    assert e2ee.decrypt(esp32_packet) == pcm

    # Sửa bất kỳ byte nào trong version, nonce (AAD), ciphertext hoặc tag đều phải lỗi.
    for pos in (0, 1, 6, HEADER_SIZE, HEADER_SIZE + 10, len(esp32_packet) - 1):
        tampered = bytearray(esp32_packet)
        tampered[pos] ^= 0x01
        with pytest.raises(AudioE2eeError):
            e2ee.decrypt(bytes(tampered))

    # Gói rỗng plaintext (chỉ có header + tag = 29 bytes) phải bị từ chối.
    with pytest.raises(AudioE2eeError):
        e2ee.decrypt(esp32_packet[:OVERHEAD])

    # Sai version mong đợi phải bị từ chối.
    with pytest.raises(AudioE2eeError):
        AudioE2ee(KEY_HEX, version=2).decrypt(esp32_packet)


def test_ws_audio_source_decrypts_esp32_e2ee_stream():
    e2ee = AudioE2ee(KEY_HEX, version=1)
    src = WsAudioSource(host="127.0.0.1", port=0, path="/ws/audio", e2ee_key=KEY_HEX)
    src.start()
    try:
        assert src.stats["e2ee_enabled"] is True
        p1 = _pcm(512)
        p2 = _pcm(512)

        async def _send():
            async with connect(f"ws://127.0.0.1:{src.port}/ws/audio") as ws:
                await ws.send(e2ee.encrypt(p1))
                await ws.send(e2ee.encrypt(p2))
                await asyncio.sleep(0.05)

        asyncio.run(_send())
        stream = src.open(channels=1, rate=16000)
        assert stream.read(512) == p1
        assert stream.read(512) == p2
        assert src.stats["decrypt_errors"] == 0
        stream.close()
    finally:
        src.stop()


def test_ws_audio_source_rejects_unencrypted_or_tampered_frames_and_closes():
    src = WsAudioSource(
        host="127.0.0.1",
        port=0,
        path="/ws/audio",
        e2ee_key=KEY_HEX,
        max_consecutive_decrypt_errors=3,
    )
    src.start()
    try:
        raw_pcm = _pcm(512)

        async def _send_bad():
            async with connect(f"ws://127.0.0.1:{src.port}/ws/audio") as ws:
                for _ in range(3):
                    await ws.send(raw_pcm)
                with pytest.raises(ConnectionClosed) as exc_info:
                    await ws.recv()
                assert exc_info.value.rcvd.code == 1008

        asyncio.run(_send_bad())
        assert src.stats["decrypt_errors"] == 3
        assert src.stats["bytes_received"] == 0
    finally:
        src.stop()


def test_ws_audio_source_fails_closed_on_all_zero_key():
    with pytest.raises(AudioE2eeError):
        WsAudioSource(host="127.0.0.1", port=0, e2ee_key="00" * 32)
