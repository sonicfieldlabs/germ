"""ACE-Step behind GERM's existing bounded queue, cancellation and lineage writer."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from akousma.resource_admission import admitted
from akousma.residency import ResidentPool
from server.providers.base import AudioGenerationProvider, admission_checkpoint
from server.schemas import GenerationResult
from server.ace.deployment import deployment, validate_request
from server.ace.contract import sha, validate_output


class ACEStepProvider(AudioGenerationProvider):
    provider_id = "ace_step"

    def is_available(self):
        try:
            deployment()
            self.last_error = None
            return True
        except (ValueError, OSError, KeyError) as exc:
            self.last_error = str(exc)
            return False

    def list_models(self):
        return ["acestep-v15-turbo"] if self.is_available() else []

    def load_model(self, model_id, device="auto"):
        if model_id != "acestep-v15-turbo":
            raise ValueError("Unknown ACE-Step checkpoint")
        deployment(verify=True)
        self.loaded_model_id = None
        self.current_device = "mlx/mps"
        return dict(
            provider=self.provider_id,
            model=model_id,
            device=self.current_device,
            status="ready",
            detail="Prepared isolated Turbo worker; weights load per job",
        )

    def generate(self, request):
        return self._run(request, "text-to-audio")

    def audio_to_audio(self, request):
        return self._run(request, "audio-to-audio")

    def inpaint(self, request):
        return self._run(request, "inpainting")

    def continue_audio(self, request):
        raise ValueError("Turbo continuation is not admitted; select Stable Audio")

    @admitted("germ", checkpoint=admission_checkpoint)
    def _run(self, request, mode):
        with ResidentPool("germ").use(
            "ace_step_provider", 16384, checkpoint=lambda: admission_checkpoint(self, request)
        ):
            return self._run_reserved(request, mode)

    def _run_reserved(self, request, mode):
        started = time.monotonic()
        config = deployment(verify=True)
        verification = time.monotonic() - started
        source_path, source_hash = validate_request(request, mode, self.storage)
        if not request.job_id:
            raise ValueError("Submit through the GERM job service")
        fields = request.model_dump()
        seed = request.seed if request.seed >= 0 else self.storage.random_seed()
        fields["seed"] = seed
        if source_path:
            fields["input_audio_path"] = str(source_path)
        worker = Path(__file__).parents[1] / "ace/worker.py"
        if str(worker) not in config["files"]:
            raise ValueError("Worker missing from admission")
        audio, metadata = self.storage.reserve_paths(
            request=request, mode=mode, job_id=request.job_id, count=1
        )[0]

        def check():
            if self.is_job_cancelled(request.job_id):
                raise RuntimeError("ACE-Step job cancelled")

        try:
            with tempfile.TemporaryDirectory(prefix="germ-ace-") as directory:
                root = Path(directory)
                req = root / "request.json"
                receipt = root / "receipt.json"
                output = root / "output.wav"
                req.write_text(
                    json.dumps(
                        dict(
                            checkpoints=config["checkpoints"],
                            output=str(output),
                            mode=mode,
                            request=fields,
                        )
                    )
                )
                with (root / "worker.log").open("w") as log:
                    started = time.monotonic()
                    process = subprocess.Popen(
                        [config["python"], "-IB", str(worker), str(req), str(receipt)],
                        cwd=root,
                        env={
                            **{
                                k: os.environ[k]
                                for k in ("PATH", "HOME", "TMPDIR")
                                if k in os.environ
                            },
                            "HF_HUB_OFFLINE": "1",
                            "PYTHONDONTWRITEBYTECODE": "1",
                        },
                        stdout=log,
                        stderr=log,
                        start_new_session=True,
                    )
                    try:
                        deadline = time.monotonic() + 300
                        while process.poll() is None:
                            check()
                            if time.monotonic() > deadline:
                                raise TimeoutError("ACE-Step exceeded its 300-second deadline")
                            time.sleep(0.1)
                        check()
                        if process.returncode:
                            detail = (root / "worker.log").read_text(errors="replace")[-4000:]
                            raise ValueError(
                                "Conditioning exceeds the encoder token limit; shorten the context"
                                if "Conditioning exceeds the encoder token limit" in detail
                                else "ACE-Step generation failed; no output admitted"
                            )
                        completed = time.monotonic()
                        value = json.loads(receipt.read_text())
                        validate_output(
                            output,
                            fields,
                            mode,
                            config["files"][str(worker)],
                            source_hash,
                            completed - started,
                            value,
                        )
                        rate = value["sample_rate"]
                        check()
                        output.replace(audio)
                    finally:
                        if process.poll() is None:
                            process.terminate()
                            try:
                                process.wait(timeout=3)
                            except subprocess.TimeoutExpired:
                                process.kill()
                                process.wait()
                if source_path and sha(source_path) != source_hash:
                    raise ValueError("Source changed during generation")
                self.storage.write_metadata(
                    metadata_path=metadata,
                    request=request,
                    mode=mode,
                    provider=self.provider_id,
                    model=request.model,
                    seed=seed,
                    output_audio_path=audio,
                    sample_rate=rate,
                    status="done",
                    extra={
                        "ace_step": {
                            **value,
                            "verification_s": verification,
                            "worker_s": completed - started,
                            "validation_s": time.monotonic() - completed,
                            "revision": config["revision"],
                            "runtime_commit": config["runtime_commit"],
                            "evaluation_sha256": config["evaluation_sha256"],
                            "worker_sha256": config["files"][str(worker)],
                            "input_sha256": source_hash,
                            "lineage": request.lineage,
                            "requested_as": config["requested_as"],
                            "repository": config["repository"],
                            "semantics": "Generated music; not new evidence about the source environment",
                        }
                    },
                )
        except Exception:
            if not metadata.exists():
                audio.unlink(missing_ok=True)
            raise
        result = GenerationResult(
            job_id=request.job_id,
            status="done",
            provider=self.provider_id,
            model=request.model,
            mode=mode,
            seed=seed,
            duration=request.duration,
            sample_rate=rate,
            audio_files=[self.storage.relative_path(audio)],
            metadata_files=[self.storage.relative_path(metadata)],
        )
        self.storage.record_result(result)
        return result
