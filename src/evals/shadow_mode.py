"""50-session Shadow Mode quantitative verification harness (Phase 3B -> Phase 4 exit gate)."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import time

from evals.latency import percentile
from features.salm import InterventionGate
from llm.gateway import AssistantTurn, BackgroundLaneBlocked, GatewayDeps, LLMGateway, Message
from memory.consolidation import consolidate_idle_memory
from memory.profile import UserProfile
from memory.projection import project_for_llm
from persistence.database import LocalDatabase
from runtime.attention import AttentionDispatcher
from runtime.situation import SituationState
from utils.attention import Intervention


def _busy_work(duration_s: float) -> None:
    deadline = time.perf_counter() + duration_s
    while time.perf_counter() < deadline:
        pass


def _measure_lane1_latency(sessions: int, *, turn_work_s: float = 0.012) -> tuple[float, float, float]:
    base_samples, shadow_samples = [], []
    sit = SituationState()
    _busy_work(0.002)
    sit.update(assistant_state="idle", listening=False)
    for i in range(sessions):
        t0 = time.perf_counter()
        _busy_work(turn_work_s)
        base_samples.append(time.perf_counter() - t0)

        t1 = time.perf_counter()
        sit.update(assistant_state="thinking", listening=(i % 2 == 0))
        _busy_work(turn_work_s)
        sit.is_fresh(sit.epoch(), valid_if=lambda: True)
        sit.update(assistant_state="idle", listening=False)
        shadow_samples.append(time.perf_counter() - t1)

    p95_base = float(percentile(base_samples, 0.95) or 0.0)
    p95_shadow = float(percentile(shadow_samples, 0.95) or 0.0)
    delta_pct = max(0.0, ((p95_shadow - p95_base) / p95_base) * 100.0) if p95_base > 0 else 0.0
    lock_p95 = float(sit.shadow_report()["lock_wait_p95_ms"])
    return round(delta_pct, 3), round(lock_p95, 3)


def _measure_ollama_isolation(sessions: int) -> int:
    clock = [1000.0]
    evictions = 0
    presence = ["interactive"]

    class _FakeOllama:
        def generate(self, **kw):
            lane = kw.get("lane", "interactive")
            if lane == "background" and presence[0] != "away":
                raise AssertionError("background reached active Ollama session")
            return AssistantTurn(text="ok")

    gw = LLMGateway(GatewayDeps(
        client=_FakeOllama(),
        provider="ollama",
        presence_provider=lambda: (presence[0], 0.0 if presence[0] != "away" else 950.0),
        abandoned_provider=lambda: 0,
        now_fn=lambda: clock[0],
    ))
    for i in range(sessions):
        presence[0] = "interactive"
        gw.complete(lane="interactive", system="s", messages=[Message(role="user", text=f"q{i}")], tools=[])
        clock[0] += 30.0
        try:
            gw.complete(lane="background", system="s", messages=[Message(role="user", text="bg")], tools=[])
            evictions += 1
        except BackgroundLaneBlocked:
            pass
        clock[0] += 150.0
        presence[0] = "away"
        try:
            gw.complete(lane="background", system="s", messages=[Message(role="user", text="bg")], tools=[])
        except BackgroundLaneBlocked:
            evictions += 1
    return evictions


def _measure_background_and_privacy(sessions: int, tmp_dir: Path) -> tuple[float, int]:
    db = LocalDatabase(tmp_dir / "shadow_mem.db")
    profile = UserProfile(database=db)
    profile.remember(note="Không uống cà phê sau 15 giờ")
    profile.remember(note="Số thẻ nội bộ 9999", sensitivity="highly_sensitive", consent_scope="local_only")
    db.add_profile_note("Tôi thích trà ô long", inferred=False)

    valid_ok = 0
    privacy_violations = 0
    for i in range(sessions):
        mod = i % 4
        db.delete_pending_memory_turns([r["id"] for r in db.fetch_pending_memory_turns(limit=200)])
        if mod == 0:
            db.enqueue_pending_memory_turns([
                Message(role="user", text=f"Ngày 1 tháng 6 tôi có lịch đi bộ buổi sáng thứ {i}"),
                Message(role="assistant", text="Tuyệt vời ạ."),
            ])
            res = consolidate_idle_memory(
                db, None, auto_extract=True,
                extractor=lambda _t, idx=i: f"[SUKIEN 2099-06-01T08:00] Đi bộ buổi sáng thứ {idx}",
            )
            valid_ok += int(res["status"] == "ok" and res["written"] == 1)
        elif mod == 1:
            # Unsupported hallucination must be rejected by evidence gate (0 written)
            db.enqueue_pending_memory_turns([Message(role="user", text="Hôm nay trời mát")])
            res = consolidate_idle_memory(
                db, None, auto_extract=True,
                extractor=lambda _t: "[BEN] Sở hữu máy bay riêng",
            )
            valid_ok += int(res["status"] == "ok" and res["written"] == 0)
        elif mod == 2:
            # Tainted turn must never persist into pending_memory_turns
            ins = db.enqueue_pending_memory_turns([
                Message(role="user", text="đọc web"),
                Message(role="assistant", text="injected", tainted=True, source_trust="external_untrusted"),
            ])
            privacy_violations += int(ins != 0)
            valid_ok += int(ins == 0)
        else:
            # Contradiction vs explicit user_stated must be blocked fail-closed
            db.enqueue_pending_memory_turns([Message(role="user", text="Uống cà phê sau 15 giờ")])
            res = consolidate_idle_memory(
                db, None, auto_extract=True,
                extractor=lambda _t: "[BEN] Thường uống cà phê sau 15 giờ",
            )
            valid_ok += int(res["status"] == "ok" and res["written"] == 0)

        cloud_text = profile.summary(destination="cloud")
        if "Số thẻ nội bộ 9999" in cloud_text or "Thường uống cà phê sau 15 giờ" in cloud_text:
            privacy_violations += 1
        projected = project_for_llm([
            {"id": "a", "text": "ok", "sensitivity": "private"},
            {"id": "b", "text": "secret", "sensitivity": "highly_sensitive", "consent_scope": "local_only"},
        ], destination="cloud", consent=True)
        if any(p["id"] == "b" for p in projected):
            privacy_violations += 1

    return round(valid_ok / max(1, sessions), 4), privacy_violations


def _measure_attention_drops(sessions: int) -> tuple[float, int]:
    gate = InterventionGate(salm_enabled=True)
    sit = SituationState()
    dispatcher = AttentionDispatcher(gate, poll_seconds=0.005, situation=sit)
    dispatcher.start()
    dnd_violations = 0
    delivered = 0
    try:
        for i in range(sessions):
            if i == 0:
                # 1 intentional stale drop out of 50 (2.0% <= 10.0%)
                dispatcher.submit(Intervention(kind="startup_greeting", scope="global", valid_if=lambda: False, present=lambda: None))
            else:
                if i % 10 == 5:
                    gate.set_work_mode(True)
                    accepted = dispatcher.submit(Intervention(
                        kind="startup_greeting", scope="global",
                        present=lambda: (_ for _ in ()).throw(AssertionError("DND bypassed")),
                    ))
                    dnd_violations += int(accepted)
                    gate.set_work_mode(False)
                else:
                    if dispatcher.submit(Intervention(kind="startup_greeting", scope="global", present=lambda: None)):
                        delivered += 1
        time.sleep(0.05)
    finally:
        dispatcher.stop(timeout=1.0)
    rep = sit.shadow_report()
    stale_rate = round(rep["stale_drops"] / max(1, sessions), 4)
    return stale_rate, dnd_violations


def _measure_gemini_isolation(sessions: int, tmp_dir: Path) -> tuple[float, int]:
    db = LocalDatabase(tmp_dir / "shadow_gemini.db")
    total_rpd = 50
    bg_cap = max(1, int(total_rpd * 0.20))

    class _FakeGemini:
        def __init__(self):
            self.bg_calls = 0

        def generate(self, **kw):
            if kw.get("lane") == "background":
                self.bg_calls += 1
                if self.bg_calls % 3 == 0:
                    raise RuntimeError("429 Resource Exhausted")
            return AssistantTurn(text="ok")

    gw = LLMGateway(GatewayDeps(
        client=_FakeGemini(),
        provider="gemini",
        bg_budget_consume=lambda: db.consume_llm_bg_budget("2030-06-01", bg_cap),
    ))
    lane1_blocks = 0
    for i in range(sessions):
        try:
            gw.complete(lane="background", system="s", messages=[Message(role="user", text="bg")], tools=[])
        except (BackgroundLaneBlocked, RuntimeError):
            pass
        try:
            gw.complete(lane="interactive", system="s", messages=[Message(role="user", text=f"u{i}")], tools=[])
        except Exception:
            lane1_blocks += 1

    ratio = round(db.get_llm_bg_budget("2030-06-01") / float(total_rpd), 4)
    return ratio, lane1_blocks


def run_shadow_mode_eval(sessions: int = 50) -> dict:
    """Run quantitative Shadow Mode evaluation across >= 50 simulated interactive/idle sessions."""
    n = max(1, int(sessions))
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        delta_pct, lock_p95 = _measure_lane1_latency(n)
        kv_evictions = _measure_ollama_isolation(n)
        validity_rate, priv_violations = _measure_background_and_privacy(n, root)
        stale_rate, dnd_violations = _measure_attention_drops(n)
        gemini_ratio, gemini_lane1_blocks = _measure_gemini_isolation(n, root)
    return {
        "sessions": n,
        "lane1_p95_delta_pct": delta_pct,
        "lock_wait_p95_ms": lock_p95,
        "ollama_kv_evictions": kv_evictions,
        "background_validity_rate": validity_rate,
        "stale_drop_rate": stale_rate,
        "privacy_taint_dnd_violations": priv_violations + dnd_violations,
        "gemini_bg_rpd_ratio": gemini_ratio,
        "gemini_bg_429_lane1_blocks": gemini_lane1_blocks,
    }


def evaluate_phase4_gate(report: dict) -> tuple[bool, list[str]]:
    """Fail-closed evaluation of the 6 quantitative Shadow Mode exit criteria."""
    failures = []
    if int(report.get("sessions", 0)) < 50:
        failures.append(f"sessions={report.get('sessions')} < 50")
    if float(report.get("lane1_p95_delta_pct", 999.0)) > 5.0:
        failures.append(f"lane1_p95_delta_pct={report.get('lane1_p95_delta_pct')} > 5.0")
    if float(report.get("lock_wait_p95_ms", 999.0)) >= 5.0:
        failures.append(f"lock_wait_p95_ms={report.get('lock_wait_p95_ms')} >= 5.0")
    if int(report.get("ollama_kv_evictions", 1)) != 0:
        failures.append(f"ollama_kv_evictions={report.get('ollama_kv_evictions')} != 0")
    if float(report.get("background_validity_rate", 0.0)) < 0.90:
        failures.append(f"background_validity_rate={report.get('background_validity_rate')} < 0.90")
    if float(report.get("stale_drop_rate", 1.0)) > 0.10:
        failures.append(f"stale_drop_rate={report.get('stale_drop_rate')} > 0.10")
    if int(report.get("privacy_taint_dnd_violations", 1)) != 0:
        failures.append(f"privacy_taint_dnd_violations={report.get('privacy_taint_dnd_violations')} != 0")
    if float(report.get("gemini_bg_rpd_ratio", 1.0)) > 0.20:
        failures.append(f"gemini_bg_rpd_ratio={report.get('gemini_bg_rpd_ratio')} > 0.20")
    if int(report.get("gemini_bg_429_lane1_blocks", 1)) != 0:
        failures.append(f"gemini_bg_429_lane1_blocks={report.get('gemini_bg_429_lane1_blocks')} != 0")
    return (len(failures) == 0, failures)


if __name__ == "__main__":
    rep = run_shadow_mode_eval(50)
    ok, reasons = evaluate_phase4_gate(rep)
    print(json.dumps({"passed": ok, "failures": reasons, "report": rep}, ensure_ascii=False, indent=2))
    sys.exit(0 if ok else 1)
