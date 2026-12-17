"""One question format for both Claude Code's built-in AskUserQuestion tool and Workgang's ask_user.

Normalised question::

    {"id": "q1", "question": "Which database?", "header": "Database",
     "options": [{"label": "SQLite", "description": "Single file, zero setup", "preview": "..."}],
     "multiSelect": false}

A response from the GUI is ``{"answers": {"q1": "SQLite" | ["A", "B"] | "free text"}, "text": "..."}``,
where ``text`` is an optional reply in the user's own words.
"""
from __future__ import annotations

from typing import Any


def normalise(raw: list[Any] | None) -> list[dict[str, Any]]:
    out = []
    for i, q in enumerate(raw or []):
        if isinstance(q, str):
            q = {"question": q}
        text = str(q.get("question") or q.get("text") or "").strip()
        opts = []
        for o in q.get("options") or []:
            if isinstance(o, str):
                opts.append({"label": o, "description": ""})
            elif isinstance(o, dict) and o.get("label"):
                d = {"label": str(o["label"]), "description": str(o.get("description", ""))}
                if o.get("preview"):
                    d["preview"] = str(o["preview"])
                opts.append(d)
        header = str(q.get("header") or "").strip() or f"Question {i + 1}"
        out.append({"id": str(q.get("id") or f"q{i + 1}"), "question": text, "header": header[:24],
                    "options": opts, "multiSelect": bool(q.get("multiSelect", q.get("multi", False)))})
    return [q for q in out if q["question"]]


def answer_of(q: dict[str, Any], response: dict[str, Any]) -> Any:
    a = (response.get("answers") or {}).get(q["id"])
    if a is None:
        a = (response.get("answers") or {}).get(q["question"])
    if isinstance(a, list):
        a = [str(x) for x in a if str(x).strip()]
        return a or None
    if a is None or not str(a).strip():
        return None
    return str(a)


def format_answers(questions: list[dict[str, Any]], response: dict[str, Any]) -> str:
    """Markdown for the decision log and for the session's next message."""
    lines = []
    for q in questions:
        a = answer_of(q, response)
        shown = ", ".join(a) if isinstance(a, list) else a
        lines.append(f"- **{q['question']}** — {shown if shown else '(no answer)'}")
    extra = str(response.get("text", "")).strip()
    if extra:
        lines.append(f"- Additional note: {extra}")
    return "\n".join(lines)


def ask_user_question_result(original_input: dict[str, Any], questions: list[dict[str, Any]],
                             response: dict[str, Any]) -> dict[str, Any]:
    """updated_input for Claude Code's AskUserQuestion: answers keyed by question text."""
    answers: dict[str, Any] = {}
    for q in questions:
        a = answer_of(q, response)
        if a is not None:
            answers[q["question"]] = a
    out: dict[str, Any] = {"questions": original_input.get("questions", []), "answers": answers}
    text = str(response.get("text", "")).strip()
    if text and not answers:
        out["response"] = text          # a reply in the user's own words instead of picking options
    elif text:
        last = next(q["question"] for q in reversed(questions) if q["question"] in answers)
        prev = answers[last]
        prev = ", ".join(prev) if isinstance(prev, list) else prev
        answers[last] = f"{prev} (note from the user: {text})"
    return out
