"""Deterministic `/do` on_done oracle -- no LLM call.

`/do` answers a live-state question by running read-only probes (df, ps,
systemctl status, journalctl, free, nvidia-smi, ...). Before its DONE is
accepted, this checks the answer against what the probes actually printed:

  1. every probe the reply CITES (a `backticked` command, a "$ cmd" line, or a
     known probe tool named in prose with flags, e.g. "df -h shows") actually
     ran in this battle and returned non-empty output;
  2. every NUMERIC claim in the reply ("45%", "507G", "31 GiB", "3 failed
     units", "2402 MHz") traces back to a number in some probe's output
     (exact, same value, or the probe value rounded to the reply's precision);
  3. an answer that makes numeric claims ran at least one probe with output.

Numbers that come from the question itself, from the cited commands
(`head -n 5`), list markers, and years / dates in the question are not claims.
Returns (passed, signal) -- the signal is fed back to the model on rejection.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

PROBE_TOOLS = (
    "df", "du", "free", "ps", "top", "htop", "uptime", "vmstat", "iostat", "mpstat", "lsblk", "blkid",
    "findmnt", "mount", "systemctl", "journalctl", "loginctl", "docker", "podman", "ip", "ss", "netstat",
    "nvidia-smi", "sensors", "uname", "hostnamectl", "lscpu", "lsusb", "lspci", "dmesg", "cat", "head",
    "tail", "grep", "rg", "find", "ls", "stat", "file", "strings", "readelf", "objdump", "nm", "jadx",
    "pacman", "checkupdates", "who", "w", "last", "date", "timedatectl", "zramctl", "swapon", "smartctl",
)
_PROBE_ALT = "|".join(re.escape(t) for t in sorted(PROBE_TOOLS, key=len, reverse=True))
_BACKTICK_RE = re.compile(r"`([^`\n]{2,160})`")
_DOLLAR_RE = re.compile(r"(?m)^\s*\$\s+(.+)$")
_PROSE_CMD_RE = re.compile(rf"(?<![\w/.-])({_PROBE_ALT})((?:\s+-{{1,2}}[A-Za-z][\w-]*)+)")
_NUM_RE = re.compile(r"(?<![\w.])(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)(\s?(?:%|(?:[KMGTP]i?B?|°?C|ms|MHz|GHz|W|V|"
                     r"rpm|cores?|units?|processes|days?|hours?|min(?:utes)?|s|seconds?)\b))?", re.I)
_LIST_MARKER_RE = re.compile(r"(?m)^\s*\d+[.)]\s")


@dataclass
class Probe:
    cmd: str
    ok: bool
    output: str


@dataclass
class OracleResult:
    passed: bool
    signal: str
    cited_missing: list = field(default_factory=list)
    cited_empty: list = field(default_factory=list)
    unverified_numbers: list = field(default_factory=list)
    probes_with_output: int = 0


_READONLY_INSPECT_TOOLS = frozenset({
    "read_file", "read_files", "view_file", "list_dir", "grep",
    "repo_map", "find_symbol", "find_callers", "lsp_definition",
    "lsp_references", "lsp_diagnostics", "git_diff", "read_ref", "mcp_read",
})


def _strip_exit(out: str) -> str:
    return re.sub(r"^\[exit -?\d+\]\n?", "", out or "").strip()


def probes_from_transcript(transcript: Any) -> list[Probe]:
    out = []
    for st in getattr(transcript, "steps", None) or []:
        if getattr(st, "kind", "") != "tool":
            continue
        tname = str(getattr(st, "tool_name", "") or "")
        args = getattr(st, "tool_args", None) or {}
        res = str(getattr(st, "tool_result", "") or "")
        if tname == "run_shell":
            cmd = str(args.get("cmd") or args.get("command") or "").strip()
            m = re.match(r"^\[exit (-?\d+)\]", res)
            ok = (m is None or m.group(1) == "0") and getattr(st, "content", "ok") != "error"
            out.append(Probe(cmd=cmd, ok=ok, output=_strip_exit(res)))
        elif tname in _READONLY_INSPECT_TOOLS:
            arg_str = " ".join(
                str(v) for v in args.values() if isinstance(v, (str, int, float))
            ).strip()[:160]
            cmd = f"{tname} {arg_str}".strip()
            ok = getattr(st, "content", "ok") != "error"
            out.append(Probe(cmd=cmd, ok=ok, output=res.strip()))
    return out


def _first_word(cmd: str) -> str:
    toks = [t for t in re.split(r"\s+", cmd.strip()) if t and not re.match(r"^[A-Za-z_]\w*=", t)]
    while toks and toks[0] in ("sudo", "env", "nice", "timeout", "command"):
        toks = toks[1:]
    return toks[0].rsplit("/", 1)[-1].lower() if toks else ""


def cited_commands(reply: str) -> list[str]:
    """Commands the reply presents as having been run."""
    cites: list[str] = []
    for m in _BACKTICK_RE.finditer(reply or ""):
        span = m.group(1).strip()
        if _first_word(span) in PROBE_TOOLS:
            cites.append(span)
    for m in _DOLLAR_RE.finditer(reply or ""):
        cites.append(m.group(1).strip())
    for m in _PROSE_CMD_RE.finditer(reply or ""):
        span = (m.group(1) + m.group(2)).strip()
        if not any(span in c for c in cites):
            cites.append(span)
    seen, out = set(), []
    for c in cites:
        k = re.sub(r"\s+", " ", c)
        if k not in seen:
            seen.add(k)
            out.append(k)
    return out


def _matching_probe(cite: str, probes: list[Probe]) -> "Probe | None":
    fw = _first_word(cite)
    cite_n = re.sub(r"\s+", " ", cite).strip()
    best = None
    for p in probes:
        pn = re.sub(r"\s+", " ", p.cmd)
        if cite_n in pn or pn in cite_n:
            return p
        # toolhost aliases `cat`/`head`/`tail` -> `read_file` and `ls` -> `list_dir`
        if fw in ("cat", "head", "tail") and (pn.startswith("read_file ") or pn.startswith("view_file ")):
            target = pn.split(" ", 1)[1].strip()
            if target and target in cite_n:
                return p
        if fw == "ls" and pn.startswith("list_dir"):
            target = pn.split(" ", 1)[1].strip() if " " in pn else "."
            if target in cite_n or target == ".":
                return p
        # same tool, every flag the reply cites was used
        if fw and fw in [_first_word(seg) for seg in re.split(r"\|\||&&|[|;]", p.cmd)]:
            flags = re.findall(r"\s(-{1,2}[\w-]+)", " " + cite_n)
            if all(f in pn for f in flags):
                best = best or p
    return best


def _numbers(text: str) -> list[tuple[str, float, int]]:
    """[(as written, value, decimals)]"""
    out = []
    for m in _NUM_RE.finditer(text or ""):
        raw = m.group(1)
        try:
            val = float(raw.replace(",", ""))
        except ValueError:
            continue
        dec = len(raw.split(".", 1)[1]) if "." in raw else 0
        out.append((raw + (m.group(2) or ""), val, dec))
    return out


def _claim_numbers(reply: str, question: str, cites: Iterable[str]) -> list[tuple[str, float, int]]:
    text = _LIST_MARKER_RE.sub(" ", reply or "")
    text = _BACKTICK_RE.sub(" ", text)                          # numbers inside commands aren't claims
    text = _DOLLAR_RE.sub(" ", text)
    for c in cites:
        text = text.replace(c, " ")
    q_vals = {v for _, v, _ in _numbers(question)}
    claims = []
    for raw, val, dec in _numbers(text):
        has_unit = not re.fullmatch(r"[\d.,]+", raw)
        if val in q_vals:
            continue
        if not has_unit and dec == 0 and val < 10:
            continue                                              # "2 services", "one of 3" -- too common to police
        if not has_unit and dec == 0 and 1900 <= val <= 2100:
            continue                                              # bare years
        claims.append((raw, val, dec))
    return claims


def _traces(val: float, dec: int, out_vals: list[float]) -> bool:
    for ov in out_vals:
        if abs(ov - val) < 1e-9:
            return True
        if round(ov, dec) == round(val, dec):
            return True
        # 1024/1000 unit-prefix conversions (e.g. 31 GiB vs 33 GB) are NOT accepted: a
        # converted figure must be shown with the probe's own number.
    return False


_READ_SHOW_Q_RE = re.compile(
    r"(?:^\s*(?:cat|head|tail|ls|show|print|dump|read)\b"
    r"|\b(?:contents?\s+of|what(?:'s| is)\s+in|docker\s+(?:logs|ps|inspect))\b)",
    re.I,
)
_GENERIC_OUTPUT_WORDS = frozenset({
    "file", "files", "line", "lines", "content", "contents", "output", "here",
    "there", "this", "that", "from", "with", "have", "your", "what", "which",
    "about", "into", "some", "more", "home", "mickey", "user", "stack",
    "docker", "compose", "container", "containers", "logs", "status", "check",
    "show", "read", "list",
})


def is_direct_read_request(question: str) -> bool:
    return bool(_READ_SHOW_Q_RE.search((question or "").strip()))


def reply_omits_probe_output(reply: str, probes: Iterable[Probe], question: str = "") -> bool:
    """True when `reply` ends with a trailing ':' or omits actual probe output on
    a read/cat/show/logs question."""
    r = (reply or "").strip()
    if not r or r.endswith(":"):
        return True
    if not is_direct_read_request(question):
        return False
    if "```" in r:
        return False
    q_words = set(re.findall(r"[a-z0-9_.-]{3,}", (question or "").lower()))
    r_low = r.lower()
    probe_tokens: set[str] = set()
    for p in probes:
        if not (p.output or "").strip():
            continue
        for tok in re.findall(r"[a-z0-9_./:-]{3,}", p.output.lower()):
            if tok in _GENERIC_OUTPUT_WORDS or tok in q_words:
                continue
            probe_tokens.add(tok)
    if not probe_tokens:
        return False
    return not any(tok in r_low for tok in probe_tokens)


def check(reply: str, probes: list[Probe], question: str = "") -> OracleResult:
    reply = reply or ""
    cites = cited_commands(reply)
    missing, empty = [], []
    for c in cites:
        p = _matching_probe(c, probes)
        if p is None:
            missing.append(c)
        elif not p.output.strip():
            empty.append(c)
    with_output = [p for p in probes if p.output.strip()]
    out_vals = [v for p in with_output for _, v, _ in _numbers(p.output)]
    unverified = [raw for raw, val, dec in _claim_numbers(reply, question, cites)
                  if not _traces(val, dec, out_vals)]
    problems = []
    if with_output and reply.strip().endswith(":"):
        problems.append("reply ends with ':' and omits the actual content -- include the real probe output")
    elif with_output and reply_omits_probe_output(reply, with_output, question):
        problems.append("reply omits the requested probe output -- include the actual file/command output")
    if missing:
        problems.append("cited but never run: " + ", ".join(f"`{c}`" for c in missing))
    if empty:
        problems.append("ran but printed nothing: " + ", ".join(f"`{c}`" for c in empty))
    if unverified:
        problems.append("numbers not found in any probe output: " + ", ".join(unverified[:12]))
    if not with_output and _claim_numbers(reply, question, cites):
        problems.append("the answer states figures but no probe produced any output")
    passed = not problems
    signal = ("verified: every cited probe ran with output and every figure traces to probe output"
              if passed else "\n".join(f"- {x}" for x in problems))
    return OracleResult(passed=passed, signal=signal, cited_missing=missing, cited_empty=empty,
                        unverified_numbers=unverified, probes_with_output=len(with_output))


def on_done_for(question: str):
    """An on_done(transcript, final) callable for run_battle."""
    def _on_done(transcript, final):
        r = check(final or "", probes_from_transcript(transcript), question)
        return r.passed, r.signal
    return _on_done
