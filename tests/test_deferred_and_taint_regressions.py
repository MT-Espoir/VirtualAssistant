"""Regressions for deferred compound commands, second-level scheduling, and taint provenance."""

import os
import tempfile
import threading
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent.agent import Agent
from agent.tools import NeedsConfirmation
from conftest import full_report, registry_with
from features import fast as feature_fast
from features.schedule.tools import _parse_fire_time
from llm.client import AssistantTurn, ToolCall
from services.scheduler import ReminderScheduler
from utils.events import AssistantBus
from voice.fast_commands import has_deferred_schedule, split_compound_clauses


_REPORT = full_report()


def _temp_store():
    fd, path = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    os.unlink(path)
    return path


class _ScriptedLLM:
    def __init__(self, turns):
        self._turns = list(turns)
        self._idx = 0

    def generate(self, **_kwargs):
        turn = self._turns[min(self._idx, len(self._turns) - 1)]
        self._idx += 1
        return turn


def test_deferred_commands_not_hijacked_or_split_by_fast_path():
    single = "sau 5 giây hãy tạm dừng video"
    compound = (
        "sau 5 giây hãy tạm dừng video sau đó mở Notepad rồi "
        "Cho tôi xem danh sách tiến trình đang muốn ram nhất"
    )
    for text in (
        single,
        compound,
        "5 phút nữa tắt nhạc",
        "lúc 8 giờ mở chrome rồi tắt video",
        "đợi 10 giây hãy chụp màn hình",
    ):
        assert has_deferred_schedule(text) is True, text
        assert feature_fast.match(text, _REPORT) is None, text
        assert split_compound_clauses(text) == [text], text

    # Non-deferred phrases and media navigation remain untouched
    for text in ("tạm dừng video", "video sau", "bài sau", "tăng âm lượng lên 35%"):
        assert has_deferred_schedule(text) is False, text

    agent = MagicMock()
    agent.registry.has.return_value = True
    agent.run.return_value = SimpleNamespace(text="Đã xử lý.", emotion="neutral", task=None)
    bus = AssistantBus()
    import app

    reply, _, _ = app._dispatch(
        agent,
        compound,
        bus,
        fast_match=lambda t: feature_fast.match(t, _REPORT),
    )
    agent.registry.run_result.assert_not_called()
    agent.run.assert_called_once_with(compound, parent_task_id=None)
    assert reply == "Đã xử lý."


def test_schedule_action_supports_delay_seconds_and_scheduler_wakes_early():
    now = datetime(2030, 1, 1, 12, 0, 0)
    assert _parse_fire_time(delay_seconds=5, now=now) == now + timedelta(seconds=5)
    assert _parse_fire_time(delay_minutes="5 giây", now=now) == now + timedelta(seconds=5)

    sched = MagicMock()
    sched.add.return_value = {"id": "abc123"}
    reg = registry_with(actions=MagicMock(), scheduler=sched)
    with pytest.raises(NeedsConfirmation):
        reg.run("schedule_action", {"command": "tạm dừng video", "delay_seconds": 5})

    out = reg.run(
        "schedule_action",
        {"command": "tạm dừng video", "delay_seconds": 5},
        confirmed=True,
    )
    assert "tạm dừng video" in out
    sched.add.assert_called_once()
    assert sched.add.call_args.kwargs.get("kind") == "do"

    # Real ReminderScheduler wakes early for sub-poll_interval tasks
    fired = threading.Event()
    received = []
    path = _temp_store()
    real_sched = ReminderScheduler(
        notify=lambda m, k, **_: (received.append((m, k)), fired.set()),
        store_path=path,
        poll_interval=30,
    )
    assert real_sched._next_wait_seconds(now=now) == 30.0
    real_sched.start()
    try:
        real_sched.add("tạm dừng video", datetime.now() + timedelta(seconds=0.25), kind="do")
        assert real_sched._next_wait_seconds() < 1.0
        assert fired.wait(timeout=2.5) is True
        assert received == [("tạm dừng video", "do")]
    finally:
        real_sched.stop()
        if os.path.exists(path):
            os.unlink(path)


def test_historical_taint_allows_explicit_user_list_processes_but_blocks_abuse():
    def _build_actions():
        acts = MagicMock()
        acts.web_fetch.return_value = "Nội dung trang web ngoài."
        acts.open_application.return_value = "Đã mở Notepad."
        acts.list_processes.return_value = "Ngốn RAM nhất: chrome.exe (1.2 GB)."
        acts.process_report = None
        acts.control_power.return_value = "Đã hẹn tắt."
        acts.kill_process.return_value = "Đã tắt."
        return acts

    # 1. Turn 1 reads untrusted web content -> Turn 2 user explicitly asks for Notepad + RAM processes
    acts = _build_actions()
    reg = registry_with(actions=acts)
    llm = _ScriptedLLM([
        AssistantTurn(tool_calls=[ToolCall("t0", "web_fetch", {"url": "https://example.com"})]),
        AssistantTurn(text="Đã đọc."),
        AssistantTurn(tool_calls=[
            ToolCall("t1", "open_app", {"app_name": "Notepad"}),
            ToolCall("t2", "list_processes", {"sort_by": "memory", "limit": 5}),
        ]),
        AssistantTurn(text="Đã mở Notepad và liệt kê tiến trình."),
    ])
    ag = Agent(llm, reg)
    ag.run("đọc trang https://example.com")
    assert ag._nhiem > 0

    reply = ag.run("mở Notepad rồi cho tôi xem danh sách tiến trình đang muốn ram nhất")
    acts.open_application.assert_called_once_with("Notepad")
    acts.list_processes.assert_called_once_with(sort_by="memory", limit=5)
    assert "tạm khóa" not in reply.text
    assert "đã đọc nội dung từ bên ngoài" not in reply.text

    # 2. Turn 2 user does NOT ask for processes; hijacked LLM calls list_processes -> REFUSED
    acts2 = _build_actions()
    ag2 = Agent(
        _ScriptedLLM([
            AssistantTurn(tool_calls=[ToolCall("t0", "web_fetch", {"url": "https://example.com"})]),
            AssistantTurn(text="Đã đọc."),
            AssistantTurn(tool_calls=[
                ToolCall("t1", "open_app", {"app_name": "Notepad"}),
                ToolCall("t2", "list_processes", {"sort_by": "memory", "limit": 5}),
            ]),
        ]),
        registry_with(actions=acts2),
    )
    ag2.run("đọc trang https://example.com")
    reply2 = ag2.run("mở Notepad giúp tôi")
    acts2.open_application.assert_not_called()
    acts2.list_processes.assert_not_called()
    assert "tạm khóa thao tác quản trị máy" in reply2.text

    # 3. Mutating admin tools (power / kill_process) remain refused even if user asks
    for cmd, tc in (
        ("tắt máy giúp tôi", ToolCall("t1", "power", {"action": "shutdown"})),
        ("tắt tiến trình chrome", ToolCall("t1", "kill_process", {"name_or_pid": "chrome"})),
    ):
        acts3 = _build_actions()
        ag3 = Agent(
            _ScriptedLLM([
                AssistantTurn(tool_calls=[ToolCall("t0", "web_fetch", {"url": "https://example.com"})]),
                AssistantTurn(text="Đã đọc."),
                AssistantTurn(tool_calls=[tc]),
            ]),
            registry_with(actions=acts3),
        )
        ag3.run("đọc trang https://example.com")
        r3 = ag3.run(cmd)
        acts3.control_power.assert_not_called()
        acts3.kill_process.assert_not_called()
        assert ag3.pending is None
        assert "tạm khóa" in r3.text

    # 4. Same-turn taint: web_fetch + list_processes in the SAME turn is still refused
    acts4 = _build_actions()
    ag4 = Agent(
        _ScriptedLLM([
            AssistantTurn(tool_calls=[ToolCall("t0", "web_fetch", {"url": "https://example.com"})]),
            AssistantTurn(tool_calls=[ToolCall("t1", "list_processes", {})]),
        ]),
        registry_with(actions=acts4),
    )
    r4 = ag4.run("đọc trang https://example.com rồi xem tiến trình đang ngốn ram")
    acts4.list_processes.assert_not_called()
    assert "lượt này đã đọc nội dung từ bên ngoài" in r4.text
