"""Tests for `magic build` CLI parsing, folder normalization, truncation detection,
real project verification, and compile-and-fix retry loops."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import main as main_mod
from magic_core import build_project
from magic_core.backends.base import GenerationResult


def test_parse_build_cli_args_flags_any_position_and_sanitization(capsys):
    for argv in (
        ["--apply", "smoke-test-cli", "Create a CLI"],
        ["smoke-test-cli", "--apply", "Create a CLI"],
        ["smoke-test-cli", "Create a CLI", "--apply"],
    ):
        parsed = main_mod.parse_build_cli_args(argv)
        assert parsed is not None
        assert parsed["name"] == "smoke-test-cli"
        assert parsed["goal"] == "Create a CLI"
        assert parsed["do_apply"] is True

    # Omitted folder name derives a valid slug from goal
    omitted = main_mod.parse_build_cli_args(["--apply", "Create a minimal Python CLI"])
    assert omitted is not None
    assert omitted["do_apply"] is True
    assert omitted["name"] and all(c.isalnum() or c in "-_" for c in omitted["name"])
    assert omitted["goal"] == "Create a minimal Python CLI"

    # Dots/slashes/spaces normalize cleanly; path traversal is refused
    dotted = main_mod.parse_build_cli_args(["Jellyfin.Plugin.SmartMerge", "Merge versions"])
    assert dotted is not None and dotted["name"] == "jellyfin-plugin-smartmerge"

    slashed = main_mod.parse_build_cli_args(["my/cool app", "Do thing"])
    assert slashed is not None and slashed["name"] == "my-cool-app"

    assert main_mod.parse_build_cli_args(["../escape", "Do thing"]) is None

    # Missing args returns None with usage message (no IndexError)
    assert main_mod.parse_build_cli_args([]) is None
    assert "usage:" in capsys.readouterr().out.lower()


def test_find_truncated_file_blocks_and_run_build_completes_truncated_patch(tmp_path):
    trunc = (
        "=== FILE: app.py ===\n"
        "def hi():\n"
        "    return 'ok'\n"
        "=== END FILE ===\n\n"
        "=== FILE: test_app.py ===\n"
        "import app\n"
        "def test_hi():\n"  # missing === END FILE ===
    )
    assert build_project.find_truncated_file_blocks(trunc) == ["test_app.py"]

    calls = []

    class _RepairRouter:
        async def route(self, model_name, prompt, system=None, max_tokens=4096):
            calls.append((model_name, prompt))
            return GenerationResult(
                model=model_name,
                text=(
                    "=== FILE: test_app.py ===\n"
                    "import app\n"
                    "def test_hi():\n"
                    "    assert app.hi() == 'ok'\n"
                    "=== END FILE ===\n"
                ),
            )

    target = tmp_path / "proj_trunc"
    res = asyncio.run(
        build_project.run_build(
            router=_RepairRouter(),
            magic_root=str(tmp_path),
            target_root=str(target),
            goal="greeting cli",
            model_names=["m"],
            patch=trunc,
            skip_review=True,
            use_build_loop=False,
        )
    )
    assert len(calls) == 1
    assert res["applied"] is True
    assert res["verify_passed"] is True
    assert res["verify_exit_code"] == 0
    assert (target / "app.py").is_file()
    assert (target / "test_app.py").is_file()


def test_run_build_self_fix_loop_retries_failing_test_until_passing(tmp_path):
    bad_initial = (
        "=== FILE: calc.py ===\n"
        "def add(a, b):\n"
        "    return a - b\n"
        "=== END FILE ===\n\n"
        "=== FILE: test_calc.py ===\n"
        "import calc\n"
        "def test_add():\n"
        "    assert calc.add(2, 3) == 5\n"
        "=== END FILE ===\n"
    )

    prompts_seen = []

    class _FixRouter:
        async def route(self, model_name, prompt, system=None, max_tokens=4096):
            prompts_seen.append(prompt)
            return GenerationResult(
                model=model_name,
                text=(
                    "=== FILE: calc.py ===\n"
                    "def add(a, b):\n"
                    "    return a + b\n"
                    "=== END FILE ===\n"
                ),
            )

    target = tmp_path / "proj_fix"
    res = asyncio.run(
        build_project.run_build(
            router=_FixRouter(),
            magic_root=str(tmp_path),
            target_root=str(target),
            goal="adder with pytest",
            model_names=["m"],
            patch=bad_initial,
            skip_review=True,
            use_build_loop=False,
        )
    )
    assert len(prompts_seen) == 1
    assert "calc.add(2, 3)" in prompts_seen[0] or "AssertionError" in prompts_seen[0]
    assert res["applied"] is True
    assert res["verify_passed"] is True
    assert res["verify_exit_code"] == 0
    assert res["fix_attempts"] == 1
    assert "pytest" in res["verify_command"]


def test_run_build_reports_failure_honestly_when_retries_exhausted(tmp_path):
    broken = (
        "=== FILE: calc.py ===\n"
        "def add(a, b):\n"
        "    return 0\n"
        "=== END FILE ===\n\n"
        "=== FILE: test_calc.py ===\n"
        "import calc\n"
        "def test_add():\n"
        "    assert calc.add(2, 3) == 5\n"
        "=== END FILE ===\n"
    )

    class _StillBrokenRouter:
        async def route(self, model_name, prompt, system=None, max_tokens=4096):
            return GenerationResult(
                model=model_name,
                text=(
                    "=== FILE: calc.py ===\n"
                    "def add(a, b):\n"
                    "    return 1\n"
                    "=== END FILE ===\n"
                ),
            )

    target = tmp_path / "proj_fail"
    res = asyncio.run(
        build_project.run_build(
            router=_StillBrokenRouter(),
            magic_root=str(tmp_path),
            target_root=str(target),
            goal="adder with pytest",
            model_names=["m"],
            patch=broken,
            skip_review=True,
            use_build_loop=False,
        )
    )
    assert res["applied"] is False
    assert res["verify_passed"] is False
    assert res["verify_exit_code"] != 0
    assert res["fix_attempts"] == 3
    assert "failed" in res["reason"].lower()


def test_verify_project_dotnet_falls_back_to_docker_on_missing_or_sdk_mismatch(tmp_path, monkeypatch):
    proj = tmp_path / "SamplePlugin"
    proj.mkdir()
    (proj / "SamplePlugin.csproj").write_text("<Project Sdk=\"Microsoft.NET.Sdk\"></Project>", encoding="utf-8")
    dll = proj / "bin" / "Release" / "net9.0" / "SamplePlugin.dll"
    dll.parent.mkdir(parents=True)
    dll.write_bytes(b"MZ")

    calls = []

    monkeypatch.setattr(
        build_project.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name in ("dotnet", "docker") else None,
    )

    def _fake_sub(cmd, cwd, timeout, extra_env=None):
        calls.append(cmd)
        if cmd[0].endswith("dotnet"):
            return 1, "", "error NETSDK1045: The current .NET SDK does not support targeting .NET 9.0."
        return 0, "Build succeeded.", ""

    monkeypatch.setattr(build_project, "_run_subprocess", _fake_sub)

    res = build_project.verify_project(str(proj))
    assert res["passed"] is True
    assert res["exit_code"] == 0
    assert "mcr.microsoft.com/dotnet/sdk:9.0" in res["command"]
    assert res["artifact"] == str(dll)
    assert len(calls) == 2
