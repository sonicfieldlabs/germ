// Bounded offline host for the same processor and WAV encoder used by the dashboard.
import fs from 'node:fs';
import { pathToFileURL } from 'node:url';

const [mode, configPath] = process.argv.slice(2);
const config = JSON.parse(fs.readFileSync(configPath, 'utf8'));
if (mode === 'validate') {
  const validator = await import(pathToFileURL(config.validator));
  const result = config.kind === 'record'
    ? validator.validateMatterRecord(config.value)
    : config.kind === 'receipt'
      ? validator.validateOperationReceipt(config.value)
      : validator.validateDocument('processingRequest', config.value);
  process.stdout.write(JSON.stringify(result));
  process.exit(result.valid ? 0 : 2);
}
if (mode !== 'render') throw new Error('unsupported engine mode');
const { encodeWavBlob } = await import('../dashboard/static/audio_engine.js');
const { renderMicro } = await import('../dashboard/static/micro_dsp.js');
const pcm = fs.readFileSync(config.input);
const channels = config.channels;
const frames = pcm.length / (channels * 4);
if (!Number.isInteger(frames) || !frames) throw new Error('invalid float32 frame data');
const input = Array.from({length:channels}, () => new Float32Array(frames));
for (let i = 0; i < frames; ++i) {
  for (let c = 0; c < channels; ++c) input[c][i] = pcm.readFloatLE((i * channels + c) * 4);
}
const { output, receipt } = renderMicro(input, config.sampleRate, {
  ...config.params, type: "granular", seed: config.seed, mix: 1,
});
if (!receipt.emitted) throw new Error('No grains were emitted');
const blob = encodeWavBlob(output, config.sampleRate, { bitDepth: 16, dither: false, legacyPCM16: true });
const bytes = Buffer.from(await blob.arrayBuffer());
if (receipt.sourcePeak && !bytes.subarray(44).some(value => value !== 0)) throw new Error('Silent PCM output');
fs.writeFileSync(config.output, bytes, { flag: 'wx' });
