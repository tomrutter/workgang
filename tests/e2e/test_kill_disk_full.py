"""T91: the disk fills up under Workgang.

The demonstration runs on a small tmpfs (Linux, as root or with passwordless sudo; skipped elsewhere). A run is
stopped at a step, the disk is filled to the last byte, and Workgang is started again: its writes to the database,
spec files, worktrees and git fail. Whatever it does then, the database must stay intact and, once space is freed,
the next runs must finish every task exactly once.
"""
import os
import shutil
import sqlite3
import subprocess
import sys

import pytest
from harness import Demo

pytestmark = [pytest.mark.e2e, pytest.mark.skipif(not sys.platform.startswith("linux"), reason="tmpfs: Linux only")]

SIZE = "96m"


def _sudo() -> list[str] | None:
    if os.geteuid() == 0:
        return []
    if shutil.which("sudo") and subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode == 0:
        return ["sudo", "-n"]
    return None


@pytest.fixture
def small_disk(tmp_path):
    sudo = _sudo()
    if sudo is None:
        pytest.skip("mounting a tmpfs needs root or passwordless sudo")
    mnt = tmp_path / "disk"
    mnt.mkdir()
    r = subprocess.run([*sudo, "mount", "-t", "tmpfs", "-o", f"size={SIZE},uid={os.getuid()},gid={os.getgid()}",
                        "tmpfs", str(mnt)], capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip(f"could not mount a tmpfs: {r.stderr.strip()}")
    try:
        yield mnt
    finally:
        subprocess.run([*sudo, "umount", "-l", str(mnt)], capture_output=True)


def _fill(folder, leave_kb: int = 0) -> int:
    """Write a filler file until the disk is full, then give back ``leave_kb``; returns its size."""
    filler = folder / "filler.bin"
    block = b"\0" * (1 << 20)
    with open(filler, "wb", buffering=0) as f:
        for size in (1 << 20, 1 << 12, 1):
            chunk = block[:size]
            while True:
                try:
                    f.write(chunk)
                except OSError:
                    break
        f.truncate(max(0, f.tell() - leave_kb * 1024))
    return filler.stat().st_size


def _intact(d: Demo) -> None:
    con = sqlite3.connect(d.repo / ".workgang" / "state.db")
    try:
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        con.close()


@pytest.mark.parametrize("point", [
    None,                          # full before the run starts
    "gate.before",                 # mid-landing: the gate's intent recorded
    "land.after_cas",              # main moved, nothing recorded: recovery must write
    "finish.after_status_done",    # task done, its spec file not yet committed on main
])
@pytest.mark.parametrize("leave_kb", [0, 200, 2000])   # nothing left; room to start but not to finish
def test_disk_full_leaves_a_recoverable_state(small_disk, tmp_path, point, leave_kb):
    d = Demo(small_disk, "crash")
    d.logs = tmp_path
    if point:
        d.kill(d.hold(point))
    assert _fill(small_disk, leave_kb) > 0
    p = d.start()
    try:
        code = d.wait(p, 180)
    except subprocess.TimeoutExpired:
        d.kill(p)
        code = None
    log = d.last_log()
    (small_disk / "filler.bin").unlink()
    _intact(d)   # checked once there is room again: SQLite needs space just to open a WAL database
    d.run_until_settled()
    d.assert_consistent()
    print(f"run on a full disk exited {code}:\n{log}")
    rep = d.report(f"disk-full-{point}-{leave_kb}")
    assert all(t["status"] == "done" and t["landed_sha"] for t in rep["tasks"]), (code, rep["tasks"], log)
