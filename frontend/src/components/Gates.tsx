// The four kinds of evidence (T20): task gate, integration gate, reviewer and human acceptance, shown apart rather
// than folded into one "done". Board badges, the task page panel, and the list of failed integration candidates.
import { useEffect, useState, type ReactNode } from "react";
import { api, token } from "../api";
import type { Candidate, GateState, Gates, IntegrationOverview } from "../types";
import { TaskLink } from "./bits";

const GATE_NAME = { task: "Task gate", integration: "Integration gate", review: "Reviewer", human: "Human acceptance" } as const;
const SHORT = { task: "task", integration: "integration", review: "review", human: "human" } as const;
const WHAT = {
  task: "Rebase, write scope, gate commands and acceptance command checks, on the task's own commit.",
  integration: "The integration commands, on a candidate: main plus this task (and maybe others queued with it).",
  review: "An independent reviewer agent read the task's diff.",
  human: "A person's verdict on the task's human acceptance checks.",
} as const;
const STATE_WORD: Record<GateState, string> = {
  off: "Off", none: "Not run yet", queued: "Queued", held: "Held for you", running: "Running", passed: "Passed",
  failed: "Failed", pending: "Awaiting you", skipped: "Skipped",
};
type GateKey = keyof typeof GATE_NAME;
const KEYS: GateKey[] = ["task", "integration", "review", "human"];

function tone(s: GateState): string {
  if (s === "passed") return "passed";
  if (s === "failed") return "failed";
  if (s === "pending" || s === "held" || s === "queued" || s === "running") return "pending";
  return "idle";
}

function short(sha?: string): string { return sha ? sha.slice(0, 10) : ""; }

function withToken(url: string): string {
  const t = token();
  return t ? `${url}?token=${encodeURIComponent(t)}` : url;
}

export function candidateFileUrl(opId: string, name: string): string {
  return withToken(`/api/integration/${encodeURIComponent(opId)}/files/${encodeURIComponent(name)}`);
}

function evidenceLogUrl(taskId: string, id: number): string {
  return withToken(`/api/tasks/${taskId}/evidence/${id}/log`);
}

function detail(key: GateKey, g: Gates): string {
  const x = g[key];
  if (key === "integration") {
    const i = g.integration;
    if (i.state === "queued") return `position ${i.position}${i.paused ? ", queue paused" : ""}`;
    if (i.state === "running" && i.op_id) return `${i.op_id}${i.step ? ` · ${i.step.toLowerCase()}` : ""}`;
    if (i.state === "skipped") return "landed without a candidate";
  }
  if (key === "task" && g.task.state === "failed" && g.task.stage) return `at ${g.task.stage}`;
  if (key === "human" && g.human.total) return `${g.human.ok ?? 0}/${g.human.total}`;
  return x.state === "off" ? "does not apply" : "";
}

/** Board: one small badge per gate that applies. */
export function GateBadges({ gates }: { gates?: Gates }) {
  if (!gates) return null;
  const shown = KEYS.filter((k) => gates[k].state !== "off");
  if (!shown.length) return null;
  const failedCands = gates.integration.failed_candidates?.length ?? 0;
  return (
    <span className="gate-badges">
      {shown.map((k) => {
        const s = gates[k].state;
        const d = detail(k, gates);
        return (
          <span key={k} className={`gate-badge gt-${tone(s)}`} title={`${GATE_NAME[k]}: ${STATE_WORD[s]}${d ? ` (${d})` : ""}`}>
            {SHORT[k]} {s === "passed" ? "✓" : s === "failed" ? "✗" : s === "none" ? "·" : s === "skipped" ? "–" : "…"}
          </span>
        );
      })}
      {failedCands > 0 && <span className="gate-badge gt-idle" title={`${failedCands} failed integration candidate(s) kept`}>
        {failedCands} failed candidate{failedCands > 1 ? "s" : ""}</span>}
    </span>
  );
}

/** Task page: the four kinds of evidence side by side, with what stands behind each verdict. */
export function GatesPanel({ taskId, gates }: { taskId: string; gates?: Gates }) {
  if (!gates) return null;
  const t = gates.task, i = gates.integration, r = gates.review, h = gates.human;
  const cands = (i.failed_candidates ?? []).filter((c): c is Candidate => typeof c !== "string");
  return (
    <section className="gates">
      <h3>Evidence <span className="muted">four separate verdicts; a task is done only after it has landed</span></h3>
      <ul className="gate-grid">
        {KEYS.map((k) => {
          const s = gates[k].state;
          const d = detail(k, gates);
          return (
            <li key={k} className={`gate gt-${tone(s)}`}>
              <div className="gate-head"><strong>{GATE_NAME[k]}</strong><span className="gate-state">{STATE_WORD[s]}</span></div>
              <p className="gate-what muted">{WHAT[k]}</p>
              {d && <p className="gate-detail">{d}</p>}
              {k === "task" && t.sha && (
                <p className="gate-detail">{t.state === "passed" ? "Passed" : "Checked"} on <code title={t.sha}>{short(t.sha)}</code>
                  {t.landed_sha && t.landed_sha !== t.sha && <> (landed as <code title={t.landed_sha}>{short(t.landed_sha)}</code>
                    {t.evidence_applies === true ? ", same patch" : t.evidence_applies === false ? <span className="warn">, patch differs</span> : ""})</>}
                </p>
              )}
              {k === "task" && t.error && <details><summary>Why it failed</summary><pre className="code">{t.error}</pre></details>}
              {k === "integration" && i.candidate_sha && (
                <p className="gate-detail">{i.op_id && <>Candidate <code>{i.op_id}</code> </>}at <code title={i.candidate_sha}>{short(i.candidate_sha)}</code>
                  {i.batch_size && i.batch_size > 1 ? ` (${i.batch_size} tasks)` : ""}</p>
              )}
              {k === "integration" && (i.checks ?? []).length > 0 && (
                <ul className="gate-checks">{i.checks!.map((c) => (
                  <li key={c.evidence_id}><span className={`gate-check cs-${c.status}`}>{c.status.replace("_", " ")}</span>{" "}
                    <code>{c.command}</code>{c.exit_code != null && <span className="muted"> exit {c.exit_code}</span>}{" "}
                    <a href={evidenceLogUrl(taskId, c.evidence_id)} target="_blank" rel="noreferrer" title={c.log_path || "inline output"}>log</a></li>
                ))}</ul>
              )}
              {k === "review" && r.note && <p className="gate-detail warn">{r.note}</p>}
              {k === "review" && r.comments && <details open={r.state === "failed"}><summary>Reviewer's comments</summary><pre className="code">{r.comments}</pre></details>}
              {k === "human" && (h.checks ?? []).length > 0 && (
                <p className="gate-detail">{h.checks!.map((c) => <span key={c.id} className="gate-human"><code>{c.id}</code> {c.state.replace("_", " ")}</span>)}
                  {h.waived ? <span className="muted"> · {h.waived} waived</span> : null}</p>
              )}
            </li>
          );
        })}
      </ul>
      {cands.length > 0 && <><h4>Failed integration candidates with this task</h4><CandidateList candidates={cands} current={taskId} /></>}
    </section>
  );
}

/** Failed candidates: tasks, failing checks, the kept branch, the logs and the command to inspect it. */
export function CandidateList({ candidates, current }: { candidates: Candidate[]; current?: string }) {
  return (
    <ul className="candidates">
      {candidates.map((c) => (
        <li key={c.id} className="candidate">
          <div className="check-line">
            <code className="check-id">{c.id}</code>
            <span className="gate-state gt-failed">{c.state.replace("FAILED_", "").replace("_", " ").toLowerCase()}</span>
            <span>main <code title={c.main}>{short(c.main)}</code> + {c.tasks.map((t, n) => <span key={t.task_id}>{n > 0 && ", "}
              {t.task_id === current ? <strong>{t.task_id}</strong> : <TaskLink id={t.task_id} />}
              <span className="muted"> ({t.status})</span></span>)}</span>
            {c.finished_at && <span className="muted">{new Date(c.finished_at * 1000).toLocaleString()}</span>}
          </div>
          {(c.failing ?? []).length > 0 && (
            <ul className="gate-checks">{c.failing!.map((f) => (
              <li key={f.check_id}><span className="gate-check cs-failed">{f.status.replace("_", " ")}</span> <code>{f.command}</code></li>
            ))}</ul>
          )}
          <div className="check-ev muted">
            Branch <code>{c.branch}</code>{c.branch_exists === false && " (pruned)"}
            {(c.files ?? []).length > 0 && <> · logs in <code>{c.log_dir}</code>: {c.files!.map((f, n) => <span key={f}>{n > 0 && ", "}
              <a href={candidateFileUrl(c.id, f)} target="_blank" rel="noreferrer">{f}</a></span>)}</>}
          </div>
          {c.inspect && <div className="check-ev">Inspect it in a scratch worktree: <code className="copyable">{c.inspect}</code></div>}
        </li>
      ))}
    </ul>
  );
}

/** Board: the integration stage (queue and failed candidates), shown when it is on or has failures to look at. */
export function IntegrationPanel({ failed, enabled, queued }: { failed: number; enabled: boolean; queued: number }) {
  const [open, setOpen] = useState(false);
  const [data, setData] = useState<IntegrationOverview | null>(null);
  const [err, setErr] = useState("");
  useEffect(() => {
    if (!open) return;
    api.get<IntegrationOverview>("/api/integration").then((x) => { setData(x); setErr(""); }).catch((e) => setErr(String(e.message)));
  }, [open, failed, queued]);
  if (!enabled && failed === 0) return null;
  return (
    <section className="integration-panel">
      <button className="link" onClick={() => setOpen(!open)} aria-expanded={open}>
        Integration gate: {enabled ? `${queued} queued` : "off"} · {failed} failed candidate{failed === 1 ? "" : "s"} kept
      </button>
      {open && err && <p className="error-text">{err}</p>}
      {open && data && (
        <div>
          <p className="muted">
            {data.enabled ? <>Runs {data.commands.map((c) => <code key={c}>{c}</code>).reduce<ReactNode[]>((a, x) => a.length ? [...a, ", ", x] : [x], [])} on
              main + up to {data.batch_max} task{data.batch_max > 1 ? "s" : ""}; a failed batch is {data.on_batch_failure === "ask" ? "held for you" : "split and retried one by one"}.</> : "The integration stage is off."}
            {" "}Failed candidates are kept {data.keep_days} days (the newest {data.keep_failed} always); <code>workgang integration prune</code> cleans up.
            {data.paused && <span className="warn"> The queue is paused: main itself fails its integration checks.</span>}
          </p>
          {data.queue.length > 0 && <p>Queue: {data.queue.map((q, n) => <span key={q.task_id}>{n > 0 && " → "}<TaskLink id={q.task_id} /></span>)}</p>}
          {data.open && <p>Checking candidate <code>{data.open.id}</code> ({data.open.state.toLowerCase()}) with {data.open.tasks.map((t) => t.task_id).join(", ")}</p>}
          {data.failed.length ? <CandidateList candidates={data.failed} /> : <p className="empty">No failed candidates kept.</p>}
        </div>
      )}
    </section>
  );
}
