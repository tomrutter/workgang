"""End-to-end harness (T83; design .workgang/reviews/T82.md).

A :class:`Demo` seeds a scenario from ``workgang.demos`` in a temporary folder (repository plus bare remote) and
drives the real ``workgang`` process through ``entry.py``: start it, hold it at a fault point, kill it, restart
it, answer it through the CLI. Assertions read ``state.db`` only once no process is running. :meth:`Demo.report`
writes the per-run report (JSON and markdown) that the live tier writes too.
"""
from __future__ import annotations

import itertools
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from workgang import __version__, demos, merge
from workgang.models import TRANSITIONS, Status
from workgang.store import Store

ENTRY = Path(__file__).resolve().parent / "entry.py"
FAKE_GH = Path(__file__).resolve().parent / "fake_gh.py"
SHIM = Path(__file__).resolve().parent / "shim.py"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


class Demo:
    def __init__(self, root: Path, scenario: str, land: str = "merge", shim: bool = False, python: str = ""):
        self.root = Path(root)
        self.scenario = scenario
        self.land = land
        self.repo = demos.seed(self.root, scenario, land=land, **({"python": python} if python else {}))
        self.origin = self.root / "origin.git"
        self.markers = self.root / "markers"
        self.markers.mkdir()
        self.started = time.time()
        self.runs = 0
        self.kills = 0
        self._procs: list[subprocess.Popen] = []
        self.bin = self.root / "bin"
        self.shim_dir = self.root / "shim"
        self.shim_hold = ""
        self.logs = self.root          # where run<N>.log goes (the disk-full test keeps it off the full disk)
        self.extra_env: dict[str, str] = {}   # added to every workgang process's environment (T89: a canary secret)
        if land == "pr" or shim:
            self.bin.mkdir()
        gh = f'"{sys.executable}" "{FAKE_GH}"'
        if shim:   # T91: git and gh behind tests/e2e/shim.py, which can hold or kill one chosen call (POSIX only)
            self.shim_dir.mkdir()
            real_git = shutil.which("git")
            (self.bin / "git").write_text(f'#!/bin/sh\nexec "{sys.executable}" "{SHIM}" "{real_git}" "$@"\n',
                                          encoding="utf-8")
            (self.bin / "git").chmod(0o755)
            gh = f'"{sys.executable}" "{SHIM}" "{sys.executable}" "{FAKE_GH}"'
        if land == "pr":   # a fake GitHub CLI on PATH, merging pull requests into origin.git
            (self.bin / "gh").write_text(f'#!/bin/sh\nexec {gh} "$@"\n', encoding="utf-8")
            (self.bin / "gh").chmod(0o755)
            (self.bin / "gh.cmd").write_text(f'@{gh} %*\r\n', encoding="utf-8")

    # -- processes ------------------------------------------------------------------------------------------------
    def env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k not in ("WORKGANG_CI", "GITHUB_ACTIONS")}
        env["PYTHONUNBUFFERED"] = "1"
        env.update(self.extra_env)
        if self.bin.is_dir():
            env["PATH"] = str(self.bin) + os.pathsep + env.get("PATH", "")
        if self.shim_dir.is_dir():
            env["WG_SHIM_DIR"] = str(self.shim_dir)
            env["WG_SHIM_HOLD"] = self.shim_hold
        if self.land == "pr":
            env["FAKE_GH_STATE"] = str(self.root / "gh-state.json")
            env["FAKE_GH_ORIGIN"] = str(self.origin)
        return env

    def pull_requests(self) -> dict:
        f = self.root / "gh-state.json"
        return json.loads(f.read_text(encoding="utf-8"))["prs"] if f.exists() else {}

    def command(self, *args: str, holds: tuple[str, ...] = ()) -> list[str]:
        argv = [sys.executable, str(ENTRY)]
        for h in holds:   # "bulk-write@N": the Nth transaction becomes a large write that never ends (entry.py)
            flag, spec = ("--bulk-write", h.partition("@")[2]) if h.startswith("bulk-write@") else ("--hold", h)
            argv += [flag, spec, str(self.marker(h))]
        return argv + list(args)

    def marker(self, hold: str) -> Path:
        return self.markers / (hold.replace("@", "_") + ".held")

    def start(self, *args: str, holds: tuple[str, ...] = ()) -> subprocess.Popen:
        """Start ``workgang <args>`` (default: an unattended run until idle)."""
        args = args or ("run", "--repo", str(self.repo), "--mode", "unattended", "--fake", "--timeout", "120")
        log = open(self.logs / f"run{self.runs + 1}.log", "w", encoding="utf-8")   # noqa: SIM115
        p = subprocess.Popen(self.command(*args, holds=holds), cwd=self.root, env=self.env(),
                             stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        p.log = log  # type: ignore[attr-defined]
        self.runs += 1
        self._procs.append(p)
        return p

    def wait(self, p: subprocess.Popen, timeout: float = 180) -> int:
        try:
            return p.wait(timeout=timeout)
        finally:
            p.log.close()  # type: ignore[attr-defined]

    def run(self, *args: str, timeout: float = 180) -> int:
        """Start and wait; raises with the log if it fails or times out."""
        p = self.start(*args)
        try:
            code = self.wait(p, timeout)
        except subprocess.TimeoutExpired:
            self.kill(p)
            raise AssertionError(f"workgang did not finish in {timeout}s:\n{self.last_log()}") from None
        assert code == 0, f"workgang exited {code}:\n{self.last_log()}"
        return code

    def run_until_settled(self, runs: int = 3, timeout: float = 180) -> None:
        """Unattended runs until no task waits on a pull request. A run exits when nothing is running, which can be
        while a pull request it opened is still open; the next run checks it (the fake ``gh`` merges on first look,
        like a person merging between runs)."""
        for _ in range(runs):
            self.run(timeout=timeout)
            s = self.store()
            try:
                waiting = [t.id for t in s.tasks() if str(t.status) == "pr_open"]
            finally:
                s.db.close()
            if not waiting:
                return
        raise AssertionError(f"still waiting on pull requests after {runs} runs: {waiting}\n{self.last_log()}")

    def cli(self, *args: str, timeout: float = 120) -> str:
        """Run a short ``workgang`` command (no fault points) and return its standard output."""
        r = subprocess.run(self.command(*args), cwd=self.root, env=self.env(), capture_output=True, text=True,
                           encoding="utf-8", timeout=timeout)
        assert r.returncode == 0, f"workgang {' '.join(args)} exited {r.returncode}:\n{r.stdout}{r.stderr}"
        return r.stdout

    def hold(self, point: str, timeout: float = 120, runs: int = 3) -> subprocess.Popen:
        """Start a run that stops at ``point`` (``name`` or ``name@N``) and return it once it is there. A run that
        ends cleanly first (idle, for example waiting on a pull request it will check next time) is followed by
        another, up to ``runs``, as a person would start Workgang again."""
        p = self.start(holds=(point,))
        deadline = time.time() + timeout
        while not self.marker(point).exists():
            if p.poll() is not None:
                p.log.close()  # type: ignore[attr-defined]
                runs -= 1
                if p.returncode == 0 and runs > 0:
                    p = self.start(holds=(point,))
                    continue
                raise AssertionError(f"workgang exited {p.returncode} before reaching {point}:\n{self.last_log()}")
            if time.time() > deadline:
                self.kill(p)
                raise AssertionError(f"workgang did not reach {point} in {timeout}s:\n{self.last_log()}")
            time.sleep(0.05)
        return p

    def hold_call(self, spec: str, timeout: float = 120, runs: int = 3) -> subprocess.Popen:
        """Like :meth:`hold`, at a real subprocess call instead of a fault point: ``spec`` is ``word@N:mode`` for
        tests/e2e/shim.py (``update-ref@1:after``). Returns the run once the call is held, died or was killed."""
        word = spec.partition("@")[0]
        for f in self.shim_dir.glob("*"):
            if f.is_file():
                f.unlink()
        done = (self.shim_dir / f"{word}.held", self.shim_dir / f"{word}.killed")
        self.shim_hold = spec
        try:
            p = self.start()
            deadline = time.time() + timeout
            while not any(f.exists() for f in done):
                if p.poll() is not None:
                    p.log.close()  # type: ignore[attr-defined]
                    runs -= 1
                    if p.returncode == 0 and runs > 0:
                        p = self.start()
                        continue
                    raise AssertionError(f"workgang exited {p.returncode} before `{spec}`:\n{self.last_log()}")
                if time.time() > deadline:
                    self.kill(p)
                    raise AssertionError(f"workgang never made the call `{spec}` in {timeout}s:\n{self.last_log()}")
                time.sleep(0.05)
        finally:
            self.shim_hold = ""
        return p

    def kill_held_call(self, p: subprocess.Popen) -> None:
        """Kill Workgang and the held call (the shim process whose id its marker holds)."""
        self.kill(p)
        for marker in self.shim_dir.glob("*.held"):
            text = marker.read_text(encoding="utf-8").strip()
            if text.isdigit():
                try:
                    os.kill(int(text), getattr(signal, "SIGKILL", signal.SIGTERM))
                except OSError:
                    pass   # already gone

    def kill(self, p: subprocess.Popen) -> None:
        """Kill the process outright (TerminateProcess on Windows, SIGKILL elsewhere): no clean-up runs."""
        if p.poll() is None:
            p.kill()
            self.kills += 1
        p.wait()
        p.log.close()  # type: ignore[attr-defined]

    def stop_all(self) -> None:
        for p in self._procs:
            if p.poll() is None:
                self.kill(p)

    def last_log(self) -> str:
        return (self.logs / f"run{self.runs}.log").read_text(encoding="utf-8", errors="replace")[-6000:]

    # -- state ----------------------------------------------------------------------------------------------------
    def store(self) -> Store:
        assert all(p.poll() is not None for p in self._procs), "read state only when no workgang process runs"
        return Store(self.repo / ".workgang" / "state.db")

    def main_sha(self) -> str:
        return git(self.repo, "rev-parse", "main")

    # -- assertions -----------------------------------------------------------------------------------------------
    def assert_consistent(self) -> None:
        """What every scenario must leave behind, however it was interrupted."""
        s = self.store()
        try:
            assert not s.merge_ops(open_only=True), "an operation is still open"
            ops = {o["id"]: o for o in s.merge_ops()}
            for t in s.tasks():
                for ev in s.events(t.id, limit=100000):
                    if ev["op_id"]:
                        assert ev["op_id"] in ops, ev
                    if ev["type"] == "status" and ev["prev_state"] and ev["prev_state"] != ev["new_state"]:
                        assert Status(ev["new_state"]) in TRANSITIONS[Status(ev["prev_state"])], ev
                landed = [o for o in s.merge_ops(t.id) if o["kind"] != "rollback" and o["state"] == "COMPLETED"]
                assert len(landed) <= 1, f"{t.id} landed {len(landed)} times"
                if t.status == Status.DONE and landed:
                    assert git(self.repo, "merge-base", "--is-ancestor", landed[0]["landed_sha"], "main") == ""
                    merged = [x for x in s.events(t.id, limit=100000) if x["type"] == "merged"]
                    assert len(merged) == 1, f"{t.id} has {len(merged)} merged events"
            for op in ops.values():
                order = [ev["new_state"] for ev in s.merge_op_events(op["id"])
                         if ev["type"] == "merge_step" and ev["new_state"]]
                S = merge.OpState
                for a, b in itertools.pairwise(order):
                    assert b == a or S(b) in merge.OP_TRANSITIONS[S(a)], (op["id"], order)
            if all(t.status in (Status.DONE, Status.CANCELLED) for t in s.tasks()):
                worktrees = [ln for ln in git(self.repo, "worktree", "list", "--porcelain").splitlines()
                             if ln.startswith("worktree ")]
                assert len(worktrees) == 1, worktrees
                assert git(self.repo, "branch", "--list", "workgang/*") == ""
        finally:
            s.db.close()
        assert git(self.repo, "status", "--porcelain", "--untracked-files=no") == "", "checkout is not at main"
        if self.land == "pr":
            remote_main = git(self.origin, "rev-parse", "main")
            assert subprocess.run(["git", "merge-base", "--is-ancestor", remote_main, "main"], cwd=self.repo,
                                  capture_output=True).returncode == 0, "local main lost the remote's commits"
            heads = [pr["head"] for pr in self.pull_requests().values()]
            assert len(heads) == len(set(heads)), f"a task got a second pull request: {heads}"
            assert all(pr["state"] == "MERGED" for pr in self.pull_requests().values())
        tests = subprocess.run(demos.gate_command(), shell=True, cwd=self.repo, capture_output=True, text=True)
        assert tests.returncode == 0, f"the project's tests fail on main:\n{tests.stdout}{tests.stderr}"

    # -- report ---------------------------------------------------------------------------------------------------
    def report(self, name: str = "") -> dict:
        """Write report.json and report.md under the run folder (and under $WORKGANG_E2E_REPORTS if set)."""
        s = self.store()
        try:
            tasks = []
            for t in s.tasks():
                done = [o for o in s.merge_ops(t.id) if o["state"] == "COMPLETED" and o["kind"] != "rollback"]
                evs = s.events(t.id, limit=100000)
                tasks.append({
                    "id": t.id, "title": t.title, "kind": str(t.kind), "status": str(t.status),
                    "landed_sha": done[-1]["landed_sha"] if done else "",
                    "evidence": [{"check": x["check_id"], "status": x["status"], "sha": x["sha"]}
                                 for x in s.evidence(t.id)],
                    "cost_usd": t.cost_usd, "fix_attempts": t.fix_attempts, "events": len(evs),
                    "answers": sum(1 for i in s.inbox(open_only=False, task_id=t.id) if i.response),
                })
        finally:
            s.db.close()
        rep = {"scenario": self.scenario, "tier": "scripted", "workgang": __version__,
               "platform": sys.platform, "python": sys.version.split()[0], "main": self.main_sha(),
               "elapsed_s": round(time.time() - self.started, 2), "runs": self.runs, "kills": self.kills,
               "human_interventions": sum(t["answers"] for t in tasks), "tasks": tasks}
        md = [f"# {self.scenario} ({rep['tier']})", "",
              f"Workgang {rep['workgang']}, {rep['platform']}, Python {rep['python']}; main at `{rep['main'][:12]}`; "
              f"{rep['elapsed_s']} s; {rep['runs']} process run(s), {rep['kills']} kill(s); "
              f"{rep['human_interventions']} human intervention(s).", "",
              "| Task | Status | Landed | Evidence | Cost | Fix attempts |", "|---|---|---|---|---|---|"]
        for t in tasks:
            ev = ", ".join(f"{x['check']} {x['status']}" for x in t["evidence"]) or "none"
            md.append(f"| {t['id']} {t['title']} | {t['status']} | `{t['landed_sha'][:12]}` | {ev} | "
                      f"${t['cost_usd']:.2f} | {t['fix_attempts']} |")
        out_dirs = [self.root]
        if os.environ.get("WORKGANG_E2E_REPORTS"):
            # a folder name any OS and upload-artifact accept (the kill tests name runs "commit@1:before")
            safe = re.sub(r'[^A-Za-z0-9._-]+', "-", name or self.scenario)
            out_dirs.append(Path(os.environ["WORKGANG_E2E_REPORTS"]) / safe)
        for d in out_dirs:
            d.mkdir(parents=True, exist_ok=True)
            (d / "report.json").write_text(json.dumps(rep, indent=2) + "\n", encoding="utf-8")
            (d / "report.md").write_text("\n".join(md) + "\n", encoding="utf-8")
        return rep
