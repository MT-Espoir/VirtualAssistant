"""Offline CPU benchmark comparing AllTools vs IndexedTools vs SemanticIndexedTools.

Runs on Windows without API calls or PyTorch:
  - `--model-dir src/models/semantic_router`: benchmarks your fine-tuned ONNX INT8 Bi-Encoder.
  - `--baseline tfidf`: zero-dependency lexical TF-IDF baseline (sanity check before training).

Measures:
  1. Payload chars per turn (AllTools vs IndexedTools vs SemanticIndexedTools) at N=59 and N=200.
  2. Recall@1, Recall@2, Multi-Intent Recall@2, General Specificity, simulated `mo_nhom` rate.
  3. End-to-end single-query routing latency (p50 / p95 ms).
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from train_biencoder import evaluate_group_routing, evaluate_scale_200, read_jsonl  # noqa: E402

_V2_DATA_DIR = REPO_ROOT / "data" / "semantic_router_v2"
DATA_DIR = _V2_DATA_DIR if _V2_DATA_DIR.exists() else (REPO_ROOT / "data" / "semantic_router")


class TfidfBaselineEncoder:
    """Zero-dependency word+char n-gram TF-IDF encoder (matches TextEncoder protocol)."""

    def __init__(self) -> None:
        self._vocab: Dict[str, int] = {}
        self._idf: Optional[np.ndarray] = None

    @staticmethod
    def _tokens(text: str) -> List[str]:
        t = (text or "").lower().replace("đ", "d")
        t_no_acc = "".join(
            ch for ch in unicodedata.normalize("NFD", t)
            if unicodedata.category(ch) != "Mn"
        )
        words = re.findall(r"[a-z0-9_]+", t_no_acc)
        feats = list(words)
        # Add word bigrams + char 3-grams for robustness
        feats.extend(f"{words[i]}_{words[i+1]}" for i in range(len(words) - 1))
        joined = f" {t_no_acc} "
        feats.extend(f"c:{joined[i:i+3]}" for i in range(max(0, len(joined) - 2)))
        return feats

    def fit(self, corpus: Sequence[str]) -> "TfidfBaselineEncoder":
        df: Counter[str] = Counter()
        for doc in corpus:
            for tok in set(self._tokens(doc)):
                df[tok] += 1
        self._vocab = {tok: i for i, tok in enumerate(sorted(df.keys()))}
        n_docs = max(1, len(corpus))
        self._idf = np.array(
            [math.log((1.0 + n_docs) / (1.0 + df[tok])) + 1.0 for tok in sorted(df.keys())],
            dtype=np.float32,
        )
        return self

    def _encode(self, texts: Sequence[str]) -> np.ndarray:
        assert self._idf is not None, "Call fit() before encoding."
        mat = np.zeros((len(texts), len(self._vocab)), dtype=np.float32)
        for row_idx, txt in enumerate(texts):
            counts = Counter(self._tokens(txt))
            for tok, cnt in counts.items():
                col = self._vocab.get(tok)
                if col is not None:
                    mat[row_idx, col] = (1.0 + math.log(cnt)) * self._idf[col]
        norms = np.clip(np.linalg.norm(mat, axis=1, keepdims=True), a_min=1e-12, a_max=None)
        return mat / norms

    def encode_queries(self, texts: Sequence[str]) -> np.ndarray:
        return self._encode(texts)

    def encode_passages(self, texts: Sequence[str]) -> np.ndarray:
        return self._encode(texts)


def _measure_latency(encoder, queries: Sequence[str], runs: int = 40) -> Dict[str, float]:
    sample = list(queries[: min(runs, len(queries))])
    if not sample:
        return {"p50_ms": 0.0, "p95_ms": 0.0}
    for _ in range(3):
        encoder.encode_queries([sample[0]])
    times_ms: List[float] = []
    for i in range(runs):
        q = sample[i % len(sample)]
        t0 = time.perf_counter()
        encoder.encode_queries([q])
        times_ms.append((time.perf_counter() - t0) * 1000.0)
    return {
        "p50_ms": round(float(np.percentile(times_ms, 50)), 2),
        "p95_ms": round(float(np.percentile(times_ms, 95)), 2),
    }


def _estimate_surface_payloads(real_groups, scale_groups, evals_rows, eval_metrics) -> Dict[str, Any]:
    """Compare approximate per-turn spec+directory chars across N=59 and N=200."""
    avg_tool_spec_chars = 390  # measured average across ALICE's 59 tools (~23,150 / 59)
    n_real = sum(len(g["tools"]) for g in real_groups)
    n_scale = sum(len(g["tools"]) for g in scale_groups)

    avg_open_groups = eval_metrics["avg_preopened_groups"]
    avg_tools_per_group_59 = n_real / max(1, len(real_groups))
    avg_tools_per_group_200 = n_scale / max(1, len(scale_groups))

    return {
        "N_59_estimated_tool_chars": {
            "AllTools": n_real * avg_tool_spec_chars,
            "IndexedTools_static_core_23": 23 * avg_tool_spec_chars + len(real_groups) * 160,
            "SemanticIndexedTools_group_mode": round(
                (avg_open_groups * avg_tools_per_group_59 + 1) * avg_tool_spec_chars
                + len(real_groups) * 160
            ),
        },
        "N_200_estimated_tool_chars": {
            "AllTools": n_scale * avg_tool_spec_chars,
            "IndexedTools_static_core_50": 50 * avg_tool_spec_chars + len(scale_groups) * 160,
            "SemanticIndexedTools_tool_top8": round(
                (8 + 1) * avg_tool_spec_chars + len(scale_groups) * 160
            ),
            "SemanticIndexedTools_group_top2": round(
                (avg_open_groups * avg_tools_per_group_200 + 1) * avg_tool_spec_chars
                + len(scale_groups) * 160
            ),
        },
    }


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Offline CPU benchmark for SemanticIndexedTools")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--model-dir", type=Path, default=None, help="Path to ONNX INT8 bundle directory")
    parser.add_argument("--baseline", choices=["tfidf"], default="tfidf")
    parser.add_argument("--threshold", type=float, default=None)
    parser.add_argument("--margin", type=float, default=None)
    parser.add_argument("--general-margin", type=float, default=0.0)
    args = parser.parse_args(argv)

    real_groups = json.loads((args.data_dir / "catalog_groups.json").read_text(encoding="utf-8"))
    scale_200 = json.loads((args.data_dir / "catalog_scale_200.json").read_text(encoding="utf-8"))
    evals_rows = read_jsonl(args.data_dir / "evals_cases.jsonl")
    test_seen_rows = read_jsonl(args.data_dir / "test_seen.jsonl")
    test_unseen_rows = read_jsonl(args.data_dir / "test_unseen_features.jsonl")
    scale_200_rows = read_jsonl(args.data_dir / "test_scale_200.jsonl")

    from agent.semantic_encoder import GENERAL_PASSAGE

    if args.model_dir is not None:
        from agent.semantic_encoder import OnnxBiEncoder
        encoder = OnnxBiEncoder.from_dir(args.model_dir)
        thr = args.threshold if args.threshold is not None else encoder.default_threshold
        mrg = args.margin if args.margin is not None else encoder.default_margin
        label = f"onnx:{args.model_dir.name}"
    else:
        corpus = [g["passage"] for g in real_groups] + [GENERAL_PASSAGE] + [t["passage"] for t in scale_200["tools"]]
        encoder = TfidfBaselineEncoder().fit(corpus)
        thr = args.threshold if args.threshold is not None else 0.08
        mrg = args.margin if args.margin is not None else 0.05
        label = "baseline:tfidf"

    group_names = [g["name"] for g in real_groups]
    g_embs = encoder.encode_passages([g["passage"] for g in real_groups])
    gen_emb = encoder.encode_passages([GENERAL_PASSAGE])[0]
    t200_embs = encoder.encode_passages([t["passage"] for t in scale_200["tools"]])

    eval_q_embs = encoder.encode_queries([r["query"] for r in evals_rows])
    seen_q_embs = encoder.encode_queries([r["query"] for r in test_seen_rows])
    unseen_q_embs = encoder.encode_queries([r["query"] for r in test_unseen_rows])
    s200_q_embs = encoder.encode_queries([r["query"] for r in scale_200_rows])

    eval_res = evaluate_group_routing(
        evals_rows, eval_q_embs, group_names, g_embs, thr, mrg,
        general_emb=gen_emb, general_margin=args.general_margin,
    )
    seen_res = evaluate_group_routing(
        test_seen_rows, seen_q_embs, group_names, g_embs, thr, mrg,
        general_emb=gen_emb, general_margin=args.general_margin,
    )
    unseen_res = evaluate_group_routing(
        test_unseen_rows, unseen_q_embs, group_names, g_embs, thr, mrg,
        general_emb=gen_emb, general_margin=args.general_margin,
    )
    s200_res = evaluate_scale_200(scale_200_rows, s200_q_embs, scale_200["tools"], t200_embs)
    lat = _measure_latency(encoder, [r["query"] for r in evals_rows])
    payloads = _estimate_surface_payloads(real_groups, scale_200["groups"], evals_rows, eval_res)

    out = {
        "encoder": label,
        "threshold": thr,
        "margin": mrg,
        "general_margin": args.general_margin,
        "cpu_latency": lat,
        f"evals_cases_{len(evals_rows)}": {k: v for k, v in eval_res.items() if k != "sample_errors"},
        f"test_seen_{len(test_seen_rows)}": {k: v for k, v in seen_res.items() if k != "sample_errors"},
        f"test_unseen_{len(test_unseen_rows)}": {k: v for k, v in unseen_res.items() if k != "sample_errors"},
        "test_scale_200": s200_res,
        "payload_comparison": payloads,
    }
    optional_splits = [
        ("val", args.data_dir / "val.jsonl"),
        ("test_real_human_clean", args.data_dir / "real_eval" / "test_real_human_clean.jsonl"),
        ("test_real_stt_sim", args.data_dir / "real_eval" / "test_real_stt_sim.jsonl"),
    ]
    for sp_name, sp_path in optional_splits:
        if not sp_path.exists():
            continue
        sp_rows = read_jsonl(sp_path)
        if not sp_rows:
            continue
        sp_embs = encoder.encode_queries([r.get("query") or "" for r in sp_rows])
        sp_res = evaluate_group_routing(
            sp_rows, sp_embs, group_names, g_embs, thr, mrg,
            general_emb=gen_emb, general_margin=args.general_margin,
        )
        out[f"{sp_name}_{len(sp_rows)}"] = {k: v for k, v in sp_res.items() if k != "sample_errors"}
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
