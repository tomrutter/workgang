"""The capability matrix in ``docs/models-and-agents.md``, generated from the backends' own declarations.

``python -m workgang.runner.capabilities docs/models-and-agents.md`` rewrites the table between the
``capability-matrix`` markers; ``tests/test_backend_contract.py`` fails when the page and the declarations
disagree. Columns are the built-in Claude backend and the CLI presets with no overrides."""
from __future__ import annotations

import dataclasses
import sys
from pathlib import Path
from typing import Any

from .protocol import USAGE_FIELDS, Capabilities

START = "<!-- capability-matrix:start (generated: python -m workgang.runner.capabilities docs/models-and-agents.md) -->"
END = "<!-- capability-matrix:end -->"

# field -> (what it means, what Workgang does when the backend lacks it)
FIELDS: dict[str, tuple[str, str]] = {
    "resume": ("Continue an earlier session", "Every run starts fresh with the full briefing plus what happened since"),
    "summarise": ("Write a handoff summary of its session",
                  "Handoffs to a fresh session use the branch's git log, without a summary run"),
    "live_messages": ("When a message reaches a running session",
                      "`none`: messages and shared notes wait for the task's next run"),
    "live_questions": ("Wait for the user's answer mid-run",
                       "A question ends the run and waits in the inbox (no live window)"),
    "workgang_tools": ("How it reports back", "`markers`: `WORKGANG-RESULT:` lines at the end of its output"),
    "tool_gating": ("Workgang checks each tool call first (permissions, write scope)",
                    "`none`: the agent's own flags decide; the merge gate protects `main`; no permission requests"),
    "transcript": ("What the activity log shows", "`lines`: output in 40-line chunks; `final`: only the end"),
    "interrupt": ("How cancel and take-over stop a run", "`kill`: stopped at once (the process, or the SDK client, is closed)"),
    "usage": ("Figures it reports", "No `cost`: spending is unknown, see below; no `context`: no context handoff"),
    "budget_enforcement": ("Who stops a run at its USD budget", "`none`: dollar caps can't stop a run"),
    "reviewer": ("Can run as the reviewer (`gate.reviewer_agent`)", "Refused when the config is loaded"),
    "takeover": ("**Take over** resumes its session in a terminal", "The terminal opens a plain shell in the worktree"),
    "efforts": ("Effort values it accepts", "`ignored`: an effort set on the task is refused; per-kind defaults are dropped"),
    "security_profiles": ("Security profiles it can run under",
                          "`restricted` needs a CLI profile's `restricted_command`; `sandboxed` runs a CLI agent in a "
                          "container (`security.sandbox.image`), not yet the Claude backend"),
    "session_identity": ("When its session id is known", "`none`: it can't be resumed or taken over"),
    "model_selection": ("Runs the model Workgang picks", "Runs the agent's own default model"),
    "worktree": ("Runs in a per-task git worktree", "Not used by any built-in backend"),
}


def reference_backends() -> list[tuple[str, Any]]:
    """(column title, backend) for the documented matrix."""
    from .claude import ClaudeBackend
    from .cli import CliBackend
    return [("Claude", ClaudeBackend(None)), ("Codex", CliBackend({"preset": "codex"}, "codex")),
            ("Gemini", CliBackend({"preset": "gemini"}, "gemini")),
            ("Copilot CLI", CliBackend({"preset": "copilot"}, "copilot"))]


def cell(value: Any) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, frozenset):
        order = [*USAGE_FIELDS, "trusted-local", "restricted", "sandboxed"]
        items = sorted(value, key=lambda v: (order.index(v) if v in order else len(order), v))
        return ", ".join(items) if items else "none"
    if isinstance(value, tuple):
        return f"{value[0]}–{value[-1]}" if len(value) > 2 else ", ".join(value) if value else "ignored"
    return f"`{value}`"


def render(columns: list[tuple[str, Capabilities]] | None = None) -> str:
    """The matrix as a Markdown table (one row per capability)."""
    if columns is None:
        columns = [(title, b.capabilities()) for title, b in reference_backends()]
    names = [f.name for f in dataclasses.fields(Capabilities)]
    missing = sorted(set(names) ^ set(FIELDS))
    if missing:
        raise AssertionError(f"capabilities without a documented meaning (or stale ones): {missing}")
    head = ["Capability", *(t for t, _ in columns), "When it is missing or limited"]
    lines = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for name in names:
        meaning, without = FIELDS[name]
        lines.append("| " + " | ".join([f"`{name}`: {meaning}", *(cell(getattr(c, name)) for _, c in columns),
                                        without]) + " |")
    return "\n".join(lines)


def block() -> str:
    return f"{START}\n{render()}\n{END}"


def current(text: str) -> str | None:
    """The generated block as it is in a page, or None when the markers are missing."""
    a, b = text.find(START), text.find(END)
    if a < 0 or b < a:
        return None
    return text[a:b + len(END)]


def update(path: Path) -> bool:
    """Rewrite the block in ``path``; True if it changed."""
    text = path.read_text(encoding="utf-8")
    old = current(text)
    if old is None:
        raise SystemExit(f"{path}: no capability-matrix markers")
    new = text.replace(old, block())
    if new != text:
        path.write_text(new, encoding="utf-8", newline="\n")
    return new != text


if __name__ == "__main__":   # pragma: no cover
    for arg in sys.argv[1:] or ["docs/models-and-agents.md"]:
        print(f"{arg}: {'updated' if update(Path(arg)) else 'up to date'}")
