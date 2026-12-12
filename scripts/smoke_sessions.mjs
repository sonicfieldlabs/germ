import assert from "node:assert/strict";
import {
  audioStore, serializedAsset, sessionKey, sessionWriter, validGraph,
} from "../dashboard/static/session_state.js";
import { workspaceFetch, workspaceOwner } from "../dashboard/static/workspace_client.js";

const graph = { assets: [], nodes: [], zoom: 1, candidates: [], timeState: { bpm: 100 } };
assert.ok(validGraph(graph));
assert.ok(!validGraph({ ...graph, nodes: [{ id: "n", type: "sound" }] }));
assert.ok(!validGraph({ ...graph, assets: [{ id: "a" }, { id: "a" }] }));
assert.ok(!validGraph({ ...graph, edges: [false] }));
assert.equal(sessionKey({ ...graph, createdAt: 3 }), sessionKey(graph));
for (const change of [{ zoom: 2 }, { candidates: [{ id: "a" }] }, { timeState: { bpm: 60 } }]) {
  assert.notEqual(sessionKey({ ...graph, ...change }), sessionKey(graph));
}

const file = new File(["sample"], "take.wav");
const asset = serializedAsset({
  id: "take", localId: "opaque", file, objectUrl: "blob:temp", storageUri: "blob:temp",
  metadata: { sound_id: "mic", output_audio_path: "blob:temp" }, localState: "saving", localOnly: true,
});
assert.deepEqual(asset, {
  id: "take", localId: "opaque", metadata: { sound_id: "mic" }, storageUri: "", localOnly: true,
});

// Model the distinction between an IndexedDB request succeeding and the
// containing transaction subsequently aborting (quota or disk failure).
let tx, committed = false;
const db = {
  open(name) {
    assert.equal(name, "germ-audio:studio");
    const request = { result: {
      transaction(names, mode) {
        assert.deepEqual(names, ["files", "index"]);
        assert.equal(mode, "readwrite");
        tx = { objectStore: () => ({ add: () => ({ result: "opaque" }) }) };
        return tx;
      },
    }};
    queueMicrotask(() => request.onsuccess());
    return request;
  },
};
const store = audioStore("studio", db);
const first = store.save("opaque", file, "recording").then(() => { committed = true; });
await new Promise(resolve => setImmediate(resolve));
assert.equal(committed, false);
tx.error = new Error("quota");
tx.onabort();
await assert.rejects(first, /quota/);
assert.equal(committed, false);
const second = store.save("opaque", file, "recording");
await new Promise(resolve => setImmediate(resolve));
tx.oncomplete();
assert.equal(await second, "opaque");

const calls = [];
let release;
const wait = new Promise(resolve => { release = resolve; });
const writer = sessionWriter(async (path, { method, body }) => {
  calls.push({ method, path, body: body && JSON.parse(body) });
  if (calls.length === 1) await wait;
  return { revision: String(calls.length) };
}, "tab", "0", sessionKey(graph), error => assert.ifError(error));
await writer.enqueue(graph);
assert.equal(calls.length, 0);
const saving = writer.enqueue({ ...graph, zoom: 1.1 });
writer.enqueue({ ...graph, zoom: 1.2 });
const last = structuredClone(graph);
last.timeState.bpm = 104;
writer.enqueue(last);
last.timeState.bpm = 110;
assert.equal(calls.length, 1);
release();
await saving;
assert.deepEqual(calls.map(c => c.body.expected_revision), ["0", "1"]);
assert.equal(calls[1].body.graph.timeState.bpm, 104);
assert.equal(calls[1].body.client_id, "tab");
await writer.enqueue(graph, true);
assert.equal(calls[2].method, "DELETE");
assert.equal(calls[2].path, "/sessions/current?expected_revision=2");
await writer.enqueue(graph);
assert.equal(calls.length, 3);
assert.ok(writer.matches(graph));
await writer.enqueue(last);
assert.equal(calls[3].body.expected_revision, "3");

let rejected = 0;
const conflict = sessionWriter(async () => {
  rejected++;
  throw Object.assign(new Error("conflict"), { status: 409 });
}, "tab", "stale", null, error => assert.equal(error.status, 409));
await conflict.enqueue(graph);
await conflict.enqueue(last);
assert.equal(rejected, 1);
assert.equal(conflict.revision, "stale");
assert.ok(conflict.blocked);

const previous = { fetch: globalThis.fetch, location: globalThis.location };
try {
  globalThis.location = new URL("http://localhost:5178/dashboard");
  const requests = [];
  globalThis.fetch = async (url, init) => {
    requests.push({ url, init });
    if (url.endsWith("/owner/identity")) {
      if (url.includes("legacy")) return Response.json({ owner: "germ", mode: "legacy" });
      if (url.includes("invalid")) return Response.json({ owner: "germ", mode: "workspace" });
      return Response.json({ owner: "germ", mode: "workspace", workspace_id: "studio", generation: "1", binding: "pin" });
    }
    return new Response("", { status: 409 });
  };
  const form = new FormData();
  form.append("file", file);
  const [_, response] = await Promise.all([
    workspaceOwner(), workspaceFetch(location.origin, "/audio/import", { method: "POST", body: form }),
  ]);
  assert.equal(response.status, 409);
  assert.equal(requests.length, 2);
  assert.equal(requests[1].init.body, form);
  assert.equal(requests[1].init.headers.get("X-Khipu-Binding"), "pin");
  assert.equal(requests[1].init.headers.get("X-Khipu-Generation"), "1");
  assert.equal(requests[1].init.headers.get("X-Khipu-Workspace"), "studio");
  assert.equal(requests[1].init.redirect, "error");
  await workspaceFetch(location.origin, "/playback-session", { method: "DELETE" });
  assert.equal(requests.length, 3);
  await workspaceFetch("http://legacy.test", "/generate", { method: "POST" });
  assert.equal(requests.at(-1).init.headers.has("X-Khipu-Binding"), false);
  await assert.rejects(workspaceFetch("http://invalid.test", "/generate", { method: "POST" }));
  assert.ok(requests.at(-1).url.endsWith("/owner/identity"));
} finally {
  Object.assign(globalThis, previous);
}
console.log("Session storage, revisions and workspace smoke passed");
