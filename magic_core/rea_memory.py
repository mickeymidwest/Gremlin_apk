"""REA Mode memory: a persistent SHA-256 result cache, the sticky active target
(file OR scanned image) with its own Q&A thread, and grounded follow-up
prompts that stay locked onto whatever was just scanned.

  * ReaCache   -- data/magic/rea_cache/ (gitignored): REA results, vision /
    OCR scans, class decompiles, strings, offline jadx output, keyed by
    (sha256 of the target's bytes, operation, args). Bounded by bytes and
    entry count; least-recently-USED entries go first (a hit refreshes mtime).
  * ReaSession -- data/magic/rea/session.json (gitignored): the active target
    (path, sha256, kind, report / vision summary / OCR text / extra visual
    notes) and the Q&A turns asked about it. Survives magic.service restarts.
    Switching to a different target archives the old one (thread included)
    into the cache, so switching BACK restores its thread; `clear()` drops the
    active target and stops the "newest upload" auto-pick until a new target
    is chosen.
  * build_followup_prompt / grounded_system_prompt -- the target's evidence +
    the last few turns + extra evidence, each within a fixed character budget
    (~8k tokens total, well inside Gemma 4's 16k window with 1.5k out).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Optional

CACHE_REL = Path("data") / "magic" / "rea_cache"
SESSION_REL = Path("data") / "magic" / "rea" / "session.json"
CACHE_MAX_BYTES = 256 * 1024 * 1024
CACHE_MAX_ENTRIES = 4000
HISTORY_KEEP = 24          # turns stored per target
HISTORY_PROMPT_TURNS = 6   # turns sent with a follow-up
VISION_NOTES_KEEP = 8

# prompt budgets (characters; ~3.5 chars per token)
TARGET_BUDGET = 9000
HISTORY_BUDGET = 5200
EXTRA_BUDGET = 11000
TURN_Q_CHARS = 300
TURN_A_CHARS = 700

IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".heic")


# ---------------------------------------------------------------- hashing

_SHA_MEMO: dict[tuple, str] = {}
_SHA_LOCK = threading.Lock()


def file_sha256(path: str | os.PathLike) -> str:
    """sha256 of a file's bytes, memoized on (path, mtime_ns, size). '' if unreadable."""
    p = Path(path)
    try:
        st = p.stat()
        if not p.is_file():
            return ""
        key = (str(p.resolve()), st.st_mtime_ns, st.st_size)
    except OSError:
        return ""
    with _SHA_LOCK:
        hit = _SHA_MEMO.get(key)
    if hit:
        return hit
    h = hashlib.sha256()
    try:
        with open(p, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return ""
    digest = h.hexdigest()
    with _SHA_LOCK:
        if len(_SHA_MEMO) > 512:
            _SHA_MEMO.clear()
        _SHA_MEMO[key] = digest
    return digest


def bytes_sha256(data: bytes) -> str:
    return hashlib.sha256(data or b"").hexdigest()


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ------------------------------------------------------------------ cache

class ReaCache:
    def __init__(self, root: str | os.PathLike, *, max_bytes: int = CACHE_MAX_BYTES,
                 max_entries: int = CACHE_MAX_ENTRIES):
        override = os.environ.get("MAGIC_REA_CACHE_DIR")
        self.dir = Path(override) if override else Path(root) / CACHE_REL
        self.max_bytes = int(max_bytes)
        self.max_entries = int(max_entries)
        self._lock = threading.Lock()
        self._writes = 0

    @staticmethod
    def key(sha: str, op: str, args: Optional[dict] = None) -> str:
        blob = json.dumps({"sha": sha, "op": op, "args": args or {}}, sort_keys=True, default=str)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def _path(self, k: str) -> Path:
        return self.dir / k[:2] / f"{k}.json"

    def get(self, sha: str, op: str, args: Optional[dict] = None) -> Any:
        if not sha:
            return None
        p = self._path(self.key(sha, op, args))
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        try:
            os.utime(p, None)   # LRU: a hit counts as a use
        except OSError:
            pass
        return obj.get("value")

    def set(self, sha: str, op: str, value: Any, args: Optional[dict] = None) -> Any:
        if not sha or value in (None, "", [], {}):
            return value
        p = self._path(self.key(sha, op, args))
        try:
            _atomic_write(p, json.dumps({"sha256": sha, "op": op, "args": args or {},
                                         "ts": time.time(), "value": value},
                                        ensure_ascii=False, default=str))
        except (OSError, TypeError, ValueError):
            return value
        with self._lock:
            self._writes += 1
            due = self._writes % 16 == 1
        if due:
            self.prune()
        return value

    def delete(self, sha: str, op: str, args: Optional[dict] = None) -> None:
        try:
            self._path(self.key(sha, op, args)).unlink()
        except OSError:
            pass

    def entries(self) -> list[tuple[float, int, Path]]:
        out = []
        if not self.dir.is_dir():
            return out
        for p in self.dir.glob("*/*.json"):
            try:
                st = p.stat()
                out.append((st.st_mtime, st.st_size, p))
            except OSError:
                continue
        return out

    def prune(self) -> int:
        """Drop least-recently-used entries until within both bounds."""
        with self._lock:
            ents = sorted(self.entries())
            total = sum(s for _, s, _ in ents)
            n = len(ents)
            removed = 0
            for _, size, p in ents:
                if total <= self.max_bytes and n <= self.max_entries:
                    break
                try:
                    p.unlink()
                    removed += 1
                    total -= size
                    n -= 1
                except OSError:
                    pass
            return removed


# --------------------------------------------------------- image helpers

def is_image_bytes(head: bytes) -> bool:
    return (head.startswith(b"\xff\xd8\xff") or head.startswith(b"\x89PNG\r\n\x1a\n")
            or head[:4] == b"RIFF" and head[8:12] == b"WEBP"
            or head[:6] in (b"GIF87a", b"GIF89a") or head[:2] == b"BM"
            or head[:4] in (b"II*\x00", b"MM\x00*")
            or head[4:12] in (b"ftypheic", b"ftypheix", b"ftypmif1"))


def image_ext(head: bytes, mime: str = "") -> str:
    if head.startswith(b"\x89PNG"):
        return ".png"
    if head[:4] == b"RIFF":
        return ".webp"
    if head[:3] == b"GIF":
        return ".gif"
    if head[:2] == b"BM":
        return ".bmp"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return ".tif"
    if b"ftyp" in head[4:8]:
        return ".heic"
    return ".jpg"


def image_mime(path: str | os.PathLike) -> str:
    ext = Path(path).suffix.lower()
    return {".png": "image/png", ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp",
            ".tif": "image/tiff", ".tiff": "image/tiff", ".heic": "image/heic"}.get(ext, "image/jpeg")


def ocr_image(path: str | os.PathLike, timeout: float = 45.0) -> str:
    """Verbatim OCR via tesseract (offline). '' if tesseract is missing/fails."""
    exe = shutil.which("tesseract")
    if not exe:
        return ""
    try:
        r = subprocess.run([exe, str(Path(path).resolve()), "-", "--psm", "3"],
                           capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    txt = (r.stdout or "").replace("\x0c", "").strip()
    return re.sub(r"\n{3,}", "\n\n", txt)


VISION_SCAN_PROMPT = (
    "You are Magic's Reverse Engineering Assistant (REA) scanning a photo or screenshot. "
    "Be exact; never guess text you cannot read. Answer in these sections:\n"
    "SUMMARY: what the image shows and what is worth inspecting next.\n"
    "VISIBLE TEXT: every piece of readable text, verbatim, line by line -- ONLY words/characters "
    "literally printed in the image; never invent a label for a textless icon (a house, arrow, "
    "gear, or microphone symbol is not text).\n"
    "CODES & IDS: package/class/function names, URLs, IPs, serials, model numbers, "
    "hex, error codes, QR/barcode contents.\n"
    "OBJECTS: notable objects, UI elements, components or chip markings and where they are -- "
    "explicitly name key hardware/UI icons (microphone/voice button, home, power, arrows, ports, "
    "LEDs) here."
)

_SECTION_RE = re.compile(r"(?im)^\s*[#*]*\s*(SUMMARY|VISIBLE TEXT|CODES\s*&\s*IDS|OBJECTS)\s*\**\s*:\s*\**\s*")
_URL_RE = re.compile(r"https?://[^\s'\"<>)\]]+")
_CODE_RE = re.compile(r"\b(?:[a-z][a-z0-9_]*\.){2,}[A-Za-z0-9_$]+\b|\b0x[0-9a-fA-F]{4,}\b|"
                      r"\b(?:\d{1,3}\.){3}\d{1,3}\b|\b[A-Z]{2,}[-_]?\d{2,}[A-Z0-9-]*\b")


def parse_vision_scan(text: str) -> dict:
    """Split a structured vision reply into its sections (robust to a model
    that ignores the format: then it's all summary)."""
    text = (text or "").strip()
    out = {"summary": "", "visible_text": "", "codes": "", "objects": ""}
    names = {"SUMMARY": "summary", "VISIBLE TEXT": "visible_text", "OBJECTS": "objects"}
    marks = list(_SECTION_RE.finditer(text))
    if not marks:
        out["summary"] = text
        return out
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        label = re.sub(r"\s+", " ", m.group(1).upper())
        key = "codes" if label.startswith("CODES") else names.get(label, "summary")
        out[key] = (out[key] + "\n" + text[m.end():end].strip()).strip()
    if not out["summary"]:
        out["summary"] = text[:marks[0].start()].strip() or out["objects"] or out["visible_text"][:400]
    return out


def extract_codes(*texts: str, limit: int = 40) -> list[str]:
    seen: list[str] = []
    for t in texts:
        for rx in (_URL_RE, _CODE_RE):
            for m in rx.findall(t or ""):
                v = m.rstrip(".,;:")
                if v and v not in seen:
                    seen.append(v)
                if len(seen) >= limit:
                    return seen
    return seen


_VISUAL_CUE_RE = re.compile(
    r"(?i)\b(colou?rs?|red|green|blue|black|white|yellow|orange|purple|gr[ae]y|left|right|top|bottom|"
    r"corner|behind|background|foreground|next to|above|below|under|beside|middle|center|centre|"
    r"logo|icon|button|label|sticker|screen|display|led|light|cable|wire|chip|pin|connector|"
    r"shape|size|how many|count|zoom|closer|look again|look at|see|visible|written|printed|"
    r"says?|read|small text|fine print|handwriting|wearing|picture|photo|image|screenshot)\b")
_STOP = set("""a an the is are was were be been of on in at to for and or but with what which who whom
whose where when why how does do did it its this that these those there here can could would should
you your me my i we our they their about from as by any some tell show give please just also than then
image photo picture screenshot scan""".split())


def needs_visual_requery(question: str, *known: str) -> bool:
    """A follow-up about a scanned image needs a fresh look at the saved image
    when it asks about something visual AND its content words aren't already
    covered by the stored summary / OCR / notes."""
    q = question or ""
    if not _VISUAL_CUE_RE.search(q):
        return False
    hay = " ".join(known).lower()
    words = [w for w in re.findall(r"[a-z0-9][a-z0-9._-]{2,}", q.lower()) if w not in _STOP]
    if not words:
        return True
    missing = [w for w in words if w not in hay]
    return len(missing) >= max(1, len(words) // 2)


# ------------------------------------------------------- evidence slicing

def clip_text(s: str, n: int) -> str:
    s = s or ""
    if len(s) <= n:
        return s
    cut = s[:n]
    sp = cut.rfind("\n")
    if sp < n * 0.7:
        sp = cut.rfind(" ")
    if sp < n * 0.5:
        sp = n
    return cut[:sp].rstrip() + f"\n… [{len(s) - sp:,} more chars]"


def image_evidence_block(t: dict, budget: int = TARGET_BUDGET) -> str:
    """Scanned image: vision summary first, then the FULL OCR text (it is the
    most quotable evidence), then codes/objects and later visual notes."""
    parts = []
    if t.get("vision_summary"):
        parts.append(("Vision summary", t["vision_summary"], 0.30))
    ocr = (t.get("ocr_text") or "").strip() or (t.get("visible_text") or "").strip()
    parts.append(("OCR text (verbatim)", ocr or "(no machine-readable text found)", 0.40))
    codes = t.get("codes") or []
    if codes:
        parts.append(("Detected codes / IDs / URLs", "\n".join(codes), 0.10))
    if t.get("objects"):
        parts.append(("Objects / layout", t["objects"], 0.10))
    notes = t.get("vision_notes") or []
    if notes:
        parts.append(("Later close looks at the saved image",
                      "\n".join(f"- Q: {n.get('q', '')}\n  Seen: {n.get('a', '')}" for n in notes), 0.10))
    # give each part its share; unused share flows to OCR (and then the rest)
    out = []
    spare = 0
    for title, body, share in parts:
        cap = int(budget * share) + spare
        clipped = clip_text(body, cap)
        spare = max(0, cap - len(clipped))
        out.append(f"--- {title} ---\n{clipped}")
    return "\n".join(out)


def file_evidence_block(t: dict, budget: int = TARGET_BUDGET) -> str:
    return clip_text(t.get("report") or "", budget)


# ------------------------------------------------------------- session

def _blank_target() -> dict:
    return {}


class ReaSession:
    """Sticky REA target + its Q&A thread, persisted to disk."""

    def __init__(self, root: str | os.PathLike, cache: Optional[ReaCache] = None):
        self.root = Path(root)
        self.path = self.root / SESSION_REL
        self.cache = cache or ReaCache(self.root)
        self._lock = threading.RLock()
        self.state = {"active": {}, "history": [], "cleared": False}
        self.load()

    # --- persistence --------------------------------------------------
    def load(self) -> None:
        try:
            obj = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(obj, dict):
                self.state = {"active": obj.get("active") or {}, "history": list(obj.get("history") or []),
                              "cleared": bool(obj.get("cleared"))}
        except (OSError, ValueError):
            pass

    def save(self) -> None:
        with self._lock:
            try:
                _atomic_write(self.path, json.dumps(self.state, ensure_ascii=False, indent=1))
            except OSError:
                pass

    # --- accessors ----------------------------------------------------
    @property
    def active(self) -> dict:
        return self.state.get("active") or {}

    def active_path(self) -> str:
        p = self.active.get("path") or ""
        return p if p and Path(p).exists() else ""

    def kind(self) -> str:
        return self.active.get("kind") or ""

    def is_image(self) -> bool:
        return self.kind() == "image"

    def report(self) -> str:
        return self.active.get("report") or ""

    def history(self) -> list[dict]:
        return list(self.state.get("history") or [])

    def auto_pick_allowed(self) -> bool:
        return not self.state.get("cleared")

    # --- target switching ---------------------------------------------
    def _archive_active(self) -> None:
        a = self.active
        if a.get("sha256"):
            self.cache.set(a["sha256"], "session", {"active": a, "history": self.history()})

    def set_target(self, path: str | os.PathLike, *, kind: str = "file", **fields) -> dict:
        """Make `path` the active target. Same bytes as the current target ->
        keep its thread. Different -> archive the current one (cache) and
        restore the new one's archived thread, if any."""
        p = Path(path).resolve()
        sha = fields.pop("sha256", None) or file_sha256(p)
        with self._lock:
            cur = self.active
            if cur.get("sha256") and cur.get("sha256") == sha:
                cur.update({"path": str(p), "name": p.name, "kind": kind or cur.get("kind", "file")})
                for k, v in fields.items():
                    if v not in (None, ""):
                        cur[k] = v
                self.state["cleared"] = False
                self.save()
                return cur
            self._archive_active()
            restored = self.cache.get(sha, "session") if sha else None
            if isinstance(restored, dict) and restored.get("active"):
                active = dict(restored["active"])
                history = list(restored.get("history") or [])
            else:
                active, history = {}, []
            active.update({"path": str(p), "name": p.name, "sha256": sha, "kind": kind,
                           "target_id": (sha or "")[:16]})
            active.setdefault("created_ts", time.time())
            for k, v in fields.items():
                if v not in (None, ""):
                    active[k] = v
            self.state = {"active": active, "history": history, "cleared": False}
            self.save()
            return active

    def update(self, **fields) -> None:
        with self._lock:
            if not self.active:
                return
            for k, v in fields.items():
                self.state["active"][k] = v
            self.save()

    def set_report(self, report: str) -> None:
        if report and self.active:
            self.update(report=report)

    def add_vision_note(self, q: str, a: str) -> None:
        with self._lock:
            if not self.active:
                return
            notes = list(self.active.get("vision_notes") or [])
            notes.append({"q": clip_text(q, TURN_Q_CHARS), "a": clip_text(a, 900), "ts": time.time()})
            self.state["active"]["vision_notes"] = notes[-VISION_NOTES_KEEP:]
            self.save()

    def record_turn(self, question: str, answer: str, *, kind: str = "qa") -> None:
        with self._lock:
            if not (question or "").strip() or not (answer or "").strip():
                return
            h = self.history()
            h.append({"q": question.strip()[:2000], "a": answer.strip()[:4000], "kind": kind,
                      "ts": time.time(), "target_id": self.active.get("target_id", "")})
            self.state["history"] = h[-HISTORY_KEEP:]
            self.save()

    def clear(self) -> None:
        with self._lock:
            self._archive_active()
            self.state = {"active": {}, "history": [], "cleared": True}
            self.save()

    def forget_path(self, path: str) -> None:
        """The active target's file was deleted."""
        with self._lock:
            if self.active.get("path") == str(Path(path).resolve()) or self.active.get("path") == path:
                self.state = {"active": {}, "history": [], "cleared": False}
                self.save()

    # --- prompt pieces ------------------------------------------------
    def target_block(self, budget: int = TARGET_BUDGET) -> str:
        a = self.active
        if not a:
            return ""
        if a.get("kind") == "image":
            head = (f"=== Active Scanned Image ({a.get('name')}) · target {a.get('target_id', '')} · "
                    f"sha256 {a.get('sha256', '')[:16]}… ===")
            return head + "\n" + image_evidence_block(a, budget)
        return (f"=== REA Report for Active Target ({a.get('name')}) ===\n"
                + file_evidence_block(a, budget))

    def history_block(self, turns: int = HISTORY_PROMPT_TURNS, budget: int = HISTORY_BUDGET) -> str:
        tid = self.active.get("target_id", "")
        h = [t for t in self.history() if not tid or t.get("target_id", tid) == tid][-turns:]
        if not h:
            return ""
        lines: list[str] = []
        used = 0
        for t in reversed(h):   # newest first when trimming, printed oldest first
            item = (f"User: {clip_text(t['q'], TURN_Q_CHARS)}\n"
                    f"Magic: {clip_text(t['a'], TURN_A_CHARS)}")
            if used + len(item) > budget:
                break
            lines.insert(0, item)
            used += len(item)
        return ("=== Earlier in this REA thread (same target) ===\n" + "\n\n".join(lines)) if lines else ""


def build_followup_prompt(session: ReaSession, question: str, extra_parts: Optional[list[str]] = None,
                          *, target_budget: int = TARGET_BUDGET, history_budget: int = HISTORY_BUDGET,
                          extra_budget: int = EXTRA_BUDGET) -> str:
    blocks = []
    tb = session.target_block(target_budget)
    if tb:
        blocks.append(tb)
    used = 0
    for part in extra_parts or []:
        if not part:
            continue
        room = extra_budget - used
        if room < 200:
            break
        piece = clip_text(part, room)
        blocks.append(piece)
        used += len(piece)
    hb = session.history_block(budget=history_budget)
    if hb:
        blocks.append(hb)
    if not tb:
        blocks.insert(0, "(No active target file is currently loaded in REA Mode.)")
    return "\n\n".join(blocks) + f"\n\nUser REA question (a follow-up about the active target unless it says otherwise):\n{question}"


def grounded_system_prompt(session: ReaSession, *, has_web: bool = False) -> str:
    a = session.active
    base = ("You are Magic operating in REA Mode (Reverse Engineering Assistant, powered by rea.tools MCP + "
            "JADX + static analyzers" + (" + live internet search" if has_web else "") + "). ")
    if not a:
        return base + ("No target is loaded. Answer the reverse-engineering question concisely and suggest "
                       "uploading a file or scanning an image if the question needs one.")
    name = a.get("name", "the target")
    rules = (
        f"The ACTIVE TARGET is {name}. Every question in this thread is about that target unless the user "
        "explicitly names something else -- 'it', 'this', 'that', 'here', 'the text', 'the code' all refer to it. "
        "Stay strictly anchored to the target evidence and the earlier turns of this thread below; do NOT drift "
        "into general chat, invent details, or answer about a different file/image. "
        "Quote exact strings, names, numbers and codes from the evidence. "
        "If the user clearly changes topic away from the target, answer in one or two lines and remind them "
        f"the active target is still {name} (say `clear` to reset). "
    )
    if a.get("kind") == "image":
        rules += (
            "The target is a SCANNED IMAGE: your only knowledge of it is the vision summary, the verbatim OCR "
            "text, detected codes and any later close looks below. If the question asks about a visual detail "
            "that this evidence does not cover, say plainly that it is not visible/legible in the scan (or ask "
            "for a closer photo) -- never guess what the image shows."
        )
    else:
        rules += (
            "Cite concrete package/class names, permissions, certificates, SHA-256 digests, exported components, "
            "strings/URLs, or decompiled code from the evidence. If a detail isn't in the current REA output, state "
            "which REA command chip (e.g. `decompile <Class>`, `classes <query>`, `strings`, `resources`, "
            "`hardening`, `exports`, or `search <query>`) will extract it."
        )
    if has_web:
        rules += (" Use the Live Internet Search Results only for facts about the target's packages, domains, "
                  "CVEs or components, and cite them.")
    return base + rules
