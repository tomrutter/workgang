"""Test-only entry point for the end-to-end harness (design .workgang/reviews/T82.md, decision 1).

    python tests/e2e/entry.py [--hold POINT[@N] MARKER]... <workgang arguments>

Arms each named fault point so that, the Nth time it is reached, the process writes MARKER and then blocks until
it is killed, so the harness can kill a real process at an exact step. Then runs ``workgang.cli.main``. This file
is not part of the package: nothing an installed ``workgang`` can be told to do arms a fault point.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

from workgang import faults
from workgang.cli import main


def _hold(marker: str):
    def action(ctx: dict) -> None:
        Path(marker).write_text("held\n", encoding="utf-8")
        while True:   # until killed
            time.sleep(3600)
    return action


def run(argv: list[str]) -> None:
    while argv and argv[0] == "--hold":
        spec, marker, argv = argv[1], argv[2], argv[3:]
        name, _, nth = spec.partition("@")
        faults.arm(name, nth=int(nth or 1), action=_hold(marker))
    main(argv)


if __name__ == "__main__":
    run(sys.argv[1:])
