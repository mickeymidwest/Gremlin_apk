"""Tests for OpenCode-style native tool calling, 7 core tools, post-edit diagnostics, and lean prompt."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

from magic_core import adversarial_gate as gate, build_project, diagnostics, opencode_tools as oc
from magic_core.backends import llamacpp_backend as lcb
from magic_core.backends.base import ModelInfo
from magic_core.backends.openai_compat import OpenAICompatBackend
from magic_core.registry import ModelRegistry
from magic_core.router import Router


def _init_git(root: Path, files: dict[str, str]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "test@magic"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "magic"], check=True)
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True)


def test_gemma4_models_yaml_and_llama_server_argv_include_jinja():
    import yaml

    repo_root = Path(__file__).resolve().parent.parent
    cfg = yaml.safe_load((repo_root / "config" / "models.yaml").read_text(encoding="utf-8"))
    gemma = next(e for e in cfg["models"] if e["name"] == "gemma4-26b-a4b")
    assert gemma.get("jinja") is True
    assert gemma.get("tool_calling") == "native"

    argv = lcb.build_llama_server_argv(gemma, port=8089)
    assert "--jinja" in argv
    assert "--no-mmproj-offload" in argv


def test_native_openai_tool_calls_loop_handles_null_content_and_tool_call_ids(tmp_path, monkeypatch):
    ws = tmp_path / "repo"
    _init_git(ws, {"math_mod.py": "def mul(a, b):\n    return a + b\n"})

    sent_payloads: list[dict] = []
    responses_queue = [
        # Turn 1: content=None + read(path="math_mod.py")
        {
            "choices": [{
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "call_read_101",
                        "type": "function",
                        "function": {"name": "read", "arguments": json.dumps({"path": "math_mod.py", "offset": 1, "limit": 10})},
                    }],
                },
            }],
            "usage": {"prompt_tokens": 50, "completion_tokens": 12},
        },
        # Turn 2: content=None + edit(math_mod.py)
        {
            "choices": [{
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "call_edit_202",
                        "type": "function",
                        "function": {
                            "name": "edit",
                            "arguments": json.dumps({
                                "path": "math_mod.py",
                                "old_string": "    return a + b",
                                "new_string": "    return a * b",
                            }),
                        },
                    }],
                },
            }],
        },
        # Turn 3: final answer
        {
            "choices": [{
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": "Updated `math_mod.py` so `mul(a, b)` returns `a * b`.",
                },
            }],
        },
    ]

    class _FakeResp:
        def __init__(self, payload: dict):
            self.status_code = 200
            self.headers = {}
            self._payload = payload

        def json(self):
            return self._payload

    class _FakeAsyncClient:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            sent_payloads.append(json)
            return _FakeResp(responses_queue.pop(0))

    from magic_core import provider_keys

    monkeypatch.setattr(provider_keys, "is_configured", lambda name, root=None: True)
    monkeypatch.setattr(provider_keys, "get_provider_key", lambda name, root=None: "test-key-local")
    monkeypatch.setattr(provider_keys, "get_provider_model", lambda name, root=None: "gemma4-26b-a4b")

    be = OpenAICompatBackend(
        ModelInfo(name="gemma-tool", kind="api_cloud"),
        provider="venice",
        root=tmp_path,
        client_factory=lambda **kw: _FakeAsyncClient(**kw),
    )
    reg = ModelRegistry()
    reg.backends["gemma-tool"] = be
    router = Router(reg)

    res = asyncio.run(
        oc.run_opencode_react_loop(
            router,
            "gemma-tool",
            ws,
            "Fix math_mod.mul(a, b) to multiply",
        )
    )

    assert res["ok"] is True
    assert res["turns"] == 3
    assert res["files_changed"] == ["math_mod.py"]
    assert "return a * b" in (ws / "math_mod.py").read_text(encoding="utf-8")

    # Verify all 7 OpenCode tools sent in request schemas
    tool_names = [t["function"]["name"] for t in sent_payloads[0]["tools"]]
    assert tool_names == ["read", "edit", "write", "ls", "glob", "grep", "bash"]

    # Turn 2 messages must preserve content=None + tool_calls AND role="tool" with tool_call_id="call_read_101"
    turn2_msgs = sent_payloads[1]["messages"]
    asst_msg = next(m for m in turn2_msgs if m["role"] == "assistant" and m.get("tool_calls"))
    assert asst_msg["content"] is None
    assert asst_msg["tool_calls"][0]["id"] == "call_read_101"
    tool_msg = next(m for m in turn2_msgs if m["role"] == "tool")
    assert tool_msg["tool_call_id"] == "call_read_101"
    assert tool_msg["name"] == "read"
    assert "1: def mul(a, b):" in tool_msg["content"]

    # Turn 3 preserves second tool_call_id="call_edit_202"
    turn3_tool_msgs = [m for m in sent_payloads[2]["messages"] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in turn3_tool_msgs] == ["call_read_101", "call_edit_202"]


def test_opencode_read_slices_and_edit_exact_indent_fallback_and_ambiguity(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    many_lines = "\n".join(f"line_{i} = {i}" for i in range(1, 301)) + "\n"
    (ws / "big.py").write_text(many_lines, encoding="utf-8")

    ts = oc.OpenCodeToolset(ws)

    # 1) Bounded line-numbered read slice
    ok_r, out_r = ts.execute("read", {"path": "big.py", "offset": 42, "limit": 5})
    assert ok_r is True
    assert "42: line_42 = 42" in out_r
    assert "46: line_46 = 46" in out_r
    assert "47: line_47" not in out_r
    assert "1: line_1" not in out_r

    # 2) Edit exact match, indent/whitespace-trimmed fallback, and ambiguity rejection
    (ws / "sample.py").write_text(
        "class Box:\n"
        "    def compute(self, x):\n"
        "        temp = x + 1\n"
        "        return temp * 2\n",
        encoding="utf-8",
    )
    # Exact replace
    ok_e1, _ = ts.execute(
        "edit",
        {"path": "sample.py", "old_string": "        temp = x + 1", "new_string": "        temp = x + 10"},
    )
    assert ok_e1 is True
    assert "temp = x + 10" in (ws / "sample.py").read_text(encoding="utf-8")

    # Indentation-trimmed fallback (model gives unindented block -> preserves 4/8-space indentation)
    ok_e2, out_e2 = ts.execute(
        "edit",
        {
            "path": "sample.py",
            "old_string": "temp = x + 10\nreturn temp * 2",
            "new_string": "temp = x + 20\nreturn temp * 3",
        },
    )
    assert ok_e2 is True
    assert "trimmed_indent_fallback" in out_e2
    txt_after = (ws / "sample.py").read_text(encoding="utf-8")
    assert "        temp = x + 20\n        return temp * 3" in txt_after

    # Ambiguous multi-match rejected cleanly when replace_all=False, accepted when replace_all=True
    (ws / "dup.py").write_text("val = 1\nother = 2\nval = 1\n", encoding="utf-8")
    ok_amb, out_amb = ts.execute("edit", {"path": "dup.py", "old_string": "val = 1", "new_string": "val = 9"})
    assert ok_amb is False
    assert "matched 2 locations" in out_amb

    ok_all, _ = ts.execute(
        "edit",
        {"path": "dup.py", "old_string": "val = 1", "new_string": "val = 9", "replace_all": True},
    )
    assert ok_all is True
    assert (ws / "dup.py").read_text(encoding="utf-8").count("val = 9") == 2

    # ls, glob, grep, write, bash smoke
    ok_w, _ = ts.execute("write", {"path": "sub/new_file.py", "content": "def hi():\n    return 'ok'\n"})
    assert ok_w is True
    ok_g, out_g = ts.execute("glob", {"pattern": "**/*.py"})
    assert ok_g is True and "sub/new_file.py" in out_g
    ok_gr, out_gr = ts.execute("grep", {"pattern": "return 'ok'"})
    assert ok_gr is True and "sub/new_file.py:2:" in out_gr
    ok_ls, out_ls = ts.execute("ls", {"path": "."})
    assert ok_ls is True and "sub/" in out_ls
    ok_b, out_b = ts.execute("bash", {"command": "python3 -c \"print('bash_ok')\""})
    assert ok_b is True and "bash_ok" in out_b


def test_post_edit_syntax_diagnostics_and_workspace_isolation(tmp_path):
    outside = tmp_path / "outside_secret.py"
    outside.write_text("def broken(:\n", encoding="utf-8")

    ws = tmp_path / "ws_diag"
    ws.mkdir()
    (ws / "app.py").write_text("def f(x):\n    return x + 1\n", encoding="utf-8")

    # Ensure line scoping rejects outside-workspace diagnostic lines
    assert diagnostics._line_belongs_to_workspace_target(f"{outside}:1: SyntaxError", ws, ws / "app.py", "app.py") is False
    assert diagnostics._line_belongs_to_workspace_target("app.py:2: SyntaxError: bad", ws, ws / "app.py", "app.py") is True

    # Editing a Python file to introduce a SyntaxError surfaces diagnostic immediately in `edit` output
    ts = oc.OpenCodeToolset(ws)
    ok_edit, msg_edit = ts.execute(
        "edit",
        {
            "path": "app.py",
            "old_string": "    return x + 1",
            "new_string": "    return (x + ",
        },
    )
    assert ok_edit is True
    assert ("[lsp app.py]" in msg_edit or "[diagnostics app.py]" in msg_edit), msg_edit
    assert "line 2" in msg_edit
    assert ("SyntaxError" in msg_edit or "was not closed" in msg_edit or "[error]" in msg_edit), msg_edit

    # Also verify the fast CLI/stdlib fallback provider directly when LSP is unavailable
    ts_fast = oc.OpenCodeToolset(ws, diagnostic_providers=[diagnostics.WorkspaceFastCheckerProvider()])
    ok_fast, msg_fast = ts_fast.execute(
        "edit",
        {
            "path": "app.py",
            "old_string": "    return (x + ",
            "new_string": "    return [x + ",
        },
    )
    assert ok_fast is True
    assert "[diagnostics app.py]" in msg_fast
    assert "line 2" in msg_fast
    assert "SyntaxError" in msg_fast


def test_lean_system_prompt_only_injects_matching_lessons_and_native_hive_build(tmp_path, monkeypatch):
    repo_root = Path(__file__).resolve().parent.parent
    ws = tmp_path / "py_proj"
    _init_git(ws, {"calc.py": "def mul(a, b):\n    return 0\n"})

    # Lean prompt for Python repo must not inject unrelated CSS branding rules
    lean_py = oc.build_lean_coding_system_prompt(ws, goal="Fix mul in Python", magic_root=repo_root)
    assert "ACTION:" not in lean_py
    assert "branding.xml.bak" not in lean_py
    assert len(lean_py) < 2500

    # End-to-end Hive /build using native OpenAI tool_calls (`write`, `edit`, `finish_task`)
    class _NativeHiveBackend:
        info = ModelInfo(name="gemma4-26b-a4b", kind="local")

        def __init__(self):
            self.turn = 0

        async def generate(self, *a, **kw):
            raise AssertionError("Native Hive loop must call generate_with_tools")

        async def generate_with_tools(self, messages, tools, **_kw):
            self.turn += 1
            from magic_core.backends.base import GenerationResult
            if self.turn == 1:
                return GenerationResult(
                    model="gemma4-26b-a4b",
                    text="",
                    finish_reason="tool_calls",
                    tool_calls=[{
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "write", "arguments": json.dumps({
                            "path": ".magic/PLAN.md",
                            "content": "- [x] Read calc.py and test\n- [ ] Fix calc.mul\n",
                        })},
                    }],
                )
            if self.turn == 2:
                return GenerationResult(
                    model="gemma4-26b-a4b",
                    text="",
                    finish_reason="tool_calls",
                    tool_calls=[
                        {
                            "id": "call_2",
                            "type": "function",
                            "function": {"name": "edit", "arguments": json.dumps({
                                "path": "calc.py",
                                "old_string": "return 0",
                                "new_string": "return a * b",
                            })},
                        },
                        {
                            "id": "call_3",
                            "type": "function",
                            "function": {"name": "edit", "arguments": json.dumps({
                                "path": ".magic/PLAN.md",
                                "old_string": "- [ ] Fix calc.mul",
                                "new_string": "- [x] Fix calc.mul",
                            })},
                        },
                    ],
                )
            return GenerationResult(
                model="gemma4-26b-a4b",
                text="",
                finish_reason="tool_calls",
                tool_calls=[{
                    "id": "call_4",
                    "type": "function",
                    "function": {"name": "finish_task", "arguments": json.dumps({"summary": "Fixed calc.mul via native tools"})},
                }],
            )

    reg = ModelRegistry()
    reg.backends["gemma4-26b-a4b"] = _NativeHiveBackend()
    events: list[dict] = []
    with build_project.progress_scope(events.append):
        res = asyncio.run(
            gate.run_adversarial_build(
                router=Router(reg),
                magic_root=str(tmp_path / "magic_cfg"),
                target_root=str(ws),
                goal="Fix calc.mul",
                model_names=["gemma4-26b-a4b"],
                test_proposer=lambda g, s: {"test_acc.py": "import calc\ndef test_m():\n    assert calc.mul(3, 4) == 12\n"},
            )
        )

    assert res["applied"] is True
    assert res["released"] is True
    assert "return a * b" in (ws / "calc.py").read_text(encoding="utf-8")
    labels = [str(e.get("label") or "") for e in events]
    assert any(lb.startswith("PLAN_UPDATE:") for lb in labels)
    assert any(lb.startswith("FINISH_ACCEPTED:") for lb in labels)
    assert any(lb.startswith("PASS:") for lb in labels)


def test_magic_core_full_import_smoke_and_backend_exports():
    import importlib
    import pkgutil
    import magic_core
    import magic_core.backends as backends_pkg
    import magic_core.backends.base as backends_base

    for mod in (backends_base, backends_pkg):
        assert callable(getattr(mod, "parse_tool_call_arguments"))
        assert callable(getattr(mod, "normalize_tool_calls"))
        assert callable(getattr(mod, "sanitize_openai_messages"))

    imported = []
    for mod_info in pkgutil.walk_packages(magic_core.__path__, prefix="magic_core."):
        importlib.import_module(mod_info.name)
        imported.append(mod_info.name)
    assert "magic_core.hive_harness" in imported
    assert "magic_core.opencode_tools" in imported
    assert "magic_core.adversarial_gate" in imported

