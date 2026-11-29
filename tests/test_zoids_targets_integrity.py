"""Every Zoids Battle v2 code target is unique, offline, and actually a bug:

* names / task ids are unique across the whole suite (external ~/Downloads
  targets + in-repo fixtures/zoid_targets);
* each starter repo FAILS its own check, cleanly and in < 5 s;
* each in-repo target is SOLVABLE: overlaying its reference fix from
  fixtures/zoid_target_solutions/ turns the suite green (also < 5 s), and the
  reference fix is not readable from inside the target (sandbox) directory.
"""
from __future__ import annotations

import collections
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import zoid_loop  # noqa: E402
from magic_core.magic import zoid_targets, zoids_v2  # noqa: E402

EXPECTED_IN_REPO = 18
EXTERNAL_V2 = ["temp-convert", "list-ops", "mini-ledger", "text-utils", "graph-paths",
               "csv-report", "nsfuzz", "tlvfuzz", "inifuzz"]
STARTER_BUDGET_S = 5.0


def _code_targets():
    return [t for t in zoid_loop.targets() if not t.get("generate") and not t.get("builder")]


ALL = _code_targets()
IN_REPO = zoid_targets.discover(REPO)


def _offline_env():
    env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
    # any accidental network use fails fast instead of hanging
    env.update(http_proxy="http://127.0.0.1:9", https_proxy="http://127.0.0.1:9",
               PIP_NO_INDEX="1", PYTHONDONTWRITEBYTECODE="1")
    return env


def _copy(tgt, dst: Path) -> Path:
    work = dst / "repo"
    shutil.copytree(tgt["repo"], work, ignore=zoids_v2._IGNORE)
    return work


def _check(tgt, work: Path) -> tuple[int, str, float]:
    task = tgt["task"]
    if type(tgt.get("verifier")).__name__ == "PytestVerifier":
        cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "addopts="]
    else:  # harness-writing cfuzz targets: the starter has no harness, so the build must fail
        cmd = ["bash", "-c", task.verify_cmd]
    t0 = time.monotonic()
    r = subprocess.run(cmd, cwd=work, capture_output=True, text=True, timeout=60, env=_offline_env())
    return r.returncode, (r.stdout + r.stderr)[-1500:], time.monotonic() - t0


def test_suite_size_and_unique_names():
    names = [t["name"] for t in ALL]
    ids = [t["task"].id for t in ALL]
    assert not [n for n, c in collections.Counter(names).items() if c > 1]
    assert not [i for i, c in collections.Counter(ids).items() if c > 1]
    assert len(IN_REPO) == EXPECTED_IN_REPO
    present_external = [n for n in EXTERNAL_V2 if n in names]
    assert len(ALL) == len(present_external) + EXPECTED_IN_REPO
    if len(present_external) == len(EXTERNAL_V2):
        assert len(ALL) == 27


def test_in_repo_target_metadata():
    seen = collections.Counter()
    for t in IN_REPO:
        meta = json.loads((t["repo"] / "target.json").read_text())
        assert meta["category"] in zoid_targets.CATEGORIES
        assert meta["name"] == t["repo"].name
        assert "do NOT edit test_*" in meta["prompt"]
        assert list(t["repo"].glob("test_*.py")), t["name"]
        seen[meta["category"]] += 1
    assert set(seen) == set(zoid_targets.CATEGORIES)


@pytest.mark.parametrize("tgt", ALL, ids=lambda t: t["name"])
def test_starter_fails_cleanly_offline(tgt, tmp_path):
    work = _copy(tgt, tmp_path)
    rc, out, dt = _check(tgt, work)
    assert rc != 0, f"{tgt['name']}: starter code already passes its check:\n{out}"
    assert dt < STARTER_BUDGET_S, f"{tgt['name']}: starter check took {dt:.1f}s"
    if type(tgt.get("verifier")).__name__ == "PytestVerifier":
        assert "failed" in out or "error" in out.lower(), out


@pytest.mark.parametrize("tgt", IN_REPO, ids=lambda t: t["name"])
def test_reference_solution_passes_and_is_outside_sandbox(tgt, tmp_path):
    sol = zoid_targets.solution_dir(REPO, tgt["name"])
    assert sol.is_dir() and sol.resolve() not in tgt["repo"].resolve().parents
    assert not (tgt["repo"] / "zoid_target_solutions").exists()
    work = _copy(tgt, tmp_path)
    for f in sol.rglob("*"):
        if f.is_file():
            rel = f.relative_to(sol)
            assert (work / rel).exists(), f"solution file {rel} has no starter counterpart"
            shutil.copy(f, work / rel)
    rc, out, dt = _check(tgt, work)
    assert rc == 0, f"{tgt['name']}: reference solution fails:\n{out}"
    assert dt < STARTER_BUDGET_S
