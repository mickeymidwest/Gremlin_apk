"""Tests for multi-stack auto-detection/verification (Python, Go, Rust, C/C++),
failure-to-fix routing with SSE progress + session memory, and Magic self-edit
branch/worktree + scripts/heavy.sh safety rails."""
from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import magic_core.build_project as build_project
import magic_core.build_session as build_session
import magic_core.self_improve as self_improve
from magic_core.backends.base import GenerationResult


def _git(root: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_fake_magic_repo(repo: Path, *, heavy_passes: bool = True) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "magic_core").mkdir()
    (repo / "magic_core" / "__init__.py").write_text("")
    (repo / "magic_core" / "demo.py").write_text("VAL = 1\n")
    (repo / "scripts").mkdir()
    heavy = repo / "scripts" / "heavy.sh"
    heavy.write_text(f"#!/usr/bin/env bash\nexit {0 if heavy_passes else 1}\n")
    heavy.chmod(0o755)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    return _git(repo, "rev-parse", "HEAD")


def test_python_smoke_and_failure_to_fix_sse_and_session(tmp_path):
    proj = tmp_path / "py_cli"
    bad_patch = (
        "=== FILE: main.py ===\n"
        "def compute():\n"
        "    return 2\n\n"
        "if __name__ == '__main__':\n"
        "    assert compute() == 4, 'expected 4'\n"
        "=== END FILE ===\n"
    )

    events: list[dict] = []
    prompts: list[str] = []

    class _FixRouter:
        async def route(self, model_name, prompt, system=None, max_tokens=4096):
            prompts.append(prompt)
            return GenerationResult(
                model=model_name,
                text=(
                    "=== FILE: main.py ===\n"
                    "def compute():\n"
                    "    return 4\n\n"
                    "if __name__ == '__main__':\n"
                    "    assert compute() == 4, 'expected 4'\n"
                    "=== END FILE ===\n"
                ),
            )

    with build_project.progress_scope(events.append):
        res = asyncio.run(
            build_project.run_build(
                _FixRouter(),
                str(tmp_path),
                str(proj),
                "python cli smoke check",
                ["coder"],
                patch=bad_patch,
                skip_review=True,
                use_build_loop=False,
                conversation_key="py-conv",
            )
        )

    assert len(prompts) == 1
    assert "AssertionError" in prompts[0] or "expected 4" in prompts[0]
    assert res["applied"] is True
    assert res["verify_passed"] is True
    assert res["verify_stack"] == "python"
    assert res["fix_attempts"] == 1
    assert any(ev.get("stage") == "verify" and "failed" in (ev.get("label") or "") for ev in events)
    assert any(ev.get("stage") == "build" and "Fixing" in (ev.get("label") or "") for ev in events)

    sess = build_session.get_build_session(str(tmp_path), "py-conv")
    assert sess is not None
    assert sess["stack"] == "python"
    assert "expected 4" in sess["last_compiler_output"]


def test_go_and_rust_stack_detection_and_failure_to_fix(tmp_path, monkeypatch):
    # 1) Go: `go build ./... && go test ./...` fails test first, fixes on attempt 1
    go_proj = tmp_path / "go_app"
    go_initial = (
        "=== FILE: go.mod ===\nmodule example.com/demo\ngo 1.22\n=== END FILE ===\n"
        "=== FILE: math_test.go ===\npackage demo\n// broken test\n=== END FILE ===\n"
    )
    go_calls: list[list[str]] = []

    monkeypatch.setattr(build_project.shutil, "which", lambda name: f"/usr/bin/{name}")

    def _fake_go_cmd(cmd, cwd, timeout=180, extra_env=None):
        go_calls.append(list(cmd))
        content = (Path(cwd) / "math_test.go").read_text()
        if cmd[1] == "build":
            return 0, "", ""
        if "broken test" in content:
            return 1, "--- FAIL: TestAdd (0.00s)\nFAIL\n", ""
        return 0, "ok  \texample.com/demo\t0.002s\n", ""

    monkeypatch.setattr(build_project, "_run_subprocess", _fake_go_cmd)

    class _GoFixRouter:
        async def route(self, model_name, prompt, system=None, max_tokens=4096):
            assert "FAIL: TestAdd" in prompt
            return GenerationResult(
                model=model_name,
                text="=== FILE: math_test.go ===\npackage demo\n// fixed test\n=== END FILE ===\n",
            )

    res_go = asyncio.run(
        build_project.run_build(
            _GoFixRouter(),
            str(tmp_path),
            str(go_proj),
            "golang math module",
            ["coder"],
            patch=go_initial,
            skip_review=True,
            use_build_loop=False,
            conversation_key="go-conv",
        )
    )
    assert res_go["applied"] is True
    assert res_go["verify_passed"] is True
    assert res_go["verify_stack"] == "go"
    assert res_go["verify_command"] == "go build ./... && go test ./..."
    assert res_go["fix_attempts"] == 1
    assert any(c[:2] == ["/usr/bin/go", "build"] for c in go_calls)
    assert any(c[:2] == ["/usr/bin/go", "test"] for c in go_calls)

    # 2) Rust: `cargo build && cargo test` compile error feeds into fix loop
    rs_proj = tmp_path / "rust_app"
    rs_initial = (
        "=== FILE: Cargo.toml ===\n[package]\nname = \"demo\"\nversion = \"0.1.0\"\n=== END FILE ===\n"
        "=== FILE: src/lib.rs ===\n// missing semicolon\n=== END FILE ===\n"
    )
    rs_calls: list[list[str]] = []

    def _fake_rust_cmd(cmd, cwd, timeout=180, extra_env=None):
        rs_calls.append(list(cmd))
        content = (Path(cwd) / "src" / "lib.rs").read_text()
        if "missing semicolon" in content:
            return 101, "", "error: expected `;`, found `}`"
        if cmd[1] == "build":
            return 0, "Finished dev target", ""
        return 0, "test result: ok. 1 passed; 0 failed", ""

    monkeypatch.setattr(build_project, "_run_subprocess", _fake_rust_cmd)

    class _RustFixRouter:
        async def route(self, model_name, prompt, system=None, max_tokens=4096):
            assert "expected `;`" in prompt
            return GenerationResult(
                model=model_name,
                text="=== FILE: src/lib.rs ===\npub fn ok() -> i32 { 42 }\n=== END FILE ===\n",
            )

    res_rs = asyncio.run(
        build_project.run_build(
            _RustFixRouter(),
            str(tmp_path),
            str(rs_proj),
            "rust demo crate",
            ["coder"],
            patch=rs_initial,
            skip_review=True,
            use_build_loop=False,
            conversation_key="rs-conv",
        )
    )
    assert res_rs["applied"] is True
    assert res_rs["verify_passed"] is True
    assert res_rs["verify_stack"] == "rust"
    assert res_rs["verify_command"] == "cargo build && cargo test"
    assert res_rs["fix_attempts"] == 1
    assert any(c[:2] == ["/usr/bin/cargo", "build"] for c in rs_calls)
    assert any(c[:2] == ["/usr/bin/cargo", "test"] for c in rs_calls)


def test_c_cmake_and_real_gcc_failure_to_fix(tmp_path, monkeypatch):
    # CMake + CTest detection check
    cmake_proj = tmp_path / "cmake_demo"
    cmake_proj.mkdir()
    (cmake_proj / "CMakeLists.txt").write_text("cmake_minimum_required(VERSION 3.10)\n")
    (cmake_proj / "main.c").write_text("int main(void){return 0;}\n")
    (cmake_proj / "build").mkdir()
    (cmake_proj / "build" / "CTestTestfile.cmake").write_text("# tests\n")

    assert build_project.detect_project_stack(str(cmake_proj)) == "c"
    monkeypatch.setattr(build_project.shutil, "which", lambda name: f"/usr/bin/{name}")
    seen_cmake: list[list[str]] = []

    def _fake_cmake(cmd, cwd, timeout=180, extra_env=None):
        seen_cmake.append(list(cmd))
        return 0, "100% tests passed", ""

    monkeypatch.setattr(build_project, "_run_subprocess", _fake_cmake)
    res_cm = build_project.verify_project(str(cmake_proj))
    assert res_cm["passed"] is True
    assert res_cm["stack"] == "c"
    assert any("cmake" in c[0] for c in seen_cmake)
    assert any("ctest" in c[0] for c in seen_cmake)

    # Restore real `which` & `_run_subprocess` for live gcc test if gcc is installed
    monkeypatch.undo()
    if not shutil.which("gcc"):
        pytest.skip("gcc not installed in environment")

    c_proj = tmp_path / "c_real"
    bad_c = (
        "=== FILE: calc.c ===\n"
        "#include <assert.h>\n"
        "int add(int a, int b) { return a - b; }\n"
        "int main(void) { assert(add(2, 3) == 5); return 0; }\n"
        "=== END FILE ===\n"
    )
    c_prompts: list[str] = []

    class _CFixRouter:
        async def route(self, model_name, prompt, system=None, max_tokens=4096):
            c_prompts.append(prompt)
            return GenerationResult(
                model=model_name,
                text=(
                    "=== FILE: calc.c ===\n"
                    "#include <assert.h>\n"
                    "int add(int a, int b) { return a + b; }\n"
                    "int main(void) { assert(add(2, 3) == 5); return 0; }\n"
                    "=== END FILE ===\n"
                ),
            )

    res_c = asyncio.run(
        build_project.run_build(
            _CFixRouter(),
            str(tmp_path),
            str(c_proj),
            "c adder check",
            ["coder"],
            patch=bad_c,
            skip_review=True,
            use_build_loop=False,
        )
    )
    assert len(c_prompts) == 1
    assert res_c["applied"] is True
    assert res_c["verify_passed"] is True
    assert res_c["verify_stack"] == "c"
    assert res_c["fix_attempts"] == 1


def test_self_edit_safety_rail_blocks_direct_main_and_enforces_heavy_worktree(tmp_path, monkeypatch):
    monkeypatch.setenv("MAGIC_BUILD_LOOP", "0")

    # 1) Direct apply_patch and run_build on `main` must be blocked cleanly
    repo_fail = tmp_path / "magic_fail"
    base_sha = _init_fake_magic_repo(repo_fail, heavy_passes=False)
    good_diff = (
        "diff --git a/magic_core/demo.py b/magic_core/demo.py\n"
        "--- a/magic_core/demo.py\n"
        "+++ b/magic_core/demo.py\n"
        "@@ -1 +1 @@\n"
        "-VAL = 1\n"
        "+VAL = 2\n"
    )

    direct = asyncio.run(self_improve.apply_patch(good_diff, str(repo_fail), "bump", "test"))
    assert direct["applied"] is False
    assert "main" in direct["reason"].lower()
    assert (repo_fail / "magic_core" / "demo.py").read_text() == "VAL = 1\n"

    build_direct = asyncio.run(
        build_project.run_build(
            None, str(repo_fail), str(repo_fail), "bump", ["m"], patch="x", skip_review=True, use_build_loop=False
        )
    )
    assert build_direct["applied"] is False
    assert "main" in build_direct["reason"].lower()

    # 2) run_self_edit on `main` isolates into a branch/worktree; failing heavy.sh rolls back & cleans branch
    class _ApprovingRouter:
        registry = SimpleNamespace(get=lambda n: None)

        async def route(self, model, prompt, system=None, **kw):
            return SimpleNamespace(ok=True, text='{"verdict": "APPROVE", "feedback": ""}', error="")

    async def _fake_revise(router, patch, goal, **kw):
        return SimpleNamespace(approved=True, patch=patch, reason="", history=[])

    monkeypatch.setattr(self_improve.review_mod, "review_and_revise", _fake_revise)

    res_fail = asyncio.run(
        self_improve.run_self_edit(
            _ApprovingRouter(),
            str(repo_fail),
            "bump VAL",
            ["coder"],
            patch=good_diff,
            run_tests=False,
            use_build_loop=False,
        )
    )
    assert res_fail["applied"] is False
    assert "heavy.sh" in res_fail["reason"].lower()
    assert res_fail["main_untouched"] is True
    assert _git(repo_fail, "rev-parse", "HEAD") == base_sha
    assert _git(repo_fail, "branch") == "* main"

    # 3) Green scripts/heavy.sh keeps commit on isolated branch while `main` stays untouched
    repo_ok = tmp_path / "magic_ok"
    ok_base_sha = _init_fake_magic_repo(repo_ok, heavy_passes=True)
    res_ok = asyncio.run(
        self_improve.run_self_edit(
            _ApprovingRouter(),
            str(repo_ok),
            "bump VAL safely",
            ["coder"],
            patch=good_diff,
            run_tests=False,
            use_build_loop=False,
        )
    )
    assert res_ok["applied"] is True
    assert res_ok["isolated_worktree"] is True
    assert res_ok["main_untouched"] is True
    branch = res_ok["branch"]
    assert branch.startswith("magic-self-edit-")
    assert _git(repo_ok, "rev-parse", "HEAD") == ok_base_sha
    assert (repo_ok / "magic_core" / "demo.py").read_text() == "VAL = 1\n"
    assert "VAL = 2" in _git(repo_ok, "show", f"{branch}:magic_core/demo.py")
