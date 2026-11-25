"""Tests for surgical `/override <path> <change>`, `/override end`, and POST /override/end."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

from magic_core import approvals as approvals_mod, hooks as hooks_mod, runtime_control, server
from magic_core.magic import commands, reply as magic_reply
from magic_core.router import Router


class _SurgicalBackend:
    chat_format = "gemma4"

    def __init__(self, reply_text: str = "", ok: bool = True, error: str | None = None):
        self.reply_text = reply_text
        self.ok = ok
        self.error = error
        self.calls: list[dict] = []

    async def generate(self, prompt, *, system="", max_tokens=2048, temperature=0.1, history=None, **kwargs):
        self.calls.append({"prompt": prompt, "system": system, "max_tokens": max_tokens, "temperature": temperature})

        class _R:
            def __init__(self, text, ok, error):
                self.text = text
                self.ok = ok
                self.error = error
                self.model = "gemma4-26b-a4b"
                self.meta = {}

        return _R(self.reply_text, self.ok, self.error)


class _Reg:
    def __init__(self, be=None):
        self._be = be
        self.raw_config = {"persona": {"primary_model": "gemma4-26b-a4b"}}
        self.backends = {"gemma4-26b-a4b": be} if be is not None else {}

    def get(self, name: str):
        if name in ("magic", "gemma4-26b-a4b"):
            return self._be
        return None

    def primary_model_name(self) -> str:
        return "gemma4-26b-a4b"


def test_override_missing_args_returns_usage_without_llm(tmp_path: Path):
    be = _SurgicalBackend(reply_text="should not be called")
    ctx = commands.CommandContext(
        registry=_Reg(be),
        project_root=str(tmp_path),
        config_path=str(tmp_path / "models.yaml"),
    )
    r1 = asyncio.run(commands.dispatch("/override", ctx))
    r2 = asyncio.run(commands.dispatch("/override magic_core/foo.py", ctx))
    assert r1["ok"] is False and "Usage:" in r1["answer"]
    assert r2["ok"] is False and "Usage:" in r2["answer"]
    assert be.calls == []


def test_override_surgical_edit_applies_diff_and_validates_syntax(tmp_path: Path):
    target = tmp_path / "sample_mod.py"
    target.write_text("def greet(name: str) -> str:\n    return f'hi {name}'\n", encoding="utf-8")

    be = _SurgicalBackend(
        reply_text=(
            "<<<<<<< SEARCH\n"
            "    return f'hi {name}'\n"
            "=======\n"
            "    return f'hello, {name}!'\n"
            ">>>>>>> REPLACE"
        )
    )
    ctx = commands.CommandContext(
        registry=_Reg(be),
        project_root=str(tmp_path),
        config_path=str(tmp_path / "models.yaml"),
    )
    res = asyncio.run(commands.dispatch("/override sample_mod.py change hi to hello", ctx))
    assert res["ok"] is True
    assert res["action"] == "override"
    assert "Applied cleanly (syntax OK)" in res["answer"]
    assert "```diff" in res["answer"]
    assert "-    return f'hi {name}'" in res["answer"]
    assert "+    return f'hello, {name}!'" in res["answer"]
    assert "hello, {name}!" in target.read_text(encoding="utf-8")


def test_override_syntax_error_triggers_exact_byte_rollback(tmp_path: Path):
    target = tmp_path / "broken_check.py"
    orig = b"def calc(x: int) -> int:\n    return x + 1\n"
    target.write_bytes(orig)

    be = _SurgicalBackend(
        reply_text=(
            "<<<<<<< SEARCH\n"
            "    return x + 1\n"
            "=======\n"
            "    return x + (\n"
            ">>>>>>> REPLACE"
        )
    )
    ctx = commands.CommandContext(
        registry=_Reg(be),
        project_root=str(tmp_path),
        config_path=str(tmp_path / "models.yaml"),
    )
    res = asyncio.run(commands.dispatch("/override broken_check.py break syntax", ctx))
    assert res["ok"] is False
    assert "Rolled back" in res["answer"]
    assert target.read_bytes() == orig


def test_override_blocks_traversal_and_sensitive_paths(tmp_path: Path):
    be = _SurgicalBackend(reply_text="should not run")
    ctx = commands.CommandContext(
        registry=_Reg(be),
        project_root=str(tmp_path),
        config_path=str(tmp_path / "models.yaml"),
    )

    # Create sensitive target files inside tmp_path so existence isn't why they fail
    (tmp_path / "data" / "magic").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "magic" / "campaign_test.json").write_text("{}", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=123\n", encoding="utf-8")
    (tmp_path / "local_plugins").mkdir(parents=True, exist_ok=True)
    (tmp_path / "local_plugins" / "private_chat.py").write_text("# private\n", encoding="utf-8")

    for bad_path in (
        "../../etc/passwd",
        "data/magic/campaign_test.json",
        ".env",
        "local_plugins/private_chat.py",
    ):
        res = asyncio.run(commands.dispatch(f"/override {bad_path} overwrite line", ctx))
        assert res["ok"] is False
    assert be.calls == []


def test_override_end_kills_hung_process_group_and_bypasses_chat_lock(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(magic_reply, "_PLAN", False)
    monkeypatch.setattr(magic_reply, "_REVISE", False)
    monkeypatch.setattr(magic_reply, "_GROUNDING_CHECK", False)
    monkeypatch.setattr(magic_reply.look, "wants", lambda *a, **k: [])
    monkeypatch.setattr(magic_reply.autoresearch, "should_search", lambda *a, **k: False)

    runtime_control.reset_cancel()
    epoch0 = runtime_control.begin_turn()

    # Spawn a real long-running process tracked by runtime_control
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    runtime_control.register_process(proc, label="hung_sleep")

    # Add a pending HITL approval in a background thread to confirm it gets auto-denied cleanly
    mgr = approvals_mod.get_manager()
    ap_outcomes: list = []

    def _wait_approval():
        ap_outcomes.append(
            mgr.request_approval(
                tool_name="run_command",
                command_preview="sleep 30",
                reason="test",
                thread_id="t_hang",
                timeout_s=10.0,
            )
        )

    ap_thread = threading.Thread(target=_wait_approval, daemon=True)
    ap_thread.start()
    for _ in range(30):
        if mgr.list_pending():
            break
        time.sleep(0.02)

    try:
        # Simulate a slow / hung streaming turn holding the streaming worker
        class _SlowStreamBe:
            info = type("I", (), {"name": "gemma4-26b-a4b", "kind": "magic", "chat_format": "gemma4"})()
            name = "gemma4-26b-a4b"
            chat_format = "gemma4"
            no_think = False
            fallbacks = []

            async def generate(self, prompt, **kw):
                return type("R", (), {"ok": True, "text": "ok", "model": "gemma4-26b-a4b", "meta": {}})()

            async def generate_stream(self, prompt, **kw):
                yield "partial "
                for _ in range(50):
                    await asyncio.sleep(0.05)
                    yield "tok "

        class _SlowReg:
            raw_config = {"persona": {"primary_model": "gemma4-26b-a4b"}}
            backends = {"gemma4-26b-a4b": _SlowStreamBe()}

            def get(self, name):
                return self.backends["gemma4-26b-a4b"] if name in ("magic", "gemma4-26b-a4b") else None

            def primary_model_name(self):
                return "gemma4-26b-a4b"

        monkeypatch.setenv("MAGIC_STATE_DB", str(tmp_path / "data" / "magic" / "magic_state.db"))
        loop = server.start_background_loop()
        app = server.create_app(_SlowReg(), Router(_SlowReg()), tmp_path, loop, token="tok", admin_token="adm")
        client = app.test_client()
        hdr = {"Authorization": "Bearer tok"}

        try:
            # 1. Start a slow chat/stream request in a background thread
            stream_out: list[str] = []

            def _bg_stream():
                r = client.post("/chat/stream", headers=hdr, json={"message": "tell me a long story"})
                stream_out.append(r.get_data(as_text=True))

            th = threading.Thread(target=_bg_stream, daemon=True)
            th.start()
            time.sleep(0.15)

            # 2. Fire POST /override/end out of band -> completes rapidly & kills sleep(30)
            t0 = time.perf_counter()
            r_kill = client.post("/override/end", headers=hdr, json={"reason": "test kill"})
            elapsed = time.perf_counter() - t0
            assert r_kill.status_code == 200
            body = r_kill.get_json()
            assert body["ok"] is True
            assert elapsed < 3.0
            assert any("hung_sleep" in p for p in body["killed_processes"])
            assert body["cleared_approvals"] >= 1
            ap_thread.join(timeout=2.0)
            assert ap_outcomes and ap_outcomes[0].approved is False
            assert runtime_control.is_cancelled(epoch0)
            assert proc.poll() is not None  # subprocess killed!

            th.join(timeout=3.0)
            assert stream_out and "Aborted by /override end" in stream_out[0]

            # 3. Also test /chat with "/override end" directly
            r_chat_end = client.post("/chat", headers=hdr, json={"message": "/override end"})
            assert r_chat_end.status_code == 200
            assert r_chat_end.get_json()["action"] == "override_end"

            # 4. Next normal turn resets cancel latch automatically and succeeds
            r_next = client.post("/chat", headers=hdr, json={"message": "hi"})
            assert r_next.status_code == 200
            assert "Aborted by /override end" not in r_next.get_json().get("answer", "")
        finally:
            loop.call_soon_threadsafe(loop.stop)
    finally:
        if proc.poll() is None:
            proc.kill()
        runtime_control.unregister_process(proc)
        runtime_control.reset_cancel()
