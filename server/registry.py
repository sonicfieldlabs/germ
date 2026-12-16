from __future__ import annotations

from akousma.resource_admission import admission_status
from akousma.deployments import DeploymentRegistry

from server.generation.capabilities import catalog_controls
from server.generation.catalog import CONFIG, OPTIONAL, deployment_info, describe
from server.config import Settings, get_settings
from server.control import ControlRegistry
from server.providers.research_provider import ResearchProvider
from server.providers.elevenlabs import ElevenLabsProvider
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


class ProviderRegistry:
    def __init__(self, settings: Settings, storage: StorageManager) -> None:
        self.deployments = DeploymentRegistry("germ")
        self.settings = settings
        self.storage = storage
        self.providers: dict[str, AudioGenerationProvider] = {
            **{key: LocalGenerationProvider(storage, key) for key in MODELS},
            "elevenlabs": ElevenLabsProvider(storage),
            "mock": MockProvider(storage),
            "research": ResearchProvider(storage),
            "ace_step": ACEStepProvider(storage),
            "synthesis": SynthesisProvider(storage),
            "stable_audio_python": StableAudioPythonProvider(storage),
            "stable_audio_mlx": StableAudioMLXProvider(storage, settings),
            "stability_api": StabilityAPIProvider(storage, settings),
        }
        self.active_provider_id = (
            settings.active_provider if settings.active_provider in self.providers and settings.active_provider != 'elevenlabs' else "mock"
        )

    def get(self, provider_id: str | None = None) -> AudioGenerationProvider:
        provider_id = provider_id or self.active_provider_id
        try:
            return self.providers[provider_id]
        except KeyError as exc:
            raise ValueError(f"unknown provider: {provider_id}") from exc

    def set_active(self, provider_id: str) -> None:
        if provider_id == "elevenlabs":
            raise ValueError("Hosted generation cannot be a default")
        self.get(provider_id)
        self.active_provider_id = provider_id

    def list_status(self, snapshot=None) -> list[ProviderStatus]:
        # Lease state, installation and research opt-in can change between reads.
        snapshot = snapshot or admission_status()
        statuses = []
        for provider in self.providers.values():
            pid = provider.provider_id
            models = []
            try:
                models = list(OPTIONAL[pid]) if pid in OPTIONAL else provider.list_models()
                available = pid not in CONFIG and provider.is_available()
                lora = isinstance(provider, StableAudioPythonProvider) or (
                    isinstance(provider, StableAudioMLXProvider) and provider.supports_lora()
                )
            except (ValueError, OSError, ImportError, TypeError):
                # An optional runtime can fail independently. Never relay private exception text.
                available = lora = False
            capabilities, operations, controls = {}, {}, {}
            ready = []
            for model in models:
                loaded = provider.loaded_model_id == model
                candidate, encoder = available, False
                metadata, refusal = {}, None
                if pid in CONFIG:
                    metadata, refusal = deployment_info(pid, model)
                    candidate = bool(metadata)
                elif isinstance(provider, StableAudioMLXProvider):
                    candidate = available and provider._bundle_ready(model)
                    encoder = candidate and provider._bundle_ready(model, encoder=True)
                elif isinstance(provider, StableAudioPythonProvider):
                    candidate = available and loaded
                spec = catalog_controls(pid, model, encoder=encoder, lora=lora)
                controls[model] = spec
                info = describe(
                    provider,
                    model,
                    snapshot,
                    ready=candidate,
                    loaded=loaded,
                    controls=spec,
                    metadata=metadata,
                    refusal=refusal,
                    runtime_available=available,
                )
                capabilities[model] = info
                if info["state"]["available"]:
                    ready.append(model)
                    modes = {"generate": "text-to-audio", "variation": "audio-to-audio",
                             "inpaint": "inpainting", "continue": "continuation"}
                    operations[model] = [modes.get(action, action) for action in spec["operations"]]
            if pid in OPTIONAL:
                models = [m for m in models if capabilities[m]["state"]["admitted"]]
            detail = (
                next(
                    (v["state"]["reason"] for v in capabilities.values() if v["state"]["reason"]),
                    None,
                )
                if not ready
                else None
            )
            statuses.append(
                ProviderStatus(
                    id=pid,
                    available=bool(ready) if pid in CONFIG else available,
                    models=models,
                    ready_models=ready,
                    capabilities=capabilities,
                    controls=controls,
                    operations=operations,
                    loaded_model=provider.loaded_model_id,
                    device=provider.current_device,
                    detail=detail,
                )
            )
        return statuses

    def load_model(self, provider_id: str, model_id: str, device: str = "auto") -> dict:
        provider = self.get(provider_id)
        result = provider.load_model(model_id, device)
        if str(result.get("status") or "").lower() not in {"error", "unavailable"}:
            self.set_active(provider_id)
        return result

    def reboot_model(self, provider_id: str, model_id: str, device: str = "auto") -> dict:
        if provider_id in {"ace_step", "synthesis"}:
            self.providers[provider_id] = (
                ACEStepProvider if provider_id == "ace_step" else SynthesisProvider
            )(self.storage)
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
