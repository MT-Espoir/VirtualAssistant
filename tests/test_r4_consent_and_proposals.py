"""Tests for R4 opt-in consent contract and UI-only background proposal approval."""

from types import SimpleNamespace
import threading
import time

from app_wiring import build_panel_ui_commands
from runtime.ui_commands import UiCommand
from services.proposals import BackgroundProposal, ProposalBox
from ui.panels import proposal_blocks
from utils.consent import (
    R4_CONSENT_SCOPES,
    grant_r4_consent,
    has_r4_consent,
    r4_consent_snapshot,
    r4_learning_bindings,
    revoke_r4_consent,
)
from utils.control_settings import ControlSettings
from utils.events import AssistantBus
from utils.privacy import runtime_learning_bindings


def test_r4_consent_defaults_false_and_fail_closed(tmp_path):
    cfg_path = tmp_path / "control-settings.json"
    settings = ControlSettings(path=cfg_path)

    snap = r4_consent_snapshot(settings)
    assert snap == {scope: False for scope in sorted(R4_CONSENT_SCOPES)}
    assert has_r4_consent("unknown_scope", settings) is False
    assert r4_learning_bindings(settings) == runtime_learning_bindings()

    # Non-boolean corrupted setting stays fail-closed
    cfg_path.write_text('{"version": 1, "values": {"consent.r4.proactive_proposals": "yes"}}', encoding="utf-8")
    assert has_r4_consent("proactive_proposals", settings) is False

    # Non-UI actor cannot grant consent
    try:
        grant_r4_consent("proactive_proposals", settings=settings, actor="background_job")
        raise AssertionError("Expected PermissionError")
    except PermissionError:
        pass

    grant_r4_consent("background_memory_consolidation", settings=settings, actor="user_ui")
    grant_r4_consent("proactive_proposals", settings=settings, actor="user_ui")
    assert has_r4_consent("background_memory_consolidation", settings) is True
    assert r4_learning_bindings(settings)["auto_extract"] is True
    assert r4_learning_bindings(settings)["auto_tune"] is False

    revoke_r4_consent("background_memory_consolidation", settings=settings)
    assert has_r4_consent("background_memory_consolidation", settings) is False


def test_proposal_box_requires_consent_trust_and_ui_only_approval():
    box = ProposalBox(max_pending=4, default_ttl_s=60.0)
    now = time.monotonic()
    approved, rejected = [], []

    p = BackgroundProposal(
        proposal_id="prop-1",
        kind="goal_suggestion",
        title="Đề xuất lịch ôn bài",
        summary="Tạo nhắc nhở ôn tập 20 phút lúc 20:00.",
        payload={"action": "add_goal"},
        created_at=now,
        expires_at=now + 60.0,
        source_trust="local_verified",
    )
    # Blocked when consent is disabled or source is external_untrusted
    assert box.submit(p, consent_enabled=False, on_approve=approved.append) is None
    untrusted = BackgroundProposal(
        proposal_id="prop-bad", kind="goal", title="x", summary="y",
        payload={}, created_at=now, expires_at=now + 60.0, source_trust="external_untrusted",
    )
    assert box.submit(untrusted, consent_enabled=True, on_approve=approved.append) is None

    preview = box.submit(p, consent_enabled=True, on_approve=approved.append, on_reject=rejected.append)
    assert preview == {
        "proposal_id": "prop-1",
        "kind": "goal_suggestion",
        "title": "Đề xuất lịch ôn bài",
        "summary": "Tạo nhắc nhở ôn tập 20 phút lúc 20:00.",
    }

    # Voice approval MUST be forbidden and leave proposal pending for UI
    assert box.decide("prop-1", "approve", origin="voice") == (False, "voice_approval_forbidden")
    assert box.pending_ids() == ["prop-1"]

    # UI approval with matching proposal_id executes callback once and rejects replay
    assert box.decide("prop-1", "approve", origin="ui") == (True, "approved")
    assert len(approved) == 1 and approved[0].proposal_id == "prop-1"
    assert rejected == []
    assert box.decide("prop-1", "approve", origin="ui") == (False, "not_found")

    # Expired proposal refuses
    expired = BackgroundProposal(
        proposal_id="prop-exp", kind="goal", title="old", summary="old",
        payload={}, created_at=now - 10, expires_at=now - 1.0,
    )
    assert box.submit(expired, consent_enabled=True, on_approve=approved.append) is None


def test_proposal_preview_ui_blocks_bus_and_ui_command_queue():
    bus = AssistantBus()
    box = ProposalBox()
    now = time.monotonic()
    ran = []

    p = BackgroundProposal(
        proposal_id="prop-ui-9",
        kind="routine_hint",
        title="Đề xuất thói quen sáng",
        summary="Tóm tắt lịch hôm nay lúc 08:00.",
        payload={"time": "08:00"},
        created_at=now,
        expires_at=now + 60.0,
    )
    preview = box.submit(p, consent_enabled=True, on_approve=lambda item: ran.append(item.proposal_id))
    blocks = proposal_blocks(preview)
    assert any(b[0] == "buttons" and b[1][1][1] == {"proposal_id": "prop-ui-9", "decision": "approve"} for b in blocks)

    bus.emit_proposal(preview)
    ev = bus._q.get_nowait()
    assert ev.proposal["proposal_id"] == "prop-ui-9"

    queue = build_panel_ui_commands(
        agent=SimpleNamespace(),
        agent_lock=threading.Lock(),
        bus=bus,
        synth=None,
        say_fn=lambda *_a, **_k: None,
        run_from_panel_fn=lambda *_a, **_k: None,
        salm=None,
        activity_insights=None,
        schedule_hud=None,
        logger=SimpleNamespace(error=lambda *_a, **_k: None),
        proposal_box=box,
    )
    try:
        queue.submit(UiCommand("decide_proposal", {"proposal_id": "prop-ui-9", "decision": "approve"}, "proposal"))
    finally:
        queue.drain_and_stop(timeout=2.0)

    assert ran == ["prop-ui-9"]
    close_ev = bus._q.get_nowait()
    assert close_ev.proposal == {}
