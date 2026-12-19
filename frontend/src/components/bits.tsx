import { useEffect, useState, type ReactNode } from "react";
import type { Kind, ScheduleReason, Status } from "../types";

export const STATUS_LABEL: Record<Status, string> = {
  draft: "Draft",
  blocked: "Blocked",
  ready: "Ready",
  running: "Running",
  needs_input: "Needs you",
  waiting_external: "Waiting on data",
  merging: "Merging",
  pr_open: "PR open",
  done: "Done",
  rejected: "Rejected",
  error: "Error",
  cancelled: "Cancelled",
};

export const KIND_LABEL: Record<Kind, string> = {
  plan: "Plan",
  build: "Build",
  grill: "Grill",
  review: "Review",
  external: "External",
};

export function StatusMark({ status }: { status: Status }) {
  return (
    <span className={`status status-${status}`}>
      <span className="lamp" aria-hidden />
      {STATUS_LABEL[status]}
    </span>
  );
}

export function KindTag({ kind }: { kind: Kind }) {
  return <span className={`kind kind-${kind}`}>{KIND_LABEL[kind]}</span>;
}

export function ago(ts: number): string {
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return new Date(ts * 1000).toLocaleDateString();
}

export function money(x: number): string {
  return x < 0.01 && x > 0 ? "<$0.01" : `$${x.toFixed(2)}`;
}

/** Hash router: #/task/T3 → ["task", "T3"] */
export function useRoute(): string[] {
  const read = () => window.location.hash.replace(/^#\/?/, "").split("/").filter(Boolean);
  const [route, setRoute] = useState(read);
  useEffect(() => {
    const on = () => setRoute(read());
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  return route;
}

export function go(path: string) {
  window.location.hash = `#/${path}`;
}

export function TaskLink({ id, children }: { id: string; children?: ReactNode }) {
  return <a href={`#/task/${id}`} className="tid">{children ?? id}</a>;
}

/** Compact write-scope chips; dimmed when inherited from the plan. */
export function ScopeChips({ scope, inherited, max = 2 }: { scope?: string[]; inherited?: boolean; max?: number }) {
  if (!scope || scope.length === 0) return null;
  const shown = scope.slice(0, max);
  return (
    <span className={`scope ${inherited ? "inherited" : ""}`} title={`Write scope${inherited ? " (plan default)" : ""}:\n${scope.join("\n")}`}>
      {shown.map((p) => <code key={p} className="scope-chip">{p.replace(/\/\*\*$/, "/")}</code>)}
      {scope.length > max && <span className="scope-more">+{scope.length - max}</span>}
    </span>
  );
}

export function Toast({ text, onDone }: { text: string; onDone: () => void }) {
  useEffect(() => {
    const t = window.setTimeout(onDone, 3500);
    return () => window.clearTimeout(t);
  }, [text, onDone]);
  return <div className="toast" role="status">{text}</div>;
}

/** A task's scheduling reason: why it is not running. Hidden for finished tasks unless `all`. */
export function WhyNot({ reason, all = false }: { reason?: ScheduleReason | null; all?: boolean }) {
  if (!reason || (!all && reason.rule === "finished")) return null;
  return (
    <span className={`why why-${reason.rule}`} title={`${reason.label} (${reason.rule})`}>
      {reason.text}
    </span>
  );
}

/** Phone-sized screen (matches the 760 px breakpoint in styles.css). */
export const NARROW_QUERY = "(max-width: 760px)";

export function useNarrow(): boolean {
  const mq = typeof window !== "undefined" && window.matchMedia ? window.matchMedia(NARROW_QUERY) : null;
  const [narrow, setNarrow] = useState(() => !!mq?.matches);
  useEffect(() => {
    if (!mq) return;
    const on = () => setNarrow(mq.matches);
    mq.addEventListener("change", on);
    return () => mq.removeEventListener("change", on);
  }, []);
  return narrow;
}

/** Shown on a phone in place of a view that only works on the computer running Workgang. */
export function DesktopOnly({ what, children }: { what: string; children?: ReactNode }) {
  return (
    <div className="desktop-only" role="note">
      <p><strong>{what} is only available on a computer.</strong> Open Workgang on the machine it runs on to use it.</p>
      {children}
    </div>
  );
}
