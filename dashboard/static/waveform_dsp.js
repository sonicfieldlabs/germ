// Both the worker and the compatibility path use the same DSP.
export function analyze(data, { columns, spectrum, width, isDark, mini }) {
  const result = spectrum ? spectrogram(data, width, isDark, mini) : {};
  if (columns) {
    const peaks = new Float32Array(columns * 2);
    let peak = 0;
    for (let x = 0; x < columns; x++) {
      // Partition by endpoints so the last partial column includes the tail.
      const begin = Math.floor(x * data.length / columns);
      const end = Math.max(begin + 1, Math.floor((x + 1) * data.length / columns));
      let lo = data[begin] || 0;
      let hi = lo;
      for (let i = begin + 1; i < end; i++) {
        lo = Math.min(lo, data[i]);
        hi = Math.max(hi, data[i]);
      }
      peaks[2 * x] = lo;
      peaks[2 * x + 1] = hi;
      peak = Math.max(peak, hi, -lo);
    }
    Object.assign(result, { peaks, peak });
  }
  return result;
}

function spectrogram(data, w, isDark, mini) {
  const fftSize = Math.max(64, Math.min(mini ? 256 : 512, 2 ** Math.floor(Math.log2(Math.max(64, data.length)))));
  const bins = fftSize / 2;
  const cols = Math.max(1, Math.min(mini ? 220 : 360, Math.floor(w), Math.floor(data.length / Math.max(1, fftSize / (mini ? 4 : 5)))));
  const hopSize = cols > 1 ? Math.max(1, Math.floor((data.length - fftSize) / (cols - 1))) : fftSize;
  const pixels = new Uint8ClampedArray(cols * bins * 4);
  const rowEnergy = new Float32Array(bins);
  const re = new Float32Array(fftSize);
  const im = new Float32Array(fftSize);

  const window = Float32Array.from({ length: fftSize }, (_, i) =>
    0.5 - 0.5 * Math.cos((2 * Math.PI * i) / (fftSize - 1)));

  function fftFrame(offset) {
    re.fill(0);
    im.fill(0);
    for (let i = 0; i < fftSize; i += 1) {
      const sample = data[offset + i] || 0;
      re[i] = sample * window[i];
    }
    for (let i = 1, j = 0; i < fftSize; i += 1) {
      let bit = fftSize >> 1;
      for (; j & bit; bit >>= 1) j ^= bit;
      j ^= bit;
      if (i < j) {
        const tr = re[i];
        re[i] = re[j];
        re[j] = tr;
      }
    }
    for (let len = 2; len <= fftSize; len <<= 1) {
      const angle = (-2 * Math.PI) / len;
      const wLenR = Math.cos(angle);
      const wLenI = Math.sin(angle);
      for (let i = 0; i < fftSize; i += len) {
        let wr = 1;
        let wi = 0;
        const half = len >> 1;
        for (let j = 0; j < half; j += 1) {
          const uR = re[i + j];
          const uI = im[i + j];
          const vR = re[i + j + half] * wr - im[i + j + half] * wi;
          const vI = re[i + j + half] * wi + im[i + j + half] * wr;
          re[i + j] = uR + vR;
          im[i + j] = uI + vI;
          re[i + j + half] = uR - vR;
          im[i + j + half] = uI - vI;
          const nextWr = wr * wLenR - wi * wLenI;
          wi = wr * wLenI + wi * wLenR;
          wr = nextWr;
        }
      }
    }
  }

  for (let col = 0; col < cols; col += 1) {
    const offset = Math.max(0, Math.min(Math.max(0, data.length - fftSize), col * hopSize));
    fftFrame(offset);
    for (let row = 0; row < bins; row += 1) {
      const normalized = 1 - row / Math.max(1, bins - 1);
      const bin = Math.min(bins - 1, Math.floor((bins - 1) * normalized * normalized));
      const mag = Math.sqrt(re[bin] * re[bin] + im[bin] * im[bin]) / fftSize;
      const energy = Math.max(0, Math.min(1, (20 * Math.log10(mag + 1e-7) + 84) / (mini ? 58 : 56)));
      const v = Math.pow(energy, mini ? 0.72 : 0.68);
      const idx = (row * cols + col) * 4;
      rowEnergy[row] = Math.max(rowEnergy[row], energy);
      if (mini && isDark) {
        pixels[idx] = Math.round(18 + 110 * v);
        pixels[idx + 1] = Math.round(22 + 166 * v);
        pixels[idx + 2] = Math.round(20 + 124 * v);
      } else if (mini) {
        pixels[idx] = Math.round(248 - 178 * v + 34 * Math.max(0, v - 0.76));
        pixels[idx + 1] = Math.round(248 - 86 * v);
        pixels[idx + 2] = Math.round(244 - 164 * v);
      } else if (isDark) {
        pixels[idx] = Math.round(18 + 118 * v);
        pixels[idx + 1] = Math.round(24 + 154 * v);
        pixels[idx + 2] = Math.round(22 + 114 * v);
      } else {
        pixels[idx] = Math.round(250 - 176 * v);
        pixels[idx + 1] = Math.round(250 - 92 * v);
        pixels[idx + 2] = Math.round(246 - 160 * v);
      }
      pixels[idx + 3] = 255;
    }
  }
  const maxEnergy = Math.max(...rowEnergy);
  let cropTop = 0;
  let cropBottom = bins - 1;
  if (maxEnergy > 0.04) {
    const threshold = Math.max(0.035, maxEnergy * (mini ? 0.16 : 0.14));
    while (cropTop < cropBottom && rowEnergy[cropTop] < threshold) cropTop += 1;
    while (cropBottom > cropTop && rowEnergy[cropBottom] < threshold) cropBottom -= 1;
    const pad = Math.max(4, Math.round((cropBottom - cropTop + 1) * (mini ? 0.22 : 0.18)));
    cropTop = Math.max(0, cropTop - pad);
    cropBottom = Math.min(bins - 1, cropBottom + pad);
  } else if (mini) {
    cropTop = Math.round(bins * 0.08);
    cropBottom = Math.round(bins * 0.84);
  }
  return { pixels, cols, bins, cropTop, cropBottom };
}
