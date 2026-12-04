"""
Tool của feature `task` — Việc cần làm + thói quen (routine). Hai kho tách nhau, chung một case router.

Chuyển nguyên khối từ `agent/tools.py` (2026-08-25); thân hàm KHÔNG sửa một
dòng nào. `register(reg, ctx)` chỉ là lớp bọc mỏng lấy dependency từ ctx.
"""

from agent.tools import Tool, ToolRegistry
from scheduler.alice_bridge import (
    ScheduleHudController,
    add_core_task,
    complete_core_task,
    list_core_tasks,
    remove_core_task,
)
from scheduler.service import SchedulerService


def register(reg, ctx):
    """Đăng ký tool của feature `task` theo đúng thứ tự đăng ký cũ."""
    core = ctx.scheduler_core if isinstance(ctx.scheduler_core, SchedulerService) else None
    hud = ctx.schedule_hud if isinstance(ctx.schedule_hud, ScheduleHudController) else None
    if ctx.tasks is not None or core is not None:
        _register_task_tools(reg, ctx.tasks, core=core, hud=hud)
    if ctx.routines is not None:
        _register_routine_tools(reg, ctx.routines)


def _register_task_tools(reg: ToolRegistry, tasks, core=None, hud=None):
    """Tool quản lý VIỆC CẦN LÀM (to-do). Khớp việc theo từ khoá trong nội dung; khớp nhiều
    -> hỏi lại, không đoán bừa. remove_task là destructive -> Agent tự hỏi xác nhận."""

    def add_task(text, due=None):
        if core is not None:
            out = add_core_task(core, text, due=due)
            if hud is not None:
                hud.refresh_if_open()
            return out
        t = tasks.add(text, due=due)
        if t is None:
            return "Bạn muốn thêm việc gì? Hãy nói nội dung việc cần làm."
        return f'Đã thêm việc: "{t["text"]}".'

    def list_tasks(include_done=False):
        if core is not None:
            out = list_core_tasks(core, include_done=include_done)
            if hud is not None:
                hud.open_hud(view="tasks")
            return out
        items = tasks.list(include_done=include_done)
        if not items:
            return "Hiện không có việc nào cần làm."
        lines = "\n".join(f'- {"(xong) " if t["done"] else ""}{t["text"]}' for t in items)
        return f"Có {len(items)} việc:\n{lines}"

    def complete_task(keyword):
        if core is not None:
            out = complete_core_task(core, keyword)
            if hud is not None:
                hud.refresh_if_open()
            return out
        matches = [m for m in tasks.find(keyword) if not m["done"]]
        if not matches:
            return f"Không thấy việc nào chưa xong giống '{keyword}'."
        if len(matches) > 1:
            names = ", ".join(f'"{m["text"]}"' for m in matches)
            return f"Có {len(matches)} việc khớp: {names}. Bạn muốn hoàn thành việc nào?"
        tasks.complete(matches[0]["id"])
        return f'Đã đánh dấu xong: "{matches[0]["text"]}".'

    def remove_task(keyword):
        if core is not None:
            out = remove_core_task(core, keyword)
            if hud is not None:
                hud.refresh_if_open()
            return out
        matches = tasks.find(keyword)          # cả việc đã xong cũng xoá được
        if not matches:
            return f"Không thấy việc nào giống '{keyword}'."
        if len(matches) > 1:
            names = ", ".join(f'"{m["text"]}"' for m in matches)
            return f"Có {len(matches)} việc khớp: {names}. Bạn muốn xoá việc nào?"
        removed = tasks.remove(matches[0]["id"])
        return f'Đã xoá việc: "{removed["text"]}".'

    reg.register(Tool(
        name="add_task",
        description="Thêm việc cần làm (to-do) không gắn giờ cụ thể.",
        input_schema={
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Nội dung việc"},
                "due": {"type": "string", "description": "Hạn (tuỳ chọn)"},
            },
            "required": ["text"],
        },
        handler=add_task,
    ))

    reg.register(Tool(
        name="list_tasks",
        description="Liệt kê việc cần làm (mặc định chưa xong).",
        input_schema={
            "type": "object",
            "properties": {
                "include_done": {"type": "boolean", "description": "Gồm việc đã xong"},
            },
        },
        handler=list_tasks,
        speakable=True,      # danh sách đã định dạng sẵn
    ))

    reg.register(Tool(
        name="complete_task",
        description="Đánh dấu việc ĐÃ XONG theo từ khoá.",
        input_schema={
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "Từ khoá việc"},
            },
            "required": ["keyword"],
        },
        handler=complete_task,
    ))

    reg.register(Tool(
        name="remove_task",
        description="Xoá việc theo từ khoá (sẽ hỏi xác nhận).",
        input_schema={
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "Từ khoá việc"},
            },
            "required": ["keyword"],
        },
        handler=remove_task,
        destructive=True,
        confirm_message=lambda keyword=None: f"xoá việc '{keyword}'",
    ))


def _register_routine_tools(reg: ToolRegistry, routines):
    """Tool QUẢN LÝ routine (tạo/xem/xoá). Việc CHẠY routine do app.py lo (fast-path)."""

    def create_routine(name, steps):
        r = routines.create(name, steps)
        if r is None:
            return "Routine cần một tên và ít nhất một bước."
        verb = "cập nhật" if r["replaced"] else "tạo"
        return f'Đã {verb} routine "{r["name"]}" gồm {len(r["steps"])} bước.'

    def list_routines():
        items = routines.list()
        if not items:
            return "Chưa có routine nào."
        lines = "\n".join(f'- {r["name"]} ({len(r["steps"])} bước)' for r in items)
        return f"Có {len(items)} routine:\n{lines}"

    def delete_routine(name):
        return (f'Đã xoá routine "{name}".' if routines.delete(name)
                else f"Không thấy routine tên '{name}'.")

    reg.register(Tool(
        name="create_routine",
        description="Tạo routine có tên gồm nhiều bước lệnh tiếng Việt.",
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Tên routine"},
                "steps": {"type": "array", "items": {"type": "string"},
                          "description": "Các bước lệnh"},
            },
            "required": ["name", "steps"],
        },
        handler=create_routine,
        # TẠO ROUTINE lưu các bước sẽ THỰC THI qua `_dispatch` về sau — persistence cộng
        # thực thi trễ. Trước đây `delete_routine` có cổng còn `create_routine` thì không,
        # trong khi tạo mới nguy hiểm hơn xoá một cái đã có.
        destructive=True,
        confirm_message=lambda name=None, steps=None, **_: (
            f"tạo routine '{name}' gồm: " + "; ".join(steps or [])),
        persistent=True,
    ))

    reg.register(Tool(
        name="list_routines",
        description="Liệt kê các routine đã có.",
        input_schema={"type": "object", "properties": {}},
        handler=list_routines,
    ))

    reg.register(Tool(
        name="delete_routine",
        description="Xoá routine theo tên (sẽ hỏi xác nhận).",
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Tên routine"},
            },
            "required": ["name"],
        },
        handler=delete_routine,
        destructive=True,
        confirm_message=lambda name=None: f"xoá routine '{name}'",
    ))
