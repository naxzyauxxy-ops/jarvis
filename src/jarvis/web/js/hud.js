// Desktop / remote HUD controller.
import { api, Auth, EventSocket, fmt, el, toast, hashFlags } from "./api.js";
import { Reactor, STATE_INFO } from "./reactor.js";
import { VoiceCall, Ringtone } from "./voice.js";
import { openWizard } from "./wizard.js";

const $ = (id) => document.getElementById(id);
const S = { state: null, phone: null, phoneLevel: { mic: 0, out: 0 }, tel: null, call: null, ringing: null, busy: false, netHist: [], chatLine: null, local: false };
const reactor = new Reactor($("reactor"));
const ringtone = new Ringtone();
const events = new EventSocket();

if (!Auth.token) { location.replace("/comms/"); }

// ---------------------------------------------------------------- gauges
function gauge(id, label) {
  const C = 2 * Math.PI * 40, arc = C * 0.75;
  $(id).innerHTML = `<svg viewBox="0 0 100 100"><circle class="ticks" cx="50" cy="50" r="47"/>
    <circle class="track" cx="50" cy="50" r="40" stroke-dasharray="${arc} ${C}" transform="rotate(135 50 50)"/>
    <circle class="val" cx="50" cy="50" r="40" stroke-dasharray="${arc} ${C}" stroke-dashoffset="${arc}" transform="rotate(135 50 50)"/></svg>
    <div class="num"><span>—</span><small>${label}</small></div>`;
  const node = $(id), val = node.querySelector(".val"), num = node.querySelector(".num span");
  return (pct, text) => {
    const p = Math.max(0, Math.min(100, pct || 0));
    val.style.strokeDashoffset = arc - (arc * p) / 100;
    num.textContent = text ?? (pct == null ? "—" : Math.round(p) + "%");
    node.classList.toggle("hot", p >= 75 && p < 90); node.classList.toggle("crit", p >= 90);
  };
}
const G = { cpu: gauge("g-cpu", "CPU"), ram: gauge("g-ram", "MEMORY"), gpu: gauge("g-gpu", "GPU"), temp: gauge("g-temp", "THERMAL") };

function renderTelemetry(t) {
  S.tel = t;
  G.cpu(t.cpu); G.ram(t.ram_pct);
  const gpu = (t.gpus || [])[0];
  G.gpu(gpu ? gpu.util : null, gpu ? undefined : "N/A");
  const temp = gpu ? Math.max(gpu.temp || 0, t.cpu_temp || 0) : t.cpu_temp;
  G.temp(temp ? temp : null, temp ? Math.round(temp) + "°" : "N/A");
  const cores = $("cores");
  if (cores.children.length !== (t.cpu_per_core || []).length) cores.innerHTML = (t.cpu_per_core || []).map(() => "<i></i>").join("");
  (t.cpu_per_core || []).forEach((v, i) => cores.children[i].style.setProperty("--h", v + "%"));
  const scale = (b) => Math.min(100, (Math.log10(1 + b / 1024) / 5) * 100);
  $("b-up").style.width = scale(t.net_up) + "%"; $("m-up").textContent = fmt.rate(t.net_up);
  $("b-down").style.width = scale(t.net_down) + "%"; $("m-down").textContent = fmt.rate(t.net_down);
  $("b-disk").style.width = (t.disk_pct || 0) + "%"; $("m-disk").textContent = t.disk_pct != null ? t.disk_pct.toFixed(0) + "%" : "—";
  if (gpu) { const p = (gpu.mem_used / gpu.mem_total) * 100; $("b-vram").style.width = p + "%"; $("m-vram").textContent = fmt.bytes(gpu.mem_used); }
  else $("m-vram").textContent = "n/a";
  if (t.battery) { $("b-bat").style.width = t.battery.percent + "%"; $("m-bat").textContent = Math.round(t.battery.percent) + "%" + (t.battery.plugged ? " ⚡" : ""); }
  else $("m-bat").textContent = "AC";
  $("m-rss").textContent = fmt.bytes(t.daemon_rss);
  $("m-dcpu").textContent = (t.daemon_cpu || 0).toFixed(1) + "%";
  const v = t.voice || {};
  $("m-voice").textContent = `${v.state || "offline"} · ${v.worker_rss ? fmt.bytes(v.worker_rss) : "0 MB"}`;
  $("m-clients").textContent = `${t.remote_clients || 0} device${t.remote_clients === 1 ? "" : "s"}`;
  if (t.usage) $("m-tokens").textContent = `${(t.usage.input / 1000).toFixed(1)}k in · ${(t.usage.output / 1000).toFixed(1)}k out`;
  S.netHist.push([t.net_up, t.net_down]); if (S.netHist.length > 60) S.netHist.shift();
  drawSpark();
}

function drawSpark() {
  const c = $("spark"), dpr = Math.min(devicePixelRatio || 1, 2), w = c.clientWidth, h = c.clientHeight;
  if (!w) return;
  c.width = w * dpr; c.height = h * dpr; const g = c.getContext("2d"); g.scale(dpr, dpr);
  const max = Math.max(10240, ...S.netHist.flat());
  [[1, "rgba(0,240,255,.9)"], [0, "rgba(30,144,255,.7)"]].forEach(([k, col]) => {
    g.beginPath(); g.strokeStyle = col; g.lineWidth = 1.2;
    S.netHist.forEach((p, i) => { const x = (i / 59) * w, y = h - (p[k] / max) * (h - 4) - 2; i ? g.lineTo(x, y) : g.moveTo(x, y); });
    g.stroke();
  });
}

// ---------------------------------------------------------------- console log
function log(text, cls = "", ts = Date.now() / 1000) {
  const box = $("log");
  const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  const line = el(`<div class="ln ${cls}"><span class="t">${fmt.time(ts)}</span><span class="x"></span></div>`);
  line.querySelector(".x").textContent = text;
  box.appendChild(line);
  while (box.children.length > 600) box.firstChild.remove();
  if (atBottom) box.scrollTop = box.scrollHeight;
  return line.querySelector(".x");
}

// ---------------------------------------------------------------- state rendering
function computeState() {
  if (S.state?.flags?.kill_switch) return "alert";
  if (S.call) return S.callState || "connecting";
  const pa = S.phone?.active;
  if (pa) return pa.state === "active" ? (S.callState || "connecting") : "calling";
  if (S.ringing) return "calling";
  if (S.busy) return "processing";
  if ((S.state?.tasks || []).some(t => t.status === "running")) return "claude_code";
  return "standby";
}
function renderStage() {
  const st = computeState();
  reactor.setState(st);
  const info = STATE_INFO[st];
  const lab = $("state-label");
  lab.textContent = info.label; lab.className = "state-label " + info.cls;
}

function renderFlags() {
  const f = S.state.flags;
  $("pill-kill").classList.toggle("hidden", !f.kill_switch);
  $("pill-dnd").classList.toggle("hidden", !f.dnd);
  const rp = $("pill-remote"); rp.classList.remove("hidden");
  rp.textContent = f.remote_paused ? "REMOTE PAUSED" : "REMOTE ARMED"; rp.className = "pill " + (f.remote_paused ? "warn" : "ok");
  $("q-kill").classList.toggle("active", f.kill_switch);
  $("q-kill").textContent = f.kill_switch ? "⏻ Release kill switch" : "⏻ Kill switch";
  $("q-remote").classList.toggle("active", f.remote_paused);
  $("q-remote").textContent = f.remote_paused ? "Resume remote" : "Pause remote";
  $("q-dnd").classList.toggle("active", f.dnd);
  renderStage();
}

function renderTasks() {
  const tasks = S.state.tasks || [];
  const active = tasks.filter(t => ["running", "queued"].includes(t.status)).length;
  $("task-count").textContent = `${active} ACTIVE`;
  const box = $("tasks");
  if (!tasks.length) { box.innerHTML = `<div class="empty">NO TASKS YET — TRY “/cc add a README”</div>`; return; }
  box.innerHTML = "";
  tasks.forEach(t => {
    const dur = t.started ? Math.round(((t.finished || Date.now() / 1000) - t.started) / 60) + "m" : "";
    const node = el(`<div class="task ${t.status}">
      <div class="row"><div class="title"></div><span class="chip s-${t.status}">${t.status}</span></div>
      <div class="meta">${fmt.esc(t.id)} · ${fmt.ago(t.created)} ${dur ? "· " + dur : ""} ${t.cost ? "· $" + t.cost.toFixed(2) : ""}</div>
      ${t.status === "running" ? '<div class="progress"></div>' : ""}</div>`);
    node.querySelector(".title").textContent = t.title;
    node.onclick = () => showTask(t.id);
    box.appendChild(node);
  });
  renderStage();
}

async function showTask(id) {
  try {
    const { task } = await api(`/api/tasks/${id}`);
    const ov = overlay(`<div class="panel modal" style="width:min(860px,100%)"><h1>TASK ${fmt.esc(task.id)}</h1>
      <div class="sub"></div><div class="note" id="tk-result" style="white-space:pre-wrap"></div>
      <div class="log scroll" id="tk-log" style="max-height:46vh;font-family:var(--mono);font-size:12px"></div>
      <div class="modal-actions"><span>${task.status === "running" ? '<button class="btn danger" id="tk-cancel">Cancel task</button>' : ""}</span>
      <button class="btn" data-close>Close</button></div></div>`);
    ov.querySelector(".sub").textContent = `${task.title} — ${task.status} — ${task.workspace}`;
    ov.querySelector("#tk-result").textContent = task.result || "(running…)";
    const lg = ov.querySelector("#tk-log");
    (task.log || []).forEach(l => { const d = document.createElement("div"); d.className = "ln task"; d.textContent = l; lg.appendChild(d); });
    lg.scrollTop = lg.scrollHeight;
    const c = ov.querySelector("#tk-cancel"); if (c) c.onclick = async () => { await api(`/api/tasks/${id}/cancel`, { method: "POST" }); ov.remove(); };
  } catch (e) { toast(e.message); }
}

function renderApprovals() {
  const list = S.state.approvals || [];
  const box = $("approvals");
  $("approvals-panel").style.borderColor = list.length ? "var(--amber)" : "";
  if (!list.length) { box.innerHTML = `<div class="empty">NO PENDING REQUESTS</div>`; return; }
  box.innerHTML = "";
  list.forEach(a => {
    const node = el(`<div class="approval"><div class="who"></div><p></p>
      <div class="controls" style="justify-content:flex-start"><button class="btn green">Authorise</button><button class="btn danger">Deny</button></div></div>`);
    node.querySelector(".who").textContent = `REQUESTED BY ${a.actor.toUpperCase()} · ${a.channel.toUpperCase()}`;
    node.querySelector("p").textContent = a.summary;
    const [ok, no] = node.querySelectorAll("button");
    ok.onclick = () => resolveApproval(a.id, true); no.onclick = () => resolveApproval(a.id, false);
    box.appendChild(node);
  });
}
async function resolveApproval(id, approve) {
  try { await api(`/api/approvals/${id}`, { method: "POST", body: { approve } }); } catch (e) { toast(e.message); }
}

function renderCalls() {
  const calls = S.state.calls || [];
  const box = $("calls");
  if (!calls.length) { box.innerHTML = `<div class="empty">NO CALLS</div>`; return; }
  box.innerHTML = "";
  calls.slice(0, 15).forEach(c => {
    const r = el(`<div class="call-row"><span></span><span class="st"></span></div>`);
    r.children[0].textContent = `${c.direction === "outbound" ? "↗" : "↙"} ${c.reason}`.slice(0, 48);
    r.children[1].textContent = `${c.state} · ${fmt.ago(c.created)}`;
    r.children[1].className = "st " + ({ missed: "bad-text", ended: "", active: "ok-text" }[c.state] || "");
    box.appendChild(r);
  });
}

function upsert(list, item, key = "id") {
  const i = list.findIndex(x => x[key] === item[key]);
  if (i >= 0) list[i] = item; else list.unshift(item);
}

// ---------------------------------------------------------------- telephony
const TEL_KIND = { sip: "SIP TRUNK", bluetooth_hfp: "BT PHONE", gsm_modem: "GSM MODEM" };
function renderTelephony() {
  const t = S.phone; if (!t) return;
  const l = t.line || {}, st = t.enabled ? (l.state || "failed") : "disabled";
  $("tel-kind").textContent = t.enabled ? (TEL_KIND[t.transport] || t.transport.toUpperCase()) : "OFF";
  $("tel-dot").className = "dot " + ({ registered: "ok", ready: "ok", registering: "warn", failed: "bad" }[st] || "");
  $("tel-state").textContent = { registered: "REGISTERED", ready: "LINE READY", registering: "REGISTERING…", failed: "LINE FAULT",
    disabled: "LINE DISABLED", stopped: "LINE OFFLINE" }[st] || st.toUpperCase();
  $("tel-num").textContent = t.my_number || "";
  $("tel-detail").textContent = t.enabled ? (l.detail || "") : "Set up a phone number in Settings → Phone line.";
  $("tel-detail").title = $("tel-detail").textContent;
  const a = t.active;
  $("tel-call").classList.toggle("hidden", !a);
  $("tel-test").classList.toggle("hidden", !!a);
  $("tel-test").disabled = !(st === "registered" || st === "ready");
  if (a) {
    $("tel-dir").textContent = a.direction === "inbound" ? "⇙" : "⇗";
    $("tel-who").textContent = (a.direction === "inbound" ? "FROM " : "TO ") + a.number + (a.state === "active" ? "" : " · " + a.state.toUpperCase());
    tickPhoneTimer();
  }
  // waveform: drive the reactor from the phone line's levels while a phone call is up
  if (a && a.state === "active" && !S.call) reactor.setLevelSource(phoneBins);
  else if (!S.call) reactor.setLevelSource(null);
  renderStage();
}
const phoneBinArr = new Uint8Array(64);
function phoneBins() {
  const lv = Math.max(S.phoneLevel.out || 0, S.phoneLevel.mic || 0);
  const t = performance.now() / 1000;
  for (let i = 0; i < phoneBinArr.length; i++) {
    const shape = Math.exp(-((i - 14) ** 2) / 220) + 0.35 * Math.exp(-((i - 34) ** 2) / 90);
    phoneBinArr[i] = Math.min(255, 255 * lv * shape * (0.75 + 0.25 * Math.sin(t * 9 + i * 0.7)));
  }
  S.phoneLevel.out *= 0.92; S.phoneLevel.mic *= 0.92;  // decay between level events
  return phoneBinArr;
}
function tickPhoneTimer() {
  const a = S.phone?.active;
  if (!a) return;
  const secs = a.answered_at ? Math.max(0, Math.floor(Date.now() / 1000 - a.answered_at)) : 0;
  $("tel-timer").textContent = `${String(Math.floor(secs / 60)).padStart(2, "0")}:${String(secs % 60).padStart(2, "0")}`;
}
$("tel-test").onclick = async () => {
  try { const r = await api("/api/telephony/test", { method: "POST" }); log(r.message, r.ok ? "warn" : "err"); if (!r.ok) toast(r.message); }
  catch (e) { toast(e.message); }
};
$("tel-hang").onclick = async () => { try { await api("/api/telephony/hangup", { method: "POST" }); } catch (e) { toast(e.message); } };

// ---------------------------------------------------------------- overlays
function overlay(html, { dismiss = true } = {}) {
  const ov = el(`<div class="overlay">${html}</div>`);
  $("overlays").appendChild(ov);
  ov.querySelectorAll("[data-close]").forEach(b => b.onclick = () => ov.remove());
  if (dismiss) ov.addEventListener("click", (e) => { if (e.target === ov) ov.remove(); });
  return ov;
}

function showIncoming(call) {
  S.ringing = call; renderStage();
  if (document.getElementById("ring-ov")) return;
  ringtone.start();
  const ov = overlay(`<div class="panel modal ring-screen" id="ring-ov"><div class="pulse"></div>
    <div class="caller">J.A.R.V.I.S.</div><div class="reason"></div>
    <div class="controls"><button class="btn green big" id="r-ans">✆ Answer</button><button class="btn danger big" id="r-dec">✕ Decline</button></div></div>`, { dismiss: false });
  ov.querySelector(".reason").textContent = call.reason;
  ov.querySelector("#r-ans").onclick = () => { stopRing(); startCall({ callId: call.id }); };
  ov.querySelector("#r-dec").onclick = async () => { stopRing(); try { await api(`/api/calls/${call.id}/decline`, { method: "POST" }); } catch { /* */ } };
}
function stopRing() {
  ringtone.stop(); S.ringing = null;
  const r = document.getElementById("ring-ov"); if (r) r.closest(".overlay").remove();
  renderStage();
}

// ---------------------------------------------------------------- voice
async function startCall({ callId = null, mode = "vad" } = {}) {
  if (S.call) return S.call;
  const call = new VoiceCall({
    callId, mode,
    onState: (st) => { S.callState = st; renderStage(); },
    onTranscript: (role, text) => log(text, role === "user" ? "user" : "jarvis"),
    onError: (m) => { log(m, "err"); toast(m); },
    onEnded: (why) => { S.call = null; S.callState = null; reactor.setLevelSource(null); setCallUi(false); log(`Call ended (${why})`, "warn"); renderStage(); },
  });
  S.call = call; S.callState = "connecting"; setCallUi(true); renderStage();
  try { await call.start(); reactor.setLevelSource(() => call.levels()); log(callId ? "Answered call" : "Calling J.A.R.V.I.S.…", "warn"); }
  catch (e) { toast(e.message); call.cleanup("error"); }
  return call;
}
function setCallUi(on) {
  $("btn-call").classList.toggle("hidden", on); $("btn-hangup").classList.toggle("hidden", !on);
}
$("btn-call").onclick = () => startCall();
$("btn-hangup").onclick = () => S.call && S.call.hangup();

// Push-to-talk: hold button or Space (outside inputs). The PTT session stays open briefly between presses.
let pttIdle = null;
async function pttDown() {
  clearTimeout(pttIdle);
  $("btn-ptt").classList.add("active");
  if (!S.call) { const c = await startCall({ mode: "ptt" }); await new Promise(r => setTimeout(r, 400)); if (!c?.active) return; }
  if (S.call?.mode === "ptt") S.call.ptt(true);
}
function pttUp() {
  $("btn-ptt").classList.remove("active");
  if (S.call?.mode === "ptt") { S.call.ptt(false); pttIdle = setTimeout(() => S.call?.mode === "ptt" && S.call.hangup(), 90000); }
}
const ptt = $("btn-ptt");
ptt.addEventListener("pointerdown", (e) => { e.preventDefault(); pttDown(); });
ptt.addEventListener("pointerup", pttUp); ptt.addEventListener("pointerleave", () => ptt.classList.contains("active") && pttUp());
let spaceHeld = false;
addEventListener("keydown", (e) => { if (e.code === "Space" && !spaceHeld && !/INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName)) { spaceHeld = true; e.preventDefault(); pttDown(); } });
addEventListener("keyup", (e) => { if (e.code === "Space" && spaceHeld) { spaceHeld = false; pttUp(); } });

// ---------------------------------------------------------------- commands
const HELP = `Commands:
  <anything>          talk to J.A.R.V.I.S. (Claude) — he can run tools on this PC
  /cc <task>          start a Claude Code task in your workspace
  /call               ring your phone (test call)
  /clear              clear the console and start a fresh conversation
  /audit              show the latest audit-log entries (desktop only)`;

$("cmd-form").onsubmit = async (e) => {
  e.preventDefault();
  const input = $("cmd"), text = input.value.trim();
  if (!text) return;
  input.value = "";
  if (text === "/help") return log(HELP);
  if (text === "/clear") { $("log").innerHTML = ""; await api("/api/chat/reset", { method: "POST" }).catch(() => {}); return; }
  if (text === "/call") return testCall();
  if (text === "/audit") {
    try { const { entries } = await api("/api/audit"); entries.slice(-25).forEach(en => log(`${en.action} · ${en.actor} · ${JSON.stringify(Object.fromEntries(Object.entries(en).filter(([k]) => !["ts", "action", "actor"].includes(k))))}`, "task", en.ts)); }
    catch (er) { toast(er.message); }
    return;
  }
  if (text.startsWith("/cc ")) return startClaudeCode(text.slice(4));
  if (S.call) { S.call.sendText(text); log(text, "user"); return; }
  log(text, "user");
  const id = Math.random().toString(36).slice(2);
  S.chatId = id; S.chatLine = null; S.busy = true; renderStage();
  try { await api("/api/chat", { method: "POST", body: { text, id } }); }
  catch (er) { log(er.message, "err"); }
  finally { S.busy = false; renderStage(); }
};

async function startClaudeCode(task) {
  if (!task.trim()) return;
  try { const { task: t } = await api("/api/tasks/claude-code", { method: "POST", body: { task } }); log(`Claude Code task ${t.id} started in ${t.workspace}`, "tool"); }
  catch (e) { log(e.message, "err"); }
}
async function testCall() {
  try { const r = await api("/api/calls/test", { method: "POST" }); log(r.message, r.ok ? "warn" : "err"); } catch (e) { log(e.message, "err"); }
}

// ---------------------------------------------------------------- quick actions
async function setFlag(body) { try { S.state.flags = await api("/api/flags", { method: "POST", body }); renderFlags(); } catch (e) { toast(e.message); } }
$("q-kill").onclick = () => {
  if (S.state.flags.kill_switch) return setFlag({ kill_switch: false });
  const ov = overlay(`<div class="panel modal"><h1 class="bad-text">ENGAGE KILL SWITCH?</h1>
    <div class="sub">Cancels every running task and Claude Code session, ends any call, denies pending approvals,
    pauses remote access${S.local ? " and turns Tailscale Serve off" : ""}. Only the desktop can release it.</div>
    <div class="modal-actions"><button class="btn" data-close>Abort</button><button class="btn danger" id="k-go">Engage</button></div></div>`);
  ov.querySelector("#k-go").onclick = () => { ov.remove(); setFlag({ kill_switch: true }); };
};
$("q-remote").onclick = () => setFlag({ remote_paused: !S.state.flags.remote_paused });
$("q-dnd").onclick = () => setFlag({ dnd: !S.state.flags.dnd });
$("q-test").onclick = testCall;
$("q-cc").onclick = () => {
  const ov = overlay(`<div class="panel modal"><h1>CLAUDE CODE</h1><div class="sub">Runs headlessly in your workspace. You'll get a call when it's done.</div>
    <div class="field"><label>Task</label><textarea id="cc-task" rows="6" placeholder="e.g. Add input validation to the signup form and write tests for it."></textarea></div>
    <div class="field"><label>Subfolder (optional)</label><input id="cc-ws" placeholder="relative to the workspace"></div>
    <div class="modal-actions"><button class="btn" data-close>Cancel</button><button class="btn primary" id="cc-go">Launch</button></div></div>`);
  ov.querySelector("#cc-go").onclick = async () => {
    const task = ov.querySelector("#cc-task").value.trim(), workspace = ov.querySelector("#cc-ws").value.trim();
    if (!task) return;
    try { const { task: t } = await api("/api/tasks/claude-code", { method: "POST", body: { task, workspace: workspace || undefined } }); ov.remove(); log(`Claude Code task ${t.id} launched`, "tool"); }
    catch (e) { toast(e.message); }
  };
};
$("q-pair").onclick = async () => {
  try {
    const r = await api("/api/pair/start", { method: "POST" });
    const ov = overlay(`<div class="panel modal"><h1>PAIR A DEVICE</h1><div class="sub">Valid for 5 minutes · single use</div>
      <div class="code-big">${fmt.esc(r.code)}</div>
      <div class="note">On your phone (signed in to the same Tailscale network), open<br><code>${fmt.esc(r.url && r.url !== "/comms/" ? r.url : "https://<your-pc>.<tailnet>.ts.net/comms/")}</code><br>
      enter the code, then use “Add to Home Screen” to install <b>J.A.R.V.I.S. Comms</b>.</div>
      <h2 style="margin-top:16px">PAIRED DEVICES</h2><div id="dev-list"></div>
      <div class="modal-actions"><span></span><button class="btn" data-close>Done</button></div></div>`);
    renderDevices(ov.querySelector("#dev-list"));
  } catch (e) { toast(e.message); }
};
async function renderDevices(box) {
  const { devices } = await api("/api/devices");
  box.innerHTML = devices.length ? "" : `<div class="empty">NONE YET</div>`;
  devices.forEach(d => {
    const r = el(`<div class="call-row"><span></span><button class="btn danger">Revoke</button></div>`);
    r.children[0].textContent = `${d.name} · ${d.max_tier} · seen ${fmt.ago(d.last_seen)}`;
    r.querySelector("button").onclick = async () => { await api(`/api/devices/${d.id}`, { method: "DELETE" }); renderDevices(box); };
    box.appendChild(r);
  });
}
$("q-ts").onclick = async () => {
  const ov = overlay(`<div class="panel modal"><h1>TAILSCALE UPLINK</h1><div class="sub">Private HTTPS to your devices — no open router ports.</div>
    <div class="note" id="ts-status">Checking…</div>
    <div class="modal-actions"><button class="btn" data-close>Close</button><span><button class="btn danger" id="ts-off">Serve off</button>
    <button class="btn primary" id="ts-on">Enable Serve</button></span></div></div>`);
  const show = (st) => {
    ov.querySelector("#ts-status").innerHTML = !st.installed ? `Tailscale is not installed. Get it from <code>tailscale.com/download</code>, sign in, then retry.`
      : `State: <b>${st.running ? "running" : "stopped"}</b><br>URL: <code>${fmt.esc(st.url || "—")}</code><br>Serving J.A.R.V.I.S.: <b class="${st.serving ? "ok-text" : "bad-text"}">${st.serving ? "yes" : "no"}</b>`;
  };
  try { show(await api("/api/tailscale")); } catch (e) { ov.querySelector("#ts-status").textContent = e.message; }
  const act = async (enable) => { try { const r = await api("/api/tailscale/serve", { method: "POST", body: { enable } }); show(r.status); if (!r.ok) toast(r.output); } catch (e) { toast(e.message); } };
  ov.querySelector("#ts-on").onclick = () => act(true);
  ov.querySelector("#ts-off").onclick = () => act(false);
};
$("q-settings").onclick = () => openWizard(S.state, { overlay, onSaved: (cfg) => { S.state.config = cfg; } });
document.querySelectorAll(".tabs .btn").forEach(b => b.onclick = () => { $("main").dataset.tab = b.dataset.tab; });

// ---------------------------------------------------------------- events
events.on("open", (state) => {
  S.state = state; S.local = state.session.local;
  $("version").textContent = "v" + state.version;
  $("pill-link").textContent = "UPLINK ONLINE"; $("pill-link").className = "pill ok";
  $("pill-session").textContent = (state.session.local ? "DESKTOP" : state.session.name.toUpperCase()) + " · " + state.session.tier.toUpperCase();
  document.querySelectorAll(".local-only").forEach(n => n.classList.toggle("hidden", !S.local));
  renderFlags(); renderTasks(); renderApprovals(); renderCalls();
  S.phone = state.telephony || null; renderTelephony();
  if (!$("log").children.length) {
    log(`J.A.R.V.I.S. online. Session: ${state.session.name} (${state.session.tier}). Type /help for commands.`, "jarvis");
  }
  const ring = (state.calls || []).find(c => c.state === "ringing");
  if (ring) showIncoming(ring);
  if (S.local && !state.setup_complete) openWizard(state, { overlay, first: true, onSaved: (cfg) => { S.state.config = cfg; } });
  if (hashFlags.get("autocall") === "1" && !S.call) startCall();
  if (!document.hidden) events.telemetry(true);
});
events.on("close", () => { $("pill-link").textContent = "UPLINK LOST"; $("pill-link").className = "pill alert"; });
events.on("auth_error", (e) => { toast(e.message || "Session expired"); Auth.clear(); setTimeout(() => location.replace("/comms/"), 1500); });
events.on("telemetry", renderTelemetry);
events.on("flags", (f) => { S.state.flags = { kill_switch: f.kill_switch, remote_paused: f.remote_paused, dnd: f.dnd }; renderFlags(); });
events.on("task_update", (e) => { upsert(S.state.tasks, e.task); renderTasks(); if (["succeeded", "failed"].includes(e.task.status)) log(`Task ${e.task.id} ${e.task.status}: ${e.task.result.slice(0, 300)}`, e.task.status === "failed" ? "err" : "tool"); });
events.on("task_log", (e) => log(`[${e.task_id}] ${e.line.slice(9)}`, "task"));
events.on("tool_call", (e) => log(`⚙ ${e.summary}  [${e.tier}]`, "tool"));
events.on("tool_result", (e) => { if (!e.ok) log(`✖ ${e.tool}: ${e.preview}`, "err"); });
events.on("approval_request", (e) => { S.state.approvals.push({ id: e.id, summary: e.summary, actor: e.actor, channel: e.channel, created: e.ts }); renderApprovals(); log(`Authorisation required: ${e.summary}`, "warn"); });
events.on("approval_resolved", (e) => { S.state.approvals = S.state.approvals.filter(a => a.id !== e.id); renderApprovals(); });
events.on("incoming_call", (e) => { upsert(S.state.calls, e.call); renderCalls(); if (!S.call) showIncoming(e.call); });
events.on("call_update", (e) => { upsert(S.state.calls, e.call); renderCalls(); if (S.ringing && S.ringing.id === e.call.id && e.call.state !== "ringing") stopRing(); });
events.on("telephony", (e) => {
  const was = S.phone?.active;
  S.phone = e; renderTelephony();
  if (e.active && !was) log(`☎ Phone ${e.active.direction === "inbound" ? "call from" : "calling"} ${e.active.number}`, "warn");
  if (!e.active && was) { S.callState = S.call ? S.callState : null; log("☎ Phone call ended", "warn"); renderStage(); }
});
events.on("call_state", (e) => { if (!S.call && S.phone?.active) { S.callState = e.state; renderStage(); } });
events.on("audio_level", (e) => { if (!S.call) { S.phoneLevel.mic = Math.max(S.phoneLevel.mic, (e.mic || 0) * 3); S.phoneLevel.out = Math.max(S.phoneLevel.out, e.out || 0); } });
events.on("call_transcript", (e) => { if (!S.call && e.text) log(`☎ ${e.text}`, e.role === "user" ? "user" : e.role === "system" ? "err" : "jarvis"); });
events.on("call_suppressed", (e) => log(`Call suppressed (${e.why}): ${e.reason}`, "warn"));
events.on("schedules", (e) => { S.state.schedules = e.schedules; });
events.on("schedule_fired", (e) => log(`⏱ Schedule fired: ${e.name}`, "tool"));
events.on("voice_download", (e) => { $("stage-sub").textContent = `DOWNLOADING ${e.label.toUpperCase()} · ${Math.round(e.progress * 100)}%`; });
events.on("voice_status", (e) => { $("stage-sub").textContent = e.text.toUpperCase() + "…"; });
events.on("voice_state", (e) => { if (e.state === "ready" || e.state === "offline") $("stage-sub").innerHTML = "&nbsp;"; if (e.error) log(`Voice: ${e.error}`, "err"); });
events.on("state_hint", () => renderStage());
events.on("config", (e) => { if (S.state) S.state.config = e.config; });
events.on("chat_delta", (e) => {
  if (e.id !== S.chatId) return;
  if (!S.chatLine) S.chatLine = log("", "jarvis");
  S.chatLine.textContent += e.text;
  const box = $("log"); box.scrollTop = box.scrollHeight;
});

document.addEventListener("visibilitychange", () => events.telemetry(!document.hidden));
setInterval(() => {
  $("clock").textContent = new Date().toLocaleTimeString([], { hour12: false });
  tickPhoneTimer();
  if (S.state) $("m-uptime").textContent = Math.floor((S.state.uptime += 1) / 3600) + "h " + Math.floor((S.state.uptime % 3600) / 60) + "m";
}, 1000);
reactor.start();
if (Auth.token) events.connect();
if ("serviceWorker" in navigator && location.protocol === "https:") navigator.serviceWorker.register("/sw.js").catch(() => {});
