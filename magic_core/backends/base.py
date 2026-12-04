"""
Base interface every model backend (local GGUF, Gemini, OpenAI, etc.)
must implement. The router only ever talks to this interface, so it
never needs to know or care whether a given model is running on your
GPU or living behind an API key.
"""

from __future__ import annotations
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import json
from typing import Any, Optional
import uuid

__all__ = [
    "ModelInfo",
    "GenerationResult",
    "ModelBackend",
    "normalize_tool_calls",
    "parse_tool_call_arguments",
    "sanitize_openai_messages",
]


@dataclass
class ModelInfo:
    name: str                 # unique id used in config/routing, e.g. "dolphin-3b"
    kind: str                 # "local" | "api"
    display_name: str = ""
    notes: str = ""
    footprint_mb: int = 0
    override_tensor: Optional[str | list[str]] = None
    cpu_tensor_patterns: Optional[list[str]] = None
    use_mlock: bool = False
    use_mmap: bool = True
    n_threads: Optional[int] = None
    temperature: Optional[float] = None
    top_p: Optional[float] = None
    top_k: Optional[int] = None
    repeat_penalty: Optional[float] = None
    kv_cache_type: Optional[str] = None
    flash_attn: Optional[bool] = None


@dataclass
class GenerationResult:
    model: str
    text: str = ""
    error: Optional[str] = None
    meta: dict = field(default_factory=dict)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    finish_reason: str = ""

    @property
    def ok(self) -> bool:
        return self.error is None

    @property
    def has_tool_calls(self) -> bool:
        return bool(self.tool_calls)


def normalize_tool_calls(raw_calls: Any) -> list[dict[str, Any]]:
    """Normalize OpenAI / llama.cpp `tool_calls` entries into canonical dicts."""
    if not raw_calls:
        return []
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_calls):
        if isinstance(item, dict):
            fn = item.get("function") or {}
            fn_name = str(fn.get("name") or item.get("name") or "").strip()
            raw_args = fn.get("arguments") if isinstance(fn, dict) else item.get("arguments")
            call_id = str(item.get("id") or f"call_{idx}_{uuid.uuid4().hex[:8]}").strip()
        else:
            fn_obj = getattr(item, "function", None)
            fn_name = str(getattr(fn_obj, "name", None) or getattr(item, "name", "") or "").strip()
            raw_args = getattr(fn_obj, "arguments", None) if fn_obj is not None else getattr(item, "arguments", "")
            call_id = str(getattr(item, "id", None) or f"call_{idx}_{uuid.uuid4().hex[:8]}").strip()
        if not fn_name:
            continue
        if isinstance(raw_args, dict):
            args_str = json.dumps(raw_args, ensure_ascii=False)
        elif raw_args is None:
            args_str = "{}"
        else:
            args_str = str(raw_args)
        out.append({
            "id": call_id,
            "type": "function",
            "function": {
                "name": fn_name,
                "arguments": args_str,
            },
        })
    return out


def parse_tool_call_arguments(call: dict[str, Any]) -> dict[str, Any]:
    """Decode normalized `tool_calls[i]['function']['arguments']` into a dict cleanly."""
    fn = call.get("function") or {}
    raw = fn.get("arguments")
    if isinstance(raw, dict):
        return dict(raw)
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def sanitize_openai_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Preserve `system`, `user`, `assistant` (including `content: None` + `tool_calls`),
    and `tool` (`tool_call_id` + `name` + `content`) turns for OpenAI-compatible APIs."""
    out: list[dict[str, Any]] = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "user").strip().lower()
        if role not in ("system", "user", "assistant", "tool"):
            role = "user"
        item: dict[str, Any] = {"role": role}
        if role == "tool":
            item["tool_call_id"] = str(m.get("tool_call_id") or "")
            if m.get("name"):
                item["name"] = str(m.get("name"))
            item["content"] = "" if m.get("content") is None else str(m.get("content"))
        elif role == "assistant" and m.get("tool_calls"):
            item["content"] = None if m.get("content") in (None, "") else str(m.get("content"))
            item["tool_calls"] = normalize_tool_calls(m.get("tool_calls"))
        else:
            content = m.get("content")
            if isinstance(content, list):
                item["content"] = content
            else:
                item["content"] = "" if content is None else str(content)
        out.append(item)
    return out


class ModelBackend(ABC):
    """Every backend wraps exactly one model instance."""

    def __init__(self, info: ModelInfo):
        self.info = info

    @abstractmethod
    async def generate(
        self,
        prompt: str,
        system: Optional[str] = None,
        max_tokens: int = 1536,
        temperature: float = 0.7,
        grammar=None,
    ) -> GenerationResult:
        """Run one generation. Must never raise -- catch errors internally
        and return a GenerationResult with .error set, so one bad/offline
        model doesn't crash a group call involving several others."""
        raise NotImplementedError

    async def generate_stream(
        self,
        prompt: str,
        system: Optional[str] = None,
        max_tokens: int = 1536,
        temperature: float = 0.7,
        grammar=None,
    ):
        """Async generator of text deltas (str). Default: run generate()
        and hand back its whole text as a single delta -- so an API
        backend with no token stream, or one used as a fallback, still
        works through the same interface. A backend with a real token
        stream (see LlamaCppBackend) overrides this.

        Contract: yields str pieces. Raises only if nothing was yielded
        (caller can then fall back); a mid-stream failure just stops."""
        # Pass grammar through, but tolerate a generate() override that
        # predates the kwarg (older/minimal backends) rather than forcing
        # every subclass to adopt it -- the local backend is the only one
        # that can honor a grammar anyway.
        try:
            result = await self.generate(
                prompt, system=system, max_tokens=max_tokens,
                temperature=temperature, grammar=grammar)
        except TypeError:
            result = await self.generate(
                prompt, system=system, max_tokens=max_tokens, temperature=temperature)
        if not result.ok:
            raise RuntimeError(result.error or "generation failed")
        if result.text:
            yield result.text

    async def generate_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        max_tokens: int = 1536,
        temperature: float = 0.2,
        tool_choice: Any = "auto",
        **kw,
    ) -> GenerationResult:
        """Native tool-calling entry point over OpenAI-format `messages` and `tools`.

        Backends with native `/v1/chat/completions` or `create_chat_completion(..., tools=...)`
        override this. Minimal test/custom backends automatically adapt through `generate()`.
        """
        clean_msgs = sanitize_openai_messages(messages)
        system = "\n\n".join(str(m.get("content") or "") for m in clean_msgs if m.get("role") == "system") or None
        hist = [m for m in clean_msgs if m.get("role") != "system"]
        last_prompt = ""
        if hist and hist[-1].get("role") == "user":
            last_prompt = str(hist[-1].get("content") or "")
            hist = hist[:-1]
        elif hist:
            last_prompt = "\n".join(
                f"[{m.get('role')}] {m.get('content') or json.dumps(m.get('tool_calls') or [])}"
                for m in hist[-4:]
            )
            hist = hist[:-4]
        try:
            return await self.generate(
                last_prompt,
                system=system,
                max_tokens=max_tokens,
                temperature=temperature,
                history=hist,
                tools=tools,
                tool_choice=tool_choice,
                messages=clean_msgs,
                **kw,
            )
        except TypeError:
            return await self.generate(
                last_prompt,
                system=system,
                max_tokens=max_tokens,
                temperature=temperature,
            )

    async def warmup(self) -> None:
        """Optional: load weights / open connection ahead of first use."""
        return None

    async def close(self) -> None:
        """Optional: release resources (unload model, close client)."""
        return None

    async def unload(self) -> None:
        """Optional: drop loaded weights to free VRAM/RAM while keeping
        the backend itself usable -- unlike close(), which ends the
        backend's life for good, this is meant to be followed by
        another generate() call later, which just re-loads via
        warmup(). No-op by default (API backends hold no local
        resources); see LlamaCppBackend for the real implementation."""
        return None

    def idle_seconds(self) -> float:
        """Optional: how long since this backend last actually ran a
        generation, for idle-eviction purposes (see magic_core.eviction).
        0 by default -- meaning "never idle, don't evict" -- API backends
        and anything else with nothing worth freeing should leave this
        as-is rather than implementing it."""
        return 0.0
