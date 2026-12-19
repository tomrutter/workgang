# Changelog fragments

Each change adds its own small file here instead of editing `CHANGELOG.md`, so pull requests never touch the same
lines. At release time `python scripts/changelog.py release X.Y.Z` merges the fragments (and anything still under
"Unreleased" in `CHANGELOG.md`) into a new version section and deletes them.

Name a fragment `<name>.<type>.md`:

- `<name>` is anything unique, such as the task id or a short topic: `T47`, `macos-paths`, `T10-retry`.
- `<type>` is one of `added`, `changed`, `deprecated`, `removed`, `fixed`, `security` (the Keep a Changelog
  sections).

The file holds one or more Markdown bullets, written as they should appear in the changelog:

```markdown
- `workgang metrics` reports ten numbers derived from the event log.
```

`python scripts/changelog.py preview` prints what the next release section would look like.
`python scripts/changelog.py check` (also run by the tests) rejects badly named or empty fragments.
