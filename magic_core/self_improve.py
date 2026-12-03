"""
Lets Magic improve its own codebase using whichever models are
registered (local and/or API, one or several at once).

Flow:
  1. gather_source()   -- read Magic's own .py files
  2. propose_patch()   -- one or more models see the source + a goal,
                          each proposes a unified diff; if more than one
                          model is given, a synthesizer model merges the
                          proposals into a single final diff
  3. apply_patch()     -- git-checked apply: validated with `git apply
                          --check` first, then applied, then every
                          changed file is py_compile'd. If anything
                          fails, the change is reverted automatically.
                          If it passes, it's committed so it's always
                          one `git revert` away from undone.

This is intentionally conservative: no change lands without passing a
compile check, and every landed change is a discrete, revertible git
commit. Nothing here lets a model touch anything outside this repo.
"""
from __future__ import annotations
import asyncio
import collections
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional

from .router import Router
from .sandbox import SecureExecutionSandbox
from . import mutation_log
from . import teacher
from . import review as review_mod
from .process_lock import git_mutation_lock, AlreadyRunning

SELF_IMPROVE_SYSTEM_PROMPT = (
    "You are improving the source code of an AI orchestrator called Magic. "
    "You will be shown its current source files and a goal. Respond with "
    "ONLY a valid unified diff (git-style, with ---/+++ headers and @@ hunks) "
    "that achieves the goal. No explanation, no markdown fences, no commentary "
    "-- just the raw diff. Keep changes minimal and focused on the stated goal. "
    "Never remove the sandboxing, safety checks, or error handling that already "
    "exist in the code."
)

MERGE_SYSTEM_PROMPT = (
    "You are merging several proposed unified diffs (from different AI models) "
    "that all attempt the same goal against the same source. Pick the best "
    "single approach, or combine the strongest parts, and output ONE final "
    "unified diff that applies cleanly. Output ONLY the diff, nothing else."
)


def gather_source(root: str, package: str = "magic_core") -> dict[str, str]:
    """Read every .py file in the given package, keyed by relative path."""
    base = Path(root) / package
    out = {}
    for path in base.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        rel = str(path.relative_to(root))
        out[rel] = path.read_text()
    return out


def _format_source_dump(source: dict[str, str]) -> str:
    chunks = []
    for path, content in source.items():
        chunks.append(f"--- FILE: {path} ---\n{content}")
    return "\n\n".join(chunks)


# Even backends/base.py's own default (bumped 512 -> 1536 after this
# same discovery) is tuned for a chat reply, not a unified diff -- a
# diff for even a small, multi-file change needs real room for headers,
# @@ hunks, and every changed line prefixed with +/-. Confirmed by
# testing: at the old 512-token default, both a local model AND gemini
# (as the teacher fallback) came back with diffs truncated mid-hunk-
# header, with no file content at
# all -- not a model-quality problem, just not enough token budget for
# what was being asked.
DIFF_MAX_TOKENS = 4096

# The whole magic_core dump is ~300K tokens -- far past any local window, so it
# would be truncated to garbage. Select the files most relevant to the goal,
# WHOLE (never cut mid-file), up to a char budget (~chars/4 tokens).
SOURCE_BUDGET_CHARS = int(os.environ.get("MAGIC_SELFIMPROVE_SOURCE_CHARS", "96000"))

_STOP = {
    "the", "a", "an", "and", "or", "to", "of", "in", "on", "for", "with", "that",
    "this", "it", "is", "are", "be", "make", "add", "fix", "use", "should", "when",
    "from", "into", "magic", "code", "file", "files", "function", "method", "class",
    "not", "dont", "its", "can", "more", "better", "every", "all", "any", "new",
    "out", "up", "off", "harness", "loop", "loops", "stronger", "everything",
}


def _goal_tokens(text: str) -> set:
    return {w for w in re.findall(r"[a-z0-9_]+", (text or "").lower())
            if len(w) >= 3 and w not in _STOP}


def select_relevant(source: dict, goal: str,
                    budget_chars: int = SOURCE_BUDGET_CHARS) -> dict:
    """Files most relevant to `goal`, whole, within a char budget. Files the
    goal names by module stem are always kept (even if large); the rest fill the
    remaining budget by goal-term frequency. Never returns empty or a mid-file
    cut. Small packages (dump <= budget) are returned unchanged."""
    if sum(len(c) + len(p) + 20 for p, c in source.items()) <= budget_chars:
        return source

    gt = _goal_tokens(goal)
    scored = []
    for path, content in source.items():
        stem = path.rsplit("/", 1)[-1].rsplit(".", 1)[0].lower()
        named = stem in gt
        freq = collections.Counter(re.findall(r"[a-z0-9_]+", content.lower()))
        # cap each term so one huge file can't dominate on sheer length
        score = sum(min(freq.get(g, 0), 20) for g in gt) + (1000 if named else 0)
        scored.append((score, len(content), path))
    scored.sort(key=lambda t: (-t[0], t[1]))  # score desc, then smaller first

    picked, used = {}, 0
    # forced: anything the goal names by stem, in regardless of size
    for score, size, path in scored:
        if score >= 1000:
            picked[path] = source[path]
            used += size + len(path) + 20
    for score, size, path in scored:
        if path in picked:
            continue
        if score <= 0 and picked:
            break  # nothing else is relevant
        chunk = size + len(path) + 20
        if used + chunk > budget_chars and picked:
            continue  # too big -- try smaller lower-scored files instead
        picked[path] = source[path]
        used += chunk
    if not picked:  # defensive: at least the single top-scored file
        top = scored[0][2]
        picked[top] = source[top]
    return picked


def _source_dump_for_goal(root: str, goal: str) -> str:
    return _format_source_dump(select_relevant(gather_source(root), goal))


async def propose_patch(
    router: Router,
    model_names: list[str],
    goal: str,
    root: str,
    synthesizer: Optional[str] = None,
) -> str:
    """Ask one or more models to propose a diff; merge if more than one."""
    source_dump = _source_dump_for_goal(root, goal)
    prompt = f"Goal: {goal}\n\nCurrent source:\n\n{source_dump}"

    if len(model_names) == 1:
        result = await router.route(model_names[0], prompt, system=SELF_IMPROVE_SYSTEM_PROMPT, max_tokens=DIFF_MAX_TOKENS)
        return result.text

    results = await router.broadcast(model_names, prompt, system=SELF_IMPROVE_SYSTEM_PROMPT, max_tokens=DIFF_MAX_TOKENS)
    proposals_text = "\n\n".join(
        f"=== Proposal from {name} ===\n{r.text if r.ok else f'[failed: {r.error}]'}"
        for name, r in results.items()
    )
    merge_prompt = f"Goal: {goal}\n\n{proposals_text}\n\nMerge into one final diff."
    synth = synthesizer or model_names[0]
    merged = await router.route(synth, merge_prompt, system=MERGE_SYSTEM_PROMPT, max_tokens=DIFF_MAX_TOKENS)
    return merged.text


TEACHER_PROPOSE_SYSTEM_PROMPT = (
    "You are helping an AI orchestrator's own local model learn to improve its own source "
    "code. It was unable to produce a working unified diff for the stated goal after "
    "several tries. Solve it yourself: respond with ONLY a valid unified diff (git-style, "
    "with ---/+++ headers and @@ hunks) that achieves the goal -- no explanation, no "
    "markdown fences, no commentary. Never remove the sandboxing, safety checks, or error "
    "handling that already exist in the code. This becomes teaching material for the local "
    "model, so keep it clean, correct, and exactly as minimal as the goal requires."
)


async def propose_with_retry_and_teacher(
    router: Router,
    model_names: list[str],
    goal: str,
    root: str,
    teacher_model: str,
    max_local_attempts: int = 3,
) -> tuple[str, bool]:
    """The local model is genuinely flaky at this -- confirmed by testing
    that the SAME goal sometimes gets a real, working diff and sometimes
    comes back completely empty. Retries a few times (cheap: same model,
    already loaded) before falling back to `teacher_model` to actually
    solve it. Returns (patch, used_teacher) -- used_teacher tells the
    caller to log this in the learning log (see _log_teacher_assist)."""
    patch = ""
    for _ in range(max_local_attempts):
        patch = await propose_patch(router, model_names, goal, root)
        if patch and patch.strip() and check_patch_applies(patch, root)[0]:
            return patch, False

    source_dump = _source_dump_for_goal(root, goal)
    prompt = f"Goal: {goal}\n\nCurrent source:\n\n{source_dump}"
    result = await router.route(teacher_model, prompt, system=TEACHER_PROPOSE_SYSTEM_PROMPT, max_tokens=DIFF_MAX_TOKENS)
    teacher_patch = result.text if result.ok else ""

    if teacher_patch.strip():
        ok, err = check_patch_applies(teacher_patch, root)
        if not ok:
            # One corrective round rather than giving up -- feeding back
            # git's own error is much more actionable than a generic
            # "try again" (it names exactly which hunk's line count is
            # wrong), and the teacher call is the rare/expensive path
            # already, worth the extra round-trip.
            fix_prompt = (
                f"Goal: {goal}\n\nYour diff:\n{teacher_patch}\n\n"
                f"git apply rejected it as structurally invalid:\n{err}\n\n"
                "Fix the diff so it applies cleanly -- check every @@ hunk header's line "
                "count matches the actual number of +/-/context lines that follow it."
            )
            retry = await router.route(teacher_model, fix_prompt, system=TEACHER_PROPOSE_SYSTEM_PROMPT, max_tokens=DIFF_MAX_TOKENS)
            if retry.ok and retry.text.strip():
                teacher_patch = retry.text

    return teacher_patch, True


def _log_teacher_assist(root: str, goal: str, teacher_model: str, patch: str) -> None:
    """Records this goal and the teacher's working solution in the same
    learning_log.jsonl schema teacher.py's teach_from_error uses."""
    from .learning_log import append_learning_log
    append_learning_log(root, {
        "prompt": f"How would you change your own code to: {goal}?",
        "final_answer": patch,
        "kind": "teacher_correction",
        "teacher_model": teacher_model,
        "consulted_models": [teacher_model],
        "note": "local model couldn't produce a working diff after retrying; teacher solved it directly",
    })


def _run(cmd: list[str], cwd: str) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)


def is_magic_self_repo(root: str) -> bool:
    """Return True when `root` looks like Magic's own repo rather than a small throwaway folder."""
    rp = Path(root)
    return (rp / "magic_core").is_dir() and (rp / "scripts" / "heavy.sh").is_file()


def current_branch(root: str) -> str:
    """Return current checked-out git branch name in `root`, or '' on error."""
    r = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], root)
    return r.stdout.strip() if r.returncode == 0 else ""


def create_isolated_self_edit_worktree(
    root: str,
    prefix: str = "magic-self-edit",
) -> tuple[str, str]:
    """Create a dedicated branch + worktree off HEAD so `main` is never modified directly."""
    branch = f"{prefix}-{int(time.time())}-{os.getpid()}"
    wt = tempfile.mkdtemp(prefix=f"{prefix}-")
    res = subprocess.run(
        ["git", "-C", str(root), "worktree", "add", "-b", branch, wt, "HEAD"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if res.returncode != 0:
        shutil.rmtree(wt, ignore_errors=True)
        raise RuntimeError(f"failed to create isolated worktree: {res.stderr.strip()}")
    return wt, branch


def cleanup_isolated_worktree(
    root: str,
    wt: str,
    branch: Optional[str] = None,
    *,
    delete_branch: bool = False,
) -> None:
    """Remove worktree directory, optionally deleting the branch if verification failed."""
    subprocess.run(
        ["git", "-C", str(root), "worktree", "remove", "--force", wt],
        capture_output=True,
        text=True,
        timeout=30,
    )
    shutil.rmtree(wt, ignore_errors=True)
    if delete_branch and branch:
        subprocess.run(
            ["git", "-C", str(root), "branch", "-D", branch],
            capture_output=True,
            text=True,
            timeout=30,
        )


def run_heavy_verification(root: str, *, timeout: int = 900) -> tuple[bool, str]:
    """Run `<root>/scripts/heavy.sh` test gate inside `root`."""
    heavy_sh = Path(root) / "scripts" / "heavy.sh"
    if not heavy_sh.is_file():
        return False, "scripts/heavy.sh not found"
    venv_py = Path(root) / "venv" / "bin" / "pytest"
    if venv_py.is_file():
        cmd = [
            "bash",
            str(heavy_sh),
            "venv/bin/pytest",
            "-n",
            "4",
            "-q",
            "--tb=short",
            "--ignore=tests/test_private_features.py",
        ]
    else:
        cmd = ["bash", str(heavy_sh), sys.executable, "-m", "pytest", "-q"]
    try:
        proc = subprocess.run(cmd, cwd=root, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        err = e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
        return False, f"scripts/heavy.sh timed out after {timeout}s\n{out}\n{err}".strip()
    combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    return proc.returncode == 0, combined


def check_patch_applies(patch_text: str, root: str) -> tuple[bool, str]:
    """`git apply --check` only, no actual apply -- lets a caller catch a
    STRUCTURALLY broken diff (most often a wrong line count in an `@@`
    hunk header, confirmed by testing: a model can write real, sensible
    file content and still get that count wrong, which two reviewers
    reading it conceptually will happily approve since the content
    itself looks right) before spending a whole review gate on a patch
    that was always going to fail at apply_patch's own identical check.
    Git-inits root first if needed, same as apply_patch, since the check
    itself needs a git context to run at all."""
    root = str(Path(root).resolve())

    if is_magic_self_repo(root) and current_branch(root) == "main":
        return {
            "applied": False,
            "reason": "refusing to modify Magic repo directly on branch 'main' -- use an isolated git branch or worktree",
        }
    if not (Path(root) / ".git").exists():
        _run(["git", "init"], root)
        _run(["git", "config", "user.email", "magic@localhost"], root)
        _run(["git", "config", "user.name", "Magic"], root)
        _run(["git", "add", "-A"], root)
        _run(["git", "commit", "-m", "baseline before self-improvement"], root)

    with tempfile.NamedTemporaryFile("w", suffix=".patch", delete=False) as f:
        f.write(patch_text)
        patch_path = f.name
    try:
        # Same check apply_patch makes, so a doomed patch fails before review.
        _run(["git", "update-index", "-q", "--refresh"], root)
        check = _run(["git", "apply", "--check", "--index", patch_path], root)
        return check.returncode == 0, check.stderr
    finally:
        os.unlink(patch_path)


async def apply_patch(
    patch_text: str,
    root: str,
    goal: str,
    applied_by: str,
    run_tests: bool = False,
    test_timeout: int = 300,
    router: Optional[Router] = None,
    teach_on_failure: bool = False,
    teacher_model: str = "gemini",
) -> dict:
    """
    Validates and applies a unified diff against `root`, using git for
    safety. Returns a dict describing what happened -- never raises for
    an expected failure (bad patch, compile error, failing tests); those
    come back as {"applied": False, "reason": ...}.

    If `run_tests` is True, pytest runs (via SecureExecutionSandbox --
    confined cwd and a minimal PATH, not just a raw subprocess call)
    after the compile check and before the commit. Any test failure
    triggers the same rollback used for a compile failure. Off by
    default since a full suite can be slow or may not exist yet for
    every project state.

    If `teach_on_failure` is True (needs `router`), a real compile or
    test failure -- the patch actually ran and hit something concrete,
    not just "didn't apply cleanly" -- gets explained and corrected by
    `teacher_model` (see teacher.py) and logged. Purely a learning signal: the correction is never
    auto-applied here, and a failed teacher call never blocks returning
    the original failure result. Off by default, same as run_tests.
    """
    root = str(Path(root).resolve())

    if is_magic_self_repo(root) and current_branch(root) == "main":
        return {
            "applied": False,
            "reason": "refusing to modify Magic repo directly on branch 'main' -- use an isolated git branch or worktree",
        }

    # Unconditional immutable safety lock: no caller (including consult-override
    # or direct apply_patch) may ever modify protected paths, weaken safety rails,
    # or violate .magic/decisions.md rules.
    from . import pregate as _pg
    hard_blocks = (
        _pg._protected_path_edits(patch_text)
        + _pg._safety_regressions(patch_text)
        + _pg.decision_violations(patch_text)
    )
    if hard_blocks:
        return {
            "applied": False,
            "reason": "blocked by immutable safety gate: " + "; ".join(hard_blocks[:3]),
        }

    if not (Path(root) / ".git").exists():
        _run(["git", "init"], root)
        _run(["git", "config", "user.email", "magic@localhost"], root)
        _run(["git", "config", "user.name", "Magic"], root)
        _run(["git", "add", "-A"], root)
        _run(["git", "commit", "-m", "baseline before self-improvement"], root)
    else:
        # repo-local identity fallback in case global git config isn't set
        _run(["git", "config", "user.email", "magic@localhost"], root)
        _run(["git", "config", "user.name", "Magic"], root)

    with tempfile.NamedTemporaryFile("w", suffix=".patch", delete=False) as f:
        f.write(patch_text)
        patch_path = f.name

    revert_on_cancel = None
    try:
        # The tree may hold the user's uncommitted work, so everything below
        # touches only the patch's own files. --index also refuses a patch
        # on a file with uncommitted edits instead of mixing into them.
        staged = _run(["git", "diff", "--cached", "--name-only"], root).stdout.splitlines()
        if staged:
            return {"applied": False,
                    "reason": f"staged changes already present: {', '.join(staged)}"}

        # --index would otherwise reject a file that was only touched, not changed.
        _run(["git", "update-index", "-q", "--refresh"], root)
        check = _run(["git", "apply", "--check", "--index", patch_path], root)
        if check.returncode != 0:
            return {"applied": False, "reason": f"patch does not apply cleanly:\n{check.stderr}"}

        target_files = sorted({
            m.group(1).strip()
            for m in re.finditer(r"^(?:\+\+\+|---)\s+(?:[ab]/)?([^\t\r\n]+)", patch_text, re.M)
            if m.group(1).strip() and m.group(1).strip() != "/dev/null"
        })
        try:
            mutation_log.append_mutation(root, {
                "kind": "self_improve_inflight",
                "status": "in_flight",
                "goal": goal,
                "applied_by": applied_by,
                "files_changed": target_files,
            })
        except Exception:
            pass

        apply_result = _run(["git", "apply", "--index", patch_path], root)
        if apply_result.returncode != 0:
            return {"applied": False, "reason": f"git apply failed:\n{apply_result.stderr}"}

        # --index staged the patch, new files included, so they get
        # compile-checked below and `apply -R` removes them on a revert.
        changed = _run(["git", "diff", "--cached", "--name-only", "HEAD"], root).stdout.splitlines()

        def _revert():
            _run(["git", "apply", "-R", "--index", patch_path], root)

        revert_on_cancel = _revert

        async def _maybe_teach(error_detail: str) -> None:
            """Only called on a real, concrete failure (compile error,
            failing test) -- never on "didn't apply cleanly", which is
            more of a context-mismatch than something worth teaching
            from. Best-effort: an unexpected error here should never
            block returning the actual failure result below."""
            if not (teach_on_failure and router):
                return
            try:
                await teacher.teach_from_error(
                    router, teacher_model, task=goal, attempt=patch_text, error=error_detail, root=root,
                )
            except Exception:
                pass

        for rel_path in changed:
            if rel_path.endswith(".py"):
                compile_check = subprocess.run(
                    ["python3", "-m", "py_compile", rel_path], cwd=root,
                    capture_output=True, text=True,
                )
                if compile_check.returncode != 0:
                    _revert()
                    await _maybe_teach(f"{rel_path} failed to compile:\n{compile_check.stderr}")
                    return {
                        "applied": False,
                        "reason": f"reverted -- {rel_path} failed to compile:\n{compile_check.stderr}",
                    }

        # What actually got checked, for the task receipt (receipt.py):
        # "passed" only when pytest ran tests and they passed -- exit 5
        # (zero tests collected) is let through below but is NOT a pass.
        checks = {"compiled": [p for p in changed if p.endswith(".py")],
                  "tests": "not_run", "test_summary": ""}

        # Optional pytest gate: revert everything on any test failure,
        # same as a compile failure. Runs via SecureExecutionSandbox
        # rather than a raw subprocess call -- confined cwd, minimal PATH.
        if run_tests:
            sandbox = SecureExecutionSandbox(root, timeout_seconds=test_timeout)
            pytest_cmd = f"{shlex.quote(sys.executable)} -m pytest"
            test_run = await sandbox.run_safe_command(pytest_cmd)

            if test_run.timed_out:
                _revert()
                return {
                    "applied": False,
                    "reason": f"reverted -- test suite did not finish within {test_timeout}s",
                }

            # pytest exits 5 when it collects zero tests -- that's an
            # empty/missing suite, not a regression, so don't block on it.
            if test_run.exit_code not in (0, 5):
                _revert()
                if "No module named pytest" in test_run.stderr:
                    return {
                        "applied": False,
                        "reason": "reverted -- pytest is not installed (pip install pytest) "
                                  "but run_tests=True was requested",
                    }
                await _maybe_teach(f"test suite failed:\n{test_run.stdout}\n{test_run.stderr}")
                return {
                    "applied": False,
                    "reason": f"reverted -- test suite failed:\n{test_run.stdout}\n{test_run.stderr}",
                }
            from .receipt import pytest_summary
            checks["tests"] = "none" if test_run.exit_code == 5 else "passed"
            checks["test_summary"] = pytest_summary(test_run.stdout)

        if is_magic_self_repo(root):
            heavy_ok, heavy_out = await asyncio.to_thread(run_heavy_verification, root)
            if not heavy_ok:
                _revert()
                await _maybe_teach(f"scripts/heavy.sh failed:\n{heavy_out[-2000:]}")
                return {
                    "applied": False,
                    "reason": f"reverted -- scripts/heavy.sh verification failed:\n{heavy_out[-2000:]}",
                }
            checks["heavy"] = "passed"

        revert_on_cancel = None
        commit_msg = f"self-improve ({applied_by}): {goal}"
        commit = _run(["git", "commit", "-m", commit_msg], root)
        if commit.returncode != 0:
            _revert()  # left staged, it would block every later self-edit
            return {
                "applied": False,
                "committed": False,
                "commit_message": commit_msg,
                "files_changed": changed,
                "reason": f"reverted -- commit failed: {commit.stderr}",
                "checks": checks,
            }
        mutation_log.append_mutation(root, {
            "kind": "self_improve",
            "goal": goal,
            "applied_by": applied_by,
            "files_changed": changed,
            "commit_message": commit_msg,
        })
        return {"applied": True, "committed": True, "commit_message": commit_msg, "files_changed": changed,
                "checks": checks}
    except asyncio.CancelledError:
        if revert_on_cancel:
            revert_on_cancel()
        try:
            mutation_log.append_mutation(root, {
                "kind": "self_improve_aborted",
                "status": "aborted",
                "goal": goal,
                "applied_by": applied_by,
            })
        except Exception:
            pass
        raise
    finally:
        os.unlink(patch_path)


async def run_self_edit(
    router: Router,
    root: str,
    goal: str,
    model_names: list[str],
    reviewer_a: str = "gemini",
    reviewer_b: str = "gemini",
    run_tests: bool = True,
    allow_consult_override: bool = False,
    consult_models: Optional[list[str]] = None,
    teach_on_failure: bool = False,
    teacher_model: str = "gemini",
    patch: Optional[str] = None,
    used_teacher: bool = False,
    use_build_loop: Optional[bool] = None,
) -> dict:
    """Non-interactive version of main.py's cmd_improve -- same propose ->
    two-reviewer gate -> apply pipeline, but returns a plain dict instead
    of printing, so a caller that isn't a terminal (the /admin/self-edit
    HTTP route) can drive it. This is the one function both the CLI
    `improve`/`auto-fix` commands and the app's admin panel should call,
    so there is exactly one place the review gate can be bypassed by
    mistake, not two independently-maintained copies of it.

    Still requires the admin token at the HTTP layer (see server.py) --
    this only ever runs for a caller who already holds that, the same
    trust tier as /admin/execute and /admin/rollback. The two-reviewer
    approval (or explicit unanimous-consult-override opt-in) still
    applies underneath regardless of who's asking. `patch` lets a caller
    that already ran propose_patch itself (main.py's cmd_improve, so its
    dry-run preview and the patch actually reviewed/applied are the same
    proposal, not two separate model calls) skip proposing again here."""
    from . import build_loop
    loop_on = build_loop.enabled() if use_build_loop is None else bool(use_build_loop)

    if is_magic_self_repo(root) and current_branch(root) == "main":
        try:
            with git_mutation_lock(root):
                wt, branch = create_isolated_self_edit_worktree(root)
                keep_branch = False
                try:
                    res = await run_self_edit(
                        router,
                        wt,
                        goal,
                        model_names,
                        reviewer_a=reviewer_a,
                        reviewer_b=reviewer_b,
                        run_tests=run_tests,
                        allow_consult_override=allow_consult_override,
                        consult_models=consult_models,
                        teach_on_failure=teach_on_failure,
                        teacher_model=teacher_model,
                        patch=patch,
                        used_teacher=used_teacher,
                        use_build_loop=use_build_loop,
                    )
                    keep_branch = bool(res.get("applied") and res.get("committed", True))
                    res["branch"] = branch
                    res["isolated_worktree"] = True
                    res["main_untouched"] = True
                    return res
                finally:
                    cleanup_isolated_worktree(root, wt, branch, delete_branch=not keep_branch)
        except AlreadyRunning as e:
            return {"applied": False, "reason": str(e)}

    if loop_on and patch is None:
        return await build_loop.run_self_improve_loop(
            router,
            root,
            goal,
            model_names,
            reviewer_a=reviewer_a,
            reviewer_b=reviewer_b,
            run_tests=run_tests,
            teach_on_failure=teach_on_failure,
            teacher_model=teacher_model,
        )

    try:
        with git_mutation_lock(root):
            if patch is None:
                patch, used_teacher = await propose_with_retry_and_teacher(
                    router, model_names, goal, root, teacher_model,
                )

            # Free the proposer(s)' VRAM before the review gate starts --
            # otherwise a local reviewer's own load can fail outright if
            # a local proposer is still resident (see review.py's
            # _unload_if_local docstring for the confirmed failure mode).
            for name in model_names:
                try:
                    backend = router.registry.get(name)
                    if backend.info.kind in ("local_gguf", "local_vlm"):
                        await backend.unload()
                except Exception:
                    pass

            fixer = model_names[0]
            # Doc-lookup: verify the change against LIVE docs, same web-check
            # the chat path got -- reviewers judge the patch with current docs
            # in hand, not just compile+tests. Best-effort; no-op when the goal
            # isn't a searchable/technical one.
            _review_system = review_mod.REVIEW_SYSTEM_PROMPT
            try:
                from . import autoresearch as _ar
                _srcs, _ev = await _ar.gather(goal)
                if _srcs and _ev:
                    _review_system = _review_system + (
                        "\n\nLive docs that may bear on this change -- check the "
                        "patch against them and flag any outdated or wrong API/flag:\n"
                        + _ev[:2500])
            except Exception:
                pass
            outcome = await review_mod.review_and_revise(
                router, patch, goal, reviewer_a=reviewer_a, reviewer_b=reviewer_b, fixer=fixer,
                root=root, run_tests=run_tests, review_system=_review_system,
            )
            review_history = [
                {"reviewer": r.reviewer, "approved": r.approved, "feedback": r.feedback}
                for r in outcome.history
            ]
            applied_by = f"{','.join(model_names)} (reviewed by {reviewer_a},{reviewer_b})"

            if not outcome.approved:
                # Never allow consult_override to bypass deterministic pre-gate,
                # hive:patch_auditor, or immutable protected-path/safety rules.
                from . import pregate as _pg
                hard_blocks = (
                    _pg._protected_path_edits(outcome.patch)
                    + _pg._safety_regressions(outcome.patch)
                    + _pg.decision_violations(outcome.patch)
                )
                blocked_by_hard_gate = bool(hard_blocks) or (
                    bool(outcome.history)
                    and not outcome.history[-1].approved
                    and outcome.history[-1].reviewer in ("pre-gate", "hive:patch_auditor")
                )
                if blocked_by_hard_gate:
                    why = "; ".join(hard_blocks[:3]) if hard_blocks else outcome.reason
                    return {
                        "applied": False,
                        "reason": f"blocked by immutable safety gate (consult override forbidden): {why}",
                        "patch": outcome.patch,
                        "review_history": review_history,
                    }

                if not (allow_consult_override and consult_models):
                    return {
                        "applied": False,
                        "reason": outcome.reason,
                        "patch": outcome.patch,
                        "review_history": review_history,
                    }

                override_outcome = await review_mod.consult_consensus_check(
                    router, outcome.patch, goal, consult_models
                )
                override_history = [
                    {"reviewer": r.reviewer, "approved": r.approved, "feedback": r.feedback}
                    for r in override_outcome.history
                ]
                if not override_outcome.approved:
                    return {
                        "applied": False,
                        "reason": override_outcome.reason,
                        "patch": override_outcome.patch,
                        "review_history": review_history,
                        "override_review_history": override_history,
                    }

                outcome = override_outcome
                review_history += override_history
                applied_by = (
                    f"{','.join(model_names)} (consult-consensus override: "
                    f"{','.join(consult_models)}, without {reviewer_a}/{reviewer_b} approval)"
                )

            result = await apply_patch(
                outcome.patch, root, goal, applied_by=applied_by,
                run_tests=run_tests, router=router,
                teach_on_failure=teach_on_failure, teacher_model=teacher_model,
            )
            result["review_history"] = review_history
            result["used_teacher"] = used_teacher
            if result.get("applied") and result.get("committed") and used_teacher:
                _log_teacher_assist(root, goal, teacher_model, outcome.patch)
            return result
    except AlreadyRunning as e:
        return {"applied": False, "reason": str(e)}
