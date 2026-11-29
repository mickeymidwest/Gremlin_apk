"""Skill Card + exemplar pipeline fixes: no Failed/Draft injection in real work,
relevance-gated chat cards, Zoids v2 card tracking + promotion, verified
/fix and /build harvesting with non-empty diffs, and the LoRA export script."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from magic_core import lora_dataset, reranker
from magic_core.magic import exemplar_harvest, lifecycle, reply, skill_retrieval, zoids_v2
from magic_core.magic.battle import run_battle
from magic_core.magic.model import ModelReply
from magic_core.magic.store import Store
from magic_core.magic.types import Skill, SkillRecord, Task, Transcript
from magic_core.magic.verifier import PytestVerifier

REPO = Path(__file__).resolve().parents[1]


def mk(sid, name, status, *, trigger="fix add in mod.py", matcher=r"mod\.py", purpose="fix the add function",
       wins=0, losses=0):
    return Skill(id=sid, name=name, purpose=purpose, trigger_when=trigger, trigger_matcher=matcher,
                 procedure=["read mod.py and the failing test first", "change the operator and rerun pytest"],
                 status=status, record=SkillRecord(uses=wins + losses, wins=wins, losses=losses))


def repo(tmp: Path) -> Path:
    tmp.mkdir(parents=True, exist_ok=True)
    (tmp / "mod.py").write_text("def add(a, b):\n    return a - b\n")
    (tmp / "test_mod.py").write_text("from mod import add\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    return tmp


class DoneModel:
    name = "gemma4-26b-a4b"

    def complete(self, messages, system=None, max_tokens=4096, grammar=None, think=None):
        return ModelReply(text="DONE\nnothing to do", meta={})


def _three_cards():
    return [mk("a1", "passed-card", "active"), mk("c1", "draft-card", "candidate"),
            mk("d1", "failed-card", "deprecated", wins=0, losses=9)]


# ------------------------------------------------------------- injection

def test_real_work_injects_only_passed_cards(tmp_path):
    tr = run_battle(Task(id="t", prompt="Fix add in mod.py"), str(repo(tmp_path / "r")), DoneModel(),
                    _three_cards(), [], step_budget=1, plan=False, phase_gate=False, grammar_constrained=False)
    assert tr.skills_available == ["a1"]          # no Draft, no Failed


def test_evaluation_loops_may_include_drafts_but_never_failed(tmp_path):
    tr = run_battle(Task(id="t", prompt="Fix add in mod.py"), str(repo(tmp_path / "r")), DoneModel(),
                    _three_cards(), [], step_budget=1, plan=False, phase_gate=False, grammar_constrained=False,
                    skill_statuses=("active", "candidate", "deprecated"))
    assert sorted(tr.skills_available) == ["a1", "c1"]


def test_skill_view_tool_never_serves_failed_cards(tmp_path):
    from magic_core.magic.toolhost import ShellToolHost, ToolCall
    store = Store(tmp_path)
    store.write_skills(_three_cards())
    host = ShellToolHost(str(tmp_path))
    assert not host.run(ToolCall(name="skill_view", args={"name": "failed-card"})).ok
    assert host.run(ToolCall(name="skill_view", args={"name": "passed-card"})).ok


# ------------------------------------------------------------------ chat

def _chat_store(tmp_path):
    store = Store(tmp_path)
    store.write_skills([
        Skill(id="and1", name="android-custom-view", status="active", purpose="draw a screen with one View + Canvas",
              trigger_when="custom view onDraw canvas", trigger_matcher=r"custom view|onDraw|Canvas|onTouchEvent",
              procedure=["extend View", "draw in onDraw"], record=SkillRecord(uses=1087, wins=531, losses=445)),
        Skill(id="and2", name="android-gradle-build-loop", status="active", purpose="build an APK with gradle",
              trigger_when="gradle assembleDebug apk build", trigger_matcher=r"gradle|assembleDebug|\.apk",
              procedure=["run gradle", "read the first error"], record=SkillRecord(uses=900, wins=500, losses=300)),
        Skill(id="sbg", name="search-before-you-guess", status="active", purpose="look before assuming",
              trigger_when="where is a symbol defined", trigger_matcher=r"import|call|use|where is|defined",
              procedure=["grep for the name", "read one call site"], record=SkillRecord(uses=941, wins=510, losses=320)),
        Skill(id="sysd", name="systemd-restart-debug", status="active", purpose="debug a failing systemd service",
              trigger_when="systemd service failed restart logs", procedure=["journalctl -u", "fix the unit"]),
        Skill(id="draft", name="systemd-draft", status="candidate", purpose="debug a failing systemd service",
              trigger_when="systemd service failed restart logs", procedure=["x", "y"]),
    ])
    return store


def test_general_chat_injects_zero_unrelated_cards(tmp_path, monkeypatch):
    monkeypatch.setenv("MAGIC_RERANKER", "0")    # even WITHOUT the reranker, nothing unrelated matches
    _chat_store(tmp_path)
    assert reply._static_skills_block(str(tmp_path)) == ("", set())
    for msg in ("I'm asking you how do you like the ram upgrade",
                "tell me a joke because I'm bored",              # "because" must not fire the "use" trigger
                "what's the weather like"):
        assert reply._skills_block(str(tmp_path), msg) == "", msg


def test_matching_chat_gets_relevant_passed_card_only(tmp_path, monkeypatch):
    monkeypatch.setenv("MAGIC_RERANKER", "0")
    _chat_store(tmp_path)
    blk = reply._skills_block(str(tmp_path), "my systemd service failed to restart, logs attached")
    assert "systemd-restart-debug" in blk and "systemd-draft" not in blk and "android" not in blk


def test_reranker_orders_and_gates_matched_cards(monkeypatch):
    a = mk("1", "alpha", "active", trigger="deploy service restart", matcher=None, wins=50)
    b = mk("2", "beta", "active", trigger="deploy service restart", matcher=None)
    c = mk("3", "gamma", "active", trigger="deploy service restart", matcher=None)
    scores = {"alpha": 0.02, "beta": 0.9, "gamma": 0.0001}
    monkeypatch.setattr(reranker, "score", lambda q, texts: [scores[t.split(":")[0]] for t in texts])
    got = skill_retrieval.rank_skills([a, b, c], "deploy service restart now", limit=3,
                                      statuses=("active",), use_reranker=True)
    assert [s.name for s in got] == ["beta", "alpha"]   # relevance (not 50 wins) orders; gamma unconfirmed
    # a STRONG lexical match survives even when the cross-encoder shrugs
    strong = mk("4", "strong", "active", trigger="deploy service restart", matcher=r"deploy")
    scores["strong"] = 0.0
    got = skill_retrieval.rank_skills([strong], "deploy service restart now", statuses=("active",), use_reranker=True)
    assert [s.name for s in got] == ["strong"]
    # reranker unavailable -> clean lexical fallback
    monkeypatch.setattr(reranker, "score", lambda q, texts: None)
    got = skill_retrieval.rank_skills([b, a, c], "deploy service restart now", limit=3,
                                      statuses=("active",), use_reranker=True)
    assert len(got) == 3


def test_lone_keyword_hit_is_dropped_when_reranker_disagrees(monkeypatch, tmp_path):
    store = Store(tmp_path)
    store.write_skills([Skill(id="u1", name="manjaro-full-upgrade-only", status="active",
                              purpose="never partial-upgrade an Arch/Manjaro box", trigger_when="pacman system update",
                              trigger_matcher=r"upgrade|pacman -S", procedure=["sudo pacman -Syu", "reboot if kernel"])])
    monkeypatch.setattr(reranker, "score", lambda q, texts: [0.0002 for _ in texts])
    assert reply._skills_block(str(tmp_path), "I'm asking you how do you like the ram upgrade") == ""
    monkeypatch.setattr(reranker, "score", lambda q, texts: [0.99 for _ in texts])
    assert "manjaro-full-upgrade-only" in reply._skills_block(str(tmp_path), "run a full system upgrade with pacman")


# ------------------------------------------------------------- lifecycle

def test_injected_outcomes_promote_and_demote_with_per_card_writes(tmp_path):
    store = Store(tmp_path)
    store.write_skills([mk("c1", "rising-draft", "candidate"), mk("c2", "losing-draft", "candidate"),
                        mk("a1", "fading-passed", "active", wins=1, losses=3), mk("x1", "untouched", "candidate")])
    before = (tmp_path / "data" / "skills" / "untouched.yaml").stat().st_mtime_ns
    ch = []
    for _ in range(3):
        ch += lifecycle.record_injected_outcome(store, ["c1"], True, "b")
    for _ in range(4):
        ch += lifecycle.record_injected_outcome(store, ["c2"], False, "b")
    for _ in range(3):
        ch += lifecycle.record_injected_outcome(store, ["a1"], False, "b")
    by = {s.name: s for s in store.read_skills()}
    assert by["rising-draft"].status == "active" and by["rising-draft"].record.wins == 3
    assert by["losing-draft"].status == "deprecated" and by["fading-passed"].status == "deprecated"
    assert (tmp_path / "data" / "skills" / "_deprecated").glob("losing-draft__*.yaml")
    assert not (tmp_path / "data" / "skills" / "losing-draft.yaml").exists()
    assert by["untouched"].record.uses == 0
    assert (tmp_path / "data" / "skills" / "untouched.yaml").stat().st_mtime_ns == before   # no full rewrite
    assert any("Draft -> Passed" in c for c in ch) and any("Passed -> Failed" in c for c in ch)


def test_zoids_bout_updates_only_injected_cards(tmp_path):
    store = Store(tmp_path / "store")
    store.write_skills([mk("c1", "fix-add-draft", "candidate"),
                        mk("o1", "unrelated", "active", trigger="kotlin compose layout", matcher=r"compose|kotlin")])

    class FixModel:
        name = "gemma4-26b-a4b"

        def complete(self, messages, system=None, max_tokens=4096, grammar=None, think=None):
            if any("AUTO-CHECK after your edit (all green)" in m.get("content", "") for m in messages):
                return ModelReply(text="DONE\nfixed", meta={})
            return ModelReply(text='ACTION: edit_file\n```json\n{"path": "mod.py", "search": "return a - b", '
                                   '"replace": "return a + b"}\n```', meta={})

    tgt = {"name": "add-bout", "repo": repo(tmp_path / "r"), "verifier": PytestVerifier(), "step_budget": 6,
           "phase_gate": False, "grammar_constrained": False,
           "task": Task(id="add", prompt="Fix add in mod.py", verify_cmd="python -m pytest -q")}
    rep = zoids_v2.run_tiered_bout(store, FixModel(), tgt, max_attempts=2)
    assert rep.passed and rep.cards_injected == 1
    by = {s.name: s for s in store.read_skills()}
    assert by["fix-add-draft"].record.wins == 1 and by["fix-add-draft"].record.uses == 1
    assert by["unrelated"].record.uses == 0


# ------------------------------------------------------------ harvesting

def _git_work(tmp: Path) -> Path:
    w = repo(tmp)
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "s"],
                 ["tag", "magic-start"]):
        subprocess.run(["git", "-C", str(w), *args], check=True, capture_output=True)
    return w


def test_battle_diff_includes_untracked_new_files(tmp_path):
    w = _git_work(tmp_path / "w")
    (w / "mod.py").write_text("def add(a, b):\n    return a + b\n")
    (w / "harness_new.c").write_text("int main(void){return 0;}\n")
    d = exemplar_harvest.battle_diff(w)
    assert "+    return a + b" in d and "harness_new.c" in d
    assert exemplar_harvest.battle_diff(tmp_path) == ""          # no baseline -> no diff


def test_fix_win_harvests_uncapped_exemplar_with_diff_and_reasoning(tmp_path):
    from magic_core.magic import commands
    store = Store(tmp_path)
    store.write_skills([mk("a1", "passed-card", "active")])
    ctx = SimpleNamespace(project_root=str(tmp_path))
    tr = Transcript(task_id="fix", final_message="Fixed add().", skills_available=["a1"])
    tr._reasoning = ["the test expects 5 so the operator must be plus"]
    diff = "--- a/mod.py\n+++ b/mod.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n"
    task = Task(id="fix", prompt="make add work")
    for i in range(4):                                   # uncapped: 4 distinct wins all saved
        commands._record_fix_outcome(ctx, store, Task(id="fix", prompt=f"make add work {i}"), tr,
                                     SimpleNamespace(value=1.0), diff, head="coder")
    commands._record_fix_outcome(ctx, store, task, tr, SimpleNamespace(value=1.0), "", head="coder")   # empty diff
    commands._record_fix_outcome(ctx, store, task, tr, SimpleNamespace(value=0.5), diff, head="coder")  # not verified
    rows = [json.loads(ln) for ln in (tmp_path / "data" / "lora_exemplars.jsonl").read_text().splitlines()]
    assert len(rows) == 4 and all(r["meta"]["source"] == "fix" for r in rows)
    body = rows[0]["messages"][1]["content"]
    assert "```diff" in body and "+    return a + b" in body and "Reasoning summary: the test expects 5" in body
    by = {s.name: s for s in store.read_skills()}
    assert by["passed-card"].record.wins == 5 and by["passed-card"].record.losses == 1


def test_build_and_zoids_refuse_empty_diff(tmp_path):
    tr = Transcript(task_id="b", final_message="done")
    r = exemplar_harvest.save_coding_exemplar(tmp_path, source="build", prompt="[build] x", transcript=tr,
                                              diff="  ", verified_note="pytest")
    assert r == {"ok": True, "saved": False, "reason": "empty_diff"}
    out = zoids_v2.VerificationOutcome(verified=True, score=zoids_v2.Score(value=1.0), verdict_status="verified")
    z = zoids_v2.harvest_verified_exemplar(tmp_path, task=Task(id="z", prompt="p"), category="pybugs",
                                           model_name="m", battle_id="zoidv2_z_1", attempt=1, first_try=True,
                                           transcript=tr, outcome=out, work_dir=tmp_path / "nogit")
    assert not z["saved"] and z["reason"] == "empty_diff"
    assert not (tmp_path / "data" / "lora_exemplars.jsonl").exists()


# ---------------------------------------------------------------- export

def test_export_script_validates_stats_and_formats(tmp_path):
    good = {"messages": [{"role": "user", "content": "[pybugs] fix"},
                         {"role": "assistant", "content": "ok\n\n```diff\n-a\n+b\n```"}],
            "meta": {"source": "zoids_battle", "battle_id": "zoidv2_toy_1"}}
    nodiff = {"messages": [{"role": "user", "content": "[cfuzz] h"}, {"role": "assistant", "content": "compiled"}],
              "meta": {"source": "zoids_battle", "battle_id": "zoidv2_ns_2"}}
    chat = {"messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}],
            "meta": {"source": "good"}}
    empty = {"messages": [{"role": "user", "content": "x"}], "meta": {"source": "fix"}}
    src = tmp_path / "data" / "lora_exemplars.jsonl"
    src.parent.mkdir(parents=True)
    src.write_text("\n".join([json.dumps(good), json.dumps(good), json.dumps(nodiff), json.dumps(chat),
                              json.dumps(empty), "{not json"]) + "\n")
    script = str(REPO / "scripts" / "export_lora_dataset.py")
    r = subprocess.run([sys.executable, script, "--root", str(tmp_path), "--stats"], capture_output=True, text=True)
    rep = json.loads(r.stdout)
    assert r.returncode == 0 and rep["kept"] == 2 and rep["dropped"] == 4
    assert rep["kept_stats"]["by_source"] == {"zoids_battle": 1, "good": 1}
    assert rep["kept_stats"]["zoids_by_target"] == {"toy": 1}
    out = tmp_path / "x.jsonl"
    subprocess.run([sys.executable, script, "--root", str(tmp_path), "--out", str(out)], check=True, capture_output=True)
    recs = [json.loads(ln) for ln in out.read_text().splitlines()]
    assert len(recs) == 2 and [m["role"] for m in recs[0]["messages"]] == ["system", "user", "assistant"]
    subprocess.run([sys.executable, script, "--root", str(tmp_path), "--out", str(out), "--format", "instruction"],
                   check=True, capture_output=True)
    inst = [json.loads(ln) for ln in out.read_text().splitlines()]
    assert set(inst[0]) == {"instruction", "output", "source", "target"} and inst[0]["target"] == "toy"
    assert subprocess.run([sys.executable, script, "--root", str(tmp_path), "--prune-empty-diff"],
                          capture_output=True).returncode == 2           # needs a backup dir
    assert len(src.read_text().splitlines()) == 6                          # export never touches the source
    subprocess.run([sys.executable, script, "--root", str(tmp_path), "--prune-empty-diff", "--backup-dir",
                    str(tmp_path / "bk")], check=True, capture_output=True)
    assert len(src.read_text().splitlines()) == 2 and (tmp_path / "bk" / "lora_exemplars.jsonl").exists()
