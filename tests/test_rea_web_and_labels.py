"""REA scanned-object web grounding + visual part labeling.

* "how does it work" on a scanned THE TRAVEL FILTER / Fernway searches the web
  with a query built from the PRINTED text -- not the vision guess "water
  filter" -- and verified results override that guess; pure visual questions
  ("what colour is it", "read the label") stay local.
* "label the parts" / "where is the battery connector?" -> Gemma 0-1000
  [y1, x1, y2, x2] JSON -> boxes drawn on the scan -> image + legend.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import threading

import pytest
from PIL import Image, ImageDraw

from magic_core import autoresearch, inspect as inspect_mod, mcp_bridge, rea_label, rea_memory
from magic_core import server as srv
from magic_core.backends.base import GenerationResult, ModelBackend, ModelInfo
from magic_core.router import Router

H = {"Authorization": "Bearer tok123"}

FILTER_SCAN = ("SUMMARY: A portable water filter bottle, probably for camping.\n"
               "VISIBLE TEXT: THE TRAVEL FILTER\nFernway\n"
               "CODES & IDS: none\nOBJECTS: grey cylinder with a twist cap")


def _photo(w=1200, h=900) -> bytes:
    im = Image.new("RGB", (w, h), (40, 40, 44))
    ImageDraw.Draw(im).rectangle([100, 100, 500, 400], fill=(180, 180, 180))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


class _Gemma(ModelBackend):
    def __init__(self, vision_replies):
        super().__init__(ModelInfo(name="magic", kind="local"))
        self.vision_replies = list(vision_replies)
        self.text_calls: list[dict] = []
        self.vision_prompts: list[str] = []

    def is_available(self):
        return True

    def supports_vision(self):
        return True

    async def generate(self, prompt, system=None, max_tokens=512, temperature=0.3, history=None):
        if prompt.startswith("User's request:"):
            return GenerationResult(model="magic", text='{"needs_work": false}')
        self.text_calls.append({"prompt": prompt, "history": history or []})
        return GenerationResult(model="magic", text="It uses a hollow-fibre membrane (per fernway.com).")

    async def generate_with_images(self, prompt, images, **k):
        self.vision_prompts.append(prompt)
        return GenerationResult(model="magic", text=self.vision_replies.pop(0) if self.vision_replies else "[]")


@pytest.fixture
def env(tmp_path, monkeypatch):
    from magic_core.magic import vram

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(vram, "ensure_only", _noop)
    monkeypatch.setattr(mcp_bridge, "get_client", lambda *a, **k: None)
    monkeypatch.setattr(rea_memory, "ocr_image", lambda p, timeout=45.0: "THE TRAVEL FILTER\nFernway")
    monkeypatch.setattr(rea_memory, "ocr_available", lambda: (True, ""))
    inspect_mod._CACHES.clear()
    queries: list[str] = []

    async def fake_gather(q, limit=5, history="", force=False):
        queries.append(q)
        return ([{"title": "Fernway Travel Filter", "url": "https://fernway.example.com/filter"}],
                "Live web search results.\n1. Fernway Travel Filter -- https://fernway.example.com/filter\n"
                "   A 0.1 micron hollow-fibre membrane filter that removes bacteria and protozoa.")

    monkeypatch.setattr(autoresearch, "gather", fake_gather)
    loops = []

    def make(gemma):
        cfg = tmp_path / "models.yaml"
        cfg.write_text("models: []\n")
        reg = srv.ModelRegistry.from_yaml(str(cfg))
        reg.backends["magic"] = gemma
        loop = asyncio.new_event_loop()
        t = threading.Thread(target=loop.run_forever, daemon=True)
        t.start()
        loops.append((loop, t))
        return srv.create_app(reg, Router(reg), tmp_path, loop, "tok123", "adm123").test_client()

    yield make, queries, tmp_path
    for loop, t in loops:
        loop.call_soon_threadsafe(loop.stop)
        t.join(timeout=2)


def _scan(c, data=None):
    return c.post("/rea", headers=H, json={"image": base64.b64encode(data or _photo()).decode(),
                                           "image_mime": "image/png"}).get_json()


def _ask(c, q):
    return c.post("/rea", headers=H, json={"message": q}).get_json()


# --------------------------------------------------- smart web grounding

def test_how_does_it_work_searches_printed_name_not_vision_guess(env):
    make, queries, root = env
    g = _Gemma([FILTER_SCAN])
    c = make(g)
    assert "water filter" in _scan(c)["answer"]          # the initial (speculative) guess
    d = _ask(c, "how does it work")
    assert len(queries) == 1
    q = queries[0]
    assert "THE TRAVEL FILTER" in q and "Fernway" in q and "how it works" in q
    assert "water" not in q.lower()                       # never the vision model's guess
    hist = "\n".join(str(m.get("content")) for m in g.text_calls[-1]["history"]) + g.text_calls[-1]["prompt"]
    assert "hollow-fibre membrane" in hist                # verified evidence reached the engine
    assert "OVERRIDE any speculative category guess" in hist
    assert d.get("web") and d["web"][0]["url"].startswith("https://fernway")


@pytest.mark.parametrize("q", ["what colour is it?", "read the label", "what ports do you see?"])
def test_pure_visual_questions_stay_local(env, q):
    make, queries, root = env
    c = make(_Gemma([FILTER_SCAN, "It is grey."]))
    _scan(c)
    _ask(c, q)
    assert queries == []


def test_user_named_product_drives_query():
    a = {"visible_text": "", "codes": [], "ocr_text": ""}
    q = rea_memory.image_web_query(a, "how do I open my Pixel 5 to replace the battery?")
    assert q.startswith("Pixel 5") and ("teardown" in q or "repair" in q)
    assert rea_memory.image_web_query(a, "how does it work") == ""   # nothing verifiable names it
    assert rea_memory.image_needs_web("what is this?") and rea_memory.image_needs_web("specs please")
    assert not rea_memory.image_needs_web("what colour is the cap?")


# --------------------------------------------------- detection parsing

def test_parse_detections_robust():
    txt = ("<think>looking</think>Sure! Here are the parts:\n```json\n"
           '[{"label": "Battery connector", "box_2d": [600, 200, 700, 350], "role": "feeds power to the board",},\n'
           ' {"label": "SoC", "bbox": [300, 500, 100, 300]},\n'
           ' {"label": "Off-grid", "box_2d": [-50, 900, 1200, 1100]},\n'
           ' {"label": "Zero", "box_2d": [10, 10, 10, 90]},\n'
           ' {"label": "Bad", "box_2d": [1, 2, 3]}]\n```')
    dets = rea_label.parse_detections(txt)
    assert [d["label"] for d in dets] == ["Battery connector", "SoC", "Off-grid"]
    assert dets[0]["box_2d"] == [600, 200, 700, 350] and dets[0]["role"] == "feeds power to the board"
    assert dets[1]["box_2d"] == [100, 300, 300, 500]               # corners re-ordered
    assert dets[2]["box_2d"] == [0, 900, 1000, 1000]               # clamped to the 0-1000 grid
    assert rea_label.parse_detections('{"detections": [{"label": "x", "box_2d": [1, 1, 500, 500]}]}')
    assert rea_label.parse_detections("no boxes here") == []


def test_to_pixels_scales_y_first_and_clamps():
    assert rea_label.to_pixels([250, 100, 750, 500], 2000, 1000) == (200, 250, 1000, 750)
    l, t, r, b = rea_label.to_pixels([0, 0, 1000, 1000], 640, 480)
    assert (l, t) == (0, 0) and r == 639 and b == 479


def test_render_annotations_draws_boxes(tmp_path):
    src = tmp_path / "s.png"
    Image.new("RGB", (1000, 800), (128, 128, 128)).save(src)
    dets = [{"label": "Battery connector", "box_2d": [500, 100, 900, 600], "role": "power"}]
    out = tmp_path / "ann.jpg"
    data = rea_label.render_annotations(src, dets, out)
    im = Image.open(io.BytesIO(data))
    assert im.format == "JPEG" and im.size == (1000, 800) and out.read_bytes() == data
    # box [y1=500,x1=100,y2=900,x2=600] on 1000x800 -> bottom edge at y=720 (y scales by height)
    r, g, b = im.getpixel((350, 720))      # palette red on the edge, not the grey background
    assert r > 180 and g < 120 and b < 120
    assert Image.open(src).getpixel((350, 720)) == (128, 128, 128)   # original untouched
    assert rea_label.legend(dets) == "1. Battery connector -- power"


def test_label_intent_and_target():
    assert rea_label.wants_labels("label the parts") and rea_label.label_target("label the parts") == ""
    assert rea_label.wants_labels("where is the battery connector?")
    assert rea_label.label_target("where is the battery connector?") == "battery connector"
    assert rea_label.label_target("point out the SIM tray on this board") == "SIM tray"
    assert rea_label.wants_labels("highlight the chips")
    assert not rea_label.wants_labels("how does it work")


# ------------------------------------------------- end-to-end labeling

def test_label_parts_returns_annotated_image_and_legend(env):
    make, queries, root = env
    boxes = ('Here you go:\n[{"label": "Battery connector", "box_2d": [550, 120, 650, 300], '
             '"role": "feeds power from the cell"}, {"label": "Camera module", "box_2d": [80, 600, 260, 820]}]')
    g = _Gemma(["SUMMARY: inside of a phone.\nVISIBLE TEXT: G7\nOBJECTS: board", boxes])
    c = make(g)
    _scan(c, _photo(1200, 900))
    d = _ask(c, "inside of my Pixel 5 -- label the parts")
    assert d["ok"] and d["annotated"].endswith(".jpg") and len(d["detections"]) == 2
    assert "1. Battery connector -- feeds power from the cell" in d["answer"] and "2. Camera module" in d["answer"]
    ann = Image.open(io.BytesIO(base64.b64decode(d["image_b64"])))
    assert ann.format == "JPEG" and ann.size == (1200, 900)
    assert any("Pixel 5 teardown" in q for q in queries)          # teardown lookup for the named device
    assert "box_2d" in g.vision_prompts[-1] and "0-1000" in g.vision_prompts[-1]
    assert "Pixel 5" in g.vision_prompts[-1]
    r = c.get(f"/rea/annotated/{d['annotated']}", headers=H)
    assert r.status_code == 200 and r.mimetype == "image/jpeg"
    assert c.get(f"/rea/annotated/{d['annotated']}").status_code in (401, 403)
    assert c.get("/rea/annotated/..%2Fsecret.jpg", headers=H).status_code in (400, 404)


def test_where_is_specific_part_and_nothing_found(env):
    make, queries, root = env
    g = _Gemma(["SUMMARY: a PCB.\nVISIBLE TEXT:\nOBJECTS: board", "[]"])
    c = make(g)
    _scan(c)
    d = _ask(c, "where is the battery connector?")
    assert d["ok"] is False and "battery connector" in d["answer"] and "image_b64" not in d
    assert '"battery connector"' in g.vision_prompts[-1]
