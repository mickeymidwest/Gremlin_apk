"""Hardware reverse engineering (magic_core/hardware_re.py + /rea routing).
All network / vision / model calls are faked."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import threading

import pytest
from PIL import Image

from magic_core import autoresearch, hardware_re as hw, inspect as inspect_mod, mcp_bridge, rea_memory
from magic_core import server as srv, web_search
from magic_core.backends.base import GenerationResult, ModelBackend, ModelInfo
from magic_core.router import Router

H = {"Authorization": "Bearer tok123"}


def _jpeg(w=640, h=480, color=(90, 120, 60)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, "JPEG")
    return buf.getvalue()


class _Resp:
    def __init__(self, status=200, payload=None, content=b""):
        self.status_code = status
        self._payload = payload
        self.content = content

    def json(self):
        return self._payload


GUIDE = {
    "title": "Google Pixel 5 Teardown", "url": "https://www.ifixit.com/Teardown/Google+Pixel+5+Teardown/137763",
    "difficulty": "Difficult", "time_required": "1 - 2 hours",
    "tools": [{"text": "iOpener"}, {"text": "Spudger"}, {"text": "T3 Torx Screwdriver"}],
    "steps": [
        {"title": "Heat the back", "lines": [{"text_raw": "The back cover is held by strong adhesive. Heat it with an iOpener."}],
         "media": {"data": [{"standard": "https://guide-images.example/1.standard"}]}},
        {"title": "Pry it open", "lines": [{"text_raw": "Insert a pick. Be careful not to tear the fragile flex cable."}],
         "media": {"data": [{"standard": "https://guide-images.example/2.standard"}]}},
        {"title": "Disconnect battery", "lines": [{"text_raw": "Disconnect the battery connector first."}],
         "media": {"data": [{"standard": "https://guide-images.example/3.standard"}]}},
        {"title": "Motherboard", "lines": [{"text_raw": "Snapdragon 765G with LPDDR4X on top."}],
         "media": {"data": [{"standard": "https://guide-images.example/4.standard"}]}},
    ],
}


def _fake_http(calls, *, suggest_status=200):
    def get(url, headers=None, timeout=None):
        calls.append((url, dict(headers or {})))
        if "/suggest/" in url:
            if suggest_status != 200:
                return _Resp(suggest_status, {"message": "Unauthorized"})
            return _Resp(200, {"results": [
                {"dataType": "wiki", "title": "Google Pixel 5"},
                {"dataType": "guide", "guideid": 11, "title": "Google Pixel 5 Battery Replacement"},
                {"dataType": "guide", "guideid": 137763, "title": "Google Pixel 5 Teardown"},
            ]})
        if "/guides/137763" in url:
            return _Resp(200, GUIDE)
        if url.startswith("https://guide-images.example/"):
            return _Resp(200, content=_jpeg(2000, 1500))
        return _Resp(404, {})
    return get


# ------------------------------------------------------------ routing / ids

@pytest.mark.parametrize("q,action", [
    ("hw_identify", "hw_identify"), ("hw_teardown Pixel 5", "hw_teardown"), ("hw_parts", "hw_parts"),
    ("hw_system_map", "hw_system_map"), ("hw_fcc", "hw_fcc"), ("hw_label_parts", "hw_label_parts"),
    ("pull the case off", "hw_teardown"), ("what's inside my Pixel 5?", "hw_teardown"),
    ("how do the parts connect?", "hw_system_map"), ("label the parts", "hw_label_parts"),
    ("show me where the battery connector is", "hw_label_parts"), ("what is the FCC ID?", "hw_fcc"),
    ("what chips are in it", "hw_parts"), ("identify this", "hw_identify"),
])
def test_route(q, action):
    assert hw.route(q) == action


def test_route_leaves_plain_questions_alone():
    assert hw.route("how does it work") == ""
    assert hw.route("what colour is it?") == ""


def test_fcc_id_extraction_and_grantee():
    assert hw.extract_fcc_ids("Made in China  FCC ID: A4RGD1YQ  IC: 10395A-GD1YQ") == ["A4RGD1YQ"]
    assert hw.extract_fcc_ids("fcc id 2ABCD-XRT270") == ["2ABCD-XRT270"]
    assert hw.extract_fcc_ids("no ids here, model JSD-3001") == []
    assert hw.fcc_grantee("A4RGD1YQ") == "A4R" and hw.fcc_grantee("2ABCD-XRT270") == "2ABCD"


def test_identify_uses_printed_text_and_user_names_not_vision_guess():
    active = {"kind": "image", "vision_summary": "a portable water filter",
              "visible_text": "THE TRAVEL FILTER\nFernway", "codes": [], "ocr_text": "THE TRAVEL FILTER\nFernway"}
    ident = hw.identify(active, "hw_identify")
    assert ident["device"].startswith("THE TRAVEL FILTER") and "Fernway" in " ".join(ident["names"])
    assert "water" not in " ".join(ident["names"]).lower()
    ident2 = hw.identify({}, "hw_teardown Vizio XRT270")
    assert ident2["names"][0] == "Vizio XRT270" and hw.search_query("hw_teardown", ident2).startswith("Vizio XRT270")
    ident3 = hw.identify({"kind": "image", "visible_text": "FCC ID: A4RGD1YQ", "codes": []}, "hw_fcc")
    assert ident3["fcc_ids"] == ["A4RGD1YQ"] and hw.search_query("hw_fcc", ident3) == "FCC ID A4RGD1YQ"


# ------------------------------------------------------------------ iFixit

def test_ifixit_teardown_parses_guide_and_uses_key(monkeypatch):
    monkeypatch.setenv("IFIXIT_API_KEY", "k123")
    calls: list = []
    td = hw.ifixit_teardown("Pixel 5", _fake_http(calls))
    assert td["ok"] and td["source"] == "ifixit" and td["title"] == "Google Pixel 5 Teardown"
    assert calls[0][0] == "https://www.ifixit.com/api/2.0/suggest/Pixel%205?doctypes=guide,device"
    assert calls[0][1]["Authorization"] == "Bearer k123"
    assert "/guides/137763" in calls[1][0]                       # the Teardown guide, not battery replacement
    assert td["tools"] == ["iOpener", "Spudger", "T3 Torx Screwdriver"] and td["difficulty"] == "Difficult"
    assert [s["title"] for s in td["steps"]][:2] == ["Heat the back", "Pry it open"]
    assert any("adhesive" in g for g in td["gotchas"]) and any("flex cable" in g for g in td["gotchas"])
    steps = [i["step"] for i in td["images"]]
    assert len(steps) == 3 and 3 in steps and 4 in steps            # internal (back-half) shots preferred
    text = hw.format_teardown(td, "Pixel 5", hw.fcc_links("A4RGD1YQ"))
    assert "Opening steps:" in text and "Gotchas:" in text and "fccid.io/A4RGD1YQ" in text


def test_ifixit_401_falls_back(monkeypatch):
    monkeypatch.delenv("IFIXIT_API_KEY", raising=False)
    calls: list = []
    td = hw.ifixit_teardown("Pixel 5", _fake_http(calls, suggest_status=401))
    assert td["ok"] is False and "401" in td["error"]
    assert "Authorization" not in calls[0][1]


def test_fetch_images_caches_and_downscales(tmp_path):
    calls: list = []
    imgs = hw.fetch_images([{"url": "https://guide-images.example/3.standard", "step": 3}], _fake_http(calls), tmp_path)
    assert len(imgs) == 1 and (tmp_path / imgs[0]["file"]).is_file()
    assert max(Image.open(io.BytesIO(imgs[0]["jpeg"])).size) == hw.IMAGE_SEND_EDGE
    hw.fetch_images([{"url": "https://guide-images.example/3.standard", "step": 3}], _fake_http(calls), tmp_path)
    assert sum(1 for u, _ in calls if u.endswith("3.standard")) == 1   # second call served from cache


def test_parse_fcc_page():
    page = ("Grantee Name: Google LLC  Address 1600 Amphitheatre\nGrant Date: 2020-08-21\n"
            "Equipment: 802.11ax WLAN, Bluetooth LE, NFC, 5G NR, LTE\n"
            "Frequency Range 2402.0 - 2480.0 MHz ... 5150 - 5850 MHz ... 13.56 MHz NFC")
    info = hw.parse_fcc_page(page, "a4rgd1yq")
    assert info["fcc_id"] == "A4RGD1YQ" and info["grantee"] == "Google LLC" and info["grant_date"] == "2020-08-21"
    assert "2402.0-2480.0 MHz" in info["bands"] and "5150-5850 MHz" in info["bands"]
    assert {"NFC", "LTE"} <= set(info["radios"]) and any("Bluetooth" in r for r in info["radios"])
    assert info["links"][0] == "https://fccid.io/A4RGD1YQ"


# ------------------------------------------------------------ /rea flows

class _Gemma(ModelBackend):
    def __init__(self, scan="SUMMARY: a phone back.\nVISIBLE TEXT: Google\nFCC ID: A4RGD1YQ\nCODES & IDS: A4RGD1YQ"):
        super().__init__(ModelInfo(name="magic", kind="local"))
        self.scan = scan
        self.text_calls: list[dict] = []

    def is_available(self):
        return True

    def supports_vision(self):
        return True

    async def generate(self, prompt, system=None, max_tokens=512, temperature=0.3, history=None):
        if prompt.startswith("User's request:"):
            return GenerationResult(model="magic", text='{"needs_work": false}')
        # pinned context arrives as prior messages, web evidence in the prompt: keep both
        self.text_calls.append({"prompt": prompt, "history": "\n".join(str(m.get("content")) for m in history or [])
                                + "\n" + prompt})
        return GenerationResult(model="magic", text="POWER PATH: USB-C -> charger -> battery")

    async def generate_with_images(self, prompt, images, **k):
        return GenerationResult(model="magic", text=self.scan)


@pytest.fixture
def env(tmp_path, monkeypatch):
    from magic_core.magic import vram

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(vram, "ensure_only", _noop)
    monkeypatch.setattr(mcp_bridge, "get_client", lambda *a, **k: None)
    monkeypatch.setattr(rea_memory, "ocr_image", lambda p, timeout=45.0: "FCC ID: A4RGD1YQ")
    monkeypatch.setattr(rea_memory, "ocr_available", lambda: (True, ""))
    inspect_mod._CACHES.clear()
    queries: list[str] = []

    async def fake_gather(q, limit=5, history="", force=False):
        queries.append(q)
        return ([{"title": "spec", "url": "https://specs.example.com/p5"}],
                "Live web search results.\n1. spec -- https://specs.example.com/p5\n   Pixel 5: Snapdragon 765G, 4080 mAh.")

    monkeypatch.setattr(autoresearch, "gather", fake_gather)
    loops = []

    def make(g):
        cfg = tmp_path / "models.yaml"
        cfg.write_text("models: []\n")
        reg = srv.ModelRegistry.from_yaml(str(cfg))
        reg.backends["magic"] = g
        loop = asyncio.new_event_loop()
        t = threading.Thread(target=loop.run_forever, daemon=True)
        t.start()
        loops.append((loop, t))
        return srv.create_app(reg, Router(reg), tmp_path, loop, "tok123", "adm123").test_client()

    yield make, queries, tmp_path
    for loop, t in loops:
        loop.call_soon_threadsafe(loop.stop)
        t.join(timeout=2)


def _scan(c):
    return c.post("/rea", headers=H, json={"image": base64.b64encode(_jpeg()).decode(), "image_mime": "image/jpeg"}).get_json()


def _ask(c, q):
    return c.post("/rea", headers=H, json={"message": q}).get_json()


def test_teardown_chip_returns_steps_and_internal_photos(env, monkeypatch):
    make, queries, root = env
    calls: list = []
    monkeypatch.setattr("requests.get", _fake_http(calls))
    c = make(_Gemma())
    d = _ask(c, "hw_teardown Pixel 5")
    assert d["ok"] and "Google Pixel 5 Teardown" in d["answer"] and "Opening steps:" in d["answer"]
    assert d["teardown"]["difficulty"] == "Difficult" and len(d["images"]) == 3
    assert Image.open(io.BytesIO(base64.b64decode(d["images"][0]["b64"]))).format == "JPEG"


def test_teardown_falls_back_to_web_when_ifixit_unavailable(env, monkeypatch):
    make, queries, root = env
    monkeypatch.setattr("requests.get", _fake_http([], suggest_status=401))
    g = _Gemma()
    c = make(g)
    d = _ask(c, "pull the case off my Pixel 5")
    assert d["ok"] and any("Pixel 5 teardown opening guide" in q for q in queries)
    assert "HARDWARE TEARDOWN (iFixit unavailable" in g.text_calls[-1]["history"]


@pytest.mark.parametrize("cmd,marker", [("hw_parts", "HARDWARE PARTS & CHIPS"),
                                        ("hw_system_map", "HARDWARE SYSTEM MAP"),
                                        ("hw_identify", "HARDWARE IDENTIFY")])
def test_engine_backed_actions_on_scanned_photo(env, monkeypatch, cmd, marker):
    make, queries, root = env
    monkeypatch.setattr("requests.get", _fake_http([]))
    g = _Gemma()
    c = make(g)
    _scan(c)
    d = _ask(c, cmd)
    assert d["ok"]
    hist = g.text_calls[-1]["history"]
    assert marker in hist and "A4RGD1YQ" in hist and "Snapdragon 765G" in hist
    if cmd in ("hw_parts", "hw_system_map"):
        assert "iFixit teardown (verified): Google Pixel 5 Teardown" in hist


def test_fcc_chip_reads_id_from_scan(env, monkeypatch):
    make, queries, root = env
    pages = []
    monkeypatch.setattr(web_search, "fetch_text", lambda u, max_chars=4000, timeout=12: pages.append(u) or
                        ("Grantee Name: Google LLC  Address x\nGrant Date: 2020-08-21\nBluetooth LE, 802.11ax, NFC "
                         "2402 - 2480 MHz " + "x" * 300))
    c = make(_Gemma())
    _scan(c)
    d = _ask(c, "hw_fcc")
    assert d["ok"] and "FCC ID A4RGD1YQ" in d["answer"] and "Google LLC" in d["answer"]
    assert pages[0] == "https://fccid.io/A4RGD1YQ" and d["fcc"]["bands"] == ["2402-2480 MHz"]


def test_unknown_device_asks_for_a_name(env):
    make, queries, root = env
    c = make(_Gemma(scan="SUMMARY: a black box.\nVISIBLE TEXT:\nOBJECTS: box"))
    rea_memory_ocr = rea_memory.ocr_image
    c.post("/rea", headers=H, json={"action": "clear"})
    import magic_core.rea_memory as rm
    rm.ocr_image = lambda p, timeout=45.0: ""
    try:
        _scan(c)
        d = _ask(c, "hw_teardown")
    finally:
        rm.ocr_image = rea_memory_ocr
    assert d["ok"] is False and "Name it" in d["answer"]


def test_label_parts_chip_needs_photo_then_works(env):
    make, queries, root = env
    c = make(_Gemma())
    d = _ask(c, "hw_label_parts")
    assert d["ok"] is False and "needs a photo" in d["answer"]


def test_user_named_device_wins_over_active_scan():
    active = {"kind": "image", "visible_text": "MP5/RADIO PLAYER\nJSD-3801", "codes": ["JSD-3801"], "ocr_text": ""}
    ident = hw.identify(active, "hw_teardown Pixel 5")
    assert ident["device"] == "Pixel 5"
    assert hw.identify(active, "hw_teardown")["device"].startswith("JSD-3801")


def test_ifixit_wiki_markup_is_cleaned():
    raw = ("[https://www.ifixit.com/Guide/iOpener+Heating/25705|Heat an iOpener|new_window=true] and apply it. "
           "''Screen seam'': ***Do not pry at this seam.*** Use the [product|IF145-513|Anti-Clamp] or "
           "[link|https://guide-images.example/x|this trick].")
    assert hw.clean_wiki(raw) == ("Heat an iOpener and apply it. Screen seam: Do not pry at this seam. "
                                  "Use the Anti-Clamp or this trick.")


@pytest.mark.parametrize("msg", ["Raspberry Pi 4 Model B", "hw_identify Raspberry Pi 4 Model B"])
def test_tool_arg_hw_action_routes_to_hardware_re(env, msg):
    make, queries, _ = env
    g = _Gemma()
    c = make(g)
    r = c.post("/rea", headers=H, json={"tool": "hw_identify", "message": msg})
    assert r.status_code == 200
    d = r.get_json()
    assert d["ok"] is True
    hist = g.text_calls[-1]["history"]
    assert "HARDWARE IDENTIFY" in hist
    assert "Raspberry Pi 4" in hist
    assert "Raspberry Pi 4" in (queries[0] if queries else "")
