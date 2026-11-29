"""The Hydra -- Magic's multi-head model roster + router (Magic 3.0 "Hydra").

Magic is the body; each HEAD is a model with a specialty -- the general
assistant, the uncensored roleplay voice, a deep reasoner, a heavy coder, the
tiny CPU classifier. The router picks the right head for a task.

A head is only AVAILABLE when it fits the hardware *right now* (VRAM for GPU
heads, free host RAM for CPU-lane / expert-offloaded heads). So a head too big
for today -- the MoE "deep" brain -- sits registered but DORMANT and lights up on
its own when the RAM/VRAM grows. No code change to grow Magic's brain; just
hardware. On an 8GB card only one GPU head is resident at a time
(vram.ensure_only), so the router is swap-cost-aware: it stays on the resident
head unless a task clearly pays for the swap. With more VRAM, heads co-reside and
routing becomes free.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

# task kind -> which head.kind serves it best (first match wins), always
# falling back to "general".
KIND_FOR_TASK = {
    "chat": ["general"],
    "private": ["uncensored", "general"],
    "code": ["code", "draft", "general"],
    "reason": ["reason", "general"],
    "review": ["reason", "general"],
    "classify": ["classify", "general"],
    "deep": ["deep", "reason", "general"],
}


import re as _re

_CODE_RE = _re.compile(
    r"(?i)```|\b(code|coding|script|function|func|method|class|bug|debug|error|traceback|"
    r"regex|refactor|compile|syntax|sql|query|bash|shell|python|javascript|typescript|kotlin|"
    r"rust|golang|\bgo\b|java|c\+\+|html|css|yaml|json|api|endpoint|docker|systemd)\b")
_REASON_RE = _re.compile(
    r"(?i)\b(why|how (does|do|would|can|should)|explain|analyze|analyse|compare|trade-?off|"
    r"prove|derive|design|architect|reason|think (through|about)|plan|strategy|implications|"
    r"pros and cons|step[-\s]by[-\s]step|walk me through|break (it|this) down)\b")
_DEEP_RE = _re.compile(
    r"(?i)\b(think (hard|deeply|carefully)|work (it|this) out|hard problem|complex|complicated|"
    r"thoroughly|in depth|deep dive|from first principles|rigorous|prove that|derive)\b")


def classify_task(message: str, private: bool = False) -> str:
    """Map a request to a task kind the router understands: private | code |
    deep | reason | chat. Cheap + deterministic (no model call). 'deep' is for
    genuinely hard / open-ended reasoning that earns the big head."""
    if private:
        return "private"
    m = (message or "").strip()
    if not m:
        return "chat"
    if _CODE_RE.search(m):
        return "code"
    if _DEEP_RE.search(m):
        return "deep"
    hard = _REASON_RE.search(m)
    if hard and len(m.split()) >= 25:
        return "deep"      # a long, reasoning-heavy ask -> the deep brain
    if hard:
        return "reason"
    return "chat"


@dataclass
class Head:
    name: str                 # the model/backend registry key
    specialty: str            # one-line human description
    kind: str                 # general|uncensored|reason|code|draft|classify|deep
    gpu: bool = True          # loads into VRAM (vs the CPU lane)
    footprint_mb: int = 0     # VRAM it needs resident (GPU heads)
    requires_ram_mb: int = 0  # free host RAM needed to run it (CPU / MoE offload)
    priority: int = 50        # tie-breaker; higher = preferred for its kind
    enabled: bool = True      # a disabled head is registered but never routed to
    note: str = ""
    # True = its RAM gate may count host RAM held by the resident GPU model,
    # because loading this head swaps that model out first (vram.ensure_only).
    # CPU-lane heads co-reside with the GPU model, so they never set this.
    ram_swappable: bool = False


DEEP_MODEL = "qwen3-30b-a3b"
# Effective host-RAM budget the 30B MoE deep head needs: MemAvailable plus
# whatever the resident (swapped-out-on-load) GPU model holds in host RAM.
# ONE gate shared by Hydra routing, /hydra, /deep and Private mode's
# _hydra_deep_ready(). Override: MAGIC_DEEP_MIN_RAM_MB.
DEEP_MIN_RAM_MB_DEFAULT = 14000

# Server-bound registry so no-arg default_heads() callers (e.g. Private mode's
# _hydra_deep_ready) still see the resident model's swappable host RAM.
_REGISTRY = None


def bind_registry(registry) -> None:
    global _REGISTRY
    _REGISTRY = registry


def deep_min_ram_mb() -> int:
    import os
    try:
        return max(0, int(os.environ.get("MAGIC_DEEP_MIN_RAM_MB", str(DEEP_MIN_RAM_MB_DEFAULT))))
    except ValueError:
        return DEEP_MIN_RAM_MB_DEFAULT


def _free_ram_mb() -> float:
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except Exception:
        pass
    return 0.0


def _file_mb(path: str) -> int:
    import os
    try:
        return int(os.path.getsize(path) // (1024 * 1024))
    except OSError:
        return 0


def swappable_ram_mb(registry=None) -> float:
    """Host RAM held by LOADED local GPU models that offload weights to system
    RAM (MoE experts via cpu_tensor_patterns/override_tensor, or partial
    n_gpu_layers). vram.ensure_only unloads them before a different GPU head
    loads, so that RAM is part of the new head's budget -- the RAM twin of
    vram.swappable_budget_mb. Estimate = GGUF file size minus its VRAM
    footprint. Mmap'd pages may already be partly inside MemAvailable, so this
    is an upper bound; DEEP_MIN_RAM_MB_DEFAULT is set with that in mind."""
    reg = registry if registry is not None else _REGISTRY
    if reg is None:
        return 0.0
    try:
        from . import vram
        total = 0
        for name, be in vram._local_gguf_backends(reg).items():
            if getattr(be, "_llm", None) is None:
                continue
            info = getattr(be, "info", None)
            offloads = bool(getattr(info, "cpu_tensor_patterns", None)
                            or getattr(info, "override_tensor", None)
                            or getattr(be, "n_gpu_layers", -1) not in (-1, None))
            if not offloads:
                continue
            fmb = _file_mb(str(getattr(be, "model_path", "") or vram._model_path(reg, name)))
            fp = int(getattr(info, "footprint_mb", 0) or 0)
            total += max(0, fmb - fp)
        return float(total)
    except Exception:
        return 0.0


def ram_budget_mb(free_ram_mb: Optional[float] = None, registry=None,
                  swappable_mb: Optional[float] = None) -> float:
    """Effective RAM for a swap-in GPU head: MemAvailable + swappable host RAM."""
    free = _free_ram_mb() if free_ram_mb is None else float(free_ram_mb)
    swap = swappable_ram_mb(registry) if swappable_mb is None else float(swappable_mb)
    return free + swap


def deep_ram_check(registry=None, free_ram_mb: Optional[float] = None,
                   swappable_mb: Optional[float] = None) -> tuple[bool, float, int]:
    """(ok, effective_budget_mb, need_mb) for the 30B deep head."""
    need = deep_min_ram_mb()
    budget = ram_budget_mb(free_ram_mb, registry=registry, swappable_mb=swappable_mb)
    return budget >= need, budget, need


def default_heads(free_ram_mb: Optional[float] = None, registry=None,
                  swappable_ram_mb_: Optional[float] = None) -> list[Head]:
    """The roster -- reflects the models actually on the box, plus the MoE deep
    slot, enabled when the effective RAM budget (free + swappable) can hold it.

    Swappable RAM is measured from `registry` when given; with no registry and
    no explicit free_ram_mb (a live reading) it falls back to the server-bound
    registry. An explicit free_ram_mb with no registry means "exactly this much"."""
    swap = swappable_ram_mb_
    if swap is None:
        if registry is not None:
            swap = swappable_ram_mb(registry)
        elif free_ram_mb is None:
            swap = swappable_ram_mb(None)
        else:
            swap = 0.0
    moe_enabled, _budget, deep_need = deep_ram_check(
        registry, free_ram_mb=free_ram_mb, swappable_mb=swap)
    heads = [
        # The live primary (MAGIC_PRIMARY_MODEL / models.yaml primary_model):
        # Gemma 4 26B-A4B MoE, attention on the GPU, most experts in host RAM.
        Head("gemma4-26b-a4b", "general assistant -- live primary (MoE, experts in RAM)",
             "general", footprint_mb=5800, priority=65),
        Head("qwen3.5-9b", "general assistant -- previous default voice",
             "general", footprint_mb=6600, priority=60),
        Head("qwen3.5-9b-abliterated", "uncensored -- private roleplay / companion",
             "uncensored", footprint_mb=6600, priority=60),
        Head("qwen2.5-14b", "deep reasoning / self-edit review",
             "reason", footprint_mb=7600, priority=55),
        Head("qwen2.5-coder-14b", "heavy coding",
             "code", footprint_mb=7600, priority=55),
        Head("qwen2.5-coder-3b-cpu", "fast code drafts (CPU lane)",
             "draft", gpu=False, requires_ram_mb=2200, priority=40),
        Head("qwen2.5-1.5b-cpu", "intent classifier (CPU lane)",
             "classify", gpu=False, requires_ram_mb=1500, priority=40),
        # The big MoE "deep" brain: 30B total / ~3B active, uncensored, experts
        # offloaded to host RAM. Enabled when the EFFECTIVE budget (MemAvailable
        # + the resident GPU model's swappable host RAM) reaches deep_min_ram_mb().
        # The old absolute "MemAvailable >= 24000" gate read ~23.1GB on the 31GiB
        # box because Gemma 4's experts were holding RAM it frees on swap.
        Head(DEEP_MODEL,
             "MoE deep brain -- 30B total / 3B active, uncensored, experts in RAM",
             "deep", footprint_mb=7800, requires_ram_mb=deep_need, priority=80,
             enabled=moe_enabled, ram_swappable=True,
             note=f"needs ~{deep_need}MB effective RAM (free + swappable)"),
    ]
    if registry is not None and hasattr(registry, "get"):
        for h in heads:
            be = registry.get(h.name)
            fp = getattr(getattr(be, "info", None), "footprint_mb", 0) or 0
            if fp:
                h.footprint_mb = int(fp)
    return heads


class Hydra:
    def __init__(self, heads: Optional[list[Head]] = None):
        self.heads = heads if heads is not None else default_heads()

    def by_name(self, name: str) -> Optional[Head]:
        for h in self.heads:
            if h.name == name:
                return h
        return None

    def _vram_budget(self, free_vram_mb: float, resident: Optional[str] = None,
                     swappable_vram_mb: float = 0.0) -> float:
        budget = float(free_vram_mb or 0.0) + float(swappable_vram_mb or 0.0)
        if resident and not swappable_vram_mb:
            res = self.by_name(resident)
            if res is not None and res.gpu and res.footprint_mb:
                budget += res.footprint_mb
        return budget

    @staticmethod
    def _ram_for(h: Head, free_ram_mb: float, swappable_ram_mb: float) -> float:
        return float(free_ram_mb) + (float(swappable_ram_mb or 0.0) if h.ram_swappable else 0.0)

    def available(self, free_vram_mb: float, free_ram_mb: float,
                  resident: Optional[str] = None,
                  swappable_vram_mb: float = 0.0,
                  swappable_ram_mb: float = 0.0) -> list[Head]:
        """Enabled heads that fit the hardware right now (counting swappable
        resident VRAM so an active 9B isn't marked unavailable by its own
        VRAM footprint, and swappable host RAM for swap-in heads)."""
        vram_budget = self._vram_budget(free_vram_mb, resident=resident,
                                        swappable_vram_mb=swappable_vram_mb)
        out = []
        for h in self.heads:
            if not h.enabled:
                continue
            if h.gpu and h.footprint_mb and h.footprint_mb > vram_budget:
                continue
            if h.requires_ram_mb and h.requires_ram_mb > self._ram_for(h, free_ram_mb, swappable_ram_mb):
                continue
            out.append(h)
        return out

    def route(self, task: str, free_vram_mb: float, free_ram_mb: float,
              resident: Optional[str] = None,
              swappable_vram_mb: float = 0.0,
              swappable_ram_mb: float = 0.0) -> Optional[Head]:
        """Best available head for a task. Swap-cost-aware on a one-at-a-time
        GPU: if the resident head already serves this task, stay put rather than
        pay a cold model load off the HDD."""
        avail = self.available(free_vram_mb, free_ram_mb, resident=resident,
                               swappable_vram_mb=swappable_vram_mb,
                               swappable_ram_mb=swappable_ram_mb)
        if not avail:
            return None
        wanted_kinds = KIND_FOR_TASK.get(task, ["general"])
        pool = []
        for k in wanted_kinds:
            pool = [h for h in avail if h.kind == k]
            if pool:
                break
        if not pool:
            pool = avail
        best = max(pool, key=lambda h: (h.priority, h.name))
        # swap-cost awareness: if the resident GPU head is in the acceptable pool
        # and the best pick isn't strictly its kind, keep the resident one.
        if resident:
            res = self.by_name(resident)
            if res in pool and res.kind == best.kind:
                return res
        return best

    def select(self, message: str, free_vram_mb: float, free_ram_mb: float,
               resident: Optional[str] = None, private: bool = False,
               swappable_vram_mb: float = 0.0,
               swappable_ram_mb: float = 0.0):
        """(task, head) -- what Magic would route this request to, on its own.
        This is the auto-router: no user command, no model name, just Magic
        picking the best head that fits. Returns the chosen Head (or None)."""
        task = classify_task(message, private=private)
        head = self.route(task, free_vram_mb, free_ram_mb, resident=resident,
                          swappable_vram_mb=swappable_vram_mb,
                          swappable_ram_mb=swappable_ram_mb)
        return task, head

    def report(self, free_vram_mb: Optional[float] = None,
               free_ram_mb: Optional[float] = None,
               resident: Optional[str] = None,
               swappable_vram_mb: float = 0.0,
               swappable_ram_mb: float = 0.0) -> list[dict]:
        """Status of every head -- for a /hydra endpoint and Magic's self-report."""
        vram_budget = (self._vram_budget(free_vram_mb, resident=resident,
                                         swappable_vram_mb=swappable_vram_mb)
                       if free_vram_mb is not None else None)
        rows = []
        for h in self.heads:
            fits = True
            if vram_budget is not None and h.gpu and h.footprint_mb:
                fits = fits and h.footprint_mb <= vram_budget
            if free_ram_mb is not None and h.requires_ram_mb:
                fits = fits and h.requires_ram_mb <= self._ram_for(h, free_ram_mb, swappable_ram_mb)
            state = ("disabled" if not h.enabled
                     else "ready" if (free_vram_mb is None and free_ram_mb is None)
                     else "available" if fits else "needs-hardware")
            rows.append({
                "name": h.name, "specialty": h.specialty, "kind": h.kind,
                "lane": "gpu" if h.gpu else "cpu", "footprint_mb": h.footprint_mb,
                "requires_ram_mb": h.requires_ram_mb, "state": state, "note": h.note,
            })
        return rows
