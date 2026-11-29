#!/usr/bin/env python3
"""Validate data/lora_exemplars.jsonl and export a clean LoRA-ready dataset.

Offline and read-only on the source file. It never starts training.

  python scripts/export_lora_dataset.py --stats          # validate + stats only
  python scripts/export_lora_dataset.py                  # -> data/magic/lora_export/lora-<stamp>.jsonl (ChatML)
  python scripts/export_lora_dataset.py --format instruction --out my.jsonl
  python scripts/export_lora_dataset.py --prune-empty-diff --backup-dir data/magic/backups/x
      (rewrites the SOURCE file without the invalid coding rows, after a backup)

A row is kept when it has a non-empty user turn and assistant turn, and --
for coding sources (zoids_battle, fix, build) -- the assistant turn carries a
non-empty ```diff block. Exact duplicate (user, assistant) pairs are dropped.

Formats:
  chatml       {"messages": [{"role": "system"|"user"|"assistant", "content": ...}]}
  instruction  {"instruction": ..., "output": ..., "source": ..., "target": ...}
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from magic_core.magic.exemplar_harvest import has_diff  # noqa: E402
from magic_core.magic.skill_dedupe import exemplar_target  # noqa: E402

CODING_SOURCES = {"zoids_battle", "fix", "build"}
SYSTEM_PROMPT = ("You are Magic, a careful local coding agent. Read the code and tests, make the "
                 "smallest correct fix, and show it as a unified diff.")


def _turns(row: dict) -> tuple[str, str]:
    user = asst = ""
    for m in row.get("messages") or []:
        if not isinstance(m, dict):
            continue
        if m.get("role") == "user" and not user:
            user = str(m.get("content") or "").strip()
        elif m.get("role") == "assistant":
            asst = str(m.get("content") or "").strip()
    return user, asst


def validate(rows: list) -> tuple[list[dict], list[tuple[int, str]]]:
    keep: list[dict] = []
    bad: list[tuple[int, str]] = []
    seen: set[str] = set()
    for i, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            bad.append((i, "not an object"))
            continue
        user, asst = _turns(row)
        if not user or not asst:
            bad.append((i, "missing user or assistant turn"))
            continue
        src = str((row.get("meta") or {}).get("source") or "")
        if src in CODING_SOURCES and not has_diff(asst):
            bad.append((i, f"{src}: empty diff"))
            continue
        h = hashlib.sha1(f"{user}\x00{asst}".encode("utf-8")).hexdigest()
        if h in seen:
            bad.append((i, "exact duplicate"))
            continue
        seen.add(h)
        keep.append(row)
    return keep, bad


def read_rows(path: Path) -> tuple[list, list[tuple[int, str]]]:
    rows, bad = [], []
    if not path.is_file():
        return rows, bad
    for i, ln in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not ln.strip():
            continue
        try:
            rows.append(json.loads(ln))
        except json.JSONDecodeError as e:
            rows.append(None)
            bad.append((i, f"malformed JSON: {e.msg}"))
    return rows, bad


def to_record(row: dict, fmt: str) -> dict:
    user, asst = _turns(row)
    meta = row.get("meta") or {}
    if fmt == "instruction":
        return {"instruction": user, "output": asst, "source": meta.get("source") or "",
                "target": exemplar_target(row) or meta.get("target") or ""}
    return {"messages": [{"role": "system", "content": SYSTEM_PROMPT},
                         {"role": "user", "content": user},
                         {"role": "assistant", "content": asst}]}


def stats(rows: list[dict]) -> dict:
    by_src = collections.Counter(str((r.get("meta") or {}).get("source") or "unknown") for r in rows)
    by_tgt = collections.Counter(exemplar_target(r) or "-" for r in rows
                                 if (r.get("meta") or {}).get("source") == "zoids_battle")
    return {"total": len(rows), "by_source": dict(by_src), "zoids_by_target": dict(sorted(by_tgt.items()))}


def _atomic_write(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent))
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.writelines(lines)
    os.replace(tmp, path)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", default=str(ROOT))
    ap.add_argument("--src", default=None, help="default: <root>/data/lora_exemplars.jsonl")
    ap.add_argument("--out", default=None)
    ap.add_argument("--format", choices=("chatml", "instruction"), default="chatml")
    ap.add_argument("--stats", action="store_true", help="validate + print stats, write nothing")
    ap.add_argument("--prune-empty-diff", action="store_true",
                    help="rewrite the source file without invalid rows (needs --backup-dir)")
    ap.add_argument("--backup-dir", default=None)
    args = ap.parse_args(argv)

    root = Path(args.root)
    src = Path(args.src) if args.src else root / "data" / "lora_exemplars.jsonl"
    raw, bad_json = read_rows(src)
    keep, bad = validate([r for r in raw if r is not None])
    report = {"source_file": str(src), "read": len(raw), "kept": len(keep),
              "dropped": len(bad) + len(bad_json),
              "drop_reasons": dict(collections.Counter(r for _, r in bad + bad_json)),
              "kept_stats": stats(keep)}
    print(json.dumps(report, indent=2))

    if args.prune_empty_diff:
        if not args.backup_dir:
            print("refusing --prune-empty-diff without --backup-dir", file=sys.stderr)
            return 2
        bdir = Path(args.backup_dir)
        bdir.mkdir(parents=True, exist_ok=True)
        if src.is_file():
            shutil.copy2(src, bdir / src.name)
        _atomic_write(src, [json.dumps(r, ensure_ascii=False) + "\n" for r in keep])
        print(f"pruned source: {len(raw)} -> {len(keep)} rows (backup in {bdir})")
        return 0
    if args.stats:
        return 0
    out = Path(args.out) if args.out else (
        root / "data" / "magic" / "lora_export" / f"lora-{args.format}-{time.strftime('%Y%m%d-%H%M%S')}.jsonl")
    _atomic_write(out, [json.dumps(to_record(r, args.format), ensure_ascii=False) + "\n" for r in keep])
    print(f"exported {len(keep)} {args.format} rows -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
