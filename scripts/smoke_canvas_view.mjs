import assert from "node:assert/strict";
import { TIME_SNAP_TICKS, drawEdges, downloadLocalFile, nodeStyle, snapDivisionFor } from "../dashboard/static/canvas_view.js";

for (const key of Object.keys(TIME_SNAP_TICKS)) assert.equal(snapDivisionFor(key), key);
for (const key of ["invalid", "1/4 & 1/8", "__proto__", null, ["triplet"]]) {
  assert.equal(snapDivisionFor(key), "1/16");
}
assert.equal(nodeStyle({ x: "4", y: -12, width: 300 }), "left:4px;top:-12px;width:300px;");
assert.equal(nodeStyle({ x: "4px;", y: Infinity, width: "wide" }), "left:0px;top:0px;");

const svg = {
  ownerDocument: {
    createDocumentFragment() {
      return { children: [], append(item) { this.children.push(item); } };
    },
    createElementNS(ns, tag) {
      assert.equal(ns, "http://www.w3.org/2000/svg");
      assert.equal(tag, "path");
      return { attrs: {}, setAttribute(name, value) { this.attrs[name] = value; } };
    },
  },
  replaceChildren(fragment) { this.paths = fragment.children; },
};
const edge = { type: "audio", fromNodeId: "a", toNodeId: "b" };
let reads = 0;
drawEdges(svg, [{ id: "a", x: "20", y: 10 }, { id: "b", x: 200, y: 30 }],
  [edge, { ...edge, type: 'a " b' }, { ...edge, toNodeId: "missing" }],
  () => { reads++; return { width: 80, height: 40 }; });
assert.equal(reads, 2);
assert.equal(svg.paths.length, 2);
assert.deepEqual(svg.paths[0].attrs, { class: "canvas-edge edge-audio", d: "M 100 30 C 160 30, 140 50, 200 50" });
assert.equal(svg.paths[1].attrs.class, "canvas-edge edge-default");
drawEdges(svg, [], [], () => assert.fail("empty graph"));
assert.equal(svg.paths.length, 0);

const file = new File([Uint8Array.of(0, 1, 2, 255)], "A & B.wav", { type: "text/html" });
const prior = { document: globalThis.document, timer: globalThis.setTimeout };
const link = { click() { this.clicked = true; } };
let release;
try {
  globalThis.document = { createElement(tag) { assert.equal(tag, "a"); return link; } };
  assert.throws(() => downloadLocalFile("unavailable"), TypeError);
  globalThis.setTimeout = fn => { release = fn; };
  downloadLocalFile(file);
} finally {
  globalThis.setTimeout = prior.timer;
  if (prior.document === undefined) delete globalThis.document;
  else globalThis.document = prior.document;
}
assert.ok(link.clicked);
assert.equal(link.download, file.name);
assert.match(link.href, /^blob:/);
const response = await fetch(link.href);
assert.equal(response.headers.get("Content-Type"), "application/octet-stream");
assert.deepEqual(await response.arrayBuffer(), await file.arrayBuffer());
release();
await assert.rejects(fetch(link.href));
console.log("Time, canvas geometry and local backup checks passed");
