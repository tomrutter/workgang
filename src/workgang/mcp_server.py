"""`workgang mcp`: a stdio MCP server that lets a Claude Code session read and drive a Workgang project.

This is for an ordinary Claude Code session working beside Workgang (the Claude Code plugin starts it).
It is not the in-process ``workgang`` MCP server that Workgang gives its own task sessions (see
``runner/claude.py``).

Each tool call goes to the HTTP API of a running ``workgang serve`` when there is one, because that
process holds the live sessions, and otherwise opens the project's engine directly, like the CLI.

The protocol is the small part of MCP a tools-only server needs (``initialize``, ``ping``,
``tools/list``, ``tools/call``) over newline-delimited JSON-RPC on stdin/stdout, written here so it
doesn't depend on the ``mcp`` package's changing APIs.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Callable

from . import __version__, evidence
from .config import Config
from .models import ACCEPTANCE_SCHEMA, EFFORTS, Kind, Mode, Status
from .models import SIZING_OBJECT_SCHEMA as SIZING_OBJ

log = logging.getLogger(__name__)

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
TASK_ACTIONS = ("message", "retry", "restart", "resolve", "widen", "reopen", "reject", "cancel")
EDITABLE = ("title", "body", "depends_on", "estimate", "priority", "kind", "scope", "model", "effort", "agent",
            "acceptance", "sizing")

INSTRUCTIONS = (
    "Tools for a Workgang-managed repository: read the board, the inbox and tasks; create goals, plans and "
    "tasks; respond to inbox items; act on tasks. Inbox items are the user's decisions: respond only with "
    "their answer. Rejecting, cancelling or reopening tasks, and changing the mode, need the user's go-ahead. "
    "The workgang-model, workgang-plan and workgang-orchestrate skills explain the data model.")


class ToolError(Exception):
    """A failure to report back to the model as a tool error, not a protocol error."""


def find_project(start: Path) -> Path:
    """The Workgang project containing ``start``: the nearest folder at or above it with a
    ``.workgang/config.toml``, without leaving its git repository. Failing that, the repository's top
    folder (not yet set up), else ``start`` itself. A bare ``.workgang/`` isn't enough, because
    ``~/.workgang/`` holds worktrees."""
    start = start.resolve()
    for p in (start, *start.parents):
        if (p / ".workgang" / "config.toml").is_file() or (p / ".git").exists():
            return p
    return start


# ==== backends =================================================================================
class Http:
    """A running `workgang serve`."""

    def __init__(self, base: str, token: str = "") -> None:
        self.base = base.rstrip("/")
        self.token = token
        # never send localhost traffic through an HTTP(S) proxy from the environment
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def call(self, method: str, path: str, body: Any = None, timeout: float = 30) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if self.token:
            req.add_header("X-Workgang-Token", self.token)
        try:
            with self.opener.open(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            try:
                msg = json.loads(raw).get("error", raw)
            except (ValueError, AttributeError):
                msg = raw
            raise ToolError(f"Workgang refused {method} {path} ({e.code}): {msg}") from None
        try:
            return json.loads(raw)
        except ValueError:
            return raw

    def alive(self) -> bool:
        try:
            self.call("GET", "/api/settings", timeout=1.5)
            return True
        except (OSError, ToolError):
            return False


def server_url(repo: Path) -> tuple[str, str]:
    cfg = Config.load(repo)
    host = str(cfg.get("server.host", "127.0.0.1") or "127.0.0.1")
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{int(cfg.get('server.port', 8765) or 8765)}", str(cfg.get("server.token", "") or "")


class Project:
    """One Workgang project, reached over HTTP when it is being served, else through a local engine."""

    def __init__(self, repo: Path, http: Http | None = None) -> None:
        self.repo = repo
        self._http = http

    @property
    def initialised(self) -> bool:
        return (self.repo / ".workgang" / "config.toml").is_file()

    def http(self) -> Http | None:
        if not self.initialised:
            return None
        h = self._http or Http(*server_url(self.repo))
        return h if h.alive() else None

    def engine(self) -> Any:
        if not self.initialised:
            raise ToolError(f"{self.repo} is not a Workgang project yet (no .workgang/config.toml). "
                            "Ask the user whether to set it up, then call init_project.")
        from .engine import Engine
        e = Engine(self.repo)
        e.sync_from_files()
        return e


# ==== tools ====================================================================================
@dataclass
class Tool:
    name: str
    description: str
    schema: dict[str, Any]
    fn: Callable[[Project, dict[str, Any]], Any]
    read_only: bool = False
    destructive: bool = False

    def spec(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "inputSchema": self.schema,
                "annotations": {"readOnlyHint": self.read_only, "destructiveHint": self.destructive,
                                "openWorldHint": False}}


def _obj(props: dict[str, Any] | None = None, required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": props or {}, "required": required or [], "additionalProperties": False}


STR = {"type": "string"}
STRS = {"type": "array", "items": {"type": "string"}}


def _task_row(t: dict[str, Any]) -> dict[str, Any]:
    keys = ("id", "plan_id", "title", "kind", "status", "depends_on", "priority", "critical_path", "is_running",
            "effective_scope", "effective_model", "cost_usd", "error", "pr_url")
    row = {k: t.get(k) for k in keys if t.get(k) not in (None, "", [], 0, 0.0, False)}
    if row.get("error"):
        row["error"] = str(row["error"])[-500:]
    return row


def _snapshot(p: Project) -> dict[str, Any]:
    if h := p.http():
        return h.call("GET", "/api/state")
    e = p.engine()
    e.refresh()
    return e.snapshot()


def t_status(p: Project, a: dict[str, Any]) -> Any:
    if not p.initialised:
        return {"repo": str(p.repo), "initialised": False,
                "hint": "Not a Workgang project yet. Ask the user before calling init_project."}
    served = p.http() is not None
    s = _snapshot(p)
    counts: dict[str, int] = {}
    for t in s["tasks"]:
        counts[t["status"]] = counts.get(t["status"], 0) + 1
    attention = [_task_row(t) for t in s["tasks"] if t["status"] in (Status.NEEDS_INPUT, Status.ERROR,
                                                                     Status.WAITING_EXTERNAL)]
    nxt = sorted((t for t in s["tasks"] if t["status"] == Status.READY), key=lambda t: -t.get("critical_path", 0))
    return {
        "repo": s["repo"], "served": served, "mode": s["mode"], "max_parallel": s["max_parallel"],
        "running": s["running"], "inbox_count": s["inbox_count"], "status_counts": counts,
        "spend_today": round(s.get("spend_today") or 0, 4), "spend_total": round(s.get("spend_total") or 0, 4),
        "caps": s.get("caps"), "capacity": s.get("capacity"), "warnings": s.get("warnings") or [],
        "goals": [{"id": g["id"], "title": g["title"], "progress": g.get("progress")} for g in s["goals"]],
        "plans": [{"id": x["id"], "goal_id": x["goal_id"], "title": x["title"]} for x in s["plans"]],
        "needs_attention": attention, "next_ready": [_task_row(t) for t in nxt[:10]],
    }


def t_list_tasks(p: Project, a: dict[str, Any]) -> Any:
    s = _snapshot(p)
    out = [t for t in s["tasks"]
           if (not a.get("status") or t["status"] in a["status"]) and (not a.get("plan_id") or t["plan_id"] == a["plan_id"])
           and (not a.get("kind") or t["kind"] == a["kind"])]
    return [_task_row(t) for t in out]


def t_get_task(p: Project, a: dict[str, Any]) -> Any:
    tid = a["task_id"]
    if h := p.http():
        d = h.call("GET", f"/api/tasks/{tid}")
    else:
        try:
            e = p.engine()
            d = e.task_detail(tid)
        except KeyError:
            raise ToolError(f"no task {tid}") from None
        d["acceptance"] = evidence.task_report(e, e.store.task(tid))   # what GET /api/tasks/<id> adds (T17)
    d = dict(d)
    d["events"] = d.get("events", [])[-int(a.get("events", 20)):]
    d["runs"] = d.get("runs", [])[:10]
    d["commits"] = d.get("commits", [])[:20]
    return d


def t_inbox(p: Project, a: dict[str, Any]) -> Any:
    if h := p.http():
        return h.call("GET", "/api/inbox")
    e = p.engine()
    tasks = {t.id: t for t in e.store.tasks()}
    out = []
    for i in e.store.inbox():
        d = i.to_dict()
        t = tasks.get(i.task_id)
        d["task"] = {"id": t.id, "title": t.title, "kind": str(t.kind), "status": str(t.status)} if t else None
        out.append(d)
    return out


PERSON_ONLY = ("Acceptance checks are confirmed, failed or waived by a person only (T16): ask the user to answer "
               "it in the Workgang inbox, or with `workgang respond` / `workgang waive` themselves.")


GRANT_PERSON_ONLY = ("Permission requests are approved by a person only (T31): ask the user to answer it in the "
                     "Workgang inbox or with `workgang respond`. You may relay a 'deny'.")


def t_respond(p: Project, a: dict[str, Any]) -> Any:
    item, response = int(a["item_id"]), a["response"]
    if isinstance(response, dict) and str(response.get("action", "")) == "waive":
        raise ToolError(PERSON_ONLY)
    approves = not (isinstance(response, dict) and str(response.get("decision", "")) == "deny")
    if h := p.http():
        items = h.call("GET", "/api/inbox")
        if any(isinstance(i, dict) and i.get("id") == item and i.get("type") == "check" for i in items or []):
            raise ToolError(PERSON_ONLY)
        if approves and any(isinstance(i, dict) and i.get("id") == item and i.get("type") == "permission"
                            for i in items or []):
            raise ToolError(GRANT_PERSON_ONLY)
        return h.call("POST", f"/api/inbox/{item}/respond", response)
    try:
        asyncio.run(p.engine().respond(item, response, actor="agent"))
    except (KeyError, ValueError) as e:
        raise ToolError(str(e)) from None
    return {"ok": True}


def _local(fn: Callable[[], Any]) -> Any:
    try:
        r = fn()
    except (KeyError, ValueError) as e:
        raise ToolError(str(e)) from None
    return r.to_dict() if hasattr(r, "to_dict") else r


def t_create_goal(p: Project, a: dict[str, Any]) -> Any:
    body = {"title": a["title"], "body": a.get("body", ""), "auto_plan": a.get("auto_plan", True)}
    if h := p.http():
        return h.call("POST", "/api/goals", body)
    return _local(lambda: p.engine().create_goal(body["title"], body["body"], auto_plan=body["auto_plan"]))


def t_create_plan(p: Project, a: dict[str, Any]) -> Any:
    body = {"goal_id": a["goal_id"], "title": a["title"], "body": a.get("body", ""),
            "with_planner": a.get("with_planner", True), "scope": a.get("scope") or None}
    if h := p.http():
        return h.call("POST", "/api/plans", body)
    return _local(lambda: p.engine().create_plan(body["goal_id"], body["title"], body["body"], body["with_planner"],
                                                 scope=body["scope"]))


def t_create_task(p: Project, a: dict[str, Any]) -> Any:
    body = {"plan_id": a["plan_id"], "title": a["title"], "kind": a.get("kind", "build"), "body": a.get("body", ""),
            "depends_on": a.get("depends_on") or [], "estimate": float(a.get("estimate", 1.0)),
            "priority": int(a.get("priority", 0)), "scope": a.get("scope") or None,
            "model": a.get("model", ""), "effort": a.get("effort", ""), "agent": a.get("agent", ""),
            "acceptance": a.get("acceptance") or None, "sizing": a.get("sizing") or None}
    if h := p.http():
        return h.call("POST", "/api/tasks", body)
    return _local(lambda: p.engine().create_task(
        body["plan_id"], body["title"], body["kind"], body["body"], body["depends_on"], body["estimate"],
        body["priority"], scope=body["scope"], model=body["model"], effort=body["effort"], agent=body["agent"],
        acceptance=body["acceptance"], sizing=body["sizing"]))


def t_edit_task(p: Project, a: dict[str, Any]) -> Any:
    fields = {k: v for k, v in a.items() if k in EDITABLE}
    if not fields:
        raise ToolError(f"nothing to change; give any of {', '.join(EDITABLE)}")
    if h := p.http():
        return h.call("PATCH", f"/api/tasks/{a['task_id']}", fields)
    return _local(lambda: p.engine().edit_task(a["task_id"], **fields))


def t_task_action(p: Project, a: dict[str, Any]) -> Any:
    body = {"action": a["action"], "text": a.get("text", "")}
    if h := p.http():
        return h.call("POST", f"/api/tasks/{a['task_id']}/action", body)
    return _local(lambda: asyncio.run(p.engine().task_action(a["task_id"], body["action"], body["text"])))


def t_set_mode(p: Project, a: dict[str, Any]) -> Any:
    mode = str(Mode(a["mode"]))
    if h := p.http():
        h.call("PUT", "/api/settings", {"mode": mode})
    else:
        p.engine().set_mode(mode)
    return {"mode": mode}


def t_notes(p: Project, a: dict[str, Any]) -> Any:
    q = {k: a[k] for k in ("plan_id", "task_id") if a.get(k)}
    if h := p.http():
        qs = "&".join(f"{'plan' if k == 'plan_id' else 'task'}={v}" for k, v in q.items())
        return h.call("GET", "/api/notes" + (f"?{qs}" if qs else ""))
    return p.engine().store.notes(task_id=q.get("task_id"), plan_id=q.get("plan_id"), limit=300)


def t_init_project(p: Project, a: dict[str, Any]) -> Any:
    if p.initialised:
        return {"repo": str(p.repo), "initialised": True, "note": "already set up"}
    if not (p.repo / ".git").exists():
        raise ToolError(f"{p.repo} is not the top of a git repository")
    from .engine import Engine
    e = Engine(p.repo)
    e.init_project()
    return {"repo": str(p.repo), "initialised": True, "warnings": e.warnings,
            "next": "Review .workgang/config.toml (gate.commands especially), then the user starts `workgang serve`."}


def _migrate_args(a: dict[str, Any]) -> dict[str, Any]:
    return {"only": [str(x) for x in a.get("only") or []] or None, "github": bool(a.get("github_issues"))}


def _migrate_inventory(p: Project, a: dict[str, Any]) -> Any:
    from . import migrate
    inv = migrate.inventory(p.repo, **_migrate_args(a))
    inv.skip_prose = migrate.prose_skip_reason(Config.load(p.repo), no_claude=bool(a.get("no_claude")))
    return inv


def t_migrate_inventory(p: Project, a: dict[str, Any]) -> Any:
    from . import migrate
    inv = _migrate_inventory(p, a)
    d = inv.to_dict()
    for s in d["sources"]:                # keep the answer small: titles and refs, bodies trimmed
        for plan in s["plans"]:
            plan["body"] = plan["body"][:500]
            for t in plan["tasks"]:
                t["body"] = t["body"][:300]
    d["report"] = migrate.render(inv)
    return d


def t_migrate_apply(p: Project, a: dict[str, Any]) -> Any:
    from . import migrate
    if not p.initialised:
        raise ToolError(f"{p.repo} is not a Workgang project yet. Ask the user whether to set it up, then call "
                        "init_project.")
    if p.http() is not None:
        raise ToolError(migrate.SERVING_ERROR)
    inv = _migrate_inventory(p, a)
    return _local(lambda: migrate.apply(p.engine(), inv, goal_id=a.get("goal_id") or None))


MIGRATE_PROPS = {"only": {**STRS, "description": "format ids to limit to, e.g. ['spec-kit', 'checklist']"},
                 "github_issues": {"type": "boolean", "description": "also read open GitHub issues through gh"},
                 "no_claude": {"type": "boolean", "description": "import structured sources only; leave prose "
                                                                 "(roadmaps, PRDs) for a later run"}}

KINDS = [str(k) for k in Kind]
TOOLS = [
    Tool("status", "Overview of the Workgang project: mode, what is running, inbox count, task counts by status, "
         "spend and caps, goals and plans, tasks needing the user, and the next ready tasks. Start here.",
         _obj(), t_status, read_only=True),
    Tool("list_tasks", "List tasks, optionally filtered by status, plan or kind.",
         _obj({"status": {"type": "array", "items": {"type": "string", "enum": [str(s) for s in Status]}},
               "plan_id": STR, "kind": {"type": "string", "enum": KINDS}}), t_list_tasks, read_only=True),
    Tool("get_task", "One task in full: spec, outcome, status, error, inbox items, comments, notes, its latest "
         "events, session runs and commits, and its acceptance checks (state, tested SHA, exit code, output tail, "
         "log path, waivers).",
         _obj({"task_id": STR, "events": {"type": "integer", "description": "How many recent events (default 20)"}},
              ["task_id"]), t_get_task, read_only=True),
    Tool("inbox", "Open inbox items: questions, reviews, permission requests, external waits and errors that need "
         "the user. Each has an id, a type, a payload and its task.", _obj(), t_inbox, read_only=True),
    Tool("notes", "Notes that sessions shared with each other, optionally for one plan or task.",
         _obj({"plan_id": STR, "task_id": STR}), t_notes, read_only=True),
    Tool("respond", "Respond to an inbox item with the user's decision. Shapes by type - question: "
         '{"answers": {"q1": "SQLite", "q2": ["A", "B"]}, "text": "optional note"}; review: {"verdict": '
         '"approve" | "changes" | "reject", "text": "..."}; permission: {"decision": "deny"} only (approving one '
         'is for the user, in the inbox or the CLI); external: {"note": "..."}; error: {"action": "retry" | "restart" | '
         '"reject" | "cancel", "text": "..."}. Only send what the user decided.',
         _obj({"item_id": {"type": "integer"}, "response": {"type": "object"}}, ["item_id", "response"]), t_respond),
    Tool("create_goal", "Create a goal. With auto_plan (default) Workgang also creates a plan and a planning task "
         "that proposes the task graph for the user to approve.",
         _obj({"title": STR, "body": STR, "auto_plan": {"type": "boolean"}}, ["title"]), t_create_goal),
    Tool("create_plan", "Create a plan under a goal, optionally with a default write scope. with_planner (default) "
         "adds a planning task; set it false to add the tasks yourself.",
         _obj({"goal_id": STR, "title": STR, "body": STR, "with_planner": {"type": "boolean"}, "scope": STRS},
              ["goal_id", "title"]), t_create_plan),
    Tool("create_task", "Add a task to a plan. Describe the work in the body, give build tasks at least one command "
         "acceptance check and a write scope (globs), and list only real dependencies.",
         _obj({"plan_id": STR, "title": STR, "kind": {"type": "string", "enum": KINDS}, "body": STR,
               "depends_on": STRS, "scope": STRS, "estimate": {"type": "number"}, "priority": {"type": "integer"},
               "model": STR, "effort": {"type": "string", "enum": list(EFFORTS)}, "agent": STR,
               "acceptance": ACCEPTANCE_SCHEMA, "sizing": SIZING_OBJ},
              ["plan_id", "title"]), t_create_task),
    Tool("edit_task", "Change a task's spec fields. Don't edit a running task; message it instead.",
         _obj({"task_id": STR, "title": STR, "body": STR, "depends_on": STRS, "scope": STRS,
               "estimate": {"type": "number"}, "priority": {"type": "integer"}, "kind": {"type": "string", "enum": KINDS},
               "model": STR, "effort": {"type": "string", "enum": ["", *EFFORTS]}, "agent": STR,
               "acceptance": ACCEPTANCE_SCHEMA, "sizing": SIZING_OBJ}, ["task_id"]),
         t_edit_task),
    Tool("task_action", "Act on a task: message (send text to its session), retry (with text as a hint), restart "
         "(fresh session), resolve (an external task, text = outcome), widen (add the globs in text to its scope), "
         "reopen, reject or cancel. Reject, cancel and reopen need the user's go-ahead.",
         _obj({"task_id": STR, "action": {"type": "string", "enum": list(TASK_ACTIONS)}, "text": STR},
              ["task_id", "action"]), t_task_action, destructive=True),
    Tool("set_mode", "Set the scheduling mode: attended, unattended or paused. Only when the user asks.",
         _obj({"mode": {"type": "string", "enum": [str(m) for m in Mode]}}, ["mode"]), t_set_mode),
    Tool("init_project", "Set up Workgang in this repository (.workgang/ folder, config, context files), committed "
         "on main. Only when the user asks.", _obj(), t_init_project),
    Tool("migrate_inventory", "Find the repository's existing plans and tasks (Task Master, Backlog.md, spec-kit, "
         "Kiro, superpowers plans, .scratch issues, CCPM, BMAD, .claude/plans, TODO.md checklists, roadmaps and "
         "PRDs; GitHub issues with github_issues) and show what migrate_apply would import. Changes nothing.",
         _obj(MIGRATE_PROPS), t_migrate_inventory, read_only=True),
    Tool("migrate_apply", "Import what migrate_inventory found: plans and tasks for the structured sources, and a "
         "planning task for prose, in one commit on main. Additive; source files are untouched and re-runs only add "
         "new work. Only on the user's go-ahead, and not while workgang serve is running.",
         _obj({**MIGRATE_PROPS, "goal_id": {**STR, "description": "existing goal to put the plans under"}}),
         t_migrate_apply),
]
BY_NAME = {t.name: t for t in TOOLS}


# ==== protocol =================================================================================
class Server:
    def __init__(self, project: Project) -> None:
        self.project = project

    def handle(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        mid, method = msg.get("id"), msg.get("method")
        if mid is None:                       # a notification, or a response to us: nothing to send
            return None
        try:
            result = self.dispatch(str(method), msg.get("params") or {})
        except _RpcError as e:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": e.code, "message": str(e)}}
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def dispatch(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "initialize":
            asked = str(params.get("protocolVersion") or "")
            return {"protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "workgang", "title": "Workgang", "version": __version__},
                    "instructions": INSTRUCTIONS}
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": [t.spec() for t in TOOLS]}
        if method == "tools/call":
            return self.call_tool(str(params.get("name")), params.get("arguments") or {})
        raise _RpcError(-32601, f"method not found: {method}")

    def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        tool = BY_NAME.get(name)
        if tool is None:
            raise _RpcError(-32602, f"unknown tool: {name}")
        missing = [k for k in tool.schema.get("required", []) if k not in args]
        try:
            if missing:
                raise ToolError(f"missing argument(s): {', '.join(missing)}")
            out = tool.fn(self.project, args)
        except ToolError as e:
            return {"content": [{"type": "text", "text": str(e)}], "isError": True}
        except Exception as e:  # noqa: BLE001 - report, don't kill the server
            log.exception("tool %s failed", name)
            return {"content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}], "isError": True}
        return {"content": [{"type": "text", "text": json.dumps(out, indent=1, default=str, ensure_ascii=False)}],
                "isError": False}


class _RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def serve(project: Project, stdin: BinaryIO | None = None, stdout: BinaryIO | None = None) -> None:
    """Read JSON-RPC messages, one per line, until stdin closes."""
    inp = stdin or sys.stdin.buffer
    out = stdout or sys.stdout.buffer
    server = Server(project)

    def send(obj: Any) -> None:
        out.write(json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8") + b"\n")
        out.flush()

    for raw in inp:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            continue
        if isinstance(msg, list):             # a batch (2025-03-26)
            replies = [r for m in msg if isinstance(m, dict) and (r := server.handle(m))]
            if replies:
                send(replies)
        elif isinstance(msg, dict) and (reply := server.handle(msg)):
            send(reply)
