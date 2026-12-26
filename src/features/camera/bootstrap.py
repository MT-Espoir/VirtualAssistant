"""Composition-root helpers for CameraService, return welcome, and visual confirmation."""

import threading
import time

from features.camera.return_coordinator import WorkstationReturnCoordinator
from features.camera.service import CameraService
from features.camera.visual_confirmation import VisualConfirmationArbiter
from features.camera.welcome import CameraReturnWelcome
from features.salm.welcome import welcome_fallback
from llm.gateway import build_camera_welcome_client
from utils.attention import Intervention


def build_camera_welcome(cfg, *, profile, persona, bus, debug_state, emit_debug):
    """Build CameraReturnWelcome mode + instance when camera welcome LLM is enabled."""
    camera_return_mode = (
        cfg.CAMERA_WORKSTATION_RETURN_MODE.strip().lower()
        if cfg.SALM_ENABLED and cfg.SALM_WELCOME_BACK_ENABLED and cfg.CAMERA_RETURN_ENABLED
        else "shadow"
    )
    if camera_return_mode != "llm":
        return camera_return_mode, None
    try:
        client = build_camera_welcome_client(cfg)
    except Exception as exc:
        client = None
        if debug_state.is_set():
            bus.emit_debug("camera", "Camera welcome LLM unavailable", {"error": type(exc).__name__}, level="WARNING")
    dialogue = CameraReturnWelcome(
        client,
        budget_path=cfg.CAMERA_WELCOME_LLM_BUDGET_PATH,
        timeout_seconds=cfg.CAMERA_WELCOME_LLM_TIMEOUT_SECONDS,
        min_interval_seconds=cfg.CAMERA_WELCOME_LLM_MIN_INTERVAL_SECONDS,
        max_per_hour=cfg.CAMERA_WELCOME_LLM_MAX_PER_HOUR,
        max_per_day=cfg.CAMERA_WELCOME_LLM_MAX_PER_DAY,
        address_form_provider=profile.get_address_form,
        persona_context_provider=(persona.render if persona is not None else None),
        proactive_text_provider=(persona.proactive_text if persona is not None else None),
        debug=emit_debug,
    )
    return camera_return_mode, dialogue


def build_camera_subsystem(
    cfg, *, iot_client, synth, bus, voice_turn, has_voice_io, say_fn,
    proactive_dispatcher, intervention_gate, app_closing, debug_state, emit_debug,
    welcome_dialogue, camera_welcome_dialogue, camera_return_mode, profile,
    global_blocked_fn, submit_speech_fn,
):
    """Create WorkstationReturnCoordinator first (wired into CameraService), then CameraService."""
    camera_box = [None]

    def _desktop_return_welcome(_event):
        submit_speech_fn(
            proactive_dispatcher, synth, bus, lambda: welcome_dialogue.generate("return"),
            "happy", "welcome_back",
        )

    def _camera_return_welcome(request):
        cancelled = threading.Event()
        token = ("camera_return", request.absence_episode_id)

        def report(message, reason=None):
            if debug_state.is_set():
                data = {"episode_id": request.absence_episode_id}
                if reason is not None:
                    data["reason"] = reason
                bus.emit_debug("camera", message, data)

        def eligible():
            cam = camera_box[0]
            return (
                not cancelled.is_set() and not app_closing.is_set()
                and not global_blocked_fn(proactive_dispatcher)
                and cam is not None and cam.camera_role == "workstation_facing"
                and cam.visual_input_active() and return_coordinator.camera_request_current(request)
            )

        def prepare():
            if not eligible():
                report("Camera welcome dropped", "stale_or_cancelled")
                return None
            return (
                camera_welcome_dialogue.generate(request, is_allowed=eligible)
                if camera_welcome_dialogue is not None
                else welcome_fallback("return", profile.get_address_form())
            )

        def deliver(text):
            if not text or not eligible():
                report("Camera welcome output dropped", "stale_cancelled_or_duplicate")
                return
            report("Camera welcome submitted to speech")
            say_fn(synth, bus, text, "happy", proactive=True)
            bus.emit(state="idle", proactive=True)

        def present(text=None):
            if not eligible():
                report("Camera welcome dropped", "stale_or_cancelled")
                return
            if has_voice_io():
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
            valid_if=eligible, cancel=cancel, on_drop=drop,
        ))
        if not submitted:
            report("Camera welcome not submitted", "dispatcher_gate")
        return submitted

    return_coordinator = WorkstationReturnCoordinator(
        mode=camera_return_mode,
        on_camera_welcome=_camera_return_welcome,
        on_desktop_welcome=_desktop_return_welcome,
        debug=emit_debug,
    )
    camera = CameraService(
        iot_client,
        room_id=cfg.IOT_CAMERA_ROOM_ID,
        camera_index=cfg.IOT_CAMERA_INDEX,
        camera_id=cfg.CAMERA_SOURCE_ID,
        camera_label=cfg.CAMERA_SOURCE_LABEL,
        camera_role=cfg.CAMERA_SOURCE_ROLE,
        proximity_calibration_path=cfg.CAMERA_PROXIMITY_CALIBRATION_PATH,
        proximity_handler=return_coordinator.observe_camera,
        debug_sink=emit_debug,
        preview_enabled=False,
    )
    camera_box[0] = camera
    if synth is not None:
        synth.add_activity_listener(camera.set_cpu_yield)
    return camera, return_coordinator


def attach_camera_visual_handlers(
    cfg, *, camera, agent, agent_lock, bus, synth, voice_io, voice_turn,
    say_fn, app_closing, intervention_gate, emit_debug,
):
    """Attach VisualConfirmationArbiter, hand gesture, and head motion handlers."""
    gesture_speech_lock = threading.Lock()

    def _present_visual_result(result, _modality, _label, decision):
        pose = "happy" if decision == "yes" else "neutral"

        def present_result():
            try:
                def speak():
                    say_fn(synth, bus, result, pose)
                    bus.emit(state="idle")

                if voice_io:
                    if not voice_turn.present(("visual_confirmation", time.monotonic()), speak):
                        bus.emit(text=result, emotion=pose)
                else:
                    speak()
            finally:
                gesture_speech_lock.release()

        if gesture_speech_lock.acquire(blocking=False):
            threading.Thread(target=present_result, name="alice-visual-response", daemon=True).start()
        else:
            bus.emit(text=result, emotion=pose)

    def _visual_input_allowed():
        if (app_closing.is_set() or camera is None
                or camera.camera_role != "workstation_facing"
                or not camera.visual_input_active()):
            return False
        state = intervention_gate.snapshot()
        return (
            not state.session_locked
            and getattr(state.presence, "value", state.presence) != "suspended"
            and getattr(state.display, "value", state.display) != "off"
        )

    visual_arbiter = VisualConfirmationArbiter(
        agent, agent_lock, on_result=_present_visual_result,
        debug=emit_debug,
        conflict_window=(0.8 if cfg.CAMERA_HEAD_CONFIRMATION_ENABLED else 0.4),
        is_active=_visual_input_allowed,
    )

    def _on_camera_gesture(label, pose_started_at):
        if label not in ("ok", "thumbs_up") or not _visual_input_allowed():
            return
        if label == "thumbs_up" and agent_lock.acquire(timeout=1):
            try:
                if agent.mood is not None:
                    agent.mood.update(user_valence=1.0, outcome=0.0, fluster=0.45)
                    bus.emit(emotion=agent.mood.to_pose())
                else:
                    bus.emit(emotion="happy")
            finally:
                agent_lock.release()
        queued = visual_arbiter.submit("hand", "yes", pose_started_at, label)
        bus.emit_debug("camera", "Hand gesture observed", {
            "gesture": label, "confirmation_candidate": queued, "compliment": label == "thumbs_up",
        })

    def _on_head_motion(label, pose_started_at):
        visual_arbiter.submit("head", label, pose_started_at, label)

    if camera is not None:
        camera.set_gesture_handler(_on_camera_gesture)
        camera.set_visual_cancel_handler(visual_arbiter.cancel)
        if cfg.CAMERA_HEAD_CONFIRMATION_ENABLED and camera.camera_role == "workstation_facing":
            camera.set_head_handler(_on_head_motion)
    return visual_arbiter, _on_head_motion
