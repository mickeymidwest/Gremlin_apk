"""Hardware reverse engineering for REA Mode.

Six actions, each working on the active scanned photo OR a device the user
names ("Pixel 5", "JSD-3001", "Vizio XRT270"):

  hw_identify     brand / model / FCC ID / printed text -> verified identity + specs (web)
  hw_teardown     "pull the case off": iFixit API v2.0 teardown guide (steps, tools,
                  difficulty, gotchas, internal photos) + FCC exhibit links; web fallback
  hw_parts        component breakdown (SoC, PMIC, battery, RF, sensors, ...), verified
                  facts separated from general architecture notes
  hw_system_map   how the parts connect: power path, data/control buses, mechanical links
  hw_fcc          FCC ID -> grantee, bands, radio types, grant date, exhibit links
  hw_label_parts  boxes + labels drawn on the photo (rea_label + native vision)

Network access is injected (http_get / fetch_text / web) so every path is
testable offline. The answering for identify / parts / system map runs through
main Magic's engine (server.py) with the evidence and instructions built here.
"""
from __future__ import annotations

import hashlib
import io
import os
import re
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote

from . import rea_label, rea_memory

ACTIONS = ("hw_identify", "hw_teardown", "hw_parts", "hw_system_map", "hw_fcc", "hw_label_parts")
IFIXIT_API = "https://www.ifixit.com/api/2.0"
UA = "Mozilla/5.0 Magic-REA/1.0"
MAX_TEARDOWN_IMAGES = 3
IMAGE_MAX_BYTES = 6 * 1024 * 1024
IMAGE_SEND_EDGE = 1280

# ---------------------------------------------------------------- routing

_ROUTES: list[tuple[str, re.Pattern]] = [
    ("hw_fcc", re.compile(r"(?i)\bfcc\b")),
    ("hw_teardown", re.compile(
        r"(?i)\bpull\s+(?:the\s+|its\s+)?(?:case|cover|back|shell)\b|\bteardown\b|\btear\s+(?:it\s+)?down\b"
        r"|\btake\s+(?:it|this|that)\s+apart\b|\bopen\s+(?:it|this|the\s+(?:case|device|phone|unit))\b"
        r"|\bhow\s+(?:do\s+i|to|can\s+i)\s+open\b|\bwhat'?s\s+inside\b|\bwhat\s+is\s+inside\b|\bdisassembl\w*")),
    ("hw_system_map", re.compile(
        r"(?i)\bsystem\s+map\b|\bblock\s+diagram\b|\bhow\s+do(?:es)?\s+(?:the\s+)?(?:parts|components|chips)\s+"
        r"(?:connect|work\s+together|talk)\b|\bpower\s+path\b|\bsignal\s+(?:path|flow)\b")),
    ("hw_parts", re.compile(
        r"(?i)\bparts?\s*(?:&|and)\s*chips\b|\bwhat\s+(?:chips|ics|components|parts)\b|\bbill\s+of\s+materials\b"
        r"|\bbom\b|\bcomponent\s+(?:list|breakdown)\b|\bwhich\s+(?:chips|ics|soc|processor)\b")),
    ("hw_identify", re.compile(
        r"(?i)\bidentify\s+(?:this|it|the\s+device)\b|\bidentify\s*(?:&|and)\s*spec\b|\bwhat\s+(?:device|gadget|model)\s+is\s+(?:this|it)\b")),
]


def route(question: str) -> str:
    """'' or one of ACTIONS for a REA message (chip command or natural language)."""
    q = (question or "").strip()
    low = q.lower().replace("-", "_")
    for a in ACTIONS:
        if low == a or low.startswith(a + " "):
            return a
    if rea_label.wants_labels(q):
        return "hw_label_parts"
    for action, rx in _ROUTES:
        if rx.search(q):
            return action
    return ""


def strip_command(question: str) -> str:
    """The free text after a chip command ('hw_teardown Pixel 5' -> 'Pixel 5')."""
    q = (question or "").strip()
    head = q.split(None, 1)
    if head and head[0].lower().replace("-", "_") in ACTIONS:
        return head[1].strip() if len(head) > 1 else ""
    return q


# --------------------------------------------------------------- identity

# FCC ID = grantee code (3 chars, or 5 starting with "2") + product code (1-14).
_FCC_LABELLED_RE = re.compile(r"(?i)\bFCC\s*[- ]?\s*ID\s*[:#.]?\s*([A-Z0-9][A-Z0-9-]{3,18})\b")
_FCC_BARE_RE = re.compile(r"\b((?:2[A-Z0-9]{4}|[A-Z0-9]{3})-?[A-Z0-9][A-Z0-9-]{2,13})\b")


def extract_fcc_ids(*texts: str) -> list[str]:
    out: list[str] = []
    for t in texts:
        for m in _FCC_LABELLED_RE.finditer(t or ""):
            v = m.group(1).upper().strip("-")
            if any(c.isdigit() for c in v) and any(c.isalpha() for c in v) and v not in out:
                out.append(v)
    return out


def fcc_grantee(fcc_id: str) -> str:
    v = (fcc_id or "").upper()
    return v[:5] if v.startswith("2") else v[:3]


def identify(active: Optional[dict], question: str, recent_user_turns: Optional[list[str]] = None) -> dict:
    """What device is this? From the scan's printed text / codes / OCR plus
    names the user typed. Never from the vision model's category guess."""
    a = active or {}
    texts = [a.get("visible_text") or "", a.get("ocr_text") or "", " ".join(a.get("codes") or [])]
    user = rea_memory.user_named_products(strip_command(question), *(recent_user_turns or []))
    printed = rea_memory._printed_terms(a, limit=4) if a else []
    fcc = extract_fcc_ids(question, *(recent_user_turns or []), *texts)
    models = [c for c in (a.get("codes") or []) if re.search(r"\d", c) and not c.lower().startswith("http")]
    names: list[str] = []
    for t in user + models + printed:
        t = t.strip()
        if t and not any(t.lower() in o.lower() or o.lower() in t.lower() for o in names):
            names.append(t)
    # a device the user NAMED wins outright ("hw_teardown Pixel 5" while a stereo
    # photo is active must look up the Pixel 5, not "Pixel 5 JSD-3801")
    device = user[0] if user else " ".join(names[:2])
    return {"names": names[:4], "user_named": user, "printed": printed, "fcc_ids": fcc,
            "device": device[:80], "has_scan": bool(a.get("kind") == "image")}


def search_query(action: str, ident: dict) -> str:
    dev = ident.get("device") or ""
    if not dev and not ident.get("fcc_ids"):
        return ""
    suffix = {
        "hw_identify": "specifications what is it",
        "hw_teardown": "teardown opening guide",
        "hw_parts": "teardown chips components IC list",
        "hw_system_map": "teardown block diagram components",
        "hw_fcc": "FCC ID",
    }.get(action, "")
    if action == "hw_fcc" and ident.get("fcc_ids"):
        return f"FCC ID {ident['fcc_ids'][0]}"
    return f"{dev} {suffix}".strip()


# ----------------------------------------------------------------- iFixit

def _ifixit_headers() -> dict:
    h = {"User-Agent": UA, "Accept": "application/json"}
    key = os.environ.get("IFIXIT_API_KEY", "").strip()
    if key:
        h["Authorization"] = f"Bearer {key}"
    return h


def _json_get(http_get: Callable, url: str, timeout: float = 12.0):
    r = http_get(url, headers=_ifixit_headers(), timeout=timeout)
    code = getattr(r, "status_code", 200)
    if code != 200:
        raise RuntimeError(f"HTTP {code}")
    return r.json()


def ifixit_suggest(query: str, http_get: Callable) -> list[dict]:
    data = _json_get(http_get, f"{IFIXIT_API}/suggest/{quote(query)}?doctypes=guide,device")
    res = data.get("results") if isinstance(data, dict) else data
    return [x for x in (res or []) if isinstance(x, dict)]


def pick_teardown_guide(results: list[dict]) -> Optional[dict]:
    guides = [r for r in results if (r.get("dataType") or r.get("type")) == "guide" and r.get("guideid")]
    if not guides:
        return None

    def score(g):
        t = (g.get("title") or "").lower()
        return (("teardown" in t) * 3 + ("opening" in t or "disassembl" in t) * 2
                + ("battery" in t or "back cover" in t or "rear" in t) * 1)
    return sorted(guides, key=score, reverse=True)[0]


_GOTCHA_RE = re.compile(
    r"(?i)\b(adhesive|glue[ds]?|heat(?:ing)?|iopener|heat\s*gun|pry|spudger|suction|flex\s*cable|ribbon|"
    r"fragile|careful|caution|do\s+not|don'?t|puncture|tear|brittle|clips?|tabs?|hidden\s+screws?|warranty)\b")


_WIKI_LINK_RE = re.compile(r"\[(?:link|product|guide|video)\|[^|\]]*\|([^|\]]*)(?:\|[^\]]*)?\]")
_WIKI_URL_RE = re.compile(r"\[https?://[^|\]]*\|([^|\]]*)(?:\|[^\]]*)?\]")
_WIKI_BULLET_RE = re.compile(r"\[\*?\s*(?:black|red|orange|yellow|green|light_blue|blue|violet|"
                             r"icon_note|icon_caution|icon_reminder)\]\s*")


def clean_wiki(text: str) -> str:
    """iFixit wiki markup -> plain text: [link|url|text] / [url|text|opts] /
    [product|id|text] -> text; bold quotes, *** and bullet colour tags dropped."""
    t = _WIKI_LINK_RE.sub(r"\1", text or "")
    t = _WIKI_URL_RE.sub(r"\1", t)
    t = _WIKI_BULLET_RE.sub("", t)
    for mark in ("'" * 3, "'" * 2, "***", "**"):
        t = t.replace(mark, "")
    return re.sub(r"\s+", " ", t).strip()


def _step_text(step: dict) -> str:
    lines = []
    for ln in step.get("lines") or []:
        t = (ln.get("text_raw") or ln.get("text_rendered") or "") if isinstance(ln, dict) else str(ln)
        t = clean_wiki(re.sub(r"<[^>]+>", "", t))
        if t:
            lines.append(t)
    return " ".join(lines)


def _step_images(step: dict) -> list[str]:
    media = step.get("media") or {}
    out = []
    for d in media.get("data") or []:
        if isinstance(d, dict):
            u = d.get("standard") or d.get("medium") or d.get("large") or d.get("original")
            if u:
                out.append(u)
    return out


def parse_guide(g: dict) -> dict:
    steps = []
    gotchas: list[str] = []
    imgs: list[tuple[int, str]] = []
    for i, st in enumerate(g.get("steps") or [], 1):
        if not isinstance(st, dict):
            continue
        txt = _step_text(st)
        steps.append({"n": i, "title": (st.get("title") or "").strip(), "text": txt[:400]})
        for sent in re.split(r"(?<=[.!])\s+", txt):
            if _GOTCHA_RE.search(sent) and len(gotchas) < 6 and sent not in gotchas:
                gotchas.append(sent.strip()[:220])
        for u in _step_images(st):
            imgs.append((i, u))
    n = len(steps)
    # internal shots live in the back half of a teardown: prefer those
    imgs.sort(key=lambda t: (-(t[0] > n / 2), t[0]))
    picked, seen_steps = [], set()
    for sn, u in imgs:
        if sn in seen_steps:
            continue
        seen_steps.add(sn)
        picked.append({"url": u, "step": sn})
        if len(picked) >= MAX_TEARDOWN_IMAGES:
            break
    tools = [((t.get("text") or t.get("name") or "") if isinstance(t, dict) else str(t)).strip()
             for t in (g.get("tools") or [])]
    return {
        "title": g.get("title") or "", "url": g.get("url") or "",
        "difficulty": g.get("difficulty") or "", "time": g.get("time_required") or "",
        "tools": [t for t in tools if t][:12], "steps": steps, "gotchas": gotchas,
        "images": sorted(picked, key=lambda d: d["step"]),
    }


def ifixit_teardown(query: str, http_get: Callable) -> dict:
    """{'ok', 'source': 'ifixit', guide fields...} or {'ok': False, 'error'}."""
    try:
        results = ifixit_suggest(query, http_get)
        g = pick_teardown_guide(results)
        if g is None:
            return {"ok": False, "error": "no iFixit guide found"}
        guide = _json_get(http_get, f"{IFIXIT_API}/guides/{int(g['guideid'])}")
        out = parse_guide(guide)
        out.update(ok=True, source="ifixit")
        if not out.get("url"):
            out["url"] = g.get("url") or f"https://www.ifixit.com/Guide/_/{g['guideid']}"
        return out
    except Exception as e:  # 401 without a key, offline, odd JSON -> web fallback
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def fetch_images(items: list[dict], http_get: Callable, cache_dir: Path) -> list[dict]:
    """Download + cache teardown photos; returns [{url, step, jpeg(bytes), file}]."""
    from PIL import Image
    cache_dir.mkdir(parents=True, exist_ok=True)
    out = []
    for it in items[:MAX_TEARDOWN_IMAGES]:
        url = it.get("url") or ""
        if not url.startswith(("http://", "https://")):
            continue
        f = cache_dir / (hashlib.sha256(url.encode()).hexdigest()[:20] + ".jpg")
        try:
            if not f.is_file():
                r = http_get(url, headers={"User-Agent": UA}, timeout=15)
                if getattr(r, "status_code", 200) != 200:
                    continue
                raw = r.content or b""
                if not raw or len(raw) > IMAGE_MAX_BYTES:
                    continue
                with Image.open(io.BytesIO(raw)) as im:
                    im = im.convert("RGB")
                    im.thumbnail((IMAGE_SEND_EDGE, IMAGE_SEND_EDGE))
                    buf = io.BytesIO()
                    im.save(buf, "JPEG", quality=85)
                f.write_bytes(buf.getvalue())
            out.append({**it, "jpeg": f.read_bytes(), "file": f.name})
        except Exception:
            continue
    return out


def format_teardown(t: dict, device: str, fcc_links: Optional[list[str]] = None) -> str:
    lines = [f"Teardown: {t.get('title') or device}  ({t.get('url')})"]
    meta = " · ".join(x for x in (f"difficulty {t['difficulty']}" if t.get("difficulty") else "",
                                  f"time {t['time']}" if t.get("time") else "") if x)
    if meta:
        lines.append(meta)
    if t.get("tools"):
        lines.append("Tools: " + ", ".join(t["tools"]))
    if t.get("steps"):
        lines.append("\nOpening steps:")
        for s in t["steps"][:10]:
            body = (s.get("text") or "")[:180]
            lines.append(f"  {s['n']}. {s.get('title') or ''}{' -- ' if s.get('title') and body else ''}{body}".rstrip())
    if t.get("gotchas"):
        lines.append("\nGotchas:")
        lines += [f"  ! {g}" for g in t["gotchas"]]
    if fcc_links:
        lines.append("\nFCC internal-photo exhibits: " + "  ".join(fcc_links))
    return "\n".join(lines)


# -------------------------------------------------------------------- FCC

_MHZ_RE = re.compile(r"(\d{3,5}(?:\.\d+)?)\s*(?:-|to|–)\s*(\d{3,5}(?:\.\d+)?)\s*MHz", re.I)
_RADIO_RE = re.compile(r"(?i)\b(Bluetooth\s*(?:LE|Low\s+Energy)?|BLE|802\.11[a-z/]*|Wi-?Fi|WLAN|NFC|UWB|"
                       r"LTE|5G(?:\s*NR)?|GSM|WCDMA|Zigbee|Thread|LoRa|RFID|GPS|DTS|DSS)\b")
_DATE_RE = re.compile(r"(?i)\b(?:grant(?:ed)?(?:\s+date)?|date\s+of\s+grant)\s*[:\-]?\s*"
                      r"(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4}|[A-Z][a-z]+\s+\d{1,2},?\s+\d{4})")
_GRANTEE_RE = re.compile(r"(?i)\b(?:grantee(?:\s+name)?|applicant)\s*[:\-]?\s*([A-Z][\w.,&' -]{2,60}?)(?:\s{2,}|\n|$| Grant| Address)")


def fcc_links(fcc_id: str) -> list[str]:
    v = (fcc_id or "").upper()
    return [f"https://fccid.io/{v}", f"https://fcc.report/FCC-ID/{v}"] if v else []


def parse_fcc_page(text: str, fcc_id: str) -> dict:
    t = text or ""
    bands = []
    for lo, hi in _MHZ_RE.findall(t):
        b = f"{lo}-{hi} MHz"
        if b not in bands:
            bands.append(b)
    radios = []
    for r in _RADIO_RE.findall(t):
        r = re.sub(r"\s+", " ", r).strip()
        if r.lower() not in [x.lower() for x in radios]:
            radios.append(r)
    gm = _GRANTEE_RE.search(t)
    dm = _DATE_RE.search(t)
    return {"fcc_id": fcc_id.upper(), "grantee_code": fcc_grantee(fcc_id),
            "grantee": gm.group(1).strip(" ,") if gm else "", "grant_date": dm.group(1) if dm else "",
            "bands": bands[:12], "radios": radios[:10], "links": fcc_links(fcc_id)}


def fcc_lookup(fcc_id: str, fetch_text: Callable[[str], str]) -> dict:
    text = ""
    for url in fcc_links(fcc_id):
        try:
            text = fetch_text(url) or ""
        except Exception:
            text = ""
        if len(text) > 200:
            break
    info = parse_fcc_page(text, fcc_id)
    info["ok"] = bool(text)
    return info


def format_fcc(info: dict) -> str:
    lines = [f"FCC ID {info['fcc_id']}  (grantee code {info['grantee_code']})"]
    if info.get("grantee"):
        lines.append(f"Grantee: {info['grantee']}")
    if info.get("grant_date"):
        lines.append(f"Grant date: {info['grant_date']}")
    if info.get("radios"):
        lines.append("Radios: " + ", ".join(info["radios"]))
    if info.get("bands"):
        lines.append("Bands: " + ", ".join(info["bands"]))
    lines.append("Exhibits (internal/external photos, test reports): " + "  ".join(info.get("links") or []))
    if not info.get("ok"):
        lines.append("(Couldn't read the FCC database page just now -- the links above have the full grant.)")
    return "\n".join(lines)


# --------------------------------------------------- engine instructions

INSTRUCTIONS = {
    "hw_identify": (
        "HARDWARE IDENTIFY: State Brand, Model, FCC ID (if any), what the device IS and DOES, and its key "
        "specs, citing the web results. Base identity on the PRINTED text / codes / user-named model, never "
        "on a first-pass visual guess; if the web results contradict the vision summary, say the guess was wrong."),
    "hw_parts": (
        "HARDWARE PARTS & CHIPS: Give a component breakdown of what is INSIDE this device -- SoC/MCU, PMIC, "
        "battery/cell, charging IC, RF (Wi-Fi/BT/NFC/cellular), sensors/cameras, audio amp, ports, flex "
        "connectors. For each: part / IC marking (if known) / what it does / known failure points. Put facts "
        "from the teardown/spec results under 'VERIFIED' and typical-architecture inferences under 'GENERAL "
        "NOTES (not verified for this unit)'. Never present a guess as a verified part number."),
    "hw_system_map": (
        "HARDWARE SYSTEM MAP: Explain how the parts connect, as a compact phone-readable ASCII block diagram "
        "(<= 44 chars wide, monospace) followed by short notes, in three sections: POWER PATH (input -> "
        "charging IC -> battery -> PMIC -> rails -> loads), DATA/CONTROL BUSES (I2C / SPI / MIPI DSI/CSI / "
        "USB / PCIe / RF links between named parts), MECHANICAL/FLEX LINKS (boards, flex cables, connectors). "
        "Mark anything not confirmed by the teardown/spec results as (typical)."),
}


def gotchas_hint() -> str:
    return "Watch for adhesives, hidden screws/clips, fragile flex cables and battery puncture risk."
