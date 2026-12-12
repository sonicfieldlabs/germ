from __future__ import annotations

import json
from collections import OrderedDict
from pathlib import Path
from threading import Lock
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException

from server.identity import LEGACY_ENGINE_NAME, PRODUCT_NAME, SOUND_MATTER_CONCEPT, SOUND_MATTER_SCALES
from server.registry import storage
from server.measurements import cached, levels
from server.routes.control import _analyze_features, _read_analysis_wav, _resolve_output_wav
from server.schemas import (
    ControlAudioAnalysisRequest,
    ControlFeatureSummary,
    MicroBiomeResult,
    MicroBiomeSaveRequest,
    MicroBiomeSummary,
    MicroMatterProfileResult,
    MicroMatterRequest,
    validate_json_compatible,
)
from server.storage import safe_stem, utc_now_iso


router = APIRouter(prefix="/micro", tags=["micro"])

MICRO_FEATURES = [
    "envelope",
    "rms",
    "transient",
    "spectral_centroid",
    "onset_density",
    "tempo",
    "timbre",
    "pitch",
]

MAX_MICRO_POINTS_PER_FEATURE = 4000
MATTER_PROFILE_CACHE_LIMIT = 8
MATTER_PROFILE_CACHE_MAX_POINTS = 160_000
MAX_BIOME_COUNT = 128
MAX_BIOME_STATE_BYTES = 1_000_000
_MATTER_PROFILE_ANALYSIS_CACHE_LOCK = Lock()
_MATTER_PROFILE_ANALYSIS_CACHE: OrderedDict[
    tuple[str, float, float, tuple[str, ...]],
    tuple[dict[str, list[dict[str, float]]], list[ControlFeatureSummary]],
] = OrderedDict()


def _summary_map(summaries: list[ControlFeatureSummary]) -> dict[str, ControlFeatureSummary]:
    return {summary.feature: summary for summary in summaries}


def _summary_value(
    summaries: dict[str, ControlFeatureSummary],
    feature: str,
    key: str,
    fallback: float = 0.0,
) -> float:
    summary = summaries.get(feature)
    if not summary:
        return fallback
    value = getattr(summary, key, fallback)
    return float(value if value is not None else fallback)


def _micro_descriptors(
    *,
    summaries: list[ControlFeatureSummary],
    duration: float,
) -> dict[str, Any]:
    by_feature = _summary_map(summaries)
    transient_events = int(_summary_value(by_feature, "transient", "event_count"))
    onset_mean = _summary_value(by_feature, "onset_density", "mean")
    transient_mean = _summary_value(by_feature, "transient", "mean")
    spectral_mean = _summary_value(by_feature, "spectral_centroid", "mean")
    spectral_peak = _summary_value(by_feature, "spectral_centroid", "max")
    timbre_mean = _summary_value(by_feature, "timbre", "mean")
    rms_mean = _summary_value(by_feature, "rms", "mean")
    pitch_mean = _summary_value(by_feature, "pitch", "mean")
    grain_density = max(onset_mean, transient_mean)
    quanta_rate = transient_events / max(duration, 1e-9)
    cell_count = max(1, int(round((duration * 8.0) + (grain_density * duration * 90.0))))
    swarm_spread = max(0.0, min(1.0, (spectral_peak * 0.55) + (onset_mean * 0.30) + (rms_mean * 0.15)))
    return {
        "grain_density": round(grain_density, 6),
        "cell_count": cell_count,
        "transient_cells": transient_events,
        "quanta_rate": round(quanta_rate, 6),
        "swarm_spread": round(swarm_spread, 6),
        "spectral_tissue": {
            "centroid_mean": round(spectral_mean, 6),
            "centroid_peak": round(spectral_peak, 6),
            "timbre_mean": round(timbre_mean, 6),
        },
        "pitch_body": round(pitch_mean, 6),
        "amplitude_body": round(rms_mean, 6),
    }


def _module_suggestions(descriptors: dict[str, Any]) -> list[dict[str, Any]]:
    suggestions = [
        {
            "module": "microscope",
            "reason": "Inspect density, transients, and spectral tissue before routing.",
        }
    ]
    if descriptors.get("grain_density", 0) >= 0.35:
        suggestions.append({"module": "grain_culture", "reason": "Dense material can be split into reusable grain cells."})
        suggestions.append({"module": "swarm", "reason": "High grain density can become a performable cloud."})
    if descriptors.get("transient_cells", 0) >= 4:
        suggestions.append({"module": "cell_splitter", "reason": "Transient cells are strong enough for micro-event slicing."})
    spectral = descriptors.get("spectral_tissue") if isinstance(descriptors.get("spectral_tissue"), dict) else {}
    if spectral.get("centroid_peak", 0) >= 0.45:
        suggestions.append({"module": "spectral_tissue", "reason": "Bright tissue supports freeze, smear, and mask gestures."})
    if descriptors.get("quanta_rate", 0) >= 8:
        suggestions.append({"module": "quanta", "reason": "Fast micro-events can be treated as time-frequency particles."})
    return suggestions


def _micro_profile_items(limit: int = 100) -> list[dict[str, Any]]:
    micro_dir = storage.settings.output_root / "micro"
    if not micro_dir.exists():
        return []
    items: list[dict[str, Any]] = []
    entries: list[tuple[Path, float]] = []
    for path in micro_dir.glob("*.json"):
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 10 * 1024 * 1024:
                continue
            entries.append((path, path.stat().st_mtime))
        except OSError:
            continue
    entries.sort(key=lambda item: item[1], reverse=True)
    for path, _ in entries:
        if len(items) >= limit:
            break
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (UnicodeError, json.JSONDecodeError, OSError, RecursionError):
            continue
        if isinstance(data, dict):
            try:
                validate_json_compatible(data, label="matter profile")
            except ValueError:
                continue
            data["_profile_file"] = storage.relative_path(path)
            items.append(data)
    return items


def _biome_dir() -> Path:
    path = storage.settings.micro_biome_dir
    path.mkdir(parents=True, exist_ok=True)
    return path


def _biome_summary(path: Path, data: dict[str, Any]) -> MicroBiomeSummary:
    state = data.get("state") if isinstance(data.get("state"), dict) else {}
    return MicroBiomeSummary(
        id=str(data.get("id") or path.stem),
        name=str(data.get("name") or path.stem),
        biome_file=storage.relative_path(path),
        created_at=data.get("created_at"),
        updated_at=data.get("updated_at"),
        germ_count=len(state.get("germs") if isinstance(state.get("germs"), list) else []),
        module_count=len(state.get("modules") if isinstance(state.get("modules"), list) else []),
    )


def _read_biome(path: Path) -> dict[str, Any]:
    try:
        if (
            path.is_symlink()
            or not path.is_file()
            or path.resolve().parent != _biome_dir().resolve()
            or path.stat().st_size > MAX_BIOME_STATE_BYTES + 100_000
        ):
            raise HTTPException(status_code=404, detail=f"Biome not found: {path.stem}")
    except OSError as exc:
        raise HTTPException(status_code=404, detail=f"Biome not found: {path.stem}") from exc
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError, OSError, RecursionError) as exc:
        raise HTTPException(status_code=404, detail=f"Biome not found: {path.stem}") from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=422, detail="Biome file must contain a JSON object")
    try:
        validate_json_compatible(data, label="biome")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return data


@router.get("/biomes", response_model=list[MicroBiomeSummary])
def list_biomes() -> list[MicroBiomeSummary]:
    items: list[MicroBiomeSummary] = []
    entries: list[tuple[Path, float]] = []
    for path in _biome_dir().glob("*.json"):
        try:
            if path.is_symlink() or not path.is_file():
                continue
            entries.append((path, path.stat().st_mtime))
        except OSError:
            continue
    entries.sort(key=lambda item: item[1], reverse=True)
    for path, _ in entries:
        if len(items) >= MAX_BIOME_COUNT:
            break
        try:
            data = _read_biome(path)
        except HTTPException:
            continue
        items.append(_biome_summary(path, data))
    return items


@router.post("/biomes", response_model=MicroBiomeResult)
def save_biome(request: MicroBiomeSaveRequest) -> MicroBiomeResult:
    biome_id = safe_stem(request.name, fallback="")
    if not biome_id:
        raise HTTPException(status_code=422, detail="Biome name must contain a letter or number.")
    path = _biome_dir() / f"{biome_id}.json"
    if not path.exists() and len(list(_biome_dir().glob("*.json"))) >= MAX_BIOME_COUNT:
        raise HTTPException(status_code=400, detail=f"Biome limit reached ({MAX_BIOME_COUNT}).")
    try:
        state_bytes = len(
            json.dumps(request.state, separators=(",", ":"), allow_nan=False).encode("utf-8")
        )
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="Biome state must be finite JSON") from exc
    if state_bytes > MAX_BIOME_STATE_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Biome state exceeds the {MAX_BIOME_STATE_BYTES} byte limit.",
        )
    existing = _read_biome(path) if path.exists() else {}
    now = utc_now_iso()
    artifact = {
        "type": "micro_biome",
        "id": biome_id,
        "name": request.name,
        "created_at": existing.get("created_at") or now,
        "updated_at": now,
        "state": request.state,
    }
    storage.write_json_atomic(path, artifact, touch_library=False)
    return MicroBiomeResult(status="done", biome=_biome_summary(path, artifact), state=request.state)


@router.get("/biomes/{biome_id}", response_model=MicroBiomeResult)
def get_biome(biome_id: str) -> MicroBiomeResult:
    safe_id = safe_stem(biome_id, fallback="")
    if not safe_id:
        raise HTTPException(status_code=404, detail=f"Biome not found: {biome_id}")
    path = _biome_dir() / f"{safe_id}.json"
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Biome not found: {biome_id}")
    data = _read_biome(path)
    state = data.get("state") if isinstance(data.get("state"), dict) else {}
    return MicroBiomeResult(status="done", biome=_biome_summary(path, data), state=state)


@router.delete("/biomes/{biome_id}", response_model=MicroBiomeResult)
def delete_biome(biome_id: str) -> MicroBiomeResult:
    safe_id = safe_stem(biome_id, fallback="")
    if not safe_id:
        raise HTTPException(status_code=404, detail=f"Biome not found: {biome_id}")
    path = _biome_dir() / f"{safe_id}.json"
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Biome not found: {biome_id}")
    data = _read_biome(path)
    summary = _biome_summary(path, data)
    path.unlink()
    return MicroBiomeResult(status="deleted", biome=summary, state={})


@router.get("/matter-profiles")
def list_matter_profiles(limit: int = 100) -> dict[str, Any]:
    return {"profiles": _micro_profile_items(max(1, min(limit, 500)))}


def _cached_matter_analysis(
    *,
    source_sha256: str,
    samples,
    channels: int,
    sample_rate: int,
    frame_count: int,
    request: ControlAudioAnalysisRequest,
) -> tuple[dict[str, list[dict[str, float]]], list[ControlFeatureSummary]]:
    key = (
        source_sha256,
        request.window_ms,
        request.hop_ms,
        tuple(request.features),
    )
    with _MATTER_PROFILE_ANALYSIS_CACHE_LOCK:
        cached = _MATTER_PROFILE_ANALYSIS_CACHE.get(key)
        if cached is not None:
            _MATTER_PROFILE_ANALYSIS_CACHE.move_to_end(key)
            # Cached analysis is read-only within this module; JSON encoding
            # and descriptor extraction do not mutate the point arrays.
            return cached
    feature_points, summaries = _analyze_features(
        samples=samples,
        channels=channels,
        sample_rate=sample_rate,
        frame_count=frame_count,
        request=request,
        max_points=MAX_MICRO_POINTS_PER_FEATURE,
    )
    with _MATTER_PROFILE_ANALYSIS_CACHE_LOCK:
        _MATTER_PROFILE_ANALYSIS_CACHE[key] = (feature_points, summaries)
        cached_points = sum(
            len(points)
            for cached_features, _cached_summaries in _MATTER_PROFILE_ANALYSIS_CACHE.values()
            for points in cached_features.values()
        )
        while (
            len(_MATTER_PROFILE_ANALYSIS_CACHE) > MATTER_PROFILE_CACHE_LIMIT
            or cached_points > MATTER_PROFILE_CACHE_MAX_POINTS
        ):
            _old_key, (old_features, _old_summaries) = (
                _MATTER_PROFILE_ANALYSIS_CACHE.popitem(last=False)
            )
            cached_points -= sum(len(points) for points in old_features.values())
    return feature_points, summaries


@router.post("/matter-profile", response_model=MicroMatterProfileResult)
def create_matter_profile(request: MicroMatterRequest) -> MicroMatterProfileResult:
    source_path = _resolve_output_wav(request.input_audio_path)
    audio = _read_analysis_wav(source_path)
    samples, channels = audio.frames, audio.channels
    sample_rate, frame_count = audio.sample_rate, audio.frame_count
    duration = frame_count / float(sample_rate)
    analysis_request = ControlAudioAnalysisRequest(
        input_audio_path=request.input_audio_path,
        metadata_path=request.metadata_path,
        source_id=request.source_id,
        features=MICRO_FEATURES,
        window_ms=request.window_ms,
        hop_ms=request.hop_ms,
        smooth=0.08,
        normalize=True,
        output_name=request.output_name,
        lineage=request.lineage,
    )
    feature_points, summaries = _cached_matter_analysis(
        source_sha256=audio.source.sha256,
        samples=samples,
        channels=channels,
        sample_rate=sample_rate,
        frame_count=frame_count,
        request=analysis_request,
    )
    profile_id = f"micro_{uuid4().hex[:12]}"
    base = safe_stem(request.output_name, fallback=f"{Path(source_path).stem}_micro")
    micro_dir = storage.settings.output_root / "micro"
    profile_path = micro_dir / f"{base}_{profile_id}.json"
    descriptors = _micro_descriptors(summaries=summaries, duration=duration)
    descriptors["levels"] = cached((audio.source.sha256,"levels"),lambda: levels(samples))
    suggestions = _module_suggestions(descriptors)
    parent_paths = [request.metadata_path] if request.metadata_path else []
    artifact = {
        "app": PRODUCT_NAME,
        "product": PRODUCT_NAME,
        "legacy_app": LEGACY_ENGINE_NAME,
        "concept": SOUND_MATTER_CONCEPT,
        "sound_matter_scales": SOUND_MATTER_SCALES,
        "type": "micro_matter_profile",
        "id": profile_id,
        "created_at": utc_now_iso(),
        "module": request.module,
        "audio_io": {"source": audio.source.manifest()},
        "input_audio_path": storage.relative_path(source_path),
        "metadata_path": request.metadata_path,
        "source_id": request.source_id,
        "sample_rate": sample_rate,
        "duration": duration,
        "window_ms": request.window_ms,
        "hop_ms": request.hop_ms,
        "features": feature_points,
        "summaries": [summary.model_dump(mode="json") for summary in summaries],
        "descriptors": descriptors,
        "module_suggestions": suggestions,
        "lineage": {
            **request.lineage,
            "id": profile_id,
            "parents": request.lineage.get("parents", []),
            "parent_metadata_paths": parent_paths,
            "operation": "micro_matter_profile",
            "source_type": "micro",
            "operation_params": {
                "module": request.module,
                "input_audio_path": storage.relative_path(source_path),
                "window_ms": request.window_ms,
                "hop_ms": request.hop_ms,
            },
        },
    }
    storage.write_json_atomic(profile_path, artifact, touch_library=True)
    return MicroMatterProfileResult(
        id=profile_id,
        status="done",
        input_audio_path=storage.relative_path(source_path),
        profile_file=storage.relative_path(profile_path),
        metadata_file=storage.relative_path(profile_path),
        sample_rate=sample_rate,
        duration=duration,
        module=request.module,
        descriptors=descriptors,
        module_suggestions=suggestions,
    )
