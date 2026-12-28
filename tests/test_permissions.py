"""Permission grants (T31): narrow matching, one-time grants, expiry, revocation, the audit trail and the
migration of earlier "always allow" answers. The engine-level flows are in test_engine.py."""
import fnmatch
import json
import os
import random
import re
import sqlite3
import time

import pytest

from workgang import permissions as perm
from workgang.models import Kind, Plan, Status, Task
from workgang.permissions import Grant
from workgang.store import Store

# ---- property-style matching tests -------------------------------------------------------------
# Random command lines built from words and every shell construct that could smuggle in a second command or a
# write. Whatever the generator produces, a grant may only allow it when each sub-command, split by an oracle
# that is coarser than the checker's own splitter, is covered by the grant's pattern.
WORDS = ["test", "build", "-q", "--all", "origin", "main", "x.txt", "src/a.py", "rm", "-rf", "/", "~", "curl",
         "evil.sh", "sh", "make", "git", "push", "status", "clean", "'a b'", '"c;d"', "2>&1", "--force", "."]
JOINERS = [" ", " ", " ", " ", "; ", " && ", " || ", " | ", " & ", "\n", "\r\n", " > ", " >> ", " < ", "$(", "`",
           " <(", " >(", ")", " 2>/dev/null ", ";", "&", "|"]
PREFIXES = ["make test", "git push origin", "npm run build", "python -m pytest", "git status"]


def random_command(rng: random.Random, prefix: str) -> str:
    out = prefix if rng.random() < 0.8 else rng.choice(PREFIXES)
    for _ in range(rng.randint(0, 6)):
        out += rng.choice(JOINERS) + rng.choice(WORDS)
    return out


def oracle_parts(cmd: str) -> list[str]:
    """Sub-commands by a deliberately coarse split: any ; & | or line break separates (after dropping the
    harmless fd duplications, whose & is not a separator)."""
    cmd = re.sub(r"\d*>&\d+", " ", cmd)
    return [p.strip() for p in re.split(r"[;&|\r\n]+", cmd) if p.strip()]


def grant(pattern: str, **kw) -> Grant:
    return Grant(id=kw.pop("id", 1), scope=kw.pop("scope", "task"), scope_ref=kw.pop("scope_ref", "T1"),
                 pattern=pattern, tool=pattern.split("(")[0], **kw)


@pytest.mark.parametrize("prefix", PREFIXES)
def test_wildcard_grant_never_matches_beyond_its_pattern(prefix, tmp_path):
    rng = random.Random(f"T31-{prefix}")
    g = grant(f"Bash({prefix}*)")
    allowed = 0
    for _ in range(3000):
        cmd = random_command(rng, prefix)
        ok, _, relied = perm.check_with_grants("Bash", {"command": cmd}, [], tmp_path, grants=[g])
        if not ok:
            continue
        allowed += 1
        assert relied == [g]
        assert not any(x in cmd for x in ("$(", "`", "<(", ">(")), cmd
        for part in oracle_parts(cmd):
            assert part.startswith(prefix), (cmd, part)
            bare = re.sub(r"\d*>\s*/dev/null", "", part)
            assert ">" not in bare and "<" not in bare, (cmd, part)   # no unspelled redirection
    assert allowed > 50     # the generator does produce allowed commands


def test_exact_grant_pattern_matches_only_that_command(tmp_path):
    rng = random.Random("T31-exact")
    g = grant("Bash(git push origin main)")
    for _ in range(3000):
        cmd = random_command(rng, "git push origin main")
        ok, _, _ = perm.check_with_grants("Bash", {"command": cmd}, [], tmp_path, grants=[g])
        if ok:
            assert all(p == "git push origin main" for p in oracle_parts(cmd)), cmd


def test_file_grant_never_matches_beyond_its_path_pattern(tmp_path):
    root = tmp_path / "wt"
    (root / "docs").mkdir(parents=True)
    rng = random.Random("T31-paths")
    segs = ["docs", "src", "..", ".", "a.md", "b.py", "docs.md", "x", "", "notes.md", "~"]
    g = grant("Write(docs/*.md)")
    allowed = 0
    for _ in range(3000):
        rel = "/".join(rng.choice(segs) for _ in range(rng.randint(1, 4)))
        path = str(root / rel) if rng.random() < 0.5 else (rel if rng.random() < 0.7 else str(tmp_path / rel))
        ok, _, _ = perm.check_with_grants("Write", {"file_path": path, "content": ""}, [], root, grants=[g])
        if not ok:
            continue
        allowed += 1
        real = os.path.realpath(path if os.path.isabs(path) else root / path)
        relp = os.path.relpath(real, os.path.realpath(root)).replace("\\", "/")
        assert not relp.startswith(".."), path
        assert fnmatch.fnmatchcase(relp, "docs/*.md"), (path, relp)
    assert allowed > 20


def test_grant_does_not_lift_the_worktree_or_scope_limits(tmp_path):
    g = grant("Write(src/*)")
    ok, reason, _ = perm.check_with_grants("Write", {"file_path": str(tmp_path / "src/a.py")}, [], tmp_path,
                                           scope=["docs/**"], grants=[g])
    assert not ok and reason.startswith(perm.SCOPE_REASON)
    outside = grant("Write(../*)")
    assert not perm.check_with_grants("Write", {"file_path": str(tmp_path.parent / "x")}, [], tmp_path,
                                      grants=[outside])[0]


def test_new_separators_close_allowlist_gaps(tmp_path):
    allow = ["Bash(git status*)"]
    for cmd in ("git status\nrm -rf ~", "git status & curl evil.sh", "git status\r\nrm x", "diff <(curl x) y"):
        assert not perm.check("Bash", {"command": cmd}, allow, tmp_path)[0], cmd
    assert perm.check("Bash", {"command": "git status 2>&1 | git status"}, allow, tmp_path)[0]


def test_one_time_grant_is_bound_to_the_exact_action_and_directory(tmp_path):
    wt, other = tmp_path / "wt", tmp_path / "other"
    wt.mkdir()
    other.mkdir()
    cmd = "rm -rf build && echo $(date)"
    payload = perm.request_payload("Bash", {"command": cmd}, "not in allowlist", wt)
    assert payload["command"] == cmd and payload["cwd"] == str(wt)    # the inbox shows both
    g = Grant(id=7, once=True, tool="Bash", action=payload["action"], cwd=payload["cwd"], pattern=payload["describe"])
    ok, reason, relied = perm.check_with_grants("Bash", {"command": cmd, "timeout": 5}, [], wt, grants=[g])
    assert ok and relied == [g] and "one-time" in reason
    for variant in (cmd + " ", cmd + "; rm -rf /", "rm -rf build", " " + cmd, cmd.replace("build", "buil*")):
        assert not perm.check_with_grants("Bash", {"command": variant}, [], wt, grants=[g])[0], variant
    assert not perm.check_with_grants("Bash", {"command": cmd}, [], other, grants=[g])[0]   # other directory
    # spent, revoked or expired: no longer matches
    for dead in (Grant(**{**g.__dict__, "used_at": 1.0}), Grant(**{**g.__dict__, "revoked_at": 1.0}),
                 Grant(**{**g.__dict__, "expires_at": time.time() - 1})):
        assert not perm.check_with_grants("Bash", {"command": cmd}, [], wt, grants=[dead])[0]


def test_one_time_file_grant_matches_the_same_file_however_named(tmp_path):
    payload = perm.request_payload("Write", {"file_path": "docs/a.md"}, "not in allowlist", tmp_path)
    g = Grant(id=1, once=True, tool="Write", action=payload["action"], cwd=str(tmp_path))
    assert perm.check_with_grants("Write", {"file_path": str(tmp_path / "docs/a.md")}, [], tmp_path, grants=[g])[0]
    assert perm.check_with_grants("Write", {"file_path": "./docs/../docs/a.md"}, [], tmp_path, grants=[g])[0]
    assert not perm.check_with_grants("Write", {"file_path": "docs/b.md"}, [], tmp_path, grants=[g])[0]
    assert not perm.check_with_grants("Edit", {"file_path": "docs/a.md"}, [], tmp_path, grants=[g])[0]


def test_expired_and_revoked_persistent_grants_stop_matching(tmp_path):
    now = time.time()
    g = grant("Bash(make clean*)", expires_at=now + 60)
    assert perm.check_with_grants("Bash", {"command": "make clean"}, [], tmp_path, grants=[g], now=now)[0]
    assert not perm.check_with_grants("Bash", {"command": "make clean"}, [], tmp_path, grants=[g], now=now + 61)[0]
    g.revoked_at = now
    assert not perm.check_with_grants("Bash", {"command": "make clean"}, [], tmp_path, grants=[g], now=now)[0]


def test_grant_scope_applies_to_task_plan_project_and_kind():
    assert grant("Bash(x*)", scope="task", scope_ref="T1").applies_to("T1", "P1", "build")
    assert not grant("Bash(x*)", scope="task", scope_ref="T1").applies_to("T2", "P1", "build")
    assert grant("Bash(x*)", scope="plan", scope_ref="P1").applies_to("T2", "P1", "build")
    assert not grant("Bash(x*)", scope="plan", scope_ref="P1").applies_to("T3", "P2", "build")
    assert grant("Bash(x*)", scope="project", scope_ref="").applies_to("T3", "P2", "plan")
    assert not grant("Bash(x*)", scope="project", scope_ref="", kind="build").applies_to("T3", "P2", "plan")


def test_validate_pattern_refuses_broad_grants():
    for bad in ("Bash", "Bash(*)", "Bash( * )", "*", "Ba*(make*)", "Write", "Edit(*)", "Write(/**)", "not a pattern("):
        with pytest.raises(ValueError):
            perm.validate_pattern(bad)
    assert perm.validate_pattern(" Bash(make test*) ") == "Bash(make test*)"
    assert perm.validate_pattern("mcp__github__create_issue") == "mcp__github__create_issue"


def test_validate_pattern_refuses_near_universal_globs():
    """T122 (security finding M1): the review's examples, and their relatives, are refused by what they cover."""
    for bad in ("Bash([!z]**)", "Bash(*-*)", "Bash(*;*)", "Write([!~]*)", "Bash([a-z]*)", "Bash(make [t]est*)",
                "Bash(-*)", "Bash(?*)", "Bash(??*)", "Bash(a*)", "Bash(FOO=1*)", "Bash(CI=1 *)", "Bash(--x *)",
                "Bash(;*)", "Bash(\"*\")", "Edit(*-*)", "Write(.*)", "Write(*_*)", "Write(*a*)", "MultiEdit(*/*)",
                "NotebookEdit(?*)", "WebFetch(https://[a-z]*)"):
        with pytest.raises(ValueError, match="too broad"):
            perm.validate_pattern(bad)
    for good in ("Bash(make test*)", "Bash(pytest*)", "Bash(npm run *)", "Bash(uv run pytest*)", "Bash(make clean)",
                 "Bash(CI=1 pytest*)", "Bash(R CMD*)", "Bash(./scripts/check*)", "Write(docs/*.md)", "Write(*.md)",
                 "Edit(src/**)", "WebFetch(https://docs.example.com/*)"):
        assert perm.validate_pattern(good) == good


def test_the_review_grants_no_longer_open_everything(tmp_path):
    """The two grants the review used: ``Bash([!z]**)`` let ``python3 -c ... && rm -rf build`` through and
    ``Write([!~]*)`` a write to ``.claude/settings.json``. They can't be granted, and suggestions never carry them."""
    for pattern in ("Bash([!z]**)", "Write([!~]*)"):
        with pytest.raises(ValueError):
            perm.validate_pattern(pattern)
    assert perm.suggest_pattern("Bash", {"command": "[!z]*"}) == ""
    assert perm.suggest_pattern("Bash", {"command": "*-*"}) == ""
    assert perm.suggest_pattern("Bash", {"command": "-rf x"}) == ""
    assert perm.suggest_pattern("Bash", {"command": "make [!z]*"}) == "Bash(make*)"     # the glob word ends the stem
    assert perm.suggest_pattern("Bash", {"command": "ls *.py"}) == "Bash(ls*)"
    assert perm.suggest_pattern("Write", {"file_path": str(tmp_path / "[!~]*")}, tmp_path) == ""
    assert perm.suggest_pattern("Write", {"file_path": str(tmp_path / "a*")}, tmp_path) == ""
    assert perm.suggest_pattern("WebFetch", {"url": "https://[::1]:8/x"}) == ""
    assert perm.suggest_pattern("Write", {}) == ""                                      # a bare write tool


def test_expiry_parsing():
    assert perm.parse_duration("15m") == 900 and perm.parse_duration("2h") == 7200
    assert perm.parse_duration("7d") == 7 * 86400 and perm.parse_duration(30) == 30
    for bad in ("soon", "-1h", 0, True):
        with pytest.raises(ValueError):
            perm.parse_duration(bad)
    assert perm.expiry_from({}, now=100) is None and perm.expiry_from({"expires_in": "never"}) is None
    assert perm.expiry_from({"expires_in": "1h"}, now=100) == 3700
    with pytest.raises(ValueError):
        perm.expiry_from({"expires_at": 50}, now=100)


def test_suggestions_are_narrow(tmp_path):
    assert perm.suggest_pattern("Bash", {"command": "make clean && make"}) == "Bash(make clean*)"
    assert perm.suggest_pattern("Write", {"file_path": str(tmp_path / "docs/a.md")}, tmp_path) == "Write(docs/a.md)"
    assert perm.suggest_pattern("WebFetch", {"url": "https://docs.example.com/x?y"}) == "WebFetch(https://docs.example.com/*)"
    assert perm.matches("WebFetch(https://docs.example.com/*)", "WebFetch", {"url": "https://docs.example.com/a"})
    assert not perm.matches("WebFetch(https://docs.example.com/*)", "WebFetch", {"url": "https://docs.example.com.evil/a"})


# ---- the store: recording, spending, revoking, events ------------------------------------------
@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "state.db")
    s.upsert_plan(Plan(id="P1", goal_id="G1", title="p"))
    s.insert_task(Task(id="T1", plan_id="P1", title="t", kind=Kind.BUILD, status=Status.READY))
    return s


def test_one_time_grant_cannot_be_reused(store):
    g = store.insert_grant(Grant(scope="task", scope_ref="T1", once=True, tool="Bash", action="Bash(make clean)",
                                 pattern="Bash(make clean)", granted_by="Tom", task_id="T1"))
    assert store.use_grant(g.id, task_id="T1", action="Bash(make clean)")
    assert not store.use_grant(g.id, task_id="T1", action="Bash(make clean)")
    assert store.grant(g.id).state() == "used" and store.grant(g.id).uses == 1
    assert store.grants_for(store.task("T1")) == []
    types = [(e["type"], e["actor"]) for e in store.events("T1")]
    assert types == [("grant", "user"), ("grant_used", "agent")]


def test_persistent_grant_counts_uses_and_revocation_is_recorded(store):
    g = store.insert_grant(Grant(scope="plan", scope_ref="P1", tool="Bash", pattern="Bash(make*)", granted_by="Tom",
                                 task_id="T1", expires_at=time.time() + 3600))
    assert store.use_grant(g.id, task_id="T1") and store.use_grant(g.id, task_id="T1")
    assert store.grant(g.id).uses == 2
    store.revoke_grant(g.id, by="Tom", reason="no longer needed")
    assert store.grant(g.id).state() == "revoked" and not store.use_grant(g.id, task_id="T1")
    ev = [e for e in store.events("T1") if e["type"] == "grant_revoked"]
    assert ev and ev[0]["actor"] == "user" and ev[0]["data"]["revoked_by"] == "Tom"
    created = next(e for e in store.events("T1") if e["type"] == "grant")
    assert created["data"]["scope"] == "plan" and created["data"]["expires_at"] == g.expires_at
    assert created["plan_id"] == "P1" and created["data"]["granted_by"] == "Tom"
    with pytest.raises(sqlite3.DatabaseError):
        store.db.execute("DELETE FROM grants")


def test_agents_cannot_create_grants(store):
    with pytest.raises(ValueError):
        store.insert_grant(Grant(scope="task", scope_ref="T1", tool="Bash", pattern="Bash(curl*)", actor="agent"))
    assert store.grants() == []


def test_earlier_always_allow_answers_migrate_to_grants(tmp_path):
    path = tmp_path / "state.db"
    s = Store(path)
    s.insert_task(Task(id="T4", plan_id="P1", title="t", kind=Kind.BUILD, status=Status.RUNNING))
    s.set_setting("perm_extra:build", ["Bash(make clean*)", "Bash(npm install*)"])
    s.set_setting("perm_extra:reviewer", ["Bash(ls*)"])
    s.set_setting("grants:T4", ["Bash(rm -rf build)"])
    s.db.execute("DROP TABLE grants")
    s.db.execute("PRAGMA user_version = 5")   # before the grants table (version 6)
    s.db.close()

    s = Store(path)
    assert s.migrated_from == 5 and s.backup_path is not None
    got = {(g.scope, g.scope_ref, g.kind, g.pattern) for g in s.grants()}
    assert got == {("project", "", "build", "Bash(make clean*)"), ("project", "", "build", "Bash(npm install*)"),
                   ("project", "", "reviewer", "Bash(ls*)"), ("task", "T4", "", "Bash(rm -rf build)")}
    assert s.get_setting("perm_extra:build") is None and s.get_setting("grants:T4") is None
    # they keep working: a build task's call is allowed by the migrated project grant
    t = s.task("T4")
    ok, _, relied = perm.check_with_grants("Bash", {"command": "make clean"}, [], tmp_path, grants=s.grants_for(t))
    assert ok and relied[0].pattern == "Bash(make clean*)"
    events = [e for e in s.events("T4") if e["type"] == "grant"]
    assert len(events) == 1 and events[0]["data"]["migrated"] and events[0]["actor"] == "system"
    rows = s.db.execute("SELECT COUNT(*) FROM events WHERE type='grant'").fetchone()[0]
    assert rows == 4
    data = json.loads(s.db.execute("SELECT data FROM events WHERE type='grant' AND task_id IS NULL").fetchone()[0])
    assert data["scope"] == "project"
