"""Bounded, delay-compensated rate conversion shared with the isolated instruments worker."""

from __future__ import annotations

import math
from functools import lru_cache

import numpy as np

BLOCK = 32768
MAX_BUFFER_BYTES = 384 * 1024**2
RESAMPLER = "polyphase-kaiser10-72-cutoff95-v1"


class AudioError(ValueError):
    status_code = 422


class AudioTooLarge(AudioError):
    status_code = 413


def check_size(frames: int, channels: int, limit: int = MAX_BUFFER_BYTES) -> None:
    if frames * channels * 8 > limit:
        raise AudioTooLarge("Decoded WAV exceeds the audio buffer limit")


@lru_cache(maxsize=8)
def _phases(up: int, down: int) -> tuple[int, tuple[np.ndarray, ...]]:
    # Windowed sinc at the intermediate rate. Leave a transition band below
    # the lower Nyquist limit. Each phase contains only taps on the input grid.
    factor = max(up, down)
    center = 72 * factor
    taps = np.sinc(np.arange(-center, center + 1) * (0.95 / factor))
    taps *= np.kaiser(len(taps), 10)
    taps *= up / taps.sum()
    return center, tuple(taps[phase::up][::-1].copy() for phase in range(up))


def resample(
    frames: np.ndarray,
    source_rate: int,
    target_rate: int,
    *,
    max_frames: int | None = None,
    buffer_limit: int = MAX_BUFFER_BYTES,
) -> np.ndarray:
    """Zero-extended, delay-compensated polyphase FIR on a global frame clock."""
    if min(source_rate, target_rate) <= 0 or not np.issubdtype(frames.dtype, np.floating):
        raise AudioError("Rate conversion requires positive rates and floating-point audio")
    if source_rate == target_rate:
        return frames[:max_frames]
    common = math.gcd(source_rate, target_rate)
    up, down = target_rate // common, source_rate // common
    if max(up, down) > 8192 or max(up, down) > 64 * min(up, down):
        raise AudioError("Unsupported sample rate ratio for band-limited conversion")
    count = (len(frames) * up + down - 1) // down
    if max_frames is not None:
        count = min(count, max_frames)
    check_size(count, frames.shape[1], buffer_limit)
    output = np.empty((count, frames.shape[1]), dtype=frames.dtype)
    center, phases = _phases(up, down)
    margin = math.ceil(center / up)
    step = min(BLOCK, 2 * BLOCK * up // down)
    for first in range(0, count, step):
        stop = min(count, first + step)
        start = first * down // up - margin
        end = (stop - 1) * down // up + 1 + margin
        block = frames[max(0, start) : end]
        if start < 0 or end > len(frames):
            block = np.pad(block, ((max(0, -start), max(0, end - len(frames))), (0, 0)))
        # Contiguous channel planes and strided views avoid a taps-by-frames copy.
        block = np.asfortranarray(block, dtype=np.float64)
        windows = {}
        for i in range(first, min(first + up, stop)):
            # Advancing up outputs advances down inputs with the same phase.
            last, phase = divmod(center + i * down, up)
            weights = phases[phase]
            n = len(weights)
            if n not in windows:
                windows[n] = np.lib.stride_tricks.sliding_window_view(block, n, axis=0)
            dest = output[i:stop:up]
            pos = last - n + 1 - start
            samples = windows[n][pos : pos + down * len(dest) : down]
            np.einsum("nct,t->nc", samples, weights, out=dest, casting="same_kind")
    return output


def filtered_convert(samples, input_rate, output_rate):
    values = np.asarray(samples, dtype=np.float64)
    if values.ndim not in (1,2) or (values.ndim==2 and values.shape[1] not in (1,2)) or not 1 <= len(values) <= 5760000 or not np.isfinite(values).all():
        raise ValueError("Rate conversion requires a bounded finite mono or stereo excerpt")
    if input_rate <= 0 or output_rate <= 0 or input_rate > 192000 or output_rate > 192000:
        raise ValueError("Rate conversion clock outside bounds")
    count = int(len(values) * output_rate / input_rate)
    if not 1 <= count <= 5760000:
        raise ValueError("Converted frame count outside bounds")
    # Preserve the sample adapter's excerpt taper and conservative transition band.
    ramp = min(len(values) // 2, max(1, int(input_rate * 0.01)))
    values = values.copy()
    edge = 0.5 - 0.5 * np.cos(np.linspace(0, np.pi, ramp))
    if ramp:
        if values.ndim==2:
            edge=edge[:,None]
        values[:ramp] *= edge
        values[-ramp:] *= edge[::-1]
    limit = min(input_rate, output_rate) / 2
    result = resample(values.reshape(len(values),-1),input_rate,output_rate,max_frames=count).reshape((-1,*values.shape[1:])).copy()
    peak = float(np.max(abs(result)))
    normalization = max(1, peak)
    result /= normalization
    return result, dict(
        contract="germ/filtered-rate-conversion/v2",
        input_rate_hz=input_rate,
        output_rate_hz=output_rate,
        input_frames=len(values),
        output_frames=count,
        method=RESAMPLER,
        transition_band_hz=[0.9 * limit, limit],
        boundary="10 ms raised-cosine edges, shortened for short excerpts",
        peak_normalization=normalization,
        numpy_version=np.__version__,
        losses="Frequencies at/above output Nyquist removed; transitions and edge samples changed. No physical or perceptual preservation claim.",
    )
