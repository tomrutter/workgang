export type Kind = "plan" | "build" | "grill" | "review" | "external";
export type Status =
  | "draft" | "blocked" | "ready" | "running" | "needs_input" | "waiting_external"
  | "merging" | "pr_open" | "done" | "rejected" | "error" | "cancelled";
export type Mode = "attended" | "unattended" | "paused";

/** Where a cost figure came from (T43/T44): one of the four run sources, "mixed" for an aggregate, "none" if nothing finished. */
export type CostSource = "reported" | "estimated" | "unavailable" | "local" | "mixed" | "none";

/** The label beside a cost figure made of runs (T44): its source, USD per source, unknown and still-running runs it leaves out. */
export interface CostLabel {
  cost_source: CostSource;
  cost_sources: Record<string, number>;
  unavailable_runs: number;
  running_runs: number;
}

export interface Task extends Partial<CostLabel> {
  id: string;
  plan_id: string;
  title: string;
  kind: Kind;
  status: Status;
  body: string;
  depends_on: string[];
  priority: number;
  estimate: number;
  session_id: string | null;
  outcome: string;
  fix_attempts: number;
  cost_usd: number;
  error: string;
  taken_over: boolean;
  pending_message: string;
  context_tokens: number;
  handoffs: number;
  live_question?: boolean;
  scope: string[];
  model: string;
  effort: string;
  agent: string;
  tier: number;
  pr_number: number;
  pr_url: string;
  effective_model?: string;
  effective_effort?: string;
  effective_scope?: string[];
  scope_inherited?: boolean;
  created_at: number;
  updated_at: number;
  needs_human: boolean;
  critical_path?: number;
  blocked_by_rejected?: string[];
  is_running?: boolean;
  schedule_reason?: ScheduleReason | null;
  acceptance?: AcceptanceCheck[];
  acceptance_warnings?: string[];
  /** Board badge (T17): present in the snapshot for tasks with acceptance checks. */
  acceptance_summary?: AcceptanceSummary | null;
  /** The four kinds of evidence (T20), short form; present once a task reached a gate or has a reviewer or human checks. */
  gates?: Gates;
}

/** One acceptance check as written in the task spec (T13/T14). */
export interface AcceptanceCheck { id: string; description: string; kind: "command" | "human" | "review"; command: string; required: boolean }

export type CheckState = "passed" | "failed" | "timed_out" | "error" | "stale" | "none" | "waived" | "awaiting_human";
export type CheckOutcome = "passed" | "failed" | "waived" | "pending" | "advisory";

/** The evidence behind a check's state (T15): a gate run, or a person's verdict (`by`, `note`). */
export interface CheckEvidence {
  id: number; status: string; sha: string; exit_code: number | null; started_at: number | null; finished_at: number | null;
  duration_s: number | null; op_id: string; session_id: string; command: string; output: string; output_truncated: boolean;
  log_path: string; log_bytes: number; stale: boolean; by: string; note?: string;
}

export interface CheckWaiver { id: number; by: string; reason: string; at: number | null; sha: string }

export interface AcceptanceCheckView extends AcceptanceCheck {
  version: string;
  state: CheckState;
  outcome: CheckOutcome;
  evidence: CheckEvidence | null;
  waiver: CheckWaiver | null;
  inbox_id: number | null;
  stale_runs: number;
}

export interface AcceptanceSummary {
  state: "passed" | "failed" | "pending";
  total: number; required: number; required_ok: number;
  passed: number; failed: number; waived: number; pending: number; advisory: number; awaiting_human: number;
}

export interface AcceptanceReport { head: string; checks: AcceptanceCheckView[]; summary: AcceptanceSummary | null }

/** Why a task is not running (absent while it runs). Rules are open-ended: show `text` for unknown ones. */
export interface ScheduleReason {
  rule: string;
  label: string;
  text: string;
  tasks: string[];
  inbox: number[];
  detail: Record<string, unknown>;
}

export interface Progress {
  done: number;
  total: number;
  fraction: number;
  counts: Record<string, number>;
}

export interface Goal { id: string; title: string; body: string; progress: Progress }
export interface Plan { id: string; goal_id: string; title: string; body: string; priority: number; scope: string[] }
export interface ScopedGate { name?: string; paths: string[]; commands: string[] }

export interface Snapshot {
  repo: string;
  mode: Mode;
  max_parallel: number;
  running: string[];
  capacity: string | null;
  reason_rules?: Record<string, string>;
  paused_until: number;
  spend_today: number;
  spend_total: number;
  spend_today_label?: CostLabel;   // T44
  spend_total_label?: CostLabel;
  warnings: string[];
  goals: Goal[];
  plans: Plan[];
  tasks: Task[];
  progress: Progress;
  inbox_count: number;
  handoff_context_tokens: number;
  scoped_gates: ScopedGate[];
  agent_capabilities?: Record<string, Capabilities | null>;
  integration?: { enabled: boolean; failed: number; queued: number; paused: boolean };   // T20   // by task agent ("" = the default backend; T42)
  caps: { mode: string; max_tasks: number; max_usd: number; used_tasks: number; used_usd: number; reached: string | null } | null;
  config: { gate: string[]; auth: string; auth_label: string; tracks_cost: boolean; daily_budget_usd: number; runner: string;
    land: "merge" | "pr"; reviewer: boolean; agents: string[]; tiers: string[]; notify: boolean };
}


/** One plan-lint finding (T21): errors block plan approval unless overridden. */
export interface LintFinding {
  rule: string;
  severity: "error" | "warning";
  message: string;
  task: string;
  related: string[];
  hint: string;
}

export interface LintReport { ok: boolean; errors: number; warnings: number; findings: LintFinding[] }

export interface InboxItem {
  id: number;
  task_id: string;
  type: "question" | "review" | "permission" | "external" | "error" | "check";
  payload: any;
  open: boolean;
  response: any;
  created_at: number;
  task?: { id: string; title: string; kind: Kind; status: Status } | null;
  /** Open items in GET /api/inbox: what the item holds up. */
  triage?: InboxTriage | null;
  /** Link group id (0 = not linked) and the other items in it. */
  link_group?: number;
  links?: number[];
  /** Open plan reviews (T23): the proposed tasks as they stand, to accept, edit or reject one by one. */
  draft_tasks?: DraftTask[];
}

export interface DraftTask {
  id: string;
  title: string;
  kind: Kind;
  status: Status;
  body: string;
  depends_on: string[];
  estimate: number;
  scope: string[];
}

/** One draft's part of an approving plan review response (T23); drafts not listed are accepted as proposed. */
export type DraftDecision =
  | { action: "accept" }
  | { action: "reject"; reason?: string }
  | { action: "edit"; fields: Partial<Pick<DraftTask, "title" | "body" | "depends_on" | "estimate" | "scope">> };

export interface InboxTriage {
  item: number;
  blocks: string[];        // tasks waiting on this item itself
  downstream: string[];    // tasks held up behind those, directly or transitively
  held_tasks: number;
  held_estimate: number;
  urgent: boolean;
  escalated_at?: number | null;
  link_group: number;
  links: number[];
  suggested_links: number[];
}

export interface TaskEvent { id: number; type: string; data: any; ts: number }

// One record of GET /api/tasks/<id>/timeline (the event log, review T2 section 7)
export interface TimelineEvent {
  id: number; v: number; ts: string; type: string; goal_id: string; plan_id: string; task_id: string | null;
  session_id: string; run_id: number; prev_state: string; new_state: string; actor: string; reason: string;
  op_id: string; commit_sha: string; payload: any; summary: string;
}

export interface Comment { id: number; quote: string; body: string; ts: number; resolved: boolean }

export interface TaskDetail {
  task: Task;
  events: TaskEvent[];
  inbox: InboxItem[];
  comments: Comment[];
  worktree: string | null;
  drafts: string[];
  grants: string[];
  runs: any[];
  commits: any[];
  notes: Note[];
  queued_mail: string[];
  schedule_reason?: ScheduleReason | null;
  acceptance?: AcceptanceReport | null;
  capabilities?: Capabilities | null;   // the task's agent backend (T42); null when the agent is unknown
  gates?: Gates;                        // full form (T20)
  security?: SecurityView;              // the profile its sessions run under (T35)
}

/** A grant in force for a task, as the security view lists it (T31 grants, T35). */
export interface SecurityGrant {
  id: number; pattern: string; tool: string; once: boolean; scope: string; scope_ref: string; kind: string;
  expires_at: number | null; granted_by: string; uses: number;
}

/** What a task's sessions run under (`profiles.effective`, T35). Environment variable names only, never values.
 * `sandboxed` is true only while an OS sandbox is actually enforcing. */
export interface SecurityView {
  profile: string;
  available: boolean;
  supported_by_agent: boolean;
  agent: string;
  backend: string;
  tool_gating: string;
  sandboxed: boolean;
  sandbox_note: string;
  read: { anywhere: boolean; paths: string[]; note: string };
  write: { paths: string[]; scope: string[]; always: string[]; shell_checked: boolean; note: string };
  network: { tools: boolean; setting: boolean; note: string };
  tools: { allow: string[]; unchecked: string[]; off: string[]; checked: boolean };
  env: { all: boolean; names: string[]; missing: string[]; note: string };
  grants: SecurityGrant[];
  always_refused: string[];
}

/** A gate's verdict (T20). off: does not apply; none: not run yet; skipped: the stage was on but the task landed
 * without a candidate (a docs-only change, say). */
export type GateState = "off" | "none" | "queued" | "held" | "running" | "passed" | "failed" | "pending" | "skipped";

export interface TaskGate {
  state: GateState; op_id?: string; sha?: string; stage?: string; landed_sha?: string;
  evidence_applies?: boolean | null; error?: string;
}

export interface IntegrationCheck {
  evidence_id: number; check_id: string; command: string; status: string; sha: string; exit_code: number | null;
  log_path: string; finished_at: number | null;
}

/** A failed integration candidate kept for inspection (T19 `workgang/int/M<n>` plus its logs). */
export interface Candidate {
  id: string; state: string; error_class: string; created_at: number; finished_at: number | null;
  main: string; candidate_sha: string; branch: string; log_dir: string;
  tasks: { task_id: string; position: number; status: string; validated_sha: string; tip_sha: string }[];
  branch_exists?: boolean; files?: string[]; candidate_json?: boolean; error?: string; inspect?: string;
  failing?: { check_id: string; command: string; status: string; log_path: string }[];
}

export interface IntegrationGate {
  state: GateState; enabled: boolean; op_id: string; candidate_sha: string; position: number; paused?: boolean;
  step?: string; batch_size?: number;
  /** Ids in the board's short form; full candidates on the task page. */
  failed_candidates: (string | Candidate)[];
  checks?: IntegrationCheck[];
}

export interface ReviewGate { state: GateState; at?: number; note?: string; comments?: string }

export interface HumanGate {
  state: GateState; total?: number; ok?: number; waived?: number; awaiting_human?: number;
  checks?: { id: string; state: string; required: boolean }[];
}

export interface Gates { task: TaskGate; integration: IntegrationGate; review: ReviewGate; human: HumanGate }

/** GET /api/integration (T20). */
export interface IntegrationOverview {
  enabled: boolean; commands: string[]; batch_max: number; on_batch_failure: string; keep_days: number;
  keep_failed: number; paused: boolean; verified_sha: string;
  queue: { task_id: string; position: number; validated_sha: string; single_only: boolean }[];
  held: string[]; open: Candidate | null; failed: Candidate[]; landed: number;
}

/** A feature a backend lacks or only partly has, with what Workgang does instead (T42). */
export interface CapabilityGap { capability: string; value: string; meaning: string; effect: string }

/** A backend's declared capabilities (T40 `Capabilities.as_dict`) plus its gaps. */
export interface Capabilities {
  resume: boolean; summarise: boolean; live_messages: "tool_boundary" | "turn_end" | "none"; live_questions: boolean;
  workgang_tools: "native" | "markers"; tool_gating: "per_call" | "none"; transcript: "structured" | "lines" | "final";
  interrupt: "graceful" | "kill"; usage: string[]; budget_enforcement: "backend" | "host" | "none"; reviewer: boolean;
  takeover: boolean; efforts: string[]; security_profiles: string[]; session_identity: "at_start" | "at_exit" | "none";
  model_selection: boolean; worktree: boolean;
  unavailable: CapabilityGap[];
}

export interface AgentInfo { name: string; key: string; profile: boolean; default: boolean; capabilities: Capabilities | null; error?: string }
export interface AgentsReport {
  default: string;
  reviewer: { name: string; on: boolean; error: string };
  agents: AgentInfo[];
  fields: Record<string, { meaning: string; effect: string }>;
}

export interface Note { id: number; task_id: string; plan_id: string; kind: string; text: string; ts: number }

export interface DoctorCheck { name: string; status: "ok" | "warn" | "fail"; detail: string; fix: string; lines?: string[] }

export interface LiveMessage { type: string; task_id: string | null; data: any; ts: number }

// One permission grant from GET /api/grants (T31); the Permissions page lists and revokes them (T32)
export type GrantState = "active" | "used" | "expired" | "revoked";
export interface Grant {
  id: number;
  scope: "task" | "plan" | "project";
  scope_ref: string;        // the task or plan id; "" for project
  kind: string;             // only tasks of this kind ("" = any kind)
  tool: string;
  pattern: string;          // persistent: Tool(glob); one-time: the description shown
  action: string;           // one-time: the exact action it is bound to
  cwd: string;              // one-time: the working directory it is bound to
  once: boolean;
  expires_at: number | null;
  created_at: number;
  granted_by: string;
  actor: string;
  task_id: string;          // the task that asked
  session_id: string;
  inbox_id: number;
  note: string;
  used_at: number | null;
  uses: number;
  revoked_at: number | null;
  revoked_by: string;
  state: GrantState;
}
