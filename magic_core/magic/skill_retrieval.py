"""Unified, signal-weighted skill retrieval for chat and battles (Magic 2.5).

Ranks non-deprecated skill cards by trigger relevance (regex trigger_matcher +
stopword-filtered trigger_when + capped name/purpose overlap) plus track record
(active status and wins - losses), so proven skills reliably outrank untested
or failing candidates in both chat prompts and battle openings.
"""
from __future__ import annotations

import re
from typing import Callable, Optional, Sequence

from .types import Skill

STOP_WORDS = frozenset((
    "this", "that", "with", "from", "when", "into", "your", "these", "those",
    "code", "test", "tests", "file", "files", "function", "method", "task",
    "them", "then", "have", "must", "each", "only", "keep", "which", "want",
    "about", "please", "check", "would", "could", "should", "there", "where",
    "their", "using", "what", "whats", "some", "make", "need",
))


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]{4,}", (text or "").lower())
            if w not in STOP_WORDS}


def score_skill_query(skill: Skill, query: str) -> int:
    """Relevance score of `skill` for `query`. 0 = no match."""
    hay = (query or "").lower()
    score = 0
    if skill.trigger_matcher:
        try:
            # leading word boundary: a trigger like "use|call" must not fire
            # inside "because" / "recall" (prefix triggers like "functio" still work)
            if re.search(r"(?<![A-Za-z0-9_])(?:" + skill.trigger_matcher + ")", hay, re.IGNORECASE):
                score += 6
        except re.error:
            pass
    q_words = _words(hay)
    if not q_words:
        return score
    trig_words = _words(skill.trigger_when)
    score += len(trig_words & q_words)
    # Capped name + purpose overlap helps surface cards whose trigger_when is
    # terse, without letting generic purpose words outweigh trigger_when.
    meta_words = _words(f"{skill.name} {skill.purpose}") - trig_words
    score += min(2, len(meta_words & q_words))
    return score


def track_bonus(skill: Skill) -> float:
    """Small tiebreaker favoring active, winning skills over failing/untested ones."""
    bonus = 1.5 if getattr(skill, "status", "") == "active" else 0.0
    rec = getattr(skill, "record", None)
    if rec is not None:
        net = int(getattr(rec, "wins", 0)) - int(getattr(rec, "losses", 0))
        bonus += min(2.0, max(-2.0, net * 0.5))
    return bonus


def rank_skills(
    skills: Sequence[Skill],
    query: str,
    *,
    limit: int = 3,
    min_score: int = 2,
    embed_fn: Optional[Callable[[str, str], float]] = None,
    statuses: Sequence[str] = ("active", "candidate"),
    use_reranker: bool = False,
    rerank_min: float = 0.01,
    strong_lexical: int = 8,
) -> list[Skill]:
    """Return up to `limit` skills that genuinely match `query`, best first.

    Only cards with a real lexical/trigger match (score >= min_score) are
    eligible -- a query nothing matches returns [] (inject 0 cards). Among
    the matches, relevance leads: track record is only a small tiebreaker
    (it used to dominate, so the same high-win cards appeared everywhere).
    With `use_reranker` and the CPU FlashRank reranker enabled, the matched
    pool is re-ordered by cross-encoder relevance; otherwise lexical order
    stands. Deprecated (Failed) cards are never returned.

    With the reranker ON it also GATES: a lexically matched card is kept only
    if FlashRank confirms it (score >= rerank_min) or the lexical match is
    strong (>= strong_lexical: a trigger hit plus 2+ corroborating words). A
    lone keyword hit ("upgrade" in "how do you like the RAM upgrade") then no
    longer drags in package-upgrade cards."""
    allowed = {s for s in statuses if s != "deprecated"}
    scored: list[tuple[float, int, Skill]] = []
    for idx, s in enumerate(skills):
        if getattr(s, "status", "") not in allowed:
            continue
        rel = score_skill_query(s, query)
        if rel < min_score:
            continue
        rank = float(rel) + 0.25 * track_bonus(s)
        if embed_fn is not None:
            try:
                rank += float(embed_fn(query, f"{s.name} {s.purpose} {s.trigger_when}"))
            except Exception:
                pass
        scored.append((rank, -idx, s))
    scored.sort(key=lambda t: (-t[0], -t[1]))
    pool = [s for _r, _i, s in scored]
    if use_reranker and pool and (query or "").strip():
        try:
            from .. import reranker as _rr
            ce = _rr.score(query, [f"{s.name}: {s.purpose}. When: {s.trigger_when}. " + " ".join(s.procedure[:3])
                                   for s in pool])
        except Exception:
            ce = None
        if ce is not None:   # else: fail open to the lexical order above
            lex = {id(s): score_skill_query(s, query) for s in pool}
            keep = [(c, i, s) for i, (s, c) in enumerate(zip(pool, ce))
                    if c >= rerank_min or lex[id(s)] >= strong_lexical]
            keep.sort(key=lambda t: (-t[0], t[1]))
            pool = [s for _c, _i, s in keep]

    out: list[Skill] = []
    seen: set[str] = set()
    for s in pool:
        if s.name in seen:
            continue
        seen.add(s.name)
        out.append(s)
        if len(out) >= limit:
            break
    return out
