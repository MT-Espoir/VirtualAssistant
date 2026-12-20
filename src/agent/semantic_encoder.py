"""Torch-free ONNX Runtime Bi-Encoder for `SemanticIndexedTools`.

Supports both ablation backbones with ZERO `torch` or `transformers` runtime dependency:
  - Fast HuggingFace `tokenizer.json` (e.g., `intfloat/multilingual-e5-small`) via `tokenizers`.
  - Pure-Python PhoBERT BPE (`vocab.txt` + `bpe.codes`) for `vinai/phobert-base`.

Also owns the canonical `format_group_passage` and `format_tool_passage` formatters imported
by `ml/semantic_router/catalog_schema.py` so train and serve passage text stay identical.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np


class SemanticEncoderUnavailableError(RuntimeError):
    """Raised when ONNX runtime dependencies or model artifacts are not installed."""


# --------------------------------------------------------------------------- #
# Canonical Passage Formatters (shared between training and production serve) #
# --------------------------------------------------------------------------- #

GENERAL_PASSAGE = (
    "nhóm general: trò chuyện đời thường, chào hỏi, cảm ơn, kể chuyện, "
    "giải thích kiến thức chung, tư vấn, suy ngẫm ý kiến cá nhân, "
    "KHÔNG gọi công cụ điều khiển máy hay tra cứu bên ngoài"
)


_DANGLING_TAIL_WORDS = frozenset({
    "đang", "và", "hoặc", "hay", "của", "cho", "với", "để", "như", "theo",
    "trong", "trên", "dưới", "từ", "sang", "vào", "ra", "tới", "khi", "nếu",
    "về", "bằng", "ở", "là", "các", "những", "một", "có", "không", "được", "bị",
})


def _trim_clean_words(words: Sequence[str], limit: int) -> str:
    clipped = list(words[:limit])
    joined = " ".join(clipped)
    if joined.count("(") > joined.count(")"):
        joined = joined.rsplit("(", 1)[0].strip()
        clipped = joined.split()
    while len(clipped) > 3:
        tail = clipped[-1].strip(",.;:()[]\"'").lower()
        if tail in _DANGLING_TAIL_WORDS or tail in ("vd", "v.d"):
            clipped.pop()
        else:
            break
    return " ".join(clipped).rstrip(",.;:-( ")


def _shorten_tool_brief(brief: str, max_words: int = 8) -> str:
    txt = (brief or "").strip()
    if not txt:
        return ""
    if ":" in txt:
        tname, desc = txt.split(":", 1)
        short_desc = _trim_clean_words(desc.split(), max_words)
        return f"{tname.strip()}: {short_desc}" if short_desc else tname.strip()
    return _trim_clean_words(txt.split(), max_words)


def _strip_group_prefix(group_name: str, router_hint: str) -> str:
    hint = (router_hint or "").strip().lstrip("-").strip()
    g_pref = f"{group_name.lower()}:"
    if hint.lower().startswith(g_pref):
        hint = hint[len(g_pref):].strip()
    return hint


def format_group_passage(
    group_name: str,
    router_hint: str,
    tool_briefs: Sequence[str],
    max_words: int = 140,
) -> str:
    """Canonical passage text for a feature group (fits within 256 subword tokens)."""
    hint = _strip_group_prefix(group_name, router_hint)
    short_briefs = [_shorten_tool_brief(b, max_words=8) for b in tool_briefs]
    tools_part = "; ".join(b for b in short_briefs if b)
    out = f"nhóm {group_name}: {hint} | công cụ: {tools_part}" if tools_part else f"nhóm {group_name}: {hint}"
    words = out.split()
    if len(words) > max_words:
        out = _trim_clean_words(words, max_words)
    return out


def format_tool_passage(
    tool_name: str,
    group_name: str,
    description: str,
    group_hint: str = "",
    max_words: int = 110,
) -> str:
    """Canonical passage text for an individual tool (fits within 256 subword tokens)."""
    desc = (description or "").strip()
    hint = _strip_group_prefix(group_name, group_hint)
    if hint:
        short_hint = _trim_clean_words(hint.split(), 28)
        out = f"công cụ {tool_name} (nhóm {group_name}): {desc} | ngữ cảnh: {short_hint}"
    else:
        out = f"công cụ {tool_name} (nhóm {group_name}): {desc}"
    words = out.split()
    if len(words) > max_words:
        out = _trim_clean_words(words, max_words)
    return out


# --------------------------------------------------------------------------- #
# Tokenizers (torch-free & transformers-free)                                 #
# --------------------------------------------------------------------------- #

class _FastJsonTokenizer:
    """Thin wrapper around HuggingFace Rust `tokenizers` (`tokenizer.json`)."""

    def __init__(self, tokenizer_json_path: Path, max_length: int) -> None:
        try:
            import tokenizers as _tok_mod
        except ImportError as exc:
            raise SemanticEncoderUnavailableError(
                "Thiếu thư viện `tokenizers` (pip install tokenizers onnxruntime)."
            ) from exc

        tok = _tok_mod.Tokenizer.from_file(str(tokenizer_json_path))
        self._max_length = int(max_length)
        if hasattr(tok, "enable_truncation"):
            tok.enable_truncation(max_length=self._max_length)
            pad_id = tok.token_to_id("<pad>")
            if pad_id is None:
                pad_id = tok.token_to_id("[PAD]")
            self._pad_id = int(pad_id) if pad_id is not None else 0
            tok.enable_padding(pad_id=self._pad_id)
            self._tok = tok
        else:
            tok.truncation = _tok_mod.Truncation(max_length=self._max_length)
            probe = tok.compile()
            pad_tok, pad_id = "<pad>", probe.token_to_id("<pad>")
            if pad_id is None:
                pad_tok, pad_id = "[PAD]", probe.token_to_id("[PAD]")
            self._pad_id = int(pad_id) if pad_id is not None else 0
            tok.padding = _tok_mod.Padding(pad_id=self._pad_id, pad_token=pad_tok)
            self._tok = tok.compile()

    def encode_batch(self, texts: Sequence[str]) -> Tuple[np.ndarray, np.ndarray]:
        encs = self._tok.encode_batch(list(texts))
        input_ids = np.asarray([e.ids for e in encs], dtype=np.int64)
        attention_mask = np.asarray([e.attention_mask for e in encs], dtype=np.int64)
        return input_ids, attention_mask


class PhobertBpeTokenizer:
    """Pure-Python fairseq/PhoBERT BPE tokenizer (`vocab.txt` + `bpe.codes`).

    Matches `transformers.PhobertTokenizer` special IDs:
      `<s>`=0, `<pad>`=1, `</s>`=2, `<unk>`=3; regular vocab starts at index 4.
    """

    BOS_ID = 0
    PAD_ID = 1
    EOS_ID = 2
    UNK_ID = 3

    def __init__(self, vocab_path: Path, bpe_codes_path: Path, max_length: int = 256) -> None:
        self._max_length = int(max_length)
        self._vocab: Dict[str, int] = {
            "<s>": self.BOS_ID,
            "<pad>": self.PAD_ID,
            "</s>": self.EOS_ID,
            "<unk>": self.UNK_ID,
        }
        next_id = 4
        with vocab_path.open("r", encoding="utf-8") as f:
            for line in f:
                tok = line.strip().split(" ")[0]
                if tok and tok not in self._vocab:
                    self._vocab[tok] = next_id
                    next_id += 1

        self._bpe_ranks: Dict[Tuple[str, str], int] = {}
        with bpe_codes_path.open("r", encoding="utf-8") as f:
            for rank, line in enumerate(f):
                parts = line.strip().split()
                if len(parts) >= 2:
                    self._bpe_ranks[(parts[0], parts[1])] = rank
        self._cache: Dict[str, List[str]] = {}

    def _bpe_word(self, word: str) -> List[str]:
        if word in self._cache:
            return self._cache[word]
        if not word:
            return []
        symbols = list(word[:-1]) + [word[-1] + "</w>"]
        while len(symbols) > 1:
            pairs = [(symbols[i], symbols[i + 1]) for i in range(len(symbols) - 1)]
            best = min(pairs, key=lambda p: self._bpe_ranks.get(p, 10**9))
            if best not in self._bpe_ranks:
                break
            first, second = best
            merged: List[str] = []
            i = 0
            while i < len(symbols):
                if i < len(symbols) - 1 and symbols[i] == first and symbols[i + 1] == second:
                    merged.append(first + second)
                    i += 2
                else:
                    merged.append(symbols[i])
                    i += 1
            symbols = merged

        # Convert fairseq `</w>` suffix to PhoBERT's `@@` continuation marker
        out: List[str] = []
        for idx, sym in enumerate(symbols):
            if sym.endswith("</w>"):
                out.append(sym[:-4])
            elif idx < len(symbols) - 1:
                out.append(sym + "@@")
            else:
                out.append(sym)
        self._cache[word] = out
        return out

    def _encode_one(self, text: str) -> List[int]:
        ids: List[int] = [self.BOS_ID]
        for word in (text or "").strip().split():
            for sub in self._bpe_word(word):
                ids.append(self._vocab.get(sub, self.UNK_ID))
                if len(ids) >= self._max_length - 1:
                    break
            if len(ids) >= self._max_length - 1:
                break
        ids.append(self.EOS_ID)
        return ids

    def encode_batch(self, texts: Sequence[str]) -> Tuple[np.ndarray, np.ndarray]:
        seqs = [self._encode_one(t) for t in texts]
        max_len = max((len(s) for s in seqs), default=1)
        input_ids = np.full((len(seqs), max_len), self.PAD_ID, dtype=np.int64)
        attention_mask = np.zeros((len(seqs), max_len), dtype=np.int64)
        for i, seq in enumerate(seqs):
            n = len(seq)
            input_ids[i, :n] = seq
            attention_mask[i, :n] = 1
        return input_ids, attention_mask


# --------------------------------------------------------------------------- #
# ONNX Runtime Bi-Encoder                                                     #
# --------------------------------------------------------------------------- #

def _mean_pool_l2(last_hidden: np.ndarray, attention_mask: np.ndarray) -> np.ndarray:
    mask = attention_mask[:, :, None].astype(np.float32)
    summed = (last_hidden * mask).sum(axis=1)
    denom = np.clip(mask.sum(axis=1), a_min=1e-9, a_max=None)
    pooled = summed / denom
    norms = np.clip(np.linalg.norm(pooled, axis=1, keepdims=True), a_min=1e-12, a_max=None)
    return (pooled / norms).astype(np.float32)


class OnnxBiEncoder:
    """CPU-optimized INT8 ONNX Bi-Encoder implementing the `TextEncoder` protocol."""

    def __init__(self, session, tokenizer, config_dict: Dict[str, Any]) -> None:
        self._session = session
        self._tokenizer = tokenizer
        self.config = dict(config_dict)
        self.backbone: str = str(config_dict.get("backbone", "unknown"))
        self.query_prefix: str = str(config_dict.get("query_prefix", ""))
        self.passage_prefix: str = str(config_dict.get("passage_prefix", ""))
        self.word_segment: bool = bool(config_dict.get("word_segment", False))
        self.default_threshold: float = float(config_dict.get("default_threshold", 0.45))
        self.default_margin: float = float(config_dict.get("default_margin", 0.08))
        self.default_top_k: int = int(config_dict.get("default_top_k", 2))
        self._input_names = {inp.name for inp in session.get_inputs()}

    @classmethod
    def from_dir(cls, model_dir: Path | str, intra_op_threads: int = 4) -> "OnnxBiEncoder":
        bundle = Path(model_dir)
        cfg_path = bundle / "router_config.json"
        if not cfg_path.exists():
            raise SemanticEncoderUnavailableError(
                f"Không tìm thấy `router_config.json` trong {bundle}."
            )
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

        onnx_name = cfg.get("onnx_file", "model_int8.onnx")
        onnx_path = bundle / onnx_name
        if not onnx_path.exists():
            raise SemanticEncoderUnavailableError(
                f"Không tìm thấy file ONNX `{onnx_name}` trong {bundle}."
            )

        max_length = int(cfg.get("max_length", 256))
        if bool(cfg.get("word_segment", False)):
            try:
                import pyvi  # noqa: F401
            except ImportError as exc:
                raise SemanticEncoderUnavailableError(
                    "Bundle yêu cầu `pyvi` để tách từ PhoBERT (pip install pyvi)."
                ) from exc

        try:
            import onnxruntime as ort
        except ImportError as exc:
            raise SemanticEncoderUnavailableError(
                "Thiếu `onnxruntime` (pip install onnxruntime tokenizers)."
            ) from exc

        tok_fmt = cfg.get("tokenizer_format", "hf_fast_json")
        if tok_fmt == "hf_fast_json" and (bundle / "tokenizer.json").exists():
            tokenizer = _FastJsonTokenizer(bundle / "tokenizer.json", max_length=max_length)
        elif (bundle / "vocab.txt").exists() and (bundle / "bpe.codes").exists():
            tokenizer = PhobertBpeTokenizer(
                bundle / "vocab.txt", bundle / "bpe.codes", max_length=max_length
            )
        else:
            raise SemanticEncoderUnavailableError(
                f"Không tìm thấy tokenizer hợp lệ (tokenizer.json hoặc vocab.txt+bpe.codes) trong {bundle}."
            )

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = max(1, int(intra_op_threads))
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        session = ort.InferenceSession(
            str(onnx_path),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )
        return cls(session=session, tokenizer=tokenizer, config_dict=cfg)

    def _preprocess(self, text: str, prefix: str) -> str:
        t = (text or "").strip()
        if self.word_segment and t:
            try:
                from pyvi import ViTokenizer
            except ImportError as exc:
                raise SemanticEncoderUnavailableError(
                    "Bundle yêu cầu `pyvi` để tách từ PhoBERT (pip install pyvi)."
                ) from exc
            t = ViTokenizer.tokenize(t)
        return f"{prefix}{t}"

    def _encode(self, texts: Sequence[str], prefix: str) -> np.ndarray:
        if not texts:
            return np.zeros((0, 0), dtype=np.float32)
        prepared = [self._preprocess(t, prefix) for t in texts]
        input_ids, attention_mask = self._tokenizer.encode_batch(prepared)
        feeds: Dict[str, np.ndarray] = {
            "input_ids": input_ids,
            "attention_mask": attention_mask,
        }
        if "token_type_ids" in self._input_names:
            feeds["token_type_ids"] = np.zeros_like(input_ids, dtype=np.int64)
        hidden = self._session.run(["last_hidden_state"], feeds)[0]
        return _mean_pool_l2(np.asarray(hidden, dtype=np.float32), attention_mask)

    def encode_queries(self, texts: Sequence[str]) -> np.ndarray:
        return self._encode(texts, self.query_prefix)

    def encode_passages(self, texts: Sequence[str]) -> np.ndarray:
        return self._encode(texts, self.passage_prefix)


def load_semantic_encoder(model_dir: Path | str, intra_op_threads: int = 4) -> OnnxBiEncoder:
    """Convenience loader for `app.py` and `evals/run_eval.py`."""
    return OnnxBiEncoder.from_dir(model_dir, intra_op_threads=intra_op_threads)
