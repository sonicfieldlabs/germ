// Exercise the actual control handlers with delayed acknowledgements and
// no network, audio device, installed instrument, or browser permissions.
import assert from "node:assert/strict";
import fs from "node:fs";

const elements = new Map();
class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.value = "";
    this.checked = false;
  }
  set id(name) { this.name = name; elements.set(name, this); }
  get id() { return this.name; }
  add(o) { if (!this.children.length) this.value = o.value; this.children.push(o); }
  append(o) { this.children.push(o); o.parentElement = this; }
  replaceChildren(...items) { this.children = items; }
  querySelectorAll(tag) { return this.children.flatMap(item => item.children).filter(item => item.tag === tag); }
  getContext() { return {clearRect(){},arc(){},beginPath(){},fill(){}}; }
  pause() {}
  load() {}
  removeAttribute(name) { delete this[name]; }
}
const html = fs.readFileSync(new URL("../dashboard/static/instruments.html",import.meta.url),"utf8");
for (const match of html.matchAll(/\bid="([^"]+)"/g)) {
  assert(!elements.has(match[1]));
  new Element("html").id = match[1];
}
const el = id => elements.get(id);
el("seconds").value = "1";
let contexts = 0;
Object.assign(globalThis, {
  location: new URL("http://localhost/"),
  window: {addEventListener(){}},
  document: {getElementById:el, createElement: tag => new Element(tag)},
  AudioContext: class {
    constructor() { ++contexts; }
    async resume() {}
    async close() { --contexts; }
  },
  Option: class {
    constructor(text,value) { this.value=String(value); }
  },
});
const model = {task:"stream",model:"mock",available:true,replay:true,live_controls:["style","role","pan","gain"]};
const json = obj => Response.json(obj);
let pending, submitted, result = { status: "cancelled" };
const calls = [];
globalThis.fetch = async (url,opts={}) => {
  const path = new URL(url).pathname;
  if (path==="/owner/identity") return json({owner:"germ",mode:"legacy"});
  if (path==="/performance/models") return json({models:[model]});
  if (path==="/process/models") return json({models:[]});
  if (path==="/models") return json({providers:[]});
  if (path==="/playback-session") return json({});
  if (path==="/performance/start") {
    submitted=JSON.parse(opts.body);
    return new Promise(resolve => pending=() => resolve(json({id:"active"})));
  }
  if (path==="/performance/active") {
    if (opts.method==="POST") calls.push(JSON.parse(opts.body).action);
    return json(result);
  }
  if (path==="/performance/active/pcm") {
    const body = Buffer.from(JSON.stringify({status:"cancelled",packets:[]}));
    const len = Buffer.alloc(4);
    len.writeUInt32LE(body.length);
    return new Response(Buffer.concat([len,body]));
  }
  throw Error("Unexpected call " + path);
};
await import("../dashboard/static/instruments.js");
for (const action of ["keep","cancel","offline"]) {
  pending = null;
  el("offline").checked = action==="offline";
  const running = el("start").onclick();
  await new Promise(resolve=>setImmediate(resolve));
  assert(pending,el("status").textContent);
  assert(el("start").disabled && el("update").disabled);
  assert.equal(submitted.offline,action==="offline");
  assert.deepEqual(Object.keys(submitted.controls).sort(),model.live_controls.slice().sort());
  if (action!=="offline") {
    assert(!el(action).disabled);
    el(action).onclick();
  } else {
    assert.equal(contexts,0);
    assert(el("keep").disabled);
  }
  pending();
  await running;
  assert.equal(contexts,0);
  assert(!el("start").disabled);
  assert.match(el("status").textContent,/cancelled/);
}
assert.deepEqual(calls,["keep","cancel"]);
result = { id: "take 1", status: "done", operation: "deriva", trajectory_sha256: "available" };
el("axis").value = "x";
pending = null;
const finished = el("start").onclick();
await new Promise(resolve => setImmediate(resolve));
assert(pending);
pending();
await finished;
assert.equal(el("modulation").href, "/deriva/modulation/take%201?axis=x");
for (const axis of ["y", "z", "depth", "x&extra=value", "", "x"]) {
  el("axis").value = axis;
  el("axis").onchange();
  const valid = ["x", "y", "z", "depth"].includes(axis);
  assert.equal(el("modulation").hidden, !valid);
  assert.equal(el("modulation").href, valid ? "/deriva/modulation/take%201?axis=" + axis : undefined);
}
console.log("Instruments initialization, queued Keep and Cancel, offline playback and axis downloads passed");
