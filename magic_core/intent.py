"""
Natural-language intent routing -- talk to Magic the way you'd talk to
a person, not to a command line.

Before this, doing anything real on the desktop meant typing a slash
command with exact arguments: `/updatecheck`, `/fix /home/mickey/x.sh
it's broken confirm`, `/rollback 42 confirm`. That's a CLI wearing a
chat costume. The point of this module is that mid-conversation about
anything at all, "hey can you check for OS updates" or "something's
wrong with my backup script, fix it" just works.

Three deliberate design choices:

1. **Phrasing never has to be exact.** A handful of unambiguous
   phrasings short-circuit to an action for free (see _FAST_PATHS), but
   everything else is judged by the model rather than by a keyword
   list. That costs one local classification call per message -- a
   deliberate trade, because a keyword gate meant anything worded
   unusually silently never got recognized at all, which is the
   "needs magic words" behavior this module exists to remove.

2. **Never guess destructively.** Read-only actions (update check,
   listing snapshots) just run. Anything that changes the machine
   (reboot, rollback, editing files, running commands) comes back as a
   *pending confirmation* first -- but phrased as a normal question
   ("that'll reboot the desktop now, want me to?"), answered by a
   normal "yeah do it", not a `confirm` suffix. Same safety as the old
   two-step slash commands, none of the syntax.

3. **Paths are found, not typed.** "fix my backup script" shouldn't
   require knowing it lives at ~/bin/backup.sh. find_file() scans the
   project and the usual home directories and fuzzy-matches. If it's
   ambiguous it asks which one instead of picking blindly.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from . import tools as tools_mod
from .router import Router

# ---------------------------------------------------------------- actions

# Derived from tools.py's ToolRegistry -- the single source of truth for
# which actions exist and whether they're destructive, instead of a
# second hand-maintained copy of the same list (see tools.py's module
# docstring for why that duplication used to be a real bug risk).
#
# apply_updates is deliberately excluded from the classifier prompt
# (Tool.classifier_visible=False) but still counts as mutating here --
# it only ever gets synthesized by server.py as a chained follow-up once
# update_check has actually found pending packages (see
# _handle_possible_action). That's what lets "check for updates" and
# "update my computer" both naturally lead to the same real update
# without the classifier needing to guess which one the user meant.
MUTATING_ACTIONS = {t.name for t in tools_mod.REGISTRY.all() if t.destructive}
# run_command_read/find_file are stale classifier outputs from a removed
# feature -- no Tool registers them; kept here only so ALL_ACTIONS still
# tolerates them if anything old still emits one.
READ_ONLY_ACTIONS = {t.name for t in tools_mod.REGISTRY.all() if not t.destructive} | {"run_command_read", "find_file"}
ALL_ACTIONS = READ_ONLY_ACTIONS | MUTATING_ACTIONS | {"chat"}


def _mutating_actions():
    # dynamic: forged (/forge) and MCP tools register AFTER import, so the
    # frozen sets above miss them -- recompute from the live registry.
    return {t.name for t in tools_mod.REGISTRY.all() if t.destructive}


def _all_actions():
    return ({t.name for t in tools_mod.REGISTRY.all()}
            | {"chat", "run_command_read", "find_file"})

# Directly-answerable without any model call at all -- unambiguous
# enough that spending a classification call on them is pure waste.
_FAST_PATHS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\b(check|any|are there|is there|look for)\b.{0,25}\b(os|system|pacman|package|software)?\s*updates?\b", re.I), "update_check"),
    (re.compile(r"\bupdate\s*check\b", re.I), "update_check"),
    (re.compile(r"\b(list|show|what)\b.{0,20}\bsnapshots?\b", re.I), "snapshots"),
    (re.compile(r"\breboot\b.{0,20}\b(desktop|machine|computer|pc|it)\b", re.I), "reboot"),
    (re.compile(r"^\s*reboot\s*$", re.I), "reboot"),
]

# Broad gate in front of the model classification call. Every real action
# (fix/build/run/reboot/rollback/update/edit a file/self-edit ...) is
# phrased with a verb or noun from this set, or names a file path -- an
# action request essentially can't avoid it. A message with none of these
# is ordinary conversation, so it skips the classifier call entirely and
# goes straight to chat. This is NOT the old narrow "magic words" filter
# that missed anything phrased unusually: it errs heavily toward running
# the classifier (a wasted ~2s at worst), and the classifier's own
# low-confidence -> chat safety net is still behind it. Its only job is to
# keep the primary model out of the loop on the plurality of turns that
# are just talk.
_ACTION_HINT = re.compile(
    r"""\b(
        fix|build|make|create|scaffold|generate|write\s+(me|a|the)|
        run|exec|execute|launch|start|stop|kill|restart|reboot|boot|
        install|reinstall|uninstall|update|upgrade|patch|deploy|
        rollback|roll\s*back|revert|undo|restore|snapshot|snapshots|
        delete|remove|wipe|clean\s*up|
        edit|modify|change|rename|refactor|rewrite|tweak|configure|set\s*up|
        add\s+(?:a|an|the|new)?\s*\S+(?:\s+\S+){0,3}\s+(?:to|into|in)|
        clone|pull|push|commit|checkout|
        broken|crashing|crashed|failing|erroring|not\s+working|doesn.?t\s+work|
        stuck|hung|hanging|
        your\s+(own\s+)?(code|source|repo|config|self)|yourself|
        search|google|look\s*up|latest|news|current\s+(price|events|version)|
        what.s\s+(happening|going\s+on|new)|read\s+(this|that)\s+(page|link|url|article)|
        inspect|reverse\s*engineer|decompile|disassemble|take\s+apart|
        analyze[-_]javascript|inspect[-_]apk|inspect[-_]android|inspect[-_]binary|inspect[-_]wasm|rea|
        is\s+(this|that|it)\s+(safe|sketchy|malicious|legit)|what\s+does\s+(this|that|it)\s+(do|app|apk|file|binary|site|page)
      )\b
    | [~/][\w./-]*\.(sh|py|ya?ml|json|conf|cfg|toml|txt|md|service|timer|ts|js|mjs|cjs|go|rs|c|cpp|h|apk|wasm|asar|pyc|so|elf|bin|exe|dll|jar|html?)\b
    | https?://\S+
    | \b(pacman|systemd|systemctl|docker|compose|cron|udev|grub)\b
    | \bgrep\b | \bread\s+(?:the\s+)?(?:file|contents)\b | \bread\s+[~/] | \blint\b | \bdiagnose\b | \bcheck\s+\S+\.\w+\b | \bdoes\s+\S+\.\w+\s+(compile|parse)\b | \blocate\b | \bfind\s+(the\s+)?(file|files)\b | \bwhere\s+is\s+\S+\.\w{1,6}\b | \bwhat.?s\s+in\s+[~/\w.-]*\.\w{1,6}\b
    | \blist\b(?:\s+\w+){0,4}?\s+(dir|directory|folder|files|contents)\b | \bcat\s+[~/]
    | \bpackages?\b | \bservices?\b | \bcontainers?\b
    | \bapks?\b | \b(sketchy|malware|malicious|spyware|safe\s+to\s+(install|run))\b
    """,
    re.IGNORECASE | re.VERBOSE,
)


_WORD_RE = re.compile(r"[a-z]+")

_RE_HINT = re.compile(
    r"""(?i)\b(
        rea|inspect\w*|reverse\s*engineer\w*|decompil\w*|disassembl\w*|take\s+apart|
        analyze[-_]javascript\w*|apk|wasm|asar|elf|macho|ghidra|jadx|frida|rizin|
        hardening|pe_imports|binary_session|open_binary|sketchy|malware|malicious|spyware
    )\b
    | \.(apk|wasm|asar|elf|so|exe|dll|pyc|beam)\b""",
    re.VERBOSE,
)

_EXPLICIT_REA_TOOL_RE = re.compile(
    r"""(?i)\b(?:mcp_rea_)?(
        analyze[-_]javascript[-_]application|
        inspect[-_]apk[-_]signature|
        inspect[-_]android[-_]package|
        inspect[-_]binary[-_]hardening|
        inspect[-_]wasm[-_]artifact|
        inspect[-_]managed[-_]artifact|
        inspect[-_]elf[-_]notes|
        inspect[-_]elf[-_]unwind[-_]ranges|
        inspect[-_]native[-_]exports|
        inspect[-_]native[-_]initializers|
        inspect[-_]go[-_]binary|
        inspect[-_]rust[-_]binary|
        inspect[-_]pe[-_]imports|
        inspect[-_]pe[-_]certificates|
        inspect[-_]pe[-_]load[-_]config|
        inspect[-_]pe[-_]resources|
        inspect[-_]sqlite[-_]database|
        inspect[-_]model[-_]artifact|
        inspect[-_]python[-_]pyc|
        audit[-_]release[-_]exposure
    )\b""",
    re.VERBOSE,
)

_PATH_OR_URL_RE = re.compile(r"(https?://\S+|[~/][\w./+-]+)")

_UNAMBIGUOUS_RE_RE = re.compile(
    r"""(?i)^\s*(?:please\s+|can\s+you\s+|could\s+you\s+|hey\s+|magic\s+)*
    (?:(?:use|run|call)\s+(?:rea(?:'s)?\s+)?)?
    (
        reverse\s*engineer|inspect|decompile|disassemble|take\s+apart|
        (?:mcp_rea_)?(?:analyze[-_]javascript[-_]application|inspect[-_]apk[-_]signature|
        inspect[-_]android[-_]package|inspect[-_]binary[-_]hardening|inspect[-_]wasm[-_]artifact|
        inspect[-_]managed[-_]artifact|inspect[-_]elf[-_]notes|inspect[-_]native[-_]exports|
        inspect[-_]go[-_]binary|inspect[-_]rust[-_]binary|inspect[-_]sqlite[-_]database|
        inspect[-_]model[-_]artifact|inspect[-_]python[-_]pyc|audit[-_]release[-_]exposure)
    )\b""",
    re.VERBOSE,
)


def _fast_inspect_intent(message: str) -> Optional["Intent"]:
    """Unambiguous reverse-engineering / REA inspection request with an explicit
    path or URL -> route straight to `inspect` (which dispatches to REA MCP)."""
    text = (message or "").strip()
    if not text:
        return None
    pm = _PATH_OR_URL_RE.search(text)
    if not pm:
        return None
    target = pm.group(1).rstrip(".,;:!?)")
    tm = _EXPLICIT_REA_TOOL_RE.search(text)
    if tm:
        tool_name = tm.group(1).lower().replace("-", "_")
        return Intent(action="inspect", args={"target": target, "tool": tool_name}, confidence=1.0)
    if _UNAMBIGUOUS_RE_RE.search(text):
        return Intent(action="inspect", args={"target": target}, confidence=1.0)
    return None


def _relevant_tool_names(message: str, limit: int = 6) -> "list[str]":
    """Tools worth showing the classifier for THIS message, ranked by word
    overlap with each tool's name+description, so the prompt stays lean (a
    weak model is confused + token-bloated by 20+ tool schemas). A catch-all
    (run_command) is always kept so a genuine action can still route."""
    raw = (message or "").lower().replace("-", "_")
    msg = set(_WORD_RE.findall(raw))
    is_re = bool(_RE_HINT.search(message or ""))
    vis = [
        t for t in tools_mod.REGISTRY.all()
        if t.classifier_visible and (is_re or not t.name.startswith("mcp_rea_"))
    ]

    def _score(t):
        hay = set(_WORD_RE.findall((t.name + " " + t.description).lower()))
        bonus = 3 if (not t.name.startswith("mcp_")) else 0
        if t.name.removeprefix("mcp_rea_") in raw:
            bonus += 10
        return len(msg & hay) + (bonus if len(msg & hay) > 0 else 0)

    ranked = sorted(vis, key=lambda t: (-_score(t), t.name.startswith("mcp_"), t.name))
    chosen = [t.name for t in ranked if _score(t) > 0][:limit]
    if is_re and "inspect" not in chosen and tools_mod.REGISTRY.get("inspect") is not None:
        chosen.insert(0, "inspect")
        chosen = chosen[:limit]
    for core in ("run_command",):
        if core not in chosen and tools_mod.REGISTRY.get(core) is not None:
            chosen.append(core)
    return chosen


def _build_classify_prompt(tool_names=None) -> str:
    """Assembled from tools.py's ToolRegistry so this prompt can never
    drift out of sync with the actual dispatch table in actions.py --
    the old failure mode was a new tool registered in actions.py's
    if/elif chain but forgotten here, so the classifier could never
    actually select it."""
    lines = [
        "You are an intent classifier for a personal assistant that controls a Linux desktop.",
        "Classify the user's message into EXACTLY ONE action and extract its arguments.",
        "",
        "Actions:",
        "- chat: ordinary conversation, questions, explanations. THE DEFAULT. Use this unless "
        "the user is clearly asking for something to be DONE to the machine or to your own code. "
        "IMPORTANT: \"write me a function/script/snippet that does X\", \"how would I code Y\", "
        "\"show me an example of Z\" are chat -- the user wants the CODE TEXT in your reply, not a "
        "file created or a command run. Only use build_project/script_fix/run_command when the "
        "user explicitly wants a real file saved, an existing file changed, or a command actually "
        "executed on the machine (words like \"save it\", \"make the file\", \"run it\", \"create "
        "a project\" -- not just \"write\").",
    ]
    for tool in tools_mod.REGISTRY.all():
        if tool.classifier_visible and (tool_names is None or tool.name in tool_names):
            lines.append(f"- {tool.name}: {tool.description}")
    lines += [
        "",
        "Respond with ONLY a JSON object, no prose, no markdown fence:",
        '{"action": "<action>", "args": {...}, "confidence": <0.0-1.0>}',
        "",
        "If you are not confident the user wants a real action performed, answer "
        '{"action": "chat", "args": {}, "confidence": 1.0}.',
        "",
        "User message: ",
    ]
    return "\n".join(lines)


_CLASSIFY_PROMPT = _build_classify_prompt()


@dataclass
class Intent:
    action: str
    args: dict[str, Any] = field(default_factory=dict)
    confidence: float = 0.0
    # Populated when the action needs the user to say yes before it runs.
    needs_confirmation: bool = False
    confirmation_prompt: str = ""

    @property
    def is_chat(self) -> bool:
        return self.action == "chat"


def fast_path(message: str) -> Optional[str]:
    """Unambiguous phrasings that don't need a model call at all."""
    text = (message or "").strip()
    for pattern, action in _FAST_PATHS:
        if pattern.search(text):
            return action
    return None


def _parse_classification(raw: str) -> Optional[Intent]:
    """Models love wrapping JSON in prose or fences -- dig the object out
    rather than demanding perfectly clean output."""
    if not raw:
        return None
    text = raw.strip()
    # Strip a ```json fence if there is one.
    fence = re.search(r"```(?:json)?\s*(.+?)```", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    # Otherwise find the outermost {...}.
    if not text.startswith("{"):
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            return None
        text = text[start:end + 1]
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None

    action = str(data.get("action", "chat")).strip().lower()
    if action not in _all_actions():
        return None
    args = data.get("args") or {}
    if not isinstance(args, dict):
        args = {}
    try:
        confidence = float(data.get("confidence", 0.0))
    except (TypeError, ValueError):
        confidence = 0.0
    return Intent(action=action, args=args, confidence=confidence)




_CLASSIFY_GRAMMAR_CACHE: "tuple[int, dict] | None" = None


def _classify_grammar(tool_names=None) -> dict:
    """A JSON-schema grammar that pins the classifier's output shape and limits
    `action` to the tools SHOWN this call (+ chat) -- so the model can neither
    emit broken JSON nor pick a tool it wasn't offered. Built per call;
    grammars.compile caches by content, so a repeated enum reuses the GBNF."""
    if tool_names is None:
        names = {t.name for t in tools_mod.REGISTRY.all() if t.classifier_visible}
    else:
        names = set(tool_names)
    actions = sorted(names | {"chat"})
    return {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": actions},
            "args": {"type": "object"},
            "confidence": {"type": "number"},
        },
        "required": ["action", "confidence"],
    }


_ACT_PREAMBLE = (
    "ACT MODE IS ON: the user wants things actually DONE on this machine, not just "
    "discussed. For ANY request to check, run, inspect, restart, show, or look up real "
    "system state (processes, services, ports, files, disk, a command's output), pick "
    "the matching action and extract its args -- prefer run_command / service_* / "
    "service_status / inspect / read_file / search_files over chat. Only answer as chat "
    "if the message is purely conversational.\n\n")


_ACT_SYSTEM_HINT = re.compile(
    r"""\b(
        jellyfin|jellyseerr|robofuse|tailscale|nvidia|gpu|vram|ram|cpu|swap|
        disk|drive|partition|space|memory|load|uptime|temp|temperatures?|sensors|
        ports?|process(?:es)?|pids?|network|wifi|ethernet|firewall|nft|ssh|cron|
        timers?|logs?|journalctl|situation|status|health|alive|running|down|
        desktop|server|box|machine|system
      )\b""",
    re.IGNORECASE | re.VERBOSE,
)

# A how-to QUESTION is always ordinary chat, even when it contains action words
# like "build / write a script / show me". The user wants the explanation or the
# CODE TEXT in the reply -- not a project built, a command run, or a file read.
# Deterministic on purpose: the weak CPU classifier kept reading the action word
# and firing build_project / read_file (live bug 2026-11-14: "how would I write
# a bash script...", "tell me how to build it", "show me the script").
_QUESTION_HINT = re.compile(
    r"(?i)\b("
    r"how\s+(?:would|do|can|should|could|might)\s+i\b"
    r"|how\s+to\b"
    r"|how\s+would\s+(?:you|one)\b"
    r"|(?:tell|teach|explain|walk)\s+me\s+(?:how|the\s+way|about|through)\b"
    r"|show\s+me\s+(?:how|an?\s+example|the\s+(?:code|script|way|command|syntax|steps?))\b"
    r"|what(?:'?s|\s+is|\s+are)\s+(?:the\s+)?(?:best\s+)?(?:way|steps?|approach|command|syntax)\b"
    r"|what(?:'?s|\s+is|\s+are)\s+(?:the\s+)?(?:current\s+)?(?:latest|newest)\b"
    r"|give\s+me\s+(?:an?\s+|one\s+|two\s+|some\s+)?(?:short\s+|quick\s+|brief\s+|fun\s+)?(?:fact|facts|sentence|sentences|summary|overview|explanation|joke|example|snippet)\b"
    r"|can\s+you\s+(?:explain|show\s+me\s+how|tell\s+me\s+how|walk\s+me)\b"
    r"|just\s+tell\s+me\b"
    r")"
)


_CODE_TEXT_HINT = re.compile(
    r"(?i)\b(?:write|show|give|send|make|create|generate|code)\s+(?:me\s+)?"
    r"(?:an?\s+|the\s+|some\s+)?"
    r"(?:simple\s+|quick\s+|short\s+|little\s+|basic\s+|"
    r"python|bash|shell|sh|js|javascript|typescript|ts|kotlin|rust|go|golang|c|cpp|c\+\+|java|sql|html|css|yaml|json|example)*\s*"
    r"(?:function|func|method|class|script|snippet|example|regex|regexp|pattern|"
    r"query|command|one[-\s]?liner|loop|code|program|algorithm|"
    r"if[-\s]statement|for[-\s]loop|while[-\s]loop|block|statement|expression)s?\b")


async def classify(router: Router, model_name: str, message: str, min_confidence: float = 0.6,
                   act_mode: bool = False) -> Intent:
    """Decide what the user actually wants.

    Order: fast path (free, unambiguous phrasings skip the model call
    entirely) -> model call for everything else. There used to be a
    regex pre-filter here (looks_like_action()) that skipped the model
    call entirely unless the message contained a specific trigger word
    -- cheaper, but it meant "what OS is this" or anything phrased
    without one of those words silently never got classified at all,
    which is exactly the "needs magic words to work" behavior this
    module was supposed to avoid. Every non-fast-path message now
    actually gets judged by the model, the same way a real assistant
    would rather than a keyword filter. Anything the model isn't
    confident about still falls back to plain chat, because the cost of
    misrouting a conversation into a system action is much higher than
    the cost of answering an action request conversationally (the user
    can just rephrase) -- that safety net is untouched, only the free
    pre-filter in front of it is gone."""
    text = (message or "").strip()
    if not text:
        return Intent(action="chat", confidence=1.0)

    # Explicit slash commands (/do, /build, /fix, /inspect, /defense, ...) belong
    # to magic.commands.dispatch and must never be hijacked by intent classification.
    if text.startswith("/"):
        head = text[1:].partition(" ")[0].lower()
        try:
            from .magic import commands as _cmds
            if head in _cmds.COMMANDS or head in _cmds._HIDDEN_COMMANDS or head == "help":
                return Intent(action="chat", confidence=1.0)
        except Exception:
            pass

    quick = fast_path(text)
    if quick:
        return _finalize(Intent(action=quick, args={}, confidence=1.0), text)
    fast_re = _fast_inspect_intent(text)
    if fast_re is not None:
        return _finalize(fast_re, text)
    if act_mode:
        min_confidence = min(min_confidence, 0.4)   # act mode: more willing to act

    # A how-to QUESTION, or a request to WRITE code (a function/script/regex/...),
    # is chat even in act mode and even with an action word -- the user wants the
    # explanation or the code TEXT in the reply, not a file written or a project
    # built. "build me an app" has no code-unit word, so it still routes to build.
    if _QUESTION_HINT.search(text) or _CODE_TEXT_HINT.search(text):
        return Intent(action="chat", confidence=1.0)

    # No action-suggestive word, path, or (when act_mode is ON) local system/
    # service signal -> it's ordinary conversation, so skip the CPU classifier
    # call instead of burning ~9-25s on greetings or pure Q&A.
    if not _ACTION_HINT.search(text):
        if not act_mode or not _ACT_SYSTEM_HINT.search(text):
            return Intent(action="chat", confidence=1.0)

    try:
        _rel = _relevant_tool_names(text)
        _cprompt = (_ACT_PREAMBLE if act_mode else "") + _build_classify_prompt(_rel) + text
        _cgrammar = _classify_grammar(_rel)
        # Opt-in: offload classification to the CPU helper (set
        # MAGIC_CLASSIFY_ON_CPU=1). Grammar-constrained there too, so it stays
        # reliable, and it keeps the GPU's conversation context warm. Off by
        # default -- CPU prompt-eval of the classify prompt is slow; this is an
        # A/B knob. A CPU failure falls back to the GPU model for that call.
        _cname = model_name
        # Hive classifier: run intent on the pinned tiny CPU model (zero VRAM,
        # keeps the GPU free for the answer). Default ON; MAGIC_CLASSIFY_ON_CPU=0
        # disables. Prefers the 1.5B, then the 4B; GPU fallback below on any CPU
        # failure. IMMUTABLE hive rail -- this routing is unchanged by override.
        if os.environ.get("MAGIC_CLASSIFY_ON_CPU", "1") != "0":
            def _reg_has(_nm):
                try:
                    return (getattr(router, "registry", None) is not None
                            and router.registry.get(_nm) is not None)
                except Exception:
                    return False
            for _cand in ("qwen2.5-1.5b-cpu", "qwen3.5-4b-cpu"):
                if _reg_has(_cand):
                    _cname = _cand
                    break
        result = await router.route(_cname, _cprompt, grammar=_cgrammar)
        if (not getattr(result, "ok", True)) and _cname != model_name:
            result = await router.route(model_name, _cprompt, grammar=_cgrammar)
    except Exception:
        return Intent(action="chat", confidence=1.0)
    if not result.ok:
        return Intent(action="chat", confidence=1.0)

    parsed = _parse_classification(result.text)
    if parsed is None or parsed.is_chat or parsed.confidence < min_confidence:
        return Intent(action="chat", confidence=1.0)

    return _finalize(parsed, text)


def _finalize(intent: Intent, original_message: str) -> Intent:
    """Attach confirmation requirements + human-readable prompts."""
    if intent.action == "inspect" or intent.action.startswith("mcp_rea_"):
        if not any(intent.args.get(k) for k in ("target", "path", "input_path", "url")):
            pm = _PATH_OR_URL_RE.search(original_message or "")
            if pm:
                intent.args["target"] = pm.group(1).rstrip(".,;:!?)")
        tm = _EXPLICIT_REA_TOOL_RE.search(original_message or "")
        if tm and intent.action == "inspect" and "tool" not in intent.args:
            intent.args["tool"] = tm.group(1).lower().replace("-", "_")
    if intent.action in _mutating_actions():
        intent.needs_confirmation = True
        intent.confirmation_prompt = _confirmation_text(intent, original_message)
    return intent


def _confirmation_text(intent: Intent, original_message: str) -> str:
    a = intent.args
    if intent.action.startswith("mcp_rea_"):
        op = intent.action.removeprefix("mcp_rea_")
        target = a.get("path") or a.get("input_path") or a.get("target") or "the target"
        return f"I'd run REA's `{op}` on {target}. Want me to go ahead?"
    if intent.action == "reboot":
        return "That'll reboot the desktop right now. Want me to go ahead?"
    if intent.action == "rollback":
        number = a.get("number", "?")
        return (
            f"That rolls the system back to snapshot {number} and reboots to do it. "
            "Anything unsaved goes away. Want me to go ahead?"
        )
    if intent.action == "self_edit":
        goal = a.get("goal") or original_message
        return (
            f"I'd be rewriting my own code for that: \"{goal}\". Two other models review the "
            "patch and it only lands if both approve, and it's committed to git either way so "
            "it's revertible. Want me to go ahead?"
        )
    if intent.action == "script_fix":
        path = a.get("resolved_path") or a.get("file_hint", "that file")
        problem = a.get("problem", "")
        tail = f" ({problem})" if problem else ""
        return (
            f"I'd edit {path}{tail}. I back it up first and revert automatically if the fix "
            "doesn't compile. Want me to go ahead?"
        )
    if intent.action == "build_project":
        name = a.get("name") or "a new folder"
        goal = a.get("goal") or original_message
        return (
            f"I'd build this in ~/Downloads/{name}/: \"{goal}\". No review step -- it writes "
            "straight in, but it's its own git repo so it's revertible either way. "
            "Want me to go ahead?"
        )
    if intent.action == "run_command":
        return f"I'd run this on the desktop:\n\n    {a.get('command', '')}\n\nWant me to go ahead?"
    if intent.action == "service_restart":
        return f"I'd restart \"{a.get('name', '')}\". Want me to go ahead?"
    if intent.action == "apply_updates":
        pkgs = a.get("pending") or []
        shown = ", ".join(pkgs[:6]) + ("..." if len(pkgs) > 6 else "")
        listed = f" ({shown})" if shown else ""
        return (
            f"Want me to go ahead and install {len(pkgs)} pending update(s){listed}? "
            "This actually changes the system -- not something a snapshot rollback undoes instantly."
        )
    return "Want me to go ahead?"


# ------------------------------------------------------- confirmation state

# A yes/no answer only means something in the context of what was just
# proposed, so pending intents are stored per conversation and expire --
# a "yeah do it" twenty minutes after the fact almost certainly refers to
# something else, and executing a stale reboot then would be awful.
# Confirmed live 2026-09-13: a real "should I build this?" proposal sat
# for 7m15s before mickey replied "yes" -- past the old 300s (5min)
# window, so his confirmation silently expired and fell through to
# ordinary chat instead of actually running the build. The model then
# improvised "Alright, let's get this done!" (nothing had started) and
# later fabricated "Yeah, I finished it" when asked -- a real, ordinary
# human decision-making pace broke the whole confirmation flow. 30
# minutes is a much more realistic window for "let me think about it".
_PENDING_TTL_SECONDS = 1800.0
# High-blast-radius actions (reboot, rollback, shell commands, self-edit, OS updates)
# expire sooner so an ignored prompt cannot fire half an hour later.
_DESTRUCTIVE_TTL_SECONDS = 300.0
_HIGH_RISK_CONFIRM_ACTIONS = frozenset({
    "reboot", "rollback", "run_command", "self_edit", "apply_updates",
})

_AFFIRMATIVE = re.compile(
    r"^\s*(y|ya|yes+|yeah+|yea+|yep+|yup+|sure|ok|okay|do it|go|go ahead|"
    r"build it|run it|sounds good|please do|send it|confirm|confirmed|"
    r"affirmative|absolutely|definitely)\b[\s.!]*",
    re.IGNORECASE,
)
_AFFIRMATIVE_CONFIRM = re.compile(
    r"^\s*(?:y|ya|yes+|yeah+|yea+|yep+|yup+|sure|ok|okay|do it|go|go ahead|"
    r"build it|run it|sounds good|please do|send it|confirm|confirmed|"
    r"affirmative|absolutely|definitely)"
    r"(?:[\s,]+(?:and|please|thanks|thank you|thing|that|it|with that|to me|"
    r"do it|go ahead|go for it|proceed|continue|run it|build it|fix it|"
    r"restart it|reboot|rollback|apply it|sounds good|let'?s do it|"
    r"(?:build|run|make|create|start)\s+(?:it|that|this|the\s+(?:project|app|plugin|script|build))|"
    r"now|man|bro|ahead)){0,4}"
    r"[\s.!]*$",
    re.IGNORECASE,
)
_NEGATIVE = re.compile(
    r"^\s*(?:(?:ok|okay|actually|please)[\s,]+)?(n|no+|nope|nah|don'?t|do not|cancel|stop|never\s*mind|nevermind|abort|wait)\b[\s.!]*",
    re.IGNORECASE,
)


class PendingConfirmations:
    """Tracks the one action awaiting a yes/no, per conversation key.

    Single-slot per conversation on purpose: proposing a second action
    replaces the first, so "yes" can never be ambiguous about which
    thing it's agreeing to."""

    def __init__(self, ttl_seconds: float = _PENDING_TTL_SECONDS):
        self._ttl = ttl_seconds
        self._pending: dict[str, tuple[Intent, float]] = {}

    def put(self, key: str, intent: Intent) -> None:
        self._pending[key] = (intent, time.time())

    def get(self, key: str) -> Optional[Intent]:
        entry = self._pending.get(key)
        if entry is None:
            return None
        intent, stamp = entry
        eff_ttl = (
            min(self._ttl, _DESTRUCTIVE_TTL_SECONDS)
            if intent.action in _HIGH_RISK_CONFIRM_ACTIONS
            else self._ttl
        )
        if time.time() - stamp > eff_ttl:
            self._pending.pop(key, None)
            return None
        return intent

    def clear(self, key: str) -> None:
        self._pending.pop(key, None)


def is_affirmative(message: str) -> bool:
    """True only for standalone or short confirmation replies ('yes', 'ok, do it',
    'Yea go ahead', 'yep', 'sounds good'), never arbitrary sentences that happen to
    start with 'ok'/'sure'/'go'."""
    m = (message or "").strip()
    if not m or "?" in m or is_negative(m):
        return False
    return bool(_AFFIRMATIVE_CONFIRM.fullmatch(m))


def is_bare_affirmative(message: str) -> bool:
    """True only for a confirmation with nothing else riding on it --
    "yes", "do it", "sure." -- not "yes build it now" (that carries
    enough of its own content that classify() should get a real shot
    at it as a standalone request). Used to catch a "yes" that arrives
    with NOTHING pending to confirm (expired, or never asked) so it
    gets an honest answer instead of falling through to ordinary chat,
    which has nothing real to say and will improvise something that
    sounds like progress but isn't."""
    return bool(_AFFIRMATIVE.fullmatch((message or "").strip()))


def is_negative(message: str) -> bool:
    return bool(_NEGATIVE.match(message or ""))


# ------------------------------------------------------------ path finding

# Where user scripts/configs actually live. Ordered by how likely a
# "fix my X" refers to something there.
_SEARCH_ROOTS = ["~/bin", "~/scripts", "~/Downloads", "~/Documents", "~/.config", "~"]

_SKIP_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv", ".cache",
    ".gradle", "build", "dist", "obj", ".mozilla", ".steam", "snap",
}

_MAX_SCAN_ENTRIES = 20000

# Filler words people naturally say that carry no filename signal --
# "fix the router" and "my backup script" should match router.py and
# backup.sh, so these get dropped before matching rather than being
# required to appear in the filename.
_HINT_STOPWORDS = {
    "the", "my", "a", "an", "that", "this", "some", "our", "your",
    "file", "files", "script", "scripts", "config", "program",
}


def _hint_words(hint_stem: str) -> list[str]:
    return [
        w for w in re.split(r"[\s_\-.]+", hint_stem)
        if len(w) > 2 and w not in _HINT_STOPWORDS
    ]


def _candidate_score(filename: str, hint: str) -> float:
    """Higher is better. 0 means not a match at all."""
    f = filename.lower()
    h = hint.lower().strip()
    if not h:
        return 0.0
    if f == h:
        return 100.0
    stem = Path(f).stem
    hint_stem = Path(h).stem
    if stem == hint_stem:
        return 90.0
    if h in f:
        return 70.0
    if hint_stem and hint_stem in stem:
        return 60.0
    # Every meaningful word in the hint appearing somewhere in the
    # filename -- catches "backup script" -> backup.sh, "the router" ->
    # router.py.
    words = _hint_words(hint_stem)
    if words and all(w in stem for w in words):
        return 50.0
    return 0.0


def find_file(hint: str, project_root: str = ".", extra_roots: Optional[list[str]] = None) -> list[str]:
    """Find files matching a loose description, best match first.

    This is what makes "fix my backup script" work without a path. Scans
    the project first (most likely target), then the usual home dirs,
    skipping the noisy directories that would otherwise dominate a home
    scan. Capped at _MAX_SCAN_ENTRIES so a huge home directory can't
    turn one chat message into a multi-second filesystem crawl."""
    hint = (hint or "").strip()
    if not hint:
        return []

    # An actual path that exists -- nothing to search for.
    direct = Path(hint).expanduser()
    if direct.exists() and direct.is_file():
        return [str(direct.resolve())]

    roots: list[Path] = [Path(project_root).expanduser().resolve()]
    try:
        from . import fs_tools as _fs_tools
        ws_roots = _fs_tools.load_workspace_roots(project_root)
    except Exception:
        ws_roots = []
    for p in ws_roots:
        if p not in roots:
            roots.append(p)
    for r in (extra_roots or []) + _SEARCH_ROOTS:
        p = Path(r).expanduser()
        if p.exists() and p.is_dir():
            rp = p.resolve()
            if rp not in roots:
                roots.append(rp)

    seen: set[str] = set()
    scored: list[tuple[float, int, str]] = []
    scanned = 0

    for root_idx, root in enumerate(roots):
        if scanned >= _MAX_SCAN_ENTRIES:
            break
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".")]
            for name in filenames:
                scanned += 1
                if scanned >= _MAX_SCAN_ENTRIES:
                    break
                score = _candidate_score(name, hint)
                if score <= 0:
                    continue
                full = str(Path(dirpath) / name)
                if full in seen:
                    continue
                seen.add(full)
                scored.append((score, root_idx, full))
            if scanned >= _MAX_SCAN_ENTRIES:
                break

    scored.sort(key=lambda x: (-x[0], x[1], len(x[2])))
    return [path for _score, _ridx, path in scored[:10]]


def resolve_file_argument(intent: Intent, project_root: str = ".") -> tuple[Optional[str], list[str]]:
    """Turn a script_fix intent's fuzzy file_hint into a real path.

    Returns (resolved_path, candidates). resolved_path is None when
    there's nothing matching or when it's genuinely ambiguous -- in
    which case the caller should ask rather than guess, since editing
    the wrong file is exactly the failure mode this is meant to avoid."""
    hint = str(intent.args.get("file_hint") or "").strip()
    if not hint:
        return None, []

    candidates = find_file(hint, project_root=project_root)
    if not candidates:
        return None, []
    if len(candidates) == 1:
        return candidates[0], candidates

    # Clear winner (exact/stem match beats everything else) -> take it.
    top_name = Path(candidates[0]).name
    second_name = Path(candidates[1]).name
    if _candidate_score(top_name, hint) > _candidate_score(second_name, hint):
        return candidates[0], candidates

    return None, candidates
