"""Deterministic local Target Resolver for finding Items and Reminders."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from scheduler.llm_contract import TargetQuery
from scheduler.models import (
    Item,
    Reminder,
    SchedulerConfig,
    ensure_aware_utc,
    parse_utc,
)
from scheduler.store import SchedulerStore


def normalize_vi(text: str) -> str:
    """Lowercase and strip Vietnamese diacritics (including đ/Đ) for deterministic matching."""
    if not text:
        return ""
    replaced = text.replace("đ", "d").replace("Đ", "D")
    nfd = unicodedata.normalize("NFD", replaced)
    stripped = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    return " ".join(stripped.lower().split())


_TARGET_STOP_TOKENS = frozenset({
    "su", "kien", "lich", "viec", "cua", "cho", "va", "mot", "nguoi",
    "cai", "nay", "do", "di", "toi", "ban", "minh", "hen", "nhac",
    "vao", "luc", "ngay", "thang", "nam",
})
_WILDCARD_TARGET_KEYWORDS = frozenset({"*", "**", ".*", "all", "any", "tat ca", "toan bo"})


def _distinctive_tokens(text_norm: str) -> set[str]:
    return {
        tok for tok in (text_norm or "").split()
        if len(tok) > 1 and tok not in _TARGET_STOP_TOKENS
    }


@dataclass
class TargetResolution:
    status: str  # 'found' | 'not_found' | 'needs_clarification'
    item: Optional[Item] = None
    candidates: List[Item] = field(default_factory=list)
    reminder: Optional[Reminder] = None


class TargetResolver:
    """Resolve natural-language TargetQuery into concrete Item / Reminder locally."""

    def __init__(
        self,
        store: SchedulerStore,
        config: Optional[SchedulerConfig] = None,
    ) -> None:
        self.store = store
        self.config = config or SchedulerConfig()
        self.last_referenced_item_id: Optional[int] = None
        self.last_referenced_reminder_id: Optional[int] = None
        self.last_referenced_at: Optional[datetime] = None

    @property
    def reference_ttl_s(self) -> float:
        return float(self.config.reference_ttl_s)

    def remember(
        self,
        item_id: Optional[int] = None,
        reminder_id: Optional[int] = None,
        *,
        now: Optional[datetime] = None,
    ) -> None:
        """Record last referenced item/reminder in session memory."""
        now_dt = ensure_aware_utc(now, self.config.tz) if now is not None else datetime.now(timezone.utc)
        if item_id is not None:
            self.last_referenced_item_id = int(item_id)
        if reminder_id is not None:
            self.last_referenced_reminder_id = int(reminder_id)
        if item_id is not None or reminder_id is not None:
            self.last_referenced_at = now_dt

    def clear_memory(self) -> None:
        self.last_referenced_item_id = None
        self.last_referenced_reminder_id = None
        self.last_referenced_at = None

    def _memory_is_valid(self, now_dt: datetime) -> bool:
        if self.last_referenced_at is None:
            return False
        age_s = (now_dt - self.last_referenced_at).total_seconds()
        return 0.0 <= age_s <= self.reference_ttl_s

    def has_valid_memory(
        self,
        *,
        now: Optional[datetime] = None,
        for_reminder: bool = False,
    ) -> bool:
        """Return True if a recently referenced item/reminder is still within TTL."""
        now_dt = ensure_aware_utc(now, self.config.tz) if now is not None else datetime.now(timezone.utc)
        if not self._memory_is_valid(now_dt):
            return False
        if for_reminder:
            return (
                self.last_referenced_reminder_id is not None
                or self.last_referenced_item_id is not None
            )
        return self.last_referenced_item_id is not None

    def _load_scheduled_items(self) -> List[Item]:
        with self.store.read() as conn:
            rows = conn.execute(
                "SELECT * FROM items WHERE status = 'SCHEDULED' ORDER BY id ASC"
            ).fetchall()
            return [SchedulerStore.row_to_item(r) for r in rows]

    def _load_item_by_id(self, item_id: int) -> Optional[Item]:
        with self.store.read() as conn:
            row = conn.execute(
                "SELECT * FROM items WHERE id = ? AND status = 'SCHEDULED'",
                (int(item_id),),
            ).fetchone()
            return SchedulerStore.row_to_item(row) if row is not None else None

    def _load_active_reminders(
        self, *, item_id: Optional[int] = None
    ) -> List[Reminder]:
        with self.store.read() as conn:
            if item_id is not None:
                rows = conn.execute(
                    """
                    SELECT * FROM reminders
                    WHERE item_id = ? AND status IN ('PENDING', 'FIRED')
                    ORDER BY CASE status WHEN 'FIRED' THEN 0 ELSE 1 END, fire_at_utc ASC, id ASC
                    """,
                    (int(item_id),),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM reminders
                    WHERE status IN ('PENDING', 'FIRED')
                    ORDER BY CASE status WHEN 'FIRED' THEN 0 ELSE 1 END, fire_at_utc ASC, id ASC
                    """
                ).fetchall()
            return [SchedulerStore.row_to_reminder(r) for r in rows]

    def _pick_best_reminder(
        self, reminders: List[Reminder], now_dt: datetime
    ) -> Optional[Reminder]:
        if not reminders:
            return None

        def _key(r: Reminder) -> Tuple[int, float, int]:
            # Prefer recently FIRED, then closest fire_at_utc to now_dt
            status_rank = 0 if r.status == "FIRED" else 1
            fire_dt = parse_utc(r.fire_at_utc)
            return (status_rank, abs((fire_dt - now_dt).total_seconds()), r.id or 0)

        return min(reminders, key=_key)

    def _resolve_last_reference(
        self, now_dt: datetime, *, for_reminder: bool
    ) -> TargetResolution:
        if not self._memory_is_valid(now_dt):
            return TargetResolution(status="not_found", item=None, candidates=[], reminder=None)

        rem: Optional[Reminder] = None
        item: Optional[Item] = None

        if for_reminder and self.last_referenced_reminder_id is not None:
            with self.store.read() as conn:
                row = conn.execute(
                    "SELECT * FROM reminders WHERE id = ? AND status IN ('PENDING', 'FIRED')",
                    (self.last_referenced_reminder_id,),
                ).fetchone()
                if row is not None:
                    rem = SchedulerStore.row_to_reminder(row)
                    item = self._load_item_by_id(rem.item_id)

        if item is None and self.last_referenced_item_id is not None:
            item = self._load_item_by_id(self.last_referenced_item_id)
            if item is not None and for_reminder:
                rems = self._load_active_reminders(item_id=item.id)
                rem = self._pick_best_reminder(rems, now_dt)

        if item is None or (for_reminder and rem is None):
            return TargetResolution(status="not_found", item=None, candidates=[], reminder=None)

        self.remember(item_id=item.id, reminder_id=rem.id if rem else None, now=now_dt)
        return TargetResolution(status="found", item=item, candidates=[item], reminder=rem)

    @staticmethod
    def _keyword_score(title_norm: str, keywords_norm: List[str]) -> Tuple[int, int, int]:
        """Return (matched_count, exact_phrase_match, exact_full_match) for ranking."""
        if not keywords_norm:
            return (0, 0, 0)
        matched = sum(1 for kw in keywords_norm if kw and kw in title_norm)
        joined = " ".join(k for k in keywords_norm if k)
        exact_phrase = 1 if joined and joined in title_norm else 0
        exact_full = 1 if joined and title_norm == joined else 0
        return (matched, exact_phrase, exact_full)

    def resolve(
        self,
        query: TargetQuery | dict,
        *,
        now: Optional[datetime] = None,
        for_reminder: bool = False,
    ) -> TargetResolution:
        """Resolve a TargetQuery deterministically against stored SCHEDULED items."""
        from scheduler.expander import expand_items
        from scheduler.resolver import resolve_date

        q = query if isinstance(query, TargetQuery) else TargetQuery.model_validate(query)
        now_dt = ensure_aware_utc(now, self.config.tz) if now is not None else datetime.now(timezone.utc)

        if q.reference == "last" and not q.title_keywords and q.date is None:
            return self._resolve_last_reference(now_dt, for_reminder=for_reminder)

        items = self._load_scheduled_items()
        if not items:
            return TargetResolution(status="not_found", item=None, candidates=[], reminder=None)

        proximity_map: Dict[int, float] = {}

        if q.date is not None:
            target_date, _ = resolve_date(
                q.date,
                now=now_dt,
                tz_name=self.config.tz,
                week_start=self.config.week_start,
            )
            tz = ZoneInfo(self.config.tz)
            day_start_utc = datetime.combine(target_date, time(0, 0), tzinfo=tz).astimezone(timezone.utc)
            day_end_utc = day_start_utc + timedelta(days=1)
            occs = expand_items(
                self.store,
                day_start_utc,
                day_end_utc,
                include_statuses=("SCHEDULED",),
            )
            day_item_ids: set[int] = set()
            for occ in occs:
                day_item_ids.add(occ.item_id)
                dist = abs((occ.raw_start_utc - now_dt).total_seconds())
                if occ.item_id not in proximity_map or dist < proximity_map[occ.item_id]:
                    proximity_map[occ.item_id] = dist
            items = [it for it in items if it.id in day_item_ids]
        else:
            occs = expand_items(
                self.store,
                now_dt - timedelta(days=7),
                now_dt + timedelta(days=30),
                include_statuses=("SCHEDULED",),
            )
            for occ in occs:
                dist = abs((occ.raw_start_utc - now_dt).total_seconds())
                if occ.item_id not in proximity_map or dist < proximity_map[occ.item_id]:
                    proximity_map[occ.item_id] = dist
            for it in items:
                if it.id is not None and it.id not in proximity_map and it.start_utc:
                    proximity_map[it.id] = abs((parse_utc(it.start_utc) - now_dt).total_seconds())

        rem_by_item: Dict[int, List[Reminder]] = {}
        if for_reminder:
            for rem in self._load_active_reminders():
                rem_by_item.setdefault(rem.item_id, []).append(rem)
            items = [it for it in items if it.id in rem_by_item]

        if not items:
            return TargetResolution(status="not_found", item=None, candidates=[], reminder=None)

        keywords_norm = [normalize_vi(k) for k in q.title_keywords if normalize_vi(k)]
        if q.date is not None:
            keywords_norm = [k for k in keywords_norm if k not in _WILDCARD_TARGET_KEYWORDS]
        scored: List[Tuple[Tuple[int, int, int], float, Item]] = []

        if keywords_norm:
            for it in items:
                title_norm = normalize_vi(it.title)
                kw_score = self._keyword_score(title_norm, keywords_norm)
                if kw_score[0] == 0:
                    continue
                prox = proximity_map.get(it.id or -1, float("inf"))
                scored.append((kw_score, prox, it))

            if not scored:
                q_tokens = _distinctive_tokens(" ".join(keywords_norm))
                if q_tokens:
                    for it in items:
                        title_norm = normalize_vi(it.title)
                        t_tokens = _distinctive_tokens(title_norm)
                        overlap = len(q_tokens & t_tokens)
                        min_need = 1 if len(t_tokens) == 1 and len(q_tokens) == 1 else 2
                        if overlap >= min_need:
                            prox = proximity_map.get(it.id or -1, float("inf"))
                            scored.append(((overlap, 0, 0), prox, it))
            if not scored:
                return TargetResolution(status="not_found", item=None, candidates=[], reminder=None)

            # Prefer candidates matching all keywords if any exist
            full_matches = [entry for entry in scored if entry[0][0] == len(keywords_norm)]
            pool = full_matches if full_matches else scored
            # Sort by keyword score desc, proximity asc, id asc
            pool.sort(key=lambda e: (-e[0][0], -e[0][1], -e[0][2], e[1], e[2].id or 0))
            candidates = [entry[2] for entry in pool]
        else:
            items.sort(key=lambda it: (proximity_map.get(it.id or -1, float("inf")), it.id or 0))
            candidates = items

        if len(candidates) == 1:
            chosen = candidates[0]
            chosen_rem = (
                self._pick_best_reminder(rem_by_item.get(chosen.id or -1, []), now_dt)
                if for_reminder
                else None
            )
            self.remember(
                item_id=chosen.id,
                reminder_id=chosen_rem.id if chosen_rem else None,
                now=now_dt,
            )
            return TargetResolution(
                status="found",
                item=chosen,
                candidates=[chosen],
                reminder=chosen_rem,
            )

        return TargetResolution(
            status="needs_clarification",
            item=None,
            candidates=candidates,
            reminder=None,
        )
