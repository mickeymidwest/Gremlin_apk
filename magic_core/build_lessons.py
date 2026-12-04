"""Stack lessons registry backed by `lessons.md`.

Detects relevant stacks from a build goal or target workspace files and injects
the matching lessons into builder/fixer prompts.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

_SECTION_RE = re.compile(r"^##\s+\[([^\]]+)\]\s*(.*?)\s*$", re.MULTILINE)


_CSS_GOAL_KEYWORDS = (
    "css",
    "theme",
    "themes",
    "branding",
    "branding.xml",
    "customcss",
    "custom css",
    "stylesheet",
    "ui color",
    "ui colors",
    "ui colour",
    "ui colours",
    "accent color",
    "accent colour",
    "jellyfin-web",
)
_UI_COLOR_RE = re.compile(r"\bui\b.*\b(?:colou?rs?|themes?|palette)\b|\b(?:colou?rs?|themes?|palette)\b.*\bui\b")


def detect_stacks(goal: str = "", root: Optional[str] = None) -> list[str]:
    """Infer matching stack tags (e.g. `jellyfin`, `css`, `dotnet`, `docker`, `python`)."""
    tags: list[str] = []
    hay = (goal or "").lower()

    def _add(tag: str) -> None:
        if tag not in tags:
            tags.append(tag)

    has_css_kw = any(k in hay for k in _CSS_GOAL_KEYWORDS) or bool(_UI_COLOR_RE.search(hay))
    if has_css_kw:
        _add("css")
        if any(k in hay for k in ("branding.xml", "customcss", "custom css", "jellyfin-web")):
            _add("jellyfin")

    if any(k in hay for k in ("jellyfin", "emby", "ihaswebpages", "baseplugin", "linkedalternateversions", "branding.xml", "jellyfin-web")):
        _add("jellyfin")
        if any(k in hay for k in ("ihaswebpages", "baseplugin", "linkedalternateversions", "plugin")) or not has_css_kw:
            _add("dotnet")
    if any(k in hay for k in ("dotnet", "c#", "csharp", ".csproj", "aspnet", "net9", "net8")):
        _add("dotnet")
    if any(k in hay for k in ("docker", "compose", "container", "dockerfile", "unarr", "robofuse")):
        _add("docker")
    if any(k in hay for k in ("python", "pytest", "pyproject", "fastapi", "flask")):
        _add("python")
    if any(k in hay for k in ("golang", "go.mod", "go test", "go build")):
        _add("go")
    if any(k in hay for k in ("rust", "cargo", "crate")):
        _add("rust")
    if any(k in hay for k in ("cmake", "makefile", "gcc", "g++", "clang", "c++", "cpp")):
        _add("c")
        _add("cpp")

    if root:
        rp = Path(root)
        if rp.is_dir():
            for p in rp.rglob("*"):
                if not p.is_file():
                    continue
                parts_low = {part.lower() for part in p.parts}
                if parts_low & {".git", "bin", "obj", "node_modules", "venv", ".venv", "target", "build"}:
                    continue
                name_low = p.name.lower()
                if name_low.endswith(".csproj") or name_low.endswith(".cs") or name_low.endswith(".sln"):
                    _add("dotnet")
                    try:
                        txt = p.read_text(errors="ignore")[:8000].lower()
                        if "jellyfin" in txt or "mediabrowser" in txt:
                            _add("jellyfin")
                    except OSError:
                        pass
                elif name_low.endswith(".css"):
                    _add("css")
                elif name_low == "branding.xml":
                    _add("css")
                    try:
                        txt = p.read_text(errors="ignore")[:8000].lower()
                        if "customcss" in txt or "jellyfin" in txt or "brandingoptions" in txt:
                            _add("jellyfin")
                    except OSError:
                        pass
                elif name_low == "go.mod" or name_low.endswith(".go"):
                    _add("go")
                elif name_low == "cargo.toml" or name_low.endswith(".rs"):
                    _add("rust")
                elif name_low in ("cmakelists.txt", "makefile") or name_low.endswith((".c", ".h")):
                    _add("c")
                elif name_low.endswith((".cpp", ".cc", ".cxx", ".hpp")):
                    _add("cpp")
                    _add("c")
                elif name_low in ("pyproject.toml", "requirements.txt") or name_low.endswith(".py"):
                    _add("python")
                elif name_low == "dockerfile" or name_low.startswith("docker-compose") or name_low == "compose.yaml":
                    _add("docker")

    return tags


def load_stack_lessons(
    magic_root: str,
    goal: str = "",
    root: Optional[str] = None,
    *,
    max_chars: int = 5000,
) -> str:
    """Read `<magic_root>/lessons.md` and return matching stack guidance, or ''."""
    stacks = set(detect_stacks(goal, root))
    if not stacks:
        return ""

    candidates = [
        Path(magic_root) / "lessons.md",
        Path(__file__).resolve().parent.parent / "lessons.md",
    ]
    lessons_path = next((p for p in candidates if p.is_file()), None)
    if lessons_path is None:
        return ""

    try:
        raw = lessons_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""

    matches = list(_SECTION_RE.finditer(raw))
    if not matches:
        return ""

    scored_blocks: list[tuple[int, int, str]] = []
    for idx, m in enumerate(matches):
        sec_tags = {t.strip().lower() for t in m.group(1).split(",") if t.strip()}
        overlap = len(sec_tags & stacks)
        if not (overlap or "general" in sec_tags):
            continue
        start = m.start()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw)
        block = raw[start:end].strip()
        if block:
            scored_blocks.append((-overlap, idx, block))

    if not scored_blocks:
        return ""
    scored_blocks.sort(key=lambda item: (item[0], item[1]))
    combined = "\n\n".join(block for _, _, block in scored_blocks)
    return combined[:max_chars].strip()
