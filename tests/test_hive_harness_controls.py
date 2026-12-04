"""Tests for Hive heavy-reasoning-loop harness controls:
  1. Living .magic/PLAN.md + aggressive deterministic context compaction
  2. Tool-call circuit breaker + streaming CoT/token n-gram stall abort & temp bump
  3. Disposable read-only spawn_scout sub-agent
  4. Hard-gated finish_task termination + SSE harness event streaming
"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

from magic_core import adversarial_gate as gate, build_project, hive_harness as hh
from magic_core.backends.base import GenerationResult, ModelBackend, ModelInfo
from magic_core.registry import ModelRegistry
from magic_core.router import Router


def _git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)
    return r.stdout.strip()


def _init_git_repo(root: Path, files: dict[str, str]) -> str:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    _git(root, "config", "user.email", "test@magic")
    _git(root, "config", "user.name", "magic")
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init")
    return _git(root, "rev-parse", "HEAD")


def test_context_compaction_strips_stale_dumps_and_keeps_anchors(tmp_path):
    wt = tmp_path / "wt"
    _init_git_repo(wt, {"app.py": "def value():\n    return 1\n"})
    # Make an active working-tree diff + living .magic/PLAN.md
    (wt / "app.py").write_text("def value():\n    return 42\n", encoding="utf-8")
    hh.write_plan_text(
        wt,
        "- [x] Inspect app.py\n- [ ] Fix edge case in value()\n",
    )

    stale_dump = "\n".join(f"RAW_FILE_LINE_{i:03d}: x = {i}" for i in range(420))
    resolved_trace = "Traceback (most recent call last):\nOLD_RESOLVED_TRACE_UNIQUE_MARKER"
    messages = [
        {"role": "user", "content": "SPEC: return 42"},
        {"role": "assistant", "content": "ACTION: read_file app.py"},
        {"role": "user", "content": f"TOOL OUTPUT (read_file):\n{stale_dump}"},
        {"role": "assistant", "content": "ACTION: run_shell pytest"},
        {"role": "user", "content": f"TOOL OUTPUT (run_shell):\n{resolved_trace}"},
    ]

    compactor = hh.ContextCompactor(context_window_tokens=16384, token_threshold_ratio=0.65, every_n_turns=3)
    assert compactor.should_compact(2, [{"role": "user", "content": "short"}]) == (False, "")
    assert compactor.should_compact(3, messages)[0] is True
    assert compactor.should_compact(2, messages, reported_prompt_tokens=11000)[0] is True

    rebuilt_sys, compacted_msgs, meta = compactor.compact(
        3,
        system_prompt="You are Hive Builder.",
        lessons_text="LESSON_RULE: Always backup branding.xml.bak before CSS edits.",
        spec_goal="SPEC_GOAL: Update app.value() to return 42 cleanly.",
        verifier_failure_summary="VERIFIER_LOCKED_FAIL: test_app.py failed (assert 1 == 42)",
        wt_path=wt,
        latest_tool_output="LATEST_GATE_ERR: SyntaxError on line 9 of utils.py",
        messages=messages,
    )

    assert len(compacted_msgs) == 1
    assert meta["dropped_turns"] == 4
    assert meta["after_chars"] < meta["before_chars"]

    assert "LESSON_RULE: Always backup branding.xml.bak" in rebuilt_sys
    body = compacted_msgs[0]["content"]
    assert "SPEC_GOAL: Update app.value() to return 42 cleanly." in body
    assert "VERIFIER_LOCKED_FAIL: test_app.py failed (assert 1 == 42)" in body
    assert "- [x] Inspect app.py" in body
    assert "- [ ] Fix edge case in value()" in body
    assert "+    return 42" in body
    assert "LATEST_GATE_ERR: SyntaxError on line 9 of utils.py" in body

    assert "RAW_FILE_LINE_250" not in body
    assert "OLD_RESOLVED_TRACE_UNIQUE_MARKER" not in body


def test_tool_call_circuit_breaker_blocks_duplicate_unchanged_tree(tmp_path):
    wt = tmp_path / "wt_cb"
    _init_git_repo(wt, {"calc.py": "def mul(a, b):\n    return 0\n"})
    breaker = hh.ToolCallCircuitBreaker()

    # 1) First call allowed
    ok1, warn1, h1 = breaker.check("run_shell", {"cmd": "  pytest -q  "}, wt)
    assert ok1 is True and warn1 is None

    # 2) Identical args (modulo whitespace) + zero file changes -> BLOCKED before execution
    ok2, warn2, h2 = breaker.check("run_shell", {"cmd": "pytest -q"}, wt)
    assert ok2 is False
    assert h1 == h2
    assert warn2 == hh.CIRCUIT_BREAKER_WARNING
    assert breaker.tripped_count == 1

    # 3) Modify file in workspace -> git tree hash changes -> allowed again
    (wt / "calc.py").write_text("def mul(a, b):\n    return a * b\n", encoding="utf-8")
    ok3, warn3, h3 = breaker.check("run_shell", {"cmd": "pytest -q"}, wt)
    assert ok3 is True and warn3 is None
    assert h3 != h1


def test_cot_stall_detector_aborts_early_and_retries_with_bumped_temperature():
    class _StallingStreamBackend(ModelBackend):
        def __init__(self):
            super().__init__(ModelInfo(name="gemma4-26b-a4b", kind="local"))
            self.calls: list[dict] = []
            self.closed_early = False

        async def generate(self, prompt, **kw):
            return GenerationResult(model=self.info.name, text="")

        async def generate_stream(self, prompt, system=None, max_tokens=1536, temperature=0.7, grammar=None):
            idx = len(self.calls)
            self.calls.append({"prompt": prompt, "temperature": temperature})
            if idx == 0:
                try:
                    window = "Wait let me double check the exact parser offset carefully before emitting anything "
                    for _ in range(5):
                        yield window
                    yield "NEVER_REACHED_TAIL"
                finally:
                    self.closed_early = True
            else:
                yield 'ACTION: read_file\n```json\n{"path": "app.py"}\n```'

    be = _StallingStreamBackend()
    reg = ModelRegistry()
    reg.backends["gemma4-26b-a4b"] = be
    router = Router(reg)
    stall_events: list[tuple[str, float, float]] = []

    text, used_temp, retried = asyncio.run(
        hh.stream_turn_with_stall_retry(
            router,
            "gemma4-26b-a4b",
            "Find the bug in app.py",
            temperature=0.25,
            on_stall=lambda why, old_t, new_t: stall_events.append((why, old_t, new_t)),
        )
    )
    assert be.closed_early is True
    assert retried is True
    assert used_temp == 0.40
    assert len(stall_events) == 1
    assert stall_events[0][1] == 0.25 and stall_events[0][2] == 0.40
    assert len(be.calls) == 2
    assert abs(be.calls[1]["temperature"] - 0.40) < 1e-6
    assert "NEVER_REACHED_TAIL" not in be.calls[1]["prompt"]
    assert "ACTION: read_file" in text

    # Also verify cap at 0.85
    class _AlwaysStallCueBackend(ModelBackend):
        async def generate(self, prompt, **kw):
            return GenerationResult(model=self.info.name, text="")

        async def generate_stream(self, prompt, system=None, max_tokens=1536, temperature=0.7, grammar=None):
            if temperature < 0.85:
                yield "Wait, let me double-check. Wait, let me double-check. Wait, let me double-check."
            else:
                yield 'ACTION: update_plan\n```json\n{"content": "- [ ] fix"}\n```'

    reg2 = ModelRegistry()
    reg2.backends["gemma4-26b-a4b"] = _AlwaysStallCueBackend(ModelInfo(name="gemma4-26b-a4b", kind="local"))
    _, capped_temp, retried2 = asyncio.run(
        hh.stream_turn_with_stall_retry(Router(reg2), "gemma4-26b-a4b", "go", temperature=0.80)
    )
    assert retried2 is True
    assert capped_temp == 0.85


def test_spawn_scout_is_readonly_and_distills_400_line_logs(tmp_path):
    wt = tmp_path / "wt_scout"
    huge_log = "\n".join(
        [f"NOISE_LOG_LINE_{i:03d}: normal startup tick" for i in range(420)]
        + ["src/parser.py:88: KeyError: missing 'header_id' field"]
    )
    _init_git_repo(
        wt,
        {
            "src/parser.py": "def parse(d):\n    return d['header_id']\n",
            "server.log": huge_log + "\n",
        },
    )

    class _ScoutMockBackend(ModelBackend):
        def __init__(self):
            super().__init__(ModelInfo(name="gemma4-26b-a4b", kind="local"))
            self.turn = 0

        async def generate(self, prompt, **kw):
            return GenerationResult(model=self.info.name, text="")

        async def generate_stream(self, prompt, system=None, max_tokens=1536, temperature=0.2, grammar=None):
            self.turn += 1
            if self.turn == 1:
                # Attempt illegal write inside read-only scout -> must be blocked
                yield 'ACTION: write_file\n```json\n{"path": "src/parser.py", "content": "HACKED"}\n```'
            elif self.turn == 2:
                # Read the 420-line log file inside child loop only
                yield 'ACTION: read_file\n```json\n{"path": "server.log"}\n```'
            elif self.turn == 3:
                yield 'ACTION: grep\n```json\n{"pattern": "header_id", "path": "src"}\n```'
            else:
                yield (
                    "DONE\n"
                    "- File: src/parser.py:2 — parse() indexes d['header_id'] without .get().\n"
                    "- Log: server.log:421 — KeyError: missing 'header_id' field."
                )

    be = _ScoutMockBackend()
    reg = ModelRegistry()
    reg.backends["gemma4-26b-a4b"] = be
    scout_events: list[tuple[str, str, str]] = []

    res = asyncio.run(
        hh.run_spawn_scout(
            "Find why parsing crashes in logs",
            wt,
            router=Router(reg),
            model_name="gemma4-26b-a4b",
            emit_fn=lambda s, l, d="": scout_events.append((s, l, d)),
        )
    )

    assert res["ok"] is True
    assert res["turns"] <= 4
    assert res["blocked_mutations"] == 1
    assert (wt / "src/parser.py").read_text() == "def parse(d):\n    return d['header_id']\n"
    assert "src/parser.py:2" in res["report"]
    assert "NOISE_LOG_LINE_200" not in res["report"]
    assert any(s == "SCOUT" for s, _, _ in scout_events)


def test_finish_task_gate_and_full_adversarial_hive_sse_events(tmp_path):
    magic_root = tmp_path / "magic"
    magic_root.mkdir()
    proj = tmp_path / "proj_hive"
    _init_git_repo(proj, {"calc.py": "def mul(a, b):\n    return 0\n"})

    shell_executions: list[str] = []
    orig_shell = hh.ShellToolHost._t_run_shell
    orig_rust_bash = hh.opencode_tools.rust_runner.bash

    def _spy_shell(self, args):
        shell_executions.append(str(args.get("cmd") or ""))
        return orig_shell(self, args)

    def _spy_rust_bash(worktree_root, command, **kw):
        shell_executions.append(str(command or ""))
        return orig_rust_bash(worktree_root, command, **kw)

    class _ScriptedHiveBuilderBackend(ModelBackend):
        def __init__(self):
            super().__init__(ModelInfo(name="gemma4-26b-a4b", kind="local"))
            self.step = 0
            self.prompts_seen: list[str] = []

        async def generate(self, prompt, **kw):
            return GenerationResult(model=self.info.name, text="")

        async def generate_stream(self, prompt, system=None, max_tokens=1536, temperature=0.2, grammar=None):
            self.step += 1
            self.prompts_seen.append(prompt)
            if self.step == 1:
                # Plain text without ACTION: must NOT end loop
                yield "Sure, I will look at calc.py and start soon."
            elif self.step == 2:
                # Calling finish_task before .magic/PLAN.md or code fix -> FINISH_REJECTED
                yield 'ACTION: finish_task\n```json\n{"summary": "trying early"}\n```'
            elif self.step == 3:
                # Create living .magic/PLAN.md with unchecked checkboxes -> PLAN_UPDATE
                yield 'ACTION: update_plan\n```json\n{"content": "- [ ] Inspect calc.py via scout\\n- [ ] Fix calc.mul\\n"}\n```'
            elif self.step == 4:
                # Spawn read-only scout -> SCOUT (no raw dumps leaked)
                yield 'ACTION: spawn_scout\n```json\n{"task": "Check calc.py line for mul"}\n```'
            elif self.step == 5:
                # Scout inner turn -> DONE
                yield "DONE\n- calc.py:2 returns 0 instead of a * b."
            elif self.step == 6:
                # Run shell once (triggers turn-cadence COMPACT cleanly along the way)
                yield 'ACTION: run_shell\n```json\n{"cmd": "python3 -c \\"import calc; print(calc.mul(2, 3))\\""}\n```'
            elif self.step == 7:
                # Repeat EXACT SAME shell command with unchanged git tree -> CIRCUIT_BREAKER BEFORE execution!
                yield 'ACTION: run_shell\n```json\n{"cmd": "python3 -c \\"import calc; print(calc.mul(2, 3))\\""}\n```'
            elif self.step == 8:
                # Mark step 1 done, leave step 2 open -> finish_task must reject open checkbox!
                yield 'ACTION: update_plan\n```json\n{"mark_done": "Inspect calc.py"}\n```'
            elif self.step == 9:
                yield 'ACTION: finish_task\n```json\n{"summary": "still open plan item"}\n```'
            elif self.step == 10:
                # Check off all plan items BEFORE fixing calc.py -> finish_task must reject on GATE_2_RED!
                yield 'ACTION: update_plan\n```json\n{"mark_done": "Fix calc.mul"}\n```'
            elif self.step == 11:
                yield 'ACTION: finish_task\n```json\n{"summary": "trying with failing gate 2"}\n```'
            elif self.step == 12:
                # Read before edit (per slow-study guardrail), then fix calc.py cleanly
                yield 'ACTION: read_file\n```json\n{"path": "calc.py"}\n```'
            elif self.step == 13:
                yield 'ACTION: edit_file\n```json\n{"path": "calc.py", "search": "    return 0", "replace": "    return a * b"}\n```'
            else:
                # Now PLAN.md is all [x], locked Verifier passes FAIL->PASS, Gates 1-3 green -> FINISH_ACCEPTED
                yield 'ACTION: finish_task\n```json\n{"summary": "Implemented calc.mul cleanly and verified all 3 gates."}\n```'

    be = _ScriptedHiveBuilderBackend()
    reg = ModelRegistry()
    reg.backends["gemma4-26b-a4b"] = be
    router = Router(reg)

    # Patch spy cleanly on both ShellToolHost._t_run_shell and rust_runner.bash for this test
    hh.ShellToolHost._t_run_shell = _spy_shell  # type: ignore[method-assign]
    hh.opencode_tools.rust_runner.bash = _spy_rust_bash  # type: ignore[assignment]
    sse_events: list[dict] = []
    try:
        with build_project.progress_scope(sse_events.append):
            res = asyncio.run(
                gate.run_adversarial_build(
                    router=router,
                    magic_root=str(magic_root),
                    target_root=str(proj),
                    goal="Fix calc.mul(a, b) to return a * b",
                    model_names=["gemma4-26b-a4b"],
                    test_proposer=lambda g, s: {
                        "test_acc.py": "import calc\ndef test_mul():\n    assert calc.mul(3, 4) == 12\n"
                    },
                    use_agent_loop=True,
                )
            )
    finally:
        hh.ShellToolHost._t_run_shell = orig_shell  # type: ignore[method-assign]
        hh.opencode_tools.rust_runner.bash = orig_rust_bash  # type: ignore[assignment]

    assert res["applied"] is True, f"res={res} events={sse_events}"
    assert res["released"] is True
    assert res["fail_to_pass"] is True
    assert res["circuit_breaker_trips"] >= 1
    assert "return a * b" in (proj / "calc.py").read_text(encoding="utf-8")

    # Duplicate shell call at step 7 was blocked BEFORE executing run_shell a second time!
    probe_calls = [c for c in shell_executions if "print(calc.mul(2, 3))" in c]
    assert len(probe_calls) == 1

    # Verify all required harness SSE events flowed through progress_scope
    labels = [str(ev.get("label") or "") for ev in sse_events]
    for required_stage in (
        "PLAN_UPDATE",
        "COMPACT",
        "CIRCUIT_BREAKER",
        "SCOUT",
        "FINISH_REJECTED",
        "FINISH_ACCEPTED",
        "GATE 1",
        "GATE 2",
        "GATE 3",
        "PASS",
    ):
        assert any(lb.startswith(f"{required_stage}:") for lb in labels), f"Missing {required_stage} in {labels}"
