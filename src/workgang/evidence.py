"""Acceptance-check evidence (T15; decision T13).

Only the merge gate's run of a ``command`` check, after the rebase and on the candidate SHA, is evidence. Each run is
stored as an immutable row (``Store.insert_evidence``; triggers refuse updates and deletes) carrying the check id and
version (``specs.check_version``), the command, start and finish times, exit status, the last 20 KB of output
inline, the full log (capped at 1 MB) in the gitignored ``.workgang/evidence/`` folder, the tested commit SHA, the
op and session ids and the ``required`` flag.

Evidence is valid only for its SHA and its check version: a new or amended commit on the branch, or an edited
check, makes earlier rows stale (:func:`status`). The gate's re-run on the same candidate (a retry, or T7's resume
of VALIDATING after a restart) is idempotent: a passed row for (task, check, version, SHA) is reused, and so is a
failed one recorded by the same op. A failure from an earlier op is run again (it may have been flaky) and gets a
row of its own.

Output is redacted before it is kept (T126, finding M5): the log file, the inline tail and the row's command go
through the store's secret redactor (:func:`redacted`, ``Store.insert_evidence``), so a check that prints the
environment or a ``.env`` file leaves no key in ``state.db``, the UI or ``.workgang/evidence/``.

Enforcement (T16): a ``required`` command check that is not passing on the candidate sends the task back for a fix
(:func:`blocking`); a ``required`` human check without a person's verdict holds the merge in ``AWAITING_CHECKS``.
Human verdicts and waivers are evidence rows too (``kind`` human, or ``status`` waived), written with actor ``user``.
Unlike command runs they are bound to the check's version, not to a commit: they survive rebases (decision T13).
A human ``failed`` verdict sends the task back for a fix and the check is asked again on the next candidate.
``review`` checks are advisory and never block.
"""
from __future__ import annotations

import re
import subprocess
import tempfile
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from . import procs, redact
from .models import check_version

INLINE_MAX = 20_000        # bytes of output kept in the row (the tail)
LOG_MAX = 1_000_000        # bytes of output kept in the log file (the tail)
EVIDENCE_DIR = "evidence"  # under .workgang/
PASSED, FAILED, TIMED_OUT, ERROR = "passed", "failed", "timed_out", "error"
WAIVED = "waived"          # a person waived the check (T16): bound to (task, check id, version)
_TRUNC = "[... {n} earlier bytes not kept ...]\n"


def evidence_root(workgang_dir: Path) -> Path:
    """``.workgang/evidence/``, created with its own ``.gitignore`` (``*``), so the logs stay out of git even in a
    project whose root ``.gitignore`` predates the ``.workgang/evidence/`` line."""
    root = workgang_dir / EVIDENCE_DIR
    root.mkdir(parents=True, exist_ok=True)
    gi = root / ".gitignore"
    if not gi.exists():
        gi.write_text("# Workgang evidence logs (runtime state, never committed)\n*\n", encoding="utf-8",
                      newline="\n")
    return root


@dataclass
class CheckRun:
    status: str
    exit_code: int | None
    started_at: float
    finished_at: float
    output: bytes          # at most LOG_MAX bytes, the tail
    total_bytes: int       # how much the command printed


def run_command(command: str, cwd: Path, timeout_s: int, confine: Any = None) -> CheckRun:
    """Run one check command in ``cwd`` through the platform shell (``cmd`` on Windows, ``sh`` elsewhere), with
    stdout and stderr interleaved into a temporary file so a chatty command cannot fill memory. ``confine``
    (``sandbox.commands.Confinement``) runs it under the task's security profile (H1); a sandboxed command that
    can't start is an ``error``, never a pass."""
    started = time.time()
    with tempfile.TemporaryFile() as out:
        try:
            kw: dict[str, Any] = dict(stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                      timeout=timeout_s)   # a timeout stops the whole group (T77)
            if confine is not None:
                p = confine.run(command, cwd=cwd, **kw)
            else:
                p = procs.run(command, cwd=str(cwd), shell=True, **kw)
            status, code = (PASSED if p.returncode == 0 else FAILED), p.returncode
            note = b""
        except subprocess.TimeoutExpired:
            status, code, note = TIMED_OUT, None, f"\n[timed out after {timeout_s}s]\n".encode()
        except OSError as ex:
            status, code, note = ERROR, None, f"\n[could not run the command: {ex}]\n".encode()
        finished = time.time()
        total = out.tell()
        out.seek(max(0, total - LOG_MAX))
        data = out.read()
    return CheckRun(status, code, started, finished, data + note, total + len(note))


def redact_text(store: Any, text: str) -> str:
    """``text`` with secrets replaced by the store's redactor (the engine's, with its config's secrets), or by the
    process-wide default when the store has none. Never raises: a redactor bug falls back to the default."""
    fn = getattr(store, "redactor", None)
    try:
        out = fn(text) if callable(fn) else redact.redact_secrets(text)
        return out if isinstance(out, str) else text
    except Exception:  # noqa: BLE001 - redaction is best effort, but the default redactor is tried first
        return redact.redact_secrets(text)


def redacted(store: Any, run: CheckRun) -> CheckRun:
    """``run`` with its output redacted (T126). Bytes that aren't UTF-8 survive unchanged (surrogate escapes)."""
    text = run.output.decode("utf-8", errors="surrogateescape")
    clean = redact_text(store, text)
    if clean == text:
        return run
    return replace(run, output=clean.encode("utf-8", errors="surrogateescape"))


def _tail(data: bytes, limit: int, total: int) -> tuple[str, bool]:
    cut = total > limit or len(data) > limit
    text = data[-limit:].decode("utf-8", errors="replace")
    return ((_TRUNC.format(n=total - min(limit, len(data))) + text) if cut else text), cut


def _log_name(sha: str, check_id: str, op_id: str) -> str:
    safe_op = re.sub(r"[^A-Za-z0-9_-]", "_", op_id or "none")
    return f"{sha}-{check_id}-{safe_op}.log"


def reusable(store: Any, task_id: str, check_id: str, version: str, sha: str, op_id: str) -> dict[str, Any] | None:
    """An existing row this gate run may reuse instead of running the check again (see the module docstring)."""
    for row in reversed(store.evidence(task_id, check_id=check_id, check_version=version, sha=sha)):
        if row["status"] == PASSED or row["op_id"] == op_id:
            return row
    return None


def run_checks(store: Any, workgang_dir: Path, task: Any, cwd: Path, sha: str, *, op_id: str,
               timeout_s: int, confine: Any = None) -> list[dict[str, Any]]:
    """Run the task's ``command`` checks on candidate ``sha`` (checked out in ``cwd``) and store the evidence.
    Returns one row per command check, in the order of ``task.acceptance``: new rows, or reused ones. ``confine``:
    see :func:`run_command`."""
    rows: list[dict[str, Any]] = []
    for check in task.acceptance or []:
        if check.get("kind") != "command":
            continue
        version = check_version(check)
        prior = reusable(store, task.id, check["id"], version, sha, op_id)
        if prior is not None:
            rows.append(prior)
            continue
        r = redacted(store, run_command(check["command"], cwd, timeout_s, confine))
        rel = ""
        try:
            folder = evidence_root(workgang_dir) / task.id
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / _log_name(sha, check["id"], op_id)
            head = _TRUNC.format(n=r.total_bytes - len(r.output)).encode() if r.total_bytes > len(r.output) else b""
            path.write_bytes(head + r.output)
            rel = path.relative_to(workgang_dir.parent).as_posix()
        except OSError:   # a log we cannot write must not lose the result; the tail is still inline
            rel = ""
        inline, cut = _tail(r.output, INLINE_MAX, r.total_bytes)
        rows.append(store.insert_evidence({
            "task_id": task.id, "check_id": check["id"], "check_version": version, "kind": "command",
            "command": check["command"], "required": int(bool(check.get("required", True))), "sha": sha,
            "op_id": op_id, "session_id": task.session_id or "", "status": r.status, "exit_code": r.exit_code,
            "started_at": r.started_at, "finished_at": r.finished_at, "output": inline,
            "output_truncated": int(cut), "log_path": rel, "log_bytes": r.total_bytes,
        }, reason=f"acceptance check {check['id']} {r.status.replace('_', ' ')} on {sha[:12]}"))
    return rows


def status(store: Any, task: Any, head: str) -> list[dict[str, Any]]:
    """Each acceptance check of ``task`` with its current evidence for commit ``head``.

    ``state`` is ``passed``, ``failed``, ``timed_out`` or ``error`` (for a command check: the latest run on ``head``
    at the check's current version; for a human check: the latest verdict at the current version, any commit),
    ``waived`` (a person waived this version of the check and it is not passing otherwise), ``stale`` (evidence
    exists, but only for another commit or an older version of the check) or ``none``."""
    out = []
    for check in task.acceptance or []:
        version = check_version(check)
        rows = store.evidence(task.id, check_id=check["id"])
        mine = [r for r in rows if r["check_version"] == version]
        waiver = next((r for r in reversed(mine) if r["status"] == WAIVED), None)
        if check["kind"] == "command":
            current = [r for r in mine if r["status"] != WAIVED and r["sha"] == head] if head else []
        else:   # a person's verdict speaks for the check's version, whatever the commit (T16)
            current = [r for r in mine if r["status"] != WAIVED]
        latest = current[-1] if current else None
        if latest is not None and (latest["status"] == PASSED or waiver is None):
            state = latest["status"]
        elif waiver is not None:
            state = WAIVED
        else:
            state = "stale" if rows else "none"
        out.append({"id": check["id"], "kind": check["kind"], "required": check["required"],
                    "description": check.get("description", ""),
                    "version": version, "state": state, "evidence_id": latest["id"] if latest else None,
                    "waiver_id": waiver["id"] if waiver else None,
                    "stale_ids": [r["id"] for r in rows if r is not latest and r not in current and r is not waiver]})
    return out


def blocking(states: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """What stops the merge (T16): ``failed`` = required command checks not passing (and not waived) on the
    candidate; ``pending`` = required human checks without a person's pass (or a waiver). Review checks and checks
    with ``required: false`` never block."""
    ok = (PASSED, WAIVED)
    failed = [s for s in states if s["required"] and s["kind"] == "command" and s["state"] not in ok]
    pending = [s for s in states if s["required"] and s["kind"] == "human" and s["state"] not in ok]
    return failed, pending


def failure_text(store: Any, task: Any, failed: list[dict[str, Any]], sha: str) -> str:
    """The message a session gets when required command checks fail on the candidate: each check, how it ended
    and the tail of its output."""
    by_id = {c["id"]: c for c in task.acceptance or []}
    parts = [f"Required acceptance check(s) not passing on {sha[:12]}: {', '.join(s['id'] for s in failed)}."]
    for s in failed:
        row = next((r for r in store.evidence(task.id) if r["id"] == s["evidence_id"]), None)
        how = s["state"].replace("_", " ")
        if row is not None and row["exit_code"] is not None:
            how += f", exit {row['exit_code']}"
        parts.append(f"\n## {s['id']} ({how})\n$ {by_id.get(s['id'], {}).get('command', '')}\n"
                     + ((row["output"] or "")[-1500:].rstrip() if row else "(no evidence recorded)"))
    return "\n".join(parts)


def _person_row(task: Any, check: dict[str, Any], status_: str, sha: str, op_id: str, text: str,
                version: str = "") -> dict[str, Any]:
    now = time.time()
    return {"task_id": task.id, "check_id": check["id"], "check_version": version or check_version(check),
            "kind": check["kind"], "command": check.get("command", ""),
            "required": int(bool(check.get("required", True))), "sha": sha or "", "op_id": op_id, "session_id": "",
            "status": status_, "exit_code": None, "started_at": now, "finished_at": now, "output": text[-INLINE_MAX:],
            "output_truncated": int(len(text) > INLINE_MAX), "log_path": "", "log_bytes": len(text.encode())}


def record_human(store: Any, task: Any, check: dict[str, Any], verdict: str, *, sha: str, op_id: str, by: str,
                 note: str = "", version: str = "") -> dict[str, Any]:
    """A person's verdict on a human check (``passed`` or ``failed``), as evidence written by actor ``user``."""
    assert verdict in (PASSED, FAILED)
    word = "confirmed" if verdict == PASSED else "failed"
    text = f"{word} by {by}" + (f": {note.strip()}" if note.strip() else "")
    return store.insert_evidence(_person_row(task, check, verdict, sha, op_id, text, version), actor="user",
                                 reason=f"human check {check['id']} {word} by {by}"[:300])


def record_waiver(store: Any, task: Any, check: dict[str, Any], *, sha: str, by: str, reason: str) -> dict[str, Any]:
    """A person's waiver of ``check`` at its current version. The row has no op (``op_id`` empty) so it never
    collides with the gate's own rows; the ``waiver`` event carries the op instead."""
    text = f"waived by {by}: {reason.strip()}"
    return store.insert_evidence(_person_row(task, check, WAIVED, sha, "", text), actor="user",
                                 reason=f"acceptance check {check['id']} waived by {by}"[:300])


def is_stale(row: dict[str, Any], head: str, version: str | None = None) -> bool:
    """Whether an evidence row no longer speaks for the branch at ``head`` (and the check at ``version``)."""
    return row["sha"] != head or (version is not None and row["check_version"] != version)



# ---- display (T17): one view of a task's checks for the API, the UI, the CLI and MCP ---------------------------
OUTPUT_TAIL = 4_000        # characters of output shown per check (the full inline tail and the log stay reachable)
FAILED_STATES = (FAILED, TIMED_OUT, ERROR)
_BY = re.compile(r"^(?:waived|confirmed|failed) by (?P<by>.*?)(?:: (?P<why>.*))?$", re.DOTALL)


def _by_and_why(text: str) -> tuple[str, str]:
    """Who and why from a person's row (``record_human``/``record_waiver`` write ``"<word> by <who>: <text>"``)."""
    m = _BY.match((text or "").strip())
    return (m.group("by").strip(), (m.group("why") or "").strip()) if m else ("", (text or "").strip())


def _evidence_view(row: dict[str, Any], *, stale: bool) -> dict[str, Any]:
    started, finished = row.get("started_at"), row.get("finished_at")
    out = row.get("output") or ""
    view = {"id": row["id"], "status": row["status"], "sha": row["sha"], "exit_code": row["exit_code"],
            "started_at": started, "finished_at": finished,
            "duration_s": round(finished - started, 3) if started is not None and finished is not None else None,
            "op_id": row.get("op_id", ""), "session_id": row.get("session_id", ""), "command": row.get("command", ""),
            "output": out[-OUTPUT_TAIL:], "output_truncated": bool(row.get("output_truncated")) or len(out) > OUTPUT_TAIL,
            "log_path": row.get("log_path", ""), "log_bytes": row.get("log_bytes", 0), "stale": stale,
            "by": ""}
    if row["kind"] != "command":   # a person's verdict
        view["by"], view["note"] = _by_and_why(out)
    return view


def outcome(state: str, kind: str) -> str:
    """The coarse word for a check's state: passed, failed, waived, pending, or advisory (review checks)."""
    if kind == "review":
        return "advisory"
    if state in FAILED_STATES:
        return "failed"
    return state if state in (PASSED, WAIVED) else "pending"


def report(store: Any, task: Any, head: str, open_items: Any = ()) -> dict[str, Any]:
    """Each check of ``task`` with its state (:func:`status`), the evidence behind it (tested SHA, exit code, times,
    output tail, log path; for a ``stale`` check the latest older row, marked ``stale``), its waiver (who, why,
    when) and, for a human check the merge is waiting on, the open ``check`` inbox item (``state`` then reads
    ``awaiting_human``). ``summary`` gives the counts behind the board badge."""
    by_id = {r["id"]: r for r in store.evidence(task.id)}
    asking = {i.payload.get("check_id"): i.id for i in open_items
              if str(getattr(i, "type", "")) == "check" and getattr(i, "open", True)}
    checks = []
    for check, s in zip(task.acceptance or [], status(store, task, head)):
        row = by_id.get(s["evidence_id"]) if s["evidence_id"] else None
        ev = _evidence_view(row, stale=False) if row else None
        if ev is None:
            older = [by_id[i] for i in s["stale_ids"] if i in by_id and by_id[i]["status"] != WAIVED]
            ev = _evidence_view(older[-1], stale=True) if older else None
        waiver = None
        if s["waiver_id"] and s["waiver_id"] in by_id:
            w = by_id[s["waiver_id"]]
            who, why = _by_and_why(w.get("output") or "")
            waiver = {"id": w["id"], "by": who, "reason": why, "at": w.get("created_at") or w.get("finished_at"),
                      "sha": w["sha"]}
        state = s["state"]
        item = asking.get(check["id"])
        if check["kind"] == "human" and item and state not in (PASSED, WAIVED):
            state = "awaiting_human"
        checks.append({"id": check["id"], "kind": check["kind"], "required": bool(check.get("required", True)),
                       "description": check.get("description", ""), "command": check.get("command", ""),
                       "version": s["version"], "state": state, "outcome": outcome(state, check["kind"]),
                       "evidence": ev, "waiver": waiver, "inbox_id": item, "stale_runs": len(s["stale_ids"])})
    return {"head": head, "checks": checks, "summary": summary(checks)}


def summary(checks: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Counts for a badge: ``state`` is ``failed`` if a required check fails, ``pending`` while a required one has
    no passing evidence (``awaiting_human`` counts the human checks the merge waits on), else ``passed``. ``None``
    for a task without checks."""
    if not checks:
        return None
    counts = {k: 0 for k in ("passed", "failed", "waived", "pending", "advisory")}
    for c in checks:
        counts[c["outcome"]] += 1
    req = [c for c in checks if c["required"] and c["kind"] != "review"]
    if any(c["outcome"] == "failed" for c in req):
        state = "failed"
    elif any(c["outcome"] == "pending" for c in req):
        state = "pending"
    else:
        state = "passed"
    return {"state": state, "total": len(checks), "required": len(req), **counts,
            "awaiting_human": sum(c["state"] == "awaiting_human" for c in checks),
            "required_ok": sum(c["outcome"] in (PASSED, WAIVED) for c in req)}


def task_report(engine: Any, task: Any) -> dict[str, Any]:
    """:func:`report` for a task of a running ``Engine``: evidence against ``Engine.evidence_head``, open items."""
    return report(engine.store, task, engine.evidence_head(task.id), engine.store.inbox(task_id=task.id))


def add_summaries(engine: Any, snapshot: dict[str, Any]) -> dict[str, Any]:
    """Give each task with checks in an ``Engine.snapshot()`` its ``acceptance_summary`` (the board badge), in
    place. Tasks without checks are skipped, so a project that uses none pays nothing."""
    with_checks = [d for d in snapshot.get("tasks", []) if d.get("acceptance")]
    if not with_checks:
        return snapshot
    items = engine.store.inbox()
    for d in with_checks:
        t = engine.store.task(d["id"])
        if t is None:
            continue
        try:
            head = engine.evidence_head(t.id)
        except Exception:  # noqa: BLE001 - a worktree mid-removal must not break the board
            head = ""
        d["acceptance_summary"] = report(engine.store, t, head, [i for i in items if i.task_id == t.id])["summary"]
    return snapshot
