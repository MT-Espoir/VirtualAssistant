"""Reasoning Core V1, Watch, and Local Files configuration (0 LOC added to utils/config.py)."""

from contextlib import contextmanager
import contextvars
from dataclasses import dataclass
import os
from pathlib import Path
from typing import Optional

_ROOT = Path(__file__).resolve().parents[2]

# (max_tokens, http_timeout_s, turn_cap_s) — satisfies turn_cap >= http_timeout + 5.0
# and keeps low at 7s/15s so two Gemini model rotations fit under turn_cap (7*2 < 15).
EFFORT_BUDGETS = {
    "off": (1024, 7.0, 15.0),
    "low": (2048, 7.0, 15.0),
    "medium": (4096, 18.0, 28.0),
    "high": (6144, 28.0, 38.0),
}

# Closed read-only allowlist permitted under ExecutionContext(origin="standing_watch").
WATCH_ALLOWED_TOOLS = frozenset({
    "web_search_list",
    "web_search",
    "web_fetch",
    "search_on_site",
    "gws_gmail_search",
    "gws_gmail_list",
    "gws_gmail_read",
})

FILES_APPROVED_DIRS_KEY = "files.approved_dirs"

_TOOL_TIMEOUT_CAP: contextvars.ContextVar[Optional[float]] = contextvars.ContextVar(
    "tool_timeout_cap", default=None
)


@contextmanager
def tool_timeout_scope(seconds: Optional[float]):
    """Bound outgoing HTTP/IPC timeouts for read-only tools (e.g. standing_watch <= 5.0s)."""
    token = _TOOL_TIMEOUT_CAP.set(float(seconds) if seconds is not None else None)
    try:
        yield
    finally:
        _TOOL_TIMEOUT_CAP.reset(token)


def effective_tool_timeout(default_timeout: float) -> float:
    cap = _TOOL_TIMEOUT_CAP.get()
    return min(float(default_timeout), cap) if (cap is not None and cap > 0) else float(default_timeout)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_path(name: str, default: str) -> str:
    raw = (os.getenv(name, default) or "").strip()
    if not raw:
        return ""
    p = Path(raw)
    return str(p if p.is_absolute() else _ROOT / p)


@dataclass(frozen=True)
class ReasoningConfig:
    default_effort: str = "low"
    claude_sticky_effort: bool = False
    debug_reasoning_max_text: int = 16000
    max_iterations_text: int = 8
    max_iterations_voice: int = 8
    max_turn_seconds_text: float = 45.0
    max_turn_seconds_voice: float = 30.0
    max_readonly_steps: int = 5
    llm_context_max_blocks: int = 8
    llm_context_max_items: int = 12
    llm_context_max_chars: int = 2400
    capability_gap_file: str = ""
    capability_gap_max_bytes: int = 512_000
    capability_gap_user_max_chars: int = 300
    camera_presence_max_age_s: float = 5.0
    watch_min_interval_min: int = 15
    watch_max_checks_per_day: int = 32
    watch_max_active: int = 8
    watch_max_llm_evals_per_day: int = 8
    watch_stale_nudge_days: int = 14
    watch_tier1_timeout_s: float = 5.0


def load_reasoning_config() -> ReasoningConfig:
    effort = (os.getenv("REASONING_DEFAULT_EFFORT", "low") or "low").strip().lower()
    if effort not in EFFORT_BUDGETS:
        effort = "low"
    return ReasoningConfig(
        default_effort=effort,
        claude_sticky_effort=_env_bool("CLAUDE_STICKY_EFFORT", False),
        debug_reasoning_max_text=max(1200, _env_int("DEBUG_REASONING_MAX_TEXT", 16000)),
        max_iterations_text=max(1, _env_int("REASONING_MAX_ITERATIONS_TEXT", 8)),
        max_iterations_voice=max(1, _env_int("REASONING_MAX_ITERATIONS_VOICE", 8)),
        max_turn_seconds_text=max(5.0, _env_float("REASONING_MAX_TURN_SECONDS_TEXT", 45.0)),
        max_turn_seconds_voice=max(5.0, _env_float("REASONING_MAX_TURN_SECONDS_VOICE", 30.0)),
        max_readonly_steps=max(1, _env_int("REASONING_MAX_READONLY_STEPS", 5)),
        capability_gap_file=_env_path("CAPABILITY_GAP_FILE", "logs/capability_gaps.jsonl"),
        capability_gap_max_bytes=max(10_000, _env_int("CAPABILITY_GAP_MAX_BYTES", 512_000)),
        capability_gap_user_max_chars=max(50, _env_int("CAPABILITY_GAP_USER_MAX_CHARS", 300)),
        camera_presence_max_age_s=max(1.0, _env_float("CAMERA_PRESENCE_MAX_AGE_S", 5.0)),
        watch_min_interval_min=max(15, _env_int("WATCH_MIN_INTERVAL_MIN", 15)),
        watch_max_checks_per_day=max(1, _env_int("WATCH_MAX_CHECKS_PER_DAY", 32)),
        watch_max_active=max(1, _env_int("WATCH_MAX_ACTIVE", 8)),
        watch_max_llm_evals_per_day=max(1, _env_int("WATCH_MAX_LLM_EVALS_PER_DAY", 8)),
        watch_stale_nudge_days=max(1, _env_int("WATCH_STALE_NUDGE_DAYS", 14)),
        watch_tier1_timeout_s=min(5.0, max(1.0, _env_float("WATCH_TIER1_TIMEOUT_S", 5.0))),
    )


reasoning_config = load_reasoning_config()
