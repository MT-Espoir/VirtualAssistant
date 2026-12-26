"""In-Turn Deliberation Controller: pure functions + TurnReasoningState (0 threads)."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import time
from typing import Any, Callable, Optional

from agent import untrusted
from agent.tools import _co
from llm.gateway import GenerateOptions, ToolResult
from utils.debug import safe_debug_value
from utils.logger import get_logger
from utils.reasoning_config import EFFORT_BUDGETS, ReasoningConfig, reasoning_config
from utils.text_norm import norm

logger = get_logger(__name__)

_GAP_RE = re.compile(r"(?im)^\s*#\s*gap\s*:\s*(.+?)\s*$")
_AMBIENT_KEYS = (
    "presence", "room", "work_mode", "meeting_open",
    "user_care_dnd", "foreground_fullscreen", "session_locked",
)
_HARD_ESCALATE_REASONS = frozenset({"target_ambiguous", "unsupported_format"})
_GAP_STOPWORDS = frozenset({
    "luu", "xem", "tim", "gui", "tao", "xoa", "sua", "cho", "cua", "voi",
    "khong", "chua", "cong", "tro", "duoc", "giup", "toi", "nay", "cac", "mot",
})


@dataclass
class TurnReasoningState:
    effort: str = "low"
    escalated: bool = False
    is_voice: bool = False
    turn_started: float = 0.0
    ambient_frozen: str = ""
    failed_calls: set = field(default_factory=set)
    readonly_steps: int = 0
    diagnostics: list = field(default_factory=list)
    gap_recorded: bool = False


def format_ambient_line(raw: Any) -> str:
    """Format a compact one-line ambient snapshot (frozen once per turn)."""
    if not isinstance(raw, dict) or not raw:
        return ""
    parts = []
    for key in _AMBIENT_KEYS:
        if key in raw and raw[key] is not None and raw[key] != "":
            parts.append(f"{key}={raw[key]}")
    return f"[Ngữ cảnh tức thời: {', '.join(parts)}]" if parts else ""


def begin_turn_reasoning(
    *, is_voice: bool, isolated: bool,
    ambient_provider: Optional[Callable[[], dict]] = None,
    cfg: Optional[ReasoningConfig] = None,
    now_fn: Callable[[], float] = time.monotonic,
) -> TurnReasoningState:
    rcfg = cfg or reasoning_config
    ambient = ""
    if not isolated and callable(ambient_provider):
        try:
            ambient = format_ambient_line(ambient_provider())
        except Exception as exc:
            logger.debug("Ambient context provider error: %s", exc)
    effort = rcfg.default_effort if rcfg.default_effort in EFFORT_BUDGETS else "low"
    return TurnReasoningState(
        effort=effort, is_voice=bool(is_voice),
        turn_started=now_fn(), ambient_frozen=ambient,
    )


def build_initial_user_text(user_text: str, ambient_frozen: str) -> str:
    """Attach frozen ambient line to transient initial user message (never stored in STM)."""
    base = str(user_text or "")
    if not ambient_frozen:
        return base
    return f"{base}\n{ambient_frozen}"


def options_for_state(
    state: TurnReasoningState,
    *, cfg: Optional[ReasoningConfig] = None,
    base_turn_cap_s: Optional[float] = None,
    now_fn: Callable[[], float] = time.monotonic,
) -> tuple[GenerateOptions, float]:
    """Build synchronized (GenerateOptions, turn_cap_s) honoring lowered config turn caps."""
    eff = state.effort if state.effort in EFFORT_BUDGETS else "low"
    max_tokens, http_timeout_s, turn_cap_s = EFFORT_BUDGETS[eff]
    if base_turn_cap_s is not None and float(base_turn_cap_s) < 15.0:
        turn_cap_s = min(turn_cap_s, float(base_turn_cap_s))
        http_timeout_s = min(http_timeout_s, max(0.05, turn_cap_s))
    margin = 2.0 if turn_cap_s > 4.0 else 0.0
    deadline = now_fn() + max(0.05, turn_cap_s - margin)
    opts = GenerateOptions(
        reasoning_effort=eff,
        max_tokens=max_tokens,
        timeout_s=http_timeout_s,
        deadline_monotonic=deadline,
    )
    return opts, turn_cap_s


def format_llm_context(llm_context: tuple, cfg: Optional[ReasoningConfig] = None) -> str:
    """Render bounded structured llm_context blocks deterministically."""
    if not llm_context:
        return ""
    rcfg = cfg or reasoning_config
    lines = ["[ngữ cảnh bổ sung]"]
    for blk in tuple(llm_context)[: rcfg.llm_context_max_blocks]:
        if not isinstance(blk, dict):
            continue
        kind = str(blk.get("kind") or "context").strip() or "context"
        raw_items = blk.get("items")
        if isinstance(raw_items, (list, tuple)):
            items = list(raw_items)[: rcfg.llm_context_max_items]
            val = json.dumps(items, ensure_ascii=False)
        else:
            val = json.dumps(raw_items, ensure_ascii=False)
        lines.append(f"- {kind}: {val}")
    if len(lines) == 1:
        return ""
    text = "\n".join(lines)
    cap = rcfg.llm_context_max_chars
    return text if len(text) <= cap else text[:cap] + "…"


def wrap_tool_output(
    result: Any, *, untrusted_output: bool, cfg: Optional[ReasoningConfig] = None
) -> tuple[str, bool]:
    """Apply single-layer untrusted.boc() + separate lineage taint on BOTH error & success."""
    ctx_block = format_llm_context(getattr(result, "llm_context", ()), cfg=cfg)
    has_untrusted_ctx = bool(getattr(result, "has_untrusted_context", False))
    should_taint = bool(untrusted_output or has_untrusted_ctx)
    render = result.render
    if untrusted_output:
        combined = f"{render}\n{ctx_block}" if ctx_block else render
        body = untrusted.boc(combined)
    elif ctx_block:
        body = f"{render}\n{untrusted.boc(ctx_block)}"
    else:
        body = render
    return result.for_llm(body), should_taint


def canonical_call_key(name: str, arguments: Any) -> tuple[str, str]:
    clean = arguments if isinstance(arguments, dict) else {}
    return str(name), json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def check_repeat_calls(state: TurnReasoningState, tool_calls: list) -> Optional[list[ToolResult]]:
    """Block repeating an identical failed (tool_name, canonical_args) call."""
    repeated = [c for c in tool_calls if canonical_call_key(c.name, c.arguments) in state.failed_calls]
    if not repeated:
        return None
    rep_ids = {id(c) for c in repeated}
    state.diagnostics.append({"event": "repeat_call_blocked", "tools": [c.name for c in repeated]})
    out = []
    for c in tool_calls:
        if id(c) in rep_ids:
            msg = (
                f"Đã chặn gọi lặp lại '{c.name}' với đúng bộ tham số vừa thất bại. "
                "Hãy đổi tham số, chọn công cụ khác phù hợp hơn, hoặc dừng lại hỏi người dùng."
            )
        else:
            msg = "Chưa chạy vì công cụ cùng lượt bị chặn do gọi lặp tham số lỗi."
        out.append(ToolResult(tool_call_id=c.id, name=c.name, content=msg, is_error=True))
    return out


def maybe_escalate(
    state: TurnReasoningState,
    actions: list,
    *,
    repeat_blocked: bool = False,
    voice_deadline_s: float = 10.0,
    cfg: Optional[ReasoningConfig] = None,
    now_fn: Callable[[], float] = time.monotonic,
) -> bool:
    """Escalate effort at most once per turn strictly on hard structural signals."""
    rcfg = cfg or reasoning_config
    if state.escalated or rcfg.claude_sticky_effort or state.effort != "low":
        return False
    triggered = repeat_blocked or any(
        getattr(a, "is_error", False) or getattr(a, "reason", "") in _HARD_ESCALATE_REASONS
        for a in (actions or ())
    )
    if not triggered:
        return False
    next_effort = "medium"
    if state.is_voice:
        elapsed = now_fn() - state.turn_started
        remaining_voice = float(voice_deadline_s) - elapsed
        next_http = EFFORT_BUDGETS[next_effort][1]
        if remaining_voice < next_http + 1.0:
            state.diagnostics.append({"event": "voice_effort_clamped", "remaining_s": round(remaining_voice, 2)})
            return False
    state.effort = next_effort
    state.escalated = True
    state.diagnostics.append({"event": "effort_escalated", "effort": next_effort})
    return True


def after_tool_batch(
    state: TurnReasoningState,
    tool_calls: list,
    actions: list,
    results: list[ToolResult],
    *,
    registry: Any,
    voice_deadline_s: float = 10.0,
    cfg: Optional[ReasoningConfig] = None,
    now_fn: Callable[[], float] = time.monotonic,
) -> list[ToolResult]:
    """Record failed calls, count non-meta read-only steps, escalate once, and enforce budget."""
    rcfg = cfg or reasoning_config
    for call, res in zip(tool_calls, results):
        if getattr(res, "is_error", False):
            state.failed_calls.add(canonical_call_key(call.name, call.arguments))
        if call.name != "mo_nhom":
            tool = registry.get(call.name) if registry.has(call.name) else None
            is_mutating = _co(getattr(tool, "destructive", False), call.arguments or {}) if tool is not None else False
            if not is_mutating:
                state.readonly_steps += 1
    maybe_escalate(
        state, actions, repeat_blocked=False,
        voice_deadline_s=voice_deadline_s, cfg=rcfg, now_fn=now_fn,
    )
    max_turn_s = rcfg.max_turn_seconds_voice if state.is_voice else rcfg.max_turn_seconds_text
    over_time = (now_fn() - state.turn_started) >= max_turn_s
    over_steps = state.readonly_steps >= rcfg.max_readonly_steps
    if (over_time or over_steps) and results:
        reason = "time_budget" if over_time else "readonly_step_budget"
        state.diagnostics.append({"event": "budget_reached", "reason": reason, "steps": state.readonly_steps})
        last = results[-1]
        cue = (
            "\n[hệ thống: đã đạt giới hạn tìm kiếm/kiểm chứng của lượt; "
            "hãy dừng gọi thêm công cụ và trình bày kết quả hiện có hoặc hỏi lại người dùng.]"
        )
        results = list(results[:-1]) + [
            ToolResult(tool_call_id=last.tool_call_id, name=last.name,
                       content=f"{last.content}{cue}", is_error=last.is_error)
        ]
    return results


def emit_reasoning_trace(registry: Any, state: TurnReasoningState, turn: Any,
                         iteration: int, duration_ms: float) -> None:
    """Emit full reasoning summary & diagnostics to Debug Panel (category='llm', event_code='reasoning')."""
    emit = getattr(registry, "debug_event", None)
    if emit is None:
        return
    thinking = (getattr(turn, "thinking", "") or "").strip()
    if not thinking and not state.diagnostics:
        return
    emit(
        f"Suy luận vòng {iteration} (effort={state.effort}): {thinking or '(chẩn đoán nội bộ)'}",
        {
            "event_code": "reasoning",
            "iteration": iteration,
            "effort": state.effort,
            "escalated": state.escalated,
            "duration_ms": round(max(0.0, duration_ms), 1),
            "thinking": thinking,
            "diagnostics": list(state.diagnostics),
        },
        category="llm",
    )


def split_gap_marker(text: str) -> tuple[str, Optional[str]]:
    """Strip hidden '#gap: <desc>' lines before TTS; returns (clean_text, description|None)."""
    matches = list(_GAP_RE.finditer(text or ""))
    if not matches:
        return text or "", None
    desc = matches[-1].group(1).strip()
    clean = _GAP_RE.sub("", text or "").strip()
    return clean, (desc or None)


def unopened_groups(surface: Any, active_names: set, registry: Any) -> tuple[list[str], list[str]]:
    """Return (unopened_group_names, disabled_tool_names) safely for any ToolSurface."""
    groups_map = getattr(surface, "_nhom", None) or {}
    unopened = []
    for gname, tool_names in groups_map.items():
        if any(registry.has(t) and registry.is_enabled(t) and t not in active_names for t in tool_names):
            unopened.append(gname)
    disabled = [
        name for name in (registry.names() if hasattr(registry, "names") else ())
        if not registry.is_enabled(name)
    ]
    return unopened, disabled


def _matches_existing_candidate(gap_desc: str, surface: Any, unopened: list[str],
                                disabled: list[str], registry: Any) -> bool:
    raw_tokens = {tok for tok in norm(gap_desc).replace("_", " ").split() if len(tok) > 2}
    tokens = raw_tokens - _GAP_STOPWORDS or raw_tokens
    if not tokens:
        return False
    groups_map = getattr(surface, "_nhom", None) or {}
    for gname in unopened:
        parts = [gname]
        for tname in groups_map.get(gname, ()):
            parts.append(tname.replace("_", " "))
            tool = registry.get(tname) if registry.has(tname) else None
            if tool is not None and getattr(tool, "description", ""):
                parts.append(str(tool.description))
        if tokens & set(norm(" ".join(parts)).split()):
            return True
    for tname in disabled:
        tool = registry.get(tname) if registry.has(tname) else None
        desc = getattr(tool, "description", "") if tool is not None else ""
        if tokens & set(norm(f"{tname.replace('_', ' ')} {desc}").split()):
            return True
    return False


def record_capability_gap_if_verified(
    gap_desc: str, *, user_text: str, surface: Any, active_names: set,
    registry: Any, state: TurnReasoningState, cfg: Optional[ReasoningConfig] = None,
) -> dict:
    """Verify L3 gap (no matching unopened group/disabled tool) and append bounded JSONL record."""
    if not gap_desc or state.gap_recorded:
        return {"status": "skipped"}
    rcfg = cfg or reasoning_config
    unopened, disabled = unopened_groups(surface, active_names, registry)
    if _matches_existing_candidate(gap_desc, surface, unopened, disabled, registry):
        state.diagnostics.append({"event": "gap_downgraded_l2", "unopened": unopened, "disabled": disabled})
        return {"status": "l2_candidate_exists", "unopened_groups": unopened, "disabled_tools": disabled}
    path_str = rcfg.capability_gap_file
    if not path_str:
        return {"status": "disabled"}
    state.gap_recorded = True
    record = safe_debug_value({
        "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "user_text": str(user_text or "")[: rcfg.capability_gap_user_max_chars],
        "requested_capability": str(gap_desc)[:200],
        "closest_tools": sorted(active_names)[:10],
        "unopened_groups": unopened,
        "disabled_tools": disabled,
        "surface_mode": type(surface).__name__,
    })
    target = Path(path_str)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and target.stat().st_size >= rcfg.capability_gap_max_bytes:
        backup = target.with_suffix(".jsonl.1")
        try:
            target.replace(backup)
        except OSError:
            pass
    with target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    state.diagnostics.append({"event": "capability_gap_recorded", "capability": gap_desc[:80]})
    return {"status": "recorded", "path": str(target)}
