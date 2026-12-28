import { useMemo, useState, type FormEvent } from "react";
import { api } from "../api";
import { live } from "../live";
import type { Snapshot, Status, Task } from "../types";
import { KindTag, ScopeChips, StatusMark, WhyNot, ago, money } from "../components/bits";
import { ChecksBadge } from "../components/Acceptance";
import { GateBadges, IntegrationPanel } from "../components/Gates";
import { Cost } from "../components/Cost";

const LANES: { title: string; hint: string; statuses: Status[] }[] = [
  { title: "Needs you", hint: "Questions, reviews, permissions and errors", statuses: ["needs_input", "error", "waiting_external"] },
  { title: "Working", hint: "Sessions running or merging now, and open pull requests", statuses: ["running", "merging", "pr_open"] },
  { title: "Up next", hint: "Ready to run, or waiting on dependencies", statuses: ["ready", "blocked", "draft"] },
  { title: "Finished", hint: "Most recent first", statuses: ["done", "rejected", "cancelled"] },
];

function Ticket({ t }: { t: Task }) {
  return (
    <a className={`ticket edge-${t.status}`} href={`#/task/${t.id}`}>
      <div className="ticket-top">
        <span className="ticket-id">{t.id}</span>
        <KindTag kind={t.kind} />
        <StatusMark status={t.status} />
      </div>
      <div className="ticket-title">{t.title}</div>
      <ScopeChips scope={t.effective_scope} inherited={t.scope_inherited} />
      <WhyNot reason={t.schedule_reason} />
      <div className="ticket-meta">
        {t.depends_on.length > 0 && <span>after {t.depends_on.join(", ")}</span>}
        <ChecksBadge s={t.acceptance_summary} />
        <GateBadges gates={t.gates} />
        {t.fix_attempts > 0 && <span>fix attempt {t.fix_attempts}</span>}
        {(t.model || t.tier > 0) && <span title="model">{t.effective_model || t.model}{t.tier > 0 ? " ↑" : ""}</span>}
        {t.agent && <span>agent {t.agent}</span>}
        {t.pr_number > 0 && <span>PR #{t.pr_number}</span>}
        {t.taken_over && <span className="warn">taken over</span>}
        {t.live_question && <span className="live-pill">Asking you now</span>}
        {t.handoffs > 0 && <span>{t.handoffs} handoff{t.handoffs > 1 ? "s" : ""}</span>}
        {t.cost_source && t.cost_source !== "none" && <Cost usd={t.cost_usd} label={t} compact />}
        {(t.blocked_by_rejected?.length ?? 0) > 0 && <span className="warn">depends on rejected {t.blocked_by_rejected!.join(", ")}</span>}
        <span>{ago(t.updated_at)}</span>
      </div>
    </a>
  );
}

export function Board({ snap }: { snap: Snapshot }) {
  const [creating, setCreating] = useState<"" | "goal" | "task">("");
  const lanes = useMemo(() => LANES.map((l) => {
    // a running session waiting for a live answer belongs with the things that need you
    const inLane = (t: Task) => (t.live_question ? l.title === "Needs you" : l.statuses.includes(t.status));
    let tasks = snap.tasks.filter(inLane);
    tasks = l.title === "Finished"
      ? tasks.sort((a, b) => b.updated_at - a.updated_at).slice(0, 25)
      : tasks.sort((a, b) => (b.critical_path ?? 0) - (a.critical_path ?? 0));
    return { ...l, tasks };
  }), [snap.tasks]);

  return (
    <div className="board">
      <section className="goals">
        <div className="section-head">
          <h2>Goals</h2>
          <div className="row">
            <button onClick={() => setCreating(creating === "goal" ? "" : "goal")}>New goal</button>
            <button className="quiet" onClick={() => setCreating(creating === "task" ? "" : "task")}>Add task</button>
          </div>
        </div>
        {creating === "goal" && <NewGoal onDone={() => setCreating("")} />}
        {creating === "task" && <NewTask snap={snap} onDone={() => setCreating("")} />}
        {snap.goals.length === 0 && !creating && (
          <p className="empty">
            Nothing planned yet. Create a goal and Workgang will start a planning session that proposes a task graph for you to review.
          </p>
        )}
        <ul className="goal-list">
          {snap.goals.map((g) => (
            <li key={g.id} className="goal">
              <div className="goal-line">
                <span className="goal-id">{g.id}</span>
                <span className="goal-title">{g.title}</span>
                <span className="goal-pct">{Math.round(g.progress.fraction * 100)}%</span>
              </div>
              <div className="bar" role="progressbar" aria-valuenow={Math.round(g.progress.fraction * 100)}
                   aria-valuemin={0} aria-valuemax={100} aria-label={`${g.title} progress`}>
                <span style={{ width: `${g.progress.fraction * 100}%` }} />
              </div>
              <div className="goal-counts">
                {Object.entries(g.progress.counts).map(([s, n]) => (
                  <span key={s} className={`count c-${s}`}>{n} {s.replace("_", " ")}</span>
                ))}
              </div>
            </li>
          ))}
        </ul>
      </section>

      {snap.integration && <IntegrationPanel enabled={snap.integration.enabled} failed={snap.integration.failed} queued={snap.integration.queued} />}
      {snap.running.length > 0 && <Broadcast count={snap.running.length} />}
      <div className="lanes">
        {lanes.map((l) => (
          <section key={l.title} className={`lane lane-${l.title.replace(" ", "-").toLowerCase()}`}>
            <h3>{l.title} <span className="n">{l.tasks.length}</span></h3>
            <p className="lane-hint">{l.hint}</p>
            {l.tasks.map((t) => <Ticket key={t.id} t={t} />)}
          </section>
        ))}
      </div>
      <p className="footnote">Spent today <Cost usd={snap.spend_today} label={snap.spend_today_label} /> · in total{" "}
        <Cost usd={snap.spend_total} label={snap.spend_total_label} /> · <a href="#/ledger/spending">ledger</a></p>
    </div>
  );
}

function Broadcast({ count }: { count: number }) {
  const [text, setText] = useState("");
  const [msg, setMsg] = useState("");
  const send = async (e: FormEvent) => {
    e.preventDefault();
    if (!text.trim()) return;
    try {
      const r = await api.post<{ sent: Record<string, string> }>("/api/broadcast", { text });
      setMsg(`Sent to ${Object.keys(r.sent).join(", ") || "no one"}.`);
      setText("");
    } catch (x) { setMsg(String((x as Error).message)); }
  };
  return (
    <form className="broadcast" onSubmit={send} aria-label="Message all running sessions">
      <input value={text} onChange={(e) => setText(e.target.value)}
        placeholder={`Message all ${count} running session${count > 1 ? "s" : ""}, e.g. "main changed: rebase before you finish"`} />
      <button type="submit">Send to all</button>
      {msg && <span className="muted">{msg}</span>}
    </form>
  );
}

function NewGoal({ onDone }: { onDone: () => void }) {
  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const [plan, setPlan] = useState(true);
  const [err, setErr] = useState("");
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    try {
      await api.post("/api/goals", { title, body, auto_plan: plan });
      live.scheduleRefresh(0);
      onDone();
    } catch (x) { setErr(String((x as Error).message)); }
  };
  return (
    <form className="form" onSubmit={submit}>
      <label>Goal<input value={title} onChange={(e) => setTitle(e.target.value)} required autoFocus
        placeholder="What should exist when this is done?" /></label>
      <label>Details<textarea value={body} onChange={(e) => setBody(e.target.value)} rows={5}
        placeholder="Context, constraints, what good looks like. The planner reads this." /></label>
      <label className="check"><input type="checkbox" checked={plan} onChange={(e) => setPlan(e.target.checked)} />
        Start a planning session to propose tasks</label>
      {err && <p className="error-text">{err}</p>}
      <div className="row"><button type="submit">Create goal</button><button type="button" className="quiet" onClick={onDone}>Cancel</button></div>
    </form>
  );
}

function NewTask({ snap, onDone }: { snap: Snapshot; onDone: () => void }) {
  const [planId, setPlanId] = useState(snap.plans[0]?.id ?? "");
  const [title, setTitle] = useState("");
  const [kind, setKind] = useState("build");
  const [body, setBody] = useState("");
  const [deps, setDeps] = useState<string[]>([]);
  const [scope, setScope] = useState("");
  const [model, setModel] = useState("");
  const [effort, setEffort] = useState("");
  const [agent, setAgent] = useState("");
  const planScope = snap.plans.find((p) => p.id === planId)?.scope ?? [];
  const [err, setErr] = useState("");
  if (!snap.plans.length) return <p className="empty">Create a goal first; tasks live inside a goal's plan.</p>;
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    try {
      await api.post("/api/tasks", { plan_id: planId, title, kind, body, depends_on: deps,
        scope: scope.split(/[\n,]/).map((x) => x.trim()).filter(Boolean), model, effort, agent });
      live.scheduleRefresh(0);
      onDone();
    } catch (x) { setErr(String((x as Error).message)); }
  };
  return (
    <form className="form" onSubmit={submit}>
      <div className="row wrap">
        <label>Plan<select value={planId} onChange={(e) => setPlanId(e.target.value)}>
          {snap.plans.map((p) => <option key={p.id} value={p.id}>{p.id} · {p.title}</option>)}
        </select></label>
        <label>Kind<select value={kind} onChange={(e) => setKind(e.target.value)}>
          <option value="build">Build code</option>
          <option value="grill">Grill me</option>
          <option value="review">Write a doc for review</option>
          <option value="external">Wait for external data</option>
          <option value="plan">Plan (propose tasks)</option>
        </select></label>
      </div>
      <label>Title<input value={title} onChange={(e) => setTitle(e.target.value)} required autoFocus /></label>
      <label>Description and acceptance criteria<textarea value={body} onChange={(e) => setBody(e.target.value)} rows={5} /></label>
      <label>Write scope <span className="muted">One glob per line, e.g. packages/api/**. {planScope.length
          ? `Leave empty to use the plan default (${planScope.join(", ")}).` : "Leave empty to allow changes anywhere."}</span>
        <textarea rows={2} value={scope} onChange={(e) => setScope(e.target.value)} placeholder="packages/api/**" />
      </label>
      <div className="row wrap">
        <label>Model <span className="muted">empty = default</span><input value={model} onChange={(e) => setModel(e.target.value)}
          placeholder={snap.config.tiers.join(" / ") || "model"} list="wg-tiers" /></label>
        <datalist id="wg-tiers">{snap.config.tiers.map((x) => <option key={x} value={x} />)}</datalist>
        <label>Effort<select value={effort} onChange={(e) => setEffort(e.target.value)}>
          {["", "low", "medium", "high", "xhigh", "max"].map((x) => <option key={x} value={x}>{x || "default"}</option>)}
        </select></label>
        {snap.config.agents.length > 0 && <label>Agent<select value={agent} onChange={(e) => setAgent(e.target.value)}>
          <option value="">Claude (default)</option>
          {snap.config.agents.map((x) => <option key={x} value={x}>{x}</option>)}
        </select></label>}
      </div>
      <label>Depends on<select multiple value={deps} onChange={(e) => setDeps(Array.from(e.target.selectedOptions).map((o) => o.value))}>
        {snap.tasks.filter((t) => !["rejected", "cancelled"].includes(t.status)).map((t) =>
          <option key={t.id} value={t.id}>{t.id} · {t.title}</option>)}
      </select></label>
      {err && <p className="error-text">{err}</p>}
      <div className="row"><button type="submit">Add task</button><button type="button" className="quiet" onClick={onDone}>Cancel</button></div>
    </form>
  );
}

