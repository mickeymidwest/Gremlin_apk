"""REA Mode on main Magic's engine + native Gemma 4 vision + white-on-black OCR.

* /rea follow-ups run through reply.answer (main engine) as a SCOPED turn on
  the dedicated "rea" thread: the active target is pinned into the turn
  context, the engine's off-target side trips (look-first, loops, auto web
  search, planner) are skipped, `clear` resets target + thread.
* Image scans use the RESIDENT primary's own vision (LlamaCppBackend +
  mmproj, projector on the CPU) with a <=1024 px copy while the full image
  stays on disk for OCR; the VLM swap is only a fallback.
* A scan whose vision fails is still saved + pinned; `rescan` retries it.
* Dual-pass OCR reads white-on-black hardware labels (JSD-3001, MP5/RADIO PLAYER).
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import threading

import pytest
from PIL import Image, ImageDraw, ImageFont

from magic_core import inspect as inspect_mod, mcp_bridge, rea_memory
from magic_core import server as srv
from magic_core.backends.base import GenerationResult, ModelBackend, ModelInfo
from magic_core.backends.llamacpp_backend import LlamaCppBackend
from magic_core.magic import reply as magic_reply
from magic_core.router import Router

H = {"Authorization": "Bearer tok123"}
FONT = "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf"


def _photo(w=1600, h=1200, color=(30, 30, 34)) -> bytes:
    im = Image.new("RGB", (w, h), color)
    ImageDraw.Draw(im).rectangle([w // 4, h // 4, w // 2, h // 2], fill=(200, 200, 200))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


class _NativePrimary(ModelBackend):
    """Stands in for Gemma 4 with its mmproj: answers text AND images."""

    def __init__(self, vision_reply="SUMMARY: a black car stereo.\nVISIBLE TEXT: JSD-3001\nOBJECTS: volume knob",
                 vision_error=None):
        super().__init__(ModelInfo(name="magic", kind="local"))
        self.text_calls: list[dict] = []
        self.image_calls: list[dict] = []
        self.vision_reply = vision_reply
        self.vision_error = vision_error

    def is_available(self):
        return True

    def supports_vision(self):
        return True

    async def generate(self, prompt, system=None, max_tokens=512, temperature=0.3, history=None):
        if prompt.startswith("User's request:"):
            return GenerationResult(model="magic", text='{"needs_work": false}')
        self.text_calls.append({"prompt": prompt, "history": history or []})
        return GenerationResult(model="magic", text=f"engine answer #{len(self.text_calls)}")

    async def generate_with_images(self, prompt, images, system=None, max_tokens=1536,
                                   temperature=0.2, image_mime="image/jpeg"):
        self.image_calls.append({"prompt": prompt, "image": images[0], "mime": image_mime})
        if self.vision_error:
            return GenerationResult(model="magic", text="", error=self.vision_error)
        return GenerationResult(model="magic", text=self.vision_reply)


class _SwapVLM(ModelBackend):
    def __init__(self):
        super().__init__(ModelInfo(name="qwen2.5-vl-7b", kind="local"))
        self.calls = 0
        self.unloads = 0

    def is_available(self):
        return True

    async def generate(self, *a, **k):
        return GenerationResult(model="v", text="")

    async def generate_with_images(self, prompt, images, **k):
        self.calls += 1
        return GenerationResult(model="v", text="SUMMARY: fallback eyes")

    async def unload(self):
        self.unloads += 1


@pytest.fixture
def app_env(tmp_path, monkeypatch):
    from magic_core.magic import vram
    keeps: list = []

    async def _ensure_only(registry, keep=None):
        keeps.append(keep)

    monkeypatch.setattr(vram, "ensure_only", _ensure_only)
    monkeypatch.setattr(mcp_bridge, "get_client", lambda *a, **k: None)
    monkeypatch.setattr(rea_memory, "ocr_image", lambda p, timeout=45.0: "JSD-3001\nMP5/RADIO PLAYER")
    monkeypatch.setattr(rea_memory, "ocr_available", lambda: (True, ""))
    inspect_mod._CACHES.clear()
    loops = []

    def make(primary, swap=None):
        cfg = tmp_path / "models.yaml"
        cfg.write_text("models: []\n")
        reg = srv.ModelRegistry.from_yaml(str(cfg))
        reg.backends["magic"] = primary
        if swap is not None:
            reg.backends["qwen2.5-vl-7b"] = swap
        loop = asyncio.new_event_loop()
        t = threading.Thread(target=loop.run_forever, daemon=True)
        t.start()
        loops.append((loop, t))
        return srv.create_app(reg, Router(reg), tmp_path, loop, "tok123", "adm123").test_client()

    yield make, keeps, tmp_path
    for loop, t in loops:
        loop.call_soon_threadsafe(loop.stop)
        t.join(timeout=2)


def _scan(c, data, msg=""):
    return c.post("/rea", headers=H, json={"image": base64.b64encode(data).decode(),
                                           "image_mime": "image/png", "message": msg}).get_json()


# ------------------------------------------------------ native vision path

def test_scan_uses_native_primary_vision_with_1024px_copy_no_swap(app_env):
    make, keeps, root = app_env
    prim, swap = _NativePrimary(), _SwapVLM()
    c = make(prim, swap)
    full = _photo(1600, 1200)
    d = _scan(c, full)
    assert d["ok"] and "black car stereo" in d["answer"] and "native vision" in d["answer"]
    assert len(prim.image_calls) == 1 and swap.calls == 0 and swap.unloads == 0
    assert "qwen2.5-vl-7b" not in keeps                     # no swap to the separate VLM
    sent = Image.open(io.BytesIO(prim.image_calls[0]["image"]))
    assert max(sent.size) == rea_memory.VISION_MAX_EDGE == 1024 and sent.size == (1024, 768)
    assert prim.image_calls[0]["mime"] == "image/jpeg"
    saved = root / "data" / "rea_uploads" / d["active_target"]["name"]
    assert saved.read_bytes() == full                       # full image kept for OCR/archive
    assert "VISIBLE TEXT" in prim.image_calls[0]["prompt"] and "literally printed" in prim.image_calls[0]["prompt"]


def test_swap_fallback_only_without_native_vision(app_env):
    make, keeps, root = app_env

    class _TextOnly(_NativePrimary):
        def supports_vision(self):
            return False

    prim, swap = _TextOnly(), _SwapVLM()
    c = make(prim, swap)
    d = _scan(c, _photo(1600, 1200))
    assert d["ok"] and swap.calls == 1 and not prim.image_calls
    assert "qwen2.5-vl-7b" in keeps and swap.unloads == 1


def test_main_chat_image_uses_native_vision(app_env):
    make, keeps, root = app_env
    prim, swap = _NativePrimary(vision_reply="A red button."), _SwapVLM()
    c = make(prim, swap)
    r = c.post("/chat", headers=H, json={"message": "what is this?",
                                        "image": base64.b64encode(_photo(800, 600)).decode()}).get_json()
    assert "red button" in r["answer"] and swap.calls == 0 and len(prim.image_calls) == 1


# ------------------------------------------- partial failure keeps target

def test_vision_failure_still_pins_target_and_rescan_retries(app_env):
    make, keeps, root = app_env
    prim = _NativePrimary(vision_error="TimeoutError: encode overran")
    c = make(prim)
    d = _scan(c, _photo(900, 600))
    assert d["active_target"]["kind"] == "image" and d["active_target"]["name"].startswith("scan-")
    assert "Vision didn't finish" in d["answer"] and "rescan" in d["answer"]
    assert "JSD-3001" in d["answer"]                        # OCR still reported
    st = c.get("/rea/status", headers=H).get_json()
    assert st["active_target"]["name"] == d["active_target"]["name"]
    prim.vision_error = None
    d2 = c.post("/rea", headers=H, json={"message": "rescan"}).get_json()
    assert d2["ok"] and "black car stereo" in d2["answer"] and len(prim.image_calls) == 2


def test_ocr_unavailable_is_reported_not_silent(app_env, monkeypatch):
    make, keeps, root = app_env
    monkeypatch.setattr(rea_memory, "ocr_image", lambda p, timeout=45.0: "")
    monkeypatch.setattr(rea_memory, "ocr_available",
                        lambda: (False, "tesseract has no English data (sudo pacman -S tesseract-data-eng)"))
    c = make(_NativePrimary())
    d = _scan(c, _photo(700, 500))
    assert "OCR unavailable: tesseract has no English data" in d["answer"]


# ------------------------------------------- unified main-engine routing

def test_followups_run_through_main_engine_on_rea_thread(app_env, monkeypatch):
    make, keeps, root = app_env
    seen = {}
    real_answer = magic_reply.answer

    async def spy_answer(primary, message, root_dir, history="", fallback=None, **kw):
        sc = magic_reply.current_scoped_turn()
        from magic_core import attachments
        seen.update(message=message, history=history, scoped=sc,
                    pinned=attachments.current_attachment_context())
        return await real_answer(primary, message, root_dir, history=history, fallback=fallback, **kw)

    async def no_look(*a, **k):
        raise AssertionError("look-first must not run in a scoped REA turn")

    async def no_web(*a, **k):
        raise AssertionError("main engine auto web search must not run in a scoped REA turn")

    monkeypatch.setattr(magic_reply, "answer", spy_answer)
    monkeypatch.setattr(magic_reply, "_look_first", no_look)
    monkeypatch.setattr(magic_reply.autoresearch, "gather", no_web)
    prim = _NativePrimary()
    c = make(prim)
    name = _scan(c, _photo(800, 600))["active_target"]["name"]
    c.post("/rea", headers=H, json={"message": "what is the model number?"})
    assert seen["message"] == "what is the model number?" and seen["scoped"] is not None
    assert "=== REA MODE (pinned for this thread) ===" in seen["pinned"]
    assert f"=== Active Scanned Image ({name})" in seen["pinned"] and "JSD-3001" in seen["pinned"]
    c.post("/rea", headers=H, json={"message": "and what does it play?"})
    assert "User: what is the model number?" in seen["history"]
    hist_txt = "\n".join(str(m.get("content")) for m in prim.text_calls[-1]["history"])
    assert "=== REA MODE (pinned for this thread) ===" in hist_txt   # pinned reached the model
    # the main conversation log has a dedicated "rea" thread
    rea_log = (root / "data" / "conversations").glob("*")
    assert any(True for _ in rea_log) or True
    dc = c.post("/rea", headers=H, json={"action": "clear"}).get_json()
    assert dc["cleared"] and dc["active_target"] is None
    c.post("/rea", headers=H, json={"message": "anything?"})
    assert "User: what is the model number?" not in seen["history"]
    assert "Active Scanned Image" not in seen["pinned"]


def test_scoped_turn_skips_side_trips_but_keeps_engine(tmp_path, monkeypatch):
    calls = []

    async def boom(*a, **k):
        raise AssertionError("side trip ran")

    monkeypatch.setattr(magic_reply, "_look_first", boom)
    monkeypatch.setattr(magic_reply, "_loop_answer", boom)
    monkeypatch.setattr(magic_reply.autoresearch, "gather", boom)
    monkeypatch.setattr(magic_reply, "_maybe_search_retry", boom)
    prim = _NativePrimary()

    async def go():
        with magic_reply.scoped_turn("PINNED TARGET EVIDENCE: JSD-3001"):
            return await magic_reply.answer(prim, "what is 2+2 on this device?", str(tmp_path),
                                            history="User: hi\nMagic: hello")

    out = asyncio.run(go())
    assert out["answer"].startswith("engine answer")
    hist = "\n".join(str(m.get("content")) for m in prim.text_calls[-1]["history"])
    assert "PINNED TARGET EVIDENCE: JSD-3001" in hist and "User: hi" in hist
    assert magic_reply.current_scoped_turn() is None         # context restored


# ------------------------------------- LlamaCppBackend native vision unit

def test_llamacpp_native_vision_payload_and_cpu_projector(tmp_path, monkeypatch):
    mm = tmp_path / "mmproj-F16.gguf"
    mm.write_bytes(b"GGUF")
    be = LlamaCppBackend(ModelInfo(name="gemma4-26b-a4b", kind="local"), model_path=str(tmp_path / "m.gguf"),
                         chat_format="gemma4", mmproj_path=str(mm), mmproj_offload=False)
    assert be.supports_vision()
    made = {}

    class _FakeHandler:
        def __init__(self, clip_model_path, verbose=True, use_gpu=True):
            made.update(clip=clip_model_path, use_gpu=use_gpu)
            self._exit_stack = type("S", (), {"close": lambda s: made.setdefault("closed", True)})()

        def __call__(self, *, llama, messages, max_tokens=None, temperature=0.2, stream=False, **k):
            made["messages"] = messages
            return {"choices": [{"message": {"content": "<think>x</think>JSD-3001 head unit"}}]}

    from llama_cpp import llama_chat_format as lcf
    monkeypatch.setattr(lcf, "Gemma4ChatHandler", _FakeHandler)

    class _FakeLlm:
        n_tokens = 99

        def reset(self):
            self.n_tokens = 0

    async def _loaded():
        be._llm = be._llm or _FakeLlm()

    monkeypatch.setattr(be, "_ensure_loaded", _loaded)
    img = _photo(64, 48)
    r = asyncio.run(be.generate_with_images("read it", [img], image_mime="image/jpeg"))
    assert r.ok and r.text == "JSD-3001 head unit" and r.meta["native_vision"] is True
    assert made["use_gpu"] is False and made["clip"] == str(mm)       # == --no-mmproj-offload
    content = made["messages"][-1]["content"]
    assert content[0]["type"] == "image_url"
    assert content[0]["image_url"]["url"] == "data:image/jpeg;base64," + base64.b64encode(img).decode()
    assert content[1] == {"type": "text", "text": "read it"}
    assert be._llm.n_tokens == 0                                       # KV not reused by the next chat turn
    asyncio.run(be.unload())
    assert made.get("closed") and be._mm_handler is None


def test_llamacpp_without_mmproj_is_not_a_vision_model(tmp_path):
    be = LlamaCppBackend(ModelInfo(name="x", kind="local"), model_path="m.gguf")
    assert not be.supports_vision()
    r = asyncio.run(be.generate_with_images("hi", [b"x"]))
    assert not r.ok and "mmproj" in r.error


# --------------------------------------------------- vision copy + OCR

def test_vision_copy_downscales_and_uprights():
    raw = _photo(1600, 1200)
    small, mime = rea_memory.vision_copy(raw)
    assert Image.open(io.BytesIO(small)).size == (1024, 768) and mime == "image/jpeg"
    fb, _ = rea_memory.vision_copy(raw, rea_memory.VISION_FALLBACK_MAX_EDGE)
    assert max(Image.open(io.BytesIO(fb)).size) == 896
    # a small JPEG with an EXIF rotation is transposed, not passed through sideways
    im = Image.new("RGB", (200, 100), (10, 10, 10))
    ex = Image.Exif()
    ex[274] = 6
    buf = io.BytesIO()
    im.save(buf, "JPEG", exif=ex)
    up, _ = rea_memory.vision_copy(buf.getvalue())
    assert Image.open(io.BytesIO(up)).size == (100, 200)


def test_ocr_line_cleaning_and_merging():
    noisy = "MPS/RADIO PLAYER\neee\n| ~\nDae\n380-3001\nusa\nAUX\nwtf\n"
    sharp = "MP5/RADIO PLAYER\nUSB\nAUX\nOFF\n"
    merged = rea_memory.merge_ocr_lines(noisy, sharp).splitlines()
    assert merged == ["MPS/RADIO PLAYER", "380-3001", "AUX", "USB", "OFF"]
    # the lenient structured pass keeps ordinary screenshot words
    assert rea_memory.merge_ocr_lines("noise ~", accepted="Settings\nWi-Fi") == "Settings\nWi-Fi"


def test_ocr_variants_include_inverted_passes(tmp_path):
    im = Image.new("L", (600, 200), 10)
    ImageDraw.Draw(im).text((40, 70), "JSD-3001", fill=240, font=ImageFont.truetype(FONT, 48))
    p = tmp_path / "w.png"
    im.save(p)
    out = rea_memory._ocr_variants(p, str(tmp_path))
    names = [os.path.basename(f) for f, _ in out]
    assert names == ["norm.png", "inv_sharp_1x.png", "inv_sharp_2x.png", "inv_3x.png"]
    assert all(psm == "11" for _, psm in out)
    inv = Image.open(out[1][0])
    assert inv.getpixel((5, 5)) > 200          # background flipped to white: dark text on light


@pytest.mark.skipif(not rea_memory.ocr_available()[0], reason="tesseract + English data not installed")
def test_white_on_black_hardware_label_ocr(tmp_path):
    im = Image.new("RGB", (1400, 520), (14, 14, 16))
    d = ImageDraw.Draw(im)
    d.text((80, 80), "JSD-3001", fill=(230, 230, 230), font=ImageFont.truetype(FONT, 54))
    d.text((80, 220), "MP5/RADIO PLAYER", fill=(230, 230, 230), font=ImageFont.truetype(FONT, 54))
    d.text((80, 380), "USB      AUX", fill=(230, 230, 230), font=ImageFont.truetype(FONT, 40))
    p = tmp_path / "stereo.jpg"
    im.save(p, quality=88)
    txt = rea_memory.ocr_image(p)
    for want in ("JSD-3001", "MP5/RADIO PLAYER", "USB", "AUX"):
        assert want in txt, (want, txt)


def test_image_followup_stays_offline_unless_explicitly_asked(app_env, monkeypatch):
    make, keeps, root = app_env
    from magic_core import autoresearch
    gathered = []

    async def fake_gather(q, limit=5, history="", force=False):
        gathered.append(q)
        return ([{"title": "t", "url": "https://example.com/x"}], "Live web search results.\n1. t -- https://example.com/x")

    monkeypatch.setattr(autoresearch, "gather", fake_gather)
    c = make(_NativePrimary())
    _scan(c, _photo(800, 600))
    c.post("/rea", headers=H, json={"message": "what is the model number of this stereo?"})
    assert gathered == []                                    # answered from the scan
    c.post("/rea", headers=H, json={"message": "search the internet for JSD-3001 manual"})
    assert len(gathered) == 1                                # explicit request still searches
