/* ===================================================================
   germ audio engine core
   Shared DSP layer for the Chamber and the Microcosmos: quality impulse
   responses, an AudioWorklet granulator / envelope gate / lossless PCM
   recorder, a polyphonic trigger-voice pool, a dithered WAV encoder, and
   the smoothing + equal-power helpers every surface routes through.
   Everything degrades gracefully: callers must treat worklet-backed
   features as optional and keep their legacy paths as fallbacks.
   =================================================================== */

import { createMicroDSP, MICRO_SPECS } from "./micro_dsp.js?v=20261212-g6";

export const SMOOTH_FAST = 0.012;   // mute/solo, click-free level moves
export const SMOOTH_UI = 0.03;      // slider-driven parameter moves
export const SMOOTH_GLIDE = 0.06;   // delay-time style glides

/* ── Parameter smoothing ─────────────────────────────────────────── */

export function smoothSet(param, value, context, timeConstant = SMOOTH_UI, when = context.currentTime) {
  if (!param) return;
  const numeric = Number(value);
  if (!Number.isFinite(numeric)) return;
  // New, unconnected nodes need the exact initial value from frame zero.
  if (timeConstant === 0) {
    param.value = numeric;
    return;
  }
  try {
    param.setTargetAtTime(numeric, when, Math.max(0.001, timeConstant));
  } catch {
    param.value = numeric;
  }
}

/* Equal-power wet/dry: constant perceived level across the mix sweep. */
export function equalPowerMix(mix) {
  const clamped = Math.min(1, Math.max(0, Number(mix) || 0));
  return {
    dry: Math.cos(clamped * Math.PI * 0.5),
    wet: Math.sin(clamped * Math.PI * 0.5),
  };
}

export function setWetDry(context, dry, wet, amount, glide = SMOOTH_UI) {
  const mix = equalPowerMix(amount);
  smoothSet(dry.gain, mix.dry, context, glide);
  smoothSet(wet.gain, mix.wet, context, glide);
}

/* ── Impulse responses ───────────────────────────────────────────────
   Deterministic per (context, mode): pre-delay, sparse early
   reflections, and an exponentially decaying noise tail whose highs
   darken over time (one-pole lowpass with a closing coefficient), so
   rooms breathe instead of hissing. Cached — the old engine regenerated
   a raw random burst on every graph rebuild.                          */

const IR_SETTINGS = {
  room: { seconds: 0.7, decay: 3.4, preDelay: 0.008, dampStart: 0.32, dampEnd: 0.62, early: 5, earlySpan: 0.045 },
  plate: { seconds: 1.5, decay: 2.6, preDelay: 0.012, dampStart: 0.18, dampEnd: 0.4, early: 3, earlySpan: 0.03 },
  hall: { seconds: 2.9, decay: 2.2, preDelay: 0.024, dampStart: 0.24, dampEnd: 0.7, early: 7, earlySpan: 0.08 },
};

const irCache = new WeakMap();

function mulberry32(seed) {
  let state = seed >>> 0;
  return () => {
    state = (state + 0x6d2b79f5) >>> 0;
    let t = state;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

export function createReverbImpulse(context, mode = "room") {
  const settings = IR_SETTINGS[mode] || IR_SETTINGS.room;
  let perContext = irCache.get(context);
  if (!perContext) {
    perContext = new Map();
    irCache.set(context, perContext);
  }
  const key = `${mode}:${context.sampleRate}`;
  if (perContext.has(key)) return perContext.get(key);

  const rate = context.sampleRate;
  const preFrames = Math.floor(settings.preDelay * rate);
  const tailFrames = Math.max(1, Math.floor(settings.seconds * rate));
  const total = preFrames + tailFrames;
  const impulse = context.createBuffer(2, total, rate);

  for (let channel = 0; channel < 2; channel += 1) {
    const data = impulse.getChannelData(channel);
    const rand = mulberry32(0x9e3779b9 ^ (channel * 0x85ebca6b) ^ settings.early);
    // Early reflections: sparse signed taps inside the first span.
    for (let i = 0; i < settings.early; i += 1) {
      const at = preFrames + Math.floor(rand() * settings.earlySpan * rate);
      const sign = rand() > 0.5 ? 1 : -1;
      if (at < total) data[at] += sign * (0.5 - i * (0.35 / settings.early));
    }
    // Late tail: decaying noise through a progressively closing one-pole.
    let lp = 0;
    for (let i = 0; i < tailFrames; i += 1) {
      const progress = i / tailFrames;
      const envelope = Math.pow(1 - progress, settings.decay);
      const damp = settings.dampStart + (settings.dampEnd - settings.dampStart) * progress;
      const noise = rand() * 2 - 1;
      lp += (noise - lp) * (1 - damp);
      data[preFrames + i] += lp * envelope;
    }
    // Normalize each channel to a consistent tail energy.
    let peak = 0;
    for (let i = 0; i < total; i += 1) peak = Math.max(peak, Math.abs(data[i]));
    if (peak > 0) {
      const scale = 0.86 / peak;
      for (let i = 0; i < total; i += 1) data[i] *= scale;
    }
  }
  perContext.set(key, impulse);
  return impulse;
}

/* ── Soft clip ────────────────────────────────────────────────────────
   Master-bus safety stage: unity below ~-1 dBFS, then a tanh knee, so
   inter-voice pileups round off instead of hard-clipping the DAC.     */

let softClipCurveCache = null;

export function softClipCurve() {
  if (softClipCurveCache) return softClipCurveCache;
  const samples = 4096;
  const curve = new Float32Array(samples);
  const knee = 0.891; // ≈ -1 dBFS
  for (let i = 0; i < samples; i += 1) {
    const x = (i * 2) / (samples - 1) - 1;
    const abs = Math.abs(x);
    curve[i] = abs <= knee
      ? x
      : Math.sign(x) * (knee + (1 - knee) * Math.tanh((abs - knee) / (1 - knee)));
  }
  softClipCurveCache = curve;
  return curve;
}

/* ── Shared WAV export for capture, offline processing and previews ── */

export function wavHeader(channels, frames, sampleRate, bitDepth) {
  const floating = bitDepth === "float32";
  const bits = floating ? 32 : bitDepth;
  if (![16, 24, 32].includes(bits) || !Number.isInteger(sampleRate) ||
      sampleRate < 1 || sampleRate > 768000 || !frames || channels < 1 || channels > 32) {
    throw new RangeError("Invalid WAV format or channel layout");
  }
  const blockAlign = channels * (bits / 8);
  const dataSize = frames * blockAlign;
  const header = floating ? 56 : 44;
  const size = header + dataSize + (dataSize & 1);
  if (size - 8 > 0xffffffff) throw new RangeError("WAV exceeds the RIFF size limit");
  const buffer = new ArrayBuffer(header);
  const view = new DataView(buffer);
  const writeString = (offset, value) => {
    for (let i = 0; i < value.length; i += 1) view.setUint8(offset + i, value.charCodeAt(i));
  };
  writeString(0, "RIFF");
  view.setUint32(4, size - 8, true);
  writeString(8, "WAVE");
  writeString(12, "fmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, floating ? 3 : 1, true);
  view.setUint16(22, channels, true);
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * blockAlign, true);
  view.setUint16(32, blockAlign, true);
  view.setUint16(34, bits, true);
  if (floating) {
    writeString(36, "fact");
    view.setUint32(40, 4, true);
    view.setUint32(44, frames, true);
  }
  writeString(header - 8, "data");
  view.setUint32(header - 4, dataSize, true);
  return buffer;
}

export function encodeWavBlob(channelData, sampleRate, {
  bitDepth = 16, dither = bitDepth === 16, reverse = false, legacyPCM16 = false,
} = {}) {
  const channels = channelData.length;
  const frames = channelData[0]?.length || 0;
  if (channelData.some(channel => channel.length !== frames)) throw new RangeError("Inconsistent WAV channels");
  const prefix = wavHeader(channels, frames, sampleRate, bitDepth);
  const header = prefix.byteLength;
  const floating = bitDepth === "float32";
  const bits = floating ? 32 : bitDepth;
  const buffer = new ArrayBuffer(new DataView(prefix).getUint32(4, true) + 8);
  new Uint8Array(buffer).set(new Uint8Array(prefix));
  const view = new DataView(buffer);
  const scale = 2 ** (bits - 1);
  let offset = header;
  for (let frame = 0; frame < frames; frame += 1) {
    const index = reverse ? frames - frame - 1 : frame;
    for (let channel = 0; channel < channels; channel += 1) {
      const raw = channelData[channel][index];
      if (!Number.isFinite(Math.fround(raw))) throw new RangeError("Invalid WAV sample");
      if (floating) {
        view.setFloat32(offset, raw, true);
      } else if (legacyPCM16 && bits === 16) {
        // Preserve the deterministic granular engine's existing PCM contract.
        const limited = Math.max(-1, Math.min(1, raw));
        view.setInt16(offset, limited < 0 ? limited * 32768 : limited * 32767, true);
      } else {
        const noise = dither && raw !== 0 ? Math.random() - Math.random() : 0;
        const value = Math.max(-scale, Math.min(scale - 1, Math.round(raw * scale + noise)));
        if (bits === 24) {
          view.setUint16(offset, value & 0xffff, true);
          view.setUint8(offset + 2, (value >> 16) & 0xff);
        } else if (bits === 32) {
          view.setInt32(offset, value, true);
        } else {
          view.setInt16(offset, value, true);
        }
      }
      offset += bits / 8;
    }
  }
  return new Blob([buffer], { type: "audio/wav" });
}

/* ── AudioWorklet processors ─────────────────────────────────────────
   The v2 processor wraps the same DSP as the offline hosts. Keep the
   previous processor isolated for explicitly versioned legacy patches. */

export const WORKLET_SOURCE = `
const MICRO_SPECS = ${JSON.stringify(MICRO_SPECS)};
const MicroDSP = (${createMicroDSP.toString()})(sampleRate);
class GermGranularProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    this.kernel = new MicroDSP(options?.processorOptions);
    this.grains = this.kernel.grains;
    this.freeGrains = this.kernel.freeGrains;
    this.monitor = !!options?.processorOptions?.monitor;
    this.paused = !!options?.processorOptions?.paused;
    this.at = 0;
    this.tick = 0;
    this.interval = sampleRate / (this.kernel.type === "metabolism" ? 50 : 8);
    this.port.onmessage = ({data}) => {
      if (data.dispose) this.done = true;
      else if (data.transport === "start") {
        this.kernel.reset(data.params);
        this.tick = 0;
        this.paused = this.stopping = false;
        this.at = data.frame;
      } else if (data.transport === "stop") {
        if (this.at) this.paused = true;
        else this.stopping = true;
      } else this.kernel.setParams(data);
    };
  }
  process(inputs, outputs) {
    if (this.done) return false;
    const input = inputs[0], out = outputs[0];
    if (this.paused || !input?.[0] || !out?.[0]) return true;
    const offset = this.at ? Math.max(0, this.at - currentFrame) : 0;
    if (offset >= out[0].length) return true;
    this.at = 0;
    if (offset) {
      this.kernel.process(input[0].subarray(offset), (input[1] || input[0]).subarray(offset),
        out[0].subarray(offset), out[1]?.subarray(offset));
    } else this.kernel.process(input[0], input[1] || input[0], out[0], out[1]);
    if (this.stopping) {
      // Natural end can otherwise leave an infinite spectral freeze running.
      for (const channel of out) {
        for (let i = 0; i < channel.length; ++i) channel[i] *= 1 - (i+1) / channel.length;
      }
      this.paused = true;
    }
    if (this.monitor && (this.tick += out[0].length) >= this.interval) {
      this.tick = 0;
      this.port.postMessage(this.kernel.describe());
    }
    return true;
  }
}

class GermLegacyGranularProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const seconds = 3;
    this.ringSize = Math.max(1, Math.floor(seconds * sampleRate));
    this.ring = [new Float32Array(this.ringSize), new Float32Array(this.ringSize)];
    this.writeIndex = 0;
    this.filled = 0;
    this.grains = [];
    this.freeGrains = Array.from({length: 48}, () => ({}));
    this.spawnDebt = 0;
    this.params = {
      density: 0.58, sizeMs: 70, jitter: 0.35, scatter: 0.25, spray: 0.4,
    };
    this.setParams((options && options.processorOptions) || {});
    this.port.onmessage = (event) => this.setParams(event.data || {});
  }
  setParams(next) {
    if (next.dispose) this.done = true;
    const p = this.params;
    if (Number.isFinite(next.density)) p.density = Math.min(1, Math.max(0, next.density));
    if (Number.isFinite(next.sizeMs)) p.sizeMs = Math.min(400, Math.max(8, next.sizeMs));
    if (Number.isFinite(next.jitter)) p.jitter = Math.min(1, Math.max(0, next.jitter));
    if (Number.isFinite(next.scatter)) p.scatter = Math.min(1, Math.max(0, next.scatter));
    if (Number.isFinite(next.spray)) p.spray = Math.min(1, Math.max(0, next.spray));
    if (["hann", "gaussian", "triangular"].includes(next.envelope)) p.envelope = next.envelope;
  }
  spawnGrain() {
    if (this.grains.length >= 48 || this.filled < sampleRate * 0.05) return;
    const p = this.params;
    const total = Math.max(64, Math.floor((p.sizeMs / 1000) * sampleRate));
    const back = 0.012 + p.jitter * 0.45;
    const maxBack = Math.min(this.filled - total - 8, back * sampleRate);
    if (maxBack <= 0) return;
    const offset = 8 + Math.random() * maxBack;
    const semis = (Math.random() * 2 - 1) * p.scatter * 7;
    const step = Math.pow(2, semis / 12);
    const pan = (Math.random() * 2 - 1) * p.spray;
    const grain = this.freeGrains.pop();
    // Keep the v1 placement and envelope except where a rising grain
    // would run through the cursor before its last interpolation tap.
    grain.pos = this.writeIndex - Math.max(offset, 2 + Math.ceil(Math.max(0, (step - 1) * (total - 1))));
    grain.step = step;
    grain.i = 0;
    grain.total = total;
    grain.ampL = Math.SQRT1_2 * Math.cos((pan + 1) * Math.PI / 4) * 1.35;
    grain.ampR = Math.SQRT1_2 * Math.sin((pan + 1) * Math.PI / 4) * 1.35;
    this.grains.push(grain);
  }
  process(inputs, outputs) {
    if (this.done) return false;
    const input = inputs[0];
    const output = outputs[0];
    if (!output || !output[0]) return true;
    const frames = output[0].length;
    const inL = input && input[0] ? input[0] : null;
    const inR = input && input[1] ? input[1] : inL;
    const ringL = this.ring[0], ringR = this.ring[1], size = this.ringSize;
    let write = this.writeIndex % size;
    for (let i = 0; i < frames; i += 1) {
      ringL[write] = inL ? inL[i] : 0;
      ringR[write] = inR ? inR[i] : 0;
      if (++write === size) write = 0;
    }
    this.writeIndex += frames;
    this.filled = Math.min(this.ringSize, this.filled + frames);
    const perSecond = 4 + this.params.density * 116;
    this.spawnDebt += (frames / sampleRate) * perSecond;
    while (this.spawnDebt >= 1) {
      this.spawnDebt -= 1;
      this.spawnGrain();
    }
    const outL = output[0];
    const outR = output[1] || output[0];
    outL.fill(0);
    if (outR !== outL) outR.fill(0);
    const twoPi = Math.PI * 2;
    const { floor, cos, exp, pow, abs } = Math;
    const gaussian = this.params.envelope === "gaussian";
    const triangular = this.params.envelope === "triangular";
    for (let g = this.grains.length - 1; g >= 0; g -= 1) {
      const grain = this.grains[g];
      const remaining = Math.min(frames, grain.total - grain.i);
      for (let i = 0; i < remaining; i += 1) {
        const phase = (grain.i + i) / grain.total;
        const window = gaussian ? exp(-0.5 * pow((phase - 0.5) / 0.18, 2))
          : triangular ? 1 - abs(2 * phase - 1) : 0.5 - 0.5 * cos(twoPi * phase);
        const readPos = grain.pos + (grain.i + i) * grain.step;
        // Spawn offsets are shorter than the filled history, so base >= 0.
        const base = floor(readPos);
        const frac = readPos - base;
        const idx0 = base % size;
        const idx1 = idx0 + 1 === size ? 0 : idx0 + 1;
        const sampleL = ringL[idx0] * (1 - frac) + ringL[idx1] * frac;
        const sampleR = ringR[idx0] * (1 - frac) + ringR[idx1] * frac;
        outL[i] += sampleL * window * grain.ampL;
        if (outR !== outL) outR[i] += sampleR * window * grain.ampR;
      }
      grain.i += remaining;
      if (grain.i >= grain.total) {
        // Preserve accumulation order for the seeded offline renderer.
        for (let j = g + 1; j < this.grains.length; ++j) this.grains[j - 1] = this.grains[j];
        this.grains.pop();
        this.freeGrains.push(grain);
      }
    }
    return true;
  }
}

class GermGateProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    this.envelope = this.gain = this.holdFrames = 0;
    this.open = false;
    this.params = { threshold: 0.18, attack: 0.003, release: 0.22, hold: 0.03, rangeDb: 60, hysteresis: 6 };
    this.setParams(options?.processorOptions || {});
    this.port.onmessage = event => this.setParams(event.data || {});
  }
  setParams(next) {
    if (next.dispose) this.done = true;
    const p = this.params;
    for (const key in p) if (Number.isFinite(next[key])) p[key] = next[key];
    this.openAt = Math.max(0, Math.min(1, p.threshold)) * 0.5;
    this.closeAt = this.openAt * 10 ** (-Math.max(0, p.hysteresis) / 20);
    this.floor = 10 ** (-Math.max(0, p.rangeDb) / 20);
    this.hold = Math.round(sampleRate * Math.max(0, p.hold));
    this.attack = Math.exp(-1 / (Math.max(0.0001, p.attack) * sampleRate));
    this.release = Math.exp(-1 / (Math.max(0.001, p.release) * sampleRate));
    this.decay = Math.exp(-1 / (0.005 * sampleRate));
    if (!this.started) this.gain = this.floor;
  }
  process([input], [output]) {
    if (this.done) return false;
    if (!output?.length || !input?.length) return true;
    this.started = true;
    for (let i = 0; i < output[0].length; ++i) {
      let peak = 0;
      for (let c = 0; c < input.length; ++c) peak = Math.max(peak, Math.abs(input[c][i]));
      this.envelope = Math.max(peak, this.envelope * this.decay);
      if (this.envelope >= (this.open ? this.closeAt : this.openAt)) {
        this.open = true;
        this.holdFrames = this.hold;
      } else if (this.holdFrames > 0) this.holdFrames--;
      else this.open = false;
      const target = this.open ? 1 : this.floor;
      const coef = target > this.gain ? this.attack : this.release;
      this.gain = !this.openAt || this.floor === 1 ? 1 : target + (this.gain - target) * coef;
      for (let c = 0; c < output.length; ++c) output[c][i] = (input[c] || input[0])[i] * this.gain;
    }
    return true;
  }
}

// Two variable delay heads with complementary Hann windows. Both channels
// share one phase and one read clock. The source transport is independent.
class GermPitchProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.span = Math.round(sampleRate * 0.05);
    this.margin = Math.ceil(sampleRate * 0.006);
    this.size = this.span + 2 * this.margin + 8;
    this.offsetA = this.offsetB = this.period = this.elapsed = this.prev = this.lastPeriod = 0;
    this.floor = Math.floor;
    this.cos = Math.cos;
    this.ring = [new Float32Array(this.size), new Float32Array(this.size)];
    this.phase = this.index = this.mix = 0;
    this.ratio = this.target = 1;
    this.slew = 1 - Math.exp(-1 / (sampleRate * 0.008));
    this.port.onmessage = ({ data }) => {
      if (data.dispose) this.done = true;
      if (Number.isFinite(data.semitones)) {
        this.target = 2 ** (Math.max(-48, Math.min(48, data.semitones)) / 12);
        this.fine = data.quality !== "fast";
      }
    };
  }
  // On stable periodic input, reset only the inaudible head, aligned
  // to the nearest whole cycle of the other head. Never retime a live head.
  align(other) {
    if (!this.fine || !this.period || this.elapsed > this.period * 1.1) return 0;
    const distance = (this.ratio > 1 ? 0.5 : -0.5) * this.span - other;
    return Math.round(distance / this.period) * this.period - distance;
  }
  read(buf, pos) {
    if (pos < 0) pos += this.size;
    const i = this.floor(pos), t = pos - i;
    const a = buf[i], b = buf[(i + 1) % this.size];
    if (!this.fine) return a + t * (b - a);
    const prev = buf[(i + this.size - 1) % this.size], next = buf[(i + 2) % this.size];
    return a + t * 0.5 * (b - prev + t * (2*prev - 5*a + 4*b - next + t * (3*(a-b) + next-prev)));
  }
  process([input], [output]) {
    if (this.done) return false;
    if (!input?.length || !output?.length) return true;
    const active = this.target !== 1;
    if (!active && this.mix === 0) {
      for (let c = 0; c < output.length; ++c) output[c].set(input[c] || input[0]);
      this.started = true;
      return true;
    }
    if (!this.started) { this.ratio = this.target; this.mix = 1; }
    this.started = true;
    for (let i = 0; i < output[0].length; ++i) {
      this.ratio += (this.target - this.ratio) * this.slew;
      const fade = 1 / (sampleRate * 0.008);
      if (active) this.mix = this.mix + fade >= 1 ? 1 : this.mix + fade;
      else this.mix = this.mix <= fade ? 0 : this.mix - fade;
      const sample = input[0][i];
      this.elapsed++;
      if (this.prev <= 0 && sample > 0) {
        const fractional = sample / (sample - this.prev);
        const period = this.elapsed - fractional;
        this.period = period >= 8 && period <= 2 * this.margin &&
          Math.abs(period - this.lastPeriod) < period * 0.02 ? period : 0;
        this.lastPeriod = period;
        this.elapsed = fractional;
      }
      this.prev = sample;
      const base = this.index - 3 - this.margin - this.phase * this.span;
      const a = base - this.offsetA;
      const b = base + (this.phase < 0.5 ? -0.5 : 0.5) * this.span - this.offsetB;
      const w = 0.5 - 0.5 * this.cos(6.283185307179586 * this.phase);
      for (let c = 0; c < output.length; ++c) {
        const buf = this.ring[c] || this.ring[0];
        const x = (input[c] || input[0])[i];
        buf[this.index] = x;
        const wet = this.read(buf, a) * w + this.read(buf, b) * (1 - w);
        output[c][i] = x + this.mix * (wet - x);
      }
      const first = this.phase < 0.5;
      this.phase += (1 - this.ratio) / this.span;
      if (this.phase >= 1 || this.phase < 0) {
        this.phase -= this.floor(this.phase);
        this.offsetA = this.align(this.offsetB);
      } else if (first !== (this.phase < 0.5)) this.offsetB = this.align(this.offsetA);
      this.index = (this.index + 1) % this.size;
    }
    if (!this.mix) {
      this.ring[0].fill(0);
      this.ring[1].fill(0);
      this.ratio = 1;
      this.offsetA = this.offsetB = this.period = this.elapsed = this.prev = this.lastPeriod = 0;
    }
    return true;
  }
}

class GermRecorderProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.free = Array.from({length: 12}, () => new Float32Array(16384));
    this.active = false;
    this.done = false;
    this.count = this.frames = this.sequence = 0;
    this.port.onmessage = ({data}) => {
      if (this.done) return;
      if (data.type === "abort") this.done = true;
      if (data.type === "start") this.active = true;
      if (data.type === "recycle") this.free.push(data.pcm);
      if (data.type === "stop") {
        if (this.count) this.flush();
        this.done = true;
        this.port.postMessage({ type: "stopped", frames: this.frames, sequence: this.sequence });
      }
    };
  }
  flush() {
    const pcm = this.pcm;
    this.port.postMessage({ type: "pcm", pcm, count: this.count, sequence: this.sequence++ }, [pcm.buffer]);
    this.pcm = null;
    this.count = 0;
  }
  process(inputs, outputs) {
    if (this.done) return false;
    if (!this.active) return true;
    const [left, right = left] = inputs[0];
    const length = outputs[0][0].length;
    for (let i = 0; i < length; ++i) {
      if (!this.pcm) {
        this.pcm = this.free.pop();
        if (!this.pcm) {
          this.done = true;
          this.port.postMessage({type: "overflow", frames: this.frames});
          return false;
        }
      }
      this.pcm[this.count] = left ? left[i] : 0;
      this.pcm[8192 + this.count] = right ? right[i] : 0;
      ++this.frames;
      if (++this.count === 8192) this.flush();
    }
    return true; // The output stays silent. It also supplies the quantum size during silence.
  }
}

registerProcessor("germ-granular", GermGranularProcessor);
registerProcessor("germ-gate", GermGateProcessor);
registerProcessor("germ-recorder", GermRecorderProcessor);
registerProcessor("germ-pitch", GermPitchProcessor);
registerProcessor("germ-granular-v1", GermLegacyGranularProcessor);
`;

const workletReady = new WeakMap();

export async function ensureWorklets(context) {
  if (!context?.audioWorklet?.addModule) return false;
  if (workletReady.has(context)) return workletReady.get(context);
  const promise = (async () => {
    const url = URL.createObjectURL(new Blob([WORKLET_SOURCE], { type: "application/javascript" }));
    try {
      await context.audioWorklet.addModule(url);
      return true;
    } catch (error) {
      console.warn("germ audio worklets unavailable:", error?.message || error);
      return false;
    } finally {
      URL.revokeObjectURL(url);
    }
  })();
  workletReady.set(context, promise);
  return promise;
}

export function createGranularNode(context, params = {}) {
  try {
    const node = new AudioWorkletNode(context, params.legacy ? "germ-granular-v1" : "germ-granular", {
      numberOfInputs: 1,
      numberOfOutputs: 1,
      outputChannelCount: [2],
      processorOptions: params,
    });
    return node;
  } catch {
    return null;
  }
}

export function createPitchNode(context) {
  try {
    return new AudioWorkletNode(context, "germ-pitch", { channelCount: 2, channelCountMode: "clamped-max" });
  } catch {
    return null;
  }
}

export function createGateNode(context, params = {}) {
  try {
    return new AudioWorkletNode(context, "germ-gate", {
      numberOfInputs: 1,
      numberOfOutputs: 1,
      outputChannelCount: [2],
      processorOptions: params,
    });
  } catch {
    return null;
  }
}

/* ── Trigger voice pool ───────────────────────────────────────────────
   Sample-accurate polyphonic one-shots for pads and clocked triggers:
   AudioBufferSource voices with anti-click envelopes, per-voice gain and
   pan, and oldest-voice stealing — replacing the raw new Audio() per
   hit that bypassed the master bus entirely.                          */

export function createVoicePool(context, destination, { maxVoices = 32, onEnded } = {}) {
  const voices = new Set();
  const fading = new Set();
  function detach(voice) {
    voices.delete(voice);
    fading.delete(voice);
    for (const node of [voice.source, voice.gain, voice.panner]) {
      try { node?.disconnect(); } catch {}
    }
  }
  function stealOldest() {
    let oldest = null;
    voices.forEach((voice) => {
      if (!oldest || voice.startedAt < oldest.startedAt) oldest = voice;
    });
    if (oldest) release(oldest, 0.012);
  }
  function release(voice, fadeSeconds = 0.01) {
    const now = context.currentTime;
    voices.delete(voice);
    if (fadeSeconds <= 0 || voice.startedAt >= now || fading.size >= maxVoices) {
      try { voice.source.stop(now); } catch {}
      detach(voice);
      return;
    }
    fading.add(voice);
    try {
      voice.gain.gain.cancelScheduledValues(now);
      voice.gain.gain.setValueAtTime(voice.gain.gain.value, now);
      voice.gain.gain.linearRampToValueAtTime(0, now + fadeSeconds);
      voice.source.stop(now + fadeSeconds + 0.005);
    } catch { detach(voice); }
  }
  return {
    trigger(buffer, { gain = 1, pan = 0, rate = 1, when = 0 } = {}) {
      if (!buffer) return null;
      if (voices.size >= maxVoices) stealOldest();
      const source = context.createBufferSource();
      source.buffer = buffer;
      source.playbackRate.value = Math.min(4, Math.max(0.25, Number(rate) || 1));
      const gainNode = context.createGain();
      const panner = context.createStereoPanner ? context.createStereoPanner() : null;
      const level = Math.min(2, Math.max(0, Number(gain) || 0));
      const startAt = context.currentTime + Math.max(0, when);
      gainNode.gain.setValueAtTime(0, startAt);
      gainNode.gain.linearRampToValueAtTime(level, startAt + 0.003);
      source.connect(gainNode);
      if (panner) {
        panner.pan.value = Math.min(1, Math.max(-1, Number(pan) || 0));
        gainNode.connect(panner);
        panner.connect(destination);
      } else {
        gainNode.connect(destination);
      }
      const voice = { source, gain: gainNode, panner, startedAt: startAt };
      voices.add(voice);
      source.addEventListener("ended", () => {
        const active = voices.has(voice);
        detach(voice);
        if (active) onEnded?.();
      });
      try { source.start(startAt); } catch (error) { detach(voice); throw error; }
      return voice;
    },
    stopAll(fadeSeconds = 0.015) {
      if (fadeSeconds <= 0) [...fading].forEach(voice => release(voice, 0));
      [...voices].forEach((voice) => release(voice, fadeSeconds));
    },
    get activeCount() { return voices.size; },
  };
}
