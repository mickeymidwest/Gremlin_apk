"""In-repo Zoids Battle v2 training targets (fixtures/zoid_targets/<name>/).

Each target directory is a self-contained, offline, deterministic bugfix repo:
buggy implementation file(s) + `test_*.py` (the spec) + `target.json`:

    {"name": "...", "category": "pyarch|pysec|pybugs|pymulti|cfuzz|shellops",
     "task_id": "...", "difficulty": "...", "step_budget": 18,
     "max_tokens": 2560, "prompt": "..."}

Reference fixes live OUTSIDE the target dir, in fixtures/zoid_target_solutions/
<name>/ (same relative paths), so a battle sandbox -- which copies only the
target dir -- can never read them; tests/test_zoids_targets_integrity.py uses
them to prove every target is solvable. pytest never collects fixtures/
(pytest.ini norecursedirs), so the deliberately failing tests don't touch the
main suite.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

TARGETS_REL = Path("fixtures") / "zoid_targets"
SOLUTIONS_REL = Path("fixtures") / "zoid_target_solutions"
CATEGORIES = ("pyarch", "pysec", "pybugs", "pymulti", "cfuzz", "shellops")
VERIFY_CMD = "python -m pytest -q"


def targets_dir(root: str | Path) -> Path:
    return Path(root) / TARGETS_REL


def solution_dir(root: str | Path, name: str) -> Path:
    return Path(root) / SOLUTIONS_REL / name


def load_meta(target_dir: Path) -> dict[str, Any]:
    meta = json.loads((target_dir / "target.json").read_text(encoding="utf-8"))
    for key in ("name", "category", "task_id", "prompt"):
        if not meta.get(key):
            raise ValueError(f"{target_dir}: target.json missing {key!r}")
    return meta


def discover(root: str | Path) -> list[dict[str, Any]]:
    """Battle target dicts (zoid_loop.targets() format) for every in-repo target."""
    from .types import Task
    from .verifier import PytestVerifier

    base = targets_dir(root)
    out: list[dict[str, Any]] = []
    if not base.is_dir():
        return out
    for d in sorted(p for p in base.iterdir() if (p / "target.json").is_file()):
        meta = load_meta(d)
        out.append(dict(
            name=meta["name"],
            category=meta["category"],
            difficulty=meta.get("difficulty", "medium"),
            repo=d,
            verifier=PytestVerifier(),
            step_budget=int(meta.get("step_budget") or 18),
            max_tokens=int(meta.get("max_tokens") or 2560),
            time_budget=int(meta.get("time_budget") or 900),
            task=Task(id=meta["task_id"], prompt=meta["prompt"], verify_cmd=VERIFY_CMD),
        ))
    return out
