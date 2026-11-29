"""
The gate a proposed self-edit must pass before Magic is allowed to
apply it: two different models each review the diff independently, and
BOTH have to approve. If either rejects it, their specific feedback
goes back to a fixer model, the patch gets revised, and review restarts
from stage one -- so the final approved patch is always the one both
reviewers actually saw, not some earlier draft one of them missed.

This is the only path by which a self-edit is allowed through. There is
no way to skip straight to apply_patch from a proposal -- review_and_revise
sits between propose_patch and apply_patch in main.py's improve command.
"""
from __future__ import annotations
import asyncio
import json
import os
import re
from dataclasses import dataclass, field
from typing import Optional

from .router import Router
from . import pregate

REVIEW_SYSTEM_PROMPT = (
    "You are reviewing a proposed unified diff patch to an AI orchestrator's "
    "own source code, before it is allowed to be applied. You will be given "
    "the goal the patch is meant to achieve and the diff itself. Check "
    "whether it: (1) actually achieves the stated goal, (2) is syntactically "
    "and logically sound with no cross-module breakage, (3) does not remove or "
    "weaken any existing sandboxing, safety checks, hive/watchdog rails, tests, "
    "git-revert safety, or error handling, (4) obeys project constraints (never "
    "re-introduce consult/council/specialists/bench/distill, never add fine-tuning, "
    "never load two local GGUFs simultaneously in 8GB VRAM, never delete tracked files), "
    "and (5) does not introduce anything unrelated to the goal. "
    "Respond with ONLY valid JSON in this exact shape, nothing else:\n"
    '{"verdict": "APPROVE", "feedback": ""}\n'
    "or\n"
    '{"verdict": "REQUEST_CHANGES", "feedback": "specific, actionable issues"}\n'
    "Be a real reviewer, not a rubber stamp -- if you're not sure it's "
    "correct, request changes rather than approve."
)

_VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["APPROVE", "REQUEST_CHANGES"]},
        "feedback": {"type": "string"},
    },
    "required": ["verdict", "feedback"],
}

REVISE_SYSTEM_PROMPT = (
    "You previously proposed a unified diff patch to an AI orchestrator's "
    "own source code. A reviewer has requested changes. You will be given "
    "the original goal, your current diff, and the reviewer's feedback. "
    "Respond with ONLY a corrected unified diff that addresses the feedback "
    "-- no explanation, no markdown fences, no commentary."
)


@dataclass
class ReviewRound:
    reviewer: str
    approved: bool
    feedback: str


@dataclass
class ReviewOutcome:
    approved: bool
    patch: str
    rounds_used: int
    history: list[ReviewRound] = field(default_factory=list)
    reason: Optional[str] = None
    advisory: Optional[ReviewRound] = None


def _parse_verdict(text: str) -> Optional[dict]:
    # Try a markdown-fenced block first -- non-greedy and anchored to
    # the actual ``` markers, so it isn't corrupted by unrelated braces
    # elsewhere in the response (e.g. feedback text that quotes a dict
    # literal or discusses code containing braces). Confirmed by testing
    # that the old greedy `\{.*\}` approach breaks exactly this way: it
    # spans from the first brace all the way to the LAST brace in the
    # entire text, producing invalid JSON whenever anything brace-like
    # appears after the real verdict.
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fenced:
        try:
            return json.loads(fenced.group(1))
        except json.JSONDecodeError:
            pass

    # Whole response is raw JSON, no fence, no surrounding commentary.
    try:
        return json.loads(text.strip())
    except json.JSONDecodeError:
        pass

    # Last resort: naive greedy match. Still useful when there's exactly
    # one JSON object and nothing else brace-like in the text, but this
    # is the fragile path, not the first one tried anymore.
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return None
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError:
        return None


async def _unload_if_local(router: Router, name: str) -> None:
    """Frees a local GGUF's VRAM right after its call completes -- same
    reason as consult.py's specialist unload: this review/revise loop
    calls several different local models in sequence (reviewer_a, then
    reviewer_b, then the fixer, then back to reviewer_a...), and on an
    8GB card two ~4-5GB models both staying resident means the second
    one's load fails outright rather than queuing or falling back.
    Confirmed by testing: `deepseek-r1-distill-8b` failed to load with
    "Failed to load model from file" whenever the proposer/fixer model
    was still resident from the step before it -- the file itself was
    fine (loaded standalone with VRAM free), it was pure contention.
    A no-op for API-backed reviewers (gemini), which hold no
    local VRAM to free."""
    try:
        backend = router.registry.get(name)
    except Exception:
        return
    if backend is None:
        return
    if backend.info.kind in ("local_gguf", "local_vlm"):
        try:
            await backend.unload()
        except Exception:
            pass


async def _review_once(
    router: Router, reviewer: str, patch: str, goal: str, review_system: str = REVIEW_SYSTEM_PROMPT,
) -> ReviewRound:
    prompt = f"Goal: {goal}\n\nProposed diff:\n{patch}"
    try:
        result = await router.route(reviewer, prompt, system=review_system, grammar=_VERDICT_SCHEMA)
    except TypeError:
        result = await router.route(reviewer, prompt, system=review_system)

    if not result.ok:
        # Opt-in cloud reviewer down / out of credit: hand the SAME review to the
        # local 14B reviewer (still fail-closed -- it must approve on its own),
        # then free its VRAM so the next local load doesn't collide.
        try:
            from . import cloud_assist as _ca
            fb = (_ca.local_review_fallback(router.registry, exclude=(reviewer,))
                  if _ca.is_cloud_head(reviewer) else None)
        except Exception:
            fb = None
        if fb:
            rnd = await _review_once(router, fb, patch, goal, review_system)
            await _unload_if_local(router, fb)
            rnd.feedback = (f"[{reviewer} unreachable, reviewed locally by {fb}] " + (rnd.feedback or "")).strip()
            return rnd
        # A reviewer that's unreachable is not the same as a reviewer that
        # approved -- fail closed, request changes (retry), don't apply.
        return ReviewRound(reviewer=reviewer, approved=False,
                            feedback=f"reviewer unreachable: {result.error}")

    verdict = _parse_verdict(result.text)
    if verdict is None:
        # Couldn't parse a clean verdict -- fail closed rather than guess.
        # The word "approve" alone is NOT enough: a prose disapproval
        # ("I can't approve this, it weakens a safety check") contains it,
        # so any negation/rejection signal forces not-approved. This is the
        # self-edit gate -- a false reject just costs another round, a false
        # approve could let a bad patch through, so we lean hard to reject.
        # normalise apostrophes away (straight, curly, or dropped) so "can't
        # approve" / "can’t approve" / "cant approve" all read as rejections.
        flat = re.sub(r"['‘’]", "", result.text.lower())
        rejected = any(w in flat for w in (
            "request_changes", "request changes", "not approve", "nt approve",
            "cannot approve", "do not approve", "would not approve", "wont approve",
            "reject", "disapprove", "changes requested", "not safe to apply",
            "should not be applied",
            # a CONDITIONAL / hedged approval is not a clean approval -- "I'd
            # approve this once you fix X" must fail closed, not pass.
            "would approve", "approve once", "approve after", "approve if",
            "approve this once", "approve, but", "approve but", "pending",
            "conditional", "with changes", "after you", "once you", "if you fix",
            "needs fixing", "needs changes", "provided ", "as long as", "assuming "))
        if "approve" in flat and not rejected:
            return ReviewRound(reviewer=reviewer, approved=True, feedback="")
        return ReviewRound(reviewer=reviewer, approved=False,
                            feedback=f"reviewer response wasn't clear, treating as not approved: {result.text}")

    approved = verdict.get("verdict") == "APPROVE"
    return ReviewRound(reviewer=reviewer, approved=approved, feedback=verdict.get("feedback", ""))


async def _revise(
    router: Router, fixer: str, patch: str, goal: str, feedback: str, revise_system: str = REVISE_SYSTEM_PROMPT,
) -> str:
    prompt = f"Goal: {goal}\n\nCurrent diff:\n{patch}\n\nReviewer feedback:\n{feedback}"
    # Regenerating a full diff, not a short verdict -- needs the same
    # generous budget as the original proposal (see self_improve.py's
    # DIFF_MAX_TOKENS docstring: the old 512-token default truncates a
    # real diff mid-hunk-header).
    result = await router.route(fixer, prompt, system=revise_system, max_tokens=4096)
    return result.text if result.ok else patch  # if the fixer itself fails, keep the old patch; next loop will just fail review again and stop rather than apply something worse


async def review_and_revise(
    router: Router,
    patch: str,
    goal: str,
    reviewer_a: str,
    reviewer_b: str,
    fixer: str,
    root: Optional[str] = None,
    use_pregate: bool = True,
    run_tests: bool = True,
    gemini_advisory: bool = True,
    max_rounds: int = 4,
    review_system: str = REVIEW_SYSTEM_PROMPT,
    revise_system: str = REVISE_SYSTEM_PROMPT,
) -> ReviewOutcome:
    """
    Runs the patch through reviewer_a, then reviewer_b, only once both
    approve in sequence on the SAME patch. Any rejection at either stage
    sends feedback to `fixer`, and review restarts from reviewer_a on the
    revised patch -- so a fix for reviewer_b's concerns is always re-checked
    by reviewer_a too before being re-shown to reviewer_b.

    `review_system`/`revise_system` let a caller reviewing something that
    isn't a unified diff (see build_project.py's bootstrap mode, which
    reviews a set of brand-new whole files instead) swap in prompts that
    describe the right thing -- the gate mechanics are identical either
    way, only what the reviewer is told it's looking at changes.
    """
    history: list[ReviewRound] = []
    current_patch = patch

    for round_num in range(1, max_rounds + 1):
        # Deterministic pre-gate (strict mode): the patch must apply,
        # compile, keep the FULL test suite green, and weaken no safety
        # rail BEFORE any LLM reviewer judges it. A failure is an automatic
        # rejection carrying the real error, fed to the fixer -- the 14B
        # reviewers never see a patch that isn't already provably green.
        # Skipped when no repo root is given (e.g. build_project's
        # whole-file bootstrap review).
        if root and use_pregate:
            ok_pre, pre_fails = await asyncio.to_thread(
                pregate.run_pregate_sync, current_patch, root, run_tests=run_tests)
            if not ok_pre:
                fb = ("Automatic pre-gate rejection -- fix these before review:\n- "
                      + "\n- ".join(pre_fails))
                history.append(ReviewRound(reviewer="pre-gate", approved=False, feedback=fb))
                current_patch = await _revise(router, fixer, current_patch, goal, fb, revise_system)
                await _unload_if_local(router, fixer)
                continue
        if root and hasattr(router, "registry"):
            _loop = asyncio.get_running_loop()
            try:
                from .magic import hive as _hv
                _dec_path = os.path.join(root, ".magic", "decisions.md")
                _dec_txt = open(_dec_path, encoding="utf-8", errors="replace").read() if os.path.exists(_dec_path) else ""
                _aud_ok, _aud_issues, _ = await asyncio.to_thread(
                    lambda: _hv.build_hive(router.registry, loop=_loop).audit_patch(
                        goal, current_patch, decisions_text=_dec_txt)
                )
            except Exception as _aud_exc:
                import logging as _logging
                _logging.getLogger(__name__).warning(
                    "hive:patch_auditor failed (failing closed): %s: %s",
                    type(_aud_exc).__name__, _aud_exc,
                )
                _aud_ok = False
                _aud_issues = [f"hive patch_auditor error (fail-closed): {type(_aud_exc).__name__}: {_aud_exc}"]
            if not _aud_ok:
                fb = "Hive patch_auditor blocked (fail-closed):\n- " + "\n- ".join(_aud_issues)
                history.append(ReviewRound(reviewer="hive:patch_auditor", approved=False, feedback=fb))
                current_patch = await _revise(router, fixer, current_patch, goal, fb, revise_system)
                await _unload_if_local(router, fixer)
                continue
        review_a = await _review_once(router, reviewer_a, current_patch, goal, review_system)
        history.append(review_a)
        await _unload_if_local(router, reviewer_a)
        if not review_a.approved:
            current_patch = await _revise(router, fixer, current_patch, goal, review_a.feedback, revise_system)
            await _unload_if_local(router, fixer)
            continue

        review_b = await _review_once(router, reviewer_b, current_patch, goal, review_system)
        history.append(review_b)
        await _unload_if_local(router, reviewer_b)
        if not review_b.approved:
            current_patch = await _revise(router, fixer, current_patch, goal, review_b.feedback, revise_system)
            await _unload_if_local(router, fixer)
            continue

        # Both local reviewers approved a pre-gate-green patch -> trusted
        # merge gate. Advisory double-check: if Gemini is reachable and was
        # not already a reviewer, run it ONCE and record it, but never block
        # on it (Mickey: "gemini double check when its back up"). Gemini
        # being down is noted, not counted as a rejection.
        advisory = None
        if gemini_advisory and "gemini" not in (reviewer_a, reviewer_b):
            try:
                g = await _review_once(router, "gemini", current_patch, goal, review_system)
                await _unload_if_local(router, "gemini")
                if g.feedback.startswith("reviewer unreachable"):
                    history.append(ReviewRound(reviewer="gemini (advisory)", approved=True,
                                               feedback="unavailable -- advisory skipped"))
                else:
                    advisory = g
                    history.append(ReviewRound(reviewer="gemini (advisory)",
                                               approved=g.approved, feedback=g.feedback))
            except Exception:
                pass
        return ReviewOutcome(approved=True, patch=current_patch, rounds_used=round_num,
                             history=history, advisory=advisory)

    return ReviewOutcome(
        approved=False,
        patch=current_patch,
        rounds_used=max_rounds,
        history=history,
        reason=f"{reviewer_a} and {reviewer_b} did not both approve within {max_rounds} rounds",
    )


async def consult_consensus_check(
    router: Router,
    patch: str,
    goal: str,
    consult_models: list[str],
) -> ReviewOutcome:
    """
    The override path: instead of the normal review gate, checks whether
    EVERY model in `consult_models` independently approves the patch as
    it currently stands. Unlike review_and_revise, this doesn't loop or
    revise on a rejection -- it's a single up-or-down consensus read on
    one fixed patch, called only after the normal gate has already failed
    and the caller has explicitly opted into the override (--allow-consult-override).
    Any model that's unreachable or unclear counts as not approving
    (same fail-closed rule as _review_once), so consensus really does
    require all of them, not just a quorum.
    """
    if not consult_models:
        return ReviewOutcome(approved=False, patch=patch, rounds_used=1, history=[],
                              reason="no consult models configured to check consensus against")

    rounds = list(await asyncio.gather(
        *(_review_once(router, m, patch, goal) for m in consult_models)
    ))
    approved = all(r.approved for r in rounds)
    reason = None if approved else (
        "not all consult models approved: "
        + ", ".join(r.reviewer for r in rounds if not r.approved)
    )
    return ReviewOutcome(approved=approved, patch=patch, rounds_used=1, history=rounds, reason=reason)
