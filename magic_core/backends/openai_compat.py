"""OpenAI-compatible cloud backend for Magic's cloud coding heads (venice-coder).

Zero VRAM. The key and model id are read from provider_keys on EVERY call, so
saving/clearing a key in Settings takes effect without restarting
magic.service. Every outbound message is passed through
provider_keys.redact_outbound_secrets() before the HTTP request is built.
Never raises from generate(); generate_stream() raises only if nothing was
yielded (the ModelBackend contract).
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable, Optional

from .base import (
    GenerationResult,
    ModelBackend,
    ModelInfo,
    normalize_tool_calls,
    sanitize_openai_messages,
)

DEFAULT_TIMEOUT_S = 120.0


class OpenAICompatBackend(ModelBackend):
    def __init__(self, info: ModelInfo, provider: str, *, root: Optional[str | Path] = None,
                 timeout_s: float = DEFAULT_TIMEOUT_S,
                 client_factory: Optional[Callable[..., Any]] = None):
        super().__init__(info)
        self.provider = provider
        self.root = root
        self.timeout_s = float(timeout_s)
        self._client_factory = client_factory      # tests inject a fake httpx.AsyncClient
        self.last_balance_usd: Optional[float] = None
        self.last_usage: dict = {}

    # -- availability --------------------------------------------------------
    def is_available(self) -> bool:
        from .. import provider_keys
        return provider_keys.is_configured(self.provider, root=self.root)

    @property
    def model_id(self) -> str:
        from .. import provider_keys
        return provider_keys.get_provider_model(self.provider, root=self.root)

    async def warmup(self) -> None:
        return None

    async def close(self) -> None:
        return None

    # -- request building ------------------------------------------------------
    def _messages(self, prompt: str, system: Optional[str], history: Optional[list],
                  grammar) -> list[dict]:
        from .. import provider_keys

        def red(t: str) -> str:
            return provider_keys.redact_outbound_secrets(str(t or ""), root=self.root)

        sys_text = system or ""
        if isinstance(grammar, dict):
            # GBNF/JSON-schema grammars are local-only; ask for the shape instead.
            sys_text = (sys_text + "\n\n" if sys_text else "") + (
                "Respond with ONLY a JSON object matching this JSON schema, no prose:\n"
                + json.dumps(grammar))
        msgs: list[dict] = []
        if sys_text:
            msgs.append({"role": "system", "content": red(sys_text)})
        for m in (history or []):
            r = m.get("role", "user")
            msgs.append({"role": r if r in ("user", "assistant", "system") else "user",
                         "content": red(m.get("content", ""))})
        msgs.append({"role": "user", "content": red(prompt)})
        return msgs

    def _request(self, prompt, system, max_tokens, temperature, history, grammar, stream,
                 *, messages_override: Optional[list[dict]] = None,
                 tools: Optional[list[dict]] = None,
                 tool_choice: Any = "auto"):
        from .. import provider_keys
        p = provider_keys.provider(self.provider)
        key = provider_keys.get_provider_key(self.provider, root=self.root)
        base_url = p.base_url.rstrip("/")
        is_loopback = base_url.startswith(("http://127.0.0.1", "http://localhost"))
        if not key and not is_loopback:
            raise RuntimeError(f"no {p.label} key configured")
        url = base_url + "/chat/completions"
        if not url.startswith("https://") and not is_loopback:
            raise RuntimeError("refusing a non-HTTPS provider URL")
        if messages_override is not None:
            def _red_msg(m: dict) -> dict:
                item = dict(m)
                if isinstance(item.get("content"), str):
                    item["content"] = provider_keys.redact_outbound_secrets(item["content"], root=self.root)
                return item
            req_msgs = [_red_msg(m) for m in sanitize_openai_messages(messages_override)]
        else:
            req_msgs = self._messages(prompt, system, history, grammar)
        body: dict[str, Any] = {
            "model": self.model_id,
            "messages": req_msgs,
            "max_tokens": int(max_tokens),
            "temperature": float(0.7 if temperature is None else temperature),
            "stream": bool(stream),
        }
        if tools:
            body["tools"] = tools
            body["tool_choice"] = tool_choice or "auto"
        if p.name == "venice":
            # Coding head: no Venice persona system prompt layered on top of ours.
            body["venice_parameters"] = {"include_venice_system_prompt": False}
        headers = {"Content-Type": "application/json",
                   "Accept": "text/event-stream" if stream else "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return url, headers, body, p, key

    def _client(self):
        if self._client_factory is not None:
            return self._client_factory(timeout=self.timeout_s)
        import httpx
        return httpx.AsyncClient(timeout=self.timeout_s, follow_redirects=False)

    def _error_text(self, status: int, payload: Any, key: str) -> str:
        from .. import provider_keys
        msg = ""
        if isinstance(payload, dict):
            err = payload.get("error")
            msg = str(err.get("message") if isinstance(err, dict) else (err or payload.get("message") or ""))
        hint = {401: "key rejected", 402: "insufficient balance", 429: "rate limited"}.get(status, "")
        text = f"{self.info.name}: HTTP {status}" + (f" ({hint})" if hint else "") + (f": {msg[:200]}" if msg else "")
        return provider_keys.redact_outbound_secrets(text, root=self.root, extra=[key])

    def _note_balance(self, headers, p) -> None:
        try:
            raw = headers.get(p.balance_header)
            if raw is not None:
                self.last_balance_usd = float(raw)
        except Exception:
            pass

    # -- generation ------------------------------------------------------------
    async def _post_completion(self, url: str, headers: dict, body: dict, p, key: str) -> GenerationResult:
        t0 = time.perf_counter()
        async with self._client() as client:
            resp = await client.post(url, headers=headers, json=body)
        self._note_balance(getattr(resp, "headers", {}), p)
        try:
            payload = resp.json()
        except Exception:
            payload = None
        status = int(resp.status_code)
        if status >= 400:
            return GenerationResult(model=self.info.name, text="",
                                    error=self._error_text(status, payload, key))
        choice = ((payload or {}).get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        raw_content = msg.get("content")
        text = str(raw_content) if raw_content is not None else ""
        finish_reason = str(choice.get("finish_reason") or "")
        tool_calls = normalize_tool_calls(msg.get("tool_calls"))
        usage = (payload or {}).get("usage") or {}
        self.last_usage = dict(usage) if isinstance(usage, dict) else {}
        meta = {"usage": self.last_usage, "provider": p.name, "cloud": True,
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1)}
        if self.last_balance_usd is not None:
            meta["balance_usd"] = self.last_balance_usd
        if not text.strip() and not tool_calls:
            return GenerationResult(model=self.info.name, text="", meta=meta,
                                    finish_reason=finish_reason,
                                    error=f"{self.info.name}: empty response")
        return GenerationResult(
            model=self.info.name,
            text=text,
            meta=meta,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
        )

    async def generate(self, prompt: str, system: Optional[str] = None, max_tokens: int = 1536,
                       temperature: float = 0.7, history: Optional[list] = None,
                       grammar=None, **kw) -> GenerationResult:
        key = ""
        try:
            url, headers, body, p, key = self._request(
                prompt, system, max_tokens, temperature,
                history, grammar, stream=False,
                messages_override=kw.get("messages"),
                tools=kw.get("tools"),
                tool_choice=kw.get("tool_choice", "auto"),
            )
            return await self._post_completion(url, headers, body, p, key)
        except Exception as e:
            from .. import provider_keys
            return GenerationResult(model=self.info.name, text="", error=provider_keys.redact_outbound_secrets(
                f"{self.info.name}: {type(e).__name__}: {e}", root=self.root, extra=[key] if key else None))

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
        key = ""
        try:
            url, headers, body, p, key = self._request(
                "", None, max_tokens, temperature, None, None, stream=False,
                messages_override=messages,
                tools=tools,
                tool_choice=tool_choice,
            )
            return await self._post_completion(url, headers, body, p, key)
        except Exception as e:
            from .. import provider_keys
            return GenerationResult(model=self.info.name, text="", error=provider_keys.redact_outbound_secrets(
                f"{self.info.name}: {type(e).__name__}: {e}", root=self.root, extra=[key] if key else None))

    async def generate_stream(self, prompt: str, system: Optional[str] = None, max_tokens: int = 1536,
                              temperature: float = 0.7, history: Optional[list] = None,
                              grammar=None, **_kw):
        url, headers, body, p, key = self._request(prompt, system, max_tokens, temperature,
                                                   history, grammar, stream=True)
        yielded = False
        try:
            async with self._client() as client:
                async with client.stream("POST", url, headers=headers, json=body) as resp:
                    self._note_balance(getattr(resp, "headers", {}), p)
                    if int(resp.status_code) >= 400:
                        raw = await resp.aread()
                        try:
                            payload = json.loads(raw)
                        except Exception:
                            payload = None
                        raise RuntimeError(self._error_text(int(resp.status_code), payload, key))
                    async for line in resp.aiter_lines():
                        line = (line or "").strip()
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data)
                        except ValueError:
                            continue
                        delta = (((chunk.get("choices") or [{}])[0]).get("delta") or {}).get("content")
                        if delta:
                            yielded = True
                            yield delta
        except Exception:
            if not yielded:
                raise
