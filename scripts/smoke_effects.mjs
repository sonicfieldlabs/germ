// Execute the shipped DSP with no speakers, file input, worker or browser.
import vm from "node:vm";
import assert from "node:assert/strict";
import { WORKLET_SOURCE } from "../dashboard/static/audio_engine.js";
import { saturationCurve, strongestAttack } from "../dashboard/static/effects.js";

const hit = new Float32Array(48000);
const buffer = { sampleRate: 48000, length: hit.length, numberOfChannels: 2, getChannelData: c => c ? hit : hit.map(x => -x) };
assert.equal(strongestAttack(buffer, 0, 1), null);
hit[34000] = 1;
assert.ok(Math.abs(strongestAttack(buffer, 0.25, 1) - 34000 / 48000) < 0.006);
assert.equal(strongestAttack(buffer, 0.25, 0.5), null);

const curve = saturationCurve();
assert.equal(curve[1024], 0);
for (let i = 0; i < 1024; ++i) assert.equal(curve[i], -curve[2048 - i]);

function worklets(sampleRate) {
  const processors = {};
  vm.runInNewContext(WORKLET_SOURCE, {
    AudioWorkletProcessor: class { port = {}; }, sampleRate, Math, Number, Float32Array,
    registerProcessor: (key, value) => { processors[key] = value; },
  });
  return processors;
}

function render(processor, signal) {
  const right = signal.map(x => -x * 0.5);
  const out = new Float32Array(signal.length), second = new Float32Array(signal.length);
  for (let i = 0; i < out.length; i += 128) {
    const block = channel => channel.subarray(i, i + 128);
    assert.ok(processor.process([[block(signal), block(right)]], [[block(out), block(second)]]));
  }
  assert.ok(out.every(Number.isFinite));
  assert.ok(out.every((v, i) => Math.abs(v * 0.5 + second[i]) < 1e-6));
  processor.port.onmessage({ data: { dispose: true } });
  assert.equal(processor.process([], []), false);
  return out;
}

for (const rate of [44100, 48000, 96000]) {
  const Pitch = worklets(rate)["germ-pitch"];
  function shift(hz, semitones, quality = "fine") {
    const processor = new Pitch();
    processor.port.onmessage({ data: { semitones, quality } });
    const signal = Float32Array.from({ length: rate }, (_, i) => 0.25 * Math.sin(i * 2 * Math.PI * hz / rate));
    const out = render(processor, signal);
    if (!semitones) assert.deepEqual(out, signal);
    const crossings = out.reduce((n, x, i) => n + (i > rate / 2 && x > 0 && out[i - 1] <= 0), 0);
    assert.ok(Math.abs(crossings * 2 - hz * 2 ** (semitones / 12)) <= 3, JSON.stringify({ rate, hz, semitones, crossings }));
    return out;
  }
  shift(440, 0);
  shift(440, 12);
  shift(880, -12);
  shift(220, 12);
  shift(333, 7);
  assert.notDeepEqual(shift(440, 5), shift(440, 5, "fast"));
}

const Gate = worklets(48000)["germ-gate"];
const steps = new Float32Array(48000).fill(0.01);
steps.fill(0.5, 4800, 9600);
steps.fill(0.07, 9600, 19200);
const gate = params => render(new Gate({ processorOptions: { threshold: 0.2, ...params } }), steps);
const base = gate({});
assert.deepEqual(gate({ threshold: 0 }), steps);
assert.deepEqual(gate({ rangeDb: 0 }), steps);
assert.ok(base[2400] < 0.00002 && base[9000] > 0.49);
for (const [key, value] of Object.entries({
  threshold: 0.8, rangeDb: 12, hold: 0.3, attack: 0.08, release: 0.02, hysteresis: 0,
})) {
  const changed = gate({ [key]: value });
  assert.ok(changed.some((v, i) => Math.abs(v - base[i]) > 0.001), key);
}
console.log("Pitch, gate and saturation signal checks passed");
