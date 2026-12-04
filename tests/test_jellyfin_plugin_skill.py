"""Focused checks for Jellyfin plugin workflow skill card and project brain context."""
import re
from pathlib import Path

import yaml

from magic_core import project_brain as pb
from magic_core.magic import skill_retrieval as sr
from magic_core.magic.store import Store

REPO = Path(__file__).resolve().parents[1]


def test_jellyfin_plugin_skill_card_loads_and_matches():
    card_path = REPO / "data" / "skills" / "jellyfin-plugin-workflow.yaml"
    assert card_path.is_file()
    data = yaml.safe_load(card_path.read_text())
    assert data["status"] == "active"
    assert data["council_reviewed"] is True
    assert "10.11.11" in "\n".join(data["procedure"])
    assert "net9.0" in "\n".join(data["procedure"])
    assert "/home/mickey/robofuse-stack/config/jellyfin/plugins" in "\n".join(data["procedure"])

    rx = re.compile(data["trigger_matcher"], re.I)
    assert rx.search("build a personal jellyfin plugin dll for robofuse-stack")
    assert not rx.search("what is the weather like today")

    skills = Store(str(REPO)).read_skills()
    by_name = {s.name: s for s in skills}
    assert "jellyfin-plugin-workflow" in by_name

    ranked = sr.rank_skills(
        skills,
        "build and deploy a personal jellyfin plugin for robofuse-stack",
        limit=3,
    )
    assert any(s.name == "jellyfin-plugin-workflow" for s in ranked)


def test_project_brain_recalls_robofuse_jellyfin_context():
    recalled = pb.recall(str(REPO), "jellyfin plugin dotnet robofuse-stack")
    assert "10.11.11" in recalled
    assert "net9.0" in recalled
    assert "9.0.123" in recalled
    assert "/home/mickey/robofuse-stack/config/jellyfin/plugins" in recalled
