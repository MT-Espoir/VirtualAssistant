"""Bridge helpers connecting ALICE features/Agent/app with src/scheduler/.

Thin compatibility re-export facade. Implementation lives in:
- scheduler.calendar_sources (multi-source aggregation & Google Calendar parsing)
- scheduler.llm_adapter (raw_args -> TaskIntent, output formatting, §10.3 checks)
- scheduler.hud_controller (ScheduleHudController for Schedule HUD)
"""

from __future__ import annotations

from scheduler.calendar_sources import (
    GoogleCalendarResult,
    fetch_google_calendar_safe,
    format_google_schedule_section,
    parse_google_calendar_lines,
)
from scheduler.hud_controller import ScheduleHudController
from scheduler.llm_adapter import (
    MUTATING_INTENTS,
    SchedulerTurnGuard,
    add_core_task,
    build_task_intent,
    cancel_core_reminder,
    complete_core_task,
    current_turn_decisions,
    dry_run_smart_schedule,
    enrich_smart_schedule_args_from_text,
    fallback_for_turn_decisions,
    format_confirm_phrase,
    format_decision_output,
    list_core_reminders,
    list_core_tasks,
    record_turn_allowed_times,
    record_turn_decision,
    remove_core_task,
    run_smart_schedule,
    schedule_core_reminder,
    smart_schedule_needs_confirm,
    turn_decision_scope,
    verify_turn_response_times,
)

__all__ = [
    "GoogleCalendarResult",
    "MUTATING_INTENTS",
    "ScheduleHudController",
    "SchedulerTurnGuard",
    "add_core_task",
    "build_task_intent",
    "cancel_core_reminder",
    "complete_core_task",
    "current_turn_decisions",
    "dry_run_smart_schedule",
    "enrich_smart_schedule_args_from_text",
    "fallback_for_turn_decisions",
    "fetch_google_calendar_safe",
    "format_confirm_phrase",
    "format_decision_output",
    "format_google_schedule_section",
    "list_core_reminders",
    "list_core_tasks",
    "parse_google_calendar_lines",
    "record_turn_allowed_times",
    "record_turn_decision",
    "remove_core_task",
    "run_smart_schedule",
    "schedule_core_reminder",
    "smart_schedule_needs_confirm",
    "turn_decision_scope",
    "verify_turn_response_times",
]
