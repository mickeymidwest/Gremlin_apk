"""
Local backend for any .gguf model (e.g. Dolphin3.0-Llama3.2-3B-q6_k_m.gguf)
via llama-cpp-python. Runs fully offline, no network calls.
"""

from __future__ import annotations
import asyncio
import contextlib
import ctypes
import logging
import os
from pathlib import Path
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Optional

from .base import (
    GenerationResult,
    ModelBackend,
    ModelInfo,
    normalize_tool_calls,
    sanitize_openai_messages,
)
from . import grammars
from . import chatfmt  # noqa: F401  registers chatml-nothink & gemma4
from .. import control_vectors
from .. import output_health
from .. import prefix_cache

_log = logging.getLogger(__name__)
_MODEL_OVERRIDE_LOCK = threading.Lock()


class _TensorBuftOverride(ctypes.Structure):
    _fields_ = [
        ("pattern", ctypes.c_char_p),
        ("buft", ctypes.c_void_p),
    ]


def _resolve_cpu_buft_ptr() -> int:
    """Resolve ggml_backend_cpu_buffer_type() pointer from llama_cpp's libggml-cpu.so."""
    try:
        import llama_cpp  # type: ignore
    except Exception as exc:
        raise RuntimeError(
            f"cpu_tensor_patterns configured, but llama_cpp could not be imported: {exc}"
        ) from exc
    lib_dir = Path(llama_cpp.__file__).resolve().parent / "lib"
    cpu_so = lib_dir / "libggml-cpu.so"
    if not cpu_so.is_file():
        raise RuntimeError(
            f"cpu_tensor_patterns configured, but {cpu_so} was not found to resolve ggml_backend_cpu_buffer_type"
        )
    try:
        lib = ctypes.CDLL(str(cpu_so), mode=ctypes.RTLD_GLOBAL)
        fn = getattr(lib, "ggml_backend_cpu_buffer_type")
        fn.argtypes = []
        fn.restype = ctypes.c_void_p
        ptr = fn()
    except Exception as exc:
        raise RuntimeError(
            f"cpu_tensor_patterns configured, but ggml_backend_cpu_buffer_type lookup failed: {exc}"
        ) from exc
    if not ptr:
        raise RuntimeError("cpu_tensor_patterns configured, but ggml_backend_cpu_buffer_type() returned NULL")
    return int(ptr)


def _normalize_cpu_patterns(raw) -> Optional[list[str]]:
    if not raw:
        return None
    if isinstance(raw, str):
        return [raw] if raw.strip() else None
    out = [str(p) for p in raw if str(p or "").strip()]
    return out or None


def _build_grammar(grammar):
    try:
        return grammars.compile(grammar)
    except Exception as e:
        _log.warning("GBNF grammar compile failed (%s): %s", type(e).__name__, e)
        return None

try:
    from llama_cpp import Llama
except ImportError:  # library not installed yet
    Llama = None

try:
    from llama_cpp import LlamaRAMCache
except ImportError:
    LlamaRAMCache = None

# Reasoning models (Qwen3, DeepSeek-R1 distills, Gemma 4) wrap their scratch
# work in <think>...</think> or <|channel>thought\n...<channel|>. Strip it so
# Magic's own voice isn't polluted with the model thinking out loud, and ensure
# Gemma 4 turn/channel control markers never leak to the caller.
_THINK_RE = re.compile(r"<(think|thinking)\b[^>]*>(.*?)</\1>", re.DOTALL | re.IGNORECASE)
_OPEN_THINK_RE = re.compile(r"<(think|thinking)\b[^>]*>", re.IGNORECASE)
_CLOSE_THINK_RE = re.compile(r"</(think|thinking)\s*>", re.IGNORECASE)

_CHANNEL_PAIR_RE = re.compile(
    r"<\|channel>(?:thought\b)?(.*?)<channel\|>",
    re.DOTALL | re.IGNORECASE,
)
_OPEN_CHANNEL_RE = re.compile(r"<\|channel>(?:thought\b)?", re.IGNORECASE)
_CLOSE_CHANNEL_RE = re.compile(r"<channel\|>", re.IGNORECASE)
_CLOSE_ANY_RE = re.compile(r"(?:</(?:think|thinking)\s*>|<channel\|>)", re.IGNORECASE)
_CONTROL_MARKER_RE = re.compile(r"<\|?turn\|?>|<turn\|>|<\|turn>|<\|channel>|<channel\|>|<eos>", re.IGNORECASE)
_TOOL_CALL_PAIR_RE = re.compile(
    r"<\|tool_call\|?>(.*?)(?:<tool_call\|>|</tool_call\s*>)",
    re.DOTALL | re.IGNORECASE,
)
_OPEN_TOOL_CALL_RE = re.compile(r"<\|tool_call\|?>", re.IGNORECASE)
_TOOL_RESPONSE_PAIR_RE = re.compile(
    r"<\|tool_response\|?>(.*?)(?:<tool_response\|>|</tool_response\s*>)",
    re.DOTALL | re.IGNORECASE,
)
_OPEN_TOOL_RESPONSE_RE = re.compile(r"<\|tool_response\|?>", re.IGNORECASE)
_TOOL_CONTROL_RE = re.compile(
    r"<\|?tool_call\|?>|<tool_call\|>|</tool_call\s*>|<\|?tool_response\|?>|<tool_response\|>|</tool_response\s*>|<\|\"\|>",
    re.IGNORECASE,
)
_HAS_THOUGHT_TAG_RE = re.compile(
    r"<(?:think|thinking)\b|</(?:think|thinking)|<\|channel>|<channel\|>",
    re.IGNORECASE,
)
_STREAM_HOLD_TAGS = (
    "<think>",
    "</think>",
    "<thinking>",
    "</thinking>",
    "<|channel>",
    "<channel|>",
    "<turn|>",
    "<|turn>",
    "<eos>",
    "<|tool_call|>",
    "<|tool_call>",
    "<tool_call|>",
    "</tool_call>",
    "<|tool_response|>",
    "<|tool_response>",
    "<tool_response|>",
    "</tool_response>",
    "<|\"|>",
)

# How long to wait on the instance lock when nothing is loaded yet -- a
# cold GGUF read off a spinning disk is ~90s on this box, occasionally
# ~200s+ for a 12B model right after other disk churn. Past that, treat it as stuck.
_COLD_LOAD_WAIT = 360.0


def _strip_partial_tag_tail(visible: str) -> str:
    """Hold back an incomplete trailing `<...` prefix of any thought/control tag during streaming."""
    idx = visible.rfind("<")
    if idx == -1 or ">" in visible[idx:]:
        return visible
    tail = visible[idx:].lower()
    if any(tag.startswith(tail) for tag in _STREAM_HOLD_TAGS):
        return visible[:idx]
    return visible


def split_tool_calls(text: str, *, streaming: bool = False) -> tuple[str, list[str]]:
    """-> (visible_text, stripped_tool_calls).
    Strips Gemma 4 raw `<|tool_call|>...<tool_call|>` / `<|tool_call>...<tool_call|>`
    (and hallucinated `<|tool_response|>...<tool_response|>`) blocks so raw
    tool-call markup never leaks outside a tool-enabled loop."""
    if not text:
        return text, []

    calls: list[str] = []
    for m in _TOOL_CALL_PAIR_RE.finditer(text):
        body = (m.group(1) or "").strip()
        calls.append(body or "tool_call")

    visible = _TOOL_CALL_PAIR_RE.sub("", text)
    visible = _TOOL_RESPONSE_PAIR_RE.sub("", visible)

    open_tc = _OPEN_TOOL_CALL_RE.search(visible)
    open_tr = _OPEN_TOOL_RESPONSE_RE.search(visible)
    open_hits = [m for m in (open_tc, open_tr) if m is not None]
    if open_hits:
        first_open = min(open_hits, key=lambda hit: hit.start())
        if open_tc is not None and first_open.start() == open_tc.start():
            tail_body = visible[open_tc.end():].strip()
            calls.append(tail_body or "tool_call")
        visible = visible[:first_open.start()].strip()

    visible = _TOOL_CONTROL_RE.sub("", visible)
    if streaming:
        visible = _strip_partial_tag_tail(visible)
    return visible.strip(), calls


def split_reasoning(text: str, *, streaming: bool = False) -> tuple[str, str]:
    """-> (visible_answer, reasoning). Handles matched `<think>...</think>` and
    Gemma 4 `<|channel>thought...<channel|>`, unmatched closing tags, and
    unclosed thought blocks. Never leaks thought tails, raw tool-call blocks,
    or Gemma 4 control tags."""
    if not text:
        return text, ""

    text, _ = split_tool_calls(text, streaming=streaming)
    if not text:
        return "", ""

    reasoning_parts: list[str] = []
    for m in _THINK_RE.finditer(text):
        if m.group(2).strip():
            reasoning_parts.append(m.group(0))
    for m in _CHANNEL_PAIR_RE.finditer(text):
        if m.group(1).strip():
            reasoning_parts.append(m.group(0))

    visible = _THINK_RE.sub("", text)
    visible = _CHANNEL_PAIR_RE.sub("", visible)

    # Prompt templates or continuations can emit an unmatched </think> or <channel|>
    closes = list(_CLOSE_ANY_RE.finditer(visible))
    if closes:
        cm = closes[-1]
        pre = visible[:cm.end()].strip()
        if pre:
            reasoning_parts.append(pre)
        visible = visible[cm.end():].lstrip()

    open_matches = [m for pat in (_OPEN_THINK_RE, _OPEN_CHANNEL_RE) if (m := pat.search(visible))]
    if open_matches:
        m = min(open_matches, key=lambda hit: hit.start())
        reasoning_parts.append(visible[m.start():])
        # Never leak raw internal reasoning as the user-visible answer on max_tokens.
        visible = visible[:m.start()].strip()

    visible = _CONTROL_MARKER_RE.sub("", visible)
    if streaming:
        visible = _strip_partial_tag_tail(visible)
    visible = visible.strip()
    return visible, "\n".join(reasoning_parts).strip()


async def _wait_for_worker(fut) -> None:
    """Waits for a worker thread even if this task gets cancelled. llama.cpp
    can't be interrupted or used from two threads, so the backend lock has
    to stay held until the worker has really finished."""
    cancelled = False
    while not fut.done():
        try:
            await asyncio.shield(fut)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:  # noqa -- the caller reads fut's own result
            break
    if cancelled:
        raise asyncio.CancelledError()


class LlamaCppBackend(ModelBackend):
    # ggml_type enum values llama-cpp-python wants for type_k / type_v.
    _KV_GGML_TYPE = {"f16": 1, "q8_0": 8, "q5_1": 7, "q5_0": 6, "q4_1": 3, "q4_0": 2}

    def __init__(
        self,
        info: ModelInfo,
        model_path: str,
        n_ctx: int = 4096,
        n_gpu_layers: int = -1,   # -1 = offload as much as possible to GPU
        n_threads: Optional[int] = None,
        chat_format: Optional[str] = "chatml",  # dolphin models use chatml
        flash_attn: bool = False,
        kv_cache_type: str = "f16",   # f16 | q8_0 | q4_0 -- quantized needs flash_attn
        strip_reasoning: bool = True,  # drop <think>...</think> from the answer
        no_think: bool = False,  # Qwen3: append "/no_think" to suppress the think phase
        lora_path: Optional[str] = None,   # a GGUF LoRA adapter applied on top of the base
        lora_scale: float = 1.0,
        # llama-cpp-python's own default is 1.0 -- a no-op multiplier,
        # meaning NO anti-repetition pressure at all unless a caller sets
        # this explicitly, which nothing here ever did. Confirmed live
        # 2026-09-13: a conversation got stuck echoing a single word
        # ("Finally!") from the model's own prior reply on every turn
        # after, with no repeat_penalty in play to discourage it. 1.1 is
        # llama.cpp's own CLI default (most frontends ship this, only the
        # raw Python bindings default to off) -- mild, doesn't suppress
        # normal word reuse, does discourage a model latching onto and
        # replaying a phrase from its own recent output.
        repeat_penalty: float = 1.1,
        override_tensor: Optional[str | list[str]] = None,
        cpu_tensor_patterns: Optional[str | list[str]] = None,
        use_mlock: bool = False,
        use_mmap: bool = True,
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        top_k: Optional[int] = None,
        # Native multimodal: the model's own vision projector (GGUF mmproj).
        # mmproj_offload=False == llama-server's --no-mmproj-offload: the
        # projector lives in system RAM and encodes on the CPU, so it costs
        # no VRAM and doesn't shrink n_ctx. Loaded lazily on the first image.
        mmproj_path: Optional[str] = None,
        mmproj_offload: bool = False,
    ):
        super().__init__(info)
        self.model_path = model_path
        self.mmproj_path = mmproj_path or None
        self.mmproj_offload = bool(mmproj_offload)
        self._mm_handler = None        # llama_cpp MTMD/Gemma4 chat handler, bound to self._llm
        self._mm_llm_id = None         # id() of the Llama the handler was initialised against
        self._mm_error: Optional[str] = None
        self._mm_last: dict = {}
        self.n_ctx = n_ctx
        self.n_gpu_layers = n_gpu_layers
        self.n_threads = n_threads if n_threads is not None else info.n_threads
        self.chat_format = chat_format
        self.kv_cache_type = kv_cache_type if kv_cache_type != "f16" else (info.kv_cache_type or kv_cache_type)
        self.strip_reasoning = strip_reasoning
        self.no_think = no_think
        self.lora_path = lora_path
        self.lora_scale = lora_scale
        self.repeat_penalty = (
            repeat_penalty
            if repeat_penalty != 1.1
            else (float(info.repeat_penalty) if info.repeat_penalty is not None else repeat_penalty)
        )
        self.override_tensor = override_tensor if override_tensor is not None else info.override_tensor
        self.cpu_tensor_patterns = _normalize_cpu_patterns(
            cpu_tensor_patterns if cpu_tensor_patterns is not None else info.cpu_tensor_patterns
        )
        self.use_mlock = use_mlock or info.use_mlock
        self.use_mmap = use_mmap if use_mmap is not True else info.use_mmap
        self.default_temperature: Optional[float] = (
            float(temperature) if temperature is not None
            else (float(info.temperature) if info.temperature is not None else None)
        )
        self.top_p: Optional[float] = (
            float(top_p) if top_p is not None
            else (float(info.top_p) if info.top_p is not None else None)
        )
        self.top_k: Optional[int] = (
            int(top_k) if top_k is not None
            else (int(info.top_k) if info.top_k is not None else None)
        )
        # A quantized KV cache only works with flash attention on in
        # llama.cpp (the non-FA path has no quantized-V kernel), so asking
        # for one implies the other rather than erroring at load time.
        self.flash_attn = bool(flash_attn or (info.flash_attn or False) or self.kv_cache_type != "f16")
        self._llm: Optional["Llama"] = None
        self._loading: bool = False
        self._last_used: float = 0.0
        self._last_stream_degeneration: Optional[str] = None
        self._last_stream_usage: dict = {}  # see generate_stream's usage note
        self._last_prefix_stats: dict = {}
        self._last_stream_stripped_tool_calls: list[str] = []
        self._override_keepalive: list = []
        self._cvec_path: Optional[str] = None
        self._cvec_alpha: float = 0.0
        self._cvec_il_start: int = -1
        self._cvec_il_end: int = -1
        self._cvec_req_il_start: Optional[int] = None
        self._cvec_req_il_end: Optional[int] = None
        self._cvec_keepalive = None
        self._cvec_sig: str = "none"
        self._cvec_warning: str = ""
        self._init_env_cvec()
        self._lock = asyncio.Lock()  # llama.cpp isn't safely reentrant per-instance --
        # also now the one thing serializing load/generate/unload against
        # each other, so unload() can never race a generate() that's
        # mid-flight (see unload() below).
        # Dedicated single-thread pool so this model never waits behind
        # unrelated work competing for the event loop's shared default
        # executor -- each local model gets its own lane.
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"llamacpp-{info.name}")

    @contextlib.contextmanager
    def _cpu_tensor_override_context(self):
        """Attach `llama_model_params.tensor_buft_overrides` across model load, keeping buffers pinned."""
        patterns = self.cpu_tensor_patterns or []
        if not patterns:
            yield
            return
        buft_ptr = _resolve_cpu_buft_ptr()
        try:
            from llama_cpp import _internals  # type: ignore
        except Exception as exc:
            raise RuntimeError(
                f"cpu_tensor_patterns configured, but llama_cpp._internals is unavailable: {exc}"
            ) from exc

        kept_bufs = [ctypes.create_string_buffer(p.encode("utf-8")) for p in patterns]
        arr = (_TensorBuftOverride * (len(kept_bufs) + 1))()
        for i, buf in enumerate(kept_bufs):
            arr[i].pattern = ctypes.cast(buf, ctypes.c_char_p)
            arr[i].buft = buft_ptr
        arr[len(kept_bufs)].pattern = None
        arr[len(kept_bufs)].buft = None
        keepalive = (arr, kept_bufs)
        self._override_keepalive = [keepalive]

        with _MODEL_OVERRIDE_LOCK:
            orig_init = _internals.LlamaModel.__init__

            def patched_init(model_self, *, path_model: str, params, verbose: bool = True):
                if not hasattr(params, "tensor_buft_overrides"):
                    raise RuntimeError(
                        "cpu_tensor_patterns configured, but llama_model_params lacks tensor_buft_overrides"
                    )
                params.tensor_buft_overrides = ctypes.cast(arr, ctypes.c_void_p)
                model_self._keepalive_buft_arr = keepalive
                return orig_init(model_self, path_model=path_model, params=params, verbose=verbose)

            _internals.LlamaModel.__init__ = patched_init
            try:
                yield
            finally:
                _internals.LlamaModel.__init__ = orig_init

    async def _ensure_loaded(self) -> None:
        """Must be called while holding self._lock. Split out of
        warmup() so generate() can load-and-use atomically under the
        same lock unload() also uses, instead of the previous
        lock-free warmup() (which had a real, if narrow, race: nothing
        stopped unload() from clearing self._llm between warmup()
        returning and the actual inference call reading it)."""
        if self._llm is not None:
            return
        if self.n_gpu_layers != 0:
            # A server-managed Zoids battle owns the GPU: refuse to pull a
            # model back onto the card (process-local gate; the battle
            # subprocess itself is unaffected). See magic_core/zoids_runner.py.
            from .. import zoids_runner as _zr
            _zr.check_gpu_gate()
        if Llama is None:
            raise RuntimeError(
                "llama-cpp-python is not installed. Run: "
                "pip install llama-cpp-python (or the CUDA/Metal build for GPU accel)"
            )
        loop = asyncio.get_event_loop()

        def _load():
            chatfmt.register()
            kwargs = dict(
                model_path=self.model_path,
                n_ctx=self.n_ctx,
                n_gpu_layers=self.n_gpu_layers,
                n_threads=self.n_threads,
                chat_format=self.chat_format,
                flash_attn=self.flash_attn,
                use_mlock=self.use_mlock,
                use_mmap=self.use_mmap,
                verbose=False,
            )
            if self.override_tensor:
                kwargs["override_tensor"] = self.override_tensor
            if self.lora_path:
                # a fine-tuned LoRA adapter riding on the base GGUF -- no
                # merge needed (the merge step wants ~2x this box's RAM).
                kwargs["lora_path"] = self.lora_path
                kwargs["lora_scale"] = self.lora_scale
            if self.kv_cache_type != "f16":
                t = self._KV_GGML_TYPE[self.kv_cache_type]
                kwargs["type_k"] = t
                kwargs["type_v"] = t
            if os.environ.get("MAGIC_PROMPT_LOOKUP") == "1":
                try:
                    from llama_cpp.llama_speculative import LlamaPromptLookupDecoding
                    kwargs["draft_model"] = LlamaPromptLookupDecoding(num_pred_tokens=10)
                except Exception:
                    pass
            with self._cpu_tensor_override_context():
                try:
                    llm = Llama(**kwargs)
                except TypeError:
                    stripped_fallback = False
                    if "draft_model" in kwargs:
                        kwargs.pop("draft_model", None)
                        stripped_fallback = True
                    if "override_tensor" in kwargs:
                        kwargs.pop("override_tensor", None)
                        stripped_fallback = True
                    if not stripped_fallback:
                        raise
                    llm = Llama(**kwargs)
            if self._override_keepalive:
                try:
                    llm._keepalive_buft_arr = self._override_keepalive[0]
                except Exception:
                    pass
            try:
                cache_mb = int(os.environ.get("MAGIC_KV_RAM_MB", "256"))
            except ValueError:
                cache_mb = 256
            if cache_mb > 0 and LlamaRAMCache is not None and hasattr(llm, "set_cache"):
                try:
                    llm.set_cache(LlamaRAMCache(capacity_bytes=cache_mb * 1024 * 1024))
                except Exception as e:
                    _log.debug("LlamaRAMCache attach skipped: %s", e)
            return llm

        self._loading = True
        fut = loop.run_in_executor(self._executor, _load)
        try:
            await _wait_for_worker(fut)
        except asyncio.CancelledError:
            if fut.exception() is None:
                self._llm = fut.result()  # it's loaded either way, so keep the handle
            raise
        finally:
            self._loading = False
        self._llm = fut.result()
        self._last_used = time.monotonic()
        if self._cvec_path and self._cvec_alpha != 0.0:
            try:
                self._apply_cvec_to_llm(self._llm)
            except Exception as exc:
                _log.warning("control vector startup apply failed (%s): %s", type(exc).__name__, exc)
                self._clear_cvec_state()

    def _init_env_cvec(self) -> None:
        env_path = os.environ.get("MAGIC_CVEC_PATH", "").strip()
        if not env_path:
            return
        try:
            alpha = float(os.environ.get("MAGIC_CVEC_ALPHA", "0.0").strip() or "0.0")
        except ValueError:
            _log.warning("Invalid MAGIC_CVEC_ALPHA; ignoring startup control vector")
            return
        if alpha == 0.0:
            return
        il_s, il_e = None, None
        layers_raw = os.environ.get("MAGIC_CVEC_LAYERS", "").strip()
        if layers_raw:
            try:
                il_s, il_e = control_vectors.parse_layer_spec(layers_raw)
            except ValueError as exc:
                _log.warning("Invalid MAGIC_CVEC_LAYERS (%s); using model default layers", exc)
        clamped, warn = control_vectors.clamp_alpha(alpha)
        self._cvec_path = str(Path(env_path).expanduser())
        self._cvec_alpha = clamped
        self._cvec_req_il_start = il_s
        self._cvec_req_il_end = il_e
        self._cvec_warning = warn
        self._cvec_sig = control_vectors.cache_fingerprint(
            self._cvec_path, clamped, il_s or -1, il_e or -1
        )

    def _clear_cvec_state(self) -> None:
        self._cvec_path = None
        self._cvec_alpha = 0.0
        self._cvec_il_start = -1
        self._cvec_il_end = -1
        self._cvec_req_il_start = None
        self._cvec_req_il_end = None
        self._cvec_keepalive = None
        self._cvec_sig = "none"
        self._cvec_warning = ""

    @staticmethod
    def _reset_llm_caches(llm) -> None:
        try:
            llm.reset()
        except Exception:
            pass
        cache = getattr(llm, "cache", None)
        if cache is not None and hasattr(cache, "cache_state"):
            try:
                cache.cache_state.clear()
            except Exception:
                pass

    @staticmethod
    def _llm_dims(llm) -> tuple[int, int, str]:
        import llama_cpp.llama_cpp as _C  # type: ignore

        meta = getattr(llm, "metadata", None) or {}
        arch = str(meta.get("general.architecture") or "")
        n_embd = 0
        if callable(getattr(llm, "n_embd", None)):
            try:
                n_embd = int(llm.n_embd())
            except Exception:
                n_embd = 0
        model_obj = getattr(llm, "_model", None)
        model_ptr = getattr(model_obj, "model", None)
        if n_embd <= 0 and model_ptr is not None and hasattr(_C, "llama_model_n_embd"):
            n_embd = int(_C.llama_model_n_embd(model_ptr))

        n_layers = int(getattr(llm, "_n_layer", 0) or 0)
        if n_layers <= 0 and model_ptr is not None and hasattr(_C, "llama_model_n_layer"):
            try:
                n_layers = int(_C.llama_model_n_layer(model_ptr))
            except Exception:
                n_layers = 0
        if n_layers <= 0 and arch:
            try:
                n_layers = int(meta.get(f"{arch}.block_count", 0) or 0)
            except (TypeError, ValueError):
                n_layers = 0
        return n_embd, n_layers, arch

    @staticmethod
    def _set_adapter_cvec(ctx_ptr, data_ptr, length: int, n_embd: int, il_start: int, il_end: int) -> int:
        import llama_cpp.llama_cpp as _C  # type: ignore

        fn = getattr(_C, "llama_set_adapter_cvec", None)
        if fn is None or getattr(fn, "argtypes", None) is None:
            fn = getattr(_C, "llama_apply_adapter_cvec", None)
        if fn is None:
            raise RuntimeError("llama_cpp does not export llama_set_adapter_cvec")
        return int(fn(ctx_ptr, data_ptr, length, n_embd, il_start, il_end))

    def _apply_cvec_to_llm(self, llm) -> dict:
        ctx_obj = getattr(llm, "_ctx", None)
        ctx_ptr = getattr(ctx_obj, "ctx", None)
        if ctx_ptr is None:
            raise RuntimeError("Loaded Llama instance has no _ctx.ctx pointer")

        if not self._cvec_path or self._cvec_alpha == 0.0:
            rc = self._set_adapter_cvec(ctx_ptr, None, 0, 0, -1, -1)
            if rc != 0:
                raise RuntimeError(f"llama_set_adapter_cvec clear failed with rc={rc}")
            self._clear_cvec_state()
            self._reset_llm_caches(llm)
            return self.control_vector_status()

        cvec = control_vectors.load_cvec_gguf(self._cvec_path)
        n_embd, n_layers, arch = self._llm_dims(llm)
        control_vectors.validate_for_model(cvec, model_n_embd=n_embd, model_arch=arch)
        if n_layers < 2:
            n_layers = cvec.max_layer + 1
        il_start, il_end = control_vectors.resolve_layer_range(
            n_layers,
            self._cvec_req_il_start,
            self._cvec_req_il_end,
            max_cvec_layer=cvec.max_layer,
        )
        alpha, warn = control_vectors.clamp_alpha(self._cvec_alpha)
        buf, buf_len = control_vectors.build_scaled_buffer(cvec, alpha, n_layers=n_layers)
        ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_float))
        rc = self._set_adapter_cvec(ctx_ptr, ptr, buf_len, cvec.n_embd, il_start, il_end)
        if rc != 0:
            raise RuntimeError(f"llama_set_adapter_cvec failed with rc={rc}")

        self._cvec_keepalive = buf
        self._cvec_alpha = alpha
        self._cvec_il_start = il_start
        self._cvec_il_end = il_end
        if warn:
            self._cvec_warning = warn
        self._cvec_sig = control_vectors.cache_fingerprint(
            cvec.path, alpha, il_start, il_end, file_sha256=cvec.file_sha256
        )
        self._reset_llm_caches(llm)
        return self.control_vector_status()

    def apply_control_vector(
        self,
        path: Optional[str],
        alpha: float = 0.0,
        il_start: Optional[int] = None,
        il_end: Optional[int] = None,
    ) -> dict:
        """Load, validate, scale, and apply (or clear when alpha==0/path is None) a control vector."""
        if path is None or float(alpha) == 0.0:
            return self.clear_control_vector()
        clamped, warn = control_vectors.clamp_alpha(alpha)
        cvec = control_vectors.load_cvec_gguf(path)
        self._cvec_path = cvec.path
        self._cvec_alpha = clamped
        self._cvec_req_il_start = il_start
        self._cvec_req_il_end = il_end
        self._cvec_warning = warn
        if self._llm is not None:
            return self._apply_cvec_to_llm(self._llm)
        self._cvec_il_start = il_start if il_start is not None else -1
        self._cvec_il_end = il_end if il_end is not None else -1
        self._cvec_sig = control_vectors.cache_fingerprint(
            cvec.path, clamped, self._cvec_il_start, self._cvec_il_end, file_sha256=cvec.file_sha256
        )
        return self.control_vector_status()

    def clear_control_vector(self) -> dict:
        """Disable active control-vector steering and restore neutral model state."""
        if self._llm is not None:
            self._cvec_alpha = 0.0
            self._cvec_path = None
            return self._apply_cvec_to_llm(self._llm)
        self._clear_cvec_state()
        return self.control_vector_status()

    async def async_apply_control_vector(
        self,
        path: Optional[str],
        alpha: float = 0.0,
        il_start: Optional[int] = None,
        il_end: Optional[int] = None,
    ) -> dict:
        async with self._lock:
            if path is None or float(alpha) == 0.0:
                return self.clear_control_vector()
            await self._ensure_loaded()
            return self.apply_control_vector(path, alpha=alpha, il_start=il_start, il_end=il_end)

    async def async_clear_control_vector(self) -> dict:
        async with self._lock:
            return self.clear_control_vector()

    def control_vector_signature(self) -> str:
        return self._cvec_sig or "none"

    def control_vector_status(self) -> dict:
        active = bool(self._cvec_path and self._cvec_alpha != 0.0)
        return {
            "active": active,
            "path": self._cvec_path if active else None,
            "name": Path(self._cvec_path).name if (active and self._cvec_path) else None,
            "alpha": self._cvec_alpha if active else 0.0,
            "il_start": self._cvec_il_start if active else -1,
            "il_end": self._cvec_il_end if active else -1,
            "signature": self.control_vector_signature(),
            "warning": self._cvec_warning,
        }

    @staticmethod
    def _build_grammar(grammar):
        return _build_grammar(grammar)

    @staticmethod
    def _tokenize_like_completion(llm, text: str) -> list[int]:
        raw = text.encode("utf-8")
        try:
            bos: list[int] = []
            model_obj = getattr(llm, "_model", None)
            if model_obj is not None and model_obj.add_bos_token():
                cls_id = model_obj.token_cls()
                b = cls_id if cls_id != -1 else llm.token_bos()
                if b != -1:
                    bos = [b]
            return bos + list(llm.tokenize(raw, add_bos=False, special=True))
        except Exception:
            try:
                return list(llm.tokenize(raw, add_bos=True, special=True))
            except TypeError:
                return list(llm.tokenize(raw))

    @staticmethod
    def _extract_choice_text(result: dict) -> str:
        choice = (result.get("choices") or [{}])[0]
        if "text" in choice and choice["text"] is not None:
            return choice["text"]
        return ((choice.get("message") or {}).get("content")) or ""

    @staticmethod
    def _extract_choice_message(result: dict) -> tuple[str, list[dict[str, Any]], str]:
        choice = (result.get("choices") or [{}])[0]
        finish_reason = str(choice.get("finish_reason") or "")
        msg = choice.get("message") or {}
        if "text" in choice and choice["text"] is not None and not msg:
            return str(choice["text"]), [], finish_reason
        raw_content = msg.get("content")
        text = str(raw_content) if raw_content is not None else ""
        tool_calls = normalize_tool_calls(msg.get("tool_calls"))
        return text, tool_calls, finish_reason

    def _live_reuse_len(self, llm, full_prompt: str, prefix_tokens: int) -> int:
        """Tokens of `full_prompt` already in the LIVE KV cache, when the live
        context starts with the cached static prefix and the model supports
        partial KV truncation; else 0.

        Restoring the R5 checkpoint on every hit (reset + load_state) threw away
        the previous turn's KV for the date note, away block and history, which
        are byte-identical between turns, and re-prefilled ~1.9k tokens through
        Gemma 4's CPU-offloaded experts each time. llama-cpp's own prefix match
        (Llama.generate) reuses them when kv_cache_seq_rm works: not for
        recurrent/hybrid models (Qwen3.5), and only with a full-size SWA cache
        (swa_full defaults True) for sliding-window models like Gemma 4."""
        if getattr(llm, "_is_recurrent", False) or getattr(llm, "_is_hybrid", False):
            return 0
        try:
            if not bool(getattr(llm.context_params, "swa_full", True)):
                return 0
        except Exception:
            pass
        n_live = int(getattr(llm, "n_tokens", 0) or 0)
        if n_live < prefix_tokens or prefix_tokens <= 0:
            return 0
        try:
            live = list(llm._input_ids)
            want = self._tokenize_like_completion(llm, full_prompt)
        except Exception:
            return 0
        if len(want) <= prefix_tokens or live[:prefix_tokens] != want[:prefix_tokens]:
            return 0
        n = 0
        for a, b in zip(live, want):
            if a != b:
                break
            n += 1
        return n if n >= prefix_tokens else 0

    def _nothink_logit_bias(self, think_allowed: bool) -> dict:
        """Gemma 4 non-thinking turns: ban the thought-channel / think-switch
        tokens so the model can't open a hidden <|channel>thought block after the
        empty thought prefill (or on the chat-template path, which has none)."""
        if self.chat_format != "gemma4" or think_allowed or self._llm is None:
            return {}
        if os.environ.get("MAGIC_GEMMA_NOTHINK_BAN", "1") == "0":
            return {}
        ids = getattr(self, "_nothink_ban_ids", None)
        if ids is None:
            ids = []
            for tok in ("<|channel>", "<|think|>"):
                try:
                    t = self._llm.tokenize(tok.encode(), add_bos=False, special=True)
                except Exception:
                    t = []
                if len(t) == 1:
                    ids.append(int(t[0]))
            self._nothink_ban_ids = ids
        return {"logit_bias": {i: -100.0 for i in ids}} if ids else {}

    def _prepare_prefix_and_prompt(self, messages: list[dict]) -> tuple[Optional[str], dict]:
        llm = self._llm
        if llm is None or not prefix_cache.is_enabled():
            return None, {}
        fmt = self.chat_format or "chatml"
        if fmt not in ("chatml-nothink", "chatml", "gemma4"):
            return None, {}
        if not all(
            callable(getattr(llm, fn, None))
            for fn in ("create_completion", "save_state", "load_state", "eval", "reset", "tokenize")
        ):
            return None, {}
        prefix_msgs = chatfmt.extract_static_prefix(messages)
        if not prefix_msgs:
            return None, {}
        full_prompt, think_allowed = chatfmt.format_messages(
            messages,
            chat_format=fmt,
            append_assistant_think=(fmt in ("chatml-nothink", "gemma4")),
        )
        prefix_str = chatfmt.render_prefix(prefix_msgs, chat_format=fmt, think=think_allowed)
        if len(prefix_str) < prefix_cache.MIN_PREFIX_CHARS:
            return None, {}
        key = prefix_cache.CacheKey(
            model_id=self.info.name,
            gguf_fingerprint=prefix_cache.gguf_fingerprint(self.model_path),
            runtime_cfg_hash=prefix_cache.runtime_cfg_hash(
                n_ctx=self.n_ctx,
                n_gpu_layers=self.n_gpu_layers,
                kv_cache_type=self.kv_cache_type,
                flash_attn=self.flash_attn,
                chat_format=self.chat_format,
                override_tensor=self.override_tensor,
                cpu_tensor_patterns=self.cpu_tensor_patterns,
                cvec_signature=self.control_vector_signature(),
            ),
            prefix_sha256=prefix_cache.prefix_sha256(prefix_str),
        )
        cache = prefix_cache.get_prefix_cache()
        try:
            entry = cache.get(key)
            if entry is not None:
                live_n = self._live_reuse_len(llm, full_prompt, entry.n_tokens)
                if live_n:
                    return full_prompt, {
                        "prefix_cache_hit": True,
                        "prefix_cached_tokens": live_n,
                        "prefix_live_reuse": True,
                        "prefix_restore_ms": 0.0,
                        "prefix_save_ms": None,
                    }
                t0 = time.perf_counter()
                llm.reset()
                llm.load_state(entry.state)
                restore_ms = round((time.perf_counter() - t0) * 1000, 1)
                return full_prompt, {
                    "prefix_cache_hit": True,
                    "prefix_cached_tokens": entry.n_tokens,
                    "prefix_restore_ms": restore_ms,
                    "prefix_save_ms": None,
                }
            tokens = self._tokenize_like_completion(llm, prefix_str)
            if not tokens or len(tokens) >= self.n_ctx:
                return None, {}
            llm.reset()
            llm.eval(tokens)
            t0 = time.perf_counter()
            state = llm.save_state()
            save_ms = round((time.perf_counter() - t0) * 1000, 1)
            cache.put(
                key,
                state,
                n_tokens=len(tokens),
                size_bytes=prefix_cache.state_size_bytes(state),
            )
            return full_prompt, {
                "prefix_cache_hit": False,
                "prefix_cached_tokens": len(tokens),
                "prefix_restore_ms": None,
                "prefix_save_ms": save_ms,
            }
        except Exception as exc:
            _log.warning("prefix cache fail-open (%s): %s", type(exc).__name__, exc)
            cache.evict(key)
            try:
                llm.reset()
            except Exception:
                pass
            return None, {
                "prefix_cache_hit": False,
                "prefix_cached_tokens": 0,
                "prefix_restore_ms": None,
                "prefix_save_ms": None,
            }

    async def warmup(self) -> None:
        async with self._lock:
            await self._ensure_loaded()

    def _sampling_kwargs(self, temperature: Optional[float], grammar=None) -> dict:
        eff_temp = (
            self.default_temperature
            if temperature is None and self.default_temperature is not None
            else (0.7 if temperature is None else temperature)
        )
        kw: dict = {
            "temperature": eff_temp,
            "repeat_penalty": self.repeat_penalty,
        }
        if self.top_p is not None:
            kw["top_p"] = self.top_p
        if self.top_k is not None:
            kw["top_k"] = self.top_k
        if grammar is not None:
            kw["grammar"] = grammar
        return kw

    def _effective_max_tokens(self, messages: list[dict], max_tokens: int, grammar=None) -> tuple[int, bool]:
        fmt = self.chat_format or "chatml"
        think_allowed = (
            fmt in ("chatml-nothink", "gemma4")
            and chatfmt.format_messages(messages, chat_format=fmt)[1]
        )
        mt = int(max_tokens or 0)
        if fmt == "gemma4" and think_allowed and grammar is None:
            mt = max(mt, 1024)
        return mt, think_allowed

    async def generate(
        self,
        prompt: str,
        system: Optional[str] = None,
        max_tokens: int = 1536,
        temperature: Optional[float] = None,
        history: Optional[list] = None,
        grammar=None,  # GBNF str | JSON-schema dict | LlamaGrammar; see grammars.py
    ) -> GenerationResult:
        try:
            messages = []
            if system:
                messages.append({"role": "system", "content": system})
            # A real multi-turn history renders as proper ChatML turns --
            # without it the ReAct loop's whole transcript arrives as one
            # giant "user:" blob and a 7B starts hallucinating "user:"
            # replies to itself.
            for m in (history or []):
                r = m.get("role", "user")
                messages.append({"role": r if r in ("user", "assistant", "system") else "user",
                                 "content": str(m.get("content", ""))})
            messages.append({"role": "user", "content": prompt})
            if self.no_think:
                # Qwen3 reads "/no_think" in the latest turn as "skip the
                # <think> phase". Cheaper and more reliable than letting it
                # burn the token budget reasoning and then stripping it.
                messages[-1]["content"] += " /no_think"

            loop = asyncio.get_event_loop()

            try:
                await asyncio.wait_for(
                    self._lock.acquire(),
                    timeout=(_COLD_LOAD_WAIT if (self._llm is None or self._loading) else 180.0),
                )
            except asyncio.TimeoutError:
                return GenerationResult(
                    model=self.info.name, text="",
                    error=f"{self.info.name} is still busy with a previous request -- try again shortly",
                )

            _grammar = self._build_grammar(grammar)
            eff_max_tokens, think_allowed = self._effective_max_tokens(messages, max_tokens, _grammar)
            if self.chat_format == "gemma4" and think_allowed and isinstance(grammar, str) and "<think>" in grammar:
                _grammar = None
                eff_max_tokens, think_allowed = self._effective_max_tokens(messages, max_tokens, None)
            sample_kw = self._sampling_kwargs(temperature, _grammar)
            stop_tokens = chatfmt.stop_tokens_for(self.chat_format)
            pstats: dict = {}

            try:
                await self._ensure_loaded()
                self._last_prefix_stats = {}
                sample_kw.update(self._nothink_logit_bias(think_allowed))

                def _run(prepare_prefix: bool = True):
                    nonlocal pstats
                    full_prompt = None
                    if prepare_prefix:
                        full_prompt, pstats = self._prepare_prefix_and_prompt(messages)
                        self._last_prefix_stats = pstats
                    if full_prompt is not None:
                        return self._llm.create_completion(
                            prompt=full_prompt,
                            stop=stop_tokens,
                            max_tokens=eff_max_tokens,
                            **sample_kw,
                        )
                    return self._llm.create_chat_completion(
                        messages=messages,
                        max_tokens=eff_max_tokens,
                        **sample_kw,
                    )

                fut = loop.run_in_executor(self._executor, lambda: _run(True))
                await _wait_for_worker(fut)
                result = fut.result()
                text = self._extract_choice_text(result)
                if _grammar is None and output_health.degeneration(text):
                    try:
                        fut2 = loop.run_in_executor(self._executor, lambda: _run(False))
                        await _wait_for_worker(fut2)
                        r2 = fut2.result()
                        t2 = self._extract_choice_text(r2)
                        if t2 and not output_health.degeneration(t2):
                            result, text = r2, t2
                    except Exception:
                        pass
                self._last_used = time.monotonic()
            finally:
                self._lock.release()

            usage = result.get("usage") or {}
            meta = {"usage": usage} if usage else {}
            if pstats:
                meta["prefix_cache"] = dict(pstats)
            text, stripped_tool_calls = split_tool_calls(text)
            if stripped_tool_calls:
                meta["stripped_tool_calls"] = stripped_tool_calls
            if self.strip_reasoning:
                if self.chat_format == "chatml-nothink" and think_allowed:
                    if text and not text.lstrip().lower().startswith("<think"):
                        text = "<think>\n" + text
                text, reasoning = split_reasoning(text)
                if reasoning:
                    meta["reasoning"] = reasoning
                meta["reasoning_chars"] = len(reasoning or "")
            return GenerationResult(model=self.info.name, text=text, meta=meta)
        except Exception as e:
            return GenerationResult(model=self.info.name, text="", error=str(e))

    async def generate_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        max_tokens: int = 1536,
        temperature: Optional[float] = None,
        tool_choice: Any = "auto",
        **_kw,
    ) -> GenerationResult:
        """Tool calling over `create_chat_completion` with prompt-level schema injection
        and `<tool_call>` / Gemma-4 `<|tool_call>` extraction fallback."""
        import json as _json
        import re as _re

        def _prep_tool_messages(msgs: list[dict[str, Any]], tool_defs: list[dict[str, Any]]) -> list[dict[str, Any]]:
            if not tool_defs:
                return msgs
            compact_tools = []
            for t in tool_defs:
                fn = t.get("function") if isinstance(t, dict) else None
                if isinstance(fn, dict) and fn.get("name"):
                    compact_tools.append({
                        "name": fn["name"],
                        "description": fn.get("description", ""),
                        "parameters": fn.get("parameters", {}),
                    })
            tool_block = (
                "You have access to the following tools. Whenever you need to call a tool, "
                "respond with exactly ONE block in this format, then stop immediately (no second block, no repeats):\n"
                '<tool_call>{"name": "TOOL_NAME", "arguments": {"arg": "value"}}</tool_call>\n'
                "Available tools:\n" + _json.dumps(compact_tools, ensure_ascii=False)
            )
            sys_parts: list[str] = []
            convo: list[dict[str, str]] = []
            for m in msgs:
                role = str(m.get("role") or "user").strip().lower()
                content = "" if m.get("content") is None else str(m.get("content"))
                if role == "system":
                    if content.strip():
                        sys_parts.append(content.strip())
                elif role == "assistant":
                    parts = [content.strip()] if content.strip() else []
                    for tc in (m.get("tool_calls") or []):
                        fn = tc.get("function") or {}
                        args = fn.get("arguments", "{}")
                        if isinstance(args, str):
                            try:
                                args = _json.loads(args)
                            except Exception:
                                pass
                        parts.append(
                            "<tool_call>"
                            + _json.dumps({"name": fn.get("name", ""), "arguments": args}, ensure_ascii=False)
                            + "</tool_call>"
                        )
                    body = "\n".join(parts)
                    if convo and convo[-1]["role"] == "assistant":
                        convo[-1]["content"] += "\n" + body
                    else:
                        convo.append({"role": "assistant", "content": body})
                elif role == "tool":
                    tname = m.get("name") or m.get("tool_call_id") or "tool"
                    body = f"[Tool result ({tname})]:\n{content}"
                    if convo and convo[-1]["role"] == "user":
                        convo[-1]["content"] += "\n\n" + body
                    else:
                        convo.append({"role": "user", "content": body})
                else:
                    if convo and convo[-1]["role"] == "user":
                        convo[-1]["content"] += "\n\n" + content
                    else:
                        convo.append({"role": "user", "content": content})
            sys_parts.append(tool_block)
            out: list[dict[str, Any]] = [{"role": "system", "content": "\n\n".join(sys_parts)}]
            out.extend(convo)
            return out

        def _extract_text_tool_calls(raw_text: str, tool_defs: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
            allowed = {
                (t.get("function") or {}).get("name")
                for t in (tool_defs or [])
                if isinstance(t, dict)
            }
            calls: list[dict[str, Any]] = []
            cleaned = raw_text

            def _add_call(name: str, args: Any) -> None:
                if not name or (allowed and name not in allowed):
                    return
                if not isinstance(args, str):
                    args_str = _json.dumps(args if args is not None else {}, ensure_ascii=False)
                else:
                    args_str = args
                calls.append({
                    "id": f"call_{int(time.time() * 1000)}_{len(calls)}",
                    "type": "function",
                    "function": {"name": name, "arguments": args_str},
                })

            def _norm_args(obj: dict) -> Any:
                # Accept both {"name":..,"arguments":{..}} and flat {"name":..,"path":..,"content":..}.
                if "arguments" in obj:
                    return obj["arguments"]
                if "parameters" in obj:
                    return obj["parameters"]
                return {k: v for k, v in obj.items() if k not in ("name", "type", "id")}

            for m in _re.finditer(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", raw_text, _re.DOTALL):
                try:
                    obj = _json.loads(m.group(1))
                    _add_call(str(obj.get("name") or ""), _norm_args(obj))
                    cleaned = cleaned.replace(m.group(0), "", 1)
                except Exception:
                    pass

            if not calls:
                for m in _re.finditer(r"<\|tool_call>call:([A-Za-z0-9_.-]+)(\{.*?\})<tool_call\|>", raw_text, _re.DOTALL):
                    try:
                        body = m.group(2).replace('<|"|>', '"')
                        args = _json.loads(body)
                        _add_call(m.group(1), args)
                        cleaned = cleaned.replace(m.group(0), "", 1)
                    except Exception:
                        pass

            if not calls:
                for m in _re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", raw_text, _re.DOTALL):
                    try:
                        obj = _json.loads(m.group(1))
                        if isinstance(obj, dict) and obj.get("name") in allowed:
                            _add_call(str(obj["name"]), _norm_args(obj))
                            cleaned = cleaned.replace(m.group(0), "", 1)
                    except Exception:
                        pass

            if not calls:
                dec = _json.JSONDecoder(strict=False)
                fixed_quotes = raw_text.replace(r"\'", "'")
                fixed_escapes = _re.sub(r'\\(?!["\\/bfnrtu])', r'\\\\', fixed_quotes)
                def _close_braces(s: str) -> str:
                    # Model sometimes drops trailing '}' (e.g. {"name":..,"arguments":{..} ). Append missing closers.
                    depth, in_str, esc = 0, False, False
                    for ch in s:
                        if in_str:
                            if esc:
                                esc = False
                            elif ch == "\\":
                                esc = True
                            elif ch == '"':
                                in_str = False
                        elif ch == '"':
                            in_str = True
                        elif ch == "{":
                            depth += 1
                        elif ch == "}":
                            depth -= 1
                    if in_str or depth <= 0 or depth > 3:
                        return s
                    return s.rstrip() + "}" * depth

                for candidate in (raw_text, fixed_quotes, fixed_escapes, _close_braces(fixed_escapes)):
                    idx = 0
                    spans: list[tuple[int, int]] = []
                    while idx < len(candidate):
                        if candidate[idx] in "{[":
                            try:
                                obj, end_idx = dec.raw_decode(candidate, idx)
                            except Exception:
                                idx += 1
                                continue
                            items = obj if isinstance(obj, list) else [obj]
                            matched = False
                            for item in items:
                                if isinstance(item, dict) and item.get("name") in allowed:
                                    _add_call(str(item["name"]), _norm_args(item))
                                    matched = True
                            if matched:
                                spans.append((idx, end_idx))
                                idx = end_idx
                                continue
                        idx += 1
                    if calls:
                        if candidate is raw_text:
                            for s, e in reversed(spans):
                                cleaned = cleaned[:s] + cleaned[e:]
                        else:
                            cleaned = ""
                        break

            if not calls and (not allowed or "write" in allowed):
                m_write = _re.search(
                    r'"name"\s*:\s*"write".*?"arguments"\s*:\s*\{(.*)\}\s*\}',
                    raw_text,
                    _re.DOTALL,
                )
                if m_write:
                    inner = m_write.group(1)
                    m_path_first = _re.match(
                        r'\s*"path"\s*:\s*"([^"]+)"\s*,\s*"content"\s*:\s*"(.*)"\s*$',
                        inner,
                        _re.DOTALL,
                    )
                    m_content_first = _re.match(
                        r'\s*"content"\s*:\s*"(.*)"\s*,\s*"path"\s*:\s*"([^"]+)"\s*$',
                        inner,
                        _re.DOTALL,
                    )
                    w_path, w_raw = None, None
                    if m_path_first:
                        w_path, w_raw = m_path_first.group(1), m_path_first.group(2)
                    elif m_content_first:
                        w_raw, w_path = m_content_first.group(1), m_content_first.group(2)
                    if w_path and w_raw is not None:
                        esc_map = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "'": "'", "\\": "\\"}
                        w_content = _re.sub(
                            r"\\(.)",
                            lambda m: esc_map.get(m.group(1), "\\" + m.group(1)),
                            w_raw,
                        )
                        _add_call("write", {"path": w_path, "content": w_content})
                        cleaned = ""

            # Dedupe identical (name, canonical args) calls and cap per-turn fan-out so
            # token-repetition loops cannot emit dozens of copies of the same call.
            _seen: set[tuple[str, str]] = set()
            _uniq: list[dict[str, Any]] = []
            for _c in calls:
                _fn = _c.get("function") or {}
                try:
                    _canon = _json.dumps(_json.loads(_fn.get("arguments") or "{}"), sort_keys=True, ensure_ascii=False)
                except Exception:
                    _canon = str(_fn.get("arguments"))
                _key = (str(_fn.get("name")), _canon)
                if _key in _seen:
                    continue
                _seen.add(_key)
                _uniq.append(_c)
                if len(_uniq) >= 4:
                    break
            calls = _uniq

            return cleaned.strip(), calls

        try:
            clean_msgs = sanitize_openai_messages(messages)
            prompt_msgs = _prep_tool_messages(clean_msgs, tools)
            loop = asyncio.get_event_loop()
            try:
                await asyncio.wait_for(
                    self._lock.acquire(),
                    timeout=(_COLD_LOAD_WAIT if (self._llm is None or self._loading) else 180.0),
                )
            except asyncio.TimeoutError:
                return GenerationResult(
                    model=self.info.name,
                    text="",
                    error=f"{self.info.name} is still busy with a previous request -- try again shortly",
                )

            eff_max_tokens, _ = self._effective_max_tokens(prompt_msgs, max(max_tokens, 6144) if tools else max_tokens, None)
            sample_kw = self._sampling_kwargs(temperature, None)
            try:
                await self._ensure_loaded()

                def _run_tools():
                    kwargs: dict[str, Any] = {
                        "messages": prompt_msgs,
                        "max_tokens": eff_max_tokens,
                        **sample_kw,
                    }
                    return self._llm.create_chat_completion(**kwargs)

                fut = loop.run_in_executor(self._executor, _run_tools)
                await _wait_for_worker(fut)
                result = fut.result()
                self._last_used = time.monotonic()
            finally:
                self._lock.release()

            text, tool_calls, finish_reason = self._extract_choice_message(result)
            usage = result.get("usage") or {}
            meta = {"usage": usage} if usage else {}
            if not tool_calls and text:
                if self.strip_reasoning:
                    text, reasoning = split_reasoning(text)
                    if reasoning:
                        meta["reasoning"] = reasoning
                text, parsed_calls = _extract_text_tool_calls(text, tools)
                if parsed_calls:
                    tool_calls = parsed_calls
                    finish_reason = "tool_calls"
            return GenerationResult(
                model=self.info.name,
                text=text,
                meta=meta,
                tool_calls=tool_calls,
                finish_reason=finish_reason,
            )
        except Exception as e:
            return GenerationResult(model=self.info.name, text="", error=str(e))

    async def generate_stream(
        self,
        prompt: str,
        system: Optional[str] = None,
        max_tokens: int = 1536,
        temperature: Optional[float] = None,
        history: Optional[list] = None,
        grammar=None,
    ):
        """Async generator of text deltas as llama.cpp produces them."""
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        for m in (history or []):
            r = m.get("role", "user")
            messages.append({"role": r if r in ("user", "assistant", "system") else "user",
                             "content": str(m.get("content", ""))})
        messages.append({"role": "user", "content": prompt})
        if self.no_think:
            messages[-1]["content"] += " /no_think"

        _grammar = self._build_grammar(grammar)
        eff_max_tokens, think_allowed = self._effective_max_tokens(messages, max_tokens, _grammar)
        if self.chat_format == "gemma4" and think_allowed and isinstance(grammar, str) and "<think>" in grammar:
            _grammar = None
            eff_max_tokens, think_allowed = self._effective_max_tokens(messages, max_tokens, None)
        _thinking_open = (self.chat_format == "chatml-nothink" and think_allowed)
        sample_kw = self._sampling_kwargs(temperature, _grammar)
        stop_tokens = chatfmt.stop_tokens_for(self.chat_format)
        loop = asyncio.get_event_loop()
        try:
            await asyncio.wait_for(
                self._lock.acquire(),
                timeout=(_COLD_LOAD_WAIT if (self._llm is None or self._loading) else 180.0),
            )
        except asyncio.TimeoutError:
            raise RuntimeError(
                f"{self.info.name} is still busy loading or generating -- try again shortly")

        q: asyncio.Queue = asyncio.Queue()
        stop = threading.Event()
        _DONE = object()
        used_prompt_ref: dict = {"full_prompt": None}

        def _run():
            try:
                full_prompt, pstats = self._prepare_prefix_and_prompt(messages)
                self._last_prefix_stats = pstats
                used_prompt_ref["full_prompt"] = full_prompt
                if full_prompt is not None:
                    it = self._llm.create_completion(
                        prompt=full_prompt,
                        stop=stop_tokens,
                        max_tokens=eff_max_tokens,
                        stream=True,
                        **sample_kw,
                    )
                    for chunk in it:
                        if stop.is_set():
                            break
                        choices = chunk.get("choices") or [{}]
                        delta = choices[0].get("text")
                        if delta:
                            loop.call_soon_threadsafe(q.put_nowait, delta)
                else:
                    for chunk in self._llm.create_chat_completion(
                            messages=messages, max_tokens=eff_max_tokens,
                            stream=True, **sample_kw):
                        if stop.is_set():
                            break
                        choices = chunk.get("choices") or [{}]
                        delta = (choices[0].get("delta") or {}).get("content")
                        if delta:
                            loop.call_soon_threadsafe(q.put_nowait, delta)
            except Exception as e:  # noqa
                loop.call_soon_threadsafe(q.put_nowait, e)
            finally:
                loop.call_soon_threadsafe(q.put_nowait, _DONE)

        fut = None
        self._last_stream_degeneration = None
        self._last_stream_usage = {}
        self._last_prefix_stats = {}
        self._last_stream_reasoning_chars = 0
        self._last_stream_stripped_tool_calls = []
        try:
            await self._ensure_loaded()
            sample_kw.update(self._nothink_logit_bias(think_allowed))
            fut = loop.run_in_executor(self._executor, _run)
            full = ""
            emitted = 0
            close_seen = 0
            completion_tokens = 0
            while True:
                item = await q.get()
                if item is _DONE:
                    break
                if isinstance(item, BaseException):
                    raise item
                full += item
                completion_tokens += 1
                if _grammar is None and completion_tokens % output_health.CHECK_EVERY_TOKENS == 0:
                    reason = output_health.degeneration(full)
                    if reason:
                        self._last_stream_degeneration = reason
                        print(f"[output_health] {self.info.name}: stopped after "
                              f"{completion_tokens} tokens ({reason})", flush=True)
                        break
                if self.strip_reasoning:
                    eff = (
                        "<think>\n" + full
                        if (_thinking_open and not full.lstrip().lower().startswith("<think"))
                        else full
                    )
                    stripped_pairs = _CHANNEL_PAIR_RE.sub("", _THINK_RE.sub("", eff))
                    _unmatched_closes = len(_CLOSE_ANY_RE.findall(stripped_pairs))
                    if _unmatched_closes > close_seen:
                        close_seen = _unmatched_closes
                        emitted = 0
                    visible, _ = split_reasoning(eff, streaming=True)
                else:
                    visible, _ = split_tool_calls(full, streaming=True)
                if len(visible) > emitted:
                    yield visible[emitted:]
                    emitted = len(visible)
            if full:
                _, self._last_stream_stripped_tool_calls = split_tool_calls(full, streaming=False)
            if self.strip_reasoning and full and not self._last_stream_degeneration:
                eff = (
                    "<think>\n" + full
                    if (_thinking_open and not full.lstrip().lower().startswith("<think"))
                    else full
                )
                final_visible, _final_reasoning = split_reasoning(eff, streaming=False)
                self._last_stream_reasoning_chars = len(_final_reasoning or "")
                if len(final_visible) > emitted:
                    yield final_visible[emitted:]
            elif not self.strip_reasoning and full and not self._last_stream_degeneration:
                final_visible, _ = split_tool_calls(full, streaming=False)
                if len(final_visible) > emitted:
                    yield final_visible[emitted:]
            # The health check can break out while the worker is still generating.
            # tokenize() below must not touch the model until it has stopped.
            stop.set()
            await _wait_for_worker(fut)
            self._last_used = time.monotonic()
            try:
                if used_prompt_ref["full_prompt"]:
                    prompt_tokens = len(
                        self._tokenize_like_completion(self._llm, used_prompt_ref["full_prompt"])
                    )
                else:
                    prompt_text = "\n".join(m.get("content", "") for m in messages)
                    prompt_tokens = len(self._llm.tokenize(prompt_text.encode("utf-8")))
            except Exception:
                prompt_tokens = 0
            self._last_stream_usage = {
                "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            }
        finally:
            stop.set()
            try:
                if fut is not None:
                    await _wait_for_worker(fut)  # must be done before we let go of the lock
            finally:
                self._lock.release()

    async def unload(self) -> None:
        """Frees this model's VRAM/RAM (drops the loaded llama.cpp
        instance) without shutting down the executor -- the backend
        stays fully usable, the next generate() call just reloads via
        _ensure_loaded(). Called by magic_core.eviction's idle sweep
        (see server.py's serve()), never automatically after a single
        use -- an idle timeout, not "unload immediately," so a model
        used twice in quick succession doesn't pay reload cost twice."""
        async with self._lock:
            self._drop_mm_handler()
            llm, self._llm = self._llm, None
            self._cvec_keepalive = None
            self._free_llm(llm)

    @staticmethod
    def _free_llm(llm) -> None:
        """Free a dropped Llama's VRAM NOW. llama-cpp-python's Llama sits in
        reference cycles (its ExitStack callbacks), so `self._llm = None` alone
        left the weights on the GPU until a gc pass happened to run -- live
        2026-11-29: after /private/end unloaded the 26B uncensored Gemma its
        6.2 GB stayed allocated with nothing loaded, and the next load failed
        with "Failed to load model from file"."""
        if llm is None:
            return
        try:
            llm.close()
        except Exception:
            pass
        del llm
        import gc
        gc.collect()

    def idle_seconds(self) -> float:
        """0.0 whenever nothing is actually loaded (nothing to evict,
        same as "don't evict" -- the eviction sweep never needs a
        separate is-loaded check), otherwise real elapsed time since
        the last generate()/load."""
        if self._llm is None:
            return 0.0
        return time.monotonic() - self._last_used

    async def close(self) -> None:
        self._drop_mm_handler()
        llm, self._llm = self._llm, None
        self._free_llm(llm)
        self._executor.shutdown(wait=False)

    # ------------------------------------------------------------ vision
    def supports_vision(self) -> bool:
        """True when this model has a usable vision projector configured."""
        return bool(self.mmproj_path) and os.path.isfile(self.mmproj_path) and not self._mm_error

    def native_vision_status(self) -> dict:
        return {"mmproj": self.mmproj_path or "", "offload_to_gpu": self.mmproj_offload,
                "loaded": self._mm_handler is not None, "error": self._mm_error or "",
                "last": dict(self._mm_last)}

    def _drop_mm_handler(self) -> None:
        h, self._mm_handler, self._mm_llm_id = self._mm_handler, None, None
        if h is not None:
            try:
                h._exit_stack.close()   # frees the mtmd context before the model goes
            except Exception:
                pass

    def _mm_handler_for(self, llm):
        if self._mm_handler is not None and self._mm_llm_id == id(llm):
            return self._mm_handler
        self._drop_mm_handler()
        from llama_cpp import llama_chat_format as lcf
        cls = getattr(lcf, "Gemma4ChatHandler", None) if self.chat_format == "gemma4" else None
        cls = cls or getattr(lcf, "MTMDChatHandler")
        self._mm_handler = cls(clip_model_path=self.mmproj_path, verbose=False,
                               use_gpu=self.mmproj_offload)
        self._mm_llm_id = id(llm)
        return self._mm_handler

    async def generate_with_images(
        self,
        prompt: str,
        images: list[bytes],
        system: Optional[str] = None,
        max_tokens: int = 1536,
        temperature: float = 0.2,
        image_mime: str = "image/jpeg",
    ) -> GenerationResult:
        """Look at images with THIS (already-loaded) model through its own
        mmproj -- no second model, no VRAM swap. Same contract as
        VisionBackend.generate_with_images; never raises."""
        import base64
        if not self.supports_vision():
            return GenerationResult(model=self.info.name, text="",
                                    error=self._mm_error or "no vision projector (mmproj) configured")
        content: list[dict] = [
            {"type": "image_url",
             "image_url": {"url": f"data:{image_mime};base64,{base64.b64encode(raw).decode('ascii')}"}}
            for raw in images
        ]
        content.append({"type": "text", "text": prompt})
        messages: list[dict] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": content})
        try:
            async with self._lock:
                await self._ensure_loaded()
                self._last_used = time.monotonic()
                llm = self._llm

                def _run():
                    t0 = time.monotonic()
                    try:
                        handler = self._mm_handler_for(llm)
                        out = handler(llama=llm, messages=messages, max_tokens=max_tokens,
                                      temperature=temperature, stream=False)
                    finally:
                        # the image turn overwrote the KV cache: the next text
                        # turn must not reuse it (prefix snapshots stay valid)
                        self._reset_llm_caches(llm)
                    self._mm_last = {"secs": round(time.monotonic() - t0, 2), "images": len(images)}
                    return out

                loop = asyncio.get_running_loop()
                result = await loop.run_in_executor(self._executor, _run)
                self._last_used = time.monotonic()
            text = (result["choices"][0]["message"]["content"] or "").strip()
            if self.strip_reasoning:
                text = re.sub(r"(?is)<think>.*?</think>", "", text).strip()
            return GenerationResult(model=self.info.name, text=text,
                                    meta={"images": len(images), "native_vision": True, **self._mm_last})
        except Exception as e:
            msg = f"{type(e).__name__}: {e}"
            if isinstance(e, ValueError) and ("mtmd" in str(e) or "Vision is not supported" in str(e)):
                self._mm_error = msg   # projector unusable: callers fall back to the vision swap
            return GenerationResult(model=self.info.name, text="", error=msg)


def build_llama_server_argv(
    entry: dict[str, Any],
    *,
    host: str = "127.0.0.1",
    port: int = 8080,
) -> list[str]:
    """Build canonical `llama-server` CLI args with `--jinja` enabled for native tool calling."""
    argv: list[str] = [
        "llama-server",
        "-m", str(entry.get("model_path") or ""),
        "--host", str(host),
        "--port", str(int(port)),
        "-c", str(int(entry.get("n_ctx", 16384))),
        "-ngl", str(int(entry.get("n_gpu_layers", -1))),
    ]
    if entry.get("jinja", True):
        argv.append("--jinja")
    if entry.get("flash_attn"):
        argv.extend(["-fa", "on"])
    kv = str(entry.get("kv_cache_type") or "").strip()
    if kv and kv != "f16":
        argv.extend(["--cache-type-k", kv, "--cache-type-v", kv])
    if entry.get("mmproj_path"):
        argv.extend(["--mmproj", str(entry["mmproj_path"])])
        if not entry.get("mmproj_offload", False):
            argv.append("--no-mmproj-offload")
    for pat in (entry.get("cpu_tensor_patterns") or []):
        argv.extend(["-ot", f"{pat}=CPU"])
    return argv
