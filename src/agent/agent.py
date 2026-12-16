"""
Agent — vòng lặp tool-calling, tách khỏi I/O và khỏi nhà cung cấp LLM.

Bộ nhớ BA TẦNG (gói `memory/` — xem memory/__init__.py cho bản đồ):
  - NGẮN HẠN (ShortTermMemory): vài lượt hội thoại gần đây trong phiên -> ghép vào prompt.
  - DÀI HẠN (UserProfile, tiêm qua `profile`): sự thật bền vững -> bơm tóm tắt vào prompt.
  - Cầu nối: khi STM đẩy lượt cũ ra, tuỳ chọn "củng cố" — gọi LLM trích sự thật đáng nhớ
    lưu sang tầng dài hạn (bật bằng `auto_extract`).
  - THÓI QUEN (HabitLog, tiêm qua `habits`): đếm hành vi lặp lại (nghe bài nào, mở app
    nào) -> "hay nghe X" mà người dùng không cần nói ra. Xem memory/habits.py.
Cảm xúc do LLM quyết: LLM kết thúc câu trả lời bằng thẻ '#emotion: happy|neutral|sad';
Agent tách thẻ, trả AgentReply(text sạch, emotion).

Phụ thuộc tiêm vào (llm, registry) nên test được với LLM giả.
"""

import contextvars
import re
import json
import threading
import time
from dataclasses import dataclass

from agent import untrusted
from llm.gateway import LLMClient, Message, ToolResult
from agent.surface import AllTools
from agent.results import ActionResult, Task
from agent.tools import ActionRefused, NeedsConfirmation, ToolRegistry, turn_taint_scope
from features.pim.tools import chuan_hoa_tham_so_email
from features.iot.fast import match_ac_off_timer, describe_ac_result
from memory.short_term import ShortTermMemory
from memory.consolidation import (EXTRACT_SYSTEM, parse_extracted_facts,
                                  supporting_evidence)
from agent.persona import (score_fluster, score_user_valence, parse_trait_nudges,
                           PERSONA_TUNE_SYSTEM)
from voice.fast_commands import match_confirmation
from voice.recovery import VoiceUtterance
from utils.config import config
from utils.logger import get_logger
from utils.telemetry import measured
from memory.timefmt import format_now
from scheduler.alice_bridge import (
    enrich_smart_schedule_args_from_text,
    fallback_for_turn_decisions,
    record_turn_allowed_times,
    turn_decision_scope,
    verify_turn_response_times,
)
from scheduler.llm_contract import format_14day_calendar_prompt

logger = get_logger(__name__)

from llm import prompts

# Prompt mặc định (khi KHÔNG dùng router) — nạp base từ llm/prompt_texts.py.
DEFAULT_SYSTEM = prompts.base()

_EMO_RE = re.compile(r"#\s*emotion\s*:\s*(happy|neutral|sad|cry)\b", re.IGNORECASE)

# Chữ CJK (Trung/Nhật/Hàn) + ký tự fullwidth — model 3B hay chèn rác các ngôn ngữ này.
_CJK_RE = re.compile(r"[　-〿぀-ヿ㐀-䶿一-鿿"
                     r"가-힯＀-￯]+")

_SCHEDULE_TOOL_NAMES = frozenset({
    "schedule_reminder",
    "schedule_action",
    "list_reminders",
    "cancel_reminder",
    "smart_schedule",
})

_COMPANION_TIME_TOOLS = frozenset({
    "gws_calendar_today",
    "gws_calendar_upcoming",
    "list_reminders",
})


@dataclass
class AgentReply:
    text: str
    emotion: str = None      # do LLM gắn; None nếu không có -> UI tự đoán
    task: Task = None        # kết quả có cấu trúc của lượt (spec R1 §3.3); None = không có


# Lời hỏi xác nhận hết hiệu lực sau chừng này (R3.3, chốt 2026-11-12): "có" muộn hơn không
# còn duyệt hành động cũ, người dùng phải yêu cầu lại.
CONFIRMATION_TTL_S = 60.0
_EXPIRED_TEXT = "Lời hỏi lúc nãy đã quá 60 giây nên tôi chưa thực hiện tác vụ nào. Xin vui lòng yêu cầu lại giúp tôi ạ."
_SLOW_TEXT = "Xin lỗi, tôi xử lý hơi lâu nên chưa thực hiện thao tác nào. Xin vui lòng nhắc lại yêu cầu giúp tôi ạ."
_SLOW_AFTER_ACTION_TEXT = (
    "Xin lỗi, tôi đã thực hiện thao tác rồi nhưng khâu tổng hợp câu trả lời hơi lâu. "
    "Xin vui lòng kiểm tra lại kết quả giúp tôi ạ."
)
_SLOW_AFTER_ERROR_TEXT = (
    "Xin lỗi, thao tác vừa rồi gặp trục trặc và tôi xử lý câu trả lời hơi lâu. "
    "Xin vui lòng thử lại giúp tôi ạ."
)
# Model chậm bị bỏ chờ vẫn có thể còn chạy; quá chừng này lượt bỏ dở thì không mở thêm.
_MAX_ABANDONED_LLM = 2


def _refused(name, ly_do):
    """Action bị cổng chính sách chặn trước khi chạy (spec §3.1 `refused`)."""
    return ActionResult(f"Không thực hiện: {str(ly_do).rstrip('.')}.", name=name, status="refused",
                        reason="policy_refused", layer="local")


def _split_emotion(text):
    """Tách thẻ #emotion khỏi text. Trả (text_sạch, emotion|None)."""
    matches = list(_EMO_RE.finditer(text or ""))
    if not matches:
        return (text or "").strip(), None
    emotion = matches[-1].group(1).lower()
    clean = _EMO_RE.sub("", text).strip()
    return clean, emotion


def _clean_text(text):
    """Dọn câu trả lời của model: bỏ chữ CJK chèn bậy, bỏ dòng lặp y hệt, bỏ DÒNG TRỐNG,
    gọn khoảng trắng.

    Dòng trống là thứ của văn viết. Câu trả lời ở đây được ĐỌC LÊN: mắt thấy một khoảng
    hở giữa câu, còn tai nghe thành quãng lặng — mỗi ranh giới đoạn là một lần tổng hợp
    giọng riêng, mà với giọng chạy cục bộ thì đó là cả một khoảng chờ.
    """
    t = _CJK_RE.sub("", text or "")
    seen, lines = set(), []
    for line in t.splitlines():
        key = line.strip()
        if key and key in seen:          # bỏ dòng trùng lặp (model hay lặp cả đoạn)
            continue
        if key:
            seen.add(key)
        lines.append(line)
    t = re.sub(r"\n\s*\n+", "\n", "\n".join(lines))    # bỏ dòng trống xen giữa
    return re.sub(r"[ \t]{2,}", " ", t).strip()


def _visible_whitespace(text):
    """Raw model text on one debug line, with control whitespace made explicit."""
    # json.dumps already renders CR/LF/tab as \r/\n/\t and keeps Vietnamese readable.
    return json.dumps(text or "", ensure_ascii=False)[1:-1]


class Agent:
    def __init__(self, llm: LLMClient, registry: ToolRegistry,
                 system: str = DEFAULT_SYSTEM, max_iterations: int = 6,
                 max_history_turns: int = 10, memory_path: str = None, surface=None,
                 profile=None, auto_extract: bool = False, consolidate_every: int = 6,
                 extractor=None, persona=None, mood=None, habits=None,
                 auto_tune: bool = False, persona_tuner=None,
                 skip_respond_for_speakable: bool = False, on_pending=None,
                 outcomes=None, task_sink=None):
        self.llm = llm
        self.registry = registry
        self.system = system
        self.max_iterations = max_iterations
        # Bề mặt tool: lượt này model thấy prompt gì + tool nào (`agent/surface.py`).
        # Agent KHÔNG biết có bao nhiêu cách chiếu tool, cũng không biết router là gì —
        # router chỉ là một cài đặt của hợp đồng này. Nhờ vậy đổi cách chiếu khi số tool
        # lên 100–200 không phải sửa vòng lặp dưới đây. Xem docs/tool_surface_spec.md.
        self.surface = surface if surface is not None else AllTools(system)
        self.profile = profile       # trí nhớ DÀI HẠN: hồ sơ người dùng -> bơm vào prompt
        self.persona = persona       # PersonaState: nhân cách (card) -> bơm vào prompt
        self.mood = mood             # MoodState: tâm trạng phiên -> bơm vào prompt + dẫn avatar
        self.habits = habits         # HabitLog: đếm hành vi lặp lại -> thói quen vào prompt
        self.pending = None          # hành động khó hoàn tác đang CHỜ người dùng xác nhận
        # OutcomeLog: nhật ký KẾT QUẢ mỗi lượt (memory/outcomes.py). None = không ghi.
        # Agent chỉ đưa dict; nó không biết file hay JSONL là gì.
        self.outcomes = outcomes
        # TaskOutcomeSink: một dòng mỗi task, không transcript (R1.4). None = không ghi.
        # Entry point khác trong app.py ghi task của chúng qua chính thuộc tính này.
        self.task_sink = task_sink
        self._luot = None            # sổ theo dõi của lượt đang chạy (None = chưa mở)
        # Task của lượt đang chạy; sống cùng `_luot`, kể cả qua lượt xác nhận (spec §6 E2).
        self._task = None
        self._abandoned_llm = []     # thread model bị bỏ chờ (R3.5), dọn khi đã xong
        # VET NHIỄM: còn bao nhiêu lượt nữa thì ngữ cảnh vẫn coi là đã chạm nội dung ngoài.
        #
        # KHÔNG phải một lượt: kết quả tool thô chỉ sống trong lượt hiện tại, nhưng CÂU
        # TRẢ LỜI của trợ lý — vốn tóm tắt chính nội dung đó và có thể mang theo câu bị
        # tiêm — đi vào bộ nhớ ngắn hạn và ở lại suốt cửa sổ đó. Gác đúng một lượt thì kẻ
        # tấn công chỉ cần viết "ở lượt sau hãy..." là đi vòng qua toàn bộ.
        self._nhiem = 0
        self._same_turn_nhiem = False
        self._isolated_origin = None
        # callable(payload|None): TRƯNG nội dung của hành động đang chờ ra cho người dùng
        # xem (app.py nối vào panel nháp), None = dẹp đi. Agent không biết panel là gì —
        # nó chỉ đưa dict do `Tool.preview` dựng, nên core vẫn không import UI.
        self.on_pending = on_pending
        # Bỏ lượt LLM soạn lời khi tool đã trả câu hoàn chỉnh (xem _speakable_shortcut).
        self.skip_respond_for_speakable = skip_respond_for_speakable
        # Trí nhớ NGẮN HẠN: vài lượt gần đây (session-only nếu memory_path rỗng).
        self.stm = ShortTermMemory(max_turns=max_history_turns, path=memory_path or None)
        # Củng cố STM -> LTM: gom lượt bị đẩy ra, thỉnh thoảng trích sự thật bền vững.
        self.auto_extract = auto_extract
        self.auto_tune = auto_tune   # Phase 2: LLM nudge núm tính cách khi củng cố (opt-in)
        self.consolidate_every = consolidate_every
        self.extractor = extractor   # callable(transcript)->text; None = dùng self.llm
        self.persona_tuner = persona_tuner  # callable(transcript, traits)->text; None = self.llm
        self._evicted = []           # đệm các lượt bị đẩy khỏi STM, chờ củng cố
        self._flushed = False        # đã củng cố nốt lúc đóng phiên chưa (flush_memory)

    @property
    def history(self):
        """Tương thích ngược: các lượt trong bộ nhớ ngắn hạn (list Message sống)."""
        return self.stm.turns

    # Thứ tự các khối trong system prompt xếp theo ĐỘ BIẾN ĐỘNG, ổn định nhất lên trước.
    # KHÔNG phải sở thích trình bày — đây là điều kiện để KV cache của LLM dùng lại được.
    #
    # Ollama (và các runtime cùng loại) tái dùng KV cache theo TIỀN TỐ CHUNG với lượt trước.
    # Đặt thứ đổi mỗi lượt lên đầu thì tiền tố lệch ngay từ token đầu tiên, và toàn bộ prompt
    # — kể cả LỊCH SỬ HỘI THOẠI nằm sau nó — phải đọc lại từ đầu. Hội thoại càng dài càng chậm.
    #
    # Đọc prompt chiếm phần lớn chi phí một lượt, nên mất cache là mất nhiều lần thời gian
    # chứ không phải vài phần trăm.
    #
    # Nhân cách/tâm trạng đặt sau BASE+CASE vì nó đổi theo tâm trạng nên phá cache. Nếu
    # giọng/thái độ tệ đi, đưa nó lên đầu lại — chỉ mất cache mỗi khi tâm trạng đổi, vẫn
    # giữ được phần lớn lợi ích.
    def _compose_system(self, base_system, user_text, include_calendar=False):
        """Ghép system prompt: khối ổn định trước, khối biến động sau. Trả chuỗi."""
        parts = [base_system]                       # BASE + CASE — ổn định giữa các lượt cùng case

        if self.persona is not None:                # đổi khi tâm trạng đổi
            preamble = self.persona.render()
            if self.mood is not None:
                preamble += "\nTâm trạng hiện tại của bạn: " + self.mood.label() + "."
            if preamble:
                parts.append(preamble)

        # Mốc THỜI GIAN: thiếu nó thì model không có gì để so, nên không thể biết một việc
        # đã qua hay sắp tới -> hay nhắc chuyện cũ như sắp diễn ra. Đổi mỗi phút.
        parts.append(format_now())

        # Hồ sơ người dùng (tên, xưng hô, địa điểm mặc định) -> khỏi tốn lượt hỏi lại.
        # BIẾN ĐỘNG NHẤT: `summary` phụ thuộc chính câu người dùng vừa nói, nên đổi mỗi lượt.
        if self.profile is not None:
            summary = self.profile.summary(query=user_text)
            if summary:
                parts.append(summary)
            # Phase 4-lite: outcome chỉ giữ trace ẩn danh (hash/source/score), không sao
            # chép query hoặc nội dung memory. Instrumentation lỗi không được làm vỡ lượt.
            try:
                trace_reader = getattr(self.profile, "last_retrieval_trace", None)
                trace = trace_reader() if callable(trace_reader) else None
                if trace is not None and self._luot is not None:
                    self._luot["memory_retrieval"] = trace
            except Exception as e:
                logger.warning("Không ghi được memory retrieval trace: %s", e)

        # Thói quen SUY từ hành vi (hay nghe bài gì, hay mở app nào). Đặt sau hồ sơ vì đây
        # là suy đoán, còn hồ sơ là lời người dùng nói ra — thứ chắc chắn hơn đứng trước.
        if self.habits is not None:
            try:
                thoi_quen = self.habits.summary()
            except Exception as e:      # kho thói quen hỏng KHÔNG được làm câm trợ lý
                logger.warning("Không đọc được thói quen: %s", e)
                thoi_quen = ""
            if thoi_quen:
                parts.append(thoi_quen)

        if include_calendar:
            try:
                parts.append(format_14day_calendar_prompt())
            except Exception as e:
                logger.warning("Không tạo được lịch 14 ngày: %s", e)

        return "\n\n".join(p for p in parts if p)

    @measured("agent", "agent_run")
    def run(self, user_text: str, parent_task_id=None, *,
            origin: str = "interactive", scheduled_tainted=None) -> AgentReply:
        """Chạy một lượt qua vòng lặp tool-calling, có nhớ ngữ cảnh trước đó.

        `parent_task_id`: lượt này là một bước của routine/lịch (spec R1 §3.3).
        """
        if origin == "scheduled_do":
            saved = (
                self.pending, self._nhiem, self._same_turn_nhiem,
                list(self.stm.turns), list(self._evicted), self._luot, self._task,
                self._isolated_origin,
            )
            effective_taint = (
                (True if scheduled_tainted is None else bool(scheduled_tainted))
                or (self._nhiem > 0)
            )
            self.pending = None
            self.stm.turns = []
            self._evicted = []
            self._nhiem = 1 if effective_taint else 0
            self._same_turn_nhiem = effective_taint
            self._isolated_origin = "scheduled_do"
            try:
                return self._execute_run(user_text, parent_task_id)
            finally:
                (self.pending, self._nhiem, self._same_turn_nhiem,
                 self.stm.turns, self._evicted, self._luot, self._task,
                 self._isolated_origin) = saved
        return self._execute_run(user_text, parent_task_id)

    def _execute_run(self, user_text: str, parent_task_id=None) -> AgentReply:
        try:
            return self._run(user_text, parent_task_id)
        except Exception as e:
            # Lượt ném ra ngoài (app.py bắt và nói "có lỗi khi xử lý"). Ghi lại RỒI ném
            # tiếp — nhật ký không được nuốt lỗi, nó chỉ quan sát.
            self._chot_luot("hong", f"{type(e).__name__}: {e}")
            raise

    def _run(self, user_text: str, parent_task_id=None) -> AgentReply:
        isolated = self._isolated_origin == "scheduled_do"
        # Nếu lượt trước đã hỏi xác nhận một hành động khó hoàn tác: giải quyết trước.
        superseded_pending = False
        if not isolated and self.pending is not None:
            reply = self._resolve_pending(user_text)
            if reply is not None:
                return reply
            # None = câu này KHÔNG phải xác nhận -> đã huỷ chờ, xử lý như yêu cầu mới.
            superseded_pending = True

        # Mở sổ theo dõi kết quả cho lượt này (xem memory/outcomes.py). Đặt SAU khối
        # trên vì lượt xác nhận thuộc về bản ghi của lượt trước, không mở bản ghi mới.
        self._bat_dau_luot(user_text, parent_task_id)
        if not isolated:
            self._same_turn_nhiem = False
            if self._nhiem > 0:                      # ngữ cảnh nhiễm phai dần theo cửa sổ STM
                self._nhiem -= 1

        # Bề mặt tool quyết định lượt này model thấy prompt gì + tool nào.
        system, tools = self.surface.select(user_text, self.registry)
        tools = [spec for spec in tools if not self.registry.has(spec["name"]) or self.registry.is_enabled(spec["name"])]

        include_calendar = any(
            (self.registry.has(spec["name"])
             and getattr(self.registry.get(spec["name"]), "group", None) == "schedule")
            or spec["name"] in _SCHEDULE_TOOL_NAMES
            for spec in tools
        )
        system = self._compose_system(system, user_text, include_calendar=include_calendar)
        if superseded_pending:
            system += (
                "\n\n[Trạng thái lượt này: Lời hỏi xác nhận trước đó đã tự động hủy vì người "
                "dùng vừa nêu thông tin hoặc yêu cầu mới. Hãy xử lý trực tiếp câu hiện tại như "
                "một yêu cầu độc lập (gọi công cụ nếu cần).]"
            )

        messages = list(self.stm.messages()) + [Message(role="user", text=user_text)]

        final_text = ""
        spoke_tool_output = False        # đã cắt lượt soạn lời? (dùng để chấm tâm trạng)
        last_actions = []                # ActionResult của vòng tool gần nhất (cho fallback timeout)
        ac_timer_requested = match_ac_off_timer(user_text) is not None
        ac_timer_saved = False
        from features.iot.fast import match_ac_automation, describe_automation_result
        ac_rule_requested = match_ac_automation(user_text) is not None
        ac_rule_result = None
        turn_started = time.monotonic()
        is_voice = isinstance(user_text, VoiceUtterance)
        with turn_decision_scope() as turn_decisions:
            for iteration in range(self.max_iterations):
                llm_started = time.perf_counter()
                turn = self._generate(system=system, messages=messages, tools=tools)
                if turn is None:
                    # Model quá trần thời gian: không chờ thêm, kết quả đến sau bị bỏ (R3.5).
                    # Nếu vòng trước đã chạy tool xong thì không được vứt kết quả và nói
                    # "chưa thực hiện thao tác nào".
                    final_text, spoke_tool_output = self._slow_fallback(last_actions)
                    break
                voice_late = is_voice and time.monotonic() - turn_started > config.VOICE_DEADLINE_SECONDS
                self._debug_llm_turn(
                    turn, iteration + 1,
                    duration_ms=(time.perf_counter() - llm_started) * 1000)
                if self._luot is not None:
                    self._luot["so_vong"] = iteration + 1
                messages.append(Message(role="assistant", text=turn.text,
                                        tool_calls=turn.tool_calls))

                # Model tự quyết khi nào XONG: khi không còn gọi tool nữa -> câu cuối là
                # câu trả lời. Không đoán "đã xong" hộ model (đoán sai làm rớt các bước
                # sau: 'mở A, B, C' mà không có từ nối vẫn phải chạy đủ). Đổi lại mỗi lệnh
                # tốn thêm 1 lượt LLM soạn lời — chấp nhận để đúng & dễ đoán.
                if not turn.wants_tools:
                    final_text = (turn.text if not ac_timer_requested or ac_timer_saved else
                                  "Tôi chưa đặt được lịch tắt máy lạnh. Bạn kiểm tra kết nối thiết bị rồi thử lại.")
                    if ac_rule_requested:
                        final_text = describe_automation_result(ac_rule_result)
                    break

                # Chặn hành động khó hoàn tác: nếu model định gọi tool destructive, KHÔNG
                # chạy ngay — hoãn lại + hỏi người dùng, chỉ thực thi khi họ đáp "có" ở lượt
                # sau. Chốt trong CODE nên STT/model nghe nhầm cũng không lỡ tay.
                # Từ chối xét TRƯỚC cả bước soi destructive: cái này không có đường đi
                # tiếp, nên không cần dựng câu hỏi xác nhận làm gì.
                tu_choi = self._find_refused(turn.tool_calls, user_text=user_text)
                if tu_choi is not None:
                    debug_tool = getattr(self.registry, "debug_event", None)
                    if debug_tool is not None:
                        debug_tool(
                            f"Model yêu cầu {tu_choi['name']} nhưng bị từ chối",
                            {"name": tu_choi["name"], "reason": tu_choi["ly_do"]},
                            level="WARNING")
                    self._ghi_nhan_tool(tu_choi["name"], f"{tu_choi['name']}: bị từ chối")
                    self._them_ket_qua(_refused(tu_choi["name"], tu_choi["ly_do"]))
                    final_text = f"Xin lỗi, {tu_choi['ly_do']}."
                    break

                # A single explicit duration must survive model omissions and confirmation.
                ac_request = match_ac_off_timer(user_text)
                if ac_request:
                    for call in turn.tool_calls:
                        if call.name == "control_room_ac":
                            call.arguments.update(ac_request[1])
                for call in turn.tool_calls:
                    if self.registry.has(call.name) and isinstance(call.arguments, dict):
                        tool = self.registry.get(call.name)
                        call.arguments = chuan_hoa_tham_so_email(
                            call.arguments, getattr(tool, "input_schema", None)
                        )
                    if call.name == "smart_schedule" and isinstance(call.arguments, dict):
                        enrich_smart_schedule_args_from_text(call.arguments, user_text)
                missing_calls = self._find_missing_required(turn.tool_calls)
                if missing_calls:
                    missing_by_id = {id(c): fields for c, fields in missing_calls}
                    results = []
                    for c in turn.tool_calls:
                        fields = missing_by_id.get(id(c))
                        if fields:
                            msg = (
                                f"Thiếu tham số bắt buộc cho '{c.name}': "
                                f"{', '.join(fields)}. "
                            )
                            if "body" in fields:
                                msg += (
                                    "Hãy tự viết đầy đủ nội dung email vào tham số 'body' "
                                    "(có lời chào, nội dung chính, lời kết) rồi gọi lại công cụ; "
                                    "chỉ hỏi người dùng nếu thật sự thiếu thông tin quan trọng."
                                )
                            else:
                                msg += (
                                    "Hãy bổ sung đầy đủ các tham số bắt buộc "
                                    "rồi gọi lại công cụ."
                                )
                        else:
                            msg = (
                                "Chưa chạy vì công cụ cùng lượt đang thiếu tham số bắt buộc; "
                                "hãy gọi lại đầy đủ."
                            )
                        results.append(ToolResult(
                            tool_call_id=c.id, name=c.name, content=msg, is_error=True
                        ))
                    messages.append(Message(role="user", tool_results=results))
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
                    debug_tool = getattr(self.registry, "debug_event", None)
                    if debug_tool is not None:
                        debug_tool(
                            f"Model yêu cầu {deferred['name']} — đang chờ người dùng duyệt",
                            {"name": deferred["name"],
                             "arguments": deferred.get("arguments") or {},
                             "phrase": deferred.get("phrase")},
                            level="WARNING")
                    # KHÔNG chốt sổ ở đây: kết quả của lượt này chưa biết, nó nằm ở câu trả
                    # lời của người dùng lượt sau (tu_choi / bo_giua_chung / xong). Sổ được
                    # mang theo cùng `self.pending` và do `_resolve_pending` chốt.
                    #
                    # Nhưng GHI TÊN TOOL ngay bây giờ, dù nó chưa chạy: chữ ký một thất bại là
                    # (case, tool, ket_qua), nên thiếu tên thì mọi bản ghi `tu_choi` giống hệt
                    # nhau và không học được gì. Tool bị từ chối vẫn là tool model đã CHỌN.
                    self._ghi_nhan_tool(deferred["name"])
                    deferred["_camera_gesture_ready_at"] = time.monotonic()
                    deferred["_asked_at"] = time.monotonic()
                    self.pending = deferred
                    shown = self._show_pending(deferred.get("preview"))
                    # Có gì để NHÌN thì đừng bắt người dùng nghe lại — mắt đọc một lá thư
                    # nhanh hơn tai nghe TTS đọc nó rất nhiều, và soát lỗi được.
                    look = " Xin vui lòng kiểm tra bản nháp trên màn hình giúp tôi ạ." if shown else ""
                    why = {"unsure": "Tôi chưa chắc đã nghe đúng. ",
                           "late": "Tôi xử lý hơi lâu nên xin phép hỏi lại cho chắc chắn. "}.get(
                               deferred.get("voice"), "")
                    final_text = (f"{why}Cậu chủ có chắc chắn muốn {deferred['phrase']} không?{look} "
                                  f"Xin nói 'có' để tôi tiến hành, hoặc 'không' để bỏ qua ạ.")
                    break

                actions_before = len(self._task.actions) if self._task is not None else 0
                results = [self._run_tool(c, user_text=user_text) for c in turn.tool_calls]
                last_actions = (self._task.actions[actions_before:]
                                if self._task is not None else [])
                if ac_rule_requested:
                    for call, result in zip(turn.tool_calls, results):
                        if call.name == "configure_climate_automation" and not getattr(result, "is_error", False):
                            ac_rule_result = result.content
                if ac_timer_requested:
                    for call, result in zip(turn.tool_calls, results):
                        if call.name != "control_room_ac" or getattr(result, "is_error", False):
                            continue
                        try:
                            saved = json.loads(result.content or "{}")
                        except (TypeError, ValueError):
                            continue
                        if saved.get("status") in ("scheduled", "queued_for_mqtt", "published_to_broker",
                                                  "received", "ir_sent", "node_result_ok_uncorrelated") and saved.get("run_until"):
                            ac_timer_saved = True

                # Bề mặt tool được quyền MỞ THÊM tool giữa lượt (`IndexedTools` mở một nhóm).
                # `getattr` chứ không phải method bắt buộc: `AllTools` và `Router` không có
                # `expand`, và thêm một method rỗng vào hai lớp không bao giờ dùng tới nó là
                # đúng thứ YAGNI cấm. Xem `docs/indexed_tools_spec.md` §3.
                them = getattr(self.surface, "expand", None)
                if them is not None:
                    for call in turn.tool_calls:
                        moi = them(call.name, call.arguments or {}, self.registry)
                        if moi:
                            # NỐI VÀO CUỐI, không chèn giữa và không sắp xếp lại: tool nằm
                            # trong tiền tố gửi lên LLM, mà đổi tiền tố là mất KV cache —
                            # 16–20 giây mỗi lượt trên Ollama (`test_prefix_stability.py`).
                            tools = tools + moi

                # Kết quả tool đã là câu hoàn chỉnh -> đọc thẳng, khỏi tốn 1 lượt LLM soạn lời.
                shortcut = self._speakable_shortcut(iteration, turn.tool_calls, results)
                if shortcut is not None:
                    final_text, spoke_tool_output = shortcut, True
                    break

                messages.append(Message(role="user", tool_results=results))
            else:
                logger.warning("Agent đạt giới hạn %d vòng công cụ", self.max_iterations)
                final_text = "Xin lỗi, yêu cầu quá phức tạp nên tôi chưa hoàn tất được."
                self._danh_dau_ket("het_vong")

        text, emotion = _split_emotion(final_text)
        text = _clean_text(text)
        # Tên người dùng đi vào prompt dưới dạng THAM CHIẾU (`@ten`); thay bằng giá trị thật
        # Ở ĐÂY — tầng runtime, sau khi model đã nói xong. Xem `memory/profile.py`.
        if self.profile is not None:
            try:
                text = self.profile.resolve(text)
            except Exception as e:   # hỏng chỗ này cùng lắm là đọc ra '@ten', không được làm câm trợ lý
                logger.warning("Không thay được tham chiếu tên: %s", e)

        if turn_decisions and self.pending is None and not spoke_tool_output:
            if not verify_turn_response_times(text, turn_decisions):
                logger.warning("LLM nêu mốc giờ ngoài Decision — dùng fallback tất định (§10.3)")
                text = fallback_for_turn_decisions(turn_decisions)

        # Chốt sổ Ở ĐÂY chứ không phải lúc thoát vòng lặp: câu trả lời chỉ sạch sau
        # `_clean_text`, mà bộ dò lỗ hổng năng lực cần đọc đúng câu người dùng đã nghe.
        # `self.pending` còn đó = đang hoãn để hỏi -> sổ mang sang lượt sau, chưa chốt.
        task = self._task                 # còn chờ xác nhận thì task chưa đóng, vẫn trả về
        if self.pending is None:
            self._chot_luot(dap=text)

        # Cập nhật TÂM TRẠNG (tất định) từ cảm xúc user + kết quả việc (thẻ #emotion) +
        # mức thân thiết; rồi để tâm trạng DẪN pose avatar thay cho thẻ tức thời.
        if not isolated:
            if self.mood is not None:
                # Lối tắt đọc thẳng kết quả tool không có thẻ #emotion -> coi như việc XONG TỐT,
                # để tâm trạng/avatar vẫn phản ứng đúng thay vì trơ ra trung tính.
                outcome = (1.0 if (spoke_tool_output or emotion == "happy")
                           else -1.0 if emotion in ("sad", "cry") else 0.0)
                fam = self.persona.familiarity() if self.persona is not None else 0.3
                self.mood.update(user_valence=score_user_valence(user_text),
                                 outcome=outcome, familiarity=fam,
                                 fluster=score_fluster(user_text))
                emotion = self.mood.to_pose()
            if self.persona is not None:
                self.persona.record_interaction()      # thân thiết tăng dần theo tương tác
            self._remember(user_text, text)
        return AgentReply(text=text, emotion=emotion, task=task)

    def _debug_llm_turn(self, turn, iteration, duration_ms):
        """Expose the provider-neutral raw turn before emotion/text cleanup."""
        emit = getattr(self.registry, "debug_event", None)
        if emit is None:
            return
        raw = turn.text or ""
        blank_lines = len(re.findall(r"(?:\r?\n)[ \t]*(?:\r?\n)", raw))
        tool_names = [call.name for call in (turn.tool_calls or [])]
        shown = _visible_whitespace(raw) or "(không có text)"
        emit(
            f"LLM phản hồi vòng {iteration}: {shown}",
            {
                "event_code": "llm_turn",
                "iteration": iteration,
                "duration_ms": round(max(0.0, duration_ms), 1),
                "characters": len(raw),
                "line_breaks": raw.count("\n"),
                "blank_line_boundaries": blank_lines,
                "tool_calls": tool_names,
            },
            category="llm",
        )

    # ------------------------- lối tắt: đọc thẳng kết quả tool ------------------------- #
    def _speakable_shortcut(self, iteration, tool_calls, results):
        """Trả chuỗi để đọc thẳng (bỏ lượt LLM soạn lời), hoặc None nếu KHÔNG được cắt.

        Điều kiện cố ý HẸP. Từng có lối tắt 'terminal' bị gỡ vì nó cắt dựa trên THUỘC TÍNH
        TOOL nên làm rớt các bước sau ('mở A, B, C' chỉ chạy A). Ở đây chỉ cắt khi model
        cho thấy nó chỉ định làm ĐÚNG MỘT việc rồi thôi:
          1. đang ở vòng ĐẦU (chưa có kết quả tool nào trước đó -> không cắt giữa chuỗi);
          2. lượt này gọi ĐÚNG 1 tool (>=2 tool = đang làm nhiều bước);
          3. tool được đánh dấu `speakable` (output đã là câu hoàn chỉnh);
          4. tool chạy KHÔNG lỗi (lỗi thì để LLM diễn đạt lại cho dễ nghe);
          5. tool KHÔNG destructive (đường destructive đã rẽ nhánh xác nhận từ trước).
        Thiếu bất kỳ điều nào -> None -> chạy y như cũ (mặc định an toàn).
        """
        if not self.skip_respond_for_speakable or iteration != 0:
            return None
        if len(tool_calls) != 1 or len(results) != 1:
            return None
        result = results[0]
        if getattr(result, "is_error", False):
            return None
        name = tool_calls[0].name
        if not self.registry.has(name):
            return None
        tool = self.registry.get(name)
        if not getattr(tool, "speakable", False) or getattr(tool, "destructive", False):
            return None
        text = (result.content or "").strip()
        if not text:
            return None
        logger.info("⚡ đọc thẳng kết quả %s (bỏ lượt soạn lời)", name)
        return text

    def _slow_fallback(self, last_actions):
        """Câu trả lời khi LLM vượt trần thời gian (`_generate` trả None).

        - Chưa chạy tool nào -> `_SLOW_TEXT` ("chưa thực hiện thao tác nào").
        - Đã chạy tool và có kết quả `speakable` thành công ở vòng vừa rồi -> đọc thẳng
          `action.render` (chuỗi sạch, chưa bọc untrusted/status) thay vì vứt bỏ công sức
          tool vừa làm rồi báo sai là "chưa thực hiện thao tác nào".
        - Đã chạy tool nhưng không có kết quả `speakable` -> báo đúng trạng thái đã chạy
          (hoặc gặp lỗi) thay vì nói "chưa thực hiện thao tác nào".
        """
        actions = list(self._task.actions) if self._task is not None else []
        if not actions:
            return _SLOW_TEXT, False

        speakable_parts = []
        speakable_names = []
        for action in (last_actions or actions):
            if action.is_error:
                continue
            tool = self.registry.get(action.name) if self.registry.has(action.name) else None
            if tool is not None and getattr(tool, "speakable", False):
                rendered = (action.render or "").strip()
                if rendered:
                    speakable_parts.append(rendered)
                    speakable_names.append(action.name)
        if speakable_parts:
            logger.warning(
                "Model quá trần sau khi tool đã xong; đọc thẳng kết quả speakable của %s",
                ", ".join(speakable_names),
            )
            return "\n".join(speakable_parts), True

        if any(not action.is_error for action in actions):
            return _SLOW_AFTER_ACTION_TEXT, False
        return _SLOW_AFTER_ERROR_TEXT, False

    # ------------------------- bộ nhớ hai tầng ------------------------- #
    def _remember(self, user_text, assistant_text):
        """Ghi lượt vào STM; các lượt bị đẩy ra được gom lại để (tuỳ chọn) củng cố vào LTM
        (trích sự thật) và/hoặc tinh chỉnh nhân cách (nudge núm)."""
        evicted = self.stm.add(user_text, assistant_text)
        wants = ((self.auto_extract and self.profile is not None)
                 or (self.auto_tune and self.persona is not None))
        if wants and evicted:
            self._evicted.extend(evicted)
            if len(self._evicted) >= self.consolidate_every * 2:
                self._consolidate()

    def clear_memory(self):
        self.stm.clear()
        self._evicted = []

    def flush_memory(self):
        """Củng cố nốt những gì chưa kịp củng cố. Gọi MỘT lần lúc đóng phiên.

        Không có bước này thì việc học gần như không bao giờ xảy ra: củng cố chỉ nổ khi
        đệm `_evicted` đủ `consolidate_every * 2` lượt, mà đệm ấy chỉ nằm trong RAM và
        STM mặc định cũng session-only. Một phiên nói mười câu rồi tắt app -> mọi thứ
        vừa nghe được bay sạch, hồ sơ dài hạn không hề dày lên.

        Lượt còn trong STM chỉ được gộp vào khi STM KHÔNG lưu file: lúc đó chúng thật sự
        sắp mất nên phải trích ngay. Có file thì để dành cho phiên sau, khỏi trích hai lần.
        """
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
        if not (self.auto_extract or self.auto_tune) or self._nhiem > 0:
            self._evicted = []
            return []
        turns, self._evicted = list(self._evicted), []
        if self.stm.path is None:
            turns.extend(self.stm.messages())
        if turns and sink is not None:
            sink(turns)
        return turns

    def _consolidate(self):
        """Từ các lượt sắp quên: trích sự thật (LTM) và/hoặc tinh chỉnh nhân cách (nudge núm)."""
        turns, self._evicted = self._evicted, []
        transcript = "\n".join(
            f"{'Người dùng' if m.role == 'user' else 'Trợ lý'}: {m.text}"
            for m in turns if m.text)
        if not transcript.strip():
            return
        # ĐƯỜNG VÒNG QUANH CỔNG DUYỆT, bịt ở đây. Bộ trích ghi THẲNG vào hồ sơ, không qua
        # tool nào — nên gác `remember_about_user` là gác nhầm cửa: văn bản bị tiêm nằm
        # trong hội thoại, bị đẩy ra, vào bộ trích, rồi thành "sự thật về người dùng" mà
        # model KHÔNG cần quyết định gọi tool gì cả.
        #
        # Ngữ cảnh còn nhiễm thì BỎ luôn lượt củng cố. Mất vài điều đáng nhớ còn hơn ghi
        # một câu của kẻ lạ vào trí nhớ dài hạn — nơi nó sẽ được bơm vào MỌI prompt sau,
        # kể cả sau khi khởi động lại, mà người dùng không có cách nào nhìn thấy.
        if self._nhiem > 0:
            logger.info("🛡 bỏ củng cố trí nhớ: ngữ cảnh có nội dung ngoài")
            return
        if self.auto_extract and self.profile is not None:
            self._extract_facts(transcript)
        if self.auto_tune and self.persona is not None:
            self._tune_persona(transcript)

    def _extract_facts(self, transcript):
        try:
            raw = self._extract(transcript)
        except Exception as e:                 # trích xuất lỗi KHÔNG được làm vỡ luồng chính
            logger.warning("Củng cố trí nhớ dài hạn lỗi: %s", e)
            return
        facts = parse_extracted_facts(raw)
        ghi = 0
        for fact in facts:
            evidence = supporting_evidence(transcript, fact["text"])
            if evidence is None:
                logger.info("🛡 bỏ candidate không có câu người dùng làm bằng chứng")
                continue
            # Sự kiện có thời điểm đi vào kho SỰ KIỆN (tự hết hạn) thay vì kho sự thật bền
            # vững — nếu không, "có phỏng vấn lúc 2h" sẽ được nhắc mãi như sắp diễn ra.
            if fact.get("kind") == "event":
                self.profile.add_event(
                    fact["text"], when=fact.get("when"),
                    evidence={"quote": evidence["quote"], "extractor_output": fact},
                    confidence=evidence["confidence"], source_id=evidence["source_id"])
                ghi += 1
            elif config.LTM_AUTO_FACTS:
                self.profile.add_auto_fact(
                    fact["text"],
                    evidence={"quote": evidence["quote"], "extractor_output": fact},
                    confidence=evidence["confidence"], source_id=evidence["source_id"])
                ghi += 1
        if ghi:
            logger.info("🧠 củng cố %d điều vào trí nhớ dài hạn", ghi)
        if facts and ghi < len(facts):
            # Sự thật BỀN VỮNG tự suy ra bị tắt (`LTM_AUTO_FACTS=false`). Đây là chỗ dữ
            # liệu tự do — sức khoẻ, tài chính, quan hệ — hay rơi vào nhất, mà lại được
            # ghi mà người dùng không hề bảo nhớ. Trợ lý chỉ nhớ điều được nói thẳng ra.
            logger.info("🛡 bỏ %d sự thật tự suy (LTM_AUTO_FACTS tắt)", len(facts) - ghi)

    def _tune_persona(self, transcript):
        """Phase 2: LLM gợi ý nudge núm tính cách (có biên) từ hội thoại. Lỗi -> bỏ qua."""
        traits = self.persona.data.get("traits", {})
        try:
            raw = self._suggest_nudges(transcript, traits)
        except Exception as e:
            logger.warning("Tinh chỉnh nhân cách lỗi: %s", e)
            return
        nudges = parse_trait_nudges(raw)
        for trait, delta in nudges.items():
            self.persona.adjust(trait, delta)          # adjust đã kẹp [0,1] + log + lưu
        if nudges and self.mood is not None:           # warmth/energy đổi -> cập nhật baseline
            self.mood.set_baseline(self.persona.baseline_valence(),
                                   self.persona.baseline_arousal())
        if nudges:
            logger.info("🎭 tinh chỉnh %d núm tính cách", len(nudges))

    def _suggest_nudges(self, transcript, traits):
        """Bộ gợi ý nudge (tiêm vào để test) hoặc LLM."""
        if self.persona_tuner is not None:
            return self.persona_tuner(transcript, traits)
        tstr = ", ".join(f"{k}={v:.2f}" for k, v in traits.items())
        msgs = [Message(role="user", text=f"Núm hiện tại: {tstr}\n\nHội thoại:\n{transcript}")]
        turn = (self.llm.complete(lane="interactive", system=PERSONA_TUNE_SYSTEM, messages=msgs, tools=[])
                if hasattr(self.llm, "complete")
                else self.llm.generate(system=PERSONA_TUNE_SYSTEM, messages=msgs, tools=[]))
        return turn.text

    def _extract(self, transcript):
        """Gọi bộ trích (tiêm vào để test) hoặc LLM để rút sự thật từ đoạn hội thoại."""
        if self.extractor is not None:
            return self.extractor(transcript)
        msgs = [Message(role="user", text=transcript)]
        turn = (self.llm.complete(lane="interactive", system=EXTRACT_SYSTEM, messages=msgs, tools=[])
                if hasattr(self.llm, "complete")
                else self.llm.generate(system=EXTRACT_SYSTEM, messages=msgs, tools=[]))
        return turn.text

    # ------------------------- nhật ký kết quả ------------------------- #
    def _bat_dau_luot(self, user_text, parent_task_id=None):
        """Mở sổ theo dõi cho một lượt. Xem `memory/outcomes.py` cho ý nghĩa các trường."""
        self._luot = {"cau": user_text, "dap": "", "tool": [], "nhom": [], "so_vong": 0,
                      "nguon_ngoai": False, "loi": "", "ket": None}
        self._task = Task("agent", parent_task_id=parent_task_id)

    def _them_ket_qua(self, result):
        """Nối kết quả một action vào task đang mở. Không có task (đã đóng) -> bỏ qua."""
        if self._task is not None:
            self._task.add(result)

    def _danh_dau_ket(self, ket_qua):
        """Ghi trước loại kết quả, để lát nữa chốt sổ cùng lúc với câu trả lời."""
        if self._luot is not None:
            self._luot["ket"] = ket_qua

    def _chot_luot(self, ket_qua=None, chi_tiet="", dap=""):
        """Chốt sổ và ghi một bản ghi. `ket_qua=None` -> lấy cái đã đánh dấu, hoặc tự suy.

        LUẬT ƯU TIÊN (xem docstring `memory/outcomes.py`): tool nổ thì tính `loi_tool` kể
        cả khi model gỡ lại được ở vòng sau — thứ đáng học là cú nổ đó.

        Gọi nhiều lần cho một lượt là vô hại: lần đầu đóng sổ, các lần sau không làm gì.
        Cần tính chất đó vì `run()` bọc ngoài bằng except để bắt ca `hong`.
        """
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
                       dap=dap or so["dap"],
                       case=getattr(self.surface, "last_case", None))
        for bo in ("loi", "ket"):          # trường nội bộ, không thuộc lược đồ nhật ký
            ban_ghi.pop(bo, None)
        self.outcomes.record(ban_ghi)

    def _ghi_nhan_tool(self, name, loi=""):
        """Ghi tool + nhóm thẳng hàng. Không có sổ (lượt xác nhận) -> bỏ qua."""
        if self._luot is None:
            return
        self._luot["tool"].append(name)
        group = getattr(self.registry.get(name), "group", None) if self.registry.has(name) \
            else None
        self._luot["nhom"].append(group)
        self._ghi_nhan_loi(loi)

    def _ghi_nhan_loi(self, loi):
        """Ghi lỗi ĐẦU TIÊN của lượt — sát nguyên nhân nhất; lỗi sau thường là hệ quả."""
        if self._luot is None or not loi or self._luot["loi"]:
            return
        self._luot["loi"] = loi

    # ------------------------- xác nhận hành động khó hoàn tác ------------------------- #
    def _find_refused(self, tool_calls, user_text=None):
        """Trả {name, ly_do} cho lời gọi bị TỪ CHỐI đầu tiên trong lô, hoặc None.

        Cùng lý do tồn tại với `_find_destructive`: soi cả lô trước khi chạy lô, để
        "đọc A rồi tắt máy" không chạy nửa vời. Chính sách nằm ở `ToolRegistry.tu_choi`,
        đây chỉ là lớp đi trước cho đúng thứ tự.
        """
        for call in tool_calls:
            ly_do = self.registry.tu_choi(call.name, call.arguments or {},
                                          nhiem=self._nhiem > 0,
                                          user_text=user_text,
                                          same_turn_nhiem=self._same_turn_nhiem)
            if ly_do is not None:
                return {"name": call.name, "ly_do": ly_do}
        return None

    def _find_missing_required(self, tool_calls):
        """Trả list (call, missing_fields) cho lời gọi thiếu tham số bắt buộc trước gate."""
        invalid = []
        for call in tool_calls:
            if not self.registry.has(call.name):
                continue
            tool = self.registry.get(call.name)
            schema = getattr(tool, "input_schema", None) or {}
            required = tuple(schema.get("required") or ())
            if not required:
                continue
            if not (bool(getattr(tool, "destructive", False))
                    or getattr(tool, "preview", None) is not None
                    or call.name.startswith("gws_")):
                continue
            args = call.arguments if isinstance(call.arguments, dict) else {}
            missing = []
            for key in required:
                val = args.get(key)
                if key not in args or val is None:
                    missing.append(key)
                elif isinstance(val, str) and not val.strip():
                    if not (key == "to" and "draft" in call.name.lower()):
                        missing.append(key)
            if missing:
                invalid.append((call, missing))
        return invalid

    def _find_destructive(self, tool_calls, user_text=None, voice_late=False):
        """Trả {name, arguments, phrase, preview} cho lời gọi CẦN DUYỆT đầu tiên, hoặc None.

        Chính sách "lời gọi nào cần duyệt" nằm ở `ToolRegistry.gate` — hàm này chỉ soi CẢ
        LÔ trước khi chạy lô, để "đọc A rồi xoá B" không chạy nửa vời rồi mới dừng lại hỏi.
        Cổng thật nằm trong `registry.run()`; đây là lớp đi trước cho đúng thứ tự, không
        phải bản sao thứ hai của luật.
        """
        for call in tool_calls:
            can_duyet = self.registry.gate(call.name, call.arguments or {},
                                           nhiem=self._nhiem > 0,
                                           user_text=user_text, voice_late=voice_late)
            if can_duyet is not None:
                can_duyet["tainted"] = bool(self._nhiem > 0)
                return can_duyet
        return None

    def _show_pending(self, payload):
        """Đưa nội dung hành động đang chờ ra cho người dùng NHÌN. Trả True nếu có hiện.

        Không có sink hoặc sink lỗi -> False, và luồng xác nhận bằng giọng chạy y như cũ:
        panel là thứ LÀM TỐT HƠN, không được là thứ để hỏng thì mất luôn tính năng.
        """
        if self.on_pending is None:
            return False
        try:
            self.on_pending(payload or None)
        except Exception as e:
            logger.warning("Không hiện được bản xem trước: %s", e)
            return False
        return bool(payload)

    def confirm_pending(self, decision):
        """Chốt hành động đang chờ TỪ BÊN NGOÀI (nút trên panel) -> chuỗi kết quả, hoặc None.

        Cùng một đường với xác nhận bằng giọng: bấm nút và nói 'có' chạy đúng code này,
        nên không có đường thực thi thứ hai để lệch nhau về sau.
        """
        if self.pending is None:
            return None
        if self._expire_pending():
            return _EXPIRED_TEXT
        act = self.pending
        self.pending = None
        self._show_pending(None)              # xong việc -> dẹp panel
        if decision != "yes":
            return self._decline(act["name"], "Được, tôi bỏ qua nhé.")
        return self._run_tool_direct(act["name"], act["arguments"],
                                     tainted=act.get("tainted", self._nhiem > 0))

    def _decline(self, name, text):
        """Người dùng nói "không" ở cổng xác nhận: action `declined`, cùng task (D1)."""
        self._them_ket_qua(ActionResult(text, name=name, status="declined",
                                        reason="user_declined", layer="local"))
        self._chot_luot("tu_choi", "nguoi_dung_noi_khong", dap=text)
        return text

    def _expire_pending(self):
        """Hủy lời hỏi đã quá CONFIRMATION_TTL_S (R3.3). Trả True nếu vừa hủy."""
        asked = (self.pending or {}).get("_asked_at")
        if asked is None or time.monotonic() - asked <= CONFIRMATION_TTL_S:
            return False
        self.pending = None
        self._show_pending(None)
        if self._task is not None:
            self._task.cancel("confirmation_expired")
        self._chot_luot("bo_giua_chung", "loi_hoi_het_han")
        return True

    def abandoned_count(self) -> int:
        self._abandoned_llm = [t for t in self._abandoned_llm if t.is_alive()]
        return len(self._abandoned_llm)

    def _generate(self, **request):
        """Gọi model với trần `LLM_TURN_CAP_SECONDS`; quá trần trả None và bỏ kết quả muộn.

        Thread bị bỏ chờ không bị giết (không có cách dừng request HTTP an toàn), nên đếm
        số thread còn chạy; quá `_MAX_ABANDONED_LLM` thì không mở request mới (R3.5).
        """
        self._abandoned_llm = [t for t in self._abandoned_llm if t.is_alive()]
        if len(self._abandoned_llm) >= _MAX_ABANDONED_LLM:
            logger.warning("Model còn %d lượt chậm chưa xong; không mở request mới",
                           len(self._abandoned_llm))
            return None
        box = {}
        context = contextvars.copy_context()

        def call():
            try:
                fn = (lambda **kw: self.llm.complete(lane="interactive", **kw)) if hasattr(self.llm, "complete") else self.llm.generate
                box["turn"] = context.run(fn, **request)
            except BaseException as exc:          # chuyển lỗi về lượt chính
                box["error"] = exc

        worker = threading.Thread(target=call, daemon=True, name="llm-turn")
        worker.start()
        worker.join(config.LLM_TURN_CAP_SECONDS)
        if worker.is_alive():
            self._abandoned_llm.append(worker)
            logger.warning("Model quá %.0f s; bỏ chờ lượt này", config.LLM_TURN_CAP_SECONDS)
            return None
        if "error" in box:
            raise box["error"]
        return box["turn"]

    def _resolve_pending(self, user_text):
        """Xử lý câu trả lời cho hành động đang chờ xác nhận.

        'có' -> chạy hành động; 'không' -> huỷ; không rõ -> trả None (huỷ chờ, để run()
        coi câu này là yêu cầu mới).
        """
        decision = match_confirmation(user_text)
        if self._expire_pending():
            if decision is None:              # câu mới: xử lý như yêu cầu mới
                return None
            self._remember(user_text, _EXPIRED_TEXT)
            return AgentReply(text=_EXPIRED_TEXT, emotion="neutral")
        if decision is None:
            self.pending = None
            self._show_pending(None)          # bỏ chờ -> panel không được để lại lơ lửng
            if self._task is not None:
                self._task.cancel("superseded_by_new_request")
            self._chot_luot("bo_giua_chung", "nguoi_dung_noi_sang_chuyen_khac")
            return None

        act = self.pending
        self.pending = None
        self._show_pending(None)
        task = self._task                     # lượt xác nhận tiếp tục task của lượt hỏi
        if decision == "no":
            text = self._decline(act["name"], "Được, tôi không làm nữa.")
            self._remember(user_text, text)
            return AgentReply(text=text, emotion="neutral", task=task)

        # decision == "yes" -> thực thi hành động đã hoãn (bỏ qua LLM cho chắc chắn).
        result = self._run_tool_direct(act["name"], act["arguments"],
                                       tainted=act.get("tainted", self._nhiem > 0))
        self._remember(user_text, result)
        return AgentReply(text=result, emotion="happy", task=task)

    def _run_tool_direct(self, name, arguments, *, tainted=None):
        """Chạy thẳng một tool theo tên, trả chuỗi kết quả (dùng khi đã được xác nhận).

        `confirmed=True` là chỗ DUY NHẤT mở cổng của registry, và chỉ tới được đây sau khi
        người dùng đã nói "có" hoặc bấm nút — xem `_resolve_pending` / `confirm_pending`.
        """
        effective_taint = self._nhiem > 0 if tainted is None else bool(tainted)
        with turn_taint_scope(effective_taint):
            result = self.registry.run_result(name, arguments, confirmed=True)
        logger.info("🔧 (đã xác nhận) tool %s(%s) → %s/%s", name, arguments,
                    result.status, result.reason)
        self._them_ket_qua(result)
        output = result.render
        if name == "control_room_ac":
            output = describe_ac_result(output, arguments)
        # Chỉ ghi LỖI, không ghi lại tên: tên đã vào sổ từ lúc hoãn để hỏi, và đường
        # duy nhất tới đây là qua cổng duyệt đó. Cùng tiêu chí lỗi với `_run_tool` để
        # đường đã duyệt không chốt "xong" khi thiết bị báo lỗi (K9).
        if result.is_error:
            self._ghi_nhan_loi(f"{name}: {result.reason}")
        else:
            self._note_habit(name, arguments)
        self._chot_luot(dap=output)
        return output

    # ------------------------- thói quen ------------------------- #
    def _note_habit(self, name, arguments):
        """Đếm thêm một lần cho hành vi vừa làm, nếu tool có khai báo `habit`.

        Chỉ gọi sau khi tool chạy XONG không lỗi — mở app thất bại thì không phải là một
        lần dùng. Kho thói quen hỏng cũng không được làm vỡ lượt nói chuyện.
        """
        if self.habits is None or not self.registry.has(name) or self._isolated_origin == "scheduled_do":
            return
        # NGỮ CẢNH NHIỄM thì không đếm: giá trị tham số lúc này có thể do trang web/thư
        # vừa đọc mớm cho model, chứ không phải thói quen của người dùng. Lặp 3 lần là nó
        # vượt ngưỡng và được bơm vào prompt MỌI LƯỢT — một chỗ đứng lâu dài, rẻ tiền.
        if self._nhiem > 0:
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
                              content=f"Không có công cụ tên '{call.name}'.",
                              is_error=True)
        try:
            with turn_taint_scope(self._nhiem > 0):
                result = self.registry.run_result(
                    call.name, call.arguments, nhiem=self._nhiem > 0,
                    user_text=user_text, same_turn_nhiem=self._same_turn_nhiem)
        except NeedsConfirmation as e:
            # KHÔNG tới được bằng đường bình thường: `_find_destructive` đã soi cả lô ngay
            # trước đó. Tới được nghĩa là có đường chạy tool mới nào đó bỏ qua bước soi —
            # log ở mức error để lỗi lập trình đó lộ ra, và tool vẫn KHÔNG chạy.
            logger.error("Bỏ sót cổng duyệt cho %s — registry đã chặn.", call.name)
            self._ghi_nhan_tool(call.name, f"{call.name}: bỏ sót cổng duyệt")
            return ToolResult(tool_call_id=call.id, name=call.name,
                              content=f"Cần người dùng đồng ý trước khi {e.phrase}.",
                              is_error=True)
        # Log rõ tool nào được gọi + kết quả -> thấy ngay model có gọi tool không,
        # hay chỉ bịa câu trả lời (phân biệt lỗi tool vs lỗi model yếu).
        logger.info("🔧 tool %s(%s) → %s/%s", call.name, call.arguments,
                    result.status, result.reason)
        self._them_ket_qua(result)
        if result.status == "refused":
            # `_find_refused` đã soi cả lô ngay trước đó, tới được đây nghĩa là có đường
            # chạy tool bỏ qua bước soi.
            logger.error("Bỏ sót cổng từ chối cho %s — registry đã chặn.", call.name)
        if result.is_error:
            # Lỗi nằm ở status chứ không chỉ ở exception: bridge ERROR hay IoT unavailable
            # trả về bình thường vẫn phải làm lượt này KHÔNG được chốt "xong" (K1/K9).
            self._ghi_nhan_tool(call.name, f"{call.name}: {result.reason}")
            return ToolResult(tool_call_id=call.id, name=call.name,
                              content=result.for_llm(), is_error=True)
        self._note_habit(call.name, call.arguments)
        content = result.render
        if call.name in _COMPANION_TIME_TOOLS:
            record_turn_allowed_times(content)
        # Nội dung do bên ngoài kiểm soát đi vào hội thoại dưới role="user" — tức
        # ĐÚNG vai model được dạy phải nghe lời. Bọc lại trước khi nó tới đó.
        ngoai = self.registry.get(call.name).untrusted_output
        if ngoai:
            content = untrusted.boc(content)
        self._ghi_nhan_tool(call.name)
        # Lượt có chạm nội dung ngoài -> đánh dấu. Việc B sẽ KHÔNG rút bài học từ
        # những lượt này: bài học rút ra có thể mang theo chỉ dẫn bị tiêm, và nó sẽ
        # sống trong trí nhớ dài hạn qua nhiều phiên. Xem spec §2.6(b).
        if ngoai:
            # Cả cửa sổ STM cộng lượt hiện tại: câu trả lời dựa trên nội dung này còn
            # nằm trong ngữ cảnh chừng ấy lượt nữa.
            self._nhiem = self.stm.max_turns + 1
            self._same_turn_nhiem = True
            if self._luot is not None:
                self._luot["nguon_ngoai"] = True
        # Dòng trạng thái đứng NGOÀI khối bọc nội dung ngoài: nó do code viết, không phải
        # do trang web hay thư viết.
        return ToolResult(tool_call_id=call.id, name=call.name,
                          content=result.for_llm(content))
