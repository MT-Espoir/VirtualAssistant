"""Universal Hub Panel pure block renderer (0 tkinter, 0 LOC touched in hud.py/panels.py)."""

from typing import Any

from utils.hub_sanitize import min_source_trust, sanitize_card, sanitize_display_blocks

HUB_TITLE = "TRUNG TÂM THÔNG TIN"
_GROUP_ORDER = (
    ("proposal", "ĐỀ XUẤT CẦN DUYỆT"),
    ("watch_finding", "THEO DÕI NỀN"),
    ("info_card", "THÔNG TIN"),
    ("notice", "THÔNG BÁO"),
)


def _action_bar_for_item(item: dict) -> list:
    kind = str(item.get("kind") or "")
    trust = min_source_trust(str(item.get("source_trust") or "external_untrusted"))
    item_id = str(item.get("item_id") or "")
    ref_id = str(item.get("ref_id") or "")
    if kind == "proposal" and trust == "local_verified" and ref_id:
        return [(
            "buttons",
            [
                ("TỪ CHỐI", {"action": "decide_proposal", "proposal_id": ref_id,
                             "item_id": item_id, "decision": "reject"}, "off"),
                ("DUYỆT", {"action": "decide_proposal", "proposal_id": ref_id,
                           "item_id": item_id, "decision": "approve"}, "go"),
            ],
        )]
    if kind == "watch_finding" and ref_id:
        return [(
            "buttons",
            [
                ("DỪNG THEO DÕI", {"action": "stop_watch", "watch_id": ref_id,
                                   "item_id": item_id}, "off"),
                ("ĐÃ XEM", {"action": "ack_watch", "watch_id": ref_id,
                            "item_id": item_id}, "go"),
            ],
        )]
    if kind in ("info_card", "notice") and item_id:
        return [("buttons", [("ẨN", {"action": "dismiss_notice", "item_id": item_id}, "off")])]
    return []


def hub_blocks(snapshot: Any) -> list:
    """Convert a stateless Universal Hub snapshot into HudPanel blocks (no tabs in V1)."""
    if not isinstance(snapshot, dict):
        return []
    raw_items = [it for it in (snapshot.get("items") or []) if isinstance(it, dict)]
    if not raw_items:
        return []
    grouped: dict[str, list[dict]] = {}
    for item in raw_items:
        grouped.setdefault(str(item.get("kind") or "notice"), []).append(item)

    blocks: list = []
    for kind, header_title in _GROUP_ORDER:
        bucket = grouped.get(kind)
        if not bucket:
            continue
        blocks.append(("header", f"{header_title} ({len(bucket)})"))
        for item in bucket:
            trust = min_source_trust(str(item.get("source_trust") or "external_untrusted"))
            if trust == "external_untrusted":
                blocks.append(("badge", "NỘI DUNG NGOÀI · CHỈ ĐỌC", "warn"))
            slots = sanitize_display_blocks(item.get("display_blocks"), source_trust=trust, as_tuples=True)
            if not slots:
                fallback = sanitize_card({"title": item.get("title", ""), "meta": [], "lines": []},
                                         source_trust=trust)
                slots = [("card", fallback, None)]
            blocks.extend(slots)
            blocks.extend(_action_bar_for_item(item))
    return blocks
