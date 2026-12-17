"""Pseudo-terminal bridge for 'take over': runs `claude --resume <id>` in the task's worktree and
pipes it to an xterm.js terminal in the browser over a WebSocket.

Windows uses ConPTY via pywinpty; elsewhere the stdlib ``pty`` module.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path


def takeover_command(session_id: str | None, cli_path: str = "", fake: bool = False) -> list[str]:
    if fake or not session_id:
        if sys.platform == "win32":
            return [os.environ.get("COMSPEC", "cmd.exe")]
        return [os.environ.get("SHELL", "/bin/bash")]
    claude = cli_path or shutil.which("claude") or "claude"
    return [claude, "--resume", session_id]


class PtySession:
    def __init__(self, argv: list[str], cwd: Path, cols: int = 120, rows: int = 32,
                 env: dict[str, str] | None = None):
        self.argv, self.cwd, self.cols, self.rows = argv, cwd, cols, rows
        self.env = env or {}      # overrides on top of Workgang's environment (e.g. a custom endpoint)
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._proc = None
        self._fd: int | None = None
        self._popen: subprocess.Popen[bytes] | None = None
        self.closed = False

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        if sys.platform == "win32":
            from winpty import PtyProcess  # type: ignore[import-not-found]
            cmd = subprocess.list2cmdline(self.argv)
            env = {**os.environ, **self.env} if self.env else None
            self._proc = PtyProcess.spawn(cmd, cwd=str(self.cwd), env=env, dimensions=(self.rows, self.cols))
            threading.Thread(target=self._read_winpty, daemon=True).start()
        else:
            import pty
            master, slave = pty.openpty()
            self._fd = master
            self._set_size()
            env = {**os.environ, **self.env, "TERM": "xterm-256color"}
            self._popen = subprocess.Popen(self.argv, cwd=str(self.cwd), stdin=slave, stdout=slave, stderr=slave,
                                           env=env, start_new_session=True, close_fds=True)
            os.close(slave)
            threading.Thread(target=self._read_posix, daemon=True).start()

    def _push(self, data: bytes | None) -> None:
        if self._loop and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self.queue.put_nowait, data)

    def _read_winpty(self) -> None:
        try:
            while self._proc is not None and self._proc.isalive():
                data = self._proc.read(4096)
                if data:
                    self._push(data.encode("utf-8", "replace") if isinstance(data, str) else data)
        except (EOFError, OSError):
            pass
        self._push(None)

    def _read_posix(self) -> None:
        assert self._fd is not None
        try:
            while True:
                data = os.read(self._fd, 4096)
                if not data:
                    break
                self._push(data)
        except OSError:
            pass
        self._push(None)

    def _set_size(self) -> None:
        if self._fd is not None:
            import fcntl
            import struct
            import termios
            fcntl.ioctl(self._fd, termios.TIOCSWINSZ, struct.pack("HHHH", self.rows, self.cols, 0, 0))

    def write(self, data: str) -> None:
        if self.closed:
            return
        if self._proc is not None:
            self._proc.write(data)
        elif self._fd is not None:
            os.write(self._fd, data.encode("utf-8"))

    def resize(self, cols: int, rows: int) -> None:
        self.cols, self.rows = max(10, cols), max(4, rows)
        if self._proc is not None:
            self._proc.setwinsize(self.rows, self.cols)
        else:
            self._set_size()

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            if self._proc is not None:
                self._proc.terminate(force=True)
            if self._popen is not None:
                self._popen.terminate()
                try:
                    self._popen.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self._popen.kill()
            if self._fd is not None:
                os.close(self._fd)
        except OSError:
            pass
