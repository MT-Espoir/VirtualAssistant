"""LifecycleSupervisor: bounded startup/shutdown (<= 5s, 0 LLM at shutdown) & clean restart gate."""

from dataclasses import dataclass
import time
from typing import Any, Callable, Optional

from utils.logger import get_logger

logger = get_logger(__name__)
TOTAL_SHUTDOWN_BUDGET_S = 5.0


@dataclass(frozen=True)
class ShutdownTarget:
    name: str
    stop_fn: Callable
    budget_s: float = 0.5
    accepts_timeout: bool = False


@dataclass
class LifecycleDeps:
    app_closing: Any
    starters: tuple = ()
    ui_commands: Any = None
    agent: Any = None
    turn_controller: Any = None
    stop_targets: tuple = ()
    camera: Any = None
    browser: Any = None
    on_final_cleanup: Optional[Callable] = None
    dump_sink: Optional[Callable] = None


class LifecycleSupervisor:
    """Coordinate startup, 5-phase bounded shutdown, and clean restart verification."""

    def __init__(self, deps: LifecycleDeps):
        self.deps = deps

    def start_background(self) -> None:
        if self.deps.app_closing is not None and self.deps.app_closing.is_set():
            return
        for name, start_fn in self.deps.starters:
            try:
                start_fn()
            except Exception:
                logger.warning("Không khởi động được %s", name, exc_info=True)
        if self.deps.turn_controller is not None:
            self.deps.turn_controller.start(stop_event=self.deps.app_closing)

    def _run_step(self, name: str, fn: Callable, errors: list) -> None:
        try:
            fn()
        except Exception as exc:
            logger.warning("Lỗi khi dừng %s: %s", name, exc)
            errors.append(f"{name}:{exc}")

    def _stop_target(self, target: ShutdownTarget, deadline: float, errors: list) -> None:
        rem = max(0.05, min(float(target.budget_s), deadline - time.monotonic()))
        try:
            if target.accepts_timeout:
                target.stop_fn(rem)
            else:
                target.stop_fn()
        except Exception as exc:
            logger.warning("Không dừng gọn được %s: %s", target.name, exc)
            errors.append(f"{target.name}:{exc}")

    def _dump_turns(self, errors: list) -> int:
        agent = self.deps.agent
        if agent is None:
            return 0
        try:
            if hasattr(agent, "dump_pending_turns"):
                return len(agent.dump_pending_turns(sink=self.deps.dump_sink) or ())
        except Exception as exc:
            logger.warning("Không lưu được lượt chờ lúc đóng phiên: %s", exc)
            errors.append(f"dump_pending_turns:{exc}")
        return 0

    def shutdown(self, deadline_s: float = TOTAL_SHUTDOWN_BUDGET_S) -> dict:
        """Execute 5-phase shutdown inside deadline_s with zero LLM calls."""
        t0 = time.monotonic()
        deadline = t0 + max(0.1, float(deadline_s))
        errors: list[str] = []
        if self.deps.app_closing is not None:
            self.deps.app_closing.set()
        if self.deps.ui_commands is not None:
            rem = max(0.05, min(1.0, deadline - time.monotonic()))
            self._run_step("ui_commands", lambda: self.deps.ui_commands.drain_and_stop(timeout=rem), errors)
        if self.deps.turn_controller is not None:
            rem = max(0.05, min(0.5, deadline - time.monotonic()))
            self._run_step("turn_controller", lambda: self.deps.turn_controller.join(timeout=rem), errors)
        dumped = self._dump_turns(errors)
        for target in self.deps.stop_targets:
            self._stop_target(target, deadline, errors)
        if self.deps.on_final_cleanup is not None:
            self._run_step("final_cleanup", self.deps.on_final_cleanup, errors)
        elapsed = time.monotonic() - t0
        return {
            "elapsed_s": elapsed,
            "within_budget": elapsed <= float(deadline_s),
            "errors": errors,
            "dumped_turns": dumped,
        }

    def can_restart(self) -> tuple[bool, list[str]]:
        """Verify camera threads and browser WebSocket port are cleanly released."""
        reasons: list[str] = []
        if self.deps.camera is not None and hasattr(self.deps.camera, "diagnostics"):
            status = (self.deps.camera.diagnostics() or {}).get("status", {})
            if status.get("degraded") or status.get("stuck_threads"):
                reasons.append("camera_degraded")
        if self.deps.browser is not None and not getattr(self.deps.browser, "is_stopped", True):
            reasons.append("browser_port_busy")
        return (len(reasons) == 0, reasons)
