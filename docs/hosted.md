# Reviewed hosted generation

Disabled unless GERM_ENABLE_ELEVENLABS=1. Both models are unqualified for live use.
Neither is a default, a local substitute, an Eval target or an automatic candidate.
Keep local selection independent. A bound workspace with a generation ID and a macOS
owner session with Swift and enrolled biometrics are required for human review.

Use the owner terminal command "python -m server.generation.hosted set" to enter a key
privately into macOS Keychain. Use "status" or "remove" in place of "set" to check or
delete that item. Select it with GERM_ELEVENLABS_KEYCHAIN=1. An ELEVENLABS_API_KEY
injected by the owner environment takes precedence. Remove that override at its source.
Never paste credentials into requests or config files. GET /external/elevenlabs/status
reports configuration and qualification without exposing credentials.

POST /external/elevenlabs/review with provider elevenlabs, a unique request_id,
model, prompt, duration in seconds and optional output_format mp3_44100_128.
The human checks the complete JSON and charge warning locally, then authenticates
with biometrics. Only the most recent approved request is valid. Submit once within
90 seconds through the same owner process. A restart discards unused approvals.

* POST /generate takes the same fields.
* POST /jobs/submit takes mode text-to-audio, the same request_id and the remaining
  fields inside request.
* POST /workspace/render takes mode prompt, the same request_id, prompt and duration.
  Select eleven-sfx or eleven-music explicitly. Both use the fixed MP3 format.
  Memory, attached audio and agent context are unsupported.

[Sound Effects](https://elevenlabs.io/docs/api-reference/text-to-sound-effects/convert)
uses eleven_text_to_sound_v3 for 0.5–30 seconds with a local 450-character limit.
[Music](https://elevenlabs.io/docs/api-reference/music/compose) uses music_v2_5
for 3–380 seconds with up to 4,100 characters. GERM caps the provider's 600-second
limit at its own duration bound. Only the prompt, model, duration and format leave
the owner alongside authentication. Provider logging can apply.

Before approving, check the [service terms](https://elevenlabs.io/terms-of-use)
and [music restrictions](https://elevenlabs.io/music-terms), including current
plan, attribution, input rights, distribution and library restrictions. Keep artist
and songwriter names, track and album titles and protected lyrics out of music
prompts. Approval does not grant publication or reuse rights.

GET /jobs/requests/{request_id} locates retained work. A duplicate is refused.
Inspect the job and lifecycle receipt. A local cancellation cannot establish remote
cancellation. If the outcome is unknown, reconcile usage with the provider before any
further action. No automatic retries or failover. The hosted record preserves the MP3
parent digest and the decoded float WAV digest. It records no measured source evidence.
