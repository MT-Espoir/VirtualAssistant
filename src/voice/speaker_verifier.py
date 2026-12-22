"""Xác thực người nói (Speaker Verification) bằng Sherpa-ONNX.

Đặt sau Silero VAD và trước STT để từ chối tiếng TV, lời thoại phim, karaoke
hoặc giọng người khác trước khi gọi Google/Whisper STT.

- Trích xuất vector đặc trưng giọng nói (embedding) bằng `sherpa_onnx.SpeakerEmbeddingExtractor`
  trên audio 16 kHz (đã cắt phần im lặng đuôi để không làm loãng embedding).
- So khớp cosine similarity với voiceprint (centroid L2-normalized) đã đăng ký qua
  `scripts/enroll_speaker.py`.
- Fail-safe: thiếu `sherpa-onnx`, thiếu model hoặc chưa đăng ký giọng thì `load()`
  trả `None` kèm log cảnh báo để không khóa chết trợ lý.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Optional, Sequence

import numpy as np

from utils.logger import get_logger

logger = get_logger(__name__)

_DEFAULT_MODEL_NAMES = (
    "wespeaker_en_voxceleb_resnet34_LM.onnx",
    "3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx",
    "3dspeaker_eres2net_sv_en_voxceleb_16k.onnx",
)


@dataclass(frozen=True)
class VerifyResult:
    accepted: bool
    score: Optional[float]
    threshold: float
    reason: str
    duration_s: float


def _l2_normalize(vec: np.ndarray) -> np.ndarray:
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(arr))
    if norm <= 1e-12:
        return np.zeros_like(arr)
    return arr / norm


def _default_model_candidates():
    src_root = Path(__file__).resolve().parents[1]
    repo_root = src_root.parent
    candidates = []
    for name in _DEFAULT_MODEL_NAMES:
        candidates.append(src_root / "models" / "audio" / name)
        candidates.append(repo_root / "src" / "models" / "audio" / name)
    return tuple(candidates)


def find_speaker_model(model_path: str = "") -> Optional[str]:
    """Tìm file model ONNX cho Speaker Verification."""
    if model_path:
        return str(model_path) if os.path.isfile(model_path) else None
    for candidate in _default_model_candidates():
        if candidate.is_file():
            return str(candidate)
    return None


def resolve_voiceprint_path(voiceprint_path: str = "data/voiceprints/owner.json") -> Path:
    path = Path(voiceprint_path or "data/voiceprints/owner.json")
    if path.is_absolute():
        return path
    repo_root = Path(__file__).resolve().parents[2]
    return repo_root / path


def save_voiceprint(
    path,
    embeddings: Sequence[np.ndarray],
    *,
    speaker: str = "owner",
    model_name: str = "",
    sample_rate: int = 16000,
    denoise_engine: str = "none",
    hpf_enabled: bool = False,
) -> Path:
    """Tính centroid L2-normalized từ các mẫu giọng đã thu và lưu ra JSON."""
    normed = [_l2_normalize(e) for e in embeddings]
    if not normed:
        raise ValueError("Cần ít nhất 1 vector embedding để lưu voiceprint.")
    dim = int(normed[0].size)
    if any(int(e.size) != dim for e in normed):
        raise ValueError("Các vector embedding không cùng kích thước.")
    centroid = _l2_normalize(np.mean(np.stack(normed, axis=0), axis=0))

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "speaker": str(speaker or "owner"),
        "model": str(model_name or ""),
        "sample_rate": int(sample_rate),
        "denoise_engine": str(denoise_engine or "none"),
        "hpf_enabled": bool(hpf_enabled),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "dim": dim,
        "num_samples": len(normed),
        "centroid": [round(float(x), 6) for x in centroid.tolist()],
        "embeddings": [[round(float(x), 6) for x in e.tolist()] for e in normed],
    }
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


def load_voiceprint(path) -> Optional[dict]:
    """Đọc file voiceprint JSON. Trả về None nếu không tồn tại hoặc hỏng định dạng."""
    target = Path(path)
    if not target.is_file():
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        centroid = _l2_normalize(np.asarray(data["centroid"], dtype=np.float32))
        if centroid.size == 0 or float(np.linalg.norm(centroid)) <= 1e-6:
            return None
        data["centroid"] = centroid
        return data
    except Exception as exc:
        logger.warning("Không đọc được file voiceprint %s: %s", target, exc)
        return None


def _trim_audio_for_embedding(
    pcm_bytes: bytes,
    sample_rate: int,
    *,
    trailing_silence_s: float = 0.0,
    pre_roll_s: float = 0.0,
) -> np.ndarray:
    """Chuyển PCM int16 sang float32 [-1, 1] và cắt bớt khoảng im lặng đầu/đuôi."""
    samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
    if samples.size == 0:
        return samples
    # Giữ lại lề an toàn 0.15s để không cắt vào phụ âm đầu/cuối.
    lead_cut = int(max(0.0, float(pre_roll_s) - 0.15) * sample_rate)
    tail_cut = int(max(0.0, float(trailing_silence_s) - 0.15) * sample_rate)
    start = min(lead_cut, max(0, samples.size - 1))
    end = max(start + 1, samples.size - tail_cut) if tail_cut > 0 else samples.size
    trimmed = samples[start:end]
    return trimmed if trimmed.size >= int(0.2 * sample_rate) else samples


class SpeakerEmbeddingBackend:
    """Wrapper mỏng cho `sherpa_onnx.SpeakerEmbeddingExtractor`."""

    def __init__(self, extractor, model_path: str = ""):
        self._extractor = extractor
        self.model_path = str(model_path or "")
        self.dim = int(getattr(extractor, "dim", 0))

    @classmethod
    def load(cls, model_path: str = "", num_threads: int = 2) -> Optional["SpeakerEmbeddingBackend"]:
        resolved = find_speaker_model(model_path)
        if not resolved:
            logger.warning(
                "Không thấy model Speaker Verification (src/models/audio/wespeaker_*.onnx hoặc "
                "SPEAKER_VERIFY_MODEL_PATH) — tạm tắt xác thực người nói."
            )
            return None
        try:
            import sherpa_onnx

            cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                model=resolved,
                num_threads=max(1, int(num_threads)),
                provider="cpu",
            )
            extractor = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
            return cls(extractor, model_path=resolved)
        except ImportError:
            logger.warning(
                "Chưa cài 'sherpa-onnx' (pip install sherpa-onnx) — tạm tắt xác thực người nói."
            )
            return None
        except Exception as exc:
            logger.warning("Không nạp được Sherpa-ONNX Speaker Verification (%s) — tạm tắt.", exc)
            return None

    def extract(self, samples: np.ndarray, sample_rate: int = 16000) -> np.ndarray:
        stream = self._extractor.create_stream()
        stream.accept_waveform(int(sample_rate), np.asarray(samples, dtype=np.float32))
        stream.input_finished()
        if not self._extractor.is_ready(stream):
            raise ValueError("Audio quá ngắn để trích xuất speaker embedding.")
        return _l2_normalize(np.asarray(self._extractor.compute(stream), dtype=np.float32))


class SpeakerVerifier:
    """Xác thực một lượt nói PCM có khớp voiceprint của chủ máy hay không."""

    def __init__(
        self,
        backend: SpeakerEmbeddingBackend,
        centroid: np.ndarray,
        *,
        threshold: float = 0.55,
        min_speech_s: float = 0.8,
        speaker: str = "owner",
        sample_rate: int = 16000,
    ):
        self._backend = backend
        self.centroid = _l2_normalize(centroid)
        self.threshold = float(threshold)
        self.min_speech_s = max(0.0, float(min_speech_s))
        self.speaker = str(speaker or "owner")
        self.sample_rate = int(sample_rate)

    @classmethod
    def load(
        cls,
        *,
        model_path: str = "",
        voiceprint_path: str = "data/voiceprints/owner.json",
        threshold: float = 0.55,
        min_speech_s: float = 0.8,
        sample_rate: int = 16000,
        num_threads: int = 2,
    ) -> Optional["SpeakerVerifier"]:
        vp_file = resolve_voiceprint_path(voiceprint_path)
        vp = load_voiceprint(vp_file)
        if vp is None:
            logger.warning(
                "Chưa có voiceprint hợp lệ tại %s — chạy `python scripts/enroll_speaker.py` để "
                "đăng ký giọng nói. Tạm tắt xác thực người nói.",
                vp_file,
            )
            return None

        backend = SpeakerEmbeddingBackend.load(model_path=model_path, num_threads=num_threads)
        if backend is None:
            return None

        centroid = vp["centroid"]
        if backend.dim and int(centroid.size) != backend.dim:
            logger.warning(
                "Voiceprint (%d chiều) không khớp model hiện tại (%d chiều) — cần chạy lại "
                "`scripts/enroll_speaker.py`. Tạm tắt xác thực người nói.",
                int(centroid.size),
                backend.dim,
            )
            return None

        logger.info(
            "Speaker Verification sẵn sàng (speaker=%s, threshold=%.2f, min_speech=%.2fs, model=%s)",
            vp.get("speaker", "owner"),
            float(threshold),
            float(min_speech_s),
            Path(backend.model_path).name if backend.model_path else "?",
        )
        return cls(
            backend,
            centroid,
            threshold=threshold,
            min_speech_s=min_speech_s,
            speaker=vp.get("speaker", "owner"),
            sample_rate=sample_rate,
        )

    def verify(
        self,
        pcm_bytes: bytes,
        *,
        sample_rate: Optional[int] = None,
        speech_seconds: Optional[float] = None,
        trailing_silence_s: float = 0.0,
        pre_roll_s: float = 0.0,
    ) -> VerifyResult:
        """Kiểm tra `pcm_bytes` (16-bit LE mono). Fail-open nếu câu quá ngắn hoặc lỗi runtime."""
        sr = int(sample_rate or self.sample_rate)
        raw_duration = len(pcm_bytes) / (2.0 * max(1, sr))
        if speech_seconds is not None:
            active_duration = max(0.0, float(speech_seconds) - float(trailing_silence_s))
        else:
            active_duration = max(0.0, raw_duration - float(trailing_silence_s) - float(pre_roll_s))

        if active_duration < self.min_speech_s:
            return VerifyResult(
                accepted=True,
                score=None,
                threshold=self.threshold,
                reason="too_short_bypass",
                duration_s=round(active_duration, 3),
            )

        samples = _trim_audio_for_embedding(
            pcm_bytes,
            sr,
            trailing_silence_s=trailing_silence_s,
            pre_roll_s=pre_roll_s,
        )
        try:
            embedding = self._backend.extract(samples, sample_rate=sr)
            score = float(np.dot(embedding, self.centroid))
            accepted = score >= self.threshold
            return VerifyResult(
                accepted=accepted,
                score=round(score, 4),
                threshold=self.threshold,
                reason="matched" if accepted else "rejected",
                duration_s=round(active_duration, 3),
            )
        except Exception as exc:
            logger.warning("Lỗi khi xác thực giọng nói (%s) — tạm bỏ qua lượt này.", exc)
            return VerifyResult(
                accepted=True,
                score=None,
                threshold=self.threshold,
                reason="error_bypass",
                duration_s=round(active_duration, 3),
            )


def verify_captured_speech(recorder, audio_data, capture=None, *, speaker_verifier=None, bus=None):
    """Kiểm tra một lượt audio vừa thu; trả về `(accepted, VerifyResult | None)`."""
    verifier = speaker_verifier if speaker_verifier is not None else getattr(recorder, "speaker_verifier", None)
    if verifier is None:
        return True, None
    res = verifier.verify(
        audio_data,
        sample_rate=getattr(recorder, "rate", 16000),
        speech_seconds=getattr(capture, "speech_seconds", None),
        trailing_silence_s=getattr(capture, "trailing_silence_seconds", 0.0),
        pre_roll_s=getattr(capture, "pre_roll_seconds", 0.0),
    )
    if not res.accepted and bus is not None:
        score_txt = f"{res.score:.2f}" if res.score is not None else "n/a"
        print(f"(bỏ qua — không khớp giọng chủ máy, score={score_txt} < {res.threshold:.2f})")
        bus.emit_debug("voice", "Từ chối giọng không khớp chủ máy", {
            "event_code": "speaker_rejected", "score": res.score,
            "threshold": res.threshold, "reason": res.reason, "duration_s": res.duration_s,
        }, level="DEBUG")
        bus.emit(state="idle")
    return res.accepted, res
