"""
Interface LLM trung lập (provider-agnostic) + hiện thực cho LLM

Kiểu trung lập:
  ToolCall      : một lời gọi tool do LLM sinh ra (id, tên, tham số)
  ToolResult    : kết quả thực thi tool, gửi ngược lại LLM
  Message        : một lượt hội thoại (user/assistant) ở dạng trung lập
  AssistantTurn : phản hồi của LLM cho một lượt (text + các tool cần gọi)
"""

import json
from dataclasses import dataclass, field
from typing import Any, List, Protocol, runtime_checkable

from llm.thinking import GenerateOptions, attempt_timeout, claude_thinking_params
from utils.config import config
from utils.logger import get_logger

logger = get_logger(__name__)


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict
    # Gemini 3.x gắn 'thoughtSignature' vào functionCall và BẮT BUỘC echo lại ở lượt sau;
    # provider khác (Claude/Ollama) bỏ qua trường này. Mặc định None -> không ảnh hưởng.
    thought_signature: str = None


@dataclass
class ToolResult:
    tool_call_id: str
    content: str
    is_error: bool = False
    name: str = ""      # tên tool — cần cho Ollama khi gửi kết quả về


@dataclass
class Message:
    role: str                                    # "user" | "assistant"
    text: str = ""
    tool_calls: List[ToolCall] = field(default_factory=list)     # assistant
    tool_results: List[ToolResult] = field(default_factory=list)  # user (kết quả tool)
    tainted: bool = False
    source_trust: str = "user"
    provider_state: Any = None                   # ephemeral opaque blocks (never persisted)


@dataclass
class AssistantTurn:
    text: str = ""
    tool_calls: List[ToolCall] = field(default_factory=list)
    thinking: str = ""                           # isolated for Debug Panel only, never TTS
    provider_state: Any = None                   # ephemeral opaque blocks for in-turn echo

    @property
    def wants_tools(self) -> bool:
        return bool(self.tool_calls)


@runtime_checkable
class LLMClient(Protocol):
    """Hợp đồng mà Agent dựa vào. Mọi nhà cung cấp phải hiện thực generate()."""

    def generate(self, *, system: str, messages: List[Message],
                 tools: List[dict]) -> AssistantTurn:
        ...


class ClaudeClient:
    """Hiện thực LLMClient bằng Anthropic Python SDK (Claude tool-calling)."""

    def __init__(self, model: str = "claude-opus-4-8", max_tokens: int = 1024,
                 api_key: str = None, timeout=None, max_retries=None):
        # Import trong hàm để môi trường không cài 'anthropic' vẫn nạp được module.
        import anthropic
        self._anthropic = anthropic
        options = {"api_key": api_key} if api_key else {}
        if timeout is not None:
            options["timeout"] = timeout
        if max_retries is not None:
            options["max_retries"] = max_retries
        self.client = anthropic.Anthropic(**options)
        self.model = model
        self.max_tokens = max_tokens
        self.timeout = timeout

    # --- dịch Message trung lập -> định dạng Anthropic ---
    @staticmethod
    def _to_anthropic_messages(messages: List[Message]) -> List[dict]:
        out = []
        for m in messages:
            if m.role == "assistant":
                content = []
                if isinstance(m.provider_state, list):
                    content.extend(m.provider_state)
                if m.text:
                    content.append({"type": "text", "text": m.text})
                for tc in m.tool_calls:
                    content.append({
                        "type": "tool_use", "id": tc.id,
                        "name": tc.name, "input": tc.arguments,
                    })
                out.append({"role": "assistant", "content": content})
            else:  # user
                if m.tool_results:
                    content = [{
                        "type": "tool_result",
                        "tool_use_id": r.tool_call_id,
                        "content": r.content,
                        "is_error": r.is_error,
                    } for r in m.tool_results]
                    out.append({"role": "user", "content": content})
                else:
                    out.append({"role": "user", "content": m.text})
        return out

    def generate(self, *, system: str, messages: List[Message],
                 tools: List[dict], options: GenerateOptions = None) -> AssistantTurn:
        max_tokens = options.max_tokens if (options and options.max_tokens) else self.max_tokens
        req = {
            "model": self.model,
            "max_tokens": max_tokens,
            "system": system,
            "tools": tools,
            "messages": self._to_anthropic_messages(messages),
        }
        if options is not None:
            think_kw, safe_max = claude_thinking_params(self.model, options.reasoning_effort, max_tokens)
            req["max_tokens"] = safe_max
            if think_kw:
                budget = (think_kw.get("thinking") or {}).get("budget_tokens")
                assert budget is None or req["max_tokens"] > budget
                assert req.get("temperature", 1) == 1 and "tool_choice" not in req
                req.update(think_kw)
            per_req_timeout = attempt_timeout(self.timeout or 30.0, options)
            if per_req_timeout is None:
                raise TimeoutError("Claude deadline exhausted")
            req["timeout"] = per_req_timeout
        else:
            req["timeout"] = self.timeout if self.timeout is not None else 30.0
        resp = self.client.messages.create(**req)
        text_parts, thinking_parts, opaque_blocks, tool_calls = [], [], [], []
        for block in resp.content:
            btype = getattr(block, "type", "")
            if btype == "thinking":
                text_val = getattr(block, "thinking", "") or ""
                if text_val:
                    thinking_parts.append(text_val)
                item = {"type": "thinking", "thinking": text_val}
                sig = getattr(block, "signature", None)
                if sig is not None:
                    item["signature"] = sig
                opaque_blocks.append(item)
            elif btype == "redacted_thinking":
                opaque_blocks.append({"type": "redacted_thinking", "data": getattr(block, "data", "")})
            elif btype == "text":
                text_parts.append(block.text)
            elif btype == "tool_use":
                tool_calls.append(ToolCall(id=block.id, name=block.name,
                                           arguments=dict(block.input)))
        return AssistantTurn(
            text="".join(text_parts),
            tool_calls=tool_calls,
            thinking="\n".join(thinking_parts),
            provider_state=opaque_blocks or None,
        )


class OllamaLLMClient:
    """Hiện thực LLMClient bằng LLM local qua Ollama (/api/chat, tool-calling).

    Model phải hỗ trợ tool-calling (llama3.1, qwen2.5, mistral-nemo...). Dùng
    HTTP trực tiếp (requests) để không thêm dependency mới. `http_post` cho phép
    tiêm hàm POST giả khi test.
    """

    def __init__(self, model: str, base_url: str, http_post=None, timeout: int = 120):
        self.model = model
        self.api_url = base_url.rstrip("/") + "/api/chat"
        self.timeout = timeout
        self._http_post = http_post  # để test không cần requests/mạng

    def _post(self, payload: dict, *, stream: bool = False):
        if self._http_post is not None:
            return self._http_post(self.api_url, payload)
        import requests
        return requests.post(self.api_url, json=payload, timeout=self.timeout, stream=stream)

    @staticmethod
    def _to_ollama_tools(tools: List[dict]) -> List[dict]:
        # tools ở định dạng {name, description, input_schema} -> function-calling Ollama
        return [{
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("input_schema", {"type": "object", "properties": {}}),
            },
        } for t in tools]

    @staticmethod
    def _to_ollama_messages(system: str, messages: List[Message]) -> List[dict]:
        out = [{"role": "system", "content": system}] if system else []
        for m in messages:
            if m.role == "assistant":
                msg = {"role": "assistant", "content": m.text or ""}
                if m.tool_calls:
                    msg["tool_calls"] = [{
                        "function": {"name": tc.name, "arguments": tc.arguments},
                    } for tc in m.tool_calls]
                out.append(msg)
            elif m.tool_results:
                for r in m.tool_results:
                    out.append({"role": "tool", "tool_name": r.name, "content": r.content})
            else:
                out.append({"role": "user", "content": m.text})
        return out

    def generate(self, *, system: str, messages: List[Message],
                 tools: List[dict], stream: bool = False, on_response=None) -> AssistantTurn:
        payload = {
            "model": self.model,
            "messages": self._to_ollama_messages(system, messages),
            "tools": self._to_ollama_tools(tools),
            "stream": bool(stream),
        }
        resp = self._post(payload, stream=bool(stream))
        if on_response is not None:
            on_response(resp)
        try:
            status = getattr(resp, "status_code", 200)
            if status >= 400:
                try:
                    err_data = resp.json()
                except Exception:
                    err_data = None
                reason = err_data.get("error") if isinstance(err_data, dict) else None
                raise RuntimeError(f"Ollama lỗi {status}: {reason or 'phản hồi không hợp lệ'}")
            if stream and callable(getattr(resp, "iter_lines", None)):
                content_parts, raw_calls = [], []
                for line in resp.iter_lines(decode_unicode=True):
                    if not line:
                        continue
                    chunk = json.loads(line)
                    if isinstance(chunk, dict) and chunk.get("error"):
                        raise RuntimeError(f"Ollama lỗi {status}: {chunk.get('error')}")
                    msg = (chunk.get("message") or {}) if isinstance(chunk, dict) else {}
                    if msg.get("content"):
                        content_parts.append(msg["content"])
                    if msg.get("tool_calls"):
                        raw_calls.extend(msg["tool_calls"])
                text_out = "".join(content_parts)
            else:
                try:
                    data = resp.json()
                except ValueError:
                    data = None
                if not isinstance(data, dict) or data.get("error") or not isinstance(data.get("message"), dict):
                    reason = data.get("error") if isinstance(data, dict) else None
                    raise RuntimeError(f"Ollama lỗi {status}: {reason or 'phản hồi không hợp lệ'}")
                msg = data["message"]
                text_out = msg.get("content", "") or ""
                raw_calls = msg.get("tool_calls") or []
            tool_calls = []
            for i, tc in enumerate(raw_calls):
                fn = tc.get("function", {})
                args = fn.get("arguments") or {}
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {}
                tool_calls.append(ToolCall(id=f"call_{i}", name=fn.get("name", ""), arguments=args))
            return AssistantTurn(text=text_out, tool_calls=tool_calls)
        finally:
            if stream and callable(getattr(resp, "close", None)):
                try:
                    resp.close()
                except Exception:
                    pass


def _build_default_llm_client() -> LLMClient:
    """Tạo LLM client theo config.LLM_PROVIDER (mặc định 'ollama' — local)."""
    provider = (config.LLM_PROVIDER or "ollama").lower()

    if provider == "ollama":
        return OllamaLLMClient(model=config.OLLAMA_MODEL, base_url=config.OLLAMA_URL,
                               timeout=config.LLM_TIMEOUT)

    if provider == "claude":
        try:
            return ClaudeClient(model=config.LLM_MODEL, max_tokens=config.LLM_MAX_TOKENS)
        except ImportError as e:
            raise RuntimeError("Chưa cài SDK 'anthropic'. Chạy: pip install anthropic") from e

    if provider == "gemini":
        from llm.gemini import build_rotating_gemini
        return build_rotating_gemini(config)

    if provider == "openrouter":
        from llm.openrouter import build_openrouter_client
        return build_openrouter_client(config)

    raise RuntimeError(f"LLM_PROVIDER không hỗ trợ: {provider} "
                       "(dùng 'ollama', 'claude', 'gemini' hoặc 'openrouter')")


def build_default_llm_client() -> LLMClient:
    from utils.telemetry import get_session, traced_llm
    client = _build_default_llm_client()
    return traced_llm(client) if get_session() is not None else client


def build_camera_welcome_client(settings):
    """Dựng client đơn model cho câu chào camera (không rotation/retry)."""
    provider = (settings.LLM_PROVIDER or "ollama").strip().lower()
    model = (settings.CAMERA_WELCOME_LLM_MODEL or "").strip()
    tokens = max(128, min(512, settings.CAMERA_WELCOME_LLM_MAX_TOKENS))
    timeout = max(0.5, min(10.0, settings.CAMERA_WELCOME_LLM_TIMEOUT_SECONDS))
    if provider == "gemini":
        from llm.gemini import GeminiModelClient, parse_model_specs
        if not settings.GEMINI_API_KEY:
            raise ValueError("missing_api_key")
        if not model:
            specs = parse_model_specs(settings.GEMINI_MODELS)
            if not specs:
                raise ValueError("missing_model")
            model = specs[0][0]

        def post(url, payload):
            import requests
            return requests.post(
                url, json=payload, timeout=timeout, allow_redirects=False,
                headers={"x-goog-api-key": settings.GEMINI_API_KEY,
                         "Content-Type": "application/json"})

        return GeminiModelClient(model, settings.GEMINI_API_KEY, http_post=post,
                                 timeout=timeout, max_tokens=tokens, log_usage=False)
    if provider == "claude":
        return ClaudeClient(model=model or settings.LLM_MODEL, max_tokens=tokens,
                            timeout=timeout, max_retries=0)
    if provider == "ollama":
        def post(url, payload):
            import requests
            payload = dict(payload, options={"num_predict": tokens})
            response = requests.post(url, json=payload, timeout=timeout, allow_redirects=False)
            response.raise_for_status()
            return response

        return OllamaLLMClient(model=model or settings.OLLAMA_MODEL,
                               base_url=settings.OLLAMA_URL, http_post=post, timeout=timeout)
    raise ValueError("unsupported_provider")
