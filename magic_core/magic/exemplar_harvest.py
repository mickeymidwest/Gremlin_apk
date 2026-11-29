"""Verified coding exemplars for data/lora_exemplars.jsonl (Zoids, /fix, /build).

Every coding exemplar must carry a NON-EMPTY diff -- a "Fixed it." summary
without the patch teaches a LoRA nothing. The assistant turn is:

    <final message>

    Reasoning summary: <compact excerpt of the model's thinking, if any>

    ```diff
    <the verified patch>
    ```

    Verified: <how it was checked>

Zoids bouts are additionally deduplicated + capped per target in
zoids_v2.harvest_verified_exemplar; /fix and /build wins (source "fix" /
"build") are never capped.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any, Iterable, Optional

from .. import lora_dataset

DIFF_MAX_CHARS = 6000
REASONING_MAX_CHARS = 600
_ACTION_RE = re.compile(r"\bACTION\s*:", re.IGNORECASE)


def _git(work: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(work), *args], capture_output=True, text=True, timeout=15)


def battle_diff(work_dir: str | Path, *, base: str = "magic-start", max_chars: int = DIFF_MAX_CHARS) -> str:
    """Unified diff of everything the battle changed since `base` (the tag
    run_battle sets): tracked edits -- committed or not -- PLUS brand-new
    untracked files (e.g. a fuzz harness written via the shell), which a plain
    `git diff base..HEAD` silently missed. "" if there's no such baseline."""
    work = Path(work_dir)
    try:
        if _git(work, "rev-parse", "--verify", "--quiet", base).returncode != 0:
            return ""
        out = _git(work, "diff", base).stdout or ""
        others = [ln for ln in (_git(work, "ls-files", "--others", "--exclude-standard").stdout or "").splitlines()
                  if ln.strip()]
        for rel in others[:20]:
            nd = subprocess.run(["git", "-C", str(work), "diff", "--no-index", "--", "/dev/null", rel],
                                capture_output=True, text=True, timeout=15).stdout or ""
            out += nd
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return out.strip()[:max_chars]


def reasoning_summary(transcript: Any, max_chars: int = REASONING_MAX_CHARS) -> str:
    """Compact reasoning: the model's own thinking excerpt when captured
    (battle._note_reasoning), else the prose it wrote before its last ACTION."""
    buf = list(getattr(transcript, "_reasoning", None) or [])
    if buf:
        return re.sub(r"\s+", " ", buf[-1]).strip()[:max_chars]
    for st in reversed(list(getattr(transcript, "steps", None) or [])):
        if getattr(st, "kind", "") != "model":
            continue
        prose = _ACTION_RE.split(st.content or "", maxsplit=1)[0]
        prose = re.sub(r"\s+", " ", prose).strip()
        if len(prose) >= 20 and not prose.upper().startswith("DONE"):
            return prose[:max_chars]
    return ""


def format_coding_reply(transcript: Any, diff: str, *, verified_note: str = "") -> str:
    parts: list[str] = []
    final = (getattr(transcript, "final_message", "") or "").strip()
    if final:
        parts.append(final)
    why = reasoning_summary(transcript)
    if why:
        parts.append(f"Reasoning summary: {why}")
    if diff.strip():
        parts.append("```diff\n" + diff.strip() + "\n```")
    if verified_note:
        parts.append(f"Verified: {verified_note}")
    return "\n\n".join(parts).strip()


def has_diff(reply: str) -> bool:
    m = re.search(r"```diff\n(.*?)```", reply or "", re.DOTALL)
    return bool(m and m.group(1).strip())


def save_coding_exemplar(
    project_root: str | Path,
    *,
    source: str,
    prompt: str,
    transcript: Any,
    diff: str,
    verified_note: str,
    head: str = "",
    tags: Optional[Iterable[str]] = None,
    extra_meta: Optional[dict[str, Any]] = None,
) -> dict:
    """Save a verified /fix or /build win (uncapped). Refuses an empty diff."""
    if not (diff or "").strip():
        return {"ok": True, "saved": False, "reason": "empty_diff"}
    from .skill_dedupe import solution_hash
    reply = format_coding_reply(transcript, diff, verified_note=verified_note)
    meta = {"verified": True, "solution_hash": solution_hash(reply)}
    meta.update(extra_meta or {})
    return lora_dataset.save_exemplar(project_root, prompt=prompt.strip(), reply=reply, head=head,
                                      source=source, mode=source, tags=list(tags or [source]),
                                      extra_meta=meta)
