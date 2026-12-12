import { analyze } from "./waveform_dsp.js";

self.onmessage = ({ data: { data, options } }) => {
  const result = analyze(data, options);
  const transfer = [result.peaks, result.pixels].filter(Boolean).map(array => array.buffer);
  self.postMessage(result, transfer);
};
