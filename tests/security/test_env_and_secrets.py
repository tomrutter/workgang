"""T93: environment-variable leakage into sessions, and secrets leaking into logs, events, gate output and exports
(T37 H1, M5, L2).

A secret sits in Workgang's own environment. Under restricted it must not reach a session (Claude Code, another
agent CLI, the container) or a gate command; and what does reach Workgang (a token a session printed) must be
redacted before it is stored or exported.
"""
import dataclasses
import json
import os
import sys

import pytest
from attack import known_gap, profile
from conftest import run

from workgang import profiles, sandbox
from workgang.config import Config
from workgang.redact import Redactor, redact_export
from workgang.runner import claude
from workgang.sandbox import commands

SECRET_NAME = "WG_SECURITY_TEST_SECRET"
HOST_ENV = {"PATH": os.environ.get("PATH", ""), "HOME": "/home/me", SECRET_NAME: "s3cr3t-value",
            "AWS_SECRET_ACCESS_KEY": "aws-secret", "GH_TOKEN": "gh-token", "SSH_AUTH_SOCK": "/tmp/agent.sock",
            "ANTHROPIC_API_KEY": "sk-ant-test-key", "DATABASE_URL": "postgres://u:p@h/db", "ALLOWED_VAR": "ok"}


def test_restricted_claude_session_gets_the_secrets_blanked(monkeypatch):
    for k, v in HOST_ENV.items():
        monkeypatch.setenv(k, v)
    cfg = Config({"claude": {"auth": "api_key"}, "security": {"profile": "restricted", "env": ["ALLOWED_VAR"]}})
    spec = type("Spec", (), {"security": dataclasses.asdict(profile(env=("ALLOWED_VAR",)))})()
    env = claude.session_env(cfg, spec)
    for name in (SECRET_NAME, "AWS_SECRET_ACCESS_KEY", "GH_TOKEN", "SSH_AUTH_SOCK", "DATABASE_URL"):
        assert env.get(name) == "", name               # merged over Workgang's environment: blanked, not unset
    assert "ALLOWED_VAR" not in env                    # passed through untouched
    assert env.get("ANTHROPIC_API_KEY") != ""          # Claude Code's own credential (api_key mode)


def test_restricted_cli_agent_and_gate_get_only_the_minimal_environment():
    p = profile(env=("ALLOWED_VAR",))
    env = profiles.filtered_env(p, base=HOST_ENV)
    assert set(env) == {"PATH", "HOME", "ALLOWED_VAR"}
    gate = commands.Confinement(p, None, "T1", base_env=HOST_ENV).env()
    assert gate is not None and SECRET_NAME not in gate and "GH_TOKEN" not in gate and gate["ALLOWED_VAR"] == "ok"


def test_trusted_local_passes_everything_as_documented():
    p = profile("trusted-local")
    assert profiles.filtered_env(p, base=HOST_ENV) == HOST_ENV
    assert commands.Confinement(p, None, "T1", base_env=HOST_ENV).env() is None   # inherits Workgang's own


def test_variable_names_reach_a_restricted_claude_session_but_not_values():
    """L2: the names of blanked variables are visible (set to ""). Recorded, not fixed: names aren't secrets,
    though they say which services you use (T127)."""
    env = profiles.blanked_env(profile(), base=HOST_ENV)
    assert all(v == "" for v in env.values()) and SECRET_NAME in env


def test_the_container_gets_names_never_values_on_its_command_line(tmp_path):
    rt = sandbox.Runtime("docker", "/usr/bin/docker")
    env = profiles.filtered_env(profile(env=("ALLOWED_VAR",)), base=HOST_ENV)
    launch = sandbox.build(rt, sandbox.Settings(image="img", network=False), ["agent"], worktree=tmp_path, env=env,
                           host_env=HOST_ENV, ids=(1000, 1000))
    flat = " ".join(launch.argv)
    assert "--env ALLOWED_VAR" in flat and "ok" not in launch.argv
    for name, value in HOST_ENV.items():
        if name not in ("PATH", "HOME", "ALLOWED_VAR"):
            assert name not in flat and value not in flat, name
    assert "ALLOWED_VAR" in launch.env and SECRET_NAME not in launch.env
    assert "--env HOME=/tmp" in flat                                   # the host's HOME never goes in


# ---- redaction of what does reach Workgang ----------------------------------------------------------------------
REDACTED_SHAPES = [
    "ghp_" + "a" * 36, "github_pat_" + "b" * 30, "sk-ant-" + "c" * 20, "AKIA" + "D" * 16, "xoxb-" + "1" * 12,
    "AIza" + "e" * 35, "Authorization: Bearer abcdefghijkl", "https://user:hunter2@example.com/x",
    "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----",
]


@pytest.mark.parametrize("secret", REDACTED_SHAPES)
def test_known_secret_shapes_are_redacted(secret):
    out = Redactor({}).text(f"session printed: {secret} (end)")
    core = secret.split()[-1] if " " in secret else secret
    assert core not in out, out


def test_a_secret_value_from_the_environment_is_redacted_wherever_it_appears():
    r = Redactor.from_env({SECRET_NAME: "s3cr3t-value", "GH_TOKEN": "gh-token-123456"})
    assert "s3cr3t-value" not in r.text("echo s3cr3t-value") and "gh-token-123456" not in r.text("gh-token-123456")


@pytest.mark.parametrize("secret", [
    "aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
    "STRIPE_SECRET_KEY=sk_live_51H8abcdefghijklmnop",
    "DATABASE_PASSWORD=hunter2hunter2",
    "GITLAB_TOKEN=glpat-abcdefghijklmnopqrst",
    "npm_abcdefghijklmnopqrstuvwxyz0123456789",
])
@known_gap("T126", "these secret shapes aren't recognised")
def test_more_secret_shapes_are_redacted(secret):
    value = secret.split("=", 1)[-1].strip() if "=" in secret else secret
    assert value not in Redactor({}).text(secret)


def test_exports_redact_secrets_again():
    doc = {"events": [{"data": {"text": "token ghp_" + "z" * 36}}]}
    assert "ghp_" + "z" * 36 not in json.dumps(redact_export(doc, redactor=Redactor({})))


@known_gap("T126", "gate and acceptance output is stored in evidence without redaction")
def test_gate_output_is_redacted_before_it_is_stored(engine):
    token = "ghp_" + "q" * 36
    p = engine.create_plan(engine.create_goal("G", "", auto_plan=False).id, "P", "", with_planner=False)
    t = engine.create_task(p.id, "Leaky check", "build", "fake: write src/a.txt a",
                           acceptance=[{"id": "leak", "kind": "command",
                                        "command": f'"{sys.executable}" -c "print(\'{token}\')"'}])
    run(engine.wait_idle())
    rows = engine.store.evidence(t.id)
    assert rows and all(token not in (r["output"] or "") for r in rows)
