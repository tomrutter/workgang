# Your data: back up, restore, inspect, export, purge and reset

Workgang keeps two kinds of data. **Committed files** (`.workgang/config.toml`, goals, plans, tasks, reviews and context) live in your repository and its history; `workgang data` never touches them. **Runtime data** stays out of git:

| Where | What |
|---|---|
| `.workgang/state.db` (+ `-wal`, `-shm`) | task progress, the inbox (questions and answers), the event log including agent transcripts, usage, evidence records, merge operations, grants |
| `.workgang/evidence/` | full logs of gate and acceptance checks |
| `.workgang/uploads/` | files attached from the UI |
| `.workgang/STATUS.md` | the generated status page |
| `<git dir>/workgang-backups/` | backups: yours, the daily automatic one, and those before a migration, a restore, a purge or a reset |

Agent transcripts and prompts can contain anything a session read or printed, so treat `state.db`, its backups and exports as you would the code itself.

## Inspect

```bash
workgang data inspect          # sizes and counts by category
workgang data inspect --json
```

## Export

```bash
workgang data export --out ./workgang-export                  # plans, events, evidence, usage
workgang data export --out ./workgang-export --transcripts    # agent transcripts too
```

The export is four JSON files: `plans.json`, `events.json`, `evidence.json` and `usage.json`. Secrets are redacted (environment and config values that look like keys or tokens, and anything credential-shaped). Prompt bodies are replaced by their size and a short hash unless you add `--include-prompts`. Transcripts are left out unless you add `--transcripts`.

## Purge

```bash
workgang data purge --before 2026-11-01                              # every category, finished tasks only
workgang data purge --before 2026-11-01 --category transcripts,prompts
workgang data purge --before 2026-12-19 --task T12 --no-backup --backups   # really forget T12's runtime data
```

Purge only deletes data of finished tasks (done, rejected or cancelled) that is older than `--before`. Its categories are:

- `transcripts`: what sessions said, saw and ran;
- `prompts`: prompt bodies in the remaining events, replaced by a size-and-hash stub, plus queued messages;
- `events`: every remaining event of those tasks;
- `evidence`: a task's evidence records and log files, for whole tasks only;
- `uploads`: uploaded files older than the date.

The event log and the evidence records are append-only. Purge lifts that protection only inside its own transaction and restores it before committing. Afterwards it checkpoints the WAL and vacuums the database, so the deleted text is gone from the files on disk, not just unlinked. It records a `purge` event with the counts, never the content.

By default purge takes a backup first, and it tells you how many backups may still hold the data. To make sure deleted data doesn't survive anywhere Workgang put it, add `--no-backup --backups`. That also deletes the older backups.

Stop `workgang serve` and `workgang run` before you purge: the final vacuum needs the database to itself.

## Reset

```bash
workgang data reset --yes
```

Reset removes all runtime state: `state.db` and its WAL, evidence, uploads, `STATUS.md`, Workgang's worktrees and its `workgang/*` branches and `refs/workgang-wip/*` refs. It refuses without `--yes`, and it takes a backup first unless you add `--no-backup`. The project stays initialised. On the next `workgang run` or `serve`, tasks are read from their files again, as not yet started.

## Backups and retention

```bash
workgang backup                    # into <git dir>/workgang-backups/<time>-manual/
workgang backup --to ~/safe/wg     # somewhere else (a new or empty folder)
workgang backup --list             # what there is, newest first
workgang restore <folder>          # put one back
```

Backups are folders in `<git dir>/workgang-backups/` (or `backup.dir`, relative to the repository), which `git clean` doesn't touch and which is never committed. Each one holds a consistent copy of `state.db` (made with SQLite's backup API, so it is safe while `serve` or `run` is working), `evidence/` and `uploads/`, plus a `manifest.json` with the Workgang and database versions, the commit `main` was on, and a size and SHA-256 for every file. Committed files aren't in a backup: git has them.

A backup holds the agent transcripts by default (`--no-transcripts` leaves them out), so it is as private as `state.db` itself. For a copy that leaves your machine, `--redacted` drops the transcripts, redacts secrets and prompt bodies, and leaves evidence and uploads out, as the GitHub Action's cached state does. There is no built-in encryption: use your disk's, or `age`/`openssl` for a copy you send elsewhere.

`workgang restore` checks the manifest first: a backup from a newer Workgang, or one whose checksums don't match, is refused and nothing is changed. It refuses while `workgang serve` is running (stop it first), and backs up the current state as `pre-restore` before it replaces anything; if the current database is too damaged to read, that is a plain copy of its files. A backup from an older Workgang is migrated when it is opened, like any older database. Work that was in flight when the backup was taken (a merge, say) is reconciled with git when `serve` or `run` next starts, as after a crash.

Losing `state.db` without a backup loses the inbox, the ledger and the event history, while plans and tasks survive in their committed files.

Once a day, when `workgang run` or `workgang serve` starts (and every 24 hours while `serve` keeps running, at a moment when no session is working), Workgang:

1. takes an **automatic backup**, unless one is less than a day old;
2. **rotates** automatic backups: it keeps the newest `keep` and any from the last `keep_days` days. Manual, pre-migration, pre-purge, pre-reset and pre-restore backups are never rotated; `workgang data purge --backups` removes them;
3. **prunes** finished tasks' data by the `[retention]` settings, each category at its own age.

```toml
[retention]              # days; 0 = keep forever
transcripts_days = 30    # what sessions said, saw and ran
prompts_days = 90        # prompt bodies (replaced by a size-and-hash stub) and queued messages
events_days = 0          # every other event: the audit trail, kept forever by default
evidence_days = 90       # a task's evidence rows and logs, whole tasks only
uploads_days = 90        # files in .workgang/uploads/

[backup]
auto = "daily"           # or "off"
keep = 10                # automatic backups always kept
keep_days = 7            # and any automatic backup from the last week
```

Only finished tasks (done, rejected, cancelled) are pruned, never one that is open or merging. The task itself stays, with its status and outcome. Committed files (config, goals, plans, tasks, reviews, context) and git history are never pruned. Each run logs one `retention` event with the counts and cutoffs, never the deleted text. Pruning doesn't take its own backup: the daily automatic backup is the restore point, so a pruned item stays recoverable for as long as backups are kept.

`workgang data prune` applies the settings now. A CI run (`workgang run --ci`) prunes too, so the cached state stays small, but takes no automatic backup, since the cache is the copy there.
