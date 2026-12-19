"""Pull requests through the GitHub CLI (``gh``), for ``git.land = "pr"``.

Workgang never stores a GitHub token: ``gh`` uses its own login (``gh auth login``) or ``GH_TOKEN``.
Everything here is synchronous; the engine calls it from a worker thread.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

FAILED = {"FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "ERROR"}
_JOB = re.compile(r"/actions/runs/(\d+)/job/(\d+)")


class GitHubError(RuntimeError):
    pass


class GitHubNetworkError(GitHubError):
    """gh could not reach GitHub (no network, DNS, a reset connection, GitHub's 5xx). Its message says "temporarily
    unavailable", so the merge gate's ``is_transient`` retries it without using a fix attempt (T10)."""


# What gh (Go's net/http) prints when GitHub can't be reached
_NETWORK = re.compile(r"error connecting to|no such host|dial tcp|i/o timeout|connection (?:reset|refused|timed out)|"
                      r"could not resolve host|network is unreachable|TLS handshake timeout|unexpected EOF|"
                      r"HTTP 50[0234]|server error|temporarily unavailable", re.IGNORECASE)


@dataclass
class PrStatus:
    state: str                    # OPEN | MERGED | CLOSED
    head_sha: str = ""
    review_decision: str = ""     # APPROVED | CHANGES_REQUESTED | REVIEW_REQUIRED | ""
    checks_pending: bool = False
    failed_checks: list[dict[str, Any]] = field(default_factory=list)   # {name, url}
    feedback: list[dict[str, Any]] = field(default_factory=list)        # {id, author, body, path, kind}
    merge_commit: str = ""        # the merge (or squash/rebase) commit's SHA once MERGED


class GitHubCli:
    def __init__(self, repo: Path, gh: str = ""):
        self.repo = Path(repo)
        self.gh = gh or shutil.which("gh") or "gh"

    def _run(self, *args: str, stdin: str | None = None, timeout: float = 120) -> str:
        env = {**os.environ, "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1"}
        try:
            p = subprocess.run([self.gh, *args], cwd=str(self.repo), input=stdin, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", env=env, timeout=timeout)
        except FileNotFoundError as e:
            raise GitHubError("the GitHub CLI (gh) is not installed or not on PATH") from e
        except subprocess.TimeoutExpired as e:
            raise GitHubError(f"gh {' '.join(args[:3])} timed out after {timeout:g}s") from e
        if p.returncode != 0:
            err = (p.stderr or p.stdout).strip()[:2000]
            if _NETWORK.search(err):
                raise GitHubNetworkError(f"gh {' '.join(args[:3])} failed: GitHub is temporarily unavailable from "
                                         f"here (network error): {err}")
            raise GitHubError(f"gh {' '.join(args[:3])} failed: {err}")
        return p.stdout

    def available(self) -> str | None:
        """None if gh is installed and logged in, else what is wrong."""
        try:
            self._run("auth", "status", timeout=30)
        except GitHubError as e:
            return str(e)
        return None

    def create_pr(self, branch: str, base: str, title: str, body: str, draft: bool = False) -> tuple[int, str]:
        """Open a PR for branch (or find the one already open). Returns (number, url)."""
        existing = self._run("pr", "list", "--head", branch, "--state", "open", "--json", "number,url")
        found = json.loads(existing or "[]")
        if found:
            return int(found[0]["number"]), str(found[0]["url"])
        args = ["pr", "create", "--head", branch, "--base", base, "--title", title, "--body-file", "-"]
        if draft:
            args.append("--draft")
        url = self._run(*args, stdin=body).strip().splitlines()[-1].strip()
        m = re.search(r"/pull/(\d+)", url)
        if not m:
            raise GitHubError(f"could not read the new pull request's number from: {url}")
        return int(m.group(1)), url

    def status(self, number: int) -> PrStatus:
        data = json.loads(self._run("pr", "view", str(number), "--json",
                                    "state,headRefOid,reviewDecision,statusCheckRollup,reviews,comments,mergeCommit"))
        st = PrStatus(state=str(data.get("state", "")), head_sha=str(data.get("headRefOid", "")),
                      review_decision=str(data.get("reviewDecision") or ""),
                      merge_commit=str((data.get("mergeCommit") or {}).get("oid") or ""))
        for c in data.get("statusCheckRollup") or []:
            # CheckRun: status/conclusion; StatusContext: state
            conclusion = str(c.get("conclusion") or c.get("state") or "").upper()
            status = str(c.get("status") or "").upper()
            name = str(c.get("name") or c.get("context") or "check")
            url = str(c.get("detailsUrl") or c.get("targetUrl") or "")
            if conclusion in FAILED:
                st.failed_checks.append({"name": name, "url": url})
            elif status in ("QUEUED", "IN_PROGRESS", "PENDING", "WAITING") or conclusion in ("PENDING", "EXPECTED"):
                st.checks_pending = True
        for r in data.get("reviews") or []:
            body = str(r.get("body") or "").strip()
            state = str(r.get("state") or "")
            if body or state == "CHANGES_REQUESTED":
                st.feedback.append({"id": f"review:{r.get('id', '')}", "author": _login(r), "kind": state.lower(),
                                    "body": body or "(changes requested)", "path": ""})
        for c in data.get("comments") or []:
            st.feedback.append({"id": f"comment:{c.get('id', '')}", "author": _login(c), "kind": "comment",
                                "body": str(c.get("body") or "").strip(), "path": ""})
        try:
            inline = json.loads(self._run("api", f"repos/{{owner}}/{{repo}}/pulls/{number}/comments?per_page=100"))
        except (GitHubError, ValueError):
            inline = []
        for c in inline:
            st.feedback.append({"id": f"inline:{c.get('id', '')}", "author": (c.get("user") or {}).get("login", ""),
                                "kind": "inline", "body": str(c.get("body") or "").strip(),
                                "path": f"{c.get('path', '')}:{c.get('line') or c.get('original_line') or ''}"})
        return st

    def failed_log(self, url: str, max_chars: int = 6000) -> str:
        """The failing steps' log of a GitHub Actions job, from its details URL ('' if not Actions)."""
        m = _JOB.search(url or "")
        if not m:
            return ""
        try:
            out = self._run("run", "view", m.group(1), "--job", m.group(2), "--log-failed", timeout=300)
        except GitHubError as e:
            return f"(could not fetch the log: {e})"
        return out[-max_chars:]


    # ---- issues, for the inbox on GitHub (G2, T69) ------------------------------------------------------------
    def _api(self, path: str, method: str = "GET", body: dict[str, Any] | None = None) -> Any:
        args = ["api", "-X", method, path]
        if body is not None:
            args += ["--input", "-"]
        out = self._run(*args, stdin=json.dumps(body) if body is not None else None)
        return json.loads(out) if out.strip() else None

    def create_issue(self, title: str, body: str, labels: list[str]) -> tuple[int, str]:
        d = self._api("repos/{owner}/{repo}/issues", "POST", {"title": title, "body": body, "labels": labels})
        return int(d["number"]), str(d.get("html_url", ""))

    def comment_issue(self, number: int, body: str) -> None:
        self._api(f"repos/{{owner}}/{{repo}}/issues/{number}/comments", "POST", {"body": body})

    def close_issue(self, number: int) -> None:
        self._api(f"repos/{{owner}}/{{repo}}/issues/{number}", "PATCH", {"state": "closed", "state_reason": "completed"})

    def issue_comments(self, number: int) -> list[dict[str, Any]]:
        """``{id, user, body}`` for each comment, oldest first (first 100; an inbox thread is short)."""
        data = self._api(f"repos/{{owner}}/{{repo}}/issues/{number}/comments?per_page=100") or []
        return [{"id": int(c["id"]), "user": str((c.get("user") or {}).get("login", "")),
                 "body": str(c.get("body") or "")} for c in data]

    def permission(self, user: str) -> str:
        """The user's permission on the repository: admin, maintain, write, triage, read or none."""
        try:
            d = self._api(f"repos/{{owner}}/{{repo}}/collaborators/{user}/permission") or {}
        except GitHubError:
            return "none"
        return str(d.get("role_name") or d.get("permission") or "none")


def _login(d: dict[str, Any]) -> str:
    a = d.get("author") or {}
    return str(a.get("login", "")) if isinstance(a, dict) else str(a)
