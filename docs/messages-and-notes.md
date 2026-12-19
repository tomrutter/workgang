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

`format = "ntfy"` posts to an [ntfy](https://ntfy.sh) topic URL, which gets you phone notifications without
an account. The GUI can also show browser notifications when its tab isn't in front
(**Settings → Notifications**).

When `base_url` is set, a notification links to the exact inbox item (`#/inbox/<id>`), so tapping it on your
phone opens the question or request. The link carries no secret.

How much a notification says is set by `detail`:

| `detail` | What the notification contains |
|---|---|
| `full` | The task id and what it needs, the task title and the question or request text |
| `title` | The task id and what it needs, and the task title |
| `none` | Only the task id and what it needs, such as "Workgang: T12 needs a permission" |
| `auto` (default) | `none` on the public ntfy.sh server, `full` everywhere else |

### Phone notifications with ntfy

1. Install the ntfy app on your phone (Android or iOS).
2. Run `workgang notify --init`. It prints a random ntfy.sh topic and the settings to use. On ntfy.sh a
   topic's name is its only password, so keep it long and random. `workgang doctor` warns about a short or
   guessable topic.
3. Subscribe to that topic in the app, and put the topic URL in an environment variable rather than in
   `config.toml`:

   ```toml
   [notify]
   webhook_url_env = "WORKGANG_WEBHOOK"
   format = "ntfy"
   base_url = "http://192.168.1.20:8765"   # the address your phone uses to reach Workgang
   ```

4. Run `workgang notify --test` to send one and see the HTTP status.

For a self-hosted ntfy server or a reserved ntfy.sh topic, create an access token and set
`ntfy_token_env = "WORKGANG_NTFY_TOKEN"` (the name of the environment variable that holds the token; the
token itself never goes in `config.toml`). Permission requests and errors arrive as high priority, questions
and reviews as normal, and outside data and pull requests as low.

Notifications never have buttons that answer an item. ntfy is a third party, and a button that approves
would let anyone who knows the topic act for you. A notification only opens the item.

Each inbox item notifies once, when it arrives; later updates to it never notify again, also after a restart.

## Inbox triage

Each open item in the inbox says what it holds up: the tasks it **blocks** (its own task, waiting for you),
the tasks held up **behind** those (their dependencies wait on a blocked task, directly or further down the
chain), and the total: how many tasks and how much estimate. The inbox lists live questions first, then
urgent items, then the items holding up the most work.

**Urgent blockers escalate once.** An item becomes urgent when at least `notify.urgent_downstream` other
tasks wait behind it (default 3; 0 turns it off). Workgang then sends one more notification saying how much
waits on it (whatever `notify.on` says; `notify.escalate = false` turns it off), records an
`inbox_escalated` event, and marks the item so it is never escalated again, not on later scheduler passes
and not after a restart. Items linked together escalate once between them.

```toml
[notify]
urgent_downstream = 3    # tasks waiting behind an item to call it urgent (0 = never)
escalate = true          # notify once when an item becomes urgent
```

**Linking related or duplicate items.** When two sessions ask the same thing, tick the items and choose
**Link selected** (or click a suggested item under *Looks like*). Linking only groups the items; you still
answer each one, and nothing is ever linked, merged or answered automatically. Suggestions are items of the
same type whose wording mostly overlaps.

**Answer once, apply to selected items.** Under a question that is linked with other open questions,
tick the linked items that should get the same answer. Before anything is sent, the inbox lists the tasks
that will receive it and waits for **Apply to all listed**. Each selected item is then answered with your
answer (answers to identically worded questions carry over, and the full answer goes along as your note,
marked as applied from the original item), gets its own decision-log entry, and its task resumes. Linked
items you didn't tick stay open. Only questions propagate: reviews, permissions, external-data items and
failures are consequential per task and are always answered one by one.

**Standing guidance.** *Save as standing guidance* under a question appends the rule you write to
`.workgang/context/standing.md` (committed on main), which every later session is briefed with.

Over HTTP, add `"apply_to": [7, 9]` and/or `"standing": "..."` to the body of
`POST /api/inbox/<id>/respond`; the reply lists the items `applied` and `skipped` (already answered). **Unlink** takes an item out of its group. Over HTTP:
`POST /api/inbox/link` with `{"items": [3, 7]}` and `POST /api/inbox/<id>/unlink`; `GET /api/inbox` gives
each item its `links` and, for open items, a `triage` object (`blocks`, `downstream`, `held_tasks`,
`held_estimate`, `urgent`, `escalated_at`, `links`, `suggested_links`).
