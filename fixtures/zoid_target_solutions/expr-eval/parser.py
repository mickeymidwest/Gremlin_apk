"""Recursive-descent evaluator.

Precedence, loosest first:
  or  <  and  <  not  <  comparisons (== != < <= > >=, non-chaining)
  <  + -  <  * / %  <  unary -  <  ^ (power, RIGHT-associative)
Binary + - * / % are LEFT-associative (10 - 4 - 3 == 3). Unary minus binds
looser than ^ (-2 ^ 2 == -4). `and`/`or` SHORT-CIRCUIT and return the
deciding operand (0 and 1/0 == 0). Division or modulo by zero raises
EvalError("division by zero"). Names are looked up in `env`.
"""
from tokenizer import tokenize


class EvalError(Exception):
    pass


class _P:
    def __init__(self, src, env):
        self.toks = tokenize(src)
        self.i = 0
        self.env = env or {}

    def peek(self):
        return self.toks[self.i]

    def take(self, kind=None, value=None):
        k, v = self.toks[self.i]
        if (kind and k != kind) or (value is not None and v != value):
            raise EvalError(f"expected {value or kind}, got {v!r}")
        self.i += 1
        return v

    # Each level returns a thunk (zero-arg callable) so and/or can short-circuit.
    def expr(self):
        node = self.or_()
        self.take("EOF")
        return node

    def or_(self):
        left = self.and_()
        while self.peek() == ("KW", "or"):
            self.take()
            right = self.and_()
            left = (lambda a, b: (lambda: a() or b()))(left, right)
        return left

    def and_(self):
        left = self.not_()
        while self.peek() == ("KW", "and"):
            self.take()
            right = self.not_()
            left = (lambda a, b: (lambda: a() and b()))(left, right)
        return left

    def not_(self):
        if self.peek() == ("KW", "not"):
            self.take()
            inner = self.not_()
            return lambda: not inner()
        return self.cmp()

    def cmp(self):
        left = self.add()
        k, v = self.peek()
        if k == "OP" and v in ("==", "!=", "<", "<=", ">", ">="):
            self.take()
            right = self.add()
            ops = {"==": lambda a, b: a == b, "!=": lambda a, b: a != b, "<": lambda a, b: a < b,
                   "<=": lambda a, b: a <= b, ">": lambda a, b: a > b, ">=": lambda a, b: a >= b}
            f = ops[v]
            return lambda: f(left(), right())
        return left

    def add(self):
        left = self.mul()
        while self.peek()[0] == "OP" and self.peek()[1] in ("+", "-"):
            op = self.take()
            right = self.mul()
            left = (lambda a, b, o: (lambda: a() + b() if o == "+" else a() - b()))(left, right, op)
        return left

    def mul(self):
        left = self.unary()
        while self.peek()[0] == "OP" and self.peek()[1] in ("*", "/", "%"):
            op = self.take()
            right = self.unary()
            left = (lambda a, b, o: (lambda: _arith(o, a(), b())))(left, right, op)
        return left

    def unary(self):
        if self.peek() == ("OP", "-"):
            self.take()
            inner = self.unary()
            return lambda: -inner()
        return self.power()

    def power(self):
        base = self.atom()
        if self.peek() == ("OP", "^"):
            self.take()
            exp = self.unary()          # right-assoc, and allows 2 ^ -1
            return lambda: base() ** exp()
        return base

    def atom(self):
        k, v = self.peek()
        if k == "NUM":
            self.take()
            return lambda: v
        if k == "KW" and v in ("true", "false"):
            self.take()
            return lambda: v == "true"
        if k == "NAME":
            self.take()
            if v not in self.env:
                raise EvalError(f"unknown name {v}")
            val = self.env[v]
            return lambda: val
        if (k, v) == ("OP", "("):
            self.take()
            node = self.or_()
            self.take("OP", ")")
            return node
        raise EvalError(f"unexpected {v!r}")


def _arith(op, a, b):
    if op in ("/", "%") and b == 0:
        raise EvalError("division by zero")
    if op == "*":
        return a * b
    if op == "/":
        return a / b
    return a % b


def evaluate(src, env=None):
    return _P(src, env).expr()()
