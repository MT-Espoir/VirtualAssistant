"""Pure F10 contradiction suppression and V02 LLM projection helpers."""

from utils.text_norm import facts_contradict

CLOUD_PROVIDERS = frozenset({"gemini", "claude", "anthropic", "openrouter", "openai", "cloud"})
_USER_STATED_SOURCES = frozenset({"notes", "profile.note", "explicit_user", "user_stated", "user"})
_BLOCKED_STATUSES = frozenset({"contradicted", "deleted", "rejected"})


def llm_destination_for_provider(provider: str) -> str:
    """Map configured provider name to 'cloud' or 'local' privacy destination."""
    key = str(provider or "").strip().lower()
    return "cloud" if key in CLOUD_PROVIDERS else "local"


def _field(item, name, default=None):
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def _authority_rank(item) -> int:
    if bool(_field(item, "user_corrected", False)):
        return 2
    src = str(_field(item, "source", "") or _field(item, "namespace", "") or _field(item, "source_domain", "") or "")
    trust = str(_field(item, "source_trust", "") or "")
    if src in _USER_STATED_SOURCES or trust == "user":
        return 2
    return 1


def suppress_contradicted_entries(entries: list) -> list:
    """Drop entries contradicted by higher-authority or newer facts with the same proposition."""
    items = list(entries or [])
    if len(items) < 2:
        return items
    ranks = [_authority_rank(it) for it in items]
    texts = [str(_field(it, "text", "") or "") for it in items]
    kept = []
    for idx, item in enumerate(items):
        superseded = False
        for o_idx, other_text in enumerate(texts):
            if idx == o_idx or not facts_contradict(texts[idx], other_text):
                continue
            if ranks[o_idx] > ranks[idx] or (ranks[o_idx] == ranks[idx] and o_idx > idx):
                superseded = True
                break
        if not superseded:
            kept.append(item)
    return kept


def project_for_llm(
    items, *, destination: str = "local", consent=True,
    exclude_tainted: bool = False, exclude_legacy_unknown: bool = False,
) -> list:
    """Pure V02/F10 projection enforcing destination privacy, consent, taint, and contradictions."""
    if consent is False:
        return []
    dest = destination if destination in ("local", "cloud") else llm_destination_for_provider(destination)
    allowed_scopes = set(consent) if isinstance(consent, (set, frozenset, list, tuple)) else None
    kept = []
    for item in (items or ()):
        status = str(_field(item, "status", "active") or "active").lower()
        if status in _BLOCKED_STATUSES or bool(_field(item, "expired", False)) or _field(item, "eligible", True) is False:
            continue
        trust = str(_field(item, "source_trust", "") or "")
        if exclude_tainted and (bool(_field(item, "tainted", False)) or trust == "external_untrusted"):
            continue
        if exclude_legacy_unknown and trust == "legacy_unknown":
            continue
        sensitivity = str(_field(item, "sensitivity", "private") or "private").lower()
        scope = _field(item, "consent_scope", None)
        if dest == "cloud" and (sensitivity == "highly_sensitive" or scope == "local_only"):
            continue
        if allowed_scopes is not None and scope and scope not in allowed_scopes:
            continue
        kept.append(item)
    return suppress_contradicted_entries(kept)
