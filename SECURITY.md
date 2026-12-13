# Security model

J.A.R.V.I.S. can act on your PC, so these boundaries are enforced in code, and the defaults are the safe ones.

## Network exposure
- The HTTP server binds to **127.0.0.1 only** and is never reachable from your LAN.
- Remote access goes exclusively through **Tailscale Serve** (`tailscale serve --bg --https=443`), so only
  devices on your tailnet can reach it, over WireGuard plus HTTPS. Tailscale **Funnel** (public internet) is
  never used.
- A **Host-header allow-list** (`127.0.0.1`, `localhost`, `*.ts.net`, your configured URL) blocks
  DNS-rebinding attacks from malicious web pages. There is no CORS, a strict CSP is set, and the server
  never sets cookies, which rules out CSRF.

## Authentication
- **Desktop HUD.** A random 256-bit token is minted in memory each time the daemon starts and handed to the
  HUD window in the URL fragment, which the browser never sends to the server. It is never written to disk.
- **Phones.** Pairing uses a 6-digit code shown only on the desktop. The code is single-use, expires in
  5 minutes, and pairing locks out after 5 failed attempts. The device token is stored **only as a
  SHA-256 hash**, and you can revoke it from the HUD.
- WebSockets authenticate in their first message, so tokens never appear in URLs or logs.
- Pausing remote access (or the kill switch) rejects every device token immediately and closes open sockets.

## Authorisation tiers
| Tier | Examples | Default |
|---|---|---|
| read_only | system status, list and read files inside your user folders | always allowed |
| standard | write and move files inside allowed folders, open apps and URLs, run **your** pre-authorised routines, start Claude Code in the workspace, schedule calls | desktop and phones |
| elevated | arbitrary PowerShell, deleting files (to the Recycle Bin), killing processes, anything outside allowed folders or touching `.ssh`, `AppData`, `Windows`, `Program Files` | **always requires a human "yes"** |

- Phones are capped at *standard* by default, and they **cannot approve elevated actions** unless you enable
  `remote.remote_can_approve_elevated`.
- Scheduled jobs run unattended at *standard* at most and can never approve anything.
- The kill switch can be engaged from anywhere, but **released only from the desktop**. The same goes for
  resuming remote access.
- The system prompt tells Claude to treat tool output and file contents as data, not instructions. The
  permission layer does not depend on the model behaving, though: a prompt-injected request for an elevated
  action still stops at the approval gate.

## Claude Code guardrails
Claude Code runs with `cwd` set to your workspace (sub-paths are confined to it), `--permission-mode`
(default `acceptEdits`), an explicit `--allowedTools` list, a `--max-budget-usd` cap (default $5) and a
wall-clock timeout that kills the whole process tree. It uses the CLI's own login unless you opt in to
billing your API key.

## Data at rest and privacy
- The API key and ntfy token are encrypted with **Windows DPAPI**, bound to your Windows account.
- Speech never leaves your PC. Whisper and Kokoro run locally.
- Push notifications carry no task details by default (`calls.include_details=false`), only "Incoming call".
  For full privacy, self-host ntfy.
- The audit log (`%APPDATA%\JARVIS\logs\audit.jsonl`) records every remote command, tool run, approval,
  pairing, settings change and voice session.

## Reporting
Open a private security advisory on the repository.
