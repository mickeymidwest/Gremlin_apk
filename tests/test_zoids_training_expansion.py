"""Skill-card dedup/pruning, LoRA exemplar dedup + per-target cap, and the
Zoids scheduler's anti-repetition rules."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import yaml

from magic_core import lora_dataset
from magic_core.magic import skill_dedupe as sd
from magic_core.magic import zoids_v2
from magic_core.magic.store import Store
from magic_core.magic.types import Skill, Task

REPO = Path(__file__).resolve().parents[1]


def card(name, status="candidate", purpose="p",
         proc=("step one is clearly long enough to act on", "step two is also a real instruction"),
         trigger="when x", wins=0, losses=0, uses=0, created=1.0):
    return {"name": name, "status": status, "purpose": purpose, "trigger_when": trigger,
            "procedure": list(proc), "created": created,
            "record": {"uses": uses, "wins": wins, "losses": losses}}


# ------------------------------------------------------------------ cards

def test_near_duplicates_keep_passed_over_draft_and_failed():
    base = dict(purpose="verify the change with a green test run before saying done",
                proc=("run the project's test command after every edit",
                      "read the failing assertion and fix that exact cause"))
    passed = card("verify-done", "active", wins=5, losses=1, uses=9, **base)
    draft = card("verify-before-done", "candidate", uses=2, **base)
    failed = card("verify-before-done-2", "deprecated", wins=1, losses=4, uses=5, **base)
    other = card("parse-dates", "candidate", purpose="parse ISO dates with timezones",
                 proc=("use datetime.fromisoformat", "normalize Z to +00:00 first"))
    plan = sd.plan_card_cleanup([draft, failed, passed, other])
    removed = {r["card"]["name"] for r in plan}
    assert removed == {"verify-before-done", "verify-before-done-2"}
    assert all(r["kept"] is passed for r in plan)


def test_same_name_duplicates_collapse_to_best_record():
    a = card("read-the-error-first", "deprecated", purpose="alpha one", wins=110, losses=71, uses=224)
    b = card("read-the-error-first", "deprecated", purpose="totally different words here", wins=34, losses=9, uses=59)
    plan = sd.plan_card_cleanup([a, b])
    assert [r["card"] for r in plan] == [a] or [r["card"] for r in plan] == [b]
    kept = plan[0]["kept"]
    assert sd.keeper_rank(kept) >= sd.keeper_rank(plan[0]["card"])


def test_junk_rules_never_touch_passed_cards():
    assert sd.junk_reason(card("x", purpose="")) == "empty purpose"
    assert sd.junk_reason(card("x", proc=())) == "no procedure steps"
    assert "never used" in sd.junk_reason(card("x", "deprecated", uses=0))
    assert "keeps losing" in sd.junk_reason(card("x", "candidate", wins=4, losses=30, uses=36))
    assert "GBNF" in sd.junk_reason(card("x", purpose="emit the GBNF grammar-constrained envelope",
                                         proc=("wrap the tool call in the json envelope always",)))
    assert sd.junk_reason(card("x", "active", purpose="", proc=())) == ""


def test_distill_refuses_to_recreate_a_retired_card():
    retired = Skill(id="s1", name="read-the-error-first", purpose="read the failing assertion before editing anything",
                    trigger_when="test fails", procedure=["run pytest and read the first failure carefully",
                                                          "fix that exact assertion"], status="deprecated")
    fresh = Skill(id="s2", name="read-error-before-fix", purpose="read the failing assertion before editing anything",
                  trigger_when="test fails", procedure=["run pytest and read the first failure carefully",
                                                        "fix that exact assertion"], status="candidate")
    assert zoids_v2._is_duplicate_skill(fresh, [retired])
    unrelated = Skill(id="s3", name="sqlite-rollback", purpose="wrap migrations in BEGIN/ROLLBACK",
                      trigger_when="schema", procedure=["BEGIN", "ROLLBACK on error"], status="candidate")
    assert not zoids_v2._is_duplicate_skill(unrelated, [retired])


def test_prune_script_backs_up_moves_to_trash_and_dedupes_exemplars(tmp_path):
    root = tmp_path
    sk = root / "data" / "skills"
    (sk / "_deprecated").mkdir(parents=True)
    base = {"purpose": "verify the change with a green test run before saying done",
            "trigger_when": "done", "procedure": ["run the project's test command after every edit",
                                                  "read the failing assertion and fix that exact cause"]}
    (sk / "keep.yaml").write_text(yaml.safe_dump({"name": "keep", "status": "active",
                                                  "record": {"uses": 3, "wins": 3, "losses": 0}, **base}))
    (sk / "_deprecated" / "dup.yaml").write_text(yaml.safe_dump({"name": "dup", "status": "deprecated",
                                                                 "record": {"uses": 3, "wins": 1, "losses": 2}, **base}))
    rows = []
    for i, diff in enumerate(["A", "A", "B", "C"]):
        rows.append({"messages": [{"role": "user", "content": "[pybugs] fix"},
                                  {"role": "assistant", "content": f"done\n\n```diff\n-x\n+{diff}\n```"}],
                     "meta": {"source": "zoids_battle", "battle_id": f"zoidv2_toy_{1000 + i}",
                              "ts": f"2026-11-2{i}T00:00:00Z", "verified": True}})
    rows.append({"messages": [{"role": "user", "content": "real"}, {"role": "assistant", "content": "fix"}],
                 "meta": {"source": "good", "ts": "2026-11-29T00:00:00Z"}})
    (root / "data" / "lora_exemplars.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    backup = root / "data" / "magic" / "backups" / "b1"
    r = subprocess.run([sys.executable, str(REPO / "scripts" / "prune_skills_exemplars.py"), "--root", str(root),
                        "--apply", "--backup-dir", str(backup)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert (backup / "skills" / "_deprecated" / "dup.yaml").exists()
    assert not (sk / "_deprecated" / "dup.yaml").exists() and (sk / "keep.yaml").exists()
    trashed = list((sk / ".trash").rglob("dup.yaml"))
    assert len(trashed) == 1
    left = [json.loads(ln) for ln in (root / "data" / "lora_exemplars.jsonl").read_text().splitlines()]
    toy = [x for x in left if x["meta"]["source"] == "zoids_battle"]
    assert len(toy) == 2                       # 3 distinct solutions -> capped at 2
    assert any(x["meta"]["source"] == "good" for x in left)   # real wins never capped
    # dry run without --apply never changes anything
    r2 = subprocess.run([sys.executable, str(REPO / "scripts" / "prune_skills_exemplars.py"), "--root", str(root)],
                        capture_output=True, text=True, timeout=60)
    assert r2.returncode == 0 and "dry run" in r2.stdout


# -------------------------------------------------------------- exemplars

def _harvest(root, battle_id, diff_line, target="toy"):
    work = root / f"w_{battle_id}"
    work.mkdir(parents=True, exist_ok=True)
    (work / "m.py").write_text("def f(a, b):\n    return a - b\n")
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "s"],
                 ["tag", "magic-start"]):
        subprocess.run(["git", "-C", str(work), *args], check=True, capture_output=True)
    (work / "m.py").write_text(f"def f(a, b):\n    return {diff_line}\n")
    tr = zoids_v2.Transcript(task_id="toy", final_message=f"Fixed with {diff_line}.")
    out = zoids_v2.VerificationOutcome(verified=True, score=zoids_v2.Score(value=1.0), verdict_status="verified")
    return zoids_v2.harvest_verified_exemplar(
        root, task=Task(id="toy", prompt="Fix toy", verify_cmd="python -m pytest -q"), category="pybugs",
        model_name="gemma4-26b-a4b", battle_id=battle_id, attempt=1, first_try=True, transcript=tr,
        outcome=out, work_dir=work, target=target)


def test_harvester_dedupes_and_caps_per_target(tmp_path):
    assert _harvest(tmp_path, "b1", "a + b")["saved"]
    dup = _harvest(tmp_path, "b2", "a + b")
    assert not dup["saved"] and dup["duplicate"] and dup["reason"] == "duplicate_solution"
    assert _harvest(tmp_path, "b3", "b + a")["saved"]
    capped = _harvest(tmp_path, "b4", "sum((a, b))")
    assert not capped["saved"] and capped["reason"] == "per_target_cap"
    assert _harvest(tmp_path, "b5", "sum((a, b))", target="other")["saved"]   # cap is per target
    rows = [json.loads(ln) for ln in (tmp_path / "data" / "lora_exemplars.jsonl").read_text().splitlines()]
    assert len(rows) == 3
    assert {r["meta"]["target"] for r in rows} == {"toy", "other"}
    assert all(r["meta"]["solution_hash"] for r in rows)


def test_real_fix_and_build_exemplars_are_not_capped(tmp_path):
    for i in range(5):
        lora_dataset.save_exemplar(tmp_path, prompt=f"/fix thing {i}", reply=f"patched {i}", source="fix", mode="fix")
    rows = [json.loads(ln) for ln in (tmp_path / "data" / "lora_exemplars.jsonl").read_text().splitlines()]
    keep, drop = sd.plan_exemplar_cleanup(rows)
    assert len(keep) == 5 and not drop


def test_solution_hash_ignores_diff_offsets_and_whitespace():
    a = "x\n```diff\n--- a/m.py\n+++ b/m.py\n@@ -1,2 +1,2 @@\n-    return a - b\n+    return a + b\n```"
    b = "y\n```diff\n--- a/m.py\n+++ b/m.py\n@@ -7,2 +7,2 @@\n-  return a - b\n+  return a  +  b\n```"
    assert sd.solution_hash(a) == sd.solution_hash(b)


# -------------------------------------------------------------- scheduler

def _tgt(name, cat="pybugs"):
    return {"name": name, "category": cat, "task": Task(id=name, prompt="p")}


def test_two_first_try_passes_trigger_long_cooldown(tmp_path):
    store = Store(tmp_path / "s")
    zoids_v2.update_scheduler_target(store, "toy", category="pybugs", score=1.0, passed=True, round_idx=1, first_try=True)
    e = zoids_v2.update_scheduler_target(store, "toy", category="pybugs", score=1.0, passed=True, round_idx=2, first_try=True)
    assert e["consecutive_first_try"] == 2
    assert e["cooldown_until_round"] >= 2 + zoids_v2.FIRST_TRY_MASTERED_COOLDOWN
    order = zoids_v2.schedule_bouts([_tgt("toy"), _tgt("fresh")], store, round_idx=3)
    assert [t["name"] for t in order] == ["fresh"]          # mastered toy sits out
    # a repaired (not first-try) pass breaks the first-try streak
    e2 = zoids_v2.update_scheduler_target(store, "rep", category="pybugs", score=1.0, passed=True, round_idx=1, first_try=True)
    e2 = zoids_v2.update_scheduler_target(store, "rep", category="pybugs", score=1.0, passed=True, round_idx=2, first_try=False)
    assert e2["consecutive_first_try"] == 0


def test_unseen_and_failing_always_ahead_of_passed(tmp_path):
    store = Store(tmp_path / "s")
    zoids_v2.update_scheduler_target(store, "solved", category="pybugs", score=1.0, passed=True, round_idx=1, first_try=True)
    for _ in range(5):   # lots of historical failures must not lift a now-passing target above fresh work
        zoids_v2.update_scheduler_target(store, "was-bad", category="pybugs", score=0.2, passed=False, round_idx=1)
    zoids_v2.update_scheduler_target(store, "was-bad", category="pybugs", score=1.0, passed=True, round_idx=2, first_try=False)
    zoids_v2.update_scheduler_target(store, "failing", category="pybugs", score=0.4, passed=False, round_idx=2)
    order = [t["name"] for t in zoids_v2.schedule_bouts(
        [_tgt("solved"), _tgt("was-bad"), _tgt("failing"), _tgt("unseen")], store, round_idx=3)]
    assert set(order[:2]) == {"failing", "unseen"}
    assert set(order[2:]) == {"solved", "was-bad"}
    for t in zoids_v2.schedule_bouts([_tgt("solved"), _tgt("was-bad")], store, round_idx=3):
        assert t["_sched_meta"]["priority"] <= zoids_v2.PASSED_PRIORITY_CEILING


def test_category_balancing_spreads_slots_across_new_categories(tmp_path):
    store = Store(tmp_path / "s")
    tgts = [_tgt(f"py{i}", "pybugs") for i in range(10)] + [
        _tgt("arch", "pyarch"), _tgt("sec", "pysec"), _tgt("multi", "pymulti"),
        _tgt("c", "cfuzz"), _tgt("sh", "shellops")]
    order = zoids_v2.schedule_bouts(tgts, store, round_idx=1, max_bouts=8)
    cats = [zoids_v2.category_for_target(t) for t in order]
    assert len(order) == 8
    assert {"pyarch", "pysec", "pymulti", "cfuzz", "shellops"} <= set(cats)
    assert cats.count("pybugs") <= 3
