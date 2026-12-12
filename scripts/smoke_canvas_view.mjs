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
// Node uses blob:nodedata:UUID. Present the browser form to the dashboard
// while keeping a real object URL for the byte, media type and cleanup checks.
const prior = {
  document: globalThis.document, location: globalThis.location, timer: globalThis.setTimeout,
  create: URL.createObjectURL, revoke: URL.revokeObjectURL,
};
const origin = "http://localhost:5178";
const link = { clicks: 0, click() { this.clicks++; } };
let release, nativeUrl, browserUrl, revoked;
try {
  globalThis.document = { createElement(tag) { assert.equal(tag, "a"); return link; } };
  globalThis.location = new URL(origin + "/dashboard");
  globalThis.setTimeout = fn => { release = fn; };
  URL.createObjectURL = blob => {
    nativeUrl = prior.create(blob);
    browserUrl = "blob:" + origin + "/" + nativeUrl.split(":").at(-1);
    return browserUrl;
  };
  URL.revokeObjectURL = url => {
    revoked = url;
    if (url === browserUrl) prior.revoke(nativeUrl);
  };
  assert.throws(() => downloadLocalFile("unavailable"), TypeError);
  downloadLocalFile(file);
  assert.equal(link.clicks, 1);
  assert.equal(link.download, file.name);
  assert.equal(link.href, browserUrl);
  const response = await fetch(nativeUrl);
  assert.equal(response.headers.get("Content-Type"), "application/octet-stream");
  assert.deepEqual(await response.arrayBuffer(), await file.arrayBuffer());
  release();
  assert.equal(revoked, browserUrl);
  await assert.rejects(fetch(nativeUrl));

  for (const invalid of [browserUrl.replace(":5178", ":5179"), browserUrl + "/more",
    browserUrl + "?extra=1", browserUrl + "#fragment", "blob:" + origin + "/", origin + "/file"]) {
    URL.createObjectURL = () => invalid;
    release = null;
    assert.throws(() => downloadLocalFile(file), /Invalid local backup URL/);
    assert.equal(link.clicks, 1);
    release();
    assert.equal(revoked, invalid);
  }
} finally {
  URL.createObjectURL = prior.create;
  URL.revokeObjectURL = prior.revoke;
  globalThis.setTimeout = prior.timer;
  for (const key of ["document", "location"]) {
    if (prior[key] === undefined) delete globalThis[key];
    else globalThis[key] = prior[key];
  }
}
console.log("Time, canvas geometry and local backup checks passed");
