"""Schedule / Timeline / Tasklist HUD controller."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from scheduler.calendar_sources import (
    collect_day_sources,
    collect_upcoming_sources,
    fetch_google_calendar_safe,
)
from scheduler.llm_contract import _WEEKDAY_VI
from scheduler.models import parse_utc
from scheduler.service import SchedulerService


class ScheduleHudController:
    """Data aggregator, async Google Calendar cacher, and GUI CRUD controller for Schedule HUD."""

    GOOGLE_CACHE_TTL_S = 60.0

    def __init__(
        self,
        core: Optional[SchedulerService],
        *,
        legacy_scheduler=None,
        mcp=None,
        bus=None,
        google_ttl_s: float = GOOGLE_CACHE_TTL_S,
    ) -> None:
        import threading
        import time

        self.core = core
        self.legacy_scheduler = legacy_scheduler
        self.mcp = mcp
        self.bus = bus
        self.google_ttl_s = float(google_ttl_s)
        self._lock = threading.RLock()
        self._state_lock = threading.RLock()
        self._visible = False
        self._view = "today"
        self._target_date: Optional[date] = None
        self._include_done = False
        self._sub_view: Optional[str] = None
        self._selected_item_id: Optional[int] = None
        self._selected_source: Optional[str] = None
        self._pending_draft: Optional[Dict[str, Any]] = None
        self._suggested_slots: Optional[List[Dict[str, Any]]] = None
        self._conflict_report: Optional[Dict[str, Any]] = None
        self._notice: Optional[str] = None
        self._error: Optional[str] = None

        self._google_events: List[Dict[str, Any]] = []
        self._google_status: str = "disabled" if mcp is None else "idle"
        self._google_error: Optional[str] = None
        self._google_fetched_at: float = 0.0
        self._google_synced_label: Optional[str] = None
        self._google_fetching = False
        self._threading = threading
        self._time = time

    def set_visible(self, visible: bool) -> None:
        with self._state_lock:
            self._visible = bool(visible)
            if not self._visible:
                self._sub_view = None
                self._pending_draft = None
                self._suggested_slots = None
                self._conflict_report = None
                self._notice = None
                self._error = None

    def is_visible(self) -> bool:
        with self._state_lock:
            return self._visible

    def _tz(self) -> ZoneInfo:
        tz_name = self.core.config.tz if self.core is not None else "Asia/Ho_Chi_Minh"
        return ZoneInfo(tz_name)

    def _trigger_google_refresh(self, *, force: bool = False) -> None:
        if self.mcp is None:
            return
        now_m = self._time.monotonic()
        with self._lock:
            fresh = (now_m - self._google_fetched_at) < self.google_ttl_s
            if not force and fresh and self._google_status == "ready":
                return
            if self._google_fetching:
                return
            self._google_fetching = True
            self._google_status = "loading"
            self._google_error = None

        def _worker():
            tz = self._tz()
            res = fetch_google_calendar_safe(
                self.mcp,
                tz_name=tz.key or str(tz),
                include_upcoming=True,
                filter_window=False,
            )
            if res.status == "ready":
                synced_lbl = datetime.now(tz).strftime("%H:%M")
                with self._lock:
                    self._google_events = res.events
                    self._google_status = "ready"
                    self._google_error = None
                    self._google_fetched_at = self._time.monotonic()
                    self._google_synced_label = f"đồng bộ {synced_lbl} ({len(res.events)} sự kiện)"
                    self._google_fetching = False
            elif res.status == "unavailable":
                with self._lock:
                    self._google_status = "disabled"
                    self._google_error = None
                    self._google_fetching = False
            else:
                with self._lock:
                    self._google_status = "error"
                    self._google_error = (res.error or "Google Calendar lỗi")[:120]
                    self._google_fetching = False
            self.refresh_if_open(force_google=False)

        self._threading.Thread(target=_worker, name="alice-gcal-hud", daemon=True).start()

    def build_snapshot(
        self,
        *,
        view: Optional[str] = None,
        target_date: Optional[date] = None,
        include_done: Optional[bool] = None,
        now: Optional[datetime] = None,
        fetch_google: bool = True,
    ) -> Dict[str, Any]:
        tz = self._tz()
        now_local = (now.astimezone(tz) if (now and now.tzinfo) else
                     (now.replace(tzinfo=tz) if now else datetime.now(tz)))
        today = now_local.date()

        with self._state_lock:
            if view is not None:
                self._view = view
            if target_date is not None:
                self._target_date = target_date
            elif self._target_date is None:
                self._target_date = today
            if include_done is not None:
                self._include_done = bool(include_done)

            cur_view = self._view
            cur_date = self._target_date
            cur_include_done = self._include_done
            cur_sub_view = self._sub_view
            sel_id = self._selected_item_id
            sel_src = self._selected_source
            pending_draft = dict(self._pending_draft) if self._pending_draft else None
            suggested_slots = list(self._suggested_slots) if self._suggested_slots is not None else None
            conflict_report = dict(self._conflict_report) if self._conflict_report else None
            notice = self._notice
            error = self._error

        if fetch_google and self.mcp is not None:
            self._trigger_google_refresh(force=False)

        with self._lock:
            google_events = list(self._google_events)
            g_status = self._google_status
            g_error = self._google_error
            g_synced = self._google_synced_label

        last_audit_id = None
        if self.core is not None:
            with self.core.store.read() as conn:
                row = conn.execute(
                    "SELECT id FROM audit_log WHERE undone = 0 ORDER BY id DESC LIMIT 1"
                ).fetchone()
                if row is not None:
                    last_audit_id = int(row["id"])

        detail_item = None
        if cur_sub_view == "detail" and sel_id is not None:
            detail_item = self._load_detail_item(sel_id, sel_src, tz)
            if detail_item is None:
                cur_sub_view = None

        snapshot: Dict[str, Any] = {
            "view": cur_view,
            "target_date": cur_date.isoformat(),
            "day_label": f"{_WEEKDAY_VI[cur_date.weekday()]} {cur_date:%d/%m/%Y}",
            "is_today": cur_date == today,
            "now_minute": (now_local.hour * 60 + now_local.minute) if cur_date == today else None,
            "include_done": cur_include_done,
            "sub_view": cur_sub_view,
            "detail_item": detail_item,
            "pending_draft": pending_draft,
            "suggested_slots": suggested_slots,
            "conflict_report": conflict_report,
            "notice": notice,
            "error": error,
            "last_audit_id": last_audit_id,
            "google_status": g_status,
            "google_error": g_error,
            "google_synced_label": g_synced,
            "all_day_events": [],
            "timeline_events": [],
            "timeline_routines": [],
            "upcoming_days": [],
            "tasks": [],
        }

        if cur_view == "today" or cur_sub_view is None:
            self._populate_today(snapshot, cur_date, tz, google_events)
        if cur_view == "upcoming":
            self._populate_upcoming(snapshot, today, tz, google_events)
        if cur_view == "tasks":
            self._populate_tasks(snapshot, cur_include_done, tz)

        return snapshot

    def _populate_today(self, snapshot, cur_date, tz, google_events):
        all_day, tl_events, tl_routines = collect_day_sources(
            self.core,
            self.legacy_scheduler,
            google_events,
            cur_date,
            tz,
        )
        snapshot["all_day_events"] = all_day
        snapshot["timeline_events"] = tl_events
        snapshot["timeline_routines"] = tl_routines

    def _populate_upcoming(self, snapshot, today, tz, google_events):
        snapshot["upcoming_days"] = collect_upcoming_sources(
            self.core,
            self.legacy_scheduler,
            google_events,
            today,
            tz,
        )

    def _populate_tasks(self, snapshot, include_done, tz):
        if self.core is None:
            return
        allowed = ("UNSCHEDULED", "SCHEDULED", "DONE") if include_done else ("UNSCHEDULED", "SCHEDULED")
        tasks_out = []
        for it in self.core.list_items(kind="TASK"):
            if it.status not in allowed:
                continue
            sched_lbl = None
            if it.status == "SCHEDULED" and it.start_utc:
                s_loc = parse_utc(it.start_utc, default_tz=self.core.config.tz).astimezone(tz)
                sched_lbl = f"{s_loc:%H:%M %d/%m}"
            dl_lbl = None
            if it.deadline_utc:
                d_loc = parse_utc(it.deadline_utc, default_tz=self.core.config.tz).astimezone(tz)
                dl_lbl = f"{d_loc:%d/%m}"
            elif it.date_local and it.status == "UNSCHEDULED":
                dl_lbl = it.date_local
            tasks_out.append({
                "item_id": it.id,
                "title": it.title,
                "status": it.status,
                "context_tag": it.context_tag,
                "priority": it.priority,
                "schedule_label": sched_lbl,
                "deadline_label": dl_lbl,
            })
        tasks_out.sort(key=lambda t: (1 if t["status"] == "DONE" else 0, t["priority"], t["item_id"] or 0))
        snapshot["tasks"] = tasks_out

    def _load_detail_item(self, item_id, source, tz) -> Optional[Dict[str, Any]]:
        if source == "legacy_do" and self.legacy_scheduler is not None:
            for row in self.legacy_scheduler.list():
                if str(row.get("id")) == str(item_id) and row.get("kind") == "do":
                    dt = datetime.fromisoformat(row["fire_at"])
                    return {
                        "item_id": row["id"],
                        "source": "legacy_do",
                        "kind": "ACTION",
                        "status": "SCHEDULED",
                        "title": row["message"],
                        "time_label": f"{dt:%H:%M %d/%m/%Y}",
                    }
            return None

        if self.core is None:
            return None
        try:
            it = self.core.get_item(int(item_id))
        except (LookupError, TypeError, ValueError):
            return None

        time_label = None
        if it.is_all_day and it.date_local:
            time_label = f"Cả ngày ({it.date_local})"
        elif it.start_utc and it.end_utc:
            s_loc = parse_utc(it.start_utc, default_tz=self.core.config.tz).astimezone(tz)
            e_loc = parse_utc(it.end_utc, default_tz=self.core.config.tz).astimezone(tz)
            time_label = f"{_WEEKDAY_VI[s_loc.weekday()]} {s_loc:%d/%m/%Y} · {s_loc:%H:%M}-{e_loc:%H:%M}"
        elif it.date_local:
            time_label = f"Hạn: {it.date_local}"

        pending_rem_id = None
        with self.core.store.read() as conn:
            rem_row = conn.execute(
                "SELECT id FROM reminders WHERE item_id = ? AND status IN ('PENDING', 'FIRED') "
                "ORDER BY fire_at_utc ASC LIMIT 1",
                (it.id,),
            ).fetchone()
            if rem_row is not None:
                pending_rem_id = int(rem_row["id"])

        return {
            "item_id": it.id,
            "source": "local",
            "kind": it.kind,
            "status": it.status,
            "title": it.title,
            "time_label": time_label,
            "context_tag": it.context_tag,
            "hardness": it.hardness,
            "flexibility": it.flexibility,
            "priority": it.priority,
            "duration_min": it.duration_min,
            "start_local_iso": (
                parse_utc(it.start_utc, default_tz=self.core.config.tz).astimezone(tz).strftime("%Y-%m-%d %H:%M")
                if it.start_utc else ""
            ),
            "pending_reminder_id": pending_rem_id,
        }

    def open_hud(self, *, view: Optional[str] = None, target_date: Optional[date] = None) -> None:
        with self._state_lock:
            self._visible = True
            self._sub_view = None
            self._notice = None
            self._error = None
        snap = self.build_snapshot(view=view, target_date=target_date, fetch_google=True)
        if self.bus is not None:
            self.bus.emit_schedule_hud(snap)

    def hide_hud(self) -> None:
        self.set_visible(False)
        if self.bus is not None:
            self.bus.emit_schedule_hud({"action": "hide"})

    def refresh_if_open(self, *, force_google: bool = False) -> None:
        if not self.is_visible() or self.bus is None:
            return
        if force_google and self.mcp is not None:
            self._trigger_google_refresh(force=True)
        snap = self.build_snapshot(fetch_google=False)
        self.bus.emit_schedule_hud(snap)

    def _check_and_suggest(
        self,
        *,
        start_utc: datetime,
        end_utc: datetime,
        context_tag: str,
        duration_min: int,
        exclude_item_id: Optional[int] = None,
    ):
        from scheduler.conflicts import check_conflicts
        from scheduler.suggest import suggest_slots

        tz = self._tz()
        report = check_conflicts(
            self.core.store, start_utc, end_utc, context_tag, exclude_item_id=exclude_item_id
        )
        if report.status == "OK":
            return report, []
        pref_loc = start_utc.astimezone(tz)
        res = suggest_slots(
            self.core.store,
            duration_min=duration_min,
            context_tag=context_tag,
            preferred_date=pref_loc.date(),
            preferred_start_utc=start_utc,
            config=self.core.config,
            exclude_item_id=exclude_item_id,
        )
        slots = [
            {
                "start_utc": s.start_utc.isoformat(),
                "end_utc": s.end_utc.isoformat(),
                "date": s.start_utc.astimezone(tz).date().isoformat(),
                "weekday": _WEEKDAY_VI[s.start_utc.astimezone(tz).weekday()],
                "range": f"{s.start_utc.astimezone(tz):%H:%M}-{s.end_utc.astimezone(tz):%H:%M}",
                "tier": s.tier,
                "warning_reason": s.warning_reason,
            }
            for s in res.slots
        ]
        rep_dict = {
            "status": report.status,
            "conflicts": [
                {
                    "severity": c.severity,
                    "title": c.blocker_title,
                    "range": f"{c.start_utc.astimezone(tz):%H:%M}-{c.end_utc.astimezone(tz):%H:%M}",
                }
                for c in report.conflicts
            ],
        }
        return rep_dict, slots

    def handle_action(
        self,
        request: Dict[str, Any],
        *,
        dialog_callbacks: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Handle HUD button/card clicks and return refreshed snapshot."""
        if not isinstance(request, dict):
            return self.build_snapshot(fetch_google=False)

        action = request.get("action")
        tz = self._tz()
        cbs = dialog_callbacks or {}

        with self._state_lock:
            self._notice = None
            self._error = None

        try:
            if action == "switch_view":
                with self._state_lock:
                    self._sub_view = None
                    self._suggested_slots = None
                    self._conflict_report = None
                    self._pending_draft = None
                return self.build_snapshot(view=request.get("view", "today"), fetch_google=True)

            if action == "shift_day":
                delta = int(request.get("delta", 0))
                today = datetime.now(tz).date()
                with self._state_lock:
                    base = self._target_date or today
                    self._target_date = today if delta == 0 else (base + timedelta(days=delta))
                    self._sub_view = None
                return self.build_snapshot(view="today", fetch_google=False)

            if action == "toggle_done":
                with self._state_lock:
                    self._include_done = not self._include_done
                return self.build_snapshot(view="tasks", fetch_google=False)

            if action == "refresh":
                if self.mcp is not None:
                    self._trigger_google_refresh(force=True)
                return self.build_snapshot(fetch_google=False)

            if action == "back_main":
                with self._state_lock:
                    self._sub_view = None
                    self._selected_item_id = None
                    self._selected_source = None
                    self._suggested_slots = None
                    self._conflict_report = None
                    self._pending_draft = None
                return self.build_snapshot(fetch_google=False)

            if action == "select_item":
                if request.get("source") == "google" or request.get("item_id") is None:
                    with self._state_lock:
                        self._error = "Sự kiện Google Calendar chỉ đọc."
                    return self.build_snapshot(fetch_google=False)
                with self._state_lock:
                    self._sub_view = "detail"
                    self._selected_item_id = request.get("item_id")
                    self._selected_source = request.get("source", "local")
                    self._suggested_slots = None
                    self._conflict_report = None
                return self.build_snapshot(fetch_google=False)

            if self.core is None:
                with self._state_lock:
                    self._error = "Lõi lập lịch chưa sẵn sàng."
                return self.build_snapshot(fetch_google=False)

            if action == "complete_item":
                it = self.core.get_item(int(request["item_id"]))
                self.core.complete_item(it.id, expected_version=it.version, actor="user")
                with self._state_lock:
                    self._sub_view = None
                    self._notice = f"Đã hoàn thành: {it.title}."

            elif action == "snooze_item":
                mins = int(request.get("minutes", 10))
                rem_id = int(request["reminder_id"])
                until_utc = datetime.now(tz) + timedelta(minutes=mins)
                self.core.reminder_engine.snooze(rem_id, until_utc)
                with self._state_lock:
                    self._sub_view = None
                    self._notice = f"Đã hoãn nhắc {mins} phút."

            elif action == "cancel_item":
                it = self.core.get_item(int(request["item_id"]))
                if not request.get("_confirmed"):
                    confirm_fn = cbs.get("confirm_cancel")
                    if confirm_fn and not confirm_fn(it.title):
                        return self.build_snapshot(fetch_google=False)
                self.core.cancel_item(it.id, expected_version=it.version, actor="user")
                with self._state_lock:
                    self._sub_view = None
                    self._notice = f"Đã huỷ: {it.title}."

            elif action == "cancel_legacy_do":
                if self.legacy_scheduler is not None:
                    self.legacy_scheduler.cancel(str(request["item_id"]))
                with self._state_lock:
                    self._sub_view = None
                    self._notice = "Đã huỷ lệnh hẹn tự làm."

            elif action == "undo":
                res = self.core.undo(int(request["audit_id"]), actor="user")
                with self._state_lock:
                    self._sub_view = None
                    if res.get("ok") or res.get("undone"):
                        self._notice = "Đã hoàn tác thay đổi gần nhất."
                    else:
                        self._error = str(res.get("reason") or "Không thể hoàn tác.")

            elif action == "suggest_for_item":
                from scheduler.suggest import suggest_slots

                it = self.core.get_item(int(request["item_id"]))
                pref_date = (
                    parse_utc(it.start_utc, default_tz=self.core.config.tz).astimezone(tz).date()
                    if it.start_utc else datetime.now(tz).date()
                )
                pref_start = parse_utc(it.start_utc, default_tz=self.core.config.tz) if it.start_utc else None
                res = suggest_slots(
                    self.core.store,
                    duration_min=it.duration_min,
                    context_tag=it.context_tag,
                    preferred_date=pref_date,
                    preferred_start_utc=pref_start,
                    config=self.core.config,
                    exclude_item_id=it.id,
                )
                slots = [
                    {
                        "start_utc": s.start_utc.isoformat(),
                        "end_utc": s.end_utc.isoformat(),
                        "date": s.start_utc.astimezone(tz).date().isoformat(),
                        "weekday": _WEEKDAY_VI[s.start_utc.astimezone(tz).weekday()],
                        "range": f"{s.start_utc.astimezone(tz):%H:%M}-{s.end_utc.astimezone(tz):%H:%M}",
                        "tier": s.tier,
                        "warning_reason": s.warning_reason,
                    }
                    for s in res.slots
                ]
                with self._state_lock:
                    self._sub_view = "detail"
                    self._selected_item_id = it.id
                    self._selected_source = "local"
                    self._suggested_slots = slots

            elif action == "apply_slot":
                it = self.core.get_item(int(request["item_id"]))
                s_dt = parse_utc(request["start_utc"], default_tz=self.core.config.tz)
                e_dt = parse_utc(request["end_utc"], default_tz=self.core.config.tz)
                if it.status == "UNSCHEDULED":
                    self.core.update_item(
                        it.id,
                        expected_version=it.version,
                        status="SCHEDULED",
                        start_utc=s_dt,
                        end_utc=e_dt,
                        actor="user",
                        reason="Xếp giờ qua HUD",
                    )
                else:
                    self.core.move_item(
                        it.id,
                        s_dt,
                        e_dt,
                        expected_version=it.version,
                        actor="user",
                        reason="Dời qua slot gợi ý HUD",
                    )
                with self._state_lock:
                    self._sub_view = None
                    self._suggested_slots = None
                    self._target_date = s_dt.astimezone(tz).date()
                    self._notice = f"Đã dời '{it.title}' sang {s_dt.astimezone(tz):%H:%M %d/%m}."

            elif action == "open_edit_time":
                it = self.core.get_item(int(request["item_id"]))
                edited = request.get("_edited")
                if edited is None:
                    prompt_edit = cbs.get("prompt_edit_time")
                    if not prompt_edit:
                        return self.build_snapshot(fetch_google=False)
                    edited = prompt_edit(self._load_detail_item(it.id, "local", tz))
                if not edited:
                    return self.build_snapshot(fetch_google=False)
                s_loc = datetime.strptime(edited["start_local"], "%Y-%m-%d %H:%M").replace(tzinfo=tz)
                dur = max(1, int(edited.get("duration_min") or it.duration_min))
                e_loc = s_loc + timedelta(minutes=dur)
                res_check, slots = self._check_and_suggest(
                    start_utc=s_loc, end_utc=e_loc, context_tag=it.context_tag,
                    duration_min=dur, exclude_item_id=it.id,
                )
                if not isinstance(res_check, dict):  # ConflictReport with OK
                    self.core.move_item(
                        it.id, s_loc, e_loc, expected_version=it.version, actor="user", reason="Sửa giờ trên HUD"
                    )
                    with self._state_lock:
                        self._sub_view = None
                        self._target_date = s_loc.date()
                        self._notice = f"Đã cập nhật giờ cho '{it.title}'."
                else:
                    with self._state_lock:
                        self._sub_view = "conflict"
                        self._pending_draft = {
                            "mode": "edit",
                            "item_id": it.id,
                            "version": it.version,
                            "title": it.title,
                            "kind": it.kind,
                            "context_tag": it.context_tag,
                            "duration_min": dur,
                            "start_utc": s_loc.isoformat(),
                            "end_utc": e_loc.isoformat(),
                            "time_label": f"{s_loc:%d/%m/%Y %H:%M}-{e_loc:%H:%M}",
                        }
                        self._conflict_report = res_check
                        self._suggested_slots = slots

            elif action == "open_create":
                draft = request.get("_created")
                if draft is None:
                    prompt_create = cbs.get("prompt_create")
                    if not prompt_create:
                        return self.build_snapshot(fetch_google=False)
                    draft = prompt_create(self._target_date or datetime.now(tz).date())
                if not draft or not (draft.get("title") or "").strip():
                    return self.build_snapshot(fetch_google=False)
                title = draft["title"].strip()
                kind = draft.get("kind", "TASK")
                ctx_tag = draft.get("context_tag", "personal")
                flex = draft.get("flexibility", "MOVABLE")
                dur = max(1, int(draft.get("duration_min") or 30))
                start_raw = (draft.get("start_local") or "").strip()
                if not start_raw:
                    self.core.create_item(
                        kind="TASK", title=title, context_tag=ctx_tag, status="UNSCHEDULED",
                        flexibility=flex, duration_min=dur, actor="user",
                    )
                    with self._state_lock:
                        self._sub_view = None
                        self._view = "tasks"
                        self._notice = f"Đã thêm việc: {title}."
                else:
                    s_loc = datetime.strptime(start_raw, "%Y-%m-%d %H:%M").replace(tzinfo=tz)
                    e_loc = s_loc + timedelta(minutes=dur)
                    res_check, slots = self._check_and_suggest(
                        start_utc=s_loc, end_utc=e_loc, context_tag=ctx_tag, duration_min=dur
                    )
                    if not isinstance(res_check, dict):
                        self.core.create_item(
                            kind=kind, title=title, context_tag=ctx_tag, status="SCHEDULED",
                            flexibility=flex, duration_min=dur, start_utc=s_loc, end_utc=e_loc, actor="user",
                        )
                        with self._state_lock:
                            self._sub_view = None
                            self._target_date = s_loc.date()
                            self._notice = f"Đã tạo: {title}."
                    else:
                        with self._state_lock:
                            self._sub_view = "conflict"
                            self._pending_draft = {
                                "mode": "create",
                                "title": title,
                                "kind": kind,
                                "context_tag": ctx_tag,
                                "flexibility": flex,
                                "duration_min": dur,
                                "start_utc": s_loc.isoformat(),
                                "end_utc": e_loc.isoformat(),
                                "time_label": f"{s_loc:%d/%m/%Y %H:%M}-{e_loc:%H:%M}",
                            }
                            self._conflict_report = res_check
                            self._suggested_slots = slots

            elif action in ("commit_draft_slot", "force_commit_draft"):
                with self._state_lock:
                    draft = dict(self._pending_draft or {})
                if not draft:
                    return self.build_snapshot(fetch_google=False)
                s_dt = parse_utc(
                    request["start_utc"] if action == "commit_draft_slot" else draft["start_utc"],
                    default_tz=self.core.config.tz,
                )
                e_dt = parse_utc(
                    request["end_utc"] if action == "commit_draft_slot" else draft["end_utc"],
                    default_tz=self.core.config.tz,
                )
                if draft.get("mode") == "edit":
                    self.core.move_item(
                        int(draft["item_id"]), s_dt, e_dt,
                        expected_version=int(draft["version"]), actor="user", reason="Cập nhật qua HUD",
                    )
                else:
                    self.core.create_item(
                        kind=draft.get("kind", "TASK"),
                        title=draft["title"],
                        context_tag=draft.get("context_tag", "personal"),
                        status="SCHEDULED",
                        flexibility=draft.get("flexibility", "MOVABLE"),
                        duration_min=int(draft.get("duration_min", 30)),
                        start_utc=s_dt,
                        end_utc=e_dt,
                        actor="user",
                    )
                with self._state_lock:
                    self._sub_view = None
                    self._pending_draft = None
                    self._conflict_report = None
                    self._suggested_slots = None
                    self._target_date = s_dt.astimezone(tz).date()
                    self._notice = f"Đã lưu '{draft['title']}'."

        except Exception as exc:
            with self._state_lock:
                self._error = str(exc)

        return self.build_snapshot(fetch_google=False)
