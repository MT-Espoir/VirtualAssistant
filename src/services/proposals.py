"""Thread-safe background proposal box: UI-only approval (voice approval forbidden)."""

from dataclasses import dataclass
import threading
import time
from typing import Callable, Optional


@dataclass(frozen=True)
class BackgroundProposal:
    proposal_id: str
    kind: str
    title: str
    summary: str
    payload: dict
    created_at: float
    expires_at: float
    source_trust: str = "local_verified"


class ProposalBox:
    """Bounded store for R4 background proposals pending explicit UI card approval."""

    def __init__(self, *, max_pending: int = 16, default_ttl_s: float = 300.0):
        self._max_pending = max(1, int(max_pending))
        self._default_ttl_s = max(1.0, float(default_ttl_s))
        self._lock = threading.Lock()
        self._entries = {}

    def _purge_expired_locked(self, now: float) -> None:
        expired = [pid for pid, rec in self._entries.items() if rec["proposal"].expires_at <= now]
        for pid in expired:
            del self._entries[pid]

    def submit(
        self, proposal: BackgroundProposal, *, consent_enabled: bool,
        on_approve: Callable[[BackgroundProposal], None],
        on_reject: Optional[Callable[[BackgroundProposal], None]] = None,
    ) -> Optional[dict]:
        """Register a proposal if consent holds & provenance is not external_untrusted."""
        if not consent_enabled or not proposal.proposal_id or proposal.source_trust == "external_untrusted":
            return None
        now = time.monotonic()
        with self._lock:
            self._purge_expired_locked(now)
            if proposal.expires_at <= now:
                return None
            while len(self._entries) >= self._max_pending:
                oldest = next(iter(self._entries))
                del self._entries[oldest]
            self._entries[proposal.proposal_id] = {
                "proposal": proposal,
                "on_approve": on_approve,
                "on_reject": on_reject,
            }
        return {
            "proposal_id": proposal.proposal_id,
            "kind": proposal.kind,
            "title": proposal.title,
            "summary": proposal.summary,
        }

    def decide(self, proposal_id: str, decision: str, *, origin: str = "ui") -> tuple[bool, str]:
        """Approve or reject a proposal strictly from UI (`origin == 'ui'`)."""
        if origin != "ui":
            return False, "voice_approval_forbidden"
        if decision not in ("approve", "reject"):
            return False, "invalid_decision"
        now = time.monotonic()
        with self._lock:
            rec = self._entries.pop(proposal_id, None)
            if rec is None:
                return False, "not_found"
            if rec["proposal"].expires_at <= now:
                return False, "expired"
        cb = rec["on_approve"] if decision == "approve" else rec["on_reject"]
        if cb is not None:
            cb(rec["proposal"])
        return True, ("approved" if decision == "approve" else "rejected")

    def pending_ids(self) -> list[str]:
        now = time.monotonic()
        with self._lock:
            self._purge_expired_locked(now)
            return list(self._entries)
