"""Task timelines and the JSON event export (review T2, sections 7 and 8), built from the event log alone.

``timeline()`` gives the records the UI and ``workgang events`` show; ``export()`` gives the redacted JSON
document behind ``GET /api/tasks/<id>/timeline?export=1`` and ``workgang events --json``.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any

from .redact import Redactor, redact_export
from .store import Store

EXPORT_FORMAT = "workgang-events"
EXPORT_V = 1
# the session transcript: left out of the timeline unless asked for (always in an export)
TRANSCRIPT_TYPES = frozenset({"assistant", "thinking", "tool_use", "tool_result", "mail_delivered", "nudge"})
FIELDS = ("id", "v", "ts", "type", "goal_id", "plan_id", "task_id", "session_id", "run_id", "prev_state",
          "new_state", "actor", "reason", "op_id", "commit_sha", "payload")


def rfc3339(ts: float) -> str:
    return datetime.fromtimestamp(float(ts or 0), timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z")


def query(store: Store, task_id: str | None = None, *, after: int = 0, limit: int = 0,
          transcript: bool = True) -> list[dict[str, Any]]:
    """Persisted events in id order (``id`` is the ordering key; ``ts`` is informational). ``limit`` keeps the
    newest N (0: all)."""
    where, args = ["id > ?"], [after]
    if task_id is not None:
        where.append("task_id = ?")
        args.append(task_id)
    if not transcript:
        where.append(f"type NOT IN ({','.join('?' * len(TRANSCRIPT_TYPES))})")
        args.extend(sorted(TRANSCRIPT_TYPES))
    sql = f"SELECT * FROM events WHERE {' AND '.join(where)} ORDER BY id DESC"
    if limit:
        sql += f" LIMIT {int(limit)}"
    with store._lock:
        rows = store.db.execute(sql, args).fetchall()
    return [store._event_dict(r) for r in reversed(rows)]


def record(e: dict[str, Any], goals: dict[str, str]) -> dict[str, Any]:
    """The stored event as the T2 record: ``data`` becomes ``payload``, ``ts`` RFC 3339 UTC, and a missing
    ``goal_id`` (legacy rows) is resolved from the plan."""
    out = {k: e.get(k) for k in FIELDS if k not in ("payload", "ts")}
    out["ts"] = rfc3339(e["ts"])
    out["payload"] = e.get("data") or {}
    out["goal_id"] = e.get("goal_id") or goals.get(e.get("plan_id") or "", "")
    return {k: out.get(k) for k in FIELDS}


def summary(r: dict[str, Any]) -> str:
    """One line saying what happened."""
    p, typ = r.get("payload") or {}, r["type"]
    if typ == "status":
        return f"{r.get('prev_state') or p.get('from')} -> {r.get('new_state') or p.get('to')}"
    if typ == "merge_op":
        if r.get("new_state"):
            return f"merge {r.get('prev_state') or '?'} -> {r['new_state']}"
        return f"merge: {p.get('code', '')}".rstrip(": ")
    if typ == "merged":
        return f"merged into main ({len(p.get('files') or [])} files)"
    if typ == "gate_failed":
        return f"merge gate failed at {p.get('stage', '?')}"
    if typ == "run_start":
        return ("session resumed" if p.get("resume") else "session started") + (
            f" ({p['model']})" if p.get("model") else "")
    if typ == "result":
        return f"session turn ended ({p.get('subtype', '')})"
    if typ == "session":   # backend lifecycle events (T39)
        ev = str(p.get("event") or "")
        detail = p.get("signal") or p.get("code") or p.get("by") or ""
        return f"session {ev}" + (f" ({detail})" if detail else "")
    if typ == "inbox":
        item = p.get("item") or {}
        return f"inbox #{item.get('id', '?')} {item.get('type', '')} {'opened' if item.get('open') else 'closed'}"
    if typ == "reviewer":
        return "reviewer started" if p.get("state") == "start" else f"reviewer: {p.get('verdict', '?')}"
    if typ == "pr":
        return f"pull request {p.get('state', '')}".strip()
    if typ == "device_action":   # T108: what a paired phone did
        return f"{p.get('action', 'action')} from {p.get('device', 'a device')}"
    if typ in ("error", "warning"):
        return str(p.get("error") or p.get("text") or typ)[:200]
    return typ.replace("_", " ")


def _goals(store: Store) -> dict[str, str]:
    return {p.id: p.goal_id for p in store.plans()}


def timeline(store: Store, task_id: str | None = None, *, transcript: bool = False, after: int = 0,
             limit: int = 0) -> list[dict[str, Any]]:
    """Records with a ``summary`` line, for people. Prompt bodies stay (local UI, the user's own data)."""
    goals = _goals(store)
    out = []
    for e in query(store, task_id, after=after, limit=limit, transcript=transcript):
        r = record(e, goals)
        r["summary"] = summary(r)
        out.append(r)
    return out


def export(store: Store, task_id: str | None = None, *, prompts: bool = False, limit: int = 0,
           redactor: Redactor | None = None) -> dict[str, Any]:
    """Every persisted event (transcript included) with secrets redacted and, unless ``prompts``, prompt
    bodies replaced by their size and a short hash."""
    goals = _goals(store)
    events = [record(e, goals) for e in query(store, task_id, limit=limit)]
    return {"format": EXPORT_FORMAT, "v": EXPORT_V, "exported_at": rfc3339(time.time()), "task_id": task_id,
            "prompts": "included" if prompts else "redacted",
            "events": redact_export(events, prompts=prompts, redactor=redactor)}


def render(records: list[dict[str, Any]]) -> str:
    """Plain-text timeline for the terminal."""
    lines = []
    for r in records:
        who = f"{r['actor']}" if r.get("actor") else ""
        sha = f" @{r['commit_sha'][:8]}" if r.get("commit_sha") else ""
        reason = f"  - {r['reason']}" if r.get("reason") else ""
        lines.append(f"#{r['id']:<6} {r['ts']}  {r.get('task_id') or '-':>5}  {r['type']:<12} {who:<9} "
                     f"{r.get('summary') or summary(r)}{sha}{reason}")
    return "\n".join(lines)
