// Micro v2. The worklet, local render worker and Node adapter use the same kernel.
// Each entry is the default value, minimum, maximum, step and display label.
// Discrete controls use a list of permitted values instead of a numeric range.
const mix = value => [value, 0, 1, .01, "Mix"];
const unit = (value, label) => [value, 0, 1, .01, label];
const size = value => [value, 8, 240, 1, "Size ms"];
const grain = {
  seed: [42, 0, 4294967295, 1, "Seed"],
  voices: [48, [4, 12, 24, 48], "Voices"],
};
const envelope = ["hann", ["hann", "triangular", "gaussian"], "Window"];
const scatter = unit(.25, "Pitch scatter");
const amplitude = unit(.15, "Level scatter");
const position = unit(.12, "Lookback");
const smoothing = value => [value, 0, 400, 1, "Smooth ms"];

export const MICRO_SPECS = {
  granular: {
    density: unit(.58, "Density"), sizeMs: [70, 8, 400, .1, "Size ms"],
    jitter: unit(.35, "Time jitter"), position, scatter, spray: unit(.4, "Stereo"),
    amplitude, envelope, ...grain, mix: mix(.32),
  },
  particle_engine: {
    grainSizeMs: size(42), density: unit(.7, "Density"), spray: unit(.34, "Spray"),
    jitter: unit(.28, "Time jitter"), trajectory: unit(.65, "Motion"), scatter,
    amplitude, position, envelope, ...grain, mix: mix(.5),
  },
  swarm: {
    density: unit(.76, "Density"), spread: unit(.62, "Spread"), jitter: unit(.48, "Jitter"),
    attraction: unit(.46, "Attract"), repulsion: unit(.32, "Repel"), ...grain, mix: mix(.52),
  },
  quanta: {
    rateHz: [18, 1, 80, .1, "Rate Hz"], durationMs: [28, 1, 180, 1, "Width ms"],
    frequencyScatter: unit(.35, "Scatter"), carrierHz: [620, 20, 6000, 1, "Carrier Hz"],
    ...grain, mix: mix(.45),
  },
  grain_culture: {
    grainSizeMs: size(35), density: unit(.62, "Density"), selection: unit(.7, "Brightness"),
    transientBias: unit(.3, "Attack bias"), ...grain, mix: mix(.45),
  },
  cell_splitter: {
    threshold: unit(.45, "Threshold"), minCellMs: [25, 5, 160, 1, "Min cell ms"],
    preserveTransients: [true, null, "Keep attacks"], mix: mix(.4),
  },
  colony: {
    families: [4, 1, 12, 1, "Families"], affinity: unit(.58, "Affinity"),
    drift: unit(.25, "Drift"), ...grain, mix: mix(.45),
  },
  microscope: {
    zoom: unit(.64, "Zoom"), transientFocus: unit(.6, "Transient"),
    partialFocus: unit(.45, "Partials"), mix: mix(.3),
  },
  spectral_tissue: {
    smear: unit(.52, "Smear"), freeze: unit(.42, "Freeze"), mask: unit(.34, "Mask"), mix: mix(.5),
  },
  membrane: {
    permeability: unit(.46, "Permeability"), cutoff: unit(.62, "Cutoff"),
    reject: unit(.22, "Reject"), mix: mix(.35),
  },
  metabolism: {
    sensitivity: unit(.58, "Sense"), smoothingMs: smoothing(80), output: unit(.62, "Output"), mix: mix(.4),
  },
  incubator: {
    generation: unit(.5, "Generation"), mutation: unit(.38, "Mutation"),
    timeScale: unit(.55, "Time"), ...grain, mix: mix(.48),
  },
  cosmo_matter_modulator: {
    density: unit(.5, "Density"), spread: unit(.45, "Spread"), rateHz: [12, 1, 80, .1, "Rate Hz"],
    smoothingMs: smoothing(180), ...grain, mix: mix(.42),
  },
};

export function microDefaults(type) {
  return Object.fromEntries(Object.entries(MICRO_SPECS[type]).map(([key, spec]) => [key, spec[0]]));
}

// This factory is self-contained so the AudioWorklet can run under the
// dashboard's blob URL without network imports or dynamic code evaluation.
export function createMicroDSP(rate, specs = MICRO_SPECS) {
  const { abs, ceil, cos, exp, floor, max, min, round, sin, sqrt, PI } = Math;
  const tau = 2 * PI;
  const clamp = (value, lo = 0, hi = 1) => max(lo, min(hi, value));
  const windows = { hann: new Float32Array(2049), gaussian: new Float32Array(2049), triangular: new Float32Array(2049) };
  for (let i = 0; i <= 2048; i++) {
    const x = i / 2048;
    windows.hann[i] = .5 - .5 * cos(tau * x);
    windows.gaussian[i] = (exp(-.5 * ((x - .5) / .18) ** 2) - .02110965645) / .97889034355;
    windows.triangular[i] = 1 - abs(2 * x - 1);
  }
  windows.gaussian[0] = windows.gaussian[2048] = 0;

  // One immutable FFT plan per size per audio context. All working buffers
  // belong to individual instances and stay off the allocation path.
  const plans = new Map();
  function plan(n) {
    if (plans.has(n)) return plans.get(n);
    const reverse = new Uint16Array(n), window = new Float32Array(n);
    const cosine = new Float64Array(n / 2), sine = new Float64Array(n / 2);
    for (let i = 0; i < n; ++i) {
      reverse[i] = (reverse[i >> 1] >> 1) | ((i & 1) * n / 2);
      window[i] = sin(PI * i / n);
      if (i < n / 2) {
        cosine[i] = cos(tau * i / n);
        sine[i] = sin(tau * i / n);
      }
    }
    function transform(re, im, inverse = false) {
      for (let i = 0; i < n; ++i) {
        const j = reverse[i];
        if (j <= i) continue;
        const a = re[j], b = im[j];
        re[j] = re[i]; im[j] = im[i];
        re[i] = a; im[i] = b;
      }
      for (let half = 1; half < n; half *= 2) {
        const stride = n / (2 * half);
        for (let start = 0; start < n; start += 2 * half) {
          for (let i = start, k = 0; i < start + half; ++i, k += stride) {
            const j = i + half, wr = cosine[k], wi = inverse ? sine[k] : -sine[k];
            const a = re[j] * wr - im[j] * wi, b = re[j] * wi + im[j] * wr;
            re[j] = re[i] - a; im[j] = im[i] - b;
            re[i] += a; im[i] += b;
          }
        }
      }
    }
    const fft = { transform, window };
    plans.set(n, fft);
    return fft;
  }
  const resolution = rate <= 24000 ? 256 : rate <= 56000 ? 512 : 1024;

  // Four-way sqrt-Hann overlap-add. Read the input history and accumulate
  // independently into the next N output slots. Latency is exactly N frames.
  class SpectralBank {
    constructor(rate, type) {
      this.n = resolution * 2;
      this.fft = plan(this.n);
      this.cursor = this.frames = 0;
      this.tissue = type === "spectral_tissue";
      const n = this.n, bins = n / 2 + 1;
      this.channels = Array.from({length:2}, () => ({
        input: new Float32Array(n), output: new Float32Array(n),
        re: new Float64Array(n), im: new Float64Array(n),
        magnitude: new Float64Array(bins), prefix: new Float64Array(bins + 1),
        priorRe: new Float64Array(bins), priorIm: new Float64Array(bins),
        frozenRe: new Float64Array(bins), frozenIm: new Float64Array(bins),
        rotateRe: new Float64Array(bins), rotateIm: new Float64Array(bins),
        locked: false,
      }));
      this.band = new Uint8Array(bins);
      this.level = new Float64Array(12);
      this.energy = new Float64Array(12);
      for (let i = 0; i < bins; i++) {
        this.band[i] = clamp(floor(1.6 * Math.log2(1 + i * rate / n / 120)), 0, 11);
      }
    }

    reset() {
      this.frames = this.cursor = 0;
      this.level.fill(0);
      for (const ch of this.channels) {
        ch.input.fill(0);
        ch.output.fill(0);
        ch.locked = false;
      }
    }

    process(left, right, outL, outR, p) {
      const l = this.channels[0], r = this.channels[1];
      let j = this.cursor;
      for (let i = 0; i < outL.length; ++i) {
        l.input[j] = left[i]; r.input[j] = right[i];
        outL[i] = l.output[j];
        if (outR && outR !== outL) outR[i] = r.output[j];
        l.output[j] = r.output[j] = 0;
        j = (j + 1) % this.n;
        if (!(j % (this.n / 4))) this.frame(j, p);
      }
      this.cursor = j;
    }

    frame(start, p) {
      const n = this.n, half = n / 2;
      this.frames++;
      this.energy.fill(0);
      for (let c = 0; c < 2; ++c) {
        const ch = this.channels[c], {re, im, prefix, magnitude} = ch;
        for (let i = 0; i < n; ++i) {
          re[i] = ch.input[(start + i) % n] * this.fft.window[i];
          im[i] = 0;
        }
        this.fft.transform(re, im);
        for (let k = 0; k <= half; ++k) {
          const power = re[k] * re[k] + im[k] * im[k];
          magnitude[k] = sqrt(power);
          prefix[k + 1] = prefix[k] + power;
          this.energy[this.band[k]] += power;
        }
      }
      for (let band = 0; band < 12; ++band) {
        const energy = this.energy[band] / (n*n);
        this.level[band] += (energy > this.level[band] ? .34 : .035) * (energy - this.level[band]);
      }
      for (let c = 0; c < 2; ++c) {
        const ch = this.channels[c], {re, im, magnitude, prefix} = ch;
        if (this.tissue) this.texture(ch, p);
        else {
          for (let k = 0; k <= half; ++k) {
            const band = this.band[k];
            const above = clamp((band / 11 - p.cutoff) * 5 + .5);
            const relative = sqrt(this.level[band] / (1e-8 + prefix[half + 1] / (n*n) * .12));
            const pass = p.permeability + (1 - p.permeability) * clamp(relative) * (1 - above);
            const gate = clamp(magnitude[k] / (1e-6 + p.reject * n * sqrt(this.level[band]) * .38));
            const gain = pass * (1 - p.reject * (1 - gate));
            re[k] *= gain; im[k] *= gain;
          }
        }
        im[0] = im[half] = 0;
        for (let k = 1; k < half; ++k) {
          re[n-k] = re[k]; im[n-k] = -im[k];
        }
        this.fft.transform(re, im, true);
        for (let i = 0; i < n; ++i) {
          ch.output[(start + i) % n] += re[i] * this.fft.window[i] * (.5 / n);
        }
      }
    }

    texture(ch, p) {
      const {re, im, magnitude, prefix, priorRe, priorIm, rotateRe, rotateIm, frozenRe, frozenIm} = ch;
      const half = this.n / 2;
      if (!p.freeze) ch.locked = false;
      const capture = !ch.locked && p.freeze > 0 && this.frames >= 4 && prefix[half+1] > 1e-10;
      for (let k = 0; k <= half; ++k) {
        const a = re[k], b = im[k];
        if (capture) {
          // Phase advance between the two analysis frames. Normalizing the
          // complex product avoids atan2, unwrapping and per-hop trig calls.
          const x = a * priorRe[k] + b * priorIm[k], y = b * priorRe[k] - a * priorIm[k];
          const length = sqrt(x*x + y*y);
          rotateRe[k] = length > 1e-16 ? x / length : 1;
          rotateIm[k] = length > 1e-16 ? y / length : 0;
          frozenRe[k] = a; frozenIm[k] = b;
        } else if (ch.locked) {
          const x = frozenRe[k], y = frozenIm[k];
          frozenRe[k] = x * rotateRe[k] - y * rotateIm[k];
          frozenIm[k] = y * rotateRe[k] + x * rotateIm[k];
        }
        priorRe[k] = a; priorIm[k] = b;
        if (ch.locked || capture) {
          re[k] += p.freeze * (frozenRe[k] - a);
          im[k] += p.freeze * (frozenIm[k] - b);
          magnitude[k] = sqrt(re[k]*re[k] + im[k]*im[k]);
          prefix[k + 1] = prefix[k] + magnitude[k] * magnitude[k];
        }
      }
      if (capture) ch.locked = true;
      const radius = 1 + round(p.smear * 15);
      for (let k = 0; k <= half; ++k) {
        const lo = max(0, k - radius), hi = min(half + 1, k + radius + 1);
        const spread = sqrt(max(0, prefix[hi] - prefix[lo]) / (hi - lo));
        const strength = magnitude[k] + p.smear * (spread - magnitude[k]);
        const mask = 1 - p.mask * clamp(1 - magnitude[k] / max(1e-10, spread * 2));
        const gain = mask * strength / max(1e-12, magnitude[k]);
        re[k] *= gain; im[k] *= gain;
      }
    }
  }

  // Bounded, online corpus shared by four instruments. Frames use the
  // stronger channel so a stereo difference signal cannot disappear.
  class Corpus {
    constructor(rate, type) {
      this.n = resolution;
      this.hop = this.n / 4;
      this.fft = plan(this.n);
      this.re = new Float64Array(this.n);
      this.im = new Float64Array(this.n);
      this.previous = new Float64Array(this.n / 2);
      this.frames = Array.from({length:512}, () => ({}));
      this.centers = Array.from({length:12}, () => ({color:0, rms:0, flux:0}));
      this.reset();
      this.isCell = type === "cell_splitter";
      this.isColony = type === "colony";
      this.isScope = type === "microscope";
    }

    reset() {
      this.count = this.family = this.families = this.clusters = 0;
      this.floor = this.lastRms = this.hz = this.flux = this.selected = this.selectedFlux = 0;
      this.lastHit = -Infinity;
      this.previous.fill(0);
    }

    analyze(engine, priming) {
      const written = engine.written;
      if (written % this.hop || written < this.hop) return;
      const {n, re, im} = this, size = engine.capacity, p = engine.params;
      let energyL = 0, energyR = 0;
      for (let i = written - this.hop; i < written; ++i) {
        const j = i % size, l = engine.left[j], r = engine.right[j];
        energyL += l * l; energyR += r * r;
      }
      const rms = sqrt(max(energyL, energyR) / this.hop);
      const data = energyL >= energyR ? engine.left : engine.right;
      for (let i = 0; i < n; ++i) {
        const at = written - n + i;
        const w = this.fft.window[i];
        re[i] = at < 0 ? 0 : data[at % size] * w * w;
        im[i] = 0;
      }
      this.fft.transform(re, im);
      let flux = 0, weight = 0, centroid = 0, strongest = 0, bin = 0;
      for (let i = 1; i < n / 2; ++i) {
        const v = sqrt(re[i]*re[i] + im[i]*im[i]);
        flux += max(0, v - this.previous[i]);
        this.previous[i] = v;
        weight += v;
        centroid += v * i;
        if (v > strongest) { strongest = v; bin = i; }
      }
      const rise = max(0, rms - this.lastRms) / max(.001, rms);
      this.flux = clamp(.65 * flux / max(.001, weight) + .35 * rise);
      this.lastRms = rms;
      let partial = bin;
      if (bin > 1 && bin + 1 < n / 2) {
        const a = this.previous[bin-1], b = this.previous[bin+1];
        partial += .5 * (b - a) / max(1e-10, 2 * strongest - a - b);
      }
      const f = this.frames[this.count++ % this.frames.length];
      f.hz = partial * rate / n;
      f.color = sqrt(clamp(centroid / max(.001, weight) / (n / 2)));
      f.flux = this.flux;
      f.rms = clamp(rms * 3);
      f.tonal = strongest / max(.001, weight);
      f.start = max(0, written - n / 2);
      if (this.isCell && !priming && rms > 1e-5 &&
          this.flux > .025 + .68 * p.threshold + this.floor * 1.25 &&
          written - this.lastHit >= p.minCellMs * rate / 1000) {
        this.lastHit = written;
        // Keep a hop of lookback for the attack. End the previous cell on
        // this boundary so a new onset is never replayed by two voices.
        while (engine.grains.length) engine.freeGrains.push(engine.grains.pop());
        engine.frequency = 1000 / p.minCellMs;
        engine.spawn(written - this.hop, p.preserveTransients);
      }
      this.floor += .055 * (this.flux - this.floor);
      if (this.isColony) {
        if (this.families !== p.families) {
          this.clusters = this.family = 0;
          this.families = p.families;
          const first = max(0, this.count - this.frames.length);
          for (let i = first; i < this.count; i++) this.assign(this.frames[i % this.frames.length]);
        } else this.assign(f);
      }
    }

    assign(f) {
      let best = 0, distance = Infinity;
      for (let i = 0; i < this.clusters; ++i) {
        const c = this.centers[i];
        const d = (c.color - f.color) ** 2 + (c.rms - f.rms) ** 2 + (c.flux - f.flux) ** 2;
        if (d < distance) { best = i; distance = d; }
      }
      let learn = .065;
      if (distance > .003 && this.clusters < this.families) {
        best = this.clusters++;
        learn = 1;
      }
      const c = this.centers[best];
      c.color += learn * (f.color - c.color);
      c.rms += learn * (f.rms - c.rms);
      c.flux += learn * (f.flux - c.flux);
      f.family = best;
    }

    select(engine) {
      const p = engine.params;
      if (this.isColony && engine.random() < p.drift) {
        this.family = (this.family + 1) % max(1, this.clusters);
      }
      let score = -Infinity, best = -1;
      const count = min(this.count, this.frames.length);
      // Changing the start of a strided scan avoids fixed-grid bias while
      // capping work even on a long recording.
      const stride = max(1, ceil(count / 128));
      const from = floor(engine.random() * stride);
      for (let i = from; i < count; i += stride) {
        const f = this.frames[i];
        if (f.start < engine.written - engine.capacity || f.rms < 1e-6) continue;
        let value;
        if (this.isColony) {
          value = (f.family === this.family ? p.affinity : 0) + engine.random() * (1 - p.affinity);
        } else if (this.isScope) {
          value = p.transientFocus * f.flux + p.partialFocus * f.tonal +
            (1 - p.transientFocus) * f.rms * .32 - (engine.written - f.start) / rate * p.zoom;
        } else {
          value = -abs(f.color - p.selection) + f.flux * p.transientBias + engine.random() * .075;
        }
        if (value > score) {
          score = value;
          best = f.start;
          this.hz = f.hz;
          this.selectedFlux = f.flux;
        }
      }
      this.selected = best;
      return best;
    }

    inspect(engine) {
      const width = min(engine.written, round(rate * .016 * 100 ** (1 - engine.params.zoom)));
      const bins = new Float32Array(48);
      const first = clamp(this.selected - floor(width / 2), max(0, engine.written - engine.capacity), engine.written - width);
      for (let i = 0; i < width; i += max(1, floor(width / 1024))) {
        const j = (first + i) % engine.capacity, k = floor(i * bins.length / width);
        bins[k] = max(bins[k], abs(engine.left[j]), abs(engine.right[j]));
      }
      return { bins, spanMs: width * 1000 / rate, hz: this.selected < 0 ? 0 : this.hz,
        flux: this.selected < 0 ? 0 : this.selectedFlux, selected: this.selected };
    }
  }

  return class MicroDSP {
    constructor(options = {}) {
      this.type = Object.hasOwn(specs, options.type) ? options.type : "granular";
      this.params = {};
      this.grains = [];
      this.freeGrains = Array.from({length:48}, () => ({}));
      this.flock = new Float64Array(8);
      this.velocity = new Float64Array(8);
      this.population = new Float64Array(8 * 3);
      this.isSpectral = this.type === "spectral_tissue" || this.type === "membrane";
      this.corpusMode = ["grain_culture", "cell_splitter", "colony", "microscope"].includes(this.type);
      this.capacity = this.isSpectral || this.type === "metabolism" ? 0 : round(3 * rate);
      this.left = new Float32Array(this.capacity);
      this.right = new Float32Array(this.capacity);
      if (this.corpusMode) this.corpus = new Corpus(rate, this.type);
      if (this.isSpectral) this.bank = new SpectralBank(rate, this.type);
      this.fastAttack = 1 - exp(-1 / (.002 * rate));
      this.fastDecay = 1 - exp(-1 / (.024 * rate));
      this.slowDecay = 1 - exp(-1 / (.09 * rate));
      this.reset(options);
    }

    reset(options) {
      // Stale ring samples are unreachable once written returns to zero.
      while (this.grains.length) this.freeGrains.push(this.grains.pop());
      this.bank?.reset();
      this.corpus?.reset();
      this.seed = undefined;
      this.written = this.clock = this.next = this.emitted = this.dropped = this.highWater = 0;
      this.generation = this.evolutionAt = 0;
      this.onsetPeak = this.level = this.onset = this.integrated = this.follow = this.slow = 0;
      this.observation = null;
      this.observationAt = -Infinity;
      this.frameUntil = this.controlAt = this.control = this.target = 0;
      this.setParams(options);
    }

    setParams(next) {
      const p = this.params, before = p.seed;
      const spec = specs[this.type];
      for (const key in spec) {
        const [fallback, lo, hi, step] = spec[key];
        const value = next[key] ?? p[key] ?? fallback;
        if (Array.isArray(lo)) p[key] = lo.includes(value) ? value : fallback;
        else if (lo === null) p[key] = typeof value === "boolean" ? value : fallback;
        else {
          const finite = Number.isFinite(value) ? value : fallback;
          p[key] = clamp(step === 1 ? round(finite) : finite, lo, hi);
        }
      }
      if (before !== p.seed || this.seed === undefined) {
        this.seed = p.seed ?? 42;
        this.generation = 0;
        this.evolutionAt = this.clock;
        this.velocity.fill(0);
        for (let i = 0; i < 8; i++) this.flock[i] = this.random() * 2 - 1;
        for (let i = 0; i < this.population.length; i++) this.population[i] = this.random();
      }
      this.slew = 1 - exp(-1 / max(1, (p.smoothingMs || 0) * rate / 1000));
      if (this.type === "cosmo_matter_modulator" && "observation" in next) {
        const obs = next.observation;
        if (obs == null) {
          this.observation = null;
          this.target = 0;
        } else if (Number.isFinite(obs.value) && Number.isFinite(obs.timestamp) &&
                 (obs.modulatorId !== this.observationSource || obs.timestamp >= this.observationAt) &&
                 Number.isFinite(obs.remainingMs)) {
          this.observationSource = obs.modulatorId;
          this.observation = clamp(obs.value);
          this.observationAt = obs.timestamp;
          this.frameUntil = obs.mode === "fixture" ? Infinity : this.clock + round(max(0,obs.remainingMs) * rate / 1000);
        }
      }
    }

    random() {
      this.seed = (Math.imul(this.seed, 1664525) + 1013904223) >>> 0;
      return this.seed / 4294967296;
    }

    // Write one frame before reading any voices for that frame. No read can
    // see the future of the current quantum, regardless of the host's block size.
    write(l, r) {
      const index = this.written % this.capacity;
      this.left[index] = l;
      this.right[index] = r;
      ++this.written;
    }

    prime(channels) {
      // Circular preroll supplies real samples even for the first sparse grain.
      // It does not advance the event clock or consume random numbers.
      if (!this.capacity || this.corpus?.isCell) return 0;
      const left = channels[0], right = channels[1] || left;
      const count = min(this.capacity, left.length);
      for (let i = left.length - count; i < left.length; i++) {
        this.write(left[i], right[i]);
        if (this.corpus) this.corpus.analyze(this, true);
      }
      return count;
    }

    flockPosition(p) {
      const k = this.emitted & 7;
      const x = this.flock[k];
      let push = 0;
      for (let j = 0; j < 8; ++j) {
        if (k === j) continue;
        const distance = x - this.flock[j];
        push += distance / (.03 + distance * distance);
      }
      const center = sin(this.clock * 2.7 / rate) * .72;
      const v = this.velocity[k] * .68 + p.attraction * (center - x) * .33 +
        p.repulsion * push * .018 + (this.random() - .5) * p.jitter * .28;
      this.velocity[k] = abs(x + v) > 1 ? -v * .6 : v;
      return this.flock[k] = clamp(x + v, -1, 1);
    }

    metabolize(l, r) {
      const x = max(abs(l), abs(r)), p = this.params;
      this.follow += (x - this.follow) * (x > this.follow ? this.fastAttack : this.fastDecay);
      this.slow += (this.follow - this.slow) * this.slowDecay;
      this.onset = clamp((this.follow - this.slow) * (2 + 12 * p.sensitivity));
      this.onsetPeak = max(this.onsetPeak, this.onset);
      const drive = this.follow * (.5 + 5 * p.sensitivity) + this.onset * .35;
      this.integrated += (clamp(drive) - this.integrated) * this.slew;
      this.level = p.output * this.integrated;
    }

    evolve() {
      const p = this.params, population = this.population;
      // Select two parents by distance to the target gene. Replace the
      // oldest member, crossing over duration, source position and pitch.
      let a = 0, b = 3, first = Infinity, second = Infinity;
      for (let i = 0; i < population.length; i += 3) {
        const score = abs(population[i] - p.generation) + .12 * this.random();
        if (score < first) {
          b = a; second = first;
          a = i; first = score;
        } else if (score < second) { b = i; second = score; }
      }
      const child = (++this.generation % 8) * 3;
      for (let j = 0; j < 3; ++j) {
        const inherited = population[(this.random() < .5 ? a : b) + j];
        population[child + j] = clamp(inherited + (this.random() - .5) * p.mutation);
      }
      this.evolutionAt += rate * (.06 + 1.94 * (1 - p.timeScale) ** 2);
    }

    modulate() {
      if (this.clock >= this.frameUntil) {
        this.observation = null;
        this.target = 0;
      }
      if (this.clock >= this.controlAt) {
        this.target = this.observation == null ? 0 : this.observation - .5;
        this.controlAt += rate / this.params.rateHz;
      }
      this.control += (this.target - this.control) * this.slew;
    }

    describe() {
      const status = { clock: this.clock, emitted: this.emitted, active: this.grains.length,
        highWater: this.highWater, dropped: this.dropped };
      if (this.corpus) {
        status.entries = min(this.corpus.count, this.corpus.frames.length);
        status.family = this.corpus.family;
        status.clusters = this.corpus.clusters;
        if (this.corpus.isScope) status.scope = this.corpus.inspect(this);
      }
      if (this.type === "metabolism") {
        status.envelope = this.level;
        status.onset = this.onsetPeak;
        this.onsetPeak = 0;
      }
      if (this.type === "incubator") status.generation = this.generation;
      if (this.type === "cosmo_matter_modulator") {
        status.observation = this.observation;
        status.control = this.control;
      }
      if (this.bank) status.latency = this.bank.n;
      if (this.corpus?.isCell) status.latency = this.corpus.hop - 1;
      return status;
    }

    spawn(forcedPosition = -1, attack = false) {
      const p = this.params, type = this.type;
      if (this.grains.length >= (p.voices ?? 48)) { this.dropped++; return; }
      let ms = p.sizeMs ?? p.grainSizeMs ?? p.durationMs ?? 70;
      let delay = (p.position ?? .12) * 1.8 + (this.random() - .5) * (p.jitter ?? .35) * .6;
      let semitones = (this.random() * 2 - 1) * (p.scatter ?? .18) * 7;
      let pan = (this.random() * 2 - 1) * (p.spray ?? .35);
      let motion = 0, carrier = 0;
      let window = p.envelope ?? "hann";
      if (type === "particle_engine") {
        motion = (this.random() * 2 - 1) * p.trajectory;
      } else if (type === "swarm") {
        const x = this.flockPosition(p);
        ms = 54 + 60 * abs(x);
        delay = .18 + x * .12 + this.random() * p.jitter * .11;
        semitones = 4 * x + p.jitter * (this.random() - .5);
        pan = x * p.spread;
        motion = this.velocity[this.emitted & 7] * p.spread;
      } else if (type === "quanta") {
        window = "gaussian";
        carrier = min(rate * .46, p.carrierHz * 2 ** ((this.random() * 2 - 1) * p.frequencyScatter * 2));
        delay = .04;
        semitones = pan = 0;
      } else if (this.corpus) {
        if (type === "cell_splitter") {
          ms = p.minCellMs;
          semitones = pan = 0;
        } else {
          forcedPosition = this.corpus.select(this);
          if (type === "microscope") {
            ms = 160 - 146 * p.zoom;
            semitones = pan = 0;
          }
          if (type === "colony") {
            ms = 84 + 28 * sin(this.corpus.family * 2.4);
            pan = .7 * cos(this.corpus.family * 2.4);
            semitones = this.corpus.family % 5 - 2;
          }
        }
      } else if (type === "incubator") {
        const k = this.generation * 3 % this.population.length;
        ms = 20 + this.population[k] * 180;
        delay = this.population[k + 1] * .6;
        semitones = (this.population[k + 2] - .5) * 12;
        pan = 2 * this.population[k + 1] - 1;
      } else if (type === "cosmo_matter_modulator") {
        delay = .05 + .38 * this.control;
        pan = (this.random() * 2 - 1) * p.spread;
        semitones = 10 * this.control;
        ms = 35 + 90 * p.density;
      }
      const total = max(4, round(ms * rate / 1000));
      // During a live cold start, limit upward transposition to the history
      // actually present instead of losing the first low-rate emission.
      // Bound travel before division. Reconstructing a limited distance
      // from the rounded step can turn 367 frames into 367.0000000000007
      // and incorrectly reject a readable grain at the next ceil().
      const travel = min((2 ** (semitones / 12) - 1) * (total - 1), this.written - 2);
      const step = 1 + travel / (total - 1);
      // At age i the write cursor advances by i, the reader by i*step.
      // Reserve both interpolation taps through the LAST frame, including
      // wraparound of slow grains. Delay is measured from the exclusive cursor.
      const newest = 2 + ceil(max(0, travel));
      const oldest = min(this.written, this.capacity - ceil(max(0, -travel)));
      if (oldest < newest) return;
      const chosen = forcedPosition >= 0 ? this.written - forcedPosition : round(delay * rate);
      const offset = clamp(chosen, newest, oldest);
      const grain = this.freeGrains.pop();
      grain.start = this.written - offset;
      grain.step = step;
      grain.index = 0;
      grain.total = total;
      grain.window = windows[window];
      grain.attack = attack;
      grain.pan = pan;
      grain.motion = motion;
      grain.ampL = sqrt(1 - pan);
      grain.ampR = sqrt(1 + pan);
      grain.carrier = tau * carrier / rate;
      const overlap = max(1, this.frequency * total / rate * .375);
      grain.gain = (1 - (p.amplitude || 0) * this.random()) / sqrt(overlap);
      this.grains.push(grain);
      this.emitted++;
      this.highWater = max(this.highWater, this.grains.length);
    }

    schedule() {
      const p = this.params;
      let hz = 4 + (p.density ?? .5) * 116;
      if (this.type === "quanta") hz = p.rateHz;
      else if (this.type === "microscope") hz = 12 + p.zoom * 38;
      else if (this.type === "colony") hz = 24 + 36 * p.drift;
      else if (this.type === "incubator") hz = 9 + 70 * p.generation;
      else if (this.type === "cosmo_matter_modulator") hz = p.rateHz * (.5 + p.density);
      const jitter = this.type === "particle_engine" ? p.jitter * (this.random() * 1.6 - .8) : 0;
      this.frequency = hz;
      this.spawn();
      // An unprimed live start needs two interpolation taps. Anchor
      // the entire schedule to its first playable frame, including wrap.
      if (this.next === 0) this.next = this.clock;
      this.next += rate / hz * (1 + jitter);
    }

    process(left, right, outL, outR) {
      const p = this.params;
      if (this.bank) {
        this.clock += outL.length;
        return this.bank.process(left, right, outL, outR, p);
      }
      const size = this.capacity;
      const mono = !outR || outR === outL;
      for (let i = 0; i < outL.length; ++i) {
        const l = left[i], r = right[i];
        if (this.type === "metabolism") {
          this.metabolize(l, r);
          outL[i] = l * this.level;
          if (!mono) outR[i] = r * this.level;
          this.clock++;
          continue;
        }
        this.write(l, r);
        if (this.corpus) this.corpus.analyze(this, false);
        if (this.type === "incubator" && this.clock >= this.evolutionAt) this.evolve();
        if (this.type === "cosmo_matter_modulator") this.modulate();
        if (this.clock + 1e-7 >= this.next && this.type !== "cell_splitter") {
          if (this.written >= 2) this.schedule();
        }
        let sumL = 0, sumR = 0;
        for (let k = this.grains.length - 1; k >= 0; --k) {
          const g = this.grains[k], age = g.index++;
          const read = g.start + g.step * age, base = floor(read), frac = read - base;
          const j = base % size, j1 = j + 1 === size ? 0 : j + 1;
          const x = age / (g.total - 1);
          let gain = g.gain * (g.attack ? 1 - x * x : g.window[round(x * 2048)]);
          if (g.carrier) gain *= cos(g.carrier * age);
          let ampL = g.ampL, ampR = g.ampR;
          if (g.motion) {
            const pan = clamp(g.pan + g.motion * (2 * x - 1), -1, 1);
            ampL = sqrt(1 - pan);
            ampR = sqrt(1 + pan);
          }
          sumL += (this.left[j] + frac * (this.left[j1] - this.left[j])) * gain * ampL;
          if (!mono) sumR += (this.right[j] + frac * (this.right[j1] - this.right[j])) * gain * ampR;
          if (g.index === g.total) {
            const last = this.grains.pop();
            if (last !== g) this.grains[k] = last;
            this.freeGrains.push(g);
          }
        }
        outL[i] = sumL;
        if (!mono) outR[i] = sumR;
        this.clock++;
      }
    }
  };
}

// A neutral spectral patch uses the direct path to avoid comb filtering
// from mixing the original with a delayed copy of the same signal.
export function microMix(type, params) {
  if (type === "spectral_tissue" && params.smear === 0 && params.mask === 0 && params.freeze === 0) return 0;
  if (type === "membrane" && params.permeability === 1 && params.reject === 0) return 0;
  return params.mix;
}

// Offline bounces use the live kernel. Prime with a circular prefix, then
// flush the STFT delay. Ring voices are cut at the exact source duration.
export function renderMicro(channels, rate, options) {
  const frames = channels[0]?.length;
  if (!frames || channels.length > 2 || channels.some(c => c.length !== frames) ||
      !Number.isFinite(rate) || rate < 8000 || rate > 192000 || !Object.hasOwn(MICRO_SPECS, options.type)) {
    throw new Error("Expected a bounded mono or stereo Micro source");
  }
  const Kernel = createMicroDSP(rate);
  const engine = new Kernel(options);
  const preroll = engine.prime(channels);
  const latency = engine.bank?.n ?? (engine.corpus?.isCell ? engine.corpus.hop - 1 : 0);
  const output = channels.map(() => new Float32Array(frames));
  const zeros = new Float32Array(128), l = new Float32Array(128), r = new Float32Array(128);
  const mix = microMix(options.type, engine.params);
  const wet = Math.sin(mix * Math.PI / 2), dry = mix === 1 ? 0 : Math.cos(mix * Math.PI / 2);
  let peak = 0, sourcePeak = 0;
  for (let start = 0; start < frames + latency;) {
    const end = Math.min(start + 128, start < frames ? frames : frames + latency);
    const input = start < frames ? channels[0].subarray(start, end) : zeros;
    const second = start < frames && channels[1] ? channels[1].subarray(start, end) : input;
    engine.process(input, second, l.subarray(0, end - start), channels[1] && r.subarray(0, end - start));
    for (let c = 0; c < channels.length; ++c) {
      const processed = c ? r : l;
      for (let i = start; i < end; i++) {
        const frame = i - latency;
        if (frame < 0) continue;
        const original = channels[c][frame];
        sourcePeak = Math.max(sourcePeak, Math.abs(original));
        const value = dry * original + wet * processed[i-start];
        if (!Number.isFinite(value)) throw new Error("Non-finite Micro output");
        output[c][frame] = value;
        peak = Math.max(peak, Math.abs(value));
      }
    }
    start = end;
  }
  if (!peak && sourcePeak > 0) throw new Error("No audible events in this render. Increase the rate or lower the threshold.");
  return { output, receipt: { type: engine.type, version: 2, params: engine.params, frames, rate, preroll,
    tail: "trimmed to source", sourcePeak, peak, ...engine.describe() } };
}
