"""Firewall-safe ingestion & guard for Critic's independent `test_v2_draft.jsonl` (Section 2.2 & 2.3).

STRICT DATA FIREWALL INVARIANTS:
1. NEVER prints, logs, includes in exception messages, or exports ANY `query` text string
   from `test_v2_draft.jsonl`, `test_v2_synth_diag.jsonl`, or `test_followup_diag.jsonl`.
2. NEVER modifies a single character of Critic's query text.
3. Only drops rows that violate schema/label validity, internal exact/Jaccard dedup,
   or cross-eval guard (`exact` or `max(jaccard_raw, jaccard_stripped) >= 0.55`) against
   frozen v1 eval splits, logging ONLY `(id, category, reason, matched_split, matched_id, score)`.
4. Routes follow-up rows (`prev_group` present or `category == 'follow_up'`) to
   `test_followup_diag` and all other diagnostic rows to `test_v2_synth_diag` (Section 2.3).
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CRITIC_DRAFT = REPO_ROOT / "review" / "tmp_critic" / "test_v2_draft.jsonl"
DEFAULT_V2_DIR = REPO_ROOT / "data" / "semantic_router_v2"


def _safe_load_raw_jsonl(path: Path) -> List[Dict[str, Any]]:
    """Parse JSONL without ever echoing line contents in tracebacks or exceptions."""
    rows: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for line_no, raw in enumerate(f, 1):
            s = raw.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except Exception:
                raise ValueError(f"Malformed JSON object in {path.name} at line {line_no}") from None
            if not isinstance(obj, dict):
                raise ValueError(f"Non-dict JSON entry in {path.name} at line {line_no}")
            rows.append(obj)
    return rows


def ingest_critic_test_v2(
    *,
    eval_v1_splits: Dict[str, Sequence[Dict[str, Any]]],
    valid_group_names: Set[str],
    tool_to_group: Dict[str, str],
    canonical_key_fn: Callable[[str], str],
    strip_aug_fn: Callable[[str], str],
    max_pair_jaccard_fn: Callable[[str, str], Tuple[float, float, float]],
    jaccard_threshold: float = 0.55,
    draft_path: Optional[Path] = None,
    fallback_v2_dir: Optional[Path] = None,
) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, Any]]:
    """Ingest `test_v2_draft.jsonl` into (`test_v2_synth_diag`, `test_followup_diag`) + safe report."""
    src_draft = Path(draft_path) if draft_path is not None else DEFAULT_CRITIC_DRAFT
    fb_dir = Path(fallback_v2_dir) if fallback_v2_dir is not None else DEFAULT_V2_DIR

    raw_rows: List[Dict[str, Any]] = []
    source_kind = "none"
    if src_draft.exists():
        raw_rows = _safe_load_raw_jsonl(src_draft)
        source_kind = "critic_draft_jsonl"
    elif (fb_dir / "test_v2_synth_diag.jsonl").exists() or (fb_dir / "test_followup_diag.jsonl").exists():
        if (fb_dir / "test_v2_synth_diag.jsonl").exists():
            raw_rows.extend(_safe_load_raw_jsonl(fb_dir / "test_v2_synth_diag.jsonl"))
        if (fb_dir / "test_followup_diag.jsonl").exists():
            raw_rows.extend(_safe_load_raw_jsonl(fb_dir / "test_followup_diag.jsonl"))
        source_kind = "existing_v2_diag_jsonl"
    else:
        return {}, {"source": "missing", "input_count": 0, "kept_synth_diag": 0, "kept_followup_diag": 0, "dropped": []}

    # Index frozen v1 eval splits for label-conflict & cross-eval Jaccard guard
    v1_index: List[Tuple[str, str, str, str, Tuple[str, ...], str]] = []
    for sname, srows in eval_v1_splits.items():
        for r in srows:
            rq = r["query"]
            v1_index.append((
                sname,
                str(r.get("id", "")),
                canonical_key_fn(rq),
                canonical_key_fn(strip_aug_fn(rq)),
                tuple(sorted(r.get("positive_groups", []))),
                rq,
            ))

    synth_diag: List[Dict[str, Any]] = []
    followup_diag: List[Dict[str, Any]] = []
    dropped_log: List[Dict[str, Any]] = []
    seen_v2_records: List[Tuple[str, str, str, str]] = []  # (split_target, id, ck_raw, query_ref)

    for idx, item in enumerate(raw_rows, 1):
        rid = str(item.get("id") or f"tv2-{idx:04d}")
        cat = str(item.get("category") or "unknown")
        # Preserve Critic's exact string untouched (accept 'query' or 'text' field key)
        raw_q = item.get("query") if "query" in item else item.get("text")
        if not isinstance(raw_q, str):
            dropped_log.append({"id": rid, "category": cat, "reason": "missing_query_field"})
            continue

        pos_g = item.get("positive_groups")
        if pos_g is None:
            pos_g = []
        if not isinstance(pos_g, list) or any(g not in valid_group_names for g in pos_g):
            dropped_log.append({"id": rid, "category": cat, "reason": "invalid_positive_groups", "groups": pos_g})
            continue

        pos_t = item.get("positive_tools")
        if pos_t is None:
            pos_t = []
        if not isinstance(pos_t, list) or any(t not in tool_to_group for t in pos_t):
            dropped_log.append({"id": rid, "category": cat, "reason": "invalid_positive_tools", "tools": pos_t})
            continue

        # Tool-group consistency check
        if any(tool_to_group[t] not in pos_g for t in pos_t):
            dropped_log.append({"id": rid, "category": cat, "reason": "tool_group_mismatch"})
            continue

        prev_group = item.get("prev_group")
        is_followup = bool(prev_group) or ("follow" in cat.lower())
        if is_followup:
            if not prev_group or prev_group not in valid_group_names:
                dropped_log.append({"id": rid, "category": cat, "reason": "invalid_or_missing_prev_group"})
                continue
        target_split = "test_followup_diag" if is_followup else "test_v2_synth_diag"

        ck_raw = canonical_key_fn(raw_q)
        ck_str = canonical_key_fn(strip_aug_fn(raw_q))

        # Note: general_short / general_asr_broken may legitimately have empty canonical_key (e.g. punctuation/symbol ASR)
        # Only check exact/Jaccard collisions when ck_raw is non-empty; for empty ck_raw check raw string exact dup.
        dup_hit: Optional[Dict[str, Any]] = None
        for prev_split, prev_id, prev_ck, prev_q in seen_v2_records:
            if (ck_raw and ck_raw == prev_ck) or (not ck_raw and raw_q.strip() == prev_q.strip()):
                dup_hit = {
                    "id": rid,
                    "category": cat,
                    "target_split": target_split,
                    "reason": "v2_internal_exact_duplicate",
                    "matched_split": prev_split,
                    "matched_id": prev_id,
                    "score": 1.0,
                }
                break
            if prev_split != target_split and ck_raw:
                mj, jr, js = max_pair_jaccard_fn(raw_q, prev_q)
                if mj >= jaccard_threshold:
                    dup_hit = {
                        "id": rid,
                        "category": cat,
                        "target_split": target_split,
                        "reason": "v2_cross_diag_jaccard_ge_0.55",
                        "matched_split": prev_split,
                        "matched_id": prev_id,
                        "score": round(mj, 4),
                    }
                    break
        if dup_hit is not None:
            dropped_log.append(dup_hit)
            continue

        # Check exact / label conflict / Jaccard >= 0.55 against frozen v1 eval splits
        v1_hit: Optional[Dict[str, Any]] = None
        if ck_raw:
            pg_tuple = tuple(sorted(pos_g))
            for v1_s, v1_id, v1_ck_r, v1_ck_s, v1_pg, v1_q in v1_index:
                if ck_raw == v1_ck_r or (ck_str and ck_str == v1_ck_s):
                    reason = "v1_eval_label_conflict" if pg_tuple != v1_pg else "v1_eval_exact_overlap"
                    v1_hit = {
                        "id": rid,
                        "category": cat,
                        "target_split": target_split,
                        "reason": reason,
                        "matched_split": v1_s,
                        "matched_id": v1_id,
                        "score": 1.0,
                    }
                    break
                mj, jr, js = max_pair_jaccard_fn(raw_q, v1_q)
                if mj >= jaccard_threshold:
                    v1_hit = {
                        "id": rid,
                        "category": cat,
                        "target_split": target_split,
                        "reason": "v1_eval_jaccard_ge_0.55",
                        "matched_split": v1_s,
                        "matched_id": v1_id,
                        "score": round(mj, 4),
                        "jaccard_raw": round(jr, 4),
                        "jaccard_stripped": round(js, 4),
                    }
                    break
        if v1_hit is not None:
            dropped_log.append(v1_hit)
            continue

        clean_entry: Dict[str, Any] = {
            "id": rid,
            "query": raw_q,  # UNTOUCHED character-for-character
            "positive_groups": list(pos_g),
            "positive_tools": list(pos_t),
            "hard_negative_groups": [
                g for g in (item.get("hard_negative_groups") or [])
                if g in valid_group_names and g not in pos_g
            ],
            "category": cat,
            "split": target_split,
            "dataset_version": "v2",
            "synthetic": True,
            "author": str(item.get("author") or "critic"),
        }
        if "hard_negative_tools" in item and isinstance(item["hard_negative_tools"], list):
            clean_entry["hard_negative_tools"] = [
                t for t in item["hard_negative_tools"]
                if t in tool_to_group and t not in pos_t
            ]
        if is_followup:
            clean_entry["prev_group"] = str(prev_group)
            followup_diag.append(clean_entry)
        else:
            synth_diag.append(clean_entry)

        seen_v2_records.append((target_split, rid, ck_raw, raw_q))

    cat_synth = dict(sorted(Counter(r["category"] for r in synth_diag).items()))
    cat_follow = dict(sorted(Counter(r["category"] for r in followup_diag).items()))
    drop_reasons = dict(sorted(Counter(d["reason"] for d in dropped_log).items()))

    report: Dict[str, Any] = {
        "source": source_kind,
        "input_count": len(raw_rows),
        "kept_synth_diag": len(synth_diag),
        "kept_followup_diag": len(followup_diag),
        "kept_total": len(synth_diag) + len(followup_diag),
        "dropped_count": len(dropped_log),
        "dropped_by_reason": drop_reasons,
        "dropped_entries": dropped_log,
        "synth_diag_categories": cat_synth,
        "followup_diag_categories": cat_follow,
    }
    splits_out: Dict[str, List[Dict[str, Any]]] = {}
    if synth_diag:
        splits_out["test_v2_synth_diag"] = synth_diag
    if followup_diag:
        splits_out["test_followup_diag"] = followup_diag
    return splits_out, report
