from __future__ import annotations

import time
from akousma.deployments import DeploymentRegistry

from server.generation.capabilities import controls
from server.config import Settings, get_settings
from server.control import ControlRegistry
from server.providers.research_provider import ResearchProvider
from server.providers.ace_step_provider import ACEStepProvider
from server.providers.local_generation import LocalGenerationProvider, MODELS
from server.providers.base import AudioGenerationProvider
from server.providers.mock_provider import MockProvider
from server.providers.synthesis_provider import SynthesisProvider
from server.providers.stability_api_provider import StabilityAPIProvider
from server.providers.stable_audio_mlx_provider import StableAudioMLXProvider
from server.providers.stable_audio_python_provider import StableAudioPythonProvider
from server.schemas import ProviderStatus
from server.job_runner import JobRunner
from server.storage import StorageManager
from server.strains import StrainRegistry


PROVIDER_STATUS_TTL_SECONDS = 30.0


class ProviderRegistry:
    def __init__(self, settings: Settings, storage: StorageManager) -> None:
        self.deployments = DeploymentRegistry("germ")
        self.settings = settings
        self.storage = storage
        self.providers: dict[str, AudioGenerationProvider] = {
            **{key: LocalGenerationProvider(storage, key) for key in MODELS},
            "mock": MockProvider(storage),
            "research": ResearchProvider(storage),
            "ace_step": ACEStepProvider(storage),
            "synthesis": SynthesisProvider(storage),
            "stable_audio_python": StableAudioPythonProvider(storage),
            "stable_audio_mlx": StableAudioMLXProvider(storage, settings),
            "stability_api": StabilityAPIProvider(storage, settings),
        }
        self.active_provider_id = (
            settings.active_provider if settings.active_provider in self.providers else "mock"
        )
        self._status_cache: list[ProviderStatus] | None = None
        self._status_cache_at = 0.0

    def get(self, provider_id: str | None = None) -> AudioGenerationProvider:
        provider_id = provider_id or self.active_provider_id
        try:
            return self.providers[provider_id]
        except KeyError as exc:
            raise ValueError(f"unknown provider: {provider_id}") from exc

    def set_active(self, provider_id: str) -> None:
        self.get(provider_id)
        self.active_provider_id = provider_id

    def list_status(self) -> list[ProviderStatus]:
        now = time.monotonic()
        if self._status_cache is not None and now - self._status_cache_at < PROVIDER_STATUS_TTL_SECONDS:
            return self._status_cache

        statuses: list[ProviderStatus] = []
        for provider in self.providers.values():
            try:
                available = provider.is_available()
                detail = provider.status_detail()
                models = provider.list_models()
            except Exception as exc:
                available = False
                detail = str(exc)
                models = []
            model_controls = {model: controls(provider.provider_id, model) for model in models}
            ready = models if available else []
            operations = {}
            if isinstance(provider, StableAudioMLXProvider):
                lora = provider.supports_lora()
                for spec in model_controls.values():
                    spec["lora"] = lora
                ready = [model for model in ready if provider._bundle_ready(model)]
                for model in ready:
                    operations[model] = ["text-to-audio"]
                    if provider._bundle_ready(model, encoder=True):
                        operations[model] = ["text-to-audio", "audio-to-audio", "inpainting"]
            if isinstance(provider, ACEStepProvider):
                operations = {model: ["text-to-audio", "audio-to-audio", "inpainting"] for model in ready}
            if isinstance(provider, StableAudioPythonProvider):
                ready = [model for model in ready if provider.loaded_model_id == model]
                for spec in model_controls.values():
                    spec["lora"] = True
            if isinstance(provider, (SynthesisProvider, LocalGenerationProvider)):
                operations = {model: ["text-to-audio"] for model in ready}
            if isinstance(provider, StableAudioMLXProvider) and not ready and available:
                detail = provider.status_detail()
            statuses.append(
                ProviderStatus(
                    id=provider.provider_id,
                    available=available,
                    models=models,
                    ready_models=ready,
                    controls=model_controls,
                    operations=operations,
                    loaded_model=provider.loaded_model_id,
                    device=provider.current_device,
                    detail=detail,
                )
            )
        self._status_cache = statuses
        self._status_cache_at = now
        return statuses

    def load_model(self, provider_id: str, model_id: str, device: str = "auto") -> dict:
        provider = self.get(provider_id)
        result = provider.load_model(model_id, device)
        if str(result.get("status") or "").lower() not in {"error", "unavailable"}:
            self.set_active(provider_id)
        self._status_cache = None
        self._status_cache_at = 0.0
        return result

    def reboot_model(self, provider_id: str, model_id: str, device: str = "auto") -> dict:
        if provider_id in {"ace_step", "synthesis"}:
            self.providers[provider_id] = (ACEStepProvider if provider_id == "ace_step" else SynthesisProvider)(self.storage)
            return self.load_model(provider_id, model_id, device)
        if provider_id != "stable_audio_mlx":
            raise ValueError("Gateway reboot is available for the local Stable Audio MLX provider")
        self.providers[provider_id] = StableAudioMLXProvider(self.storage, self.settings)
        return self.load_model(provider_id, model_id, device)

    def loaded_models(self) -> list[str]:
        return [
            f"{provider.provider_id}:{provider.loaded_model_id}"
            for provider in self.providers.values()
            if provider.loaded_model_id
        ]

    def active_device(self) -> str:
        return self.get(self.active_provider_id).current_device


settings = get_settings()
storage = StorageManager(settings)
registry = ProviderRegistry(settings, storage)
job_runner = JobRunner(settings, storage)
control_registry = ControlRegistry(storage)
strain_registry = StrainRegistry(storage)
