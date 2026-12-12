import { MICRO_SPECS, microDefaults } from "./micro_dsp.js?v=20261212-g6";
import { escapeHtml } from "./ui_utils.js";

export function currentMicro(node) {
  return node?.type === "fx" && node.microVersion !== 1 && Object.hasOwn(MICRO_SPECS, node.fxType);
}

export function signalFresh(signal,mode,now=Date.now()) {
  if (!signal || signal.error || ["error","stale"].includes(signal.confidence)) return false;
  if (mode==="fixture") return true;
  const when = Date.parse(signal.timestamp);
  return mode==="live" && /(?:Z|[+-]\d\d:\d\d)$/i.test(signal.timestamp) &&
    Number.isFinite(signal.staleAfterSeconds) && when<=now &&
    now-when < signal.staleAfterSeconds*1000;
}

export function observationFor(source, now = Date.now()) {
  const c = source?.config;
  if (c?.available!==true || !Number.isFinite(c.currentValue) || ["error","stale"].includes(c.status)) return null;
  const mode = c.observationMode || c.mode || "live";
  const timestamp = c.observedAt || (!c.mode && c.generatedAt);
  const staleAfterSeconds = c.staleAfterSeconds ?? (!c.mode ? 60 : null);
  if (!signalFresh({timestamp, staleAfterSeconds, confidence:c.confidence}, mode,now)) return null;
  const time = Date.parse(timestamp || c.generatedAt);
  return {value:Math.min(1,Math.max(0,c.currentValue)),timestamp:Number.isFinite(time)?time:0,
    remainingMs:mode==="fixture" ? 60000 : time + staleAfterSeconds*1000 - now,
    signalId:c.signalId,sourceId:c.sourceId,modulatorId:source.id,mode,unit:c.signalUnit};
}

export function microTargets(node, target) {
  const entries = [];
  for (const [key, [value, min, max, , label]] of Object.entries(MICRO_SPECS[node.fxType])) {
    if (key === "seed" || typeof min !== "number") continue;
    entries.push(target(`params.${key}`, label, `micro${key}`, min, max, node.params?.[key] ?? value));
  }
  return entries;
}

export function microControls(node, sources, unavailable) {
  const id = escapeHtml(node.id);
  const legacy = node.microVersion === 1;
  const mode = `<div class="fx-mode-row">
    <button class="fx-mode" type="button" data-action="canvas-micro-version" data-node-id="${id}"
      title="Switch the processor and retain the controls">${legacy ? "Use v2" : "Use v1"}</button>
    <span class="fx-readout">${legacy ? "Legacy · live only" : unavailable ? "v2 · Render only" : "v2 · Live + render"}</span>
    </div>`;
  if (legacy) return mode;
  const params = { ...microDefaults(node.fxType), ...node.params };
  let markup = mode;
  if (node.fxType === "cosmo_matter_modulator") {
    markup += `<label class="fx-mini-slider">Observation
      <select class="canvas-fx-param" data-node-id="${id}" data-param="observationSourceId">
        <option value="">Base only</option>
        ${sources.map(s => `<option value="${escapeHtml(s.id)}" ${s.id === params.observationSourceId ? "selected" : ""}>${escapeHtml(s.config?.signalLabel || s.label || s.modulatorType)}</option>`).join("")}
      </select></label>`;
  }
  for (const [key, spec] of Object.entries(MICRO_SPECS[node.fxType])) {
    const [fallback, min, max, step] = spec, label = spec.at(-1);
    const value = params[key] ?? fallback;
    const attrs = `class="canvas-fx-param" data-node-id="${id}" data-param="${key}"`;
    if (Array.isArray(min)) {
      markup += `<label class="fx-mini-slider">${label}<select ${attrs}>${min.map(option =>
        `<option value="${option}" ${value === option ? "selected" : ""}>${option}</option>`).join("")}</select></label>`;
    } else if (min === null) {
      markup += `<label class="modulator-inline-check fx-inline-check"><input type="checkbox" ${attrs} ${value ? "checked" : ""}/> ${label}</label>`;
    } else {
      markup += `<label class="fx-mini-slider"><span>${label}${key !== "seed" ? ` <output>${escapeHtml(value)}</output>` : ""}</span>
        <input ${attrs} type="${key === "seed" ? "number" : "range"}" min="${min}" max="${max}" step="${step}" value="${escapeHtml(value)}" /></label>`;
    }
  }
  if (node.fxType === "microscope") markup += `<canvas data-micro-scope="${id}" width="480" height="80" style="width:100%;height:40px" aria-label="Selected audio window"></canvas>`;
  markup += `<div class="fx-readout" data-micro-meter="${id}">${unavailable ? "Live signal is dry" : "Render one FX on the full source"}</div>`;
  return markup;
}

export function displayMicroStatus(id, status, type) {
  const key = CSS.escape(id);
  const display = document.querySelector(`[data-micro-meter="${key}"]`);
  if (!display) return;
  if (status.scope) {
    const { bins, hz, spanMs, flux } = status.scope;
    const ctx = document.querySelector(`[data-micro-scope="${key}"]`)?.getContext("2d");
    if (ctx) {
      ctx.clearRect(0, 0, 480, 80);
      ctx.fillStyle = getComputedStyle(display).color;
      for (let i = 0; i < bins.length; i++) {
        const h = Math.min(40, bins[i] * 40);
        ctx.fillRect(i * 10, 40 - h, 8, 2 * h);
      }
    }
    display.textContent = `${spanMs.toFixed(0)} ms · ${hz.toFixed(0)} Hz · flux ${flux.toFixed(2)}`;
  } else if (type === "metabolism") {
    display.textContent = `Envelope ${status.envelope.toFixed(2)} · attack ${status.onset.toFixed(2)}`;
  } else if (type === "cosmo_matter_modulator") {
    display.textContent = status.observation == null ? "Base only · no fresh signal" : `Observation ${status.observation.toFixed(3)}`;
  } else if (status.latency && type !== "cell_splitter") {
    display.textContent = `FFT · ${status.latency} frames of wet delay`;
  } else {
    const detail = type === "incubator" ? `Gen ${status.generation}` :
      type === "colony" ? `${status.clusters} families` : status.entries ? `${status.entries} windows` : `Peak ${status.highWater}`;
    display.textContent = `${detail} · ${status.active} active · ${status.dropped} skipped`;
  }
}

export function bounceMicro(buffer, options) {
  if (buffer.numberOfChannels > 2 || buffer.duration > 120 || buffer.length * 2 > 16000000) {
    throw new Error("Micro Render accepts up to 120 seconds and 16 million mono or stereo samples. Extract a shorter region first.");
  }
  const channels = Array.from({length:2}, (_, i) => buffer.getChannelData(i % buffer.numberOfChannels).slice());
  const worker = new Worker(new URL("./micro_worker.js?v=20261212-g6", import.meta.url), { type: "module" });
  let timeout;
  return new Promise((resolve, reject) => {
    timeout = setTimeout(() => reject(new Error("Micro render timed out.")), 60000);
    worker.onerror = () => reject(new Error("Could not run the Micro render worker."));
    worker.onmessage = ({data}) => data.error ? reject(new Error(data.error)) : resolve(data);
    worker.postMessage({ channels, rate: buffer.sampleRate, options }, channels.map(channel => channel.buffer));
  }).finally(() => {
    clearTimeout(timeout);
    worker.terminate();
  });
}
