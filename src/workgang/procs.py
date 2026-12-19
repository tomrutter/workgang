"""Child processes that can be stopped as a whole (T77).

Gate commands, acceptance checks and agent CLIs often start children of their own (``npm`` -> ``node``, ``sh -c``
-> ``pytest`` -> workers). Killing just the direct child leaves those running, still writing into a worktree that may
be about to be removed. So every such process starts as the leader of its own group, and stopping it signals the
whole group:

- POSIX (macOS, Linux): ``start_new_session=True``; stop = ``SIGTERM`` to the group, then ``SIGKILL`` after a grace
  period.
- Windows: ``CREATE_NEW_PROCESS_GROUP``; stop = ``taskkill /T /F`` on the tree.

It also raises the soft open-file limit where it is low (macOS defaults to 256), since each session, worktree and
gate holds files and pipes open.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from typing import Any

GRACE_S = 3.0
WANT_NOFILE = 4096
LOW_NOFILE = 1024


def group_kwargs() -> dict[str, Any]:
    """Popen / create_subprocess_exec keyword arguments that start the child as a group leader."""
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def kill_tree(pid: int, grace_s: float = GRACE_S, wait: Any = None) -> None:
    """Stop process ``pid`` and everything in its group. ``wait`` (optional) is called with a timeout and returns
    True once the leader has exited, so the grace period ends early."""
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True, check=False)
        return
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        return
    if pgid == os.getpgid(0):   # never signal our own group (a child that wasn't started as a leader)
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return
    end = time.monotonic() + grace_s
    while time.monotonic() < end:
        if wait is not None and wait(0.1):
            break
        if wait is None:
            if not _alive(pid):
                break
            time.sleep(0.05)
    try:   # children that ignored TERM, or the whole group once the leader is gone
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def run(cmd: str | list[str], *, cwd: str, timeout: float | None, shell: bool = False, **kw: Any
        ) -> subprocess.CompletedProcess[Any]:
    """``subprocess.run`` that, on a timeout, stops the whole process group, not just the shell."""
    with subprocess.Popen(cmd, cwd=cwd, shell=shell, **group_kwargs(), **kw) as p:
        try:
            out, err = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_tree(p.pid, wait=lambda t: _waited(p, t))
            p.communicate()
            raise
        except BaseException:
            kill_tree(p.pid, wait=lambda t: _waited(p, t))
            raise
        return subprocess.CompletedProcess(p.args, p.returncode, out, err)


def _waited(p: subprocess.Popen[Any], timeout: float) -> bool:
    try:
        p.wait(timeout=timeout)
        return True
    except subprocess.TimeoutExpired:
        return False


def nofile_limit() -> tuple[int, int] | None:
    """(soft, hard) open-file limit, or None where there is no such limit (Windows)."""
    try:
        import resource
    except ImportError:
        return None
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    return soft, hard


def raise_nofile(want: int = WANT_NOFILE) -> tuple[int, int] | None:
    """Raise the soft open-file limit towards ``want`` (never above the hard limit). Returns (before, after)."""
    lim = nofile_limit()
    if lim is None:
        return None
    import resource
    soft, hard = lim
    target = want if hard == resource.RLIM_INFINITY else min(want, hard)
    if soft != resource.RLIM_INFINITY and soft < target:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
        except (ValueError, OSError):
            return soft, soft
        return soft, target
    return soft, soft
