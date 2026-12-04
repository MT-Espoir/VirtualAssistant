"""Tests for Schedule / Timeline / Tasklist HUD, Google Calendar read-only cache, CRUD, and triggers."""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from conftest import registry_with
from scheduler.alice_bridge import ScheduleHudController, parse_google_calendar_lines
from scheduler.models import SchedulerConfig
from scheduler.reminders import ReminderEngine
from scheduler.service import SchedulerService
from scheduler.store import SchedulerStore
from services.scheduler import ReminderScheduler
from ui.schedule_hud import schedule_hud_blocks
from utils.events import AssistantBus
from voice.fast_commands import match_schedule_hud_command

TZ = ZoneInfo("Asia/Ho_Chi_Minh")


def _make_env(tmp_path: Path, *, mcp=None):
    db_path = tmp_path / "hud_sched.db"
    store = SchedulerStore(db_path)
    cfg = SchedulerConfig()
    engine = ReminderEngine(store, config=cfg)
    svc = SchedulerService(store, config=cfg, reminder_engine=engine)
    legacy = ReminderScheduler(store_path=str(tmp_path / "legacy_rem.json"))
    bus = AssistantBus()
    ctrl = ScheduleHudController(
        svc,
        legacy_scheduler=legacy,
        mcp=mcp,
        bus=bus,
        google_ttl_s=60.0,
    )
    return store, svc, legacy, bus, ctrl


def test_parse_google_calendar_lines():
    raw = (
        "Sự kiện 7 ngày tới:\n"
        "- 2026-12-08T09:30:00+07:00: Họp với giảng viên\n"
        "- 2026-12-09: Ngày lễ trường\n"
    )
    events = parse_google_calendar_lines(raw)
    assert len(events) == 2
    assert events[0]["source"] == "google"
    assert events[0]["readonly"] is True
    assert events[0]["is_all_day"] is False
    assert events[0]["date_local"] == "2026-12-08"
    assert events[0]["time_label"] == "09:30-10:30"
    assert events[1]["is_all_day"] is True
    assert events[1]["date_local"] == "2026-12-09"


def test_schedule_hud_blocks_tabs_and_readonly_google(tmp_path):
    _, svc, legacy, _, ctrl = _make_env(tmp_path)
    d = date(2026, 12, 8)
    svc.create_item(
        kind="EVENT",
        title="Lễ tốt nghiệp",
        context_tag="personal",
        hardness="STRICT",
        flexibility="FIXED",
        duration_min=120,
        start_utc=datetime(2026, 12, 8, 7, 0, tzinfo=TZ),
        end_utc=datetime(2026, 12, 8, 9, 0, tzinfo=TZ),
        travel_before_min=30,
    )
    svc.create_item(
        kind="TASK",
        title="Mua quà",
        context_tag="personal",
        status="UNSCHEDULED",
        priority=2,
    )
    legacy.add("mở youtube", datetime(2026, 12, 8, 22, 30), kind="do")

    # Inject cached Google event
    ctrl._google_events = parse_google_calendar_lines("- 2026-12-08T14:00:00+07:00: Họp Google")
    ctrl._google_status = "ready"

    # 1. Today tab with timeline
    snap_today = ctrl.build_snapshot(view="today", target_date=d, now=datetime(2026, 12, 8, 8, 0, tzinfo=TZ), fetch_google=False)
    blocks_today = schedule_hud_blocks(snap_today)
    tl_blocks = [b for b in blocks_today if b[0] == "timeline"]
    assert len(tl_blocks) == 1
    tl_data = tl_blocks[0][1]
    assert tl_data["now_minute"] == 8 * 60
    assert len(tl_data["routines"]) >= 1
    titles = {ev["title"]: ev for ev in tl_data["events"]}
    assert "Lễ tốt nghiệp" in titles and titles["Lễ tốt nghiệp"]["value"] is not None
    assert "(tự làm) mở youtube" in titles and titles["(tự làm) mở youtube"]["value"] is not None
    assert "Họp Google" in titles and titles["Họp Google"]["value"] is None  # read-only

    # 2. Upcoming tab
    snap_up = ctrl.build_snapshot(view="upcoming", now=datetime(2026, 12, 8, 8, 0, tzinfo=TZ), fetch_google=False)
    blocks_up = schedule_hud_blocks(snap_up)
    cards = [b for b in blocks_up if b[0] == "card"]
    google_cards = [c for c in cards if c[1]["title"] == "Họp Google"]
    local_cards = [c for c in cards if c[1]["title"] == "Lễ tốt nghiệp"]
    assert google_cards and google_cards[0][2] is None  # read-only
    assert local_cards and local_cards[0][2]["action"] == "select_item"

    # 3. Tasks tab
    snap_tasks = ctrl.build_snapshot(view="tasks", fetch_google=False)
    blocks_tasks = schedule_hud_blocks(snap_tasks)
    assert any(b[0] == "card" and b[1]["title"] == "Mua quà" for b in blocks_tasks)


def test_gui_crud_and_conflict_suggestion_flow(tmp_path):
    _, svc, _, _, ctrl = _make_env(tmp_path)
    # Existing strict item 09:00-11:00 on 2026-12-08
    svc.create_item(
        kind="EVENT",
        title="Họp cố định",
        context_tag="work",
        hardness="STRICT",
        flexibility="FIXED",
        duration_min=120,
        start_utc=datetime(2026, 12, 8, 9, 0, tzinfo=TZ),
        end_utc=datetime(2026, 12, 8, 11, 0, tzinfo=TZ),
    )

    # Create conflicting task via GUI -> enters conflict sub_view with suggested slots
    snap = ctrl.handle_action(
        {"action": "open_create"},
        dialog_callbacks={
            "prompt_create": lambda _d: {
                "title": "Đi cà phê",
                "kind": "TASK",
                "start_local": "2026-12-08 09:30",
                "duration_min": 60,
                "context_tag": "leisure",
                "flexibility": "MOVABLE",
            }
        },
    )
    assert snap["sub_view"] == "conflict"
    assert snap["conflict_report"]["status"] == "CONFLICT"
    assert len(snap["suggested_slots"]) >= 1

    # Commit first suggested slot
    chosen = snap["suggested_slots"][0]
    snap2 = ctrl.handle_action({
        "action": "commit_draft_slot",
        "start_utc": chosen["start_utc"],
        "end_utc": chosen["end_utc"],
    })
    assert snap2["sub_view"] is None
    items = [it for it in svc.list_items() if it.title == "Đi cà phê"]
    assert len(items) == 1
    coffee = items[0]

    # Select item -> detail view -> suggest -> apply_slot -> complete -> undo
    det = ctrl.handle_action({"action": "select_item", "item_id": coffee.id, "source": "local"})
    assert det["sub_view"] == "detail"
    det_slots = ctrl.handle_action({"action": "suggest_for_item", "item_id": coffee.id})
    assert det_slots["suggested_slots"]

    done_snap = ctrl.handle_action({"action": "complete_item", "item_id": coffee.id})
    assert done_snap["sub_view"] is None
    assert svc.get_item(coffee.id).status == "DONE"

    # Undo complete
    undone_snap = ctrl.handle_action({"action": "undo", "audit_id": done_snap["last_audit_id"]})
    assert "hoàn tác" in (undone_snap.get("notice") or "").lower()
    assert svc.get_item(coffee.id).status == "SCHEDULED"

    # Reject selecting Google event
    g_snap = ctrl.handle_action({"action": "select_item", "item_id": None, "source": "google"})
    assert "chỉ đọc" in (g_snap.get("error") or "").lower()


def test_async_google_calendar_cache_and_live_refresh(tmp_path):
    mcp = MagicMock()

    def _slow_gcal(*_args, **_kwargs):
        time.sleep(0.05)
        return "- 2026-12-08T15:00:00+07:00: Họp MCP"

    mcp.call_tool.side_effect = _slow_gcal
    _, _, _, bus, ctrl = _make_env(tmp_path, mcp=mcp)

    ctrl.open_hud(view="today", target_date=date(2026, 12, 8))
    events = bus.drain()
    assert any(ev.schedule_hud for ev in events)
    got_google = any(
        ev.schedule_hud and ev.schedule_hud.get("google_status") == "ready"
        for ev in events
    )

    deadline = time.monotonic() + 2.0
    while not got_google and time.monotonic() < deadline:
        for ev in bus.drain():
            if ev.schedule_hud and ev.schedule_hud.get("google_status") == "ready":
                got_google = True
        if got_google:
            break
        time.sleep(0.02)
    assert got_google is True
    assert mcp.call_tool.call_count == 1

    # Subsequent build_snapshot within TTL does not re-call MCP
    ctrl.build_snapshot(view="today", target_date=date(2026, 12, 8), fetch_google=True)
    assert mcp.call_tool.call_count == 1


def test_tools_and_fast_commands_trigger_schedule_hud(tmp_path):
    _, svc, legacy, bus, ctrl = _make_env(tmp_path)
    reg = registry_with(scheduler=legacy, scheduler_core=svc, schedule_hud=ctrl, bus=bus)

    reg.run("add_task", {"text": "Đọc sách"})
    reg.run("list_tasks", {})
    drained = [ev.schedule_hud for ev in bus.drain() if ev.schedule_hud]
    assert drained and drained[-1]["view"] == "tasks"

    reg.run("schedule_reminder", {"message": "Uống nước", "delay_minutes": 20})
    # Open state causes refresh_if_open to emit updated snapshot
    drained2 = [ev.schedule_hud for ev in bus.drain() if ev.schedule_hud]
    assert drained2

    reg.run("smart_schedule", {"intent": "list_schedule"})
    drained3 = [ev.schedule_hud for ev in bus.drain() if ev.schedule_hud]
    assert drained3 and drained3[-1]["view"] == "upcoming"

    assert match_schedule_hud_command("mở bảng lịch") == {"action": "show", "view": "today"}
    assert match_schedule_hud_command("xem tasklist") == {"action": "show", "view": "tasks"}
    assert match_schedule_hud_command("xem sự kiện sắp tới") == {"action": "show", "view": "upcoming"}
    assert match_schedule_hud_command("đóng bảng lịch") == {"action": "hide"}
    assert match_schedule_hud_command("nhắc tôi 3 giờ") is None


def test_hud_panel_renders_timeline_block_without_error():
    import tkinter as tk
    from ui.hud import HudPanel

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("No display available for Tk test")
    root.withdraw()
    try:
        panel = HudPanel(root, title="LỊCH & TASKLIST", size=(510, 670))
        panel.show([
            ("header", "Test Timeline"),
            ("timeline", {
                "start_hour": 6,
                "end_hour": 24,
                "now_minute": 600,
                "routines": [{"start_min": 480, "end_min": 1020, "label": "work"}],
                "events": [
                    {
                        "start_min": 540,
                        "end_min": 630,
                        "travel_before_min": 15,
                        "travel_after_min": 0,
                        "title": "Họp",
                        "time_label": "09:00-10:30",
                        "meta": "work · Cục bộ",
                        "tone": "local",
                        "value": {"action": "select_item", "item_id": 1},
                    },
                    {
                        "start_min": 570,
                        "end_min": 660,
                        "title": "Họp Google",
                        "time_label": "09:30-10:30",
                        "meta": "google",
                        "tone": "google",
                        "value": None,
                    },
                ],
            }),
        ])
        root.update_idletasks()
        assert panel._content_h > 0
        panel.hide()
    finally:
        root.destroy()
