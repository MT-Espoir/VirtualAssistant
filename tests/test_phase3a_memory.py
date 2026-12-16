"""Phase 3A tests: SQLite v6 migration, F10 contradiction, V02 project_for_llm, and idle consolidation."""

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

from agent.agent import Agent
from agent.tools import Tool, ToolRegistry
from evals.memory_retrieval import evaluate_memory_retrieval
from llm.gateway import AssistantTurn, BackgroundLaneBlocked, LLMGateway, Message
from memory.consolidation import consolidate_idle_memory
from memory.profile import UserProfile
from memory.projection import facts_contradict, project_for_llm
from persistence.database import LocalDatabase


def _v5_db_with_legacy_fact(db_path: Path):
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
        CREATE TABLE legacy_imports (source_path TEXT PRIMARY KEY, content_sha256 TEXT NOT NULL, imported_at TEXT NOT NULL, rows_imported INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE salm_events (id INTEGER PRIMARY KEY AUTOINCREMENT, event_uid TEXT NOT NULL UNIQUE, day TEXT NOT NULL, occurred_at TEXT, kind TEXT NOT NULL, payload_json TEXT NOT NULL, source TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE salm_daily (day TEXT PRIMARY KEY, schema_version INTEGER NOT NULL, metrics_json TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE salm_session_daily (session_id TEXT NOT NULL, day TEXT NOT NULL, schema_version INTEGER NOT NULL, metrics_json TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(session_id, day));
        CREATE TABLE interaction_outcomes (id INTEGER PRIMARY KEY AUTOINCREMENT, record_uid TEXT NOT NULL UNIQUE, occurred_at TEXT, session_id TEXT, result TEXT, user_text TEXT NOT NULL DEFAULT '', assistant_text TEXT NOT NULL DEFAULT '', tools_json TEXT NOT NULL DEFAULT '[]', groups_json TEXT NOT NULL DEFAULT '[]', payload_json TEXT NOT NULL, source TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE memory_facts (
            fact_id TEXT PRIMARY KEY, namespace TEXT NOT NULL, fact_key TEXT, value_json TEXT NOT NULL,
            status TEXT NOT NULL, confidence REAL NOT NULL, sensitivity TEXT NOT NULL,
            consent_scope TEXT, observed_at TEXT NOT NULL, last_confirmed_at TEXT,
            valid_from TEXT, expires_at TEXT, user_corrected INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE memory_evidence (evidence_id TEXT PRIMARY KEY, fact_id TEXT NOT NULL REFERENCES memory_facts(fact_id) ON DELETE CASCADE, source_domain TEXT NOT NULL, source_id TEXT, observed_at TEXT NOT NULL, weight REAL NOT NULL DEFAULT 1.0, evidence_json TEXT NOT NULL DEFAULT '{}');
        CREATE TABLE user_preferences (preference_key TEXT PRIMARY KEY, value_json TEXT NOT NULL, source TEXT NOT NULL, confidence REAL NOT NULL DEFAULT 1.0, sensitivity TEXT NOT NULL DEFAULT 'private', consent_scope TEXT, updated_at TEXT NOT NULL);
        CREATE TABLE habit_observations (id INTEGER PRIMARY KEY AUTOINCREMENT, habit_key TEXT NOT NULL, label TEXT NOT NULL, observed_at TEXT NOT NULL, source_domain TEXT NOT NULL, source_id TEXT, UNIQUE(habit_key, observed_at, source_domain, source_id));
        CREATE TABLE salm_app_preferences (app_id TEXT PRIMARY KEY, category TEXT NOT NULL, excluded INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL, updated_at TEXT NOT NULL);
        INSERT INTO schema_migrations VALUES (5, '2030-01-01T00:00:00+00:00');
        INSERT INTO memory_facts VALUES (
            'f-old', 'profile.note', NULL, '"Uống trà buổi sáng"', 'confirmed', 1.0,
            'private', 'personalization', '2030-01-01T00:00:00+00:00', '2030-01-01T00:00:00+00:00',
            NULL, NULL, 1, '2030-01-01T00:00:00+00:00', '2030-01-01T00:00:00+00:00'
        );
        INSERT INTO habit_observations(habit_key, label, observed_at, source_domain, source_id)
        VALUES ('open:code', 'mở VS Code', '2030-01-01T00:00:00+00:00', 'tool', 'r1');
        PRAGMA user_version = 5;
        """
    )
    conn.commit()
    conn.close()


def test_v5_to_v6_migration_creates_backup_and_marks_legacy_unknown(tmp_path: Path):
    db_path = tmp_path / "alice_v5.db"
    _v5_db_with_legacy_fact(db_path)

    db = LocalDatabase(db_path)
    assert db.schema_version() == 6
    assert (tmp_path / "alice_v5.db.pre-v6.bak").is_file()
    old_fact = db.get_memory_fact("f-old")
    assert old_fact["source_trust"] == "legacy_unknown"
    assert old_fact["version"] == 1
    assert old_fact["superseded_by"] is None
    with sqlite3.connect(str(db_path)) as conn:
        habit_trust = conn.execute("SELECT source_trust FROM habit_observations").fetchone()[0]
    assert habit_trust == "legacy_unknown"


def test_f10_contradiction_eliminates_forbidden_leakage_and_protects_user_stated(tmp_path: Path):
    report = evaluate_memory_retrieval(k=5)
    assert report["forbidden_leakage_rate"] == 0.0

    assert facts_contradict("Không uống cà phê sau 15 giờ", "Thường uống cà phê sau 15 giờ") is True
    assert facts_contradict("thích cà phê", "ghét cà phê") is False

    db = LocalDatabase(tmp_path / "f10.db")
    db.add_profile_note(
        "Thường uống cà phê sau 15 giờ", inferred=True,
        evidence={"quote": "uống cà phê"}, confidence=0.8, source_id="stm:1",
    )
    db.add_profile_note("Không uống cà phê sau 15 giờ", inferred=False)
    prof = db.load_user_profile()
    assert "Không uống cà phê sau 15 giờ" in prof["notes"]
    assert "Thường uống cà phê sau 15 giờ" not in prof["auto_facts"]

    # Subsequent ai_inferred contradicting user_stated is blocked fail-closed
    blocked = db.add_profile_note(
        "Thường uống cà phê sau 15 giờ", inferred=True,
        evidence={"quote": "lại uống cà phê"}, confidence=0.9, source_id="stm:2",
    )
    assert blocked == 0

    # CAS version check + user_corrected immutability
    row = next(
        f for f in json.loads(db.export_user_memory(tmp_path / "exp.json").read_text("utf-8"))["facts"]
        if f["namespace"] == "profile.note"
    )
    assert db.update_memory_fact_cas(row["fact_id"], expected_version=row["version"], actor="ai_inferred", status="deleted") is False
    assert db.update_memory_fact_cas(row["fact_id"], expected_version=999, actor="user_stated", status="deleted") is False
    assert db.update_memory_fact_cas(row["fact_id"], expected_version=row["version"], actor="user_stated", value_json='"Không uống cà phê sau 14 giờ"') is True


def test_v02_project_for_llm_and_cloud_profile_boundary(tmp_path: Path):
    items = [
        {"id": "1", "text": "Thích trà nóng", "sensitivity": "private", "consent_scope": "personalization"},
        {"id": "2", "text": "Mã bảo hiểm 123456", "sensitivity": "highly_sensitive", "consent_scope": "personalization"},
        {"id": "3", "text": "Mật khẩu wifi nội bộ", "sensitivity": "private", "consent_scope": "local_only"},
        {"id": "4", "text": "Tin web ngoài", "tainted": True, "source_trust": "external_untrusted"},
    ]
    assert [i["id"] for i in project_for_llm(items, destination="cloud", consent=True)] == ["1", "4"]
    assert [i["id"] for i in project_for_llm(items, destination="gemini", consent=True, exclude_tainted=True)] == ["1"]
    assert project_for_llm(items, destination="local", consent=False) == []
    assert [i["id"] for i in project_for_llm(items, destination="ollama", consent=True)] == ["1", "2", "3", "4"]

    db = LocalDatabase(tmp_path / "v02.db")
    profile = UserProfile(database=db)
    profile.remember(note="Thích cà phê đen")
    profile.remember(note="Mã số cá nhân bí mật", sensitivity="highly_sensitive", consent_scope="local_only")
    cloud_sum = profile.summary(destination="cloud")
    local_sum = profile.summary(destination="local")
    assert "Thích cà phê đen" in cloud_sum
    assert "Mã số cá nhân bí mật" not in cloud_sum
    assert "Mã số cá nhân bí mật" in local_sum


def test_pending_memory_turns_and_consolidate_idle_memory(tmp_path: Path, monkeypatch):
    from utils.config import config

    monkeypatch.setattr(config, "LTM_AUTO_FACTS", True)
    db = LocalDatabase(tmp_path / "idle.db")
    llm = MagicMock(spec=LLMGateway)

    # 1. Consent off -> 0 LLM calls, skipped
    db.enqueue_pending_memory_turns([Message(role="user", text="tôi thích trà sen")])
    assert consolidate_idle_memory(db, llm, auto_extract=False)["status"] == "skipped"
    llm.complete.assert_not_called()

    # 2. Tainted batch rejected fail-closed; expired turns purged; cap 100 enforced
    assert db.enqueue_pending_memory_turns([
        Message(role="user", text="câu sạch"),
        Message(role="assistant", text="bị tiêm", tainted=True, source_trust="external_untrusted"),
    ]) == 0
    old_ts = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat(timespec="seconds")
    db.enqueue_pending_memory_turns([Message(role="user", text="câu hết hạn")], now=old_ts)
    assert db.purge_expired_pending_turns() >= 1

    # Reset and enqueue 1 clean turn pair
    db.delete_pending_memory_turns([r["id"] for r in db.fetch_pending_memory_turns(limit=200)])
    assert db.enqueue_pending_memory_turns([
        Message(role="user", text="tôi thích trà ô long nóng", source_trust="user"),
        Message(role="assistant", text="Tôi đã ghi nhận ạ.", source_trust="local_verified"),
    ]) == 2

    # 3. Deferred when background lane blocked
    llm.complete.side_effect = BackgroundLaneBlocked("active_session")
    deferred = consolidate_idle_memory(db, llm, auto_extract=True)
    assert deferred["status"] == "deferred"
    assert len(db.fetch_pending_memory_turns()) == 2

    # 4. Successful idle run executes outside any DB write transaction
    def _llm_complete(**_kwargs):
        # Verify DB is NOT holding an IMMEDIATE write lock during LLM call
        assert db.consume_llm_bg_budget("2030-01-01", 5) is True
        return AssistantTurn(text="[BEN] Thích trà ô long nóng")

    llm.complete.side_effect = _llm_complete
    res = consolidate_idle_memory(db, llm, auto_extract=True)
    assert res["status"] == "ok" and res["written"] == 1
    assert db.fetch_pending_memory_turns() == []
    assert "Thích trà ô long nóng" in db.load_user_profile()["auto_facts"]


def test_agent_remember_never_calls_llm_synchronously(tmp_path: Path):
    db = LocalDatabase(tmp_path / "nosync.db")
    llm = MagicMock()
    llm.generate.side_effect = [
        AssistantTurn(text="ok 1"),
        AssistantTurn(text="ok 2"),
    ]
    agent = Agent(
        llm, ToolRegistry(), max_history_turns=1, profile=UserProfile(database=db),
        auto_extract=True, pending_turn_sink=db.enqueue_pending_memory_turns,
    )
    agent.run("lượt 1 rất sạch")
    agent.run("lượt 2 đẩy lượt 1 ra")
    # Exactly 2 interactive LLM turns; 0 synchronous consolidation LLM calls
    assert llm.generate.call_count == 2
    queued = db.fetch_pending_memory_turns()
    assert len(queued) == 2 and queued[0]["text"] == "lượt 1 rất sạch"
