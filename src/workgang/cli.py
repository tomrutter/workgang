"""Command line interface: `workgang serve` for the GUI, plus headless commands."""
from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import logging
import os
import secrets
import subprocess
import sys
import tempfile
import webbrowser
from pathlib import Path

from . import __version__
from .engine import Engine
from .models import Mode
from .specs import SCHEMA_VERSION


def _engine(args: argparse.Namespace) -> Engine:
    repo = Path(args.repo).resolve()
    _check_schema(repo)
    runner = None
    if getattr(args, "fake", False):
        from .runner.fake import FakeRunner
        runner = FakeRunner()
    e = Engine(repo, runner=runner)
    e.init_project()   # may reload the config, so --fake is applied after it
    if getattr(args, "fake", False):
        e.config.data["claude"]["runner"] = "fake"
    e.sync_from_files()
    return e


def _client(args: argparse.Namespace):
    """The service layer (T52): a running `workgang serve` for this project when there is one, else a local engine."""
    from .service import connect
    return connect(Path(args.repo).resolve(), lambda: _engine(args))


def _call(args: argparse.Namespace, name: str, payload: dict | None = None):
    """Run one service operation for a command; a failure prints ``error: ...`` and exits with its class's code."""
    from .service import ServiceError, call_with_fallback
    try:
        return call_with_fallback(_client(args), name, payload, lambda: _engine(args),
                                  warn=lambda m: print(f"warning: {m}", file=sys.stderr))
    except ServiceError as e:
        if getattr(args, "json", False):
            print(json.dumps(e.to_dict(), indent=2), file=sys.stderr)
        print(f"error: {e.message}", file=sys.stderr)
        sys.exit(e.exit_code)


def _csv(value: str) -> list[str]:
    return [x.strip() for x in (value or "").split(",") if x.strip()]


def _check_schema(repo: Path) -> None:
    """Refuse files newer than this Workgang understands; warn about older ones."""
    from .specs import SchemaError
    from .upgrade import startup_check

    try:
        warnings = startup_check(repo)
    except SchemaError as e:
        sys.exit(f"error: {e}")
    for w in warnings:
        print(f"warning: {w}", file=sys.stderr)


def cmd_upgrade(args: argparse.Namespace) -> None:
    """Upgrade .workgang/ files written by an older Workgang to the current format."""
    from .upgrade import UpgradeError, upgrade

    try:
        report = upgrade(Path(args.repo), dry_run=args.dry_run)
    except UpgradeError as e:
        sys.exit(f"error: {e}")
    print(report.render())


def cmd_init(args: argparse.Namespace) -> None:
    e = _engine(args)
    print(f"Initialised Workgang in {e.repo / '.workgang'}")
    for w in e.warnings:
        print(f"warning: {w}")


def cmd_serve(args: argparse.Namespace) -> None:
    import uvicorn

    from .server import create_app, make_webauth, pairing_base_url
    from .webauth import LAUNCH_TTL_S, TOKEN_ENV, load_server_token, qr_terminal, token_file, token_hash

    e = _engine(args)
    e.recover()
    host = args.host or e.config.get("server.host", "127.0.0.1")
    port = args.port or int(e.config.get("server.port", 8765))
    if getattr(args, "lan", False):
        host = _lan_host(args.host)
    e.config.data.setdefault("server", {})["port"] = port   # sessions' commands may not reach it (profiles)
    if getattr(args, "token", ""):
        # H5: a command line is readable by every program on the machine (ps, /proc/<pid>/cmdline)
        sys.exit("error: `workgang serve --token` is no longer accepted, because other programs (sessions included) "
                 f"can read a command line. Set {TOKEN_ENV} instead, or put the token, or better its hash, in "
                 f"{token_file()} (see docs/configuration.md#the-web-server)")
    from_env = bool(os.environ.get(TOKEN_ENV))
    try:
        token = load_server_token(e.repo, e.config)     # also drops WORKGANG_TOKEN from what sessions inherit
    except ValueError as err:
        sys.exit(f"error: {err}")
    beyond = host not in ("127.0.0.1", "localhost", "::1")
    if beyond and not token:
        token = secrets.token_urlsafe(16)
        print(f"Listening beyond localhost: generated an access token for scripts (X-Workgang-Token): {token}")
    elif token and not token.startswith("sha256:") and not from_env:
        print(f"note: {token_file()} holds the token itself, which programs running as you can read. Put its "
              f"hash there instead (scripts keep the token): {token_hash(token)}")
    # T34, H5: changes need a fresh per-run control key that lives only in this process's memory. The URL printed
    # and opened carries a single-use launch code that a page trades for the key, never the key itself.
    key = "" if not token and e.config.get("server.require_key", True) is False else secrets.token_urlsafe(24)
    webauth = make_webauth(e)
    base = f"http://{'127.0.0.1' if host in ('0.0.0.0', '::') else host}:{port}/"

    def launch_url(ttl_s: float | None = None) -> str:
        return base + (f"?launch={webauth.new_launch(ttl_s)}" if key else "")

    url = launch_url()
    print(f"Workgang {__version__} · {e.repo} · {url}")
    if beyond:
        # a phone pairs with a short-lived, single-use code (T107); the token stays off the phone
        p = webauth.new_pairing()
        link = f"{pairing_base_url(e, host, port)}/pair?code={p.code}"
        print(f"\nPair a phone (valid 10 minutes, once): scan the QR code or open\n  {link}\n"
              f"or type {p.short} at {pairing_base_url(e, host, port)}/pair\n"
              "More codes: Settings → Pair a phone in the web UI on this computer.")
        if art := qr_terminal(link):
            print(art)
    if host in ("0.0.0.0", "::") and not e.config.get("server.allowed_hosts"):
        print("Reaching it by a host name rather than an IP address (e.g. a Tailscale name)? "
              "Add the name to server.allowed_hosts.")
    if getattr(args, "lan", False):
        print("\nSame-WiFi mode: plain HTTP on your local network. Anyone on this network can read the traffic,\n"
              "including a phone's sign-in cookie, so use it only on a network you trust (home), never on public\n"
              "or shared WiFi. Only private addresses may connect (server.allowed_clients narrows that).\n"
              "If your phone can't connect, allow Python through the firewall for private networks "
              "(`workgang doctor` shows how).")
    for w in e.warnings:
        print(f"warning: {w}")
    if problem := e.auth_problem():
        print(f"warning: {problem}")
    if args.open:
        webbrowser.open(launch_url(LAUNCH_TTL_S))
    if key:
        print("Open this link once: it signs this browser in with this run's control key. A page opened without it "
              "(or reloaded) can look but not act.\n"
              f"Scripts and the CLI: X-Workgang-Token / WORKGANG_CONTROL_KEY = {key}")
        _offer_new_links(launch_url)
    from . import backup
    marker = backup.mark_serving(e.repo, host, port, os.getpid())   # `workgang restore` refuses while this runs
    try:
        uvicorn.run(create_app(e, token=token, host=host, port=port, control_key=key, webauth=webauth), host=host,
                    port=port, log_level="warning")
    finally:
        marker.unlink(missing_ok=True)


def _offer_new_links(launch_url) -> None:
    """Press Enter in the terminal running `workgang serve` for another single-use sign-in link (another browser,
    or a page that was reloaded and lost the key). Only when the terminal is interactive."""
    import threading

    try:
        interactive = sys.stdin is not None and sys.stdin.isatty()
    except (ValueError, OSError):
        interactive = False
    if not interactive:
        return
    print("Press Enter here for another sign-in link.")

    def loop() -> None:
        while True:
            try:
                line = sys.stdin.readline()
            except (ValueError, OSError):
                return
            if not line:
                return
            print(f"Sign-in link (once, valid until used): {launch_url()}", flush=True)

    threading.Thread(target=loop, name="workgang-links", daemon=True).start()


def _lan_host(requested: str) -> str:
    """The private address `serve --lan` binds to (T109): ``--host`` if given, else the default-route interface's.
    Never 0.0.0.0, and never a public or loopback address."""
    from . import lan

    addr = (requested or lan.primary_address()).strip("[]")
    if requested in ("0.0.0.0", "::"):
        sys.exit("--lan binds to one address, not every interface: pass --host <your LAN address> or leave it out")
    if not lan.is_private(addr):
        others = ", ".join(lan.candidate_addresses()) or "none found"
        hint = (" That is a Tailscale address: Tailscale access comes in a later release; until then use "
                "`workgang serve --host 0.0.0.0`." if addr and ipaddress.ip_address(addr.split("%")[0]) in lan.CGNAT
                else "")
        sys.exit(f"--lan needs a private address (192.168.x.x, 10.x.x.x, 172.16-31.x.x or fd..::), not {addr or 'none'}."
                 f"{hint} Private addresses on this machine: {others}. Pick one with --host.")
    others = [a for a in lan.candidate_addresses() if a != addr]
    if others and not requested:
        print(f"Using {addr}. Other private addresses here: {', '.join(others)} (choose with --host).")
    return addr


def cmd_goal(args: argparse.Namespace) -> None:
    g = _call(args, "goals.create", {"title": args.title, "body": args.body or "", "auto_plan": not args.no_plan})
    print(f"{g['id']} created" + ("" if args.no_plan else " with a planning task"))


def cmd_plan(args: argparse.Namespace) -> None:
    p = _call(args, "plans.create", {"goal_id": args.goal, "title": args.title, "body": args.body or "",
                                     "with_planner": not args.no_plan, "scope": _csv(args.scope) or None})
    print(f"{p['id']} created")


def cmd_task(args: argparse.Namespace) -> None:
    t = _call(args, "tasks.create", {
        "plan_id": args.plan, "title": args.title, "kind": args.kind, "body": args.body or "",
        "depends_on": _csv(args.after), "estimate": args.estimate, "priority": args.priority,
        "scope": _csv(args.scope) or None, "model": args.model, "effort": args.effort, "agent": args.agent,
        "deadline": args.deadline})
    print(f"{t['id']} created ({t['kind']})")


def cmd_edit(args: argparse.Namespace) -> None:
    fields = {k: getattr(args, k) for k in ("title", "body", "kind", "model", "effort", "agent", "deadline",
                                            "estimate", "priority") if getattr(args, k) is not None}
    if args.after is not None:
        fields["depends_on"] = _csv(args.after)
    if args.scope is not None:
        fields["scope"] = _csv(args.scope)
    t = _call(args, "tasks.edit", {"task_id": args.task, **fields})
    print(json.dumps(t, indent=2, default=str) if args.json else f"{t['id']} updated")


def cmd_action(args: argparse.Namespace) -> None:
    """``workgang cancel T5``, ``retry``, ``restart``, ``reopen``, ``resolve``, ``widen``, ``message``, or
    ``workgang action T5 <action>``."""
    action = getattr(args, "action", None) or args.cmd
    t = _call(args, "tasks.action", {"task_id": args.task, "action": action, "text": args.text or ""})
    print(json.dumps(t, indent=2, default=str) if args.json else f"{t['id']} {action}: now {t['status']}")


def cmd_review(args: argparse.Namespace) -> None:
    """``workgang approve T5`` / ``changes T5 -m ...`` / ``reject T5 -m ...``: decide the task's open review."""
    out = _call(args, "tasks.review", {"task_id": args.task, "verdict": {"approve": "approve", "changes": "changes",
                                                                         "reject": "reject"}[args.cmd],
                                       "text": args.text or ""})
    print(json.dumps(out, indent=2, default=str) if args.json else f"{args.task}: {args.cmd} sent (#{out['item_id']})")


def cmd_plan_decide(args: argparse.Namespace) -> None:
    """``workgang plan-approve P2`` / ``plan-reject P2 -m ...``: the tasks a plan's planning task proposed."""
    name = "plans.approve" if args.cmd == "plan-approve" else "plans.reject"
    out = _call(args, name, {"plan_id": args.plan, "text": args.text or ""})
    print(json.dumps(out, indent=2, default=str) if args.json else
          f"plan {args.plan}: {'approved' if name == 'plans.approve' else 'rejected'} (#{out['item_id']})")


def cmd_pause(args: argparse.Namespace) -> None:
    _call(args, "project.pause")
    print("paused: no new sessions start")


def cmd_resume(args: argparse.Namespace) -> None:
    out = _call(args, "project.resume", {"mode": args.mode or "attended"})
    print(f"resumed ({out['mode']})")


def cmd_rollback(args: argparse.Namespace) -> None:
    out = _call(args, "rollback.run", {"task_id": args.task})
    print(json.dumps(out, indent=2) if args.json else f"rolled back; reopened {', '.join(out['reopened']) or 'nothing'}")


def cmd_status(args: argparse.Namespace) -> None:
    snap = _call(args, "project.status")
    if args.json:
        print(json.dumps(snap, indent=2, default=str))
        return
    print(f"mode={snap['mode']} running={snap['running']} inbox={snap['inbox_count']} "
          f"spend_today=${snap['spend_today']:.2f}")
    for g in snap["goals"]:
        print(f"\n{g['id']} {g['title']}  {g['progress']['fraction']:.0%}")
    print()
    for t in snap["tasks"]:
        dep = f" <- {','.join(t['depends_on'])}" if t["depends_on"] else ""
        print(f"  {t['id']:>5} {t['status']:<17} {t['kind']:<9} {t['title']}{dep}")
        why = t.get("schedule_reason")
        if why and why["rule"] != "finished":
            print(f"  {'':>5} why: {why['text']} [{why['rule']}]")
        if t.get("acceptance_summary"):
            print(f"  {'':>5} checks: {_summary_line(t['acceptance_summary'])}")


def _summary_line(s: dict) -> str:
    """One line for a task's acceptance summary (T17), e.g. ``pending: 1/2 required ok, 1 awaiting you``."""
    parts = [f"{s['required_ok']}/{s['required']} required ok"]
    for key, word in (("failed", "failed"), ("waived", "waived"), ("awaiting_human", "awaiting you"),
                      ("advisory", "advisory")):
        if s.get(key):
            parts.append(f"{s[key]} {word}")
    return f"{s['state']}: " + ", ".join(parts)


def _when(ts: float | None) -> str:
    import time
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else "-"


def render_checks(report: dict, lines: int = 8) -> str:
    """A task's acceptance checks as text (T17): state, kind, required, tested SHA, exit code, time, the log path,
    waivers (who and why) and the last ``lines`` lines of output for checks that are not passing."""
    checks = report.get("checks") or []
    if not checks:
        return "No acceptance checks."
    out = [f"Acceptance ({_summary_line(report['summary'])})"
           + (f", evidence must match {report['head'][:12]}" if report.get("head") else "")]
    width = max(len(c["id"]) for c in checks)
    for c in checks:
        state = "advisory" if c["kind"] == "review" and c["state"] == "none" else c["state"].replace("_", " ")
        req = "required" if c["required"] else "optional"
        out.append(f"  {c['id']:<{width}}  {state:<14} {c['kind']:<8} {req}"
                   + (f"  {c['description']}" if c["description"] else ""))
        pad = " " * (width + 4)
        if c["command"]:
            out.append(f"{pad}$ {c['command']}")
        ev = c.get("evidence")
        if ev:
            bits = [("last tested " if ev["stale"] else "tested ") + (ev["sha"][:12] or "-")]
            if ev["exit_code"] is not None:
                bits.append(f"exit {ev['exit_code']}")
            bits.append(_when(ev["finished_at"]))
            if ev["duration_s"]:
                bits.append(f"{ev['duration_s']:.1f}s")
            if ev.get("by"):
                bits.append(f"by {ev['by']}" + (f": {ev['note']}" if ev.get("note") else ""))
            if ev["stale"]:
                bits.append("stale: the branch or the check changed since")
            out.append(pad + " · ".join(bits))
            if ev["log_path"]:
                out.append(f"{pad}log: {ev['log_path']}")
            if lines and c["outcome"] == "failed" and ev["output"].strip():
                out.extend(f"{pad}| {ln}" for ln in ev["output"].rstrip().splitlines()[-lines:])
        if c.get("waiver"):
            w = c["waiver"]
            out.append(f"{pad}waived by {w['by'] or '?'} ({_when(w['at'])}): {w['reason']}")
        if c.get("inbox_id"):
            out.append(f"{pad}waiting for your verdict: inbox item #{c['inbox_id']}")
    return "\n".join(out)


def cmd_checks(args: argparse.Namespace) -> None:
    """`workgang checks <task>` / `workgang show <task>`: a task's acceptance checks and their evidence."""
    from .evidence import task_report

    e = _engine(args)
    t = e.store.task(args.task)
    if t is None:
        sys.exit(f"error: no task {args.task}")
    report = task_report(e, t)
    if args.json:
        print(json.dumps(report if args.cmd == "checks" else {"task": t.to_dict(), "acceptance": report},
                         indent=2, default=str))
        return
    if args.cmd == "show":
        print(f"{t.id} {t.title}\n  {t.status} · {t.kind}"
              + (f" · after {', '.join(t.depends_on)}" if t.depends_on else "")
              + (f" · scope {', '.join(t.scope)}" if t.scope else ""))
        why = e.schedule_reason(t.id)
        if why and why.get("rule") != "finished":
            print(f"  why: {why['text']} [{why['rule']}]")
        if t.error and str(t.status) == "error":
            print(f"  error: {t.error.strip()[-500:]}")
        print()
    print(render_checks(report, args.lines))


def cmd_integration(args: argparse.Namespace) -> None:
    """`workgang integration prune [--all]`: delete kept failed integration candidates (branch and logs)."""
    e = _engine(args)
    pruned = e.integrator.prune(all_=args.all)
    print(f"pruned {len(pruned)} integration candidate(s)" + (f": {', '.join(pruned)}" if pruned else ""))


def cmd_doctor(args: argparse.Namespace) -> None:
    from .doctor import render, run_checks

    checks = run_checks(Path(args.repo))
    if args.json:
        print(json.dumps([c.to_dict() for c in checks], indent=2))
    else:
        print(render(checks))
    if any(c.status == "fail" for c in checks):
        sys.exit(1)


def cmd_notify(args: argparse.Namespace) -> None:
    """`workgang notify --test` sends one notification now; `--init` suggests a private ntfy.sh topic."""
    from . import notify
    from .config import Config

    if args.init:
        url = notify.random_topic_url()
        print("A random ntfy.sh topic (the name is its only password, so keep it private):\n"
              f"  {url}\n\nSubscribe to it in the ntfy app on your phone, keep the URL out of config.toml:\n"
              f"  export WORKGANG_WEBHOOK={url}      # PowerShell: $env:WORKGANG_WEBHOOK = \"{url}\"\n\n"
              "and add to .workgang/config.toml:\n"
              "  [notify]\n  webhook_url_env = \"WORKGANG_WEBHOOK\"\n  format = \"ntfy\"\n"
              "  base_url = \"http://<this machine's address>:8765\"   # links open the item on your phone")
        return
    cfg = Config.load(Path(args.repo))
    n = notify.Notifier(cfg, lambda _t: "")
    result = n.test()
    print(result)
    if "failed" in result or "HTTP 4" in result or "HTTP 5" in result or "are off" in result:
        sys.exit(1)


def cmd_inbox(args: argparse.Namespace) -> None:
    items = _call(args, "inbox.list", {"all": args.all})["items"]
    if args.json:
        print(json.dumps(items, indent=2, default=str))
        return
    for i in items:
        print(f"#{i['id']} {i['task_id']} {i['type']}: {json.dumps(i['payload'], default=str)[:200]}")


def cmd_export(args: argparse.Namespace) -> None:
    """Run status, events and evidence (T54): a summary, or the redacted JSON export (--json, --out FILE)."""
    payload = {"task": args.task or None, "transcripts": args.transcripts or None}
    doc = _call(args, "project.export", payload)
    if args.out:
        out = Path(args.out).resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(doc, indent=2, default=str) + "\n", encoding="utf-8", newline="\n")
        print(f"exported {len(doc['tasks'])} tasks to {out} (secrets and prompt bodies redacted, transcripts "
              f"{doc['transcripts']})")
        return
    if args.json:
        print(json.dumps(doc, indent=2, default=str))
        return
    st = doc["status"]
    counts: dict[str, int] = {}
    for row in doc["tasks"]:
        counts[row["task"]["status"]] = counts.get(row["task"]["status"], 0) + 1
    print(f"Workgang export {doc['exported_at']} (api {doc['api_version']}, workgang {doc['workgang_version']})")
    print(f"mode={st.get('mode')} inbox={len(doc['inbox'])} spend_total=${float(st.get('spend_total') or 0):.2f}  "
          + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    for row in doc["tasks"]:
        t, ev = row["task"], row["evidence"]
        passed = sum(1 for x in ev if x.get("status") == "passed")
        failed = sum(1 for x in ev if x.get("status") in ("failed", "timed_out", "error"))
        print(f"  {t['id']:>5} {t['status']:<17} events {len(row['events']):>4}  runs {len(row['runs']):>2}  "
              f"evidence {passed} passed/{failed} failed  {t['title']}")
    print("Use --json for the whole document, or --out FILE to save it.")


def cmd_events(args: argparse.Namespace) -> None:
    """Print the event log as a timeline, or export it as redacted JSON (--json)."""
    from .config import Config
    from .redact import Redactor
    from .store import Store
    from .timeline import export, render, timeline

    repo = Path(args.repo).resolve()
    db = repo / ".workgang" / "state.db"
    if not db.exists():
        sys.exit(f"error: no Workgang state in {repo} (run `workgang init` first)")
    _check_schema(repo)
    store = Store(db)   # read side only; safe beside a running `workgang serve` (WAL)
    if args.task and store.task(args.task) is None:
        sys.exit(f"error: no task {args.task}")
    if args.json:
        doc = export(store, args.task or None, prompts=args.include_prompts, limit=args.limit,
                     redactor=Redactor.from_env(cfg=Config.load(repo)))
        print(json.dumps(doc, indent=2, default=str))
        return
    records = timeline(store, args.task or None, transcript=args.all, limit=args.limit)
    print(render(records) if records else "No events yet.")


def cmd_metrics(args: argparse.Namespace) -> None:
    """Print the operational metrics derived from the event log (T46), or their JSON (--json)."""
    from . import metrics
    from .store import Store

    repo = Path(args.repo).resolve()
    db = repo / ".workgang" / "state.db"
    if not db.exists():
        sys.exit(f"error: no Workgang state in {repo} (run `workgang init` first)")
    _check_schema(repo)
    try:
        since = metrics.parse_since(args.since or None)
    except ValueError as e:
        sys.exit(f"error: {e}")
    store = Store(db)   # read side only; safe beside a running `workgang serve` (WAL)
    m = metrics.metrics(store, goal=args.goal or None, since=since)
    print(json.dumps(m, indent=2, default=str) if args.json else metrics.render(m))


def cmd_respond(args: argparse.Namespace) -> None:
    try:
        response = json.loads(args.response)
    except ValueError as e:
        sys.exit(f"error: the response is not valid JSON: {e}")
    out = _call(args, "inbox.respond", {"item_id": args.item, "response": response,
                                        "apply_to": [int(x) for x in _csv(args.apply_to)] or None,
                                        "standing": args.standing or None})
    if args.json:
        print(json.dumps(out, indent=2, default=str))
        return
    print("ok" + (f"; also applied to #{', #'.join(map(str, out['applied']))}" if out.get("applied") else "")
          + (f"; skipped #{', #'.join(map(str, out['skipped']))}" if out.get("skipped") else "")
          + ("; saved as standing guidance" if out.get("standing") else ""))


def cmd_waive(args: argparse.Namespace) -> None:
    e = _engine(args)

    async def go() -> None:
        await e.waive_check(args.task, args.check, args.reason, by=args.by)
        await asyncio.gather(*list(e.inflight), return_exceptions=True)   # a merge the waiver let carry on

    try:
        asyncio.run(go())
    except (KeyError, ValueError) as ex:
        raise SystemExit(f"error: {ex}") from None
    print(f"waived {args.task}:{args.check}")


def render_grants(rows: list[dict]) -> str:
    """Permission grants as text (T32): id, state, what they allow, where they apply, who granted them, expiry, uses."""
    import time
    if not rows:
        return "No grants."
    out = []
    now = time.time()
    for g in rows:
        what = (f"one use of {g['action'] or g['pattern']}" + (f" in {g['cwd']}" if g["cwd"] else "")) if g["once"] \
            else g["pattern"]
        where = "project" if g["scope"] == "project" else f"{g['scope']} {g['scope_ref']}"
        if g["kind"]:
            where += f" ({g['kind']} tasks)"
        bits = [f"granted by {g['granted_by'] or '?'} {_when(g['created_at'])}"]
        if g["task_id"]:
            bits.append(f"asked by {g['task_id']}" + (f" (inbox #{g['inbox_id']})" if g["inbox_id"] else ""))
        if g["expires_at"]:
            bits.append(("expired " if g["expires_at"] <= now else "expires ") + _when(g["expires_at"]))
        elif not g["once"]:
            bits.append("no expiry")
        bits.append(f"{g['uses']} use{'' if g['uses'] == 1 else 's'}"
                    + (f", last {_when(g['used_at'])}" if g["used_at"] else ""))
        if g["revoked_at"]:
            bits.append(f"revoked by {g['revoked_by'] or '?'} {_when(g['revoked_at'])}")
        out.append(f"#{g['id']:<4} {g['state']:<8} {what}  [{where}]\n      " + " · ".join(bits))
    return "\n".join(out)


def cmd_grants(args: argparse.Namespace) -> None:
    """`workgang grants [--all] [--task T] [--json]` lists permission grants; `workgang grants revoke <id>` (or
    `--revoke <id>`) revokes one. The running server reads grants at every tool call, so a revocation from here
    reaches its sessions at their next call."""
    revoke = args.revoke
    if args.action == "revoke":
        if args.id is None:
            sys.exit("error: workgang grants revoke <id>")
        revoke = args.id
    elif args.id is not None:
        sys.exit(f"error: unexpected argument {args.id}; did you mean `workgang grants revoke {args.id}`?")
    e = _engine(args)
    if revoke is not None:
        try:
            g = e.revoke_grant(revoke, by=args.by, reason=args.reason)
        except KeyError as ex:
            sys.exit(f"error: {ex.args[0] if ex.args else ex}")
        if args.json:
            print(json.dumps(g, indent=2, default=str))
        else:
            print(f"revoked grant #{g['id']} ({g['pattern'] or g['action']}); sessions lose it at their next tool call")
        return
    try:
        rows = e.list_grants(include_inactive=args.all, task_id=args.task or None)
    except KeyError:
        sys.exit(f"error: no task {args.task}")
    if args.json:
        print(json.dumps(rows, indent=2, default=str))
        return
    if not rows:
        print("No grants." if args.all else "No active grants (--all shows used, expired and revoked ones).")
        return
    print(render_grants(rows))


def cmd_lint(args: argparse.Namespace) -> None:
    """Check plans for problems before approval (T21): every plan, a plan, a goal, a task, or a planner's drafts."""
    from . import planlint
    from .config import Config
    from .specs import load_all
    from .store import Store

    repo = Path(args.repo).resolve()
    _check_schema(repo)
    try:
        _goals, plans, tasks = load_all(repo)
    except ValueError as ex:
        sys.exit(f"error: {ex}")
    target = args.target.strip()
    db = repo / ".workgang" / "state.db"
    limits = planlint.Limits.from_config(Config.load(repo).get) if (repo / ".workgang").is_dir() else None
    store = Store(db) if db.exists() else None   # read side only: statuses and drafts; safe beside `serve`
    if store is not None:
        known = {t.id: t for t in store.tasks()}
        for t in tasks:
            if t.id in known:
                t.status = known[t.id].status
        drafts = list(store.get_setting(f"drafts:{target}", [])) if target else []
        if drafts:   # a planning task: lint its proposal beside everything else
            subjects = [known[d] for d in drafts if d in known]
            others = [t for t in tasks if t.id not in drafts]
            found = planlint.lint(subjects, others, {p.id: list(p.scope) for p in plans}, limits)
            _print_lint(found, args.json, args.errors_only)
            return
    try:
        found = planlint.for_target(tasks, target, plans, limits)
    except KeyError:
        sys.exit(f"error: no plan, goal or task {target}")
    _print_lint(found, args.json, args.errors_only)


def _print_lint(found: list, as_json: bool, errors_only: bool = False) -> None:
    from . import planlint

    if errors_only:
        found = planlint.errors(found)
    print(json.dumps(planlint.report(found), indent=2) if as_json else planlint.render(found))
    if planlint.errors(found):
        sys.exit(1)


def cmd_mode(args: argparse.Namespace) -> None:
    _call(args, "project.set_mode", {"mode": args.mode})
    print(f"mode set to {args.mode}")


def cmd_run(args: argparse.Namespace) -> None:
    """Headless: run the scheduler until nothing more can start."""
    from . import ci
    if ci.in_ci(getattr(args, "ci", False)):
        sys.exit(_run_ci(args))
    e = _engine(args)
    e.recover()
    e.housekeeping()   # T101: daily backup and retention, before anything starts
    if args.mode:
        e.set_mode(Mode(args.mode))

    async def go() -> None:
        await e.wait_idle(timeout=args.timeout)
    asyncio.run(go())
    cmd_status(argparse.Namespace(**{**vars(args), "json": False}))


def _run_ci(args: argparse.Namespace) -> int:
    """`workgang run` in a CI job (G2, T66): refusals first, a deadline, work kept across runners, exit codes."""
    from . import ci
    had_state = (Path(args.repo).resolve() / ".workgang" / "state.db").exists()
    if not had_state and not args.fresh:   # before the engine exists, so a refused run leaves no empty state.db
        err = ci.missing_state()
        if os.environ.get("GITHUB_ACTIONS"):
            print(f"::error title=Workgang::{ci.annotation(str(err))}")
        print(f"error: {err}", file=sys.stderr)
        return ci.EXIT_ERROR
    e = _engine(args)
    mode = Mode(args.mode) if args.mode else Mode.UNATTENDED
    if args.max_tasks is not None or args.max_usd is not None:
        e.set_caps(mode, max_tasks=args.max_tasks, max_usd=args.max_usd)
    try:
        ci.preflight(e, mode, had_state=had_state, fresh=args.fresh)
    except ci.CIRefusal as err:
        if os.environ.get("GITHUB_ACTIONS"):
            print(f"::error title=Workgang::{ci.annotation(str(err))}")
        print(f"error: {err}", file=sys.stderr)
        return ci.EXIT_ERROR
    restored = ci.restore_wip(e)
    forgotten = ci.forget_sessions(e)
    if restored or forgotten:
        print(f"restored work in progress for {', '.join(restored) or 'no tasks'}; "
              f"{len(forgotten)} earlier session(s) can't be resumed here, those tasks get a full briefing")
    e.recover()
    e.housekeeping(take_backup=False)   # retention keeps the cached state small; the cache is the backup here
    e.set_mode(mode)
    e.feedback_without_session = True
    before = ci.snapshot(e)
    limit = args.max_minutes * 60 if args.max_minutes else args.timeout

    async def work() -> None:
        if args.pr:
            tid = await e.poll_pr(args.pr)
            print(f"pull request #{args.pr}: " + (f"task {tid}" if tid else "no open task landed as it"))
            await ci.finish_task(e, tid)
        else:
            await e.poll_prs(force=True)   # every open pull request once, then the normal run
            await e.wait_idle(timeout=args.timeout + 60)

    async def go() -> bool:
        try:
            await asyncio.wait_for(work(), timeout=limit)
            return False
        except TimeoutError:
            await e.shutdown()
            return True
    stopped = asyncio.run(go())
    if stopped:
        e.recover()   # interrupted tasks go back to ready, their worktrees kept for save_wip
    pushed = ci.save_wip(e)
    if pushed:
        print(f"saved work in progress for {', '.join(pushed)}")
    o = ci.outcome(e, mode, before, stopped=stopped)
    ci.report(o)
    cmd_status(argparse.Namespace(**{**vars(args), "json": False}))
    return o.code


def cmd_state(args: argparse.Namespace) -> None:
    """Save, restore or check a state snapshot (for keeping state between CI runs)."""
    from . import statesnap
    from .config import Config
    from .redact import Redactor
    repo = Path(args.repo).resolve()
    db, snap = repo / ".workgang" / "state.db", Path(args.dir).resolve()
    try:
        if args.action == "save":
            m = statesnap.save(db, snap, Redactor.from_env(cfg=Config.load(repo)))
        elif args.action == "restore":
            m = statesnap.restore(snap, db)
        else:
            m = statesnap.check(snap)
    except statesnap.SnapshotError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(m, indent=2) if args.json else
          f"{args.action}: ok (Workgang {m['workgang']}, database version {m['db_version']}, {m['bytes']:,} bytes)")


def cmd_backup(args: argparse.Namespace) -> None:
    """Back up Workgang's runtime state, or list the backups (T99)."""
    from . import backup
    repo = Path(args.repo).resolve()
    if args.list:
        rows = backup.list_backups(repo)
        if args.json:
            print(json.dumps(rows, indent=2))
            return
        if not rows:
            print(f"no backups in {backup.backup_root(repo)}")
        for r in rows:
            print(f"{r['name']}\n    " + (backup.describe(r["manifest"]) if "manifest" in r else r["problem"]))
        return
    try:
        path, m = backup.create(repo, to=Path(args.to) if args.to else None, transcripts=not args.no_transcripts,
                                redacted=args.redacted)
    except backup.BackupError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(2)
    if args.json:
        print(json.dumps({"path": str(path), "manifest": m}, indent=2))
        return
    print(f"backup written to {path}\n  {backup.describe(m)}")
    if m.get("mode") == "full":
        print("  It holds everything state.db does (prompts and answers too), so keep it as private as the "
              "repository; use --redacted for a copy that leaves this machine.")


def cmd_restore(args: argparse.Namespace) -> None:
    """Replace the runtime state with a backup, after checking it (T99)."""
    from . import backup
    repo = Path(args.repo).resolve()
    try:
        out = backup.restore(repo, Path(args.path), no_backup=args.no_backup)
    except backup.BackupError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(2)
    if args.json:
        print(json.dumps(out, indent=2))
        return
    print(f"restored {out['restored']}\n  {backup.describe(out['manifest'])}")
    if out.get("backup"):
        print(f"  the state it replaced is in {out['backup']}" + (" (a raw copy: it couldn't be read)"
                                                                 if out.get("backup_raw") else ""))
    print("Start `workgang serve` or `workgang run`: work that was in flight is reconciled with git first.")


def cmd_data(args: argparse.Namespace) -> None:
    """Inspect, export, purge or reset Workgang's runtime data (T100)."""
    from . import datacmd
    repo = Path(args.repo).resolve()
    try:
        if args.action == "inspect":
            info = datacmd.inspect(repo)
            print(json.dumps(info, indent=2) if args.json else datacmd.render_inspect(info))
            return
        if args.action == "export":
            from .config import Config
            from .redact import Redactor
            if not args.out:
                sys.exit("error: data export needs --out FOLDER")
            out = datacmd.export(repo, Path(args.out).resolve(), transcripts=args.transcripts,
                                 prompts=args.include_prompts, redactor=Redactor.from_env(cfg=Config.load(repo)))
            print(json.dumps(out, indent=2) if args.json else
                  f"exported {', '.join(out['files'])} to {out['dir']} (transcripts {out['transcripts']}, "
                  f"prompts {out['prompts']})")
            return
        if args.action == "purge":
            if not args.before:
                sys.exit("error: data purge needs --before DATE (an ISO date, e.g. 2026-12-01)")
            cats = [c.strip() for c in args.category.split(",") if c.strip()] if args.category else \
                list(datacmd.CATEGORIES)
            out = datacmd.purge(repo, datacmd.parse_date(args.before), cats, task=args.task, backups=args.backups,
                                no_backup=args.no_backup)
            if args.json:
                print(json.dumps(out, indent=2))
                return
            d = out["deleted"]
            print("purged: " + (", ".join(f"{k.replace('_', ' ')} {v}" for k, v in d.items()) or "nothing eligible")
                  + f" (from {len(out.get('tasks', []))} finished task(s))")
            if out.get("backup"):
                print(f"backup first: {out['backup']}")
            if out.get("backups_kept"):
                print(f"{out['backups_kept']} backup(s) may still hold purged data; add --backups (and --no-backup) "
                      "to delete them too")
            return
        if args.action == "prune":   # T101: the [retention] settings, now (run/serve do this daily)
            from .config import Config
            out = datacmd.prune(repo, Config.load(repo))
            datacmd.record_retention(repo, out, reason="workgang data prune")
            if args.json:
                print(json.dumps(out, indent=2))
                return
            if not out["cutoffs"]:
                print("retention keeps everything (every [retention] setting is 0)")
                return
            d = {k: v for k, v in out["deleted"].items() if v}
            print("pruned: " + (", ".join(f"{k.replace('_', ' ')} {v}" for k, v in d.items()) or "nothing was due"))
            return
        out = datacmd.reset(repo, confirm=args.yes, no_backup=args.no_backup)
        print(json.dumps(out, indent=2) if args.json else
              f"reset: removed {len(out['removed'])} item(s) and {out['refs']} Workgang branch(es)"
              + (f"; backup at {out['backup']}" if out.get("backup") else ""))
    except datacmd.DataError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(2)


def cmd_github(args: argparse.Namespace) -> None:
    """The inbox on GitHub issues (an optional extra for CI runs)."""
    from . import inbox_github
    from .github import GitHubError
    e = _engine(args)
    gh = e._gh()
    try:
        if args.action == "sync-inbox":
            r = inbox_github.sync(e, gh)
            print(f"opened {len(r.opened)} issue(s), closed {len(r.closed)}")
        else:
            r = asyncio.run(inbox_github.respond(e, gh, issue=args.issue or None))
            print(f"answered {len(r.answered)} item(s), refused {len(r.refused)} comment(s)")
            for why in r.refused:
                print(f"  refused {why}")
    except GitHubError as err:
        print(f"error: {err}", file=sys.stderr)
        sys.exit(1)


def cmd_skills(args: argparse.Namespace) -> None:
    """List, locate or install the Claude Code skills for working with a Workgang project."""
    from . import skills

    if args.action == "list":
        for name in skills.available():
            print(name)
        return
    if args.action == "path":
        print(skills.PLUGIN_DIR)
        return
    dest = skills.target_dir(Path(args.repo).resolve() if args.project else None)
    try:
        results = skills.install(dest, args.names or None, force=args.force)
    except ValueError as e:
        sys.exit(f"error: {e}")
    for r in results:
        note = " (differs from the bundled copy; use --force to replace it)" if r.action == "skipped" else ""
        print(f"{r.action:>9}  {r.path}{note}")
    if args.project:
        print("Commit .claude/skills/ to share them. Workgang's own task sessions load project skills too; "
              "the skills tell those sessions to follow their briefing instead.")


def cmd_migrate(args: argparse.Namespace) -> None:
    """Find existing plans and tasks (Task Master, Backlog.md, spec-kit, TODO.md ...) and import them."""
    from . import migrate
    from .config import Config

    only = [o.strip() for o in (args.only or "").split(",") if o.strip()]
    inv = migrate.inventory(Path(args.repo), only=only or None, github=args.github_issues)
    inv.skip_prose = migrate.prose_skip_reason(Config.load(inv.repo), no_claude=args.no_claude)
    if not args.apply:
        if args.json:
            print(json.dumps(inv.to_dict(), indent=2, default=str))
            return
        print(migrate.render(inv))
        if any(s.importable for s in inv.sources):
            print("\nDry run: nothing was changed. Run `workgang migrate --apply` to import this.")
        return
    if migrate.serving(Path(args.repo).resolve()):
        sys.exit(f"error: {migrate.SERVING_ERROR}")
    e = _engine(args)
    try:
        res = migrate.apply(e, inv, goal_id=args.goal or None)
    except ValueError as err:
        sys.exit(f"error: {err}")
    if args.json:
        print(json.dumps(res.to_dict(), indent=2))
        return
    skipped = [n for n in res.notes if n != "nothing new to import"]
    if not res.tasks and not res.planners:
        print("Nothing new to import.")
        for n in skipped:
            print(f"Note: {n}")
        return
    print(f"Imported into {res.goal}: {len(res.plans)} plan(s), {len(res.tasks)} task(s), "
          f"{len(res.planners)} planning task(s) for Claude Code.")
    if res.planners:
        print("The planning tasks read your roadmaps and notes and propose draft tasks for you to approve.")
    for n in skipped:
        print(f"Note: {n}")
    print("Source files are unchanged. Next: `workgang status`, then `workgang serve --open`.")


def cmd_mcp(args: argparse.Namespace) -> None:
    """Serve Workgang's tools to Claude Code over stdio (the Claude Code plugin starts this)."""
    from .mcp_server import Project, find_project, serve

    serve(Project(find_project(Path(args.repo))))


def cmd_demo(args: argparse.Namespace) -> None:
    """Spin up a throwaway repo with the fake runner and sample tasks, then serve it."""
    root = Path(tempfile.mkdtemp(prefix="workgang-demo-"))
    if args.scenario:   # an end-to-end demonstration scenario (.workgang/reviews/T82.md)
        from . import demos
        repo = demos.seed(root, args.scenario)
        sc = demos.SCENARIOS[args.scenario]
        print(f"Scenario {sc.name}: {sc.title}\n{sc.summary}\nDemo repo at {repo}")
        cmd_serve(argparse.Namespace(repo=str(repo), host=args.host, port=args.port, token="", open=args.open,
                                     fake=True))
        return
    repo = root / "demo"
    repo.mkdir()
    for c in (["init", "-b", "main"], ["config", "user.email", "demo@example.com"], ["config", "user.name", "Demo"]):
        subprocess.run(["git", *c], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("# Demo project\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    (repo / ".workgang").mkdir()
    (repo / ".workgang" / "config.toml").write_text(
        f'schema = {SCHEMA_VERSION}\n'
        f'[git]\nworktree_root = "{(root / "wt").as_posix()}"\n[gate]\ncommands = []\n[claude]\nrunner = "fake"\n'
        '[questions]\nlive_wait_min_attended = 30\n',
        encoding="utf-8")
    e = Engine(repo)
    e.init_project()
    g = e.create_goal("Demo goal", "A sample goal driven by the fake runner.", auto_plan=False)
    p = e.create_plan(g.id, "Demo plan", "Shows each kind of task.", with_planner=False,
                      scope=["src/**", "docs/**"])
    questions = [
        {"question": "Where should task data be stored?", "header": "Storage",
         "options": [
             {"label": "SQLite", "description": "One file, transactions, easy queries",
              "preview": "```python\ndb = sqlite3.connect('app.db')\ndb.execute('SELECT * FROM items')\n```"},
             {"label": "JSON files", "description": "Human-readable, diff-friendly, no queries",
              "preview": "```json\n{\n  \"items\": [{\"id\": 1, \"name\": \"first\"}]\n}\n```"},
             {"label": "Postgres", "description": "Server process; overkill for one user",
              "preview": "```\npostgresql://localhost:5432/app\n```"}]},
        {"question": "Which exports do you need in the first version?", "header": "Exports", "multiSelect": True,
         "options": [{"label": "CSV", "description": "Opens in Excel"},
                     {"label": "Parquet", "description": "Fast columnar, for pandas/xarray"},
                     {"label": "Excel", "description": "Formatted workbook"}]},
        {"question": "How should dates be shown?", "header": "Dates",
         "options": [{"label": "14.12.2026", "description": "Day first"},
                     {"label": "2026-12-14", "description": "ISO 8601"}]},
    ]
    a = e.create_task(p.id, "Decide the storage format", "grill", "fake: cost 0.12\nfake: askuq " + json.dumps(questions))
    b = e.create_task(p.id, "Write the design doc", "review", "fake: sleep 2\nfake: review .workgang/reviews/design.md",
                      [a.id])
    c = e.create_task(p.id, "Implement storage", "build",
                      "fake: sleep 3\nfake: edit src/storage/db.py print('stored')\nfake: commit storage", [b.id],
                      scope=["src/storage/**"])
    e.create_task(p.id, "Receive sample data", "external", "Waiting for the sample CSV from finance.")
    e.create_task(p.id, "Run a risky command", "build", "fake: sleep 1\nfake: permission rm -rf build", [c.id])
    e.create_task(p.id, "Wire the API to shared config", "build",
                  "fake: sleep 1\nfake: edit packages/shared/config.py TIMEOUT = 30", scope=["packages/api/**"])
    e.create_task(p.id, "Independent build", "build",
                  "fake: sleep 4\nfake: context 96000\nfake: cost 0.84\nfake: write packages/api/src/client.py import x\n"
                  "fake: write packages/api/src/models.py class M: pass\nfake: commit api client\n"
                  "fake: write packages/api/README.md # API\nfake: commit api docs", scope=["packages/api/**"])
    e.set_caps("unattended", max_tasks=10, max_usd=5.0)
    e.set_session_budget(1.5)
    print(f"Demo repo at {repo}")
    cmd_serve(argparse.Namespace(repo=str(repo), host=args.host, port=args.port, token="", open=args.open, fake=True,
                                 lan=args.lan))


def _demo_names() -> list[str]:
    from . import demos
    return sorted(demos.SCENARIOS)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="workgang", description="Orchestrate Claude Code sessions over a task DAG.")
    ap.add_argument("--version", action="version", version=__version__)
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name: str, fn, help_: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_)
        p.add_argument("--repo", default=".", help="path to the managed git repo (default: .)")
        p.set_defaults(fn=fn)
        return p

    add("init", cmd_init, "set up .workgang/ in a repo")
    p = add("serve", cmd_serve, "run the scheduler and the web GUI")
    p.add_argument("--host", default="")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--token", default="", help=argparse.SUPPRESS)    # refused with a message since T121 (H5)
    p.add_argument("--open", action="store_true", help="open the browser")
    p.add_argument("--fake", action="store_true", help="use the fake runner (no Claude)")
    p.add_argument("--lan", action="store_true",
                   help="same-WiFi mode: listen on this machine's private LAN address so a phone can pair (plain HTTP)")
    p = add("goal", cmd_goal, "create a goal (with a planning task)")
    p.add_argument("title")
    p.add_argument("--body", default="")
    p.add_argument("--no-plan", action="store_true")
    p = add("plan", cmd_plan, "create a plan under a goal")
    p.add_argument("goal")
    p.add_argument("title")
    p.add_argument("--body", default="")
    p.add_argument("--no-plan", action="store_true")
    p.add_argument("--scope", default="", help="default write scope for the plan's tasks, e.g. 'packages/api/**'")
    p = add("task", cmd_task, "create a task in a plan")
    p.add_argument("plan")
    p.add_argument("title")
    p.add_argument("--kind", default="build", choices=["build", "grill", "review", "external", "plan"])
    p.add_argument("--after", default="", help="comma-separated task ids this depends on")
    p.add_argument("--body", default="")
    p.add_argument("--estimate", type=float, default=1.0)
    p.add_argument("--scope", default="", help="write scope: comma-separated globs, e.g. 'packages/api/**,docs/api/**'")
    p.add_argument("--model", default="", help="model for this task's sessions, e.g. 'haiku' or 'opus'")
    p.add_argument("--effort", default="", choices=["", "low", "medium", "high", "xhigh", "max"])
    p.add_argument("--agent", default="", help="agent profile from [agents.<name>] in config.toml")
    p.add_argument("--priority", type=int, default=0, help="higher runs first among ready tasks")
    p.add_argument("--deadline", default="", help="YYYY-MM-DD")
    p = add("edit", cmd_edit, "change a task's spec fields")
    p.add_argument("task")
    for flag in ("title", "body", "model", "agent", "deadline"):
        p.add_argument(f"--{flag}")
    p.add_argument("--kind", choices=["build", "grill", "review", "external", "plan"])
    p.add_argument("--effort", choices=["", "low", "medium", "high", "xhigh", "max"])
    p.add_argument("--estimate", type=float)
    p.add_argument("--priority", type=int)
    p.add_argument("--after", help="comma-separated task ids it depends on (replaces the list; '' for none)")
    p.add_argument("--scope", help="write scope: comma-separated globs (replaces it; '' for the plan's)")
    p.add_argument("--json", action="store_true")
    actions = {"cancel": "cancel a task", "retry": "retry a task (-m: a hint for the session)",
               "restart": "restart a task with a fresh session", "reopen": "reopen a finished task",
               "resolve": "resolve an external task (-m: the outcome)",
               "widen": "add globs (-m 'a/**,b/**') to a task's write scope",
               "message": "send a message to a task's session (-m: the text)"}
    for name, help_ in actions.items():
        p = add(name, cmd_action, help_)
        p.add_argument("task")
        p.add_argument("-m", "--text", default="", required=name in ("message", "widen"))
        p.add_argument("--json", action="store_true")
    p = add("action", cmd_action, "act on a task: retry, restart, reopen, reject, cancel, resolve, widen, message")
    p.add_argument("task")
    p.add_argument("action", choices=["retry", "restart", "reopen", "reject", "cancel", "resolve", "widen", "message"])
    p.add_argument("-m", "--text", default="")
    p.add_argument("--json", action="store_true")
    for name, help_ in (("approve", "approve a task's open review"),
                        ("changes", "ask for changes on a task's open review (-m: what to change)"),
                        ("reject", "reject a task's open review")):
        p = add(name, cmd_review, help_)
        p.add_argument("task")
        p.add_argument("-m", "--text", default="")
        p.add_argument("--json", action="store_true")
    for name, help_ in (("plan-approve", "approve the tasks a plan's planning task proposed"),
                        ("plan-reject", "reject the tasks a plan's planning task proposed")):
        p = add(name, cmd_plan_decide, help_)
        p.add_argument("plan")
        p.add_argument("-m", "--text", default="")
        p.add_argument("--json", action="store_true")
    add("pause", cmd_pause, "pause: no new sessions start")
    p = add("resume", cmd_resume, "resume after a pause (attended unless --mode) and clear a rate-limit pause")
    p.add_argument("--mode", choices=["attended", "unattended"])
    p = add("rollback", cmd_rollback, "move main back to just before a task landed, reopening it and later tasks")
    p.add_argument("task")
    p.add_argument("--json", action="store_true")
    p = add("doctor", cmd_doctor, "check that git, Claude Code, auth, the gate and the UI are ready")
    p.add_argument("--json", action="store_true")
    p = add("status", cmd_status, "print plans and tasks")
    p.add_argument("--json", action="store_true")
    p = add("inbox", cmd_inbox, "list items waiting on you")
    p.add_argument("--all", action="store_true", help="answered items too")
    p.add_argument("--json", action="store_true")
    p = add("notify", cmd_notify, "send a test notification, or suggest a private ntfy topic")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--test", action="store_true", help="send one notification now and print the result")
    g.add_argument("--init", action="store_true", help="print a random ntfy.sh topic and the settings to use it")
    for name, help_ in (("checks", "show a task's acceptance checks: state, evidence, waivers"),
                        ("show", "show a task: status, why it waits, and its acceptance checks")):
        p = add(name, cmd_checks, help_)
        p.add_argument("task")
        p.add_argument("--json", action="store_true")
        p.add_argument("--lines", type=int, default=8, help="output lines shown for failing checks (default 8)")
    p = add("events", cmd_events, "show the event timeline, or export it as redacted JSON")
    p.add_argument("--task", default="", help="only this task's events")
    p.add_argument("--json", action="store_true",
                   help="export JSON: every event, secrets and prompt bodies redacted")
    p.add_argument("--include-prompts", action="store_true", help="with --json: keep prompt bodies (secrets still redacted)")
    p.add_argument("--all", action="store_true", help="include the session transcript (assistant text, tool calls)")
    p.add_argument("--limit", type=int, default=0, help="only the newest N events (default: all)")
    p = add("export", cmd_export, "export run status, events and evidence (secrets redacted)")
    p.add_argument("--json", action="store_true", help="print the whole export as JSON")
    p.add_argument("--out", default="", help="write the JSON export to this file")
    p.add_argument("--task", default="", help="only this task")
    p.add_argument("--transcripts", action="store_true", help="include the session transcripts")
    p = add("metrics", cmd_metrics, "operational metrics derived from the event log")
    p.add_argument("--json", action="store_true", help="print the metrics as JSON")
    p.add_argument("--goal", default="", help="only this goal's tasks, e.g. G1")
    p.add_argument("--since", default="", help="only events since then: 7d, 12h, 2026-12-01 or a Unix time")
    p = add("respond", cmd_respond, "respond to an inbox item with JSON")
    p.add_argument("item", type=int)
    p.add_argument("response", help='e.g. \'{"answers": {"q1": "yes"}}\' or \'{"verdict": "approve"}\'')
    p.add_argument("--apply-to", default="", help="comma-separated linked items to give the same answer")
    p.add_argument("--standing", default="", help="also save this text as standing guidance (questions only)")
    p.add_argument("--json", action="store_true")
    p = add("waive", cmd_waive, "waive a task's acceptance check (a person only; the reason is logged)")
    p.add_argument("task")
    p.add_argument("check")
    p.add_argument("--reason", required=True, help="why the check is waived (goes to decisions.md)")
    p.add_argument("--by", default="", help="who waives it (default: git user.name)")
    p = add("grants", cmd_grants, "list the permission grants you gave sessions, or revoke one")
    p.add_argument("action", nargs="?", choices=["list", "revoke"], default="list")
    p.add_argument("id", nargs="?", type=int, help="with revoke: the grant to revoke")
    p.add_argument("--all", action="store_true", help="include used, expired and revoked grants")
    p.add_argument("--task", default="", help="only grants that apply to this task (its own, its plan's, the project's)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--revoke", type=int, metavar="ID", help="revoke this grant (same as `grants revoke ID`)")
    p.add_argument("--reason", default="", help="why it is revoked (goes into the event log)")
    p.add_argument("--by", default="", help="who revokes it (default: git user.name)")
    p = add("lint", cmd_lint, "check plans for problems before approval (errors exit 1)")
    p.add_argument("target", nargs="?", default="",
                   help="a plan (P3), goal (G1: all its plans), task, or planning task (its drafts); default: all")
    p.add_argument("--json", action="store_true")
    p.add_argument("--errors-only", action="store_true", help="leave warnings out")
    p = add("integration", cmd_integration, "manage integration candidates (gate.integration_commands)")
    p.add_argument("action", choices=["prune"])
    p.add_argument("--all", action="store_true",
                   help="delete every finished candidate's branch and logs, whatever its age (never an open one)")
    p = add("mode", cmd_mode, "set attended / unattended / paused")
    p.add_argument("mode", choices=[m.value for m in Mode])
    p = add("run", cmd_run, "headless: run until idle")
    p.add_argument("--mode", choices=[m.value for m in Mode])
    p.add_argument("--timeout", type=float, default=3600)
    p.add_argument("--fake", action="store_true")
    p.add_argument("--ci", action="store_true",
                   help="CI mode (also WORKGANG_CI=1): refusals, exit codes 0/1/2, job summary, "
                        "work in progress kept across runners")
    p.add_argument("--max-minutes", type=float, default=0,
                   help="CI mode: stop at this deadline; interrupted tasks carry on next run")
    p.add_argument("--fresh", action="store_true", help="CI mode: allow a run with no restored state (first run)")
    p.add_argument("--max-tasks", type=int, default=None, help="CI mode: set the cap on tasks for this mode")
    p.add_argument("--max-usd", type=float, default=None, help="CI mode: set the spending cap for this mode")
    p.add_argument("--pr", type=int, default=0,
                   help="CI mode: only follow up this pull request (CI result, review, merge), then stop")
    p = add("github", cmd_github, "the inbox on GitHub issues: post new items, take answers from comments (for CI)")
    p.add_argument("action", choices=["sync-inbox", "respond"])
    p.add_argument("--issue", type=int, default=0, help="respond: only this issue (default: every open one)")
    p = add("data", cmd_data, "inspect, export, purge or reset Workgang's runtime data (not your committed plans)")
    p.add_argument("action", choices=["inspect", "export", "purge", "prune", "reset"])
    p.add_argument("--out", default="", help="export: folder for the JSON files")
    p.add_argument("--transcripts", action="store_true", help="export: include agent transcripts")
    p.add_argument("--include-prompts", action="store_true", help="export: keep prompt bodies (default: size+hash)")
    p.add_argument("--before", default="", help="purge: only data older than this ISO date")
    p.add_argument("--category", default="", help="purge: comma-separated: transcripts,prompts,events,evidence,"
                                                  "uploads (default: all)")
    p.add_argument("--task", default="", help="purge: only this finished task")
    p.add_argument("--backups", action="store_true", help="purge: also delete backups (they may hold the data)")
    p.add_argument("--no-backup", action="store_true", help="purge/reset: don't take a backup first")
    p.add_argument("--yes", action="store_true", help="reset: confirm")
    p.add_argument("--json", action="store_true")
    p = add("backup", cmd_backup, "back up Workgang's runtime state (state.db, evidence, uploads), or --list them")
    p.add_argument("--to", default="", help="write the backup into this (new or empty) folder")
    p.add_argument("--no-transcripts", action="store_true", help="leave the agent transcripts out")
    p.add_argument("--redacted", action="store_true",
                   help="no transcripts, secrets and prompt bodies redacted, no evidence or uploads (to share)")
    p.add_argument("--list", action="store_true", help="list the backups instead")
    p.add_argument("--json", action="store_true")
    p = add("restore", cmd_restore, "replace the runtime state with a backup (checked first; current state kept)")
    p.add_argument("path", help="a backup folder (see `workgang backup --list`)")
    p.add_argument("--no-backup", action="store_true", help="don't back up the current state first")
    p.add_argument("--json", action="store_true")
    p = add("state", cmd_state, "save, restore or check a state snapshot (keeps state between CI runs)")
    p.add_argument("action", choices=["save", "restore", "check"])
    p.add_argument("dir", help="snapshot folder (state.db + manifest.json)")
    p.add_argument("--json", action="store_true")
    p = add("migrate", cmd_migrate, "import existing plans and tasks (Task Master, Backlog.md, spec-kit, TODO.md ...)")
    p.add_argument("--apply", action="store_true", help="create the plans and tasks (default: dry run)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--only", default="", help="comma-separated formats, e.g. 'spec-kit,checklist' (see the docs)")
    p.add_argument("--github-issues", action="store_true", help="also import open GitHub issues (uses gh)")
    p.add_argument("--goal", default="", help="add the plans under this existing goal instead of a new one")
    p.add_argument("--no-claude", action="store_true",
                   help="import structured sources only; leave roadmaps and other prose for a later run")
    p = sub.add_parser("skills", help="install the Claude Code skills for working with a Workgang project")
    p.add_argument("action", choices=["install", "list", "path"],
                   help="install: copy the skills into ~/.claude/skills (or the repo with --project); "
                        "list: show their names; path: print the Claude Code plugin folder")
    p.add_argument("names", nargs="*", help="skills to install (default: all)")
    p.add_argument("--project", action="store_true", help="install into <repo>/.claude/skills instead")
    p.add_argument("--repo", default=".", help="the repo for --project (default: .)")
    p.add_argument("--force", action="store_true", help="replace skill folders that differ from the bundled copy")
    p.set_defaults(fn=cmd_skills)
    p = add("upgrade", cmd_upgrade, "upgrade .workgang/ files from an older Workgang to the current format")
    p.add_argument("--dry-run", action="store_true", help="show exactly what would change; write nothing")
    p = add("mcp", cmd_mcp, "serve Workgang's tools to Claude Code over stdio (MCP)")
    p = sub.add_parser("demo", help="serve a throwaway demo repo using the fake runner")
    p.add_argument("--host", default="")
    p.add_argument("--lan", action="store_true", help="same-WiFi mode, to try Workgang from a phone")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--open", action="store_true")
    p.add_argument("--scenario", default="", choices=["", *_demo_names()], metavar="NAME",
                   help="serve an end-to-end demonstration scenario instead: " + ", ".join(_demo_names()))
    p.set_defaults(fn=cmd_demo)

    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args.fn(args)


if __name__ == "__main__":
    main()
