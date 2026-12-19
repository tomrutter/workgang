import { Fragment, useEffect, useState } from "react";
import { api } from "../api";
import { live } from "../live";
import type { AgentsReport, DoctorCheck, Snapshot } from "../types";
import { CapabilityMatrix } from "../components/Capabilities";
import { browserNotifications, setBrowserNotifications } from "../live";
import { Devices } from "./Devices";

interface SettingsData {
  mode: string;
  max_parallel: number;
  paused_until: number;
  config: any;          // secrets (server.token, webhook URLs, keys) arrive as "***"
  token_set: boolean;
  config_path: string;
  granted_permissions: Record<string, string[]>;
}
interface RollbackPoint { tag: string; sha: string; date: string; task_id: string }

export function Settings({ snap }: { snap: Snapshot }) {
  const [s, setS] = useState<SettingsData | null>(null);
  const [points, setPoints] = useState<RollbackPoint[]>([]);
  const [msg, setMsg] = useState("");
  const load = () => {
    api.get<SettingsData>("/api/settings").then(setS);
    api.get<RollbackPoint[]>("/api/rollback").then(setPoints);
  };
  useEffect(load, []);
  if (!s) return <p className="muted">Loading…</p>;

  const rollback = async (taskId: string) => {
    if (!confirm(`Reset main to before ${taskId} was merged? ${taskId} and every task merged after it will reopen.`)) return;
    try {
      const r = await api.post<{ reopened: string[] }>("/api/rollback", { task_id: taskId });
      setMsg(`Rolled back. Reopened ${r.reopened.join(", ")}.`);
      load(); live.scheduleRefresh(0);
    } catch (e) { setMsg(String((e as Error).message)); }
  };

  return (
    <div className="settings">
      <h2>Settings</h2>
      {snap.paused_until > Date.now() / 1000 && (
        <p className="warn">Scheduling is paused by a usage limit until {new Date(snap.paused_until * 1000).toLocaleTimeString()}.{" "}
          <button className="quiet" onClick={() => api.put("/api/settings", { clear_pause: true }).then(() => live.scheduleRefresh(0))}>Resume now</button></p>
      )}
      <section>
        <h3>Merge gate</h3>
        <p>Before each fast-forward merge into <code>{s.config.git.main_branch}</code>, Workgang rebases the task branch and runs:</p>
        {s.config.gate.commands.length ? <pre className="code">{s.config.gate.commands.join("\n")}</pre> : <p className="warn">No checks configured. Every finished task merges without tests.</p>}
        {snap.scoped_gates.length > 0 && (
          <>
            <p>Plus these checks, only when a task changed files in their area:</p>
            <table className="table">
              <thead><tr><th>Area</th><th>Paths</th><th>Commands</th></tr></thead>
              <tbody>{snap.scoped_gates.map((g, i) => (
                <tr key={i}><td>{g.name || "—"}</td><td><code>{g.paths.join("  ")}</code></td><td><code>{g.commands.join(" && ")}</code></td></tr>
              ))}</tbody>
            </table>
          </>
        )}
        <p className="muted">Edit <code>{s.config_path}</code> and restart Workgang to change this.</p>
      </section>
      <section>
        <h3>Landing and review</h3>
        <dl className="kv">
          <dt>Landing</dt><dd>{snap.config.land === "pr"
            ? "Each finished task becomes a pull request; CI failures and review comments go back to its session"
            : `Fast-forward ${s.config.git.main_branch} locally`}</dd>
          <dt>Reviewer</dt><dd>{snap.config.reviewer ? `A read-only reviewer session checks ${(s.config.gate.reviewer_kinds || []).join(", ")} tasks before the gate` : "Off (gate.reviewer)"}</dd>
          <dt>Model tiers</dt><dd>{snap.config.tiers.join(" → ") || "none"}{s.config.models?.escalate ? ", one step up after a failed fix attempt" : ""}</dd>
          <dt>Agents</dt><dd>{snap.config.agents.length ? snap.config.agents.join(", ") : "Claude only"}</dd>
        </dl>
      </section>
      <Agents />
      <Devices />
      <section>
        <h3>Notifications</h3>
        <p>{snap.config.notify ? "Webhook or desktop notifications are on for new inbox items." : "No webhook or desktop notifications ([notify] in config.toml)."}</p>
        <BrowserNotify />
      </section>
      <Doctor />
      <section>
        <h3>Limits</h3>
        <dl className="kv">
          <dt>Authentication</dt><dd>{snap.config.auth_label}</dd>
          <dt>Per-task budget</dt><dd>{s.config.limits.task_budget_usd ? `$${s.config.limits.task_budget_usd}` : "None"}</dd>
          <dt>Daily budget</dt><dd>{s.config.limits.daily_budget_usd ? `$${s.config.limits.daily_budget_usd}` : "None"}</dd>
          <dt>Task timeout</dt><dd>{s.config.limits.task_timeout_min} min, or {s.config.limits.stall_timeout_min} min without activity</dd>
        </dl>
      </section>
      <section>
        <h3>Permissions you've granted</h3>
        {Object.entries(s.granted_permissions).every(([, v]) => !v.length) && <p className="muted">None beyond the defaults.</p>}
        <dl className="kv">
          {Object.entries(s.granted_permissions).filter(([, v]) => v.length).map(([k, v]) => (
            <Fragment key={k}><dt>{k}</dt><dd><code>{v.join("  ")}</code></dd></Fragment>
          ))}
        </dl>
        <p className="muted">Every grant, with its scope, expiry and uses, and a way to revoke it: <a href="#/permissions">Permissions</a>.</p>
      </section>
      <section>
        <h3>Roll back main</h3>
        <p className="muted">Each merge is tagged first, so you can return main to the state just before any task merged.</p>
        {msg && <p>{msg}</p>}
        {points.length === 0 ? <p className="empty">Nothing merged yet.</p> : (
          <table className="table">
            <thead><tr><th>Task</th><th>Merged</th><th /></tr></thead>
            <tbody>{points.map((p) => (
              <tr key={p.tag}><td><a href={`#/task/${p.task_id}`}>{p.task_id}</a> {snap.tasks.find((t) => t.id === p.task_id)?.title}</td>
                <td>{p.date}</td><td><button className="danger" onClick={() => rollback(p.task_id)}>Roll back to before this</button></td></tr>
            ))}</tbody>
          </table>
        )}
      </section>
    </div>
  );
}

function BrowserNotify() {
  const [on, setOn] = useState(browserNotifications());
  if (typeof Notification === "undefined") return <p className="muted">This browser has no notifications.</p>;
  const toggle = async () => {
    if (!on && Notification.permission !== "granted") {
      const p = await Notification.requestPermission();
      if (p !== "granted") return;
    }
    setBrowserNotifications(!on);
    setOn(!on);
  };
  return (
    <label className="check"><input type="checkbox" checked={on} onChange={toggle} />
      Notify me in this browser when something needs me and the tab isn't in front</label>
  );
}

function Agents() {
  const [report, setReport] = useState<AgentsReport | null>(null);
  const [err, setErr] = useState("");
  useEffect(() => { api.get<AgentsReport>("/api/agents").then(setReport).catch((e) => setErr(String(e.message))); }, []);
  return (
    <section className="agents">
      <h3>Agents and their capabilities</h3>
      {err && <p className="error-text">{err}</p>}
      {!report ? !err && <p className="muted">Loading…</p> : <CapabilityMatrix report={report} />}
    </section>
  );
}

function Doctor() {
  const [checks, setChecks] = useState<DoctorCheck[] | null>(null);
  const [busy, setBusy] = useState(false);
  const run = () => { setBusy(true); api.get<DoctorCheck[]>("/api/doctor").then(setChecks).finally(() => setBusy(false)); };
  return (
    <section className="doctor">
      <h3>Health check</h3>
      <p className="muted">The same checks as <code>workgang doctor</code>.</p>
      <button className="quiet" disabled={busy} onClick={run}>{busy ? "Checking…" : checks ? "Check again" : "Run checks"}</button>
      {checks && (
        <table className="table">
          <tbody>{checks.map((c) => (
            <tr key={c.name}><td className={`st-${c.status}`}>{c.status}</td><td>{c.name}</td>
              <td>{c.detail}{c.fix && c.status !== "ok" && <div className="muted">{c.fix}</div>}
                {!!c.lines?.length && <ul className="doctor-lines muted">{c.lines.map((x) => <li key={x}>{x}</li>)}</ul>}</td></tr>
          ))}</tbody>
        </table>
      )}
    </section>
  );
}
