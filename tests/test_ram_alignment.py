"""31 GiB RAM alignment: relative Hydra deep-head RAM gate, Gemma 4 general head,
soft-pinned 4B Hive worker, and the RAM-scaled R5 prefix-cache cap."""
from types import SimpleNamespace

import pytest

from magic_core.backends import cpu_backend
from magic_core.backends.base import ModelInfo
from magic_core.magic import hydra
from magic_core.magic.hydra import Hydra, default_heads
from magic_core import prefix_cache


GEMMA_FILE_MB = 13589      # gemma-4-26B-A4B-it-qat-UD-Q4_K_XL.gguf on the box
GEMMA_VRAM_MB = 5800       # footprint_mb in config/models.yaml
LIVE_FREE_MB = 23100       # MemAvailable read on the 31 GiB box with Gemma resident


class _FakeLlama:
    """A loaded local GGUF backend as vram._local_gguf_backends sees it."""

    def __init__(self, name, path, footprint_mb, cpu_tensor_patterns=None, n_gpu_layers=-1):
        self.info = SimpleNamespace(name=name, kind="local_gguf", footprint_mb=footprint_mb,
                                    cpu_tensor_patterns=cpu_tensor_patterns, override_tensor=None)
        self.model_path = str(path)
        self.n_gpu_layers = n_gpu_layers
        self._llm = object()   # loaded


class _FakeRegistry:
    def __init__(self, backends):
        self._b = dict(backends)

    def names(self):
        return list(self._b)

    def get(self, name):
        return self._b.get(name)


def _sparse(path, mb):
    with open(path, "wb") as f:
        f.truncate(mb * 1024 * 1024)
    return path


@pytest.fixture
def gemma_resident(tmp_path):
    path = _sparse(tmp_path / "gemma4.gguf", GEMMA_FILE_MB)
    be = _FakeLlama("gemma4-26b-a4b", path, GEMMA_VRAM_MB,
                    cpu_tensor_patterns=[r"blk\.([0-9]|1[0-9]|2[0-5])\.ffn_.*_exps\.weight"])
    return _FakeRegistry({"gemma4-26b-a4b": be})


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("MAGIC_DEEP_MIN_RAM_MB", raising=False)
    monkeypatch.delenv("MAGIC_PREFIX_CACHE_MB", raising=False)
    yield
    hydra.bind_registry(None)


# --- Hydra: relative RAM gate -------------------------------------------------

def test_swappable_ram_counts_resident_gemma_experts(gemma_resident):
    assert hydra.swappable_ram_mb(gemma_resident) == GEMMA_FILE_MB - GEMMA_VRAM_MB


def test_full_gpu_model_has_no_swappable_ram(tmp_path):
    path = _sparse(tmp_path / "9b.gguf", 5400)
    reg = _FakeRegistry({"qwen3.5-9b": _FakeLlama("qwen3.5-9b", path, 6600)})
    assert hydra.swappable_ram_mb(reg) == 0.0


def test_deep_head_ready_on_31gib_box_with_gemma_resident(gemma_resident):
    # The old absolute gate (MemAvailable >= 24000) failed at this reading.
    assert LIVE_FREE_MB < 24000
    heads = default_heads(free_ram_mb=LIVE_FREE_MB, registry=gemma_resident)
    deep = Hydra(heads).by_name("qwen3-30b-a3b")
    assert deep.enabled is True
    ok, budget, need = hydra.deep_ram_check(gemma_resident, free_ram_mb=LIVE_FREE_MB)
    assert ok and budget == LIVE_FREE_MB + (GEMMA_FILE_MB - GEMMA_VRAM_MB) and need == 14000


def test_deep_head_counts_swappable_ram_when_free_alone_is_short(gemma_resident):
    # 9 GB free alone < 14 GB, but + ~7.8 GB of Gemma experts it fits.
    heads = default_heads(free_ram_mb=9000, registry=gemma_resident)
    h = Hydra(heads)
    deep = h.by_name("qwen3-30b-a3b")
    assert deep.enabled is True
    swap = hydra.swappable_ram_mb(gemma_resident)
    assert deep in h.available(free_vram_mb=8000, free_ram_mb=9000, swappable_ram_mb=swap)
    assert deep not in h.available(free_vram_mb=8000, free_ram_mb=9000)  # without swap credit
    rows = {r["name"]: r for r in h.report(free_vram_mb=8000, free_ram_mb=9000,
                                           swappable_ram_mb=swap)}
    assert rows["qwen3-30b-a3b"]["state"] == "available"


def test_cpu_heads_never_get_swappable_ram_credit(gemma_resident):
    h = Hydra(default_heads(free_ram_mb=1000, registry=gemma_resident))
    avail = {x.name for x in h.available(free_vram_mb=8000, free_ram_mb=1000,
                                         swappable_ram_mb=50000)}
    assert "qwen2.5-coder-3b-cpu" not in avail   # co-resides with the GPU model


def test_deep_head_stays_off_on_small_box():
    deep = Hydra(default_heads(free_ram_mb=5000)).by_name("qwen3-30b-a3b")
    assert deep.enabled is False


def test_deep_gate_env_override_is_the_single_knob(gemma_resident, monkeypatch):
    monkeypatch.setenv("MAGIC_DEEP_MIN_RAM_MB", "40000")
    assert hydra.deep_ram_check(gemma_resident, free_ram_mb=LIVE_FREE_MB)[0] is False
    deep = Hydra(default_heads(free_ram_mb=LIVE_FREE_MB, registry=gemma_resident)).by_name("qwen3-30b-a3b")
    assert deep.enabled is False and deep.requires_ram_mb == 40000


def test_no_arg_default_heads_uses_bound_registry(gemma_resident, monkeypatch):
    # Private mode's _hydra_deep_ready() calls default_heads() with no args.
    monkeypatch.setattr(hydra, "_free_ram_mb", lambda: 9000.0)
    assert Hydra(default_heads()).by_name("qwen3-30b-a3b").enabled is False
    hydra.bind_registry(gemma_resident)
    assert Hydra(default_heads()).by_name("qwen3-30b-a3b").enabled is True


# --- Hydra: Gemma 4 general head ---------------------------------------------

def test_gemma4_is_the_general_head():
    h = Hydra(default_heads(free_ram_mb=8000))
    g = h.by_name("gemma4-26b-a4b")
    assert g is not None and g.kind == "general" and g.gpu and g.footprint_mb == 5800
    assert h.route("chat", free_vram_mb=8000, free_ram_mb=8000).name == "gemma4-26b-a4b"
    assert h.route("chat", free_vram_mb=8000, free_ram_mb=8000,
                   resident="gemma4-26b-a4b").name == "gemma4-26b-a4b"


def test_models_yaml_primary_is_gemma4():
    import yaml
    from pathlib import Path
    cfg = yaml.safe_load((Path(__file__).resolve().parent.parent / "config" / "models.yaml").read_text())
    assert cfg["persona"]["primary_model"] == "gemma4-26b-a4b"
    names = {m["name"]: m["type"] for m in cfg["models"]}
    assert names == {
        "gemma4-26b-a4b": "local_gguf",
        "gemma4-26b-a4b-uncensored": "local_gguf",
        "llama-3.1-8b-abliterated": "local_cpu",
        "gemini": "gemini",
    }


# --- CPU Hive: soft-pinned 4B --------------------------------------------------

def _cpu(name, pinned=False, soft=False):
    be = cpu_backend.CpuChatBackend(ModelInfo(name=name, kind="local_cpu"),
                                    model_path=f"/fake/{name}.gguf", n_ctx=4096,
                                    pinned=pinned, soft_pinned=soft)
    be.stopped = False

    def _stop():
        be.stopped = True
    be._stop = _stop
    return be


@pytest.fixture
def resident(monkeypatch):
    monkeypatch.setattr(cpu_backend, "_RESIDENT", [])
    monkeypatch.setattr(cpu_backend, "_MAX_RESIDENT", 3)
    return cpu_backend._RESIDENT


def test_soft_pinned_4b_survives_coder_and_cast_loads(resident):
    clf = _cpu("qwen2.5-1.5b-cpu", pinned=True)
    four = _cpu("qwen3.5-4b-cpu", soft=True)
    coder = _cpu("qwen2.5-coder-3b-cpu")
    cast = _cpu("l3-8b-stheno-v3.2-cpu")
    for i, b in enumerate((clf, four, coder)):
        b._last_used = float(i)
        b._register_resident()
    four._last_used = 0.0           # least-recently used, but soft-pinned
    cast._last_used = 10.0
    cast._register_resident()
    assert clf in resident and four in resident and cast in resident
    assert coder not in resident and coder.stopped
    assert not four.stopped


def test_low_ram_floor_still_evicts_soft_pin_but_not_hard_pin(resident):
    clf = _cpu("qwen2.5-1.5b-cpu", pinned=True)
    four = _cpu("qwen3.5-4b-cpu", soft=True)
    resident.extend([clf, four])
    cpu_backend._evict_all_nonpinned()
    assert resident == [clf]
    assert four.stopped and not clf.stopped


def test_registry_soft_pins_only_on_large_ram(tmp_path, monkeypatch):
    from magic_core.registry import ModelRegistry
    cfg = tmp_path / "models.yaml"
    cfg.write_text(
        "models:\n"
        "  - name: qwen3.5-4b-cpu\n"
        "    type: local_cpu\n"
        "    model_path: /fake/4b.gguf\n"
        "    n_ctx: 4096\n"
        "    pin_min_ram_gb: 24\n"
        "  - name: qwen2.5-1.5b-cpu\n"
        "    type: local_cpu\n"
        "    model_path: /fake/1.5b.gguf\n"
        "    pin: true\n"
    )
    monkeypatch.setattr(cpu_backend, "total_ram_gb", lambda: 31.2)
    reg = ModelRegistry.from_yaml(str(cfg))
    assert reg.get("qwen3.5-4b-cpu")._soft_pinned is True
    assert reg.get("qwen3.5-4b-cpu")._pinned is False
    assert reg.get("qwen2.5-1.5b-cpu")._pinned is True
    monkeypatch.setattr(cpu_backend, "total_ram_gb", lambda: 7.5)
    reg_small = ModelRegistry.from_yaml(str(cfg))
    assert reg_small.get("qwen3.5-4b-cpu")._soft_pinned is False


# --- R5 prefix cache cap --------------------------------------------------------

def test_prefix_cache_cap_scales_with_total_ram(monkeypatch):
    monkeypatch.setattr(prefix_cache, "_total_ram_mb", lambda: 31.2 * 1024)
    assert prefix_cache.cap_mb() == 3072
    monkeypatch.setattr(prefix_cache, "_total_ram_mb", lambda: 7.5 * 1024)
    assert prefix_cache.cap_mb() == 1024
    monkeypatch.setenv("MAGIC_PREFIX_CACHE_MB", "512")
    monkeypatch.setattr(prefix_cache, "_total_ram_mb", lambda: 31.2 * 1024)
    assert prefix_cache.cap_mb() == 512
