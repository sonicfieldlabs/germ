import { renderMicro } from "./micro_dsp.js?v=20261212-g6";
import { encodeWavBlob } from "./audio_engine.js?v=20261212-g6";

self.onmessage = ({ data }) => {
  try {
    const { channels, rate, options } = data;
    const { output, receipt } = renderMicro(channels, rate, options);
    const blob = encodeWavBlob(output, rate, { bitDepth: "float32", dither: false });
    self.postMessage({ blob, receipt });
  } catch (error) {
    self.postMessage({ error: error.message });
  }
};
