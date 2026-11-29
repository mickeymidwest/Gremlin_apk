"""REA visual part labeling: ask the vision model where parts are, draw them.

Gemma-family vision models localise objects as JSON on a 0-1000 grid:
    [{"label": "battery connector", "box_2d": [y1, x1, y2, x2], "role": "..."}]
(y before x, normalised to 0-1000 of the image the model saw -- so the boxes
map straight onto the full-resolution scan, not just the downscaled copy.)

  * wants_labels(question)        -- "label the parts", "where is the battery
                                     connector?", "point out / highlight ..."
  * label_target(question)        -- what to look for ("battery connector"),
                                     or "" for all major parts
  * build_label_prompt(...)       -- JSON-only detection prompt
  * parse_detections(text)        -- robust: <think>, preambles, ``` fences,
                                     trailing commas, bbox/box aliases,
                                     swapped corners, clamped to 0..1000
  * render_annotations(src, dets) -- Pillow overlay: coloured boxes + numbered
                                     high-contrast tags on a copy of the scan
  * legend(dets)                  -- "1. Battery connector -- powers the board"
"""
from __future__ import annotations

import io
import json
import re
from pathlib import Path
from typing import Optional

GRID = 1000
MAX_DETECTIONS = 16
ANNOTATED_MAX_EDGE = 1600
FONT_CANDIDATES = (
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
)
PALETTE = [
    (239, 68, 68), (34, 197, 94), (59, 130, 246), (234, 179, 8), (168, 85, 247),
    (6, 182, 212), (249, 115, 22), (236, 72, 153), (132, 204, 22), (20, 184, 166),
    (99, 102, 241), (245, 158, 11), (217, 70, 239), (14, 165, 233), (163, 230, 53), (251, 113, 133),
]

_LABEL_INTENT_RE = re.compile(
    r"(?i)\b(?:"
    r"label(?:\s+(?:all|the|these|those|its|each))?\s+(?:the\s+)?(?:parts?|components?|chips?|pieces?|connectors?|ports?|items?)"
    r"|label\s+(?:it|this|everything|them)"
    r"|annotate|mark\s+(?:up\s+)?(?:the|all|where)|circle\s+(?:the|where)|box\s+(?:the|each)"
    r"|show\s+me\s+where|point\s+(?:out|to)|highlight|locate|find\s+(?:the|where)"
    r"|where(?:'s|\s+is|\s+are)\s+(?:the|my|its|a|an)\s+\w+"
    r"|identify\s+(?:the\s+|all\s+)?(?:parts?|components?|chips?)"
    r")\b")
_TARGET_RES = [
    re.compile(r"(?i)\bwhere(?:'s|\s+is|\s+are)\s+(?:the|my|its|a|an)\s+(.+?)[?.!]*$"),
    re.compile(r"(?i)\b(?:show\s+me\s+where|point\s+(?:out|to)|highlight|locate|find|circle|mark)\s+(?:the|where\s+the|where|all\s+the|all)?\s*(.+?)(?:\s+(?:is|are))?[?.!]*$"),
]
_ALL_PARTS_RE = re.compile(r"(?i)^(?:the\s+)?(?:all\s+)?(?:(?:major|main|visible|important|key)\s+)?"
                           r"(?:parts?|components?|chips?|everything|pieces?|items?|them|it|this)$")


def wants_labels(question: str) -> bool:
    return bool(_LABEL_INTENT_RE.search(question or ""))


def label_target(question: str) -> str:
    q = (question or "").strip()
    for rx in _TARGET_RES:
        m = rx.search(q)
        if m:
            t = re.sub(r"\s+", " ", m.group(1)).strip(" ,;:")
            t = re.sub(r"(?i)\s+(?:on|in|inside)\s+(?:this|the|my)\s+(?:photo|image|picture|scan|board|phone|device).*$", "", t)
            t = re.sub(r"(?i)^(?:the|a|an)\s+", "", t).strip()
            if t and not _ALL_PARTS_RE.match(t):
                return t[:80]
    return ""


def build_label_prompt(target: str = "", *, device: str = "", part_hints: str = "") -> str:
    what = (f'every visible instance of: "{target}"' if target
            else "the major visible hardware parts / components (at most 12, most important first)")
    lines = [
        f"Detect {what} in this image.",
        'Output ONLY a JSON array -- no prose, no markdown, no thinking. Each item: '
        '{"label": "<short part name>", "box_2d": [y1, x1, y2, x2], "role": "<what it does, max 12 words>"} '
        "with coordinates normalised to 0-1000 (y first, then x).",
        "Only include parts that are actually visible; use exact part names when known. "
        "If nothing matching is visible, output [].",
    ]
    if device:
        lines.append(f"The device is: {device}.")
    if part_hints:
        lines.append("Component names known for this device (from a teardown search -- use them only "
                     f"where they match what you actually see):\n{part_hints[:1500]}")
    return "\n".join(lines)


# ------------------------------------------------------------------ parsing

def _json_candidates(text: str) -> list[str]:
    t = re.sub(r"(?is)<think>.*?</think>", "", text or "").strip()
    out = []
    for m in re.finditer(r"```(?:json)?\s*(.*?)```", t, re.S):
        out.append(m.group(1).strip())
    a, b = t.find("["), t.rfind("]")
    if a != -1 and b > a:
        out.append(t[a:b + 1])
    a, b = t.find("{"), t.rfind("}")
    if a != -1 and b > a:
        out.append(t[a:b + 1])
    return out


def _loads_lenient(s: str):
    try:
        return json.loads(s)
    except ValueError:
        pass
    s2 = re.sub(r",\s*([\]}])", r"\1", s)            # trailing commas
    s2 = re.sub(r"(?<=[{,])\s*([A-Za-z_]\w*)\s*:", r'"\1":', s2)   # unquoted keys
    try:
        return json.loads(s2)
    except ValueError:
        return None


def _clamp(v: float) -> float:
    return max(0.0, min(float(GRID), float(v)))


def parse_detections(text: str) -> list[dict]:
    """Vision output -> [{"label", "box_2d": [y1,x1,y2,x2] (0..1000), "role"}]."""
    data = None
    for cand in _json_candidates(text):
        data = _loads_lenient(cand)
        if data is not None:
            break
    if isinstance(data, dict):
        data = data.get("detections") or data.get("objects") or data.get("parts") or [data]
    if not isinstance(data, list):
        return []
    dets: list[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        box = item.get("box_2d") or item.get("bbox") or item.get("box") or item.get("bounding_box")
        if not isinstance(box, (list, tuple)) or len(box) != 4:
            continue
        try:
            y1, x1, y2, x2 = (_clamp(float(v)) for v in box)
        except (TypeError, ValueError):
            continue
        y1, y2 = sorted((y1, y2))
        x1, x2 = sorted((x1, x2))
        if (y2 - y1) < 2 or (x2 - x1) < 2:
            continue
        label = re.sub(r"\s+", " ", str(item.get("label") or item.get("name") or "part")).strip()[:48]
        role = re.sub(r"\s+", " ", str(item.get("role") or item.get("description") or "")).strip()[:120]
        dets.append({"label": label or "part", "box_2d": [y1, x1, y2, x2], "role": role})
        if len(dets) >= MAX_DETECTIONS:
            break
    return dets


def to_pixels(box_2d, width: int, height: int) -> tuple[int, int, int, int]:
    """0-1000 [y1, x1, y2, x2] -> pixel (left, top, right, bottom), clamped to the image."""
    y1, x1, y2, x2 = box_2d
    left = int(round(_clamp(x1) * width / GRID))
    right = int(round(_clamp(x2) * width / GRID))
    top = int(round(_clamp(y1) * height / GRID))
    bottom = int(round(_clamp(y2) * height / GRID))
    left, right = max(0, min(left, width - 1)), max(0, min(right, width - 1))
    top, bottom = max(0, min(top, height - 1)), max(0, min(bottom, height - 1))
    return left, top, right, bottom


# ---------------------------------------------------------------- rendering

def _font(size: int):
    from PIL import ImageFont
    for f in FONT_CANDIDATES:
        try:
            return ImageFont.truetype(f, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _text_on(rgb) -> tuple[int, int, int]:
    r, g, b = rgb
    return (0, 0, 0) if (0.299 * r + 0.587 * g + 0.114 * b) > 150 else (255, 255, 255)


def render_annotations(src: str | Path, dets: list[dict], out_path: Optional[str | Path] = None) -> bytes:
    """Draw numbered boxes + label tags on a copy of the scan. Returns JPEG
    bytes (and writes them to out_path when given). The original is untouched."""
    from PIL import Image, ImageDraw, ImageOps
    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
    im.thumbnail((ANNOTATED_MAX_EDGE, ANNOTATED_MAX_EDGE), Image.LANCZOS)
    w, h = im.size
    draw = ImageDraw.Draw(im)
    stroke = max(3, min(w, h) // 220)
    font = _font(max(14, min(w, h) // 38))
    for i, d in enumerate(dets, 1):
        color = PALETTE[(i - 1) % len(PALETTE)]
        l, t, r, b = to_pixels(d["box_2d"], w, h)
        draw.rectangle([l, t, r, b], outline=(0, 0, 0), width=stroke + 2)   # dark halo for contrast
        draw.rectangle([l, t, r, b], outline=color, width=stroke)
        tag = f"{i} {d['label']}"
        tb = draw.textbbox((0, 0), tag, font=font)
        tw, th = tb[2] - tb[0], tb[3] - tb[1]
        pad = max(3, th // 4)
        tx = min(max(0, l), max(0, w - tw - 2 * pad))
        ty = t - th - 2 * pad if t - th - 2 * pad >= 0 else min(t + stroke, max(0, h - th - 2 * pad))
        draw.rectangle([tx, ty, tx + tw + 2 * pad, ty + th + 2 * pad], fill=color, outline=(0, 0, 0))
        draw.text((tx + pad - tb[0], ty + pad - tb[1]), tag, fill=_text_on(color), font=font)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=90)
    data = buf.getvalue()
    if out_path:
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return data


def legend(dets: list[dict]) -> str:
    return "\n".join(f"{i}. {d['label']}" + (f" -- {d['role']}" if d.get("role") else "")
                     for i, d in enumerate(dets, 1))
