"""The inbox on GitHub (G2, T69): an optional extra for CI runs, where nobody is at the web UI.

Each open inbox item becomes one issue, labelled ``workgang`` and ``workgang:<type>``. People answer with a comment;
an answer is only taken from someone with write access to the repository. When an item is answered (on GitHub or
anywhere else) its issue is closed. The item-to-issue map lives in state (setting ``github_inbox``), so a run on a
new runner with the restored snapshot carries on where the last one stopped.

``respond`` reads every comment it hasn't seen on every open Workgang issue, not just the one that triggered the
workflow, so a run that GitHub cancelled in a concurrency queue loses nothing.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .models import InboxType
from .redact import Redactor

if TYPE_CHECKING:
    from .engine import Engine

SETTING = "github_inbox"
MARK = "<!-- workgang -->"
WRITERS = {"admin", "maintain", "write"}
LABEL = "workgang"
_FENCE = re.compile(r"```(?:json)?\s*\n(.*?)\n```", re.S)
_CMD = re.compile(r"^\s*/([a-z-]+)\b[ \t]*(.*)$", re.S)

HOW = {
    InboxType.QUESTION: ("Reply with the option's number or label, or with your own answer. For several questions, "
                         "answer one per line, in order."),
    InboxType.REVIEW: "Reply `/approve` (optionally with a note), `/request-changes <what to change>` or `/reject <why>`.",
    InboxType.PERMISSION: "Reply `/allow-once` or `/deny`. For a standing grant, use the web UI or a JSON answer.",
    InboxType.EXTERNAL: "Reply `/done` (optionally with a note) once it has happened.",
    InboxType.ERROR: "Reply `/retry` (optionally with guidance), `/restart`, `/cancel` or `/reject`.",
    InboxType.CHECK: ("Reply `/pass`, `/fail <why>` or `/waive <reason>`. For changes to control files, `/pass` "
                      "approves them and `/fail <why>` refuses them; they can't be waived."),
}
COMMANDS: dict[InboxType, dict[str, tuple[str, str]]] = {   # command -> (response key, value)
    InboxType.REVIEW: {"approve": ("verdict", "approve"), "request-changes": ("verdict", "changes"),
                       "reject": ("verdict", "reject")},
    InboxType.PERMISSION: {"allow-once": ("decision", "once"), "deny": ("decision", "deny")},
    InboxType.EXTERNAL: {"done": ("", "")},
    InboxType.ERROR: {"retry": ("action", "retry"), "restart": ("action", "restart"), "cancel": ("action", "cancel"),
                      "reject": ("action", "reject")},
    InboxType.CHECK: {"pass": ("verdict", "pass"), "fail": ("verdict", "fail"), "waive": ("verdict", "waive")},
}
NEEDS_TEXT = {("request-changes",), ("reject",), ("fail",), ("waive",)}


class AnswerError(ValueError):
    """A comment that isn't a valid answer; the message is posted back to explain the format."""


# ==== rendering ===============================================================================================
def _type(item: Any) -> InboxType:
    return InboxType(str(item.type))


def title(item: Any) -> str:
    p, typ = item.payload, _type(item)
    qs = p.get("questions") or []
    what = (qs[0].get("question") if qs else "") or p.get("title") or p.get("check_id") or p.get("path") \
        or p.get("command") or p.get("reason") or p.get("kind") or ""
    what = " ".join(str(what).split())
    return f"[{item.task_id}] {typ.value.capitalize()}: {what[:90]}".rstrip(": ")


def body(item: Any, redactor: Redactor) -> str:
    p, typ = item.payload, _type(item)
    lines = [MARK, f"Workgang task **{item.task_id}** needs you ({typ.value}, inbox item #{item.id}).", ""]
    if p.get("context"):
        lines += [str(p["context"]), ""]
    for i, q in enumerate(p.get("questions") or [], 1):
        lines.append(f"### {i}. {q.get('question', '')}")
        for n, o in enumerate(q.get("options") or [], 1):
            desc = f": {o['description']}" if o.get("description") else ""
            lines.append(f"{n}. **{o.get('label', '')}**{desc}")
            if o.get("preview"):
                lines += ["", "```", str(o["preview"])[:3000], "```"]
        if q.get("multiSelect"):
            lines.append("_More than one may be chosen: separate them with commas._")
        lines.append("")
    for key in ("title", "path", "summary", "description", "check_id", "url"):
        if p.get(key):
            lines += [f"**{key.replace('_', ' ').capitalize()}:** {str(p[key])[:2000]}", ""]
    for key in ("command", "cwd", "reason") + (("body",) if typ == InboxType.EXTERNAL else ()):
        if p.get(key):
            lines += [f"**{key.capitalize()}:**", "```", str(p[key])[:6000], "```", ""]
    lines += ["---", f"**How to answer:** {HOW.get(typ, 'Reply with a JSON answer.')} A fenced ```json block is "
              "taken as the full answer, in the same format as `workgang respond`. Only people with write access "
              "to this repository can answer."]
    return redactor.text("\n".join(lines))


# ==== parsing =================================================================================================
def parse(item: Any, text: str) -> dict[str, Any]:
    """The inbox response for a comment, or AnswerError."""
    typ = _type(item)
    m = _FENCE.search(text)
    if m:
        try:
            d = json.loads(m.group(1))
        except ValueError as e:
            raise AnswerError(f"the JSON block doesn't parse: {e}") from e
        if not isinstance(d, dict):
            raise AnswerError("the JSON block must be an object")
        return d
    text = text.strip()
    if not text:
        raise AnswerError("the comment is empty")
    if typ == InboxType.QUESTION:
        return _parse_question(item.payload.get("questions") or [], text)
    cmd = _CMD.match(text)
    table = COMMANDS.get(typ, {})
    if not cmd or cmd.group(1) not in table:
        raise AnswerError(f"that isn't an answer this item understands. {HOW.get(typ, '')}")
    name, rest = cmd.group(1), cmd.group(2).strip()
    if (name,) in NEEDS_TEXT and not rest:
        raise AnswerError(f"`/{name}` needs a reason after it")
    key, value = table[name]
    resp: dict[str, Any] = {key: value} if key else {}
    if rest:
        resp["reason" if name == "waive" else "note" if typ == InboxType.EXTERNAL else "text"] = rest
    return resp


def _parse_question(qs: list[dict[str, Any]], text: str) -> dict[str, Any]:
    if not qs:
        return {"text": text}
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()] if len(qs) > 1 else [text]
    if len(lines) != len(qs):
        raise AnswerError(f"there are {len(qs)} questions: answer each on its own line, in order")
    answers: dict[str, Any] = {}
    for q, line in zip(qs, lines):
        line = re.sub(r"^\s*(?:q?\d+[.):]\s+)", "", line, flags=re.I) if len(qs) > 1 else line
        parts = [x.strip() for x in line.split(",")] if q.get("multiSelect") else [line]
        picked = [_option(q, x) for x in parts]
        answers[q["id"]] = picked if q.get("multiSelect") else picked[0]
    return {"answers": answers}


def _option(q: dict[str, Any], s: str) -> str:
    opts = q.get("options") or []
    if s.isdigit() and opts:
        n = int(s)
        if not 1 <= n <= len(opts):
            raise AnswerError(f"there is no option {n} for “{q.get('question', '')}” (1 to {len(opts)})")
        return str(opts[n - 1]["label"])
    for o in opts:
        if str(o.get("label", "")).lower() == s.lower():
            return str(o["label"])
    return s   # free text is a valid answer


# ==== sync and respond ========================================================================================
@dataclass
class Result:
    opened: list[int] = field(default_factory=list)      # issue numbers
    closed: list[int] = field(default_factory=list)
    answered: list[int] = field(default_factory=list)    # inbox item ids
    refused: list[str] = field(default_factory=list)     # "issue#comment: why"


def _map(engine: Engine) -> dict[str, dict[str, Any]]:
    return dict(engine.store.get_setting(SETTING, {}) or {})


def sync(engine: Engine, gh: Any, redactor: Redactor | None = None) -> Result:
    """Open an issue for each new inbox item; close the issues of items answered elsewhere."""
    redactor = redactor or Redactor.from_env(cfg=engine.config)
    res, mapping = Result(), _map(engine)
    open_items = {str(i.id): i for i in engine.store.inbox()}
    for iid, item in open_items.items():
        if iid in mapping:
            continue
        number, url = gh.create_issue(redactor.text(title(item)), body(item, redactor),
                                      [LABEL, f"{LABEL}:{_type(item).value}"])
        mapping[iid] = {"number": number, "url": url, "seen": [], "open": True}
        engine.store.set_setting(SETTING, mapping)   # saved per issue, so a crash can't post twice
        engine.store.emit("github_inbox", {"state": "opened", "item": int(iid), "issue": number, "url": url},
                          task_id=item.task_id)
        res.opened.append(number)
    for iid, m in mapping.items():
        if m.get("open") and iid not in open_items:
            gh.comment_issue(m["number"], f"{MARK}\nAnswered in Workgang. Closing.")
            gh.close_issue(m["number"])
            m["open"] = False
            res.closed.append(m["number"])
    engine.store.set_setting(SETTING, mapping)
    return res


async def respond(engine: Engine, gh: Any, issue: int | None = None) -> Result:
    """Take answers from new comments on open Workgang issues (all of them, or just ``issue``)."""
    res, mapping = Result(), _map(engine)
    perms: dict[str, str] = {}
    for iid, m in mapping.items():
        if not m.get("open") or (issue and m["number"] != issue):
            continue
        item = engine.store.inbox_item(int(iid))
        seen = set(m.get("seen") or [])
        for c in gh.issue_comments(m["number"]):
            if c["id"] in seen:
                continue
            seen.add(c["id"])
            m["seen"] = sorted(seen)
            engine.store.set_setting(SETTING, mapping)
            if MARK in c["body"] or not item or not item.open:
                continue
            user = c["user"]
            if user not in perms:
                perms[user] = gh.permission(user)
            if perms[user] not in WRITERS:
                gh.comment_issue(m["number"], f"{MARK}\n@{user} this answer was ignored: only people with write "
                                              "access to the repository can answer Workgang.")
                res.refused.append(f"{m['number']}#{c['id']}: no write access")
                continue
            try:
                response = parse(item, c["body"])
                response.setdefault("by", user)
                await engine.respond(item.id, response)
            except ValueError as e:   # AnswerError, or the engine refusing the answer
                gh.comment_issue(m["number"], f"{MARK}\nI couldn't use that answer: {e}")
                res.refused.append(f"{m['number']}#{c['id']}: {e}")
                continue
            gh.comment_issue(m["number"], f"{MARK}\nAnswer from @{user} recorded. Workgang carries on with "
                                          f"{item.task_id}.")
            gh.close_issue(m["number"])
            m["open"] = False
            res.answered.append(item.id)
            engine.store.emit("github_inbox", {"state": "answered", "item": item.id, "issue": m["number"],
                                               "by": user}, task_id=item.task_id)
            break
        engine.store.set_setting(SETTING, mapping)
    return res
