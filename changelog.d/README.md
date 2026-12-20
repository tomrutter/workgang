# Changelog fragments

Each change adds its own small file here instead of editing `CHANGELOG.md`, so pull requests never touch the same
lines. [towncrier](https://towncrier.readthedocs.io/) collects them into `CHANGELOG.md` when a release is prepared
and deletes them. The settings are under `[tool.towncrier]` in `pyproject.toml`.

Name a fragment `<ref>.<type>.md`:

- `<ref>` is the task id, such as `T47`, and is shown after the entry as `(T47)`. For an entry with no task, start
  the name with `+` (`+macos-paths.fixed.md`), and nothing is shown. For a second entry of the same type with the
  same ref, add a number: `T47.added.2.md`.
- `<type>` is one of `added`, `changed`, `deprecated`, `removed`, `fixed`, `security` (the Keep a Changelog
  sections).

The file holds the entry text, without a leading `- `:

```markdown
`workgang metrics` reports ten numbers derived from the event log.
```

`towncrier create T47.added.md --content "..."` writes one for you.
`towncrier build --draft --version X.Y.Z` prints what the next release section will look like, without changing
anything. The tests reject fragments whose type is unknown or that are empty.
