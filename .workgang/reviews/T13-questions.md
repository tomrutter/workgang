# T13 questions: acceptance-check format and waiver policy

For Tom. Answer in one line, e.g. "T13: all recommended except Q4 a". Review section 5.1; feeds T14–T17.

**Q1. Where do structured checks live?**
- a) An `acceptance:` list in the task's front matter. The YAML round-trips like `scope:`, and the T14 migration only touches front matter.
- b) A fenced ```` ```acceptance ```` block in the body. Visible while reading, but the body is free text that the engine never parses (only `## Outcome` gets split off).
- c) Accept both. Two parsers, and ambiguous when both are present.
- **Recommended: a.** `specs.write_task`/`load_all` already round-trip every structured field through front matter, and the T3 upgrader rewrites front matter keys, not body text.

**Q2. Does the prose "Acceptance criteria" list stay in the body?**
- a) Yes, as the narrative. Checks are the machine-checked subset, and a criterion without a check is reviewed by people or the reviewer.
- b) No. The migration turns each bullet into a `human` check. That floods the inbox: every planned task has 2–4 bullets.
- **Recommended: a.** The planner prompt (`context.py` build/plan kinds), `create_task` and the reviewer's "acceptance criteria are met" check all read the prose. Removing it changes three prompts for no gain.

**Q3. Which check kinds go in the first version?**
- a) `command` and `human` only.
- b) Those two plus `review` (agent reviewer). See Q4.
- **Recommended: b**, with `review` limited as Q4 describes.

**Q4. Does an agent `review` count as evidence?**
- a) No. The reviewer stays a gate stage (`gate.reviewer`, `_review_gate`) and is not recorded as acceptance evidence.
- b) Yes, as a full check kind that can satisfy `required: true`.
- c) Yes, as advisory evidence bound to the SHA. It can never satisfy a `required: true` check by itself.
- **Recommended: c.** The reviewer verdict already exists as an event, so recording it is cheap. Letting it satisfy a required check would bring back "the agent says done", which P3 exists to remove.

**Q5. Who runs command checks?**
- a) Only the merge gate, after rebase, on the candidate SHA.
- b) Only the session. Cheap, but it can't be trusted and it runs before the rebase.
- c) Both. Sessions may run them for early feedback, but only gate results count as evidence.
- **Recommended: c.** `_merge` already runs `gate.commands` after `rebase_onto_main` under `merge_lock`, so that is the only place where the SHA matches what lands. Sessions already run tests through `Bash(pytest*)`.

**Q6. How is a check versioned?**
- a) A sha256 of its normalised definition (kind, command, cwd, timeout, required), leaving out the description.
- b) An explicit `version:` integer that the author bumps. Easy to forget.
- c) Not versioned: the id only. An edited command keeps stale evidence.
- **Recommended: a.** It is automatic, and fixing a typo in the wording doesn't make old evidence stale.

**Q7. How much output is kept?**
- a) The last 20 KB in the evidence row only.
- b) The last 20 KB in the row, plus the full log (capped at 1 MB) in a gitignored `.workgang/evidence/<task>/<sha>-<check>.log`.
- c) The exit status only.
- **Recommended: b.** 20 KB matches what `Git.run_gate` already keeps for a failure. T15 explicitly allows a gitignored file reference.

**Q8. Who may waive a check?**
- a) Only a human (Tom), through an inbox response or the API with the token.
- b) Also a `review`-kind task session.
- c) Also the task's own session, with a justification.
- **Recommended: a.** A waiver exists to override automation. If an agent could waive, the gate it overrides would mean nothing.

**Q9. Is a reason mandatory?**
- a) Yes: non-empty free text, written to the decision log and the event history (T16).
- b) Optional.
- **Recommended: a.** The decision log is how dependants learn why a check was skipped.

**Q10. Do waivers expire?**
- a) A waiver is bound to (task, check id, check version). It survives rebases and new commits and lapses when the check's definition changes. No time limit.
- b) Bound to the SHA. Every merge rebases and so changes the SHA, which would make the waiver lapse in a loop.
- c) A time limit, e.g. 7 days.
- **Recommended: a.** Rebasing always produces a new SHA, so (b) can't work, and a time limit adds nothing in a run that lasts hours.

**Q11. What about tasks with no structured checks?**
- a) Warn only, through plan lint (T21) and the task page. `gate.commands` stays the implicit evidence.
- b) Require at least one `command` check on *new* `build` tasks once T14 lands: `propose_tasks`/`create_task` reject them without one. Migrated tasks only get a warning.
- c) Refuse to merge any build task without checks, including migrated ones.
- **Recommended: b.** The planner already writes acceptance criteria for every build task, so asking for one command is cheap. Existing tasks can't be fixed automatically by a migration.

## Draft decision-log entry

```
Acceptance checks (T13). Checks live in an `acceptance:` front-matter list (id, description, kind,
command, required). The prose "Acceptance criteria" stays as narrative. Kinds: `command`, `human`,
and `review` (advisory only: recorded, never satisfies `required`). Only the merge gate's run
(after rebase, on the candidate SHA) is evidence; sessions may run checks for feedback. A check's version
= sha256 of its normalised definition (description excluded). Evidence keeps the last 20 KB inline, and the full log
(≤1 MB) goes to gitignored `.workgang/evidence/`. Only a human waives, with a mandatory reason, logged to
decisions.md and events. A waiver is bound to (task, check id, version) and survives rebases. New build tasks
need at least one command check after T14; older tasks only warn.
```
