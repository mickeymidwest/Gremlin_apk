"""Tests for:
1. Stripping/intercepting Gemma 4 raw `<|tool_call|>...<tool_call|>` blocks in plain /chat & /chat/stream.
2. Safe read-only inspection routing (`cat`, `ls`, `docker logs`, etc.) and edit confirmation guidance.
3. Action routing for file/container edit requests (`script_fix` + `_ACTION_HINT`).
4. PulseMonitor default baseline accepting port 8765 without spamming alerts.
"""
from __future__ import annotations

import asyncio
import json

from magic_core import intent as intent_mod, pulse as pulse_mod, server
from magic_core.backends.base import GenerationResult, ModelBackend, ModelInfo
from magic_core.backends.llamacpp_backend import (
    LlamaCppBackend,
    split_reasoning,
    split_tool_calls,
)
from magic_core.magic import reply as reply_mod
from magic_core.persona import PersonaBackend
from magic_core.registry import ModelRegistry
from magic_core.router import Router


def test_split_tool_calls_and_reasoning_strip_gemma4_markup():
    raw = '<|channel>thought\nNeed to check disk.\n<channel|><|tool_call|>call:shell_command{command:<|"|>df -h<|"|>}<tool_call|><turn|>'
    vis_tc, calls = split_tool_calls(raw)
    assert "<|tool_call" not in vis_tc and "<tool_call|>" not in vis_tc
    assert "call:shell_command" not in vis_tc
    assert len(calls) == 1 and calls[0].startswith("call:shell_command")

    vis_r, reas = split_reasoning(raw)
    assert vis_r == ""
    assert "Need to check disk." in reas

    # Also handle `<|tool_call>...<tool_call|>` (no pipe before >) and unclosed blocks
    vis_alt, calls_alt = split_tool_calls('Check this:<|tool_call>call:shell_command{cmd:"uname -a"}<tool_call|>')
    assert vis_alt == "Check this:"
    assert len(calls_alt) == 1

    vis_unclosed, calls_unclosed = split_tool_calls('Preamble\n<|tool_call|>call:shell_command{cmd:"ls"')
    assert vis_unclosed == "Preamble"
    assert len(calls_unclosed) == 1

    # Chunked streaming holds back partial tags and never emits tool-call markup
    chunks = [
        "Hi there.\n<|to",
        "ol_call|>call:shell_",
        'command{cmd:<|"|>uptime<|"|>}',
        "<tool_c",
        "all|><tur",
        "n|>",
    ]
    acc = ""
    emitted: list[str] = []
    for ch in chunks:
        acc += ch
        vis, _ = split_reasoning(acc, streaming=True)
        joined = "".join(emitted)
        if len(vis) > len(joined):
            emitted.append(vis[len(joined):])
    vis_end, _ = split_reasoning(acc, streaming=False)
    joined = "".join(emitted)
    if len(vis_end) > len(joined):
        emitted.append(vis_end[len(joined):])
    out = "".join(emitted)
    assert out == "Hi there."
    for bad in ("<|tool_call", "<tool_call|>", "call:shell_command", "<turn|>", "<|\"|>"):
        assert bad not in out


def test_chat_route_never_leaks_raw_cat_docker_compose_tool_call(tmp_path, monkeypatch):
    """Verify `<|tool_call|>call:shell_command{command: "cat /home/mickey/robofuse-stack/docker-compose.yml"}<tool_call|>`
    is never returned raw to the user in `/chat` (both jailed outside-scope and workspace-root read)."""
    monkeypatch.setattr(reply_mod, "_PLAN", False)
    monkeypatch.setattr(reply_mod, "_REVISE", False)
    monkeypatch.setattr(reply_mod, "_GROUNDING_CHECK", False)
    monkeypatch.setattr(reply_mod.look, "wants", lambda *a, **k: [])
    monkeypatch.setattr(reply_mod.look, "workspace_probe", lambda *a, **k: ([], ""))
    monkeypatch.setattr(reply_mod.autoresearch, "should_search", lambda *a, **k: False)
    monkeypatch.setattr(reply_mod.autoresearch, "is_offline_knowledge", lambda *a, **k: True)

    raw_tool_reply = (
        '<|tool_call|>call:shell_command{command: "cat /home/mickey/robofuse-stack/docker-compose.yml"}<tool_call|>'
    )

    class _FakeGemmaBackend(ModelBackend):
        chat_format = "gemma4"
        no_think = False
        default_temperature = 1.0

        def __init__(self):
            super().__init__(ModelInfo(name="gemma4-26b-a4b", kind="local_gguf", footprint_mb=5800))

        async def generate(self, prompt, system=None, max_tokens=1536, temperature=1.0, history=None, grammar=None):
            if "Checked" in prompt or "just ran these read-only commands" in str(history or ""):
                return GenerationResult(model=self.info.name, text="Your compose file defines jellyfin.")
            return GenerationResult(model=self.info.name, text=raw_tool_reply)

    reg = ModelRegistry()
    g_be = _FakeGemmaBackend()
    reg.backends["gemma4-26b-a4b"] = g_be
    reg.backends["magic"] = PersonaBackend(
        ModelInfo(name="magic", kind="persona", display_name="Magic"),
        primary=g_be,
        fallbacks=[],
        system_prompt="sys",
    )

    async def _chat_classify(*a, **k):
        return intent_mod.Intent(action="chat", confidence=1.0)

    monkeypatch.setattr(intent_mod, "classify", _chat_classify)

    loop = server.start_background_loop()
    try:
        app = server.create_app(reg, Router(reg), tmp_path, loop, token="tok", admin_token="adm")
        client = app.test_client()
        resp = client.post(
            "/chat",
            json={"message": "what is in my compose file"},
            headers={"Authorization": "Bearer tok"},
        )
        assert resp.status_code == 200
        data = resp.get_json()
        ans = data["answer"]
        for bad in ("<|tool_call", "<tool_call|>", "call:shell_command"):
            assert bad not in ans
        assert ans.strip()

        # Now verify read-only routing when the target sits in an allowed workspace root
        ws_dir = tmp_path / "robofuse-stack"
        ws_dir.mkdir()
        compose = ws_dir / "docker-compose.yml"
        compose.write_text("services:\n  jellyfin:\n    image: jellyfin/jellyfin\n", encoding="utf-8")
        (tmp_path / "data").mkdir(exist_ok=True)
        (tmp_path / "data" / "workspace_roots.json").write_text(
            json.dumps({"roots": [str(ws_dir)]}), encoding="utf-8"
        )

        class _LocalCatBackend(ModelBackend):
            chat_format = "gemma4"
            no_think = False
            default_temperature = 1.0

            def __init__(self):
                super().__init__(ModelInfo(name="gemma4-26b-a4b", kind="local_gguf", footprint_mb=5800))

            async def generate(self, prompt, system=None, max_tokens=1536, temperature=1.0, history=None, grammar=None):
                return GenerationResult(
                    model=self.info.name,
                    text=f'<|tool_call|>call:shell_command{{command: "cat {compose}"}}<tool_call|>',
                )

        reg.backends["gemma4-26b-a4b"] = _LocalCatBackend()
        reg.backends["magic"] = PersonaBackend(
            ModelInfo(name="magic", kind="persona", display_name="Magic"),
            primary=reg.backends["gemma4-26b-a4b"],
            fallbacks=[],
            system_prompt="sys",
        )
        resp2 = client.post(
            "/chat",
            json={"message": "read my compose file"},
            headers={"Authorization": "Bearer tok"},
        )
        assert resp2.status_code == 200
        ans2 = resp2.get_json()["answer"]
        for bad in ("<|tool_call", "<tool_call|>", "call:shell_command"):
            assert bad not in ans2
        assert "jellyfin/jellyfin" in ans2
    finally:
        loop.call_soon_threadsafe(loop.stop)


def test_plain_chat_answer_intercepts_mutating_tool_call_and_guides_user(tmp_path, monkeypatch):
    monkeypatch.setattr(reply_mod, "_PLAN", False)
    monkeypatch.setattr(reply_mod, "_REVISE", False)
    monkeypatch.setattr(reply_mod, "_GROUNDING_CHECK", False)
    monkeypatch.setattr(reply_mod.look, "wants", lambda *a, **k: [])
    monkeypatch.setattr(reply_mod.look, "workspace_probe", lambda *a, **k: ([], ""))
    monkeypatch.setattr(reply_mod.autoresearch, "should_search", lambda *a, **k: False)
    monkeypatch.setattr(reply_mod.autoresearch, "is_offline_knowledge", lambda *a, **k: True)

    fb_calls = []

    class _RawToolBackend(ModelBackend):
        chat_format = "gemma4"
        no_think = False
        default_temperature = 1.0

        def __init__(self, reply_text: str):
            super().__init__(ModelInfo(name="gemma4-26b-a4b", kind="local_gguf", footprint_mb=5800))
            self._reply_text = reply_text

        async def generate(self, prompt, system=None, max_tokens=1536, temperature=1.0, history=None, grammar=None):
            return GenerationResult(model=self.info.name, text=self._reply_text)

    class _FallbackBackend(ModelBackend):
        def __init__(self):
            super().__init__(ModelInfo(name="gemini", kind="api"))

        async def generate(self, prompt, system=None, max_tokens=1536, temperature=0.7, history=None, grammar=None):
            fb_calls.append(prompt)
            return GenerationResult(model="gemini", text="fallback should not run")

    fb = _FallbackBackend()

    # 1) Mutating shell command -> blocked, never executed, clear confirmation/command guidance
    be_mut = _RawToolBackend('<|tool_call|>call:shell_command{command:<|"|>docker restart jellyfin<|"|>}<tool_call|>')
    res_mut = asyncio.run(reply_mod.answer(be_mut, "restart jellyfin container", str(tmp_path), fallback=fb))
    ans_mut = res_mut["answer"]
    assert res_mut["action_ok"] is True
    assert fb_calls == []
    for bad in ("<|tool_call", "<tool_call|>", "call:shell_command", "<|\"|>"):
        assert bad not in ans_mut
    assert "confirmation" in ans_mut.lower() and "/do" in ans_mut

    # 2) Prose + edit tool-call -> prose kept, raw markup stripped, edit confirmation/command guidance appended
    be_edit = _RawToolBackend(
        'I can update that config for you.\n<|tool_call|>call:edit_file{path:"docker-compose.yml"}<tool_call|>'
    )
    res_edit = asyncio.run(reply_mod.answer(be_edit, "change docker-compose.yml", str(tmp_path), fallback=fb))
    ans_edit = res_edit["answer"]
    assert "I can update that config for you." in ans_edit
    for bad in ("<|tool_call", "<tool_call|>", "call:edit_file"):
        assert bad not in ans_edit
    assert "/override" in ans_edit or "/fix" in ans_edit


def test_plain_chat_stream_and_llamacpp_persona_never_leak_tool_call(tmp_path, monkeypatch):
    monkeypatch.setattr(reply_mod, "_PLAN", False)
    monkeypatch.setattr(reply_mod, "_REVISE", False)
    monkeypatch.setattr(reply_mod, "_GROUNDING_CHECK", False)
    monkeypatch.setattr(reply_mod.look, "wants", lambda *a, **k: [])
    monkeypatch.setattr(reply_mod.look, "workspace_probe", lambda *a, **k: ([], ""))
    monkeypatch.setattr(reply_mod.autoresearch, "should_search", lambda *a, **k: False)
    monkeypatch.setattr(reply_mod.autoresearch, "is_offline_knowledge", lambda *a, **k: True)

    fb_stream_calls = []

    class _FakeFallback(ModelBackend):
        def __init__(self):
            super().__init__(ModelInfo(name="gemini", kind="api"))

        async def generate(self, prompt, system=None, max_tokens=1536, temperature=0.7, history=None, grammar=None):
            fb_stream_calls.append(prompt)
            return GenerationResult(model="gemini", text="fallback ran")

        async def generate_stream(self, prompt, system=None, max_tokens=1536, temperature=0.7, history=None, grammar=None):
            fb_stream_calls.append(prompt)
            yield "fallback ran"

    gguf = tmp_path / "gemma4.gguf"
    gguf.write_bytes(b"gemma4")
    lcpp = LlamaCppBackend(
        ModelInfo(name="gemma4-26b-a4b", kind="local_gguf", footprint_mb=5800),
        str(gguf),
        chat_format="gemma4",
        strip_reasoning=True,
    )

    chunks = [
        "<|channel>thought\nLet me edit that compose file.\n<channel|>",
        "<|tool",
        "_call|>call:edit_file{",
        'path:<|"|>/home/mickey/robofuse-stack/docker-compose.yml<|"|>}',
        "<tool_call|>",
        "<turn|>",
    ]

    class _FakeLlama:
        def tokenize(self, b, add_bos=False, special=False):
            return [1]

        def create_chat_completion(self, messages=None, max_tokens=1536, stream=False, **kw):
            if stream:
                def _gen():
                    for ch in chunks:
                        yield {"choices": [{"delta": {"content": ch}}]}
                return _gen()
            return {
                "choices": [{"message": {"content": "".join(chunks)}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 12, "total_tokens": 22},
            }

    lcpp._llm = _FakeLlama()
    fb = _FakeFallback()
    persona = PersonaBackend(
        ModelInfo(name="magic", kind="persona", display_name="Magic"),
        primary=lcpp,
        fallbacks=[fb],
        system_prompt="sys",
    )

    # Non-stream answer() via LlamaCppBackend -> PersonaBackend
    res_batch = asyncio.run(reply_mod.answer(persona, "add a service to compose", str(tmp_path), fallback=fb))
    assert fb_stream_calls == []
    assert "confirmation" in res_batch["answer"].lower() or "/override" in res_batch["answer"]
    for bad in ("<|tool_call", "<tool_call|>", "call:edit_file", "<|channel>", "<turn|>"):
        assert bad not in res_batch["answer"]

    # Streaming SSE route /chat/stream with chunked tool-call raw backend
    reg = ModelRegistry()
    reg.backends["gemma4-26b-a4b"] = lcpp
    reg.backends["magic"] = persona

    loop = server.start_background_loop()
    try:
        app = server.create_app(reg, Router(reg), tmp_path, loop, token="tok", admin_token="adm")
        client = app.test_client()
        resp = client.post(
            "/chat/stream",
            json={"message": "hello there"},
            headers={"Authorization": "Bearer tok"},
        )
        assert resp.status_code == 200
        frames = [
            json.loads(line[6:])
            for line in resp.get_data(as_text=True).splitlines()
            if line.startswith("data: ")
        ]
    finally:
        loop.call_soon_threadsafe(loop.stop)

    assert fb_stream_calls == []
    deltas = [f["text"] for f in frames if f.get("type") == "delta"]
    done = next(f for f in frames if f.get("type") == "done")
    streamed_text = "".join(deltas)
    assert streamed_text == done["answer"]
    assert "/override" in done["answer"]
    for bad in ("<|tool_call", "<tool_call|>", "call:edit_file", "<|channel>", "<turn|>", "Let me edit"):
        assert bad not in streamed_text
        assert bad not in done["answer"]

    # Direct answer_stream with prose + chunked tool call
    class _RawProseAndToolStream(ModelBackend):
        chat_format = "gemma4"
        no_think = False
        default_temperature = 1.0

        def __init__(self):
            super().__init__(ModelInfo(name="gemma4-26b-a4b", kind="local_gguf", footprint_mb=5800))

        async def generate(self, prompt, system=None, max_tokens=1536, temperature=1.0, history=None, grammar=None):
            return GenerationResult(model=self.info.name, text="")

        async def generate_stream(self, prompt, system=None, max_tokens=1536, temperature=1.0, history=None, grammar=None):
            for ch in [
                "You can check it with df -h.\n",
                "<|tool_call|>call:shell_",
                'command{command:<|"|>df -h<|"|>}',
                "<tool_call|><turn|>",
            ]:
                yield ch

    async def _collect():
        ds = []
        dn = None
        async for k, p in reply_mod.answer_stream(_RawProseAndToolStream(), "disk check", str(tmp_path), fallback=fb):
            if k == "delta":
                ds.append(p)
            elif k == "done":
                dn = p
        return "".join(ds), dn

    streamed2, done2 = asyncio.run(_collect())
    assert streamed2 == done2["answer"]
    assert "You can check it with df -h." in done2["answer"]
    assert "/do" in done2["answer"]
    for bad in ("<|tool_call", "<tool_call|>", "call:shell_command", "<turn|>", "<|\"|>"):
        assert bad not in streamed2
        assert bad not in done2["answer"]


def test_intent_routing_includes_script_fix_for_compose_edits():
    msg = "add watchtower to /home/mickey/robofuse-stack/docker-compose.yml"
    assert intent_mod._ACTION_HINT.search(msg)
    assert "script_fix" in intent_mod._relevant_tool_names(msg)


def test_pulse_default_baseline_accepts_port_8765_without_alerting(tmp_path):
    stat_p = tmp_path / "stat"
    mem_p = tmp_path / "meminfo"
    disk_p = tmp_path / "diskstats"
    therm_d = tmp_path / "thermal"
    (therm_d / "thermal_zone0").mkdir(parents=True)
    net_p = tmp_path / "tcp"

    def _write_proc(ports_hex):
        stat_p.write_text("cpu  100 0 100 800 10 0 0 0 0 0\n")
        mem_p.write_text(
            "MemTotal: 32000000 kB\nMemAvailable: 20000000 kB\n"
            "SwapTotal: 10000000 kB\nSwapFree: 10000000 kB\n"
        )
        disk_p.write_text("   8       0 sda 10 0 20 0 5 0 10 0 0 100 0\n")
        (therm_d / "thermal_zone0" / "temp").write_text("45000")
        rows = ["  sl  local_address rem_address   st"]
        for i, ph in enumerate(ports_hex):
            rows.append(f"   {i}: 0100007F:{ph} 00000000:0000 0A")
        net_p.write_text("\n".join(rows) + "\n")

    mon = pulse_mod.PulseMonitor(
        proc_stat_path=stat_p,
        proc_meminfo_path=mem_p,
        proc_diskstats_path=disk_p,
        thermal_root=therm_d,
        proc_net_paths=(net_p,),
        nvidia_fn=lambda: {"gpu_temp_c": 45.0, "vram_used_mb": 1000.0, "vram_total_mb": 8192.0},
    )

    # Sample 1 before Magic binds 8765 (only SSH port 22 = 0x0016)
    _write_proc(["0016"])
    mon.sample_once(now=10.0)
    assert mon.unacknowledged_alerts() == []

    # Sample 2 after Magic binds 8765 (0x223D): must NOT alert on 8765
    _write_proc(["0016", "223D"])
    mon.sample_once(now=25.0)
    assert mon.unacknowledged_alerts() == []

    # Sample 3 when a genuinely new port 9999 (0x270F) opens: alerts only on 9999
    _write_proc(["0016", "223D", "270F"])
    mon.sample_once(now=40.0)
    alerts = mon.unacknowledged_alerts()
    assert len(alerts) == 1
    assert alerts[0]["kind"] == "listening_port_delta"
    assert alerts[0]["value"] == [9999]
    assert "8765" not in alerts[0]["message"]
