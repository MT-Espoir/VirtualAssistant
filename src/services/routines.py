"""RoutineStore — quy trình (routine) có tên và bộ điều phối thực thi từng bước/batch."""

from dataclasses import dataclass
from datetime import datetime
import json
import os
import re
from typing import Any, Callable, Optional

from agent.results import ActionResult, Task
from utils.atomic_json import write_json
from utils.config import config
from utils.logger import get_logger
from utils.text_norm import norm as _norm_text, strip_accents
from voice.fast_commands import (
    has_ui_action_or_target,
    match_control_panel_command,
    match_routine_command,
    match_schedule_hud_command,
    split_compound_clauses,
)

logger = get_logger(__name__)
_DEFAULT_PATH = os.path.join(os.path.dirname(__file__), "routines.json")
_ROUTINE_BARRIER_NORM_RE = re.compile(
    r"\b(?:xoa|tat may|khoi dong lai|gui mail|gui email|gui thu|huy|kill|don rac|reboot|shutdown)\b"
)
_ROUTINE_BARRIER_ACCENTED_RE = re.compile(r"\b(?:xóa|xoá|đóng|gửi|hủy|huỷ|tắt máy)\b", re.IGNORECASE)


def _key(name):
    return strip_accents((name or "").strip().lower())


class RoutineStore:
    def __init__(self, path=None):
        self.path = path or _DEFAULT_PATH
        self._routines = {}
        self._load()

    def create(self, name, steps):
        """Tạo/ghi đè routine. Trả routine (kèm 'replaced'), hoặc None nếu tên/steps rỗng."""
        name = (name or "").strip()
        steps = [s.strip() for s in (steps or []) if s and s.strip()]
        if not name or not steps:
            return None
        k = _key(name)
        replaced = k in self._routines
        routine = {"name": name, "steps": steps, "created_at": datetime.now().isoformat()}
        self._commit({**self._routines, k: routine})
        out = dict(routine)
        out["replaced"] = replaced
        return out

    def get(self, name):
        return self._routines.get(_key(name))

    def list(self):
        return sorted(self._routines.values(), key=lambda r: r["name"])

    def delete(self, name):
        k = _key(name)
        if k not in self._routines:
            return False
        routines = dict(self._routines)
        del routines[k]
        self._commit(routines)
        return True

    def _load(self):
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self._routines = {_key(r["name"]): r for r in data}
        except (OSError, ValueError, KeyError) as e:
            logger.warning("Không đọc được file routine: %s", e)

    def _commit(self, routines):
        """Ghi đĩa TRƯỚC rồi mới đổi state RAM."""
        write_json(self.path, list(routines.values()))
        self._routines = routines


@dataclass(frozen=True)
class RoutineRuntime:
    """Injected turn callbacks for running routines without importing app.py."""

    bus: Any
    synth: Any
    voice_io: Any
    dispatch: Callable[..., Any]
    run_agent: Callable[..., Any]
    say: Callable[..., Any]
    flush_mic: Callable[[Any], None]
    record_task: Callable[[Any, Any], Any]
    guess_emotion: Callable[[str], str]
    fast_match: Optional[Callable[[str], Any]] = None
    schedule_hud: Any = None


def is_barrier_routine_step(step):
    """Step touching confirmation/destructive paths stays isolated."""
    raw = step or ""
    if _ROUTINE_BARRIER_ACCENTED_RE.search(raw):
        return True
    return bool(_ROUTINE_BARRIER_NORM_RE.search(_norm_text(raw)))


def is_local_routine_step(step, agent, bus, fast_match, schedule_hud=None, resolve_ui_fn=None):
    """Return True if routine step is handled locally without calling LLM."""
    clauses = split_compound_clauses(step)
    compound = len(clauses) >= 2
    registry = getattr(agent, "registry", None)
    for clause in clauses:
        if match_control_panel_command(clause) is not None:
            return True
        if schedule_hud is not None and match_schedule_hud_command(clause) is not None:
            return True
        if not config.FAST_COMMANDS:
            continue
        fast = fast_match(clause) if fast_match else None
        if fast is not None and registry is not None and registry.has(fast[0]):
            return True
        if fast is None and resolve_ui_fn is not None and (not compound or has_ui_action_or_target(clause)):
            if resolve_ui_fn(clause, bus)[0] is not None:
                return True
    return False


def can_batch_routine(agent):
    if not config.ROUTINE_BATCH_LLM or not callable(getattr(agent, "run", None)):
        return False
    surface = getattr(agent, "surface", None)
    return surface is not None and not hasattr(surface, "classify")


def group_routine_steps(todo, first_step, agent, bus, fast_match, schedule_hud=None, resolve_ui_fn=None):
    if not can_batch_routine(agent):
        return [("single", first_step + i, first_step + i, [step]) for i, step in enumerate(todo)]
    groups, buf, buf_start = [], [], first_step

    def _flush():
        if not buf:
            return
        kind = "single" if len(buf) == 1 else "batch"
        groups.append((kind, buf_start, buf_start + len(buf) - 1, list(buf)))
        buf.clear()

    for i, step in enumerate(todo):
        step_num = first_step + i
        if is_local_routine_step(step, agent, bus, fast_match, schedule_hud, resolve_ui_fn) or is_barrier_routine_step(step):
            _flush()
            groups.append(("single", step_num, step_num, [step]))
        else:
            if not buf:
                buf_start = step_num
            buf.append(step)
    _flush()
    return groups


def format_routine_batch_prompt(name, batch_steps):
    lines = "\n".join(f"{i}. {step}" for i, step in enumerate(batch_steps, 1))
    return (
        f"Thực hiện tất cả các bước sau của routine '{name}'. "
        "Hãy gọi toàn bộ công cụ cần thiết trong CÙNG một lượt nếu chúng độc lập nhau, "
        f"không bỏ sót bước nào, rồi tổng hợp kết quả ngắn gọn thành một câu trả lời tự nhiên:\n{lines}"
    )


def routine_tail(name, root, steps):
    status, reason = root.status, root.reason
    if status in ("verified", "answered") or reason == "legacy_unclassified":
        return f"Đã chạy xong routine {name}.", "happy"
    if status == "dispatched":
        return f"Đã chạy routine {name}; có bước mới gửi lệnh, chưa kiểm tra được kết quả.", "neutral"
    if status == "failed" and not root.legacy:
        return f"Routine {name} không có bước nào thành công.", "sad"
    chua_dat = [
        str(t.routine_step)
        for t in steps
        if t.status not in ("verified", "dispatched", "answered") and t.reason != "legacy_unclassified"
    ]
    return f"Đã chạy routine {name}, nhưng bước {', '.join(chua_dat)} chưa thành công hoặc chưa rõ kết quả.", "sad"


def finish_routine(agent, root, steps, record_task_fn, cancelled_reason=None):
    root.actions = [a for t in steps for a in t.actions]
    if cancelled_reason is not None:
        root.cancel(cancelled_reason)
    record_task_fn(agent, root)


def run_routine(agent, routines, name, rt: RoutineRuntime, resolve_ui_fn=None):
    r = routines.get(name)
    if r is None:
        rt.say(rt.synth, rt.bus, f"Chưa có routine tên {name}.", "sad")
        return None
    todo = [s for s in r["steps"] if not match_routine_command(s)]
    return routine_steps(agent, r["name"], Task("routine"), [], todo, rt, first_step=1, resolve_ui_fn=resolve_ui_fn)


def routine_steps(agent, name, root, steps, todo, rt: RoutineRuntime, first_step=1, resolve_ui_fn=None):
    consumed = 0
    for kind, start, end, chunk_steps in group_routine_steps(
        todo, first_step, agent, rt.bus, rt.fast_match, rt.schedule_hud, resolve_ui_fn
    ):
        consumed += len(chunk_steps)
        try:
            if kind == "single":
                kw = {"parent_task_id": root.task_id}
                if rt.schedule_hud is not None:
                    kw["schedule_hud"] = rt.schedule_hud
                response, emotion, task = rt.dispatch(agent, chunk_steps[0], rt.bus, rt.fast_match, **kw)
            else:
                if rt.bus is not None and hasattr(rt.bus, "emit_debug"):
                    rt.bus.emit_debug("agent", f"Gom bước {start}-{end} của routine '{name}' vào một lượt LLM", {"steps": chunk_steps})
                if rt.bus is not None and hasattr(rt.bus, "emit"):
                    rt.bus.emit(state="thinking", text="")
                response, emotion, task = rt.run_agent(agent, format_routine_batch_prompt(name, chunk_steps), parent_task_id=root.task_id)
        except Exception as e:
            logger.error("Bước routine lỗi (%s): %s", "; ".join(chunk_steps), e)
            task = Task("routine", [ActionResult("", name="routine.step", status="failed", reason="handler_exception", layer="local")])
            response, emotion = None, None
        if task is not None:
            task.parent_task_id = root.task_id
            task.routine_step = start if kind == "single" else f"{start}-{end}"
            steps.append(task)
        if response:
            rt.say(rt.synth, rt.bus, response, emotion or rt.guess_emotion(response))
            if rt.voice_io:
                rt.flush_mic(rt.voice_io[0])
        if agent.pending is not None:
            rest = todo[consumed:]
            if rest:
                rt.say(rt.synth, rt.bus, f"Routine {name} tạm dừng ở đây để chờ bạn trả lời; còn {len(rest)} bước sau.", "neutral")
            return {"name": name, "root": root, "steps": steps, "todo": rest, "waiting": task, "next_step": first_step + consumed, "schedule_hud": rt.schedule_hud}
    finish_routine(agent, root, steps, rt.record_task)
    rt.say(rt.synth, rt.bus, *routine_tail(name, root, steps))
    return None


def resume_routine(agent, paused, turn_task, rt: RoutineRuntime, resolve_ui_fn=None):
    if agent.pending is not None:
        return paused
    waiting = paused["waiting"]
    if turn_task is not waiting:
        logger.info("Routine %s bỏ dở: lời hỏi không được trả lời ở lượt này", paused["name"])
        finish_routine(agent, paused["root"], paused["steps"], rt.record_task, "superseded_by_new_request")
        return None
    if waiting.status == "declined":
        tail = f"Routine {paused['name']} dừng theo ý bạn."
        if paused["todo"]:
            tail += f" {len(paused['todo'])} bước sau chưa chạy."
        skipped = Task("routine", [ActionResult("", name="routine.step", status="not_attempted", reason="user_declined", layer="local") for _ in paused["todo"]], parent_task_id=paused["root"].task_id)
        finish_routine(agent, paused["root"], paused["steps"] + [skipped], rt.record_task)
        rt.say(rt.synth, rt.bus, tail, "neutral")
        return None
    hud = rt.schedule_hud if rt.schedule_hud is not None else paused.get("schedule_hud")
    rt2 = RoutineRuntime(**{**rt.__dict__, "schedule_hud": hud})
    return routine_steps(agent, paused["name"], paused["root"], paused["steps"], paused["todo"], rt2, first_step=paused["next_step"], resolve_ui_fn=resolve_ui_fn)
