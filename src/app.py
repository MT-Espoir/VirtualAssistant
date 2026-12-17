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
from agent.results import ActionResult, Task
from features.camera.bootstrap import (
    attach_camera_visual_handlers,
    build_camera_subsystem,
    build_camera_welcome,
)
from features.iot.client import IoTClient
from features.salm import InterventionGate
from features.salm.bootstrap import build_salm_runtime, build_welcome_dialogue
from features.salm.welcome import STARTUP_GREETING_TEXT
from memory.outcomes import TaskOutcomeSink
from utils.privacy import runtime_learning_bindings
from memory.profile import UserProfile
from persistence import LocalDatabase
from agent.persona import PersonaState, MoodState
from services.routines import (
    RoutineRuntime,
    group_routine_steps as _svc_group_routine_steps,
    is_barrier_routine_step as _is_barrier_routine_step,
    resume_routine as _svc_resume_routine,
    run_routine as _svc_run_routine,
)
from services.browser_profiles import make_browser_bridge
from services.proactive import compose_morning_brief
from llm.gateway import build_default_gateway
from utils.events import AssistantBus
from runtime.attention import AttentionDispatcher
from runtime.situation import SituationState
from runtime.turn import TurnController, TurnDeps
from runtime.ui_commands import UiCommand
from runtime.audio import (
    NO_INPUT as _NO_INPUT,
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
from services.control_panel import SystemControls
from utils.control_settings import controls
from ui.avatar import AvatarWindow
from ui.avatar_face import guess_emotion
from utils.config import config
from utils.logger import get_logger
from utils.telemetry import mark
from app_proactive import (
    fire_core_reminder as _impl_fire_core_reminder,
    handle_missed_core_reminders as _impl_handle_missed_core_reminders,
    start_with_greeting as _impl_start_with_greeting,
    submit_proactive_speech as _impl_submit_proactive_speech,
)
from app_wiring import (
    build_agent_surface,
    build_feature_subsystem,
    build_lifecycle_supervisor,
    build_panel_ui_commands,
    build_proactive_monitor,
    build_scheduler_core,
    make_apply_control,
    register_and_gate_tools,
)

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
    return _impl_submit_proactive_speech(
        dispatcher, synth, bus, text, emotion, kind, on_delivered=on_delivered, on_drop=on_drop,
        blocked_fn=_global_proactive_blocked, say_fn=lambda *a, **kw: _say(*a, **kw),
    )


def _start_with_greeting(dispatcher, synth, bus, on_complete, welcome_dialogue=None):
    return _impl_start_with_greeting(
        dispatcher, synth, bus, on_complete, welcome_dialogue=welcome_dialogue,
        timeout_s=STARTUP_GREETING_VOICE_TIMEOUT_S, fallback_text=STARTUP_GREETING_TEXT,
        blocked_fn=_global_proactive_blocked, say_fn=lambda *a, **kw: _say(*a, **kw), logger=logger,
    )


def _stale_reminder(agent, bus, message):
    """Lời nhắc bị chặn quá hạn: chỉ hiện chữ (D6), outcome `cancelled/suppressed_by_dnd`."""
    bus.emit(text=f"Lời nhắc đã lỡ trong lúc không làm phiền: {message}", proactive=True)
    task = Task("schedule", [ActionResult("", name="schedule.remind", status="not_attempted",
                                          reason="suppressed_by_dnd", layer="local")])
    task.cancel("suppressed_by_dnd")
    _record_task(agent, task)


def _fire_core_reminder(dispatcher, synth, bus, scheduler_service, reminder, item,
                        closing_event=None, schedule_hud=None, reminder_engine=None, agent=None):
    return _impl_fire_core_reminder(
        dispatcher, synth, bus, scheduler_service, reminder, item,
        closing_event=closing_event, schedule_hud=schedule_hud,
        reminder_engine=reminder_engine, agent=agent,
        blocked_fn=_global_proactive_blocked, frame_fn=_frame_reminder,
        submit_fn=lambda *a, **kw: _submit_proactive_speech(*a, **kw), stale_fn=_stale_reminder,
    )


def _handle_missed_core_reminders(dispatcher, synth, bus, scheduler_service,
                                  summary_text, missed_reminders=None,
                                  closing_event=None, schedule_hud=None):
    return _impl_handle_missed_core_reminders(
        dispatcher, synth, bus, scheduler_service, summary_text,
        missed_reminders=missed_reminders, closing_event=closing_event, schedule_hud=schedule_hud,
        submit_fn=lambda *a, **kw: _submit_proactive_speech(*a, **kw),
    )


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

    debug_handler_box = [None]
    if debug_enabled:
        from utils.debug import install_bus_log_handler
        debug_handler_box[0] = install_bus_log_handler(bus)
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
    situation = SituationState()
    bus.subscribe_state(lambda state: (intervention_gate.set_assistant_state(state), situation.update(assistant_state=state)))
    salm, agent = None, None

    def _presence_snapshot():
        if salm is None:
            return None
        snap = intervention_gate.snapshot()
        if not snap.salm_enabled:
            return None
        try:
            idle = float(((salm.diagnostic().get("engine") or {}).get("idle_seconds")) or 0.0)
        except Exception:
            idle = 0.0
        return (snap.presence, idle)

    try:
        llm = build_default_gateway(
            config, database=database, presence_provider=_presence_snapshot,
            abandoned_provider=lambda: agent.abandoned_count() if agent is not None else 0,
        )
    except RuntimeError as e:
        print(f"Không khởi tạo được LLM: {e}")
        if debug_handler_box[0] is not None:
            from utils.debug import uninstall_bus_log_handler
            uninstall_bus_log_handler(debug_handler_box[0])
        return

    profile = UserProfile(config.USER_PROFILE_PATH or None, database=database)
    persona = mood = None
    if config.PERSONA_ENABLED:
        persona = PersonaState(config.PERSONA_PATH or None, provider=config.LLM_PROVIDER)
        mood = MoodState(baseline_valence=persona.baseline_valence(),
                         baseline_arousal=persona.baseline_arousal())
    synth = _make_speaker()
    voice_turn = AudioChannelArbiter(
        on_state_change=lambda listening, speaking: (intervention_gate.set_listening(listening), situation.update(listening=listening, speaking=speaking)),
        no_input=_NO_INPUT,
    )
    app_closing = threading.Event()
    welcome_dialogue = build_welcome_dialogue(config, llm=llm, profile=profile, persona=persona)
    camera_return_mode, camera_welcome_dialogue = build_camera_welcome(
        config, profile=profile, persona=persona, bus=bus,
        debug_state=debug_state, emit_debug=emit_debug_if_enabled,
    )
    proactive_dispatcher = AttentionDispatcher(intervention_gate, audio=voice_turn, situation=situation)
    proactive_dispatcher.start()

    _scheduler_store, reminder_engine, scheduler_service = build_scheduler_core(config, __file__, logger)
    browser = _make_browser_bridge()
    screen = _make_screen_controller()
    iot_client = IoTClient()
    voice_io_box = [None]
    camera, return_coordinator = build_camera_subsystem(
        config, iot_client=iot_client, synth=synth, bus=bus, voice_turn=voice_turn,
        has_voice_io=lambda: bool(voice_io_box[0]), say_fn=_say,
        proactive_dispatcher=proactive_dispatcher, intervention_gate=intervention_gate,
        app_closing=app_closing, debug_state=debug_state, emit_debug=emit_debug_if_enabled,
        welcome_dialogue=welcome_dialogue, camera_welcome_dialogue=camera_welcome_dialogue,
        camera_return_mode=camera_return_mode, profile=profile,
        global_blocked_fn=_global_proactive_blocked, submit_speech_fn=_submit_proactive_speech,
    )
    salm = build_salm_runtime(
        config, llm=llm, database=database, profile=profile, persona=persona,
        browser=browser, bus=bus, voice_turn=voice_turn, synth=synth, say_fn=_say,
        intervention_gate=intervention_gate, proactive_dispatcher=proactive_dispatcher,
        return_coordinator=return_coordinator, emit_debug=emit_debug_if_enabled, logger=logger,
    )

    sub = build_feature_subsystem(
        config, database=database, salm=salm, browser=browser, camera=camera,
        iot_client=iot_client, profile=profile, scheduler_service=scheduler_service,
        proactive_dispatcher=proactive_dispatcher, synth=synth, bus=bus,
        debug_state=debug_state, emit_debug=emit_debug_if_enabled,
        submit_speech_fn=_submit_proactive_speech, logger=logger,
    )
    sub.feature_ctx.screen = screen
    mcp, routines = sub.mcp, sub.routines
    activity_insights, iot_voice_alerts, schedule_hud = sub.activity_insights, sub.iot_voice_alerts, sub.schedule_hud
    registry, report = register_and_gate_tools(
        sub.feature_ctx, cfg=config, bus=bus, debug_state=debug_state, emit_debug=emit_debug_if_enabled,
    )

    def fast_match(text):
        return feature_fast.match(text, report)

    surface, system_prompt = build_agent_surface(config, llm, report, logger)
    agent = _build_release_agent(
        llm=llm, registry=registry, **({"system": system_prompt} if system_prompt else {}),
        max_history_turns=config.MAX_HISTORY_TURNS, surface=surface, profile=profile,
        consolidate_every=config.LTM_CONSOLIDATE_EVERY, persona=persona, mood=mood,
        skip_respond_for_speakable=config.SKIP_RESPOND_FOR_SPEAKABLE,
        on_pending=bus.emit_draft, task_sink=_make_task_sink(database),
        pending_turn_sink=(database.enqueue_pending_memory_turns if database is not None else None),
    )

    _set_correction_sink(lambda text: _submit_proactive_speech(
        proactive_dispatcher, synth, bus, text, "neutral", "action_correction"))
    if reminder_engine is not None and scheduler_service is not None:
        reminder_engine.on_fire = lambda rem, item: _fire_core_reminder(
            proactive_dispatcher, synth, bus, scheduler_service, rem, item,
            closing_event=app_closing, schedule_hud=schedule_hud,
            reminder_engine=reminder_engine, agent=agent,
        )
        reminder_engine.on_dnd_missed = lambda _rem, item: _stale_reminder(agent, bus, item.title)
        reminder_engine.on_missed_summary = lambda summary_text, missed_rems=None: _handle_missed_core_reminders(
            proactive_dispatcher, synth, bus, scheduler_service,
            summary_text, missed_rems, closing_event=app_closing, schedule_hud=schedule_hud,
        )

    voice_io = _make_voice_input()
    voice_io_box[0] = voice_io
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
            item.action_command or item.title, "do",
            task_id=item.action_task_id or str(item.id),
            tainted_at_schedule=item.tainted_at_schedule,
            frozen_intent=item.frozen_intent, frame_fn=_frame_reminder,
        )

    _visual_arbiter, on_head_motion = attach_camera_visual_handlers(
        config, camera=camera, agent=agent, agent_lock=_AGENT_LOCK, bus=bus, synth=synth,
        voice_io=voice_io, voice_turn=voice_turn, say_fn=_say, app_closing=app_closing,
        intervention_gate=intervention_gate, emit_debug=emit_debug_if_enabled,
    )
    win_box = [None]
    apply_control = make_apply_control(
        bus=bus, debug_state=debug_state, emit_debug=emit_debug_if_enabled, camera=camera,
        on_head_motion=on_head_motion, reminder_engine=reminder_engine,
        get_win=lambda: win_box[0], debug_handler_box=debug_handler_box, agent=agent,
    )
    system_controls = SystemControls(report, camera, apply_live=apply_control, iot=iot_client, browser=browser)
    restart_requested = threading.Event()

    def _restart_from_control():
        if agent.pending is not None or _AGENT_LOCK.locked():
            raise RuntimeError("Hãy hoàn tất hoặc hủy yêu cầu hiện tại trước khi khởi động lại")
        restart_requested.set()
        app_closing.set()
        if synth is not None:
            synth.stop()
        win_box[0].root.quit()

    ui_commands = build_panel_ui_commands(
        agent=agent, agent_lock=_AGENT_LOCK, bus=bus, synth=synth, say_fn=_say,
        run_from_panel_fn=_run_from_panel, salm=salm, activity_insights=activity_insights,
        schedule_hud=schedule_hud, logger=logger,
    )
    monitor = build_proactive_monitor(
        config, agent=agent, profile=profile, scheduler_service=scheduler_service,
        proactive_dispatcher=proactive_dispatcher, synth=synth, bus=bus, say_fn=_say,
        submit_speech_fn=_submit_proactive_speech, compose_brief_fn=_compose_brief,
        record_task_fn=_record_task, logger=logger, database=database, llm=llm,
        persona=persona, mood=mood, situation=situation,
        proposal_box=ui_commands.proposal_box, schedule_hud=schedule_hud,
    )
    win = AvatarWindow(
        bus=bus, title="Trợ lý AI", emotion_hold_ms=0 if config.PERSONA_ENABLED else None,
        on_open_place=lambda idx: ui_commands.submit(UiCommand("open_place", idx, "places")),
        on_draft_decision=lambda dec: ui_commands.submit(UiCommand("decide_draft", dec, "draft")),
        on_open_mail=lambda idx: ui_commands.submit(UiCommand("open_mail", idx, "mail")),
        on_care_style_action=lambda act: ui_commands.submit(UiCommand("care_style", act, "care_style")),
        on_activity_action=lambda req: ui_commands.submit(UiCommand("activity", req, "activity")),
        on_schedule_action=lambda req, dialog_callbacks=None: ui_commands.submit(
            UiCommand("schedule", (req, dialog_callbacks), "schedule")),
        on_schedule_visibility=schedule_hud.set_visible,
        on_proposal_decision=lambda dec: ui_commands.submit(UiCommand("decide_proposal", dec, "proposal")),
        debug_panel=debug_enabled, camera_service=camera,
        system_controls=system_controls, on_restart=_restart_from_control,
    )
    win_box[0] = win
    camera.set_face_enabled(config.CAMERA_FACE_ENABLED)
    camera.set_gesture_enabled(config.CAMERA_GESTURE_ENABLED)
    if config.CAMERA_EMOTION_ENABLED:
        camera.set_emotion_control_visible(True)
        camera.set_emotion_enabled(True)
    if config.CAMERA_ENABLED:
        camera.start()
    else:
        camera.pause()
    system_controls.start()

    supervisor = build_lifecycle_supervisor(
        app_closing=app_closing, reminder_engine=reminder_engine, system_controls=system_controls,
        iot_voice_alerts=iot_voice_alerts, camera=camera, monitor=monitor, mcp=mcp, salm=salm,
        proactive_dispatcher=proactive_dispatcher, browser=browser, ui_commands=ui_commands,
        agent=agent, turn_controller=turn_controller, controls_obj=controls,
        debug_handler_box=debug_handler_box,
        dump_sink=(database.enqueue_pending_memory_turns if database is not None else None),
    )

    if config.STARTUP_GREETING_ENABLED:
        win.root.after(250, lambda: _start_with_greeting(
            proactive_dispatcher, synth, bus, supervisor.start_background,
            welcome_dialogue=welcome_dialogue))
    else:
        win.root.after(250, supervisor.start_background)
    try:
        win.run()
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
