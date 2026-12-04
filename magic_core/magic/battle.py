"""Magic BATTLE: one bounded task attempt.

Tools are driven by a ReAct text protocol rather than provider-native
tool calls -- the model ends each turn with either

    ACTION: <tool_name>
    ```json
    { ...args... }
    ```

or

    DONE
    <final answer>

and Einherjar parses it, runs the tool, feeds the result back, and loops
until DONE or the step budget runs out. Model-agnostic by construction.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import re
from pathlib import Path
from typing import Optional, Sequence

from ._jsonx import extract_json
from ..backends import grammars
from .model import Model, QuotaExhausted
from .. import embed
from .toolhost import ShellToolHost, ToolCall
from .types import Fact, Skill, StepRecord, Task, Transcript


# --- per-step git snapshots (Aider pattern) ---------------------------

def _git(repo: str, *args: str, timeout: int = 20):
    return subprocess.run(
        ["git", "-C", repo, "-c", "user.email=magic@magic", "-c", "user.name=magic", *args],
        capture_output=True, text=True, timeout=timeout)


def _git_begin(repo: str) -> bool:
    """git-init the battle's working copy if needed and take a starting
    snapshot, so every edit the agent makes is its own commit -- the
    battle becomes a readable, revertible history. Returns True if
    snapshotting is on for this battle.

    Real bug found live 2026-09-19: this used to check
    "rev-parse --is-inside-work-tree", which is true for ANY
    subdirectory of an existing repo -- including one it doesn't own.
    Every battle workdir lives under this project's own
    data/magic/work/, itself inside the real magic git repo, so that
    check always said "true", skipped git init, and every _git_snapshot
    below landed straight in the REAL repo's history instead of an
    isolated one -- 108 junk "step N: edit_file X" commits deep by the
    time this was caught, 99 of them already pushed. The actual
    question is whether `repo` IS a repo root of its own, not whether
    it's inside someone else's."""
    try:
        top = _git(repo, "rev-parse", "--show-toplevel").stdout.strip()
        is_own_repo = bool(top) and os.path.realpath(top) == os.path.realpath(repo)
        if not is_own_repo:
            if _git(repo, "init", "-q").returncode != 0:
                return False
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "--allow-empty", "-m", "magic: battle start")
        _git(repo, "tag", "-f", "magic-start")
        return True
    except (OSError, subprocess.TimeoutExpired):
        return False


def _git_snapshot(repo: str, msg: str) -> None:
    try:
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "--allow-empty", "-m", msg[:120])
    except (OSError, subprocess.TimeoutExpired):
        pass

_ACTION_RE = re.compile(r"ACTION:\s*([a-z_]+)", re.IGNORECASE)
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)
_DONE_RE = re.compile(r"^\s*DONE\b[:.]?\s*(.*)$", re.IGNORECASE | re.DOTALL | re.MULTILINE)

_PROTOCOL = """\
You are an autonomous agent working inside a code repository. Work in
small steps. End EVERY message with exactly one of:

ACTION: <tool_name>
```json
{ ...arguments as JSON... }
```

...to run a tool, or:

DONE
<one or two sentences on what you changed>

...when the task is complete.

The JSON is always a real object. Format examples (the paths/commands
here are ILLUSTRATIVE -- use the real files in THIS repo, which you find
with list_dir / repo_map):
  read_file   -> {"path": "<a real file in this repo>"}
  run_shell   -> {"cmd": "<the command to run>"}
  edit_file   -> {"path": "<file>", "search": "<exact snippet>", "replace": "<new text>"}

Available tools (the JSON keys are the argument names shown in
parentheses):
{tools}

Rules:
- Your FIRST action should be list_dir or repo_map to see what's actually
  here -- don't assume a path.
- Read the relevant files before editing them.
- The JSON keys must match the tool's arguments -- read_file takes
  "path", run_shell takes "cmd", edit_file takes "path"/"search"/"replace".
- write_file overwrites the whole file -- include the complete new contents.
- edit_file "search" MUST be text copied VERBATIM from read_file output --
  same characters, same indentation. Do not paraphrase or retype it. If you
  don't have the exact text, read_file again first.
- Fix ONE thing per edit_file. Don't bundle several changes.
- The loop is: read -> EDIT -> run the check -> read the failure -> EDIT again.
  Running the check twice in a row without an edit between is wasted -- the
  code only changes when you edit it.
- A non-zero exit from the test command because tests FAIL is normal while
  you work -- it is not a broken tool. Read the failure and fix the code.
- After an edit, run the check below to see if it worked, before DONE.
- One ACTION per message. No text after the JSON block. Never write a
  "RESULT:" or "user:" line yourself -- the real result comes back to you.
- If an action fails the same way twice, STOP repeating it -- change approach.

The check for this task:  {test_cmd}
"""


def _assemble_static_system(repo_path: str, toolhost: ShellToolHost) -> str:
    """Invariant R5-friendly system prompt reused verbatim across bouts & turns."""
    full_host = ShellToolHost(
        repo_path, readonly=toolhost.readonly, allowed=None,
        protect_glob=getattr(toolhost, "protect_glob", None),
        forged=getattr(toolhost, "_forged", None),
        forged_root=getattr(toolhost, "_forged_root", None),
        allow_web=getattr(toolhost, "allow_web", True),
        exclude_tools=getattr(toolhost, "_exclude_tools", ()),
    )
    sys_prompt = _PROTOCOL.replace("{tools}", full_host.tool_help()).replace(
        "{test_cmd}", "(see the verification command specified in the task opening)"
    )
    if "repo_map" not in full_host.allowed:
        sys_prompt = sys_prompt.replace("list_dir / repo_map", "list_dir / read_file").replace(
            "Your FIRST action should be list_dir or repo_map to see what's actually\n  here -- don't assume a path.",
            "Your FIRST action should directly inspect the requested path or run the live probe (read_file, list_dir, or run_shell).",
        )
    return sys_prompt


def _assemble_system(task: Task, facts: Sequence[Fact], skills: Sequence[Skill],
                     toolhost: ShellToolHost, fact_budget: int = 12,
                     skill_budget: int = 8) -> tuple[str, list[str]]:
    if task.verify_cmd:
        test_cmd = task.verify_cmd
    else:
        k = f" -k '{task.test_filter}'" if task.test_filter else ""
        test_cmd = f"python -m pytest -q{k}"
    parts = [_PROTOCOL.replace("{tools}", toolhost.tool_help()).replace("{test_cmd}", test_cmd)]

    ranked = sorted(
        ((_skill_rank(s, task), i, s) for i, s in enumerate(skills)),
        key=lambda t: (-t[0], t[1]),
    )
    matched: list[Skill] = []
    seen_names: set[str] = set()
    for score, _, s in ranked:
        if score < 2 or s.name in seen_names:
            continue
        seen_names.add(s.name)
        matched.append(s)
        if len(matched) >= skill_budget:
            break
    if matched:
        full_cards = [s.render() for s in matched[:4]]
        index_cards = [
            f"- {s.name}: {s.purpose} (call skill_view(name='{s.name}') for full steps)"
            for s in matched[4:]
        ]
        parts.append(
            "SKILLS (procedures compiled from past runs -- follow the ones that fit; "
            "name the skill in your reasoning when you use it):\n"
            + "\n".join(full_cards + index_cards)
        )

    if facts:
        chosen = list(facts)[-fact_budget:]
        parts.append(
            "REMEMBERED (facts from past runs):\n"
            + "\n".join(f"- {f.text}" for f in chosen)
        )

    return "\n\n".join(parts), [s.id for s in matched]


def _skill_score(skill: Skill, task: Task) -> int:
    """How well a skill fits this task. 0 = don't load it. A regex
    trigger_matcher hit is worth a lot; otherwise it's the count of
    meaningful words shared with the trigger description (need >= 2 to
    beat the noise floor of a big skill library)."""
    hay = f"{task.prompt} {' '.join(task.tags)}".lower()
    score = 0
    if skill.trigger_matcher:
        try:
            if re.search(skill.trigger_matcher, hay, re.IGNORECASE):
                score += 6
        except re.error:
            pass
    trig_words = {w for w in re.findall(r"[a-z]{4,}", skill.trigger_when.lower())
                  if w not in _STOP_WORDS}
    score += len(trig_words & set(re.findall(r"[a-z]{4,}", hay)))
    return score


_STOP_WORDS = frozenset((
    "this", "that", "with", "from", "when", "into", "your", "these", "those",
    "code", "test", "tests", "file", "files", "function", "method", "task",
    "them", "then", "have", "must", "each", "only", "keep", "which", "want",
))


def _skill_matches(skill: Skill, task: Task) -> bool:   # kept for _propose_skills
    return _skill_score(skill, task) >= 2


def _skill_rank(skill: Skill, task: Task) -> int:
    """Score used to RANK skills for selection into the opening context.
    It is _skill_score plus an optional semantic bonus (HARNESS-SURVEY #12,
    0 unless MAGIC_EMBED=1 and the embed model is present). Deliberately
    SEPARATE from _skill_score so the embed bonus steers which cards load
    without polluting the >=2 match / >=6 invoked thresholds that drive
    skill attribution and lifecycle (a semantic match is not a trigger
    firing, and must not be counted as one)."""
    from .skill_retrieval import track_bonus
    r = float(_skill_score(skill, task)) + track_bonus(skill)
    if embed.enabled():
        r += embed.bonus(f"{task.prompt} {' '.join(task.tags)}",
                         f"{skill.name} {skill.purpose} {skill.trigger_when}")
    return r


_HALLUCINATED_RESULT_RE = re.compile(
    r"\n\s*(?:user\s*:|RESULT\s*\(|<\|?(?:im_start|user)\|?>|assistant\s*:|"
    r"Observation\s*:|TOOL[_ ]?RESULT)", re.IGNORECASE)

_THINK_BLOCK_RE = re.compile(r"<(think|thinking)\b[^>]*>.*?</\1>", re.DOTALL | re.IGNORECASE)
_CHANNEL_BLOCK_RE = re.compile(r"<\|channel>(?:thought\b)?.*?<channel\|>", re.DOTALL | re.IGNORECASE)
_UNMATCHED_CLOSE_THOUGHT_RE = re.compile(r"(?:</(?:think|thinking)\s*>|<channel\|>)", re.IGNORECASE)
_UNCLOSED_OPEN_THOUGHT_RE = re.compile(r"(?:<(?:think|thinking)\b[^>]*>|<\|channel>(?:thought\b)?)", re.IGNORECASE)
_GEMMA4_CTRL_RE = re.compile(r"<\|?turn\|?>|<turn\|>|<\|turn>|<\|channel>|<channel\|>|<eos>", re.IGNORECASE)


_REASONING_MAX = 600


def _note_reasoning(transcript, raw: str) -> None:
    """Keep a COMPACT excerpt of the model's thinking (Gemma 4 channel thought
    or <think> blocks) on the transcript before it is stripped from the turn,
    so verified exemplars can carry a short reasoning summary. Bounded: the
    last 3 excerpts of <= 600 chars each."""
    try:
        parts = [m.group(0) for m in _THINK_BLOCK_RE.finditer(raw or "")]
        parts += [m.group(0) for m in _CHANNEL_BLOCK_RE.finditer(raw or "")]
        text = " ".join(re.sub(r"<[^>]{1,40}>", " ", p) for p in parts)
        text = re.sub(r"\s+", " ", text.replace("<|channel>", " ").replace("<channel|>", " ")).strip()
        if text.lower().startswith("thought "):
            text = text[8:]
        if not text:
            return
        buf = getattr(transcript, "_reasoning", None)
        if buf is None:
            buf = []
            transcript._reasoning = buf
        buf.append(text[:_REASONING_MAX])
        del buf[:-3]
    except Exception:
        pass


def _strip_thought_blocks(text: str) -> str:
    """Strip matched/unmatched `<|channel>thought...<channel|>` and `<think>...</think>`
    blocks plus Gemma 4 turn markers before parsing ReAct ACTION/DONE."""
    if not text:
        return ""
    s = _THINK_BLOCK_RE.sub("", text)
    s = _CHANNEL_BLOCK_RE.sub("", s)
    closes = list(_UNMATCHED_CLOSE_THOUGHT_RE.finditer(s))
    if closes:
        s = s[closes[-1].end():]
    opens = _UNCLOSED_OPEN_THOUGHT_RE.search(s)
    if opens:
        s = s[:opens.start()]
    s = _GEMMA4_CTRL_RE.sub("", s)
    return s.strip()


def _is_channel_thought_model(model: object) -> bool:
    """Return True when `model` belongs to the Gemma 4 `<|channel>thought...<channel|>`
    family where standard ChatML `<think>` GBNF causes unclosed thought loops."""
    name = str(getattr(model, "name", "") or "").lower()
    if "gemma4" in name or "gemma-4" in name:
        return True
    be = getattr(model, "_backend", model)
    for cand in (be, getattr(be, "primary", None)):
        if cand is None:
            continue
        fmt = str(getattr(cand, "chat_format", "") or "").lower()
        if fmt == "gemma4":
            return True
        info_name = str(getattr(getattr(cand, "info", None), "name", "") or "").lower()
        if "gemma4" in info_name or "gemma-4" in info_name:
            return True
    return False


def _cut_hallucinated_outside_fences(tail: str) -> str:
    """Stop before hallucinated turn markers (`user:`, `RESULT (`, `Observation:`)
    outside fenced code/YAML blocks so keys like `user: "1000:1000"` in YAML
    or multi-paragraph DONE outputs are never truncated."""
    in_fence = False
    kept: list[str] = []
    for ln in (tail or "").splitlines(keepends=True):
        if ln.lstrip().startswith("```"):
            in_fence = not in_fence
            kept.append(ln)
            continue
        if not in_fence and kept and _HALLUCINATED_RESULT_RE.match("\n" + ln):
            break
        kept.append(ln)
    return "".join(kept).strip()


def _trim_to_first_action(text: str) -> str:
    """Keep only up to (and including) the first ACTION's json fence, or the
    DONE answer -- drop thought blocks and hallucinated tool output / extra
    turns outside code fences."""
    text = _strip_thought_blocks(text)
    m = _ACTION_RE.search(text)
    if m:
        after = text[m.end():]
        fence = re.search(r"```(?:json|sh|bash)?\s*.*?```", after, re.DOTALL)
        if fence:
            return text[: m.end() + fence.end()]
        # no fence -- cut at the first fake-result / role marker instead
        cut = _HALLUCINATED_RESULT_RE.search(after)
        return text[: m.end() + cut.start()] if cut else text
    d = re.search(r"^\s*DONE\b[:.]?[ \t]*", text, re.IGNORECASE | re.MULTILINE)
    if d:
        tail = text[d.end():]
        summary = _cut_hallucinated_outside_fences(tail)
        return text[: d.start()] + "DONE\n" + summary
    return text


def _parse_turn(text: str) -> tuple[str, Optional[ToolCall], str]:
    """-> (kind, tool_call, final_message). kind in {'action','done','unclear'}."""
    text = _strip_thought_blocks(text)
    done = _DONE_RE.search(text)
    action = _ACTION_RE.search(text)
    # Whichever appears later in the message is the operative one.
    if done and (not action or done.start() > action.start()):
        return "done", None, done.group(1).strip()
    if action:
        name = action.group(1).lower()
        after = text[action.end():]
        m = _JSON_FENCE_RE.search(after)
        args = {}
        if m:
            try:
                # strict=False: models routinely put raw newlines/tabs
                # inside string values (a multi-line file in write_file's
                # "text"), which strict JSON rejects.
                args = json.loads(m.group(1), strict=False)
            except (ValueError, TypeError):
                args = {}
        if not isinstance(args, dict) or not args:
            args = extract_json(after)   # fence missing/garbled -- scan raw
        if not isinstance(args, dict):
            args = {}
        # Models habitually give run_shell a ```sh / ```bash fence (or a bare
        # command) instead of {"cmd": "..."} -- recover the command rather
        # than hand the toolhost empty args.
        if not args and name in ("run_shell", "shell", "bash", "run"):
            fence = re.search(r"```(?:sh|bash|shell|console)?\s*\n?(.+?)```", after, re.DOTALL)
            cmd = None
            if fence:
                cmd = fence.group(1).strip()
            else:
                for ln in after.splitlines():
                    ln = ln.strip().lstrip("$ ").strip()
                    if ln and not ln.startswith("```"):
                        cmd = ln
                        break
            if cmd:
                args = {"cmd": cmd}
        # A tool that needs arguments but got none isn't a runnable action
        # -- treat it as an unclear turn (which re-prompts for the format)
        # instead of firing an "args missing" error that trips the loop guard.
        if not args and name in ("read_file", "edit_file", "write_file",
                                 "view_file", "grep", "run_shell", "undo_last"):
            if name != "undo_last":
                return "unclear", None, ""
        return "action", ToolCall(name=name, args=args), ""
    return "unclear", None, ""


_PLAN_SYSTEM = """\
You are about to attempt a coding task. Before touching anything, write a
short, concrete plan that specifies:
- Root cause: <1-line hypothesis of the bug or gap>
- Symbols/files to touch: <exact symbol names and file paths>
- Verification test: <exact test file or pytest command>
- Steps: 3-6 numbered steps, in order. Step 1 is always to list_dir / repo_map
  and read the files named in the task -- do not assume any path.
Do NOT solve it here or write code blocks -- just the plan.
"""


def _score_plan(plan: str, task: Task) -> int:
    """A pure rubric for plan quality -- higher is better. Rewards the shape
    that makes a small model execute well (concrete numbered steps that look
    before touching, name root cause, exact symbols/files to touch, and the
    verification test) and penalises inline code or walls of prose."""
    if not plan or not plan.strip():
        return -3
    lines = [l for l in plan.splitlines() if l.strip()]
    steps = [l for l in lines if re.match(r"\s*\d+[.)]", l)]
    score = 0
    n = len(steps)
    if 3 <= n <= 6:
        score += 2
    elif n >= 1:
        score += 1
    # step 1 looks/reads before editing
    if steps and re.search(
            r"\b(list_dir|repo_map|read|open|look|view|grep|find|inspect|examine|locate)\b",
            steps[0], re.I):
        score += 2
    # the plan names something concrete from the task (a path, a file, a func)
    toks = re.findall(r"[\w./-]+\.[A-Za-z0-9]+|\b[a-z_]{3,}\(\)|\b[A-Za-z_]\w{4,}", task.prompt)
    low = plan.lower()
    if any(t.lower() in low for t in toks if len(t) >= 4):
        score += 2
    # at least one concrete change verb
    if re.search(r"\b(edit|writ|replac|chang|add|implement|fix|renam|return|remov|updat)\w*\b",
                 plan, re.I):
        score += 1
    # sharper first-shot reasoning fields: root cause, symbols/files to touch, verification test
    if re.search(r"\b(root\s*cause|caused\s+by|because|bug\s+is|fails?\s+(?:when|because))\b", plan, re.I):
        score += 1
    if re.search(r"(?:symbols?(?:/files?)?\s*(?:to\s+touch)?|files?\s+to\s+touch|[\w./-]+\.(?:py|kt|js|ts|c|h)\b|\b[A-Za-z_]\w*\(\))", plan, re.I):
        score += 1
    if re.search(r"\b(verification\s*test|verify|pytest|gradlew|test_\w+)\b", plan, re.I):
        score += 1
    # penalise an inline solution (plans should not contain the code) ...
    if "```" in plan or re.search(r"(?m)^\s*(def |class |function )\w", plan):
        score -= 2
    # ... and a stepless wall of prose
    if n == 0 and len(plan) > 200:
        score -= 1
    return score


# How long the two-head planner waits for the CPU helper's draft BEYOND the
# GPU draft before dropping it. Small on purpose: a 4B CPU plan is ~50s on
# this box, so the CPU draft is used only when it happens to be ready and
# NEVER delays a battle (the law: CPU work can add, never delay).
_CPU_PLAN_BUDGET = float(os.environ.get("MAGIC_CPU_PLAN_BUDGET", "10"))


def should_escalate_plan(task: Task, impact_brief: str = "") -> bool:
    """True when planning benefits from an escalation model (multi-file task,
    callers spread across >=2 files, or explicit cross-module cue)."""
    prompt = getattr(task, "prompt", "") or ""
    files_in_prompt = set(re.findall(r"[\w./-]+\.(?:py|kt|js|ts|c|h|cc|cpp|go|rs)\b", prompt))
    if len(files_in_prompt) >= 2:
        return True
    if re.search(r"\b(multi[- ]?file|cross[- ]?module|across\s+files|refactor|architecture)\b", prompt, re.I):
        return True
    if impact_brief:
        caller_files = set(re.findall(r"([\w./-]+\.(?:py|kt|js|ts|c|h|go|rs)):\d+:", impact_brief))
        if len(caller_files) >= 2:
            return True
    return False


def _impact_plan_summary(impact_brief: str) -> str:
    """Compact location-only summary of an impact brief for `_plan` (file/line
    headers, caller references, and matching test paths, without raw `def` lines)."""
    if not impact_brief or not impact_brief.strip():
        return ""
    kept: list[str] = []
    in_defs = False
    for ln in impact_brief.splitlines():
        s = ln.strip()
        if not s:
            continue
        if s.startswith("DEFINITIONS:"):
            in_defs = True
            continue
        if s.startswith(("DEFINITION:", "CALLERS:", "REFERENCES:", "MATCHING TESTS:")):
            in_defs = False
            kept.append(s)
        elif s.startswith(("===", "- ")):
            kept.append(s)
        elif not in_defs and re.match(r"^[\w./-]+:\d+:", s):
            kept.append(s[:120])
    return "\n".join(kept)[:1200]


def _plan(task: Task, model: Model, skills: Sequence[Skill], samples: int = 2,
          helper=None, impact_brief: str = "", plan_escalate=None) -> str:
    """Pre-battle planning pass (MAGIC.md section 8, #5 + #7): draws
    `samples` plan drafts and keeps the best by _score_plan (a pure
    structural rubric -- HARNESS-SURVEY #10), so the opening move list is
    the stronger of two and the small model spends the ReAct loop executing
    rather than figuring out where to start."""
    ctx = f"TASK: {task.prompt}"
    brief_summary = _impact_plan_summary(impact_brief)
    if brief_summary:
        ctx += f"\n\nIMPACT BRIEF:\n{brief_summary}"
    # admit on _skill_rank (not _skill_matches) so a pure-semantic match
    # reaches the plan context too, consistent with _assemble_system.
    matched = sorted((s for s in skills if _skill_rank(s, task) >= 2),
                     key=lambda s: -_skill_rank(s, task))[:4]
    if matched:
        ctx += "\n\nRelevant procedures from past runs:\n" + "\n".join(s.render() for s in matched)
    drafts: list = []
    if plan_escalate is not None and should_escalate_plan(task, impact_brief):
        try:
            if hasattr(plan_escalate, "complete"):
                esc_r = plan_escalate.complete(
                    [{"role": "user", "content": ctx}], system=_PLAN_SYSTEM, max_tokens=600)
                esc_txt = (getattr(esc_r, "text", "") or "").strip()
            else:
                esc_txt = (plan_escalate(ctx, _PLAN_SYSTEM) or "").strip()
            if esc_txt:
                drafts.append(esc_txt)
        except QuotaExhausted:
            raise
        except Exception:
            pass
    if helper is not None:
        # Two heads at once: the GPU model + the CPU helper, concurrently (no
        # VRAM contention). HARDENED (2026-11-13): the GPU draft is the
        # guaranteed FLOOR -- we always wait for it; the CPU draft only ever
        # ADDS, so it gets a bounded wall-clock budget and is DROPPED if the
        # slow 4B isn't done (a CPU plan here is ~50s; it must never delay the
        # battle). Law: CPU work can add, never delay.
        import concurrent.futures as _cf
        def _one(m):
            try:
                r = m.complete([{"role": "user", "content": ctx}],
                               system=_PLAN_SYSTEM, max_tokens=500)
                return (r.text or "").strip()
            except QuotaExhausted:
                raise
            except Exception:
                return ""
        _ex = _cf.ThreadPoolExecutor(max_workers=2)
        try:
            _gpu_f = _ex.submit(_one, model)
            _cpu_f = _ex.submit(_one, helper)
            drafts.append(_gpu_f.result())            # floor: always wait for GPU
            try:
                drafts.append(_cpu_f.result(timeout=_CPU_PLAN_BUDGET))
            except _cf.TimeoutError:
                pass                                   # slow CPU draft dropped
            except QuotaExhausted:
                raise
            except Exception:
                pass
        finally:
            # never block battle startup on a still-running CPU draft
            _ex.shutdown(wait=False, cancel_futures=True)
    else:
        for _ in range(max(1, samples)):
            try:
                reply = model.complete([{"role": "user", "content": ctx}],
                                       system=_PLAN_SYSTEM, max_tokens=600)
            except QuotaExhausted:
                raise                 # a hard quota wall -- fail fast, campaign.py handles it
            except Exception:
                continue
            drafts.append((reply.text or "").strip())
    best, best_score = "", -4
    for cand in drafts:
        if not cand:
            continue
        sc = _score_plan(cand, task)
        if sc > best_score:
            best, best_score = cand, sc
    return best


# --- history condensation (HARNESS-SURVEY #7, OpenHands) ----------------
#
# A battle appends the model's turn plus one or more tool-result blocks
# (each up to the toolhost's max_output, 8000 chars) every step. Over a
# 12-step battle that list outgrows n_ctx, and a backend that renders it
# as ChatML silently truncates at the FRONT -- the model loses the TASK
# and its PLAN exactly when it most needs them. Rather than ride that
# limit, once the running transcript passes a char budget we fold the
# older middle turns into a single compact "you already did this" note,
# keeping messages[0] (task + plan) and the last few turns verbatim.
# Deterministic on purpose: no extra model call, so it can't stall or
# invent progress -- it only compresses what actually happened.

_CONDENSE_CTX_CHARS = 30000   # ~8-9k tokens of running transcript; the
                              # primary runs at n_ctx 16384 and the system
                              # prompt + a 4096-token reply need the rest
_CONDENSE_KEEP_RECENT = 6     # last N turns stay verbatim (recent errors
                              # and the live tool output drive the next move)
_FOLD_MARK = "[earlier steps folded to save context"   # a prior fold note


def _msgs_chars(messages: Sequence[dict]) -> int:
    return sum(len(m.get("content", "") or "") for m in messages)


def _action_gist(text: str) -> str:
    """One line for an assistant turn: its ACTION tool + a short arg, or
    DONE, or the first non-empty line."""
    m = re.search(r"ACTION:\s*([a-z_]+)", text)
    if m:
        tool = m.group(1)
        arg = ""
        j = re.search(r"\{.*\}", text[m.end():], re.S)
        if j:
            try:
                d = json.loads(j.group(0))
                if isinstance(d, dict):
                    for k in ("cmd", "pattern", "query", "path", "search"):
                        if d.get(k):
                            arg = str(d[k])
                            break
            except Exception:
                arg = ""
        return (f"{tool} {arg}").strip()[:80]
    if re.search(r"(?m)^\s*DONE\b", text):
        return "DONE"
    line = next((l.strip() for l in text.splitlines() if l.strip()), "")
    return line[:80]


def _result_gist(text: str) -> str:
    """One line for an old tool-result / harness-note turn. For an error or
    test result, keep the CORE line (what broke) so folding prunes the banner
    noise WITHOUT losing the signal the model needs; otherwise the first
    line. A [N chars] tag marks how much was pruned."""
    first = next((l.strip() for l in text.splitlines() if l.strip()), "")
    if re.search(r"\b\d+ (failed|error)\b|FAILED|AssertionError|assert |error:|Exception|Traceback", text):
        try:
            from .. import error_distill
            c = error_distill.core(text, max_lines=2, max_chars=180)
            if c:
                one = c.replace("\n", " | ")
                return f"{one[:160]}  [{len(text)} chars]"
        except Exception:
            pass
    return f"{first[:90]}  [{len(text)} chars]"


def _condense_messages(messages: list[dict], *, budget: int = _CONDENSE_CTX_CHARS,
                       keep_recent: int = _CONDENSE_KEEP_RECENT):
    """Return (messages, folded_count). Folds middle turns only when the
    transcript is over budget and there is a real middle to fold; the
    opening and the last `keep_recent` turns are always kept verbatim, so
    the latest user result stays last (BackendModel uses it as the
    prompt)."""
    if _msgs_chars(messages) <= budget or len(messages) <= keep_recent + 2:
        return messages, 0
    k = keep_recent
    if len(messages) > k + 1 and messages[-k].get('role') != 'assistant':
        k += 1   # open the kept tail on an assistant action, not a bare result
    head, tail = messages[0], messages[-k:]
    middle = messages[1:-k]
    if not middle:
        return messages, 0
    lines: list[str] = []
    for m in middle:
        c = m.get('content', '') or ''
        if c.startswith(_FOLD_MARK):
            # an earlier fold note -- keep its already-digested body lines
            # (don't re-gist it down to its header and lose that history)
            parts = c.split('\n', 1)
            if len(parts) == 2:
                lines.extend(parts[1].splitlines())
        elif m.get('role') == 'assistant':
            lines.append(f"- did: {_action_gist(c)}")
        else:
            lines.append(f"    -> {_result_gist(c)}")
    touched = sorted({
        ln.split()[-1] for ln in lines
        if any(op in ln for op in ("edit_file", "multi_edit", "write_file")) and ln.split()
    })
    touched_hdr = (f"files touched so far: {', '.join(touched)}\n" if touched else "")
    note = ("[earlier steps folded to save context -- you ALREADY did the "
            "following this battle; build on it, do not start over]\n"
            + touched_hdr + "\n".join(lines))
    return [head, {"role": "user", "content": note}, *tail], len(middle)


# --- mid-battle checkpoint / resume (proposal O4) ----------------------
#
# Opt-in state persistence: with checkpoint=True, run_battle saves its running
# messages + counters under <repo>/.magic/battle_ckpt/<task>.json each step,
# resumes from that file if it is present at start, and clears it on any exit.
# All I/O is best-effort (never raises), so turning it on can't break a battle.
# The code changes themselves already persist via the per-step git snapshots.

def _ckpt_path(repo: str, task_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", task_id or "task")[:80]
    return Path(repo) / ".magic" / "battle_ckpt" / f"{safe}.json"


def save_checkpoint(repo: str, task_id: str, state: dict) -> None:
    try:
        p = _ckpt_path(repo, task_id)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(state))
    except Exception:
        pass


def load_checkpoint(repo: str, task_id: str):
    try:
        return json.loads(_ckpt_path(repo, task_id).read_text())
    except Exception:
        return None


def clear_checkpoint(repo: str, task_id: str) -> None:
    try:
        _ckpt_path(repo, task_id).unlink()
    except FileNotFoundError:
        pass
    except Exception:
        pass


def _parse_pytest_pass_count(output: str) -> int:
    """Extract pass count from pytest output (returns 0 on N-failed-with-0-passed, -1 unknown)."""
    _pc = re.search(r"(\d+) passed", output or "")
    if _pc:
        return int(_pc.group(1))
    if re.search(r"\b\d+ failed\b", output or ""):
        return 0
    return -1


_SYMBOL_STOP = frozenset({
    "test", "tests", "file", "files", "line", "lines", "error", "errors",
    "python", "pytest", "true", "false", "none", "return", "function",
})


def _extract_target_symbols(prompt: str) -> list[str]:
    """Extract candidate symbol names from the task prompt."""
    seen: list[str] = []
    patterns = (
        r"`([A-Za-z_]\w{2,})`",
        r"\b([A-Za-z_]\w{2,})\(\)",
        r"\b([a-z]+_[a-z0-9_]+)\b",
        r"\b([A-Z][a-z]+[A-Z][A-Za-z0-9]*)\b",
    )
    for pat in patterns:
        for m in re.finditer(pat, prompt or ""):
            sym = m.group(1)
            if sym and sym.lower() not in _SYMBOL_STOP and sym not in seen:
                seen.append(sym)
            if len(seen) >= 3:
                return seen
    return seen


def _matching_test_files(task: Task, repo_path: str, prompt_files: list[str]) -> list[str]:
    """Locate test files matching the prompt's target files or symbols."""
    root = Path(repo_path)
    if not root.is_dir():
        return []
    skip = {".git", "venv", ".venv", "__pycache__", "node_modules", ".pytest_cache"}
    all_tests: list[str] = []
    for fp in sorted(root.rglob("*.py")):
        try:
            rel = fp.relative_to(root).as_posix()
        except ValueError:
            continue
        if any(p in skip for p in fp.parts):
            continue
        name = fp.name
        if name.startswith("test_") or name.endswith("_test.py"):
            all_tests.append(rel)
    if not all_tests:
        return []
    stems = {Path(f).stem.lower() for f in prompt_files}
    stems.update(s.lower() for s in _extract_target_symbols(task.prompt or ""))
    if getattr(task, "test_filter", None):
        stems.add(str(task.test_filter).lower())
    matched = [t for t in all_tests if any(st and st in t.lower() for st in stems)]
    return (matched or all_tests)[:4]


def _impact_brief(task: Task, repo_path: str, toolhost: ShellToolHost) -> str:
    """Gather a compact deterministic impact brief before unlocking edits:
    target symbol definition, callers, and matching test file(s)."""
    if getattr(toolhost, "readonly", False):
        return ""
    try:
        prompt = task.prompt or ""
        syms = _extract_target_symbols(prompt)
        prompt_files = re.findall(r"[\w./-]+\.(?:py|kt|js|ts|c|h|go|rs)\b", prompt)
        sections: list[str] = []
        if syms:
            sym = syms[0]
            fs_res = toolhost.run(ToolCall(name="find_symbol", args={"symbol": sym}))
            if fs_res.ok and fs_res.output.strip() and "not found" not in fs_res.output[:40].lower():
                sections.append("DEFINITION:\n" + fs_res.output.strip()[:700])
            fc_res = toolhost.run(ToolCall(name="find_callers", args={"symbol": sym}))
            if fc_res.ok and fc_res.output.strip() and "no references" not in fc_res.output[:40].lower():
                sections.append("CALLERS:\n" + fc_res.output.strip()[:600])
        tests = _matching_test_files(task, repo_path, prompt_files)
        if tests:
            sections.append("MATCHING TESTS:\n" + "\n".join(f"- {t}" for t in tests))
        return "\n\n".join(sections)
    except Exception:
        return ""


def _initial_scout(task: Task, repo_path: str, toolhost: ShellToolHost) -> str:
    """Gemini-style locate-before-reading scout: run cheap deterministic repo_map
    + targeted symbol grep from task anchors before Step 1 so the pilot doesn't
    burn 2-3 turns guessing paths (zero LLM calls; phase_gate stays intact)."""
    if getattr(toolhost, "readonly", False):
        return ""
    try:
        rm = toolhost.run(ToolCall(name="repo_map", args={"query": task.prompt[:240]}))
        parts: list[str] = []
        if rm.ok and rm.output.strip() and "(empty)" not in rm.output[:40].lower():
            parts.append("REPO MAP:\n" + rm.output.strip()[:1000])
        syms = re.findall(r"`([A-Za-z_]\w{2,})`|\b([A-Za-z_]+_[A-Za-z0-9_]+)\b", task.prompt or "")
        seen: list[str] = []
        for a, b in syms:
            tok = a or b
            if tok and tok not in seen and len(tok) >= 4:
                seen.append(tok)
            if len(seen) >= 2:
                break
        if seen:
            gr = toolhost.run(ToolCall(name="grep", args={"pattern": "|".join(re.escape(s) for s in seen), "path": "."}))
            if gr.ok and gr.output.strip() and "no matches" not in gr.output[:30].lower():
                parts.append("SYMBOL HITS:\n" + gr.output.strip()[:700])
        # Extract explicit file:line traceback hits directly from the prompt (#203)
        tb_hits: list[str] = []
        seen_fl: set[tuple[str, int]] = set()
        for m in re.finditer(r'(?:File\s+"([^"]+\.py)",\s*line\s*(\d+)|([\w./-]+\.(?:py|kt|js|ts)):(\d+))', task.prompt or ""):
            fpath = m.group(1) or m.group(3)
            lno = int(m.group(2) or m.group(4) or 0)
            p = toolhost._resolve(fpath)
            if p is not None and p.is_file() and lno > 0 and (fpath, lno) not in seen_fl:
                seen_fl.add((fpath, lno))
                vw = toolhost.run(ToolCall(name="view_file", args={"path": fpath, "start": max(1, lno - 5), "count": 14}))
                if vw.ok:
                    tb_hits.append(f"{fpath}:{lno}:\n{vw.output.strip()[:500]}")
            if len(tb_hits) >= 2:
                break
        if tb_hits:
            parts.append("TRACEBACK SLICES:\n" + "\n".join(tb_hits))
        return "\n\n".join(parts)
    except Exception:
        return ""


def _call_model_complete(model: Model, messages, *, system=None, max_tokens: int = 4096,
                         grammar=None, think: bool | None = None):
    if think is not None:
        try:
            return model.complete(messages, system=system, max_tokens=max_tokens,
                                  grammar=grammar, think=think)
        except TypeError:
            pass
    return model.complete(messages, system=system, max_tokens=max_tokens, grammar=grammar)


def _on_done_wants_answer(fn) -> bool:
    """True if an on_done callback takes (transcript, final_answer)."""
    import inspect as _insp
    try:
        params = [p for p in _insp.signature(fn).parameters.values()
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD) and p.default is p.empty]
    except (TypeError, ValueError):
        return False
    return len(params) >= 2


def _partial_readonly_summary(transcript: Transcript, reason: str) -> Optional[str]:
    """Build a grounded partial summary when a readonly (/do) run exhausts its
    step/time budget after gathering at least one real probe output."""
    ok_blocks: list[str] = []
    failed_cmds: list[str] = []
    for st in transcript.steps:
        if st.kind != "tool":
            continue
        args = st.tool_args or {}
        if st.tool_name == "run_shell":
            label = str(args.get("cmd") or args.get("command") or "run_shell").strip()
        else:
            arg_str = " ".join(str(v) for v in args.values() if isinstance(v, (str, int, float))).strip()
            label = f"{st.tool_name} {arg_str}".strip()
        raw_out = re.sub(r"^\[exit -?\d+\]\n?", "", (st.tool_result or "")).strip()
        if st.content == "ok" and raw_out:
            lines = raw_out.splitlines()
            clipped = "\n".join(lines[:16]) + (f"\n... ({len(lines) - 16} more lines)" if len(lines) > 16 else "")
            if len(clipped) > 700:
                clipped = clipped[:700].rstrip() + "\n... (truncated)"
            ok_blocks.append(f"$ {label}\n{clipped}")
        elif st.content == "error":
            first_ln = (raw_out.splitlines()[0] if raw_out else "failed")[:140]
            failed_cmds.append(f'"{label}" ({first_ln})')

    if not ok_blocks:
        return None
    parts = [f"Partial verified findings ({reason}):", "", "\n\n".join(ok_blocks[-4:])]
    if failed_cmds:
        parts.append("Failed probes: " + "; ".join(failed_cmds[-3:]))
    return "\n\n".join(parts)


def run_battle(task: Task, repo_path: str, model: Model,
               skills: Sequence[Skill], facts: Sequence[Fact],
               step_budget: int = 12, max_tokens: int = 4096,
               plan: bool = True, phase_gate: bool = True,
               readonly: bool = False, time_budget_s: float = 600.0,
               on_done=None, lessons: Sequence[str] = (), autocommit: bool = True,
               protect_glob: str | None = None,
               grammar_constrained: bool = True,
               checkpoint: bool = False,
               forged_root: str | None = None,
               plan_helper=None,
               on_step=None,
               allow_web: bool = True,
               static_system: bool = False,
               prior_failure: str = "",
               think: bool = False,
               escalate=None,
               turn_lookahead: bool = False,
               skill_statuses: Sequence[str] = ("active",),
               plan_escalate=None,
               diagnose_escalate=None,
               exclude_tools: Sequence[str] = ()) -> Transcript:
    """on_done: optional `() -> (passed: bool, signal: str)` run when the
    agent says DONE -- False rejects the DONE and feeds the signal back.
    lessons: one-line takeaways from past lost battles on similar tasks
    (see reflexion.py), shown in the opening.
    autocommit: git-snapshot the working copy after every successful edit
    so the battle is a readable, revertible history (Aider's pattern).
    escalate: optional opt-in cloud assist (cloud_assist.Escalator), called as
    escalate(task_prompt, signal, repo_path, check) once the local model has
    failed 2 CONSECUTIVE deterministic verifications. Its diff only counts if
    the same deterministic check passes; None (the default, and every Zoids /
    campaign caller) keeps the battle fully local.
    skill_statuses: which card statuses may be injected. Default: Passed
    ("active") only -- real /fix, /build, /do work never sees unproven Draft
    cards. Evaluation loops (Zoids v2, Campaign) pass ("active", "candidate")
    so Drafts can earn promotion. Failed ("deprecated") cards are never
    injected, whatever is passed."""
    _allowed_status = {st for st in skill_statuses if st != "deprecated"}
    skills = [s for s in skills if getattr(s, "status", "candidate") in _allowed_status]
    _forged = None
    if forged_root:
        try:
            from .. import tool_forge
            _forged = tool_forge.list_forged(forged_root)
        except Exception:
            _forged = None
    toolhost = ShellToolHost(
        repo_path, readonly=readonly,
        allowed=(ShellToolHost.EXPLORE_TOOLS if (phase_gate and not readonly) else None),
        protect_glob=protect_glob, forged=_forged, forged_root=forged_root,
        allow_web=allow_web, delegate_model=model,
        exclude_tools=exclude_tools,
    )
    if readonly:
        phase_gate = False
    snapshotting = autocommit and not readonly and _git_begin(repo_path)
    _check_cmd = task.verify_cmd or (
        f"python -m pytest -q" + (f" -k '{task.test_filter}'" if task.test_filter else ""))
    if static_system:
        system = _assemble_static_system(repo_path, toolhost)
        ranked = sorted(
            ((_skill_rank(s, task), i, s) for i, s in enumerate(skills)),
            key=lambda t: (-t[0], t[1]),
        )
        matched_skills: list[Skill] = []
        seen_names: set[str] = set()
        for sc, _, s in ranked:
            if sc < 2 or s.name in seen_names:
                continue
            seen_names.add(s.name)
            matched_skills.append(s)
            if len(matched_skills) >= 6:
                break
        available_skill_ids = [s.id for s in matched_skills]
    else:
        matched_skills = []
        system, available_skill_ids = _assemble_system(task, facts, skills, toolhost)
    # cheap, Aider-style -- but NOT on a protected-src task (a fuzz harness
    # build: there are no pytest tests, and auto-running pytest just feeds
    # the model "check failed" noise so it thrashes on src/ it can't edit)
    _auto_check = "pytest" in _check_cmd and not readonly and not protect_glob

    transcript = Transcript(task_id=task.id, skills_available=available_skill_ids)
    # Governor preflight (Organoid #4): note if we're starting a battle under
    # low resources, so a later OOM/disk failure has context.
    try:
        from .. import resource
        _rok, _rwhy = resource.ok_for_heavy()
        if not _rok:
            transcript.steps.append(StepRecord(
                kind="note", content=f"harness: starting under low resources -- {_rwhy}"))
    except Exception:
        pass
    _step_n = 0
    _edits_made = 0
    _best_pass = -1

    def _emit(kind: str, detail: str = "", ok: bool = True) -> None:
        if on_step is None:
            return
        try:
            on_step({"step": _step_n, "kind": kind, "detail": detail[:240], "ok": ok, "edits": _edits_made, "best_pass": _best_pass})
        except Exception:
            pass

    # Opt-in cloud escalation: counts consecutive deterministic verification
    # failures (any passing check ends the battle, so failures are consecutive
    # by construction); on the 1st failure, optional diagnosis escalation gives
    # the local pilot a sharp root-cause pointer; on the 2nd, ONE cloud turn may
    # propose a diff that only counts if the same check passes.
    if plan_escalate is None and escalate is not None and callable(getattr(escalate, "plan", None)):
        plan_escalate = escalate.plan
    if diagnose_escalate is None and escalate is not None and callable(getattr(escalate, "diagnose", None)):
        diagnose_escalate = escalate.diagnose
    _verify_fails = {"n": 0, "escalated": False, "diagnosed": False}

    def _maybe_diagnose_first_failure(signal: str) -> str:
        if (diagnose_escalate is None or _verify_fails["diagnosed"]
                or _verify_fails["n"] != 1 or readonly):
            return ""
        _verify_fails["diagnosed"] = True
        _emit("cloud_diagnosis", "1st verification failure -- requesting diagnosis", ok=True)
        try:
            diag = (diagnose_escalate(task.prompt, signal or "", repo_path) or "").strip()
        except Exception:
            diag = ""
        if diag:
            transcript.steps.append(StepRecord(
                kind="note", content=f"harness: escalation diagnosis -- {diag}"[:600]))
        return diag

    def _maybe_escalate(signal: str, check):
        _verify_fails["n"] += 1
        if escalate is None or _verify_fails["escalated"] or _verify_fails["n"] < 2 or readonly:
            return None
        _verify_fails["escalated"] = True
        _emit("cloud_escalation", "2 consecutive failed verifications -- asking the cloud coder", ok=True)
        try:
            res = escalate(task.prompt, signal or "", repo_path, check)
        except Exception as e:  # noqa
            res = {"verified": False, "detail": f"escalation error: {type(e).__name__}"}
        res = res if isinstance(res, dict) else {"verified": False}
        transcript.steps.append(StepRecord(
            kind="note", content=f"harness: cloud escalation -- {res.get('detail', '')}"[:600]))
        return res

    opening = f"TASK: {task.prompt}\n\nThe repository is your working directory."
    if static_system:
        opening += f"\n\nVerification command: `{_check_cmd}`"
        if matched_skills:
            full_cards = [s.render() for s in matched_skills[:3]]
            index_cards = [
                f"- {s.name}: {s.purpose}" for s in matched_skills[3:]
            ]
            opening += (
                "\n\nRELEVANT SKILLS:\n" + "\n".join(full_cards + index_cards)
            )[:2400]
        if facts:
            opening += "\n\nREMEMBERED:\n" + "\n".join(f"- {f.text}" for f in list(facts)[-8:])
    if prior_failure and prior_failure.strip():
        opening += (
            "\n\nPRIOR ATTEMPT VERIFIER FAILURE (fix this concrete error; do not repeat the same mistake):\n"
            + prior_failure.strip()
        )
    _scout = _initial_scout(task, repo_path, toolhost)
    if not readonly:
        try:
            from ..builder_guardrails import build_worktree_listing
            _tree = build_worktree_listing(repo_path, max_entries=150)
            if _tree:
                opening += f"\n\nWORKTREE DIRECTORY TREE (verified real files on disk):\n{_tree}"
        except Exception:
            pass
    if _scout:
        opening += f"\n\nINITIAL LOCATE SCOUT (read exact target lines before editing):\n{_scout}"
        _emit("scout", "initial repo_map + symbol hits ready")
    _impact = _impact_brief(task, repo_path, toolhost)
    if _impact:
        opening += f"\n\nIMPACT BRIEF (definition, callers, matching tests):\n{_impact}"
        transcript.steps.append(StepRecord(kind="note", content=f"IMPACT BRIEF\n{_impact[:1000]}"))
        _emit("impact_brief", "symbol definition, callers, and tests mapped")
    if lessons:
        opening += ("\n\nLESSONS from past attempts at tasks like this "
                    "(avoid repeating these):\n" + "\n".join(f"- {x}" for x in lessons[:4]))
    try:
        from .. import build_lessons as _bl_mod
        _task_prompt = task.prompt or ""
        if "css" in _bl_mod.detect_stacks(_task_prompt, repo_path):
            _stack_lessons = _bl_mod.load_stack_lessons(forged_root or repo_path, goal=_task_prompt, root=repo_path)
            if _stack_lessons and _stack_lessons not in opening:
                opening += f"\n\n{_stack_lessons}"
    except Exception:
        pass
    try:
        from .. import error_ledger as _el
        _pf = _el.preflight_note(repo_path, task.prompt or "")
        _rec = _el.top_recurring(repo_path, limit=3)
        _pit_lines = []
        if _pf.strip():
            _pit_lines.append(_pf.strip())
        for _e in _rec:
            _st = (_e.get("steps") or [""])[0]
            _pit_lines.append(f"- {_e.get('what', '')}" + (f" -> {_st}" if _st else ""))
        if _pit_lines:
            opening += "\n\nKNOWN PITFALLS ON THIS REPO (avoid repeating):\n" + "\n".join(_pit_lines[:4])
    except Exception:
        pass
    if plan:
        p = _plan(task, model, skills, helper=plan_helper,
                  impact_brief=_impact, plan_escalate=plan_escalate)
        if p:
            transcript.steps.append(StepRecord(kind="note", content=f"PLAN\n{p}"))
            opening += f"\n\nYour plan:\n{p}\n\nFollow it. Adjust only if a step turns out wrong."
    opening += "\n\nBegin."
    messages = [{"role": "user", "content": opening}]

    unclear_strikes = 0
    _step_n = 0
    _recent: list[str] = []   # fingerprints of the last few actions -- loop guard
    _failed_fps: dict[str, int] = {}  # exact identical failing calls across whole battle
    _edits_made = 0           # write_file / edit_file that landed ok
    _edits_at_last_check = 0  # _edits_made snapshot when check last ran
    _checks_since_edit = 0    # check-command runs with no edit in between
    _file_edits: dict[str, int] = {}   # path -> consecutive edits with no pass-count gain
    _best_pass = -1                    # highest pytest pass count seen so far
    _start = time.monotonic()
    resumed_ckpt = False
    if checkpoint:
        _ck = load_checkpoint(repo_path, task.id)
        if _ck and _ck.get("messages"):
            messages = _ck["messages"]
            _step_n = _ck.get("step_n", _step_n)
            _best_pass = _ck.get("best_pass", _best_pass)
            _edits_made = _ck.get("edits_made", _edits_made)
            resumed_ckpt = True
            transcript.steps.append(StepRecord(
                kind="note", content="resumed from a saved checkpoint (O4)"))
    # Baseline test preflight on targeted pytest checks (seeds _best_pass so
    # regression detection works on edit #1 and saves Step 1).
    if (not resumed_ckpt and _auto_check
            and re.search(r"(?:^|\s)(?:-k\s|\S*test_\S+\.py)", _check_cmd)):
        base_vc = toolhost.run(ToolCall(name="run_shell", args={"cmd": _check_cmd}))
        base_pc = _parse_pytest_pass_count(base_vc.output)
        if base_pc > _best_pass:
            _best_pass = base_pc
            if snapshotting and _best_pass > 0:
                _git(repo_path, "tag", "-f", "magic-best")
        messages[0]["content"] += f"\n\nBASELINE CHECK (`{_check_cmd}`):\n{base_vc.output[:1200]}"
        _emit("baseline", f"passed={base_pc}" if base_pc >= 0 else ("ok" if base_vc.ok else "red"), ok=base_vc.ok)
    _prefix_hits = 0
    _prefix_cached_tokens = 0
    _unclear_turns = 0
    _done_rejections = 0
    _is_gemma4 = _is_channel_thought_model(model)
    # turn_lookahead (opt-in, Zoids v2): also stop BEFORE a turn that the
    # previous turn's duration says would overrun the budget. The plain check
    # only fires between turns, so one slow final turn could overrun by 100s+
    # (graph-paths ran 286s on a 180s budget) and starve the next attempt.
    _time_budget_hit = False
    _turn_t0: Optional[float] = None
    _last_turn_s = 0.0
    for _ in range(step_budget):
        try:
            from .. import runtime_control as _rt_ctrl
            if _rt_ctrl.is_cancelled():
                transcript.final_message = "(aborted by /override end)"
                break
        except Exception:
            pass
        _now = time.monotonic()
        if _turn_t0 is not None:
            _last_turn_s = _now - _turn_t0
        _elapsed = _now - _start
        if _elapsed > time_budget_s or (
                turn_lookahead and _last_turn_s > 0 and _elapsed + _last_turn_s > time_budget_s):
            transcript.final_message = (
                (_partial_readonly_summary(transcript, "time limit reached")
                 if (readonly and on_done is not None) else None)
                or "(gave up: time budget exhausted)"
            )
            _time_budget_hit = True
            break
        _turn_t0 = _now
        # Keep the running transcript inside n_ctx (HARNESS-SURVEY #7):
        # fold older turns before they push the task + plan off the front.
        messages, _folded = _condense_messages(messages)
        if _folded:
            transcript.steps.append(StepRecord(
                kind="note",
                content=f"harness: folded {_folded} older turns to stay within context"))
        if checkpoint:
            save_checkpoint(repo_path, task.id, {"messages": messages,
                            "step_n": _step_n, "best_pass": _best_pass,
                            "edits_made": _edits_made})
        # Grammar-constrain non-thinking turns to the ReAct envelope (with the
        # full synced ShellToolHost tool list and no <think> slot). On Gemma 4
        # thinking turns (`think=True`), bypass GBNF so native `<|channel>thought...<channel|>`
        # tokens stream and close cleanly without entering an unclosed <think> loop.
        if not grammar_constrained or (think and _is_gemma4):
            _grammar = None
        else:
            _grammar = grammars.react_turn_grammar(toolhost.allowed, allow_think=bool(think))
        try:
            reply = _call_model_complete(
                model, messages, system=system,
                max_tokens=max_tokens, grammar=_grammar,
                think=(True if think else None),
            )
            rmeta = getattr(reply, "meta", None) or {}
            pc_meta = rmeta.get("prefix_cache") if isinstance(rmeta.get("prefix_cache"), dict) else rmeta
            if pc_meta.get("prefix_cache_hit"):
                _prefix_hits += 1
                _prefix_cached_tokens = max(
                    _prefix_cached_tokens, int(pc_meta.get("prefix_cached_tokens") or 0)
                )
        except QuotaExhausted:
            raise                       # campaign.py stops the run cleanly on this
        except Exception as e:          # a transient backend error ends this battle, doesn't crash the caller
            transcript.final_message = f"(gave up: model error: {type(e).__name__}: {e})"
            break
        # Small models often keep writing past their action -- inventing a
        # "user: RESULT (ok): ..." block, then planning against that made-up
        # tool output. Cut the turn at the first action's JSON fence (or the
        # first fake RESULT / role marker) so only the real tool result,
        # appended below, ever feeds the next turn.
        _note_reasoning(transcript, reply.text)
        clean = _trim_to_first_action(reply.text)
        transcript.steps.append(StepRecord(kind="model", content=clean))
        messages.append({"role": "assistant", "content": clean})

        kind, call, final = _parse_turn(clean)

        if kind == "done":
            if on_done is not None:
                # an on_done may take (transcript, final_answer) -- e.g. the /do
                # oracle checking the answer against the probes -- or nothing
                _od = (lambda _f=final: on_done(transcript, _f)) if _on_done_wants_answer(on_done) else on_done
                try:
                    passed, signal = _od()
                except Exception as e:  # noqa
                    passed, signal = False, f"(verify raised: {type(e).__name__}: {e})"
                if not passed and readonly:
                    _done_rejections += 1
                    transcript.steps.append(StepRecord(
                        kind="note", content=f"DONE rejected -- answer not backed by the probes:\n{signal}"))
                    ran_ok = [
                        (s.tool_args or {}).get("cmd") or f"{s.tool_name} {' '.join(str(v) for v in (s.tool_args or {}).values() if isinstance(v, (str, int, float)))}".strip()
                        for s in transcript.steps
                        if s.kind == "tool" and s.content == "ok" and (s.tool_result or "").strip()
                    ]
                    ran_note = (
                        "\nProbes that already returned output: " + ", ".join(f"`{c}`" for c in ran_ok[-4:])
                        if ran_ok else "\nNo probe has returned output yet -- run a read-only probe first."
                    )
                    strict_note = (
                        "FINAL HINT: Do NOT invent or convert numbers, and do NOT cite commands you did not run. "
                        "Answer using ONLY exact figures/lines from the probe outputs above, or state plainly what failed."
                        if _done_rejections >= 2
                        else "Run the missing probe(s), or rewrite the answer so every command you cite was "
                             "run and every number matches a probe's exact output. Then say DONE again."
                    )
                    messages.append({"role": "user", "content":
                        "REJECTED -- your answer isn't backed by the commands you actually ran:\n\n" + signal +
                        ran_note + f"\n\n{strict_note}"})
                    unclear_strikes = 0
                    continue
                if not passed:
                    transcript.steps.append(StepRecord(
                        kind="note", content=f"DONE rejected -- check still failing:\n{signal}"))
                    _esc = _maybe_escalate(signal, _od)
                    if _esc is not None and _esc.get("verified"):
                        _emit("done", "cloud-assist fix verified", ok=True)
                        transcript.final_message = (
                            f"(cloud assist) {_esc.get('detail', 'verified fix applied')}")
                        break
                    _diag = _maybe_diagnose_first_failure(signal)
                    _diag_block = f"\n\nDIAGNOSIS (apply locally):\n{_diag}" if _diag else ""
                    _fix = ("rewrite the whole file with write_file (a compile error high "
                            "up means the rest is guesswork)" if protect_glob or
                            re.search(r"won't compile|undefined reference|error:|isn't exercising",
                                      signal)
                            else "fix exactly that -- edit_file for one line, write_file to "
                                 "redo the file")
                    messages.append({"role": "user", "content":
                        "REJECTED -- you said DONE but the check still fails:\n\n" + signal + _diag_block +
                        "\n\nYou are NOT done until the check passes. Read the FIRST problem "
                        f"in that output and {_fix}. Then re-run the check."})
                    unclear_strikes = 0
                    continue
            elif (not readonly and _edits_made > _edits_at_last_check and _check_cmd
                  and (bool(task.verify_cmd) or (Path(repo_path) / "tests").is_dir())):
                vc = toolhost.run(ToolCall(name="run_shell", args={"cmd": _check_cmd}))
                _edits_at_last_check = _edits_made
                _checks_since_edit = 1
                transcript.steps.append(StepRecord(
                    kind="tool", tool_name="run_shell", tool_args={"cmd": _check_cmd},
                    tool_result=vc.output, content=("ok" if vc.ok else "error")))
                if not vc.ok:
                    def _recheck():
                        _r = toolhost.run(ToolCall(name="run_shell", args={"cmd": _check_cmd}))
                        return bool(_r.ok), _r.output
                    _esc = _maybe_escalate(vc.output, _recheck)
                    if _esc is not None and _esc.get("verified"):
                        _emit("done", "cloud-assist fix verified", ok=True)
                        transcript.final_message = (
                            f"(cloud assist) {_esc.get('detail', 'verified fix applied')}")
                        break
                    _diag = _maybe_diagnose_first_failure(vc.output)
                    _diag_block = f"\n\nDIAGNOSIS (apply locally):\n{_diag}" if _diag else ""
                    messages.append({"role": "user", "content":
                        "REJECTED -- you edited files after your last check, and verification fails:\n\n"
                        + vc.output + _diag_block + "\n\nFix this failure and verify before saying DONE."})
                    _emit("done_rejected", vc.output[:200], ok=False)
                    unclear_strikes = 0
                    continue
            _emit("done", final or "complete", ok=True)
            transcript.final_message = final
            break

        if kind == "unclear":
            _unclear_turns += 1
            unclear_strikes += 1
            if unclear_strikes >= 3:
                transcript.final_message = "(gave up: agent stopped following the ACTION/DONE protocol)"
                break
            messages.append({"role": "user", "content":
                             "Your last message had no ACTION or DONE. End with exactly one."})
            continue
        unclear_strikes = 0

        # Loop guard: a small model that hits a wall will repeat the exact
        # same action forever. 3rd identical call -> refuse it and force a
        # rethink; 5th -> end the battle rather than burn the whole budget.
        fp = f"{call.name}:{json.dumps(call.args, sort_keys=True)}"
        _recent.append(fp)
        _recent[:] = _recent[-8:]
        reps = _recent.count(fp)
        fail_reps = _failed_fps.get(fp, 0)
        if reps >= 5 or fail_reps >= 4:
            transcript.final_message = (
                (_partial_readonly_summary(transcript, "stopped repeating failed action")
                 if (readonly and on_done is not None) else None)
                or "(gave up: stuck repeating one action)"
            )
            break
        if reps >= 3 or fail_reps >= 2:
            if fail_reps >= 2:
                _failed_fps[fp] = fail_reps + 1
            transcript.steps.append(StepRecord(
                kind="note", content=f"harness: refused a repeated {call.name}"))
            messages.append({"role": "user", "content":
                f"REFUSED: you have already run `{call.name}` with these exact arguments "
                f"({max(reps - 1, fail_reps)} prior attempts) -- a repeat will not do anything new. "
                "Do something different: a different tool, a different path (list_dir with \".\" to see "
                "what exists), or read the last error text more carefully and act on it."})
            unclear_strikes = 0
            continue
        if (len(_recent) >= 4 and _recent[-1] == _recent[-3]
                and _recent[-2] == _recent[-4] and _recent[-1] != _recent[-2]):
            transcript.steps.append(StepRecord(
                kind="note", content=f"harness: warned on ping-pong oscillation ({call.name})"))
            messages.append({"role": "user", "content":
                f"OSCILLATING between two actions involving `{call.name}` -- stop flipping "
                "back and forth. Inspect callers with `find_callers`, read a wider range with "
                "`view_file`, or reset via `revert_to_best` before choosing a different fix."})
            unclear_strikes = 0
            continue

        result = toolhost.run(call)
        if not result.ok:
            _failed_fps[fp] = _failed_fps.get(fp, 0) + 1
        _step_n += 1
        _emit("tool", f"{call.name}({list((call.args or {}).keys())})", ok=result.ok)
        transcript.steps.append(StepRecord(
            kind="tool", tool_name=call.name, tool_args=call.args,
            tool_result=result.output, content=("ok" if result.ok else "error"),
        ))
        # A test/build command that exits non-zero because the suite is RED
        # is not a broken command -- label it so the model iterates on the
        # code instead of hunting for a tool problem that isn't there.
        _looks_like_test_output = re.search(
            r"\b\d+ (passed|failed|error)|FAILED |PASSED |assert|AssertionError|"
            r"BUILD (SUCCESSFUL|FAILED)|tests? (completed|passed|failed)", result.output)
        if not result.ok and _looks_like_test_output:
            label = "check ran -- some cases still failing (this is expected mid-fix)"
        elif result.ok:
            label = "ok"
        else:
            label = "error"
        _fed = result.output
        if not result.ok:
            from .. import error_distill
            _c = error_distill.core(result.output)
            if _c and len(_c) < len(result.output):
                _fed = _c + "\n(trimmed to the core error; full output is in the record)"
        result_msg = f"RESULT ({label}):\n{_fed}"
        if readonly and not result.ok and (
            _failed_fps.get(fp, 0) >= 2
            or re.search(
                r"Cannot connect to the Docker daemon|permission denied|Read-only file system|not accessible|command not found",
                result.output, re.I,
            )
        ):
            result_msg += (
                "\n\n[hint] This probe failed or hit an environment limit -- do NOT keep retrying the "
                "same command. Try another tool/path (`list_dir`, `read_file`) or finish with DONE "
                "stating plainly what succeeded and what could not be checked."
            )
        if (not result.ok and allow_web and "web_docs" in toolhost.allowed
                and call.name == "run_shell"
                and _failed_fps.get(fp, 0) >= 2
                and re.search(r"ModuleNotFoundError|ImportError|Unresolved reference|No module named|AttributeError|fatal error:", result.output)):
            result_msg += "\n\n[tip] Hit an unfamiliar API/import error twice -- you can call `web_docs(query)` to look up live docs."

        _EDIT_TOOLS = ("write_file", "edit_file", "multi_edit")
        if snapshotting and result.ok and call.name in _EDIT_TOOLS:
            _git_snapshot(repo_path, f"step {_step_n}: {call.name} {call.args.get('path', '')}")
        # LSP-lite (OpenCode-style diagnostics): the moment the model edits
        # a file, run a deterministic syntax check and surface any problem
        # right now -- don't let it build three more steps on code that does
        # not even parse. No LLM, no test run needed.
        if result.ok and call.name in _EDIT_TOOLS:
            _ep = call.args.get("path", "")
            if _ep:
                try:
                    from .. import diagnostics
                    _dg = diagnostics.check_file(os.path.join(repo_path, _ep))
                    if _dg.get("checker_ran") and not _dg.get("ok"):
                        result_msg += f"\n\n[diagnostics {_ep}] " + diagnostics.summary(_dg)
                except Exception:
                    pass

        # Progress accounting (a resource-limit concern, the harness's job):
        # an agent that re-runs the check without editing between runs is
        # spinning. Report the observation back to the pilot; don't decide
        # for it.
        _is_check = call.name == "run_shell" and re.search(
            r"\bpytest\b|gradlew|clang\b|npm (test|run)|cargo test|go test|ctest|make test", str(call.args))
        if result.ok and call.name in _EDIT_TOOLS:
            _edits_made += 1
            _checks_since_edit = 0
        elif _is_check:
            _checks_since_edit += 1
            _edits_at_last_check = _edits_made
        _editable = "write_file" in toolhost.allowed
        if _is_check and _checks_since_edit >= 2 and _editable:
            if _checks_since_edit == 2 or _edits_made > 0:
                nudge = (
                    f"[!] {_checks_since_edit} checks in a row, no edit between them "
                    f"({_edits_made} edits this battle). The check doesn't change the code. "
                    "Edit a file next.")
            else:
                # explored + checked repeatedly and has NEVER edited -- be blunt
                # and show the exact shape wanted. Still the pilot's decision
                # what to put in it.
                nudge = (
                    "[!] You have run the check " + str(_checks_since_edit) + " times and edited "
                    "NOTHING. Stop reading and stop checking. Your very next message must be an "
                    "edit_file ACTION that fixes the FIRST failing case, shaped exactly like:\n"
                    'ACTION: edit_file\n```json\n{"path": "<the file>", "search": "<a line or '
                    'header you saw in it>", "replace": "<the corrected version>"}\n```\n'
                    "Nothing else.")
            result_msg += "\n\n" + nudge
            transcript.steps.append(StepRecord(kind="note", content="harness: nudge (no edits yet)"
                                               if _edits_made == 0 else "harness: check-spin nudge"))

        if reps >= 3:
            result_msg += (f"\n\n[!] You have run this exact action {reps} times and gotten "
                           "the same result. It is not working -- do something different: "
                           "a different tool, a different path, or list_dir to see what exists.")

        # Phase gate (#2): the editing tools open once the agent has
        # actually looked at the code.
        if (phase_gate and result.ok and "write_file" not in toolhost.allowed
                and call.name in ("repo_map", "read_file", "read_files", "view_file", "find_symbol", "find_callers", "lsp_definition", "lsp_references", "lsp_diagnostics", "grep", "git_diff")):
            toolhost.unlock_all()
            if not static_system:
                system, _ = _assemble_system(task, facts, skills, toolhost)
            result_msg += "\n\n(editing tools are now available: write_file, edit_file, multi_edit, revert_to_best)"

        # Reflection nudge (#7): after a failing test run, make the model
        # diagnose before its next edit instead of flailing. Cheap -- a
        # prompt nudge, not an extra model call.
        if (call.name == "run_shell" and not result.ok
                and re.search(r"\b(FAILED|failed|assert|Error)\b|error:|(?<!\w)e: ", result.output)):
            result_msg += ("\n\nThe check is still failing. Before editing again, "
                           "say in ONE sentence what this specific failure tells you, "
                           "then make the smallest fix for it.")

        messages.append({"role": "user", "content": result_msg})

        # Auto-run the check right after a successful edit (Aider's pattern):
        # the next turn starts from the fresh, real failure instead of the
        # model burning a step to re-run pytest itself. pytest tasks only.
        if _auto_check and result.ok and call.name in _EDIT_TOOLS:
            ac = toolhost.run(ToolCall(name="run_shell", args={"cmd": _check_cmd}))
            _step_n += 1
            _checks_since_edit = 1
            _edits_at_last_check = _edits_made
            transcript.steps.append(StepRecord(
                kind="tool", tool_name="run_shell", tool_args={"cmd": _check_cmd},
                tool_result=ac.output, content=("ok" if ac.ok else "error")))
            if snapshotting:
                pass
            _lbl = ("all green" if ac.ok else
                    "still red -- read the FIRST failure and fix that one line next")
            messages.append({"role": "user", "content":
                f"AUTO-CHECK after your edit ({_lbl}):\n{ac.output}"})

            # Tunnel-vision & regression guard: warn immediately if an edit broke
            # previously passing tests (offer undo_last), or looped on one file.
            pc = _parse_pytest_pass_count(ac.output)
            _path = str(call.args.get("path", "")) if isinstance(call.args, dict) else ""
            if pc >= 0 and _best_pass > 0 and pc < _best_pass:
                messages.append({"role": "user", "content":
                    f"REGRESSION: passing tests dropped from {_best_pass} down to {pc} "
                    "after your last edit. Fix the regression or run revert_to_best / undo_last to revert cleanly."})
            _emit("auto_check", f"passed={pc}" if pc >= 0 else _lbl, ok=ac.ok)
            if pc > _best_pass:
                _best_pass = pc
                _file_edits.clear()
                if snapshotting:
                    _git(repo_path, "tag", "-f", "magic-best")
            elif _path:
                _file_edits[_path] = _file_edits.get(_path, 0) + 1
                if _file_edits[_path] >= 3:
                    messages.append({"role": "user", "content":
                        f"STOP editing `{_path}` -- {_file_edits[_path]} edits and the "
                        "pass count has not changed. That function may already be right, "
                        "or the bug is elsewhere. Run the check, look at a DIFFERENT "
                        "failing test, and fix THAT function instead."})
                    _file_edits[_path] = 0
                    transcript.steps.append(StepRecord(
                        kind="note", content=f"harness: pushed off {_path} (no progress)"))

        # (context hygiene is handled at the top of the loop by
        # _condense_messages -- HARNESS-SURVEY #7 -- which folds the middle
        # into a trajectory digest instead of raw-dropping it.)
    else:
        transcript.final_message = (
            (_partial_readonly_summary(transcript, "step budget reached")
             if (readonly and on_done is not None) else None)
            or "(gave up: step budget exhausted)"
        )
    if checkpoint:
        clear_checkpoint(repo_path, task.id)

    # §4 "invoke": a skill counts as used if the agent named it OR clearly
    # followed one of its concrete steps -- a 7B rarely types the card name.
    model_text = "\n".join(s.content for s in transcript.steps if s.kind == "model").lower()
    invoked: set[str] = set()
    for s in skills:
        if s.id not in available_skill_ids:
            continue
        # (a) the model named the card, or paraphrased a step closely enough
        if s.name.lower() in model_text:
            invoked.add(s.id)
            continue
        phrases = [str(st).lower() for st in (s.procedure or []) if len(str(st)) >= 14]
        if any(ph in model_text for ph in phrases):
            invoked.add(s.id)
            continue
        # (b) a 7B rarely cites a card. If a skill was a HIGH-confidence
        # match for this task (its regex trigger fired) and it was loaded
        # into context, count it as in play -- update_records still decides
        # win vs loss from the score. Without this, skills_invoked is almost
        # always empty and nothing ever promotes.
        if _skill_score(s, task) >= 6:
            invoked.add(s.id)
    transcript.skills_invoked = sorted(invoked)
    transcript._telemetry = {
        "prefix_cache_hits": _prefix_hits,
        "prefix_cached_tokens": _prefix_cached_tokens,
        "think": bool(think),
        "static_system": bool(static_system),
        "unclear_turns": _unclear_turns,
        "time_budget_exhausted": _time_budget_hit,
    }
    return transcript
