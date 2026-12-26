"""
LLM provider Gemini + XOAY VÒNG MODEL cho free tier.
"""

import json
import re
import threading
import time
from collections import deque

from llm.client import AssistantTurn, Message, ToolCall
from llm.thinking import (
    attempt_timeout,
    gemini_thinking_config,
    retry_options_after_max_tokens,
)
from utils.logger import get_logger

logger = get_logger(__name__)

_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"
# JSON Schema -> kiểu Schema của Gemini (enum viết HOA).
_TYPE_MAP = {"string": "STRING", "integer": "INTEGER", "number": "NUMBER",
             "boolean": "BOOLEAN", "object": "OBJECT", "array": "ARRAY", "null": "NULL"}


class GeminiRateLimit(Exception):
    """Model bị 429. scope='rpm' (tạm) | 'rpd' (hết ngày)."""
    def __init__(self, scope):
        super().__init__(f"Gemini rate limit ({scope})")
        self.scope = scope


class RateTracker:
    """Đếm lượt gọi để biết model còn khả dụng không. rpm/rpd <= 0 = không giới hạn."""

    def __init__(self, rpm, rpd):
        self.rpm = rpm
        self.rpd = rpd
        self._lock = threading.RLock()
        self._calls = deque()          # mốc thời gian các lượt gần đây (cho RPM)
        self._date = None              # ngày (chuỗi) của bộ đếm RPD hiện tại
        self._day = 0                  # số lượt trong ngày
        self._rpm_until = 0.0          # bị chặn RPM tới thời điểm này (phản ứng 429)
        self._rpd_blocked_date = None  # bị chặn RPD cho ngày này (phản ứng 429)

    @staticmethod
    def _today(now):
        return time.strftime("%Y-%m-%d", time.localtime(now))

    def _sync_day(self, now):
        today = self._today(now)
        if self._date != today:        # sang ngày mới -> reset bộ đếm ngày
            self._date, self._day = today, 0
        return today

    def available(self, now):
        with self._lock:
            while self._calls and now - self._calls[0] >= 60:   # bỏ lượt cũ hơn 60s
                self._calls.popleft()
            today = self._sync_day(now)
            if self._rpd_blocked_date == today:
                return False
            if now < self._rpm_until:
                return False
            rpm_ok = self.rpm <= 0 or len(self._calls) < self.rpm
            rpd_ok = self.rpd <= 0 or self._day < self.rpd
            return rpm_ok and rpd_ok

    def record(self, now):
        with self._lock:
            self._sync_day(now)
            self._calls.append(now)
            self._day += 1

    def block_rpm(self, now):
        with self._lock:
            self._rpm_until = now + 60

    def block_error(self, now, seconds=60.0):
        if seconds and seconds > 0:
            with self._lock:
                self._rpm_until = max(self._rpm_until, now + float(seconds))

    def block_rpd(self, now):
        with self._lock:
            self._rpd_blocked_date = self._today(now)


# Trường Gemini function-declaration hiểu. CHỈ giữ các trường này -> tự bỏ
# additionalProperties/title/default/$defs/$schema... (schema MCP/pydantic có nhưng Gemini
# trả 400 "Unknown name 'additionalProperties'").
_GEMINI_SCHEMA_KEYS = {"type", "description", "properties", "items", "required",
                       "enum", "format", "nullable"}


def _convert_schema(node):
    """Chuyển JSON Schema -> Schema Gemini (đệ quy, viết HOA 'type'). Lọc bỏ trường lạ."""
    if not isinstance(node, dict):
        return node
    out = {}
    for k, v in node.items():
        if k not in _GEMINI_SCHEMA_KEYS:
            continue                                   # bỏ trường Gemini không chấp nhận
        if k == "type" and isinstance(v, str):
            out["type"] = _TYPE_MAP.get(v.lower(), v.upper())
        elif k == "properties" and isinstance(v, dict):
            out["properties"] = {pk: _convert_schema(pv) for pk, pv in v.items()}
        elif k == "items":
            out["items"] = _convert_schema(v)
        else:
            out[k] = v
    return out


def to_gemini_tools(tools):
    """specs tool ({name,description,input_schema}) -> function_declarations của Gemini.

    Tool không có 'properties' (vd chụp màn hình) -> khai báo KHÔNG parameters (no-arg).
    """
    if not tools:
        return None
    decls = []
    for t in tools:
        decl = {"name": t["name"], "description": t.get("description", "")}
        props = (t.get("input_schema") or {}).get("properties") or {}
        if props:
            decl["parameters"] = _convert_schema(t["input_schema"])
        decls.append(decl)
    return [{"function_declarations": decls}]


def to_gemini_contents(messages):
    """Message trung lập -> 'contents' Gemini (role: user|model; tool = functionCall/Response)."""
    contents = []
    for m in messages:
        if m.role == "assistant":
            parts = []
            if m.text:
                parts.append({"text": m.text})
            for tc in m.tool_calls:
                part = {"functionCall": {"name": tc.name, "args": tc.arguments or {}}}
                if getattr(tc, "thought_signature", None):
                    part["thoughtSignature"] = tc.thought_signature   # Gemini 3.x bắt buộc
                parts.append(part)
            contents.append({"role": "model", "parts": parts or [{"text": ""}]})
        elif m.tool_results:
            parts = [{"functionResponse": {"name": r.name, "response": {"result": r.content}}}
                     for r in m.tool_results]
            contents.append({"role": "user", "parts": parts})
        else:
            contents.append({"role": "user", "parts": [{"text": m.text}]})
    return contents


class GeminiModelClient:
    """Gọi generateContent cho MỘT model Gemini. Ném GeminiRateLimit khi 429."""

    def __init__(self, model, api_key, http_post=None, timeout=60, max_tokens=1024,
                 log_usage=True):
        self.model = model
        self.api_key = api_key
        self.url = f"{_BASE_URL}/{model}:generateContent"
        self.timeout = timeout
        self.max_tokens = max_tokens
        self._http_post = http_post
        self.log_usage = log_usage

    def _post(self, payload, timeout=None):
        if self._http_post is not None:
            return self._http_post(self.url, payload)
        import requests
        return requests.post(self.url, json=payload,
                             timeout=self.timeout if timeout is None else timeout,
                             headers={"x-goog-api-key": self.api_key,
                                      "Content-Type": "application/json"})

    def _call_once(self, *, system, messages, tools, options=None):
        req_timeout = attempt_timeout(self.timeout, options)
        if req_timeout is None:
            raise TimeoutError("Gemini deadline exhausted")
        max_out = options.max_tokens if (options and options.max_tokens) else self.max_tokens
        gen_cfg = {"maxOutputTokens": max_out}
        if options is not None:
            tcfg = gemini_thinking_config(self.model, options.reasoning_effort)
            if tcfg is not None:
                gen_cfg["thinkingConfig"] = tcfg
        payload = {"contents": to_gemini_contents(messages), "generationConfig": gen_cfg}
        if system:
            payload["system_instruction"] = {"parts": [{"text": system}]}
        gtools = to_gemini_tools(tools)
        if gtools:
            payload["tools"] = gtools

        resp = self._post(payload, timeout=req_timeout)
        status = getattr(resp, "status_code", 200)
        try:
            data = resp.json()
        except Exception:
            data = {}

        if status == 429:
            body = json.dumps(data)
            scope = "rpd" if re.search(r"per\s*day|daily|PerDay", body, re.I) else "rpm"
            raise GeminiRateLimit(scope)
        if status >= 400:
            raise RuntimeError(f"Gemini lỗi {status}: {json.dumps(data)[:200]}")

        if self.log_usage:
            _log_cache_usage(self.model, data.get("usageMetadata") or {})

        candidates = data.get("candidates") or []
        if not candidates:
            return AssistantTurn(text="", tool_calls=[]), "", max_out
        cand = candidates[0]
        finish_reason = str(cand.get("finishReason") or "").upper()
        parts = (cand.get("content") or {}).get("parts") or []
        text_parts, thinking_parts, tool_calls = [], [], []
        for i, p in enumerate(parts):
            if p.get("thought") is True:
                if "text" in p and p["text"]:
                    thinking_parts.append(p["text"])
            elif "text" in p:
                text_parts.append(p["text"])
            elif "functionCall" in p:
                fc = p["functionCall"]
                tool_calls.append(ToolCall(id=f"call_{i}", name=fc.get("name", ""),
                                           arguments=dict(fc.get("args") or {}),
                                           thought_signature=p.get("thoughtSignature")))
        turn = AssistantTurn(
            text="".join(text_parts),
            tool_calls=tool_calls,
            thinking="\n".join(thinking_parts),
        )
        return turn, finish_reason, max_out

    def generate(self, *, system, messages, tools, options=None):
        turn, finish_reason, max_out = self._call_once(
            system=system, messages=messages, tools=tools, options=options,
        )
        if finish_reason == "MAX_TOKENS" and not turn.text and not turn.tool_calls:
            retry_opts = retry_options_after_max_tokens(options, max_out)
            if attempt_timeout(self.timeout, retry_opts) is not None:
                turn, finish_reason, _ = self._call_once(
                    system=system, messages=messages, tools=tools, options=retry_opts,
                )
            if finish_reason == "MAX_TOKENS" and not turn.text and not turn.tool_calls:
                raise RuntimeError("Gemini hết ngân sách token suy luận (MAX_TOKENS).")
        return turn


def _log_cache_usage(model, usage):
    """Ghi lại tỉ lệ token ĐƯỢC CACHE mỗi lượt gọi.

    Gemini bật cache NGẦM ĐỊNH sẵn cho model 2.5 trở lên — không phải khai gì, và token
    trúng cache được giảm 90%. Điều kiện: request phải có TIỀN TỐ CHUNG với request trước,
    và phải dài hơn ngưỡng tối thiểu (Gemini 3.x: 4.096 token).

    Đo 2026-08-26: 99,97% payload mỗi lượt của hệ này giống hệt nhau từng byte, và mỗi
    call ~9.618 token — tức đủ điều kiện. Nhưng TRƯỚC ĐÂY KHÔNG AI ĐO, nên không biết
    thực tế có trúng hay không. Dòng log này biến câu hỏi đó thành quan sát được.

    Đáng chú ý cho mọi thay đổi tương lai: thu hẹp payload (vd bật router) có thể đẩy
    request xuống DƯỚI ngưỡng và mất sạch cache — nhỏ hơn chưa chắc rẻ hơn.
    Xem `docs/router_local_classifier_spec.md` §6b.
    """
    tong = usage.get("promptTokenCount")
    if not tong:
        return
    cache = usage.get("cachedContentTokenCount", 0)
    logger.info("llm cache usage", extra={"diagnostic": {
        "event_code": "llm_cache_usage", "model": model, "prompt_tokens": tong,
        "cached_tokens": cache, "cache_hit_percent": round(100 * cache / tong)}})


class RotatingGeminiClient:
    """Hiện thực LLMClient: chọn model khả dụng đầu tiên; xoay khi hết lượt/lỗi."""

    def __init__(self, api_key, model_specs, http_post=None, timeout=60,
                 max_tokens=1024, now=time.time, error_cooldown_s=60.0):
        self._now = now
        self._error_cooldown_s = max(0.0, float(error_cooldown_s))
        self._bg_lock = threading.Lock()
        self._bg_rpm_until = {}
        self._bg_rpd_date = {}
        self._entries = [
            (GeminiModelClient(name, api_key, http_post, timeout, max_tokens),
             RateTracker(rpm, rpd))
            for name, rpm, rpd in model_specs
        ]

    def total_rpd(self) -> int:
        return sum(tracker.rpd for _, tracker in self._entries if tracker.rpd > 0)

    def _bg_blocked(self, model_name: str, now: float) -> bool:
        today = RateTracker._today(now)
        with self._bg_lock:
            if self._bg_rpd_date.get(model_name) == today:
                return True
            return now < self._bg_rpm_until.get(model_name, 0.0)

    def _mark_bg_rate_limit(self, model_name: str, scope: str, now: float) -> None:
        today = RateTracker._today(now)
        with self._bg_lock:
            if scope == "rpd":
                self._bg_rpd_date[model_name] = today
            else:
                self._bg_rpm_until[model_name] = max(self._bg_rpm_until.get(model_name, 0.0), now + 60.0)

    def generate(self, *, system, messages, tools, lane: str = "interactive", options=None):
        now = self._now()
        last_err = None
        is_bg = lane != "interactive"
        for client, tracker in self._entries:
            if not tracker.available(now) or (is_bg and self._bg_blocked(client.model, now)):
                continue
            if options is not None and attempt_timeout(client.timeout, options) is None:
                last_err = TimeoutError("Gemini rotation deadline exhausted")
                break
            try:
                kw = {"system": system, "messages": messages, "tools": tools}
                if options is not None:
                    kw["options"] = options
                turn = client.generate(**kw)
                tracker.record(now)
                logger.info("🔮 Gemini: dùng model %s", client.model)
                return turn
            except GeminiRateLimit as e:
                if is_bg:
                    self._mark_bg_rate_limit(client.model, e.scope, now)
                else:
                    tracker.block_rpd(now) if e.scope == "rpd" else tracker.block_rpm(now)
                logger.warning("Gemini %s hết lượt (%s) — xoay sang model khác.",
                               client.model, e.scope)
                last_err = e
            except Exception as e:   # lỗi khác (5xx/timeout/mạng): tạm cooldown và thử model kế
                if not is_bg and self._error_cooldown_s > 0:
                    tracker.block_error(self._now(), self._error_cooldown_s)
                logger.error("Gemini %s lỗi: %s — tạm bỏ qua %.0fs và thử model khác.",
                             client.model, e, self._error_cooldown_s)
                last_err = e
        raise RuntimeError(f"Tất cả model Gemini đều hết lượt hoặc lỗi (gần nhất: {last_err}).")


def parse_model_specs(spec):
    """'name:rpm:rpd,name:rpm:rpd,...' -> [(name, rpm, rpd)]. rpm/rpd thiếu = 0 (không giới hạn)."""
    out = []
    for part in (spec or "").split(","):
        bits = [b.strip() for b in part.split(":")]
        name = bits[0] if bits else ""
        if not name:
            continue
        rpm = int(bits[1]) if len(bits) > 1 and bits[1] else 0
        rpd = int(bits[2]) if len(bits) > 2 and bits[2] else 0
        out.append((name, rpm, rpd))
    return out


def build_rotating_gemini(config):
    """Dựng RotatingGeminiClient từ config. Ném RuntimeError nếu thiếu key/model."""
    if not config.GEMINI_API_KEY:
        raise RuntimeError("Chưa đặt GEMINI_API_KEY trong src/.env.")
    specs = parse_model_specs(config.GEMINI_MODELS)
    if not specs:
        raise RuntimeError("GEMINI_MODELS trống hoặc không hợp lệ.")
    req_timeout = getattr(config, "GEMINI_REQUEST_TIMEOUT", None)
    timeout = req_timeout if req_timeout and req_timeout > 0 else config.LLM_TIMEOUT
    error_cooldown_s = getattr(config, "GEMINI_ERROR_COOLDOWN_SECONDS", 60.0)
    return RotatingGeminiClient(
        config.GEMINI_API_KEY,
        specs,
        timeout=timeout,
        max_tokens=config.LLM_MAX_TOKENS,
        error_cooldown_s=error_cooldown_s,
    )
