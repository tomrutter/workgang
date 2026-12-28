---
title: Workgang
description: A controlled, reviewable workflow for Claude Code sessions. Plans you approve, one inbox for your decisions, and a merge gate that runs your checks.
hide:
  - navigation
  - toc
  - path
---

<div class="wg-hero" markdown>

<div class="wg-hero__copy" markdown>

<p class="wg-kicker"><span class="wg-lamp wg-lamp--amber"></span>Open source workflow for Claude Code sessions</p>

# Plans you approve. Decisions in one inbox. A gate in front of main. { .wg-title }

<p class="wg-lede">Workgang turns a goal into a reviewable workflow for Claude Code: a plan committed to your repository, each task in its own git worktree under the rules you set, every decision that needs you in one inbox, and a merge gate that runs your own checks before anything reaches main.</p>

[Get started](installation.md){ .md-button .md-button--primary }
[View on GitHub](https://github.com/tomrutter/workgang){ .md-button }
[Get it on PyPI](https://pypi.org/project/workgang/){ .md-button }

<ul class="wg-facts">
  <li>MIT licensed</li>
  <li>Runs locally</li>
  <li>Windows, macOS, Linux</li>
</ul>

</div>

<figure class="wg-frame">
  <div class="wg-frame__bar" aria-hidden="true"><i></i><i></i><i></i><span>127.0.0.1:8765</span></div>
  <img src="assets/img/demo.gif" width="960" height="600" alt="Workgang's board, a question answered in the inbox, and the task graph updating as work moves on">
</figure>

</div>

## How it works { .wg-section }

<p class="wg-section-lede">You set the direction and answer the questions. Workgang keeps the crew working.</p>

<div class="wg-steps" markdown>

<div markdown>
<span class="wg-step">1</span>

### Plan

A planning session breaks your goal into tasks: build this, ask me about that, write a doc for review, wait for data. You approve the plan before anything runs.
</div>

<div markdown>
<span class="wg-step">2</span>

### Run in parallel

Each ready task gets its own git worktree, branch and Claude Code session, briefed with only what it needs. Several run at once, up to the limit you set.
</div>

<div markdown>
<span class="wg-step wg-step--amber">3</span>

### Park, don't block

A question, a review, a permission or an error parks that task in your inbox, and everything else carries on. Answer when you're ready and it picks up where it left off.
</div>

<div markdown>
<span class="wg-step wg-step--green">4</span>

### Merge through the gate

Finished work is rebased, checked with your own test commands and acceptance checks, tagged as a rollback point and landed on main with a compare-and-swap. Failures go back to the same session to fix.
</div>

</div>

## What it guarantees today { .wg-section }

<p class="wg-section-lede">Only what ships now. The rest is on the roadmap.</p>

- **Persistent plans.** Goals, plans, task specs and the decision log are markdown under `.workgang/`, committed with your code. Nothing runs until you approve the plan.
- **Scoped execution.** One worktree and branch per task. Claude sessions' tool calls are checked against a per-kind allowlist, and write scopes decide which changes can land without you.
- **Human decisions.** Questions, reviews, permissions and errors park the task in your inbox; your answers are logged for later sessions.
- **A gate in front of main.** Rebase, your gate commands, the write-scope check, an optional reviewer, a rollback tag, then a compare-and-swap that lands exactly the validated commit (or a pull request). Each merge is a recorded operation that a restart reconciles.
- **Evidence before merge.** Acceptance checks run on the commit about to land and are kept as evidence bound to it; human checks wait for you, and only a person can waive one, with a reason.
- **Security profiles.** `restricted` for new projects (a minimal environment, file-tool writes kept to the worktree and scope) and `sandboxed`, which runs agent CLIs in a container on Linux and macOS.

**Not covered yet:** under `trusted-local` and `restricted`, sessions are not sandboxed: they run as your user, with your files and network, and an allowed test command runs the repository's code. Only `sandboxed` closes that, and it doesn't run Claude Code sessions yet. See [What a write scope doesn't do](write-scopes.md#what-a-write-scope-doesnt-do), the [security review](security-review.md) for what each profile enforces, and [Production readiness](production-readiness.md) for the state of each area and what is still open.

## Built for leaving it running { .wg-section }

<div class="grid cards wg-features" markdown>

-   :lucide-moon-star:{ .lg .middle } __Attended and unattended modes__

    ---

    Attended puts the work that needs you first. Unattended runs only what doesn't and collects the rest, so you can set a cap and go to bed.

    [:lucide-arrow-right: Modes](concepts.md#modes)

-   :lucide-messages-square:{ .lg .middle } __Live questions__

    ---

    When Claude asks, you get a question deck with options, previews and keyboard shortcuts. Answer in time and the session carries straight on.

    [:lucide-arrow-right: Live questions](concepts.md#live-questions)

-   :lucide-receipt:{ .lg .middle } __Ledger and caps__

    ---

    Every run gets a budget: the tightest of your session, task, mode and daily caps. See spend by day, by task and by area of the codebase.

    [:lucide-arrow-right: Ledger and caps](ledger-and-caps.md)

-   :lucide-git-merge:{ .lg .middle } __A merge gate in front of main__

    ---

    Rebase, run your checks, tag a rollback point, land the validated commit with a compare-and-swap. Conflicts and failures go back to the session that made them.

    [:lucide-arrow-right: The merge gate](concepts.md#the-merge-gate)

-   :lucide-folder-lock:{ .lg .middle } __Write scopes for monorepos__

    ---

    Keep each task to its own packages. Out-of-scope edits become an inbox request, and the merge gate checks the real diff before anything lands. Scopes govern changes; they don't isolate sessions.

    [:lucide-arrow-right: Write scopes](write-scopes.md)

-   :lucide-shield-check:{ .lg .middle } __Permissions you control__

    ---

    Every tool call is checked against an allowlist per task kind. Anything else asks you first: allow once, always, or deny.

    [:lucide-arrow-right: Tools and permissions](concepts.md#tools-and-permissions)

-   :lucide-square-terminal:{ .lg .middle } __Take over any session__

    ---

    Open a running task in a real terminal in your browser with `claude --resume`, then hand it back.

    [:lucide-arrow-right: Getting started](getting-started.md#3-give-it-a-goal)

-   :lucide-file-text:{ .lg .middle } __Plain files in your repo__

    ---

    Goals, plans, task specs, review docs and the decision log are markdown under `.workgang/`, committed alongside your code.

    [:lucide-arrow-right: Concepts](concepts.md)

-   :lucide-plug:{ .lg .middle } __Your choice of endpoint__

    ---

    An Anthropic API key by default, any Anthropic-compatible gateway, or a local model server such as Ollama.

    [:lucide-arrow-right: Authentication](configuration.md#authentication)

</div>

## A look around { .wg-section }

<div class="wg-gallery" markdown>

<figure markdown>
  [![Board: tasks grouped into Needs you, Working, Up next and Finished](assets/img/board.webp){ loading=lazy }](assets/img/board.webp)
  <figcaption><strong>Board.</strong> What needs you, what's running, what's next.</figcaption>
</figure>

<figure markdown>
  [![Inbox: a live question from Claude with option tiles and a code preview](assets/img/inbox.webp){ loading=lazy }](assets/img/inbox.webp)
  <figcaption><strong>Inbox.</strong> Questions, reviews, permissions and errors in one place.</figcaption>
</figure>

<figure markdown>
  [![Task graph with the critical path outlined](assets/img/graph.webp){ loading=lazy }](assets/img/graph.webp)
  <figcaption><strong>Graph.</strong> Dependencies, with the critical path outlined.</figcaption>
</figure>

<figure markdown>
  [![Ledger: per-mode caps, spend per day and cost by area](assets/img/ledger.webp){ loading=lazy }](assets/img/ledger.webp)
  <figcaption><strong>Ledger.</strong> Caps per mode and where the money went.</figcaption>
</figure>

</div>

## Get started in a minute { .wg-section }

Workgang installs from [PyPI](https://pypi.org/project/workgang/). You need Git, Python 3.11+, [Claude Code](https://docs.claude.com/en/docs/claude-code) and an Anthropic API key. The demo uses a scripted runner, so you can try every screen without spending a token.

=== "Try the demo"

    ```powershell
    uv tool install workgang   # or: pipx install workgang
    workgang demo --open
    ```

=== "Use it on your project"

    ```powershell
    cd my-project          # a git repo, checked out on main
    workgang init          # creates .workgang/ and commits it
    workgang serve --open  # http://127.0.0.1:8765
    ```

=== "Headless"

    ```powershell
    workgang goal "Add CSV export"
    workgang run --mode unattended
    workgang inbox
    ```

[Read the installation guide](installation.md){ .md-button }

## Questions { .wg-section }

??? question "What does it cost?"

    Workgang is free and open source. The Claude Code sessions it runs are billed to your Anthropic API key or the endpoint you configure, and Workgang caps that spend per session, task, mode and day. With a local model server, sessions cost nothing.

??? question "Can I use my Claude subscription instead of an API key?"

    For your own personal use on your own machine, yes: set `auth = "subscription"`. Anthropic doesn't allow tools offered to other people to use claude.ai login without its approval, so the default is an API key. See [Authentication](configuration.md#authentication).

??? question "Where does my code go?"

    Workgang runs entirely on your machine and serves its GUI on 127.0.0.1. The sessions it starts send your code to whichever model endpoint you configure, exactly as Claude Code does when you run it yourself.

??? question "Do I need Windows?"

    No. Workgang is built and tested on native Windows first, and runs on macOS and Linux too.

??? question "Is it safe to let it merge to main?"

    Every merge must pass your own gate commands after a rebase (by default, changes that touch only docs skip them), and every merge is tagged so you can roll it back from the GUI. Claude sessions can only run the tools you've allowed for their kind of task.

    What the gate protects is main, not your machine. Sessions run as your user, without a sandbox: an allowed command can read files, reach the network and write outside the worktree, and the gate can't undo that. See [What a write scope doesn't do](write-scopes.md#what-a-write-scope-doesnt-do).

??? question "Is Workgang made by Anthropic?"

    No. Workgang is an independent open source project. It uses Claude Code through the Claude Agent SDK, which you install and use under Anthropic's own terms.
