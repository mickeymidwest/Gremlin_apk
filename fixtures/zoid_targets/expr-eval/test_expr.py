import pytest

from parser import EvalError, evaluate
from tokenizer import tokenize


def test_tokenizer_numbers_and_keywords():
    kinds = [t for t in tokenize("3.5 + .5 * x and not true")]
    assert kinds[:4] == [("NUM", 3.5), ("OP", "+"), ("NUM", 0.5), ("OP", "*")]
    assert ("KW", "and") in kinds and ("KW", "not") in kinds and kinds[-1] == ("EOF", None)


def test_left_associative_arithmetic():
    assert evaluate("10 - 4 - 3") == 3
    assert evaluate("100 / 10 / 5") == 2
    assert evaluate("2 + 3 * 4") == 14 and evaluate("(2 + 3) * 4") == 20


def test_power_right_assoc_and_unary_precedence():
    assert evaluate("2 ^ 3 ^ 2") == 512
    assert evaluate("-2 ^ 2") == -4
    assert evaluate("2 ^ -1") == 0.5


def test_comparisons_and_booleans():
    assert evaluate("1 + 1 == 2 and not 3 < 2") is True
    assert evaluate("x >= 10 or y", {"x": 3, "y": "fallback"}) == "fallback"


def test_short_circuit_avoids_errors():
    assert evaluate("0 and 1 / 0") == 0
    assert evaluate("1 or 1 / 0") == 1


def test_division_by_zero_is_eval_error():
    with pytest.raises(EvalError, match="division by zero"):
        evaluate("5 % (2 - 2)")
    with pytest.raises(EvalError):
        evaluate("unknown + 1")
