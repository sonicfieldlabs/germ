from __future__ import annotations

import hashlib
import json
import math
import shutil
import subprocess
import tempfile
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np
from fastapi import APIRouter, HTTPException

from server.audio_effects import time_pitch
from server.audio_format import (
    BLOCK,
    MAX_BUFFER_BYTES,
    WaveInfo,
    peak_level,
    read_wav,
    reducing_depth,
    write_wav,
)
from server.rate_conversion import RESAMPLER, check_size, resample
from server.registry import settings, storage
from server.schemas import GenerationResult, TimeClock, TimeRenderRequest, TimeRenderSource

router = APIRouter()

TIME_RENDER_MODE = "time-render"
TIME_RENDER_PROVIDER = "local"
TIME_RENDER_MODEL = "time-renderer"
TARGET_PEAK = 32767.0 * 0.98 / 32768
MAX_TIME_RENDER_SECONDS = 380.0


@dataclass(frozen=True)
class WavPayload:
    samples: np.ndarray
    original: WaveInfo
    sample_rate: int
    channels: int
    frames: int
    source: TimeRenderSource
    path: Path


def time_clock_summary(clock: TimeClock) -> dict[str, Any]:
    total_beats = clock.total_beats()
    loop_seconds = clock.loop_seconds()
    return {
        "enabled": clock.enabled,
        "bpm": clock.bpm,
        "beats_per_bar": clock.beats_per_bar,
        "beat_unit": clock.beat_unit,
        "time_signature": f"{clock.beats_per_bar}/{clock.beat_unit}",
        "bars": clock.bars,
        "ppq": clock.ppq,
        "sample_rate": clock.sample_rate,
        "snap_division": clock.snap_division,
        "swing": clock.swing,
        "seconds_per_beat": clock.seconds_per_beat(),
        "total_beats": total_beats,
        "loop_seconds": loop_seconds,
        "loop_samples": clock.loop_samples(),
        "ticks_per_bar": clock.ticks_per_bar(),
        "total_ticks": clock.total_ticks(),
        "loop_start_tick": clock.loop_start_tick,
        "loop_end_tick": clock.resolved_loop_end_tick(),
    }


def _ensure_output_path(path: Path, label: str) -> None:
    try:
        path.relative_to(settings.output_root.resolve())
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"{label} must be inside the germ output directory",
        ) from exc


def _resolve_render_source(source: TimeRenderSource) -> Path:
    try:
        path = storage.resolve_existing_path(source.audio_path, label="time render source")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _ensure_output_path(path, "time render source")
    if path.suffix.lower() != ".wav":
        raise HTTPException(status_code=422, detail="time render source must be a WAV file")
    return path


def _read_wav_payload(
    source: TimeRenderSource, path: Path, clock: TimeClock, budget: int
) -> WavPayload:
    buffer = read_wav(
        path,
        max_bytes=settings.max_upload_bytes,
        max_channels=2,
        buffer_limit=min(budget, MAX_BUFFER_BYTES),
    )
    samples = resample(
        buffer.frames,
        buffer.sample_rate,
        clock.sample_rate,
        buffer_limit=min(budget, MAX_BUFFER_BYTES),
    )
    return WavPayload(
        samples, buffer.source, clock.sample_rate, buffer.channels, len(samples), source, path
    )


def _event_start_frame(tick: int, clock: TimeClock) -> int:
    # Piecewise-linear swing keeps the endpoints of each pair fixed.
    grid = clock.ppq * {"1/4":1,"1/8":.5,"1/16":.25,"1/32":.125,"triplet":1/3}[clock.snap_division]
    relative = tick - clock.loop_start_tick
    pair = relative % (2*grid)
    offset = min(pair,2*grid-pair)*clock.swing*.5
    seconds = ((relative + offset) / clock.ppq) * clock.seconds_per_beat()
    return int(round(seconds * clock.sample_rate))


def _gain_for_pan(gain: float, pan: float) -> tuple[float, float]:
    pan = max(-1.0, min(1.0, pan))
    left = gain * (1.0 - max(0.0, pan))
    right = gain * (1.0 + min(0.0, pan))
    return left, right


def _mix_event(
    *,
    output: np.ndarray,
    output_frames: int,
    payload: WavPayload,
    start_frame: int,
    gain: float,
    pan: float,
    reverse: bool,
    pitch_semitones: float,
    source_start_sec: float | None,
    source_end_sec: float | None,
    duration_frames: int | None,
    fade_in_ms: float,
    fade_out_ms: float,
) -> None:
    if start_frame >= output_frames:
        return
    left_gain, right_gain = _gain_for_pan(gain, pan)
    ratio = Fraction(2 ** (-pitch_semitones / 12.0)).limit_denominator(512)
    source_start = int(round((source_start_sec or 0.0) * payload.sample_rate))
    source_end = (
        int(round(source_end_sec * payload.sample_rate))
        if source_end_sec is not None
        else payload.frames
    )
    source_start = max(0, min(payload.frames, source_start))
    source_end = max(source_start, min(payload.frames, source_end))
    source_span = source_end - source_start
    if source_span <= 0:
        return
    available_output_frames = math.ceil(source_span * ratio)
    if duration_frames is not None:
        available_output_frames = min(available_output_frames, max(0, duration_frames))
    frames_to_mix = min(available_output_frames, output_frames - max(0, start_frame))
    if frames_to_mix <= 0:
        return
    fade_in_frames = min(
        frames_to_mix // 2, int(round((fade_in_ms / 1000.0) * payload.sample_rate))
    )
    fade_out_frames = min(
        frames_to_mix // 2, int(round((fade_out_ms / 1000.0) * payload.sample_rate))
    )

    samples = payload.samples[source_start:source_end]
    if reverse:
        samples = samples[::-1]
    if ratio != 1:
        samples = resample(samples, ratio.denominator, ratio.numerator, max_frames=frames_to_mix)
    for first in range(0, frames_to_mix, BLOCK):
        stop = min(first + BLOCK, frames_to_mix)
        chunk = samples[first:stop] * (left_gain, right_gain)
        if first < fade_in_frames or stop > frames_to_mix - fade_out_frames:
            index = np.arange(first, stop)[:, None]
            if fade_in_frames:
                chunk *= np.minimum(1, index / fade_in_frames)
            if fade_out_frames:
                chunk *= np.minimum(1, (frames_to_mix - index - 1) / fade_out_frames)
        output[start_frame + first : start_frame + stop] += chunk


def _duration_ticks_to_frames(duration_ticks: int | None, clock: TimeClock) -> int | None:
    if duration_ticks is None:
        return None
    seconds = (duration_ticks / clock.ppq) * clock.seconds_per_beat()
    return max(1, int(round(seconds * clock.sample_rate)))


def _rubberband_binary() -> str | None:
    return shutil.which("rubberband-r3") or shutil.which("rubberband")


def _rubberband_pitch_command(binary: str, source: Path, output: Path, pitch_semitones: float) -> list[str]:
    return [
        binary,
        "-p",
        f"{pitch_semitones:.8f}",
        "-t",
        "1",
        "-3",
        str(source),
        str(output),
    ]


def _pitch_shift_payload(
    *,
    payload: WavPayload,
    clock: TimeClock,
    pitch_semitones: float,
    binary: str,
    temp_dir: Path,
    budget: int,
) -> WavPayload:
    cache_key = f"{payload.source.id}:{payload.path}:{pitch_semitones:.8f}"
    output_path = temp_dir / f"pitch_{hashlib.sha256(cache_key.encode('utf-8')).hexdigest()}.wav"
    command = _rubberband_pitch_command(binary, payload.path, output_path, pitch_semitones)
    try:
        subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            timeout=settings.provider_timeout_seconds,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(status_code=504, detail="Rubber Band pitch processing timed out.") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or str(exc)).strip()
        raise HTTPException(status_code=422, detail=f"Rubber Band pitch processing failed: {detail}") from exc
    except OSError as exc:
        raise HTTPException(status_code=422, detail="Rubber Band pitch processing could not start") from exc
    return _read_wav_payload(
        payload.source,
        output_path,
        clock,
        budget,
    )


def _read_parent_id(source: TimeRenderSource) -> str:
    if not source.metadata_path:
        return source.id
    try:
        path = storage.resolve_existing_metadata_path(
            source.metadata_path,
            label="parent metadata",
        )
        data = json.loads(path.read_text(encoding="utf-8"))
    except (
        FileNotFoundError,
        PermissionError,
        UnicodeError,
        json.JSONDecodeError,
        OSError,
        RecursionError,
    ):
        return source.id
    if not isinstance(data, dict):
        return source.id
    lineage = data.get("lineage") if isinstance(data.get("lineage"), dict) else {}
    return str(data.get("sound_id") or lineage.get("id") or source.id)


def _parent_metadata_paths(sources: list[TimeRenderSource]) -> list[str]:
    paths: list[str] = []
    for source in sources:
        if not source.metadata_path:
            continue
        try:
            path = storage.resolve_existing_metadata_path(
                source.metadata_path,
                label="parent metadata",
            )
        except (FileNotFoundError, PermissionError):
            continue
        if path.suffix.lower() == ".json":
            paths.append(storage.relative_path(path))
    return paths


def _source_manifest(payloads: dict[str, WavPayload]) -> list[dict[str, Any]]:
    return [
        {
            "id": payload.source.id,
            "audio_path": storage.relative_path(payload.path),
            "metadata_path": payload.source.metadata_path,
            "label": payload.source.label,
            "gain": payload.source.gain,
            "pan": payload.source.pan,
            "frames": payload.frames,
            "sample_rate": payload.sample_rate,
            "channels": payload.channels,
            "sha256": payload.original.sha256,
            "original": payload.original.manifest(),
            "resampler": RESAMPLER if payload.original.sample_rate != payload.sample_rate else None,
            "channel_map": "duplicate_mono" if payload.channels == 1 else "preserve",
        }
        for payload in payloads.values()
    ]


@router.post("/time/render", response_model=GenerationResult)
def render_time(request: TimeRenderRequest) -> GenerationResult:
    if not request.events:
        raise HTTPException(status_code=422, detail="time render requires at least one event")
    # Schema pins clock.sample_rate to 44100 (Literal) to match the Stable Audio 3
    # SAME encoder/decoder; no runtime re-check needed.

    clock_summary = time_clock_summary(request.clock)
    if clock_summary["loop_seconds"] > MAX_TIME_RENDER_SECONDS:
        raise HTTPException(
            status_code=422,
            detail=f"time render loop length must be {MAX_TIME_RENDER_SECONDS:g} seconds or less",
        )
    output_frames = int(clock_summary["loop_samples"])
    if output_frames <= 0:
        raise HTTPException(status_code=422, detail="time render loop length must be positive")

    deadline = time.monotonic()+settings.provider_timeout_seconds
    budget = 512 * 1024**2 - output_frames*16
    decoded = {}
    payloads = {}
    for source in request.sources:
        if source.id in payloads:
            raise HTTPException(422,"Duplicate Time source id")
        path=_resolve_render_source(source)
        if path not in decoded:
            decoded[path]=_read_wav_payload(source,path,request.clock,budget)
            budget-=decoded[path].samples.nbytes
        payloads[source.id]=replace(decoded[path],source=source)
    missing_ids = sorted({event.source_id for event in request.events} - set(payloads))
    if missing_ids:
        raise HTTPException(
            status_code=422,
            detail=f"time render event references missing source: {', '.join(missing_ids)}",
        )

    mix = np.zeros((output_frames, 2), dtype=np.float64)
    pitch_binary = _rubberband_binary()
    pitch_engine = "none"
    pitch_event_count = sum(1 for event in request.events if abs(event.pitch_semitones) > 1e-6)
    pitch_payload_cache = OrderedDict()
    hits = misses = 0
    with tempfile.TemporaryDirectory(prefix="germ_time_pitch_") as temp_root:
        temp_dir = Path(temp_root)
        for event in request.events:
            if time.monotonic()>deadline:
                raise HTTPException(504,"Time render exceeded the processing budget")
            payload = payloads[event.source_id]
            event_pitch = event.pitch_semitones
            if abs(event_pitch) > 1e-6:
                if pitch_binary or request.pitch_fallback == "builtin":
                    pitch_engine = "rubberband" if pitch_binary else "builtin"
                    cache_key = (payload.original.sha256, event_pitch)
                    if cache_key in pitch_payload_cache:
                        hits+=1
                        pitch_payload_cache.move_to_end(cache_key)
                    else:
                        misses+=1
                        while pitch_payload_cache and (len(pitch_payload_cache)>=8 or budget<payload.samples.nbytes):
                            budget+=pitch_payload_cache.popitem(last=False)[1].samples.nbytes
                        if pitch_binary:
                            pitch_payload_cache[cache_key] = _pitch_shift_payload(
                                payload=payload,
                                clock=request.clock,
                                pitch_semitones=event_pitch,
                                binary=pitch_binary,
                                temp_dir=temp_dir,
                                budget=budget,
                            )
                        else:
                            check_size(payload.frames, payload.channels, budget)
                            shifted = time_pitch(
                                payload.samples, payload.sample_rate, payload.frames, event_pitch, "fine"
                            )
                            pitch_payload_cache[cache_key] = replace(payload, samples=shifted)
                        budget -= pitch_payload_cache[cache_key].samples.nbytes
                    payload = replace(pitch_payload_cache[cache_key],source=payload.source)
                    event_pitch = 0.0
                elif pitch_engine == "none":
                    pitch_engine = "resample_fallback"
            start_frame = max(0, min(_event_start_frame(event.tick, request.clock), output_frames))
            event_gain = event.velocity * event.gain * payload.source.gain
            event_pan = max(-1.0, min(1.0, payload.source.pan + event.pan))
            _mix_event(
                output=mix,
                output_frames=output_frames,
                payload=payload,
                start_frame=start_frame,
                gain=event_gain,
                pan=event_pan,
                reverse=event.reverse,
                pitch_semitones=event_pitch,
                source_start_sec=event.source_start_sec,
                source_end_sec=event.source_end_sec,
                duration_frames=_duration_ticks_to_frames(event.duration_ticks, request.clock),
                fade_in_ms=event.fade_in_ms,
                fade_out_ms=event.fade_out_ms,
            )

    parents = [_read_parent_id(source) for source in request.sources]
    parent_metadata_paths = _parent_metadata_paths(request.sources)
    source_manifest = _source_manifest(payloads)
    events_manifest = [event.model_dump() for event in request.events]
    lineage = {
        **request.lineage,
        "parents": parents,
        "parent_metadata_paths": parent_metadata_paths,
        "operation": "time_render",
        "source_type": "time_render",
        "operation_params": {
            "module_type": request.module_type,
            "module_id": request.module_id,
            "event_count": len(request.events),
            "source_count": len(request.sources),
            "clock": clock_summary,
            "modulators": request.modulators,
            "control_routes": request.control_routes,
            "control_snapshots": request.control_snapshots,
            "control_sources": request.control_sources,
            "pitch_engine": pitch_engine,
            "pitch_event_count": pitch_event_count,
            "pitch_cache": {"hits": hits,"misses": misses,"limit":8},
            **(
                request.lineage.get("operation_params", {})
                if isinstance(request.lineage.get("operation_params"), dict)
                else {}
            ),
        },
    }
    source_metadata = {
        "type": "time_render",
        "module_type": request.module_type,
        "module_id": request.module_id,
        "parent_ids": parents,
    }
    prompt = request.prompt or f"{request.module_type} harvest"
    request_for_metadata = request.model_copy(
        update={
            "duration": clock_summary["loop_seconds"],
            "prompt": prompt,
            "source": source_metadata,
            "lineage": lineage,
        }
    )
    # The full events/sources lists can be huge for long sequences and we
    # already persist them in the metadata JSON; keep the in-memory job record
    # slim so /jobs/{id} and the WS event stream stay cheap.
    job_record = request_for_metadata.model_dump(exclude={"job_id", "events", "sources"})
    job_record.update(
        {
            "provider": TIME_RENDER_PROVIDER,
            "model": TIME_RENDER_MODEL,
            "event_count": len(request.events),
            "source_count": len(request.sources),
        }
    )
    job_id = storage.new_job(TIME_RENDER_MODE, job_record)
    request_for_metadata = request_for_metadata.model_copy(update={"job_id": job_id})
    audio_path, metadata_path = storage.reserve_paths(
        request=request_for_metadata,
        mode=TIME_RENDER_MODE,
        job_id=job_id,
    )[0]

    time_render_metadata = {
        "clock": clock_summary,
        "module_type": request.module_type,
        "module_id": request.module_id,
        "output_format": "wav",
        "output_channels": 2,
        "output_sample_rate": request.clock.sample_rate,
        "events": events_manifest,
        "sources": source_manifest,
        "normalized": request.normalize,
        "modulators": request.modulators,
        "control_routes": request.control_routes,
        "control_snapshots": request.control_snapshots,
        "control_sources": request.control_sources,
        "pitch_engine": pitch_engine,
        "pitch_event_count": pitch_event_count,
    }
    try:
        audio_path.parent.mkdir(parents=True, exist_ok=True)
        peak = peak_level(mix)
        gain = TARGET_PEAK / peak if request.normalize and peak else 1.0
        output = write_wav(
            audio_path, mix, request.clock.sample_rate, request.output_subtype, gain=gain,
            dither=any(reducing_depth(item.original.subtype, request.output_subtype)
                       for item in payloads.values()),
        )
        time_render_metadata["output"] = output
        if pitch_engine in {"builtin", "resample_fallback"}:
            time_render_metadata["pitch_resampler"] = RESAMPLER

        storage.write_metadata(
            metadata_path=metadata_path,
            request=request_for_metadata,
            mode=TIME_RENDER_MODE,
            provider=TIME_RENDER_PROVIDER,
            model=TIME_RENDER_MODEL,
            seed=request.seed,
            output_audio_path=audio_path,
            sample_rate=request.clock.sample_rate,
            status="done",
            extra={
                "germinator_mode": "harvest",
                "source_type": "time_render",
                "source": source_metadata,
                "time_render": time_render_metadata,
                "audio_io": {"operation": "time_render", "sources": source_manifest, "output": output},
                "parents": parents,
            },
        )
    except Exception as exc:
        storage.discard_uncommitted([(audio_path, metadata_path)])
        storage.record_result(
            GenerationResult(
                job_id=job_id,
                status="error",
                error=str(exc),
                provider=TIME_RENDER_PROVIDER,
                model=TIME_RENDER_MODEL,
                mode=TIME_RENDER_MODE,
            )
        )
        raise
    result = GenerationResult(
        job_id=job_id,
        status="done",
        audio_files=[storage.relative_path(audio_path)],
        metadata_files=[storage.relative_path(metadata_path)],
        seed=request.seed,
        duration=clock_summary["loop_seconds"],
        sample_rate=request.clock.sample_rate,
        provider=TIME_RENDER_PROVIDER,
        model=TIME_RENDER_MODEL,
        mode=TIME_RENDER_MODE,
    )
    storage.record_result(result)
    return result
