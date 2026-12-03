"""
Executes a classified Intent -- the bridge between "the user said
something in plain English" and the real machinery that does the work.

Kept separate from intent.py so that classification stays a pure,
easily-testable function of the message text, with no dependency on
sandboxes, sudo, or git. This module is where the side effects live.

The actual per-action logic lives in tools.py's ToolRegistry now (moved
there so intent.py, actions.py, and any future caller can all read the
same declarative Tool definitions instead of each hand-maintaining its
own copy of the action list). execute() below is just the lookup+call;
it still funnels into the SAME underlying functions the old slash
commands used (self_improve.run_self_edit, script_edit, snapshots,
update_check, sandbox/root_exec) via those Tool handlers -- nothing
about what runs or how carefully it's gated has changed.
"""
from __future__ import annotations

import contextlib
import contextvars
from typing import Any, Iterator, Optional

_CONVERSATION_KEY: contextvars.ContextVar[str] = contextvars.ContextVar(
    "_ACTIONS_CONVERSATION_KEY", default="default"
)


@contextlib.contextmanager
def conversation_scope(key: Optional[str]) -> Iterator[None]:
    """Bind the active conversation key for action execution without altering call signatures."""
    tok = _CONVERSATION_KEY.set(str(key or "default").strip() or "default")
    try:
        yield
    finally:
        _CONVERSATION_KEY.reset(tok)

from . import intent as intent_mod
from . import mutation_log
from . import tools
from .intent import Intent
from .registry import ModelRegistry
from .router import Router


def _action_context(tool, intent) -> str:
    """A stable, human-readable description of the step being attempted, used
    as the error-ledger key: the tool name plus its salient scalar args (the
    command / unit / path), so the same step fingerprints the same each time."""
    args = intent.args or {}
    salient = " ".join(str(v) for v in args.values() if isinstance(v, (str, int, float)))
    return f"{getattr(tool, 'name', '?')} {salient}".strip()


async def execute(
    intent: Intent,
    router: Router,
    registry: ModelRegistry,
    project_root: str,
    history: str = "",
    conversation_key: Optional[str] = None,
) -> dict[str, Any]:
    """Run an already-confirmed intent.

    Returns {"answer": <what to say back>, "action": <name>, "ok": bool}
    so callers can render it the same way they render a chat reply --
    the whole point is that doing something and saying something come
    back through one channel."""
    tool = tools.REGISTRY.get(intent.action)
    if tool is None:
        return {"answer": "", "action": "chat", "ok": True}
    conv_key = str(conversation_key or _CONVERSATION_KEY.get() or "default")
    ctx = tools.ExecContext(
        router=router,
        registry=registry,
        project_root=project_root,
        history=history,
        conversation_key=conv_key,
    )
    _check_fn = getattr(tool, "check_fn", None)
    if _check_fn is not None:
        try:
            avail = bool(_check_fn())
        except Exception:
            avail = False
        if not avail:
            return {"answer": f"{tool.name} isn't available on this machine right now.",
                    "action": tool.name, "ok": False}
    _pre_hook = getattr(tool, "pre_hook", None)
    if _pre_hook is not None:
        try:
            block_reason = _pre_hook(intent.args or {}, ctx)
        except Exception as e:
            block_reason = f"pre-check failed: {e}"
        if block_reason:
            return {"answer": block_reason, "action": tool.name, "ok": False}
    if tool.capability != "read_only" and tool.name not in ("run_command", "script_fix", "self_edit", "build_project"):
        try:
            from . import hooks as _hooks_mod
            _hdec = await _hooks_mod.async_authorize_pre_tool(tool.name, intent.args or {}, root=project_root)
            if not _hdec.allowed:
                return {"answer": _hdec.reason or f"Blocked by pre_tool hook.", "action": tool.name, "ok": False}
        except Exception:
            pass
    _ctx = _action_context(tool, intent)
    try:
        from . import error_ledger
        _pre = error_ledger.preflight_note(project_root, _ctx)
    except Exception:
        _pre = ""
    result = await tool.handler(intent.args or {}, ctx)
    _post_hook = getattr(tool, "post_hook", None)
    if _post_hook is not None and isinstance(result, dict):
        try:
            result = _post_hook(intent.args or {}, ctx, result)
        except Exception:
            pass
    # Roadmap #105: this is the one place every classified/confirmed
    # action actually runs, chat-triggered or otherwise -- self_edit and
    # script_fix already logged themselves (self_improve.py,
    # script_edit.py), but run_command/build_project/reboot/rollback/
    # apply_updates reached via chat never did; only the separate
    # /admin/* HTTP routes did. Using tool.capability (set at
    # registration) means a future mutating tool gets logged for free
    # just by NOT tagging it read_only, instead of remembering to add
    # this call inside every new handler.
    # self_edit and script_fix already log themselves, with more detail
    # (commit message, files changed) than is available here -- skip so
    # one real change doesn't produce two log entries.
    if tool.capability != "read_only" and tool.name not in ("self_edit", "script_fix"):
        try:
            mutation_log.append_mutation(project_root, {
                "kind": "action",
                "tool": tool.name,
                "capability": tool.capability,
                "args": intent.args or {},
                "ok": bool(result.get("ok", True)),
                "receipt": (result.get("receipt") or {}).get("status", ""),
            })
        except Exception:
            pass
    # Self-correction (Organoid regenerative engine): a failed action
    # gets 'what went wrong + the steps to fix' instead of a dead-end error.
    if not result.get("ok", True):
        try:
            from . import self_correct, error_ledger
            _err = result.get("error") or result.get("answer", "") or ""
            error_ledger.record(project_root, _ctx, _err)
            result["answer"] = self_correct.enrich(result.get("answer", ""), _err)
            if _pre:
                # recompute after record so the count is cumulative (2x on the
                # second failure, not the 1x that recall saw before this run)
                result["answer"] = (result.get("answer", "") or "") + error_ledger.preflight_note(project_root, _ctx)
        except Exception:
            pass
    return result


def prepare(intent: Intent, project_root: str) -> tuple[Intent, Optional[str]]:
    """Fill in anything the intent needs before it can run or be confirmed,
    or catch something that looks like a bad guess before it ever reaches
    a confirmation prompt. Returns (intent, blocking_question) -- a
    non-None question means we can't proceed and should ask instead of
    guessing, which is the whole safety story for "fix my script" with
    no path given, and for a command that looks incomplete."""
    if intent.action == "script_fix":
        resolved, candidates = intent_mod.resolve_file_argument(intent, project_root=project_root)
        if resolved:
            intent.args["resolved_path"] = resolved
            # Rebuild the confirmation text now that we know the real path.
            intent.confirmation_prompt = intent_mod._confirmation_text(intent, "")
            return intent, None

        hint = intent.args.get("file_hint") or "that"
        if not candidates:
            return intent, f"I couldn't find anything matching \"{hint}\". What's the full path?"

        listed = "\n".join(f"  - {c}" for c in candidates[:5])
        return intent, f"I found a few things matching \"{hint}\" -- which one?\n{listed}"

    if intent.action == "run_command":
        # A bare single word (e.g. "docker", "nginx") with no verb/flags
        # is almost never a real, useful command on its own -- it's what
        # the classifier lands on when it can't actually figure out what
        # you meant. Better to ask than to confirm-and-run something that
        # does nothing. Multi-word commands (systemctl restart docker,
        # df -h, docker ps) pass through untouched.
        command = str(intent.args.get("command") or "").strip()
        if command and len(command.split()) == 1:
            return intent, (
                f"I'm not sure what exactly to run for \"{command}\" -- what's the actual command? "
                f"(e.g. `systemctl restart {command}`, `{command} ps`, something else?)"
            )

    if intent.action == "build_project":
        from . import build_project
        raw_name = str(intent.args.get("name") or "").strip()
        safe_name = build_project.normalize_folder_name(raw_name)
        if not safe_name:
            intent.args.pop("name", None)
            intent.args["_awaiting_folder_name"] = True
            return intent, "What should I call the project folder? (letters, numbers, hyphens, underscores only)"
        intent.args["name"] = safe_name
        intent.args.pop("_awaiting_folder_name", None)
        intent.confirmation_prompt = intent_mod._confirmation_text(intent, "")
        return intent, None

    return intent, None
