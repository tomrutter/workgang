"""Processes, terminal take-over, locking and limits on macOS and Linux (T77), with Windows where it applies."""
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from workgang import doctor, evidence, procs
from workgang.store import Store

POSIX = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups and pty; Windows uses taskkill/ConPTY")

# A command that starts a grandchild which keeps appending to a file, then waits. Killing only the shell would leave
# the grandchild running and writing.
SPAWN = (
    "import subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time, sys\\n"
    "while True:\\n    open(sys.argv[1], \"a\").write(\"x\")\\n    time.sleep(0.05)', sys.argv[1]])\n"
    "open(sys.argv[2], 'w').write(str(child.pid))\n"
    "time.sleep(60)\n"
)


def _spawner(tmp_path):
    script = tmp_path / "spawn.py"
    script.write_text(SPAWN, newline="\n")
    ticks, pidfile = tmp_path / "ticks.txt", tmp_path / "child.pid"
    return f'"{sys.executable}" "{script}" "{ticks}" "{pidfile}"', ticks, pidfile


def _still_growing(path: Path, wait: float = 0.6) -> bool:
    before = path.stat().st_size if path.exists() else 0
    time.sleep(wait)
    after = path.stat().st_size if path.exists() else 0
    return after > before


def test_check_timeout_stops_the_whole_process_tree(tmp_path):
    cmd, ticks, pidfile = _spawner(tmp_path)
    run = evidence.run_command(cmd, tmp_path, timeout_s=2)
    assert run.status == evidence.TIMED_OUT
    assert pidfile.exists(), "the grandchild never started"
    time.sleep(0.3)
    assert not _still_growing(ticks), "a grandchild kept writing after the check timed out"


def test_gate_timeout_stops_the_whole_process_tree(tmp_path):
    from workgang.gitops import Git
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path / "r")], check=True)
    g = Git(tmp_path / "r", "main", tmp_path / "wt")
    (tmp_path / "wt" / "T1").mkdir(parents=True)
    cmd, ticks, pidfile = _spawner(tmp_path)
    res = g.run_gate("T1", [cmd], timeout_s=2)
    assert not res.ok and "timed out" in res.output
    time.sleep(0.3)
    assert pidfile.exists() and not _still_growing(ticks)


def test_a_finished_command_is_unaffected(tmp_path):
    r = procs.run([sys.executable, "-c", "print('hi')"], cwd=str(tmp_path), timeout=30, stdout=subprocess.PIPE,
                  text=True)
    assert r.returncode == 0 and r.stdout.strip() == "hi"


@POSIX
def test_cli_agent_interrupt_takes_its_children_down(tmp_path):
    """The CLI backend starts the agent as a group leader; cancelling the session kills the group."""
    cmd, ticks, pidfile = _spawner(tmp_path)

    async def go():
        proc = await asyncio.create_subprocess_shell(cmd, cwd=str(tmp_path), stdout=asyncio.subprocess.DEVNULL,
                                                     **procs.group_kwargs())
        for _ in range(100):
            if pidfile.exists():
                break
            await asyncio.sleep(0.05)
        from workgang.runner.cli import _kill
        _kill(proc)
        await proc.wait()

    asyncio.run(go())
    time.sleep(0.3)
    assert pidfile.exists() and not _still_growing(ticks)


@POSIX
def test_kill_tree_never_signals_our_own_group(tmp_path):
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])   # same group as the tests
    procs.kill_tree(p.pid, grace_s=0.2)
    assert p.wait(timeout=5) != 0   # it was killed, and so far we are still here


@POSIX
def test_removed_worktree_gets_no_more_writes(tmp_path):
    """macOS and Linux let a folder be deleted while a process has files open in it. After the session's process
    group is stopped, nothing recreates or writes into the removed worktree."""
    wt = tmp_path / "wt"
    wt.mkdir()
    cmd, ticks, pidfile = _spawner(tmp_path)
    cmd = cmd.replace(str(tmp_path / "ticks.txt"), str(wt / "ticks.txt"))
    p = subprocess.Popen(cmd, shell=True, cwd=str(wt), **procs.group_kwargs())
    for _ in range(100):
        if pidfile.exists():
            break
        time.sleep(0.05)
    procs.kill_tree(p.pid)
    p.wait(timeout=5)
    import shutil
    shutil.rmtree(wt)
    time.sleep(0.5)
    assert not wt.exists()


# ---- terminal take-over (POSIX pty) ---------------------------------------------------------------------
@POSIX
def test_pty_resize_eof_and_child_exiting_first(tmp_path):
    from workgang.pty_bridge import PtySession
    script = ("import shutil, sys\n"
              "print('size', *shutil.get_terminal_size(), flush=True)\n"
              "line = sys.stdin.readline()\n"
              "print('got', line.strip(), flush=True)\n")

    async def go():
        s = PtySession([sys.executable, "-c", script], tmp_path, cols=100, rows=30)
        await s.start()
        s.resize(132, 40)          # may land before or after the child reads its size; must not raise
        s.write("hello\r")
        out = b""
        while True:
            chunk = await asyncio.wait_for(s.queue.get(), timeout=20)
            if chunk is None:      # EOF: the child exited first
                break
            out += chunk
        s.write("after exit\r")    # typing into a finished session is ignored
        s.resize(80, 24)
        s.close()
        s.close()                  # closing twice is fine
        return out.decode("utf-8", "replace")

    out = asyncio.run(go())
    assert "got hello" in out
    assert "size" in out


@POSIX
def test_pty_close_mid_session_stops_the_group(tmp_path):
    """A browser disconnecting mid-session closes the bridge: the shell and anything it started stop."""
    from workgang.pty_bridge import PtySession
    cmd, ticks, pidfile = _spawner(tmp_path)

    async def go():
        s = PtySession(["/bin/sh", "-c", cmd], tmp_path)
        await s.start()
        for _ in range(100):
            if pidfile.exists():
                break
            await asyncio.sleep(0.05)
        s.close()

    asyncio.run(go())
    time.sleep(0.3)
    assert pidfile.exists() and not _still_growing(ticks)


# ---- SQLite in WAL mode: serve and a CLI command writing at once -----------------------------------------
WRITER = (
    "import sys\n"
    "from workgang.store import Store\n"
    "s = Store(sys.argv[1])\n"
    "for i in range(200):\n"
    "    s.emit('note', {'i': i, 'who': sys.argv[2]})\n"
)


def test_two_processes_write_the_same_database(tmp_path):
    db = tmp_path / "state.db"
    Store(db).db.close()
    script = tmp_path / "writer.py"
    script.write_text(WRITER, newline="\n")
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    ps = [subprocess.Popen([sys.executable, str(script), str(db), who], env=env, stderr=subprocess.PIPE, text=True)
          for who in ("serve", "cli")]
    s = Store(db)                       # and this process reads (and writes) meanwhile
    for i in range(50):
        s.emit("note", {"i": i, "who": "test"})
    for p in ps:
        _, err = p.communicate(timeout=120)
        assert p.returncode == 0, err
    notes = [json.loads(r["data"]) if isinstance(r["data"], str) else r["data"]
             for r in s.db.execute("SELECT data FROM events WHERE type='note'").fetchall()]
    by = {}
    for n in notes:
        by[n["who"]] = by.get(n["who"], 0) + 1
    assert by == {"serve": 200, "cli": 200, "test": 50}
    assert s.db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


# ---- doctor: path length and open files ------------------------------------------------------------------
def test_doctor_warns_about_long_worktree_paths_on_macos():
    long_root = Path("/Users/someone/" + "a" * 800)
    c = doctor.posix_limit_checks(long_root, "darwin", nofile=(4096, 4096))
    assert any(x.name == "Path length" and x.status == "warn" and "1024" in x.detail for x in c)
    c = doctor.posix_limit_checks(long_root, "linux", nofile=(4096, 4096))
    assert not any(x.name == "Path length" for x in c)


def test_doctor_warns_about_socket_path_length_on_macos():
    c = doctor.posix_limit_checks(Path("/Users/someone/projects/" + "b" * 60), "darwin", nofile=(4096, 4096))
    assert any(x.name == "Socket path length" and "104" in x.detail for x in c)
    assert not doctor.posix_limit_checks(Path("/Users/me/wt"), "darwin", nofile=None if sys.platform == "win32"
                                         else (4096, 4096))[:-1]


def test_doctor_open_file_limit():
    def status(lim):
        return next(x for x in doctor.posix_limit_checks(Path("/wt"), "darwin", nofile=lim)
                    if x.name == "Open-file limit")
    assert status((256, 256)).status == "warn"              # can't be raised
    ok = status((256, 10240))                                 # macOS default: raised at start
    assert ok.status == "ok" and "raised to 4096" in ok.detail
    assert status((65536, 65536)).status == "ok"
    assert doctor.posix_limit_checks(Path("C:/wt"), "win32") == []


@pytest.mark.skipif(sys.platform == "win32", reason="no RLIMIT_NOFILE on Windows")
def test_raise_nofile_raises_the_soft_limit_within_the_hard_one():
    import resource
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    try:
        low = min(256, soft)
        resource.setrlimit(resource.RLIMIT_NOFILE, (low, hard))
        before, after = procs.raise_nofile(1024)
        assert before == low
        expected = 1024 if hard == resource.RLIM_INFINITY else min(1024, hard)
        assert after == expected == resource.getrlimit(resource.RLIMIT_NOFILE)[0]
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
