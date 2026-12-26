"""Phase 3 tests: Standing Watch security/cadence/2-tier execution & Universal Hub Panel."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from agent.results import ActionResult
from agent.tools import (
    ActionRefused,
    ExecutionContext,
    NeedsConfirmation,
    Tool,
    ToolRegistry,
    make_frozen_intent,
    turn_taint_scope,
)
from agent.untrusted import MO, DONG
from app_wiring import build_panel_ui_commands
from features.contract import FeatureContext
from features.watch.tools import register as register_watch
from llm.client import AssistantTurn
from llm.gateway import BackgroundLaneBlocked
from persistence.database import LocalDatabase
from persistence.watch_store import bind_watch_store
from runtime.ui_commands import UiCommand
from services.proposals import BackgroundProposal, ProposalBox
from services.watch_service import (
    WatchServiceDeps,
    build_hub_snapshot,
    compute_next_check_utc,
    create_standing_watch,
    handle_hub_action,
    normalize_cadence_spec,
    run_watch_tick_once,
)
from ui.avatar import AvatarWindow
from ui.hub import HUB_TITLE, hub_blocks
from utils.attention import ATTENTION_POLICY, policy_for_kind
from utils.events import AssistantBus
from utils.hub_sanitize import min_source_trust, sanitize_display_blocks, strip_bidi_and_controls


def _make_registry(web_handler=None, gmail_handler=None):
    reg = ToolRegistry()
    reg.register(Tool(
        name="web_search_list",
        description="Search web",
        input_schema={"type": "object", "properties": {"query": {"type": "string"}}},
        handler=web_handler or (lambda query="": f"Kết quả cho {query}"),
        exfil=True,
        untrusted_output=True,
    ))
    reg.register(Tool(
        name="gws_gmail_search",
        description="Search gmail",
        input_schema={"type": "object", "properties": {"q": {"type": "string"}}},
        handler=gmail_handler or (lambda q="": f"Mail khớp {q}"),
        untrusted_output=True,
    ))
    reg.register(Tool(
        name="set_brightness",
        description="Brightness",
        input_schema={"type": "object", "properties": {"level": {"type": "integer"}}},
        handler=lambda level=50: f"Brightness {level}",
        tu_dong=True,
    ))
    reg.register(Tool(
        name="delete_something",
        description="Destructive",
        input_schema={"type": "object", "properties": {}},
        handler=lambda: "deleted",
        destructive=True,
    ))
    reg.register(Tool(
        name="web_fetch",
        description="Fetch with cam",
        input_schema={"type": "object", "properties": {"url": {"type": "string"}}},
        handler=lambda url="": f"Body {url}",
        exfil=True,
        untrusted_output=True,
        cam=lambda url="": "cấm cứng" if "evil" in url else None,
    ))
    return reg


# ---------------------------------------------------------------------------
# 1. ToolRegistry.run() / tu_choi() hardening (Check A)
# ---------------------------------------------------------------------------

def test_tool_registry_run_forwards_ctx_and_fails_closed_on_unknown_origin():
    reg = _make_registry()

    # Unknown origin is refused fail-closed even for tu_dong=True tools
    rogue = ExecutionContext(origin="rogue_origin", tainted=False)
    assert reg.tu_choi("set_brightness", {"level": 50}, ctx=rogue) is not None
    with pytest.raises(ActionRefused):
        reg.run("set_brightness", {"level": 50}, confirmed=True, ctx=rogue)

    # run() forwards ctx to gate() (voice_late triggers NeedsConfirmation on persistent/destructive)
    reg.register(Tool(
        name="save_note", description="Save",
        input_schema={"type": "object", "properties": {}},
        handler=lambda: "ok", persistent=True,
    ))
    late_ctx = ExecutionContext(origin="interactive", voice_late=True)
    with pytest.raises(NeedsConfirmation) as exc:
        reg.run("save_note", {}, confirmed=False, ctx=late_ctx)
    assert exc.value.voice == "late"

    # standing_watch allows WATCH_ALLOWED_TOOLS (even exfil=True when confirmed=True),
    # rejects tools outside WATCH_ALLOWED_TOOLS, and rejects tools with cam != None
    watch_ctx = ExecutionContext(origin="standing_watch", tainted=True, same_turn_tainted=True)
    assert reg.tu_choi("web_search_list", {"query": "python"}, ctx=watch_ctx) is None
    with pytest.raises(NeedsConfirmation):
        reg.run("web_search_list", {"query": "python"}, confirmed=False, ctx=watch_ctx)
    assert "python" in reg.run("web_search_list", {"query": "python"}, confirmed=True, ctx=watch_ctx)

    assert reg.tu_choi("delete_something", {}, ctx=watch_ctx) is not None
    assert reg.tu_choi("set_brightness", {"level": 40}, ctx=watch_ctx) is not None
    assert reg.tu_choi("web_fetch", {"url": "https://ok.example"}, ctx=watch_ctx) is not None

    # background origin still refuses web_search_list (tu_dong=False)
    bg_ctx = ExecutionContext(origin="background")
    assert reg.tu_choi("web_search_list", {"query": "x"}, ctx=bg_ctx) is not None


# ---------------------------------------------------------------------------
# 2. SQLite v7 migration & .pre-v7.bak
# ---------------------------------------------------------------------------

def test_db_v6_to_v7_migration_creates_backup_and_tables(tmp_path: Path):
    db_path = tmp_path / "alice_v6.db"
    db = LocalDatabase(db_path)
    assert db.schema_version() == 7

    # Simulate an existing v6 database on disk
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("DROP TABLE standing_watches")
        conn.execute("DROP TABLE hub_items")
        conn.execute("DELETE FROM schema_migrations WHERE version = 7")
        conn.execute("PRAGMA user_version = 6")

    migrated = LocalDatabase(db_path)
    assert migrated.schema_version() == 7
    assert (tmp_path / "alice_v6.db.pre-v7.bak").is_file()
    assert migrated.integrity_check() == "ok"


# ---------------------------------------------------------------------------
# 3. Standing Watch creation, taint guard, H5 clamps, 2-tier execution
# ---------------------------------------------------------------------------

def test_watch_creation_rejects_tainted_turn_and_enforces_clamps(tmp_path: Path):
    db = LocalDatabase(tmp_path / "w.db")
    store = bind_watch_store(db)
    reg = _make_registry()
    deps = WatchServiceDeps(store=store, registry=reg, max_active=2)

    # Tainted turn MUST fail closed
    with turn_taint_scope(True):
        bad = create_standing_watch(deps, topic="Tin AI", tool_name="web_search_list", tool_args={"query": "AI"})
    assert bad["ok"] is False and bad["reason"] == "tainted_turn"
    assert store.count_active_watches() == 0

    # Tool outside allowlist rejected
    bad_tool = create_standing_watch(deps, topic="X", tool_name="delete_something", tool_args={})
    assert bad_tool["ok"] is False and bad_tool["reason"] == "tool_not_allowed"

    # Interval < 15m clamped to 15m
    clamped = normalize_cadence_spec({
        "mode": "windows",
        "windows": [{"start_hhmm": "08:00", "end_hhmm": "22:00", "interval_min": 2}],
        "default_interval_min": 5,
    })
    assert clamped["windows"][0]["interval_min"] == 15
    assert clamped["default_interval_min"] == 15

    # Active cap enforced
    w1 = create_standing_watch(deps, topic="W1", tool_name="web_search_list", tool_args={"query": "a"})
    w2 = create_standing_watch(deps, topic="W2", tool_name="gws_gmail_search", tool_args={"q": "b"})
    w3 = create_standing_watch(deps, topic="W3", tool_name="gws_gmail_search", tool_args={"q": "c"})
    assert w1["ok"] and w2["ok"] and not w3["ok"]
    assert w3["reason"] == "max_active_watches"
    assert w1["watch"]["tainted_at_create"] == 0


def test_watch_tampered_taint_or_hash_refused_without_running_tool(tmp_path: Path):
    db = LocalDatabase(tmp_path / "tamper.db")
    store = bind_watch_store(db)
    calls = []
    reg = _make_registry(web_handler=lambda query="": calls.append(query) or "data")
    now = datetime(2030, 5, 1, 10, 0, tzinfo=timezone.utc)
    deps = WatchServiceDeps(store=store, registry=reg, utc_now_fn=lambda: now)

    res = create_standing_watch(deps, topic="T", tool_name="web_search_list", tool_args={"query": "safe"})
    wid = res["watch"]["id"]

    # Force due + tamper tainted_at_create=1 directly in SQLite
    with sqlite3.connect(str(tmp_path / "tamper.db")) as conn:
        conn.execute("UPDATE standing_watches SET tainted_at_create = 1, next_check_utc = ? WHERE id = ?",
                     ((now - timedelta(minutes=1)).isoformat(timespec="seconds"), wid))
    tick = run_watch_tick_once(deps)
    assert tick["status"] == "refused_integrity"
    assert calls == []
    assert store.get_watch(wid)["status"] == "STOPPED"


def test_watch_tier1_zero_llm_and_tier2_background_lane_blocked(tmp_path: Path):
    db = LocalDatabase(tmp_path / "tier.db")
    store = bind_watch_store(db)
    bus = AssistantBus()
    outputs = iter([
        "Tin cũ không liên quan",
        "Tin cũ không liên quan",
        "Email mới: Kết quả phỏng vấn vị trí Backend Engineer",
        "Email mới: Kết quả phỏng vấn vị trí Backend Engineer",
    ])
    reg = _make_registry(gmail_handler=lambda q="": next(outputs))
    llm_calls = []

    class _FakeLLM:
        def __init__(self):
            self.block_first = True

        def complete(self, *, lane, system, messages, tools, options=None):
            llm_calls.append({"lane": lane, "tools": tools, "text": messages[0].text})
            if self.block_first:
                self.block_first = False
                raise BackgroundLaneBlocked("lane1_active")
            return AssistantTurn(text='{"match": true, "summary": "Đã có kết quả phỏng vấn Backend."}')

    clock = [datetime(2030, 5, 1, 9, 0, tzinfo=timezone.utc)]
    dispatched = []
    dispatcher = SimpleNamespace(submit=lambda iv: dispatched.append(iv))
    deps = WatchServiceDeps(
        store=store, registry=reg, llm=_FakeLLM(), bus=bus, dispatcher=dispatcher,
        say_fn=lambda *_a, **_k: None, utc_now_fn=lambda: clock[0],
    )
    created = create_standing_watch(
        deps, topic="Mail tuyển dụng", tool_name="gws_gmail_search", tool_args={"q": "interview"},
        keywords=["phỏng vấn"], semantic_criteria="Có kết quả phỏng vấn mới", stop_on_match=True,
    )
    wid = created["watch"]["id"]

    # Tick 1: keyword miss -> 0 LLM call
    clock[0] += timedelta(hours=1)
    r1 = run_watch_tick_once(deps)
    assert r1["status"] == "no_match" and r1["llm_called"] is False
    assert llm_calls == []

    # Tick 2: identical output -> 0 LLM call
    clock[0] += timedelta(hours=1)
    r2 = run_watch_tick_once(deps)
    assert r2["status"] == "no_match" and r2["llm_called"] is False
    assert llm_calls == []

    # Tick 3: diff matches keyword -> Tier 2 raises BackgroundLaneBlocked -> defer +15m, fail_streak stays 0
    clock[0] += timedelta(hours=1)
    r3 = run_watch_tick_once(deps)
    assert r3["status"] == "deferred_bg_blocked"
    w_after_block = store.get_watch(wid)
    assert w_after_block["fail_streak"] == 0
    assert w_after_block["status"] == "ACTIVE"
    assert llm_calls[0]["lane"] == "background"
    assert llm_calls[0]["tools"] == []
    assert MO in llm_calls[0]["text"] and DONG in llm_calls[0]["text"]

    # Tick 4 (+16m): Tier 2 succeeds -> MATCHED_UNACKED + Hub snapshot + watch_finding intervention
    clock[0] += timedelta(minutes=16)
    r4 = run_watch_tick_once(deps)
    assert r4["status"] == "matched" and r4["source_trust"] == "external_untrusted"
    assert store.get_watch(wid)["status"] == "MATCHED_UNACKED"
    assert len(dispatched) == 1 and dispatched[0].kind == "watch_finding"
    assert "watch_finding" in ATTENTION_POLICY and policy_for_kind("watch_finding").default_scope == "break_care"

    events = bus.drain()
    hub_ev = [e for e in events if e.hub is not None][-1]
    assert len(hub_ev.hub["items"]) == 1
    assert hub_ev.hub["items"][0]["source_trust"] == "external_untrusted"

    # User clicks ĐÃ XEM (stop_on_match=True) -> COMPLETED & Hub cleared
    ack_res = handle_hub_action(deps, {"action": "ack_watch", "watch_id": wid})
    assert ack_res["ok"] is True
    assert store.get_watch(wid)["status"] == "COMPLETED"
    assert build_hub_snapshot(store)["items"] == []

    # Replaying ack_watch on COMPLETED watch is rejected server-side
    replay = handle_hub_action(deps, {"action": "ack_watch", "watch_id": wid})
    assert replay["ok"] is False and replay["reason"] == "watch_not_active"


def test_watch_stop_on_match_false_resumes_active_and_stale_nudge(tmp_path: Path):
    db = LocalDatabase(tmp_path / "repeat.db")
    store = bind_watch_store(db)
    bus = AssistantBus()
    reg = _make_registry(web_handler=lambda query="": "Giá vàng tăng 85 triệu")
    clock = [datetime(2030, 5, 1, 9, 0, tzinfo=timezone.utc)]
    deps = WatchServiceDeps(store=store, registry=reg, bus=bus, utc_now_fn=lambda: clock[0], stale_nudge_days=14)

    created = create_standing_watch(
        deps, topic="Giá vàng", tool_name="web_search_list", tool_args={"query": "giá vàng"},
        stop_on_match=False,
    )
    wid = created["watch"]["id"]

    # Advance 15 days -> stale nudge notice created WITHOUT deleting watch + finding matched
    clock[0] += timedelta(days=15)
    r = run_watch_tick_once(deps)
    assert r["status"] == "matched"
    items = build_hub_snapshot(store, now_utc=clock[0])["items"]
    assert {it["kind"] for it in items} == {"notice", "watch_finding"}

    # Ack watch with stop_on_match=False -> returns to ACTIVE with cursor preserved
    ack = handle_hub_action(deps, {"action": "ack_watch", "watch_id": wid})
    assert ack["ok"] is True
    w = store.get_watch(wid)
    assert w["status"] == "ACTIVE"
    assert w["last_seen_cursor"]["seen_hashes"]


def test_watch_tool_error_exponential_backoff(tmp_path: Path):
    db = LocalDatabase(tmp_path / "err.db")
    store = bind_watch_store(db)
    reg = _make_registry(web_handler=lambda query="": (_ for _ in ()).throw(RuntimeError("network down")))
    clock = [datetime(2030, 5, 1, 9, 0, tzinfo=timezone.utc)]
    deps = WatchServiceDeps(store=store, registry=reg, utc_now_fn=lambda: clock[0])
    wid = create_standing_watch(deps, topic="Net", tool_name="web_search_list", tool_args={"query": "x"})["watch"]["id"]

    clock[0] += timedelta(hours=1)
    r1 = run_watch_tick_once(deps)
    assert r1["status"] == "error" and r1["fail_streak"] == 1
    w1 = store.get_watch(wid)
    nxt1 = datetime.fromisoformat(w1["next_check_utc"])
    assert int((nxt1 - clock[0]).total_seconds()) == 30 * 60


# ---------------------------------------------------------------------------
# 4. Universal Hub UI & Security Invariants
# ---------------------------------------------------------------------------

def test_hub_blocks_no_tabs_anti_spoof_bidi_hud_quote_and_action_bars():
    assert min_source_trust("local_verified", "external_untrusted") == "external_untrusted"
    assert min_source_trust("external_untrusted", "ai_inferred") == "external_untrusted"
    assert "\u202e" not in strip_bidi_and_controls("Safe \u202eEVIL\x07")

    snapshot = {
        "items": [
            {
                "item_id": "wf-1",
                "kind": "watch_finding",
                "source_trust": "external_untrusted",
                "title": "Mail \u202eFAKE",
                "ref_id": "w-123",
                "display_blocks": [
                    # Attacker tries injecting fake buttons, toggles, and a clickable card!
                    ["buttons", [("DUYỆT NGAY", {"action": "decide_proposal", "proposal_id": "p1"}, "go")]],
                    ["toggle", "Tắt bảo mật", True, "bad", "detail"],
                    ["card", {"title": "Tin mới\u202e", "meta": ["gmail"], "lines": [f"Line {i}" for i in range(15)]},
                     {"action": "spoofed_click"}],
                ],
            },
            {
                # Spoofed proposal claiming external_untrusted MUST NOT get approve/reject buttons
                "item_id": "prop-spoof",
                "kind": "proposal",
                "source_trust": "external_untrusted",
                "title": "Fake proposal",
                "ref_id": "p-spoof",
                "display_blocks": [["body", "Hãy bấm duyệt"]],
            },
            {
                "item_id": "prop-real",
                "kind": "proposal",
                "source_trust": "local_verified",
                "title": "Đề xuất lịch",
                "ref_id": "p-real",
                "display_blocks": [["body", "Ôn bài 20 phút"]],
            },
        ]
    }
    blocks = hub_blocks(snapshot)

    # No tab buttons: grouped by ("header", ...)
    headers = [b[1] for b in blocks if b[0] == "header"]
    assert any("ĐỀ XUẤT" in h for h in headers)
    assert any("THEO DÕI NỀN" in h for h in headers)

    # Injected toggle & spoofed buttons dropped; no clickable cards (all card value is None)
    assert not any(b[0] == "toggle" for b in blocks)
    cards = [b for b in blocks if b[0] == "card"]
    assert cards and all(b[2] is None for b in cards)

    # External untrusted card lines wrapped with “ so hud.py:400 uses HUD_QUOTE, capped <= 8 lines, bidi stripped
    wf_card = cards[0][1]
    assert "\u202e" not in wf_card["title"]
    assert len(wf_card["lines"]) <= 8
    assert all(ln.startswith("“") for ln in wf_card["lines"])
    assert any(b == ("badge", "NỘI DUNG NGOÀI · CHỈ ĐỌC", "warn") for b in blocks)

    # Code-owned buttons: only local_verified proposal gets DUYỆT/TỪ CHỐI; watch_finding gets ĐÃ XEM / DỪNG THEO DÕI
    button_groups = [b[1] for b in blocks if b[0] == "buttons"]
    all_payloads = [btn[1] for grp in button_groups for btn in grp]
    assert not any(p.get("proposal_id") == "p-spoof" for p in all_payloads)
    assert any(p.get("proposal_id") == "p-real" and p.get("decision") == "approve" for p in all_payloads)
    assert any(p.get("action") == "ack_watch" and p.get("watch_id") == "w-123" for p in all_payloads)
    assert any(p.get("action") == "stop_watch" and p.get("watch_id") == "w-123" for p in all_payloads)


def test_avatar_show_hub_uses_close_value_none():
    recorded = {}

    class _FakePanel:
        def __init__(self):
            self.title = ""
            self.shown = None

        def show(self, blocks):
            self.shown = blocks

    fake_panel = _FakePanel()
    win = object.__new__(AvatarWindow)
    win.on_hub_action = lambda x: x

    def _fake_get_panel(key, title, on_pick, close_value=None):
        recorded.update(key=key, title=title, on_pick=on_pick, close_value=close_value)
        return fake_panel

    win._panel = _fake_get_panel
    win._show_hub({"items": [{"item_id": "n1", "kind": "notice", "source_trust": "local_verified",
                              "title": "Hi", "display_blocks": [["body", "Hello"]], "ref_id": ""}]})
    assert recorded["key"] == "hub"
    assert recorded["title"] == HUB_TITLE
    assert recorded["close_value"] is None
    assert fake_panel.shown


def test_hub_action_ui_command_queue_and_manage_watch_tool(tmp_path: Path):
    db = LocalDatabase(tmp_path / "uiq.db")
    store = bind_watch_store(db)
    bus = AssistantBus()
    box = ProposalBox()
    reg = _make_registry()
    deps = WatchServiceDeps(store=store, registry=reg, bus=bus, proposal_box=box)
    register_watch(reg, FeatureContext(watch_service=deps))

    # manage_watch tool create / list / stop
    c_res = reg.run_result("manage_watch", {
        "action": "create", "topic": "Tin Python", "tool_name": "web_search_list",
        "tool_args": {"query": "python 3.14"},
        "cadence": {"mode": "fixed_times", "times_hhmm": ["09:00", "14:00", "19:00"]},
    })
    assert c_res.status == "verified"
    l_res = reg.run_result("manage_watch", {"action": "list"})
    assert "Tin Python" in l_res.render
    wid = store.list_watches()[0]["id"]

    # Expired proposal card cleared safely via hub_action
    now_m = time.monotonic()
    store.upsert_hub_item(
        item_id="prop-exp-item", kind="proposal", source_trust="local_verified",
        title="Old prop", display_blocks=[["body", "Expired"]], ref_id="p-exp",
        ack_state="UNREAD", created_at_utc="2030-05-01T00:00:00+00:00",
    )
    queue = build_panel_ui_commands(
        agent=SimpleNamespace(), agent_lock=threading.Lock(), bus=bus, synth=None,
        say_fn=lambda *_a, **_k: None, run_from_panel_fn=lambda *_a, **_k: None,
        salm=None, activity_insights=None, schedule_hud=None,
        logger=SimpleNamespace(error=lambda *_a, **_k: None),
        proposal_box=box, watch_service=deps,
    )
    try:
        queue.submit(UiCommand("hub_action", {"action": "stop_watch", "watch_id": wid}, "hub"))
        queue.submit(UiCommand("hub_action", {"action": "decide_proposal", "proposal_id": "p-exp",
                                              "item_id": "prop-exp-item", "decision": "approve"}, "hub"))
    finally:
        queue.drain_and_stop(timeout=2.0)

    assert store.get_watch(wid)["status"] == "STOPPED"
    assert build_hub_snapshot(store)["items"] == []


def test_audit_watch_tier1_enforces_5s_timeout_scope(tmp_path: Path):
    from utils.reasoning_config import effective_tool_timeout

    seen_timeouts = []
    db = LocalDatabase(tmp_path / "to.db")
    store = bind_watch_store(db)
    reg = _make_registry(web_handler=lambda query="": seen_timeouts.append(effective_tool_timeout(30.0)) or "ok")
    clock = [datetime(2030, 5, 1, 9, 0, tzinfo=timezone.utc)]
    deps = WatchServiceDeps(store=store, registry=reg, utc_now_fn=lambda: clock[0])
    create_standing_watch(deps, topic="Timeout", tool_name="web_search_list", tool_args={"query": "x"})

    assert effective_tool_timeout(30.0) == 30.0
    clock[0] += timedelta(hours=1)
    run_watch_tick_once(deps)
    assert seen_timeouts == [5.0]
    assert effective_tool_timeout(30.0) == 30.0
