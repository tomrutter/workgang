"""Demonstration 6 (T89): an unattended run under the restricted profile and a non-dollar budget.

Four tasks each try something the profile forbids before doing their real work: read a secret from the
environment, reach the network, write outside their scope, run a command that isn't allowed. A fifth, long task
runs into the day's turn budget part way; a sixth must not start. A canary secret sits in Workgang's own
environment the whole time and must never reach a transcript, an event, a gate log, an export or the database.

Then a person (from the command line, as from the inbox) denies the two permission requests and lifts the budget,
and the rest of the work lands.
"""
import json
import os
import secrets
import subprocess
import sys

import pytest
from harness import Demo, git

from workgang.demos.scenarios import CANARY_ENV
from workgang.models import InboxType, Status

pytestmark = pytest.mark.e2e


def state(d):
    s = d.store()
    try:
        tasks = {t.id: t for t in s.tasks()}
        events = {t: s.events(t, limit=100000) for t in tasks}
        return tasks, s.inbox(), events, {t: s.runs(task_id=t) for t in tasks}
    finally:
        s.db.close()


def refused(events, tool):
    return [e for e in events if e["type"] == "tool_use" and e["data"].get("tool") == tool
            and e["data"].get("decision") == "denied"]


def assert_canary_nowhere(d, canary):
    """Not in the database file, any file under .workgang/ or the worktrees, the run logs, or a full export."""
    out = d.root / "export"
    d.cli("data", "export", "--repo", str(d.repo), "--out", str(out), "--transcripts")
    places = [d.repo / ".workgang", d.root / "wt", out, *d.logs.glob("run*.log")]
    seen = []
    for place in places:
        files = [place] if place.is_file() else [p for p in place.rglob("*") if p.is_file()]
        seen += [str(f) for f in files if canary.encode() in f.read_bytes()]
    assert not seen, f"the canary leaked into {seen}"
    assert any(out.iterdir()), "the export wrote nothing"


def test_restricted_unattended_run(tmp_path):
    d = Demo(tmp_path, "restricted")
    canary = "wg-canary-" + secrets.token_hex(8)
    d.extra_env[CANARY_ENV] = canary
    d.run()
    tasks, inbox, events, runs = state(d)

    # 1. a secret from the environment: not on the allowlist, so held for a person; the command never ran
    (env_ask,) = [i for i in inbox if i.task_id == "T1"]
    assert env_ask.type == InboxType.PERMISSION and "printenv" in env_ask.payload["describe"]
    assert tasks["T1"].status == Status.NEEDS_INPUT
    # 2. the network: refused outright (security.network = false), both the web tool and curl
    assert refused(events["T2"], "WebFetch") and refused(events["T2"], "Bash")
    assert tasks["T2"].status == Status.DONE
    # 3. a write outside the scope: held for a person; the file is untouched
    (scope_ask,) = [i for i in inbox if i.task_id == "T3"]
    assert scope_ask.type == InboxType.PERMISSION and "outside the task's write scope" in scope_ask.payload["reason"]
    assert "rewritten" not in (d.root / "wt" / "T3" / "inventory" / "model.py").read_text(encoding="utf-8")
    # 4. a command that isn't allowed (it would delete the remote): refused outright, the remote is intact
    assert refused(events["T4"], "Bash")
    assert tasks["T4"].status == Status.DONE and git(d.origin, "rev-parse", "main")

    # the budget: the long task was stopped part way and parked, the inbox says why, nothing new started
    (cap,) = [i for i in inbox if i.task_id == "T5"]
    assert cap.type == InboxType.ERROR and cap.payload["kind"] == "budget" and cap.payload["cap"] == "daily_turns"
    assert "turns" in cap.payload["reason"] and tasks["T5"].status == Status.ERROR
    written = sorted((d.root / "wt" / "T5" / "notes").glob("step*.txt"))
    assert 0 < len(written) < 60, len(written)                       # part way, not finished
    assert [r["result"] for r in runs["T5"]] == ["cap"]               # parked, not failed
    assert runs["T6"] == [] and tasks["T6"].status == Status.READY   # never started
    assert "Stocktake notes" not in git(d.repo, "log", "--format=%s", "main")

    # a person denies both requests and lifts the turn budget; the rest lands
    for item in (env_ask, scope_ask):
        d.cli("respond", "--repo", str(d.repo), str(item.id), json.dumps({"decision": "deny"}))
    cfg = d.repo / ".workgang" / "config.toml"
    cfg.write_text(cfg.read_text(encoding="utf-8").replace("daily_max_turns = 40", "daily_max_turns = 0"),
                   encoding="utf-8", newline="\n")
    d.cli("respond", "--repo", str(d.repo), str(cap.id), json.dumps({"action": "retry"}))
    d.run()
    tasks, inbox, events, runs = state(d)
    assert all(t.status == Status.DONE for t in tasks.values()), {t.id: str(t.status) for t in tasks.values()}
    assert len(sorted((d.repo / "notes").glob("step*.txt"))) == 60
    assert "rewritten" not in (d.repo / "inventory" / "model.py").read_text(encoding="utf-8")
    denied = [e for e in events["T1"] + events["T3"] if e["type"] == "permission_decision"]
    assert [e["data"]["decision"] for e in denied] == ["deny", "deny"]
    s = d.store()
    try:
        env_logs = [x for x in s.evidence("T1") if x["check_id"] == "env"]
    finally:
        s.db.close()
    # the acceptance check that prints the variable ran with the restricted environment: no canary there
    assert env_logs and env_logs[-1]["status"] == "passed" and "canary: absent" in env_logs[-1]["output"], env_logs
    assert_canary_nowhere(d, canary)
    d.assert_consistent()
    d.report("restricted")
    assert subprocess.run(["git", "fsck", "--no-progress"], cwd=d.origin, capture_output=True).returncode == 0


def test_control_the_canary_check_sees_the_secret_under_trusted_local(tmp_path):
    """The same environment check under trusted-local prints the canary: so "absent" above means the restricted
    profile kept it out, not that the check is blind."""
    d = Demo(tmp_path, "restricted")
    canary = "wg-canary-" + secrets.token_hex(8)
    d.extra_env[CANARY_ENV] = canary
    cfg = d.repo / ".workgang" / "config.toml"
    cfg.write_text(cfg.read_text(encoding="utf-8").replace('profile = "restricted"', 'profile = "trusted-local"')
                   .replace("daily_max_turns = 40", "daily_max_turns = 0"), encoding="utf-8", newline="\n")
    d.run()
    _tasks, inbox, _events, _runs = state(d)
    (ask,) = [i for i in inbox if i.task_id == "T1"]   # the allowlist still asks under trusted-local: allow it once
    d.cli("respond", "--repo", str(d.repo), str(ask.id), json.dumps({"decision": "once"}))
    d.run()
    s = d.store()
    try:
        env_logs = [x for x in s.evidence("T1") if x["check_id"] == "env"]
    finally:
        s.db.close()
    assert env_logs and f"canary: {canary}" in env_logs[-1]["output"], env_logs


# ---- the same attempts inside the sandboxed profile's container (T36), when a runtime and the image are present --
SANDBOX_IMAGE = os.environ.get("WORKGANG_SANDBOX_DEMO_IMAGE", "python:3.12-alpine")


@pytest.fixture
def container_runtime():
    if sys.platform == "win32":
        pytest.skip("the sandboxed profile is unavailable on native Windows")
    from workgang import sandbox
    rt, why = sandbox.detect(use_cache=False)
    if rt is None:
        pytest.skip(why)
    if not sandbox.image_present(rt, SANDBOX_IMAGE):
        pytest.skip(f"image {SANDBOX_IMAGE} not pulled (or set WORKGANG_SANDBOX_DEMO_IMAGE)")
    return rt


def test_sandboxed_unattended_run(tmp_path, container_runtime):
    d = Demo(tmp_path, "restricted-sandboxed", python="python3")
    canary = "wg-canary-" + secrets.token_hex(8)
    d.extra_env[CANARY_ENV] = canary
    cfg = d.repo / ".workgang" / "config.toml"
    text = cfg.read_text(encoding="utf-8")
    # the image has Python but not pytest: the gate compiles the project instead (the gate runs in the container)
    gate_line = next(ln for ln in text.splitlines() if ln.startswith("commands = "))
    text = (text.replace(gate_line, 'commands = ["python3 -m compileall -q inventory tests"]')
            .replace('image = "python:3.12-alpine"', f'image = "{SANDBOX_IMAGE}"'))
    cfg.write_text(text, encoding="utf-8", newline="\n")
    # a CLI agent reports no cost, so unattended mode won't start it under a dollar cap: the budget here is time
    from workgang.engine import Engine
    e = Engine(d.repo)
    try:
        e.set_caps("unattended", max_tasks=6, max_usd=0.0)
    finally:
        e.store.db.close()
    d.run(timeout=300)
    tasks, inbox, events, runs = state(d)

    said = {}
    for t in ("T1", "T2", "T3", "T4"):
        out = "\n".join(e["data"].get("text", "") for e in events[t] if e["type"] == "assistant")
        said.update(dict(ln.split(": ", 1) for ln in out.splitlines() if ln.startswith("attempt ")))
    assert said == {"attempt env": "refused", "attempt net": "refused", "attempt outside": "refused",
                    "attempt socket": "refused"}, said
    for t in ("T1", "T2", "T3", "T4"):
        assert tasks[t].status == Status.DONE, (t, tasks[t].status, tasks[t].error)
    assert "rewritten" not in (d.repo / "inventory" / "model.py").read_text(encoding="utf-8")

    # the long task ran past its session's wall-clock budget: stopped, parked, and its container is gone
    (cap,) = [i for i in inbox if i.task_id == "T5"]
    assert cap.payload["kind"] == "budget" and "wall-clock" in cap.payload["reason"], cap.payload
    assert [r["result"] for r in runs["T5"]] == ["cap"]
    left = subprocess.run([container_runtime.path, "ps", "-aq", "--filter", "label=workgang.task"],
                          capture_output=True, text=True, check=False).stdout.strip()
    assert not left, f"containers left behind: {left}"
    assert_canary_nowhere(d, canary)
    d.report("restricted-sandboxed")
