"""Dependency resolver over an in-memory registry.

registry = {pkg: {version: {dep: constraint, ...}, ...}, ...}
resolve(root_deps, registry) -> {pkg: version}
  * every package gets the HIGHEST version satisfying ALL constraints placed
    on it by anything in the resolved graph (diamond dependencies intersect);
  * if a newly added constraint invalidates an earlier pick, the package is
    re-picked and its own deps re-examined;
  * no satisfying version -> ResolutionError naming the package;
  * a dependency cycle in the resolved graph -> CycleError(path) where path
    starts and ends with the same package, e.g. ["a", "b", "a"].
"""
from semver import best, satisfies


class ResolutionError(Exception):
    pass


class CycleError(Exception):
    def __init__(self, path):
        super().__init__(" -> ".join(path))
        self.path = path


def resolve(root_deps, registry):
    constraints = {}
    chosen = {}
    queue = []

    def add(pkg, constraint):
        constraints.setdefault(pkg, []).append(constraint)
        queue.append(pkg)

    for pkg, c in root_deps.items():
        add(pkg, c)
    while queue:
        pkg = queue.pop(0)
        if pkg not in registry:
            raise ResolutionError(f"unknown package {pkg}")
        cur = chosen.get(pkg)
        if cur is not None and all(satisfies(cur, c) for c in constraints[pkg]):
            continue
        pick = best(list(registry[pkg]), constraints[pkg])
        if pick is None:
            raise ResolutionError(f"no version of {pkg} satisfies {constraints[pkg]}")
        chosen[pkg] = pick
        for dep, c in registry[pkg][pick].items():
            add(dep, c)
    _check_cycles(chosen, registry)
    return chosen


def _check_cycles(chosen, registry):
    state = {}

    def visit(pkg, stack):
        if state.get(pkg) == "done":
            return
        if state.get(pkg) == "active":
            raise CycleError(stack[stack.index(pkg):] + [pkg])
        state[pkg] = "active"
        for dep in registry[pkg][chosen[pkg]]:
            visit(dep, stack + [pkg])
        state[pkg] = "done"

    for p in sorted(chosen):
        visit(p, [])
