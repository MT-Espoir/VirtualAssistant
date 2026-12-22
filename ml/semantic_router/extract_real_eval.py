"""Extract & finalize real-user evaluation queries from ALICE logs/SQLite (`alice.db`, `outcomes.jsonl`).

Two modes:
  1. Extract (default): reads read-only from `data/alice.db` and `logs/outcomes.jsonl`,
     deduplicates queries, infers session-chained `prev_group`, checks leakage against
     `train.jsonl` (`max(raw, stripped) < 0.55`), and writes:
       - `real_eval_labeling.csv` (UTF-8-SIG for Excel manual gold labeling)
       - `real_eval_candidates.jsonl`
       - `extract_summary.json` (counts, overlap drops, per-group gap to 200-sample target)
  2. Finalize (`--finalize-csv <path>`): validates human-reviewed `gold_groups` / `gold_tools` /
     `gold_category` against the real 13-group / 59-tool catalog, enforces cross-split leakage
     guard vs `train.jsonl`, and writes `test_real_human_clean.jsonl`, `test_real_followup.jsonl`,
     and `real_eval_finalize_report.json`.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

ML_DIR = Path(__file__).resolve().parent
REPO_ROOT = ML_DIR.parents[1]
if str(ML_DIR) not in sys.path:
    sys.path.insert(0, str(ML_DIR))

from audit_dataset import (  # noqa: E402
    canonical_key,
    jaccard_sim,
    read_jsonl,
    sha256_file,
    strip_aug_affixes,
    token_set,
    wilson_ci,
)
from catalog_schema import load_real_catalog  # noqa: E402

VALID_CATEGORIES = frozenset({
    "single_intent",
    "multi_intent",
    "general",
    "near_miss",
    "follow_up",
})
JACCARD_LEAK_THRESHOLD = 0.55


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def _parse_json_list(raw: Any) -> List[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if not raw or not isinstance(raw, str):
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(x).strip() for x in parsed if str(x).strip()]
    except Exception:
        pass
    return []


def _parse_delimited(raw: str) -> List[str]:
    parts = [p.strip() for p in re.split(r"[|;,]+", raw or "") if p.strip()]
    seen: Set[str] = set()
    out: List[str] = []
    for p in parts:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def _catalog_maps() -> Tuple[Set[str], Dict[str, str]]:
    groups, tools = load_real_catalog()
    valid_groups = {g["name"] for g in groups}
    tool_to_group = {t["name"]: t["group"] for t in tools}
    return valid_groups, tool_to_group


def _infer_category(groups: Sequence[str], prev_group: str) -> str:
    if prev_group:
        return "follow_up"
    if not groups:
        return "general"
    if len(set(groups)) >= 2:
        return "multi_intent"
    return "single_intent"


def _load_db_records(
    db_path: Path, valid_groups: Set[str], tool_to_group: Dict[str, str]
) -> List[Dict[str, Any]]:
    if not db_path.exists():
        return []
    uri = f"file:{db_path.resolve()}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    try:
        cur = con.cursor()
        rows = cur.execute(
            """
            SELECT id, occurred_at, session_id, result, user_text, tools_json, groups_json, source, payload_json
            FROM interaction_outcomes
            WHERE trim(coalesce(user_text, '')) != ''
            ORDER BY occurred_at ASC, id ASC
            """
        ).fetchall()
    finally:
        con.close()

    records: List[Dict[str, Any]] = []
    session_turns: Counter[str] = Counter()
    session_last_group: Dict[str, str] = {}

    for row_id, occurred_at, session_id, result, user_text, tools_json, groups_json, source, payload_json in rows:
        try:
            payload = json.loads(payload_json) if payload_json else {}
        except Exception:
            payload = {}
        if isinstance(payload, dict) and payload.get("case"):
            continue

        query = _norm_ws(user_text)
        if not query:
            continue

        tools = [t for t in _parse_json_list(tools_json) if t in tool_to_group]
        groups = [g for g in _parse_json_list(groups_json) if g in valid_groups]
        for t in tools:
            g = tool_to_group[t]
            if g not in groups:
                groups.append(g)

        sess = (session_id or "").strip()
        prev_group = ""
        turn_idx = 1
        if sess:
            session_turns[sess] += 1
            turn_idx = session_turns[sess]
            prev_group = session_last_group.get(sess, "")
            if groups:
                session_last_group[sess] = groups[0]

        records.append({
            "raw_id": f"db-{row_id}",
            "source": str(source or "runtime"),
            "priority": 3 if source == "runtime" else 2,
            "occurred_at": str(occurred_at or ""),
            "session_id": sess,
            "turn_index": turn_idx,
            "prev_group": prev_group,
            "result": str(result or ""),
            "query": query,
            "suggested_groups": groups,
            "suggested_tools": tools,
            "suggested_category": _infer_category(groups, prev_group),
        })
    return records


def _load_outcomes_records(
    outcomes_path: Path, valid_groups: Set[str], tool_to_group: Dict[str, str]
) -> List[Dict[str, Any]]:
    if not outcomes_path.exists():
        return []
    records: List[Dict[str, Any]] = []
    for idx, row in enumerate(read_jsonl(outcomes_path), 1):
        if row.get("case"):
            continue
        query = _norm_ws(str(row.get("cau") or row.get("user_text") or ""))
        if not query:
            continue
        tools = [t for t in _parse_json_list(row.get("tool")) if t in tool_to_group]
        groups = [g for g in _parse_json_list(row.get("nhom")) if g in valid_groups]
        for t in tools:
            g = tool_to_group[t]
            if g not in groups:
                groups.append(g)
        records.append({
            "raw_id": f"out-{idx}",
            "source": "outcomes_jsonl",
            "priority": 1,
            "occurred_at": str(row.get("khi") or ""),
            "session_id": str(row.get("phien") or "").strip(),
            "turn_index": 1,
            "prev_group": "",
            "result": str(row.get("ket_qua") or ""),
            "query": query,
            "suggested_groups": groups,
            "suggested_tools": tools,
            "suggested_category": _infer_category(groups, ""),
        })
    return records


def _deduplicate_records(records: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_key: Dict[str, Dict[str, Any]] = {}
    for rec in records:
        key = rec["query"].casefold()
        existing = by_key.get(key)
        if existing is None:
            by_key[key] = rec
            continue
        rec_score = (rec["priority"], 1 if rec["prev_group"] else 0, len(rec["suggested_groups"]))
        old_score = (existing["priority"], 1 if existing["prev_group"] else 0, len(existing["suggested_groups"]))
        if rec_score > old_score:
            by_key[key] = rec
    return list(by_key.values())


class TrainLeakageIndex:
    """Fast cross-split leakage checker reusing audit_dataset canonical & Jaccard logic."""

    def __init__(self, train_jsonl: Path) -> None:
        rows = read_jsonl(train_jsonl) if train_jsonl.exists() else []
        self.entries: List[Tuple[str, str, str, Set[str], Set[str]]] = []
        for idx, r in enumerate(rows):
            rid = str(r.get("id") or f"tr-{idx}")
            q = str(r.get("query") or "")
            k_raw = canonical_key(q)
            k_str = canonical_key(strip_aug_affixes(q))
            self.entries.append((rid, k_raw, k_str, token_set(q), token_set(strip_aug_affixes(q))))

    def check(self, query: str) -> Tuple[bool, float, str, str]:
        """Return (is_overlap, max_jaccard, nearest_train_id, reason)."""
        k_raw = canonical_key(query)
        k_str = canonical_key(strip_aug_affixes(query))
        t_raw = token_set(query)
        t_str = token_set(strip_aug_affixes(query))

        max_j = 0.0
        nearest_id = ""
        exact_hit = False
        for rid, tr_k_raw, tr_k_str, tr_t_raw, tr_t_str in self.entries:
            if (k_raw and k_raw == tr_k_raw) or (k_str and k_str == tr_k_str):
                return True, 1.0, rid, "exact_canonical_overlap"
            j = max(jaccard_sim(t_raw, tr_t_raw), jaccard_sim(t_str, tr_t_str))
            if j > max_j:
                max_j = j
                nearest_id = rid
        if max_j >= JACCARD_LEAK_THRESHOLD:
            return True, round(max_j, 4), nearest_id, f"jaccard>={JACCARD_LEAK_THRESHOLD}"
        return exact_hit, round(max_j, 4), nearest_id, "clean"


def extract_real_candidates(
    db_path: Path,
    outcomes_path: Path,
    train_jsonl: Path,
    out_dir: Path,
) -> Dict[str, Any]:
    valid_groups, tool_to_group = _catalog_maps()
    db_recs = _load_db_records(db_path, valid_groups, tool_to_group)
    out_recs = _load_outcomes_records(outcomes_path, valid_groups, tool_to_group)
    deduped = _deduplicate_records(db_recs + out_recs)
    leak_idx = TrainLeakageIndex(train_jsonl)

    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / "real_eval_labeling.csv"
    jsonl_path = out_dir / "real_eval_candidates.jsonl"
    summary_path = out_dir / "extract_summary.json"

    csv_fields = [
        "id", "keep", "source", "occurred_at", "session_id", "turn_index", "prev_group",
        "query", "suggested_groups", "suggested_tools", "suggested_category",
        "gold_groups", "gold_tools", "gold_category",
        "max_jaccard_vs_train", "nearest_train_id", "notes",
    ]

    candidates: List[Dict[str, Any]] = []
    overlap_drops: List[Dict[str, Any]] = []
    group_counts: Counter[str] = Counter()
    category_counts: Counter[str] = Counter()

    with csv_path.open("w", encoding="utf-8-sig", newline="") as f_csv:
        writer = csv.DictWriter(f_csv, fieldnames=csv_fields)
        writer.writeheader()

        for seq, rec in enumerate(deduped, 1):
            qid = f"real-{seq:04d}"
            is_ov, max_j, near_id, reason = leak_idx.check(rec["query"])
            keep = "drop_overlap" if is_ov else "yes"

            writer.writerow({
                "id": qid,
                "keep": keep,
                "source": rec["source"],
                "occurred_at": rec["occurred_at"],
                "session_id": rec["session_id"],
                "turn_index": rec["turn_index"],
                "prev_group": rec["prev_group"],
                "query": rec["query"],
                "suggested_groups": "|".join(rec["suggested_groups"]),
                "suggested_tools": "|".join(rec["suggested_tools"]),
                "suggested_category": rec["suggested_category"],
                "gold_groups": "",
                "gold_tools": "",
                "gold_category": "",
                "max_jaccard_vs_train": f"{max_j:.4f}",
                "nearest_train_id": near_id,
                "notes": reason if is_ov else "",
            })

            if is_ov:
                overlap_drops.append({"id": qid, "nearest_train_id": near_id, "jaccard": max_j, "reason": reason})
                continue

            for g in rec["suggested_groups"] or ["general"]:
                group_counts[g] += 1
            category_counts[rec["suggested_category"]] += 1

            row_obj: Dict[str, Any] = {
                "id": qid,
                "query": rec["query"],
                "positive_groups": rec["suggested_groups"],
                "positive_tools": rec["suggested_tools"],
                "hard_negative_groups": [],
                "category": rec["suggested_category"],
                "split": "real_eval_candidate",
                "dataset_version": "v2_real_candidate",
                "synthetic": False,
                "author": "human_log",
                "labels_verified": False,
            }
            if rec["prev_group"]:
                row_obj["prev_group"] = rec["prev_group"]
            candidates.append(row_obj)

    with jsonl_path.open("w", encoding="utf-8") as f_jl:
        for row in candidates:
            f_jl.write(json.dumps(row, ensure_ascii=False) + "\n")

    min_per_group = 10
    gap_to_target = {
        g: max(0, min_per_group - group_counts.get(g, 0))
        for g in sorted(valid_groups)
    }
    summary = {
        "raw_db_records": len(db_recs),
        "raw_outcomes_records": len(out_recs),
        "deduped_unique_queries": len(deduped),
        "dropped_train_overlap_count": len(overlap_drops),
        "dropped_train_overlap": overlap_drops,
        "clean_candidates_count": len(candidates),
        "suggested_category_counts": dict(category_counts),
        "suggested_group_counts": {g: group_counts.get(g, 0) for g in sorted(valid_groups | {"general"})},
        "target_min_per_group_10_gaps": gap_to_target,
        "outputs": {
            "labeling_csv": str(csv_path),
            "candidates_jsonl": str(jsonl_path),
        },
        "note": "suggested_* come from historical runtime LLM calls and MUST be manually reviewed into gold_* before finalizing.",
    }
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def finalize_labeled_csv(
    csv_path: Path,
    train_jsonl: Path,
    out_dir: Path,
    accept_suggested: bool = False,
) -> Dict[str, Any]:
    valid_groups, tool_to_group = _catalog_maps()
    leak_idx = TrainLeakageIndex(train_jsonl)
    out_dir.mkdir(parents=True, exist_ok=True)

    clean_rows: List[Dict[str, Any]] = []
    followup_rows: List[Dict[str, Any]] = []
    dropped_rows: List[Dict[str, Any]] = []
    unreviewed_ids: List[str] = []
    validation_errors: List[str] = []

    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for idx, raw in enumerate(reader, 1):
            qid = (raw.get("id") or f"real-extra-{idx:04d}").strip()
            keep_flag = (raw.get("keep") or "yes").strip().lower()
            if keep_flag.startswith("drop") or keep_flag in {"no", "n", "false", "0", "skip"}:
                dropped_rows.append({"id": qid, "reason": f"keep={keep_flag}"})
                continue

            query = _norm_ws(raw.get("query") or "")
            if not query:
                dropped_rows.append({"id": qid, "reason": "empty_query"})
                continue

            prev_group = (raw.get("prev_group") or "").strip()
            if prev_group and prev_group not in valid_groups:
                validation_errors.append(f"{qid}: invalid prev_group '{prev_group}'")
                continue

            raw_cat = (raw.get("gold_category") or "").strip()
            raw_groups = (raw.get("gold_groups") or "").strip()
            raw_tools = (raw.get("gold_tools") or "").strip()

            if not raw_cat and not raw_groups:
                if not accept_suggested:
                    unreviewed_ids.append(qid)
                    continue
                groups = _parse_delimited(raw.get("suggested_groups") or "")
                tools = _parse_delimited(raw.get("suggested_tools") or "")
                cat = (raw.get("suggested_category") or "").strip() or _infer_category(groups, prev_group)
            else:
                groups = _parse_delimited(raw_groups)
                tools = _parse_delimited(raw_tools)
                cat = raw_cat or _infer_category(groups, prev_group)

            if cat not in VALID_CATEGORIES:
                validation_errors.append(f"{qid}: invalid category '{cat}'")
                continue
            bad_groups = [g for g in groups if g not in valid_groups]
            if bad_groups:
                validation_errors.append(f"{qid}: unknown groups {bad_groups}")
                continue
            bad_tools = [t for t in tools if t not in tool_to_group]
            if bad_tools:
                validation_errors.append(f"{qid}: unknown tools {bad_tools}")
                continue
            row_invalid = False
            for t in tools:
                if tool_to_group[t] not in groups:
                    validation_errors.append(f"{qid}: tool '{t}' belongs to '{tool_to_group[t]}' not in {groups}")
                    row_invalid = True
                    break
            if row_invalid:
                continue

            is_ov, max_j, near_id, reason = leak_idx.check(query)
            if is_ov:
                dropped_rows.append({"id": qid, "reason": reason, "nearest_train_id": near_id, "jaccard": max_j})
                continue

            target_split = "test_real_followup" if prev_group else "test_real_human_clean"
            obj: Dict[str, Any] = {
                "id": qid,
                "query": query,
                "positive_groups": groups,
                "positive_tools": tools,
                "hard_negative_groups": [],
                "category": cat,
                "split": target_split,
                "dataset_version": "v2_real",
                "synthetic": False,
                "author": "human_verified",
            }
            if prev_group:
                obj["prev_group"] = prev_group
                followup_rows.append(obj)
            else:
                clean_rows.append(obj)

    if unreviewed_ids:
        raise ValueError(
            f"{len(unreviewed_ids)} rows have empty gold_category/gold_groups (e.g. {unreviewed_ids[:5]}). "
            "Fill gold_* columns first or pass --accept-suggested explicitly."
        )
    if validation_errors:
        raise ValueError("Label validation failed:\n  " + "\n  ".join(validation_errors[:20]))

    clean_path = out_dir / "test_real_human_clean.jsonl"
    fu_path = out_dir / "test_real_followup.jsonl"
    report_path = out_dir / "real_eval_finalize_report.json"

    for p, rows in ((clean_path, clean_rows), (fu_path, followup_rows)):
        with p.open("w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

    n_clean = len(clean_rows)
    _, ci90_lo, ci90_hi = wilson_ci(round(0.90 * n_clean), n_clean) if n_clean else (0.0, 0.0, 0.0)
    report = {
        "clean_count": n_clean,
        "followup_count": len(followup_rows),
        "dropped_count": len(dropped_rows),
        "dropped_rows": dropped_rows,
        "clean_category_counts": dict(Counter(r["category"] for r in clean_rows)),
        "clean_group_counts": dict(Counter(g for r in clean_rows for g in (r["positive_groups"] or ["general"]))),
        "followup_group_counts": dict(Counter(g for r in followup_rows for g in (r["positive_groups"] or ["general"]))),
        "wilson_95_ci_at_90pct_clean": [ci90_lo, ci90_hi],
        "sha256": {
            "test_real_human_clean": sha256_file(clean_path),
            "test_real_followup": sha256_file(fu_path),
        },
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Extract and finalize real-user ALICE evaluation queries.")
    parser.add_argument("--db", type=Path, default=REPO_ROOT / "data" / "alice.db")
    parser.add_argument("--outcomes-jsonl", type=Path, default=REPO_ROOT / "logs" / "outcomes.jsonl")
    parser.add_argument("--train-jsonl", type=Path, default=REPO_ROOT / "data" / "semantic_router_v2" / "train.jsonl")
    parser.add_argument("--out-dir", type=Path, default=REPO_ROOT / "data" / "semantic_router_v2" / "real_eval")
    parser.add_argument("--finalize-csv", type=Path, default=None, help="Finalize a human-labeled CSV into clean eval JSONLs.")
    parser.add_argument("--accept-suggested", action="store_true", help="Allow suggested_* fallback when gold_* is blank.")
    args = parser.parse_args(argv)

    if args.finalize_csv is not None:
        report = finalize_labeled_csv(
            csv_path=args.finalize_csv,
            train_jsonl=args.train_jsonl,
            out_dir=args.out_dir,
            accept_suggested=args.accept_suggested,
        )
        print(json.dumps({k: v for k, v in report.items() if k != "dropped_rows"}, ensure_ascii=False, indent=2))
        return 0

    summary = extract_real_candidates(
        db_path=args.db,
        outcomes_path=args.outcomes_jsonl,
        train_jsonl=args.train_jsonl,
        out_dir=args.out_dir,
    )
    print(json.dumps({k: v for k, v in summary.items() if k != "dropped_train_overlap"}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
