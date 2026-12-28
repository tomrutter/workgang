import type { CostLabel, CostSource } from "../types";
import { money } from "./bits";

/** Where a cost figure came from (T43/T44). "mixed" is an aggregate of several; "none" means nothing has finished. */
export const SOURCE_TAG: Record<CostSource, string> = {
  reported: "reported", estimated: "estimate", unavailable: "unknown", local: "local", mixed: "mixed", none: "",
};

export const SOURCE_HELP: Record<CostSource, string> = {
  reported: "Reported by the agent (for Claude Code, its own cost figure). Your provider's bill may still differ.",
  estimated: "Workgang's estimate from the tokens the agent reported, at its bundled list prices. Your provider may charge differently.",
  unavailable: "Unknown: the agent reported no cost and Workgang couldn't estimate one. Not counted as $0; dollar caps charge it at the run's allowance.",
  local: "A local model: Workgang records $0 and dollar caps don't apply. That isn't evidence the compute was free.",
  mixed: "Made of figures from more than one source.",
  none: "",
};

const ORDER: CostSource[] = ["reported", "estimated", "local", "unavailable"];
const NAME: Record<string, string> = { reported: "Reported", estimated: "Estimated", local: "Local", unavailable: "Unknown" };

/** The tooltip for a labelled figure: what its source means, the split by source, and what it leaves out. */
export function costTitle(l: Partial<CostLabel> | null | undefined): string {
  const src = (l?.cost_source || "none") as CostSource;
  const lines: string[] = [];
  if (SOURCE_HELP[src]) lines.push(SOURCE_HELP[src]);
  const parts = Object.entries(l?.cost_sources || {}).sort((a, b) => ORDER.indexOf(a[0] as CostSource) - ORDER.indexOf(b[0] as CostSource));
  if (src === "mixed" && parts.length) {
    lines.push(parts.map(([k, v]) => (k === "unavailable" ? "Unknown (not included)" : `${NAME[k] || k} ${money(v)}`)).join(" · "));
  }
  const unknown = l?.unavailable_runs || 0;
  if (unknown && src !== "unavailable") lines.push(`${unknown} run${unknown === 1 ? "" : "s"} of unknown cost not included.`);
  const going = l?.running_runs || 0;
  if (going) lines.push(`${going} run${going === 1 ? "" : "s"} still going; ${going === 1 ? "its" : "their"} cost counts when ${going === 1 ? "it ends" : "they end"}.`);
  return lines.join("\n");
}

/**
 * A dollar figure with its source: "$0.42 reported", "≈$0.42 estimate", "unknown", "$0.00 local", "$1.10 mixed".
 * Figures without a label (older servers, nothing finished yet) show as plain money.
 */
export function Cost({ usd, label, compact = false, note }: {
  usd: number | null | undefined; label?: Partial<CostLabel> | null; compact?: boolean; note?: string;
}) {
  const src = (label?.cost_source || "none") as CostSource;
  const unknown = label?.unavailable_runs || 0;
  const title = [costTitle(label), note].filter(Boolean).join("\n") || undefined;
  if (src === "unavailable" && !usd) {
    return <span className="cost cost-unavailable" title={title}>{compact ? "cost unknown" : "unknown"}</span>;
  }
  const figure = `${src === "estimated" ? "≈" : ""}${money(usd || 0)}`;
  return (
    <span className={`cost cost-${src}`} title={title}>
      {figure}
      {SOURCE_TAG[src] && src !== "unavailable" && <small className="cost-src">{SOURCE_TAG[src]}</small>}
      {unknown > 0 && src !== "unavailable" && <small className="cost-src cost-plus">+{unknown} unknown</small>}
    </span>
  );
}

/** A key to the four labels, for pages that show many figures. */
export function CostLegend() {
  return (
    <dl className="cost-legend">
      {ORDER.map((s) => (
        <div key={s}><dt><span className={`cost cost-${s}`}><small className="cost-src">{SOURCE_TAG[s]}</small></span></dt><dd>{SOURCE_HELP[s]}</dd></div>
      ))}
    </dl>
  );
}
