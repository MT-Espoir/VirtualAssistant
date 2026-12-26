"""Context-aware conflict policy engine and hardness derivation."""

import logging
import sqlite3
from typing import Any, Dict, Optional, Tuple, Union

from scheduler.models import VALID_FLEXIBILITY, VALID_HARDNESS, VALID_ITEM_KINDS, VALID_SEVERITIES
from scheduler.store import DEFAULT_POLICY_ROWS, SchedulerStore

logger = logging.getLogger(__name__)

ConnOrStore = Union[sqlite3.Connection, SchedulerStore]


def derive_hardness(
    kind: str,
    flexibility: str,
    explicit_hardness: Optional[str] = None,
) -> str:
    """Derive STRICT/SOFT hardness from item kind, flexibility, and optional explicit override.

    Rules (spec §5.4):
    - If explicit_hardness is provided, validate and return it.
    - EVENT defaults to STRICT unless explicitly marked SOFT.
    - TASK with FIXED -> STRICT; TASK with MOVABLE -> SOFT.
    """
    if explicit_hardness is not None and str(explicit_hardness).strip() != "":
        norm_h = str(explicit_hardness).strip().upper()
        if norm_h not in VALID_HARDNESS:
            raise ValueError(f"Invalid hardness: {explicit_hardness!r}")
        return norm_h

    norm_kind = str(kind).strip().upper()
    if norm_kind not in VALID_ITEM_KINDS:
        raise ValueError(f"Invalid item kind: {kind!r}")

    norm_flex = str(flexibility).strip().upper()
    if norm_flex not in VALID_FLEXIBILITY:
        raise ValueError(f"Invalid flexibility: {flexibility!r}")

    if norm_kind == "EVENT":
        return "STRICT"
    if norm_kind == "GOAL":
        return "SOFT"
    return "STRICT" if norm_flex == "FIXED" else "SOFT"


class PolicyEngine:
    """Lookup engine for context-aware scheduling policy rules."""

    derive_hardness = staticmethod(derive_hardness)

    def __init__(self, conn_or_store: Optional[ConnOrStore] = None) -> None:
        self._conn_or_store = conn_or_store
        self._rules: Dict[Tuple[str, str, str], str] = {}
        self.reload()

    def reload(self) -> None:
        """Load policy_rules rows from SQLite store/connection (or default seeds if None)."""
        if self._conn_or_store is None:
            self._rules = {
                (tc, bk, bc): sev for tc, bk, bc, sev in DEFAULT_POLICY_ROWS
            }
            return

        rows: Any
        if isinstance(self._conn_or_store, SchedulerStore) or hasattr(self._conn_or_store, "read"):
            with self._conn_or_store.read() as conn:  # type: ignore[union-attr]
                rows = conn.execute(
                    "SELECT task_context, blocker_kind, blocker_context, severity FROM policy_rules"
                ).fetchall()
        else:
            rows = self._conn_or_store.execute(
                "SELECT task_context, blocker_kind, blocker_context, severity FROM policy_rules"
            ).fetchall()

        rules: Dict[Tuple[str, str, str], str] = {}
        for row in rows:
            tc, bk, bc, sev = str(row[0]), str(row[1]), str(row[2]), str(row[3])
            if sev in VALID_SEVERITIES:
                rules[(tc, bk, bc)] = sev
        self._rules = rules

    def severity_for(
        self,
        task_context: str,
        blocker_kind: str,
        blocker_context: str = "*",
    ) -> str:
        """Resolve severity with exact match -> wildcard '*' -> 'WARN' fallback.

        Lookup order:
        1. (task_context, blocker_kind, blocker_context)
        2. (task_context, blocker_kind, '*')
        3. Fallback to 'WARN' with a warning log so missing rules fail safe.
        """
        bc = blocker_context if blocker_context is not None else "*"
        exact_key = (task_context, blocker_kind, bc)
        if exact_key in self._rules:
            return self._rules[exact_key]

        if bc != "*":
            wildcard_key = (task_context, blocker_kind, "*")
            if wildcard_key in self._rules:
                return self._rules[wildcard_key]

        logger.warning(
            "Missing policy rule for task_context=%r, blocker_kind=%r, blocker_context=%r; defaulting to WARN",
            task_context,
            blocker_kind,
            bc,
        )
        return "WARN"
