# Reading generation capabilities

GET /models returns provider rows. GET /capabilities retains them as legacy_models. Each row adds
a capabilities map keyed by model ID, including descriptions for unprovisioned optional models.
GET /workspace/capabilities carries the same capability object on each applicable generator.

Use the existing provider and model IDs for requests. Check the model's state.available and
provider ready_models before offering it. Provider availability alone concerns the runtime.
Check state.simulated independently. On older servers use the existing controls and readiness
fields. A missing value or null leaves a fact unknown.

The controls object describes the operation, duration and seed semantics, adjustable and fixed
parameters, edit limits and cancellation. Workspace operations use generate, variation, inpaint
and continue. The existing provider operations retain their transport names. An MLX bundle
without an encoder offers generation only. Turbo uses eight steps and CFG 1, supports one
inpaint interval and has no continuation. A request still goes through the job validator.

A manifest_checked deployment passed structural checks. Its evaluation digest is a reference.
Execution still verifies artifact bytes and acquires resources. Use the reason_code and reason
to distinguish missing prerequisites, research restrictions, temporary contention and a
reservation above budget. Managed MiB are separate from physical RAM and device measurements.
External execution requires the caller to apply its consent and spending policy.
