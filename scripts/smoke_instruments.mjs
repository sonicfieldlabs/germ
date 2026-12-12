// Real monitor client with an injectable Web Audio clock. The optional input
// carries binary pages produced by the FastAPI integration test.
import assert from "node:assert/strict";
import fs from "node:fs";
import { createHash } from "node:crypto";
import { TakeMonitor, decodePage } from "../dashboard/static/take_monitor.js";
import { voiceRegistry } from "../dashboard/static/realtime.js";

function exercise(pages, stall) {
  const starts = [], rendered = [];
  const context = {
    currentTime: 0, sampleRate: 48000,
    createBuffer(channels, frames, rate) {
      assert.equal(rate, 48000);
      const data = Array.from({length: channels}, () => new Float32Array(frames));
      return { data, getChannelData: c => data[c] };
    },
    createBufferSource() {
      return {
        connect() {}, disconnect() {}, stop() {},
        start(time) {
          const [l, r] = this.buffer.data;
          const pcm = Buffer.alloc(l.length * 4);
          for (let i = 0; i < l.length; ++i) {
            pcm.writeInt16LE(l[i] * 32768, 4 * i);
            pcm.writeInt16LE(r[i] * 32768, 4 * i + 2);
          }
          starts.push({frame: Math.round(time * 48000), frames: l.length});
          rendered.push(pcm);
        },
      };
    },
  };
  const voices = voiceRegistry();
  const monitor = new TakeMonitor(context, voices);
  for (const [i, page] of pages.entries()) {
    if (i === 1 && stall) context.currentTime += 1.2;
    monitor.schedule(page);
    context.currentTime += monitor.delayMs / 1000;
  }
  const gaps = starts.slice(1).map(({frame},i) => frame - starts[i].frame - starts[i].frames);
  assert(gaps.every(g => g >= 0));
  assert.equal(monitor.late, gaps.filter(g => g > 0).length);
  assert.equal(monitor.gapFrames, gaps.reduce((s,v) => s+v,0));
  assert.equal(monitor.late, stall ? 1 : 0);
  assert.equal(monitor.missed, 0);
  assert.equal(monitor.after, rendered.length);
  const result = pages.at(-1);
  assert.equal(createHash("sha256").update(Buffer.concat(rendered)).digest("hex"), result.pcm_sha256);
  voices.panic();
  assert.equal(voices.size, 0);
  return monitor;
}

const source = process.argv[2] ? JSON.parse(fs.readFileSync(process.argv[2],"utf8")) : null;
const pages = source ? source.map(b64 => {
  const bytes = Uint8Array.from(Buffer.from(b64, "base64"));
  return decodePage(bytes.buffer);
}) : [];
if (!source) {
  const hash = createHash("sha256");
  for (let i = 0; i < 12; ++i) {
    const page = {missed:0, packets:[]};
    for (let j = 0; j < 5; ++j) {
      const seq = i*5+j+1, frame = (seq-1)*1920, frames = seq === 60 ? 733 : 1920;
      const bytes = Buffer.alloc(frames*4, seq);
      hash.update(bytes);
      page.packets.push({seq,frame,frames,bytes,capture_frame:frame});
    }
    pages.push(page);
  }
  Object.assign(pages.at(-1),{frames:59*1920+733,pcm_sha256:hash.digest("hex")});
}
for (const stall of [false,true]) {
  const monitor = exercise(pages,stall);
  await monitor.verify(pages.at(-1));
  console.log(monitor.summary());
}
assert.throws(() => decodePage(new ArrayBuffer(2)));
assert.throws(() => exercise([{missed:0,packets:[{...pages[0].packets[0],seq:2}]}],false),/sequence/);
