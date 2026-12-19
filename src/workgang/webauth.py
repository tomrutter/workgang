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
the server token for a cookie, so the token can leave the URL). Only ``paired`` sessions count as remote
devices for the desktop-only rule.
"""
from __future__ import annotations

import hashlib
import ipaddress
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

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
    revoked_at REAL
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
                 clock: Any = time.time):
        self.clock = clock
        self.idle_s = float(idle_days) * 86400
        self.max_s = float(max_days) * 86400
        self._lock = threading.Lock()
        self._pairings: dict[str, Pairing] = {}
        self._fails: dict[str, _Fails] = {}
        self.lockouts: list[dict[str, Any]] = []      # shown on the desktop (Settings → Devices)
        self.on_lockout: Any = None                   # callable(address), set by the server
        self.on_new_device: Any = None                # callable(Session), set by the server
        self.db = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute(SCHEMA)
        self._seen: dict[str, float] = {}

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
                        " last_address) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (s.id, _sha(secret), s.kind, s.name, s.user_agent, now, now, address))
        if kind == "paired" and self.on_new_device:
            self.on_new_device(s)
        return secret, s

    @staticmethod
    def _row(r: sqlite3.Row) -> Session:
        return Session(id=r["id"], kind=r["kind"], name=r["name"], user_agent=r["user_agent"],
                       created_at=r["created_at"], last_seen=r["last_seen"], last_address=r["last_address"],
                       revoked_at=r["revoked_at"])

    def check(self, secret: str, address: str = "") -> Session | None:
        """The live session for a cookie value, or None (unknown, revoked, idle too long or too old)."""
        if not secret:
            return None
        r = self.db.execute("SELECT * FROM web_sessions WHERE secret_sha256 = ?", (_sha(secret),)).fetchone()
        if r is None:
            return None
        s = self._row(r)
        now = self.clock()
        if s.revoked_at or now - s.last_seen > self.idle_s or now - s.created_at > self.max_s:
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
        return [s for s in rows if not s.revoked_at and now - s.last_seen <= self.idle_s
                and now - s.created_at <= self.max_s]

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
