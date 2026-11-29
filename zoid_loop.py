"""Zoid loop: keep Magic battling a rotation of targets so Magic's
skill set grows -- fuzz (find bugs), pytest (fix bugs), gradle (build an
APK). One battle per target per round; after each battle the full learn
step runs (reflexion on a loss, reckon -> gate -> apply new skills,
audit promotes candidates), and every round commits data/skills/.

Service + its VRAM must be free -- run under deploy/zoid-nightly.sh, or:
  systemctl --user stop magic
  venv/bin/python zoid_loop.py --minutes 420
  systemctl --user start magic

Stops early if every target is solved, the minute budget runs out, or
the file data/zoid_stop appears.
"""
from __future__ import annotations

import argparse
import itertools
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Android toolchain env must be in os.environ BEFORE the toolhost snapshots it
_envsh = Path.home() / "android-build" / "env.sh"
if _envsh.is_file():
    _home = str(Path.home())
    for _line in _envsh.read_text().splitlines():
        _line = _line.strip()
        if not _line.startswith("export "):
            continue
        _k, _, _v = _line[len("export "):].partition("=")
        _v = _v.strip().strip('"').replace("$JAVA_HOME", os.environ.get("JAVA_HOME", ""))
        _v = _v.replace("$PATH", os.environ.get("PATH", "")).replace("~", _home).replace("$HOME", _home)
        os.environ[_k.strip()] = _v

# .env (GEMINI_API_KEY / OPENAI_API_KEY) -- the server loads this, a bare
# script doesn't, so the gemini lesson model would fail without it
_envf = Path(__file__).parent / ".env"
if _envf.is_file():
    for _line in _envf.read_text().splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _, _v = _line.partition("=")
            _k, _v = _k.strip(), _v.strip().strip('"').strip("'")
            if _v and not os.environ.get(_k):     # fill missing OR empty
                os.environ[_k] = _v

sys.path.insert(0, str(Path(__file__).parent))

from magic_core.registry import ModelRegistry
from magic_core.magic.model import BackendModel
from magic_core.magic.store import Store
from magic_core.magic.battle import run_battle
from magic_core.magic.campaign import Campaign
from magic_core.magic.method_builder import build_from_scaffold
from magic_core.magic import lifecycle, reckoning, reflexion, regression
from magic_core.magic.verifier import PytestVerifier
from magic_core.magic.fuzz_verifier import FuzzVerifier
from magic_core.magic.gradle_verifier import GradleVerifier
from magic_core.magic.types import Task, BattleResult, Transcript, StepRecord

ROOT = Path(__file__).parent
CONFIG = str(ROOT / "config" / "models.yaml")
HOME = Path.home()

_LESSON_MODELS: list = []    # zero-VRAM model for failure lessons; filled in main()


_IGNORE = shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache", "venv",
                                 ".venv", "*.pyc", "build", ".gradle", "*.o",
                                 # a previously-committed winning harness must NOT
                                 # seed the next battle -- the model starts clean
                                 "harness", "harness*", "*fuzz*.c", "*fuzz*.cc",
                                 "*fuzz*.cpp", "crash-*")


def _readme_goal(repo: Path, fallback: str) -> str:
    p = repo / "README.md"
    return p.read_text() if p.is_file() else fallback


def _mem_available_mb() -> int:
    """MemAvailable in MB, via the unified resource governor. 99999 if it
    can't be read -- a missing reading must never stall the loop."""
    from magic_core import resource
    gb = resource.ram_available_gb()
    return int(gb * 1024) if gb is not None else 99999


def _reclaim_memory(log) -> int:
    """Stop the idle Gradle + Kotlin daemons -- between battles they hold
    ~1.5GB for nothing, and on this 7.5GB box that is the difference
    between a clean run and the watchdog killing the service mid-battle.
    They restart (a ~25s cost) the next time a gradle target needs them."""
    for pat in ("GradleDaemon", "KotlinCompileDaemon"):
        subprocess.run(["pkill", "-f", pat], capture_output=True)
    time.sleep(2)
    return _mem_available_mb()


_DISK_FLOOR_GB = 3.0


def _disk_free_gb(path: str = "/") -> float:
    """Free GB via the unified resource governor; huge number if unreadable."""
    from magic_core import resource
    v = resource.disk_free_gb(path)
    return v if v is not None else 999.0


def _disk_gate(log, floor_gb: float = _DISK_FLOOR_GB, path: str = "/") -> bool:
    """N9 preflight: a battle copies the target repo and runs pytest in a temp
    dir, so a near-full disk fails it. Skip the round rather than thrash. True
    = ok to proceed."""
    free = _disk_free_gb(path)
    if free < floor_gb:
        log(f"  [disk] only {free:.1f}GB free (< {floor_gb}GB) -- skipping this round")
        return False
    return True


def _mem_gate(log, floor: int = 900) -> None:
    """Before a round: if RAM is tight, reclaim; if still tight, wait it
    out. The autonomous loop must not be what crashes the box."""
    avail = _mem_available_mb()
    if avail >= floor:
        return
    log(f"  [mem] {avail}MB available -- reclaiming idle JVM daemons")
    avail = _reclaim_memory(log)
    log(f"  [mem] {avail}MB after reclaim")
    for _ in range(6):                    # up to 3 min of waiting
        if avail >= floor - 150:
            return
        log(f"  [mem] still tight ({avail}MB) -- pausing 30s")
        time.sleep(30)
        avail = _mem_available_mb()


# pinned specs (android_scaffold.SPECS) -- trustworthy test, model fills
# bodies only. One rotates in per round.
_SCAFFOLD_SPECS = ["tipcalc", "salestax", "streak"]


def targets() -> list[dict]:
    T: list[dict] = []
    lg = HOME / "Downloads" / "pybugs" / "mini_ledger"
    tu = HOME / "Downloads" / "pybugs" / "text_utils"
    gp = HOME / "Downloads" / "pybugs" / "graph_paths"
    cr = HOME / "Downloads" / "pybugs" / "csv_report"
    ns = HOME / "Downloads" / "fuzz-practice"
    tlv = HOME / "Downloads" / "fuzz-practice-2"
    ini = HOME / "Downloads" / "fuzz-practice-3"
    tc = HOME / "Downloads" / "pybugs" / "temp_convert"
    lo = HOME / "Downloads" / "pybugs" / "list_ops"
    klon = HOME / "Downloads" / "klondike"
    bal = HOME / "Downloads" / "buildalot"

    def _pybug(path, tid, mod):
        return dict(name=path.name.replace("_", "-"), repo=path, verifier=PytestVerifier(),
            step_budget=16, max_tokens=2560, time_budget=900,
            task=Task(id=tid, prompt=(
                f"{mod}.py has bugs -- each failing test in test_{mod}.py pins one down. "
                f"Read {mod}.py and test_{mod}.py, fix the function/method BODIES only "
                "(keep the EXACT signatures, don't edit the tests), get `python -m pytest -q` "
                "fully green.\n"
                "Loop: read -> edit ONE fix -> run pytest -> read the next failure -> edit.\n"
                "For a small one-line fix, edit_file with the exact line copied from read_file. "
                "If edit_file keeps failing on the same spot (ambiguous line, indentation), "
                "switch to write_file with the WHOLE corrected file -- copy every function, fix "
                "the broken bodies, leave the passing ones byte-for-byte as they are.")))

    def _cfuzz(path, tid):
        return dict(name=tid, repo=path, verifier=FuzzVerifier(run_seconds=40),
            step_budget=18, max_tokens=2560, time_budget=1000, protect_glob="src/*",
            task=Task(id=tid,
                verify_cmd="clang -fsanitize=fuzzer,address harness_fuzz.c src/*.c -I . -o /tmp/h",
                prompt=_readme_goal(path, "Write a libFuzzer harness for src/.") + (
                "\n\n*** RULES ***\n"
                "- src/ IS READ-ONLY. Do NOT edit src/*.c or src/*.h. The planted bug stays.\n"
                "- Your ONLY job: add ONE new harness file in the repo root (e.g. harness_fuzz.c).\n"
                "- #include \"src/<name>.h\"  (with the src/ prefix -- that's where the header is).\n"
                "- Compile-check ONCE: clang -fsanitize=fuzzer,address harness_fuzz.c src/*.c -I . -o /tmp/h\n"
                "- Do NOT run /tmp/h yourself. The grader runs it.\n"
                "- The MOMENT it compiles cleanly, say DONE. If running it would crash, THAT IS "
                "  THE WIN -- a crash means your harness works. Never try to 'fix' a crash.")))

    if tc.is_dir():
        T.append(_pybug(tc, "convert", "convert"))
    if lo.is_dir():
        T.append(_pybug(lo, "listops", "listops"))
    if lg.is_dir():
        T.append(_pybug(lg, "ledger", "ledger"))
    if tu.is_dir():
        T.append(_pybug(tu, "textutils", "textutils"))
    if gp.is_dir():
        T.append(_pybug(gp, "graph", "graph"))
    if cr.is_dir():
        T.append(_pybug(cr, "csvreport", "report"))
    if ns.is_dir():
        T.append(_cfuzz(ns, "nsfuzz"))
    if tlv.is_dir():
        T.append(_cfuzz(tlv, "tlvfuzz"))
    if ini.is_dir():
        T.append(_cfuzz(ini, "inifuzz"))

    # In-repo training targets (fixtures/zoid_targets/*/target.json): harder,
    # offline, deterministic bugfix repos across pyarch / pysec / pybugs /
    # pymulti / cfuzz / shellops. See magic_core/magic/zoid_targets.py.
    from magic_core.magic import zoid_targets as _zt
    T.extend(_zt.discover(ROOT))

    multi = HOME / "Downloads" / "pybugs-multi"
    if multi.is_dir():
        T.append(dict(name="bank-multi", repo=multi, verifier=PytestVerifier(),
            step_budget=1, max_tokens=2560, time_budget=1800, builder="*",
            task=Task(id="bankmulti", verify_cmd="python -m pytest -q",
                prompt=("A 4-file python package under bank/ -- every function a "
                        "NotImplementedError stub, pinned by test_bank.py. The "
                        "harness fills them file by file in dependency order."))))

    if klon.is_dir() and (klon / "gradlew").exists():
        T.append(dict(name="klondike-apk", repo=klon,
            verifier=GradleVerifier(task_label="testDebugUnitTest", offline=True), step_budget=38, max_tokens=4096, time_budget=2400,
            builder="app/src/main/java/com/klondike/game/Game.kt",
            compile_cmd="./gradlew :app:compileDebugKotlin --offline --console=plain -q",
            task=Task(id="klondike", verify_cmd="./gradlew testDebugUnitTest --offline --console=plain",
                prompt=(
                "Android Klondike solitaire. Implement every TODO() method body in "
                "app/src/main/java/com/klondike/game/Game.kt -- the rules are in that file's "
                "comments and pinned exactly by app/src/test/java/com/klondike/game/GameTest.kt "
                "(do NOT edit the test, do NOT change public signatures). "
                "Check FAST first: ./gradlew :app:compileDebugKotlin --offline --console=plain -- this catches syntax in ~15s. Only when it compiles, run "
                "./gradlew testDebugUnitTest --offline --console=plain. "
                "all 11 tests must pass. Implement deal() first, then draw/recycle, then the "
                "move rules, re-running the check after each."))))
    if bal.is_dir() and (bal / "gradlew").exists():
        T.append(dict(name="buildalot-apk", repo=bal,
            verifier=GradleVerifier(task_label="testDebugUnitTest", offline=True), step_budget=42, max_tokens=4096, time_budget=2400,
            builder="app/src/main/java/com/buildalot/game/Game.kt",
            compile_cmd="./gradlew :app:compileDebugKotlin --offline --console=plain -q",
            task=Task(id="buildalot", verify_cmd="./gradlew testDebugUnitTest --offline --console=plain",
                prompt=(
                "Build-a-Lot, a property-tycoon game. Implement every TODO() method body in "
                "app/src/main/java/com/buildalot/game/Game.kt -- the rules are in that file's "
                "KDoc comments and pinned exactly by "
                "app/src/test/java/com/buildalot/game/BuildalotTest.kt (do NOT edit the test, "
                "do NOT change public signatures). The constants (PLOT_PRICE, BUILD_COST, "
                "BUILD_TURNS, etc.) are already defined -- use them. "
                "Check FAST first: ./gradlew :app:compileDebugKotlin --offline --console=plain -- this catches syntax in ~15s. Only when it compiles, run "
                "./gradlew testDebugUnitTest --offline --console=plain. "
                "all 13 tests must pass. Do buyPlot first, then build, then endTurn (turn "
                "counter + construction countdown + rent), then houseValue/netWorth, then "
                "upgrade and sell. Re-run the check after each method."))))

    # generate-from-spec: no fixed repo -- scaffold_from_spec builds a fresh
    # stub app each round (spec rotates), then build_project fills it. Tests
    # the whole "one sentence -> installable APK" path on the local 7B.
    if (Path.home() / "android-build" / "env.sh").is_file():
        T.append(dict(name="scaffold-apk", generate=True,
            specs=itertools.cycle(_SCAFFOLD_SPECS),
            verifier=GradleVerifier(task_label="testDebugUnitTest", offline=True),
            compile_cmd="./gradlew :app:compileDebugKotlin --offline --console=plain -q",
            time_budget=2000,
            task=Task(id="scaffold", verify_cmd="./gradlew testDebugUnitTest --offline --console=plain",
                prompt="Scaffold and fill a small Android app from a one-line spec.")))
    return T


def one_battle(store: Store, model, tgt: dict, best: dict, log) -> float:
    task = tgt["task"]
    repo = tgt["repo"]
    work = Path(tempfile.mkdtemp(prefix=f"zoid-{tgt['name']}-"))
    shutil.rmtree(work); shutil.copytree(repo, work, ignore=_IGNORE)
    try:
        skills = store.read_skills()
        facts = store.read_facts()
        lessons = reflexion.load_lessons(str(ROOT), task)
        verifier = tgt["verifier"]
        protect = tgt.get("protect_glob")
        before = verifier.score(task, str(work)).value   # per-BATTLE baseline

        def _restore_protected():
            # a fuzz target must be scored against its ORIGINAL (buggy) src,
            # even if the model found a way to patch it
            if protect and (Path(work) / ".git").exists():
                subprocess.run(["git", "-C", str(work), "checkout", "--",
                                protect.split("/")[0]], capture_output=True)

        def on_done():
            _restore_protected()
            s = verifier.score(task, str(work))
            return s.value >= 0.999, (s.failure_signal or s.detail or "not passing")[:1500]

        # live trace into the log so a long battle is visibly alive
        import magic_core.magic.battle as _b
        turn = [0]
        _oc = model.complete
        def _traced(msgs, system=None, max_tokens=4096, grammar=None):
            turn[0] += 1
            tt = time.monotonic()
            r = _oc(msgs, system=system, max_tokens=max_tokens, grammar=grammar)
            log(f"     t{turn[0]} {time.monotonic()-tt:.0f}s :: "
                f"{(r.text or '')[:120].replace(chr(10), ' ')}")
            return r
        model.complete = _traced
        _orun = _b.ShellToolHost.run
        def _trun(self, call):
            r = _orun(self, call)
            log(f"       [{call.name}] {str(call.args)[:70]} -> {'ok' if r.ok else 'ERR'}")
            return r
        _b.ShellToolHost.run = _trun

        t0 = time.monotonic()
        try:
            tr = run_battle(task, str(work), model, lifecycle.loadable(skills), facts,
                            step_budget=tgt["step_budget"], max_tokens=tgt.get("max_tokens", 3072),
                            plan=True, phase_gate=True, time_budget_s=tgt.get("time_budget", 1500.0),
                            on_done=on_done, lessons=lessons,
                            protect_glob=tgt.get("protect_glob"),
                            skill_statuses=("active", "candidate"))
        finally:
            model.complete = _oc
            _b.ShellToolHost.run = _orun
        _restore_protected()
        score = verifier.score(task, str(work))
        mins = (time.monotonic() - t0) / 60
        result = BattleResult(battle_id=f"zoid_{tgt['name']}_{int(time.time())}",
                              task_id=task.id, transcript=tr, score=score)

        delta = score.value - before          # what THIS battle changed
        prev = best.get(tgt["name"], 0.0)
        best[tgt["name"]] = max(prev, score.value)

        # roadmap #64: `best` above is only this PROCESS's memory, gone
        # the moment tonight's loop exits -- this is the part that
        # persists across nights and actually flags "this used to win
        # and now doesn't", which reading a single night's score/log
        # line never would on its own.
        regression_msg = regression.check_regression(str(ROOT), tgt["name"], score.value)
        if regression_msg:
            log(f"  {regression_msg}")
        regression.record_if_win(str(ROOT), tgt["name"], task.id, result.battle_id, score.value)

        if score.value < 0.999:
            try:
                lesson = reflexion.distil_lesson(_LESSON_MODELS[0] if _LESSON_MODELS else model, task, tr)
                reflexion.save_lesson(str(ROOT), task, lesson)
            except Exception:
                lesson = ""
        else:
            lesson = ""

        lifecycle.update_records(skills, result, delta)
        proposals = reckoning.reckon(model, result, skills, facts, str(ROOT))
        kept = reckoning.gate(model, proposals, skills, facts)
        applied = reckoning.apply_proposals(kept, result.battle_id, skills, facts)
        transitions = lifecycle.audit(skills)
        store.write_skills(skills)
        store.write_facts(facts)
        try:
            store.append_episode(result)
        except Exception:
            pass

        from collections import Counter
        c = Counter(s.status for s in skills)
        log(f"  {tgt['name']:15} score={score.value:.2f} (d{delta:+.2f}) {mins:.1f}min "
            f"proposed={len(proposals)} kept={applied} "
            f"skills={c['candidate']}c/{c['active']}a"
            + (f"  {'; '.join(transitions)}" if transitions else "")
            + (f"\n     lesson: {lesson}" if lesson else ""))
        return score.value
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _build_campaign(store: Store, model, tgt: dict, log=lambda *a: None, reflect_model=None) -> Campaign:
    """One Campaign per one_battle()-style target, built once (not per
    round) so its rng/skills/persisted state stay coherent across the
    whole run -- see main()'s campaigns dict. budget/trial_every are
    effectively unbounded: these targets are practiced indefinitely
    across many nights (this box has been doing that with the plain
    in-memory `best` dict for a long time), not run to completion in
    one call the way Campaign.run() assumes. trial_every especially:
    zoid_loop.py's real targets are 1-2 tasks each, so a train/holdout
    trial would just re-battle the same task again for no real signal
    -- skip that overhead, rely on regression.py's check instead
    (already wired into Campaign.step() itself)."""
    return Campaign(
        store, model, str(tgt["repo"]), [tgt["task"]],
        verifier=tgt["verifier"],
        budget=100_000, trial_every=100_000,
        step_budget=tgt["step_budget"],
        name=tgt["name"],
        max_tokens=tgt.get("max_tokens", 3072),
        phase_gate=True,
        time_budget_s=tgt.get("time_budget", 1500.0),
        protect_glob=tgt.get("protect_glob"),
        log=log,
        reflect_model=reflect_model,
    )


def one_campaign_battle(campaign: Campaign, model, best: dict, log) -> float:
    """Campaign.step()-backed replacement for one_battle() -- same live
    per-turn trace (a battle can run many minutes and mickey watches
    journalctl live), but the skill lifecycle / reckoning / regression
    check / state persistence are now Campaign's own job (see
    Campaign._battle_and_bookkeep), not duplicated here."""
    import magic_core.magic.battle as _b
    turn = [0]
    _oc = model.complete

    def _traced(msgs, system=None, max_tokens=4096, grammar=None):
        turn[0] += 1
        tt = time.monotonic()
        r = _oc(msgs, system=system, max_tokens=max_tokens, grammar=grammar)
        log(f"     t{turn[0]} {time.monotonic()-tt:.0f}s :: "
            f"{(r.text or '')[:120].replace(chr(10), ' ')}")
        return r
    model.complete = _traced
    _orun = _b.ShellToolHost.run

    def _trun(self, call):
        r = _orun(self, call)
        log(f"       [{call.name}] {str(call.args)[:70]} -> {'ok' if r.ok else 'ERR'}")
        return r
    _b.ShellToolHost.run = _trun

    try:
        campaign.step()
    finally:
        model.complete = _oc
        _b.ShellToolHost.run = _orun

    state = campaign.store.get_state(campaign.name)
    score = max(state.best_by_task.values()) if state.best_by_task else 0.0
    best[campaign.name] = max(best.get(campaign.name, 0.0), score)
    return score


def one_scaffold_battle(store: Store, model, tgt: dict, best: dict, log) -> float:
    """method_builder path: the harness owns Game.kt and fills it one method
    body at a time (compile + test each). Used for the Android scaffold
    targets where the whole file is TODO() stubs -- the ReAct loop is the
    wrong tool for 'write this file from nothing'. Still feeds the learn
    step so Magic grows skills from what worked."""
    task = tgt["task"]
    repo = tgt["repo"]
    work = Path(tempfile.mkdtemp(prefix=f"zoid-mb-{tgt['name']}-"))
    shutil.rmtree(work); shutil.copytree(repo, work, ignore=_IGNORE)
    try:
        skills = store.read_skills()
        facts = store.read_facts()
        t0 = time.monotonic()
        lines: list[str] = []
        def _blog(m):
            lines.append(str(m)); log(f"     {m}")
        if tgt.get("builder") == "*":          # multi-file: harness discovers the files
            from magic_core.magic.method_builder import build_project
            r = build_project(str(work), task.verify_cmd, model,
                              best_of=3, repair_rounds=3, project_passes=4,
                              compile_cmd=tgt.get("compile_cmd"), log=_blog)
        else:
            r = build_from_scaffold(str(work), tgt["builder"], task.verify_cmd, model,
                                    best_of=3, repair_rounds=4,
                                    compile_cmd=tgt.get("compile_cmd"), log=_blog)
        mins = (time.monotonic() - t0) / 60
        score = tgt["verifier"].score(task, str(work))
        steps = [StepRecord(kind="note", content=ln) for ln in lines[-60:]]
        steps.append(StepRecord(kind="note",
            content=f"method_builder filled {r.methods_done}; final {r.passed}p/{r.failed}f"))
        from magic_core.magic.battle import _skill_score
        loadable = lifecycle.loadable(skills)
        tr = Transcript(task_id=task.id, steps=steps,
                        final_message=f"{r.passed}/{r.passed + r.failed} tests pass",
                        skills_available=[s.id for s in loadable],
                        skills_invoked=[s.id for s in loadable
                                        if _skill_score(s, task) >= 6])
        result = BattleResult(battle_id=f"zoid_mb_{tgt['name']}_{int(time.time())}",
                              task_id=task.id, transcript=tr, score=score)
        delta = score.value            # scaffold baseline is 0 -- every stub is TODO()
        best[tgt["name"]] = max(best.get(tgt["name"], 0.0), score.value)

        # roadmap #64 -- see the matching comment in one_battle()
        regression_msg = regression.check_regression(str(ROOT), tgt["name"], score.value)
        if regression_msg:
            log(f"  {regression_msg}")
        regression.record_if_win(str(ROOT), tgt["name"], task.id, result.battle_id, score.value)

        if score.value < 0.999:
            try:
                lesson = reflexion.distil_lesson(_LESSON_MODELS[0] if _LESSON_MODELS else model, task, tr)
                reflexion.save_lesson(str(ROOT), task, lesson)
            except Exception:
                lesson = ""
        else:
            lesson = ""

        lifecycle.update_records(skills, result, delta)
        proposals = reckoning.reckon(model, result, skills, facts, str(ROOT))
        kept = reckoning.gate(model, proposals, skills, facts)
        applied = reckoning.apply_proposals(kept, result.battle_id, skills, facts)
        transitions = lifecycle.audit(skills)
        store.write_skills(skills)
        store.write_facts(facts)
        try:
            store.append_episode(result)
        except Exception:
            pass

        from collections import Counter
        c = Counter(s.status for s in skills)
        log(f"  {tgt['name']:15} score={score.value:.2f} (mb) {mins:.1f}min "
            f"proposed={len(proposals)} kept={applied} "
            f"skills={c['candidate']}c/{c['active']}a"
            + (f"  {'; '.join(transitions)}" if transitions else "")
            + (f"\n     lesson: {lesson}" if lesson else ""))
        return score.value
    finally:
        shutil.rmtree(work, ignore_errors=True)


def one_generate_battle(store: Store, model, tgt: dict, best: dict, log) -> float:
    """No fixed repo: android_scaffold.scaffold_from_spec builds a fresh
    stub app from a one-line spec (harness owns all the boilerplate), then
    build_project fills the feature methods. On all-green, assemble the APK
    into the Builds screen. Feeds the learn step like the others.

    Real gap found live 2026-09-20 (mickey: "check that regression
    suite gap you flagged earlier"): the original reasoning here was
    "the spec rotates every round, so there's no stable task identity"
    -- true for tgt["name"] ("scaffold-apk", which really does rotate
    what it means round to round), but wrong about there being NO
    stable identity at all. _SCAFFOLD_SPECS is a fixed, named, 3-item
    list (tipcalc/salestax/streak) that itertools.cycle just repeats
    -- `sname` IS a stable identity across rounds, one just needed to
    use it as the regression key instead of tgt["name"]."""
    from magic_core.magic import android_scaffold
    from magic_core.magic.method_builder import build_project
    from magic_core.magic.battle import _skill_score

    sname = next(tgt["specs"])
    pinned = android_scaffold.SPECS[sname]
    task = tgt["task"]
    work = Path(tempfile.mkdtemp(prefix=f"zoid-gen-{sname}-"))
    try:
        skills = store.read_skills()
        facts = store.read_facts()
        t0 = time.monotonic()
        lines: list[str] = []
        def _blog(m):
            lines.append(str(m)); log(f"     {m}")

        try:
            repo, gen_verify = android_scaffold.scaffold_from_spec(
                pinned.app_name, work, model, pinned=pinned, log=_blog)
        except Exception as e:
            log(f"  scaffold-apk ({sname}): scaffold step FAILED {type(e).__name__}: {e}")
            return 0.0

        vcmd = task.verify_cmd or gen_verify
        r = build_project(repo, vcmd, model, best_of=3, repair_rounds=3,
                          project_passes=4, compile_cmd=tgt.get("compile_cmd"), log=_blog)
        mins = (time.monotonic() - t0) / 60
        score = tgt["verifier"].score(task, repo)

        apk_note = ""
        if score.value >= 0.999:
            try:
                from magic_core.magic import android_build
                b = android_build.build_apk(repo, f"scaffold_{sname}")
                apk_note = b.get("answer", "")
                log(f"     [apk] {apk_note}")
            except Exception as e:
                log(f"     [apk] assemble failed: {e}")

        steps = [StepRecord(kind="note", content=ln) for ln in lines[-60:]]
        steps.append(StepRecord(kind="note",
            content=f"spec={sname!r}; scaffold+fill -> {r.passed}p/{r.failed}f; {apk_note}"))
        loadable = lifecycle.loadable(skills)
        tr = Transcript(task_id=task.id, steps=steps,
                        final_message=f"{r.passed}/{r.passed + r.failed} tests pass",
                        skills_available=[s.id for s in loadable],
                        skills_invoked=[s.id for s in loadable
                                        if _skill_score(s, task) >= 6])
        result = BattleResult(battle_id=f"zoid_gen_{sname}_{int(time.time())}",
                              task_id=task.id, transcript=tr, score=score)
        delta = score.value            # baseline is 0 -- a fresh scaffold is all TODO()
        best[tgt["name"]] = max(best.get(tgt["name"], 0.0), score.value)

        # roadmap #64 -- keyed on the SPEC (stable across cycles), not
        # tgt["name"] (rotates every round) -- see this function's own
        # docstring for why the original "no stable identity" call was
        # wrong.
        regression_key = f"{tgt['name']}-{sname}"
        regression_msg = regression.check_regression(str(ROOT), regression_key, score.value)
        if regression_msg:
            log(f"  {regression_msg}")
        regression.record_if_win(str(ROOT), regression_key, task.id, result.battle_id, score.value)

        if score.value < 0.999:
            try:
                lesson = reflexion.distil_lesson(_LESSON_MODELS[0] if _LESSON_MODELS else model, task, tr)
                reflexion.save_lesson(str(ROOT), task, lesson)
            except Exception:
                lesson = ""
        else:
            lesson = ""

        lifecycle.update_records(skills, result, delta)
        proposals = reckoning.reckon(model, result, skills, facts, str(ROOT))
        kept = reckoning.gate(model, proposals, skills, facts)
        applied = reckoning.apply_proposals(kept, result.battle_id, skills, facts)
        transitions = lifecycle.audit(skills)
        store.write_skills(skills)
        store.write_facts(facts)
        try:
            store.append_episode(result)
        except Exception:
            pass

        from collections import Counter
        c = Counter(s.status for s in skills)
        log(f"  {tgt['name']:15} score={score.value:.2f} (gen:{sname}) {mins:.1f}min "
            f"proposed={len(proposals)} kept={applied} "
            f"skills={c['candidate']}c/{c['active']}a"
            + (f"  {'; '.join(transitions)}" if transitions else "")
            + (f"\n     lesson: {lesson}" if lesson else ""))
        return score.value
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _select_zoid_model(reg: ModelRegistry, preferred: str | None = None):
    """Select Gemma 4 (`gemma4-26b-a4b` or configured primary) with safe fallbacks."""
    candidates = []
    if preferred:
        candidates.append(preferred)
    env_m = os.environ.get("ZOID_MODEL", "").strip() or os.environ.get("MAGIC_PRIMARY_MODEL", "").strip()
    if env_m:
        candidates.append(env_m)
    candidates.extend(["gemma4-26b-a4b", reg.primary_model_name() or "", "llama-3.1-8b-abliterated"])
    for cand in candidates:
        if not cand:
            continue
        try:
            return reg.get(cand)
        except Exception:
            continue
    return reg.get("magic")


def commit_progress(round_i: int, log) -> None:
    # Explicit paths, not `git add -A` -- the episodes leak (500+
    # untracked files, 34MB) happened because a new data/magic/
    # subdirectory silently had nothing staging it; data/magic/
    # regression/ (roadmap #64) is added here so the same mistake
    # doesn't repeat, and so it actually gets pushed each night --
    # cross-night regression evidence is exactly the kind of thing
    # worth real git history for, unlike the (gitignored) episodes.
    add_paths = [
        p for p in (
            "data/skills", "data/magic/lessons.jsonl", "data/magic/regression",
        )
        if (ROOT / p).exists()
    ]
    if add_paths:
        subprocess.run(["git", "-C", str(ROOT), "add", *add_paths], capture_output=True)
    r = subprocess.run(["git", "-C", str(ROOT), "commit", "-q", "-m",
                        f"zoid loop: skills after round {round_i}",
                        "--author=mickey <mickeymidwest@gmail.com>"], capture_output=True, text=True)
    if r.returncode == 0:
        subprocess.run(["git", "-C", str(ROOT), "push"], capture_output=True)
        log(f"  [committed + pushed skills after round {round_i}]")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", "--max-wall-minutes", dest="minutes", type=float, default=180.0)
    ap.add_argument("--rounds", type=int, default=100)
    ap.add_argument("--max-bouts", type=int, default=8)
    ap.add_argument("--max-attempts", type=int, default=3)
    # Defaults mirror zoids_v2.DEFAULT_BOUT_TIMEOUT_S / DEFAULT_ATTEMPT_TIMEOUT_S --
    # the nightly timer passes neither flag, so these ARE the live budgets.
    ap.add_argument("--bout-timeout", type=float, default=420.0)
    ap.add_argument("--attempt-timeout", type=float, default=180.0)
    ap.add_argument("--model", type=str, default=None)
    ap.add_argument("--v2", action="store_true", help="Run Zoids v2 adaptive tiered loop")
    ap.add_argument("--no-commit", action="store_true",
                    help="Don't git commit/push learned skills afterwards (manual runs from the app; "
                         "the next nightly run commits them)")
    ap.add_argument("--legacy", action="store_true", help="Force legacy round-robin loop")
    args = ap.parse_args()

    def log(m): print(m, flush=True)

    from magic_core.magic import zoids_v2
    zoids_v2.apply_low_priority()

    reg = ModelRegistry.from_yaml(CONFIG)
    coder = _select_zoid_model(reg, preferred=args.model)
    model = BackendModel(coder, temperature=0.2, yield_foreground=True)
    log(f"zoid coder model: {model.name}")
    # CPU reflect helper: lesson distillation runs on the 4B (CPU, zero VRAM)
    # in the background, overlapping the next GPU battle. None -> stays on GPU.
    try:
        _cpu_refl = reg.get("qwen3.5-4b-cpu")
    except Exception:
        _cpu_refl = None
    reflect_model = BackendModel(_cpu_refl, temperature=0.2) if _cpu_refl is not None else None
    # gemini if configured (API, no VRAM) -- writes failure lessons
    try:
        _LESSON_MODELS.append(BackendModel(reg.get("gemini"), temperature=0.0))
        log("lesson model: gemini")
    except Exception:
        log("lesson model: none (gemini not configured)")
    store = Store(str(ROOT))
    from magic_core.magic import seed_skills
    newly = seed_skills.seed(str(ROOT))
    if newly:
        log(f"seeded {len(newly)} new skill cards: {newly}")
    T = targets()
    log(f"zoid loop: {len(T)} targets {[t['name'] for t in T]}  budget {args.minutes:.0f}min / {args.rounds} rounds")

    use_v2 = bool(args.v2 or (not args.legacy and os.environ.get("ZOID_V2", "1") == "1"))
    if use_v2:
        code_targets = [t for t in T if not t.get("generate") and not t.get("builder")]
        digest = zoids_v2.run_nightly_v2(
            store,
            model,
            code_targets,
            max_bouts=args.max_bouts,
            max_wall_minutes=args.minutes,
            max_attempts=args.max_attempts,
            bout_timeout_s=args.bout_timeout,
            attempt_timeout_s=args.attempt_timeout,
            log=log,
        )
        if digest.get("bouts_attempted", 0) > 0 and not args.no_commit:
            commit_progress(int(digest.get("round") or 1), log)
        return

    # one_battle()-style targets (not generate/builder) now run through
    # Campaign.step() instead -- built once here, not per round, so
    # each target's Campaign keeps its own rng/state coherent across
    # this whole process run. See _build_campaign()'s docstring for why
    # budget/trial_every are effectively unbounded.
    campaigns = {
        t["name"]: _build_campaign(store, model, t, log, reflect_model=reflect_model)
        for t in T if not t.get("generate") and not t.get("builder")
    }

    best: dict = {}
    stop_file = ROOT / "data" / "zoid_stop"
    deadline = time.monotonic() + args.minutes * 60

    for round_i in range(1, args.rounds + 1):
        if stop_file.exists():
            log("stop file present -- halting"); stop_file.unlink(); break
        if time.monotonic() > deadline:
            log("minute budget spent -- halting"); break
        log(f"\n=== round {round_i} ===")
        _mem_gate(log)
        if not _disk_gate(log):
            continue
        for tgt in T:
            if time.monotonic() > deadline:
                log("  (deadline reached mid-round)"); break
            if stop_file.exists():
                break
            try:
                if tgt.get("generate"):
                    one_generate_battle(store, model, tgt, best, log)
                elif tgt.get("builder"):
                    one_scaffold_battle(store, model, tgt, best, log)
                else:
                    one_campaign_battle(campaigns[tgt["name"]], model, best, log)
            except Exception as e:
                log(f"  {tgt['name']}: ERROR {type(e).__name__}: {e}")
        commit_progress(round_i, log)
        log(f"  best so far: " + ", ".join(f"{k}={v:.2f}" for k, v in best.items()))
        if T and all(best.get(t["name"], 0) >= 0.999 for t in T):
            log("\nall targets solved -- stopping"); break

    log("\n=== zoid loop done ===")
    for k, v in sorted(best.items()):
        log(f"  {k:15} {v:.2f}  {'SOLVED' if v >= 0.999 else ''}")


if __name__ == "__main__":
    main()
