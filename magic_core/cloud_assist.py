"""Opt-in cloud coding assist: patch review routing + stuck-loop escalation.

Local-first. Everything is gated by ``cloud_coding_config`` (SQLite
controls_state):

    {"mode": "off" | "assist" | "review_only",   # default "off"
     "provider": "auto" | "venice",              # default "auto"
     "allow_zoids": false}                       # default false

* review_only / assist: self-edit + /build patch review goes to the cloud
  coding head instead of swapping Gemma 4 out for the local 14B reviewers;
  an unreachable cloud reviewer falls back to the local reviewer (review.py).
* assist: when the local coder fails 2 consecutive deterministic verifications
  in a /fix or /build battle, ONE bounded cloud turn proposes a unified diff
  (from a compact redacted traceback + redacted file slices); it is applied,
  verified with the same deterministic check, reverted if it fails, and
  harvested to data/lora_exemplars.jsonl (source="cloud_assist",
  verified=True) only if it passes.
* Nightly Zoids battles stay local-only unless allow_zoids is true AND
  ZOID_ALLOW_CLOUD=1 is set in the environment.
"""
from __future__ import annotations

import asyncio
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional

from . import provider_keys

CONFIG_KEY = "cloud_coding_config"
MODES = ("off", "assist", "review_only")
PROVIDER_CHOICES = ("auto",) + tuple(provider_keys.PROVIDERS)
DEFAULT_CONFIG = {"mode": "off", "provider": "auto", "allow_zoids": False}

ESCALATION_TIMEOUT_S = 120.0
ESCALATION_MAX_TOKENS = 3000
_SIGNAL_CHARS = 4000
_SLICE_TOTAL_CHARS = 12000
_SLICE_RADIUS = 40
_MAX_FILES = 4


# ------------------------------------------------------------------ config

def validate_config(raw: Any, base: Optional[dict] = None) -> dict:
    cfg = dict(base or DEFAULT_CONFIG)
    if not isinstance(raw, dict):
        return cfg
    if "mode" in raw:
        mode = str(raw["mode"] or "").strip().lower()
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        cfg["mode"] = mode
    if "provider" in raw:
        prov = str(raw["provider"] or "").strip().lower()
        if prov not in PROVIDER_CHOICES:
            raise ValueError(f"provider must be one of {PROVIDER_CHOICES}")
        cfg["provider"] = prov
    if "allow_zoids" in raw:
        cfg["allow_zoids"] = raw["allow_zoids"] is True
    return cfg


def get_config(root: Optional[str | Path] = None) -> dict:
    try:
        from . import state_db
        saved = state_db.get_state_db(root).load_controls_state().get(CONFIG_KEY)
    except Exception:
        saved = None
    try:
        return validate_config(saved)
    except ValueError:
        return dict(DEFAULT_CONFIG)


def set_config(root: Optional[str | Path], patch: dict) -> dict:
    cfg = validate_config(patch, base=get_config(root))
    from . import state_db
    state_db.get_state_db(root).save_controls_patch({CONFIG_KEY: cfg})
    return cfg


# ------------------------------------------------------------------ heads

def is_cloud_head(name: Optional[str]) -> bool:
    return any(p.head == name for p in provider_keys.PROVIDERS.values())


def provider_for_head(name: str) -> Optional[str]:
    for p in provider_keys.PROVIDERS.values():
        if p.head == name:
            return p.name
    return None


def configured_heads(registry, cfg: dict) -> list[str]:
    """Cloud head names usable right now, in provider-preference order."""
    names = (list(provider_keys.PROVIDERS) if cfg.get("provider", "auto") == "auto"
             else [cfg["provider"]])
    out = []
    for n in names:
        p = provider_keys.PROVIDERS.get(n)
        if p is None:
            continue
        try:
            if registry.get(p.head) is not None:
                out.append(p.head)
        except Exception:
            continue
    return out


def review_heads(registry, root: Optional[str | Path] = None, cfg: Optional[dict] = None) -> list[str]:
    cfg = cfg or get_config(root)
    if cfg.get("mode") not in ("review_only", "assist"):
        return []
    return configured_heads(registry, cfg)


LOCAL_REVIEW_FALLBACKS = ("qwen2.5-coder-14b", "qwen2.5-14b")


def local_review_fallback(registry, exclude: tuple = ()) -> Optional[str]:
    for n in LOCAL_REVIEW_FALLBACKS:
        if n in exclude:
            continue
        try:
            if registry.get(n) is not None:
                return n
        except Exception:
            continue
    return None


def escalation_enabled(registry, root: Optional[str | Path] = None, *, zoid: bool = False,
                       cfg: Optional[dict] = None) -> bool:
    cfg = cfg or get_config(root)
    if cfg.get("mode") != "assist":
        return False
    if zoid and not (cfg.get("allow_zoids") is True and os.environ.get("ZOID_ALLOW_CLOUD") == "1"):
        return False
    return bool(configured_heads(registry, cfg))


# ------------------------------------------------------------------ escalation

_PY_TB_RE = re.compile(r'File "([^"]+)", line (\d+)')
_PATH_LINE_RE = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*[\w.-]+\.(?:py|js|ts|kt|java|c|h|cc|cpp|rs|go|sh|rb))"
                           r":(\d+)")


def _compact_signal(signal: str) -> str:
    lines = [ln for ln in (signal or "").splitlines() if ln.strip()]
    text = "\n".join(lines[-60:])
    return text[-_SIGNAL_CHARS:]


def _changed_files(repo: Path) -> list[str]:
    try:
        r = subprocess.run(["git", "-C", str(repo), "diff", "--name-only", "HEAD"],
                           capture_output=True, text=True, timeout=10)
        return [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
    except Exception:
        return []


def file_slices(repo: str | Path, signal: str, *, root: Optional[str | Path] = None) -> str:
    """Redacted slices of the files the failure points at (± _SLICE_RADIUS
    lines around each referenced line), then recently changed files."""
    repo = Path(repo).resolve()
    wanted: dict[str, list[int]] = {}

    def _add(raw: str, line: Optional[int]):
        p = Path(raw)
        if p.is_absolute():
            try:
                p = p.resolve().relative_to(repo)
            except ValueError:
                return                      # outside the battle repo: never shipped
        rel = str(p)
        if rel.startswith("..") or not (repo / rel).is_file():
            return
        wanted.setdefault(rel, [])
        if line:
            wanted[rel].append(line)

    for m in _PY_TB_RE.finditer(signal or ""):
        _add(m.group(1), int(m.group(2)))
    for m in _PATH_LINE_RE.finditer(signal or ""):
        _add(m.group(1), int(m.group(2)))
    for rel in _changed_files(repo):
        _add(rel, None)

    parts: list[str] = []
    used = 0
    for rel, lines in list(wanted.items())[:_MAX_FILES]:
        try:
            src = (repo / rel).read_text(errors="replace").splitlines()
        except OSError:
            continue
        if lines:
            keep: set[int] = set()
            for ln in lines:
                keep.update(range(max(1, ln - _SLICE_RADIUS), min(len(src), ln + _SLICE_RADIUS) + 1))
            nums = sorted(keep)
        else:
            nums = list(range(1, min(len(src), 2 * _SLICE_RADIUS) + 1))
        body = "\n".join(f"{n:>5}| {src[n - 1]}" for n in nums)
        chunk = f"--- {rel} (lines {nums[0] if nums else 0}-{nums[-1] if nums else 0} of {len(src)})\n{body}"
        if used + len(chunk) > _SLICE_TOTAL_CHARS:
            chunk = chunk[: max(0, _SLICE_TOTAL_CHARS - used)]
        if not chunk:
            break
        parts.append(chunk)
        used += len(chunk)
    return provider_keys.redact_outbound_secrets("\n\n".join(parts), root=root)


_ESC_SYSTEM = (
    "You are a senior engineer unblocking a local coding agent whose fix keeps "
    "failing verification. Reply with exactly ONE unified diff in a ```diff fenced "
    "block, paths relative to the repository root (a/ and b/ prefixes are fine). "
    "Change only what is needed to make the failing check pass. Never weaken, skip "
    "or delete tests. No prose outside the fence.")

_PLAN_ESC_SYSTEM = (
    "You are a senior engineer helping a local coding agent plan a fix. "
    "Write a concise, concrete plan specifying: Root cause (1 line), "
    "Symbols/files to touch (exact names/paths), Verification test (exact test), "
    "and 3-6 numbered steps (Step 1 reads/inspects before editing). "
    "No code blocks, no prose outside the plan.")

_DIAG_ESC_SYSTEM = (
    "You are a senior engineer diagnosing a first test/verification failure for a "
    "local coding agent. In <= 6 concise lines, state the exact root cause, which "
    "symbol/file needs changing, and what the local agent should edit next. "
    "Do NOT write a full patch or touch tests.")

_DIFF_FENCE_RE = re.compile(r"```(?:diff|patch)?\s*\n(.*?)```", re.S)


def extract_diff(text: str) -> str:
    m = _DIFF_FENCE_RE.search(text or "")
    diff = (m.group(1) if m else (text or "")).strip("\n")
    if "+++ " not in diff or "--- " not in diff:
        return ""
    return diff + "\n"


def _git_apply(repo: Path, diff: str, *, reverse: bool = False) -> tuple[bool, str, list[str]]:
    for strip in ("-p1", "-p0"):
        base = ["git", "apply", strip, "--whitespace=nowarn"] + (["-R"] if reverse else [])
        chk = subprocess.run(base + ["--check", "-"], cwd=str(repo), input=diff,
                             capture_output=True, text=True, timeout=30)
        if chk.returncode == 0:
            r = subprocess.run(base + ["-"], cwd=str(repo), input=diff,
                               capture_output=True, text=True, timeout=30)
            return r.returncode == 0, (r.stderr or "").strip(), [strip]
    return False, (chk.stderr or "patch does not apply").strip()[:400], []


def _touches_tests_only_by_deletion(diff: str) -> bool:
    """A diff that deletes a test file or only removes test lines is refused."""
    if re.search(r"^\+\+\+ /dev/null", diff, re.M) and re.search(r"^--- a?/?\S*test", diff, re.M):
        return True
    return False


class Escalator:
    """Single-use (per /fix or /build step) cloud escalation turn. Called from
    the battle thread as ``escalator(task_prompt, signal, repo, check)``."""

    def __init__(self, registry, root: Optional[str | Path], *, purpose: str,
                 loop: Optional[asyncio.AbstractEventLoop] = None, uses: int = 1,
                 cfg: Optional[dict] = None):
        self.registry = registry
        self.root = root
        self.purpose = purpose
        self.loop = loop
        self.uses_left = int(uses)
        self.plan_uses_left = 1
        self.diagnose_uses_left = 1
        self.cfg = cfg or get_config(root)
        self.log: list[dict] = []

    def _head(self):
        heads = configured_heads(self.registry, self.cfg)
        if not heads:
            return None, None
        return heads[0], self.registry.get(heads[0])

    def _call(self, backend, prompt: str, *, system: str = _ESC_SYSTEM,
              max_tokens: int = ESCALATION_MAX_TOKENS):
        coro = backend.generate(prompt, system=system, max_tokens=max_tokens,
                                temperature=0.2)
        if self.loop is not None and self.loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
            return fut.result(timeout=ESCALATION_TIMEOUT_S + 10)
        return asyncio.run(asyncio.wait_for(coro, timeout=ESCALATION_TIMEOUT_S + 10))

    def plan(self, context: str, system: str = _PLAN_ESC_SYSTEM) -> str:
        """Optional Venice/cloud planning draft for multi-file or complex tasks.
        Never raises; returns '' if unavailable or exhausted."""
        if self.plan_uses_left <= 0:
            return ""
        head, backend = self._head()
        if backend is None:
            return ""
        self.plan_uses_left -= 1
        red = lambda t: provider_keys.redact_outbound_secrets(t, root=self.root)  # noqa: E731
        try:
            r = self._call(backend, red(context)[:6000], system=system or _PLAN_ESC_SYSTEM, max_tokens=700)
        except Exception:
            return ""
        if not getattr(r, "ok", False):
            return ""
        text = (getattr(r, "text", "") or "").strip()
        self.log.append({"kind": "plan", "head": head, "ok": bool(text)})
        return text

    def diagnose(self, task_prompt: str, signal: str, repo: str | Path) -> str:
        """Optional Venice/cloud first-failure diagnosis so the local model
        executes the fix sharper on the next turn. Never raises."""
        if self.diagnose_uses_left <= 0:
            return ""
        head, backend = self._head()
        if backend is None:
            return ""
        self.diagnose_uses_left -= 1
        red = lambda t: provider_keys.redact_outbound_secrets(t, root=self.root)  # noqa: E731
        compact = red(_compact_signal(signal))
        slices = file_slices(repo, signal, root=self.root)
        prompt = (
            f"Task:\n{red(task_prompt)[:1600]}\n\n"
            f"First verification failure:\n{compact}\n\n"
            f"Relevant source:\n{slices or '(none found)'}\n\n"
            "Diagnose the root cause and exact edit needed."
        )
        try:
            r = self._call(backend, prompt, system=_DIAG_ESC_SYSTEM, max_tokens=600)
        except Exception:
            return ""
        if not getattr(r, "ok", False):
            return ""
        text = (getattr(r, "text", "") or "").strip()
        self.log.append({"kind": "diagnose", "head": head, "ok": bool(text)})
        return text

    def __call__(self, task_prompt: str, signal: str, repo: str | Path,
                 check: Callable[[], tuple[bool, str]]) -> dict:
        res: dict[str, Any] = {"attempted": False, "applied": False, "verified": False,
                               "head": None, "detail": "", "diff": ""}
        if self.uses_left <= 0:
            res["detail"] = "cloud escalation already used for this task"
            return res
        head, backend = self._head()
        if backend is None:
            res["detail"] = "no cloud coding head configured"
            return res
        self.uses_left -= 1
        res["attempted"] = True
        res["head"] = head
        repo = Path(repo)
        red = lambda t: provider_keys.redact_outbound_secrets(t, root=self.root)  # noqa: E731
        compact = red(_compact_signal(signal))
        slices = file_slices(repo, signal, root=self.root)
        prompt = (f"Task:\n{red(task_prompt)[:2000]}\n\n"
                  f"Failing deterministic check output (last lines):\n{compact}\n\n"
                  f"Relevant source (line-numbered slices):\n{slices or '(none found)'}\n\n"
                  "Return ONE unified diff that makes the check pass.")
        try:
            r = self._call(backend, prompt)
        except Exception as e:
            res["detail"] = red(f"cloud call failed: {type(e).__name__}: {e}")[:300]
            self.log.append(res)
            return res
        if not getattr(r, "ok", False):
            res["detail"] = red(f"cloud call failed: {getattr(r, 'error', '')}")[:300]
            self.log.append(res)
            return res
        diff = extract_diff(r.text)
        if not diff:
            res["detail"] = "cloud reply had no unified diff"
            self.log.append(res)
            return res
        if _touches_tests_only_by_deletion(diff):
            res["detail"] = "refused: cloud diff deletes a test file"
            self.log.append(res)
            return res
        ok, err, used = _git_apply(repo, diff)
        if not ok:
            res["detail"] = f"cloud diff did not apply: {err}"[:300]
            self.log.append(res)
            return res
        res["applied"] = True
        res["diff"] = diff
        try:
            passed, sig2 = check()
        except Exception as e:
            passed, sig2 = False, f"(verify raised: {type(e).__name__}: {e})"
        if not passed:
            _git_apply(repo, diff, reverse=True)
            res["applied"] = False
            res["detail"] = "cloud diff applied but verification still fails (reverted): " + (sig2 or "")[:300]
            self.log.append(res)
            return res
        res["verified"] = True
        res["detail"] = f"cloud diff from {head} applied and verified"
        try:
            from . import lora_dataset
            lora_dataset.save_exemplar(
                str(self.root or provider_keys._DEFAULT_ROOT),
                prompt=prompt, reply=f"```diff\n{diff}```", head=head, source="cloud_assist",
                mode=self.purpose, tags=["cloud_assist", self.purpose],
                extra_meta={"verified": True, "provider": provider_for_head(head)})
            res["harvested"] = True
        except Exception as e:
            res["harvested"] = False
            res["harvest_error"] = f"{type(e).__name__}"
        self.log.append(res)
        return res


def make_escalator(registry, root: Optional[str | Path], *, purpose: str,
                   loop: Optional[asyncio.AbstractEventLoop] = None,
                   zoid: bool = False) -> Optional[Escalator]:
    """An Escalator when cloud assist is enabled for this purpose, else None
    (callers pass None straight to run_battle -> fully local)."""
    try:
        cfg = get_config(root)
        if not escalation_enabled(registry, root, zoid=zoid, cfg=cfg):
            return None
        return Escalator(registry, root, purpose=purpose, loop=loop, cfg=cfg)
    except Exception:
        return None


def zoid_escalator(root: Optional[str | Path]) -> Optional[Escalator]:
    """Escalator for a nightly Zoids session, or None (the default). Requires
    cloud_coding_config.mode == "assist", allow_zoids is True AND
    ZOID_ALLOW_CLOUD=1 -- the zoid runner has no model registry, so it gets a
    cloud-heads-only one. Bounded: at most once per battle, and at most
    ZOID_CLOUD_MAX_ESCALATIONS (default 5) per nightly session."""
    if os.environ.get("ZOID_ALLOW_CLOUD") != "1":
        return None
    cfg = get_config(root)
    if cfg.get("allow_zoids") is not True or cfg.get("mode") != "assist":
        return None
    from .registry import ModelRegistry
    reg = ModelRegistry()
    reg.register_cloud_heads(str(root) if root else None)
    if not configured_heads(reg, cfg):
        return None
    try:
        cap = max(0, int(os.environ.get("ZOID_CLOUD_MAX_ESCALATIONS", "5")))
    except ValueError:
        cap = 5
    if cap == 0:
        return None
    return Escalator(reg, root, purpose="zoids", loop=None, uses=cap, cfg=cfg)
