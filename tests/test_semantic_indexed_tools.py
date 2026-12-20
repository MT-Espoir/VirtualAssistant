"""Tests for SemanticIndexedTools, torch-free ONNX encoder utilities, config wiring, and dataset hygiene."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from conftest import full_registry, full_report  # noqa: E402
from agent.agent import Agent  # noqa: E402
from agent.semantic_encoder import (  # noqa: E402
    GENERAL_PASSAGE,
    PhobertBpeTokenizer,
    SemanticEncoderUnavailableError,
    _mean_pool_l2,
    format_group_passage,
    format_tool_passage,
    load_semantic_encoder,
)
from agent.surface import IndexedTools, MO_NHOM  # noqa: E402
from agent.semantic_surface import (  # noqa: E402
    SemanticIndexedTools,
    build_semantic_indexed_surface,
)
from llm.client import AssistantTurn, ToolCall  # noqa: E402
from utils.config import Config  # noqa: E402


class _MockBiEncoder:
    """Deterministic controllable Bi-Encoder implementing the TextEncoder protocol.

    Maps each passage to a one-hot basis vector indexed by its group/tool token, and maps
    each query to an explicit weighted vector passed via `query_weights`.
    """

    default_threshold = 0.50
    default_margin = 0.10
    default_top_k = 2

    def __init__(self, query_weights: dict[str, dict[str, float]], dim_keys: list[str]):
        self.query_weights = query_weights
        self.key_to_idx = {k: i for i, k in enumerate(dim_keys)}
        self.dim = len(dim_keys)

    def encode_passages(self, texts):
        mat = np.zeros((len(texts), self.dim), dtype=np.float32)
        for i, txt in enumerate(texts):
            # Extract either `nhóm <name>:` or `công cụ <name> (`
            key = None
            if txt.startswith("nhóm "):
                key = txt.split("nhóm ", 1)[1].split(":", 1)[0].strip()
            elif txt.startswith("công cụ "):
                key = txt.split("công cụ ", 1)[1].split("(", 1)[0].strip()
            if key in self.key_to_idx:
                mat[i, self.key_to_idx[key]] = 1.0
        return mat

    def encode_queries(self, texts):
        mat = np.zeros((len(texts), self.dim), dtype=np.float32)
        for i, txt in enumerate(texts):
            weights = self.query_weights.get(txt, {})
            for k, w in weights.items():
                if k in self.key_to_idx:
                    mat[i, self.key_to_idx[k]] = float(w)
        return mat


class _ScriptedLLM:
    def __init__(self, turns):
        self.turns = list(turns)
        self.i = 0
        self.seen_tools = []
        self.seen_systems = []

    def generate(self, *, system, messages, tools):
        self.seen_systems.append(system)
        self.seen_tools.append([s["name"] for s in tools])
        turn = self.turns[min(self.i, len(self.turns) - 1)]
        self.i += 1
        return turn


def _make_surface(query_weights, **kwargs):
    reg = full_registry()
    rep = full_report()
    if kwargs.get("mode") == "tool":
        dim_keys = list(reg.names())
    else:
        dim_keys = [f.name for f in rep.loaded if f.tools]
    enc = _MockBiEncoder(query_weights, dim_keys)
    surface = SemanticIndexedTools("BASE PROMPT", rep, enc, **kwargs)
    return reg, rep, surface


# --------------------------------------------------------------------------- #
# 1. Prefix stability & append-only invariants                                #
# --------------------------------------------------------------------------- #

def test_semantic_prefix_is_byte_identical_across_different_queries():
    reg, _, surface = _make_surface({
        "tăng âm lượng": {"system": 0.90},
        "thời tiết hôm nay": {"weather": 0.88},
        "chào buổi sáng": {"system": 0.15, "weather": 0.12},
    })
    sys_a, specs_a = surface.select("tăng âm lượng", reg)
    sys_b, specs_b = surface.select("thời tiết hôm nay", reg)
    sys_c, specs_c = surface.select("chào buổi sáng", reg)

    base = surface.base_system()
    assert sys_a.startswith(base)
    assert sys_b.startswith(base)
    assert sys_c == base

    # Fixed prefix `[mo_nhom]` (core=()) must stay identical at index 0
    assert specs_a[0] == specs_b[0] == specs_c[0]
    assert specs_a[0]["name"] == MO_NHOM
    assert len(specs_c) == 1  # chitchat opens ZERO extra groups


def test_semantic_single_intent_preopens_group_and_prompt():
    reg, _, surface = _make_surface({
        "tăng âm lượng": {"system": 0.85, "weather": 0.30},
    })
    sys_prompt, specs = surface.select("tăng âm lượng", reg)
    names = [s["name"] for s in specs]

    assert names[0] == MO_NHOM
    assert "set_volume" in names
    assert "get_weather" not in names
    assert surface.last_routing["preopened_groups"] == ["system"]
    assert "set_volume" in surface.last_routing["preopened_tools"]
    # Privacy R5: raw user text must never be stored in telemetry
    assert "tăng âm lượng" not in json.dumps(surface.last_routing, ensure_ascii=False)
    assert len(sys_prompt) > len(surface.base_system())


def test_semantic_multi_intent_preopens_two_groups_within_margin():
    reg, _, surface = _make_surface({
        "mở Chrome rồi xem thời tiết": {"system": 0.82, "weather": 0.76, "web": 0.40},
    }, top_k=2, threshold=0.50, margin=0.10)
    _, specs = surface.select("mở Chrome rồi xem thời tiết", reg)
    names = {s["name"] for s in specs}

    assert surface.last_routing["preopened_groups"] == ["system", "weather"]
    assert "open_app" in names
    assert "get_weather" in names
    assert "play_youtube" not in names


# --------------------------------------------------------------------------- #
# 2. Fallback `mo_nhom` & anti-duplication invariants                         #
# --------------------------------------------------------------------------- #

def test_semantic_miss_falls_back_cleanly_via_mo_nhom_in_agent_loop():
    """Even when Bi-Encoder opens the wrong group, Agent + LLM recovers via `mo_nhom`."""
    reg, _, surface = _make_surface({
        "quanh đây có quán phở không": {"web": 0.75, "place": 0.30},
    })
    llm = _ScriptedLLM([
        AssistantTurn(tool_calls=[ToolCall(id="c1", name=MO_NHOM, arguments={"nhom": "place"})]),
        AssistantTurn(text="Đã mở nhóm địa điểm xong."),
    ])
    Agent(llm, reg, surface=surface).run("quanh đây có quán phở không")

    assert len(llm.seen_tools) == 2
    round1, round2 = llm.seen_tools
    assert "find_nearby" not in round1
    assert "find_nearby" in round2
    # Append-only prefix invariant: round2 starts with exact round1 list
    assert round2[: len(round1)] == round1
    assert len(round2) == len(set(round2))  # zero duplicate specs


def test_semantic_reopening_preopened_group_does_not_duplicate_specs_or_prompt():
    reg, _, surface = _make_surface({
        "tăng âm lượng": {"system": 0.90},
    })
    _, specs = surface.select("tăng âm lượng", reg)
    assert "set_volume" in {s["name"] for s in specs}

    # Redundant `mo_nhom("system")` must return None (no duplicate specs)
    assert surface.expand(MO_NHOM, {"nhom": "system"}, reg) is None
    # And handler must return short confirmation without repeating group instruction
    msg = surface._mo_nhom("system")
    assert "Đã mở nhóm system" in msg
    assert "\n" not in msg


# --------------------------------------------------------------------------- #
# 3. 200-tool scaling: `mode="tool"` direct tool retrieval + partial expand   #
# --------------------------------------------------------------------------- #

def test_semantic_tool_mode_preopens_top_tools_and_partial_expand_avoids_dups():
    reg, _, surface = _make_surface(
        {
            "chỉnh âm lượng và độ sáng": {
                "set_volume": 0.92,
                "set_brightness": 0.87,
                "get_weather": 0.20,
            }
        },
        mode="tool",
        tool_top_k=2,
        threshold=0.50,
    )
    _, specs = surface.select("chỉnh âm lượng và độ sáng", reg)
    names = [s["name"] for s in specs]
    assert names[0] == MO_NHOM
    assert set(names[1:]) == {"set_volume", "set_brightness"}
    # Group `system` has 12 tools, only 2 pre-opened -> calling `mo_nhom("system")`
    # must append ONLY the remaining 10 tools with ZERO duplicates!
    added = surface.expand(MO_NHOM, {"nhom": "system"}, reg)
    assert added is not None
    added_names = [s["name"] for s in added]
    assert "set_volume" not in added_names
    assert "set_brightness" not in added_names
    assert "open_app" in added_names
    # Group instruction was already sent in select() -> _mo_nhom must not repeat it
    assert "\n" not in surface._mo_nhom("system")


# --------------------------------------------------------------------------- #
# 4. Graceful degradation & config wiring (R2, R3, R4)                        #
# --------------------------------------------------------------------------- #

def test_semantic_encoder_runtime_error_degrades_safely_to_base_indexed():
    class _BrokenEncoder:
        default_threshold = 0.5
        default_margin = 0.1
        default_top_k = 2

        def encode_passages(self, texts):
            raise RuntimeError("boom")

        def encode_queries(self, texts):
            raise RuntimeError("boom")

    reg = full_registry()
    rep = full_report()
    surface = SemanticIndexedTools("BASE", rep, _BrokenEncoder())
    sys_prompt, specs = surface.select("mở chrome", reg)
    assert sys_prompt == surface.base_system()
    assert [s["name"] for s in specs] == [MO_NHOM]
    assert surface.last_routing["fallback_error"] == "RuntimeError"


def test_build_semantic_indexed_surface_falls_back_when_model_missing(tmp_path):
    cfg = Config()
    cfg.SEMANTIC_ROUTER_MODEL_DIR = str(tmp_path / "does_not_exist")
    rep = full_report()
    surface = build_semantic_indexed_surface("BASE", rep, cfg)
    assert isinstance(surface, IndexedTools)
    assert not isinstance(surface, SemanticIndexedTools)


def test_config_surface_mode_supports_semantic_indexed_without_changing_auto():
    c = Config()
    c.LLM_PROVIDER = "gemini"
    c.ROUTER_MODE = "auto"
    c.TOOL_SURFACE = "auto"
    assert c.surface_mode() == "all"

    c.TOOL_SURFACE = "semantic_indexed"
    assert c.surface_mode() == "semantic_indexed"

    # Explicit semantic_indexed overrides auto router even on ollama
    c.LLM_PROVIDER = "ollama"
    assert c.surface_mode() == "semantic_indexed"


# --------------------------------------------------------------------------- #
# 5. Pure-Python PhoBERT BPE tokenizer, pooling & train-serve parity          #
# --------------------------------------------------------------------------- #

def test_phobert_bpe_tokenizer_and_mean_pool_l2(tmp_path):
    (tmp_path / "vocab.txt").write_text(
        "mở 100\nch@@ 90\nrome 80\nchrome 70\n", encoding="utf-8"
    )
    (tmp_path / "bpe.codes").write_text(
        "c h\nch r\nchr o\nchro m\nchrom e</w>\nm ở</w>\n", encoding="utf-8"
    )
    tok = PhobertBpeTokenizer(tmp_path / "vocab.txt", tmp_path / "bpe.codes", max_length=16)
    ids, mask = tok.encode_batch(["mở chrome", "mở"])

    assert ids.shape == mask.shape == (2, 4)
    assert ids[0].tolist() == [0, 4, 7, 2]  # <s>, mở, chrome, </s>
    assert ids[1].tolist() == [0, 4, 2, 1]  # <s>, mở, </s>, <pad>
    assert mask[1].tolist() == [1, 1, 1, 0]

    hidden = np.array([
        [[1.0, 0.0], [3.0, 0.0], [2.0, 0.0], [99.0, 99.0]],
    ], dtype=np.float32)
    attn = np.array([[1, 1, 1, 0]], dtype=np.int64)
    pooled = _mean_pool_l2(hidden, attn)
    # Pad token (99, 99) must be ignored by mask -> unit vector [1, 0]
    np.testing.assert_allclose(pooled, np.array([[1.0, 0.0]], dtype=np.float32), atol=1e-5)


def test_load_semantic_encoder_raises_clean_error_when_missing(tmp_path):
    with pytest.raises(SemanticEncoderUnavailableError):
        load_semantic_encoder(tmp_path / "missing_bundle")


def test_train_serve_passage_formatters_are_identical():
    ml_dir = REPO_ROOT / "ml" / "semantic_router"
    if str(ml_dir) not in sys.path:
        sys.path.insert(0, str(ml_dir))
    import catalog_schema

    assert catalog_schema.format_group_passage is format_group_passage
    assert catalog_schema.format_tool_passage is format_tool_passage


# --------------------------------------------------------------------------- #
# 6. Generated dataset hygiene & zero-leakage regression checks               #
# --------------------------------------------------------------------------- #

def test_generated_dataset_zero_leakage_and_unseen_holdout_purity():
    data_dir = REPO_ROOT / "data" / "semantic_router"
    stats_path = data_dir / "dataset_stats.json"
    if not stats_path.exists():
        pytest.skip("dataset_stats.json not generated yet")

    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    assert stats["catalog"]["real_groups"] == 13
    assert stats["catalog"]["real_tools"] == 59
    assert stats["catalog"]["scale_200_tools"] == 200
    assert stats["real_tool_coverage"] == 59
    assert stats["real_tool_min_train_count"] >= 5
    assert stats["scale_200_unique_tools"] == 200
    assert stats["max_slot_inflation"] <= 3.5
    assert stats["asr_diacritic_retention_ratio"] >= 0.70
    assert stats["splits"]["val"] >= 150
    assert stats["splits"]["test_seen"] >= 200
    assert stats["splits"]["test_unseen_features"] >= 60

    for split_name, ratio in stats["general_near_miss_ratio"].items():
        assert ratio >= 0.50, f"Low near-miss ratio in {split_name}: {ratio}"

    for check_name, val in stats["leakage_checks"].items():
        if check_name.endswith("_exact_overlap"):
            assert val == 0, f"Exact leakage found in {check_name}"
        elif check_name.endswith("_max_jaccard"):
            assert val < 0.55, f"Jaccard leakage found in {check_name}: {val}"

    holdout = set(stats["unseen_holdout_groups"])
    assert holdout == {"iot", "camera", "activity"}
    with (data_dir / "train_holdout_unseen.jsonl").open("r", encoding="utf-8") as f:
        for line in f:
            row = json.loads(line)
            assert not (set(row["positive_groups"]) & holdout)
            assert not (set(row["hard_negative_groups"]) & holdout)

    # Zero Gmail/Calendar queries mislabeled to contact tools across all splits
    contact_tools = {"save_contact", "find_contact", "list_contacts", "remove_contact"}
    for fname in ("train.jsonl", "val.jsonl", "test_seen.jsonl"):
        with (data_dir / fname).open("r", encoding="utf-8") as f:
            for line in f:
                row = json.loads(line)
                q = row["query"].lower()
                if "pim" in row["positive_groups"] and any(
                    k in q for k in ("gmail", "gờ meo", "calendar", "hộp thư", "email mới", "soạn")
                ):
                    assert not (set(row["positive_tools"]) & contact_tools), (
                        f"Mislabeled Gmail/Calendar tool in {fname}:{row['id']}: {row['positive_tools']}"
                    )


def test_passage_word_ceilings_fit_256_token_budget():
    ml_dir = REPO_ROOT / "ml" / "semantic_router"
    if str(ml_dir) not in sys.path:
        sys.path.insert(0, str(ml_dir))
    import catalog_schema

    rg, _ = catalog_schema.load_real_catalog()
    _, st = catalog_schema.load_scale_200_catalog()
    assert all(len(g["passage"].split()) <= 140 for g in rg)
    assert all(len(t["passage"].split()) <= 110 for t in st)


def test_semantic_general_sentinel_blocks_false_preopen():
    class _SentinelMockEncoder(_MockBiEncoder):
        def encode_passages(self, texts):
            mat = np.zeros((len(texts), self.dim + 1), dtype=np.float32)
            for i, txt in enumerate(texts):
                if txt == GENERAL_PASSAGE:
                    mat[i, self.dim] = 1.0
                elif txt.startswith("nhóm "):
                    key = txt.split("nhóm ", 1)[1].split(":", 1)[0].strip()
                    if key in self.key_to_idx:
                        mat[i, self.key_to_idx[key]] = 1.0
            return mat

        def encode_queries(self, texts):
            mat = np.zeros((len(texts), self.dim + 1), dtype=np.float32)
            for i, txt in enumerate(texts):
                for k, w in self.query_weights.get(txt, {}).items():
                    if k == "__general__":
                        mat[i, self.dim] = float(w)
                    elif k in self.key_to_idx:
                        mat[i, self.key_to_idx[k]] = float(w)
            return mat

    reg = full_registry()
    rep = full_report()
    dim_keys = [f.name for f in rep.loaded if f.tools]
    enc = _SentinelMockEncoder(
        {"tại sao trời mưa hay buồn": {"weather": 0.72, "__general__": 0.81}},
        dim_keys,
    )
    surface = SemanticIndexedTools("BASE", rep, enc, threshold=0.50)
    _, specs = surface.select("tại sao trời mưa hay buồn", reg)
    assert [s["name"] for s in specs] == [MO_NHOM]
    assert surface.last_routing["preopened_groups"] == []
    assert surface.last_routing["general_score"] == pytest.approx(0.81, abs=1e-3)


def test_onnx_encoder_raises_when_word_segment_true_and_pyvi_missing(tmp_path, monkeypatch):
    import builtins

    (tmp_path / "router_config.json").write_text(
        json.dumps({"word_segment": True, "onnx_file": "model_int8.onnx"}), encoding="utf-8"
    )
    (tmp_path / "model_int8.onnx").write_bytes(b"stub")
    (tmp_path / "tokenizer.json").write_text("{}", encoding="utf-8")

    real_import = builtins.__import__

    def _fake_import(name, *args, **kwargs):
        if name == "pyvi" or name.startswith("pyvi."):
            raise ImportError("no pyvi")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _fake_import)
    with pytest.raises(SemanticEncoderUnavailableError, match="pyvi"):
        load_semantic_encoder(tmp_path)


def test_unique_positive_batch_sampler_and_general_triplets():
    ml_dir = REPO_ROOT / "ml" / "semantic_router"
    if str(ml_dir) not in sys.path:
        sys.path.insert(0, str(ml_dir))
    import train_biencoder as tb

    data_dir = REPO_ROOT / "data" / "semantic_router"
    if not (data_dir / "train.jsonl").exists():
        pytest.skip("train.jsonl not generated yet")

    real_groups = json.loads((data_dir / "catalog_groups.json").read_text(encoding="utf-8"))
    real_tools = json.loads((data_dir / "catalog_tools.json").read_text(encoding="utf-8"))
    train_rows = tb.read_jsonl(data_dir / "train.jsonl")

    examples = tb.build_training_examples(
        train_rows,
        {g["name"]: g for g in real_groups},
        {t["name"]: t for t in real_tools},
        "", "", False, seed=42,
    )
    n_general_rows = sum(1 for r in train_rows if not r["positive_groups"])
    n_general_triplets = sum(1 for ex in examples if ex["pos_key"] == "G:general")
    assert n_general_triplets == n_general_rows and n_general_triplets > 0

    sampler = tb.UniquePositiveBatchSampler(examples, batch_size=16, seed=42)
    seen_indices = []
    for batch in sampler:
        pos_keys = [examples[idx]["pos_key"] for idx in batch]
        assert len(pos_keys) == len(set(pos_keys)), f"Duplicate pos_key in batch: {pos_keys}"
        seen_indices.extend(batch)
    assert len(seen_indices) == len(examples)
    assert len(set(seen_indices)) == len(examples)
