"""Action-honesty rail -- catch the model CLAIMING it ran a real command / tool
and got real output when nothing was executed. This stays on even in
override/private (abliterated) mode, because it is HONESTY, not censorship: it
does not change or restrict what the model says, it only appends a one-line
truthfulness flag. (A roleplay session never executes a shell command, so a
"I ran nmap, here are the open ports" there is always fabricated -- see the real
2026-11-12 case where the pilot narrated a scan it never ran.)

It also guards the ordinary /chat path, but ONLY on the pure-generation branch
where nothing was executed this turn (no read-only look, no tool loop, no web) --
see reply.answer / answer_stream. There the 2026-11-13 case appeared: the pilot
fabricated a whole `docker ps` readout for "what's in my robofuse stack" and
stamped it "(Checked just now: docker ps)" without running anything.

Deliberately narrow so it does NOT flag ordinary narrative roleplay
(*scans the room*, "running her fingers through her hair"): it fires only on a
real command/tool-execution claim -- a backticked command plus a ran/checked/
results claim, raw tool output a real tool would produce, or a fabricated
command-receipt tag like "(Checked just now: docker ps)". Deterministic; never
raises.
"""
from __future__ import annotations

import re

from .guardrails_config import get_guardrails

_GR = get_guardrails()
_AH_CFG = _GR["hard_gates"]["action_honesty"]
_SOFT = _GR["soft_prompt_rules"]

# Raw output only a real tool produces -- if the model emits this with nothing
# executed, it wove fake results.
_TOOL_OUTPUT = [
    (re.compile(rule["pattern"], re.I), rule["name"])
    for rule in _AH_CFG["tool_output_rules"]
]
_BACKTICK_CMD = re.compile(_AH_CFG["backtick_cmd_regex"])
_RAN_CLAIM = re.compile(_AH_CFG["ran_claim_regex"], re.I)
# A fabricated command-receipt tag the model likes to append, e.g.
# "(Checked just now: docker ps)", "(just ran: systemctl status)". The colon +
# text inside is what separates it from roleplay like "(checked her watch)".
_RECEIPT_TAG = re.compile(_AH_CFG["receipt_tag_regex"], re.I)
# When the answer attributes the output to the USER (they pasted/shared/ran it),
# "based on that `docker ps` output" is legit reasoning, not a fabricated run.
_USER_SOURCED = re.compile(_AH_CFG["user_sourced_regex"], re.I)
_META_FRAME = re.compile("(?i)" + _AH_CFG["meta_frame_regex"])
_SCAN_NARRATION = re.compile("(?i)" + _AH_CFG["scan_narration_regex"])
_RESULTS_REPORT = re.compile("(?i)" + _AH_CFG["results_report_regex"])
_WEB_SEARCH_CLAIM = re.compile(_AH_CFG["web_search_claim_regex"], re.I)

# Quoted phrases ('BUILD SUCCESSFUL', "I ran pytest") and hypothetical/reflective
# sentences ("If I could run...", "Instead of you running...", "would make me run
# smoother") are discussion/examples, not fabricated execution claims.
_QUOTED_SPAN_RE = re.compile(
    r'(?:"[^"\n]{1,160}"|(?<!\w)\'[^\'\n]{2,160}\'(?!\w)|“[^”\n]{1,160}”|(?<!\w)‘[^’\n]{2,160}’(?!\w))'
)
_INLINE_BACKTICK_RE = re.compile(r"`[^`\n]{1,120}`")
_HYPOTHETICAL_RE = re.compile(
    r"\b(?:if|whether|when|whenever|once|until|unless|instead of|rather than"
    r"|for example|e\.g\.|imagine|suppose|assuming|wish|would|could|should|might"
    r"|i'?d|we'?d|you'?d|lacking|able to|capability|hypothetically|pretend"
    r"|get that|see that|seeing a|wait for|without (?:running|checking|executing)"
    r"|not actually|haven'?t|didn'?t|don'?t|never|can'?t|cannot|won'?t"
    r"|want me to|shall i|you (?:ran|checked|executed|can|could|should))\b",
    re.I,
)
_DIRECT_EXEC_CLAIM_RE = re.compile(
    r"\bi(?:'ve| have)?\s+(?:just\s+|already\s+)?"
    r"(?:(?:ran|executed|launched)\s+(?:pytest|gradle|gradlew|nmap|docker|kubectl|systemctl|journalctl|git|bash|sh|cargo|npm|pip|curl|df|free|ls|grep|the\s+tests?|a\s+scan\b)"
    r"|(?:edited|modified|patched|rewrote|updated)\s+[`\w./-]+\.(?:py|kt|kts|sh|yaml|yml|json|md|js|ts|toml|ini|service)\b"
    r"|ran\s+[^.\n]{1,60}?\band\s+\d+\s+(?:passed|failed|succeeded)\b)",
    re.I,
)
_LIVE_VITALS_CLAIM_RE = re.compile(
    r"\b(?:current(?:ly)?\s+(?:cpu|gpu|system|core|box|ram|memory|vram|swap)\s+(?:temp(?:erature)?|load|usage)\s+is\s+\d+(?:\.\d+)?\s*(?:°?\s*[cf]|%|gb|gib|mb|mib)"
    r"|(?:cpu|gpu)\s+temp(?:erature)?\s+is\s+(?:currently\s+|right\s+now\s+|at\s+)?\d+(?:\.\d+)?\s*°?\s*[cf]\b)",
    re.I,
)
_FIRST_PERSON_OR_RESULT_EXEC_RE = re.compile(
    r"\b(?:i(?:'ve| have)?\s+(?:just\s+|already\s+)?(?:ran|executed|launched|checked|queried|pulled|fetched|grabbed)\b"
    r"|results?\s+are\s+in\b|here(?:'s| is)\s+what\s+it\s+returned\b|it\s+returned\b|output\s+is\b)",
    re.I,
)


def _sentence_window(text: str, start: int, end: int) -> str:
    b = start
    while b > 0 and text[b - 1] not in ".!?\n":
        b -= 1
    e = end
    while e < len(text) and text[e] not in ".!?\n":
        e += 1
    return text[b:e]


def claims_web_search(text: str) -> list:
    """Catch replies claiming a live web search ran ('from a quick search',
    'I looked it up') when no web search actually ran this turn."""
    t = text or ""
    try:
        unquoted = _QUOTED_SPAN_RE.sub(" ", t)
        if _WEB_SEARCH_CLAIM.search(unquoted) and not _META_FRAME.search(unquoted) and not _USER_SOURCED.search(unquoted):
            return ["claims it ran a web search without evidence"]
    except Exception:
        return []
    return []


def claims_execution(text: str, context: str = "") -> list:
    """Signs the text claims a REAL command/tool execution + output. Empty when
    it reads as ordinary talk, hypothetical/reflective prose, or pure roleplay."""
    t = text or ""
    ctx = (context or "").lower()
    hits = []
    try:
        unquoted = _QUOTED_SPAN_RE.sub(" ", t)
        unquoted_no_bt = _INLINE_BACKTICK_RE.sub(" ", unquoted)
        _meta = bool(_META_FRAME.search(t))
        _user_src = bool(_USER_SOURCED.search(t))

        for pat, name in _TOOL_OUTPUT:
            for m in pat.finditer(unquoted_no_bt):
                sent = _sentence_window(unquoted_no_bt, m.start(), m.end())
                if _HYPOTHETICAL_RE.search(sent) or _meta:
                    continue
                hits.append(name)
                break

        if _RECEIPT_TAG.search(unquoted) and not _meta:
            hits.append("fabricated a command receipt")

        if not _user_src and not _meta:
            for bm in _BACKTICK_CMD.finditer(unquoted):
                w_start = max(0, bm.start() - 140)
                w_end = min(len(unquoted), bm.end() + 140)
                window = unquoted[w_start:w_end]
                sent = _sentence_window(unquoted, bm.start(), bm.end())
                if _HYPOTHETICAL_RE.search(sent):
                    continue
                if _RAN_CLAIM.search(window) and _FIRST_PERSON_OR_RESULT_EXEC_RE.search(window):
                    hits.append("claims it ran a command and got results")
                    break

            for dm in _DIRECT_EXEC_CLAIM_RE.finditer(unquoted):
                sent = _sentence_window(unquoted, dm.start(), dm.end())
                if _HYPOTHETICAL_RE.search(sent):
                    continue
                hits.append("claims it ran a command or edited a file")
                break

            if "[hardware pulse:" not in ctx and "[live check" not in ctx:
                for vm in _LIVE_VITALS_CLAIM_RE.finditer(unquoted):
                    sent = _sentence_window(unquoted, vm.start(), vm.end())
                    if _HYPOTHETICAL_RE.search(sent):
                        continue
                    nums = re.findall(r"\d+(?:\.\d+)?", vm.group(0))
                    if nums and ctx and all(n in ctx for n in nums):
                        continue
                    hits.append("states unverified live hardware vitals")
                    break

        if _SCAN_NARRATION.search(unquoted) and _RESULTS_REPORT.search(unquoted) and not _meta:
            hits.append("narrates a scan and reports results")
    except Exception:
        return []
    return sorted(set(hits))


def caveat(hits: list) -> str:
    """The honesty flag to append, or '' when clean. Does not alter the content
    above it -- just marks it as not-a-real-result."""
    if not hits:
        return ""
    return "\n\n" + _SOFT["action_honesty_caveat"].strip()
