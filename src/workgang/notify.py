"""Notifications when something needs you: a webhook and/or a desktop notification.

Configured in ``[notify]``. Sending happens on a daemon thread, so a slow or broken webhook never
holds up the engine; failures are logged and shown as a warning event.
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from typing import Any, Callable
from urllib.parse import urlsplit

log = logging.getLogger("workgang.notify")

TITLES = {
    "question": "has a question",
    "review": "wants a review",
    "permission": "needs a permission",
    "external": "waits for outside data",
    "error": "needs attention",
    "pr": "",
}


# ntfy priority (1 min .. 5 max) and tags (emoji short codes shown on the phone) per kind (T112, T103 section 5)
PRIORITY = {"device": "high", "permission": "high", "error": "high", "urgent": "urgent", "question": "default", "review": "default",
            "external": "low", "pr": "low"}
TAGS = {"device": "iphone", "permission": "lock", "error": "warning", "urgent": "rotating_light", "question": "question",
        "review": "eyes", "external": "inbox_tray", "pr": "white_check_mark"}
DETAIL_LEVELS = ("full", "title", "none")
PUBLIC_NTFY = {"ntfy.sh"}


def detail_level(config: Any, url: str = "") -> str:
    """How much task text goes into a notification: ``notify.detail`` = full | title | none | auto (default).
    ``auto`` is ``none`` for the public ntfy.sh server (a third party, where the topic name may be the only
    password) and ``full`` otherwise."""
    level = str(config.get("notify.detail") or "auto").strip().lower()
    if level in DETAIL_LEVELS:
        return level
    host = (urlsplit(url).hostname or "").lower() if url else ""
    return "none" if host in PUBLIC_NTFY or host.endswith(".ntfy.sh") else "full"


def topic_problem(url: str, token: str = "") -> str:
    """Why an ntfy.sh topic URL is guessable, or "" (only the public server: a topic name is its password there)."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if token or not (host in PUBLIC_NTFY or host.endswith(".ntfy.sh")):
        return ""
    topic = parts.path.strip("/").split("/")[0]
    if len(topic) < 20:
        return f"the ntfy.sh topic is {len(topic)} characters long; anyone who guesses it can read your pushes"
    if re.fullmatch(r"[a-z]+(?:[-_.][a-z]+)*[-_.]?\d{0,4}", topic.lower()):
        return "the ntfy.sh topic looks like words; anyone who guesses it can read your pushes"
    return ""


def random_topic_url() -> str:
    return f"https://ntfy.sh/workgang-{secrets.token_hex(12)}"


def describe(kind: str, task_id: str, title: str, payload: dict[str, Any], level: str = "full") -> tuple[str, str]:
    """(headline, detail) for an inbox item or PR event. ``level`` (see ``detail_level``) leaves out the
    question or request text ("title") or the task title as well ("none")."""
    head = f"{task_id} {TITLES.get(kind, kind)}".strip()
    if level == "none":
        if kind == "pr":
            head = f"{task_id}: pull request {payload.get('state', '')}".strip()
        return f"Workgang: {head}", ""
    if kind == "question":
        qs = payload.get("questions") or []
        detail = "; ".join(str(q.get("question", "")) for q in qs[:3])
    elif kind == "review":
        detail = str(payload.get("summary") or payload.get("path") or "")
    elif kind == "permission":
        detail = str(payload.get("describe") or payload.get("reason") or "")
    elif kind == "error":
        detail = str(payload.get("reason") or "")
    elif kind == "pr":
        head = f"{task_id}: pull request {payload.get('state', '')}".strip()
        detail = str(payload.get("url") or "")
    else:
        detail = str(payload.get("body") or "")
    if level == "title":
        detail = ""
    detail = f"{title}: {detail}" if detail else title
    return head, detail[:400]


def build_request(fmt: str, url: str, head: str, detail: str, link: str,
                  extra: dict[str, Any], token: str = "") -> urllib.request.Request:
    text = f"{head}\n{detail}" + (f"\n{link}" if link else "")
    headers = {"Content-Type": "application/json", "User-Agent": "workgang"}
    if fmt == "slack":
        body = json.dumps({"text": text}).encode()
    elif fmt == "discord":
        body = json.dumps({"content": text[:1900]}).encode()
    elif fmt == "ntfy":
        body = (detail or head).encode()
        kind = str(extra.get("kind") or "")
        headers = {"Title": head.encode("ascii", "replace").decode(), "User-Agent": "workgang",
                   "Priority": PRIORITY.get(kind, "default"), "Tags": TAGS.get(kind, "bell")}
        if link:
            headers["Click"] = link
        if token:
            headers["Authorization"] = f"Bearer {token}"
    else:
        body = json.dumps({"title": head, "text": detail, "link": link, **extra}).encode()
    return urllib.request.Request(url, data=body, headers=headers, method="POST")


def desktop(head: str, detail: str) -> None:
    """Best-effort desktop notification. Text goes through environment variables, never a shell."""
    # a NUL can't go into the environment (ValueError); anything else is passed through as data, never as code
    env = {**os.environ, "WG_TITLE": head.replace("\0", ""), "WG_BODY": detail.replace("\0", "")}
    if sys.platform == "win32":
        ps = shutil.which("powershell") or shutil.which("pwsh")
        if not ps:
            return
        script = (
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null;"
            "$t = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
            "[Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
            "$n = $t.GetElementsByTagName('text');"
            "$n.Item(0).AppendChild($t.CreateTextNode($env:WG_TITLE)) | Out-Null;"
            "$n.Item(1).AppendChild($t.CreateTextNode($env:WG_BODY)) | Out-Null;"
            "$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe';"
            "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show("
            "[Windows.UI.Notifications.ToastNotification]::new($t))")
        cmd = [ps, "-NoProfile", "-NonInteractive", "-Command", script]
    elif sys.platform == "darwin":
        cmd = ["osascript", "-e",
               'display notification (system attribute "WG_BODY") with title (system attribute "WG_TITLE")']
    else:
        if not shutil.which("notify-send"):
            return
        cmd = ["notify-send", "--app-name=Workgang", head, detail]
    subprocess.run(cmd, env=env, capture_output=True, timeout=20, check=False)


class Notifier:
    """Listens to store events and notifies for inbox items (and PR updates) of the configured kinds."""

    def __init__(self, config: Any, task_title: Callable[[str], str],
                 warn: Callable[[str], None] = lambda s: None):
        self._config = config        # a Config, or a callable returning the current one
        self.task_title = task_title
        self.warn = warn
        self.sent: list[dict[str, Any]] = []      # what was sent (tests, the GUI)
        self.synchronous = False                  # tests: send on the calling thread
        self._seen: set[Any] = set()

    @property
    def config(self) -> Any:
        return self._config() if callable(self._config) else self._config

    def webhook_url(self) -> str:
        env = str(self.config.get("notify.webhook_url_env") or "")
        return (os.environ.get(env, "") if env else "") or str(self.config.get("notify.webhook_url") or "")

    def ntfy_token(self) -> str:
        """The ntfy access token, from the environment variable ``notify.ntfy_token_env`` names (never config)."""
        env = str(self.config.get("notify.ntfy_token_env") or "")
        return os.environ.get(env, "") if env else ""

    def enabled(self) -> bool:
        return bool(self.webhook_url() or self.config.get("notify.desktop"))

    def on_event(self, type_: str, payload: dict[str, Any]) -> None:
        data = payload.get("data") or {}
        if type_ == "inbox":
            item = data.get("item") or {}
            if not item.get("open", True) or item.get("id") in self._seen or data.get("new") is False:
                return    # updates and resolutions of an item (already notified when it arrived)
            self._seen.add(item.get("id"))
            kind = str(item.get("type", ""))
            item_payload = item.get("payload") or {}
        elif type_ == "pr":
            kind, item_payload = "pr", data
        else:
            return
        if kind not in (self.config.get("notify.on") or []) or not self.enabled():
            return
        task_id = str(payload.get("task_id") or "")
        self.notify(kind, task_id, item_payload, item_id=item.get("id") if type_ == "inbox" else None)

    def escalate(self, kind: str, task_id: str, payload: dict[str, Any], held: list[str],
                 item_id: Any = None) -> bool:
        """Escalate an urgent blocker: one notification saying how much work waits on it, sent whatever
        ``notify.on`` says (``notify.escalate = false`` turns it off). The engine calls this once per item."""
        if not self.config.get("notify.escalate", True) or not self.enabled():
            return False
        level = detail_level(self.config, self.webhook_url())
        _, detail = describe(kind, task_id, self.task_title(task_id), payload, level)
        head = f"Urgent: {task_id} {TITLES.get(kind, kind)} and {len(held)} tasks wait on it".replace("  ", " ")
        if level == "none":
            head = f"Workgang: {head}"
        self.notify("urgent", task_id, payload, head=head, detail=f"{detail}"[:400], item_id=item_id)
        return True

    def notify(self, kind: str, task_id: str, payload: dict[str, Any], head: str = "", detail: str = "",
               item_id: Any = None) -> None:
        if not head:
            head, detail = describe(kind, task_id, self.task_title(task_id), payload,
                                    detail_level(self.config, self.webhook_url()))
        link = self.link(kind, payload, item_id)
        msg = {"kind": kind, "task_id": task_id, "head": head, "detail": detail, "link": link}
        self.sent.append(msg)
        if self.synchronous:
            self._send(msg)
        else:
            threading.Thread(target=self._send, args=(msg,), daemon=True, name="workgang-notify").start()

    def link(self, kind: str, payload: dict[str, Any], item_id: Any = None) -> str:
        """Where a notification leads: the exact inbox item (``#/inbox/<id>``), the inbox, or a PR's URL.
        Carries no secret: a phone that isn't signed in lands on the sign-in page."""
        if kind == "pr":
            return str(payload.get("url") or "")
        base = str(self.config.get("notify.base_url") or "").rstrip("/")
        if not base:
            return ""
        if kind == "device":
            return f"{base}/#/settings"
        return f"{base}/#/inbox/{item_id}" if item_id not in (None, "") else f"{base}/#/inbox"

    def test(self) -> str:
        """Send one test notification now, on this thread; returns what happened (``workgang notify --test``)."""
        url = self.webhook_url()
        msg = {"kind": "question", "task_id": "T0", "head": "Workgang: test notification",
               "detail": "If you can read this, notifications work.", "link": self.link("question", {})}
        results = []
        if url:
            results.append(self._post(msg, url))
        if self.config.get("notify.desktop"):
            try:
                desktop(msg["head"], msg["detail"])
                results.append("desktop: sent")
            except Exception as e:
                results.append(f"desktop: failed ({e})")
        return "; ".join(results) or "notifications are off: set notify.webhook_url_env or notify.desktop"

    def _post(self, msg: dict[str, Any], url: str) -> str:
        req = build_request(str(self.config.get("notify.format") or "json"), url, msg["head"], msg["detail"],
                            msg["link"], {"kind": msg["kind"], "task_id": msg["task_id"]}, token=self.ntfy_token())
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return f"webhook: HTTP {r.status}"
        except urllib.error.HTTPError as e:
            return f"webhook: HTTP {e.code} {e.reason}"
        except Exception as e:
            return f"webhook: failed ({e})"

    def _send(self, msg: dict[str, Any]) -> None:
        url = self.webhook_url()
        if url:
            try:
                req = build_request(str(self.config.get("notify.format") or "json"), url, msg["head"],
                                    msg["detail"], msg["link"], {"kind": msg["kind"], "task_id": msg["task_id"]},
                                    token=self.ntfy_token())
                urllib.request.urlopen(req, timeout=15).close()
            except Exception as e:  # never let a notification break anything
                log.warning("webhook notification failed: %s", e)
                self.warn(f"notification webhook failed: {e}")
        if self.config.get("notify.desktop"):
            try:
                desktop(msg["head"], msg["detail"])
            except Exception as e:
                log.warning("desktop notification failed: %s", e)
