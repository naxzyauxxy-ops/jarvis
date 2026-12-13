// J.A.R.V.I.S. Comms — the installable phone app (PWA).
import { api, Auth, EventSocket, fmt, toast } from "./api.js";
import { Reactor, STATE_INFO } from "./reactor.js";
import { VoiceCall, Ringtone } from "./voice.js";

const $ = (id) => document.getElementById(id);
const params = new URLSearchParams(location.search);
let pendingCall = params.get("call");
const S = { call: null, callState: null, ringing: null, flags: {}, tasks: [] };
const reactor = new Reactor($("reactor"));
const ringtone = new Ringtone();
const events = new EventSocket();

function show(view) { ["view-pair", "view-main"].forEach(v => $(v).classList.toggle("hidden", v !== view)); }
function log(text, cls = "") {
  const box = $("log"), d = document.createElement("div");
  d.className = "ln " + cls; d.textContent = text; box.appendChild(d); box.scrollTop = box.scrollHeight;
  while (box.children.length > 200) box.firstChild.remove();
}
function renderStage() {
  let st = "standby";
  if (S.flags.kill_switch) st = "alert"; else if (S.call) st = S.callState || "connecting"; else if (S.ringing) st = "calling";
  else if (S.tasks.some(t => t.status === "running")) st = "claude_code";
  reactor.setState(st);
  const info = STATE_INFO[st]; $("state-label").textContent = info.label; $("state-label").className = "state-label " + info.cls;
  $("idle-controls").classList.toggle("hidden", !!S.call || !!S.ringing);
  $("call-controls").classList.toggle("hidden", !S.call);
  $("ring").classList.toggle("hidden", !S.ringing || !!S.call);
}
function renderFlags() {
  $("q-kill").classList.toggle("active", !!S.flags.kill_switch);
  $("q-remote").classList.toggle("active", !!S.flags.remote_paused);
  $("q-dnd").classList.toggle("active", !!S.flags.dnd);
  renderStage();
}
function renderTasks() {
  const box = $("tasks");
  $("task-count").textContent = S.tasks.filter(t => t.status === "running").length + " ACTIVE";
  if (!S.tasks.length) { box.innerHTML = `<div class="empty">NO TASKS</div>`; return; }
  box.innerHTML = "";
  S.tasks.slice(0, 8).forEach(t => {
    const d = document.createElement("div"); d.className = "task " + t.status;
    d.innerHTML = `<div class="row"><div class="title"></div><span class="chip s-${t.status}">${t.status}</span></div><div class="meta">${fmt.ago(t.created)}</div>`;
    d.querySelector(".title").textContent = t.title; box.appendChild(d);
  });
}

async function startCall(callId = null) {
  if (S.call) return;
  ringtone.stop(); S.ringing = null;
  const call = new VoiceCall({
    callId,
    onState: (st) => { S.callState = st; renderStage(); },
    onTranscript: (role, text) => log((role === "user" ? "› " : "J.A.R.V.I.S. ▸ ") + text, role === "user" ? "user" : "jarvis"),
    onError: (m) => { log(m, "err"); toast(m); },
    onEnded: (why) => { S.call = null; S.callState = null; reactor.setLevelSource(null); log(`Call ended (${why})`, "warn"); renderStage(); },
  });
  S.call = call; S.callState = "connecting"; renderStage();
  try { await call.start(); reactor.setLevelSource(() => call.levels()); if ("wakeLock" in navigator) navigator.wakeLock.request("screen").catch(() => {}); }
  catch (e) { toast(e.message); call.cleanup("error"); }
  history.replaceState(null, "", "/comms/");
}

function ring(call) {
  S.ringing = call; $("ring-reason").textContent = call.reason || "J.A.R.V.I.S. is calling"; renderStage();
  ringtone.start();
  if (navigator.vibrate) navigator.vibrate([400, 200, 400, 200, 400]);
}

async function setFlag(body) { try { S.flags = await api("/api/flags", { method: "POST", body }); renderFlags(); } catch (e) { toast(e.message); } }

function wire() {
  $("btn-call").onclick = () => startCall();
  $("btn-hangup").onclick = () => S.call && S.call.hangup();
  $("btn-answer").onclick = () => startCall(S.ringing?.id);
  $("btn-decline").onclick = async () => { const id = S.ringing?.id; ringtone.stop(); S.ringing = null; renderStage(); if (id) await api(`/api/calls/${id}/decline`, { method: "POST" }).catch(() => {}); };
  $("q-kill").onclick = () => { if (S.flags.kill_switch) return toast("The kill switch can only be released from the desktop."); if (confirm("Engage the kill switch? This halts everything and pauses remote access.")) setFlag({ kill_switch: true }); };
  $("q-remote").onclick = () => { if (S.flags.remote_paused) return; if (confirm("Pause remote access? You'll need the desktop to resume it.")) setFlag({ remote_paused: true }); };
  $("q-dnd").onclick = () => setFlag({ dnd: !S.flags.dnd });
  $("cmd-form").onsubmit = async (e) => {
    e.preventDefault();
    const text = $("cmd").value.trim(); if (!text) return; $("cmd").value = "";
    if (S.call) { S.call.sendText(text); log("› " + text, "user"); return; }
    log("› " + text, "user");
    try { const r = await api("/api/chat", { method: "POST", body: { text } }); log("J.A.R.V.I.S. ▸ " + r.reply, "jarvis"); }
    catch (er) { log(er.message, "err"); }
  };
}

function connect() {
  events.on("open", (state) => {
    S.flags = state.flags; S.tasks = state.tasks || [];
    $("pill-link").textContent = state.session.name.toUpperCase(); $("pill-link").className = "pill ok";
    renderFlags(); renderTasks();
    const ringing = (state.calls || []).find(c => c.state === "ringing" || (pendingCall && c.id === pendingCall));
    if (pendingCall) { const c = (state.calls || []).find(x => x.id === pendingCall) || { id: pendingCall, reason: "J.A.R.V.I.S. is calling" }; pendingCall = null; ring(c); }
    else if (ringing && !S.call) ring(ringing);
  });
  events.on("close", () => { $("pill-link").textContent = "OFFLINE"; $("pill-link").className = "pill alert"; });
  events.on("auth_error", (e) => {
    toast(e.message || "Not authorised");
    if (/paused/i.test(e.message || "")) { $("pill-link").textContent = "REMOTE PAUSED"; return; }
    Auth.clear(); show("view-pair");
  });
  events.on("flags", (f) => { S.flags = f; renderFlags(); });
  events.on("task_update", (e) => { const i = S.tasks.findIndex(t => t.id === e.task.id); if (i >= 0) S.tasks[i] = e.task; else S.tasks.unshift(e.task); renderTasks(); renderStage(); });
  events.on("incoming_call", (e) => { if (!S.call) ring(e.call); });
  events.on("call_update", (e) => { if (S.ringing && S.ringing.id === e.call.id && e.call.state !== "ringing") { ringtone.stop(); S.ringing = null; renderStage(); } });
  events.connect();
}

$("pair-form").onsubmit = async (e) => {
  e.preventDefault();
  $("pair-err").textContent = "";
  try {
    const r = await api("/api/pair/complete", { method: "POST", auth: false, body: { code: $("pair-code").value.trim(), name: $("pair-name").value.trim() } });
    Auth.setDeviceToken(r.token);
    show("view-main"); connect();
  } catch (er) { $("pair-err").textContent = er.message; }
};

wire();
reactor.start();
if (Auth.token) { show("view-main"); connect(); } else show("view-pair");
renderStage();
if ("serviceWorker" in navigator && location.protocol === "https:") navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(() => {});
