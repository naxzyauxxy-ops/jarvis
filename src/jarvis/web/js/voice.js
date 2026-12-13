// Full-duplex voice call over an authenticated WebSocket (Tailscale HTTPS in transit).
import { Auth, wsUrl } from "./api.js";

export class VoiceCall {
  constructor({ callId = null, mode = "vad", onState, onTranscript, onEnded, onError, onPlaying } = {}) {
    Object.assign(this, { callId, mode, onState, onTranscript, onEnded, onError, onPlaying });
    this.active = false;
    this.bins = new Uint8Array(64);
  }

  async start() {
    if (!navigator.mediaDevices || !window.AudioWorkletNode) throw new Error("This browser cannot do voice calls (needs HTTPS + AudioWorklet).");
    this.ctx = new AudioContext({ latencyHint: "interactive" });
    await this.ctx.audioWorklet.addModule("/static/js/worklets.js");
    this.stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
    });
    const src = this.ctx.createMediaStreamSource(this.stream);
    this.capture = new AudioWorkletNode(this.ctx, "capture-16k");
    const mute = this.ctx.createGain(); mute.gain.value = 0;
    src.connect(this.capture).connect(mute).connect(this.ctx.destination);
    this.micAnalyser = this.ctx.createAnalyser(); this.micAnalyser.fftSize = 256; this.micAnalyser.smoothingTimeConstant = 0.6;
    src.connect(this.micAnalyser);

    this.player = new AudioWorkletNode(this.ctx, "player-24k", { outputChannelCount: [1] });
    this.outAnalyser = this.ctx.createAnalyser(); this.outAnalyser.fftSize = 256; this.outAnalyser.smoothingTimeConstant = 0.55;
    this.player.connect(this.outAnalyser).connect(this.ctx.destination);
    this.player.port.onmessage = (e) => { this.playing = !!e.data.playing; this.onPlaying && this.onPlaying(this.playing); };

    this.ws = new WebSocket(wsUrl("/ws/voice"));
    this.ws.binaryType = "arraybuffer";
    this.ws.onopen = () => {
      this.ws.send(JSON.stringify({ type: "auth", token: Auth.token }));
      this.ws.send(JSON.stringify({ type: "start", call: this.callId, mode: this.mode }));
      this.active = true;
    };
    this.capture.port.onmessage = (e) => { if (this.ws.readyState === 1 && (this.mode === "vad" || this.pttDown)) this.ws.send(e.data); };
    this.ws.onmessage = (e) => {
      if (typeof e.data !== "string") { this.player.port.postMessage(e.data, [e.data]); return; }
      const m = JSON.parse(e.data);
      if (m.type === "state") this.onState && this.onState(m.state);
      else if (m.type === "transcript") this.onTranscript && this.onTranscript(m.role, m.text);
      else if (m.type === "flush") this.player.port.postMessage({ flush: true });
      else if (m.type === "error" || m.type === "auth_error") this.onError && this.onError(m.message);
      else if (m.type === "ended") this.cleanup(m.reason);
    };
    this.ws.onclose = () => this.cleanup("disconnected");
    if (this.ctx.state === "suspended") await this.ctx.resume();
  }

  ptt(down) {
    this.pttDown = down;
    if (this.ws && this.ws.readyState === 1) this.ws.send(JSON.stringify({ type: "ptt", down }));
  }

  sendText(text) { if (this.ws && this.ws.readyState === 1) this.ws.send(JSON.stringify({ type: "text", text })); }

  // Frequency bins (0..1) for the reactor: Jarvis's voice while he speaks, otherwise the mic.
  levels() {
    if (!this.active) return null;
    const a = this.playing ? this.outAnalyser : this.micAnalyser;
    a.getByteFrequencyData(this.bins);
    return this.bins;
  }

  hangup() {
    try { this.ws && this.ws.readyState === 1 && this.ws.send(JSON.stringify({ type: "hangup" })); } catch { /* ignore */ }
    setTimeout(() => this.cleanup("hung up"), 300);
  }

  cleanup(reason) {
    if (this.cleaned) return;
    this.cleaned = true; this.active = false;
    try { this.stream && this.stream.getTracks().forEach(t => t.stop()); } catch { /* ignore */ }
    try { this.ctx && this.ctx.close(); } catch { /* ignore */ }
    try { this.ws && this.ws.readyState <= 1 && this.ws.close(); } catch { /* ignore */ }
    this.onEnded && this.onEnded(reason);
  }
}

// Synthesised ringtone (no audio files) — only plays while the page is visible.
export class Ringtone {
  start() {
    if (this.timer) return;
    this.ctx = new AudioContext();
    const ring = () => {
      if (document.hidden) return;
      const t = this.ctx.currentTime;
      [0, 0.22].forEach((off) => {
        const o = this.ctx.createOscillator(), g = this.ctx.createGain();
        o.type = "sine"; o.frequency.setValueAtTime(880, t + off); o.frequency.setValueAtTime(1320, t + off + 0.08);
        g.gain.setValueAtTime(0, t + off); g.gain.linearRampToValueAtTime(0.18, t + off + 0.02); g.gain.linearRampToValueAtTime(0, t + off + 0.18);
        o.connect(g).connect(this.ctx.destination); o.start(t + off); o.stop(t + off + 0.2);
      });
    };
    ring(); this.timer = setInterval(ring, 1600);
  }
  stop() { clearInterval(this.timer); this.timer = null; try { this.ctx && this.ctx.close(); } catch { /* ignore */ } }
}
