from __future__ import annotations
import os
from typing import Any, Optional

from .base import (
    GenerationResult,
    ModelBackend,
    ModelInfo,
    normalize_tool_calls,
    sanitize_openai_messages,
)

try:
    from openai import AsyncOpenAI
except ImportError:
    AsyncOpenAI = None


class OpenAIBackend(ModelBackend):
    """
    Works for real OpenAI models, and for anything that speaks the
    OpenAI-compatible API -- which includes Ollama (base_url
    http://localhost:11434/v1) and many local inference servers.
    This is the easy path if you'd rather manage local models through
    Ollama instead of raw llama-cpp-python.
    """

    def __init__(
        self,
        info: ModelInfo,
        model_id: str,
        api_key_env: str = "OPENAI_API_KEY",
        base_url: Optional[str] = None,
    ):
        super().__init__(info)
        self.model_id = model_id
        self.api_key_env = api_key_env
        self.base_url = base_url
        self._client = None

    async def warmup(self) -> None:
        if self._client is not None:
            return
        if AsyncOpenAI is None:
            raise RuntimeError("Run: pip install openai")
        api_key = os.environ.get(self.api_key_env, "not-needed-for-local")
        self._client = AsyncOpenAI(api_key=api_key, base_url=self.base_url)

    async def generate_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        max_tokens: int = 1536,
        temperature: float = 0.2,
        tool_choice: Any = "auto",
        **_kw,
    ) -> GenerationResult:
        try:
            await self.warmup()
            req_kw: dict[str, Any] = {
                "model": self.model_id,
                "messages": sanitize_openai_messages(messages),
                "max_tokens": max_tokens,
                "temperature": temperature,
            }
            if tools:
                req_kw["tools"] = tools
                req_kw["tool_choice"] = tool_choice or "auto"
            resp = await self._client.chat.completions.create(**req_kw)
            choice = resp.choices[0] if getattr(resp, "choices", None) else None
            msg = getattr(choice, "message", None) if choice is not None else None
            raw_content = getattr(msg, "content", None) if msg is not None else None
            text = str(raw_content) if raw_content is not None else ""
            finish_reason = str(getattr(choice, "finish_reason", "") or "")
            tool_calls = normalize_tool_calls(getattr(msg, "tool_calls", None))
            if not text.strip() and not tool_calls:
                return GenerationResult(
                    model=self.info.name,
                    text="",
                    finish_reason=finish_reason,
                    error="empty response from openai backend",
                )
            return GenerationResult(
                model=self.info.name,
                text=text,
                tool_calls=tool_calls,
                finish_reason=finish_reason,
            )
        except Exception as e:
            return GenerationResult(model=self.info.name, text="", error=str(e))

    async def generate(
        self,
        prompt: str,
        system: Optional[str] = None,
        max_tokens: int = 1536,
        temperature: float = 0.7,
        history: Optional[list] = None,
        grammar=None,  # GBNF is local-only; remote backends ignore it (they have native JSON modes)
        **kw,
    ) -> GenerationResult:
        messages = kw.get("messages")
        if messages is None:
            messages = []
            if system:
                messages.append({"role": "system", "content": system})
            messages.extend(history or [])
            messages.append({"role": "user", "content": prompt})
        return await self.generate_with_tools(
            messages,
            kw.get("tools") or [],
            max_tokens=max_tokens,
            temperature=temperature,
            tool_choice=kw.get("tool_choice", "auto"),
        )
