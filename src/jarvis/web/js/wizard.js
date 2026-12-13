// First-run initialisation wizard (also used as the Settings screen).
import { api, fmt, toast } from "./api.js";

const STEPS = ["identity", "claude", "code", "remote", "phone", "performance", "finish"];

export function openWizard(state, { overlay, first = false, onSaved }) {
  const c = state.config;
  let step = 0;
  const changes = {};
  const ov = overlay(`<div class="panel modal" style="width:min(680px,100%)">
    <div class="steps">${STEPS.map(() => "<i></i>").join("")}</div><div id="wz-body"></div>
    <div class="modal-actions"><button class="btn" id="wz-back">Back</button>
    <span><button class="btn" id="wz-close">${first ? "Skip for now" : "Close"}</button>
    <button class="btn primary" id="wz-next">Next</button></span></div></div>`, { dismiss: !first });
  const body = ov.querySelector("#wz-body");
  const v = (id) => ov.querySelector("#" + id);
  const val = (path) => (path in changes ? changes[path] : path.split(".").reduce((o, k) => (o ? o[k] : undefined), c));
  const field = (id, path, label, hint = "", attrs = "") =>
    `<div class="field"><label for="${id}">${label}</label><input id="${id}" data-path="${path}" value="${fmt.esc(val(path) ?? "")}" ${attrs}>${hint ? `<div class="hint">${hint}</div>` : ""}</div>`;
  const check = (id, path, label) =>
    `<div class="field inline"><label for="${id}">${label}</label><input type="checkbox" id="${id}" data-path="${path}" ${val(path) ? "checked" : ""}></div>`;
  const select = (id, path, label, opts, hint = "") =>
    `<div class="field"><label for="${id}">${label}</label><select id="${id}" data-path="${path}">${opts.map(([k, l]) => `<option value="${k}" ${String(val(path)) === String(k) ? "selected" : ""}>${l}</option>`).join("")}</select>${hint ? `<div class="hint">${hint}</div>` : ""}</div>`;

  function collect() {
    body.querySelectorAll("[data-path]").forEach((n) => {
      const path = n.dataset.path;
      let value = n.type === "checkbox" ? n.checked : n.value;
      if (n.type === "number") value = Number(value);
      if (n.dataset.list !== undefined) value = String(value).split(",").map(x => x.trim()).filter(Boolean);
      if (n.dataset.secret !== undefined && (value === "••••" || value === "")) return;
      if (path === "anthropic_api_key" && (!value || value.startsWith("••••"))) return;
      if (path === "calls.ntfy_token" && value === "••••") return;
      const before = path.split(".").reduce((o, k) => (o ? o[k] : undefined), c);
      if (JSON.stringify(before) !== JSON.stringify(value) && String(before) !== String(value)) changes[path] = value;
    });
  }

  const pages = {
    identity: () => `<h1>INITIALISATION</h1><div class="sub">Good day. Let's configure your assistant — two minutes, tops.</div>
      ${field("f-title", "user_title", "How should I address you?", "e.g. sir, ma'am, or your name.")}
      <div class="note">Everything runs on this PC. Settings live in <code>%APPDATA%\\JARVIS</code>; your API key is encrypted with Windows DPAPI.</div>`,
    claude: () => `<h1>NEURAL LINK</h1><div class="sub">Claude powers my reasoning and tool use.</div>
      ${field("f-key", "anthropic_api_key", "Anthropic API key", "Create one at console.anthropic.com → API keys. Stored encrypted; leave blank to keep the current key.", 'type="password" autocomplete="off" placeholder="sk-ant-…"')}
      <div class="row2">${field("f-model", "model", "Model", "Default: claude-opus-5-5")}
      ${select("f-effort", "effort", "Reasoning effort (console)", [["low", "Low"], ["medium", "Medium"], ["high", "High"], ["xhigh", "Extra high"]])}</div>
      ${select("f-veffort", "voice_effort", "Reasoning effort (voice calls)", [["low", "Low — fastest replies"], ["medium", "Medium"], ["high", "High"]])}`,
    code: () => `<h1>CLAUDE CODE</h1><div class="sub">For coding, debugging and repository work I delegate to Claude Code.</div>
      ${field("f-ws", "claude_code.workspace", "Workspace folder", "Claude Code only ever runs inside this folder (e.g. C:\\Users\\you\\code).")}
      <div class="field"><label>CLI status</label><div class="note" id="cc-status">Checking…</div></div>
      <div class="row2">${field("f-budget", "claude_code.max_budget_usd", "Budget per task (USD)", "", 'type="number" min="0" step="0.5"')}
      ${field("f-timeout", "claude_code.timeout_min", "Timeout (minutes)", "", 'type="number" min="1"')}</div>
      ${select("f-pmode", "claude_code.permission_mode", "Permission mode", [["acceptEdits", "acceptEdits — edit files, allow-listed commands"], ["plan", "plan — read-only planning"], ["auto", "auto — classifier-approved actions"], ["dontAsk", "dontAsk — only allow-listed tools"]], "Tools allowed: " + fmt.esc((val("claude_code.allowed_tools") || []).join(", ")))}
      ${check("f-ccapi", "claude_code.use_api_key", "Bill Claude Code to the API key (off = use the CLI's own Claude login)")}`,
    remote: () => `<h1>REMOTE UPLINK & CALLS</h1><div class="sub">Tailscale keeps me private to your devices; ntfy rings your phone for free.</div>
      <div class="note" id="ts-box">Checking Tailscale…</div>
      ${field("f-url", "remote.public_url", "Tailscale HTTPS URL", "Filled in automatically when Serve is enabled.", 'placeholder="https://my-pc.tailXXXX.ts.net"')}
      <div class="note"><b>Phone ringing (ntfy):</b> install the free <b>ntfy</b> app (Android / iOS), tap +, and subscribe to<br>
      server <code>${fmt.esc(state.ntfy?.server || "https://ntfy.sh")}</code> · topic <code>${fmt.esc(state.ntfy?.topic || "")}</code><br>
      In the app, set this topic's urgent notifications to your ringtone. Keep the topic secret.</div>
      <div class="row2">${field("f-ntfy", "calls.ntfy_server", "ntfy server", "Self-host for full privacy.")}
      ${field("f-ntok", "calls.ntfy_token", "ntfy access token (optional)", "", 'type="password" autocomplete="off"')}</div>
      <div class="row2">${field("f-qs", "calls.quiet_start", "Quiet hours start", "", 'type="time"')}${field("f-qe", "calls.quiet_end", "Quiet hours end", "", 'type="time"')}</div>
      ${check("f-qon", "calls.quiet_hours_enabled", "Respect quiet hours")}
      ${check("f-fail", "calls.failures_bypass_quiet_hours", "Failures may ring during quiet hours")}
      ${select("f-rtier", "remote.max_tier", "Permission ceiling for paired phones", [["read_only", "Read-only"], ["standard", "Standard (recommended)"], ["elevated", "Elevated (approval still required)"]])}
      ${check("f-rappr", "remote.remote_can_approve_elevated", "Allow phones to approve elevated actions")}`,
    phone: () => `<h1>PHONE LINE</h1><div class="sub">Real calls to and from your actual phone number. Speech stays on this PC; no voice subscriptions.</div>
      <div class="note" id="tel-box">Checking line…</div>
      ${check("f-ten", "telephony.enabled", "Enable the phone line")}
      <div class="row2">${select("f-tkind", "telephony.transport", "Carrier", [["sip", "SIP trunk — pay-as-you-go number (Telnyx, VoIP.ms, Zadarma, Twilio…)"], ["bluetooth_hfp", "Spare Android phone over Bluetooth (free)"], ["gsm_modem", "USB GSM voice modem (free)"]])}
      ${field("f-tnum", "telephony.my_number", "Your cell number", "International format, e.g. +15551234567. The only number I will ever dial.", 'placeholder="+15551234567"')}</div>
      <div class="row2">${field("f-tpin", "telephony.pin", "Access code for calls to me", "Typed on your keypad when you call in (caller ID can be faked). Without it, phone calls are read-only.", 'type="password" inputmode="numeric" autocomplete="off" data-secret')}
      ${select("f-troute", "telephony.route", "When I need you", [["phone", "Ring your phone number (app if the line is down)"], ["both", "Phone number and app"], ["app", "App only (ntfy)"]])}</div>
      ${field("f-tallow", "telephony.allowed_callers", "Who may call me", "Comma-separated. Empty = only your cell. Everyone else is rejected without answering.", 'data-list placeholder="+15551234567"')}
      <div class="tel-sec" data-kind="sip">
        <div class="row2">${field("f-ssrv", "telephony.sip.server", "SIP server", "From your trunk, e.g. sip.telnyx.com · newyork1.voip.ms · sip.zadarma.com")}
        ${select("f-stp", "telephony.sip.transport", "Transport", [["udp", "UDP (most common)"], ["tcp", "TCP"], ["tls", "TLS (encrypted signalling)"]])}</div>
        <div class="row2">${field("f-susr", "telephony.sip.username", "SIP username")}
        ${field("f-spw", "telephony.sip.password", "SIP password", "Stored encrypted.", 'type="password" autocomplete="off" data-secret')}</div>
        <div class="row2">${field("f-sfrom", "telephony.sip.from_user", "Caller-ID user (optional)", "Some trunks want your Jarvis number here.")}
        ${select("f-sdial", "telephony.dial_template", "Dial format", [["{e164}", "+15551234567 (E.164)"], ["{digits}", "15551234567 (digits only)"]])}</div>
      </div>
      <div class="tel-sec" data-kind="bluetooth_hfp">
        <div class="note">Pair the spare phone with this PC (Bluetooth, allow calls/phone audio), enable USB debugging and install Android platform-tools.</div>
        <div class="row2">${field("f-hin", "telephony.hfp.input_device", "Caller audio device", "Usually contains “Hands-Free”.")}
        ${field("f-hout", "telephony.hfp.output_device", "Jarvis audio device")}</div>
        ${field("f-hadb", "telephony.hfp.adb_path", "adb path (blank = auto)")}
      </div>
      <div class="tel-sec" data-kind="gsm_modem">
        <div class="row2">${field("f-gport", "telephony.gsm.port", "Modem control port", "e.g. COM5")}
        ${select("f-gaud", "telephony.gsm.audio", "Call audio", [["device", "USB sound interface (SIM7600 / EC25)"], ["serial", "Serial voice port (Huawei)"]])}</div>
        <div class="row2">${field("f-gvp", "telephony.gsm.voice_port", "Voice port (serial audio)", "e.g. COM6")}
        ${field("f-gin", "telephony.gsm.input_device", "Audio device (sound interface)")}</div>
      </div>
      <div class="controls" style="justify-content:flex-start"><button class="btn" id="tel-apply">Save & connect</button>
      <button class="btn primary" id="tel-call">☎ Call my cell now (test)</button><button class="btn" id="tel-devs">List audio devices</button></div>
      <div class="hint" id="tel-msg"></div>`,
    performance: () => `<h1>PERFORMANCE</h1><div class="sub">Voice models load only during calls and unload when idle.</div>
      <div class="row2">${select("f-stt", "voice.stt_model", "Speech recognition", [["tiny.en", "tiny.en — fastest (~75 MB)"], ["base.en", "base.en — balanced (~145 MB)"], ["small.en", "small.en — accurate (~480 MB)"]])}
      ${select("f-voice", "voice.kokoro_voice", "Voice", [["bm_george", "George — British, composed"], ["bm_lewis", "Lewis — British, deeper"], ["bm_daniel", "Daniel — British, crisp"], ["bm_fable", "Fable — British, warm"]])}</div>
      <div class="row2">${field("f-thr", "voice.cpu_threads", "Inference threads (0 = auto: half your cores, max 4)", "", 'type="number" min="0" max="16"')}
      ${field("f-idle", "voice.idle_unload_s", "Unload voice models after (seconds idle)", "", 'type="number" min="5"')}</div>
      ${select("f-tts", "voice.tts_engine", "Speech engine", [["kokoro", "Kokoro (neural, recommended)"], ["piper", "Piper (requires piper-tts)"], ["sapi", "Windows voice (no download)"]])}
      ${check("f-prio", "voice.low_priority", "Run voice inference at below-normal priority (never steals frames from games)")}
      ${check("f-ww", "voice.wakeword_enabled", "“Hey Jarvis” wake word (uses ~1-3% CPU continuously; needs restart)")}
      ${check("f-auto", "autostart", "Start with Windows (minimised to tray)")}`,
    finish: () => `<h1>ALL SYSTEMS NOMINAL</h1><div class="sub">Ready when you are.</div>
      <div class="note">• Hold <b>Space</b> or the talk button to speak; <b>Call Jarvis</b> for hands-free.<br>
      • Pair your phone from <b>Pair phone</b>, then install J.A.R.V.I.S. Comms from the browser menu.<br>
      • The first call downloads the voice models once (~250 MB).</div>
      <div class="controls" style="justify-content:flex-start"><button class="btn" id="wz-preload">Pre-load voice now</button>
      <button class="btn" id="wz-test">Send a test call</button></div><div class="hint" id="wz-msg"></div>`,
  };

  async function enhance(name) {
    if (name === "code") {
      try { const r = await api("/api/claude-code/check"); v("cc-status").innerHTML = r.cli ? `<span class="ok-text">Found</span> <code>${fmt.esc(r.cli)}</code> ${fmt.esc(r.version)}` : `<span class="bad-text">Not found.</span> Install Claude Code (see code.claude.com), run <code>claude</code> once to sign in, then reopen Settings.`; }
      catch (e) { v("cc-status").textContent = e.message; }
    }
    if (name === "remote") {
      const box = v("ts-box");
      const render = (st) => {
        box.innerHTML = !st.installed ? `Tailscale not found — install it from <code>tailscale.com/download</code> and sign in (same account on your phone).`
          : `Tailscale <b>${st.running ? "running" : "stopped"}</b> · ${fmt.esc(st.dns_name || "")} · Serve: <b class="${st.serving ? "ok-text" : "bad-text"}">${st.serving ? "on" : "off"}</b>
             <div class="controls" style="justify-content:flex-start;margin-top:8px"><button class="btn primary" id="ts-en">${st.serving ? "Re-apply" : "Enable"} Tailscale Serve</button></div>`;
        const b = box.querySelector("#ts-en");
        if (b) b.onclick = async () => {
          try { const r = await api("/api/tailscale/serve", { method: "POST", body: { enable: true } }); render(r.status); if (r.status.url) { v("f-url").value = r.status.url; } if (!r.ok) toast(r.output); }
          catch (e) { toast(e.message); }
        };
      };
      try { render(await api("/api/tailscale")); } catch (e) { box.textContent = e.message; }
    }
    if (name === "phone") {
      const box = v("tel-box");
      const kind = v("f-tkind");
      const show = () => body.querySelectorAll(".tel-sec").forEach(n => n.classList.toggle("hidden", n.dataset.kind !== kind.value));
      kind.onchange = show; show();
      const paint = (st) => {
        const l = st.line || {};
        const cls = { registered: "ok-text", ready: "ok-text", failed: "bad-text" }[l.state] || "";
        box.innerHTML = `Line: <b class="${cls}">${fmt.esc((l.state || "disabled").toUpperCase())}</b> ${l.detail ? "· " + fmt.esc(l.detail) : ""}`;
      };
      try { paint(await api("/api/telephony")); } catch (e) { box.textContent = e.message; }
      v("tel-apply").onclick = async () => { if (await save(false)) { v("tel-msg").textContent = "Saved — connecting…"; setTimeout(async () => { try { paint(await api("/api/telephony")); v("tel-msg").textContent = ""; } catch { /* */ } }, 2500); } };
      v("tel-call").onclick = async () => { try { if (!(await save(false))) return; const r = await api("/api/telephony/test", { method: "POST" }); v("tel-msg").textContent = r.message; } catch (e) { v("tel-msg").textContent = e.message; } };
      v("tel-devs").onclick = async () => {
        try { const r = await api("/api/telephony/audio-devices"); v("tel-msg").innerHTML = r.devices.map(d => d.error ? fmt.esc(d.error) : `${d.index}: ${fmt.esc(d.name)} (${d.inputs} in / ${d.outputs} out)`).join("<br>"); }
        catch (e) { v("tel-msg").textContent = e.message; }
      };
    }
    if (name === "finish") {
      v("wz-preload").onclick = async () => {
        v("wz-msg").textContent = "Loading voice engine (first time downloads the models)…";
        try { const r = await api("/api/voice/preload", { method: "POST" }); v("wz-msg").textContent = `Voice ready (${r.voice.engine}); cached ${r.cached} phrases.`; }
        catch (e) { v("wz-msg").textContent = e.message; }
      };
      v("wz-test").onclick = async () => { try { const r = await api("/api/calls/test", { method: "POST" }); v("wz-msg").textContent = r.message; } catch (e) { v("wz-msg").textContent = e.message; } };
    }
  }

  function render() {
    ov.querySelectorAll(".steps i").forEach((n, i) => n.classList.toggle("on", i <= step));
    body.innerHTML = pages[STEPS[step]]();
    v("wz-back").style.visibility = step ? "visible" : "hidden";
    v("wz-next").textContent = step === STEPS.length - 1 ? "Save & finish" : (step === STEPS.length - 2 ? "Save" : "Next");
    enhance(STEPS[step]);
  }

  async function save(final) {
    collect();
    const payload = { ...changes };
    if (final) payload.setup_complete = true;
    if (!Object.keys(payload).length) return true;
    try {
      const r = await api("/api/settings", { method: "POST", body: { changes: payload } });
      Object.assign(c, r.config); Object.keys(changes).forEach(k => delete changes[k]);
      onSaved && onSaved(r.config);
      return true;
    } catch (e) { toast(e.message); return false; }
  }

  v("wz-back").onclick = () => { collect(); step = Math.max(0, step - 1); render(); };
  v("wz-next").onclick = async () => {
    collect();
    if (step === STEPS.length - 2) { if (!(await save(false))) return; }
    if (step === STEPS.length - 1) { if (await save(true)) { ov.remove(); toast("Configuration saved."); } return; }
    step++; render();
  };
  v("wz-close").onclick = async () => { if (!first) await save(false); ov.remove(); };
  render();
}
