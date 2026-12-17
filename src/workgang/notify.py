"""Notifications when something needs you: a webhook and/or a desktop notification.

Configured in ``[notify]``. Sending happens on a daemon thread, so a slow or broken webhook never
holds up the engine; failures are logged and shown as a warning event.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import urllib.request
from typing import Any, Callable

log = logging.getLogger("workgang.notify")

TITLES = {
    "question": "has a question",
    "review": "wants a review",
    "permission": "needs a permission",
    "external": "waits for outside data",
    "error": "needs attention",
    "pr": "",
}


def describe(kind: str, task_id: str, title: str, payload: dict[str, Any]) -> tuple[str, str]:
    """(headline, detail) for an inbox item or PR event."""
    head = f"{task_id} {TITLES.get(kind, kind)}".strip()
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
    detail = f"{title}: {detail}" if detail else title
    return head, detail[:400]


def build_request(fmt: str, url: str, head: str, detail: str, link: str,
                  extra: dict[str, Any]) -> urllib.request.Request:
    text = f"{head}\n{detail}" + (f"\n{link}" if link else "")
    headers = {"Content-Type": "application/json", "User-Agent": "workgang"}
    if fmt == "slack":
        body = json.dumps({"text": text}).encode()
    elif fmt == "discord":
        body = json.dumps({"content": text[:1900]}).encode()
    elif fmt == "ntfy":
        body = (detail + (f"\n{link}" if link else "")).encode()
        headers = {"Title": head.encode("ascii", "replace").decode(), "User-Agent": "workgang"}
        if link:
            headers["Click"] = link
    else:
        body = json.dumps({"title": head, "text": detail, "link": link, **extra}).encode()
    return urllib.request.Request(url, data=body, headers=headers, method="POST")


def desktop(head: str, detail: str) -> None:
    """Best-effort desktop notification. Text goes through environment variables, never a shell."""
    env = {**os.environ, "WG_TITLE": head, "WG_BODY": detail}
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
        self.notify(kind, task_id, item_payload)

    def escalate(self, kind: str, task_id: str, payload: dict[str, Any], held: list[str]) -> bool:
        """Escalate an urgent blocker: one notification saying how much work waits on it, sent whatever
        ``notify.on`` says (``notify.escalate = false`` turns it off). The engine calls this once per item."""
        if not self.config.get("notify.escalate", True) or not self.enabled():
            return False
        _, detail = describe(kind, task_id, self.task_title(task_id), payload)
        head = f"Urgent: {task_id} {TITLES.get(kind, kind)} and {len(held)} tasks wait on it".replace("  ", " ")
        self.notify("urgent", task_id, payload, head=head, detail=f"{detail}"[:400])
        return True

    def notify(self, kind: str, task_id: str, payload: dict[str, Any], head: str = "", detail: str = "") -> None:
        if not head:
            head, detail = describe(kind, task_id, self.task_title(task_id), payload)
        base = str(self.config.get("notify.base_url") or "").rstrip("/")
        link = f"{base}/#/inbox" if base and kind != "pr" else (str(payload.get("url") or "") if kind == "pr" else "")
        msg = {"kind": kind, "task_id": task_id, "head": head, "detail": detail, "link": link}
        self.sent.append(msg)
        if self.synchronous:
            self._send(msg)
        else:
            threading.Thread(target=self._send, args=(msg,), daemon=True, name="workgang-notify").start()

    def _send(self, msg: dict[str, Any]) -> None:
        url = self.webhook_url()
        if url:
            try:
                req = build_request(str(self.config.get("notify.format") or "json"), url, msg["head"],
                                    msg["detail"], msg["link"], {"kind": msg["kind"], "task_id": msg["task_id"]})
                urllib.request.urlopen(req, timeout=15).close()
            except Exception as e:  # never let a notification break anything
                log.warning("webhook notification failed: %s", e)
                self.warn(f"notification webhook failed: {e}")
        if self.config.get("notify.desktop"):
            try:
                desktop(msg["head"], msg["detail"])
            except Exception as e:
                log.warning("desktop notification failed: %s", e)
