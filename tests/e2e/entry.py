"""Test-only entry point for the end-to-end harness (design .workgang/reviews/T82.md, decision 1).

    python tests/e2e/entry.py [--hold POINT[@N] MARKER]... [--bulk-write N MARKER] <workgang arguments>

Arms each named fault point so that, the Nth time it is reached, the process writes MARKER and then blocks until
it is killed (for the ``*.during`` points, after starting the step's own subprocess), so the harness can kill a
real process at an exact step. Then runs ``workgang.cli.main``. This file
is not part of the package: nothing an installed ``workgang`` can be told to do arms a fault point.

``--bulk-write N MARKER`` (T91) turns the Nth database transaction into a large one: before it commits, it keeps
inserting padded event rows, writes MARKER once several megabytes are pending, and goes on writing until it is
killed, so the kill lands in the middle of a large SQLite write.
"""
from __future__ import annotations

import contextlib
import subprocess
import sys
import time
from pathlib import Path

from workgang import faults
from workgang.cli import main
from workgang.store import Store

BULK_ROWS_BEFORE_MARKER = 2000          # about 8 MB of padding pending when the marker appears
BULK_PAD = "x" * 4000


def _hold(marker: str):
    def action(ctx: dict) -> None:
        # The ``*.during`` points describe the step's own subprocess: start it, so the kill lands while it is
        # really running (a gate command), or after it stopped part-way (a rebase left in progress, ``settle``).
        argv = ctx.get("argv")
        if argv:
            p = subprocess.Popen(argv, cwd=ctx.get("cwd"), shell=isinstance(argv, str), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                p.wait(timeout=float(ctx.get("settle", 0)) or 0.5)
        Path(marker).write_text("held\n", encoding="utf-8")
        while True:   # until killed
            time.sleep(3600)
    return action


def _bulk_write(nth: int, marker: str) -> None:
    original = Store.transaction
    seen = {"n": 0}

    @contextlib.contextmanager
    def transaction(self: Store):
        with original(self):
            yield
            if self._tx_depth != 1:
                return
            seen["n"] += 1
            if seen["n"] != nth:
                return
            for i in range(10**7):   # until killed, inside the open transaction
                self.db.execute("INSERT INTO events(task_id,type,data,ts,v,actor) VALUES(NULL,'bulk',?,?,1,'system')",
                                (f'{{"i": {i}, "pad": "{BULK_PAD}"}}', time.time()))
                if i == BULK_ROWS_BEFORE_MARKER:
                    Path(marker).write_text("held\n", encoding="utf-8")
            while True:
                time.sleep(3600)

    Store.transaction = transaction   # type: ignore[method-assign]


def run(argv: list[str]) -> None:
    while argv and argv[0] in ("--hold", "--bulk-write"):
        flag, spec, marker, argv = argv[0], argv[1], argv[2], argv[3:]
        if flag == "--bulk-write":
            _bulk_write(int(spec), marker)
            continue
        name, _, nth = spec.partition("@")
        faults.arm(name, nth=int(nth or 1), action=_hold(marker))
    main(argv)


if __name__ == "__main__":
    run(sys.argv[1:])
