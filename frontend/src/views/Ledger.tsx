import { useEffect, useMemo, useState } from "react";
import { api } from "../api";
import { live, useLiveMessages } from "../live";
import { ago, money } from "../components/bits";

interface CapStatus {
  mode: string; max_tasks: number; max_usd: number; used_tasks: number; used_usd: number; since: number;
  reached: string | null;
}
export interface Run {
  id: number; task_id: string; session_id: string | null; mode: string; kind: string; started_at: number;
  ended_at: number | null; cost_usd: number; turns: number; context_tokens: number; budget_usd: number | null;
  result: string; handoff: number;
}
interface Summary {
  total_usd: number; today_usd: number; sessions: number; runs: number;
  by_day: { day: string; cost_usd: number }[];
  by_mode: { mode: string; cost_usd: number }[];
  by_area: { area: string; cost_usd: number; tasks: number; lines: number; commits: number }[];
  by_task: { id: string; title: string; status: string; cost_usd: number }[];
  recent_runs: Run[];
  caps: Record<string, CapStatus>;
  session_budget_usd: number; task_budget_usd: number; daily_budget_usd: number;
}
interface CommitRow {
  sha: string; task_id: string | null; kind: string; subject: string; author: string; authored_at: number;
  landed_at: number; files: { path: string; added: number; deleted: number }[]; added: number; deleted: number;
  areas: Record<string, number>;
}
type Entry =
  | ({ type: "merge"; kind: string; task_id: string; title: string; cost_usd: number; landed_at: number;
       commits: CommitRow[]; added: number; deleted: number; areas: Record<string, number>; files: number })
  | ({ type: "workgang" } & CommitRow);

const TABS = ["spending", "sessions", "commits"] as const;
type Tab = (typeof TABS)[number];

export function Ledger({ tab }: { tab?: string }) {
  const current: Tab = (TABS as readonly string[]).includes(tab || "") ? (tab as Tab) : "spending";
  const [sum, setSum] = useState<Summary | null>(null);
  const [err, setErr] = useState("");
  const load = () => api.get<Summary>("/api/ledger/costs").then(setSum).catch((e) => setErr(String(e.message)));
  useEffect(() => { load(); }, []);
  useLiveMessages((m) => { if (["run", "ledger", "caps_reset", "settings"].includes(m.type)) load(); });

  return (
    <div className="ledger">
      <h2>Ledger</h2>
      <nav className="tabs" role="tablist">
        {TABS.map((x) => (
          <a key={x} role="tab" aria-selected={current === x} className={current === x ? "on" : ""}
             href={`#/ledger/${x}`}>{x === "spending" ? "Spending and caps" : x === "sessions" ? "Sessions" : "Commits"}</a>
        ))}
      </nav>
      {err && <p className="error-text">{err}</p>}
      {!sum && !err && <p className="muted">Loading…</p>}
      {sum && current === "spending" && <Spending sum={sum} reload={load} />}
      {sum && current === "sessions" && <RunsTable runs={sum.recent_runs} />}
      {current === "commits" && <Commits />}
    </div>
  );
}

// ---- spending & caps ---------------------------------------------------------------------------

function Meter({ used, max, label, fmt }: { used: number; max: number; label: string; fmt: (n: number) => string }) {
  const frac = max ? Math.min(1, used / max) : 0;
  return (
    <div className="meter">
      <div className="meter-head"><span>{label}</span><span className="meter-val">{fmt(used)}{max ? ` of ${fmt(max)}` : ""}</span></div>
      {max > 0 ? (
        <div className={`meter-bar ${frac >= 1 ? "full" : frac > 0.8 ? "hot" : ""}`} role="progressbar"
             aria-valuenow={Math.round(frac * 100)} aria-valuemin={0} aria-valuemax={100} aria-label={label}>
          <span style={{ width: `${frac * 100}%` }} />
        </div>
      ) : <div className="meter-none">No cap</div>}
    </div>
  );
}

function CapCard({ st, reload }: { st: CapStatus; reload: () => void }) {
  const [tasks, setTasks] = useState(String(st.max_tasks || ""));
  const [usd, setUsd] = useState(st.max_usd ? String(st.max_usd) : "");
  const [saved, setSaved] = useState("");
  useEffect(() => { setTasks(String(st.max_tasks || "")); setUsd(st.max_usd ? String(st.max_usd) : ""); }, [st.max_tasks, st.max_usd]);
  const save = async () => {
    await api.put("/api/caps", { mode: st.mode, max_tasks: Number(tasks || 0), max_usd: Number(usd || 0) });
    setSaved("Caps saved"); reload(); live.scheduleRefresh(0);
  };
  const reset = async () => {
    await api.post("/api/caps/reset", { mode: st.mode });
    setSaved("Counters reset"); reload(); live.scheduleRefresh(0);
  };
  return (
    <section className={`capcard ${st.reached ? "reached" : ""}`}>
      <header>
        <h3>{st.mode === "attended" ? "Attended" : "Unattended"}</h3>
        <span className="muted">{st.since ? `Counting since ${new Date(st.since * 1000).toLocaleString()}` : "Counting since the start"}</span>
      </header>
      {st.reached && <p className="cap-reached" role="status"><span aria-hidden>■</span> {st.reached}. New work in this mode waits until you reset or raise the cap.</p>}
      <Meter label="Tasks run" used={st.used_tasks} max={st.max_tasks} fmt={(n) => String(Math.round(n))} />
      <Meter label="Spent" used={st.used_usd} max={st.max_usd} fmt={money} />
      <div className="row wrap cap-edit">
        <label>Max tasks<input type="number" min={0} step={1} value={tasks} placeholder="No cap" onChange={(e) => setTasks(e.target.value)} /></label>
        <label>Max spend ($)<input type="number" min={0} step={0.5} value={usd} placeholder="No cap" onChange={(e) => setUsd(e.target.value)} /></label>
        <button onClick={save}>Save caps</button>
        <button className="quiet" onClick={reset}>Reset counters</button>
      </div>
      {saved && <p className="muted">{saved}.</p>}
    </section>
  );
}

function SessionCap({ value, reload }: { value: number; reload: () => void }) {
  const [v, setV] = useState(value ? String(value) : "");
  useEffect(() => setV(value ? String(value) : ""), [value]);
  return (
    <div className="row wrap session-cap">
      <label>Cap per session run ($)<input type="number" min={0} step={0.25} value={v} placeholder="No cap"
        onChange={(e) => setV(e.target.value)} /></label>
      <button className="quiet" onClick={() => api.put("/api/caps", { session_budget_usd: Number(v || 0) }).then(reload)}>Save</button>
      <span className="muted">A session that reaches this is stopped and lands in your inbox. Retrying resumes it with a fresh allowance.</span>
    </div>
  );
}

function DayColumns({ days }: { days: { day: string; cost_usd: number }[] }) {
  const max = Math.max(0.01, ...days.map((d) => d.cost_usd));
  const peak = days.reduce((a, b) => (b.cost_usd > a.cost_usd ? b : a), days[0]);
  const [hover, setHover] = useState<number | null>(null);
  return (
    <figure className="daycols" aria-label="Spend per day, last 14 days">
      <div className="daycols-plot">
        <div className="gridline" style={{ bottom: "100%" }}><span>{money(max)}</span></div>
        <div className="gridline" style={{ bottom: "50%" }}><span>{money(max / 2)}</span></div>
        {days.map((d, i) => (
          <div key={d.day} className="daycol" onMouseEnter={() => setHover(i)} onMouseLeave={() => setHover(null)}
               onFocus={() => setHover(i)} onBlur={() => setHover(null)} tabIndex={0}
               aria-label={`${d.day}: ${money(d.cost_usd)}`}>
            <span className="daycol-bar" style={{ height: `${(d.cost_usd / max) * 100}%` }} />
            {hover === i && <span className="tip">{new Date(d.day).toLocaleDateString([], { weekday: "short", day: "numeric", month: "short" })}<b>{money(d.cost_usd)}</b></span>}
            {d === peak && d.cost_usd > 0 && hover === null && <span className="peak">{money(d.cost_usd)}</span>}
          </div>
        ))}
      </div>
      <div className="daycols-axis">
        {days.map((d, i) => <span key={d.day}>{(days.length - 1 - i) % 2 === 0 ? new Date(d.day).getDate() : ""}</span>)}
      </div>
    </figure>
  );
}

function AreaTable({ rows }: { rows: Summary["by_area"] }) {
  const max = Math.max(0.0001, ...rows.map((r) => r.cost_usd));
  if (!rows.length) return <p className="empty">Nothing spent or merged yet.</p>;
  return (
    <table className="table areas">
      <thead><tr><th>Area</th><th className="bar-col">Cost</th><th className="num">Tasks</th><th className="num">Commits</th><th className="num">Lines</th></tr></thead>
      <tbody>
        {rows.map((r) => (
          <tr key={r.area}>
            <td><code>{r.area}</code></td>
            <td className="bar-col"><div className="hbar-cell"><span className="hbar" style={{ width: `${(r.cost_usd / max) * 80}%` }} /><span className="hbar-val">{money(r.cost_usd)}</span></div></td>
            <td className="num">{r.tasks}</td><td className="num">{r.commits}</td><td className="num">{r.lines.toLocaleString()}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function Spending({ sum, reload }: { sum: Summary; reload: () => void }) {
  return (
    <div className="spending">
      <div className="caps">
        <CapCard st={sum.caps.attended} reload={reload} />
        <CapCard st={sum.caps.unattended} reload={reload} />
      </div>
      <SessionCap value={sum.session_budget_usd} reload={reload} />
      <p className="muted small">
        Each run gets the tightest of: the session cap, what's left of the task cap
        ({sum.task_budget_usd ? money(sum.task_budget_usd) : "none"}), what's left of the current mode's cap, and what's
        left of the daily cap ({sum.daily_budget_usd ? money(sum.daily_budget_usd) : "none"}). Task and daily caps are set in config.toml.
      </p>

      <div className="stats">
        <div><span>Today</span><b>{money(sum.today_usd)}</b></div>
        <div><span>All time</span><b>{money(sum.total_usd)}</b></div>
        <div><span>Sessions</span><b>{sum.sessions}</b></div>
        <div><span>Runs</span><b>{sum.runs}</b></div>
      </div>

      <section>
        <h3>Spend per day</h3>
        <DayColumns days={sum.by_day} />
      </section>
      <section>
        <h3>By area</h3>
        <p className="muted small">A task's cost is split across the areas it changed, by lines. Work not merged yet counts against its write scope.</p>
        <AreaTable rows={sum.by_area} />
      </section>
      <div className="two-col">
        <section>
          <h3>Most expensive tasks</h3>
          {sum.by_task.length === 0 ? <p className="empty">No spend yet.</p> : (
            <table className="table">
              <tbody>{sum.by_task.map((t) => (
                <tr key={t.id}><td><a href={`#/task/${t.id}`}>{t.id}</a> {t.title}</td><td className="muted">{t.status.replace("_", " ")}</td><td className="num">{money(t.cost_usd)}</td></tr>
              ))}</tbody>
            </table>
          )}
        </section>
        <section>
          <h3>By mode</h3>
          <table className="table">
            <tbody>{sum.by_mode.map((m) => <tr key={m.mode}><td>{m.mode}</td><td className="num">{money(m.cost_usd)}</td></tr>)}</tbody>
          </table>
        </section>
      </div>
    </div>
  );
}

// ---- sessions --------------------------------------------------------------------------------

const RESULT_LABEL: Record<string, string> = {
  completed: "Completed", question: "Asked you", review: "Review requested", permission: "Needed permission",
  blocked: "Blocked", budget: "Hit spending cap", rate_limited: "Usage limit", error: "Error", crashed: "Crashed",
  cancelled: "Cancelled", no_signal: "Ended silently", running: "Running", handoff: "Handoff summary",
};

export function RunsTable({ runs, hideTask = false }: { runs: Run[]; hideTask?: boolean }) {
  if (!runs.length) return <p className="empty">No sessions have run yet.</p>;
  const k = (n: number) => (n >= 1000 ? `${Math.round(n / 1000)}k` : n ? String(n) : "");
  return (
    <div className="table-wrap">
      <table className="table runs">
        <thead><tr>
          <th>Started</th>{!hideTask && <th>Task</th>}<th>Session</th><th>Mode</th><th>Result</th>
          <th className="num">Turns</th><th className="num">Context</th><th className="num">Cap</th><th className="num">Cost</th>
        </tr></thead>
        <tbody>{runs.map((r) => (
          <tr key={r.id}>
            <td title={new Date(r.started_at * 1000).toLocaleString()}>{ago(r.started_at)}</td>
            {!hideTask && <td><a href={`#/task/${r.task_id}`}>{r.task_id}</a></td>}
            <td><code title={r.session_id || ""}>{r.session_id ? r.session_id.slice(0, 8) : "—"}</code>{r.handoff ? <span className="muted"> handoff</span> : null}</td>
            <td>{r.mode}</td>
            <td className={`res res-${r.result}`}>{RESULT_LABEL[r.result] || r.result}</td>
            <td className="num">{r.turns || ""}</td>
            <td className="num">{k(r.context_tokens)}</td>
            <td className="num">{r.budget_usd != null ? money(r.budget_usd) : ""}</td>
            <td className="num">{money(r.cost_usd || 0)}</td>
          </tr>
        ))}</tbody>
      </table>
    </div>
  );
}

// ---- commits ---------------------------------------------------------------------------------

function AreaChips({ areas }: { areas: Record<string, number> }) {
  const entries = Object.entries(areas).sort((a, b) => b[1] - a[1]);
  return <span className="area-chips">{entries.map(([a, n]) => <code key={a} className="scope-chip" title={`${n} lines`}>{a}</code>)}</span>;
}

function Commits() {
  const [entries, setEntries] = useState<Entry[] | null>(null);
  const [showWorkgang, setShowWorkgang] = useState(false);
  const [open, setOpen] = useState<Record<string, boolean>>({});
  const load = () => api.get<Entry[]>("/api/ledger/commits").then(setEntries);
  useEffect(() => { load(); }, []);
  useLiveMessages((m) => { if (m.type === "ledger" || m.type === "rollback") load(); });
  const shown = useMemo(() => (entries || []).filter((e) => showWorkgang || e.type === "merge"), [entries, showWorkgang]);
  if (!entries) return <p className="muted">Loading…</p>;
  return (
    <div className="commits">
      <label className="check"><input type="checkbox" checked={showWorkgang} onChange={(e) => setShowWorkgang(e.target.checked)} />
        Show Workgang's own commits (specs, decisions)</label>
      {shown.length === 0 && <p className="empty">Nothing has landed on main yet. Each merged task appears here with its commits, areas and cost.</p>}
      <ol className="ledger-list">
        {shown.map((e) => e.type === "merge" ? (
          <li key={`m-${e.task_id}-${e.landed_at}`} className={`lentry ${e.kind === "rolled_back" ? "rolled" : ""}`}>
            <div className="lentry-head">
              <time title={new Date(e.landed_at * 1000).toLocaleString()}>{ago(e.landed_at)}</time>
              <a href={`#/task/${e.task_id}`} className="tid">{e.task_id}</a>
              <span className="lentry-title">{e.title}</span>
              {e.kind === "rolled_back" && <span className="warn">rolled back</span>}
              <span className="lentry-cost">{money(e.cost_usd)}</span>
            </div>
            <div className="lentry-meta">
              <AreaChips areas={e.areas} />
              <span className="diffstat"><span className="add">+{e.added}</span> <span className="del">−{e.deleted}</span></span>
              <span className="muted">{e.files} file{e.files === 1 ? "" : "s"}</span>
              <button className="link" onClick={() => setOpen((o) => ({ ...o, [e.task_id + e.landed_at]: !o[e.task_id + e.landed_at] }))}>
                {e.commits.length} commit{e.commits.length === 1 ? "" : "s"}
              </button>
            </div>
            {open[e.task_id + e.landed_at] && (
              <ul className="clist">{e.commits.map((c) => (
                <li key={c.sha}><code>{c.sha.slice(0, 8)}</code> {c.subject} <span className="muted">{c.author}</span>
                  <span className="diffstat"><span className="add">+{c.added}</span> <span className="del">−{c.deleted}</span></span></li>
              ))}</ul>
            )}
          </li>
        ) : (
          <li key={e.sha} className="lentry workgang">
            <div className="lentry-head">
              <time>{ago(e.landed_at)}</time><code>{e.sha.slice(0, 8)}</code>
              <span className="lentry-title muted">{e.subject}</span>
            </div>
          </li>
        ))}
      </ol>
    </div>
  );
}
