// Options let the Chamber inject its shared playback context and master-bus
// destination so wavetable voices obey the master volume, limiter, and
// recording tap. Standalone use (no options) still works with an own context.
function finiteOption(value, fallback) {
  if (value === null || value === undefined) return fallback;
  if (typeof value === "string" && !value.trim()) return fallback;
  const number = Number(value);
  return Number.isFinite(number) ? number : fallback;
}

export function createGermSynthEngine({ getContext = null, getDestination = null } = {}) {
  let ownContext = null;
  let voice = null;
  let currentTable = null;
  let generation = 0;

  const ATTACK = 0.006;
  const RELEASE = 0.045;

  function ensureContext() {
    const shared = typeof getContext === "function" ? getContext() : null;
    if (shared) return shared;
    if (!ownContext) {
      const AudioContextCtor = window.AudioContext || window.webkitAudioContext;
      if (!AudioContextCtor) throw new Error("Web Audio is not available.");
      ownContext = new AudioContextCtor();
    }
    return ownContext;
  }

  function destinationFor(ctx) {
    const shared = typeof getDestination === "function" ? getDestination() : null;
    return shared || ctx.destination;
  }

  // Explicit stop honors the programmed release. Panic also disconnects
  // voices already releasing, including a preview replaced by another note.
  const releasing = new Set();
  function detach(v) {
    if (voice === v) voice = null;
    releasing.delete(v);
    for (const node of v.nodes) {
      try { node.disconnect(); } catch {}
    }
  }
  function stop({ immediate = false } = {}) {
    ++generation;
    const v = voice;
    voice = null;
    if (immediate) {
      if (v) releasing.add(v);
      for (const old of releasing) {
        for (const osc of old.oscillators) { try { osc.stop(); } catch {} }
        detach(old);
      }
      return;
    }
    if (!v) return;
    // Keep at most one overlapping release during rapid retriggers.
    for (const old of releasing) {
      for (const osc of old.oscillators) { try { osc.stop(); } catch {} }
      detach(old);
    }
    releasing.add(v);
    const now = v.context.currentTime;
    const gain = v.gain.gain;
    if (gain.cancelAndHoldAtTime) gain.cancelAndHoldAtTime(now);
    else {
      gain.cancelScheduledValues(now);
      gain.setValueAtTime(gain.value, now);
    }
    gain.linearRampToValueAtTime(0, now + v.release);
    for (const osc of v.oscillators) osc.stop(now + v.release + 0.01);
  }

  async function dispose() {
    stop({ immediate: true });
    const context = ownContext;
    ownContext = null;
    if (context && context.state !== "closed") await context.close();
  }

  async function loadWavetable(detail, frames) {
    currentTable = normalizeTable(detail, frames);
    return currentTable;
  }

  function waveAt(v, position, limit) {
    const key = position + "/" + limit;
    if (v.waves.has(key)) return v.waves.get(key);
    const {real,imag} = blendBank(v.table,position,limit);
    const wave = v.context.createPeriodicWave(real,imag,{disableNormalization:true});
    if (v.waves.size >= 32) v.waves.delete(v.waves.keys().next().value);
    v.waves.set(key,wave);
    return wave;
  }

  function update(params = {}) {
    const v = voice;
    if (!v) return;
    const now = v.context.currentTime;
    const set = (param, value) => {
      if (v.values.get(param) === value) return;
      if (!v.values.has(param) || !param.setTargetAtTime) param.value = value;
      else param.setTargetAtTime(value, now, 0.012);
      v.values.set(param, value);
    };
    const count = v.table.frameCount;
    v.phase = (v.phase + (now - v.last) * v.speed) % 1;
    v.last = now;
    v.speed = finiteOption(params.scanSpeed, 0);
    const position = Math.max(0, Math.min(1, params.tablePosition ?? params.position ?? 0));
    const base = position * (count - 1) + finiteOption(params.wavetableIndex, 0);
    const hz = noteToFrequency(params.note ?? v.note) * 2 ** ((Number(params.pitch || 0) + Number(params.fineTune || 0) / 100) / 12);
    const cents = finiteOption(params.unisonDetune, 0);
    const index = ((base + v.phase * count) % count + count) % count;
    const limit = ceiling(v.table, Math.max(hz,hz*2**(cents/1200)), v.context.sampleRate || 44100);
    if (index !== v.index || limit !== v.limit) {
      const wave = waveAt(v, index, limit);
      for (const osc of v.oscillators) osc.setPeriodicWave(wave);
      v.index = index;
      v.limit = limit;
    }
    set(v.source.frequency, hz);
    set(v.oscillators[1].frequency, hz * 2 ** (cents / 1200));
    set(v.blend.gain, cents ? 0.5 : 0);
    set(v.direct.gain, cents ? 0.5 : 1);
    v.release = Math.max(0.001, finiteOption(params.ampRelease, RELEASE));
    const sustain = Math.max(0, Math.min(1, params.ampSustain ?? 1));
    const level = Math.max(0, Math.min(1, finiteOption(params.gain, v.level)));
    if (v.filter) {
      const elapsed = now - v.start;
      const env = elapsed < v.attack ? elapsed / v.attack
        : sustain + (1 - sustain) * Math.max(0, 1 - (elapsed - v.attack) / v.decay);
      const cutoff = finiteOption(params.filterCutoff, 20000) * 2 ** (env * 4 * finiteOption(params.filterEnvAmount, 0));
      set(v.filter.frequency, Math.max(20, Math.min(v.context.sampleRate / 2, cutoff)));
      set(v.filter.Q, finiteOption(params.filterResonance, 0.7));
    }
    if (v.hold && now >= v.sustainAt && v.sustainLevel !== level * sustain) {
      v.sustainLevel = level * sustain;
      v.gain.gain.setTargetAtTime(v.sustainLevel, now, 0.012);
    }
  }

  async function play(params, hold) {
    stop();
    const token = generation;
    const ctx = ensureContext();
    if (ctx.state === "suspended") await ctx.resume();
    if (token !== generation) return;
    if (!currentTable) throw new Error("Load a wavetable first.");
    const now = ctx.currentTime;
    const gain = ctx.createGain();
    const direct = ctx.createGain(), blend = ctx.createGain();
    const filter = ctx.createBiquadFilter?.();
    const source = ctx.createOscillator(), second = ctx.createOscillator();
    const level = Math.max(0, Math.min(1, finiteOption(params.gain, hold ? 0.35 : 0.45)));
    const duration = hold ? Infinity : Math.max(0.05, finiteOption(params.duration, 0.7));
    // Attack and decay latch at note-on. Sustain and note-off release remain live.
    const attack = Math.min(duration, Math.max(0.001, finiteOption(params.ampAttack, ATTACK)));
    const decay = Math.max(0.001, finiteOption(params.ampDecay, 0.01));
    const sustainAt = now + Math.min(duration, attack + decay);
    const sustainLevel = level * Math.max(0, Math.min(1, params.ampSustain ?? 1));
    const v = voice = {
      context: ctx, source, gain, filter, direct, blend, oscillators: [source, second],
      nodes: [source, second, direct, blend, filter, gain].filter(Boolean),
      note: params.note || "C3", level, hold, attack, decay, sustainAt, sustainLevel,
      table: currentTable, waves: new Map(), values: new Map(), start: now, last: now, speed: 0, phase: 0,
    };
    try {
      update(params);
      source.connect(direct);
      second.connect(blend);
      direct.connect(filter || gain);
      blend.connect(filter || gain);
      filter?.connect(gain);
      gain.connect(destinationFor(ctx));
      gain.gain.setValueAtTime(0, now);
      gain.gain.linearRampToValueAtTime(level, now + attack);
      gain.gain.linearRampToValueAtTime(sustainLevel, sustainAt);
      if (!hold) {
        gain.gain.setValueAtTime(sustainLevel, now + duration);
        gain.gain.linearRampToValueAtTime(0, now + duration + v.release);
      }
      source.onended = () => detach(v);
      for (const osc of v.oscillators) {
        osc.start(now);
        if (!hold) osc.stop(now + duration + v.release + 0.01);
      }
    } catch (error) {
      stop({ immediate: true });
      throw error;
    }
  }
  const previewFrame = (params = {}) => play(params, false);
  const holdNote = (params = {}) => play(params, true);

  function renderPreviewBuffer({ position = 0, scanEnd = position, note = "C3", duration = 1, gain = 0.5 } = {}) {
    if (!currentTable) throw new Error("Load a wavetable first.");
    const sampleRate = 44100;
    const frameCount = Math.max(1, Math.floor(duration * sampleRate));
    const output = new Float32Array(frameCount);
    const frequency = noteToFrequency(note);
    const limit = ceiling(currentTable,frequency,sampleRate);
    const bound = x => Math.min(1,Math.max(0,x))*(currentTable.frameCount-1);
    const start = bound(position), end = bound(scanEnd);
    for(let i=0;i<frameCount;i++) {
      const x = start + (end-start)*i/Math.max(1,frameCount-1);
      const a = coefficients(currentTable,Math.floor(x));
      const b = coefficients(currentTable,Math.ceil(x));
      const fraction = x-Math.floor(x);
      const phase = (i*frequency/sampleRate%1)*2*Math.PI;
      let sum = 0;
      for(let h=1;h<=limit;h++){
        sum += (a.real[h]+(b.real[h]-a.real[h])*fraction)*Math.cos(phase*h)
          +(a.imag[h]+(b.imag[h]-a.imag[h])*fraction)*Math.sin(phase*h);
      }
      output[i] = sum*gain*Math.min(1,i/(sampleRate*ATTACK),(frameCount-1-i)/(sampleRate*RELEASE));
    }
    return output;
  }

  return {
    loadWavetable,
    previewFrame,
    holdNote,
    stop,
    dispose,
    renderPreviewBuffer,
    get currentTable() { return currentTable; },
    update,
    get voice() { return voice; },
    get holdActive() { return !!voice?.hold; },
  };
}

export async function loadWavetable(detail, frames) {
  return normalizeTable(detail, frames);
}

export function previewFrame(table, position = 0) {
  return frameAtPosition(table, position);
}

export function holdNote(engine, options = {}) {
  return engine.holdNote(options);
}

export function stop(engine) {
  return engine.stop();
}

export function renderPreviewBuffer(engine, options = {}) {
  return engine.renderPreviewBuffer(options);
}

function ceiling(table,hz,rate) {
  return Math.max(0,Math.min(64,Math.floor((table.frameSize-1)/2),Math.ceil(rate/(2*hz))-1));
}

// Cache only the retained positive harmonics. PeriodicWave's sine term
// has the opposite sign from the imaginary component of the forward FFT.
function coefficients(table,index) {
  if (table.bank.has(index)) return table.bank.get(index);
  const size = table.frameSize;
  const real = new Float32Array(65), imag = new Float32Array(65);
  for(let h=1; h<=Math.min(64,(size-1)/2); h++){
    const step = 2*Math.PI*h/size, c=Math.cos(step), s=Math.sin(step);
    let re=0, im=0, x=1, y=0;
    for(let j=0;j<size;j++){
      const sample = table.frames[index*size+j];
      re += sample*x;
      im += sample*y;
      const next = x*c-y*s;
      y=x*s+y*c;
      x=next;
    }
    real[h]=2*re/size;
    imag[h]=2*im/size;
  }
  const entry={real,imag};
  table.bank.set(index,entry);
  return entry;
}

export function blendBank(table,index,limit) {
  const low=Math.floor(index), fraction=index-low;
  const a=coefficients(table,low), b=coefficients(table,(low+1)%table.frameCount);
  const real=new Float32Array(Math.max(2,limit+1)), imag=new Float32Array(real.length);
  for(let h=1;h<=limit;h++){
    real[h]=a.real[h]+fraction*(b.real[h]-a.real[h]);
    imag[h]=a.imag[h]+fraction*(b.imag[h]-a.imag[h]);
  }
  return {real,imag};
}

function normalizeTable(detail, frames) {
  const frameSize = Number(detail?.frame_size || detail?.frameSize || 2048);
  const frameCount = Number(detail?.frame_count || detail?.frameCount || Math.floor(frames.length / frameSize));
  return {
    detail,
    frameSize,
    frameCount,
    bank: new Map(),
    frames,
  };
}

function frameAtPosition(table, position = 0) {
  const frameIndex = Math.max(0, Math.min(table.frameCount - 1, Math.round((Number(position) || 0) * (table.frameCount - 1))));
  const start = frameIndex * table.frameSize;
  return table.frames.slice(start, start + table.frameSize);
}

function noteToFrequency(note) {
  const match = String(note || "C3").trim().match(/^([A-Ga-g])([#b]?)(-?\d+)$/);
  if (!match) return 130.8128;
  const [, rawName, accidental, rawOctave] = match;
  const base = { C: 0, D: 2, E: 4, F: 5, G: 7, A: 9, B: 11 }[rawName.toUpperCase()];
  const semitone = base + (accidental === "#" ? 1 : accidental === "b" ? -1 : 0);
  const midi = (Number(rawOctave) + 1) * 12 + semitone;
  return 440 * (2 ** ((midi - 69) / 12));
}
