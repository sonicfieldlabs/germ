import { createGateNode, createReverbImpulse, setWetDry, smoothSet } from "./audio_engine.js?v=20261212-g6";

const clamp = (value, lo, hi) => Math.max(lo, Math.min(hi, value));
const modes = {
  slap: [0.45, 120, 10500, 0.42],
  tape: [1, 55, 5300, 1],
  dub: [1.5, 240, 2800, 1],
};

// Find the strongest short rise in linked energy, including hard-panned
// and opposite-polarity attacks. A user selection takes precedence in the UI.
export function strongestAttack(buffer, start, end) {
  const rate = buffer.sampleRate, step = Math.round(rate * 0.006);
  const channels = Array.from({ length: buffer.numberOfChannels }, (_, c) => buffer.getChannelData(c));
  const first = Math.max(0, Math.floor(start * rate));
  const stop = Math.min(buffer.length, Math.ceil(end * rate));
  let previous = 0, best = 1e-6, at = null;
  for (let i = first; i < stop; i += step) {
    let energy = 0;
    const limit = Math.min(stop, i + step);
    for (const data of channels) {
      for (let j = i; j < limit; ++j) energy += data[j] * data[j];
    }
    const rms = Math.sqrt(energy / (step * channels.length));
    const rise = rms - previous;
    if (rise > best) { best = rise; at = i / rate; }
    previous = rms;
  }
  return at;
}

export function saturationCurve() {
  // Linear at the origin. Drive and compensation are smoothed AudioParams.
  return Float32Array.from({ length: 2049 }, (_, i) => Math.tanh((i - 1024) / 256));
}

export function createEffect(ctx, type, params, ready) {
  const nodes = [];
  const keep = node => { nodes.push(node); return node; };
  const gain = () => keep(ctx.createGain());
  const biquad = kind => {
    const filter = keep(ctx.createBiquadFilter());
    filter.type = kind;
    filter.Q.value = Math.SQRT1_2;
    return filter;
  };
  const frequency = hz => clamp(hz, 10, ctx.sampleRate * 0.48);
  let initial = true;
  const set = (param, value, glide = 0.018) => smoothSet(param, value, ctx, initial ? 0 : glide);
  function unit(input, output, update) {
    update(params);
    initial = false;
    return { input, output, nodes, apply: update };
  }

  if (type === "gate") {
    const gate = ready && createGateNode(ctx, params);
    if (!gate) return null;
    keep(gate);
    return unit(gate, gate, p => { if (!initial) gate.port.postMessage(p); });
  }
  if (type === "pan") {
    if (!ctx.createStereoPanner) return null;
    const pan = keep(ctx.createStereoPanner());
    const split = keep(ctx.createChannelSplitter(2));
    const merge = keep(ctx.createChannelMerger(2));
    const direct = [gain(), gain()], cross = [gain(), gain()];
    pan.connect(split);
    for (let i = 0; i < 2; i++) {
      split.connect(direct[i], i);
      split.connect(cross[i], i);
      direct[i].connect(merge, 0, i);
      cross[i].connect(merge, 0, 1 - i);
    }
    return unit(pan, merge, p => {
      set(pan.pan, clamp(p.pan ?? 0, -1, 1));
      const width = clamp(p.width ?? 1, 0, 2);
      const balance = clamp(p.balance ?? 0, -1, 1);
      for (let i = 0; i < 2; i++) {
        const level = 1 - Math.max(0, i === 0 ? balance : -balance);
        set(direct[i].gain, level * (1 + width) / 2);
        set(cross[1 - i].gain, level * (1 - width) / 2);
      }
    });
  }
  if (type === "filter") {
    const bands = [80, 300, 1100, 3900, 12500].map(hz => {
      const band = biquad("peaking");
      band.frequency.value = frequency(hz);
      return band;
    });
    const cut = biquad("peaking");
    bands.reduce((last, next) => { last.connect(next); return next; }).connect(cut);
    return unit(bands[0], cut, p => {
      const mode = ["lowpass", "highpass", "bandpass"].includes(p.mode) ? p.mode : "peaking";
      if (mode !== cut.type) cut.type = mode;
      set(cut.frequency, frequency(p.cutoff ?? 4800));
      set(cut.Q, clamp(p.q ?? 0.7, 0.1, 8));
      bands.forEach((band, i) => set(band.gain, (clamp(p.curve?.[i] ?? 0.5, 0, 1) - 0.5) * 24));
    });
  }
  if (type === "saturation") {
    const pre = gain(), shape = keep(ctx.createWaveShaper()), post = gain();
    const dc = biquad("highpass"), tone = biquad("lowpass");
    dc.frequency.value = 15;
    shape.curve = saturationCurve();
    pre.connect(shape);
    shape.connect(dc);
    dc.connect(tone);
    tone.connect(post);
    return unit(pre, post, p => {
      const drive = clamp(p.drive ?? 0.28, 0, 1);
      const amount = 1 + drive * ({ subtle: 1.5, warm: 5, hard: 15 }[p.mode] ?? 5);
      const quality = ["none", "2x", "4x"].includes(p.quality) ? p.quality : "2x";
      if (shape.oversample !== quality) shape.oversample = quality;
      set(pre.gain, amount / 4);
      set(post.gain, 1 / Math.sqrt(amount));
      set(tone.frequency, frequency(750 * 26 ** clamp(p.tone ?? 0.55, 0, 1)));
    });
  }
  if (type !== "space" && type !== "echo") return null;
  const input = gain(), output = gain(), dry = gain(), wet = gain();
  input.connect(dry);
  dry.connect(output);
  wet.connect(output);
  const mix = amount => setWetDry(ctx, dry, wet, amount, initial ? 0 : 0.018);
  if (type === "echo") {
    const delay = keep(ctx.createDelay(2)), feedback = gain();
    const bass = biquad("highpass"), treble = biquad("lowpass");
    // Web Audio specifies low/high-pass Q as resonance in dB.
    bass.Q.value = treble.Q.value = -3;
    input.connect(delay);
    delay.connect(bass);
    bass.connect(treble);
    treble.connect(wet);
    treble.connect(feedback);
    feedback.connect(delay);
    return unit(input, output, p => {
      const [factor, lo, hi, regen] = modes[p.mode] || modes.tape;
      set(delay.delayTime, clamp(p.time ?? 0.28, 0.04, 1.2) * factor, 0.045);
      set(bass.frequency, frequency(lo));
      set(treble.frequency, frequency(hi));
      set(feedback.gain, clamp(p.feedback ?? 0.32, 0, 0.85) * regen);
      mix(p.mix ?? 0.25);
    });
  }

  const pre = keep(ctx.createDelay(0.25)), damp = biquad("lowpass");
  const tap = keep(ctx.createDelay(0.05)), early = gain();
  tap.delayTime.value = 0.013;
  input.connect(pre);
  pre.connect(tap);
  tap.connect(early);
  early.connect(damp);
  damp.connect(wet);
  const slots = [0, 1].map(() => {
    const send = gain(), convolver = keep(ctx.createConvolver());
    send.gain.value = 0;
    pre.connect(send);
    send.connect(convolver);
    convolver.connect(damp);
    return { send, convolver };
  });
  let active = 0, current;
  return unit(input, output, p => {
    const mode = p.mode || "room";
    if (mode !== current) {
      // Fade the sends. The previous convolver can finish its tail.
      const next = 1 - active;
      slots[next].convolver.buffer = createReverbImpulse(ctx, mode);
      set(slots[next].send.gain, 1, 0.04);
      set(slots[active].send.gain, 0, 0.04);
      active = next;
      current = mode;
    }
    set(pre.delayTime, clamp(p.preDelay ?? 0.01, 0, 0.2));
    set(damp.frequency, frequency(18000 * 0.05 ** clamp(p.damping ?? 0.3, 0, 1)));
    set(early.gain, clamp(p.early ?? 0.22, 0, 1));
    mix(p.mix ?? 0.28);
  });
}
