# Local CPU and package baseline

From a source checkout, use Python 3.11+, uv and Node.js 22.20+.
The following POSIX commands use a new environment. Keep the same Python,
Node, machine and power settings when comparing timings.

```sh
(
  set -e
  export UV_PROJECT_ENVIRONMENT="$(mktemp -d)/env"
  python3 scripts/verify_vendor.py
  uv sync --locked --no-editable --extra dev --extra spectral
  uv run --no-sync pytest -q -rs
  uv run --no-sync ruff check server tests scripts clients
  node scripts/smoke_dashboard.mjs
  uv run --no-sync python scripts/baseline.py --installed --runs 5
)
```

The project test suite uses source imports. The final command uses isolated
Python processes and checks the non-editable installation, including the
dashboard, Instruments, playback client and offline granular processor. With
the development environment active, omit `--installed` to measure source
changes before rebuilding. The runner prints JSON and discards its temporary
recordings, store and job journal. Keep local results under ignored `reports/`.

For extended local conformance, add `--extra room` to the sync and set
`GERM_TEST_MASA_VALIDATOR` to an absolute path to the installed MASA validator
entry point before running pytest. See [processing validation](processing-adapter.md).
Without these inputs, inspect the reported skips. The separate optional native
workflow exercises the Python provider SDK and synthetic Torch audio.

## Measurements

Each trial starts a fresh Python process with a private home and no inherited
provider configuration. The FastAPI test client handles requests in process.
No network server, model weights, playback device or microphone is needed.

| JSON key | Timed operation |
| --- | --- |
| `startup_to_health` | Import the app, enter its lifespan and receive the first health response. Excludes interpreter launch. |
| `health` | Second health request |
| `additive` | Generate and commit one second of 440 Hz mono PCM at 44.1 kHz |
| `granular` | Process the tone through the seeded Node worklet host at 40 grains/s, 30 ms Gaussian grains, including subprocess startup |
| `time_mix` | Render eight quarter-second events into two seconds of stereo at 120 BPM |
| `library_first` | First Library request with three outputs and 128 synthetic external WAV files |
| `library_304` | Repeat the Library request with its ETag and require HTTP 304 |

Each trial uses seed 42. WAV checks cover rate, sample width, channels, frames,
non-silence and the reference tone's dominant frequency. PCM hashes must agree
across trials within a run. Compare medians and individual trials on the same
host. CI checks successful execution and repeatability, with no machine-specific
speed threshold. Timing includes application work such as metadata writes.
Browser scheduling, live capture, neural inference and perceptual quality require
separate measurements.
