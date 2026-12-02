"""Tests for `/do` docker bwrap handling, log tail capping, multi-file oracle tracking,
and graceful partial-findings degradation on step-budget exhaustion."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from magic_core import bwrap_sandbox as bws
from magic_core.magic import commands, do_oracle as oracle
from magic_core.magic.battle import run_battle
from magic_core.magic.model import ScriptedModel
from magic_core.magic.toolhost import ShellToolHost as ToolHost, ToolCall
from magic_core.magic.types import Task


def test_readonly_docker_blocks_mutations_caps_logs_and_binds_socket(tmp_path, monkeypatch):
    host = ToolHost(tmp_path, readonly=True)

    # Mutating docker / compose subcommands are blocked in readonly mode
    for bad_cmd in (
        "docker restart jellyfin",
        "docker exec jellyfin ls",
        "docker compose down",
        "docker compose up -d",
    ):
        r = host.run(ToolCall(name="run_shell", args={"cmd": bad_cmd}))
        assert not r.ok and "read-only mode" in r.output

    # Unbounded `docker logs` gets `--tail 80` and drops `-f`/`--follow`
    seen_cmds = []
    seen_bind = []

    def _fake_readonly_shell(cmd, *, cwd, env=None, timeout=60.0, home=None, bind_docker_sock=False):
        seen_cmds.append(cmd)
        seen_bind.append(bind_docker_sock)
        if "broken" in cmd:
            return SimpleNamespace(
                returncode=1,
                stdout="",
                stderr="Cannot connect to the Docker daemon at unix:///var/run/docker.sock",
            )
        return SimpleNamespace(returncode=0, stdout="line1\nline2\n", stderr="")

    monkeypatch.setattr(bws, "HAVE_BWRAP", True)
    monkeypatch.setattr(bws, "run_readonly_shell", _fake_readonly_shell)

    r_logs = host.run(ToolCall(name="run_shell", args={"cmd": "docker logs -f jellyfin"}))
    assert r_logs.ok
    assert seen_cmds[-1] == "docker logs --tail 80 jellyfin"
    assert seen_bind[-1] is True

    # Inaccessible docker.sock surfaces an immediate non-retry hint
    r_err = host.run(ToolCall(name="run_shell", args={"cmd": "docker logs broken"}))
    assert not r_err.ok
    assert "do NOT retry docker commands" in r_err.output

    # Explicit docker.sock bind in readonly_jail_argv only when bind_docker_sock=True
    sock = tmp_path / "docker.sock"
    sock.write_text("")
    monkeypatch.setattr(bws, "_docker_socket_paths", lambda: [str(sock)])
    argv_plain = bws.readonly_jail_argv("df -h", str(tmp_path), home=str(tmp_path))
    assert "--bind" not in argv_plain
    argv_docker = bws.readonly_jail_argv("docker ps", str(tmp_path), home=str(tmp_path), bind_docker_sock=True)
    idx = argv_docker.index("--bind")
    assert argv_docker[idx : idx + 3] == ["--bind", str(sock), str(sock)]


def test_do_oracle_tracks_multifile_readonly_tools(tmp_path):
    (tmp_path / "a.yml").write_text("port: 8096\n", encoding="utf-8")
    (tmp_path / "b.yml").write_text("port: 5055\n", encoding="utf-8")

    model = ScriptedModel([
        'ACTION: read_file\n```json\n{"path": "a.yml"}\n```',
        'ACTION: read_file\n```json\n{"path": "b.yml"}\n```',
        "DONE\n`a.yml` uses port 8096 and `b.yml` uses port 5055.",
    ])
    tr = run_battle(
        Task(id="do", prompt="check ports in a.yml and b.yml"),
        str(tmp_path),
        model,
        skills=[],
        facts=[],
        step_budget=6,
        plan=False,
        readonly=True,
        on_done=oracle.on_done_for("check ports in a.yml and b.yml"),
    )
    assert "8096" in tr.final_message and "5055" in tr.final_message
    assert oracle.check(tr.final_message, oracle.probes_from_transcript(tr)).passed


def test_do_failing_probe_and_step_budget_returns_partial_verified_findings(tmp_path, monkeypatch):
    (tmp_path / "docker-compose.yml").write_text("services:\n  jellyfin:\n    ports:\n      - 8096:8096\n")

    monkeypatch.setattr(bws, "HAVE_BWRAP", True)
    monkeypatch.setattr(
        bws,
        "run_readonly_shell",
        lambda cmd, **kw: SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="permission denied while trying to connect to the Docker daemon socket",
        ),
    )

    # Step 1: read_file succeeds; Step 2: docker ps fails; Step 3: bogus DONE rejected with hint;
    # Step 4: second bogus DONE rejected with FINAL HINT -> exhausts step_budget=4 cleanly.
    model = ScriptedModel([
        'ACTION: read_file\n```json\n{"path": "docker-compose.yml"}\n```',
        'ACTION: run_shell\n```json\n{"cmd": "docker ps"}\n```',
        "DONE\n`free -h` says 999 GB.",
        "DONE\n`free -h` says 888 GB.",
    ])
    tr = run_battle(
        Task(id="do", prompt="check jellyfin container and compose port"),
        str(tmp_path),
        model,
        skills=[],
        facts=[],
        step_budget=4,
        plan=False,
        readonly=True,
        on_done=oracle.on_done_for("check jellyfin container and compose port"),
    )

    assert "step budget exhausted" not in tr.final_message
    assert "Partial verified findings" in tr.final_message
    assert "8096:8096" in tr.final_message
    assert oracle.check(tr.final_message, oracle.probes_from_transcript(tr)).passed

    # Also verify `/do` command handler marks partial verified output as verified=True
    from magic_core.magic.commands import CommandContext, dispatch

    class _FakeReg:
        def primary_model_name(self):
            return "magic"

        def get(self, name):
            class _BE:
                info = SimpleNamespace(name="gemma4-26b-a4b")
                async def generate(self, *a, **k):
                    return None
            return _BE()

    import magic_core.magic.battle as battle_mod

    monkeypatch.setattr(battle_mod, "run_battle", lambda *a, **k: tr)
    ctx = CommandContext(
        project_root=str(tmp_path),
        config_path=str(tmp_path / "models.yaml"),
        router=None,
        registry=_FakeReg(),
        loop=asyncio.new_event_loop(),
    )
    try:
        res = asyncio.run(dispatch("/do check jellyfin container", ctx))
    finally:
        ctx.loop.close()
    assert res["ok"] is True
    assert res["verified"] is True
    assert "8096:8096" in res["answer"]
    assert "step budget exhausted" not in res["answer"]


def test_do_preserves_fenced_yaml_and_rejects_trailing_colon_blank_reply(tmp_path, monkeypatch):
    from magic_core.magic import battle as battle_mod
    from magic_core.magic.commands import CommandContext, dispatch

    compose = tmp_path / "docker-compose.yml"
    compose.write_text(
        'services:\n  bridge:\n    image: robofuse-bridge:latest\n    user: "1000:1000"\n',
        encoding="utf-8",
    )

    # 1) _trim_to_first_action must keep fenced YAML blocks after blank lines AND `user:` keys inside fences
    raw_done = (
        "DONE\n"
        f"The contents of {compose} are:\n\n"
        "```yaml\n"
        "services:\n"
        "  bridge:\n"
        "    image: robofuse-bridge:latest\n"
        '    user: "1000:1000"\n'
        "```\n"
        "user: RESULT (ok): fake"
    )
    trimmed = battle_mod._trim_to_first_action(raw_done)
    kind, _, final_msg = battle_mod._parse_turn(trimmed)
    assert kind == "done"
    assert "robofuse-bridge:latest" in final_msg
    assert 'user: "1000:1000"' in final_msg
    assert "fake" not in final_msg

    # 2) on_done oracle rejects trailing-colon blank reply and prompts retry; 2nd DONE with real YAML passes
    monkeypatch.setattr(bws, "HAVE_BWRAP", False)
    model = ScriptedModel([
        f'ACTION: run_shell\n```json\n{{"cmd": "cat {compose}"}}\n```',
        f"DONE\nThe contents of {compose} are:",  # hollow trailing-colon reply -> rejected by on_done!
        (
            f"DONE\nThe contents of {compose} are:\n\n"
            "```yaml\nservices:\n  bridge:\n    image: robofuse-bridge:latest\n```\n"
        ),
    ])
    tr = run_battle(
        Task(id="do", prompt=f"cat {compose}"),
        str(tmp_path),
        model,
        skills=[],
        facts=[],
        step_budget=6,
        plan=False,
        readonly=True,
        on_done=oracle.on_done_for(f"cat {compose}"),
    )
    notes = [s.content for s in tr.steps if s.kind == "note"]
    assert any("ends with ':'" in n for n in notes)
    assert "robofuse-bridge:latest" in tr.final_message

    # 3) Even if a mocked battle returned a trailing-colon reply, /do appends bounded probe output
    hollow_tr = run_battle(
        Task(id="do", prompt=f"show contents of {compose}"),
        str(tmp_path),
        ScriptedModel([
            f'ACTION: run_shell\n```json\n{{"cmd": "cat {compose}"}}\n```',
            f"DONE\nThe contents of {compose} are:",
        ]),
        skills=[],
        facts=[],
        step_budget=4,
        plan=False,
        readonly=True,
        on_done=None,
    )

    class _FakeReg:
        def primary_model_name(self):
            return "magic"

        def get(self, name):
            class _BE:
                info = SimpleNamespace(name="gemma4-26b-a4b")
                async def generate(self, *a, **k):
                    return None
            return _BE()

    monkeypatch.setattr(battle_mod, "run_battle", lambda *a, **k: hollow_tr)
    ctx = CommandContext(
        project_root=str(tmp_path),
        config_path=str(tmp_path / "models.yaml"),
        router=None,
        registry=_FakeReg(),
        loop=asyncio.new_event_loop(),
    )
    try:
        res = asyncio.run(dispatch(f"/do show contents of {compose}", ctx))
    finally:
        ctx.loop.close()
    assert res["ok"] is True
    assert res["verified"] is True
    assert "robofuse-bridge:latest" in res["answer"]
    assert 'user: "1000:1000"' in res["answer"]


def test_do_docker_logs_bounded_without_step_budget_exhaustion(tmp_path, monkeypatch):
    monkeypatch.setattr(bws, "HAVE_BWRAP", True)
    seen = []

    def _fake_ro_shell(cmd, **kw):
        seen.append(cmd)
        logs = "\n".join(f"2026-12-02 INFO bridge line {i}" for i in range(1, 25))
        return SimpleNamespace(returncode=0, stdout=logs, stderr="")

    monkeypatch.setattr(bws, "run_readonly_shell", _fake_ro_shell)
    model = ScriptedModel([
        'ACTION: run_shell\n```json\n{"cmd": "docker logs bridge"}\n```',
        "DONE\nRecent `docker logs bridge` output:\n\n```\n2026-12-02 INFO bridge line 24\n```",
    ])
    tr = run_battle(
        Task(id="do", prompt="check docker logs bridge"),
        str(tmp_path),
        model,
        skills=[],
        facts=[],
        step_budget=8,
        plan=False,
        readonly=True,
        on_done=oracle.on_done_for("check docker logs bridge"),
    )
    assert seen == ["docker logs --tail 80 bridge"]
    assert "step budget exhausted" not in tr.final_message
    assert "bridge line 24" in tr.final_message
    assert oracle.check(tr.final_message, oracle.probes_from_transcript(tr), "check docker logs bridge").passed


def test_chat_stream_slash_command_emits_sse_keepalives_and_delivers_answer(tmp_path, monkeypatch):
    import json
    from magic_core import server
    from magic_core.backends.base import ModelBackend, ModelInfo
    from magic_core.registry import ModelRegistry
    from magic_core.router import Router

    class _StubBackend(ModelBackend):
        async def generate(self, *a, **k):
            raise AssertionError("plain LLM generate should not run for /do stream dispatch")

        async def generate_stream(self, *a, **k):
            raise AssertionError("plain LLM stream should not run for /do stream dispatch")
            yield ""

    reg = ModelRegistry()
    reg.backends["magic"] = _StubBackend(ModelInfo(name="magic", kind="local"))

    calls = []

    async def _slow_dispatch(msg, ctx):
        calls.append(msg)
        await asyncio.sleep(0.22)
        return {
            "ok": True,
            "cmd": "do",
            "answer": "services:\n  bridge:\n    image: robofuse-bridge:latest",
            "verified": True,
            "web": False,
        }

    monkeypatch.setattr(server, "_SSE_KEEPALIVE_INTERVAL_S", 0.05)
    monkeypatch.setattr(commands, "dispatch", _slow_dispatch)

    loop = server.start_background_loop()
    try:
        app = server.create_app(reg, Router(reg), tmp_path, loop, token="tok", admin_token="adm")
        client = app.test_client()
        resp = client.post(
            "/chat/stream",
            json={"message": "/do inspect /home/mickey/robofuse-stack/docker-compose.yml"},
            headers={"Authorization": "Bearer tok"},
        )
        assert resp.status_code == 200
        raw = resp.get_data(as_text=True)
    finally:
        loop.call_soon_threadsafe(loop.stop)

    assert calls == ["/do inspect /home/mickey/robofuse-stack/docker-compose.yml"]
    assert raw.count(": keepalive") >= 2
    frames = [
        json.loads(line[6:])
        for line in raw.splitlines()
        if line.startswith("data: ")
    ]
    deltas = "".join(f.get("text", "") for f in frames if f.get("type") == "delta")
    done = next(f for f in frames if f.get("type") == "done")
    assert "robofuse-bridge:latest" in deltas
    assert "robofuse-bridge:latest" in done["answer"]
    assert done.get("verified") is True


def test_do_direct_read_bypasses_llm_and_do_battle_isolates_thinking(tmp_path, monkeypatch):
    from magic_core.magic import battle as battle_mod
    from magic_core.magic.commands import CommandContext, dispatch

    monkeypatch.setattr(bws, "HAVE_BWRAP", False)
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  bridge:\n    image: robofuse-bridge:latest\n", encoding="utf-8")

    class _NoCallReg:
        def primary_model_name(self):
            return "magic"

        def get(self, name):
            class _BE:
                info = SimpleNamespace(name="gemma4-26b-a4b")

                async def generate(self, *a, **k):
                    raise AssertionError("direct /do cat should not call LLM generate")

            return _BE()

    ctx = CommandContext(
        project_root=str(tmp_path),
        config_path=str(tmp_path / "models.yaml"),
        router=None,
        registry=_NoCallReg(),
        loop=asyncio.new_event_loop(),
    )
    try:
        direct_res = asyncio.run(dispatch(f"/do cat {compose}", ctx))
    finally:
        ctx.loop.close()

    assert direct_res["ok"] is True
    assert direct_res["verified"] is True
    assert "robofuse-bridge:latest" in direct_res["answer"]

    captured = {}

    def _fake_battle(*args, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(steps=[], final_message="Checked compose config.", status="done")

    monkeypatch.setattr(battle_mod, "run_battle", _fake_battle)
    ctx2 = CommandContext(
        project_root=str(tmp_path),
        config_path=str(tmp_path / "models.yaml"),
        router=None,
        registry=_NoCallReg(),
        loop=asyncio.new_event_loop(),
    )
    try:
        inspect_res = asyncio.run(dispatch("/do inspect compose and check logs", ctx2))
    finally:
        ctx2.loop.close()

    assert inspect_res["ok"] is True
    assert captured["static_system"] is True
    assert captured["think"] is False
    assert captured["skills"] == []
    assert captured["facts"] == []
    assert captured["step_budget"] == 8
    assert captured["max_tokens"] == 1024
    assert "repo_map" in captured["exclude_tools"]

    # _initial_scout must skip full-tree repo_map/grep when readonly=True
    ro_host = ToolHost(tmp_path, readonly=True, exclude_tools=commands._DO_EXCLUDE_TOOLS)
    assert "repo_map" not in ro_host.allowed
    assert battle_mod._initial_scout(Task(id="do", prompt="inspect compose"), str(tmp_path), ro_host) == ""
