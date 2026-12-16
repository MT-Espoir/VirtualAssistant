"""Gom fast-path của các feature đã nạp và bộ thực thi Lane 0 cục bộ."""

import threading
import time

from agent.results import ActionResult, Task
from agent.tools import NeedsConfirmation, Tool
from features.browser.tools import FAST_MEDIA_READBACK_S
from features.camera.commands import extract_camera_off_command, turn_off_webcam
from features.iot.fast import describe_ac_result, describe_automation_result
from features.salm.care_style import match_care_style_command
from features.salm.late_night import match_late_night_command
from utils.config import config
from utils.logger import get_logger
from utils.telemetry import annotate, measured
from voice.fast_commands import (
    explicit_ui_target,
    has_ui_action_or_target,
    match_avatar_command,
    match_control_panel_command,
    match_hud_command,
    match_mode_command,
    match_persona_command,
    match_schedule_hud_command,
    split_compound_clauses,
)

logger = get_logger(__name__)
_TELEMETRY_STATUSES = frozenset({"verified", "dispatched", "unknown", "failed", "refused"})


def match(text, report):
    """Trả (tool_name, args) nếu `text` khớp một fast-path của feature ĐÃ NẠP; None nếu không."""
    for rule in report.fast_paths():
        hit = rule(text)
        if hit is not None:
            return hit
    return None


def match_registered_command(text, registry):
    """Resolve text against deterministic fast paths whose tool exists in registry."""
    from features.catalog import FEATURES
    for feat in FEATURES:
        for rule in getattr(feat, "fast_paths", ()) or ():
            hit = rule(text)
            if hit is not None and registry.has(hit[0]):
                return hit
    return None


def record_task(agent, task):
    sink = getattr(agent, "task_sink", None)
    if sink is not None and task is not None:
        sink.record(task)
    return task


def record_reply(agent, entry_point, reply):
    if isinstance(reply, ActionResult):
        record_task(agent, Task(entry_point, [reply]))


def run_from_panel(agent, name, arguments):
    if not agent.registry.has(name):
        return None
    result = agent.registry.run_result(name, arguments)
    if result.is_error:
        logger.warning("Panel %s(%s) -> %s/%s", name, arguments, result.status, result.reason)
    return record_task(agent, Task("panel", [result]))


def result_emotion(reply, ok="happy"):
    return "sad" if getattr(reply, "is_error", False) else ok


def ui_ack(ui):
    if ui.get("target") == "hud":
        if ui.get("scale") == 1.0:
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


def resolve_ui_command(text, bus):
    named_target = explicit_ui_target(text)
    current_target = bus.current_ui_target() if hasattr(bus, "current_ui_target") else "avatar"
    if named_target == "hud":
        return match_hud_command(text), "explicit_hud"
    if named_target == "avatar":
        return match_avatar_command(text), "explicit_avatar"
    ui_cmd = match_hud_command(text, contextual_target=current_target == "hud") or match_avatar_command(text)
    ui_res = "active_hud_surface" if current_target == "hud" and ui_cmd and ui_cmd.get("target") == "hud" else "default_avatar"
    return ui_cmd, ui_res


def try_early_ui_clause(text, bus, proactive, schedule_hud):
    if proactive:
        return None
    ctrl = match_control_panel_command(text)
    if ctrl is not None:
        bus.emit_control(ctrl)
        return ("Đã mở bảng điều khiển." if ctrl == "show" else "Đã đóng bảng điều khiển."), "neutral", None, "fast_local"
    sched_cmd = match_schedule_hud_command(text)
    if sched_cmd is not None and schedule_hud is not None:
        if sched_cmd["action"] == "hide":
            schedule_hud.hide_hud()
            return "Đã đóng bảng lịch.", "neutral", None, "fast_local"
        schedule_hud.open_hud(view=sched_cmd.get("view", "today"))
        return "Đã mở bảng lịch lên màn hình.", "neutral", None, "fast_local"
    return None


def follow_up_action(agent, task, action, correction_sink=None):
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
    record_task(agent, task)
    if correction and correction_sink is not None:
        correction_sink(correction)


def spawn_follow_up(agent, task, action, follow_up_fn=None):
    fn = follow_up_fn or follow_up_action
    threading.Thread(target=fn, args=(agent, task, action), daemon=True, name="action-follow-up").start()


def format_fast_reply(tool_name, out, tool_args):
    if tool_name == "control_room_ac":
        return describe_ac_result(out, tool_args)
    if tool_name == "configure_climate_automation":
        return describe_automation_result(out)
    return None


@measured("tool", "fast_handler")
def run_fast(agent, fast, *, nhiem=False, fail_closed_on_confirm=False):
    tool_name, tool_args = fast
    if tool_name == "browser_media_control":
        tool_args = dict(tool_args, _readback_s=FAST_MEDIA_READBACK_S)
    try:
        out = agent.registry.run_result(tool_name, tool_args, nhiem=True) if nhiem else agent.registry.run_result(tool_name, tool_args)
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
        logger.error("Lỗi chạy nhanh %s: %s", tool_name, out.render)
        return out.with_render("Xin lỗi, có lỗi khi thực hiện.")
    if out.status == "refused":
        return out
    rendered = format_fast_reply(tool_name, out, tool_args)
    if rendered is None and agent.registry.has(tool_name):
        tool_obj = agent.registry.get(tool_name)
        fmt = tool_obj.format_direct_reply if isinstance(tool_obj, Tool) else None
        if fmt is not None:
            rendered = fmt(out, tool_args)
    return out.with_render(rendered) if rendered is not None else out


def try_fast_or_ui_clause(
    agent, text, bus, fast_match, parent_task_id, *,
    compound=False, origin="interactive", scheduled_tainted=None,
    agent_lock=None, run_fast_fn=None, follow_up_fn=None,
):
    fast = fast_match(text) if (fast_match and config.FAST_COMMANDS) else None
    if fast is not None and agent.registry.has(fast[0]):
        ch = "browser_media" if fast[0] == "browser_media_control" else ("iot" if fast[0] in {"control_room_ac", "configure_climate_automation"} else "fast_local")
        exec_fast = run_fast_fn or run_fast
        if origin == "scheduled_do" and agent_lock is not None:
            with agent_lock:
                eff = (True if scheduled_tainted is None else bool(scheduled_tainted)) or (
                    agent.is_context_tainted() if hasattr(agent, "is_context_tainted") else False
                )
                noi = exec_fast(agent, fast, nhiem=eff, fail_closed_on_confirm=True)
        else:
            noi = exec_fast(agent, fast)
        if noi is None:
            return None
        task = record_task(agent, Task("fast", [noi], parent_task_id=parent_task_id))
        if getattr(noi, "follow_up", None) is not None:
            spawn_follow_up(agent, task, noi, follow_up_fn=follow_up_fn)
        return noi.render, result_emotion(noi), task, ch
    if config.FAST_COMMANDS and fast is None and (not compound or has_ui_action_or_target(text)):
        ui_cmd, ui_res = resolve_ui_command(text, bus)
        if ui_cmd is not None:
            bus.emit_ui(**ui_cmd)
            bus.emit_debug("ui", "Áp lệnh giao diện không qua LLM", dict(ui_cmd, resolved_by=ui_res), level="SUCCESS")
            print(f"⚡ (giao diện, không qua LLM) {ui_cmd}")
            return ui_ack(ui_cmd), "happy", None, "fast_local"
    return None


def risky_intent(text, agent, fast_match):
    late = match_late_night_command(text)
    if late and late["action"] not in ("no_change", "show", "need_cutoff"):
        return ("late_night", late["action"], late.get("cutoff_minute"), late.get("minutes"))
    style = match_care_style_command(text)
    if style and style["action"] != "show":
        return ("care_style", style["action"], tuple(sorted((style.get("changes") or {}).items())))
    fast = fast_match(text) if (fast_match and config.FAST_COMMANDS) else None
    reg = getattr(agent, "registry", None)
    if fast and reg is not None and reg.has(fast[0]) and reg.get(fast[0]).persistent:
        return ("fast", fast[0], tuple(sorted((fast[1] or {}).items())))
    return None


def handle_camera_privacy_clause(text, wake_words, *, agent, camera, bus, say_idle_fn):
    """Handle local webcam-off prefix before LLM/wake shortcuts. Returns (handled, remaining_text, answered_at)."""
    camera_off, remaining = extract_camera_off_command(text, wake_words)
    if not camera_off:
        return False, text, None
    reply = turn_off_webcam(camera)
    record_reply(agent, "camera", reply)
    if getattr(reply, "is_error", False):
        bus.emit_debug("camera", "Không thể tắt webcam bằng giọng nói", {"reason": reply.reason}, level="ERROR")
    answered_at = say_idle_fn(reply, result_emotion(reply, "neutral"))
    if not remaining:
        return True, None, answered_at
    bus.emit_debug("camera", "Đã xử lý vế tắt webcam trong câu ghép", {"has_remaining_request": True})
    return False, remaining, answered_at


def handle_local_feature_shortcuts(
    text, *, agent, salm_style_command, salm_late_night_command, say_idle_fn,
):
    """Handle SALM style, late-night policy, and persona commands locally."""
    if salm_style_command is not None:
        style_reply = salm_style_command(text)
        if style_reply:
            record_reply(agent, "salm", style_reply)
            return True, say_idle_fn(style_reply, result_emotion(style_reply))
    if salm_late_night_command is not None:
        late_reply = salm_late_night_command(text)
        if late_reply:
            record_reply(agent, "salm", late_reply)
            annotate(channel="fast_local")
            return True, say_idle_fn(late_reply, result_emotion(late_reply))
    if getattr(agent, "persona", None) is not None:
        pcmd = match_persona_command(text)
        if pcmd is not None:
            agent.persona.reset_traits() if pcmd.get("reset") else agent.persona.adjust(pcmd["trait"], pcmd["delta"])
            if getattr(agent, "mood", None) is not None:
                agent.mood.set_baseline(agent.persona.baseline_valence(), agent.persona.baseline_arousal())
            return True, say_idle_fn(pcmd["say"])
    return False, None


def handle_mode_shortcut(text, *, gate_wake, intervention_gate, say_idle_fn):
    """Toggle work mode when wake-word gating is enabled."""
    if not gate_wake:
        return False, None, None
    mode = match_mode_command(text)
    if mode is None:
        return False, None, None
    work_mode = (mode == "work")
    if intervention_gate is not None:
        intervention_gate.set_work_mode(work_mode)
    msg = (
        "Đã bật chế độ làm việc. Bạn ra lệnh trực tiếp, không cần gọi tên tôi nữa."
        if work_mode
        else "Đã trở lại chế độ bình thường. Hãy gọi tên tôi trước mỗi yêu cầu."
    )
    return True, work_mode, say_idle_fn(msg)


def handle_pre_slot_shortcuts(
    text, wake_words, *, gate_wake, work_mode, agent, camera, bus, intervention_gate, say_idle_fn,
):
    """Run camera-off and mode-toggle shortcuts before confirmation-slot resolution."""
    done_cam, text, ans = handle_camera_privacy_clause(
        text, wake_words, agent=agent, camera=camera, bus=bus, say_idle_fn=say_idle_fn
    )
    if done_cam:
        return True, text, work_mode, ans
    done_mode, new_wm, mode_ans = handle_mode_shortcut(
        text, gate_wake=gate_wake, intervention_gate=intervention_gate, say_idle_fn=say_idle_fn
    )
    if done_mode:
        return True, None, new_wm, mode_ans
    return False, text, work_mode, ans


def dispatch_lane0_or_agent(
    agent, text, bus, fast_match, run_agent_fn, *,
    proactive=False, parent_task_id=None, schedule_hud=None,
    origin="interactive", scheduled_tainted=None,
    agent_lock=None, run_fast_fn=None, follow_up_fn=None,
):
    """Run compound/single Lane-0 UI/fast-path clauses, falling back to run_agent_fn."""
    bus.emit_debug("agent", f"Xử lý yêu cầu: {text}", {"proactive": proactive})
    clauses = split_compound_clauses(text) if not proactive else [text]
    if len(clauses) >= 2:
        acks, remaining, last = [], [], ("neutral", None, "fast_local")
        for clause in clauses:
            hit = try_early_ui_clause(clause, bus, proactive, schedule_hud) or try_fast_or_ui_clause(
                agent, clause, bus, fast_match, parent_task_id, compound=True,
                agent_lock=agent_lock, run_fast_fn=run_fast_fn, follow_up_fn=follow_up_fn,
            )
            if hit is not None:
                if hit[0]:
                    acks.append(hit[0])
                last = hit[1], hit[2], hit[3]
            else:
                remaining.append(clause)
        if acks and not remaining:
            annotate(channel=last[2])
            return " ".join(acks), last[0], last[1]
        if acks and remaining:
            bus.emit(state="thinking", text="")
            return run_agent_fn("; ".join(remaining), parent_task_id=parent_task_id, prefix_acks=acks)
    early = try_early_ui_clause(text, bus, proactive, schedule_hud)
    if early is not None:
        annotate(channel=early[3])
        return early[0], early[1], early[2]
    if not proactive:
        bus.emit(state="thinking", text="")
    local = try_fast_or_ui_clause(
        agent, text, bus, fast_match, parent_task_id, compound=False,
        origin=origin, scheduled_tainted=scheduled_tainted,
        agent_lock=agent_lock, run_fast_fn=run_fast_fn, follow_up_fn=follow_up_fn,
    )
    if local is not None:
        annotate(channel=local[3])
        return local[0], local[1], local[2]
    return run_agent_fn(text, parent_task_id=parent_task_id, origin=origin, tainted=scheduled_tainted)
