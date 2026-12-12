from __future__ import annotations

import os
import re
from hashlib import file_digest
import json
import tempfile
from server.generation.mlx_profile import profile
import platform
import signal
import subprocess
import time
import wave
from pathlib import Path

from server.config import Settings
from server.providers.base import AudioGenerationProvider, admission_checkpoint
from akousma.resource_admission import admitted
from akousma.residency import ResidentPool
from server.schemas import (
    AudioToAudioRequest,
    ContinueRequest,
    GenerateRequest,
    GenerationResult,
    InpaintRequest,
)


class StableAudioMLXProvider(AudioGenerationProvider):
    provider_id = "stable_audio_mlx"
    sample_rate = 44100

    def __init__(self, storage, settings: Settings) -> None:
        super().__init__(storage)
        self._resident_pool = ResidentPool("germ")
        self.settings = settings
        self.current_device = (
            "mlx" if platform.system() == "Darwin" and platform.machine() == "arm64" else "unknown"
        )

    def is_available(self) -> bool:
        if platform.system() != "Darwin" or platform.machine() != "arm64":
            self.last_error = "MLX provider requires Apple Silicon."
            return False
        if not self.sa3_binary().is_file() or not os.access(self.sa3_binary(), os.X_OK):
            self.last_error = (
                "MLX sa3 binary was not found or is not executable. "
                "Run scripts/install_mlx_provider.sh or set GERM_MLX_REPO_DIR."
            )
            return False
        self.last_error = None
        return True

    def list_models(self) -> list[str]:
        return ["sm-sfx", "sm-music", "medium", "medium-mlx"]

    def supports_lora(self):
        try:
            source = (self.mlx_dir() / "scripts/sa3_mlx.py").read_text()
        except (OSError, UnicodeError):
            return False
        return bool(re.search(r"""add_argument\(\s*['"]--lora['"]""", source))

    def _adapters(self, request):
        active = [item for item in request.lora if item.enabled]
        if active and not self.supports_lora():
            raise ValueError("Installed MLX command does not support LoRA adapters")
        slots, seen = [], set()
        for index, item in enumerate(active):
            path = self.storage.resolve_existing_model_file_path(item.path, label="LoRA checkpoint")
            if path in seen:
                raise ValueError("Duplicate LoRA checkpoints are ambiguous")
            seen.add(path)
            with path.open("rb") as stream:
                slots.append(
                    dict(
                        index=index,
                        sha256=file_digest(stream, "sha256").hexdigest(),
                        strength=item.strength,
                        step_range=item.step_range,
                    )
                )
        return slots

    def _verify_adapters(self, request, expected):
        if self._adapters(request) != expected:
            raise ValueError("MLX adapters changed during generation")

    def _bundle_ready(self, model_id: str, *, encoder=False) -> bool:
        root = self.mlx_dir() / "models" / "mlx"
        model = self._map_model(model_id)
        codec = "l" if model == "medium" else "s"
        files = ["t5gemma_f16.npz", f"dit_{model}_f16.npz", f"same_{codec}_decoder_f32.npz"]
        if encoder:
            files.append(f"same_{codec}_encoder_f32.npz")
        if not all((root / name).is_file() for name in files):
            self.last_error = (
                "MLX weights missing. Provision this model explicitly with the MLX installer."
            )
            return False
        return True

    def load_model(self, model_id: str, device: str = "auto") -> dict:
        if self._map_model(model_id) not in {"sm-music", "sm-sfx", "medium"}:
            raise ValueError(f"unknown MLX model: {model_id}")
        if not self.is_available() or not self._bundle_ready(model_id):
            return {
                "provider": self.provider_id,
                "model": model_id,
                "device": self.current_device,
                "status": "error",
                "detail": self.last_error,
            }
        # The worker exits after rendering. Selection alone never implies residency.
        self.loaded_model_id = None
        self.current_device = "mlx"
        return {
            "provider": self.provider_id,
            "model": model_id,
            "device": self.current_device,
            "status": "ready",
            "detail": "MLX loads weights in the sa3 subprocess.",
        }

    def generate(self, request: GenerateRequest) -> GenerationResult:
        return self._run_sa3(request, "text-to-audio")

    def audio_to_audio(self, request: AudioToAudioRequest) -> GenerationResult:
        return self._run_sa3(request, "audio-to-audio")

    def inpaint(self, request: InpaintRequest) -> GenerationResult:
        return self._run_sa3(request, "inpainting")

    def continue_audio(self, request: ContinueRequest) -> GenerationResult:
        inpaint_request = InpaintRequest(
            **request.model_dump(
                exclude={"source_duration", "target_duration", "duration", "job_id"}
            ),
            inpaint_ranges=[(request.source_duration, request.target_duration)],
            duration=request.target_duration,
            job_id=request.job_id,
        )
        return self._run_sa3(inpaint_request, "continuation")

    @admitted("germ", checkpoint=admission_checkpoint)
    def _run_sa3(self, request, mode: str) -> GenerationResult:
        with self._resident_pool.use(
            "sa3-mlx", 12288, checkpoint=lambda: admission_checkpoint(self, request)
        ):
            return self._run_reserved_sa3(request, mode)

    def _run_reserved_sa3(self, request, mode: str) -> GenerationResult:
        job_id = request.job_id or self.storage.new_job(
            mode, request.model_dump(exclude={"job_id"})
        )
        request = request.model_copy(update={"job_id": job_id})
        if self.is_job_cancelled(job_id):
            result = GenerationResult(
                job_id=job_id,
                status="cancelled",
                error="job cancelled",
                provider=self.provider_id,
                model=request.model,
                mode=mode,
            )
            self.storage.record_result(result)
            return result
        count = request.batch_size if mode == "text-to-audio" else 1
        paths = self.storage.reserve_paths(request=request, mode=mode, job_id=job_id, count=count)
        first_seed = request.seed if request.seed >= 0 else self.storage.random_seed()

        if request.seed >= 0 and first_seed + count - 1 > 4_294_967_294:
            return self.storage.write_error_metadata(
                request=request,
                mode=mode,
                job_id=job_id,
                error="batch seed exceeds the supported maximum",
                provider=self.provider_id,
                model=request.model,
            )

        if mode != "text-to-audio" and request.batch_size != 1:
            return self.storage.write_error_metadata(
                request=request,
                mode=mode,
                job_id=job_id,
                error="MLX editing modes currently require batch_size=1",
                provider=self.provider_id,
                model=request.model,
            )

        if not self.is_available() or not self._bundle_ready(
            request.model, encoder=mode != "text-to-audio"
        ):
            return self.storage.write_error_metadata(
                request=request,
                mode=mode,
                job_id=job_id,
                error=self.last_error or "MLX provider is not available",
                provider=self.provider_id,
                model=request.model,
            )

        try:
            adapters = self._adapters(request)
        except (OSError, ValueError) as exc:
            return self.storage.write_error_metadata(
                request=request,
                mode=mode,
                job_id=job_id,
                error=str(exc),
                provider=self.provider_id,
                model=request.model,
            )
        if isinstance(request, InpaintRequest) and len(request.inpaint_ranges) > 1:
            return self._run_multi_range_inpaint(
                request=request,
                mode=mode,
                job_id=job_id,
                paths=paths[0],
                first_seed=first_seed,
                adapters=adapters,
            )

        seeds = [
            first_seed + i if request.seed >= 0 or i == 0 else self.storage.random_seed()
            for i in range(count)
        ]
        share = (
            os.getenv("GERM_MLX_BATCH_RESIDENCY") == "1"
            and mode == "text-to-audio"
            and 2 <= count <= 4
            and not request.lora
            and self._map_model(request.model) in {"sm-sfx", "sm-music"}
            and request.duration <= 30
            and (self.mlx_dir() / ".venv/bin/python").is_file()
        )
        if not share:
            return self._run_items(request, mode, paths, seeds, adapters=adapters)
        # Scratch stays on the destination filesystem. A failed child or
        # cancellation removes all uncommitted items when this scope exits.
        with tempfile.TemporaryDirectory(dir=paths[0][0].parent) as directory:
            root = Path(directory)
            targets = [root / f"item-{i}.wav" for i in range(count)]
            manifest = root / "commands.json"
            manifest.write_text(
                json.dumps(
                    [
                        self._build_command(request, path, seed)[1:]
                        for path, seed in zip(targets, seeds, strict=True)
                    ]
                )
            )
            worker = Path(__file__).parents[1] / "generation/mlx_batch.py"
            started = time.monotonic()
            result = self._run_process(
                [str(self.mlx_dir() / ".venv/bin/python"), "-B", str(worker), str(manifest)],
                job_id=job_id,
            )
            result["wall_s"] = time.monotonic() - started
            return self._run_items(request, mode, paths, seeds, (targets, result))

    def _run_items(self, request, mode, paths, seeds, batch=None, adapters=None):
        job_id, first_seed = request.job_id, seeds[0]
        audio_files: list[str] = []
        metadata_files: list[str] = []
        for index, (audio_path, metadata_path) in enumerate(paths):
            if self.is_job_cancelled(job_id):
                result = GenerationResult(
                    job_id=job_id,
                    status="cancelled",
                    mode=mode,
                    provider=self.provider_id,
                    model=request.model,
                    error="job cancelled",
                    audio_files=audio_files,
                    metadata_files=metadata_files,
                    seed=first_seed,
                )
                self.storage.record_result(result)
                return result
            seed = seeds[index]
            try:
                command = self._build_command(request, audio_path, seed)
            except Exception as exc:
                return self.storage.write_error_metadata(
                    request=request,
                    mode=mode,
                    job_id=job_id,
                    error=str(exc),
                    provider=self.provider_id,
                    model=request.model,
                )

            started = time.monotonic()
            if batch:
                targets, common = batch
                process = dict(common)
                if not common["error"] and not common["returncode"]:
                    if not targets[index].is_file():
                        process["error"] = "MLX batch returned incomplete output"
                    else:
                        log = targets[index].with_suffix(".log")
                        process["stdout"] = (
                            log.read_text(errors="replace")[-20_000:] if log.is_file() else ""
                        )
                        targets[index].replace(audio_path)
            else:
                process = self._run_process(command, job_id=job_id)
            wall = time.monotonic() - started
            command_text = process["command"]
            stdout = process["stdout"]
            stderr = process["stderr"]
            returncode = process["returncode"]
            if process["error"] is not None:
                error = process["error"]
                status = "cancelled" if process.get("cancelled") else "error"
                audio_path.unlink(missing_ok=True)
                self.storage.write_metadata(
                    metadata_path=metadata_path,
                    request=request,
                    mode=mode,
                    provider=self.provider_id,
                    model=request.model,
                    seed=seed,
                    output_audio_path=None,
                    sample_rate=None,
                    status=status,
                    error=error,
                    extra={
                        "batch_index": index,
                        "command": command_text,
                        "stdout": stdout,
                        "stderr": stderr,
                        "returncode": returncode,
                    },
                )
                result = GenerationResult(
                    job_id=job_id,
                    status=status,
                    audio_files=audio_files,
                    metadata_files=metadata_files + [self.storage.relative_path(metadata_path)],
                    seed=first_seed,
                    duration=request.duration,
                    sample_rate=self.sample_rate,
                    error=error,
                    provider=self.provider_id,
                    model=request.model,
                    mode=mode,
                )
                self.storage.record_result(result)
                return result

            if returncode != 0:
                error = (
                    f"MLX sa3 exited with code {returncode}. stderr: {stderr.strip() or 'empty'}"
                )
                audio_path.unlink(missing_ok=True)
                self.storage.write_metadata(
                    metadata_path=metadata_path,
                    request=request,
                    mode=mode,
                    provider=self.provider_id,
                    model=request.model,
                    seed=seed,
                    output_audio_path=None,
                    sample_rate=None,
                    status="error",
                    error=error,
                    extra={
                        "batch_index": index,
                        "command": command_text,
                        "stdout": stdout,
                        "stderr": stderr,
                        "returncode": returncode,
                    },
                )
                result = GenerationResult(
                    job_id=job_id,
                    status="error",
                    audio_files=audio_files,
                    metadata_files=metadata_files + [self.storage.relative_path(metadata_path)],
                    seed=first_seed,
                    duration=request.duration,
                    sample_rate=self.sample_rate,
                    error=error,
                    provider=self.provider_id,
                    model=request.model,
                    mode=mode,
                )
                self.storage.record_result(result)
                return result

            try:
                validate_started = time.monotonic()
                self._verify_adapters(request, adapters or [])
                self._validate_output_wav(audio_path)
                validation = time.monotonic() - validate_started
            except (OSError, ValueError, wave.Error) as exc:
                error = f"MLX sa3 produced an invalid WAV output: {exc}"
                audio_path.unlink(missing_ok=True)
                self.storage.write_metadata(
                    metadata_path=metadata_path,
                    request=request,
                    mode=mode,
                    provider=self.provider_id,
                    model=request.model,
                    seed=seed,
                    output_audio_path=None,
                    sample_rate=None,
                    status="error",
                    error=error,
                    extra={
                        "batch_index": index,
                        "command": command_text,
                        "stdout": stdout,
                        "stderr": stderr,
                        "returncode": returncode,
                    },
                )
                result = GenerationResult(
                    job_id=job_id,
                    status="error",
                    audio_files=audio_files,
                    metadata_files=metadata_files + [self.storage.relative_path(metadata_path)],
                    seed=first_seed,
                    duration=request.duration,
                    sample_rate=None,
                    error=error,
                    provider=self.provider_id,
                    model=request.model,
                    mode=mode,
                )
                self.storage.record_result(result)
                return result

            try:
                self.storage.write_metadata(
                    metadata_path=metadata_path,
                    request=request,
                    mode=mode,
                    provider=self.provider_id,
                    model=request.model,
                    seed=seed,
                    output_audio_path=audio_path,
                    sample_rate=self.sample_rate,
                    status="done",
                    extra={
                        "batch_index": index,
                        "command": " ".join(command) if batch else command_text,
                        "stdout": stdout,
                        "stderr": stderr,
                        "effective_loras": adapters or [],
                        "mlx_profile": {
                            **profile(stdout),
                            "validation_s": validation,
                            "batch_resident": bool(batch),
                            **(
                                {"batch_wall_s": process["wall_s"]}
                                if batch
                                else {"process_wall_s": wall}
                            ),
                        },
                    },
                )
            except Exception:
                self.storage.discard_uncommitted(paths)
                raise
            audio_files.append(self.storage.relative_path(audio_path))
            metadata_files.append(self.storage.relative_path(metadata_path))

        result = GenerationResult(
            job_id=job_id,
            status="done",
            audio_files=audio_files,
            metadata_files=metadata_files,
            seed=first_seed,
            duration=request.duration,
            sample_rate=self.sample_rate,
            provider=self.provider_id,
            model=request.model,
            mode=mode,
        )
        self.storage.record_result(result)
        return result

    def _build_command(self, request, audio_path: Path, seed: int) -> list[str]:
        if self._map_model(request.model) not in {"sm-music", "sm-sfx", "medium"}:
            raise ValueError(f"unknown MLX model: {request.model}")
        if self._map_model(request.model) in {"sm-music", "sm-sfx"} and request.duration > 120:
            raise ValueError("Stable Audio 3 small models support at most 120 seconds")
        if isinstance(request, InpaintRequest) and len(request.inpaint_ranges) > 1:
            raise ValueError("Build one MLX inpaint command per range, then run them sequentially.")

        command = [
            str(self.sa3_binary()),
            "--prompt",
            request.prompt,
            "--dit",
            self._map_model(request.model),
            "--decoder",
            self._decoder_for_model(request.model),
            "--seconds",
            str(request.duration),
            "--out",
            str(audio_path.resolve()),
            "--cfg",
            str(request.cfg_scale),
            "--steps",
            str(request.steps),
            "--seed",
            str(seed),
        ]
        if request.negative_prompt:
            command.extend(["--negative-prompt", request.negative_prompt])
        for lora in request.lora:
            if not lora.enabled:
                continue
            lora_path = self.storage.resolve_existing_model_file_path(
                lora.path,
                label="LoRA checkpoint",
            )
            if lora_path.suffix.lower() != ".safetensors":
                raise ValueError("MLX LoRA adapters must be .safetensors files")
            command.extend(["--lora", str(lora_path)])
            if lora.strength is not None:
                command.append(f"strength={lora.strength}")
            if lora.step_range:
                command.append(f"steps={lora.step_range}")
        if isinstance(request, AudioToAudioRequest):
            if request.init_noise_level < 0.01:
                raise ValueError("MLX init_noise_level must be at least 0.01")
            input_path = self._resolve_input(request.input_audio_path)
            command.extend(["--init-audio", input_path])
            command.extend(["--init-noise-level", str(request.init_noise_level)])
        if isinstance(request, InpaintRequest):
            input_path = self._resolve_input(request.input_audio_path)
            start, end = request.inpaint_ranges[0]
            command.extend(["--init-audio", input_path])
            command.extend(["--inpaint-range", f"{start},{end}"])
        return command

    def _run_multi_range_inpaint(
        self,
        *,
        request: InpaintRequest,
        mode: str,
        job_id: str,
        paths: tuple[Path, Path],
        first_seed: int,
        adapters: list,
    ) -> GenerationResult:
        audio_path, metadata_path = paths
        scratch_dir = self.settings.scratch_dir / "mlx-inpaint"
        scratch_dir.mkdir(parents=True, exist_ok=True)

        current_source = self._resolve_input(request.input_audio_path)
        commands: list[str] = []
        stdouts: list[str] = []
        stderrs: list[str] = []
        returncodes: list[int] = []
        range_seeds: list[int] = []
        intermediate_files: list[str] = []
        intermediate_paths: list[Path] = []

        for index, range_pair in enumerate(request.inpaint_ranges):
            seed = (
                first_seed + index
                if request.seed >= 0
                else (first_seed if index == 0 else self.storage.random_seed())
            )
            range_seeds.append(seed)
            is_last_range = index == len(request.inpaint_ranges) - 1
            target_path = (
                audio_path
                if is_last_range
                else scratch_dir / f"{audio_path.stem}_range_{index + 1:02d}.wav"
            )
            single_request = request.model_copy(
                update={
                    "input_audio_path": current_source,
                    "inpaint_ranges": [range_pair],
                }
            )
            try:
                command = self._build_command(single_request, target_path, seed)
            except Exception as exc:
                self._cleanup_paths(intermediate_paths)
                return self.storage.write_error_metadata(
                    request=request,
                    mode=mode,
                    job_id=job_id,
                    error=str(exc),
                    provider=self.provider_id,
                    model=request.model,
                )

            process = self._run_process(command, job_id=job_id)
            commands.append(process["command"])
            stdouts.append(process["stdout"])
            stderrs.append(process["stderr"])
            returncodes.append(process["returncode"])

            error = process["error"]
            if error is None and process["returncode"] != 0:
                error = (
                    f"MLX sa3 exited with code {process['returncode']} on range "
                    f"{index + 1}/{len(request.inpaint_ranges)}. "
                    f"stderr: {process['stderr'].strip() or 'empty'}"
                )
            if error is None:
                try:
                    self._verify_adapters(request, adapters)
                    self._validate_output_wav(target_path)
                except (OSError, ValueError, wave.Error) as exc:
                    error = (
                        "MLX sa3 produced an invalid WAV output for range "
                        f"{index + 1}/{len(request.inpaint_ranges)}: {exc}"
                    )
            if error is not None:
                status = "cancelled" if process.get("cancelled") else "error"
                self._cleanup_paths([*intermediate_paths, target_path])
                self.storage.write_metadata(
                    metadata_path=metadata_path,
                    request=request,
                    mode=mode,
                    provider=self.provider_id,
                    model=request.model,
                    seed=first_seed,
                    output_audio_path=None,
                    sample_rate=None,
                    status=status,
                    error=error,
                    extra={
                        "multi_range_strategy": "sequential_mlx_inpaint",
                        "effective_loras": adapters,
                        "mlx_profiles": [profile(log) for log in stdouts],
                        "failed_range_index": index,
                        "commands": commands,
                        "stdout": stdouts,
                        "stderr": stderrs,
                        "returncodes": returncodes,
                        "range_seeds": range_seeds,
                        "intermediate_files": intermediate_files,
                    },
                )
                result = GenerationResult(
                    job_id=job_id,
                    status=status,
                    audio_files=[],
                    metadata_files=[self.storage.relative_path(metadata_path)],
                    seed=first_seed,
                    duration=request.duration,
                    sample_rate=self.sample_rate,
                    error=error,
                    provider=self.provider_id,
                    model=request.model,
                    mode=mode,
                )
                self.storage.record_result(result)
                return result

            if not is_last_range:
                intermediate_files.append(self.storage.relative_path(target_path))
                intermediate_paths.append(target_path)
                current_source = str(target_path.resolve())

        # The run succeeded; only the final output is needed. Remove the
        # per-range scratch files so output/intermediate does not grow unbounded.
        self._cleanup_paths(intermediate_paths)

        try:
            self.storage.write_metadata(
                metadata_path=metadata_path,
                request=request,
                mode=mode,
                provider=self.provider_id,
                model=request.model,
                seed=first_seed,
                output_audio_path=audio_path,
                sample_rate=self.sample_rate,
                status="done",
                extra={
                    "multi_range_strategy": "sequential_mlx_inpaint",
                    "effective_loras": adapters,
                    "mlx_profiles": [profile(log) for log in stdouts],
                    "commands": commands,
                    "stdout": stdouts,
                    "stderr": stderrs,
                    "returncodes": returncodes,
                    "range_seeds": range_seeds,
                    "intermediate_files": intermediate_files,
                    "intermediate_files_cleaned": True,
                },
            )
        except (OSError, TypeError, ValueError):
            self.storage.discard_uncommitted([(audio_path, metadata_path)])
            raise
        result = GenerationResult(
            job_id=job_id,
            status="done",
            audio_files=[self.storage.relative_path(audio_path)],
            metadata_files=[self.storage.relative_path(metadata_path)],
            seed=first_seed,
            duration=request.duration,
            sample_rate=self.sample_rate,
            provider=self.provider_id,
            model=request.model,
            mode=mode,
        )
        self.storage.record_result(result)
        return result

    def _run_process(self, command: list[str], *, job_id: str | None = None) -> dict:
        command_text = " ".join(command)[:20_000]
        if job_id and self.is_job_cancelled(job_id):
            return {
                "command": command_text,
                "stdout": "",
                "stderr": "",
                "returncode": -15,
                "error": "MLX sa3 cancelled.",
                "cancelled": True,
            }
        deadline = time.monotonic() + self.settings.provider_timeout_seconds
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                env={
                    **os.environ,
                    "HF_HUB_OFFLINE": "1",
                    "TRANSFORMERS_OFFLINE": "1",
                    "UV_OFFLINE": "1",
                },
                cwd=str(self.mlx_dir()),
                text=True,
                encoding="utf-8",
                errors="replace",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            return {
                "command": command_text,
                "stdout": "",
                "stderr": "",
                "returncode": -1,
                "error": str(exc),
                "cancelled": False,
            }
        while True:
            try:
                stdout, stderr = process.communicate(timeout=0.25)
                if job_id and self.is_job_cancelled(job_id):
                    return {
                        "command": command_text,
                        "stdout": (stdout or "")[-20_000:],
                        "stderr": (stderr or "")[-20_000:],
                        "returncode": process.returncode,
                        "error": "MLX sa3 cancelled.",
                        "cancelled": True,
                    }
                return {
                    "command": command_text,
                    "stdout": (stdout or "")[-20_000:],
                    "stderr": (stderr or "")[-20_000:],
                    "returncode": process.returncode,
                    "error": None,
                    "cancelled": False,
                }
            except subprocess.TimeoutExpired:
                if job_id and self.is_job_cancelled(job_id):
                    stdout, stderr = self._stop_process(process)
                    return {
                        "command": command_text,
                        "stdout": stdout,
                        "stderr": stderr,
                        "returncode": process.returncode if process.returncode is not None else -15,
                        "error": "MLX sa3 cancelled.",
                        "cancelled": True,
                    }
                if time.monotonic() >= deadline:
                    stdout, stderr = self._stop_process(process)
                    return {
                        "command": command_text,
                        "stdout": stdout,
                        "stderr": stderr,
                        "returncode": process.returncode if process.returncode is not None else -1,
                        "error": (
                            f"MLX sa3 timed out after "
                            f"{self.settings.provider_timeout_seconds:.0f} seconds."
                        ),
                        "cancelled": False,
                    }

    def _stop_process(self, process: subprocess.Popen[str]) -> tuple[str, str]:
        self._signal_process(process, kill=False)
        try:
            stdout, stderr = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            self._signal_process(process, kill=True)
            stdout, stderr = process.communicate()
        return (stdout or "")[-20_000:], (stderr or "")[-20_000:]

    @staticmethod
    def _signal_process(process: subprocess.Popen[str], *, kill: bool) -> None:
        sig = signal.SIGKILL if kill else signal.SIGTERM
        try:
            os.killpg(process.pid, sig)
        except (OSError, ProcessLookupError):
            try:
                if kill:
                    process.kill()
                else:
                    process.terminate()
            except OSError:
                pass

    @staticmethod
    def _cleanup_paths(paths: list[Path]) -> None:
        for scratch in paths:
            try:
                scratch.unlink(missing_ok=True)
            except OSError:
                pass

    def mlx_dir(self) -> Path:
        root = self.settings.mlx_repo_dir
        if (root / "sa3").exists() and root.name == "mlx":
            return root
        if (root / "optimized" / "mlx" / "sa3").exists():
            return root / "optimized" / "mlx"
        return root / "optimized" / "mlx"

    def sa3_binary(self) -> Path:
        return self.mlx_dir() / "sa3"

    @staticmethod
    def _map_model(model_id: str) -> str:
        return "medium" if model_id == "medium-mlx" else model_id

    def _decoder_for_model(self, model_id: str) -> str:
        if self._map_model(model_id) == "medium" and self.settings.mlx_decoder == "same-s":
            return "same-l"
        return self.settings.mlx_decoder

    def _resolve_input(self, path: str) -> str:
        return str(self.storage.resolve_existing_input_audio_path(path, label="input audio"))

    def _validate_output_wav(self, path: Path) -> None:
        if not path.is_file() or path.stat().st_size < 44:
            raise ValueError("output file is missing or empty")
        with wave.open(str(path), "rb") as wav:
            channels = wav.getnchannels()
            sample_width = wav.getsampwidth()
            sample_rate = wav.getframerate()
            frame_count = wav.getnframes()
            compression = wav.getcomptype()
        if compression != "NONE" or sample_width != 2:
            raise ValueError("output must be uncompressed 16-bit PCM")
        if channels not in {1, 2} or sample_rate != self.sample_rate or frame_count <= 0:
            raise ValueError("output has unsupported channel, sample-rate, or frame parameters")
        if frame_count > sample_rate * 380:
            raise ValueError("output exceeds 380 seconds")
        minimum_size = 44 + (frame_count * channels * sample_width)
        if path.stat().st_size < minimum_size:
            raise ValueError("output sample data is truncated")
