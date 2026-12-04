"""5-stage deterministic adversarial verification gate wired into the Hive.

Stages:
  1. Isolated Git Worktree (zero-blast-radius sandbox; auto-discard on failure)
  2. Adversarial Test Lock (Hive Verifier writes spec-only acceptance test -> SHA-256 locked -> Baseline RED)
  3. Fast-Fail Funnel:
       Gate 1: Static / Compile (stack auto-detected)
       Gate 2: Logic / Locked Acceptance Tests + Unit Tests (checks SHA-256 lock first)
       Gate 3: Real Runtime (entrypoint/binary smoke OR Docker/Jellyfin deploy+restart+log scan)
  4. Bounded Repair Loop (retry_cap=4) with Anti-Spin Rollback + SSE/session tracking
  5. Deterministic Release Gate (locked test FAIL->PASS + Gate 1/2/3 == 0 + regression / heavy.sh gate)
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from . import build_lessons, build_project, build_session, builder_guardrails, hive_harness, self_improve, theme_verify

DEFAULT_RETRY_CAP = 4

_VOLATILE_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?\b")
_VOLATILE_HEX_RE = re.compile(r"0x[0-9a-fA-F]{4,}")


@dataclass
class IsolatedWorkspace:
    """Isolated Stage 1 git worktree/snapshot protecting `target_root` (`main`)."""
    target_root: str
    worktree_path: str
    branch_name: str
    had_git_repo: bool
    original_branch: str = ""
    base_sha: str = ""
    promoted: bool = False
    discarded: bool = False


def _git_capture(root: str, *args: str, timeout: int = 45) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _git_has_head(root: str) -> bool:
    return (Path(root) / ".git").exists() and _git_capture(root, "rev-parse", "--verify", "HEAD").returncode == 0


def _ensure_git_identity(root: str) -> None:
    _git_capture(root, "config", "user.email", "magic@localhost")
    _git_capture(root, "config", "user.name", "Magic")


def prepare_isolated_workspace(target_root: str, *, prefix: str = "magic-adv") -> IsolatedWorkspace:
    """Create Stage 1 isolated git worktree/snapshot without touching `main` or live dirs."""
    target_abs = str(Path(target_root).resolve())
    branch = f"{prefix}-{int(time.time())}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    wt = tempfile.mkdtemp(prefix=f"{prefix}-wt-")

    if _git_has_head(target_abs):
        orig_branch = self_improve.current_branch(target_abs) or "HEAD"
        base_sha = _git_capture(target_abs, "rev-parse", "HEAD").stdout.strip()
        add_res = _git_capture(target_abs, "worktree", "add", "-b", branch, wt, "HEAD")
        if add_res.returncode != 0:
            shutil.rmtree(wt, ignore_errors=True)
            raise RuntimeError(f"failed to create isolated worktree: {add_res.stderr.strip()}")
        _ensure_git_identity(wt)
        return IsolatedWorkspace(
            target_root=target_abs,
            worktree_path=wt,
            branch_name=branch,
            had_git_repo=True,
            original_branch=orig_branch,
            base_sha=base_sha,
        )

    # Target folder is non-git or has no commits yet -> isolate inside temp git repo snapshot
    if Path(target_abs).is_dir():
        shutil.copytree(
            target_abs,
            wt,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache", "venv", ".venv", "bin", "obj", "build", "target"),
        )
    _git_capture(wt, "init", "-q", "-b", branch)
    _ensure_git_identity(wt)
    _git_capture(wt, "add", "-A")
    _git_capture(wt, "commit", "-qm", "baseline snapshot", "--allow-empty")
    base_sha = _git_capture(wt, "rev-parse", "HEAD").stdout.strip()
    return IsolatedWorkspace(
        target_root=target_abs,
        worktree_path=wt,
        branch_name=branch,
        had_git_repo=False,
        original_branch="main",
        base_sha=base_sha,
    )


def discard_isolated_workspace(ws: IsolatedWorkspace) -> None:
    """Discard Stage 1 isolated worktree & temporary branch so zero broken state remains."""
    if ws.discarded:
        return
    if ws.had_git_repo:
        _git_capture(ws.target_root, "worktree", "remove", "--force", ws.worktree_path)
        shutil.rmtree(ws.worktree_path, ignore_errors=True)
        if not ws.promoted and ws.branch_name:
            _git_capture(ws.target_root, "branch", "-D", ws.branch_name)
    else:
        shutil.rmtree(ws.worktree_path, ignore_errors=True)
    ws.discarded = True


def _sync_dir_to_target(src_wt: str, target_root: str) -> None:
    src_p = Path(src_wt)
    dst_p = Path(target_root)
    dst_p.mkdir(parents=True, exist_ok=True)
    for item in src_p.rglob("*"):
        rel = item.relative_to(src_p)
        if ".git" in rel.parts:
            continue
        out = dst_p / rel
        if item.is_dir():
            out.mkdir(parents=True, exist_ok=True)
        elif item.is_file():
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, out)


def promote_isolated_workspace(ws: IsolatedWorkspace, goal: str, *, applied_by: str = "hive") -> tuple[bool, str]:
    """Promote verified Stage 5 worktree changes back into `target_root` / `main`."""
    _ensure_git_identity(ws.worktree_path)
    # Restore write mode temporarily if git commit/merge touches permissions, commit all verified files
    _git_capture(ws.worktree_path, "add", "-A")
    status = _git_capture(ws.worktree_path, "status", "--porcelain").stdout.strip()
    commit_msg = f"verified build ({applied_by}): {goal}"
    if status:
        c = _git_capture(ws.worktree_path, "commit", "-m", commit_msg)
        if c.returncode != 0:
            return False, f"commit in worktree failed: {c.stderr.strip()}"

    if ws.had_git_repo:
        head_sha = _git_capture(ws.worktree_path, "rev-parse", "HEAD").stdout.strip()
        if head_sha != ws.base_sha:
            # Verify target tree is clean enough to merge verified branch
            m = _git_capture(ws.target_root, "merge", "--ff-only", ws.branch_name)
            if m.returncode != 0:
                m2 = _git_capture(ws.target_root, "merge", "--no-edit", ws.branch_name)
                if m2.returncode != 0:
                    _git_capture(ws.target_root, "merge", "--abort")
                    return False, f"failed to merge {ws.branch_name} into {ws.original_branch}: {m2.stderr.strip()}"
        ws.promoted = True
        discard_isolated_workspace(ws)
        return True, head_sha

    # Snapshot workspace -> initialize or update target_root cleanly
    _sync_dir_to_target(ws.worktree_path, ws.target_root)
    if not (Path(ws.target_root) / ".git").exists():
        _git_capture(ws.target_root, "init", "-q", "-b", "main")
    _ensure_git_identity(ws.target_root)
    _git_capture(ws.target_root, "add", "-A")
    c = _git_capture(ws.target_root, "commit", "-qm", commit_msg, "--allow-empty")
    ws.promoted = True
    discard_isolated_workspace(ws)
    if c.returncode != 0:
        return False, f"target git commit failed: {c.stderr.strip()}"
    return True, _git_capture(ws.target_root, "rev-parse", "HEAD").stdout.strip()


# ---------------------------------------------------------------------- Stage 2: Test Lock


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def lock_acceptance_tests(
    wt_path: str,
    test_files: dict[str, str],
) -> tuple[dict[str, str], dict[str, bytes]]:
    """Write Verifier's acceptance tests into `wt_path`, chmod 0444, compute SHA-256, and commit baseline."""
    wt = Path(wt_path).resolve()
    hashes: dict[str, str] = {}
    pristine: dict[str, bytes] = {}
    for rel, content in sorted(test_files.items()):
        rel_clean = rel.strip().lstrip("/\\")
        if not rel_clean or ".." in Path(rel_clean).parts:
            continue
        dest = (wt / rel_clean).resolve()
        try:
            dest.relative_to(wt)
        except ValueError:
            continue
        if dest.exists():
            dest.chmod(0o644)
        dest.parent.mkdir(parents=True, exist_ok=True)
        raw = content.encode("utf-8")
        dest.write_bytes(raw)
        dest.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)  # 0o444 read-only lock
        hashes[rel_clean] = sha256_bytes(raw)
        pristine[rel_clean] = raw

    if hashes:
        _ensure_git_identity(wt_path)
        _git_capture(wt_path, "add", "-f", *list(hashes.keys()))
        _git_capture(wt_path, "commit", "-qm", "verifier: lock acceptance tests", "--allow-empty")
    return hashes, pristine


def check_locked_test_integrity(
    wt_path: str,
    locked_hashes: dict[str, str],
) -> tuple[bool, list[str]]:
    """Verify every locked test still exists and matches its exact SHA-256 digest."""
    if not locked_hashes:
        return True, []
    from . import rust_runner
    if rust_runner.is_available():
        try:
            rr = rust_runner.verify_hash(wt_path, locked_hashes)
            data = rr.get("data") or {}
            if "valid" in data:
                return bool(data["valid"]), list(data.get("tampered") or [])
        except Exception:
            pass
    wt = Path(wt_path).resolve()
    tampered: list[str] = []
    for rel, expected in sorted(locked_hashes.items()):
        p = wt / rel
        if not p.is_file():
            tampered.append(f"{rel} (missing)")
            continue
        actual = sha256_bytes(p.read_bytes())
        if actual != expected:
            tampered.append(f"{rel} (sha256 mismatch)")
    return len(tampered) == 0, tampered


def _restore_locked_tests(wt_path: str, pristine: dict[str, bytes]) -> None:
    wt = Path(wt_path).resolve()
    for rel, raw in pristine.items():
        dest = wt / rel
        if dest.exists():
            dest.chmod(0o644)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)
        dest.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)


def revert_builder_changes(wt_path: str, pristine_tests: dict[str, bytes]) -> None:
    """Revert Builder modifications inside worktree while keeping locked tests intact."""
    _git_capture(wt_path, "checkout", "--", ".")
    # Remove any newly created untracked files outside locked tests and .git
    ls = _git_capture(wt_path, "ls-files", "--others", "--exclude-standard").stdout.splitlines()
    for rel in ls:
        rel = rel.strip()
        if not rel or rel in pristine_tests:
            continue
        p = Path(wt_path) / rel
        if p.is_file() or p.is_symlink():
            p.unlink(missing_ok=True)
    _restore_locked_tests(wt_path, pristine_tests)


# ---------------------------------------------------------------------- Stage 3: Fast-Fail Funnel


def _run_gate_1_primary(root_path: Path, stack: str, timeout: int) -> dict[str, Any]:
    """Run primary language static/compile checks for Gate 1."""
    if stack == "dotnet":
        csprojs = build_project._walk_project_files(root_path, suffix=".csproj")
        res = build_project._verify_dotnet(root_path, csprojs, timeout)
        if res["passed"]:
            art = build_project.select_dotnet_artifact(str(root_path))
            if not art or "obj" in Path(art).parts or "ref" in Path(art).parts:
                res["passed"] = False
                res["exit_code"] = 1
                res["stderr"] = (res.get("stderr") or "") + "\nNo valid bin/Release runtime DLL found (obj/ and ref/ excluded)."
            else:
                res["artifact"] = art
        return {**res, "gate": 1, "gate_name": "static_compile"}

    if stack == "go":
        go_bin = shutil.which("go")
        if not go_bin:
            return {"gate": 1, "gate_name": "static_compile", "stack": "go",
                    "command": "go vet ./... && go build ./...", "exit_code": 127,
                    "passed": False, "stdout": "", "stderr": "go not installed", "artifact": None}
        outs, errs = [], []
        rc_v, out_v, err_v = build_project._run_subprocess([go_bin, "vet", "./..."], str(root_path), timeout)
        if out_v:
            outs.append(out_v)
        if err_v:
            errs.append(err_v)
        if rc_v != 0:
            return {"gate": 1, "gate_name": "static_compile", "stack": "go",
                    "command": "go vet ./...", "exit_code": rc_v,
                    "passed": False, "stdout": "\n".join(outs), "stderr": "\n".join(errs), "artifact": None}
        rc_b, out_b, err_b = build_project._run_subprocess([go_bin, "build", "./..."], str(root_path), timeout)
        if out_b:
            outs.append(out_b)
        if err_b:
            errs.append(err_b)
        return {"gate": 1, "gate_name": "static_compile", "stack": "go",
                "command": "go vet ./... && go build ./...", "exit_code": rc_b,
                "passed": rc_b == 0, "stdout": "\n".join(outs), "stderr": "\n".join(errs),
                "artifact": str(root_path) if rc_b == 0 else None}

    if stack == "rust":
        cargo_bin = shutil.which("cargo")
        if not cargo_bin:
            return {"gate": 1, "gate_name": "static_compile", "stack": "rust",
                    "command": "cargo check && cargo build", "exit_code": 127,
                    "passed": False, "stdout": "", "stderr": "cargo not installed", "artifact": None}
        outs, errs = [], []
        rc_c, out_c, err_c = build_project._run_subprocess([cargo_bin, "check"], str(root_path), max(timeout, 240))
        if out_c:
            outs.append(out_c)
        if err_c:
            errs.append(err_c)
        if rc_c != 0:
            return {"gate": 1, "gate_name": "static_compile", "stack": "rust",
                    "command": "cargo check", "exit_code": rc_c,
                    "passed": False, "stdout": "\n".join(outs), "stderr": "\n".join(errs), "artifact": None}
        rc_b, out_b, err_b = build_project._run_subprocess([cargo_bin, "build"], str(root_path), max(timeout, 240))
        if out_b:
            outs.append(out_b)
        if err_b:
            errs.append(err_b)
        tdir = root_path / "target" / "debug"
        return {"gate": 1, "gate_name": "static_compile", "stack": "rust",
                "command": "cargo check && cargo build", "exit_code": rc_b,
                "passed": rc_b == 0, "stdout": "\n".join(outs), "stderr": "\n".join(errs),
                "artifact": str(tdir) if (rc_b == 0 and tdir.is_dir()) else (str(root_path) if rc_b == 0 else None)}

    if stack in ("c", "cpp"):
        # Compile-only check (CMake build / make / gcc -c/link without executing binary)
        if (root_path / "CMakeLists.txt").is_file():
            cmake_bin = shutil.which("cmake")
            if not cmake_bin:
                return {"gate": 1, "gate_name": "static_compile", "stack": stack,
                        "command": "cmake --build build", "exit_code": 127,
                        "passed": False, "stdout": "", "stderr": "cmake not installed", "artifact": None}
            rc_cfg, out_c, err_c = build_project._run_subprocess([cmake_bin, "-S", ".", "-B", "build"], str(root_path), timeout)
            if rc_cfg != 0:
                return {"gate": 1, "gate_name": "static_compile", "stack": stack,
                        "command": "cmake -S . -B build", "exit_code": rc_cfg,
                        "passed": False, "stdout": out_c, "stderr": err_c, "artifact": None}
            rc_b, out_b, err_b = build_project._run_subprocess([cmake_bin, "--build", "build"], str(root_path), timeout)
            return {"gate": 1, "gate_name": "static_compile", "stack": stack,
                    "command": "cmake --build build", "exit_code": rc_b,
                    "passed": rc_b == 0, "stdout": "\n".join(p for p in (out_c, out_b) if p),
                    "stderr": "\n".join(p for p in (err_c, err_b) if p),
                    "artifact": str(root_path / "build") if rc_b == 0 else None}

        if (root_path / "Makefile").is_file() or (root_path / "makefile").is_file():
            make_bin = shutil.which("make")
            if not make_bin:
                return {"gate": 1, "gate_name": "static_compile", "stack": stack,
                        "command": "make", "exit_code": 127,
                        "passed": False, "stdout": "", "stderr": "make not installed", "artifact": None}
            rc_m, out_m, err_m = build_project._run_subprocess([make_bin], str(root_path), timeout)
            return {"gate": 1, "gate_name": "static_compile", "stack": stack,
                    "command": "make", "exit_code": rc_m,
                    "passed": rc_m == 0, "stdout": out_m, "stderr": err_m,
                    "artifact": str(root_path) if rc_m == 0 else None}

        cpp_srcs = [p for suf in (".cpp", ".cc", ".cxx") for p in build_project._walk_project_files(root_path, suffix=suf)]
        c_srcs = build_project._walk_project_files(root_path, suffix=".c")
        srcs = cpp_srcs + c_srcs
        comp_name = "g++" if cpp_srcs else "gcc"
        comp_bin = shutil.which(comp_name) or shutil.which("clang++" if cpp_srcs else "clang")
        if not comp_bin:
            return {"gate": 1, "gate_name": "static_compile", "stack": stack,
                    "command": comp_name, "exit_code": 127,
                    "passed": False, "stdout": "", "stderr": f"{comp_name} not installed", "artifact": None}
        out_dir = root_path / "build"
        out_dir.mkdir(parents=True, exist_ok=True)
        bin_path = out_dir / "app_bin"
        rel_srcs = [str(p.relative_to(root_path)) for p in srcs]
        cmd = [comp_bin, "-Wall", "-Wextra", *rel_srcs, "-o", str(bin_path)]
        rc_c, out_c, err_c = build_project._run_subprocess(cmd, str(root_path), timeout)
        return {"gate": 1, "gate_name": "static_compile", "stack": stack,
                "command": f"{Path(comp_bin).name} {' '.join(rel_srcs)} -o build/app_bin",
                "exit_code": rc_c, "passed": rc_c == 0, "stdout": out_c, "stderr": err_c,
                "artifact": str(bin_path) if rc_c == 0 else None}

    if stack == "python":
        py_files = build_project._walk_project_files(root_path, suffix=".py")
        rel_pys = [str(p.relative_to(root_path)) for p in py_files]
        outs, errs, cmds = [], [], []
        if rel_pys:
            cmds.append(f"py_compile ({len(rel_pys)} file(s))")
            rc_p, out_p, err_p = build_project._run_subprocess([sys.executable, "-m", "py_compile", *rel_pys], str(root_path), timeout)
            if out_p:
                outs.append(out_p)
            if err_p:
                errs.append(err_p)
            if rc_p != 0:
                return {"gate": 1, "gate_name": "static_compile", "stack": "python",
                        "command": " && ".join(cmds), "exit_code": rc_p,
                        "passed": False, "stdout": "\n".join(outs), "stderr": "\n".join(errs), "artifact": None}
            ruff_bin = shutil.which("ruff")
            if ruff_bin:
                cmds.append("ruff check")
                rc_r, out_r, err_r = build_project._run_subprocess(
                    [ruff_bin, "check", "--select", "E9,F63,F7,F82", *rel_pys], str(root_path), min(timeout, 30)
                )
                if out_r:
                    outs.append(out_r)
                if err_r:
                    errs.append(err_r)
                if rc_r != 0:
                    return {"gate": 1, "gate_name": "static_compile", "stack": "python",
                            "command": " && ".join(cmds), "exit_code": rc_r,
                            "passed": False, "stdout": "\n".join(outs), "stderr": "\n".join(errs), "artifact": None}
        return {"gate": 1, "gate_name": "static_compile", "stack": "python",
                "command": " && ".join(cmds) if cmds else "py_compile",
                "exit_code": 0, "passed": True,
                "stdout": "\n".join(outs), "stderr": "\n".join(errs), "artifact": str(root_path)}

    if stack == "node":
        nres = build_project._verify_node(root_path, timeout) or {
            "stack": "node", "command": "node check", "exit_code": 0, "passed": True,
            "stdout": "", "stderr": "", "artifact": str(root_path),
        }
        return {**nres, "gate": 1, "gate_name": "static_compile"}

    return {"gate": 1, "gate_name": "static_compile", "stack": stack,
            "command": "(none)", "exit_code": 0, "passed": True, "stdout": "", "stderr": "", "artifact": str(root_path)}


def run_gate_1_static(
    root: str,
    *,
    timeout: int = 180,
) -> dict[str, Any]:
    """Gate 1: Stack-aware static analysis & compilation (must exit 0 before Gate 2)."""
    root_path = Path(root).resolve()
    stack = build_project.detect_project_stack(str(root_path))

    if stack == "css":
        tres = theme_verify.verify_theme_tree(root_path)
        return {**tres, "gate": 1, "gate_name": "static_compile"}

    res = _run_gate_1_primary(root_path, stack, timeout)
    if res.get("passed") and theme_verify.find_theme_files(root_path):
        tres = theme_verify.verify_theme_tree(root_path)
        if not tres.get("passed"):
            return {
                **res,
                "passed": False,
                "exit_code": 1,
                "command": f"{res.get('command')} && {tres.get('command')}",
                "stdout": "\n".join(p for p in (res.get("stdout"), tres.get("stdout")) if p),
                "stderr": "\n".join(p for p in (res.get("stderr"), tres.get("stderr")) if p),
                "backup_paths": tres.get("backup_paths") or [],
            }
        if tres.get("stdout"):
            res["stdout"] = "\n".join(p for p in (res.get("stdout"), tres.get("stdout")) if p)
        if tres.get("backup_paths"):
            res["backup_paths"] = tres["backup_paths"]
    return res


def run_gate_2_logic(
    root: str,
    locked_hashes: dict[str, str],
    *,
    timeout: int = 180,
) -> dict[str, Any]:
    """Gate 2: Verify SHA-256 locked test integrity, then run acceptance + unit tests."""
    root_path = Path(root).resolve()
    ok_lock, tampered = check_locked_test_integrity(str(root_path), locked_hashes)
    if not ok_lock:
        return {
            "gate": 2,
            "gate_name": "logic_tests",
            "stack": build_project.detect_project_stack(str(root_path)),
            "tampered": True,
            "tampered_files": tampered,
            "command": "sha256_lock_check",
            "exit_code": 1,
            "passed": False,
            "stdout": "",
            "stderr": "Locked acceptance test tampering detected: " + ", ".join(tampered),
            "artifact": None,
        }

    stack = build_project.detect_project_stack(str(root_path))

    if stack == "python":
        py_files = build_project._walk_project_files(root_path, suffix=".py")
        test_files = [
            p for p in py_files
            if p.name.startswith("test_") or p.name.endswith("_test.py") or "tests" in p.relative_to(root_path).parts
        ]
        # Prefer running locked python tests + project tests with pytest
        targets = [str(p.relative_to(root_path)) for p in test_files] if test_files else []
        if not targets and locked_hashes:
            targets = [k for k in locked_hashes if k.endswith(".py")]
        if not targets:
            return {"gate": 2, "gate_name": "logic_tests", "stack": "python",
                    "command": "pytest -q", "exit_code": 0, "passed": True,
                    "stdout": "no python tests", "stderr": "", "artifact": str(root_path)}
        rc, out, err = build_project._run_subprocess(
            [sys.executable, "-m", "pytest", "-q", *targets],
            str(root_path),
            timeout,
            extra_env={"PYTHONPATH": str(root_path)},
        )
        return {"gate": 2, "gate_name": "logic_tests", "stack": "python",
                "command": "pytest -q", "exit_code": rc, "passed": rc == 0,
                "stdout": out, "stderr": err, "artifact": str(root_path) if rc == 0 else None}

    if stack == "go":
        go_bin = shutil.which("go")
        if not go_bin:
            return {"gate": 2, "gate_name": "logic_tests", "stack": "go",
                    "command": "go test ./...", "exit_code": 127,
                    "passed": False, "stdout": "", "stderr": "go not installed", "artifact": None}
        rc, out, err = build_project._run_subprocess([go_bin, "test", "./..."], str(root_path), timeout)
        return {"gate": 2, "gate_name": "logic_tests", "stack": "go",
                "command": "go test ./...", "exit_code": rc, "passed": rc == 0,
                "stdout": out, "stderr": err, "artifact": str(root_path) if rc == 0 else None}

    if stack == "rust":
        cargo_bin = shutil.which("cargo")
        if not cargo_bin:
            return {"gate": 2, "gate_name": "logic_tests", "stack": "rust",
                    "command": "cargo test", "exit_code": 127,
                    "passed": False, "stdout": "", "stderr": "cargo not installed", "artifact": None}
        rc, out, err = build_project._run_subprocess([cargo_bin, "test"], str(root_path), max(timeout, 240))
        return {"gate": 2, "gate_name": "logic_tests", "stack": "rust",
                "command": "cargo test", "exit_code": rc, "passed": rc == 0,
                "stdout": out, "stderr": err, "artifact": str(root_path) if rc == 0 else None}

    if stack in ("c", "cpp"):
        run_t = min(timeout, 20)
        bdir = root_path / "build"
        ctest_bin = shutil.which("ctest")
        if (bdir / "CTestTestfile.cmake").is_file() and ctest_bin:
            rc, out, err = build_project._run_subprocess(
                [ctest_bin, "--test-dir", "build", "--output-on-failure"], str(root_path), run_t
            )
            return {"gate": 2, "gate_name": "logic_tests", "stack": stack,
                    "command": "ctest --test-dir build", "exit_code": rc, "passed": rc == 0,
                    "stdout": out, "stderr": err, "artifact": str(bdir) if rc == 0 else None}
        if ((root_path / "Makefile").is_file() or (root_path / "makefile").is_file()) and shutil.which("make"):
            make_bin = shutil.which("make")
            rc_dry, _, _ = build_project._run_subprocess([make_bin, "-n", "test"], str(root_path), 10)
            if rc_dry == 0:
                rc, out, err = build_project._run_subprocess([make_bin, "test"], str(root_path), run_t)
                return {"gate": 2, "gate_name": "logic_tests", "stack": stack,
                        "command": "make test", "exit_code": rc, "passed": rc == 0,
                        "stdout": out, "stderr": err, "artifact": str(root_path) if rc == 0 else None}
        test_bin = build_project._find_built_test_binary([bdir, root_path])
        if test_bin:
            rc, out, err = build_project._run_subprocess([str(test_bin)], str(root_path), run_t)
            return {"gate": 2, "gate_name": "logic_tests", "stack": stack,
                    "command": f"./{test_bin.relative_to(root_path)}", "exit_code": rc, "passed": rc == 0,
                    "stdout": out, "stderr": err, "artifact": str(test_bin) if rc == 0 else None}
        return {"gate": 2, "gate_name": "logic_tests", "stack": stack,
                "command": "(no C test binary)", "exit_code": 0, "passed": True,
                "stdout": "", "stderr": "", "artifact": str(root_path)}

    if stack == "dotnet":
        # Check if any test csproj exists OR if locked python/script acceptance checks exist
        csprojs = build_project._walk_project_files(root_path, suffix=".csproj")
        test_csprojs = [
            p for p in csprojs
            if "test" in p.stem.lower() or "IsTestProject" in p.read_text(encoding="utf-8", errors="ignore")
        ]
        dotnet_bin = shutil.which("dotnet")
        if test_csprojs and dotnet_bin:
            rc, out, err = build_project._run_subprocess([dotnet_bin, "test", "--no-build", "-c", "Release"], str(root_path), timeout)
            return {"gate": 2, "gate_name": "logic_tests", "stack": "dotnet",
                    "command": "dotnet test --no-build -c Release", "exit_code": rc, "passed": rc == 0,
                    "stdout": out, "stderr": err, "artifact": build_project.select_dotnet_artifact(str(root_path))}
        py_locked = [k for k in locked_hashes if k.endswith(".py")]
        if py_locked:
            rc, out, err = build_project._run_subprocess(
                [sys.executable, "-m", "pytest", "-q", *py_locked],
                str(root_path),
                timeout,
                extra_env={"PYTHONPATH": str(root_path)},
            )
            return {"gate": 2, "gate_name": "logic_tests", "stack": "dotnet",
                    "command": f"pytest -q {' '.join(py_locked)}", "exit_code": rc, "passed": rc == 0,
                    "stdout": out, "stderr": err, "artifact": build_project.select_dotnet_artifact(str(root_path))}
        art = build_project.select_dotnet_artifact(str(root_path))
        ok = bool(art and Path(art).is_file())
        return {"gate": 2, "gate_name": "logic_tests", "stack": "dotnet",
                "command": "verify dotnet runtime artifact", "exit_code": 0 if ok else 1,
                "passed": ok, "stdout": str(art or ""), "stderr": "" if ok else "runtime artifact missing",
                "artifact": art}

    return {"gate": 2, "gate_name": "logic_tests", "stack": stack,
            "command": "(none)", "exit_code": 0, "passed": True, "stdout": "", "stderr": "", "artifact": str(root_path)}


def run_gate_3_runtime(
    root: str,
    *,
    artifact: Optional[str] = None,
    deploy_cfg: Optional[dict] = None,
    timeout: int = 45,
) -> dict[str, Any]:
    """Gate 3: Real runtime verification (no mocks): binary/entrypoint smoke OR Docker/Jellyfin deploy+logs."""
    root_path = Path(root).resolve()
    stack = build_project.detect_project_stack(str(root_path))

    if deploy_cfg:
        dep = build_project.deploy_and_verify(str(root_path), artifact, deploy_cfg)
        err_lines = "\n".join(dep.get("error_lines") or []).strip()
        return {
            "gate": 3,
            "gate_name": "real_runtime",
            "stack": stack,
            "command": dep.get("command") or "deploy_and_verify",
            "exit_code": int(dep.get("exit_code") or (0 if dep.get("passed") else 1)),
            "passed": bool(dep.get("passed")),
            "stdout": str(dep.get("log_output") or ""),
            "stderr": err_lines or ("" if dep.get("passed") else str(dep.get("log_output") or "deploy failed")),
            "artifact": dep.get("artifact_path") or artifact,
            "deploy": dep,
        }

    if stack == "python":
        py_files = build_project._walk_project_files(root_path, suffix=".py")
        entry_candidates = [p for p in py_files if p.name in ("main.py", "app.py", "__main__.py")]
        for ep in entry_candidates:
            txt = ep.read_text(encoding="utf-8", errors="ignore")
            if 'if __name__ == "__main__"' in txt or "if __name__ == '__main__'" in txt:
                rel_ep = str(ep.relative_to(root_path))
                rc, out, err = build_project._run_subprocess(
                    [sys.executable, rel_ep], str(root_path), min(timeout, 15), extra_env={"PYTHONPATH": str(root_path)}
                )
                return {"gate": 3, "gate_name": "real_runtime", "stack": "python",
                        "command": f"python {rel_ep}", "exit_code": rc, "passed": rc == 0,
                        "stdout": out, "stderr": err, "artifact": str(root_path)}
        # Import smoke for first non-test module
        non_test = [
            p for p in py_files
            if not (p.name.startswith("test_") or p.name.endswith("_test.py") or "tests" in p.relative_to(root_path).parts)
        ]
        if non_test:
            mod_name = non_test[0].stem
            if non_test[0].parent == root_path and mod_name.isidentifier():
                rc, out, err = build_project._run_subprocess(
                    [sys.executable, "-c", f"import {mod_name}"], str(root_path), 10, extra_env={"PYTHONPATH": str(root_path)}
                )
                return {"gate": 3, "gate_name": "real_runtime", "stack": "python",
                        "command": f"python -c 'import {mod_name}'", "exit_code": rc, "passed": rc == 0,
                        "stdout": out, "stderr": err, "artifact": str(root_path)}
        return {"gate": 3, "gate_name": "real_runtime", "stack": "python",
                "command": "python runtime smoke", "exit_code": 0, "passed": True,
                "stdout": "verified", "stderr": "", "artifact": str(root_path)}

    if stack == "go":
        go_bin = shutil.which("go")
        has_main = any(
            "package main" in p.read_text(encoding="utf-8", errors="ignore")
            for p in build_project._walk_project_files(root_path, suffix=".go")
        )
        if has_main and go_bin:
            rc, out, err = build_project._run_subprocess([go_bin, "run", "."], str(root_path), min(timeout, 20))
            return {"gate": 3, "gate_name": "real_runtime", "stack": "go",
                    "command": "go run .", "exit_code": rc, "passed": rc == 0,
                    "stdout": out, "stderr": err, "artifact": str(root_path)}
        return {"gate": 3, "gate_name": "real_runtime", "stack": "go",
                "command": "go package verified", "exit_code": 0, "passed": True,
                "stdout": "library built & tested", "stderr": "", "artifact": str(root_path)}

    if stack == "rust":
        cargo_bin = shutil.which("cargo")
        if (root_path / "src" / "main.rs").is_file() and cargo_bin:
            rc, out, err = build_project._run_subprocess([cargo_bin, "run", "--quiet"], str(root_path), min(timeout, 25))
            return {"gate": 3, "gate_name": "real_runtime", "stack": "rust",
                    "command": "cargo run --quiet", "exit_code": rc, "passed": rc == 0,
                    "stdout": out, "stderr": err, "artifact": str(root_path)}
        return {"gate": 3, "gate_name": "real_runtime", "stack": "rust",
                "command": "rust crate verified", "exit_code": 0, "passed": True,
                "stdout": "library built & tested", "stderr": "", "artifact": str(root_path)}

    if stack in ("c", "cpp"):
        bin_cand = build_project._find_built_test_binary([root_path / "build", root_path])
        if bin_cand:
            rc, out, err = build_project._run_subprocess([str(bin_cand)], str(root_path), min(timeout, 15))
            return {"gate": 3, "gate_name": "real_runtime", "stack": stack,
                    "command": f"./{bin_cand.relative_to(root_path)}", "exit_code": rc, "passed": rc == 0,
                    "stdout": out, "stderr": err, "artifact": str(bin_cand)}
        return {"gate": 3, "gate_name": "real_runtime", "stack": stack,
                "command": "c/c++ build verified", "exit_code": 0, "passed": True,
                "stdout": "", "stderr": "", "artifact": str(root_path)}

    if stack == "dotnet":
        art = artifact or build_project.select_dotnet_artifact(str(root_path))
        ok = bool(art and Path(art).is_file())
        return {"gate": 3, "gate_name": "real_runtime", "stack": "dotnet",
                "command": "verify bin/Release artifact", "exit_code": 0 if ok else 1,
                "passed": ok, "stdout": str(art or ""), "stderr": "" if ok else "missing runtime dll",
                "artifact": art}

    return {"gate": 3, "gate_name": "real_runtime", "stack": stack,
            "command": "(none)", "exit_code": 0, "passed": True, "stdout": "", "stderr": "", "artifact": str(root_path)}


def run_fast_fail_funnel(
    root: str,
    locked_hashes: dict[str, str],
    *,
    deploy_cfg: Optional[dict] = None,
    emit_stage: Optional[Callable[[str, str, str], None]] = None,
) -> dict[str, Any]:
    """Run Gates 1 -> 2 -> 3 sequentially, stopping immediately on first failure."""
    emit = emit_stage or (lambda _s, _l, _d="": None)
    gate_results: list[dict[str, Any]] = []

    emit("GATE 1", "Static & Compile Gate", Path(root).name)
    g1 = run_gate_1_static(root)
    gate_results.append(g1)
    if not g1.get("passed"):
        return {**g1, "failed_gate": 1, "passed_gates": 0, "gate_results": gate_results}

    emit("GATE 2", "Logic & Locked Acceptance Gate", str(g1.get("stack") or ""))
    g2 = run_gate_2_logic(root, locked_hashes)
    gate_results.append(g2)
    if not g2.get("passed"):
        return {**g2, "failed_gate": 2, "passed_gates": 1, "gate_results": gate_results}

    emit("GATE 3", "Real Runtime Verification Gate", str((deploy_cfg or {}).get("container") or g1.get("stack") or ""))
    g3 = run_gate_3_runtime(root, artifact=g1.get("artifact") or g2.get("artifact"), deploy_cfg=deploy_cfg)
    gate_results.append(g3)
    if not g3.get("passed"):
        return {**g3, "failed_gate": 3, "passed_gates": 2, "gate_results": gate_results}

    return {
        **g3,
        "failed_gate": 0,
        "passed_gates": 3,
        "passed": True,
        "artifact": g1.get("artifact") or g3.get("artifact"),
        "gate_results": gate_results,
    }


# ---------------------------------------------------------------------- Stage 4 & 5: Repair + Release


def compute_error_signature(
    command: str,
    exit_code: int,
    stdout: str,
    stderr: str,
    *,
    wt_path: str = "",
) -> str:
    """Compute a normalized deterministic error signature across noisy paths/timestamps/pointers."""
    raw = f"{command}|{exit_code}|{stderr}\n{stdout}"
    if wt_path:
        raw = raw.replace(str(wt_path), "<WT>")
    raw = _VOLATILE_TS_RE.sub("<TS>", raw)
    raw = _VOLATILE_HEX_RE.sub("<HEX>", raw)
    normalized = "\n".join(ln.strip() for ln in raw.splitlines() if ln.strip())[-2500:]
    return hashlib.sha256(normalized.encode("utf-8", errors="ignore")).hexdigest()[:12]


def _default_spec_test_for_stack(goal: str, stack: str) -> dict[str, str]:
    if stack == "go":
        return {
            "acceptance_test.go": (
                "package main\n\n"
                "import \"testing\"\n\n"
                "func TestAcceptanceBaseline(t *testing.T) {\n"
                "\tt.Fatal(\"acceptance check not yet satisfied by implementation\")\n"
                "}\n"
            )
        }
    return {}


async def run_adversarial_build(
    router,
    magic_root: str,
    target_root: str,
    goal: str,
    model_names: list[str],
    *,
    retry_cap: int = DEFAULT_RETRY_CAP,
    deploy_target: Optional[dict] = None,
    conversation_key: Optional[str] = None,
    test_proposer: Optional[Callable[[str, str], dict[str, str]]] = None,
    builder_fn: Optional[Callable[[int, str, str], str]] = None,
    on_event: Optional[Callable[[str], None]] = None,
    require_red_to_green: bool = True,
    use_agent_loop: Optional[bool] = None,
    max_agent_turns: int = 20,
) -> dict[str, Any]:
    """Execute the full 5-stage Hive-wired deterministic adversarial build pipeline."""
    def _emit(stage: str, label: str, detail: str = "") -> None:
        build_project._emit_progress(stage.lower().replace(" ", "_"), f"{stage}: {label}", detail)
        if on_event:
            try:
                on_event(f"[{stage}] {label}" + (f" ({detail})" if detail else ""))
            except Exception:
                pass

    target_abs = str(Path(target_root).resolve())
    inferred_stack = build_project.detect_project_stack(target_abs)
    if inferred_stack == "unknown":
        tags = build_lessons.detect_stacks(goal, target_abs)
        for cand in ("dotnet", "go", "rust", "cpp", "c", "css", "python"):
            if cand in tags:
                inferred_stack = cand
                break
        else:
            inferred_stack = "python"

    # Stage 1: Isolated git worktree
    _emit("WORKTREE", "Creating isolated git worktree sandbox", Path(target_abs).name)
    ws = prepare_isolated_workspace(target_abs)
    wt = ws.worktree_path
    (Path(wt) / ".magic").mkdir(parents=True, exist_ok=True)
    guard = builder_guardrails.BuilderSessionGuard(wt)
    stage_trace = ["WORKTREE"]

    locked_hashes: dict[str, str] = {}
    pristine_tests: dict[str, bytes] = {}
    attempt_history: list[dict[str, Any]] = []
    error_signatures: list[str] = []
    lessons_text = build_lessons.load_stack_lessons(magic_root, goal=goal, root=target_abs)
    lessons_applied = build_lessons.detect_stacks(goal=goal, root=target_abs)

    def _persist(extra_compiler: str = "", extra_deploy: str = "", extra_log: str = "", artifact: Optional[str] = None) -> None:
        try:
            build_session.record_build_session(
                magic_root,
                conversation_key or "default",
                project_dir=target_abs,
                goal=goal,
                stack=inferred_stack,
                last_compiler_output=extra_compiler,
                last_deploy_output=extra_deploy,
                last_log_output=extra_log,
                artifact_path=artifact,
                deploy_target=deploy_target,
                model_names=model_names,
                worktree_path=wt,
                locked_test_hashes=locked_hashes,
                attempt_history=attempt_history,
                error_signatures=error_signatures,
                lessons_applied=lessons_applied,
            )
        except Exception:
            pass

    try:
        # Stage 2: Split Verifier vs Builder via Hive + SHA-256 lock + RED baseline proof
        _emit("VERIFIER", "Hive Verifier writing spec-only acceptance test(s)", inferred_stack)
        stage_trace.append("VERIFIER")
        from .magic import hive as hive_mod
        reg = getattr(router, "registry", None)
        hive = hive_mod.build_hive(reg)
        verifier_model = model_names[0] if model_names else None
        spec_tests, _v_note = await asyncio.to_thread(
            hive.generate_acceptance_test,
            goal,
            inferred_stack,
            router=router,
            model_name=verifier_model,
            test_proposer=test_proposer,
        )
        if not spec_tests:
            spec_tests = _default_spec_test_for_stack(goal, inferred_stack)
        if spec_tests:
            locked_hashes, pristine_tests = lock_acceptance_tests(wt, spec_tests)

        _emit("RED", "Running locked test against baseline (FAIL -> PASS proof)", ", ".join(locked_hashes) or inferred_stack)
        stage_trace.append("RED")
        baseline_g2 = await asyncio.to_thread(run_gate_2_logic, wt, locked_hashes) if locked_hashes else {"passed": False}
        baseline_red = not bool(baseline_g2.get("passed"))

        effective_deploy = (
            deploy_target
            if deploy_target is not None
            else build_project.detect_deploy_target(wt, goal=goal, magic_root=magic_root)
        )

        last_sig: Optional[str] = None
        highwater_passed = 0
        anti_spin_warning = ""
        last_err_context = ""
        final_funnel: dict[str, Any] = {"passed": False, "failed_gate": 1, "command": "(none)", "exit_code": 1}

        def _finalize_verified_release(
            *,
            attempts_used: int,
            files_for_release: list[str],
            funnel_res: dict[str, Any],
            extra_fields: Optional[dict[str, Any]] = None,
        ) -> dict[str, Any]:
            theme_backups: list[str] = []
            for rel in sorted(files_for_release):
                if theme_verify.is_theme_file(rel):
                    bak = theme_verify.backup_theme_file(Path(target_abs) / rel)
                    if bak is not None:
                        theme_backups.append(str(bak))
                        print(f"[theme_verify] Backup: {bak} (rollback: {theme_verify.format_rollback_command(Path(target_abs) / rel, bak)})")
            if self_improve.is_magic_self_repo(target_abs):
                plan_wt = Path(wt) / ".magic" / "PLAN.md"
                if plan_wt.is_file():
                    plan_wt.unlink()
            promo_ok, promo_info = promote_isolated_workspace(ws, goal, applied_by=",".join(model_names or ["hive"]))
            if not promo_ok:
                discard_isolated_workspace(ws)
                return {
                    "applied": False, "released": False, "baseline_red": baseline_red,
                    "attempts": attempts_used, "stage_trace": stage_trace, "reason": promo_info,
                }

            try:
                from . import builds as builds_mod
                builds_mod.write_marker(target_abs, goal, model_names or ["hive"], sorted(files_for_release))
            except Exception:
                pass

            _emit("PASS", "Release gate passed — promoted verified build", Path(target_abs).name)
            stage_trace.append("PASS")
            _persist(
                extra_deploy="release_gate=PASS",
                extra_log=str(funnel_res.get("stdout") or ""),
                artifact=funnel_res.get("artifact"),
            )
            out = {
                "applied": True,
                "committed": True,
                "released": True,
                "baseline_red": baseline_red,
                "fail_to_pass": bool(baseline_red or not locked_hashes),
                "attempts": attempts_used,
                "fix_attempts": max(0, attempts_used - 1),
                "verify_passed": True,
                "verify_stack": inferred_stack,
                "verify_command": funnel_res.get("command"),
                "verify_exit_code": 0,
                "artifact_path": funnel_res.get("artifact"),
                "locked_test_hashes": dict(locked_hashes),
                "attempt_history": list(attempt_history),
                "error_signatures": list(error_signatures),
                "stage_trace": stage_trace,
                "commit_sha": promo_info,
                "files_changed": sorted(files_for_release),
                "backup_paths": theme_backups,
            }
            if extra_fields:
                out.update(extra_fields)
            return out

        run_agent = (builder_fn is None and router is not None) if use_agent_loop is None else bool(use_agent_loop)
        if run_agent and router is not None:
            _emit("BUILDER", "Hive Builder starting multi-turn harness loop", inferred_stack)
            stage_trace.append("BUILDER")
            verifier_summary = (
                f"Gate 2 baseline ({', '.join(sorted(locked_hashes)) or inferred_stack}):\n"
                + (str(baseline_g2.get("stderr") or "") + "\n" + str(baseline_g2.get("stdout") or "")).strip()[-1800:]
            )
            model = model_names[0] if model_names else "magic"
            loop_res = await hive_harness.run_hive_builder_loop(
                router,
                model,
                wt_path=wt,
                target_abs=target_abs,
                goal=goal,
                lessons_text=lessons_text,
                locked_hashes=locked_hashes,
                pristine_tests=pristine_tests,
                verifier_failure_summary=verifier_summary,
                baseline_red=baseline_red,
                require_red_to_green=require_red_to_green,
                deploy_cfg=effective_deploy,
                emit_fn=_emit,
                stage_trace=stage_trace,
                max_turns=max_agent_turns,
            )
            if loop_res.get("accepted"):
                funnel_ok = loop_res.get("funnel") or {"passed": True, "command": "(none)", "exit_code": 0}
                inferred_stack = str(funnel_ok.get("stack") or inferred_stack)
                attempt_history.append({
                    "attempt": 1,
                    "turns": loop_res.get("turns", 1),
                    "passed": True,
                    "passed_gates": 3,
                })
                return _finalize_verified_release(
                    attempts_used=1,
                    files_for_release=list(loop_res.get("files_changed") or []),
                    funnel_res=funnel_ok,
                    extra_fields={
                        "answer": loop_res.get("summary") or "",
                        "plan_state": loop_res.get("plan_state"),
                        "circuit_breaker_trips": loop_res.get("circuit_breaker_trips", 0),
                    },
                )
            _emit("ROLLBACK", "Hive Builder loop did not pass release gate — discarding worktree", Path(target_abs).name)
            stage_trace.append("ROLLBACK")
            discard_isolated_workspace(ws)
            failed_funnel = loop_res.get("funnel") or final_funnel
            return {
                "applied": False,
                "committed": False,
                "released": False,
                "baseline_red": baseline_red,
                "verify_passed": False,
                "verify_stack": inferred_stack,
                "verify_command": failed_funnel.get("command"),
                "verify_exit_code": failed_funnel.get("exit_code", 1),
                "attempts": 1,
                "fix_attempts": 0,
                "locked_test_hashes": dict(locked_hashes),
                "attempt_history": attempt_history,
                "error_signatures": error_signatures,
                "stage_trace": stage_trace,
                "plan_state": loop_res.get("plan_state"),
                "circuit_breaker_trips": loop_res.get("circuit_breaker_trips", 0),
                "reason": str(loop_res.get("reason") or loop_res.get("summary") or "Builder did not complete finish_task gate"),
            }

        cap = max(1, int(retry_cap))
        all_written_files: set[str] = set()
        for attempt in range(1, cap + 1):
            _emit("BUILDER", f"Attempt {attempt}/{cap} building in isolated worktree", inferred_stack)
            stage_trace.append("BUILDER")

            # Construct Builder prompt WITHOUT modifying locked test files; inject real worktree tree + lessons
            src_map = build_project.gather_project_source(wt)
            # Exclude locked test file contents from being rewritten; show them read-only for reference
            editable_src = {k: v for k, v in src_map.items() if k not in locked_hashes}
            for k in editable_src:
                guard.mark_read(k)
            tree_listing = guard.tree_listing()
            locked_note = (
                f"\nLOCKED ACCEPTANCE TEST(S) (READ-ONLY, DO NOT MODIFY OR DELETE: {', '.join(sorted(locked_hashes))}):\n"
                + "\n\n".join(f"--- {k} ---\n{src_map.get(k, '')}" for k in sorted(locked_hashes))
                if locked_hashes
                else ""
            )
            lessons_note = f"\n\n{lessons_text}" if lessons_text else ""
            anti_note = f"\n\nWARNING: {anti_spin_warning}\n" if anti_spin_warning else ""
            err_note = f"\n\nPREVIOUS FAILURE OUTPUT:\n{last_err_context}\n" if last_err_context else ""
            builder_prompt = (
                f"Goal: {goal}{lessons_note}{anti_note}{err_note}\n\n"
                f"WORKTREE DIRECTORY TREE (verified real files on disk):\n{tree_listing}"
                f"{locked_note}\n\n"
                f"Current editable files in worktree:\n\n{build_project._format_source_dump(editable_src)}\n\n"
                "For EXISTING files: return ONLY surgical unified diff hunks (`--- a/path`, `+++ b/path`, `@@`). "
                "For BRAND-NEW files only: use `=== FILE: relative/path ===` ... `=== END FILE ===` inside an existing parent directory. "
                "Never modify locked test files."
            )

            if builder_fn is not None:
                patch_text = await asyncio.to_thread(builder_fn, attempt, builder_prompt, anti_spin_warning)
            else:
                model = model_names[0] if model_names else "magic"
                sys_p = build_project.BOOTSTRAP_SYSTEM_PROMPT if not editable_src else build_project.BUILD_SYSTEM_PROMPT
                resp = await router.route(
                    model, builder_prompt, system=sys_p, max_tokens=build_project.DIFF_MAX_TOKENS
                )
                patch_text = resp.text if resp.ok else ""

            parsed_files = build_project.parse_file_blocks(patch_text or "")
            diff_entries = builder_guardrails.parse_unified_diff_per_file(patch_text or "")
            diff_targets = [e["b_path"] for e in diff_entries]
            tamper_targets = [k for k in list(parsed_files.keys()) + diff_targets if k in locked_hashes]
            if tamper_targets:
                # Immediately reject Builder attempt that tries to alter locked tests
                _emit("ROLLBACK", "Builder attempted to modify locked test file(s)", ", ".join(tamper_targets))
                stage_trace.append("ROLLBACK")
                sig = compute_error_signature("sha256_lock_check", 1, "", f"tampered:{tamper_targets}", wt_path=wt)
                error_signatures.append(sig)
                attempt_history.append({"attempt": attempt, "passed": False, "failed_gate": 2, "tampered": True, "sig": sig})
                last_sig = sig
                anti_spin_warning = (
                    f"Previous attempt tried to modify locked test(s) {tamper_targets} and was rejected. "
                    "Do not touch locked test files."
                )
                last_err_context = anti_spin_warning
                _persist(extra_compiler=last_err_context)
                continue

            # Guardrails for whole-file blocks (new files only) + unified diffs (existing files)
            guard_err = ""
            if parsed_files:
                for rel, content in parsed_files.items():
                    fw_chk = guard.validate_full_write(rel, content, create_new=True)
                    if not fw_chk.ok:
                        guard_err = fw_chk.reason
                        break
                if not guard_err:
                    written_now = build_project._safe_write_files_to_root(parsed_files, wt)
                    all_written_files.update(written_now)

            if not guard_err and diff_entries:
                d_ok, d_written, d_err = builder_guardrails.apply_unified_diff_guarded(guard, patch_text or "")
                if not d_ok:
                    guard_err = d_err
                else:
                    all_written_files.update(d_written)

            if guard_err:
                _emit("ROLLBACK", "Builder guardrail rejected edit", guard_err[:120])
                stage_trace.append("ROLLBACK")
                revert_builder_changes(wt, pristine_tests)
                sig = compute_error_signature("builder_guardrail", 1, "", guard_err, wt_path=wt)
                error_signatures.append(sig)
                attempt_history.append({"attempt": attempt, "passed": False, "guard_blocked": True, "sig": sig})
                last_sig = sig
                last_err_context = guard_err
                _persist(extra_compiler=guard_err)
                continue

            # Check SHA-256 tamper even if Builder ran external writes or overwrote files
            ok_lock, tampered_now = check_locked_test_integrity(wt, locked_hashes)
            if not ok_lock:
                _emit("ROLLBACK", "Locked test hash mismatch — rejecting diff", ", ".join(tampered_now))
                stage_trace.append("ROLLBACK")
                revert_builder_changes(wt, pristine_tests)
                sig = compute_error_signature("sha256_lock_check", 1, "", f"tampered:{tampered_now}", wt_path=wt)
                error_signatures.append(sig)
                attempt_history.append({"attempt": attempt, "passed": False, "failed_gate": 2, "tampered": True, "sig": sig})
                last_sig = sig
                anti_spin_warning = (
                    f"Previous attempt failed with identical error [{sig}] (tampered locked test) and was reverted. "
                    "Do not repeat this approach."
                )
                last_err_context = f"Locked test hash check failed: {', '.join(tampered_now)}"
                _persist(extra_compiler=last_err_context)
                continue

            # Stage 3: Strict sequential Gates 1 -> 2 -> 3
            funnel = await asyncio.to_thread(
                run_fast_fail_funnel,
                wt,
                locked_hashes,
                deploy_cfg=effective_deploy,
                emit_stage=lambda s, l, d="": (_emit(s, l, d), stage_trace.append(s)),
            )
            final_funnel = funnel
            inferred_stack = str(funnel.get("stack") or inferred_stack)

            if funnel.get("passed"):
                # Check Stage 5 Deterministic Release Gate
                ok_lock_end, bad_end = check_locked_test_integrity(wt, locked_hashes)
                if not ok_lock_end:
                    _emit("ROLLBACK", "Release gate aborted: locked test hash changed", ", ".join(bad_end))
                    stage_trace.append("ROLLBACK")
                    discard_isolated_workspace(ws)
                    _persist(extra_compiler="locked test tampered at release")
                    return {
                        "applied": False, "released": False, "baseline_red": baseline_red,
                        "failed_gate": 2, "attempts": attempt, "stage_trace": stage_trace,
                        "reason": f"Locked acceptance test hash mismatch: {', '.join(bad_end)}",
                    }

                if require_red_to_green and locked_hashes and not baseline_red:
                    _emit("ROLLBACK", "Release gate aborted: baseline did not fail (no FAIL->PASS proof)", "")
                    stage_trace.append("ROLLBACK")
                    discard_isolated_workspace(ws)
                    _persist(extra_compiler="baseline test passed before implementation (no red-to-green proof)")
                    return {
                        "applied": False, "released": False, "baseline_red": False,
                        "failed_gate": 2, "attempts": attempt, "stage_trace": stage_trace,
                        "reason": "Acceptance test already passed before Builder implementation (no FAIL -> PASS proof).",
                    }

                # For Gremlin/Magic self-edits, require full green scripts/heavy.sh
                if self_improve.is_magic_self_repo(target_abs):
                    _emit("GATE 3", "Running full scripts/heavy.sh self-edit regression gate", Path(wt).name)
                    heavy_ok, heavy_out = await asyncio.to_thread(self_improve.run_heavy_verification, wt)
                    if not heavy_ok:
                        _emit("ROLLBACK", "scripts/heavy.sh failed — discarding worktree", "")
                        stage_trace.append("ROLLBACK")
                        attempt_history.append({"attempt": attempt, "passed": False, "failed_gate": 3, "heavy": False})
                        last_err_context = f"scripts/heavy.sh failed:\n{heavy_out[-2500:]}"
                        sig = compute_error_signature("scripts/heavy.sh", 1, heavy_out, "", wt_path=wt)
                        error_signatures.append(sig)
                        if last_sig == sig:
                            revert_builder_changes(wt, pristine_tests)
                            anti_spin_warning = (
                                f"Previous attempt failed with identical error [{sig}] and was reverted. "
                                "Do not repeat this approach."
                            )
                        last_sig = sig
                        _persist(extra_compiler=last_err_context, artifact=funnel.get("artifact"))
                        continue

                attempt_history.append({"attempt": attempt, "passed": True, "passed_gates": 3})
                return _finalize_verified_release(
                    attempts_used=attempt,
                    files_for_release=sorted(all_written_files or parsed_files.keys()),
                    funnel_res=funnel,
                )

            # Stage 4 Failure + Anti-Spin Check
            failed_gate = int(funnel.get("failed_gate") or 1)
            passed_now = int(funnel.get("passed_gates") or 0)
            out_txt = str(funnel.get("stdout") or "")
            err_txt = str(funnel.get("stderr") or "")
            cmd_txt = str(funnel.get("command") or "")
            rc = int(funnel.get("exit_code") or 1)
            sig = compute_error_signature(cmd_txt, rc, out_txt, err_txt, wt_path=wt)
            error_signatures.append(sig)

            reverted = False
            if sig == last_sig or failed_gate <= highwater_passed:
                revert_builder_changes(wt, pristine_tests)
                reverted = True
                _emit("ROLLBACK", f"Anti-spin rollback triggered (sig [{sig}])", f"Gate {failed_gate}")
                stage_trace.append("ROLLBACK")
                if sig == last_sig:
                    anti_spin_warning = (
                        f"Previous attempt failed with identical error [{sig}] and was reverted. "
                        "Do not repeat this approach."
                    )
                else:
                    anti_spin_warning = (
                        f"Previous attempt regressed on Gate {failed_gate} with error [{sig}] and was reverted. "
                        "Do not repeat this approach."
                    )
            else:
                anti_spin_warning = ""

            highwater_passed = max(highwater_passed, passed_now)
            last_sig = sig
            last_err_context = f"Gate {failed_gate} (`{cmd_txt}` exited {rc}) [sig={sig}]:\n{(err_txt + '\n' + out_txt).strip()[-3000:]}"
            attempt_history.append({
                "attempt": attempt,
                "passed": False,
                "failed_gate": failed_gate,
                "sig": sig,
                "reverted": reverted,
            })
            _persist(extra_compiler=last_err_context, extra_log=out_txt[-1500:], artifact=funnel.get("artifact"))

        # Retry cap exhausted -> discard isolated worktree cleanly
        _emit("ROLLBACK", f"Retry cap ({cap}) exhausted — discarding worktree cleanly", Path(target_abs).name)
        stage_trace.append("ROLLBACK")
        discard_isolated_workspace(ws)
        return {
            "applied": False,
            "committed": False,
            "released": False,
            "baseline_red": baseline_red,
            "verify_passed": False,
            "verify_stack": inferred_stack,
            "verify_command": final_funnel.get("command"),
            "verify_exit_code": final_funnel.get("exit_code", 1),
            "attempts": cap,
            "fix_attempts": cap,
            "locked_test_hashes": dict(locked_hashes),
            "attempt_history": attempt_history,
            "error_signatures": error_signatures,
            "stage_trace": stage_trace,
            "reason": last_err_context or "Adversarial verification failed after retry cap",
        }
    except Exception as exc:
        discard_isolated_workspace(ws)
        return {
            "applied": False,
            "committed": False,
            "released": False,
            "stage_trace": [*stage_trace, "ROLLBACK"],
            "reason": f"adversarial build aborted: {exc}",
        }
