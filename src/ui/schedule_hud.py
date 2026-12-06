"""Pure block builders for the Schedule, Timeline & Tasklist HUD (no Tkinter imports)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional


def _nav_buttons(view: str) -> tuple:
    tabs = [
        ("HÔM NAY", {"action": "switch_view", "view": "today"}, "go" if view == "today" else "off"),
        ("7 NGÀY TỚI", {"action": "switch_view", "view": "upcoming"}, "go" if view == "upcoming" else "off"),
        ("TASKLIST", {"action": "switch_view", "view": "tasks"}, "go" if view == "tasks" else "off"),
    ]
    return ("buttons", tabs)


def _action_bar(snapshot: Dict[str, Any]) -> tuple:
    btns = [
        ("+ THÊM MỚI", {"action": "open_create"}, "go"),
        ("LÀM MỚI", {"action": "refresh"}, "off"),
    ]
    if snapshot.get("last_audit_id"):
        btns.append(("HOÀN TÁC", {"action": "undo", "audit_id": snapshot["last_audit_id"]}, "off"))
    return ("buttons", btns)


def _source_label(item: Dict[str, Any]) -> str:
    src = item.get("source")
    if src == "google":
        return "Google (chỉ đọc)"
    if src == "legacy_do":
        return "Hẹn tự làm"
    return "Cục bộ"


def _status_badges(snapshot: Dict[str, Any]) -> List[tuple]:
    blocks: List[tuple] = []
    if snapshot.get("notice"):
        blocks.append(("badge", str(snapshot["notice"]), "info"))
    if snapshot.get("error"):
        blocks.append(("badge", str(snapshot["error"]), "warn"))
    g_state = snapshot.get("google_status")
    if g_state == "loading":
        blocks.append(("badge", "Đang tải sự kiện Google Calendar ở nền...", "info"))
    elif g_state == "error" and snapshot.get("google_error"):
        blocks.append(("badge", f"Google Calendar: {snapshot['google_error']}", "warn"))
    elif g_state == "ready" and snapshot.get("google_synced_label"):
        blocks.append(("badge", f"Google Calendar: {snapshot['google_synced_label']}", "info"))
    return blocks


def schedule_hud_blocks(snapshot: Optional[Dict[str, Any]]) -> List[tuple]:
    """Build HUD blocks for today's timeline, 7-day upcoming events, or tasklist."""
    if not snapshot:
        return []

    sub_view = snapshot.get("sub_view")
    if sub_view == "detail" and snapshot.get("detail_item"):
        return schedule_detail_blocks(
            snapshot["detail_item"],
            suggested_slots=snapshot.get("suggested_slots"),
            conflict_report=snapshot.get("conflict_report"),
        )
    if sub_view == "conflict" and snapshot.get("pending_draft"):
        return schedule_conflict_blocks(
            snapshot["pending_draft"],
            conflict_report=snapshot.get("conflict_report"),
            suggested_slots=snapshot.get("suggested_slots"),
        )

    view = snapshot.get("view") or "today"
    blocks: List[tuple] = [_nav_buttons(view), _action_bar(snapshot)]
    blocks.extend(_status_badges(snapshot))

    if view == "today":
        blocks.extend(_today_blocks(snapshot))
    elif view == "upcoming":
        blocks.extend(_upcoming_blocks(snapshot))
    elif view == "tasks":
        blocks.extend(_tasklist_blocks(snapshot))
    else:
        blocks.extend(_today_blocks(snapshot))

    return blocks


def _today_blocks(snapshot: Dict[str, Any]) -> List[tuple]:
    day_label = snapshot.get("day_label") or snapshot.get("target_date") or "Hôm nay"
    blocks: List[tuple] = [
        ("header", f"Lịch trình · {day_label}"),
        ("buttons", [
            ("< HÔM QUA", {"action": "shift_day", "delta": -1}, "off"),
            ("HÔM NAY", {"action": "shift_day", "delta": 0}, "go" if snapshot.get("is_today") else "off"),
            ("NGÀY MAI >", {"action": "shift_day", "delta": 1}, "off"),
        ]),
    ]

    all_day = list(snapshot.get("all_day_events") or [])
    if all_day:
        blocks.append(("header", "Cả ngày"))
        for ev in all_day:
            readonly = bool(ev.get("readonly"))
            val = None if readonly else {"action": "select_item", "item_id": ev.get("item_id"), "source": ev.get("source")}
            meta = [x for x in (ev.get("context_tag"), _source_label(ev)) if x]
            blocks.append(("card", {
                "title": str(ev.get("title") or "(không tiêu đề)"),
                "meta": meta,
                "lines": ["Bấm để xem/chỉnh sửa."] if not readonly else [],
                "photos": [],
            }, val))

    timeline_events = list(snapshot.get("timeline_events") or [])
    routines = list(snapshot.get("timeline_routines") or [])
    start_hour = int(snapshot.get("start_hour", 6))
    end_hour = int(snapshot.get("end_hour", 24))
    for ev in timeline_events:
        s_m = max(0, int(ev.get("start_min", 0)) - int(ev.get("travel_before_min") or 0))
        e_m = min(1440, int(ev.get("end_min", 0)) + int(ev.get("travel_after_min") or 0))
        if s_m < start_hour * 60:
            start_hour = max(0, s_m // 60)
        if e_m > end_hour * 60:
            end_hour = min(24, (e_m + 59) // 60)

    tl_events_payload = []
    for ev in timeline_events:
        readonly = bool(ev.get("readonly"))
        val = None if readonly else {"action": "select_item", "item_id": ev.get("item_id"), "source": ev.get("source")}
        tl_events_payload.append({
            "start_min": ev.get("start_min", 0),
            "end_min": ev.get("end_min", 15),
            "travel_before_min": ev.get("travel_before_min", 0),
            "travel_after_min": ev.get("travel_after_min", 0),
            "title": ev.get("title", ""),
            "time_label": ev.get("time_label", ""),
            "meta": " · ".join(x for x in (ev.get("context_tag"), _source_label(ev)) if x),
            "tone": ev.get("tone", "local"),
            "value": val,
        })

    blocks.append(("timeline", {
        "start_hour": start_hour,
        "end_hour": end_hour,
        "now_minute": snapshot.get("now_minute"),
        "routines": routines,
        "events": tl_events_payload,
    }))

    if not timeline_events and not all_day:
        blocks.append(("body", "Không có sự kiện hoặc việc có giờ trong ngày này."))

    return blocks


def _upcoming_blocks(snapshot: Dict[str, Any]) -> List[tuple]:
    days = list(snapshot.get("upcoming_days") or [])
    if not days:
        return [
            ("header", "Sự kiện sắp tới (7 ngày)"),
            ("body", "Không có sự kiện hoặc lịch nhắc nào trong 7 ngày tới."),
        ]

    blocks: List[tuple] = []
    for day_group in days:
        blocks.append(("header", str(day_group.get("label") or day_group.get("date") or "")))
        for ev in day_group.get("events") or []:
            readonly = bool(ev.get("readonly"))
            val = None if readonly else {
                "action": "select_item",
                "item_id": ev.get("item_id"),
                "source": ev.get("source"),
            }
            meta_parts = [
                str(ev.get("time_label") or ""),
                str(ev.get("context_tag") or ""),
                _source_label(ev),
            ]
            if ev.get("hardness"):
                meta_parts.append(str(ev["hardness"]))
            blocks.append(("card", {
                "title": str(ev.get("title") or "(không tiêu đề)"),
                "meta": [m for m in meta_parts if m],
                "lines": [],
                "photos": [],
            }, val))
    return blocks


def _tasklist_blocks(snapshot: Dict[str, Any]) -> List[tuple]:
    include_done = bool(snapshot.get("include_done"))
    toggle_label = "ẨN VIỆC ĐÃ XONG" if include_done else "HIỆN VIỆC ĐÃ XONG"
    blocks: List[tuple] = [
        ("header", "Danh sách việc cần làm (Tasklist)"),
        ("buttons", [(toggle_label, {"action": "toggle_done"}, "off")]),
    ]

    tasks = list(snapshot.get("tasks") or [])
    pending = [t for t in tasks if t.get("status") != "DONE"]
    done = [t for t in tasks if t.get("status") == "DONE"]

    if not pending and (not include_done or not done):
        blocks.append(("body", "Hiện không có việc nào trong danh sách."))
        return blocks

    if pending:
        blocks.append(("header", f"Chưa xong ({len(pending)})"))
        for t in pending:
            blocks.append(_task_card(t))

    if include_done and done:
        blocks.append(("header", f"Đã hoàn thành ({len(done)})"))
        for t in done:
            blocks.append(_task_card(t))

    return blocks


def _task_card(task: Dict[str, Any]) -> tuple:
    meta = []
    if task.get("schedule_label"):
        meta.append(str(task["schedule_label"]))
    else:
        meta.append("Chưa xếp giờ")
    if task.get("context_tag"):
        meta.append(str(task["context_tag"]))
    if task.get("priority") is not None:
        meta.append(f"P{task['priority']}")
    if task.get("deadline_label"):
        meta.append(f"Hạn: {task['deadline_label']}")
    return ("card", {
        "title": str(task.get("title") or "(không tiêu đề)"),
        "meta": meta,
        "lines": ["Bấm để hoàn thành, xếp giờ hoặc chỉnh sửa."],
        "photos": [],
    }, {"action": "select_item", "item_id": task.get("item_id"), "source": "local"})


def schedule_detail_blocks(
    item: Dict[str, Any],
    *,
    suggested_slots: Optional[List[Dict[str, Any]]] = None,
    conflict_report: Optional[Dict[str, Any]] = None,
) -> List[tuple]:
    """Detail + CRUD sub-view for a single local item or legacy kind='do' item."""
    source = item.get("source")
    blocks: List[tuple] = [
        ("header", str(item.get("title") or "(không tiêu đề)")),
        ("field", "Nguồn", _source_label(item)),
        ("field", "Loại", str(item.get("kind") or "TASK")),
        ("field", "Trạng thái", str(item.get("status") or "SCHEDULED")),
    ]
    if item.get("time_label"):
        blocks.append(("field", "Thời gian", str(item["time_label"])))
    if item.get("context_tag"):
        blocks.append(("field", "Ngữ cảnh", str(item["context_tag"])))
    if item.get("hardness"):
        blocks.append(("field", "Độ cứng", f"{item['hardness']} / {item.get('flexibility', 'MOVABLE')}"))
    if item.get("priority") is not None:
        blocks.append(("field", "Ưu tiên", f"Mức {item['priority']}"))

    if source == "legacy_do":
        blocks.append(("body", "Đây là lệnh tự động chạy theo lịch (schedule_action)."))
        blocks.append(("buttons", [
            ("HUỶ LỆNH", {"action": "cancel_legacy_do", "item_id": item.get("item_id")}, "off"),
            ("QUAY LẠI", {"action": "back_main"}, "go"),
        ]))
        return blocks

    item_id = item.get("item_id")
    if item.get("status") != "DONE":
        row1 = []
        if item.get("kind") == "TASK":
            row1.append(("HOÀN THÀNH", {"action": "complete_item", "item_id": item_id}, "go"))
        row1.append(("SỬA GIỜ", {"action": "open_edit_time", "item_id": item_id}, "off"))
        row1.append(("GỢI Ý SLOT", {"action": "suggest_for_item", "item_id": item_id}, "off"))
        blocks.append(("buttons", row1))

    row2 = []
    if item.get("pending_reminder_id"):
        rem_id = item["pending_reminder_id"]
        row2.append(("HOÃN 10P", {"action": "snooze_item", "reminder_id": rem_id, "minutes": 10}, "off"))
        row2.append(("HOÃN 30P", {"action": "snooze_item", "reminder_id": rem_id, "minutes": 30}, "off"))
    row2.append(("HUỶ LỊCH", {"action": "cancel_item", "item_id": item_id}, "off"))
    row2.append(("QUAY LẠI", {"action": "back_main"}, "go"))
    blocks.append(("buttons", row2))

    if conflict_report and conflict_report.get("conflicts"):
        blocks.append(("header", f"Xung đột ({conflict_report.get('status')})"))
        for c in conflict_report["conflicts"]:
            blocks.append(("badge", f"{c['severity']}: {c['title']} ({c['range']})",
                           "warn" if c["severity"] != "OK" else "info"))

    if suggested_slots is not None:
        blocks.append(("header", "Khung giờ gợi ý để dời"))
        if not suggested_slots:
            blocks.append(("body", "Không tìm thấy khung giờ trống phù hợp trong 7 ngày tới."))
        else:
            for slot in suggested_slots:
                blocks.append(("card", {
                    "title": f"{slot['weekday']} {slot['date']} · {slot['range']}",
                    "meta": [f"Tier {slot['tier']}" + (f" · {slot['warning_reason']}" if slot.get("warning_reason") else "")],
                    "lines": ["Bấm để dời sang khung giờ này."],
                    "photos": [],
                }, {
                    "action": "apply_slot",
                    "item_id": item_id,
                    "start_utc": slot["start_utc"],
                    "end_utc": slot["end_utc"],
                }))

    return blocks


def schedule_conflict_blocks(
    draft: Dict[str, Any],
    *,
    conflict_report: Optional[Dict[str, Any]] = None,
    suggested_slots: Optional[List[Dict[str, Any]]] = None,
) -> List[tuple]:
    """Conflict/warning prompt when adding or editing a local item via GUI."""
    status = (conflict_report or {}).get("status") or "CONFLICT"
    blocks: List[tuple] = [
        ("header", f"Kiểm tra lịch · {draft.get('title', '')}"),
        ("field", "Khung giờ chọn", str(draft.get("time_label") or "")),
        ("badge", (
            "Khung giờ bị xung đột STRICT (CONFLICT)."
            if status == "CONFLICT"
            else "Khung giờ lệch ngữ cảnh (WARN), bạn vẫn có thể chọn slot khác hoặc lưu."
        ), "warn"),
    ]
    for c in (conflict_report or {}).get("conflicts") or []:
        blocks.append(("body", f"- {c['severity']}: {c['title']} ({c['range']})"))

    if suggested_slots:
        blocks.append(("header", "Slot gợi ý thay thế"))
        for slot in suggested_slots:
            blocks.append(("card", {
                "title": f"{slot['weekday']} {slot['date']} · {slot['range']}",
                "meta": [f"Tier {slot['tier']}" + (f" · {slot['warning_reason']}" if slot.get("warning_reason") else "")],
                "lines": ["Bấm để dùng khung giờ này và lưu ngay."],
                "photos": [],
            }, {
                "action": "commit_draft_slot",
                "start_utc": slot["start_utc"],
                "end_utc": slot["end_utc"],
            }))

    btns = [("HUỶ BỎ", {"action": "back_main"}, "off")]
    if status == "WARN":
        btns.append(("VẪN LƯU", {"action": "force_commit_draft"}, "go"))
    blocks.append(("buttons", btns))
    return blocks
