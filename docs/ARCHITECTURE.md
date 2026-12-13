# Architecture

## Processes

```mermaid
flowchart LR
  subgraph PC["Windows PC"]
    D["JARVIS.exe — daemon<br/>asyncio · aiohttp on 127.0.0.1:8765<br/>tray · scheduler · tasks · auth · audit<br/>~50 MB idle"]
    H["JARVIS.exe --hud<br/>pywebview / WebView2<br/>(only while the window is open)"]
    V["JARVIS.exe --voice-worker<br/>faster-whisper INT8 + Kokoro ONNX<br/>(only during calls, killed 60 s after)"]
    W["JARVIS.exe --wakeword-worker<br/>(optional, off by default)"]
    CC["claude -p --output-format stream-json<br/>(per Claude Code task)"]
    TS["tailscaled<br/>tailscale serve --https=443 → 127.0.0.1:8765"]
  end
  P["Phone: J.A.R.V.I.S. Comms PWA"]
  N["ntfy (ntfy.sh or self-hosted)"]
  A["Claude API"]
  D <--> H
  D <-- "authkey'd local socket" --> V
  D <--> W
  D --> CC
  D --> A
  D -- "urgent push + Answer link" --> N --> P
  P <-- "HTTPS / WSS over WireGuard" --> TS <--> D
```

Each heavy component runs in **its own short-lived process**. That is how the daemon keeps a small footprint:
when a call ends, the OS reclaims the voice worker's entire address space, which an in-process unload can't
do because native libraries keep their memory mapped.

## Resource budget and how it is enforced in code

| Budget | Mechanism (file) |
|---|---|
| Idle CPU < 1 % | Everything is event-driven. The scheduler sleeps until the next due job (`tasks/scheduler.py`); telemetry runs only while a visible HUD subscribes (`system/telemetry.py`); there are no polling loops. |
| Idle RAM ~50 MB | Heavy modules (`anthropic`, `numpy`, ONNX, CTranslate2, pywebview) are never imported by the daemon at start. Claude loads lazily. `_idle_trimmer` returns pages to the OS once everything is quiet (`app.py`, `system/memory.py`). |
| 0 MB voice when idle | `VoiceEngine` refcounts users. When the last release happens it starts a timer (`voice.idle_unload_s`, default 60 s), warms the phrase cache, then terminates the worker (`voice/engine.py`). |
| Flat ONNX RAM | `enable_cpu_mem_arena=False`, `enable_mem_pattern=False`, sequential execution (`voice/tts.py`). |
| No FPS drops | Threads = min(4, physical/2), and `OMP/MKL/OPENBLAS` are capped **before** imports. The worker runs at BELOW_NORMAL priority (`voice/worker.py`). |
| HUD rendering | The reactor runs at 60 fps when active and 24 fps on standby, and stops on `visibilitychange`. Telemetry unsubscribes while hidden (`web/js/reactor.js`, `web/js/hud.js`). |
| Instant alerts | Common phrases are pre-synthesised to `%APPDATA%\JARVIS\cache\phrases\*.wav` and played with `winsound` or streamed straight to the phone without any model (`voice/phrase_cache.py`). |
| Logs capped | App log 3 × 1 MB, audit log 5 × 1 MB, rotating (`logging_setup.py`, `audit.py`). |
| Bundle size | Model weights download on first use. PyAV/FFmpeg (~100 MB) is excluded and stubbed because only raw PCM is decoded (`voice/stt.py`, `jarvis.spec`). |

## A call, end to end

1. **Trigger.** `TaskManager` finishes a Claude Code run, and `Jarvis._on_task_finished` asks
   `CallManager.place_call`. That checks the kill switch, DND, quiet hours, cooldown, hourly cap and whether
   a call is already in progress, then pushes through `NtfyRinger` with an *Answer* link
   `https://<pc>.ts.net/comms/?call=<id>` and broadcasts `incoming_call` to any open HUD.
2. **Answer.** The PWA opens `/ws/voice`, authenticates in its first message with the device token, and sends
   `{start, call}`.
3. **Uplink.** `CallSession` plays the cached "Establishing uplink" phrase immediately while
   `VoiceEngine.acquire()` spawns the worker, then speaks the briefing.
4. **Listening.** The browser captures with `echoCancellation/noiseSuppression/autoGainControl` → AudioWorklet
   downsamples to 16 kHz int16 → WebSocket. A pure-Python energy VAD (adaptive noise floor) segments speech.
   Speech detected while Jarvis is talking is treated as **barge-in**: the turn is cancelled and the phone's
   playback buffer flushed.
5. **Thinking.** The worker transcribes the utterance, then `Brain.ask()` streams Claude's reply.
   `SentenceSplitter` hands each finished sentence to TTS, so Jarvis starts speaking before Claude has
   finished. Tools run through `Toolbox.run` (schema validation → tier check → human approval for elevated
   actions, which can be given by voice → audit).
6. **Hang up** (or say "goodbye"). The session releases the engine, and 60 s later the worker exits.

The transport is an interface (`comms/transports.py`). The default is full-duplex PCM over an authenticated
WebSocket inside Tailscale's WireGuard tunnel. It needs no Opus or DTLS stack in Python, keeps CPU low and
still benefits from the browser's echo cancellation. A SIP softphone or USB GSM modem carrier can be
registered with `register_transport()`, and another outbound ringer can implement `Ringer.ring()`.

## File tree

```
.github/workflows/   ci.yml (lint+tests on Windows & Linux) · build-exe.yml (PyInstaller + Inno Setup + Release)
installer/           jarvis.iss (per-user installer) · version_info.txt
scripts/             entry.py (PyInstaller entry) · make_icons.py
jarvis.spec          PyInstaller one-folder build
src/jarvis/
  __main__.py        CLI: daemon / --hud / --voice-worker / --wakeword-worker / --selftest
  app.py             Jarvis core: wiring, flags, kill switch, autonomous call-backs, idle trimmer
  config.py          JSON config + env overrides + DPAPI-protected secrets
  security/          auth.py (local token, pairing, device tokens) · permissions.py (tiers, paths, approvals)
  server/http.py     REST API, static HUD, /ws/events, /ws/voice, CSP, host allow-list
  brain/             claude.py (manual tool loop, streaming, refusal fallbacks) · tools.py · persona.py
  tasks/             claude_code.py (headless runner) · manager.py (queue) · scheduler.py
  voice/             engine.py · worker.py · stt.py · tts.py · vad.py · session.py · phrase_cache.py · wakeword.py
  comms/             calls.py (policy) · notify.py (ntfy) · transports.py (plug-in carriers)
  system/            telemetry.py · actions.py · tailscale.py · autostart.py · memory.py
  desktop/           tray.py · hud_window.py · icon.py
  web/               index.html (HUD) · comms.html (PWA) · css/ · js/ · sw.js · manifest
tests/               49 unit + API smoke tests
```
