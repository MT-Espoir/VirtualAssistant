"""Shared pure Hub trust-provenance and Display Slot sanitization (DRY for services/ & ui/)."""

from datetime import datetime, timedelta, timezone
import re
from typing import Any, Optional
from zoneinfo import ZoneInfo

TRUST_ORDER = {
    "external_untrusted": 0,
    "ai_inferred": 1,
    "local_verified": 2,
    "user": 3,
}
ALLOWED_DISPLAY_SLOTS = frozenset({"field", "body", "badge", "bar_chart", "sparkline", "card"})
MAX_CARD_LINES = 8
MAX_CARD_CHARS = 600
_BIDI_AND_CTRL_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]"
)
_HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def min_source_trust(*trusts: str) -> str:
    """Return the lowest trust level across all provenance inputs (fail-closed)."""
    if not trusts:
        return "external_untrusted"
    return min(
        (t if t in TRUST_ORDER else "external_untrusted" for t in trusts),
        key=lambda t: TRUST_ORDER[t],
    )


def strip_bidi_and_controls(text: Any, *, max_chars: int = MAX_CARD_CHARS) -> str:
    clean = _BIDI_AND_CTRL_RE.sub("", str(text or "")).strip()
    if len(clean) > max_chars:
        clean = clean[: max(1, max_chars - 1)].rstrip() + "…"
    return clean


def sanitize_card(raw: Any, *, source_trust: str) -> dict:
    data = raw if isinstance(raw, dict) else {}
    untrusted = source_trust == "external_untrusted"
    title = strip_bidi_and_controls(data.get("title", ""), max_chars=140)
    meta = [
        strip_bidi_and_controls(m, max_chars=60)
        for m in (data.get("meta") or [])[:4]
        if str(m or "").strip()
    ]
    lines: list[str] = []
    used = len(title)
    for item in (data.get("lines") or [])[:MAX_CARD_LINES]:
        line = strip_bidi_and_controls(item, max_chars=MAX_CARD_CHARS)
        if not line:
            continue
        if untrusted and not line.startswith("“"):
            line = f"“{line}”"
        rem = MAX_CARD_CHARS - used
        if rem <= 4:
            break
        if len(line) > rem:
            line = line[: rem - 1].rstrip() + "…"
        lines.append(line)
        used += len(line)
    return {"title": title, "meta": meta, "lines": lines, "photos": []}


def sanitize_display_blocks(blocks: Any, *, source_trust: str, as_tuples: bool = False) -> list:
    """Allow only read-only Display Slots; drop buttons/toggles and force card value=None."""
    wrap = tuple if as_tuples else list
    out: list = []
    for block in (blocks or []):
        if not isinstance(block, (list, tuple)) or not block:
            continue
        kind = str(block[0])
        if kind not in ALLOWED_DISPLAY_SLOTS:
            continue
        if kind == "card" and len(block) >= 2:
            out.append(wrap(["card", sanitize_card(block[1], source_trust=source_trust), None]))
        elif kind == "field" and len(block) >= 3:
            out.append(wrap(["field", strip_bidi_and_controls(block[1], max_chars=40),
                             strip_bidi_and_controls(block[2], max_chars=240)]))
        elif kind == "body" and len(block) >= 2:
            out.append(wrap(["body", strip_bidi_and_controls(block[1], max_chars=MAX_CARD_CHARS)]))
        elif kind == "badge" and len(block) >= 2:
            st = str(block[2]) if len(block) >= 3 and str(block[2]) in ("info", "warn", "ok") else "info"
            out.append(wrap(["badge", strip_bidi_and_controls(block[1], max_chars=80), st]))
        elif kind in ("bar_chart", "sparkline") and len(block) >= 2:
            out.append(wrap([kind, block[1]]))
        if len(out) >= 6:
            break
    return out


def _parse_hhmm(raw: Any) -> Optional[int]:
    m = _HHMM_RE.match(str(raw or "").strip())
    return (int(m.group(1)) * 60 + int(m.group(2))) if m else None


def _fmt_hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def local_tz(tz_name: str):
    try:
        return ZoneInfo(tz_name)
    except Exception:
        return timezone.utc


def _safe_int(val: Any, default: int) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def normalize_cadence_spec(raw: Any, *, min_interval_min: int = 15, max_checks_per_day: int = 32) -> dict:
    """Clamp cadence spec against H5 hard floors (min_interval >= 15m, slots <= cap)."""
    min_iv, spec = max(15, int(min_interval_min)), raw if isinstance(raw, dict) else {}
    if str(spec.get("mode") or "windows").strip().lower() == "fixed_times":
        parsed = sorted({m for t in (spec.get("times_hhmm") or []) if (m := _parse_hhmm(t)) is not None})
        kept: list[int] = []
        for m in parsed:
            if (not kept or (m - kept[-1]) >= min_iv) and len(kept) < max(1, int(max_checks_per_day)):
                kept.append(m)
        return {"mode": "fixed_times", "times_hhmm": [_fmt_hhmm(m) for m in (kept or [540, 780, 1080])]}
    windows = []
    for w in (spec.get("windows") or [])[:8]:
        if not isinstance(w, dict):
            continue
        s, e = _parse_hhmm(w.get("start_hhmm")), _parse_hhmm(w.get("end_hhmm"))
        if s is not None and e is not None and e > s:
            iv = _safe_int(w.get("interval_min", min_iv), min_iv)
            windows.append({"start_hhmm": _fmt_hhmm(s), "end_hhmm": _fmt_hhmm(e),
                            "interval_min": max(min_iv, min(1440, iv))})
    def_iv = _safe_int(spec.get("default_interval_min", max(min_iv, 30)), max(min_iv, 30))
    return {"mode": "windows", "windows": windows, "default_interval_min": max(min_iv, min(1440, def_iv))}


def compute_next_check_utc(cadence_spec: dict, now_utc: datetime, *,
                           tz_name: str = "Asia/Ho_Chi_Minh", min_interval_min: int = 15) -> datetime:
    min_iv = max(15, int(min_interval_min))
    local_now = now_utc.astimezone(local_tz(tz_name))
    cur_min = local_now.hour * 60 + local_now.minute
    if cadence_spec.get("mode") == "fixed_times":
        slots = sorted(m for t in (cadence_spec.get("times_hhmm") or []) if (m := _parse_hhmm(t)) is not None)
        for m in slots:
            if m > cur_min:
                cand = local_now.replace(hour=m // 60, minute=m % 60, second=0, microsecond=0)
                if (cand.astimezone(timezone.utc) - now_utc).total_seconds() >= 60:
                    return cand.astimezone(timezone.utc)
        first = slots[0] if slots else 540
        nxt = (local_now + timedelta(days=1)).replace(hour=first // 60, minute=first % 60, second=0, microsecond=0)
        return nxt.astimezone(timezone.utc)
    iv = int(cadence_spec.get("default_interval_min", max(min_iv, 30)))
    for w in cadence_spec.get("windows") or []:
        s, e = _parse_hhmm(w.get("start_hhmm")), _parse_hhmm(w.get("end_hhmm"))
        if s is not None and e is not None and s <= cur_min < e:
            iv = int(w.get("interval_min", iv))
            break
    return now_utc + timedelta(minutes=max(min_iv, iv))
