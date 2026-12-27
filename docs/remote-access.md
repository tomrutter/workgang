# Remote access

By default Workgang binds to `127.0.0.1`, so only your own machine can reach it. To check on a run and answer
the inbox from your phone, there are two ways, both with Workgang still running on your computer:

1. **Same WiFi** (`workgang serve --lan`): your phone reaches your computer's address on your home network.
2. **Tailscale**: from anywhere on your tailnet. Built-in support (`--tailscale`, HTTPS) comes in a later release;
   until then see [Tailscale today](#tailscale-today).

Never expose Workgang directly to the internet. Anyone who signs in can approve permissions, run commands
through sessions and spend your budget.

## Same WiFi

Use this only on a network you trust, such as your home WiFi. It is plain HTTP: anyone on the same network
can read the traffic, including your phone's sign-in cookie. Don't use it on public, hotel, office or other
shared WiFi.

1. Start Workgang in same-WiFi mode:

   ```powershell
   workgang serve --lan
   ```

   It listens on your computer's private address (the interface with the default route, such as
   `192.168.1.20`), never on every interface. If you have several (a VPN, Docker, virtual machines), it lists
   them; choose one with `--host 192.168.1.20`. It refuses a public address.

2. **Pair your phone.** `serve --lan` prints a QR code and a pairing link. Scan it with the phone's camera.
   The phone is signed in and lands on the inbox; the address bar keeps only the plain URL. Each code works
   once and for 10 minutes. For another phone, open **Settings → Pair a phone** in the web UI on your computer.
   If the camera can't open links, open `http://<address>:8765/pair` on the phone and type the 8-character code.

3. **Allow it through the firewall** if the phone can't connect. On Windows, the first time you'll be asked
   to allow Python: tick **Private networks** only, and check that your WiFi's network profile is Private.
   On macOS, allow Python to accept incoming connections. `workgang doctor` prints the exact command for
   your system.

4. **Optional: add it to your home screen.** In Safari, Share → Add to Home Screen; in Chrome, the menu →
   Add to Home screen (or Install). It opens on the inbox.

5. **Optional: push notifications.** See [Phone notifications with ntfy](messages-and-notes.md#phone-notifications-with-ntfy),
   and set `notify.base_url` to the address `serve --lan` printed so a notification opens the item.

To try it without a project, `workgang demo --lan` serves a throwaway demo repository the same way.

### What is protected

- **Only your network.** Workgang answers only to clients with private addresses (and Tailscale's). Set
  `server.allowed_clients = ["192.168.1.0/24"]` to narrow it to your own subnet.
- **Signing in.** A phone signs in only with a pairing code from your computer. Codes are single use and
  expire after 10 minutes. Wrong codes are limited per address (5 a minute), and 20 in an hour lock that
  address out for an hour; the lockout shows in Settings.
- **Sessions.** The phone gets an `HttpOnly`, `SameSite=Strict` cookie. A phone that isn't used for 14 days
  is signed out, and every phone is signed out 30 days after pairing (`server.session_idle_days`,
  `server.session_max_days`). Only a hash of the cookie is stored. **Settings** lists the signed-in devices
  with **Sign out** and **Sign out everywhere else**. Signing a phone out also closes its open connections.
  A new device signing in sends a notification.
- **Who approved what.** Answers, waivers and task actions from a phone are recorded as "you from
  *device*", on the task's timeline and on permission grants.
- **What stays on your computer.** From a phone you can answer questions, approve reviews, allow a
  permission once or for the task, waive a check, pause, and read everything. These need the computer
  running Workgang: terminal take-over, grants beyond one task, changing spending caps or parallel sessions,
  rolling back main, and pairing another device.
- **What is not protected.** Anyone on the same network can read plain HTTP traffic and could use a stolen
  cookie until you sign that device out or it expires. That's why this mode is for a trusted home network
  only.

### Scripts and the token

Off localhost, `workgang serve` still generates an access token and prints it. Scripts and the CLI send it in
an `X-Workgang-Token` header; `?token=` on API requests is refused. To keep a token across restarts, use the
`WORKGANG_TOKEN` environment variable or a token file outside the repository, never `config.toml` or
`--token` (see [The server token](configuration.md#the-web-server)). The browser on your computer signs in
with the single-use link `workgang serve` prints, not the token.

## Tailscale today

Until `--tailscale` lands, you can run Workgang on all interfaces and reach it over your tailnet:

```powershell
workgang serve --host 0.0.0.0
```

Pair your phone from **Settings → Pair a phone** (set `server.public_url = "http://<tailscale-ip>:8765"` so
the QR code points at your Tailscale address). Workgang answers to IP addresses, `localhost` and the names in
`server.allowed_hosts`, which protects it from DNS rebinding. To use a MagicDNS name, add it:

```toml
[server]
allowed_hosts = ["mybox.tailnet.ts.net"]
```

See [SECURITY.md](https://github.com/tomrutter/workgang/blob/main/SECURITY.md) for the full threat model.
