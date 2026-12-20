"""A stand-in in front of a real program (git, or the fake gh) for the failure tests (T91).

    python shim.py <real program> <arguments>...

Passes every call through to the real program, except the Nth call whose arguments match ``$WG_SHIM_HOLD``:

    WG_SHIM_HOLD = "<word>@<N>:<mode>"      e.g. "update-ref@1:after", "rebase@1:kill"

``<word>`` is matched against the arguments (the git subcommand, or ``pr`` / ``view`` for gh). Modes:

- ``before``: write the marker and block (Workgang is killed while it waits on this call; nothing ran);
- ``after``: run the real call, then write the marker and block (it did its work, Workgang never heard);
- ``die``: exit 137 at once without running (the program was killed before it did anything);
- ``kill``: run the real call and kill it part-way (a rebase: paused after its first pick and killed there, so
  the rebase is left in progress), then exit 137.

The marker (``$WG_SHIM_DIR/<word>.held``) holds this process's id, so the test can kill it too.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path


def held(marker: Path) -> None:
    marker.write_text(str(os.getpid()), encoding="utf-8")
    while True:   # until killed
        time.sleep(3600)


def nth_match(word: str, folder: Path) -> int:
    """Count this matching call (an append is atomic enough for the few calls a test makes)."""
    counter = folder / f"{word}.count"
    with open(counter, "a", encoding="utf-8") as f:
        f.write("x")
    return counter.stat().st_size


def kill_mid_rebase(argv: list[str]) -> int:
    """Run the rebase so that it pauses after its first pick (``--exec`` a long sleep, and ``--force-rebase`` so it
    picks even when the branch is already up to date), and kill git there: the rebase is left in progress."""
    at = argv.index("rebase") + 1
    p = subprocess.Popen([*argv[:at], "--force-rebase", "--exec", "sleep 30", *argv[at:]])
    state = subprocess.run([argv[0], "rev-parse", "--git-path", "rebase-merge"], capture_output=True, text=True)
    folder = Path(state.stdout.strip())
    deadline = time.time() + 30
    while not (folder / "done").exists() and p.poll() is None and time.time() < deadline:
        time.sleep(0.02)
    mid = folder.exists() and p.poll() is None
    p.kill()
    p.wait()
    (Path(os.environ["WG_SHIM_DIR"]) / "rebase.killed").write_text("mid-rebase\n" if mid else "finished first\n",
                                                                  encoding="utf-8")
    return 137


def main(argv: list[str]) -> int:
    spec = os.environ.get("WG_SHIM_HOLD", "")
    if spec:
        target, _, mode = spec.partition(":")
        word, _, n = target.partition("@")
        if word in argv[1:]:
            folder = Path(os.environ["WG_SHIM_DIR"])
            if nth_match(word, folder) == int(n or 1):
                marker = folder / f"{word}.held"
                if mode == "before":
                    held(marker)
                if mode == "die":
                    marker.write_text("died\n", encoding="utf-8")
                    return 137
                if mode == "kill":
                    return kill_mid_rebase(argv)
                code = subprocess.run(argv).returncode
                if mode == "after":
                    held(marker)
                return code
    return subprocess.run(argv).returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
