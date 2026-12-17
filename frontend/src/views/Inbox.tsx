import { useEffect, useState } from "react";
import { api } from "../api";
import { live, useLiveMessages } from "../live";
import type { InboxItem } from "../types";
import { QuestionDeck } from "../components/QuestionDeck";
import { KindTag, TaskLink, ago } from "../components/bits";
import { Markdown } from "../components/Markdown";

export function Inbox() {
  const [items, setItems] = useState<InboxItem[] | null>(null);
  const [err, setErr] = useState("");
  const load = () => api.get<InboxItem[]>("/api/inbox").then(setItems).catch((e) => setErr(String(e.message)));
  useEffect(() => { load(); }, []);
  useLiveMessages((m) => { if (m.type === "inbox") load(); });

  if (err) return <p className="error-text">{err}</p>;
  if (!items) return <p className="muted">Loading…</p>;
  return (
    <div className="inbox">
      <h2>Inbox</h2>
      {items.length === 0 && <p className="empty">Nothing needs you. In unattended mode, anything that needs you collects here.</p>}
      {[...items].sort((a, b) => Number(!!b.payload?.live) - Number(!!a.payload?.live)).map((it) => <Item key={it.id} it={it} onDone={() => { load(); live.scheduleRefresh(0); }} />)}
    </div>
  );
}

export function Item({ it, onDone }: { it: InboxItem; onDone: () => void }) {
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
  return (
    <article className={`item item-${it.type}`}>
      <header>
        <span className="item-type">{heading[it.type]}</span>
        {it.task && <><TaskLink id={it.task.id} /> <span className="item-task">{it.task.title}</span> <KindTag kind={it.task.kind} /></>}
        <span className="muted right">{ago(it.created_at)}</span>
      </header>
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
