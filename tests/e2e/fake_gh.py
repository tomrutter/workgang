"""A stand-in for the GitHub CLI, for pull-request landing in the end-to-end tests (no network).

Pull requests live in ``$FAKE_GH_STATE`` (JSON) against the bare remote ``$FAKE_GH_ORIGIN``. A pull request is
merged into the remote's main the first time it is viewed, as a person who merges promptly would: fast-forward
when possible, else a merge commit made in a scratch clone. Only the calls ``workgang.github`` makes are handled.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

STATE = Path(os.environ["FAKE_GH_STATE"])
ORIGIN = os.environ["FAKE_GH_ORIGIN"]


def git(*args: str, cwd: str = ORIGIN) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def load() -> dict:
    return json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {"next": 1, "prs": {}}


def save(st: dict) -> None:
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=2), encoding="utf-8")
    os.replace(tmp, STATE)


def opt(args: list[str], name: str) -> str:
    return args[args.index(name) + 1] if name in args else ""


def merge(pr: dict) -> str:
    head = git("rev-parse", f"refs/heads/{pr['head']}")
    main = git("rev-parse", "refs/heads/main")
    if subprocess.run(["git", "merge-base", "--is-ancestor", main, head], cwd=ORIGIN).returncode == 0:
        git("update-ref", "refs/heads/main", head, main)
        return head
    with tempfile.TemporaryDirectory() as d:
        git("clone", "-q", ORIGIN, d, cwd=d)
        git("merge", "--no-ff", "-m", f"Merge pull request #{pr['number']}", f"origin/{pr['head']}", cwd=d)
        git("push", "-q", "origin", "HEAD:main", cwd=d)
        return git("rev-parse", "HEAD", cwd=d)


def main(args: list[str]) -> int:
    st = load()
    if args[:2] == ["auth", "status"]:
        return 0
    if args[:1] == ["api"]:
        print("[]")
        return 0
    if args[:2] == ["pr", "list"]:
        head = opt(args, "--head")
        print(json.dumps([{"number": p["number"], "url": p["url"]} for p in st["prs"].values()
                          if p["head"] == head and p["state"] == "OPEN"]))
        return 0
    if args[:2] == ["pr", "create"]:
        n = st["next"]
        st["next"] = n + 1
        url = f"https://github.example/demo/inventory/pull/{n}"
        st["prs"][str(n)] = {"number": n, "url": url, "head": opt(args, "--head"), "base": opt(args, "--base"),
                             "title": opt(args, "--title"), "body": sys.stdin.read(), "state": "OPEN", "merge": ""}
        save(st)
        print(url)
        return 0
    if args[:2] == ["pr", "view"]:
        pr = st["prs"][args[2]]
        if pr["state"] == "OPEN":
            pr["head_sha"] = git("rev-parse", f"refs/heads/{pr['head']}")
            pr["merge"] = merge(pr)
            pr["state"] = "MERGED"
            save(st)
        print(json.dumps({"state": pr["state"], "headRefOid": pr["head_sha"], "reviewDecision": "",
                          "statusCheckRollup": [], "reviews": [], "comments": [],
                          "mergeCommit": {"oid": pr["merge"]} if pr["merge"] else None}))
        return 0
    print(f"fake gh: unsupported: {args}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
