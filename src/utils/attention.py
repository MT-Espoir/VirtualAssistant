"""Attention policy table, Intervention DTO, and pure care-pulse math."""

from dataclasses import dataclass, field
import math
import time
from typing import Any, Callable, Optional
import uuid

CARE_PULSE_SECONDS = 1.8
CARE_PULSE_TICK_MS = 100
CARE_MIN_FACTOR = 0.82


def care_opacity(base_opacity, progress, min_factor=CARE_MIN_FACTOR):
    """Cosine breathing pulse: base -> base*factor -> base, never brighter than base."""
    base = max(0.0, min(1.0, float(base_opacity)))
    progress = max(0.0, min(1.0, float(progress)))
    depth = 1.0 - max(0.0, min(1.0, float(min_factor)))
    factor = 1.0 - depth * math.sin(math.pi * progress)
    return base * factor


def care_progress_steps(duration=CARE_PULSE_SECONDS, tick_ms=CARE_PULSE_TICK_MS):
    count = max(1, round(float(duration) * 1000.0 / max(1, int(tick_ms))))
    return tuple(index / count for index in range(count + 1))


@dataclass(frozen=True)
class AttentionPolicy:
    channel: str
    urgency: int
    default_scope: str


ATTENTION_POLICY = {
    "scheduled_reminder": AttentionPolicy("voice", 0, "global"),
    "battery_alert": AttentionPolicy("voice", 0, "global"),
    "iot_temperature_alert": AttentionPolicy("voice", 0, "global"),
    "startup_greeting": AttentionPolicy("voice", 1, "global"),
    "scheduled_result": AttentionPolicy("voice", 1, "global"),
    "missed_reminders_summary": AttentionPolicy("voice", 1, "global"),
    "action_correction": AttentionPolicy("voice", 1, "global"),
    "morning_brief": AttentionPolicy("voice", 1, "global"),
    "welcome_back": AttentionPolicy("voice", 2, "break_care"),
    "camera_welcome_back": AttentionPolicy("voice", 2, "break_care"),
    "salm_late_night": AttentionPolicy("voice", 2, "break_care"),
    "salm_break_care": AttentionPolicy("voice", 2, "break_care"),
    "salm_gentle_checkin": AttentionPolicy("voice", 2, "break_care"),
    "watch_finding": AttentionPolicy("voice", 2, "break_care"),
}
DEFAULT_ATTENTION_POLICY = AttentionPolicy("voice", 2, "break_care")


def policy_for_kind(kind: str) -> AttentionPolicy:
    """Resolve closed Attention policy; unknown kinds fail closed to break_care."""
    return ATTENTION_POLICY.get(kind, DEFAULT_ATTENTION_POLICY)


@dataclass(frozen=True)
class Intervention:
    kind: str
    present: Callable[..., None]
    cancel: Optional[Callable[[], None]] = None
    on_drop: Optional[Callable[..., None]] = None
    scope: Optional[str] = None
    active_seconds: float = 0.0
    token: str = ""
    prepare: Optional[Callable[[], Any]] = None
    valid_if: Optional[Callable[[], bool]] = None
    ttl_s: float = 0.0
    created_at: float = field(default_factory=time.monotonic)

    def __post_init__(self):
        if not self.token:
            object.__setattr__(self, "token", uuid.uuid4().hex)
        if self.scope is None:
            object.__setattr__(self, "scope", policy_for_kind(self.kind).default_scope)
