"""Tests for Jellyfin 10.11+ / CSS theme lessons injection, safe inspection, and Gate verification."""
from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace

from magic_core import (
    adversarial_gate as gate,
    bwrap_sandbox as bws,
    build_lessons,
    build_project,
    diagnostics,
    script_edit,
    theme_verify,
)
from magic_core.magic import battle, reply
from magic_core.magic.model import ScriptedModel
from magic_core.magic.toolhost import ShellToolHost, ToolCall
from magic_core.magic.types import Task
from magic_core.registry import ModelRegistry

REPO_ROOT = str(Path(__file__).resolve().parent.parent)


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _init_git_repo(repo: Path, files: dict[str, str]) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "baseline")


def test_theme_and_css_prompts_inject_jellyfin_css_lessons(tmp_path):
    prompts = [
        "Update Jellyfin theme with blue accent",
        "Fix CSS selectors for mobile header tabs",
        "Edit branding custom css code",
        "Change UI colors in dark stylesheet",
    ]
    for goal in prompts:
        stacks = build_lessons.detect_stacks(goal)
        assert "css" in stacks, goal
        lessons = build_lessons.load_stack_lessons(REPO_ROOT, goal=goal)
        for needle in (
            "branding.xml",
            "<CustomCss>",
            "docker inspect",
            "jellyfin-web",
            "@import",
            ":root",
            "branding.xml.bak",
            "ElementTree.parse()",
            ".headerTabs .emby-tab-button",
            ".itemProgressBarForeground",
            ".cardOverlayFab-primary",
            ".backgroundContainer",
            ".button-submit",
            "Roku, Android TV",
        ):
            assert needle in lessons, f"missing {needle!r} for goal {goal!r}"

    # Disk detection for branding.xml and .css files
    theme_dir = tmp_path / "jf_theme"
    theme_dir.mkdir()
    (theme_dir / "branding.xml").write_text("<BrandingOptions><CustomCss></CustomCss></BrandingOptions>")
    disk_stacks = build_lessons.detect_stacks("update config", str(theme_dir))
    assert "css" in disk_stacks
    assert "jellyfin" in disk_stacks
    assert "dotnet" not in disk_stacks

    # build_project.propose_project_patch injects the lessons into the model prompt
    seen_prompts: list[str] = []

    class _DummyRouter:
        async def route(self, model, prompt, system="", max_tokens=0):
            seen_prompts.append(prompt)
            return SimpleNamespace(ok=True, text="--- a/x\n+++ b/x\n", error="")

    asyncio.run(
        build_project.propose_project_patch(
            _DummyRouter(),
            ["coder"],
            "update jellyfin theme UI colors",
            str(theme_dir),
        )
    )
    assert len(seen_prompts) == 1
    assert "branding.xml.bak" in seen_prompts[0]
    assert ".cardOverlayButton" in seen_prompts[0]

    # Chat reply path also injects the CSS/Jellyfin lessons for theme/UI color prompts
    chat_prompts: list[str] = []

    class _ChatBackend:
        async def generate(self, prompt, system=None, max_tokens=1024, temperature=0.6):
            chat_prompts.append(prompt)
            return SimpleNamespace(text="Checked branding.xml rules.", ok=True, model="magic")

    asyncio.run(reply.answer(_ChatBackend(), "How do I change Jellyfin UI colors and CSS theme?", REPO_ROOT))
    assert len(chat_prompts) >= 1
    assert "branding.xml.bak" in chat_prompts[-1]
    assert ".headerTabs .emby-tab-button" in chat_prompts[-1]

    # Battle prompt injects Jellyfin CSS rules for theme tasks
    class _RecordingModel(ScriptedModel):
        def __init__(self, replies):
            super().__init__(replies)
            self.calls = []

        def complete(self, messages, system=None, max_tokens=4096, grammar=None, think=None):
            self.calls.append(list(messages))
            return super().complete(messages, system=system, max_tokens=max_tokens, grammar=grammar, think=think)

    model = _RecordingModel(["DONE\nInspected theme."])
    tr = battle.run_battle(
        Task(id="theme", prompt="Fix Jellyfin theme CSS UI colors"),
        str(theme_dir),
        model,
        skills=[],
        facts=[],
        step_budget=2,
        plan=False,
        readonly=True,
        forged_root=REPO_ROOT,
    )
    assert tr.final_message
    assert any("branding.xml.bak" in m.get("content", "") for call in model.calls for m in call)


def test_malformed_branding_xml_and_unbalanced_css_fail_verification_and_gate(tmp_path, capsys):
    # 1) Valid branding.xml + self-contained CSS passes Gate 1, verify_project, and diagnostics
    good_dir = tmp_path / "good_theme"
    good_dir.mkdir()
    good_xml = good_dir / "branding.xml"
    good_xml.write_text(
        "<BrandingOptions>\n"
        "  <CustomCss>\n"
        "    :root { --blue-accent: #0071EB; }\n"
        "    /* comment with stray } brace and 'quote' */\n"
        '    .cardOverlayButton::after { content: "}"; color: var(--blue-accent) !important; }\n'
        "  </CustomCss>\n"
        "</BrandingOptions>\n",
        encoding="utf-8",
    )
    (good_dir / "override.css").write_text(".skinHeader { background: #101010 !important; }\n", encoding="utf-8")
    theme_verify.backup_theme_file(good_xml)

    assert build_project.detect_project_stack(str(good_dir)) == "css"
    g1_ok = gate.run_gate_1_static(str(good_dir))
    assert g1_ok["passed"] is True
    assert g1_ok["stack"] == "css"
    assert str(good_dir / "branding.xml.bak") in g1_ok["stdout"]
    captured = capsys.readouterr().out
    assert "branding.xml.bak" in captured

    vp_ok = build_project.verify_project(str(good_dir))
    assert vp_ok["passed"] is True
    assert diagnostics.check_file(str(good_xml))["ok"] is True

    # 2) Malformed branding.xml fails Gate 1, verify_project, diagnostics, and script_edit
    bad_xml_dir = tmp_path / "bad_xml"
    bad_xml_dir.mkdir()
    bad_xml = bad_xml_dir / "branding.xml"
    bad_xml.write_text("<BrandingOptions><CustomCss>:root { --a: 1; }</BrandingOptions>", encoding="utf-8")

    g1_bad_xml = gate.run_gate_1_static(str(bad_xml_dir))
    assert g1_bad_xml["passed"] is False
    assert g1_bad_xml["exit_code"] == 1
    assert "invalid XML" in g1_bad_xml["stderr"]
    assert build_project.verify_project(str(bad_xml_dir))["passed"] is False
    assert diagnostics.check_file(str(bad_xml))["ok"] is False

    # Unescaped '&' or '<' inside <CustomCss> also fails XML parsing
    unescaped_xml = bad_xml_dir / "branding.xml"
    unescaped_xml.write_text(
        "<BrandingOptions><CustomCss>.a > .b { color: red; }</CustomCss></BrandingOptions>",
        encoding="utf-8",
    )
    # Note: literal '>' is valid XML unless preceded by ']]>', whereas unescaped '<' or '&' fails XML
    unescaped_xml.write_text(
        "<BrandingOptions><CustomCss>/* a < b & c */ .a { color: red; }</CustomCss></BrandingOptions>",
        encoding="utf-8",
    )
    assert gate.run_gate_1_static(str(bad_xml_dir))["passed"] is False

    # 3) Unbalanced CSS braces inside .css AND inside <CustomCss> fail verification & Gate 1
    bad_css_dir = tmp_path / "bad_css"
    bad_css_dir.mkdir()
    bad_css = bad_css_dir / "theme.css"
    bad_css.write_text(".headerTabs { color: #0071EB;\n", encoding="utf-8")

    g1_bad_css = gate.run_gate_1_static(str(bad_css_dir))
    assert g1_bad_css["passed"] is False
    assert "unbalanced CSS braces" in g1_bad_css["stderr"]
    assert build_project.verify_project(str(bad_css_dir))["passed"] is False
    assert diagnostics.check_file(str(bad_css))["ok"] is False

    # Unbalanced brace inside branding.xml <CustomCss>
    bad_xml_css = tmp_path / "bad_xml_css"
    bad_xml_css.mkdir()
    (bad_xml_css / "branding.xml").write_text(
        "<BrandingOptions><CustomCss>.itemProgressBarForeground } { background: #0071EB; }</CustomCss></BrandingOptions>",
        encoding="utf-8",
    )
    g1_bad_xml_css = gate.run_gate_1_static(str(bad_xml_css))
    assert g1_bad_xml_css["passed"] is False
    assert "unbalanced CSS braces" in g1_bad_xml_css["stderr"]

    # script_edit.apply_fix reverts broken CSS and prints backup on valid CSS edit
    good_css_file = tmp_path / "editable.css"
    good_css_file.write_text(".button-submit { background: #111; }\n", encoding="utf-8")
    res_bad_edit = asyncio.run(script_edit.apply_fix(str(good_css_file), ".button-submit { background: #222;\n"))
    assert res_bad_edit["applied"] is False
    assert "syntax check" in res_bad_edit["reason"]
    assert "#111" in good_css_file.read_text(encoding="utf-8")

    res_good_edit = asyncio.run(script_edit.apply_fix(str(good_css_file), ".button-submit { background: #0071EB; }\n"))
    assert res_good_edit["applied"] is True
    assert res_good_edit["backup_path"] is not None
    assert Path(res_good_edit["backup_path"]).is_file()


def test_import_url_verification_and_toolhost_backup_and_safe_inspection(tmp_path, monkeypatch, capsys):
    # 1) Missing local @import and unreachable remote @import fail
    css_dir = tmp_path / "imports"
    css_dir.mkdir()
    (css_dir / "missing_local.css").write_text('@import url("./nope.css");\n.a { color: red; }\n')
    res_local = theme_verify.verify_theme_file(css_dir / "missing_local.css")
    assert res_local["ok"] is False
    assert any("broken @import" in e for e in res_local["errors"])

    monkeypatch.setattr(
        theme_verify,
        "check_url_reachable",
        lambda url, timeout=2.5: (False, "HTTP 404") if "bad" in url else (True, ""),
    )
    (css_dir / "remote_bad.css").write_text('@import "https://raw.githubusercontent.com/x/bad.css";\n.a { color: red; }\n')
    res_remote_bad = theme_verify.verify_theme_file(css_dir / "remote_bad.css")
    assert res_remote_bad["ok"] is False
    assert any("unreachable @import URL" in e for e in res_remote_bad["errors"])

    (css_dir / "remote_bad.css").write_text('@import "https://raw.githubusercontent.com/x/good.css";\n.a { color: red; }\n')
    assert theme_verify.verify_theme_file(css_dir / "remote_bad.css")["ok"] is True

    # 2) ShellToolHost enforces read-before-edit on branding.xml, blocks malformed edits, creates .bak & prints path
    jf_dir = tmp_path / "jf_cfg"
    jf_dir.mkdir()
    bxml = jf_dir / "branding.xml"
    bxml.write_text("<BrandingOptions><CustomCss>.a { color: #111; }</CustomCss></BrandingOptions>\n")

    th = ShellToolHost(jf_dir)
    blk = th.run(ToolCall("edit_file", {"path": "branding.xml", "search": "#111", "replace": "#0071EB"}))
    assert not blk.ok and "Read branding.xml before editing it." in blk.output

    assert th.run(ToolCall("read_file", {"path": "branding.xml"})).ok
    bad_edit = th.run(ToolCall("edit_file", {
        "path": "branding.xml",
        "search": ".a { color: #111; }",
        "replace": ".a { color: #0071EB;",
    }))
    assert not bad_edit.ok and "NOT applied" in bad_edit.output

    good_edit = th.run(ToolCall("edit_file", {
        "path": "branding.xml",
        "search": "#111",
        "replace": "#0071EB",
    }))
    assert good_edit.ok
    assert (jf_dir / "branding.xml.bak").is_file()
    assert "#111" in (jf_dir / "branding.xml.bak").read_text()
    assert str(jf_dir / "branding.xml.bak") in good_edit.output
    assert "cp " in good_edit.output
    assert "branding.xml.bak" in capsys.readouterr().out

    # 3) Safe theme inspection in readonly ShellToolHost
    monkeypatch.setattr(bws, "HAVE_BWRAP", True)
    seen_cmds: list[str] = []
    monkeypatch.setattr(
        bws,
        "run_readonly_shell",
        lambda cmd, **kw: (seen_cmds.append(cmd), SimpleNamespace(returncode=0, stdout="cardOverlayButton\n", stderr=""))[1],
    )
    ro = ShellToolHost(jf_dir, readonly=True)
    ok_grep = ro.run(ToolCall("run_shell", {
        "cmd": (
            "docker exec jellyfin grep -oE '[a-zA-Z0-9_-]*(cardOverlay|headerTabs)[a-zA-Z0-9_-]*' "
            "/jellyfin/jellyfin-web/*.js /jellyfin/jellyfin-web/*.css | sort -u"
        ),
    }))
    assert ok_grep.ok and "cardOverlayButton" in ok_grep.output
    assert len(seen_cmds) == 1

    for unsafe_cmd in (
        "docker exec jellyfin ls",
        "docker exec -u root jellyfin grep foo /jellyfin/jellyfin-web/main.js",
        "docker exec jellyfin grep root /etc/passwd",
        "docker exec jellyfin grep -f /etc/shadow /jellyfin/jellyfin-web/main.js",
    ):
        res_u = ro.run(ToolCall("run_shell", {"cmd": unsafe_cmd}))
        assert not res_u.ok and "read-only mode" in res_u.output, unsafe_cmd

    # 4) Adversarial gate end-to-end on branding.xml: rejects malformed XML at Gate 1, promotes valid fix + creates .bak
    adv_repo = tmp_path / "adv_theme"
    _init_git_repo(
        adv_repo,
        {
            "branding.xml": "<BrandingOptions><CustomCss>:root { --blue-accent: #111; }</CustomCss></BrandingOptions>\n",
        },
    )
    magic_root = tmp_path / "magic"
    magic_root.mkdir()

    def _builder(attempt: int, prompt: str, anti_spin: str) -> str:
        assert "branding.xml.bak" in prompt
        if attempt == 1:
            return (
                "--- a/branding.xml\n"
                "+++ b/branding.xml\n"
                "@@ -1 +1 @@\n"
                "-<BrandingOptions><CustomCss>:root { --blue-accent: #111; }</CustomCss></BrandingOptions>\n"
                "+<BrandingOptions><CustomCss>:root { --blue-accent: #0071EB; </CustomCss></BrandingOptions>\n"
            )
        return (
            "--- a/branding.xml\n"
            "+++ b/branding.xml\n"
            "@@ -1 +1 @@\n"
            "-<BrandingOptions><CustomCss>:root { --blue-accent: #111; }</CustomCss></BrandingOptions>\n"
            "+<BrandingOptions><CustomCss>:root { --blue-accent: #0071EB; }</CustomCss></BrandingOptions>\n"
        )

    adv_res = asyncio.run(
        gate.run_adversarial_build(
            router=None,
            magic_root=str(magic_root),
            target_root=str(adv_repo),
            goal="Update Jellyfin theme accent color in branding.xml",
            model_names=["coder"],
            builder_fn=_builder,
            require_red_to_green=False,
        )
    )
    assert adv_res["applied"] is True
    assert adv_res["released"] is True
    assert adv_res["attempts"] >= 2
    assert adv_res["attempt_history"][0]["failed_gate"] == 1
    assert str(adv_repo / "branding.xml.bak") in adv_res["backup_paths"]
    assert (adv_repo / "branding.xml.bak").is_file()
    assert "#111" in (adv_repo / "branding.xml.bak").read_text()
    assert "#0071EB" in (adv_repo / "branding.xml").read_text()
