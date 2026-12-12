from __future__ import annotations

import math
from server.measurements import cached, levels, spectrum
from itertools import pairwise
from statistics import median
from typing import Any

import numpy as np

MIN_MORPHOLOGY_DURATION_SECONDS = 0.05
SILENCE_RMS_THRESHOLD = 1e-7
MAX_AMPLITUDE_SAMPLES = 250_000


def _percentiles(values: list[float], *fractions: float) -> tuple[float, ...]:
    if not values:
        return tuple(0.0 for _ in fractions)
    ordered = sorted(values)
    return tuple(
        ordered[max(0, min(len(ordered) - 1, round((len(ordered) - 1) * fraction)))]
        for fraction in fractions
    )


def _spectral_frame(
    samples: np.ndarray,
    *,
    frame_count: int,
    sample_rate: int,
    start: int,
    fft_size: int,
) -> dict[str, Any] | None:
    hz, magnitudes = spectrum(samples[start:start+fft_size],fft_size,sample_rate)
    total = float(magnitudes.sum())
    if total <= 1e-12:
        return None
    normalized = magnitudes / total
    centroid = float(hz @ normalized)
    bandwidth = float(np.sqrt((hz-centroid)**2 @ normalized))
    rolloff = float(hz[np.searchsorted(normalized.cumsum(), .85)])
    flatness = float(np.exp(np.log(magnitudes+1e-12).mean()) / max(magnitudes.mean(),1e-12))
    bands = {
        "subBass": (20.0, 80.0),
        "bass": (80.0, 250.0),
        "lowMid": (250.0, 1_000.0),
        "highMid": (1_000.0, 5_000.0),
        "high": (5_000.0, sample_rate / 2.0),
    }
    band_ratios = {
        name: float(normalized[(hz>=lower)&(hz<upper)].sum())
        for name, (lower, upper) in bands.items()
    }
    return {
        "centroidHz": centroid,
        "bandwidthHz": bandwidth,
        "rolloff85Hz": rolloff,
        "flatness": flatness,
        "normalizedMagnitudes": normalized,
        "bandRatios": band_ratios,
    }


def _spectral_analysis(
    samples: np.ndarray,
    *,
    frame_count: int,
    sample_rate: int,
    fft_size: int,
    max_frames: int,
) -> dict[str, Any]:
    available_starts = max(1, frame_count - fft_size + 1)
    frame_total = min(max_frames, available_starts)
    if frame_total <= 1:
        starts = [0]
    else:
        starts = [
            round(index * (available_starts - 1) / (frame_total - 1))
            for index in range(frame_total)
        ]
    scalar_names = ("centroidHz", "bandwidthHz", "rolloff85Hz", "flatness")
    scalar_totals = {name: 0.0 for name in scalar_names}
    band_totals: dict[str, float] = {}
    previous_magnitudes: np.ndarray | None = None
    flux_total = 0.0
    flux_count = 0
    valid_frames = 0
    for start in starts:
        frame = _spectral_frame(
            samples,
            frame_count=frame_count,
            sample_rate=sample_rate,
            start=start,
            fft_size=fft_size,
        )
        if frame is None:
            continue
        magnitudes = frame["normalizedMagnitudes"]
        if previous_magnitudes is not None:
            flux_total += float(np.maximum(0, magnitudes-previous_magnitudes).sum())
            flux_count += 1
        previous_magnitudes = magnitudes
        for name in scalar_names:
            scalar_totals[name] += frame[name]
        for name, value in frame["bandRatios"].items():
            band_totals[name] = band_totals.get(name, 0.0) + value
        valid_frames += 1
    if not valid_frames:
        return {"state": "unavailable", "reason": "No non-silent spectral frame was available."}
    return {
        "state": "measured",
        "fftSize": fft_size,
        "frameCount": valid_frames,
        "centroidHz": scalar_totals["centroidHz"] / valid_frames,
        "bandwidthHz": scalar_totals["bandwidthHz"] / valid_frames,
        "rolloff85Hz": scalar_totals["rolloff85Hz"] / valid_frames,
        "flatness": scalar_totals["flatness"] / valid_frames,
        "flux": flux_total / flux_count if flux_count else 0.0,
        "bandRatios": {
            name: value / valid_frames
            for name, value in band_totals.items()
        },
    }


def _temporal_analysis(values: list[float], duration: float, sample_stride: int, sample_rate: int) -> dict[str, Any]:
    if not values:
        return {"state": "unavailable", "reason": "No samples were available."}
    envelope_bins = min(256, max(8, len(values) // 32))
    bin_size = max(1, math.ceil(len(values) / envelope_bins))
    envelope = []
    for start in range(0, len(values), bin_size):
        chunk = values[start : start + bin_size]
        envelope.append(math.sqrt(sum(value * value for value in chunk) / len(chunk)))
    positive_flux = [max(0.0, right - left) for left, right in pairwise(envelope)]
    threshold = median(positive_flux) * 2.5 if positive_flux else 0.0
    onsets = [
        index
        for index, value in enumerate(positive_flux)
        if value > threshold and value > 1e-5
    ]
    peak = max(envelope, default=0.0)
    attack_seconds: float | None = None
    if peak > SILENCE_RMS_THRESHOLD:
        ten = next((index for index, value in enumerate(envelope) if value >= peak * 0.1), None)
        ninety = next((index for index, value in enumerate(envelope) if value >= peak * 0.9), None)
        if ten is not None and ninety is not None and ninety >= ten:
            attack_seconds = ((ninety - ten) / max(1, len(envelope) - 1)) * duration
    effective_rate = sample_rate / sample_stride
    zero_crossings = sum(
        1 for left, right in pairwise(values) if (left <= 0 < right) or (left >= 0 > right)
    )
    return {
        "state": "measured",
        "onsetCount": len(onsets),
        "onsetDensityHz": len(onsets) / max(duration, 1e-9),
        "attackSeconds": attack_seconds,
        "zeroCrossingRate": zero_crossings / max(1.0, len(values) / effective_rate),
        "envelopePoints": [round(value, 8) for value in envelope],
    }


def _loopability(
    samples: np.ndarray,
    *,
    frame_count: int,
    sample_rate: int,
    rms: float,
) -> dict[str, Any]:
    compare_frames = min(frame_count // 2, max(64, round(sample_rate * 0.02)))
    if compare_frames < 16 or rms <= SILENCE_RMS_THRESHOLD:
        return {"state": "unavailable", "reason": "A non-silent boundary window is required."}
    seam = float(np.mean(np.abs(samples[:compare_frames] - samples[-compare_frames:])))
    score = max(0.0, min(1.0, 1.0 - (seam / max(2.0 * rms, 1e-9))))
    return {
        "state": "inferred",
        "score": score,
        "seamMeanAbsoluteError": seam,
        "windowSeconds": compare_frames / sample_rate,
        "uncertainty": "Boundary similarity is not a perceptual guarantee of a seamless loop.",
    }


def analyze_sound_matter(
    *,
    samples: np.ndarray,
    channels: int,
    sample_rate: int,
    frame_count: int,
    fft_size: int,
    max_frames: int,
    digest: str = "",
) -> dict[str, Any]:
    duration = frame_count / sample_rate
    sample_stride = max(1, math.ceil(frame_count / MAX_AMPLITUDE_SAMPLES))
    sampled = samples[::sample_stride]
    stats = cached((digest,"levels"),lambda: levels(samples))
    channel = int(np.argmax(stats["channelRms"]))
    signal = samples[:, channel]
    values = signal[::sample_stride].tolist()
    absolute = np.abs(sampled).ravel().tolist()
    rms,peak=stats["rms"],stats["peak"]
    p10, p95 = _percentiles(absolute, 0.10, 0.95)
    dynamic_range_db = 20.0 * math.log10(max(p95, 1e-9) / max(p10, 1e-9))
    amplitude = {
        "state": "measured",
        "sampleStride": sample_stride,
        "rms": rms,
        "peak": peak,
        "crestFactor": peak / max(rms, 1e-12),
        **{k:stats[k] for k in ("channelPeak","channelRms","rmsDbfs","dcOffset")},
        "dynamicRangeDb": dynamic_range_db,
    }
    temporal = _temporal_analysis(values, duration, sample_stride, sample_rate)
    warnings: list[str] = []
    if sample_stride > 1:
        warnings.append(
            f"Percentiles and temporal summaries use a bounded 1:{sample_stride} sample stride."
        )

    if duration < MIN_MORPHOLOGY_DURATION_SECONDS:
        spectral: dict[str, Any] = {
            "state": "unavailable",
            "reason": "Material shorter than 50 ms is not assigned stable spectral morphology.",
        }
        morphology: dict[str, Any] = {
            "state": "unavailable",
            "reason": "At least 50 ms is required for this bounded morphological inference.",
        }
        warnings.append("Short material remains available for amplitude inspection only.")
    elif rms <= SILENCE_RMS_THRESHOLD:
        spectral = {
            "state": "unavailable",
            "reason": "Spectral descriptors are not asserted for digital silence.",
        }
        morphology = {
            "state": "unavailable",
            "reason": "Silence is not assigned fabricated material morphology.",
        }
        warnings.append("The source is effectively silent at the configured threshold.")
    else:
        spectral = _spectral_analysis(
            samples,
            frame_count=frame_count,
            sample_rate=sample_rate,
            fft_size=fft_size,
            max_frames=max_frames,
        )
        if spectral.get("state") == "measured":
            brightness = spectral["centroidHz"] / max(1.0, sample_rate / 2.0)
            density_value = min(
                1.0,
                (temporal.get("onsetDensityHz", 0.0) / 20.0) * 0.55
                + spectral.get("flux", 0.0) * 0.45,
            )
            morphology = {
                "state": "inferred",
                "basis": ["spectral centroid", "spectral flux", "onset density"],
                "brightness": "dark" if brightness < 0.12 else "bright" if brightness > 0.32 else "mid",
                "density": "sparse" if density_value < 0.25 else "dense" if density_value > 0.62 else "balanced",
                "granularity": "particulate" if spectral.get("flux", 0.0) > 0.22 else "continuous",
                "spectralStability": "evolving" if spectral.get("flux", 0.0) > 0.18 else "stable",
                "confidence": "medium",
                "uncertainty": (
                    "These morphology labels are bounded computational inferences, not heard claims."
                ),
            }
        else:
            morphology = {
                "state": "unavailable",
                "reason": "Morphology requires available spectral measurements.",
            }

    stereo_width: dict[str, Any]
    if channels == 2:
        stereo_width = {"state":"measured", **stats,
                        "sideToMidRatio":stats["sideRms"]/max(stats["midRms"],1e-12)}
    else:
        stereo_width = {"state": "not_applicable", "reason": "The source is mono."}

    return {
        "analysisState": "partial" if warnings else "complete",
        "durationSeconds": duration,
        "sampleRateHz": sample_rate,
        "channels": channels,
        "amplitude": amplitude,
        "analysisChannel": {"index": channel, "selection": "highest energy",
                            "appliesTo": ["temporal"]},
        "temporal": temporal,
        "spectral": spectral,
        "spatial": stereo_width,
        "loopability": _loopability(
            samples,
            frame_count=frame_count,
            sample_rate=sample_rate,
            rms=rms,
        ),
        "morphology": morphology,
        "warnings": warnings,
        "epistemicLegend": {
            "measured": "Computed from the supplied PCM frames within declared bounds.",
            "inferred": "A reversible interpretation derived from measured descriptors.",
            "unavailable": "No value was invented when the method lacked adequate material.",
        },
    }
