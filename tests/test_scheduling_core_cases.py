"""Core scheduling verification: exact §11.1 cases C1-C18 and §11.2 invariants."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Iterable, List, Tuple
from zoneinfo import ZoneInfo

import pytest

from scheduler.conflicts import check_conflicts
from scheduler.expander import expand_items, expand_routines
from scheduler.intervals import clip_intervals, intersect_intervals, subtract_intervals, union_intervals
from scheduler.llm_contract import TargetQuery, TaskIntent
from scheduler.models import DEFAULT_TZ, SchedulerConfig, TimeInterval
from scheduler.reminders import sync_all_reminders, sync_reminders_for_item
from scheduler.service import PolicyValidationError, SchedulerService
from scheduler.store import SchedulerStore
from scheduler.suggest import suggest_slots

VN_TZ = ZoneInfo(DEFAULT_TZ)
BASE_DAY = date(2026, 12, 8)  # Tuesday, 08/12/2026


def _local(d: date, hh: int, mm: int = 0) -> datetime:
    return datetime(d.year, d.month, d.day, hh, mm, 0, tzinfo=VN_TZ)


def _utc(d: date, hh: int, mm: int = 0) -> datetime:
    return _local(d, hh, mm).astimezone(timezone.utc)


def _make_service(tmp_path: Path, *, seed_defaults: bool = True) -> SchedulerService:
    store = SchedulerStore(tmp_path / "scheduler.db", seed_defaults=seed_defaults)
    return SchedulerService(store, config=SchedulerConfig())


# =============================================================================
# §11.1 Exact Table Cases C1 through C18
# =============================================================================


def test_c1_strict_event_with_travel_blocks_leisure_task(tmp_path: Path):
    """C1: Item 07:00-11:00 STRICT, travel_before=30m -> 06:30-11:00 occupied -> CONFLICT."""
    svc = _make_service(tmp_path)
    svc.create_item(
        kind="EVENT",
        title="Lễ tốt nghiệp",
        context_tag="personal",
        hardness="STRICT",
        flexibility="FIXED",
        start_utc=_utc(BASE_DAY, 7, 0),
        end_utc=_utc(BASE_DAY, 11, 0),
        travel_before_min=30,
        travel_after_min=0,
    )

    report = check_conflicts(svc.store, _utc(BASE_DAY, 9, 0), _utc(BASE_DAY, 10, 0), "leisure")
    assert report.status == "CONFLICT"
    assert len(report.conflicts) == 1
    c = report.conflicts[0]
    assert c.blocker_title == "Lễ tốt nghiệp"
    assert c.start_utc == _utc(BASE_DAY, 6, 30)
    assert c.end_utc == _utc(BASE_DAY, 11, 0)

    decision = svc.handle_intent(
        TaskIntent(
            intent="add_task",
            title="Chơi game",
            date={"type": "absolute", "iso": BASE_DAY.isoformat()},
            time={"type": "clock", "hh": 9, "mm": 0},
            duration_min=60,
            context_tag="leisure",
        ),
        commit=False,
        now=_utc(BASE_DAY, 6, 0),
    )
    assert decision.status == "CONFLICT"
    assert any(cf.range == "06:30-11:00" and cf.with_title == "Lễ tốt nghiệp" for cf in decision.conflicts)


def test_c2_weekday_work_task_inside_work_routine_is_ok(tmp_path: Path):
    """C2: Weekday (Tue 08/12/2026), task 'work' at 09:00 during Routine work 08-17 -> OK."""
    svc = _make_service(tmp_path)
    report = check_conflicts(svc.store, _utc(BASE_DAY, 9, 0), _utc(BASE_DAY, 10, 0), "work")
    assert report.status == "OK"
    assert report.conflicts == []


def test_c3_weekday_leisure_task_inside_work_routine_is_warn_tier2(tmp_path: Path):
    """C3: Weekday, task 'leisure' at 14:00 -> WARN (Tier 2)."""
    svc = _make_service(tmp_path)
    report = check_conflicts(svc.store, _utc(BASE_DAY, 14, 0), _utc(BASE_DAY, 15, 30), "leisure")
    assert report.status == "WARN"
    assert any(c.blocker_type == "ROUTINE" and c.blocker_context == "work" for c in report.conflicts)

    suggest = suggest_slots(
        svc.store,
        duration_min=90,
        context_tag="leisure",
        preferred_date=BASE_DAY,
        preferred_start_utc=_utc(BASE_DAY, 14, 0),
        earliest_utc=_utc(BASE_DAY, 13, 0),
        deadline_utc=_utc(BASE_DAY, 16, 30),
    )
    assert suggest.slots
    assert all(slot.tier == 2 and slot.warning_reason for slot in suggest.slots)


def test_c4_day_override_disable_work_makes_leisure_ok(tmp_path: Path):
    """C4: Same as C3 but DayOverride disable='work' on BASE_DAY -> OK."""
    svc = _make_service(tmp_path)
    svc.set_day_override(
        date_from=BASE_DAY.isoformat(),
        context_tag="work",
        mode="disable",
        note="Nghỉ phép",
    )
    report = check_conflicts(svc.store, _utc(BASE_DAY, 14, 0), _utc(BASE_DAY, 15, 30), "leisure")
    assert report.status == "OK"
    assert report.conflicts == []


def test_c5_overlapping_work_tasks_with_one_strict_conflicts(tmp_path: Path):
    """C5: Two overlapping 'work' tasks where one is STRICT -> CONFLICT."""
    svc = _make_service(tmp_path)
    svc.create_item(
        kind="TASK",
        title="Code review cố định",
        context_tag="work",
        hardness="STRICT",
        flexibility="FIXED",
        start_utc=_utc(BASE_DAY, 9, 0),
        end_utc=_utc(BASE_DAY, 10, 30),
    )
    report = check_conflicts(svc.store, _utc(BASE_DAY, 10, 0), _utc(BASE_DAY, 11, 0), "work")
    assert report.status == "CONFLICT"
    assert report.conflicts[0].blocker_title == "Code review cố định"


def test_c6_adjacent_items_do_not_conflict(tmp_path: Path):
    """C6: Half-open [09:00, 10:00) and [10:00, 11:00) are adjacent and do NOT conflict."""
    svc = _make_service(tmp_path)
    svc.create_item(
        kind="EVENT",
        title="Họp sáng",
        context_tag="work",
        hardness="STRICT",
        flexibility="FIXED",
        start_utc=_utc(BASE_DAY, 9, 0),
        end_utc=_utc(BASE_DAY, 10, 0),
    )
    report = check_conflicts(svc.store, _utc(BASE_DAY, 10, 0), _utc(BASE_DAY, 11, 0), "work")
    assert report.status == "OK"
    assert report.conflicts == []


def test_c7_overnight_sleep_routine_conflicts_at_0630(tmp_path: Path):
    """C7: Overnight Routine sleep 23:00-07:00 conflicts with task at 06:30 on day D."""
    svc = _make_service(tmp_path)
    report = check_conflicts(svc.store, _utc(BASE_DAY, 6, 30), _utc(BASE_DAY, 7, 0), "work")
    assert report.status == "CONFLICT"
    assert any(c.blocker_type == "ROUTINE" and c.blocker_context == "sleep" for c in report.conflicts)


def test_c8_next_day_item_travel_before_spills_into_day_d(tmp_path: Path):
    """C8: Item at 00:15 on D+1 with travel_before=30m occupies [23:45, 24:00) on day D."""
    svc = _make_service(tmp_path)
    day_next = BASE_DAY + timedelta(days=1)
    svc.create_item(
        kind="EVENT",
        title="Đón chuyến bay đêm",
        context_tag="personal",
        hardness="STRICT",
        flexibility="FIXED",
        start_utc=_utc(day_next, 0, 15),
        end_utc=_utc(day_next, 1, 0),
        travel_before_min=30,
    )

    occs = expand_items(svc.store, _utc(BASE_DAY, 0, 0), _utc(day_next, 0, 0))
    assert len(occs) == 1
    assert occs[0].start_utc == _utc(BASE_DAY, 23, 45)
    assert occs[0].end_utc == _utc(day_next, 0, 0)


def test_c9_weekly_rrule_exdate_excludes_occurrence(tmp_path: Path):
    """C9: Weekly recurring event with EXDATE does not occupy the excluded day."""
    svc = _make_service(tmp_path)
    excluded_day = BASE_DAY + timedelta(days=7)  # 2026-12-15
    svc.create_item(
        kind="EVENT",
        title="Standup tuần",
        context_tag="work",
        hardness="STRICT",
        flexibility="FIXED",
        duration_min=60,
        rrule="FREQ=WEEKLY;BYDAY=TU",
        dtstart_local="2026-12-08T09:00",
        exdates=[f"{excluded_day.isoformat()}T09:00"],
    )

    # Original day occupied
    assert check_conflicts(svc.store, _utc(BASE_DAY, 9, 0), _utc(BASE_DAY, 10, 0), "work").status == "CONFLICT"
    # Excluded day free
    assert check_conflicts(svc.store, _utc(excluded_day, 9, 0), _utc(excluded_day, 10, 0), "work").status == "OK"
    # Following week occupied again
    week2 = BASE_DAY + timedelta(days=14)
    assert check_conflicts(svc.store, _utc(week2, 9, 0), _utc(week2, 10, 0), "work").status == "CONFLICT"


def test_c10_recurrence_id_moves_only_that_occurrence(tmp_path: Path):
    """C10: Moving a single occurrence via RECURRENCE-ID updates only that instance."""
    svc = _make_service(tmp_path)
    item = svc.create_item(
        kind="EVENT",
        title="Sync dự án",
        context_tag="work",
        hardness="STRICT",
        flexibility="FIXED",
        duration_min=60,
        rrule="FREQ=WEEKLY;BYDAY=TU",
        dtstart_local="2026-12-08T09:00",
    )
    assert item.id is not None
    svc.move_occurrence(
        item.id,
        "2026-12-15T09:00",
        _utc(date(2026, 12, 15), 14, 0),
        _utc(date(2026, 12, 15), 15, 0),
    )

    d1 = date(2026, 12, 8)
    d2 = date(2026, 12, 15)
    d3 = date(2026, 12, 22)
    occs_d1 = expand_items(svc.store, _utc(d1, 0, 0), _utc(d1 + timedelta(days=1), 0, 0))
    occs_d2 = expand_items(svc.store, _utc(d2, 0, 0), _utc(d2 + timedelta(days=1), 0, 0))
    occs_d3 = expand_items(svc.store, _utc(d3, 0, 0), _utc(d3 + timedelta(days=1), 0, 0))

    assert [(o.start_utc, o.end_utc) for o in occs_d1] == [(_utc(d1, 9, 0), _utc(d1, 10, 0))]
    assert [(o.start_utc, o.end_utc) for o in occs_d2] == [(_utc(d2, 14, 0), _utc(d2, 15, 0))]
    assert [(o.start_utc, o.end_utc) for o in occs_d3] == [(_utc(d3, 9, 0), _utc(d3, 10, 0))]


def test_c11_full_day_expands_slot_search_to_d_plus_1_to_7(tmp_path: Path):
    """C11: When day D is completely blocked, suggest_slots expands to D+1..D+7."""
    svc = _make_service(tmp_path)
    # Block non-sleep hours (07:00-23:00) on BASE_DAY; sleep covers 00-07 & 23-24
    svc.create_item(
        kind="EVENT",
        title="Hội thảo cả ngày",
        context_tag="work",
        hardness="STRICT",
        flexibility="FIXED",
        start_utc=_utc(BASE_DAY, 7, 0),
        end_utc=_utc(BASE_DAY, 23, 0),
    )

    res = suggest_slots(
        svc.store,
        duration_min=60,
        context_tag="work",
        preferred_date=BASE_DAY,
        count=3,
    )
    assert not res.no_slot
    assert len(res.slots) == 3
    for slot in res.slots:
        local_d = slot.start_utc.astimezone(VN_TZ).date()
        assert BASE_DAY + timedelta(days=1) <= local_d <= BASE_DAY + timedelta(days=7)


def test_c12_five_half_hour_gap_produces_three_nms_diverse_90min_slots(tmp_path: Path):
    """C12: 5.5h free gap with 90m task returns 3 slots with <= 50% pairwise overlap."""
    svc = _make_service(tmp_path, seed_defaults=False)
    # Use a clean store with explicit 5.5h window (08:00-13:30)
    res = suggest_slots(
        svc.store,
        duration_min=90,
        context_tag="work",
        preferred_date=BASE_DAY,
        earliest_utc=_utc(BASE_DAY, 8, 0),
        deadline_utc=_utc(BASE_DAY, 13, 30),
        count=3,
    )
    assert not res.no_slot
    assert len(res.slots) == 3
    dur_s = 90 * 60
    for i in range(len(res.slots)):
        for j in range(i + 1, len(res.slots)):
            a, b = res.slots[i], res.slots[j]
            overlap_s = max(0.0, (min(a.end_utc, b.end_utc) - max(a.start_utc, b.start_utc)).total_seconds())
            assert overlap_s / dur_s <= 0.50 + 1e-9


def _setup_c13_c14_moved_monday_meeting(svc: SchedulerService) -> Tuple[date, date]:
    monday = date(2026, 12, 7)
    friday = date(2026, 12, 11)
    item = svc.create_item(
        kind="EVENT",
        title="Họp đầu tuần",
        context_tag="work",
        hardness="STRICT",
        flexibility="FIXED",
        duration_min=60,
        rrule="FREQ=WEEKLY;BYDAY=MO",
        dtstart_local="2026-12-07T09:00",
    )
    assert item.id is not None
    # Move Monday's occurrence outside Q (4 days later -> Friday)
    svc.move_occurrence(
        item.id,
        "2026-12-07T09:00",
        _utc(friday, 10, 0),
        _utc(friday, 11, 0),
    )
    return monday, friday


def test_c13_moved_occurrence_from_outside_q_occupies_target_day(tmp_path: Path):
    """C13: Weekly Monday meeting moved to Friday occupies Friday even though Monday is outside Q."""
    svc = _make_service(tmp_path)
    _, friday = _setup_c13_c14_moved_monday_meeting(svc)

    occs = expand_items(svc.store, _utc(friday, 0, 0), _utc(friday + timedelta(days=1), 0, 0))
    assert len(occs) == 1
    assert occs[0].recurrence_id == "2026-12-07T09:00"
    assert occs[0].start_utc == _utc(friday, 10, 0)
    assert occs[0].end_utc == _utc(friday, 11, 0)
    assert check_conflicts(svc.store, _utc(friday, 10, 0), _utc(friday, 11, 0), "work").status == "CONFLICT"


def test_c14_moved_occurrence_vacates_original_monday(tmp_path: Path):
    """C14: Original Monday occurrence no longer occupies Monday after being moved to Friday."""
    svc = _make_service(tmp_path)
    monday, _ = _setup_c13_c14_moved_monday_meeting(svc)

    occs = expand_items(svc.store, _utc(monday, 0, 0), _utc(monday + timedelta(days=1), 0, 0))
    assert occs == []
    assert check_conflicts(svc.store, _utc(monday, 9, 0), _utc(monday, 10, 0), "work").status == "OK"


def test_c15_moved_occurrence_within_q_appears_exactly_once(tmp_path: Path):
    """C15: Moving an occurrence to another time inside the same window Q yields exactly 1 occurrence."""
    svc = _make_service(tmp_path)
    item = svc.create_item(
        kind="EVENT",
        title="Daily sync",
        context_tag="work",
        hardness="STRICT",
        flexibility="FIXED",
        duration_min=30,
        rrule="FREQ=DAILY",
        dtstart_local="2026-12-08T09:00",
    )
    assert item.id is not None
    svc.move_occurrence(
        item.id,
        "2026-12-08T09:00",
        _utc(BASE_DAY, 15, 0),
        _utc(BASE_DAY, 15, 30),
    )

    occs = expand_items(svc.store, _utc(BASE_DAY, 0, 0), _utc(BASE_DAY + timedelta(days=1), 0, 0))
    assert len(occs) == 1
    assert occs[0].recurrence_id == "2026-12-08T09:00"
    assert occs[0].start_utc == _utc(BASE_DAY, 15, 0)
    assert check_conflicts(svc.store, _utc(BASE_DAY, 9, 0), _utc(BASE_DAY, 9, 30), "work").status == "OK"


def test_c16_move_missing_item_returns_not_found(tmp_path: Path):
    """C16: 'Dời buổi cà phê' when no item matches returns not_found."""
    svc = _make_service(tmp_path)
    res = svc.target_resolver.resolve(TargetQuery(title_keywords=["cà phê"]))
    assert res.status == "not_found"

    decision = svc.handle_intent(
        TaskIntent(
            intent="move_item",
            target_query={"title_keywords": ["cà phê"]},
            new_date={"type": "day_offset", "n": 1},
            new_time={"type": "window", "label": "afternoon"},
        ),
        commit=False,
        now=_utc(BASE_DAY, 8, 0),
    )
    assert decision.status == "NOT_FOUND"


def test_c17_cancel_ambiguous_items_returns_needs_clarification(tmp_path: Path):
    """C17: 'Hủy lịch họp' when two matching items exist returns needs_clarification with candidates."""
    svc = _make_service(tmp_path)
    svc.create_item(
        kind="EVENT",
        title="Lịch họp team A",
        context_tag="work",
        start_utc=_utc(BASE_DAY, 9, 0),
        end_utc=_utc(BASE_DAY, 10, 0),
    )
    svc.create_item(
        kind="EVENT",
        title="Lịch họp khách hàng B",
        context_tag="work",
        start_utc=_utc(BASE_DAY, 14, 0),
        end_utc=_utc(BASE_DAY, 15, 0),
    )

    res = svc.target_resolver.resolve(TargetQuery(title_keywords=["lịch họp"]), now=_utc(BASE_DAY, 8, 0))
    assert res.status == "needs_clarification"
    assert res.item is None
    assert len(res.candidates) == 2

    decision = svc.handle_intent(
        TaskIntent(intent="cancel_item", target_query={"title_keywords": ["lịch họp"]}),
        commit=True,
        now=_utc(BASE_DAY, 8, 0),
    )
    assert decision.status == "NEEDS_CLARIFICATION"
    assert len(svc.list_items(status="SCHEDULED")) == 2


def test_c18_day_override_rejects_null_tag_and_unconfirmed_sleep_disable(tmp_path: Path):
    """C18: DayOverride rejects NULL/empty context_tag and unconfirmed sleep disable."""
    svc = _make_service(tmp_path)
    with pytest.raises(PolicyValidationError):
        svc.set_day_override(
            date_from=BASE_DAY.isoformat(),
            context_tag=None,
            mode="disable",
        )
    with pytest.raises(PolicyValidationError):
        svc.set_day_override(
            date_from=BASE_DAY.isoformat(),
            context_tag="   ",
            mode="disable",
        )
    with pytest.raises(PolicyValidationError):
        svc.set_day_override(
            date_from=BASE_DAY.isoformat(),
            context_tag="sleep",
            mode="disable",
            confirm_sleep_override=False,
        )

    decision = svc.handle_intent(
        TaskIntent(
            intent="set_day_override",
            date={"type": "absolute", "iso": BASE_DAY.isoformat()},
            context_tag="sleep",
            override_mode="disable",
            confirm_sleep_override=False,
        ),
        commit=False,
        now=_utc(BASE_DAY, 8, 0),
    )
    assert decision.status == "CONFLICT"


# =============================================================================
# §11.2 Property / Invariant Tests
# =============================================================================


@pytest.mark.parametrize("task_context", ["work", "leisure", "personal"])
@pytest.mark.parametrize("duration_min", [30, 60, 120])
def test_property_suggested_slots_never_overlap_conflict(
    tmp_path: Path, task_context: str, duration_min: int
):
    """Suggested slots must NEVER evaluate to CONFLICT under check_conflicts."""
    svc = _make_service(tmp_path)
    svc.create_item(
        kind="EVENT",
        title="Họp sáng",
        context_tag="work",
        hardness="STRICT",
        flexibility="FIXED",
        start_utc=_utc(BASE_DAY, 9, 0),
        end_utc=_utc(BASE_DAY, 11, 0),
        travel_before_min=15,
        travel_after_min=15,
    )
    svc.create_item(
        kind="TASK",
        title="Việc mềm",
        context_tag="work",
        hardness="SOFT",
        flexibility="MOVABLE",
        start_utc=_utc(BASE_DAY, 14, 0),
        end_utc=_utc(BASE_DAY, 15, 0),
    )

    res = suggest_slots(
        svc.store,
        duration_min=duration_min,
        context_tag=task_context,
        preferred_date=BASE_DAY,
        count=5,
    )
    assert res.slots
    for slot in res.slots:
        report = check_conflicts(svc.store, slot.start_utc, slot.end_utc, task_context)
        assert report.status != "CONFLICT", f"Slot {slot} conflicted: {report.conflicts}"
        if slot.tier == 1:
            assert report.status == "OK"
        else:
            assert report.status == "WARN"


def test_property_input_item_order_invariance(tmp_path: Path):
    """Shuffling item insertion order yields identical expansion, conflicts, and slots."""
    specs = [
        dict(kind="EVENT", title="A-Event", context_tag="work", hardness="STRICT", flexibility="FIXED",
             start_utc=_utc(BASE_DAY, 8, 30), end_utc=_utc(BASE_DAY, 9, 30), travel_before_min=15),
        dict(kind="TASK", title="B-Soft", context_tag="personal", hardness="SOFT", flexibility="MOVABLE",
             start_utc=_utc(BASE_DAY, 12, 0), end_utc=_utc(BASE_DAY, 13, 0)),
        dict(kind="EVENT", title="C-Recur", context_tag="work", hardness="STRICT", flexibility="FIXED",
             duration_min=45, rrule="FREQ=DAILY", dtstart_local="2026-12-08T15:00"),
    ]

    svc_fwd = SchedulerService(SchedulerStore(tmp_path / "fwd.db"))
    svc_rev = SchedulerService(SchedulerStore(tmp_path / "rev.db"))
    for s in specs:
        svc_fwd.create_item(**s)
    for s in reversed(specs):
        svc_rev.create_item(**s)

    w_start, w_end = _utc(BASE_DAY, 0, 0), _utc(BASE_DAY + timedelta(days=2), 0, 0)
    occ_fwd = [(o.title, o.start_utc, o.end_utc) for o in expand_items(svc_fwd.store, w_start, w_end)]
    occ_rev = [(o.title, o.start_utc, o.end_utc) for o in expand_items(svc_rev.store, w_start, w_end)]
    assert occ_fwd == occ_rev

    rep_fwd = check_conflicts(svc_fwd.store, _utc(BASE_DAY, 9, 0), _utc(BASE_DAY, 10, 0), "work")
    rep_rev = check_conflicts(svc_rev.store, _utc(BASE_DAY, 9, 0), _utc(BASE_DAY, 10, 0), "work")
    assert rep_fwd.status == rep_rev.status
    assert [(c.blocker_title, c.severity, c.start_utc, c.end_utc) for c in rep_fwd.conflicts] == [
        (c.blocker_title, c.severity, c.start_utc, c.end_utc) for c in rep_rev.conflicts
    ]

    sug_fwd = suggest_slots(svc_fwd.store, duration_min=60, context_tag="work", preferred_date=BASE_DAY, count=3)
    sug_rev = suggest_slots(svc_rev.store, duration_min=60, context_tag="work", preferred_date=BASE_DAY, count=3)
    assert [(s.start_utc, s.end_utc, s.tier, round(s.score, 6)) for s in sug_fwd.slots] == [
        (s.start_utc, s.end_utc, s.tier, round(s.score, 6)) for s in sug_rev.slots
    ]


def test_property_midnight_continuity_items_and_routines(tmp_path: Path):
    """Split-day expand + merge across midnight equals single multi-day expand."""
    svc = _make_service(tmp_path)
    day_next = BASE_DAY + timedelta(days=1)
    day_end = BASE_DAY + timedelta(days=2)

    # Overnight item crossing 2026-12-08 -> 2026-12-09 midnight
    svc.create_item(
        kind="EVENT",
        title="Bảo trì server đêm",
        context_tag="work",
        hardness="STRICT",
        flexibility="FIXED",
        start_utc=_utc(BASE_DAY, 22, 30),
        end_utc=_utc(day_next, 2, 15),
        travel_before_min=15,
        travel_after_min=15,
    )

    d0, d1, d2 = _utc(BASE_DAY, 0, 0), _utc(day_next, 0, 0), _utc(day_end, 0, 0)

    # Items: split day0 + day1, union by item_id vs multi-day [d0, d2)
    split_items = expand_items(svc.store, d0, d1) + expand_items(svc.store, d1, d2)
    single_items = expand_items(svc.store, d0, d2)

    split_item_ivs = union_intervals(TimeInterval(o.start_utc, o.end_utc, o.item_id) for o in split_items)
    single_item_ivs = union_intervals(TimeInterval(o.start_utc, o.end_utc, o.item_id) for o in single_items)
    assert [(iv.start, iv.end) for iv in split_item_ivs] == [(iv.start, iv.end) for iv in single_item_ivs]

    # Routines (including overnight sleep 23:00-07:00): per-context union across split == single
    split_rws = expand_routines(svc.store, d0, d1) + expand_routines(svc.store, d1, d2)
    single_rws = expand_routines(svc.store, d0, d2)
    tags = {rw.context_tag for rw in single_rws}
    assert tags == {rw.context_tag for rw in split_rws}
    for tag in tags:
        a = union_intervals(TimeInterval(r.start_utc, r.end_utc) for r in split_rws if r.context_tag == tag)
        b = union_intervals(TimeInterval(r.start_utc, r.end_utc) for r in single_rws if r.context_tag == tag)
        assert [(iv.start, iv.end) for iv in a] == [(iv.start, iv.end) for iv in b]


def test_property_idempotent_reminder_sync_no_duplicates(tmp_path: Path):
    """Running reminder sync consecutively on the same schedule creates zero duplicates."""
    svc = _make_service(tmp_path)
    now = _utc(BASE_DAY, 7, 0)
    item = svc.create_item(
        kind="EVENT",
        title="Daily standup",
        context_tag="work",
        duration_min=30,
        rrule="FREQ=DAILY",
        dtstart_local="2026-12-08T09:00",
        reminder_offsets=[60, 0],
        now_utc=now,
    )

    with svc.store.read() as conn:
        count_initial = conn.execute(
            "SELECT COUNT(*) FROM reminders WHERE item_id = ?", (item.id,)
        ).fetchone()[0]
    assert count_initial > 0

    with svc.store.write() as conn:
        added_again = sync_reminders_for_item(conn, item, now_utc=now, horizon_days=30)
    assert added_again == 0

    added_all = sync_all_reminders(svc.store, now_utc=now)
    assert added_all == 0

    with svc.store.read() as conn:
        rows = conn.execute(
            "SELECT item_id, occurrence_start_utc, offset_min FROM reminders WHERE item_id = ?",
            (item.id,),
        ).fetchall()
        keys = [(r["item_id"], r["occurrence_start_utc"], r["offset_min"]) for r in rows]
        assert len(keys) == count_initial
        assert len(keys) == len(set(keys))


def test_intervals_algebra_sanity():
    """Verify half-open UTC interval operations (union, intersect, subtract, clip)."""
    t1 = TimeInterval(_utc(BASE_DAY, 9, 0), _utc(BASE_DAY, 10, 0), "a")
    t2 = TimeInterval(_utc(BASE_DAY, 10, 0), _utc(BASE_DAY, 11, 0), "a")
    t3 = TimeInterval(_utc(BASE_DAY, 10, 30), _utc(BASE_DAY, 12, 0), "b")

    u = union_intervals([t1, t2, t3])
    assert [(iv.start, iv.end) for iv in u] == [(_utc(BASE_DAY, 9, 0), _utc(BASE_DAY, 12, 0))]

    sub = subtract_intervals(
        [TimeInterval(_utc(BASE_DAY, 8, 0), _utc(BASE_DAY, 13, 0))],
        [t1, t3],
    )
    assert [(iv.start, iv.end) for iv in sub] == [
        (_utc(BASE_DAY, 8, 0), _utc(BASE_DAY, 9, 0)),
        (_utc(BASE_DAY, 10, 0), _utc(BASE_DAY, 10, 30)),
        (_utc(BASE_DAY, 12, 0), _utc(BASE_DAY, 13, 0)),
    ]

    inter = intersect_intervals(
        [TimeInterval(_utc(BASE_DAY, 9, 0), _utc(BASE_DAY, 11, 0))],
        [TimeInterval(_utc(BASE_DAY, 10, 0), _utc(BASE_DAY, 12, 0))],
    )
    assert [(iv.start, iv.end) for iv in inter] == [(_utc(BASE_DAY, 10, 0), _utc(BASE_DAY, 11, 0))]

    clipped = clip_intervals(
        [TimeInterval(_utc(BASE_DAY, 23, 0), _utc(BASE_DAY + timedelta(days=1), 7, 0), "sleep")],
        _utc(BASE_DAY, 0, 0),
        _utc(BASE_DAY + timedelta(days=1), 0, 0),
    )
    assert [(iv.start, iv.end, iv.source) for iv in clipped] == [
        (_utc(BASE_DAY, 23, 0), _utc(BASE_DAY + timedelta(days=1), 0, 0), "sleep")
    ]
