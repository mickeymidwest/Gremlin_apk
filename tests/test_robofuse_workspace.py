"""Tests for robofuse-stack + Jellyfin plugin workspace integration."""
import asyncio
import json
from pathlib import Path

import yaml

from magic_core import build_project, diagnostics, fs_tools, intent, mutation_log, project_brain, script_edit
from magic_core.magic import reply, skill_retrieval as sr
from magic_core.magic.store import Store

REPO = Path(__file__).resolve().parents[1]


def test_workspace_roots_allow_configured_external_repos_without_opening_all_home(tmp_path):
    proj = tmp_path / "gremlin"
    ext = tmp_path / "robofuse-stack"
    other = tmp_path / "private-home-dir"
    for d in (proj / "data", ext, other):
        d.mkdir(parents=True)
    (ext / "bridge.py").write_text("port = 5000\n")
    (other / "note.txt").write_text("unrelated\n")
    (proj / "data" / "workspace_roots.json").write_text(
        json.dumps({"roots": [str(ext), str(tmp_path / "missing-dir")]})
    )

    r_ext = fs_tools.read_file(str(ext / "bridge.py"), str(proj), allow_home=False)
    assert r_ext["ok"] and "port = 5000" in r_ext["answer"]

    l_ext = fs_tools.list_dir(str(ext), str(proj), allow_home=False)
    assert l_ext["ok"] and "bridge.py" in l_ext["answer"]

    s_ext = fs_tools.search_files("5000", str(proj), subdir=str(ext), allow_home=False)
    assert s_ext["ok"] and "bridge.py" in s_ext["answer"]

    f_ext = fs_tools.find_files("*.py", str(proj), subdir=str(ext), allow_home=False)
    assert f_ext["ok"] and "bridge.py" in f_ext["answer"]

    # Unlisted folders stay blocked when allow_home=False
    r_other = fs_tools.read_file(str(other / "note.txt"), str(proj), allow_home=False)
    assert r_other["ok"] is False


def test_secret_scrubbing_redacts_json_and_toml_tokens():
    sample = '{"token": "REALDEBRIDSECRETTOKEN12345", "tmdb_api_key": "TMDBKEYVALUE987654"}'
    scrubbed = mutation_log._scrub_str(sample)
    assert "REALDEBRIDSECRETTOKEN12345" not in scrubbed
    assert "TMDBKEYVALUE987654" not in scrubbed
    assert "[REDACTED]" in scrubbed


def test_find_file_checks_workspace_roots_first(tmp_path):
    proj = tmp_path / "gremlin"
    ws = tmp_path / "robofuse-stack" / "bridge"
    (proj / "data").mkdir(parents=True)
    ws.mkdir(parents=True)
    target = ws / "app.py"
    target.write_text("print('ok')\n")
    (proj / "data" / "workspace_roots.json").write_text(
        json.dumps({"roots": [str(tmp_path / "robofuse-stack")]})
    )

    matches = intent.find_file("app.py", project_root=str(proj), extra_roots=[])
    assert matches and Path(matches[0]) == target.resolve()


def test_diagnostics_and_script_edit_validate_csproj_xml_and_json(tmp_path):
    csproj = tmp_path / "Plugin.csproj"
    csproj.write_text("<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup></PropertyGroup></Project>\n")
    ok_diag = diagnostics.check_file(str(csproj))
    assert ok_diag["checker_ran"] is True and ok_diag["ok"] is True

    res = asyncio.run(script_edit.apply_fix(str(csproj), "<Project><broken>"))
    assert res["applied"] is False
    assert "syntax check" in res["reason"]
    assert "<PropertyGroup></PropertyGroup>" in csproj.read_text()

    cfg = tmp_path / "meta.json"
    cfg.write_text('{"name": "MyPlugin"}\n')
    res_json = asyncio.run(script_edit.apply_fix(str(cfg), '{"name": '))
    assert res_json["applied"] is False
    assert cfg.read_text().strip() == '{"name": "MyPlugin"}'


def test_build_project_gathers_csharp_go_and_dockerfile_and_skips_obj(tmp_path):
    (tmp_path / "obj").mkdir()
    (tmp_path / "obj" / "Generated.cs").write_text("// ignore me")
    (tmp_path / "MyPlugin.csproj").write_text("<Project />")
    (tmp_path / "Plugin.cs").write_text("namespace MyPlugin {}")
    (tmp_path / "go.mod").write_text("module example.com/test\n")
    (tmp_path / "Dockerfile").write_text("FROM alpine:3.21\n")

    src = build_project.gather_project_source(str(tmp_path))
    assert "MyPlugin.csproj" in src
    assert "Plugin.cs" in src
    assert "go.mod" in src
    assert "Dockerfile" in src
    assert "obj/Generated.cs" not in src


def test_reply_memory_block_recalls_project_brain(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "magic_memory.txt").write_text("")
    project_brain.remember(str(tmp_path), "robofuse Go binary builds via docker compose build robofuse")
    block = reply._memory_block(str(tmp_path), "how do I rebuild robofuse?")
    assert "docker compose build robofuse" in block


def test_robofuse_stack_skill_and_live_workspace_config():
    card_path = REPO / "data" / "skills" / "robofuse-stack-workflow.yaml"
    assert card_path.is_file()
    data = yaml.safe_load(card_path.read_text())
    assert data["status"] == "active"
    assert data["council_reviewed"] is True
    proc = "\n".join(data["procedure"])
    assert "/home/mickey/robofuse-stack" in proc
    assert "docker compose" in proc

    skills = Store(str(REPO)).read_skills()
    ranked = sr.rank_skills(skills, "edit bridge/app.py and rebuild robofuse-stack", limit=3)
    assert any(s.name == "robofuse-stack-workflow" for s in ranked)

    roots = fs_tools.load_workspace_roots(str(REPO))
    assert Path("/home/mickey/robofuse-stack").resolve() in roots
    assert Path("/home/mickey/Projects/jellyfin-plugins").resolve() in roots
