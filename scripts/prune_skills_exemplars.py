#!/usr/bin/env python3
"""De-duplicate / prune Skill Cards and Zoids LoRA exemplars.

Dry run by default (prints the plan). With --apply:
  * copies data/skills + data/lora_exemplars.jsonl into --backup-dir first
    (refuses to apply without a backup),
  * MOVES removed cards into data/skills/.trash/<stamp>/ (gitignored, undoable;
    never deletes) with a manifest.json of path -> reason,
  * rewrites data/lora_exemplars.jsonl atomically keeping <= --max-per-target
    distinct verified solutions per Zoids target (real /fix,/build kept as-is).

Rules live in magic_core/magic/skill_dedupe.py (shared with the save paths).
"""
from __future__ import annotations

import argparse
import collections
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402

from magic_core.magic import skill_dedupe as sd  # noqa: E402
from magic_core.magic.skill_admin import normalize_skill_status  # noqa: E402


def load_cards(skills_dir: Path) -> list[dict]:
    cards = []
    for sub, dep in ((skills_dir, False), (skills_dir / "_deprecated", True)):
        for p in sorted(sub.glob("*.yaml")):
            try:
                d = yaml.safe_load(p.read_text(encoding="utf-8"))
            except Exception:
                d = None
            if not isinstance(d, dict):
                d = {"name": p.stem, "status": "candidate", "purpose": "", "procedure": [], "_malformed": True}
            d["_path"] = p
            d["_ui_status"] = normalize_skill_status(d.get("status"), in_deprecated_dir=dep)
            cards.append(d)
    return cards


def counts(cards: list[dict]) -> dict[str, int]:
    c = collections.Counter(x["_ui_status"] for x in cards)
    return {"passed": c.get("passed", 0), "failed": c.get("failed", 0), "draft": c.get("draft", 0)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(ROOT))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--backup-dir", default=None)
    ap.add_argument("--max-per-target", type=int, default=sd.MAX_PER_TARGET)
    ap.add_argument("--threshold", type=float, default=sd.NEAR_DUP_JACCARD)
    args = ap.parse_args()
    root = Path(args.root)
    skills_dir = root / "data" / "skills"
    ex_path = root / "data" / "lora_exemplars.jsonl"

    cards = load_cards(skills_dir)
    plan = sd.plan_card_cleanup(cards, threshold=args.threshold)
    for c in cards:
        if c.get("_malformed") and not any(r["card"] is c for r in plan):
            plan.append({"card": c, "reason": "malformed YAML", "kept": None})
    removed = {id(r["card"]) for r in plan}
    after = [c for c in cards if id(c) not in removed]

    rows = []
    if ex_path.is_file():
        rows = [json.loads(ln) for ln in ex_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    keep_rows, drop_rows = sd.plan_exemplar_cleanup(rows, max_per_target=args.max_per_target)

    print(f"skill cards: before {counts(cards)} total={len(cards)}")
    print(f"skill cards: after  {counts(after)} total={len(after)}  (removing {len(plan)})")
    for r in plan:
        print(f"  - [{r['card']['_ui_status']}] {r['card'].get('name')}: {r['reason']}  ({r['card']['_path'].relative_to(root)})")
    print(f"exemplars: before {len(rows)}  after {len(keep_rows)}  (dropping {len(drop_rows)})")
    for d in drop_rows:
        print(f"  - {d['reason']}  battle={d['row'].get('meta', {}).get('battle_id')}")

    if not args.apply:
        print("dry run -- pass --apply (with --backup-dir) to make these changes")
        return 0
    if not args.backup_dir:
        print("refusing to --apply without --backup-dir", file=sys.stderr)
        return 2
    bdir = Path(args.backup_dir)
    if not (bdir / "skills").is_dir():
        shutil.copytree(skills_dir, bdir / "skills")
    if ex_path.is_file() and not (bdir / "lora_exemplars.jsonl").exists():
        bdir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ex_path, bdir / "lora_exemplars.jsonl")

    stamp = time.strftime("cleanup-%Y%m%d-%H%M%S")
    trash = skills_dir / ".trash" / stamp
    manifest = []
    for r in plan:
        src = r["card"]["_path"]
        rel = src.relative_to(skills_dir)
        dst = trash / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        manifest.append({"from": str(rel), "to": str(dst.relative_to(skills_dir)), "reason": r["reason"],
                         "kept": (r["kept"] or {}).get("name") if r["kept"] else None})
    if manifest:
        (trash / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    if rows and drop_rows:
        fd, tmp = tempfile.mkstemp(prefix=".lora_", suffix=".jsonl", dir=str(ex_path.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for r in keep_rows:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
        os.replace(tmp, ex_path)
    try:
        from magic_core.magic.store import invalidate_skills_cache
        invalidate_skills_cache()
    except Exception:
        pass
    print(f"applied: moved {len(manifest)} cards to {trash.relative_to(root)}; exemplars now {len(keep_rows)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
