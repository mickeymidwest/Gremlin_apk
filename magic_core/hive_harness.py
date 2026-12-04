"""Heavy-reasoning-loop harness controls for Hive `/build` runs.

Provides four composable controls built for bounded local models (e.g. `gemma4-26b-a4b`):
  1. Living `.magic/PLAN.md` checklist + deterministic aggressive context compaction
  2. Tool-call circuit breaker (hash over tool, normalized args, live git tree)
     + streaming CoT/token n-gram stall detector with early abort & temperature bump
  3. Disposable read-only `spawn_scout(task)` child loop (max 4 turns)
  4. Hard-gated `finish_task(summary)` termination requiring completed `.magic/PLAN.md`,
     valid SHA-256 locked Verifier FAIL->PASS proof, and all 3 funnel gates green.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from . import build_lessons, build_project, builder_guardrails, opencode_tools, self_improve
from .backends.base import ModelBackend, parse_tool_call_arguments, sanitize_openai_messages
from .magic.toolhost import ShellToolHost, ToolCall

PLAN_REL_PATH = ".magic/PLAN.md"
DEFAULT_CONTEXT_WINDOW_TOKENS = 16384
DEFAULT_COMPACT_TOKEN_RATIO = 0.65
DEFAULT_COMPACT_EVERY_TURNS = 3
DEFAULT_MAX_TEMPERATURE = 0.85
TEMP_BUMP_STEP = 0.15
SCOUT_MAX_TURNS = 4
SCOUT_REPORT_MAX_CHARS = 1500
SCOUT_ALLOWED_TOOLS = frozenset({
    "list_dir",
    "read_file",
    "view_file",
    "grep",
    "find_symbol",
    "find_callers",
    "repo_map",
    "run_shell",
})

CIRCUIT_BREAKER_WARNING = (
    "CIRCUIT BREAKER: You already ran this exact command with no workspace changes. "
    "Pivot strategy."
)

_UNCHECKED_BOX_RE = re.compile(r"^\s*[-*]\s*\[\s\]\s+(.+)$", re.M)
_CHECKED_BOX_RE = re.compile(r"^\s*[-*]\s*\[[xX]\]\s+(.+)$", re.M)
_ACTION_HDR_RE = re.compile(r"(?m)^\s*ACTION:\s*([a-zA-Z0-9_]+)\b")
_DONE_HDR_RE = re.compile(r"(?m)^\s*DONE\b[:.]?\s*(.*)$", re.S)
_STALL_CUE_RE = re.compile(
    r"\b(wait\s*,?\s*let\s+me\s+(?:double[- ]?check|re-?check|check|think|rethink|verify)|"
    r"hold\s+on\s*,?\s*let\s+me\s+(?:check|verify|think)|"
    r"let\s+me\s+double[- ]?check(?:\s+that|\s+this)?)\b",
    re.I,
)
_SKIP_HASH_DIRS = frozenset({".git", "__pycache__", ".pytest_cache", "node_modules", "bin", "obj", "target"})


# ---------------------------------------------------------------------------
# 1. Living .magic/PLAN.md helpers + Aggressive Deterministic Compactor
# ---------------------------------------------------------------------------

def parse_plan_state(plan_text: str) -> dict[str, Any]:
    """Parse markdown checkboxes from `.magic/PLAN.md` text."""
    text = plan_text or ""
    unchecked = [m.group(1).strip() for m in _UNCHECKED_BOX_RE.finditer(text)]
    checked = [m.group(1).strip() for m in _CHECKED_BOX_RE.finditer(text)]
    total = len(unchecked) + len(checked)
    return {
        "exists": bool(text.strip()),
        "unchecked": unchecked,
        "checked": checked,
        "total": total,
        "complete": total >= 1 and len(unchecked) == 0,
    }


def read_plan_text(wt_path: str | Path) -> str:
    p = Path(wt_path) / PLAN_REL_PATH
    if not p.is_file():
        return ""
    try:
        return p.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def write_plan_text(wt_path: str | Path, content: str) -> dict[str, Any]:
    """Write normalized `.magic/PLAN.md` content and return its parsed state."""
    p = Path(wt_path) / PLAN_REL_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    cleaned = (content or "").strip() + "\n"
    p.write_text(cleaned, encoding="utf-8")
    return parse_plan_state(cleaned)


def mark_plan_step_done(wt_path: str | Path, item_match: str) -> tuple[bool, dict[str, Any]]:
    """Toggle a matching `- [ ]` step to `- [x]` inside `.magic/PLAN.md`."""
    cur = read_plan_text(wt_path)
    if not cur:
        return False, parse_plan_state("")
    needle = (item_match or "").strip().lower()
    if not needle:
        return False, parse_plan_state(cur)
    changed = False
    out_lines: list[str] = []
    for line in cur.splitlines():
        m = _UNCHECKED_BOX_RE.match(line)
        if m and not changed and needle in m.group(1).lower():
            out_lines.append(re.sub(r"\[\s\]", "[x]", line, count=1))
            changed = True
        else:
            out_lines.append(line)
    if not changed:
        return False, parse_plan_state(cur)
    state = write_plan_text(wt_path, "\n".join(out_lines))
    return True, state


def capture_git_diff_and_status(wt_path: str | Path, *, max_chars: int = 6000) -> str:
    """Capture current worktree `git status --short` + `git diff` safely."""
    root = str(Path(wt_path).resolve())
    parts: list[str] = []
    try:
        st = subprocess.run(
            ["git", "-C", root, "status", "--short"],
            capture_output=True, text=True, timeout=15,
        )
        if st.returncode == 0 and st.stdout.strip():
            parts.append("STATUS:\n" + st.stdout.strip()[:1200])
        df = subprocess.run(
            ["git", "-C", root, "diff", "--no-color"],
            capture_output=True, text=True, timeout=20,
        )
        if df.returncode == 0 and df.stdout.strip():
            diff_txt = df.stdout.strip()
            if len(diff_txt) > max_chars:
                diff_txt = diff_txt[:max_chars] + "\n... [diff clipped]"
            parts.append("DIFF:\n" + diff_txt)
    except (OSError, subprocess.SubprocessError):
        pass
    return "\n\n".join(parts) if parts else "(clean working tree — no diffs yet)"


@dataclass
class ContextCompactor:
    """Deterministic working-context compactor triggered by turn cadence or token ratio."""

    context_window_tokens: int = DEFAULT_CONTEXT_WINDOW_TOKENS
    token_threshold_ratio: float = DEFAULT_COMPACT_TOKEN_RATIO
    every_n_turns: int = DEFAULT_COMPACT_EVERY_TURNS
    last_compacted_turn: int = 0

    @staticmethod
    def estimate_tokens(messages: list[dict[str, str]], system_prompt: str = "") -> int:
        chars = len(system_prompt or "") + sum(len(m.get("content") or "") for m in messages)
        return max(1, chars // 4)

    def should_compact(
        self,
        turn_idx: int,
        messages: list[dict[str, str]],
        *,
        system_prompt: str = "",
        reported_prompt_tokens: Optional[int] = None,
    ) -> tuple[bool, str]:
        limit = int(max(256, self.context_window_tokens) * float(self.token_threshold_ratio))
        est = reported_prompt_tokens if reported_prompt_tokens is not None else self.estimate_tokens(messages, system_prompt)
        if est >= limit:
            return True, f"token_threshold ({est}/{self.context_window_tokens})"
        cadence = max(2, int(self.every_n_turns))
        if turn_idx > 1 and (turn_idx - self.last_compacted_turn) >= cadence:
            return True, f"turn_cadence (turn {turn_idx})"
        return False, ""

    def compact(
        self,
        turn_idx: int,
        *,
        system_prompt: str,
        lessons_text: str,
        spec_goal: str,
        verifier_failure_summary: str,
        wt_path: str | Path,
        latest_tool_output: str,
        messages: list[dict[str, str]],
        extra_guidance: str = "",
    ) -> tuple[str, list[dict[str, str]], dict[str, Any]]:
        """Rebuild system + working user message from live anchors only."""
        before_chars = len(system_prompt or "") + sum(len(m.get("content") or "") for m in messages)
        sys_parts = [system_prompt.strip()]
        if lessons_text.strip() and lessons_text.strip() not in system_prompt:
            sys_parts.append(f"STACK & SAFETY LESSONS (NEVER VIOLATE):\n{lessons_text.strip()}")
        rebuilt_system = "\n\n".join(p for p in sys_parts if p)

        plan_txt = read_plan_text(wt_path).strip() or "(missing — create .magic/PLAN.md with concise `- [ ]` steps first)"
        diff_txt = capture_git_diff_and_status(wt_path)
        ver_summary = (verifier_failure_summary or "").strip() or "(none recorded yet)"
        latest_out = (latest_tool_output or "").strip()
        if len(latest_out) > 3000:
            latest_out = latest_out[-3000:]

        working_sections = [
            f"ORIGINAL SPEC / GOAL:\n{spec_goal.strip()}",
            f"LOCKED VERIFIER FAILURE SUMMARY (MUST PASS):\n{ver_summary}",
            f"CURRENT .magic/PLAN.md:\n{plan_txt}",
            f"CURRENT GIT DIFF:\n{diff_txt}",
            f"LATEST TOOL / GATE OUTPUT:\n{latest_out or '(none yet)'}",
        ]
        if extra_guidance.strip():
            working_sections.append(f"ACTIVE HARNESS GUIDANCE:\n{extra_guidance.strip()}")

        working_msg = "\n\n".join(working_sections)
        compacted_messages = [{"role": "user", "content": working_msg}]
        after_chars = len(rebuilt_system) + len(working_msg)
        dropped_turns = max(0, len(messages) - 1)
        self.last_compacted_turn = turn_idx
        meta = {
            "turn": turn_idx,
            "before_chars": before_chars,
            "after_chars": after_chars,
            "dropped_turns": dropped_turns,
        }
        return rebuilt_system, compacted_messages, meta


# ---------------------------------------------------------------------------
# 2. Tool-Call Circuit Breaker & Streaming CoT/Token Stall Detector
# ---------------------------------------------------------------------------

def current_git_tree_hash(wt_path: str | Path) -> str:
    """Compute deterministic fingerprint of current working tree + untracked files."""
    root = Path(wt_path).resolve()
    h = hashlib.sha256()
    if (root / ".git").exists():
        for cmd in (
            ["git", "-C", str(root), "rev-parse", "--verify", "HEAD"],
            ["git", "-C", str(root), "status", "--porcelain=v1"],
            ["git", "-C", str(root), "diff", "--no-color"],
        ):
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
                h.update((proc.stdout or "").encode("utf-8", errors="ignore"))
                h.update(b"\0")
            except (OSError, subprocess.SubprocessError):
                pass
    # Also hash modified/untracked regular file contents so untracked edits always change hash
    if root.is_dir():
        for p in sorted(root.rglob("*")):
            try:
                rel = p.relative_to(root)
            except ValueError:
                continue
            if any(part in _SKIP_HASH_DIRS for part in rel.parts) or not p.is_file():
                continue
            h.update(rel.as_posix().encode("utf-8"))
            try:
                st = p.stat()
                h.update(f":{st.st_size}:{int(st.st_mtime_ns)}:".encode("ascii"))
                if st.st_size <= 512 * 1024:
                    h.update(p.read_bytes())
            except OSError:
                continue
    return h.hexdigest()


def normalize_tool_args(args: Any) -> str:
    if isinstance(args, dict):
        norm = {
            str(k): (v.strip() if isinstance(v, str) else v)
            for k, v in args.items()
        }
    else:
        norm = args if args is not None else {}
    return json.dumps(norm, sort_keys=True, ensure_ascii=True, separators=(",", ":"))


@dataclass
class ToolCallCircuitBreaker:
    """Blocks identical consecutive `(tool_name, normalized_args, git_tree_hash)` calls."""

    last_call_hash: str = ""
    last_label: str = ""
    tripped_count: int = 0

    def compute_hash(self, tool_name: str, args: Any, tree_hash: str) -> str:
        raw = f"{tool_name.strip().lower()}|{normalize_tool_args(args)}|{tree_hash}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def check(self, tool_name: str, args: Any, wt_path: str | Path) -> tuple[bool, Optional[str], str]:
        tree_hash = current_git_tree_hash(wt_path)
        call_hash = self.compute_hash(tool_name, args, tree_hash)
        if self.last_call_hash == call_hash:
            self.tripped_count += 1
            return False, CIRCUIT_BREAKER_WARNING, call_hash
        self.last_call_hash = call_hash
        self.last_label = f"{tool_name}:{normalize_tool_args(args)[:80]}"
        return True, None, call_hash


class TokenStallDetector:
    """Detect repeated reasoning phrases or repeated >=12-word windows in live streams."""

    def __init__(self, *, ngram_words: int = 12, min_repeats: int = 3) -> None:
        self.ngram_words = max(4, int(ngram_words))
        self.min_repeats = max(2, int(min_repeats))
        self._buffer = ""
        self._ngram_counts: dict[tuple[str, ...], int] = {}
        self._processed_words = 0

    def feed(self, chunk: str) -> Optional[str]:
        if not chunk:
            return None
        self._buffer += chunk
        cue_hits = _STALL_CUE_RE.findall(self._buffer[-1200:])
        if len(cue_hits) >= self.min_repeats:
            # Verify the same stall cue repeated 3+ times
            normalized_cues = [re.sub(r"[^a-z]+", " ", c.lower()).strip() for c in cue_hits]
            counts: dict[str, int] = {}
            for cue in normalized_cues:
                counts[cue] = counts.get(cue, 0) + 1
                if counts[cue] >= self.min_repeats:
                    return f"repeated reasoning cue '{cue}' ({counts[cue]}x)"

        words = re.findall(r"[a-z0-9_']+", self._buffer.lower())
        if len(words) < self.ngram_words:
            return None
        start_idx = max(0, self._processed_words - self.ngram_words + 1)
        limit = len(words) - self.ngram_words + 1
        for i in range(start_idx, limit):
            gram = tuple(words[i:i + self.ngram_words])
            cnt = self._ngram_counts.get(gram, 0) + 1
            self._ngram_counts[gram] = cnt
            if cnt >= self.min_repeats:
                self._processed_words = len(words)
                return f"repeated {self.ngram_words}-word window ({cnt}x)"
        self._processed_words = len(words)
        return None


async def stream_turn_with_stall_retry(
    router,
    model_name: str,
    prompt: str,
    *,
    system: Optional[str] = None,
    max_tokens: int = 2048,
    temperature: float = 0.25,
    on_stall: Optional[Callable[[str, float, float], None]] = None,
) -> tuple[str, float, bool]:
    """Stream tokens with stall detection; abort early, bump +0.15 temp (<=0.85), retry once."""

    async def _run_once(cur_prompt: str, temp: float) -> tuple[str, Optional[str]]:
        detector = TokenStallDetector()
        parts: list[str] = []
        stall_reason: Optional[str] = None
        gen = router.route_stream(
            model_name,
            cur_prompt,
            system=system,
            max_tokens=max_tokens,
            temperature=temp,
        )
        try:
            async for delta in gen:
                text_piece = str(delta or "")
                if not text_piece:
                    continue
                parts.append(text_piece)
                stall = detector.feed(text_piece)
                if stall:
                    stall_reason = stall
                    break
        finally:
            try:
                await gen.aclose()
            except Exception:
                pass
        return "".join(parts), stall_reason

    raw_text, stall = await _run_once(prompt, float(temperature))
    if not stall:
        return raw_text, float(temperature), False

    bumped_temp = min(DEFAULT_MAX_TEMPERATURE, round(float(temperature) + TEMP_BUMP_STEP, 4))
    if on_stall:
        on_stall(stall, float(temperature), bumped_temp)
    retry_prompt = (
        f"{prompt}\n\n"
        f"[HARNESS STALL NUDGE: Your previous response aborted after looping ({stall}). "
        "Do NOT repeat reasoning lines. Take ONE concrete ACTION right now.]"
    )
    retry_text, _ = await _run_once(retry_prompt, bumped_temp)
    return retry_text, bumped_temp, True


# ---------------------------------------------------------------------------
# 3. Tool Parsing & Disposable Read-Only Sub-Agent (`spawn_scout`)
# ---------------------------------------------------------------------------

def parse_builder_response(text: str) -> dict[str, Any]:
    """Parse `ACTION: <tool>` + JSON object from model output."""
    raw = text or ""
    m = _ACTION_HDR_RE.search(raw)
    if not m:
        return {"kind": "plain", "raw": raw}
    tool = m.group(1).strip().lower()
    after = raw[m.end():]
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", after, re.DOTALL)
    args: dict[str, Any] = {}
    json_str = fence.group(1) if fence else None
    if json_str is None:
        brace = re.search(r"(\{.*\})", after, re.DOTALL)
        if brace:
            json_str = brace.group(1)
    if json_str:
        try:
            parsed = json.loads(json_str)
            if isinstance(parsed, dict):
                args = parsed
        except Exception:
            args = {}
    return {"kind": "action", "tool": tool, "args": args, "raw": raw}


def _distill_scout_findings(task: str, raw_observations: list[str], candidate_report: str = "") -> str:
    """Condense scout findings into exact file paths, line numbers, and root cause."""
    text = (candidate_report or "").strip()
    if not text:
        path_line_hits: list[str] = []
        err_hits: list[str] = []
        path_re = re.compile(r"([A-Za-z0-9_./-]+\.[A-Za-z0-9]{1,8}(?::\d+)?)")
        for obs in raw_observations:
            for ln in obs.splitlines():
                stripped = ln.strip()
                if not stripped:
                    continue
                if path_re.search(stripped) and len(path_line_hits) < 12:
                    path_line_hits.append(stripped[:160])
                elif re.search(r"(?:error|exception|traceback|failed|missing|undefined|root cause)", stripped, re.I):
                    if len(err_hits) < 8:
                        err_hits.append(stripped[:160])
        bullets = path_line_hits + [e for e in err_hits if e not in path_line_hits]
        if not bullets:
            bullets = [o.strip()[:240] for o in raw_observations if o.strip()][:4]
        text = f"Scout findings for `{task}`:\n" + "\n".join(f"- {b}" for b in bullets)
    if len(text) > SCOUT_REPORT_MAX_CHARS:
        text = text[:SCOUT_REPORT_MAX_CHARS - 20] + "\n... [distilled]"
    return text


async def run_spawn_scout(
    task: str,
    wt_path: str | Path,
    *,
    router,
    model_name: str,
    max_turns: int = SCOUT_MAX_TURNS,
    emit_fn: Optional[Callable[[str, str, str], None]] = None,
) -> dict[str, Any]:
    """Run an isolated read-only sub-agent (max 4 turns) and return a distilled summary."""
    scout_host = ShellToolHost(
        wt_path,
        readonly=True,
        allowed=set(SCOUT_ALLOWED_TOOLS),
        max_output=12000,
    )
    scout_system = (
        "You are a disposable read-only SCOUT sub-agent investigating one focused question inside "
        "a repository worktree. You ONLY have read-only tools (list_dir, read_file, view_file, "
        "grep, find_symbol, find_callers, repo_map, run_shell read-only commands like docker logs). "
        "Never ask to edit files. End EVERY turn with either:\n"
        "ACTION: <tool_name>\n```json\n{...}\n```\nor, once ready:\n"
        "DONE\n<concise report citing exact file paths, line numbers, and root cause>"
    )
    child_history: list[str] = [f"SCOUT TASK:\n{task}\n\nWorktree: {Path(wt_path).name}"]
    raw_outputs: list[str] = []
    final_report = ""
    turns_used = 0
    blocked_write_attempts = 0

    cap = max(1, min(int(max_turns), SCOUT_MAX_TURNS))
    for turn in range(1, cap + 1):
        turns_used = turn
        prompt = "\n\n".join(child_history[-6:])
        resp_text, _, _ = await stream_turn_with_stall_retry(
            router,
            model_name,
            prompt,
            system=scout_system,
            max_tokens=900,
            temperature=0.2,
        )
        done_m = _DONE_HDR_RE.search(resp_text or "")
        parsed = parse_builder_response(resp_text or "")
        if done_m and parsed["kind"] != "action":
            final_report = done_m.group(1).strip()
            break
        if parsed["kind"] != "action":
            final_report = (resp_text or "").strip()
            break
        t_name = parsed["tool"]
        if t_name not in SCOUT_ALLOWED_TOOLS:
            blocked_write_attempts += 1
            res = scout_host.run(ToolCall(name=t_name, args=parsed["args"]))
            msg = f"BLOCKED: tool `{t_name}` is disallowed in read-only spawn_scout ({res.output})."
            child_history.append(f"Turn {turn}: {t_name} -> {msg}")
            continue
        res = scout_host.run(ToolCall(name=t_name, args=parsed["args"]))
        raw_outputs.append(res.output or "")
        child_history.append(f"Turn {turn} ACTION {t_name}:\n{res.output[:3500]}")

    report = _distill_scout_findings(task, raw_outputs, final_report)
    if emit_fn:
        emit_fn("SCOUT", f"Scout finished in {turns_used} turn(s)", task[:100])
    return {
        "ok": True,
        "report": report,
        "turns": turns_used,
        "blocked_mutations": blocked_write_attempts,
    }


# ---------------------------------------------------------------------------
# 4. Hard-Gated finish_task + Multi-Turn Hive Builder Harness Loop
# ---------------------------------------------------------------------------

def evaluate_finish_gate(
    wt_path: str | Path,
    target_abs: str,
    locked_hashes: dict[str, str],
    *,
    baseline_red: bool,
    require_red_to_green: bool,
    deploy_cfg: Optional[dict] = None,
    emit_stage: Optional[Callable[[str, str, str], None]] = None,
) -> dict[str, Any]:
    """Verify `.magic/PLAN.md`, locked test integrity/FAIL->PASS, and all 3 Funnel gates."""
    from . import adversarial_gate

    # 1. Living .magic/PLAN.md must exist with zero open `- [ ]` items
    plan_txt = read_plan_text(wt_path)
    plan_state = parse_plan_state(plan_txt)
    if not plan_state["exists"] or plan_state["total"] == 0:
        return {
            "accepted": False,
            "reason": "PLAN_INCOMPLETE: `.magic/PLAN.md` is missing or has no checklist items. Create and complete `- [x]` steps first.",
            "plan_state": plan_state,
        }
    if plan_state["unchecked"]:
        open_preview = "; ".join(plan_state["unchecked"][:4])
        return {
            "accepted": False,
            "reason": f"PLAN_INCOMPLETE: {len(plan_state['unchecked'])} unchecked item(s) in `.magic/PLAN.md`: {open_preview}",
            "plan_state": plan_state,
        }

    # 2. Locked acceptance test SHA-256 integrity + baseline FAIL->PASS requirement
    ok_lock, tampered = adversarial_gate.check_locked_test_integrity(str(wt_path), locked_hashes)
    if not ok_lock:
        return {
            "accepted": False,
            "reason": f"LOCK_TAMPERED: Locked Verifier test hash mismatch on: {', '.join(tampered)}",
            "plan_state": plan_state,
        }
    if require_red_to_green and locked_hashes and not baseline_red:
        return {
            "accepted": False,
            "reason": "NO_RED_TO_GREEN: Baseline acceptance test already passed before implementation.",
            "plan_state": plan_state,
        }

    # 3. All 3 Fast-Fail Funnel gates (and heavy verification on Magic self-edits)
    funnel = adversarial_gate.run_fast_fail_funnel(
        str(wt_path),
        locked_hashes,
        deploy_cfg=deploy_cfg,
        emit_stage=emit_stage,
    )
    if not funnel.get("passed"):
        failed_gate = funnel.get("failed_gate") or 1
        err_snip = (str(funnel.get("stderr") or "") + "\n" + str(funnel.get("stdout") or "")).strip()[-1800:]
        return {
            "accepted": False,
            "reason": f"GATE_{failed_gate}_RED: Funnel failed at Gate {failed_gate}:\n{err_snip}",
            "plan_state": plan_state,
            "funnel": funnel,
        }

    if self_improve.is_magic_self_repo(target_abs):
        if emit_stage:
            emit_stage("GATE 3", "Running full scripts/heavy.sh self-edit regression gate", Path(wt_path).name)
        heavy_ok, heavy_out = self_improve.run_heavy_verification(str(wt_path))
        if not heavy_ok:
            return {
                "accepted": False,
                "reason": f"HEAVY_GATE_RED: scripts/heavy.sh failed:\n{heavy_out[-1800:]}",
                "plan_state": plan_state,
                "funnel": funnel,
            }

    return {
        "accepted": True,
        "reason": "All plan items checked, locked acceptance FAIL->PASS verified, and Gates 1-3 green.",
        "plan_state": plan_state,
        "funnel": funnel,
    }


async def run_hive_builder_loop(
    router,
    model_name: str,
    *,
    wt_path: str,
    target_abs: str,
    goal: str,
    lessons_text: str,
    locked_hashes: dict[str, str],
    pristine_tests: dict[str, bytes],
    verifier_failure_summary: str,
    baseline_red: bool,
    require_red_to_green: bool = True,
    deploy_cfg: Optional[dict] = None,
    emit_fn: Optional[Callable[[str, str, str], None]] = None,
    stage_trace: Optional[list[str]] = None,
    max_turns: int = 20,
    compact_every_turns: int = DEFAULT_COMPACT_EVERY_TURNS,
    compact_token_ratio: float = DEFAULT_COMPACT_TOKEN_RATIO,
    context_window_tokens: int = DEFAULT_CONTEXT_WINDOW_TOKENS,
    initial_temperature: float = 0.2,
) -> dict[str, Any]:
    """Run bounded multi-turn Builder tool loop with all 4 heavy-reasoning harness controls."""
    from . import adversarial_gate

    def _emit_harness(stage: str, label: str, detail: str = "") -> None:
        if stage_trace is not None:
            stage_trace.append(stage)
        if emit_fn:
            emit_fn(stage, label, detail)

    (Path(wt_path) / ".magic").mkdir(parents=True, exist_ok=True)
    guard = builder_guardrails.BuilderSessionGuard(wt_path)
    toolhost = ShellToolHost(
        wt_path,
        readonly=False,
        protect_glob=",".join(sorted(locked_hashes.keys())) or None,
        max_output=8000,
        slow_study=True,
    )
    opencode_toolset = opencode_tools.OpenCodeToolset(
        wt_path,
        readonly=False,
        protected_paths=set(locked_hashes.keys()),
        guard=guard,
        on_plan_updated=lambda _rel: _emit_harness(
            "PLAN_UPDATE",
            "Updated .magic/PLAN.md",
            f"{len(parse_plan_state(read_plan_text(wt_path))['checked'])}/{parse_plan_state(read_plan_text(wt_path))['total']} done",
        ),
    )
    breaker = ToolCallCircuitBreaker()
    compactor = ContextCompactor(
        context_window_tokens=context_window_tokens,
        token_threshold_ratio=compact_token_ratio,
        every_n_turns=compact_every_turns,
    )

    system_prompt = opencode_tools.build_lean_coding_system_prompt(
        wt_path,
        goal=goal,
        lessons_text=lessons_text,
        extra_instructions=(
            "Hive workflow:\n"
            "1. Maintain `.magic/PLAN.md` (`write` / `edit` or `update_plan`) with `- [ ]` steps checked off to `- [x]` as completed.\n"
            "2. Use `spawn_scout` for heavy log/codebase searches; never edit SHA-256 locked Verifier test files.\n"
            "3. Call `finish_task(summary)` only when every checkbox is `[x]` and verification checks pass."
        ),
    )
    hive_tools = opencode_tools.opencode_tool_schemas(include_hive_controls=True)

    src_map = build_project.gather_project_source(wt_path)
    locked_note = (
        f"\nLOCKED ACCEPTANCE TEST(S) (READ-ONLY, SHA-256 PROTECTED: {', '.join(sorted(locked_hashes))}):\n"
        + "\n\n".join(f"--- {k} ---\n{src_map.get(k, '')}" for k in sorted(locked_hashes))
        if locked_hashes
        else ""
    )
    opening_user = (
        f"ORIGINAL SPEC / GOAL:\n{goal}\n\n"
        f"LOCKED VERIFIER FAILURE SUMMARY:\n{verifier_failure_summary or '(baseline RED)'}\n\n"
        f"WORKTREE TREE:\n{guard.tree_listing()}{locked_note}\n\n"
        "Begin by creating `.magic/PLAN.md`."
    )
    messages: list[dict[str, Any]] = [{"role": "user", "content": opening_user}]
    active_system = system_prompt
    latest_tool_out = ""
    extra_guidance = ""
    latest_verifier_summary = verifier_failure_summary
    cur_temp = float(initial_temperature)
    final_funnel: dict[str, Any] = {"passed": False, "failed_gate": 1, "command": "(none)", "exit_code": 1}

    reg = getattr(router, "registry", None)
    backend = reg.get(model_name) if reg is not None else None
    prefer_native_tools = (
        backend is not None
        and type(backend).generate_with_tools is not ModelBackend.generate_with_tools
    )

    async def _run_single_tool(tool: str, args: dict[str, Any]) -> tuple[bool, Optional[dict[str, Any]], str]:
        nonlocal latest_verifier_summary, extra_guidance, final_funnel
        t_low = (tool or "").strip().lower()
        if t_low == "update_plan":
            if "content" in args and str(args["content"]).strip():
                st = write_plan_text(wt_path, str(args["content"]))
                guard.mark_read(PLAN_REL_PATH)
                _emit_harness("PLAN_UPDATE", "Updated .magic/PLAN.md", f"{len(st['checked'])}/{st['total']} done")
                return True, None, f"PLAN_UPDATED ({len(st['checked'])}/{st['total']} complete, {len(st['unchecked'])} remaining):\n{read_plan_text(wt_path)}"
            if "mark_done" in args:
                ok_mark, st = mark_plan_step_done(wt_path, str(args["mark_done"]))
                _emit_harness("PLAN_UPDATE", "Updated .magic/PLAN.md step", f"{len(st['checked'])}/{st['total']} done")
                return True, None, (
                    f"Marked done ({len(st['checked'])}/{st['total']} complete)."
                    if ok_mark
                    else f"Step matching {args['mark_done']!r} not found among unchecked boxes."
                )
            return False, None, "update_plan requires `content` or `mark_done`."

        if t_low == "spawn_scout":
            scout_task = str(args.get("task") or args.get("query") or goal).strip()
            scout_res = await run_spawn_scout(
                scout_task,
                wt_path,
                router=router,
                model_name=model_name,
                emit_fn=_emit_harness,
            )
            return True, None, scout_res["report"]

        if t_low == "finish_task":
            summary = str(args.get("summary") or "").strip()
            gate_eval = await asyncio.to_thread(
                evaluate_finish_gate,
                wt_path,
                target_abs,
                locked_hashes,
                baseline_red=baseline_red,
                require_red_to_green=require_red_to_green,
                deploy_cfg=deploy_cfg,
                emit_stage=lambda s, l, d="": _emit_harness(s, l, d),
            )
            if gate_eval.get("funnel"):
                final_funnel = gate_eval["funnel"]
            if not gate_eval["accepted"]:
                rej_reason = gate_eval["reason"]
                latest_verifier_summary = rej_reason
                _emit_harness("FINISH_REJECTED", "finish_task rejected", rej_reason[:140])
                extra_guidance = "Resolve every rejection item before calling `finish_task` again."
                return False, None, f"FINISH_REJECTED:\n{rej_reason}"
            _emit_harness("FINISH_ACCEPTED", "All checks verified — completing task", summary[:120])
            return True, {
                "accepted": True,
                "summary": summary or gate_eval["reason"],
                "funnel": gate_eval["funnel"],
                "plan_state": gate_eval["plan_state"],
                "files_changed": sorted(opencode_toolset.changed_files - {PLAN_REL_PATH}),
                "circuit_breaker_trips": breaker.tripped_count,
            }, summary

        # Delegate OpenCode 7 core tools (+ aliases) cleanly; fall back to ShellToolHost for legacy multi_edit/repo_map/find_symbol
        if t_low in ("read", "read_file", "view_file", "edit", "edit_file", "write", "write_file", "ls", "list_dir", "glob", "grep", "bash", "run_shell"):
            ok_t, out_t = opencode_toolset.execute(t_low, args)
        else:
            cand_path = str(args.get("path") or args.get("file") or "").strip()
            rel_cand = guard.normalize_rel(cand_path) if cand_path else None
            if t_low == "multi_edit" and rel_cand in locked_hashes:
                ok_t, out_t = False, f"BLOCKED: `{rel_cand}` is a SHA-256 locked Verifier acceptance test."
            else:
                t_res = toolhost.run(ToolCall(name=t_low, args=args))
                ok_t, out_t = bool(t_res.ok), t_res.output
                if ok_t and t_low == "multi_edit" and rel_cand:
                    if rel_cand == PLAN_REL_PATH:
                        st = parse_plan_state(read_plan_text(wt_path))
                        _emit_harness("PLAN_UPDATE", "Updated .magic/PLAN.md", f"{len(st['checked'])}/{st['total']} done")
                    else:
                        opencode_toolset.changed_files.add(rel_cand)

        ok_lock, bad_lock = adversarial_gate.check_locked_test_integrity(wt_path, locked_hashes)
        if not ok_lock:
            adversarial_gate._restore_locked_tests(wt_path, pristine_tests)
            out_t = f"ROLLBACK: Restored tampered locked Verifier test(s): {', '.join(bad_lock)}"
            _emit_harness("ROLLBACK", "Restored tampered locked Verifier test(s)", ", ".join(bad_lock))
            ok_t = False
        return ok_t, None, out_t

    for turn in range(1, max(1, int(max_turns)) + 1):
        should_cmp, cmp_reason = compactor.should_compact(
            turn, messages, system_prompt=active_system
        )
        if should_cmp:
            active_system, messages, cmp_meta = compactor.compact(
                turn,
                system_prompt=system_prompt,
                lessons_text=lessons_text,
                spec_goal=goal,
                verifier_failure_summary=latest_verifier_summary,
                wt_path=wt_path,
                latest_tool_output=latest_tool_out,
                messages=messages,
                extra_guidance=extra_guidance,
            )
            extra_guidance = ""
            _emit_harness(
                "COMPACT",
                f"Context compacted at turn {turn}",
                f"{cmp_reason}: {cmp_meta['before_chars']}->{cmp_meta['after_chars']} chars",
            )

        if prefer_native_tools:
            req_msgs = sanitize_openai_messages([{"role": "system", "content": active_system}, *messages])
            gen_res = await router.route_with_tools(
                model_name,
                req_msgs,
                hive_tools,
                max_tokens=build_project.DIFF_MAX_TOKENS,
                temperature=cur_temp,
            )
            if gen_res.has_tool_calls:
                messages.append({
                    "role": "assistant",
                    "content": None if not gen_res.text else gen_res.text,
                    "tool_calls": gen_res.tool_calls,
                })
                for tc in gen_res.tool_calls:
                    fn_name = str((tc.get("function") or {}).get("name") or "")
                    fn_args = parse_tool_call_arguments(tc)
                    allowed_cb, cb_warn, _ = breaker.check(fn_name, fn_args, wt_path)
                    if not allowed_cb and cb_warn:
                        _emit_harness("CIRCUIT_BREAKER", f"Blocked duplicate `{fn_name}` with unchanged tree", cb_warn)
                        latest_tool_out = cb_warn
                        extra_guidance = cb_warn
                        tool_out = cb_warn
                    else:
                        _ok_t, done_payload, tool_out = await _run_single_tool(fn_name, fn_args)
                        if done_payload is not None:
                            done_payload["turns"] = turn
                            return done_payload
                        latest_tool_out = tool_out
                    messages.append({
                        "role": "tool",
                        "tool_call_id": str(tc.get("id") or ""),
                        "name": fn_name,
                        "content": tool_out[:4500],
                    })
                continue
            raw_reply = gen_res.text or ""
        else:
            composed_prompt = "\n\n".join(
                f"[{str(m.get('role') or 'user').upper()}]\n{m.get('content') or ''}" for m in messages
            )

            def _on_stall(stall_why: str, old_t: float, new_t: float) -> None:
                _emit_harness("CIRCUIT_BREAKER", f"Token stall aborted ({stall_why})", f"temp {old_t:.2f}->{new_t:.2f}")

            raw_reply, used_temp, stalled = await stream_turn_with_stall_retry(
                router,
                model_name,
                composed_prompt,
                system=active_system,
                max_tokens=build_project.DIFF_MAX_TOKENS,
                temperature=cur_temp,
                on_stall=_on_stall,
            )
            cur_temp = used_temp if not stalled else float(initial_temperature)

        parsed = parse_builder_response(raw_reply)
        if parsed["kind"] != "action":
            nudge = (
                "Your response invoked no tool. Plain text does not terminate `/build`. "
                "Call `read`, `edit`, `write`, `bash`, `spawn_scout`, or `finish_task`."
            )
            messages.append({"role": "assistant", "content": raw_reply[:1500]})
            messages.append({"role": "user", "content": nudge})
            latest_tool_out = nudge
            continue

        tool = parsed["tool"]
        args = parsed["args"] if isinstance(parsed["args"], dict) else {}
        allowed_cb, cb_warn, _ = breaker.check(tool, args, wt_path)
        if not allowed_cb and cb_warn:
            _emit_harness("CIRCUIT_BREAKER", f"Blocked duplicate `{tool}` with unchanged tree", cb_warn)
            latest_tool_out = cb_warn
            extra_guidance = cb_warn
            messages.append({"role": "assistant", "content": raw_reply[:1200]})
            messages.append({"role": "user", "content": cb_warn})
            continue

        _ok_t, done_payload, tool_output = await _run_single_tool(tool, args)
        if done_payload is not None:
            done_payload["turns"] = turn
            return done_payload
        latest_tool_out = tool_output
        messages.append({"role": "assistant", "content": raw_reply[:2000]})
        messages.append({"role": "user", "content": f"TOOL OUTPUT ({tool}):\n{tool_output[:4500]}"})

    return {
        "accepted": False,
        "summary": "Builder agent loop hit max turns without passing finish_task gate.",
        "turns": max_turns,
        "funnel": final_funnel,
        "plan_state": parse_plan_state(read_plan_text(wt_path)),
        "files_changed": sorted(opencode_toolset.changed_files - {PLAN_REL_PATH}),
        "circuit_breaker_trips": breaker.tripped_count,
        "reason": latest_verifier_summary or latest_tool_out or "max turns reached",
    }
