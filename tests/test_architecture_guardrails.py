"""Architectural guardrails and LOC ratchets (docs/cognitive_backbone_v2_1_spec.md)."""

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT / "src"
TESTS_DIR = ROOT / "tests"

# Snapshot of all src/**/*.py files > 400 physical lines at GĐ 0 start.
LOC_LIMITS = {
    "src/voice/fast_commands.py": 403,
    "src/features/salm/policy.py": 405,
    "src/features/salm/care_language.py": 408,
    "src/features/browser/tools.py": 416,
    "src/features/places/service.py": 418,
    "src/services/browser_bridge.py": 423,
    "src/features/places/tools.py": 436,
    "src/services/browser_protocol.py": 439,
    "src/features/pim/tools.py": 440,
    "src/scheduler/calendar_sources.py": 459,
    "src/scheduler/resolver.py": 467,
    "src/ui/panels.py": 468,
    "src/voice/recorder.py": 475,
    "src/features/salm/late_night.py": 489,
    "src/ui/debug_panel.py": 490,
    "src/scheduler/audit.py": 505,
    "src/agent/tools.py": 535,            # PR-0.3: turn_taint_scope
    "src/memory/profile.py": 520,
    "src/features/salm/windows.py": 521,
    "src/utils/config.py": 521,
    "src/features/iot/core.py": 627,       # PR-0.5: F04 ACK/retry state machine
    "src/scheduler/suggest.py": 534,
    "src/research/acquire.py": 538,
    "src/features/places/deep_research.py": 539,
    "src/scheduler/expander.py": 555,
    "src/scheduler/store.py": 570,         # PR-0.2: v2 reminders DND columns
    "src/components/personality/personality_learner.py": 565,
    "src/scheduler/reminders.py": 627,     # PR-0.2: CAS mark_fired & DND backoff
    "src/scheduler/hud_controller.py": 729,
    "src/ui/hud.py": 742,
    "src/features/salm/runtime.py": 746,
    "src/ui/avatar.py": 754,
    "src/voice/speech_synthesizer.py": 808,
    "src/scheduler/llm_adapter.py": 939,
    "src/persistence/database.py": 1187,   # PR-0.4: F02 schema v5 salm_session_daily
    "src/agent/agent.py": 1159,            # PR-0.3: scheduled_do isolation
    "src/features/camera/service.py": 1354,  # PR-0.7: shared stop(2.0s) deadline
    "src/scheduler/service.py": 1923,
    "src/app.py": 2274,                    # PR-0.2/0.3: DND & scheduled_do wiring
}

# Legacy cross-layer imports present at GĐ 0 start (pair-based, cleared in GĐ 1-2).
IMPORT_ALLOWLIST = {
    ("llm.prompts", "features.contract"),
    ("llm.prompt_texts", "agent.untrusted"),
    ("agent.router", "features.contract"),
    ("agent.agent", "features.pim.tools"),
    ("agent.agent", "features.iot.fast"),
    ("agent.agent", "scheduler.alice_bridge"),
    ("agent.agent", "scheduler.llm_contract"),
    ("ui.avatar", "features.salm.presenter"),
}

_LAYER_BLACKLIST = {
    "ui": ("agent", "llm", "persistence", "actions", "features"),
    "runtime": ("tkinter", "ui", "features", "llm.client", "llm.gemini"),
    "agent": ("tkinter", "ui", "runtime", "features", "scheduler"),
    "llm": ("agent", "runtime", "features", "ui", "persistence"),
    "features": ("tkinter", "ui", "app", "runtime"),
    "persistence": ("agent", "llm", "runtime", "features", "ui"),
}

_ALLOWED_SQLITE_CONNECT = {
    "src/persistence/database.py",
    "src/scheduler/store.py",
    "src/features/iot/storage.py",
    "src/features/camera/call_budget.py",
}

_ALLOWED_ATTENTION_KINDS = {
    "scheduled_reminder",
    "battery_alert",
    "iot_temperature_alert",
    "startup_greeting",
    "scheduled_result",
    "missed_reminders_summary",
    "action_correction",
    "morning_brief",
    "welcome_back",
    "camera_welcome_back",
    "salm_late_night",
    "salm_break_care",
    "salm_gentle_checkin",
}

_ADR_RE = re.compile(r"\bADR-\d+\b")


def _iter_py(base: Path, *, skip_legacy: bool = False):
    for p in sorted(base.rglob("*.py")):
        if "__pycache__" in p.parts:
            continue
        if skip_legacy and "legacy" in p.parts:
            continue
        yield p


def _rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def _module_name(path: Path) -> str:
    parts = list(path.relative_to(SRC_DIR).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _extract_imports(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            yield node.lineno, node.module
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "import_module"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            yield node.lineno, node.args[0].value


def _matches_prefix(mod: str, prefix: str) -> bool:
    return mod == prefix or mod.startswith(prefix + ".")


def test_kiss_module_loc_ratchet():
    seen = set()
    for path in _iter_py(SRC_DIR):
        rel = _rel(path)
        lines = len(path.read_text(encoding="utf-8").splitlines())
        if rel in LOC_LIMITS:
            seen.add(rel)
            limit = LOC_LIMITS[rel]
            assert lines <= limit, f"{rel}: {lines} lines exceeds ratchet limit {limit}"
            assert lines >= limit - 20, (
                f"{rel}: {lines} lines is >=20 below limit {limit}; lower LOC_LIMITS"
            )
        else:
            cap = 250 if (rel.startswith("src/runtime/") or rel == "src/llm/gateway.py") else 400
            assert lines <= cap, f"{rel}: {lines} lines exceeds cap {cap}"
    assert seen == set(LOC_LIMITS), f"Missing LOC_LIMITS files: {set(LOC_LIMITS) - seen}"


def test_kiss_unidirectional_import_boundaries():
    violations = []
    for path in _iter_py(SRC_DIR, skip_legacy=True):
        parts = path.relative_to(SRC_DIR).parts
        layer = parts[0] if len(parts) > 1 else ""
        src_mod = _module_name(path)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for lineno, target in _extract_imports(tree):
            if _matches_prefix(target, "tkinter") and layer != "ui":
                violations.append(f"{_rel(path)}:{lineno} imports tkinter")
                continue
            for forbidden in _LAYER_BLACKLIST.get(layer, ()):
                if _matches_prefix(target, forbidden):
                    allowed = any(
                        src_mod == s and _matches_prefix(target, d)
                        for s, d in IMPORT_ALLOWLIST
                    )
                    if not allowed:
                        violations.append(f"{_rel(path)}:{lineno} {src_mod} -> {target}")
    assert not violations, "Forbidden cross-layer imports:\n" + "\n".join(violations)


def test_dry_single_llm_gateway_and_tool_gate():
    violations = []
    for path in _iter_py(SRC_DIR, skip_legacy=True):
        parts = path.relative_to(SRC_DIR).parts
        layer = parts[0] if len(parts) > 1 else ""
        rel = _rel(path)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for lineno, target in _extract_imports(tree):
            if _matches_prefix(target, "anthropic") and layer != "llm":
                violations.append(f"{rel}:{lineno} imports {target}")
        if rel != "src/agent/tools.py":
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "handler"
                ):
                    violations.append(f"{rel}:{node.lineno} calls .handler() directly")
    assert not violations, "Gateway/tool-gate violations:\n" + "\n".join(violations)


def test_attention_kind_closed_table():
    bad = []
    for path in _iter_py(SRC_DIR, skip_legacy=True):
        rel = _rel(path)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            val = None
            if isinstance(node.func, ast.Name) and node.func.id == "Intervention":
                for kw in node.keywords:
                    if kw.arg == "kind" and isinstance(kw.value, ast.Constant):
                        val = kw.value.value
            elif isinstance(node.func, ast.Name) and node.func.id == "_submit_proactive_speech":
                if len(node.args) >= 6 and isinstance(node.args[5], ast.Constant):
                    val = node.args[5].value
                for kw in node.keywords:
                    if kw.arg == "kind" and isinstance(kw.value, ast.Constant):
                        val = kw.value.value
            if isinstance(val, str) and val not in _ALLOWED_ATTENTION_KINDS:
                bad.append(f"{rel}:{node.lineno} unknown kind={val!r}")
    assert not bad, "Unregistered Attention kind(s):\n" + "\n".join(bad)


def test_dry_single_source_of_truth_and_no_untracked_xfail():
    bad_sqlite = []
    for path in _iter_py(SRC_DIR, skip_legacy=True):
        rel = _rel(path)
        if rel in _ALLOWED_SQLITE_CONNECT:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "connect"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "sqlite3"
            ):
                bad_sqlite.append(f"{rel}:{node.lineno}")
    assert not bad_sqlite, "Unauthorized sqlite3.connect:\n" + "\n".join(bad_sqlite)

    db_text = (SRC_DIR / "persistence" / "database.py").read_text(encoding="utf-8")
    assert not re.search(r"CREATE\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?\s+cognitive_goals\b", db_text, re.I)

    bad_xfail = []
    for path in _iter_py(TESTS_DIR):
        if path.name == "test_architecture_guardrails.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            unparsed = ast.unparse(node.func)
            if unparsed in ("pytest.mark.xfail", "pytest.xfail"):
                reason_ok = any(
                    kw.arg == "reason"
                    and isinstance(kw.value, ast.Constant)
                    and isinstance(kw.value.value, str)
                    and _ADR_RE.search(kw.value.value)
                    for kw in node.keywords
                )
                if not reason_ok:
                    bad_xfail.append(f"{_rel(path)}:{node.lineno}")
    assert not bad_xfail, "Untracked xfail without ADR-xx reason:\n" + "\n".join(bad_xfail)
