"""R1.4: sink outcome một dòng mỗi task, đọc bản ghi legacy, purge 90 ngày.
Xem `docs/alice_result_contract_spec.md` §9.1 và D2."""

import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace

from agent.agent import Agent
from agent.results import ActionResult, Task
from agent.tools import Tool, ToolRegistry
from llm.client import AssistantTurn, ToolCall
from memory.alerts import _da_chay
from memory.outcomes import TaskOutcomeSink, is_verified_outcome, outcome_label
from persistence import LocalDatabase


def _ok(name="luu", render="Đã lưu."):
    return ActionResult(render, name=name, status="verified", reason="ok", layer="local")


def _rows(db_path):
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute("SELECT * FROM interaction_outcomes ORDER BY id").fetchall()


def test_one_row_per_task_without_transcript_or_render(tmp_path):
    db = LocalDatabase(tmp_path / "a.db")
    sink = TaskOutcomeSink(db)
    task = Task("fast", [_ok(render="Mật khẩu wifi là hunter2")])
    sink.record(task)
    [row] = _rows(tmp_path / "a.db")
    assert (row["result"], row["user_text"], row["assistant_text"], row["source"]) == (
        "verified", "", "", "task_v1")
    assert "hunter2" not in row["payload_json"]
    [record] = LocalDatabase(tmp_path / "a.db").outcomes()      # đọc lại sau "restart"
    assert record["task_id"] == task.task_id and record["tool"] == ["luu"]
    assert record["actions_summary"][0]["action_id"] == task.actions[0].action_id
    assert is_verified_outcome(record) and outcome_label(record) == "verified"


def test_same_task_is_written_once(tmp_path):
    db = LocalDatabase(tmp_path / "a.db")
    sink, task = TaskOutcomeSink(db), Task("fast", [_ok()])
    sink.record(task)
    sink.record(task)
    assert len(_rows(tmp_path / "a.db")) == 1


def test_legacy_done_is_never_read_as_verified():
    legacy = {"ket_qua": "xong", "cau": "mở chrome"}
    assert outcome_label(legacy) == "legacy_completed_unverified"
    assert not is_verified_outcome(legacy)
    assert outcome_label({"ket_qua": "loi_tool"}) == "loi_tool"
    task_legacy = {"contract_version": 1, "status": "verified", "legacy": True}
    assert not is_verified_outcome(task_legacy)


def test_purge_removes_rows_older_than_ninety_days(tmp_path):
    db = LocalDatabase(tmp_path / "a.db")
    now = datetime(2030, 6, 1, 12, 0)
    old = TaskOutcomeSink(db, clock=lambda: now - timedelta(days=91))
    old.record(Task("fast", [_ok()]))
    db.record_outcome({"khi": (now - timedelta(days=200)).isoformat(), "ket_qua": "xong",
                       "cau": "câu cũ có transcript"})
    TaskOutcomeSink(db, clock=lambda: now).record(Task("fast", [_ok()]))
    rows = _rows(tmp_path / "a.db")
    assert len(rows) == 1 and rows[0]["source"] == "task_v1"


def test_sink_failure_never_breaks_the_turn():
    class Broken:
        def record_task_outcome(self, *_a, **_k):
            raise sqlite3.OperationalError("locked")

        def purge_outcomes_before(self, _cutoff):
            raise sqlite3.OperationalError("locked")
    TaskOutcomeSink(Broken()).record(Task("fast", [_ok()]))


# --------------------------- Agent và entry point --------------------------- #

class _Sink:
    def __init__(self):
        self.tasks = []

    def record(self, task, **_kw):
        self.tasks.append(task)


class _ScriptLLM:
    def __init__(self, turns):
        self.turns = list(turns)

    def generate(self, *, system, messages, tools):
        return self.turns.pop(0)


def _registry(**options):
    reg = ToolRegistry()
    reg.register(Tool("luu", "lưu", {"type": "object", "properties": {}},
                      lambda: "Đã lưu.", evidence_policy="local_commit", **options))
    return reg


def test_agent_records_task_only_when_it_closes():
    sink = _Sink()
    agent = Agent(_ScriptLLM([AssistantTurn(tool_calls=[ToolCall("c", "luu", {})])]),
                  _registry(destructive=True), task_sink=sink)
    asked = agent.run("lưu đi")
    assert sink.tasks == []                   # còn chờ xác nhận: chưa có kết quả để ghi
    agent.run("có")
    assert sink.tasks == [asked.task] and asked.task.status == "verified"


def test_agent_turn_carries_parent_task_id():
    sink = _Sink()
    agent = Agent(_ScriptLLM([AssistantTurn(text="Chào.")]), ToolRegistry(), task_sink=sink)
    agent.run("chào", parent_task_id="routine-1")
    assert sink.tasks[0].parent_task_id == "routine-1"


def test_routine_records_root_and_fast_children(monkeypatch):
    import app
    from utils.config import config
    monkeypatch.setattr(config, "FAST_COMMANDS", True)
    monkeypatch.setattr(app, "_say", lambda *_a, **_k: None)
    sink = _Sink()
    agent = SimpleNamespace(registry=_registry(), task_sink=sink, pending=None)
    routines = SimpleNamespace(get=lambda _n: {"name": "sáng", "steps": ["a", "b"]})
    from unittest.mock import MagicMock
    app._run_routine(agent, routines, "sáng", MagicMock(), None, None,
                     fast_match=lambda _t: ("luu", {}))
    *children, root = sink.tasks
    assert root.entry_point == "routine" and root.status == "verified"
    assert [c.parent_task_id for c in children] == [root.task_id] * 2


def test_stale_reminder_is_recorded_as_cancelled(monkeypatch):
    import app
    from unittest.mock import MagicMock
    sink = _Sink()
    app._stale_reminder(SimpleNamespace(task_sink=sink), MagicMock(), "uống thuốc")
    [task] = sink.tasks
    assert (task.status, task.reason) == ("cancelled", "suppressed_by_dnd")
    assert task.actions[0].status == "not_attempted"


def test_task_sink_backs_up_database_once_before_enabling(tmp_path, monkeypatch):
    import app
    # Patch đúng object app đang giữ: test khác có thể reload `utils.config`.
    monkeypatch.setattr(app.config, "TASK_OUTCOMES_ENABLED", True)
    db = LocalDatabase(tmp_path / "a.db")
    assert isinstance(app._make_task_sink(db), TaskOutcomeSink)
    assert (tmp_path / "a.db.pre-task-outcomes.bak").exists()

    class NoBackup:
        path = tmp_path / "b.db"

        def backup(self, _dest):
            raise OSError("disk full")
    assert app._make_task_sink(NoBackup()) is None
    monkeypatch.setattr(app.config, "TASK_OUTCOMES_ENABLED", False)
    assert app._make_task_sink(db) is None


def test_alerts_understand_contract_records():
    ran = {"contract_version": 1,
           "actions_summary": [{"status": "dispatched"}]}
    blocked = {"contract_version": 1,
               "actions_summary": [{"status": "refused"}, {"status": "declined"}]}
    assert _da_chay(ran) and not _da_chay(blocked)
    assert _da_chay({"ket_qua": "xong"}) and not _da_chay({"ket_qua": "tu_choi"})
