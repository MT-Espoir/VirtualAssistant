"""Tests for Time Resolver (§11.3), Reminder Engine (§11.4), and Audit/Undo/Concurrency (§9)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import List, Tuple
from zoneinfo import ZoneInfo

import pytest

from scheduler.audit import list_audit
from scheduler.llm_contract import DateSpec, TaskIntent, TimeSpec
from scheduler.models import DEFAULT_TZ, SchedulerConfig, format_utc, parse_utc
from scheduler.reminders import ReminderEngine, SnoozeLimitError, sync_reminders_for_item
from scheduler.resolver import (
    TimeResolutionError,
    format_echo_back,
    resolve_date,
    resolve_intent_datetime,
    resolve_time_spec,
)
from scheduler.service import ConcurrencyError, SchedulerService
from scheduler.store import SchedulerStore

VN_TZ = ZoneInfo(DEFAULT_TZ)


def _local(d: date, hh: int, mm: int = 0) -> datetime:
    return datetime(d.year, d.month, d.day, hh, mm, 0, tzinfo=VN_TZ)


def _utc(d: date, hh: int, mm: int = 0) -> datetime:
    return _local(d, hh, mm).astimezone(timezone.utc)


def _make_service(tmp_path: Path, **cfg_kwargs) -> Tuple[SchedulerStore, SchedulerService]:
    store = SchedulerStore(tmp_path / "scheduler.db")
    cfg = SchedulerConfig(**cfg_kwargs)
    engine = ReminderEngine(store, config=cfg)
    svc = SchedulerService(store, config=cfg, reminder_engine=engine)
    return store, svc


# =============================================================================
# §11.3 Time Resolver
# =============================================================================


def test_resolver_relative_dates_vi_fixtures():
    """Verify day_offset ('mai', 'mốt'), weekday + week_offset (Monday week_start), weekend, month_day."""
    # Tuesday 2026-12-08 09:00 local
    now_tue = _local(date(2026, 12, 8), 9, 0)

    # "mai" -> day_offset = 1
    d_mai, inf_mai = resolve_date({"type": "day_offset", "n": 1}, now=now_tue)
    assert (d_mai, inf_mai) == (date(2026, 12, 9), True)

    # "mốt" -> day_offset = 2
    d_mot, inf_mot = resolve_date({"type": "day_offset", "n": 2}, now=now_tue)
    assert (d_mot, inf_mot) == (date(2026, 12, 10), True)

    # "thứ 6 tuần sau" -> week_start=0 (Monday), week_offset=1, weekday='fri' -> 2026-12-18
    d_fri_next, inf_fri = resolve_date(
        {"type": "weekday", "weekday": "fri", "week_offset": 1},
        now=now_tue,
        week_start=0,
    )
    assert (d_fri_next, inf_fri) == (date(2026, 12, 18), True)

    # From Sunday 2026-12-06, Monday-start week means next week's Friday is 2026-12-11
    now_sun = _local(date(2026, 12, 6), 10, 0)
    d_fri_from_sun, _ = resolve_date(
        {"type": "weekday", "weekday": "fri", "week_offset": 1},
        now=now_sun,
        week_start=0,
    )
    assert d_fri_from_sun == date(2026, 12, 11)

    # "cuối tuần" (Sat/Sun of current week)
    d_sat, _ = resolve_date({"type": "weekday", "weekday": "sat", "week_offset": 0}, now=now_tue)
    assert d_sat == date(2026, 12, 12)

    # "8/12" -> 2026-12-08 when today is 2026-12-08; rolls to 2027-12-08 when already past
    d_md_same, _ = resolve_date({"type": "month_day", "month": 12, "day": 8}, now=now_tue)
    assert d_md_same == date(2026, 12, 8)
    d_md_next, _ = resolve_date(
        {"type": "month_day", "month": 12, "day": 8},
        now=_local(date(2026, 12, 10), 9, 0),
    )
    assert d_md_next == date(2027, 12, 8)


def test_resolver_chieu_mai_resolves_date_and_afternoon_window():
    """'chiều mai' resolves day_offset=1 + window='afternoon' (13:00-17:00)."""
    now_tue = _local(date(2026, 12, 8), 9, 0)
    intent = TaskIntent(
        intent="add_task",
        title="Gặp đối tác",
        date=DateSpec(type="day_offset", n=1),
        time=TimeSpec(type="window", label="afternoon"),
        duration_min=90,
    )
    resolved = resolve_intent_datetime(intent, now=now_tue)
    assert resolved.target_date == date(2026, 12, 9)
    assert resolved.is_window is True
    assert resolved.inferred is True
    assert resolved.window_start_utc == _utc(date(2026, 12, 9), 13, 0)
    assert resolved.window_end_utc == _utc(date(2026, 12, 9), 17, 0)
    assert resolved.start_utc == _utc(date(2026, 12, 9), 13, 0)
    assert resolved.end_utc == _utc(date(2026, 12, 9), 14, 30)


def test_resolver_rejects_invalid_calendar_dates_and_weekday_mismatch():
    """Reject 31/11, 29/02 on non-leap year, and mismatched weekday with TimeResolutionError."""
    now_tue = _local(date(2026, 12, 8), 9, 0)

    with pytest.raises(TimeResolutionError) as exc_info:
        resolve_date({"type": "month_day", "month": 11, "day": 31}, now=now_tue)
    assert exc_info.value.code == "needs_clarification"

    with pytest.raises(TimeResolutionError):
        resolve_date({"type": "absolute", "iso": "2026-02-29"}, now=now_tue)

    # 2026-12-08 is Tuesday, specifying weekday='fri' must fail validation
    with pytest.raises(TimeResolutionError):
        resolve_date({"type": "absolute", "iso": "2026-12-08", "weekday": "fri"}, now=now_tue)


def test_resolver_window_from_routine_and_relative_to_anchors(tmp_path: Path):
    """Window reads user routines from store; relative_to resolves routine & item anchors."""
    store, svc = _make_service(tmp_path)
    target_d = date(2026, 12, 8)

    # Custom 'afternoon' routine 14:00-18:00 overrides default config (13:00-17:00)
    svc.create_routine(
        title="Buổi chiều riêng",
        context_tag="afternoon",
        rrule="FREQ=DAILY",
        dtstart_local="2026-12-01T14:00",
        duration_min=240,
    )
    w_start, w_end, inferred, is_win = resolve_time_spec(
        {"type": "window", "label": "afternoon"},
        target_d,
        60,
        conn_or_store=store,
    )
    assert (inferred, is_win) == (True, True)
    assert (w_start, w_end) == (_utc(target_d, 14, 0), _utc(target_d, 18, 0))

    # relative_to routine anchor: work_start - 30 min -> 07:30-08:00
    r_start, r_end, r_inf, r_win = resolve_time_spec(
        {"type": "relative_to", "anchor_item": "work_start", "offset_min": -30},
        target_d,
        30,
        conn_or_store=store,
    )
    assert (r_inf, r_win) == (True, False)
    assert (r_start, r_end) == (_utc(target_d, 7, 30), _utc(target_d, 8, 0))

    # relative_to scheduled item anchor: 15 min after 'Họp tổng kết' (10:00-11:00) -> 11:15-11:45
    svc.create_item(
        kind="EVENT",
        title="Họp tổng kết",
        context_tag="work",
        start_utc=_utc(target_d, 10, 0),
        end_utc=_utc(target_d, 11, 0),
    )
    i_start, i_end, _, _ = resolve_time_spec(
        {"type": "relative_to", "anchor_item": "Họp tổng kết_end", "offset_min": 15},
        target_d,
        30,
        conn_or_store=store,
    )
    assert (i_start, i_end) == (_utc(target_d, 11, 15), _utc(target_d, 11, 45))


def test_resolver_format_echo_back_includes_weekday():
    """format_echo_back includes Vietnamese weekday, dd/mm/yyyy, and time range."""
    fri = date(2026, 12, 11)
    rt = resolve_intent_datetime(
        date_spec={"type": "absolute", "iso": fri.isoformat()},
        time_spec={"type": "clock", "hh": 14, "mm": 0},
        duration_min=90,
    )
    echo = format_echo_back(rt)
    assert echo == "Thứ Sáu 11/12/2026, 14:00-15:30, đúng không?"

    all_day_echo = format_echo_back(
        resolve_intent_datetime(
            date_spec={"type": "absolute", "iso": fri.isoformat()},
            is_all_day=True,
        ),
        title="Nghỉ phép",
    )
    assert all_day_echo == "Nghỉ phép vào Thứ Sáu 11/12/2026 (cả ngày), đúng không?"


# =============================================================================
# §11.4 Reminder Engine Simulation
# =============================================================================


def _get_reminders_for_item(store: SchedulerStore, item_id: int):
    with store.read() as conn:
        rows = conn.execute(
            "SELECT * FROM reminders WHERE item_id = ? ORDER BY occurrence_start_utc ASC, offset_min DESC",
            (item_id,),
        ).fetchall()
        return [SchedulerStore.row_to_reminder(r) for r in rows]


def test_reminder_simulated_clock_snooze_and_cancel_snooze(tmp_path: Path):
    """Simulated clock: fire on time, snooze preserves original anchors, cancel_snooze restores."""
    store, svc = _make_service(tmp_path)
    day = date(2026, 12, 8)
    now0 = _utc(day, 8, 0)

    fired_events: List[Tuple[int, str]] = []
    engine = ReminderEngine(
        store,
        on_fire=lambda rem, item: fired_events.append((rem.id, item.title)),
    )
    svc.reminder_engine = engine

    item = svc.create_item(
        kind="TASK",
        title="Uống thuốc",
        context_tag="personal",
        start_utc=_utc(day, 9, 0),
        end_utc=_utc(day, 9, 15),
        reminder_offsets=[0],
        now_utc=now0,
    )
    rems = _get_reminders_for_item(store, item.id)
    assert len(rems) == 1
    rem = rems[0]
    orig_occ = rem.occurrence_start_utc
    orig_next = rem.next_fire_utc
    assert engine.next_fire_utc() == _utc(day, 9, 0)

    # Snooze 15 min -> fire_at_utc shifts to 09:15, original anchors unchanged
    snoozed = engine.snooze(rem.id, _utc(day, 9, 15))
    assert snoozed.snooze_count == 1
    assert snoozed.occurrence_start_utc == orig_occ
    assert snoozed.next_fire_utc == orig_next
    assert parse_utc(snoozed.fire_at_utc) == _utc(day, 9, 15)
    assert engine.next_fire_utc() == _utc(day, 9, 15)

    # Cancel snooze -> reverts fire_at_utc back to 09:00
    unsnoozed = engine.cancel_snooze(rem.id)
    assert unsnoozed.snoozed_until_utc is None
    assert unsnoozed.next_fire_utc == orig_next
    assert parse_utc(unsnoozed.fire_at_utc) == _utc(day, 9, 0)

    # At 09:00, process_due fires and resets snooze_count to 0
    res = engine.process_due(now_utc=_utc(day, 9, 0))
    assert len(res["fired"]) == 1
    assert res["fired"][0].status == "FIRED"
    assert res["fired"][0].snooze_count == 0
    assert fired_events == [(rem.id, "Uống thuốc")]


def test_reminder_edit_item_while_pending_replaces_obsolete_reminders(tmp_path: Path):
    """Editing an item's time while reminder is PENDING removes old PENDING and adds new."""
    store, svc = _make_service(tmp_path)
    day = date(2026, 12, 8)
    now0 = _utc(day, 8, 0)

    item = svc.create_item(
        kind="EVENT",
        title="Họp sprint",
        context_tag="work",
        start_utc=_utc(day, 10, 0),
        end_utc=_utc(day, 11, 0),
        reminder_offsets=[60, 0],
        now_utc=now0,
    )
    rems_before = _get_reminders_for_item(store, item.id)
    assert [r.next_fire_utc for r in rems_before] == [
        format_utc(_utc(day, 9, 0)),
        format_utc(_utc(day, 10, 0)),
    ]

    # Move meeting to 15:00-16:00 while reminders are still PENDING
    svc.move_item(item.id, _utc(day, 15, 0), _utc(day, 16, 0), now_utc=_utc(day, 8, 30))
    rems_after = _get_reminders_for_item(store, item.id)
    assert len(rems_after) == 2
    assert all(r.status == "PENDING" for r in rems_after)
    assert [r.next_fire_utc for r in rems_after] == [
        format_utc(_utc(day, 14, 0)),
        format_utc(_utc(day, 15, 0)),
    ]


def test_reminder_misfire_grace_boundary_30_vs_31_min(tmp_path: Path):
    """misfire_grace_min=30: +30m fires normally (FIRED); +31m is MISSED."""
    store, svc = _make_service(tmp_path, misfire_grace_min=30)
    day = date(2026, 12, 8)
    now0 = _utc(day, 7, 0)

    item_a = svc.create_item(
        kind="TASK",
        title="Nhắc đúng biên 30p",
        context_tag="personal",
        start_utc=_utc(day, 9, 0),
        end_utc=_utc(day, 9, 15),
        reminder_offsets=[0],
        now_utc=now0,
    )
    item_b = svc.create_item(
        kind="TASK",
        title="Nhắc trễ 31p",
        context_tag="personal",
        start_utc=_utc(day, 8, 59),
        end_utc=_utc(day, 9, 15),
        reminder_offsets=[0],
        now_utc=now0,
    )

    engine = ReminderEngine(store, config=SchedulerConfig(misfire_grace_min=30))
    # Wake clock at 09:30 -> item_a lag=30m (FIRED), item_b lag=31m (MISSED)
    res = engine.process_due(now_utc=_utc(day, 9, 30))
    assert [r.item_id for r in res["fired"]] == [item_a.id]
    assert [r.item_id for r in res["missed"]] == [item_b.id]
    assert res["missed_summary"] == "Bạn đã lỡ 1 nhắc nhở: Nhắc trễ 31p"


def test_reminder_sleeping_past_multiple_occurrences_coalesces_missed(tmp_path: Path):
    """Sleeping past multiple recurring occurrences marks them MISSED and coalesces per item."""
    store, svc = _make_service(tmp_path, misfire_grace_min=30, reminder_horizon_days=7)
    day0 = date(2026, 12, 8)
    now0 = _utc(day0, 7, 0)

    # Recurring daily item (3 days will be past when waking on day0 + 3 at 12:00)
    rec_item = svc.create_item(
        kind="TASK",
        title="Uống vitamin",
        context_tag="personal",
        duration_min=15,
        rrule="FREQ=DAILY",
        dtstart_local="2026-12-08T08:00",
        reminder_offsets=[0],
        now_utc=now0,
    )
    # Single missed item
    one_off = svc.create_item(
        kind="TASK",
        title="Nộp báo cáo",
        context_tag="work",
        start_utc=_utc(day0, 10, 0),
        end_utc=_utc(day0, 10, 30),
        reminder_offsets=[0],
        now_utc=now0,
    )

    summaries: List[Tuple[str, int]] = []
    engine = ReminderEngine(
        store,
        on_missed_summary=lambda text, rems: summaries.append((text, len(rems))),
        config=SchedulerConfig(misfire_grace_min=30),
    )

    # Wake up on Dec 10 at 12:00 -> Dec 8, 9, 10 (08:00) for rec_item + Dec 8 (10:00) for one_off
    wake_dt = _utc(date(2026, 12, 10), 12, 0)
    res = engine.process_due(now_utc=wake_dt)

    # All 4 past DB rows are marked MISSED, but coalesced returns 2 (1 per item, latest for recurring)
    assert len(res["missed"]) == 2
    assert res["missed_summary"].startswith("Bạn đã lỡ 2 nhắc nhở:")
    assert "Nộp báo cáo" in res["missed_summary"]
    assert "Uống vitamin" in res["missed_summary"]
    assert summaries == [(res["missed_summary"], 2)]

    # Verify the coalesced recurring reminder is the latest missed occurrence (Dec 10 08:00)
    rec_missed = [r for r in res["missed"] if r.item_id == rec_item.id]
    assert len(rec_missed) == 1
    assert rec_missed[0].occurrence_start_utc == format_utc(_utc(date(2026, 12, 10), 8, 0))

    with store.read() as conn:
        missed_db_count = conn.execute(
            "SELECT COUNT(*) FROM reminders WHERE item_id = ? AND status = 'MISSED'",
            (rec_item.id,),
        ).fetchone()[0]
    assert missed_db_count == 3


def test_reminder_max_snooze_limit_and_reset_on_dismiss(tmp_path: Path):
    """4th consecutive snooze raises SnoozeLimitError; dismiss & FIRED reset snooze_count to 0."""
    store, svc = _make_service(tmp_path, max_snooze=3)
    day = date(2026, 12, 8)
    now0 = _utc(day, 8, 0)

    item = svc.create_item(
        kind="TASK",
        title="Gọi điện",
        context_tag="personal",
        start_utc=_utc(day, 9, 0),
        end_utc=_utc(day, 9, 15),
        reminder_offsets=[0],
        now_utc=now0,
    )
    rem = _get_reminders_for_item(store, item.id)[0]
    engine = ReminderEngine(store, config=SchedulerConfig(max_snooze=3))

    for i in range(1, 4):
        updated = engine.snooze(rem.id, _utc(day, 9, 5 * i))
        assert updated.snooze_count == i

    with pytest.raises(SnoozeLimitError):
        engine.snooze(rem.id, _utc(day, 9, 25))

    dismissed = engine.dismiss(rem.id)
    assert dismissed.status == "DISMISSED"
    assert dismissed.snooze_count == 0
    assert dismissed.snoozed_until_utc is None


# =============================================================================
# §9 Audit, Undo, and Optimistic Locking Concurrency
# =============================================================================


def test_concurrency_optimistic_locking_rejects_stale_version(tmp_path: Path):
    """Using stale expected_version raises ConcurrencyError and leaves DB untouched."""
    _, svc = _make_service(tmp_path)
    day = date(2026, 12, 8)
    item = svc.create_item(
        kind="TASK",
        title="Viết spec",
        context_tag="work",
        start_utc=_utc(day, 9, 0),
        end_utc=_utc(day, 10, 0),
    )
    assert item.version == 1

    moved = svc.move_item(item.id, _utc(day, 14, 0), _utc(day, 15, 0), expected_version=1)
    assert moved.version == 2

    # Concurrent writer holding stale version=1 fails
    with pytest.raises(ConcurrencyError):
        svc.move_item(item.id, _utc(day, 16, 0), _utc(day, 17, 0), expected_version=1)

    with pytest.raises(ConcurrencyError):
        svc.update_item(item.id, expected_version=1, title="Should fail")

    with pytest.raises(ConcurrencyError):
        svc.cancel_item(item.id, expected_version=1)


def test_audit_undo_restores_state_and_refuses_after_subsequent_edit(tmp_path: Path):
    """undo(audit_id) restores before_json + reminders; refuses undo if item modified afterwards."""
    store, svc = _make_service(tmp_path)
    future_day = (datetime.now(VN_TZ) + timedelta(days=3)).date()
    now0 = datetime.now(timezone.utc)

    item = svc.create_item(
        kind="EVENT",
        title="Khám sức khỏe",
        context_tag="personal",
        start_utc=_utc(future_day, 9, 0),
        end_utc=_utc(future_day, 10, 0),
        reminder_offsets=[60, 0],
        now_utc=now0,
    )
    moved = svc.move_item(
        item.id,
        _utc(future_day, 14, 0),
        _utc(future_day, 15, 0),
        actor="llm",
        reason="Tránh họp sáng",
        now_utc=now0,
    )
    assert moved.version == 2

    logs = list_audit(store, item_id=item.id)
    assert logs[0].action == "move"
    assert logs[0].reason == "Tránh họp sáng"
    move_audit_id = logs[0].id
    assert move_audit_id is not None

    # Undo the move -> restores 09:00-10:00 and re-syncs reminders to 08:00 & 09:00
    undo_res = svc.undo(move_audit_id)
    assert undo_res["ok"] is True
    assert undo_res["status"] == "undone"

    restored = svc.list_items(status="SCHEDULED")[0]
    assert restored.start_utc == format_utc(_utc(future_day, 9, 0))
    assert restored.version == 3
    rems = _get_reminders_for_item(store, item.id)
    assert [r.next_fire_utc for r in rems] == [
        format_utc(_utc(future_day, 8, 0)),
        format_utc(_utc(future_day, 9, 0)),
    ]

    # Undoing the same entry again is refused
    second_undo = svc.undo(move_audit_id)
    assert second_undo["ok"] is False
    assert second_undo["error"] == "already_undone"

    # Now perform another move (version 3 -> 4), then modify again (4 -> 5),
    # and verify undo of the earlier move (audit after_version=4) is refused!
    svc.move_item(item.id, _utc(future_day, 11, 0), _utc(future_day, 12, 0), now_utc=now0)
    earlier_move_id = list_audit(store, item_id=item.id, limit=1)[0].id
    svc.update_item(item.id, title="Khám sức khỏe tổng quát", now_utc=now0)

    refused = svc.undo(earlier_move_id)
    assert refused["ok"] is False
    assert refused["error"] == "version_mismatch"
    assert refused["expected_version"] == 4
    assert refused["actual_version"] == 5

    # Item remains untouched at 11:00 with updated title
    current = svc.list_items(status="SCHEDULED")[0]
    assert current.title == "Khám sức khỏe tổng quát"
    assert current.start_utc == format_utc(_utc(future_day, 11, 0))


def test_reminder_dnd_backoff_prevents_hot_loop_and_catches_up(tmp_path: Path):
    """DND during 10 minutes calls on_fire <= 11 times (60s backoff), 0 TTS, then catches up once."""
    store, svc = _make_service(tmp_path, misfire_grace_min=30)
    day = date(2026, 12, 8)
    item = svc.create_item(
        kind="TASK",
        title="Họp nhanh",
        context_tag="work",
        start_utc=_utc(day, 9, 0),
        end_utc=_utc(day, 9, 15),
        reminder_offsets=[0],
        now_utc=_utc(day, 8, 0),
    )

    dnd = True
    tts_calls = []
    fire_calls = []

    def on_fire(rem, itm):
        fire_calls.append(rem.id)
        if dnd:
            return False
        tts_calls.append(itm.title)
        return True

    engine = ReminderEngine(store, on_fire=on_fire, config=SchedulerConfig(misfire_grace_min=30))
    now = _utc(day, 9, 0)
    end = _utc(day, 9, 10)
    while now <= end:
        engine.process_due(now_utc=now)
        nxt = engine.next_fire_utc()
        assert nxt is not None and nxt > now
        now = nxt

    assert len(fire_calls) <= 11
    assert tts_calls == []
    rem = _get_reminders_for_item(store, item.id)[0]
    assert rem.status == "PENDING"
    assert rem.next_attempt_utc is not None

    dnd = False
    res = engine.process_due(now_utc=now)
    assert len(res["fired"]) == 1
    assert res["fired"][0].status == "FIRED"
    assert res["fired"][0].next_attempt_utc is None
    assert tts_calls == ["Họp nhanh"]


def test_reminder_dnd_exceeding_grace_marks_missed_dnd_silent(tmp_path: Path):
    """DND past misfire_grace_min marks MISSED(missed_reason='dnd') and notifies silently without TTS summary."""
    store, svc = _make_service(tmp_path, misfire_grace_min=30)
    day = date(2026, 12, 8)
    item = svc.create_item(
        kind="TASK",
        title="Uống thuốc",
        context_tag="personal",
        start_utc=_utc(day, 9, 0),
        end_utc=_utc(day, 9, 15),
        reminder_offsets=[0],
        now_utc=_utc(day, 8, 0),
    )

    dnd_missed = []
    missed_summaries = []
    engine = ReminderEngine(
        store,
        on_fire=lambda _r, _i: False,
        on_missed_summary=lambda txt, rems: missed_summaries.append(txt),
        on_dnd_missed=lambda rem, itm: dnd_missed.append((rem.id, itm.title, rem.missed_reason)),
        config=SchedulerConfig(misfire_grace_min=30),
    )

    engine.process_due(now_utc=_utc(day, 9, 0))
    res = engine.process_due(now_utc=_utc(day, 9, 31))
    assert res["fired"] == []
    assert res["missed"] == []
    assert missed_summaries == []
    assert len(dnd_missed) == 1
    assert dnd_missed[0][1:] == ("Uống thuốc", "dnd")
    rem = _get_reminders_for_item(store, item.id)[0]
    assert rem.status == "MISSED"
    assert rem.missed_reason == "dnd"


def test_reminder_async_dispatcher_drop_and_present_cas(tmp_path: Path):
    """_fire_core_reminder only commits FIRED after present() speaks; on_drop backs off PENDING."""
    import app as alice_app
    from features.salm.intervention import InterventionGate
    from runtime.attention import AttentionDispatcher
    from utils.events import AssistantBus

    store, svc = _make_service(tmp_path, misfire_grace_min=30)
    now0 = datetime.now(timezone.utc).replace(microsecond=0)
    item = svc.create_item(
        kind="TASK",
        title="Kiểm tra mail",
        context_tag="work",
        start_utc=now0,
        end_utc=now0 + timedelta(minutes=15),
        reminder_offsets=[0],
        now_utc=now0 - timedelta(hours=1),
    )

    gate = InterventionGate()
    dispatcher = AttentionDispatcher(gate)
    bus = AssistantBus()
    spoken = []

    class FakeSynth:
        def speak_sync(self, text):
            spoken.append(text)
        def stop(self):
            pass

    engine = ReminderEngine(
        store,
        on_fire=lambda r, i: alice_app._fire_core_reminder(
            dispatcher, FakeSynth(), bus, svc, r, i, reminder_engine=engine
        ),
        config=SchedulerConfig(misfire_grace_min=30),
    )
    res = engine.process_due(now_utc=now0)
    assert res["fired"] == []
    rem = _get_reminders_for_item(store, item.id)[0]
    assert rem.status == "PENDING"

    # Drop queued item via gate closing before dispatcher runs
    gate.set_work_mode(True)
    dispatcher.start()
    try:
        import time
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            rem = _get_reminders_for_item(store, item.id)[0]
            if rem.next_attempt_utc is not None:
                break
            time.sleep(0.02)
        assert spoken == []
        assert rem.status == "PENDING"
        assert rem.next_attempt_utc is not None

        # Now open gate, fire at next_attempt_utc and let present() run
        gate.set_work_mode(False)
        engine.process_due(now_utc=parse_utc(rem.next_attempt_utc))
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            rem = _get_reminders_for_item(store, item.id)[0]
            if rem.status == "FIRED":
                break
            time.sleep(0.02)
        assert rem.status == "FIRED"
        assert len(spoken) == 1
    finally:
        dispatcher.stop()
