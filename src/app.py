"""
Điểm vào hợp nhất — khởi chạy toàn bộ hệ thống trong một lần:
agent (LLM tool-calling) + avatar cảm xúc (Tkinter) + TTS (kèm giọng robot
tùy chọn) + lịch nhắc (scheduler). Đầu vào dùng micro nếu có, tự động chuyển
sang gõ phím nếu không có/lỗi (xem INPUT_MODE trong .env.example).

Chạy:  cd src && python app.py
"""

import sys
import threading
import time
from pathlib import Path

from agent.agent import Agent
from agent.actions_facade import AssistantActions
from agent.results import ActionResult, Task
from features.contract import FeatureContext
from features.activity_insights import ActivityInsightsService
from features.activity_insights.service import handle_activity_panel
from features.camera.service import CameraService
from features.camera.return_coordinator import WorkstationReturnCoordinator
from features.camera.visual_confirmation import VisualConfirmationArbiter
from features.camera.welcome import CameraReturnWelcome
from features.iot.alerts import VoiceAlertPoller
from features.iot.client import IoTClient
from features.registry import build_registry
from features.places.service import PlacesService
from features.salm import InterventionGate, SalmRuntime
from utils.attention import Intervention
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
from services.routines import (
    RoutineRuntime,
    RoutineStore,
    group_routine_steps as _svc_group_routine_steps,
    is_barrier_routine_step as _is_barrier_routine_step,
    resume_routine as _svc_resume_routine,
    run_routine as _svc_run_routine,
)
from services.contacts import ContactStore
from services.browser_profiles import make_browser_bridge
from services.proactive import ProactiveMonitor, compose_morning_brief, muc_sang_khi_pin_yeu
from actions.system.system_control import read_brightness
from services.mcp_bridge import MCPClient
from llm.gateway import build_camera_welcome_client, build_default_gateway
from utils.events import AssistantBus
from runtime.attention import AttentionDispatcher
from runtime.lifecycle import LifecycleDeps, LifecycleSupervisor, ShutdownTarget
from runtime.turn import TurnController, TurnDeps
from runtime.ui_commands import UiCommand, UiCommandQueue
from runtime.audio import (
    BARGE_IN_LISTEN_SECONDS,
    NO_INPUT as _NO_INPUT,
    SPEAK_BUFFER_FLUSH_MAX_S,
    AudioChannelArbiter,
    AudioIO,
    flush_mic_after_speaking as _flush_mic_after_speaking,
    listen_voice as _runtime_listen_voice,
    read_next_input as _runtime_read_next_input,
    reply_and_idle as _runtime_reply_and_idle,
    say as _runtime_say,
    speak_and_watch as _runtime_speak_and_watch,
)
from features import fast as feature_fast
from actions.screen_control import make_screen_controller
from voice.recovery import make_speaker, make_voice_input
from scheduler.alice_bridge import ScheduleHudController
from scheduler.reminders import ReminderEngine
from scheduler.service import SchedulerService
from scheduler.store import SchedulerStore
from services.control_panel import SystemControls
from utils.control_settings import controls
from ui.avatar import AvatarWindow
from ui.avatar_face import guess_emotion
from utils.config import config
from utils.logger import get_logger
from utils.telemetry import mark

logger = get_logger(__name__)
MAX_INPUT_FAILS = 5
STARTUP_GREETING_VOICE_TIMEOUT_S = 90.0
_VoiceTurnCoordinator = AudioChannelArbiter


def _say(synth, bus, text, emotion, proactive=False):
    return _runtime_say(synth, bus, text, emotion, proactive, mark_fn=mark)


def _reply_and_idle(synth, bus, voice_io, text, emotion="happy"):
    return _runtime_reply_and_idle(synth, bus, voice_io, text, emotion, mark_fn=mark)


def _listen_voice(recorder, recognizer, bus):
    res = _runtime_listen_voice(recorder, recognizer, bus, mark_fn=mark)
    return _NO_INPUT if res is _NO_INPUT else res


def _next_input(voice_io, bus):
    return _runtime_read_next_input(voice_io, bus, no_input=_NO_INPUT, mark_fn=mark)


def _speak_and_watch(synth, bus, text, emotion, voice_io, wake_words):
    return _runtime_speak_and_watch(
        AudioIO(synth=synth, bus=bus, voice_io=voice_io, wake_words=wake_words),
        text,
        emotion,
        mark_fn=mark,
    )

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
    return make_speaker(config, logger)


def _make_voice_input():
    return make_voice_input(config, logger)


# Tuần tự hoá agent.run: vòng lặp chính VÀ lịch (thread nền) đều dùng chung -> không bao
# giờ 2 agent.run chạy song song (tránh hỏng bộ nhớ ngắn hạn / tâm trạng).
_AGENT_LOCK = threading.Lock()
_resolve_ui_command = feature_fast.resolve_ui_command
_ui_ack = feature_fast.ui_ack
_record_task = feature_fast.record_task
_record_reply = feature_fast.record_reply
_run_from_panel = feature_fast.run_from_panel
_result_emotion = feature_fast.result_emotion
_risky_intent = feature_fast.risky_intent
_correction_sink = None


def _set_correction_sink(say):
    global _correction_sink
    _correction_sink = say


def _follow_up_action(agent, task, action):
    return feature_fast.follow_up_action(agent, task, action, correction_sink=_correction_sink)


def _run_fast(agent, fast, *, nhiem=False, fail_closed_on_confirm=False):
    return feature_fast.run_fast(agent, fast, nhiem=nhiem, fail_closed_on_confirm=fail_closed_on_confirm)


def _turn_hooks(*, salm_care_response=None, salm_style_command=None, salm_late_night_command=None,
                dispatch_override=None, say_override=None, input_reader=None):
    return {
        "dispatch_lane0_or_agent": feature_fast.dispatch_lane0_or_agent,
        "run_fast_fn": _run_fast,
        "follow_up_fn": _follow_up_action,
        "risky_intent": _risky_intent,
        "resolve_ui": _resolve_ui_command,
        "pre_slot_shortcut_fn": feature_fast.handle_pre_slot_shortcuts,
        "feature_shortcut_fn": feature_fast.handle_local_feature_shortcuts,
        "guess_emotion": guess_emotion,
        "controls_get": controls.get,
        "proactive_say": _submit_proactive_speech,
        "salm_care_response": salm_care_response,
        "salm_style_command": salm_style_command,
        "salm_late_night_command": salm_late_night_command,
        "dispatch_override": dispatch_override,
        "say_override": say_override,
        "input_reader": input_reader,
        "mark_fn": mark,
        "no_input": _NO_INPUT,
    }


def _run_agent(agent, text, parent_task_id=None, prefix_acks=(),
               origin="interactive", scheduled_tainted=None):
    return TurnController(TurnDeps(agent=agent, agent_lock=_AGENT_LOCK, bus=None, audio_io=None)).run_agent(
        text, parent_task_id=parent_task_id, prefix_acks=prefix_acks, origin=origin, tainted=scheduled_tainted
    )


def _dispatch(agent, text, bus, fast_match=None, proactive=False, parent_task_id=None,
              schedule_hud=None, origin="interactive", scheduled_tainted=None):
    tc = TurnController(TurnDeps(
        agent=agent, agent_lock=_AGENT_LOCK, bus=bus, audio_io=AudioIO(synth=None, bus=bus),
        fast_match=fast_match, schedule_hud=schedule_hud, hooks=_turn_hooks(),
    ))
    return tc.dispatch(text, proactive=proactive, parent_task_id=parent_task_id, origin=origin, tainted=scheduled_tainted)


def _group_routine_steps(todo, first_step, agent, bus, fast_match, schedule_hud=None):
    return _svc_group_routine_steps(todo, first_step, agent, bus, fast_match, schedule_hud, _resolve_ui_command)


def _run_routine(agent, routines, name, bus, synth, voice_io, fast_match=None, schedule_hud=None):
    rt = RoutineRuntime(bus=bus, synth=synth, voice_io=voice_io, dispatch=_dispatch, run_agent=_run_agent,
                        say=_say, flush_mic=_flush_mic_after_speaking, record_task=_record_task,
                        guess_emotion=guess_emotion, fast_match=fast_match, schedule_hud=schedule_hud)
    return _svc_run_routine(agent, routines, name, rt, resolve_ui_fn=_resolve_ui_command)


def _resume_routine(agent, paused, turn_task, bus, synth, voice_io, fast_match=None, schedule_hud=None):
    rt = RoutineRuntime(bus=bus, synth=synth, voice_io=voice_io, dispatch=_dispatch, run_agent=_run_agent,
                        say=_say, flush_mic=_flush_mic_after_speaking, record_task=_record_task,
                        guess_emotion=guess_emotion, fast_match=fast_match, schedule_hud=schedule_hud)
    return _svc_resume_routine(agent, paused, turn_task, rt, resolve_ui_fn=_resolve_ui_command)


def _voice_command_gate(text, agent, fast_match):
    return TurnController(TurnDeps(
        agent=agent, agent_lock=_AGENT_LOCK, bus=None, audio_io=None,
        fast_match=fast_match, hooks={"risky_intent": _risky_intent},
    )).voice_command_gate(text)


def _assistant_loop(agent, bus, synth, voice_io, routines=None, fast_match=None,
                    intervention_gate=None, voice_turn=None, salm_care_response=None,
                    salm_style_command=None, salm_late_night_command=None, camera=None,
                    stop_event=None, input_reader=None, schedule_hud=None):
    tc = TurnController(TurnDeps(
        agent=agent, agent_lock=_AGENT_LOCK, bus=bus, audio_io=AudioIO(synth=synth, bus=bus, voice_io=voice_io),
        voice_turn=voice_turn, fast_match=fast_match, schedule_hud=schedule_hud, routines=routines,
        intervention_gate=intervention_gate, camera=camera,
        hooks=_turn_hooks(
            salm_care_response=salm_care_response, salm_style_command=salm_style_command,
            salm_late_night_command=salm_late_night_command, dispatch_override=_dispatch,
            say_override=_say, input_reader=(input_reader or _next_input),
        ),
    ))
    return tc.run_loop(stop_event=stop_event)


def _make_browser_bridge():
    return make_browser_bridge(config, logger)


def _make_screen_controller():
    return make_screen_controller(config, logger)


def _frame_reminder(message):
    """Bọc nội dung nhắc thành câu RÕ RÀNG là 'lời nhắc' — để không nghe như trợ lý đang
    tự thực thi lệnh hay báo lỗi (vd nội dung 'mở Claude' đọc trơn dễ hiểu nhầm)."""
    msg = (message or "").strip().rstrip(".!?").strip()
    if not msg:
        return "Đến giờ rồi, bạn có một lời nhắc."
    return f"Đến giờ rồi, bạn nhờ tôi nhắc: {msg}."


def _compose_brief(profile, tasks=None, scheduler_core=None):
    return compose_morning_brief(profile, scheduler_core=scheduler_core,
                                 default_location=config.WEATHER_DEFAULT_LOCATION, log=logger)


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

    def present(resolved=None):
        if cancelled.is_set() or _global_proactive_blocked(dispatcher):
            finish_once(on_drop, "dnd")
            return
        if resolved is None:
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
        kind=kind, present=present, cancel=cancel,
        prepare=(text if callable(text) else None),
        valid_if=lambda: not cancelled.is_set() and not _global_proactive_blocked(dispatcher),
        on_drop=lambda reason="dnd": finish_once(on_drop, reason),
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
    return TurnController(TurnDeps(
        agent=agent, agent_lock=_AGENT_LOCK, bus=bus, audio_io=AudioIO(synth=synth, bus=bus),
        fast_match=fast_match, dispatcher=dispatcher,
        hooks=_turn_hooks(dispatch_override=_dispatch),
    )).run_scheduled(message, kind, task_id=task_id, tainted_at_schedule=tainted_at_schedule, frame_fn=_frame_reminder)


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

    database = None
    if config.DATA_DATABASE_ENABLED and config.DATA_DATABASE_PATH:
        try:
            database = LocalDatabase(config.DATA_DATABASE_PATH)
            logger.info("SQLite local data store sẵn sàng: %s", config.DATA_DATABASE_PATH)
        except Exception as e:
            logger.warning("Không mở được SQLite; tạm dùng kho file cũ: %s", e)

    intervention_gate = InterventionGate(salm_enabled=config.SALM_ENABLED)
    bus.subscribe_state(intervention_gate.set_assistant_state)
    salm = None
    agent = None

    def _presence_snapshot():
        if salm is None:
            return None
        snap = intervention_gate.snapshot()
        if not snap.salm_enabled:
            return None
        idle = 0.0
        try:
            diag = salm.diagnostic()
            idle = float(((diag.get("engine") or {}).get("idle_seconds")) or 0.0)
        except Exception:
            idle = 0.0
        return (snap.presence, idle)

    try:
        llm = build_default_gateway(
            config,
            database=database,
            presence_provider=_presence_snapshot,
            abandoned_provider=lambda: agent.abandoned_count() if agent is not None else 0,
        )
    except RuntimeError as e:
        print(f"Không khởi tạo được LLM: {e}")
        if debug_log_handler is not None:
            from utils.debug import uninstall_bus_log_handler
            uninstall_bus_log_handler(debug_log_handler)
        return

    profile = UserProfile(config.USER_PROFILE_PATH or None, database=database)
    # Persona là nguồn giọng CHUNG cho Agent lẫn mọi lane phát lời SALM. Khởi tạo trước
    # SALM để greeting/check-in không dựng một nhân cách thứ hai bằng prompt riêng.
    persona = mood = None
    if config.PERSONA_ENABLED:
        persona = PersonaState(config.PERSONA_PATH or None, provider=config.LLM_PROVIDER)
        mood = MoodState(baseline_valence=persona.baseline_valence(),
                         baseline_arousal=persona.baseline_arousal())
    synth = _make_speaker()
    voice_turn = AudioChannelArbiter(
        on_state_change=lambda listening, _speaking: intervention_gate.set_listening(listening),
        no_input=_NO_INPUT,
    )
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

    proactive_dispatcher = AttentionDispatcher(intervention_gate, audio=voice_turn)
    proactive_dispatcher.start()

    scheduler_store = None
    reminder_engine = None
    scheduler_service = None
    if config.SCHEDULER_DB_PATH:
        try:
            scheduler_store = SchedulerStore(config.SCHEDULER_DB_PATH)
            legacy_rem_path = Path(__file__).resolve().parent / "services" / "reminders.json"
            scheduler_store.migrate_legacy_json(
                tasks_path=(config.TASKS_PATH or None),
                reminders_path=(str(legacy_rem_path) if legacy_rem_path.exists() else None),
            )
            reminder_engine = ReminderEngine(scheduler_store)
            scheduler_service = SchedulerService(
                scheduler_store, reminder_engine=reminder_engine
            )
            logger.info("Context-Aware Scheduling Core sẵn sàng: %s", config.SCHEDULER_DB_PATH)
        except Exception as e:
            logger.warning("Không khởi tạo được Scheduling Core: %s", e)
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

        def prepare():
            if not eligible():
                report("Camera welcome dropped", "stale_or_cancelled")
                return None
            return (camera_welcome_dialogue.generate(request, is_allowed=eligible)
                    if camera_welcome_dialogue is not None else
                    welcome_fallback("return", profile.get_address_form()))

        def deliver(text):
            if not text or not eligible():
                report("Camera welcome output dropped", "stale_cancelled_or_duplicate")
                return
            report("Camera welcome submitted to speech")
            _say(synth, bus, text, "happy", proactive=True)
            bus.emit(state="idle", proactive=True)

        def present(text=None):
            if not eligible():
                report("Camera welcome dropped", "stale_or_cancelled")
                return
            if voice_io:
                if not voice_turn.present(token, lambda: deliver(text)):
                    report("Camera welcome dropped", "user_input_priority")
            else:
                deliver(text)

        def cancel():
            cancelled.set()
            if synth is not None:
                synth.stop()

        def drop(reason="dispatcher_gate"):
            cancelled.set()
            report("Camera welcome dropped", reason)

        submitted = proactive_dispatcher.submit(Intervention(
            kind="camera_welcome_back", present=present, prepare=prepare,
            valid_if=eligible, cancel=cancel, on_drop=drop))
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

            def on_salm_prompt(action, item_obj, text):
                token = item_obj.candidate_id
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
                on_checkin=on_salm_prompt,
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
                on_late_night=on_salm_prompt,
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
    schedule_hud = ScheduleHudController(scheduler_service, mcp=mcp, bus=bus)
    feature_ctx = FeatureContext(actions=actions, activity_insights=activity_insights,
                                 bus=bus, browser=browser, camera=camera, iot=iot_client,
                                 contacts=contacts, habits=habits, location=location, mcp=mcp,
                                 places=places, profile=profile, routines=routines,
                                 scheduler_core=scheduler_service,
                                 schedule_hud=schedule_hud, screen=screen)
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

    # Giờ đã có agent -> nối callback lịch (nhắc nhở & scheduled ACTION).
    _set_correction_sink(lambda text: _submit_proactive_speech(
        proactive_dispatcher, synth, bus, text, "neutral", "action_correction"))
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
                                     _compose_brief(profile, scheduler_core=scheduler_service),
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

    turn_controller = TurnController(TurnDeps(
        agent=agent, agent_lock=_AGENT_LOCK, bus=bus,
        audio_io=AudioIO(synth=synth, bus=bus, voice_io=voice_io),
        voice_turn=voice_turn, fast_match=fast_match, schedule_hud=schedule_hud,
        routines=routines, intervention_gate=intervention_gate, camera=camera,
        dispatcher=proactive_dispatcher,
        hooks=_turn_hooks(
            salm_care_response=(salm.try_care_response if salm is not None else None),
            salm_style_command=(salm.try_style_command if salm is not None else None),
            salm_late_night_command=(salm.try_late_night_command if salm is not None else None),
        ),
    ))
    if reminder_engine is not None:
        reminder_engine.on_action = lambda item: turn_controller.run_scheduled(
            item.action_command or item.title,
            "do",
            task_id=item.action_task_id or str(item.id),
            tainted_at_schedule=item.tainted_at_schedule,
            frame_fn=_frame_reminder,
        )

    def _open_place_from_panel(index):
        with _AGENT_LOCK:
            _run_from_panel(agent, "open_place_result", {"index": index})

    def _open_mail_from_panel(index):
        with _AGENT_LOCK:
            _run_from_panel(agent, "show_email", {"index": index})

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
        elif key == "feature.schedule" and reminder_engine is not None:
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
        handle_activity_panel(activity_insights, request, bus, logger)

    def _schedule_from_panel(payload):
        req, dialog_cbs = payload
        snap = schedule_hud.handle_action(req, dialog_callbacks=dialog_cbs)
        if snap:
            bus.emit_schedule_hud(snap)

    ui_commands = UiCommandQueue({
        "open_place": _open_place_from_panel,
        "open_mail": _open_mail_from_panel,
        "decide_draft": _decide_draft,
        "care_style": _care_style_from_panel,
        "activity": _activity_from_panel,
        "schedule": _schedule_from_panel,
    })
    ui_commands.start()

    win = AvatarWindow(
        bus=bus, title="Trợ lý AI",
        emotion_hold_ms=0 if config.PERSONA_ENABLED else None,
        on_open_place=lambda idx: ui_commands.submit(UiCommand("open_place", idx, "places")),
        on_draft_decision=lambda dec: ui_commands.submit(UiCommand("decide_draft", dec, "draft")),
        on_open_mail=lambda idx: ui_commands.submit(UiCommand("open_mail", idx, "mail")),
        on_care_style_action=lambda act: ui_commands.submit(UiCommand("care_style", act, "care_style")),
        on_activity_action=lambda req: ui_commands.submit(UiCommand("activity", req, "activity")),
        on_schedule_action=lambda req, dialog_callbacks=None: ui_commands.submit(
            UiCommand("schedule", (req, dialog_callbacks), "schedule")),
        on_schedule_visibility=schedule_hud.set_visible,
        debug_panel=debug_enabled, camera_service=camera,
        system_controls=system_controls, on_restart=_restart_from_control,
    )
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

    def _start_schedule():
        if controls.get("feature.schedule", True) and reminder_engine is not None:
            reminder_engine.start_thread()

    def _cleanup_debug():
        if debug_log_handler is not None:
            from utils.debug import uninstall_bus_log_handler
            uninstall_bus_log_handler(debug_log_handler)

    starters = [("reminder_engine", _start_schedule)]
    if iot_voice_alerts is not None:
        starters.append(("iot_voice_alerts", iot_voice_alerts.start))
    if monitor is not None:
        starters.append(("monitor", monitor.start))

    stop_targets = []
    if reminder_engine is not None:
        stop_targets.append(ShutdownTarget("reminder_engine", reminder_engine.stop_thread, 0.5))
    stop_targets.append(ShutdownTarget("system_controls", system_controls.stop, 0.3))
    if iot_voice_alerts is not None:
        stop_targets.append(ShutdownTarget("iot_voice_alerts", iot_voice_alerts.stop, 0.3))
    if camera is not None:
        stop_targets.append(ShutdownTarget("camera", camera.stop, 2.0, accepts_timeout=True))
    if monitor is not None:
        stop_targets.append(ShutdownTarget("monitor", monitor.stop, 0.3))
    if mcp is not None:
        stop_targets.append(ShutdownTarget("mcp", mcp.stop, 0.5))
    if salm is not None:
        stop_targets.append(ShutdownTarget("salm", salm.stop, 0.3))
    stop_targets.append(ShutdownTarget("proactive_dispatcher", proactive_dispatcher.stop, 0.5))
    if browser is not None:
        stop_targets.append(ShutdownTarget("browser", browser.stop, 1.0, accepts_timeout=True))

    supervisor = LifecycleSupervisor(LifecycleDeps(
        app_closing=app_closing,
        starters=tuple(starters),
        ui_commands=ui_commands,
        agent=agent,
        turn_controller=turn_controller,
        stop_targets=tuple(stop_targets),
        camera=camera,
        browser=browser,
        on_final_cleanup=_cleanup_debug,
    ))

    if config.STARTUP_GREETING_ENABLED:
        win.root.after(250, lambda: _start_with_greeting(
            proactive_dispatcher, synth, bus, supervisor.start_background,
            welcome_dialogue=welcome_dialogue))
    else:
        win.root.after(250, supervisor.start_background)
    try:
        win.run()          # Tk mainloop (main thread) — chặn tới khi đóng cửa sổ
    finally:
        supervisor.shutdown()

    if restart_requested.is_set():
        ok, reasons = supervisor.can_restart()
        if ok:
            import os
            import subprocess
            subprocess.Popen([sys.executable, *sys.argv], cwd=os.getcwd(),
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            logger.warning("Không thể khởi động lại an toàn: %s", ", ".join(reasons))


if __name__ == "__main__":
    main()
