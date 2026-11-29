"""Magic skill lifecycle (MAGIC.md section 3).

§14 thresholds: a candidate is promoted after 3 wins on battles it was
NOT compiled from; an active skill is deprecated after 3 losses. Because
a skill is compiled once and only used on later battles, every win/loss
recorded here is already "non-origin" -- so the count is just `record.wins`.

update_records() is called once per battle with that battle's outcome and
which skills it invoked; audit() sweeps statuses afterward.
"""
from __future__ import annotations

from typing import Sequence

from .types import BattleResult, Skill

PROMOTE_WINS = 3
DEPRECATE_LOSSES = 3
# a candidate loadable into this many battles without ever being invoked
# (~3 full target rotations) is dead weight diluting retrieval. Retire it
# to _deprecated/ -- recoverable, not deleted.
STALE_CANDIDATE_BATTLES = 40


def update_records(skills: Sequence[Skill], result: BattleResult, score_delta: float) -> None:
    invoked = set(result.transcript.skills_invoked)
    shown = result.transcript.skills_available or []
    # only the ReAct path does real top-N retrieval (<=~10 shown). the
    # method_builder path reports "everything loadable" and never actually
    # puts a card in front of the model -> not a staleness signal.
    shown = set(shown) if 0 < len(shown) <= 12 else None
    # A skill is credited a "win" when the battle it was used in either
    # passed OR made real forward progress (score climbed a fair amount).
    # On a box where a full pass is rare, "did this skill help" is the
    # signal that should promote a card -- not only "did everything pass".
    helped = result.won or score_delta >= 0.25
    for s in skills:
        if shown is not None and s.id in shown and s.status != "deprecated":
            s.record.battles_available += 1
        if s.id not in invoked:
            continue
        s.record.uses += 1
        s.record.last_used_battle = result.battle_id
        s.record.score_deltas.append(round(score_delta, 4))
        if helped:
            s.record.wins += 1
        elif score_delta <= 0.0:
            s.record.losses += 1
        # a small positive delta (0 < d < 0.25) is neither -- no signal


def audit(skills: Sequence[Skill]) -> list[str]:
    """Returns a list of human-readable transitions that happened."""
    changes = []
    for s in skills:
        if s.status == "candidate" and s.record.wins >= PROMOTE_WINS and s.record.wins > s.record.losses:
            s.status = "active"
            changes.append(f"{s.name}: candidate -> active ({s.record.wins}W/{s.record.losses}L)")
        elif s.status == "active" and s.record.losses >= DEPRECATE_LOSSES and s.record.losses > s.record.wins:
            s.status = "deprecated"
            changes.append(f"{s.name}: active -> deprecated ({s.record.wins}W/{s.record.losses}L)")
        elif (s.status == "candidate" and s.record.uses == 0
              and s.record.battles_available >= STALE_CANDIDATE_BATTLES):
            s.status = "deprecated"
            changes.append(f"{s.name}: candidate -> deprecated "
                           f"(never invoked in {s.record.battles_available} battles)")
    changes += _dedupe_identical(skills)
    return changes


def _dedupe_identical(skills: Sequence[Skill]) -> list[str]:
    """Fold true-duplicate ACTIVE cards (identical purpose + trigger_when, even
    under different auto-generated names) into the best one and retire the rest
    to deprecated. The library prunes its own duplicates as part of the normal
    post-battle sweep, so near-dupes from reckoning can't accumulate and dilute
    retrieval. Operates in place on the in-memory list; the caller's
    write_skills persists it. Records are merged into the keeper so no earned
    history is lost."""
    from .skill_collision import _identical_active_groups
    active = [s for s in skills if s.status != "deprecated"]
    changes: list[str] = []
    for group in _identical_active_groups(active):
        keeper = max(group, key=lambda s: (s.record.wins, s.record.uses, -s.created))
        for x in group:
            if x.id == keeper.id:
                continue
            keeper.record.uses += x.record.uses
            keeper.record.wins += x.record.wins
            keeper.record.losses += x.record.losses
            keeper.record.score_deltas = list(keeper.record.score_deltas) + list(x.record.score_deltas)
            x.status = "deprecated"
            changes.append(f"{x.name}: active -> deprecated (duplicate of {keeper.name})")
    return changes


def loadable(skills: Sequence[Skill]) -> list[Skill]:
    """Skills eligible to be loaded into a resurrection context: anything
    not deprecated. (candidates are loaded too -- that is how they earn
    the record that promotes them.)"""
    return [s for s in skills if s.status != "deprecated"]


# ---------------------------------------------------------------------------
# Live / Zoids v2 outcome tracking for cards that were actually INJECTED
# ---------------------------------------------------------------------------
# Credit goes only to cards that were put in front of the model for this
# bout/run (transcript.skills_available) -- never to cards that merely matched
# a regex somewhere. Promotion/demotion here uses stricter "consistent"
# thresholds than audit() because every outcome is a verified pass/fail.
LIVE_PROMOTE_WINS = 3          # Draft -> Passed: >= 3 verified wins AND wins >= 2x losses
LIVE_DRAFT_FAIL_LOSSES = 4     # Draft -> Failed: >= 4 losses AND losses >= 3x wins
LIVE_ACTIVE_FAIL_LOSSES = 6    # Passed -> Failed: >= 6 losses AND losses > 2x wins


def _live_transition(s: Skill, *, allow_promotion: bool) -> str:
    r = s.record
    if s.status == "candidate":
        if allow_promotion and r.wins >= LIVE_PROMOTE_WINS and r.wins >= 2 * r.losses:
            s.status = "active"
            return f"{s.name}: Draft -> Passed ({r.wins}W/{r.losses}L)"
        if r.losses >= LIVE_DRAFT_FAIL_LOSSES and r.losses >= 3 * max(1, r.wins):
            s.status = "deprecated"
            return f"{s.name}: Draft -> Failed ({r.wins}W/{r.losses}L)"
    elif s.status == "active":
        if r.losses >= LIVE_ACTIVE_FAIL_LOSSES and r.losses > 2 * r.wins:
            s.status = "deprecated"
            return f"{s.name}: Passed -> Failed ({r.wins}W/{r.losses}L)"
    return ""


def record_injected_outcome(store, injected_ids, won: bool, battle_id: str = "",
                            *, allow_promotion: bool = True) -> list[str]:
    """Update win/loss on every card in `injected_ids` with this verified
    outcome, apply the live promotion/demotion rules, and persist ONLY the
    touched cards (one file each -- no full-library rewrite / git churn).
    Returns human-readable status transitions."""
    wanted = {str(i) for i in (injected_ids or ()) if i}
    if not wanted:
        return []
    changes: list[str] = []
    for s in store.read_skills():
        if s.id not in wanted or s.status == "deprecated":
            continue
        old_path = store._skill_path(s.name)
        s.record.uses += 1
        if won:
            s.record.wins += 1
        else:
            s.record.losses += 1
        s.record.score_deltas.append(1.0 if won else 0.0)
        del s.record.score_deltas[:-50]
        if battle_id:
            s.record.last_used_battle = battle_id
        why = _live_transition(s, allow_promotion=allow_promotion)
        if s.status == "deprecated":
            store._deprecated_dir.mkdir(parents=True, exist_ok=True)
            from .store import slug as _slug
            store._write_skill_file(store._deprecated_dir / f"{_slug(s.name)}__{s.id[-8:]}.yaml", s)
            if old_path.exists():
                old_path.unlink()
        else:
            store._write_skill_file(old_path, s)
        if why:
            changes.append(why)
    try:
        from .store import invalidate_skills_cache
        invalidate_skills_cache()
    except Exception:
        pass
    return changes
