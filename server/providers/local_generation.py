"""Admitted generation through the same job queue, receipts and Herbarium paths."""

import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from http.client import HTTPConnection
from pathlib import Path

from akousma.residency import ResidentPool
from akousma.resource_admission import admitted

from server.audio_format import reducing_depth, write_wav
from server.generation.deployment import MODELS, WORKER, deployment
from server.providers.base import AudioGenerationProvider, admission_checkpoint
from server.schemas import GenerationResult


def flash(port, render, check, progress, api=None, *, keep=lambda: False, bind=None):
    def call(path, payload=None, audio=False):
        connection = HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            connection.request(
                "GET" if payload is None else "POST",
                "/api" + path if path in ("/identity", "/info") else "/api/sessions" + path,
                None if payload is None else json.dumps(payload),
                {"Content-Type": "application/json"},
            )
            result = connection.getresponse()
            limit = (32 if audio else 2) * 1024**2
            data = result.read(limit + 1)
            if not 200 <= result.status < 300 or len(data) > limit:
                raise ValueError("Local song service rejected the request")
            return data if audio else json.loads(data or b"{}")
        finally:
            connection.close()

    if api is None:
        if call("/identity").get("service") != "acemusic":
            raise ValueError("Unexpected service on configured port")
        info = call("/info")
        if info.get("readiness") != "ready" or info.get("busy"):
            raise ValueError("Flash service is not ready")
    api = api or call
    if bind:
        check()
    try:
        created = api("", render)
        session = created["id"]
    except (OSError, KeyError, ValueError) as exc:
        raise ValueError(
            "Flash dispatch unresolved. Inspect native sessions before retrying."
        ) from exc
    if not re.fullmatch("[A-Za-z0-9_-]{1,96}", session):
        raise ValueError("Invalid song identity")
    path = "/" + session
    stopping = False
    since = 0
    score = ""
    try:
        if bind:
            bind(session, created["options"]["seed"])
        progress(session, 0)
        while True:
            check()
            if not stopping and keep():
                api(path + "/stop", {})
                stopping = True
            response = api(path + "/events?since=" + str(since))
            for event in response["events"]:
                if event.get("id", session) != session:
                    raise ValueError("Song identity changed")
                if event["seq"] <= since:
                    continue
                since = event["seq"]
                if event["event"] == "audio":
                    progress(session, min(1, event["end"] / 48000 / render["duration"]))
                if event["event"] == "abc_final":
                    score = event["text"]
            if response["status"] in ("complete", "stopped"):
                if len(response["events"]) == 256:
                    continue
                break
            if response["status"] in ("failed", "paused"):
                raise ValueError("Local song stopped without completion")
            time.sleep(0.3)
    except Exception:
        if not stopping:
            api(path + "/stop", {})
        raise
    return session, api(path + "/flac", audio=True), score, response["status"]


class LocalGenerationProvider(AudioGenerationProvider):
    def __init__(self, storage, provider):
        super().__init__(storage)
        self.provider_id = provider

    def list_models(self):
        return [MODELS[self.provider_id]]

    def is_available(self):
        try:
            config = deployment(self.provider_id, self.list_models()[0])
            self.last_error = f"{config['profile']} · {config['license']} · {config['revision']}"
            return True
        except (OSError, ValueError, KeyError, TypeError):
            self.last_error = "Missing or unqualified deployment. Check GERM_GENERATORS_CONFIG and research profile."
            return False

    def load_model(self, model_id, device="auto"):
        config = deployment(self.provider_id, model_id, verify=True)
        self.current_device = config["runtime_backend"]
        return dict(
            provider=self.provider_id, model=model_id, device=self.current_device, status="ready"
        )

    def audio_to_audio(self, request):
        raise ValueError("Only text-to-audio is admitted")

    inpaint = continue_audio = audio_to_audio

    @admitted("germ", checkpoint=admission_checkpoint)
    def generate(self, request):
        import numpy as np
        import soundfile as sf

        provider = self.provider_id
        if (
            not request.job_id
            or request.batch_size != 1
            or not 1 <= request.duration <= 30
            or request.lora
        ):
            raise ValueError("Submit one 1–30 second text render through the job service")
        start_verify = time.monotonic()
        config = deployment(provider, request.model, verify=True)
        verified = time.monotonic()
        seed = request.seed if request.seed >= 0 else self.storage.random_seed()
        lyrics = request.source.get("music", {}).get("lyrics", "")
        if not isinstance(lyrics, str) or len(lyrics) > 4096:
            raise ValueError("Invalid lyrics")
        deadline = time.monotonic() + config["limits"]["max_job_seconds"]

        def check():
            if self.is_job_cancelled(request.job_id):
                raise InterruptedError("Generation cancelled")
            if time.monotonic() > deadline:
                raise TimeoutError("Render exceeded deadline")

        def progress(song, fraction):
            self.storage.update_job(request.job_id, metrics=dict(song_id=song, progress=fraction))

        receipt = {
            k: config[k]
            for k in ("license", "profile", "revision", "evaluation_sha256", "runtime_backend")
        }
        receipt["verification_seconds"] = verified - start_verify
        if provider == "kokoro":
            receipt.update(voice=config["voice"], language=config.get("language", "a"))
        if provider == "piper":
            receipt["voice"] = "checkpoint"
        receipt["checkpoint_sha256"] = config["files"][config["checkpoint"]]
        with (
            ResidentPool("germ").use(provider, 1024 * config["est_ram_gb"], checkpoint=check),
            tempfile.TemporaryDirectory(prefix="germ-render-") as tmp,
        ):
            root = Path(tmp)
            output = root / "render.wav"
            score = root / "score.abc"
            check()
            started_render = time.monotonic()
            if provider == "ace_music_flash":

                def bind(song, actual):
                    nonlocal seed
                    if type(actual) is not int or actual < 0:
                        raise ValueError("Missing Flash seed")
                    seed = actual
                    self.storage.update_job(
                        request.job_id, metrics=dict(song_id=song, actual_seed=seed)
                    )

                def keep():
                    job = self.storage.get_job(request.job_id)
                    return job and job.metrics.get("keep_partial")

                song, data, abc, state = flash(
                    config["port"],
                    dict(
                        caption=request.prompt,
                        duration=request.duration,
                        max_duration=request.duration,
                        seed=seed,
                        lyrics=lyrics,
                        abc=True,
                    ),
                    check,
                    progress,
                    keep=keep,
                    bind=bind,
                )
                from hashlib import sha256

                receipt.update(
                    song_id=song,
                    song_status=state,
                    actual_seed=seed,
                    flac_sha256=sha256(data).hexdigest(),
                    runtime_revision=config["runtime_revision"],
                )
                output.write_bytes(data)
                if abc:
                    score.write_text(abc)
            else:
                payload = root / "request.json"
                payload.write_text(
                    json.dumps(
                        dict(
                            provider=provider,
                            config=config,
                            prompt=request.prompt,
                            lyrics=lyrics,
                            seed=seed,
                            duration=request.duration,
                        )
                    )
                )
                env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR") if k in os.environ}
                env.update(
                    HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", PYTHONDONTWRITEBYTECODE="1"
                )
                process = subprocess.Popen(
                    [config["python"], str(WORKER), str(payload)],
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                try:
                    while process.poll() is None:
                        check()
                        time.sleep(0.1)
                    if process.returncode:
                        raise ValueError("Generator failed in the admitted worker environment")
                finally:
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(2)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()
            check()
            if output.is_symlink() or not output.is_file() or output.stat().st_size > 64 * 1024**2:
                raise ValueError("Invalid render artifact")
            info = sf.info(output)
            if provider == "ace_music_flash":
                if (
                    info.format != "FLAC"
                    or info.channels != 2
                    or info.samplerate != 48000
                    or info.duration > request.duration + 1
                ):
                    raise ValueError("Invalid Flash audio layout or duration")
                self.storage.update_job(
                    request.job_id,
                    metrics=dict(song_status=state, flac_sha256=receipt["flac_sha256"]),
                )
            if (
                not 0 < info.duration <= 60
                or not 8000 <= info.samplerate <= 96000
                or info.channels not in (1, 2)
            ):
                raise ValueError("Render exceeds audio limits")
            samples, rate = sf.read(output, always_2d=True)
            if (
                not samples.size
                or not np.isfinite(samples).all()
                or np.max(np.abs(samples)) > 1.001
            ):
                raise ValueError("Invalid render samples")
            if score.exists():
                if score.is_symlink() or score.stat().st_size > 524288:
                    raise ValueError("Invalid score artifact")
                receipt["abc"] = score.read_text()
                self.storage.update_job(request.job_id, metrics={"has_score": True})
            audio, metadata = self.storage.reserve_paths(
                request=request, mode="text-to-audio", job_id=request.job_id, count=1
            )[0]
            try:
                receipt["render_and_validation_seconds"] = time.monotonic() - started_render
                exported = write_wav(
                    audio, samples, rate, "PCM_24", dither=reducing_depth(info.subtype, "PCM_24")
                )
                with output.open("rb") as original:
                    source = dict(
                        format=info.format,
                        subtype=info.subtype,
                        frames=info.frames,
                        sample_rate=rate,
                        channels=info.channels,
                        sha256=hashlib.file_digest(original, "sha256").hexdigest(),
                    )
                check()
                self.storage.write_metadata(
                    metadata_path=metadata,
                    request=request,
                    mode="text-to-audio",
                    provider=provider,
                    model=request.model,
                    seed=seed,
                    output_audio_path=audio,
                    sample_rate=rate,
                    status="done",
                    extra={
                        "generator": receipt,
                        "audio_io": {
                            "operation": "local_generation",
                            "source": source,
                            "channel_map": "preserve",
                            "output": exported,
                        },
                    },
                )
            except Exception:
                self.storage.discard_uncommitted([(audio, metadata)])
                raise
        result = GenerationResult(
            job_id=request.job_id,
            status="done",
            provider=provider,
            model=request.model,
            mode="text-to-audio",
            seed=seed,
            duration=info.duration,
            sample_rate=rate,
            audio_files=[self.storage.relative_path(audio)],
            metadata_files=[self.storage.relative_path(metadata)],
        )
        self.storage.record_result(result)
        return result
