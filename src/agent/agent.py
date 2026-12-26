"""
Agent — vòng lặp tool-calling, tách khỏi I/O và khỏi nhà cung cấp LLM.

Bộ nhớ ba tầng (`memory/`): ShortTermMemory (phiên gần đây), UserProfile (dài hạn),
củng cố qua `memory/consolidation.py` và HabitLog (thói quen). Cảm xúc đặt qua `#emotion:`.
"""

from contextlib import nullcontext
import contextvars
import threading
import time
from dataclasses import dataclass

from agent import reasoning as rsn
from agent.persona import (
    PERSONA_TUNE_SYSTEM,
    parse_trait_nudges,
    score_fluster,
    score_user_valence,
)
from agent.results import ActionResult, Task
from agent.surface import AllTools
from agent.tools import (
    ActionRefused,
    ExecutionContext,
    NeedsConfirmation,
    Tool,
    ToolRegistry,
    turn_taint_scope,
)
from agent.turn_helpers import (
    CONFIRMATION_TTL_S,
    EXPIRED_TEXT as _EXPIRED_TEXT,
    SLOW_AFTER_ACTION_TEXT as _SLOW_AFTER_ACTION_TEXT,
    SLOW_AFTER_ERROR_TEXT as _SLOW_AFTER_ERROR_TEXT,
    SLOW_TEXT as _SLOW_TEXT,
    clean_text as _clean_text,
    debug_llm_turn,
    defer_pending,
    expire_pending,
    find_missing_required,
    missing_calls_results,
    normalize_tool_calls,
    refused_result as _refused,
    resolve_pending,
    slow_fallback,
    speakable_shortcut,
    split_emotion as _split_emotion,
)
import llm.prompts as prompts
from llm.gateway import LLMClient, Message, ToolResult, call_llm
from memory.consolidation import consolidate_turns
from memory.short_term import ShortTermMemory
from memory.timefmt import format_now
from utils.config import config
from utils.logger import get_logger
from utils.reasoning_config import reasoning_config
from utils.telemetry import measured
from voice.recovery import VoiceUtterance

logger = get_logger(__name__)

# Prompt mặc định (khi KHÔNG dùng router) — nạp base từ llm/prompt_texts.py.
DEFAULT_SYSTEM = prompts.base()
_MAX_ABANDONED_LLM = 2


@dataclass
class AgentReply:
    text: str
    emotion: str = None      # do LLM gắn; None nếu không có -> UI tự đoán
    task: Task = None        # kết quả có cấu trúc của lượt (spec R1 §3.3); None = không có


class Agent:
    def __init__(self, llm: LLMClient, registry: ToolRegistry,
                 system: str = DEFAULT_SYSTEM, max_iterations: int = None,
                 max_history_turns: int = 10, memory_path: str = None, surface=None,
                 profile=None, auto_extract: bool = False, consolidate_every: int = 6,
                 extractor=None, persona=None, mood=None, habits=None,
                 auto_tune: bool = False, persona_tuner=None,
                 skip_respond_for_speakable: bool = False, on_pending=None,
                 outcomes=None, task_sink=None, pending_turn_sink=None,
                 ambient_context_provider=None, reasoning_cfg=None):
        self.llm = llm
        self.registry = registry
        self.system = system
        self._reasoning_cfg = reasoning_cfg or reasoning_config
        self._explicit_max_iterations = max_iterations is not None
        self.max_iterations = (
            int(max_iterations) if max_iterations is not None
            else self._reasoning_cfg.max_iterations_text
        )
        self.ambient_context_provider = ambient_context_provider
        self.surface = surface if surface is not None else AllTools(system)
        self.profile = profile
        self.persona = persona
        self.mood = mood
        self.habits = habits
        self.pending = None
        self.outcomes = outcomes
        self.task_sink = task_sink
        self.pending_turn_sink = pending_turn_sink
        self._luot = None
        self._task = None
        self._abandoned_llm = []
        self._turn_tainted = False
        self._forced_taint = False
        self._isolated_origin = None
        self.on_pending = on_pending
        self.skip_respond_for_speakable = skip_respond_for_speakable
        self.stm = ShortTermMemory(max_turns=max_history_turns, path=memory_path or None)
        self.auto_extract = auto_extract
        self.auto_tune = auto_tune
        self.consolidate_every = consolidate_every
        self.extractor = extractor
        self.persona_tuner = persona_tuner
        self._evicted = []
        self._flushed = False

    @property
    def history(self):
        """Tương thích ngược: các lượt trong bộ nhớ ngắn hạn (list Message sống)."""
        return self.stm.turns

    def is_context_tainted(self) -> bool:
        """Data-lineage taint: true if current turn, scheduled taint, or active STM is tainted."""
        return bool(
            self._forced_taint
            or self._turn_tainted
            or any(getattr(m, "tainted", False) for m in self.stm.messages())
        )

    def _execution_context(self, user_text=None, voice_late: bool = False) -> ExecutionContext:
        return ExecutionContext(
            origin=self._isolated_origin or "interactive",
            tainted=self.is_context_tainted(),
            same_turn_tainted=self._turn_tainted,
            user_text=user_text,
            voice_late=voice_late,
        )

    def _compose_system(self, base_system, user_text, tools=()):
        """Ghép system prompt: khối ổn định trước, khối biến động sau. Trả chuỗi."""
        parts = [base_system]
        if self.persona is not None:
            preamble = self.persona.render()
            if self.mood is not None:
                preamble += "\nTâm trạng hiện tại của bạn: " + self.mood.label() + "."
            if preamble:
                parts.append(preamble)
        parts.append(format_now())
        if self.profile is not None:
            summary = self.profile.summary(query=user_text)
            if summary:
                parts.append(summary)
            try:
                trace_reader = getattr(self.profile, "last_retrieval_trace", None)
                trace = trace_reader() if callable(trace_reader) else None
                if trace is not None and self._luot is not None:
                    self._luot["memory_retrieval"] = trace
            except Exception as e:
                logger.warning("Không ghi được memory retrieval trace: %s", e)
        if self.habits is not None:
            try:
                thoi_quen = self.habits.summary()
            except Exception as e:
                logger.warning("Không đọc được thói quen: %s", e)
                thoi_quen = ""
            if thoi_quen:
                parts.append(thoi_quen)
        turn_guard = getattr(self.registry, "turn_guard", None)
        if turn_guard is not None:
            try:
                suffix = (turn_guard.prompt_suffix(tools) or "").strip()
                if suffix:
                    parts.append(suffix)
            except Exception as e:
                logger.warning("Không tạo được prompt turn_guard: %s", e)
        return "\n\n".join(p for p in parts if p)

    @measured("agent", "agent_run")
    def run(self, user_text: str, parent_task_id=None, *,
            origin: str = "interactive", scheduled_tainted=None) -> AgentReply:
        """Chạy một lượt qua vòng lặp tool-calling, có nhớ ngữ cảnh trước đó."""
        if origin == "scheduled_do":
            saved = (
                self.pending, self._turn_tainted, self._forced_taint,
                list(self.stm.turns), list(self._evicted), self._luot, self._task,
                self._isolated_origin,
            )
            effective_taint = (
                (True if scheduled_tainted is None else bool(scheduled_tainted))
                or self.is_context_tainted()
            )
            self.pending = None
            self.stm.turns = []
            self._evicted = []
            self._turn_tainted = effective_taint
            self._forced_taint = effective_taint
            self._isolated_origin = "scheduled_do"
            try:
                return self._execute_run(user_text, parent_task_id)
            finally:
                (self.pending, self._turn_tainted, self._forced_taint,
                 self.stm.turns, self._evicted, self._luot, self._task,
                 self._isolated_origin) = saved
        return self._execute_run(user_text, parent_task_id)

    def _execute_run(self, user_text: str, parent_task_id=None) -> AgentReply:
        try:
            return self._run(user_text, parent_task_id)
        except Exception as e:
            self._chot_luot("hong", f"{type(e).__name__}: {e}")
            raise

    def _run(self, user_text: str, parent_task_id=None) -> AgentReply:
        isolated = self._isolated_origin == "scheduled_do"
        superseded_pending = False
        if not isolated and self.pending is not None:
            reply = self._resolve_pending(user_text)
            if reply is not None:
                return reply
            superseded_pending = True

        self._bat_dau_luot(user_text, parent_task_id)
        if not isolated:
            self._turn_tainted = False
            self._forced_taint = False

        system, tools = self.surface.select(user_text, self.registry)
        tools = [spec for spec in tools if not self.registry.has(spec["name"]) or self.registry.is_enabled(spec["name"])]
        system = self._compose_system(system, user_text, tools=tools)
        if superseded_pending:
            system += (
                "\n\n[Trạng thái lượt này: Lời hỏi xác nhận trước đó đã tự động hủy vì người "
                "dùng vừa nêu thông tin hoặc yêu cầu mới. Hãy xử lý trực tiếp câu hiện tại như "
                "một yêu cầu độc lập (gọi công cụ nếu cần).]"
            )

        is_voice = isinstance(user_text, VoiceUtterance)
        r_state = rsn.begin_turn_reasoning(
            is_voice=is_voice, isolated=isolated,
            ambient_provider=self.ambient_context_provider, cfg=self._reasoning_cfg,
        )
        messages = list(self.stm.messages()) + [
            Message(role="user", text=rsn.build_initial_user_text(user_text, r_state.ambient_frozen))
        ]
        turn_guard = getattr(self.registry, "turn_guard", None)
        final_text, spoke_tool_output, last_actions = "", False, []
        turn_started = r_state.turn_started

        max_iters = (
            self.max_iterations if (self._explicit_max_iterations or not is_voice)
            else self._reasoning_cfg.max_iterations_voice
        )
        with (turn_guard.scope() if turn_guard is not None else nullcontext()):
            for iteration in range(max_iters):
                llm_started = time.perf_counter()
                gen_opts, turn_cap_s = rsn.options_for_state(
                    r_state, cfg=self._reasoning_cfg, base_turn_cap_s=config.LLM_TURN_CAP_SECONDS,
                )
                turn = self._generate(system=system, messages=messages, tools=tools,
                                      options=gen_opts, turn_cap_s=turn_cap_s)
                if turn is None:
                    final_text, spoke_tool_output = self._slow_fallback(last_actions)
                    break
                voice_late = is_voice and time.monotonic() - turn_started > config.VOICE_DEADLINE_SECONDS
                elapsed_ms = (time.perf_counter() - llm_started) * 1000
                debug_llm_turn(self.registry, turn, iteration + 1, elapsed_ms)
                rsn.emit_reasoning_trace(self.registry, r_state, turn, iteration + 1, elapsed_ms)
                if self._luot is not None:
                    self._luot["so_vong"] = iteration + 1
                messages.append(Message(role="assistant", text=turn.text, tool_calls=turn.tool_calls,
                                        provider_state=getattr(turn, "provider_state", None)))

                if not turn.wants_tools:
                    final_text = turn.text
                    turn_actions = list(self._task.actions) if self._task is not None else last_actions
                    for tname in (self.registry.names() if hasattr(self.registry, "names") else ()):
                        tool_obj = self.registry.get(tname)
                        fn = getattr(tool_obj, "verify_turn_reply", None) if isinstance(tool_obj, Tool) else None
                        if fn is not None:
                            final_text = fn(user_text, final_text, turn_actions)
                    break

                normalize_tool_calls(self.registry, turn.tool_calls, user_text=user_text)

                tu_choi = self._find_refused(turn.tool_calls, user_text=user_text)
                if tu_choi is not None:
                    debug_tool = getattr(self.registry, "debug_event", None)
                    if debug_tool is not None:
                        debug_tool(f"Model yêu cầu {tu_choi['name']} nhưng bị từ chối",
                                   {"name": tu_choi["name"], "reason": tu_choi["ly_do"]}, level="WARNING")
                    self._ghi_nhan_tool(tu_choi["name"], f"{tu_choi['name']}: bị từ chối")
                    self._them_ket_qua(_refused(tu_choi["name"], tu_choi["ly_do"]))
                    final_text = f"Xin lỗi, {tu_choi['ly_do']}."
                    break

                missing_calls = self._find_missing_required(turn.tool_calls)
                if missing_calls:
                    messages.append(Message(role="user", tool_results=missing_calls_results(turn.tool_calls, missing_calls)))
                    continue

                repeat_results = rsn.check_repeat_calls(r_state, turn.tool_calls)
                if repeat_results is not None:
                    rsn.maybe_escalate(r_state, (), repeat_blocked=True,
                                       voice_deadline_s=config.VOICE_DEADLINE_SECONDS, cfg=self._reasoning_cfg)
                    messages.append(Message(role="user", tool_results=repeat_results))
                    continue

                try:
                    deferred = self._find_destructive(turn.tool_calls, user_text, voice_late)
                except ActionRefused as exc:
                    self._ghi_nhan_tool(exc.name)
                    self._ghi_nhan_loi(f"{exc.name}: {exc.ly_do}")
                    self._them_ket_qua(_refused(exc.name, exc.ly_do))
                    final_text = f"Tôi chưa thực hiện: {exc.ly_do}"
                    break
                if deferred is not None:
                    if isolated:
                        self._ghi_nhan_tool(deferred["name"], f"{deferred['name']}: từ chối theo lịch")
                        self._them_ket_qua(_refused(deferred["name"], "Lệnh hẹn không được tự chạy tác vụ cần duyệt"))
                        final_text = f"Tôi chưa thực hiện vì lệnh hẹn không được phép tự {deferred['phrase']}."
                        break
                    final_text = self._defer_pending(deferred)
                    break

                actions_before = len(self._task.actions) if self._task is not None else 0
                results = [self._run_tool(c, user_text=user_text) for c in turn.tool_calls]
                last_actions = self._task.actions[actions_before:] if self._task is not None else []

                them = getattr(self.surface, "expand", None)
                if them is not None:
                    for call in turn.tool_calls:
                        moi = them(call.name, call.arguments or {}, self.registry)
                        if moi:
                            tools = tools + [s for s in moi if not self.registry.has(s["name"]) or self.registry.is_enabled(s["name"])]

                shortcut = self._speakable_shortcut(iteration, turn.tool_calls, last_actions)
                if shortcut is not None:
                    final_text, spoke_tool_output = shortcut, True
                    break
                results = rsn.after_tool_batch(
                    r_state, turn.tool_calls, last_actions, results, registry=self.registry,
                    voice_deadline_s=config.VOICE_DEADLINE_SECONDS, cfg=self._reasoning_cfg,
                )
                messages.append(Message(role="user", tool_results=results))
            else:
                logger.warning("Agent đạt giới hạn %d vòng công cụ", self.max_iterations)
                final_text = "Xin lỗi, yêu cầu quá phức tạp nên tôi chưa hoàn tất được."
                self._danh_dau_ket("het_vong")

            text, emotion = _split_emotion(final_text)
            text, gap_desc = rsn.split_gap_marker(text)
            if gap_desc and not isolated:
                rsn.record_capability_gap_if_verified(
                    gap_desc, user_text=user_text, surface=self.surface,
                    active_names={s["name"] for s in tools}, registry=self.registry,
                    state=r_state, cfg=self._reasoning_cfg,
                )
            text = _clean_text(text)
            if self.profile is not None:
                try:
                    text = self.profile.resolve(text)
                except Exception as e:
                    logger.warning("Không thay được tham chiếu tên: %s", e)

            if turn_guard is not None and self.pending is None and not spoke_tool_output:
                try:
                    text = turn_guard.verify(text)
                except Exception as e:
                    logger.warning("turn_guard.verify lỗi: %s", e)

        task = self._task
        if self.pending is None:
            self._chot_luot(dap=text)

        if not isolated:
            emotion = self._update_affect_and_remember(user_text, text, emotion, spoke_tool_output)
        return AgentReply(text=text, emotion=emotion, task=task)

    def _defer_pending(self, deferred) -> str:
        return defer_pending(self, deferred)

    def _update_affect_and_remember(self, user_text, text, emotion, spoke_tool_output):
        if self.mood is not None:
            outcome = 1.0 if (spoke_tool_output or emotion == "happy") else (-1.0 if emotion in ("sad", "cry") else 0.0)
            fam = self.persona.familiarity() if self.persona is not None else 0.3
            self.mood.update(
                user_valence=score_user_valence(user_text),
                outcome=outcome,
                familiarity=fam,
                fluster=score_fluster(user_text),
            )
            emotion = self.mood.to_pose()
        if self.persona is not None:
            self.persona.record_interaction()
        self._remember(user_text, text)
        return emotion

    def _speakable_shortcut(self, iteration, tool_calls, results):
        return speakable_shortcut(self.registry, self.skip_respond_for_speakable, iteration, tool_calls, results)

    def _slow_fallback(self, last_actions):
        return slow_fallback(self.registry, self._task, last_actions)

    # ------------------------- bộ nhớ hai tầng ------------------------- #
    def _remember(self, user_text, assistant_text, *, tainted=None):
        """Ghi lượt vào STM kèm nhãn data-lineage taint; đẩy lượt sạch vào hàng đợi nền."""
        is_tainted = self.is_context_tainted() if tainted is None else bool(tainted)
        evicted = self.stm.add(user_text, assistant_text, tainted=is_tainted)
        wants = (self.auto_extract and self.profile is not None) or (self.auto_tune and self.persona is not None)
        if not (wants and evicted):
            return
        if self.pending_turn_sink is not None:
            if not is_tainted and not any(getattr(m, "tainted", False) for m in evicted):
                try:
                    self.pending_turn_sink(evicted)
                except Exception as e:
                    logger.warning("Không đẩy được lượt sang hàng đợi nền: %s", e)
            return
        self._evicted.extend(evicted)
        self._evicted = self._evicted[-100:]
        if (self.extractor is not None or self.persona_tuner is not None) and len(self._evicted) >= self.consolidate_every * 2:
            self._consolidate()

    def clear_memory(self):
        self.stm.clear()
        self._evicted = []
        self._turn_tainted = False
        self._forced_taint = False

    def flush_memory(self):
        """Củng cố nốt những gì chưa kịp củng cố. Gọi MỘT lần lúc đóng phiên."""
        if self._flushed:
            return
        self._flushed = True
        if self.stm.path is None:
            self._evicted.extend(self.stm.messages())
        self._consolidate()

    def dump_pending_turns(self, sink=None) -> list:
        """Thu gom lượt chưa củng cố khi đóng app (0 LLM call; bỏ qua nếu tắt hoặc nhiễm)."""
        if self._flushed:
            return []
        self._flushed = True
        if not (self.auto_extract or self.auto_tune) or self.is_context_tainted():
            self._evicted = []
            return []
        turns, self._evicted = list(self._evicted), []
        if self.stm.path is None:
            turns.extend(self.stm.messages())
        if any(getattr(m, "tainted", False) for m in turns):
            return []
        if turns and sink is not None:
            sink(turns)
        return turns

    def _consolidate(self):
        """Từ các lượt sắp quên: trích sự thật (LTM) và/hoặc tinh chỉnh nhân cách."""
        turns, self._evicted = self._evicted, []
        consolidate_turns(
            turns,
            llm=self.llm,
            profile=self.profile,
            persona=self.persona,
            mood=self.mood,
            auto_extract=self.auto_extract,
            auto_tune=self.auto_tune,
            extractor=self.extractor,
            persona_tuner=self.persona_tuner,
            parse_nudges_fn=parse_trait_nudges,
            persona_tune_system=PERSONA_TUNE_SYSTEM,
            tainted=self.is_context_tainted(),
        )

    # ------------------------- nhật ký kết quả ------------------------- #
    def _bat_dau_luot(self, user_text, parent_task_id=None):
        self._luot = {"cau": user_text, "dap": "", "tool": [], "nhom": [], "so_vong": 0,
                      "nguon_ngoai": False, "loi": "", "ket": None}
        self._task = Task("agent", parent_task_id=parent_task_id)

    def _them_ket_qua(self, result):
        if self._task is not None:
            self._task.add(result)

    def _danh_dau_ket(self, ket_qua):
        if self._luot is not None:
            self._luot["ket"] = ket_qua

    def _chot_luot(self, ket_qua=None, chi_tiet="", dap=""):
        so, task = self._luot, self._task
        self._luot = None
        self._task = None
        if so is None:
            return
        if self.task_sink is not None:
            self.task_sink.record(task, tools=so["tool"], groups=so["nhom"],
                                  nguon_ngoai=so["nguon_ngoai"],
                                  memory_retrieval=so.get("memory_retrieval"))
        if ket_qua is None:
            ket_qua = so["ket"] or ("loi_tool" if so["loi"] else "xong")
        if self.outcomes is None:
            return
        ban_ghi = dict(so, ket_qua=ket_qua, chi_tiet=chi_tiet or so["loi"],
                       dap=dap or so["dap"], case=getattr(self.surface, "last_case", None))
        for bo in ("loi", "ket"):
            ban_ghi.pop(bo, None)
        self.outcomes.record(ban_ghi)

    def _ghi_nhan_tool(self, name, loi=""):
        if self._luot is None:
            return
        self._luot["tool"].append(name)
        group = getattr(self.registry.get(name), "group", None) if self.registry.has(name) else None
        self._luot["nhom"].append(group)
        self._ghi_nhan_loi(loi)

    def _ghi_nhan_loi(self, loi):
        if self._luot is None or not loi or self._luot["loi"]:
            return
        self._luot["loi"] = loi

    # ------------------------- xác nhận hành động khó hoàn tác ------------------------- #
    def _find_refused(self, tool_calls, user_text=None):
        ctx = self._execution_context(user_text=user_text)
        for call in tool_calls:
            ly_do = self.registry.tu_choi(call.name, call.arguments or {}, ctx=ctx)
            if ly_do is not None:
                return {"name": call.name, "ly_do": ly_do}
        return None

    def _find_missing_required(self, tool_calls):
        return find_missing_required(self.registry, tool_calls)

    def _find_destructive(self, tool_calls, user_text=None, voice_late=False):
        ctx = self._execution_context(user_text=user_text, voice_late=voice_late)
        for call in tool_calls:
            can_duyet = self.registry.gate(call.name, call.arguments or {}, ctx=ctx)
            if can_duyet is not None:
                can_duyet["tainted"] = bool(ctx.tainted)
                return can_duyet
        return None

    def _show_pending(self, payload):
        if self.on_pending is None:
            return False
        try:
            self.on_pending(payload or None)
        except Exception as e:
            logger.warning("Không hiện được bản xem trước: %s", e)
            return False
        return bool(payload)

    def confirm_pending(self, decision):
        if self.pending is None:
            return None
        if self._expire_pending():
            return _EXPIRED_TEXT
        act = self.pending
        self.pending = None
        self._show_pending(None)
        if decision != "yes":
            return self._decline(act["name"], "Được, tôi bỏ qua nhé.")
        return self._run_tool_direct(act["name"], act["arguments"],
                                     tainted=act.get("tainted", self.is_context_tainted()))

    def _decline(self, name, text):
        self._them_ket_qua(ActionResult(text, name=name, status="declined",
                                        reason="user_declined", layer="local"))
        self._chot_luot("tu_choi", "nguoi_dung_noi_khong", dap=text)
        return text

    def _expire_pending(self):
        return expire_pending(self)

    def abandoned_count(self) -> int:
        self._abandoned_llm = [t for t in self._abandoned_llm if t.is_alive()]
        return len(self._abandoned_llm)

    def _generate(self, *, turn_cap_s=None, **request):
        self._abandoned_llm = [t for t in self._abandoned_llm if t.is_alive()]
        if len(self._abandoned_llm) >= _MAX_ABANDONED_LLM:
            logger.warning("Model còn %d lượt chậm chưa xong; không mở request mới", len(self._abandoned_llm))
            return None
        cap_s = float(turn_cap_s) if turn_cap_s is not None else float(config.LLM_TURN_CAP_SECONDS)
        box = {}
        context = contextvars.copy_context()

        def call():
            try:
                box["turn"] = context.run(call_llm, self.llm, lane="interactive", **request)
            except BaseException as exc:
                box["error"] = exc

        worker = threading.Thread(target=call, daemon=True, name="llm-turn")
        worker.start()
        worker.join(cap_s)
        if worker.is_alive():
            self._abandoned_llm.append(worker)
            logger.warning("Model quá %.0f s; bỏ chờ lượt này", cap_s)
            return None
        if "error" in box:
            raise box["error"]
        return box["turn"]

    def _resolve_pending(self, user_text):
        return resolve_pending(self, user_text, AgentReply)

    def _run_tool_direct(self, name, arguments, *, tainted=None):
        effective_taint = self.is_context_tainted() if tainted is None else bool(tainted)
        ctx = ExecutionContext(
            origin=self._isolated_origin or "interactive",
            tainted=effective_taint,
            same_turn_tainted=self._turn_tainted,
        )
        with turn_taint_scope(effective_taint):
            result = self.registry.run_result(name, arguments, confirmed=True, ctx=ctx)
        logger.info("🔧 (đã xác nhận) tool %s(%s) → %s/%s", name, arguments, result.status, result.reason)
        self._them_ket_qua(result)
        output = result.render
        tool = self.registry.get(name) if self.registry.has(name) else None
        if isinstance(tool, Tool) and result.status != "refused" and tool.format_direct_reply is not None:
            output = tool.format_direct_reply(output, arguments)
        if result.is_error:
            self._ghi_nhan_loi(f"{name}: {result.reason}")
        else:
            self._note_habit(name, arguments)
        self._chot_luot(dap=output)
        return output

    # ------------------------- thói quen ------------------------- #
    def _note_habit(self, name, arguments):
        if self.habits is None or not self.registry.has(name) or self._isolated_origin == "scheduled_do":
            return
        if self.is_context_tainted():
            logger.info("🛡 bỏ đếm thói quen cho %s: ngữ cảnh có nội dung ngoài", name)
            return
        khai_bao = getattr(self.registry.get(name), "habit", None)
        if not khai_bao:
            return
        ten_tham_so, mau_nhan = khai_bao
        gia_tri = (arguments or {}).get(ten_tham_so)
        try:
            self.habits.record(gia_tri, mau_nhan)
        except Exception as e:
            logger.warning("Không ghi được thói quen cho %s: %s", name, e)

    # ------------------------- tool ------------------------- #
    def _run_tool(self, call, user_text=None) -> ToolResult:
        if not self.registry.has(call.name):
            logger.error("LLM gọi tool không tồn tại: %s", call.name)
            self._ghi_nhan_tool(call.name, f"{call.name}: không có công cụ tên này")
            return ToolResult(tool_call_id=call.id, name=call.name,
                              content=f"Không có công cụ tên '{call.name}'.", is_error=True)
        ctx = self._execution_context(user_text=user_text)
        try:
            with turn_taint_scope(ctx.tainted):
                result = self.registry.run_result(call.name, call.arguments, ctx=ctx)
        except NeedsConfirmation as e:
            logger.error("Bỏ sót cổng duyệt cho %s — registry đã chặn.", call.name)
            self._ghi_nhan_tool(call.name, f"{call.name}: bỏ sót cổng duyệt")
            return ToolResult(tool_call_id=call.id, name=call.name,
                              content=f"Cần người dùng đồng ý trước khi {e.phrase}.", is_error=True)
        logger.info("🔧 tool %s(%s) → %s/%s", call.name, call.arguments, result.status, result.reason)
        self._them_ket_qua(result)
        if result.status == "refused":
            logger.error("Bỏ sót cổng từ chối cho %s — registry đã chặn.", call.name)
        ngoai = bool(getattr(self.registry.get(call.name), "untrusted_output", False))
        rendered, should_taint = rsn.wrap_tool_output(result, untrusted_output=ngoai, cfg=self._reasoning_cfg)
        if should_taint:
            self._turn_tainted = True
            if self._luot is not None:
                self._luot["nguon_ngoai"] = True
        if result.is_error:
            self._ghi_nhan_tool(call.name, f"{call.name}: {result.reason}")
            return ToolResult(tool_call_id=call.id, name=call.name, content=rendered, is_error=True)
        self._note_habit(call.name, call.arguments)
        self._ghi_nhan_tool(call.name)
        return ToolResult(tool_call_id=call.id, name=call.name, content=rendered)
