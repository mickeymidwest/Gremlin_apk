"""Semantic versions and constraint matching.

Versions are "MAJOR.MINOR.PATCH" compared NUMERICALLY (1.10.0 > 1.9.0).
Constraint strings are comma-separated clauses, ALL must hold:
  "1.2.3" or "=1.2.3"    exact
  ">=1.2.0" ">1.2.0" "<2.0.0" "<=2.0.0"
  "^1.2.3"   >=1.2.3 <2.0.0      "^0.2.3"  >=0.2.3 <0.3.0   (0.x: minor is breaking)
  "~1.2.3"   >=1.2.3 <1.3.0
  "*"        anything
"""


def parse(v):
    parts = v.strip().split(".")
    if len(parts) != 3:
        raise ValueError(f"bad version {v!r}")
    return tuple(int(p) for p in parts)


def _clause_ok(ver, clause):
    clause = clause.strip()
    if clause in ("", "*"):
        return True
    for op in (">=", "<=", ">", "<", "="):
        if clause.startswith(op):
            other = parse(clause[len(op):])
            return {">=": ver >= other, "<=": ver <= other, ">": ver > other,
                    "<": ver < other, "=": ver == other}[op]
    if clause.startswith("^"):
        lo = parse(clause[1:])
        hi = (lo[0] + 1, 0, 0) if lo[0] > 0 else (0, lo[1] + 1, 0)
        return lo <= ver < hi
    if clause.startswith("~"):
        lo = parse(clause[1:])
        return lo <= ver < (lo[0], lo[1] + 1, 0)
    return ver == parse(clause)


def satisfies(version, constraint):
    ver = parse(version) if isinstance(version, str) else version
    return all(_clause_ok(ver, c) for c in constraint.split(","))


def best(versions, constraints):
    """Highest version satisfying every constraint, or None."""
    ok = [v for v in versions if all(satisfies(v, c) for c in constraints)]
    return max(ok, key=parse) if ok else None
