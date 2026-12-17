# T25 questions: interface contracts

For Tom. Answer in one line, e.g. "T25: all recommended except Q3 c". Review section 5.6; feeds T26.
Today a dependant starts only when every `depends_on` task is `done` (`dag.deps_satisfied`). T26 must let
readiness depend on an artifact instead.

**Q1. How is a contract declared?**
- a) `produces:` / `consumes:` lists of repo paths in task front matter, next to `scope:`. The contract's identity is its path.
- b) A separate contract object (`.workgang/contracts/C1.md` with owner, path and status). Richer, but adds a fourth spec file type, a migration and UI.
- c) a), but each entry is `{id, path}` so it can become an object later. Adds ceremony now.
- **Recommended: a.** It reuses `scopes.normalise_patterns` (no globs allowed here), and `sync` can check that every produced path is inside the producer's write scope and that each consumed path has exactly one producer.

**Q2. Does `consumes:` imply a dependency edge?**
- a) Yes. The consumer gets an implicit edge to the producer, so `dag.validate` catches cycles and the graph shows it.
- b) No. Authors declare `depends_on` as well, which invites inconsistent specs.
- **Recommended: a.** One declaration can't disagree with itself, and the critical-path and downstream counts in `dag.py` stay right.

**Q3. When is a consumed contract ready?**
- a) When its producer task is `done`. That is no different from `depends_on` and fails T26's acceptance criterion.
- b) When the contract file is on main. The producer can land it early with a `publish_contract` call that merges only those paths through the normal gate (scope check, gate commands, merge tag), and keep working.
- c) When a review approves it. Every contract waits on Tom.
- d) b), plus an opt-in `approve: true` per contract that adds c).
- **Recommended: b.** It is the only option that unblocks consumers earlier while still going through the gate. Offer d) later if a public API needs sign-off.

**Q4. What if a contract changes after downstream work has started?**
- a) Forbid. The gate rejects any change to a published contract path, and a new task is needed. Safe but rigid.
- b) Allow and flag. Running consumers get a message through the mailbox and finished consumers get a warning, as `_flag_dependants` does today.
- c) Allow and reopen. Finished consumers go back to `ready` and running ones restart. Heavy, and it can cascade like a rollback.
- d) The gate routes the change to Tom as an inbox decision (as it does for out-of-scope files). If he approves, b) follows.
- **Recommended: d.** The engine already has the inbox routing, the mailbox and `_flag_dependants`, so this needs no new status. A contract change is exactly the kind of decision that needs a person. Each consumer records the contract's blob SHA at start, which shows who is stale.

**Q5. Which formats does the first version handle?**
- a) Markdown with fenced snippets only. Readiness checks only that the file exists.
- b) Built-in validation of OpenAPI and JSON Schema. Adds dependencies (none today besides starlette/pydantic/pyyaml) and many edge cases.
- c) Any file type. Validation is an optional `check:` command on the contract, using T13's command-check format and evidence.
- **Recommended: c.** T26 depends on T14 anyway, so it reuses the evidence machinery and adds no dependency. A project that wants OpenAPI validation names its own validator command.

## Draft decision-log entry

```
Interface contracts (T25). Declared as `produces:` / `consumes:` repo-path lists in task front matter;
the path is the contract's identity. Produced paths must be inside the producer's write scope, and each
consumed path needs exactly one producer. `consumes:` adds an implicit dependency edge. A contract is
ready when its file is on main; the producer may land it early through the gate (`publish_contract`).
Changing a published contract goes to Tom as an inbox decision; on approval, running consumers are
messaged and finished ones flagged. Consumers record the contract's blob SHA at start. Any file type is
allowed. Validation is an optional `check:` command in T13 format; no built-in OpenAPI/JSON Schema.
```
