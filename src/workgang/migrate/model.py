"""What a migration finds: sources of existing work, parsed into plans and tasks."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class MTask:
    key: str                      # unique across the inventory, e.g. "task-master:master:3"
    title: str
    body: str = ""
    depends_on: list[str] = field(default_factory=list)   # keys of other MTasks
    kind: str = "build"
    priority: int = 0
    done: bool = False            # finished in the source; not imported, listed in the plan for context
    ref: str = ""                 # where it came from: path[:line] or URL


@dataclass
class MPlan:
    key: str
    title: str
    body: str = ""
    ref: str = ""
    tasks: list[MTask] = field(default_factory=list)


@dataclass
class Source:
    format: str                   # detector id, e.g. "spec-kit"
    label: str                    # what to call it in reports
    paths: list[str]              # repo-relative files or folders it was read from
    plans: list[MPlan] = field(default_factory=list)
    fuzzy: bool = False           # prose: a Workgang planning task (Claude Code) turns paths into tasks
    note: str = ""

    @property
    def open_tasks(self) -> list[MTask]:
        return [t for p in self.plans for t in p.tasks if not t.done]

    @property
    def done_tasks(self) -> list[MTask]:
        return [t for p in self.plans for t in p.tasks if t.done]

    @property
    def importable(self) -> bool:
        return self.fuzzy and bool(self.paths) or bool(self.open_tasks)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["open"] = len(self.open_tasks)
        d["done"] = len(self.done_tasks)
        return d
