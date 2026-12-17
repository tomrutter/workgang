import { useEffect, useState } from "react";
import { api } from "../api";
import { live, useLiveMessages } from "../live";
import type { InboxItem } from "../types";
import { QuestionDeck } from "../components/QuestionDeck";
import { KindTag, TaskLink, ago } from "../components/bits";
import { Markdown } from "../components/Markdown";

/** Live questions first, then urgent blockers, then the items holding up the most work, oldest first. */
function triageOrder(a: InboxItem, b: InboxItem): number {
  const live = Number(!!b.payload?.live) - Number(!!a.payload?.live);
  if (live) return live;
  const urgent = Number(!!b.triage?.urgent) - Number(!!a.triage?.urgent);
  if (urgent) return urgent;
  return (b.triage?.held_tasks || 0) - (a.triage?.held_tasks || 0) || a.id - b.id;
}

export function Inbox() {
  const [items, setItems] = useState<InboxItem[] | null>(null);
  const [err, setErr] = useState("");
  const [picked, setPicked] = useState<number[]>([]);
  const load = () => api.get<InboxItem[]>("/api/inbox").then(setItems).catch((e) => setErr(String(e.message)));
  useEffect(() => { load(); }, []);
  useLiveMessages((m) => { if (m.type === "inbox" || m.type === "inbox_links" || m.type === "inbox_escalated") load(); });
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
          onLink={(other) => link([it.id, other])} />
      ))}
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

export function Item({ it, onDone, picked, onPick, onLink }: {
  it: InboxItem; onDone: () => void; picked?: boolean; onPick?: () => void; onLink?: (other: number) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const respond = async (body: unknown) => {
    setBusy(true);
    setErr("");
    try { await api.post(`/api/inbox/${it.id}/respond`, body); onDone(); }
    catch (e) { setErr(String((e as Error).message)); }
    finally { setBusy(false); }
  };
  const heading: Record<InboxItem["type"], string> = {
    question: it.payload?.live ? "Claude is asking" : "Questions",
    review: "Review requested",
    permission: "Permission requested",
    external: "Waiting for external data",
    error: it.payload?.kind === "blocked" ? "Blocked" : it.payload?.kind === "budget" ? "Spending cap reached" : "Failed",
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
        <span className="muted">#{it.id}</span>
        {it.task && <><TaskLink id={it.task.id} /> <span className="item-task">{it.task.title}</span> <KindTag kind={it.task.kind} /></>}
        <span className="muted right">{ago(it.created_at)}</span>
      </header>
      <Triage it={it} onLink={onLink} onUnlink={unlink} />
      {it.type === "question" && <QuestionDeck payload={it.payload} busy={busy} onSubmit={respond} />}
      {it.type === "review" && <ReviewBox it={it} busy={busy} onSubmit={respond} />}
      {it.type === "permission" && <PermissionBox payload={it.payload} busy={busy} onSubmit={respond} />}
      {it.type === "external" && <ExternalBox payload={it.payload} busy={busy} onSubmit={respond} />}
      {it.type === "error" && <ErrorBox it={it} busy={busy} onSubmit={respond} />}
      {err && <p className="error-text">{err}</p>}
    </article>
  );
}

function ReviewBox({ it, busy, onSubmit }: { it: InboxItem; busy: boolean; onSubmit: (b: unknown) => void }) {
  const [text, setText] = useState("");
  return (
    <div className="form">
      <p>{it.payload.summary || "A document is ready for your review."} <code>{it.payload.path}</code></p>
      {it.payload.drafts?.length > 0 && <p className="muted">Approving also activates {it.payload.drafts.length} proposed tasks: {it.payload.drafts.join(", ")}.</p>}
      <p><a href={`#/task/${it.task_id}/review`}>Open the document to read and comment</a></p>
      <label>Overall comment<textarea rows={2} value={text} onChange={(e) => setText(e.target.value)} /></label>
      <div className="row">
        <button disabled={busy} onClick={() => onSubmit({ verdict: "approve", text })}>Approve</button>
        <button className="quiet" disabled={busy} onClick={() => onSubmit({ verdict: "changes", text })}>Request changes</button>
        <button className="danger" disabled={busy} onClick={() => onSubmit({ verdict: "reject", text })}>Reject</button>
      </div>
    </div>
  );
}

function PermissionBox({ payload, busy, onSubmit }: { payload: any; busy: boolean; onSubmit: (b: unknown) => void }) {
  const [pattern, setPattern] = useState<string>(payload.scope ? payload.suggest_scope : payload.suggest || "");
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
  return (
    <div className="form">
      <p>The session wants to run:</p>
      <pre className="code">{payload.describe}</pre>
      <p className="muted">{payload.reason}</p>
      <label>Pattern to allow<input value={pattern} onChange={(e) => setPattern(e.target.value)} /></label>
      <div className="row">
        <button disabled={busy} onClick={() => onSubmit({ decision: "once", pattern })}>Allow for this task</button>
        <button className="quiet" disabled={busy} onClick={() => onSubmit({ decision: "always", pattern })}>Always allow for this kind</button>
        <button className="danger" disabled={busy} onClick={() => onSubmit({ decision: "deny" })}>Deny</button>
      </div>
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

function ErrorBox({ it, busy, onSubmit }: { it: InboxItem; busy: boolean; onSubmit: (b: unknown) => void }) {
  const [text, setText] = useState("");
  const blocked = it.payload.kind === "blocked";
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
        <a className="button quiet" href={`#/task/${it.task_id}/terminal`}>Take over</a>
        <button className="danger" disabled={busy} onClick={() => onSubmit({ action: "reject" })}>Reject task</button>
      </div>
    </div>
  );
}
