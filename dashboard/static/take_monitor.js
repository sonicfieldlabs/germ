// One page has a little-endian JSON length, UTF-8 metadata and packed stereo PCM16.
const RATE = 48000, BLOCK = 1920;

export function decodePage(buffer) {
  const length = new DataView(buffer).getUint32(0, true);
  if (length > 256 * 1024 || length + 4 > buffer.byteLength) throw Error("Invalid monitor page");
  const page = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(new Uint8Array(buffer, 4, length)));
  let offset = 4 + length;
  if (!Array.isArray(page.packets) || page.packets.length > 5) throw Error("Invalid monitor queue");
  for (const p of page.packets) {
    if (!Number.isInteger(p.frames) || p.frames < 1 || p.frames > BLOCK ||
        !Number.isSafeInteger(p.seq) || p.seq < 1 || p.frame !== (p.seq - 1) * BLOCK)
      throw Error("Invalid monitor clock");
    p.bytes = new Uint8Array(buffer, offset, p.frames * 4);
    offset += p.bytes.length;
  }
  if (offset !== buffer.byteLength) throw Error("Monitor payload mismatch");
  return page;
}

export class TakeMonitor {
  constructor(context, voices) {
    this.context = context;
    this.voices = voices;
    this.after = this.frames = this.missed = this.late = this.gapFrames = 0;
    this.start = null;
    this.jitter = 0;
    this.next = 0;
    this.blocks = [];
  }

  // Clock lead changes only when priming or restarting after an underrun.
  // Backpressure delays the next fetch. An accepted page always plays in full.
  get lead() { return Math.min(0.30, 0.08 + 3 * this.jitter); }
  get delayMs() {
    if (!this.after) return 40;
    return Math.min(500, Math.max(32, (this.next - this.context.currentTime - this.lead - 0.04) * 1000));
  }

  schedule(page) {
    const ctx = this.context;
    const rows = page.packets;
    if (!rows.length) return;
    const skip = rows[0].seq - this.after - 1;
    if (skip < 0 || skip !== page.missed) throw Error("Monitor sequence mismatch");
    this.missed += skip;
    const now = ctx.currentTime;
    const source = rows[0].frame / RATE;
    if (this.previous) {
      const delta = Math.abs(now - this.previous.now - (source - this.previous.source));
      this.jitter = 0.8 * this.jitter + 0.2 * Math.min(0.4, delta);
    }
    this.previous = { now, source };
    for (const p of rows) {
      if (p.seq !== this.after + 1 + (p === rows[0] ? skip : 0)) throw Error("Monitor gap within page");
      if (p.capture_frame != null && (p.capture_frame !== this.frames || this.frames + p.frames > 60 * RATE))
        throw Error("Capture gap at frame " + this.frames);
      const data = new DataView(p.bytes.buffer, p.bytes.byteOffset, p.bytes.length);
      const buf = ctx.createBuffer(2, p.frames, RATE);
      const l = buf.getChannelData(0), r = buf.getChannelData(1);
      for (let i = 0; i < p.frames; i++) {
        l[i] = data.getInt16(i * 4, true) / 32768;
        r[i] = data.getInt16(i * 4 + 2, true) / 32768;
      }
      const src = ctx.createBufferSource();
      src.buffer = buf;
      src.connect(ctx.destination);
      const forget = this.voices.own(src, () => {
        try { src.stop(); } finally { src.disconnect(); }
      });
      src.onended = () => { forget(); src.disconnect(); };
      if (this.start === null || this.next <= ctx.currentTime) {
        const time = Math.ceil((ctx.currentTime + this.lead) * ctx.sampleRate) / ctx.sampleRate;
        if (this.start !== null) {
          this.late++;
          this.gapFrames += Math.round((time - this.next) * RATE);
        }
        this.start = time;
        this.scheduled = 0;
      }
      src.start(this.start + this.scheduled / RATE);
      this.scheduled += p.frames;
      this.next = this.start + this.scheduled / RATE;
      if (p.capture_frame != null) {
        this.blocks.push(p.bytes);
        this.frames += p.frames;
      }
      this.after = p.seq;
    }
  }

  async verify(result) {
    if (result.frames !== this.frames) throw Error("Incomplete monitor capture");
    const bytes = new Uint8Array(4 * this.frames);
    let at = 0;
    for (const block of this.blocks) {
      bytes.set(block, at);
      at += block.length;
    }
    this.blocks.length = 0;
    const hash = await crypto.subtle.digest("SHA-256", bytes);
    const hex = Array.from(new Uint8Array(hash), v => v.toString(16).padStart(2, "0")).join("");
    if (hex !== result.pcm_sha256) throw Error("Monitor PCM differs from retained recording");
    return hex;
  }

  summary() {
    return this.frames + " frames · " + this.missed + " missing · " + this.late +
      " underruns · " + (this.gapFrames / 48).toFixed(1) + " ms gap";
  }
}
