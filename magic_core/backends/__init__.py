"""Model backend abstractions and shared OpenAI tool-call normalization helpers."""

from .base import (
    GenerationResult,
    ModelBackend,
    ModelInfo,
    normalize_tool_calls,
    parse_tool_call_arguments,
    sanitize_openai_messages,
)

__all__ = [
    "GenerationResult",
    "ModelBackend",
    "ModelInfo",
    "normalize_tool_calls",
    "parse_tool_call_arguments",
    "sanitize_openai_messages",
]
