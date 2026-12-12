"""Primitive thuần cho care pulse; re-export từ utils.attention (single source of truth)."""

from utils.attention import (
    CARE_MIN_FACTOR,
    CARE_PULSE_SECONDS,
    CARE_PULSE_TICK_MS,
    care_opacity,
    care_progress_steps,
)

__all__ = [
    "CARE_MIN_FACTOR",
    "CARE_PULSE_SECONDS",
    "CARE_PULSE_TICK_MS",
    "care_opacity",
    "care_progress_steps",
]
