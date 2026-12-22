"""`SemanticIndexedTools`: `IndexedTools` + Contrastive Bi-Encoder (ONNX INT8) pre-opening.

Tách riêng khỏi `agent/surface.py` để tuân thủ giới hạn LOC/module và nguyên tắc Open-Closed:
thêm bề mặt tool mới mà không phải sửa `AllTools`, `IndexedTools` hay vòng lặp `Agent`.

Xem `docs/semantic_indexed_tools_spec.md`.
"""

from __future__ import annotations

import time

import numpy as np

from agent.semantic_encoder import (
    GENERAL_PASSAGE,
    SemanticEncoderUnavailableError,
    format_group_passage,
    format_tool_passage,
    load_semantic_encoder,
)
from agent.surface import IndexedTools, MO_NHOM, _HUONG_DAN
from utils.logger import get_logger

logger = get_logger(__name__)


class SemanticIndexedTools(IndexedTools):
    """`IndexedTools` kết hợp Contrastive Bi-Encoder (ONNX INT8) để MỞ SẴN nhóm/tool.

    Giữ trọn hai bất biến cốt lõi của `IndexedTools`:
    1. Tiền tố nền `[CORE..., mo_nhom]` và `[BASE, core_prompts, mục lục]` cố định từng
       byte ở ĐẦU; mọi spec/chỉ dẫn được mở sẵn hoặc mở thêm đều chỉ NỐI VÀO CUỐI.
    2. Meta-tool `mo_nhom` luôn hiện diện làm lưới an toàn (fallback): nếu Bi-Encoder đoán
       sót nhóm, LLM vẫn tự gọi `mo_nhom` được như cũ -> không đánh rơi độ chính xác.

    Hỗ trợ 2 chế độ scale:
    - `mode="group"` (mặc định, 50–100 tools): mở sẵn tối đa `top_k` nhóm vượt ngưỡng.
    - `mode="tool"` (100–200+ tools): truy hồi trực tiếp tối đa `tool_top_k` tool riêng lẻ,
      vẫn giữ `mo_nhom` để mở nốt các tool còn lại trong nhóm khi cần mà không trùng spec.
    """

    def __init__(
        self,
        system,
        report,
        encoder,
        *,
        core=(),
        top_k=None,
        threshold=None,
        margin=None,
        mode="group",
        tool_top_k=8,
        general_margin=0.0,
    ):
        if mode not in ("group", "tool"):
            raise ValueError(f"mode không hợp lệ: {mode!r} (chỉ nhận 'group' hoặc 'tool')")
        super().__init__(system, report, core=core)
        self.encoder = encoder
        self._features = [f for f in report.loaded if f.tools]
        self.top_k = int(top_k if top_k is not None else getattr(encoder, "default_top_k", 2))
        self.threshold = float(
            threshold if threshold is not None else getattr(encoder, "default_threshold", 0.45)
        )
        self.margin = float(
            margin if margin is not None else getattr(encoder, "default_margin", 0.08)
        )
        self.mode = mode
        self.tool_top_k = int(tool_top_k)
        self.general_margin = float(general_margin)

        self._index_sig = None
        self._group_names = []
        self._group_embs = None
        self._general_emb = None
        self._tool_entries = []
        self._tool_embs = None
        self._specs_da_gui = set()
        self._nhom_da_gui_luot = set(self._nhom_da_gui)
        self.last_routing = None

    def base_system(self):
        """Khối tiền tố system cố định byte-for-byte giữa mọi lượt."""
        phan = [self.system, self._chi_dan_san, _HUONG_DAN + self._muc_luc]
        return "\n\n".join(p for p in phan if p)

    def _ensure_index(self, registry):
        """Dựng (hoặc làm mới nếu catalog đổi) ma trận embedding cho nhóm và tool."""
        sig = tuple(
            (f.name, tuple(t for t in f.tools if registry.has(t)))
            for f in self._features
        )
        if sig == self._index_sig and self._group_embs is not None:
            return

        group_names = []
        group_passages = []
        tool_entries = []
        tool_passages = []

        for feat in self._features:
            present = [t for t in feat.tools if registry.has(t)]
            if not present:
                continue
            briefs = []
            for tname in present:
                desc = (registry.get(tname).spec().get("description") or "").strip()
                short_desc = desc.split("\n")[0].strip()
                briefs.append(f"{tname}: {short_desc}")
                tool_entries.append((tname, feat.name))
                tool_passages.append(
                    format_tool_passage(tname, feat.name, short_desc, feat.router_hint)
                )
            group_names.append(feat.name)
            group_passages.append(format_group_passage(feat.name, feat.router_hint, briefs))

        self._group_names = group_names
        self._tool_entries = tool_entries
        if group_passages:
            all_g = np.asarray(
                self.encoder.encode_passages(group_passages + [GENERAL_PASSAGE]), dtype=np.float32
            )
            self._group_embs = all_g[:-1]
            self._general_emb = all_g[-1]
        else:
            self._group_embs = None
            self._general_emb = None

        if self.mode == "tool" and tool_passages:
            self._tool_embs = np.asarray(
                self.encoder.encode_passages(tool_passages), dtype=np.float32
            )
        else:
            self._tool_embs = None
        self._index_sig = sig

    def select(self, user_text, registry):
        self._da_mo = []
        self._nhom_da_gui_luot = set(self._nhom_da_gui)
        self._dam_bao_meta_tool(registry)

        base_specs = [registry.get(n).spec() for n in self.core if registry.has(n)]
        base_specs.append(registry.get(MO_NHOM).spec())
        base_sys = self.base_system()
        self._specs_da_gui = {s["name"] for s in base_specs}

        text = (user_text or "").strip()
        if not text:
            self.last_routing = {
                "mode": self.mode,
                "preopened_groups": [],
                "preopened_tools": [],
                "top_scores": [],
                "latency_ms": 0.0,
                "fallback_error": None,
            }
            return base_sys, base_specs

        t0 = time.perf_counter()
        try:
            self._ensure_index(registry)
            q_embs = np.asarray(self.encoder.encode_queries([text]), dtype=np.float32)
        except Exception as exc:
            logger.warning("SemanticIndexedTools suy biến về nền IndexedTools: %s", exc)
            self.last_routing = {
                "mode": self.mode,
                "preopened_groups": [],
                "preopened_tools": [],
                "top_scores": [],
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "fallback_error": type(exc).__name__,
            }
            return base_sys, base_specs

        extra_specs = []
        extra_prompts = []
        preopened_groups = []
        preopened_tools = []
        top_scores = []
        general_score = (
            float((q_embs @ self._general_emb)[0])
            if self._general_emb is not None and self._general_emb.size > 0
            else 0.0
        )

        if self.mode == "group" and self._group_embs is not None and len(self._group_names):
            scores = (q_embs @ self._group_embs.T)[0]
            order = np.argsort(-scores)
            top1 = float(scores[order[0]])
            top_scores = [
                (self._group_names[idx], round(float(scores[idx]), 4))
                for idx in order[: min(3, len(order))]
            ]
            chosen_set = set()
            if not (general_score > 0.0 and general_score >= (top1 - self.general_margin)):
                for idx in order[: max(1, self.top_k)]:
                    sc = float(scores[idx])
                    if sc >= self.threshold and (top1 - sc) <= self.margin:
                        chosen_set.add(self._group_names[idx])

            for gname in self._group_names:
                if gname not in chosen_set:
                    continue
                preopened_groups.append(gname)
                self._da_mo.append(gname)
                for tname in self._nhom.get(gname, ()):
                    if registry.has(tname) and tname not in self._specs_da_gui:
                        extra_specs.append(registry.get(tname).spec())
                        self._specs_da_gui.add(tname)
                        preopened_tools.append(tname)
                if gname not in self._nhom_da_gui_luot and gname in self._chi_dan:
                    extra_prompts.append(self._chi_dan[gname])
                    self._nhom_da_gui_luot.add(gname)

        elif self.mode == "tool" and self._tool_embs is not None and len(self._tool_entries):
            scores = (q_embs @ self._tool_embs.T)[0]
            order = np.argsort(-scores)
            top1_tool = float(scores[order[0]])
            top_scores = [
                (self._tool_entries[idx][0], round(float(scores[idx]), 4))
                for idx in order[: min(5, len(order))]
            ]
            picked_indices = []
            if not (general_score > 0.0 and general_score >= (top1_tool - self.general_margin)):
                for idx in order:
                    if len(picked_indices) >= self.tool_top_k:
                        break
                    sc = float(scores[idx])
                    if sc < self.threshold:
                        break
                    tname, _ = self._tool_entries[idx]
                    if tname not in self._specs_da_gui and registry.has(tname):
                        picked_indices.append(int(idx))

            picked_indices.sort()
            touched_groups = set()
            for idx in picked_indices:
                tname, gname = self._tool_entries[idx]
                extra_specs.append(registry.get(tname).spec())
                self._specs_da_gui.add(tname)
                preopened_tools.append(tname)
                touched_groups.add(gname)

            for gname in self._group_names:
                if gname not in touched_groups:
                    continue
                preopened_groups.append(gname)
                if gname not in self._nhom_da_gui_luot and gname in self._chi_dan:
                    extra_prompts.append(self._chi_dan[gname])
                    self._nhom_da_gui_luot.add(gname)
                all_present = [t for t in self._nhom.get(gname, ()) if registry.has(t)]
                if all_present and all(t in self._specs_da_gui for t in all_present):
                    self._da_mo.append(gname)

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        self.last_routing = {
            "mode": self.mode,
            "preopened_groups": preopened_groups,
            "preopened_tools": preopened_tools,
            "top_scores": top_scores,
            "general_score": round(general_score, 4),
            "latency_ms": latency_ms,
            "fallback_error": None,
        }

        final_sys = (
            base_sys + "\n\n" + "\n\n".join(extra_prompts)
            if extra_prompts else base_sys
        )
        return final_sys, base_specs + extra_specs

    def expand(self, tool_name, arguments, registry):
        """Nối thêm phần tool CHƯA gửi của nhóm vừa được mở qua `mo_nhom`."""
        if tool_name != MO_NHOM:
            return None
        nhom = (arguments or {}).get("nhom")
        if nhom not in self._nhom or nhom in self._da_mo:
            return None
        self._da_mo.append(nhom)
        added = [
            registry.get(n).spec()
            for n in self._nhom[nhom]
            if registry.has(n) and n not in self._specs_da_gui
        ]
        self._specs_da_gui.update(s["name"] for s in added)
        return added or None

    def _mo_nhom(self, nhom=None):
        xac_nhan = "Đã mở nhóm %s, giờ dùng được công cụ trong nhóm." % nhom
        if nhom in self._nhom_da_gui_luot:
            return xac_nhan
        chi_dan = self._chi_dan.get(nhom)
        if chi_dan:
            self._nhom_da_gui_luot.add(nhom)
            return xac_nhan + "\n" + chi_dan
        return xac_nhan


def _parse_optional_float(raw):
    text = ("" if raw is None else str(raw)).strip()
    if not text:
        return None
    return float(text)


def _env_or_cfg(cfg, attr, default=""):
    import os
    val = getattr(cfg, attr, None) if cfg is not None else None
    if val is not None and str(val).strip() != "":
        return val
    return os.getenv(attr, default)


def _resolve_model_dir(raw_path):
    from pathlib import Path
    p = Path(str(raw_path or "src/models/semantic_router"))
    if not p.is_absolute():
        p = Path(__file__).resolve().parents[2] / p
    return p


def build_semantic_indexed_surface(system, report, cfg=None):
    """Dựng `SemanticIndexedTools` từ config/env; rơi AN TOÀN về `IndexedTools` nếu thiếu model/ONNX.

    Dùng chung cho cả `app.py` lẫn `evals/run_eval.py` để đảm bảo production và eval đo
    cùng một cấu hình và giữ đúng ràng buộc R3/R4 (không bao giờ crash vì thiếu file model).
    """
    model_dir = _resolve_model_dir(
        _env_or_cfg(cfg, "SEMANTIC_ROUTER_MODEL_DIR", "src/models/semantic_router")
    )
    mode = str(_env_or_cfg(cfg, "SEMANTIC_ROUTER_MODE", "group")).strip().lower() or "group"
    raw_top_k = _env_or_cfg(cfg, "SEMANTIC_ROUTER_TOP_K", "")
    top_k = int(raw_top_k) if str(raw_top_k).strip() else None
    raw_tool_k = _env_or_cfg(cfg, "SEMANTIC_ROUTER_TOOL_TOP_K", "8")
    tool_top_k = int(raw_tool_k) if str(raw_tool_k).strip() else 8
    threshold = _parse_optional_float(_env_or_cfg(cfg, "SEMANTIC_ROUTER_THRESHOLD", ""))
    margin = _parse_optional_float(_env_or_cfg(cfg, "SEMANTIC_ROUTER_MARGIN", ""))

    try:
        encoder = load_semantic_encoder(model_dir)
    except (SemanticEncoderUnavailableError, OSError, ValueError) as exc:
        logger.warning(
            "Không nạp được SemanticIndexedTools (%s) — rơi về IndexedTools mặc định.", exc
        )
        return IndexedTools(system, report)

    return SemanticIndexedTools(
        system,
        report,
        encoder,
        core=(),
        top_k=top_k,
        threshold=threshold,
        margin=margin,
        mode=mode,
        tool_top_k=tool_top_k,
    )


def build_surface_for_mode(che_do, llm, report, prompts_mod, cfg=None, *, mcp_prefix=None):
    """Một chỗ duy nhất dựng `(surface, system_prompt)` cho cả `app.py` và `evals/run_eval.py`."""
    if che_do == "router":
        from agent.router import Router
        return Router.from_report(llm, report, mcp_prefix=mcp_prefix), None
    if che_do == "semantic_indexed":
        return build_semantic_indexed_surface(prompts_mod.base(), report, cfg), None
    if che_do == "indexed":
        return IndexedTools(prompts_mod.base(), report), None
    return None, prompts_mod.merged(report)
