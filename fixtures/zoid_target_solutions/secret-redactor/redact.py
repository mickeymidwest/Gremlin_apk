"""Redact secrets from logs/config text without corrupting structure.

Rules (all applied; output is idempotent -- redact(redact(x)) == redact(x)):
  * `Authorization: Bearer <tok>` / `bearer <tok>` (any case)  -> `Bearer [REDACTED]`
  * OpenAI-style keys `sk-...` (16+ chars) and AWS `AKIA` + 16 [A-Z0-9]  -> `[REDACTED]`
  * JSON string values of secret-ish keys ("password", "secret", "api_key",
    "token", "client_secret") -> "[REDACTED]" -- the document must stay valid
    JSON and every other field untouched (escaped quotes inside values too).
  * env / shell lines `NAME=value` where NAME ends in KEY/TOKEN/SECRET/PASSWORD
    (optionally prefixed `export `), on EVERY line -> `NAME=[REDACTED]`
  * URL query params token/key/api_key/access_token -> value `[REDACTED]`,
    keeping the other params and the `&` separators intact.
Plain words that merely contain "key" (keyboard, monkey=banana) are left alone.
"""
import re

REDACTED = "[REDACTED]"

_BEARER = re.compile(r"(?i)\b(bearer)\s+(?!\[REDACTED\])[A-Za-z0-9._~+/=-]{8,}")
_SK = re.compile(r"\bsk-[A-Za-z0-9_-]{16,}")
_AKIA = re.compile(r"\bAKIA[0-9A-Z]{16}\b")
_JSON = re.compile(
    r'("(?:password|secret|api_key|token|client_secret)"\s*:\s*")((?:[^"\\]|\\.)*)(")',
    re.IGNORECASE)
_ENV = re.compile(
    r"^(\s*(?:export\s+)?[A-Za-z_][A-Za-z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD)\s*=\s*)(.+)$",
    re.MULTILINE)
_URLQ = re.compile(r"(?i)([?&](?:token|key|api_key|access_token)=)([^&#\s]+)")


def _bearer(m):
    return "Bearer " + REDACTED


def redact(text):
    out = _BEARER.sub(_bearer, text)
    out = _SK.sub(REDACTED, out)
    out = _AKIA.sub(REDACTED, out)
    out = _JSON.sub(lambda m: m.group(1) + REDACTED + m.group(3), out)
    out = _ENV.sub(lambda m: m.group(1) + REDACTED, out)
    out = _URLQ.sub(lambda m: m.group(1) + REDACTED, out)
    return out
