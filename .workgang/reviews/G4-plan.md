# Plan for goal G4: using Workgang from a phone

Tom asked for option 1 of the phone-access options: keep running `workgang serve` on his own machine
and open the UI from his phone. He wants to try it on the same WiFi first, without Tailscale, then
over Tailscale, and only then think about the internet. The plan follows those stages, and each ends
with Tom trying it for real before the next starts.

## How to approve

Nothing in this goal starts until **T102** (an `external` task) is marked received. After merging the
pull request that added this plan, check the board and graph, edit or cancel any task you disagree
with, then mark T102 received. T103 (the design review) then settles the open choices, and the build
tasks are edited to match its answers before they start.

## What exists already

- `server.token`, generated automatically when serving beyond localhost, checked on the API and
  WebSockets.
- The request guard: Host header checks against `server.allowed_hosts` (DNS rebinding), Origin checks
  and JSON-only bodies (cross-site requests).
- Redacted secrets in `GET /api/settings`.
- `notify.format = "ntfy"` and `notify.base_url`.
- `docs/remote-access.md`, which says to use Tailscale and never the open internet.

What's missing for a phone: the token travels in `?token=` (history, screenshots, logs), there's no
per-device sign-in or revocation, no record of which device approved what, `--host 0.0.0.0` listens
on every interface, nothing refuses clients outside the local network, the UI has no phone layout,
and pushes link to the inbox rather than the item.

## Stages and their security bar

| Stage | Reach | Transport | Must be true before Tom tries it |
|---|---|---|---|
| 1. Same WiFi | LAN address of the machine | Plain HTTP (trusted home network only) | Pairing sign-in, no token in URLs, revocable device sessions, audit of who approved what, bound to the LAN interface only, clients outside private ranges refused, warning about public WiFi |
| 2. Tailscale | Anywhere on Tom's tailnet | HTTPS from `tailscale serve` (plus WireGuard) | Workgang bound to `127.0.0.1`, forwarded headers trusted only from loopback, `Secure` cookies, refuses to run if Tailscale Funnel exposes it |
| 3. Internet | Anyone | HTTPS | Not built. T114 decides whether it is worth it and what it needs (at least passkeys or a second factor, lockout, short sessions, hardening headers, an external review) |

## Plans

| Plan | Title | Priority | Tasks |
|---|---|---|---|
| P16 | Approve and design phone access | 100 | T102, T103 |
| P17 | Phone-ready UI and push notifications | 70 | T104, T105, T106, T112 |
| P18 | Stage 1: same WiFi, no Tailscale | 65 | T107, T108, T109, T110 |
| P19 | Stage 2: over Tailscale | 60 | T111, T113 |
| P20 | Stage 3: decide on internet exposure | 30 | T114 |

## Tasks

| Task | Kind | Title | Depends on | Est. |
|---|---|---|---|---|
| T102 | external | Tom approves the phone access plan | — | 0.2 |
| T103 | review | Design phone access: sign-in, LAN exposure, HTTPS and push | T102 | 1.0 |
| T104 | build | Make the web UI usable on a phone | T103 | 1.5 |
| T105 | build | An inbox built for answering from a phone | T104 | 1.0 |
| T106 | build | Make the UI installable on a phone's home screen | T104 | 0.5 |
| T112 | build | Push notifications to a phone with ntfy | T103 | 1.0 |
| T107 | build | Pair a phone and sign in with a session cookie | T105 | 2.0 |
| T108 | build | Signed-in devices and who approved what | T107 | 1.0 |
| T109 | build | A safe LAN mode for the same WiFi | T108, T112 | 1.5 |
| T110 | external | Tom uses Workgang from his phone on the same WiFi | T106, T109 | 0.3 |
| T111 | build | HTTPS and remote access through tailscale serve | T110 | 1.5 |
| T113 | external | Tom uses Workgang from his phone over Tailscale | T111 | 0.3 |
| T114 | review | Decide whether to expose Workgang to the internet | T113 | 0.5 |

## Notes

- **Order.** After T103, the phone UI (T104) and push notifications (T112) can run side by side.
  Sign-in (T107) waits on the inbox work only because both touch the frontend. The LAN mode (T109)
  comes last in stage 1 on purpose, so the phone is never invited onto the network before the sign-in
  and revocation exist.
- **Plain HTTP at stage 1.** Anyone on the same WiFi can read traffic, including the session cookie.
  That is accepted for a trusted home network as a testing step; the server warns about it and the
  docs say not to use it on public WiFi. T103 decides whether optional HTTPS with a local
  certificate is worth offering this early.
- **Actions kept off the phone.** Terminal take-over and settings that weaken the guard stay on the
  desktop (T103 settles the list; T108 enforces it).
- **No approve buttons in notifications.** A push can link to an item but not answer it, because the
  notification service (ntfy.sh) is a third party.
- **Overlap with other goals.** Lint shows only scope warnings against G1 and G3 tasks touching
  `server.py`, `cli.py`, `config.py` and `notify.py` (for example G1's service layer T52 and
  notification hooks T54, and G3's macOS notifications T78). These are serialised by the scheduler;
  if G1's service layer lands first, T107–T109 should build on it.
- **Ids.** G2 uses P10 and T64–T73, G3 uses P11–P15 and T74–T101; G4 starts at P16 and T102.
