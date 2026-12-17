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
- Costs aren't known, so they're recorded as $0, and dollar caps don't limit these runs.

The presets are starting points: check them against your CLI's `--help`. `workgang doctor` checks that
each profile's command is installed.
