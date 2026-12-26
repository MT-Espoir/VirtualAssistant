"""Non-LLM composition wiring extracted from src/app.py to keep app.py <= 600 LOC."""

from pathlib import Path
from types import SimpleNamespace

from actions.system.system_control import read_brightness
from agent.actions_facade import AssistantActions
from agent.results import Task
from features.activity_insights import ActivityInsightsService
from features.activity_insights.service import handle_activity_panel
from features.contract import FeatureContext
from features.iot.alerts import VoiceAlertPoller
from features.places.service import PlacesService
from features.registry import build_registry
import llm.prompts as prompts
from persistence.watch_store import bind_watch_store
from runtime.lifecycle import LifecycleDeps, LifecycleSupervisor, ShutdownTarget
from runtime.ui_commands import UiCommand, UiCommandQueue
from scheduler.alice_bridge import ScheduleHudController
from scheduler.reminders import ReminderEngine
from scheduler.service import SchedulerService
from scheduler.store import SchedulerStore
from services.contacts import ContactStore
from services.location import LocationStore
from services.mcp_bridge import MCPClient
from services.proactive import ProactiveMonitor, muc_sang_khi_pin_yeu
from services.background_jobs import BackgroundJobDeps, BackgroundJobState, run_opt_in_background_tick
from services.proposals import ProposalBox
from services.routines import RoutineStore
from services.watch_service import WatchServiceDeps, handle_hub_action, run_watch_tick_once
from utils.attention import Intervention
from utils.control_settings import controls


def build_scheduler_core(cfg, app_file, logger):
    """Initialize SQLite SchedulerStore, legacy JSON migration, ReminderEngine, SchedulerService."""
    if not cfg.SCHEDULER_DB_PATH:
        return None, None, None
    try:
        store = SchedulerStore(cfg.SCHEDULER_DB_PATH)
        legacy_rem_path = Path(app_file).resolve().parent / "services" / "reminders.json"
        store.migrate_legacy_json(
            tasks_path=(cfg.TASKS_PATH or None),
            reminders_path=(str(legacy_rem_path) if legacy_rem_path.exists() else None),
        )
        engine = ReminderEngine(store)
        service = SchedulerService(store, reminder_engine=engine)
        logger.info("Context-Aware Scheduling Core sẵn sàng: %s", cfg.SCHEDULER_DB_PATH)
        return store, engine, service
    except Exception as e:
        logger.warning("Không khởi tạo được Scheduling Core: %s", e)
        return None, None, None


def build_feature_subsystem(
    cfg, *, database, salm, browser, camera, iot_client, profile, scheduler_service,
    proactive_dispatcher, synth, bus, debug_state, emit_debug, submit_speech_fn, logger,
):
    """Build MCP client, feature stores, tool registry, and IoT alert poller."""
    mcp = None
    if cfg.MCP_ENABLED and cfg.MCP_COMMAND:
        mcp = MCPClient(cfg.MCP_COMMAND, args=cfg.MCP_ARGS.split())
        if not mcp.start():
            logger.warning("MCP không kết nối được — bỏ qua (kiểm tra MCP_COMMAND/server/OAuth).")
            mcp = None
    routines = RoutineStore(cfg.ROUTINES_PATH or None)
    contacts = ContactStore(cfg.CONTACTS_PATH or None)
    location = LocationStore(cfg.LOCATION_PATH or None)
    places = PlacesService(
        bridge=browser, source=cfg.PLACES_SOURCE, radius_km=cfg.PLACES_RADIUS_KM,
        area_radius_km=cfg.AREA_RADIUS_KM, limit=cfg.PLACES_KEEP,
        weights={"distance": cfg.PLACES_W_DISTANCE, "quality": cfg.PLACES_W_QUALITY,
                 "open": cfg.PLACES_W_OPEN, "evidence": cfg.PLACES_W_EVIDENCE},
    )
    activity_insights = (ActivityInsightsService(
        database, clear_history=(salm.clear_activity_history if salm is not None else database.clear_salm_activity),
    ) if database is not None else None)
    iot_voice_alerts = VoiceAlertPoller(
        iot_client,
        lambda message: (submit_speech_fn(
            proactive_dispatcher, synth, bus, message, "sad", "iot_temperature_alert")
                         if cfg.IOT_ENABLED and cfg.IOT_VOICE_ALERTS_ENABLED else None),
    )
    schedule_hud = ScheduleHudController(scheduler_service, mcp=mcp, bus=bus)
    watch_service = (WatchServiceDeps(
        store=bind_watch_store(database), bus=bus, dispatcher=proactive_dispatcher, synth=synth,
    ) if database is not None else None)
    feature_ctx = FeatureContext(
        actions=AssistantActions(), activity_insights=activity_insights, bus=bus, browser=browser,
        camera=camera, iot=iot_client, contacts=contacts, habits=None, location=location, mcp=mcp,
        places=places, profile=profile, routines=routines, scheduler_core=scheduler_service,
        schedule_hud=schedule_hud, screen=None, watch_service=watch_service,
    )
    return SimpleNamespace(
        mcp=mcp, routines=routines, activity_insights=activity_insights,
        iot_voice_alerts=iot_voice_alerts, schedule_hud=schedule_hud,
        watch_service=watch_service, feature_ctx=feature_ctx,
    )


def register_and_gate_tools(feature_ctx, *, cfg, bus, debug_state, emit_debug):
    """Build ToolRegistry from feature_ctx and attach runtime control/debug gates."""
    registry, report = build_registry(feature_ctx)
    if getattr(feature_ctx, "watch_service", None) is not None:
        feature_ctx.watch_service.registry = registry
    registry.set_feature_gate(lambda group: (
        controls.get("feature." + group, True)
        and (group != "iot" or cfg.IOT_ENABLED)
        and (group != "camera" or cfg.CAMERA_ENABLED)
    ) if group else True)
    registry.set_debug_sink(emit_debug)
    if debug_state.is_set():
        bus.emit_debug("system", "Đã nạp danh mục công cụ",
                       {"tool_count": len(registry.names()), "tools": registry.names()}, level="SUCCESS")
    return registry, report


def build_agent_surface(cfg, llm, report, logger):
    """Select tool surface ('router' | 'indexed' | 'semantic_indexed' | 'full') and merged system prompt."""
    from agent.semantic_surface import build_surface_for_mode
    che_do = cfg.surface_mode()
    surface, system_prompt = build_surface_for_mode(
        che_do, llm, report, prompts, cfg, mcp_prefix=cfg.MCP_TOOL_PREFIX
    )
    logger.info("🧭 bề mặt tool: %s", che_do)
    return surface, system_prompt


def build_proactive_monitor(
    cfg, *, agent, profile, scheduler_service, proactive_dispatcher,
    synth, bus, say_fn, submit_speech_fn, compose_brief_fn, record_task_fn, logger,
    database=None, llm=None, persona=None, mood=None, situation=None,
    proposal_box=None, schedule_hud=None, watch_service=None,
):
    """Build ProactiveMonitor for morning brief and low-battery alerts."""
    if not cfg.PROACTIVE_ENABLED:
        return None
    try:
        bh, bm = (int(x) for x in cfg.MORNING_BRIEF_TIME.split(":"))
    except (ValueError, AttributeError):
        bh, bm = 7, 0

    def _on_brief():
        print("\n☀️ Bản tin sáng")
        submit_speech_fn(
            proactive_dispatcher, synth, bus,
            compose_brief_fn(profile, scheduler_core=scheduler_service),
            "happy", "morning_brief",
        )

    def _on_battery(pct):
        def present_battery_alert():
            cau = f"Pin còn khoảng {int(pct)} phần trăm, bạn nên cắm sạc nhé."
            muc = muc_sang_khi_pin_yeu(read_brightness())
            if muc is not None:
                ket_qua = agent.registry.run_result("set_brightness", {"level": muc}, tu_dong=True)
                task = record_task_fn(agent, Task("proactive", [ket_qua]))
                logger.info("Hạ sáng khi pin yếu -> %s/%s", task.status, task.reason)
                if not ket_qua.is_error:
                    cau += f" Tôi hạ độ sáng xuống {muc} phần trăm cho đỡ tốn, muốn sáng lại thì bảo tôi."
            say_fn(synth, bus, cau, "sad", proactive=True)
            bus.emit(state="idle", proactive=True)

        proactive_dispatcher.submit(Intervention(
            kind="battery_alert", scope="global", present=present_battery_alert,
            cancel=(lambda: synth.stop()) if synth is not None else None,
        ))

    bg_deps = BackgroundJobDeps(
        database=database, llm=llm, provider=getattr(cfg, "LLM_PROVIDER", "ollama"),
        persona=persona, mood=mood, scheduler_service=scheduler_service,
        proposal_box=proposal_box, bus=bus, situation=situation, schedule_hud=schedule_hud,
        watch_service=watch_service,
    )
    bg_state = BackgroundJobState()
    if watch_service is not None:
        watch_service.llm, watch_service.say_fn = llm, say_fn
    return ProactiveMonitor(
        on_brief=_on_brief, on_battery=_on_battery,
        brief_time=(bh, bm), battery_threshold=cfg.BATTERY_ALERT_THRESHOLD,
        on_idle_tick=lambda: (run_opt_in_background_tick(bg_deps, bg_state),
                              run_watch_tick_once(watch_service) if watch_service else None),
    )


def build_panel_ui_commands(
    *, agent, agent_lock, bus, synth, say_fn, run_from_panel_fn,
    salm, activity_insights, schedule_hud, logger, proposal_box=None, watch_service=None,
):
    """Build and start the bounded UiCommandQueue handling Tkinter panel commands."""
    box = proposal_box if proposal_box is not None else ProposalBox()
    if watch_service is not None:
        watch_service.proposal_box = box
    def _open_place_from_panel(index):
        with agent_lock:
            run_from_panel_fn(agent, "open_place_result", {"index": index})

    def _open_mail_from_panel(index):
        with agent_lock:
            run_from_panel_fn(agent, "show_email", {"index": index})

    def _decide_draft(decision):
        if not agent_lock.acquire(timeout=5):
            say_fn(synth, bus, "Tôi đang bận một việc khác, bạn bấm lại giúp tôi nhé.", "sad")
            return
        try:
            result = agent.confirm_pending(decision)
        except Exception as e:
            logger.error("Lỗi khi chốt bản nháp: %s", e)
            result = "Xin lỗi, tôi gặp lỗi khi gửi."
        finally:
            agent_lock.release()
        if result:
            say_fn(synth, bus, result, "happy" if decision == "yes" else "neutral")
            bus.emit(state="idle")

    def _care_style_from_panel(action):
        if action == "reset" and salm is not None:
            try:
                salm.reset_care_style()
            except Exception as e:
                logger.error("Không đặt lại được phong cách nhắc nghỉ: %s", e)

    def _activity_from_panel(request):
        handle_activity_panel(activity_insights, request, bus, logger)

    def _schedule_from_panel(payload):
        req, dialog_cbs = payload
        snap = schedule_hud.handle_action(req, dialog_callbacks=dialog_cbs)
        if snap:
            bus.emit_schedule_hud(snap)

    def _decide_proposal(payload):
        if isinstance(payload, dict) and payload.get("proposal_id"):
            box.decide(str(payload["proposal_id"]), str(payload.get("decision") or ""), origin="ui")
        bus.emit_proposal({})

    queue = UiCommandQueue({
        "open_place": _open_place_from_panel,
        "open_mail": _open_mail_from_panel,
        "decide_draft": _decide_draft,
        "decide_proposal": _decide_proposal,
        "hub_action": lambda p: handle_hub_action(watch_service, p) if watch_service is not None else None,
        "care_style": _care_style_from_panel,
        "activity": _activity_from_panel,
        "schedule": _schedule_from_panel,
    })
    queue.proposal_box = box
    queue.start()
    return queue


def make_apply_control(
    *, bus, debug_state, emit_debug, camera, on_head_motion,
    reminder_engine, get_win, debug_handler_box, agent=None,
):
    """Return live control toggle handler wired to SystemControls."""
    def _apply_control(key, enabled):
        if key == "DEBUG_PANEL_ENABLED":
            if enabled:
                bus.set_debug_enabled(True)
                debug_state.set()
                try:
                    if debug_handler_box[0] is None:
                        from utils.debug import install_bus_log_handler
                        debug_handler_box[0] = install_bus_log_handler(bus)
                    get_win().set_debug_enabled(True)
                except Exception:
                    debug_state.clear()
                    bus.set_debug_enabled(False)
                    if debug_handler_box[0] is not None:
                        from utils.debug import uninstall_bus_log_handler
                        uninstall_bus_log_handler(debug_handler_box[0])
                        debug_handler_box[0] = None
                    raise
                emit_debug("system", "Bật bảng chẩn đoán")
            else:
                get_win().set_debug_enabled(False)
                debug_state.clear()
                bus.set_debug_enabled(False)
                if debug_handler_box[0] is not None:
                    from utils.debug import uninstall_bus_log_handler
                    uninstall_bus_log_handler(debug_handler_box[0])
                    debug_handler_box[0] = None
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
            camera.set_head_handler(on_head_motion if enabled else None)
        elif key == "CAMERA_EMOTION_ENABLED":
            camera.set_emotion_control_visible(True)
            camera.set_emotion_enabled(enabled)
        elif key == "feature.schedule" and reminder_engine is not None:
            (reminder_engine.start_thread if enabled else reminder_engine.stop_thread)()
        elif key == "consent.r4.background_memory_consolidation" and agent is not None:
            agent.auto_extract = bool(enabled)
        elif key == "consent.r4.background_persona_tuning" and agent is not None:
            agent.auto_tune = bool(enabled)

    return _apply_control


def build_lifecycle_supervisor(
    *, app_closing, reminder_engine, system_controls, iot_voice_alerts, camera,
    monitor, mcp, salm, proactive_dispatcher, browser, ui_commands, agent,
    turn_controller, controls_obj, debug_handler_box, dump_sink=None,
):
    """Build LifecycleSupervisor with deterministic <= 5s shutdown targets."""
    def _start_schedule():
        if controls_obj.get("feature.schedule", True) and reminder_engine is not None:
            reminder_engine.start_thread()

    def _cleanup_debug():
        if debug_handler_box[0] is not None:
            from utils.debug import uninstall_bus_log_handler
            uninstall_bus_log_handler(debug_handler_box[0])
            debug_handler_box[0] = None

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

    return LifecycleSupervisor(LifecycleDeps(
        app_closing=app_closing,
        starters=tuple(starters),
        ui_commands=ui_commands,
        agent=agent,
        turn_controller=turn_controller,
        stop_targets=tuple(stop_targets),
        camera=camera,
        browser=browser,
        on_final_cleanup=_cleanup_debug,
        dump_sink=dump_sink,
    ))


def build_avatar_window(
    *, avatar_cls, bus, cfg, ui_commands, schedule_hud, debug_enabled,
    camera, system_controls, on_restart,
):
    """Construct AvatarWindow bound to non-blocking UiCommandQueue callbacks."""
    return avatar_cls(
        bus=bus, title="Trợ lý AI", emotion_hold_ms=0 if cfg.PERSONA_ENABLED else None,
        on_open_place=lambda idx: ui_commands.submit(UiCommand("open_place", idx, "places")),
        on_draft_decision=lambda dec: ui_commands.submit(UiCommand("decide_draft", dec, "draft")),
        on_open_mail=lambda idx: ui_commands.submit(UiCommand("open_mail", idx, "mail")),
        on_care_style_action=lambda act: ui_commands.submit(UiCommand("care_style", act, "care_style")),
        on_activity_action=lambda req: ui_commands.submit(UiCommand("activity", req, "activity")),
        on_schedule_action=lambda req, dialog_callbacks=None: ui_commands.submit(
            UiCommand("schedule", (req, dialog_callbacks), "schedule")),
        on_schedule_visibility=schedule_hud.set_visible,
        on_proposal_decision=lambda dec: ui_commands.submit(UiCommand("decide_proposal", dec, "proposal")),
        on_hub_action=lambda act: ui_commands.submit(UiCommand("hub_action", act, "hub")),
        debug_panel=debug_enabled, camera_service=camera,
        system_controls=system_controls, on_restart=on_restart,
    )


def start_camera_and_controls(cfg, camera, system_controls) -> None:
    """Apply startup camera toggles and launch SystemControls."""
    camera.set_face_enabled(cfg.CAMERA_FACE_ENABLED)
    camera.set_gesture_enabled(cfg.CAMERA_GESTURE_ENABLED)
    if cfg.CAMERA_EMOTION_ENABLED:
        camera.set_emotion_control_visible(True)
        camera.set_emotion_enabled(True)
    if cfg.CAMERA_ENABLED:
        camera.start()
    else:
        camera.pause()
    system_controls.start()
