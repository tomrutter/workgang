"""`workgang doctor`: check that everything Workgang needs is in place, and say how to fix what isn't."""
from __future__ import annotations

import importlib.metadata
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from . import auth
from .config import Config

STATIC = Path(__file__).parent / "static"


@dataclass
class Check:
    name: str
    status: str      # "ok" | "warn" | "fail"
    detail: str = ""
    fix: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _version(cmd: list[str]) -> str | None:
    exe = shutil.which(cmd[0])
    if not exe:
        return None
    try:
        p = subprocess.run([exe, *cmd[1:]], capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return (p.stdout or p.stderr).strip().splitlines()[0] if (p.stdout or p.stderr).strip() else ""


def _first_word(command: str) -> str:
    try:
        words = shlex.split(command, posix=sys.platform != "win32")
    except ValueError:
        words = command.split()
    return words[0].strip('"') if words else ""


def run_checks(repo: Path, config: Config | None = None) -> list[Check]:
    repo = Path(repo).resolve()
    out: list[Check] = []
    add = out.append

    v = sys.version_info
    add(Check("Python", "ok" if v >= (3, 11) else "fail", f"{v.major}.{v.minor}.{v.micro}",
              "" if v >= (3, 11) else "Install Python 3.11 or newer."))

    git = _version(["git", "--version"])
    if git is None:
        add(Check("git", "fail", "not found", "Install Git (on Windows: Git for Windows) and put it on PATH."))
        return out
    add(Check("git", "ok", git))

    inside = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=str(repo), capture_output=True, text=True,
                            check=False)
    if inside.returncode != 0:
        add(Check("Repository", "fail", f"{repo} is not a git repository", "Run `git init` there, or pass --repo."))
        return out
    add(Check("Repository", "ok", inside.stdout.strip()))

    wg = repo / ".workgang"
    if not (wg / "config.toml").exists():
        add(Check("Project", "warn", "not initialised (no .workgang/config.toml)", "Run `workgang init`."))
    else:
        add(Check("Project", "ok", str(wg / "config.toml")))
    cfg = config or Config.load(repo)

    main = str(cfg.get("git.main_branch", "main"))
    branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=str(repo), capture_output=True,
                            text=True, check=False).stdout.strip()
    add(Check("Primary checkout", "ok" if branch == main else "warn", f"on {branch or '(no commits)'}",
              "" if branch == main else f"Keep the primary checkout on {main}: `git switch {main}`. "
                                       "Merges pause while it is elsewhere."))

    wt_root = Path(cfg.get("git.worktree_root") or (Path.home() / ".workgang" / "worktrees" / repo.name))
    try:
        wt_root.mkdir(parents=True, exist_ok=True)
        probe = wt_root / ".workgang-doctor"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        add(Check("Worktree folder", "ok", str(wt_root)))
    except OSError as e:
        add(Check("Worktree folder", "fail", f"{wt_root}: {e}", "Set git.worktree_root to a writable folder."))
    if sys.platform == "win32" and len(str(wt_root)) > 80:
        add(Check("Path length", "warn", f"worktree folder path is {len(str(wt_root))} characters",
                  "Long paths can break some tools on Windows; set git.worktree_root to a short path like C:\\wt."))

    runner = str(cfg.get("claude.runner", "claude"))
    if runner == "claude":
        claude = shutil.which(str(cfg.get("claude.cli_path") or "claude"))
        add(Check("Claude Code", "ok" if claude else "warn", claude or "`claude` not found on PATH",
                  "" if claude else "Install Claude Code, or set claude.cli_path. (The Agent SDK may bundle "
                                    "its own copy; sessions fail fast if none is found.)"))
        try:
            sdk = importlib.metadata.version("claude-agent-sdk")
            add(Check("Claude Agent SDK", "ok", sdk))
        except importlib.metadata.PackageNotFoundError:
            add(Check("Claude Agent SDK", "fail", "not installed", "pip install -e . (or reinstall Workgang)."))
        problem = auth.problem(cfg)
        add(Check("Authentication", "fail" if problem else "ok", problem or auth.describe(cfg),
                  "See README > Authentication." if problem else ""))
    else:
        add(Check("Runner", "warn", f"claude.runner = {runner!r} (no Claude sessions)"))

    for name, prof in (cfg.get("agents") or {}).items():
        if not isinstance(prof, dict) or str(prof.get("type") or "claude") != "cli":   # agents.default is a name
            continue
        from .runner.cli import profile
        cmd = list(profile(prof).get("command") or [])
        exe = shutil.which(cmd[0]) if cmd else None
        add(Check(f"Agent '{name}'", "ok" if exe else "fail", exe or f"`{cmd[0] if cmd else '?'}` not found",
                  "" if exe else "Install that CLI and sign it in, or fix the profile's `command`."))

    cmds = [str(c) for c in (cfg.get("gate.commands") or [])]
    cmds += [str(c) for g in (cfg.get("gate.scoped") or []) for c in (g.get("commands") or [])]
    if not cmds:
        add(Check("Merge gate", "warn", "no gate commands", "Set gate.commands to your test command, so merges are "
                                                             "checked."))
    for c in cmds:
        word = _first_word(c)
        found = shutil.which(word) if word else None
        add(Check(f"Gate: {c[:60]}", "ok" if found else "warn", found or f"`{word}` not found on PATH",
                  "" if found else "Install it, or fix gate.commands. The gate fails until it runs."))

    if cfg.get("gate.reviewer"):
        add(Check("Reviewer", "ok", f"on for {', '.join(cfg.get('gate.reviewer_kinds') or [])}"))

    if str(cfg.get("git.land") or "merge") == "pr":
        from .github import GitHubCli
        gh = GitHubCli(repo)
        why = gh.available()
        add(Check("GitHub CLI", "fail" if why else "ok", why or "logged in",
                  "Install gh and run `gh auth login` (or set GH_TOKEN)." if why else ""))
        remote = str(cfg.get("git.remote", "origin"))
        url = subprocess.run(["git", "remote", "get-url", remote], cwd=str(repo), capture_output=True, text=True,
                             check=False).stdout.strip()
        add(Check("Remote", "ok" if url else "fail", url or f"no remote named {remote}",
                  "" if url else f"git remote add {remote} <url>"))

    if cfg.get("notify.desktop") or cfg.get("notify.webhook_url") or cfg.get("notify.webhook_url_env"):
        env = str(cfg.get("notify.webhook_url_env") or "")
        if env and not os.environ.get(env):
            add(Check("Notifications", "warn", f"{env} is not set", f"Set {env} to your webhook URL."))
        else:
            add(Check("Notifications", "ok", ", ".join(x for x in (
                "webhook" if (cfg.get("notify.webhook_url") or env) else "",
                "desktop" if cfg.get("notify.desktop") else "") if x)))

    if (STATIC / "index.html").exists():
        add(Check("Web UI", "ok", "built"))
    else:
        node = _version(["node", "--version"])
        add(Check("Web UI", "warn", "not built" + ("" if node else "; Node.js not found"),
                  "Run `python scripts/build_frontend.py` (needs Node.js 20.19+), or install the wheel from CI."))
    return out


def render(checks: list[Check]) -> str:
    marks = {"ok": "ok  ", "warn": "warn", "fail": "FAIL"}
    lines = []
    for c in checks:
        lines.append(f"[{marks.get(c.status, c.status)}] {c.name}: {c.detail}")
        if c.fix and c.status != "ok":
            lines.append(f"       fix: {c.fix}")
    fails = sum(c.status == "fail" for c in checks)
    warns = sum(c.status == "warn" for c in checks)
    lines.append("")
    lines.append("All good." if not fails and not warns else f"{fails} problem(s), {warns} warning(s).")
    return "\n".join(lines)
