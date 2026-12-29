# API Reference

Default base URL:

```text
http://127.0.0.1:5178
```

## GET /health

## GET /owner/identity

Returns `centaur/owner-identity/v1` with the process workspace, generation and an
opaque effective-output binding. The route does not initialize output or load a
provider. Workspace-bound mutations require the returned binding together with the
workspace ID and generation headers.

Returns server status, active provider, device, loaded models, and output directory.

## GET /models

Returns provider availability and model lists. Check `ready_models` and
`operations` for the chosen model before submitting a job. A catalog entry
alone does not establish that the model is installed or resident.

### Optional local generation profiles

Point `GERM_GENERATORS_CONFIG` at a private JSON object keyed by
`ace_music_flash`, `yue2`, `moss_sfx`, `kokoro` or `piper`. Install and evaluate
each runtime separately. Keep the default mock provider until qualified.
The exact identifiers and artifact checks live in
[deployment.py](../server/generation/deployment.py) and
[deployment_validation.py](../server/deployment_validation.py).

Each profile binds its model, revision, interpreter, environment lock,
checkpoint, adapter, validators and worker with SHA-256 hashes in `files`.
Record the license, gating, backend and measured resource requirements.
Include the evaluation file in `files` and bind its digest in `evaluation_sha256`.
A passing report must name the model and revision and match the checkpoint,
worker and environment digests. Never reuse a report after changing a runtime.
Use `general` only for eligible profiles. YuE2 and noncommercial deployments
require both the `noncommercial_research` profile and the explicit
`GERM_RESEARCH_PROFILE=noncommercial_research` opt-in.

A profile admits one job at a time with a 60-second output limit, a 900-second
job budget and offline operation. Flash also requires a separately provisioned
loopback service and port. Piper and Kokoro need their configuration files.
Kokoro also requires a local voice. Discovery never installs weights.

## Isolate, split and enhance

`GET /process/models` reports processing deployments by operation. The default `mock` produces deterministic test files. It makes no listening claims. Submit one interval of up to 60 seconds to `POST /process/harvest`, `POST /process/stems` or `POST /process/enhance`. For example, replace the example digest with the SHA-256 of the complete allowed input file before posting to `/process/harvest`.

```json
{
  "request_id": "rain_01",
  "source": "uploads/field.wav",
  "sha256": "0000000000000000000000000000000000000000000000000000000000000000",
  "grant": "derive-and-retain",
  "start": 1,
  "seconds": 5,
  "prompt": "rain",
  "anchors": [["+", 1, 2]]
}
```

Choose exactly one of `source` under an allowed root or `wav_base64` with the digest of the decoded bytes. Anchor times are in seconds relative to the selected interval. Harvest keeps both target and residual. For an aligned visual mask, supply `visual` as the digest of the corresponding `<digest>.npz` in the upload directory and set `visual_grant` to `aligned-mask`. Visual prompting, `predict_spans`, `judge` and up to four `candidates` require qualified support. For stems, set `count` to 2, 4 or 6 to match the selected deployment.

Use `GET /process/results/{request_id}` to recover the group and `POST /process/results/{request_id}/cancel` to stop an active request. Identical completed requests return the existing group. Changing inputs or options requires another ID. Each published file carries its parent, interval and output hash.

The group and each output record include `quality`. `GET /process/results/{request_id}/audio/{role}` checks the saved digest before serving a comparison track. In Instruments, open **Harvest this take**, choose the processor and grant permission to derive and keep its outputs. Switch between Original and each result at the current playhead. Mock processors exercise file handling and measurement only.

Quality covers per-channel peaks and RMS, near-full-scale samples (within 1/32768 of full scale), unexpected silence below 0.000001 RMS, channel and frame mismatches, pairwise cosine similarity and estimated offset. Similarity above 0.98 in magnitude flags overlap. Shared material can cause the same result as leakage. The lag estimate searches up to ±50 ms on the highest-energy reference block of at most 65,536 frames. Positive lag means a later output. Silence, weak correlation or competing peaks can make alignment ambiguous.

For separation, reconstruction compares the unshifted output sum with the source over their common duration. A residual above 1% of reference energy is flagged. Single-output enhancement reports the change instead. The reference is converted to the output rate and channel count when necessary. Zero residual or zero reference energy gives a null relative dB value. These observations neither reject creative changes nor establish perceptual quality.

For local deployments point `GERM_PROCESSING_CONFIG` at a JSON object keyed by model name. Each entry binds the executable, environment lock, adapter, worker, checkpoint, optional judge and passing evaluation to SHA-256 values in `files`. Supply the output labels, revision, license, access grant where required, commercial status, runtime and RAM bounds. The evaluation must match the artifacts and report peak usage below 24 GiB. Restricted weights require `GERM_RESEARCH_PROFILE=noncommercial_research`. Large models also require `GERM_HIGH_MEMORY=1`. The worker runs offline. Provision artifacts separately.

## Instruments and retained performances

Open **Instruments** from the dashboard or use `GET /performance/models`. The default is a deterministic fixture. Spectral and Haar are bundled reversible transforms. Other deployments need a verified local profile. No model downloads occur on discovery.

`POST /performance/start` accepts a unique `request_id`, `task` (stream, accompany, voice or deriva), `model`, `prompt`, `duration` in seconds up to 60, `capture`, `offline` and `controls`. Submit the following to record a short test signal.

```json
{"request_id":"music_01","task":"stream","model":"mock","duration":8,"controls":{"style":"sparse metallic pulses"}}
```

- Use `GET /performance/{request_id}` for status or append `?after=0` to pull up to five base64 PCM packets after a sequence number. Advance only after scheduling each packet. Continue until the last sequence is reached, including after publication.
- The dashboard uses `GET /performance/{request_id}/pcm?after=0` with an active playback session. A little-endian uint32 gives the UTF-8 JSON header length in bytes. Its `packets` list describes consecutive stereo PCM16LE payloads in the same order, four bytes per frame, 48 kHz, up to 1,920 frames per packet. `frame` is stream-relative. `capture_frame` is null for preview, then counts from zero. Preview has a 25-packet history. `missed` counts expired packets. Captured packets remain available through the take, including after process restart.
- `POST /performance/{request_id}` accepts `action` of `update` with a partial controls object, `record` to start capture after preview, `keep` to finish early or `cancel` to discard an active take. Keep during initialization retains at least the first complete block unless cancelled. Inspect `live_controls` and `initial_controls` per model. Gain and balance ramp across the first 5 ms of a change. Music style and accompaniment role and source mix may change during performance. Model temperature and guidance are initialization settings. Voice runs to speech completion. Offline runs use the saved file for playback.
- `GET /performance/{request_id}/automation` returns the checked control history. Music stores changes with packet and frame numbers, including any preview needed to reconstruct state. Set `offline` and `capture` true, supply a fresh request ID and pass the original ID as `replay` with the same task, model and authorized source. Voice replay is excluded. Inspect `replay.frames_match` and `replay.pcm_match` for measured agreement. A stochastic deployment may differ.
- The dashboard compares scheduled capture bytes against the saved PCM hash and reports missed packets, underruns and inserted gap time separately. An identical hash can coexist with a playback gap. Physical output and device conversion require separate checks.
- `POST /performance/{request_id}/micro` computes a Micro matter profile and module suggestions for a retained non-voice take. Saving a take alone triggers no analysis request or listening claim.
- Accompaniment uses the same authorized excerpt fields as harvest and a `role` of bass, drums or other. The source loops. Voice requires a separate `authorized-voice` grant, `purpose`, reference audio, its digest and text to speak. Supply `reference_text` for CosyVoice and Fish. Only IndexTTS-2 admits `emotion`.
- Flash runs via ordinary `/jobs/submit` with provider `ace_music_flash`. Use `POST /jobs/{job_id}/keep` to finish early and `GET /jobs/{job_id}/score` for available ABC notation. Cancel declines local retention. It never shuts down the service. If creation is ambiguous, inspect the native service before retrying.

### Deriva

`POST /deriva/session` accepts a single WAV by allowed `source` or `wav_base64`, `sha256`, `grant` set to `derive-and-retain`, `start`, `seconds`, `request_id` and `model`. Choose `spectral` or `haar` for a local transform. Set `slicing` to fixed or onset. `window_ms` ranges from 85 to 1370 and `hop_ms` from 1 to 1370. For preview, capture starts on `POST /deriva/record/start` with the request ID. Finish with `/deriva/record/stop` or discard with `/deriva/close`. Sessions have a three-minute live ceiling.

Use `GET /deriva/session/{request_id}` to recover the map while active. WebSocket `/deriva/ws?request_id=…` takes replacement controls and sends meter and grain updates at up to 30 Hz. Workspace connections require the active binding. Controls include four signed normalized coordinates in `coords`, orbit (manual, circle, lissajous, walk or externally sampled cosmoaudition), speed, radius, gain, jitter and interpolation (pca, lerp, slerp, bilinear or barycentric). PCA blends local residuals. Bilinear uses a fixed XY grid. Barycentric uses irregular XY triangles and projects outside points to the hull. Both XY modes ignore higher axes. Inertia from 0 to 0.99 retains that fraction of the previous position per step. Jitter and walks use the recorded seed. Grain color shows RMS or the spectral centroid of a centered window up to 4,096 frames.

A gesture records controls at 25 Hz, resolved positions, active grain, frame offsets and exact final length. Download `GET /deriva/modulation/{request_id}?axis=x` for signed points usable directly with `POST /control/render-cv`. Axes are x, y, z and depth. There is no automatic hardware output. Legacy v0.1 gestures lack resolved cursor positions and PCM evidence. Only full-block transfer to a different codec is supported for those gestures. The dashboard can arm MIDI CC 16–19. To explicitly open a loopback OSC port post the ID and `armed` true to `/deriva/osc`. Send float messages to `/deriva/cursor` (four axes), `/deriva/orbit` (radius and speed) or `/deriva/jitter` (amount). Set `armed` false to disarm.

Fetch `GET /deriva/trajectory/{request_id}`. For `POST /deriva/rerender`, submit a new ID, `replay` with the old ID, the same authorized source and its hash, and the desired model. The original control times are preserved across codecs. `POST /deriva/index/{request_id}` with `consent` true explicitly retains a portable audio object and generation record in Akousmata. Listening requires a separate request.

### Provisioning

The optional stdio client `clients/instruments_mcp.py` uses a separate Python environment with mcp and httpx. Set `GERM_URL` to a loopback origin. Its tools are `germ_stream_realtime`, `germ_synthesize_voice` and `deriva_explore_sound`. The client returns receipt IDs and status.

Set `GERM_GENERATORS_CONFIG` to a local JSON file. Use `scripts/generator_profile.py install ace_music_flash --entry reviewed.json` only after provisioning the external host, reviewing the [weight terms](https://huggingface.co/ACE-Music/ACE-Music-V1-Flash/blob/5d871e92f030e22ff9f2f8b1c61c78ffc7de6549/LICENSE) and documenting intended use. The `inspect` and `remove` actions verify or unlink the profile without deleting weights. A Flash profile binds LM, DiT and decoder files, the reviewed runtime, a preconfigured loopback port and externally managed compute. Review the upstream license before any service use.

Changes to the performance owner, codec, worker or processing owner invalidate previous external evaluations. Requalify each affected local deployment with matching hashes before use.

For isolated instruments, `GERM_PERFORMANCE_CONFIG` points to a local mapping keyed by model. Each profile binds the interpreter, owner, worker, environment lock, model components, evaluation, runtime, RAM, license and access review. The Fish adapter requires a reviewed local entry point exposing `synthesize`. On an existing Apple Silicon Stable Audio installation, `GERM_RESEARCH_PROFILE=noncommercial_research .venv/bin/python scripts/qualify_same_mlx.py /path/to/new-directory` measures the installed SAME-S pair and writes a separate research profile. Opt in with the resulting `profiles.json` and the same research environment variable. This is a synthetic encode/decode and replay check. Test actual monitoring and memory under load separately.

## GET /diagnostics

Returns local runtime readiness, importable dependencies, provider status, provider
paths, missing pieces for real local models, and install commands.

## GET /performance

Retains the last 300 requests in memory. The response includes 50 recent
timings and a summary per HTTP method and route template. `p50_ms`, `p95_ms`
and `p99_ms` use nearest ranks. Paths omit actual filenames and identifiers.
Timings end at response headers and exclude streaming the body.

## POST /earworm/export

Exports one generated metadata JSON file into an Earworm 0.4-compatible session with prompt,
generation request, optional expanded-sensorium metadata packet, generated-audio,
analysis, render, provenance, and retention records.

```json
{
  "metadata_path": "output/metadata/example.json",
  "persist": true
}
```

When `persist=true`, the session JSON is written under `output/metadata/` and the
response includes `session_file` plus the inline `session` object.

## GET /import

The oída→germ handoff (the three buttons). Query params: `akousma` (record id in the
shared akousmata store), `mode` (`sound` | `prompt` | `lineage`), `format`
(`html` default, or `json`). `sound` imports the record's audio into germ's library
via the standard audio-import flow and stamps `extensions["germ.import"]` back onto
the shared record; `prompt` derives a structured `oida-germ.prompt/v0.1` handoff from
the record's listening block (editable prompt, provenance, evidence, covenant, and
parent id); `lineage` opens the lineage explorer (parents, children, ancestry). The
HTML prompt handoff places that structure in browser storage and opens the main prompt
canvas, where the text remains editable before cultivation.

## GET /akousma/record/{akousma_id}

Returns the raw akousma record from the shared store (404 if unknown, 503 if the
`akousma` package is not installed).

## GET /akousma/auditum/{akousma_id}

Requires a bearer token matching a configured `GERM_AUTH_TOKEN` even on loopback.
Managed requests also need the current workspace binding. Only retained GERM
generations with explicit export consent and current source permissions qualify.
The default is `projection=redacted&include_audio=false`. An owner on loopback can
request `projection=full&include_audio=true` for a local copy containing private
disclosures and retained audio. Exported generation archives append a Core
`derivation` layer (`new_subject: true`) carrying `prompt_sha256` and authorized
`source_genesis_ids` / `conditioning_layer_ids`; public (`redacted` / `absent`)
projections omit raw prompt text and ungranted source IDs while preserving the
cryptographic prompt digest. External media references require a separate
release workflow. Imported archive observations are untrusted and have no
default permission to write back to Akousmata.

## POST /akousma/auditum/import

Requires a bearer token matching a configured `GERM_AUTH_TOKEN` even on loopback,
same-origin headers, and the current workspace binding in managed workspaces.
Accepts either `multipart/form-data` with `file` (a `.auditum` archive or an
`auditum.collection/1` JSON file), `mode` (`prompt` default, `sound`, or `both`),
and optional `verify_signatures`, or a raw body (`application/vnd.auditum+zip`,
`application/zip`, `application/octet-stream`, or `application/json`) with `mode`
and `verify_signatures` query parameters. Unsupported content types return 415.

For a collection, attach each present member's `.auditum` archive as a repeated
`member_files` part. GERM verifies the archives, matches genesis and head IDs
against the manifest, and rejects duplicate or unrelated uploads. A member may
also resolve from the local store. Under `fail_closed`, any absent or unresolved
member returns HTTP 400. The entire request, including multipart framing, must
fit within both the configured upload limit and 64 MiB or GERM returns HTTP 413.

In `prompt` mode, GERM verifies the archive or collection strictly (supporting
`session_weave` and `constellation` collections with `missing_member_policy` and
coded silence cues), extracts Core-first listening context (`encounter`,
`observation` tiers/events/`mode_frame`/`orientation_sha256`, `dispute`, and
`annotation`), merges validated SFL profile cues, and returns an untrusted
`oida-germ.prompt/v0.1` handoff plus Context Inspector metadata. Media-only
`governance.refusal` layers allow `prompt` mode only when all stated gates,
controls and policy metadata agree on media scope. Contradictory scopes,
encounter-wide refusals and policy-forbidden text fail closed.

In `sound` and `both` modes, collections are rejected with 400 and `.auditum`
archives must carry verified embedded audio with active authorization (no
refusal, no revocation or expiry, no unverified external policy, no private
observation, and an active `media_release` receipt on non-full projections).
Unauthorized extraction fails closed with 403 before audio import runs.

## GET /akousma/lineage/{akousma_id}

Returns `{record, parents, children, ancestor_ids}` with parent/child records
resolved from the shared store, the data behind the lineage explorer.

## POST /akousma/generation

Writes a germ generation into the shared store as a new akousma whose
`lineage.parent_akousma_ids` point at its local sources.

```json
{
  "audio_path": "output/audio/example.wav",
  "prompt": "make it metallic",
  "model": "stable-audio-3",
  "operation": "audio-to-audio",
  "parent_akousma_ids": ["akm_..."],
  "source_genesis_ids": ["sha256:..."],
  "consent_status": "owned",
  "tags": ["metallic"]
}
```

Unknown parent ids are rejected with 404 unless `source_genesis_ids` (or
`allow_foreign_parents: true`) is provided, in which case only locally existing
ids enter `lineage.parent_akousma_ids` and foreign ids plus portable
`source_genesis_ids` are recorded under `extensions["germ.conditioning"]`.
`consent_status` is an optional opt-in validated against `owned`, `licensed`,
`public_domain`, `unknown`, and `restricted`; omitting it preserves the default.
The response returns `akousma_id` plus the full record. The audio stays in place
(referenced by `file://` uri + content hash).

## GET /huggingface/status

Checks Hugging Face CLI auth for the gated Stable Audio 3 Python-provider weights.
Use `check_models=true` to run dry-run download checks for Small SFX, Small Music,
and Medium:

```bash
curl "http://127.0.0.1:5178/huggingface/status?check_models=true"
```

Response includes `auth.logged_in`, per-model `status`, and `next_steps`. The route
never returns or logs token values.

## POST /models/load

```json
{
  "provider": "stable_audio_python",
  "model": "small-sfx",
  "device": "auto"
}
```

Loads a provider/model lazily. The MLX provider records the selected model because
the CLI loads weights in its subprocess.

For hosted generation use provider `stability_api`, model `stable-audio-3`, and set
`STABILITY_API_KEY`. The hosted route accepts 1–380 second outputs, 4–8 steps, CFG
1–25, and uses asynchronous submit/poll. Its editing modes accept WAV or MP3 sources
between 6 and 380 seconds (maximum 100 MB) and require `batch_size=1`. Local LoRA is
rejected for this provider; a supplied negative prompt is retained in metadata as an
ignored control because the hosted endpoint has no negative-prompt field.

## POST /generate

```json
{
  "provider": "stable_audio_python",
  "model": "small-sfx",
  "prompt": "close microphone recording of dry gravel footsteps",
  "negative_prompt": "",
  "duration": 4.0,
  "steps": 8,
  "cfg_scale": 1.0,
  "seed": -1,
  "batch_size": 1,
  "lora": [],
  "output_name": "gravel_footsteps"
}
```

All four generation routes also accept the neutral/effective prompt fields
`base_prompt`, `modulated_prompt`, `base_negative_prompt`, and
`modulated_negative_prompt`. Providers receive the effective text; metadata preserves
both versions and the applied modulators under `germ.prompt/v0.1`.

To register a successful derived sound in Akousmata in the same workflow, add:

```json
{
  "remember_to_akousmata": true,
  "parent_akousma_ids": ["akm_..."],
  "akousma_relations": [],
  "listening_context": {},
  "covenant": {},
  "akousma_summary": "optional concise memory summary"
}
```

Retention is opt-in. The created Akousma id and state are written into generation
metadata. If memory registration fails, the audio generation remains successful and
the failure is reported under its Akousmata metadata block.

## POST /audio-to-audio

Accepts JSON with `input_audio_path` or multipart form data with an uploaded audio
file. JSON request:

```json
{
  "provider": "stable_audio_python",
  "model": "medium",
  "prompt": "turn this recording into a metallic resonant drone",
  "input_audio_path": "/path/to/input.wav",
  "init_noise_level": 0.45,
  "duration": 20.0,
  "steps": 8,
  "seed": -1
}
```

## POST /inpaint

```json
{
  "provider": "stable_audio_python",
  "model": "medium",
  "prompt": "replace this region with a punchy metallic impact",
  "input_audio_path": "/path/to/input.wav",
  "inpaint_ranges": [[4.0, 6.0], [12.5, 13.2]],
  "duration": 20.0,
  "steps": 8,
  "seed": -1
}
```

## POST /continue

```json
{
  "provider": "stable_audio_python",
  "model": "medium",
  "prompt": "continue this ambient texture",
  "input_audio_path": "/path/to/input.wav",
  "source_duration": 12.0,
  "target_duration": 40.0,
  "steps": 8,
  "seed": -1
}
```

## POST /audio/import

Multipart upload of an external audio file plus optional metadata fields. The file is
stored under `output/uploads/`, indexed into the library as an archive item, and capped
by `GERM_MAX_UPLOAD_MB` (`GERMINATOR_MAX_UPLOAD_MB` remains a legacy fallback).

## POST /audio/process

Render an existing output WAV with independent `pitch_semitones` and
`stretch_ratio` or `target_duration_sec`. Supply only one duration control.
`engine` defaults to `rubberband` for existing clients. It requires either
`rubberband-r3` or `rubberband` on PATH. The dashboard sends `auto`, which
uses the installed CLI if present and otherwise uses the local phase vocoder.
`builtin` explicitly selects the vocoder and writes float32. Both support
`quality` values `fast` and `fine`. The receipt records the engine used.
CLI errors and timeouts remain visible. The built-in renderer checks the
size of the stretched intermediate before allocating it, so long upward
transpositions can exceed the buffer limit even for a short final output.

## POST /audio-tools/operate

Edits existing output WAVs and returns new library items with lineage. The default
preserves channel count, rate and encoding. Use `output_subtype` on a processing
operation for a different export encoding. The `convert` operation also accepts
`output_sample_rate` (8,000–384,000 Hz) and `output_channels` (1 or 2).

```json
{
  "input_audio_path": "output/audio/take.wav",
  "operation": "convert",
  "output_sample_rate": 48000,
  "output_channels": 2,
  "output_subtype": "PCM_24"
}
```

For `seam_healer` and `loop_doctor`, optionally supply both `start_sec` and
`end_sec` to limit editing to a region. Seam Healer preserves its length.
Loop Doctor defaults to `loop_mode` of `loop_points` and may trim both ends.
`seam` keeps the boundaries. `variation` uses `variation_strength` in [0, 1]
to select another ranked join. The receipt includes source frame offsets,
with the end exclusive. Both operations honor `crossfade_sec` and apply
outer fades only when explicitly supplied. Neither generates new material.

`region_hold` repeats the selected waveform. `spectral_freeze` sustains
its central spectrum. Both accept `freeze_duration_sec`. `loudness_match`
targets `target_rms_db` (default −18 dBFS) with a 0.98 peak ceiling. This
is an RMS measurement without perceptual weighting or LUFS gating.

See [WAV interchange](audio-interchange.md) for accepted formats, channel
mapping, processing limits and the `audio_io` receipt.

## POST /image-to-audio/analyze

Analyzes an inline base64 image (capped by `GERM_MAX_IMAGE_MB`) into prompt material
for germination. Vision mode is local fallback by default; Gemini cloud vision is
used only when `GERM_ENABLE_CLOUD_VISION=1` and a `GEMINI_API_KEY` or
`GOOGLE_API_KEY` is present. Spectrogram mode stays in-browser/local.

## POST /time/render

Offline timeline mixdown: mixes WAV sources placed on a PPQ tick clock into one stereo
WAV, with per-event gain, pan, reverse, and pitch shift (Rubber Band when available,
band-limited varispeed fallback otherwise). Set `pitch_fallback` to `builtin`
as the dashboard does to preserve duration when the CLI is absent. The default
`varispeed` maintains legacy timing. Mono and stereo inputs are converted to
the 44.1 kHz clock automatically. Export defaults to `PCM_16`. Set `output_subtype`
to `PCM_24`, `PCM_32`, `FLOAT` or `DOUBLE` for a higher precision export.
Returns the rendered file plus metadata with event lineage and source conversions.

## POST /lora/load

```json
{
  "provider": "stable_audio_python",
  "paths": ["/path/to/your_style.safetensors"]
}
```

This primes a Python model with reusable adapter weights. A generation's `lora` array
is still authoritative: loaded adapters absent from that request are set to strength
zero for that render. Include the adapters and strengths you want in every generation
request. MLX accepts request-local `.safetensors` paths plus optional `step_range`;
the Python provider rejects step-gated ranges.

## POST /lora/strength

```json
{
  "provider": "stable_audio_python",
  "strength": 0.7,
  "lora_index": 0
}
```

## GET /strains

Returns persisted strain cards from `output/strains/strains.json`.

## POST /strains

```json
{
  "name": "dust colony",
  "path": "output/strains/dust_colony.safetensors",
  "tags": ["granular", "brittle"],
  "prompt_vocabulary": ["dust", "grain", "cell"],
  "recommended_modules": ["grain_culture", "microscope"],
  "strength_min": 0.0,
  "strength_max": 1.5,
  "default_strength": 0.7
}
```

Saves or updates a strain card. The registry can track metadata before an adapter
file is available; provider loading still validates real model paths where required.

## POST /strains/recover

An invalid, oversized or partially unreadable registry pauses edits with HTTP 409.
A missing primary with a retained backup also pauses edits. After checking the
backup, use the Strains recovery button or this explicit POST. Recovery validates
`strains.previous.json`, keeps the damaged file as `strains.damaged.<id>.json`
and restores the previous valid set. The latest edit may be absent. A healthy
registry, invalid backup or symlink is refused. Recovery never loads an adapter.

## POST /strains/load

```json
{
  "provider": "stable_audio_python",
  "strain_ids": ["strain_dust_colony_ab12cd34"]
}
```

Resolves strain IDs to adapter paths and delegates to the provider LoRA loader.

## GET /strains/{strain_id}

Returns one strain card.

## DELETE /strains/{strain_id}

Removes a strain card from the registry.

## GET /jobs/status

Reports runner availability and outstanding work. The separate `journal`
object gives `rows`, `max_rows`, `bytes`, `max_bytes` and `near_capacity`.
At 90% of either limit the warning turns on. Admissions stop at the limit.
Preserve the journal and receipts together. Automatic pruning would lose the
record of previously accepted requests.

## GET /jobs/{job_id}

Returns job status, request parameters, output files, metadata files and errors.
A bounded local journal retains state across restarts. Interrupted work is never
resubmitted automatically. Check retained artifacts before retrying a job.

## POST /jobs/submit

Submits a generation job and returns immediately with status and event URLs. This
uses the same provider methods as `/generate`, `/audio-to-audio`, `/inpaint`, and
`/continue`.

```json
{
  "mode": "text-to-audio",
  "request": {
    "provider": "mock",
    "model": "mock-sine",
    "prompt": "short dry ceramic click",
    "duration": 1.0
  }
}
```

Response:

```json
{
  "job_id": "uuid",
  "status": "queued",
  "mode": "text-to-audio",
  "provider": "mock",
  "model": "mock-sine",
  "status_url": "/jobs/uuid",
  "events_url": "/jobs/uuid/events"
}
```

## WS /jobs/{job_id}/events

Streams JSON snapshots until the job reaches `done`, `error` or `cancelled`. This is intended for germ/macOS/plugin progress UI while renders are
running outside the realtime audio path.

## POST /jobs/{job_id}/cancel

Cancels a queued or running dashboard job. Queued jobs are removed before execution;
running jobs receive a provider cancellation signal. The MLX provider terminates its
child process group when that signal is observed. The Python provider uses the
in-process Stable Audio API and may finish normally if it is already inside the
model call.

## GET /control/ports

Returns the allowlisted typed control ports. The first implementation includes
internal audio/control/event/metadata ports plus MIDI, OSC, and CV-safe export
intent ports. It does not open hardware outputs.

## GET /control/routes

Returns persisted source-to-destination control routes from `output/control/routes.json`.

## POST /control/routes

```json
{
  "source_port_id": "mod:audio_to_control",
  "target_port_id": "generation:seed_drift",
  "source_kind": "control",
  "target_kind": "control",
  "label": "Envelope to seed drift",
  "transform": {
    "amount": 0.5,
    "smoothing_ms": 20,
    "curve": "linear"
  }
}
```

Routes are restricted to known ports so MIDI/OSC input cannot target arbitrary app
state.

## POST /control/routes/{route_id}/enable

Enables or disables an existing route:

```json
{
  "enabled": false
}
```

## DELETE /control/routes/{route_id}

Deletes a persisted control route.

## GET /control/bridge/status

Returns bridge availability and safety state. OSC UDP send is available for
loopback/private/link-local targets. Native MIDI is reported as available only when
an optional local backend is importable. CV hardware output remains disabled by
default.

## GET /control/events

Returns recent persisted control monitor events.

## GET /control/monitor

Alias for `/control/events`. It is intentionally read-only and does not open any
hardware listener or background UDP/MIDI process.

## POST /control/events

Records a typed local monitor event. The dashboard uses this for MIDI scan results,
OSC bridge events, and canvas control snapshots.

## POST /control/panic

Disarms all CV profiles and records a `panic_zero` control event. This is a local
safety action only: MIDI output is not enabled and CV hardware output remains gated by
profile calibration, speaker-protection, and explicit arm confirmation.

## POST /control/osc/send

Sends one OSC UDP packet to a loopback/private/link-local target and records a
control event. Public-network targets are rejected.

```json
{
  "host": "127.0.0.1",
  "port": 9000,
  "address": "/germ/mutation",
  "values": [0.5]
}
```

## POST /control/osc/receive

Records an OSC message delivered by an explicit local bridge. This endpoint does not
open a background UDP listener.

## GET /control/osc/norns/profile

Returns the norns/Fates bridge profile with OSC address mappings for germ dish
gravity, viscosity, energy, and spawn pulses.

## POST /control/osc/norns/send

Sends the norns/Fates bridge messages through the same private/loopback OSC safety
gate as `/control/osc/send`.

## POST /control/midi/send

Records MIDI output intent, delegates live output to browser Web MIDI, or uses an
optional native `mido` backend when installed and configured.

## GET /control/cv/profiles

Lists CV calibration/arming profiles. Profiles are safety metadata; they do not route
audio to hardware.

## POST /control/cv/profiles

Saves a CV profile with channel, mode, voltage range, clamps, slew, gate voltage,
calibration status, and speaker-protection state.

## POST /control/cv/profiles/{profile_id}/arm

Arms or disarms a calibrated CV profile. Arming requires `confirm=true`,
`calibrated=true`, and `speaker_protection=true`.

## POST /control/analyze-audio

```json
{
  "input_audio_path": "output/audio/example.wav",
  "features": ["envelope", "rms", "transient", "spectral_centroid"],
  "window_ms": 40,
  "hop_ms": 20,
  "smooth": 0.15
}
```

Writes a reusable control-analysis JSON artifact under `output/control/`. Supported
features are `envelope`, `rms`, `transient`, `spectral_centroid`, `pitch`, `chroma`,
`onset_density`, `tempo`, and `timbre`.

## POST /control/render-cv

```json
{
  "input_control_path": "output/control/example_control.json",
  "feature": "envelope",
  "duration": 4.0,
  "mode": "cv",
  "range": "unipolar",
  "scale": 0.5,
  "slew_ms": 5
}
```

Writes a mono 44.1 kHz control WAV under `output/control/`. The response and metadata
are always marked `hardware_output: false`.

## GET /control/genetic/control-graph

Builds a control ancestry graph from recent metadata files plus persisted control
events. Nodes include sounds, strains, micro modules, micro profiles, control routes,
control sources, and control events; edges include parent, strain-applied,
micro-shape, micro-profiled, control-parent, controlled-result, and emitted-event
relations.

## POST /micro/matter-profile

```json
{
  "input_audio_path": "output/audio/example.wav",
  "metadata_path": "output/metadata/example.json",
  "source_id": "sound_example",
  "module": "microscope",
  "window_ms": 20,
  "hop_ms": 10
}
```

Writes a `micro_matter_profile` JSON artifact under `output/micro/`. The response
contains descriptors such as `grain_density`, `cell_count`, `transient_cells`,
`quanta_rate`, `swarm_spread`, and `spectral_tissue`, plus module suggestions for
the Micro palette.

## POST /matter/analyze

`POST /micro/matter-analysis` is an alias for the same contract.

```json
{
  "input_audio_path": "output/audio/example.wav",
  "metadata_path": "output/metadata/example.json",
  "source_id": "sound_example",
  "fft_size": 2048,
  "max_frames": 64,
  "output_name": "example_matter",
  "lineage": { "parents": ["sound_example"] }
}
```

Analyzes a mono or stereo [PCM or floating-point WAV](audio-interchange.md) inside GERM's output root.
The bounded result separates amplitude, temporal, spectral, spatial,
loopability, and morphology sections. Each section reports `measured`,
`inferred`, `unavailable`, or `not_applicable` instead of inventing values for
short or silent material. The persisted artifact lives under `output/micro/`;
when MASA sidecars are enabled, the response also returns
`masa_sidecar_file`. The `masa` object always reports the companion state
explicitly (`written`, `disabled`, or `error`) so clients do not have to infer
"pending" from an absent path.

## GET /cosmoaudition/status

Reports whether the separately running local Cosmoaudition System is available.
The configured base URL must be explicit HTTP loopback.

## GET /cosmoaudition/modules

Returns the GERM Cosmoaudition module manifest and its authored-mapping
principle.

## GET /cosmoaudition/sources

## GET /cosmoaudition/signals

Returns the validated `cosmo/signal-catalog/v0.2` definitions, optionally
filtered by a bounded comma-separated `sources` list. Catalog entries retain
source, unit, sphere, epistemic status, temporal character, signal kind, and
the declared normalization method, ranges, clipping rule, and basis.

## GET /cosmoaudition/snapshot

## GET /cosmoaudition/modulation

## GET /cosmoaudition/frame

Proxies the corresponding allowlisted Cosmoaudition route through a bounded,
no-redirect local bridge. Query parameters are `mode=fixture|live`, optional
`lat`, `lon`, and a bounded comma-separated `sources` list where supported.
The frame endpoint accepts Cosmoaudition v0.2 and the prior v0.1 contract;
v0.2 signal metadata and normalization are validated before route resolution.
Bridge failures return `available: false` as explicit state rather than
fabricated signals.

## POST /cosmoaudition/map

Executes one project-neutral mapping locally:

```json
{
  "mapping": {
    "id": "solar-wind-to-density",
    "signalId": "solar_wind_speed",
    "layer": "earth",
    "target": "germ:fx-density",
    "scale": "linear",
    "inputRange": [300, 600],
    "outputRange": [0, 1],
    "smoothingMs": 120,
    "missingData": "hold-explicitly",
    "description": "Operator-authored control relation.",
    "epistemicNote": "This is not a source identity claim."
  },
  "signal": {
    "id": "solar_wind_speed",
    "label": "Solar wind speed",
    "layer": "earth",
    "unit": "km/s",
    "value": 450,
    "normalized": 0.5,
    "sourceId": "swpc_solar_wind",
    "sphere": "cosmos",
    "confidence": "high"
  },
  "amount": 1
}
```

Mapping decisions use `applied`, `uncertainty`, `held`, `skipped`, or
`refused`. Supported missing-data policies are `skip`, `hold-explicitly`,
`interpolate-explicitly`, `map-uncertainty`, and `refuse`. The bridge never
silently substitutes zero for a missing signal.

## GET /cosmoaudition/archives

## POST /cosmoaudition/archives

## GET /cosmoaudition/archives/{archive_id}

## DELETE /cosmoaudition/archives/{archive_id}

Stores at most twelve local observation archives, each with a snapshot body
capped at 1 MB. Archive files live under `output/cosmoaudition/archives/` and
retain the bridge contract, module, label, notes, and creation time.

## GET /micro/matter-profiles

Lists recent persisted Micro/Matter profile artifacts.

## GET /micro/biomes

Lists saved Microcosmos biome states under `output/micro/biomes/`.

## POST /micro/biomes

Saves a bounded biome state:

```json
{
  "name": "mist biome",
  "state": {
    "germs": [],
    "modules": []
  }
}
```

## GET /micro/biomes/{biome_id}

Loads one biome state.

## DELETE /micro/biomes/{biome_id}

Deletes one saved biome state.

## GET /sessions

Lists named Chamber sessions saved under `output/sessions/`. A session is the
full serializable module graph (assets, modules, connections, candidates, and
clock state). Because sessions live on the daemon, the browser dashboard and
the native macOS shell share one list.

## POST /sessions

Saves (or updates, by name) a named session:

```json
{
  "name": "evening drone patch",
  "graph": {
    "version": 1,
    "assets": [],
    "nodes": [],
    "edges": [],
    "timeState": {}
  }
}
```

Graphs are capped at 4 MB and 128 named sessions. A different name which
normalizes to an existing filename returns HTTP 409. The name `current` is
reserved. Use `/sessions/named/{session_id}` to open or delete a legacy named
session that collides with the reserved route.

A local recording or upload carries an opaque `localId`. Its bytes live in
IndexedDB in the originating browser profile and workspace. Other clients
retain the module and connections with a missing-source indicator. Use
**Sessions & Snapshots → Local audio** to download, add or explicitly remove
a local take. Clearing browser data can remove every local take. A snapshot
or shared session JSON file alone cannot recover them.

## GET /sessions/current

Returns an opaque `revision`, even for an empty graph. A fresh store starts
at `"0"`. Read the current value before editing. Loading a stored graph
resolves renamed generated assets from their retained job and sound IDs.
The on-disk session and its revision stay unchanged during a read.

## PUT /sessions/current

Send the last observed revision with a graph containing `nodes` and `assets`.
The server returns the next revision on success.

```json
{"expected_revision":"0","client_id":"studio","graph":{"nodes":[],"assets":[]}}
```

A stale edit returns HTTP 409. Keep the local edits as a named copy or load
the shared version explicitly. The dashboard serializes writes and suspends
sync on conflict. An older client may omit the revision only until a
revision-aware client first updates or clears the shared graph.

## DELETE /sessions/current

Supply `expected_revision` as a query parameter. Reset writes an empty state
with a new revision, so an older delayed write cannot resurrect the graph.
Generated files and local takes are retained.

## GET /sessions/{session_id}

Loads one named session with its full graph.

## DELETE /sessions/{session_id}

Deletes one named session.

## GET /listener/providers

Describes the integration boundary: Germ's neutral prompt compiler, its measured
local signal check, and the Oída-owned re-listening bridge. Germ does not load an
audio-understanding model.

## POST /listener/enhance

Normalizes an editable prompt and returns non-destructive suggestions. It never
injects SFX/music/voice assumptions or silently expands the negative prompt.

## POST /listener/score

Scores a WAV file inside `GERM_ALLOWED_INPUT_ROOTS` using bounded local DSP
features and returns measured warnings and repair proposals. This endpoint is a
signal check, not semantic listening.

## POST /listener/relisten

Uses Oída's `/generation/relisten` route when the sound metadata carries an earlier
Oída generation id, preserving Oída's source/output route comparison. Otherwise it
starts with `/gateway/listen` in full response mode. The ordinary path returns an
editable prompt. Unremembered and incognito requests run privately and leave the
generation metadata and saved canvas unchanged. A refusal returns HTTP 423.

With `remember=true` outside incognito, the owner must confirm `retention_allowed`
before GERM calls `/memory/remember`. Matching audio, event, shared record and prompt
receipts permit a compact link under `extensions["germ.relisten"]`. A selected excerpt
is temporary even when the account is saved. Native re-listening has its own
[explicit memory selection and receipt](spectral-generation.md#native-digital-listen-back-api).

```json
{
  "audio_path": "output/audio/cultivated.wav",
  "metadata_path": "output/metadata/cultivated.json",
  "route_preset": "generative",
  "intent": "variation",
  "remember": false
}
```

## GET /wavetables

Lists wavetable assets from `output/wavetables/`.

## GET /wavetables/{wavetable_id}

Returns one wavetable metadata record.

## GET /wavetables/{wavetable_id}/data

Returns the raw float wavetable data.

## POST /wavetables/convert

Converts an allowed source WAV into a `germ_wavetable` metadata/data pair.

## POST /wavetables/prompt

Builds a wavetable-focused prompt contract, generates source audio, and converts it
into one or more wavetable assets.

## POST /wavetables/mutate

Renders a parent wavetable, mutates the render through audio-to-audio, and converts
the result into child wavetable assets with lineage.

## POST /wavetables/render

Renders a wavetable to a stereo WAV source for use in germ.

## POST /wavetables/import

Imports a WAV stack as a wavetable.

## GET /wavetables/{wavetable_id}/export

Exports a wavetable as `gwt`, `wav-stack`, `single-cycle`, or `metadata` using the
`format` query parameter.

## GET /library

The editable list covers local output. Use `offset` and `limit` to page,
`fields` to select columns and `If-None-Match` to revalidate the response.

`GET /workspace/library` also includes read-only external audio. It accepts
`offset` and `limit` and returns `count`, `total_count` and `items`. The default
returns the full permitted index up to 5,000 entries. Links to children on
other pages remain available. Requests recheck listening permissions.

The in-memory inventory refreshes changed directories on access and checks
for in-place file edits in the background at most once every five seconds
while in use. The next request after that check sees the changes. Explicit
audio resolution verifies the source independently. No migration is required.

For automatic Petri previews, `GET /files/{path}?preview_rate=48000` checks
the source and decoded size at the requested playback rate. Unverifiable
sizes, clips over 120 seconds and files over 32 MiB encoded or decoded
return 413. Ordinary playback can still request the original file by range.

Sample local Library response

```json
{
  "count": 2,
  "items": [
    {
      "id": "gravel_footsteps_1234abcd",
      "provider": "stable_audio_mlx",
      "model": "sm-sfx",
      "mode": "text-to-audio",
      "prompt": "dry gravel footsteps",
      "duration": 4.0,
      "seed": 12345,
      "status": "done",
      "audio_file": "output/audio/gravel_footsteps_1234abcd.wav",
      "metadata_file": "output/metadata/gravel_footsteps_1234abcd.json",
      "audio_exists": true
    }
  ],
  "audio_dir": "output/audio",
  "metadata_dir": "output/metadata"
}
```

## Result Shape

```json
{
  "job_id": "uuid",
  "status": "done",
  "audio_files": ["output/audio/example.wav"],
  "metadata_files": ["output/metadata/example.json"],
  "seed": 12345,
  "duration": 4.0,
  "sample_rate": 44100
}
```

## GET /files/{file_path}

Serves generated media files (audio and images) under `output/` so the local dashboard
can preview them. Only media extensions are served — metadata JSON and other files are
not exposed over GET. Requests outside the configured output directory are rejected.

## POST /metadata/read

Reads one metadata JSON object for the local dashboard without exposing prompts and
lineage records through the public file GET route:

```json
{
  "path": "output/metadata/example.json"
}
```

The path must identify a JSON file under `output/`. Browser requests from foreign
origins are rejected by the local-origin middleware.

## POST /files/reveal

macOS-only helper for the local dashboard:

```json
{
  "path": "output/audio/example.wav"
}
```

The server only reveals files inside the configured output directory.

## POST /files/rename

```json
{
  "audio_path": "output/audio/example.wav",
  "metadata_path": "output/metadata/example.json",
  "new_stem": "renamed_example"
}
```

Renames the audio file (and its actual metadata companion, when one exists) to a sanitized stem and
rewrites storage paths inside the metadata JSON. Canonical `sound_id`, lineage,
and Earworm identifiers remain stable. Same-name metadata is discovered even
when the caller omits it, and only a metadata object that actually identifies
the audio can be used. Matching deferred-latent locators are rewritten. A
verified written MASA sidecar is refreshed transactionally in place; a failed
companion write rolls the rename back. Sounds remembered in Akousmata, or with
an unresolved requested memory write, are refused because moving their audio
could break the shared record's immutable file locator.

For journaled generations, the job and receipt API follow a successful
rename. The lifecycle file retains its original bytes. The returned
`recorded_paths` lists those original paths when the current locations differ.
A failed journal update rolls back the rename and companions. Edits wait
until the job has settled.

Processing and Performance outputs with `retained_group` belong to a retained
render. Renames, direct metadata changes and deletes for these paths return
HTTP 409 even when the caller omits the metadata. Create an independent
copy to edit. Mixed bulk deletes are checked before any file is removed.

## POST /files/delete

```json
{
  "items": [
    {
      "audio_path": "output/audio/example.wav",
      "metadata_path": "output/metadata/example.json"
    }
  ]
}
```

Best-effort bulk delete of audio output files and their explicitly supplied,
verified metadata companions (max 500 items per request). The primary path must
use a supported audio extension. If companion metadata exists, its exact path
is required; a verified written MASA sidecar is then deleted with that local
record. Remembered or unresolved requested Akousmata are refused because their
shared `file://` locator must remain valid. Unrelated JSON and unresolved
sidecar evidence are preserved.

## Spectral generation and playback sessions

`POST /playback-session` grants a same-origin browser a temporary 15-minute playback session. `DELETE /playback-session` revokes it. Audio responses, including `/files/{file_path}` and `/library/audio/{key}`, refuse playback without this grant; loading any HTML document resets the grant. The cookie has no persistent expiry and the server keeps grants only in memory. Digital owner file resolution and listening do not grant hardware playback.

`GET /workspace/spectral/sources` lists currently retained observation series and authorized complex STFT views. `POST /workspace/spectral/audify` and `POST /workspace/spectral/frame` accept `{selection, sample_rate, duration, gain, seed}` and submit existing generation jobs. Selection descriptors come from the sources route and are revalidated before rendering and publication. Missing series values are refused. Direct audification requires multiple points and uniform timestamps or explicit linear resampling; filtered point-count reduction is not admitted.

CPU `additive`, `chirp`, `band-noise`, `fm`, and `pulse` accept `source.synthesis.sample_rate` in 44100, 48000, 96000, 192000 Hz. Other providers retain their native clock. See `docs/spectral-generation.md` for bounds, recipes and evidence limitations.


### Optional generation scores

Set `post_rank` to true on a generation request to send each saved take’s first
ten seconds and up to 500 prompt characters to the configured local Oída judge.
The returned `candidate_scores` and job metrics identify the take by index and
hash. Scores do not change recording order or human selection. Missing judges
leave the take available. Mock renders request synthetic scores.

Synchronous generation waits for optional scores after releasing the render
worker. For queued generation, audio completion and ranking completion are
separate. Read `GET /jobs/{job_id}/ranking` for ordered `candidate_scores`
and status. Active states are `pending`, `queued` and `running`. Terminal
states are `complete`, `partial`, `unavailable`, `cancelled`, `busy` or
`interrupted`. A job without a ranking request reports `not_scheduled`.
One local worker admits up to eight outstanding score batches. A restart
marks unfinished ranking interrupted and preserves the generation.

Use `POST /jobs/{job_id}/ranking/cancel` to signal an admitted score batch.
The returned `accepted` flag acknowledges the signal. The worker checks
cancellation between takes and asks the judge to stop an active operation.
Check the final ranking status separately. No generation files are removed.

### Render receipts

`GET /models` lists execution controls by model and distinguishes provider
availability from ready checkpoints. Saved metadata keeps `requested_duration`
and records the WAV's frame count, channels, sample rate and actual length in
`rendered_audio` when measurable. `execution_controls` describes the settings
passed to the provider and marks fixed, unused or remotely determined controls.
An absent remote seed header leaves the execution seed unknown.
`metrics.renders` on the job receipt lists measured takes in order. Top-level
result duration and sample rate describe the first measured take.
