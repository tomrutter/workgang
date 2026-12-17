"""The bundled Claude Code skills: packaging, installation, and staying in step with the code they describe."""
import json
import re
from pathlib import Path

import pytest
import yaml

from workgang import __version__, skills
from workgang.cli import main
from workgang.models import TRANSITIONS, InboxType, Kind, Status
from workgang.runner.base import NOTE_KINDS
from workgang.server import create_app

ROOT = Path(__file__).resolve().parents[1]
ENGINE_SRC = (ROOT / "src" / "workgang" / "engine.py").read_text(encoding="utf-8")


def skill_text(name: str, file: str = "SKILL.md") -> str:
    return (skills.SKILLS_DIR / name / file).read_text(encoding="utf-8")


def front_matter(text: str) -> dict:
    m = re.match(r"\A---\n(.*?)\n---\n", text, re.S)
    assert m, "SKILL.md must start with YAML front matter"
    return yaml.safe_load(m.group(1))


def test_bundled_skills_are_well_formed():
    names = skills.available()
    assert names == ["workgang-migrate", "workgang-model", "workgang-orchestrate", "workgang-plan"]
    for name in names:
        text = skill_text(name)
        meta = front_matter(text)
        assert meta["name"] == name
        desc = meta["description"]
        assert 50 < len(desc) <= 1024 and "<" not in desc and ">" not in desc
        assert len(text.splitlines()) < 500
        for link in re.findall(r"\]\(([^)#:]+\.md)\)", text):   # relative links resolve inside the skill
            assert (skills.SKILLS_DIR / name / link).is_file(), link


def test_plugin_and_marketplace_manifests():
    plugin = json.loads((skills.PLUGIN_DIR / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    assert plugin["name"] == "workgang"
    assert plugin["version"] == __version__
    market = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    entry = next(p for p in market["plugins"] if p["name"] == plugin["name"])
    assert (ROOT / entry["source"]).resolve() == skills.PLUGIN_DIR.resolve()


def test_model_skill_transition_table_matches_models():
    text = skill_text("workgang-model")
    section = text.split("### Legal transitions", 1)[1].split("\n## ", 1)[0]
    table = {}
    for row in re.findall(r"^\| `(\w+)` \| (.+) \|$", section, re.M):
        table[Status(row[0])] = {Status(s) for s in re.findall(r"`(\w+)`", row[1])}
    assert table == TRANSITIONS


def test_model_skill_names_every_status_kind_inbox_type_and_note_kind():
    text = skill_text("workgang-model")
    for value in [*Status, *Kind, *InboxType, *NOTE_KINDS]:
        assert f"`{value}`" in text, value


def test_orchestrate_skill_task_actions_exist():
    text = skill_text("workgang-orchestrate")
    section = text.split("## Act on a task", 1)[1].split("\n## ", 1)[0]
    actions = set(re.findall(r"^\| `(\w+)`", section, re.M)) | set(re.findall(r"`(\w+)` / `(\w+)`", section)[0])
    assert actions == {"message", "retry", "restart", "resolve", "widen", "reopen", "reject", "cancel"}
    for a in actions:
        assert f'"{a}"' in ENGINE_SRC, a


def test_http_api_reference_matches_routes(engine):
    app = create_app(engine, start_engine=False)
    routes = {(m, r.path) for r in app.routes if getattr(r, "methods", None) for m in r.methods}
    routes |= {("WS", r.path) for r in app.routes if r.path.startswith("/ws/")}
    documented = re.findall(r"`(GET|POST|PUT|PATCH|WS) (/[^`?\s]+)", skill_text("workgang-orchestrate", "http-api.md"))
    assert documented
    for method, path in documented:
        path = path.replace("{id}", "{id:int}") if path.startswith("/api/inbox/") else path
        assert (method, path) in routes, f"{method} {path}"


def test_install_copies_and_protects_local_edits(tmp_path):
    dest = tmp_path / "skills"
    assert {r.action for r in skills.install(dest)} == {"installed"}
    assert (dest / "workgang-orchestrate" / "http-api.md").is_file()
    assert {r.action for r in skills.install(dest)} == {"unchanged"}
    edited = dest / "workgang-plan" / "SKILL.md"
    edited.write_text("my edits\n", encoding="utf-8")
    (dest / "workgang-plan" / "stray.md").write_text("x", encoding="utf-8")
    [r] = skills.install(dest, ["workgang-plan"])
    assert r.action == "skipped" and edited.read_text(encoding="utf-8") == "my edits\n"
    [r] = skills.install(dest, ["workgang-plan"], force=True)
    assert r.action == "updated" and edited.read_text(encoding="utf-8") == skill_text("workgang-plan")
    assert not (dest / "workgang-plan" / "stray.md").exists()
    with pytest.raises(ValueError):
        skills.install(dest, ["nope"])


def test_cli_installs_into_the_project(repo, capsys):
    main(["skills", "install", "--project", "--repo", str(repo)])
    assert (repo / ".claude" / "skills" / "workgang-model" / "SKILL.md").is_file()
    assert "installed" in capsys.readouterr().out
    main(["skills", "list"])
    assert capsys.readouterr().out.split() == skills.available()
