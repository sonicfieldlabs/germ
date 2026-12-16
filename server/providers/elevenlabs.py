"""One owner-approved POST. Never follow redirects, retry, poll or substitute."""

import hashlib
from http.client import HTTPSConnection
import io
import json
import time
from server.providers.base import AudioGenerationProvider
from server.generation import hosted
from server.schemas import GenerationResult


def post(wire, key, cancelled):
    conn = HTTPSConnection("api.elevenlabs.io", timeout=60)
    deadline = time.monotonic() + 120
    try:
        conn.request(
            "POST",
            wire["path"],
            body=json.dumps(wire["body"]).encode(),
            headers={"Content-Type": "application/json", "xi-api-key": key, "Accept": "audio/mpeg"},
        )
        response = conn.getresponse()
        if response.status != 200:
            return response.status, b""
        if response.headers.get_content_type() not in {"audio/mp3", "audio/mpeg"}:
            raise ValueError
        data = bytearray()
        while True:
            if cancelled() or time.monotonic() >= deadline:
                raise TimeoutError
            chunk = response.read1(65536)
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > 8 * 1024 * 1024:
                raise ValueError
        if response.length:
            raise ValueError
        return 200, bytes(data)
    finally:
        conn.close()


def decode(raw, duration):
    import numpy as np
    import soundfile as sf

    if not 0 < len(raw) <= 8 * 1024 * 1024:
        raise ValueError
    with sf.SoundFile(io.BytesIO(raw)) as f:
        if (
            f.format != "MP3"
            or f.subtype != "MPEG_LAYER_III"
            or f.samplerate != 44100
            or f.channels not in (1, 2)
        ):
            raise ValueError
        samples = f.read(round((duration + 0.5) * 44100) + 1, always_2d=True)
        if (
            abs(len(samples) / 44100 - duration) > min(0.5, duration * 0.25)
            or not np.isfinite(samples).all()
            or not np.any(samples)
        ):
            raise ValueError
    dst = io.BytesIO()
    sf.write(dst, samples, 44100, format="WAV", subtype="FLOAT")
    return dst.getvalue(), len(samples), samples.shape[1]


class ElevenLabsProvider(AudioGenerationProvider):
    provider_id = "elevenlabs"

    def is_available(self):
        # Explicit owner review is always required. Discovery never opens Keychain.
        return False

    def list_models(self):
        return list(hosted.LIMITS)

    def load_model(self, *args, **kwargs):
        raise ValueError("Explicit hosted review required")

    audio_to_audio = inpaint = continue_audio = load_model

    def generate(self, request):
        jid = request.job_id
        grant = request._hosted
        if not grant or not jid:
            raise ValueError("Missing owner grant")
        intent, (binding, expires) = grant
        request._hosted = None

        def cancelled():
            return self.is_job_cancelled(jid)

        def mark(state, possible, **extra):
            self.storage.update_job(
                jid,
                metrics=dict(
                    remote_outcome=state,
                    possible_charge=possible,
                    remote_cancel_confirmed=False,
                    automatic_replay=False,
                    **extra,
                ),
            )

        mark("not_dispatched", False)
        key = hosted.credential()
        if (
            cancelled()
            or not hosted.enabled()
            or time.monotonic() >= expires
            or intent.binding() != binding
            or (request.provider, request.model, request.prompt, request.duration)
            != (intent.provider, intent.model, intent.prompt, intent.duration)
        ):
            raise ValueError("Hosted request expired, cancelled or changed")
        mark(
            "unknown",
            True,
            approval_sha256=hashlib.sha256(
                json.dumps(binding, sort_keys=True).encode()
            ).hexdigest(),
        )
        try:
            status, data = post(intent.wire(), key, cancelled)
        except Exception:
            raise ValueError(
                "Remote outcome unknown. Do not resend. Check the provider account."
            ) from None
        if status != 200:
            if 400 <= status < 500:
                mark("rate_limited" if status == 429 else "refused", False, http_status=status)
            raise ValueError(
                "Hosted request failed. Check the retained request before further action."
            )
        mark("response_received", True, http_status=200)
        if cancelled():
            raise ValueError("Local cancellation. Charges may apply.")
        try:
            wav, frames, channels = decode(data, intent.duration)
        except Exception:
            raise ValueError("Invalid hosted audio. Charges may apply.") from None
        audio, metadata = self.storage.reserve_paths(
            request=request, mode="text-to-audio", job_id=jid, count=1
        )[0]
        receipt = dict(
            model=intent.model,
            format=intent.output_format,
            parent_sha256=hashlib.sha256(data).hexdigest(),
            output_sha256=hashlib.sha256(wav).hexdigest(),
            frames=frames,
            channels=channels,
            sample_rate=44100,
            transform="MP3 decoded to float32 WAV without resampling or normalization",
            terms="https://elevenlabs.io/music-terms"
            if intent.model == hosted.MUSIC
            else "https://elevenlabs.io/terms-of-use",
            restrictions="Plan and input rights apply. No automatic publication or library reuse.",
            qualification="unqualified",
        )
        try:
            if cancelled():
                raise ValueError("Local cancellation. Charges may apply.")
            audio.write_bytes(wav)
            self.storage.write_metadata(
                metadata_path=metadata,
                request=request,
                mode="text-to-audio",
                provider=self.provider_id,
                model=intent.model,
                seed=None,
                output_audio_path=audio,
                sample_rate=44100,
                status="done",
                extra={"hosted": receipt},
            )
        except Exception:
            if not metadata.exists():
                audio.unlink(missing_ok=True)
            raise
        result = GenerationResult(
            job_id=jid,
            status="done",
            provider=self.provider_id,
            model=intent.model,
            mode="text-to-audio",
            duration=frames / 44100,
            sample_rate=44100,
            audio_files=[self.storage.relative_path(audio)],
            metadata_files=[self.storage.relative_path(metadata)],
        )
        self.storage.record_result(result)
        return result
