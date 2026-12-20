# Recorded provider responses (T92)

What the Claude Agent SDK and the supported agent CLIs emit for a usage limit, a 429, an overloaded error and an
expired or refused sign-in. `tests/test_provider_replay.py` replays each one through its backend and the engine.

Each file names its `source`: the documentation or public report its text comes from. Nothing here came from a
private account, and none holds a key, a token or an account name. `{reset_epoch}` is filled in at replay time.

To add one: copy the agent's output exactly (redact keys, emails and organisation names), set `expect`, and run
`python -m pytest -q tests/test_provider_replay.py`.
