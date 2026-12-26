"""Flat SituationState with monotonic epoch, check-at-use, and shadow telemetry."""

from collections import deque
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
from pathlib import Path
import threading
import time
from typing import Callable, Optional


@dataclass(frozen=True)
class SituationSnapshot:
    epoch: int = 0
    updated_at: float = 0.0
    assistant_state: str = "idle"
    listening: bool = False
    speaking: bool = False
    work_mode: bool = False
    meeting_open: bool = False
    presence: str = "unknown"
    display: str = "unknown"
    session_locked: bool = False
    foreground_fullscreen: bool = False
    user_care_dnd: bool = False
    idle_seconds: float = 0.0


_MUTABLE_FIELDS = frozenset(SituationSnapshot.__dataclass_fields__) - {"epoch", "updated_at"}


def _enum_str(val) -> str:
    return str(getattr(val, "value", val) or "unknown").lower()


class SituationState:
    """Thread-safe flat state projection under one RLock; zero extra threads or transcripts."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._snap = SituationSnapshot()
        self._updates = 0
        self._wait_ms: deque = deque(maxlen=256)
        self._shadow_checks = 0
        self._shadow_stale_drops = 0
        self._shadow_disagreements = 0
        self._total_drops = 0
        self._stale_drops = 0

    def snapshot(self) -> SituationSnapshot:
        with self._lock:
            return self._snap

    def ambient_dict(self) -> dict:
        """Primitive ambient snapshot for Agent without exposing SituationSnapshot type."""
        snap = self.snapshot()
        return {
            "presence": snap.presence, "work_mode": snap.work_mode,
            "meeting_open": snap.meeting_open, "user_care_dnd": snap.user_care_dnd,
            "foreground_fullscreen": snap.foreground_fullscreen,
            "session_locked": snap.session_locked,
        }

    def epoch(self) -> int:
        with self._lock:
            return self._snap.epoch

    def update(self, **changes) -> SituationSnapshot:
        unknown = set(changes) - _MUTABLE_FIELDS
        if unknown:
            raise KeyError(f"Unknown SituationSnapshot fields: {sorted(unknown)}")
        t0 = time.perf_counter()
        with self._lock:
            self._wait_ms.append((time.perf_counter() - t0) * 1000.0)
            diff = {k: v for k, v in changes.items() if getattr(self._snap, k) != v}
            if not diff:
                return self._snap
            self._snap = replace(
                self._snap,
                epoch=self._snap.epoch + 1,
                updated_at=time.monotonic(),
                **diff,
            )
            self._updates += 1
            return self._snap

    def sync_gate(self, gate_snapshot) -> SituationSnapshot:
        """Project primitive gate flags without importing features.salm types."""
        return self.update(
            work_mode=bool(getattr(gate_snapshot, "work_mode", False)),
            meeting_open=bool(getattr(gate_snapshot, "meeting_open", False)),
            listening=bool(getattr(gate_snapshot, "listening", False)),
            presence=_enum_str(getattr(gate_snapshot, "presence", "unknown")),
            display=_enum_str(getattr(gate_snapshot, "display", "unknown")),
            session_locked=bool(getattr(gate_snapshot, "session_locked", False)),
            foreground_fullscreen=bool(getattr(gate_snapshot, "foreground_fullscreen", False)),
            user_care_dnd=bool(getattr(gate_snapshot, "user_care_dnd", False)),
        )

    def is_fresh(self, expected_epoch: int, valid_if: Optional[Callable[[], bool]] = None) -> tuple:
        """Check-at-use against both monotonic epoch and authoritative store predicate."""
        with self._lock:
            self._shadow_checks += 1
            if self._snap.epoch != int(expected_epoch):
                self._shadow_stale_drops += 1
                return False, "epoch_changed"
        try:
            ok = True if valid_if is None else bool(valid_if())
        except Exception:
            ok = False
        if not ok:
            with self._lock:
                self._shadow_disagreements += 1
                self._shadow_stale_drops += 1
            return False, "store_disagreed"
        return True, "fresh"

    def record_drop(self, reason: str) -> None:
        with self._lock:
            self._total_drops += 1
            if reason in ("stale", "epoch_changed", "store_disagreed"):
                self._stale_drops += 1

    def shadow_report(self) -> dict:
        with self._lock:
            samples = sorted(self._wait_ms)
            n = len(samples)
            p95 = samples[min(n - 1, int(n * 0.95))] if n else 0.0
            mx = samples[-1] if n else 0.0
            return {
                "epoch": self._snap.epoch,
                "updates": self._updates,
                "lock_wait_p95_ms": round(p95, 3),
                "lock_wait_max_ms": round(mx, 3),
                "bus_upgrade_needed": p95 > 5.0,
                "shadow_checks": self._shadow_checks,
                "shadow_stale_drops": self._shadow_stale_drops,
                "shadow_disagreements": self._shadow_disagreements,
                "total_drops": self._total_drops,
                "stale_drops": self._stale_drops,
            }

    def export_shadow_report(self, path) -> dict:
        """Append one metadata-only shadow telemetry record (0 PII/transcripts) as JSONL."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        record = dict(self.shadow_report())
        record["recorded_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        return record
