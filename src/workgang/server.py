"""HTTP + WebSocket API and static frontend (Starlette)."""
from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import secrets
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocket, WebSocketDisconnect

from . import auth, evidence, lan, metrics, timeline
from .config import redact
from .engine import Engine
from .integration import INTEGRATION_ID, VERIFIED
from .models import InboxType, Mode, Status, normalise_sizing
from .profiles import effective as effective_security
from .pty_bridge import PtySession, takeover_command
from .webauth import COOKIE, WebAuth, clear_cookie_header, cookie_header, is_loopback, qr_svg

log = logging.getLogger("workgang.server")
STATIC = Path(__file__).parent / "static"
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".pytest_cache"}


def _json(data: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(json.loads(json.dumps(data, default=str)), status_code=status)


def _err(e: Exception, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": str(e)}, status_code=status)


# ---- request guard (cross-site requests and DNS rebinding) ----------------------------------------
LOOPBACK_NAMES = {"localhost", "127.0.0.1", "::1"}
VITE_DEV_PORT = 5173          # frontend/vite.config.ts: the dev server proxies /api and /ws here
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443}


def _host_port(netloc: str, scheme: str = "http") -> tuple[str, int | None] | None:
    """("host", port) from "host:port" / "[::1]:8765"; None when it can't be parsed."""
    try:
        parts = urlsplit(f"{scheme}://{netloc}")
        host = (parts.hostname or "").rstrip(".")
        port = parts.port or _DEFAULT_PORTS.get(scheme)
    except ValueError:
        return None
    return (host, port) if host else None


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


class RequestGuard:
    """Refuses requests a web page in your browser could forge, with or without a token.

    - Host header: only localhost, loopback and IP addresses, the bind host and `server.allowed_hosts`.
      A DNS-rebinding page reaches the server under its own domain name, so its requests fail here.
    - State-changing requests (anything but GET/HEAD/OPTIONS) and WebSocket upgrades: an `Origin`
      header must be the server's own origin (or the loopback origin of its port or the Vite dev server).
    - State-changing requests with a body must say `Content-Type: application/json`: a cross-site
      `text/plain` form or fetch, which needs no CORS preflight, is refused.
    - Client address (T109), when Workgang listens beyond loopback: loopback, private ranges and Tailscale's
      addresses only, or only `server.allowed_clients` when that is set.
    """

    def __init__(self, app: ASGIApp, allowed_hosts: set[str], allow_any_host: bool, origin_ports: set[int],
                 check_clients: bool = False, allowed_clients: list[Any] | None = None):
        self.app = app
        self.allowed_hosts = allowed_hosts
        self.allow_any_host = allow_any_host
        self.origin_ports = origin_ports
        self.check_clients = check_clients          # T109: on whenever Workgang listens beyond loopback
        self.allowed_clients = allowed_clients or []

    def problem(self, scope: Scope, headers: Headers) -> str | None:
        if self.check_clients or self.allowed_clients:
            client = scope.get("client")
            if client and (why := lan.client_problem(str(client[0]), self.allowed_clients)):
                return why
        host_header = headers.get("host", "")
        if host_header and not self.allow_any_host:
            hp = _host_port(host_header)
            if hp is None or not (_is_ip(hp[0]) or hp[0].lower() in self.allowed_hosts):
                return (f"Host {host_header!r} is not allowed. If you reach Workgang by this name, add it to "
                        "server.allowed_hosts in .workgang/config.toml.")
        websocket = scope["type"] == "websocket"
        method = scope.get("method", "GET")
        if not websocket and method in SAFE_METHODS:
            return None
        origin = headers.get("origin")
        if origin is not None and not self.origin_ok(origin, host_header):
            return f"cross-origin request refused (Origin {origin})"
        if not websocket and self.has_body(headers):
            ctype = headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return "state-changing requests must send Content-Type: application/json"
        return None

    def origin_ok(self, origin: str, host_header: str) -> bool:
        parts = urlsplit(origin)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            return False        # includes "null" (sandboxed frames, file:// pages)
        o = _host_port(parts.netloc, parts.scheme)
        if o is None:
            return False
        own = _host_port(host_header) if host_header else None
        if own is not None and o[0].lower() == own[0].lower() and o[1] == own[1]:
            return True         # same origin as the URL the request was sent to
        return o[0].lower() in LOOPBACK_NAMES and o[1] in self.origin_ports

    @staticmethod
    def has_body(headers: Headers) -> bool:
        if "transfer-encoding" in headers:
            return True
        try:
            return int(headers.get("content-length", "0") or 0) > 0
        except ValueError:
            return True

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        problem = self.problem(scope, Headers(scope=scope))
        if problem is None:
            await self.app(scope, receive, send)
            return
        log.warning("refused %s %s: %s", scope.get("method", "WS"), scope.get("path", ""), problem)
        if scope["type"] == "websocket":
            await WebSocket(scope, receive, send).close(code=4403, reason=problem[:120])
            return
        await JSONResponse({"error": problem}, status_code=403)(scope, receive, send)


def guard_settings(engine: Engine, host: str = "", port: int = 0) -> dict[str, Any]:
    """RequestGuard's arguments from the bind host/port and server.allowed_hosts."""
    host = str(host or engine.config.get("server.host", "127.0.0.1") or "")
    port = int(port or engine.config.get("server.port", 8765) or 8765)
    extra = engine.config.get("server.allowed_hosts", []) or []
    if isinstance(extra, str):
        extra = [extra]
    names = {str(x).strip().lower().rstrip(".") for x in extra if str(x).strip()}
    allowed = {*LOOPBACK_NAMES, *(n for n in names if n != "*")}
    if host and host not in ("0.0.0.0", "::"):
        allowed.add(host.strip("[]").lower())
    return {"allowed_hosts": allowed, "allow_any_host": "*" in names, "origin_ports": {port, VITE_DEV_PORT},
            "check_clients": not is_loopback(host.strip("[]") or "127.0.0.1"),
            "allowed_clients": lan.parse_clients(engine.config.get("server.allowed_clients", []))}


def make_webauth(engine: Engine) -> WebAuth:
    """Device sessions kept in the project's state.db (T107)."""
    return WebAuth(engine.store.path, idle_days=float(engine.config.get("server.session_idle_days", 14) or 14),
                   max_days=float(engine.config.get("server.session_max_days", 30) or 30))


def pairing_base_url(engine: Engine, host: str, port: int) -> str:
    """The address a phone uses: ``server.public_url``, else the bind address, else this machine's LAN address."""
    public = str(engine.config.get("server.public_url") or "").rstrip("/")
    if public:
        return public
    port = int(port or engine.config.get("server.port", 8765) or 8765)
    h = host or str(engine.config.get("server.host", "127.0.0.1") or "")
    if h in ("0.0.0.0", "::", ""):
        h = lan.primary_address() or "127.0.0.1"
    if ":" in h and not h.startswith("["):
        h = f"[{h}]"
    return f"http://{h}:{port}"


PAIR_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="referrer" content="no-referrer">
<title>Pair with Workgang</title><style>
body{font:17px/1.5 system-ui,sans-serif;background:#EEF1EC;color:#1D2B36;margin:0;padding:1.5rem;max-width:30rem}
h1{font-size:1.5rem;margin:0 0 .75rem}input{font:600 1.4rem/1 ui-monospace,monospace;letter-spacing:.15em;width:100%;
padding:.7rem;border:1px solid #C9D1CB;border-radius:6px;text-transform:uppercase;box-sizing:border-box}
button{font:600 1.05rem system-ui;margin-top:.75rem;width:100%;min-height:48px;border:0;border-radius:6px;
background:#1D2B36;color:#F8FAF7}.err{color:#C2402B}.muted{color:#6B7A80;font-size:.9rem}</style></head><body>
<h1>Pair this device with Workgang</h1>
<p>On the computer running Workgang, open <b>Settings &rarr; Pair a phone</b> and scan the QR code, or type the
8-character code here.</p>
<p class="err" id="err">__ERROR__</p>
<form id="f"><input id="code" autocomplete="one-time-code" autocapitalize="characters" maxlength="12"
aria-label="Pairing code" placeholder="ABCD2345"><button>Pair</button></form>
<p class="muted">Only pair on a network you trust. Plain HTTP on shared WiFi lets others read your traffic.</p>
<script>
document.getElementById('f').onsubmit = async (e) => {
  e.preventDefault();
  const r = await fetch('/pair', {method: 'POST', headers: {'content-type': 'application/json'},
    body: JSON.stringify({code: document.getElementById('code').value})});
  if (r.ok) { location.replace('/#/inbox'); return; }
  let m = 'That code did not work.'; try { m = (await r.json()).error || m; } catch (_) {}
  document.getElementById('err').textContent = m;
};
</script></body></html>"""


# ---- the four kinds of evidence (T20; design .workgang/reviews/T18.md section 4) ----------------------------------
# A task is done only after several independent things said yes. The UI shows each one apart rather than one "done":
#   task        the task gate (rebase, scope, gate.commands, acceptance command checks) on the task's own SHA
#   integration the integration gate (gate.integration_commands) on a candidate: main + one or more tasks (T19)
#   review      the independent reviewer agent (gate.reviewer) on the task's diff
#   human       a person's verdict on the task's human acceptance checks (T13/T16)
# Each gate's ``state``: off (does not apply), none (not run yet), queued/held/running, passed, failed, skipped
# (the integration stage was on but the task landed without a candidate: a docs-only change, say).
_OP_RUNNING = {"QUEUED", "PREPARING", "REBASING", "VALIDATING", "MAIN_MOVED"}
_OP_PASSED = {"AWAITING_CHECKS", "AWAITING_INTEGRATION", "ROLLBACK_POINT_CREATED", "LANDING", "LANDED", "PUSHING",
              "PR_OPENING", "AWAITING_PR", "SYNCING_MAIN", "COMPLETED"}
_OP_OPEN_INTEGRATION = {"QUEUED", "BUILDING", "VALIDATING", "MAIN_MOVED", "ROLLBACK_POINT_CREATED", "LANDING",
                        "LANDED"}
_CANDIDATE_FILES_MAX = 50


def _integration_log_dir(engine: Engine, op_id: str) -> Path:
    """``.workgang/evidence/integration/M<n>/`` (without creating it, unlike ``Integrator.log_dir``)."""
    return engine.fdir / evidence.EVIDENCE_DIR / "integration" / op_id


def _gate_failed_stage(engine: Engine, op: dict[str, Any]) -> str:
    for ev in reversed(engine.store.merge_op_events(op["id"])):
        if ev["type"] == "gate_failed":
            return str(ev["data"].get("stage") or "")
    return ""


def _latest_task_op(ops: list[dict[str, Any]]) -> dict[str, Any] | None:
    mine = [o for o in ops if o["kind"] not in ("rollback", "integration")]
    return mine[-1] if mine else None


def candidate_view(engine: Engine, op: dict[str, Any], *, full: bool = True) -> dict[str, Any]:
    """One integration candidate (an integration merge op): its tasks, SHAs, kept branch and logs, and the command
    that opens it in a scratch worktree. ``full`` adds what needs git or the file system."""
    rel = f".workgang/{evidence.EVIDENCE_DIR}/integration/{op['id']}"
    branch = op["candidate_branch"] or engine.git.integration_branch(op["id"])
    view: dict[str, Any] = {
        "id": op["id"], "state": op["state"], "error_class": op["error_class"] or "",
        "created_at": op["created_at"], "finished_at": op["finished_at"],
        "main": op["expected_old"] or op["base_sha"] or "", "candidate_sha": op["candidate_sha"] or "",
        "branch": branch, "log_dir": rel,
        "tasks": [{"task_id": r["task_id"], "position": r["position"], "status": r["status"],
                   "validated_sha": r["validated_sha"], "tip_sha": r["tip_sha"]}
                  for r in engine.store.op_tasks(op["id"])],
    }
    if not full:
        return view
    folder = _integration_log_dir(engine, op["id"])
    files = sorted(p.name for p in folder.iterdir() if p.is_file()) if folder.is_dir() else []
    failing: list[dict[str, Any]] = []
    if "candidate.json" in files:
        try:
            failing = json.loads((folder / "candidate.json").read_text(encoding="utf-8")).get("failing") or []
        except (OSError, ValueError):
            failing = []
    exists = bool(op["candidate_branch"]) and engine.git.ref_exists(f"refs/heads/{branch}")
    view.update({
        "branch_exists": exists, "files": files[:_CANDIDATE_FILES_MAX], "candidate_json": "candidate.json" in files,
        "failing": failing, "error": (op["error"] or "")[-4000:],
        "inspect": f"git worktree add --detach ../{op['id'].lower()}-inspect {branch}" if exists else "",
    })
    return view


def _task_gate(engine: Engine, op: dict[str, Any] | None, link: dict[str, Any] | None, full: bool) -> dict[str, Any]:
    if op is None:
        return {"state": "none"}
    st = op["state"]
    view: dict[str, Any] = {"state": "none", "op_id": op["id"], "sha": op["validated_sha"] or "", "stage": "",
                            "landed_sha": "", "evidence_applies": None}
    reached_queue = int(op.get("integration_seq") or 0) > 0
    if st in _OP_RUNNING:
        view["state"] = "running"
    elif st in _OP_PASSED:
        view["state"] = "passed" if op["validated_sha"] else "none"
    elif st == "ABORTED":
        view["state"] = "passed" if reached_queue else "none"
    else:   # FAILED_*: the task gate failed, unless the failure came from the integration stage after it passed
        stage = _gate_failed_stage(engine, op)
        if reached_queue or stage == "integration":
            view["state"] = "passed"
        else:
            view.update(state="failed", stage=stage or str(op["error_class"] or "").lower())
            if full:
                view["error"] = (op["error"] or "")[-4000:]
    if link is not None and link["status"] == "landed":   # landed inside a candidate, maybe as a cherry-pick
        view["landed_sha"] = link["tip_sha"]
        view["evidence_applies"] = bool(link["patch_id"]) and link["patch_id"] == link["task_patch_id"]
    elif op["landed_sha"] or op["pr_merge_sha"]:
        view["landed_sha"] = op["landed_sha"] or op["pr_merge_sha"]
        view["evidence_applies"] = True if op["landed_sha"] == op["validated_sha"] else None
    return view


def _integration_gate(engine: Engine, task_id: str, op: dict[str, Any] | None, links: list[dict[str, Any]],
                      full: bool) -> dict[str, Any]:
    store = engine.store
    enabled = engine.integrator.enabled()
    int_ops = {lk["op_id"]: store.merge_op(lk["op_id"]) for lk in links}
    failed = [o for o in dict.fromkeys(lk["op_id"] for lk in links)
              if (x := int_ops.get(o)) is not None and x["finished_at"] and x["state"] != "COMPLETED"
              and x["kind"] == "integration"]
    view: dict[str, Any] = {"state": "none" if enabled else "off", "enabled": enabled, "op_id": "",
                            "candidate_sha": "", "position": 0, "failed_candidates": failed}
    if op is None:
        return view
    link = next((lk for lk in reversed(links) if lk["task_op_id"] == op["id"]), None)
    iop = int_ops.get(link["op_id"]) if link else None
    inline = [r for r in store.evidence(task_id) if r.get("stage") == "integration" and r["op_id"] == op["id"]]
    st = op["state"]
    if st == "AWAITING_INTEGRATION":
        if iop is not None and not iop["finished_at"] and link is not None and link["status"] in ("included", "landed"):
            view.update(state="running", op_id=iop["id"], candidate_sha=iop["candidate_sha"] or "",
                        step=iop["state"])
        elif op["held"]:
            view.update(state="held")
        else:
            view.update(state="queued", position=engine.integrator.position(task_id),
                        paused=engine.integrator.paused())
    elif link is not None and link["status"] == "landed" and iop is not None:
        view.update(state="passed", op_id=iop["id"], candidate_sha=iop["candidate_sha"] or "",
                    batch_size=len(store.op_tasks(iop["id"])))
    elif inline:   # pull request mode: the checks ran on main + the task before the push (T18 decision 5)
        bad = [r for r in inline if r["status"] != evidence.PASSED]
        view.update(state="failed" if bad else "passed", op_id=op["id"], candidate_sha=inline[-1]["sha"])
    elif st.startswith("FAILED") and (link is not None and link["status"] == "failed"
                                      or _gate_failed_stage(engine, op) == "integration"):
        view.update(state="failed", op_id=link["op_id"] if link else op["id"],
                    candidate_sha=(iop or {}).get("candidate_sha") or "")
    elif st in _OP_PASSED and st != "AWAITING_CHECKS" and int(op.get("integration_seq") or 0) == 0 and enabled:
        view["state"] = "skipped"
    if full:
        chosen = view["op_id"]
        view["checks"] = [{"evidence_id": r["id"], "check_id": r["check_id"], "command": r["command"],
                           "status": r["status"], "sha": r["sha"], "exit_code": r["exit_code"],
                           "log_path": r["log_path"], "finished_at": r["finished_at"]}
                          for r in store.evidence(task_id) if r.get("stage") == "integration" and chosen
                          and r["op_id"] == chosen]
        view["failed_candidates"] = [candidate_view(engine, int_ops[o]) for o in failed if int_ops.get(o)]
    return view


def _review_gate(engine: Engine, t: Any, full: bool, events: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    if not engine.reviewer_applies(t):
        return {"state": "off"}
    view: dict[str, Any] = {"state": "none"}
    runs = [r for r in engine.store.runs(limit=50, task_id=t.id) if r.get("kind") == "reviewer"]
    if runs:   # newest first
        res = str(runs[0].get("result") or "")
        view["state"] = {"running": "running", "review_approve": "passed",
                         "review_changes": "failed"}.get(res, "failed" if res else "none")
        view["at"] = runs[0].get("ended_at") or runs[0].get("started_at")
        if res not in ("running", "review_approve", "review_changes"):
            view["note"] = f"the reviewer session ended without a verdict ({res})"
    if full:
        done = [e for e in (events if events is not None else engine.store.events(t.id))
                if e["type"] == "reviewer" and e["data"].get("state") == "done"]
        if done:
            view["comments"] = str(done[-1]["data"].get("comments") or "")[-4000:]
    return view


def _human_gate(report: dict[str, Any] | None) -> dict[str, Any]:
    human = [c for c in (report or {}).get("checks", []) if c["kind"] == "human"]
    if not human:
        return {"state": "off"}
    req = [c for c in human if c["required"]] or human
    if any(c["outcome"] == "failed" for c in req):
        state = "failed"
    elif all(c["outcome"] in (evidence.PASSED, evidence.WAIVED) for c in req):
        state = "passed"
    else:
        state = "pending"
    return {"state": state, "total": len(human), "ok": sum(c["outcome"] in (evidence.PASSED, evidence.WAIVED)
                                                           for c in human),
            "waived": sum(c["outcome"] == evidence.WAIVED for c in human),
            "awaiting_human": sum(c["state"] == "awaiting_human" for c in human),
            "checks": [{"id": c["id"], "state": c["state"], "required": c["required"]} for c in human]}


def task_gates(engine: Engine, t: Any, *, full: bool = False, report: dict[str, Any] | None = None,
               ops: list[dict[str, Any]] | None = None, events: list[dict[str, Any]] | None = None
               ) -> dict[str, Any]:
    """The four kinds of evidence for task ``t`` (see above). ``full`` (the task page) adds error text, the
    integration checks behind the verdict and each failed candidate with its branch and logs."""
    ops = engine.store.merge_ops(t.id) if ops is None else ops
    op = _latest_task_op(ops)
    links = engine.store.task_op_links(t.id)
    link = next((lk for lk in reversed(links) if op is not None and lk["task_op_id"] == op["id"]), None)
    if report is None and any(c.get("kind") == "human" for c in (t.acceptance or [])):
        report = evidence.task_report(engine, t)
    return {"task": _task_gate(engine, op, link, full),
            "integration": _integration_gate(engine, t.id, op, links, full),
            "review": _review_gate(engine, t, full, events),
            "human": _human_gate(report)}


def integration_overview(engine: Engine) -> dict[str, Any]:
    """The integration stage at a glance: settings, the queue, the open candidate and the failed candidates kept
    for inspection (newest first)."""
    integ = engine.integrator
    ops = [o for o in engine.store.merge_ops(INTEGRATION_ID) if o["kind"] == "integration"]
    open_op = next((o for o in ops if not o["finished_at"]), None)
    failed = sorted((o for o in ops if o["finished_at"] and o["state"] != "COMPLETED"),
                    key=lambda o: o["created_at"] or 0, reverse=True)
    cfg = engine.config
    days, keep = cfg.get("gate.integration_keep_days"), cfg.get("gate.integration_keep_failed")
    return {
        "enabled": integ.enabled(), "commands": integ.commands(), "batch_max": integ.batch_max(),
        "on_batch_failure": str(cfg.get("gate.integration_on_batch_failure") or "split"),
        "keep_days": 14 if days is None else days, "keep_failed": 10 if keep is None else keep,
        "paused": integ.paused(), "verified_sha": str(engine.store.get_setting(VERIFIED) or ""),
        "queue": [{"task_id": q["task_id"], "position": i, "validated_sha": q["validated_sha"] or "",
                   "single_only": bool(q["single_only"])} for i, q in enumerate(integ.queue(), 1)],
        "held": [q["task_id"] for q in engine.store.merge_ops(open_only=True)
                 if q["state"] == "AWAITING_INTEGRATION" and q["held"]],
        "open": candidate_view(engine, open_op, full=False) if open_op else None,
        "failed": [candidate_view(engine, o) for o in failed],
        "landed": len([o for o in ops if o["state"] == "COMPLETED"]),
    }


def create_app(engine: Engine, token: str = "", start_engine: bool = True, host: str = "",
               port: int = 0, control_key: str = "", webauth: WebAuth | None = None) -> Starlette:
    """``token`` guards every API call. ``control_key`` (T34; ``workgang serve`` makes a fresh one each run and
    puts it in the URL it prints) guards the calls that change something and the terminal, so a session's own
    commands can't approve its permission requests or waive its checks: sessions never get the key. A device
    session cookie (T107) counts as both: only a person who paired, or opened the printed URL, has one."""
    subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
    loop_holder: dict[str, asyncio.AbstractEventLoop] = {}

    def on_event(_type: str, payload: dict[str, Any]) -> None:
        loop = loop_holder.get("loop")
        if not loop:
            return
        for q in list(subscribers):
            loop.call_soon_threadsafe(q.put_nowait, payload)

    engine.store.listeners.append(on_event)

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette):
        loop_holder["loop"] = asyncio.get_running_loop()
        if start_engine:
            engine.start_background()
        yield
        await engine.shutdown()

    # ---- auth -------------------------------------------------------------------------------
    # With a token, every API call needs it (header, or ?token= for one more release) or a device session
    # cookie (T107). Pairing and the pairing page are open: the code is the credential.
    wa = webauth or make_webauth(engine)
    wa.on_lockout = lambda address: engine.store.emit("pairing_lockout", {"address": address})

    def on_new_device(sess: Any) -> None:
        """A new device signed in: an event, and a push to your other devices (T108)."""
        engine.store.emit("device_paired", {"session": sess.id, "name": sess.name, "address": sess.last_address})
        if engine.notifier.enabled():
            engine.notifier.notify("device", "", {}, head=f"Workgang: new device signed in ({sess.name})",
                                   detail=f"From {sess.last_address}. Not you? Sign it out in Settings.")

    wa.on_new_device = on_new_device
    OPEN_PATHS = {"/api/pair"}

    def client_address(conn: Request | WebSocket) -> str:
        return conn.client.host if conn.client else ""

    def session_of(conn: Request | WebSocket) -> Any:
        return wa.check(conn.cookies.get(COOKIE, ""), client_address(conn))

    def is_desktop(conn: Request | WebSocket) -> bool:
        """The computer running Workgang: a loopback client that isn't a paired device (T103 section 2)."""
        sess = getattr(conn.state, "session", None) if hasattr(conn, "state") else None
        if sess is None:
            sess = session_of(conn)
        return is_loopback(client_address(conn)) and (sess is None or sess.kind != "paired")

    def token_ok(supplied: str) -> bool:
        return bool(token and supplied and secrets.compare_digest(supplied, token))

    class TokenAuth(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next):
            request.state.session = session_of(request)
            if token and request.url.path.startswith("/api") and request.url.path not in OPEN_PATHS:
                supplied = request.headers.get("x-workgang-token") or request.query_params.get("token") \
                    or request.cookies.get("workgang_token")
                if request.state.session is None and not token_ok(supplied or ""):
                    return JSONResponse({"error": "unauthorised"}, status_code=401)
            elif control_key and request.url.path.startswith("/api") and request.method not in SAFE_METHODS \
                    and request.state.session is None and request.url.path not in OPEN_PATHS:
                supplied = request.headers.get("x-workgang-token") or request.query_params.get("token") or ""
                if not supplied or not secrets.compare_digest(supplied, control_key):
                    return JSONResponse({"error": "this request needs the control key in the URL `workgang serve` "
                                                  "printed: open that URL (the page then sends it)"}, status_code=401)
            return await call_next(request)

    def ws_session(ws: WebSocket, changes: bool = False) -> tuple[bool, Any]:
        sess = session_of(ws)
        if sess is not None:
            return True, sess
        key = token or (control_key if changes else "")
        if not key:
            return True, None
        supplied = ws.query_params.get("token") or (ws.cookies.get("workgang_token") if token else "") or ""
        return bool(supplied) and secrets.compare_digest(supplied, key), None

    def ws_ok(ws: WebSocket, changes: bool = False) -> bool:
        return ws_session(ws, changes)[0]

    def secure(r: Request) -> bool:
        return r.url.scheme == "https"

    def session_response(data: dict[str, Any], secret: str, r: Request, status: int = 200) -> JSONResponse:
        resp = JSONResponse(data, status_code=status)
        resp.headers["set-cookie"] = cookie_header(secret, wa.max_s, secure(r))
        resp.headers["cache-control"] = "no-store"
        return resp

    def revoked(session_id: str) -> None:
        """Close the event streams of a revoked session (they re-check nothing on their own)."""
        loop = loop_holder.get("loop")
        for q in list(subscribers):
            if loop:
                loop.call_soon_threadsafe(q.put_nowait, {"type": "_revoked", "session": session_id})

    async def pair(r: Request) -> Response:
        """GET /pair?code=… (the QR link) or POST /pair {"code"} (the typed code): a device session."""
        addr, ua = client_address(r), r.headers.get("user-agent", "")
        if r.method == "GET":
            code = r.query_params.get("code", "")
            if not code:
                return pair_page("")
        else:
            try:
                code = str((await r.json()).get("code") or "")
            except (ValueError, AttributeError):
                code = ""
        try:
            got = wa.redeem(code, addr, ua)
        except PermissionError as e:
            return pair_page(str(e), 429) if r.method == "GET" else _err(e, 429)
        if got is None:
            msg = "That pairing code is wrong, used or expired. Make a new one on the computer running Workgang."
            return pair_page(msg, 403) if r.method == "GET" else _err(ValueError(msg), 403)
        secret, sess = got
        if r.method == "GET":       # leave the address bar (and history) with a clean URL
            resp: Response = Response(status_code=303, headers={"location": "/#/inbox"})
            resp.headers["set-cookie"] = cookie_header(secret, wa.max_s, secure(r))
            resp.headers["cache-control"] = "no-store"
            resp.headers["referrer-policy"] = "no-referrer"
            return resp
        return session_response({"ok": True, "device": sess.to_dict()}, secret, r)

    def pair_page(error: str, status: int = 200) -> HTMLResponse:
        import html as _html
        return HTMLResponse(PAIR_PAGE.replace("__ERROR__", _html.escape(error)), status_code=status,
                            headers={"cache-control": "no-store", "referrer-policy": "no-referrer"})

    async def new_pairing(r: Request) -> Response:
        if not is_desktop(r):
            return _err(PermissionError("Pairing a new device is only possible on the computer running Workgang."),
                        403)
        p = wa.new_pairing()
        url = f"{pairing_base_url(engine, host, port)}/pair?code={p.code}"
        bind = host or str(engine.config.get("server.host", "127.0.0.1") or "")
        reachable = bool(engine.config.get("server.public_url")) or not is_loopback(bind or "127.0.0.1")
        return JSONResponse({"url": url, "short": p.short, "expires_at": p.expires_at, "qr_svg": qr_svg(url),
                             "pair_page": f"{pairing_base_url(engine, host, port)}/pair", "reachable": reachable},
                            headers={"cache-control": "no-store"})

    async def browser_session(r: Request) -> Response:
        """Exchange the server token (header) for a cookie, so a page opened with ?token= can drop it."""
        supplied = r.headers.get("x-workgang-token") or ""
        key_ok = bool(control_key and supplied and secrets.compare_digest(supplied, control_key))
        if not (token_ok(supplied) or key_ok):
            return _err(PermissionError("send the server token in X-Workgang-Token"), 401)
        current = r.state.session
        if current is not None:
            return JSONResponse({"ok": True, "device": current.to_dict()})
        secret, sess = wa.create_session("paired" if not is_loopback(client_address(r)) else "browser",
                                         client_address(r), r.headers.get("user-agent", ""))
        return session_response({"ok": True, "device": sess.to_dict()}, secret, r)

    async def devices(r: Request) -> Response:
        cur = r.state.session
        return _json({"current": cur.id if cur else "", "desktop": is_desktop(r),
                      "devices": [x.to_dict() for x in wa.sessions()], "lockouts": wa.lockouts[-10:]})

    async def device_action(r: Request) -> Response:
        sid, action = r.path_params["id"], r.path_params["action"]
        cur = r.state.session
        own = cur is not None and cur.id == sid
        if not own and not is_desktop(r):
            return _err(PermissionError("Other devices can only be changed on the computer running Workgang."), 403)
        if action == "revoke":
            if not wa.revoke(sid):
                return _err(KeyError(f"no signed-in device {sid}"), 404)
            revoked(sid)
            engine.store.emit("device_revoked", {"session": sid})
            resp = JSONResponse({"ok": True})
            if own:
                resp.headers["set-cookie"] = clear_cookie_header(secure(r))
            return resp
        if action == "rename":
            try:
                ok = wa.rename(sid, (await r.json()).get("name", ""))
            except ValueError as e:
                return _err(e)
            return _json({"ok": ok}) if ok else _err(KeyError(sid), 404)
        return _err(ValueError(f"unknown action {action}"), 404)

    async def revoke_others(r: Request) -> Response:
        if not is_desktop(r) and r.state.session is None:
            return _err(PermissionError("not signed in"), 403)
        keep = r.state.session.id if r.state.session else ""
        gone = [x.id for x in wa.sessions() if x.id != keep]
        n = wa.revoke_all_except(keep)
        for sid in gone:
            revoked(sid)
        engine.store.emit("device_revoked", {"sessions": gone})
        return _json({"ok": True, "revoked": n})

    # ---- who answered, and what stays on the desktop (T108, T103 section 2) ---------------------
    def device(r: Request) -> Any:
        """The paired device making this request, or None (the desktop, a desktop browser, a script)."""
        sess = r.state.session
        return sess if sess is not None and sess.kind == "paired" else None

    def stamp(r: Request, body: dict[str, Any], action: str, task_id: str = "", item: int | None = None) -> None:
        """Record the device on an answer: ``by`` says "<person> from <device>", and a ``device_action`` event
        puts it on the task's timeline."""
        dev = device(r)
        if dev is None:
            return
        body["by"] = f"{engine._person(body.get('by'))} from {dev.name}"
        body["device"] = {"id": dev.id, "name": dev.name}
        engine.store.emit("device_action", {"action": action, "device": dev.name, "session": dev.id,
                                            **({"item": item} if item is not None else {})},
                          task_id=task_id or None, actor="user")

    def desktop_only(r: Request, what: str) -> Response | None:
        """Refuse ``what`` for a paired device. The desktop, its browsers and scripts holding the token keep it."""
        if device(r) is None:
            return None
        return _err(PermissionError(f"{what} is only available on the computer running Workgang."), 403)

    # ---- state ------------------------------------------------------------------------------
    # ---- agent capabilities (T42: the UI shows unavailable features rather than silently degrading) -----------
    def caps_view(caps: Any) -> dict[str, Any] | None:
        """A backend's capabilities for the UI: every field, plus the features it lacks and why that matters."""
        from .doctor import capability_gaps
        return None if caps is None else {**caps.as_dict(), "unavailable": capability_gaps(caps)}

    def agent_caps(agent: Any) -> Any:
        """``engine.capabilities_for`` that never breaks a page: a profile that can't be built counts as unknown."""
        try:
            return engine.capabilities_for(agent)
        except (ValueError, TypeError, KeyError):
            return None

    def agents_payload() -> dict[str, Any]:
        """Configured agents (the default backend, each ``[agents.<name>]`` profile, the reviewer) with their
        capabilities, as the engine resolves them."""
        from .runner import default_backend_name
        from .runner.capabilities import FIELDS
        default = default_backend_name(engine.config)
        profiles = [n for n, p in (engine.config.get("agents") or {}).items() if isinstance(p, dict)]
        rows: list[dict[str, Any]] = []
        if default not in profiles:
            rows.append({"name": default, "key": "", "profile": False, "default": True,
                         "capabilities": caps_view(agent_caps(""))})
        for n in profiles:
            caps = agent_caps(n)
            rows.append({"name": n, "key": n, "profile": True, "default": n == default,
                         "capabilities": caps_view(caps), "error": "" if caps else f"agent '{n}' can't be built"})
        reviewer: dict[str, Any] = {"name": str(engine.config.get("gate.reviewer_agent") or "").strip() or default,
                                    "on": bool(engine.config.get("gate.reviewer")), "error": ""}
        try:
            engine.reviewer_backend()
        except (ValueError, TypeError, KeyError) as e:
            reviewer["error"] = str(e)
        return {"default": default, "reviewer": reviewer, "agents": rows,
                "fields": {k: {"meaning": m.replace("**", ""), "effect": e} for k, (m, e) in FIELDS.items()}}

    def snapshot() -> dict[str, Any]:
        snap = evidence.add_summaries(engine, engine.snapshot())
        # capabilities of each agent a task names ("" = the default backend), for take-over links outside the task page
        keys = {""} | {str(t.get("agent") or "") for t in snap.get("tasks", [])}
        snap["agent_capabilities"] = {k: caps_view(agent_caps(k)) for k in sorted(keys)}
        # the four kinds of evidence (T20), for tasks that reached a gate or have a reviewer or human checks
        by_task: dict[str, list[dict[str, Any]]] = {}
        for op in engine.store.merge_ops():
            by_task.setdefault(op["task_id"], []).append(op)
        for d in snap.get("tasks", []):
            t = engine.store.task(d["id"])
            if t is None:
                continue
            ops = by_task.get(t.id, [])
            if not (ops or engine.reviewer_applies(t) or any(c.get("kind") == "human" for c in t.acceptance or [])):
                continue
            try:
                d["gates"] = task_gates(engine, t, ops=ops)
            except Exception:  # noqa: BLE001 - one odd task must not break the board
                log.exception("gates for %s", t.id)
        snap["integration"] = {"enabled": engine.integrator.enabled(),
                               "failed": sum(1 for o in by_task.get(INTEGRATION_ID, [])
                                             if o["kind"] == "integration" and o["finished_at"]
                                             and o["state"] != "COMPLETED"),
                               "queued": len(engine.integrator.queue()) if engine.integrator.enabled() else 0,
                               "paused": engine.integrator.paused() if engine.integrator.enabled() else False}
        return snap

    async def agents(_r: Request) -> Response:
        return _json(agents_payload())

    async def state(_r: Request) -> Response:
        return _json(snapshot())

    async def activity(_r: Request) -> Response:
        return _json(engine.store.recent_events(100))

    async def task_detail(r: Request) -> Response:
        try:
            d = engine.task_detail(r.path_params["id"])
        except KeyError as e:
            return _err(e, 404)
        t = engine.store.task(r.path_params["id"])
        d["acceptance"] = evidence.task_report(engine, t) if t is not None else None
        d["capabilities"] = caps_view(agent_caps(t)) if t is not None else None
        if t is not None:
            d["gates"] = task_gates(engine, t, full=True, report=d["acceptance"], events=d["events"])
            d["security"] = effective_security(engine, t)    # T35: env var names only, never values
        return _json(d)

    async def integration(_r: Request) -> Response:
        return _json(integration_overview(engine))

    async def integration_file(r: Request) -> Response:
        """A file kept with an integration candidate: a check's log or ``candidate.json``."""
        op_id, name = r.path_params["op"], r.path_params["name"]
        op = engine.store.merge_op(op_id)
        folder = _integration_log_dir(engine, op_id).resolve() if op and op["kind"] == "integration" else None
        path = (folder / name).resolve() if folder else None
        if path is None or path.parent != folder or not path.is_file():
            return _err(KeyError(f"no file {name} for candidate {op_id}"), 404)
        return PlainTextResponse(path.read_text(encoding="utf-8", errors="replace"))

    async def evidence_log(r: Request) -> Response:
        """The full log of one evidence row (T15 keeps it in the gitignored ``.workgang/evidence/``)."""
        tid = r.path_params["id"]
        row = next((x for x in engine.store.evidence(tid) if x["id"] == r.path_params["eid"]), None)
        if row is None:
            return _err(KeyError(f"no evidence {r.path_params['eid']} for {tid}"), 404)
        root = (engine.repo / ".workgang" / evidence.EVIDENCE_DIR).resolve()
        path = (engine.repo / row["log_path"]).resolve() if row["log_path"] else None
        if path is None or not path.is_relative_to(root) or not path.is_file():
            # no log file (a person's verdict, or a log that could not be written): the inline tail is all there is
            return PlainTextResponse(row["output"] or "")
        return PlainTextResponse(path.read_text(encoding="utf-8", errors="replace"))

    async def task_events(r: Request) -> Response:
        after = int(r.query_params.get("after", 0))
        return _json(engine.store.events(r.path_params["id"], after=after))

    async def task_timeline(r: Request) -> Response:
        """The task's timeline from the event log; ``?export=1`` gives the redacted JSON export instead
        (``include_prompts=1`` keeps prompt bodies, secrets still redacted), ``?all=1`` adds the transcript."""
        tid = r.path_params["id"]
        if engine.store.task(tid) is None:
            return _err(KeyError(tid), 404)
        q = r.query_params
        flag = lambda name: q.get(name, "") in ("1", "true", "yes")   # noqa: E731
        if flag("export"):
            current = getattr(engine.store.redactor, "redactor", None)
            doc = await asyncio.to_thread(timeline.export, engine.store, tid, prompts=flag("include_prompts"),
                                          redactor=current() if current else None)
            return JSONResponse(doc, headers={"content-disposition": f'attachment; filename="{tid}-events.json"'})
        records = await asyncio.to_thread(timeline.timeline, engine.store, tid, transcript=flag("all"),
                                          after=int(q.get("after", 0) or 0))
        return _json({"task_id": tid, "events": records})

    async def task_diff(r: Request) -> Response:
        tid = r.path_params["id"]
        text = await asyncio.to_thread(engine.git.diff, tid)
        return PlainTextResponse(text)

    async def review_doc(r: Request) -> Response:
        try:
            return PlainTextResponse(engine.read_review(r.path_params["id"], r.query_params["path"]))
        except (FileNotFoundError, KeyError) as e:
            return _err(e, 404)

    # ---- creation & edits -------------------------------------------------------------------
    async def create_goal(r: Request) -> Response:
        b = await r.json()
        try:
            g = engine.create_goal(b["title"], b.get("body", ""), auto_plan=b.get("auto_plan", True))
        except (KeyError, ValueError) as e:
            return _err(e)
        return _json(g.to_dict(), 201)

    async def create_plan(r: Request) -> Response:
        b = await r.json()
        try:
            p = engine.create_plan(b["goal_id"], b["title"], b.get("body", ""), b.get("with_planner", True),
                                   scope=b.get("scope"))
        except (KeyError, ValueError) as e:
            return _err(e)
        return _json(p.to_dict(), 201)

    async def create_task(r: Request) -> Response:
        b = await r.json()
        try:
            t = engine.create_task(b["plan_id"], b["title"], b.get("kind", "build"), b.get("body", ""),
                                   b.get("depends_on", []), float(b.get("estimate", 1.0)), int(b.get("priority", 0)),
                                   scope=b.get("scope"), model=str(b.get("model") or ""),
                                   effort=str(b.get("effort") or ""), agent=str(b.get("agent") or ""),
                                   acceptance=b.get("acceptance"), sizing=normalise_sizing(b))
        except (KeyError, ValueError) as e:
            return _err(e)
        return _json(t.to_dict(), 201)

    async def edit_plan(r: Request) -> Response:
        b = await r.json()
        try:
            p = engine.edit_plan(r.path_params["id"], **b)
        except (KeyError, ValueError) as e:
            return _err(e)
        return _json(p.to_dict())

    async def edit_task(r: Request) -> Response:
        b = await r.json()
        try:
            t = engine.edit_task(r.path_params["id"], **b)
        except (KeyError, ValueError) as e:
            return _err(e)
        return _json(t.to_dict())

    async def task_action(r: Request) -> Response:
        b = await r.json()
        stamp(r, b, f"task {b.get('action', '')}", task_id=r.path_params["id"])
        try:
            t = await engine.task_action(r.path_params["id"], b["action"], b.get("text", ""))
        except (KeyError, ValueError) as e:
            return _err(e)
        return _json(t.to_dict())

    async def waive_check(r: Request) -> Response:
        """A person waives one acceptance check (T16): ``{"reason": "...", "by": "..."}``; the reason is mandatory."""
        b = await r.json()
        stamp(r, b, f"waived check {r.path_params['check']}", task_id=r.path_params["id"])
        try:
            row = await engine.waive_check(r.path_params["id"], r.path_params["check"], str(b.get("reason", "")),
                                           by=b.get("by", ""))
        except KeyError as e:
            return _err(e, 404)
        except ValueError as e:
            return _err(e)
        t = engine.store.task(r.path_params["id"])
        return _json({"ok": True, "waiver": row, "acceptance": engine.acceptance_status(r.path_params["id"]),
                      "report": evidence.task_report(engine, t) if t is not None else None})

    async def send_message(r: Request) -> Response:
        b = await r.json()
        try:
            how = engine.send_message(r.path_params["id"], str(b.get("text", "")))
        except (KeyError, ValueError) as e:
            return _err(e)
        return _json({"delivery": how})

    async def broadcast(r: Request) -> Response:
        b = await r.json()
        try:
            sent = engine.broadcast(str(b.get("text", "")), b.get("task_ids") or None)
        except (KeyError, ValueError) as e:
            return _err(e)
        return _json({"sent": sent})

    async def notes(r: Request) -> Response:
        return _json(engine.store.notes(task_id=r.query_params.get("task"), plan_id=r.query_params.get("plan"),
                                        limit=int(r.query_params.get("limit", 300))))

    async def doctor(_r: Request) -> Response:
        from .doctor import run_checks
        checks = await asyncio.to_thread(run_checks, engine.repo, engine.config)
        return _json([c.to_dict() for c in checks])

    async def poll_prs(_r: Request) -> Response:
        await engine.poll_prs(force=True)
        return _json({"ok": True})

    async def add_comment(r: Request) -> Response:
        b = await r.json()
        return _json(engine.store.add_comment(r.path_params["id"], b.get("body", ""), b.get("quote", "")), 201)

    # ---- inbox ------------------------------------------------------------------------------
    def inbox_rows(items: list[Any]) -> list[dict[str, Any]]:
        tasks = {t.id: t for t in engine.store.tasks()}
        triage = engine.inbox_triage()
        groups = engine.store.inbox_link_groups()
        out = []
        for i in items:
            d = i.to_dict()
            t = tasks.get(i.task_id)
            d["task"] = {"id": t.id, "title": t.title, "kind": str(t.kind), "status": str(t.status)} if t else None
            d["triage"] = triage.get(i.id)
            g = groups.get(i.id, 0)
            d["link_group"] = g
            d["links"] = sorted(x for x, xg in groups.items() if g and xg == g and x != i.id)
            if i.open and i.type == InboxType.REVIEW and i.payload.get("drafts"):
                # T23: the proposed tasks as they stand, so a person can accept, edit or reject each one
                d["draft_tasks"] = [{k: getattr(dt, k) if k not in ("kind", "status") else str(getattr(dt, k))
                                     for k in ("id", "title", "kind", "status", "body", "depends_on", "estimate",
                                               "scope")}
                                    for dt in (tasks.get(x) for x in i.payload["drafts"])
                                    if dt is not None and dt.status == Status.DRAFT]
            out.append(d)
        return out

    async def inbox(r: Request) -> Response:
        open_only = r.query_params.get("all") is None
        return _json(inbox_rows(engine.store.inbox(open_only=open_only)))

    async def inbox_item(r: Request) -> Response:
        """One item, open or answered: what a phone opens from a notification (`#/inbox/<id>`, T105)."""
        iid = int(r.path_params["id"])
        item = engine.store.inbox_item(iid)
        if item is None:
            return _err(KeyError(f"no inbox item {iid}"), 404)
        return _json(inbox_rows([item])[0])

    async def link_inbox(r: Request) -> Response:
        b = await r.json()
        try:
            group = engine.link_inbox([int(x) for x in b.get("items") or []])
        except (KeyError, ValueError, TypeError) as e:
            return _err(e)
        return _json({"ok": True, "items": group})

    async def unlink_inbox(r: Request) -> Response:
        try:
            rest = engine.unlink_inbox(int(r.path_params["id"]))
        except KeyError as e:
            return _err(e, 404)
        return _json({"ok": True, "items": rest})

    async def respond(r: Request) -> Response:
        b = await r.json()
        # "apply_to" (linked items the user selected and confirmed) and "standing" (text for
        # context/standing.md) ride along with the answer; the rest of the body is the response.
        apply_to = b.pop("apply_to", None) or []
        standing = str(b.pop("standing", "") or "")
        iid = int(r.path_params["id"])
        item = engine.store.inbox_item(iid)
        if item is not None and str(item.type) == "permission" and b.get("decision") == "always" \
                and b.get("scope") != "task" and (refused := desktop_only(r, "A grant beyond this task")):
            return refused
        if item is not None:
            stamp(r, b, f"answered {item.type} #{iid}", task_id=item.task_id, item=iid)
        try:
            out = await engine.respond(iid, b, apply_to=[int(x) for x in apply_to],
                                       standing=standing)
        except (KeyError, ValueError, TypeError) as e:
            return _err(e)
        return _json(out)

    # ---- settings ---------------------------------------------------------------------------
    async def settings(r: Request) -> Response:
        if r.method == "PUT":
            b = await r.json()
            if "max_parallel" in b and (refused := desktop_only(r, "Changing parallel sessions")):
                return refused
            if "mode" in b:
                stamp(r, {}, f"mode {b['mode']}")
                engine.set_mode(Mode(b["mode"]))
            if "max_parallel" in b:
                engine.set_max_parallel(int(b["max_parallel"]))
            if b.get("clear_pause"):
                engine.store.set_setting("paused_until", 0.0)
                engine.poke()
        perms = engine.granted_patterns()
        # Secrets (server.token, webhook URLs, keys) never leave the server: config is redacted, and
        # PUT never writes config, so the redacted values can't come back and replace the real ones.
        return _json({"mode": str(engine.mode), "max_parallel": engine.max_parallel,
                      "paused_until": engine.paused_until, "config": redact(engine.config.data),
                      "token_set": bool(token or engine.config.get("server.token")),
                      "config_path": str(engine.config.path), "granted_permissions": perms})

    # ---- permission grants (T31; the Permissions page is T32) ------------------------------------
    async def grants(r: Request) -> Response:
        """``?all=1`` includes used, expired and revoked grants; ``?task=T3`` only those that apply to T3."""
        try:
            out = engine.list_grants(include_inactive=r.query_params.get("all") in ("1", "true"),
                                     task_id=r.query_params.get("task") or None)
        except KeyError as e:
            return _err(e, 404)
        return _json(out)

    async def revoke_grant(r: Request) -> Response:
        b = await r.json() if await r.body() else {}
        stamp(r, b, f"revoked grant {r.path_params['id']}")
        try:
            g = engine.revoke_grant(int(r.path_params["id"]), by=str(b.get("by", "")), reason=str(b.get("reason", "")))
        except KeyError as e:
            return _err(e, 404)
        return _json({"ok": True, "grant": g})

    async def rollback_points(_r: Request) -> Response:
        return _json(await asyncio.to_thread(engine.git.rollback_tags))

    async def rollback(r: Request) -> Response:
        if refused := desktop_only(r, "Rolling back main"):
            return refused
        b = await r.json()
        try:
            reopened = await engine.rollback(b["task_id"])
        except (KeyError, ValueError) as e:
            return _err(e)
        return _json({"reopened": reopened})

    # ---- ledger & caps ----------------------------------------------------------------------
    async def ledger_costs(_r: Request) -> Response:
        return _json(await asyncio.to_thread(engine.ledger_summary))

    async def metrics_view(r: Request) -> Response:
        """Operational metrics from the event log (T46); ``?goal=G1`` and ``?since=7d`` (or an ISO date) filter."""
        q = r.query_params
        try:
            since = metrics.parse_since(q.get("since") or None)
        except ValueError as e:
            return _err(e)
        goal = q.get("goal") or None
        return _json(await asyncio.to_thread(metrics.metrics, engine.store, goal=goal, since=since))

    async def ledger_commits(r: Request) -> Response:
        return _json(engine.ledger_commits(int(r.query_params.get("limit", 300))))

    async def caps(r: Request) -> Response:
        if r.method == "PUT":
            if refused := desktop_only(r, "Changing spending caps"):
                return refused
            b = await r.json()
            try:
                if "mode" in b:
                    engine.set_caps(b["mode"], b.get("max_tasks"), b.get("max_usd"))
                if "session_budget_usd" in b:
                    engine.set_session_budget(float(b["session_budget_usd"]))
            except (KeyError, ValueError) as e:
                return _err(e)
        return _json({"caps": {m: engine.caps_status(m) for m in ("attended", "unattended")},
                      "session_budget_usd": engine.session_budget_usd})

    async def caps_reset(r: Request) -> Response:
        if refused := desktop_only(r, "Resetting spending caps"):
            return refused
        b = await r.json()
        try:
            engine.reset_caps(b["mode"])
        except (KeyError, ValueError) as e:
            return _err(e)
        return _json({"caps": engine.caps_status(b["mode"])})

    # ---- docs browser -----------------------------------------------------------------------
    async def docs_tree(_r: Request) -> Response:
        def walk() -> list[str]:
            out = []
            root = engine.repo
            for p in root.rglob("*.md"):
                rel = p.relative_to(root)
                if any(part in SKIP_DIRS for part in rel.parts):
                    continue
                out.append(rel.as_posix())
            return sorted(out, key=lambda s: (not s.startswith(".workgang"), s.count("/"), s))
        return _json(await asyncio.to_thread(walk))

    async def docs_file(r: Request) -> Response:
        rel = r.query_params.get("path", "")
        root = engine.repo.resolve()
        p = (root / rel).resolve()
        if not p.is_relative_to(root) or not p.is_file():
            return _err(FileNotFoundError(rel), 404)
        return PlainTextResponse(p.read_text(encoding="utf-8", errors="replace"))

    # ---- websockets -------------------------------------------------------------------------
    async def ws_events(ws: WebSocket) -> None:
        ok, sess = ws_session(ws)
        if not ok:
            await ws.close(code=4401)
            return
        await ws.accept()
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        subscribers.add(q)
        try:
            await ws.send_text(json.dumps({"type": "hello", "data": snapshot()}, default=str))
            while True:
                msg = await q.get()
                if msg.get("type") == "_revoked":
                    if sess is not None and msg.get("session") == sess.id:
                        await ws.close(code=4401)
                        return
                    continue
                await ws.send_text(json.dumps(msg, default=str))
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            subscribers.discard(q)

    async def ws_term(ws: WebSocket) -> None:
        if not ws_ok(ws, changes=True):     # a terminal in the worktree: as powerful as any change
            await ws.close(code=4401)
            return
        if not is_desktop(ws):      # terminal take-over is desktop-only (T103 section 2)
            await ws.close(code=4403, reason="Terminal take-over is only available on the computer running Workgang.")
            return
        tid = ws.path_params["id"]
        await ws.accept()
        try:
            info = await engine.takeover_start(tid)
        except (KeyError, ValueError) as e:
            await ws.send_text(json.dumps({"type": "error", "text": str(e)}))
            await ws.close()
            return
        # `claude --resume` only for a backend with the takeover capability (T40/T42): any other agent's session id
        # means nothing to Claude Code, so the terminal is a plain shell in the worktree
        task = engine.store.task(tid)
        caps = agent_caps(task) if task is not None else None
        resumable = bool(caps and caps.takeover) and engine.config.get("claude.runner") != "fake"
        argv = takeover_command(info["session_id"] if resumable else None, engine.config.get("claude.cli_path", ""),
                                fake=not resumable)
        cols = int(ws.query_params.get("cols", 120))
        rows = int(ws.query_params.get("rows", 32))
        pty = PtySession(argv, Path(info["cwd"]), cols, rows,
                         env=auth.session_env(engine.config) if resumable else None)
        try:
            await pty.start()
        except Exception as e:
            await ws.send_text(json.dumps({"type": "error", "text": f"could not start terminal: {e}"}))
            await ws.close()
            return
        await ws.send_text(json.dumps({"type": "started", "argv": argv, "cwd": info["cwd"], "resumed": resumable}))

        async def pump_out() -> None:
            while True:
                data = await pty.queue.get()
                if data is None:
                    await ws.send_text(json.dumps({"type": "exit"}))
                    return
                await ws.send_bytes(data)

        out_task = asyncio.create_task(pump_out())
        try:
            while True:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if msg.get("text") is not None:
                    m = json.loads(msg["text"])
                    if m.get("type") == "input":
                        pty.write(m.get("data", ""))
                    elif m.get("type") == "resize":
                        pty.resize(int(m.get("cols", 120)), int(m.get("rows", 32)))
                    elif m.get("type") == "close":
                        break
        except WebSocketDisconnect:
            pass
        finally:
            out_task.cancel()
            pty.close()
            with contextlib.suppress(Exception):
                await ws.close()
        # the task stays 'taken over' until the user picks an action (POST /api/tasks/{id}/takeover_end)

    async def takeover_end(r: Request) -> Response:
        if refused := desktop_only(r, "Terminal take-over"):
            return refused
        b = await r.json()
        try:
            t = await engine.takeover_end(r.path_params["id"], b.get("action", "resume"), b.get("text", ""))
        except (KeyError, ValueError) as e:
            return _err(e)
        return _json(t.to_dict())

    # ---- frontend ---------------------------------------------------------------------------
    async def spa(_r: Request) -> Response:
        index = STATIC / "index.html"
        if index.exists():
            return FileResponse(index)
        fallback = STATIC / "fallback.html"
        return HTMLResponse(fallback.read_text(encoding="utf-8") if fallback.exists() else
                            "<h1>Workgang</h1><p>Frontend not built. Run <code>npm run build</code> in frontend/.</p>")

    routes = [
        Route("/api/state", state),
        Route("/api/activity", activity),
        Route("/api/goals", create_goal, methods=["POST"]),
        Route("/api/plans", create_plan, methods=["POST"]),
        Route("/api/plans/{id}", edit_plan, methods=["PATCH"]),
        Route("/api/tasks", create_task, methods=["POST"]),
        Route("/api/tasks/{id}", task_detail),
        Route("/api/tasks/{id}", edit_task, methods=["PATCH"]),
        Route("/api/tasks/{id}/events", task_events),
        Route("/api/tasks/{id}/timeline", task_timeline),
        Route("/api/tasks/{id}/diff", task_diff),
        Route("/api/tasks/{id}/review", review_doc),
        Route("/api/tasks/{id}/action", task_action, methods=["POST"]),
        Route("/api/tasks/{id}/comments", add_comment, methods=["POST"]),
        Route("/api/tasks/{id}/checks/{check}/waive", waive_check, methods=["POST"]),
        Route("/api/tasks/{id}/evidence/{eid:int}/log", evidence_log),
        Route("/api/integration", integration),
        Route("/api/integration/{op}/files/{name}", integration_file),
        Route("/api/tasks/{id}/message", send_message, methods=["POST"]),
        Route("/api/broadcast", broadcast, methods=["POST"]),
        Route("/api/notes", notes),
        Route("/api/doctor", doctor),
        Route("/api/agents", agents),
        Route("/api/prs/poll", poll_prs, methods=["POST"]),
        Route("/api/tasks/{id}/takeover_end", takeover_end, methods=["POST"]),
        Route("/api/inbox", inbox),
        Route("/api/inbox/{id:int}", inbox_item),
        Route("/api/inbox/{id:int}/respond", respond, methods=["POST"]),
        Route("/api/inbox/link", link_inbox, methods=["POST"]),
        Route("/api/inbox/{id:int}/unlink", unlink_inbox, methods=["POST"]),
        Route("/api/settings", settings, methods=["GET", "PUT"]),
        Route("/api/grants", grants),
        Route("/api/grants/{id:int}/revoke", revoke_grant, methods=["POST"]),
        Route("/api/rollback", rollback_points),
        Route("/api/rollback", rollback, methods=["POST"]),
        Route("/api/ledger/costs", ledger_costs),
        Route("/api/ledger/commits", ledger_commits),
        Route("/api/metrics", metrics_view),
        Route("/api/caps", caps, methods=["GET", "PUT"]),
        Route("/api/caps/reset", caps_reset, methods=["POST"]),
        Route("/api/docs", docs_tree),
        Route("/api/docs/file", docs_file),
        Route("/pair", pair, methods=["GET", "POST"]),
        Route("/api/pair", pair, methods=["POST"]),
        Route("/api/pairing", new_pairing, methods=["POST"]),
        Route("/api/session", browser_session, methods=["POST"]),
        Route("/api/devices", devices),
        Route("/api/devices/revoke_others", revoke_others, methods=["POST"]),
        Route("/api/devices/{id}/{action}", device_action, methods=["POST"]),
        WebSocketRoute("/ws/events", ws_events),
        WebSocketRoute("/ws/term/{id}", ws_term),
    ]
    if (STATIC / "assets").exists():
        routes.append(Mount("/assets", StaticFiles(directory=STATIC / "assets"), name="assets"))
    if (STATIC / "icons").exists():          # home-screen web app (T106): manifest and icons, no service worker
        routes.append(Mount("/icons", StaticFiles(directory=STATIC / "icons"), name="icons"))
    if (STATIC / "manifest.webmanifest").exists():
        routes.append(Route("/manifest.webmanifest", lambda _r: FileResponse(
            STATIC / "manifest.webmanifest", media_type="application/manifest+json")))
    routes.append(Route("/{path:path}", spa))
    # RequestGuard is outermost: it runs before the token check and for every route, WebSockets included.
    return Starlette(routes=routes, lifespan=lifespan,
                     middleware=[Middleware(RequestGuard, **guard_settings(engine, host, port)), Middleware(TokenAuth)])
