from __future__ import annotations

import importlib.util
from hashlib import file_digest
from threading import RLock
from akousma.residency import ResidentPool
from typing import Any

from server.providers.base import AudioGenerationProvider, admission_checkpoint
from akousma.resource_admission import admitted
from server.schemas import (
    AudioToAudioRequest,
    ContinueRequest,
    GenerateRequest,
    GenerationResult,
    InpaintRequest,
)


class StableAudioPythonProvider(AudioGenerationProvider):
    provider_id = "stable_audio_python"
    sample_rate = 44100

    def __init__(self, storage) -> None:
        super().__init__(storage)
        self.model: Any | None = None
        # StableAudioModel and its LoRA slots are mutable process-wide state.
        # Serialize every transition and render so parallel jobs cannot swap
        # models or adapter strengths underneath one another.
        self._model_lock = RLock()
        self._adapter_hashes = []
        self._resident_pool = ResidentPool("germ")

    def _resident(self, model_id, checkpoint=None):
        if model_id not in self.list_models():
            raise ValueError("unknown Stable Audio Python model")

        def unload():
            with self._model_lock:
                if self.loaded_model_id == model_id:
                    self.model = None
                    self.loaded_model_id = None
                    self.loaded_loras = []
                    import gc

                    gc.collect()
                    import torch

                    if torch.backends.mps.is_available():
                        torch.mps.empty_cache()
                    if torch.cuda.is_available():
                        torch.cuda.empty_cache()

        return self._resident_pool.use(
            model_id,
            20480 if model_id.startswith("medium") else 8192,
            unload=unload,
            checkpoint=checkpoint,
        )

    def is_available(self) -> bool:
        available = importlib.util.find_spec("stable_audio_3") is not None
        if not available:
            self.last_error = (
                "stable_audio_3 is not importable. Run scripts/install_python_provider.sh."
            )
        else:
            self.last_error = None
        return available

    def list_models(self) -> list[str]:
        return [
            "small-music",
            "small-sfx",
            "medium",
            "small-music-base",
            "small-sfx-base",
            "medium-base",
        ]

    @admitted("germ", checkpoint=admission_checkpoint)
    def load_model(self, model_id: str, device: str = "auto") -> dict:
        with self._resident(model_id), self._model_lock:
            return self._load_model_locked(model_id, device)

    def _load_model_locked(self, model_id: str, device: str = "auto") -> dict:
        if model_id not in self.list_models():
            raise ValueError(f"unknown Stable Audio Python model: {model_id}")
        resolved_device = self._resolve_device(device)
        if (
            self.model is not None
            and self.loaded_model_id == model_id
            and self.current_device == resolved_device
        ):
            return {
                "provider": self.provider_id,
                "model": self.loaded_model_id,
                "device": self.current_device,
                "status": "loaded",
                "detail": "model already loaded",
            }
        if not self.is_available():
            raise RuntimeError(self.last_error)

        from stable_audio_3 import StableAudioModel

        model = StableAudioModel.from_pretrained(model_id, device=resolved_device)
        self.model = model
        self.loaded_model_id = model_id
        self.current_device = resolved_device
        self.loaded_loras = []
        self._adapter_hashes = []
        self.last_error = None
        return {
            "provider": self.provider_id,
            "model": self.loaded_model_id,
            "device": self.current_device,
            "status": "loaded",
        }

    def generate(self, request: GenerateRequest) -> GenerationResult:
        return self._generate_with_model(request, "text-to-audio")

    def audio_to_audio(self, request: AudioToAudioRequest) -> GenerationResult:
        return self._generate_with_model(request, "audio-to-audio")

    def inpaint(self, request: InpaintRequest) -> GenerationResult:
        return self._generate_with_model(request, "inpainting")

    def continue_audio(self, request: ContinueRequest) -> GenerationResult:
        ranges = [(request.source_duration, request.target_duration)]
        inpaint_request = InpaintRequest(
            **request.model_dump(
                exclude={"source_duration", "target_duration", "duration", "job_id"}
            ),
            inpaint_ranges=ranges,
            duration=request.target_duration,
            job_id=request.job_id,
        )
        return self._generate_with_model(inpaint_request, "continuation")

    @admitted("germ", checkpoint=admission_checkpoint)
    def load_lora(self, paths: list[str]) -> dict:
        with self._model_lock:
            return self._load_lora_locked(paths)

    def _load_lora_locked(self, paths: list[str]) -> dict:
        if self.model is None:
            raise RuntimeError("load a Stable Audio model before loading LoRAs")
        resolved_paths = [
            str(self.storage.resolve_existing_model_file_path(path, label="LoRA checkpoint"))
            for path in paths
        ]
        if not hasattr(self.model, "load_lora"):
            raise RuntimeError("Installed stable_audio_3 model does not expose load_lora().")

        if len(set(resolved_paths)) != len(resolved_paths):
            raise ValueError("Duplicate LoRA checkpoints are ambiguous")
        hashes = []
        for path in resolved_paths:
            with open(path, "rb") as stream:
                hashes.append(file_digest(stream, "sha256").hexdigest())
        loaded = None
        if resolved_paths != self.loaded_loras or hashes != self._adapter_hashes:
            try:
                if self.loaded_loras:
                    # The pinned loader starts slot numbering at zero on each call.
                    # Remove only its parametrizations, preserving the base weights.
                    from stable_audio_3.models.lora.model import remove_lora_by_index

                    root = self.model.model
                    for index in reversed(range(len(self.loaded_loras))):
                        remove_lora_by_index(root, index)
                    root.use_lora = False
                    root.lora_names = []
                if resolved_paths:
                    loaded = self.model.load_lora(resolved_paths)
                    for path, expected in zip(resolved_paths, hashes, strict=True):
                        with open(path, "rb") as stream:
                            if file_digest(stream, "sha256").hexdigest() != expected:
                                raise ValueError("LoRA changed during loading")
                self.loaded_loras = resolved_paths
                self._adapter_hashes = hashes
            except Exception:
                # Partial registration can no longer be trusted.
                self.model = self.loaded_model_id = None
                self.loaded_loras = []
                self._adapter_hashes = []
                raise
        return {
            "status": "loaded",
            "provider": self.provider_id,
            "loaded_loras": self.loaded_loras,
            "detail": str(loaded) if loaded is not None else None,
        }

    @admitted("germ", checkpoint=admission_checkpoint)
    def set_lora_strength(self, strength: float, lora_index: int | None = None) -> dict:
        with self._model_lock:
            return self._set_lora_strength_locked(strength, lora_index)

    def _set_lora_strength_locked(self, strength: float, lora_index: int | None = None) -> dict:
        if self.model is None:
            raise RuntimeError("load a Stable Audio model before setting LoRA strength")
        if not hasattr(self.model, "set_lora_strength"):
            raise RuntimeError(
                "Installed stable_audio_3 model does not expose set_lora_strength()."
            )

        self.model.set_lora_strength(strength, lora_index=lora_index)
        return {
            "status": "set",
            "provider": self.provider_id,
            "strength": strength,
            "lora_index": lora_index,
            "loaded_loras": self.loaded_loras,
        }

    @admitted("germ", checkpoint=admission_checkpoint)
    def _generate_with_model(self, request, mode: str) -> GenerationResult:
        with (
            self._resident(request.model, lambda: admission_checkpoint(self, request)),
            self._model_lock,
        ):
            return self._generate_with_model_locked(request, mode)

    def _generate_with_model_locked(self, request, mode: str) -> GenerationResult:
        job_id = request.job_id or self.storage.new_job(
            mode, request.model_dump(exclude={"job_id"})
        )
        request = request.model_copy(update={"job_id": job_id})
        if self.is_job_cancelled(job_id):
            return self._cancelled_result(request, mode, job_id)

        if self.model is None or self.loaded_model_id != request.model:
            device = self.current_device if self.current_device != "unknown" else "auto"
            self._load_model_locked(request.model, device)

        if self.is_job_cancelled(job_id):
            return self._cancelled_result(request, mode, job_id)

        if request.model.startswith("small-") and request.duration > 120:
            raise ValueError("Stable Audio 3 small models support at most 120 seconds")
        if mode != "text-to-audio" and request.batch_size != 1:
            raise ValueError("Stable Audio Python editing modes currently require batch_size=1")

        adapters = self._apply_request_loras(request)

        import torchaudio

        seed = request.seed if request.seed >= 0 else self.storage.random_seed()
        count = request.batch_size if mode == "text-to-audio" else 1
        paths = self.storage.reserve_paths(request=request, mode=mode, job_id=job_id, count=count)

        kwargs = {
            "prompt": request.prompt,
            "negative_prompt": request.negative_prompt,
            "duration": request.duration,
            "steps": request.steps,
            "cfg_scale": request.cfg_scale,
            "seed": seed,
            "batch_size": count,
            "chunked_decode": request.chunked_decode,
        }
        if isinstance(request, AudioToAudioRequest):
            kwargs["init_audio"] = self._load_stable_audio_input(request.input_audio_path)
            kwargs["init_noise_level"] = request.init_noise_level
        if isinstance(request, InpaintRequest):
            starts = [start for start, _ in request.inpaint_ranges]
            ends = [end for _, end in request.inpaint_ranges]
            kwargs["inpaint_audio"] = self._load_stable_audio_input(request.input_audio_path)
            kwargs["inpaint_mask_start_seconds"] = starts
            kwargs["inpaint_mask_end_seconds"] = ends

        audio_files: list[str] = []
        metadata_files: list[str] = []
        sample_rate = self._model_sample_rate()
        try:
            audio = self.model.generate(**kwargs)
            if self.is_job_cancelled(job_id):
                self.storage.discard_uncommitted(paths)
                return self._cancelled_result(
                    request,
                    mode,
                    job_id,
                    seed=seed,
                    sample_rate=sample_rate,
                )

            for index, (audio_path, metadata_path) in enumerate(paths):
                if self.is_job_cancelled(job_id):
                    self.storage.discard_uncommitted(paths)
                    return self._cancelled_result(
                        request,
                        mode,
                        job_id,
                        seed=seed,
                        sample_rate=sample_rate,
                    )
                waveform = self._select_batch(
                    audio,
                    index,
                    max_frames=sample_rate * 380,
                )
                with self.storage.staged_audio(audio_path) as scratch:
                    torchaudio.save(str(scratch), waveform, sample_rate)
                self.storage.write_metadata(
                    metadata_path=metadata_path,
                    request=request,
                    mode=mode,
                    provider=self.provider_id,
                    model=request.model,
                    seed=seed,
                    output_audio_path=audio_path,
                    sample_rate=sample_rate,
                    status="done",
                    extra={
                        "batch_index": index,
                        "device": self.current_device,
                        "effective_loras": adapters,
                    },
                )
                audio_files.append(self.storage.relative_path(audio_path))
                metadata_files.append(self.storage.relative_path(metadata_path))
        except Exception:
            self.storage.discard_uncommitted(paths)
            raise

        result = GenerationResult(
            job_id=job_id,
            status="done",
            audio_files=audio_files,
            metadata_files=metadata_files,
            seed=seed,
            duration=request.duration,
            sample_rate=sample_rate,
            provider=self.provider_id,
            model=request.model,
            mode=mode,
        )
        self.storage.record_result(result)
        return result

    def _cancelled_result(
        self,
        request: Any,
        mode: str,
        job_id: str,
        *,
        seed: int | None = None,
        audio_files: list[str] | None = None,
        metadata_files: list[str] | None = None,
        sample_rate: int | None = None,
    ) -> GenerationResult:
        result = GenerationResult(
            job_id=job_id,
            status="cancelled",
            audio_files=audio_files or [],
            metadata_files=metadata_files or [],
            seed=seed,
            duration=request.duration,
            sample_rate=sample_rate,
            error="job cancelled",
            provider=self.provider_id,
            model=request.model,
            mode=mode,
        )
        self.storage.record_result(result)
        return result

    def _apply_request_loras(self, request: Any) -> list[dict]:
        active = [item for item in request.lora if item.enabled]
        if any(item.step_range for item in active):
            raise ValueError("step-gated LoRA ranges are supported by the MLX provider only")
        if not active and not self.loaded_loras:
            return []
        self._load_lora_locked([item.path for item in active])
        slots = []
        for index, item in enumerate(active):
            strength = 1.0 if item.strength is None else item.strength
            self._set_lora_strength_locked(strength, index)
            slots.append(dict(index=index, sha256=self._adapter_hashes[index], strength=strength))
        return slots

    @staticmethod
    def _resolve_device(device: str) -> str:
        if device != "auto":
            return device
        try:
            import torch

            if torch.cuda.is_available():
                return "cuda"
            if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
                return "mps"
        except Exception:
            pass
        return "cpu"

    def _model_sample_rate(self) -> int:
        model = getattr(self.model, "model", None)
        sample_rate = int(getattr(model, "sample_rate", self.sample_rate))
        if not 1 <= sample_rate <= 768_000:
            raise ValueError(f"model returned an invalid sample rate: {sample_rate}")
        return sample_rate

    def _load_stable_audio_input(self, path: str):
        import torchaudio
        import torch

        expanded = self.storage.resolve_existing_input_audio_path(path, label="input audio")
        if expanded.stat().st_size > self.storage.settings.max_upload_bytes:
            raise ValueError("input audio exceeds the configured size limit")
        waveform, sample_rate = torchaudio.load(str(expanded))
        if not 1 <= sample_rate <= 768_000:
            raise ValueError("input audio has an invalid sample rate")
        if waveform.ndim != 2 or not 1 <= waveform.shape[0] <= 8 or waveform.numel() == 0:
            raise ValueError("input audio has empty or unsupported channel data")
        if waveform.shape[-1] > sample_rate * 380:
            raise ValueError("input audio exceeds 380 seconds")
        if not bool(torch.isfinite(waveform).all().item()):
            raise ValueError("input audio contains non-finite samples")
        return (sample_rate, waveform)

    @staticmethod
    def _select_batch(audio, index: int, *, max_frames: int):
        import torch

        sequence = isinstance(audio, (list, tuple))
        if sequence:
            if index >= len(audio):
                raise ValueError("model returned fewer audio batches than requested")
            audio = audio[index]
            index = 0
        if not isinstance(audio, torch.Tensor):
            audio = torch.as_tensor(audio)
        if audio.ndim == 3:
            if index >= audio.shape[0]:
                raise ValueError("model returned fewer audio batches than requested")
            audio = audio[index]
        elif index:
            raise ValueError("model returned fewer audio batches than requested")
        if audio.ndim not in {1, 2} or audio.numel() == 0:
            raise ValueError("model returned an empty or unsupported audio tensor")
        if audio.ndim == 1:
            audio = audio.unsqueeze(0)
        if audio.shape[0] > 2:
            audio = audio[:2]
        if audio.shape[0] == 1:
            audio = audio.repeat(2, 1)
        if audio.shape[-1] > max_frames:
            raise ValueError("model returned audio longer than 380 seconds")
        audio = audio.detach().cpu().float().contiguous()
        if not bool(torch.isfinite(audio).all().item()):
            raise ValueError("model returned non-finite audio samples")
        return audio
