// Arc-reactor / waveform core. Throttles itself: 60 fps when active, 24 fps in standby,
// completely stopped while the window is hidden/minimised/occluded.
const STATES = {
  standby:     { color: [0, 240, 255],  speed: 0.25, label: "STANDBY",           cls: "" },
  connecting:  { color: [0, 240, 255],  speed: 1.2,  label: "ESTABLISHING UPLINK", cls: "" },
  listening:   { color: [70, 170, 255], speed: 0.6,  label: "LISTENING",         cls: "blue" },
  processing:  { color: [255, 176, 0],  speed: 2.2,  label: "PROCESSING",        cls: "amber" },
  speaking:    { color: [0, 240, 255],  speed: 0.9,  label: "SPEAKING",          cls: "" },
  calling:     { color: [255, 176, 0],  speed: 1.4,  label: "OUTBOUND CALLING",  cls: "amber" },
  claude_code: { color: [60, 150, 255], speed: 1.0,  label: "CLAUDE CODE ACTIVE", cls: "blue" },
  alert:       { color: [255, 59, 59],  speed: 0.5,  label: "KILL SWITCH ENGAGED", cls: "red" },
  offline:     { color: [110, 140, 160],speed: 0.1,  label: "OFFLINE",           cls: "red" },
};
export const STATE_INFO = STATES;

export class Reactor {
  constructor(canvas) {
    this.c = canvas; this.g = canvas.getContext("2d");
    this.state = "standby"; this.col = [...STATES.standby.color];
    this.t = 0; this.last = 0; this.raf = 0; this.levelFn = null;
    this.smooth = new Float32Array(64);
    this.reduced = matchMedia("(prefers-reduced-motion: reduce)").matches;
    new ResizeObserver(() => this.resize()).observe(canvas.parentElement);
    document.addEventListener("visibilitychange", () => document.hidden ? this.stop() : this.start());
    this.resize();
  }
  setState(s) { if (STATES[s]) this.state = s; }
  setLevelSource(fn) { this.levelFn = fn; }
  resize() {
    const r = this.c.parentElement.getBoundingClientRect();
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    this.w = Math.max(1, r.width); this.h = Math.max(1, r.height);
    this.c.width = this.w * dpr; this.c.height = this.h * dpr;
    this.g.setTransform(dpr, 0, 0, dpr, 0, 0);
  }
  start() { if (!this.raf && !document.hidden) this.raf = requestAnimationFrame((ts) => this.frame(ts)); }
  stop() { cancelAnimationFrame(this.raf); this.raf = 0; }
  fpsTarget() {
    if (this.reduced) return 12;
    return ["standby", "offline"].includes(this.state) ? 24 : 60;
  }
  frame(ts) {
    this.raf = requestAnimationFrame((t) => this.frame(t));
    const interval = 1000 / this.fpsTarget();
    if (ts - this.last < interval - 1) return;
    const dt = Math.min(0.1, (ts - this.last) / 1000 || 0.016);
    this.last = ts;
    const st = STATES[this.state];
    for (let i = 0; i < 3; i++) this.col[i] += (st.color[i] - this.col[i]) * Math.min(1, dt * 4);
    this.t += dt * st.speed;
    this.draw(dt);
  }
  rgba(a) { return `rgba(${this.col[0] | 0},${this.col[1] | 0},${this.col[2] | 0},${a})`; }
  draw(dt) {
    const g = this.g, w = this.w, h = this.h, cx = w / 2, cy = h * 0.40;
    const R = Math.min(w * 0.36, h * 0.27);
    g.clearRect(0, 0, w, h);
    const t = this.t;

    // audio bins
    const bins = this.levelFn ? this.levelFn() : null;
    for (let i = 0; i < 64; i++) {
      let v;
      if (bins) v = bins[Math.min(bins.length - 1, Math.floor(i * 0.7))] / 255;
      else v = 0.06 + 0.04 * Math.sin(t * 3 + i * 0.5) + (this.state === "processing" ? 0.08 * Math.max(0, Math.sin(t * 6 - i * 0.4)) : 0);
      this.smooth[i] += (v - this.smooth[i]) * Math.min(1, dt * 14);
    }

    // glow backdrop
    const grad = g.createRadialGradient(cx, cy, R * 0.1, cx, cy, R * 1.6);
    grad.addColorStop(0, this.rgba(0.20)); grad.addColorStop(0.5, this.rgba(0.05)); grad.addColorStop(1, "rgba(0,0,0,0)");
    g.fillStyle = grad; g.fillRect(0, 0, w, h);

    g.lineCap = "butt";
    // outer tick ring
    g.save(); g.translate(cx, cy); g.rotate(t * 0.15);
    for (let i = 0; i < 120; i++) {
      const a = (i / 120) * Math.PI * 2, long = i % 10 === 0;
      g.strokeStyle = this.rgba(long ? 0.8 : 0.28); g.lineWidth = long ? 2 : 1;
      g.beginPath(); g.moveTo(Math.cos(a) * R * 1.18, Math.sin(a) * R * 1.18);
      g.lineTo(Math.cos(a) * R * (long ? 1.27 : 1.22), Math.sin(a) * R * (long ? 1.27 : 1.22)); g.stroke();
    }
    g.restore();

    // segmented ring (counter-rotating)
    g.save(); g.translate(cx, cy); g.rotate(-t * 0.4);
    g.lineWidth = R * 0.06;
    for (let i = 0; i < 12; i++) {
      const a0 = (i / 12) * Math.PI * 2 + 0.04, a1 = a0 + (Math.PI * 2) / 12 - 0.12;
      g.strokeStyle = this.rgba(i % 3 === 0 ? 0.9 : 0.35);
      g.beginPath(); g.arc(0, 0, R * 1.05, a0, a1); g.stroke();
    }
    g.restore();

    // processing / calling sweep arcs
    if (["processing", "connecting", "calling", "claude_code"].includes(this.state)) {
      g.save(); g.translate(cx, cy); g.lineWidth = 3;
      for (let k = 0; k < 3; k++) {
        const a = t * (2 + k) + k * 2.1;
        g.strokeStyle = this.rgba(0.85 - k * 0.2); g.shadowColor = this.rgba(1); g.shadowBlur = 12;
        g.beginPath(); g.arc(0, 0, R * (0.9 - k * 0.07), a, a + 0.9); g.stroke();
      }
      g.restore();
    }

    // calling ripples
    if (this.state === "calling") {
      for (let k = 0; k < 3; k++) {
        const p = ((t * 0.5 + k / 3) % 1);
        g.strokeStyle = this.rgba(0.6 * (1 - p)); g.lineWidth = 2;
        g.beginPath(); g.arc(cx, cy, R * (1.3 + p * 0.9), 0, Math.PI * 2); g.stroke();
      }
    }

    // radial waveform bars
    g.save(); g.translate(cx, cy);
    const n = 96;
    for (let i = 0; i < n; i++) {
      const idx = i < n / 2 ? i : n - 1 - i;           // mirrored
      const v = this.smooth[Math.floor((idx / (n / 2)) * 63)] || 0;
      const a = (i / n) * Math.PI * 2 - Math.PI / 2;
      const r0 = R * 0.66, r1 = r0 + R * (0.05 + v * 0.42);
      g.strokeStyle = this.rgba(0.35 + v * 0.65); g.lineWidth = Math.max(1.5, (R * 2 * Math.PI) / n * 0.45);
      g.beginPath(); g.moveTo(Math.cos(a) * r0, Math.sin(a) * r0); g.lineTo(Math.cos(a) * r1, Math.sin(a) * r1); g.stroke();
    }
    g.restore();

    // dashed middle ring
    g.save(); g.translate(cx, cy); g.rotate(t * 0.8);
    g.setLineDash([R * 0.04, R * 0.03]); g.strokeStyle = this.rgba(0.55); g.lineWidth = 1.5;
    g.beginPath(); g.arc(0, 0, R * 0.6, 0, Math.PI * 2); g.stroke();
    g.restore(); g.setLineDash([]);

    // triangular core frame
    const avg = this.smooth.reduce((s, v) => s + v, 0) / 64;
    const pulse = 0.5 + 0.5 * Math.sin(t * 4);
    g.save(); g.translate(cx, cy); g.rotate(Math.sin(t * 0.3) * 0.1);
    g.strokeStyle = this.rgba(0.9); g.lineWidth = 2; g.shadowColor = this.rgba(1); g.shadowBlur = 18;
    g.beginPath();
    for (let i = 0; i < 3; i++) { const a = -Math.PI / 2 + (i * 2 * Math.PI) / 3; const rr = R * 0.36; i ? g.lineTo(Math.cos(a) * rr, Math.sin(a) * rr) : g.moveTo(Math.cos(a) * rr, Math.sin(a) * rr); }
    g.closePath(); g.stroke();
    g.restore();

    // core
    const coreR = R * (0.2 + avg * 0.12 + pulse * 0.015);
    const cg = g.createRadialGradient(cx, cy, 0, cx, cy, coreR * 2.2);
    cg.addColorStop(0, "rgba(235,255,255,0.95)"); cg.addColorStop(0.35, this.rgba(0.75)); cg.addColorStop(1, "rgba(0,0,0,0)");
    g.fillStyle = cg; g.beginPath(); g.arc(cx, cy, coreR * 2.2, 0, Math.PI * 2); g.fill();
    g.strokeStyle = this.rgba(0.9); g.lineWidth = 1.5; g.beginPath(); g.arc(cx, cy, coreR, 0, Math.PI * 2); g.stroke();

    // orbiting nodes for Claude Code
    if (this.state === "claude_code") {
      for (let k = 0; k < 4; k++) {
        const a = t * 1.3 + (k * Math.PI) / 2;
        const x = cx + Math.cos(a) * R * 0.86, y = cy + Math.sin(a) * R * 0.86;
        g.fillStyle = this.rgba(0.95); g.beginPath(); g.arc(x, y, 3.5, 0, Math.PI * 2); g.fill();
      }
    }

    // HUD crosshair ticks
    g.strokeStyle = this.rgba(0.25); g.lineWidth = 1;
    [[cx - R * 1.6, cy, cx - R * 1.35, cy], [cx + R * 1.35, cy, cx + R * 1.6, cy], [cx, cy - R * 1.5, cx, cy - R * 1.33]].forEach(([a, b, c, d]) => {
      g.beginPath(); g.moveTo(a, b); g.lineTo(c, d); g.stroke();
    });
  }
}
