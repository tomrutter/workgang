// The security profile a task's sessions run under (T35): paths, network, tools, environment variable names (never
// values), sandboxing and the grants in force. "Sandboxed" appears only when the server says a sandbox enforces it.
import type { SecurityView } from "../types";

function Codes({ items, empty }: { items: string[]; empty: string }) {
  if (!items.length) return <span className="muted">{empty}</span>;
  return <>{items.map((x, i) => <span key={x}>{i > 0 && " "}<code>{x}</code></span>)}</>;
}

function until(ts: number | null): string {
  return ts ? `until ${new Date(ts * 1000).toLocaleString()}` : "no expiry";
}

/** One line in the task header: the profile's name and whether a sandbox confines the session. */
export function SecurityChip({ sec, taskId }: { sec?: SecurityView; taskId: string }) {
  if (!sec) return null;
  return (
    <a className="muted" href={`#/task/${taskId}/security`} title={sec.sandbox_note}>
      {sec.profile} · {sec.sandboxed ? "sandboxed" : "not sandboxed"}
    </a>
  );
}

export function SecurityPanel({ sec, taskId }: { sec?: SecurityView; taskId: string }) {
  if (!sec) return <p className="empty">No security profile reported for this task.</p>;
  const agent = sec.agent ? `agent ${sec.agent}` : "the default agent";
  return (
    <div className="security">
      <p className="muted">What this task's sessions run under, as Workgang resolves it when it starts one (a session
        already running keeps the settings it started with).</p>
      <table className="table">
        <tbody>
          <tr><th>Profile</th><td><code>{sec.profile}</code> on {agent} ({sec.backend})
            {!sec.available && <span className="warn"> This profile isn't available in this version of Workgang.</span>}
            {sec.available && !sec.supported_by_agent && <span className="warn"> {agent} can't run under this profile, so its sessions fail to start.</span>}
          </td></tr>
          <tr><th>Sandboxed</th><td>{sec.sandboxed ? <strong>yes</strong> : <span className="warn">no</span>}
            <span className="muted"> {sec.sandbox_note}</span></td></tr>
          <tr><th>Reads</th><td>{sec.read.anywhere ? "anywhere" : <Codes items={sec.read.paths} empty="nothing" />}
            <span className="muted"> {sec.read.note}</span></td></tr>
          <tr><th>Writes</th><td>
            <Codes items={sec.write.paths} empty="nowhere" />
            {sec.write.scope.length > 0
              ? <div>write scope: <Codes items={sec.write.scope} empty="" />
                  {sec.write.always.length > 0 && <span className="muted"> (always allowed: {sec.write.always.join(", ")})</span>}</div>
              : <div className="muted">no write scope: anywhere in the worktree</div>}
            <div className="muted">{sec.write.note}</div>
          </td></tr>
          <tr><th>Network</th><td>{sec.network.tools ? "on" : <strong>off</strong>}
            <span className="muted"> {sec.network.note}</span></td></tr>
          <tr><th>Tools</th><td>
            {!sec.tools.checked && <div className="warn">{agent} doesn't let Workgang check tool calls one by one
              (tool gating: {sec.tool_gating}), so the allowlist and grants below don't apply to its sessions.</div>}
            <div>allowed: <Codes items={sec.tools.allow} empty="nothing beyond the built-ins" /></div>
            {sec.tools.unchecked.length > 0 && <div className="muted">run without a check: {sec.tools.unchecked.join(", ")}</div>}
            {sec.tools.off.length > 0 && <div>off: <Codes items={sec.tools.off} empty="" /></div>}
            {sec.always_refused.length > 0 && <div className="muted">always refused, whatever is granted: {sec.always_refused.join(", ")}</div>}
          </td></tr>
          <tr><th>Environment</th><td>
            <div className="muted">{sec.env.note}. Names only; values are never shown.</div>
            <Codes items={sec.env.names} empty="no variables" />
            {sec.env.missing.length > 0 && <div className="muted">listed but not set: {sec.env.missing.join(", ")}</div>}
          </td></tr>
          <tr><th>Grants in force</th><td>
            {sec.grants.length === 0 ? <span className="muted">none</span> : (
              <ul>{sec.grants.map((g) => (
                <li key={g.id}><code>{g.pattern}</code>{" "}
                  <span className="muted">#{g.id}, {g.once ? "one use" : `${g.scope}${g.scope_ref ? ` ${g.scope_ref}` : ""}`}
                    {g.kind ? `, ${g.kind} tasks` : ""}, {until(g.expires_at)}{g.granted_by ? `, by ${g.granted_by}` : ""}</span></li>
              ))}</ul>
            )}
            <div><a href={`#/permissions/active/${taskId}`}>Manage grants</a></div>
          </td></tr>
        </tbody>
      </table>
    </div>
  );
}
