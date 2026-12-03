"""Tests for runtime Docker/Jellyfin verification, obj/ref exclusion, build
session persistence, lessons.md injection, app follow-ups, and SSE progress."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import magic_core.build_lessons as build_lessons
import magic_core.build_project as build_project
import magic_core.build_session as build_session


REPO_ROOT = str(Path(__file__).resolve().parent.parent)


def test_dotnet_artifact_selection_excludes_obj_and_ref(tmp_path):
    proj = tmp_path / "SmartMerge"
    proj.mkdir()
    (proj / "SmartMerge.csproj").write_text("<Project Sdk=\"Microsoft.NET.Sdk\"></Project>")

    # Reference/intermediate DLLs inside obj/ and ref/ must never be picked
    for rel in (
        "obj/Release/net9.0/ref/SmartMerge.dll",
        "obj/Release/net9.0/SmartMerge.dll",
        "bin/Release/net9.0/ref/SmartMerge.dll",
        "bin/Debug/net9.0/SmartMerge.dll",
    ):
        p = proj / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"stub")

    # Without bin/Release runtime dll, falls back to bin/Debug runtime dll (never ref/ or obj/)
    picked_debug = build_project.select_dotnet_artifact(str(proj))
    assert picked_debug is not None
    assert "obj" not in Path(picked_debug).parts
    assert "ref" not in Path(picked_debug).parts
    assert picked_debug.endswith("bin/Debug/net9.0/SmartMerge.dll")

    # Add real bin/Release runtime binary -> must prefer Release
    rel_dll = proj / "bin/Release/net9.0/SmartMerge.dll"
    rel_dll.parent.mkdir(parents=True, exist_ok=True)
    rel_dll.write_bytes(b"real-runtime-dll")
    picked_release = build_project.select_dotnet_artifact(str(proj))
    assert picked_release == str(rel_dll)

    # Remove bin/ completely -> leaving ONLY obj/ and ref/ must return None
    import shutil
    shutil.rmtree(proj / "bin")
    assert build_project.select_dotnet_artifact(str(proj)) is None


def test_lessons_md_detection_and_prompt_injection(tmp_path):
    proj = tmp_path / "jellyfin-smartmerge"
    proj.mkdir()
    (proj / "SmartMerge.csproj").write_text(
        '<Project><PackageReference Include="Jellyfin.Controller" Version="10.11.11" /></Project>'
    )

    stacks = build_lessons.detect_stacks("build jellyfin plugin", str(proj))
    assert "jellyfin" in stacks
    assert "dotnet" in stacks

    lessons = build_lessons.load_stack_lessons(REPO_ROOT, "build jellyfin plugin", str(proj))
    for needle in (
        "BasePluginConfiguration",
        "Jellyfin.Data.Enums",
        "Instance",
        "obj/",
        "meta.json",
        "EmbeddedResource",
        "PrimaryVersionId",
        "DryRun",
    ):
        assert needle in lessons

    # Verify propose_project_patch injects stack lessons into model prompt
    seen_prompts: list[str] = []

    class _DummyRouter:
        async def route(self, model, prompt, system="", max_tokens=0):
            seen_prompts.append(prompt)
            return SimpleNamespace(ok=True, text="--- a/x\n+++ b/x\n", error="")

    asyncio.run(
        build_project.propose_project_patch(
            _DummyRouter(),
            ["coder"],
            "fix jellyfin merge plugin",
            str(proj),
        )
    )
    assert len(seen_prompts) == 1
    assert "BasePluginConfiguration" in seen_prompts[0]
    assert "PrimaryVersionId" in seen_prompts[0]


def test_docker_log_error_triggers_runtime_self_fix_loop(tmp_path, monkeypatch):
    proj = tmp_path / "SmartMerge"
    proj.mkdir()
    (proj / ".git").mkdir()  # unused wait: let's init empty git dir via real git when fixing
    plugin_mount = tmp_path / "jellyfin_plugins" / "SmartMerge"
    plugin_mount.mkdir(parents=True)
    stale_meta = plugin_mount / "meta.json"
    stale_meta.write_text('{"id": "stale"}')

    # Deploy config with zero wait so unit test executes immediately
    (proj / ".magic-deploy.json").write_text(
        json.dumps(
            {
                "type": "jellyfin_plugin",
                "container": "jellyfin",
                "target_dir": str(plugin_mount),
                "clear_meta_json": True,
                "wait_seconds": 0,
            }
        )
    )
    (proj / "SmartMerge.csproj").write_text("<Project></Project>")
    (proj / "Plugin.cs").write_text("// broken")

    runtime_dll = proj / "bin/Release/net9.0/SmartMerge.dll"
    runtime_dll.parent.mkdir(parents=True, exist_ok=True)
    runtime_dll.write_bytes(b"dll-v1")

    ref_dll = proj / "obj/Release/net9.0/ref/SmartMerge.dll"
    ref_dll.parent.mkdir(parents=True, exist_ok=True)
    ref_dll.write_bytes(b"ref-v1")

    # Mock initial apply_patch and git/compile verification
    async def _fake_apply_patch(*a, **kw):
        return {
            "applied": True,
            "committed": True,
            "commit_message": "initial",
            "files_changed": ["Plugin.cs"],
        }

    monkeypatch.setattr(build_project, "apply_patch", _fake_apply_patch)
    monkeypatch.setattr(
        build_project,
        "verify_project",
        lambda root, written=None: {
            "command": "dotnet build -c Release",
            "exit_code": 0,
            "passed": True,
            "stdout": "Build succeeded.",
            "stderr": "",
            "artifact": str(runtime_dll),
        },
    )

    log_calls = {"n": 0}
    restarts: list[list[str]] = []

    def _fake_cmd(cmd, cwd, timeout=180):
        if cmd[:2] == ["docker", "restart"]:
            restarts.append(list(cmd))
            return 0, cmd[2], ""
        if cmd[:2] == ["docker", "logs"]:
            log_calls["n"] += 1
            if log_calls["n"] == 1:
                return (
                    0,
                    "[21:00:00] [INF] Starting Jellyfin\n"
                    "[21:00:02] [ERR] System.BadImageFormatException: Could not load file or assembly 'SmartMerge'",
                    "",
                )
            return (
                0,
                "[21:00:10] [INF] Loaded plugin: SmartMerge 1.0.0.0\n"
                "[21:00:11] [INF] Startup complete",
                "",
            )
        return 0, "", ""

    monkeypatch.setattr(build_project, "_run_subprocess", _fake_cmd)

    fix_prompts: list[str] = []

    class _FixingRouter:
        registry = SimpleNamespace(get=lambda name: None)

        async def route(self, model, prompt, system="", max_tokens=0):
            fix_prompts.append(prompt)
            return SimpleNamespace(
                ok=True,
                text="=== FILE: Plugin.cs ===\n// fixed runtime\n=== END FILE ===\n",
                error="",
            )

    res = asyncio.run(
        build_project.run_build(
            _FixingRouter(),
            str(tmp_path),
            str(proj),
            "Fix Jellyfin SmartMerge plugin",
            ["coder"],
            patch="--- a/Plugin.cs\n+++ b/Plugin.cs\n",
            skip_review=True,
            use_build_loop=False,
            conversation_key="conv-1",
        )
    )

    assert len(restarts) == 2
    assert log_calls["n"] == 2
    assert len(fix_prompts) == 1
    assert "BadImageFormatException" in fix_prompts[0]
    assert not stale_meta.exists()
    assert (plugin_mount / "SmartMerge.dll").read_bytes() == b"dll-v1"
    assert res["applied"] is True
    assert res["verify_passed"] is True
    assert res["deploy_passed"] is True
    assert res["fix_attempts"] == 1

    # Active build session persisted on disk for follow-ups
    build_session._SESSIONS.clear()
    sess = build_session.get_build_session(str(tmp_path), "conv-1")
    assert sess is not None
    assert sess["project_dir"] == str(proj)
    assert sess["artifact_path"] == str(runtime_dll)
    assert sess["deploy_target"]["container"] == "jellyfin"


def test_build_session_persistence_and_app_stream_followups(tmp_path, monkeypatch):
    import magic_core.intent as intent_mod
    import magic_core.server as server
    from magic_core.backends.base import ModelBackend, ModelInfo
    from magic_core.registry import ModelRegistry
    from magic_core.router import Router

    magic_root = tmp_path / "magic"
    magic_root.mkdir()
    proj = tmp_path / "DemoPlugin"
    proj.mkdir()
    (proj / "DemoPlugin.csproj").write_text("<Project></Project>")
    (proj / "Plugin.cs").write_text("// code")
    plugin_mount = tmp_path / "mount"
    plugin_mount.mkdir()
    (plugin_mount / "meta.json").write_text("{}")
    dll = proj / "bin/Release/net9.0/DemoPlugin.dll"
    dll.parent.mkdir(parents=True, exist_ok=True)
    dll.write_bytes(b"demo-dll")

    build_session.record_build_session(
        str(magic_root),
        "Bearer tok",
        project_dir=str(proj),
        goal="Demo Jellyfin plugin",
        files_modified=["Plugin.cs"],
        last_log_output="[ERR] Malfunctioned plugin DemoPlugin",
        artifact_path=str(dll),
        deploy_target={
            "type": "jellyfin_plugin",
            "container": "jellyfin",
            "target_dir": str(plugin_mount),
            "clear_meta_json": True,
            "wait_seconds": 0,
        },
        model_names=["magic"],
    )

    # Mock LLM registry/router (must NEVER be called for plain chat or intent classify!)
    class _Backend(ModelBackend):
        fallbacks = []

        async def generate(self, *a, **kw):
            raise AssertionError("plain chat should not run for follow-up action")

        async def generate_stream(self, *a, **kw):
            raise AssertionError("plain chat stream should not run for follow-up action")
            yield ""

    reg = ModelRegistry()
    reg.backends["magic"] = _Backend(ModelInfo(name="magic", kind="remote"))
    reg.raw_config = {"persona": {"primary_model": "magic"}}

    monkeypatch.setattr(
        intent_mod,
        "classify",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("classify must not run on active session follow-up")),
    )

    # Keep SSE keepalive fast so we can also observe keepalive heartbeat on a slow step
    monkeypatch.setattr(server, "_SSE_KEEPALIVE_INTERVAL_S", 0.05)

    def _slow_logs(container, *, tail=80, timeout=20):
        time.sleep(0.12)
        return {
            "command": f"docker logs --tail {tail} {container}",
            "exit_code": 0,
            "passed": False,
            "error_lines": ["[FTL] DemoPlugin Malfunctioned"],
            "log_output": "[FTL] DemoPlugin Malfunctioned",
        }

    monkeypatch.setattr(build_project, "scan_docker_logs", _slow_logs)

    loop = server.start_background_loop()
    try:
        app = server.create_app(reg, Router(reg), magic_root, loop, token="tok", admin_token="adm")
        client = app.test_client()
        hdr = {"Authorization": "Bearer tok"}

        # 1) "check logs" over /chat/stream -> streams keepalives + activity events + done frame
        resp1 = client.post("/chat/stream", json={"message": "check logs"}, headers=hdr)
        assert resp1.status_code == 200
        raw1 = resp1.get_data(as_text=True)
        assert ": keepalive" in raw1
        frames1 = [json.loads(ln[6:]) for ln in raw1.splitlines() if ln.startswith("data: ")]
        activities1 = [f for f in frames1 if f.get("type") == "activity"]
        assert any("docker logs" in (a.get("label") or "").lower() for a in activities1)
        done1 = next(f for f in frames1 if f.get("type") == "done")
        assert done1["action"] == "build_logs"
        assert done1["action_ok"] is False
        assert "Malfunctioned" in done1["answer"]

        # 2) "redeploy" over /chat/stream -> copies safe DLL, removes meta.json, restarts, checks clean logs
        def _fake_cmd(cmd, cwd, timeout=180):
            if cmd[:2] == ["docker", "restart"]:
                return 0, "jellyfin", ""
            return 0, "", ""

        monkeypatch.setattr(build_project, "_run_subprocess", _fake_cmd)
        monkeypatch.setattr(
            build_project,
            "scan_docker_logs",
            lambda container, tail=80, timeout=20: {
                "command": f"docker logs --tail {tail} {container}",
                "exit_code": 0,
                "passed": True,
                "error_lines": [],
                "log_output": "[INF] Loaded plugin: DemoPlugin",
            },
        )
        resp2 = client.post("/chat/stream", json={"message": "redeploy"}, headers=hdr)
        assert resp2.status_code == 200
        frames2 = [json.loads(ln[6:]) for ln in resp2.get_data(as_text=True).splitlines() if ln.startswith("data: ")]
        done2 = next(f for f in frames2 if f.get("type") == "done")
        assert done2["action"] == "build_redeploy"
        assert done2["action_ok"] is True
        assert not (plugin_mount / "meta.json").exists()
        assert (plugin_mount / "DemoPlugin.dll").read_bytes() == b"demo-dll"

        # 3) "fix that" over /chat/stream -> runs follow-up fix loop + recompile + redeploy + log check
        async def _route_fix(self, model, prompt, system="", max_tokens=0):
            return SimpleNamespace(
                ok=True,
                text="=== FILE: Plugin.cs ===\n// fixed via followup\n=== END FILE ===\n",
                error="",
            )

        monkeypatch.setattr(Router, "route", _route_fix)
        monkeypatch.setattr(
            build_project,
            "verify_project",
            lambda root, written=None: {
                "command": "dotnet build -c Release",
                "exit_code": 0,
                "passed": True,
                "stdout": "Build succeeded.",
                "stderr": "",
                "artifact": str(dll),
            },
        )
        resp3 = client.post("/chat/stream", json={"message": "fix that"}, headers=hdr)
        assert resp3.status_code == 200
        frames3 = [json.loads(ln[6:]) for ln in resp3.get_data(as_text=True).splitlines() if ln.startswith("data: ")]
        done3 = next(f for f in frames3 if f.get("type") == "done")
        assert done3["action"] == "build_fix"
        assert done3["action_ok"] is True
        assert "// fixed via followup" in (proj / "Plugin.cs").read_text()
    finally:
        loop.call_soon_threadsafe(loop.stop)
