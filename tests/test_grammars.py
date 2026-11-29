"""GBNF grammar constraints -- the local reliability shield.

A grammar forces the sampler to emit only structurally valid output, so a
weak 7-8B local model can't truncate JSON or wander into prose. Capability
lives in magic_core.backends.grammars; it's threaded through the llama.cpp
backend and the Magic model layer, and accepted-but-ignored by remote
backends (GBNF is local-only).
"""
import asyncio
import inspect

import pytest

import magic_core.backends.llamacpp_backend as backend_mod
from magic_core.backends import grammars
from magic_core.backends.base import ModelInfo

grammars_unavailable = grammars.LlamaGrammar is None


# ---- grammars.compile -------------------------------------------------

def test_compile_none_is_noop():
    assert grammars.compile(None) is None


@pytest.mark.skipif(grammars_unavailable, reason="llama_cpp not installed")
def test_compile_gbnf_string():
    g = grammars.compile(grammars.JSON_OBJECT)
    assert g is not None and type(g).__name__ == "LlamaGrammar"


@pytest.mark.skipif(grammars_unavailable, reason="llama_cpp not installed")
def test_compile_json_schema_dict():
    g = grammars.compile({"type": "object",
                          "properties": {"verdict": {"type": "string"}},
                          "required": ["verdict"]})
    assert g is not None and type(g).__name__ == "LlamaGrammar"


@pytest.mark.skipif(grammars_unavailable, reason="llama_cpp not installed")
def test_compile_is_cached():
    a = grammars.compile(grammars.JSON_OBJECT)
    b = grammars.compile(grammars.JSON_OBJECT)
    assert a is b  # same spec -> same compiled object, not rebuilt per step


@pytest.mark.skipif(grammars_unavailable, reason="llama_cpp not installed")
def test_already_compiled_passes_through():
    g = grammars.compile(grammars.JSON_OBJECT)
    assert grammars.compile(g) is g


def test_malformed_grammar_degrades_to_none(monkeypatch, caplog):
    # A bad grammar must not sink the request -- it falls back to
    # unconstrained generation and logs why. Force from_string to raise.
    if grammars.LlamaGrammar is None:
        pytest.skip("llama_cpp not installed")
    monkeypatch.setattr(grammars.LlamaGrammar, "from_string",
                        staticmethod(lambda *a, **k: (_ for _ in ()).throw(ValueError("bad"))))
    with caplog.at_level("WARNING"):
        assert backend_mod._build_grammar("this is : not ::= valid gbnf <<<") is None
    assert any("GBNF grammar compile failed" in rec.message for rec in caplog.records)


# ---- llama.cpp backend passthrough -----------------------------------

class _FakeLlm:
    def __init__(self, **kwargs):
        self.chat_calls = []

    def create_chat_completion(self, **kwargs):
        self.chat_calls.append(kwargs)
        if kwargs.get("stream"):
            def _chunks():
                yield {"choices": [{"delta": {"content": "ok"}}]}
            return _chunks()
        return {"choices": [{"message": {"content": "ok"}}], "usage": {}}

    def tokenize(self, data: bytes):
        return list(range(len(data.split())))


def _backend(monkeypatch):
    captured = {}
    def _ctor(**kwargs):
        captured["llm"] = _FakeLlm(**kwargs)
        return captured["llm"]
    monkeypatch.setattr(backend_mod, "Llama", _ctor)
    be = backend_mod.LlamaCppBackend(ModelInfo(name="test", kind="local_gguf"),
                                     model_path="/fake/model.gguf")
    return be, captured


def test_generate_without_grammar_omits_the_kwarg(monkeypatch):
    be, cap = _backend(monkeypatch)
    asyncio.run(be.generate("hi"))
    assert "grammar" not in cap["llm"].chat_calls[0]  # no behavior change when unused


@pytest.mark.skipif(grammars_unavailable, reason="llama_cpp not installed")
def test_generate_with_grammar_passes_compiled_grammar(monkeypatch):
    be, cap = _backend(monkeypatch)
    asyncio.run(be.generate("hi", grammar=grammars.JSON_OBJECT))
    call = cap["llm"].chat_calls[0]
    assert "grammar" in call and type(call["grammar"]).__name__ == "LlamaGrammar"


@pytest.mark.skipif(grammars_unavailable, reason="llama_cpp not installed")
def test_stream_with_grammar_passes_compiled_grammar(monkeypatch):
    be, cap = _backend(monkeypatch)
    async def _drain():
        async for _ in be.generate_stream("hi", grammar=grammars.JSON_OBJECT):
            pass
    asyncio.run(_drain())
    call = cap["llm"].chat_calls[0]
    assert "grammar" in call and type(call["grammar"]).__name__ == "LlamaGrammar"


# ---- interface uniformity --------------------------------------------

def test_all_backends_accept_a_grammar_kwarg():
    from magic_core.backends import gemini_backend, openai_backend, base
    for mod, cls in [(base, "ModelBackend"),
                     (gemini_backend, "GeminiBackend"),
                     (openai_backend, "OpenAIBackend"),
                     (backend_mod, "LlamaCppBackend")]:
        klass = getattr(mod, cls, None)
        if klass is None:
            continue
        assert "grammar" in inspect.signature(klass.generate).parameters, cls


def test_backendmodel_threads_grammar_to_backend():
    from magic_core.magic.model import BackendModel
    from magic_core.backends.base import GenerationResult

    class _Rec:
        info = ModelInfo(name="rec", kind="local_gguf")
        last = {}
        async def generate(self, prompt, system=None, max_tokens=4096,
                           temperature=0.3, history=None, grammar=None):
            _Rec.last = {"grammar": grammar}
            return GenerationResult(model="rec", text="{}")

    m = BackendModel(_Rec())
    m.complete([{"role": "user", "content": "hi"}], grammar=grammars.JSON_OBJECT)
    assert _Rec.last["grammar"] is grammars.JSON_OBJECT


def test_react_tools_synced_with_shell_toolhost():
    from magic_core.magic.toolhost import ShellToolHost

    expected = set(ShellToolHost.TOOLS.keys())
    actual = set(grammars.get_react_tools())
    assert expected == actual
    for required in ("multi_edit", "read_files", "find_symbol", "find_callers", "git_diff", "revert_to_best"):
        assert required in actual
        assert f'"{required}"' in grammars.react_turn_grammar(allow_think=False)
    # Also verify forge_tool and forged_* tools are accepted when passed in toolhost.allowed
    g_forged = grammars.react_turn_grammar(list(actual) + ["forge_tool", "forged_helper"], allow_think=False)
    assert '"forge_tool"' in g_forged
    assert '"forged_helper"' in g_forged


def test_react_turn_grammar_allow_think_toggle():
    g_no_think = grammars.react_turn_grammar(allow_think=False)
    g_think = grammars.react_turn_grammar(allow_think=True)
    assert "root    ::= ws turn" in g_no_think
    assert "<think>" not in g_no_think
    assert "<think>" in g_think
    if not grammars_unavailable:
        assert type(grammars.compile(g_no_think)).__name__ == "LlamaGrammar"
        assert type(grammars.compile(g_think)).__name__ == "LlamaGrammar"


@pytest.mark.skipif(grammars_unavailable, reason="llama_cpp not installed")
def test_gemma4_backend_drops_think_gbnf_when_thinking_enabled(monkeypatch):
    captured = {}

    def _ctor(**kwargs):
        captured["llm"] = _FakeLlm(**kwargs)
        return captured["llm"]

    monkeypatch.setattr(backend_mod, "Llama", _ctor)
    be = backend_mod.LlamaCppBackend(
        ModelInfo(name="gemma4-26b-a4b", kind="local_gguf"),
        model_path="/fake/gemma4.gguf",
        chat_format="gemma4",
    )

    # When grammar includes <think> and Gemma 4 thinking is active (" /think"), drop grammar
    g_think = grammars.react_turn_grammar(allow_think=True)
    asyncio.run(be.generate("fix bug /think", system="You are an agent.", grammar=g_think))
    assert "grammar" not in captured["llm"].chat_calls[-1]

    # When allow_think=False (no <think> rule) and thinking disabled, keep grammar
    g_no_think = grammars.react_turn_grammar(allow_think=False)
    asyncio.run(be.generate("fix bug", system="You are an agent.", grammar=g_no_think))
    assert "grammar" in captured["llm"].chat_calls[-1]

