"""Describe the owner configuration without importing inference runtimes or starting jobs."""

import os
import platform
import re

from akousma.capabilities import capability, reservation
from server.ace.deployment import deployment as ace_deployment
from server.generation.deployment import MODELS, deployment as generation_deployment
from server.research.deployment import deployment as research_deployment

# Include variants that the legacy lists omit until provisioned.
OPTIONAL = {"ace_step": ["acestep-v15-turbo"], "research": ["rave-guitar", "basic-pitch"]}
CONFIG = {
    "ace_step": "GERM_ACE_CONFIG",
    "research": "GERM_RESEARCH_CONFIG",
    **{key: "GERM_GENERATORS_CONFIG" for key in MODELS},
}


def deployment_info(provider, model):
    """Only structural validation here. Each worker verifies artifacts at execution."""
    if not os.getenv(CONFIG[provider]):
        return {}, ("not_provisioned", "No local deployment is configured.")
    try:
        if provider == "ace_step":
            return ace_deployment(), None
        if provider == "research":
            return research_deployment(model), None
        return generation_deployment(provider, model), None
    except (OSError, ValueError, TypeError, KeyError) as exc:
        if "noncommercial research profile" in str(exc):
            return {}, ("research_disabled", "Enable the noncommercial research profile.")
        return {}, ("unverified", "Deployment or evaluation metadata could not be validated.")


def public_label(value):
    """Worker paths, repository URLs and credential-like query strings stay private."""
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._ +()-]{0,127}", value):
        return value
    return None


def describe(
    provider, model, snapshot, *, ready, loaded, controls, metadata, refusal, runtime_available
):
    pid = provider.provider_id
    external = pid in {"stability_api","elevenlabs"} or bool(metadata.get("external_host"))
    simulated = pid == "mock"
    backend = metadata.get("runtime_backend")
    pool_key, mib = model, None
    family = pid
    platforms = []
    configured = ready
    installed = ready if not external else None
    admitted = None
    research = (
        model == "rave-guitar"
        or pid == "yue2"
        or metadata.get("profile") == "noncommercial_research"
    )
    if pid in CONFIG:
        configured = bool(os.getenv(CONFIG[pid]))
        admitted = bool(metadata)
        installed = True if metadata else None
        research |= bool(refusal and refusal[0] == "research_disabled")
        if pid == "ace_step":
            pool_key, mib, backend, family = "ace_step_provider", 16384, "mps", "ace-step-1.5"
        elif pid == "research":
            pool_key, mib, backend = "research_provider", 20480, "cpu"
        elif metadata:
            pool_key, mib = pid, 1024 * metadata["est_ram_gb"]
    elif pid == "stable_audio_mlx":
        family, pool_key, mib, backend = "stable-audio-3", "sa3-mlx", 12288, "mlx"
        configured = runtime_available
        if not ready:
            refusal = ("not_installed", "The MLX executable or checkpoint bundle is missing.")
    elif pid == "stable_audio_python":
        family, backend = "stable-audio-3", "torch"
        mib = 20480 if model.startswith("medium") else 8192
        installed = True if loaded else None
        configured = runtime_available
        if not ready:
            refusal = (
                ("not_loaded", "Load this checkpoint in the Python runtime.")
                if configured
                else ("not_installed", "The Stable Audio Python runtime is unavailable.")
            )
    elif pid == "elevenlabs":
        from server.generation.hosted import enabled, source
        backend = "api"
        configured = bool(source())
        refusal = ("unverified", "Human review required for every request. Live qualification pending." if enabled() else "Hosted generation disabled.")
    elif pid == "stability_api":
        family, backend = "stable-audio-3", "api"
        if not ready:
            refusal = ("credential_missing", "The external provider is not configured.")
    else:
        backend = "cpu"
    if pid == "ace_music_flash":
        external = True
    if backend in {"mlx", "mps"}:
        platforms = ["macos-arm64"] if backend == "mlx" else ["macos-mps"]
        if (
            not external
            and not ready
            and pid == "stable_audio_mlx"
            and (platform.system(), platform.machine()) != ("Darwin", "arm64")
        ):
            refusal = ("unsupported_platform", "MLX requires Apple Silicon.")
        if (
            metadata
            and not external
            and (
                platform.system() != "Darwin"
                or (backend == "mlx" and platform.machine() != "arm64")
            )
        ):
            refusal = ("unsupported_platform", "The selected backend requires a compatible Mac.")
    elif backend == "cuda":
        platforms = ["cuda"]
        if not external and platform.system() == "Darwin":
            refusal = ("unsupported_platform", "This deployment requires CUDA.")
    if not ready and refusal is None:
        refusal = ("unverified", "This checkpoint is not ready.")
    resources = reservation(
        snapshot,
        "germ",
        pool_key,
        mib,
        heavy=pid in CONFIG or pid in {"stable_audio_python", "stable_audio_mlx"},
        resident=loaded,
    )
    resources.update(
        backend=backend,
        platforms=platforms,
        weight_gb=None,
        min_ram_gb=metadata.get("min_ram_gb"),
        estimated_ram_gb=metadata.get("est_ram_gb"),
        measured_peak_mib=None,
        peak_method=None,
    )
    qualification = (
        "synthetic"
        if simulated
        else "manifest_checked"
        if metadata
        else "runtime_detected"
        if ready
        else "unverified"
    )
    return capability(
        identity=dict(
            provider=pid,
            task="process" if pid == "research" else "generate",
            family=family,
            variant=model,
            model=model,
            deployment=f"{pid}:{model}",
            revision=public_label(metadata.get("revision")),
        ),
        resources=resources,
        controls=controls,
        installed=installed,
        configured=configured,
        loaded=loaded,
        simulated=simulated,
        admitted=admitted,
        refusal=refusal,
        usage=dict(
            execution="external" if external else "local",
            confirmation_required=external,
            license=public_label(metadata.get("license")),
            gated=metadata.get("gated_hf"),
            commercial_ok=metadata.get("commercial_ok"),
            research_required=research,
            research_enabled=os.getenv("GERM_RESEARCH_PROFILE") == "noncommercial_research",
            restrictions="noncommercial_research" if research else None,
        ),
        evidence=dict(
            qualification=qualification,
            verified=False,
            exercised=[],
            receipt=metadata.get("evaluation_sha256"),
            runtime_revision=public_label(
                metadata.get("runtime_commit") or metadata.get("runtime_revision")
            ),
            limitations=["Artifact digests are verified at execution."]
            if metadata
            else ["Catalog status does not qualify output quality."],
        ),
    )
