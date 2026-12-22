"""Bộ lọc tiền xử lý âm thanh nhẹ (thuần numpy, không cần scipy).

Dùng trước denoiser và VAD để:
- Triệt tiêu DC offset từ micro MEMS I2S (như INMP441 trên ESP32).
- Cắt dải trầm < 80-100 Hz (tiếng bass loa, rung tường karaoke, ù điện 50 Hz)
  mà không ảnh hưởng đáng kể tới vùng tần số giọng nói.
"""

import math
import numpy as np


class HighPassFilter:
    """Bộ lọc thông cao Butterworth bậc 2 (biquad, Direct Form II Transposed).

    Giữ trạng thái nội bộ giữa các chunk liên tiếp nên không gây tiếng click/pop.
    """

    def __init__(self, cutoff_hz=90.0, sample_rate=16000):
        self.cutoff_hz = float(cutoff_hz)
        self.sample_rate = int(sample_rate)
        if not (0.0 < self.cutoff_hz < self.sample_rate * 0.5):
            raise ValueError(
                f"cutoff_hz phải nằm trong (0, {self.sample_rate / 2}), nhận {self.cutoff_hz}"
            )

        w0 = 2.0 * math.pi * self.cutoff_hz / self.sample_rate
        cos_w0 = math.cos(w0)
        alpha = math.sin(w0) / math.sqrt(2.0)  # Butterworth bậc 2: Q = 1 / sqrt(2)
        a0 = 1.0 + alpha

        self._b0 = ((1.0 + cos_w0) * 0.5) / a0
        self._b1 = -(1.0 + cos_w0) / a0
        self._b2 = ((1.0 + cos_w0) * 0.5) / a0
        self._a1 = (-2.0 * cos_w0) / a0
        self._a2 = (1.0 - alpha) / a0
        self._z1 = 0.0
        self._z2 = 0.0

    def reset(self):
        self._z1 = 0.0
        self._z2 = 0.0

    def process_float(self, samples: np.ndarray) -> np.ndarray:
        """Lọc mảng float32/float64 1D và trả về mảng float32 cùng kích thước."""
        if samples.size == 0:
            return np.zeros(0, dtype=np.float32)

        b0, b1, b2 = self._b0, self._b1, self._b2
        a1, a2 = self._a1, self._a2
        z1, z2 = self._z1, self._z2

        out = np.empty(samples.size, dtype=np.float32)
        # Dùng list float Python cho vòng lọc tuần tự nhanh hơn indexing numpy scalar.
        xs = samples.tolist()
        ys = [0.0] * len(xs)
        for i, x in enumerate(xs):
            y = b0 * x + z1
            z1 = b1 * x - a1 * y + z2
            z2 = b2 * x - a2 * y
            ys[i] = y

        self._z1 = z1
        self._z2 = z2
        out[:] = ys
        return out

    def process(self, pcm: bytes) -> bytes:
        """Lọc bytes PCM int16 LE và trả về bytes PCM int16 LE cùng độ dài."""
        if not pcm:
            return b""
        samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
        filtered = self.process_float(samples)
        return np.clip(np.rint(filtered), -32768.0, 32767.0).astype(np.int16).tobytes()


def init_recorder_pipeline(
    recorder, *, rate, vad_engine, vad_threshold, vad_model_path,
    hpf_enabled, hpf_cutoff_hz, denoise_engine, denoise_model_path, denoise_for_stt, logger,
):
    """Khởi tạo HPF, GTCRN denoiser và Silero VAD cho Recorder (có fallback an toàn)."""
    recorder.vad_threshold = float(vad_threshold)
    recorder.vad = None
    if str(vad_engine).lower() == "silero":
        from voice.silero_vad import SileroVAD
        recorder.vad = SileroVAD.load(sample_rate=rate, model_path=vad_model_path)
    recorder.vad_engine = "silero" if recorder.vad else "rms"

    recorder.hpf = None
    if hpf_enabled:
        try:
            recorder.hpf = HighPassFilter(cutoff_hz=hpf_cutoff_hz, sample_rate=rate)
        except Exception as exc:
            logger.warning("Không bật được HighPassFilter (%s) — bỏ qua HPF.", exc)
    recorder.hpf_enabled = recorder.hpf is not None

    recorder.denoise_for_stt = bool(denoise_for_stt)
    recorder.denoiser = None
    if str(denoise_engine).lower() == "gtcrn":
        from voice.denoiser import GTCRNDenoiser
        recorder.denoiser = GTCRNDenoiser.load(sample_rate=rate, model_path=denoise_model_path)
    recorder.denoise_engine = "gtcrn" if recorder.denoiser else "none"
    logger.info("Audio pipeline: hpf=%s, denoise=%s (for_stt=%s), vad=%s",
                recorder.hpf_enabled, recorder.denoise_engine, recorder.denoise_for_stt, recorder.vad_engine)


def reset_recorder_pipeline(recorder):
    """Đặt lại trạng thái HPF, denoiser và VAD đầu mỗi lượt nghe."""
    if recorder.hpf:
        recorder.hpf.reset()
    if recorder.denoiser:
        recorder.denoiser.reset()
    if recorder.vad:
        recorder.vad.reset()


def process_recorder_chunk(recorder, data, rms_fn, logger):
    """Chạy chunk qua HPF -> GTCRN -> Silero/RMS VAD; trả `(frame_data, rms, silent)`."""
    filtered = recorder.hpf.process(data) if recorder.hpf else data
    vad_data = filtered
    if recorder.denoiser:
        try:
            vad_data = recorder.denoiser.process(filtered)
        except Exception as exc:
            logger.warning("GTCRN denoiser lỗi (%s) — tạm tắt bước khử ồn.", exc)
            recorder.denoiser = None
            recorder.denoise_engine = "none"
            vad_data = filtered
    frame_data = vad_data if recorder.denoise_for_stt else filtered

    try:
        rms = rms_fn(vad_data)
    except (ValueError, TypeError):
        rms = 0.0
    if recorder.vad:
        try:
            voiced = recorder.vad.probability(vad_data) >= recorder.vad_threshold
        except Exception as exc:
            logger.warning("Silero VAD lỗi (%s) — chuyển sang RMS VAD.", exc)
            recorder.vad = None
            recorder.vad_engine = "rms"
            voiced = None
        silent = (not voiced) if voiced is not None else recorder.is_silent(vad_data, rms=rms)
    else:
        silent = recorder.is_silent(vad_data, rms=rms)
    return frame_data, rms, silent
