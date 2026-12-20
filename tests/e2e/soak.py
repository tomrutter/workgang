"""Soak mode for the failure tests (T91): seeded runs that kill Workgang at random points, again and again.

    python tests/e2e/soak.py [--runs N] [--seed S] [--kills K] [--keep DIR]

Each run builds the "crash" demonstration (two tasks that land in turn), then kills the real ``workgang`` process
up to K times at points drawn from the run's seed: a fault point of the landing or of its recovery, a git or gh
call held or killed under it (POSIX), or the middle of a large SQLite write. Each kill after the first lands while
the restarted process recovers from the one before. Then the runs go on unattended, and the result must be what
an uninterrupted run gives: every task done and landed exactly once, nothing left open or behind.

Run i uses seed S+i. A failure prints its seed, and the same seed replays the same kills:

    python tests/e2e/soak.py --runs 1 --seed <seed>

The nightly workflow .github/workflows/soak.yml runs it; ``--seed`` defaults to the time, printed first.
"""
from __future__ import annotations

import argparse
import random
import shutil
import sys
import tempfile
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Demo, git  # noqa: E402

POINTS = ["prepare.after_commit", "rebase.before", "rebase.during", "rebase.after", "gate.before", "gate.during",
          "gate.after", "tag.after", "land.before_cas", "land.after_cas", "land.after_checkout_sync",
          "land.after_record", "finish.after_ledger", "finish.after_status_done", "finish.after_spec_commit",
          "finish.during_worktree_removal"]
PR_POINTS = ["push.after", "pr.after_create", "prsync.after_fetch", "prsync.after_cas"]
GIT_CALLS = ["commit", "rebase", "update-ref", "worktree", "add"]
GH_CALLS = ["view", "create", "push"]


def plan(seed: int, kills: int) -> tuple[str, list[str]]:
    """The landing mode and the kills of one run, from its seed alone."""
    rnd = random.Random(seed)
    land = rnd.choice(["merge", "merge", "pr"])
    points = POINTS + (PR_POINTS if land == "pr" else [])
    calls = GIT_CALLS + (GH_CALLS if land == "pr" else [])
    out = []
    for _ in range(rnd.randint(1, kills)):
        kind = rnd.random()
        if kind < 0.6:
            out.append(f"{rnd.choice(points)}@{rnd.randint(1, 2)}")
        elif kind < 0.85 and sys.platform != "win32":
            out.append(f"call:{rnd.choice(calls)}@{rnd.randint(1, 3)}:{rnd.choice(['before', 'after'])}")
        else:
            out.append(f"bulk-write@{rnd.randint(1, 40)}")
    return land, out


def one(seed: int, kills: int, root: Path) -> list[str]:
    """Run one seeded soak run in ``root``; returns what happened (raises AssertionError on a failure)."""
    land, steps = plan(seed, kills)
    d = Demo(root, "crash", land=land, shim=sys.platform != "win32")
    before = d.main_sha()
    log = [f"land={land}"]
    for step in steps:
        try:
            if step.startswith("call:"):
                d.kill_held_call(d.hold_call(step[5:], runs=1))
            else:
                d.kill(d.hold(step, runs=1))
            log.append(f"killed at {step}")
        except AssertionError as e:   # the run finished, or went past, without reaching it: not a failure
            if "exited 0" not in str(e):
                raise
            log.append(f"not reached: {step}")
    d.run_until_settled()
    d.assert_consistent()
    rep = d.report(f"soak-{seed}")
    assert all(t["status"] == "done" and t["landed_sha"] for t in rep["tasks"]), rep["tasks"]
    subjects = git(d.repo, "log", "--format=%s", f"{before}..main").splitlines()
    for module in ("report", "search"):
        assert subjects.count(f"Add inventory.{module}") == 1, subjects
    return log


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--runs", type=int, default=10)
    ap.add_argument("--seed", type=int, default=None, help="first run's seed (default: the time)")
    ap.add_argument("--kills", type=int, default=3, help="most kills in one run")
    ap.add_argument("--keep", type=Path, default=None, help="keep each run's folder here (default: failures only)")
    args = ap.parse_args(argv)
    base = args.seed if args.seed is not None else int(time.time())
    print(f"soak: {args.runs} run(s) from seed {base}, up to {args.kills} kill(s) each", flush=True)
    failed: list[int] = []
    for i in range(args.runs):
        seed = base + i
        root = Path(tempfile.mkdtemp(prefix=f"soak-{seed}-"))
        started = time.time()
        try:
            log = one(seed, args.kills, root)
        except Exception:
            failed.append(seed)
            print(f"FAIL seed {seed} ({plan(seed, args.kills)}), folder {root}:\n{traceback.format_exc()}",
                  flush=True)
            print(f"  replay: python tests/e2e/soak.py --runs 1 --seed {seed} --kills {args.kills}", flush=True)
            continue
        print(f"ok   seed {seed} in {time.time() - started:.0f} s: {'; '.join(log)}", flush=True)
        if args.keep:
            shutil.copytree(root, args.keep / root.name, symlinks=True, dirs_exist_ok=True)
        shutil.rmtree(root, ignore_errors=True)
    print(f"soak: {args.runs - len(failed)} of {args.runs} passed" +
          (f"; failing seeds: {' '.join(map(str, failed))}" if failed else ""), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
