# Compatibility and upgrades

Workgang keeps its plans in files you commit: goals, plans and tasks under `.workgang/`, plus `.workgang/config.toml`. Those files outlive any one Workgang version, so their format is versioned.

## Schema versions

Every goal, plan and task file Workgang writes starts its front matter with `schema:`, and `config.toml` has a top-level `schema` key:

```yaml
---
schema: 1
id: T4
title: Write the CSV exporter
kind: build
---
```

```toml
schema = 1               # .workgang/ file format version; `workgang upgrade` updates it
```

A file without `schema` is **schema 0**, the format Workgang 0.1.0 wrote.

| Schema | Written by | Changes |
|---|---|---|
| 0 | 0.1.0 | The first format (no `schema` key). |
| 1 | releases after 0.1.0 | Records `schema` in every file. Task files may carry an optional `deadline`. |

The runtime database, `.workgang/state.db`, is gitignored and records its level in SQLite's `user_version`.

## What Workgang does with older and newer files

- **Older files** are still read. Commands that start Workgang (`serve`, `run`, `status`, …) print a warning naming `workgang upgrade`. When Workgang rewrites a file anyway (you edit a task in the GUI, a task records its outcome), it writes the current schema.
- **Newer files**, from a later Workgang than the one running, are refused with a message saying which file and which schema, so an old Workgang never silently drops fields it does not know about. Upgrade Workgang to continue.

## `workgang upgrade`

Stop `workgang serve` first, then:

```bash
workgang upgrade --dry-run   # list every file that would change, with a diff; writes nothing
workgang upgrade             # apply
```

`workgang upgrade`:

1. Works out every change in memory and reports exactly which files change and how (a diff per file).
2. Refuses to go on if the primary checkout is not on the main branch, or if any of those files has uncommitted changes.
3. Backs up the whole of `.workgang/`, `state.db` included, into `.git/workgang-backups/upgrade-<time>/`.
4. Writes the upgraded files, upgrades `state.db`, and checks that the result loads: every file is at the new schema, goals, plans and tasks parse, and `config.toml` is valid.
5. Commits the upgraded files on main in one commit.

If any step after the backup fails, every file under `.workgang/` is restored from the backup byte for byte and nothing is committed. The backup is kept after a successful upgrade too; delete it when you no longer need it.

(`workgang migrate`, a different command, imports plans from other tools.)

## Compatibility policy

While Workgang is at 0.x:

- A minor release (0.2, 0.3, and so on) may change the `.workgang/` formats. Every change bumps the schema, comes with a migration, and is called out in the changelog.
- Patch releases never change the formats.
- Workgang reads, and `workgang upgrade` migrates, every schema since 0.1.0, for at least the whole 0.x series. Dropping support for an old schema would be announced in the changelog one minor release ahead.
- An older Workgang refuses files written by a newer one rather than guessing.

From 1.0, format changes will need a major release.

## Adding a migration

When a change to Workgang changes what goes in a goal, plan or task file or in `config.toml`:

1. Write a pure function `(kind, text) -> text` in `src/workgang/upgrade.py`. `kind` is `"goal"`, `"plan"`, `"task"` or `"config"`; the function gets a file at schema *N* and returns its content in the schema *N+1* format. It must not touch the disk; the upgrader records the new schema number itself. If `state.db` needs changing as well, add a `db` function that takes an open `sqlite3.Connection` (it runs inside a transaction).
2. Append `Migration(N, "<what changes>", your_function)` to `MIGRATIONS`. Entries run in order, each from schema *N* to *N+1*.
3. Bump `SCHEMA_VERSION` in `src/workgang/specs.py` and the `schema = ` line of `DEFAULT_TOML` in `src/workgang/config.py`, and make the writers in `specs.py` produce the new format.
4. Add a fixture under `tests/fixtures/schemas/<release>/` with a project as the previous release wrote it, and list it in `PRIOR` in `tests/test_upgrade.py`. The tests migrate every fixture and check the result loads.
5. Update the table above and add a line to the changelog.
