"""Silero VAD (ONNX) — phát hiện GIỌNG NÓI NGƯỜI thay cho ngưỡng năng lượng RMS.

Chỉ cần `onnxruntime` + `numpy` (không import torch). File model lấy từ gói `silero-vad`
(`pip install silero-vad`, đi kèm `silero_vad.onnx`) hoặc đường dẫn `VAD_MODEL_PATH`.
Thiếu model/onnxruntime thì `load()` trả None để Recorder tự lùi về RMS VAD.
"""

import importlib.util
import os

import numpy as np

from utils.logger import get_logger

logger = get_logger(__name__)

FRAME = 512          # mẫu/khung @16kHz (32 ms) — kích thước Silero yêu cầu
CONTEXT = 64         # mẫu cuối của khung trước được ghép vào đầu khung sau (16kHz)


def _find_model(path=""):
    if path:
        return path if os.path.isfile(path) else None
    spec = importlib.util.find_spec("silero_vad")
    for base in (spec.submodule_search_locations or []) if spec else []:
        candidate = os.path.join(base, "data", "silero_vad.onnx")
        if os.path.isfile(candidate):
            return candidate
    return None


class SileroVAD:
    """Trạng thái streaming: gọi `reset()` đầu mỗi lượt nghe, `probability()` cho từng chunk."""

    def __init__(self, session, sample_rate=16000):
        self._session = session
        self.sample_rate = sample_rate
        self.reset()

    @classmethod
    def load(cls, sample_rate=16000, model_path=""):
        """Trả SileroVAD hoặc None (kèm log lý do) khi không dùng được."""
        if sample_rate != 16000:
            logger.warning("Silero VAD chỉ hỗ trợ 16 kHz trong cấu hình này (rate=%s); dùng RMS VAD.",
                           sample_rate)
            return None
        model = _find_model(model_path)
        if not model:
            logger.warning("Không thấy model Silero VAD (pip install silero-vad) — dùng RMS VAD.")
            return None
        try:
            import onnxruntime as ort
            opts = ort.SessionOptions()
            opts.inter_op_num_threads = 1
            opts.intra_op_num_threads = 1
            session = ort.InferenceSession(model, sess_options=opts,
                                           providers=["CPUExecutionProvider"])
            vad = cls(session, sample_rate)
            vad.probability(b"\x00\x00" * FRAME)      # khởi động thử
            vad.reset()
            return vad
        except Exception as exc:  # thiếu onnxruntime / model hỏng
            logger.warning("Không nạp được Silero VAD (%s) — dùng RMS VAD.", exc)
            return None

    def reset(self):
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._context = np.zeros((1, CONTEXT), dtype=np.float32)
        self._pending = np.zeros(0, dtype=np.float32)

    def probability(self, pcm):
        """Xác suất lớn nhất là tiếng nói trong chunk PCM int16 (có thể không chia hết 512)."""
        samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        buf = np.concatenate([self._pending, samples])
        best = 0.0
        sr = np.array(self.sample_rate, dtype=np.int64)
        while buf.size >= FRAME:
            frame = buf[:FRAME][None, :]
            buf = buf[FRAME:]
            inp = np.concatenate([self._context, frame], axis=1)
            out, self._state = self._session.run(
                None, {"input": inp, "state": self._state, "sr": sr})
            self._context = inp[:, -CONTEXT:]
            best = max(best, float(out[0][0]))
        self._pending = buf
        return best
