"""Apply parsed unified-diff hunks to text, tolerating shifted context.

apply(text, hunks, max_offset=3, dry_run=False) -> new_text
  * hunks are applied top-down; each hunk's expected position is adjusted
    by the net line delta of the hunks already applied;
  * if the old lines don't match at that position, search up to
    `max_offset` lines before/after (nearest first) -- context offset matching;
  * no match -> PatchError naming the hunk; NOTHING is partially applied;
  * dry_run=True validates every hunk and returns the ORIGINAL text.
The trailing-newline state of `text` is preserved.
"""


class PatchError(Exception):
    pass


def _find(lines, old, want, max_offset):
    for delta in [0] + [d for k in range(1, max_offset + 1) for d in (-k, k)]:
        at = want + delta
        if 0 <= at <= len(lines) - len(old) and lines[at:at + len(old)] == old:
            return at
    return None


def apply(text, hunks, max_offset=3, dry_run=False):
    trailing_nl = text.endswith("\n")
    lines = text.splitlines()
    out = list(lines)
    shift = 0
    for i, h in enumerate(hunks):
        old = [t for tag, t in h["lines"] if tag in " -"]
        new = [t for tag, t in h["lines"] if tag in " +"]
        want = h["old_start"] - 1 + shift
        at = _find(out, old, want, max_offset)
        if at is None:
            raise PatchError(f"hunk {i + 1} (line {h['old_start']}) does not apply")
        out[at:at + len(old)] = new
        shift += len(new) - len(old)
    if dry_run:
        return text
    res = "\n".join(out)
    return res + "\n" if trailing_nl and out else res
