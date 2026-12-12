// Sparse additive synthesis. Compute brightness and phase increments once per column.
self.onmessage = ({ data: { pixels, cols, bins, sampleRate, frameCount } }) => {
  const output = new Float32Array(frameCount);
  const phases = new Float64Array(bins);
  const steps = phases.map((_, b) => 2 * Math.PI * 48 * 250 ** (b / (bins - 1)) / sampleRate);
  for (let col = 0; col < cols; ++col) {
    const start = Math.round(col * frameCount / cols);
    const end = Math.round((col + 1) * frameCount / cols);
    for (let bin = 0; bin < bins; ++bin) {
      const k = ((bins - bin - 1) * cols + col) * 4;
      const amplitude = Math.max(0, (pixels[k]+pixels[k+1]+pixels[k+2])/765-.08) ** 1.9;
      if (amplitude <= .002) continue;
      const step = steps[bin];
      let phase = phases[bin];
      for (let i = start; i < end; ++i) output[i] += amplitude * Math.sin(phase += step);
      phases[bin] = phase % (2*Math.PI);
    }
    for (let i = start; i < end; ++i) output[i] *= Math.sin(Math.PI*(i-start)/(end-start))/9;
  }
  let peak = 0;
  for (const value of output) peak = Math.max(peak,Math.abs(value));
  if (peak > .82) for (let i = 0; i < frameCount; ++i) output[i] *= .82/peak;
  self.postMessage(output,[output.buffer]);
};
