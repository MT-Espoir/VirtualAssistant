"""Tests for Phase 4: SchedulerStore v5 GOALs, live R4 consent controls, and opt-in background jobs."""

from datetime import datetime, timedelta, timezone
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from app_wiring import build_panel_ui_commands
from features.contract import LoadReport
from llm.gateway import AssistantTurn, GatewayDeps, LLMGateway, Message
from persistence.database import LocalDatabase
from runtime.situation import SituationState
from runtime.ui_commands import UiCommand
from scheduler.expander import expand_items
from scheduler.reminders import sync_reminders_for_item
from scheduler.service import SchedulerService
from scheduler.store import SCHEMA_VERSION, SchedulerStore
from services.background_jobs import (
    BackgroundJobDeps,
    BackgroundJobState,
    run_goal_proposal_job,
    run_idle_memory_job,
    run_opt_in_background_tick,
)
from services.control_panel import R4_CONSENT_SECTION, SystemControls
from services.proactive import ProactiveMonitor
from services.proposals import ProposalBox
from utils.consent import R4_CONSENT_SCOPES, grant_r4_consent, has_r4_consent
from utils.control_settings import ControlSettings
from utils.events import AssistantBus


def _create_v4_scheduler_db(db_path) -> None:
    """Create a realistic v4 SchedulerStore DB (EVENT/TASK/ACTION + reminders + frozen_intent_json)."""
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(
        """
        CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
        CREATE TABLE legacy_imports (source_path TEXT PRIMARY KEY, imported_at TEXT NOT NULL, rows_imported INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE routines (
          id INTEGER PRIMARY KEY, title TEXT NOT NULL, context_tag TEXT NOT NULL,
          rrule TEXT NOT NULL, dtstart_local TEXT NOT NULL, duration_min INTEGER NOT NULL,
          tz TEXT NOT NULL DEFAULT 'Asia/Ho_Chi_Minh', active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE day_overrides (
          id INTEGER PRIMARY KEY, date_from TEXT NOT NULL, date_to TEXT NOT NULL,
          context_tag TEXT NOT NULL, mode TEXT NOT NULL CHECK (mode IN ('disable','replace')),
          replace_with_context TEXT, note TEXT
        );
        CREATE TABLE items (
          id INTEGER PRIMARY KEY,
          kind TEXT NOT NULL CHECK (kind IN ('EVENT','TASK','ACTION')),
          title TEXT NOT NULL, context_tag TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'SCHEDULED' CHECK (status IN ('UNSCHEDULED','SCHEDULED','DONE','CANCELLED')),
          hardness TEXT NOT NULL DEFAULT 'STRICT' CHECK (hardness IN ('STRICT','SOFT')),
          flexibility TEXT NOT NULL DEFAULT 'FIXED' CHECK (flexibility IN ('FIXED','MOVABLE')),
          priority INTEGER NOT NULL DEFAULT 3, duration_min INTEGER NOT NULL,
          start_utc TEXT, end_utc TEXT, is_all_day INTEGER NOT NULL DEFAULT 0,
          date_local TEXT, rrule TEXT, dtstart_local TEXT,
          tz TEXT NOT NULL DEFAULT 'Asia/Ho_Chi_Minh', exdates TEXT,
          travel_before_min INTEGER NOT NULL DEFAULT 0, travel_after_min INTEGER NOT NULL DEFAULT 0,
          reminder_offsets_json TEXT, earliest_utc TEXT, deadline_utc TEXT,
          action_command TEXT, tainted_at_schedule INTEGER NOT NULL DEFAULT 1,
          action_task_id TEXT, frozen_intent_json TEXT,
          version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE item_overrides (
          item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
          recurrence_id TEXT NOT NULL, cancelled INTEGER NOT NULL DEFAULT 0,
          new_start_utc TEXT, new_end_utc TEXT, PRIMARY KEY (item_id, recurrence_id)
        );
        CREATE TABLE policy_rules (
          task_context TEXT NOT NULL, blocker_kind TEXT NOT NULL CHECK (blocker_kind IN ('ITEM_STRICT','ITEM_SOFT','ROUTINE')),
          blocker_context TEXT NOT NULL DEFAULT '*', severity TEXT NOT NULL CHECK (severity IN ('OK','WARN','CONFLICT')),
          PRIMARY KEY (task_context, blocker_kind, blocker_context)
        );
        CREATE TABLE reminders (
          id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
          occurrence_start_utc TEXT NOT NULL, offset_min INTEGER NOT NULL,
          next_fire_utc TEXT NOT NULL, snoozed_until_utc TEXT, snooze_count INTEGER NOT NULL DEFAULT 0,
          status TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING','FIRED','DISMISSED','MISSED')),
          fire_at_utc TEXT GENERATED ALWAYS AS (COALESCE(snoozed_until_utc, next_fire_utc)) VIRTUAL,
          next_attempt_utc TEXT, missed_reason TEXT,
          UNIQUE (item_id, occurrence_start_utc, offset_min)
        );
        CREATE TABLE audit_log (
          id INTEGER PRIMARY KEY, ts_utc TEXT NOT NULL, actor TEXT NOT NULL,
          action TEXT NOT NULL, item_id INTEGER, before_json TEXT, after_json TEXT,
          reason TEXT, undone INTEGER NOT NULL DEFAULT 0
        );
        INSERT INTO items(id, kind, title, context_tag, status, hardness, flexibility, priority, duration_min, start_utc, end_utc, created_at, updated_at)
        VALUES (1, 'TASK', 'Họp nhóm', 'work', 'SCHEDULED', 'STRICT', 'FIXED', 3, 60, '2030-06-01T02:00:00Z', '2030-06-01T03:00:00Z', '2030-05-01T00:00:00Z', '2030-05-01T00:00:00Z');
        INSERT INTO items(id, kind, title, context_tag, status, hardness, flexibility, priority, duration_min, start_utc, end_utc, action_command, tainted_at_schedule, action_task_id, frozen_intent_json, created_at, updated_at)
        VALUES (2, 'ACTION', 'bat den', 'personal', 'SCHEDULED', 'SOFT', 'FIXED', 2, 5, '2030-06-01T04:00:00Z', '2030-06-01T04:05:00Z', 'bat den', 0, 'act-1', '{"tool":"iot"}', '2030-05-01T00:00:00Z', '2030-05-01T00:00:00Z');
        INSERT INTO reminders(item_id, occurrence_start_utc, offset_min, next_fire_utc, status)
        VALUES (1, '2030-06-01T02:00:00Z', 0, '2030-06-01T02:00:00Z', 'PENDING');
        INSERT INTO schema_migrations VALUES (1, '2030-05-01T00:00:00Z'), (4, '2030-05-01T00:00:00Z');
        PRAGMA user_version = 4;
        """
    )
    conn.commit()
    conn.close()


def test_scheduler_v5_goal_fresh_and_v4_migration_behavior(tmp_path):
    assert SCHEMA_VERSION == 5
    fresh_store = SchedulerStore(tmp_path / "fresh.db", seed_defaults=False)
    fresh_svc = SchedulerService(fresh_store)
    goal = fresh_svc.create_item(kind="GOAL", title="Đọc sách kỹ thuật", context_tag="personal", status="UNSCHEDULED", duration_min=45)
    assert goal.kind == "GOAL"
    assert goal.hardness == "SOFT"
    with fresh_store.read() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 5

    v4_path = tmp_path / "legacy_v4.db"
    _create_v4_scheduler_db(v4_path)
    migrated_store = SchedulerStore(v4_path, seed_defaults=False)
    migrated_svc = SchedulerService(migrated_store)
    with migrated_store.read() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 5
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT COUNT(*) FROM reminders WHERE item_id = 1").fetchone()[0] == 1
        action_item = migrated_svc.get_item(2)
        assert action_item is not None and action_item.frozen_intent == {"tool": "iot"}

    goal2 = migrated_svc.create_item(
        kind="GOAL", title="Ôn thuật toán", context_tag="work",
        status="SCHEDULED", start_utc="2030-06-01T09:00:00Z", end_utc="2030-06-01T09:45:00Z", duration_min=45,
    )
    with migrated_store.write() as conn:
        assert sync_reminders_for_item(conn, goal2, now_utc=datetime(2030, 6, 1, 0, 0, tzinfo=timezone.utc)) == 0
        assert conn.execute("SELECT COUNT(*) FROM reminders WHERE item_id = ?", (goal2.id,)).fetchone()[0] == 0
        occs = expand_items(
            conn,
            datetime(2030, 6, 1, 0, 0, tzinfo=timezone.utc),
            datetime(2030, 6, 2, 0, 0, tzinfo=timezone.utc),
            include_statuses=("SCHEDULED",),
        )
        assert all(occ.item_id != goal2.id for occ in occs)


def test_system_controls_exposes_live_fail_closed_r4_consent(tmp_path):
    store = ControlSettings(tmp_path / "controls.json")
    events = []
    controls_svc = SystemControls(
        LoadReport(), store=store,
        apply_live=lambda k, v: events.append((k, v)),
    )
    snap = controls_svc.snapshot()
    r4_rows = [r for r in snap["rows"] if r["section"] == R4_CONSENT_SECTION]
    assert len(r4_rows) == len(R4_CONSENT_SCOPES)
    assert all(r["enabled"] is False and r["pending"] is False and r["mode"] == "Áp dụng ngay" for r in r4_rows)

    snap2 = controls_svc.set("consent.r4.background_memory_consolidation", True)
    assert snap2["restart_required"] is False
    assert has_r4_consent("background_memory_consolidation", store) is True
    assert events == [("consent.r4.background_memory_consolidation", True)]

    controls_svc.set("consent.r4.background_memory_consolidation", False)
    assert has_r4_consent("background_memory_consolidation", store) is False

    with pytest.raises(ValueError):
        controls_svc.set("consent.r4.background_memory_consolidation", "yes")
    with pytest.raises(ValueError):
        controls_svc.set("consent.r4.unknown_scope", True)

    def _boom(_k, _v):
        raise RuntimeError("boom")

    failing_svc = SystemControls(LoadReport(), store=store, apply_live=_boom)
    with pytest.raises(RuntimeError):
        failing_svc.set("consent.r4.proactive_proposals", True)
    assert has_r4_consent("proactive_proposals", store) is False


def test_idle_memory_job_consent_and_cloud_boundary(tmp_path):
    db = LocalDatabase(tmp_path / "mem.db")
    db.enqueue_pending_memory_turns([
        Message(role="user", text="Ngày 1 tháng 6 tôi có lịch chạy bộ buổi sáng"),
        Message(role="assistant", text="Tôi ghi nhận rồi ạ."),
    ])
    settings = ControlSettings(tmp_path / "consent.json")
    calls = []

    class _FakeLLM:
        def generate(self, **kw):
            calls.append(kw.get("lane"))
            return AssistantTurn(text="[SUKIEN 2099-06-01T07:00] Chạy bộ buổi sáng")

    # 1. Default consent off -> skipped, 0 LLM calls
    gw_local = LLMGateway(GatewayDeps(
        client=_FakeLLM(), provider="ollama",
        presence_provider=lambda: ("away", 950.0), abandoned_provider=lambda: 0,
    ))
    deps_local = BackgroundJobDeps(database=db, llm=gw_local, provider="ollama", consent_settings=settings)
    assert run_idle_memory_job(deps_local)["reason"] == "consent_disabled"
    assert calls == []

    # 2. Local consent granted -> runs via lane="background" and persists event
    grant_r4_consent("background_memory_consolidation", settings=settings, actor="user_ui")
    res_local = run_idle_memory_job(deps_local)
    assert res_local["status"] == "ok" and res_local["written"] == 1
    assert calls == ["background"]

    # 3. Cloud provider WITHOUT cloud_memory_projection -> fail-closed
    db.enqueue_pending_memory_turns([
        Message(role="user", text="Ngày 2 tháng 6 tôi có lịch bơi lội buổi chiều"),
        Message(role="assistant", text="Vâng."),
    ])
    calls.clear()
    gw_cloud = LLMGateway(GatewayDeps(client=_FakeLLM(), provider="gemini"))
    deps_cloud = BackgroundJobDeps(database=db, llm=gw_cloud, provider="gemini", consent_settings=settings)
    res_blocked = run_idle_memory_job(deps_cloud)
    assert res_blocked["reason"] == "cloud_projection_not_consented"
    assert calls == []

    # 4. Cloud consent granted -> runs via lane="background"
    grant_r4_consent("cloud_memory_projection", settings=settings, actor="user_ui")
    res_cloud = run_idle_memory_job(deps_cloud)
    assert res_cloud["status"] == "ok" and res_cloud["written"] == 1
    assert calls == ["background"]


def test_goal_proposal_job_dnd_ui_only_approval_and_dedup(tmp_path):
    store = SchedulerStore(tmp_path / "sched.db", seed_defaults=False)
    svc = SchedulerService(store)
    goal = svc.create_item(kind="GOAL", title="Luyện đọc tiếng Anh", context_tag="personal", status="UNSCHEDULED", duration_min=30)
    settings = ControlSettings(tmp_path / "consent.json")
    box = ProposalBox(max_pending=4, default_ttl_s=300.0)
    bus = AssistantBus()
    sit = SituationState()
    state = BackgroundJobState()
    now_utc = datetime(2030, 6, 1, 1, 0, tzinfo=timezone.utc)
    deps = BackgroundJobDeps(
        scheduler_service=svc, proposal_box=box, bus=bus, situation=sit,
        consent_settings=settings, now_fn=time.monotonic, utc_now_fn=lambda: now_utc,
    )

    # Consent disabled -> skipped
    assert run_goal_proposal_job(deps, state)["reason"] == "consent_disabled"

    # Work mode / listening -> deferred
    grant_r4_consent("proactive_proposals", settings=settings, actor="user_ui")
    sit.update(work_mode=True)
    assert run_goal_proposal_job(deps, state)["reason"] == "user_busy_or_dnd"
    sit.update(work_mode=False, listening=True)
    assert run_goal_proposal_job(deps, state)["reason"] == "user_busy_or_dnd"
    sit.update(listening=False)

    # Idle -> proposes preview card; voice approval forbidden; UI approval creates scheduled TASK
    res = run_goal_proposal_job(deps, state)
    assert res["status"] == "proposed" and res["goal_id"] == goal.id
    ev = bus.drain()[0]
    assert ev.proposal["proposal_id"] == res["proposal_id"]
    assert box.decide(res["proposal_id"], "approve", origin="voice") == (False, "voice_approval_forbidden")

    queue = build_panel_ui_commands(
        agent=SimpleNamespace(), agent_lock=threading.Lock(), bus=bus, synth=None,
        say_fn=lambda *_a, **_k: None, run_from_panel_fn=lambda *_a, **_k: None,
        salm=None, activity_insights=None, schedule_hud=None,
        logger=SimpleNamespace(error=lambda *_a, **_k: None), proposal_box=box,
    )
    try:
        queue.submit(UiCommand("decide_proposal", {"proposal_id": res["proposal_id"], "decision": "approve"}, "proposal"))
    finally:
        queue.drain_and_stop(timeout=2.0)

    tasks = svc.list_items(kind="TASK")
    assert len(tasks) == 1 and tasks[0].title == "Luyện đọc tiếng Anh" and tasks[0].status == "SCHEDULED"
    # Second call on the same day does not re-propose same goal
    assert run_goal_proposal_job(deps, state)["status"] == "empty"

    # Already-scheduled TASK title within 48h is skipped even with fresh state
    svc.create_item(
        kind="GOAL", title="Thiền buổi tối", context_tag="personal", status="UNSCHEDULED", duration_min=30,
    )
    svc.create_item(
        kind="TASK", title="Thiền buổi tối", context_tag="personal", status="SCHEDULED", duration_min=30,
        start_utc="2030-06-01T13:00:00Z", end_utc="2030-06-01T13:30:00Z",
    )
    assert run_goal_proposal_job(deps, BackgroundJobState())["status"] == "empty"


def test_coordinator_throttle_exception_isolation_and_proactive_monitor(tmp_path):
    clock = [100.0]
    deps = BackgroundJobDeps(consent_settings=ControlSettings(tmp_path / "c.json"), now_fn=lambda: clock[0])
    state = BackgroundJobState()

    r1 = run_opt_in_background_tick(deps, state, min_interval_s=300.0)
    assert r1["status"] == "ok"
    clock[0] = 200.0
    assert run_opt_in_background_tick(deps, state, min_interval_s=300.0)["status"] == "throttled"
    clock[0] = 450.0
    assert run_opt_in_background_tick(deps, state, min_interval_s=300.0)["status"] == "ok"

    # ProactiveMonitor invokes on_idle_tick cleanly and survives exceptions inside it
    ticks = []
    mon = ProactiveMonitor(
        on_brief=lambda: None,
        on_battery=lambda _p: None,
        on_idle_tick=lambda: (ticks.append(1), (_ for _ in ()).throw(RuntimeError("boom"))),
    )
    mon._tick()
    assert ticks == [1]
