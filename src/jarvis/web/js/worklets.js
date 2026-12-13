// AudioWorklet processors: mic capture -> 16 kHz int16, and a gapless 24 kHz player with flush (barge-in).

class Capture16k extends AudioWorkletProcessor {
  constructor() {
    super();
    this.ratio = sampleRate / 16000;
    this.acc = 0; this.accN = 0; this.pos = 0;
    this.out = new Int16Array(320); this.n = 0;   // 20 ms frames
  }
  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (!ch) return true;
    for (let i = 0; i < ch.length; i++) {
      this.acc += ch[i]; this.accN++; this.pos += 1;
      if (this.pos >= this.ratio) {           // box-filter decimation (cheap anti-alias)
        this.pos -= this.ratio;
        const v = Math.max(-1, Math.min(1, this.acc / this.accN));
        this.acc = 0; this.accN = 0;
        this.out[this.n++] = v < 0 ? v * 0x8000 : v * 0x7fff;
        if (this.n === this.out.length) {
          this.port.postMessage(this.out.buffer, [this.out.buffer]);
          this.out = new Int16Array(320); this.n = 0;
        }
      }
    }
    return true;
  }
}

class Player24k extends AudioWorkletProcessor {
  constructor() {
    super();
    this.size = 24000 * 45;                 // 45 s ring buffer
    this.buf = new Float32Array(this.size);
    this.w = 0; this.r = 0; this.avail = 0; this.frac = 0;
    this.step = 24000 / sampleRate;
    this.playing = false;
    this.port.onmessage = (e) => {
      const d = e.data;
      if (d && d.flush) { this.w = this.r = this.avail = 0; this.frac = 0; this.report(false); return; }
      const pcm = new Int16Array(d);
      for (let i = 0; i < pcm.length; i++) {
        if (this.avail >= this.size) break;
        this.buf[this.w] = pcm[i] / 32768; this.w = (this.w + 1) % this.size; this.avail++;
      }
    };
  }
  report(p) { if (p !== this.playing) { this.playing = p; this.port.postMessage({ playing: p }); } }
  process(_in, outputs) {
    const out = outputs[0][0];
    for (let i = 0; i < out.length; i++) {
      if (this.avail > 1) {
        const a = this.buf[this.r], b = this.buf[(this.r + 1) % this.size];
        out[i] = a + (b - a) * this.frac;     // linear resample 24k -> device rate
        this.frac += this.step;
        while (this.frac >= 1) { this.frac -= 1; this.r = (this.r + 1) % this.size; this.avail--; }
      } else out[i] = 0;
    }
    this.report(this.avail > 1);
    return true;
  }
}

registerProcessor("capture-16k", Capture16k);
registerProcessor("player-24k", Player24k);
