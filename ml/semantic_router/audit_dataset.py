"""Production & CI Dataset Audit CLI for ALICE `SemanticIndexedTools` (`ml/semantic_router/audit_dataset.py`).

Checks (Section 7.3 & 0.6 / 0.6b / 2.1 / 2.2 / 2.3):
  1. Pairwise cross-split exact overlap & token Jaccard:
     - Raw, augmentation-stripped, and combined `max(raw, stripped)` (< 0.55, plus >=0.40..0.55 buckets).
     - Automatically classifies frozen v1 test-vs-test collisions as `NOT MET (bị khoá bởi 2.1)`.
  2. Embedding near-duplicate check:
     - Uses local ONNX encoder if `--encoder-path` is given and runnable (`MET` / `NOT MET`).
     - Otherwise fits pure-NumPy TF-IDF (word + bigram + char 3-gram) strictly on `train` (no test IDF leak)
       and reports `NOT MET (fallback)` per Rule 0.6.
  3. Holdout contamination:
     - Checks `train_holdout_unseen.jsonl` AND all Leave-Group-Out folds in `folds/fold*/train_holdout.jsonl`
       for positive_groups, hard_negative_groups, positive_tools, and holdout domain vocabulary (`0` leaks).
  4. Schema 2.3 & 3-way version breakdown (`v1_only`, `v2_added`, `combined`), tool coverage (>=5 across 59 real tools),
     and `general` diversity / ratio per split + `test_followup_diag` isolation (`prev_group` only in follow-up diag).
  5. Wilson 95% confidence intervals (with explicit non-i.i.d. warning) + minimum `n` for +-3pp half-width,
     using `R@tool_top_k` (`R@8`) for 200-tool scaling.
  6. Label conflicts across splits (raw & stripped canonical keys).
  7. Optional `--repro-check`: two isolated `build_all()` runs compared by SHA-256 against each other and `--data-dir`.

STRICT DATA FIREWALL (Rule 2.2):
  Never prints, logs, asserts with, or writes ANY raw `query`/`text` string from any split
  into stdout, tracebacks, or JSON output (only IDs, labels, counts, hashes, and similarity scores).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import numpy as np

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
if str(REPO_ROOT / "ml" / "semantic_router") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "ml" / "semantic_router"))

DEFAULT_SPLITS = [
    "train",
    "train_holdout_unseen",
    "val",
    "test_seen",
    "test_unseen_features",
    "evals_cases",
    "test_scale_200",
    "test_v2_synth_diag",
    "test_followup_diag",
]

FROZEN_V1_TEST_SPLITS = frozenset({
    "test_seen",
    "test_unseen_features",
    "evals_cases",
    "test_scale_200",
})

HOLDOUT_VOCAB: Dict[str, Tuple[str, ...]] = {
    "iot": (
        "mqtt", "may lanh", "dieu hoa", "inverter", "cam bien", "nha thong minh",
        "iot", "nhiet do phong", "do am trong phong", "am ke", "smart home",
        "get_room_environment", "control_room_ac", "configure_climate_automation",
    ),
    "camera": (
        "webcam", "camera", "ong kinh", "ghi hinh", "khuon mat", "thi giac",
        "cu chi", "quay hinh", "bieu cam", "turn_off_webcam",
    ),
    "activity": (
        "activity", "thoi luong", "thoi quen", "dot thoi gian", "screen time",
        "hieu suat tap trung", "thong ke dung app", "dung ung dung",
        "su dung ung dung", "lich su hoat dong", "activity_insights",
    ),
}

JACCARD_BUCKETS = (0.40, 0.45, 0.50, 0.55)
COSINE_BUCKETS = (0.70, 0.75, 0.80, 0.85, 0.90)

_AUG_PREFIXES = (
    "trợ lý ơi,", "trợ lý ơi", "tro ly oi,", "tro ly oi",
    "alice ơi", "alice oi", "cho mình", "cho minh",
    "giúp tôi", "giup toi", "ờ ờ", "o o",
    "ừm", "um", "này", "nay", "à", "ờ", "ơ",
)
_AUG_SUFFIXES = (
    "giúp mình nha", "giup minh nha", "giúp tôi", "giup toi",
    "nhé", "nhe", "nha", "với", "voi", "đi",
)

ALLOWED_ROW_KEYS = frozenset({
    "id", "query", "positive_groups", "positive_tools", "hard_negative_groups",
    "mined_lexical_hard_negative_groups", "hard_negative_tools", "category",
    "split", "dataset_version", "synthetic", "author", "prev_group", "is_real_tool",
})


def strip_aug_affixes(text: str) -> str:
    """Strip train-only prefix/suffix augmentations symmetrically so Jaccard guard cannot be evaded."""
    t = re.sub(r"[,.?!:;…]+$", "", (text or "").strip().lower()).strip()
    changed = True
    while changed:
        changed = False
        for p in _AUG_PREFIXES:
            if t.startswith(p + " ") or t.startswith(p + ","):
                t = t[len(p):].lstrip(" ,.?!:;…").strip()
                changed = True
                break
        for s in _AUG_SUFFIXES:
            if t.endswith(" " + s):
                t = t[:-len(s)].rstrip(" ,.?!:;…").strip()
                changed = True
                break
    return t


def strip_accents(text: str) -> str:
    text = (text or "").replace("đ", "d").replace("Đ", "D")
    nfkd = unicodedata.normalize("NFD", text)
    return "".join(ch for ch in nfkd if unicodedata.category(ch) != "Mn")


def canonical_key(text: str) -> str:
    low = strip_accents((text or "").lower())
    low = re.sub(r"[^a-z0-9\s]", " ", low)
    return re.sub(r"\s+", " ", low).strip()


def token_set(text: str) -> Set[str]:
    k = canonical_key(text)
    return set(k.split()) if k else set()


def jaccard_sim(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def read_jsonl(path: Path) -> List[Dict[str, Any]]:
    """Firewall-safe JSONL reader: never includes raw line text in exception messages."""
    rows: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for line_no, line in enumerate(f, 1):
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except Exception:
                raise ValueError(f"Malformed JSON in {path.name} at line {line_no}") from None
            rows.append(obj)
    return rows


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class PureNumpyTfidfEncoder:
    """Pure-NumPy word + bigram + char 3-gram TF-IDF encoder (fallback when no local ONNX model)."""

    def __init__(self) -> None:
        self._vocab: Dict[str, int] = {}
        self._idf: Optional[np.ndarray] = None

    @staticmethod
    def _tokens(text: str) -> List[str]:
        norm = canonical_key(text)
        words = norm.split()
        feats = list(words)
        feats.extend(f"{words[i]}_{words[i+1]}" for i in range(len(words) - 1))
        padded = f" {norm} "
        feats.extend(f"c:{padded[i:i+3]}" for i in range(max(0, len(padded) - 2)))
        return feats

    def fit(self, corpus: Sequence[str]) -> "PureNumpyTfidfEncoder":
        df: Counter[str] = Counter()
        for doc in corpus:
            for tok in set(self._tokens(doc)):
                df[tok] += 1
        keys = sorted(df.keys())
        self._vocab = {k: i for i, k in enumerate(keys)}
        n_docs = max(1, len(corpus))
        self._idf = np.array(
            [math.log((1.0 + n_docs) / (1.0 + df[k])) + 1.0 for k in keys],
            dtype=np.float32,
        )
        return self

    def encode(self, texts: Sequence[str]) -> np.ndarray:
        assert self._idf is not None
        mat = np.zeros((len(texts), len(self._vocab)), dtype=np.float32)
        for i, txt in enumerate(texts):
            counts = Counter(self._tokens(txt))
            for tok, cnt in counts.items():
                col = self._vocab.get(tok)
                if col is not None:
                    mat[i, col] = (1.0 + math.log(cnt)) * self._idf[col]
        norms = np.clip(np.linalg.norm(mat, axis=1, keepdims=True), a_min=1e-12, a_max=None)
        return mat / norms


def wilson_ci(k: int, n: int, z: float = 1.959963984540054) -> Tuple[float, float, float]:
    if n <= 0:
        return (0.0, 0.0, 0.0)
    p = k / n
    denom = 1.0 + (z * z) / n
    center = (p + (z * z) / (2.0 * n)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * n)) / n)) / denom
    return (round(p, 4), round(max(0.0, center - half), 4), round(min(1.0, center + half), 4))


def min_n_for_halfwidth(p: float, target_halfwidth: float = 0.03, z: float = 1.959963984540054) -> int:
    for n in range(10, 50000):
        k = round(p * n)
        _, lo, hi = wilson_ci(k, n, z=z)
        if (hi - lo) / 2.0 <= target_halfwidth:
            return n
    return 50000


def audit_jaccard_all(splits: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    """Compute raw, stripped, and max(raw, stripped) Jaccard across all split pairs."""
    names = list(splits.keys())
    toks_raw = {s: [token_set(r["query"]) for r in rows] for s, rows in splits.items()}
    toks_str = {s: [token_set(strip_aug_affixes(r["query"])) for r in rows] for s, rows in splits.items()}
    keys_raw = {s: [canonical_key(r["query"]) for r in rows] for s, rows in splits.items()}
    keys_str = {s: [canonical_key(strip_aug_affixes(r["query"])) for r in rows] for s, rows in splits.items()}

    pair_results: Dict[str, Any] = {}
    clean_violations: List[Dict[str, Any]] = []
    locked_v1_violations: List[Dict[str, Any]] = []

    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            sa, sb = names[i], names[j]
            if {sa, sb} == {"train", "train_holdout_unseen"}:
                continue

            set_ka = {k for k in keys_raw[sa] if k}
            set_kb = {k for k in keys_raw[sb] if k}
            set_ka_s = {k for k in keys_str[sa] if k}
            set_kb_s = {k for k in keys_str[sb] if k}
            exact_raw = len(set_ka & set_kb)
            exact_str = len(set_ka_s & set_kb_s)
            exact = max(exact_raw, exact_str)

            ra_list, rb_list = toks_raw[sa], toks_raw[sb]
            sa_list, sb_list = toks_str[sa], toks_str[sb]

            max_raw = 0.0
            max_str = 0.0
            max_comb = 0.0
            row_max_a = [0.0] * len(ra_list)
            row_max_b = [0.0] * len(rb_list)
            top_pairs: List[Tuple[float, float, float, str, str]] = []

            for ia in range(len(ra_list)):
                ta_r, ta_s = ra_list[ia], sa_list[ia]
                for ib in range(len(rb_list)):
                    jr = jaccard_sim(ta_r, rb_list[ib])
                    js = jaccard_sim(ta_s, sb_list[ib])
                    mc = jr if jr >= js else js
                    if jr > max_raw:
                        max_raw = jr
                    if js > max_str:
                        max_str = js
                    if mc > max_comb:
                        max_comb = mc
                    if mc > row_max_a[ia]:
                        row_max_a[ia] = mc
                    if mc > row_max_b[ib]:
                        row_max_b[ib] = mc
                    if mc >= 0.50:
                        top_pairs.append((
                            round(mc, 4),
                            round(jr, 4),
                            round(js, 4),
                            str(splits[sa][ia].get("id", ia)),
                            str(splits[sb][ib].get("id", ib)),
                        ))

            top_pairs.sort(key=lambda x: -x[0])
            counts_a = {f">={t:.2f}": sum(1 for v in row_max_a if v >= t) for t in JACCARD_BUCKETS}
            counts_b = {f">={t:.2f}": sum(1 for v in row_max_b if v >= t) for t in JACCARD_BUCKETS}

            is_frozen_pair = (sa in FROZEN_V1_TEST_SPLITS and sb in FROZEN_V1_TEST_SPLITS)
            violated = (exact > 0 or max_comb >= 0.55)
            if not violated:
                pair_status = "MET"
            elif is_frozen_pair:
                pair_status = "NOT MET (bị khoá bởi 2.1)"
                for mc, jr, js, ida, idb in top_pairs:
                    if mc >= 0.55:
                        locked_v1_violations.append({
                            "pair": f"{sa}__vs__{sb}",
                            "id_a": ida,
                            "id_b": idb,
                            "max_jaccard": mc,
                            "jaccard_raw": jr,
                            "jaccard_stripped": js,
                            "status": "NOT MET (bị khoá bởi 2.1)",
                        })
            else:
                pair_status = "NOT MET"
                clean_violations.append({
                    "pair": f"{sa}__vs__{sb}",
                    "exact": exact,
                    "max_jaccard": round(max_comb, 4),
                })

            pair_results[f"{sa}__vs__{sb}"] = {
                "status": pair_status,
                "exact_overlap": exact,
                "max_jaccard_combined": round(max_comb, 4),
                "max_jaccard_raw": round(max_raw, 4),
                "max_jaccard_stripped": round(max_str, 4),
                f"{sa}_rows_ge": counts_a,
                f"{sb}_rows_ge": counts_b,
                "top_pairs_ge_0.50_ids": [
                    {"max_j": mc, "raw_j": jr, "strip_j": js, sa: ida, sb: idb}
                    for mc, jr, js, ida, idb in top_pairs[:8]
                ],
            }

    return {
        "modifiable_splits_status": "MET" if not clean_violations else "NOT MET",
        "frozen_v1_pairs_status": "NOT MET (bị khoá bởi 2.1)" if locked_v1_violations else "MET",
        "modifiable_violations": clean_violations,
        "frozen_v1_locked_violations": locked_v1_violations,
        "pairs": pair_results,
    }


def audit_embeddings(
    splits: Dict[str, List[Dict[str, Any]]],
    encoder_path: Optional[Path] = None,
) -> Dict[str, Any]:
    mode = "NOT MET (fallback)"
    encoder_desc = "PureNumpyTfidfEncoder (fit strictly on train; word + bigram + char 3-gram cosine)"
    embs: Dict[str, np.ndarray] = {}

    if encoder_path is not None and encoder_path.exists():
        try:
            from agent.semantic_encoder import OnnxBiEncoder
            enc = OnnxBiEncoder.from_dir(encoder_path)
            mode = "LOCAL_ONNX"
            encoder_desc = f"OnnxBiEncoder({encoder_path}, backbone={enc.backbone})"
            for s, rows in splits.items():
                embs[s] = enc.encode_queries([r["query"] for r in rows]) if rows else np.zeros((0, 1), dtype=np.float32)
        except Exception as exc:
            encoder_desc = f"{encoder_desc} [ONNX load failed: {type(exc).__name__}]"

    if not embs:
        fit_texts = [r["query"] for r in splits.get("train", [])]
        if not fit_texts:
            fit_texts = [r["query"] for rows in splits.values() for r in rows]
        tfidf = PureNumpyTfidfEncoder().fit(fit_texts)
        for s, rows in splits.items():
            embs[s] = tfidf.encode([r["query"] for r in rows]) if rows else np.zeros((0, 1), dtype=np.float32)

    names = list(splits.keys())
    pairs: Dict[str, Any] = {}
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            sa, sb = names[i], names[j]
            if {sa, sb} == {"train", "train_holdout_unseen"}:
                continue
            ea, eb = embs[sa], embs[sb]
            if ea.size == 0 or eb.size == 0:
                continue
            sim_mat = ea @ eb.T
            max_sim = float(np.max(sim_mat))
            row_max_a = np.max(sim_mat, axis=1)
            row_max_b = np.max(sim_mat, axis=0)
            pairs[f"{sa}__vs__{sb}"] = {
                "max_cosine": round(max_sim, 4),
                f"{sa}_rows_ge": {f">={t:.2f}": int(np.sum(row_max_a >= t)) for t in COSINE_BUCKETS},
                f"{sb}_rows_ge": {f">={t:.2f}": int(np.sum(row_max_b >= t)) for t in COSINE_BUCKETS},
            }

    return {
        "status": mode,
        "encoder": encoder_desc,
        "pairs": pairs,
    }


def _check_holdout_rows(
    rows: Sequence[Dict[str, Any]],
    holdout_groups: Sequence[str],
    lexicon: Dict[str, Tuple[str, ...]],
) -> Dict[str, Any]:
    h_set = set(holdout_groups)
    contaminated_general: List[Dict[str, Any]] = []
    contaminated_other: List[Dict[str, Any]] = []

    for r in rows:
        pg_hit = sorted(set(r.get("positive_groups", [])) & h_set)
        hng_hit = sorted(set(r.get("hard_negative_groups", [])) & h_set)
        norm = canonical_key(r["query"])
        vocab_hits: Dict[str, List[str]] = {}
        for dom in sorted(h_set):
            kws = lexicon.get(dom, ())
            matched = [kw for kw in kws if re.search(rf"\b{re.escape(canonical_key(kw))}\b", norm)]
            if matched:
                vocab_hits[dom] = matched

        if pg_hit or hng_hit or (not r.get("positive_groups") and vocab_hits):
            entry = {
                "id": r.get("id"),
                "category": r.get("category"),
                "pg_hit": pg_hit,
                "hng_hit": hng_hit,
                "vocab_hits": vocab_hits,
            }
            if not r.get("positive_groups"):
                contaminated_general.append(entry)
            else:
                contaminated_other.append(entry)

    return {
        "n_rows": len(rows),
        "holdout_groups": list(holdout_groups),
        "contaminated_general_count": len(contaminated_general),
        "contaminated_non_general_count": len(contaminated_other),
        "contaminated_general_ids": contaminated_general[:20],
        "contaminated_non_general_ids": contaminated_other[:20],
    }


def audit_holdout_and_folds(data_dir: Path, splits: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    import build_dataset as bd  # type: ignore

    merged_lexicon: Dict[str, Tuple[str, ...]] = dict(getattr(bd, "_GROUP_DOMAIN_LEXICON", {}))
    for k, v in HOLDOUT_VOCAB.items():
        existing = set(merged_lexicon.get(k, ()))
        merged_lexicon[k] = tuple(sorted(existing | set(v)))

    main_holdout = _check_holdout_rows(
        splits.get("train_holdout_unseen", []),
        ("iot", "camera", "activity"),
        merged_lexicon,
    )

    folds_dir = data_dir / "folds"
    folds_audit: Dict[str, Any] = {}
    if folds_dir.exists():
        for fdir in sorted(p for p in folds_dir.iterdir() if p.is_dir()):
            meta_p = fdir / "fold_meta.json"
            th_p = fdir / "train_holdout.jsonl"
            tu_p = fdir / "test_unseen_fold.jsonl"
            if meta_p.exists() and th_p.exists():
                meta = json.loads(meta_p.read_text(encoding="utf-8"))
                th_rows = read_jsonl(th_p)
                tu_rows = read_jsonl(tu_p) if tu_p.exists() else []
                chk = _check_holdout_rows(th_rows, meta["holdout_groups"], merged_lexicon)
                folds_audit[fdir.name] = {
                    **chk,
                    "n_test_unseen_fold": len(tu_rows),
                }

    perturb_exists = (folds_dir / "passage_perturbations.json").exists()
    all_folds_clean = (
        len(folds_audit) >= 4
        and all(
            f["contaminated_general_count"] == 0 and f["contaminated_non_general_count"] == 0
            for f in folds_audit.values()
        )
    )
    main_clean = (
        main_holdout["contaminated_general_count"] == 0
        and main_holdout["contaminated_non_general_count"] == 0
    )
    return {
        "status": "MET" if (main_clean and all_folds_clean) else "NOT MET",
        "neural_fold_scores_status": "CANNOT-VERIFY",
        "main_train_holdout_unseen": main_holdout,
        "lgo_folds_count": len(folds_audit),
        "passage_perturbations_spec_exists": perturb_exists,
        "lgo_folds": folds_audit,
    }


def audit_schema_and_distributions(data_dir: Path, splits: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    real_tools_p = data_dir / "catalog_tools.json"
    scale_p = data_dir / "catalog_scale_200.json"
    real_tool_names: Set[str] = set()
    tool_to_group: Dict[str, str] = {}
    valid_groups: Set[str] = set()

    if real_tools_p.exists():
        rt = json.loads(real_tools_p.read_text(encoding="utf-8"))
        real_tool_names = {t["name"] for t in rt}
        for t in rt:
            tool_to_group[t["name"]] = t["group"]
            valid_groups.add(t["group"])
    if scale_p.exists():
        sc = json.loads(scale_p.read_text(encoding="utf-8"))
        for t in sc.get("tools", []):
            tool_to_group[t["name"]] = t["group"]
            valid_groups.add(t["group"])

    schema_errors: List[Dict[str, Any]] = []
    dist_out: Dict[str, Any] = {}

    def _sub_stats(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        n = len(rows)
        n_gen = sum(1 for r in rows if not r.get("positive_groups"))
        n_multi = sum(1 for r in rows if len(r.get("positive_groups", [])) >= 2)
        return {
            "n_rows": n,
            "general_count": n_gen,
            "general_ratio": round(n_gen / max(1, n), 4) if n else 0.0,
            "multi_intent_count": n_multi,
            "multi_intent_ratio": round(n_multi / max(1, n), 4) if n else 0.0,
        }

    for s, rows in splits.items():
        group_counts: Counter[str] = Counter()
        tool_counts: Counter[str] = Counter()
        cat_counts: Counter[str] = Counter()
        v1_rows = [r for r in rows if str(r.get("dataset_version", "v1")) == "v1"]
        v2_rows = [r for r in rows if str(r.get("dataset_version", "v1")) == "v2"]

        n_with_hard_tools = 0
        for idx, r in enumerate(rows):
            rid = str(r.get("id", idx))
            unknown_keys = set(r.keys()) - ALLOWED_ROW_KEYS
            if unknown_keys:
                schema_errors.append({"split": s, "id": rid, "error": "unknown_keys", "keys": sorted(unknown_keys)})
            if "prev_group" in r and s != "test_followup_diag":
                schema_errors.append({"split": s, "id": rid, "error": "prev_group_outside_followup_diag"})
            if s == "test_followup_diag" and not r.get("prev_group"):
                schema_errors.append({"split": s, "id": rid, "error": "missing_prev_group_in_followup_diag"})
            if str(r.get("dataset_version", "v1")) == "v2":
                if not r.get("synthetic") or not r.get("author"):
                    schema_errors.append({"split": s, "id": rid, "error": "v2_missing_synthetic_or_author"})

            pg = r.get("positive_groups", [])
            pt = r.get("positive_tools", [])
            if valid_groups and any(g not in valid_groups for g in pg):
                schema_errors.append({"split": s, "id": rid, "error": "invalid_positive_group"})
            if tool_to_group and any(t not in tool_to_group or tool_to_group[t] not in pg for t in pt):
                schema_errors.append({"split": s, "id": rid, "error": "tool_group_mismatch"})

            if r.get("hard_negative_tools"):
                n_with_hard_tools += 1
            cat_counts[str(r.get("category", "unknown"))] += 1
            if not pg:
                group_counts["general"] += 1
            else:
                for g in pg:
                    group_counts[g] += 1
            for t in pt:
                tool_counts[t] += 1

        real_tc = {t: tool_counts[t] for t in real_tool_names} if real_tool_names else dict(tool_counts)
        dist_out[s] = {
            "v1_only": _sub_stats(v1_rows),
            "v2_added": _sub_stats(v2_rows),
            "combined": _sub_stats(rows),
            "rows_with_hard_negative_tools": n_with_hard_tools,
            "unique_tools_present": len(tool_counts),
            "real_tools_covered": sum(1 for c in real_tc.values() if c > 0) if s == "train" else len(tool_counts),
            "min_real_tool_count": min(real_tc.values()) if (s == "train" and real_tc) else (min(tool_counts.values()) if tool_counts else 0),
            "real_tools_lt_5": sorted([(t, c) for t, c in real_tc.items() if c < 5]) if s == "train" else [],
            "group_counts": dict(sorted(group_counts.items())),
            "category_counts": dict(sorted(cat_counts.items())),
        }

    return {
        "schema_2_3_status": "MET" if not schema_errors else "NOT MET",
        "schema_error_count": len(schema_errors),
        "schema_errors": schema_errors[:20],
        "splits": dist_out,
    }


def audit_wilson_gates(splits: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    def _n_tool(name: str) -> int:
        return sum(1 for r in splits.get(name, []) if r.get("positive_groups"))

    def _n_gen(name: str) -> int:
        return sum(1 for r in splits.get(name, []) if not r.get("positive_groups"))

    gates = [
        ("evals_cases_R@1>=0.90", "evals_cases", _n_tool("evals_cases"), 0.90),
        ("evals_cases_R@2>=0.97", "evals_cases", _n_tool("evals_cases"), 0.97),
        ("evals_cases_mo_nhom<=0.05", "evals_cases", _n_tool("evals_cases"), 0.05),
        ("test_seen_R@2>=0.97", "test_seen", _n_tool("test_seen"), 0.97),
        ("test_seen_general_false_open<=0.10", "test_seen", _n_gen("test_seen"), 0.10),
        ("test_unseen_R@2>=0.85", "test_unseen_features", _n_tool("test_unseen_features"), 0.85),
        ("test_scale_200_R@8(tool_top_k)>=0.92", "test_scale_200", len(splits.get("test_scale_200", [])), 0.92),
    ]
    out: Dict[str, Any] = {
        "non_iid_caveat": (
            "Wilson 95% intervals assume i.i.d. sampling; due to shared templates/authors, "
            "effective sample size n_eff <= n and true confidence intervals are wider. "
            "Independent real human Whisper/STT test set (150-300 utterances labeled by Min) is required to close gates."
        ),
        "gates": {},
    }
    for label, split_name, n, p_gate in gates:
        k = round(p_gate * n)
        _, lo, hi = wilson_ci(k, n)
        out["gates"][label] = {
            "split": split_name,
            "n_effective_upper_bound": n,
            "gate_p": p_gate,
            "wilson_95_at_gate": [lo, hi],
            "half_width_pp": round(((hi - lo) / 2.0) * 100.0, 2),
            "min_n_for_pm3pp": min_n_for_halfwidth(p_gate, 0.03),
        }
    return out


def audit_label_conflicts(splits: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    by_key: Dict[str, List[Tuple[str, str, Tuple[str, ...]]]] = defaultdict(list)
    for s, rows in splits.items():
        if s in ("train_holdout_unseen", "test_followup_diag"):
            continue
        for r in rows:
            k = canonical_key(strip_aug_affixes(r["query"])) or canonical_key(r["query"])
            if not k:
                continue
            pg = tuple(sorted(r.get("positive_groups", [])))
            by_key[k].append((s, str(r.get("id")), pg))

    conflicts: List[Dict[str, Any]] = []
    for k, entries in by_key.items():
        distinct_groups = {e[2] for e in entries}
        if len(distinct_groups) > 1:
            conflicts.append({
                "key_hash": hashlib.sha256(k.encode("utf-8")).hexdigest()[:12],
                "entries": [{"split": s, "id": rid, "groups": list(pg)} for s, rid, pg in entries],
            })
    return {
        "status": "MET" if not conflicts else "NOT MET",
        "conflict_count": len(conflicts),
        "conflicts": conflicts[:20],
    }


def audit_reproducibility(data_dir: Path) -> Dict[str, Any]:
    import build_dataset as bd  # type: ignore

    is_v1_dir = (data_dir.resolve() == (REPO_ROOT / "data" / "semantic_router").resolve())
    if is_v1_dir:
        return {
            "mode": "frozen_v1_sha256_inventory",
            "hashes": {
                p.name: sha256_file(p)
                for p in sorted(data_dir.iterdir())
                if p.is_file()
            },
        }

    # Cache catalog loaders once so two isolated builds finish in <15s
    rg, rt = bd.load_real_catalog()
    sg, st = bd.load_scale_200_catalog()
    orig_rc, orig_sc = bd.load_real_catalog, bd.load_scale_200_catalog
    bd.load_real_catalog = lambda: (rg, rt)
    bd.load_scale_200_catalog = lambda: (sg, st)
    try:
        with tempfile.TemporaryDirectory(prefix="audit_repro_") as td:
            d1 = Path(td) / "build1"
            d2 = Path(td) / "build2"
            bd.build_all(output_dir=d1, seed=42)
            bd.build_all(output_dir=d2, seed=42)

            files = sorted({p.name for p in d1.iterdir() if p.is_file()})
            cmp_b1_b2: Dict[str, bool] = {}
            cmp_repo_b1: Dict[str, bool] = {}
            hashes: Dict[str, Dict[str, Optional[str]]] = {}
            for fname in files:
                h1 = sha256_file(d1 / fname)
                h2 = sha256_file(d2 / fname)
                hr = sha256_file(data_dir / fname) if (data_dir / fname).exists() else None
                cmp_b1_b2[fname] = (h1 == h2)
                cmp_repo_b1[fname] = (hr == h1) if hr is not None else False
                hashes[fname] = {"build1": h1, "build2": h2, "data_dir": hr}

            all_b1_b2 = all(cmp_b1_b2.values())
            all_repo = all(cmp_repo_b1.values())
            return {
                "status": "MET" if (all_b1_b2 and all_repo) else "NOT MET",
                "build1_vs_build2_all_match": all_b1_b2,
                "data_dir_vs_build1_all_match": all_repo,
                "mismatched_vs_data_dir": [k for k, ok in cmp_repo_b1.items() if not ok],
                "hashes": hashes,
            }
    finally:
        bd.load_real_catalog = orig_rc
        bd.load_scale_200_catalog = orig_sc


def summarize_criteria_7_3(
    data_dir: Path,
    jac: Dict[str, Any],
    emb: Dict[str, Any],
    holdout: Dict[str, Any],
    schema_dist: Dict[str, Any],
    conflicts: Dict[str, Any],
) -> Dict[str, str]:
    train_info = schema_dist["splits"].get("train", {})
    min_tool_ok = (
        train_info.get("real_tools_covered", 0) == 59
        and train_info.get("min_real_tool_count", 0) >= 5
    )
    stats_path = data_dir / "dataset_stats.json"
    has_guard_logs = False
    if stats_path.exists():
        st = json.loads(stats_path.read_text(encoding="utf-8"))
        has_guard_logs = "guard_logs" in st and "file_sha256" in st

    gen_ratio = train_info.get("combined", {}).get("general_ratio", 0.0)
    has_followup = "test_followup_diag" in schema_dist["splits"]
    has_hard_tools = train_info.get("rows_with_hard_negative_tools", 0) > 0

    return {
        "1a_jaccard_train_vs_eval_and_val_vs_test_lt_0.55": jac["modifiable_splits_status"],
        "1b_jaccard_frozen_v1_test_vs_test_lt_0.55": jac["frozen_v1_pairs_status"],
        "1c_semantic_embedding_near_dup": "MET" if emb["status"] == "LOCAL_ONNX" else "NOT MET (fallback)",
        "2a_holdout_zero_contamination_and_4_lgo_folds_created": holdout["status"],
        "2b_lgo_4_fold_neural_scores": holdout["neural_fold_scores_status"],
        "3_all_59_real_tools_ge_5_and_guard_drop_logged": "MET" if (min_tool_ok and has_guard_logs) else "NOT MET",
        "4_general_ratio_35_45_diverse_and_followup_diag": (
            "MET" if (0.34 <= gen_ratio <= 0.46 and has_followup and schema_dist["schema_2_3_status"] == "MET") else "NOT MET"
        ),
        "5a_tool_level_hard_negatives_and_multi_positive_mask": "MET" if has_hard_tools else "NOT MET",
        "5b_neural_retriever_mined_hard_negatives": "MET" if emb["status"] == "LOCAL_ONNX" else "NOT MET (fallback)",
        "6_label_conflict_hygiene": conflicts["status"],
    }


def run_audit(
    data_dir: Path,
    encoder_path: Optional[Path] = None,
    repro_check: bool = False,
) -> Dict[str, Any]:
    splits: Dict[str, List[Dict[str, Any]]] = {}
    for s in DEFAULT_SPLITS:
        p = data_dir / f"{s}.jsonl"
        if p.exists():
            splits[s] = read_jsonl(p)

    jac = audit_jaccard_all(splits)
    emb = audit_embeddings(splits, encoder_path=encoder_path)
    holdout = audit_holdout_and_folds(data_dir, splits)
    schema_dist = audit_schema_and_distributions(data_dir, splits)
    wilson = audit_wilson_gates(splits)
    conflicts = audit_label_conflicts(splits)

    report: Dict[str, Any] = {
        "data_dir": str(data_dir),
        "loaded_splits": {k: len(v) for k, v in splits.items()},
        "criteria_7_3_summary": summarize_criteria_7_3(data_dir, jac, emb, holdout, schema_dist, conflicts),
        "embedding_audit_status": emb["status"],
        "embedding_encoder": emb["encoder"],
        "jaccard_audit": jac,
        "embedding_near_dup": emb,
        "holdout_and_lgo_folds": holdout,
        "schema_and_distributions": schema_dist,
        "wilson_gates": wilson,
        "label_conflicts": conflicts,
    }
    if repro_check:
        report["reproducibility"] = audit_reproducibility(data_dir)
    return report


def main(argv: Optional[Sequence[str]] = None) -> None:
    default_dir = REPO_ROOT / "data" / "semantic_router_v2"
    if not default_dir.exists():
        default_dir = REPO_ROOT / "data" / "semantic_router"

    parser = argparse.ArgumentParser(description="Audit ALICE SemanticIndexedTools dataset (v1 / v2)")
    parser.add_argument("--data-dir", type=Path, default=default_dir)
    parser.add_argument("--encoder-path", type=Path, default=None, help="Optional local ONNX encoder bundle dir")
    parser.add_argument("--repro-check", action="store_true", help="Build twice in temp dirs and compare SHA-256")
    parser.add_argument("--json-out", type=Path, default=None, help="Optional path to save full JSON report")
    args = parser.parse_args(argv)

    report = run_audit(args.data_dir, encoder_path=args.encoder_path, repro_check=args.repro_check)
    print(f"=== AUDIT SUMMARY: {args.data_dir} ===")
    print("Splits:", json.dumps(report["loaded_splits"]))
    print("Criteria 7.3:", json.dumps(report["criteria_7_3_summary"], ensure_ascii=False, indent=2))
    if "reproducibility" in report:
        print("Reproducibility:", report["reproducibility"].get("status", report["reproducibility"].get("mode")))
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(report, ensure_ascii=False, indent=2)
        assert '"query"' not in payload, "Firewall breach: raw query detected in audit payload!"
        args.json_out.write_text(payload, encoding="utf-8")
        print(f"Saved JSON report ({len(payload)} bytes) to {args.json_out}")


if __name__ == "__main__":
    main()
