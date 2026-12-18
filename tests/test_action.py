"""The composite GitHub Action and the sample workflow (G2, T70). Static checks: the smoke workflow runs them."""
import re
from pathlib import Path

import yaml

from workgang import __version__

ROOT = Path(__file__).resolve().parents[1]
ACTION = yaml.safe_load((ROOT / "action.yml").read_text(encoding="utf-8"))
SAMPLE_TEXT = (ROOT / "docs/examples/workgang-workflow.yml").read_text(encoding="utf-8")
SAMPLE = yaml.safe_load(SAMPLE_TEXT)


def steps():
    return ACTION["runs"]["steps"]


def step(name):
    return next(s for s in steps() if s.get("name") == name)


def test_action_is_composite_with_the_expected_inputs():
    assert ACTION["runs"]["using"] == "composite"
    want = {"workgang-version", "mode", "max-tasks", "max-usd", "max-minutes", "fresh", "state-key", "github-token",
            "pr", "respond", "sync-inbox", "cache", "runner", "python-version", "working-directory"}
    assert want <= set(ACTION["inputs"])
    assert ACTION["outputs"]["exit-code"]["value"] == "${{ steps.run.outputs.code }}"
    for s in steps():
        if "run" in s:
            assert s.get("shell") == "bash", s.get("name")   # one shell on Linux, macOS and Windows runners


def test_default_version_matches_the_package():
    assert ACTION["inputs"]["workgang-version"]["default"] == __version__


def test_runs_in_ci_mode_with_caps_and_a_deadline():
    run = step("Run")
    assert run["env"]["WORKGANG_CI"] == "1"
    assert "--ci" in run["run"] and "--max-tasks" in run["run"] and "--max-minutes" in run["run"]
    assert "set +e" in run["run"]   # a waiting run (exit 2) doesn't fail the job...
    assert "exit 1" in step("Result")["run"] and "2)" in step("Result")["run"]   # ...only an error does


def test_state_is_saved_even_when_the_run_fails_and_only_from_the_default_branch():
    pack, save = step("Pack state"), step("Save state")
    assert pack["if"].startswith("always()") and save["if"].startswith("always()")
    assert "default_branch" in pack["if"]
    assert save["uses"].startswith("actions/cache/save@")
    restore = step("Restore state")
    assert restore["with"]["restore-keys"] == "workgang-state-"
    assert "${{ github.run_id }}" in save["with"]["key"]   # cache keys are immutable: a new key per run


def test_state_is_encrypted_and_required_on_public_repos():
    unpack, pack = step("Unpack state")["run"], step("Pack state")["run"]
    assert "openssl enc -d -aes-256-cbc -pbkdf2" in unpack
    assert "openssl enc -aes-256-cbc -pbkdf2" in pack and "-pass env:WORKGANG_STATE_KEY" in pack
    assert 'PRIVATE_REPO" = "false"' in unpack and "exit 1" in unpack
    assert "workgang state restore" in unpack and "workgang state save" in pack
    for text in (unpack, pack):   # Windows: Git Bash's tar takes "D:\\..." for a remote host
        assert not re.search(r'tar -[cx]f "\$STATE', text)


def test_secrets_never_appear_on_command_lines():
    for s in steps():
        text = s.get("run", "")
        assert "${{ inputs.state-key }}" not in text and "${{ inputs.github-token }}" not in text, s.get("name")


def test_sample_workflow_shape():
    on = SAMPLE.get("on", SAMPLE.get(True))   # YAML 1.1 reads a bare `on` key as True
    assert {"workflow_dispatch", "schedule", "issue_comment", "workflow_run"} <= set(on)
    assert "pull_request" not in on   # runs on pull request refs can't save state for the next run
    assert SAMPLE["concurrency"]["cancel-in-progress"] is False
    assert SAMPLE["permissions"] == {"contents": "write", "pull-requests": "write", "issues": "write",
                                     "actions": "read", "checks": "read"}
    job = SAMPLE["jobs"]["workgang"]
    assert job["timeout-minutes"] > int(next(s for s in job["steps"] if "tomrutter/workgang" in str(s.get("uses")))
                                        ["with"]["max-minutes"])
    uses = next(s for s in job["steps"] if str(s.get("uses", "")).startswith("tomrutter/workgang@"))
    assert uses["uses"] == f"tomrutter/workgang@v{__version__}"
    assert uses["with"]["state-key"] == "${{ secrets.WORKGANG_STATE_KEY }}"
    assert "secrets.ANTHROPIC_API_KEY" in uses["env"]["ANTHROPIC_API_KEY"]


def test_sample_says_it_is_optional():
    assert re.search(r"Optional.*Local runs .* stay the recommended way", SAMPLE_TEXT, re.S)


def test_smoke_workflow_runs_the_action_twice_from_the_checkout():
    smoke = yaml.safe_load((ROOT / ".github/workflows/action-smoke.yml").read_text(encoding="utf-8"))
    uses = [s for s in smoke["jobs"]["smoke"]["steps"] if s.get("uses") == "./"]
    assert len(uses) == 2
    assert all(u["with"]["runner"] == "fake" and u["with"]["workgang-version"] == "local" for u in uses)
    assert uses[0]["with"]["fresh"] == "true" and "fresh" not in uses[1]["with"]


def test_docs_page_is_optional_listed_and_its_commands_exist(capsys):
    import pytest
    from workgang.cli import main
    page = (ROOT / "docs/github-actions.md").read_text(encoding="utf-8")
    assert "(optional)" in page.splitlines()[0] and "recommended way" in page[:600]
    assert '"github-actions.md"' in (ROOT / "zensical.toml").read_text(encoding="utf-8")
    assert "docs/github-actions.md" in (ROOT / "README.md").read_text(encoding="utf-8")
    used = set(re.findall(r"`(?:WORKGANG_CI=1 )?workgang ([a-z-]+)", page))
    assert {"run", "state", "github", "doctor", "respond"} <= used
    for sub in sorted(used):
        with pytest.raises(SystemExit) as ex:
            main([sub, "--help"])
        assert ex.value.code == 0, sub
    capsys.readouterr()
