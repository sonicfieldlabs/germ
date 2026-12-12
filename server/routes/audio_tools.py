from __future__ import annotations

import hashlib
import json
import math
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

import numpy as np
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, field_validator

from server.measurements import levels
from server.audio_effects import repair_loop, spectral_freeze, time_pitch
from server.audio_format import (
    BLOCK,
    AudioBuffer,
    ExportSubtype,
    channel_map,
    check_size,
    peak_level,
    read_wav,
    reducing_depth,
    write_wav,
)
from server.identity import LEGACY_ENGINE_NAME, PRODUCT_NAME, SOUND_MATTER_CONCEPT
from server.rate_conversion import RESAMPLER, resample
from server.registry import settings, storage
from server.schemas import (
    GenerateRequest,
    GenerationResult,
    JSONRequestModel,
    validate_json_compatible,
)
from server.storage import safe_stem, utc_now_iso

router = APIRouter()
MAX_AUDIO_TOOL_METADATA_BYTES = 10_000_000

AudioToolOperation = Literal[
    "convert",
    "extract_region",
    "normalize",
    "seam_healer",
    "loop_doctor",
    "tail_extender",
    "texture_flatten",
    "silence_cleaner",
    "spectral_freeze",
    "region_hold",
    "onset_splitter",
    "loudness_match",
    "phase_mono_check",
    "stem_extract_prep",
    "fade",
    "crossfade_loop",
    "reverse",
    "duplicate",
    "slice",
    "metadata",
]

LINEAGE_OPERATION_NAMES = {
    "convert": "convert",
    "extract_region": "slice",
    "normalize": "normalize",
    "seam_healer": "seam_healer",
    "loop_doctor": "loop_doctor",
    "tail_extender": "tail_extender",
    "texture_flatten": "texture_flatten",
    "silence_cleaner": "silence_cleaner",
    "spectral_freeze": "spectral_freeze",
    "region_hold": "region_hold",
    "onset_splitter": "onset_splitter",
    "loudness_match": "loudness_match",
    "phase_mono_check": "phase_mono_check",
    "stem_extract_prep": "stem_extract_prep",
    "fade": "fade",
    "crossfade_loop": "crossfade_loop",
    "reverse": "reverse",
    "duplicate": "duplicate",
    "slice": "slice",
    "metadata": "metadata",
}


class AudioToolRegion(BaseModel):
    start_sec: float = Field(ge=0)
    end_sec: float = Field(gt=0)
    id: str | None = Field(default=None, max_length=128)
    purpose: str | None = Field(default=None, max_length=256)
    region_type: str | None = Field(default=None, max_length=128)
    label: str | None = Field(default=None, max_length=500)
    role: str | None = Field(default=None, max_length=128)
    behavior: str | None = Field(default=None, max_length=500)
    intent: str | None = Field(default=None, max_length=500)
    locked: bool = False

    @field_validator("end_sec")
    @classmethod
    def validate_region(cls, end_sec: float, info: Any) -> float:
        start_sec = info.data.get("start_sec") if hasattr(info, "data") else None
        if start_sec is not None and end_sec <= start_sec:
            raise ValueError("region end_sec must be greater than start_sec")
        return end_sec


class AudioToolRequest(JSONRequestModel):
    input_audio_path: str = Field(min_length=1, max_length=4096)
    operation: AudioToolOperation
    output_subtype: ExportSubtype | None = None
    output_sample_rate: int | None = Field(default=None, ge=8000, le=384000)
    output_channels: Literal[1, 2] | None = None
    metadata_path: str | None = Field(default=None, max_length=4096)
    output_name: str | None = Field(default=None, max_length=120)
    duration: float | None = Field(default=None, gt=0.0, le=380.0)
    start_sec: float | None = Field(default=None, ge=0)
    end_sec: float | None = Field(default=None, gt=0)
    regions: list[AudioToolRegion] = Field(default_factory=list, max_length=64)
    region_roles: list[dict[str, Any]] = Field(default_factory=list, max_length=512)
    preserve_ranges: list[tuple[float, float]] = Field(default_factory=list, max_length=512)
    accent_ranges: list[tuple[float, float]] = Field(default_factory=list, max_length=512)
    forbidden_ranges: list[tuple[float, float]] = Field(default_factory=list, max_length=512)
    seed_ranges: list[tuple[float, float]] = Field(default_factory=list, max_length=512)
    texture_ranges: list[tuple[float, float]] = Field(default_factory=list, max_length=512)
    variation_ranges: list[tuple[float, float]] = Field(default_factory=list, max_length=512)
    bridge_ranges: list[tuple[float, float]] = Field(default_factory=list, max_length=512)
    silence_ranges: list[tuple[float, float]] = Field(default_factory=list, max_length=512)
    fade_in_sec: float = Field(default=0.04, ge=0, le=30)
    fade_out_sec: float = Field(default=0.04, ge=0, le=30)
    crossfade_sec: float = Field(default=0.08, ge=0.001, le=30)
    tail_extension_sec: float = Field(default=2.0, ge=0.05, le=60)
    loop_mode: Literal["seam", "loop_points", "variation"] = "loop_points"
    variation_strength: float = Field(default=0.4, ge=0, le=1)
    target_rms_db: float = Field(default=-18, ge=-60, le=0)
    freeze_duration_sec: float = Field(default=8.0, ge=0.1, le=120)
    silence_threshold: float = Field(default=0.012, ge=0.0, le=1.0)
    onset_threshold: float = Field(default=0.32, ge=0.01, le=1.0)
    slice_count: int = Field(default=4, ge=2, le=64)
    prompt: str | None = Field(default=None, max_length=10_000)
    negative_prompt: str | None = Field(default=None, max_length=10_000)
    seed: int | None = Field(default=None, ge=-1, le=4_294_967_294)
    steps: int | None = Field(default=None, ge=1, le=250)
    cfg_scale: float | None = Field(default=None, ge=0.0, le=25.0)
    batch_size: int | None = Field(default=1, ge=1, le=16)
    lora: list[dict[str, Any]] = Field(default_factory=list, max_length=32)
    culture_id: str | None = Field(default=None, max_length=120)
    tags: list[str] = Field(default_factory=list, max_length=128)
    notes: str | None = Field(default=None, max_length=10_000)
    ratings: dict[str, Any] = Field(default_factory=dict)
    lineage: dict[str, Any] = Field(default_factory=dict)

    @field_validator("end_sec")
    @classmethod
    def validate_direct_region(cls, end_sec: float | None, info: Any) -> float | None:
        start_sec = info.data.get("start_sec") if hasattr(info, "data") else None
        if start_sec is not None and end_sec is not None and end_sec <= start_sec:
            raise ValueError("end_sec must be greater than start_sec")
        return end_sec


class AudioProcessRequest(JSONRequestModel):
    input_audio_path: str = Field(min_length=1, max_length=4096)
    metadata_path: str | None = Field(default=None, max_length=4096)
    output_name: str | None = Field(default=None, max_length=120)
    pitch_semitones: float = Field(default=0.0, ge=-48.0, le=48.0)
    stretch_ratio: float | None = Field(default=None, ge=0.05, le=20.0)
    target_duration_sec: float | None = Field(default=None, ge=0.01, le=380.0)
    engine: Literal["auto", "rubberband", "builtin"] = "rubberband"
    quality: Literal["fast", "fine"] = "fine"
    culture_id: str | None = Field(default=None, max_length=120)
    tags: list[str] = Field(default_factory=list, max_length=128)
    notes: str | None = Field(default=None, max_length=10_000)
    lineage: dict[str, Any] = Field(default_factory=dict)

    @field_validator("target_duration_sec")
    @classmethod
    def validate_ratio_or_duration(cls, target_duration_sec: float | None, info: Any) -> float | None:
        stretch_ratio = info.data.get("stretch_ratio") if hasattr(info, "data") else None
        if target_duration_sec is not None and stretch_ratio is not None:
            raise ValueError("Use either stretch_ratio or target_duration_sec, not both")
        return target_duration_sec


def _resolve_output_audio(path: str) -> Path:
    try:
        target = storage.resolve_existing_path(path, label="audio")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    try:
        target.relative_to(settings.output_root.resolve())
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="Only output audio files can be edited.") from exc
    if target.suffix.lower() != ".wav":
        raise HTTPException(status_code=422, detail="Audio tools currently require WAV source files.")
    return target


def _read_metadata(path: str | None) -> dict[str, Any]:
    if not path:
        return {}
    try:
        target = storage.resolve_existing_metadata_path(path, label="metadata")
        if target.suffix.lower() != ".json":
            return {}
        if target.stat().st_size > MAX_AUDIO_TOOL_METADATA_BYTES:
            return {}
        loaded = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            return {}
        validate_json_compatible(loaded, label="audio tool metadata")
        return loaded
    except (
        FileNotFoundError,
        PermissionError,
        UnicodeError,
        json.JSONDecodeError,
        OSError,
        RecursionError,
        ValueError,
    ):
        return {}


def _read_wav(path: Path) -> AudioBuffer:
    return read_wav(path, max_bytes=settings.max_upload_bytes)


def _slice_frames(
    payload: AudioBuffer, start_sec: float, end_sec: float
) -> tuple[np.ndarray, float]:
    if start_sec >= payload.duration or end_sec <= 0:
        raise HTTPException(status_code=422, detail="Audio region is outside the source duration.")
    start_frame = max(0, min(payload.frame_count - 1, math.floor(start_sec * payload.sample_rate)))
    end_frame = max(
        start_frame + 1, min(payload.frame_count, math.ceil(end_sec * payload.sample_rate))
    )
    return payload.frames[start_frame:end_frame], (end_frame - start_frame) / payload.sample_rate


def _normalize_frames(payload: AudioBuffer, target: float = 0.98) -> np.ndarray:
    peak = peak_level(payload.frames)
    if not peak:
        return payload.frames
    output = np.empty_like(payload.frames)
    np.divide(payload.frames, peak, out=output)
    output *= target
    return output


def _fade_frames(payload: AudioBuffer, fade_in_sec: float, fade_out_sec: float) -> np.ndarray:
    n = payload.frame_count
    attack = min(n, round(fade_in_sec * payload.sample_rate))
    release = min(n, round(fade_out_sec * payload.sample_rate))
    output = payload.frames.copy()
    for start in range(0, n, BLOCK):
        chunk = output[start : start + BLOCK]
        if start >= attack and start + len(chunk) <= n - release:
            continue
        index = np.arange(start, start + len(chunk))
        gain = np.minimum(1.0, index / attack) if attack else 1.0
        if release:
            gain = np.minimum(gain, (n - 1 - index) / release)
        chunk *= gain[:, None]
    return output


def _crossfade_loop_frames(payload: AudioBuffer, crossfade_sec: float) -> np.ndarray:
    overlap = min(payload.frame_count // 2, max(1, round(crossfade_sec * payload.sample_rate)))
    output = payload.frames.copy()
    for start in range(0, overlap, BLOCK):
        end = min(overlap, start + BLOCK)
        blend = np.arange(start + 1, end + 1)[:, None] / (overlap + 1)
        a, b = payload.frames[start:end], payload.frames[-overlap:][start:end]
        output[start:end] = a * (1 - blend) + b * blend
        output[-overlap:][start:end] = b * (1 - blend) + a * blend
    return output


def _payload_with_frames(payload: AudioBuffer, frames: np.ndarray) -> AudioBuffer:
    return replace(payload, frames=frames)


def _mono_safe_frames(payload: AudioBuffer) -> np.ndarray:
    return np.broadcast_to(channel_map(payload.frames, 1), payload.frames.shape)


def _texture_flatten_frames(payload: AudioBuffer) -> np.ndarray:
    output = payload.frames.copy()
    for start in range(0, len(output), BLOCK):
        chunk = output[start : start + BLOCK]
        excess = np.maximum(0, np.abs(chunk) - 0.28)
        chunk -= np.copysign(excess * 0.76, chunk)
    return _normalize_frames(replace(payload, frames=output), 0.72)


def _tail_extend_frames(payload: AudioBuffer, extension_sec: float) -> np.ndarray:
    extension = max(1, round(extension_sec * payload.sample_rate))
    n = payload.frame_count
    check_size(n + extension, payload.channels)
    tail_length = max(1, round(min(1.5, max(0.08, extension_sec * 0.5)) * payload.sample_rate))
    tail = payload.frames[-tail_length:]
    output = np.empty((n + extension, payload.channels))
    output[:n] = payload.frames
    for start in range(0, extension, BLOCK):
        index = np.arange(start, min(extension, start + BLOCK))
        gain = np.exp(-3.2 * index / max(1, extension - 1))
        output[n + start : n + start + len(index)] = tail[index % len(tail)] * gain[:, None]
    return output


def _trim_silence_frames(payload: AudioBuffer, threshold: float) -> np.ndarray:
    first = last = None
    for start in range(0, payload.frame_count, BLOCK):
        active = np.flatnonzero(
            (np.abs(payload.frames[start : start + BLOCK]) >= threshold).any(axis=1)
        )
        if len(active):
            if first is None:
                first = start + active[0]
            last = start + active[-1]
    if first is None:
        return payload.frames
    pad = round(0.025 * payload.sample_rate)
    return payload.frames[max(0, first - pad) : last + 1 + pad]


def _region_frames_or_center(
    payload: AudioBuffer, request: AudioToolRequest, default_sec: float = 0.3
) -> tuple[np.ndarray, float, float, float]:
    if request.start_sec is not None and request.end_sec is not None:
        minimum_span = 1.0 / payload.sample_rate
        latest_start = max(0.0, payload.duration - minimum_span)
        start = max(0.0, min(latest_start, request.start_sec))
        end = min(payload.duration, max(start + minimum_span, request.end_sec))
    else:
        span = min(payload.duration, max(0.04, default_sec))
        start = max(0.0, payload.duration * 0.5 - span * 0.5)
        end = min(payload.duration, start + span)
    frames, duration = _slice_frames(payload, start, end)
    return frames, duration, start, end


def _spectral_freeze_frames(
    payload: AudioBuffer, request: AudioToolRequest
) -> tuple[np.ndarray, float, dict[str, Any]]:
    region_frames, region_duration, start, end = _region_frames_or_center(payload, request)
    count = max(1, round(request.freeze_duration_sec * payload.sample_rate))
    check_size(count, payload.channels)
    if request.operation == "region_hold":
        output = np.empty((count, payload.channels))
        for i in range(0, count, BLOCK):
            output[i : i + BLOCK] = region_frames[
                np.arange(i, min(count, i + BLOCK)) % len(region_frames)
            ]
    else:
        output = spectral_freeze(region_frames, payload.sample_rate, count)
    fade = min(count // 3, max(1, round(0.08 * payload.sample_rate)))
    if fade:
        ramp = np.arange(fade)[:, None] / fade
        output[:fade] *= ramp
        output[-fade:] *= ramp[::-1]
    return (
        output,
        count / payload.sample_rate,
        {
            "freeze_source_start_sec": start,
            "freeze_source_end_sec": end,
            "freeze_source_duration": region_duration,
        },
    )


def _onset_regions(
    payload: AudioBuffer, threshold: float, max_regions: int = 16
) -> list[tuple[float, float]]:
    window = max(64, round(0.012 * payload.sample_rate))
    hop = max(32, window // 2)
    starts = range(0, payload.frame_count, hop)
    energies: list[tuple[int, float]] = []
    for frame in starts:
        chunk = payload.frames[frame : frame + window]
        energies.append((frame, math.sqrt(np.mean(chunk * chunk))))
    peak = max((energy for _, energy in energies), default=0)
    if peak <= 0:
        return []
    gate = peak * threshold
    min_gap = round(0.08 * payload.sample_rate)
    pre = round(0.015 * payload.sample_rate)
    post = round(0.24 * payload.sample_rate)
    regions: list[tuple[float, float]] = []
    last_start = -min_gap
    was_low = True
    previous = 0.0
    for frame, energy in energies:
        attack = energy > previous * 1.6
        previous = energy
        if energy >= gate and (was_low or attack) and frame - last_start >= min_gap:
            start_frame = max(0, frame - pre)
            end_frame = min(payload.frame_count, frame + post)
            regions.append((start_frame / payload.sample_rate, end_frame / payload.sample_rate))
            last_start = frame
            if len(regions) >= max_regions:
                break
        was_low = energy < gate * 0.55
    if not regions:
        regions.append((0.0, min(payload.duration, max(0.05, payload.duration / 4))))
    return regions


def _target_paths(request: AudioToolRequest, job_id: str, count: int = 1) -> list[tuple[Path, Path]]:
    stem = request.output_name or f"canvas_{request.operation}_{safe_stem(Path(request.input_audio_path).stem, 'sound')}"
    request_for_paths = request.model_copy(update={"output_name": stem})
    return storage.reserve_paths(request=request_for_paths, mode=f"audio-{request.operation}", job_id=job_id, count=count)


def _process_target_paths(request: AudioProcessRequest, job_id: str) -> tuple[Path, Path]:
    stem = request.output_name or f"canvas_time_pitch_{safe_stem(Path(request.input_audio_path).stem, 'sound')}"
    request_for_paths = request.model_copy(update={"output_name": stem})
    return storage.reserve_paths(
        request=request_for_paths,
        mode="audio-time-pitch",
        job_id=job_id,
        extension=".wav",
    )[0]


def _lineage_for(
    request: AudioToolRequest,
    *,
    source_audio: Path,
    source_metadata: dict[str, Any],
    region: dict[str, Any] | None,
    operation_params: dict[str, Any],
) -> dict[str, Any]:
    raw = request.lineage if isinstance(request.lineage, dict) else {}
    raw_params = raw.get("operation_params") if isinstance(raw.get("operation_params"), dict) else {}
    parent_id = (
        source_metadata.get("sound_id")
        or (source_metadata.get("lineage") if isinstance(source_metadata.get("lineage"), dict) else {}).get("id")
        or storage.relative_path(source_audio)
    )
    parent_metadata_paths = raw.get("parent_metadata_paths") if isinstance(raw.get("parent_metadata_paths"), list) else []
    if request.metadata_path and request.metadata_path not in parent_metadata_paths:
        parent_metadata_paths = [*parent_metadata_paths, request.metadata_path]
    parents = raw.get("parents") if isinstance(raw.get("parents"), list) else []
    if parent_id and parent_id not in parents:
        parents = [*parents, parent_id]
    return {
        **raw,
        "parents": parents,
        "parent_metadata_paths": parent_metadata_paths,
        "operation": LINEAGE_OPERATION_NAMES.get(request.operation, request.operation),
        "source_audio_path": storage.relative_path(source_audio),
        "region": region or raw.get("region") or raw.get("source_region"),
        "operation_params": {
            **raw_params,
            **operation_params,
            "source_audio_path": storage.relative_path(source_audio),
        },
    }


def _metadata_request(
    request: AudioToolRequest,
    *,
    source_audio: Path,
    source_metadata: dict[str, Any],
    duration: float,
    region: dict[str, Any] | None,
    operation_params: dict[str, Any],
) -> AudioToolRequest:
    lineage = _lineage_for(
        request,
        source_audio=source_audio,
        source_metadata=source_metadata,
        region=region,
        operation_params=operation_params,
    )
    source_prompt = source_metadata.get("prompt")
    source_negative = source_metadata.get("negative_prompt")
    source_tags = source_metadata.get("tags")
    prompt = request.prompt if request.prompt is not None else (
        source_prompt if isinstance(source_prompt, str) else ""
    )
    negative_prompt = request.negative_prompt if request.negative_prompt is not None else (
        source_negative if isinstance(source_negative, str) else ""
    )
    tags = request.tags if "tags" in request.model_fields_set else (
        source_tags if isinstance(source_tags, list) else []
    )
    return request.model_copy(
        update={
            "prompt": prompt,
            "negative_prompt": negative_prompt,
            "duration": duration,
            "tags": tags,
            "lineage": lineage,
        },
    )


def _write_tool_metadata(
    request: AudioToolRequest,
    *,
    metadata_path: Path,
    audio_path: Path,
    source_audio: Path,
    source_metadata: dict[str, Any],
    duration: float,
    sample_rate: int,
    region: dict[str, Any] | None,
    operation_params: dict[str, Any],
) -> dict[str, Any]:
    metadata_request = _metadata_request(
        request,
        source_audio=source_audio,
        source_metadata=source_metadata,
        duration=duration,
        region=region,
        operation_params=operation_params,
    )
    return storage.write_metadata(
        metadata_path=metadata_path,
        request=metadata_request,
        mode=f"audio-{request.operation}",
        provider="local",
        model="wav-tools",
        seed=request.seed if request.seed is not None else source_metadata.get("seed"),
        output_audio_path=audio_path,
        sample_rate=sample_rate,
        status="done",
        extra={
            "germinator_mode": LINEAGE_OPERATION_NAMES.get(request.operation, request.operation),
            "audio_io": operation_params["audio_io"],
            "tool_operation": request.operation,
            "notes": request.notes if request.notes is not None else source_metadata.get("notes"),
        },
    )


def _lineage_for_process(
    request: AudioProcessRequest,
    *,
    source_audio: Path,
    source_metadata: dict[str, Any],
    operation_params: dict[str, Any],
) -> dict[str, Any]:
    raw = request.lineage if isinstance(request.lineage, dict) else {}
    raw_params = raw.get("operation_params") if isinstance(raw.get("operation_params"), dict) else {}
    parent_id = (
        source_metadata.get("sound_id")
        or (source_metadata.get("lineage") if isinstance(source_metadata.get("lineage"), dict) else {}).get("id")
        or storage.relative_path(source_audio)
    )
    parent_metadata_paths = raw.get("parent_metadata_paths") if isinstance(raw.get("parent_metadata_paths"), list) else []
    if request.metadata_path and request.metadata_path not in parent_metadata_paths:
        parent_metadata_paths = [*parent_metadata_paths, request.metadata_path]
    parents = raw.get("parents") if isinstance(raw.get("parents"), list) else []
    if parent_id and parent_id not in parents:
        parents = [*parents, parent_id]
    return {
        **raw,
        "parents": parents,
        "parent_metadata_paths": parent_metadata_paths,
        "operation": "time_pitch_process",
        "source_audio_path": storage.relative_path(source_audio),
        "operation_params": {
            **raw_params,
            **operation_params,
            "source_audio_path": storage.relative_path(source_audio),
        },
    }


def _process_metadata_request(
    request: AudioProcessRequest,
    *,
    source_audio: Path,
    source_metadata: dict[str, Any],
    duration: float,
    operation_params: dict[str, Any],
) -> GenerateRequest:
    lineage = _lineage_for_process(
        request,
        source_audio=source_audio,
        source_metadata=source_metadata,
        operation_params=operation_params,
    )
    raw_seed = source_metadata.get("seed")
    try:
        seed = int(raw_seed) if raw_seed is not None else -1
    except (TypeError, ValueError, OverflowError):
        seed = -1
    if not -1 <= seed <= 4_294_967_294:
        seed = -1
    return GenerateRequest(
        provider="mock",
        model=operation_params["engine"],
        prompt=str(source_metadata.get("prompt") or "Time/pitch processed source"),
        negative_prompt=str(source_metadata.get("negative_prompt") or ""),
        duration=duration,
        seed=seed,
        batch_size=1,
        output_name=request.output_name,
        culture_id=request.culture_id or source_metadata.get("culture_id"),
        tags=request.tags or source_metadata.get("tags") or [],
        notes=request.notes if request.notes is not None else source_metadata.get("notes"),
        lineage=lineage,
    )


def _rubberband_binary() -> str | None:
    return shutil.which("rubberband-r3") or shutil.which("rubberband")


def _rubberband_command(
    binary: str,
    request: AudioProcessRequest,
    source_audio: Path,
    output_audio: Path,
    ratio: float,
) -> list[str]:
    command = [
        binary,
        "-t",
        f"{ratio:.8f}",
        "-p",
        f"{request.pitch_semitones:.8f}",
    ]
    command.append("-3" if request.quality == "fine" else "-2")
    command.extend([str(source_audio), str(output_audio)])
    return command


def _update_existing_metadata(
    request: AudioToolRequest,
    source_audio: Path,
    *,
    job_id: str,
) -> Path:
    if request.metadata_path:
        try:
            metadata_path = storage.resolve_existing_metadata_path(
                request.metadata_path,
                label="metadata",
            )
            if metadata_path.suffix.lower() != ".json":
                raise FileNotFoundError
            if metadata_path.stat().st_size > MAX_AUDIO_TOOL_METADATA_BYTES:
                raise HTTPException(status_code=413, detail="Metadata exceeds the 10 MB limit")
        except (FileNotFoundError, PermissionError) as exc:
            raise HTTPException(status_code=404, detail=f"Metadata not found: {request.metadata_path}") from exc
        try:
            loaded = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (UnicodeError, json.JSONDecodeError, OSError, RecursionError) as exc:
            raise HTTPException(status_code=422, detail=f"Invalid metadata JSON: {exc}") from exc
        if not isinstance(loaded, dict):
            raise HTTPException(status_code=422, detail="Metadata must be a JSON object")
        try:
            validate_json_compatible(loaded, label="audio tool metadata")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        data = loaded
    else:
        metadata_path = _target_paths(request, job_id, 1)[0][1]
        data = {
            "app": PRODUCT_NAME,
            "product": PRODUCT_NAME,
            "legacy_app": LEGACY_ENGINE_NAME,
            "concept": SOUND_MATTER_CONCEPT,
            "engine": settings.engine_name,
            "provider": "local",
            "runtime": "audio-tool",
            "model": "wav-tools",
            "mode": "audio-metadata",
            "technical_mode": "audio-metadata",
            "germinator_mode": "archive",
            "output_audio_path": storage.relative_path(source_audio),
            "absolute_output_audio_path": storage.absolute_path(source_audio),
            "metadata_path": storage.relative_path(metadata_path),
            "absolute_metadata_path": storage.absolute_path(metadata_path),
            "created_at": utc_now_iso(),
            "status": "done",
            "sound_id": f"sound_{metadata_path.stem}",
            "parents": [],
            "children": [],
            "operation": "metadata",
            "operation_params": {},
            "lineage": {
                "id": f"sound_{metadata_path.stem}",
                "parents": [],
                "children": [],
                "operation": "metadata",
                "operation_params": {},
                "audio_path": storage.relative_path(source_audio),
                "metadata_path": storage.relative_path(metadata_path),
            },
        }

    if request.prompt is not None:
        data["prompt"] = request.prompt
    if request.negative_prompt is not None:
        data["negative_prompt"] = request.negative_prompt
    if "tags" in request.model_fields_set:
        data["tags"] = request.tags
    if request.notes is not None:
        data["notes"] = request.notes
    if "ratings" in request.model_fields_set:
        current_ratings = data.get("ratings") if isinstance(data.get("ratings"), dict) else {}
        data["ratings"] = {**current_ratings, **request.ratings} if request.ratings else {}
    data["updated_at"] = utc_now_iso()
    data["tool_operation"] = "metadata"
    operation_params = data.get("operation_params") if isinstance(data.get("operation_params"), dict) else {}
    request_params = request.lineage.get("operation_params") if isinstance(request.lineage, dict) and isinstance(request.lineage.get("operation_params"), dict) else {}
    operation_params.update(request_params)
    operation_params["metadata_edited_at"] = data["updated_at"]
    if request.prompt is not None:
        operation_params["prompt"] = request.prompt
    if request.negative_prompt is not None:
        operation_params["negative_prompt"] = request.negative_prompt
    if "tags" in request.model_fields_set:
        operation_params["tags"] = request.tags
    data["operation_params"] = operation_params
    lineage = data.get("lineage") if isinstance(data.get("lineage"), dict) else {}
    lineage["audio_path"] = storage.relative_path(source_audio)
    lineage["metadata_path"] = storage.relative_path(metadata_path)
    if request.prompt is not None:
        lineage["prompt"] = request.prompt
    lineage_params = lineage.get("operation_params") if isinstance(lineage.get("operation_params"), dict) else {}
    lineage_params.update(request_params)
    lineage_params["metadata_edited_at"] = data["updated_at"]
    if request.prompt is not None:
        lineage_params["prompt"] = request.prompt
    if request.negative_prompt is not None:
        lineage_params["negative_prompt"] = request.negative_prompt
    if "tags" in request.model_fields_set:
        lineage_params["tags"] = request.tags
    lineage["operation_params"] = lineage_params
    data["lineage"] = lineage
    audio = data.get("audio") if isinstance(data.get("audio"), dict) else {}
    audio["path"] = storage.relative_path(source_audio)
    audio["absolute_path"] = storage.absolute_path(source_audio)
    data["audio"] = audio
    storage.write_json_atomic(metadata_path, data, touch_library=True)
    return metadata_path


@router.post("/audio/process", response_model=GenerationResult)
def process_audio(request: AudioProcessRequest) -> GenerationResult:
    try:
        source_audio = _resolve_output_audio(request.input_audio_path)
    except HTTPException as exc:
        if exc.status_code in {403, 404}:
            raise HTTPException(status_code=422, detail=exc.detail) from exc
        raise
    source_metadata = _read_metadata(request.metadata_path)
    payload = _read_wav(source_audio)
    binary = _rubberband_binary() if request.engine != "builtin" else None
    engine = "rubberband" if binary else "builtin"
    if not binary and request.engine == "rubberband":
        raise HTTPException(
            status_code=422,
            detail="Rubber Band is not installed. Install the `rubberband` or `rubberband-r3` command-line tool to use time-stretch/pitch-shift processing.",
        )

    ratio = request.stretch_ratio
    if ratio is None:
        ratio = request.target_duration_sec / payload.duration if (request.target_duration_sec and payload.duration) else 1.0
    ratio = float(ratio)
    if not 0.05 <= ratio <= 20.0:
        raise HTTPException(
            status_code=422,
            detail="Requested target duration requires a stretch ratio outside 0.05–20.0.",
        )
    expected_duration = payload.duration * ratio
    if expected_duration > 380.0:
        raise HTTPException(
            status_code=422,
            detail="Time-stretched output would exceed the 380-second limit.",
        )
    processed = None
    if not binary:
        processed = time_pitch(
            payload.frames, payload.sample_rate, max(1, round(payload.frame_count * ratio)),
            request.pitch_semitones, request.quality,
        )
    job_id = storage.new_job("audio-time-pitch", request.model_dump())
    audio_path, metadata_path = _process_target_paths(request, job_id)
    audio_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if binary:
            command = _rubberband_command(binary, request, source_audio, audio_path, ratio)
            # Fixed Rubber Band executable, numeric flags, and storage-confined paths; no shell is used.
            subprocess.run(command, check=True, capture_output=True, text=True, timeout=settings.provider_timeout_seconds, stdin=subprocess.DEVNULL)  # nosemgrep: python.django.security.injection.command.subprocess-injection.subprocess-injection
        else:
            write_wav(audio_path, processed, payload.sample_rate, "FLOAT")
    except subprocess.TimeoutExpired as exc:
        storage.discard_uncommitted([(audio_path, metadata_path)])
        storage.record_result(
            GenerationResult(
                job_id=job_id,
                status="error",
                error="Rubber Band processing timed out.",
                provider="local",
                model=engine,
                mode="audio-time-pitch",
            )
        )
        raise HTTPException(status_code=504, detail="Rubber Band processing timed out.") from exc
    except subprocess.CalledProcessError as exc:
        storage.discard_uncommitted([(audio_path, metadata_path)])
        storage.record_result(
            GenerationResult(
                job_id=job_id,
                status="error",
                error="Rubber Band processing failed.",
                provider="local",
                model=engine,
                mode="audio-time-pitch",
            )
        )
        raise HTTPException(status_code=422, detail="Rubber Band processing failed.") from exc
    except (OSError, ValueError, RuntimeError) as exc:
        storage.discard_uncommitted([(audio_path, metadata_path)])
        storage.record_result(
            GenerationResult(
                job_id=job_id,
                status="error",
                error=f"Time/pitch processing failed: {exc}",
                provider="local",
                model=engine,
                mode="audio-time-pitch",
            )
        )
        raise HTTPException(status_code=422, detail="Time/pitch processing failed.") from exc
    try:
        output_payload = _read_wav(audio_path)
        operation_params = {
            "operation": "time_pitch_process",
            "engine": engine,
            "binary": Path(binary).name if binary else None,
            "quality": request.quality,
            "pitch_semitones": request.pitch_semitones,
            "stretch_ratio": ratio,
            "source_duration": payload.duration,
            "output_duration": output_payload.duration,
            "requested_target_duration": request.target_duration_sec,
        }
        metadata_request = _process_metadata_request(
            request,
            source_audio=source_audio,
            source_metadata=source_metadata,
            duration=output_payload.duration or expected_duration,
            operation_params=operation_params,
        )
        metadata_request = metadata_request.model_copy(update={"job_id": job_id})
        storage.write_metadata(
            metadata_path=metadata_path,
            request=metadata_request,
            mode="audio-time-pitch",
            provider="local",
            model=engine,
            seed=metadata_request.seed,
            output_audio_path=audio_path,
            sample_rate=output_payload.sample_rate,
            status="done",
            extra={
                "germinator_mode": "time_pitch",
                "audio_io": {"source": payload.source.manifest(), "output": output_payload.source.manifest(),
                             "operation": engine},
                "tool_operation": "time_pitch_process",
                "source_type": "time_pitch",
                "time_pitch": operation_params,
            },
        )
    except Exception as exc:
        storage.discard_uncommitted([(audio_path, metadata_path)])
        storage.record_result(
            GenerationResult(
                job_id=job_id,
                status="error",
                error=str(exc),
                provider="local",
                model=engine,
                mode="audio-time-pitch",
            )
        )
        raise
    result = GenerationResult(
        job_id=job_id,
        status="done",
        audio_files=[storage.relative_path(audio_path)],
        metadata_files=[storage.relative_path(metadata_path)],
        duration=output_payload.duration,
        sample_rate=output_payload.sample_rate,
        provider="local",
        model=engine,
        mode="audio-time-pitch",
    )
    storage.record_result(result)
    return result


@router.post("/audio-tools/operate", response_model=GenerationResult)
def operate_audio(request: AudioToolRequest) -> GenerationResult:
    source_audio = _resolve_output_audio(request.input_audio_path)
    source_metadata = _read_metadata(request.metadata_path)

    if request.operation != "convert" and (request.output_sample_rate or request.output_channels):
        raise HTTPException(422, "Use convert to change sample rate or channels")
    if request.operation in {"metadata", "duplicate"} and request.output_subtype:
        raise HTTPException(422, "Use convert to change WAV encoding")
    if request.operation == "metadata":
        if storage.retained_group(source_audio):
            raise HTTPException(409, "Make an independent copy before editing a retained render.")
        job_id = storage.new_job("audio-metadata", request.model_dump())
        try:
            metadata_path = _update_existing_metadata(
                request,
                source_audio,
                job_id=job_id,
            )
            result = GenerationResult(
                job_id=job_id,
                status="done",
                audio_files=[storage.relative_path(source_audio)],
                metadata_files=[storage.relative_path(metadata_path)],
                provider="local",
                model="wav-tools",
                mode="audio-metadata",
            )
            storage.record_result(result)
            return result
        except Exception as exc:
            storage.record_result(
                GenerationResult(
                    job_id=job_id,
                    status="error",
                    error=str(exc),
                    provider="local",
                    model="wav-tools",
                    mode="audio-metadata",
                )
            )
            raise

    payload = _read_wav(source_audio)

    outputs: list[tuple[np.ndarray, float, dict[str, Any] | None, dict[str, Any]]] = []
    if request.operation == "convert":
        rate = request.output_sample_rate or payload.sample_rate
        channels = request.output_channels or payload.channels
        frames = channel_map(payload.frames, channels)
        frames = resample(frames, payload.sample_rate, rate)
        payload = replace(payload, frames=frames, sample_rate=rate)
        outputs.append((frames, payload.duration, None, {}))
    elif request.operation == "extract_region":
        if request.start_sec is None or request.end_sec is None:
            raise HTTPException(status_code=422, detail="extract_region requires start_sec and end_sec.")
        frames, duration = _slice_frames(payload, request.start_sec, request.end_sec)
        lineage_region = request.lineage.get("region") if isinstance(request.lineage, dict) and isinstance(request.lineage.get("region"), dict) else {}
        region = {
            **lineage_region,
            "purpose": "extract",
            "start_sec": round(request.start_sec, 3),
            "end_sec": round(request.end_sec, 3),
        }
        outputs.append((frames, duration, region, {"start_sec": request.start_sec, "end_sec": request.end_sec}))
    elif request.operation == "slice":
        if request.regions:
            for index, region_spec in enumerate(request.regions, start=1):
                frames, duration = _slice_frames(payload, region_spec.start_sec, region_spec.end_sec)
                region = {
                    "id": region_spec.id,
                    "purpose": region_spec.purpose or "slice",
                    "region_type": region_spec.region_type,
                    "label": region_spec.label,
                    "role": region_spec.role,
                    "behavior": region_spec.behavior,
                    "intent": region_spec.intent,
                    "locked": region_spec.locked,
                    "start_sec": round(region_spec.start_sec, 3),
                    "end_sec": round(region_spec.end_sec, 3),
                }
                outputs.append((frames, duration, region, {"slice_index": index, "start_sec": region_spec.start_sec, "end_sec": region_spec.end_sec}))
        else:
            for index in range(request.slice_count):
                start = (payload.duration / request.slice_count) * index
                end = (payload.duration / request.slice_count) * (index + 1)
                frames, duration = _slice_frames(payload, start, end)
                region = {"purpose": "slice", "start_sec": round(start, 3), "end_sec": round(end, 3)}
                outputs.append((frames, duration, region, {"slice_index": index + 1, "slice_count": request.slice_count, "start_sec": start, "end_sec": end}))
    elif request.operation == "normalize":
        outputs.append((_normalize_frames(payload), payload.duration, None, {"target_peak": 0.98}))
    elif request.operation == "loudness_match":
        power = 0.0
        for i in range(0, payload.frame_count, BLOCK):
            block = payload.frames[i : i + BLOCK]
            power += float(np.sum(block * block))
        rms = math.sqrt(power / payload.frames.size)
        peak = peak_level(payload.frames)
        gain = min(10 ** (request.target_rms_db / 20) / rms, 0.98 / peak) if rms else 1
        outputs.append((payload.frames * gain, payload.duration, None, {
            "target_rms_db": request.target_rms_db, "gain": gain, "peak_limit": 0.98,
        }))
    elif request.operation in {"seam_healer", "loop_doctor"}:
        frames, _, start, _ = _region_frames_or_center(payload, request, payload.duration)
        mode = request.loop_mode if request.operation == "loop_doctor" else "seam"
        repaired, params = repair_loop(
            frames, payload.sample_rate, request.crossfade_sec, mode, request.variation_strength
        )
        offset = math.floor(start * payload.sample_rate)
        params["start_frame"] += offset
        params["end_frame"] += offset
        region = {"purpose": request.operation,
                  "start_sec": params["start_frame"] / payload.sample_rate,
                  "end_sec": params["end_frame"] / payload.sample_rate}
        fade_in = request.fade_in_sec if "fade_in_sec" in request.model_fields_set else 0
        fade_out = request.fade_out_sec if "fade_out_sec" in request.model_fields_set else 0
        if fade_in or fade_out:
            repaired = _fade_frames(_payload_with_frames(payload, repaired), fade_in, fade_out)
        params.update(crossfade_sec=request.crossfade_sec, variation_strength=request.variation_strength,
                      fade_in_sec=fade_in, fade_out_sec=fade_out)
        outputs.append((repaired, len(repaired) / payload.sample_rate, region, params))
    elif request.operation == "tail_extender":
        if payload.duration + request.tail_extension_sec > 380.0:
            raise HTTPException(
                status_code=422,
                detail="Tail-extended output would exceed the 380-second limit.",
            )
        frames = _tail_extend_frames(payload, request.tail_extension_sec)
        duration = len(frames) / float(payload.sample_rate)
        outputs.append((frames, duration, None, {"tail_extension_sec": request.tail_extension_sec}))
    elif request.operation == "texture_flatten":
        outputs.append((_texture_flatten_frames(payload), payload.duration, None, {"compression": "soft", "target_peak": 0.72}))
    elif request.operation == "silence_cleaner":
        frames = _trim_silence_frames(payload, request.silence_threshold)
        duration = len(frames) / float(payload.sample_rate)
        outputs.append((frames, duration, None, {"silence_threshold": request.silence_threshold}))
    elif request.operation in {"spectral_freeze", "region_hold"}:
        frames, duration, params = _spectral_freeze_frames(payload, request)
        region = {
            "purpose": "texture",
            "region_type": "texture",
            "intent": request.operation.replace("_", " "),
            "start_sec": round(params.get("freeze_source_start_sec", request.start_sec or 0), 3),
            "end_sec": round(params.get("freeze_source_end_sec", request.end_sec or min(payload.duration, 0.3)), 3),
        }
        outputs.append((frames, duration, region, {"freeze_duration_sec": request.freeze_duration_sec, **params}))
    elif request.operation == "onset_splitter":
        regions = _onset_regions(payload, request.onset_threshold, max_regions=request.slice_count)
        for index, (start, end) in enumerate(regions, start=1):
            frames, duration = _slice_frames(payload, start, end)
            region = {"purpose": "onset", "region_type": "accent", "intent": "split onset", "start_sec": round(start, 3), "end_sec": round(end, 3)}
            outputs.append((frames, duration, region, {"slice_index": index, "slice_count": len(regions), "start_sec": start, "end_sec": end, "onset_threshold": request.onset_threshold}))
    elif request.operation == "phase_mono_check":
        outputs.append((_mono_safe_frames(payload), payload.duration, None, levels(payload.frames)))
    elif request.operation == "stem_extract_prep":
        frames = _trim_silence_frames(payload, request.silence_threshold)
        work_payload = _payload_with_frames(payload, frames)
        frames = _mono_safe_frames(work_payload)
        work_payload = _payload_with_frames(payload, frames)
        frames = _normalize_frames(work_payload)
        work_payload = _payload_with_frames(payload, frames)
        frames = _fade_frames(work_payload, request.fade_in_sec, request.fade_out_sec)
        duration = len(frames) / float(payload.sample_rate)
        outputs.append((frames, duration, None, {"stem_extract_prep": True, "silence_threshold": request.silence_threshold, "fade_in_sec": request.fade_in_sec, "fade_out_sec": request.fade_out_sec}))
    elif request.operation == "fade":
        outputs.append((_fade_frames(payload, request.fade_in_sec, request.fade_out_sec), payload.duration, None, {"fade_in_sec": request.fade_in_sec, "fade_out_sec": request.fade_out_sec}))
    elif request.operation == "crossfade_loop":
        outputs.append((_crossfade_loop_frames(payload, request.crossfade_sec), payload.duration, None, {"crossfade_sec": request.crossfade_sec}))
    elif request.operation == "reverse":
        outputs.append((payload.frames[::-1], payload.duration, None, {}))
    elif request.operation == "duplicate":
        outputs.append((payload.frames, payload.duration, None, {}))

    if not outputs and request.operation == "onset_splitter":
        raise HTTPException(status_code=422, detail="No audible onset found in this source.")
    if not outputs:
        raise HTTPException(status_code=422, detail=f"Unsupported audio tool operation: {request.operation}")

    for frames, duration, _, _ in outputs:
        if len(frames) == 0 or duration <= 0:
            raise HTTPException(status_code=422, detail="Audio tool produced an empty output.")
        if duration > 380.0:
            raise HTTPException(status_code=422, detail="Audio tool output exceeds 380 seconds.")

    job_id = storage.new_job("audio-tool", request.model_dump())
    request = request.model_copy(update={"job_id": job_id})
    paths = _target_paths(request, job_id, len(outputs))
    audio_files: list[str] = []
    metadata_files: list[str] = []
    try:
        for index, (
            (frames, output_duration, region, operation_params),
            (audio_path, metadata_path),
        ) in enumerate(zip(outputs, paths, strict=True), start=1):
            if request.operation == "duplicate":
                shutil.copyfile(source_audio, audio_path)
                with audio_path.open("rb") as copied:
                    if hashlib.file_digest(copied, "sha256").hexdigest() != payload.source.sha256:
                        raise HTTPException(409, "Source changed during duplication")
                rendered_duration = output_duration
                output = payload.source.manifest()
            else:
                subtype = request.output_subtype or payload.source.subtype
                output = write_wav(audio_path, frames, payload.sample_rate, subtype,
                                   dither=reducing_depth(payload.source.subtype, subtype))
                rendered_duration = len(frames) / payload.sample_rate
            mapping = "preserve"
            if payload.channels != payload.source.channels:
                mapping = "mean" if payload.channels == 1 else "duplicate_mono"
            elif request.operation in {"phase_mono_check", "stem_extract_prep"}:
                mapping = "mean_to_all"
            audio_io = {
                "source": payload.source.manifest(), "output": output,
                "resampler": RESAMPLER if payload.sample_rate != payload.source.sample_rate else None,
                "channel_map": mapping, "operation": request.operation,
            }
            params = {"operation": request.operation, **operation_params, "audio_io": audio_io}
            if len(outputs) > 1:
                params.setdefault("slice_index", index)
                params.setdefault("slice_count", len(outputs))
            _write_tool_metadata(
                request,
                metadata_path=metadata_path,
                audio_path=audio_path,
                source_audio=source_audio,
                source_metadata=source_metadata,
                duration=rendered_duration,
                sample_rate=payload.sample_rate,
                region=region,
                operation_params=params,
            )
            audio_files.append(storage.relative_path(audio_path))
            metadata_files.append(storage.relative_path(metadata_path))
    except Exception as exc:
        storage.discard_uncommitted(paths)
        storage.record_result(
            GenerationResult(
                job_id=job_id,
                status="error",
                error=str(exc),
                provider="local",
                model="wav-tools",
                mode=f"audio-{request.operation}",
            )
        )
        raise

    result = GenerationResult(
        job_id=job_id,
        status="done",
        audio_files=audio_files,
        metadata_files=metadata_files,
        duration=outputs[0][1] if len(outputs) == 1 else None,
        sample_rate=payload.sample_rate,
        provider="local",
        model="wav-tools",
        mode=f"audio-{request.operation}",
    )
    storage.record_result(result)
    return result
