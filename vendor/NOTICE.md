These are unpublished local candidate wheels built from the canonical owners.
The package identities, source baselines and artifact digests are recorded in
`compatibility.json`. Use `scripts/verify_vendor.py` before a locked install.
Installation uses the vendored bytes and requires no sibling checkouts.

All three wheels were reproduced byte for byte with Hatchling 1.33.0.
AKOÚŌ 0.13.2 used the recorded commit and Hatchling's default timestamp.
Akousma 0.11.3 and Akousmata 0.10.4 used the owners' development sources
and `SOURCE_DATE_EPOCH=1796947200`. Their base commits alone cannot recreate
those changes. Preserve these exact artifacts until the owners provide
committed replacements. Registry publication and runtime rollout are separate.

Earworm/akousma is MPL-2.0. Akousmata and AKOÚŌ are MIT. License notices are
preserved in the wheel metadata.
