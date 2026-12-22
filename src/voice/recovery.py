"""Phục hồi lỗi STT có giới hạn: nhận ra không chắc, không tự bịa lại câu lệnh."""

from dataclasses import dataclass
from difflib import SequenceMatcher
import time

from utils.telemetry import annotate
from utils.text_norm import norm
from voice.wake_word import in_follow_up_window, match_wake_word


class VoiceUtterance(str):
    """Chuỗi tương thích ngược, kèm metadata không nhạy cảm của STT/VAD."""

    def __new__(cls, text, *, confidence=None, alternatives=(), capture=None,
                engine=None):
        value = str.__new__(cls, text or "")
        value.confidence = confidence
        value.alternatives = tuple(alternatives or ())
        value.capture = dict(capture or {})
        value.engine = engine
        return value


# Ngưỡng chính sách khởi đầu (nền tảng §5.2, chốt 2026-10-09), chưa hiệu chuẩn trên corpus
# tiếng Việt: lệnh giọng rủi ro cao dưới ngưỡng hoặc thiếu điểm thì hỏi xác nhận.
VOICE_CONFIDENCE_THRESHOLD = 0.70


def voice_unsure(text):
    """Lời nói chưa đủ chắc cho lệnh rủi ro cao. Gõ phím (chuỗi thường) không áp ngưỡng STT.

    Thiếu điểm (engine không cho confidence) không bao giờ được coi là đạt ngưỡng; đúng
    0.70 không kích hoạt điều kiện "dưới ngưỡng".
    """
    if not isinstance(text, VoiceUtterance):
        return False
    try:
        return text.confidence is None or float(text.confidence) < VOICE_CONFIDENCE_THRESHOLD
    except (TypeError, ValueError):
        return True


def with_text(source, text):
    """Giữ metadata STT khi cắt câu (vd bỏ wake word); chuỗi thường thì trả chuỗi thường."""
    if not isinstance(source, VoiceUtterance):
        return text
    return VoiceUtterance(text, confidence=source.confidence, alternatives=source.alternatives,
                          capture=source.capture, engine=source.engine)


@dataclass(frozen=True)
class VoiceAssessment:
    retry: bool
    reason_codes: tuple = ()
    prompt: str = ""


_DANGLING_LAST_WORDS = {
    "sau", "luc", "vao", "cho", "voi", "cua", "ma", "so", "mo",
}


def _similarity(first, second):
    return SequenceMatcher(None, norm(first or ""), norm(second or "")).ratio()


def assess_voice_utterance(value, *, allow_short_confirmation=False):
    """Fail closed khi có bằng chứng transcript bị cắt hoặc rất không chắc."""
    if not isinstance(value, VoiceUtterance):
        return VoiceAssessment(False)
    reasons = []
    if value.capture.get("hit_max_utterance"):
        reasons.append("audio_cut_at_max_duration")

    words = norm(str(value)).split()
    if words and words[-1] in _DANGLING_LAST_WORDS:
        reasons.append("dangling_final_word")
    if len(words) >= 3 and len(set(words[-3:])) == 1:
        reasons.append("repeated_tail_token")

    confidence = value.confidence
    if confidence is not None and float(confidence) < 0.45:
        reasons.append("low_stt_confidence")
    alternatives = tuple(a for a in value.alternatives if a)
    if (confidence is not None and float(confidence) < 0.65
            and len(alternatives) > 1
            and _similarity(alternatives[0], alternatives[1]) < 0.5):
        reasons.append("alternatives_disagree")

    if allow_short_confirmation and len(words) <= 2:
        reasons = [reason for reason in reasons
                   if reason == "audio_cut_at_max_duration"]
    if not reasons:
        return VoiceAssessment(False)
    return VoiceAssessment(
        True, tuple(dict.fromkeys(reasons)),
        "Em nghe câu vừa rồi chưa trọn hoặc chưa đủ chắc. Bạn nói lại giúp em nhé.")


def gate_voice_utterance(
    raw, *, gate_wake, work_mode, wake_words, follow_up_s, answered_at,
    speech_started_at, has_pending, awaiting_confirm, bus, say_idle_fn,
    care_response_fn=None,
):
    """Apply SALM care check-in, wake-word gate, follow-up window, and STT recovery.

    Returns (gated_text_or_None, new_answered_at_or_None).
    """
    assessment = assess_voice_utterance(raw, allow_short_confirmation=awaiting_confirm)
    if care_response_fn is not None and not assessment.retry:
        care_reply = care_response_fn(raw)
        if care_reply:
            return None, say_idle_fn(care_reply, "happy")
    follow_up = (
        in_follow_up_window(answered_at, speech_started_at or time.monotonic(), follow_up_s)
        and ((not has_pending) or awaiting_confirm)
    )
    text = raw
    if gate_wake and not work_mode and not awaiting_confirm and not follow_up:
        matched, remainder = match_wake_word(raw, wake_words)
        if not matched:
            print(f"(bỏ qua — không có từ khoá kích hoạt): {raw}")
            bus.emit_debug("voice", "Bỏ qua câu không có từ khoá kích hoạt",
                           {"event_code": "wake_word_missing"}, level="DEBUG")
            bus.emit(state="idle")
            return None, None
        if not remainder:
            return None, say_idle_fn("Vâng, tôi đang lắng nghe. Xin cho biết chỉ dẫn ạ.")
        text = with_text(raw, remainder)
    elif follow_up and not work_mode:
        print("↩ (nối lời — trong cửa sổ sau câu trả lời, khỏi gọi tên)")
    if assessment.retry:
        annotate(channel="voice", outcome="fallback")
        bus.emit_debug("voice", "Yêu cầu nói lại vì STT không chắc",
                       {"event_code": "repeat_required", "reason_codes": list(assessment.reason_codes)},
                       level="WARNING")
        return None, say_idle_fn(assessment.prompt, "neutral")
    return text, None


def read_turn_input(voice_io, voice_turn, bus, reader_fn, stop_event, waiter, fails, max_fails=5, *, no_input=None):
    """Read one raw turn input with bounded device/network retry and clean exit check."""
    try:
        raw = voice_turn.next_input(lambda: reader_fn(voice_io, bus)) if (voice_io and voice_turn) else reader_fn(voice_io, bus)
        if stop_event is not None and stop_event.is_set():
            return None, True, fails
        fails = 0
    except Exception as exc:
        fails += 1
        if fails >= max_fails:
            return None, True, fails
        waiter.wait(1.0)
        return ("__retry__", exc), False, fails
    if raw is None or (isinstance(raw, str) and raw.lower() in ("thoát", "exit", "quit")):
        return None, True, fails
    if raw is no_input or not raw:
        bus.emit(state="idle")
        return None, False, fails
    return raw, False, fails


def make_speaker(cfg, log=None):
    """Tạo bộ tổng hợp giọng nói (TTS); lỗi thì trả None."""
    try:
        from voice import config as voice_config, piper_voice, vieneu_voice
        from voice.speech_synthesizer import SpeechSynthesizer

        vc = voice_config.from_config(cfg)
        giong = vieneu_voice.tao(vc.noi) or piper_voice.tao(vc.noi)
        return SpeechSynthesizer(
            engine=vc.noi.engine, language=vc.noi.language,
            robot=vc.noi.robot, robot_carrier=vc.noi.robot_carrier,
            speed=vc.noi.speed, giong_rieng=giong,
        )
    except Exception as exc:
        if log is not None:
            log.warning("TTS không khả dụng (%s) — chạy không có giọng nói.", exc)
        return None


def make_voice_input(cfg, log=None):
    """Dựng (recorder, recognizer) cho micro, hoặc None khi INPUT_MODE=text / fallback auto."""
    if cfg.INPUT_MODE == "text":
        return None
    audio_source = None
    try:
        from voice.recorder import Recorder
        from voice.speech_recognizer import SpeechRecognizer
        if str(getattr(cfg, "AUDIO_INPUT_SOURCE", "mic")).lower() == "websocket":
            from voice.ws_audio_source import WsAudioSource
            audio_source = WsAudioSource(
                host=getattr(cfg, "WS_AUDIO_HOST", "0.0.0.0"),
                port=getattr(cfg, "WS_AUDIO_PORT", 8766),
                path=getattr(cfg, "WS_AUDIO_PATH", "/ws/audio"),
                token=getattr(cfg, "WS_AUDIO_TOKEN", ""),
                sample_rate=cfg.SAMPLE_RATE,
                channels=cfg.CHANNELS,
                e2ee_key=getattr(cfg, "WS_AUDIO_E2EE_KEY", ""),
                e2ee_version=getattr(cfg, "WS_AUDIO_E2EE_VERSION", 1),
            )
            audio_source.start()
        recorder = Recorder(
            channels=cfg.CHANNELS, rate=cfg.SAMPLE_RATE, chunk=cfg.CHUNK_SIZE,
            speech_threshold_ratio=cfg.SPEECH_THRESHOLD_RATIO,
            silence_duration=cfg.SILENCE_DURATION, max_utterance_s=cfg.MAX_UTTERANCE_SECONDS,
            speech_start_timeout_s=cfg.SPEECH_START_TIMEOUT_SECONDS,
            pre_roll_s=cfg.SPEECH_PRE_ROLL_SECONDS,
            audio_source=audio_source,
            vad_engine=getattr(cfg, "VAD_ENGINE", "silero"),
            vad_threshold=getattr(cfg, "VAD_THRESHOLD", 0.5),
            vad_model_path=getattr(cfg, "VAD_MODEL_PATH", ""),
            hpf_enabled=getattr(cfg, "AUDIO_HPF_ENABLED", True),
            hpf_cutoff_hz=getattr(cfg, "AUDIO_HPF_CUTOFF_HZ", 90.0),
            denoise_engine=getattr(cfg, "DENOISE_ENGINE", "gtcrn"),
            denoise_model_path=getattr(cfg, "DENOISE_MODEL_PATH", ""),
            denoise_for_stt=getattr(cfg, "DENOISE_FOR_STT", True),
        )
        recorder.speaker_verifier = None
        if getattr(cfg, "SPEAKER_VERIFY_ENABLED", False):
            from voice.speaker_verifier import SpeakerVerifier
            recorder.speaker_verifier = SpeakerVerifier.load(
                model_path=getattr(cfg, "SPEAKER_VERIFY_MODEL_PATH", ""),
                voiceprint_path=getattr(cfg, "SPEAKER_VOICEPRINT_PATH", "data/voiceprints/owner.json"),
                threshold=getattr(cfg, "SPEAKER_VERIFY_THRESHOLD", 0.55),
                min_speech_s=getattr(cfg, "SPEAKER_VERIFY_MIN_SPEECH_S", 0.8),
                sample_rate=cfg.SAMPLE_RATE,
            )
        return recorder, SpeechRecognizer(language=cfg.STT_LANGUAGE, engine=cfg.STT_ENGINE)
    except Exception as exc:
        if audio_source is not None:
            audio_source.stop()
        if cfg.INPUT_MODE == "voice":
            raise
        if log is not None:
            log.warning("Không dùng được micro (%s) — chuyển sang gõ phím.", exc)
        return None
