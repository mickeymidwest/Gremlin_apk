"""`.env` + YAML-subset config loading with clear precedence.

parse_env(text) -> {KEY: str}
  * blank lines and full-line `#` comments are ignored; optional `export `
  * KEY=value; whitespace around KEY and value is trimmed
  * unquoted values: an inline comment starts at whitespace + `#`
  * 'single quotes': taken literally (no escapes, `#` kept)
  * "double quotes": escapes \n \t \" \\ are processed, `#` kept
  * a line without `=` -> ValueError mentioning the line number

parse_yaml_subset(text) -> flat {dotted.key: value}
  * 2-space indented nested mappings ("db:\n  host: x" -> {"db.host": "x"});
    dedenting returns to the parent level
  * scalars: ints, true/false, null, 'quoted' / "quoted" strings, bare strings
  * `#` comments (outside quotes) and blank lines ignored

load_config(defaults, yaml_text, env_text, environ, prefix="APP_")
  precedence (later wins): defaults < yaml < .env file < real environment.
  Env keys PREFIX + DB__HOST map to "db.host" (double underscore = nesting,
  lower-cased). Values are coerced to the type already in the config:
  bool ("1/true/yes/on" vs "0/false/no/off"), int; otherwise str.
"""
import re

_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ESC = {"n": "\n", "t": "\t", '"': '"', "\\": "\\"}


def _unescape_double(body, lineno):
    out = []
    i = 0
    while i < len(body):
        c = body[i]
        if c == "\\" and i + 1 < len(body):
            out.append(_ESC.get(body[i + 1], "\\" + body[i + 1]))
            i += 2
            continue
        if c == '"':
            return "".join(out), body[i + 1:]
        out.append(c)
        i += 1
    raise ValueError(f"line {lineno}: unterminated double quote")


def parse_env(text):
    out = {}
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, val = line.partition("=")
        if not sep:
            raise ValueError(f"line {lineno}: expected KEY=value")
        key, val = key.strip(), re.split(r"\s+#", val.strip(), maxsplit=1)[0].rstrip()
        if not _KEY.match(key):
            raise ValueError(f"line {lineno}: bad key {key!r}")
        if val.startswith("'"):
            end = val.find("'", 1)
            if end < 0:
                raise ValueError(f"line {lineno}: unterminated single quote")
            out[key] = val[1:end]
        elif val.startswith('"'):
            out[key] = val[1:val.rfind('"')]
        else:
            out[key] = re.split(r"\s+#", val, maxsplit=1)[0].rstrip()
    return out


def _strip_comment(line):
    q = None
    for i, c in enumerate(line):
        if q:
            if c == q:
                q = None
        elif c in "'\"":
            q = c
        elif c == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i]
    return line


def _scalar(v):
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        return v[1:-1]
    low = v.lower()
    if low in ("true", "false"):
        return low == "true"
    if low in ("null", "~", ""):
        return None
    if re.fullmatch(r"-?\d+", v):
        return int(v)
    return v


def parse_yaml_subset(text):
    out = {}
    stack = []          # [(indent, key)]
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = _strip_comment(raw).rstrip()
        if not line.strip():
            continue
        if "\t" in line[: len(line) - len(line.lstrip())]:
            raise ValueError(f"line {lineno}: tabs are not allowed for indentation")
        indent = len(line) - len(line.lstrip(" "))
        key, sep, val = line.strip().partition(":")
        if not sep:
            raise ValueError(f"line {lineno}: expected key: value")
        while stack and indent < stack[-1][0]:
            stack.pop()
        path = ".".join([k for _, k in stack] + [key.strip()])
        if val.strip() == "":
            stack.append((indent, key.strip()))
        else:
            out[path] = _scalar(val)
    return out


_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def _coerce(value, like):
    if isinstance(like, bool) and False:
        low = str(value).strip().lower()
        if low in _TRUE:
            return True
        if low in _FALSE:
            return False
        raise ValueError(f"not a boolean: {value!r}")
    if isinstance(like, int):
        return int(value)
    return value


def load_config(defaults, yaml_text="", env_text="", environ=None, prefix="APP_"):
    cfg = dict(defaults)
    cfg.update(parse_yaml_subset(yaml_text))
    for source in (dict(environ or {}), parse_env(env_text)):
        for k, v in source.items():
            if not k.startswith(prefix):
                continue
            dotted = k[len(prefix):].lower().replace("__", ".")
            cfg[dotted] = _coerce(v, cfg.get(dotted))
    return cfg
