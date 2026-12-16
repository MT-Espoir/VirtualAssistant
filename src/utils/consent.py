"""R4 opt-in consent contract (all background/cloud intelligence scopes default False)."""

from datetime import datetime, timezone
from typing import Optional

from utils.control_settings import ControlSettings, controls

R4_CONSENT_SCOPES = frozenset({
    "background_memory_consolidation",
    "background_persona_tuning",
    "proactive_proposals",
    "cloud_memory_projection",
})


def _key(scope: str) -> str:
    return f"consent.r4.{scope}"


def has_r4_consent(scope: str, settings: Optional[ControlSettings] = None) -> bool:
    """Fail-closed consent check: unknown, missing, or non-bool values return False."""
    if scope not in R4_CONSENT_SCOPES:
        return False
    store = controls if settings is None else settings
    try:
        val = store.get(_key(scope), False)
    except Exception:
        return False
    return val if type(val) is bool else False


def r4_consent_snapshot(settings: Optional[ControlSettings] = None) -> dict:
    return {scope: has_r4_consent(scope, settings) for scope in sorted(R4_CONSENT_SCOPES)}


def grant_r4_consent(scope: str, *, settings: Optional[ControlSettings] = None, actor: str = "user_ui") -> dict:
    """Explicitly enable an R4 consent scope on behalf of user UI action only."""
    if scope not in R4_CONSENT_SCOPES:
        raise ValueError(f"Unknown R4 consent scope: {scope}")
    if actor != "user_ui":
        raise PermissionError("R4 consent may only be granted by explicit user_ui action")
    store = controls if settings is None else settings
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    store.update({_key(scope): True, f"{_key(scope)}.granted_at": now_iso})
    return r4_consent_snapshot(store)


def revoke_r4_consent(scope: str, *, settings: Optional[ControlSettings] = None) -> dict:
    """Revoke an R4 consent scope immediately."""
    if scope not in R4_CONSENT_SCOPES:
        raise ValueError(f"Unknown R4 consent scope: {scope}")
    store = controls if settings is None else settings
    store.update({_key(scope): False})
    return r4_consent_snapshot(store)


def r4_learning_bindings(settings: Optional[ControlSettings] = None) -> dict:
    """Return R0.5-compatible learning bindings driven strictly by explicit R4 consent."""
    return {
        "memory_path": None,
        "auto_extract": has_r4_consent("background_memory_consolidation", settings),
        "auto_tune": has_r4_consent("background_persona_tuning", settings),
        "habits": None,
        "outcomes": None,
    }
