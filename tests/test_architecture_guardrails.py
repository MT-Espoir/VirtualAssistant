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
    "src/services/browser_bridge.py": 436,   # R06: is_stopped + timed stop()
    "src/features/places/tools.py": 436,
    "src/services/browser_protocol.py": 439,
    "src/features/pim/tools.py": 450,     # ADR-17: normalize_args + calendar time hook
    "src/scheduler/calendar_sources.py": 452,
    "src/scheduler/resolver.py": 467,
    "src/ui/panels.py": 484,                # ADR-19: proposal_blocks preview card
    "src/voice/recorder.py": 475,
    "src/features/salm/late_night.py": 489,
    "src/ui/debug_panel.py": 490,
    "src/scheduler/audit.py": 505,
    "src/agent/tools.py": 644,            # ADR-17: ExecutionContext, frozen_intent, Tool hooks
    "src/memory/profile.py": 539,          # GĐ3A: F10 contradiction + V02 cloud boundary
    "src/features/salm/windows.py": 521,
    "src/utils/config.py": 521,
    "src/features/iot/core.py": 627,       # PR-0.5: F04 ACK/retry state machine
    "src/scheduler/suggest.py": 534,
    "src/research/acquire.py": 538,
    "src/features/places/deep_research.py": 539,
    "src/scheduler/expander.py": 555,
    "src/scheduler/store.py": 726,         # ADR-20: v5 schema adding GOAL kind
    "src/components/personality/personality_learner.py": 565,
    "src/scheduler/reminders.py": 667,     # ADR-16: single-shot ACTION claim + 0 reminders
    "src/scheduler/hud_controller.py": 716,
    "src/ui/hud.py": 742,
    "src/features/salm/runtime.py": 746,
    "src/ui/avatar.py": 784,               # ADR-21/27: Phase 3 _show_hub wired (baseline 824)
    "src/voice/speech_synthesizer.py": 808,
    "src/scheduler/llm_adapter.py": 962,   # ADR-17: 3-method SchedulerTurnGuard
    "src/persistence/database.py": 1297,   # GĐ3A: schema v6 + CAS + pending_memory_turns
    "src/agent/agent.py": 681,             # ADR-21/23: Phase 1+audit reasoning/voice cap (baseline 693)
    "src/features/camera/service.py": 1354,  # PR-0.7: shared stop(2.0s) deadline
    "src/scheduler/service.py": 2002,      # ADR-17: frozen_intent param on ACTION items
    "src/app.py": 584,                     # ADR-21/25/27: Phase 3 watch_service wiring (baseline 598)
}

# Legacy cross-layer imports cleared at GĐ 2 exit.
IMPORT_ALLOWLIST = set()

_SRC_TOP_MODULES = {
    p.stem for p in SRC_DIR.iterdir()
    if p.name != "__init__.py" and (p.is_dir() or p.suffix == ".py")
}

_LAYER_INTERNAL_WHITELIST = {
    "ui": ("ui", "utils"),
    "runtime": ("runtime", "agent", "llm.gateway", "voice", "utils", "services.routines"),
    "agent": ("agent", "llm.gateway", "llm.prompts", "memory", "voice", "utils", "actions"),
    "llm": ("llm", "utils"),
    "features": (
        "features", "agent.tools", "agent.results", "agent.untrusted",
        "llm.gateway", "services", "actions", "persistence", "scheduler",
        "research", "voice", "utils",
    ),
    "persistence": ("persistence", "utils"),
}

_LAYER_BLACKLIST = {
    "ui": ("agent", "llm", "persistence", "actions", "features"),
    "runtime": ("tkinter", "ui", "features", "llm.client", "llm.gemini"),
    "agent": ("tkinter", "ui", "runtime", "features", "scheduler"),
    "llm": ("agent", "runtime", "features", "ui", "persistence"),
    "features": ("tkinter", "ui", "app", "runtime", "llm.client", "llm.gemini", "llm.openrouter"),
    "persistence": ("agent", "llm", "runtime", "features", "ui"),
}

_ALLOWED_SQLITE_CONNECT = {
    "src/persistence/database.py",
    "src/scheduler/store.py",
    "src/features/iot/storage.py",
    "src/features/camera/call_budget.py",
}

_ALLOWED_RUNTIME_FILES = {
    "__init__.py",
    "turn.py",
    "audio.py",
    "attention.py",
    "situation.py",
    "ui_commands.py",
    "lifecycle.py",
}
_ABSTRACT_SUFFIX_RE = re.compile(r".*(Bus|Runner|Registry|Gate|Hook|Projector)$")
_LEGACY_ABSTRACT_ALLOWLIST = {("src/evals/harness.py", "RecordingRegistry")}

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
    "watch_finding",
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
            blocked = False
            for forbidden in _LAYER_BLACKLIST.get(layer, ()):
                if _matches_prefix(target, forbidden):
                    allowed = any(
                        src_mod == s and _matches_prefix(target, d)
                        for s, d in IMPORT_ALLOWLIST
                    )
                    if not allowed:
                        violations.append(f"{_rel(path)}:{lineno} {src_mod} -> {target}")
                        blocked = True
            if blocked or layer not in _LAYER_INTERNAL_WHITELIST:
                continue
            top = target.split(".")[0]
            if top in _SRC_TOP_MODULES:
                wl = _LAYER_INTERNAL_WHITELIST[layer]
                if not any(_matches_prefix(target, prefix) for prefix in wl):
                    violations.append(f"{_rel(path)}:{lineno} {src_mod} -> {target} (outside whitelist)")
    assert not violations, "Forbidden cross-layer imports:\n" + "\n".join(violations)


def test_phase2_no_legacy_nhiem_attribute():
    hits = []
    for path in _iter_py(SRC_DIR, skip_legacy=True):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id == "_nhiem":
                hits.append(f"{_rel(path)}:{node.lineno}")
            elif isinstance(node, ast.Attribute) and node.attr == "_nhiem":
                hits.append(f"{_rel(path)}:{node.lineno}")
    assert not hits, "Legacy _nhiem countdown attribute still exists:\n" + "\n".join(hits)


def test_dry_single_llm_gateway_and_tool_gate():
    forbidden_clients = {"OllamaLLMClient", "RotatingGeminiClient", "GeminiModelClient", "ClaudeClient", "OpenRouterClient"}
    forbidden_keys = {"OLLAMA_URL", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"}
    violations = []
    for path in _iter_py(SRC_DIR, skip_legacy=True):
        parts = path.relative_to(SRC_DIR).parts
        layer = parts[0] if len(parts) > 1 else ""
        rel = _rel(path)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for lineno, target in _extract_imports(tree):
            if _matches_prefix(target, "anthropic") and layer != "llm":
                violations.append(f"{rel}:{lineno} imports {target}")
        if layer != "llm" and rel not in ("src/utils/config.py", "src/app.py"):
            for node in ast.walk(tree):
                if isinstance(node, ast.Name) and node.id in forbidden_clients:
                    violations.append(f"{rel}:{node.lineno} references {node.id}")
                elif isinstance(node, ast.Attribute) and node.attr in forbidden_keys:
                    violations.append(f"{rel}:{node.lineno} accesses {node.attr}")
                elif isinstance(node, ast.ImportFrom) and any(a.name in forbidden_clients for a in node.names):
                    violations.append(f"{rel}:{node.lineno} imports direct LLM client")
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

    assert not (SRC_DIR / "services" / "scheduler.py").exists()
    assert not (SRC_DIR / "services" / "tasks.py").exists()
    legacy_sched_re = re.compile(r"\b(ReminderScheduler|TaskStore)\b|services\.(scheduler|tasks)\b")
    legacy_hits = [
        f"{_rel(path)}:{idx}"
        for path in _iter_py(SRC_DIR, skip_legacy=True)
        for idx, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if legacy_sched_re.search(line)
    ]
    assert not legacy_hits, "Legacy JSON scheduler/task references remain:\n" + "\n".join(legacy_hits)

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


def _body_lines(fn: ast.AST) -> int:
    body = list(getattr(fn, "body", []) or [])
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    if not body:
        return 0
    end = getattr(fn, "end_lineno", body[-1].end_lineno or body[-1].lineno)
    return max(0, end - body[0].lineno + 1)


def _max_nesting(node: ast.AST, depth: int = 0) -> int:
    best = depth
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(child, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try)):
            best = max(best, _max_nesting(child, depth + 1))
            if isinstance(child, ast.If):
                cur = child
                while len(cur.orelse) == 1 and isinstance(cur.orelse[0], ast.If):
                    cur = cur.orelse[0]
                    best = max(best, _max_nesting(cur, depth + 1))
        else:
            best = max(best, _max_nesting(child, depth))
    return best


def _arg_count(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    args = fn.args
    pos = list(args.posonlyargs) + list(args.args)
    if pos and pos[0].arg in ("self", "cls"):
        pos = pos[1:]
    return len(pos) + len(args.kwonlyargs) + (1 if args.vararg else 0) + (1 if args.kwarg else 0)


def _call_name(node: ast.Call) -> str:
    return ast.unparse(node.func)


def _has_positive_const_kw_or_arg(node: ast.Call, kw_name: str, arg_idx: int) -> bool:
    for kw in node.keywords:
        if kw.arg == kw_name:
            return not (isinstance(kw.value, ast.Constant) and (kw.value.value is None or kw.value.value == 0))
    if len(node.args) > arg_idx:
        arg = node.args[arg_idx]
        return not (isinstance(arg, ast.Constant) and (arg.value is None or arg.value == 0))
    return False


def test_yagni_runtime_budget_and_no_single_use_abstractions():
    rt_dir = SRC_DIR / "runtime"
    if rt_dir.exists():
        found = {p.name for p in rt_dir.glob("*.py")}
        assert found <= _ALLOWED_RUNTIME_FILES, f"Unexpected runtime files: {found - _ALLOWED_RUNTIME_FILES}"

    all_src = [(p, p.read_text(encoding="utf-8")) for p in _iter_py(SRC_DIR, skip_legacy=True)]
    violations = []
    for path, text in all_src:
        rel = _rel(path)
        tree = ast.parse(text, filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            if (rel, node.name) in _LEGACY_ABSTRACT_ALLOWLIST:
                continue
            bases = {ast.unparse(b).split(".")[-1] for b in node.bases}
            is_abs = bool(bases & {"Protocol", "ABC"}) or bool(_ABSTRACT_SUFFIX_RE.match(node.name))
            if not is_abs:
                continue
            pat = re.compile(rf"\b{re.escape(node.name)}\b")
            users = {_rel(p2) for p2, t2 in all_src if _rel(p2) != rel and pat.search(t2)}
            if len(users) < 2:
                violations.append(f"{rel}:{node.lineno} class {node.name} has {len(users)} external file user(s)")
    assert not violations, "Single-use abstractions:\n" + "\n".join(violations)


def test_yagni_thread_queue_and_no_busy_sleep():
    targets = []
    rt_dir = SRC_DIR / "runtime"
    if rt_dir.exists():
        targets.extend(_iter_py(rt_dir))
    events_py = SRC_DIR / "utils" / "events.py"
    if events_py.exists():
        targets.append(events_py)

    runtime_threads = 0
    violations = []
    for path in targets:
        rel = _rel(path)
        in_runtime = rel.startswith("src/runtime/")
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.While):
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Call) and _call_name(sub) in ("time.sleep", "sleep"):
                        violations.append(f"{rel}:{sub.lineno} busy sleep in while")
            if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Call) and _call_name(sub) in ("threading.Thread", "Thread"):
                        violations.append(f"{rel}:{sub.lineno} Thread created in loop")
            if isinstance(node, ast.Call):
                cname = _call_name(node)
                if cname in ("threading.Thread", "Thread") and in_runtime:
                    runtime_threads += 1
                elif cname in ("ThreadPoolExecutor", "concurrent.futures.ThreadPoolExecutor", "threading.Timer"):
                    violations.append(f"{rel}:{node.lineno} forbidden {cname}")
                elif cname in ("queue.SimpleQueue", "SimpleQueue"):
                    violations.append(f"{rel}:{node.lineno} forbidden SimpleQueue")
                elif cname in ("queue.Queue", "Queue") and not _has_positive_const_kw_or_arg(node, "maxsize", 0):
                    violations.append(f"{rel}:{node.lineno} unbounded Queue()")
                elif cname in ("collections.deque", "deque") and not _has_positive_const_kw_or_arg(node, "maxlen", 1):
                    violations.append(f"{rel}:{node.lineno} unbounded deque()")
    assert runtime_threads <= 4, f"src/runtime/ thread count {runtime_threads} exceeds budget 4"
    assert not violations, "Concurrency/queue/sleep violations:\n" + "\n".join(violations)


def test_kiss_function_complexity_budget():
    targets = []
    rt_dir = SRC_DIR / "runtime"
    if rt_dir.exists():
        targets.extend(_iter_py(rt_dir))
    gw = SRC_DIR / "llm" / "gateway.py"
    if gw.exists():
        targets.append(gw)

    violations = []
    for path in targets:
        rel = _rel(path)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                bl = _body_lines(node)
                nst = _max_nesting(node)
                ac = _arg_count(node)
                if bl > 80:
                    violations.append(f"{rel}:{node.lineno} {node.name} body_lines={bl} > 80")
                if nst > 3:
                    violations.append(f"{rel}:{node.lineno} {node.name} max_nesting={nst} > 3")
                if ac > 6:
                    violations.append(f"{rel}:{node.lineno} {node.name} arg_count={ac} > 6")
    assert not violations, "Function complexity budget exceeded:\n" + "\n".join(violations)


def test_kiss_shallow_inheritance_and_indirection():
    rt_dir = SRC_DIR / "runtime"
    if not rt_dir.exists():
        return
    classes = {}
    trees = []
    for path in _iter_py(rt_dir):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        trees.append((_rel(path), tree))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                classes[node.name] = [ast.unparse(b).split(".")[-1] for b in node.bases]

    def _depth(name, seen=()):
        if name in seen:
            return 99
        bases = [b for b in classes.get(name, []) if b != "object"]
        if not bases:
            return 0
        return 1 + max((_depth(b, (*seen, name)) if b in classes else 0) for b in bases)

    violations = []
    for rel, tree in trees:
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            if _depth(node.name) > 2:
                violations.append(f"{rel}:{node.lineno} class {node.name} inheritance depth > 2")
            methods = [m for m in node.body if isinstance(m, ast.FunctionDef) and m.name != "__init__"]
            if methods and all(
                len(m.body) == 1
                and isinstance(m.body[0], ast.Return)
                and isinstance(m.body[0].value, ast.Call)
                and isinstance(m.body[0].value.func, ast.Attribute)
                and m.body[0].value.func.attr == m.name
                for m in methods
            ):
                violations.append(f"{rel}:{node.lineno} class {node.name} is a 1-1 proxy")
    assert not violations, "Inheritance/indirection violations:\n" + "\n".join(violations)
