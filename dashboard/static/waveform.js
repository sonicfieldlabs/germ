// Transfer only a copy of the selected channel. Detaching an AudioBuffer's
// backing store would corrupt playback. Queue references, one copy in flight.
import { analyze } from "./waveform_dsp.js";

let worker;
let unavailable = false;
let tail = Promise.resolve();

function compute(data, options) {
  if (unavailable || typeof Worker === "undefined") return analyze(data, options);
  return new Promise(resolve => {
    let timer;
    function finish(value) {
      clearTimeout(timer);
      if (worker) worker.onmessage = worker.onerror = worker.onmessageerror = null;
      resolve(value);
    }
    function fallback() {
      worker?.terminate();
      worker = null;
      unavailable = true;
      finish(analyze(data, options));
    }
    try {
      worker ??= new Worker(new URL("./waveform_worker.js", import.meta.url), { type: "module" });
      worker.onmessage = event => finish(event.data);
      worker.onerror = worker.onmessageerror = fallback;
      timer = setTimeout(fallback, 10000);
      const copy = data.slice();
      worker.postMessage({ data: copy, options }, [copy.buffer]);
    } catch {
      fallback();
    }
  });
}

export function waveform(buffer, options, current = () => true) {
  const job = tail.then(() => {
    if (!current()) return null;
    const data = buffer.getChannelData(0);
    const start = Math.max(0, Math.floor((options.start ?? 0) * buffer.sampleRate));
    const end = options.end == null ? data.length : Math.max(start + 1, Math.ceil(options.end * buffer.sampleRate));
    return compute(data.subarray(start, end), options);
  });
  tail = job.catch(() => {});
  return job;
}
