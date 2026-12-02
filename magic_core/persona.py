"""
Gives Magic a persistent identity that's decoupled from whichever
backend model happens to be answering underneath it.

Talking to "magic" always gets the same name, personality, and system
prompt back -- regardless of whether the actual generation came from
your local model or Gemini. Swap `primary_model` in
config/models.yaml and every interaction with "magic" is instantly
backed by a different engine, with zero change to how you talk to it.

It also fails over: if the primary model errors out (API down, local
model crashed, etc.), it automatically tries each fallback in order
before giving up, so Magic staying "up" doesn't depend on any single
backend staying up.
"""
from __future__ import annotations
from typing import Optional

from .backends.base import ModelBackend, ModelInfo, GenerationResult


class PersonaBackend(ModelBackend):
    def __init__(
        self,
        info: ModelInfo,
        primary: ModelBackend,
        fallbacks: Optional[list[ModelBackend]] = None,
        system_prompt: str = "",
        consult_model_names: Optional[list[str]] = None,
        last_resort_model_name: Optional[str] = None,
        consult_sample_rate: float = 0.0,
        deep_uncertainty_check: bool = True,
    ):
        super().__init__(info)
        self.primary = primary
        self.fallbacks = fallbacks or []
        self.system_prompt = system_prompt
        # Names (not instances) of models to consult only when this
        # persona's own answer looks uncertain -- see consult.py.
        self.consult_model_names = consult_model_names or []
        # Only ever tried if NOTHING in consult_model_names came back
        # with a confident answer -- a dedicated final check, not just
        # another name in the same list.
        self.last_resort_model_name = last_resort_model_name
        # Fraction of otherwise-confident answers to consult anyway, purely
        # to keep data flowing into learning_log.jsonl -- see consult.py's
        # seems_uncertain(). An abliterated primary model rarely hedges in
        # words even when it's wrong.
        self.consult_sample_rate = consult_sample_rate
        # When True, an otherwise-confident-looking answer still gets a
        # second LLM "is this actually vague?" check (consult.py's
        # seems_vague) on every turn, and a "vague" verdict fires a full
        # consult. That's one guaranteed extra primary call per message
        # plus a possible specialist load -- fine on roomy hardware, but
        # on an 8GB card with models on an HDD it's the main reason chat
        # stalls for minutes. Set false to keep only the free keyword
        # check (seems_uncertain); consults then fire rarely, on genuine
        # hedging or an explicit consult_sample_rate draw.
        self.deep_uncertainty_check = deep_uncertainty_check
        self._last_stream_backend: Optional[str] = None
        self._last_stream_stripped_tool_calls: list[str] = []

    def _combined_system(self, extra: Optional[str]) -> str:
        if self.system_prompt and extra:
            return f"{self.system_prompt}\n\n{extra}"
        return self.system_prompt or extra or ""

    async def generate(
        self,
        prompt: str,
        system: Optional[str] = None,
        max_tokens: int = 1536,
        temperature: float = 0.7,
        history: Optional[list] = None,
        grammar=None,
    ) -> GenerationResult:
        combined_system = self._combined_system(system)
        candidates = [self.primary] + self.fallbacks
        errors = []

        for backend in candidates:
            try:
                # grammar (GBNF) only reaches the local primary; API
                # fallbacks don't take it, and the loops validate anyway
                kw = {"grammar": grammar} if grammar is not None and backend is self.primary else {}
                result = await backend.generate(
                    prompt, system=combined_system, max_tokens=max_tokens,
                    temperature=temperature, history=history, **kw,
                )
            except TypeError:
                result = await backend.generate(
                    prompt, system=combined_system, max_tokens=max_tokens, temperature=temperature
                )
            if result.ok:
                # Always answer AS Magic -- the caller shouldn't need to
                # know or care which underlying model actually ran. Keep
                # the underlying backend's own meta (e.g. token usage
                # from LlamaCppBackend) rather than discarding it here.
                return GenerationResult(
                    model=self.info.name,
                    text=result.text,
                    meta={**(result.meta or {}),
                          "backed_by": backend.info.name, "failover": backend is not self.primary},
                )
            errors.append(f"{backend.info.name}: {result.error}")

        return GenerationResult(
            model=self.info.name,
            text="",
            error=f"all backends failed -- {'; '.join(errors)}",
        )

    async def generate_stream(
        self,
        prompt: str,
        system: Optional[str] = None,
        max_tokens: int = 1536,
        temperature: float = 0.7,
        history: Optional[list] = None,
    ):
        """Stream deltas from the primary; if it produces nothing before
        failing, fall through to each fallback in turn (their default
        one-chunk stream). Once any text has been yielded a mid-stream
        failure just stops -- we don't re-answer with a second backend on
        top of a partial reply."""
        combined_system = self._combined_system(system)
        self._last_stream_degeneration = None
        self._last_stream_backend = None
        self._last_stream_stripped_tool_calls = []
        last_err: Optional[BaseException] = None
        for backend in [self.primary] + self.fallbacks:
            produced = False
            try:
                try:
                    agen = backend.generate_stream(
                        prompt, system=combined_system, max_tokens=max_tokens,
                        temperature=temperature, history=history)
                except TypeError:
                    agen = backend.generate_stream(
                        prompt, system=combined_system,
                        max_tokens=max_tokens, temperature=temperature)
                async for delta in agen:
                    produced = True
                    yield delta
                _tc = list(getattr(backend, "_last_stream_stripped_tool_calls", None) or [])
                if produced or _tc:
                    self._last_stream_backend = backend.info.name
                    self._last_stream_degeneration = getattr(
                        backend, "_last_stream_degeneration", None)
                    self._last_stream_stripped_tool_calls = _tc
                    return
            except BaseException as e:  # noqa
                last_err = e
                if produced:
                    self._last_stream_backend = backend.info.name
                    self._last_stream_degeneration = getattr(
                        backend, "_last_stream_degeneration", None)
                    return
        if last_err is not None:
            raise last_err

    async def warmup(self) -> None:
        # Only warm the primary eagerly; fallbacks load lazily on first
        # actual use so a healthy primary doesn't pay the cost of loading
        # models it may never need.
        await self.primary.warmup()

    async def close(self) -> None:
        # No-op: the registry owns and closes the underlying backends
        # directly, since they're also registered under their own names.
        return None
