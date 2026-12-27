// Acceptance checks (T17): the board badge and the task page panel, from evidence (T15) and waivers (T16).
import { useState } from "react";
import { api } from "../api";
import type { AcceptanceCheckView, AcceptanceReport, AcceptanceSummary, CheckState } from "../types";

const STATE_LABEL: Record<CheckState, string> = {
  passed: "Passed", failed: "Failed", timed_out: "Timed out", error: "Could not run", stale: "Stale",
  none: "Not run yet", waived: "Waived", awaiting_human: "Awaiting you",
};

function stateLabel(c: AcceptanceCheckView): string {
  if (c.kind === "review" && c.state === "none") return "Advisory";
  if (c.kind === "human" && c.state === "none") return "Pending";
  return STATE_LABEL[c.state] ?? c.state;
}

function when(ts: number | null | undefined): string {
  return ts ? new Date(ts * 1000).toLocaleString() : "";
}

// a plain link: the session cookie lets it read, and no key or token goes into the URL (or history)
function logUrl(taskId: string, evidenceId: number): string {
  return `/api/tasks/${taskId}/evidence/${evidenceId}/log`;
}

/** Board badge: required checks passing (or waived) out of all required ones, coloured by the overall state. */
export function ChecksBadge({ s }: { s?: AcceptanceSummary | null }) {
  if (!s) return null;
  const parts = [`${s.required_ok}/${s.required} required checks passing or waived`];
  if (s.failed) parts.push(`${s.failed} failed`);
  if (s.waived) parts.push(`${s.waived} waived`);
  if (s.awaiting_human) parts.push(`${s.awaiting_human} awaiting your verdict`);
  if (s.advisory) parts.push(`${s.advisory} advisory`);
  return (
    <span className={`checks-badge cb-${s.state}`} title={`Acceptance: ${parts.join(", ")}`}>
      checks {s.required_ok}/{s.required}{s.waived > 0 ? ` · ${s.waived} waived` : ""}{s.awaiting_human > 0 ? " · you" : ""}
    </span>
  );
}

/** The task page's list of checks: state, tested SHA, exit code, time, output tail, log link, waiver (who, why). */
export function AcceptancePanel({ taskId, report, onChanged }: { taskId: string; report: AcceptanceReport; onChanged: () => void }) {
  if (report.checks.length === 0) return null;
  const s = report.summary;
  return (
    <section className="acceptance">
      <h3>Acceptance checks {s && <span className={`checks-state cb-${s.state}`}>{s.state}</span>}
        {report.head && <span className="muted"> evidence must match <code title={report.head}>{report.head.slice(0, 10)}</code></span>}</h3>
      <ul className="checks">
        {report.checks.map((c) => <CheckRow key={c.id} taskId={taskId} c={c} onChanged={onChanged} />)}
      </ul>
    </section>
  );
}

function CheckRow({ taskId, c, onChanged }: { taskId: string; c: AcceptanceCheckView; onChanged: () => void }) {
  const [waiving, setWaiving] = useState(false);
  const [reason, setReason] = useState("");
  const [err, setErr] = useState("");
  const ev = c.evidence;
  const canWaive = c.kind !== "review" && !c.waiver && c.state !== "passed";
  const waive = async () => {
    try {
      await api.post(`/api/tasks/${taskId}/checks/${encodeURIComponent(c.id)}/waive`, { reason });
      setWaiving(false); setReason(""); setErr(""); onChanged();
    } catch (e) { setErr(String((e as Error).message)); }
  };
  return (
    <li className={`check co-${c.outcome} cs-${c.state}`}>
      <div className="check-line">
        <span className="check-state">{stateLabel(c)}</span>
        <code className="check-id">{c.id}</code>
        <span className="muted">{c.kind}{c.required ? "" : " · optional"}</span>
        {c.description && <span>{c.description}</span>}
        {c.inbox_id != null && <a href="#/inbox">answer in the inbox (#{c.inbox_id})</a>}
        {canWaive && !waiving && <button className="link" onClick={() => setWaiving(true)}>Waive…</button>}
      </div>
      {c.command && <code className="check-cmd">$ {c.command}</code>}
      {ev && (
        <div className="check-ev muted">
          {ev.stale ? "Last tested " : c.kind === "command" ? "Tested " : "Recorded on "}
          {ev.sha ? <code title={ev.sha}>{ev.sha.slice(0, 10)}</code> : "no commit"}
          {ev.exit_code != null && <> · exit {ev.exit_code}</>}
          {ev.finished_at != null && <> · {when(ev.finished_at)}</>}
          {ev.duration_s != null && c.kind === "command" && <> · {ev.duration_s.toFixed(1)} s</>}
          {ev.by && <> · by {ev.by}{ev.note ? `: ${ev.note}` : ""}</>}
          {ev.stale && <> · <span className="warn">the branch or the check changed since</span></>}
          {(ev.log_path || ev.output) && <> · <a href={logUrl(taskId, ev.id)} target="_blank" rel="noreferrer"
            title={ev.log_path || "inline output"}>{ev.log_path ? "full log" : "output"}</a></>}
        </div>
      )}
      {ev && c.kind === "command" && ev.output.trim() && (
        <details open={c.outcome === "failed" && !ev.stale}>
          <summary>Output{ev.output_truncated ? " (tail)" : ""}</summary>
          <pre className="code">{ev.output}</pre>
        </details>
      )}
      {c.waiver && (
        <div className="check-waiver">Waived by <strong>{c.waiver.by || "someone"}</strong>
          {c.waiver.at ? <span className="muted"> on {when(c.waiver.at)}</span> : null}: {c.waiver.reason}</div>
      )}
      {waiving && (
        <form className="row wrap check-waive" onSubmit={(e) => { e.preventDefault(); if (reason.trim()) waive(); }}>
          <input value={reason} onChange={(e) => setReason(e.target.value)} placeholder="Why is it fine to skip this check? (goes to decisions.md)" required autoFocus />
          <button type="submit">Waive</button>
          <button type="button" className="quiet" onClick={() => setWaiving(false)}>Cancel</button>
        </form>
      )}
      {err && <p className="error-text">{err}</p>}
    </li>
  );
}
