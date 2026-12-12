import { encodeWavBlob } from "./audio_engine.js?v=20261212-g6";

// Keep conversion, interleaving and dither off the rendering and UI threads.
self.onmessage = ({ data }) => {
  const { pcm, count, sequence, sampleRate, bitDepth } = data;
  const channels = [pcm.subarray(0, count), pcm.subarray(8192, 8192 + count)];
  const wav = encodeWavBlob(channels, sampleRate, { bitDepth, dither: bitDepth !== "float32" });
  const payload = wav.slice(bitDepth === "float32" ? 56 : 44);
  self.postMessage({ pcm, count, sequence, payload }, [pcm.buffer]);
};
self.postMessage({ ready: true });
