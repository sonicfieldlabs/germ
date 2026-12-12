# WAV interchange

Import keeps an original WAV byte for byte. Time, Audio Tools, Listener, Control,
Micro, Matter Analysis, wavetable extraction, sample synthesis, granular processing
and Room accept integer PCM at 16, 24 or 32 bits and IEEE float at 32 or 64 bits.
The shared reader also accepts legacy unsigned 8-bit PCM. It validates RIFF/WAVE
or WAVE_FORMAT_EXTENSIBLE framing, duration, alignment and finite samples within
float32 range. Compressed WAV, RF64 and non-WAV input need their own compatible
provider. Uploading a non-WAV recording does not transcode it.

## Editing and export

Use [the audio tools API](api_reference.md#post-audio-toolsoperate) to convert
explicitly. Ordinary edits keep the source subtype. Choose `FLOAT` for an
intermediate file with headroom, or `DOUBLE` to retain greater precision. Integer
export rounds to the nearest code and saturates at the available rails. The
shared writer applies reproducible triangular dither when reducing source
precision to integer PCM, leaving digital zeros untouched. A duplicate preserves
the whole file. Freshly encoded derivatives carry audio samples and GERM metadata.
Container tags and speaker masks stay with the original.

| Path | Channel policy and clocks |
| --- | --- |
| Audio Tools | Up to 32 channels in file order. Explicit mono uses the arithmetic mean. A single channel can be duplicated to stereo. Larger layouts require an explicit mono mixdown before stereo expansion. |
| Time | Mono feeds both channels. Stereo is preserved before pan and gain. Inputs automatically follow the 44.1 kHz clock. Output remains stereo PCM16 by default. Rubber Band or the dashboard’s built-in fallback preserves pitch-event length. Legacy API calls use varispeed if Rubber Band is missing. |
| Listener | Up to eight channels. Peak, RMS, clip fraction, crossings and boundary differences are measured across channels. |
| Control and Micro | Mono or stereo energy. Pitch uses the stronger channel in each window. |
| Matter Analysis | Mono or stereo. Amplitude and boundary differences use all channels. Temporal and spectral descriptors use the channel with greatest sampled energy, recorded with a zero-based index. |
| Wavetable and sample | Average channels before mono processing. Opposite polarities can cancel. Wavetable frame interpolation is independent of audio clock conversion. |
| Granular and Room | Float32 processing input. Deterministic PCM16 output with the existing quantization policy. The processing adapter requires a matching source hash and grant. Room still requires mono and an admitted clock. |
| Browser | Canvas, Microcosmos and recorder share an encoder. WAV capture defaults to dithered PCM16 at the browser clock. Local audio also offers PCM24 and float32. Reverse previews use float32. The offline encoder also supports PCM32. |
| Instruments and Deriva | Input converts to the codec clock where required. Takes remain stereo PCM16 at 48 kHz. External worker profiles must bind the new worker and `rate_conversion.py` via their file hashes and `converter_sha256` in the evaluation. Requalify affected profiles before reuse. |

The NumPy converter uses a phase-aligned, zero-extended Kaiser-windowed sinc
filter with beta 10, cutoff at 95% of the lower Nyquist rate, and 72 taps of
support on either side at the lower clock. Output length rounds up to a frame.
The sample synthesizer keeps its own excerpt taper, frame truncation and peak
normalization. Different clocks change edge samples and attenuate frequencies
near and above the new Nyquist limit. Equal clocks bypass the filter. Ratios
above 64 or with either reduced factor above 8192 are rejected.

Block processing limits temporary allocations. Random-access edits and mixing
still hold decoded buffers in memory. Each shared decoded or converted buffer
is limited to 384 MiB in float64 units. Time limits cached sources and pitch
variants together to 512 MiB in addition to its output mix. Input file limits,
duration caps, authorization, model-specific formats and memory restrictions
still apply. Listener reads in blocks. A large high-resolution export can exceed
the configured input size for a later operation.

## Dashboard transport and recording

Sync waits for playable Chamber buffers, then schedules a shared start frame
on the playback context. Sources over 120 seconds and sources outside the
192 MiB group estimate stream with approximate timing. Load waveform and
reverse playback can still decode an entire file. A fixed-rate linked clip
can be scheduled ahead once decoded. Rate changes and late loads fall back
to the end event. Pitch remains coupled to speed during live playback.

Panic stops playback and pending starts. Recording continues until stopped.
The existing 15-minute playback grant still applies. Locking playback stops
the active transport and requests a final recording flush.

Choose a WAV format in Local audio before starting a master, microphone or
Dish take. A recorder uses twelve transferable batches of 8,192 stereo frames.
The encoder seals parts at one minute or 32 MiB of PCM, whichever comes first.
Earlier parts stay in this browser under Local audio. The last part follows the
usual source import. Join parts by take ID and ascending part number. Their
frame offsets are relative to the beginning of the take. Download the local
files before clearing site data.

A complete take requires matching batch sequence and frame totals at stop.
Timeout, overflow and storage errors end capture with an incomplete status.
Recovery can include sealed parts and the verified prefix of the current part.
If a tab closes abruptly, an unsealed part can be lost. Compressed fallback
uses the browser's MediaRecorder, requests stop after five minutes or 80 MiB,
and cannot confirm a lossless frame count.

## Checking a derivative

Inspect `audio_io` in the output metadata for source and output SHA-256,
subtype, sample rate, channel count and frames. A converted file records the
channel mapping and resampler. Shared exports report writer gain, dither and
the count of samples outside the integer range before dither and rounding.
Time records each source separately under `time_render.sources`. Processing
adapters, Harvest and Instruments keep their own receipts with source hashes
and format information. These records describe the digital signals and
transformations. They do not establish perceived quality or listening approval.
