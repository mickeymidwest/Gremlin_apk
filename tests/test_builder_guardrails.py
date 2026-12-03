"""Unit tests for the 3 pre-edit 'slow-study' Builder guardrails:
  1. Mandatory read-before-write + real worktree tree grounding (excludes build/VCS noise).
  2. Deterministic target-path, parent-dir, and local-import validation (Python/Go/JS/TS/Rust/C#).
  3. Surgical diffs only on existing files (ban full-file overwrites, cap >40% deletions).
"""
from __future__ import annotations

import asyncio

import magic_core.adversarial_gate as gate
import magic_core.builder_guardrails as bg
from magic_core.magic.toolhost import ShellToolHost, ToolCall


def test_tree_grounding_excludes_noisy_dirs_and_blocks_unread_edits(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("VALUE = 1\ndef run():\n    return VALUE\n")
    for noisy in (".git", "node_modules", "bin", "obj", "__pycache__", "target"):
        d = tmp_path / noisy
        d.mkdir()
        (d / "noise.txt").write_text("ignore")

    th = ShellToolHost(tmp_path, slow_study=True)
    listing = th._guard.tree_listing()
    assert "src/app.py" in listing
    for noisy in (".git", "node_modules", "bin", "obj", "__pycache__", "target"):
        assert noisy not in listing

    # Editing an existing file before reading it is hard-blocked
    blk_edit = th.run(ToolCall("edit_file", {
        "path": "src/app.py",
        "search": "VALUE = 1",
        "replace": "VALUE = 2",
    }))
    assert not blk_edit.ok
    assert blk_edit.output == "BLOCKED: Read src/app.py before editing it."
    assert "VALUE = 1" in (tmp_path / "src" / "app.py").read_text()

    blk_multi = th.run(ToolCall("multi_edit", {
        "path": "src/app.py",
        "edits": [{"search": "VALUE = 1", "replace": "VALUE = 2"}],
    }))
    assert not blk_multi.ok
    assert blk_multi.output == "BLOCKED: Read src/app.py before editing it."

    # Reading the file records it in session read_files and unblocks surgical edits
    rd = th.run(ToolCall("read_file", {"path": "src/app.py"}))
    assert rd.ok and "src/app.py" in th.read_files
    ok_edit = th.run(ToolCall("edit_file", {
        "path": "src/app.py",
        "search": "VALUE = 1",
        "replace": "VALUE = 2",
    }))
    assert ok_edit.ok
    assert "VALUE = 2" in (tmp_path / "src" / "app.py").read_text()

    # Reset clears session read_files so blind edits are blocked again
    th.reset_read_files()
    assert th.read_files == set()
    blk_after_reset = th.run(ToolCall("edit_file", {
        "path": "src/app.py",
        "search": "VALUE = 2",
        "replace": "VALUE = 3",
    }))
    assert not blk_after_reset.ok
    assert "BLOCKED: Read src/app.py before editing it." == blk_after_reset.output


def test_path_and_local_import_gate_rejects_hallucinations_before_disk_write(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("")
    (tmp_path / "pkg" / "real_mod.py").write_text("OK = 1\n")
    (tmp_path / "js").mkdir()
    (tmp_path / "js" / "helper.ts").write_text("export const x = 1;\n")
    (tmp_path / "go.mod").write_text("module example.com/demo\ngo 1.22\n")
    (tmp_path / "internal").mkdir()
    (tmp_path / "internal" / "ok.go").write_text("package internal\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "real_rs.rs").write_text("pub fn ok() {}\n")
    (tmp_path / "Core").mkdir()
    (tmp_path / "Core" / "Good.cs").write_text("namespace Core { class Good {} }\n")

    th = ShellToolHost(tmp_path, slow_study=True)

    # 1) Non-existent target without create_new=true is blocked
    r_no_flag = th.run(ToolCall("write_file", {
        "path": "pkg/new_mod.py",
        "text": "X = 1\n",
    }))
    assert not r_no_flag.ok and "create_new=true" in r_no_flag.output
    assert not (tmp_path / "pkg" / "new_mod.py").exists()

    # 2) Non-existent parent dir even WITH create_new=true is blocked (no hallucinated folders)
    r_bad_dir = th.run(ToolCall("write_file", {
        "path": "ghost_folder/new_mod.py",
        "text": "X = 1\n",
        "create_new": True,
    }))
    assert not r_bad_dir.ok and "does not exist" in r_bad_dir.output

    # 3) Path traversal is blocked
    r_trav = th.run(ToolCall("write_file", {
        "path": "../outside.py",
        "text": "X = 1\n",
        "create_new": True,
    }))
    assert not r_trav.ok

    # 4) Missing local imports across Python, JS/TS, Go, Rust, C# are rejected before disk write
    r_py_imp = th.run(ToolCall("write_file", {
        "path": "pkg/new_mod.py",
        "text": "from .hallucinated import fn\n",
        "create_new": True,
    }))
    assert not r_py_imp.ok and "Missing local import" in r_py_imp.output
    assert not (tmp_path / "pkg" / "new_mod.py").exists()

    r_ts_imp = th.run(ToolCall("write_file", {
        "path": "js/index.ts",
        "text": "import { nope } from './missing_helper';\n",
        "create_new": True,
    }))
    assert not r_ts_imp.ok and "Missing local import" in r_ts_imp.output
    assert not (tmp_path / "js" / "index.ts").exists()

    assert not bg.validate_local_imports(
        tmp_path, "cmd/main.go", 'package main\nimport "example.com/demo/ghost"\n'
    ).ok
    assert bg.validate_local_imports(
        tmp_path, "cmd/main.go", 'package main\nimport "example.com/demo/internal"\n'
    ).ok

    assert not bg.validate_local_imports(tmp_path, "src/lib.rs", "use crate::missing_rs;\n").ok
    assert bg.validate_local_imports(tmp_path, "src/lib.rs", "use crate::real_rs;\n").ok

    assert not bg.validate_local_imports(tmp_path, "Plugin.csproj", '<ProjectReference Include="Missing/Nope.csproj" />').ok

    # 5) Valid create_new=true + real local import writes cleanly
    r_ok = th.run(ToolCall("write_file", {
        "path": "pkg/new_mod.py",
        "text": "from .real_mod import OK\nVAL = OK + 1\n",
        "create_new": True,
    }))
    assert r_ok.ok and (tmp_path / "pkg" / "new_mod.py").is_file()


def test_surgical_diffs_ban_full_file_overwrites_and_large_deletions(tmp_path):
    lines = "\n".join(f"LINE_{i} = {i}" for i in range(1, 21)) + "\n"
    (tmp_path / "mod.py").write_text(lines)

    th = ShellToolHost(tmp_path, slow_study=True)
    assert th.run(ToolCall("read_file", {"path": "mod.py"})).ok

    # 1) Full-file overwrite via write_file is banned on existing files
    r_full = th.run(ToolCall("write_file", {"path": "mod.py", "text": "LINE_1 = 999\n"}))
    assert not r_full.ok
    assert "Full-file overwrite is banned" in r_full.output
    assert (tmp_path / "mod.py").read_text() == lines

    # 2) Unified diff / anchored edit deleting >40% of existing file without allow_large_delete is blocked
    big_del_search = "\n".join(f"LINE_{i} = {i}" for i in range(1, 13))  # 12/20 = 60%
    r_big = th.run(ToolCall("edit_file", {
        "path": "mod.py",
        "search": big_del_search,
        "replace": "LINE_1 = 100",
    }))
    assert not r_big.ok
    assert ">40% limit" in r_big.output
    assert (tmp_path / "mod.py").read_text() == lines

    # Same >40% delete WITH explicit allow_large_delete=true succeeds
    r_big_ok = th.run(ToolCall("edit_file", {
        "path": "mod.py",
        "search": big_del_search,
        "replace": "LINE_1 = 100",
        "allow_large_delete": True,
    }))
    assert r_big_ok.ok
    assert "LINE_1 = 100" in (tmp_path / "mod.py").read_text()

    # 3) Anchored unified diff in BuilderSessionGuard also enforces all 3 checks
    (tmp_path / "small.py").write_text(lines)
    guard = bg.BuilderSessionGuard(tmp_path)
    # Unread existing file blocked
    ok1, _, err1 = bg.apply_unified_diff_guarded(
        guard, "--- a/small.py\n+++ b/small.py\n@@ -1,2 +1,2 @@\n-LINE_1 = 1\n+LINE_1 = 2\n LINE_2 = 2\n"
    )
    assert not ok1 and err1 == "BLOCKED: Read small.py before editing it."

    guard.mark_read("small.py")
    ok2, written2, err2 = bg.apply_unified_diff_guarded(
        guard, "--- a/small.py\n+++ b/small.py\n@@ -1,2 +1,2 @@\n-LINE_1 = 1\n+LINE_1 = 2\n LINE_2 = 2\n"
    )
    assert ok2 and err2 == "" and written2 == ["small.py"]
    assert "LINE_1 = 2" in (tmp_path / "small.py").read_text()


def test_adversarial_gate_injects_tree_listing_and_blocks_full_dump_overwrite(tmp_path):
    magic_root = tmp_path / "magic"
    magic_root.mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "calc.py").write_text("def mul(a, b):\n    return 0\n")
    (proj / "node_modules").mkdir()
    (proj / "node_modules" / "skip.js").write_text("x")

    prompts: list[str] = []

    def builder(attempt: int, prompt: str, anti_spin: str) -> str:
        prompts.append(prompt)
        if attempt == 1:
            # Attempt 1 tries a forbidden full-file dump overwrite on existing calc.py
            return "=== FILE: calc.py ===\ndef mul(a, b):\n    return a * b\n=== END FILE ===\n"
        # Attempt 2 uses anchored unified diff
        return (
            "--- a/calc.py\n"
            "+++ b/calc.py\n"
            "@@ -1,2 +1,2 @@\n"
            " def mul(a, b):\n"
            "-    return 0\n"
            "+    return a * b\n"
        )

    res = asyncio.run(
        gate.run_adversarial_build(
            router=None,
            magic_root=str(magic_root),
            target_root=str(proj),
            goal="Implement calc.mul",
            model_names=["coder"],
            retry_cap=3,
            test_proposer=lambda g, s: {"test_acc.py": "import calc\ndef test_m():\n    assert calc.mul(3, 4) == 12\n"},
            builder_fn=builder,
        )
    )

    assert "WORKTREE DIRECTORY TREE" in prompts[0]
    assert "calc.py" in prompts[0]
    assert "node_modules" not in prompts[0]
    assert res["attempt_history"][0].get("guard_blocked") is True
    assert "Full-file overwrite is banned" in prompts[1]
    assert res["applied"] is True
    assert res["released"] is True
    assert res["attempts"] == 2
