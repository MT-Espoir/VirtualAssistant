"""TurnController: interactive/scheduled lane orchestration & Single Active Confirmation Slot."""

from dataclasses import dataclass, field
import threading
import time
from typing import Any, Optional

from agent.agent import CONFIRMATION_TTL_S
from agent.results import ActionResult, Task
from agent.tools import execute_frozen_intent
from runtime.audio import NO_INPUT, flush_mic_after_speaking, read_next_input, reply_and_idle, say, speak_and_watch
from services.routines import RoutineRuntime, resume_routine, run_routine
from utils.config import config
from utils.logger import get_logger
from utils.telemetry import annotate, mark as _default_mark, measure, measured
from voice.fast_commands import match_confirmation, match_routine_command
from voice.recovery import VoiceUtterance, gate_voice_utterance, read_turn_input, voice_unsure
from voice.wake_word import parse_wake_words

logger = get_logger(__name__)
MAX_INPUT_FAILS = 5

@dataclass(frozen=True)
class ConfirmationSlot:
    owner_origin: str; session_id: str; prompt_id: str; asked_at: float; expires_at: float; payload: Any = None

@dataclass
class TurnDeps:
    agent: Any; agent_lock: Any; bus: Any; audio_io: Any
    voice_turn: Any = None; fast_match: Any = None; schedule_hud: Any = None; routines: Any = None
    intervention_gate: Any = None; camera: Any = None; dispatcher: Any = None
    hooks: dict = field(default_factory=dict); session_id: str = "interactive"

@dataclass
class _LoopState:
    gate_wake: bool; wake_words: tuple; bargein: bool; follow_up_s: float
    work_mode: bool = False; answered_at: Optional[float] = None
    pending_text: Any = None; paused_routine: Any = None; fails: int = 0

class TurnController:
    """Coordinate Lane 0/1 turns, confirmation slot, and isolated scheduled_do execution."""

    def __init__(self, deps: TurnDeps):
        self.deps, self._slot_lock, self._confirm_slot, self._thread = deps, threading.Lock(), None, None

    def _hook(self, name, default=None):
        return (self.deps.hooks or {}).get(name, default)

    def _say_idle(self, text, emotion="happy"):
        io = self.deps.audio_io
        return reply_and_idle(io.synth, io.bus, io.voice_io, text, emotion, mark_fn=self._hook("mark_fn"))

    def _record_task(self, task):
        sink = getattr(self.deps.agent, "task_sink", None)
        if sink is not None and task is not None:
            sink.record(task)
        return task

    def open_slot(self, origin: str, prompt_id: str, payload: Any = None, ttl_s: float = CONFIRMATION_TTL_S) -> ConfirmationSlot:
        if origin != "interactive":
            raise PermissionError("Non-interactive origins cannot open confirmation slot")
        now = time.monotonic()
        slot = ConfirmationSlot(origin, self.deps.session_id, prompt_id, now, now + float(ttl_s), payload)
        with self._slot_lock:
            self._confirm_slot = slot
        return slot

    def active_slot(self, origin: str = "interactive") -> Optional[ConfirmationSlot]:
        with self._slot_lock:
            return self._confirm_slot if origin == "interactive" else None

    def resolve_slot(self, origin: str = "interactive"):
        if origin != "interactive":
            return None, False
        with self._slot_lock:
            slot, self._confirm_slot = self._confirm_slot, None
        return (None, False) if slot is None else (slot, time.monotonic() > slot.expires_at)

    def cancel_slot_if_superseded(self, text: str, origin: str = "interactive") -> bool:
        if origin != "interactive" or match_confirmation(text) is not None:
            return False
        with self._slot_lock:
            had, self._confirm_slot = self._confirm_slot is not None, None
            return had

    def start(self, stop_event=None) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return False
        self._thread = threading.Thread(target=self.run_loop, args=(stop_event,), name="turn-worker", daemon=True)
        self._thread.start()
        return True

    def join(self, timeout: float = 1.5) -> None:
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=max(0.0, float(timeout)))

    def voice_command_gate(self, text):
        risky = self._hook("risky_intent")
        primary = risky(text, self.deps.agent, self.deps.fast_match) if (isinstance(text, VoiceUtterance) and risky) else None
        if primary is None:
            return None
        if any(i is not None and i != primary for i in {risky(a, self.deps.agent, self.deps.fast_match) for a in text.alternatives if a}):
            return ("repeat", "Tôi chưa chắc bạn muốn chỉnh thế nào. Bạn nói lại rõ giúp tôi nhé.")
        if voice_unsure(text):
            return ("confirm", f"Tôi chưa chắc đã nghe đúng: “{text}”. Bạn muốn tôi làm vậy không? Nói 'có' hoặc 'không'.")
        return None

    def run_agent(self, text, *, parent_task_id=None, prefix_acks=(), origin="interactive", tainted=None):
        try:
            annotate(channel="agent")
            with self.deps.agent_lock:
                reply = (self.deps.agent.run(text, parent_task_id=parent_task_id) if origin == "interactive"
                         else self.deps.agent.run(text, parent_task_id=parent_task_id, origin=origin, scheduled_tainted=tainted))
            return " ".join(p for p in [*prefix_acks, reply.text] if p).strip(), reply.emotion, reply.task
        except Exception as e:
            annotate(outcome="failed", error_type=type(e).__name__)
            logger.error("Lỗi khi chạy agent: %s", e)
            failed = ActionResult("Xin lỗi, có lỗi khi xử lý yêu cầu.", name="agent.run", status="failed", reason="handler_exception", layer="local")
            return " ".join([*prefix_acks, failed.render]).strip(), "sad", self._record_task(Task("agent", [failed], parent_task_id=parent_task_id))

    @measured("unknown", "response_ready")
    def dispatch(self, text, *, proactive=False, parent_task_id=None, origin="interactive", tainted=None):
        fn = self._hook("dispatch_lane0_or_agent")
        if fn is not None:
            return fn(self.deps.agent, text, self.deps.bus, self.deps.fast_match, self.run_agent, proactive=proactive, parent_task_id=parent_task_id, schedule_hud=self.deps.schedule_hud, origin=origin, scheduled_tainted=tainted, agent_lock=self.deps.agent_lock, run_fast_fn=self._hook("run_fast_fn"), follow_up_fn=self._hook("follow_up_fn"))
        self.deps.bus.emit_debug("agent", f"Xử lý yêu cầu: {text}", {"proactive": proactive})
        if not proactive:
            self.deps.bus.emit(state="thinking", text="")
        return self.run_agent(text, parent_task_id=parent_task_id, origin=origin, tainted=tainted)

    def run_scheduled(self, message, kind, *, task_id=None, tainted_at_schedule=True, frozen_intent=None, frame_fn=None):
        say_fn = self._hook("proactive_say")
        if kind != "do":
            print(f"\n🔔 Nhắc: {message}")
            return bool(say_fn(self.deps.dispatcher, self.deps.audio_io.synth, self.deps.bus, frame_fn(message) if frame_fn else message, "happy", "scheduled_reminder")) if say_fn else False
        print(f"\n⏰ Thực thi theo lịch: {message}")
        root, fn = Task("schedule", task_id=task_id), self._hook("dispatch_override")
        if frozen_intent is not None:
            t_ctx = self.deps.agent.is_context_tainted() if hasattr(self.deps.agent, "is_context_tainted") else False
            with self.deps.agent_lock:
                resp, emo, root = execute_frozen_intent(getattr(self.deps.agent, "registry", None), frozen_intent, tainted=bool(tainted_at_schedule or t_ctx), task_id=task_id)
        else:
            resp, emo, task = (fn(self.deps.agent, message, self.deps.bus, self.deps.fast_match, proactive=True, parent_task_id=root.task_id, schedule_hud=self.deps.schedule_hud, origin="scheduled_do", scheduled_tainted=tainted_at_schedule)
                               if fn is not None else self.dispatch(message, proactive=True, parent_task_id=root.task_id, origin="scheduled_do", tainted=tainted_at_schedule))
            root.actions = list(task.actions) if task is not None else []
        self._record_task(root)
        if say_fn is not None:
            say_fn(self.deps.dispatcher, self.deps.audio_io.synth, self.deps.bus, resp, emo or self._hook("guess_emotion", lambda _t: "neutral")(resp), "scheduled_result")
        return None

    def _routine_rt(self):
        io, disp_fn = self.deps.audio_io, self._hook("dispatch_override")
        return RoutineRuntime(bus=io.bus, synth=io.synth, voice_io=io.voice_io, dispatch=disp_fn or (lambda _a, t, _b, _f=None, **kw: self.dispatch(t, **kw)), run_agent=lambda _a, t, **kw: self.run_agent(t, **kw), say=self._hook("say_override") or say, flush_mic=flush_mic_after_speaking, record_task=lambda _a, tk: self._record_task(tk), guess_emotion=self._hook("guess_emotion", lambda _t: "neutral"), fast_match=self.deps.fast_match, schedule_hud=self.deps.schedule_hud)

    def _read_and_gate(self, state: _LoopState, stop_event, waiter):
        mark_fn = self._hook("mark_fn") or _default_mark
        if state.pending_text is not None:
            text, state.pending_text = state.pending_text, None
            mark_fn("input_ready")
            return text, False
        io, reader = self.deps.audio_io, self._hook("input_reader") or read_next_input
        raw, should_exit, state.fails = read_turn_input(io.voice_io, self.deps.voice_turn, io.bus, reader, stop_event, waiter, state.fails, MAX_INPUT_FAILS, no_input=self._hook("no_input") or NO_INPUT)
        if isinstance(raw, tuple) and len(raw) == 2 and raw[0] == "__retry__":
            logger.error("Lỗi khi lấy đầu vào (%d/%d): %s", state.fails, MAX_INPUT_FAILS, raw[1])
            return None, False
        if should_exit or raw is None:
            return None, should_exit
        mark_fn("input_ready")
        has_pend = self.deps.agent.pending is not None or self.active_slot() is not None
        text, ans = gate_voice_utterance(raw, gate_wake=state.gate_wake, work_mode=state.work_mode, wake_words=state.wake_words, follow_up_s=state.follow_up_s, answered_at=state.answered_at, speech_started_at=(io.voice_io[0].speech_started_at if io.voice_io else None), has_pending=has_pend, awaiting_confirm=has_pend and match_confirmation(raw) is not None, bus=io.bus, say_idle_fn=self._say_idle, care_response_fn=self._hook("salm_care_response"))
        state.answered_at = ans if ans is not None else state.answered_at
        return text, False

    def _consume_slot(self, text, state: _LoopState):
        self.cancel_slot_if_superseded(str(text), "interactive")
        slot, expired = self.resolve_slot("interactive")
        if slot is None:
            return False, text
        dec = match_confirmation(text)
        if dec == "no":
            self._record_task(Task("voice", [ActionResult("", name="voice.confirm", status="declined", reason="user_declined", layer="local")]))
            state.answered_at = self._say_idle("Rõ, tôi đã hủy thao tác này ạ.", "neutral")
            return True, None
        if dec == "yes" and expired:
            state.answered_at = self._say_idle("Lời hỏi lúc nãy đã quá 60 giây nên tôi chưa thực hiện tác vụ nào. Xin vui lòng yêu cầu lại giúp tôi ạ.", "neutral")
            return True, None
        return False, (slot.payload if dec == "yes" else text)

    def _handle_shortcuts(self, text, state: _LoopState):
        if (pre_fn := self._hook("pre_slot_shortcut_fn")) is not None:
            done, text, state.work_mode, ans = pre_fn(text, state.wake_words, gate_wake=state.gate_wake, work_mode=state.work_mode, agent=self.deps.agent, camera=self.deps.camera, bus=self.deps.bus, intervention_gate=self.deps.intervention_gate, say_idle_fn=self._say_idle)
            state.answered_at = ans if ans is not None else state.answered_at
            if done:
                return True, None
        done_slot, text = self._consume_slot(text, state)
        if done_slot:
            return True, None
        if (gate := self.voice_command_gate(text)) is not None:
            if gate[0] == "confirm":
                self.open_slot("interactive", "voice_cmd", payload=str(text))
            annotate(channel="voice", outcome="awaiting_confirmation")
            state.answered_at = self._say_idle(gate[1], "neutral")
            return True, None
        if (feat_fn := self._hook("feature_shortcut_fn")) is not None:
            done, ans = feat_fn(text, agent=self.deps.agent, salm_style_command=self._hook("salm_style_command"), salm_late_night_command=self._hook("salm_late_night_command"), say_idle_fn=self._say_idle)
            if done:
                state.answered_at = ans
                return True, None
        if (rname := match_routine_command(text) if self.deps.routines is not None else None) is None:
            return False, text
        if not self._hook("controls_get", lambda _k, d=True: d)("feature.task", True):
            state.answered_at = self._say_idle("Routine đang tắt trong bảng điều khiển.")
            return True, None
        state.paused_routine = run_routine(self.deps.agent, self.deps.routines, rname, self._routine_rt(), resolve_ui_fn=self._hook("resolve_ui"))
        state.answered_at = time.monotonic()
        self.deps.bus.emit(state="idle")
        return True, None

    def run_loop(self, stop_event=None) -> None:
        io, ag = self.deps.audio_io, self.deps.agent
        gw, ww = bool(io.voice_io) and config.REQUIRE_WAKE_WORD, tuple(parse_wake_words(config.WAKE_WORDS))
        state = _LoopState(gw, ww, bool(io.voice_io) and io.synth is not None and gw and bool(ww) and config.BARGE_IN, config.FOLLOW_UP_SECONDS if gw else 0)
        io.bus.emit(state="idle", emotion="neutral", text="Đang lắng nghe micro..." if io.voice_io else "Gõ yêu cầu ở cửa sổ terminal.")
        waiter, disp_fn, say_fn, mark_fn = stop_event or threading.Event(), self._hook("dispatch_override"), self._hook("say_override") or say, self._hook("mark_fn")
        while stop_event is None or not stop_event.is_set():
            with measure("turn", "turn", scenario="interactive"):
                text, should_exit = self._read_and_gate(state, stop_event, waiter)
                if should_exit:
                    break
                if text is None or (handled_res := self._handle_shortcuts(text, state))[0]:
                    continue
                resp, emo, turn_task = disp_fn(ag, handled_res[1], io.bus, self.deps.fast_match, schedule_hud=self.deps.schedule_hud) if disp_fn else self.dispatch(handled_res[1])
                print(f"Trợ lý: {resp}\n")
                emo_f = emo or self._hook("guess_emotion", lambda _t: "neutral")(resp)
                state.pending_text = speak_and_watch(io, resp, emo_f, mark_fn=mark_fn) if state.bargein else (say_fn(io.synth, io.bus, resp, emo_f) and None)
                if io.voice_io:
                    flush_mic_after_speaking(io.voice_io[0])
                if state.paused_routine is not None:
                    state.paused_routine = resume_routine(ag, state.paused_routine, turn_task, self._routine_rt(), resolve_ui_fn=self._hook("resolve_ui"))
                state.answered_at, _ = time.monotonic(), io.bus.emit(state="idle")
        if io.voice_io:
            io.voice_io[0].close()
        if self.deps.intervention_gate is not None:
            self.deps.intervention_gate.set_work_mode(False)
        io.bus.emit(state="idle", text="Đã dừng nhận lệnh.")
