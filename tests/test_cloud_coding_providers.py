"""Cloud coding providers (Venice AI): key vault, redaction, OpenAI-compatible
backend, review routing, 2-fail escalation, Zoids local-only lock, endpoints.
All HTTP is mocked; every test uses an isolated tmp_path root."""
from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
from types import SimpleNamespace

import pytest

from magic_core import cloud_assist, hooks, provider_keys
from magic_core.backends.base import GenerationResult, ModelBackend, ModelInfo
from magic_core.backends.openai_compat import OpenAICompatBackend
from magic_core.registry import ModelRegistry

FAKE_KEY = "VENICE_INFERENCE_KEY_testOnly_abcdefghijklmnop0123456789"
FAKE_KEY_2 = "VENICE_INFERENCE_KEY_rotated_ZYXWVUTSRQPONMLKJ987654321"


@pytest.fixture(autouse=True)
def _iso(monkeypatch):
    monkeypatch.delenv("VENICE_API_KEY", raising=False)
    monkeypatch.delenv("ZOID_ALLOW_CLOUD", raising=False)
    monkeypatch.delenv("MAGIC_LOCAL_REVIEW", raising=False)


def _all_text(obj) -> str:
    return json.dumps(obj, default=str)


# ------------------------------------------------------------- key vault

def test_vault_is_0600_masked_and_never_returns_raw_key(tmp_path):
    meta = provider_keys.set_provider_key("venice", api_key=FAKE_KEY, root=tmp_path)
    p = provider_keys.vault_path(tmp_path)
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    assert meta["configured"] and meta["source"] == "vault"
    assert meta["masked_key"] == FAKE_KEY[:4] + "…" + FAKE_KEY[-4:]
    assert meta["model"] == "deepseek-v4-1-flash-1017-uncensored"
    assert FAKE_KEY not in _all_text(provider_keys.describe(root=tmp_path))
    assert provider_keys.get_provider_key("venice", root=tmp_path) == FAKE_KEY


def test_vault_model_update_keeps_key_and_clear_removes(tmp_path):
    provider_keys.set_provider_key("venice", api_key=FAKE_KEY, root=tmp_path)
    provider_keys.set_provider_key("venice", model="deepseek-v4-pro", root=tmp_path)
    assert provider_keys.get_provider_model("venice", root=tmp_path) == "deepseek-v4-pro"
    assert provider_keys.get_provider_key("venice", root=tmp_path) == FAKE_KEY
    meta = provider_keys.clear_provider("venice", root=tmp_path)
    assert meta["configured"] is False and meta["source"] == "none"
    assert stat.S_IMODE(os.stat(provider_keys.vault_path(tmp_path)).st_mode) == 0o600


def test_env_key_is_fallback_and_vault_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("VENICE_API_KEY", FAKE_KEY_2)
    assert provider_keys.describe("venice", root=tmp_path)["source"] == "env"
    provider_keys.set_provider_key("venice", api_key=FAKE_KEY, root=tmp_path)
    assert provider_keys.get_provider_key("venice", root=tmp_path) == FAKE_KEY


@pytest.mark.parametrize("bad", ["short", "has space in it 12345", "x" * 600])
def test_vault_rejects_bad_keys(tmp_path, bad):
    with pytest.raises(ValueError):
        provider_keys.set_provider_key("venice", api_key=bad, root=tmp_path)


def test_unknown_provider_is_rejected(tmp_path):
    with pytest.raises(KeyError):
        provider_keys.set_provider_key("notrack", api_key=FAKE_KEY, root=tmp_path)


def test_protect_sensitive_paths_blocks_vault():
    assert hooks._match_sensitive_path("data/magic/provider_keys.json") == "provider key vault"
    d = hooks._builtin_protect_sensitive_paths({"tool": "write_file", "path": "data/magic/provider_keys.json"})
    assert d.allowed is False
    d = hooks._builtin_protect_sensitive_paths({"tool": "run_shell", "command": "rm data/magic/provider_keys.json"})
    assert d.allowed is False


def test_vault_is_gitignored():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run(["git", "-C", root, "check-ignore", "-q", "data/magic/provider_keys.json"])
    assert r.returncode == 0


# ------------------------------------------------------------- redaction

def test_redact_outbound_secrets(tmp_path):
    provider_keys.set_provider_key("venice", api_key=FAKE_KEY, root=tmp_path)
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data" / "server_token.txt").write_text("magic-server-token-1234567890")
    text = (f"Traceback: used {FAKE_KEY}\n"
            "Authorization: Bearer abcDEF123456789xyz\n"
            "export OPENAI_API_KEY=sk-live-should-vanish\n"
            "GITHUB_TOKEN = 'ghtoken_value_here'\n"
            "server says magic-server-token-1234567890\n"
            "VENICE_ADMIN_KEY_unknownButShaped1234567890\n"
            "normal code: x = compute_key(1)\n")
    out = provider_keys.redact_outbound_secrets(text, root=tmp_path)
    for secret in (FAKE_KEY, "abcDEF123456789xyz", "sk-live-should-vanish", "ghtoken_value_here",
                   "magic-server-token-1234567890", "VENICE_ADMIN_KEY_unknownButShaped1234567890"):
        assert secret not in out
    assert "OPENAI_API_KEY=" in out and "Bearer [REDACTED]" in out
    assert "x = compute_key(1)" in out


# ------------------------------------------------------------- key test

class _Resp:
    def __init__(self, status, body=None, headers=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


def test_key_test_ok_reports_balance_without_echoing_key(tmp_path):
    provider_keys.set_provider_key("venice", api_key=FAKE_KEY, root=tmp_path)
    seen = {}

    def fake_get(url, headers=None, timeout=None):
        seen.update(url=url, auth=headers["Authorization"], timeout=timeout)
        return _Resp(200, {"data": {"balances": {"USD": 12.5, "DIEM": 0}, "apiTier": {"id": "paid"}}},
                     {"x-venice-balance-usd": "12.5"})

    r = provider_keys.test_provider_key("venice", root=tmp_path, http_get=fake_get)
    assert r["ok"] is True and r["status_code"] == 200 and r["balance_usd"] == 12.5
    assert r["tier"] == "paid" and r["latency_ms"] is not None
    assert seen["url"] == "https://api.venice.ai/api/v1/api_keys/rate_limits"
    assert seen["timeout"] == 10.0 and seen["auth"] == f"Bearer {FAKE_KEY}"
    assert FAKE_KEY not in _all_text(r)


def test_key_test_flags_zero_credit_and_401(tmp_path):
    zero = provider_keys.test_provider_key(
        "venice", override_key=FAKE_KEY, root=tmp_path,
        http_get=lambda *a, **k: _Resp(200, {"data": {"balances": {"USD": 0, "DIEM": 0}}}))
    assert zero["ok"] and "no credit" in zero["detail"]
    bad = provider_keys.test_provider_key(
        "venice", override_key=FAKE_KEY, root=tmp_path,
        http_get=lambda *a, **k: _Resp(401, {"error": f"invalid key {FAKE_KEY}"}))
    assert bad["ok"] is False and bad["status_code"] == 401
    assert FAKE_KEY not in _all_text(bad)


def test_key_test_network_error_is_redacted(tmp_path):
    def boom(*a, **k):
        raise RuntimeError(f"connect failed for {FAKE_KEY}")
    r = provider_keys.test_provider_key("venice", override_key=FAKE_KEY, root=tmp_path, http_get=boom)
    assert r["ok"] is False and FAKE_KEY not in _all_text(r)


def test_key_test_refuses_non_https(tmp_path, monkeypatch):
    p = provider_keys.PROVIDERS["venice"]
    monkeypatch.setitem(provider_keys.PROVIDERS, "venice",
                        provider_keys.Provider(**{**p.__dict__, "base_url": "http://api.venice.ai/api/v1"}))
    r = provider_keys.test_provider_key("venice", override_key=FAKE_KEY, root=tmp_path,
                                        http_get=lambda *a, **k: pytest.fail("must not call"))
    assert r["ok"] is False and "HTTPS" in r["error"]


def test_key_test_without_key(tmp_path):
    r = provider_keys.test_provider_key("venice", root=tmp_path, http_get=lambda *a, **k: pytest.fail("x"))
    assert r["ok"] is False and "no Venice AI key" in r["error"]


# ------------------------------------------------------------- backend

class _FakeStream:
    def __init__(self, status, lines):
        self.status_code = status
        self._lines = lines
        self.headers = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aiter_lines(self):
        for ln in self._lines:
            yield ln

    async def aread(self):
        return b'{"error": {"message": "nope"}}'


class _FakeClient:
    calls: list = []

    def __init__(self, timeout=None, responses=None, stream_lines=None):
        self.timeout = timeout
        self._responses = responses
        self._stream_lines = stream_lines

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, headers=None, json=None):
        _FakeClient.calls.append({"url": url, "headers": headers, "json": json})
        return self._responses.pop(0)

    def stream(self, method, url, headers=None, json=None):
        _FakeClient.calls.append({"url": url, "headers": headers, "json": json, "stream": True})
        return _FakeStream(200, self._stream_lines)


def _backend(tmp_path, responses=None, stream_lines=None):
    _FakeClient.calls = []
    return OpenAICompatBackend(
        ModelInfo(name="venice-coder", kind="api_cloud"), provider="venice", root=tmp_path,
        client_factory=lambda timeout=None: _FakeClient(timeout, responses, stream_lines))


def test_backend_generate_redacts_and_reads_key_dynamically(tmp_path):
    provider_keys.set_provider_key("venice", api_key=FAKE_KEY, root=tmp_path)
    ok = _Resp(200, {"choices": [{"message": {"content": "patched"}}],
                     "usage": {"prompt_tokens": 9, "completion_tokens": 2}}, {"x-venice-balance-usd": "3.25"})
    be = _backend(tmp_path, responses=[ok, _Resp(200, {"choices": [{"message": {"content": "again"}}]})])
    r = asyncio.run(be.generate(f"fix it; my key is {FAKE_KEY}", system="sys",
                                history=[{"role": "user", "content": "Bearer abcdefghijklmnop123"}]))
    assert r.ok and r.text == "patched" and r.meta["balance_usd"] == 3.25
    c = _FakeClient.calls[0]
    assert c["url"] == "https://api.venice.ai/api/v1/chat/completions"
    assert c["headers"]["Authorization"] == f"Bearer {FAKE_KEY}"
    assert c["json"]["model"] == "deepseek-v4-1-flash-1017-uncensored"
    assert c["json"]["venice_parameters"] == {"include_venice_system_prompt": False}
    payload = json.dumps(c["json"])
    assert FAKE_KEY not in payload and "abcdefghijklmnop123" not in payload
    # rotate key + model in the vault: next call uses them without re-creating the backend
    provider_keys.set_provider_key("venice", api_key=FAKE_KEY_2, model="deepseek-v4-pro", root=tmp_path)
    asyncio.run(be.generate("again"))
    assert _FakeClient.calls[1]["headers"]["Authorization"] == f"Bearer {FAKE_KEY_2}"
    assert _FakeClient.calls[1]["json"]["model"] == "deepseek-v4-pro"


def test_backend_http_errors_never_raise_or_leak(tmp_path):
    provider_keys.set_provider_key("venice", api_key=FAKE_KEY, root=tmp_path)
    be = _backend(tmp_path, responses=[_Resp(402, {"error": {"message": f"no funds for {FAKE_KEY}"}})])
    r = asyncio.run(be.generate("x"))
    assert not r.ok and "402" in r.error and "insufficient balance" in r.error
    assert FAKE_KEY not in r.error


def test_backend_without_key_is_unavailable(tmp_path):
    be = _backend(tmp_path, responses=[])
    assert be.is_available() is False
    r = asyncio.run(be.generate("x"))
    assert not r.ok and "no Venice AI key" in r.error


def test_backend_stream_parses_sse(tmp_path):
    provider_keys.set_provider_key("venice", api_key=FAKE_KEY, root=tmp_path)
    lines = ['data: {"choices":[{"delta":{"content":"Hel"}}]}', "",
             'data: {"choices":[{"delta":{"content":"lo"}}]}', "data: [DONE]"]
    be = _backend(tmp_path, stream_lines=lines)

    async def _collect():
        return [d async for d in be.generate_stream("hi")]
    assert asyncio.run(_collect()) == ["Hel", "lo"]
    assert _FakeClient.calls[0]["json"]["stream"] is True


def test_registry_cloud_head_appears_only_when_configured(tmp_path):
    reg = ModelRegistry()
    reg.register_cloud_heads(str(tmp_path))
    assert reg.get("venice-coder") is None and "venice-coder" not in reg.names()
    provider_keys.set_provider_key("venice", api_key=FAKE_KEY, root=tmp_path)
    assert isinstance(reg.get("venice-coder"), OpenAICompatBackend)
    assert "venice-coder" in reg.names()


# ------------------------------------------------------------- config

def test_cloud_config_defaults_off_and_validates(tmp_path):
    assert cloud_assist.get_config(tmp_path) == {"mode": "off", "provider": "auto", "allow_zoids": False}
    cfg = cloud_assist.set_config(tmp_path, {"mode": "review_only", "provider": "venice"})
    assert cfg == {"mode": "review_only", "provider": "venice", "allow_zoids": False}
    assert cloud_assist.get_config(tmp_path)["mode"] == "review_only"
    with pytest.raises(ValueError):
        cloud_assist.set_config(tmp_path, {"mode": "always"})
    with pytest.raises(ValueError):
        cloud_assist.set_config(tmp_path, {"provider": "notrack"})
    # allow_zoids only flips on an explicit True
    assert cloud_assist.set_config(tmp_path, {"allow_zoids": "yes"})["allow_zoids"] is False


# ------------------------------------------------------------- review routing

def _reg_with(tmp_path, *names):
    reg = ModelRegistry()

    class _B(ModelBackend):
        async def generate(self, *a, **k):
            return GenerationResult(model=self.info.name, text="")
    for n in names:
        reg.backends[n] = _B(ModelInfo(name=n, kind="local_gguf"))
    reg.register_cloud_heads(str(tmp_path))
    return reg


def test_review_models_routes_to_cloud_only_when_enabled(tmp_path, monkeypatch):
    from magic_core import tools
    reg = _reg_with(tmp_path, "qwen2.5-coder-14b", "qwen2.5-14b", "gemini")
    ctx = SimpleNamespace(registry=reg, project_root=str(tmp_path))
    provider_keys.set_provider_key("venice", api_key=FAKE_KEY, root=tmp_path)
    assert tools._review_models(ctx) == ("gemini", "qwen2.5-coder-14b")        # mode off -> unchanged
    cloud_assist.set_config(tmp_path, {"mode": "review_only"})
    assert tools._review_models(ctx) == ("venice-coder", "gemini")             # zero VRAM swap
    monkeypatch.setenv("MAGIC_LOCAL_REVIEW", "1")
    assert tools._review_models(ctx) == ("qwen2.5-coder-14b", "qwen2.5-14b")   # explicit local wins
    monkeypatch.delenv("MAGIC_LOCAL_REVIEW")
    provider_keys.clear_provider("venice", root=tmp_path)
    assert tools._review_models(ctx) == ("gemini", "qwen2.5-coder-14b")        # no key -> local


def test_unreachable_cloud_reviewer_falls_back_to_local(tmp_path):
    from magic_core import review
    provider_keys.set_provider_key("venice", api_key=FAKE_KEY, root=tmp_path)
    reg = _reg_with(tmp_path, "qwen2.5-coder-14b")
    calls = []

    class _Router:
        registry = reg

        async def route(self, name, prompt, system=None, **kw):
            calls.append(name)
            if name == "venice-coder":
                return GenerationResult(model=name, text="", error="HTTP 402 (insufficient balance)")
            return GenerationResult(model=name, text='{"verdict": "APPROVE", "feedback": ""}')

    rnd = asyncio.run(review._review_once(_Router(), "venice-coder", "diff", "goal"))
    assert calls == ["venice-coder", "qwen2.5-coder-14b"]
    assert rnd.approved is True and rnd.reviewer == "qwen2.5-coder-14b"
    assert "reviewed locally" in rnd.feedback


def test_unreachable_local_reviewer_still_fails_closed(tmp_path):
    from magic_core import review
    reg = _reg_with(tmp_path, "qwen2.5-coder-14b")

    class _Router:
        registry = reg

        async def route(self, name, prompt, system=None, **kw):
            return GenerationResult(model=name, text="", error="down")

    rnd = asyncio.run(review._review_once(_Router(), "qwen2.5-coder-14b", "diff", "goal"))
    assert rnd.approved is False and "unreachable" in rnd.feedback


# ------------------------------------------------------------- escalation

def test_battle_escalates_once_after_two_failed_verifications(tmp_path):
    from magic_core.magic.battle import run_battle
    from magic_core.magic.model import ScriptedModel
    from magic_core.magic.types import Task
    (tmp_path / "m.py").write_text("x = 1\n")
    calls = []

    def esc(task_prompt, signal, repo, check):
        calls.append(signal)
        return {"verified": True, "detail": "cloud diff from venice-coder applied and verified"}

    model = ScriptedModel(["DONE\nfixed", "DONE\nreally fixed", "DONE\nagain"])
    fails = iter([(False, "AssertionError: one"), (False, "AssertionError: two")] + [(False, "x")] * 5)
    tr = run_battle(Task(id="e", prompt="fix m", verify_cmd="true"), str(tmp_path), model,
                    skills=[], facts=[], step_budget=6, plan=False,
                    on_done=lambda: next(fails), escalate=esc)
    assert calls == ["AssertionError: two"]                 # only on the 2nd consecutive failure
    assert tr.final_message.startswith("(cloud assist)")


def test_battle_without_escalator_stays_local(tmp_path):
    from magic_core.magic.battle import run_battle
    from magic_core.magic.model import ScriptedModel
    from magic_core.magic.types import Task
    model = ScriptedModel(["DONE\na", "DONE\nb", "DONE\nc"])
    tr = run_battle(Task(id="l", prompt="p", verify_cmd="true"), str(tmp_path), model,
                    skills=[], facts=[], step_budget=4, plan=False,
                    on_done=lambda: (False, "still failing"))
    assert not (tr.final_message or "").startswith("(cloud assist)")
    assert not any("cloud escalation" in (s.content or "") for s in tr.steps)


def _git_repo(path):
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    (path / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    subprocess.run(["git", "-C", str(path), "add", "."], check=True)
    subprocess.run(["git", "-C", str(path), "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-qm", "init"], check=True)


_GOOD_DIFF = ("```diff\n--- a/calc.py\n+++ b/calc.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n"
              "-    return a - b\n+    return a + b\n```")


class _CloudCoder(ModelBackend):
    def __init__(self, text, ok=True):
        super().__init__(ModelInfo(name="venice-coder", kind="api_cloud"))
        self.text, self._ok, self.prompts = text, ok, []

    def is_available(self):
        return True

    async def generate(self, prompt, system=None, **kw):
        self.prompts.append(prompt)
        return GenerationResult(model="venice-coder", text=self.text if self._ok else "",
                                error=None if self._ok else "HTTP 402")


def _esc(tmp_path, coder):
    provider_keys.set_provider_key("venice", api_key=FAKE_KEY, root=tmp_path)
    reg = ModelRegistry()
    reg.backends["venice-coder"] = coder
    cfg = {"mode": "assist", "provider": "auto", "allow_zoids": False}
    return cloud_assist.Escalator(reg, tmp_path, purpose="fix", cfg=cfg)


def _check_calc(repo):
    def _check():
        r = subprocess.run(["python3", "-c", "import calc; assert calc.add(2, 3) == 5"],
                           cwd=str(repo), capture_output=True, text=True)
        return r.returncode == 0, r.stderr
    return _check


def test_escalator_applies_verifies_and_harvests(tmp_path):
    from magic_core import lora_dataset
    repo = tmp_path / "repo"
    repo.mkdir()
    _git_repo(repo)
    coder = _CloudCoder(_GOOD_DIFF)
    esc = _esc(tmp_path, coder)
    signal = f'File "{repo}/calc.py", line 2, in add\nAssertionError token={FAKE_KEY}'
    res = esc("make add() add", signal, repo, _check_calc(repo))
    assert res["verified"] and res["applied"] and res["harvested"]
    assert "a + b" in (repo / "calc.py").read_text()
    assert FAKE_KEY not in coder.prompts[0] and "calc.py" in coder.prompts[0]
    rec = [json.loads(ln) for ln in lora_dataset.dataset_path(tmp_path).read_text().splitlines()][-1]
    assert rec["meta"]["source"] == "cloud_assist" and rec["meta"]["verified"] is True
    assert FAKE_KEY not in json.dumps(rec)
    # single-use per task
    assert esc("again", signal, repo, _check_calc(repo))["attempted"] is False


def test_escalator_reverts_a_diff_that_fails_verification(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git_repo(repo)
    wrong = _GOOD_DIFF.replace("a + b", "a * b")
    esc = _esc(tmp_path, _CloudCoder(wrong))
    res = esc("fix add", "AssertionError", repo, _check_calc(repo))
    assert res["attempted"] and not res["verified"] and not res["applied"]
    assert "a - b" in (repo / "calc.py").read_text()            # reverted to the original


def test_escalator_cloud_failure_is_clean(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git_repo(repo)
    res = _esc(tmp_path, _CloudCoder("", ok=False))("fix", "err", repo, _check_calc(repo))
    assert res["attempted"] and not res["verified"] and "cloud call failed" in res["detail"]


def test_make_escalator_requires_assist_mode(tmp_path):
    reg = ModelRegistry()
    reg.register_cloud_heads(str(tmp_path))
    provider_keys.set_provider_key("venice", api_key=FAKE_KEY, root=tmp_path)
    assert cloud_assist.make_escalator(reg, tmp_path, purpose="fix") is None          # default off
    cloud_assist.set_config(tmp_path, {"mode": "review_only"})
    assert cloud_assist.make_escalator(reg, tmp_path, purpose="fix") is None
    cloud_assist.set_config(tmp_path, {"mode": "assist"})
    assert isinstance(cloud_assist.make_escalator(reg, tmp_path, purpose="fix"), cloud_assist.Escalator)


def test_zoids_stay_local_unless_both_flags(tmp_path, monkeypatch):
    provider_keys.set_provider_key("venice", api_key=FAKE_KEY, root=tmp_path)
    cloud_assist.set_config(tmp_path, {"mode": "assist"})
    assert cloud_assist.zoid_escalator(tmp_path) is None                  # no allow_zoids, no env
    monkeypatch.setenv("ZOID_ALLOW_CLOUD", "1")
    assert cloud_assist.zoid_escalator(tmp_path) is None                  # env only
    monkeypatch.delenv("ZOID_ALLOW_CLOUD")
    cloud_assist.set_config(tmp_path, {"allow_zoids": True})
    assert cloud_assist.zoid_escalator(tmp_path) is None                  # flag only
    monkeypatch.setenv("ZOID_ALLOW_CLOUD", "1")
    z = cloud_assist.zoid_escalator(tmp_path)
    assert isinstance(z, cloud_assist.Escalator) and z.uses_left == 5     # both + bounded


# ------------------------------------------------------------- endpoints

@pytest.fixture
def client(tmp_path):
    from magic_core import server
    from magic_core.persona import PersonaBackend
    from magic_core.router import Router

    class _B(ModelBackend):
        async def generate(self, *a, **k):
            return GenerationResult(model="d", text="ok")
    reg = ModelRegistry()
    be = _B(ModelInfo(name="dummy", kind="local_gguf"))
    reg.backends["dummy"] = be
    reg.backends["magic"] = PersonaBackend(ModelInfo(name="magic", kind="persona", display_name="Magic"),
                                           primary=be, fallbacks=[], system_prompt="sys")
    reg.register_cloud_heads(str(tmp_path))
    loop = server.start_background_loop()
    app = server.create_app(reg, Router(reg), tmp_path, loop, token="tok", admin_token="adm")
    yield app.test_client()
    loop.call_soon_threadsafe(loop.stop)


H = {"Authorization": "Bearer tok"}


def test_provider_endpoints_require_auth(client):
    assert client.get("/providers/keys").status_code == 401
    assert client.post("/providers/keys/venice", json={"api_key": FAKE_KEY}).status_code == 401
    assert client.delete("/providers/keys/venice").status_code == 401
    assert client.post("/providers/keys/venice/test").status_code == 401
    assert client.post("/providers/coding-config", json={"mode": "assist"}).status_code == 401


def test_provider_endpoints_flow_never_return_raw_key(client, tmp_path, monkeypatch):
    r = client.post("/providers/keys/venice", json={"api_key": FAKE_KEY, "model": "deepseek-v4-pro"}, headers=H)
    assert r.status_code == 200 and FAKE_KEY not in r.get_data(as_text=True)
    v = r.get_json()["providers"]["venice"]
    assert v["configured"] and v["model"] == "deepseek-v4-pro" and v["masked_key"].endswith(FAKE_KEY[-4:])
    g = client.get("/providers/keys", headers=H)
    assert FAKE_KEY not in g.get_data(as_text=True)
    assert g.get_json()["cloud_coding_config"]["mode"] == "off"
    monkeypatch.setattr(provider_keys, "test_provider_key",
                        lambda name, override_key=None, root=None: {"ok": True, "status_code": 200,
                                                                    "latency_ms": 1.0, "balance_usd": 4.0,
                                                                    "detail": "key accepted", "error": None})
    t = client.post("/providers/keys/venice/test", headers=H)
    assert t.get_json()["ok"] is True and t.get_json()["balance_usd"] == 4.0
    c = client.post("/providers/coding-config", json={"mode": "assist", "provider": "venice"}, headers=H)
    assert c.get_json()["cloud_coding_config"] == {"mode": "assist", "provider": "venice", "allow_zoids": False}
    assert client.post("/providers/coding-config", json={"mode": "yolo"}, headers=H).status_code == 400
    d = client.delete("/providers/keys/venice", headers=H)
    assert d.get_json()["providers"]["venice"]["configured"] is False
    assert client.post("/providers/keys/notrack", json={"api_key": FAKE_KEY}, headers=H).status_code == 404
    assert client.post("/providers/keys/venice", json={"api_key": "bad key"}, headers=H).status_code == 400
