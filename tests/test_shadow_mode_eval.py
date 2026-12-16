"""Tests for SituationState metadata export and 50-session Shadow Mode exit gate."""

import json
from pathlib import Path

from evals.shadow_mode import evaluate_phase4_gate, run_shadow_mode_eval
from runtime.situation import SituationState


def test_situation_export_shadow_report_writes_metadata_only(tmp_path: Path):
    state = SituationState()
    state.update(assistant_state="thinking", listening=True)
    state.is_fresh(0, valid_if=lambda: True)
    state.record_drop("stale")

    out_path = tmp_path / "telemetry" / "shadow.jsonl"
    rec = state.export_shadow_report(out_path)
    lines = out_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed["epoch"] == 1
    assert parsed["stale_drops"] == 1
    assert "recorded_at" in rec
    assert "user_text" not in parsed and "assistant_text" not in parsed


def test_shadow_mode_50_sessions_passes_phase4_exit_gate(monkeypatch):
    from utils.config import config

    monkeypatch.setattr(config, "LTM_AUTO_FACTS", True)
    report = run_shadow_mode_eval(sessions=50)
    passed, failures = evaluate_phase4_gate(report)
    assert passed is True, f"Phase 4 shadow gate failed: {failures}"
    assert report["sessions"] == 50
    assert report["lane1_p95_delta_pct"] <= 5.0
    assert report["ollama_kv_evictions"] == 0
    assert report["background_validity_rate"] >= 0.90
    assert report["stale_drop_rate"] <= 0.10
    assert report["privacy_taint_dnd_violations"] == 0
    assert report["gemini_bg_rpd_ratio"] <= 0.20
    assert report["gemini_bg_429_lane1_blocks"] == 0


def test_evaluate_phase4_gate_fails_closed_on_threshold_breach():
    base = {
        "sessions": 50,
        "lane1_p95_delta_pct": 1.2,
        "lock_wait_p95_ms": 0.05,
        "ollama_kv_evictions": 0,
        "background_validity_rate": 1.0,
        "stale_drop_rate": 0.02,
        "privacy_taint_dnd_violations": 0,
        "gemini_bg_rpd_ratio": 0.20,
        "gemini_bg_429_lane1_blocks": 0,
    }
    assert evaluate_phase4_gate(base) == (True, [])
    for bad_key, bad_val in (
        ("sessions", 49),
        ("lane1_p95_delta_pct", 5.1),
        ("lock_wait_p95_ms", 5.0),
        ("ollama_kv_evictions", 1),
        ("background_validity_rate", 0.89),
        ("stale_drop_rate", 0.11),
        ("privacy_taint_dnd_violations", 1),
        ("gemini_bg_rpd_ratio", 0.21),
        ("gemini_bg_429_lane1_blocks", 1),
    ):
        broken = dict(base, **{bad_key: bad_val})
        ok, reasons = evaluate_phase4_gate(broken)
        assert ok is False and reasons
