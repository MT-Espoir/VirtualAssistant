"""Tests for unified SchedulerService task storage & to-do tools (add/list/complete/remove)."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from scheduler.alice_bridge import (
    add_core_task,
    complete_core_task,
    list_core_tasks,
    remove_core_task,
)
from scheduler.service import SchedulerService
from scheduler.store import SchedulerStore

from conftest import registry_with


def _svc(tmp_path: Path, name: str = "sched.db") -> SchedulerService:
    return SchedulerService(SchedulerStore(tmp_path / name))


def _reg(svc: SchedulerService):
    return registry_with(scheduler_core=svc)


# --------------------------- SchedulerService tasks --------------------------- #


def test_add_and_list_only_undone(tmp_path: Path):
    svc = _svc(tmp_path)
    svc.create_item(kind="TASK", title="mua sữa", context_tag="personal", status="UNSCHEDULED")
    svc.create_item(kind="TASK", title="nộp báo cáo", context_tag="personal", status="UNSCHEDULED")
    out = list_core_tasks(svc, include_done=False)
    assert "mua sữa" in out and "nộp báo cáo" in out


def test_add_rejects_empty(tmp_path: Path):
    svc = _svc(tmp_path)
    out = add_core_task(svc, "   ")
    assert "muốn thêm việc gì" in out
    assert svc.list_items(kind="TASK") == []


def test_complete_hides_from_default_list(tmp_path: Path):
    svc = _svc(tmp_path)
    add_core_task(svc, "mua sữa")
    assert "xong" in complete_core_task(svc, "sữa").lower()
    assert "Hiện không có việc nào" in list_core_tasks(svc, include_done=False)
    assert "mua sữa" in list_core_tasks(svc, include_done=True)


def test_find_by_keyword_accent_insensitive_and_id(tmp_path: Path):
    svc = _svc(tmp_path)
    it = svc.create_item(kind="TASK", title="Nộp báo cáo tuần", context_tag="personal", status="UNSCHEDULED")
    assert "xong" in complete_core_task(svc, "bao cao").lower()
    it2 = svc.create_item(kind="TASK", title="Việc khác", context_tag="personal", status="UNSCHEDULED")
    assert "xoá" in remove_core_task(svc, str(it2.id)).lower() or "xóa" in remove_core_task(svc, str(it2.id)).lower() or "Không thấy" not in complete_core_task(svc, str(it.id))


def test_remove_by_keyword(tmp_path: Path):
    svc = _svc(tmp_path)
    add_core_task(svc, "việc x")
    out = remove_core_task(svc, "việc x")
    assert "việc x" in out
    assert [it for it in svc.list_items(kind="TASK") if it.status != "CANCELLED"] == []
    assert "Không thấy" in remove_core_task(svc, "việc x")


def test_roundtrip_persists(tmp_path: Path):
    db = tmp_path / "persist.db"
    svc1 = SchedulerService(SchedulerStore(db))
    add_core_task(svc1, "mua sữa")
    svc2 = SchedulerService(SchedulerStore(db))
    assert [it.title for it in svc2.list_items(kind="TASK")] == ["mua sữa"]


# --------------------------- Tool việc cần làm --------------------------- #


def test_tool_add_and_list(tmp_path: Path):
    svc = _svc(tmp_path)
    reg = _reg(svc)
    assert "mua sữa" in reg.run("add_task", {"text": "mua sữa"})
    out = reg.run("list_tasks", {})
    assert "mua sữa" in out and "1 việc" in out


def test_tool_complete_ambiguous_asks(tmp_path: Path):
    svc = _svc(tmp_path)
    add_core_task(svc, "mua sữa")
    add_core_task(svc, "mua bánh")
    reg = _reg(svc)
    out = reg.run("complete_task", {"keyword": "mua"})
    assert "2 việc" in out and "muốn hoàn thành việc nào" in out


def test_tool_complete_single(tmp_path: Path):
    svc = _svc(tmp_path)
    add_core_task(svc, "mua sữa")
    reg = _reg(svc)
    assert "xong" in reg.run("complete_task", {"keyword": "sữa"}).lower()
    assert "Hiện không có" in list_core_tasks(svc)


def test_remove_task_is_destructive(tmp_path: Path):
    reg = _reg(_svc(tmp_path))
    assert reg.get("remove_task").destructive is True
    assert "xoá việc" in reg.get("remove_task").confirm_message(keyword="mua sữa")


def test_tools_absent_without_store():
    reg = registry_with(actions=MagicMock())
    assert not reg.has("add_task")


def test_write_failure_preserves_prior_state(tmp_path: Path, monkeypatch):
    """F07: failed storage write raises and preserves prior committed rows."""
    import sqlite3
    svc = _svc(tmp_path)
    add_core_task(svc, "mua sữa")

    def boom():
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(svc.store, "write", boom)
    with pytest.raises(sqlite3.OperationalError):
        add_core_task(svc, "nộp báo cáo")
    with pytest.raises(sqlite3.OperationalError):
        complete_core_task(svc, "mua sữa")
    monkeypatch.undo()
    svc2 = SchedulerService(SchedulerStore(tmp_path / "sched.db"))
    assert [(it.title, it.status) for it in svc2.list_items(kind="TASK")] == [("mua sữa", "UNSCHEDULED")]
