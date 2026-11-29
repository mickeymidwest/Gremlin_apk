"""Warm-chat latency pass: background Hive grace + CPU limits, no-kill timeouts
for resident CPU workers, Gemma 4 live-KV reuse, and hidden-thinking ban."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from magic_core import server
from magic_core.backends import cpu_backend
from magic_core.backends.base import GenerationResult, ModelBackend, ModelInfo
from magic_core.backends.llamacpp_backend import LlamaCppBackend
from magic_core.magic import hive as hive_mod
from magic_core.magic import reply as magic_reply
from magic_core.persona import PersonaBackend
from magic_core.registry import ModelRegistry
from magic_core.router import Router


# --- CPU worker: fake process over a real pipe ---------------------------------

class _FakeProc:
    def __init__(self):
        r, w = os.pipe()
        self.stdout = os.fdopen(r, "r", buffering=1)
        self._w = os.fdopen(w, "w", buffering=1)
        self.stdin = SimpleNamespace(write=lambda s: None, flush=lambda: None, close=lambda: None)
        self.pid = os.getpid()

    def poll(self):
        return None

    def reply(self, line: str):
        self._w.write(line + "\n")
        self._w.flush()


def _worker(pinned=False, soft=False):
    be = cpu_backend.CpuChatBackend(ModelInfo(name="w", kind="local_cpu"), model_path="/fake.gguf",
                                    n_ctx=512, pinned=pinned, soft_pinned=soft)
    be.stops = 0
    real_stop = be._stop

    def _stop():
        be.stops += 1
        real_stop()
    be._stop = _stop
    return be


def test_soft_pinned_worker_survives_request_timeout_without_kill():
    be = _worker(soft=True)
    proc = _FakeProc()
    be._proc = proc
    r1 = be._request({"prompt": "slow"}, timeout=0.2)
    assert r1 == {"error": "cpu worker timed out"}
    assert be.stops == 0 and be._proc is proc          # resident process kept
    assert be._stale_reader is not None
    proc.reply('{"text": "late reply to the timed-out request"}')
    proc.reply('{"text": "fresh"}')
    r2 = be._request({"prompt": "next"}, timeout=2.0)
    assert r2 == {"text": "fresh"}                     # late reply drained, protocol in sync
    assert be.stops == 0 and be._stale_reader is None


def test_hard_pinned_classifier_also_survives_timeout():
    be = _worker(pinned=True)
    be._proc = _FakeProc()
    assert be._request({"prompt": "x"}, timeout=0.15)["error"] == "cpu worker timed out"
    assert be.stops == 0 and be._proc is not None


def test_unpinned_worker_is_still_torn_down_on_timeout():
    be = _worker()
    be._proc = _FakeProc()
    assert be._request({"prompt": "x"}, timeout=0.15)["error"] == "cpu worker timed out"
    assert be.stops == 1 and be._proc is None


def test_busy_draining_worker_reports_unavailable_not_killed():
    be = _worker(soft=True)
    be._proc = _FakeProc()
    be._request({"prompt": "slow"}, timeout=0.1)
    r = be._request({"prompt": "again"}, timeout=0.2)   # late reply never arrived
    assert r["error"] == "cpu worker unavailable"
    assert be.stops == 0 and be._proc is not None


def test_cold_load_time_is_excluded_from_request_timeout(monkeypatch):
    be = _worker(soft=True)
    proc = _FakeProc()

    def _slow_ensure(ready_timeout=cpu_backend._READY_TIMEOUT):
        assert ready_timeout == cpu_backend._READY_TIMEOUT   # load gets the full READY budget
        time.sleep(0.4)                                      # longer than the request timeout
        be._proc = proc
        threading.Timer(0.05, lambda: proc.reply('{"text": "after load"}')).start()
        return True

    monkeypatch.setattr(be, "_ensure", _slow_ensure)
    assert be._request({"prompt": "x"}, timeout=0.3) == {"text": "after load"}


def test_background_limits_pin_affinity_and_nice(monkeypatch):
    cpus = sorted(os.sched_getaffinity(0))
    if len(cpus) < 3:
        pytest.skip("needs >=3 CPUs")
    monkeypatch.setenv("MAGIC_CPU_BG_CPUS", "2")
    monkeypatch.setenv("MAGIC_CPU_BG_NICE", "10")
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
    try:
        applied = cpu_backend._apply_bg_limits(child.pid)
        assert applied.get("cpus") == cpus[-2:]
        assert os.sched_getaffinity(child.pid) == set(cpus[-2:])
        assert os.getpriority(os.PRIO_PROCESS, child.pid) >= 10
    finally:
        child.kill()
        child.wait()


# --- Watchdog grace window ------------------------------------------------------

def test_watchdog_waits_out_bg_grace_window(tmp_path, monkeypatch):
    monkeypatch.delenv("MAGIC_WATCHDOG_DELAY_S", raising=False)
    monkeypatch.setenv("MAGIC_BG_GRACE_S", "0.6")

    class _DummyBe(ModelBackend):
        async def generate(self, prompt, system=None, max_tokens=64, temperature=0.5, **kw):
            return GenerationResult(model=self.info.name, text="A" * 80)

    reg = ModelRegistry()
    be = _DummyBe(ModelInfo(name="dummy", kind="local_gguf"))
    reg.backends["dummy"] = be
    reg.backends["magic"] = PersonaBackend(ModelInfo(name="magic", kind="persona", display_name="Magic"),
                                           primary=be, fallbacks=[], system_prompt="sys")
    ran = threading.Event()

    class _FakeHive:
        def watchdog_review(self, _m, _a):
            ran.set()
            return []

    async def _ans(primary, message, root, history="", fallback=None):
        return {"answer": "This is a sufficiently long assistant response for watchdog review.",
                "ok": True, "consulted": False, "from_memory": False,
                "contributors": [], "action": "chat", "action_ok": True}

    monkeypatch.setattr(hive_mod, "build_hive", lambda *a, **k: _FakeHive())
    monkeypatch.setattr(magic_reply, "answer", _ans)
    loop = server.start_background_loop()
    try:
        app = server.create_app(reg, Router(reg), tmp_path, loop, token="tok", admin_token="adm")
        c = app.test_client()
        assert c.post("/chat", json={"message": "hi"}, headers={"Authorization": "Bearer tok"}).status_code == 200
        assert not ran.wait(timeout=0.3), "watchdog must not start inside the grace window"
        assert ran.wait(timeout=3.0)
    finally:
        loop.call_soon_threadsafe(loop.stop)


# --- Gemma 4: hidden-thinking ban + live KV reuse --------------------------------

class _GemmaLlama:
    """Fake llama: special tokens map to single ids; plain text 1 token/char."""
    _SPECIAL = {"<|channel>": 100, "<|think|>": 98}

    def __init__(self):
        self.calls: list[dict] = []
        self.n_tokens = 0
        self.input_ids: list[int] = []
        self._is_recurrent = False
        self._is_hybrid = False
        self.context_params = SimpleNamespace(swa_full=True)
        self._model = SimpleNamespace(add_bos_token=lambda: False)
        self.loads = 0

    @property
    def _input_ids(self):
        return self.input_ids[: self.n_tokens]

    def tokenize(self, raw: bytes, add_bos: bool = True, special: bool = True):
        s = raw.decode()
        if s in self._SPECIAL:
            return [self._SPECIAL[s]]
        return [ord(ch) for ch in s]

    def reset(self):
        self.n_tokens = 0

    def eval(self, tokens):
        self.input_ids = list(tokens)
        self.n_tokens = len(tokens)

    def save_state(self):
        return SimpleNamespace(n_tokens=self.n_tokens, llama_state_size=64, llama_state=b"x" * 64)

    def load_state(self, _s):
        self.loads += 1

    def create_completion(self, **kw):
        self.calls.append(kw)
        toks = self.tokenize(kw["prompt"].encode())
        self.input_ids, self.n_tokens = toks, len(toks)
        return {"choices": [{"text": "Blue."}],
                "usage": {"prompt_tokens": len(toks), "completion_tokens": 2, "total_tokens": len(toks) + 2}}


def _gemma(tmp_path):
    gguf = tmp_path / "g.gguf"
    gguf.write_bytes(b"x")
    be = LlamaCppBackend(ModelInfo(name="gemma4-26b-a4b", kind="local_gguf"), model_path=str(gguf),
                         n_ctx=16384, n_gpu_layers=-1, chat_format="gemma4", kv_cache_type="q8_0")
    be._llm = _GemmaLlama()
    return be


SYS = "You are Magic. " * 40   # long enough to be an R5 static prefix


@pytest.fixture
def r5(monkeypatch):
    from magic_core import prefix_cache
    monkeypatch.setenv("MAGIC_PREFIX_CACHE", "1")
    prefix_cache.get_prefix_cache().clear()
    yield
    prefix_cache.get_prefix_cache().clear()


def test_casual_gemma_turn_bans_hidden_thinking(tmp_path, r5):
    be = _gemma(tmp_path)
    r = asyncio.run(be.generate("name one color", system=SYS, max_tokens=256))
    assert r.ok and r.text == "Blue."
    assert be._llm.calls[-1]["logit_bias"] == {100: -100.0, 98: -100.0}
    assert r.meta["reasoning_chars"] == 0


def test_explicit_think_turn_keeps_thinking_tokens(tmp_path, r5):
    be = _gemma(tmp_path)
    asyncio.run(be.generate("prove it carefully /think", system=SYS, max_tokens=256))
    assert "logit_bias" not in be._llm.calls[-1]


def test_casual_gate_is_off_for_gemma_casual_message():
    class _G:
        chat_format = "gemma4"
        info = SimpleNamespace(name="gemma4-26b-a4b")
    assert magic_reply._should_think_for("name one color", _G()) is False


def test_second_turn_reuses_live_kv_instead_of_restoring_r5(tmp_path, r5):
    be = _gemma(tmp_path)
    hist = [{"role": "user", "content": "Today's date is Saturday."}, {"role": "assistant", "content": "Noted."}]
    asyncio.run(be.generate("first", system=SYS, history=hist))
    assert be._last_prefix_stats.get("prefix_cache_hit") is False      # R5 miss -> saved
    hist2 = hist + [{"role": "user", "content": "Earlier in this conversation:\nfirst"},
                    {"role": "assistant", "content": "Got it."}]
    r2 = asyncio.run(be.generate("second", system=SYS, history=hist2))
    st = r2.meta["prefix_cache"]
    assert st["prefix_cache_hit"] is True and st.get("prefix_live_reuse") is True
    assert be._llm.loads == 0                                           # no reset+load_state
    assert st["prefix_cached_tokens"] > 0


def test_hybrid_model_falls_back_to_r5_restore(tmp_path, r5):
    be = _gemma(tmp_path)
    be._llm._is_hybrid = True
    asyncio.run(be.generate("first", system=SYS))
    r2 = asyncio.run(be.generate("second", system=SYS))
    assert r2.meta["prefix_cache"].get("prefix_live_reuse") is None
    assert be._llm.loads == 1
