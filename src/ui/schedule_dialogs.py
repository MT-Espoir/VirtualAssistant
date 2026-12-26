"""Tkinter modal dialog callbacks extracted from ui/avatar.py for Schedule HUD."""

from tkinter import messagebox, simpledialog


def _confirm_cancel(root, title):
    return messagebox.askyesno("Huỷ lịch", f"Huỷ mục '{title}'?", parent=root)


def _prompt_edit_time(root, item_dict):
    default_start = (item_dict or {}).get("start_local_iso") or ""
    start_str = simpledialog.askstring(
        "Sửa giờ", "Thời gian bắt đầu (YYYY-MM-DD HH:MM):",
        initialvalue=default_start, parent=root,
    )
    if not start_str:
        return None
    dur = simpledialog.askinteger(
        "Thời lượng", "Thời lượng (phút):",
        initialvalue=int((item_dict or {}).get("duration_min") or 30),
        minvalue=1, maxvalue=1440, parent=root,
    )
    if dur is None:
        return None
    return {"start_local": start_str.strip(), "duration_min": dur}


def _prompt_create(root, default_date):
    title = simpledialog.askstring("Thêm lịch / việc mới", "Tiêu đề:", parent=root)
    if not title or not title.strip():
        return None
    default_dt = f"{default_date.isoformat()} 09:00" if default_date else ""
    start_str = simpledialog.askstring(
        "Thời gian", "Thời gian (YYYY-MM-DD HH:MM, bỏ trống = Tasklist chưa xếp giờ):",
        initialvalue=default_dt, parent=root,
    )
    if start_str is None:
        return None
    dur = simpledialog.askinteger(
        "Thời lượng", "Thời lượng (phút):",
        initialvalue=30, minvalue=1, maxvalue=1440, parent=root,
    )
    if dur is None:
        return None
    ctx_tag = simpledialog.askstring(
        "Ngữ cảnh", "Ngữ cảnh (work / personal / leisure):",
        initialvalue="personal", parent=root,
    ) or "personal"
    return {
        "title": title.strip(),
        "kind": "TASK",
        "start_local": start_str.strip(),
        "duration_min": dur,
        "context_tag": ctx_tag.strip() or "personal",
        "flexibility": "MOVABLE",
    }


def build_schedule_dialog_callbacks(root) -> dict:
    """Return modal dialog callback map bound to the AvatarWindow Tk root."""
    return {
        "confirm_cancel": lambda title: _confirm_cancel(root, title),
        "prompt_edit_time": lambda item_dict: _prompt_edit_time(root, item_dict),
        "prompt_create": lambda default_date: _prompt_create(root, default_date),
    }
