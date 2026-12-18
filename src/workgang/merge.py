"""The merge gate as durable merge operations (design: .workgang/reviews/T2.md, sections 2 and 3).

A merge operation ("op", id ``M<n>``) is one attempt to land one candidate. Its row in ``merge_ops`` holds the
state and every SHA the gate relies on. The rule is: **write the intent and preconditions, commit, mutate, then
write what was observed**. Each write is a ``merge_step`` event correlated by ``op_id``, in the same transaction as
the row change; an op's terminal state and the task's status change commit together.

``Engine.merge_lock`` still serialises everything that moves main. The reviewer step runs before an op exists.
Reconciliation of open ops on restart is T7 (``reconcile()`` is the hook); fault points are T8 (``_fault()``).
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
import sqlite3
import subprocess
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import scopes
from .github import GitHubError
from .gitops import TAG_PREFIX, GateResult, LandResult
from .models import InboxType, Status
from .store import CANCEL_NONE, CANCEL_TAKEOVER, CANCEL_USER

if TYPE_CHECKING:
    from .engine import Engine


class OpState(str, Enum):
    QUEUED = "QUEUED"
    PREPARING = "PREPARING"
    REBASING = "REBASING"
    VALIDATING = "VALIDATING"
    MAIN_MOVED = "MAIN_MOVED"
    ROLLBACK_POINT_CREATED = "ROLLBACK_POINT_CREATED"
    LANDING = "LANDING"
    LANDED = "LANDED"
    PUSHING = "PUSHING"
    PR_OPENING = "PR_OPENING"
    AWAITING_PR = "AWAITING_PR"
    SYNCING_MAIN = "SYNCING_MAIN"
    COMPLETED = "COMPLETED"
    FAILED_RETRYABLE = "FAILED_RETRYABLE"
    FAILED_CONFLICT = "FAILED_CONFLICT"
    FAILED_CHECKS = "FAILED_CHECKS"
    FAILED_POLICY = "FAILED_POLICY"
    FAILED_FATAL = "FAILED_FATAL"
    ABORTED = "ABORTED"

    def __str__(self) -> str:
        return self.value


S = OpState
TERMINAL_OPS = {S.COMPLETED, S.FAILED_RETRYABLE, S.FAILED_CONFLICT, S.FAILED_CHECKS, S.FAILED_POLICY,
                S.FAILED_FATAL, S.ABORTED}
_FAIL_ANY = {S.FAILED_RETRYABLE, S.FAILED_FATAL}
# The design's state diagram, plus: PREPARING -> COMPLETED (nothing to land), VALIDATING/ROLLBACK_POINT_CREATED/
# MAIN_MOVED -> FAILED_POLICY (main kept moving, checkout off main), QUEUED -> SYNCING_MAIN (a pull request merged
# with no op open), AWAITING_PR -> ABORTED (cancel or reject while the PR is open).
OP_TRANSITIONS: dict[OpState, set[OpState]] = {
    S.QUEUED: {S.PREPARING, S.SYNCING_MAIN, S.ABORTED} | _FAIL_ANY,
    S.PREPARING: {S.REBASING, S.COMPLETED, S.FAILED_POLICY, S.ABORTED} | _FAIL_ANY,
    S.REBASING: {S.VALIDATING, S.FAILED_CONFLICT, S.ABORTED} | _FAIL_ANY,
    S.VALIDATING: {S.ROLLBACK_POINT_CREATED, S.PUSHING, S.FAILED_CHECKS, S.MAIN_MOVED, S.FAILED_POLICY,
                   S.ABORTED} | _FAIL_ANY,
    S.MAIN_MOVED: {S.REBASING, S.FAILED_POLICY, S.ABORTED} | _FAIL_ANY,
    S.ROLLBACK_POINT_CREATED: {S.LANDING, S.MAIN_MOVED, S.FAILED_POLICY, S.ABORTED} | _FAIL_ANY,
    S.LANDING: {S.LANDED, S.MAIN_MOVED, S.FAILED_POLICY} | _FAIL_ANY,
    S.LANDED: {S.COMPLETED, S.FAILED_FATAL},
    S.PUSHING: {S.PR_OPENING, S.FAILED_POLICY, S.FAILED_CHECKS} | _FAIL_ANY,
    S.PR_OPENING: {S.AWAITING_PR, S.FAILED_POLICY, S.ABORTED} | _FAIL_ANY,
    S.AWAITING_PR: {S.SYNCING_MAIN, S.FAILED_CHECKS, S.FAILED_POLICY, S.ABORTED},
    S.SYNCING_MAIN: {S.LANDED} | _FAIL_ANY,
    **{s: set() for s in TERMINAL_OPS},
}
# A cancel or take-over is honoured at the next step boundary while the op is in one of these (decision T2/5).
# After the compare-and-swap (LANDING, LANDED) it is too late: the landing stands. In PR mode nothing lands on
# main, so a cancel during the push is honoured once the pull request is recorded.
CANCELLABLE = (S.QUEUED, S.PREPARING, S.REBASING, S.VALIDATING, S.MAIN_MOVED, S.ROLLBACK_POINT_CREATED,
               S.PUSHING, S.PR_OPENING, S.AWAITING_PR)

MAX_MAIN_MOVES = 5                       # re-validations in a row before asking the user (decision T2/6)
RETRY_DELAYS = (30.0, 120.0, 600.0)      # retryable failures: retried after these, then error + inbox (T2/6)
# Failures worth retrying unchanged: lock files, timeouts, the network, GitHub's side, a busy database.
TRANSIENT = re.compile(
    r"index\.lock|\.lock'?: File exists|Unable to create .*\.lock|another git process|timed? ?out|"
    r"Could not resolve host|Connection (?:reset|refused|timed out|closed)|Network is unreachable|early EOF|"
    r"RPC failed|remote end hung up|HTTP 5\d\d|\b50[234]\b|rate limit|database is locked|SQLITE_BUSY|"
    r"temporarily unavailable", re.IGNORECASE)


def is_transient(error: BaseException | str) -> bool:
    if isinstance(error, (subprocess.TimeoutExpired, TimeoutError)):
        return True
    if isinstance(error, sqlite3.OperationalError) and "locked" in str(error):
        return True
    return bool(TRANSIENT.search(str(error)))


def gate_digest(commands: list[str]) -> str:
    return hashlib.sha256("\n".join(commands).encode("utf-8")).hexdigest()[:16]


def _fault(name: str) -> None:
    """Fault-injection point (design section 9). T8 arms these from tests; until then it does nothing."""


class _Abort(Exception):
    """A cancel or take-over was found at a step boundary."""


@dataclass
class Outcome:
    """What the worker thread ended with: a terminal state (or LANDED / PUSHING for the async side to carry on)."""
    state: OpState
    stage: str = ""
    output: str = ""
    files: list[str] = field(default_factory=list)
    land: LandResult | None = None


class MergeOps:
    """Runs and records merge operations for an :class:`Engine`."""

    def __init__(self, engine: Engine):
        self.e = engine
        self.owner = f"pid{os.getpid()}"

    @property
    def store(self):
        return self.e.store

    @property
    def git(self):
        return self.e.git

    # ==== the record ============================================================================
    def create(self, task_id: str, kind: str, *, actor: str, reason: str, attempt: int = 0,
               retry_at: float = 0.0) -> dict[str, Any]:
        """Open a QUEUED op for the task. A stale open op (left by a restart before T7's reconciliation, or a
        pull request op superseded by a new completion) is closed as ABORTED first."""
        with self.store.transaction():
            stale = self.store.open_merge_op(task_id)
            if stale is not None:
                self.step(stale, S.ABORTED, actor="system", error_class=str(S.ABORTED), error="superseded",
                          reason=f"superseded by a new merge operation for {task_id}")
            base = self.git.head()
            before = self.git.worktree_head(task_id) if self.git.worktree_exists(task_id) else ""
            return self.store.insert_merge_op(
                task_id, kind, str(S.QUEUED), actor=actor, land_mode=self.e.land_mode(), attempt=attempt,
                retry_at=retry_at, owner=self.owner, base_sha=base, branch_sha_before=before,
                reason=(f"queued merge operation for {task_id}" + (f" (retry {attempt})" if attempt else "")))

    def step(self, op: dict[str, Any], state: OpState, *, reason: str, actor: str = "git", phase: str = "intent",
             guard: bool = False, commit_sha: str = "", data: dict[str, Any] | None = None,
             **fields: Any) -> dict[str, Any]:
        """Move ``op`` to ``state`` and persist ``fields`` with a ``merge_step`` event, in one transaction. With
        ``guard``, a pending cancel raises :class:`_Abort` instead (atomically with the cancel request)."""
        with self.store.transaction():
            cur = self.store.merge_op(op["id"])
            assert cur is not None
            old = S(cur["state"])
            if guard and cur["cancel_requested"]:
                raise _Abort()
            if state != old and state not in OP_TRANSITIONS[old]:
                raise RuntimeError(f"merge op {op['id']}: illegal transition {old} -> {state}")
            return self.store.update_merge_op(op["id"], state=str(state), actor=actor, reason=reason, phase=phase,
                                              finished=state in TERMINAL_OPS, commit_sha=commit_sha, data=data,
                                              **fields)

    def observe(self, op: dict[str, Any], *, reason: str, actor: str = "git", commit_sha: str = "",
                data: dict[str, Any] | None = None, **fields: Any) -> dict[str, Any]:
        """Persist what a git mutation left behind (the op stays in its state)."""
        return self.store.update_merge_op(op["id"], actor=actor, reason=reason, phase="observed",
                                          commit_sha=commit_sha, data=data, **fields)

    def _check_cancel(self, op: dict[str, Any]) -> None:
        cur = self.store.merge_op(op["id"])
        if cur is not None and cur["cancel_requested"]:
            raise _Abort()

    # ==== cancel and take-over ==================================================================
    def request_cancel(self, task_id: str, kind: int = CANCEL_USER) -> str:
        """Ask the task's open op to stop. Returns ``"none"`` (no open op), ``"aborted"`` (it had not started:
        aborted now, and the task status changed with it), ``"requested"`` (honoured at the next step boundary)
        or ``"too_late"`` (main has moved: the landing stands)."""
        op = self.store.open_merge_op(task_id)
        if op is None:
            return "none"
        what = "take-over" if kind == CANCEL_TAKEOVER else "cancel"
        if S(op["state"]) in (S.QUEUED, S.AWAITING_PR):   # no git work in flight: abort now
            with self.store.transaction():
                cur = self.store.merge_op(op["id"])
                if cur is not None and cur["finished_at"] is None and S(cur["state"]) in (S.QUEUED, S.AWAITING_PR):
                    self.store.update_merge_op(op["id"], actor="user", phase="intent", cancel_requested=kind,
                                               reason=f"the user asked for a {what} before the merge started",
                                               data={"code": f"{what}_requested"})
                    self._abort(cur, kind, None)
                    return "aborted"
        if self.store.request_merge_op_cancel(op["id"], kind, tuple(str(s) for s in CANCELLABLE)):
            self.store.emit("merge_step", {"step": op["state"], "phase": "intent", "code": f"{what}_requested"},
                            task_id=task_id, actor="user", op_id=op["id"],
                            reason=f"the user asked for a {what}; honoured at the next merge step boundary")
            return "requested"
        self.store.emit("merge_step", {"step": op["state"], "phase": "observed", "code": f"{what}_too_late"},
                        task_id=task_id, actor="user", op_id=op["id"],
                        reason=f"{what} came too late: the compare-and-swap has moved main, so the landing stands")
        return "too_late"

    def _abort(self, op: dict[str, Any], kind: int, tag: str | None) -> None:
        """Close ``op`` as ABORTED and move the task with it, in one transaction. Caller handles side effects."""
        what = "take-over" if kind == CANCEL_TAKEOVER else "cancel"
        if tag:
            self.git.run("tag", "-d", tag, check=False)   # decision T2/3: no landing, no rollback point
        with self.store.transaction():
            self.step(op, S.ABORTED, actor="user", phase="observed", error_class=str(S.ABORTED), error=what,
                      reason=f"the user's {what} was honoured at a step boundary; nothing landed")
            t = self.store.task(op["task_id"])
            if t is None:
                return
            if kind == CANCEL_TAKEOVER:
                if t.status != Status.READY:
                    self.store.set_status(t.id, Status.READY, taken_over=True, actor="user", op_id=op["id"],
                                          reason="the user took over the task during the merge gate; nothing landed")
            elif t.status != Status.CANCELLED:
                self.store.set_status(t.id, Status.CANCELLED, taken_over=False, actor="user", op_id=op["id"],
                                      reason="the user cancelled the task during the merge gate; nothing landed")

    async def _after_abort(self, task_id: str, kind: int) -> None:
        if kind == CANCEL_USER:
            self.store.close_inbox_for(task_id, "cancel")
            if self.git.worktree_exists(task_id):
                await asyncio.to_thread(self.git.remove_worktree, task_id)
            self.e._flag_dependants(task_id)
        self.e.poke()

    # ==== landing locally (git.land = "merge") or pushing for a pull request =======================
    async def merge(self, task_id: str, actor: str = "agent", op: dict[str, Any] | None = None) -> None:
        """Run the merge gate for a task whose work is complete (``Engine._merge``)."""
        e = self.e
        t = self.store.task(task_id)
        assert t is not None
        if op is None:
            with self.store.transaction():
                if t.status != Status.MERGING:
                    self.store.set_status(task_id, Status.MERGING, actor=actor,
                                          reason="task completed; running the merge gate")
                op = self.create(task_id, "pr" if e.land_mode() == "pr" else "merge", actor=actor,
                                 reason="task completed; queued for the merge gate")
        elif op["retry_at"] and op["retry_at"] > time.time():
            await asyncio.sleep(op["retry_at"] - time.time())
        cfg = e.config
        ctx = {
            "gate_cmds": list(cfg.get("gate.commands") or []),
            "skip_docs": bool(cfg.get("gate.skip_for_docs_only", True)),
            "timeout": int(cfg.get("gate.timeout_s") or 1800),
            "write_scope": e.effective_scope(t), "always": e.scope_always(),
            "land_pr": op["kind"] == "pr", "remote": str(cfg.get("git.remote", "origin")),
            "title": t.title,
        }
        async with e.merge_lock:
            cur = self.store.merge_op(op["id"])
            if cur is None or cur["finished_at"] is not None:   # aborted while it waited for the lock
                return
            self.store.emit("merge_start", {}, task_id=task_id, op_id=op["id"])
            try:
                out = await asyncio.to_thread(self._work, cur, ctx)
            except _Abort:
                out = Outcome(S.ABORTED)
            except Exception as ex:   # noqa: BLE001 - classified below
                out = Outcome(S.FAILED_RETRYABLE if is_transient(ex) else S.FAILED_FATAL, "exception", str(ex))
            op = self.store.merge_op(op["id"]) or op
            if out.state == S.ABORTED:
                kind = int(op["cancel_requested"] or CANCEL_USER)
                tag = f"{TAG_PREFIX}{task_id}" if op["state"] == str(S.ROLLBACK_POINT_CREATED) else None
                self._abort(op, kind, tag)
                await self._after_abort(task_id, kind)
                return
            if out.state not in (S.LANDED, S.PUSHING, S.COMPLETED):
                await self._failed(op, out, actor)
                return
            if out.state == S.PUSHING:
                await self.open_pr(op, out.files)
                return
            if out.state == S.LANDED:
                res = out.land
                assert res is not None
                landed = res.landed_sha
                self.store.emit("merged", {"files": out.files[:200], "sha": landed}, task_id=task_id, actor="git",
                                commit_sha=landed, op_id=op["id"],
                                reason=f"compare-and-swap moved {self.git.main} to {landed[:12]}")
                if not res.checkout_synced:
                    self.store.emit("warning", {"text": res.output}, task_id=task_id, op_id=op["id"])
                    self.store.add_inbox(task_id, InboxType.ERROR, {"kind": "checkout_not_synced",
                                                                    "reason": res.output})
                if op["cancel_requested"]:
                    self.store.emit("merge_step", {"step": str(S.LANDED), "phase": "observed", "code": "cancel_too_late"},
                                    task_id=task_id, actor="git", op_id=op["id"],
                                    reason="the cancel came after the compare-and-swap; the landing stands")
                if cfg.get("git.push_after_merge"):
                    await asyncio.to_thread(self.git.push, cfg.get("git.remote", "origin"))
                    self.observe(op, reason=f"pushed {self.git.main} to the remote", data={"pushed": True})
        await e._finish(task_id, "git", "merge gate passed and the validated commit landed on main"
                        if out.state == S.LANDED else "no changes to merge")
        self._complete(op)

    def _complete(self, op: dict[str, Any]) -> None:
        cur = self.store.merge_op(op["id"])
        if cur is None or cur["finished_at"] is not None:
            return
        head = self.git.head()
        self.step(cur, S.COMPLETED, actor="system", phase="observed", finish_sha=head, commit_sha=head,
                  reason="finished: outcome recorded, spec committed on main, worktree removed")

    def _work(self, op: dict[str, Any], c: dict[str, Any]) -> Outcome:
        """The git side of an op, in a worker thread under ``merge_lock``. Persists intent before and the observed
        result after each mutation; checks for a cancel at each boundary up to the compare-and-swap."""
        g, task_id = self.git, op["task_id"]
        wt = g.worktree_path(task_id)
        before = g.worktree_head(task_id)
        op = self.step(op, S.PREPARING, guard=True, branch_sha_before=before,
                       data={"dirty": bool(g.dirty_paths(wt))},
                       reason="preparing: committing the worktree and checking the write scope")
        if _rebase_in_progress(g, wt):   # left by a crash or a timed-out rebase
            g.run("rebase", "--abort", cwd=wt, check=False)
        _fault("prepare.before_commit")
        g.commit_all(wt, f"{c['title']} (workgang: uncommitted work)", task_id)
        _fault("prepare.after_commit")
        if c["land_pr"]:   # rebase onto what the remote has, not a stale local main
            ok, why = g.sync_main(c["remote"])
            if not ok:
                self.store.emit("warning", {"text": f"could not update {g.main} from {c['remote']}: {why}"},
                                task_id=task_id, op_id=op["id"])
        files = g.changed_files(task_id)
        out_of_scope = scopes.outside(files, c["write_scope"], c["always"]) if files else []
        op = self.observe(op, branch_sha=g.worktree_head(task_id),
                          data={"files": len(files), "scope_ok": not out_of_scope},
                          reason=f"worktree committed; {len(files)} file(s) changed"
                                 + ("; some are outside the write scope" if out_of_scope else ""))
        if not files:
            return Outcome(S.COMPLETED)
        if out_of_scope:
            return Outcome(S.FAILED_POLICY, "scope", "Files changed outside the task's write scope "
                           f"({', '.join(c['write_scope'])}):\n" + "\n".join(f"- {f}" for f in out_of_scope), files)
        moves = 0
        while True:
            # Validate against a pinned main, and land exactly what was validated, only onto that main.
            expected_old = g.head()
            op = self.step(op, S.REBASING, guard=True, onto_sha=expected_old, branch_sha=g.worktree_head(task_id),
                           reason=f"rebasing onto {g.main} at {expected_old[:12]}")
            _fault("rebase.before")
            r = g.rebase_onto_main(task_id, expected_old)
            if not r.ok:
                return Outcome(S.FAILED_CONFLICT, r.stage, r.output, files)
            rebased = g.worktree_head(task_id)
            _fault("rebase.after")
            op = self.observe(op, rebased_sha=rebased, reason=f"rebased to {rebased[:12]}")
            files = g.files_between(expected_old, rebased)
            cmds: list[str] = []
            if not (c["skip_docs"] and g.is_docs_only(files)):
                groups = self.e.scoped_gate_groups(files)
                cmds = c["gate_cmds"] + [cmd for grp in groups for cmd in grp["commands"]]
                if groups:
                    self.store.emit("gate_groups", {"groups": [grp["name"] for grp in groups]}, task_id=task_id)
            op = self.step(op, S.VALIDATING, guard=True, expected_old=expected_old, gate_digest=gate_digest(cmds),
                           data={"candidate": rebased, "commands": len(cmds)},
                           reason=f"validating {rebased[:12]} against {g.main} at {expected_old[:12]}")
            if cmds:
                _fault("gate.before")
                r = g.run_gate(task_id, cmds, c["timeout"])
                if not r.ok:
                    return Outcome(S.FAILED_CHECKS, r.stage, r.output, files)
            validated = g.worktree_head(task_id)
            _fault("gate.after")
            op = self.observe(op, validated_sha=validated, data={"verdict": "passed", "tail": r.output[-2000:]}
                              if cmds else {"verdict": "skipped"},
                              reason=f"gate passed on {validated[:12]}" if cmds else "no gate commands to run")
            if validated != rebased:
                res: GateResult = GateResult(False, "branch_moved",
                                             f"the branch moved from {rebased} to {validated} during the gate")
            elif c["land_pr"]:
                return self._push(op, validated, c["remote"], files)
            elif g.current_branch() != g.main:
                return Outcome(S.FAILED_POLICY, "merge", f"primary checkout is not on {g.main}", files)
            elif g.head() != expected_old:   # cheap early check; the swap below is the real one
                res = LandResult(False, "main_moved", f"{g.main} is at {g.head()}, expected {expected_old}")
            else:
                tag = f"{TAG_PREFIX}{task_id}"
                op = self.step(op, S.ROLLBACK_POINT_CREATED, guard=True, rollback_tag=tag,
                               reason=f"tagging the rollback point {tag} at {expected_old[:12]}")
                _fault("tag.before")
                g.run("tag", "-f", tag, expected_old)
                _fault("tag.after")
                op = self.observe(op, data={"tag_sha": g.head(f"refs/tags/{tag}")}, commit_sha=expected_old,
                                  reason=f"rollback point {tag} created")
                op = self.step(op, S.LANDING, guard=True, data={"candidate": validated},
                               reason=f"compare-and-swap of {g.main} from {expected_old[:12]} to {validated[:12]}")
                _fault("land.before_cas")
                res = g.advance_main(validated, expected_old, f"workgang: land {task_id} ({op['id']})")
                if res.ok:
                    _fault("land.after_cas")
                    landed = g.head()
                    op = self.step(op, S.LANDED, phase="observed", landed_sha=landed,
                                   checkout_synced=int(res.checkout_synced), commit_sha=landed,
                                   reason=f"{g.main} moved from {expected_old[:12]} to {landed[:12]}"
                                          + ("" if res.checkout_synced else "; the primary checkout was not synced"))
                    self.e._record_commits(expected_old, validated, task_id, "task")
                    _fault("finish.after_ledger")
                    return Outcome(S.LANDED, "ok", res.output, files, res)
                g.run("tag", "-d", tag, check=False)
                if res.stage != "main_moved":
                    return Outcome(S.FAILED_POLICY, res.stage, res.output, files)
            moves += 1
            now = g.head()
            code = "main_moved" if res.stage == "main_moved" else "branch_moved"
            what = (f"{g.main} moved from {expected_old[:12]} to {now[:12]}" if code == "main_moved"
                    else f"the branch moved from {rebased[:12]} to {validated[:12]}")
            if moves > MAX_MAIN_MOVES:
                return Outcome(S.FAILED_POLICY, "main_moved",
                               f"{what} while the merge gate ran, {moves} times in a row. Nothing landed. "
                               "Retry when main is quiet.", files)
            self.store.emit("merge_op", {"code": code, "expected_old": expected_old, "main": now,
                                         "candidate": validated, "revalidation": moves, "max": MAX_MAIN_MOVES},
                            task_id=task_id, actor="git", commit_sha=now, op_id=op["id"],
                            reason=f"{what} during validation; nothing landed, re-validating against the "
                                   f"new {g.main} ({moves} of {MAX_MAIN_MOVES})")
            op = self.step(op, S.MAIN_MOVED, phase="observed", main_moves=moves, commit_sha=now,
                           data={"code": code}, reason=f"{what}; re-validating ({moves} of {MAX_MAIN_MOVES})")

    def _push(self, op: dict[str, Any], validated: str, remote: str, files: list[str]) -> Outcome:
        g, task_id = self.git, op["task_id"]
        lease = g._last_pushed(task_id) or ""
        op = self.step(op, S.PUSHING, guard=True, remote_sha_before=lease,
                       data={"candidate": validated, "remote": remote},
                       reason=f"pushing {validated[:12]} to {remote} with an explicit lease")
        r = g.push_branch(task_id, remote, validated)
        _fault("push.after")
        if not r.ok:
            if r.stage == "push_lease":
                return Outcome(S.FAILED_POLICY, r.stage, r.output, files)
            return Outcome(S.FAILED_RETRYABLE if is_transient(r.output) else S.FAILED_CHECKS, r.stage, r.output, files)
        self.observe(op, commit_sha=validated, data={"pushed_sha": validated},
                     reason=f"pushed {validated[:12]} to {g.branch(task_id)} on {remote}")
        return Outcome(S.PUSHING, "ok", r.output, files)

    # ---- failures ------------------------------------------------------------------------------
    async def _failed(self, op: dict[str, Any], out: Outcome, actor: str) -> None:
        """Close ``op`` in its failure class and move the task with it, in one transaction."""
        e, task_id = self.e, op["task_id"]
        if out.stage != "exception":
            self.store.emit("gate_failed", {"stage": out.stage, "output": out.output[-8000:]}, task_id=task_id,
                            op_id=op["id"])
        if out.state == S.FAILED_RETRYABLE and int(op["attempt"]) < len(RETRY_DELAYS):
            delay = RETRY_DELAYS[int(op["attempt"])]
            with self.store.transaction():
                self.step(op, S.FAILED_RETRYABLE, phase="observed", error_class=str(S.FAILED_RETRYABLE),
                          error=out.output[-20_000:],
                          reason=f"retryable failure at {op['state']}; retrying in {delay:g} s without using a fix "
                                 "attempt")
                nxt = self.create(task_id, op["kind"], actor="system", attempt=int(op["attempt"]) + 1,
                                  retry_at=time.time() + delay,
                                  reason=f"retry {int(op['attempt']) + 1} of {len(RETRY_DELAYS)} after {delay:g} s")
            self.store.emit("warning", {"text": f"merge step failed ({out.output.strip()[:300]}); retrying in "
                                                f"{delay:g} s"}, task_id=task_id, op_id=op["id"])
            e._track(asyncio.create_task(self.merge(task_id, "system", nxt), name=f"merge-retry-{task_id}"))
            return
        with self.store.transaction():
            self.step(op, out.state, phase="observed", error_class=str(out.state), error=out.output[-20_000:],
                      reason=f"{_CLASS_TEXT[out.state]} at {op['state']}"
                             + (f" (stage '{out.stage}')" if out.stage and out.stage != "exception" else ""))
            if out.state == S.FAILED_RETRYABLE:
                e._fail(task_id, f"merge error after {len(RETRY_DELAYS)} retries: {out.output}", actor="git",
                        extra={"kind": "merge_retries"})
            elif out.state == S.FAILED_FATAL:
                e._fail(task_id, f"merge error: {out.output}", actor="git")
            elif out.stage in ("main_moved", "checkout", "push_lease"):   # policy: ask the user, no fix attempt
                extra: dict[str, Any] = {"kind": out.stage}
                if out.stage == "checkout":
                    extra["files"] = _scope_files(out.output)
                e._fail(task_id, f"cannot land: {out.output}", extra=extra, actor="git")
            else:
                e._gate_failed_now(task_id, out.stage, out.output)

    def close_open(self, task_id: str, state: OpState, reason: str, actor: str = "git") -> None:
        """Close the task's open op (a pull request op that CI, review or a close ended)."""
        op = self.store.open_merge_op(task_id)
        if op is not None:
            self.step(op, state, actor=actor, phase="observed", error_class=str(state), reason=reason)

    # ==== pull requests ========================================================================
    async def open_pr(self, op: dict[str, Any], files: list[str]) -> None:
        e, task_id = self.e, op["task_id"]
        t = self.store.task(task_id)
        assert t is not None
        body = (f"{t.body.strip()}\n\n## Outcome\n\n{t.outcome.strip() or '(none recorded)'}\n\n"
                f"---\nOpened by Workgang for task {t.id}. {len(files)} file(s) changed.")
        op = self.step(op, S.PR_OPENING, data={"title": f"{t.id}: {t.title}", "branch": self.git.branch(task_id)},
                       reason="opening (or finding) the pull request")
        try:
            if t.pr_number:
                number, url = t.pr_number, t.pr_url    # the push updated the existing PR
            else:
                number, url = await asyncio.to_thread(
                    e._gh().create_pr, self.git.branch(task_id), self.git.main, f"{t.id}: {t.title}", body,
                    bool(e.config.get("pr.draft")))
        except (GitHubError, OSError) as ex:
            out = Outcome(S.FAILED_RETRYABLE if is_transient(ex) else S.FAILED_FATAL, "exception", str(ex))
            if out.state == S.FAILED_FATAL:
                with self.store.transaction():
                    self.step(op, S.FAILED_FATAL, phase="observed", error_class=str(S.FAILED_FATAL), error=str(ex),
                              reason="could not open the pull request")
                    e._fail(task_id, f"could not open a pull request: {ex}", actor="git")
                return
            await self._failed(op, out, "git")
            return
        _fault("pr.after_create")
        cur = self.store.merge_op(op["id"]) or op
        kind = int(cur["cancel_requested"] or CANCEL_NONE)
        with self.store.transaction():
            op = self.step(cur, S.AWAITING_PR, phase="observed", pr_number=int(number), data={"pr_url": url},
                           reason=f"pull request #{number} is open")
            if kind:
                self._abort(op, kind, None)
            else:
                self.store.set_status(task_id, Status.PR_OPEN, pr_number=number, pr_url=url, actor="git",
                                      op_id=op["id"], reason=f"merge gate passed; pull request #{number} is open")
        if kind:
            await self._after_abort(task_id, kind)
            return
        self.store.set_setting(f"pr_seen_sha:{task_id}", "")
        self.store.emit("pr", {"state": "opened" if not t.pr_number else "updated", "url": url, "number": number},
                        task_id=task_id, op_id=op["id"])
        e.poke()

    async def pr_merged(self, t: Any, merge_commit: str = "") -> None:
        e = self.e
        remote = str(e.config.get("git.remote", "origin"))
        op = self.store.open_merge_op(t.id)
        if op is None or op["state"] != str(S.AWAITING_PR):
            op = self.create(t.id, "pr", actor="git", reason=f"pull request #{t.pr_number} merged")
        async with e.merge_lock:
            before = await asyncio.to_thread(self.git.head)
            op = self.step(op, S.SYNCING_MAIN, actor="git", expected_old=before, pr_merge_sha=merge_commit,
                           reason=f"pull request #{t.pr_number} merged; updating {self.git.main} from {remote}")
            ok, why = await asyncio.to_thread(self.git.sync_main, remote)
            if ok:
                await asyncio.to_thread(e._record_commits, before, self.git.main, t.id, "task")
                landed = self.git.head()
                if merge_commit and not self.git.is_ancestor(merge_commit, landed):
                    self.store.emit("warning", {"text": f"PR #{t.pr_number}'s merge commit {merge_commit[:12]} is "
                                                        f"not in {self.git.main} after the update"}, task_id=t.id)
                op = self.step(op, S.LANDED, phase="observed", landed_sha=landed, checkout_synced=1, commit_sha=landed,
                               reason=f"{self.git.main} updated to {landed[:12]} from {remote}")
            else:
                self.store.emit("warning", {"text": f"PR merged, but {self.git.main} could not be updated from "
                                                    f"{remote}: {why}"}, task_id=t.id, op_id=op["id"])
                op = self.step(op, S.LANDED, phase="observed", checkout_synced=0,
                               reason=f"pull request merged, but {self.git.main} could not be updated: {why}"[:300])
        if e.config.get("pr.delete_branch", True):
            await asyncio.to_thread(self.git.delete_remote_branch, t.id, remote)
        self.store.close_inbox_for(t.id, "pr merged")
        self.store.emit("pr", {"state": "merged", "url": t.pr_url}, task_id=t.id, op_id=op["id"])
        self.store.emit("merged", {"pr": t.pr_url}, task_id=t.id, op_id=op["id"])
        await e._finish(t.id, "git", f"pull request #{t.pr_number} was merged")
        self._complete(op)

    # ==== restart ==============================================================================
    def reconcile(self) -> None:
        """T7: compare each open op with the repository and resume, roll back or verify it (design section 5).
        Until then open ops stay open and the next merge of their task supersedes them."""


_CLASS_TEXT = {
    S.FAILED_RETRYABLE: "retryable failure; retries used up",
    S.FAILED_CONFLICT: "rebase conflict",
    S.FAILED_CHECKS: "checks failed",
    S.FAILED_POLICY: "policy stop",
    S.FAILED_FATAL: "unexpected error",
}


def _rebase_in_progress(g: Any, wt: Path) -> bool:
    for name in ("rebase-merge", "rebase-apply"):
        p = g.run("rev-parse", "--git-path", name, cwd=wt, check=False).stdout.strip()
        if p and (Path(p) if Path(p).is_absolute() else wt / p).exists():
            return True
    return False


def _scope_files(output: str) -> list[str]:
    return [line[2:].strip() for line in output.splitlines() if line.startswith("- ")]

