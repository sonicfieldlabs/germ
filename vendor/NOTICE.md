These are unpublished local candidate wheels built from the canonical owners.
The package identities, source baselines and artifact digests are recorded in
`compatibility.json`. Use `scripts/verify_vendor.py` before a locked install.
Installation uses the vendored bytes and requires no sibling checkouts.

AKOÚŌ 0.13.2 used the recorded commit and Hatchling's default timestamp.
Auditum 0.2.0, Akousma 0.12.0, and Akousmata 0.11.0 were built deterministically
from their recorded owner commits with `SOURCE_DATE_EPOCH=1796947200`. Preserve
these exact artifacts until the owners provide committed replacements. Registry
publication and runtime rollout are separate.

Auditum is Apache-2.0. Earworm/akousma is MPL-2.0. Akousmata and AKOÚŌ are MIT.
License notices are preserved in the wheel metadata.
