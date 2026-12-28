import { useCallback, useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { api, taskAction } from "../api";
import { live, useLiveMessages } from "../live";
import type { Capabilities, Comment, Task, TaskDetail, TaskEvent, TimelineEvent } from "../types";
import { DesktopOnly, KindTag, ScopeChips, StatusMark, TaskLink, WhyNot, ago, go, money, useNarrow } from "../components/bits";
import { Markdown } from "../components/Markdown";
import { AcceptancePanel } from "../components/Acceptance";
import { GatesPanel } from "../components/Gates";
import { Terminal } from "../components/Terminal";
import { CapabilityStrip, agentLabel, missingWhy } from "../components/Capabilities";
import { SecurityChip, SecurityPanel } from "../components/Security";
import { Item } from "./Inbox";
import { RunsTable } from "./Ledger";
import { Cost } from "../components/Cost";

const TABS = ["activity", "timeline", "review", "spec", "diff", "cost", "security", "terminal"] as const;
type Tab = (typeof TABS)[number];
const TAB_LABEL: Record<Tab, string> = { activity: "Activity", timeline: "Timeline", review: "Review doc", spec: "Spec & outcome", diff: "Changes",
  cost: "Sessions & commits", security: "Security", terminal: "Take over" };

export function TaskView({ id, tab }: { id: string; tab?: string }) {
  const [d, setD] = useState<TaskDetail | null>(null);
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);
  const [termEnded, setTermEnded] = useState(false);
  const [plainShell, setPlainShell] = useState(false);
  const narrow = useNarrow();     // terminal take-over is desktop-only (T103)
  const current: Tab = (TABS as readonly string[]).includes(tab || "") ? (tab as Tab) : "activity";

  const load = useCallback(() => {
    api.get<TaskDetail>(`/api/tasks/${id}`).then((x) => { setD(x); setErr(""); }).catch((e) => setErr(String(e.message)));
  }, [id]);
  useEffect(() => { load(); setTermEnded(false); setPlainShell(false); }, [load]);
  useLiveMessages((m) => {
    if (m.task_id !== id) return;
    if (["task", "inbox", "status", "comment", "takeover", "proposal", "note", "mail_queued", "evidence", "waiver"].includes(m.type)) load();
    else if (d) setD({ ...d, events: [...d.events, { id: Date.now(), type: m.type, data: m.data, ts: m.ts }] });
  }, [id, d]);

  if (err) return <p className="error-text">{err}</p>;
  if (!d) return <p className="muted">Loading…</p>;
  const t = d.task;
  const openItems = d.inbox.filter((i) => i.open);
  const review = [...d.inbox].reverse().find((i) => i.type === "review");
  const act = async (action: string, text = "") => {
    setBusy(true);
    try { await taskAction(id, action, text); load(); live.scheduleRefresh(0); }
    catch (e) { setErr(String((e as Error).message)); }
    finally { setBusy(false); }
  };
  const endTakeover = async (action: string) => {
    await api.post(`/api/tasks/${id}/takeover_end`, { action });
    go(`task/${id}`);
    load();
  };
  const tabs = TABS.filter((x) => (x !== "review" || review) && (x !== "terminal" || !narrow));
  const caps = d.capabilities;
  const noTakeover = missingWhy(caps, "takeover", t.agent);

  return (
    <div className="taskview">
      <header className="task-head">
        <div className="task-title-row">
          <span className="task-id">{t.id}</span>
          <h2>{t.title}</h2>
        </div>
        <div className="task-meta">
          <StatusMark status={t.status} /> <KindTag kind={t.kind} />
          {t.depends_on.length > 0 && <span>after {t.depends_on.map((x) => <TaskLink key={x} id={x} />)}</span>}
          <Cost usd={t.cost_usd} label={t} />
          {t.session_id && <span className="muted">session {t.session_id.slice(0, 8)}</span>}
          {d.worktree && <span className="muted" title={d.worktree}>worktree kept</span>}
          <SecurityChip sec={d.security} taskId={id} />
          {t.pr_url && <a href={t.pr_url} target="_blank" rel="noreferrer">Pull request #{t.pr_number}</a>}
          <WhyNot reason={d.schedule_reason ?? t.schedule_reason} />
          <ContextMeter tokens={t.context_tokens} limit={live.snapshot?.handoff_context_tokens ?? 0} handoffs={t.handoffs} />
        </div>
        <div className="row wrap actions">
          {t.status === "error" && <button disabled={busy} onClick={() => act("retry")}>Retry</button>}
          {["error", "needs_input", "ready"].includes(t.status) && t.session_id &&
            <button className="quiet" disabled={busy} onClick={() => act("restart")}>Restart with a fresh session</button>}
          {!narrow && !["done", "rejected", "cancelled"].includes(t.status) &&
            <button className="quiet" disabled={busy || !!noTakeover} title={noTakeover || undefined}
              onClick={() => go(`task/${id}/terminal`)}>Take over</button>}
          {["rejected", "cancelled"].includes(t.status) && <button className="quiet" disabled={busy} onClick={() => act("reopen")}>Reopen</button>}
          {!["done", "rejected", "cancelled"].includes(t.status) &&
            <button className="danger" disabled={busy} onClick={() => confirm(`Reject ${t.id}? Its worktree will be deleted.`) && act("reject")}>Reject</button>}
        </div>
        <ModelEditor t={t} onSaved={load} caps={caps} />
        <CapabilityStrip caps={caps} agent={t.agent} />
        <ScopeEditor id={t.id} own={t.scope} effective={t.effective_scope ?? []} inherited={!!t.scope_inherited}
          planId={t.plan_id} onSaved={load} />
        {t.error && t.status === "error" && <pre className="code error-log">{t.error.slice(-3000)}</pre>}
      </header>

      {openItems.map((it) => <Item key={it.id} it={it} onDone={load} />)}

      <GatesPanel taskId={id} gates={d.gates} />

      {d.acceptance && <AcceptancePanel taskId={id} report={d.acceptance} onChanged={() => { load(); live.scheduleRefresh(0); }} />}

      <nav className="tabs" role="tablist">
        {tabs.map((x) => (
          <a key={x} role="tab" aria-selected={current === x}
             className={[current === x ? "on" : "", x === "terminal" && noTakeover ? "muted" : ""].join(" ").trim()}
             title={x === "terminal" ? noTakeover || undefined : undefined}
             href={`#/task/${id}${x === "activity" ? "" : `/${x}`}`}>{TAB_LABEL[x]}</a>
        ))}
      </nav>

      {current === "activity" && <Activity events={d.events} taskId={id} running={t.status === "running"} queued={d.queued_mail}
        canMessage={["needs_input", "error", "ready", "running"].includes(t.status)} onSend={(text) => act("message", text)}
        liveNote={missingWhy(caps, "live_messages", t.agent)} />}
      {current === "timeline" && <Timeline id={id} status={t.status} />}
      {current === "review" && review && <ReviewDoc taskId={id} path={review.payload.path} comments={d.comments} reload={load} open={review.open} />}
      {current === "spec" && (
        <div className="spec">
          <Markdown text={t.body || "_No description._"} />
          {t.outcome && <><h3>Outcome</h3><Markdown text={t.outcome} /></>}
          {d.drafts.length > 0 && <p className="muted">Proposed tasks awaiting approval: {d.drafts.map((x) => <TaskLink key={x} id={x} />)}</p>}
          {d.grants.length > 0 && <p className="muted">Extra permissions for this task: {d.grants.join(", ")} (<a href={`#/permissions/active/${t.id}`}>manage</a>)</p>}
          {d.notes.length > 0 && <><h3>Notes this task shared</h3><ul className="notes-list">
            {d.notes.map((n) => <li key={n.id}><span className="note-kind">{n.kind}</span>{n.text}</li>)}</ul></>}
        </div>
      )}
      {current === "diff" && <Diff id={id} />}
      {current === "security" && <SecurityPanel sec={d.security} taskId={id} />}
      {current === "cost" && (
        <div className="taskcost">
          <h3>Sessions <span className="muted"><Cost usd={t.cost_usd} label={t} /> in total</span></h3>
          {t.cost_source === "local" && <p className="muted small">Local sessions record $0, so dollar caps don't apply. That isn't evidence the compute was free.</p>}
          {(t.unavailable_runs || 0) > 0 && <p className="muted small">{t.unavailable_runs} session run{t.unavailable_runs === 1 ? "" : "s"} reported no
            cost Workgang could estimate. The total leaves {t.unavailable_runs === 1 ? "it" : "them"} out rather than counting $0; dollar caps charge each at its allowance.</p>}
          <RunsTable runs={d.runs} hideTask />
          <h3>Commits on main</h3>
          {d.commits.length === 0 ? <p className="empty">Nothing from this task has landed on main yet.</p> : (
            <ul className="clist">{d.commits.map((c: any) => (
              <li key={c.sha}><code>{c.sha.slice(0, 8)}</code> {c.subject}{" "}
                <span className="diffstat"><span className="add">+{c.added}</span> <span className="del">−{c.deleted}</span></span>
                {c.kind !== "task" && <span className="muted"> ({c.kind.replace("_", " ")})</span>}</li>
            ))}</ul>
          )}
        </div>
      )}
      {current === "terminal" && narrow && (
        <DesktopOnly what="Taking over a session in a terminal">
          <a href={`#/task/${id}`}>Back to {id}</a>
        </DesktopOnly>
      )}
      {current === "terminal" && !narrow && noTakeover && !plainShell && (
        <div className="cap-note">
          <p className="warn">Take over isn't available: {agentLabel(t.agent)} lacks the <code>takeover</code> capability, so its
            session can't be resumed in a terminal.</p>
          {!["done", "rejected", "cancelled"].includes(t.status) && <>
            <p className="muted">You can still open a plain shell in the task's worktree. This pauses the task the same way take-over does.</p>
            <button className="quiet" onClick={() => setPlainShell(true)}>Open a shell in the worktree</button>
          </>}
        </div>
      )}
      {current === "terminal" && !narrow && (!noTakeover || plainShell) && (
        <div>
          <Terminal taskId={id} onExit={() => setTermEnded(true)} />
          <div className="row wrap takeover-end">
            <span className="muted">{termEnded ? "Session ended." : "Automation is paused while you're in here."} When you're finished:</span>
            <button onClick={() => endTakeover("resume")}>Hand back to {t.agent ? t.agent : "the agent"}</button>
            <button className="quiet" onClick={() => endTakeover("done")}>Mark done and merge</button>
            <button className="danger" onClick={() => endTakeover("error")}>Mark as error</button>
          </div>
        </div>
      )}
    </div>
  );
}

function ModelEditor({ t, onSaved, caps }: { t: Task; onSaved: () => void; caps?: Capabilities | null }) {
  const snap = live.snapshot;
  const [editing, setEditing] = useState(false);
  const [model, setModel] = useState(t.model);
  const [effort, setEffort] = useState(t.effort);
  const [agent, setAgent] = useState(t.agent);
  const [err, setErr] = useState("");
  const save = async () => {
    try {
      await api.patch(`/api/tasks/${t.id}`, { model: model.trim(), effort, agent });
      setEditing(false); setErr(""); onSaved();
    } catch (e) { setErr(String((e as Error).message)); }
  };
  // the current agent's limits; a different agent picked here is checked by the server on save
  const sameAgent = agent === t.agent;
  const noModel = sameAgent ? missingWhy(caps, "model_selection", t.agent) : "";
  const noEffort = sameAgent ? missingWhy(caps, "efforts", t.agent) : "";
  const efforts = sameAgent && caps?.efforts.length ? caps.efforts : ["low", "medium", "high", "xhigh", "max"];
  if (editing) {
    return (
      <div className="model-edit">
        <label title={noModel || undefined}>Model<input value={model} onChange={(e) => setModel(e.target.value)} list="wg-tiers-task"
          placeholder="default" disabled={!!noModel && !model} /></label>
        <datalist id="wg-tiers-task">{(snap?.config.tiers ?? []).map((x) => <option key={x} value={x} />)}</datalist>
        <label title={noEffort || undefined}>Effort<select value={effort} onChange={(e) => setEffort(e.target.value)} disabled={!!noEffort && !effort}>
          {["", ...efforts].map((x) => <option key={x} value={x}>{x || "default"}</option>)}
        </select></label>
        {(snap?.config.agents.length ?? 0) > 0 && <label>Agent<select value={agent} onChange={(e) => setAgent(e.target.value)}>
          <option value="">{snap?.config.runner || "Claude"} (default)</option>
          {snap!.config.agents.map((x) => <option key={x} value={x}>{x}</option>)}
        </select></label>}
        <button onClick={save}>Save</button><button className="quiet" onClick={() => setEditing(false)}>Cancel</button>
        {err && <span className="error-text">{err}</span>}
      </div>
    );
  }
  return (
    <div className="model-line">
      <span className="muted">Runs on</span>
      <span className="chip">{t.agent ? `agent ${t.agent}` : "Claude"}</span>
      <span className="chip">{t.effective_model || "default model"}{t.effective_effort ? ` · ${t.effective_effort} effort` : ""}</span>
      {t.tier > 0 && <span className="warn" title="Moved up a model tier after a failed fix attempt">escalated {t.tier} tier{t.tier > 1 ? "s" : ""}</span>}
      <button className="link" onClick={() => { setModel(t.model); setEffort(t.effort); setAgent(t.agent); setEditing(true); }}>Change</button>
    </div>
  );
}

function ScopeEditor({ id, own, effective, inherited, planId, onSaved }: {
  id: string; own: string[]; effective: string[]; inherited: boolean; planId: string; onSaved: () => void;
}) {
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState("");
  const [err, setErr] = useState("");
  const save = async () => {
    try {
      await api.patch(`/api/tasks/${id}`, { scope: text.split(/[\n,]/).map((x) => x.trim()).filter(Boolean) });
      setEditing(false); setErr(""); onSaved(); live.scheduleRefresh(0);
    } catch (e) { setErr(String((e as Error).message)); }
  };
  if (editing) {
    return (
      <div className="scope-edit">
        <label>Write scope, one glob per line. Leave empty to {inherited || !own.length ? "use the plan default" : "allow changes anywhere (or the plan default)"}.
          <textarea rows={3} value={text} onChange={(e) => setText(e.target.value)} autoFocus placeholder="packages/api/**" />
        </label>
        {err && <p className="error-text">{err}</p>}
        <div className="row"><button onClick={save}>Save scope</button><button className="quiet" onClick={() => setEditing(false)}>Cancel</button></div>
      </div>
    );
  }
  return (
    <div className="scope-line">
      <span className="muted">Writes to</span>
      {effective.length ? <ScopeChips scope={effective} inherited={inherited} max={6} /> : <span>anywhere in the repo</span>}
      {inherited && <span className="muted">(default for plan {planId})</span>}
      <button className="link" onClick={() => { setText(own.join("\n")); setEditing(true); }}>Edit scope</button>
    </div>
  );
}

function ContextMeter({ tokens, limit, handoffs }: { tokens: number; limit: number; handoffs: number }) {
  if (!tokens && !handoffs) return null;
  const frac = limit ? Math.min(1, tokens / limit) : 0;
  const k = (n: number) => (n >= 1000 ? `${Math.round(n / 1000)}k` : String(n));
  return (
    <span className="ctxmeter" title={limit ? `Workgang starts a fresh session from a handoff summary at ${k(limit)} tokens` : "Context size at the last turn"}>
      <span className="ctx-label">Context {k(tokens)}{limit ? ` / ${k(limit)}` : ""}</span>
      {limit > 0 && <span className={`ctx-bar ${frac > 0.8 ? "hot" : ""}`}><span style={{ width: `${frac * 100}%` }} /></span>}
      {handoffs > 0 && <span className="muted">{handoffs} handoff{handoffs > 1 ? "s" : ""}</span>}
    </span>
  );
}

function Activity({ events, canMessage, onSend, running, queued, liveNote = "" }: {
  events: TaskEvent[]; taskId: string; canMessage: boolean; onSend: (t: string) => void; running: boolean; queued: string[];
  liveNote?: string;   // why a running session can't get messages live (capability live_messages; T42)
}) {
  const end = useRef<HTMLDivElement>(null);
  const seen = useRef(events.length);
  const [text, setText] = useState("");
  useEffect(() => {
    // follow new events live, but don't jump to the bottom when the page first opens
    if (events.length > seen.current) end.current?.scrollIntoView({ block: "nearest" });
    seen.current = events.length;
  }, [events.length]);
  return (
    <div className="activity">
      {events.length === 0 && <p className="empty">No activity yet. Events appear here live once a session starts.</p>}
      <ol className="events">
        {events.map((e) => <EventRow key={e.id} e={e} />)}
      </ol>
      <div ref={end} />
      {queued.length > 0 && <p className="muted">{queued.length} message{queued.length > 1 ? "s" : ""} waiting for this task's next session.</p>}
      {canMessage && (
        <form className="chat" onSubmit={(ev) => { ev.preventDefault(); if (text.trim()) { onSend(text); setText(""); } }}>
          <textarea rows={2} value={text} onChange={(e) => setText(e.target.value)}
            placeholder={running && liveNote ? "Message the task. This agent can't take messages mid-run, so it gets it at its next run."
              : running ? "Message the running session. It gets it after its current tool call, without stopping."
              : "Message the session. It resumes with your message."} />
          <button type="submit">Send</button>
          {running && liveNote && <span className="cap-off" title={liveNote}>live messages</span>}
        </form>
      )}
    </div>
  );
}

function EventRow({ e }: { e: TaskEvent }) {
  const time = new Date(e.ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  let body: ReactNode;
  switch (e.type) {
    case "assistant": body = <Markdown text={e.data.text} />; break;
    case "thinking": body = <details><summary>Thinking</summary><p className="muted pre">{e.data.text}</p></details>; break;
    case "tool_use": body = <code className="tool">{e.data.summary || e.data.name}</code>; break;
    case "tool_result": body = e.data.text ? <details className={e.data.is_error ? "bad" : ""}><summary>{e.data.is_error ? "Tool error" : "Result"}</summary><pre className="code">{e.data.text}</pre></details> : null; break;
    case "status": body = <span>Status {e.data.from} → <strong>{e.data.to}</strong></span>; break;
    case "run_start": body = <details><summary>{e.data.resume ? "Session resumed" : "Session started"}
      {e.data.model ? ` · ${e.data.model}` : ""}{e.data.effort ? ` · ${e.data.effort} effort` : ""}{e.data.agent ? ` · agent ${e.data.agent}` : ""}</summary>
      <Markdown text={e.data.message} /></details>; break;
    case "escalate": body = <span className="warn">Moving up a model tier after a failed fix: {e.data.from} → <strong>{e.data.to}</strong></span>; break;
    case "reviewer": body = e.data.state === "start"
      ? <span className="muted">Reviewer reading the change ({e.data.files?.length ?? 0} files){e.data.model ? ` on ${e.data.model}` : ""}</span>
      : <details open={e.data.verdict === "changes"}><summary className={e.data.verdict === "approve" ? "good" : "bad"}>
          Reviewer: {e.data.verdict === "approve" ? "approved" : "asked for changes"}</summary>
          {e.data.comments && <Markdown text={e.data.comments} />}</details>; break;
    case "pr": body = <span className={e.data.state === "ci_failed" ? "bad" : e.data.state === "merged" ? "good" : ""}>
      Pull request {e.data.state.replace("_", " ")}{e.data.checks ? `: ${e.data.checks.join(", ")}` : ""}
      {e.data.url && <> · <a href={e.data.url} target="_blank" rel="noreferrer">open</a></>}</span>; break;
    case "note": body = <span><span className="note-kind">{e.data.kind}</span>Shared a note: {e.data.text}</span>; break;
    case "mail_delivered": body = <span className="muted">Delivered your message to the session</span>; break;
    case "mail_queued": body = <span className="muted">{e.data.count} message(s) kept for the next session</span>; break;
    case "run_command": body = <code className="tool">{(e.data.argv || []).join(" ")}</code>; break;
    case "user_message": body = <div className="you"><Markdown text={e.data.text} /></div>; break;
    case "result": body = <span className="muted">Turn ended · {e.data.turns} turns · {e.data.cost_usd != null ? money(e.data.cost_usd) : ""}</span>; break;
    case "permission": body = <span className="warn">Asked permission for <code>{e.data.describe}</code></span>; break;
    case "gate_failed": body = <details open><summary className="bad">Merge gate failed at {e.data.stage}</summary><pre className="code">{e.data.output}</pre></details>; break;
    case "handoff": body = e.data.state === "start"
      ? <span className="warn">Moving to a fresh session ({e.data.reason}); asking the old session for a handoff</span>
      : <details><summary>Handoff summary for the fresh session</summary><Markdown text={e.data.summary || ""} /></details>; break;
    case "user_answer": body = <div className="you"><Markdown text={e.data.text} /></div>; break;
    case "question_parked": body = <span className="muted">No live answer in time; the task parks when the session ends its turn</span>; break;
    case "merged": body = <span className="good">Merged into main ({e.data.files?.length ?? 0} files)</span>; break;
    case "error": body = <span className="bad">{e.data.error}</span>; break;
    case "session": body = <SessionEvent d={e.data} />; break;
    case "evidence": body = <span className={e.data.status === "passed" ? "good" : e.data.status === "waived" ? "warn" : ["failed", "timed_out", "error"].includes(e.data.status) ? "bad" : ""}>
      Acceptance check <code>{e.data.check_id}</code> {String(e.data.status).replace("_", " ")}{e.data.exit_code != null ? ` (exit ${e.data.exit_code})` : ""}</span>; break;
    case "plan_approved": body = <span className="good">Plan approved: {(e.data.approved || []).length} task(s) live
      {(e.data.rejected || []).length > 0 && <>, rejected {e.data.rejected.join(", ")}</>}
      {e.data.main_sha && <> · specs in <code>{String(e.data.main_sha).slice(0, 10)}</code></>}</span>; break;
    case "draft_edited": body = <span className="muted">Edited in the plan review: {(e.data.fields || []).join(", ")}</span>; break;
    case "waiver": body = <span className="warn">{e.data.by || "Someone"} waived check <code>{e.data.check_id}</code>: {e.data.reason}</span>; break;
    case "inbox": body = e.data.item?.open ? <span className="warn">Waiting for you: {e.data.item.type}</span> : null; break;
    default: body = <span className="muted">{e.type}</span>;
  }
  if (!body) return null;
  return <li className={`ev ev-${e.type}`}><time>{time}</time><div>{body}</div></li>;
}

/** T39's lifecycle events (`type: "session"`, `data.event`): small rows, like the old result/permission ones. */
function SessionEvent({ d }: { d: any }) {
  const cost = (c: unknown, src?: string) => (typeof c === "number" ? money(c) : src === "none" ? "cost unknown" : "");
  switch (d.event) {
    case "started":
      return <span className="muted">{d.backend || "Agent"} session {d.resumed ? "resumed" : "started"}{d.model ? ` · ${d.model}` : ""}
        {d.ref ? <> · <code title={d.ref}>{String(d.ref).slice(0, 8)}</code></> : null}</span>;
    case "progress":
      if (d.kind === "rate_limit_warning") return <span className="warn">Close to a rate limit{d.resets_at ? `; resets ${new Date(d.resets_at * 1000).toLocaleTimeString()}` : ""}</span>;
      return d.text ? <span className="muted">{d.text}</span> : null;
    case "permission_required":
      return <span className="warn">Asked permission for <code>{d.describe || d.tool}</code>{d.reason ? <span className="muted"> ({d.reason})</span> : null}</span>;
    case "user_question": {
      const qs: any[] = Array.isArray(d.questions) ? d.questions : [];
      const first = qs[0] && (typeof qs[0] === "string" ? qs[0] : qs[0].question || qs[0].text || "");
      return <span className="warn">Asked you {qs.length || "a"} question{qs.length === 1 ? "" : "s"}{first ? `: ${first}` : ""}</span>;
    }
    case "usage": {
      const turn = d.turn;
      if (!turn) return null;   // running totals: the Sessions tab has them
      const bits = ["Turn ended"];
      const turns = turn.turns ?? d.turns;
      if (turns) bits.push(`${turns} turns`);
      if (turn.exit_code != null) bits.push(`exit ${turn.exit_code}`);
      const c = cost(turn.cost_usd ?? d.cost_usd, d.cost_source);
      if (c) bits.push(c);
      return <span className={turn.is_error ? "bad" : "muted"}>{bits.join(" · ")}</span>;
    }
    case "completed":
      return d.summary
        ? <details><summary className="muted">Session ended{d.signal && d.signal !== "none" ? ` · ${d.signal}` : ""}</summary><Markdown text={d.summary} /></details>
        : <span className="muted">Session ended{d.signal && d.signal !== "none" ? ` · ${d.signal}` : ""}</span>;
    case "failed":
      return <span className="bad">Session failed: {String(d.code || "error").replace(/_/g, " ")}{d.message ? ` · ${d.message}` : ""}
        {d.retry_at ? <span className="muted"> (retry after {new Date(d.retry_at * 1000).toLocaleTimeString()})</span> : null}</span>;
    case "interrupted":
      return <span className="warn">Session interrupted{d.by ? ` by ${d.by}` : ""}{d.reason ? ` · ${d.reason}` : ""}</span>;
    default:
      return <span className="muted">session {d.event}</span>;
  }
}

function Timeline({ id, status }: { id: string; status: string }) {
  const [events, setEvents] = useState<TimelineEvent[] | null>(null);
  const [all, setAll] = useState(false);
  const [err, setErr] = useState("");
  useEffect(() => {
    api.get<{ events: TimelineEvent[] }>(`/api/tasks/${id}/timeline${all ? "?all=1" : ""}`)
      .then((x) => { setEvents(x.events); setErr(""); }).catch((e) => setErr(String(e.message)));
  }, [id, all, status]);
  const download = async () => {
    try {
      const doc = await api.get<unknown>(`/api/tasks/${id}/timeline?export=1`);
      const url = URL.createObjectURL(new Blob([JSON.stringify(doc, null, 2)], { type: "application/json" }));
      const a = document.createElement("a");
      a.href = url; a.download = `${id}-events.json`; a.click();
      URL.revokeObjectURL(url);
    } catch (e) { setErr(String((e as Error).message)); }
  };
  return (
    <div className="timeline">
      <div className="row wrap">
        <label><input type="checkbox" checked={all} onChange={(e) => setAll(e.target.checked)} /> Include the session transcript</label>
        <button className="quiet" onClick={download} title="Secrets and prompt bodies are redacted in the export">Export JSON</button>
      </div>
      {err && <p className="error-text">{err}</p>}
      {events === null ? <p className="muted">Loading…</p> : events.length === 0 ? <p className="empty">No events recorded yet.</p> : (
        <table className="timeline-table">
          <thead><tr><th>#</th><th>When</th><th>Event</th><th>By</th><th>What happened</th></tr></thead>
          <tbody>{events.map((e) => (
            <tr key={e.id} className={`tl-${e.type}`}>
              <td className="muted">{e.id}</td>
              <td title={e.ts}>{new Date(e.ts).toLocaleString()}</td>
              <td><code>{e.type}</code></td>
              <td>{e.actor}</td>
              <td>{e.type === "status" ? <span>{e.prev_state} → <strong>{e.new_state}</strong></span> : e.summary}
                {e.commit_sha && <> <code title={e.commit_sha}>{e.commit_sha.slice(0, 8)}</code></>}
                {e.op_id && <span className="muted"> {e.op_id}</span>}
                {e.reason && <div className="muted">{e.reason}</div>}</td>
            </tr>
          ))}</tbody>
        </table>
      )}
    </div>
  );
}

function ReviewDoc({ taskId, path, comments, reload, open }: { taskId: string; path: string; comments: Comment[]; reload: () => void; open: boolean }) {
  const [text, setText] = useState<string | null>(null);
  const [quote, setQuote] = useState("");
  const [body, setBody] = useState("");
  useEffect(() => {
    api.text(`/api/tasks/${taskId}/review?path=${encodeURIComponent(path)}`).then(setText).catch((e) => setText(`_Could not load ${path}: ${e.message}_`));
  }, [taskId, path]);
  const add = async (e: FormEvent) => {
    e.preventDefault();
    await api.post(`/api/tasks/${taskId}/comments`, { quote, body });
    setQuote(""); setBody(""); reload();
  };
  return (
    <div className="review">
      <div className="review-doc">{text === null ? <p className="muted">Loading…</p> : <Markdown text={text} onSelectQuote={open ? setQuote : undefined} />}</div>
      <aside className="review-comments">
        <h3>Comments</h3>
        {open && <p className="muted">Select text in the document to comment on it. Comments go to the session when you request changes.</p>}
        {comments.map((c) => (
          <div key={c.id} className={`comment ${c.resolved ? "resolved" : ""}`}>
            {c.quote && <blockquote>{c.quote}</blockquote>}
            <p>{c.body}</p>
            <span className="muted">{ago(c.ts)}{c.resolved ? " · sent" : ""}</span>
          </div>
        ))}
        {open && (
          <form className="form" onSubmit={add}>
            {quote && <blockquote>{quote} <button type="button" className="link" onClick={() => setQuote("")}>clear</button></blockquote>}
            <textarea rows={3} value={body} onChange={(e) => setBody(e.target.value)} required placeholder="Comment" />
            <button type="submit">Add comment</button>
          </form>
        )}
      </aside>
    </div>
  );
}

function Diff({ id }: { id: string }) {
  const [text, setText] = useState<string | null>(null);
  useEffect(() => { api.text(`/api/tasks/${id}/diff`).then(setText).catch((e) => setText(String(e.message))); }, [id]);
  if (text === null) return <p className="muted">Loading…</p>;
  if (!text.trim()) return <p className="empty">No changes against main.</p>;
  return (
    <pre className="diff">
      {text.split("\n").map((ln, i) => (
        <span key={i} className={ln.startsWith("+") && !ln.startsWith("+++") ? "add" : ln.startsWith("-") && !ln.startsWith("---") ? "del" : ln.startsWith("@@") ? "hunk" : ln.startsWith("diff ") ? "file" : ""}>{ln}{"\n"}</span>
      ))}
    </pre>
  );
}
