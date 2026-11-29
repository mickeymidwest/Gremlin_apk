"""Cloud coding provider key vault, outbound redaction, and key testing.

Keys + selected model IDs live in ``data/magic/provider_keys.json`` (atomic
write, chmod 0600, gitignored, and blocked by the ``protect_sensitive_paths``
hook). A key from the vault wins over the provider's env var. Nothing here
ever returns or logs a raw key: callers get masked metadata only.

Only Venice AI is defined. Cloud use is opt-in -- see cloud_assist.py
(``cloud_coding_config`` defaults to ``mode: off``).
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

VAULT_REL_PATH = "data/magic/provider_keys.json"
_DEFAULT_ROOT = Path(__file__).resolve().parent.parent
_LOCK = threading.RLock()
TEST_TIMEOUT_S = 10.0


@dataclass(frozen=True)
class Provider:
    name: str
    label: str
    base_url: str
    env_var: str
    default_model: str
    head: str                 # registry name of the cloud coding head
    test_path: str            # GET {base_url}{test_path} validates the key
    balance_header: str


PROVIDERS: dict[str, Provider] = {
    "venice": Provider(
        name="venice",
        label="Venice AI",
        base_url="https://api.venice.ai/api/v1",
        env_var="VENICE_API_KEY",
        default_model="deepseek-v4-1-flash-1017-uncensored",
        head="venice-coder",
        # Validates the key and returns live balance/tier info (/models does not
        # need auth on Venice, so it can't validate anything).
        test_path="/api_keys/rate_limits",
        balance_header="x-venice-balance-usd",
    ),
}


def provider(name: str) -> Provider:
    p = PROVIDERS.get(str(name or "").strip().lower())
    if p is None:
        raise KeyError(f"unknown provider {name!r}")
    return p


def vault_path(root: Optional[str | Path] = None) -> Path:
    return Path(root or _DEFAULT_ROOT) / VAULT_REL_PATH


# ------------------------------------------------------------------ vault I/O

def _load(root: Optional[str | Path] = None) -> dict:
    p = vault_path(root)
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError):
        return {"providers": {}}
    if not isinstance(data, dict) or not isinstance(data.get("providers"), dict):
        return {"providers": {}}
    return data


def _atomic_write(root: Optional[str | Path], data: dict) -> None:
    p = vault_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".provider_keys.", suffix=".tmp", dir=str(p.parent))
    try:
        os.fchmod(fd, 0o600)                       # never world/group readable, even briefly
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
        os.chmod(p, 0o600)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


_KEY_OK = re.compile(r"^[\x21-\x7e]{8,512}$")   # printable, no whitespace


def _clean_key(raw: Any) -> str:
    key = str(raw or "").strip()
    if not _KEY_OK.match(key):
        raise ValueError("api_key must be 8-512 printable characters with no spaces")
    return key


_MODEL_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/\-]{0,127}$")


def _clean_model(raw: Any) -> str:
    model = str(raw or "").strip()
    if not _MODEL_OK.match(model):
        raise ValueError("model must be 1-128 chars of letters, digits, . _ : / -")
    return model


def set_provider_key(name: str, api_key: Optional[str] = None, model: Optional[str] = None,
                     *, root: Optional[str | Path] = None) -> dict:
    """Store a key and/or model id. Returns masked metadata for the provider."""
    p = provider(name)
    with _LOCK:
        data = _load(root)
        entry = dict(data["providers"].get(p.name) or {})
        if api_key is not None and str(api_key).strip():
            entry["api_key"] = _clean_key(api_key)
        if model is not None and str(model).strip():
            entry["model"] = _clean_model(model)
        if not entry:
            raise ValueError("nothing to save: give api_key and/or model")
        entry["updated"] = time.time()
        data["providers"][p.name] = entry
        _atomic_write(root, data)
    return describe(p.name, root=root)


def clear_provider(name: str, *, root: Optional[str | Path] = None) -> dict:
    p = provider(name)
    with _LOCK:
        data = _load(root)
        data["providers"].pop(p.name, None)
        _atomic_write(root, data)
    return describe(p.name, root=root)


def get_provider_key(name: str, *, root: Optional[str | Path] = None) -> str:
    """Raw key for an outbound request (vault first, then env). '' if none."""
    p = provider(name)
    entry = _load(root)["providers"].get(p.name) or {}
    return str(entry.get("api_key") or os.environ.get(p.env_var, "") or "").strip()


def get_provider_model(name: str, *, root: Optional[str | Path] = None) -> str:
    p = provider(name)
    entry = _load(root)["providers"].get(p.name) or {}
    return str(entry.get("model") or p.default_model)


def is_configured(name: str, *, root: Optional[str | Path] = None) -> bool:
    try:
        return bool(get_provider_key(name, root=root))
    except KeyError:
        return False


def mask(key: str) -> str:
    key = str(key or "")
    if not key:
        return ""
    if len(key) < 16:
        return "••••"
    return f"{key[:4]}…{key[-4:]}"


def describe(name: Optional[str] = None, *, root: Optional[str | Path] = None) -> Any:
    """Masked metadata. With a name: that provider's dict; else {name: dict}."""
    data = _load(root)

    def _one(p: Provider) -> dict:
        entry = data["providers"].get(p.name) or {}
        vault_key = str(entry.get("api_key") or "")
        env_key = os.environ.get(p.env_var, "")
        key = vault_key or env_key
        return {
            "provider": p.name,
            "label": p.label,
            "configured": bool(key),
            "source": "vault" if vault_key else ("env" if env_key else "none"),
            "masked_key": mask(key),
            "model": str(entry.get("model") or p.default_model),
            "default_model": p.default_model,
            "head": p.head,
            "base_url": p.base_url,
            "env_var": p.env_var,
            "updated": entry.get("updated"),
        }

    if name is not None:
        return _one(provider(name))
    return {p.name: _one(p) for p in PROVIDERS.values()}


# ------------------------------------------------------------ redaction

_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=\-]{8,}")
_ENV_SECRET_LINE_RE = re.compile(
    r"(?im)^(\s*(?:export\s+)?[A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD)[A-Z0-9_]*\s*[=:]\s*)"
    r"(['\"]?)[^\s'\"]+\2")
_VENICE_KEY_RE = re.compile(r"\bVENICE_[A-Z_]*KEY_[A-Za-z0-9_\-]{16,}")


def _known_secrets(root: Optional[str | Path] = None) -> list[str]:
    base = Path(root or _DEFAULT_ROOT)
    out: list[str] = []
    for p in PROVIDERS.values():
        try:
            k = get_provider_key(p.name, root=root)
        except Exception:
            k = ""
        if k:
            out.append(k)
    for rel in ("data/server_token.txt", "data/admin_token.txt", ".magic/gemini_api_key"):
        try:
            v = (base / rel).read_text().strip()
        except OSError:
            v = ""
        if v:
            out.append(v)
    for env in ("GEMINI_API_KEY", "OPENAI_API_KEY", "MAGIC_TOKEN", "MAGIC_ADMIN_TOKEN"):
        v = os.environ.get(env, "").strip()
        if v:
            out.append(v)
    # longest first so a key that contains another is replaced whole
    return sorted({s for s in out if len(s) >= 8}, key=len, reverse=True)


def redact_outbound_secrets(text: str, *, root: Optional[str | Path] = None,
                            extra: Optional[list[str]] = None) -> str:
    """Strip secrets from anything about to leave the box (code, tracebacks,
    diffs, prompts): bearer tokens, .env-style *_KEY= / *_TOKEN= lines, the
    configured provider/Magic keys, and the generic secret shapes the mutation
    log already scrubs."""
    if not text:
        return text or ""
    s = str(text)
    for secret in list(extra or []) + _known_secrets(root):
        if secret and len(secret) >= 8:
            s = s.replace(secret, "[REDACTED]")
    s = _BEARER_RE.sub(lambda m: f"{m.group(1)} [REDACTED]", s)
    s = _ENV_SECRET_LINE_RE.sub(lambda m: f"{m.group(1)}[REDACTED]", s)
    s = _VENICE_KEY_RE.sub("[REDACTED]", s)
    try:
        from .mutation_log import _scrub_str
        s = _scrub_str(s)
    except Exception:
        pass
    return s


# ------------------------------------------------------------ key test

def _parse_balance(headers: Any, body: Any, header: str) -> Optional[float]:
    raw = None
    try:
        raw = headers.get(header) if headers is not None else None
    except Exception:
        raw = None
    if raw is None and isinstance(body, dict):
        data = body.get("data") if isinstance(body.get("data"), dict) else body
        bal = data.get("balances") if isinstance(data, dict) else None
        if isinstance(bal, dict):
            raw = bal.get("USD", bal.get("usd"))
    try:
        return round(float(raw), 4) if raw is not None else None
    except (TypeError, ValueError):
        return None


def test_provider_key(name: str, override_key: Optional[str] = None, *,
                      root: Optional[str | Path] = None,
                      http_get: Optional[Callable[..., Any]] = None) -> dict:
    """Validate a key against the provider's test endpoint (HTTPS only, 10s).

    -> {ok, status_code, latency_ms, balance_usd, detail, error}. Never echoes
    the key. `http_get(url, headers=, timeout=)` is injectable for tests."""
    out: dict[str, Any] = {"ok": False, "status_code": None, "latency_ms": None,
                           "balance_usd": None, "detail": "", "error": None}
    try:
        p = provider(name)
    except KeyError as e:
        out["error"] = str(e)
        return out
    key = str(override_key).strip() if override_key else get_provider_key(p.name, root=root)
    if not key:
        out["error"] = f"no {p.label} key configured"
        return out
    url = p.base_url.rstrip("/") + p.test_path
    if not url.startswith("https://"):
        out["error"] = "refusing a non-HTTPS key test"
        return out
    if http_get is None:
        import httpx

        def http_get(u, headers=None, timeout=None):
            return httpx.get(u, headers=headers, timeout=timeout, follow_redirects=False)
    t0 = time.perf_counter()
    try:
        resp = http_get(url, headers={"Authorization": f"Bearer {key}",
                                      "Accept": "application/json"}, timeout=TEST_TIMEOUT_S)
    except Exception as e:
        out["latency_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        out["error"] = redact_outbound_secrets(f"{type(e).__name__}: {e}", root=root, extra=[key])[:300]
        return out
    out["latency_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    status = int(getattr(resp, "status_code", 0) or 0)
    out["status_code"] = status
    try:
        body = resp.json()
    except Exception:
        body = None
    out["balance_usd"] = _parse_balance(getattr(resp, "headers", None), body, p.balance_header)
    data = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else body
    if isinstance(data, dict):
        bal = data.get("balances")
        if isinstance(bal, dict):
            out["balances"] = {str(k): v for k, v in bal.items() if isinstance(v, (int, float))}
        tier = data.get("apiTier")
        if isinstance(tier, dict) and tier.get("id"):
            out["tier"] = str(tier.get("id"))
    if 200 <= status < 300:
        out["ok"] = True
        bals = out.get("balances") or {}
        if bals and not any(float(v) > 0 for v in bals.values()):
            out["detail"] = "key accepted -- but the account has no credit (USD/DIEM 0); calls will 402"
        else:
            out["detail"] = "key accepted"
    elif status == 401:
        out["detail"] = "key rejected (401)"
    elif status == 403:
        # Venice has documented this endpoint as admin-key-only at times; an
        # inference-only key can still be valid for chat completions.
        out["detail"] = "key not allowed to read rate limits (403) -- it may be inference-only"
        out["inconclusive"] = True
    elif status == 402:
        out["detail"] = "key valid but balance exhausted (402)"
    elif status == 429:
        out["detail"] = "rate limited (429) -- try again shortly"
        out["inconclusive"] = True
    else:
        snippet = ""
        if isinstance(body, dict):
            err = body.get("error")
            snippet = str(err.get("message") if isinstance(err, dict) else (err or ""))[:160]
        out["detail"] = redact_outbound_secrets(f"HTTP {status} {snippet}".strip(), root=root, extra=[key])
    return out


test_provider_key.__test__ = False   # not a pytest test, despite the name
