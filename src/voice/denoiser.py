"""Khử ồn thời gian thực GTCRN 16 kHz (FP32 ONNX) — chạy bằng `onnxruntime` + `numpy`.

Dùng trực tiếp model `gtcrn_simple.onnx` từ hệ sinh thái `k2-fsa/sherpa-onnx`
(`n_fft=512`, `hop_length=256`, cửa sổ `sqrt(hann)` tuần hoàn, 16 kHz mono):
- Giữ trạng thái streaming (`conv_cache`, `tra_cache`, `inter_cache` + STFT overlap-add)
  xuyên suốt các chunk mà không bị đứt quãng.
- Không cần torch hay quantize INT8 (chỉ ~48K tham số, FP32 chạy rất nhẹ trên CPU).
- Thiếu `onnxruntime` hoặc chưa có file model thì `load()` trả `None` để `Recorder`
  tự động bỏ qua bước khử ồn (fail-safe).
"""

import os
from pathlib import Path

import numpy as np

from utils.logger import get_logger

logger = get_logger(__name__)

N_FFT = 512
HOP_LENGTH = 256
SAMPLE_RATE = 16000

_DEFAULT_MODEL_RELATIVE = Path("models") / "audio" / "gtcrn_simple.onnx"


def _parse_shape(raw, default):
    if not raw:
        return default
    try:
        return tuple(int(part.strip()) for part in str(raw).split(",") if part.strip())
    except ValueError:
        return default


def _default_model_candidates():
    src_root = Path(__file__).resolve().parents[1]
    repo_root = src_root.parent
    return (
        src_root / _DEFAULT_MODEL_RELATIVE,
        repo_root / "src" / _DEFAULT_MODEL_RELATIVE,
        repo_root / _DEFAULT_MODEL_RELATIVE,
    )


def _find_model(model_path=""):
    if model_path:
        return str(model_path) if os.path.isfile(model_path) else None
    for candidate in _default_model_candidates():
        if candidate.is_file():
            return str(candidate)
    return None


def _periodic_sqrt_hann(n_fft=N_FFT):
    """Cửa sổ sqrt(hann) tuần hoàn đảm bảo điều kiện COLA (w[k]^2 + w[k+256]^2 == 1)."""
    n = np.arange(n_fft, dtype=np.float32)
    hann = 0.5 - 0.5 * np.cos(2.0 * np.pi * n / float(n_fft))
    return np.sqrt(np.maximum(hann, 0.0)).astype(np.float32)


class GTCRNDenoiser:
    """Bộ khử ồn streaming trạng thái cho chunk PCM int16 @ 16 kHz."""

    def __init__(self, session, sample_rate=SAMPLE_RATE,
                 conv_shape=(2, 1, 16, 16, 33),
                 tra_shape=(2, 3, 1, 1, 16),
                 inter_shape=(2, 1, 33, 16)):
        self._session = session
        self.sample_rate = int(sample_rate)
        self._conv_shape = tuple(conv_shape)
        self._tra_shape = tuple(tra_shape)
        self._inter_shape = tuple(inter_shape)
        self._win = _periodic_sqrt_hann(N_FFT)
        self.reset()

    @classmethod
    def load(cls, sample_rate=SAMPLE_RATE, model_path=""):
        """Nạp `gtcrn_simple.onnx`. Trả về `None` (kèm log) nếu không dùng được."""
        if int(sample_rate) != SAMPLE_RATE:
            logger.warning(
                "GTCRN chỉ hỗ trợ 16 kHz (rate=%s) — tạm tắt bước khử ồn.",
                sample_rate,
            )
            return None
        resolved = _find_model(model_path)
        if not resolved:
            logger.warning(
                "Không thấy model GTCRN (gtcrn_simple.onnx tại src/models/audio/ hoặc DENOISE_MODEL_PATH) — tạm tắt bước khử ồn."
            )
            return None
        try:
            import onnxruntime as ort

            opts = ort.SessionOptions()
            opts.inter_op_num_threads = 1
            opts.intra_op_num_threads = 1
            session = ort.InferenceSession(
                resolved,
                sess_options=opts,
                providers=["CPUExecutionProvider"],
            )
            meta = session.get_modelmeta().custom_metadata_map or {}
            conv_shape = _parse_shape(meta.get("conv_cache_shape"), (2, 1, 16, 16, 33))
            tra_shape = _parse_shape(meta.get("tra_cache_shape"), (2, 3, 1, 1, 16))
            inter_shape = _parse_shape(meta.get("inter_cache_shape"), (2, 1, 33, 16))

            denoiser = cls(
                session,
                sample_rate=SAMPLE_RATE,
                conv_shape=conv_shape,
                tra_shape=tra_shape,
                inter_shape=inter_shape,
            )
            # Khởi động thử 1 hop im lặng để xác nhận đồ thị ONNX chạy bình thường.
            denoiser.process(b"\x00\x00" * HOP_LENGTH)
            denoiser.reset()
            return denoiser
        except Exception as exc:
            logger.warning("Không nạp được GTCRN denoiser (%s) — tạm tắt bước khử ồn.", exc)
            return None

    def reset(self):
        """Đặt lại toàn bộ trạng thái RNN/Conv và bộ đệm STFT overlap-add."""
        self._conv_cache = np.zeros(self._conv_shape, dtype=np.float32)
        self._tra_cache = np.zeros(self._tra_shape, dtype=np.float32)
        self._inter_cache = np.zeros(self._inter_shape, dtype=np.float32)
        self._in_buf = np.zeros(HOP_LENGTH, dtype=np.float32)
        self._ola_tail = np.zeros(HOP_LENGTH, dtype=np.float32)
        self._out_buf = np.zeros(0, dtype=np.float32)
        self._seeded_unaligned = False

    def _run_hop(self, frame_512: np.ndarray) -> np.ndarray:
        """Xử lý đúng 1 khung 512 mẫu và trả về 256 mẫu đầu ra đã overlap-add."""
        spec = np.fft.rfft(frame_512 * self._win, n=N_FFT)
        mix = np.empty((1, spec.size, 1, 2), dtype=np.float32)
        mix[0, :, 0, 0] = spec.real
        mix[0, :, 0, 1] = spec.imag

        enh, self._conv_cache, self._tra_cache, self._inter_cache = self._session.run(
            None,
            {
                "mix": mix,
                "conv_cache": self._conv_cache,
                "tra_cache": self._tra_cache,
                "inter_cache": self._inter_cache,
            },
        )
        enh_complex = enh[0, :, 0, 0] + 1j * enh[0, :, 0, 1]
        time_frame = np.fft.irfft(enh_complex, n=N_FFT).astype(np.float32) * self._win
        out_hop = self._ola_tail + time_frame[:HOP_LENGTH]
        self._ola_tail = time_frame[HOP_LENGTH:].copy()
        return out_hop

    def process_float(self, samples: np.ndarray) -> np.ndarray:
        """Khử ồn mảng float32 [-1, 1] 1D, luôn trả về mảng float32 cùng độ dài."""
        n = int(samples.size)
        if n == 0:
            return np.zeros(0, dtype=np.float32)

        # Với kích thước chunk không chia hết cho 256 (vd 160), đệm sẵn 1 hop (16 ms)
        # một lần duy nhất ở đầu luồng để bảo đảm luôn đủ `n` mẫu trả ra mà không bị giãn/cắt.
        if (n % HOP_LENGTH) != 0 and not self._seeded_unaligned and self._out_buf.size == 0:
            self._out_buf = np.zeros(HOP_LENGTH, dtype=np.float32)
            self._seeded_unaligned = True

        buf = np.concatenate([self._in_buf, samples.astype(np.float32, copy=False)])
        produced = []
        offset = 0
        while buf.size - offset >= N_FFT:
            produced.append(self._run_hop(buf[offset : offset + N_FFT]))
            offset += HOP_LENGTH
        self._in_buf = buf[offset:]

        if produced:
            new_out = np.concatenate(produced)
            self._out_buf = (
                np.concatenate([self._out_buf, new_out])
                if self._out_buf.size
                else new_out
            )

        if self._out_buf.size < n:
            pad = np.zeros(n - self._out_buf.size, dtype=np.float32)
            self._out_buf = np.concatenate([self._out_buf, pad])
        out = self._out_buf[:n].copy()
        self._out_buf = self._out_buf[n:]
        return out

    def process(self, pcm: bytes) -> bytes:
        """Khử ồn bytes PCM int16 LE và trả về bytes PCM int16 LE cùng độ dài."""
        if not pcm:
            return b""
        samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        enhanced = self.process_float(samples)
        scaled = np.clip(np.rint(enhanced * 32768.0), -32768.0, 32767.0)
        return scaled.astype(np.int16).tobytes()
