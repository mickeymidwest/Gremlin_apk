"""unload() must free a model's VRAM immediately (Llama.close + gc), not
whenever a gc pass happens to run -- otherwise swapping two big models on the
8 GB card fails with "Failed to load model from file" (live 2026-11-29)."""
import asyncio

from magic_core.backends.base import ModelInfo
from magic_core.backends.llamacpp_backend import LlamaCppBackend


class _FakeLlm:
    def __init__(self):
        self.closed = 0
        self._cycle = self          # a reference cycle, like Llama's ExitStack callbacks

    def close(self):
        self.closed += 1


def test_unload_closes_the_llama_instance():
    be = LlamaCppBackend(ModelInfo(name="m", kind="local"), model_path="m.gguf")
    llm = _FakeLlm()
    be._llm = llm
    asyncio.run(be.unload())
    assert be._llm is None and llm.closed == 1


def test_unload_tolerates_objects_without_close_and_double_unload():
    be = LlamaCppBackend(ModelInfo(name="m", kind="local"), model_path="m.gguf")
    be._llm = object()
    asyncio.run(be.unload())
    asyncio.run(be.unload())
    assert be._llm is None


def test_close_frees_too():
    be = LlamaCppBackend(ModelInfo(name="m", kind="local"), model_path="m.gguf")
    llm = _FakeLlm()
    be._llm = llm
    asyncio.run(be.close())
    assert llm.closed == 1
