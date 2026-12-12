# germ Micro / Matter Architecture

germ reframes the app as an open-source modular environment for generative
microsound, audio-to-control, and sound matter experimentation.

Germinator remains the legacy/internal engine name. The public product name and UI
language are `germ`.

## Concept

The old plant metaphor remains useful for compatibility terms like `germinator_mode`,
but the product model now centers on sound as living matter:

- grains as cells
- samples as cultures
- LoRAs as strains
- modules as organelles
- routing as metabolism
- modulation as signal exchange
- lineage as genetic memory
- CV/MIDI/OSC as external nervous systems

## Scales

| Scale | Unit | Current surfaces |
| --- | --- | --- |
| Micro | grain / cell / quanta | Grain Culture, Cell Splitter, Quanta, Microscope |
| Meso | colony / tissue / swarm | Particle Engine, Swarm, Colony, Spectral Tissue |
| Macro | organism / culture / graph | Canvas, Controllers, Genetic Matrix, Candidate Ecology |

## Implemented UI Modules

The Micro palette and Micro panel add these canvas modules through the existing FX
node system:

- Grain Culture
- Particle Engine
- Cell Splitter
- Swarm
- Colony
- Membrane
- Metabolism
- Spectral Tissue
- Quanta
- Microscope
- Incubator
- Matter Analysis
- Cosmoaudition Matter Modulator

These modules are intentionally additive. They reuse the existing canvas graph,
semantic FX metadata, realtime audition chain, modulation targets, and lineage
surfaces. They do not replace current generation, editing, library, control, or
metadata flows.

Matter Analysis is deliberately adjacent to Microscope rather than a
replacement for it. Microscope remains a compositional Micro module. Matter
Analysis writes a reusable research artifact with explicit epistemic states:

- `measured` for bounded PCM-derived descriptors
- `inferred` for reversible morphology labels derived from measurements
- `unavailable` when the source or method cannot support a value

It does not create heard claims; those remain in Oída's listening boundary.

## Cosmoaudition category

The dashboard has a dedicated Cosmoaudition category. Its modules are additive
to the existing Sources, Genetic, Time, Effects, Modulators, and Microsound
categories:

| Module | Role |
| --- | --- |
| Observation Source | Reads one bounded local snapshot. |
| Cosmic Field | Selects `cosmos` observations. |
| Earth Field | Selects atmospheric and geological observations. |
| Hydrosphere Field | Selects marine and hydrological observations. |
| Biosphere Field | Selects biosphere observations. |
| Human–Machine Field | Selects human and machine observations. |
| Relational Index | Composes available normalized relations. |
| Event Pulsar | Projects attributed event observations into trigger values. |
| Mapping Loom | Executes an authored mapping and explicit missing-data policy. |
| Semantic Field | Relates a normalized value to attributed descriptive context. |
| Uncertainty Field | Makes confidence, staleness, and source error available as control. |
| Observation Archive | Replays a bounded local observation with provenance. |
| Matter Modulator | Samples a selected observation to steer grain pitch and source position. |

GERM connects only to the separate Cosmoaudition System on an explicit HTTP
loopback URL. It accepts no redirects, proxies only allowlisted routes, ignores
environment proxies, and caps the response body. The allowlist covers
`/health`, `/api/sources`, `/api/signals`, `/api/snapshot`, `/api/snapshot/masa`,
`/api/modulation`, and `/api/frame`. `/api/stream` is deliberately excluded:
it is Server-Sent Events, and this bridge is a bounded request/response client
that reads a complete body and closes.

A modulation frame is verified against the contract it claims before it is
read. GERM prefers `cosmo/modulation/v0.2`, validates its
`cosmo/signal-catalog/v0.2` reference and per-signal normalization, and retains
explicit v0.1 compatibility. `GET /cosmoaudition/frame`
resolves one frame into GERM routes using its `controls`, never the bare
`values` map that exists for transports carrying only numbers. Using that map
would turn a skipped route into a real zero. Withheld routes and emitted
absences travel in the response instead of disappearing from it. Provider
credentials and astronomical, geological, weather, biosphere, human, or
machine APIs remain on the Cosmoaudition side of the boundary.

An observation is not active control until it has been fetched and marked
available. Unavailable observations are skipped in generation, realtime, and
clocked routes. Mapping receipts retain signal, source, confidence, epistemic
status, temporal character, signal kind, normalization, mapping status, and
the statement that the relation is authored rather than a source-identity
claim.

## MASA processing layer

MASA 0.2.0 carries the granular and spectral vocabulary as a protocol layer, so
a Micro module can state what it wants done to matter without naming a DSP
engine. Each module declares one operation:

| Module | MASA operation |
| --- | --- |
| Grain Culture, Particle Engine, Quanta | `matter.granulate` |
| Cell Splitter, Colony | `matter.fragment` |
| Spectral Tissue, Membrane | `matter.extract` |
| Microscope | `matter.reduce` |
| Metabolism | `matter.timestretch` |
| Swarm | `matter.pitchshift` |

These defaults describe MASA processing requests. For example, a Quanta
request specifies 1–10 ms grains. The Chamber has its own adjustable controls
and a separate rendering path described below.

`GET /micro/processing-operations` reports the mapping. `POST
/micro/processing-request` builds a portable `masa-processing-request`, merging
operation floor, module character, and authored parameters in that order so a
partial override cannot drop a sibling the contract still requires.

A processing request is an intention, not a receipt. It carries no `$schema`
member, because the request schema declares none and forbids what it does not
declare. It asserts nothing about what was rendered, and nothing about what was
heard — audition remains outside this boundary.

## Persisted Control Contracts

Two backend contracts now make the conceptual layer reusable outside the dashboard:

- Strain registry: `GET /strains`, `POST /strains`, `DELETE /strains/{id}`, and
  `POST /strains/load` persist LoRA-style strain cards in `output/strains/`.
- Micro/Matter profiles: `POST /micro/matter-profile` analyzes a saved WAV and
  writes a `micro_matter_profile` artifact under `output/micro/` with grain density,
  cell count, transient cells, quanta rate, spectral tissue, and module suggestions.
- Matter Analysis: `POST /matter/analyze` (also
  `POST /micro/matter-analysis`) writes a `matter_analysis` artifact under
  `output/micro/` and an optional MASA analysis sidecar under `output/masa/`.
- Cosmoaudition bridge: `/cosmoaudition/*` exposes bounded status, source,
  signal catalog, snapshot, mapping, and local archive contracts without copying provider
  acquisition into GERM.
- MASA sidecars: every successful committed generation can write a MASA 0.2
  interoperability record under `output/masa/`. Sidecar failure is annotated
  but cannot invalidate audio, metadata, Sonic Lineage, Oída, or Akousmata.

The control genetic graph reads these artifacts and links sounds to strain,
micro-module, and micro-profile nodes. That keeps the new layer integrated with
lineage instead of leaving it as disconnected UI state.

## Safety / Compatibility

- Existing launch scripts, environment variables, localStorage keys, and
  `germinator_mode` metadata remain stable for existing users and clients.
- New metadata uses `app: "germ"` plus `legacy_app: "Germinator"`.
- OSC defaults now use `/germ/...`, but old `/germinator/...` addresses are still
  valid user-provided addresses.
- Physical CV output remains disabled unless a future calibrated bridge explicitly
  opts in.

## Micro v2

Add a Micro effect to a Chamber sound. New effects use v2. An unversioned
saved effect opens in v1 for live playback. **Use v2** switches that instance
and fills missing defaults. **Use v1** switches back. The session stores the
version, parameters and routing. Both versions guard against reading beyond
valid grain history, so an old patch that crossed that boundary can sound
different. V1 retains its fallback texture without AudioWorklet. V2 passes
the original signal through when live processing is unavailable.

| Processor | What to try |
| --- | --- |
| Granular | Set the lookback, scatter, level and window independently. The grain clock runs at 4–120 Hz. |
| Particle Engine | Move a particle across the stereo field with Motion. Spray sets the starting spread. Jitter varies emission intervals and source positions independently of pitch scatter. |
| Swarm | Balance attraction against repulsion. Eight interacting positions and velocities drive pitch, pan and lookback. |
| Quanta | Set the event rate directly in Hz. Width controls a Gaussian window from 1 to 180 ms. Carrier and Scatter shape the modulation inside it. |
| Grain Culture | Choose brightness and transient bias to search the recent audio by spectral centroid and flux. |
| Cell Splitter | Set the onset threshold and minimum spacing. Each hit starts a slice of that length. Keep attacks preserves the initial transient. |
| Colony | Specify up to twelve groups of similar windows. Affinity favors the active family and Drift changes how often the engine switches. |
| Microscope | Zoom into a selected window and bias selection toward transients or partials. The display shows stereo peaks, the strongest spectral peak in Hz and flux. |
| Spectral Tissue | Raise Freeze to hold the first energetic frame with continuing phase. Return to zero to release it. Smear spreads energy over neighboring bins and Mask attenuates weak bins. |
| Membrane | Adjust permeability and cutoff across twelve bands. Reject attenuates weak components relative to recent band activity. |
| Metabolism | Shape amplitude with the smoothed envelope. In Audio to Control, choose the Metabolism envelope or onset and select this node to drive a live target. A bypassed or inactive source releases the route. |
| Incubator | Set the generation target, mutation and time scale. Eight individuals exchange duration, lookback and pitch. The seed repeats the population sequence. |
| Matter Modulator | Select a Cosmoaudition modulator or Base only. Rate sets the sampling clock. Smoothing controls transitions. Unavailable, errored, future or expired observations return to base. Zero is a valid value. |

Grain history spans three seconds. Selection uses up to 512 recent analysis
windows per instance. A full voice pool skips new grains and reports the count.
A live start uses only available history and can limit initial upward pitch.
At 48 kHz the two spectral processors use a 1,024-frame window and a 256-frame
hop. The wet path is delayed by one window. Cell Splitter looks back one
analysis hop (127 frames of wet delay at 48 kHz). Dry signals are immediate.
Stopping releases frozen audio and a new playback starts a fresh clock.

### Local Render

**Render** makes a new stereo float32 WAV on the canvas from the full decoded
source and this one effect. It snapshots the current controls, including live
modulation. Other effects, the mixer, region selection and later automation
are excluded. A selected observation must be less than 60 seconds old and
expires on the render clock. No external data is fetched by the render worker.
The child stores its parent, version, settings and render statistics.

The worker accepts mono or stereo up to 120 seconds and 16 million samples
after stereo expansion. It primes grain history from the end of the source,
compensates for spectral and onset analysis delay and trims tails to the
source duration. These boundary conditions can differ from live playback.
Use a fresh region extract for longer sources. Matter Analysis and the
[bounded MASA adapter](processing-adapter.md) remain separate operations.
