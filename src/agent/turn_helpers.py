"""Stateless turn helpers extracted from agent.py to keep Agent cohesive and lean."""

import json
import re
import time

from agent.results import ActionResult
from agent.tools import _co
from llm.gateway import ToolResult
from utils.logger import get_logger
from voice.fast_commands import match_confirmation

logger = get_logger(__name__)

CONFIRMATION_TTL_S = 60.0
EXPIRED_TEXT = "Lời hỏi lúc nãy đã quá 60 giây nên tôi chưa thực hiện tác vụ nào. Xin vui lòng yêu cầu lại giúp tôi ạ."
SLOW_TEXT = "Xin lỗi, tôi xử lý hơi lâu nên chưa thực hiện thao tác nào. Xin vui lòng nhắc lại yêu cầu giúp tôi ạ."
SLOW_AFTER_ACTION_TEXT = (
    "Xin lỗi, tôi đã thực hiện thao tác rồi nhưng khâu tổng hợp câu trả lời hơi lâu. "
    "Xin vui lòng kiểm tra lại kết quả giúp tôi ạ."
)
SLOW_AFTER_ERROR_TEXT = (
    "Xin lỗi, thao tác vừa rồi gặp trục trặc và tôi xử lý câu trả lời hơi lâu. "
    "Xin vui lòng thử lại giúp tôi ạ."
)

_EMO_RE = re.compile(r"#\s*emotion\s*:\s*(happy|neutral|sad|cry)\b", re.IGNORECASE)
_CJK_RE = re.compile(r"[　-〿぀-ヿ㐀-䶿一-鿿가-힯＀-￯]+")


def refused_result(name, reason):
    """Action blocked by policy gate before execution (`refused`)."""
    return ActionResult(
        f"Không thực hiện: {str(reason).rstrip('.')}.",
        name=name, status="refused", reason="policy_refused", layer="local",
    )


def split_emotion(text):
    """Strip #emotion tag from reply. Returns (clean_text, emotion|None)."""
    matches = list(_EMO_RE.finditer(text or ""))
    if not matches:
        return (text or "").strip(), None
    emotion = matches[-1].group(1).lower()
    clean = _EMO_RE.sub("", text).strip()
    return clean, emotion


def clean_text(text):
    """Clean CJK garbage, duplicate lines, blank lines, and extra spaces for TTS."""
    t = _CJK_RE.sub("", text or "")
    seen, lines = set(), []
    for line in t.splitlines():
        key = line.strip()
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        lines.append(line)
    t = re.sub(r"\n\s*\n+", "\n", "\n".join(lines))
    return re.sub(r"[ \t]{2,}", " ", t).strip()


def visible_whitespace(text):
    """Raw model text on one debug line, with control whitespace made explicit."""
    return json.dumps(text or "", ensure_ascii=False)[1:-1]


def normalize_tool_calls(registry, tool_calls, user_text=None):
    """Apply registered Tool.normalize_args hooks prior to validation/gate/execution."""
    for call in tool_calls:
        if registry.has(call.name) and isinstance(call.arguments, dict):
            tool = registry.get(call.name)
            if tool.normalize_args is not None:
                call.arguments = dict(tool.normalize_args(call.arguments, user_text) or call.arguments)


def find_missing_required(registry, tool_calls):
    """Return list of (call, missing_fields) for tool calls missing required schema fields."""
    invalid = []
    for call in tool_calls:
        if not registry.has(call.name):
            continue
        tool = registry.get(call.name)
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


def missing_calls_results(tool_calls, missing_calls):
    """Build ToolResult error feedback list telling the LLM which required fields to supply."""
    missing_by_id = {id(c): fields for c, fields in missing_calls}
    results = []
    for c in tool_calls:
        fields = missing_by_id.get(id(c))
        if fields:
            msg = f"Thiếu tham số bắt buộc cho '{c.name}': {', '.join(fields)}. "
            if "body" in fields:
                msg += (
                    "Hãy tự viết đầy đủ nội dung email vào tham số 'body' "
                    "(có lời chào, nội dung chính, lời kết) rồi gọi lại công cụ; "
                    "chỉ hỏi người dùng nếu thật sự thiếu thông tin quan trọng."
                )
            else:
                msg += "Hãy bổ sung đầy đủ các tham số bắt buộc rồi gọi lại công cụ."
        else:
            msg = "Chưa chạy vì công cụ cùng lượt đang thiếu tham số bắt buộc; hãy gọi lại đầy đủ."
        results.append(ToolResult(tool_call_id=c.id, name=c.name, content=msg, is_error=True))
    return results


def debug_llm_turn(registry, turn, iteration, duration_ms):
    """Expose provider-neutral raw LLM turn before emotion/text cleanup."""
    emit = getattr(registry, "debug_event", None)
    if emit is None:
        return
    raw = turn.text or ""
    blank_lines = len(re.findall(r"(?:\r?\n)[ \t]*(?:\r?\n)", raw))
    tool_names = [call.name for call in (turn.tool_calls or [])]
    shown = visible_whitespace(raw) or "(không có text)"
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


def speakable_shortcut(registry, skip_respond_for_speakable, iteration, tool_calls, actions):
    """Return speakable action render verbatim to skip synthesis turn when safe, else None."""
    if not skip_respond_for_speakable or iteration != 0:
        return None
    if len(tool_calls) != 1 or len(actions) != 1:
        return None
    action = actions[0]
    if getattr(action, "is_error", False):
        return None
    if getattr(action, "llm_context", ()):
        return None
    name = tool_calls[0].name
    if not registry.has(name):
        return None
    tool = registry.get(name)
    if not getattr(tool, "speakable", False) or _co(getattr(tool, "destructive", False), tool_calls[0].arguments or {}):
        return None
    raw = action.render if hasattr(action, "render") else getattr(action, "content", "")
    text = (raw or "").strip()
    if not text:
        return None
    logger.info("⚡ đọc thẳng kết quả %s (bỏ lượt soạn lời)", name)
    return text


def slow_fallback(registry, task, last_actions):
    """Fallback reply when LLM times out (`_generate` returned None)."""
    actions = list(task.actions) if task is not None else []
    if not actions:
        return SLOW_TEXT, False
    speakable_parts, speakable_names = [], []
    for action in (last_actions or actions):
        if action.is_error:
            continue
        tool = registry.get(action.name) if registry.has(action.name) else None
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
        return SLOW_AFTER_ACTION_TEXT, False
    return SLOW_AFTER_ERROR_TEXT, False


def defer_pending(agent, deferred) -> str:
    """Store a pending destructive confirmation slot and format the spoken prompt."""
    debug_tool = getattr(agent.registry, "debug_event", None)
    if debug_tool is not None:
        debug_tool(
            f"Model yêu cầu {deferred['name']} — đang chờ người dùng duyệt",
            {"name": deferred["name"], "arguments": deferred.get("arguments") or {}, "phrase": deferred.get("phrase")},
            level="WARNING",
        )
    agent._ghi_nhan_tool(deferred["name"])
    now = time.monotonic()
    deferred["_camera_gesture_ready_at"] = now
    deferred["_asked_at"] = now
    agent.pending = deferred
    shown = agent._show_pending(deferred.get("preview"))
    look = " Xin vui lòng kiểm tra bản nháp trên màn hình giúp tôi ạ." if shown else ""
    why = {"unsure": "Tôi chưa chắc đã nghe đúng. ", "late": "Tôi xử lý hơi lâu nên xin phép hỏi lại cho chắc chắn. "}.get(
        deferred.get("voice"), ""
    )
    return (
        f"{why}Cậu chủ có chắc chắn muốn {deferred['phrase']} không?{look} "
        "Xin nói 'có' để tôi tiến hành, hoặc 'không' để bỏ qua ạ."
    )


def expire_pending(agent) -> bool:
    """Clear and cancel pending confirmation if older than CONFIRMATION_TTL_S."""
    asked = (agent.pending or {}).get("_asked_at")
    if asked is None or time.monotonic() - asked <= CONFIRMATION_TTL_S:
        return False
    agent.pending = None
    agent._show_pending(None)
    if agent._task is not None:
        agent._task.cancel("confirmation_expired")
    agent._chot_luot("bo_giua_chung", "loi_hoi_het_han")
    return True


def resolve_pending(agent, user_text, reply_cls):
    """Resolve active voice confirmation slot; returns AgentReply or None if superseded."""
    decision = match_confirmation(user_text)
    if agent._expire_pending():
        if decision is None:
            return None
        agent._remember(user_text, EXPIRED_TEXT)
        return reply_cls(text=EXPIRED_TEXT, emotion="neutral")
    if decision is None:
        agent.pending = None
        agent._show_pending(None)
        if agent._task is not None:
            agent._task.cancel("superseded_by_new_request")
        agent._chot_luot("bo_giua_chung", "nguoi_dung_noi_sang_chuyen_khac")
        return None

    act = agent.pending
    agent.pending = None
    agent._show_pending(None)
    task = agent._task
    if decision == "no":
        text = agent._decline(act["name"], "Được, tôi không làm nữa.")
        agent._remember(user_text, text)
        return reply_cls(text=text, emotion="neutral", task=task)

    result = agent._run_tool_direct(
        act["name"], act["arguments"],
        tainted=act.get("tainted", agent.is_context_tainted()),
    )
    agent._remember(user_text, result)
    return reply_cls(text=result, emotion="happy", task=task)
