# Models, effort and other agents

## Model and effort per task

Each task can say which model and how much reasoning effort its sessions use. Set them in the task's front
matter, in the task page (**Runs on → Change**), in the **Add task** form, or on the command line:

```yaml
---
id: T7
title: Rename the config loader
kind: build
model: haiku       # any model name or alias Claude Code accepts
effort: low        # low | medium | high | xhigh | max
---
```

```powershell
workgang task P1 "Design the sync protocol" --kind review --model opus --effort high
```

The planner may suggest a `model` and `effort` for each task it proposes. Defaults per task kind go in
`config.toml`; a task's own setting wins, and `claude.model` is the last fallback:

```toml
[models]
kinds = { plan = "opus", grill = "haiku" }
efforts = { plan = "high" }
```

## Moving up a tier when a fix fails

When the merge gate fails, the same session gets a fix attempt. If that fix attempt fails too, Workgang
moves the task one step up `models.tiers` for its next attempt (and says so in the task's activity):

```toml
[models]
tiers = ["haiku", "sonnet", "opus"]    # cheapest first
escalate = true
escalate_after_fix_attempts = 1        # escalate once this many fix attempts have failed
assume = "sonnet"                       # the tier of a task with no model set ("" = never escalate those)
```

A model matches a tier when the tier's name appears in it, so `claude-haiku-4-5` is on the `haiku` rung. A
model that is on no rung (a local model, say) is never changed. **Restart** and **Reopen** put a task back
on its own model.

## Other coding agents

A task can run on another coding-agent CLI instead of Claude: Codex, Gemini CLI, Copilot CLI, or Claude
Code itself in `-p` mode. Define an agent profile and name it in the task:

```toml
[agents.codex]
type = "cli"
preset = "codex"          # codex | gemini | copilot | claude: a starting command line
# command = ["codex", "exec", "--full-auto", "{prompt}"]   # override any part of the preset
# model = "gpt-5-codex"
```

```yaml
agent: codex
```

How it works:

- The briefing goes in `.workgang-briefing.md` in the task's worktree (kept out of git), and the CLI is
  started with a short instruction to read it. `{prompt}`, `{model}`, `{effort}`, `{session_id}` and `{cwd}`
  are filled in in `command`, `resume_command`, `model_args` and `effort_args`. `prompt_mode = "stdin"`
  pipes the briefing in instead, and `"arg"` passes it whole on the command line.
- The agent has no Workgang tools, so it reports with a line at the end of its output:
  `WORKGANG-RESULT: done` (then a summary), `blocked <reason>`, `question <question>` or
  `review <path>`, and can share notes with `WORKGANG-NOTE: <kind> <text>`.
- Workgang can't check the agent's tool calls one by one as it does for Claude, so the agent runs with
  whatever its own flags allow. The merge gate (your tests, the write scope checked against the real diff,
  the optional reviewer) is what protects `main`.
- Answers to questions resume the agent's own session when the profile has a `resume_command` and a
  `session_pattern` (a regex that finds the session id in its output). Otherwise the next run gets the
  full briefing plus what happened since.
- Costs aren't known: they're recorded as $0 for now, and dollar caps can't stop these runs. In unattended
  mode such an agent isn't started while any dollar cap is set (see [What each agent can do](#what-each-agent-can-do)).

The presets are starting points: check them against your CLI's `--help`. `workgang doctor` checks that
each profile's command is installed.

## What each agent can do

Every agent backend declares its capabilities, and Workgang decides from them rather than from the kind of
agent. The table below is generated from those declarations (a test keeps it in step). The CLI columns are
the presets with no overrides: a profile with `resume_command` and `session_pattern` can resume, one with
`model_args` takes a model, and one with `effort_args` takes an effort.

<!-- capability-matrix:start (generated: python -m workgang.runner.capabilities docs/models-and-agents.md) -->
| Capability | Claude | Codex | Gemini | Copilot CLI | When it is missing or limited |
|---|---|---|---|---|---|
| `resume`: Continue an earlier session | yes | yes | no | no | Every run starts fresh with the full briefing plus what happened since |
| `summarise`: Write a handoff summary of its session | yes | no | no | no | Handoffs to a fresh session use the branch's git log, without a summary run |
| `live_messages`: When a message reaches a running session | `tool_boundary` | `none` | `none` | `none` | `none`: messages and shared notes wait for the task's next run |
| `live_questions`: Wait for the user's answer mid-run | yes | no | no | no | A question ends the run and waits in the inbox (no live window) |
| `workgang_tools`: How it reports back | `native` | `markers` | `markers` | `markers` | `markers`: `WORKGANG-RESULT:` lines at the end of its output |
| `tool_gating`: Workgang checks each tool call first (permissions, write scope) | `per_call` | `none` | `none` | `none` | `none`: the agent's own flags decide; the merge gate protects `main`; no permission requests |
| `transcript`: What the activity log shows | `structured` | `lines` | `lines` | `lines` | `lines`: output in 40-line chunks; `final`: only the end |
| `interrupt`: How cancel and take-over stop a run | `kill` | `kill` | `kill` | `kill` | `kill`: stopped at once (the process, or the SDK client, is closed) |
| `usage`: Figures it reports | cost, context, turns | none | none | none | No `cost`: spending is unknown, see below; no `context`: no context handoff |
| `budget_enforcement`: Who stops a run at its USD budget | `backend` | `none` | `none` | `none` | `none`: dollar caps can't stop a run |
| `reviewer`: Can run as the reviewer (`gate.reviewer_agent`) | yes | yes | yes | yes | Refused when the config is loaded |
| `takeover`: **Take over** resumes its session in a terminal | yes | no | no | no | The terminal opens a plain shell in the worktree |
| `efforts`: Effort values it accepts | low–max | ignored | ignored | ignored | `ignored`: an effort set on the task is refused; per-kind defaults are dropped |
| `security_profiles`: Security profiles it can run under | trusted-local, restricted | trusted-local, sandboxed | trusted-local, sandboxed | trusted-local, sandboxed | `restricted` needs a CLI profile's `restricted_command`; `sandboxed` runs a CLI agent in a container (`security.sandbox.image`), not yet the Claude backend |
| `session_identity`: When its session id is known | `at_start` | `at_exit` | `none` | `none` | `none`: it can't be resumed or taken over |
| `model_selection`: Runs the model Workgang picks | yes | yes | yes | yes | Runs the agent's own default model |
| `worktree`: Runs in a per-task git worktree | yes | yes | yes | yes | Not used by any built-in backend |
<!-- capability-matrix:end -->

What changes when an agent lacks something:

- **Handoffs.** A long or repeatedly failing session is handed to a fresh one. Workgang asks the old session
  for a summary only when the agent can both resume and summarise. Otherwise the fresh session gets the
  branch's git log instead, with no extra run.
- **Unknown cost.** An agent that doesn't report cost spends money no cap can see. In **unattended** mode
  Workgang doesn't start its tasks while any dollar cap is set (session, task, mode or daily budget). The
  task's scheduling reason says so ("Agent can't run"). In **attended** mode it starts, and the task's
  activity shows a warning the first time each such agent runs.
- **Effort.** An effort the task's agent doesn't accept is refused when you set it. A per-kind default from
  `models.efforts` is simply not passed on. Likewise an agent without model selection gets no model name.
- **Questions and messages.** Without live questions, a question ends the run and waits in the inbox. Without
  live messages, your messages and other sessions' notes reach the agent at the start of its next run.
- **Unsupported calls fail clearly.** Asking a backend to resume, summarise or review when it hasn't declared
  that raises an error naming the missing capability, instead of quietly doing something else.

### Which agent reviews

When the reviewer is on (`gate.reviewer`), the default agent reviews every diff unless you pick another
one. `gate.reviewer_agent` takes an `[agents.<name>]` profile or a backend name, so a different model family
can check the work:

```toml
[gate]
reviewer = true
reviewer_agent = "codex"     # "" = the default agent
```

Workgang refuses to start if the chosen agent can't review.

### Declaring less

A CLI profile can declare fewer capabilities than its command line allows, in a `capabilities` table. It
can't claim what the CLI backend can't do (live messages or questions, tool checks, summaries, take-over):

```toml
[agents.codex]
type = "cli"
preset = "codex"
capabilities = { resume = false, reviewer = false }
```

For tests and demos, `type = "fake"` is the scripted backend, and its `capabilities` table turns features off
so you can see how Workgang degrades.
