"""
Điểm vào hợp nhất — khởi chạy toàn bộ hệ thống trong một lần:
agent (LLM tool-calling) + avatar cảm xúc (Tkinter) + TTS (kèm giọng robot
tùy chọn) + lịch nhắc (scheduler). Đầu vào dùng micro nếu có, tự động chuyển
sang gõ phím nếu không có/lỗi (xem INPUT_MODE trong .env.example).

Chạy:  cd src && python app.py
"""

import sys
import re
import threading
import time
from pathlib import Path

from agent.agent import Agent
from agent.actions_facade import AssistantActions
from agent.results import ActionResult, Task
from agent.tools import NeedsConfirmation
from features.contract import FeatureContext
from features.activity_insights import ActivityInsightsService
from features.camera.service import CameraService
from features.camera.commands import extract_camera_off_command, turn_off_webcam
from features.camera.return_coordinator import WorkstationReturnCoordinator
from features.camera.visual_confirmation import VisualConfirmationArbiter
from features.camera.welcome import CameraReturnWelcome, build_camera_welcome_client
from features.iot.alerts import VoiceAlertPoller
from features.iot.client import IoTClient
from features.browser.tools import FAST_MEDIA_READBACK_S
from features.iot.fast import describe_ac_result, describe_automation_result
from features.registry import build_registry
from features.places.service import PlacesService
from features.salm import InterventionGate, ProactiveDispatcher, SalmRuntime
from features.salm.app_identity import display_app_name
from features.salm.care_style import match_care_style_command
from features.salm.late_night import match_late_night_command
from features.salm.intervention import Intervention
from features.salm.welcome import (STARTUP_GREETING_TEXT, WelcomeDialogue,
                                   welcome_fallback)
from services.location import LocationStore
from memory.habits import HabitLog
from memory.outcomes import OutcomeLog, TaskOutcomeSink
from utils.privacy import runtime_learning_bindings
from memory.profile import UserProfile
from persistence import LocalDatabase
from features.salm.storage import SalmStorage
from agent.persona import PersonaState, MoodState
from services.tasks import TaskStore
from services.routines import RoutineStore
from services.contacts import ContactStore
from services.proactive import ProactiveMonitor, muc_sang_khi_pin_yeu
from actions.system.system_control import read_brightness
from services.mcp_bridge import MCPClient
from llm.client import build_default_llm_client
from utils.events import AssistantBus
from voice.wake_word import (in_follow_up_window, match_wake_word, parse_wake_words,
                             wake_words_not_in)
from voice.recovery import VoiceUtterance, assess_voice_utterance, voice_unsure, with_text
from agent.agent import CONFIRMATION_TTL_S
from features import fast as feature_fast
from voice.fast_commands import (explicit_ui_target, has_ui_action_or_target,
                                 match_avatar_command,
                                 match_hud_command, match_mode_command,
                                 match_confirmation, match_persona_command,
                                 match_routine_command, split_compound_clauses)
from services.scheduler import ReminderScheduler
from scheduler.alice_bridge import ScheduleHudController
from scheduler.reminders import ReminderEngine
from scheduler.service import SchedulerService
from scheduler.store import SchedulerStore
from services.control_panel import SystemControls
from utils.control_settings import controls
from voice.fast_commands import match_control_panel_command, match_schedule_hud_command
from ui.avatar import AvatarWindow
from ui.avatar_face import guess_emotion
from utils.config import config
from utils.logger import get_logger
from utils.telemetry import annotate, mark, measure, measured
from utils.text_norm import norm as _norm_text

logger = get_logger(__name__)
_NO_INPUT = object()
MAX_INPUT_FAILS = 5
# Chỉ là trần số mẫu ĐÃ buffer được phép dọn, không phải thời gian chờ mù.
SPEAK_BUFFER_FLUSH_MAX_S = 5.0
STARTUP_GREETING_VOICE_TIMEOUT_S = 90.0


class _VoiceTurnCoordinator:
    """Nhường mic cho TTS chủ động mà không để hai luồng tự nghe/đè lên nhau."""

    def __init__(self):
        self._turn = threading.Lock()
        self._state_lock = threading.Lock()
        self._proactive_requested = threading.Event()
        self._user_input_at = None
        self._cancelled = set()

    def next_input(self, producer):
        """Chạy một lượt nghe; request TTS đã tới sẽ được ưu tiên ở biên lượt."""
        while True:
            while self._proactive_requested.is_set():
                time.sleep(0.02)
            with self._turn:
                if self._proactive_requested.is_set():
                    continue
                value = producer()
                if value is not None and value is not _NO_INPUT and bool(value):
                    with self._state_lock:
                        self._user_input_at = time.monotonic()
                return value

    def present(self, token, callback):
        """Chờ lượt nghe hiện tại xong; nếu người dùng vừa nói thì nhường và bỏ cue."""
        self._proactive_requested.set()
        try:
            with self._turn:
                with self._state_lock:
                    if token in self._cancelled:
                        return False
                    if (self._user_input_at is not None
                            and time.monotonic() - self._user_input_at <= 2.0):
                        return False
                callback()
                return True
        finally:
            with self._state_lock:
                self._cancelled.discard(token)
            self._proactive_requested.clear()

    def cancel(self, token, callback=None):
        with self._state_lock:
            self._cancelled.add(token)
        if callback is not None:
            callback()

def _make_task_sink(database):
    """Sink outcome hợp đồng R1 (R1.4), hoặc None khi tắt / không có SQLite.

    Lần đầu bật thì backup database trước (spec §9.1). Backup lỗi thì KHÔNG bật sink: thà
    thiếu số đo còn hơn ghi đè lên dữ liệu không có đường lui.
    """
    if database is None or not config.TASK_OUTCOMES_ENABLED:
        return None
    marker = Path(f"{database.path}.pre-task-outcomes.bak")
    if not marker.exists():
        try:
            database.backup(marker)
        except Exception as e:
            logger.warning("Không backup được database; chưa bật outcome task: %s", e)
            return None
    return TaskOutcomeSink(database)


def _build_release_agent(**options):
    options.update(runtime_learning_bindings())
    return Agent(**options)


def _make_speaker():
    """Tạo bộ tổng hợp giọng nói (TTS); lỗi thì trả None (hệ thống vẫn chạy, mất giọng)."""
    try:
        from voice import config as voice_config, piper_voice, vieneu_voice
        from voice.speech_synthesizer import SpeechSynthesizer

        # Mọi tham số giọng nói gom ở `voice/config.py` — xem docstring ở đó.
        vc = voice_config.from_config(config)
        # Giọng riêng, theo TTS_ENGINE. Mỗi hàm `tao()` tự trả None nếu không phải phần
        # của mình, hoặc nếu thiếu file/thư viện (kèm log nói RÕ thiếu gì). Thiếu thì
        # chạy tiếp bằng giọng mặc định — không bao giờ để trợ lý câm.
        giong = vieneu_voice.tao(vc.noi) or piper_voice.tao(vc.noi)
        return SpeechSynthesizer(
            engine=vc.noi.engine, language=vc.noi.language,
            robot=vc.noi.robot, robot_carrier=vc.noi.robot_carrier,
            speed=vc.noi.speed, giong_rieng=giong)
    except Exception as e:
        logger.warning("TTS không khả dụng (%s) — chạy không có giọng nói.", e)
        return None


def _make_voice_input():
    """Dựng recorder + recognizer cho đầu vào micro.

    Trả về None nếu INPUT_MODE=text, hoặc nếu micro/thư viện lỗi và
    INPUT_MODE=auto (sẽ chuyển sang gõ phím). Với INPUT_MODE=voice, lỗi sẽ ném ra.
    """
    if config.INPUT_MODE == "text":
        return None
    try:
        from voice.recorder import Recorder
        from voice.speech_recognizer import SpeechRecognizer
        recorder = Recorder(
            channels=config.CHANNELS, rate=config.SAMPLE_RATE,
            chunk=config.CHUNK_SIZE, speech_threshold_ratio=config.SPEECH_THRESHOLD_RATIO,
            silence_duration=config.SILENCE_DURATION,
            max_utterance_s=config.MAX_UTTERANCE_SECONDS,
            speech_start_timeout_s=config.SPEECH_START_TIMEOUT_SECONDS,
            pre_roll_s=config.SPEECH_PRE_ROLL_SECONDS)
        recognizer = SpeechRecognizer(language=config.STT_LANGUAGE, engine=config.STT_ENGINE)
        return recorder, recognizer
    except Exception as e:
        if config.INPUT_MODE == "voice":
            raise
        logger.warning("Không dùng được micro (%s) — chuyển sang gõ phím.", e)
        return None


def _emit_tts_input(bus, text, emotion, proactive=False, mode="sync"):
    """Log exact speech input on one line so blank lines remain visible as escapes."""
    raw_text = str(text or "")
    visible = (raw_text.replace("\\", "\\\\").replace("\r", "\\r")
               .replace("\n", "\\n").replace("\t", "\\t"))
    bus.emit_debug("assistant", f"Văn bản đưa vào TTS: {visible}",
                   {"event_code": "tts_input", "emotion": emotion, "proactive": proactive,
                    "mode": mode,
                    "characters": len(raw_text),
                    "line_breaks": raw_text.count("\n"),
                    "blank_line_boundaries": len(re.findall(
                        r"(?:\r?\n)[ \t]*(?:\r?\n)", raw_text))})
    return raw_text


def _say(synth, bus, text, emotion, proactive=False):
    """Phát trạng thái 'speaking' rồi NÓI ĐỒNG BỘ — chặn tới khi phát xong.

    Đây là chốt chặn half-duplex: vì hàm chạy trong chính thread của vòng nghe và
    speak_sync() chặn tới khi loa im, mic sẽ KHÔNG mở lại giữa lúc AI đang nói —
    loại bỏ vòng vọng âm (AI tự nghe lại giọng mình rồi tự trả lời).
    """
    mark("response_ready")
    raw_text = _emit_tts_input(bus, text, emotion, proactive, mode="sync")
    bus.emit(state="speaking", emotion=emotion, text=text, proactive=proactive)
    if synth:
        started = time.perf_counter()
        try:
            synth.speak_sync(text)     # chặn tới khi phát xong
        except Exception as e:
            logger.error("Lỗi khi phát giọng nói: %s", e)
        finally:
            bus.emit_debug(
                "assistant", "TTS hoàn tất",
                {"duration_ms": round((time.perf_counter() - started) * 1000, 1),
                 "characters": len(raw_text), "mode": "sync",
                 "interrupted": False}, level="SUCCESS")


def _reply_and_idle(synth, bus, voice_io, text, emotion="happy"):
    """Nói MỘT câu xen giữa vòng lặp (hỏi lại, đổi chế độ, xác nhận...) rồi mở lại vòng
    nghe. Trả về mốc nói xong — chính là lúc CỬA SỔ NỐI LỜI bắt đầu tính.

    Bốn chỗ trong `_assistant_loop` từng lặp y hệt ba dòng này; gom lại để mốc thời gian
    ấy không thể quên ở một nhánh nào (quên = lượt sau lại đòi gọi tên).
    """
    _say(synth, bus, text, emotion)
    if voice_io:
        _flush_mic_after_speaking(voice_io[0])
    bus.emit(state="idle")
    return time.monotonic()


def _flush_mic_after_speaking(recorder):
    """Bỏ audio TTS đã tồn đọng nhưng không tạo thêm khoảng mù sau khi nói xong."""
    recorder.discard_buffered(SPEAK_BUFFER_FLUSH_MAX_S)
    recorder.reset()


# Mỗi lượt nghe khi AI đang nói chỉ kéo dài ngần này (giây) rồi kiểm lại xem TTS còn chạy
# không. Khai báo bằng GIÂY chứ không phải số chunk vì số chunk đổi nghĩa theo sample rate.
BARGE_IN_LISTEN_SECONDS = 1.6


def _tts_active(synth):
    """TTS còn đang phát (đang nói hoặc còn câu trong hàng đợi)."""
    try:
        return synth.is_speaking or not synth.voice_queue.empty()
    except Exception:
        return False


def _speak_and_watch(synth, bus, text, emotion, voice_io, wake_words):
    """Nói KHÔNG chặn, đồng thời nghe wake word để NGẮT LỜI (barge-in nhẹ, không AEC).

    Trả câu lệnh mới (phần sau wake word) nếu người dùng ngắt lời; None nếu nói xong
    bình thường. Vì không có AEC, mic vẫn nghe cả giọng TTS — nên loại các wake word
    có trong chính câu trả lời (tránh AI tự ngắt lời mình khi đọc trúng từ khoá).
    """
    mark("response_ready")
    recorder, recognizer = voice_io
    raw_text = _emit_tts_input(bus, text, emotion, mode="async_barge_in")
    bus.emit(state="speaking", emotion=emotion, text=text)

    bargein_words = wake_words_not_in(text, wake_words)   # bỏ từ khoá trùng câu trả lời
    started = time.perf_counter()
    interrupted = False

    try:
        synth.speak(text)                                 # phát bất đồng bộ
        while _tts_active(synth):
            audio = recorder.listen_once(
                max_seconds=BARGE_IN_LISTEN_SECONDS,
                start_timeout_s=BARGE_IN_LISTEN_SECONDS)
            recorder.reset()
            active = _tts_active(synth)
            # Audio thu đúng lúc TTS kết thúc vẫn phải được nhận dạng; bản cũ break trước
            # bước này nên nuốt trọn wake word/câu lệnh của người dùng.
            if audio is not None and bargein_words:
                heard = recognizer.recognize_speech_from_data(audio)
                if heard:
                    matched, remainder = match_wake_word(heard, bargein_words)
                    if matched:
                        interrupted = active
                        if active:
                            synth.stop()                 # ngắt lời AI ngay
                        print(f"⏸ Ngắt lời (barge-in): {heard}")
                        return remainder or None
            if not active:
                break
    except Exception as e:
        logger.error("Lỗi khi nghe ngắt lời: %s", e)
    finally:
        bus.emit_debug(
            "assistant", "TTS hoàn tất",
            {"duration_ms": round((time.perf_counter() - started) * 1000, 1),
             "characters": len(raw_text), "mode": "async_barge_in",
             "interrupted": interrupted}, level="SUCCESS")
    return None


def _listen_voice(recorder, recognizer, bus):
    """Ghi một lượt nói và nhận dạng.

    Trả về câu đã nghe, hoặc _NO_INPUT nếu lượt này không nghe được gì (phải
    nghe tiếp, KHÔNG phải tín hiệu thoát).
    """
    bus.emit(state="listening", text="Đang lắng nghe...")
    print("\n--- Đang lắng nghe... ---")
    audio_data = recorder.listen_once()
    recorder.reset()
    if audio_data is None:
        print("Không phát hiện giọng nói.")
        return _NO_INPUT

    # VAD software estimate, not an acoustic measurement. Never persist PCM.
    capture = getattr(recorder, "last_capture", None)
    if getattr(capture, "ended_by_silence", False):
        mark("vad_end_proxy", seconds_ago=getattr(capture, "trailing_silence_seconds", 0.0))

    text = recognizer.recognize_speech_from_data(audio_data)
    if not text:
        print("Không nghe rõ, vui lòng thử lại.")
        return _NO_INPUT
    mark("input_ready")
    result = getattr(recognizer, "last_result", None)
    capture = getattr(recorder, "last_capture", None)
    capture_data = (capture.to_dict() if hasattr(capture, "to_dict") else {})
    utterance = VoiceUtterance(
        text,
        confidence=getattr(result, "confidence", None),
        alternatives=getattr(result, "alternatives", (text,)),
        capture=capture_data,
        engine=getattr(result, "engine", getattr(recognizer, "engine", None)))
    print(f"🎤 Đã nghe: {text}")
    bus.emit_debug(
        "voice", f"Người dùng: {text}",
        {"source": "microphone", "stt_engine": utterance.engine,
         "stt_confidence": utterance.confidence,
         "alternative_count": len(utterance.alternatives),
         "capture": utterance.capture})
    return utterance


def _next_input(voice_io, bus):
    """Lấy câu tiếp theo từ micro (nếu có) hoặc bàn phím.

    Trả về None CHỈ khi người dùng muốn thoát (EOF/Ctrl+C); _NO_INPUT khi lượt
    này không có gì để xử lý nhưng vẫn tiếp tục.
    """
    if voice_io:
        recorder, recognizer = voice_io
        return _listen_voice(recorder, recognizer, bus)
    try:
        text = input("Bạn: ").strip()
        if text:
            bus.emit_debug("voice", f"Người dùng: {text}", {"source": "keyboard"})
        return text
    except (EOFError, KeyboardInterrupt):
        return None


# Tuần tự hoá agent.run: vòng lặp chính VÀ lịch (thread nền) đều dùng chung -> không bao
# giờ 2 agent.run chạy song song (tránh hỏng bộ nhớ ngắn hạn / tâm trạng).
_AGENT_LOCK = threading.Lock()


def _resolve_ui_command(text, bus):
    """Giải đích UI (`hud` | `avatar`) và payload lệnh giao diện, hoặc (None, None)."""
    named_target = explicit_ui_target(text)
    current_target = (bus.current_ui_target()
                      if hasattr(bus, "current_ui_target") else "avatar")
    # Tên đích rõ ràng luôn thắng lịch sử. Nếu câu chỉ còn "phóng to nó lên",
    # bề mặt gần nhất/đang mở quyết định trước khi luật avatar chung được xét.
    if named_target == "hud":
        return match_hud_command(text), "explicit_hud"
    if named_target == "avatar":
        return match_avatar_command(text), "explicit_avatar"
    ui_cmd = (match_hud_command(text, contextual_target=current_target == "hud")
              or match_avatar_command(text))
    ui_resolution = ("active_hud_surface" if current_target == "hud" and
                     ui_cmd and ui_cmd.get("target") == "hud"
                     else "default_avatar")
    return ui_cmd, ui_resolution


def _try_early_ui_clause(text, bus, proactive, schedule_hud):
    """Lệnh mở/đóng bảng điều khiển hoặc bảng lịch (chạy trước thinking/FAST_COMMANDS)."""
    if proactive:
        return None
    control_action = match_control_panel_command(text)
    if control_action is not None:
        bus.emit_control(control_action)
        return (("Đã mở bảng điều khiển." if control_action == "show"
                 else "Đã đóng bảng điều khiển."), "neutral", None, "fast_local")
    sched_hud_cmd = match_schedule_hud_command(text)
    if sched_hud_cmd is not None and schedule_hud is not None:
        if sched_hud_cmd["action"] == "hide":
            schedule_hud.hide_hud()
            return "Đã đóng bảng lịch.", "neutral", None, "fast_local"
        schedule_hud.open_hud(view=sched_hud_cmd.get("view", "today"))
        return "Đã mở bảng lịch lên màn hình.", "neutral", None, "fast_local"
    return None


def _try_fast_or_ui_clause(agent, text, bus, fast_match, parent_task_id, compound=False,
                           origin="interactive", scheduled_tainted=None):
    """Thử khớp và thực thi một vế fast-path tool hoặc lệnh UI; None nếu để LLM xử lý."""
    fast = fast_match(text) if (fast_match and config.FAST_COMMANDS) else None
    if fast is not None and agent.registry.has(fast[0]):
        channel = ("browser_media" if fast[0] == "browser_media_control" else
                   "iot" if fast[0] in {"control_room_ac", "configure_climate_automation"} else "fast_local")
        if origin == "scheduled_do":
            with _AGENT_LOCK:
                eff_taint = (True if scheduled_tainted is None else bool(scheduled_tainted)) or (
                    getattr(agent, "_nhiem", 0) > 0
                )
                noi = _run_fast(agent, fast, nhiem=eff_taint, fail_closed_on_confirm=True)
        else:
            noi = _run_fast(agent, fast)
        if noi is not None:                     # None = tool cần duyệt -> để agent đi hỏi
            task = _record_task(agent, Task("fast", [noi], parent_task_id=parent_task_id))
            if getattr(noi, "follow_up", None) is not None:
                threading.Thread(target=_follow_up_action, args=(agent, task, noi),
                                 daemon=True, name="action-follow-up").start()
            return noi.render, _result_emotion(noi), task, channel
        return None
    if config.FAST_COMMANDS and fast is None:
        if compound and not has_ui_action_or_target(text):
            return None
        ui_cmd, ui_resolution = _resolve_ui_command(text, bus)
        if ui_cmd is not None:
            bus.emit_ui(**ui_cmd)
            bus.emit_debug("ui", "Áp lệnh giao diện không qua LLM",
                           dict(ui_cmd, resolved_by=ui_resolution),
                           level="SUCCESS")
            print(f"⚡ (giao diện, không qua LLM) {ui_cmd}")
            return _ui_ack(ui_cmd), "happy", None, "fast_local"
    return None


def _run_agent(agent, text, parent_task_id=None, prefix_acks=(),
               origin="interactive", scheduled_tainted=None):
    """Chạy agent.run và gắn kèm các câu xác nhận của vế local/fast (nếu có)."""
    try:
        annotate(channel="agent")
        with _AGENT_LOCK:                       # chống 2 agent.run song song
            if origin == "interactive":
                reply = agent.run(text, parent_task_id=parent_task_id)
            else:
                reply = agent.run(text, parent_task_id=parent_task_id,
                                  origin=origin, scheduled_tainted=scheduled_tainted)
        combined = " ".join(part for part in [*prefix_acks, reply.text] if part).strip()
        return combined, reply.emotion, reply.task
    except Exception as e:
        annotate(outcome="failed", error_type=type(e).__name__)
        logger.error("Lỗi khi chạy agent: %s", e)
        err = "Xin lỗi, có lỗi khi xử lý yêu cầu."
        failed = ActionResult(err, name="agent.run", status="failed",
                              reason="handler_exception", layer="local")
        combined = " ".join([*prefix_acks, err]).strip()
        return combined, "sad", _record_task(
            agent, Task("agent", [failed], parent_task_id=parent_task_id))


@measured("unknown", "response_ready")
def _dispatch(agent, text, bus, fast_match=None, proactive=False, parent_task_id=None,
              schedule_hud=None, origin="interactive", scheduled_tainted=None):
    """Xử lý MỘT câu lệnh -> (response, emotion, task). KHÔNG tự nói (người gọi lo phần NÓI).

    Cùng đường với lượt thường: fast-path giao diện/cuộn/chụp, hoặc agent. Tách ra để
    routine + lịch 'do' tái dùng ĐÚNG pipeline này. `task` là kết quả có cấu trúc
    (spec R1 §6); None với lệnh chỉ đổi giao diện (E4), vốn không có action nào.
    Task fast path và task lỗi được ghi outcome ở đây; lượt Agent tự ghi khi đóng task.
    `parent_task_id`: câu này là một bước của routine/lịch.
    """
    bus.emit_debug("agent", f"Xử lý yêu cầu: {text}", {"proactive": proactive})
    clauses = split_compound_clauses(text) if not proactive else [text]

    if len(clauses) >= 2:
        acks, remaining = [], []
        last_emotion, last_task, last_channel = "neutral", None, "fast_local"
        for clause in clauses:
            hit = _try_early_ui_clause(clause, bus, proactive, schedule_hud)
            if hit is None:
                hit = _try_fast_or_ui_clause(agent, clause, bus, fast_match,
                                             parent_task_id, compound=True)
            if hit is not None:
                resp, emo, task, ch = hit
                if resp:
                    acks.append(resp)
                last_emotion, last_task, last_channel = emo, task, ch
            else:
                remaining.append(clause)
        if acks and not remaining:
            annotate(channel=last_channel)
            return " ".join(acks), last_emotion, last_task
        if acks and remaining:
            bus.emit(state="thinking", text="")
            return _run_agent(agent, "; ".join(remaining),
                              parent_task_id=parent_task_id, prefix_acks=acks)

    early = _try_early_ui_clause(text, bus, proactive, schedule_hud)
    if early is not None:
        resp, emo, task, ch = early
        annotate(channel=ch)
        return resp, emo, task
    # Scheduled action vẫn được thực thi trong DND, nhưng không được lộ trạng thái UI
    # trước gate. Phần thông báo kết quả sẽ đi qua ProactiveDispatcher sau đó.
    if not proactive:
        bus.emit(state="thinking", text="")
    local = _try_fast_or_ui_clause(agent, text, bus, fast_match, parent_task_id, compound=False,
                                   origin=origin, scheduled_tainted=scheduled_tainted)
    if local is not None:
        resp, emo, task, ch = local
        annotate(channel=ch)
        return resp, emo, task
    return _run_agent(agent, text, parent_task_id=parent_task_id,
                      origin=origin, scheduled_tainted=scheduled_tainted)


_ROUTINE_BARRIER_NORM_RE = re.compile(
    r"\b(?:xoa|tat may|khoi dong lai|gui mail|gui email|gui thu|huy|kill|don rac|reboot|shutdown)\b"
)
_ROUTINE_BARRIER_ACCENTED_RE = re.compile(
    r"\b(?:xóa|xoá|đóng|gửi|hủy|huỷ|tắt máy)\b",
    re.IGNORECASE,
)


def _is_barrier_routine_step(step):
    """Bước có khả năng chạm cổng xác nhận/hành động rủi ro -> giữ riêng lượt để tạm dừng đúng chỗ."""
    raw = step or ""
    if _ROUTINE_BARRIER_ACCENTED_RE.search(raw):
        return True
    return bool(_ROUTINE_BARRIER_NORM_RE.search(_norm_text(raw)))


def _is_local_routine_step(step, agent, bus, fast_match, schedule_hud=None):
    """Kiểm tra bước routine có xử lý cục bộ (UI/fast-path) mà không cần LLM hay không."""
    clauses = split_compound_clauses(step)
    compound = len(clauses) >= 2
    registry = getattr(agent, "registry", None)
    for clause in clauses:
        if match_control_panel_command(clause) is not None:
            return True
        if schedule_hud is not None and match_schedule_hud_command(clause) is not None:
            return True
        if config.FAST_COMMANDS:
            fast = fast_match(clause) if fast_match else None
            if fast is not None and registry is not None and registry.has(fast[0]):
                return True
            if fast is None and (not compound or has_ui_action_or_target(clause)):
                if _resolve_ui_command(clause, bus)[0] is not None:
                    return True
    return False


def _can_batch_routine(agent):
    """Chỉ gom bước LLM khi bề mặt tool thấy được nhiều nhóm (`AllTools`/`IndexedTools`), không dùng cho `Router`."""
    if not config.ROUTINE_BATCH_LLM:
        return False
    if not callable(getattr(agent, "run", None)):
        return False
    surface = getattr(agent, "surface", None)
    if surface is None or hasattr(surface, "classify"):
        return False
    return True


def _group_routine_steps(todo, first_step, agent, bus, fast_match, schedule_hud=None):
    """Gom các bước LLM liên tiếp (không phải local fast-path/barrier) thành batch; trả list (kind, start, end, steps)."""
    if not _can_batch_routine(agent):
        return [("single", first_step + i, first_step + i, [step])
                for i, step in enumerate(todo)]

    groups, buf, buf_start = [], [], first_step

    def _flush():
        if not buf:
            return
        if len(buf) == 1:
            groups.append(("single", buf_start, buf_start, list(buf)))
        else:
            groups.append(("batch", buf_start, buf_start + len(buf) - 1, list(buf)))
        buf.clear()

    for i, step in enumerate(todo):
        step_num = first_step + i
        if (_is_local_routine_step(step, agent, bus, fast_match, schedule_hud=schedule_hud)
                or _is_barrier_routine_step(step)):
            _flush()
            groups.append(("single", step_num, step_num, [step]))
        else:
            if not buf:
                buf_start = step_num
            buf.append(step)
    _flush()
    return groups


def _format_routine_batch_prompt(name, batch_steps):
    """Dựng prompt gộp nhiều bước routine vào một lượt Agent để gọi tool song song."""
    lines = "\n".join(f"{i}. {step}" for i, step in enumerate(batch_steps, 1))
    return (
        f"Thực hiện tất cả các bước sau của routine '{name}'. "
        "Hãy gọi toàn bộ công cụ cần thiết trong CÙNG một lượt nếu chúng độc lập nhau, "
        "không bỏ sót bước nào, rồi tổng hợp kết quả ngắn gọn thành một câu trả lời tự nhiên:\n"
        f"{lines}"
    )


def _routine_tail(name, root, steps):
    """Câu kết routine theo `aggregate` của task gốc (spec R1 §6 E7), không theo số
    exception: bước trả lỗi bình thường cũng là bước chưa thành công (K3)."""
    status, reason = root.status, root.reason
    if status in ("verified", "answered") or reason == "legacy_unclassified":
        return f"Đã chạy xong routine {name}.", "happy"
    if status == "dispatched":
        return (f"Đã chạy routine {name}; có bước mới gửi lệnh, chưa kiểm tra được "
                f"kết quả."), "neutral"
    if status == "failed" and not root.legacy:
        # Có bước legacy thì không biết nó thành công hay không -> không nói "không bước nào".
        return f"Routine {name} không có bước nào thành công.", "sad"
    # Nêu đúng bước nào (spec §13: "tail nêu bước 2"), không chỉ đếm.
    chua_dat = [str(t.routine_step) for t in steps
                if t.status not in ("verified", "dispatched", "answered")
                and t.reason != "legacy_unclassified"]
    return (f"Đã chạy routine {name}, nhưng bước {', '.join(chua_dat)} chưa thành công "
            f"hoặc chưa rõ kết quả."), "sad"


def _run_routine(agent, routines, name, bus, synth, voice_io, fast_match=None,
                 schedule_hud=None):
    """Chạy một routine: lặp từng bước (hoặc gom batch bước LLM liên tiếp), ĐỌC kết quả.
    Bước lỗi -> tiếp tục. Bỏ qua bước 'chạy routine ...' để chống đệ quy (v1).

    Trả trạng thái tạm dừng (xem `_routine_steps`) hoặc None khi đã chạy hết.
    """
    r = routines.get(name)
    if r is None:
        _say(synth, bus, f"Chưa có routine tên {name}.", "sad")
        return None
    todo = [s for s in r["steps"] if not match_routine_command(s)]  # chống đệ quy
    return _routine_steps(agent, r["name"], Task("routine"), [], todo,
                          bus, synth, voice_io, fast_match,
                          schedule_hud=schedule_hud)


def _routine_steps(agent, name, root, steps, todo, bus, synth, voice_io, fast_match,
                   first_step=1, schedule_hud=None):
    """Chạy các bước `todo` của routine `name`, gom task con vào `steps`.

    `first_step`: số thứ tự (đếm từ 1) của bước đầu trong `todo`, để câu kết nêu đúng bước.

    Bước cần xác nhận -> DỪNG và trả trạng thái tạm dừng: chạy tiếp thì bước sau sẽ bị
    hiểu là câu trả lời và làm lời hỏi bị hủy ngầm. Vòng nghe giữ trạng thái này và gọi
    `_resume_routine` sau lượt người dùng trả lời (spec R1 §6 E7).
    """
    consumed = 0
    for kind, start, end, chunk_steps in _group_routine_steps(
            todo, first_step, agent, bus, fast_match, schedule_hud=schedule_hud):
        consumed += len(chunk_steps)
        try:
            if kind == "single":
                dispatch_kw = {"parent_task_id": root.task_id}
                if schedule_hud is not None:
                    dispatch_kw["schedule_hud"] = schedule_hud
                response, emotion, task = _dispatch(
                    agent, chunk_steps[0], bus, fast_match, **dispatch_kw)
            else:
                if bus is not None and hasattr(bus, "emit_debug"):
                    bus.emit_debug(
                        "agent",
                        f"Gom bước {start}-{end} của routine '{name}' vào một lượt LLM",
                        {"steps": chunk_steps},
                    )
                if bus is not None and hasattr(bus, "emit"):
                    bus.emit(state="thinking", text="")
                response, emotion, task = _run_agent(
                    agent,
                    _format_routine_batch_prompt(name, chunk_steps),
                    parent_task_id=root.task_id,
                )
        except Exception as e:                 # phòng fast-path ném lỗi -> không vỡ cả routine
            logger.error("Bước routine lỗi (%s): %s", "; ".join(chunk_steps), e)
            task = Task("routine", [ActionResult(
                "", name="routine.step", status="failed", reason="handler_exception",
                layer="local")])
            response = None
        if task is not None:
            task.parent_task_id = root.task_id
            task.routine_step = start if kind == "single" else f"{start}-{end}"
            steps.append(task)
        if response:
            _say(synth, bus, response, emotion or guess_emotion(response))
            if voice_io:
                _flush_mic_after_speaking(voice_io[0])
        if agent.pending is not None:
            rest = todo[consumed:]
            if rest:
                _say(synth, bus, f"Routine {name} tạm dừng ở đây để chờ bạn trả lời; "
                                 f"còn {len(rest)} bước sau.", "neutral")
            return {"name": name, "root": root, "steps": steps, "todo": rest,
                    "waiting": task, "next_step": first_step + consumed,
                    "schedule_hud": schedule_hud}
    _finish_routine(agent, root, steps)
    _say(synth, bus, *_routine_tail(name, root, steps))
    return None


def _finish_routine(agent, root, steps, cancelled_reason=None):
    """Chốt task gốc của routine và ghi outcome. Gom action lúc kết thúc chứ không lúc
    chạy: bước đã duyệt được nối action về sau, ở lượt người dùng trả lời."""
    root.actions = [a for t in steps for a in t.actions]
    if cancelled_reason is not None:
        root.cancel(cancelled_reason)
    _record_task(agent, root)


def _resume_routine(agent, paused, turn_task, bus, synth, voice_io, fast_match=None,
                    schedule_hud=None):
    """Sau lượt trả lời lời hỏi của routine: chạy tiếp, dừng, hoặc bỏ. Trả trạng thái mới.

    Chỉ chạy tiếp khi chính lượt này giải quyết lời hỏi (`turn_task` là task đang chờ).
    Người dùng nói sang chuyện khác -> task chờ `cancelled`, routine bỏ lặng lẽ. Duyệt
    bằng nút panel rồi mới nói việc khác -> cũng bỏ, để bước còn lại không tự chạy sau
    một câu không liên quan.
    """
    if agent.pending is not None:
        return paused
    waiting = paused["waiting"]
    if turn_task is not waiting:
        logger.info("Routine %s bỏ dở: lời hỏi không được trả lời ở lượt này", paused["name"])
        _finish_routine(agent, paused["root"], paused["steps"], "superseded_by_new_request")
        return None
    if waiting.status == "declined":
        # "Không" ở một bước: bước đó declined, các bước sau `not_attempted` với cùng mã
        # `user_declined`, nên task gốc là `partial/user_declined` (spec §6 E7, §13).
        tail = f"Routine {paused['name']} dừng theo ý bạn."
        if paused["todo"]:
            tail += f" {len(paused['todo'])} bước sau chưa chạy."
        skipped = Task("routine", [ActionResult("", name="routine.step", status="not_attempted",
                                                reason="user_declined", layer="local")
                                   for _ in paused["todo"]],
                       parent_task_id=paused["root"].task_id)
        _finish_routine(agent, paused["root"], paused["steps"] + [skipped])
        _say(synth, bus, tail, "neutral")
        return None
    hud = schedule_hud if schedule_hud is not None else paused.get("schedule_hud")
    return _routine_steps(agent, paused["name"], paused["root"], paused["steps"],
                          paused["todo"], bus, synth, voice_io, fast_match,
                          first_step=paused["next_step"], schedule_hud=hud)


def _assistant_loop(agent, bus, synth, voice_io, routines=None, fast_match=None,
                    intervention_gate=None, voice_turn=None, salm_care_response=None,
                    salm_style_command=None, salm_late_night_command=None, camera=None,
                    stop_event=None, input_reader=None, schedule_hud=None):
    """Vòng xử lý (thread nền): nghe/gõ -> agent -> phát trạng thái cho avatar + nói.

    Chu trình half-duplex nghiêm ngặt cho từng lượt: NGHE -> NGHĨ -> NÓI (chặn) ->
    lặng đệm -> mới NGHE lại. Không bao giờ nghe và nói cùng lúc.

    Khi nhập bằng giọng nói và bật REQUIRE_WAKE_WORD: chỉ hành động với câu có chứa
    từ khoá kích hoạt — bỏ qua lời nhạc/clip lọt vào mic (không tự trả lời loạn).

    NGOẠI LỆ — cửa sổ NỐI LỜI: FOLLOW_UP_SECONDS giây ngay sau khi trợ lý trả lời xong,
    câu tiếp theo được nhận thẳng, khỏi gọi tên. Người ta hỏi lại ("thế còn ngày mai?")
    trong vài giây sau câu trả lời, và bắt xưng tên ở đúng nhịp đó nghe như nói với máy.
    Hết cửa sổ, từ khoá bắt buộc trở lại.
    """
    hint = "Đang lắng nghe micro..." if voice_io else "Gõ yêu cầu ở cửa sổ terminal."
    read_input = input_reader or _next_input
    # Wake word chỉ áp dụng cho đầu vào giọng nói (gõ phím là chủ đích rõ ràng rồi).
    gate_wake = bool(voice_io) and config.REQUIRE_WAKE_WORD
    wake_words = parse_wake_words(config.WAKE_WORDS)
    # Barge-in cần: giọng nói + có TTS + có wake word để phân biệt câu ngắt lời.
    bargein = bool(voice_io) and synth is not None and gate_wake and bool(wake_words) \
        and config.BARGE_IN
    # Cửa sổ nối lời chỉ có nghĩa khi từ khoá đang gác cổng; chế độ làm việc đã bỏ gác
    # rồi nên không liên quan.
    follow_up_s = config.FOLLOW_UP_SECONDS if gate_wake else 0
    if gate_wake and wake_words:
        hint += f' (nói "{wake_words[0]}" trước yêu cầu'
        if follow_up_s > 0:
            hint += f'; trong {follow_up_s:g}s sau câu trả lời thì nói thẳng'
        hint += '; hoặc "chế độ làm việc" để khỏi cần gọi tên)'
    bus.emit(state="idle", emotion="neutral", text=hint)

    pending = None          # câu lệnh có sẵn từ barge-in -> bỏ qua bước NGHE ở đầu vòng
    paused_routine = None   # routine dừng ở bước chờ xác nhận (xem `_resume_routine`)
    voice_pending = None    # lệnh giọng SALM/IoT chờ xác nhận (xem `_voice_command_gate`)
    # Chế độ làm việc: TẠM tắt wake word (ra lệnh trực tiếp, không cần gọi tên). Chỉ có
    # nghĩa khi wake word đang được dùng (gate_wake). Đổi bằng giọng nói, không lưu file.
    work_mode = False
    # Mốc trợ lý nói xong lượt gần nhất — gốc tính cửa sổ nối lời. None = chưa nói câu nào.
    answered_at = None
    fails = 0
    while stop_event is None or not stop_event.is_set():
        with measure("turn", "turn", scenario="interactive"):
            # 1) Lấy câu lệnh
            if pending is not None:
                text = pending
                pending = None
                mark("input_ready")
            else:
                try:
                    if voice_io and voice_turn is not None:
                        raw = voice_turn.next_input(lambda: read_input(voice_io, bus))
                    else:
                        raw = read_input(voice_io, bus)
                    if stop_event is not None and stop_event.is_set():
                        break
                    fails = 0
                except Exception as e:   # lỗi thiết bị/mạng: thử lại, không quay vô hạn
                    fails += 1
                    logger.error("Lỗi khi lấy đầu vào (%d/%d): %s", fails, MAX_INPUT_FAILS, e)
                    if fails >= MAX_INPUT_FAILS:
                        print("\nĐầu vào lỗi liên tiếp — dừng nhận lệnh.")
                        break
                    time.sleep(1)
                    continue
                if raw is None:                     # EOF/Ctrl+C -> thoát
                    break
                if raw is _NO_INPUT or not raw:     # không nghe/gõ được gì -> nghe tiếp
                    bus.emit(state="idle")
                    continue
                mark("input_ready")

                # Tính assessment sớm để giữ nguyên metadata STT/VAD, nhưng CHƯA được phát
                # lời hỏi lại. Recovery chỉ có quyền lên tiếng sau khi lượt nói đã vượt qua
                # wake-word gate (hoặc thuộc một ngoại lệ chủ đích như work/follow-up/
                # confirmation). Nếu không, tiếng nền dài chạm max duration sẽ vô tình tạo
                # một đường vòng qua wake word.
                awaiting_confirm = ((agent.pending is not None or voice_pending is not None)
                                    and match_confirmation(raw) is not None)
                assessment = assess_voice_utterance(
                    raw, allow_short_confirmation=awaiting_confirm)
                if raw.lower() in ("thoát", "exit", "quit"):
                    break

                # SALM-1.1 chỉ nhận phản hồi thuộc check-in đang mở (cùng escape hatch bật
                # lại DND). Chỉ đưa transcript đủ chắc vào matcher vì handler có thể commit
                # state; câu không chắc sẽ fail-closed và tiếp tục qua cổng chủ đích bên dưới.
                # unrelated/fail-closed trả None nên câu gốc vẫn đi Agent pipeline.
                if salm_care_response is not None and not assessment.retry:
                    care_reply = salm_care_response(raw)
                    if care_reply:
                        answered_at = _reply_and_idle(
                            synth, bus, voice_io, care_reply, "happy")
                        continue

                # Đang CHỜ xác nhận một hành động khó hoàn tác + câu là 'có'/'không' -> nhận
                # trực tiếp, không cần gọi tên (đối thoại tự nhiên). Câu KHÁC vẫn cần wake word
                # nên không nới lỏng an toàn chung.
                # Mốc BẮT ĐẦU nói, không phải lúc nhận dạng xong: một câu dài (hoặc STT
                # chậm) không được ăn mất cửa sổ nối lời của chính nó.
                onset = voice_io[0].speech_started_at if voice_io else None
                # Đang chờ xác nhận thì cửa sổ nối lời KHÔNG áp cho câu khác 'có'/'không':
                # câu hỏi xác nhận vừa đọc xong nên cửa sổ luôn đang mở, và tiếng video vừa
                # bật hay tiếng nói chuyện bên cạnh sẽ lọt vào như một "yêu cầu mới", hủy
                # ngầm lời hỏi rồi khiến model xem trước lại với tập đích mới (smoke R0.3).
                follow_up = (in_follow_up_window(answered_at, onset or time.monotonic(),
                                                 follow_up_s)
                             and ((agent.pending is None and voice_pending is None)
                                  or awaiting_confirm))

                # Ba đường được miễn từ khoá: chế độ làm việc, câu 'có/không' đang chờ xác
                # nhận, và cửa sổ nối lời ngay sau câu trả lời trước.
                if gate_wake and not work_mode and not awaiting_confirm and not follow_up:
                    matched, remainder = match_wake_word(raw, wake_words)
                    if not matched:
                        print(f"(bỏ qua — không có từ khoá kích hoạt): {raw}")
                        bus.emit_debug("voice", "Bỏ qua câu không có từ khoá kích hoạt",
                                       {"event_code": "wake_word_missing"}, level="DEBUG")
                        bus.emit(state="idle")
                        continue
                    if not remainder:               # chỉ gọi tên, chưa có yêu cầu cụ thể
                        answered_at = _reply_and_idle(
                            synth, bus, voice_io,
                            "Vâng, tôi đang lắng nghe. Xin cho biết chỉ dẫn ạ.")
                        continue
                    text = with_text(raw, remainder)   # giữ confidence/alternatives STT
                else:
                    if follow_up and not work_mode:      # follow_up chỉ bật khi có gác cổng
                        print("↩ (nối lời — trong cửa sổ sau câu trả lời, khỏi gọi tên)")
                    text = raw

                # Đến đây lượt nói đã được xác lập là có chủ đích. Recovery được phép hỏi
                # lại, nhưng không bao giờ có thể tự mở wake-word gate chỉ vì VAD/STT báo
                # câu bị cắt hoặc confidence thấp.
                if assessment.retry:
                    annotate(channel="voice", outcome="fallback")
                    bus.emit_debug(
                        "voice", "Yêu cầu nói lại vì STT không chắc",
                        {"event_code": "repeat_required", "reason_codes": list(assessment.reason_codes)},
                        level="WARNING")
                    answered_at = _reply_and_idle(
                        synth, bus, voice_io, assessment.prompt, "neutral")
                    continue

            # Camera privacy control stays local, including when FAST_COMMANDS is disabled.
            # It runs only after the same wake-word and STT certainty gates as normal input.
            camera_off, remaining_request = extract_camera_off_command(text, wake_words)
            if camera_off:
                camera_reply = turn_off_webcam(camera)
                _record_reply(agent, "camera", camera_reply)
                if camera_reply.is_error:
                    bus.emit_debug("camera", "Không thể tắt webcam bằng giọng nói", {
                        "reason": camera_reply.reason}, level="ERROR")
                answered_at = _reply_and_idle(synth, bus, voice_io, camera_reply,
                                              _result_emotion(camera_reply, "neutral"))
                if not remaining_request:
                    continue
                bus.emit_debug("camera", "Đã xử lý vế tắt webcam trong câu ghép", {
                    "has_remaining_request": True})
                text = remaining_request

            # 1b) CHUYỂN CHẾ ĐỘ nghe (chỉ khi wake word đang được dùng): "chế độ làm việc"
            # tắt wake word để ra lệnh trực tiếp; "chế độ bình thường" bật lại.
            if gate_wake:
                mode = match_mode_command(text)
                if mode is not None:
                    work_mode = (mode == "work")
                    if intervention_gate is not None:
                        intervention_gate.set_work_mode(work_mode)
                    msg = ("Đã bật chế độ làm việc. Bạn ra lệnh trực tiếp, không cần gọi tên tôi nữa."
                           if work_mode else
                           "Đã trở lại chế độ bình thường. Hãy gọi tên tôi trước mỗi yêu cầu.")
                    answered_at = _reply_and_idle(synth, bus, voice_io, msg)
                    continue

            # Lệnh giọng SALM/IoT đang chờ xác nhận: "có" chạy đúng câu đã hỏi (dạng chữ,
            # nên không bị hỏi lại), "không" bỏ, câu khác thì bỏ chờ và xử lý như yêu cầu mới.
            if voice_pending is not None:
                asked, voice_pending = voice_pending, None
                decision = match_confirmation(text)
                if decision == "no":
                    _record_task(agent, Task("voice", [ActionResult(
                        "", name="voice.confirm", status="declined", reason="user_declined",
                        layer="local")]))
                    answered_at = _reply_and_idle(synth, bus, voice_io,
                                                  "Rõ, tôi đã hủy thao tác này ạ.", "neutral")
                    continue
                if decision == "yes":
                    if time.monotonic() - asked["asked_at"] > CONFIRMATION_TTL_S:
                        answered_at = _reply_and_idle(
                            synth, bus, voice_io, "Lời hỏi lúc nãy đã quá 60 giây nên tôi "
                            "chưa thực hiện tác vụ nào. Xin vui lòng yêu cầu lại giúp tôi ạ.", "neutral")
                        continue
                    text = asked["text"]
            gate = _voice_command_gate(text, agent, fast_match)
            if gate is not None:
                kind, prompt = gate
                if kind == "confirm":
                    voice_pending = {"text": str(text), "asked_at": time.monotonic()}
                annotate(channel="voice", outcome="awaiting_confirmation")
                answered_at = _reply_and_idle(synth, bus, voice_io, prompt, "neutral")
                continue

            # SALM-2 chỉ nhận lệnh chỉnh phong cách SAU wake-word gate. Ngoại lệ duy nhất
            # là response window của check-in, đã được runtime xử lý ở try_care_response.
            if salm_style_command is not None:
                style_reply = salm_style_command(text)
                if style_reply:
                    _record_reply(agent, "salm", style_reply)
                    answered_at = _reply_and_idle(
                        synth, bus, voice_io, style_reply, _result_emotion(style_reply))
                    continue

            # Late-night Care là policy tường minh, cùng đi qua wake-word gate như các lệnh
            # SALM khác. Matcher hẹp để câu kể "hôm nay làm việc khuya" vẫn đến Agent.
            if salm_late_night_command is not None:
                late_reply = salm_late_night_command(text)
                if late_reply:
                    _record_reply(agent, "salm", late_reply)
                    annotate(channel="fast_local")
                    answered_at = _reply_and_idle(
                        synth, bus, voice_io, late_reply, _result_emotion(late_reply))
                    continue

            # 1c) CHỈNH TÍNH CÁCH bằng lời (học tường minh): "vui tính hơn", "nghiêm túc hơn",
            # "reset tính cách". Áp thẳng lên núm (có biên) + cập nhật baseline tâm trạng.
            if agent.persona is not None:
                pcmd = match_persona_command(text)
                if pcmd is not None:
                    if pcmd.get("reset"):
                        agent.persona.reset_traits()
                    else:
                        agent.persona.adjust(pcmd["trait"], pcmd["delta"])
                    if agent.mood is not None:
                        agent.mood.set_baseline(agent.persona.baseline_valence(),
                                                agent.persona.baseline_arousal())
                    answered_at = _reply_and_idle(synth, bus, voice_io, pcmd["say"])
                    continue

            # 1d) CHẠY ROUTINE bằng lời: "chạy routine X" -> lặp từng bước qua _dispatch.
            if routines is not None:
                rname = match_routine_command(text)
                if rname is not None:
                    if not controls.get("feature.task", True):
                        answered_at = _reply_and_idle(synth, bus, voice_io, "Routine đang tắt trong bảng điều khiển.")
                        continue
                    paused_routine = _run_routine(agent, routines, rname, bus, synth,
                                                  voice_io, fast_match,
                                                  schedule_hud=schedule_hud)
                    answered_at = time.monotonic()
                    bus.emit(state="idle")
                    continue

            # 2) NGHĨ — qua _dispatch (fast-path giao diện/cuộn/chụp, hoặc agent)
            response, emotion, turn_task = _dispatch(agent, text, bus, fast_match,
                                                schedule_hud=schedule_hud)

            # 3) NÓI — có barge-in (vừa nói vừa nghe wake word) hoặc chặn như cũ
            print(f"Trợ lý: {response}\n")
            emo = emotion or guess_emotion(response)
            if bargein:
                pending = _speak_and_watch(synth, bus, response, emo, voice_io, wake_words)
            else:
                _say(synth, bus, response, emo)     # chặn tới khi nói xong

            # Chỉ sau khi nói/ngắt xong mới dọn mic + mở lại vòng nghe (chống vọng âm).
            if voice_io:
                _flush_mic_after_speaking(voice_io[0])
            if paused_routine is not None:
                paused_routine = _resume_routine(agent, paused_routine, turn_task, bus,
                                                 synth, voice_io, fast_match,
                                                 schedule_hud=schedule_hud)
            answered_at = time.monotonic()      # mở cửa sổ nối lời cho lượt kế
            bus.emit(state="idle")

    if voice_io:
        voice_io[0].close()
    if intervention_gate is not None:
        intervention_gate.set_work_mode(False)
    bus.emit(state="idle", text="Đã dừng nhận lệnh.")
    print("\n(Đã dừng nhận lệnh. Đóng cửa sổ avatar để thoát hẳn.)")


def _make_browser_bridge():
    """Dựng + khởi động cầu nối Chrome nếu bật (BROWSER_BRIDGE_ENABLED). Lỗi/thiếu
    'websockets' -> trả None (agent chạy bình thường, chỉ thiếu điều khiển Chrome)."""
    if not config.BROWSER_BRIDGE_ENABLED:
        return None
    try:
        from services.browser_bridge import BrowserBridge
        from services.browser_profiles import BrowserProfileStore
        bridge = BrowserBridge(host=config.BROWSER_BRIDGE_HOST,
                               port=config.BROWSER_BRIDGE_PORT,
                               token=config.BROWSER_BRIDGE_TOKEN,
                               profiles=BrowserProfileStore(config.BROWSER_PROFILES_PATH or None))
        if bridge.start():
            print(f"🌐 Cầu nối Chrome bật ở ws://{config.BROWSER_BRIDGE_HOST}:"
                  f"{config.BROWSER_BRIDGE_PORT} (chờ extension).")
            return bridge
    except Exception as e:
        logger.warning("Không bật được cầu nối Chrome: %s", e)
    return None


def _ui_ack(ui):
    """Câu xác nhận ngắn cho lệnh chỉnh giao diện, không qua LLM."""
    if ui.get("target") == "hud":
        if "scale" in ui and ui.get("scale") == 1.0:
            return "Đã đưa bảng thông tin về kích thước mặc định."
        if ui.get("scale_delta", 0) < 0:
            return "Đã thu nhỏ bảng thông tin."
        if ui.get("scale_delta", 0) > 0:
            return "Đã phóng to bảng thông tin."
        return "Đã điều chỉnh kích thước bảng thông tin."
    if ui.get("scale_delta", 0) < 0:
        return "Đã thu nhỏ avatar."
    if ui.get("scale_delta", 0) > 0:
        return "Đã phóng to avatar."
    if ui.get("opacity_delta", 0) < 0:
        return "Đã làm mờ hơn."
    if ui.get("opacity_delta", 0) > 0:
        return "Đã làm rõ hơn."
    return "Đã cập nhật giao diện."


# Nói câu sửa khi hậu kiểm nền thấy kết quả mâu thuẫn với điều vừa nói. `main()` nối vào
# ProactiveDispatcher để đi qua cùng cổng DND với mọi lời chủ động khác (spec §12).
_correction_sink = None


def _set_correction_sink(say):
    global _correction_sink
    _correction_sink = say


def _follow_up_action(agent, task, action):
    """Hậu kiểm nền của một action fast path: cập nhật status/bằng chứng rồi ghi lại task.

    `verified` muộn hoặc vẫn chưa rõ: chỉ cập nhật, không nói lại. Mâu thuẫn (video vẫn
    phát sau lệnh tạm dừng): một câu sửa ngắn qua cổng chủ động.
    """
    try:
        status, reason, correction, evidence = action.follow_up()
    except Exception as e:
        logger.warning("Hậu kiểm nền lỗi: %s", e)
        return
    action.status, action.reason = status, reason
    action.evidence = tuple(action.evidence) + tuple(evidence)
    action.side_effect_possible = status != "verified"
    action.ended_at = time.monotonic()
    logger.info("Hậu kiểm %s -> %s/%s", action.name, status, reason)
    _record_task(agent, task)
    if correction and _correction_sink is not None:
        _correction_sink(correction)


def _risky_intent(text, agent, fast_match):
    """Ý định rủi ro cao của một câu theo matcher tất định (SALM, IoT), hoặc None.

    Ý định gồm cả tham số, để hai cách nghe cùng hành động nhưng khác giờ/phòng/mức vẫn là
    hai ý định khác nhau; còn nhiều cách viết cùng một hệ quả thì trùng nhau (R3.1).
    """
    late = match_late_night_command(text)
    if late and late["action"] not in ("no_change", "show", "need_cutoff"):
        return ("late_night", late["action"], late.get("cutoff_minute"), late.get("minutes"))
    style = match_care_style_command(text)
    if style and style["action"] != "show":
        return ("care_style", style["action"],
                tuple(sorted((style.get("changes") or {}).items())))
    fast = fast_match(text) if (fast_match and config.FAST_COMMANDS) else None
    registry = getattr(agent, "registry", None)
    if fast and registry is not None and registry.has(fast[0]) and registry.get(fast[0]).persistent:
        return ("fast", fast[0], tuple(sorted((fast[1] or {}).items())))
    return None


def _voice_command_gate(text, agent, fast_match):
    """Cổng lệnh giọng rủi ro cao đi đường tất định (R3.2, chính sách nền tảng §5.2).

    Trả None (cho chạy), ("repeat", câu) khi các bản STT dẫn tới hành động/tham số khác
    nhau, hoặc ("confirm", câu) khi confidence < 0.70 hoặc thiếu điểm. Gõ phím không qua
    cổng này. Bản STT không khớp lệnh nào không bị tính là một cách hiểu khác.
    """
    if not isinstance(text, VoiceUtterance):
        return None
    primary = _risky_intent(text, agent, fast_match)
    if primary is None:
        return None
    others = {_risky_intent(alt, agent, fast_match) for alt in text.alternatives if alt}
    if any(intent is not None and intent != primary for intent in others):
        return ("repeat", "Tôi chưa chắc bạn muốn chỉnh thế nào. Bạn nói lại rõ giúp tôi nhé.")
    if voice_unsure(text):
        return ("confirm", f"Tôi chưa chắc đã nghe đúng: “{text}”. Bạn muốn tôi làm vậy "
                           "không? Nói 'có' hoặc 'không'.")
    return None


def _record_task(agent, task):
    """Ghi outcome một task qua sink của agent (R1.4); không có sink thì bỏ qua. Trả task."""
    sink = getattr(agent, "task_sink", None)
    if sink is not None and task is not None:
        sink.record(task)
    return task


def _record_reply(agent, entry_point, reply):
    """Câu trả lời của API miền (SALM, webcam) là ActionResult -> ghi một task."""
    if isinstance(reply, ActionResult):
        _record_task(agent, Task(entry_point, [reply]))


def _run_from_panel(agent, name, arguments):
    """Callback panel đi cùng adapter với lượt Agent (spec R1 §6 E10) -> Task|None."""
    if not agent.registry.has(name):        # feature đang tắt: panel bỏ qua lặng lẽ
        return None
    result = agent.registry.run_result(name, arguments)
    if result.is_error:
        logger.warning("Panel %s(%s) -> %s/%s", name, arguments, result.status, result.reason)
    return _record_task(agent, Task("panel", [result]))


def _result_emotion(reply, ok="happy"):
    """Cảm xúc khi đọc một kết quả: lỗi thì đừng tỏ ra vui. Chuỗi thường giữ `ok`."""
    return "sad" if getattr(reply, "is_error", False) else ok


# Trạng thái action có trong từ vựng outcome của telemetry (`utils/telemetry.OUTCOMES`).
_TELEMETRY_STATUSES = frozenset({"verified", "dispatched", "unknown", "failed", "refused"})


@measured("tool", "fast_handler")
def _run_fast(agent, fast, *, nhiem=False, fail_closed_on_confirm=False):
    """Chạy thẳng một tool (fast-path), không qua LLM. Trả `ActionResult` mà câu của nó
    là lời để nói (spec R1 §6 E3).

    Trả None nếu tool cần người dùng duyệt: fast-path không có chỗ để hỏi, nên nhường lượt
    cho đường LLM — ở đó agent hoãn hành động và hỏi đúng luồng xác nhận. Không luật nào
    hiện nay khớp ra tool cần duyệt, nhưng chỉ cần thêm một luật khớp ra `close_app` là
    tình huống này thành thật; chặn ở đây thì nó không bao giờ thành lỗ hổng.
    """
    tool_name, tool_args = fast
    if tool_name == "browser_media_control":
        # Fast path chỉ chờ read-back 150 ms; phần còn lại hậu kiểm ở nền (spec §12, D7).
        tool_args = dict(tool_args, _readback_s=FAST_MEDIA_READBACK_S)
    try:
        out = (agent.registry.run_result(tool_name, tool_args, nhiem=True)
               if nhiem else agent.registry.run_result(tool_name, tool_args))
    except NeedsConfirmation:
        if fail_closed_on_confirm:
            return ActionResult(
                "Tôi chưa thực hiện vì lệnh hẹn yêu cầu xác nhận hoặc không đủ quyền an toàn.",
                name=tool_name, status="refused", reason="policy_refused", layer="local",
            )
        annotate(outcome="awaiting_confirmation")
        logger.info("Fast-path %s cần xác nhận -> nhường cho đường LLM.", tool_name)
        return None
    if not out.legacy and out.status in _TELEMETRY_STATUSES:
        annotate(outcome=out.status)
    print(f"⚡ (chạy nhanh, không qua LLM) {tool_name} → {out.status}/{out.reason}")
    if out.reason == "handler_exception":
        # Chuỗi exception là chi tiết nội bộ, không đọc thành tiếng cho người dùng.
        logger.error("Lỗi chạy nhanh %s: %s", tool_name, out.render)
        return out.with_render("Xin lỗi, có lỗi khi thực hiện.")
    if out.status == "refused":
        return out
    if tool_name == "control_room_ac":
        return out.with_render(describe_ac_result(out, tool_args))
    if tool_name == "configure_climate_automation":
        return out.with_render(describe_automation_result(out))
    return out


def _make_screen_controller():
    """Dựng ScreenController nếu bật + LLM local. Trả None nếu tắt hoặc LLM online.

    BẢO MẬT: nội dung màn hình (chữ OCR) sẽ được đưa cho LLM. Chỉ cho phép khi LLM
    là local (ollama) để nội dung KHÔNG rời máy; dùng LLM online -> từ chối bật.
    """
    if not config.SCREEN_CONTROL_ENABLED:
        return None
    if (config.LLM_PROVIDER or "").lower() != "ollama":
        msg = ("⚠ Điều khiển màn hình cần LLM LOCAL (ollama) để nội dung không rời máy "
               f"— đã BỎ QUA (LLM_PROVIDER={config.LLM_PROVIDER}).")
        logger.warning(msg)
        print(msg)
        return None
    try:
        from actions.screen_control import ScreenController
        sc = ScreenController(save_dir=config.SCREEN_CAPTURE_DIR or None,
                              tesseract_cmd=config.TESSERACT_CMD or None)
        print("🖥 Điều khiển màn hình: BẬT (local, offline).")
        return sc
    except Exception as e:
        logger.warning("Không bật được điều khiển màn hình: %s", e)
        return None


def _frame_reminder(message):
    """Bọc nội dung nhắc thành câu RÕ RÀNG là 'lời nhắc' — để không nghe như trợ lý đang
    tự thực thi lệnh hay báo lỗi (vd nội dung 'mở Claude' đọc trơn dễ hiểu nhầm)."""
    msg = (message or "").strip().rstrip(".!?").strip()
    if not msg:
        return "Đến giờ rồi, bạn có một lời nhắc."
    return f"Đến giờ rồi, bạn nhờ tôi nhắc: {msg}."


def _compose_brief(profile, tasks, scheduler_core=None):
    """Soạn nội dung bản tin sáng: chào + thời tiết + việc hôm nay. (Không qua agent/LLM.)"""
    parts = ["Chào buổi sáng!"]
    try:
        loc = (profile.get_default_location() if profile else None) or config.WEATHER_DEFAULT_LOCATION
        from actions.weather import get_weather
        parts.append(get_weather(loc))
    except Exception as e:
        logger.warning("Bản tin sáng: không lấy được thời tiết: %s", e)
    if isinstance(scheduler_core, SchedulerService):
        task_titles = [
            it.title for it in scheduler_core.list_items(kind="TASK")
            if it.status in ("UNSCHEDULED", "SCHEDULED")
        ]
    else:
        task_titles = [t["text"] for t in (tasks.list() if tasks else [])]
    if task_titles:
        parts.append(f"Hôm nay bạn có {len(task_titles)} việc cần làm: "
                     + "; ".join(task_titles) + ".")
    else:
        parts.append("Hôm nay bạn chưa có việc nào cần làm.")
    return " ".join(parts)


def _global_proactive_blocked(dispatcher):
    gate = getattr(dispatcher, "gate", None)
    return bool(gate is not None and gate.reasons("global"))


def _submit_proactive_speech(dispatcher, synth, bus, text, emotion, kind,
                             on_delivered=None, on_drop=None):
    """Đưa một lời chủ động qua gate duy nhất; gate đóng thì bỏ, không xếp backlog."""
    cancelled = threading.Event()
    finished = threading.Event()
    done_lock = threading.Lock()

    def finish_once(cb, *args):
        with done_lock:
            if finished.is_set():
                return
            finished.set()
        if cb is not None:
            cb(*args)

    def present():
        if cancelled.is_set() or _global_proactive_blocked(dispatcher):
            finish_once(on_drop, "dnd")
            return
        resolved = text() if callable(text) else text
        if cancelled.is_set() or _global_proactive_blocked(dispatcher):
            finish_once(on_drop, "dnd")
            return
        _say(synth, bus, resolved, emotion, proactive=True)
        bus.emit(state="idle", proactive=True)
        finish_once(on_delivered)

    def cancel():
        cancelled.set()
        if synth is not None:
            synth.stop()

    accepted = bool(dispatcher.submit(Intervention(
        kind=kind, scope="global", present=present, cancel=cancel,
        on_drop=lambda: finish_once(on_drop, "dnd"),
    )))
    if not accepted:
        finish_once(on_drop, "dnd")
    return accepted


def _start_with_greeting(dispatcher, synth, bus, on_complete,
                         welcome_dialogue=None):
    """Đợi giọng chính sẵn sàng, chào xong mới mở input để tránh mic tự thu lời chào.

    Gate chặn hoặc item bị drop giữa queue vẫn phải gọi ``on_complete`` đúng một lần;
    lời chào không bao giờ được biến thành blocker khiến trợ lý không nhận lệnh. VieNeu
    nạp ở nền; chờ xảy ra trong dispatcher thread, không chặn Tk mainloop.
    """
    completed = threading.Event()
    cancelled = threading.Event()
    complete_lock = threading.Lock()

    def complete_once():
        with complete_lock:
            if completed.is_set():
                return
            completed.set()
        on_complete()

    def present():
        try:
            if synth is None:
                logger.warning("Bỏ lời chào khởi động: TTS không khả dụng.")
                return
            waiter = getattr(synth, "wait_until_voice_ready", None) if synth else None
            if waiter is not None and not waiter(STARTUP_GREETING_VOICE_TIMEOUT_S):
                logger.warning("Bỏ lời chào khởi động: giọng chính nạp lỗi hoặc chưa "
                               "sẵn sàng trong %.0fs.",
                               STARTUP_GREETING_VOICE_TIMEOUT_S)
                return
            if cancelled.is_set():
                return
            text = (welcome_dialogue.generate("startup")
                    if welcome_dialogue is not None else STARTUP_GREETING_TEXT)
            if cancelled.is_set() or _global_proactive_blocked(dispatcher):
                return
            _say(synth, bus, text, "happy", proactive=True)
            bus.emit(state="idle", proactive=True)
        finally:
            complete_once()

    def cancel():
        cancelled.set()
        if synth is not None:
            synth.stop()

    accepted = dispatcher.submit(Intervention(
        kind="startup_greeting", scope="global", present=present,
        cancel=cancel,
        on_drop=complete_once))
    if not accepted:
        complete_once()
    return accepted


def _finish_schedule(agent, root, step):
    """Task gốc của một lệnh lịch 'do' mang action của bước con (spec §6 E8)."""
    root.actions = list(step.actions) if step is not None else []
    logger.info("Lịch 'do' -> %s/%s", root.status, root.reason)
    _record_task(agent, root)


def _stale_reminder(agent, bus, message):
    """Lời nhắc bị chặn quá hạn: chỉ hiện chữ (D6), outcome `cancelled/suppressed_by_dnd`."""
    bus.emit(text=f"Lời nhắc đã lỡ trong lúc không làm phiền: {message}", proactive=True)
    task = Task("schedule", [ActionResult("", name="schedule.remind", status="not_attempted",
                                          reason="suppressed_by_dnd", layer="local")])
    task.cancel("suppressed_by_dnd")
    _record_task(agent, task)


def _fire_core_reminder(dispatcher, synth, bus, scheduler_service, reminder, item,
                        closing_event=None, schedule_hud=None,
                        reminder_engine=None, agent=None):
    """Phát nhắc nhở từ ReminderEngine qua InterventionGate; trả False nếu bị gate chặn."""
    scheduler_service.target_resolver.remember(item_id=item.id, reminder_id=reminder.id)
    if schedule_hud is not None:
        schedule_hud.refresh_if_open()
    if closing_event is not None and closing_event.is_set():
        return False
    if _global_proactive_blocked(dispatcher):
        return False
    print(f"\n🔔 Nhắc: {item.title}")
    if reminder_engine is None:
        return bool(_submit_proactive_speech(
            dispatcher, synth, bus, _frame_reminder(item.title), "happy", "scheduled_reminder"))

    def _on_drop(_reason="dnd"):
        if reminder_engine.defer_due_to_dnd(reminder.id) == "missed_dnd":
            _stale_reminder(agent, bus, item.title)

    _submit_proactive_speech(
        dispatcher, synth, bus, _frame_reminder(item.title), "happy", "scheduled_reminder",
        on_delivered=lambda: reminder_engine.mark_fired(reminder.id),
        on_drop=_on_drop,
    )
    return "deferred_async"


def _handle_missed_core_reminders(dispatcher, synth, bus, scheduler_service,
                                  summary_text, missed_reminders=None,
                                  closing_event=None, schedule_hud=None):
    """Báo tóm tắt nhắc nhở đã lỡ (quá misfire_grace_min) lên bus + giọng nói."""
    if missed_reminders:
        last_rem = missed_reminders[-1]
        scheduler_service.target_resolver.remember(
            item_id=last_rem.item_id, reminder_id=last_rem.id)
    if schedule_hud is not None:
        schedule_hud.refresh_if_open()
    if closing_event is not None and closing_event.is_set():
        return
    bus.emit(text=summary_text, proactive=True)
    _submit_proactive_speech(
        dispatcher, synth, bus, summary_text, "neutral", "missed_reminders_summary")


def _run_scheduled(bus, synth, agent, dispatcher, message, kind, fast_match=None,
                   task_id=None, tainted_at_schedule=True):
    """Callback khi một mục lịch tới hạn. kind='do' -> THỰC THI lệnh qua _dispatch (có khoá
    trong _dispatch chống chạy song song vòng lặp chính); 'remind' -> chỉ đọc lời nhắc.

    Trả False khi lời nhắc bị gate chặn để scheduler hoãn lại (spec R1 §6 E8). Lệnh 'do'
    luôn trả None: lệnh đã chạy, hoãn là chạy lại side effect.
    """
    if kind == "do":
        print(f"\n⏰ Thực thi theo lịch: {message}")
        root = Task("schedule", task_id=task_id)       # id cấp lúc hẹn, qua được restart
        response, emotion, task = _dispatch(
            agent, message, bus, fast_match, proactive=True, parent_task_id=root.task_id,
            origin="scheduled_do", scheduled_tainted=tainted_at_schedule,
        )
        _finish_schedule(agent, root, task)
        _submit_proactive_speech(dispatcher, synth, bus, response,
                                 emotion or guess_emotion(response), "scheduled_result")
        return None
    print(f"\n🔔 Nhắc: {message}")
    # Lời nhắc là lời nói, không phải action (spec §6 E9): không ghi outcome khi phát.
    return bool(_submit_proactive_speech(dispatcher, synth, bus, _frame_reminder(message),
                                         "happy", "scheduled_reminder"))


def main():
    print("=== Trợ lý AI: agent + avatar + giọng nói (khởi chạy hợp nhất) ===")

    bus = AssistantBus()
    # Debug is session-only: a prior control setting must not reopen its
    # diagnostic window or image preview on the next ordinary launch.
    debug_enabled = config.DEBUG_PANEL_ENABLED or "--debug-panel" in sys.argv[1:]
    config.DEBUG_PANEL_ENABLED = bool(debug_enabled)
    bus.set_debug_enabled(debug_enabled)
    debug_state = threading.Event()
    if debug_enabled:
        debug_state.set()

    def emit_debug_if_enabled(category, message, data=None, level="INFO"):
        if debug_state.is_set():
            bus.emit_debug(category, message, data, level=level)

    debug_log_handler = None
    if debug_enabled:
        from utils.debug import install_bus_log_handler
        debug_log_handler = install_bus_log_handler(bus)
        bus.emit_debug("system", "Khởi động trợ lý với panel debug", {
            "python": sys.version.split()[0],
            "input_mode": config.INPUT_MODE,
            "llm_provider": config.LLM_PROVIDER,
        })

    try:
        llm = build_default_llm_client()
    except RuntimeError as e:
        print(f"Không khởi tạo được LLM: {e}")
        if debug_log_handler is not None:
            from utils.debug import uninstall_bus_log_handler
            uninstall_bus_log_handler(debug_log_handler)
        return

    database = None
    if config.DATA_DATABASE_ENABLED and config.DATA_DATABASE_PATH:
        try:
            database = LocalDatabase(config.DATA_DATABASE_PATH)
            logger.info("SQLite local data store sẵn sàng: %s", config.DATA_DATABASE_PATH)
        except Exception as e:
            logger.warning("Không mở được SQLite; tạm dùng kho file cũ: %s", e)

    profile = UserProfile(config.USER_PROFILE_PATH or None, database=database)
    # Persona là nguồn giọng CHUNG cho Agent lẫn mọi lane phát lời SALM. Khởi tạo trước
    # SALM để greeting/check-in không dựng một nhân cách thứ hai bằng prompt riêng.
    persona = mood = None
    if config.PERSONA_ENABLED:
        persona = PersonaState(config.PERSONA_PATH or None, provider=config.LLM_PROVIDER)
        mood = MoodState(baseline_valence=persona.baseline_valence(),
                         baseline_arousal=persona.baseline_arousal())
    synth = _make_speaker()
    voice_turn = _VoiceTurnCoordinator()
    app_closing = threading.Event()
    camera = None
    welcome_dialogue = WelcomeDialogue(
        llm if config.SALM_LIFECYCLE_GREETING_LLM_ENABLED else None,
        timeout_seconds=config.SALM_WELCOME_LLM_TIMEOUT_SECONDS,
        address_form_provider=profile.get_address_form,
        persona_context_provider=(persona.render if persona is not None else None),
        proactive_text_provider=(persona.proactive_text if persona is not None else None))

    camera_return_mode = (config.CAMERA_WORKSTATION_RETURN_MODE.strip().lower()
                          if config.SALM_ENABLED and config.SALM_WELCOME_BACK_ENABLED and config.CAMERA_RETURN_ENABLED
                          else "shadow")
    camera_welcome_dialogue = None
    if camera_return_mode == "llm":
        try:
            camera_welcome_client = build_camera_welcome_client(config)
        except Exception as exc:
            camera_welcome_client = None
            if debug_state.is_set():
                bus.emit_debug("camera", "Camera welcome LLM unavailable", {
                    "error": type(exc).__name__}, level="WARNING")
        camera_welcome_dialogue = CameraReturnWelcome(
            camera_welcome_client,
            budget_path=config.CAMERA_WELCOME_LLM_BUDGET_PATH,
            timeout_seconds=config.CAMERA_WELCOME_LLM_TIMEOUT_SECONDS,
            min_interval_seconds=config.CAMERA_WELCOME_LLM_MIN_INTERVAL_SECONDS,
            max_per_hour=config.CAMERA_WELCOME_LLM_MAX_PER_HOUR,
            max_per_day=config.CAMERA_WELCOME_LLM_MAX_PER_DAY,
            address_form_provider=profile.get_address_form,
            persona_context_provider=(persona.render if persona is not None else None),
            proactive_text_provider=(persona.proactive_text if persona is not None else None),
            debug=emit_debug_if_enabled)

    # Mọi output KHÔNG do người dùng vừa yêu cầu đều đi qua đúng một cổng. Trạng thái
    # thinking/speaking của luồng trực tiếp đóng cổng; event do dispatcher tự phát được
    # đánh dấu proactive để không tự triệt tiêu chính mình.
    intervention_gate = InterventionGate(salm_enabled=config.SALM_ENABLED)
    bus.subscribe_state(intervention_gate.set_assistant_state)
    proactive_dispatcher = ProactiveDispatcher(intervention_gate)
    proactive_dispatcher.start()

    scheduler = ReminderScheduler()      # notify + start() đặt SAU khi có agent (lịch 'do' cần agent)
    scheduler_store = None
    reminder_engine = None
    scheduler_service = None
    if config.SCHEDULER_DB_PATH:
        try:
            scheduler_store = SchedulerStore(config.SCHEDULER_DB_PATH)
            scheduler_store.migrate_legacy_json(
                tasks_path=(config.TASKS_PATH or None),
                reminders_path=scheduler.store_path,
            )
            reminder_engine = ReminderEngine(scheduler_store)
            scheduler_service = SchedulerService(
                scheduler_store, reminder_engine=reminder_engine
            )
            logger.info("Context-Aware Scheduling Core sẵn sàng: %s", config.SCHEDULER_DB_PATH)
        except Exception as e:
            logger.warning("Không khởi tạo được Scheduling Core; dùng lịch cũ: %s", e)
            scheduler_store = None
            reminder_engine = None
            scheduler_service = None

    browser = _make_browser_bridge()
    screen = _make_screen_controller()

    # SALM là feature nền (không phải LLM tool): ownership nằm trọn trong
    # `features/salm`, app.py chỉ làm composition root và quản lý start/stop.
    def _desktop_return_welcome(_event):
        _submit_proactive_speech(
            proactive_dispatcher, synth, bus,
            lambda: welcome_dialogue.generate("return"),
            "happy", "welcome_back")

    def _camera_return_welcome(request):
        # Submit only a callback here: presence inference never waits for I/O or TTS.
        cancelled = threading.Event()
        token = ("camera_return", request.absence_episode_id)

        def report(message, reason=None):
            if debug_state.is_set():
                data = {"episode_id": request.absence_episode_id}
                if reason is not None:
                    data["reason"] = reason
                bus.emit_debug("camera", message, data)

        def eligible():
            return (not cancelled.is_set() and not app_closing.is_set() and
                    not _global_proactive_blocked(proactive_dispatcher) and
                    camera is not None and camera.camera_role == "workstation_facing" and
                    camera.visual_input_active() and
                    return_coordinator.camera_request_current(request))

        def deliver():
            if not eligible():
                report("Camera welcome dropped", "stale_or_cancelled")
                return
            text = (camera_welcome_dialogue.generate(request, is_allowed=eligible)
                    if camera_welcome_dialogue is not None else
                    welcome_fallback("return", profile.get_address_form()))
            if not text or not eligible():
                report("Camera welcome output dropped", "stale_cancelled_or_duplicate")
                return
            report("Camera welcome submitted to speech")
            _say(synth, bus, text, "happy", proactive=True)
            bus.emit(state="idle", proactive=True)

        def present():
            if not eligible():
                report("Camera welcome dropped", "stale_or_cancelled")
                return
            if voice_io:
                if not voice_turn.present(token, deliver):
                    report("Camera welcome dropped", "user_input_priority")
            else:
                deliver()

        def cancel():
            cancelled.set()
            if synth is not None:
                synth.stop()

        def drop():
            cancelled.set()
            report("Camera welcome dropped", "dispatcher_gate")

        submitted = proactive_dispatcher.submit(Intervention(
            kind="camera_welcome_back", scope="global", present=present,
            cancel=cancel, on_drop=drop))
        if not submitted:
            report("Camera welcome not submitted", "dispatcher_gate")
        return submitted

    return_coordinator = WorkstationReturnCoordinator(
        mode=camera_return_mode,
        on_camera_welcome=_camera_return_welcome,
        on_desktop_welcome=_desktop_return_welcome,
        debug=emit_debug_if_enabled)
    salm = None
    if config.SALM_ENABLED:
        try:
            def on_return(_event):
                return_coordinator.on_desktop_return(_event)

            def on_checkin(action, decision, text):
                token = decision.candidate_id
                if action == "cancel":
                    voice_turn.cancel(
                        token, (lambda: synth.stop()) if synth is not None else None)
                    bus.emit(state="idle", proactive=True)
                    return True
                if synth is None:
                    return False

                def speak():
                    _say(synth, bus, text, "happy", proactive=True)
                    bus.emit(state="idle", proactive=True)

                return voice_turn.present(token, speak)

            def on_late_night(action, signal, text):
                token = signal.candidate_id
                if action == "cancel":
                    voice_turn.cancel(
                        token, (lambda: synth.stop()) if synth is not None else None)
                    bus.emit(state="idle", proactive=True)
                    return True
                if synth is None:
                    return False

                def speak():
                    _say(synth, bus, text, "happy", proactive=True)
                    bus.emit(state="idle", proactive=True)

                return voice_turn.present(token, speak)

            salm_storage = SalmStorage(
                config.SALM_DATA_DIR, ttl_days=14, daily_ttl_days=90,
                database=database, recording=False)
            salm = SalmRuntime(
                data_dir=config.SALM_DATA_DIR,
                storage=salm_storage,
                browser=browser,
                poll_seconds=config.SALM_POLL_SECONDS,
                wasapi_fallback=config.SALM_WASAPI_MEDIA_FALLBACK,
                ttl_days=14,
                gate=intervention_gate,
                dispatcher=proactive_dispatcher,
                policy_shadow=config.SALM_POLICY_SHADOW_ENABLED,
                silent_care=config.SALM_SILENT_CARE_ENABLED,
                on_care=bus.emit_care,
                on_return=(on_return if config.SALM_WELCOME_BACK_ENABLED else None),
                on_activity=return_coordinator.observe_activity,
                gentle_checkin=config.SALM_GENTLE_CHECKIN_ENABLED,
                on_checkin=on_checkin,
                care_llm=llm,
                care_llm_intent=config.SALM_CARE_LLM_INTENT_ENABLED,
                care_llm_language=config.SALM_CARE_LLM_LANGUAGE_ENABLED,
                care_language_timeout=config.SALM_CARE_LLM_TIMEOUT_SECONDS,
                address_form_provider=profile.get_address_form,
                persona_context_provider=(persona.render if persona is not None else None),
                proactive_text_provider=(persona.proactive_text
                                         if persona is not None else None),
                user_dnd=config.SALM_USER_DND_ENABLED,
                care_style_enabled=config.SALM_CARE_STYLE_LEARNING_ENABLED,
                on_care_style=bus.emit_care_style,
                on_debug=emit_debug_if_enabled,
                late_night_enabled=config.SALM_LATE_NIGHT_ENABLED,
                late_night_language_enabled=(
                    config.SALM_LATE_NIGHT_LLM_LANGUAGE_ENABLED),
                late_night_min_active_seconds=(
                    config.SALM_LATE_NIGHT_MIN_ACTIVE_MINUTES * 60.0),
                on_late_night=on_late_night,
            )
            salm.start()
        except Exception as e:
            logger.warning("Không bật được SALM-0A shadow: %s", e)
            salm = None

    # MCP client (lịch/email qua server ngoài) — opt-in; cần server + OAuth do người dùng dựng.
    mcp = None
    if config.MCP_ENABLED and config.MCP_COMMAND:
        mcp = MCPClient(config.MCP_COMMAND, args=config.MCP_ARGS.split())
        if not mcp.start():
            logger.warning("MCP không kết nối được — bỏ qua (kiểm tra MCP_COMMAND/server/OAuth).")
            mcp = None

    habits = None  # R0.5: inferred observations await R4 consent/retention.
    # Nhật ký kết quả: chỉ QUAN SÁT, không đổi hành vi lượt nào. Phải chạy thật một thời
    # gian mới có mốc nền để về sau biết trợ lý có khá lên không.
    outcomes = None  # R0.5: do not import/append legacy transcript-bearing outcomes.
    tasks = TaskStore(config.TASKS_PATH or None)
    routines = RoutineStore(config.ROUTINES_PATH or None)
    contacts = ContactStore(config.CONTACTS_PATH or None)
    # Vị trí: kho RUNTIME giữ toạ độ chính xác, tách khỏi hồ sơ (hồ sơ đi lên LLM).
    location = LocationStore(config.LOCATION_PATH or None)
    places = PlacesService(bridge=browser, source=config.PLACES_SOURCE,
                           radius_km=config.PLACES_RADIUS_KM,
                           area_radius_km=config.AREA_RADIUS_KM,
                           limit=config.PLACES_KEEP,
                           weights={"distance": config.PLACES_W_DISTANCE,
                                    "quality": config.PLACES_W_QUALITY,
                                    "open": config.PLACES_W_OPEN,
                                    "evidence": config.PLACES_W_EVIDENCE})

    # Analytics đọc daily aggregate trong SQLite; preference chỉ đổi từ yêu cầu rõ ràng.
    # Khi database tắt/lỗi, feature tự vắng mặt thay vì giả dữ liệu từ raw fallback.
    activity_insights = (ActivityInsightsService(
        database,
        clear_history=(salm.clear_activity_history
                       if salm is not None else database.clear_salm_activity))
                         if database is not None else None)

    iot_client = IoTClient()
    camera = CameraService(iot_client, room_id=config.IOT_CAMERA_ROOM_ID,
                            camera_index=config.IOT_CAMERA_INDEX,
                            camera_id=config.CAMERA_SOURCE_ID,
                            camera_label=config.CAMERA_SOURCE_LABEL,
                            camera_role=config.CAMERA_SOURCE_ROLE,
                            proximity_calibration_path=(
                                config.CAMERA_PROXIMITY_CALIBRATION_PATH),
                            proximity_handler=return_coordinator.observe_camera,
                            debug_sink=emit_debug_if_enabled,
                            preview_enabled=False)
    if synth is not None and camera is not None:
        synth.add_activity_listener(camera.set_cpu_yield)
    iot_voice_alerts = (VoiceAlertPoller(
        iot_client,
        lambda message: (_submit_proactive_speech(
            proactive_dispatcher, synth, bus, message, "sad", "iot_temperature_alert")
                         if config.IOT_ENABLED and config.IOT_VOICE_ALERTS_ENABLED else None))
                        if iot_client is not None else None)

    # Toàn bộ tool đến từ danh mục feature — xem `features/catalog.py`.
    actions = AssistantActions()
    schedule_hud = ScheduleHudController(
        scheduler_service, legacy_scheduler=scheduler, mcp=mcp, bus=bus
    )
    feature_ctx = FeatureContext(actions=actions, activity_insights=activity_insights,
                                 bus=bus, browser=browser, camera=camera, iot=iot_client,
                                 contacts=contacts, habits=habits, location=location, mcp=mcp,
                                 places=places, profile=profile, routines=routines,
                                 scheduler=scheduler, scheduler_core=scheduler_service,
                                 schedule_hud=schedule_hud, screen=screen, tasks=tasks)
    registry, report = build_registry(feature_ctx)
    registry.set_feature_gate(lambda group: (
        controls.get("feature." + group, True) and
        (group != "iot" or config.IOT_ENABLED) and
        (group != "camera" or config.CAMERA_ENABLED)) if group else True)
    registry.set_debug_sink(emit_debug_if_enabled)
    if debug_state.is_set():
        bus.emit_debug("system", "Đã nạp danh mục công cụ", {
            "tool_count": len(registry.names()),
            "tools": registry.names(),
        }, level="SUCCESS")

    # Fast-path (tầng 0, không tốn lượt LLM nào) gom từ chính các feature ĐÃ nạp —
    # feature bị bỏ qua thì luật của nó cũng vắng mặt. Xem `features/fast.py`.
    def fast_match(text):
        return feature_fast.match(text, report)

    # BỀ MẶT TOOL (`agent/surface.py`): lượt này model thấy prompt gì + tool nào.
    # Router thu hẹp prompt+tool bằng 1 lượt LLM phân loại. Provider mạnh không cần (đo
    # được: bỏ router vẫn 100% chọn đúng tool, bớt 1 call/lượt) -> ROUTER_MODE=auto tắt,
    # và Agent tự rơi về `AllTools` (gửi hết).
    # Khi TẮT phải dùng prompt GỘP: không có ai chọn fragment theo case nữa, dùng base
    # trần sẽ mất sạch chỉ dẫn riêng (đọc nguyên văn kết quả web, tra danh bạ, ...).
    #
    # Dựng SAU registry vì bảng case->tool nay suy ra từ `report` chứ không còn là hằng
    # số chép tay — router không thể biết case nào tồn tại trước khi feature nạp xong.
    from llm import prompts
    surface, system_prompt = None, None
    che_do = config.surface_mode()
    if che_do == "router":
        from agent.router import Router
        surface = Router.from_report(llm, report, mcp_prefix=config.MCP_TOOL_PREFIX)
    elif che_do == "indexed":
        from agent.surface import IndexedTools
        # `base()` chứ KHÔNG phải `merged()`: `IndexedTools` tự gửi sẵn chỉ dẫn của nhóm
        # có tool lõi, còn nhóm khác nhận chỉ dẫn lúc gọi `mo_nhom`. Gửi sẵn cả 10 bộ ở
        # đây vừa trùng vừa phá phần tiết kiệm — xem docstring `IndexedTools`.
        surface = IndexedTools(prompts.base(), report)
    else:
        system_prompt = prompts.merged(report)
    logger.info("🧭 bề mặt tool: %s", che_do)

    agent = _build_release_agent(llm=llm,
                  registry=registry,
                  **({"system": system_prompt} if system_prompt else {}),
                  max_history_turns=config.MAX_HISTORY_TURNS,
                  surface=surface, profile=profile,
                  consolidate_every=config.LTM_CONSOLIDATE_EVERY,
                  persona=persona, mood=mood,
                  skip_respond_for_speakable=config.SKIP_RESPOND_FOR_SPEAKABLE,
                  # Hành động chờ xác nhận mà có nội dung đáng NHÌN (thân thư email) ->
                  # trưng lên panel thay vì bắt tai nghe TTS đọc cả lá thư.
                  on_pending=bus.emit_draft,
                  task_sink=_make_task_sink(database))

    # Giờ đã có agent -> nối callback lịch (remind đọc / do thực thi) rồi chạy scheduler.
    scheduler.notify = lambda msg, kind="remind", task_id=None, tainted_at_schedule=True: _run_scheduled(
        bus, synth, agent, proactive_dispatcher, msg, kind, fast_match,
        task_id=task_id, tainted_at_schedule=tainted_at_schedule)
    _set_correction_sink(lambda text: _submit_proactive_speech(
        proactive_dispatcher, synth, bus, text, "neutral", "action_correction"))
    # Lời nhắc lỡ trong lúc không làm phiền: chỉ hiện chữ, không đọc thành tiếng (D6).
    scheduler.on_stale = lambda msg: _stale_reminder(agent, bus, msg)
    if reminder_engine is not None and scheduler_service is not None:
        reminder_engine.on_fire = (
            lambda rem, item: _fire_core_reminder(
                proactive_dispatcher, synth, bus, scheduler_service, rem, item,
                closing_event=app_closing, schedule_hud=schedule_hud,
                reminder_engine=reminder_engine, agent=agent,
            )
        )
        reminder_engine.on_dnd_missed = (
            lambda _rem, item: _stale_reminder(agent, bus, item.title)
        )
        reminder_engine.on_missed_summary = (
            lambda summary_text, missed_rems=None: _handle_missed_core_reminders(
                proactive_dispatcher, synth, bus, scheduler_service,
                summary_text, missed_rems, closing_event=app_closing,
                schedule_hud=schedule_hud,
            )
        )

    # Chủ động: bản tin sáng + theo dõi pin (vòng nền).
    monitor = None
    if config.PROACTIVE_ENABLED:
        try:
            _bh, _bm = (int(x) for x in config.MORNING_BRIEF_TIME.split(":"))
        except (ValueError, AttributeError):
            _bh, _bm = 7, 0

        def _on_brief():
            print("\n☀️ Bản tin sáng")
            _submit_proactive_speech(proactive_dispatcher, synth, bus,
                                     _compose_brief(profile, tasks, scheduler_core=scheduler_service),
                                     "happy", "morning_brief")

        def _on_battery(pct):
            # Quản trị pin: BÁO rồi LÀM. Hạ sáng là việc duy nhất trợ lý được tự làm ở đây
            # (`Tool.tu_dong`) — nó tiết kiệm pin thật và hoàn tác được bằng một câu nói,
            # nên luôn nói ra là đã hạ để người dùng biết đường bảo sáng lại.
            def present_battery_alert():
                cau = f"Pin còn khoảng {int(pct)} phần trăm, bạn nên cắm sạc nhé."
                muc = muc_sang_khi_pin_yeu(read_brightness())
                if muc is not None:
                    # Task `entry_point=proactive` (spec R1 §6 E9). Lỗi không chỉ bị nuốt:
                    # câu báo pin không được nói "đã hạ sáng" khi lệnh không đi.
                    ket_qua = agent.registry.run_result("set_brightness", {"level": muc},
                                                        tu_dong=True)
                    task = _record_task(agent, Task("proactive", [ket_qua]))
                    logger.info("Hạ sáng khi pin yếu -> %s/%s", task.status, task.reason)
                    if not ket_qua.is_error:
                        cau += (f" Tôi hạ độ sáng xuống {muc} phần trăm cho đỡ tốn, "
                                "muốn sáng lại thì bảo tôi.")
                _say(synth, bus, cau, "sad", proactive=True)
                bus.emit(state="idle", proactive=True)

            proactive_dispatcher.submit(Intervention(
                kind="battery_alert", scope="global", present=present_battery_alert,
                cancel=(lambda: synth.stop()) if synth is not None else None))

        monitor = ProactiveMonitor(on_brief=_on_brief, on_battery=_on_battery,
                                   brief_time=(_bh, _bm),
                                   battery_threshold=config.BATTERY_ALERT_THRESHOLD)

    voice_io = _make_voice_input()

    worker = threading.Thread(target=_assistant_loop,
                              args=(agent, bus, synth, voice_io, routines, fast_match,
                                    intervention_gate, voice_turn,
                                    (salm.try_care_response if salm is not None else None),
                                    (salm.try_style_command if salm is not None else None),
                                    (salm.try_late_night_command
                                     if salm is not None else None)),
                              kwargs={"camera": camera, "stop_event": app_closing,
                                      "schedule_hud": schedule_hud},
                              daemon=True)

    # Persona bật -> tâm trạng dẫn khuôn mặt: tắt tự reset về neutral (emotion_hold_ms=0).
    # Bấm một thẻ trên panel = gọi đúng tool `open_place_result`, không dựng đường mở
    # thứ hai. Panel chỉ là bề mặt hiển thị, luật nằm ở tool.
    def _open_place_from_panel(index):
        _run_from_panel(agent, "open_place_result", {"index": index})

    # Bấm một thư trên panel danh sách = đúng tool `show_email`, để bấm và nói ("mở thư thứ
    # hai") đi chung một đường. Tool không có (chưa bật MCP) thì bỏ qua lặng lẽ — panel
    # thư cũng không bao giờ hiện ra trong trường hợp đó.
    def _open_mail_from_panel(index):
        _run_from_panel(agent, "show_email", {"index": index})

    # Bấm Gửi/Huỷ trên panel nháp = ĐÚNG đường xác nhận bằng giọng (agent.confirm_pending),
    # không dựng đường gửi thứ hai. Chạy trên main thread Tk nên phải lấy _AGENT_LOCK để
    # không đụng agent.run của vòng lặp nền; lấy không được thì nói ra chứ không im lặng
    # nuốt cú bấm — người dùng sẽ tưởng đã gửi.
    def _decide_draft(decision):
        if not _AGENT_LOCK.acquire(timeout=5):
            _say(synth, bus, "Tôi đang bận một việc khác, bạn bấm lại giúp tôi nhé.", "sad")
            return
        try:
            result = agent.confirm_pending(decision)
        except Exception as e:
            logger.error("Lỗi khi chốt bản nháp: %s", e)
            result = "Xin lỗi, tôi gặp lỗi khi gửi."
        finally:
            _AGENT_LOCK.release()
        if result:
            _say(synth, bus, result, "happy" if decision == "yes" else "neutral")
            bus.emit(state="idle")

    _gesture_speech_lock = threading.Lock()

    def _present_visual_result(result, modality, label, decision):
        pose = "happy" if decision == "yes" else "neutral"

        def present_result():
            try:
                def speak():
                    _say(synth, bus, result, pose)
                    bus.emit(state="idle")

                if voice_io:
                    token = ("visual_confirmation", time.monotonic())
                    if not voice_turn.present(token, speak):
                        bus.emit(text=result, emotion=pose)
                else:
                    speak()
            finally:
                _gesture_speech_lock.release()

        if _gesture_speech_lock.acquire(blocking=False):
            threading.Thread(target=present_result,
                             name="alice-visual-response", daemon=True).start()
        else:
            bus.emit(text=result, emotion=pose)

    def _visual_input_allowed():
        if (app_closing.is_set() or camera is None or
                camera.camera_role != "workstation_facing" or
                not camera.visual_input_active()):
            return False
        state = intervention_gate.snapshot()
        return (not state.session_locked and
                getattr(state.presence, "value", state.presence) != "suspended" and
                getattr(state.display, "value", state.display) != "off")

    visual_arbiter = VisualConfirmationArbiter(
        agent, _AGENT_LOCK, on_result=_present_visual_result,
        debug=emit_debug_if_enabled,
        conflict_window=(0.8 if config.CAMERA_HEAD_CONFIRMATION_ENABLED else 0.4),
        is_active=_visual_input_allowed)

    def _on_camera_gesture(label, pose_started_at):
        if label not in ("ok", "thumbs_up") or not _visual_input_allowed():
            return
        if label == "thumbs_up" and _AGENT_LOCK.acquire(timeout=1):
            try:
                if agent.mood is not None:
                    agent.mood.update(user_valence=1.0, outcome=0.0, fluster=0.45)
                    bus.emit(emotion=agent.mood.to_pose())
                else:
                    bus.emit(emotion="happy")
            finally:
                _AGENT_LOCK.release()
        queued = visual_arbiter.submit("hand", "yes", pose_started_at, label)
        bus.emit_debug("camera", "Hand gesture observed", {
            "gesture": label, "confirmation_candidate": queued,
            "compliment": label == "thumbs_up"})

    def _on_head_motion(label, pose_started_at):
        visual_arbiter.submit("head", label, pose_started_at, label)

    if camera is not None:
        camera.set_gesture_handler(_on_camera_gesture)
        camera.set_visual_cancel_handler(visual_arbiter.cancel)
        if (config.CAMERA_HEAD_CONFIRMATION_ENABLED and
                camera.camera_role == "workstation_facing"):
            camera.set_head_handler(_on_head_motion)

    def _apply_control(key, enabled):
        nonlocal debug_log_handler
        if key == "DEBUG_PANEL_ENABLED":
            if enabled:
                bus.set_debug_enabled(True)
                debug_state.set()
                try:
                    if debug_log_handler is None:
                        from utils.debug import install_bus_log_handler
                        debug_log_handler = install_bus_log_handler(bus)
                    win.set_debug_enabled(True)
                except Exception:
                    debug_state.clear()
                    bus.set_debug_enabled(False)
                    if debug_log_handler is not None:
                        from utils.debug import uninstall_bus_log_handler
                        uninstall_bus_log_handler(debug_log_handler)
                        debug_log_handler = None
                    raise
                emit_debug_if_enabled("system", "Bật bảng chẩn đoán")
            else:
                win.set_debug_enabled(False)
                debug_state.clear()
                bus.set_debug_enabled(False)
                if debug_log_handler is not None:
                    from utils.debug import uninstall_bus_log_handler
                    uninstall_bus_log_handler(debug_log_handler)
                    debug_log_handler = None
        elif key == "CAMERA_ENABLED":
            if enabled:
                camera.start()
                camera.resume()
            else:
                camera.pause()
        elif key == "CAMERA_FACE_ENABLED":
            camera.set_face_enabled(enabled)
        elif key == "CAMERA_GESTURE_ENABLED":
            camera.set_gesture_enabled(enabled)
        elif key == "CAMERA_HEAD_CONFIRMATION_ENABLED":
            if enabled and camera.camera_role != "workstation_facing":
                raise RuntimeError("Xác nhận bằng đầu cần webcam hướng về người dùng")
            camera.set_head_handler(_on_head_motion if enabled else None)
        elif key == "CAMERA_EMOTION_ENABLED":
            camera.set_emotion_control_visible(True)
            camera.set_emotion_enabled(enabled)
        elif key == "feature.schedule":
            (scheduler.start if enabled else scheduler.stop)()
            if reminder_engine is not None:
                (reminder_engine.start_thread if enabled else reminder_engine.stop_thread)()

    system_controls = SystemControls(report, camera, apply_live=_apply_control, iot=iot_client,
                                     browser=browser)
    restart_requested = threading.Event()

    def _restart_from_control():
        if agent.pending is not None or _AGENT_LOCK.locked():
            raise RuntimeError("Hãy hoàn tất hoặc hủy yêu cầu hiện tại trước khi khởi động lại")
        restart_requested.set()
        app_closing.set()
        if synth is not None:
            synth.stop()
        win.root.quit()

    def _care_style_from_panel(action):
        if action == "reset" and salm is not None:
            try:
                salm.reset_care_style()
            except Exception as e:      # store ghi trước rồi mới đổi: lỗi = giữ kiểu cũ
                logger.error("Không đặt lại được phong cách nhắc nghỉ: %s", e)

    def _activity_from_panel(request):
        if activity_insights is None:
            return None
        period = request.get("period", "7_days")
        view = request.get("view", "overview")
        try:
            result = activity_insights.apply_setting(
                request.get("action"), app_id=request.get("app_id"),
                category=request.get("category"))
            snapshot = activity_insights.snapshot(period, view)
            preference = result.get("preference") or {}
            app_name = display_app_name(preference.get("app_id"))
            notices = {
                "classify": f"Đã cập nhật nhóm cho {app_name}.",
                "exclude": f"Đã loại {app_name} khỏi thống kê.",
                "include": f"Đã đưa {app_name} lại vào thống kê.",
                "reset": f"Đã đặt lại phân loại của {app_name}.",
            }
            snapshot["preference_notice"] = notices.get(result.get("action"),
                                                         "Đã cập nhật.")
            bus.emit_debug("activity", "Cập nhật phân loại ứng dụng", result,
                           level="SUCCESS")
            return snapshot
        except Exception as exc:
            logger.error("Không cập nhật được Activity Insights: %s", exc)
            try:
                snapshot = activity_insights.snapshot(period, view)
            except Exception:
                snapshot = {
                    "period": period, "view": view, "range": {}, "totals": {},
                    "top_apps": [], "trend": [], "classification_apps": [],
                    "data_quality": {"valid_days": 0},
                }
            snapshot["preference_error"] = f"Không lưu được thay đổi: {exc}"
            bus.emit_debug("activity", "Không cập nhật được phân loại ứng dụng",
                           {"error": f"{type(exc).__name__}: {exc}"}, level="ERROR")
            return snapshot

    win = AvatarWindow(bus=bus, title="Trợ lý AI",
                       emotion_hold_ms=0 if config.PERSONA_ENABLED else None,
                       on_open_place=_open_place_from_panel,
                       on_draft_decision=_decide_draft,
                       on_open_mail=_open_mail_from_panel,
                       on_care_style_action=_care_style_from_panel,
                       on_activity_action=_activity_from_panel,
                       on_schedule_action=schedule_hud.handle_action,
                       on_schedule_visibility=schedule_hud.set_visible,
                       debug_panel=debug_enabled, camera_service=camera,
                       system_controls=system_controls, on_restart=_restart_from_control)
    camera.set_face_enabled(config.CAMERA_FACE_ENABLED)
    camera.set_gesture_enabled(config.CAMERA_GESTURE_ENABLED)
    if config.CAMERA_EMOTION_ENABLED:
        camera.set_emotion_control_visible(True)
        camera.set_emotion_enabled(True)
    if camera is not None and config.CAMERA_ENABLED:
        camera.start()
    else:
        camera.pause()
    system_controls.start()

    def start_background_and_input():
        # Chỉ mở các producer khác và micro SAU câu chào khởi động. Nếu không, brief
        # buổi sáng có thể chen trước hoặc mic thu lại chính giọng của trợ lý.
        if app_closing.is_set():
            return
        try:
            if controls.get("feature.schedule", True):
                scheduler.start()
                if reminder_engine is not None:
                    reminder_engine.start_thread()
        except Exception:
            logger.warning("Không khởi động được scheduler", exc_info=True)
        if iot_voice_alerts is not None:
            iot_voice_alerts.start()
        if monitor is not None:
            try:
                monitor.start()
            except Exception:
                logger.warning("Không khởi động được proactive monitor", exc_info=True)
        worker.start()  # greeting/producer phụ lỗi vẫn không được chặn input chính

    if config.STARTUP_GREETING_ENABLED:
        win.root.after(250, lambda: _start_with_greeting(
            proactive_dispatcher, synth, bus, start_background_and_input,
            welcome_dialogue=welcome_dialogue))
    else:
        win.root.after(250, start_background_and_input)
    try:
        win.run()          # Tk mainloop (main thread) — chặn tới khi đóng cửa sổ
    finally:
        app_closing.set()
        # Trích nốt điều đáng nhớ TRƯỚC khi tắt: phiên ngắn thì đệm củng cố không bao giờ
        # đầy, không có bước này là mọi thứ vừa nghe được bay sạch (xem Agent.flush_memory).
        try:
            agent.flush_memory()
        except Exception as e:
            logger.warning("Không củng cố được trí nhớ lúc đóng phiên: %s", e)
        scheduler.stop()
        if reminder_engine is not None:
            reminder_engine.stop_thread()
        system_controls.stop()
        if iot_voice_alerts is not None:
            iot_voice_alerts.stop()
        if camera is not None:
            camera.stop()
        if monitor is not None:
            monitor.stop()
        if mcp is not None:
            mcp.stop()
        if salm is not None:
            salm.stop()
        proactive_dispatcher.stop()
        if browser is not None:
            browser.stop()
        if debug_log_handler is not None:
            from utils.debug import uninstall_bus_log_handler
            uninstall_bus_log_handler(debug_log_handler)

    if restart_requested.is_set():
        import os
        import subprocess
        subprocess.Popen([sys.executable, *sys.argv], cwd=os.getcwd(),
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


if __name__ == "__main__":
    main()
