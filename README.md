# GERM

> **Public alpha · Open research release · Local-first · Open-source · Under active development**

GERM is a local cultivation environment for generative microsound. It treats
sound as material that can be generated, granulated, grafted, mutated,
listened to, and traced through lineage. A listening from Oída can become a
prompt or source in GERM; a successful render can become a descendant in
Akousmata and return to Oída for another listening.

Current source candidate: `0.10.0` (unpublished).
The latest tagged release is [0.9.0](CHANGELOG.md).
Its generator catalogue names each model's purpose (`music`, `sfx`, or `any`),
size, and recommended duration, so a listening loop can sound with Small Music
after a musical ear and Small SFX otherwise.

GERM is part of two Sonic Field Labs constellations: it cultivates within
[The Listening Stack](https://sonicfield.org/stack) and describes its material
through the [Sonic Matter Framework](#sonic-matter-framework-integration), whose
protocol boundary is MASA 0.2.0.

GERM is an independent Sonic Field Labs project. It can use Stable Audio 3
providers, but it is not an official Stability AI product.

The Listening Stack remains model-agnostic at its contracts. GERM's first
fully developed local generation path is more specific: it is designed around
Stable Audio 3 and uses its text-to-audio, audio-to-audio, inpainting,
continuation, variable-length, and LoRA primitives as material for cultivation.
The upstream code is MIT; the currently released local weights are gated and
carry separate Stability AI and component terms.

![GERM dashboard with a prompt module in the cultivation graph](docs/assets/germ-dashboard.png)

## Try It Without a Model

The default mock provider exercises the dashboard, graph, jobs, metadata,
lineage, and WAV-writing path without downloading a model:

```bash
uv sync --locked --extra dev
./launch_germ.command
```

Open `http://127.0.0.1:5178/dashboard`. The mock provider emits a test signal,
not model-generated sound, so it is safe for installation and integration
checks but not a creative quality demonstration.

## What You Can Do

- Generate or transform sound through mock, local Stable Audio 3 Python,
  Apple Silicon MLX, or opt-in Stability API providers.
- Build a modular graph across grains, cells, swarms, tissues, controls,
  effects, and a realtime Chamber.
- Use local Cosmoaudition observations as attributed modulation and event
  material through explicit mappings, archives, and missing-data policies.
- Measure spectral, temporal, spatial, and morphological properties with
  Matter Analysis while keeping measurements, inference, and unavailable
  states distinct.
- Graft, inpaint, continue, compare, mutate, record, and collect sound while
  retaining prompts, seeds, models, parameters, parents, and operations.
- Import an Oída listening as sound, prompt, or lineage and ask Oída to listen
  to a cultivated result again.
- Write a successful generation to the shared Akousmata store only when
  requested.

## Requirements

| Path | Operating system | Hardware and software |
| --- | --- | --- |
| Mock service | macOS or Linux | Python 3.11+, `uv`; CPU only; no weights |
| Stable Audio 3 Small, MLX | Apple Silicon macOS | Official `sa3` optimized tools and separately accepted Small SFX or Small Music weights |
| Stable Audio 3 Small, Python | macOS or Linux | Upstream CPU path or compatible acceleration; 8 GB minimum and 16 GB system RAM suggested |
| Stable Audio 3 Medium, Python | Linux/NVIDIA | Compatible CUDA GPU; upstream reports about 6.52 GB peak VRAM, while GERM suggests 24 GB system RAM |
| Stability API | Any service-supported system | Network access, an operator-owned account, API key, and acceptance of service terms |
| Native shell | macOS 13+ | Swift 5.9/Xcode command-line tools; the Python service still performs all audio work |

Model access, RAM or VRAM use, and generation time vary substantially by
checkpoint and provider. GERM reports provider diagnostics rather than
promising one universal hardware minimum.

## Release Guide

| Question | Where to begin |
| --- | --- |
| How does it work? | [Micro/Matter architecture](docs/germ_micro_architecture.md) and [provider design](docs/provider_design.md) |
| How does it connect? | [The Listening Stack](https://sonicfield.org/stack) and [Oída integration](docs/oida-integration.md) |
| How do I install a tested model? | [Local model setup](docs/local_setup.md) |
| Which models and licenses apply? | [Models and licensing](docs/models-and-licensing.md) |
| What is unfinished? | [Known limitations](#known-limitations) |
| How can I help? | [Contribution guide](CONTRIBUTING.md) |
| How should I cite it? | [CITATION.cff](CITATION.cff) |

## What works

- Text-to-audio generation, seed/batch variation, audio-to-audio grafting,
  inpainting, continuation, layer comparison, and source handoff.
- Mock, Stable Audio 3 Python, Stable Audio 3 MLX, and Stability API provider
  routes with readiness diagnostics and cancellable jobs.
- A browser dashboard and native macOS shell over the same FastAPI server and
  server-owned session graph.
- Realtime Chamber audio with granular and envelope-follower AudioWorklets,
  pooled trigger voices, smoothed master gain/FX updates, headroom management,
  compression, soft clipping, and WAV recording.
- [Micro v2](docs/germ_micro_architecture.md#micro-v2) with twelve live processors,
  local stereo rendering, spectral freeze, onset slicing, grain selection,
  evolving populations and audio-to-control routing. Saved v1 patches keep
  their original processor until you switch versions.
- A separate Cosmoaudition module category with cosmic, Earth, hydrosphere, biosphere,
  human-machine, relational, event, semantic, uncertainty, archive, mapping,
  and matter-processing modules.
- Optional MASA 0.2 sidecars for successful generations and Matter Analysis
  artifacts. Sonic Lineage `sound_id` remains GERM's canonical identity.
- Wavetable Forge conversion, prompt, mutation, render, import/export, and
  audition routes.
- LoRA loading and a persistent Strain registry for adapter identity,
  intensity, tags, licensing, and provenance.
- Audio-to-control analysis, bounded OSC, MIDI intent, CV-safe exports, and a
  norns/Fates bridge.
- Local library, Herbarium, waveform player, metadata preview, path-safe file
  operations, and generation lineage.
- OÍDA re-listening and prompt derivation. GERM performs bounded local signal
  checks; OÍDA owns machine listening and audio understanding.

## Scales

| Scale | Unit | Representative modules |
| --- | --- | --- |
| Micro | grain, cell, quanta | Grain Culture, Cell Splitter, Quanta, Microscope |
| Meso | colony, tissue, swarm | Particle Engine, Swarm, Colony, Spectral Tissue |
| Macro | organism, culture, graph | Chamber, Genetic Matrix, controllers, performance |

All three scales use the same module graph, semantic FX bridge, sessions,
library, and lineage model.

## Sonic Matter Framework integration

GERM belongs to two constellations. The Listening Stack is how a sound is
heard, remembered, and re-listened; the **Sonic Matter Framework** joins three
distinct projects around sound described *as matter*: MASA supplies the
descriptive protocol, Cosmoaudition supplies attributed observations and
modulation decisions, and GERM cultivates sound while retaining provenance and
lineage. GERM keeps those roles distinct while making their contracts usable
inside its cultivation graph:

| Component | Version / contract | Boundary in GERM |
| --- | --- | --- |
| [MASA](https://github.com/sonicfieldlabs/MASA) | 0.2.0 (MIT) | Optional descriptive JSON sidecars under `output/masa/`, citing the published canonical schema at `masa.sonicfield.org`. They never replace Sonic Lineage or turn a successful render into a failure. |
| MASA Processing | `masa-processing-request` 0.2.0 | Every Micro module declares a granular or spectral operation in MASA's engine-neutral terms. GERM states the intention and binds no DSP library. |
| GERM Matter Analysis | — | A bounded local analyzer informed by the shared measured / inferred / unavailable distinction; it is not a claim of listening or a fourth framework project. |
| [Cosmoaudition](https://github.com/sonicfieldlabs/cosmoaudition) | `cosmo/modulation/v0.2` and `cosmo/signal-catalog/v0.2` | A loopback-only, response-bounded HTTP bridge reads source status, canonical signal definitions, snapshots, and modulation frames. GERM retains v0.1 frame compatibility and never contacts observation providers directly. |

### Micro modules as MASA processing operations

MASA 0.2.0 carries Roads's granular vocabulary as a protocol layer, so a Micro
module can say what it wants done to matter without naming an engine:

| Micro module | Operation | Character |
| --- | --- | --- |
| Grain Culture | `matter.granulate` | Quasi-synchronous emission at the perceptible grain. |
| Particle Engine | `matter.granulate` | Dense asynchronous emission, expodec envelopes. |
| Quanta | `matter.granulate` | The millisecond threshold where a grain stops being a small note and becomes a particle. |
| Cell Splitter / Colony | `matter.fragment` | Transient-led and grain-led division. |
| Spectral Tissue / Membrane | `matter.extract` | Spectral strata and bands. |
| Microscope | `matter.reduce` | Spectral peaks retained for inspection. |
| Metabolism | `matter.timestretch` | Duration change with declared transient handling. |
| Swarm | `matter.pitchshift` | Transposition with declared formant handling. |

`GET /micro/processing-operations` reports the mapping; `POST
/micro/processing-request` builds a portable request. A request is an
intention, not a receipt: it asserts nothing about what was rendered or heard.

### Modulation

Cosmoaudition mappings are operator-authored control relations. They do not
claim that a dataset is the literal voice or identity of a source. Missing or
unfetched observations do not silently become zero or a neutral modulation;
the route remains inactive until its state is explicit.

`GET /cosmoaudition/frame` reads one modulation frame and resolves it into
GERM routes. It reads the frame's `controls`, never its bare `values` map:
a value arrives with the decision that produced it, or it does not arrive.
Out-of-range or structurally invalid controls are withheld with an explicit
bridge reason. Frame-level `signals` and `sources` travel beside the routes so
their source, unit, sphere, epistemic status, temporal character, signal kind,
and declared normalization remain
traceable through `signalId`. Withheld routes and emitted absences are reported
rather than dropped. Server-Sent Events are deliberately not bridged, because
this bridge is a bounded request/response client; poll `/cosmoaudition/frame`
instead.

`GET /cosmoaudition/signals` exposes the source-filterable catalog used by
Cosmoaudition v0.2. GERM validates its finite input ranges, `[0, 1]` output,
clipping rule, attribution fields, and epistemic axes before using it. The
Hydrosphere Field selects marine and hydrological observations without folding
them into the atmospheric/geological Earth field.

## Listening Stack integration

**Oída hears. GERM cultivates. Akousmata remembers. AKOÚŌ structures. Earworm
routes.** Together they form
[The Listening Stack](https://sonicfield.org/stack), open infrastructure for
listening, re-listening, sonic memory, and cultivation.

| Component | Version / contract | GERM integration |
| --- | --- | --- |
| [OÍDA](https://github.com/sonicfieldlabs/oida) | `oida/gateway/v0.6` | Re-listen to generated sound, derive editable prompts, and retain a listening only when requested. |
| [Earworm](https://github.com/sonicfieldlabs/earworm) | `akousma 0.13.0` (pinned) / Akousma spec 1.6 / `earworm/auditum/v2` | Preserve accountable listener types, route decisions, honest absence, disagreement, provenance, lineage, and additive revisions without treating them as equivalent. |
| [Akousmata](https://github.com/sonicfieldlabs/akousmata) | `akousmata 0.12.0` (pinned; optional `spectral` extra) | Import remembered sound, prompt, or lineage; write successful generations back as child akousmata and retain supplied auditum blocks. |
| [Auditum](https://github.com/sonicfieldlabs/auditum-record) | `auditum 0.3.0` (pinned) / `v1.0-draft3` | Verify, inspect, import, and export portable `.auditum` records and `auditum.collection/1` weaves with Core-first cues, policy conformance checks, and media release gates. |
| [AKOÚŌ](https://github.com/sonicfieldlabs/akouo) | `akouo-contract 0.13.2` (pinned) / `akouo/v0.9` | Keeps embodied reports distinct from machine inference while structuring evidence permissions, apparatus, temporal passes, and covenants. |
| [Algophony](https://github.com/sonicfieldlabs/algophony) | No version pinned | Can evaluate lineage-bearing generation batches without changing GERM's generation state. |
| [ORAM](https://github.com/sonicfieldlabs/oram) | No version pinned | Uses the local GERM-compatible generation surface for constrained sound summoning and transformation. |

The versions in this table are the ones this source pins. Each project's current
release is on [listening.md's Stack page](https://listening.md/stack).

The core handoff is:

```text
Sound → Oída hears → GERM cultivates → Akousmata remembers
          ↑                 |                    |
          +------------- listen again -----------+

AKOÚŌ structures claims and routes. Earworm routes events,
provenance, retention, and lineage between the organs.
```

## Install

For a guided GERM or complete Listening Stack installation, including model
choice, storage and memory guidance, gated-access checks, downloads, and local
gateway configuration:

```bash
curl -fsSL https://raw.githubusercontent.com/sonicfieldlabs/listening-stack/main/install.sh | bash
```

Choose **GERM only** or **Oída + GERM** in the terminal assistant. GERM remains
in this repository; the installer only coordinates its source, dependencies,
provider, models, and local configuration.

Requirements: Python 3.11+ and `uv`.

```bash
uv sync --locked --extra dev
```

Install a local Stable Audio provider only when needed:

```bash
uv sync --locked --extra python-provider
./scripts/install_mlx_provider.sh       # Apple Silicon route
```

Provider model repositories and weights remain outside Git. See
[local setup](docs/local_setup.md) and
[provider design](docs/provider_design.md).

## Run

```bash
./launch_germ.command
```

Open `http://127.0.0.1:5178/dashboard`.

Server only:

```bash
./scripts/run_server.sh
```

Native macOS shell:

```bash
apps/macos/script/build_and_run.sh
```

The shell embeds the same dashboard and supervises the same daemon. It does
not maintain a second session or generation state.

A browser page on another origin may call GERM only when its origin is listed in
`GERM_ALLOWED_ORIGINS` (comma-separated, empty by default). The interactive API
docs are off unless `GERM_ENABLE_DOCS=1`.

Health and diagnostics:

```bash
curl http://127.0.0.1:5178/health
curl http://127.0.0.1:5178/diagnostics
```

## Core API

The complete request and response contract is in
[docs/api_reference.md](docs/api_reference.md). Principal route groups:

| Group | Routes |
| --- | --- |
| Generation | `/generate`, `/audio-to-audio`, `/inpaint`, `/continue`, `/jobs/*` |
| [Instruments and Deriva](docs/api_reference.md#instruments-and-retained-performances) | `/performance/models`, `/performance/start`, `/performance/{request_id}`, `/deriva/*` |
| Models | `/models`, `/models/load`, `/diagnostics`, `/huggingface/status` |
| Listening | `/listener/enhance`, `/listener/score`, `/listener/relisten` |
| Memory | `/earworm/export`, `/import`, `/akousma/*` |
| Micro/Matter | `/micro/matter-profile`, `/matter/analyze`, `/micro/matter-analysis`, `/micro/biomes/*` |
| Cosmoaudition | `/cosmoaudition/status`, `/cosmoaudition/modules`, `/cosmoaudition/sources`, `/cosmoaudition/snapshot`, `/cosmoaudition/map`, `/cosmoaudition/archives/*` |
| Strains | `/strains/*`, `/lora/load`, `/lora/strength` |
| Wavetables | `/wavetables/*` |
| Control | `/control/*` |
| Sessions | `/sessions`, `/sessions/current`, `/sessions/{id}` |
| Files/library | `/library`, `/files/*` |

Example mock generation:

```bash
curl -X POST http://127.0.0.1:5178/generate \
  -H "content-type: application/json" \
  -d '{
    "provider": "mock",
    "model": "mock-sine",
    "prompt": "dry close-microphone loop of metallic friction",
    "negative_prompt": "speech, vocals, melody, long reverb",
    "duration": 3.0,
    "steps": 8,
    "cfg_scale": 1.0,
    "seed": -1,
    "output_name": "metal_friction_sprout",
    "tags": ["SFX", "loop", "texture"]
  }'
```

## Provider and data boundaries

- The default provider is `mock`; no model or weight is downloaded
  implicitly.
- Local input, output, model, upload, and duration limits are configured in
  `.env.example`.
- Hosted generation and cloud vision remain opt-in. Credentials are read from
  the process environment and are never stored in generation metadata.
- The server binds to loopback and validates Host/Origin headers by default.
- Generated audio, metadata, uploads, sessions, strains, model weights, build
  products, and local app state are ignored by Git.
- A generation written to Akousmata records only portable identifiers and
  relative/protocol-safe provenance. Machine-specific paths stay local.

## Known Limitations

- This is a public alpha. Session, graph, and provider interfaces can still
  change before 1.0 even though public contracts are documented.
- A bounded local journal retains job state across restarts. Interrupted jobs
  are never replayed automatically. Check retained files before retrying.
- A queued Python-provider job can be cancelled, but an in-process render may
  finish because the upstream API has no safe mid-render interrupt. MLX
  subprocess jobs support active cancellation.
- Real-model access is separately licensed and may be gated. Output quality,
  latency, determinism, and hardware use vary by provider and checkpoint.
- The native macOS shell uses a local ad hoc signature. It needs a running daemon or a source checkout.
- Physical CV output is disabled. MIDI may use browser Web MIDI or an optional
  configured local backend; otherwise the server records intent only.
- Hosted routes are explicit opt-ins and can send prompts, source audio, or
  derived material to their provider. The default mock route stays local.
- GERM performs bounded signal checks but does not replace Oída's listening and
  claim-accountability layer.
- Cosmoaudition live data requires the separate local Cosmoaudition System;
  fixture mode and archived observations remain available without granting
  GERM direct provider access.

Current limitations are listed above; contribution boundaries are in
[CONTRIBUTING.md](CONTRIBUTING.md).

## Development

```bash
uv run --no-sync python scripts/verify_vendor.py
uv run --no-sync pytest -q
uv run --no-sync ruff check server tests scripts clients
node scripts/smoke_dashboard.mjs
uv run --no-sync python scripts/baseline.py
```

Run these checks after installing the development extra. See the
[isolated baseline procedure](docs/baseline.md) for wheel verification before
installation, testing the packaged app and interpreting the timings.

## Documentation

- [API reference](docs/api_reference.md)
- [Architecture of Micro/Matter](docs/germ_micro_architecture.md)
- [Stable Audio integration](docs/stable-audio-integration.md)
- [OÍDA and Akousmata integration](docs/oida-integration.md)
- [Provider design](docs/provider_design.md)
- [Local setup](docs/local_setup.md)
- [Native macOS shell](docs/macos-shell.md)
- [Troubleshooting](docs/troubleshooting.md)
- [Models and licensing](docs/models-and-licensing.md)
- [Runtime dependencies](docs/dependencies.md)
- [Changelog](CHANGELOG.md)

## License

MPL-2.0. See [LICENSE](LICENSE).

The [MASA granulation processor](docs/processing-adapter.md)
reuses the dashboard's Micro v2 kernel and emits validated processing receipts.

### Auditum (`v1.0-draft3`) and Khipu transfer

GERM vendors `auditum 0.3.0`, `akousma 0.13.0`, and `akousmata 0.12.0` to support
portable `.auditum` record transfer from Khipu and Akousmata:

- **Import (`POST /akousma/auditum/import`)**: Owner-authorized multipart upload
  accepting `.auditum` archives or `auditum.collection/1` JSON (`session_weave` and
  `constellation`) with `mode` set to `prompt`, `sound`, or `both`. Prompt derivation
  reads standard Core layers first (`encounter`, `observation` with `tiers`, `events`,
  `mode_frame`, and `orientation_sha256`, `dispute`, and `annotation`) before merging
  SFL profile cues while scrubbing unsafe text and keeping disclosures and private
  fields isolated. Media-only `governance.refusal` layers still allow `prompt` mode
  while total or encounter-wide refusals fail closed. `sound` and `both` modes fail
  closed unless embedded audio is verified and authorized without active refusal,
  revocation, expiry, or unverified policy constraints.
- **Dashboard Chamber UI**: Use **Load `.auditum`** in the Chamber transport bar or
  source menu, or drag and drop a `.auditum` archive or collection JSON onto the board
  to open the Context Inspector (genesis or collection id, `mode_frame`,
  `orientation_sha256`, tiers, disputes, policy conformance, audio authorization badge,
  editable prompt preview, and `prompt` / `sound` / `both` mode selector). Use
  **Export `.auditum`** on sound nodes or inside Sound Metadata to download a redacted
  archive for a retained Akousma record.
- **Foreign parents and explicit consent**: `record_generation()` and
  `POST /akousma/generation` accept optional `consent_status` (validated against the
  Akousma consent enum, leaving the restrictive default unchanged when omitted). When
  `source_genesis_ids` (or `allow_foreign_parents`) is supplied, only locally existing
  IDs remain in `lineage.parent_akousma_ids` while foreign IDs and portable
  `source_genesis_ids` are preserved in `extensions["germ.conditioning"]` and exported
  `derivation` layers.
- **Policy conformance**: Non-local export of records carrying `policy_ref` layers
  requires matching `auditum.policy/1` documents passed via `policies` (or explicit
  local opt-in via `allow_unverified_external_policy=True`); HTTP export stays
  fail-closed by default.

### Derivation templates

GERM offers retained-record variation, combination and structured
agent-report plans at `/akousma/derivation/plan`, with template discovery at
`/akousma/derivation/templates`. Plans preserve parents and permissions and use bounded
parameters; they do not start generation. See [derivation](docs/derivation.md) for
mapping rules, handoff and [vendored dependencies](docs/dependencies.md).

For explicit execution, `/akousma/derivation/generate` links the existing provider
result to retained parents, output hashes and MASA Generation receipts. Optional
Oída re-listening uses the existing bridge. See [linked generation](docs/linked-generation.md).

Queued and synchronous generation now share bounded admission, cancellation and app
shutdown handling. Retained job receipts are available at `/jobs/{id}/receipt`.
See [job lifecycle](docs/job-lifecycle.md) for settlement states and provider limits.

[Bounded CPU synthesis](docs/synthesis-adapters.md)
uses the queue, Library and receipts. [Retained subsequent-listening
decisions](docs/generation-decisions.md) use A13/E16 without automatic follow-up jobs.

See [Cosmo generation and agent assets](docs/cosmo-and-agent-packs.md) for the local integration.

[Designed aperture-test sources and optional simulated rooms](docs/simulated-fields.md) use bounded oscillators and MASA descendant receipts. These are digital simulations, not measured-room evidence.


### Optional ACE-Step Turbo

Select `ace_step/acestep-v15-turbo` explicitly after local evaluation with the
listening-stack installer. The supported modes are text generation, cover from a source,
and repaint with one interval. Submit one 10–30 second result, eight steps and CFG 1.
Negative prompts, LoRA and continuation are unsupported. Use `source.music` for tempo,
key, meter, language and lyrics. For cover, strength equals one minus `init_noise_level`.
A repaint can change samples outside the selected interval.

The upstream worker enables peak normalization to −1 dBFS. GERM trims or zero-pads
within 100 ms, writes 48 kHz stereo PCM16 and measures that file without normalizing
again. The private `ace_step` record binds the request, parent and output hashes,
worker, runtime, seed, edit ranges, measured peak and RMS, frame adjustments and timing.
Removing `GERM_ACE_CONFIG` disables this optional provider. Existing selections stay explicit.
