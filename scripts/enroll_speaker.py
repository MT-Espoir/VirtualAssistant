"""Đăng ký mẫu giọng nói (enroll voiceprint) cho Sherpa-ONNX Speaker Verification.

Thu 5-8 câu nói tự nhiên đi qua ĐÚNG pipeline thu âm hiện tại (mic hoặc ESP32 WebSocket
+ HighPassFilter + GTCRN + Silero VAD), trích xuất embedding và lưu centroid vào
`data/voiceprints/owner.json`.

Cách chạy:
    python scripts/enroll_speaker.py --samples 6
    python scripts/enroll_speaker.py --source websocket --samples 6
    python scripts/enroll_speaker.py --wavs sample1.wav sample2.wav sample3.wav
"""

import argparse
from pathlib import Path
import sys
import wave

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from utils.config import config                                     # noqa: E402
from voice.recorder import Recorder                                 # noqa: E402
from voice.speaker_verifier import (                                # noqa: E402
    SpeakerEmbeddingBackend,
    _l2_normalize,
    _trim_audio_for_embedding,
    resolve_voiceprint_path,
    save_voiceprint,
)

DEFAULT_PROMPTS = (
    "Chào trợ lý, hôm nay thời tiết thế nào?",
    "Mở nhạc nhẹ giúp mình và giảm âm lượng xuống năm mươi phần trăm.",
    "Nhắc mình uống nước sau ba mươi phút nữa nhé.",
    "Kiểm tra lịch hôm nay xem có cuộc họp nào không.",
    "Tắt đèn bàn và chuyển sang chế độ làm việc tập trung.",
    "Cảm ơn bạn nhiều, tạm dừng phát nhạc giúp mình nhé.",
)


def _read_wav_pcm16(path: Path) -> tuple[bytes, int]:
    with wave.open(str(path), "rb") as wf:
        if wf.getsampwidth() != 2 or wf.getnchannels() != 1:
            raise ValueError(f"{path}: cần WAV 16-bit mono (nhận {wf.getsampwidth()*8}-bit, {wf.getnchannels()} ch)")
        return wf.readframes(wf.getnframes()), wf.getframerate()


def _pairwise_consistency(embeddings: list[np.ndarray]) -> float:
    if len(embeddings) < 2:
        return 1.0
    sims = []
    for i in range(len(embeddings)):
        for j in range(i + 1, len(embeddings)):
            sims.append(float(np.dot(embeddings[i], embeddings[j])))
    return float(np.mean(sims))


def _enroll_from_wavs(wav_paths, backend, args):
    embeddings = []
    for raw_path in wav_paths:
        pcm, sr = _read_wav_pcm16(Path(raw_path))
        if sr != config.SAMPLE_RATE:
            raise ValueError(f"{raw_path}: cần sample rate {config.SAMPLE_RATE} Hz (nhận {sr} Hz)")
        samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        emb = backend.extract(samples, sample_rate=sr)
        embeddings.append(emb)
        print(f"  + Đã trích xuất: {raw_path} ({samples.size / sr:.2f}s)")
    return embeddings, "wav", False


def _enroll_live(backend, args):
    source_mode = (args.source or config.AUDIO_INPUT_SOURCE).lower()
    audio_source = None
    if source_mode == "websocket":
        from voice.ws_audio_source import WsAudioSource

        audio_source = WsAudioSource(
            host=config.WS_AUDIO_HOST,
            port=config.WS_AUDIO_PORT,
            path=config.WS_AUDIO_PATH,
            token=config.WS_AUDIO_TOKEN,
            sample_rate=config.SAMPLE_RATE,
            channels=config.CHANNELS,
            e2ee_key=getattr(config, "WS_AUDIO_E2EE_KEY", ""),
            e2ee_version=getattr(config, "WS_AUDIO_E2EE_VERSION", 1),
        )
        audio_source.start()
        print(
            f"Đang chờ ESP32 kết nối tới ws://{audio_source.host}:{audio_source.port}{audio_source.path}..."
        )

    recorder = Recorder(
        channels=config.CHANNELS,
        rate=config.SAMPLE_RATE,
        chunk=config.CHUNK_SIZE,
        speech_threshold_ratio=config.SPEECH_THRESHOLD_RATIO,
        silence_duration=config.SILENCE_DURATION,
        max_utterance_s=config.MAX_UTTERANCE_SECONDS,
        speech_start_timeout_s=config.SPEECH_START_TIMEOUT_SECONDS,
        pre_roll_s=config.SPEECH_PRE_ROLL_SECONDS,
        audio_source=audio_source,
        vad_engine=config.VAD_ENGINE,
        vad_threshold=config.VAD_THRESHOLD,
        vad_model_path=config.VAD_MODEL_PATH,
        hpf_enabled=config.AUDIO_HPF_ENABLED,
        hpf_cutoff_hz=config.AUDIO_HPF_CUTOFF_HZ,
        denoise_engine=config.DENOISE_ENGINE,
        denoise_model_path=config.DENOISE_MODEL_PATH,
        denoise_for_stt=config.DENOISE_FOR_STT,
    )
    print(
        f"Pipeline thu mẫu: source={source_mode}, hpf={recorder.hpf_enabled}, "
        f"denoise={recorder.denoise_engine}, vad={recorder.vad_engine}"
    )

    embeddings = []
    target_count = max(1, int(args.samples))
    try:
        while len(embeddings) < target_count:
            idx = len(embeddings) + 1
            prompt = DEFAULT_PROMPTS[(idx - 1) % len(DEFAULT_PROMPTS)]
            print(f"\n[{idx}/{target_count}] Hãy đọc câu mẫu (hoặc nói tự nhiên ~3-5 giây):")
            print(f"    \"{prompt}\"")
            input("Nhấn Enter rồi bắt đầu nói...")
            recorder.discard_buffered(0.5)
            audio = recorder.listen_once()
            cap = recorder.last_capture
            recorder.reset()
            if not audio:
                print("  ! Không nghe thấy giọng nói, thử lại nhé.")
                continue
            active_s = max(0.0, cap.speech_seconds - cap.trailing_silence_seconds)
            if active_s < 1.2:
                print(f"  ! Câu vừa rồi hơi ngắn ({active_s:.2f}s < 1.2s), hãy nói dài hơn một chút.")
                continue
            samples = _trim_audio_for_embedding(
                audio,
                config.SAMPLE_RATE,
                trailing_silence_s=cap.trailing_silence_seconds,
                pre_roll_s=cap.pre_roll_seconds,
            )
            emb = backend.extract(samples, sample_rate=config.SAMPLE_RATE)
            if embeddings:
                mean_emb = _l2_normalize(np.mean(np.stack(embeddings, axis=0), axis=0))
                sim = float(np.dot(emb, mean_emb))
                print(f"  + Đã thu mẫu {idx} ({active_s:.2f}s, độ nhất quán tạm thời: {sim:.3f})")
            else:
                print(f"  + Đã thu mẫu {idx} ({active_s:.2f}s)")
            embeddings.append(emb)
    finally:
        recorder.close()
    return embeddings, recorder.denoise_engine, recorder.hpf_enabled


def main():
    parser = argparse.ArgumentParser(description="Đăng ký giọng nói chủ máy cho Sherpa-ONNX Speaker Verification")
    parser.add_argument("--speaker", default="owner", help="Tên định danh người nói (mặc định: owner)")
    parser.add_argument("--samples", type=int, default=6, help="Số câu mẫu cần thu (khuyến nghị 5-8)")
    parser.add_argument("--source", choices=("mic", "websocket"), default="", help="Ghi đè AUDIO_INPUT_SOURCE")
    parser.add_argument("--model", default="", help="Đường dẫn model ONNX (mặc định lấy từ config)")
    parser.add_argument("--output", default="", help="File voiceprint đầu ra (mặc định: SPEAKER_VOICEPRINT_PATH)")
    parser.add_argument("--wavs", nargs="*", help="Đăng ký trực tiếp từ danh sách file WAV 16 kHz mono")
    args = parser.parse_args()

    model_path = args.model or getattr(config, "SPEAKER_VERIFY_MODEL_PATH", "")
    backend = SpeakerEmbeddingBackend.load(model_path=model_path)
    if backend is None:
        print("Lỗi: không nạp được Sherpa-ONNX Speaker Verification model.")
        sys.exit(1)

    if args.wavs:
        embeddings, denoise_engine, hpf_enabled = _enroll_from_wavs(args.wavs, backend, args)
    else:
        embeddings, denoise_engine, hpf_enabled = _enroll_live(backend, args)

    consistency = _pairwise_consistency(embeddings)
    out_path = resolve_voiceprint_path(args.output or getattr(config, "SPEAKER_VOICEPRINT_PATH", "data/voiceprints/owner.json"))
    saved = save_voiceprint(
        out_path,
        embeddings,
        speaker=args.speaker,
        model_name=Path(backend.model_path).name,
        sample_rate=config.SAMPLE_RATE,
        denoise_engine=denoise_engine,
        hpf_enabled=hpf_enabled,
    )
    print(f"\nĐã lưu voiceprint tại: {saved}")
    print(f"Số mẫu: {len(embeddings)} | Độ nhất quán trung bình giữa các mẫu: {consistency:.3f}")
    if consistency < 0.60:
        print("Cảnh báo: Độ nhất quán hơi thấp — nên thu lại trong lúc ít tiếng người lạ lọt vào.")
    print("Để bật xác thực người nói, thêm vào .env: SPEAKER_VERIFY_ENABLED=true")


if __name__ == "__main__":
    main()
