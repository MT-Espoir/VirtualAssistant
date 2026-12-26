"""
Tool của feature `schedule` — Nhắc giờ và hẹn hành động. Kèm bộ phân tích thời điểm chịu lỗi.

Chuyển nguyên khối từ `agent/tools.py` (2026-08-25); thân hàm KHÔNG sửa một
dòng nào. `register(reg, ctx)` chỉ là lớp bọc mỏng lấy dependency từ ctx.
"""

from agent.results import ActionResult
from agent.tools import Tool, ToolRegistry, is_current_turn_tainted, make_frozen_intent
from datetime import datetime, timedelta
from scheduler.alice_bridge import (
    ScheduleHudController,
    SchedulerTurnGuard,
    cancel_core_reminder,
    enrich_smart_schedule_args_from_text,
    format_confirm_phrase,
    list_core_reminders,
    record_turn_allowed_times,
    run_smart_schedule,
    schedule_core_reminder,
    smart_schedule_needs_confirm,
)
from scheduler.conflicts import collect_nearby_events, format_nearby_confirm_warning
from scheduler.service import SchedulerService
from utils.text_norm import strip_accents
import re


def register(reg, ctx):
    """Đăng ký tool của feature `schedule` theo đúng thứ tự đăng ký."""
    core = ctx.scheduler_core if isinstance(ctx.scheduler_core, SchedulerService) else None
    hud = ctx.schedule_hud if isinstance(ctx.schedule_hud, ScheduleHudController) else None
    if core is None:
        return
    reg.set_turn_guard(SchedulerTurnGuard())
    _register_schedule_tools(reg, core, hud=hud, mcp=ctx.mcp)


def _register_schedule_tools(reg: ToolRegistry, core: SchedulerService, hud=None, mcp=None):
    def reject_care_policy_collision(command=None, **_):
        value = strip_accents(str(command or "").lower())
        late_terms = ("nhac khuya", "nhat khuya", "thuc khuya", "late night")
        notice_terms = ("nhac", "canh bao", "thong bao", "bao toi")
        if (any(term in value for term in late_terms)
                and any(term in value for term in notice_terms)):
            return ("nội dung này giống một yêu cầu nhắc/cấu hình Late-night Care, "
                    "không phải lệnh hệ thống để tự thực thi; hãy nói lại yêu cầu")
        return None

    def schedule_reminder(message, delay_minutes=None, at=None):
        fire = _parse_fire_time(delay_minutes=delay_minutes, at=at)
        if fire is None:
            return "Cần cho biết thời điểm: delay_minutes (số phút nữa) hoặc at (HH:MM)."
        out = schedule_core_reminder(core, message, fire)
        if hud is not None:
            hud.refresh_if_open()
        return out

    def list_reminders():
        out = list_core_reminders(core)
        record_turn_allowed_times(out)
        if hud is not None:
            hud.open_hud(view="today")
        return out

    def cancel_reminder(task_id):
        out = cancel_core_reminder(core, task_id)
        if hud is not None:
            hud.refresh_if_open()
        return out

    def _freeze_command(command):
        from features.fast import match_registered_command
        hit = match_registered_command(str(command or ""), reg)
        return make_frozen_intent(hit[0], hit[1]) if hit is not None else None

    def _prepare_action_confirm(command=None, **kwargs):
        args = dict(kwargs, command=command)
        frozen = _freeze_command(command)
        if frozen is not None:
            args["_frozen_intent"] = frozen
        return {"arguments": args, "phrase": f"hẹn tự làm: {command}"}

    def schedule_action(command, delay_minutes=None, at=None, delay_seconds=None, _frozen_intent=None):
        fire = _parse_fire_time(delay_minutes=delay_minutes, at=at,
                               delay_seconds=delay_seconds)
        if fire is None:
            return "Cần cho biết thời điểm: delay_seconds, delay_minutes hoặc at (HH:MM)."
        frozen = _frozen_intent if _frozen_intent is not None else _freeze_command(command)
        core.schedule_action(
            command,
            fire,
            tainted_at_schedule=is_current_turn_tainted(),
            frozen_intent=frozen,
            actor="llm",
        )
        if hud is not None:
            hud.refresh_if_open()
        fmt = ("%H:%M:%S %d/%m"
               if delay_seconds is not None or fire - datetime.now() < timedelta(minutes=2)
               else "%H:%M %d/%m")
        return f"Được, tôi sẽ tự làm giúp bạn lúc {fire.strftime(fmt)}: {command}."

    def smart_schedule(**kwargs):
        out = run_smart_schedule(core, kwargs, mcp=mcp)
        intent_name = (kwargs or {}).get("intent")
        if hud is not None:
            if intent_name == "list_schedule":
                hud.open_hud(view="upcoming" if kwargs.get("date") is None else "today")
            else:
                hud.refresh_if_open()
        if intent_name in ("query_free_slots", "list_schedule"):
            nearby, extra_times, has_untrusted = collect_nearby_events(core, kwargs, mcp=mcp, window_min=60)
            record_turn_allowed_times(out)
            if extra_times:
                record_turn_allowed_times(" ".join(extra_times))
            if nearby:
                return ActionResult(
                    out, name="smart_schedule", status="verified", reason="ok", layer="local",
                    llm_context=({"kind": "nearby_events", "items": nearby},),
                    has_untrusted_context=has_untrusted,
                )
        return out

    reg.register(Tool(
        name="schedule_reminder",
        description="Đặt lời NHẮC (chỉ nhắc, không tự làm). Dùng delay_minutes hoặc at.",
        input_schema={
            "type": "object",
            "properties": {
                "message": {"type": "string", "description": "Nội dung nhắc"},
                "delay_minutes": {"type": "number", "description": "Số phút nữa"},
                "at": {"type": "string", "description": "HH:MM hoặc ISO"},
            },
            "required": ["message"],
        },
        handler=schedule_reminder,
    ))

    reg.register(Tool(
        name="schedule_action",
        description="Hẹn TỰ LÀM một lệnh sau delay_seconds/delay_minutes hoặc lúc at.",
        input_schema={
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Lệnh thực thi, vd 'mở youtube'"},
                "delay_seconds": {"type": "number", "description": "Số giây nữa"},
                "delay_minutes": {"type": "number", "description": "Số phút nữa"},
                "at": {"type": "string", "description": "Giờ HH:MM"},
            },
            "required": ["command"],
        },
        handler=schedule_action,
        # HẸN CHẠY MỘT LỆNH là hành động khó hoàn tác, và tệ hơn: nó chạy LÚC NGƯỜI
        # DÙNG KHÔNG NGỒI TRƯỚC MÁY. Đây là cơ chế duy nhất cho phép một lần tiêm
        # (prompt injection) tồn tại quá lượt hiện tại mà không cần đụng tới trí nhớ.
        destructive=True,
        confirm_message=lambda command=None, **_: f"hẹn tự làm: {command}",
        prepare_confirmation=_prepare_action_confirm,
        cam=reject_care_policy_collision,
    ))

    reg.register(Tool(
        name="list_reminders",
        description="Liệt kê lịch nhắc hiện có.",
        input_schema={"type": "object", "properties": {}},
        handler=list_reminders,
        speakable=True,
    ))

    reg.register(Tool(
        name="cancel_reminder",
        description="Hủy lịch nhắc theo mã.",
        input_schema={
            "type": "object",
            "properties": {"task_id": {"type": "string", "description": "Mã nhắc"}},
            "required": ["task_id"],
        },
        handler=cancel_reminder,
    ))

    reg.register(Tool(
        name="smart_schedule",
        description="Lịch thông minh (đặt/dời/huỷ/xem/giờ trống/ghi đè/hoãn/hoàn tác).",
        input_schema={
            "type": "object",
            "properties": {
                "intent": {
                    "type": "string",
                    "enum": [
                        "add_task", "add_event", "move_item", "cancel_item",
                        "complete_task", "query_free_slots", "set_day_override",
                        "snooze_reminder", "list_schedule", "undo",
                    ],
                },
                "title": {"type": "string"},
                "date": {"type": "object"},
                "time": {"type": "object"},
                "duration_min": {"type": "integer"},
                "context_tag": {"type": "string"},
                "flexibility": {"type": "string", "enum": ["fixed", "movable"]},
                "is_all_day": {"type": "boolean"},
                "rrule": {"type": "string"},
                "target_query": {"type": "object"},
                "new_date": {"type": "object"},
                "new_time": {"type": "object"},
                "override_mode": {"type": "string", "enum": ["disable", "replace"]},
                "replace_with_context": {"type": "string"},
                "confirm_sleep_override": {"type": "boolean"},
                "snooze_minutes": {"type": "integer"},
                "audit_id": {"type": "integer"},
                "travel_before_min": {"type": "integer"},
                "travel_after_min": {"type": "integer"},
            },
            "required": ["intent"],
        },
        handler=smart_schedule,
        destructive=lambda **kw: smart_schedule_needs_confirm(core, kw),
        confirm_message=lambda **kw: (
            format_confirm_phrase(core, kw) + format_nearby_confirm_warning(core, kw, mcp=mcp)
        ),
        normalize_args=lambda a, ut=None: (lambda d: (
            enrich_smart_schedule_args_from_text(d, ut),
            record_turn_allowed_times(ut) if isinstance(ut, str) and ut else None,
            d,
        )[2])(dict(a or {})),
    ))


def _first_number(value):
    """Rút số đầu tiên trong value (số hoặc chuỗi kiểu '5', '5 phút'). None nếu không có."""
    m = re.search(r"\d+(?:[.,]\d+)?", str(value))
    return float(m.group().replace(",", ".")) if m else None


def _relative_from_text(text, now):
    """'5 phút' / 'sau 2 tiếng' / '30 giây' -> datetime. None nếu không có số."""
    low = strip_accents(str(text).lower())
    n = _first_number(low)
    if n is None:
        return None
    if "gio" in low or "tieng" in low or "hour" in low:
        return now + timedelta(hours=n)
    if "giay" in low or "sec" in low:
        return now + timedelta(seconds=n)
    return now + timedelta(minutes=n)          # mặc định coi là phút


def _parse_fire_time(delay_minutes=None, at=None, now=None, delay_seconds=None):
    """Tính thời điểm nhắc — CHỊU LỖI với tham số lộn xộn do model sinh ra.

    delay_seconds / delay_minutes: số hoặc chuỗi có số ('5', '5 phút'). at: ISO, 'HH:MM',
    hoặc cả cụm tương đối lọt vào đây ('sau 5 phút', '2 tiếng'). Trả datetime, hoặc None.
    """
    now = now or datetime.now()

    if delay_seconds is not None:
        n = _first_number(delay_seconds)
        if n is not None:
            return now + timedelta(seconds=n)

    if delay_minutes is not None:
        if isinstance(delay_minutes, str):
            low = strip_accents(delay_minutes.lower())
            if "giay" in low or "sec" in low:
                rel = _relative_from_text(delay_minutes, now)
                if rel is not None:
                    return rel
        n = _first_number(delay_minutes)
        if n is not None:
            return now + timedelta(minutes=n)

    if at:
        at = str(at).strip()
        try:                                    # ISO đầy đủ, vd 2026-07-25T15:00
            return datetime.fromisoformat(at)
        except ValueError:
            pass
        m = re.match(r"^(\d{1,2})\s*[:hg]\s*(\d{1,2})", at)   # HH:MM / HHhMM / HHgMM
        if m:
            fire = now.replace(hour=int(m.group(1)) % 24, minute=int(m.group(2)) % 60,
                               second=0, microsecond=0)
            return fire + timedelta(days=1) if fire <= now else fire
        rel = _relative_from_text(at, now)      # 'sau 5 phút' lọt vào 'at'
        if rel is not None:
            return rel

    return None
