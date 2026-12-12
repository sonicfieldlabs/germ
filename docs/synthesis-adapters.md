# Local synthesis adapters

The `synthesis` provider uses the same `/generate`, `/jobs/submit`, cancellation,
shutdown, metadata, library, Akousmata retention and negotiated MASA generation
sidecars as the existing providers. It runs local CPU DSP without model weights.
Its prompt is an attributed description, not a text-conditioning model input.
Choose an explicit adapter as `model` and supply its parameters in
`source.synthesis`. Linked `/akousma/derivation/generate` also accepts
`execution.synthesis` when `execution.provider` is `synthesis`.

All adapters require one output, duration 0.1–30 seconds, and finish or time out
within a 30-second render budget. Python rendering checks cancellation every
1,024 samples; the existing Node granular supervisor checks every 10 ms. These
are cooperative checks, not real-time guarantees. The common queue bounds
concurrency. A cancelled job cannot later become completed; settled lifecycle
receipts survive runtime eviction and restart. Interrupted uncompleted jobs are
not replayed automatically. The owner can inspect retained artifacts and submit
a new explicit job. Forced process termination can still leave incomplete files.

| Adapter | Declared parameters and semantics |
| --- | --- |
| `additive` | `frequency` 40–4,000 Hz (default 220), `gain` 0–1 (0.2), `partials` 1–32 amplitudes each 0–1 (default `[1]`). Sum normalized by at least 1; requested harmonics reaching Nyquist are refused. |
| `physical-string` | `frequency` and `gain` as above, `decay` 0.8–0.999, `brightness` 0–1 and `pluck_position` 0.02–0.98. A fractional delay compensates for the averaging filter. Damping remains frequency dependent. |
| `sample` | Owned or allowlisted [WAV](audio-interchange.md) with `input_audio_path` and matching `source_sha256`, optional `gain` and boolean `loop`. Up to 12 MiB and 30 seconds, mono or stereo, 8–192 kHz. The adapter preserves channels, uses band-limited conversion across clocks, and trims or zero-pads to duration. Loop repeats the converted frames and can expose a discontinuity at the join. |
| `wavetable` | Existing `wavetable_id`, `table_sha256`, `position` 0–1, `frequency` and `gain`. The server and browser preserve partial phase, remove DC, cap at 64 harmonics strictly below Nyquist and blend adjacent frames linearly. |
| `granular` | Same WAV locator/hash limits, plus `parameters` in the existing Micro granulation grammar. Uses `build_processing_request`, the existing parameter adapter, Node host and the same Micro v2 kernel as the dashboard. Output duration must match the source; its rate and channel count are preserved. See the supported fixed-grain, synchronous, random-history subset in [processing-adapter.md](processing-adapter.md). Unsupported emission/selection/envelope variants remain refused. |

String, sample and wavetable use PCM16 at 44.1 kHz with a 6 ms attack and
45 ms release. These envelopes can overlap on short outputs. The spectral
adapters, including additive, use those defaults and accept explicit sample rate
and envelope settings. Filtering cannot recover harmonics already folded into
the source recording. No adapter certifies physical playback or a listening pass.

Only adapter-specific fields are accepted in `source.synthesis`. See the
signal references below and [spectral generation](spectral-generation.md)
for additional spectral controls. Diffusion steps and CFG have no effect on
procedural synthesis.

A wavetable hash is `server.processing_adapter.digest` of
`{"metadata": table["metadata"], "frames": table["frames"]}`, where `table` comes
from `server.wavetable.load_wavetable`. Filesystem Path objects returned by that
loader are excluded. Sources are checked again before output publication. Sample
rendering uses the same byte snapshot that was hashed.

Example through the existing endpoint:

```json
{
  "provider": "synthesis", "model": "additive",
  "prompt": "A synthetic two-partial tone", "duration": 1,
  "seed": 42, "batch_size": 1,
  "source": {"synthesis": {"frequency": 330, "partials": [1, 0.3]}},
  "masa_contracts": ["masa/0.2.0"], "remember_to_akousmata": true
}
```

Existing owner settings govern sidecar/record retention. `germ:synthesis` in the
MASA generation receipt retains requested/effective parameters, the actual seed,
source hash, engine source hash, relevant shared DSP hash and Python runtime.
Source locators are retained in requested parameters; declared canonical parents
continue through the existing derivation/record paths. This generation receipt
does not pretend to execute a separately supplied MASA processing authorization.
For that contract use the existing owner-only [processing adapter](processing-adapter.md).
Seeded byte repeatability is scoped to the recorded runtime and engine versions.

Validation uses actual synthetic WAV rendering, actual retained table conversion,
seeded reruns, canonical offline MASA validation, source/bounds refusal and active
cancellation. It establishes local DSP and record behavior, not aesthetic quality,
model listening, native-window behavior or physical-device playback.

## Signal references

For a two-frame scan at 44.1 kHz the numerical browser preview and Python
bank must agree within 0.000002 full scale before quantization. The test
also verifies the live PeriodicWave sine and cosine coefficients. A hardware
render can differ due to Web Audio filtering, automation cadence, detune and
note-off. The file includes its release inside the requested length.

Pulse uses the cosine series of a centered pulse without DC. Additive accepts
independent `frequencies` and matching `end_partials` for linear amplitude
changes. Chirp accepts `trajectory` of `linear` or `log`. Band noise supports
`uniform` or `log` frequency distribution. FM uses bounded sidebands and reports
the upper margin to Nyquist. Parameter audification supports optional
`smoothing_ms` from 0 to 5000, carried continuously across render chunks.

Control keeps Hz, pitch confidence, BPM and twelve chroma energy fractions
alongside the normalized routes. RMS is sample energy relative to full scale.
The mono flag requires at least a quarter of original mean power after folding
down. Library and candidate brightness use up to sixteen distributed windows.
Similarity, cleanliness and loopability remain estimates. In Time, swing delays
the offbeat by up to half the snap interval, with each grid pair ending on time.
