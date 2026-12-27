"""Interface contracts between dependent tasks (decision T25, built in T26).

A task declares the files it hands to other tasks with ``produces:`` and the files it builds on with
``consumes:``, both lists of repo paths in its front matter. The path is the contract's identity::

    produces:
    - api/openapi.yaml                       # any file type
    - path: api/events.md
      check: python tools/check_events.py    # optional validation, a T13 command check (string or mapping)
    consumes:
    - db/schema.sql

The rules:

- ``consumes:`` adds an implicit dependency edge from the consumer to the path's producer (:func:`edges`), so
  ``dag.validate`` catches cycles and the critical path and downstream counts include it.
- A consumed contract is *ready* when its file is on main (:func:`waiting`). The producer can land it early with
  :func:`publish` (``Engine.publish_contract``), while it keeps working; the consumer becomes ready then, not when
  the producer finishes. A dependency named in ``depends_on`` still waits for the task to be done.
- A consumer records the blob SHA of each consumed contract when its session starts (:func:`pin`).
- Changing a published contract that a started consumer has pinned goes to a person as an inbox decision
  (:func:`hold`, a ``review`` item with ``payload.kind == "contract_change"``). On approval, running and waiting
  consumers are messaged and landed ones raise an inbox item naming them (:func:`decide`, a ``review`` item with
  ``payload.kind == "contract_stale"``, which a person acknowledges).
- Re-validation (T95): before a consumer's merge, :func:`recheck` sends it back once to its session when a
  contract it pinned has since changed on main and its branch does not carry the new version yet, so it is
  re-checked against the version it will land beside. A consumer that has not started yet simply starts from the
  new version on main (its worktree and briefing come from main). The merge gate records the consumed contracts'
  blob SHAs on the candidate it validated (op data ``contracts`` and a ``contract_versions`` event).
- Validation is an optional ``check:`` per produced path, in T13's command-check format. It runs (and is recorded
  as evidence) when the contract is published and before the producer's merge gate.

Plan lint (``planlint``) reports the declaration errors from :func:`lint`: a consumed path with no producer, a path
with several producers, a produced path outside the producer's write scope, a task consuming its own contract.
"""
from __future__ import annotations

import dataclasses
import re
from collections.abc import Callable, Iterable, Sequence
from pathlib import PurePosixPath
from typing import Any

from . import scopes
from .models import TERMINAL, InboxType, Status, Task, check_transition, normalise_check

CHANGE_KIND = "contract_change"      # payload.kind of the review inbox item for a contract change
STALE_KIND = "contract_stale"        # payload.kind of the review item for a landed consumer of a changed contract
_GLOB = re.compile(r"[*?\[\]{}]")
_DEAD = (Status.REJECTED, Status.CANCELLED)


# ==== declaration =============================================================================
def normalise_path(raw: Any, where: str) -> str:
    """One contract path: repo-relative, forward slashes, no globs, no ``..``. Raises ValueError."""
    if not isinstance(raw, str):
        raise ValueError(f"{where}: a contract is a repo path (text), not {raw!r}")
    p = scopes.norm(raw)
    if not p or p.endswith("/"):
        raise ValueError(f"{where}: {raw!r} is not a file path")
    if _GLOB.search(p):
        raise ValueError(f"{where}: {raw!r} is a pattern; a contract names one file (its path is its identity)")
    if ".." in PurePosixPath(p).parts:
        raise ValueError(f"{where}: contract path may not contain '..': {raw!r}")
    return p


def normalise_consumes(value: Any) -> list[str]:
    """A task's ``consumes:`` list in canonical form (deduplicated, in order). Raises ValueError."""
    if value is None or value == "" or value == []:
        return []
    if isinstance(value, str):
        value = [x for x in re.split(r"[\n,]", value) if x.strip()]
    if not isinstance(value, list):
        raise ValueError(f"consumes must be a list of repo paths, not {type(value).__name__}")
    out = [normalise_path(v, f"consumes[{i}]") for i, v in enumerate(value)]
    return list(dict.fromkeys(out))


def default_check_id(path: str) -> str:
    """The evidence id of a contract's check when none is given: ``contract.<path>``, made a valid check id."""
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", path.replace("/", ".")).strip(".-") or "file"
    return ("contract." + slug)[:64]


def normalise_contract_check(raw: Any, path: str, where: str) -> dict[str, Any] | None:
    """A produced path's ``check:``: a shell command, or a T13 check mapping whose kind is ``command``."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        raw = {"command": raw}
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: check must be a command line or a command check mapping, not {raw!r}")
    raw = {"id": default_check_id(path), "kind": "command", **raw}
    try:
        check = normalise_check(raw)
    except ValueError as e:
        raise ValueError(f"{where}: check: {str(e).split(': ', 1)[-1]}") from None
    if check["kind"] != "command":
        raise ValueError(f"{where}: a contract check must be a command check, not {check['kind']}")
    return check


def normalise_produces(value: Any) -> list[dict[str, Any]]:
    """A task's ``produces:`` list in canonical form: ``[{"path": str, "check": dict | None}]``. Raises ValueError."""
    if value is None or value == "" or value == []:
        return []
    if isinstance(value, str):
        value = [x for x in re.split(r"[\n,]", value) if x.strip()]
    if not isinstance(value, list):
        raise ValueError(f"produces must be a list of repo paths, not {type(value).__name__}")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    ids: set[str] = set()
    for i, entry in enumerate(value):
        where = f"produces[{i}]"
        if isinstance(entry, dict):
            unknown = sorted(str(k) for k in entry if k not in ("path", "check"))
            if unknown:
                raise ValueError(f"{where}: unknown key(s) {', '.join(unknown)}; a contract has path and check")
            path = normalise_path(entry.get("path"), where)
            check = normalise_contract_check(entry.get("check"), path, f"{where} ({path})")
        else:
            path, check = normalise_path(entry, where), None
        if path in seen:
            raise ValueError(f"{where}: {path} is listed twice")
        if check is not None:
            if check["id"] in ids:
                raise ValueError(f"{where}: check id {check['id']!r} is used twice")
            ids.add(check["id"])
        seen.add(path)
        out.append({"path": path, "check": check})
    return out


def produces_front_matter(entries: list[dict[str, Any]]) -> list[Any]:
    """``produces`` as written to a task file: a bare path, or ``{path, check}`` when it has a check (the check as
    its command alone when the id is the default and it is required)."""
    out: list[Any] = []
    for e in entries:
        c = e.get("check")
        if not c:
            out.append(e["path"])
            continue
        if c["id"] == default_check_id(e["path"]) and c["required"] and not c.get("description"):
            out.append({"path": e["path"], "check": c["command"]})
        else:
            item: dict[str, Any] = {"id": c["id"]}
            if c.get("description"):
                item["description"] = c["description"]
            item.update(kind="command", command=c["command"], required=bool(c["required"]))
            out.append({"path": e["path"], "check": item})
    return out


def validate_task(produces: list[dict[str, Any]], acceptance: list[dict[str, Any]]) -> None:
    """Cross-field check on one task: no contract check id clashes with an acceptance check id (both are evidence
    ids of the same task). Raises ValueError."""
    taken = {c["id"] for c in acceptance or []}
    for e in produces:
        c = e.get("check")
        if c and c["id"] in taken:
            raise ValueError(f"produces ({e['path']}): check id {c['id']!r} is also an acceptance check id")


def paths(task: Task) -> list[str]:
    return [e["path"] for e in task.produces]


def checks(task: Task, only: Iterable[str] | None = None) -> list[dict[str, Any]]:
    """The contract checks of ``task`` (for ``only`` these paths), as acceptance-check dicts."""
    want = set(only) if only is not None else None
    return [e["check"] for e in task.produces if e.get("check") and (want is None or e["path"] in want)]


# ==== graph ===================================================================================
def producers(tasks: Iterable[Task]) -> dict[str, list[str]]:
    """Path -> ids of the tasks that produce it (rejected and cancelled tasks excluded)."""
    out: dict[str, list[str]] = {}
    for t in tasks:
        if t.status in _DEAD:
            continue
        for p in paths(t):
            out.setdefault(p, []).append(t.id)
    return out


def implicit_deps(task: Task, prod: dict[str, list[str]]) -> list[str]:
    """The producers ``task`` depends on through ``consumes:`` (itself excluded)."""
    out: list[str] = []
    for p in task.consumes:
        for pid in prod.get(p, []):
            if pid != task.id and pid not in out:
                out.append(pid)
    return out


def edges(tasks: Sequence[Task]) -> dict[str, list[str]]:
    """Every task's dependencies: its ``depends_on`` plus the implicit edges to the producers it consumes from."""
    prod = producers(tasks) if any(t.consumes for t in tasks) else {}
    out: dict[str, list[str]] = {}
    for t in tasks:
        deps = list(t.depends_on)
        if t.consumes:
            deps += [d for d in implicit_deps(t, prod) if d not in deps]
        out[t.id] = deps
    return out


def waiting(task: Task, by_id: dict[str, Task], published: dict[str, str] | set[str] | None = None,
            prod: dict[str, list[str]] | None = None) -> list[str]:
    """The consumed paths ``task`` still waits for. A contract is ready when its file is on main (``published``:
    the consumed paths found on main, ``None`` when unknown) or when every producer of it is done."""
    if not task.consumes:
        return []
    if prod is None:
        prod = producers(by_id.values())
    out = []
    for p in task.consumes:
        if published is not None and p in published:
            continue
        mine = [pid for pid in prod.get(p, []) if pid != task.id]
        if mine and all(pid in by_id and by_id[pid].status == Status.DONE for pid in mine):
            continue
        out.append(p)
    return out


def lint(subjects: Sequence[Task], everything: Sequence[Task],
         scope_of: Callable[[Task], list[str]]) -> list[tuple[str, str, tuple[str, ...], str, str]]:
    """Declaration problems as ``(rule, task, related, message, hint)``, all errors (decision T25)."""
    prod = producers(everything)
    found: list[tuple[str, str, tuple[str, ...], str, str]] = []
    for t in subjects:
        if t.status in _DEAD:
            continue
        for p in t.consumes:
            owners = prod.get(p, [])
            if t.id in owners:
                found.append(("contract.self", t.id, (), f"{t.id} consumes {p}, which it produces itself",
                              "drop it from consumes:"))
            elif not owners:
                found.append(("contract.producer", t.id, (), f"{t.id} consumes {p}, which no task produces",
                              ("add it to the producing task's produces:, or drop it from consumes: if the file "
                               "is already on main")))
        scope = scope_of(t)
        for p in paths(t):
            owners = prod.get(p, [])
            if len(owners) > 1 and owners[0] == t.id:
                found.append(("contract.producers", t.id, tuple(owners[1:]),
                              f"{p} is produced by several tasks ({', '.join(owners)})",
                              "a contract has exactly one producer; keep it in one task's produces:"))
            if scope and not scopes.in_scope(p, scope):
                found.append(("contract.scope", t.id, (),
                              f"{t.id} produces {p}, outside its write scope ({', '.join(scope)})",
                              "widen the scope to include it, or move the contract"))
    return found


# ==== git =====================================================================================
def blobs(git: Any, ref: str, wanted: Iterable[str]) -> dict[str, str]:
    """Path -> blob SHA of the ``wanted`` files at ``ref`` (absent paths are left out)."""
    want = sorted(set(wanted))
    if not want or not ref:
        return {}
    r = git.run("ls-tree", "-r", "-z", "--full-tree", ref, "--", *want, check=False)
    out: dict[str, str] = {}
    for entry in (r.stdout or "").split("\0"):
        if "\t" not in entry:
            continue
        meta, path = entry.split("\t", 1)
        parts = meta.split()
        if len(parts) == 3 and parts[1] == "blob" and path in want:
            out[path] = parts[2]
    return out


def worktree_blobs(git: Any, task_id: str, wanted: Iterable[str]) -> dict[str, str]:
    """Path -> blob SHA of the files as they are in the task's worktree, uncommitted edits included; "" for a
    file that is not there (deleted)."""
    wt = git.worktree_path(task_id)
    out: dict[str, str] = {}
    for p in sorted(set(wanted)):
        f = wt / p
        if not f.is_file():
            out[p] = ""
            continue
        r = git.run("hash-object", "--", p, cwd=wt, check=False)
        out[p] = (r.stdout or "").strip() if r.returncode == 0 else ""
    return out


# ==== engine side =============================================================================
def on_main(engine: Any, tasks: Sequence[Task]) -> dict[str, str]:
    """Blob SHAs on main of the paths that waiting tasks consume. No git call when nothing waits on a contract."""
    want = {p for t in tasks if t.status in (Status.BLOCKED, Status.READY) for p in t.consumes}
    if not want:
        return {}
    return blobs(engine.git, engine.git.main, want)


def pins(engine: Any, task_id: str) -> dict[str, str]:
    """The blob SHAs a consumer recorded when its session last started (path -> SHA, "" = not there)."""
    return dict(engine.store.get_setting(f"contract_pins:{task_id}", {}) or {})


def pin(engine: Any, task: Task) -> dict[str, str]:
    """Record the blob SHA of each consumed contract as the consumer's worktree has it, at session start."""
    if not task.consumes or not engine.git.worktree_exists(task.id):
        return {}
    head = engine.git.worktree_head(task.id)
    found = blobs(engine.git, head, task.consumes)
    now = {p: found.get(p, "") for p in task.consumes}
    if now != pins(engine, task.id):
        engine.store.set_setting(f"contract_pins:{task.id}", now)
        engine.store.emit("contract_pin", {"contracts": now, "head": head}, task_id=task.id, actor="system",
                          commit_sha=head, reason="recorded the consumed contracts' versions at session start")
    return now


def consumers(tasks: Iterable[Task], path: str) -> list[Task]:
    return [t for t in tasks if path in t.consumes and t.status not in _DEAD]


def pending_changes(engine: Any, task: Task) -> list[dict[str, Any]]:
    """Published contracts that ``task``'s branch changes while a started consumer pinned another version, and that
    no person has approved yet. One entry per path: old (main) and new blob, and the affected consumers."""
    g = engine.git
    if not g.worktree_exists(task.id):
        return []
    tasks = engine.store.tasks()
    consumed = {p for t in tasks if t.id != task.id and t.status not in _DEAD for p in t.consumes}
    if not consumed:
        return []
    touched = set(g.changed_files(task.id)) | g.dirty_paths(g.worktree_path(task.id))
    candidates = consumed & touched
    if not candidates:
        return []
    main = blobs(g, g.main, candidates)
    new = worktree_blobs(g, task.id, [p for p in candidates if p in main])
    approved = engine.store.get_setting(f"contract_ok:{task.id}", {}) or {}
    out = []
    for p in sorted(new):
        if new[p] == main[p] or approved.get(p) == new[p]:
            continue
        hit = []
        for c in consumers(tasks, p):
            if c.id == task.id:
                continue
            pinned = pins(engine, c.id).get(p, "")
            if pinned and pinned != new[p]:
                hit.append({"task": c.id, "title": c.title, "status": str(c.status), "pinned": pinned})
        if hit:
            out.append({"path": p, "old": main[p], "new": new[p], "consumers": hit})
    return out


async def hold(engine: Any, task_id: str, actor: str = "agent") -> bool:
    """Before a finished task's merge: run its contract checks, then route an unapproved change to a published
    contract to a person. True = the task is held (sent back for a fix, or waiting in the inbox)."""
    import asyncio

    t = engine.store.task(task_id)
    if t is None or not engine.git.worktree_exists(task_id):
        return False
    if checks(t):
        wt = engine.git.worktree_path(task_id)
        await asyncio.to_thread(engine.git.commit_all, wt, f"{t.title} (workgang: uncommitted work)", task_id)
        bad = await asyncio.to_thread(run_checks, engine, t, [e["path"] for e in t.produces])
        if bad:
            await engine._gate_failed(task_id, "contract", bad)
            return True
    changes = await asyncio.to_thread(pending_changes, engine, t)
    if not changes:
        return False
    try:
        check_transition(t.status, Status.NEEDS_INPUT)
    except ValueError:   # not reachable from complete(); never block a merge on a state we can't park in
        engine.store.emit("warning", {"text": f"{task_id} changes published contract(s) "
                                              f"{', '.join(c['path'] for c in changes)} but is {t.status}; "
                                              "not asking"}, task_id=task_id)
        return False
    names = ", ".join(c["path"] for c in changes)
    who = sorted({c["task"] for ch in changes for c in ch["consumers"]})
    payload = {"kind": CHANGE_KIND, "path": changes[0]["path"], "paths": [c["path"] for c in changes],
               "changes": changes, "consumers": who,
               "summary": f"{task_id} changes the published contract {names}, which {', '.join(who)} already "
                          "built on. Approve to land it (they are messaged or flagged), or request changes to "
                          "send it back."}
    with engine.store.transaction():
        engine.store.set_status(task_id, Status.NEEDS_INPUT, actor="git",
                                reason=f"changes published contract {names}; waiting for a person's decision")
        engine.store.add_inbox(task_id, InboxType.REVIEW, payload)
    engine.store.emit("contract_change", {"state": "proposed", "changes": changes}, task_id=task_id, actor="git",
                      reason=f"change to published contract {names} affects {', '.join(who)}")
    return True


def run_checks(engine: Any, task: Task, which: list[str]) -> str:
    """Run the contract checks for ``which`` paths in the task's worktree (at its head) and record evidence.
    Returns a failure report, or "" when every required check passed."""
    from . import evidence
    from .sandbox import commands as confinement

    todo = checks(task, which)
    if not todo:
        return ""
    g = engine.git
    head = g.worktree_head(task.id)
    proxy = dataclasses.replace(task, acceptance=todo)
    timeout = int(engine.config.get("gate.timeout_s") or 1800)
    rows = evidence.run_checks(engine.store, engine.fdir, proxy, g.worktree_path(task.id), head, op_id="",
                               timeout_s=timeout, confine=confinement.for_task(engine.config, g, task))  # H1
    failed = [r for r in rows if r["status"] != evidence.PASSED and r.get("required", 1)]
    return "\n\n".join(f"contract check {r['check_id']} ({r['command']}) {r['status'].replace('_', ' ')} on "
                       f"{head[:12]}:\n{(r.get('output') or '')[-3000:]}" for r in failed)


async def decide(engine: Any, t: Task, item: Any, response: dict[str, Any], actor: str) -> None:
    """A person's answer to a contract-change item: ``verdict`` approve, or changes/reject (sent back)."""
    engine._require_person(actor, "approve a change to a published contract")
    verdict = str(response.get("verdict", "approve")).strip().lower()
    text = str(response.get("text", "")).strip()
    changes = list(item.payload.get("changes") or [])
    names = ", ".join(c["path"] for c in changes)
    engine.store.resolve_inbox(item.id, response)
    if verdict != "approve":
        engine.store.emit("contract_change", {"state": "refused", "changes": changes, "text": text},
                          task_id=t.id, actor="user", reason=f"change to published contract {names} not approved")
        engine.store.set_status(t.id, Status.READY, actor="user", reason="the user did not approve the contract change",
                                pending_message=(
                                    f"The user did not approve your change to the published contract(s) {names}: "
                                    "other tasks already build on the version on main. Restore them (for example "
                                    f"`git checkout {engine.git.main} -- <file>`), or change them only as the user "
                                    "says, commit, then call complete_task again."
                                    + (f"\n\nThe user said: {text}" if text else "")))
        return
    approved = dict(engine.store.get_setting(f"contract_ok:{t.id}", {}) or {})
    approved.update({c["path"]: c["new"] for c in changes})
    engine.store.set_setting(f"contract_ok:{t.id}", approved)
    told = notify_consumers(engine, t, changes, text)
    engine.store.emit("contract_change", {"state": "approved", "changes": changes, "notified": told},
                      task_id=t.id, actor="user", reason=f"the user approved the change to {names}")
    from . import context as ctxmod
    lines = [f"Approved a change to the published contract `{c['path']}` (consumers: "
             f"{', '.join(x['task'] for x in c['consumers'])})." for c in changes]
    await engine._main_commit_async([ctxmod.append_decision(engine.repo, t, " ".join(lines)
                                                           + (f" {text}" if text else ""))],
                                    f"workgang: contract change by {t.id} approved")
    if await engine._review_gate(t.id, "user"):
        await engine._merge(t.id, "user")


def notify_consumers(engine: Any, producer: Task, changes: list[dict[str, Any]], text: str = "") -> dict[str, str]:
    """Message unfinished consumers and flag finished ones (decision T25). Returns task id -> "live", "queued" or
    "flagged"."""
    told: dict[str, str] = {}
    by_task: dict[str, list[str]] = {}
    for c in changes:
        for x in c["consumers"]:
            by_task.setdefault(x["task"], []).append(c["path"])
    for cid, ps in by_task.items():
        c = engine.store.task(cid)
        if c is None:
            continue
        names = ", ".join(ps)
        if c.status in TERMINAL:
            engine.store.emit("warning", {"text": f"{producer.id} changed the contract {names} after {cid} built on "
                                                  "it (approved by the user); check that it still fits",
                                          "contract_stale": ps, "by": producer.id}, task_id=cid, actor="system")
            engine.store.add_inbox(cid, InboxType.REVIEW, {
                "kind": STALE_KIND, "paths": ps, "path": ps[0], "by": producer.id, "consumer": cid,
                "summary": f"{cid} ({c.title}) has landed, built on the contract {names}. {producer.id} "
                           f"({producer.title}) now changes it, with your approval. Check that {cid}'s work still "
                           "fits the new version, then acknowledge (say what follow-up is needed, if any)."})
            told[cid] = "flagged"
        else:
            msg = (f"{producer.id} ({producer.title}) changed the contract {names} that you consume, and the user "
                   f"approved the change. It lands on {engine.git.main} with {producer.id}'s merge; rebase onto "
                   f"{engine.git.main} (or re-read the file there) once it has, and adapt your work to it."
                   + (f"\n\nThe user said: {text}" if text else ""))
            told[cid] = engine.send_message(cid, msg, sender="Workgang")
    return told


async def acknowledge(engine: Any, t: Task, item: Any, response: dict[str, Any], actor: str) -> None:
    """A person's answer to a ``contract_stale`` item: the landed consumer was checked against the new version."""
    engine._require_person(actor, "acknowledge a changed contract under landed work")
    text = str(response.get("text", "")).strip()
    paths_ = list(item.payload.get("paths") or [item.payload.get("path", "")])
    by = str(item.payload.get("by", ""))
    engine.store.resolve_inbox(item.id, response)
    engine.store.emit("contract_stale", {"state": "acknowledged", "paths": paths_, "by": by, "text": text},
                      task_id=t.id, actor="user", reason=f"the user checked {t.id} against the changed contract "
                                                         f"{', '.join(paths_)}")
    from . import context as ctxmod
    line = (f"Checked {t.id}, already landed, against the contract {', '.join(paths_)} as changed by {by}."
            + (f" {text}" if text else ""))
    await engine._main_commit_async([ctxmod.append_decision(engine.repo, t, line)],
                                    f"workgang: {t.id} checked against changed contract")


def recheck_due(engine: Any, task: Task) -> list[dict[str, Any]]:
    """Consumed contracts that changed on main after ``task``'s session pinned them, that its worktree does not
    carry yet, and that it has not been sent back for already. One entry per path: pinned and new blob."""
    if not task.consumes or not engine.git.worktree_exists(task.id):
        return []
    pinned = pins(engine, task.id)
    want = [p for p in task.consumes if pinned.get(p)]
    if not want:
        return []
    main = blobs(engine.git, engine.git.main, want)
    have = worktree_blobs(engine.git, task.id, want)
    sent = engine.store.get_setting(f"contract_recheck:{task.id}", {}) or {}
    out = []
    for p in want:
        new = main.get(p, "")
        if not new or new == pinned[p] or have.get(p) == new or sent.get(p) == new:
            continue
        out.append({"path": p, "pinned": pinned[p], "new": new})
    return out


async def recheck(engine: Any, task_id: str) -> bool:
    """Before a consumer's merge: when a contract it built on changed on main since (an approved change), send it
    back to its session once to rebase and re-check its work against the new version. True = sent back."""
    import asyncio

    t = engine.store.task(task_id)
    if t is None or not t.consumes:
        return False
    stale = await asyncio.to_thread(recheck_due, engine, t)
    if not stale:
        return False
    names = ", ".join(s["path"] for s in stale)
    try:
        check_transition(t.status, Status.READY)
    except ValueError:   # the gate still rebases onto main and re-runs every check; never strand a merge
        engine.store.emit("warning", {"text": f"{task_id} built on an older version of {names}, but is {t.status}; "
                                              "relying on the merge gate's checks"}, task_id=task_id)
        return False
    prod = producers(engine.store.tasks())
    by = sorted({x for s in stale for x in prod.get(s["path"], []) if x != task_id})
    sent = dict(engine.store.get_setting(f"contract_recheck:{task_id}", {}) or {})
    sent.update({s["path"]: s["new"] for s in stale})
    msg = (f"The contract(s) {names} you consume changed on {engine.git.main} after your work started"
           + (f" (changed by {', '.join(by)}, approved by the user)" if by else "")
           + f". Rebase onto {engine.git.main} (`git rebase {engine.git.main}`), re-read the new version, check your "
             "work against it and adapt it where needed, commit, then call complete_task again.")
    with engine.store.transaction():
        engine.store.set_setting(f"contract_recheck:{task_id}", sent)
        engine.store.set_status(task_id, Status.READY, actor="git", pending_message=msg, code="contract_recheck",
                                reason=f"a contract it consumes ({names}) changed on {engine.git.main}; "
                                       "sent back to re-check against it")
    engine.store.emit("contract_recheck", {"changes": stale, "by": by}, task_id=task_id, actor="git",
                      reason=f"re-validate against the new {names}")
    engine.poke()
    return True


async def publish(engine: Any, task_id: str, which: list[str] | None = None, actor: str = "agent") -> dict[str, Any]:
    """Land produced contract files on main ahead of the rest of the task (``publish_contract``). The files are
    taken from the task's worktree, must be among its ``produces:`` and inside its write scope, and their checks
    must pass. A change to a published contract that a started consumer pinned is refused here: finish the task
    and the change goes to a person through the merge gate."""
    import asyncio

    t = engine.store.task(task_id)
    if t is None:
        raise KeyError(task_id)
    mine = paths(t)
    want = [normalise_path(p, "publish") for p in (which or mine)]
    stray = [p for p in want if p not in mine]
    if not want or stray:
        raise ValueError(f"{task_id} does not produce {', '.join(stray) or 'any contract'}; only paths listed in "
                         "its produces: can be published")
    g = engine.git
    if not g.worktree_exists(task_id):
        raise ValueError(f"{task_id} has no worktree; nothing to publish")
    wt = g.worktree_path(task_id)
    missing = [p for p in want if not (wt / p).is_file()]
    if missing:
        raise ValueError(f"not in {task_id}'s worktree yet: {', '.join(missing)}")
    outside = scopes.outside(want, engine.effective_scope(t), engine.scope_always())
    if outside:
        raise ValueError(f"outside {task_id}'s write scope: {', '.join(outside)}")
    await asyncio.to_thread(g.commit_all, wt, f"{t.title} (workgang: contract)", task_id)
    bad = await asyncio.to_thread(run_checks, engine, t, want)
    if bad:
        raise ValueError(f"contract check failed; nothing published:\n{bad}")
    changes = [c for c in await asyncio.to_thread(pending_changes, engine, t) if c["path"] in want]
    if changes:
        raise ValueError(f"{', '.join(c['path'] for c in changes)} is already published and other tasks built on "
                         "it; finish the task instead, and the change goes to the user for a decision")
    async with engine.merge_lock:
        dirty = g.dirty_paths() & set(want)
        if dirty:
            raise ValueError(f"uncommitted edits to {', '.join(sorted(dirty))} in the primary checkout; commit or "
                             "stash them first")
        before = blobs(g, g.main, want)
        files = []
        for p in want:
            dest = engine.repo / p
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes((wt / p).read_bytes())
            files.append(dest)
        await asyncio.to_thread(engine._commit_main, files, f"workgang: {task_id} publishes contract "
                                f"{', '.join(want)}", task_id)
        after = blobs(g, g.main, want)
    sha = g.head()
    changed = [p for p in want if before.get(p) != after.get(p)]
    engine.store.emit("contract_published", {"paths": want, "changed": changed, "blobs": after}, task_id=task_id,
                      actor="user" if actor == "user" else "agent", commit_sha=sha,
                      reason=f"published {', '.join(want)} on {g.main}" if changed else
                      f"{', '.join(want)} already on {g.main} as is")
    engine.poke()
    return {"paths": want, "changed": changed, "blobs": after, "commit": sha}


def report(engine: Any, task: Task) -> dict[str, Any] | None:
    """For the task page: each produced contract (on main?, consumers and whether their pin is stale) and each
    consumed one (producer, pinned and current versions)."""
    if not task.produces and not task.consumes:
        return None
    tasks = engine.store.tasks()
    prod = producers(tasks)
    allp = [*paths(task), *task.consumes]
    main = blobs(engine.git, engine.git.main, allp)
    mine = pins(engine, task.id)
    out_p = []
    for e in task.produces:
        p = e["path"]
        cons = []
        for c in consumers(tasks, p):
            pinned = pins(engine, c.id).get(p, "")
            cons.append({"task": c.id, "status": str(c.status), "pinned": pinned,
                         "stale": bool(pinned and p in main and pinned != main[p])})
        out_p.append({"path": p, "on_main": main.get(p, ""), "check": (e.get("check") or {}).get("id", ""),
                      "consumers": cons})
    out_c = []
    for p in task.consumes:
        pinned = mine.get(p, "")
        out_c.append({"path": p, "producers": [x for x in prod.get(p, []) if x != task.id],
                      "on_main": main.get(p, ""), "pinned": pinned,
                      "stale": bool(pinned and p in main and pinned != main[p])})
    return {"produces": out_p, "consumes": out_c}
