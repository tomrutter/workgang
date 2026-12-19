"""Operational metrics (review section 5.16, T46), derived from the event log alone.

Nothing here keeps a counter: every number is recomputed from the persisted ``events`` rows each time, so the
metrics agree with the timeline and survive a restart, an upgrade or a state snapshot. ``compute()`` is a pure
function over event dicts (as ``timeline.query`` returns them); ``metrics()`` reads them from a ``Store``.
The definitions are in ``docs/metrics.md``; keep the two in step.
"""
from __future__ import annotations

import re
import statistics
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Iterable

from .timeline import TRANSCRIPT_TYPES, query, rfc3339

FORMAT = "workgang-metrics"
V = 1
TERMINAL_STATES = frozenset({"done", "rejected", "cancelled"})
SESSION_END = frozenset({"completed", "failed", "interrupted"})
# a task-gate verdict that is a pass: the gate's validation step passed, or the task landed / opened its PR
GATE_PASS_STEPS = frozenset({"AWAITING_CHECKS", "AWAITING_INTEGRATION", "LANDED", "PUSHING", "AWAITING_PR"})
INTEGRATION_TASK_IDS = frozenset({"_integration"})


def parse_since(value: str | float | int | None, now: float | None = None) -> float | None:
    """``since`` as a Unix time. Accepts a number (Unix seconds), a duration back from now (``30m``, ``12h``,
    ``7d``, ``2w``) or an ISO 8601 date or date-time (UTC unless it says otherwise)."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smhdw])", s.lower())
    if m:
        mult = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}[m.group(2)]
        return (time.time() if now is None else now) - float(m.group(1)) * mult
    try:
        return float(s)
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"since: {value!r} is not a time (use e.g. 7d, 12h, 2026-12-01 or a Unix time)") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _durations(values: list[float]) -> dict[str, Any]:
    vals = [max(0.0, v) for v in values]
    return {"count": len(vals), "total_s": round(sum(vals), 3),
            "mean_s": round(statistics.fmean(vals), 3) if vals else None,
            "median_s": round(statistics.median(vals), 3) if vals else None,
            "max_s": round(max(vals), 3) if vals else None}


def _rate(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def _goal_of(e: dict[str, Any], goals_by_plan: dict[str, str], task_goal: dict[str, str]) -> str:
    return (e.get("goal_id") or goals_by_plan.get(e.get("plan_id") or "", "")
            or task_goal.get(e.get("task_id") or "", ""))


def compute(events: Iterable[dict[str, Any]], *, goals_by_plan: dict[str, str] | None = None,
            goal: str | None = None, since: float | None = None, now: float | None = None) -> dict[str, Any]:
    """Every metric from ``events`` (stored event dicts: ``type``, ``ts``, ``task_id``, ``data``, ``prev_state``,
    ``new_state``, ``goal_id``, ``plan_id``, ``run_id``, ``session_id``). ``goal`` keeps the events of one goal
    (integration candidates count when they carry one of its tasks); ``since`` keeps events at or after it."""
    now = time.time() if now is None else now
    goals_by_plan = goals_by_plan or {}
    evs = sorted((e for e in events if e.get("type") not in TRANSCRIPT_TYPES),
                 key=lambda e: (int(e.get("id") or 0), float(e.get("ts") or 0)))
    # which goal each task belongs to (an event's own goal_id, else its plan's goal)
    task_goal: dict[str, str] = {}
    for e in evs:
        tid = e.get("task_id") or ""
        g = _goal_of(e, goals_by_plan, {})
        if tid and g and tid not in task_goal:
            task_goal[tid] = g

    def keep(e: dict[str, Any]) -> bool:
        if since is not None and float(e.get("ts") or 0) < since:
            return False
        if goal:
            tid = e.get("task_id") or ""
            if tid in INTEGRATION_TASK_IDS:
                return any(task_goal.get(t) == goal for t in (e.get("data") or {}).get("tasks") or [])
            return _goal_of(e, goals_by_plan, task_goal) == goal
        return True

    evs = [e for e in evs if keep(e)]

    # ---- per-task status history ----
    history: dict[str, list[tuple[float, str, str]]] = defaultdict(list)   # task -> [(ts, prev, new)]
    tasks_seen: set[str] = set()
    for e in evs:
        tid = e.get("task_id") or ""
        if tid and tid not in INTEGRATION_TASK_IDS:
            tasks_seen.add(tid)
        if e["type"] == "status" and tid:
            d = e.get("data") or {}
            prev = e.get("prev_state") or d.get("from") or ""
            new = e.get("new_state") or d.get("to") or ""
            history[tid].append((float(e["ts"]), str(prev), str(new)))
    last_state = {t: h[-1][2] for t, h in history.items()}
    accepted = {t for t, s in last_state.items() if s == "done"}

    # ---- goal-to-completion ----
    goal_rows = []
    by_goal: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in evs:
        tid = e.get("task_id") or ""
        if tid in INTEGRATION_TASK_IDS:
            continue
        g = _goal_of(e, goals_by_plan, task_goal)
        if g:
            by_goal[g].append(e)
    for g, ges in sorted(by_goal.items()):
        start = min(float(e["ts"]) for e in ges)
        gtasks = {e.get("task_id") for e in ges if e.get("task_id")}
        states = [last_state.get(t, "") for t in gtasks]
        complete = bool(gtasks) and all(s in TERMINAL_STATES for s in states) and "done" in states
        end = max((h[-1][0] for t, h in history.items() if t in gtasks), default=start) if complete else None
        goal_rows.append({"goal_id": g, "tasks": len(gtasks), "complete": complete,
                          "started_at": rfc3339(start), "completed_at": rfc3339(end) if end is not None else None,
                          "seconds": round(end - start, 3) if end is not None else None,
                          "elapsed_s": round((end if end is not None else now) - start, 3)})
    done_goals = [r["seconds"] for r in goal_rows if r["complete"]]

    # ---- time waiting for humans: inbox items, opened -> closed ----
    opened: dict[int, tuple[float, str]] = {}
    waits: list[float] = []
    by_type: dict[str, list[float]] = defaultdict(list)
    for e in evs:
        if e["type"] != "inbox":
            continue
        d = e.get("data") or {}
        item = d.get("item") or {}
        try:
            iid = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        if d.get("new") and item.get("open", True):
            opened.setdefault(iid, (float(e["ts"]), str(item.get("type") or "")))
        elif not item.get("open", True) and iid in opened:
            start, typ = opened.pop(iid)
            waits.append(float(e["ts"]) - start)
            by_type[typ].append(float(e["ts"]) - start)
    still_open = [now - s for s, _t in opened.values()]
    human = {**_durations(waits), "open": len(still_open), "open_age_s": round(sum(still_open), 3),
             "by_type": {t: _durations(v) for t, v in sorted(by_type.items())}}

    # ---- agent sessions: execution time and cost ----
    runs: dict[tuple[str, str], dict[str, Any]] = {}
    seq: dict[str, int] = defaultdict(int)

    def run_key(e: dict[str, Any]) -> tuple[str, str]:
        tid = e.get("task_id") or ""
        rid = int(e.get("run_id") or 0)
        return (tid, f"r{rid}") if rid else (tid, f"s{seq[tid]}")

    legacy_cost = 0.0
    for e in evs:
        d = e.get("data") or {}
        if e["type"] == "result" and isinstance(d.get("cost_usd"), (int, float)):   # pre-T39 session turns
            legacy_cost += float(d["cost_usd"])
            continue
        if e["type"] != "session":
            continue
        ev = d.get("event")
        tid = e.get("task_id") or ""
        if ev == "started" and not int(e.get("run_id") or 0):
            seq[tid] += 1
        r = runs.setdefault(run_key(e), {"start": None, "end": None, "cost": None, "unknown": False})
        ts = float(e["ts"])
        if ev == "started" and r["start"] is None:
            r["start"] = ts
        elif ev == "usage":
            if isinstance(d.get("cost_usd"), (int, float)):
                r["cost"] = float(d["cost_usd"])   # cumulative over the run: the last one counts
            elif d.get("cost_source") == "none":
                r["unknown"] = True
        elif ev in SESSION_END:
            r["end"] = ts
    exec_times = [r["end"] - r["start"] for r in runs.values() if r["start"] is not None and r["end"] is not None]
    agent = {**_durations(exec_times), "runs": len(runs),
             "unfinished": sum(1 for r in runs.values() if r["start"] is not None and r["end"] is None)}
    total_cost = legacy_cost + sum(r["cost"] or 0.0 for r in runs.values())
    accepted_cost = sum(r["cost"] or 0.0 for (t, _k), r in runs.items() if t in accepted)
    cost = {"total_usd": round(total_cost, 6), "accepted_tasks": len(accepted),
            "per_accepted_task_usd": round(total_cost / len(accepted), 6) if accepted else None,
            "accepted_tasks_usd": round(accepted_cost, 6),
            "unknown_cost_runs": sum(1 for r in runs.values() if r["unknown"] and r["cost"] is None)}

    # ---- merge queue wait, gate verdicts, repairs ----
    merging_since: dict[str, float] = {}
    int_since: dict[str, float] = {}
    queue_waits: list[float] = []
    first_verdict: dict[str, bool] = {}
    repairs: dict[str, int] = defaultdict(int)
    gated: set[str] = set()
    candidates: dict[str, str] = {}   # integration op -> passed | failed | main_red
    for e in evs:
        typ, tid, d, ts = e["type"], e.get("task_id") or "", e.get("data") or {}, float(e["ts"])
        if typ == "status":
            new = e.get("new_state") or d.get("to")
            if new == "merging":
                merging_since[tid] = ts
            else:
                merging_since.pop(tid, None)
                int_since.pop(tid, None)
        elif typ == "merge_start" and tid in merging_since:
            queue_waits.append(ts - merging_since.pop(tid))
        elif typ == "merge_step" and tid not in INTEGRATION_TASK_IDS:
            step = e.get("new_state") or ""
            if step == "AWAITING_INTEGRATION":
                int_since.setdefault(tid, ts)
            if d.get("step") == "VALIDATING" and d.get("phase") == "observed" and d.get("verdict") == "passed":
                gated.add(tid)
                first_verdict.setdefault(tid, True)
            elif step in GATE_PASS_STEPS:
                gated.add(tid)
                first_verdict.setdefault(tid, True)
        elif typ == "merged" and tid:
            gated.add(tid)
            first_verdict.setdefault(tid, True)
        elif typ == "gate_failed" and tid:
            gated.add(tid)
            repairs[tid] += 1
            if d.get("stage") != "integration":
                first_verdict.setdefault(tid, False)
        elif typ == "merge_op" and d.get("kind") == "integration":
            op = e.get("op_id") or ""
            code = d.get("code")
            if code == "candidate_built":
                for t in d.get("tasks") or []:
                    if t in int_since:
                        queue_waits.append(ts - int_since.pop(t))
            elif code == "checks_passed" and op:
                candidates.setdefault(op, "passed")
            elif code == "integration_failed" and op:
                candidates[op] = "main_red" if d.get("outcome") == "main_red" else "failed"
    first_pass = sum(1 for v in first_verdict.values() if v)
    verdicts = {k: sum(1 for v in candidates.values() if v == k) for k in ("passed", "failed", "main_red")}
    judged = verdicts["passed"] + verdicts["failed"]

    # ---- rework, cancelled/abandoned ----
    reached_done = {t for t, h in history.items() if any(new == "done" for _ts, _p, new in h)}
    reworked = {t for t, h in history.items() if any(prev == "done" and new != "done" for _ts, prev, new in h)}
    finished = {t for t, s in last_state.items() if s in TERMINAL_STATES}
    drafts = {t for t in finished if all(prev in ("draft", "") for _ts, prev, _n in history[t])
              and last_state[t] in ("rejected", "cancelled")}
    counted = finished - drafts
    cancelled = {t for t in counted if last_state[t] == "cancelled"}
    abandoned = {t for t in counted if last_state[t] == "rejected"}

    return {
        "format": FORMAT, "v": V, "generated_at": rfc3339(now),
        "filters": {"goal": goal or None, "since": rfc3339(since) if since is not None else None},
        "events": len(evs),
        "tasks": {"seen": len(tasks_seen), "accepted": len(accepted), "finished": len(finished),
                  "open": len(tasks_seen - finished)},
        "goal_completion": {**_durations(done_goals), "goals": goal_rows},
        "human_wait": human,
        "agent_execution": agent,
        "merge_queue_wait": _durations(queue_waits),
        "first_pass_gate": {"tasks": len(first_verdict), "passed": first_pass,
                            "rate": _rate(first_pass, len(first_verdict))},
        "repair_attempts": {"tasks": len(gated), "attempts": sum(repairs[t] for t in gated),
                            "mean": round(sum(repairs[t] for t in gated) / len(gated), 4) if gated else None},
        "rework": {"accepted": len(reached_done), "reworked": len(reworked & reached_done),
                   "rate": _rate(len(reworked & reached_done), len(reached_done))},
        "cost": cost,
        "integration": {"candidates": judged, "passed": verdicts["passed"], "failed": verdicts["failed"],
                        "main_red": verdicts["main_red"], "failure_rate": _rate(verdicts["failed"], judged)},
        "cancelled_abandoned": {"finished": len(counted), "cancelled": len(cancelled), "abandoned": len(abandoned),
                                "share": _rate(len(cancelled) + len(abandoned), len(counted)),
                                "rejected_drafts": len(drafts)},
    }


def metrics(store: Any, *, goal: str | None = None, since: float | None = None,
            now: float | None = None) -> dict[str, Any]:
    """``compute()`` over the store's persisted events (the transcript is left out: no metric reads it)."""
    goals_by_plan = {p.id: p.goal_id for p in store.plans()}
    return compute(query(store, transcript=False), goals_by_plan=goals_by_plan, goal=goal, since=since, now=now)


def _dur(s: float | None) -> str:
    if s is None:
        return "-"
    s = float(s)
    if s < 120:
        return f"{s:.0f}s"
    if s < 7200:
        return f"{s / 60:.1f}m"
    if s < 172800:
        return f"{s / 3600:.1f}h"
    return f"{s / 86400:.1f}d"


def _pct(r: float | None) -> str:
    return "-" if r is None else f"{r * 100:.0f}%"


def render(m: dict[str, Any]) -> str:
    """The metrics as plain text for the terminal."""
    f = m["filters"]
    scope = ", ".join(x for x in (f"goal {f['goal']}" if f["goal"] else "", f"since {f['since']}" if f["since"] else "")
                      if x) or "all events"
    gc, hw, ag, mq = m["goal_completion"], m["human_wait"], m["agent_execution"], m["merge_queue_wait"]
    fp, ra, rw, c = m["first_pass_gate"], m["repair_attempts"], m["rework"], m["cost"]
    it, ca = m["integration"], m["cancelled_abandoned"]
    per = c["per_accepted_task_usd"]
    lines = [
        f"Metrics from {m['events']} events ({scope}); {m['tasks']['seen']} tasks, {m['tasks']['accepted']} accepted",
        f"  goal to completion      {gc['count']} goals done, mean {_dur(gc['mean_s'])}, median {_dur(gc['median_s'])}"
        f" ({sum(1 for g in gc['goals'] if not g['complete'])} still open)",
        f"  waiting for humans      {_dur(hw['total_s'])} over {hw['count']} answered items, median "
        f"{_dur(hw['median_s'])}; {hw['open']} open",
        f"  agent execution         {_dur(ag['total_s'])} over {ag['count']} runs, mean {_dur(ag['mean_s'])}",
        f"  merge queue wait        {_dur(mq['total_s'])} over {mq['count']} waits, mean {_dur(mq['mean_s'])}, "
        f"max {_dur(mq['max_s'])}",
        f"  first-pass gate success {_pct(fp['rate'])} ({fp['passed']}/{fp['tasks']})",
        f"  mean repair attempts    {'-' if ra['mean'] is None else ra['mean']} "
        f"({ra['attempts']} over {ra['tasks']} tasks)",
        f"  rework rate             {_pct(rw['rate'])} ({rw['reworked']}/{rw['accepted']})",
        f"  cost per accepted task  {'-' if per is None else f'${per:.2f}'} (total ${c['total_usd']:.2f}"
        + (f", {c['unknown_cost_runs']} runs of unknown cost" if c["unknown_cost_runs"] else "") + ")",
        f"  integration failures    {_pct(it['failure_rate'])} ({it['failed']}/{it['candidates']} candidates"
        + (f"; main failed {it['main_red']}x" if it["main_red"] else "") + ")",
        f"  cancelled or abandoned  {_pct(ca['share'])} ({ca['cancelled']} cancelled, {ca['abandoned']} abandoned "
        f"of {ca['finished']})",
    ]
    return "\n".join(lines)
