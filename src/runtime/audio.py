"""Half-duplex audio channel arbiter and mic/TTS coordination."""

from dataclasses import dataclass
import re
import threading
import time
from typing import Any, Optional, Tuple

from utils.logger import get_logger
from utils.telemetry import mark as _default_mark
from voice.recovery import VoiceUtterance
from voice.wake_word import match_wake_word, wake_words_not_in

logger = get_logger(__name__)

NO_INPUT = object()
SPEAK_BUFFER_FLUSH_MAX_S = 5.0
BARGE_IN_LISTEN_SECONDS = 1.6


@dataclass(frozen=True)
class AudioIO:
    """Bundled speech synthesis, event bus, mic pair, and wake words."""
    synth: Any
    bus: Any
    voice_io: Optional[Tuple[Any, Any]] = None
    wake_words: Tuple[str, ...] = ()

class AudioChannelArbiter:
    """Arbitrate mic input and proactive TTS output without polling sleeps."""
    def __init__(self, on_state_change=None, no_input=NO_INPUT):
        self._cond = threading.Condition()
        self._listening = False
        self._speaking = False
        self._proactive_waiters = 0
        self._user_input_at = None
        self._cancelled = set()
        self._on_state_change = on_state_change
        self._no_input = no_input

    @property
    def is_listening(self) -> bool:
        with self._cond:
            return self._listening

    @property
    def is_speaking(self) -> bool:
        with self._cond:
            return self._speaking

    def _emit_state(self, listening: bool, speaking: bool) -> None:
        if self._on_state_change is None:
            return
        try:
            self._on_state_change(listening, speaking)
        except Exception:
            logger.debug("Audio state listener error", exc_info=True)

    def next_input(self, producer):
        """Run one listen turn; queued proactive speech runs between turns."""
        with self._cond:
            while self._proactive_waiters > 0 or self._speaking:
                self._cond.wait()
            self._listening = True
            speaking = self._speaking
        self._emit_state(True, speaking)
        value, succeeded = None, False
        try:
            value = producer()
            succeeded = True
            return value
        finally:
            with self._cond:
                self._listening = False
                if succeeded and value is not None and value is not self._no_input and bool(value):
                    self._user_input_at = time.monotonic()
                speaking = self._speaking
                self._cond.notify_all()
            self._emit_state(False, speaking)

    def present(self, token, callback) -> bool:
        """Wait for current listen/speak turn; skip if cancelled or user just spoke."""
        with self._cond:
            self._proactive_waiters += 1
            try:
                while self._listening or self._speaking:
                    self._cond.wait()
                recent_user = self._user_input_at is not None and time.monotonic() - self._user_input_at <= 2.0
                if token in self._cancelled or recent_user:
                    self._cancelled.discard(token)
                    return False
                self._speaking = True
            finally:
                self._proactive_waiters -= 1
                self._cond.notify_all()
        self._emit_state(False, True)
        try:
            callback()
            return True
        finally:
            with self._cond:
                self._speaking = False
                self._cancelled.discard(token)
                self._cond.notify_all()
            self._emit_state(False, False)

    def cancel(self, token, callback=None) -> None:
        with self._cond:
            self._cancelled.add(token)
            self._cond.notify_all()
        if callback is not None:
            callback()

def emit_tts_input(bus, text, emotion, proactive=False, mode="sync") -> str:
    """Log exact speech input on one line so blank lines remain visible as escapes."""
    raw = str(text or "")
    vis = raw.replace("\\", "\\\\").replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t")
    blanks = len(re.findall(r"(?:\r?\n)[ \t]*(?:\r?\n)", raw))
    bus.emit_debug("assistant", f"Văn bản đưa vào TTS: {vis}", {
        "event_code": "tts_input", "emotion": emotion, "proactive": proactive, "mode": mode,
        "characters": len(raw), "line_breaks": raw.count("\n"), "blank_line_boundaries": blanks,
    })
    return raw

def say(synth, bus, text, emotion, proactive=False, mark_fn=None) -> None:
    """Emit speaking state and run blocking TTS to enforce half-duplex echo guard."""
    (mark_fn or _default_mark)("response_ready")
    raw = emit_tts_input(bus, text, emotion, proactive, mode="sync")
    bus.emit(state="speaking", emotion=emotion, text=text, proactive=proactive)
    if not synth:
        return
    started = time.perf_counter()
    try:
        synth.speak_sync(text)
    except Exception as exc:
        logger.error("Lỗi khi phát giọng nói: %s", exc)
    finally:
        bus.emit_debug("assistant", "TTS hoàn tất", {
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            "characters": len(raw), "mode": "sync", "interrupted": False,
        }, level="SUCCESS")

def flush_mic_after_speaking(recorder) -> None:
    """Discard buffered TTS audio without creating a post-speech blind window."""
    recorder.discard_buffered(SPEAK_BUFFER_FLUSH_MAX_S)
    recorder.reset()

def reply_and_idle(synth, bus, voice_io, text, emotion="happy", mark_fn=None) -> float:
    """Speak one turn reply, flush buffered mic audio, emit idle, return timestamp."""
    say(synth, bus, text, emotion, mark_fn=mark_fn)
    if voice_io:
        flush_mic_after_speaking(voice_io[0])
    bus.emit(state="idle")
    return time.monotonic()

def tts_active(synth) -> bool:
    """Return True if TTS is still speaking or has queued sentences."""
    try:
        return synth.is_speaking or not synth.voice_queue.empty()
    except Exception:
        return False

def _poll_barge_in(recorder, recognizer, synth, bargein_words):
    audio = recorder.listen_once(max_seconds=BARGE_IN_LISTEN_SECONDS, start_timeout_s=BARGE_IN_LISTEN_SECONDS)
    capture = getattr(recorder, "last_capture", None)
    recorder.reset()
    active = tts_active(synth)
    if audio is None or not bargein_words:
        return active, False, None
    verifier = getattr(recorder, "speaker_verifier", None)
    if verifier is not None:
        check = verifier.verify(
            audio,
            sample_rate=getattr(recorder, "rate", 16000),
            speech_seconds=getattr(capture, "speech_seconds", None),
            trailing_silence_s=getattr(capture, "trailing_silence_seconds", 0.0),
            pre_roll_s=getattr(capture, "pre_roll_seconds", 0.0),
        )
        if not check.accepted:
            return active, False, None
    heard = recognizer.recognize_speech_from_data(audio)
    if not heard:
        return active, False, None
    matched, remainder = match_wake_word(heard, bargein_words)
    if not matched:
        return active, False, None
    if active:
        synth.stop()
    print(f"⏸ Ngắt lời (barge-in): {heard}")
    return active, True, (remainder or None)

def speak_and_watch(audio_io: AudioIO, text, emotion, mark_fn=None):
    """Speak async while listening for wake words to support soft barge-in."""
    (mark_fn or _default_mark)("response_ready")
    recorder, recognizer = audio_io.voice_io
    raw = emit_tts_input(audio_io.bus, text, emotion, mode="async_barge_in")
    audio_io.bus.emit(state="speaking", emotion=emotion, text=text)
    bargein_words = wake_words_not_in(text, audio_io.wake_words)
    started, interrupted = time.perf_counter(), False
    try:
        audio_io.synth.speak(text)
        while tts_active(audio_io.synth):
            active, matched, remainder = _poll_barge_in(recorder, recognizer, audio_io.synth, bargein_words)
            if matched:
                interrupted = active
                return remainder
            if not active:
                break
    except Exception as exc:
        logger.error("Lỗi khi nghe ngắt lời: %s", exc)
    finally:
        audio_io.bus.emit_debug("assistant", "TTS hoàn tất", {
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            "characters": len(raw), "mode": "async_barge_in", "interrupted": interrupted,
        }, level="SUCCESS")
    return None

def listen_voice(recorder, recognizer, bus, mark_fn=None, speaker_verifier=None):
    """Capture one utterance from mic and transcribe; return NO_INPUT on silence."""
    mark = mark_fn or _default_mark
    bus.emit(state="listening", text="Đang lắng nghe...")
    print("\n--- Đang lắng nghe... ---")
    audio_data = recorder.listen_once()
    recorder.reset()
    if audio_data is None:
        print("Không phát hiện giọng nói.")
        return NO_INPUT
    capture = getattr(recorder, "last_capture", None)
    if getattr(capture, "ended_by_silence", False):
        mark("vad_end_proxy", seconds_ago=getattr(capture, "trailing_silence_seconds", 0.0))

    verifier = speaker_verifier if speaker_verifier is not None else getattr(recorder, "speaker_verifier", None)
    verify_result = None
    if verifier is not None:
        verify_result = verifier.verify(
            audio_data,
            sample_rate=getattr(recorder, "rate", 16000),
            speech_seconds=getattr(capture, "speech_seconds", None),
            trailing_silence_s=getattr(capture, "trailing_silence_seconds", 0.0),
            pre_roll_s=getattr(capture, "pre_roll_seconds", 0.0),
        )
        if not verify_result.accepted:
            score_txt = f"{verify_result.score:.2f}" if verify_result.score is not None else "n/a"
            print(f"(bỏ qua — không khớp giọng chủ máy, score={score_txt} < {verify_result.threshold:.2f})")
            bus.emit_debug("voice", "Từ chối giọng không khớp chủ máy", {
                "event_code": "speaker_rejected",
                "score": verify_result.score,
                "threshold": verify_result.threshold,
                "reason": verify_result.reason,
                "duration_s": verify_result.duration_s,
            }, level="DEBUG")
            bus.emit(state="idle")
            return NO_INPUT

    text = recognizer.recognize_speech_from_data(audio_data)
    if not text:
        print("Không nghe rõ, vui lòng thử lại.")
        return NO_INPUT
    mark("input_ready")
    result = getattr(recognizer, "last_result", None)
    capture_data = capture.to_dict() if hasattr(capture, "to_dict") else {}
    utt = VoiceUtterance(text, confidence=getattr(result, "confidence", None),
                         alternatives=getattr(result, "alternatives", (text,)),
                         capture=capture_data,
                         engine=getattr(result, "engine", getattr(recognizer, "engine", None)))
    print(f"🎤 Đã nghe: {text}")
    debug_meta = {
        "source": "microphone", "stt_engine": utt.engine, "stt_confidence": utt.confidence,
        "alternative_count": len(utt.alternatives), "capture": utt.capture,
    }
    if verify_result is not None:
        debug_meta["speaker_score"] = verify_result.score
        debug_meta["speaker_reason"] = verify_result.reason
    bus.emit_debug("voice", f"Người dùng: {text}", debug_meta)
    return utt

def read_next_input(voice_io, bus, no_input=NO_INPUT, mark_fn=None):
    """Read next input from mic or keyboard; return None on EOF/Ctrl+C."""
    if voice_io:
        res = listen_voice(voice_io[0], voice_io[1], bus, mark_fn=mark_fn)
        return no_input if res is NO_INPUT else res
    try:
        text = input("Bạn: ").strip()
        if text:
            bus.emit_debug("voice", f"Người dùng: {text}", {"source": "keyboard"})
        return text
    except (EOFError, KeyboardInterrupt):
        return None
