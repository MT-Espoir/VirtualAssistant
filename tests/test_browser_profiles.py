"""R2.1–R2.5: chọn profile Chrome qua bảng điều khiển, nhớ qua restart, câu chẩn đoán
và retry chỉ cho lệnh đọc. Bridge thật, socket giả (không mạng)."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from services.browser_bridge import BrowserBridge
from services.browser_profiles import BrowserProfileStore
from test_browser_connection_guard import (PROFILE_A, PROFILE_B, SESSION_A, SESSION_B,
                                           SESSION_C, TOKEN, Socket, hello, start, stop)


def _bridge(tmp_path):
    return BrowserBridge(token=TOKEN, profiles=BrowserProfileStore(tmp_path / "p.json"))


# --------------------------- kho profile --------------------------- #

def test_store_persists_selection_and_alias(tmp_path):
    store = BrowserProfileStore(tmp_path / "p.json")
    store.seen(PROFILE_A)
    store.select(PROFILE_A)
    store.set_alias(PROFILE_A, "  Cá   nhân ")
    again = BrowserProfileStore(tmp_path / "p.json")
    assert again.selected == PROFILE_A and again.alias(PROFILE_A) == "Cá nhân"


def test_store_rejects_unknown_profile_and_bad_alias(tmp_path):
    store = BrowserProfileStore(tmp_path / "p.json")
    with pytest.raises(ValueError):
        store.select(PROFILE_B)
    store.seen(PROFILE_A)
    for bad in ("", "x" * 41, "a\x00b"):
        with pytest.raises(ValueError):
            store.set_alias(PROFILE_A, bad)


def test_store_write_failure_keeps_old_selection(tmp_path, monkeypatch):
    from services import browser_profiles
    store = BrowserProfileStore(tmp_path / "p.json")
    store.seen(PROFILE_A)
    store.seen(PROFILE_B)
    store.select(PROFILE_A)

    def broken(*_a, **_k):
        raise OSError("đĩa đầy")
    monkeypatch.setattr(browser_profiles, "write_json", broken)
    with pytest.raises(OSError):
        store.select(PROFILE_B)
    assert store.selected == PROFILE_A


def test_corrupt_store_pins_nothing(tmp_path):
    (tmp_path / "p.json").write_text("{không phải json", encoding="utf-8")
    assert BrowserProfileStore(tmp_path / "p.json").selected is None


# --------------------------- bridge --------------------------- #

def test_first_profile_is_pinned_and_remembered_after_restart(tmp_path):
    async def scenario():
        bridge = _bridge(tmp_path)
        ws = Socket(bridge, hello(PROFILE_A, SESSION_A))
        task = await start(bridge, ws)
        assert bridge.connected and bridge.selected_profile_id == PROFILE_A
        await stop(ws, task)
        restarted = _bridge(tmp_path)               # Alice khởi động lại
        other = Socket(restarted, hello(PROFILE_B, SESSION_B))
        await restarted._handler(other)
        return restarted, other
    restarted, other = asyncio.run(scenario())
    assert restarted.selected_profile_id == PROFILE_A and other.closed
    assert restarted.connection_status["last_rejection"] == "profile_not_selected"
    # Profile bị từ chối vẫn được liệt kê để người dùng có thể chọn.
    assert {row["profile_id"] for row in restarted.profiles_snapshot()} == {PROFILE_A, PROFILE_B}


def test_selecting_another_profile_disconnects_the_old_one(tmp_path):
    async def scenario():
        bridge = _bridge(tmp_path)
        bridge.loop = asyncio.get_running_loop()
        ws_a = Socket(bridge, hello(PROFILE_A, SESSION_A))
        task_a = await start(bridge, ws_a)
        await bridge._handler(Socket(bridge, hello(PROFILE_B, SESSION_B)))  # bị từ chối
        bridge.select_profile(PROFILE_B)
        await asyncio.wait_for(task_a, 1)            # A bị ngắt
        ws_b = Socket(bridge, hello(PROFILE_B, SESSION_C))
        task_b = await start(bridge, ws_b)
        state = (bridge.connected, bridge.profile_id, ws_a.closed)
        await stop(ws_b, task_b)
        return state
    connected, profile, a_closed = asyncio.run(scenario())
    assert connected and profile == PROFILE_B and a_closed
    assert BrowserProfileStore(tmp_path / "p.json").selected == PROFILE_B


# --------------------------- bảng điều khiển --------------------------- #

def test_control_panel_lists_profiles_and_selects(tmp_path):
    from features.contract import LoadReport
    from services.control_panel import SystemControls
    from ui.control_panel import control_blocks
    from utils.control_settings import ControlSettings
    store = BrowserProfileStore(tmp_path / "p.json")
    store.seen(PROFILE_A)
    store.seen(PROFILE_B)
    store.select(PROFILE_A)
    bridge = BrowserBridge(token=TOKEN, profiles=store)
    panel = SystemControls(LoadReport(), store=ControlSettings(tmp_path / "s.json"),
                           browser=bridge)
    panel.browser_alias(PROFILE_B, "Công việc")
    blocks = control_blocks(panel.snapshot(), "Chrome")
    fields = [b for b in blocks if b[0] == "field"]
    assert ("field", "Công việc", "chưa chọn") in fields
    select = next(btn for b in blocks if b[0] == "buttons" for btn in b[1]
                  if btn[1].get("action") == "browser_select")
    panel.browser_select(select[1]["profile_id"])
    assert store.selected == PROFILE_B


# --------------------------- chẩn đoán và retry --------------------------- #

class _Down:
    connection_id = None
    selected_profile_label = "Cá nhân"
    connection_status = {"state": "awaiting_selected_profile",
                         "last_rejection": "profile_not_selected"}

    def __init__(self, reason):
        self.reason, self.sent = reason, []

    def send_command(self, **cmd):
        self.sent.append(cmd["action"])
        return {"type": "ERROR", "reason": self.reason, "outcome": "failed", "message": "x"}


def _tool(browser, name, args):
    from agent.tools import ToolRegistry
    from features.browser.tools import _register_browser_tools
    reg = ToolRegistry()
    _register_browser_tools(reg, browser)
    return reg.run_result(name, args)


def test_no_client_does_not_claim_chrome_is_closed():
    result = _tool(_Down("no_client"), "browser_media_control", {"action": "pause"})
    assert result.reason == "no_client" and "chưa kết nối" in result
    assert "đã tắt" not in result and "Chrome đang mở" in result


def test_pinned_profile_offline_names_it_and_points_to_the_panel():
    result = _tool(_Down("selected_profile_disconnected"), "browser_list_tabs", {})
    assert "(Cá nhân)" in result and "bảng điều khiển" in result
    assert "Một profile khác đang chờ được chọn." in result


def test_reads_retry_once_on_transport_error_but_commands_never_do():
    reads = _Down("transport_error")
    _tool(reads, "browser_list_tabs", {})
    assert reads.sent == ["GET_TABS", "GET_TABS"]
    media = _Down("transport_error")
    _tool(media, "browser_media_control", {"action": "next"})
    assert media.sent == ["CONTROL_MEDIA"]                  # lệnh có side effect: không retry
