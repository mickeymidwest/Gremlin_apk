"""Safe Skill Card Inspector & Trash Scrapper for `data/skills/`.

Reads live/draft cards directly under `data/skills/` and retired/failed
cards under `data/skills/_deprecated/`, while keeping `data/skills/.trash/`
as an undoable quarantine folder (never permanent `rm` during single-tap
or bulk scrap).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import time
from typing import Any, Iterable, Optional
import uuid

import yaml

from .store import invalidate_skills_cache, slug as _slug

TRASH_DIR_NAME = ".trash"
DEPRECATED_DIR_NAME = "_deprecated"
MANIFEST_NAME = ".restore_manifest.json"
MAX_CONTENT_CHARS = 2400

_PASSED_STATUSES = frozenset({"active", "live", "accepted", "verified", "passed"})
_FAILED_STATUSES = frozenset({"deprecated", "rejected", "failed", "demoted"})


def normalize_skill_status(raw_status: Any, *, in_deprecated_dir: bool = False) -> str:
    """Map raw YAML `status` to `'passed'`, `'failed'`, or `'draft'`."""
    raw = str(raw_status or "").strip().lower()
    if raw in _FAILED_STATUSES or (in_deprecated_dir and raw not in _PASSED_STATUSES):
        return "failed"
    if raw in _PASSED_STATUSES:
        return "passed"
    return "draft"


def _skills_root(project_root: str | Path) -> Path:
    return Path(project_root) / "data" / "skills"


def _trash_root(skills_dir: Path) -> Path:
    return skills_dir / TRASH_DIR_NAME


def _validate_skill_id(skill_id: str) -> str:
    raw = str(skill_id or "").strip()
    if not raw or "\x00" in raw or "\\" in raw:
        raise ValueError("invalid skill_id")
    parts = [p for p in raw.replace("\\", "/").split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise ValueError("path traversal in skill_id")
    if raw.startswith("/") or raw.startswith("~"):
        raise ValueError("absolute path not allowed in skill_id")
    if ".." in raw:
        raise ValueError("path traversal in skill_id")
    return raw


def _ensure_within(base_dir: Path, candidate: Path) -> Path:
    resolved_base = base_dir.resolve()
    resolved_cand = candidate.resolve()
    if resolved_cand != resolved_base and resolved_base not in resolved_cand.parents:
        raise ValueError("path escapes skills directory")
    return resolved_cand


def _infer_category(data: dict[str, Any], name: str) -> str:
    prov = " ".join(str(x) for x in (data.get("provenance") or []))
    text = f"{name} {data.get('trigger_when') or ''} {prov}".lower()
    if "fuzz" in text or "clang" in text or "libfuzzer" in text:
        return "cfuzz"
    if "gradle" in text or "android" in text or "kotlin" in text or "apk" in text:
        return "android"
    if "pytest" in text or "pybug" in text or "python" in text:
        return "pybugs"
    dest = str(data.get("destination") or "").strip().lower()
    if dest and dest != "card":
        return dest
    return "general"


def _format_card_content(raw_text: str, data: dict[str, Any]) -> tuple[str, str]:
    purpose = str(data.get("purpose") or "").strip()
    proc = data.get("procedure") or []
    first_step = str(proc[0]).strip() if isinstance(proc, list) and proc else ""
    preview = purpose or first_step or "No description"
    if first_step and purpose and first_step.lower() not in purpose.lower():
        preview = f"{purpose} — {first_step}"
    preview = " ".join(preview.split())[:160]
    content = (raw_text or "").strip()
    if len(content) > MAX_CONTENT_CHARS:
        content = content[: MAX_CONTENT_CHARS - 20].rstrip() + "\n... (truncated)"
    return preview, content


def _iter_card_paths(skills_dir: Path) -> Iterable[tuple[Path, bool]]:
    """Yield `(path, in_deprecated_dir)` for YAML cards, strictly skipping `.trash/`."""
    if not skills_dir.is_dir():
        return []
    found: list[tuple[Path, bool]] = []
    for p in sorted(skills_dir.glob("*.yaml")):
        if p.is_file():
            found.append((p, False))
    dep_dir = skills_dir / DEPRECATED_DIR_NAME
    if dep_dir.is_dir():
        for p in sorted(dep_dir.glob("*.yaml")):
            if p.is_file():
                found.append((p, True))
    return found


def _parse_card(path: Path, skills_dir: Path, *, in_deprecated_dir: bool) -> Optional[dict[str, Any]]:
    try:
        raw_text = path.read_text(encoding="utf-8", errors="replace")
        stat = path.stat()
    except OSError:
        return None
    try:
        parsed = yaml.safe_load(raw_text) or {}
    except yaml.YAMLError:
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}

    rel = str(path.relative_to(skills_dir)).replace(os.sep, "/")
    raw_id = str(parsed.get("id") or "").strip()
    # Keep a filesystem-unique canonical id cleanly resolvable for DELETE/restore
    canon_id = f"{DEPRECATED_DIR_NAME}__{path.name}" if in_deprecated_dir else path.name
    raw_status = str(parsed.get("status") or ("deprecated" if in_deprecated_dir else "candidate")).strip()
    norm_status = normalize_skill_status(raw_status, in_deprecated_dir=in_deprecated_dir)
    title = str(parsed.get("name") or path.stem).strip()

    rec = parsed.get("record")
    if not isinstance(rec, dict):
        rec = {}
    wins = int(rec.get("wins") or 0)
    losses = int(rec.get("losses") or 0)
    deltas = [
        float(d) for d in (rec.get("score_deltas") or [])
        if isinstance(d, (int, float))
    ]
    avg_score: Optional[float] = round(sum(deltas) / len(deltas), 3) if deltas else None
    preview, content = _format_card_content(raw_text, parsed)

    return {
        "id": canon_id,
        "yaml_id": raw_id,
        "filename": rel,
        "title": title,
        "status": norm_status,
        "raw_status": raw_status,
        "category": _infer_category(parsed, title),
        "pass_count": wins,
        "fail_count": losses,
        "score": avg_score,
        "chars": len(raw_text),
        "updated_at": float(stat.st_mtime),
        "preview": preview,
        "content": content,
        "_path": path,
    }


def _scan_all_cards(skills_dir: Path) -> list[dict[str, Any]]:
    cards: list[dict[str, Any]] = []
    for path, in_dep in _iter_card_paths(skills_dir):
        card = _parse_card(path, skills_dir, in_deprecated_dir=in_dep)
        if card is not None:
            cards.append(card)
    return cards


def _trashed_count(skills_dir: Path) -> int:
    tdir = _trash_root(skills_dir)
    if not tdir.is_dir():
        return 0
    return sum(1 for p in tdir.glob("*.yaml") if p.is_file())


def compute_counts(cards: list[dict[str, Any]], skills_dir: Path) -> dict[str, int]:
    passed = sum(1 for c in cards if c["status"] == "passed")
    failed = sum(1 for c in cards if c["status"] == "failed")
    draft = sum(1 for c in cards if c["status"] == "draft")
    return {
        "all": len(cards),
        "passed": passed,
        "failed": failed,
        "draft": draft,
        "trashed": _trashed_count(skills_dir),
    }


def _strip_internal(card: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in card.items() if not k.startswith("_")}


def list_skills(
    project_root: str | Path,
    *,
    status: str = "all",
    q: str = "",
) -> dict[str, Any]:
    """Scan `data/skills/` (including `_deprecated/`, excluding `.trash/`) and filter."""
    skills_dir = _skills_root(project_root)
    all_cards = _scan_all_cards(skills_dir)
    counts = compute_counts(all_cards, skills_dir)

    st_filter = str(status or "all").strip().lower()
    if st_filter not in ("all", "passed", "failed", "draft"):
        st_filter = "all"
    query = str(q or "").strip().lower()

    status_rank = {"failed": 0, "draft": 1, "passed": 2}
    filtered = []
    for card in all_cards:
        if st_filter != "all" and card["status"] != st_filter:
            continue
        if query:
            hay = f"{card['title']} {card['category']} {card['raw_status']} {card['preview']} {card['content']}".lower()
            if query not in hay:
                continue
        filtered.append(card)

    filtered.sort(
        key=lambda c: (
            status_rank.get(c["status"], 3),
            -float(c["updated_at"]),
            c["title"].lower(),
        )
    )
    return {
        "ok": True,
        "counts": counts,
        "items": [_strip_internal(c) for c in filtered],
    }


def _load_manifest(trash_dir: Path) -> dict[str, Any]:
    mpath = trash_dir / MANIFEST_NAME
    if not mpath.is_file():
        return {}
    try:
        data = json.loads(mpath.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_manifest(trash_dir: Path, manifest: dict[str, Any]) -> None:
    trash_dir.mkdir(parents=True, exist_ok=True)
    mpath = trash_dir / MANIFEST_NAME
    mpath.write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def _move_to_trash(card: dict[str, Any], skills_dir: Path, manifest: dict[str, Any]) -> None:
    src: Path = card["_path"]
    trash_dir = _trash_root(skills_dir)
    trash_dir.mkdir(parents=True, exist_ok=True)
    trash_name = card["id"] if card["id"].endswith(".yaml") else f"{card['id']}.yaml"
    dst = _ensure_within(trash_dir, trash_dir / trash_name)
    shutil.move(str(src), str(dst))
    manifest[card["id"]] = {
        "rel_path": card["filename"],
        "trash_name": trash_name,
        "yaml_id": card.get("yaml_id") or "",
    }


def _find_live_card(cards: list[dict[str, Any]], clean_id: str, skills_dir: Path) -> Optional[dict[str, Any]]:
    # Validate candidate relative path never escapes skills_dir
    _ensure_within(skills_dir, skills_dir / clean_id)
    for card in cards:
        if clean_id in (card["id"], card["filename"], card.get("yaml_id"), card["_path"].stem):
            return card
    return None


def scrap_skill(project_root: str | Path, skill_id: str) -> dict[str, Any]:
    """Move a single skill card into `data/skills/.trash/` so Undo works."""
    clean_id = _validate_skill_id(skill_id)
    skills_dir = _skills_root(project_root)
    all_cards = _scan_all_cards(skills_dir)
    match = _find_live_card(all_cards, clean_id, skills_dir)
    if match is None:
        raise LookupError(f"skill not found: {clean_id}")

    trash_dir = _trash_root(skills_dir)
    manifest = _load_manifest(trash_dir)
    _move_to_trash(match, skills_dir, manifest)
    _save_manifest(trash_dir, manifest)
    invalidate_skills_cache(skills_dir)

    remaining = _scan_all_cards(skills_dir)
    return {
        "ok": True,
        "scrapped": match["id"],
        "can_restore": True,
        "counts": compute_counts(remaining, skills_dir),
    }


def restore_skill(project_root: str | Path, skill_id: str) -> dict[str, Any]:
    """Restore a scrapped skill card from `data/skills/.trash/` back to `data/skills/`."""
    clean_id = _validate_skill_id(skill_id)
    skills_dir = _skills_root(project_root)
    trash_dir = _trash_root(skills_dir)
    _ensure_within(trash_dir, trash_dir / clean_id)

    manifest = _load_manifest(trash_dir)
    meta = manifest.get(clean_id)
    matched_key = clean_id
    if meta is None:
        for k, entry in manifest.items():
            if isinstance(entry, dict) and clean_id in (
                k, entry.get("trash_name"), entry.get("rel_path"), entry.get("yaml_id")
            ):
                meta = entry
                matched_key = k
                break

    src: Optional[Path] = None
    rel_path = ""
    if isinstance(meta, dict):
        rel_path = str(meta.get("rel_path") or "")
        tname = str(meta.get("trash_name") or "")
        if tname:
            cand = _ensure_within(trash_dir, trash_dir / tname)
            if cand.is_file():
                src = cand
    if src is None and trash_dir.is_dir():
        for name_try in (clean_id, f"{clean_id}.yaml", clean_id.replace("/", "__")):
            cand = _ensure_within(trash_dir, trash_dir / Path(name_try).name)
            if cand.is_file():
                src = cand
                break
    if src is None or not src.is_file():
        raise LookupError(f"scrapped skill not found: {clean_id}")

    if not rel_path:
        if src.name.startswith(f"{DEPRECATED_DIR_NAME}__"):
            rel_path = f"{DEPRECATED_DIR_NAME}/{src.name[len(DEPRECATED_DIR_NAME) + 2:]}"
        else:
            rel_path = src.name
    dst = _ensure_within(skills_dir, skills_dir / rel_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    manifest.pop(matched_key, None)
    _save_manifest(trash_dir, manifest)
    invalidate_skills_cache(skills_dir)

    all_cards = _scan_all_cards(skills_dir)
    return {
        "ok": True,
        "restored": matched_key,
        "counts": compute_counts(all_cards, skills_dir),
    }


def scrap_failed_skills(project_root: str | Path) -> dict[str, Any]:
    """Move all cards classified `'failed'` into `data/skills/.trash/`."""
    skills_dir = _skills_root(project_root)
    all_cards = _scan_all_cards(skills_dir)
    failed_cards = [c for c in all_cards if c["status"] == "failed"]
    if not failed_cards:
        return {
            "ok": True,
            "scrapped_count": 0,
            "scrapped_ids": [],
            "counts": compute_counts(all_cards, skills_dir),
        }

    trash_dir = _trash_root(skills_dir)
    manifest = _load_manifest(trash_dir)
    scrapped_ids: list[str] = []
    for card in failed_cards:
        _move_to_trash(card, skills_dir, manifest)
        scrapped_ids.append(card["id"])
    _save_manifest(trash_dir, manifest)
    invalidate_skills_cache(skills_dir)

    remaining = _scan_all_cards(skills_dir)
    return {
        "ok": True,
        "scrapped_count": len(scrapped_ids),
        "scrapped_ids": scrapped_ids,
        "counts": compute_counts(remaining, skills_dir),
    }


def _parse_procedure_steps(raw_proc: Any, fallback_text: str = "") -> list[str]:
    lines: list[str] = []
    if isinstance(raw_proc, list):
        for item in raw_proc:
            s = str(item or "").strip()
            if s:
                lines.append(s)
    elif isinstance(raw_proc, str) and raw_proc.strip():
        for ln in raw_proc.splitlines():
            cleaned = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", ln).strip()
            if cleaned:
                lines.append(cleaned)
    if not lines and fallback_text.strip():
        for ln in fallback_text.splitlines():
            cleaned = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", ln).strip()
            if cleaned:
                lines.append(cleaned)
    return lines[:12]


def create_skill(project_root: str | Path, payload: dict[str, Any]) -> dict[str, Any]:
    """Create a new YAML skill card in `data/skills/` from in-app authoring."""
    if not isinstance(payload, dict):
        raise ValueError("JSON object required")

    raw_title = str(payload.get("title") or payload.get("name") or "").strip()
    raw_purpose = str(payload.get("purpose") or "").strip()
    raw_trigger = str(payload.get("trigger_when") or payload.get("trigger") or "").strip()
    raw_matcher = str(payload.get("trigger_matcher") or "").strip() or None
    raw_proc = payload.get("procedure") if "procedure" in payload else payload.get("steps")
    raw_status = str(payload.get("status") or "active").strip().lower()

    steps = _parse_procedure_steps(raw_proc, fallback_text=raw_purpose)
    purpose = raw_purpose or (steps[0] if steps else "")
    if not purpose and not steps:
        raise ValueError("Skill purpose or steps are required")
    if not steps:
        steps = [purpose]

    base_name = _slug(raw_title or purpose[:48])
    if not base_name or base_name == "unnamed-skill":
        if not raw_title and not purpose:
            raise ValueError("Skill title or purpose is required")
        base_name = _slug(purpose[:40])

    trigger_when = raw_trigger or f"When working on {base_name.replace('-', ' ')}"
    yaml_status = "candidate" if raw_status in ("draft", "candidate", "pending") else "active"

    skills_dir = _skills_root(project_root)
    skills_dir.mkdir(parents=True, exist_ok=True)

    card_name = base_name
    target_path = _ensure_within(skills_dir, skills_dir / f"{card_name}.yaml")
    suffix = 2
    while target_path.exists():
        card_name = f"{base_name}-{suffix}"
        target_path = _ensure_within(skills_dir, skills_dir / f"{card_name}.yaml")
        suffix += 1

    card_id = "skill_" + uuid.uuid4().hex[:8]
    now_ts = time.time()
    ordered = {
        "id": card_id,
        "name": card_name,
        "status": yaml_status,
        "destination": "card",
        "council_reviewed": True,
        "purpose": purpose,
        "trigger_when": trigger_when,
        "trigger_matcher": raw_matcher,
        "procedure": steps,
        "supersedes": None,
        "provenance": ["app"],
        "created": now_ts,
        "record": {
            "uses": 0,
            "wins": 0,
            "losses": 0,
            "score_deltas": [],
            "last_used_battle": None,
            "battles_available": 0,
        },
    }
    tmp_path = target_path.with_suffix(f".{os.getpid()}.yaml.tmp")
    try:
        tmp_path.write_text(yaml.safe_dump(ordered, sort_keys=False, width=88), encoding="utf-8")
        tmp_path.replace(target_path)
    finally:
        tmp_path.unlink(missing_ok=True)

    invalidate_skills_cache(skills_dir)
    all_cards = _scan_all_cards(skills_dir)
    created_card = _parse_card(target_path, skills_dir, in_deprecated_dir=False)
    return {
        "ok": True,
        "skill": _strip_internal(created_card) if created_card else {"id": f"{card_name}.yaml", "title": card_name, "status": normalize_skill_status(yaml_status)},
        "counts": compute_counts(all_cards, skills_dir),
    }
