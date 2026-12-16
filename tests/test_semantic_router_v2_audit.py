"""Regression & firewall-safe hygiene tests for Wave 3 Semantic Router fixes & v2 dataset audit."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
ML_DIR = REPO_ROOT / "ml" / "semantic_router"
for p in (SRC_DIR, ML_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from agent.semantic_encoder import format_group_passage, format_tool_passage  # noqa: E402
import audit_dataset as ad  # noqa: E402
import build_dataset as bd  # noqa: E402
import catalog_schema as cs  # noqa: E402
import train_biencoder as tb  # noqa: E402


def test_group_passage_deduplicates_group_name_and_avoids_dangling_parens():
    p = format_group_passage(
        "system",
        "- system: mở/đóng ứng dụng, âm lượng",
        ["keep_awake: Giữ máy không tự ngủ (vd khi đang tải tệp lớn về máy)"],
    )
    assert not p.startswith("nhóm system: system:")
    assert p.startswith("nhóm system: mở/đóng ứng dụng")
    assert p.count("(") == p.count(")")

    tp = format_tool_passage("open_app", "system", "Mở ứng dụng trên máy", "- system: điều khiển hệ thống")
    assert "ngữ cảnh: system:" not in tp


def test_real_and_scale_catalog_hint_parity():
    rg, _ = cs.load_real_catalog()
    sg, st = cs.load_scale_200_catalog()
    assert len(rg) == 13 and len(sg) == 25 and len(st) == 200
    for g in sg:
        assert g["router_hint"].startswith(f"- {g['name']}: ")
        assert not g["passage"].startswith(f"nhóm {g['name']}: {g['name']}:")


def test_per_template_sha256_rng_and_polite_wrap_no_double_giup():
    r1 = bd._seeded_rng(42, "tpl", "system", "mở {app}")
    r2 = bd._seeded_rng(42, "tpl", "system", "mở {app}")
    assert [r1.random() for _ in range(5)] == [r2.random() for _ in range(5)]

    rng = bd._seeded_rng(7, "wrap_probe")
    for _ in range(100):
        wrapped = bd._maybe_wrap_polite_affixes("cập nhật nhiệt độ ngoài trời giúp tôi", rng)
        low = wrapped.lower()
        assert low.count("giúp tôi") <= 1
        assert not ("giúp tôi" in low and "giúp mình" in low)


def test_multi_positive_mask_covers_both_group_and_tool_triplets():
    groups = {
        "system": {"name": "system", "passage": "nhóm system: hệ thống", "tools": ["open_app", "set_volume"]},
        "weather": {"name": "weather", "passage": "nhóm weather: thời tiết", "tools": ["get_weather"]},
        "web": {"name": "web", "passage": "nhóm web: tìm kiếm", "tools": ["open_website"]},
    }
    tools = {
        "open_app": {"name": "open_app", "group": "system", "passage": "công cụ open_app"},
        "get_weather": {"name": "get_weather", "group": "weather", "passage": "công cụ get_weather"},
        "open_website": {"name": "open_website", "group": "web", "passage": "công cụ open_website"},
    }
    rows = [{
        "id": "mi-1",
        "query": "mở Chrome rồi xem thời tiết hôm nay",
        "positive_groups": ["system", "weather"],
        "positive_tools": ["open_app", "get_weather"],
        "hard_negative_groups": ["web"],
        "hard_negative_tools": ["open_website"],
    }]
    exs = tb.build_training_examples(rows, groups, tools, "", "", False, seed=42)
    g_exs = [e for e in exs if e["pos_key"].startswith("G:")]
    t_exs = [e for e in exs if e["pos_key"].startswith("T:")]
    assert len(g_exs) == 2 and len(t_exs) == 2
    for ge in g_exs:
        assert set(ge["all_pos"]) == {"nhóm system: hệ thống", "nhóm weather: thời tiết"}
    for te in t_exs:
        assert set(te["all_pos"]) == {"công cụ open_app", "công cụ get_weather"}
        assert te["neg"] == "công cụ open_website"


def test_evaluate_scale_200_reports_tool_r8():
    tools = [{"name": f"t{i}", "group": "g1"} for i in range(12)]
    t_embs = np.eye(12, dtype=np.float32)
    # Query ranks target t8 at position 8 (0-indexed 7 -> inside top-8) and t9 at position 9 (0-indexed 8 -> outside top-8, inside top-10)
    q1 = np.array([10, 9, 8, 7, 6, 5, 4, 3, 2, 1, 0, 0], dtype=np.float32)
    queries = [
        {"positive_tools": ["t7"], "positive_groups": ["g1"], "is_real_tool": True},
        {"positive_tools": ["t8"], "positive_groups": ["g1"], "is_real_tool": False},
    ]
    q_embs = np.stack([q1, q1], axis=0)
    res = tb.evaluate_scale_200(queries, q_embs, tools, t_embs)
    assert res["overall"]["tool_r8"] == 0.5
    assert res["overall"]["tool_r10"] == 1.0


def test_v2_dataset_audit_hygiene_and_firewall():
    v2_dir = REPO_ROOT / "data" / "semantic_router_v2"
    if not (v2_dir / "dataset_stats.json").exists():
        pytest.skip("data/semantic_router_v2 not built in this environment")

    report = ad.run_audit(v2_dir, repro_check=False)
    crit = report["criteria_7_3_summary"]
    assert crit["1a_jaccard_train_vs_eval_and_val_vs_test_lt_0.55"] == "MET"
    assert crit["1b_jaccard_frozen_v1_test_vs_test_lt_0.55"] == "NOT MET (bị khoá bởi 2.1)"
    assert crit["1c_semantic_embedding_near_dup"] == "NOT MET (fallback)"
    assert crit["2a_holdout_zero_contamination_and_4_lgo_folds_created"] == "MET"
    assert crit["3_all_59_real_tools_ge_5_and_guard_drop_logged"] == "MET"
    assert crit["4_general_ratio_35_45_diverse_and_followup_diag"] == "MET"
    assert crit["5a_tool_level_hard_negatives_and_multi_positive_mask"] == "MET"
    assert crit["5b_neural_retriever_mined_hard_negatives"] == "NOT MET (fallback)"
    assert crit["6_label_conflict_hygiene"] == "MET"

    # Firewall invariant: serialized audit report must never expose raw query strings
    dumped = json.dumps(report, ensure_ascii=False)
    assert '"query"' not in dumped

    # B1 invariant: frozen v1 test splits in v2 must match v1 byte-for-byte, and retained val rows must match v1 fields 100%
    v1_dir = REPO_ROOT / "data" / "semantic_router"
    if v1_dir.exists():
        for fname in ("test_seen.jsonl", "test_unseen_features.jsonl", "evals_cases.jsonl", "test_scale_200.jsonl"):
            assert ad.sha256_file(v2_dir / fname) == ad.sha256_file(v1_dir / fname), f"Frozen v1 modified: {fname}"
        v1_val_by_id = {r["id"]: r for r in ad.read_jsonl(v1_dir / "val.jsonl")}
        for vr in ad.read_jsonl(v2_dir / "val.jsonl"):
            assert vr == v1_val_by_id[vr["id"]], f"Retained val row modified: {vr['id']}"


def test_strip_aug_affixes_strips_vad_fillers_and_empty_query_surface():
    assert ad.strip_aug_affixes("ờ ờ tắt webcam giúp tôi đi") == "tắt webcam"
    assert bd.strip_aug_affixes("ừm giảm độ sáng màn hình nhé") == "giảm độ sáng màn hình"
    assert ad.strip_aug_affixes("ok nha!") == "ok"
    assert bd.strip_aug_affixes("ok nha!") == "ok"

    from conftest import full_registry, full_report
    from agent.semantic_surface import SemanticIndexedTools

    class _DummyEnc:
        default_threshold = 0.5
        default_margin = 0.1
        default_top_k = 2
        def encode_passages(self, texts):
            return np.ones((len(texts), 4), dtype=np.float32)
        def encode_queries(self, texts):
            return np.ones((len(texts), 4), dtype=np.float32)

    reg = full_registry()
    rep = full_report()
    surf = SemanticIndexedTools("BASE", rep, _DummyEnc())
    sys_p, specs = surf.select("", reg)
    assert sys_p == surf.base_system()
    assert len(specs) == 1

