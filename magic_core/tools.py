"""
Declarative Tool Schema/Executor framework -- the single source of truth
for Magic's action surface.

Before this module, one action (e.g. "reboot") was described in THREE
places that had to be kept in sync by hand: intent.py's classifier-prompt
bullet list, intent.py's MUTATING_ACTIONS/READ_ONLY_ACTIONS sets, and
actions.py's if/elif dispatch chain. Forgetting one when adding a new
action was an easy, silent bug. Now each action is one Tool entry here;
intent.py generates its prompt text and mutating-action set FROM this
registry instead of hand-maintaining its own copies, and actions.py's
execute() is a thin lookup into it.

Handlers are moved verbatim from actions.py's old if/elif bodies -- they
still call straight through to the SAME underlying functions (root_exec,
sandbox, snapshots, self_improve, build_project, script_edit) that the
old slash commands used. This is deliberately a reorganization of that
existing, already-reviewed machinery, not a second implementation of it.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from . import build_project
from . import root_exec, script_edit, self_improve, snapshots
from . import receipt as receipt_mod
from . import service_control
from . import update_check as update_check_mod
from .guardrails_config import get_guardrails
from .registry import ModelRegistry
from .router import Router
from .sandbox import SandboxResult, SecureExecutionSandbox

Handler = Callable[[dict[str, Any], "ExecContext"], Awaitable[dict[str, Any]]]


@dataclass
class ExecContext:
    """Everything a tool handler needs to actually do its work -- the
    same three things actions.execute() used to take as separate
    positional args."""
    router: Router
    registry: ModelRegistry
    project_root: str
    history: str = ""   # rendered recent conversation, for tools that need context (web_search)
    conversation_key: str = "default"


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Handler
    destructive: bool = False
    # False for actions the classifier must never guess at directly
    # (currently just apply_updates -- see its registration below for why).
    classifier_visible: bool = True
    # Roadmap #104: what kind of thing this tool can touch, so a single
    # choke point (actions.execute()) can decide what needs an audit-log
    # entry without every handler remembering to call mutation_log itself.
    #   read_only       -- looks, never changes anything (web_search, snapshots)
    #   mutates_magic -- changes Magic's own repo (self_edit) -- already
    #                      gated by the two-reviewer gate, git-committed,
    #                      trivially revertible
    #   mutates_external -- changes something outside Magic's own repo:
    #                      the user's filesystem, the desktop OS, a running
    #                      service (run_command, script_fix, build_project,
    #                      reboot, rollback, apply_updates)
    capability: str = "read_only"
    # Optional startup/call availability check & uniform pre/post hooks.
    check_fn: Optional[Callable[[], bool]] = None
    pre_hook: Optional[Callable[[dict[str, Any], "ExecContext"], Optional[str]]] = None
    post_hook: Optional[Callable[[dict[str, Any], "ExecContext", dict[str, Any]], dict[str, Any]]] = None


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def get(self, name: str) -> Optional[Tool]:
        return self._tools.get(name)

    def all(self) -> list[Tool]:
        return list(self._tools.values())

    def is_available(self, name: str) -> bool:
        t = self._tools.get(name)
        if t is None:
            return False
        if t.check_fn is None:
            return True
        try:
            return bool(t.check_fn())
        except Exception:
            return False

    def available(self) -> list[Tool]:
        return [t for t in self._tools.values() if self.is_available(t.name)]

    def list_schemas(self) -> list[dict[str, Any]]:
        """OpenAI-function-calling-shaped tool definitions, for anything
        that wants real model-driven tool calling later instead of (or
        alongside) intent.py's classify-then-map approach."""
        return [
            {
                "name": t.name,
                "description": t.description,
                "parameters": t.parameters,
            }
            for t in self._tools.values()
        ]


def _review_models(ctx: "ExecContext") -> tuple[str, str]:
    """Two GENUINELY DIFFERENT reviewers for a build/self-edit patch.

    Before this, _tool_self_edit/_tool_build_project called _review_model()
    once and passed the SAME name as both reviewer_a and reviewer_b --
    the build pipeline's own API has two reviewer slots, but wiring them
    to one model meant "two reviewers" was really one opinion counted
    twice, not two independent checks. Confirmed live 2026-09-13: mickey
    caught Magic telling him "two other models review it" and asked
    whether that was actually true.

    No GPT here on purpose (mickey, same conversation): he doesn't want
    a running API cost for this. So the
    second reviewer is the biggest distinct LOCAL model instead --
    qwen2.5-coder-14b (a code-specialised 14B, with qwen2.5-14b as the
    fallback), kept registered specifically for build/fix
    battles "where agentic capability matters more than latency." Costs
    a model swap (VRAM governor unloads/reloads around it, same as any
    other battle), not a subscription.

    Degrades to one real reviewer counted twice only when nothing else
    distinct is actually available (e.g. gemini down AND qwen2.5-14b
    unregistered) -- an honest fallback, not a silent lie about it."""
    def _has(name: str) -> bool:
        # the registry raises KeyError for an unregistered name; some test
        # doubles return None instead -- treat both as "not registered"
        try:
            return ctx.registry.get(name) is not None
        except KeyError:
            return False
    # Preference order for two DISTINCT reviewers. Gemini first while we
    # still have it; then the two local 14B specialists (code-reviewer +
    # general), which gives a genuine two-model gate with NO cloud API
    # -- the R2 milestone. The primary is the last resort only, because in a
    # self-edit it's the author of the patch, so it's a weak reviewer of its
    # own work. Degrades to one model counted twice only when nothing else
    # distinct exists (an honest fallback, not a silent lie about it).
    primary = ctx.registry.primary_model_name()
    # MAGIC_LOCAL_REVIEW=1 forces the local-only gate even while Gemini is
    # still registered, so the local-only review path (R2) can be
    # exercised and trusted before Gemini is actually removed.
    import os as _os
    local_only = _os.environ.get("MAGIC_LOCAL_REVIEW") == "1"
    # Opt-in cloud coding review (cloud_coding_config mode review_only/assist):
    # review on the zero-VRAM cloud head instead of swapping Gemma 4 out for
    # the local 14B reviewers. Second slot = another cloud head, else Gemini
    # (also zero VRAM); review.py falls back to the local 14B if a cloud
    # reviewer is unreachable. MAGIC_LOCAL_REVIEW=1 still forces local-only.
    if not local_only:
        try:
            from . import cloud_assist as _ca
            cloud = _ca.review_heads(ctx.registry, getattr(ctx, "project_root", None))
        except Exception:
            cloud = []
        if cloud:
            second = cloud[1] if len(cloud) > 1 else ("gemini" if _has("gemini") else cloud[0])
            return cloud[0], second
    pref = (["qwen2.5-coder-14b", "qwen2.5-14b", primary] if local_only
            else ["gemini", "qwen2.5-coder-14b", "qwen2.5-14b", primary])
    seen = []
    for n in pref:
        if n and n not in seen and _has(n):
            seen.append(n)
    if not seen:
        return "gemini", "gemini"
    if len(seen) == 1:
        return seen[0], seen[0]
    return seen[0], seen[1]


def _fmt_exec(result: SandboxResult) -> str:
    """One shape for both sandboxed and root command output -- mirrors
    what the /admin/execute route already returns to the phone."""
    parts = [f"exit {result.exit_code}" + (" (timed out)" if result.timed_out else "")]
    for text in (result.stdout, result.stderr):
        text = (text or "").strip()
        if text:
            parts.append(text)
    return "\n".join(parts).strip()


# ------------------------------------------------------------- handlers

async def _tool_update_check(args: dict[str, Any], ctx: ExecContext) -> dict[str, Any]:
    # run_check() shells out (checkupdates) and makes HTTP calls -- off the
    # event loop so it can't stall every other request/stream for ~20s.
    result = await asyncio.to_thread(update_check_mod.run_check)
    if not result.get("ok"):
        return {"answer": result.get("error", "Couldn't check updates."), "action": "update_check", "ok": False}
    return {
        "answer": result.get("summary", ""),
        "action": "update_check",
        "ok": True,
        # Server.py reads this to decide whether to chain a follow-up
        # "want me to actually install these?" confirmation -- see
        # _handle_possible_action. Empty when nothing's pending, so
        # that chaining only happens when there's something to apply.
        "pending_updates": result.get("pending", []),
    }


async def _tool_apply_updates(args: dict[str, Any], ctx: ExecContext) -> dict[str, Any]:
    # checkupdates (used by update_check) never touches the real pacman
    # database -- this is the one place that actually changes anything,
    # hence why it's a separate mutating action requiring its own
    # confirmation rather than update_check just doing this itself.
    # --noconfirm is required, not optional: pacman's own "Proceed?
    # [Y/n]" prompt has no way to be answered through a non-interactive
    # pipe (same reasoning as the rest of this project's admin commands).
    result = await root_exec.run_as_root("pacman -Syu --noconfirm", ctx.project_root, timeout=1800)
    receipt = receipt_mod.for_updates(result.exit_code, result.timed_out, result.stdout, result.stderr)
    if result.ok:
        return receipt_mod.attach(
            {"answer": f"Updated.\n\n{_fmt_exec(result)}", "action": "apply_updates", "ok": True}, receipt)
    return receipt_mod.attach(
        {"answer": f"Update failed: {_fmt_exec(result)}", "action": "apply_updates", "ok": False}, receipt)


async def _tool_snapshots(args: dict[str, Any], ctx: ExecContext) -> dict[str, Any]:
    ok, result = await snapshots.list_snapshots(ctx.project_root)
    if not ok:
        return {"answer": f"Couldn't list snapshots: {result}", "action": "snapshots", "ok": False}
    if not result:
        return {"answer": "No snapshots found.", "action": "snapshots", "ok": True}
    lines = "\n".join(
        f"  {s['number']}  {s['date']}  {s['description']}" for s in result
    )
    return {"answer": lines, "action": "snapshots", "ok": True}


async def _tool_rollback(args: dict[str, Any], ctx: ExecContext) -> dict[str, Any]:
    number = str(args.get("number") or "").strip()
    if not number:
        return {"answer": "Which snapshot number should I roll back to?", "action": "rollback", "ok": False}
    ok, message = await snapshots.rollback_to(number, ctx.project_root)
    return receipt_mod.attach({"answer": message, "action": "rollback", "ok": ok},
                              receipt_mod.for_rollback(number, ok, message))


async def _tool_reboot(args: dict[str, Any], ctx: ExecContext) -> dict[str, Any]:
    # `systemctl reboot` is the same command the /admin/reboot route
    # uses, and it's covered by the NOPASSWD sudoers rule install-all.sh
    # sets up -- so this works even with no cached sudo password.
    result = await root_exec.run_as_root("systemctl reboot", ctx.project_root)
    receipt = receipt_mod.for_reboot(result.exit_code)
    if result.ok:
        return receipt_mod.attach({
            "answer": "Rebooting now -- it should come back up and reconnect on its own.",
            "action": "reboot",
            "ok": True,
        }, receipt)
    # A dropped connection mid-reboot is the expected good outcome, not
    # a failure worth alarming over (same reasoning as the /admin/reboot
    # route and SettingsActivity.triggerReboot).
    return receipt_mod.attach({
        "answer": "Reboot request sent -- if it went through, the desktop is on its way down.",
        "action": "reboot",
        "ok": True,
    }, receipt)


async def _tool_web_search(args: dict[str, Any], ctx: ExecContext) -> dict[str, Any]:
    from . import autoresearch
    from .magic import grounding, reply as reply_mod

    query = str(args.get("query") or "").strip()
    if not query:
        return {"answer": "What do you want me to search for?", "action": "web_search", "ok": False}
    # Run through autoresearch.gather() so explicit search/look-up/latest tool
    # calls enforce the exact same anti-bot, Tier-3 spam, snippet/evidence length,
    # query-aware page fetch, and entity-overlap gates as auto-researched chat.
    sources, evidence = await autoresearch.gather(
        query, limit=5, history=getattr(ctx, "history", ""), force=True,
    )
    if not sources or not evidence or autoresearch.is_no_source(evidence):
        return {
            "answer": (
                f'No results for "{query}" -- I couldn\'t find a usable source to verify that '
                "(either nothing reliable came back or the desktop's internet is down)."
            ),
            "action": "web_search",
            "ok": False,
        }

    # Synthesize a spoken answer grounded in the vetted results, strip any
    # leaked <think> tags, and run web fact-check + figure honesty checks.
    answer = ""
    prompt = (
        autoresearch.date_note()
        + "\n"
        + evidence[:6500]
        + "\n\nUsing ONLY those results, answer naturally and directly without meta-openers "
        'like "Based on the search results" or "According to the search results" '
        "(source attribution is attached automatically): "
        + query
    )
    try:
        res = await ctx.router.route("magic", prompt, max_tokens=512, temperature=0.3)
        raw_ans = (getattr(res, "text", "") or "") if getattr(res, "ok", True) else ""
        answer = reply_mod._strip_think(raw_ans)
    except Exception:
        answer = ""
    if not answer:
        lines = [
            f"{i + 1}. {s.get('title', '')}\n   {s.get('url', '')}"
            for i, s in enumerate(sources)
        ]
        return {"answer": "\n\n".join(lines), "action": "web_search", "ok": True, "web": sources}
    unsup = await reply_mod._web_fact_check(answer, evidence, query, registry=getattr(ctx, "registry", None))
    if unsup:
        answer += grounding.web_caveat(unsup)
    figs = autoresearch.unverified_figures(answer, evidence)
    if figs:
        answer += autoresearch.figures_caveat(figs)
    answer += autoresearch.footer(sources)
    return {"answer": answer, "action": "web_search", "ok": True, "web": sources}


async def _tool_web_fetch(args: dict[str, Any], ctx: ExecContext) -> dict[str, Any]:
    from . import web_search
    url = str(args.get("url") or "").strip()
    if not url:
        return {"answer": "What URL should I read?", "action": "web_fetch", "ok": False}
    # off the event loop (requests.get blocks up to 12s); and fetch_text
    # returns a "[...]" placeholder on a bad URL / failed fetch / empty page,
    # so report ok honestly instead of always True.
    text = await asyncio.to_thread(web_search.fetch_text, url)
    # fetch_text's exact failure sentinels -- not a bare "[" (a real page can
    # start with "[Skip to content]" or a JSON array).
    ok = not text.startswith(("[not a valid URL]", "[couldn't fetch that page:",
                              "[no readable text on that page]"))
    return {"answer": text, "action": "web_fetch", "ok": ok}


async def _tool_run_command(args: dict[str, Any], ctx: ExecContext) -> dict[str, Any]:
    command = str(args.get("command") or "").strip()
    if not command:
        return {"answer": "What command do you want me to run?", "action": "run_command", "ok": False}
    from . import hooks as hooks_mod
    dec = await hooks_mod.async_authorize_pre_tool(
        "run_command",
        {"command": command, "as_root": bool(args.get("as_root"))},
        root=ctx.project_root,
    )
    if not dec.allowed:
        return {"answer": dec.reason or "Blocked by pre_tool hook.", "action": "run_command", "ok": False}
    if bool(args.get("as_root")):
        result = await root_exec.run_as_root(command, ctx.project_root)
    else:
        sandbox = SecureExecutionSandbox(str(Path.home()), timeout_seconds=120)
        result = await sandbox.run_safe_command(command)
    return receipt_mod.attach(
        {"answer": _fmt_exec(result), "action": "run_command", "ok": result.ok},
        receipt_mod.for_command(command, result.exit_code, result.timed_out, result.stderr,
                                as_root=bool(args.get("as_root"))))


def _service_not_allowed(ctx: ExecContext, name: str, action: str) -> dict[str, Any]:
    allowed = service_control.allowed_names(ctx.project_root)
    listed = ", ".join(allowed) if allowed else "nothing yet -- config/models.yaml's service_control: list is empty"
    return {
        "answer": f"\"{name}\" isn't on the allow-list, so I won't touch it. Allowed: {listed}.",
        "action": action,
        "ok": False,
    }


async def _tool_service_status(args: dict[str, Any], ctx: ExecContext) -> dict[str, Any]:
    name = str(args.get("name") or "").strip()
    if not name:
        return {"answer": "Status on what -- which service/container?", "action": "service_status", "ok": False}
    from . import override_session
    resolved = service_control.resolve_unit(ctx.project_root, name, allow_any=override_session.is_active())
    if resolved is None:
        return _service_not_allowed(ctx, name, "service_status")
    kind, canonical = resolved
    result = await service_control.get_status(kind, canonical)
    return {"answer": _fmt_exec(result), "action": "service_status", "ok": result.ok}


async def _tool_service_restart(args: dict[str, Any], ctx: ExecContext) -> dict[str, Any]:
    name = str(args.get("name") or "").strip()
    if not name:
        return {"answer": "Restart what -- which service/container?", "action": "service_restart", "ok": False}
    from . import override_session
    resolved = service_control.resolve_unit(ctx.project_root, name, allow_any=override_session.is_active())
    if resolved is None:
        return _service_not_allowed(ctx, name, "service_restart")
    kind, canonical = resolved
    result = await service_control.restart(kind, canonical)
    # Post-condition (proposal O5): don't take the restart's exit code as
    # proof -- look at the service a few seconds later, so a container
    # that crash-loops right after a "successful" restart is caught.
    status_ok, status_out = None, ""
    if result.ok:
        import asyncio
        await asyncio.sleep(SERVICE_SETTLE_SECONDS)
        try:
            status = await service_control.get_status(kind, canonical)
            status_ok, status_out = status.exit_code in (0, 3), status.stdout
        except Exception:
            status_ok = False
        if status_ok and canonical == _SERVICE_HEALTH_UNIT:
            import urllib.request
            def _probe():
                with urllib.request.urlopen(_SERVICE_HEALTH_URL, timeout=_SERVICE_HEALTH_TIMEOUT_S) as resp:
                    return resp.status
            try:
                code = await asyncio.to_thread(_probe)
                if code < 200 or code >= 300:
                    status_ok = False
                    status_out = f"{status_out}\nhealth check failed: HTTP {code}".strip()
            except Exception as e:
                status_ok = False
                status_out = f"{status_out}\nhealth check unreachable: {type(e).__name__}".strip()
    command = (f"docker restart {canonical}" if kind == "docker"
               else f"systemctl --user restart {canonical}")
    receipt = receipt_mod.for_service_restart(canonical, kind, command, result.exit_code,
                                              result.timed_out, result.stderr, status_ok, status_out)
    ok = bool(result.ok and (status_ok is not False) and receipt.status != receipt_mod.FAILED)
    return receipt_mod.attach({"answer": _fmt_exec(result), "action": "service_restart", "ok": ok},
                              receipt)


_SC_CFG = get_guardrails()["hard_gates"]["service_control"]
# how long to let a restarted service settle before checking it
SERVICE_SETTLE_SECONDS = float(_SC_CFG["restart_settle_s"])
_SERVICE_HEALTH_URL = str(_SC_CFG["health_url"])
_SERVICE_HEALTH_UNIT = str(_SC_CFG["health_target_unit"])
_SERVICE_HEALTH_TIMEOUT_S = float(_SC_CFG["health_timeout_s"])


def _approvers(result: dict[str, Any]) -> list[str]:
    """Reviewers that approved, in order, without repeats."""
    seen: list[str] = []
    for round_ in result.get("review_history") or []:
        name = round_.get("reviewer")
        if round_.get("approved") and name and name not in seen:
            seen.append(name)
    return seen


def _last_review_feedback(result: dict[str, Any]) -> str:
    """"Didn't apply it: gemini and qwen2.5-14b did not both approve
    within 4 rounds" told mickey THAT it failed but never WHY -- the
    real reviewer feedback was sitting unused in result["review_history"]
    the whole time. Appends the last round's actual feedback text, if
    there was any, so a rejection carries real information instead of
    just a dead end."""
    history = result.get("review_history") or []
    for round_ in reversed(history):
        feedback = (round_.get("feedback") or "").strip()
        if feedback and not round_.get("approved"):
            return f"\n\nLast feedback ({round_.get('reviewer', 'reviewer')}): {feedback}"
    return ""


async def _tool_self_edit(args: dict[str, Any], ctx: ExecContext) -> dict[str, Any]:
    goal = str(args.get("goal") or "").strip()
    if not goal:
        return {"answer": "What do you want me to change about myself?", "action": "self_edit", "ok": False}
    from . import hooks as hooks_mod
    dec = await hooks_mod.async_authorize_pre_tool("self_edit", {"goal": goal}, root=ctx.project_root)
    if not dec.allowed:
        return {"answer": dec.reason or "Blocked by pre_tool hook.", "action": "self_edit", "ok": False}
    # Just the primary, not every registered model -- confirmed live
    # 2026-09-20: propose_patch() broadcasts to every name in this list
    # (2 local GGUFs, each needing its own VRAM swap, plus 2 API calls),
    # THEN does a SEPARATE model call to merge all 4 proposals into one
    # diff -- repeated up to 3 times before falling back to a teacher
    # call. A real test with a small, well-specified goal was still
    # stuck 20+ minutes in before this fix, with zero successful
    # self-edits anywhere in this project's actual history (no
    # "self-improve (...)" commit, no magic@localhost committer, ever).
    # build_project's own call site already had this exact fix (see its
    # own comment: "broadcasting... would mean loading each one in turn
    # ... the same 'took hours' problem") -- it just never got ported
    # to self_edit until now. The two-reviewer gate right below is the
    # real quality check; the proposal itself doesn't need to also be
    # an ensemble.
    primary_name = ctx.registry.primary_model_name()
    model_names = [primary_name] if primary_name else [
        n for n in ctx.registry.names() if ctx.registry.get(n).info.kind != "persona"
    ]
    reviewer_a, reviewer_b = _review_models(ctx)
    result = await self_improve.run_self_edit(
        ctx.router, ctx.project_root, goal, model_names,
        reviewer_a=reviewer_a, reviewer_b=reviewer_b,
        run_tests=True, teacher_model=reviewer_a,
        consult_models=ctx.registry.consult_models(),
    )
    if result.get("applied"):
        files = result.get("files_changed") or []
        receipt = receipt_mod.for_code_change(
            "self_edit", f"Changed my own code ({len(files)} file{'s' if len(files) != 1 else ''})",
            files, result.get("checks"), approved_by=_approvers(result),
            extra_evidence=(["committed to git, so it can be undone"] if result.get("committed")
                            else ["NOT committed: " + str(result.get("warning") or "commit failed")]),
            run_hint="the changed code")
        receipt.unknown.append("it isn't live until Magic restarts")
    if result.get("applied") and result.get("committed"):
        post_dec = hooks_mod.run_post_tool("self_edit", {"files": files}, root=ctx.project_root)
        fb = f"\n\n{post_dec.feedback}" if post_dec.feedback else ""
        verdict = f"\n{result['verdict']}" if result.get("verdict") else ""
        return receipt_mod.attach({
            "answer": f"Done -- {result.get('commit_message')}\nFiles changed: {result.get('files_changed')}{verdict}{fb}",
            "action": "self_edit",
            "ok": True,
        }, receipt)
    if result.get("applied"):
        post_dec = hooks_mod.run_post_tool("self_edit", {"files": files}, root=ctx.project_root)
        fb = f"\n\n{post_dec.feedback}" if post_dec.feedback else ""
        return receipt_mod.attach({
            "answer": f"Applied but not committed -- {result.get('warning')}{fb}",
            "action": "self_edit",
            "ok": True,
        }, receipt)
    return {"answer": f"Didn't apply it: {result.get('reason')}{_last_review_feedback(result)}",
            "action": "self_edit", "ok": False}


async def _tool_build_project(args: dict[str, Any], ctx: ExecContext) -> dict[str, Any]:
    name = str(args.get("name") or "").strip()
    goal = str(args.get("goal") or "").strip()
    if not goal:
        return {"answer": "What should I build?", "action": "build_project", "ok": False}
    safe_name = build_project.normalize_folder_name(name)
    if not safe_name:
        return {
            "answer": "What should I call the project folder? (letters, numbers, hyphens, underscores only)",
            "action": "build_project",
            "ok": False,
        }
    target_root = str(Path.home() / "Downloads" / safe_name)
    from . import hooks as hooks_mod
    dec = await hooks_mod.async_authorize_pre_tool(
        "build_project",
        {"name": name, "goal": goal, "path": target_root},
        root=ctx.project_root,
    )
    if not dec.allowed:
        return {"answer": dec.reason or "Blocked by pre_tool hook.", "action": "build_project", "ok": False}
    # Just the primary, not every registered model -- broadcasting a
    # build proposal to all 21+ would mean loading each one in turn on
    # this HDD before a single draft comes back, the same "took hours"
    # problem specialist routing already fixed for consults.
    primary_name = ctx.registry.primary_model_name()
    model_names = [primary_name] if primary_name else [
        n for n in ctx.registry.names() if ctx.registry.get(n).info.kind != "persona"
    ]
    # build_project only ever writes to this throwaway, revertible
    # ~/Downloads/ folder (its own git repo) -- mickey (2026-09-13)
    # decided the two-reviewer gate isn't worth the friction here, only
    # for self_edit (Magic rewriting its own live source, which keeps
    # it). teacher_model is unrelated to review -- it's the fallback
    # proposer when the local model(s) can't produce anything usable --
    # so it still reuses the same "best available" pick.
    teacher_model, _ = _review_models(ctx)
    result = await build_project.run_build(
        ctx.router, ctx.project_root, target_root, goal, model_names,
        teacher_model=teacher_model, skip_review=True,
        consult_models=ctx.registry.consult_models(),
        conversation_key=ctx.conversation_key,
        adversarial=True,
    )
    if result.get("applied"):
        files = result.get("files_changed") or []
        receipt = receipt_mod.for_code_change(
            "build", f"Wrote {len(files)} file{'s' if len(files) != 1 else ''} in ~/Downloads/{safe_name}/",
            files, result.get("checks"),
            extra_evidence=(["committed to git in that folder"] if result.get("committed")
                            else ["NOT committed: " + str(result.get("warning") or "commit failed")]),
            run_hint="the program")
    v_cmd = result.get("verify_command")
    v_rc = result.get("verify_exit_code")
    v_art = result.get("artifact_path")
    v_fixes = int(result.get("fix_attempts") or 0)
    verify_note = ""
    if v_cmd and v_cmd != "(none)":
        verify_note = f"\nVerify: `{v_cmd}` (exit {v_rc}, fixes={v_fixes})"
        if v_art:
            verify_note += f"\nArtifact: {v_art}"
    if result.get("deployed"):
        dep_target = result.get("deploy_target") or {}
        dep_cont = dep_target.get("container") or dep_target.get("target_dir") or "target"
        dep_status = "clean" if result.get("deploy_passed", True) else "errors detected"
        verify_note += f"\nDeploy: `{dep_cont}` ({dep_status})"
    if result.get("applied") and result.get("committed"):
        post_dec = hooks_mod.run_post_tool("build_project", {"files": files}, root=target_root)
        fb = f"\n\n{post_dec.feedback}" if post_dec.feedback else ""
        verdict = f"\n{result['verdict']}" if result.get("verdict") else ""
        return receipt_mod.attach({
            "answer": f"Built it in ~/Downloads/{safe_name}/ -- {result.get('commit_message')}\n"
                      f"Files: {result.get('files_changed')}{verify_note}{verdict}{fb}",
            "action": "build_project",
            "ok": True,
        }, receipt)
    if result.get("applied"):
        post_dec = hooks_mod.run_post_tool("build_project", {"files": files}, root=target_root)
        fb = f"\n\n{post_dec.feedback}" if post_dec.feedback else ""
        return receipt_mod.attach({
            "answer": f"Written to ~/Downloads/{safe_name}/ but not committed -- {result.get('warning')}{verify_note}{fb}",
            "action": "build_project",
            "ok": True,
        }, receipt)
    return {"answer": f"Didn't build it: {result.get('reason')}{verify_note}", "action": "build_project", "ok": False}


async def _tool_script_fix(args: dict[str, Any], ctx: ExecContext) -> dict[str, Any]:
    path = str(args.get("resolved_path") or "").strip()
    problem = str(args.get("problem") or "").strip()
    if not path:
        return {"answer": "Which file should I look at?", "action": "script_fix", "ok": False}
    if not problem:
        return {"answer": f"What's wrong with {Path(path).name}?", "action": "script_fix", "ok": False}

    try:
        refusal = script_edit.check_path_safety(path, project_root=ctx.project_root)
    except TypeError:
        refusal = script_edit.check_path_safety(path)
    if refusal:
        return {"answer": f"I won't touch that one: {refusal}", "action": "script_fix", "ok": False}

    from . import hooks as hooks_mod
    dec = await hooks_mod.async_authorize_pre_tool(
        "script_fix",
        {"path": path, "resolved_path": path, "problem": problem},
        root=ctx.project_root,
    )
    if not dec.allowed:
        return {"answer": dec.reason or "Blocked by pre_tool hook.", "action": "script_fix", "ok": False}

    model_names = [getattr(ctx.registry, "primary_model_name", lambda: None)() or "magic"]
    new_content = await script_edit.propose_fix(ctx.router, model_names, path, problem)
    result = await script_edit.apply_fix(
        path, new_content, verify_command=None,
        project_root=ctx.project_root, problem=problem,
    )
    if result.get("applied"):
        name = Path(path).name
        post_dec = hooks_mod.run_post_tool(
            "script_fix",
            {"path": path, "resolved_path": path},
            root=ctx.project_root,
        )
        fb = f"\n\n{post_dec.feedback}" if post_dec.feedback else ""
        receipt = receipt_mod.for_code_change(
            "script_fix", f"Rewrote {name}", [name],
            {"compiled": [name] if name.endswith(".py") else []},
            extra_evidence=[f"original backed up to {result.get('backup_path')}"],
            run_hint=name)
        return receipt_mod.attach({
            "answer": f"Changed {name}. Original backed up to {result.get('backup_path')}.{fb}",
            "action": "script_fix",
            "ok": True,
        }, receipt)
    return {"answer": f"Didn't change it: {result.get('reason')}", "action": "script_fix", "ok": False}


# --------------------------------------------------------------- registry

def rea_memory_exts() -> tuple:
    from .rea_memory import IMAGE_EXTS
    return IMAGE_EXTS


def _is_image_file(target: str) -> bool:
    from .rea_memory import is_image_bytes
    try:
        p = Path(target).expanduser()
        if not p.is_file():
            return False
        with open(p, "rb") as fh:
            return is_image_bytes(fh.read(64))
    except OSError:
        return False


async def _tool_inspect(args: dict[str, Any], ctx: ExecContext) -> dict[str, Any]:
    """Read-only reverse engineering / inspection of a file, APK, JS app, or URL
    via the real REA MCP server (`rea-agents`, with offline fallback when REA is
    not running). Observe-only: reads/decompiles, never runs the target."""
    from . import inspect as rev
    target = str(
        args.get("target") or args.get("path") or args.get("input_path") or args.get("url") or ""
    ).strip()
    explicit_tool = str(args.get("tool") or "").strip()
    if not target:
        return {"answer": "What should I inspect? A file path, an .apk, a JS/Electron app, or an https:// URL.",
                "action": "inspect", "ok": False}
    parsed_tool, clean_target = rev.parse_tool_and_target(target, explicit_tool)
    if parsed_tool:
        try:
            report = await asyncio.to_thread(
                rev.inspect_via_rea,
                clean_target,
                tool=parsed_tool,
                project_root=getattr(ctx, "project_root", None),
            )
            if report:
                return {"answer": report, "action": "inspect", "ok": True}
        except Exception as e:
            return {"answer": f"Couldn't inspect {clean_target!r}: {type(e).__name__}",
                    "action": "inspect", "ok": False}
        target = clean_target
    low = target.lower()
    is_dir = False
    try:
        is_dir = Path(target).expanduser().is_dir()
    except OSError:
        pass
    if (
        re.match(r"^https?://", target, re.I)
        or low.endswith((".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".asar", ".html", ".htm"))
        or is_dir
    ):
        fn = rev.inspect_site
    elif low.endswith(".apk"):
        fn = rev.inspect_apk
    elif low.endswith(rea_memory_exts()) or _is_image_file(target):
        root = getattr(ctx, "project_root", None)
        fn = lambda t, _r=root: rev.inspect_image(t, project_root=_r)  # noqa: E731
    else:
        fn = rev.inspect_file
    try:
        report = await asyncio.to_thread(fn, target)
    except Exception as e:
        return {"answer": f"Couldn't inspect {target!r}: {type(e).__name__}",
                "action": "inspect", "ok": False}
    return {"answer": report, "action": "inspect", "ok": True}


REGISTRY = ToolRegistry()

REGISTRY.register(Tool(
    name="web_search",
    description=(
        "search the live web for current/external information Magic cannot already know "
        '("what\'s the latest on X", news, prices, current events, docs for something new, '
        "anything time-sensitive or outside its own training). Different from `do` -- "
        "that only checks THIS desktop's own local state, never the internet. "
        'args: {"query": "<search query>"}'
    ),
    parameters={
        "type": "object",
        "properties": {"query": {"type": "string", "description": "search query"}},
        "required": ["query"],
    },
    handler=_tool_web_search,
    destructive=False,
    capability="read_only",
))

REGISTRY.register(Tool(
    name="inspect",
    description=(
        "read-only reverse-engineering / inspection of a FILE or native binary (ELF/PE/Mach-O), "
        "an Android APK, a JS/Electron/.NET/WASM app, or a website / URL the user points at -- "
        "powered by REA (rea.tools / rea-agents MCP server: analyze_javascript_application, "
        "inspect_apk_signature, inspect_android_package, inspect_binary_hardening, "
        "inspect_wasm_artifact, inspect_managed_artifact, etc., with offline fallback). "
        "OBSERVE-ONLY -- it reads and decompiles the target, never executes or modifies it. "
        'Use for "what does this file/binary/app/site do", "is this apk safe", "inspect X", '
        '"reverse engineer X", "decompile/disassemble X". '
        'args: {"target": "<file/dir path, .apk, .js, .wasm, or https URL>", "tool": "<optional REA MCP tool name>"}'
    ),
    parameters={
        "type": "object",
        "properties": {
            "target": {"type": "string", "description": "a file/dir path, .apk, .js, .wasm, or https:// URL"},
            "tool": {"type": "string", "description": "optional specific REA MCP tool (e.g. analyze_javascript_application, inspect_apk_signature)"},
        },
        "required": ["target"],
    },
    handler=_tool_inspect,
    destructive=False,
    capability="read_only",
))

REGISTRY.register(Tool(
    name="web_fetch",
    description=(
        "read the actual text of one specific web page/URL -- typically after web_search turned "
        "up a promising result and the snippet alone isn't enough to answer accurately. "
        'args: {"url": "<the page URL>"}'
    ),
    parameters={
        "type": "object",
        "properties": {"url": {"type": "string", "description": "the page URL to read"}},
        "required": ["url"],
    },
    handler=_tool_web_fetch,
    destructive=False,
    capability="read_only",
))

REGISTRY.register(Tool(
    name="update_check",
    description="check whether OS/package updates are pending and whether they're safe.",
    parameters={"type": "object", "properties": {}, "required": []},
    handler=_tool_update_check,
    destructive=False,
    capability="read_only",
))

REGISTRY.register(Tool(
    name="apply_updates",
    description=(
        "install pending OS/package updates found by update_check. Synthesized as a "
        "chained follow-up confirmation once update_check finds real pending packages -- "
        "the classifier never outputs this directly (see server.py's _handle_possible_action), "
        "so it's excluded from the classifier prompt."
    ),
    parameters={
        "type": "object",
        "properties": {"pending": {"type": "array", "items": {"type": "string"}, "description": "package names pending update"}},
        "required": [],
    },
    handler=_tool_apply_updates,
    destructive=True,
    classifier_visible=False,
    capability="mutates_external",
))

REGISTRY.register(Tool(
    name="snapshots",
    description="list filesystem snapshots.",
    parameters={"type": "object", "properties": {}, "required": []},
    handler=_tool_snapshots,
    destructive=False,
    capability="read_only",
))

REGISTRY.register(Tool(
    name="rollback",
    description='roll back to a snapshot. args: {"number": "<snapshot number>"}',
    parameters={
        "type": "object",
        "properties": {"number": {"type": "string", "description": "snapshot number to roll back to"}},
        "required": ["number"],
    },
    handler=_tool_rollback,
    destructive=True,
    capability="mutates_external",
))

REGISTRY.register(Tool(
    name="reboot",
    description="reboot the desktop.",
    parameters={"type": "object", "properties": {}, "required": []},
    handler=_tool_reboot,
    destructive=True,
    capability="mutates_external",
))

REGISTRY.register(Tool(
    name="self_edit",
    description=(
        'change Magic\'s OWN code/behavior/capabilities ("add X to yourself", "you should be '
        'able to Y"). args: {"goal": "<what to change>"}'
    ),
    parameters={
        "type": "object",
        "properties": {"goal": {"type": "string", "description": "what to change about Magic's own code/behavior"}},
        "required": ["goal"],
    },
    handler=_tool_self_edit,
    destructive=True,
    capability="mutates_magic",
))

REGISTRY.register(Tool(
    name="script_fix",
    description=(
        'edit, update, modify, add to, or fix a file, config, script, or compose file (e.g. '
        'docker-compose.yml, .py, .sh, .yaml) that is NOT Magic\'s own code. args: '
        '{"file_hint": "<name, path, or description of the file>", "problem": "<what to change or fix>"}'
    ),
    parameters={
        "type": "object",
        "properties": {
            "file_hint": {"type": "string", "description": "name or description of the file"},
            "problem": {"type": "string", "description": "what's wrong"},
            "resolved_path": {"type": "string", "description": "resolved absolute path, filled in by actions.prepare()"},
        },
        "required": ["file_hint", "problem"],
    },
    handler=_tool_script_fix,
    destructive=True,
    capability="mutates_external",
))

REGISTRY.register(Tool(
    name="build_project",
    description=(
        'build/create a NEW app, script, or project from scratch in its own new folder '
        '("build me an app that does X", "make a script that Y", "create a new project called Z"). '
        'Distinct from self_edit (Magic\'s own code only) and script_fix (fixing one existing file). '
        'args: {"name": "<short folder name: letters/numbers/hyphens/underscores only, no spaces or '
        'paths>", "goal": "<what to build>"}'
    ),
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "short folder name: letters/numbers/hyphens/underscores only"},
            "goal": {"type": "string", "description": "what to build"},
        },
        "required": ["goal"],
    },
    handler=_tool_build_project,
    destructive=True,
    capability="mutates_external",
))

REGISTRY.register(Tool(
    name="run_command",
    description=(
        'run a shell command on the desktop that actually accomplishes what the user asked. args: '
        '{"command": "<the real, complete shell command>"}. The command must be something that would '
        'actually work if typed into a terminal -- "restart docker" (the daemon itself) means '
        '{"command": "systemctl restart docker"}, NOT {"command": "docker"}; "how much disk space is '
        'left" means {"command": "df -h"}, NOT {"command": "disk"}. Never output a bare program/service '
        'name by itself as the whole command unless the user\'s request was literally just that '
        'program\'s name with no verb. For restarting or checking a specific named service/container '
        "(\"restart jellyfin\", \"is jellyseerr up\", \"restart robofuse\"), classify as "
        "service_restart/service_status instead of this -- classify it normally with the name "
        "filled in, don't switch to chat or answer conversationally instead."
    ),
    parameters={
        "type": "object",
        "properties": {
            "command": {"type": "string", "description": "the real, complete shell command"},
            "as_root": {"type": "boolean", "description": "run via sudo/root"},
        },
        "required": ["command"],
    },
    handler=_tool_run_command,
    destructive=True,
    capability="mutates_external",
))

async def _tool_service_stop(args: dict[str, Any], ctx: ExecContext) -> dict[str, Any]:
    name = str(args.get("name") or "").strip()
    if not name:
        return {"answer": "Stop/pause what -- which service/container?", "action": "service_stop", "ok": False}
    from . import override_session
    resolved = service_control.resolve_unit(ctx.project_root, name, allow_any=override_session.is_active())
    if resolved is None:
        return _service_not_allowed(ctx, name, "service_stop")
    kind, canonical = resolved
    result = await service_control.stop(kind, canonical)
    return {"answer": _fmt_exec(result), "action": "service_stop", "ok": result.ok}


async def _tool_service_start(args: dict[str, Any], ctx: ExecContext) -> dict[str, Any]:
    name = str(args.get("name") or "").strip()
    if not name:
        return {"answer": "Start what -- which service/container?", "action": "service_start", "ok": False}
    from . import override_session
    resolved = service_control.resolve_unit(ctx.project_root, name, allow_any=override_session.is_active())
    if resolved is None:
        return _service_not_allowed(ctx, name, "service_start")
    kind, canonical = resolved
    result = await service_control.start(kind, canonical)
    return {"answer": _fmt_exec(result), "action": "service_start", "ok": result.ok}


REGISTRY.register(Tool(
    name="service_status",
    description=(
        'check whether a specific named service/container is running ("is jellyfin up", "status '
        'of jellyseerr"). args: {"name": "<the service or container name>"}. Only works for names '
        "on the allow-list in config/models.yaml's service_control: block -- refuses anything else."
    ),
    parameters={
        "type": "object",
        "properties": {"name": {"type": "string", "description": "the service or container name"}},
        "required": ["name"],
    },
    handler=_tool_service_status,
    destructive=False,
    capability="read_only",
))

REGISTRY.register(Tool(
    name="service_restart",
    description=(
        'restart a specific named service/container ("restart jellyfin"). args: {"name": "<the '
        'service or container name>"}. Only works for names on the allow-list in config/models.yaml\'s '
        "service_control: block -- refuses anything else. Different from run_command: this is the "
        "scoped, audited path for a named service specifically -- prefer it over run_command "
        "whenever the request is \"restart X\" for something with a name."
    ),
    parameters={
        "type": "object",
        "properties": {"name": {"type": "string", "description": "the service or container name"}},
        "required": ["name"],
    },
    handler=_tool_service_restart,
    destructive=True,
    capability="mutates_external",
))

REGISTRY.register(Tool(
    name="service_stop",
    description=(
        'stop / pause a named service or container ("pause updates", "stop jellyfin"). '
        'args: {"name": "<service/container, or a friendly alias like \'updates\'>"}. Normally only '
        "allow-listed names; while override (sudo) is ON it can stop any of your own user "
        "units/containers, so \"pause updates\" stops magic-update.timer."
    ),
    parameters={"type": "object",
                "properties": {"name": {"type": "string", "description": "the service/container or a phrase"}},
                "required": ["name"]},
    handler=_tool_service_stop,
    destructive=True,
    capability="mutates_external",
))

REGISTRY.register(Tool(
    name="service_start",
    description=(
        'start / resume a named service or container ("start updates again", "start jellyfin"). '
        'args: {"name": "<service/container, or a friendly alias like \'updates\'>"}. Allow-listed names, '
        "plus any of your own user units/containers while override (sudo) is ON."
    ),
    parameters={"type": "object",
                "properties": {"name": {"type": "string", "description": "the service/container or a phrase"}},
                "required": ["name"]},
    handler=_tool_service_start,
    destructive=True,
    capability="mutates_external",
))


# ---- read-only file tools (the Read / list / grep surface) -------------------
async def _tool_read_file(args, ctx):
    from . import fs_tools, override_session
    path = str(args.get("path") or args.get("file") or "").strip()
    if not path:
        return {"answer": "Which file should I read?", "action": "read_file", "ok": False}
    r = fs_tools.read_file(path, ctx.project_root, allow_home=override_session.is_active())
    return {"answer": r.get("answer", ""), "action": "read_file", "ok": r.get("ok", False)}


async def _tool_list_dir(args, ctx):
    from . import fs_tools, override_session
    path = str(args.get("path") or args.get("dir") or "").strip()
    r = fs_tools.list_dir(path, ctx.project_root, allow_home=override_session.is_active())
    return {"answer": r.get("answer", ""), "action": "list_dir", "ok": r.get("ok", False)}


async def _tool_search_files(args, ctx):
    from . import fs_tools, override_session
    pattern = str(args.get("pattern") or args.get("query") or "").strip()
    subdir = str(args.get("path") or args.get("dir") or "").strip()
    r = fs_tools.search_files(pattern, ctx.project_root, subdir=subdir,
                              allow_home=override_session.is_active())
    return {"answer": r.get("answer", ""), "action": "search_files", "ok": r.get("ok", False)}


REGISTRY.register(Tool(
    name="read_file",
    description=(
        "read the contents of a text file on this box and show them "
        "(\"read config/models.yaml\", \"what's in that script\", \"show me the service file\"). "
        "Read-only. Jailed to the project and configured workspace roots (data/workspace_roots.json) "
        "by default; Override (sudo) widens it to your home. "
        "Secret files (.ssh, *.key, .env, anything credential-shaped) are refused. "
        'args: {"path": "<file path>"}'
    ),
    parameters={"type": "object",
                "properties": {"path": {"type": "string", "description": "file path to read"}},
                "required": ["path"]},
    handler=_tool_read_file,
    destructive=False,
    capability="read_only",
))

REGISTRY.register(Tool(
    name="list_dir",
    description=(
        "list the files and subfolders in a directory on this box "
        "(\"what's in ~/robofuse-stack\", \"list the scripts folder\"). Read-only, jailed like read_file. "
        'args: {"path": "<directory, or empty for the project root>"}'
    ),
    parameters={"type": "object",
                "properties": {"path": {"type": "string", "description": "directory path"}},
                "required": []},
    handler=_tool_list_dir,
    destructive=False,
    capability="read_only",
))

REGISTRY.register(Tool(
    name="search_files",
    description=(
        "search the files on this box for a regex/text pattern and show the matching lines "
        "(\"where is X defined\", \"grep the code for TODO\", \"find where we set the port\"). "
        "Read-only, jailed like read_file; skips .git/venv/node_modules and secret files. "
        'args: {"pattern": "<regex or text>", "path": "<optional subdir or workspace root to search in>"}'
    ),
    parameters={"type": "object",
                "properties": {"pattern": {"type": "string", "description": "regex or text to find"},
                               "path": {"type": "string", "description": "optional subdir or workspace root"}},
                "required": ["pattern"]},
    handler=_tool_search_files,
    destructive=False,
    capability="read_only",
))


async def _tool_find_files(args, ctx):
    from . import fs_tools, override_session
    name = str(args.get("name") or args.get("pattern") or args.get("query") or "").strip()
    subdir = str(args.get("path") or args.get("dir") or "").strip()
    r = fs_tools.find_files(name, ctx.project_root, subdir=subdir,
                            allow_home=override_session.is_active())
    return {"answer": r.get("answer", ""), "action": "find_files", "ok": r.get("ok", False)}


REGISTRY.register(Tool(
    name="find_files",
    description=(
        "find files by NAME on this box (\"find the config file\", \"where is reply.py\", "
        "\"locate every *.service file\"). A bare word matches *word*; wildcards work. "
        "Read-only, jailed like read_file. Use search_files instead to grep file CONTENTS. "
        'args: {"name": "<filename or glob>", "path": "<optional subdir>"}'
    ),
    parameters={"type": "object",
                "properties": {"name": {"type": "string", "description": "filename or glob"},
                               "path": {"type": "string", "description": "optional subdir"}},
                "required": ["name"]},
    handler=_tool_find_files,
    destructive=False,
    capability="read_only",
))


async def _tool_check_file(args, ctx):
    from . import diagnostics, fs_tools, override_session
    path = str(args.get("path") or args.get("file") or "").strip()
    p = fs_tools._resolve(path, ctx.project_root, allow_home=override_session.is_active()) if path else None
    if p is None:
        return {"answer": "Which file should I check? (must be in scope)",
                "action": "check_file", "ok": False}
    r = diagnostics.check_file(str(p))
    if not r.get("checker_ran"):
        return {"answer": f"No diagnostics checker for {path} (unknown language).",
                "action": "check_file", "ok": True}
    return {"answer": f"{path}: {diagnostics.summary(r)}",
            "action": "check_file", "ok": bool(r.get("ok"))}


REGISTRY.register(Tool(
    name="check_file",
    description=(
        "statically check a code file for errors WITHOUT running it -- syntax /"
        " parse errors, and lint problems when a linter is installed "
        "(\"does auth.py have errors\", \"check this script compiles\", \"lint config.json\"). "
        "Read-only, jailed like read_file. Python/JS/shell/JSON/YAML/XML/csproj. "
        'args: {"path": "<file path>"}'
    ),
    parameters={"type": "object",
                "properties": {"path": {"type": "string", "description": "file to check"}},
                "required": ["path"]},
    handler=_tool_check_file,
    destructive=False,
    capability="read_only",
))


async def _tool_session_search(args, ctx):
    from . import history as history_mod
    q = str(args.get("query") or args.get("q") or "").strip()
    if not q:
        return {"answer": "What keyword should I search past conversations for?",
                "action": "session_search", "ok": False}
    hits = history_mod.search_sessions(ctx.project_root, q, limit=5)
    if not hits:
        return {"answer": f"No past conversation turns matched {q!r}.",
                "action": "session_search", "ok": True}
    lines = [f"Past conversation matches for {q!r}:"]
    for h in hits:
        tag = "[archived] " if h.get("archived") else ""
        lines.append(f"- {tag}User: {h['user'][:140]}\n  Magic: {h['assistant'][:220]}")
    return {"answer": "\n".join(lines), "action": "session_search", "ok": True}


REGISTRY.register(Tool(
    name="session_search",
    description=(
        "search past/archived conversation turns in SQLite FTS5 by keyword "
        "(\"what did we decide earlier about X\", \"search earlier chat for Y\"). "
        'Read-only. args: {"query": "<keywords>"}'
    ),
    parameters={"type": "object",
                "properties": {"query": {"type": "string", "description": "keywords to search"}},
                "required": ["query"]},
    handler=_tool_session_search,
    destructive=False,
    capability="read_only",
))
