"""LLMGateway: single LLM transport with Ollama session exclusion and Gemini 429 isolation."""

from dataclasses import dataclass
import time
from typing import Any, Callable, Optional

from llm.client import (
    AssistantTurn,
    LLMClient,
    Message,
    ToolCall,
    ToolResult,
    build_camera_welcome_client,
    build_default_llm_client,
)
from llm.thinking import GenerateOptions, supports_kw as _supports_kw

__all__ = [
    "AssistantTurn",
    "BackgroundLaneBlocked",
    "GEMINI_BG_RPD_RATIO",
    "GatewayDeps",
    "GenerateOptions",
    "LANE1_COOLDOWN_S",
    "LLMClient",
    "LLMGateway",
    "Message",
    "OLLAMA_IDLE_MIN_S",
    "OLLAMA_KEEP_ALIVE_S",
    "ToolCall",
    "ToolResult",
    "build_camera_welcome_client",
    "build_default_gateway",
]

LANE1_COOLDOWN_S = 120.0
OLLAMA_IDLE_MIN_S = 900.0
OLLAMA_KEEP_ALIVE_S = 300.0
GEMINI_BG_RPD_RATIO = 0.20


class BackgroundLaneBlocked(RuntimeError):
    """Raised fail-closed when a background or micro lane call is not permitted."""

    def __init__(self, reason: str):
        super().__init__(f"Background LLM blocked: {reason}")
        self.reason = reason


@dataclass
class GatewayDeps:
    client: Any
    provider: str = "ollama"
    presence_provider: Optional[Callable[[], Any]] = None
    abandoned_provider: Optional[Callable[[], int]] = None
    bg_budget_consume: Optional[Callable[[], bool]] = None
    allow_cold_load: bool = False
    now_fn: Callable[[], float] = time.monotonic


def _extract_presence(raw: Any) -> tuple:
    if raw is None:
        return ("unknown", 0.0)
    if isinstance(raw, tuple) and len(raw) >= 2:
        p, idle = raw[0], raw[1]
        return (str(getattr(p, "value", p)).lower(), float(idle or 0.0))
    p = getattr(raw, "presence", raw)
    idle = getattr(raw, "idle_seconds", 0.0)
    return (str(getattr(p, "value", p)).lower(), float(idle or 0.0))


class LLMGateway:
    """Single LLM entrypoint enforcing Lane 1 priority and provider isolation."""

    def __init__(self, deps: GatewayDeps):
        import threading

        self.deps = deps
        self._lock = threading.Lock()
        self._lane1_active = 0
        self._last_lane1_end = 0.0
        self._last_ollama_call = 0.0
        self._bg_resp = None

    @property
    def _is_ollama(self) -> bool:
        return (self.deps.provider or "").strip().lower() == "ollama"

    def _set_bg_resp(self, resp: Any) -> None:
        with self._lock:
            self._bg_resp = resp

    def abort_background(self) -> bool:
        """Close any active streaming background HTTP response so Lane 1 proceeds immediately."""
        with self._lock:
            resp, self._bg_resp = self._bg_resp, None
        if resp is None or not callable(getattr(resp, "close", None)):
            return False
        try:
            resp.close()
            return True
        except Exception:
            return False

    def _check_ollama_background(self, now: float) -> Optional[str]:
        if self.deps.presence_provider is None:
            return "salm_unavailable"
        raw = self.deps.presence_provider()
        if raw is None:
            return "salm_unavailable"
        presence, idle_s = _extract_presence(raw)
        if presence in ("unknown", ""):
            return "presence_unknown"
        if presence not in ("away", "suspended") and idle_s < OLLAMA_IDLE_MIN_S:
            return "session_active"
        if self.deps.abandoned_provider is not None and int(self.deps.abandoned_provider() or 0) > 0:
            return "abandoned_llm_active"
        with self._lock:
            if self._lane1_active > 0:
                return "lane1_active"
            if self._last_lane1_end > 0 and (now - self._last_lane1_end) < LANE1_COOLDOWN_S:
                return "lane1_cooldown"
            if (not self.deps.allow_cold_load and self._last_ollama_call > 0
                    and (now - self._last_ollama_call) > OLLAMA_KEEP_ALIVE_S):
                return "ollama_cold_load"
        return None

    def _consume_bg_budget(self) -> Optional[str]:
        if self.deps.bg_budget_consume is None:
            return None
        try:
            return None if self.deps.bg_budget_consume() else "bg_budget_exhausted"
        except Exception:
            return "bg_budget_error"

    def _invoke(self, target: Any, *, system: str, messages: list, tools: list,
                lane: str, options: Any = None) -> AssistantTurn:
        streaming = (lane != "interactive") and self._is_ollama
        kw = {"system": system, "messages": messages, "tools": tools}
        if streaming and _supports_kw(target, "stream"):
            kw["stream"] = True
        if streaming and _supports_kw(target, "on_response"):
            kw["on_response"] = self._set_bg_resp
        if lane != "interactive" and _supports_kw(target, "lane"):
            kw["lane"] = lane
        if options is not None and _supports_kw(target, "options"):
            kw["options"] = options
        return target.generate(**kw)

    def _complete_interactive(self, target: Any, system: str, messages: list,
                              tools: list, options: Any = None) -> AssistantTurn:
        with self._lock:
            self._lane1_active += 1
        self.abort_background()
        try:
            return self._invoke(target, system=system, messages=messages, tools=tools,
                                lane="interactive", options=options)
        finally:
            now = self.deps.now_fn()
            with self._lock:
                self._lane1_active = max(0, self._lane1_active - 1)
                self._last_lane1_end = now
                if self._is_ollama:
                    self._last_ollama_call = now

    def _check_admission(self, lane: str, now: float) -> Optional[str]:
        if self._is_ollama and lane == "background":
            return self._check_ollama_background(now) or self._consume_bg_budget()
        if self._is_ollama and lane == "micro":
            with self._lock:
                if self._lane1_active > 0:
                    return "lane1_active"
        return self._consume_bg_budget()

    def _complete_non_interactive(self, target: Any, lane: str, system: str,
                                    messages: list, tools: list, options: Any = None) -> AssistantTurn:
        if reason := self._check_admission(lane, self.deps.now_fn()):
            raise BackgroundLaneBlocked(reason)
        try:
            turn = self._invoke(target, system=system, messages=messages, tools=tools,
                                lane=lane, options=options)
            if self._is_ollama:
                with self._lock:
                    self._last_ollama_call = self.deps.now_fn()
            return turn
        finally:
            self._set_bg_resp(None)

    def complete(self, *, lane: str = "interactive", system: str = "", messages=(),
                 tools=(), client_override: Any = None, options: Any = None) -> AssistantTurn:
        """Run an LLM call under lane admission and isolation rules."""
        target = client_override if client_override is not None else self.deps.client
        msg_list, tool_list = list(messages or ()), list(tools or ())
        if lane == "interactive":
            return self._complete_interactive(target, system, msg_list, tool_list, options)
        if lane in ("micro", "background"):
            return self._complete_non_interactive(target, lane, system, msg_list, tool_list, options)
        raise ValueError(f"Unknown gateway lane: {lane}")

    def generate(self, *, system: str, messages, tools, options: Any = None) -> AssistantTurn:
        return self.complete(lane="interactive", system=system, messages=messages,
                             tools=tools, options=options)


def call_llm(llm: Any, *, lane: str = "interactive", **kw) -> AssistantTurn:
    """Invoke `complete(lane=...)` on LLMGateway/custom fakes, else fallback to `.generate(...)`."""
    has_complete = (
        isinstance(llm, LLMGateway)
        or "complete" in getattr(llm, "__dict__", {})
        or callable(getattr(type(llm), "complete", None))
    )
    if has_complete:
        if "options" in kw and not _supports_kw(llm.complete, "options"):
            kw = {k: v for k, v in kw.items() if k != "options"}
        return llm.complete(lane=lane, **kw)
    if "options" in kw and not _supports_kw(llm, "options"):
        kw = {k: v for k, v in kw.items() if k != "options"}
    return llm.generate(**kw)


def build_default_gateway(cfg, *, database=None, presence_provider=None,
                          abandoned_provider=None) -> LLMGateway:
    """Build the default LLM client wrapped in LLMGateway with durable background budget."""
    client = build_default_llm_client()
    provider = (getattr(cfg, "LLM_PROVIDER", "ollama") or "ollama").strip().lower()
    bg_consume = None
    inner = getattr(client, "_inner", client)
    total_rpd = inner.total_rpd() if hasattr(inner, "total_rpd") else 0
    if database is not None and provider == "gemini" and total_rpd > 0:
        cap = max(1, int(total_rpd * GEMINI_BG_RPD_RATIO))
        bg_consume = lambda: database.consume_llm_bg_budget(time.strftime("%Y-%m-%d"), cap)
    allow_cold = str(getattr(cfg, "LANE2_ALLOW_COLD_LOAD", "false")).strip().lower() in ("1", "true", "yes")
    return LLMGateway(GatewayDeps(
        client=client, provider=provider, presence_provider=presence_provider,
        abandoned_provider=abandoned_provider, bg_budget_consume=bg_consume,
        allow_cold_load=allow_cold,
    ))
