"""Tokenizer for the expression language.

Tokens: numbers (int or float like 3, 3.5, .5), names (true/false/and/or/not
are keywords), operators + - * / % ^ ( ) == != < <= > >=. Whitespace is
ignored. Returns a list of (kind, value) with kinds NUM, NAME, OP, KW, EOF.
"""
import re

_TOKEN = re.compile(r"\s*(?:(\d+\.\d*|\.\d+|\d+)|([A-Za-z_]\w*)|(==|!=|<=|>=|[-+*/%^()<>]))")
KEYWORDS = {"and", "or", "not", "true", "false"}


class TokenError(Exception):
    pass


def tokenize(src):
    out = []
    pos = 0
    src = src.rstrip()
    while pos < len(src):
        m = _TOKEN.match(src, pos)
        if not m or m.end() == pos:
            raise TokenError(f"unexpected character at {pos}: {src[pos:pos + 1]!r}")
        num, name, op = m.groups()
        if num is not None:
            out.append(("NUM", float(num) if "." in num else int(num)))
        elif name is not None:
            out.append(("KW" if name in KEYWORDS else "NAME", name))
        else:
            out.append(("OP", op))
        pos = m.end()
    out.append(("EOF", None))
    return out
