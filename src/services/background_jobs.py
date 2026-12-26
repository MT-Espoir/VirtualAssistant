"""Opt-in R4 background jobs: idle memory consolidation and deterministic goal proposals."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import time
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from agent.persona import PERSONA_TUNE_SYSTEM, parse_trait_nudges
from memory.consolidation import consolidate_idle_memory
from memory.projection import llm_destination_for_provider
from scheduler.models import DEFAULT_TZ, format_utc, parse_utc
from scheduler.suggest import suggest_slots
from services.proposals import BackgroundProposal
from utils.consent import has_r4_consent
from utils.logger import get_logger
from utils.text_norm import strip_accents

logger = get_logger(__name__)

_BUSY_SITUATION_FLAGS = (
    "work_mode",
    "meeting_open",
    "user_care_dnd",
    "listening",
    "speaking",
    "session_locked",
    "foreground_fullscreen",
)


@dataclass
class BackgroundJobDeps:
    database: Any = None
    llm: Any = None
    provider: str = "ollama"
    persona: Any = None
    mood: Any = None
    scheduler_service: Any = None
    proposal_box: Any = None
    bus: Any = None
    situation: Any = None
    schedule_hud: Any = None
    watch_service: Any = None
    consent_settings: Any = None
    now_fn: Callable[[], float] = time.monotonic
    utc_now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc)


@dataclass
class BackgroundJobState:
    last_run_at: float = 0.0
    proposed_goal_keys: set = field(default_factory=set)


def run_idle_memory_job(deps: BackgroundJobDeps) -> dict:
    """Run opt-in idle memory consolidation & persona tuning (fail-closed consent)."""
    auto_extract = has_r4_consent("background_memory_consolidation", deps.consent_settings)
    auto_tune = has_r4_consent("background_persona_tuning", deps.consent_settings)
    if not (auto_extract or auto_tune) or deps.database is None or deps.llm is None:
        return {"status": "skipped", "reason": "consent_disabled", "processed": 0, "written": 0}
    dest = llm_destination_for_provider(deps.provider)
    if dest == "cloud" and not has_r4_consent("cloud_memory_projection", deps.consent_settings):
        return {
            "status": "skipped",
            "reason": "cloud_projection_not_consented",
            "processed": 0,
            "written": 0,
        }
    return consolidate_idle_memory(
        deps.database,
        deps.llm,
        auto_extract=auto_extract,
        auto_tune=auto_tune,
        destination=dest,
        persona=deps.persona,
        mood=deps.mood,
        parse_nudges_fn=parse_trait_nudges,
        persona_tune_system=PERSONA_TUNE_SYSTEM,
    )


def _norm_title(title: str) -> str:
    return strip_accents(str(title or "").lower()).strip()


def _is_user_busy_or_dnd(situation: Any) -> bool:
    if situation is None:
        return False
    snap = situation.snapshot()
    return any(bool(getattr(snap, flag, False)) for flag in _BUSY_SITUATION_FLAGS)


def _scheduled_task_titles_48h(scheduler_service: Any, now_utc: datetime) -> set[str]:
    horizon_end = now_utc + timedelta(hours=48)
    titles: set[str] = set()
    for task in scheduler_service.list_items(status="SCHEDULED", kind="TASK"):
        if not task.start_utc:
            continue
        try:
            start_dt = parse_utc(task.start_utc, default_tz=task.tz or DEFAULT_TZ)
        except Exception:
            continue
        if now_utc <= start_dt <= horizon_end:
            titles.add(_norm_title(task.title))
    return titles


def run_goal_proposal_job(deps: BackgroundJobDeps, state: BackgroundJobState) -> dict:
    """Deterministically propose one free slot for an active GOAL via UI preview card."""
    if not has_r4_consent("proactive_proposals", deps.consent_settings):
        return {"status": "skipped", "reason": "consent_disabled"}
    if deps.scheduler_service is None or deps.proposal_box is None or deps.bus is None:
        return {"status": "skipped", "reason": "deps_unavailable"}
    if _is_user_busy_or_dnd(deps.situation):
        return {"status": "deferred", "reason": "user_busy_or_dnd"}
    if deps.proposal_box.pending_ids():
        return {"status": "deferred", "reason": "proposal_already_pending"}

    goals = [
        g for g in deps.scheduler_service.list_items(kind="GOAL")
        if g.status in ("UNSCHEDULED", "SCHEDULED") and g.id is not None
    ]
    if not goals:
        return {"status": "empty"}

    now_utc = deps.utc_now_fn()
    day_key = now_utc.date().isoformat()
    scheduled_titles = _scheduled_task_titles_48h(deps.scheduler_service, now_utc)
    target = next(
        (g for g in goals
         if (g.id, day_key) not in state.proposed_goal_keys
         and _norm_title(g.title) not in scheduled_titles),
        None,
    )
    if target is None:
        return {"status": "empty"}

    tz_name = target.tz or DEFAULT_TZ
    duration = max(15, int(target.duration_min or 30))
    suggest_res = suggest_slots(
        deps.scheduler_service.store,
        duration_min=duration,
        context_tag=target.context_tag or "personal",
        preferred_date=now_utc,
        earliest_utc=now_utc,
        deadline_utc=target.deadline_utc,
        count=1,
        tz_name=tz_name,
    )
    if suggest_res.no_slot or not suggest_res.slots:
        return {"status": "no_slot", "goal_id": target.id}

    slot = suggest_res.slots[0]
    local_label = slot.start_utc.astimezone(ZoneInfo(tz_name)).strftime("%H:%M %d/%m")
    created_at = deps.now_fn()
    proposal = BackgroundProposal(
        proposal_id=f"goal-{target.id}-{day_key}",
        kind="goal_schedule",
        title=f"Đề xuất lịch mục tiêu: {target.title}",
        summary=f"Xếp '{target.title}' ({duration} phút) vào lúc {local_label}.",
        payload={
            "goal_id": target.id,
            "title": target.title,
            "context_tag": target.context_tag or "personal",
            "duration_min": duration,
            "start_utc": format_utc(slot.start_utc),
            "end_utc": format_utc(slot.end_utc),
        },
        created_at=created_at,
        expires_at=created_at + 300.0,
        source_trust="local_verified",
    )

    def _on_approve(prop: BackgroundProposal) -> None:
        p = prop.payload
        deps.scheduler_service.create_item(
            kind="TASK",
            title=p["title"],
            context_tag=p["context_tag"],
            status="SCHEDULED",
            flexibility="MOVABLE",
            duration_min=int(p["duration_min"]),
            start_utc=p["start_utc"],
            end_utc=p["end_utc"],
            actor="user",
            reason=f"approved_proposal:{prop.proposal_id}",
        )
        if deps.schedule_hud is not None:
            deps.schedule_hud.refresh_if_open()

    def _on_reject(_prop: BackgroundProposal) -> None:
        state.proposed_goal_keys.add((target.id, day_key))

    preview = deps.proposal_box.submit(
        proposal, consent_enabled=True, on_approve=_on_approve, on_reject=_on_reject,
    )
    if preview is None:
        return {"status": "rejected_by_box"}
    state.proposed_goal_keys.add((target.id, day_key))
    deps.bus.emit_proposal(preview)
    if deps.watch_service is not None and getattr(deps.watch_service, "store", None) is not None:
        from services.watch_service import emit_hub_snapshot
        deps.watch_service.store.upsert_hub_item(
            item_id=f"proposal:{proposal.proposal_id}", kind="proposal", source_trust="local_verified",
            title=proposal.title, display_blocks=[["body", proposal.summary]],
            ref_id=proposal.proposal_id, ack_state="UNREAD",
            created_at_utc=now_utc.isoformat(timespec="seconds"),
            expires_at_utc=(now_utc + timedelta(seconds=300)).isoformat(timespec="seconds"),
        )
        emit_hub_snapshot(deps.watch_service)
    return {"status": "proposed", "proposal_id": proposal.proposal_id, "goal_id": target.id}


def run_opt_in_background_tick(
    deps: BackgroundJobDeps, state: BackgroundJobState, *, min_interval_s: float = 300.0
) -> dict:
    """Throttled single coordinator tick running opt-in memory and goal proposal jobs."""
    now = deps.now_fn()
    if state.last_run_at > 0 and (now - state.last_run_at) < min_interval_s:
        return {"status": "throttled"}
    state.last_run_at = now

    mem_res = {"status": "error"}
    try:
        mem_res = run_idle_memory_job(deps)
    except Exception as exc:
        logger.warning("Tác vụ củng cố trí nhớ nền lỗi: %s", exc)

    prop_res = {"status": "error"}
    try:
        prop_res = run_goal_proposal_job(deps, state)
    except Exception as exc:
        logger.warning("Tác vụ đề xuất mục tiêu nền lỗi: %s", exc)

    return {"status": "ok", "memory": mem_res, "goal_proposal": prop_res}
