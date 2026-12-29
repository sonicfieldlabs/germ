# Runtime dependencies

GERM requires `auditum>=0.3.0`, `akousma>=0.13.0`, and `akouo-contract>=0.13.2`. Its optional
spectral extra requires `akousmata>=0.12.0` on Python >=3.11. These packages
supply retained covenant policy and checked object resolution. Verify the
versions installed by each owner before assuming cross-owner parity.

`uv.lock` selects the three wheels under `vendor/`. Run
`python3 scripts/verify_vendor.py` with Python 3.11+ before installation.
The check compares the wheel bytes, internal metadata, both vendor manifests,
project paths and lock entries. A successful lock resolution alone can miss a
replacement wheel with the same version and filename.

See the [baseline procedure](baseline.md) for clean installation and the
[build notes](../vendor/NOTICE.md) for the source state of each wheel.

Object reads pass the record's content hash to the shared resolver. External file
references remain governed by GERM's host policy. Check separate and composed
owners without resyncing an active owner or changing its memory, credentials,
models or generated media.

The optional Python provider selects Stable Audio 3 at immutable upstream commit
`fa5ee841dd49bae0fa361fac26904adc27fd400e`. The manifest, lock and source-review
entry must agree. `scripts/audit_dependencies.py` audits registry transitive
dependencies and separately records the unindexed Git source review.

## Optional Python provider

The pinned upstream package requires Torch and Torchaudio 2.7.1. GERM
explicitly overrides them with Torch 2.13.0 and Torchaudio 2.11.0, alongside
TorchCodec 0.17.0. A locked install resolves those overrides. In this extra,
`uv pip check` still reports both upstream requirement conflicts. The base,
development, spectral and room installs do not need these overrides.

The optional native smoke check covers SDK import and a synthetic CPU audio
round trip. Qualify model loading, inference and the selected accelerator
separately before relying on this combination. Review the source and runtime
again when changing the override pair. Dependency advisory checks and
override compatibility are separate checks.
