# Your data: inspect, export, purge and reset

Workgang keeps two kinds of data. **Committed files** (`.workgang/config.toml`, goals, plans, tasks, reviews and context) live in your repository and its history; `workgang data` never touches them. **Runtime data** stays out of git:

| Where | What |
|---|---|
| `.workgang/state.db` (+ `-wal`, `-shm`) | task progress, the inbox (questions and answers), the event log including agent transcripts, usage, evidence records, merge operations, grants |
| `.workgang/evidence/` | full logs of gate and acceptance checks |
| `.workgang/uploads/` | files attached from the UI |
| `.workgang/STATUS.md` | the generated status page |
| `<git dir>/workgang-backups/` | backups: before a migration, a purge or a reset |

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

Backups are folders in `<git dir>/workgang-backups/`, which `git clean` doesn't touch and which is never committed. Each one holds a consistent copy of `state.db` (made with SQLite's backup API, so it is safe while Workgang runs), `evidence/` and `uploads/`, plus a `manifest.json`. `workgang backup` and `restore`, automatic daily backups and retention settings follow (see the [design](https://github.com/tomrutter/workgang/blob/main/.workgang/reviews/T98.md)).
