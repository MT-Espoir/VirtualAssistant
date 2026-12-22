"""Contrastive Bi-Encoder training & ablation harness for ALICE SemanticIndexedTools.

Audit-hardened design (docs/semantic_indexed_tools_spec.md):
  - `max_length = 256` (fits all compressed group/tool passages without truncation).
  - Includes 100% of `general` rows via `GENERAL_PASSAGE` sentinel + hard negatives.
  - `UniquePositiveBatchSampler` (0% duplicate `pos_key` within every mini-batch) +
    Passage-Masked InfoNCE loss to prevent in-batch false-negative collapse.
  - Per-epoch validation selection (saving best checkpoint) and clean `unseen_holdout`
    calibration (excludes holdout groups from `val` threshold selection).

Usage (Colab / Kaggle GPU):
    python ml/semantic_router/train_biencoder.py --backbone e5 --experiment main
    python ml/semantic_router/train_biencoder.py --backbone phobert --experiment main
    python ml/semantic_router/train_biencoder.py --backbone e5 --experiment unseen_holdout
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

_DEFAULT_GENERAL_PASSAGE = (
    "nhóm general: trò chuyện đời thường, chào hỏi, cảm ơn, kể chuyện, "
    "giải thích kiến thức chung, tư vấn, suy ngẫm ý kiến cá nhân, "
    "KHÔNG gọi công cụ điều khiển máy hay tra cứu bên ngoài"
)
try:
    from agent.semantic_encoder import GENERAL_PASSAGE  # noqa: E402
except ImportError:
    GENERAL_PASSAGE = _DEFAULT_GENERAL_PASSAGE

_V2_DATA_DIR = REPO_ROOT / "data" / "semantic_router_v2"
DATA_DIR = _V2_DATA_DIR if _V2_DATA_DIR.exists() else (REPO_ROOT / "data" / "semantic_router")
ARTIFACTS_DIR = REPO_ROOT / "artifacts" / "semantic_router"
UNSEEN_HOLDOUT_GROUPS = ("iot", "camera", "activity")

BACKBONE_SPECS: Dict[str, Dict[str, Any]] = {
    "phobert": {
        "hf_id": "vinai/phobert-base",
        "query_prefix": "",
        "passage_prefix": "",
        "max_length": 256,
        "default_word_segment": True,
        "default_lr": 2.5e-5,
        "default_epochs": 6,
    },
    "e5": {
        "hf_id": "intfloat/multilingual-e5-small",
        "query_prefix": "query: ",
        "passage_prefix": "passage: ",
        "max_length": 256,
        "default_word_segment": False,
        "default_lr": 2e-5,
        "default_epochs": 4,
    },
}


# --------------------------------------------------------------------------- #
# I/O & text prep helpers                                                     #
# --------------------------------------------------------------------------- #

def read_jsonl(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def maybe_segment(text: str, enabled: bool) -> str:
    if not enabled:
        return text
    try:
        from pyvi import ViTokenizer
        return ViTokenizer.tokenize(text)
    except ImportError:
        return text


def prep_query(text: str, prefix: str, word_segment: bool) -> str:
    return f"{prefix}{maybe_segment(text, word_segment)}"


def prep_passage(text: str, prefix: str, word_segment: bool) -> str:
    return f"{prefix}{maybe_segment(text, word_segment)}"


# --------------------------------------------------------------------------- #
# Pure-NumPy Retrieval & Calibration Metrics                                  #
# --------------------------------------------------------------------------- #

def evaluate_group_routing(
    queries: Sequence[Dict[str, Any]],
    q_embs: np.ndarray,
    group_names: Sequence[str],
    g_embs: np.ndarray,
    threshold: float = 0.45,
    margin: float = 0.08,
    top_k: int = 2,
    general_emb: Optional[np.ndarray] = None,
    general_margin: float = 0.0,
) -> Dict[str, Any]:
    """Evaluate Recall@1, Recall@2, Multi-Intent, Hard-Neg, ASR, and General Specificity."""
    sims = q_embs @ g_embs.T  # [N_q, N_g]
    gen_scores = (q_embs @ general_emb) if (general_emb is not None and general_emb.size > 0) else None
    name_to_idx = {n: i for i, n in enumerate(group_names)}

    r1_hits, r2_hits, total_tool = 0, 0, 0
    hard_hits, hard_total = 0, 0
    multi_hits, multi_total = 0, 0
    asr_hits, asr_total = 0, 0
    gen_ok, gen_total = 0, 0
    gen_nm_ok, gen_nm_total = 0, 0
    mo_nhom_needed = 0
    preopened_counts: List[int] = []
    mrr_sum = 0.0
    errors: List[Dict[str, Any]] = []

    for i, row in enumerate(queries):
        pos = [g for g in row.get("positive_groups", []) if g in name_to_idx]
        scores = sims[i]
        order = np.argsort(-scores)
        ranked = [group_names[idx] for idx in order]
        top1_score = float(scores[order[0]])
        g_sc = float(gen_scores[i]) if gen_scores is not None else 0.0

        selected: List[str] = []
        if (row.get("query") or "").strip() and not (
            g_sc > 0.0 and g_sc >= (top1_score - general_margin)
        ):
            for idx in order[:top_k]:
                sc = float(scores[idx])
                if sc >= threshold and (top1_score - sc) <= margin:
                    selected.append(group_names[idx])
        preopened_counts.append(len(selected))

        cat = row.get("category", "")
        if not pos:
            gen_total += 1
            if len(selected) == 0:
                gen_ok += 1
            if "near_miss" in cat:
                gen_nm_total += 1
                if len(selected) == 0:
                    gen_nm_ok += 1
            continue

        total_tool += 1
        pos_set = set(pos)
        hit1 = ranked[0] in pos_set
        hit2 = pos_set.issubset(set(ranked[: max(2, len(pos))]))
        if hit1:
            r1_hits += 1
        if hit2:
            r2_hits += 1
        else:
            errors.append({
                "id": row.get("id"),
                "query": row.get("query"),
                "expected": pos,
                "top3": [(ranked[k], round(float(scores[order[k]]), 3)) for k in range(min(3, len(ranked)))],
                "general_score": round(g_sc, 3),
                "preopened": selected,
            })

        if not pos_set.issubset(set(selected)):
            mo_nhom_needed += 1

        for rank_idx, gname in enumerate(ranked, start=1):
            if gname in pos_set:
                mrr_sum += 1.0 / rank_idx
                break

        if cat == "hard_neg":
            hard_total += 1
            if hit1:
                hard_hits += 1
        elif cat == "multi_intent":
            multi_total += 1
            if pos_set.issubset(set(ranked[:2])):
                multi_hits += 1
        elif cat == "asr_noisy":
            asr_total += 1
            if hit1:
                asr_hits += 1

    return {
        "n_tool_queries": total_tool,
        "n_general_queries": gen_total,
        "recall_at_1": round(r1_hits / max(1, total_tool), 4),
        "recall_at_2": round(r2_hits / max(1, total_tool), 4),
        "mrr": round(mrr_sum / max(1, total_tool), 4),
        "hard_neg_r1": round(hard_hits / hard_total, 4) if hard_total else None,
        "multi_intent_r2": round(multi_hits / multi_total, 4) if multi_total else None,
        "asr_noisy_r1": round(asr_hits / asr_total, 4) if asr_total else None,
        "general_specificity": round(gen_ok / gen_total, 4) if gen_total else None,
        "general_near_miss_specificity": round(gen_nm_ok / gen_nm_total, 4) if gen_nm_total else None,
        "simulated_mo_nhom_rate": round(mo_nhom_needed / max(1, total_tool), 4),
        "avg_preopened_groups": round(float(np.mean(preopened_counts)) if preopened_counts else 0.0, 3),
        "sample_errors": errors[:10],
    }


def evaluate_scale_200(
    queries: Sequence[Dict[str, Any]],
    q_embs: np.ndarray,
    tools: Sequence[Dict[str, Any]],
    t_embs: np.ndarray,
) -> Dict[str, Any]:
    """Evaluate direct tool-level retrieval across 200 tools (59 real + 141 future)."""
    sims = q_embs @ t_embs.T
    tool_names = [t["name"] for t in tools]
    tool_groups = [t["group"] for t in tools]

    def _score_subset(indices: List[int]) -> Dict[str, float]:
        if not indices:
            return {}
        r1 = r5 = r8 = r10 = g_r2 = 0
        mrr8 = 0.0
        mrr10 = 0.0
        for i in indices:
            row = queries[i]
            exp_tool = row["positive_tools"][0]
            exp_group = row["positive_groups"][0]
            order = np.argsort(-sims[i])
            ranked_tools = [tool_names[idx] for idx in order[:10]]
            ranked_groups = []
            for idx in order:
                g = tool_groups[idx]
                if g not in ranked_groups:
                    ranked_groups.append(g)
                    if len(ranked_groups) >= 2:
                        break
            if exp_tool == ranked_tools[0]:
                r1 += 1
            if exp_tool in ranked_tools[:5]:
                r5 += 1
            if exp_tool in ranked_tools[:8]:
                r8 += 1
                mrr8 += 1.0 / (ranked_tools[:8].index(exp_tool) + 1)
            if exp_tool in ranked_tools[:10]:
                r10 += 1
                mrr10 += 1.0 / (ranked_tools.index(exp_tool) + 1)
            if exp_group in ranked_groups:
                g_r2 += 1
        n = len(indices)
        return {
            "n": n,
            "tool_r1": round(r1 / n, 4),
            "tool_r5": round(r5 / n, 4),
            "tool_r8": round(r8 / n, 4),
            "tool_r10": round(r10 / n, 4),
            "tool_mrr8": round(mrr8 / n, 4),
            "tool_mrr10": round(mrr10 / n, 4),
            "group_r2": round(g_r2 / n, 4),
        }

    all_idx = list(range(len(queries)))
    real_idx = [i for i, r in enumerate(queries) if r.get("is_real_tool")]
    future_idx = [i for i, r in enumerate(queries) if not r.get("is_real_tool")]
    return {
        "overall": _score_subset(all_idx),
        "real_59_tools": _score_subset(real_idx),
        "unseen_141_future_tools": _score_subset(future_idx),
    }


def calibrate_thresholds(
    val_rows: Sequence[Dict[str, Any]],
    q_embs: np.ndarray,
    group_names: Sequence[str],
    g_embs: np.ndarray,
    top_k: int = 2,
    general_emb: Optional[np.ndarray] = None,
) -> Dict[str, Any]:
    """Grid-search (threshold, margin) on `val` across [0.20, 0.95] to minimize mo_nhom while blocking chitchat."""
    best_obj = -1e9
    best_cfg = {"threshold": 0.45, "margin": 0.08, "top_k": top_k}
    best_metrics: Dict[str, Any] = {}

    for thr in np.linspace(0.20, 0.95, 31):
        for margin in (0.04, 0.06, 0.08, 0.10, 0.14, 0.20):
            m = evaluate_group_routing(
                val_rows, q_embs, group_names, g_embs,
                threshold=float(thr), margin=float(margin), top_k=top_k,
                general_emb=general_emb,
            )
            coverage = 1.0 - m["simulated_mo_nhom_rate"]
            gen_spec = m["general_specificity"] if m["general_specificity"] is not None else 1.0
            avg_open = m["avg_preopened_groups"]
            obj = 2.0 * coverage + 0.9 * gen_spec - 0.15 * max(0.0, avg_open - 1.0)
            if obj > best_obj:
                best_obj = obj
                best_cfg = {
                    "threshold": round(float(thr), 4),
                    "margin": round(float(margin), 4),
                    "top_k": top_k,
                }
                best_metrics = m

    return {"calibrated": best_cfg, "val_metrics_at_calibrated": best_metrics}


# --------------------------------------------------------------------------- #
# Pure-Python Training Triplet Builder & Unique-Positive Batch Sampler        #
# --------------------------------------------------------------------------- #

def build_training_examples(
    train_rows: Sequence[Dict[str, Any]],
    groups_by_name: Dict[str, Dict[str, Any]],
    tools_by_name: Dict[str, Dict[str, Any]],
    q_prefix: str,
    p_prefix: str,
    word_segment: bool,
    seed: int = 42,
) -> List[Dict[str, str]]:
    """Build contrastive triplets as pure-Python dicts (includes `general` via GENERAL_PASSAGE)."""
    rng = random.Random(seed)
    all_group_names = sorted(groups_by_name.keys())
    general_passage = prep_passage(GENERAL_PASSAGE, p_prefix, word_segment)
    examples: List[Dict[str, str]] = []

    for row in train_rows:
        q_txt = prep_query(row["query"], q_prefix, word_segment)
        pos_groups = [g for g in row.get("positive_groups", []) if g in groups_by_name]

        if not pos_groups:
            # General / chitchat / near-miss -> train against target domain hard negative
            hard_negs = [g for g in row.get("hard_negative_groups", []) if g in groups_by_name]
            neg_g = rng.choice(hard_negs if hard_negs else all_group_names)
            neg_passage = prep_passage(groups_by_name[neg_g]["passage"], p_prefix, word_segment)
            examples.append({
                "query": q_txt,
                "pos": general_passage,
                "neg": neg_passage,
                "pos_key": "G:general",
            })
            continue

        raw_hard_negs = row.get("hard_negative_groups", [])
        hard_group_negs = [
            g for g in raw_hard_negs
            if (g == "general" or g in groups_by_name) and g not in pos_groups
        ]
        fallback_negs = [g for g in all_group_names if g not in pos_groups]

        # 1. Group-level contrastive triplets (with full co-positive set for multi-intent masking)
        all_pos_group_passages = [
            prep_passage(groups_by_name[g]["passage"], p_prefix, word_segment)
            for g in pos_groups
        ]
        for pg in pos_groups:
            pos_passage = prep_passage(groups_by_name[pg]["passage"], p_prefix, word_segment)
            neg_pool = hard_group_negs if hard_group_negs else fallback_negs
            neg_g = rng.choice(neg_pool)
            neg_passage = (
                general_passage
                if neg_g == "general"
                else prep_passage(groups_by_name[neg_g]["passage"], p_prefix, word_segment)
            )
            examples.append({
                "query": q_txt,
                "pos": pos_passage,
                "neg": neg_passage,
                "all_pos": all_pos_group_passages,
                "pos_key": f"G:{pg}",
            })

        # 2. Tool-level contrastive triplets (200-tool scaling, with explicit hard_negative_tools + co-positive masking)
        pos_tools = [t for t in row.get("positive_tools", []) if t in tools_by_name]
        all_pos_tool_passages = [
            prep_passage(tools_by_name[t]["passage"], p_prefix, word_segment)
            for t in pos_tools
        ]
        explicit_hard_tools = [
            t for t in row.get("hard_negative_tools", [])
            if t in tools_by_name and t not in pos_tools
        ]
        for pt in pos_tools:
            pos_t_passage = prep_passage(tools_by_name[pt]["passage"], p_prefix, word_segment)
            pt_group = tools_by_name[pt]["group"]
            sibling_tools = [
                t for t in groups_by_name[pt_group]["tools"]
                if t != pt and t not in pos_tools and t in tools_by_name
            ]
            other_hard_tools = [
                t for ng in hard_group_negs if ng in groups_by_name
                for t in groups_by_name[ng]["tools"] if t in tools_by_name and t not in pos_tools
            ]
            cand_neg_tools = explicit_hard_tools or (sibling_tools + other_hard_tools) or [
                t for t in tools_by_name if t != pt and t not in pos_tools
            ]
            neg_t = rng.choice(cand_neg_tools)
            neg_t_passage = prep_passage(tools_by_name[neg_t]["passage"], p_prefix, word_segment)
            examples.append({
                "query": q_txt,
                "pos": pos_t_passage,
                "neg": neg_t_passage,
                "all_pos": all_pos_tool_passages,
                "pos_key": f"T:{pt}",
            })

    rng.shuffle(examples)
    return examples


class UniquePositiveBatchSampler:
    """Batch sampler ensuring 0% duplicate `pos_key` within every yielded mini-batch."""

    def __init__(
        self,
        examples: Sequence[Dict[str, str]],
        batch_size: int = 16,
        seed: int = 42,
    ) -> None:
        self.batch_size = max(1, int(batch_size))
        self.seed = seed
        self.epoch = 0
        self._buckets: Dict[str, List[int]] = defaultdict(list)
        for idx, ex in enumerate(examples):
            self._buckets[ex["pos_key"]].append(idx)
        self._batches = self._build_batches(seed)

    def _build_batches(self, seed: int) -> List[List[int]]:
        rng = random.Random(seed)
        buckets: Dict[str, List[int]] = {}
        for k, idxs in self._buckets.items():
            copied = list(idxs)
            rng.shuffle(copied)
            buckets[k] = copied

        batches: List[List[int]] = []
        while buckets:
            # Sort keys by remaining bucket size (descending) with random jitter
            # so large buckets deplete evenly and every batch stays diverse.
            keys = list(buckets.keys())
            keys.sort(key=lambda k: (len(buckets[k]), rng.random()), reverse=True)
            chosen_keys = keys[: self.batch_size]
            batch: List[int] = []
            for k in chosen_keys:
                batch.append(buckets[k].pop())
                if not buckets[k]:
                    del buckets[k]
            rng.shuffle(batch)
            batches.append(batch)
        rng.shuffle(batches)
        return batches

    def __iter__(self) -> Iterator[List[int]]:
        self.epoch += 1
        self._batches = self._build_batches(self.seed + self.epoch)
        return iter(self._batches)

    def __len__(self) -> int:
        return len(self._batches)


# --------------------------------------------------------------------------- #
# Evaluation & PyTorch InfoNCE Training Loop                                  #
# --------------------------------------------------------------------------- #

def encode_texts(model, texts: Sequence[str], batch_size: int = 64) -> np.ndarray:
    embs = model.encode(
        list(texts),
        batch_size=batch_size,
        normalize_embeddings=True,
        show_progress_bar=False,
        convert_to_numpy=True,
    )
    return np.asarray(embs, dtype=np.float32)


def _calibration_subset(
    val_rows: Sequence[Dict[str, Any]],
    real_groups: Sequence[Dict[str, Any]],
    experiment: str,
    holdout_groups: Sequence[str] = UNSEEN_HOLDOUT_GROUPS,
):
    if experiment != "unseen_holdout":
        return list(val_rows), list(real_groups)
    holdout = set(holdout_groups)
    clean_val = [r for r in val_rows if not (set(r.get("positive_groups", [])) & holdout)]
    seen_groups = [g for g in real_groups if g["name"] not in holdout]
    return clean_val, seen_groups


def run_full_eval(
    model,
    spec: Dict[str, Any],
    word_segment: bool,
    real_groups: Sequence[Dict[str, Any]],
    scale_tools: Sequence[Dict[str, Any]],
    val_rows: Sequence[Dict[str, Any]],
    test_seen_rows: Sequence[Dict[str, Any]],
    evals_rows: Sequence[Dict[str, Any]],
    test_unseen_rows: Sequence[Dict[str, Any]],
    scale_200_rows: Sequence[Dict[str, Any]],
    *,
    experiment: str = "main",
    holdout_groups: Sequence[str] = UNSEEN_HOLDOUT_GROUPS,
    extra_eval_splits: Optional[Dict[str, Sequence[Dict[str, Any]]]] = None,
    threshold: Optional[float] = None,
    margin: Optional[float] = None,
) -> Dict[str, Any]:
    qp, pp = spec["query_prefix"], spec["passage_prefix"]

    gen_emb = encode_texts(model, [prep_passage(GENERAL_PASSAGE, pp, word_segment)])[0]
    cal_val_rows, cal_groups = _calibration_subset(
        val_rows, real_groups, experiment, holdout_groups=holdout_groups
    )
    cal_group_names = [g["name"] for g in cal_groups]
    cal_g_embs = encode_texts(model, [prep_passage(g["passage"], pp, word_segment) for g in cal_groups])
    cal_val_embs = encode_texts(model, [prep_query(r["query"], qp, word_segment) for r in cal_val_rows])

    cal = calibrate_thresholds(
        cal_val_rows, cal_val_embs, cal_group_names, cal_g_embs, general_emb=gen_emb
    )
    thr = threshold if threshold is not None else cal["calibrated"]["threshold"]
    mrg = margin if margin is not None else cal["calibrated"]["margin"]

    all_group_names = [g["name"] for g in real_groups]
    all_g_embs = encode_texts(model, [prep_passage(g["passage"], pp, word_segment) for g in real_groups])

    val_q_embs = encode_texts(model, [prep_query(r["query"], qp, word_segment) for r in val_rows])
    test_seen_embs = encode_texts(model, [prep_query(r["query"], qp, word_segment) for r in test_seen_rows])
    evals_embs = encode_texts(model, [prep_query(r["query"], qp, word_segment) for r in evals_rows])
    unseen_embs = encode_texts(model, [prep_query(r["query"], qp, word_segment) for r in test_unseen_rows])

    scale_t_embs = encode_texts(model, [prep_passage(t["passage"], pp, word_segment) for t in scale_tools])
    scale_q_embs = encode_texts(model, [prep_query(r["query"], qp, word_segment) for r in scale_200_rows])

    out: Dict[str, Any] = {
        "calibration": cal,
        "used_threshold": thr,
        "used_margin": mrg,
        "val": evaluate_group_routing(
            val_rows, val_q_embs, all_group_names, all_g_embs, thr, mrg, general_emb=gen_emb
        ),
        "test_seen": evaluate_group_routing(
            test_seen_rows, test_seen_embs, all_group_names, all_g_embs, thr, mrg, general_emb=gen_emb
        ),
        "evals_cases": evaluate_group_routing(
            evals_rows, evals_embs, all_group_names, all_g_embs, thr, mrg, general_emb=gen_emb
        ),
        "test_unseen_features": evaluate_group_routing(
            test_unseen_rows, unseen_embs, all_group_names, all_g_embs, thr, mrg, general_emb=gen_emb
        ),
        "test_scale_200": evaluate_scale_200(scale_200_rows, scale_q_embs, scale_tools, scale_t_embs),
    }
    for split_name, rows in (extra_eval_splits or {}).items():
        if not rows:
            continue
        sp_embs = encode_texts(model, [prep_query(r.get("query") or "", qp, word_segment) for r in rows])
        res = evaluate_group_routing(
            rows, sp_embs, all_group_names, all_g_embs, thr, mrg, general_emb=gen_emb
        )
        if split_name == "test_v2_synth_diag":
            res["sample_errors"] = []
        out[split_name] = res
    return out


def _train_contrastive_epochs(
    model,
    train_examples: Sequence[Dict[str, str]],
    spec: Dict[str, Any],
    word_segment: bool,
    val_cal_rows: Sequence[Dict[str, Any]],
    val_cal_groups: Sequence[Dict[str, Any]],
    ckpt_dir: Path,
    *,
    epochs: int,
    batch_size: int,
    lr: float,
    seed: int,
    device: str,
) -> Dict[str, Any]:
    """Train with UniquePositiveBatchSampler + Passage-Masked InfoNCE + best-val checkpointing."""
    import torch
    import torch.nn.functional as F
    from transformers import get_cosine_schedule_with_warmup

    sampler = UniquePositiveBatchSampler(train_examples, batch_size=batch_size, seed=seed)
    total_steps = max(1, len(sampler) * epochs)
    warmup_steps = max(1, int(total_steps * 0.1))

    optimizer = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=0.01)
    scheduler = get_cosine_schedule_with_warmup(optimizer, warmup_steps, total_steps)
    use_amp = device == "cuda"
    scaler = torch.amp.GradScaler("cuda", enabled=use_amp)

    qp, pp = spec["query_prefix"], spec["passage_prefix"]
    val_group_names = [g["name"] for g in val_cal_groups]
    val_g_texts = [prep_passage(g["passage"], pp, word_segment) for g in val_cal_groups]
    val_q_texts = [prep_query(r["query"], qp, word_segment) for r in val_cal_rows]
    gen_text = prep_passage(GENERAL_PASSAGE, pp, word_segment)

    def _to_dev(feat_dict):
        return {k: v.to(device) if isinstance(v, torch.Tensor) else v for k, v in feat_dict.items()}

    def _embed(texts: Sequence[str]):
        feats = _to_dev(model.tokenize(list(texts)))
        out = model(feats)["sentence_embedding"]
        return F.normalize(out, p=2, dim=-1)

    best_score = -1e9
    best_epoch = 0
    history: List[Dict[str, Any]] = []

    for epoch in range(1, epochs + 1):
        model.train()
        total_loss = 0.0
        n_batches = 0

        for batch_indices in sampler:
            batch = [train_examples[idx] for idx in batch_indices]
            q_texts = [b["query"] for b in batch]
            pos_texts = [b["pos"] for b in batch]
            neg_texts = [b["neg"] for b in batch]
            all_passages = pos_texts + neg_texts
            bsz = len(batch)

            optimizer.zero_grad(set_to_none=True)
            with torch.amp.autocast("cuda", enabled=use_amp):
                q_emb = _embed(q_texts)
                p_emb = _embed(all_passages)
                logits = (q_emb @ p_emb.T) * 20.0

                # Belt-and-suspenders mask: block identical AND co-positive multi-intent passages from becoming false negatives
                for i in range(bsz):
                    pi = all_passages[i]
                    pos_set_i = set(batch[i].get("all_pos") or [pi])
                    for j in range(len(all_passages)):
                        if j != i and all_passages[j] in pos_set_i:
                            logits[i, j] = -1e4

                targets = torch.arange(bsz, device=device, dtype=torch.long)
                loss = F.cross_entropy(logits, targets)

            scaler.scale(loss).backward()
            scaler.unscale_(optimizer)
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            scaler.step(optimizer)
            scaler.update()
            scheduler.step()

            total_loss += float(loss.detach().item())
            n_batches += 1

        # Per-epoch clean validation + best checkpoint selection
        model.eval()
        g_embs = encode_texts(model, val_g_texts)
        gen_emb = encode_texts(model, [gen_text])[0]
        q_embs = encode_texts(model, val_q_texts)
        cal = calibrate_thresholds(val_cal_rows, q_embs, val_group_names, g_embs, general_emb=gen_emb)
        m = cal["val_metrics_at_calibrated"]
        gen_spec = m["general_specificity"] if m["general_specificity"] is not None else 1.0
        sel_score = (
            2.0 * (1.0 - m["simulated_mo_nhom_rate"])
            + 0.8 * gen_spec
            + 0.5 * m["recall_at_2"]
        )
        avg_loss = round(total_loss / max(1, n_batches), 4)
        ep_info = {
            "epoch": epoch,
            "train_loss": avg_loss,
            "val_r1": m["recall_at_1"],
            "val_r2": m["recall_at_2"],
            "val_gen_spec": gen_spec,
            "val_mo_nhom": m["simulated_mo_nhom_rate"],
            "selection_score": round(sel_score, 4),
        }
        history.append(ep_info)
        print(
            f"  Epoch {epoch}/{epochs} | loss={avg_loss:.4f} | "
            f"val R@1={m['recall_at_1']:.3f} R@2={m['recall_at_2']:.3f} "
            f"gen={gen_spec:.3f} mo_nhom={m['simulated_mo_nhom_rate']:.3f} score={sel_score:.4f}"
        )

        if sel_score > best_score:
            best_score = sel_score
            best_epoch = epoch
            model.save(str(ckpt_dir))

    return {"best_epoch": best_epoch, "best_val_score": round(best_score, 4), "epochs": history}


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Fine-tune Contrastive Bi-Encoder for ALICE SemanticIndexedTools")
    parser.add_argument("--backbone", choices=sorted(BACKBONE_SPECS.keys()), required=True)
    parser.add_argument("--experiment", choices=["main", "unseen_holdout"], default="main")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--out-dir", type=Path, default=None)
    parser.add_argument("--epochs", type=int, default=None)
    parser.add_argument("--batch-size", type=int, default=16)
    parser.add_argument("--lr", type=float, default=None)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--no-word-segment", action="store_true",
                        help="Disable pyvi word segmentation even for PhoBERT (ablation)")
    parser.add_argument("--holdout-groups", type=str, default=None,
                        help="Comma-separated holdout group names for LGO fold experiments")
    parser.add_argument("--train-file", type=str, default=None,
                        help="Optional override train JSONL filename inside --data-dir")
    parser.add_argument("--unseen-test-file", type=str, default=None,
                        help="Optional override unseen test JSONL filename inside --data-dir")
    args = parser.parse_args(argv)

    import torch
    from sentence_transformers import SentenceTransformer

    random.seed(args.seed)
    np.random.seed(args.seed)
    torch.manual_seed(args.seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(args.seed)

    spec = BACKBONE_SPECS[args.backbone]
    word_segment = spec["default_word_segment"] and not args.no_word_segment
    epochs = args.epochs or spec["default_epochs"]
    lr = args.lr or spec["default_lr"]

    run_name = f"{args.backbone}_{args.experiment}"
    out_dir = args.out_dir or (ARTIFACTS_DIR / run_name)
    out_dir.mkdir(parents=True, exist_ok=True)
    ckpt_dir = out_dir / "checkpoint"

    real_groups = json.loads((args.data_dir / "catalog_groups.json").read_text(encoding="utf-8"))
    real_tools = json.loads((args.data_dir / "catalog_tools.json").read_text(encoding="utf-8"))
    scale_200 = json.loads((args.data_dir / "catalog_scale_200.json").read_text(encoding="utf-8"))

    holdout_groups = (
        tuple(g.strip() for g in args.holdout_groups.split(",") if g.strip())
        if args.holdout_groups
        else UNSEEN_HOLDOUT_GROUPS
    )
    train_file = args.train_file or ("train.jsonl" if args.experiment == "main" else "train_holdout_unseen.jsonl")
    unseen_file = args.unseen_test_file or "test_unseen_features.jsonl"
    train_rows = read_jsonl(args.data_dir / train_file)
    val_rows = read_jsonl(args.data_dir / "val.jsonl")
    test_seen_rows = read_jsonl(args.data_dir / "test_seen.jsonl")
    evals_rows = read_jsonl(args.data_dir / "evals_cases.jsonl")
    test_unseen_rows = read_jsonl(args.data_dir / unseen_file)
    scale_200_rows = read_jsonl(args.data_dir / "test_scale_200.jsonl")

    optional_split_paths = {
        "test_real_human_clean": args.data_dir / "real_eval" / "test_real_human_clean.jsonl",
        "test_real_stt_sim": args.data_dir / "real_eval" / "test_real_stt_sim.jsonl",
        "test_v2_synth_diag": args.data_dir / "test_v2_synth_diag.jsonl",
    }
    extra_eval_splits: Dict[str, List[Dict[str, Any]]] = {
        name: read_jsonl(p) for name, p in optional_split_paths.items() if p.exists()
    }

    device = "cuda" if torch.cuda.is_available() else "cpu"
    print(f"=== Run: {run_name} | backbone={spec['hf_id']} | device={device} | word_segment={word_segment} ===")
    model = SentenceTransformer(spec["hf_id"], device=device)
    model.max_seq_length = spec["max_length"]

    # 1. Zero-shot baseline BEFORE fine-tuning
    print("[1/3] Evaluating zero-shot baseline (epoch 0)...")
    t0 = time.time()
    zero_shot_metrics = run_full_eval(
        model, spec, word_segment,
        real_groups, scale_200["tools"],
        val_rows, test_seen_rows, evals_rows, test_unseen_rows, scale_200_rows,
        experiment=args.experiment,
        holdout_groups=holdout_groups,
        extra_eval_splits=extra_eval_splits,
    )
    print(
        f"  Zero-shot -> evals R@1={zero_shot_metrics['evals_cases']['recall_at_1']:.3f}, "
        f"R@2={zero_shot_metrics['evals_cases']['recall_at_2']:.3f}, "
        f"gen={zero_shot_metrics['val']['general_specificity']}, "
        f"unseen R@2={zero_shot_metrics['test_unseen_features']['recall_at_2']:.3f}, "
        f"200-tool R@10={zero_shot_metrics['test_scale_200']['overall']['tool_r10']:.3f}"
    )

    # 2. Contrastive Fine-tuning with UniquePositiveBatchSampler + Best-Val Checkpointing
    groups_by_name = {g["name"]: g for g in real_groups}
    tools_by_name = {t["name"]: t for t in real_tools}
    train_examples = build_training_examples(
        train_rows, groups_by_name, tools_by_name,
        spec["query_prefix"], spec["passage_prefix"], word_segment, seed=args.seed,
    )
    val_cal_rows, val_cal_groups = _calibration_subset(
        val_rows, real_groups, args.experiment, holdout_groups=holdout_groups
    )
    print(
        f"[2/3] Training on {len(train_examples)} triplets for {epochs} epochs "
        f"(bs={args.batch_size}, lr={lr}, max_len={spec['max_length']})..."
    )

    t_train = time.time()
    train_history = _train_contrastive_epochs(
        model, train_examples, spec, word_segment,
        val_cal_rows, val_cal_groups, ckpt_dir,
        epochs=epochs, batch_size=args.batch_size, lr=lr, seed=args.seed, device=device,
    )
    train_seconds = round(time.time() - t_train, 2)

    # Reload best validation checkpoint for final test evaluation
    print(f"[3/3] Reloading best checkpoint (epoch {train_history['best_epoch']}) and running 4 benchmarks...")
    best_model = SentenceTransformer(str(ckpt_dir), device=device)
    best_model.max_seq_length = spec["max_length"]
    finetuned_metrics = run_full_eval(
        best_model, spec, word_segment,
        real_groups, scale_200["tools"],
        val_rows, test_seen_rows, evals_rows, test_unseen_rows, scale_200_rows,
        experiment=args.experiment,
        holdout_groups=holdout_groups,
        extra_eval_splits=extra_eval_splits,
    )
    print(
        f"  Fine-tuned -> evals R@1={finetuned_metrics['evals_cases']['recall_at_1']:.3f}, "
        f"R@2={finetuned_metrics['evals_cases']['recall_at_2']:.3f}, "
        f"mo_nhom={finetuned_metrics['evals_cases']['simulated_mo_nhom_rate']:.3f}, "
        f"val gen={finetuned_metrics['val']['general_specificity']}, "
        f"unseen R@2={finetuned_metrics['test_unseen_features']['recall_at_2']:.3f}, "
        f"200-tool R@10={finetuned_metrics['test_scale_200']['overall']['tool_r10']:.3f}"
    )
    for _rs in ("test_real_human_clean", "test_real_stt_sim"):
        if _rs in finetuned_metrics:
            _rm = finetuned_metrics[_rs]
            print(
                f"  {_rs} -> R@1={_rm['recall_at_1']:.3f}, R@2={_rm['recall_at_2']:.3f}, "
                f"gen={_rm['general_specificity']}, mo_nhom={_rm['simulated_mo_nhom_rate']:.3f}"
            )

    cal = finetuned_metrics["calibration"]["calibrated"]
    benchmark_summary: Dict[str, Any] = {
        "zero_shot_evals_r1": zero_shot_metrics["evals_cases"]["recall_at_1"],
        "finetuned_evals_r1": finetuned_metrics["evals_cases"]["recall_at_1"],
        "finetuned_evals_r2": finetuned_metrics["evals_cases"]["recall_at_2"],
        "finetuned_test_seen_r1": finetuned_metrics["test_seen"]["recall_at_1"],
        "finetuned_test_seen_r2": finetuned_metrics["test_seen"]["recall_at_2"],
        "finetuned_unseen_r2": finetuned_metrics["test_unseen_features"]["recall_at_2"],
        "finetuned_scale200_r8": finetuned_metrics["test_scale_200"]["overall"]["tool_r8"],
        "finetuned_scale200_r10": finetuned_metrics["test_scale_200"]["overall"]["tool_r10"],
        "simulated_mo_nhom_rate": finetuned_metrics["evals_cases"]["simulated_mo_nhom_rate"],
        "val_general_specificity": finetuned_metrics["val"]["general_specificity"],
    }
    for _rs in ("test_real_human_clean", "test_real_stt_sim"):
        if _rs in finetuned_metrics:
            _rm = finetuned_metrics[_rs]
            benchmark_summary[f"{_rs}_r1"] = _rm["recall_at_1"]
            benchmark_summary[f"{_rs}_r2"] = _rm["recall_at_2"]
            benchmark_summary[f"{_rs}_gen_spec"] = _rm["general_specificity"]
            benchmark_summary[f"{_rs}_mo_nhom"] = _rm["simulated_mo_nhom_rate"]

    router_config = {
        "schema_version": 1,
        "backbone": args.backbone,
        "hf_model_id": spec["hf_id"],
        "experiment": args.experiment,
        "max_length": spec["max_length"],
        "query_prefix": spec["query_prefix"],
        "passage_prefix": spec["passage_prefix"],
        "pooling": "mean",
        "normalize": True,
        "word_segment": word_segment,
        "default_threshold": cal["threshold"],
        "default_margin": cal["margin"],
        "default_top_k": cal["top_k"],
        "best_epoch": train_history["best_epoch"],
        "train_seconds": train_seconds,
        "benchmark_summary": benchmark_summary,
    }
    (out_dir / "router_config.json").write_text(
        json.dumps(router_config, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    report = {
        "run_name": run_name,
        "config": router_config,
        "train_history": train_history,
        "total_wall_seconds": round(time.time() - t0, 2),
        "zero_shot": zero_shot_metrics,
        "finetuned": finetuned_metrics,
    }
    (out_dir / "eval_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"Saved checkpoint + eval_report.json to {out_dir}")


if __name__ == "__main__":
    main()
