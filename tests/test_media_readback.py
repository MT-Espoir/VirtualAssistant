"""Read-back pause/play YouTube (spec §12, §13): verified đúng tab, ngân sách 150 ms của
fast path, hậu kiểm nền tới 1,5 s và câu sửa khi mâu thuẫn."""

import sqlite3
import time
from types import SimpleNamespace

from agent.results import Task
from agent.tools import ToolRegistry
from features.browser.tools import FAST_MEDIA_READBACK_S, _register_browser_tools


class FakeMedia:
    """Một tab YouTube (id 5); lệnh có tác dụng sau `delay` giây, hoặc không bao giờ."""

    def __init__(self, paused=False, delay=0.0, stuck=False):
        self.paused, self.delay, self.stuck = paused, delay, stuck
        self.pending = None
        self.sent = []
        self.connection_id = "fixture"

    def _state(self):
        if self.pending and time.monotonic() >= self.pending[0]:
            self.paused, self.pending = self.pending[1], None
        return {"type": "MEDIA_STATE", "tabId": 5, "domain": "www.youtube.com", "found": True,
                "paused": self.paused, "isPlaying": not self.paused}

    def send_command(self, **cmd):
        self.sent.append(cmd)
        if cmd["action"] == "GET_MEDIA_STATE":
            return self._state()
        action = cmd["mediaAction"]
        target = {"PAUSE": True, "PLAY": False, "TOGGLE": not self.paused}.get(action)
        if target is not None and not self.stuck:
            self.pending = (time.monotonic() + self.delay, target)
        return {"type": "STATUS", "action": "CONTROL_MEDIA", "success": True}


def _run(media, action="pause", **extra):
    reg = ToolRegistry()
    _register_browser_tools(reg, media)
    return reg.run_result("browser_media_control", dict({"action": action}, **extra))


def test_pause_is_verified_on_the_same_tab_with_evidence():
    media = FakeMedia()
    result = _run(media)
    assert (result.status, result.layer) == ("verified", "page")
    assert result == "Đã tạm dừng video."
    control = next(c for c in media.sent if c["action"] == "CONTROL_MEDIA")
    assert control["tabId"] == 5                               # ra lệnh đúng tab đã đọc
    assert result.evidence[-1]["target"]["tab_id"] == 5
    assert result.evidence[-1]["value"] == {"paused": True, "is_playing": False}


def test_toggle_expects_the_opposite_of_the_state_before():
    result = _run(FakeMedia(paused=True), "toggle")
    assert result.status == "verified" and result == "Đã phát video."


def test_fast_path_late_read_back_is_dispatched_then_verified_without_speech():
    media = FakeMedia(delay=0.4)
    result = _run(media, _readback_s=FAST_MEDIA_READBACK_S)
    assert result.status == "dispatched" and result == "Đã gửi lệnh tạm dừng video."
    status, reason, correction, evidence = result.follow_up()
    assert (status, reason, correction) == ("verified", "ok", None)
    assert evidence[-1]["value"]["paused"] is True


def test_fast_path_contradiction_returns_a_short_correction():
    result = _run(FakeMedia(stuck=True), _readback_s=FAST_MEDIA_READBACK_S)
    status, reason, correction, _ = result.follow_up()
    assert (status, reason) == ("unknown", "deadline_exceeded")
    assert correction == "Video vẫn đang phát, lệnh tạm dừng vừa rồi chưa có tác dụng."


def test_agent_turn_waits_up_to_deadline_then_reports_what_it_saw():
    started = time.monotonic()
    result = _run(FakeMedia(stuck=True))
    assert 1.4 <= time.monotonic() - started < 2.5
    assert (result.status, result.reason) == ("unknown", "deadline_exceeded")
    assert "vẫn đang phát" in result and not hasattr(result, "follow_up")


def test_no_youtube_tab_keeps_old_dispatched_behaviour():
    class NoTab(FakeMedia):
        def send_command(self, **cmd):
            self.sent.append(cmd)
            if cmd["action"] == "GET_MEDIA_STATE":
                return {"type": "ERROR", "message": "Cannot read media state."}
            return {"type": "ERROR", "message": "No active YouTube tab found."}
    result = _run(NoTab())
    assert (result.status, result.reason) == ("failed", "target_not_found")


def test_follow_up_updates_task_and_speaks_only_on_contradiction(monkeypatch):
    import app
    said, sink = [], SimpleNamespace(tasks=[])
    sink.record = lambda task, **_: sink.tasks.append(task.status)
    monkeypatch.setattr(app, "_correction_sink", said.append)
    agent = SimpleNamespace(task_sink=sink)

    late = _run(FakeMedia(delay=0.3), _readback_s=FAST_MEDIA_READBACK_S)
    app._follow_up_action(agent, Task("fast", [late]), late)
    assert late.status == "verified" and sink.tasks[-1] == "verified" and said == []

    stuck = _run(FakeMedia(stuck=True), _readback_s=FAST_MEDIA_READBACK_S)
    app._follow_up_action(agent, Task("fast", [stuck]), stuck)
    assert stuck.status == "unknown" and said == [
        "Video vẫn đang phát, lệnh tạm dừng vừa rồi chưa có tác dụng."]


def test_rerecording_a_task_updates_its_single_row(tmp_path):
    from memory.outcomes import TaskOutcomeSink
    from persistence import LocalDatabase
    db = LocalDatabase(tmp_path / "a.db")
    sink = TaskOutcomeSink(db)
    result = _run(FakeMedia(delay=0.4), _readback_s=FAST_MEDIA_READBACK_S)
    task = Task("fast", [result])
    sink.record(task)
    result.status, result.reason = "verified", "ok"
    sink.record(task)
    with sqlite3.connect(tmp_path / "a.db") as conn:
        rows = conn.execute("SELECT result FROM interaction_outcomes").fetchall()
    assert rows == [("verified",)]
