# J.A.R.V.I.S. — local AI desktop assistant for Windows

A lightweight assistant that lives in your system tray. It has a holographic HUD, it can call your phone
and you can call it, it runs tasks on your PC through Claude, and it hands coding work to Claude Code.
Voice calling costs nothing per month. Remote access stays private through Tailscale.

![HUD](docs/images/hud.png)

![A live phone call on the SIP line](docs/images/telephony-call.png)

| Incoming call (desktop) | Phone app (PWA) | First-run wizard |
|---|---|---|
| ![](docs/images/incoming-call.png) | ![](docs/images/comms-phone.png) | ![](docs/images/wizard.png) |

## What it does

- **Holographic HUD.** An arc-reactor and waveform core shows what Jarvis is doing (`STANDBY`, `LISTENING`,
  `PROCESSING`, `SPEAKING`, `OUTBOUND CALLING`, `CLAUDE CODE ACTIVE`). Around it: live CPU, GPU, RAM, thermal
  and network gauges, a streaming command console, a task queue, an approvals panel, a call log and a kill
  switch. The same page adapts to your phone.
- **Two-way voice calls with no subscription.**
  - **Jarvis calls you.** When a Claude Code task finishes or fails, a scheduled check fires, or a reminder
    comes due, your phone gets an urgent push through ntfy (free, and you can self-host it). Tap **Answer**
    and Jarvis briefs you, then keeps listening for follow-up commands.
  - **You call Jarvis.** Open the *J.A.R.V.I.S. Comms* PWA and tap **Call Jarvis**, or use the HUD's
    push-to-talk (hold **Space**), or the optional "Hey Jarvis" wake word.
  - Speech runs locally: faster-whisper INT8 for listening and Kokoro ONNX for speaking (British voice
    `bm_george`). Piper and the built-in Windows voice are fallbacks.
  - Safety valves: Do-Not-Disturb, quiet hours, a per-reason cooldown and an hourly cap, so a crash loop
    can never flood your phone with calls.
- **Real phone calls to your actual number.** Jarvis registers with any pay-as-you-go **SIP trunk**
  (Telnyx, VoIP.ms, Zadarma, Twilio SIP…) through a built-in SIP/RTP stack. It **calls your cell** when a
  task or build finishes or fails, and **answers when you call its number**, bridging the phone audio to
  local Whisper → Claude → local Jarvis voice. There are no AI voice fees: you pay only the carrier's pennies
  per minute. A free alternative is a spare Android phone over Bluetooth or a USB GSM modem. Inbound calls
  need your keypad access code. See [docs/TELEPHONY.md](docs/TELEPHONY.md).
- **Real desktop actions.** Files and folders, PowerShell, launching apps, process management, telemetry,
  scheduled routines. Three permission tiers control what is allowed, and elevated actions always wait for a
  human "yes".
- **Claude and Claude Code.** Claude (`claude-opus-5-5`) handles the reasoning and tool routing. Coding work
  goes to headless Claude Code, which is limited to your workspace folder and given a tool allow-list, a
  dollar budget and a timeout. Its progress streams live to the HUD, and Jarvis calls you when it's done.
- **Private remote access.** The server binds only to `127.0.0.1`. `tailscale serve` publishes it over HTTPS
  to your own devices, so there are no open router ports. Devices pair with a one-time code, every action is
  audited, and you can pause remote access in one click.

## Resource footprint (measured)

| State | Daemon RAM | CPU |
|---|---|---|
| Tray idle, cold | **~50 MB** | **0.0 %** (event-driven, no polling) |
| After Claude has been used | ~110 MB (Anthropic SDK), trimmed back when quiet | 0.0 % |
| Tray idle with the SIP line registered | **~46 MB** | **0.0 %** (25 s keep-alive packet only) |
| During a call | + voice worker process ~450–500 MB | inference capped at ≤ half your physical cores, below-normal priority |
| 60 s after the call ends | voice worker terminated: **0 MB** | 0.0 % |
| HUD window open | separate WebView2 process, exits when closed | 24 fps idle / 60 fps active, **stops when hidden** |

Common phrases ("Task complete, sir.", "Establishing uplink…") are cached on disk as WAV files, so they play
instantly without loading any model. Details are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Install

1. Download `JARVIS-Setup-x.y.z.exe` (or the portable zip) from **Releases**, or from the
   **Build Windows EXE** workflow artifacts.
2. Run it. No admin rights are needed. Jarvis opens the HUD and the **initialisation wizard**:
   - **Anthropic API key**, from console.anthropic.com. It is stored encrypted with Windows DPAPI.
   - **Claude Code workspace.** Install Claude Code from https://code.claude.com and run `claude` once to
     sign in. By default Jarvis uses that login, not your API key.
   - **Tailscale.** Install Tailscale on the PC and on your phone, signed in to the same account. Click
     **Enable Tailscale Serve** in the wizard and it fills in your `https://<pc>.<tailnet>.ts.net` URL.
   - **ntfy.** Install the ntfy app on your phone and subscribe to the server and topic the wizard shows.
     Set that topic's urgent notifications to your ringtone.
   - **Performance:** speech model size, voice, thread cap, how long to wait before unloading, autostart.
3. In the HUD click **Pair phone**. On your phone open `https://<pc>.<tailnet>.ts.net/comms/`, enter the
   6-digit code, then use **Add to Home Screen**.
4. Click **Test call**. Your phone should ring.
5. Optional: to get a real phone number, open **Settings → Phone line**, enter your SIP trunk login and your
   cell number, set an access code, and click **Call my cell now (test)**
   ([full guide](docs/TELEPHONY.md)).

The first call downloads the voice models once (~250 MB) into `%APPDATA%\JARVIS\models`. Click
**Pre-load voice now** at the end of the wizard to get that out of the way.

## Using it

| Do this | How |
|---|---|
| Talk | Click **Call Jarvis**, or hold **Space** / the talk button for push-to-talk |
| Type | The console takes plain language: *"what's eating my RAM?"*, *"move my screenshots from Desktop into Pictures/Screens"* |
| Start a coding task | `/cc add input validation to the signup form and tests`, or *"have Claude Code fix the failing tests in api/"* |
| Reminders and routines | *"call me in 20 minutes about the oven"*, *"every weekday at 8:30 check my repos for failing CI and brief me"* |
| Stop everything | **Kill switch**. Cancels tasks and calls, denies pending approvals, pauses remote access and turns Serve off |

Pre-authorised PowerShell **routines** and app **aliases** go under `routines` and `apps` in
`%APPDATA%\JARVIS\config.json`. Routines run at the *standard* tier without asking for approval.

## Build from source

```powershell
git clone <this repo>; cd jarvis
py -3.12 -m venv .venv; .venv\Scripts\activate
pip install -r requirements-dev.txt
python -m pytest -q                      # tests
$env:PYTHONPATH="src"; python -m jarvis   # run from source
pyinstaller --noconfirm jarvis.spec      # -> dist\JARVIS\JARVIS.exe
dist\JARVIS\JARVIS.exe --selftest        # verifies the bundle (writes %APPDATA%\JARVIS\selftest.txt)
```

**Releases.** Push a tag (`git tag v1.0.0 && git push --tags`), or run *Build Windows EXE* manually from
the Actions tab. The workflow runs the tests, builds the one-folder bundle, smoke-tests the `.exe` (self-check
plus booting the daemon and confirming the API rejects unauthenticated requests), builds the Inno Setup
installer and a portable zip, uploads both as artifacts and attaches them to the GitHub Release.

CLI flags: `--minimized` (tray only), `--headless` (no windows), `--no-tray`, `--selftest`, `--version`.
Environment overrides are listed in [.env.example](.env.example).

## Security

Remote control of a PC is powerful. Read [SECURITY.md](SECURITY.md) for the boundaries and safe defaults.
In short: the server listens only on localhost, Tailscale (never Funnel) carries remote traffic, devices pair
with a one-time code, phones are capped at the *standard* tier, elevated actions need your explicit
approval, and everything goes into `%APPDATA%\JARVIS\logs\audit.jsonl`.

## Troubleshooting

- **Phone doesn't ring.** In ntfy, check the topic subscription and turn off battery optimisation for the
  ntfy app. Calls are suppressed during DND, quiet hours and cooldown; the HUD console logs why.
- **Calls need HTTPS.** Browsers only allow the microphone on HTTPS (Tailscale Serve provides it) or on
  `127.0.0.1`.
- **"Claude Code CLI not found".** Install it, run `claude` once, or set `claude_code.cli_path` in Settings.
- **Voice engine unavailable.** See `%APPDATA%\JARVIS\logs\voice-worker.log`. Set the speech engine to
  *Windows voice* to work without downloads.
- **Logs.** Use the tray menu → *Open logs folder*. Logs rotate and are capped at a few MB.

MIT licensed. J.A.R.V.I.S. is an original assistant inspired by sci-fi HUDs. It is not affiliated with any
film studio.
