"""Signing in from a phone (T107, design in .workgang/reviews/T103.md section 1).

- **Pairing.** The desktop (a loopback client) asks for a pairing: a long random code for a link or QR code
  and an 8-character code to type. Either is single use and expires after ``PAIRING_TTL_S``. Codes live in
  memory only, so a restart invalidates every unused one.
- **Sessions.** Redeeming a code makes a device session: a random secret in an ``HttpOnly``,
  ``SameSite=Strict`` cookie (``Secure`` over HTTPS). ``state.db`` keeps only the secret's SHA-256, with the
  device name, created / last-seen times, last address and revocation. Sessions end after an idle timeout
  and a hard limit (``server.session_idle_days``, ``server.session_max_days``).
- **Rate limits.** Failed redemptions are counted per client address: more than ``FAILS_PER_MINUTE`` a
  minute is refused, and ``FAILS_PER_HOUR`` in an hour locks the address out for ``LOCKOUT_S``.

A session's ``kind`` is ``paired`` (a device that paired) or ``browser`` (a desktop browser that exchanged
the server token or control key for a cookie). Only ``paired`` sessions count as remote devices for the
desktop-only rule.

Browser sessions are weaker on purpose (security finding H5): sessions may read any file your user can, the
browser's cookie store included. So a ``browser`` cookie ends with the ``workgang serve`` run that made it (and
after ``server.browser_session_hours`` at most), and it lets a browser read without the key but never change
anything: the server still asks for the key, which the page keeps in memory, on every change.

**Launch codes.** The URL ``workgang serve`` prints and opens carries a single-use launch code
(``?launch=``) rather than the key, so neither the browser's history nor a process's command line holds a
usable secret: the page trades the code for the key once and keeps the key in memory.

**The server token.** ``server.token`` comes from ``WORKGANG_TOKEN`` or a file in your user configuration
folder (:func:`token_file`), never from the committed ``.workgang/config.toml`` or the command line
(:func:`load_server_token`). The file may hold ``sha256:<hex>``, the token's hash, rather than the token: then
nothing on disk is usable as the token.
"""
from __future__ import annotations

import hashlib
import ipaddress
import os
import secrets
import sys
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, MutableMapping

COOKIE = "workgang_session"
PAIRING_TTL_S = 600
SHORT_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"     # no 0/O, 1/I/L
SHORT_LEN = 8
FAILS_PER_MINUTE = 5
FAILS_PER_HOUR = 20
LOCKOUT_S = 3600
LAST_SEEN_EVERY_S = 60
DEFAULT_IDLE_DAYS = 14
DEFAULT_MAX_DAYS = 30
DEFAULT_BROWSER_HOURS = 12
LAUNCH_TTL_S = 120
TOKEN_ENV = "WORKGANG_TOKEN"
TOKEN_FILE_ENV = "WORKGANG_TOKEN_FILE"
KEY_ENV = "WORKGANG_CONTROL_KEY"
HASH_PREFIX = "sha256:"

SCHEMA = """
CREATE TABLE IF NOT EXISTS web_sessions (
    id TEXT PRIMARY KEY,
    secret_sha256 TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL DEFAULT 'paired',
    name TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    last_seen REAL NOT NULL,
    last_address TEXT NOT NULL DEFAULT '',
    revoked_at REAL,
    run_id TEXT NOT NULL DEFAULT ''
)
"""


def _sha(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def is_loopback(address: str) -> bool:
    try:
        return ipaddress.ip_address(address.split("%", 1)[0]).is_loopback
    except ValueError:
        return address in ("localhost", "testclient")    # Starlette's TestClient reports "testclient"


def device_name(user_agent: str) -> str:
    """A readable default name from a user agent; people can rename the device."""
    ua = user_agent or ""
    for needle, name in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android phone"),
                         ("Windows", "Windows browser"), ("Macintosh", "Mac browser"), ("Linux", "Linux browser")):
        if needle in ua:
            browser = next((b for b in ("Edg", "Firefox", "CriOS", "Chrome", "Safari") if b in ua), "")
            label = {"Edg": "Edge", "CriOS": "Chrome", "": ""}.get(browser, browser)
            return f"{name} ({label})" if label else name
    return "Browser"


@dataclass
class Pairing:
    code: str
    short: str
    expires_at: float


@dataclass
class Session:
    id: str
    kind: str
    name: str
    user_agent: str
    created_at: float
    last_seen: float
    last_address: str
    revoked_at: float | None

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "name": self.name, "user_agent": self.user_agent,
                "created_at": self.created_at, "last_seen": self.last_seen, "last_address": self.last_address,
                "revoked_at": self.revoked_at}


@dataclass
class _Fails:
    times: list[float] = field(default_factory=list)
    locked_until: float = 0.0


class WebAuth:
    """Pairing codes, device sessions and the failed-attempt limiter for one ``workgang serve``."""

    def __init__(self, db_path: Path | str, idle_days: float = DEFAULT_IDLE_DAYS, max_days: float = DEFAULT_MAX_DAYS,
                 clock: Any = time.time, browser_hours: float = DEFAULT_BROWSER_HOURS, run_id: str = ""):
        self.clock = clock
        self.idle_s = float(idle_days) * 86400
        self.max_s = float(max_days) * 86400
        self.browser_s = float(browser_hours) * 3600
        self.run_id = run_id or secrets.token_hex(8)      # browser sessions from another serve run don't count
        self._lock = threading.Lock()
        self._pairings: dict[str, Pairing] = {}
        self._launches: dict[str, float] = {}
        self._fails: dict[str, _Fails] = {}
        self.lockouts: list[dict[str, Any]] = []      # shown on the desktop (Settings → Devices)
        self.on_lockout: Any = None                   # callable(address), set by the server
        self.on_new_device: Any = None                # callable(Session), set by the server
        self.db = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute(SCHEMA)
        if "run_id" not in {r["name"] for r in self.db.execute("PRAGMA table_info(web_sessions)")}:
            self.db.execute("ALTER TABLE web_sessions ADD COLUMN run_id TEXT NOT NULL DEFAULT ''")
        self._seen: dict[str, float] = {}

    # ---- launch codes (serve --open) ------------------------------------------------------
    def new_launch(self, ttl_s: float | None = LAUNCH_TTL_S) -> str:
        """A single-use code that a page trades for this run's control key (``POST /api/session``), valid
        ``ttl_s`` seconds (None: until it is used or the run ends)."""
        now = self.clock()
        code = secrets.token_urlsafe(24)
        with self._lock:
            self._launches = {k: t for k, t in self._launches.items() if t > now}
            self._launches[code] = float("inf") if ttl_s is None else now + float(ttl_s)
        return code

    def redeem_launch(self, code: str) -> bool:
        if not code:
            return False
        with self._lock:
            expires = self._launches.pop(code, 0.0)
        return expires > self.clock()

    # ---- pairing --------------------------------------------------------------------------
    def new_pairing(self) -> Pairing:
        now = self.clock()
        with self._lock:
            self._pairings = {k: p for k, p in self._pairings.items() if p.expires_at > now}
            p = Pairing(code=secrets.token_urlsafe(16),
                        short="".join(secrets.choice(SHORT_ALPHABET) for _ in range(SHORT_LEN)),
                        expires_at=now + PAIRING_TTL_S)
            self._pairings[p.code] = p
            return p

    def locked(self, address: str) -> float:
        """Seconds until ``address`` may try again (0 when it may)."""
        now = self.clock()
        with self._lock:
            f = self._fails.get(address)
            if not f:
                return 0.0
            if f.locked_until > now:
                return f.locked_until - now
            recent = [t for t in f.times if t > now - 60]
            return 60 - (now - recent[0]) if len(recent) >= FAILS_PER_MINUTE else 0.0

    def _fail(self, address: str) -> None:
        now = self.clock()
        locked = False
        with self._lock:
            f = self._fails.setdefault(address, _Fails())
            f.times = [t for t in f.times if t > now - 3600] + [now]
            if len(f.times) >= FAILS_PER_HOUR:
                f.locked_until = now + LOCKOUT_S
                f.times = []
                self.lockouts.append({"address": address, "at": now, "until": f.locked_until})
                locked = True
        if locked and self.on_lockout:
            self.on_lockout(address)

    def redeem(self, code: str, address: str, user_agent: str = "") -> tuple[str, Session] | None:
        """Exchange a pairing code (long or typed) for a new session: ``(secret, session)``, or None.
        Raises ``PermissionError`` while ``address`` is rate limited."""
        wait = self.locked(address)
        if wait:
            raise PermissionError(f"too many failed pairing attempts from {address}; try again in "
                                  f"{max(1, round(wait / 60))} min")
        code = (code or "").strip()
        short = code.upper().replace("-", "").replace(" ", "")
        now = self.clock()
        with self._lock:
            match = self._pairings.get(code) or next(
                (p for p in self._pairings.values() if secrets.compare_digest(p.short, short)), None) if code else None
            if match is not None:
                del self._pairings[match.code]        # single use, also when it turns out to have expired
        if match is None or match.expires_at <= now:
            self._fail(address)
            return None
        return self.create_session("paired", address, user_agent)

    # ---- sessions -------------------------------------------------------------------------
    def create_session(self, kind: str, address: str, user_agent: str = "") -> tuple[str, Session]:
        secret = secrets.token_urlsafe(32)
        now = self.clock()
        s = Session(id=secrets.token_hex(6), kind=kind, name=device_name(user_agent), user_agent=user_agent[:300],
                    created_at=now, last_seen=now, last_address=address, revoked_at=None)
        self.db.execute("INSERT INTO web_sessions (id, secret_sha256, kind, name, user_agent, created_at, last_seen,"
                        " last_address, run_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (s.id, _sha(secret), s.kind, s.name, s.user_agent, now, now, address,
                         self.run_id if kind == "browser" else ""))
        if kind == "paired" and self.on_new_device:
            self.on_new_device(s)
        return secret, s

    def max_age(self, kind: str) -> float:
        """The cookie's Max-Age for a session of ``kind``."""
        return min(self.browser_s, self.max_s) if kind == "browser" else self.max_s

    def _row(self, r: sqlite3.Row) -> Session:
        s = Session(id=r["id"], kind=r["kind"], name=r["name"], user_agent=r["user_agent"],
                    created_at=r["created_at"], last_seen=r["last_seen"], last_address=r["last_address"],
                    revoked_at=r["revoked_at"])
        if s.kind == "browser" and r["run_id"] != self.run_id and not s.revoked_at:
            s.revoked_at = s.created_at      # an earlier serve run's browser session: ended with that run
        return s

    def _live(self, s: Session, now: float) -> bool:
        if s.revoked_at or now - s.last_seen > self.idle_s or now - s.created_at > self.max_s:
            return False
        return not (s.kind == "browser" and now - s.created_at > self.browser_s)

    def check(self, secret: str, address: str = "") -> Session | None:
        """The live session for a cookie value, or None (unknown, revoked, idle too long or too old)."""
        if not secret:
            return None
        r = self.db.execute("SELECT * FROM web_sessions WHERE secret_sha256 = ?", (_sha(secret),)).fetchone()
        if r is None:
            return None
        s = self._row(r)
        now = self.clock()
        if not self._live(s, now):
            return None
        if now - self._seen.get(s.id, 0) >= LAST_SEEN_EVERY_S:
            self._seen[s.id] = now
            self.db.execute("UPDATE web_sessions SET last_seen = ?, last_address = ? WHERE id = ?",
                            (now, address or s.last_address, s.id))
            s.last_seen, s.last_address = now, address or s.last_address
        return s

    def sessions(self, include_ended: bool = False) -> list[Session]:
        rows = [self._row(r) for r in self.db.execute("SELECT * FROM web_sessions ORDER BY created_at")]
        if include_ended:
            return rows
        now = self.clock()
        return [s for s in rows if self._live(s, now)]

    def get(self, session_id: str) -> Session | None:
        r = self.db.execute("SELECT * FROM web_sessions WHERE id = ?", (session_id,)).fetchone()
        return self._row(r) if r else None

    def revoke(self, session_id: str) -> bool:
        cur = self.db.execute("UPDATE web_sessions SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                              (self.clock(), session_id))
        return cur.rowcount > 0

    def revoke_all_except(self, keep: str = "") -> int:
        cur = self.db.execute("UPDATE web_sessions SET revoked_at = ? WHERE revoked_at IS NULL AND id != ?",
                              (self.clock(), keep))
        return cur.rowcount

    def rename(self, session_id: str, name: str) -> bool:
        name = " ".join(str(name).split())[:60]
        if not name:
            raise ValueError("a device needs a name")
        return self.db.execute("UPDATE web_sessions SET name = ? WHERE id = ?", (name, session_id)).rowcount > 0


# ---- the server token (H5): never in argv or the committed config -----------------------------------------
def token_file(environ: MutableMapping[str, str] | None = None) -> Path:
    """Where ``server.token`` lives: ``$WORKGANG_TOKEN_FILE``, else ``workgang/server-token`` in your user
    configuration folder (``%APPDATA%`` on Windows, ``~/Library/Application Support`` on macOS,
    ``$XDG_CONFIG_HOME`` or ``~/.config`` elsewhere). Outside every repository and worktree."""
    env = os.environ if environ is None else environ
    if env.get(TOKEN_FILE_ENV):
        return Path(env[TOKEN_FILE_ENV]).expanduser()
    if sys.platform == "win32":
        base = Path(env.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(env.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "workgang" / "server-token"


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (ValueError, OSError):
        return False
    return True


def load_server_token(repo: Path, config: Any, environ: MutableMapping[str, str] | None = None) -> str:
    """``server.token`` for ``workgang serve``: ``$WORKGANG_TOKEN``, else :func:`token_file`, else "".

    Raises ``ValueError`` for a token in ``.workgang/config.toml`` (committed, so every worktree, container and
    clone has it) and for a token file inside the repository. Removes ``WORKGANG_TOKEN`` and
    ``WORKGANG_CONTROL_KEY`` from ``environ`` (default ``os.environ``), so no session the server starts
    inherits them, whatever its security profile."""
    env = os.environ if environ is None else environ
    if str(config.get("server.token", "") or "").strip():
        raise ValueError(
            "server.token is set in .workgang/config.toml, which is committed: every worktree, container and "
            f"clone can read it. Remove it, and put the token in the {TOKEN_ENV} environment variable or in "
            f"{token_file(env)} instead.")
    token = (env.pop(TOKEN_ENV, "") or "").strip()
    env.pop(KEY_ENV, None)
    if token:
        return _checked(token, TOKEN_ENV)
    path = token_file(env)
    if _inside(path, repo):
        raise ValueError(f"the server token file {path} is inside the repository; keep it outside every "
                         "repository and worktree")
    try:
        return _checked(path.read_text(encoding="utf-8").strip(), str(path))
    except (FileNotFoundError, NotADirectoryError):
        return ""
    except OSError as e:
        raise ValueError(f"could not read the server token file {path}: {e}") from None


def _checked(token: str, where: str) -> str:
    if token.lower().startswith(HASH_PREFIX):
        digest = token[len(HASH_PREFIX):].strip().lower()
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ValueError(f"{where}: a hashed token is sha256: followed by 64 hex digits")
        return HASH_PREFIX + digest
    return token


def client_token(environ: MutableMapping[str, str] | None = None) -> str:
    """The token a CLI client sends to a running server: ``$WORKGANG_TOKEN``, else :func:`token_file` (unless it
    holds only the token's hash)."""
    env = os.environ if environ is None else environ
    if env.get(TOKEN_ENV):
        return str(env[TOKEN_ENV]).strip()
    try:
        value = token_file(env).read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return "" if value.startswith(HASH_PREFIX) else value


def token_hash(token: str) -> str:
    """What to put in the token file instead of the token itself: ``sha256:<hex>``."""
    return HASH_PREFIX + hashlib.sha256(token.encode("utf-8")).hexdigest()


def token_matches(supplied: str, token: str) -> bool:
    """Does ``supplied`` match ``token``, given as the token itself or as :func:`token_hash`? Constant time."""
    if not (supplied and token):
        return False
    if token.startswith(HASH_PREFIX):
        return secrets.compare_digest(token_hash(supplied), token.lower())
    return secrets.compare_digest(supplied.encode("utf-8"), token.encode("utf-8"))


def cookie_header(secret: str, max_age_s: float, secure: bool) -> str:
    """The Set-Cookie value for a session (T103: HttpOnly, SameSite=Strict, Secure over HTTPS)."""
    parts = [f"{COOKIE}={secret}", "Path=/", "HttpOnly", "SameSite=Strict", f"Max-Age={int(max_age_s)}"]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def clear_cookie_header(secure: bool) -> str:
    return f"{COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0" + ("; Secure" if secure else "")


def qr_svg(text: str) -> str:
    """An SVG QR code for ``text`` (segno), or "" if segno isn't installed."""
    try:
        import segno
    except ImportError:
        return ""
    import io
    buf = io.BytesIO()
    segno.make(text, error="m").save(buf, kind="svg", scale=6, border=2, dark="#1D2B36", light="#ffffff",
                                     xmldecl=False, svgns=True)
    return buf.getvalue().decode()


def qr_terminal(text: str) -> str:
    """The QR code drawn with block characters for a terminal, or "" if segno isn't installed."""
    try:
        import segno
    except ImportError:
        return ""
    import io
    buf = io.StringIO()
    segno.make(text, error="m").terminal(out=buf, compact=True, border=2)
    return buf.getvalue()
