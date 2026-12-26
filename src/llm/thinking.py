"""Provider-aware Adaptive Thinking options, per-model capability map, and deadline math."""

from dataclasses import dataclass, replace
import inspect
import time
from typing import Any, Callable, Optional

from utils.reasoning_config import EFFORT_BUDGETS

VALID_EFFORTS = ("off", "low", "medium", "high")
_GEMINI_25_BUDGETS = {"off": 0, "low": 1024, "medium": 2048, "high": 4096}
_CLAUDE_BUDGETS = {"low": 1024, "medium": 2048, "high": 4096}
_GEMINI_3_LEVELS = {"low": "LOW", "medium": "MEDIUM", "high": "HIGH"}
_LOWER_EFFORT = {"high": "medium", "medium": "low", "low": "off", "off": "off"}


@dataclass(frozen=True)
class GenerateOptions:
    """Provider-neutral per-call reasoning effort, token ceiling, and monotonic deadline."""

    reasoning_effort: str = "low"
    max_tokens: Optional[int] = None
    timeout_s: Optional[float] = None
    deadline_monotonic: Optional[float] = None


def normalize_effort(effort: Optional[str], default: str = "low") -> str:
    val = (effort or default or "low").strip().lower()
    return val if val in EFFORT_BUDGETS else default


def effort_budget(effort: Optional[str]) -> tuple[int, float, float]:
    """Return (max_tokens, http_timeout_s, turn_cap_s) for a normalized effort tier."""
    return EFFORT_BUDGETS[normalize_effort(effort)]


def build_options_for_effort(
    effort: str, *, now_fn: Callable[[], float] = time.monotonic
) -> tuple[GenerateOptions, float]:
    """Build GenerateOptions with deadline_monotonic synchronized to turn_cap_s."""
    eff = normalize_effort(effort)
    max_tokens, http_timeout_s, turn_cap_s = EFFORT_BUDGETS[eff]
    deadline = now_fn() + max(2.0, turn_cap_s - 2.0)
    opts = GenerateOptions(
        reasoning_effort=eff,
        max_tokens=max_tokens,
        timeout_s=http_timeout_s,
        deadline_monotonic=deadline,
    )
    return opts, turn_cap_s


def attempt_timeout(
    default_timeout: float,
    options: Optional[GenerateOptions],
    *,
    now_fn: Callable[[], float] = time.monotonic,
) -> Optional[float]:
    """Compute bounded timeout for one HTTP attempt; returns None if deadline < 2.0s."""
    base = float(options.timeout_s) if (options and options.timeout_s) else float(default_timeout)
    if options is None or options.deadline_monotonic is None:
        return max(0.5, base)
    remaining = float(options.deadline_monotonic) - now_fn()
    if remaining < 2.0:
        return None
    return max(0.5, min(base, remaining - 1.0))


def lower_effort(effort: Optional[str]) -> str:
    return _LOWER_EFFORT[normalize_effort(effort, default="off")]


def retry_options_after_max_tokens(
    options: Optional[GenerateOptions], current_max: int
) -> GenerateOptions:
    """Build single-retry GenerateOptions after an empty MAX_TOKENS thinking response."""
    cur_eff = normalize_effort(options.reasoning_effort if options else "low")
    if current_max < 4096:
        new_max, new_eff = max(current_max * 2, 4096), cur_eff
    else:
        new_max, new_eff = max(current_max, 4096), lower_effort(cur_eff)
    if options is None:
        return GenerateOptions(reasoning_effort=new_eff, max_tokens=new_max)
    return replace(options, reasoning_effort=new_eff, max_tokens=new_max)


def gemini_thinking_config(model: str, effort: Optional[str]) -> Optional[dict]:
    """Map model + effort to Gemini thinkingConfig; fail-open None for unknown models."""
    m = (model or "").strip().lower()
    eff = normalize_effort(effort, default="off")
    if "gemini-3" in m:
        if eff == "off":
            return None
        if "pro" in m:
            level = "LOW" if eff == "low" else "HIGH"
        else:
            level = _GEMINI_3_LEVELS.get(eff, "LOW")
        return {"thinkingLevel": level, "includeThoughts": True}
    if "gemini-2.5" in m:
        if "pro" in m:
            if eff == "off":
                return None
            return {"thinkingBudget": _GEMINI_25_BUDGETS[eff], "includeThoughts": True}
        if eff == "off":
            return {"thinkingBudget": 0}
        return {"thinkingBudget": _GEMINI_25_BUDGETS[eff], "includeThoughts": True}
    return None


def claude_thinking_params(
    model: str, effort: Optional[str], max_tokens: int
) -> tuple[dict, int]:
    """Map Claude model + effort to Anthropic SDK thinking kwargs and safe max_tokens."""
    eff = normalize_effort(effort, default="off")
    if eff == "off":
        return {}, int(max_tokens)
    m = (model or "").strip().lower()
    budget = _CLAUDE_BUDGETS.get(eff, 1024)
    safe_max = max(int(max_tokens), budget + 1024)
    if any(tag in m for tag in ("opus-4-8", "opus-4-6", "sonnet-4-6", "5-5")):
        return {
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": eff},
        }, safe_max
    return {"thinking": {"type": "enabled", "budget_tokens": budget}}, safe_max


def unwrap_client_target(target: Any) -> Any:
    """Unwrap telemetry/proxy wrappers exposing `_inner` without infinite loops."""
    cur = target
    for _ in range(4):
        inner = getattr(cur, "_inner", None)
        if inner is None or inner is cur:
            break
        cur = inner
    return cur


def supports_kw(target_or_fn: Any, kw: str) -> bool:
    """Inspect whether target's `.generate` (unwrapped) or callable accepts keyword `kw`."""
    obj = unwrap_client_target(target_or_fn)
    fn = getattr(obj, "generate", obj) if hasattr(obj, "generate") else obj
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return kw in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )
