import { useEffect, useState } from "react";
import { api } from "../api";
import { live, useLiveMessages } from "../live";
import type { DraftDecision, DraftTask, InboxItem, LintReport } from "../types";
import { QuestionDeck } from "../components/QuestionDeck";
import { KindTag, TaskLink, ago, go, useNarrow } from "../components/bits";
import { Markdown } from "../components/Markdown";
import { missingWhy } from "../components/Capabilities";

/** Live questions first, then urgent blockers, then the items holding up the most work, oldest first. */
function triageOrder(a: InboxItem, b: InboxItem): number {
  const live = Number(!!b.payload?.live) - Number(!!a.payload?.live);
  if (live) return live;
  const urgent = Number(!!b.triage?.urgent) - Number(!!a.triage?.urgent);
  if (urgent) return urgent;
  return (b.triage?.held_tasks || 0) - (a.triage?.held_tasks || 0) || a.id - b.id;
}

/** The inbox, or one item of it (`#/inbox/<id>`, what a phone notification opens; T105). */
export function Inbox({ itemId }: { itemId?: number }) {
  const [items, setItems] = useState<InboxItem[] | null>(null);
  const [err, setErr] = useState("");
  const [picked, setPicked] = useState<number[]>([]);
  const load = () => api.get<InboxItem[]>("/api/inbox").then((x) => { setItems(x); return x; })
    .catch((e) => { setErr(String(e.message)); return null; });
  useEffect(() => { load(); }, []);
  useLiveMessages((m) => { if (m.type === "inbox" || m.type === "inbox_links" || m.type === "inbox_escalated") load(); });
  if (itemId !== undefined && !Number.isNaN(itemId)) {
    return <FocusedItem id={itemId} items={items} err={err} reload={load} />;
  }
  const toggle = (id: number) => setPicked((p) => p.includes(id) ? p.filter((x) => x !== id) : [...p, id]);
  const link = async (ids: number[]) => {
    setErr("");
    try { await api.post("/api/inbox/link", { items: ids }); setPicked([]); load(); }
    catch (e) { setErr(String((e as Error).message)); }
  };

  if (!items) return err ? <p className="error-text">{err}</p> : <p className="muted">Loading…</p>;
  const open = new Set(items.map((i) => i.id));
  const sel = picked.filter((id) => open.has(id));
  return (
    <div className="inbox">
      <h2>Inbox</h2>
      {err && <p className="error-text">{err}</p>}
      {items.length === 0 && <p className="empty">Nothing needs you. In unattended mode, anything that needs you collects here.</p>}
      {items.length > 1 && (
        <p className="muted inbox-linkbar">
          Tick related or duplicate items to link them; linking only groups them, nothing is answered for you.
          {sel.length > 0 && <> <button className="quiet" disabled={sel.length < 2} onClick={() => link(sel)}>Link {sel.length} selected</button>
            <button className="quiet" onClick={() => setPicked([])}>Clear</button></>}
        </p>
      )}
      {[...items].sort(triageOrder).map((it) => (
        <Item key={it.id} it={it} onDone={() => { load(); live.scheduleRefresh(0); }}
          picked={items.length > 1 ? sel.includes(it.id) : undefined} onPick={() => toggle(it.id)}
          onLink={(other) => link([it.id, other])}
          linked={it.type === "question" ? items.filter((o) => o.type === "question" && (it.links || []).includes(o.id)) : []} />
      ))}
    </div>
  );
}

/** One inbox item on its own, with the way to the next; an answered item says so. */
function FocusedItem({ id, items, err, reload }: {
  id: number; items: InboxItem[] | null; err: string; reload: () => Promise<InboxItem[] | null>;
}) {
  const [closed, setClosed] = useState<InboxItem | null | undefined>(undefined);
  const current = items?.find((i) => i.id === id);
  useEffect(() => {
    setClosed(undefined);
    if (items && !current) api.get<InboxItem>(`/api/inbox/${id}`).then(setClosed).catch(() => setClosed(null));
  }, [id, !!items, !!current]);
  useEffect(() => { window.scrollTo(0, 0); }, [id]);
  if (!items) return err ? <p className="error-text">{err}</p> : <p className="muted">Loading…</p>;
  const others = [...items].sort(triageOrder).filter((i) => i.id !== id);
  const next = others[0];
  const afterAnswer = async () => {
    live.scheduleRefresh(0);
    const fresh = await reload();
    const n = fresh ? [...fresh].sort(triageOrder).find((i) => i.id !== id) : undefined;
    go(n ? `inbox/${n.id}` : "inbox");
  };
  return (
    <div className="inbox inbox-focus">
      <nav className="focus-bar" aria-label="Inbox">
        <a href="#/inbox">All items ({items.length})</a>
        {next && <a className="button quiet" href={`#/inbox/${next.id}`}>Next item</a>}
      </nav>
      {current ? <Item it={current} onDone={afterAnswer} /> : closed === undefined ? <p className="muted">Loading…</p> : closed ? (
        <div className="item item-done">
          <p><strong>#{closed.id} is already {closed.open ? "open elsewhere" : "answered"}.</strong>{" "}
            {closed.task && <>Task <TaskLink id={closed.task.id} />: {closed.task.title}</>}</p>
          {next ? <p>{others.length} other item{others.length === 1 ? "" : "s"} still need{others.length === 1 ? "s" : ""} you.</p>
            : <p className="muted">Nothing else needs you.</p>}
        </div>
      ) : <p className="empty">There is no inbox item #{id}.</p>}
    </div>
  );
}

/** Which tasks the item blocks and how much work waits behind it; its links and likely duplicates. */
function Triage({ it, onLink, onUnlink }: { it: InboxItem; onLink?: (other: number) => void; onUnlink: () => void }) {
  const tr = it.triage;
  const links = it.links || tr?.links || [];
  if (!tr && links.length === 0) return null;
  const est = tr ? Math.round(tr.held_estimate * 10) / 10 : 0;
  return (
    <div className="item-triage muted">
      {tr && tr.blocks.length > 0 && (
        <span>Blocks {tr.blocks.map((id, n) => <span key={id}>{n > 0 && ", "}<TaskLink id={id} /></span>)}
          {tr.downstream.length > 0 && <>; holds up {tr.downstream.map((id, n) => <span key={id}>{n > 0 && ", "}<TaskLink id={id} /></span>)}</>}
          {" "}({tr.held_tasks} task{tr.held_tasks === 1 ? "" : "s"}, estimate {est})</span>
      )}
      {links.length > 0 && (
        <span> · Linked with {links.map((id) => `#${id}`).join(", ")}{" "}
          <button className="link-button" onClick={onUnlink}>Unlink</button></span>
      )}
      {tr && onLink && tr.suggested_links.length > 0 && (
        <span> · Looks like {tr.suggested_links.map((id) => (
          <button key={id} className="link-button" title="Link these items (nothing is answered)" onClick={() => onLink(id)}>#{id}</button>
        ))}</span>
      )}
    </div>
  );
}

export function Item({ it, onDone, picked, onPick, onLink, linked = [] }: {
  it: InboxItem; onDone: () => void; picked?: boolean; onPick?: () => void; onLink?: (other: number) => void;
  /** Open questions linked with this one: the user may tick some to receive the same answer. */
  linked?: InboxItem[];
}) {
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const [applyTo, setApplyTo] = useState<number[]>([]);
  const [standingOn, setStandingOn] = useState(false);
  const [standing, setStanding] = useState("");
  const [confirming, setConfirming] = useState<Record<string, unknown> | null>(null);
  const respond = async (body: unknown) => {
    setBusy(true);
    setErr("");
    try { await api.post(`/api/inbox/${it.id}/respond`, body); onDone(); }
    catch (e) { setErr(String((e as Error).message)); }
    finally { setBusy(false); }
  };
  const targets = linked.filter((o) => applyTo.includes(o.id));
  const answerQuestion = (body: Record<string, unknown>) => {
    if (standingOn && !standing.trim()) { setErr("Write the standing guidance to save, or untick it."); return; }
    const full = { ...body, ...(standingOn ? { standing } : {}) };
    // propagating an answer is never silent: list the affected tasks and wait for a confirmation
    if (targets.length > 0) setConfirming({ ...full, apply_to: targets.map((o) => o.id) });
    else respond(full);
  };
  const heading: Record<InboxItem["type"], string> = {
    question: it.payload?.live ? "Claude is asking" : "Questions",
    review: "Review requested",
    permission: "Permission requested",
    external: "Waiting for external data",
    error: it.payload?.kind === "blocked" ? "Blocked" : it.payload?.kind === "budget" ? "Spending cap reached" : "Failed",
    check: it.payload?.kind === "control_files" ? "Approve changes to control files" : "Confirm a human check",
  };
  const unlink = async () => {
    setErr("");
    try { await api.post(`/api/inbox/${it.id}/unlink`, {}); onDone(); }
    catch (e) { setErr(String((e as Error).message)); }
  };
  const urgent = !!it.triage?.urgent;
  return (
    <article className={`item item-${it.type}${urgent ? " item-urgent" : ""}`}>
      <header>
        {picked !== undefined && <input type="checkbox" aria-label={`Select item ${it.id} to link`} checked={picked} onChange={onPick} />}
        <span className="item-type">{heading[it.type]}</span>
        {urgent && <span className="badge" title="Enough work waits on this to escalate it (notify.urgent_downstream)">Urgent</span>}
        <a className="muted" href={`#/inbox/${it.id}`} title="Open this item on its own">#{it.id}</a>
        {it.task && <><TaskLink id={it.task.id} /> <span className="item-task">{it.task.title}</span> <KindTag kind={it.task.kind} /></>}
        <span className="muted right">{ago(it.created_at)}</span>
      </header>
      <Triage it={it} onLink={onLink} onUnlink={unlink} />
      {it.type === "question" && !confirming && <QuestionDeck payload={it.payload} busy={busy} onSubmit={answerQuestion} />}
      {it.type === "question" && !confirming && (
        <ApplyOptions linked={linked} applyTo={applyTo} setApplyTo={setApplyTo}
          standingOn={standingOn} setStandingOn={setStandingOn} standing={standing} setStanding={setStanding} />
      )}
      {confirming && (
        <div className="form apply-confirm">
          <p>Apply this answer to {targets.length} more item{targets.length === 1 ? "" : "s"} as well as #{it.id}? Each gets its own decision-log entry, and its task resumes with your answer:</p>
          <ul>
            {targets.map((o) => (
              <li key={o.id}>#{o.id} {o.task ? <><TaskLink id={o.task.id} /> {o.task.title}</> : o.task_id}</li>
            ))}
          </ul>
          {standingOn && <p className="muted">Also saved as standing guidance (every later session reads it).</p>}
          <div className="row">
            <button disabled={busy} onClick={() => { const b = confirming; setConfirming(null); respond(b); }}>Apply to all listed</button>
            <button className="quiet" disabled={busy} onClick={() => setConfirming(null)}>Back</button>
          </div>
        </div>
      )}
      {it.type === "review" && <ReviewBox it={it} busy={busy} onSubmit={respond} />}
      {it.type === "permission" && <PermissionBox payload={it.payload} busy={busy} onSubmit={respond} taskId={it.task_id} taskKind={it.task?.kind} />}
      {it.type === "external" && <ExternalBox payload={it.payload} busy={busy} onSubmit={respond} />}
      {it.type === "error" && <ErrorBox it={it} busy={busy} onSubmit={respond} />}
      {it.type === "check" && <CheckBox payload={it.payload} busy={busy} onSubmit={respond} taskId={it.task_id} />}
      {err && <p className="error-text">{err}</p>}
    </article>
  );
}

/** Under a question: which linked questions get the same answer (none unless ticked), and standing guidance. */
function ApplyOptions({ linked, applyTo, setApplyTo, standingOn, setStandingOn, standing, setStanding }: {
  linked: InboxItem[]; applyTo: number[]; setApplyTo: (ids: number[]) => void;
  standingOn: boolean; setStandingOn: (on: boolean) => void; standing: string; setStanding: (t: string) => void;
}) {
  const toggle = (id: number) => setApplyTo(applyTo.includes(id) ? applyTo.filter((x) => x !== id) : [...applyTo, id]);
  return (
    <div className="apply-options muted">
      {linked.length > 0 && (
        <div>
          <span>Also apply this answer to linked questions (you confirm before anything is sent):</span>
          {linked.map((o) => (
            <label key={o.id} className="check">
              <input type="checkbox" checked={applyTo.includes(o.id)} onChange={() => toggle(o.id)} />
              #{o.id} {o.task ? `${o.task.id} · ${o.task.title}` : o.task_id}
            </label>
          ))}
        </div>
      )}
      <label className="check">
        <input type="checkbox" checked={standingOn} onChange={(e) => setStandingOn(e.target.checked)} />
        Save as standing guidance for every session (context/standing.md)
      </label>
      {standingOn && (
        <textarea rows={2} value={standing} onChange={(e) => setStanding(e.target.value)}
          placeholder="The rule in your own words, e.g. Use SQLite for local storage." />
      )}
    </div>
  );
}

function LintList({ lint }: { lint: LintReport }) {
  if (lint.findings.length === 0) return <p className="muted">Plan lint: no findings.</p>;
  return (
    <div>
      <p className={lint.errors ? "error-text" : "muted"}>Plan lint: {lint.errors} error(s), {lint.warnings} warning(s)</p>
      <ul>
        {lint.findings.map((f, i) => (
          <li key={i} className={f.severity === "error" ? "error-text" : "muted"} title={f.hint}>
            <strong>{f.severity}</strong> <code>{f.rule}</code> {f.message}
          </li>
        ))}
      </ul>
    </div>
  );
}

type DraftChoice = { action: "accept" | "edit" | "reject"; reason: string; title: string; estimate: string;
  depends_on: string; scope: string; body: string };

const splitList = (s: string) => s.split(/[\s,]+/).map((x) => x.trim()).filter(Boolean);
const sameList = (a: string[], b: string[]) => a.length === b.length && a.every((x, i) => x === b[i]);

function freshChoice(d: DraftTask): DraftChoice {
  return { action: "accept", reason: "", title: d.title, estimate: String(d.estimate),
    depends_on: d.depends_on.join(", "), scope: d.scope.join(", "), body: d.body };
}

/** Only the changed fields of an edited draft; null when nothing changed (an edit with no change is an accept). */
function editedFields(d: DraftTask, c: DraftChoice): Extract<DraftDecision, { action: "edit" }>["fields"] | null {
  const f: Extract<DraftDecision, { action: "edit" }>["fields"] = {};
  if (c.title.trim() && c.title.trim() !== d.title) f.title = c.title.trim();
  if (c.body !== d.body) f.body = c.body;
  const est = Number(c.estimate);
  if (c.estimate.trim() && Number.isFinite(est) && est !== d.estimate) f.estimate = est;
  if (!sameList(splitList(c.depends_on), d.depends_on)) f.depends_on = splitList(c.depends_on);
  if (!sameList(splitList(c.scope), d.scope)) f.scope = splitList(c.scope);
  return Object.keys(f).length ? f : null;
}

/** The ``drafts`` part of the approve response: only drafts rejected or actually edited (the rest are accepted). */
function draftDecisions(drafts: DraftTask[], choices: Record<string, DraftChoice>): Record<string, DraftDecision> {
  const out: Record<string, DraftDecision> = {};
  for (const d of drafts) {
    const c = choices[d.id];
    if (!c) continue;
    if (c.action === "reject") out[d.id] = c.reason.trim() ? { action: "reject", reason: c.reason.trim() } : { action: "reject" };
    else if (c.action === "edit") {
      const fields = editedFields(d, c);
      if (fields) out[d.id] = { action: "edit", fields };
    }
  }
  return out;
}

/** Per-draft accept / edit / reject on a plan review (T23). */
function DraftList({ drafts, choices, setChoice, busy }: {
  drafts: DraftTask[]; choices: Record<string, DraftChoice>; busy: boolean;
  setChoice: (id: string, c: DraftChoice) => void;
}) {
  const rejected = new Set(drafts.filter((d) => choices[d.id]?.action === "reject").map((d) => d.id));
  return (
    <div className="drafts">
      <p className="muted">Proposed tasks: approving makes the accepted ones live. Reject or edit any of them first.</p>
      {drafts.map((d) => {
        const c = choices[d.id] ?? freshChoice(d);
        const set = (patch: Partial<DraftChoice>) => setChoice(d.id, { ...c, ...patch });
        const waitsOnRejected = c.action !== "reject" && splitList(c.depends_on).filter((x) => rejected.has(x));
        return (
          <div key={d.id} className={`draft draft-${c.action}`}>
            <div className="row wrap">
              <TaskLink id={d.id} /> <KindTag kind={d.kind} /> <strong>{c.action === "edit" ? c.title : d.title}</strong>
              <span className="muted">est. {d.estimate}{d.depends_on.length > 0 && <> · after {d.depends_on.join(", ")}</>}</span>
              <span className="row draft-actions" role="radiogroup" aria-label={`Decision for ${d.id}`}>
                {(["accept", "edit", "reject"] as const).map((a) => (
                  <label key={a} className="check">
                    <input type="radio" name={`draft-${d.id}`} disabled={busy} checked={c.action === a}
                      onChange={() => set({ action: a })} />
                    {a === "accept" ? "Accept" : a === "edit" ? "Edit" : "Reject"}
                  </label>
                ))}
              </span>
            </div>
            {waitsOnRejected && waitsOnRejected.length > 0 && (
              <p className="error-text">Depends on rejected {waitsOnRejected.join(", ")}: it will stay blocked and be flagged. Edit its dependencies or reject it too.</p>
            )}
            {c.action === "reject" && (
              <label>Reason (optional)<input value={c.reason} disabled={busy} onChange={(e) => set({ reason: e.target.value })} /></label>
            )}
            {c.action === "edit" && (
              <div className="form draft-edit">
                <label>Title<input value={c.title} disabled={busy} onChange={(e) => set({ title: e.target.value })} /></label>
                <div className="row wrap">
                  <label>Estimate<input type="number" step="0.25" min="0" value={c.estimate} disabled={busy}
                    onChange={(e) => set({ estimate: e.target.value })} /></label>
                  <label>Depends on<input value={c.depends_on} disabled={busy} placeholder="T12, T13"
                    onChange={(e) => set({ depends_on: e.target.value })} /></label>
                </div>
                <label>Write scope<input value={c.scope} disabled={busy} placeholder="src/app/**, tests/**"
                  onChange={(e) => set({ scope: e.target.value })} /></label>
                <label>Description<textarea rows={5} value={c.body} disabled={busy} onChange={(e) => set({ body: e.target.value })} /></label>
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}

function ReviewBox({ it, busy, onSubmit }: { it: InboxItem; busy: boolean; onSubmit: (b: unknown) => void }) {
  const [text, setText] = useState("");
  const [override, setOverride] = useState(false);
  const [choices, setChoices] = useState<Record<string, DraftChoice>>({});
  const lint: LintReport | undefined = it.payload.lint;
  const drafts = it.draft_tasks ?? [];
  const decisions = draftDecisions(drafts, choices);
  // with per-draft decisions the server lints the drafts afresh, as left, and says if errors remain
  const blocked = !!lint && lint.errors > 0 && !override && Object.keys(decisions).length === 0;
  const nRejected = Object.values(decisions).filter((d) => d.action === "reject").length;
  const approve = () => {
    const body: Record<string, unknown> = override ? { verdict: "approve", text, override: true, override_reason: text } : { verdict: "approve", text };
    if (Object.keys(decisions).length > 0) body.drafts = decisions;
    onSubmit(body);
  };
  return (
    <div className="form">
      <p>{it.payload.summary || "A document is ready for your review."} <code>{it.payload.path}</code></p>
      {drafts.length > 0
        ? <DraftList drafts={drafts} choices={choices} busy={busy} setChoice={(id, c) => setChoices((p) => ({ ...p, [id]: c }))} />
        : it.payload.drafts?.length > 0 && <p className="muted">Approving also activates {it.payload.drafts.length} proposed tasks: {it.payload.drafts.join(", ")}.</p>}
      {lint && <LintList lint={lint} />}
      {lint && Object.keys(decisions).length > 0 && <p className="muted">The lint above is for the drafts as proposed; approving checks them again as you leave them.</p>}
      <p><a href={`#/task/${it.task_id}/review`}>Open the document to read and comment</a></p>
      <label>Overall comment<textarea rows={2} value={text} onChange={(e) => setText(e.target.value)} /></label>
      {lint && lint.errors > 0 && (
        <label className="check">
          <input type="checkbox" checked={override} onChange={(e) => setOverride(e.target.checked)} />
          Approve despite the lint errors (logged; the comment is recorded as the reason)
        </label>
      )}
      <div className="row">
        <button disabled={busy || blocked} onClick={approve}>
          {drafts.length > 0 && nRejected > 0 ? `Approve ${drafts.length - nRejected} of ${drafts.length} tasks` : "Approve"}</button>
        <button className="quiet" disabled={busy} onClick={() => onSubmit({ verdict: "changes", text })}>Request changes</button>
        <button className="danger" disabled={busy} onClick={() => onSubmit({ verdict: "reject", text })}>Reject</button>
      </div>
    </div>
  );
}

function PermissionBox({ payload, busy, onSubmit, taskId, taskKind }: {
  payload: any; busy: boolean; onSubmit: (b: unknown) => void; taskId: string; taskKind?: string;
}) {
  const [pattern, setPattern] = useState<string>(payload.scope ? payload.suggest_scope : payload.suggest || "");
  const [wider, setWider] = useState<{ pattern: string; scope: "task" | "kind" } | null>(null);
  const narrow = useNarrow();
  if (payload.scope) {
    return (
      <div className="form">
        <p>The session wants to change a file outside its write scope:</p>
        <pre className="code">{payload.path}</pre>
        <label>Widen the scope with<input value={pattern} onChange={(e) => setPattern(e.target.value)} /></label>
        <div className="row wrap">
          <button disabled={busy} onClick={() => onSubmit({ decision: "once" })}>Allow this file</button>
          <button className="quiet" disabled={busy || !pattern} onClick={() => onSubmit({ decision: "widen", pattern })}>Widen scope</button>
          <button className="danger" disabled={busy} onClick={() => onSubmit({ decision: "deny" })}>Deny</button>
        </div>
      </div>
    );
  }
  if (wider) {
    // anything beyond this one exact command is confirmed first, saying exactly what it allows
    return (
      <div className="form grant-confirm">
        <p>Allow every command matching</p>
        <pre className="code">{wider.pattern}</pre>
        <p>{wider.scope === "task" ? <>for task <strong>{taskId}</strong> only</> : <>for every <strong>{taskKind || "task"}</strong> task in this project</>},
          until you revoke it on the Permissions page. This one command runs straight away.</p>
        <div className="row wrap">
          <button disabled={busy} onClick={() => onSubmit({ decision: "always", pattern: wider.pattern, ...(wider.scope === "task" ? { scope: "task" } : {}) })}>Allow</button>
          <button className="quiet" disabled={busy} onClick={() => setWider(null)}>Back</button>
        </div>
      </div>
    );
  }
  return (
    <div className="form">
      <p>The session wants to run:</p>
      <pre className="code">{payload.command ?? payload.describe}</pre>
      {payload.cwd && <p className="muted">in <code>{payload.cwd}</code></p>}
      <p className="muted">{payload.reason}</p>
      <div className="row wrap">
        <button disabled={busy} onClick={() => onSubmit({ decision: "once" })}>Allow this once</button>
        <button className="danger" disabled={busy} onClick={() => onSubmit({ decision: "deny" })}>Deny</button>
      </div>
      <details className="grant-more">
        <summary>Allow more than this command</summary>
        <label>Pattern to allow<input value={pattern} onChange={(e) => setPattern(e.target.value)} /></label>
        <div className="row wrap">
          <button className="quiet" disabled={busy || !pattern} onClick={() => setWider({ pattern, scope: "task" })}>Allow pattern for this task</button>
          {!narrow && <button className="quiet" disabled={busy || !pattern} onClick={() => setWider({ pattern, scope: "kind" })}>Always allow pattern for this kind</button>}
        </div>
        {narrow && <p className="muted small">Project-wide grants are made on the computer running Workgang.</p>}
      </details>
    </div>
  );
}

function ExternalBox({ payload, busy, onSubmit }: { payload: any; busy: boolean; onSubmit: (b: unknown) => void }) {
  const [note, setNote] = useState("");
  return (
    <div className="form">
      {payload.body && <Markdown text={payload.body} />}
      <label>Where is the data, or what arrived?<textarea rows={2} value={note} onChange={(e) => setNote(e.target.value)}
        placeholder="e.g. Saved to data/sample.csv" /></label>
      <div className="row"><button disabled={busy} onClick={() => onSubmit({ note })}>Mark as received</button></div>
    </div>
  );
}

/** Changes to control files (.claude/, .mcp.json, .workgang/ ...): the merge gate passed and waits for a person to
 * approve exactly these changes (T120, security finding H4). There is no waive: approving is the decision. */
function ControlFilesBox({ payload, busy, onSubmit, taskId }: { payload: any; busy: boolean; onSubmit: (b: unknown) => void; taskId: string }) {
  const [text, setText] = useState("");
  const files: string[] = payload.files || [];
  return (
    <div className="form">
      <p>This task changes control files: files that change what later sessions, the merge gate or git may do once they are on main (hooks, MCP servers, Workgang's config and allowlists, CI).</p>
      <pre className="code">{files.join("\n")}</pre>
      <p className="muted">Candidate <code>{String(payload.candidate || "").slice(0, 12)}</code> on <code>{payload.branch}</code> passed the merge gate. It lands only once you approve these changes; a later edit of them asks again.</p>
      <details open={files.length <= 3}>
        <summary>The changes{payload.diff_truncated ? " (cut short; see all the task's changes)" : ""}</summary>
        <pre className="code">{payload.diff}</pre>
      </details>
      <label>Note<textarea rows={2} value={text} onChange={(e) => setText(e.target.value)}
        placeholder="What you checked, or what the session should undo" /></label>
      <div className="row wrap">
        <button disabled={busy} onClick={() => onSubmit({ verdict: "pass", text })}>Approve and land</button>
        <button className="quiet" disabled={busy} onClick={() => onSubmit({ verdict: "fail", text })}>Refuse (send back for a fix)</button>
        <a className="button quiet" href={`#/task/${taskId}/diff`}>See all the task's changes</a>
      </div>
    </div>
  );
}

/** A required human acceptance check: the merge gate passed and waits for a person (T16). */
function CheckBox({ payload, busy, onSubmit, taskId }: { payload: any; busy: boolean; onSubmit: (b: unknown) => void; taskId: string }) {
  const [text, setText] = useState("");
  if (payload.kind === "control_files") return <ControlFilesBox payload={payload} busy={busy} onSubmit={onSubmit} taskId={taskId} />;
  return (
    <div className="form">
      <p><b>{payload.check_id}</b>: {payload.description}</p>
      <p className="muted">Candidate <code>{String(payload.candidate || "").slice(0, 12)}</code> on <code>{payload.branch}</code> passed the merge gate. It lands once you pass this check.</p>
      <label>Note (required to waive)<textarea rows={2} value={text} onChange={(e) => setText(e.target.value)}
        placeholder="What you checked, what is wrong, or why the check can be skipped" /></label>
      <div className="row wrap">
        <button disabled={busy} onClick={() => onSubmit({ verdict: "pass", text })}>Pass</button>
        <button className="quiet" disabled={busy} onClick={() => onSubmit({ verdict: "fail", text })}>Fail (send back for a fix)</button>
        <button className="danger" disabled={busy || !text.trim()} onClick={() => onSubmit({ verdict: "waive", reason: text })}>Waive</button>
      </div>
    </div>
  );
}

function ErrorBox({ it, busy, onSubmit }: { it: InboxItem; busy: boolean; onSubmit: (b: unknown) => void }) {
  const narrow = useNarrow();     // terminal take-over is desktop-only (T103)
  const [text, setText] = useState("");
  const blocked = it.payload.kind === "blocked";
  if (it.payload.stage === "acceptance") {
    const checks: string[] = it.payload.checks || [];
    return (
      <div className="form">
        <pre className="code error-log">{it.payload.reason}</pre>
        <label>Note for the retry, or the reason to waive {checks.join(", ")}<textarea rows={2} value={text} onChange={(e) => setText(e.target.value)} /></label>
        <div className="row wrap">
          <button disabled={busy} onClick={() => onSubmit({ action: "retry", text })}>Retry</button>
          <button className="danger" disabled={busy || !text.trim() || checks.length === 0}
            onClick={() => onSubmit({ action: "waive", reason: text, checks })}>Waive and merge</button>
          <button className="danger" disabled={busy} onClick={() => onSubmit({ action: "reject" })}>Reject task</button>
        </div>
      </div>
    );
  }
  if (it.payload.kind === "budget") {
    return (
      <div className="form">
        <p>{it.payload.reason}</p>
        <div className="row wrap">
          <a className="button quiet" href="#/ledger/spending">Review caps</a>
          <button disabled={busy} onClick={() => onSubmit({ action: "retry", text: "Your spending allowance was renewed. Continue where you stopped." })}>Resume the session</button>
          <button className="danger" disabled={busy} onClick={() => onSubmit({ action: "reject" })}>Reject task</button>
        </div>
      </div>
    );
  }
  if (it.payload.stage === "scope") {
    const files: string[] = it.payload.files || [];
    return (
      <div className="form">
        <p>The branch changes {files.length} file{files.length === 1 ? "" : "s"} outside the task's write scope, and the session couldn't undo {files.length === 1 ? "it" : "them"}:</p>
        <pre className="code">{files.join("\n")}</pre>
        <div className="row wrap">
          <button disabled={busy} onClick={() => onSubmit({ action: "widen", text: files.join("\n") })}>Widen scope to these files and merge</button>
          <button className="quiet" disabled={busy} onClick={() => onSubmit({ action: "retry", text: "Undo the out-of-scope changes listed above." })}>Ask the session to undo them</button>
          <a className="button quiet" href={`#/task/${it.task_id}/diff`}>See the changes</a>
          <button className="danger" disabled={busy} onClick={() => onSubmit({ action: "reject" })}>Reject task</button>
        </div>
      </div>
    );
  }
  return (
    <div className="form">
      <pre className="code error-log">{it.payload.reason}</pre>
      <label>{blocked ? "Your reply" : "Note for the retry (optional)"}<textarea rows={2} value={text} onChange={(e) => setText(e.target.value)} /></label>
      <div className="row">
        {blocked
          ? <button disabled={busy || !text} onClick={() => onSubmit({ action: "message", text })}>Send reply</button>
          : <button disabled={busy} onClick={() => onSubmit({ action: "retry", text })}>Retry</button>}
        {!narrow && <TakeOverLink taskId={it.task_id} />}
        <button className="danger" disabled={busy} onClick={() => onSubmit({ action: "reject" })}>Reject task</button>
      </div>
    </div>
  );
}

/** "Take over", or a disabled button saying which capability the task's agent lacks (T42). */
function TakeOverLink({ taskId }: { taskId: string }) {
  const snap = live.snapshot;
  const agent = snap?.tasks.find((t) => t.id === taskId)?.agent ?? "";
  const why = missingWhy(snap?.agent_capabilities?.[agent], "takeover", agent);
  if (why) return <button className="quiet" disabled title={why}>Take over</button>;
  return <a className="button quiet" href={`#/task/${taskId}/terminal`}>Take over</a>;
}
