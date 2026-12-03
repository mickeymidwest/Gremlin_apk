"""Tests for the 5-stage deterministic adversarial verification gate wired into the Hive."""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import magic_core.adversarial_gate as gate
import magic_core.build_project as build_project
import magic_core.build_session as build_session
from magic_core.magic import hive as hive_mod
from magic_core.registry import ModelRegistry


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _init_git_project(repo: Path, files: dict[str, str]) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "baseline")
    return _git(repo, "rev-parse", "HEAD")


def test_locked_test_tampering_is_detected_and_rejected(tmp_path):
    magic_root = tmp_path / "magic"
    magic_root.mkdir()
    proj = tmp_path / "repo"
    base_sha = _init_git_project(
        proj,
        {
            "calc.py": "def mul(a, b):\n    return 0\n",
            "main.py": "import calc\nif __name__ == '__main__':\n    print(calc.mul(3, 4))\n",
        },
    )

    events: list[dict] = []
    prompts_seen: list[str] = []

    def verifier_proposer(goal: str, stack: str) -> dict[str, str]:
        # Spec-only Verifier sees only goal & stack
        assert "mul" in goal.lower()
        return {
            "test_acceptance.py": (
                "import calc\n\n"
                "def test_mul_spec():\n"
                "    assert calc.mul(3, 4) == 12\n"
            )
        }

    def builder_with_tamper(attempt: int, prompt: str, anti_spin: str) -> str:
        prompts_seen.append(prompt)
        if attempt == 1:
            # Builder tries to weaken the locked acceptance test
            return (
                "=== FILE: test_acceptance.py ===\n"
                "def test_mul_spec():\n"
                "    assert True\n"
                "=== END FILE ===\n"
                "=== FILE: calc.py ===\n"
                "def mul(a, b):\n    return 0\n"
                "=== END FILE ===\n"
            )
        # Attempt 2 implements the real function cleanly via surgical unified diff
        return (
            "--- a/calc.py\n"
            "+++ b/calc.py\n"
            "@@ -1,2 +1,2 @@\n"
            " def mul(a, b):\n"
            "-    return 0\n"
            "+    return a * b\n"
        )

    h = hive_mod.build_hive(ModelRegistry())
    with build_project.progress_scope(events.append):
        res = asyncio.run(
            h.run_verified_build(
                router=None,
                magic_root=str(magic_root),
                target_root=str(proj),
                goal="Implement calc.mul(a, b) multiplying two numbers",
                model_names=["coder"],
                retry_cap=4,
                conversation_key="tamper-conv",
                test_proposer=verifier_proposer,
                builder_fn=builder_with_tamper,
            )
        )

    assert res["applied"] is True
    assert res["released"] is True
    assert res["baseline_red"] is True
    assert res["fail_to_pass"] is True
    assert res["attempts"] == 2
    assert res["attempt_history"][0]["tampered"] is True
    assert "Do not touch locked test files" in prompts_seen[1]
    assert "ROLLBACK" in res["stage_trace"]
    assert res["stage_trace"][-1] == "PASS"
    assert _git(proj, "rev-parse", "HEAD") != base_sha

    # Direct SHA-256 disk tamper check inside a fresh worktree also rejects modified test files
    ws = gate.prepare_isolated_workspace(str(proj))
    try:
        hashes, _pristine = gate.lock_acceptance_tests(
            ws.worktree_path, {"test_locked.py": "def test_ok():\n    assert 1 == 1\n"}
        )
        locked = Path(ws.worktree_path) / "test_locked.py"
        locked.chmod(0o644)
        locked.write_text("def test_ok():\n    assert True\n")
        g2 = gate.run_gate_2_logic(ws.worktree_path, hashes)
        assert g2["passed"] is False
        assert g2["tampered"] is True
        assert "sha256 mismatch" in g2["stderr"]
    finally:
        gate.discard_isolated_workspace(ws)


def test_duplicate_error_signature_triggers_rollback_and_antispin_prompt(tmp_path):
    magic_root = tmp_path / "magic"
    magic_root.mkdir()
    proj = tmp_path / "antispin_repo"
    _init_git_project(
        proj,
        {
            "adder.py": "def add(a, b):\n    return 0\n",
            "main.py": "import adder\nif __name__ == '__main__':\n    print(adder.add(2, 3))\n",
        },
    )

    anti_spin_seen: list[str] = []
    prompts_seen: list[str] = []

    def verifier(goal: str, stack: str) -> dict[str, str]:
        return {
            "test_acceptance.py": (
                "import adder\n\n"
                "def test_add():\n"
                "    assert adder.add(2, 3) == 5\n"
            )
        }

    def builder(attempt: int, prompt: str, anti_spin: str) -> str:
        anti_spin_seen.append(anti_spin)
        prompts_seen.append(prompt)
        if attempt == 1:
            return (
                "--- a/adder.py\n"
                "+++ b/adder.py\n"
                "@@ -1,2 +1,2 @@\n"
                " def add(a, b):\n"
                "-    return 0\n"
                "+    return a - b\n"
            )
        if attempt == 2:
            # Anchors on Attempt 1's content and fails with the identical assertion error
            return (
                "--- a/adder.py\n"
                "+++ b/adder.py\n"
                "@@ -1,2 +1,2 @@\n"
                " def add(a, b):\n"
                "-    return a - b\n"
                "+    return (a - b)\n"
            )
        return (
            "--- a/adder.py\n"
            "+++ b/adder.py\n"
            "@@ -1,2 +1,2 @@\n"
            " def add(a, b):\n"
            "-    return 0\n"
            "+    return a + b\n"
        )

    events: list[dict] = []
    with build_project.progress_scope(events.append):
        res = asyncio.run(
            gate.run_adversarial_build(
                router=None,
                magic_root=str(magic_root),
                target_root=str(proj),
                goal="Implement adder.add",
                model_names=["coder"],
                retry_cap=4,
                conversation_key="antispin-conv",
                test_proposer=verifier,
                builder_fn=builder,
            )
        )

    assert res["applied"] is True
    assert res["released"] is True
    assert res["attempts"] == 3
    assert res["error_signatures"][0] == res["error_signatures"][1]
    assert res["attempt_history"][0]["reverted"] is False
    assert res["attempt_history"][1]["reverted"] is True
    sig = res["error_signatures"][0]
    expected_warn = f"Previous attempt failed with identical error [{sig}] and was reverted. Do not repeat this approach."
    assert anti_spin_seen[2] == expected_warn
    assert expected_warn in prompts_seen[2]

    # SSE stage transitions & persisted active session memory
    labels = [e.get("label") or "" for e in events]
    for stage in ("WORKTREE", "VERIFIER", "RED", "BUILDER", "GATE 1", "GATE 2", "GATE 3", "ROLLBACK", "PASS"):
        assert any(lb.startswith(f"{stage}:") for lb in labels), f"missing {stage} in {labels}"

    build_session._SESSIONS.clear()
    sess = build_session.get_build_session(str(magic_root), "antispin-conv")
    assert sess is not None
    assert sess["error_signatures"] == res["error_signatures"]
    assert len(sess["locked_test_hashes"]) == 1
    assert len(sess["attempt_history"]) == 3


def test_funnel_routes_python_go_rust_c_and_dotnet_docker(tmp_path, monkeypatch):
    # 1) Go: vet + build -> go test -> go run .
    go_dir = tmp_path / "go_svc"
    go_dir.mkdir()
    (go_dir / "go.mod").write_text("module demo\ngo 1.22\n")
    (go_dir / "main.go").write_text("package main\nfunc main() {}\n")
    go_cmds: list[list[str]] = []

    monkeypatch.setattr(gate.shutil, "which", lambda n: f"/usr/bin/{n}")

    def _fake_go(cmd, cwd, timeout=180, extra_env=None):
        go_cmds.append(list(cmd))
        return 0, "ok", ""

    monkeypatch.setattr(build_project, "_run_subprocess", _fake_go)
    f_go = gate.run_fast_fail_funnel(str(go_dir), {})
    assert f_go["passed"] is True
    assert [c[:2] for c in go_cmds] == [
        ["/usr/bin/go", "vet"],
        ["/usr/bin/go", "build"],
        ["/usr/bin/go", "test"],
        ["/usr/bin/go", "run"],
    ]

    # Stop immediately on Gate 1 (`go vet` failure) without calling Gate 2/3
    go_cmds.clear()

    def _fail_vet(cmd, cwd, timeout=180, extra_env=None):
        go_cmds.append(list(cmd))
        if cmd[:2] == ["/usr/bin/go", "vet"]:
            return 2, "", "vet: unreachable code"
        return 0, "", ""

    monkeypatch.setattr(build_project, "_run_subprocess", _fail_vet)
    f_go_fail = gate.run_fast_fail_funnel(str(go_dir), {})
    assert f_go_fail["passed"] is False
    assert f_go_fail["failed_gate"] == 1
    assert len(go_cmds) == 1

    # 2) Rust: cargo check + build -> cargo test -> cargo run
    rs_dir = tmp_path / "rs_svc"
    (rs_dir / "src").mkdir(parents=True)
    (rs_dir / "Cargo.toml").write_text('[package]\nname="demo"\nversion="0.1.0"\n')
    (rs_dir / "src" / "main.rs").write_text("fn main() {}\n")
    rs_cmds: list[list[str]] = []

    def _fake_rs(cmd, cwd, timeout=180, extra_env=None):
        rs_cmds.append(list(cmd))
        return 0, "ok", ""

    monkeypatch.setattr(build_project, "_run_subprocess", _fake_rs)
    f_rs = gate.run_fast_fail_funnel(str(rs_dir), {})
    assert f_rs["passed"] is True
    assert [c[:2] for c in rs_cmds] == [
        ["/usr/bin/cargo", "check"],
        ["/usr/bin/cargo", "build"],
        ["/usr/bin/cargo", "test"],
        ["/usr/bin/cargo", "run"],
    ]

    # 3) .NET / Docker: dotnet build + exclude obj/ref + copy bin/Release + rm meta.json + restart + log scan
    dn_dir = tmp_path / "dn_plugin"
    dn_dir.mkdir()
    (dn_dir / "SmartMerge.csproj").write_text("<Project></Project>")
    (dn_dir / "obj/Release/net9.0/ref").mkdir(parents=True)
    (dn_dir / "obj/Release/net9.0/ref/SmartMerge.dll").write_bytes(b"ref")
    rel_dll = dn_dir / "bin/Release/net9.0/SmartMerge.dll"
    rel_dll.parent.mkdir(parents=True)
    rel_dll.write_bytes(b"real-plugin-dll")
    mount_dir = tmp_path / "jf_mount"
    mount_dir.mkdir()
    (mount_dir / "meta.json").write_text("{}")

    def _fake_dn(cmd, cwd, timeout=180, extra_env=None):
        if cmd[1:3] == ["build", "-c"]:
            return 0, "Build succeeded.", ""
        if cmd[:2] == ["docker", "restart"]:
            return 0, "jellyfin", ""
        if cmd[:2] == ["docker", "logs"]:
            return 0, "[INF] Loaded plugin: SmartMerge", ""
        return 0, "", ""

    monkeypatch.setattr(build_project, "_run_subprocess", _fake_dn)
    f_dn = gate.run_fast_fail_funnel(
        str(dn_dir),
        {},
        deploy_cfg={"type": "jellyfin_plugin", "container": "jellyfin", "target_dir": str(mount_dir), "wait_seconds": 0},
    )
    assert f_dn["passed"] is True
    assert f_dn["artifact"] == str(rel_dll)
    assert not (mount_dir / "meta.json").exists()
    assert (mount_dir / "SmartMerge.dll").read_bytes() == b"real-plugin-dll"

    # 4) C (live gcc if installed) + Python through real Gate 1 -> Gate 2 -> Gate 3
    monkeypatch.undo()
    py_dir = tmp_path / "py_app"
    py_dir.mkdir()
    (py_dir / "app.py").write_text("VALUE = 7\n")
    (py_dir / "main.py").write_text("import app\nif __name__ == '__main__':\n    assert app.VALUE == 7\n")
    (py_dir / "test_app.py").write_text("import app\ndef test_v():\n    assert app.VALUE == 7\n")
    f_py = gate.run_fast_fail_funnel(str(py_dir), {})
    assert f_py["passed"] is True and f_py["stack"] == "python" and f_py["passed_gates"] == 3

    if shutil.which("gcc"):
        c_dir = tmp_path / "c_app"
        c_dir.mkdir()
        (c_dir / "main.c").write_text("#include <assert.h>\nint main(void) { assert(2 + 2 == 4); return 0; }\n")
        f_c = gate.run_fast_fail_funnel(str(c_dir), {})
        assert f_c["passed"] is True and f_c["stack"] == "c" and f_c["passed_gates"] == 3


def test_failed_run_and_self_edit_heavy_failure_leave_main_untouched(tmp_path):
    magic_root = tmp_path / "magic"
    magic_root.mkdir()

    # 1) Failed regular project build leaves `main` and files untouched + zero leftover worktrees
    proj = tmp_path / "proj_fail"
    base_sha = _init_git_project(
        proj,
        {"calc.py": "def fn():\n    return 1\n"},
    )

    res_fail = asyncio.run(
        gate.run_adversarial_build(
            router=None,
            magic_root=str(magic_root),
            target_root=str(proj),
            goal="Implement fn returning 99",
            model_names=["coder"],
            retry_cap=2,
            test_proposer=lambda g, s: {"test_acc.py": "import calc\ndef test_x():\n    assert calc.fn() == 99\n"},
            builder_fn=lambda a, p, w: "--- a/calc.py\n+++ b/calc.py\n@@ -1,2 +1,2 @@\n def fn():\n-    return 1\n+    return 0\n",
        )
    )
    assert res_fail["applied"] is False
    assert res_fail["released"] is False
    assert res_fail["stage_trace"][-1] == "ROLLBACK"
    assert _git(proj, "rev-parse", "HEAD") == base_sha
    assert _git(proj, "branch") == "* main"
    assert len(_git(proj, "worktree", "list").splitlines()) == 1
    assert (proj / "calc.py").read_text() == "def fn():\n    return 1\n"

    # 2) Self-edit on repo with magic_core/ + failing scripts/heavy.sh rejects release & keeps main untouched
    self_repo = tmp_path / "gremlin_self"
    self_sha = _init_git_project(
        self_repo,
        {
            "magic_core/__init__.py": "",
            "magic_core/core.py": "def val():\n    return 1\n",
            "scripts/heavy.sh": "#!/usr/bin/env bash\nexit 1\n",
            "test_core.py": "from magic_core import core\ndef test_core():\n    assert core.val() in (1, 2)\n",
        },
    )
    (self_repo / "scripts" / "heavy.sh").chmod(0o755)
    _git(self_repo, "add", "scripts/heavy.sh")
    _git(self_repo, "commit", "-qm", "chmod heavy")
    self_sha = _git(self_repo, "rev-parse", "HEAD")

    res_self = asyncio.run(
        gate.run_adversarial_build(
            router=None,
            magic_root=str(self_repo),
            target_root=str(self_repo),
            goal="Return 2 from core.val",
            model_names=["coder"],
            retry_cap=2,
            test_proposer=lambda g, s: {"test_spec.py": "from magic_core import core\ndef test_s():\n    assert core.val() == 2\n"},
            builder_fn=lambda a, p, w: "--- a/magic_core/core.py\n+++ b/magic_core/core.py\n@@ -1,2 +1,2 @@\n def val():\n-    return 1\n+    return 2\n",
        )
    )
    assert res_self["applied"] is False
    assert res_self["released"] is False
    assert _git(self_repo, "rev-parse", "HEAD") == self_sha
    assert _git(self_repo, "branch") == "* main"
    assert "return 1" in (self_repo / "magic_core" / "core.py").read_text()
