// Backend capabilities (T40 declares them, T42 shows them): unavailable features are greyed out with a tooltip that
// names the missing capability, instead of the UI silently doing something weaker.
import type { AgentsReport, Capabilities, CapabilityGap } from "../types";

/** The tooltip for a feature that needs `capability`, or "" when the backend has it (or is unknown). */
export function missingWhy(caps: Capabilities | null | undefined, capability: string, agent: string): string {
  const gap = caps?.unavailable.find((g) => g.capability === capability);
  if (!gap) return "";
  return `Unavailable: ${agentLabel(agent)} lacks the \`${capability}\` capability (${gap.value}). ${gap.effect.replace(/`/g, "")}`;
}

export function agentLabel(agent: string, fallback = "the default agent"): string {
  return agent ? `agent ${agent}` : fallback;
}

function gapTitle(g: CapabilityGap): string {
  return `${g.capability} (${g.value}): ${g.meaning}. Without it: ${g.effect.replace(/`/g, "")}`;
}

/** One line under "Runs on": the features this task's backend doesn't have, each with its consequence. */
export function CapabilityStrip({ caps, agent }: { caps: Capabilities | null | undefined; agent: string }) {
  if (caps === undefined) return null;
  if (caps === null) return <div className="cap-strip"><span className="warn">Unknown agent “{agent}”: its sessions fail to start.</span></div>;
  if (!caps.unavailable.length) return null;
  return (
    <div className="cap-strip" aria-label="Unavailable features">
      <span className="muted">Not available with {agentLabel(agent)}:</span>
      {caps.unavailable.map((g) => <span key={g.capability} className="cap-off" title={gapTitle(g)}>{g.capability}</span>)}
    </div>
  );
}

function cellText(v: unknown): string {
  if (typeof v === "boolean") return v ? "yes" : "no";
  if (Array.isArray(v)) return v.length ? (v.length > 2 ? `${v[0]}–${v[v.length - 1]}` : v.join(", ")) : "none";
  return String(v);
}

/** Settings: every configured agent against every capability; limited cells are greyed with the consequence. */
export function CapabilityMatrix({ report }: { report: AgentsReport }) {
  const names = Object.keys(report.fields);
  return (
    <>
      <table className="table cap-matrix">
        <thead><tr><th>Capability</th>{report.agents.map((a) => (
          <th key={a.name}>{a.name}{a.default && <span className="muted"> (default)</span>}
            {report.reviewer.on && report.reviewer.name === a.name && <span className="muted"> (reviewer)</span>}</th>
        ))}</tr></thead>
        <tbody>{names.map((n) => (
          <tr key={n}>
            <td title={report.fields[n].meaning}><code>{n}</code></td>
            {report.agents.map((a) => {
              if (!a.capabilities) return <td key={a.name} className="warn">{a.error || "unavailable"}</td>;
              const gap = a.capabilities.unavailable.find((g) => g.capability === n);
              const v = cellText((a.capabilities as unknown as Record<string, unknown>)[n]);
              return gap
                ? <td key={a.name} className="cap-off-cell" title={`Without it: ${gap.effect.replace(/`/g, "")}`}>{v}</td>
                : <td key={a.name}>{v}</td>;
            })}
          </tr>
        ))}</tbody>
      </table>
      {report.reviewer.error && <p className="warn">{report.reviewer.error}</p>}
      <p className="muted">Greyed cells are features the agent lacks or only partly has; hover for what Workgang does instead.
        The full table is in docs/models-and-agents.md.</p>
    </>
  );
}
