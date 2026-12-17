# Messages, notes and notifications

## Messaging running sessions

You can message a session while it works, without stopping it. On a task page, write in the box under the
activity feed; the session gets your message attached to the result of its next tool call. If it had
already finished its turn, it gets the message as a follow-up and must finish again. A task that isn't
running gets the message when its session next runs.

To message every running session at once (for example "main changed: rebase before you finish"), use the box
on the board. Over the API: `POST /api/tasks/<id>/message` and `POST /api/broadcast` with `{"text": "..."}`.

## Notes between sessions

Sessions can share short notes with each other through the `share_note` tool: an interface they created
or changed, a warning, a convention, a decision or a discovery. A note reaches the other sessions running
in the same plan straight away, goes into the briefing of later tasks in that plan (and of tasks that
depend on the author), and is written into the author's outcome when it finishes.

```toml
[notes]
deliver = "plan"     # running sessions that get a note now: "plan", "all" or "none"
chars = 6000         # how much of the note history goes in a briefing
```

## Notifications

Workgang can tell you when something lands in your inbox, which matters most in unattended runs.

```toml
[notify]
webhook_url_env = "WORKGANG_WEBHOOK"   # environment variable holding the URL (keep URLs out of config)
format = "slack"                       # json | slack | discord | ntfy
desktop = true                         # Windows toast, macOS notification, or notify-send on Linux
on = ["question", "review", "permission", "external", "error", "pr"]
base_url = "http://127.0.0.1:8765"     # adds a link to the inbox
```

`format = "ntfy"` posts plain text to an [ntfy](https://ntfy.sh) topic URL, which gets you phone
notifications without an account. The GUI can also show browser notifications when its tab isn't in front
(**Settings → Notifications**).
