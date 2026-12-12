import { ensureWorklets, wavHeader } from "./audio_engine.js?v=20261212-g6";

export async function openRecorder(context, source, options) {
  if (typeof Worker === "undefined" || !await ensureWorklets(context)) return null;
  let worker, tap;
  try {
    worker = new Worker(new URL("./capture_worker.js?v=20261212-g6", import.meta.url), { type: "module" });
    await new Promise((resolve, reject) => {
      const timer = setTimeout(reject, 5000);
      worker.onerror = () => { clearTimeout(timer); reject(); };
      worker.onmessage = e => { if (e.data.ready) { clearTimeout(timer); resolve(); } };
    });
    tap = new AudioWorkletNode(context, "germ-recorder", {
      numberOfInputs: 1, numberOfOutputs: 1, outputChannelCount: [1],
      channelCount: 2, channelCountMode: "explicit", channelInterpretation: "speakers",
    });
    return captureSession(context, source, tap, worker, options);
  } catch {
    worker?.terminate();
    tap?.port.close();
    return null;
  }
}

// Twelve recyclable batches bound the entire queue, including writes to local
// storage. Seal earlier parts before accepting more data. Only the last part
// goes through the usual import path, with the frame count of the entire take.
export function captureSession(context, source, tap, worker, {
  bitDepth, savePart, onFailure, timeout = 5000,
}) {
  const sampleRate = context.sampleRate;
  const stride = bitDepth === "float32" ? 8 : bitDepth / 4;
  const partLimit = Math.min(60 * sampleRate, Math.floor(32 * 1024 * 1024 / stride));
  const take = crypto.randomUUID();
  let frames = 0, sequence = 0, received = 0, encoded = 0, partFrames = 0, part = 1;
  const pending = new Map();
  let payloads = [], ack, timer, stopping = false, done = false, started = false;
  let writes = Promise.resolve();
  let resolve, reject;
  const result = new Promise((yes, no) => { resolve = yes; reject = no; });
  result.catch(() => {}); // Failures may precede the caller's stop request.

  function disconnect() {
    done = true;
    clearTimeout(timer);
    try { source.disconnect(tap); } catch {}
    tap.disconnect();
    tap.port.close();
    worker.terminate();
  }
  function seal(complete) {
    const blob = new Blob([wavHeader(2, partFrames, sampleRate, bitDepth), ...payloads], { type: "audio/wav" });
    const info = { take, part, frames: partFrames, sampleRate, bitDepth, complete, offset: encoded - partFrames };
    if (complete) info.totalFrames = encoded;
    return { blob, info };
  }
  function fail(reason) {
    if (done) return;
    try { tap.port.postMessage({ type: "abort" }); } catch {}
    disconnect();
    const error = new Error("Incomplete recording. " + (reason?.message || reason));
    reject(error);
    if (!stopping) onFailure();
    // Earlier sealed parts already exist. Rescue only the contiguous prefix.
    if (partFrames) savePart(seal(false), true).catch(() => {});
  }
  function finish() {
    if (!ack || done || encoded !== frames || received !== sequence) return;
    if (!frames) return fail("No frames received.");
    disconnect();
    resolve(seal(true));
  }
  tap.onprocessorerror = () => fail("Audio processor failed.");
  worker.onerror = () => fail("WAV encoder failed.");
  tap.port.onmessageerror = worker.onmessageerror = () => fail("Capture transfer failed.");
  tap.port.onmessage = ({ data }) => {
    if (done) return;
    if (data.type === "overflow") return fail("Storage or encoder fell behind.");
    if (data.type === "stopped") {
      if (!stopping || ack || data.frames !== frames || data.sequence !== sequence) return fail("Frame count mismatch.");
      ack = data;
      finish();
      return;
    }
    if (ack || data.type !== "pcm" || data.sequence !== sequence || !Number.isInteger(data.count) ||
        data.count < 1 || data.count > 8192 || data.pcm?.length !== 16384) return fail("Missing or invalid PCM batch.");
    pending.set(sequence++, data.count);
    frames += data.count;
    try { worker.postMessage({ ...data, bitDepth, sampleRate }, [data.pcm.buffer]); }
    catch (error) { fail(error); }
  };
  worker.onmessage = ({ data }) => {
    writes = writes.then(async () => {
      if (done) return;
      const { sequence: index, pcm, count, payload } = data;
      if (index !== received || pending.get(index) !== count || payload.size !== stride * count ||
          encoded + count > frames) return fail("Encoder batch mismatch.");
      pending.delete(index);
      ++received;
      let start = 0;
      while (start < count) {
        if (partFrames === partLimit) {
          const sealed = seal(false);
          payloads = [];
          partFrames = 0;
          await savePart(sealed, false);
          if (done) return;
          ++part;
        }
        const length = Math.min(count - start, partLimit - partFrames);
        payloads.push(!start && length === count ? payload : payload.slice(start * stride, (start + length) * stride));
        partFrames += length;
        encoded += length;
        start += length;
      }
      if (!ack) tap.port.postMessage({ type: "recycle", pcm }, [pcm.buffer]);
      finish();
    }).catch(fail);
  };
  return {
    start() {
      if (started || done || stopping) return;
      started = true;
      try {
        source.connect(tap);
        tap.connect(context.destination);
        tap.port.postMessage({ type: "start" });
      } catch (error) { disconnect(); throw error; }
    },
    stop() {
      if (!stopping && !done) {
        stopping = true;
        timer = setTimeout(() => fail("Timed out waiting for confirmed audio."), timeout);
        try { tap.port.postMessage({ type: "stop" }); } catch (error) { fail(error); }
      }
      return result;
    },
  };
}

// Compressed fallback has no worklet frame acknowledgments. Bound both runtime
// and bytes, and make an automatic stop visible to the caller.
export function boundedMediaRecorder(recorder, chunks, stop, warn) {
  const timer = setTimeout(limit, 300000);
  let size = 0, limited = false;
  function limit() {
    if (limited || recorder.state === "inactive") return;
    limited = true;
    stop();
    warn("Compressed recording reached its 5 minute or 80 MiB limit.");
  }
  recorder.addEventListener("stop", () => clearTimeout(timer), { once: true });
  recorder.addEventListener("dataavailable", event => {
    if (!event.data?.size) return;
    chunks.push(event.data);
    size += event.data.size;
    if (size >= 80 * 1024 * 1024) limit();
  });
  try { recorder.start(250); } catch (error) { clearTimeout(timer); throw error; }
}
