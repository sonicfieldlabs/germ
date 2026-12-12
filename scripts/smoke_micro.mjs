// Exercise the shipped processors and offline renderer on generated PCM only.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import vm from "node:vm";
import { WORKLET_SOURCE } from "../dashboard/static/audio_engine.js";
import { MICRO_SPECS, createMicroDSP, microDefaults, renderMicro } from "../dashboard/static/micro_dsp.js";
import { observationFor } from "../dashboard/static/micro.js";

const peak = x => x.reduce((m, v) => Math.max(m, Math.abs(v)), 0);
const difference = (a, b) => a.reduce((m, v, i) => Math.max(m, Math.abs(v - b[i])), 0);
const digest = x => createHash("sha256").update(x).digest("hex");
function fixture(rate, seconds = 2) {
  const data = new Float32Array(rate * seconds);
  let phase = 0;
  for (let i = 0; i < data.length; ++i) {
    const time = i / rate, t = time % .25;
    phase += 2 * Math.PI * [131, 380, 1208, 2930][Math.floor(time * 4) % 4] / rate;
    data[i] = .11 * Math.sin(phase) * (1 - 2*t) + .015 * Math.sin(phase * .634)
      + (t < .005 || (t > .041 && t < .045) ? .3 * Math.sin(i * 1.43) : 0);
  }
  return [data, data.map(x => -.75*x)];
}

const rate = 16000, channels = fixture(rate);
const Kernel = createMicroDSP(rate);
const hashes = new Set(), wetHashes = new Set();
const observation = { value: .87, timestamp: 125, remainingMs: 60000 };
let controls = 0;
for (const [type, specs] of Object.entries(MICRO_SPECS)) {
  const options = { type, ...microDefaults(type), observation };
  const run = overrides => renderMicro(channels, rate, { ...options, ...overrides });
  const first = run({});
  const hash = digest(first.output[0]);
  assert.ok(!hashes.has(hash), type + " shares another processor's output");
  hashes.add(hash);
  wetHashes.add(digest(run({mix:1}).output[0]));
  assert.equal(hash, digest(run({}).output[0]), type + " must repeat");
  assert.ok(first.receipt.peak > .0001 && first.receipt.peak < 4, type);
  for (const channel of first.output) assert.ok(channel.every(Number.isFinite));
  const dry = run({ mix: 0 });
  assert.deepEqual(dry.output, channels);
  const silent = renderMicro([new Float32Array(4096)], rate, options);
  assert.equal(silent.receipt.peak, 0);
  for (const [param, [initial, lo, hi]] of Object.entries(specs)) {
    const other = Array.isArray(lo) ? lo.find(x => x !== initial) :
      lo === null ? !initial : initial === lo ? hi : lo;
    const extra = param === "voices" ? {density:1, sizeMs:400, grainSizeMs:240, rateHz:80, durationMs:180} : {};
    const a = run(extra), b = run({...extra, [param]:other});
    if (param === "voices" && a.receipt.highWater <= other) {
      assert.ok(b.receipt.highWater <= other);
      continue;
    }
    const diff = difference(a.output[0], b.output[0]);
    assert.ok(diff > 1e-6, type + "." + param + " had no effect");
    controls++;
  }
  if (process.argv.includes("--details")) console.log(JSON.stringify({type,hash,peak:first.receipt.peak,
    emitted:first.receipt.emitted,highWater:first.receipt.highWater,dropped:first.receipt.dropped}));
}
assert.equal(hashes.size, 13);
assert.equal(wetHashes.size, 13, "wet signals must differ independently of dry gain");

function worklets(sampleRate) {
  const processors = {};
  vm.runInNewContext(WORKLET_SOURCE, { sampleRate, currentFrame: 0, AudioWorkletProcessor: class { port = {}; },
    registerProcessor(name, P) { processors[name] = P; } });
  return processors;
}
const processors = worklets(rate);
assert.ok(processors["germ-granular-v1"]);
for (const type of Object.keys(MICRO_SPECS)) {
  const options = { type, observation };
  const proc = new processors["germ-granular"]({processorOptions: options});
  const reference = new Kernel(options);
  const actual = channels.map(c => new Float32Array(c.length));
  const expected = channels.map(c => new Float32Array(c.length));
  reference.process(...channels, ...expected);
  for (let i = 0; i < channels[0].length;) {
    const count = [1,7,128,255,113][i % 5];
    const slice = c => c.subarray(i, i + count);
    proc.process([channels.map(slice)], [actual.map(slice)]);
    i += count;
  }
  assert.equal(difference(actual[0], expected[0]), 0, type + " left block dependence");
  assert.equal(difference(actual[1], expected[1]), 0, type + " right block dependence");
  // Restart on an intra-block frame. The previous pass left nonzero history.
  const start = () => proc.port.onmessage({data:{transport:"start",frame:32,params:options}});
  const stop = () => proc.port.onmessage({data:{transport:"stop"}});
  start();
  const prefixed = channels.map(c => { const x = new Float32Array(c.length + 32); x.set(c,32); return x; });
  const replay = prefixed.map(c => new Float32Array(c.length));
  proc.process([prefixed], [replay]);
  assert.equal(proc.kernel.clock, channels[0].length);
  for (const [i, c] of replay.entries()) {
    assert.equal(peak(c.subarray(0,32)), 0);
    assert.equal(difference(c.subarray(32), expected[i]), 0, type + " restart");
  }
  stop();
  const silence = new Float32Array(128);
  proc.process([[silence]], [[new Float32Array(128)]]);
  const after = new Float32Array(128);
  proc.process([[channels[0].subarray(0,128)]], [[after]]);
  assert.equal(peak(after), 0);
  assert.ok(proc.paused);
  start();
  stop();
  proc.process([[silence]], [[after]]);
  assert.equal(proc.kernel.clock, 0);
  proc.port.onmessage({data:{dispose:true}});
  assert.equal(proc.process([], []), false);
}

// Poison every unread slot. Check both ends of the readable history for
// every active grain at each frame through wraparound and extreme pitch.
const guarded = new Kernel({type:"granular", seed:0, density:1, scatter:1, jitter:1,
  sizeMs:400, position:1, voices:12});
guarded.left.fill(NaN); guarded.right.fill(NaN);
const one = Float32Array.of(.2), out = new Float32Array(1);
for (let i = 0; i < rate * 4; ++i) {
  guarded.process(one, one, out);
  assert.ok(Number.isFinite(out[0]));
  for (const g of guarded.grains) {
    const base = Math.floor(g.start + g.step * (g.index - 1));
    assert.ok(base >= Math.max(0, guarded.written - guarded.capacity));
    assert.ok(base + 1 < guarded.written);
  }
}
assert.equal(guarded.highWater, 12);
assert.ok(guarded.dropped > 0);
assert.equal(guarded.freeGrains.length + guarded.grains.length, 48);

for (const hz of [8000,44100,48000,96000]) {
  const DSP = createMicroDSP(hz);
  const tone = Float32Array.from({length:hz}, (_, i) => .25 * Math.sin(2*Math.PI*440*i/hz));
  // At 120 Hz and 400 ms the last slot is released just in time. The
  // live start must neither lose a transposed grain nor collide at slot 49.
  const full = new DSP({type:"granular",density:1,sizeMs:400,voices:48});
  full.process(tone,tone,new Float32Array(hz));
  assert.equal(full.emitted,120, "full-density live start at " + hz);
  assert.equal(full.highWater,48);
  assert.equal(full.dropped,0);
  const q = new DSP({type:"quanta", rateHz:18});
  q.prime([tone]);
  const events = [];
  const spawn = q.spawn.bind(q);
  q.spawn = () => { events.push(q.clock); spawn(); };
  q.process(tone,tone,new Float32Array(hz));
  assert.equal(q.emitted, 18);
  events.forEach((frame, i) => assert.equal(frame, Math.ceil(i*hz/18)));
  const wet = (type, params, signal=tone) => renderMicro([signal], hz, {type, mix:1, ...params}).output[0];
  assert.ok(difference(wet("spectral_tissue", {smear:0,freeze:0,mask:0}), tone) < 2e-6);
  assert.ok(difference(wet("membrane", {permeability:1,reject:0}), tone) < 2e-6);
  // Exercise the transform itself, independently of the neutral mix bypass.
  for (const params of [{type:"spectral_tissue",smear:0,freeze:0,mask:0},
                        {type:"membrane",permeability:1,reject:0}]) {
    const stft = new DSP(params);
    const padded = new Float32Array(hz + stft.bank.n);
    padded.set(tone);
    const raw = new Float32Array(padded.length);
    stft.process(padded,padded,raw);
    assert.ok(difference(raw.subarray(stft.bank.n),tone) < 2e-6, params.type + " overlap-add");
  }
  const impulses = new Float32Array(hz);
  impulses[0] = impulses[hz/2] = .5;
  const cells = wet("cell_splitter", {threshold:0,minCellMs:25,preserveTransients:true}, impulses);
  assert.equal(cells.filter(x => Math.abs(x) > .001).length, 2);
  assert.ok(cells[0] > .1 && cells[hz/2] > .1);
  const stopped = tone.slice();
  stopped.fill(0, hz/2);
  const freeze = wet("spectral_tissue", {smear:0,freeze:1,mask:0}, stopped);
  assert.ok(peak(freeze.slice(hz*.8)) > .08);
  const short = wet("granular", {sizeMs:30,density:0,scatter:0}, tone.slice(0,hz/10));
  assert.ok(peak(short) > .01);
  const scope = new DSP({type:"microscope"});
  scope.process(tone,tone,new Float32Array(hz));
  const detail = scope.describe().scope;
  assert.ok(Math.abs(detail.hz - 440) < hz / scope.corpus.n * .1);
  assert.equal(detail.bins.length,48);
}

// Fractional milliseconds from a processing request round only at the sample clock.
const fractional = new Kernel({type:"granular", sizeMs:30.5});
fractional.prime(channels);
fractional.process(one,one,out);
assert.equal(fractional.grains[0].total, 488);

const source = { id:"earth", config:{available:true, currentValue:0, generatedAt:new Date(60000).toISOString()} };
assert.equal(observationFor(source, 61000).value, 0);
assert.equal(observationFor(source, 120000), null);
assert.equal(observationFor(source, 50000), null);
assert.equal(observationFor({...source, config:{...source.config,confidence:"stale"}},61000), null);
const control = new Kernel({ type:"cosmo_matter_modulator", smoothingMs:0, observation:{...observation,remainingMs:200} });
const step = n => control.process(channels[0],channels[1],new Float32Array(n));
step(800);
assert.ok(control.control > .3);
control.setParams({observation:{...observation,timestamp:120,value:0}});
assert.equal(control.observation,.87);
step(9000);
assert.equal(control.observation,null);
assert.ok(Math.abs(control.control)<1e-6);
console.log(`Micro passed · ${hashes.size} unique renders · ${controls} isolated control differences · 4 sample rates`);
