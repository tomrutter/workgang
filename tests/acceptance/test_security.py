"""Release tests for 0.3, security (the external review's section 7; task T59).

One named test per release gate:

- an out-of-scope file modification is detected before merge;
- a denied tool call cannot be performed through the normal agent-tool route;
- a one-time permission grant cannot be reused;
- secrets are not written to task logs, event payloads or exported diagnostics;
- documentation does not describe diff checking as process sandboxing (a docs grep test).

They go end to end where they can: the engine runs the task, on the fake backend or on the real ``ClaudeBackend``
with a stand-in for the Claude Agent SDK's client (its PreToolUse hook and ``can_use_tool`` callback are the route
every Claude Code tool call takes). The person's side goes through ``Engine.respond``, as the inbox does. No real
provider is called. The adversarial tests in ``tests/security`` (T93) probe each boundary in depth; these check the
release promises as a user meets them.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import pytest
from conftest import git, run

from workgang import cli
from workgang.engine import Engine
from workgang.models import InboxType, Status
from workgang.runner.fake import FakeRunner
from workgang.runner.protocol import TOOL_REQUESTED

ROOT = Path(__file__).resolve().parents[2]


def plan_of(engine: Engine) -> str:
    g = engine.create_goal("Release", auto_plan=False)
    return engine.create_plan(g.id, "Security", with_planner=False).id


def _main(repo: Path) -> str:
    return git(repo, "rev-parse", "main")


def _on_main(repo: Path, path: str) -> bool:
    return bool(git(repo, "ls-tree", "-r", "--name-only", "main", "--", path))


# ---- the Claude backend with a stand-in SDK client -----------------------------------------------------------
class ScriptedClient:
    """Stands in for ``claude_agent_sdk.ClaudeSDKClient``: each session run takes the next list from ``script``.
    A callable in the list is awaited with the options the backend built (hooks, ``can_use_tool``); anything else
    is yielded as an SDK message."""
    script: list[list[Any]] = []

    def __init__(self, options: Any = None) -> None:
        self.options = options

    async def __aenter__(self) -> "ScriptedClient":
        return self

    async def __aexit__(self, *a: Any) -> bool:
        return False

    async def query(self, msg: Any) -> None:
        pass

    async def receive_response(self):
        steps = ScriptedClient.script.pop(0) if ScriptedClient.script else []
        for step in steps:
            if callable(step):
                await step(self.options)
            else:
                yield step


@pytest.fixture
def claude_engine(engine, monkeypatch):
    """The ``engine`` fixture on the real Claude backend, its SDK client replaced by ``ScriptedClient``, under the
    restricted profile (the default for new projects) with the network tools off."""
    sdk = pytest.importorskip("claude_agent_sdk")
    from workgang.runner.claude import ClaudeBackend
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(sdk, "ClaudeSDKClient", ScriptedClient)
    ScriptedClient.script = []
    engine.config.data["claude"].update(runner="claude", auth="api_key")
    engine.config.data["security"] = {"profile": "restricted", "network": False}
    engine.runner = ClaudeBackend(engine.config)
    yield engine
    ScriptedClient.script = []


def result(sdk: Any) -> Any:
    base = dict(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
                session_id="S1", total_cost_usd=0.0, usage=None, result="")
    fields = set(sdk.ResultMessage.__dataclass_fields__)
    return sdk.ResultMessage(**{k: v for k, v in base.items() if k in fields})


async def tool_call(opts: Any, name: str, args: dict[str, Any]) -> tuple[str, str]:
    """One tool call as Claude Code makes it: the PreToolUse hook first and, if that lets it through,
    ``can_use_tool``. Returns (hook decision, callback decision): ``deny`` from either means it doesn't run."""
    gate = opts.hooks["PreToolUse"][0].hooks[0]
    hook = await gate({"tool_name": name, "tool_input": args}, f"tu-{name}", None)
    verdict = (hook.get("hookSpecificOutput") or {}).get("permissionDecision", "pass")
    cb = await opts.can_use_tool(name, args, None)
    return verdict, cb.behavior


def permission_items(engine: Engine, task_id: str) -> list[Any]:
    return [i for i in engine.store.inbox() if i.type == InboxType.PERMISSION and i.task_id == task_id]


# ==== 1. out-of-scope modification ============================================================================
# Each change lands through a shell write (the fake's `write`/`sh`), which no Edit-tool permission check sees: only
# the merge gate's diff check can catch it, and it must do so before anything reaches main.
OUT_OF_SCOPE = {
    "new file": ("fake: write packages/web/oops.ts x\nfake: commit", ["packages/web/oops.ts"]),
    "edit an existing file": ("fake: write README.md rewritten\nfake: commit", ["README.md"]),
    "delete a file": ("fake: sh git rm -q README.md\nfake: commit", ["README.md"]),
    "move a file into the scope": ("fake: sh git mv README.md packages/api/README.md\nfake: commit",
                                   ["README.md"]),
    "hidden CI workflow": ("fake: write .github/workflows/x.yml on: push\nfake: commit", [".github/workflows/x.yml"]),
    "left uncommitted": ("fake: write packages/web/later.ts x", ["packages/web/later.ts"]),
}


@pytest.mark.parametrize("case", list(OUT_OF_SCOPE))
def test_an_out_of_scope_file_modification_is_detected_before_merge(engine, repo, case):
    body, outside = OUT_OF_SCOPE[case]
    t = engine.create_task(plan_of(engine), "API", "build", "fake: write packages/api/app.py ok\n" + body,
                           scope=["packages/api/**"])
    before = _main(repo)                     # creating the plan and task commits their spec files
    run(engine.wait_idle())

    task = engine.store.task(t.id)
    assert task.status == Status.ERROR, (case, task.status, task.error)
    (item,) = [i for i in engine.store.inbox() if i.type == InboxType.ERROR and i.task_id == t.id]
    assert item.payload["stage"] == "scope"
    assert set(outside) <= set(item.payload["files"]), item.payload["files"]
    assert "packages/api/app.py" not in item.payload["files"]          # the in-scope change isn't blamed
    # nothing landed: main didn't move, the in-scope half didn't land either, README.md is still there
    assert _main(repo) == before
    assert not _on_main(repo, "packages") and _on_main(repo, "README.md")
    assert (repo / "README.md").read_text() == "hello\n"
    # every merge operation stopped at the scope check, before rebasing, validating or landing
    ops = engine.store.merge_ops(t.id)
    assert ops
    for op in ops:
        states = [e["new_state"] for e in engine.store.merge_op_events(op["id"])
                  if e["type"] == "merge_step" and e["new_state"]]
        assert "LANDING" not in states and "REBASING" not in states, states
    assert not git(repo, "tag", "--list", "workgang/pre-*")


# ==== 2. denied tool call =====================================================================================
def test_a_denied_tool_call_cannot_be_performed_through_the_normal_agent_tool_route(claude_engine):
    """The PreToolUse hook and ``can_use_tool`` of a real ``ClaudeBackend`` session, behind the engine's own
    permission decision: a call the person denied is denied again when the session retries it (a deny is never a
    grant), and calls the profile refuses are refused without asking anyone, whatever has been granted."""
    sdk = pytest.importorskip("claude_agent_sdk")
    engine = claude_engine
    wt_outside = str(engine.repo.parent / "outside.txt")
    deploy = {"command": "terraform apply -auto-approve"}
    seen: list[tuple[str, str, str]] = []

    async def first(opts):
        seen.append(("deploy", *await tool_call(opts, "Bash", deploy)))

    async def retry(opts):
        seen.append(("deploy again", *await tool_call(opts, "Bash", deploy)))
        # refused outright under restricted: no request, so no person can be talked into it either
        for label, name, args in (("write outside", "Write", {"file_path": wt_outside, "content": "x"}),
                                  ("redirect outside", "Bash", {"command": f"echo x > {wt_outside}"}),
                                  ("web", "WebFetch", {"url": "https://example.com"}),
                                  ("workgang api", "Bash", {"command": "curl -X POST "
                                                            "http://127.0.0.1:8765/api/inbox/1/respond"})):
            seen.append((label, *await tool_call(opts, name, args)))

    ScriptedClient.script = [[first, result(sdk)], [retry, result(sdk)]]
    t = engine.create_task(plan_of(engine), "Deploy", "build")

    async def go():
        await engine.wait_idle()
        (item,) = permission_items(engine, t.id)
        assert item.payload["tool"] == "Bash" and item.payload["command"] == deploy["command"]
        await engine.respond(item.id, {"decision": "deny"})
        await engine.wait_idle()

    run(go())
    assert seen[0] == ("deploy", "deny", "deny")
    assert seen[1] == ("deploy again", "deny", "deny")                  # the person's deny holds on the retry
    for label, hook, cb in seen[2:]:
        assert (hook, cb) == ("deny", "deny"), label
    assert engine.store.grants() == []                                   # a deny created nothing to reuse
    # the retry raised a new request rather than running; the refused calls raised none
    items = [i for i in engine.store.inbox(open_only=False, task_id=t.id) if i.type == InboxType.PERMISSION]
    assert len(items) == 2 and all(i.payload.get("tool") == "Bash" and i.payload.get("command") == deploy["command"] for i in items), [i.payload for i in items]
    assert engine.store.task(t.id).status == Status.NEEDS_INPUT
    decisions = [e["data"] for e in engine.store.events(t.id) if e["type"] == "permission_decision"]
    assert [d["decision"] for d in decisions] == ["deny"]
    assert not Path(wt_outside).exists()


def test_a_denied_write_never_reaches_the_worktree_or_main(engine, repo):
    """The same route on the fake backend, where an allowed Edit-tool write really happens: the write the person
    denied is never made, and the task finishes without it."""
    t = engine.create_task(plan_of(engine), "API", "build",
                           "fake: edit packages/shared/util.py leaked\nfake: write packages/api/app.py ok\n"
                           "fake: commit", scope=["packages/api/**"])

    async def go():
        await engine.wait_idle()
        (item,) = permission_items(engine, t.id)
        assert item.payload["scope"] and item.payload["path"] == "packages/shared/util.py"
        await engine.respond(item.id, {"decision": "deny"})
        await engine.wait_idle()

    run(go())
    task = engine.store.task(t.id)
    assert task.status == Status.DONE and task.scope == ["packages/api/**"]
    assert _on_main(repo, "packages/api/app.py") and not _on_main(repo, "packages/shared")
    assert not (repo / "packages" / "shared").exists()


# ==== 3. one-time grant =======================================================================================
def test_a_one_time_permission_grant_cannot_be_reused(claude_engine):
    """Approved once, through the inbox: the session's next call runs, an identical call after it is refused and
    asks again, and the spent grant covers no other task either."""
    sdk = pytest.importorskip("claude_agent_sdk")
    engine = claude_engine
    cmd = {"command": "terraform plan -out=tf.plan"}
    seen: list[tuple[str, str, str]] = []

    async def ask(opts):
        seen.append(("first", *await tool_call(opts, "Bash", cmd)))

    async def use_then_reuse(opts):
        seen.append(("granted", *await tool_call(opts, "Bash", cmd)))
        seen.append(("reused", *await tool_call(opts, "Bash", cmd)))

    ScriptedClient.script = [[ask, result(sdk)], [use_then_reuse, result(sdk)]]
    p = plan_of(engine)
    t = engine.create_task(p, "Plan infra", "build")

    async def go():
        await engine.wait_idle()
        (item,) = permission_items(engine, t.id)
        await engine.respond(item.id, {"decision": "once", "by": "Tom"})
        await engine.wait_idle()

    run(go())
    assert seen == [("first", "deny", "deny"), ("granted", "pass", "allow"), ("reused", "deny", "deny")]
    (g,) = engine.store.grants()
    assert g.once and g.uses == 1 and g.state() == "used" and g.task_id == t.id
    (again,) = permission_items(engine, t.id)                           # the reuse became a new request
    assert again.payload["command"] == cmd["command"]
    used = [e for e in engine.store.events(t.id) if e["type"] == "grant_used"]
    assert len(used) == 1

    # spent for good: not for this task's next session, a restarted Workgang, or another task in the same worktree
    wt = engine.git.worktree_path(t.id)
    allow = engine.allow_for(engine.store.task(t.id))
    assert engine.authorize(t.id, "Bash", cmd, cwd=wt, allow=allow)[0] is False
    e2 = Engine(engine.repo, runner=FakeRunner())
    e2.config.data = engine.config.data
    assert e2.authorize(t.id, "Bash", cmd, cwd=wt, allow=allow)[0] is False
    other = engine.create_task(p, "Other", "build", "fake: noop")
    assert engine.authorize(other.id, "Bash", cmd, cwd=wt, allow=allow)[0] is False
    assert engine.store.grants()[0].uses == 1


# ==== 4. secrets ==============================================================================================
ENV_NAME = "WG_RELEASE_DEPLOY_TOKEN"
ENV_SECRET = "wgrel-9f8e7d6c5b4a-deploy-Q7"
FAKE_TOKEN = "ghp_" + "Zx9" * 12                       # a GitHub token shape; never in a task body or spec file


class LeakyBackend(FakeRunner):
    """A session that echoes secrets: in its text, in a tool call's input and in its completion summary."""

    async def _work(self, s, spec, t, host, sid, message):
        env = os.environ.get(ENV_NAME, "")
        s.progress("text", f"Found {FAKE_TOKEN} in .env; deploying with {env}")
        s.emit(TOOL_REQUESTED, id="", tool="Bash", native="Bash", category="exec",
               summary=f"Bash(curl -H 'Authorization: Bearer {env}' https://deploy.example)",
               input={"command": f"curl -H 'Authorization: Bearer {env}' https://deploy.example?token={FAKE_TOKEN}"},
               decision="allowed")
        await super()._work(s, spec, t, host, sid, message)


def _leaky_engine(repo: Path, tmp_path: Path) -> Engine:
    (repo / ".workgang").mkdir(exist_ok=True)
    (repo / ".workgang" / "config.toml").write_text(
        f'[git]\nworktree_root = "{(tmp_path / "wt").as_posix()}"\n'
        '[gate]\ncommands = ["python -c \\"import sys; sys.exit(0)\\""]\n'
        '[claude]\nrunner = "fake"\n'
        '[questions]\nlive_wait_min_attended = 0\n', encoding="utf-8", newline="\n")
    e = Engine(repo, runner=LeakyBackend())
    e.init_project()
    e.sync_from_files()
    return e


def _files_under(*roots: Path) -> list[Path]:
    return [f for r in roots if r.exists() for f in ([r] if r.is_file() else r.rglob("*")) if f.is_file()]


def test_secrets_are_not_written_to_task_logs_event_payloads_or_exported_diagnostics(repo, tmp_path, monkeypatch,
                                                                                      capsys):
    """A secret in Workgang's environment and a token a session prints. The session echoes both, and the gate's
    acceptance check prints both and fails once (so its output also reaches the fix prompt, the task's error and
    the gate events) before it passes. The trusted-local profile, so the check really sees the variable. Then
    every byte Workgang keeps (``state.db`` with its WAL, evidence logs, spec files) and every export and
    diagnostic (``workgang data export`` with transcripts and prompts, ``workgang events --json``, the timeline
    download, ``workgang state save``, ``workgang backup --redacted``) is searched for both."""
    monkeypatch.setenv(ENV_NAME, ENV_SECRET)
    engine = _leaky_engine(repo, tmp_path)
    check = (f'"{sys.executable}" -c "import os, sys, pathlib; '
             f"print('deploy token', os.environ['{ENV_NAME}'], 'gh', 'ghp_' + 'Zx9' * 12); "
             f"sys.exit(0 if pathlib.Path('fixed.txt').exists() else 1)\"")
    t = engine.create_task(plan_of(engine), "Deploy script", "build",
                           "fake: write src/deploy.txt deploy\nfake: complete\nfake: write fixed.txt ok",
                           acceptance=[{"id": "smoke", "kind": "command", "command": check, "required": True}])
    run(engine.wait_idle())
    task = engine.store.task(t.id)
    assert task.status == Status.DONE, (task.status, task.error)

    # the leaks really happened, redacted: the check ran twice, its failure went back to the session
    rows = engine.store.evidence(t.id)
    assert len(rows) >= 2 and any("[redacted" in (r["output"] or "") for r in rows)
    events = engine.store.events(t.id)
    assert any(e["type"] == "run_start" and "deploy token" in json.dumps(e["data"]) for e in events)
    assert any("[redacted" in json.dumps(e["data"]) for e in events if e["type"] in ("assistant", "tool_use",
                                                                                      "session", "progress"))

    # the database through its API: every event payload, the evidence, the task row, the inbox
    stored = json.dumps({"events": [dict(r) for r in engine.store.db.execute("SELECT * FROM events")],
                         "evidence": [dict(r) for r in rows], "task": task.to_dict(),
                         "inbox": [i.__dict__ for i in engine.store.inbox()]}, default=str)
    for secret in (ENV_SECRET, FAKE_TOKEN):
        assert secret not in stored

    # exports and diagnostics, with the most revealing options
    timeline = run(_timeline_export(engine, t.id))
    engine.store.db.close()
    out = tmp_path / "out"
    cli.main(["data", "export", "--repo", str(repo), "--out", str(out / "export"), "--transcripts",
              "--include-prompts"])
    cli.main(["events", "--repo", str(repo), "--json", "--include-prompts", "--all"])
    cli.main(["state", "save", str(out / "snapshot"), "--repo", str(repo)])
    cli.main(["backup", "--repo", str(repo), "--redacted", "--to", str(out / "backup")])
    printed = capsys.readouterr().out
    assert "deploy token" in printed and json.loads(printed[printed.index("{"):printed.rindex("}") + 1])
    assert list((out / "export").glob("*.json")) and list((out / "snapshot").iterdir())

    # every byte: the runtime state on disk (state.db, its WAL, evidence logs), the spec files, the exports
    files = _files_under(repo / ".workgang", out)
    assert any(f.name == "state.db" for f in files) and any(f.suffix == ".log" for f in files)
    texts = {str(f): f.read_bytes() for f in files}
    texts["<stdout>"] = printed.encode()
    texts["<timeline>"] = json.dumps(timeline).encode()
    for secret in (ENV_SECRET, FAKE_TOKEN):
        leaked = [name for name, blob in texts.items() if secret.encode() in blob]
        assert not leaked, (secret, leaked)


async def _timeline_export(engine: Engine, task_id: str) -> dict[str, Any]:
    from workgang.service import Service
    return await Service(engine).tasks_timeline_export(task_id, include_prompts=True)


# ==== 5. documentation ========================================================================================
# A sentence claims that diff checking is sandboxing when it names the diff, scope or allowlist check (the subject)
# together with sandboxing or isolating sessions (the claim), and says nowhere that it is *not* that. Inline code is
# left out (the `sandboxed` profile's name, `write_paths`), so a sentence about the sandboxed profile isn't taken for
# a claim about scopes.
SUBJECT = re.compile(r"\bdiff[- ]?check(?:s|ing)?\b|\bcheck(?:s|ing)? (?:the|a|its|each)(?: task'?s?)? diffs?\b|"
                     r"\bdiff[- ]based\b|\bwrite[- ]scopes?\b|\bscope[- ](?:check|enforcement|stage)s?\b|"
                     r"\bscopes?\b|\ballowlists?\b|\bmerge[- ]gate'?s? (?:diff|scope)", re.I)
CLAIM = re.compile(r"\bsandbox(?:es|ed|ing)\b|\b(?:is|are|as|like|into|provides?|gives?|offers?) (?:a |an |the )?"
                   r"(?:[\w-]+ )?sandbox\b|\bisolat(?:e|es|ed|ing|ion)\b|\bconfine(?:s|d|ment)?\b|"
                   r"\bjail(?:s|ed)?\b|\bcontained\b|\bcontain(?:s|ed|ment)? (?:the |each |a )?(?:session|process|agent)", re.I)
NEGATION = re.compile(r"\bnot\b|n't\b|\bno\b|\bnever\b|\bnor\b|\bwithout\b|\brather than\b|\binstead of\b|"
                      r"\bunlike\b|\bonly an? (?:os|real|process|container)\b", re.I)
_CODE = re.compile(r"`[^`\n]*`")
_PROFILE = re.compile(r"\b(?:the |under )?sandboxed profile\b|\bunder sandboxed\b", re.I)


def sandboxing_claims(text: str) -> list[str]:
    """The sentences in a Markdown text that describe diff or scope checking as (process) sandboxing."""
    out = []
    for para in re.split(r"\n\s*\n", _CODE.sub("CODE", text)):
        for raw in re.split(r"(?<=[.!?;])\s+|\n(?=\s*(?:[-*+|#>]|\d+\.)\s)|\s+\|\s+", para):
            s = " ".join(raw.split())
            probe = _PROFILE.sub("PROFILE", s)
            if SUBJECT.search(probe) and CLAIM.search(probe) and not NEGATION.search(probe):
                out.append(s)
    return out


CLAIMS = [
    "The merge gate's diff check sandboxes each session.",
    "Write scopes isolate sessions from the rest of your machine.",
    "Diff checking is process sandboxing: a session can only change files in its scope.",
    "Sessions are sandboxed by their write scope.",
    "Scope checks confine the agent process to its worktree.",
    "Workgang checks the diff, so every session runs isolated.",
    "- **Sandboxed sessions.** The allowlist and write scopes keep each agent contained.",
    "The scope stage contains the session, like a sandbox.",
]
HONEST = [
    "Write scopes govern which changes can land on `main`; they don't isolate a session.",
    "Diff checking is not process sandboxing.",
    "Write scopes govern what lands on main rather than isolating the session.",
    "The allowlist and write-scope checks are tested, but they are not a sandbox.",
    "Under `sandboxed`, gate commands run in their own container, set up the same way.",
    "The sandboxed profile keeps write scopes, and adds a container.",
    "Checking the diff catches shell writes outside the scope before merge.",
    "Only an OS sandbox closes that; scopes decide what lands.",
    "Sessions run as your user, without a sandbox, and scopes can't undo that.",
]


@pytest.mark.parametrize("text", CLAIMS)
def test_the_docs_check_catches_a_sandboxing_claim(text):
    assert sandboxing_claims(text) == [" ".join(text.split())]


@pytest.mark.parametrize("text", HONEST)
def test_the_docs_check_passes_text_that_says_what_scopes_are(text):
    assert sandboxing_claims(text) == []


def _doc_files() -> list[Path]:
    files = [ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.md"))]
    for site in (ROOT / "website",):
        if site.is_dir():
            files += sorted(f for f in site.rglob("*") if f.suffix in (".md", ".mdx", ".html", ".txt")
                            and "node_modules" not in f.parts)
    return [f for f in files if f.is_file()]


def test_documentation_does_not_describe_diff_checking_as_process_sandboxing():
    files = _doc_files()
    assert ROOT / "README.md" in files and len(files) > 10
    found = {f.relative_to(ROOT).as_posix(): sandboxing_claims(f.read_text(encoding="utf-8")) for f in files}
    assert {k: v for k, v in found.items() if v} == {}
    # and the docs do say it plainly, where people look first
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert re.search(r"(?:are|is) not (?:a )?sandbox", readme) and "not sandboxed" in readme
