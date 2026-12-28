"""HTTP + WebSocket API and static frontend (Starlette)."""
from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import secrets
from pathlib import Path
from typing import Any, Callable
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

from . import auth, lan
from .engine import Engine
from .models import normalise_sizing
from .pty_bridge import PtySession, takeover_command
from .service import OPERATIONS, TASK_ACTIONS, Op, Service, ServiceError, op
from .service import _translate as translate
# the gate views moved to the service layer (T52); kept importable from here
from .service import candidate_view, integration_overview, task_gates  # noqa: F401
from .webauth import COOKIE, WebAuth, clear_cookie_header, cookie_header, is_loopback, qr_svg, token_matches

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
        body: dict[str, Any] = {"error": problem}
        if str(scope.get("path", "")).startswith("/api/v1/"):
            body = ServiceError("forbidden_origin", problem).to_dict()
        await JSONResponse(body, status_code=403)(scope, receive, send)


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
                   max_days=float(engine.config.get("server.session_max_days", 30) or 30),
                   browser_hours=float(engine.config.get("server.browser_session_hours", 12) or 12))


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


def create_app(engine: Engine, token: str = "", start_engine: bool = True, host: str = "",
               port: int = 0, control_key: str = "", webauth: WebAuth | None = None) -> Starlette:
    """``token`` (the token itself, or ``sha256:<hex>``) guards every API call. ``control_key`` (T34; ``workgang
    serve`` makes a fresh one each run, keeps it in memory and hands it to the page that redeems the launch code in
    the URL it prints) guards the calls that change something and the terminal, so a session's own commands can't
    approve its permission requests or waive its checks: sessions never get the key. The token counts as the key.

    A paired device's session cookie (T107) counts as both. A desktop browser's cookie (kind ``browser``) counts
    only for reading: changes still need the key (or the token) in ``X-Workgang-Token``, which the page keeps in
    memory. Sessions may read any file, the browser's cookie store included, so a copied cookie alone must not
    be enough to act (security finding H5)."""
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
    # With a token, every API call needs it (X-Workgang-Token), this run's control key or a device session cookie
    # (T107). Pairing and the pairing page are open: the code is the credential; /api/session checks its own.
    wa = webauth or make_webauth(engine)
    wa.on_lockout = lambda address: engine.store.emit("pairing_lockout", {"address": address})

    def on_new_device(sess: Any) -> None:
        """A new device signed in: an event, and a push to your other devices (T108)."""
        engine.store.emit("device_paired", {"session": sess.id, "name": sess.name, "address": sess.last_address})
        if engine.notifier.enabled():
            engine.notifier.notify("device", "", {}, head=f"Workgang: new device signed in ({sess.name})",
                                   detail=f"From {sess.last_address}. Not you? Sign it out in Settings.")

    wa.on_new_device = on_new_device
    OPEN_PATHS = {"/api/pair", "/api/session"}     # each checks its own credential
    UI_PATHS = ("/api/pair", "/api/session", "/api/devices", "/api/docs")    # not aliases of /api/v1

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
        return token_matches(supplied, token)

    def key_ok(supplied: str) -> bool:
        """The server token, or this run's control key (the page holds the key, never the token)."""
        return token_ok(supplied) or bool(control_key and supplied and secrets.compare_digest(supplied, control_key))

    def acts_alone(sess: Any) -> bool:
        """A session whose cookie is enough to change things: a paired device. A desktop browser's isn't."""
        return sess is not None and sess.kind == "paired"

    NEEDS_KEY = ("this change needs this run's control key: a browser cookie alone only reads. Open the link "
                 "`workgang serve` printed (press Enter in its terminal for a new one); scripts send the key or "
                 "the server token in X-Workgang-Token")

    class TokenAuth(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next):
            sess = request.state.session = session_of(request)
            guarded = request.url.path.startswith("/api") and request.url.path not in OPEN_PATHS
            changes = request.method not in SAFE_METHODS
            supplied = request.headers.get("x-workgang-token") or ""
            if guarded and "token" in request.query_params:
                # H5: URLs end up in browser history, proxies and logs
                return refuse(request, "?token= in the URL is no longer accepted (URLs are kept in browser history "
                                       "and logs): send the token or control key in the X-Workgang-Token header")
            if token and guarded and sess is None and not key_ok(supplied):
                return refuse(request, "unauthorised")
            if (token or control_key) and guarded and changes and not acts_alone(sess) and not key_ok(supplied):
                return refuse(request, NEEDS_KEY)
            response = await call_next(request)
            if request.url.path.startswith("/api/") and not request.url.path.startswith(("/api/v1/", *UI_PATHS)):
                response.headers["deprecation"] = "true"     # a legacy alias of /api/v1 (T51 section 6)
            return response

    def refuse(request: Request, message: str) -> JSONResponse:
        if request.url.path.startswith("/api/v1/"):
            return JSONResponse(ServiceError("unauthorised", message).to_dict(), status_code=401)
        return JSONResponse({"error": message}, status_code=401)

    def ws_session(ws: WebSocket, changes: bool = False) -> tuple[bool, Any]:
        """A browser can't set headers on a WebSocket, so the key travels as ``?token=`` here (never in history)."""
        sess = session_of(ws)
        supplied = ws.query_params.get("token") or ""
        if changes:
            if acts_alone(sess) or not (token or control_key):
                return True, sess
            return key_ok(supplied), sess
        if sess is not None or not token:
            return True, sess
        return key_ok(supplied), sess

    def ws_ok(ws: WebSocket, changes: bool = False) -> bool:
        return ws_session(ws, changes)[0]

    def secure(r: Request) -> bool:
        return r.url.scheme == "https"

    def session_response(data: dict[str, Any], secret: str, r: Request, status: int = 200,
                         kind: str = "paired") -> JSONResponse:
        resp = JSONResponse(data, status_code=status)
        resp.headers["set-cookie"] = cookie_header(secret, wa.max_age(kind), secure(r))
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
            resp.headers["set-cookie"] = cookie_header(secret, wa.max_age("paired"), secure(r))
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
        """Exchange the server token or control key (header), or a single-use launch code (``{"launch"}``, in the
        URL ``workgang serve`` prints and opens), for a cookie. A launch code's answer carries this run's control
        key, which the page keeps in memory: a ``browser`` cookie alone only reads (H5)."""
        supplied = r.headers.get("x-workgang-token") or ""
        launch = ""
        if not supplied:
            try:
                launch = str((await r.json()).get("launch") or "")
            except (ValueError, AttributeError):
                launch = ""
        launched = bool(launch) and wa.redeem_launch(launch)
        if not (key_ok(supplied) or launched):
            msg = ("that link was already used or has expired: press Enter in the terminal running `workgang serve` "
                   "for a new one" if launch else "send the server token or control key in X-Workgang-Token")
            return _err(PermissionError(msg), 401)
        extra = {"key": control_key} if launched and control_key else {}
        current = r.state.session
        if current is not None:
            return JSONResponse({"ok": True, "device": current.to_dict(), **extra}, headers={"cache-control": "no-store"})
        # a launch code only ever reaches the desktop's terminal or browser, so its cookie is the weak kind even
        # when the desktop reaches the server by a LAN address (serve --lan)
        kind = "browser" if launched or is_loopback(client_address(r)) else "paired"
        secret, sess = wa.create_session(kind, client_address(r), r.headers.get("user-agent", ""))
        return session_response({"ok": True, "device": sess.to_dict(), **extra}, secret, r, kind=kind)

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

    # ---- the service layer (T52): every route below only gathers arguments and calls it ----------------------------
    svc = Service(engine, token_set=bool(token))

    def legacy_err(e: ServiceError) -> JSONResponse:
        """The legacy ``/api/...`` error shape: ``{"error": "<message>"}`` (decision T51 3a)."""
        return JSONResponse({"error": e.message}, status_code=e.status)

    def v1_err(e: ServiceError) -> JSONResponse:
        if e.code == "internal":
            log.error("internal error: %s", e.message)
        return JSONResponse(e.to_dict(), status_code=e.status)

    def check_desktop(r: Request, what: str) -> None:
        """Refuse ``what`` for a paired device. The desktop, its browsers and scripts holding the token keep it."""
        if device(r) is not None:
            raise ServiceError("desktop_only", f"{what} is only available on the computer running Workgang.")

    async def request_args(r: Request, o: Op, rename: dict[str, str] | None = None) -> dict[str, Any]:
        """Path parameters, the query string (less ``token``) and a JSON body, as one argument dict."""
        raw = {(rename or {}).get(k, k): v for k, v in {**r.query_params, **r.path_params}.items() if k != "token"}
        args = o.coerce({k: str(v) for k, v in raw.items()})
        if r.method not in SAFE_METHODS and await r.body():
            try:
                body = await r.json()
            except ValueError:
                raise ServiceError("bad_request", "the request body is not valid JSON") from None
            if not isinstance(body, dict):
                raise ServiceError("bad_request", "the request body must be a JSON object")
            args = {**body, **args}
        return args

    # what HTTP adds to some operations: the device that answered (T108) and what stays on the desktop
    def hook_action(r: Request, args: dict[str, Any], action: str) -> None:
        stamp(r, {}, f"task {action}", task_id=str(args.get("task_id") or ""))

    def hook_respond(r: Request, args: dict[str, Any]) -> None:
        iid = int(args.get("item_id") or 0)
        b = args.get("response")
        item = engine.store.inbox_item(iid)
        if item is None or not isinstance(b, dict):
            return
        if str(item.type) == "permission" and b.get("decision") == "always" and (b.get("scope") or "task") != "task":
            check_desktop(r, "A grant beyond this task")
        stamp(r, b, f"answered {item.type} #{iid}", task_id=item.task_id, item=iid)

    def hook_by(r: Request, args: dict[str, Any], what: str) -> None:
        b = {"by": args.get("by", "")}
        stamp(r, b, what, task_id=str(args.get("task_id") or ""))
        if device(r) is not None:
            args["by"] = b["by"]

    HOOKS: dict[str, Callable[[Request, dict[str, Any]], None]] = {
        "tasks.action": lambda r, a: hook_action(r, a, str(a.get("action", ""))),
        **{f"tasks.{x}": (lambda x: lambda r, a: hook_action(r, a, x))(x) for x in TASK_ACTIONS},
        "inbox.respond": hook_respond,
        "project.set_mode": lambda r, a: stamp(r, {}, f"mode {a.get('mode', '')}"),
        "project.pause": lambda r, a: stamp(r, {}, "mode paused"),
        "project.resume": lambda r, a: stamp(r, {}, f"mode {a.get('mode') or 'attended'}"),
        "checks.waive": lambda r, a: hook_by(r, a, f"waived check {a.get('check_id', '')}"),
        "grants.revoke": lambda r, a: hook_by(r, a, f"revoked grant {a.get('grant_id', '')}"),
        "tasks.review": lambda r, a: stamp(r, {}, f"review {a.get('verdict', '')}", task_id=str(a.get("task_id"))),
    }

    def v1_route(o: Op) -> Route:
        async def handler(r: Request) -> Response:
            try:
                args = await request_args(r, o)
                if o.desktop:
                    check_desktop(r, o.desktop)
                if hook := HOOKS.get(o.name):
                    hook(r, args)
                res = await svc.call(o.name, args)
            except ServiceError as e:
                return v1_err(e)
            return _json(res, o.status)
        return Route(f"/api/v1{o.path}", handler, methods=[o.method], name=o.name)

    def legacy(name: str, *, unwrap: str = "", rename: dict[str, str] | None = None,
               prepare: Callable[[Request, dict[str, Any]], None] | None = None) -> Callable[[Request], Any]:
        """A legacy ``/api/...`` route as an alias of operation ``name``: unknown fields are ignored, as they always
        were, errors keep the string shape, and ``unwrap`` returns a list where v1 returns ``{"items": [...]}``."""
        o = op(name)

        async def handler(r: Request) -> Response:
            try:
                args = await request_args(r, o, rename)
                if prepare:
                    prepare(r, args)
                if o.desktop:
                    check_desktop(r, o.desktop)
                if (hook := HOOKS.get(o.name)) and name != "inbox.respond":
                    hook(r, args)
                res = await svc.call(name, args, strict=False)
            except ServiceError as e:
                return legacy_err(e)
            return _json(res[unwrap] if unwrap else res, o.status)
        return handler

    async def service_call(fn: Callable[[], Any]) -> Any:
        with translate():
            return await fn()

    async def state(_r: Request) -> Response:
        return _json(svc.snapshot())

    async def task_detail(r: Request) -> Response:
        try:
            return _json(await service_call(lambda: svc.task_detail(r.path_params["id"])))
        except ServiceError as e:
            return legacy_err(e)

    async def text_of(fn: Callable[[], Any]) -> Response:
        try:
            return PlainTextResponse(await service_call(fn))
        except ServiceError as e:
            return legacy_err(e)

    async def integration_file(r: Request) -> Response:
        return await text_of(lambda: svc.integration_file(r.path_params["op"], r.path_params["name"]))

    async def evidence_log(r: Request) -> Response:
        return await text_of(lambda: svc.evidence_log(r.path_params["id"], int(r.path_params["eid"])))

    async def task_diff(r: Request) -> Response:
        async def diff() -> str:
            return (await svc.tasks_diff(r.path_params["id"]))["diff"]
        return await text_of(diff)

    async def review_doc(r: Request) -> Response:
        async def doc() -> str:
            return (await svc.tasks_review_doc(r.path_params["id"], r.query_params.get("path", "")))["text"]
        return await text_of(doc)

    async def task_timeline(r: Request) -> Response:
        """The task's timeline from the event log; ``?export=1`` gives the redacted JSON export instead
        (``include_prompts=1`` keeps prompt bodies, secrets still redacted), ``?all=1`` adds the transcript."""
        tid = r.path_params["id"]
        q = r.query_params
        flag = lambda name: q.get(name, "") in ("1", "true", "yes")   # noqa: E731
        try:
            if flag("export"):
                doc = await service_call(lambda: svc.tasks_timeline_export(tid, include_prompts=flag("include_prompts")))
                return JSONResponse(doc, headers={"content-disposition": f'attachment; filename="{tid}-events.json"'})
            return _json(await service_call(lambda: svc.tasks_timeline(tid, after=int(q.get("after", 0) or 0),
                                                                       all=flag("all"))))
        except ServiceError as e:
            return legacy_err(e)

    async def send_message(r: Request) -> Response:
        try:
            b = await request_args(r, op("tasks.message"), {"id": "task_id"})
            return _json(await service_call(lambda: svc.tasks_message(r.path_params["id"], str(b.get("text", "")))))
        except ServiceError as e:
            return legacy_err(e)

    async def respond(r: Request) -> Response:
        """The legacy body is the response itself, with ``apply_to`` (linked items the user selected and confirmed)
        and ``standing`` (text for context/standing.md) riding along."""
        try:
            b = await request_args(r, op("inbox.respond"), {"id": "item_id"})
            iid = int(b.pop("item_id"))
            apply_to = b.pop("apply_to", None) or []
            standing = str(b.pop("standing", "") or "")
            args = {"item_id": iid, "response": b, "standing": standing,
                    "apply_to": [int(x) for x in apply_to] if isinstance(apply_to, list) else apply_to}
            hook_respond(r, args)
            return _json(await svc.call("inbox.respond", args))
        except (ValueError, TypeError) as e:
            return legacy_err(ServiceError("bad_request", str(e)))
        except ServiceError as e:
            return legacy_err(e)

    async def settings(r: Request) -> Response:
        """GET: settings.get. PUT ``{mode, max_parallel, clear_pause}``: the matching operations, in that order."""
        try:
            if r.method == "PUT":
                b = await request_args(r, op("settings.get"))
                if "max_parallel" in b:
                    check_desktop(r, "Changing parallel sessions")
                if "mode" in b:
                    stamp(r, {}, f"mode {b['mode']}")
                    await svc.call("project.set_mode", {"mode": b["mode"]})
                if "max_parallel" in b:
                    await svc.call("project.set_parallel", {"max_parallel": b["max_parallel"]})
                if b.get("clear_pause"):
                    await svc.call("project.clear_pause")
            return _json(await svc.call("settings.get"))
        except ServiceError as e:
            return legacy_err(e)

    async def caps(r: Request) -> Response:
        try:
            if r.method == "PUT":
                check_desktop(r, "Changing spending caps")
                b = await request_args(r, op("caps.update"))
                return _json(await svc.call("caps.update", b, strict=False))
            return _json(await svc.call("caps.get"))
        except ServiceError as e:
            return legacy_err(e)

    def legacy_task_fields(_r: Request, args: dict[str, Any]) -> None:
        """Sizing keys may come flat in the legacy body (``size``, ``risk``...), as in a spec's front matter."""
        try:
            args["sizing"] = normalise_sizing(args) or None
        except ValueError as e:
            raise ServiceError("bad_request", str(e)) from None

    def legacy_defaults(**defaults: Any) -> Callable[[Request, dict[str, Any]], None]:
        def prepare(_r: Request, args: dict[str, Any]) -> None:
            for k, v in defaults.items():
                args.setdefault(k, v)
        return prepare

    def legacy_link(_r: Request, args: dict[str, Any]) -> None:
        try:
            args["items"] = [int(x) for x in args.get("items") or []]
        except (TypeError, ValueError) as e:
            raise ServiceError("bad_request", str(e)) from None

    ID_TASK, ID_ITEM = {"id": "task_id"}, {"id": "item_id"}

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
        """One file of the docs browser: only what ``docs_tree`` lists, Markdown in the repository outside
        ``SKIP_DIRS`` (security finding L1, T127: never ``.env``, ``.git/config`` or a key file, which a paired phone
        or a key-less local reader could otherwise fetch). Symlinks count by what they point at."""
        rel = r.query_params.get("path", "")
        root = engine.repo.resolve()
        p = (root / rel).resolve()
        if (not p.is_relative_to(root) or not p.is_file() or p.suffix.lower() != ".md"
                or any(part in SKIP_DIRS for part in p.relative_to(root).parts)):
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
            await ws.send_text(json.dumps({"type": "hello", "data": svc.snapshot()}, default=str))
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
        caps = svc.agent_caps(task) if task is not None else None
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

    # ---- frontend ---------------------------------------------------------------------------
    async def spa(_r: Request) -> Response:
        index = STATIC / "index.html"
        if index.exists():
            return FileResponse(index)
        fallback = STATIC / "fallback.html"
        return HTMLResponse(fallback.read_text(encoding="utf-8") if fallback.exists() else
                            "<h1>Workgang</h1><p>Frontend not built. Run <code>npm run build</code> in frontend/.</p>")

    # /api/v1 from the registry; the legacy /api/... paths stay as aliases for the rest of 0.x (decision T51 1a)
    routes: list[Any] = [v1_route(o) for o in OPERATIONS]
    routes += [
        Route("/api/state", state),
        Route("/api/activity", legacy("events.recent", unwrap="items")),
        Route("/api/goals", legacy("goals.create"), methods=["POST"]),
        Route("/api/plans", legacy("plans.create"), methods=["POST"]),
        Route("/api/plans/{id}", legacy("plans.edit", rename={"id": "plan_id"}), methods=["PATCH"]),
        Route("/api/tasks", legacy("tasks.create", prepare=legacy_task_fields), methods=["POST"]),
        Route("/api/tasks/{id}", task_detail),
        Route("/api/tasks/{id}", legacy("tasks.edit", rename=ID_TASK), methods=["PATCH"]),
        Route("/api/tasks/{id}/events", legacy("tasks.events", unwrap="items", rename=ID_TASK,
                                               prepare=legacy_defaults(limit=500))),
        Route("/api/tasks/{id}/timeline", task_timeline),
        Route("/api/tasks/{id}/diff", task_diff),
        Route("/api/tasks/{id}/review", review_doc),
        Route("/api/tasks/{id}/action", legacy("tasks.action", rename=ID_TASK), methods=["POST"]),
        Route("/api/tasks/{id}/comments", legacy("tasks.comment", rename=ID_TASK, prepare=legacy_defaults(body="")),
              methods=["POST"]),
        Route("/api/tasks/{id}/checks/{check}/waive",
              legacy("checks.waive", rename={"id": "task_id", "check": "check_id"},
                     prepare=legacy_defaults(reason="")), methods=["POST"]),
        Route("/api/tasks/{id}/evidence/{eid:int}/log", evidence_log),
        Route("/api/integration", legacy("integration.get")),
        Route("/api/integration/{op}/files/{name}", integration_file),
        Route("/api/tasks/{id}/message", send_message, methods=["POST"]),
        Route("/api/broadcast", legacy("tasks.broadcast", prepare=legacy_defaults(text="")), methods=["POST"]),
        Route("/api/notes", legacy("notes.list", unwrap="items")),
        Route("/api/doctor", legacy("doctor.run", unwrap="items")),
        Route("/api/agents", legacy("agents.list")),
        Route("/api/prs/poll", legacy("prs.poll"), methods=["POST"]),
        Route("/api/tasks/{id}/takeover_end", legacy("takeover.end", rename=ID_TASK), methods=["POST"]),
        Route("/api/inbox", legacy("inbox.list", unwrap="items")),
        Route("/api/inbox/{id:int}", legacy("inbox.get", rename=ID_ITEM)),
        Route("/api/inbox/{id:int}/respond", respond, methods=["POST"]),
        Route("/api/inbox/link", legacy("inbox.link", prepare=legacy_link), methods=["POST"]),
        Route("/api/inbox/{id:int}/unlink", legacy("inbox.unlink", rename=ID_ITEM), methods=["POST"]),
        Route("/api/settings", settings, methods=["GET", "PUT"]),
        Route("/api/grants", legacy("grants.list", unwrap="items")),
        Route("/api/grants/{id:int}/revoke", legacy("grants.revoke", rename={"id": "grant_id"}), methods=["POST"]),
        Route("/api/rollback", legacy("rollback.points", unwrap="items")),
        Route("/api/rollback", legacy("rollback.run"), methods=["POST"]),
        Route("/api/ledger/costs", legacy("ledger.costs")),
        Route("/api/ledger/commits", legacy("ledger.commits", unwrap="items")),
        Route("/api/metrics", legacy("metrics.get")),
        Route("/api/caps", caps, methods=["GET", "PUT"]),
        Route("/api/caps/reset", legacy("caps.reset"), methods=["POST"]),
        # UI only, not part of the versioned API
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
