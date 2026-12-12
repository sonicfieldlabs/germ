import assert from "node:assert/strict";
import { Worker as NodeWorker } from "node:worker_threads";
import { mediaBudget, mediaQueue } from "../dashboard/static/media_cache.js";
import { analyze } from "../dashboard/static/waveform_dsp.js";
import { waveform } from "../dashboard/static/waveform.js";

const budget = mediaBudget(64, 3);
const audio = budget.scope(2);
const layers = budget.scope(3);
audio.set("a", new Float32Array(8));
layers.set("a", {}, 24);
assert.equal(audio.get("a").length, 8);
audio.set("b", { length: 4, numberOfChannels: 2 });
assert.equal(budget.bytes, 64);
assert.equal(layers.has("a"), false);
audio.set("b", new Float32Array(17));
assert.equal(budget.bytes, 32);
audio.clear();
assert.equal(budget.bytes, 0);

let loads = 0, active = 0, high = 0;
const load = mediaQueue(async key => {
  loads++;
  high = Math.max(high, ++active);
  await new Promise(resolve => setImmediate(resolve));
  active--;
  if (key === "bad") throw Error();
  return new Float32Array(2);
}, { cache: audio, concurrency: 2 });
const [first, second] = await Promise.all(["a", "a", "b", "bad", "c"].map(load));
assert.equal(first, second);
assert.equal(high, 2);
assert.equal(loads, 4);
assert.equal(await load("bad"), null);
assert.equal(loads, 5);

const samples = new Float32Array([1, 1, -1, -1, 0.9]);
assert.deepEqual([...analyze(samples, { columns: 2 }).peaks], [1, 1, -1, samples[4]]);
assert.ok(analyze(samples, { columns: 40 }).peaks.every(Number.isFinite));
const tone = Float32Array.from({ length: 48001 }, (_, i) => Math.sin(i * Math.PI / 32));
const buffer = { sampleRate: 48000, getChannelData: () => tone };
const options = { columns: 173, width: 120, spectrum: true, isDark: false };
const expected = analyze(tone, options);
assert.deepEqual(await waveform(buffer, options), expected);
assert.equal(await waveform(buffer, options, () => false), null);
assert.ok(expected.pixels.some((value, i) => i % 4 === 0 && value < 160));

// Execute the actual ES module and both transfers in a separate thread.
let thread;
globalThis.Worker = class {
  constructor(url) {
    thread = new NodeWorker(`
      const { parentPort, workerData } = require("node:worker_threads");
      globalThis.self = { postMessage: (...args) => parentPort.postMessage(...args) };
      import(workerData).then(() => parentPort.on("message", data => self.onmessage({ data })));
    `, { eval: true, workerData: url.href });
    thread.on("message", data => this.onmessage({ data }));
    thread.on("error", error => { throw error; });
  }
  terminate() { throw Error("Unexpected worker fallback"); }
  postMessage(message, transfer) { thread.postMessage(message, transfer); }
};
try {
  assert.deepEqual(await waveform(buffer, options), expected);
  assert.ok(thread);
  const mini = { ...options, mini: true, isDark: true, start: 0.5, end: 0.75 };
  assert.deepEqual(await waveform(buffer, mini), analyze(tone.subarray(24000, 36000), mini));
  assert.equal(tone.length, 48001);
} finally {
  await thread?.terminate();
  delete globalThis.Worker;
}
console.log("Media cache and waveform worker passed");
