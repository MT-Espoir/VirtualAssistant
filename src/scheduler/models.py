"""Core domain models, configuration defaults, and UTC time helpers."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

DEFAULT_TZ = "Asia/Ho_Chi_Minh"
WEEK_START = 0  # Monday = 0

DEFAULT_CONTEXT_TAGS: Tuple[str, ...] = (
    "work",
    "leisure",
    "personal",
    "sleep",
    "morning_peak",
)

DEFAULT_MISFIRE_GRACE_MIN = 30
DEFAULT_MAX_SNOOZE = 3
DEFAULT_REMINDER_HORIZON_DAYS = 30
DEFAULT_SLOT_HORIZON_DAYS = 7
DEFAULT_TASK_REMINDER_OFFSETS: Tuple[int, ...] = (0,)
DEFAULT_EVENT_REMINDER_OFFSETS: Tuple[int, ...] = (60, 0)

UTC_ISO_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
VALID_ITEM_KINDS = ("EVENT", "TASK", "ACTION", "GOAL")
VALID_ITEM_STATUSES = ("UNSCHEDULED", "SCHEDULED", "DONE", "CANCELLED")
VALID_HARDNESS = ("STRICT", "SOFT")
VALID_FLEXIBILITY = ("FIXED", "MOVABLE")
VALID_BLOCKER_KINDS = ("ITEM_STRICT", "ITEM_SOFT", "ROUTINE")
VALID_SEVERITIES = ("OK", "WARN", "CONFLICT")
VALID_OVERRIDE_MODES = ("disable", "replace")
VALID_REMINDER_STATUSES = ("PENDING", "FIRED", "DISMISSED", "MISSED")

SEVERITY_RANK = {"OK": 0, "WARN": 1, "CONFLICT": 2}


def ensure_aware_utc(dt: datetime, default_tz: str = DEFAULT_TZ) -> datetime:
    """Return a timezone-aware UTC datetime."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(default_tz))
    return dt.astimezone(timezone.utc)


def format_utc(dt: datetime, default_tz: str = DEFAULT_TZ) -> str:
    """Format a datetime as fixed UTC ISO string YYYY-MM-DDTHH:MM:SSZ."""
    return ensure_aware_utc(dt, default_tz=default_tz).strftime(UTC_ISO_FORMAT)


def parse_utc(value: str, default_tz: str = DEFAULT_TZ) -> datetime:
    """Parse an ISO timestamp string into an aware UTC datetime."""
    raw = str(value).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    return ensure_aware_utc(dt, default_tz=default_tz)


@dataclass(frozen=True)
class TimeInterval:
    """Half-open aware UTC interval [start, end)."""

    start: datetime
    end: datetime
    source: Optional[Any] = None

    def __post_init__(self) -> None:
        s = ensure_aware_utc(self.start)
        e = ensure_aware_utc(self.end)
        object.__setattr__(self, "start", s)
        object.__setattr__(self, "end", e)

    @property
    def is_empty(self) -> bool:
        return self.end <= self.start

    @property
    def duration_min(self) -> float:
        return max(0.0, (self.end - self.start).total_seconds() / 60.0)

    def overlaps(self, other: "TimeInterval") -> bool:
        return self.start < other.end and other.start < self.end

    def intersection(self, other: "TimeInterval") -> Optional["TimeInterval"]:
        start = max(self.start, other.start)
        end = min(self.end, other.end)
        if end <= start:
            return None
        return TimeInterval(start=start, end=end, source=self.source)


@dataclass
class Routine:
    id: Optional[int]
    title: str
    context_tag: str
    rrule: str
    dtstart_local: str
    duration_min: int
    tz: str = DEFAULT_TZ
    active: bool = True


@dataclass
class DayOverride:
    id: Optional[int]
    date_from: str
    date_to: str
    context_tag: str
    mode: str  # 'disable' | 'replace'
    replace_with_context: Optional[str] = None
    note: Optional[str] = None


@dataclass
class Item:
    id: Optional[int]
    kind: str  # 'EVENT' | 'TASK' | 'ACTION' | 'GOAL'
    title: str
    context_tag: str
    status: str = "SCHEDULED"
    hardness: str = "STRICT"
    flexibility: str = "FIXED"
    priority: int = 3
    duration_min: int = 30
    start_utc: Optional[str] = None
    end_utc: Optional[str] = None
    is_all_day: bool = False
    date_local: Optional[str] = None
    rrule: Optional[str] = None
    dtstart_local: Optional[str] = None
    tz: str = DEFAULT_TZ
    exdates: List[str] = field(default_factory=list)
    travel_before_min: int = 0
    travel_after_min: int = 0
    reminder_offsets: Optional[List[int]] = None
    earliest_utc: Optional[str] = None
    deadline_utc: Optional[str] = None
    action_command: Optional[str] = None
    tainted_at_schedule: bool = True
    action_task_id: Optional[str] = None
    frozen_intent: Optional[Dict[str, Any]] = None
    version: int = 1
    created_at: str = ""
    updated_at: str = ""


@dataclass
class ItemOverride:
    item_id: int
    recurrence_id: str
    cancelled: bool = False
    new_start_utc: Optional[str] = None
    new_end_utc: Optional[str] = None


@dataclass
class PolicyRule:
    task_context: str
    blocker_kind: str  # 'ITEM_STRICT' | 'ITEM_SOFT' | 'ROUTINE'
    blocker_context: str = "*"
    severity: str = "WARN"


@dataclass
class Reminder:
    id: Optional[int]
    item_id: int
    occurrence_start_utc: str
    offset_min: int
    next_fire_utc: str
    snoozed_until_utc: Optional[str] = None
    snooze_count: int = 0
    status: str = "PENDING"
    fire_at_utc: str = ""
    next_attempt_utc: Optional[str] = None
    missed_reason: Optional[str] = None


@dataclass
class AuditLogEntry:
    id: Optional[int]
    ts_utc: str
    actor: str
    action: str
    item_id: Optional[int]
    before_json: Optional[str]
    after_json: Optional[str]
    reason: Optional[str] = None
    undone: bool = False


@dataclass(frozen=True)
class ItemOccurrence:
    """Concrete expanded occurrence of an Item in UTC."""

    item_id: int
    title: str
    kind: str
    context_tag: str
    hardness: str
    flexibility: str
    priority: int
    recurrence_id: Optional[str]
    raw_start_utc: datetime
    raw_end_utc: datetime
    start_utc: datetime  # includes travel_before_min
    end_utc: datetime    # includes travel_after_min
    is_all_day: bool = False


@dataclass(frozen=True)
class RoutineWindow:
    """Concrete expanded Routine background window in UTC after DayOverride."""

    routine_id: int
    title: str
    context_tag: str
    start_utc: datetime
    end_utc: datetime


@dataclass(frozen=True)
class ConflictDetail:
    blocker_type: str  # 'ITEM_STRICT' | 'ITEM_SOFT' | 'ROUTINE'
    blocker_id: Optional[int]
    blocker_title: str
    blocker_context: str
    severity: str
    start_utc: datetime
    end_utc: datetime


@dataclass
class ConflictReport:
    status: str = "OK"
    conflicts: List[ConflictDetail] = field(default_factory=list)


@dataclass(frozen=True)
class SlotCandidate:
    start_utc: datetime
    end_utc: datetime
    tier: int  # 1 = OK only, 2 = WARN
    score: float
    warning_reason: Optional[str] = None
    conflicts: Tuple[ConflictDetail, ...] = ()


@dataclass
class SuggestResult:
    slots: List[SlotCandidate] = field(default_factory=list)
    no_slot: bool = False
    relaxation_hints: List[str] = field(default_factory=list)
    movable_items: List[Dict[str, Any]] = field(default_factory=list)


@dataclass
class SchedulerConfig:
    tz: str = DEFAULT_TZ
    week_start: int = WEEK_START
    misfire_grace_min: int = DEFAULT_MISFIRE_GRACE_MIN
    max_snooze: int = DEFAULT_MAX_SNOOZE
    reminder_horizon_days: int = DEFAULT_REMINDER_HORIZON_DAYS
    slot_horizon_days: int = DEFAULT_SLOT_HORIZON_DAYS
    task_reminder_offsets: Tuple[int, ...] = DEFAULT_TASK_REMINDER_OFFSETS
    event_reminder_offsets: Tuple[int, ...] = DEFAULT_EVENT_REMINDER_OFFSETS
    grid_step_min: int = 15
    default_slots_count: int = 3
    nms_overlap_threshold: float = 0.50
    reference_ttl_s: float = 600.0
    weights: Dict[str, float] = field(
        default_factory=lambda: {
            "w1_proximity": 3.0,
            "w2_routine_match": 2.0,
            "w3_buffer": 1.0,
            "w4_density_deadline": 1.5,
            "w5_warn_penalty": 10.0,
        }
    )
    window_hours: Dict[str, Tuple[int, int]] = field(
        default_factory=lambda: {
            "early_morning": (6, 8),
            "morning": (8, 12),
            "noon": (11, 13),
            "afternoon": (13, 17),
            "evening": (18, 22),
            "night": (21, 23),
        }
    )
    preferred_context_routines: Dict[str, Tuple[str, ...]] = field(
        default_factory=lambda: {
            "work": ("morning_peak", "work"),
            "leisure": ("leisure",),
            "personal": ("personal",),
        }
    )
