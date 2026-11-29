"""Parse a unified diff (single file) into hunks.

Hunk header: "@@ -l[,s] +l[,s] @@" -- an omitted count means 1. Line
numbers are 1-based. Each hunk is a dict:
  {"old_start": int, "old_count": int, "new_start": int, "new_count": int,
   "lines": [(" "|"-"|"+", text), ...]}
"\ No newline at end of file" markers are ignored. Header lines
("--- a/x", "+++ b/x", "diff --git ...", "index ...") are skipped.
"""
import re

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class DiffError(Exception):
    pass


def parse_unified(diff_text):
    hunks = []
    cur = None
    for line in diff_text.splitlines():
        m = _HUNK.match(line)
        if m:
            cur = {"old_start": int(m.group(1)), "old_count": int(m.group(2) or 1),
                   "new_start": int(m.group(3)), "new_count": int(m.group(4) or 1), "lines": []}
            hunks.append(cur)
            continue
        if cur is None or line.startswith(("--- ", "+++ ", "diff ", "index ")):
            continue
        if line.startswith("\\"):
            continue
        tag, text = (line[:1] or " "), line[1:]
        if tag not in " -+":
            raise DiffError(f"bad hunk line {line!r}")
        cur["lines"].append((tag, text))
    for h in hunks:
        old = sum(1 for t, _ in h["lines"] if t in " -")
        if old != h["old_count"]:
            raise DiffError(f"hunk at {h['old_start']} has {old} old lines, header says {h['old_count']}")
    return hunks
