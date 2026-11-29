"""REA Mode memory + grounding: sha256 disk cache, sticky active target (files
AND scanned images) with its own persisted Q&A thread, budgeted follow-up
prompts, visual re-query of the saved image, compact evidence slicing, and
per-tool read-only classification. Fully offline (fake models, fake OCR)."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import struct
import threading
import time
import zlib

import pytest

from magic_core import inspect as inspect_mod, intent as intent_mod, mcp_bridge, rea_memory, rea_resources
from magic_core import server as srv, tools as tools_mod
from magic_core.backends.base import GenerationResult, ModelBackend, ModelInfo
from magic_core.router import Router

H = {"Authorization": "Bearer tok123"}


def _png(seed: int) -> bytes:
    """A real (tiny) PNG whose bytes differ per seed."""
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    raw = b"".join(b"\x00" + bytes([(seed * 37 + x) % 256 for x in range(3 * 4)]) for _ in range(4))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 4, 4, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class _Chat(ModelBackend):
    def __init__(self):
        super().__init__(ModelInfo(name="magic", kind="local"))
        # REA answers come from main Magic's engine: the pinned target + thread
        # arrive as prior messages (history), the question as the prompt. Only
        # ANSWER calls are recorded here, as "<history>\n\n<prompt>"; the
        # engine's own review calls go to self.reviews.
        self.prompts: list[tuple[str, str]] = []
        self.reviews: list[str] = []

    def is_available(self):
        return True

    async def generate(self, prompt, system=None, max_tokens=512, temperature=0.3, history=None):
        if prompt.startswith("User's request:"):
            self.reviews.append(prompt)
            return GenerationResult(model="magic", text='{"needs_work": false}')
        hist = "\n\n".join(str(m.get("content", "")) for m in (history or []) if isinstance(m, dict))
        self.prompts.append((hist + "\n\n" + prompt, system or ""))
        return GenerationResult(model="magic", text=f"grounded answer #{len(self.prompts)}")


class _Vision(ModelBackend):
    def __init__(self, replies):
        super().__init__(ModelInfo(name="qwen2.5-vl-7b", kind="local"))
        self.replies = list(replies)
        self.calls: list[tuple[str, int]] = []
        self.images: list[bytes] = []

    def is_available(self):
        return True

    async def generate(self, prompt, system=None, max_tokens=512, temperature=0.3, history=None):
        return GenerationResult(model="v", text="")

    async def generate_with_images(self, prompt, images, image_mime="image/jpeg", max_tokens=1536, temperature=0.2):
        self.calls.append((prompt, len(images[0])))
        self.images.append(images[0])
        return GenerationResult(model="v", text=self.replies.pop(0) if self.replies else "nothing more visible")

    async def unload(self):
        return None


OCR = {}


@pytest.fixture
def env(tmp_path, monkeypatch):
    from magic_core.magic import vram

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(vram, "ensure_only", _noop)
    monkeypatch.setattr(mcp_bridge, "get_client", lambda *a, **k: None)
    monkeypatch.setattr(rea_memory, "ocr_image", lambda p, timeout=45.0: OCR.get(os.path.basename(str(p))[:17], OCR.get("*", "")))
    OCR.clear()
    inspect_mod._CACHES.clear()
    chat = _Chat()
    vis = _Vision([
        "SUMMARY: A router status screen showing a firmware error.\n"
        "VISIBLE TEXT: ERROR E42\nFIRMWARE v3.1.7\n"
        "CODES & IDS: E42, https://update.example.com/fw\n"
        "OBJECTS: an LCD panel with a status light",
        "The LED on the left is solid amber.",
        "SUMMARY: A PCB close-up with an ESP32 module.\nVISIBLE TEXT: ESP32-WROOM-32E\n"
        "CODES & IDS: ESP32-WROOM-32E\nOBJECTS: module top-right",
    ])
    apps = []

    def make(with_vision=True):
        cfg = tmp_path / "models.yaml"
        cfg.write_text("models: []\n")
        reg = srv.ModelRegistry.from_yaml(str(cfg))
        reg.backends["magic"] = chat
        if with_vision:
            reg.backends["qwen2.5-vl-7b"] = vis
        loop = asyncio.new_event_loop()
        t = threading.Thread(target=loop.run_forever, daemon=True)
        t.start()
        apps.append((loop, t))
        return srv.create_app(reg, Router(reg), tmp_path, loop, "tok123", "adm123").test_client()

    yield make, chat, vis, tmp_path
    for loop, t in apps:
        loop.call_soon_threadsafe(loop.stop)
        t.join(timeout=2)


def _scan(client, data: bytes, message: str = ""):
    return client.post("/rea", headers=H, json={"image": base64.b64encode(data).decode(), "image_mime": "image/png",
                                                "message": message}).get_json()


def _ask(client, q):
    return client.post("/rea", headers=H, json={"message": q}).get_json()


# ------------------------------------------------ image scan -> follow-ups

def test_image_scan_followups_stay_anchored_and_keep_thread(env):
    make, chat, vis, root = env
    OCR["*"] = "ERROR E42\nFIRMWARE v3.1.7\nhttps://update.example.com/fw"
    c = make()
    d = _scan(c, _png(1))
    assert d["ok"] and "router status screen" in d["answer"]
    assert d["active_target"]["kind"] == "image" and d["active_target"]["has_vision"]
    assert len(vis.calls) == 1

    d1 = _ask(c, "what is the error code?")
    assert d1["ok"] and d1["answer"].startswith("grounded answer")
    prompt, system = chat.prompts[-1]
    assert "=== Active Scanned Image (scan-" in prompt
    assert "FIRMWARE v3.1.7" in prompt and "router status screen" in prompt
    assert "--- OCR text (verbatim) ---" in prompt
    # grounding rules are pinned into the rea thread's turn context
    assert "=== REA MODE (pinned for this thread) ===" in prompt
    assert "SCANNED IMAGE" in prompt and "never guess" in prompt and "ACTIVE TARGET" in prompt
    assert len(vis.calls) == 1   # answered from stored evidence, no re-look

    _ask(c, "which URL does the update come from?")
    prompt2, _ = chat.prompts[-1]
    assert "Earlier in this REA thread (same target" in prompt2
    assert "User: what is the error code?" in prompt2 and "grounded answer #1" in prompt2
    assert prompt2.rstrip().endswith("which URL does the update come from?")

    # a visual detail the scan didn't cover -> re-look at the SAVED image
    d3 = _ask(c, "what colour is the LED on the left?")
    assert "solid amber" in d3["answer"] and "Looked again" in d3["answer"]
    assert len(vis.calls) == 2 and "Follow-up: what colour is the LED on the left?" in vis.calls[-1][0]
    # the SAVED scan was re-passed -- as the downscaled vision copy (JPEG), same picture
    from PIL import Image as _Im
    import io as _io
    sent = _Im.open(_io.BytesIO(vis.images[-1]))
    assert sent.size == (4, 4) and sent.format == "JPEG"
    _ask(c, "so is the device healthy?")
    prompt4, _ = chat.prompts[-1]
    assert "Later close looks at the saved image" in prompt4 and "solid amber" in prompt4

    # new scan -> clean thread on the new target
    OCR["*"] = "ESP32-WROOM-32E"
    d5 = _scan(c, _png(2))
    assert d5["active_target"]["name"] != d["active_target"]["name"]
    assert d5["active_target"]["turns"] == 0
    _ask(c, "what module is this?")
    prompt5, _ = chat.prompts[-1]
    assert "ESP32-WROOM-32E" in prompt5
    assert "error code" not in prompt5 and "FIRMWARE" not in prompt5

    # switching back restores the old scan's thread from the cache
    c.post("/rea", headers=H, json={"action": "select_target", "target": d["active_target"]["name"]})
    _ask(c, "remind me of the firmware version")
    prompt6, _ = chat.prompts[-1]
    assert "FIRMWARE v3.1.7" in prompt6 and "User: what is the error code?" in prompt6

    # explicit clear drops the active target and does not auto-pick an old upload
    dc = c.post("/rea", headers=H, json={"action": "clear"}).get_json()
    assert dc["cleared"] and dc["active_target"] is None
    assert c.get("/rea/status", headers=H).get_json()["active_target"] is None


def test_rescanning_same_image_hits_cache(env):
    make, chat, vis, root = env
    OCR["*"] = "SERIAL 12345"
    c = make()
    _scan(c, _png(3))
    _scan(c, _png(3))
    assert len(vis.calls) == 1          # vision result cached by sha256
    files = [p.name for p in (root / "data" / "rea_uploads").iterdir()]
    assert len(files) == 1 and files[0].startswith("scan-")


def test_image_via_generic_file_upload_is_a_scan(env):
    make, chat, vis, root = env
    OCR["*"] = "HELLO"
    c = make()
    d = c.post("/rea", headers=H, json={"file_b64": base64.b64encode(_png(4)).decode(),
                                       "filename": "photo.png"}).get_json()
    assert d["ok"] and d["active_target"]["kind"] == "image" and len(vis.calls) == 1


def test_image_without_vision_model_uses_ocr_and_admits_limits(env):
    make, chat, vis, root = env
    OCR["*"] = "PART NO 7781-A"
    c = make(with_vision=False)
    d = _scan(c, _png(5))
    assert d["ok"] and "OCR only" in d["answer"] and "PART NO 7781-A" in d["answer"]
    assert d["active_target"]["kind"] == "image" and not vis.calls
    _ask(c, "what colour is the sticker on the left?")   # visual, but no vision head
    prompt, system = chat.prompts[-1]
    assert "PART NO 7781-A" in prompt
    assert "not visible/legible in the scan" in prompt and "never guess" in prompt
    assert not vis.calls


# ----------------------------------------------- persistence across restart

def test_active_target_and_thread_survive_restart(env):
    make, chat, vis, root = env
    OCR["*"] = "ERROR E42\nFIRMWARE v3.1.7"
    c1 = make()
    name = _scan(c1, _png(6))["active_target"]["name"]
    _ask(c1, "what is the error code?")
    sess_file = root / "data" / "magic" / "rea" / "session.json"
    assert sess_file.is_file()

    c2 = make()   # "restarted" magic.service: brand-new app + session object
    st = c2.get("/rea/status", headers=H).get_json()
    assert st["active_target"]["name"] == name and st["active_target"]["turns"] == 1
    _ask(c2, "and the firmware?")
    prompt, _ = chat.prompts[-1]
    assert "User: what is the error code?" in prompt and "FIRMWARE v3.1.7" in prompt


def test_file_target_thread_recorded_and_budgeted(env):
    make, chat, vis, root = env
    up = root / "data" / "rea_uploads"
    up.mkdir(parents=True, exist_ok=True)
    (up / "demo.apk").write_bytes(b"PK\x03\x04" + os.urandom(64))
    c = make()
    import magic_core.inspect as I
    orig = I.inspect_any
    I.inspect_any = lambda *a, **k: "Package: com.example.demo\n" + ("perm " * 4000)
    try:
        c.post("/rea", headers=H, json={"action": "select_target", "target": "demo.apk"})
        for i in range(9):
            _ask(c, f"question {i} about the manifest " + "x" * 600)
    finally:
        I.inspect_any = orig
    prompt, system = chat.prompts[-1]
    assert "=== REA Report for Active Target (demo.apk) ===" in prompt
    assert "ACTIVE TARGET is demo.apk" in prompt
    # only the last turns, each clipped; whole prompt well inside 16k tokens
    # asked at question 8: the six earlier turns 2..7 are sent, 0..1 are not
    assert "question 1 about" not in prompt and "question 2 about" in prompt and "question 7 about" in prompt
    assert len(prompt) < 26000
    sess = json.loads((root / "data" / "magic" / "rea" / "session.json").read_text())
    assert len(sess["history"]) == 9 and sess["history"][0]["target_id"] == sess["active"]["target_id"]


# ----------------------------------------------------- unit: memory/cache

def test_cache_persists_and_evicts_lru(tmp_path):
    c = rea_memory.ReaCache(tmp_path, max_bytes=10_000, max_entries=1000)
    c.set("a" * 64, "op", "x" * 3000)
    time.sleep(0.02)
    c.set("b" * 64, "op", "y" * 3000)
    time.sleep(0.02)
    assert rea_memory.ReaCache(tmp_path).get("a" * 64, "op") == "x" * 3000   # persistent + refreshes LRU
    time.sleep(0.02)
    c.set("c" * 64, "op", "z" * 3000)
    c.set("d" * 64, "op", "w" * 3000)
    c.prune()
    assert c.get("b" * 64, "op") is None       # least recently used went first
    assert c.get("a" * 64, "op") == "x" * 3000
    assert c.get("a" * 64, "op", {"other": 1}) is None   # args are part of the key


def test_strings_and_tool_results_cached_by_sha(tmp_path, monkeypatch):
    f = tmp_path / "bin.elf"
    f.write_bytes(b"\x7fELF" + b"\x00" * 60 + b"https://evil.example.com/x " * 3)
    inspect_mod._CACHES.clear()
    calls = []
    real = inspect_mod._notable_strings
    monkeypatch.setattr(inspect_mod, "_notable_strings", lambda b: calls.append(1) or real(b))
    a = inspect_mod.extract_target_strings(str(f), project_root=str(tmp_path))
    inspect_mod._CACHES.clear()   # fresh process
    b = inspect_mod.extract_target_strings(str(f), project_root=str(tmp_path))
    assert a == b and "evil.example.com" in a and len(calls) == 1

    seen = []
    monkeypatch.setattr(mcp_bridge, "get_client", lambda *a, **k: object())
    monkeypatch.setattr(mcp_bridge, "call_tool", lambda s, t, args, root=None: seen.append(t) or
                        {"text": json.dumps({"normalized_result": {"pie": True}}), "is_error": False})
    r1 = inspect_mod.inspect_via_rea(str(f), tool="inspect_binary_hardening", project_root=str(tmp_path))
    r2 = inspect_mod.inspect_via_rea(str(f), tool="inspect_binary_hardening", project_root=str(tmp_path))
    assert r1 == r2 and seen == ["inspect_binary_hardening"]
    inspect_mod.inspect_via_rea(str(f), tool="gdb_console", project_root=str(tmp_path))
    inspect_mod.inspect_via_rea(str(f), tool="gdb_console", project_root=str(tmp_path))
    assert seen.count("gdb_console") == 2      # dynamic tools are never cached


def test_vision_prompt_forbids_invented_icon_labels():
    p = rea_memory.VISION_SCAN_PROMPT
    vt = p[p.index("VISIBLE TEXT:"):p.index("CODES & IDS:")]
    assert "literally printed" in vt and "textless icon" in vt
    ob = p[p.index("OBJECTS:"):]
    assert "microphone" in ob and "ports" in ob and "LEDs" in ob


def test_sniff_image_and_vision_parsing():
    import tempfile
    with tempfile.NamedTemporaryFile(suffix="", delete=False) as fh:
        fh.write(_png(9))
    try:
        assert inspect_mod.sniff_artifact_kind(__import__("pathlib").Path(fh.name)) == "image"
    finally:
        os.unlink(fh.name)
    parsed = rea_memory.parse_vision_scan("**SUMMARY:** a board\nVISIBLE TEXT: ABC-123\nCODES & IDS: ABC-123\nOBJECTS: chip")
    assert parsed["summary"] == "a board" and parsed["visible_text"] == "ABC-123" and parsed["objects"] == "chip"
    assert rea_memory.parse_vision_scan("just prose")["summary"] == "just prose"
    assert rea_memory.needs_visual_requery("what colour is the cable on the right?", "a board with text")
    assert not rea_memory.needs_visual_requery("what is the error code?", "ERROR E42")
    assert not rea_memory.needs_visual_requery("what does the label say?", "the label says WARNING high voltage label")


# ----------------------------------------------------- evidence slicing

def test_compact_slicing_never_cuts_mid_field():
    norm = {
        "notes": "n" * 9000,
        "permissions": [f"android.permission.P{i}" for i in range(300)],
        "exported_components": [{"name": f"com.x.Act{i}", "exported": True, "intent_filters": ["a" * 50]}
                                for i in range(80)],
        "endpoints": ["https://api.example.com/v1/" + "q" * 20],
        "imports": {f"lib{i}.so": [f"sym{j}" for j in range(40)] for i in range(30)},
        "hardening": {"pie": True, "nx": True, "relro": "full", "canary": False},
    }
    raw = json.dumps({"evidence_id": "ev1", "operation": "inspect_android_package",
                      "subject": {"name": "a.apk", "digest": {"sha256": "ab" * 32}},
                      "provider": {"name": "rea", "version": "6.9.0"}, "normalized_result": norm}, indent=2)
    out = inspect_mod._format_rea_result("inspect_android_package", raw, budget=3000)
    body = out.split("\n", 3)[3]
    obj = json.loads(body)              # valid JSON: nothing was cut through
    assert len(body) <= 3000
    keys = list(obj)
    assert keys.index("permissions") < keys.index("notes") if "notes" in keys else True
    for k in ("permissions", "exported_components", "endpoints", "hardening"):
        assert k in obj, k
    assert obj["hardening"] == norm["hardening"]
    assert any(isinstance(x, str) and x.startswith("...+") for x in obj["permissions"])
    assert "  " not in body             # compact, not pretty-printed
    assert "[REA MCP · inspect_android_package · ev1]" in out


def test_followup_prompt_budget_with_huge_ocr():
    import tempfile
    d = tempfile.mkdtemp()
    s = rea_memory.ReaSession(d)
    img = os.path.join(d, "x.png")
    with open(img, "wb") as fh:
        fh.write(_png(7))
    s.set_target(img, kind="image", ocr_text="LINE\n" * 20000, vision_summary="s" * 5000)
    for i in range(30):
        s.record_turn(f"q{i} " + "w" * 900, "a" * 3000)
    p = rea_memory.build_followup_prompt(s, "final?", ["E" * 50000])
    assert len(p) < 26000 and p.rstrip().endswith("final?")
    assert "q29" in p and "q20" not in p


# ------------------------------------------------ read-only classification

def test_read_only_hint_and_static_tools_skip_confirmation(tmp_path, monkeypatch):
    tools = [
        {"name": "guided_workflows", "annotations": {"readOnlyHint": True}},
        {"name": "inspect_binary_hardening", "annotations": {"readOnlyHint": False, "destructiveHint": False}},
        {"name": "inspect_android_package", "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True}},
        {"name": "list_adb_devices", "annotations": {"readOnlyHint": False, "destructiveHint": False}},
        {"name": "set_comment", "annotations": {"readOnlyHint": False, "destructiveHint": True}},
        {"name": "gdb_console", "annotations": {"readOnlyHint": True}},     # dynamic wins over any hint
        {"name": "inspect_something_unannotated"},
    ]
    for t in tools:
        t.setdefault("inputSchema", {"type": "object", "properties": {"path": {"type": "string"}}})
        t.setdefault("description", "x")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "mcp_servers.json").write_text(json.dumps([{"name": "rea", "command": "node", "args": ["rea.mjs"]}]))

    class _Fake:
        def __init__(self, *a, **k):
            self.alive = True
            self.timeout = 20.0

        def start(self):
            return True

        def list_tools(self):
            return tools

        def stop(self):
            pass

    reg = tools_mod.ToolRegistry()
    monkeypatch.setattr(mcp_bridge, "MCPClient", _Fake)
    monkeypatch.setattr(mcp_bridge, "_CLIENTS", {})
    monkeypatch.setattr(mcp_bridge, "_SPECS", {})
    monkeypatch.setattr(rea_resources, "checkpoint_dir", lambda root: tmp_path / "ck")
    mcp_bridge.register_all(str(tmp_path), registry=reg)
    ro = {t.name.removeprefix("mcp_rea_"): not t.destructive for t in reg.all()}
    assert ro == {"guided_workflows": True, "inspect_binary_hardening": True, "inspect_android_package": True,
                  "list_adb_devices": False, "set_comment": False, "gdb_console": False,
                  "inspect_something_unannotated": False}
    monkeypatch.setattr(tools_mod, "REGISTRY", reg)
    static = intent_mod._finalize(intent_mod.Intent(action="mcp_rea_inspect_binary_hardening",
                                                    args={"path": "/bin/ls"}), "check /bin/ls hardening")
    assert static.needs_confirmation is False
    dyn = intent_mod._finalize(intent_mod.Intent(action="mcp_rea_gdb_console", args={"path": "/bin/ls"}),
                               "debug /bin/ls")
    assert dyn.needs_confirmation is True and "gdb_console" in dyn.confirmation_prompt
    assert "[MCP:rea:SANDBOXED]" in reg.get("mcp_rea_gdb_console").description


def test_launch_env_wires_rizin_tshark_binwalk(tmp_path, monkeypatch):
    monkeypatch.setattr(rea_resources.shutil, "which",
                        lambda exe, path=None: {"rizin": "/usr/bin/rizin", "tshark": "/usr/bin/tshark"}.get(exe))
    env = rea_resources.launch_env(tmp_path, {"name": "rea", "env": {"REA_TSHARK_COMMAND": "/opt/tshark"}},
                                   total=31 * 1024 ** 3, available=20 * 1024 ** 3)
    assert env["REA_RIZIN_COMMAND"].endswith("rizin")
    assert env["REA_TSHARK_COMMAND"] == "/opt/tshark"       # explicit spec wins
    assert "REA_BINWALK_COMMAND" not in env                  # not installed -> not set
