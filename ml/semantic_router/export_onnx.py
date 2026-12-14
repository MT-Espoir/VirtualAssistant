"""Export a fine-tuned Contrastive Bi-Encoder checkpoint to a torch-free INT8 ONNX bundle.

Outputs a drop-in directory (default: `src/models/semantic_router/`) containing:
  - `model_int8.onnx`      Dynamic INT8 quantized ONNX encoder
  - `tokenizer.json`       Fast HuggingFace tokenizer (for E5/XLM-R) OR
    `vocab.txt` + `bpe.codes` (for PhoBERT — loaded by pure-Python BPE in semantic_encoder.py)
  - `router_config.json`   Metadata + calibrated threshold/margin + parity/latency benchmarks

Also verifies:
  1. Numerical parity: mean cosine similarity between PyTorch embeddings and ONNX INT8 >= 0.98.
  2. CPU inference latency (p50 / p95 ms) over realistic Vietnamese queries.
"""

from __future__ import annotations

import argparse
import json
import shutil
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BUNDLE_DIR = REPO_ROOT / "src" / "models" / "semantic_router"

_PARITY_QUERIES = [
    "tăng âm lượng máy tính lên 60 phần trăm",
    "quanh đây có quán cà phê yên tĩnh nhiều cây không",
    "tìm hiểu thông tin lịch sử về chuỗi cà phê Highlands",
    "nhắc tôi họp nhóm lúc 3 giờ chiều mai",
    "thêm việc mua sữa vào danh sách cần làm",
    "tạm dừng video đang phát trên trình duyệt Chrome",
    "nhiệt độ trong phòng hiện tại bao nhiêu độ",
    "tắt webcam nhận diện khuôn mặt của Alice ngay",
    "nhóm place: tìm ĐỊA ĐIỂM THẬT ngoài đời — quán ăn/cà phê/ATM/hiệu thuốc/cây xăng gần đây, hoặc hỏi một chỗ cụ thể ở đâu | công cụ: find_nearby: Tìm địa điểm theo loại hoặc gần đây; find_place: Tìm thông tin và địa chỉ của một địa điểm cụ thể; research_places: Nghiên cứu đa nguồn để gợi ý địa điểm theo mô tả phong cách",
    "công cụ browser_media_control (nhóm browser): Điều khiển phát/tạm dừng, tua tới/lùi, phát lại hoặc chỉnh âm lượng video đang phát trong Chrome | ngữ cảnh: browser: điều khiển video/nhạc ĐANG phát sẵn trên Chrome — tạm dừng, phát tiếp, PHÁT LẠI, tua tới/lùi",
]


def _mean_pool_l2(last_hidden: np.ndarray, attention_mask: np.ndarray) -> np.ndarray:
    mask = attention_mask[:, :, None].astype(np.float32)
    summed = (last_hidden * mask).sum(axis=1)
    denom = np.clip(mask.sum(axis=1), a_min=1e-9, a_max=None)
    pooled = summed / denom
    norms = np.clip(np.linalg.norm(pooled, axis=1, keepdims=True), a_min=1e-12, a_max=None)
    return (pooled / norms).astype(np.float32)


def export_bundle(
    run_dir: Path,
    bundle_dir: Path,
    opset: int = 17,
    keep_fp32: bool = False,
    val_jsonl: Optional[Path] = None,
) -> Dict[str, Any]:
    import onnxruntime as ort
    import torch
    from onnxruntime.quantization import QuantType, quantize_dynamic
    from sentence_transformers import SentenceTransformer
    from transformers import AutoModel, AutoTokenizer

    ckpt_dir = run_dir / "checkpoint"
    cfg_path = run_dir / "router_config.json"
    if not ckpt_dir.exists():
        raise FileNotFoundError(f"Checkpoint directory not found: {ckpt_dir}")
    router_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

    bundle_dir.mkdir(parents=True, exist_ok=True)
    fp32_path = bundle_dir / "model_fp32.onnx"
    int8_path = bundle_dir / "model_int8.onnx"

    # 1. Load HF AutoModel + Tokenizer from the saved SentenceTransformer checkpoint
    print(f"[1/4] Loading checkpoint from {ckpt_dir}...")
    hf_model = AutoModel.from_pretrained(str(ckpt_dir))
    hf_model.eval()
    hf_model.to("cpu")
    tokenizer = AutoTokenizer.from_pretrained(str(ckpt_dir))

    # Save tokenizer artifacts into bundle_dir
    tokenizer.save_pretrained(str(bundle_dir))
    has_fast_json = (bundle_dir / "tokenizer.json").exists()
    if has_fast_json:
        router_cfg["tokenizer_format"] = "hf_fast_json"
    elif (bundle_dir / "vocab.txt").exists() and (bundle_dir / "bpe.codes").exists():
        router_cfg["tokenizer_format"] = "phobert_bpe"
    else:
        raise RuntimeError(f"Unsupported tokenizer artifacts exported to {bundle_dir}")

    # 2. Export FP32 ONNX graph: (input_ids, attention_mask) -> last_hidden_state
    print(f"[2/4] Exporting FP32 ONNX (opset={opset})...")

    class _EncoderWrapper(torch.nn.Module):
        def __init__(self, base):
            super().__init__()
            self.base = base

        def forward(self, input_ids: torch.Tensor, attention_mask: torch.Tensor) -> torch.Tensor:
            out = self.base(input_ids=input_ids, attention_mask=attention_mask)
            return out.last_hidden_state

    wrapper = _EncoderWrapper(hf_model).eval()
    dummy = tokenizer(
        ["mở ứng dụng chrome giúp tôi"],
        padding=True,
        truncation=True,
        max_length=int(router_cfg.get("max_length", 256)),
        return_tensors="pt",
    )

    with torch.no_grad():
        torch.onnx.export(
            wrapper,
            (dummy["input_ids"], dummy["attention_mask"]),
            str(fp32_path),
            input_names=["input_ids", "attention_mask"],
            output_names=["last_hidden_state"],
            dynamic_axes={
                "input_ids": {0: "batch", 1: "seq"},
                "attention_mask": {0: "batch", 1: "seq"},
                "last_hidden_state": {0: "batch", 1: "seq"},
            },
            opset_version=opset,
            do_constant_folding=True,
        )

    # 3. Dynamic INT8 quantization (MatMul weights -> INT8 for fast CPU execution)
    print("[3/4] Applying Dynamic INT8 quantization...")
    quantize_dynamic(
        model_input=str(fp32_path),
        model_output=str(int8_path),
        weight_type=QuantType.QInt8,
        op_types_to_quantize=["MatMul"],
    )

    fp32_mb = round(fp32_path.stat().st_size / (1024 * 1024), 2)
    int8_mb = round(int8_path.stat().st_size / (1024 * 1024), 2)

    # 4. Verify Numerical Parity & Measure CPU Latency
    print("[4/4] Verifying PyTorch vs ONNX INT8 numerical parity & CPU latency...")
    st_model = SentenceTransformer(str(ckpt_dir), device="cpu")
    q_prefix = router_cfg.get("query_prefix", "")
    word_seg = bool(router_cfg.get("word_segment", False))

    prep_queries: List[str] = []
    for q in _PARITY_QUERIES:
        txt = q
        if word_seg:
            try:
                from pyvi import ViTokenizer
                txt = ViTokenizer.tokenize(txt)
            except ImportError:
                pass
        prep_queries.append(f"{q_prefix}{txt}")

    pt_embs = np.asarray(
        st_model.encode(prep_queries, normalize_embeddings=True, convert_to_numpy=True),
        dtype=np.float32,
    )

    sess_opts = ort.SessionOptions()
    sess_opts.intra_op_num_threads = 4
    sess_opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    sess = ort.InferenceSession(str(int8_path), sess_options=sess_opts, providers=["CPUExecutionProvider"])

    enc = tokenizer(
        prep_queries,
        padding=True,
        truncation=True,
        max_length=int(router_cfg.get("max_length", 256)),
        return_tensors="np",
    )
    ort_out = sess.run(
        ["last_hidden_state"],
        {
            "input_ids": enc["input_ids"].astype(np.int64),
            "attention_mask": enc["attention_mask"].astype(np.int64),
        },
    )[0]
    onnx_embs = _mean_pool_l2(ort_out, enc["attention_mask"])

    cos_sims = np.sum(pt_embs * onnx_embs, axis=1)
    mean_cos = float(np.mean(cos_sims))
    min_cos = float(np.min(cos_sims))

    # Measure single-query CPU latency (warmup + 40 timed runs)
    single_enc = tokenizer(
        [prep_queries[0]],
        padding=True,
        truncation=True,
        max_length=int(router_cfg.get("max_length", 256)),
        return_tensors="np",
    )
    ort_in = {
        "input_ids": single_enc["input_ids"].astype(np.int64),
        "attention_mask": single_enc["attention_mask"].astype(np.int64),
    }
    for _ in range(5):
        sess.run(["last_hidden_state"], ort_in)

    lat_ms: List[float] = []
    max_len_cfg = int(router_cfg.get("max_length", 256))
    for i in range(40):
        q_i = prep_queries[i % len(prep_queries)]
        t0 = time.perf_counter()
        e_i = tokenizer([q_i], padding=True, truncation=True, max_length=max_len_cfg, return_tensors="np")
        o_i = sess.run(
            ["last_hidden_state"],
            {"input_ids": e_i["input_ids"].astype(np.int64), "attention_mask": e_i["attention_mask"].astype(np.int64)},
        )[0]
        _mean_pool_l2(o_i, e_i["attention_mask"])
        lat_ms.append((time.perf_counter() - t0) * 1000.0)

    p50_ms = round(float(np.percentile(lat_ms, 50)), 2)
    p95_ms = round(float(np.percentile(lat_ms, 95)), 2)

    val_parity: Dict[str, Any] = {}
    if val_jsonl is not None and val_jsonl.exists():
        val_queries = [
            json.loads(ln)["query"]
            for ln in val_jsonl.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        if val_queries:
            v_prep = []
            for q in val_queries:
                txt = q
                if word_seg:
                    try:
                        from pyvi import ViTokenizer
                        txt = ViTokenizer.tokenize(txt)
                    except ImportError:
                        pass
                v_prep.append(f"{q_prefix}{txt}")
            v_pt = np.asarray(
                st_model.encode(v_prep, normalize_embeddings=True, convert_to_numpy=True),
                dtype=np.float32,
            )
            v_enc = tokenizer(v_prep, padding=True, truncation=True, max_length=max_len_cfg, return_tensors="np")
            v_ort = sess.run(
                ["last_hidden_state"],
                {
                    "input_ids": v_enc["input_ids"].astype(np.int64),
                    "attention_mask": v_enc["attention_mask"].astype(np.int64),
                },
            )[0]
            v_onnx = _mean_pool_l2(v_ort, v_enc["attention_mask"])
            v_cos = np.sum(v_pt * v_onnx, axis=1)
            # Top-1 neighbor agreement among queries/probes
            pt_nn = np.argmax(v_pt @ onnx_embs.T, axis=1)
            ox_nn = np.argmax(v_onnx @ onnx_embs.T, axis=1)
            val_parity = {
                "val_n": len(val_queries),
                "val_mean_cosine": round(float(np.mean(v_cos)), 5),
                "val_min_cosine": round(float(np.min(v_cos)), 5),
                "val_top1_probe_agreement": round(float(np.mean(pt_nn == ox_nn)), 4),
            }

    if not keep_fp32 and fp32_path.exists():
        fp32_path.unlink()

    router_cfg["onnx_file"] = "model_int8.onnx"
    router_cfg["export_metrics"] = {
        "fp32_size_mb": fp32_mb,
        "int8_size_mb": int8_mb,
        "size_reduction_pct": round((1.0 - int8_mb / max(fp32_mb, 1e-6)) * 100.0, 1),
        "parity_mean_cosine": round(mean_cos, 5),
        "parity_min_cosine": round(min_cos, 5),
        "cpu_p50_ms": p50_ms,
        "cpu_p95_ms": p95_ms,
        **val_parity,
    }
    (bundle_dir / "router_config.json").write_text(
        json.dumps(router_cfg, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(
        f"Bundle ready at {bundle_dir}\n"
        f"  Size: {fp32_mb} MB (FP32) -> {int8_mb} MB (INT8)\n"
        f"  Parity (PyTorch vs ONNX INT8): mean_cos={mean_cos:.5f}, min_cos={min_cos:.5f}\n"
        f"  CPU latency (single query): p50={p50_ms} ms, p95={p95_ms} ms"
    )
    if mean_cos < 0.98 or min_cos < 0.95:
        print("WARNING: cosine parity below gate (mean<0.98 or min<0.95) — inspect quantization sensitivity.")
    return router_cfg


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Export fine-tuned Bi-Encoder to INT8 ONNX bundle")
    parser.add_argument("--run-dir", type=Path, required=True, help="Directory produced by train_biencoder.py")
    parser.add_argument("--bundle-dir", type=Path, default=DEFAULT_BUNDLE_DIR)
    parser.add_argument("--opset", type=int, default=17)
    parser.add_argument("--keep-fp32", action="store_true")
    parser.add_argument("--val-jsonl", type=Path, default=None, help="Optional val.jsonl for full split parity check")
    args = parser.parse_args(argv)
    export_bundle(
        args.run_dir,
        args.bundle_dir,
        opset=args.opset,
        keep_fp32=args.keep_fp32,
        val_jsonl=args.val_jsonl,
    )


if __name__ == "__main__":
    main()
