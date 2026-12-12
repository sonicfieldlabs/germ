import { workspaceFetch, workspaceOwner } from "./workspace_client.js";
import { harvestPanel } from "./take_harvest.js?v=20261212-g8";
import { TakeMonitor, decodePage } from "./take_monitor.js?v=20261212-g8";
import { voiceRegistry } from "./realtime.js?v=20261212-g3";

const monitor = voiceRegistry();
let muted = false, offline = false, keepPending = false, take, descriptors = [];
function silenceMonitor() {
  muted = true;
  monitor.panic();
  el("player").pause();
  if (take) take.blocks.length = 0;
}
window.addEventListener("pagehide", silenceMonitor);

const el = (id) => document.getElementById(id);
const headers = { "Content-Type": "application/json" };
let session,
  flash,
  ctx,
  points = [],
  cursor = [0, 0, 0, 0],
  inputs = [],
  running = false;
const canvas = el("cloud");
for (const [name, value, min, max, step] of [
  ["X", 0, -1, 1, 0.01],
  ["Y", 0, -1, 1, 0.01],
  ["Z", 0, -1, 1, 0.01],
  ["Depth", 0, -1, 1, 0.01],
  ["radius", 0.5, 0, 1, 0.01],
  ["speed", 0.2, 0, 4, 0.01],
  ["inertia", 0.65, 0, 0.99, 0.01],
  ["gain", 0.7, 0, 1, 0.01],
  ["pan", 0, -1, 1, 0.01],
  ["source_mix", 0, 0, 1, 0.01],
  ["temperature", 1, 0.1, 2, 0.01],
  ["guidance", 1.4, 0, 5, 0.01],
  ["jitter", 0.01, 0, 0.3, 0.01],
  ["window", 250, 85, 1370, 1],
  ["hop", 64, 1, 1370, 1],
]) {
  const label = document.createElement("label"),
    control = document.createElement("input");
  const valueLabel = document.createElement("span");
  const show = () => valueLabel.textContent = name.replace("_", " ") + " · " + control.value;
  label.append(valueLabel);
  Object.assign(control, { id: name, type: "range", min, max, step, value });
  label.append(control);
  show();
  control.oninput = show;
  const group = ["gain", "pan", "source_mix", "temperature", "guidance"].includes(name) ? "mix" : "params";
  el(group).append(label);
}
const coords = ["X", "Y", "Z", "Depth"];
function paint(active) {
  const g = canvas.getContext("2d");
  g.clearRect(0, 0, 680, 280);
  function point(x = 0, y = 0, r = 3, color = "#80968d") {
    g.beginPath();
    g.arc(340 + x * 326, 140 - y * 126, r, 0, 2 * Math.PI);
    g.fillStyle = color;
    g.fill();
  }
  const feature = el("color").value;
  const top = Math.max(1e-8, ...descriptors.map(d => d[feature]));
  points.forEach((p, i) => {
    const level = (descriptors[i]?.[feature] || 0) / top;
    point(p[0], p[1], i === active ? 7 : 3, i === active ? "#fff" : "hsl(" + (175 - 125*level) + " 52% 62%)");
  });
  if (descriptors[active]) {
    const d = descriptors[active];
    el("grain").textContent = "Grain " + (active + 1) + " · " + Math.round(d.centroid) + " Hz centroid · RMS " + d.rms.toFixed(4);
  }
  point(cursor[0], cursor[1], 7, "#bde7ae");
}
el("color").onchange = () => paint();
let scheduled = false,
  changed = false;
async function steer() {
  changed = true;
  if (scheduled || !running || offline || muted) return;
  const target = session;
  scheduled = true;
  try {
    while (changed && running && !muted && target === session) {
      changed = false;
      await sendControl("update");
      await new Promise((resolve) => setTimeout(resolve, 32));
    }
  } catch (e) {
    message(e);
  } finally {
    scheduled = false;
  }
}
function move(e) {
  if (el("X").disabled) return;
  const r = canvas.getBoundingClientRect();
  el("X").value = ((e.clientX - r.left) / r.width) * 2 - 1;
  el("Y").value = 1 - ((e.clientY - r.top) / r.height) * 2;
  el("orbit").value = "manual";
  for (const id of coords) el(id).oninput();
  cursor = controls().coords;
  paint();
  void steer();
}
canvas.onpointerdown = (e) => {
  canvas.setPointerCapture(e.pointerId);
  move(e);
};
canvas.onpointermove = (e) => {
  if (canvas.hasPointerCapture(e.pointerId)) move(e);
};
el("params").oninput = () => {
  for (const id of coords) el(id).oninput();
  cursor = controls().coords;
  paint();
  void steer();
};
el("orbit").onchange = el("interpolation").onchange = steer;
el("mix").oninput = el("role").onchange = steer;
function disarm() {
  for (const input of inputs) input.onmidimessage = null;
  inputs = [];
  el("midi").textContent = "Arm MIDI";
}
el("midi").onclick = async () => {
  if (inputs.length) return disarm();
  try {
    inputs = Array.from((await navigator.requestMIDIAccess()).inputs.values());
    if (!inputs.length) throw Error("No MIDI inputs");
    for (const input of inputs)
      input.onmidimessage = ({ data: [type, cc, v] }) => {
        if ((type & 240) !== 176 || cc < 16 || cc > 19) return;
        el(coords[cc - 16]).value = v / 63.5 - 1;
        el("orbit").value = "manual";
        el(coords[cc - 16]).oninput();
        void steer();
      };
    el("midi").textContent = "Disarm MIDI · CC 16–19";
  } catch (e) {
    message(e);
  }
};
window.addEventListener("pagehide", disarm);
async function request(path, body) {
  const res = await workspaceFetch(location.origin, path, {
    headers,
    ...(body ? { method: "POST", body: JSON.stringify(body) } : {}),
  });
  if (!res.ok)
    throw Error(
      "Request refused (" + res.status + "). Check permissions, reference and deployment.",
    );
  return res.json();
}
function message(error) {
  el("status").textContent = String(error);
}
await workspaceOwner();
const models = (await request("/performance/models")).models;
const harvest = harvestPanel(el,request);
const ace = (await request("/models")).providers.find((p) => p.id === "ace_music_flash");
if (ace) models.push({ model: ace.models[0], task: "flash", available: ace.available });
for (const [i, m] of models.entries()) {
  const o = new Option(m.task + " · " + m.model + (m.available ? "" : " · unavailable"), i);
  o.disabled = !m.available;
  el("instrument").add(o);
}
const current = () => models[Number(el("instrument").value)];
function refresh() {
  const t = current().task;
  el("deriva").hidden = t !== "deriva";
  disarm();
  paint();
  for (const k of ["ref", "permission"]) el(k).hidden = ["flash", "stream"].includes(t);
  el("words").hidden = t === "deriva";
  el("part").hidden = !current().live_controls?.includes("role");
  const fields = [...(current().live_controls || []), ...(current().initial_controls || [])];
  for (const input of el("mix").querySelectorAll("input")) input.parentElement.hidden = !fields.includes(input.id);
  el("mix").hidden = t === "flash";
  el("replayLabel").hidden = !current().replay;
  el("offlineLabel").hidden = ["voice", "flash"].includes(t);
  el("offline").checked = current().realtime === false;
  el("offline").disabled = current().realtime === false;
  el("seconds").max = t === "flash" ? 30 : 60;
  el("seconds").min = t === "flash" ? 1 : 0.08;
  el("capabilities").textContent = current().initial_controls?.length
    ? "Set before start · " + current().initial_controls.join(", ") : "";
  el("replay").value = "";
  el("preview").checked = false;
  updateMode();
  el("music").hidden = t !== "flash";
  el("voice").hidden = t !== "voice";
  el("grant").checked = false;
}
function updateMode() {
  const render = el("offline").checked || el("replay").value.trim();
  el("preview").disabled = Boolean(render);
  el("start").textContent = render ? "Render take" : el("preview").checked ? "Explore" : "Record take";
}
el("offline").onchange = el("preview").onchange = el("replay").oninput = updateMode;
refresh();
el("instrument").onchange = refresh;
for (const id of ["prompt", "source", "purpose", "transcript", "role", "seconds"])
  el(id).oninput = () => (el("grant").checked = false);
function busy(active) {
  for (const id of ["instrument", "start", "seconds", "source", "slicing", "window", "hop", "seed", "replay", "preview"])
    el(id).disabled = active;
  el("offline").disabled = active || current().realtime === false;
  for (const id of ["temperature", "guidance", "gain", "pan", "source_mix", ...coords, "role", "orbit", "interpolation", "speed", "radius", "jitter", "inertia", "midi"])
    el(id).disabled = active && (offline || current().initial_controls?.includes(id));
  el("prompt").disabled = active && offline;
  el("cancel").disabled = !active;
  el("keep").disabled = !active || (offline && !flash) || keepPending;
  el("update").disabled = !active || !running || offline;
  if (!active) {
    el("record").hidden = true;
    updateMode();
  }
}
busy(false);
function controls(live = false) {
  const values = {
    style: el("prompt").value.slice(0, 512),
    role: el("role").value,
    coords: coords.map((id) => Number(el(id).value)),
    orbit: el("orbit").value,
    interpolation: el("interpolation").value,
  };
  for (const id of ["radius","gain","pan","inertia","speed","jitter","temperature","guidance","source_mix"])
    values[id] = +el(id).value;
  const keys = [...(current().live_controls || []), ...(live ? [] : current().initial_controls || [])];
  return Object.fromEntries(keys.map(id => [id, values[id]]));
}
async function poll() {
  const url = "/performance/" + session;
  let r;
  if (flash) r = await request("/jobs/" + session);
  else if (offline || muted) r = await request(url);
  else {
    const response = await workspaceFetch(location.origin, url + "/pcm?after=" + take.after, {cache: "no-store"});
    if (!response.ok) throw Error("Monitor unavailable · " + response.status);
    r = decodePage(await response.arrayBuffer());
    if (!muted) take.schedule(r);
  }
  const active = ["running", "starting", "queued"].includes(r.status);
  const draining = !offline && !muted && r.status === "done" && take.after < r.seq;
  if (active && current().task === "deriva" && !points.length && r.status === "running") {
    const {terrain} = await request("/deriva/session/" + session);
    points = terrain.points || [];
    descriptors = terrain.descriptors || [];
  }
  const last = r.packets?.at(-1);
  if (last?.position) {
    cursor = last.position;
    paint(last.active_grain);
  }
  message(r.status + " · " + session + (take ? " · " + take.summary() : ""));
  if (active || draining) {
    setTimeout(() => poll().catch(failed), flash ? 350 : offline || muted ? 120 : take.delayMs);
    return;
  }
  running = false;
  disarm();
  busy(true);
  el("record").hidden = true;
  el("cancel").disabled = el("keep").disabled = true;
  const finished = r.status === "done";
  if (r.status !== "done") silenceMonitor();
  let agreement = "";
  if (r.status === "done") {
    el("player").src = flash ? "/files/" + r.audio_files[0] : url + "/audio";
    if (take && !muted) {
      try {
        await take.verify(r);
        agreement = " · PCM verified";
      } catch (e) {
        agreement = " · " + e.message;
      }
      while (!muted && ctx.state === "running" && take.next > ctx.currentTime)
        await new Promise(resolve => setTimeout(resolve, 20));
    }
  }
  monitor.panic();
  await ctx?.close();
  message(r.status + " · " + session + (take ? " · " + take.summary() : "") + agreement +
    (r.replay ? r.replay.pcm_match ? " · replay identical" : " · replay differs" : ""));
  take = null;
  busy(false);
  if (finished && !flash) showTake(r, url);
}

function showTake(r, url) {
  if (r.operation !== "voice") harvest.offer(r);
  el("gesture").href = url + "/automation";
  el("gesture").hidden = false;
  el("profile").hidden = false;
  el("profile").onclick = async () => {
    el("profile").disabled = true;
    try {
      const profile = await request(url + "/micro", {});
      const modules = profile.module_suggestions.map(m => m.module).filter(Boolean);
      el("quality").textContent = "Micro · " + profile.id + (modules.length ? " · " + modules.join(" / ") : "");
    } catch (e) { message(e); } finally { el("profile").disabled = false; }
  };
  if (current().replay) {
    el("reuse").hidden = false;
    el("reuse").onclick = () => {
      const i = models.findIndex(m => m.model === r.model && m.task === r.operation);
      el("instrument").value = String(i);
      refresh();
      el("replay").value = r.id;
      el("seconds").value = r.duration;
      updateMode();
    };
  }
  if (!r.trajectory_sha256) return;
  el("modulation").hidden = el("axis").hidden = false;
  el("axis").onchange = () => {
    const axis = ["x", "y", "z", "depth"].find(name => name === el("axis").value);
    const link = el("modulation");
    link.hidden = !axis;
    if (!axis) {
      link.removeAttribute("href");
      return;
    }
    link.href = "/deriva/modulation/" + encodeURIComponent(r.id) + "?" + new URLSearchParams({ axis });
  };
  el("axis").onchange();
  el("index").hidden = false;
  el("index").onclick = async () => {
    try {
      const res = await request("/deriva/index/" + r.id, { consent: true });
      message(res.akousma_id || "Saved");
    } catch (e) { message(e); }
  };
}

function failed(e) {
  silenceMonitor();
  running = false;
  disarm();
  message(String(e) + (session ? " · " + session : ""));
  busy(false);
  ctx?.close().catch(() => {});
}

// Read the source clock directly. Decoding into an AudioContext changes
// the frame count of short clips at 44.1, 96 or 192 kHz.
function wavSeconds(buffer) {
  const data = new DataView(buffer);
  const id = at => data.getUint32(at, false);
  if (buffer.byteLength < 44 || id(0) !== 0x52494646 || id(8) !== 0x57415645)
    throw Error("Select an uncompressed RIFF WAV.");
  let rate, width;
  for (let at = 12; at + 8 <= buffer.byteLength;) {
    const length = data.getUint32(at + 4, true);
    if (at + 8 + length > buffer.byteLength) break;
    if (id(at) === 0x666d7420 && length >= 16) {
      rate = data.getUint32(at + 12, true);
      width = data.getUint16(at + 20, true);
    }
    if (id(at) === 0x64617461 && rate && width && length)
      return Math.floor(length / width) / rate;
    at += 8 + length + (length & 1);
  }
  throw Error("Invalid WAV clock or missing audio.");
}

async function start() {
  const { model, task } = current();
  const prompt = el("prompt").value, duration = Number(el("seconds").value);
  const replay = current().replay && el("replay").value.trim();
  flash = task === "flash";
  offline = Boolean(flash || task === "voice" || el("offline").checked || replay);
  const explore = !offline && task === "deriva" && el("preview").checked;
  const data = {
    model, task, prompt, controls: controls(), duration, request_id: crypto.randomUUID(),
    offline, capture: !explore, ...(replay ? { replay } : {}),
  };
  silenceMonitor();
  session = null;
  take = ctx = null;
  muted = keepPending = false;
  busy(true);
  if (explore) el("keep").disabled = true;
  message("Preparing…");
  points = descriptors = [];
  harvest.clear();
  el("quality").textContent = el("grain").textContent = "";
  el("player").removeAttribute("src");
  el("player").load();
  for (const id of ["index","gesture","reuse","profile","modulation","axis"]) el(id).hidden = true;
  if (task === "deriva")
    Object.assign(data, {
      slicing: el("slicing").value, window_ms: +el("window").value,
      hop_ms: +el("hop").value, seed: +el("seed").value,
    });
  // Resume from the click itself, before network or file work consumes user activation.
  if (!offline) {
    ctx = new AudioContext({ sampleRate: 48000 });
    await ctx.resume();
    take = new TakeMonitor(ctx, monitor);
  }
  await request("/playback-session", {});
  if (!el("ref").hidden) {
    const f = el("source").files[0];
    if (!el("grant").checked || !f || f.size > 24000000)
      throw Error("Select and authorize a WAV up to 24 MB.");
    const bytes = await f.arrayBuffer();
    data.sha256 = Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)), (v) =>
      v.toString(16).padStart(2, "0"),
    ).join("");
    const u = new Uint8Array(bytes);
    let str = "";
    for (let i = 0; i < u.length; i += 8192) str += String.fromCharCode(...u.subarray(i, i + 8192));
    data.wav_base64 = btoa(str);
    data.seconds = Math.min(10, wavSeconds(bytes));
    data.grant = task === "voice" ? "authorized-voice" : "derive-and-retain";
    if (task === "voice")
      Object.assign(data, { purpose: el("purpose").value, reference_text: el("transcript").value });
    el("grant").checked = false;
  }
  if (muted) {
    await ctx?.close();
    busy(false);
    message("Cancelled before submission");
    return;
  }
  if (flash)
    session = (await request("/jobs/submit", {
      mode: "text-to-audio", request_id: data.request_id,
      request: { model, prompt, duration, provider: "ace_music_flash", source: { music: { lyrics: el("lyrics").value } } },
    })).job_id;
  else session = (await request("/performance/start", data)).id;
  if (muted) await sendControl("cancel");
  else if (keepPending) await sendControl("keep");
  running = true;
  busy(true);
  if (explore && !muted) {
    el("record").hidden = false;
    el("keep").disabled = true;
  }
  await poll();
}

el("start").onclick = () => start().catch(failed);
function sendControl(action) {
  return request(flash ? "/jobs/" + session + "/" + action : "/performance/" + session, {
    action, ...(action === "update" ? {controls: controls(true)} : {}),
  });
}
el("record").onclick = async () => {
  try {
    await sendControl("record");
    el("record").hidden = true;
    el("keep").disabled = false;
  } catch (e) { message(e); }
};
for (const action of ["keep", "cancel", "update"])
  el(action).onclick = () => {
    if (action === "cancel") {
      silenceMonitor();
      el("record").hidden = true;
      el("keep").disabled = el("cancel").disabled = true;
    }
    if (action === "keep") {
      keepPending = true;
      el("keep").disabled = true;
    }
    if (session) sendControl(action).catch(message);
  };
