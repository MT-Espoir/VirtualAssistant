"""Các hàng của ma trận gate R1 (spec `alice_result_contract_spec.md` §13) chưa có test
riêng ở chỗ khác. Hàng đã có test nằm ở test_action_results / test_task_results /
test_task_outcomes / test_browser_close_snapshot / test_app_control."""

from types import SimpleNamespace

import pytest

from agent.results import ActionResult, Task
from agent.tools import Tool, ToolRegistry
from memory.outcomes import task_record


def _r(status, reason="ok"):
    return ActionResult("x", name="t", status=status, reason=reason, layer="local")


# Volume đặt 30, đọc lại 29 -> verified; đọc lại 27 -> unknown.
@pytest.mark.parametrize("read_back, status", [(0.29, "verified"), (0.27, "unknown")])
def test_volume_tolerance_row(monkeypatch, read_back, status):
    import sys
    from types import ModuleType
    from actions.system import system_control

    class Endpoint:
        value = 0.5
        def GetMasterVolumeLevelScalar(self): return self.value
        def SetMasterVolumeLevelScalar(self, _value, _ctx): self.value = read_back

    module = ModuleType("pycaw.pycaw")
    module.AudioUtilities = SimpleNamespace(
        GetSpeakers=lambda: SimpleNamespace(EndpointVolume=Endpoint()))
    monkeypatch.setitem(sys.modules, "pycaw", ModuleType("pycaw"))
    monkeypatch.setitem(sys.modules, "pycaw.pycaw", module)
    monkeypatch.setattr(system_control.os, "name", "nt")
    monkeypatch.setattr(system_control, "_co_initialize", lambda: None)
    assert system_control.control_volume(level=30).status == status


# SALM "bật nhắc khuya lúc 23:30" commit thành công -> verified + policy_before/after.
def test_salm_policy_change_carries_before_and_after_snapshots(tmp_path):
    from features.salm.late_night import LateNightPolicyStore
    from features.salm.runtime import SalmRuntime

    class Storage:
        database = None
        def append(self, _record): pass

    policy = LateNightPolicyStore(tmp_path / "p.json")
    salm = SalmRuntime("", storage=Storage(), late_night_policy=policy,
                       power=SimpleNamespace(), windows_probe=SimpleNamespace(),
                       gsmtc=SimpleNamespace(), wasapi=SimpleNamespace())
    reply = salm.try_late_night_command("bật nhắc khuya lúc 23:30", now=10)
    assert reply.status == "verified" and reply.evidence_policy == "local_commit"
    before, after = reply.evidence
    assert (before["kind"], before["value"]) == ("policy_before",
                                                 {"enabled": False, "cutoff_minute": None})
    assert (after["kind"], after["value"]) == ("policy_after",
                                               {"enabled": True, "cutoff_minute": 1410})
    summary = task_record(Task("salm", [reply]))["actions_summary"][0]
    assert summary["evidence"][1]["value"]["cutoff_minute"] == 1410
    assert "observed_at" not in summary["evidence"][0]      # mốc monotonic không ra đĩa


# Routine 3 bước, bước 2 unknown -> gốc partial, câu kết nêu bước 2.
def test_routine_tail_names_the_failing_step(monkeypatch):
    import app
    said, queue = [], [Task("fast", [_r("verified")]),
                       Task("fast", [_r("unknown", "deadline_exceeded")]),
                       Task("fast", [_r("verified")])]
    monkeypatch.setattr(app, "_dispatch",
                        lambda *_a, **_k: ("ok", None, queue.pop(0)))
    monkeypatch.setattr(app, "_say", lambda _s, _b, text, _e: said.append(text))
    agent = SimpleNamespace(pending=None, task_sink=None)
    app._run_routine(agent, SimpleNamespace(get=lambda _n: {"name": "sáng",
                                                            "steps": ["a", "b", "c"]}),
                     "sáng", None, None, None)
    assert "bước 2 chưa thành công" in said[-1]


# Routine có bước cần xác nhận, người dùng nói "không" -> bước sau not_attempted,
# gốc partial/user_declined.
def test_routine_decline_marks_remaining_steps_not_attempted(monkeypatch):
    import app
    sink, waiting = SimpleNamespace(tasks=[]), Task("agent")
    sink.record = lambda task, **_: sink.tasks.append(task)
    agent = SimpleNamespace(pending=None, task_sink=sink)
    queue = [Task("fast", [_r("verified")]), waiting]

    def fake_dispatch(_agent, step, _bus, _fast=None, **_kw):
        if step == "b":
            agent.pending = {"name": "x"}
        return "ok", None, queue.pop(0)

    monkeypatch.setattr(app, "_dispatch", fake_dispatch)
    monkeypatch.setattr(app, "_say", lambda *_a: None)
    paused = app._run_routine(agent, SimpleNamespace(
        get=lambda _n: {"name": "sáng", "steps": ["a", "b", "c", "d"]}), "sáng",
        None, None, None)
    agent.pending = None
    waiting.add(_r("declined", "user_declined"))
    app._resume_routine(agent, paused, waiting, None, None, None)
    root = sink.tasks[-1]
    assert (root.status, root.reason) == ("partial", "user_declined")
    assert [a.status for a in root.actions].count("not_attempted") == 2


# Restart giữa chừng lịch có task_id -> task con nối đúng task gốc sau restart.
def test_schedule_task_id_survives_restart(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    import app
    from scheduler.reminders import ReminderEngine
    from scheduler.service import SchedulerService
    from scheduler.store import SchedulerStore
    db = tmp_path / "r.db"
    svc = SchedulerService(SchedulerStore(db))
    entry = svc.schedule_action("tắt đèn", datetime(2030, 1, 1, 8, 0, tzinfo=timezone.utc))
    seen = {}
    restarted_store = SchedulerStore(db)
    restarted_engine = ReminderEngine(
        restarted_store,
        on_action=lambda item: seen.update(id=item.action_task_id),
    )
    restarted_engine.process_due(datetime(2030, 1, 1, 8, 1, tzinfo=timezone.utc))
    assert seen["id"] == entry.action_task_id

    sink = SimpleNamespace(tasks=[])
    sink.record = lambda task, **_: sink.tasks.append(task)
    child = Task("fast", [_r("verified")])
    monkeypatch.setattr(app, "_dispatch", lambda *_a, parent_task_id=None, **_k: (
        "ok", None, setattr(child, "parent_task_id", parent_task_id) or child))
    monkeypatch.setattr(app, "_submit_proactive_speech", lambda *_a: True)
    app._run_scheduled(None, None, SimpleNamespace(task_sink=sink), None, "tắt đèn", "do",
                       task_id=entry.action_task_id)
    assert sink.tasks[-1].task_id == entry.action_task_id == child.parent_task_id


# R1.5: mỗi action có mốc monotonic, mức bằng chứng đã khai, và outcome ghi thời lượng.
def test_registry_stamps_timing_and_evidence_policy():
    reg = ToolRegistry()
    reg.register(Tool("doc", "", {}, lambda: "26 độ", evidence_policy="read"))
    result = reg.run_result("doc", {})
    assert result.evidence_policy == "read" and result.duration_ms is not None
    summary = task_record(Task("agent", [result]))["actions_summary"][0]
    assert summary["evidence_policy"] == "read" and summary["duration_ms"] >= 0


# Đóng tab: một tab remove lỗi, một tab đóng -> action failed có side effect, task failed,
# câu nói nêu số thật (spec §13 sửa theo D9, 2026-11-12).
def test_partial_close_is_one_failed_action_with_real_counts():
    from features.browser.tools import _register_browser_tools
    from test_r0_findings import ExtensionFixtureBridge
    bridge = ExtensionFixtureBridge(fail_ids=[22])
    bridge.tabs.append({'id': 22, 'title': 'r0 second', 'url': 'https://r0.example.invalid/two'})
    bridge.initial_tabs = [dict(t) for t in bridge.tabs]
    reg = ToolRegistry()
    _register_browser_tools(reg, bridge)
    gated = reg.gate('browser_close_tab', {'keyword': 'r0'})
    result = reg.run_result('browser_close_tab', gated['arguments'], confirmed=True)
    assert bridge.removed == [11] and [t['id'] for t in bridge.tabs] == [22]
    assert (result.status, result.reason, result.side_effect_possible) == (
        'failed', 'remote_error', True)
    assert 'đã đóng 1 tab' in result.lower() and 'còn 1 tab đang mở' in result
    assert Task('agent', [result]).status == 'failed'
