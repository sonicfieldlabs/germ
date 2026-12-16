"""Validate the local ACE-Step receipt without importing the model runtime."""

from server.ace import contract
import json
import os
from pathlib import Path

from server.deployment_validation import validate_manifest


def deployment(verify=False):
    filename = os.environ.get("GERM_ACE_CONFIG")
    if not filename:
        raise ValueError("ACE-Step has not been provisioned and evaluated locally")
    value = json.loads(Path(filename).read_text())
    validate_manifest(
        value,
        worker=Path(__file__).with_name("worker.py"),
        adapter=Path(__file__).parents[1] / "providers/ace_step_provider.py",
        limits=contract.LIMITS,
    )
    evaluation = value.get("evaluation")
    if (
        value.get("status") != "admitted"
        or value.get("contract") != "germ/ace-deployment/v1"
        or value.get("model") != contract.MODEL
        or any(value.get(k) != v for k, v in contract.IDENTITY.items())
        or not isinstance(evaluation, str)
        or value["files"].get(evaluation) != value["evaluation_sha256"]
        or not Path(evaluation).is_file()
        or contract.sha(evaluation) != value["evaluation_sha256"]
        or str(Path(contract.__file__).resolve()) not in value["files"]
    ):
        raise ValueError("ACE-Step deployment is not admitted")
    root = value.get("checkpoints")
    if not isinstance(root, str) or not Path(root).is_absolute():
        raise ValueError("ACE-Step requires an absolute checkpoints directory")
    for component in ("acestep-v15-turbo", "vae", "Qwen3-Embedding-0.6B"):
        directory = Path(root) / component
        if not directory.is_dir() or not any(
            Path(name).is_relative_to(directory) and Path(name).is_file() for name in value["files"]
        ):
            raise ValueError("ACE-Step checkpoint components must be present and bound")
    if verify:
        expected = contract.admission(
            Path(root).parent, Path(__file__).resolve().parents[2], Path(evaluation)
        )
        if contract.digest(value) != contract.digest(expected):
            raise ValueError("ACE-Step artifact changed after evaluation")
    return value


def music_parameters(value):
    from pydantic import BaseModel, ConfigDict, Field
    from typing import Literal

    class Music(BaseModel):
        model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
        bpm: float | None = Field(default=None, ge=30, le=300)
        key: str = Field(default="", max_length=20)
        meter: Literal["", "2", "3", "4", "6"] = ""
        lyrics: str = Field(default="", max_length=4096)
        language: str = Field(default="unknown", pattern=r"^(unknown|[a-z]{2})$")

    return Music.model_validate(value).model_dump(exclude_none=True)


def validate_request(request, mode, storage):
    """One preflight for queue admission and execution, including parent bounds."""
    if mode not in ("text-to-audio", "audio-to-audio", "inpainting"):
        raise ValueError("Unsupported Turbo mode")
    if (
        request.model != "acestep-v15-turbo"
        or request.batch_size != 1
        or not 10 <= request.duration <= 30
    ):
        raise ValueError("Admitted ACE-Step requests require Turbo, one output and 10–30 seconds")
    if request.steps != 8 or request.cfg_scale != 1 or request.negative_prompt or request.lora:
        raise ValueError("Admitted Turbo uses 8 steps, CFG 1, no negative prompt or LoRA")
    if mode == "inpainting" and len(request.inpaint_ranges) != 1:
        raise ValueError("Admitted Turbo inpainting requires one interval")
    music_parameters(request.source.get("music", {}))
    if len(request.prompt) > 512:
        raise ValueError("ACE-Step caption exceeds 512 characters")
    source_path = None
    source_hash = None
    if mode != "text-to-audio":
        import soundfile as sf

        source_path = storage.resolve_existing_input_audio_path(request.input_audio_path)
        info = sf.info(source_path)
        if (
            source_path.stat().st_size > 32 * 1024 * 1024
            or not 0 < info.duration <= 30
            or info.channels not in (1, 2)
        ):
            raise ValueError("ACE-Step source exceeds admitted audio bounds")
        source_hash = contract.sha(source_path)
        if request.source.get("sha256") not in (None, source_hash):
            raise ValueError("Source changed before generation")
        if mode == "inpainting" and (
            abs(info.duration - request.duration) > 1 / info.samplerate
            or any(not 0 <= a < b <= info.duration for a, b in request.inpaint_ranges)
        ):
            raise ValueError("Inpaint interval or duration exceeds source")
    return source_path, source_hash
