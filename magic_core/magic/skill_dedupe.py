"""Skill Card + LoRA exemplar de-duplication (shared by cleanup and save paths).

Cards: two cards are duplicates when their normalized names match, or the
normalized word sets of `purpose + trigger_when + procedure` have Jaccard
similarity >= NEAR_DUP_JACCARD. When duplicates collide, the keeper is chosen
by `keeper_rank`: Passed (active) > Draft (candidate) > Failed (deprecated),
then net wins, then uses, then newer.

Exemplars: identified by (target, solution_hash), where the solution hash is a
whitespace-normalized SHA-1 of the ```diff block (or the whole reply when no
diff). Zoids bouts keep at most MAX_PER_TARGET distinct verified trajectories
per target so toy puzzles cannot swamp the dataset; real /fix and /build wins
are never capped (they don't go through the Zoids harvester).
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Iterable, Optional, Sequence

NEAR_DUP_JACCARD = 0.75
MAX_PER_TARGET = 2

_STATUS_RANK = {"active": 3, "candidate": 2, "deprecated": 1}
_WORD_RE = re.compile(r"[a-z0-9_]{3,}")
_STOP = frozenset((
    "the", "and", "for", "with", "that", "this", "from", "into", "your", "you", "are",
    "before", "after", "when", "then", "than", "not", "don", "only", "each", "every",
    "agent", "ensure", "make", "sure", "correctly", "task", "its", "it's", "any", "all",
))
# Draft/Failed text that only describes harness plumbing that no longer exists
# (the pre-Gemma-4 GBNF / ReAct envelope era) is not an actionable coding skill.
_OBSOLETE_RE = re.compile(r"\b(gbnf|grammar[- ]constrain\w*|react envelope|json envelope|tool[_ ]call format)\b",
                          re.IGNORECASE)


# --------------------------------------------------------------------- cards

def _get(card: Any, key: str, default: Any = None) -> Any:
    if isinstance(card, dict):
        return card.get(key, default)
    return getattr(card, key, default)


def _record(card: Any) -> dict[str, Any]:
    r = _get(card, "record") or {}
    if not isinstance(r, dict):
        r = {k: getattr(r, k, 0) for k in ("uses", "wins", "losses")}
    return r


def norm_name(card: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(_get(card, "name") or "").lower()).strip("-")


def card_words(card: Any) -> frozenset[str]:
    proc = _get(card, "procedure") or []
    if isinstance(proc, str):
        proc = [proc]
    text = " ".join([str(_get(card, "purpose") or ""), str(_get(card, "trigger_when") or "")]
                    + [str(p) for p in proc]).lower()
    return frozenset(w for w in _WORD_RE.findall(text) if w not in _STOP)


def jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def keeper_rank(card: Any) -> tuple:
    r = _record(card)
    wins, losses, uses = int(r.get("wins") or 0), int(r.get("losses") or 0), int(r.get("uses") or 0)
    return (_STATUS_RANK.get(str(_get(card, "status") or "candidate"), 2),
            wins - losses, uses, float(_get(card, "created") or 0.0))


def find_duplicate(candidate: Any, existing: Iterable[Any], *,
                   threshold: float = NEAR_DUP_JACCARD) -> Optional[Any]:
    """The first existing card (any status) that `candidate` duplicates."""
    cname, cwords = norm_name(candidate), card_words(candidate)
    for s in existing:
        if s is candidate:
            continue
        if cname and cname == norm_name(s):
            return s
        if jaccard(cwords, card_words(s)) >= threshold:
            return s
    return None


def junk_reason(card: Any) -> str:
    """Why a Draft/Failed card is junk ('' if it isn't). Passed cards are never junk."""
    status = str(_get(card, "status") or "candidate")
    if status == "active":
        return ""
    purpose = str(_get(card, "purpose") or "").strip()
    proc = _get(card, "procedure") or []
    if isinstance(proc, str):
        proc = [proc]
    steps = [str(p).strip() for p in proc if str(p).strip()]
    if not purpose:
        return "empty purpose"
    if not steps:
        return "no procedure steps"
    if sum(len(s) for s in steps) < 40:
        return "procedure too short to act on"
    text = " ".join([purpose, str(_get(card, "trigger_when") or "")] + steps)
    if _OBSOLETE_RE.search(text) and len(steps) <= 3:
        return "describes obsolete GBNF/grammar harness plumbing"
    r = _record(card)
    uses, wins, losses = int(r.get("uses") or 0), int(r.get("wins") or 0), int(r.get("losses") or 0)
    if status == "deprecated" and uses == 0:
        return "failed card that was never used"
    if status == "candidate" and uses >= 10 and losses >= 3 * max(1, wins):
        return f"draft that keeps losing ({wins}W/{losses}L over {uses} uses)"
    return ""


def plan_card_cleanup(cards: Sequence[Any], *, threshold: float = NEAR_DUP_JACCARD) -> list[dict[str, Any]]:
    """Return removal decisions [{card, reason, kept}] -- best card of each
    duplicate cluster is kept; junk Draft/Failed cards are dropped."""
    removals: list[dict[str, Any]] = []
    removed_ids: set[int] = set()
    # junk first (so a junk card can't be chosen as a cluster keeper)
    for c in cards:
        why = junk_reason(c)
        if why:
            removals.append({"card": c, "reason": why, "kept": None})
            removed_ids.add(id(c))
    live = [c for c in cards if id(c) not in removed_ids]
    live.sort(key=keeper_rank, reverse=True)       # best first -> becomes the keeper
    kept: list[Any] = []
    kept_words: list[frozenset[str]] = []
    kept_names: dict[str, Any] = {}
    for c in live:
        n, w = norm_name(c), card_words(c)
        dup = kept_names.get(n) if n else None
        how = "same name" if dup is not None else ""
        if dup is None:
            for k, kw in zip(kept, kept_words):
                j = jaccard(w, kw)
                if j >= threshold:
                    dup, how = k, f"near-duplicate (Jaccard {j:.2f})"
                    break
        if dup is not None:
            removals.append({"card": c, "reason": f"duplicate of {_get(dup, 'name')} ({how})", "kept": dup})
            continue
        kept.append(c)
        kept_words.append(w)
        if n:
            kept_names[n] = c
    return removals


# ----------------------------------------------------------------- exemplars

_DIFF_RE = re.compile(r"```diff\n(.*?)```", re.DOTALL)
_TARGET_FROM_BID = re.compile(r"^zoidv2_(.+)_\d+$")


def exemplar_target(row: dict[str, Any]) -> str:
    meta = row.get("meta") or {}
    t = str(meta.get("target") or "")
    if t:
        return t
    m = _TARGET_FROM_BID.match(str(meta.get("battle_id") or ""))
    return m.group(1) if m else ""


def solution_hash(reply: str) -> str:
    m = _DIFF_RE.search(reply or "")
    body = m.group(1) if m else (reply or "")
    # ignore diff index lines / hunk offsets / whitespace so the same fix hashes the same
    lines = [ln for ln in body.splitlines()
             if not ln.startswith(("index ", "@@", "diff --git", "--- ", "+++ "))]
    norm = re.sub(r"\s+", " ", "\n".join(lines)).strip().lower()
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]


def exemplar_reply(row: dict[str, Any]) -> str:
    for m in row.get("messages") or []:
        if m.get("role") == "assistant":
            return str(m.get("content") or "")
    return ""


def plan_exemplar_cleanup(rows: Sequence[dict[str, Any]], *,
                          max_per_target: int = MAX_PER_TARGET) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(keep, drop) for a Zoids exemplar list. Rows without a Zoids target
    (real /fix, /build, /good) are always kept and never capped. Within a
    target the newest distinct solutions win (diff-bearing first)."""
    keep: list[dict[str, Any]] = []
    drop: list[dict[str, Any]] = []
    by_target: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        src = str((r.get("meta") or {}).get("source") or "")
        tgt = exemplar_target(r)
        if src != "zoids_battle" or not tgt:
            keep.append(r)
            continue
        by_target.setdefault(tgt, []).append(r)
    for tgt, items in by_target.items():
        items = sorted(items, key=lambda r: ("```diff" in exemplar_reply(r), _ts(r)), reverse=True)
        seen: set[str] = set()
        n = 0
        for r in items:
            h = solution_hash(exemplar_reply(r))
            if h in seen:
                drop.append({"row": r, "reason": f"{tgt}: duplicate solution {h}"})
                continue
            if n >= max_per_target:
                drop.append({"row": r, "reason": f"{tgt}: over per-target cap ({max_per_target})"})
                continue
            seen.add(h)
            n += 1
            keep.append(r)
    keep.sort(key=_ts)
    return keep, drop


def _ts(row: dict[str, Any]) -> str:
    """Sortable timestamp: meta.ts is an ISO-8601 'Z' string (sorts lexically)."""
    return str((row.get("meta") or {}).get("ts") or "")


def admit_zoid_exemplar(existing_rows: Sequence[dict[str, Any]], target: str, reply: str, *,
                        max_per_target: int = MAX_PER_TARGET) -> tuple[bool, str, str]:
    """Save-time gate for the Zoids harvester: (ok, reason, solution_hash)."""
    h = solution_hash(reply)
    n = 0
    for r in existing_rows:
        if exemplar_target(r) != target:
            continue
        if solution_hash(exemplar_reply(r)) == h:
            return False, "duplicate_solution", h
        n += 1
    if max_per_target > 0 and n >= max_per_target:
        return False, "per_target_cap", h
    return True, "", h
