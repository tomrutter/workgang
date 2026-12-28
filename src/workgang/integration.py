"""Integration candidates: gate the combined change before main moves (T19; design .workgang/reviews/T18.md).

With ``gate.integration_commands`` set, a task whose own gate passed does not land at once. Its merge op waits in
``AWAITING_INTEGRATION`` with a place in the queue (``integration_seq``). An **integration op** (a ``merge_ops`` row of
kind ``integration``, linked to its task ops through ``op_tasks``) takes the first ``integration_batch_max`` queued
tasks in a recorded order, builds a candidate from the current main in the reusable worktree
``<worktree_root>/_integration`` (cherry-picking each task's validated commits), runs the integration commands on
it and lands it with the same compare-and-swap as a single task (T2/T5). Each task then finishes through the usual,
idempotent finish steps. With ``integration_commands`` empty nothing here runs and the merge gate behaves as before.

On failure the candidate branch ``workgang/int/M<n>`` and its logs (``.workgang/evidence/integration/M<n>/``) are kept
(see :meth:`Integrator.prune`). A single-task candidate on a verified main sends the task back for repair (stage
``integration``, a fix attempt). A failing batch blames no one: it is split into single-task candidates in the same
order (``integration_on_batch_failure = "split"``) or held for a person (``"ask"``). If main itself was never
verified, a baseline run on bare main decides first; a red main pauses the queue and returns no task.

Every step follows the merge-op rule (intent, mutation, observed), so ``reconcile()`` can carry an integration op on
after a crash; the fault points are ``integration.*`` in :mod:`workgang.faults`.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import shutil
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import evidence, faults
from .sandbox import commands as confinement
from .gitops import INTEGRATION_DIR, TAG_PREFIX, LandResult
from .merge import MAX_MAIN_MOVES, OP_TRANSITIONS, OpState, _Abort, is_transient
from .models import InboxType, Status

if TYPE_CHECKING:
    from .engine import Engine

log = logging.getLogger("workgang")
S = OpState

INTEGRATION_ID = INTEGRATION_DIR     # the task_id of integration ops (one open at a time) and the worktree name
SEQ_COUNTER = "integration_seq"
VERIFIED = "integration_verified_sha"   # setting: the last main SHA whose integration checks passed
RED_MAIN = "integration_red_main"       # setting: main's SHA while a baseline run found main itself failing
INBOX_KINDS = ("integration_main_red", "integration_batch")
FINISHED = (Status.DONE, Status.REJECTED, Status.CANCELLED)
INCLUDED = ("included", "landed")


def check_id(index: int) -> str:
    return f"integration:{index}"


def command_version(cmd: str) -> str:
    """The integration check's version: sha256 of the normalised command (T13 Q6)."""
    return hashlib.sha256(" ".join(cmd.split()).encode("utf-8")).hexdigest()


def constituents(applied: list[tuple[dict[str, Any], str, str]]) -> list[dict[str, str]]:
    """Each task in a candidate, in order (T94): the commit its own gate validated, the main it was validated on,
    and the candidate commit after its changes were applied."""
    return [{"task": r["task_id"], "validated": r["validated_sha"], "onto": r["onto_sha"], "tip": tip}
            for r, _pre, tip in applied]


def _slug(cmd: str) -> str:
    return (re.sub(r"[^A-Za-z0-9]+", "-", cmd).strip("-")[:40] or "check").lower()


def _rmtree(path: Path, attempts: int = 5) -> None:
    for i in range(attempts):   # Windows: a process may still hold a file handle
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            time.sleep(0.2 * (i + 1))
    shutil.rmtree(path, ignore_errors=True)


class Integrator:
    """The integration queue and its operations, for an :class:`Engine` (``Engine.integrator``)."""

    def __init__(self, engine: Engine):
        self.e = engine
        self.lock = asyncio.Lock()        # one integration op at a time, for its whole life
        self._runner: asyncio.Task[Any] | None = None

    @property
    def store(self):
        return self.e.store

    @property
    def git(self):
        return self.e.git

    @property
    def m(self):
        return self.e.merger

    # ==== configuration ========================================================================
    def commands(self) -> list[str]:
        return [str(c) for c in (self.e.config.get("gate.integration_commands") or []) if str(c).strip()]

    def enabled(self) -> bool:
        return bool(self.commands())

    def batch_max(self) -> int:
        if self.e.land_mode() == "pr":   # T18 decision 5: single-task candidates only
            return 1
        return max(1, int(self.e.config.get("gate.integration_batch_max") or 1))

    def timeout(self) -> int:
        return int(self.e.config.get("gate.integration_timeout_s") or 3600)

    def log_dir(self, op_id: str) -> Path:
        return evidence.evidence_root(self.e.fdir) / "integration" / op_id

    # ==== the queue ============================================================================
    def open_op(self) -> dict[str, Any] | None:
        return self.store.open_merge_op(INTEGRATION_ID)

    def queue(self) -> list[dict[str, Any]]:
        """Task ops waiting for a candidate (not held), in the recorded order: by ``integration_seq``, except that a
        task that depends on another queued task goes after it."""
        ops = sorted((op for op in self.store.merge_ops(open_only=True)
                      if op["state"] == str(S.AWAITING_INTEGRATION) and not op["held"]),
                     key=lambda op: (int(op["integration_seq"] or 0), op["id"]))
        ordered: list[dict[str, Any]] = []
        pending = list(ops)
        while pending:
            ids = {op["task_id"] for op in pending}
            for i, op in enumerate(pending):
                t = self.store.task(op["task_id"])
                deps = set(t.depends_on if t else []) & (ids - {op["task_id"]})
                if not deps or i == len(pending) - 1:
                    ordered.append(pending.pop(i))
                    break
        return ordered

    def position(self, task_id: str) -> int:
        for i, op in enumerate(self.queue(), 1):
            if op["task_id"] == task_id:
                return i
        return 0

    def carried(self, task_op: dict[str, Any]) -> bool:
        """Is this task op part of the open integration op (reconciled with it, not on its own)?"""
        op = self.open_op()
        return op is not None and any(r["task_op_id"] == task_op["id"] and r["status"] in INCLUDED
                                      for r in self.store.op_tasks(op["id"]))

    def landing_with(self, task_id: str) -> bool:
        """True once the open integration op holding ``task_id`` is at or past its compare-and-swap."""
        op = self.open_op()
        if op is None or op["state"] not in (str(S.LANDING), str(S.LANDED)):
            return False
        return any(r["task_id"] == task_id and r["status"] in INCLUDED for r in self.store.op_tasks(op["id"]))

    def paused(self) -> bool:
        red = str(self.store.get_setting(RED_MAIN) or "")
        if not red:
            return False
        if red != self.git.head():   # main moved (a fix, or a rollback): try again
            self.store.set_setting(RED_MAIN, "")
            return False
        return True

    def enqueue(self, op: dict[str, Any]) -> None:
        """A task op whose gate passed joins the queue (keeping its place if it had one: a dropped or split task)."""
        seq = int(op["integration_seq"] or 0)
        if not seq:
            seq = int(self.store.next_id(SEQ_COUNTER)[len(SEQ_COUNTER):])
        ahead = [q for q in self.queue() if int(q["integration_seq"] or 0) < seq]
        pos = len(ahead) + 1
        self.m.step(op, S.AWAITING_INTEGRATION, actor="system", phase="observed", integration_seq=seq,
                    data={"code": "queued", "position": pos, "candidate": op["validated_sha"]},
                    reason=f"task gate passed on {op['validated_sha'][:12]}; waiting for integration (position {pos})")
        self.kick()

    def kick(self) -> None:
        """Start an integration run if tasks are queued and none is running (or being resumed after a restart)."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        if self.lock.locked() or (self._runner is not None and not self._runner.done()):
            return
        if self.open_op() is not None or not self.queue() or self.paused():
            return
        self._runner = self.e._track(asyncio.create_task(self.run(), name="integration"))

    def _next_batch(self) -> list[dict[str, Any]]:
        q = self.queue()
        if not q:
            return []
        if q[0]["single_only"]:
            return q[:1]
        batch = []
        for op in q:
            if op["single_only"] or len(batch) >= self.batch_max():
                break
            batch.append(op)
        return batch

    def _open(self, batch: list[dict[str, Any]]) -> dict[str, Any]:
        """Create the integration op and write its order before any git command runs."""
        tasks = [b["task_id"] for b in batch]
        with self.store.transaction():
            op = self.store.insert_merge_op(
                INTEGRATION_ID, "integration", str(S.QUEUED), actor="system", land_mode=self.e.land_mode(),
                owner=self.m.owner, base_sha=self.git.head(), data={"tasks": tasks, "batch_size": len(tasks)},
                reason=f"integration candidate for {', '.join(tasks)}")
            for pos, b in enumerate(batch):
                self.store.add_op_task(op["id"], b["task_id"], pos, status="included", task_op_id=b["id"],
                                       onto_sha=b["expected_old"] or "", validated_sha=b["validated_sha"] or "",
                                       task_patch_id="")
        return op

    def _rows(self, op: dict[str, Any], all_rows: bool = False) -> list[dict[str, Any]]:
        rows = self.store.op_tasks(op["id"])
        return rows if all_rows else [r for r in rows if r["status"] in INCLUDED]

    def _tasks_valid(self, op: dict[str, Any]) -> bool:
        for r in self._rows(op):
            top = self.store.merge_op(r["task_op_id"])
            if (top is None or top["finished_at"] is not None or top["cancel_requested"]
                    or top["state"] != str(S.AWAITING_INTEGRATION)):
                return False
        return True

    def _step(self, op: dict[str, Any], state: OpState, *, guard: bool = False, **kw: Any) -> dict[str, Any]:
        """``MergeOps.step`` for the integration op; ``guard``: every task it carries must still be waiting for it
        (a cancel or take-over of one aborts the op at this boundary; the others keep their places)."""
        with self.store.transaction():
            if guard and not self._tasks_valid(op):
                raise _Abort()
            return self.m.step(op, state, **kw)

    def _emit(self, op: dict[str, Any], code: str, reason: str, **data: Any) -> None:
        tasks = [r["task_id"] for r in self._rows(op, all_rows=True)]
        self.store.emit("merge_op", {"code": code, "kind": "integration", "tasks": tasks, "batch_size": len(tasks),
                                     **data}, task_id=INTEGRATION_ID, actor="git", op_id=op["id"],
                        commit_sha=op.get("candidate_sha") or "", reason=reason[:300])

    # ==== running =============================================================================
    async def run(self, op: dict[str, Any] | None = None, entry: str = "build") -> None:
        """Take batches off the queue until it is empty (or carry on ``op`` from ``entry`` after a restart)."""
        async with self.lock:
            while True:
                if op is None:
                    if self.paused():
                        break
                    batch = self._next_batch()
                    if not batch:
                        break
                    op = self._open(batch)
                try:
                    await self._drive(op, entry)
                except Exception as ex:   # noqa: BLE001 - one bad op must not stop the queue
                    log.exception("integration operation %s failed", op["id"])
                    self._close_fatal(op, ex)
                op, entry = None, "build"
        self.e.poke()

    def _close_fatal(self, op: dict[str, Any], ex: BaseException) -> None:
        cur = self.store.merge_op(op["id"])
        if cur is None or cur["finished_at"] is not None:
            return
        state = S.FAILED_RETRYABLE if is_transient(ex) else S.FAILED_FATAL
        if state not in OP_TRANSITIONS[S(cur["state"])]:
            return
        self._drop_tags(cur)
        self.m.step(cur, state, actor="system", phase="observed", error_class=str(state), error=str(ex)[-20_000:],
                    reason=f"integration operation stopped: {ex}"[:300])
        self.store.emit("warning", {"text": f"integration candidate {op['id']} stopped: {ex}; its tasks stay queued"},
                        task_id=INTEGRATION_ID, op_id=op["id"])

    async def _drive(self, op: dict[str, Any], entry: str) -> None:
        try:
            if entry == "finish":
                await self._finish(op)
                return
            while True:
                if entry != "land":
                    if entry == "build":
                        built = await asyncio.to_thread(self._build, op)
                        op = self.store.merge_op(op["id"]) or op
                        if not built:
                            return
                    failures = await asyncio.to_thread(self._validate, op)
                    op = self.store.merge_op(op["id"]) or op
                    if failures:
                        await self._failed(op, failures)
                        return
                async with self.e.merge_lock:
                    result = await asyncio.to_thread(self._land, op)
                op = self.store.merge_op(op["id"]) or op
                if result == "landed":
                    break
                if result == "rebuild":
                    entry = "build"
                    continue
                return   # policy stop, recorded
            await self._finish(op)
        except _Abort:
            self._abort(op)
        finally:
            self._after(op)

    def _after(self, op: dict[str, Any]) -> None:
        """Once an op ended: send tasks dropped on a cherry-pick conflict back through their own gate."""
        cur = self.store.merge_op(op["id"])
        if cur is None or cur["finished_at"] is None:
            return
        for r in self._rows(cur, all_rows=True):
            if r["status"] != "dropped":
                continue
            top = self.store.merge_op(r["task_op_id"])
            if top is None or top["finished_at"] is not None or top["state"] != str(S.AWAITING_INTEGRATION):
                continue
            top = self.m.observe(top, actor="system", single_only=1, data={"code": "dropped_conflict"},
                                 reason=f"dropped from candidate {op['id']} on a conflict; rebasing and running the "
                                        "task gate again (no fix attempt)")
            self.store.update_op_task(op["id"], r["task_id"], status="requeued")
            self.e._track(asyncio.create_task(self.m.merge(r["task_id"], "system", top, "rebase"),
                                              name=f"merge-regate-{r['task_id']}"))

    def _abort(self, op: dict[str, Any]) -> None:
        cur = self.store.merge_op(op["id"])
        if cur is None or cur["finished_at"] is not None:
            return
        self._drop_tags(cur)
        self.m.step(cur, S.ABORTED, actor="system", phase="observed", error_class=str(S.ABORTED),
                    error="a task left the candidate",
                    reason="a task in the candidate was cancelled or taken over; nothing landed, the others keep "
                           "their places in the queue")

    def _drop_tags(self, op: dict[str, Any]) -> None:
        for r in self._rows(op):
            tag = f"{TAG_PREFIX}{r['task_id']}"
            if r["pre_sha"] and self.git.run("rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}",
                                             check=False).stdout.strip() == r["pre_sha"]:
                self.git.run("tag", "-d", tag, check=False)

    # ---- build ----------------------------------------------------------------------------
    def _apply(self, op: dict[str, Any], wt: Path, base: str, rows: list[dict[str, Any]],
               ranges: list[tuple[str, str]]) -> list[tuple[dict[str, Any], str, str]]:
        """Apply each task's commits on ``base`` in order. Returns (row, pre, tip) for those that applied; a
        conflicting one is marked dropped."""
        g = self.git
        tip, out = base, []
        for r, (frm, to) in zip(rows, ranges):
            if tip == frm:   # nothing between: the task's own commits are the candidate (task gate SHA = landed SHA)
                g.run("checkout", "--force", "--detach", to, cwd=wt)
                new = to
            else:
                res = g.cherry_pick(wt, frm, to, deterministic=True)
                if not res.ok:
                    self.store.update_op_task(op["id"], r["task_id"], status="dropped")
                    self._emit(op, "task_dropped_conflict", f"{r['task_id']} conflicts with the candidate so far; "
                                                            "dropped (it goes back to its task gate)",
                               task=r["task_id"], output=res.output[-2000:])
                    continue
                new = g.out("rev-parse", "HEAD", cwd=wt)
            out.append((r, tip, new))
            tip = new
        return out

    def _build(self, op: dict[str, Any]) -> bool:
        """Build the candidate from the current main in the recorded order. False if nothing could be applied."""
        g = self.git
        main = g.head()
        rows = self._rows(op)
        op = self._step(op, S.BUILDING, guard=True, expected_old=main, onto_sha=main, candidate_sha="",
                        data={"tasks": [r["task_id"] for r in rows], "positions": [r["position"] for r in rows]},
                        reason=f"building the candidate on {g.main} at {main[:12]} from "
                               f"{', '.join(r['task_id'] for r in rows)}")
        wt = g.integration_checkout(main)
        applied = self._apply(op, wt, main, rows, [(r["onto_sha"], r["validated_sha"]) for r in rows])
        faults.point("integration.after_build")
        if not applied:
            self.m.step(op, S.FAILED_CONFLICT, actor="git", phase="observed", error_class=str(S.FAILED_CONFLICT),
                        error="every task conflicted", reason="no task of the candidate applied cleanly on main")
            return False
        for r, pre, tip in applied:
            self.store.update_op_task(op["id"], r["task_id"], pre_sha=pre, tip_sha=tip,
                                      patch_id=g.patch_id(pre, tip),
                                      task_patch_id=g.patch_id(r["onto_sha"], r["validated_sha"]))
        cand = applied[-1][2]
        branch = g.integration_branch(op["id"])
        g.run("branch", "-f", branch, cand)
        parts = constituents(applied)
        op = self.m.observe(op, candidate_sha=cand, candidate_branch=branch, commit_sha=cand,
                            data={"candidate": cand, "tasks": [r["task_id"] for r, _p, _t in applied],
                                  "constituents": parts, "tree": g.out("rev-parse", f"{cand}^{{tree}}")},
                            reason=f"candidate {cand[:12]} built on {main[:12]} ({len(applied)} task(s))")
        self._emit(op, "candidate_built", f"candidate {cand[:12]} built", candidate=cand, constituents=parts)
        return True

    # ---- validate -------------------------------------------------------------------------
    def _validate(self, op: dict[str, Any]) -> list[dict[str, Any]]:
        """Run the integration commands on the candidate. Returns the failing checks (empty: passed)."""
        cand = op["candidate_sha"]
        cmds = self.commands()
        parts = [{"task": r["task_id"], "validated": r["validated_sha"], "onto": r["onto_sha"], "tip": r["tip_sha"]}
                 for r in self._rows(op)]
        op = self._step(op, S.VALIDATING, guard=True, gate_digest=hashlib.sha256("\n".join(cmds).encode()).hexdigest()[:16],
                        data={"candidate": cand, "commands": len(cmds), "constituents": parts},
                        reason=f"running {len(cmds)} integration check(s) on {cand[:12]}")
        wt = self.git.integration_path()
        if not (wt / ".git").exists() or self.git.out("rev-parse", "HEAD", cwd=wt) != cand:
            self.git.integration_checkout(cand)
        tasks = [r["task_id"] for r in self._rows(op)]
        results = self._run_checks(op["id"], wt, cand, tasks)
        failing = [x for x in results if x["status"] != evidence.PASSED]
        self.m.observe(op, validated_sha=cand, commit_sha=cand,
                       data={"verdict": "failed" if failing else "passed",
                             "checks": {x["check_id"]: x["status"] for x in results}},
                       reason=(f"integration check(s) failed on {cand[:12]}: "
                               f"{', '.join(x['check_id'] for x in failing)}" if failing
                               else f"integration checks passed on {cand[:12]}"))
        if not failing:
            self._emit(op, "checks_passed", f"integration checks passed on {cand[:12]}", candidate=cand)
        return failing

    def _run_checks(self, op_id: str, cwd: Path, sha: str, tasks: list[str], *,
                    record: bool = True, prefix: str = "") -> list[dict[str, Any]]:
        """Run each command (stopping at the first failure) and record it as integration evidence for every task
        in the candidate: same op, same SHA, ``stage = "integration"``. A result this op already recorded for the
        same SHA (a resume after a restart), or a pass on the same SHA, is reused."""
        out: list[dict[str, Any]] = []
        # H1: the project profile, or a stricter one of a task in the candidate
        confine = confinement.for_integration(self.e.config, self.git, [self.store.task(t) for t in tasks])
        for i, cmd in enumerate(self.commands()):
            cid, ver = check_id(i), command_version(cmd)
            prior = ([evidence.reusable(self.store, t, cid, ver, sha, op_id) for t in tasks] if record else [])
            if record and tasks and all(prior):
                p0 = prior[0]
                assert p0 is not None
                out.append({"check_id": cid, "command": cmd, "status": p0["status"], "output": p0["output"],
                            "log_path": p0["log_path"]})
                if p0["status"] != evidence.PASSED:
                    break
                continue
            if faults._armed:
                faults.point("integration.gate.during", argv=cmd, cwd=str(cwd))
            r = evidence.redacted(self.store, evidence.run_command(cmd, cwd, self.timeout(), confine))
            rel = ""
            try:
                folder = self.log_dir(op_id)
                folder.mkdir(parents=True, exist_ok=True)
                path = folder / f"{prefix}{i}-{_slug(cmd)}.log"
                path.write_bytes(r.output)
                rel = path.relative_to(self.e.repo).as_posix()
            except OSError:
                rel = ""
            inline, cut = evidence._tail(r.output, evidence.INLINE_MAX, r.total_bytes)
            if record:
                for t, p in zip(tasks, prior):
                    if p is not None:
                        continue
                    task = self.store.task(t)
                    self.store.insert_evidence({
                        "task_id": t, "check_id": cid, "check_version": ver, "kind": "command", "command": cmd,
                        "required": 1, "sha": sha, "op_id": op_id, "session_id": (task.session_id if task else "") or "",
                        "status": r.status, "exit_code": r.exit_code, "started_at": r.started_at,
                        "finished_at": r.finished_at, "output": inline, "output_truncated": int(cut), "log_path": rel,
                        "log_bytes": r.total_bytes, "stage": "integration",
                    }, reason=f"integration check {cid} {r.status.replace('_', ' ')} on {sha[:12]} ({op_id})")
            out.append({"check_id": cid, "command": cmd, "status": r.status, "output": inline, "log_path": rel})
            if r.status != evidence.PASSED:
                break
        return out

    def check_inline(self, task_op: dict[str, Any], sha: str, cwd: Path) -> str:
        """Pull request mode (T18 decision 5): the integration checks on the very commit that will be pushed (main +
        the task), in the task worktree, before the push. Returns the failure report ("" if they passed)."""
        results = self._run_checks(task_op["id"], cwd, sha, [task_op["task_id"]])
        failing = [x for x in results if x["status"] != evidence.PASSED]
        if not failing:
            return ""
        return self._report(failing, f"main + your change ({sha[:12]})", "")

    # ---- verified main and the baseline run -----------------------------------------------
    def verified(self, sha: str) -> bool:
        """Main at ``sha`` counts as verified: it is the last SHA whose integration checks passed, or that plus only
        Workgang's own ``.workgang/`` record commits (the tree outside ``.workgang/`` is the same)."""
        v = str(self.store.get_setting(VERIFIED) or "")
        if not v:
            return False
        return v == sha or (self.git.is_ancestor(v, sha) and self._workgang_only(v, sha))

    def _workgang_only(self, old: str, new: str) -> bool:
        files = self.git.files_between(old, new)
        return all(f.startswith(".workgang/") for f in files)

    def _baseline(self, op: dict[str, Any]) -> list[dict[str, Any]]:
        main = op["expected_old"]
        self.git.integration_checkout(main)
        results = self._run_checks(op["id"], self.git.integration_path(), main, [], record=False, prefix="baseline-")
        failing = [x for x in results if x["status"] != evidence.PASSED]
        self._emit(op, "baseline_run", f"baseline run of the integration checks on {self.git.main} at {main[:12]}: "
                                       + ("failed" if failing else "passed"), main=main, passed=not failing,
                   checks={x["check_id"]: x["status"] for x in results})
        if not failing:
            self.store.set_setting(VERIFIED, main)
        return failing

    # ---- failure ---------------------------------------------------------------------------
    def _report(self, failing: list[dict[str, Any]], what: str, op_id: str) -> str:
        lines = [f"Workgang's integration checks failed on {what}."]
        if op_id:
            lines.append(f"Candidate branch: {self.git.integration_branch(op_id)} (inspect it with "
                         f"`git switch --detach {self.git.integration_branch(op_id)}` in a scratch worktree).")
        for x in failing:
            lines.append(f"\n$ {x['command']}  [{x['status'].replace('_', ' ')}]"
                         + (f"  (full log: {x['log_path']})" if x.get("log_path") else ""))
            lines.append(str(x.get("output") or "")[-3000:])
        return "\n".join(lines)

    async def _failed(self, op: dict[str, Any], failing: list[dict[str, Any]]) -> None:
        rows = self._rows(op)
        tasks = [r["task_id"] for r in rows]
        ids = [x["check_id"] for x in failing]
        main = op["expected_old"]
        info = {"failing": ids, "branch": op["candidate_branch"],
                "log_dir": self.log_dir(op["id"]).relative_to(self.e.repo).as_posix()}
        if len(rows) == 1 and not self.verified(main):
            red = await asyncio.to_thread(self._baseline, op)
            if red:
                self._main_red(op, red, info)
                return
        self._write_candidate_json(op, failing)
        if len(rows) == 1:
            r = rows[0]
            top = self.store.merge_op(r["task_op_id"])
            text = self._report(failing, f"candidate {op['id']} ({self.git.main} {main[:12]} + your change)", op["id"])
            parent = (top or {}).get("parent_op") or ""
            if parent:
                text += self._batch_note(parent, r["task_id"])
            blame = {"task": r["task_id"], "basis": "alone", "main": main,
                     "evidence": f"{r['task_id']} failed the integration checks on its own, on a verified "
                                 f"{self.git.main} at {main[:12]}" + (f" (split out of batch {parent})" if parent else "")}
            text += f"\n\nWhy this task: {blame['evidence']}."
            text += ("\n\nFix the failures on top of the current main (rebase onto it first), commit, and call "
                     "complete_task again.")
            with self.store.transaction():
                self.m.step(op, S.FAILED_CHECKS, phase="observed", error_class=str(S.FAILED_CHECKS),
                            error=text[-20_000:], reason=f"integration checks failed: {', '.join(ids)}")
                self.store.update_op_task(op["id"], r["task_id"], status="failed")
                if top is not None and top["finished_at"] is None:
                    self.m.step(top, S.FAILED_CHECKS, phase="observed", error_class=str(S.FAILED_CHECKS),
                                error=text[-20_000:], reason=f"integration candidate {op['id']} failed")
                self.store.emit("gate_failed", {"stage": "integration", "output": text[-8000:]},
                                task_id=r["task_id"], op_id=op["id"])
                self.e._gate_failed_now(r["task_id"], "integration", text,
                                        extra={"checks": ids, "branch": op["candidate_branch"]})
            self._emit(op, "integration_failed", f"integration checks failed on candidate {op['id']}; "
                                                 f"{r['task_id']} goes back for repair", outcome="returned",
                       blame=blame, **info)
            self._notify(op, tasks, ids, f"{r['task_id']} goes back for repair")
            return
        ask = str(self.e.config.get("gate.integration_on_batch_failure") or "split") == "ask"
        text = self._report(failing, f"candidate {op['id']} ({self.git.main} {main[:12]} + {', '.join(tasks)})",
                            op["id"])
        with self.store.transaction():
            self.m.step(op, S.FAILED_CHECKS, phase="observed", error_class=str(S.FAILED_CHECKS), error=text[-20_000:],
                        reason=f"integration checks failed on a batch of {len(rows)}: {', '.join(ids)}")
            for r in rows:
                top = self.store.merge_op(r["task_op_id"])
                if top is not None and top["finished_at"] is None:
                    self.m.observe(top, actor="system", parent_op=op["id"], single_only=0 if ask else 1,
                                   held=1 if ask else 0, data={"code": "batch_held" if ask else "batch_split"},
                                   reason=(f"batch {op['id']} failed; held until you decide" if ask else
                                           f"batch {op['id']} failed; retried alone, in the same order (no blame)"))
                self.store.update_op_task(op["id"], r["task_id"], status="requeued")
            if ask:
                self.store.add_inbox(tasks[0], InboxType.ERROR, {
                    "kind": "integration_batch", "op_id": op["id"], "tasks": tasks, **info, "blame": None,
                    "options": ["split", "return", "retry"],
                    "reason": (f"The integration checks failed on candidate {op['id']} ({', '.join(tasks)}). No task "
                               "is blamed: a failing batch doesn't say which change caused it. The candidate branch "
                               f"{info['branch']} and its logs ({info['log_dir']}) are kept. Choose: "
                               "split (try each task alone, in order), return chosen tasks for repair "
                               '({"action": "return", "tasks": [...]}) or retry the same batch.\n\n' + text)[:8000]})
        self._emit(op, "batch_split" if not ask else "integration_failed",
                   f"integration checks failed on batch {op['id']}; " + ("held for a decision" if ask else
                                                                         "split into single-task candidates"),
                   outcome="held" if ask else "split", blame=None, **info)
        if not ask:
            self._emit(op, "integration_failed", f"integration checks failed on batch {op['id']}", outcome="split",
                       blame=None, **info)
        self._notify(op, tasks, ids, "held for your decision" if ask else "split; each task is retried alone")

    def _batch_note(self, parent: str, task_id: str) -> str:
        others = [r["task_id"] for r in self.store.op_tasks(parent) if r["task_id"] != task_id]
        landed = []
        for t in others:
            ops = [o for o in self.store.merge_ops(t) if o["kind"] == "merge"]
            if ops and ops[-1]["landed_sha"]:
                landed.append(t)
        note = f"\n\nFirst seen in batch {parent}" + (f" with {', '.join(others)}" if others else "") + "."
        if landed:
            note += (f" {', '.join(landed)} landed before this run, so this may be an interaction: the fix has to work "
                     "on top of it.")
        return note

    def _main_red(self, op: dict[str, Any], red: list[dict[str, Any]], info: dict[str, Any]) -> None:
        main = op["expected_old"]
        rows = self._rows(op)
        text = self._report(red, f"{self.git.main} itself at {main[:12]} (a baseline run without any task)", "")
        with self.store.transaction():
            self.m.step(op, S.FAILED_CHECKS, phase="observed", error_class=str(S.FAILED_CHECKS), error=text[-20_000:],
                        reason=f"{self.git.main} fails its own integration checks; no task is blamed, the queue pauses")
            for r in rows:
                self.store.update_op_task(op["id"], r["task_id"], status="requeued")
            self.store.set_setting(RED_MAIN, main)
            self.store.add_inbox(rows[0]["task_id"], InboxType.ERROR, {
                "kind": "integration_main_red", "op_id": op["id"], "main": main, **info,
                "reason": (f"{self.git.main} fails its integration checks (baseline run on {main[:12]}), so the "
                           "integration queue is paused and no task was returned. Fix main, then answer this item "
                           "(or move main) to resume.\n\n" + text)[:8000]})
        self._emit(op, "integration_failed", f"{self.git.main} fails its integration checks; queue paused",
                   outcome="main_red", main=main, blame=None, **info)
        self._notify(op, [r["task_id"] for r in rows], [x["check_id"] for x in red],
                     f"{self.git.main} itself fails; the queue is paused")

    def _write_candidate_json(self, op: dict[str, Any], failing: list[dict[str, Any]]) -> None:
        try:
            folder = self.log_dir(op["id"])
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "candidate.json").write_text(json.dumps({
                "op_id": op["id"], "main": op["expected_old"], "candidate": op["candidate_sha"],
                "branch": op["candidate_branch"], "tasks": self.store.op_tasks(op["id"]),
                "failing": [{k: x.get(k) for k in ("check_id", "command", "status", "log_path")} for x in failing],
            }, indent=2), encoding="utf-8", newline="\n")
        except OSError:
            pass

    def _notify(self, op: dict[str, Any], tasks: list[str], ids: list[str], outcome: str) -> None:
        n = self.e.notifier
        on = set(self.e.config.get("notify.on") or [])
        if not tasks or not n.enabled() or not ({"integration_failed", "error"} & on):
            return
        n.notify("integration_failed", tasks[0], {"op_id": op["id"], "tasks": tasks, "failing": ids},
                 head=f"Integration candidate {op['id']} failed ({', '.join(tasks)})",
                 detail=f"failing: {', '.join(ids)}; {outcome}"[:400])

    # ---- landing ---------------------------------------------------------------------------
    def _land(self, op: dict[str, Any]) -> str:
        """Under ``merge_lock``: the rollback tags and the compare-and-swap of main to the candidate. Returns
        ``landed``, ``rebuild`` (main moved: build again and re-run the checks) or ``stopped``."""
        g = self.git
        if g.current_branch() != g.main:
            return self._policy(op, f"the primary checkout is not on {g.main}")
        moved = g.refs_moved(op["candidate_sha"])   # H2: refs moved without Workgang while a session ran sandboxed
        if moved and S(op["state"]) != S.LANDING:
            return self._policy(op, g.refs_moved_text(moved), "refs_moved")
        st = S(op["state"])
        if st not in (S.ROLLBACK_POINT_CREATED, S.LANDING):
            main = g.head()
            if main != op["expected_old"]:
                if self._workgang_only(op["expected_old"], main) and self._absorb(op, main):
                    op = self.store.merge_op(op["id"]) or op
                else:
                    return self._moved(op, main)
        rows = self._rows(op)
        if st != S.LANDING:
            if st != S.ROLLBACK_POINT_CREATED:
                op = self._step(op, S.ROLLBACK_POINT_CREATED, guard=True,
                                rollback_tag=",".join(f"{TAG_PREFIX}{r['task_id']}" for r in rows),
                                reason=f"tagging {len(rows)} rollback point(s) before the compare-and-swap")
            for r in rows:
                g.run("tag", "-f", f"{TAG_PREFIX}{r['task_id']}", r["pre_sha"])
            faults.point("integration.after_tags")
            op = self.m.observe(op, data={"tags": {r["task_id"]: r["pre_sha"] for r in rows}},
                                reason="rollback points created")
            op = self._step(op, S.LANDING, guard=True, data={"candidate": op["candidate_sha"]},
                            reason=f"compare-and-swap of {g.main} from {op['expected_old'][:12]} to "
                                   f"{op['candidate_sha'][:12]}")
        else:
            for r in rows:
                g.run("tag", "-f", f"{TAG_PREFIX}{r['task_id']}", r["pre_sha"])
        res: LandResult = g.advance_main(op["candidate_sha"], op["expected_old"],
                                         f"workgang: land integration candidate {op['id']}",
                                         after_cas=lambda: faults.point("integration.after_cas"))
        if not res.ok:
            self._drop_tags(op)
            if res.stage == "main_moved":
                return self._moved(op, g.head())
            return self._policy(op, res.output, res.stage)
        self.record_landed(op, res.checkout_synced)
        return "landed"

    def _absorb(self, op: dict[str, Any], main: str) -> bool:
        """Main gained only ``.workgang/`` commits since the build: re-apply the candidate on top without running the
        checks again (the tree outside ``.workgang/`` is the one that passed)."""
        g = self.git
        rows = self._rows(op)
        wt = g.integration_checkout(main)
        applied = self._apply(op, wt, main, rows, [(r["pre_sha"], r["tip_sha"]) for r in rows])
        if len(applied) != len(rows):
            for r in rows:   # a conflict here means the move was not harmless after all: rebuild everything
                self.store.update_op_task(op["id"], r["task_id"], status="included")
            return False
        for r, pre, tip in applied:
            self.store.update_op_task(op["id"], r["task_id"], pre_sha=pre, tip_sha=tip, patch_id=g.patch_id(pre, tip))
        cand = applied[-1][2]
        g.run("branch", "-f", op["candidate_branch"] or g.integration_branch(op["id"]), cand)
        self.m.observe(op, expected_old=main, candidate_sha=cand, validated_sha=cand, commit_sha=cand,
                       data={"code": "absorbed", "candidate": cand},
                       reason=f"{g.main} gained only .workgang/ commits ({op['expected_old'][:12]} -> {main[:12]}); "
                              f"candidate re-applied as {cand[:12]} without re-running the checks")
        return True

    def _moved(self, op: dict[str, Any], main: str) -> str:
        moves = int(op["main_moves"] or 0) + 1
        if moves > MAX_MAIN_MOVES:
            return self._policy(op, f"{self.git.main} moved {moves} times in a row while the integration candidate "
                                    "was checked; nothing landed. The tasks stay queued.", "main_moved", keep=True)
        self._emit(op, "main_moved", f"{self.git.main} moved to {main[:12]} during integration; rebuilding",
                   main=main, revalidation=moves)
        self.m.step(op, S.MAIN_MOVED, phase="observed", main_moves=moves, commit_sha=main, data={"code": "main_moved"},
                    reason=f"{self.git.main} moved from {op['expected_old'][:12]} to {main[:12]}; rebuilding the "
                           f"candidate ({moves} of {MAX_MAIN_MOVES})")
        return "rebuild"

    def _policy(self, op: dict[str, Any], text: str, stage: str = "merge", keep: bool = False) -> str:
        """Nothing can land (checkout off main or with clashing edits): as in T2, each task goes to error with an
        inbox item (or, ``keep``, stays queued)."""
        rows = self._rows(op)
        with self.store.transaction():
            self.m.step(op, S.FAILED_POLICY, phase="observed", error_class=str(S.FAILED_POLICY), error=text[-20_000:],
                        reason=f"integration candidate cannot land: {text}"[:300])
            for r in rows:
                if keep:
                    continue
                top = self.store.merge_op(r["task_op_id"])
                if top is not None and top["finished_at"] is None:
                    self.m.step(top, S.FAILED_POLICY, phase="observed", error_class=str(S.FAILED_POLICY),
                                error=text[-20_000:], reason=f"integration candidate {op['id']} cannot land")
                extra: dict[str, Any] = {"kind": stage}
                if stage == "checkout":
                    extra["files"] = [ln[2:].strip() for ln in text.splitlines() if ln.startswith("- ")]
                self.e._fail(r["task_id"], f"cannot land: {text}", extra=extra, actor="git")
        return "stopped"

    def record_landed(self, op: dict[str, Any], synced: bool) -> None:
        """The compare-and-swap moved main to the candidate: record it on the integration op and, in order, on each
        task op (LANDED, with its own rollback point and tip), and write the ledger. Safe to repeat."""
        g = self.git
        cand = op["candidate_sha"]
        cur = self.store.merge_op(op["id"]) or op
        if cur["state"] != str(S.LANDED):
            if cur["state"] == str(S.ROLLBACK_POINT_CREATED):
                cur = self.m.step(cur, S.LANDING, actor="system", phase="observed",
                                  reason=f"{g.main} is already at the candidate {cand[:12]}")
            cur = self.m.step(cur, S.LANDED, phase="observed", landed_sha=cand, checkout_synced=int(synced),
                              commit_sha=cand, reason=f"{g.main} moved from {op['expected_old'][:12]} to {cand[:12]}"
                                                      + ("" if synced else "; the primary checkout was not synced"))
            self._emit(cur, "landed", f"candidate {cand[:12]} landed on {g.main}", candidate=cand)
        self._mark_tasks_landed(cur)

    def _mark_tasks_landed(self, op: dict[str, Any]) -> None:
        for r in self._rows(op):
            top = self.store.merge_op(r["task_op_id"])
            if top is None or top["state"] != str(S.AWAITING_INTEGRATION):
                continue
            with self.store.transaction():
                self.m.step(top, S.LANDED, phase="observed", expected_old=r["pre_sha"], landed_sha=r["tip_sha"],
                            rollback_tag=f"{TAG_PREFIX}{r['task_id']}", checkout_synced=int(op["checkout_synced"] or 0),
                            commit_sha=r["tip_sha"],
                            data={"integration_op": op["id"], "patch_id": r["patch_id"],
                                  "task_patch_id": r["task_patch_id"],
                                  "evidence_applies": bool(r["patch_id"]) and r["patch_id"] == r["task_patch_id"]},
                            reason=f"landed in integration candidate {op['id']} as {r['tip_sha'][:12]} (task gate passed "
                                   f"on {r['validated_sha'][:12]})")
                self.store.update_op_task(op["id"], r["task_id"], status="landed")
            self.e._record_commits(r["pre_sha"], r["tip_sha"], r["task_id"], "task")

    async def _finish(self, op: dict[str, Any]) -> None:
        """Each landed task's finish steps, in order (each idempotent), then the op is COMPLETED."""
        for r in self._rows(op):
            top = self.store.merge_op(r["task_op_id"])
            if top is None or top["finished_at"] is not None or top["state"] != str(S.LANDED):
                continue
            await self.m._finish_landed(top, reason=f"integration candidate {op['id']} landed on {self.git.main} "
                                                    f"({r['tip_sha'][:12]})")
            faults.point("integration.after_task_finish")
        cur = self.store.merge_op(op["id"])
        if cur is not None and cur["finished_at"] is None:
            self.store.set_setting(VERIFIED, cur["candidate_sha"])
            self.m.step(cur, S.COMPLETED, actor="system", phase="observed", finish_sha=self.git.head(),
                        commit_sha=cur["candidate_sha"], reason="candidate landed and every task finished")
        if cur is not None and cur["candidate_branch"]:
            self.git.run("branch", "-D", cur["candidate_branch"], check=False)
        try:
            await asyncio.to_thread(self.prune)
        except Exception:   # noqa: BLE001 - cleanup must never break a landing
            log.exception("pruning integration candidates failed")

    # ==== human decisions =====================================================================
    async def respond(self, item: Any, response: dict[str, Any], actor: str = "user") -> None:
        kind = item.payload.get("kind")
        self.store.resolve_inbox(item.id, response)
        if kind == "integration_main_red":
            self.store.set_setting(RED_MAIN, "")
        elif kind == "integration_batch":
            action = str(response.get("action") or "split")
            op_id = str(item.payload.get("op_id") or "")
            chosen = {str(x) for x in (response.get("tasks") or [])}
            fails = self.store.merge_op(op_id)
            for r in self.store.op_tasks(op_id):
                top = self.store.open_merge_op(r["task_id"])
                if top is None or top["state"] != str(S.AWAITING_INTEGRATION):
                    continue
                if action == "return" and r["task_id"] in chosen:
                    text = (f"A person returned this task after the integration candidate {op_id} failed.\n\n"
                            + str((fails or {}).get("error") or "")[-6000:])
                    with self.store.transaction():
                        self.m.step(top, S.FAILED_CHECKS, actor="user", phase="observed",
                                    error_class=str(S.FAILED_CHECKS), error=text[-20_000:],
                                    reason=f"returned for repair after integration candidate {op_id} failed")
                        self.e._gate_failed_now(r["task_id"], "integration", text)
                    continue
                self.m.observe(top, actor="user", held=0, single_only=0 if action == "retry" else 1,
                               data={"code": f"batch_{action}"},
                               reason=f"released after batch {op_id}: {action}")
        self.kick()

    # ==== restart =============================================================================
    def reconcile(self, op: dict[str, Any]) -> bool:
        """Design T18 section 9: compare an open integration op with the repository. True: :meth:`resume` it."""
        g, m = self.git, self.m
        st = S(op["state"])
        if st == S.LANDED:
            self._mark_tasks_landed(op)
            m._note(op, "finish", "the candidate had landed before the restart; finishing its tasks in order")
            return True
        if st in (S.ROLLBACK_POINT_CREATED, S.LANDING):
            cand, exp = op["candidate_sha"], op["expected_old"]
            main = g.head()
            if cand and (main == cand or (st == S.LANDING and g.is_ancestor(cand, main))):
                synced = m._sync_checkout(exp, cand) if main == cand else m._index_is(main)
                self.record_landed(op, synced)
                m._note(op, "landed", f"the compare-and-swap had moved {g.main} to the candidate {cand[:12]} before "
                                      "the restart; recorded it for every task", landed_sha=cand)
                return True
            if main == exp and cand and g.ref_exists(f"{cand}^{{commit}}") and self._tasks_valid(op):
                m._note(op, "land", f"{g.main} is still {exp[:12]}: landing the checked candidate {cand[:12]} "
                                    "without re-running the checks")
                return True
        if not self._tasks_valid(op):
            self._abort(op)
            m._note(op, "task_left", "a task of the candidate is no longer waiting for it; the operation is closed "
                                     "and the others keep their places in the queue")
            return False
        if st in (S.ROLLBACK_POINT_CREATED, S.LANDING):
            self._drop_tags(op)
            self.m.step(op, S.MAIN_MOVED, actor="system", phase="observed", main_moves=int(op["main_moves"] or 0) + 1,
                        commit_sha=g.head(), data={"code": "main_moved"},
                        reason="main moved before the restart; nothing landed, rebuilding the candidate")
            m._note(op, "main_moved", f"{g.main} moved; nothing landed, so the candidate is rebuilt and checked again")
            return True
        if st == S.VALIDATING and self._candidate_intact(op):
            m._note(op, "revalidate", "the integration checks' verdict was not recorded; running them again on the "
                                      "same candidate")
            return True
        m._note(op, "rebuild", f"resuming at {st}: the candidate is rebuilt from {g.main} in the recorded order")
        return True

    def _candidate_intact(self, op: dict[str, Any]) -> bool:
        wt = self.git.integration_path()
        cand = op["candidate_sha"]
        return bool(cand) and (wt / ".git").exists() and self.git.head() == op["expected_old"] and \
            self.git.run("rev-parse", "HEAD", cwd=wt, check=False).stdout.strip() == cand

    async def resume(self, op: dict[str, Any]) -> None:
        st = S(op["state"])
        if st == S.LANDED:
            entry = "finish"
        elif st in (S.ROLLBACK_POINT_CREATED, S.LANDING):
            entry = "land"
        elif st == S.VALIDATING and self._candidate_intact(op):
            entry = "validate"
        else:
            entry = "build"
        await self.run(op, entry)

    # ==== retention (T18 section 7) ===========================================================
    def prune(self, all_: bool = False) -> list[str]:
        """Delete failed candidates' branches and logs older than ``integration_keep_days``, keeping the newest
        ``integration_keep_failed`` and any whose tasks are not all finished; and passing candidates' logs past the
        age limit. ``all_`` ignores the age, count and unfinished-task rules. Never touches an open op."""
        g = self.git
        cfg_days = self.e.config.get("gate.integration_keep_days")
        cfg_n = self.e.config.get("gate.integration_keep_failed")
        days = float(14 if cfg_days is None else cfg_days)
        keep_n = int(10 if cfg_n is None else cfg_n)
        now = time.time()
        ops = [o for o in self.store.merge_ops(INTEGRATION_ID) if o["kind"] == "integration" and o["finished_at"]]
        failed = sorted((o for o in ops if o["state"] != str(S.COMPLETED)), key=lambda o: o["created_at"],
                        reverse=True)
        done = [o for o in ops if o["state"] == str(S.COMPLETED)]
        pruned: list[str] = []
        for idx, o in enumerate(failed):
            branch = o["candidate_branch"] or g.integration_branch(o["id"])
            folder = self.log_dir(o["id"])
            if not (g.ref_exists(f"refs/heads/{branch}") or folder.exists()):
                continue
            if not all_:
                if idx < keep_n or now - float(o["finished_at"]) < days * 86400:
                    continue
                unfinished = [r["task_id"] for r in self.store.op_tasks(o["id"])
                              if (t := self.store.task(r["task_id"])) is not None and t.status not in FINISHED]
                if unfinished:
                    continue
            g.run("branch", "-D", branch, check=False)
            faults.point("integration.cleanup.during")
            _rmtree(folder)
            pruned.append(o["id"])
            self.store.emit("reconcile", {"code": "candidate_pruned", "state": o["state"], "branch": branch},
                            task_id=INTEGRATION_ID, actor="system", op_id=o["id"],
                            reason=f"pruned failed integration candidate {o['id']} (branch and logs)")
        for o in done:
            folder = self.log_dir(o["id"])
            if folder.exists() and (all_ or now - float(o["finished_at"]) >= days * 86400):
                _rmtree(folder)
                pruned.append(o["id"])
        return pruned
