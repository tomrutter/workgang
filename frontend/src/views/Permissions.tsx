import { useEffect, useMemo, useState } from "react";
import { api } from "../api";
import { useLiveMessages, useTick } from "../live";
import type { Grant, GrantState, Snapshot } from "../types";
import { ago, go, TaskLink } from "../components/bits";

// The Permissions page (T32): the grants a person gave sessions (T31), what they apply to, when they
// expire, how often they were used, and a way to revoke them. Revoking bites at a session's next tool call.

const TABS = ["active", "history"] as const;
type Tab = (typeof TABS)[number];
const STATES: GrantState[] = ["active", "used", "expired", "revoked"];
const STATE_CLASS: Record<GrantState, string> = { active: "cb-passed", used: "", expired: "cb-pending", revoked: "cb-failed" };

function when(ts: number): string {
  return new Date(ts * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
}

function until(ts: number): string {
  const s = ts - Date.now() / 1000;
  if (s <= 0) return `expired ${ago(ts)}`;
  if (s < 3600) return `in ${Math.max(1, Math.round(s / 60))} min`;
  if (s < 86400) return `in ${Math.round(s / 3600)} h`;
  return `in ${Math.round(s / 86400)} d`;
}

function AppliesTo({ g }: { g: Grant }) {
  const kind = g.kind ? <span className="muted"> · {g.kind} tasks only</span> : null;
  if (g.scope === "project") return <span>Whole project{kind}</span>;
  if (g.scope === "plan") return <span>Plan {g.scope_ref}{kind}</span>;
  return <span>Task <TaskLink id={g.scope_ref} />{kind}</span>;
}

export function Permissions({ snap, tab, task }: { snap: Snapshot; tab?: string; task?: string }) {
  const current: Tab = (TABS as readonly string[]).includes(tab || "") ? (tab as Tab) : "active";
  const taskFilter = task ? decodeURIComponent(task) : "";
  const [rows, setRows] = useState<Grant[] | null>(null);
  const [err, setErr] = useState("");
  const [msg, setMsg] = useState("");
  const [scope, setScope] = useState("");
  const [state, setState] = useState("");
  const [text, setText] = useState("");
  useTick();

  const load = () => {
    const q = new URLSearchParams();
    if (current === "history") q.set("all", "1");
    if (taskFilter) q.set("task", taskFilter);
    const qs = q.toString();
    api.get<Grant[]>(`/api/grants${qs ? `?${qs}` : ""}`)
      .then((r) => { setRows(r); setErr(""); })
      .catch((e) => setErr(String((e as Error).message)));
  };
  useEffect(() => { setRows(null); load(); }, [current, taskFilter]);
  useLiveMessages((m) => { if (["grant", "grant_used", "grant_revoked"].includes(m.type)) load(); }, [current, taskFilter]);

  const shown = useMemo(() => {
    const needle = text.trim().toLowerCase();
    return (rows || []).filter((g) =>
      (!scope || g.scope === scope)
      && (current !== "history" || !state || g.state === state)
      && (!needle || [g.pattern, g.action, g.cwd, g.granted_by, g.task_id, g.scope_ref, g.kind, g.note, `#${g.id}`]
        .some((x) => x.toLowerCase().includes(needle))));
  }, [rows, scope, state, text, current]);

  const setTask = (id: string) => go(`permissions/${current}${id ? `/${encodeURIComponent(id)}` : ""}`);

  const revoke = async (g: Grant) => {
    const what = g.once ? `the one-time grant for ${g.action || g.pattern}` : `${g.pattern}`;
    if (!confirm(`Revoke grant #${g.id}: ${what}?\n\nRunning sessions lose it at their next tool call and will have to ask again.`)) return;
    try {
      await api.post(`/api/grants/${g.id}/revoke`, { reason: "revoked on the Permissions page" });
      setMsg(`Revoked grant #${g.id}.`);
      load();
    } catch (e) { setMsg(String((e as Error).message)); }
  };

  return (
    <div className="permissions">
      <h2>Permissions</h2>
      <p className="muted">Commands and edits you allowed beyond each kind's defaults, from the inbox's "Allow once" and "Always allow".
        A revoked or expired grant stops matching at a session's next tool call.</p>
      <nav className="tabs" role="tablist">
        {TABS.map((x) => (
          <a key={x} role="tab" aria-selected={current === x} className={current === x ? "on" : ""}
             href={`#/permissions/${x}${taskFilter ? `/${encodeURIComponent(taskFilter)}` : ""}`}>
            {x === "active" ? "Active grants" : "History"}
          </a>
        ))}
      </nav>
      <div className="row wrap grant-filters">
        <label>Task
          <select value={taskFilter} onChange={(e) => setTask(e.target.value)}>
            <option value="">Any task</option>
            {snap.tasks.map((t) => <option key={t.id} value={t.id}>{t.id} {t.title}</option>)}
          </select>
        </label>
        <label>Applies to
          <select value={scope} onChange={(e) => setScope(e.target.value)}>
            <option value="">Any scope</option>
            <option value="project">Project</option>
            <option value="plan">Plan</option>
            <option value="task">Task</option>
          </select>
        </label>
        {current === "history" && (
          <label>State
            <select value={state} onChange={(e) => setState(e.target.value)}>
              <option value="">Any state</option>
              {STATES.map((s) => <option key={s} value={s}>{s}</option>)}
            </select>
          </label>
        )}
        <label className="grant-search">Search
          <input type="search" value={text} placeholder="Pattern, person, task…" onChange={(e) => setText(e.target.value)} />
        </label>
      </div>
      {taskFilter && <p className="muted small">Showing grants that apply to {taskFilter}: its own, its plan's and the project's.</p>}
      {msg && <p role="status">{msg}</p>}
      {err && <p className="error-text">{err}</p>}
      {!rows && !err && <p className="muted">Loading…</p>}
      {rows && shown.length === 0 && (
        <p className="empty">{rows.length ? "No grants match these filters."
          : current === "active" ? "No active grants. Sessions can only do what their kind allows by default." : "No grants yet."}</p>
      )}
      {shown.length > 0 && (
        <div className="table-wrap">
          <table className="table grants">
            <thead><tr>
              <th className="num">#</th><th>Allows</th><th>Applies to</th><th>Granted</th><th>Expires</th>
              <th className="num">Uses</th><th>State</th><th />
            </tr></thead>
            <tbody>{shown.map((g) => (
              <tr key={g.id} className={g.state === "active" ? "" : "grant-inactive"}>
                <td className="num">{g.id}</td>
                <td>
                  <code>{g.once ? (g.action || g.pattern) : g.pattern}</code>
                  {g.once && <div className="muted small">one use{g.cwd ? <>, in <code>{g.cwd}</code></> : null}</div>}
                  {g.note && <div className="muted small">{g.note}</div>}
                </td>
                <td><AppliesTo g={g} /></td>
                <td>
                  <span title={when(g.created_at)}>{g.granted_by || "you"}, {ago(g.created_at)}</span>
                  {g.task_id && <div className="muted small">asked by <TaskLink id={g.task_id} />{g.inbox_id ? ` (inbox #${g.inbox_id})` : ""}</div>}
                </td>
                <td>{g.expires_at ? <span title={when(g.expires_at)}>{until(g.expires_at)}</span>
                  : <span className="muted">{g.once ? "after one use" : "never"}</span>}</td>
                <td className="num">
                  {g.uses}
                  {g.used_at && <div className="muted small" title={when(g.used_at)}>last {ago(g.used_at)}</div>}
                </td>
                <td>
                  <span className={`checks-badge ${STATE_CLASS[g.state]}`}>{g.state}</span>
                  {g.revoked_at && <div className="muted small" title={when(g.revoked_at)}>by {g.revoked_by || "?"}, {ago(g.revoked_at)}</div>}
                </td>
                <td>{g.state === "active" && <button className="danger" onClick={() => revoke(g)}>Revoke</button>}</td>
              </tr>
            ))}</tbody>
          </table>
        </div>
      )}
      <p className="muted small">Also from the command line: <code>workgang grants [--all] [--task T3]</code> and <code>workgang grants revoke 12</code>.</p>
    </div>
  );
}
