// Token handling, REST helper and the auto-reconnecting event socket.
const LOCAL_KEY = "jarvis.local";      // desktop HUD session token (sessionStorage, dies with the window)
const DEVICE_KEY = "jarvis.device";    // paired-device token (localStorage, revocable from the desktop)

function readHashToken() {
  const m = location.hash.match(/[#&]t=([^&]+)/);
  if (!m) return null;
  const token = decodeURIComponent(m[1]);
  const rest = location.hash.replace(/[#&]t=[^&]+/, "").replace(/^#&?/, "");
  history.replaceState(null, "", location.pathname + location.search + (rest ? "#" + rest : ""));
  sessionStorage.setItem(LOCAL_KEY, token);
  return token;
}

export const hashFlags = new URLSearchParams(location.hash.replace(/^#/, "").replace(/(^|&)t=[^&]+/, ""));

export const Auth = {
  token: readHashToken() || sessionStorage.getItem(LOCAL_KEY) || localStorage.getItem(DEVICE_KEY),
  setDeviceToken(t) { localStorage.setItem(DEVICE_KEY, t); this.token = t; },
  clear() { sessionStorage.removeItem(LOCAL_KEY); localStorage.removeItem(DEVICE_KEY); this.token = null; },
};

export class ApiError extends Error {
  constructor(status, message) { super(message); this.status = status; }
}

export async function api(path, { method = "GET", body, auth = true } = {}) {
  const headers = { "Accept": "application/json" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (auth && Auth.token) headers["Authorization"] = "Bearer " + Auth.token;
  const res = await fetch(path, { method, headers, body: body !== undefined ? JSON.stringify(body) : undefined });
  let data = {};
  try { data = await res.json(); } catch { /* empty */ }
  if (!res.ok) throw new ApiError(res.status, data.error || res.statusText);
  return data;
}

export function wsUrl(path) {
  return (location.protocol === "https:" ? "wss://" : "ws://") + location.host + path;
}

export class EventSocket {
  constructor() { this.handlers = new Map(); this.ws = null; this.backoff = 500; this.wantTelemetry = false; this.closed = false; }
  on(type, fn) { if (!this.handlers.has(type)) this.handlers.set(type, []); this.handlers.get(type).push(fn); return this; }
  emit(type, data) { (this.handlers.get(type) || []).forEach(fn => { try { fn(data); } catch (e) { console.error(e); } }); }
  connect() {
    const ws = new WebSocket(wsUrl("/ws/events"));
    this.ws = ws;
    ws.onopen = () => { ws.send(JSON.stringify({ type: "auth", token: Auth.token })); this.backoff = 500; };
    ws.onmessage = (e) => {
      let ev; try { ev = JSON.parse(e.data); } catch { return; }
      if (ev.type === "hello") { this.emit("open", ev.state); if (this.wantTelemetry) this.telemetry(true); }
      if (ev.type === "auth_error") { this.closed = true; this.emit("auth_error", ev); return; }
      this.emit(ev.type, ev); this.emit("*", ev);
    };
    ws.onclose = () => {
      this.emit("close");
      if (!this.closed) { setTimeout(() => this.connect(), this.backoff); this.backoff = Math.min(this.backoff * 2, 10000); }
    };
  }
  send(obj) { if (this.ws && this.ws.readyState === 1) this.ws.send(JSON.stringify(obj)); }
  telemetry(on) { this.wantTelemetry = on; this.send({ type: "telemetry", on }); }
}

// Shared formatting helpers
export const fmt = {
  bytes(b) { if (b == null) return "—"; const u = ["B", "KB", "MB", "GB", "TB"]; let i = 0; while (b >= 1024 && i < u.length - 1) { b /= 1024; i++; } return b.toFixed(b < 10 && i ? 1 : 0) + " " + u[i]; },
  rate(b) { return fmt.bytes(b) + "/s"; },
  time(ts) { return new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }); },
  ago(ts) { const s = Math.max(0, Date.now() / 1000 - ts); if (s < 60) return Math.round(s) + "s ago"; if (s < 3600) return Math.round(s / 60) + "m ago"; if (s < 86400) return Math.round(s / 3600) + "h ago"; return Math.round(s / 86400) + "d ago"; },
  esc(s) { return String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); },
};

export function el(html) { const t = document.createElement("template"); t.innerHTML = html.trim(); return t.content.firstElementChild; }

export function toast(msg, ms = 3800) {
  const t = el(`<div class="toast panel">${fmt.esc(msg)}</div>`);
  document.body.appendChild(t);
  setTimeout(() => t.remove(), ms);
}
