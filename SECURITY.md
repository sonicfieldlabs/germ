# Security Policy

## Supported Versions

Security fixes target the current `main` branch and the latest tagged minor
release. Older release lines receive fixes only when explicitly announced.

## Reporting a Vulnerability

Please report security issues privately to Sonic Field Labs before public
disclosure. Include the affected commit, local configuration, reproduction
steps, and whether generated audio, model files, or listening records can be
exposed.

## Local-First Boundary

GERM is a local sidecar. Its optional Python provider loads model and LoRA files
only through configured model roots. Treat every model artifact as executable
input: use the official Safetensors releases, verify provenance, and do not load
untrusted pickle-based checkpoints.

The default server binds to `127.0.0.1`, validates Host headers, and rejects
foreign browser origins for state-changing requests. Audio and metadata routes
normalize paths and require resolved files to remain inside their configured
input, output, metadata, model, upload, or scratch roots before filesystem
access. Upload writes are confined to managed upload or scratch directories.

## Dependency checks

CI checks the locked registry dependency graph without advisory suppressions.
The [dependency policy](advisory-exceptions.json) separately identifies the
pinned Git source, review window and conditions that invalidate it. The CI
check fails if the review expires or the source changes. The historical
Torch policy under test fixtures only exercises the validator.

Read the [optional runtime compatibility notes](docs/dependencies.md) before
installing the Python provider. The CPU fixture covers synthetic audio and
SDK imports. Model weights, accelerator support and inference need separate
verification.
