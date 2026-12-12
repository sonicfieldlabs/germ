// Browser-independent checks of the shipped worklet, transport and worker.
import assert from "node:assert/strict";
import vm from "node:vm";
import { Worker } from "node:worker_threads";
import { once } from "node:events";
import { WORKLET_SOURCE, createVoicePool, setWetDry } from "../dashboard/static/audio_engine.js";
import { captureSession } from "../dashboard/static/capture.js";
import { nextFrame, bufferPlayer, compileRoutes, voiceRegistry } from "../dashboard/static/realtime.js";
import { createGermSynthEngine } from "../dashboard/static/wavetable_synth.js";

const sampleRate = 48000;
const processors = {};
vm.runInNewContext(WORKLET_SOURCE, {
  AudioWorkletProcessor: class { port = {}; }, sampleRate, Math, Number, Float32Array,
  registerProcessor: (key, value) => { processors[key] = value; },
});
const param = () => ({
  value: 0, cancelScheduledValues() {},
  setValueAtTime(value) { this.value = value; },
  linearRampToValueAtTime(value) { this.value = value; },
  setTargetAtTime(value, at) { this.value = value; this.at = at; },
});
const starts = [], stopped = new Set();
const node = () => ({
  gain: param(), pan: param(), playbackRate: param(), frequency: param(), Q: param(),
  addEventListener() {}, connect(to) { return to; }, disconnect() { this.disconnected = true; },
  start(...args) { starts.push(args); }, stop() { stopped.add(this); },
  setPeriodicWave(wave) { this.wave = wave; },
});
const context = {
  currentTime: 0.0023, sampleRate, destination: node(), createGain: node, createStereoPanner: node,
  createBufferSource: node, createOscillator: node, createBiquadFilter: node,
  createPeriodicWave(real, imag) { return { real, imag }; },
};
const dry = node(), wet = node();
wet.gain.value = 1;
setWetDry(context, dry, wet, 0, 0);
assert.equal(dry.gain.value, 1);
assert.equal(wet.gain.value, 0);
assert.equal(wet.gain.at, undefined, "initial bypass cannot ramp down from unity");
setWetDry(context, dry, wet, 0.5);
assert.equal(wet.gain.at, context.currentTime, "live changes still use smoothing");
const when = nextFrame(context, 0.05);
assert.equal(when * sampleRate, Math.round(when * sampleRate));
const region = { start: 1, end: 2, loop: false };
const players = Array.from({ length: 48 }, () => bufferPlayer(context, { duration: 4 }, () => region, assert.fail));
for (const player of players) player.play(when);
assert.ok(starts.every(([start, from, length]) => start === when && from === 1 && length === 1));
context.currentTime = when + 0.25;
const first = players[0];
assert.equal(first.currentTime, 1.25);
assert.equal(first.scheduledEnd, when + 1);
first.playbackRate = 2;
assert.equal(first.scheduledEnd, null);
context.currentTime += 0.1;
assert.ok(Math.abs(first.currentTime - 1.438003) < 0.00001);
region.loop = true;
first.updateRange();
assert.equal(starts.at(-1).length, 2, "loop has no duration cap");
context.currentTime += 0.5;
assert.ok(first.currentTime >= 1 && first.currentTime < 2);
first.currentTime = 1.4;
for (const player of players) player.pause();
assert.ok(players.every(player => player.paused));
const pool = createVoicePool(context, node(), { maxVoices: 4 });
const voices = [];
for (let i = 0; i < 64; ++i) {
  voices.push(pool.trigger({}, { gain: 0, when: i % 2 }));
  context.currentTime += 0.0001;
  assert.ok(pool.activeCount <= 4);
}
pool.stopAll(0);
assert.ok(voices.every(v => v.source.disconnected && stopped.has(v.source)));
const registry = voiceRegistry();
let calls = 0;
const forget = registry.own(first, assert.fail);
registry.own(first, () => ++calls);
forget();
registry.panic();
assert.equal(registry.epoch, 1);
assert.equal(calls, 1);
assert.equal(registry.size, 0);

const fx = { id: "echo", type: "fx" };
const route = { targetNodeId: fx.id, targetPath: "params.feedback" };
const mod = { type: "modulator", modulatorType: "macro", routes: [route, { ...route, enabled: false }, { ...route, targetPath: "offline" }] };
let lookups = 0;
const bindings = compileRoutes([fx, mod], () => {
  ++lookups;
  return [{ path: "params.feedback", modulationRate: "realtime" }, { path: "offline", modulationRate: "generation" }];
}, new Set(["macro"]));
assert.equal(lookups, 1);
assert.equal(bindings.get(fx).size, 1);
assert.deepEqual(bindings.get(fx).get("params.feedback").map(entry => entry.route), [route]);

const synth = createGermSynthEngine({ getContext: () => context });
await synth.loadWavetable({ frame_size: 8, frame_count: 2 }, Float32Array.from([0,1,0,-1,0,1,0,-1,0,1,1,1,0,-1,-1,-1]));
await synth.holdNote({ note: "A4" });
const v = synth.voice;
const wave = v.source.wave;
context.currentTime += 0.1;
synth.update({ tablePosition: 1, pitch: 12, filterCutoff: 300, filterResonance: 1, ampSustain: 0 });
assert.equal(v.source.frequency.value, 880);
assert.equal(v.filter.frequency.value, 300);
assert.equal(v.gain.gain.value, 0);
assert.notEqual(v.source.wave, wave);
synth.stop();
synth.stop({ immediate: true });
assert.ok(v.nodes.every(item => item.disconnected));

const Recorder = processors["germ-recorder"];
const quantum = 128;
const left = new Float32Array(quantum).fill(0.25), right = new Float32Array(quantum).fill(-0.5);
const input = [[left, right]], output = [[new Float32Array(quantum), new Float32Array(quantum)]];
for (const name of ["germ-gate", "germ-granular"]) {
  const processor = new processors[name]({ processorOptions: { density: 1, sizeMs: 400 } });
  for (let i = 0; i < 500; ++i) processor.process(input, output);
  assert.ok(output[0].every(channel => channel.every(Number.isFinite)));
  if (name === "germ-gate") {
    processor.process([[left]], output);
    assert.deepEqual(output[0][0], output[0][1], "a mono gate must feed both stereo channels");
  }
  if (processor.grains) assert.equal(processor.freeGrains.length + processor.grains.length, 48);
  processor.port.onmessage({ data: { dispose: true } });
  assert.equal(processor.process(input, output), false);
}
const overflow = new Recorder();
let error;
overflow.port.postMessage = data => { error = data; };
overflow.port.onmessage({ data: { type: "start" } });
for (let i = 0; i <= 12 * 64; ++i) overflow.process(input, output);
assert.equal(error.type, "overflow");
assert.equal(error.frames, 12 * 8192);

function fixture({ worker = { terminate() {}, postMessage() {} }, bitDepth = 16, timeout = 20, savePart = assert.fail } = {}) {
  const processor = new Recorder();
  const tap = { ...node(), port: {
    close() {}, postMessage(data, transfer = []) {
      processor.port.onmessage({ data: structuredClone(data, { transfer }) });
    },
  } };
  processor.port.postMessage = (data, transfer = []) => tap.port.onmessage({ data: structuredClone(data, { transfer }) });
  const source = node();
  let failures = 0;
  const session = captureSession(context, source, tap, worker, {
    bitDepth, timeout, savePart, onFailure: () => ++failures,
  });
  session.start();
  return { session, tap, worker, processor, failed: () => failures };
}
{
  const { session, processor } = fixture();
  processor.port.postMessage = () => {};
  const result = session.stop();
  assert.equal(session.stop(), result);
  await assert.rejects(result, /Timed out/);
}
for (const problem of ["missing", "frames", "encoder", "processor", "overflow"]) {
  const { session, processor, worker, tap } = fixture();
  if (problem === "missing") tap.port.onmessage({ data: { type: "pcm", sequence: 1, count: 128, pcm: new Float32Array(16384) } });
  if (problem === "frames") processor.frames = 17;
  if (problem === "encoder") worker.onerror();
  if (problem === "processor") tap.onprocessorerror();
  if (problem === "overflow") tap.port.onmessage({ data: { type: "overflow" } });
  await assert.rejects(session.stop(), /Incomplete recording/);
  assert.ok(tap.disconnected);
}

async function encoderWorker() {
  const url = new URL("../dashboard/static/capture_worker.js", import.meta.url);
  const worker = new Worker(new URL("data:text/javascript," + encodeURIComponent(`
    import { parentPort } from "node:worker_threads";
    globalThis.self = { postMessage: (data, transfer) => parentPort.postMessage(data, transfer) };
    await import(${JSON.stringify(url.href)});
    parentPort.on("message", data => self.onmessage({ data }));
  `)));
  const [first] = await once(worker, "message");
  assert.ok(first.ready);
  worker.on("message", data => worker.onmessage({ data }));
  worker.on("error", err => worker.onerror(err));
  return worker;
}
for (const bitDepth of [16, 24, "float32"]) {
  const worker = await encoderWorker();
  const { session, processor } = fixture({ bitDepth, worker, timeout: 5000 });
  for (let i = 0; i < 64; ++i) processor.process(input, output);
  processor.process([[]], output);
  processor.process([[left]], output);
  const { blob, info } = await session.stop();
  assert.equal(info.frames, 8192 + 256);
  const view = new DataView(await blob.arrayBuffer());
  const header = bitDepth === "float32" ? 56 : 44;
  const width = bitDepth === "float32" ? 4 : bitDepth / 8;
  const read = offset => bitDepth === "float32" ? view.getFloat32(offset, true)
    : bitDepth === 16 ? view.getInt16(offset, true) / 32768
    : (view.getInt32(offset, true) << 8) / 2147483648;
  assert.equal(view.getUint32(header - 4, true), info.frames * 2 * width);
  assert.ok(Math.abs(read(header) - 0.25) < 0.0001);
  assert.ok(Math.abs(read(header + width) + 0.5) < 0.0001);
  assert.equal(read(header + 8192 * width * 2), 0);
  assert.ok(Math.abs(read(header + (8320 * 2 + 1) * width) - 0.25) < 0.0001);
}

// Optional accelerated qualification. No device, microphone or wall-clock waits.
if (process.argv.includes("--hour")) {
  const worker = await encoderWorker();
  let frames = 0, parts = 0, bytes = 0, highWater = 0;
  async function verify({ blob, info }, incomplete) {
    assert.equal(incomplete, false);
    assert.equal(info.offset, frames);
    assert.equal(info.part, ++parts);
    assert.ok(info.frames <= sampleRate * 60);
    const view = new DataView(await blob.slice(0, 44).arrayBuffer());
    assert.equal(view.getUint32(40, true), info.frames * 4);
    assert.equal(blob.size, info.frames * 4 + 44);
    frames += info.frames;
    bytes += blob.size;
  }
  const { session, processor } = fixture({ worker, timeout: 10000, savePart: verify });
  const blocks = sampleRate * 3600 / quantum;
  const timings = new Float64Array(blocks);
  const start = performance.now();
  for (let i = 0; i < blocks; ++i) {
    if (!processor.free.length) await once(worker, "message");
    const t0 = performance.now();
    processor.process(input, output);
    timings[i] = performance.now() - t0;
    highWater = Math.max(highWater, 12 - processor.free.length);
  }
  const last = await session.stop();
  await verify(last, false);
  assert.equal(last.info.totalFrames, sampleRate * 3600);
  assert.equal(frames, last.info.totalFrames);
  assert.equal(parts, 60);
  timings.sort();
  console.log(JSON.stringify({ blocks, frames, parts, bytes, highWater, batches: processor.sequence,
    p99Ms: timings[Math.floor(blocks * 0.99)], elapsedMs: performance.now() - start }));
}
console.log("Realtime audio checks passed");
