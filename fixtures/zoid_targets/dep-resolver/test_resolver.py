import pytest

from resolver import CycleError, ResolutionError, resolve
from semver import best, satisfies

REG = {
    "app-core": {"1.0.0": {"log": "^1.0.0", "http": ">=2.1.0,<3.0.0"}},
    "http": {"2.0.0": {"log": "^1.0.0"}, "2.4.0": {"log": "~1.2.0"}, "3.0.0": {"log": "^2.0.0"}},
    "log": {"1.0.0": {}, "1.2.5": {}, "1.9.0": {}, "1.10.0": {}, "2.0.0": {}},
}


def test_numeric_version_ordering():
    assert best(["1.9.0", "1.10.0", "1.2.0"], ["*"]) == "1.10.0"
    assert satisfies("1.10.0", ">1.9.0")


def test_caret_tilde_and_ranges():
    assert satisfies("1.4.0", "^1.2.3") and not satisfies("2.0.0", "^1.2.3")
    assert satisfies("0.2.9", "^0.2.3") and not satisfies("0.3.0", "^0.2.3")
    assert satisfies("1.2.9", "~1.2.3") and not satisfies("1.3.0", "~1.2.3")
    assert satisfies("2.5.0", ">=2.1.0,<3.0.0") and not satisfies("3.0.0", ">=2.1.0,<3.0.0")


def test_diamond_constraints_intersect():
    # app-core wants log ^1 (-> 1.10.0 alone) but http 2.4.0 pins log ~1.2.0
    assert resolve({"app-core": "1.0.0"}, REG) == {"app-core": "1.0.0", "http": "2.4.0", "log": "1.2.5"}


def test_highest_version_wins():
    assert resolve({"log": "^1.0.0"}, REG) == {"log": "1.10.0"}


def test_unsatisfiable_names_package():
    with pytest.raises(ResolutionError, match="log"):
        resolve({"log": ">=3.0.0"}, REG)


def test_conflicting_diamond_is_an_error():
    # http 2.4.0 needs log ~1.2.0, the root needs log >=1.9.0: no version satisfies both
    with pytest.raises(ResolutionError, match="log"):
        resolve({"http": "2.4.0", "log": ">=1.9.0"}, REG)


def test_cycle_detected_with_path():
    reg = {"a": {"1.0.0": {"b": "*"}}, "b": {"1.0.0": {"c": "*"}}, "c": {"1.0.0": {"a": "*"}}}
    with pytest.raises(CycleError) as ei:
        resolve({"a": "*"}, reg)
    p = ei.value.path
    assert p[0] == p[-1] and set(p) == {"a", "b", "c"} and len(p) == 4
