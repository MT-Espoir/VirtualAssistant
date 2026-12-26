"""Hiện thực LLMClient cho OpenRouter (/chat/completions, OpenAI-compatible tool-calling)."""

import json
from typing import List

from llm.client import AssistantTurn, Message, ToolCall


DEFAULT_OPENROUTER_MODEL = "google/gemini-3.5-flash-lite"
DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"


def _extract_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif isinstance(block, str):
                parts.append(block)
        return "".join(parts)
    return ""


class OpenRouterClient:
    """Hiện thực LLMClient qua OpenRouter Chat Completions API (tool-calling)."""

    def __init__(
        self,
        api_key: str,
        model: str = DEFAULT_OPENROUTER_MODEL,
        base_url: str = DEFAULT_OPENROUTER_BASE_URL,
        max_tokens: int = 1024,
        timeout: float = 15.0,
        provider_sort: str = "price",
        http_post=None,
    ):
        self.api_key = api_key
        self.model = model
        self.api_url = base_url.rstrip("/") + "/chat/completions"
        self.max_tokens = max_tokens
        self.timeout = timeout
        self.provider_sort = (provider_sort or "").strip().lower()
        self._http_post = http_post

    def _headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/MT-Espoir/VirtualAssistant",
            "X-Title": "ALICE Virtual Assistant",
        }

    def _post(self, payload: dict):
        if self._http_post is not None:
            return self._http_post(self.api_url, payload, self._headers())
        import requests
        return requests.post(
            self.api_url,
            json=payload,
            headers=self._headers(),
            timeout=self.timeout,
        )

    @staticmethod
    def _to_openai_tools(tools: List[dict]) -> List[dict]:
        return [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "parameters": t.get(
                        "input_schema", {"type": "object", "properties": {}}
                    ),
                },
            }
            for t in tools
        ]

    @staticmethod
    def _to_openai_messages(system: str, messages: List[Message]) -> List[dict]:
        out = [{"role": "system", "content": system}] if system else []
        for m in messages:
            if m.role == "assistant":
                msg = {"role": "assistant", "content": m.text or ""}
                if m.tool_calls:
                    msg["tool_calls"] = [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": json.dumps(
                                    tc.arguments or {}, ensure_ascii=False
                                ),
                            },
                        }
                        for tc in m.tool_calls
                    ]
                out.append(msg)
            elif m.tool_results:
                for r in m.tool_results:
                    out.append(
                        {
                            "role": "tool",
                            "tool_call_id": r.tool_call_id,
                            "content": r.content,
                        }
                    )
            else:
                out.append({"role": "user", "content": m.text})
        return out

    def generate(
        self, *, system: str, messages: List[Message], tools: List[dict]
    ) -> AssistantTurn:
        payload = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "messages": self._to_openai_messages(system, messages),
        }
        if self.provider_sort:
            payload["provider"] = {"sort": self.provider_sort}
        if tools:
            payload["tools"] = self._to_openai_tools(tools)

        resp = self._post(payload)
        status = getattr(resp, "status_code", 200)
        try:
            data = resp.json()
        except ValueError:
            data = None

        err = data.get("error") if isinstance(data, dict) else None
        choices = data.get("choices") if isinstance(data, dict) else None
        if status >= 400 or not isinstance(data, dict) or err or not choices:
            if isinstance(err, dict):
                reason = err.get("message") or str(err)
            else:
                reason = err or "phản hồi không hợp lệ"
            raise RuntimeError(f"OpenRouter lỗi {status}: {reason}")

        msg = (choices[0] or {}).get("message") or {}
        text = _extract_text(msg.get("content"))

        tool_calls = []
        for i, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments")
            if isinstance(raw_args, dict):
                args = raw_args
            elif isinstance(raw_args, str) and raw_args.strip():
                try:
                    parsed = json.loads(raw_args)
                    args = parsed if isinstance(parsed, dict) else {}
                except ValueError:
                    args = {}
            else:
                args = {}

            tool_calls.append(
                ToolCall(
                    id=tc.get("id") or f"call_{i}",
                    name=fn.get("name", ""),
                    arguments=args,
                )
            )

        return AssistantTurn(text=text, tool_calls=tool_calls)


def build_openrouter_client(cfg) -> OpenRouterClient:
    """Dựng OpenRouterClient từ config. Ném RuntimeError nếu thiếu OPENROUTER_API_KEY."""
    api_key = (getattr(cfg, "OPENROUTER_API_KEY", "") or "").strip()
    if not api_key:
        raise RuntimeError("Chưa đặt OPENROUTER_API_KEY trong src/.env.")

    model = (
        getattr(cfg, "OPENROUTER_MODEL", "")
        or getattr(cfg, "DEMO_MODEL", "")
        or DEFAULT_OPENROUTER_MODEL
    ).strip()
    base_url = (
        getattr(cfg, "OPENROUTER_BASE_URL", "") or DEFAULT_OPENROUTER_BASE_URL
    ).strip()
    max_tokens = getattr(cfg, "LLM_MAX_TOKENS", 1024)
    timeout = getattr(cfg, "OPENROUTER_REQUEST_TIMEOUT", 15.0)
    provider_sort = getattr(cfg, "OPENROUTER_PROVIDER_SORT", "price")
    return OpenRouterClient(
        api_key=api_key,
        model=model,
        base_url=base_url,
        max_tokens=max_tokens,
        timeout=timeout,
        provider_sort=provider_sort,
    )
