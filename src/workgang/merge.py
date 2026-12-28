"""The merge gate as durable merge operations (design: .workgang/reviews/T2.md, sections 2 and 3).

A merge operation ("op", id ``M<n>``) is one attempt to land one candidate. Its row in ``merge_ops`` holds the
state and every SHA the gate relies on. The rule is: **write the intent and preconditions, commit, mutate, then
write what was observed**. Each write is a ``merge_step`` event correlated by ``op_id``, in the same transaction as
the row change; an op's terminal state and the task's status change commit together.

``Engine.merge_lock`` still serialises everything that moves main. The reviewer step runs before an op exists.
On restart ``reconcile()`` checks each open op against the repository and ``resume()`` carries it on (T7, design
section 5); ``_fault()`` marks the fault-injection points (``faults.py``, T8).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import sqlite3
import subprocess
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import evidence, faults, scopes
from .sandbox import commands as confinement
from .github import GitHubError
from .gitops import TAG_PREFIX, GateResult, LandResult, WorktreeTampered
from .models import InboxType, Status
from .store import CANCEL_NONE, CANCEL_TAKEOVER, CANCEL_USER

if TYPE_CHECKING:
    from .engine import Engine

log = logging.getLogger("workgang")


class OpState(str, Enum):
    QUEUED = "QUEUED"
    PREPARING = "PREPARING"
    REBASING = "REBASING"
    VALIDATING = "VALIDATING"
    AWAITING_CHECKS = "AWAITING_CHECKS"   # the gate passed; required human checks are waiting on a person (T16)
    AWAITING_INTEGRATION = "AWAITING_INTEGRATION"   # task op: its gate passed; queued for an integration candidate
    BUILDING = "BUILDING"                 # integration op: the candidate is being built (T19)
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
# with no op open), AWAITING_PR -> ABORTED (cancel or reject while the PR is open). T16 adds AWAITING_CHECKS: the
# gate passed but required human checks have no verdict yet. It holds no lock and no git work; once they are
# resolved it lands the recorded candidate if nothing moved (ROLLBACK_POINT_CREATED / PUSHING), else rebases again
# (REBASING / MAIN_MOVED). A person failing a check ends it in FAILED_CHECKS. T11: a rollback op (kind "rollback")
# goes QUEUED -> LANDING (the compare-and-swap of main back to the rollback point) -> LANDED -> COMPLETED, or
# QUEUED/LANDING -> FAILED_POLICY when it is refused (checkout off main or with clashing edits, main moved).
# T19 (integration candidates, .workgang/reviews/T18.md): with ``gate.integration_commands`` set, a task op whose gate
# passed waits in AWAITING_INTEGRATION (no lock, no git work) until an integration op (kind "integration") lands it
# (-> LANDED), sends it back to its task gate (-> REBASING: a cherry-pick conflict in a batch) or fails it
# (-> FAILED_CHECKS / FAILED_POLICY). An integration op goes QUEUED -> BUILDING -> VALIDATING ->
# ROLLBACK_POINT_CREATED -> LANDING -> LANDED -> COMPLETED; MAIN_MOVED and a restart in VALIDATING rebuild it.
OP_TRANSITIONS: dict[OpState, set[OpState]] = {
    S.QUEUED: {S.PREPARING, S.SYNCING_MAIN, S.LANDING, S.BUILDING, S.FAILED_POLICY, S.ABORTED} | _FAIL_ANY,
    S.BUILDING: {S.BUILDING, S.VALIDATING, S.FAILED_CONFLICT, S.ABORTED} | _FAIL_ANY,
    S.AWAITING_INTEGRATION: {S.REBASING, S.LANDED, S.FAILED_CHECKS, S.FAILED_POLICY, S.ABORTED} | _FAIL_ANY,
    S.PREPARING: {S.REBASING, S.COMPLETED, S.FAILED_POLICY, S.ABORTED} | _FAIL_ANY,
    S.REBASING: {S.VALIDATING, S.FAILED_CONFLICT, S.ABORTED} | _FAIL_ANY,
    S.VALIDATING: {S.ROLLBACK_POINT_CREATED, S.PUSHING, S.FAILED_CHECKS, S.MAIN_MOVED, S.FAILED_POLICY,
                   S.AWAITING_CHECKS, S.AWAITING_INTEGRATION, S.BUILDING, S.ABORTED} | _FAIL_ANY,
    S.AWAITING_CHECKS: {S.ROLLBACK_POINT_CREATED, S.PUSHING, S.REBASING, S.MAIN_MOVED, S.FAILED_CHECKS,
                        S.FAILED_POLICY, S.AWAITING_INTEGRATION, S.ABORTED} | _FAIL_ANY,
    S.MAIN_MOVED: {S.REBASING, S.BUILDING, S.FAILED_POLICY, S.ABORTED} | _FAIL_ANY,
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
CANCELLABLE = (S.QUEUED, S.PREPARING, S.REBASING, S.VALIDATING, S.AWAITING_CHECKS, S.MAIN_MOVED,
               S.ROLLBACK_POINT_CREATED, S.PUSHING, S.PR_OPENING, S.AWAITING_PR, S.AWAITING_INTEGRATION)
IDLE_OPS = (S.QUEUED, S.AWAITING_CHECKS, S.AWAITING_PR, S.AWAITING_INTEGRATION)   # no git work in flight: a cancel aborts at once

MAX_MAIN_MOVES = 5                       # re-validations in a row before asking the user (decision T2/6)
RETRY_DELAYS = (30.0, 120.0, 600.0)      # retryable failures: retried after these, then error + inbox (T2/6)
# Failures worth retrying unchanged: lock files, timeouts, the network, GitHub's side, a busy database, a git that
# was killed part-way (gitops: "git rebase was killed (exit 137)", T91).
TRANSIENT = re.compile(
    r"index\.lock|\.lock'?: File exists|Unable to create .*\.lock|another git process|timed? ?out|"
    r"Could not resolve host|Connection (?:reset|refused|timed out|closed)|Network is unreachable|early EOF|"
    r"RPC failed|remote end hung up|HTTP 5\d\d|\b50[234]\b|rate limit|database is locked|SQLITE_BUSY|"
    r"temporarily unavailable|git \w+ was killed", re.IGNORECASE)


def is_transient(error: BaseException | str) -> bool:
    if isinstance(error, WorktreeTampered):   # C1: a refusal, never retried
        return False
    if isinstance(error, (subprocess.TimeoutExpired, TimeoutError)):
        return True
    if isinstance(error, sqlite3.OperationalError) and "locked" in str(error):
        return True
    return bool(TRANSIENT.search(str(error)))


# T120: the pseudo-check a person answers to approve changes to control files. Its id can't clash with an
# acceptance check's (``models.CHECK_ID`` has no ':'); its evidence rows' version is the digest of the changes.
CONTROL_CHECK = "workgang:control-files"
CONTROL_KIND = "control_files"
CONTROL_DIFF_MAX = 60_000    # characters of the control files' diff kept in the inbox item


def _docs_only(g: Any, files: list[str]) -> bool:
    """Only documentation changed, so ``gate.skip_for_docs_only`` may skip the gate commands. Never when a control
    file changed (T120): ``.workgang/config.toml`` is under ``.workgang/`` but is no document."""
    return g.is_docs_only(files) and not scopes.control_files(files)


def gate_digest(commands: list[str]) -> str:
    return hashlib.sha256("\n".join(commands).encode("utf-8")).hexdigest()[:16]


def _fault(name: str) -> None:
    """Fault-injection point (design section 9; :mod:`workgang.faults`). Does nothing unless a test armed it."""
    faults.point(name)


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
    pending: list[dict[str, Any]] = field(default_factory=list)   # AWAITING_CHECKS: the human checks to ask


class MergeOps:
    """Runs and records merge operations for an :class:`Engine`."""

    def __init__(self, engine: Engine):
        self.e = engine
        self.owner = f"pid{os.getpid()}"
        self.resuming: set[str] = set()   # tasks whose op resume() is carrying on after a restart

    @property
    def store(self):
        return self.e.store

    @property
    def git(self):
        return self.e.git

    # ==== the record ============================================================================
    def create(self, task_id: str, kind: str, *, actor: str, reason: str, attempt: int = 0,
               retry_at: float = 0.0) -> dict[str, Any]:
        """Open a QUEUED op for the task. A stale open op (a pull request op superseded by a new completion, or
        one that reconciliation left open) is closed as ABORTED first."""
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
        if phase == "observed":
            _fault("db.write_fails")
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
        _fault("db.write_fails")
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
        if op is None or op["kind"] == "rollback":   # a rollback op belongs to a done task; nothing to cancel
            return "none"
        what = "take-over" if kind == CANCEL_TAKEOVER else "cancel"
        if S(op["state"]) in IDLE_OPS:   # no git work in flight: abort now
            with self.store.transaction():
                cur = self.store.merge_op(op["id"])
                if cur is not None and self.e.integrator.landing_with(task_id):   # T19: the candidate's CAS ran
                    self.store.emit("merge_step", {"step": op["state"], "phase": "observed",
                                                   "code": f"{what}_too_late"}, task_id=task_id, actor="user",
                                    op_id=op["id"], reason=f"{what} came too late: the integration candidate "
                                                           "holding this task is landing, so the landing stands")
                    return "too_late"
                if cur is not None and cur["finished_at"] is None and S(cur["state"]) in IDLE_OPS:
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
            self.close_check_items(op["task_id"], what)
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
    async def merge(self, task_id: str, actor: str = "agent", op: dict[str, Any] | None = None,
                    entry: str = "prepare") -> None:
        """Run the merge gate for a task whose work is complete (``Engine._merge``). ``entry`` resumes an op that
        :meth:`reconcile` checked after a restart: ``rebase``, ``validate``, ``land`` or ``push``; ``checks``
        carries on an op in AWAITING_CHECKS once its human checks are resolved (T16)."""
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
            _fault("op.created")
        elif op["retry_at"] and op["retry_at"] > time.time():
            await asyncio.sleep(op["retry_at"] - time.time())
        cfg = e.config
        ctx = {
            "gate_cmds": list(cfg.get("gate.commands") or []),
            "skip_docs": bool(cfg.get("gate.skip_for_docs_only", True)),
            "timeout": int(cfg.get("gate.timeout_s") or 1800),
            "write_scope": e.effective_scope(t), "always": e.scope_always(),
            "land_pr": op["kind"] == "pr", "remote": str(cfg.get("git.remote", "origin")),
            "title": t.title, "integration": e.integrator.enabled(),
        }
        async with e.merge_lock:
            cur = self.store.merge_op(op["id"])
            if cur is None or cur["finished_at"] is not None:   # aborted while it waited for the lock
                return
            if entry == "checks" and cur["state"] != str(S.AWAITING_CHECKS):   # another resolution carried it on
                return
            self.store.emit("merge_start", {}, task_id=task_id, op_id=op["id"])
            try:
                out = await asyncio.to_thread(self._work, cur, ctx, entry)
            except _Abort:
                out = Outcome(S.ABORTED)
            except Exception as ex:   # noqa: BLE001 - classified below
                out = Outcome(S.FAILED_RETRYABLE if is_transient(ex) else S.FAILED_FATAL, "exception", str(ex))
            op = self.store.merge_op(op["id"]) or op
            if out.state in (S.AWAITING_CHECKS, S.AWAITING_INTEGRATION) and op["cancel_requested"]:
                out = Outcome(S.ABORTED)
            if out.state == S.AWAITING_CHECKS:
                self._await_checks(op, out)
                return
            if out.state == S.AWAITING_INTEGRATION:
                e.integrator.enqueue(op)
                return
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
        await e._finish(task_id, "git", "merge gate passed and the validated commit landed on main"
                        if out.state == S.LANDED else "no changes to merge")
        if out.state == S.LANDED and cfg.get("git.push_after_merge"):
            # after _finish, so the remote also gets the "done" spec commit: a task branched from main after this
            # one finished would otherwise carry that commit (a control file change, T120) onto a fresh clone's main
            await asyncio.to_thread(self.git.push, cfg.get("git.remote", "origin"))
            self.observe(op, reason=f"pushed {self.git.main} to the remote", data={"pushed": True})
        self._complete(op)

    def _complete(self, op: dict[str, Any]) -> None:
        cur = self.store.merge_op(op["id"])
        if cur is None or cur["finished_at"] is not None:
            return
        head = self.git.head()
        self.step(cur, S.COMPLETED, actor="system", phase="observed", finish_sha=head, commit_sha=head,
                  reason="finished: outcome recorded, spec committed on main, worktree removed")

    def _work(self, op: dict[str, Any], c: dict[str, Any], entry: str = "prepare") -> Outcome:
        """The git side of an op, in a worker thread under ``merge_lock``. Persists intent before and the observed
        result after each mutation; checks for a cancel at each boundary up to the compare-and-swap.

        ``entry`` other than ``prepare`` resumes an op that :meth:`reconcile` has checked against the repository:
        ``rebase`` (REBASING or MAIN_MOVED), ``validate`` (VALIDATING: re-run the gate on the recorded candidate),
        ``land`` (ROLLBACK_POINT_CREATED or LANDING: main is still ``expected_old`` and the branch is still
        ``validated_sha``, so land without re-validating, decision T2/2) or ``push`` (PUSHING)."""
        g, task_id = self.git, op["task_id"]
        if entry == "checks":   # T16: land what was validated if nothing moved while a person decided
            same = (g.head() == op["expected_old"] and g.worktree_exists(task_id)
                    and g.worktree_head(task_id) == op["validated_sha"])
            entry = "land" if same else "rebase"
            self.store.emit("merge_step", {"step": op["state"], "phase": "observed", "code": "checks_resolved",
                                           "entry": entry}, task_id=task_id, actor="system", op_id=op["id"],
                            reason="human checks resolved; " + (
                                "nothing moved, landing the validated candidate" if same else
                                "main or the branch moved meanwhile, rebasing and validating again"))
        if entry == "push":
            validated = op["validated_sha"]
            return self._push(op, validated, c["remote"], g.files_between(op["expected_old"], validated))
        if entry != "prepare":
            return self._loop(op, c, entry, [], int(op["main_moves"] or 0))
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
            _fault("prepare.after_fetch")
            if not ok:
                self.store.emit("warning", {"text": f"could not update {g.main} from {c['remote']}: {why}"},
                                task_id=task_id, op_id=op["id"])
        files = g.changed_files(task_id)
        out_of_scope = scopes.outside(files, c["write_scope"], c["always"], scopes.case_insensitive(g.repo)) \
            if files else []
        op = self.observe(op, branch_sha=g.worktree_head(task_id),
                          data={"files": len(files), "scope_ok": not out_of_scope},
                          reason=f"worktree committed; {len(files)} file(s) changed"
                                 + ("; some are outside the write scope" if out_of_scope else ""))
        if not files:
            return Outcome(S.COMPLETED)
        if out_of_scope:
            return Outcome(S.FAILED_POLICY, "scope", "Files changed outside the task's write scope "
                           f"({', '.join(c['write_scope'])}):\n" + "\n".join(f"- {f}" for f in out_of_scope), files)
        return self._loop(op, c, "rebase", files, 0)

    def _loop(self, op: dict[str, Any], c: dict[str, Any], entry: str, files: list[str], moves: int) -> Outcome:
        """Rebase, validate and land, re-validating when main moves. ``entry`` says where the first round starts."""
        g, task_id = self.git, op["task_id"]
        while True:
            resume, entry = entry, "rebase"
            # Validate against a pinned main, and land exactly what was validated, only onto that main.
            if resume in ("validate", "land"):   # reconcile checked the recorded SHAs against the repository
                expected_old, rebased = op["expected_old"], op["rebased_sha"]
                files = g.files_between(expected_old, rebased)
            else:
                moved_refs = g.refs_moved()   # H2: never rebase onto a main that moved behind Workgang's back
                if moved_refs:
                    return Outcome(S.FAILED_POLICY, "refs_moved", g.refs_moved_text(moved_refs), files)
                expected_old = g.head()
                op = self.step(op, S.REBASING, guard=True, onto_sha=expected_old,
                               branch_sha=g.worktree_head(task_id),
                               reason=f"rebasing onto {g.main} at {expected_old[:12]}")
                _fault("rebase.before")
                if faults._armed:   # git stops part-way, leaving the rebase in progress (as if it were killed)
                    faults.point("rebase.during", cwd=str(g.worktree_path(task_id)), settle=120,
                                 argv=["git", "rebase", "--force-rebase", "--exec", "exit 1", expected_old])
                r = g.rebase_onto_main(task_id, expected_old)
                if not r.ok:
                    return Outcome(S.FAILED_CONFLICT, r.stage, r.output, files)
                rebased = g.worktree_head(task_id)
                _fault("rebase.after")
                op = self.observe(op, rebased_sha=rebased, reason=f"rebased to {rebased[:12]}")
                files = g.files_between(expected_old, rebased)
            if resume == "land":   # decision T2/2: validated against this very main; not re-run
                validated = op["validated_sha"]
            else:
                cmds: list[str] = []
                if not (c["skip_docs"] and _docs_only(g, files)):
                    groups = self.e.scoped_gate_groups(files)
                    cmds = c["gate_cmds"] + [cmd for grp in groups for cmd in grp["commands"]]
                    if groups:
                        self.store.emit("gate_groups", {"groups": [grp["name"] for grp in groups]}, task_id=task_id)
                t = self.store.task(task_id)
                checks = [ck for ck in (t.acceptance if t else []) if ck.get("kind") == "command"]
                op = self.step(op, S.VALIDATING, guard=True, expected_old=expected_old,
                               gate_digest=gate_digest(cmds),
                               data={"candidate": rebased, "commands": len(cmds), "checks": len(checks)},
                               reason=f"validating {rebased[:12]} against {g.main} at {expected_old[:12]}")
                tail = ""
                if cmds or checks:
                    _fault("gate.before")
                # H1: the session's code runs under the task's own profile (restricted env, or its container)
                confine = confinement.for_task(self.e.config, g, t) if t is not None else None
                if cmds:
                    if faults._armed:
                        faults.point("gate.during", argv=cmds[0], cwd=str(g.worktree_path(task_id)))
                    r = g.run_gate(task_id, cmds, c["timeout"], confine=confine)
                    if not r.ok:
                        return Outcome(S.FAILED_CHECKS, r.stage, r.output, files)
                    tail = r.output[-2000:]
                results: dict[str, str] = {}
                if checks and t is not None:   # acceptance evidence on the candidate (T15); enforcement is T16
                    _fault("checks.before")
                    rows = evidence.run_checks(self.store, self.e.fdir, t, g.worktree_path(task_id), rebased,
                                               op_id=op["id"], timeout_s=c["timeout"], confine=confine)
                    results = {row["check_id"]: row["status"] for row in rows}
                validated = g.worktree_head(task_id)
                _fault("gate.after")
                ran = bool(cmds or checks)
                data: dict[str, Any] = {"verdict": "passed", "tail": tail} if ran else {"verdict": "skipped"}
                if results:
                    data["checks"] = results
                if t is not None and t.consumes:   # T95: which contract versions this candidate was validated with
                    from . import contracts
                    vers = contracts.blobs(g, rebased, t.consumes)
                    data["contracts"] = {pth: vers.get(pth, "") for pth in t.consumes}
                    self.store.emit("contract_versions", {"contracts": data["contracts"], "op": op["id"]},
                                    task_id=task_id, actor="git", commit_sha=rebased,
                                    reason=f"validated {rebased[:12]} with these versions of its consumed contracts")
                bad = [k for k, v in results.items() if v != evidence.PASSED]
                op = self.observe(op, validated_sha=validated, data=data,
                                  reason=(f"gate passed on {validated[:12]}" if ran else "no gate commands to run")
                                  + (f"; acceptance check(s) not passing: {', '.join(bad)}" if bad else ""))
                pending: list[dict[str, Any]] = []
                if t is not None and t.acceptance and validated == rebased:   # enforcement (T16)
                    failed, pending = evidence.blocking(evidence.status(self.store, t, validated))
                    if failed:
                        return Outcome(S.FAILED_CHECKS, "acceptance",
                                       evidence.failure_text(self.store, t, failed, validated), files,
                                       pending=failed)
                if validated == rebased:   # T120: changed control files wait for a person's approval
                    pending = pending + self.control_pending(task_id, expected_old, validated, files)
                if pending:
                    return Outcome(S.AWAITING_CHECKS, "acceptance", "", files, pending=pending)
            integrate = c.get("integration") and not _docs_only(g, files) and not (
                resume == "land" and op["state"] in (str(S.ROLLBACK_POINT_CREATED), str(S.LANDING)))
            moved_refs = g.refs_moved(validated)   # H2: refs moved without Workgang while a sandboxed session ran
            if moved_refs:
                return Outcome(S.FAILED_POLICY, "refs_moved", g.refs_moved_text(moved_refs), files)
            if validated != rebased:
                res: GateResult = GateResult(False, "branch_moved",
                                             f"the branch moved from {rebased} to {validated} during the gate")
            elif c["land_pr"]:
                if integrate:   # T18 decision 5: integration checks run locally on the very commit that is pushed
                    failed = self.e.integrator.check_inline(op, validated, g.worktree_path(task_id))
                    if failed:
                        return Outcome(S.FAILED_CHECKS, "integration", failed, files)
                return self._push(op, validated, c["remote"], files)
            elif integrate:   # T19: queue for an integration candidate; the integration op lands it
                return Outcome(S.AWAITING_INTEGRATION, "integration", "", files)
            elif g.current_branch() != g.main:
                return Outcome(S.FAILED_POLICY, "merge", f"primary checkout is not on {g.main}", files)
            elif g.head() != expected_old:   # cheap early check; the swap below is the real one
                res = LandResult(False, "main_moved", f"{g.main} is at {g.head()}, expected {expected_old}")
            else:
                tag = f"{TAG_PREFIX}{task_id}"
                if resume == "land" and op["state"] == str(S.LANDING):   # the tag was recorded; make sure it is there
                    g.run("tag", "-f", tag, expected_old)
                else:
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
                res = g.advance_main(validated, expected_old, f"workgang: land {task_id} ({op['id']})",
                                     after_cas=lambda: _fault("land.after_cas"))
                if res.ok:
                    _fault("land.after_checkout_sync")
                    landed = g.head()
                    op = self.step(op, S.LANDED, phase="observed", landed_sha=landed,
                                   checkout_synced=int(res.checkout_synced), commit_sha=landed,
                                   reason=f"{g.main} moved from {expected_old[:12]} to {landed[:12]}"
                                          + ("" if res.checkout_synced else "; the primary checkout was not synced"))
                    _fault("land.after_record")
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
                e._gate_failed_now(task_id, out.stage, out.output,
                                   extra={"checks": [p["id"] for p in out.pending]} if out.stage == "acceptance"
                                   else None)
            self.close_check_items(task_id, "the merge operation ended")

    # ---- human acceptance checks (T16) ------------------------------------------------------------
    def _await_checks(self, op: dict[str, Any], out: Outcome) -> None:
        """The gate passed but required human checks have no verdict: park the op in AWAITING_CHECKS and ask a
        person, one inbox item per check. The task stays ``merging``; nothing holds the merge lock meanwhile."""
        ids = [p["id"] for p in out.pending]
        what = [f"approval of control file changes ({', '.join(p['files'])})" if p["id"] == CONTROL_CHECK
                else f"human check {p['id']}" for p in out.pending]
        with self.store.transaction():
            op = self.step(op, S.AWAITING_CHECKS, phase="observed", actor="system",
                           data={"pending": ids, "candidate": op["validated_sha"]},
                           reason=f"gate passed on {op['validated_sha'][:12]}; waiting for a person: "
                                  f"{'; '.join(what)}"[:300])
            self.ensure_check_items(op, out.pending)
        self.e.poke()

    def ensure_check_items(self, op: dict[str, Any], pending: list[dict[str, Any]]) -> list[int]:
        """An open ``check`` inbox item for each pending human check that has none. Returns the new item ids."""
        task_id = op["task_id"]
        have = {}
        asked = {p["version"] for p in pending if p["id"] == CONTROL_CHECK}
        for it in self.store.inbox(task_id=task_id):
            if it.type != InboxType.CHECK:
                continue
            if it.payload.get("check_id") == CONTROL_CHECK and it.payload.get("check_version") not in asked:
                # T120: it showed other changes than the candidate has now; ask about these instead
                self.store.resolve_inbox(it.id, {"closed": "the control file changes it asked about changed"})
                continue
            have[it.payload.get("check_id")] = it
        t = self.store.task(task_id)
        title = t.title if t else task_id
        made = []
        for p in pending:
            if p["id"] in have:
                continue
            if p["id"] == CONTROL_CHECK:
                item = self.store.add_inbox(task_id, InboxType.CHECK, {
                    "kind": CONTROL_KIND, "check_id": CONTROL_CHECK, "description": p["description"],
                    "check_version": p["version"], "required": True, "op_id": op["id"],
                    "candidate": op["validated_sha"], "branch": self.git.branch(task_id), "files": p["files"],
                    "diff": p["diff"], "diff_truncated": p["diff_truncated"],
                    "reason": f"{task_id} ({title}) passed the merge gate but changes control files that widen what "
                              f"later sessions or the gate may do: {', '.join(p['files'])}. Read the changes and "
                              "approve them (it lands) or refuse them (sends it back for a fix)."})
                made.append(item.id)
                continue
            item = self.store.add_inbox(task_id, InboxType.CHECK, {
                "kind": "acceptance_check", "check_id": p["id"], "description": p.get("description", ""),
                "check_version": p["version"], "required": bool(p["required"]), "op_id": op["id"],
                "candidate": op["validated_sha"], "branch": self.git.branch(task_id),
                "reason": f"{task_id} ({title}) passed the merge gate; confirm the human check '{p['id']}' "
                          "before it lands: pass, fail (sends it back for a fix) or waive (with a reason)."})
            made.append(item.id)
        return made

    def close_check_items(self, task_id: str, reason: str) -> None:
        for it in self.store.inbox(task_id=task_id):
            if it.type == InboxType.CHECK:
                self.store.resolve_inbox(it.id, {"closed": reason})

    def pending_checks(self, op: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """(failed, pending) for an op's recorded candidate (``evidence.blocking``), with the control file approval
        it still needs (:meth:`control_pending`)."""
        t = self.store.task(op["task_id"])
        if t is None:
            return [], []
        failed, pending = evidence.blocking(evidence.status(self.store, t, op["validated_sha"]))
        old, new = op["expected_old"], op["validated_sha"]
        if old and new:
            pending = pending + self.control_pending(t.id, old, new, self.git.files_between(old, new))
        return failed, pending

    # ---- control files (security finding H4, T120) -----------------------------------------------------------
    def control_changes(self, old: str, new: str, files: list[str]) -> tuple[str, list[str]]:
        """(version, paths): the control files (``scopes.control_files``) among ``files`` that differ between
        ``old`` and ``new``, and a digest of what they hold at ``new`` (path, mode and blob, or deleted). A person's
        approval is bound to that digest: any later change to those files, or another control file, asks again."""
        ctl = scopes.control_files(files)
        if not ctl:
            return "", []
        want = set(ctl)
        raw = self.git.run("diff", "--raw", "-z", "--no-renames", "--no-abbrev", old, new).stdout.split("\0")
        entries = []
        for meta, path in zip(raw[0::2], raw[1::2]):   # ":<old mode> <new mode> <old blob> <new blob> <status>"
            if path in want:
                parts = meta.split()
                entries.append(f"{path}\0{parts[1] if len(parts) > 1 else ''}\0{parts[3] if len(parts) > 3 else ''}")
        if not entries:
            return "", []
        version = hashlib.sha256("\n".join(sorted(entries)).encode("utf-8", "surrogateescape")).hexdigest()
        return version, sorted(p.split("\0", 1)[0] for p in entries)

    def control_pending(self, task_id: str, old: str, new: str, files: list[str]) -> list[dict[str, Any]]:
        """The control file approval the candidate ``new`` still needs (one pending entry), or nothing: no control
        file changed, or a person approved exactly these changes (an evidence row, ``CONTROL_CHECK`` at the digest)."""
        version, paths = self.control_changes(old, new, files)
        if not paths:
            return []
        rows = self.store.evidence(task_id, check_id=CONTROL_CHECK, check_version=version)
        if any(r["status"] == evidence.PASSED for r in rows):
            return []
        p = self.git.run("diff", "--no-renames", old, new, "--", *paths, check=False,
                         env={"GIT_LITERAL_PATHSPECS": "1"})
        diff = p.stdout
        return [{"id": CONTROL_CHECK, "kind": CONTROL_KIND, "required": True, "version": version, "files": paths,
                 "description": "Changes to control files: " + ", ".join(paths),
                 "diff": diff[:CONTROL_DIFF_MAX], "diff_truncated": len(diff) > CONTROL_DIFF_MAX}]

    async def checks_resolved(self, task_id: str, actor: str = "user") -> bool:
        """After a verdict, a waiver or an edit of the checks: carry on an op in AWAITING_CHECKS whose required
        human checks are all passed or waived. True if the merge was resumed."""
        op = self.store.open_merge_op(task_id)
        if op is None or op["state"] != str(S.AWAITING_CHECKS):
            return False
        _failed, pending = self.pending_checks(op)
        if pending:
            self.ensure_check_items(op, pending)
            return False
        self.e._track(asyncio.create_task(self.merge(task_id, actor, op, "checks"), name=f"merge-checks-{task_id}"))
        return True

    async def human_failed(self, task_id: str, check_id: str, text: str, stage: str = "acceptance") -> None:
        """A person failed a human check (or refused control file changes, ``stage`` ``control_files``): end the
        waiting op in FAILED_CHECKS and send the task back for a fix."""
        async with self.e.merge_lock:
            op = self.store.open_merge_op(task_id)
            if op is None or op["state"] != str(S.AWAITING_CHECKS):
                return
            await self._failed(op, Outcome(S.FAILED_CHECKS, stage, text, pending=[{"id": check_id}]), "user")
        self.e.poke()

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
        if op is None or op["state"] not in (str(S.AWAITING_PR), str(S.SYNCING_MAIN)):   # SYNCING_MAIN: a restart
            op = self.create(t.id, "pr", actor="git", reason=f"pull request #{t.pr_number} merged")
        async with e.merge_lock:
            before = await asyncio.to_thread(self.git.head)
            op = self.step(op, S.SYNCING_MAIN, actor="git", expected_old=before, pr_merge_sha=merge_commit,
                           reason=f"pull request #{t.pr_number} merged; updating {self.git.main} from {remote}")
            hook = {"after_fetch": lambda: _fault("prsync.after_fetch")} if faults._armed else {}
            ok, why = await asyncio.to_thread(self.git.sync_main, remote, **hook)
            if ok:
                _fault("prsync.after_cas")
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
        await self._pr_finish(t, op)

    async def _pr_finish(self, t: Any, op: dict[str, Any]) -> None:
        """A pull request op that reached LANDED: delete the branch, record the merge, finish the task."""
        e = self.e
        remote = str(e.config.get("git.remote", "origin"))
        if e.config.get("pr.delete_branch", True):
            await asyncio.to_thread(self.git.delete_remote_branch, t.id, remote)
        self.store.close_inbox_for(t.id, "pr merged")
        if not self._has_event(op, "merged"):   # once per op, also when a restart repeats this
            self.store.emit("pr", {"state": "merged", "url": t.pr_url}, task_id=t.id, op_id=op["id"])
            self.store.emit("merged", {"pr": t.pr_url}, task_id=t.id, op_id=op["id"])
        await e._finish(t.id, "git", f"pull request #{t.pr_number} was merged")
        self._complete(op)

    # ==== rollback (kind "rollback", T11; design section 3, last row) ===============================
    async def rollback(self, task_id: str, actor: str = "user") -> list[str]:
        """Move main back to ``workgang/pre-<task_id>`` and reopen that task and every task landed after it.

        A persisted op like a landing: the intent (target, ``expected_old`` = main, the tasks to reopen) is written
        before main moves; the move is a compare-and-swap on ``refs/heads/main`` followed by ``read-tree -m -u`` in
        the primary checkout, so uncommitted edits survive unless they touch a path the rollback changes, in which
        case nothing moves (``FAILED_POLICY``, ``ValueError``). Returns the reopened task ids."""
        async with self.e.merge_lock:
            op = await asyncio.to_thread(self._rollback_open, task_id, actor)
            op = await asyncio.to_thread(self._rollback_land, op)
        return await self._rollback_finish(op)

    def _rollback_open(self, task_id: str, actor: str) -> dict[str, Any]:
        g = self.git
        ids = [x["task_id"] for x in g.rollback_tags()]
        if task_id not in ids:
            raise ValueError(f"no rollback point for {task_id}")
        if self.store.open_merge_op(task_id) is not None:
            raise ValueError(f"{task_id} has a merge operation in progress; wait for it to finish")
        tag = f"{TAG_PREFIX}{task_id}"
        moved = [m for m in g.refs_moved() if m["ref"] in (f"refs/heads/{g.main}", f"refs/tags/{tag}", "?")]
        if moved:   # H2: the rollback point or main moved without Workgang while a sandboxed session ran
            raise ValueError(f"rollback of {task_id} refused: {g.refs_moved_text(moved)}")
        base, old = self._tag_sha(task_id), g.head()
        if not g.is_ancestor(base, old):
            raise ValueError(f"{g.main} no longer contains the rollback point {tag} ({base[:12]}); nothing to roll back")
        reopen = [tid for tid in ids if (sha := self._tag_sha(tid)) and g.is_ancestor(base, sha)
                  and g.is_ancestor(sha, old)]
        log_out = g.run("log", "--format=%H%x1f%s", f"{base}..{old}", check=False).stdout
        removed = [dict(zip(("sha", "subject"), line.split("\x1f", 1))) for line in log_out.splitlines() if line]
        carrying = []   # unfinished tasks whose branch already holds work that is about to leave main
        for t in self.store.tasks():
            if t.id in reopen or not g.worktree_exists(t.id):
                continue
            mb = g.run("merge-base", g.worktree_head(t.id), old, check=False).stdout.strip()
            if mb and not g.is_ancestor(mb, base):
                carrying.append(t.id)
        return self.store.insert_merge_op(
            task_id, "rollback", str(S.QUEUED), actor=actor, owner=self.owner, base_sha=base, expected_old=old,
            rollback_tag=tag, data={"reopen": reopen, "removed": removed[:200], "removed_count": len(removed),
                                    "in_flight": carrying},
            reason=f"rollback of {task_id}: move {g.main} back from {old[:12]} to {base[:12]} and reopen "
                   f"{len(reopen)} task(s)")

    def _tag_sha(self, task_id: str) -> str:
        return self.git.run("rev-parse", "--verify", "--quiet", f"refs/tags/{TAG_PREFIX}{task_id}^{{commit}}",
                            check=False).stdout.strip()

    def _rollback_plan(self, op: dict[str, Any]) -> dict[str, Any]:
        """What the op recorded before main moved (its QUEUED intent): ``reopen``, ``removed``, ``in_flight``."""
        for ev in self.store.merge_op_events(op["id"]):
            if ev["type"] == "merge_step" and "reopen" in ev["data"]:
                return ev["data"]
        return {"reopen": [op["task_id"]], "removed": [], "in_flight": []}

    def _rollback_land(self, op: dict[str, Any]) -> dict[str, Any]:
        """The compare-and-swap of main from ``expected_old`` back to ``base_sha``, then the checkout sync. Raises
        ``ValueError`` (with the op closed as FAILED_POLICY) if it is refused; nothing has moved then."""
        g, task_id = self.git, op["task_id"]
        base, old = op["base_sha"], op["expected_old"]
        if g.current_branch() != g.main:
            self._rollback_refused(op, f"the primary checkout is not on {g.main}; check it out, then retry")
        op = self.step(op, S.LANDING, actor="git", data={"target": base},
                       reason=f"compare-and-swap of {g.main} from {old[:12]} back to {base[:12]} (rollback of "
                              f"{task_id})")
        _fault("rollback.before_cas")
        res = g.advance_main(base, old, f"workgang: roll back {task_id} ({op['id']})")
        if not res.ok:
            if res.stage == "checkout":
                paths = [line for line in res.output.splitlines() if line.startswith("- ")]
                text = ("The primary checkout has uncommitted changes to files the rollback would change. Commit or "
                        "stash them, then retry:\n" + "\n".join(paths))
            elif res.stage == "main_moved":
                text = f"{res.output}: main moved while the rollback started. Nothing moved; retry."
            else:
                text = res.output
            self._rollback_refused(op, text)
        _fault("rollback.after_cas")
        return self.step(op, S.LANDED, phase="observed", landed_sha=base, checkout_synced=int(res.checkout_synced),
                         commit_sha=base, data={"from_sha": old, "to_sha": base},
                         reason=f"{g.main} moved back from {old[:12]} to {base[:12]}"
                                + ("" if res.checkout_synced else "; the primary checkout was not synced"))

    def _rollback_refused(self, op: dict[str, Any], text: str, actor: str = "git") -> None:
        self.step(op, S.FAILED_POLICY, actor=actor, phase="observed", error_class=str(S.FAILED_POLICY),
                  error=text[:20_000], reason=f"rollback refused; nothing moved: {text}"[:300])
        raise ValueError(f"rollback of {op['task_id']} refused: {text}")

    async def _rollback_finish(self, op: dict[str, Any]) -> list[str]:
        """The bookkeeping after main moved back, each step safe to repeat after a restart: delete the rollback
        tags of the reopened tasks, mark their ledger commits rolled back, reopen the tasks, record one
        ``rollback`` event with both SHAs, then COMPLETED."""
        e, g = self.e, self.git
        target, base, old = op["task_id"], op["base_sha"], op["expected_old"]
        plan = self._rollback_plan(op)
        reopen: list[str] = list(plan.get("reopen") or [])
        async with e.merge_lock:
            deleted = []
            for tid in reopen:
                sha = self._tag_sha(tid)
                if sha and g.is_ancestor(base, sha) and g.is_ancestor(sha, old):
                    g.run("tag", "-d", f"{TAG_PREFIX}{tid}", check=False)
                    deleted.append(f"{TAG_PREFIX}{tid}")
            if deleted:
                op = self.observe(op, data={"tags_deleted": deleted},
                                  reason=f"deleted {len(deleted)} rollback point(s) that main no longer has")
            _fault("rollback.after_tags")
            for c in self.store.commits(limit=100_000):
                if c["kind"] != "rolled_back" and not g.is_ancestor(c["sha"], g.main):
                    self.store.add_commit({**c, "kind": "rolled_back"})
            for tid in reopen:
                t = self.store.task(tid)
                if t and t.status == Status.DONE:
                    self.store.set_status(tid, Status.READY, session_id=None, outcome="", fix_attempts=0, tier=0,
                                          actor="user", code="rollback", op_id=op["id"],
                                          reason=f"reopened by the rollback of {target}")
            if not self._has_event(op, "rollback"):
                carrying = list(plan.get("in_flight") or [])
                self.store.emit("rollback", {"to_before": target, "reopened": reopen, "from_sha": old,
                                             "to_sha": base, "removed_count": plan.get("removed_count", 0),
                                             "removed": plan.get("removed", []), "in_flight": carrying,
                                             "checkout_synced": bool(op["checkout_synced"])},
                                task_id=target, actor="user", commit_sha=base, op_id=op["id"],
                                reason=f"rolled {g.main} back from {old[:12]} to {base[:12]}, before {target}")
                if carrying:
                    self.store.emit("warning", {"text": (
                        f"{', '.join(carrying)} already hold(s) work the rollback of {target} took off {g.main}; "
                        "landing them as they are brings it back. Restart them or drop those commits.")},
                        task_id=target, op_id=op["id"])
                if not op["checkout_synced"]:
                    text = (f"{g.main} moved back to {base[:12]}, but the primary checkout was not brought along. "
                            f"Stash or commit your changes, then run `git read-tree -m -u {old} {base}` in the "
                            "primary checkout (and `git stash pop`).")
                    self.store.emit("warning", {"text": text}, task_id=target, op_id=op["id"])
                    self.store.add_inbox(target, InboxType.ERROR, {"kind": "checkout_not_synced", "reason": text})
            cur = self.store.merge_op(op["id"])
            if cur is not None and cur["finished_at"] is None:
                self.step(cur, S.COMPLETED, actor="system", phase="observed", finish_sha=g.head(), commit_sha=base,
                          reason=f"rollback of {target} finished: {len(reopen)} task(s) reopened")
        e.sync_from_files()
        e.poke()
        return reopen

    def _reconcile_rollback(self, op: dict[str, Any]) -> bool:
        """Design section 5, rollback row: main at the target means only the bookkeeping is left; main still at
        ``expected_old`` means the compare-and-swap never ran, so it is retried; anything else stops with an inbox
        item. True: :meth:`resume` carries it on."""
        g, st = self.git, S(op["state"])
        base, old = op["base_sha"], op["expected_old"]
        if st == S.LANDED:
            self._note(op, "finish", "the rollback had moved main before the restart; finishing its bookkeeping")
            return True
        main = g.head()
        if main == base:
            if st == S.QUEUED:
                op = self.step(op, S.LANDING, actor="system", phase="observed",
                               reason=f"{g.main} is already at the rollback target {base[:12]}")
            synced = self._sync_checkout(old, base)
            self.step(op, S.LANDED, actor="system", phase="observed", landed_sha=base, checkout_synced=int(synced),
                      commit_sha=base, data={"from_sha": old, "to_sha": base},
                      reason=f"{g.main} is already at {base[:12]}; recorded the rollback"
                             + ("" if synced else "; the primary checkout was not synced"))
            self._note(op, "rolled_back", f"the compare-and-swap had moved {g.main} back to {base[:12]} before the "
                                          "restart; recorded it")
            return True
        if main == old:
            self._note(op, "retry", f"{g.main} is still {old[:12]}: the rollback never moved it; trying again")
            return True
        text = (f"{g.main} is at {main[:12]}, neither the rollback target {base[:12]} nor {old[:12]} where the "
                f"rollback of {op['task_id']} started. It was stopped; nothing was changed. Roll back again if you "
                "still want it.")
        self._note(op, "main_moved", text)
        self.step(op, S.FAILED_POLICY, actor="system", phase="observed", error_class=str(S.FAILED_POLICY),
                  error=text, reason=text[:300])
        self.store.emit("warning", {"text": text}, task_id=op["task_id"], op_id=op["id"])
        self.store.add_inbox(op["task_id"], InboxType.ERROR, {"kind": "rollback", "reason": text})
        return False

    async def _rollback_resume(self, op: dict[str, Any]) -> None:
        if S(op["state"]) != S.LANDED:
            async with self.e.merge_lock:
                try:
                    op = await asyncio.to_thread(self._rollback_land, op)
                except ValueError as ex:   # recorded on the op as FAILED_POLICY; tell the user
                    self.store.emit("warning", {"text": str(ex)}, task_id=op["task_id"], op_id=op["id"])
                    self.store.add_inbox(op["task_id"], InboxType.ERROR, {"kind": "rollback", "reason": str(ex)})
                    return
        await self._rollback_finish(op)

    # ==== restart ==============================================================================
    def reconcile(self) -> list[tuple[str, str]]:
        """Compare each open op with the repository, oldest first (design section 5). Each op is rolled back, has
        what git already did recorded, or is left at the step to resume from; nothing is re-run blindly. Every
        decision is a ``reconcile`` event (actor ``system``) and leaves the op in a state whose check gives the
        same answer, so a second run ends the same way. A task left ``merging`` with no op whose work is already
        on main is finished too. Returns the work :meth:`resume` carries on with once an event loop runs
        (``Engine.tick``): ``("op", op_id)`` or ``("finish", task_id)``."""
        todo: list[tuple[str, str]] = []
        for op in self.store.merge_ops(open_only=True):
            try:
                if self._reconcile_op(op):
                    todo.append(("op", op["id"]))
            except Exception as ex:   # one bad op must not stop the start-up
                log.exception("reconciling merge operation %s failed", op["id"])
                self.store.emit("warning", {"text": f"could not reconcile merge operation {op['id']}: {ex}"},
                                task_id=op["task_id"], op_id=op["id"])
            _fault("reconcile.after_step")
        open_tasks = {op["task_id"] for op in self.store.merge_ops(open_only=True)}
        for t in self.store.tasks():
            if t.status == Status.MERGING and t.id not in open_tasks and self._landed_without_op(t.id):
                self.store.emit("reconcile", {"code": "landed_without_op"}, task_id=t.id, actor="system",
                                reason=f"{t.id} was merging with no merge operation, and its branch is already on "
                                       f"{self.git.main}: finishing it")
                todo.append(("finish", t.id))
        ops = {op["id"]: op["task_id"] for op in self.store.merge_ops(open_only=True)}
        self.resuming = {ops.get(ref, ref) for _, ref in todo}   # poll_prs leaves these to resume()
        return todo

    def _note(self, op: dict[str, Any], code: str, reason: str, **data: Any) -> None:
        self.store.emit("reconcile", {"code": code, "state": op["state"], **data}, task_id=op["task_id"],
                        actor="system", op_id=op["id"], reason=reason[:300])

    def _reconcile_op(self, op: dict[str, Any]) -> bool:
        """Check one open op against the repository (design section 5's table). True: :meth:`resume` it."""
        g, task_id = self.git, op["task_id"]
        st = S(op["state"])
        t = self.store.task(task_id)
        if op["kind"] == "rollback":
            return self._reconcile_rollback(op)
        if op["kind"] == "integration":
            return self.e.integrator.reconcile(op)
        if op["kind"] == "merge" and self.e.integrator.carried(op):   # T19: its integration op decides
            self._note(op, "carried_by_integration", "an open integration operation carries this task; it is "
                                                     "reconciled with that operation")
            return False
        if op["kind"] not in ("merge", "pr"):
            self._note(op, "unknown_kind", f"merge operation kind '{op['kind']}' is not reconciled; left open")
            return False
        # A pull request op keeps its task pr_open (or error) from AWAITING_PR until the task is done.
        want = ({Status.PR_OPEN, Status.ERROR} if op["kind"] == "pr" and st in (S.AWAITING_PR, S.SYNCING_MAIN, S.LANDED)
                else {Status.MERGING})
        if t is None or t.status not in want:
            have = t.status if t is not None else "missing"
            want_text = " or ".join(sorted(str(w) for w in want))
            if st in CANCELLABLE and S.ABORTED in OP_TRANSITIONS[st]:   # nothing has landed: close it
                self._drop_tag(op)
                self._note(op, "status_mismatch", f"the task is {have}, not {want_text}; nothing landed, so the "
                                                  "operation is closed")
                self.step(op, S.ABORTED, actor="system", phase="observed", error_class=str(S.ABORTED),
                          error="status mismatch", reason=f"closed on restart: the task is {have}")
                return False
            self._note(op, "status_mismatch", f"the task is {have}, not {want_text}; carrying on with the operation")
        if st in (S.QUEUED, S.PREPARING, S.MAIN_MOVED, S.PR_OPENING):
            self._note(op, "resume", f"resuming at {st}: the step is safe to repeat")
            return True
        if st == S.AWAITING_PR:
            self._note(op, "awaiting_pr", "the pull request is open; polling carries on")
            return False
        if st == S.AWAITING_INTEGRATION:   # T19: nothing in flight; the queue is rebuilt from the database
            self._note(op, "awaiting_integration", "queued for an integration candidate; the queue carries on")
            return False
        if st == S.AWAITING_CHECKS:   # T16: nothing in flight; a person's answer (or one given meanwhile) moves it
            _failed, pending = self.pending_checks(op)
            if not pending:
                self._note(op, "checks_resolved", "the human checks are resolved; carrying on with the merge")
                return True
            made = self.ensure_check_items(op, pending)
            self._note(op, "awaiting_checks", f"still waiting for a person on {', '.join(p['id'] for p in pending)}"
                       + (f"; re-opened {len(made)} inbox item(s)" if made else ""), pending=[p["id"] for p in pending])
            return False
        if st == S.LANDED:
            self._note(op, "finish", "landed before the restart; running the finish steps again (each runs once)")
            return True
        main = g.head()
        if st == S.REBASING:
            wt = g.worktree_path(task_id)
            if _rebase_in_progress(g, wt):
                g.run("rebase", "--abort", cwd=wt, check=False)
                self._note(op, "rebase_aborted", "a rebase was in progress; aborted it")
            tip = g.worktree_head(task_id)
            onto = op["onto_sha"]
            if onto and main == onto and g.is_ancestor(onto, tip):
                self.step(op, S.VALIDATING, actor="system", phase="observed", rebased_sha=tip, expected_old=onto,
                          reason=f"the rebase onto {onto[:12]} had finished at {tip[:12]}; validating it")
                self._note(op, "rebase_finished", f"the branch is a finished rebase onto {onto[:12]}",
                           rebased_sha=tip)
            else:
                self._note(op, "retry_rebase", "the rebase had not finished; rebasing again")
            return True
        tip = g.worktree_head(task_id) if g.worktree_exists(task_id) else ""
        exp, val = op["expected_old"], op["validated_sha"]
        if st == S.VALIDATING:
            if main != exp:
                self._moved(op, "main_moved", main)
            elif tip != op["rebased_sha"]:
                self._moved(op, "branch_moved", main, tip)
            else:
                self._note(op, "revalidate", "the gate's verdict was not recorded; running the gate again on the "
                                             "same candidate")
            return True
        if st in (S.ROLLBACK_POINT_CREATED, S.LANDING):
            if val and (main == val or (st == S.LANDING and g.is_ancestor(val, main))):
                # The compare-and-swap happened (or someone landed exactly this commit): record it.
                if st == S.ROLLBACK_POINT_CREATED:
                    op = self.step(op, S.LANDING, actor="system", phase="observed",
                                   reason=f"{g.main} is already at the validated commit {val[:12]}")
                synced = self._sync_checkout(exp, val) if main == val else self._index_is(main)
                self.step(op, S.LANDED, actor="system", phase="observed", landed_sha=val,
                          checkout_synced=int(synced), commit_sha=val,
                          reason=f"{g.main} already holds {val[:12]}; recorded the landing"
                                 + ("" if synced else "; the primary checkout was not synced"))
                self.e._record_commits(exp, val, task_id, "task")
                self._note(op, "landed", f"the compare-and-swap had moved {g.main} to {val[:12]} before the "
                                         "restart; recorded it", landed_sha=val)
                return True
            if main == exp and tip == val:
                self._note(op, "land", f"{g.main} is still {exp[:12]} and the branch is still the validated "
                                       f"{val[:12]}: landing without re-running the gate (decision T2/2)")
                return True
            self._moved(op, "main_moved" if main != exp else "branch_moved", main, tip)
            return True
        if st == S.PUSHING:
            remote = str(self.e.config.get("git.remote", "origin"))
            try:
                remote_sha = g.remote_branch_sha(task_id, remote)
            except Exception:   # noqa: BLE001 - unreachable: retry the push, which reports it
                remote_sha = ""
            if val and remote_sha == val:
                g.run("config", f"branch.{g.branch(task_id)}.workgang-pushed", val, check=False)
                self.observe(op, actor="system", commit_sha=val, data={"pushed_sha": val},
                             reason=f"{g.branch(task_id)} on {remote} is already at {val[:12]}")
                self.step(op, S.PR_OPENING, actor="system", phase="observed",
                          reason="the push had finished before the restart; opening (or finding) the pull request")
                self._note(op, "pushed", f"the push of {val[:12]} had finished; opening the pull request")
            else:
                self._note(op, "retry_push", "the push had not reached the remote; pushing again with the lease")
            return True
        if st == S.SYNCING_MAIN:
            mc = op["pr_merge_sha"]
            if mc and g.is_ancestor(mc, main):
                if exp:
                    self.e._record_commits(exp, main, task_id, "task")
                self.step(op, S.LANDED, actor="system", phase="observed", landed_sha=main, checkout_synced=1,
                          commit_sha=main, reason=f"{g.main} already contains the pull request's merge commit "
                                                  f"{mc[:12]}")
                self._note(op, "landed", f"{g.main} had been updated before the restart; recorded it",
                           landed_sha=main)
            else:
                self._note(op, "retry_sync", f"{g.main} does not contain the pull request yet; updating it again")
            return True
        return False   # pragma: no cover - terminal ops are never open

    def _drop_tag(self, op: dict[str, Any]) -> None:
        """Delete the op's rollback tag if it still marks ``expected_old`` (decision T2/3: no landing, no tag)."""
        tag, exp = op["rollback_tag"], op["expected_old"]
        if tag and exp and self.git.run("rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}",
                                        check=False).stdout.strip() == exp:
            self.git.run("tag", "-d", tag, check=False)

    def _moved(self, op: dict[str, Any], code: str, main: str, tip: str = "") -> None:
        """Nothing landed and the recorded candidate is stale: drop the tag, go to MAIN_MOVED (then rebase)."""
        self._drop_tag(op)
        what = (f"{self.git.main} moved from {op['expected_old'][:12]} to {main[:12]}" if code == "main_moved"
                else f"the branch moved from {op['validated_sha'][:12] or op['rebased_sha'][:12]} to {tip[:12]}")
        moves = int(op["main_moves"] or 0) + 1
        self.step(op, S.MAIN_MOVED, actor="system", phase="observed", main_moves=moves, commit_sha=main,
                  data={"code": code}, reason=f"{what} before the restart; nothing landed, rebasing again")
        self._note(op, code, f"{what}; nothing landed, so the candidate is rebased and validated again")

    def _index_is(self, ref: str) -> bool:
        g = self.git
        if g.current_branch() != g.main:
            return False
        idx = g.run("write-tree", check=False).stdout.strip()
        return bool(idx) and idx == g.run("rev-parse", f"{ref}^{{tree}}", check=False).stdout.strip()

    def _sync_checkout(self, old: str, new: str) -> bool:
        """After a compare-and-swap whose checkout sync may not have run: bring the index and files from ``old``'s
        tree to ``new``'s, but only if the index still holds ``old``'s tree. True if the checkout is at ``new``."""
        if self._index_is(new):
            return True
        if not self._index_is(old):
            return False
        return self.git.run("read-tree", "-m", "-u", old, new, check=False).returncode == 0

    def _landed_without_op(self, task_id: str) -> bool:
        """A task ``merging`` with no op: is its branch, with work of its own past the rollback point, on main?"""
        g = self.git
        tip = g.run("rev-parse", "--verify", "--quiet", f"refs/heads/{g.branch(task_id)}", check=False).stdout.strip()
        base = g.run("rev-parse", "--verify", "--quiet", f"refs/tags/{TAG_PREFIX}{task_id}^{{commit}}",
                     check=False).stdout.strip()
        if not tip or not base or tip == base:
            return False
        if g.worktree_exists(task_id) and g.dirty_paths(g.worktree_path(task_id)):
            return False
        return g.is_ancestor(base, tip) and g.is_ancestor(tip, g.main)

    def _has_event(self, op: dict[str, Any], type_: str) -> bool:
        return any(ev["type"] == type_ for ev in self.store.merge_op_events(op["id"]))

    async def resume(self, item: tuple[str, str]) -> None:
        """Carry on with what :meth:`reconcile` found, from the step it left the op at."""
        kind, ref = item
        op = self.store.merge_op(ref) if kind == "op" else None
        task_id = op["task_id"] if op is not None else ref
        try:
            if kind == "finish":
                await self._finish_without_op(ref)
                return
            op = self.store.merge_op(ref)
            if op is None or op["finished_at"] is not None:
                return
            if op["kind"] == "rollback":
                await self._rollback_resume(op)
                return
            if op["kind"] == "integration":
                await self.e.integrator.resume(op)
                return
            st = S(op["state"])
            t = self.store.task(task_id)
            assert t is not None
            if st in (S.QUEUED, S.PREPARING):
                await self.merge(task_id, "system", op)
            elif st in (S.REBASING, S.MAIN_MOVED):
                await self.merge(task_id, "system", op, "rebase")
            elif st == S.VALIDATING:
                await self.merge(task_id, "system", op, "validate")
            elif st == S.AWAITING_CHECKS:
                await self.merge(task_id, "system", op, "checks")
            elif st in (S.ROLLBACK_POINT_CREATED, S.LANDING):
                await self.merge(task_id, "system", op, "land")
            elif st == S.PUSHING:
                await self.merge(task_id, "system", op, "push")
            elif st == S.PR_OPENING:
                files = await asyncio.to_thread(self.git.files_between, op["expected_old"], op["validated_sha"])
                await self.open_pr(op, files)
            elif st == S.SYNCING_MAIN:
                await self.pr_merged(t, op["pr_merge_sha"] or "")
            elif st == S.LANDED:
                if op["kind"] == "pr":
                    await self._pr_finish(t, op)
                else:
                    await self._finish_landed(op)
        except Exception as ex:   # leave it for the user rather than kill the scheduler
            log.exception("resuming %s failed", ref)
            self.store.emit("warning", {"text": f"could not resume the merge after a restart: {ex}"},
                            task_id=task_id)
        finally:
            self.resuming.discard(task_id)

    async def _finish_landed(self, op: dict[str, Any], reason: str = "") -> None:
        """The finish steps of a landed op, each done once: ledger, ``merged`` event, push, status done, spec
        commit, worktree removal, then COMPLETED."""
        e, task_id = self.e, op["task_id"]
        exp, landed = op["expected_old"], op["landed_sha"]
        async with e.merge_lock:
            await asyncio.to_thread(e._record_commits, exp, landed, task_id, "task")
            if not self._has_event(op, "merged"):
                files = await asyncio.to_thread(self.git.files_between, exp, landed)
                self.store.emit("merged", {"files": files[:200], "sha": landed}, task_id=task_id, actor="git",
                                commit_sha=landed, op_id=op["id"],
                                reason=reason or f"compare-and-swap moved {self.git.main} to {landed[:12]} "
                                                 "(recorded after a restart)")
                if not op["checkout_synced"]:
                    text = (f"{self.git.main} moved to {landed[:12]}, but the primary checkout was not brought "
                            f"forward. Stash or commit your changes, then run `git read-tree -m -u {exp} {landed}` "
                            "in the primary checkout (and `git stash pop`).")
                    self.store.emit("warning", {"text": text}, task_id=task_id, op_id=op["id"])
                    self.store.add_inbox(task_id, InboxType.ERROR, {"kind": "checkout_not_synced", "reason": text})
            if e.config.get("git.push_after_merge"):
                await asyncio.to_thread(self.git.push, e.config.get("git.remote", "origin"))
                self.observe(op, reason=f"pushed {self.git.main} to the remote", data={"pushed": True})
        await e._finish(task_id, "system", reason or "the validated commit had landed on main before the restart; "
                                                     "finished on restart")
        self._complete(op)

    async def _finish_without_op(self, task_id: str) -> None:
        """A task left ``merging`` with no op whose branch is on main (0.2 and earlier): finish it once."""
        e, g = self.e, self.git
        t = self.store.task(task_id)
        if t is None or t.status != Status.MERGING:
            return
        async with e.merge_lock:
            base = g.head(f"{TAG_PREFIX}{task_id}^{{commit}}")
            tip = g.head(g.branch(task_id))
            await asyncio.to_thread(e._record_commits, base, tip, task_id, "task")
            files = await asyncio.to_thread(g.files_between, base, tip)
            self.store.emit("merged", {"files": files[:200], "sha": tip}, task_id=task_id, actor="git",
                            commit_sha=tip, reason=f"{g.branch(task_id)} was already on {g.main} after a restart")
        await e._finish(task_id, "system", "the task's work was already on main after a restart; finished on restart")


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

