"""Unit tests for `extract_real_eval.py` and `simulate_stt_eval.py`."""

from __future__ import annotations

import csv
import json
import sqlite3
import sys
from pathlib import Path

import numpy as np
import pytest

ML_DIR = Path(__file__).resolve().parents[1] / "ml" / "semantic_router"
if str(ML_DIR) not in sys.path:
    sys.path.insert(0, str(ML_DIR))

from audit_dataset import read_jsonl  # noqa: E402
from extract_real_eval import extract_real_candidates, finalize_labeled_csv  # noqa: E402
from simulate_stt_eval import (  # noqa: E402
    AudioSynthesizer,
    char_error_rate,
    degrade_pcm16,
    read_wav_pcm16,
    run_stt_simulation,
    word_error_rate,
    write_wav_pcm16,
)


def _create_mock_alice_db(db_path: Path) -> None:
    con = sqlite3.connect(db_path)
    try:
        con.execute(
            """
            CREATE TABLE interaction_outcomes (
                id INTEGER PRIMARY KEY,
                occurred_at TEXT,
                session_id TEXT,
                result TEXT,
                user_text TEXT,
                tools_json TEXT,
                groups_json TEXT,
                source TEXT,
                payload_json TEXT
            )
            """
        )
        rows = [
            (1, "2026-12-01T10:00:00", "sess-1", "answered", "Kiểm tra nhiệt độ phòng ngủ giúp", '["get_room_environment"]', '["iot"]', "runtime", "{}"),
            (2, "2026-12-01T10:01:00", "sess-1", "answered", "Vậy chỉnh xuống 25 độ đi", '["control_room_ac"]', '["iot"]', "runtime", "{}"),
            (3, "2026-12-01T10:02:00", "sess-2", "answered", "Hôm nay kể chuyện cười xem", "[]", "[]", "runtime", "{}"),
            (4, "2026-12-01T10:03:00", "sess-3", "answered", "Mở trình duyệt Chrome lên đi", '["open_app"]', '["system"]', "runtime", "{}"),
            (5, "2026-12-01T10:04:00", "sess-eval", "answered", "Bỏ qua dòng eval case này", '["open_app"]', '["system"]', "runtime", '{"case": "eval-1"}'),
        ]
        con.executemany(
            "INSERT INTO interaction_outcomes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        con.commit()
    finally:
        con.close()


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def test_extract_and_finalize_real_eval_workflow(tmp_path: Path) -> None:
    db_path = tmp_path / "alice.db"
    outcomes_path = tmp_path / "outcomes.jsonl"
    train_path = tmp_path / "train.jsonl"
    out_dir = tmp_path / "real_eval"

    _create_mock_alice_db(db_path)
    _write_jsonl(outcomes_path, [
        {"cau": "Mở trình duyệt Chrome lên đi", "nhom": ["system"], "tool": ["open_app"], "case": ""},
        {"cau": "Gửi email báo cáo tuần cho Minh", "nhom": ["pim"], "tool": ["send_email"], "case": ""},
        {"cau": "Eval synthetic skip", "nhom": ["web"], "tool": [], "case": "c-01"},
    ])
    _write_jsonl(train_path, [
        {"id": "tr-1", "query": "mở trình duyệt chrome lên", "positive_groups": ["system"], "positive_tools": ["open_app"]},
    ])

    summary = extract_real_candidates(db_path, outcomes_path, train_path, out_dir)
    assert summary["raw_db_records"] == 4
    assert summary["raw_outcomes_records"] == 2
    assert summary["deduped_unique_queries"] == 5
    assert summary["dropped_train_overlap_count"] == 1
    assert summary["clean_candidates_count"] == 4

    candidates = read_jsonl(out_dir / "real_eval_candidates.jsonl")
    by_query = {r["query"]: r for r in candidates}
    assert by_query["Vậy chỉnh xuống 25 độ đi"]["prev_group"] == "iot"
    assert by_query["Vậy chỉnh xuống 25 độ đi"]["category"] == "follow_up"
    assert by_query["Hôm nay kể chuyện cười xem"]["category"] == "general"

    csv_path = out_dir / "real_eval_labeling.csv"
    with pytest.raises(ValueError, match="empty gold_category/gold_groups"):
        finalize_labeled_csv(csv_path, train_path, out_dir, accept_suggested=False)

    # Simulate human labeling in CSV + adding an extra clean handwritten row
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        csv_rows = list(csv.DictReader(f))
        fieldnames = list(csv_rows[0].keys())
    for r in csv_rows:
        if r["keep"] == "yes":
            r["gold_groups"] = r["suggested_groups"]
            r["gold_tools"] = r["suggested_tools"]
            r["gold_category"] = r["suggested_category"]
    csv_rows.append({
        "id": "real-extra-001",
        "keep": "yes",
        "source": "human_written",
        "occurred_at": "",
        "session_id": "",
        "turn_index": "1",
        "prev_group": "",
        "query": "Kiểm tra thời tiết Đà Nẵng ngày mai",
        "suggested_groups": "",
        "suggested_tools": "",
        "suggested_category": "",
        "gold_groups": "weather",
        "gold_tools": "get_weather",
        "gold_category": "single_intent",
        "max_jaccard_vs_train": "",
        "nearest_train_id": "",
        "notes": "",
    })
    labeled_csv = out_dir / "labeled.csv"
    with labeled_csv.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(csv_rows)

    report = finalize_labeled_csv(labeled_csv, train_path, out_dir, accept_suggested=False)
    assert report["clean_count"] == 4
    assert report["followup_count"] == 1
    assert report["dropped_count"] == 1

    clean_rows = read_jsonl(out_dir / "test_real_human_clean.jsonl")
    fu_rows = read_jsonl(out_dir / "test_real_followup.jsonl")
    assert all(r["synthetic"] is False and r["author"] == "human_verified" for r in clean_rows + fu_rows)
    assert fu_rows[0]["prev_group"] == "iot"


def test_finalize_rejects_mismatched_tool_group(tmp_path: Path) -> None:
    train_path = tmp_path / "train.jsonl"
    _write_jsonl(train_path, [])
    bad_csv = tmp_path / "bad.csv"
    with bad_csv.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["id", "keep", "prev_group", "query", "gold_groups", "gold_tools", "gold_category"])
        writer.writeheader()
        writer.writerow({
            "id": "bad-1",
            "keep": "yes",
            "prev_group": "",
            "query": "Kiểm tra thời tiết hôm nay",
            "gold_groups": "system",
            "gold_tools": "get_weather",
            "gold_category": "single_intent",
        })
    with pytest.raises(ValueError, match="belongs to 'weather'"):
        finalize_labeled_csv(bad_csv, train_path, tmp_path / "out")


def test_degrade_pcm16_deterministic_and_metrics() -> None:
    t = np.linspace(0, 1.0, 16000, endpoint=False, dtype=np.float32)
    sine = (np.sin(2.0 * np.pi * 440.0 * t) * 12000.0).astype(np.int16)

    out1, meta1 = degrade_pcm16(sine, row_id="real-0001", profile="medium", seed=42)
    out2, meta2 = degrade_pcm16(sine, row_id="real-0001", profile="medium", seed=42)
    assert out1.dtype == np.int16
    assert out1.ndim == 1
    assert np.array_equal(out1, out2)
    assert meta1 == meta2
    assert 15.0 <= meta1["snr_db"] <= 21.0

    assert word_error_rate("bật đèn phòng khách", "bật đèn phòng khách") == 0.0
    assert word_error_rate("bật đèn phòng khách", "tắt đèn phòng khách") == 0.25
    assert char_error_rate("abc", "ab") == 0.3333


def test_simulate_stt_wav_dir_and_resume(tmp_path: Path) -> None:
    wav_dir = tmp_path / "wavs"
    t = np.linspace(0, 0.5, 8000, endpoint=False, dtype=np.float32)
    pcm = (np.sin(2.0 * np.pi * 300.0 * t) * 10000.0).astype(np.int16)
    write_wav_pcm16(wav_dir / "q1.wav", pcm, sample_rate=16000)
    write_wav_pcm16(wav_dir / "q2.wav", pcm, sample_rate=16000)

    loaded = read_wav_pcm16(wav_dir / "q1.wav", target_rate=16000)
    assert np.array_equal(loaded, pcm)

    in_jsonl = tmp_path / "in.jsonl"
    out_jsonl = tmp_path / "out.jsonl"
    summary_json = tmp_path / "summary.json"
    _write_jsonl(in_jsonl, [
        {"id": "q1", "query": "mở chrome", "positive_groups": ["system"], "positive_tools": ["open_app"], "category": "single_intent"},
        {"id": "q2", "query": "tắt điều hòa", "positive_groups": ["iot"], "positive_tools": ["control_room_ac"], "category": "single_intent"},
    ])

    class FakeRecognizer:
        def __init__(self) -> None:
            self.calls = 0

        def recognize_speech_from_data(self, audio_bytes: bytes) -> str | None:
            self.calls += 1
            return "mở chrome" if self.calls == 1 else "tắt điều hoà"

    synth = AudioSynthesizer(engine="wav-dir", wav_dir=wav_dir)
    rec = FakeRecognizer()
    s1 = run_stt_simulation(
        input_jsonl=in_jsonl,
        output_jsonl=out_jsonl,
        summary_json=summary_json,
        tts_engine="wav-dir",
        stt_engine="whisper",
        profile="mild",
        limit=1,
        wav_dir=wav_dir,
        synthesizer=synth,
        recognizer=rec,
        delay_sec=0.0,
    )
    assert s1["total_rows"] == 1
    assert s1["processed_this_run"] == 1
    assert rec.calls == 1

    # Resume with full input -> only q2 should be processed
    s2 = run_stt_simulation(
        input_jsonl=in_jsonl,
        output_jsonl=out_jsonl,
        summary_json=summary_json,
        tts_engine="wav-dir",
        stt_engine="whisper",
        profile="mild",
        resume=True,
        wav_dir=wav_dir,
        synthesizer=synth,
        recognizer=rec,
        delay_sec=0.0,
    )
    assert s2["total_rows"] == 2
    assert s2["processed_this_run"] == 1
    assert rec.calls == 2
    out_rows = read_jsonl(out_jsonl)
    assert out_rows[0]["provenance"] == "phone_wav_stt"
    assert out_rows[0]["synthetic_audio"] is False
    assert out_rows[0]["clean_query"] == "mở chrome"
