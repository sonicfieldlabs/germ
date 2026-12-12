"""Local, frame-bounded time/pitch processing and linked-channel loop editing."""

import math
from fractions import Fraction

import numpy as np

from server.rate_conversion import check_size, resample


def _vocoder(frames, rate, count, *, fine=True, freeze=False):
    """Overlap-add with a shared phase correction per bin across all channels."""
    check_size(count, frames.shape[1])
    size = 2 ** round(math.log2(rate * (0.045 if fine else 0.022)))
    # Two overlapping windows for fast renders, four for fine and freeze.
    hop = size // (4 if fine else 2)
    window = np.sqrt(np.hanning(size + 1)[:-1])[:, None]
    advance = 2 * np.pi * hop / size * np.arange(size // 2 + 1)
    bins = np.arange(len(advance))
    result = np.zeros((count, frames.shape[1]))
    indices = np.arange(size) - size // 2

    def analyze(center):
        if freeze and len(frames) < size + hop:
            chunk = frames[(indices + center) % len(frames)]
        else:
            start = center - size // 2
            chunk = np.zeros((size, frames.shape[1]))
            left, right = max(0, start), min(len(frames), start + size)
            if right > left:
                chunk[left - start : right - start] = frames[left:right]
        return np.fft.rfft(chunk * window, axis=0)

    right = previous = last = None
    phase = None
    for pos in range(-size // 2, count + size // 2, hop):
        location = 0 if freeze else pos * len(frames) / count
        base = (len(frames) - hop) // 2 if freeze else math.floor(location / hop) * hop
        if base != last:
            left = right if last is not None and last + hop == base else analyze(base)
            right = analyze(base + hop)
            last = base
            mag = np.abs(left)
            next_mag = np.abs(right)
            ref = mag.argmax(axis=1)
            delta = np.angle(right[bins, ref] * left[bins, ref].conj())
            step = delta + 2 * np.pi * np.rint((advance - delta) / (2 * np.pi))
            angles = np.angle(left)
            # Identity phase locking around local peaks keeps neighboring
            # bins of a sustained partial from cancelling after stretching.
            owners = bins
            level = mag[bins, ref]
            peaks = np.flatnonzero((level[1:-1] >= level[:-2]) & (level[1:-1] > level[2:])) + 1
            if len(peaks):
                midpoints = (peaks[:-1] + peaks[1:]) // 2
                nearest = peaks[np.searchsorted(midpoints, bins)]
                owners = np.where(np.abs(nearest - bins) <= 3, nearest, bins)
            anchor = (owners, ref[owners], None)
            relative = angles - angles[anchor]
        fraction = 0 if freeze else (location - base) / hop
        magnitude = mag + fraction * (next_mag - mag)
        if phase is None or (
            not freeze and np.maximum(magnitude - previous, 0).sum() > 0.55 * magnitude.sum()
        ):
            phase = angles
        phase = phase[anchor] + relative
        chunk = np.fft.irfft(magnitude * np.exp(1j * phase), axis=0) * window * (2 * hop / size)
        start = pos - size // 2
        a, b = max(0, start), min(count, start + size)
        if b > a:
            result[a:b] += chunk[a - start : b - start]
        phase += step[:, None]
        previous = magnitude
    return result


def spectral_freeze(frames, rate, count):
    return _vocoder(frames, rate, count, freeze=True)


def time_pitch(frames, rate, count, semitones, quality):
    check_size(count, frames.shape[1])
    ratio = Fraction(2 ** (-semitones / 12)).limit_denominator(512)
    up, down = ratio.numerator, ratio.denominator
    length = (count * down + up - 1) // up
    stretched = (
        frames if length == len(frames) else _vocoder(frames, rate, length, fine=quality == "fine")
    )
    return resample(stretched, down, up, max_frames=count)


def repair_loop(frames, rate, crossfade, mode, strength):
    """Compare aligned contexts around both cuts, retaining channel polarity."""
    length = len(frames)
    start, stop = 0, length
    span = min(length // 6, round(0.25 * rate))
    details = {"loop_mode": mode}
    if mode != "seam" and span >= 8:
        width = min(span // 2, round(0.004 * rate))
        # A uniform grid can repeatedly sample the same phase of tonal audio.
        offsets = np.unique(
            width + np.rint((span - width) * np.linspace(0, 1, 48) ** 2).astype(int)
        )
        starts = np.r_[0, offsets]
        ends = length - starts
        # Extrapolate only at the original endpoints by using periodic context.
        index = np.arange(-width, width)
        head = frames[(starts[:, None] + index) % length]
        tail = frames[(ends[:, None] + index) % length]
        scale = max(float(np.max(np.abs(head))), float(np.max(np.abs(tail))), 1e-12)
        x = head.reshape(len(starts), -1) / scale
        y = tail.reshape(len(ends), -1) / scale
        norm = np.linalg.norm(x, axis=1)[:, None] * np.linalg.norm(y, axis=1)
        corr = np.einsum("ik,jk->ij", x, y) / np.maximum(norm, 1e-12)
        # Original endpoints have no independent matching context.
        corr[0, :] = corr[:, 0] = 0
        slope_in = frames[starts + 1] - frames[starts]
        slope_out = frames[ends - 1] - frames[ends - 2]
        jump = frames[starts, None] - frames[ends - 1]
        slope = (slope_in[:, None] + slope_out) / 2
        error = np.abs(jump - slope) + np.abs(slope_in[:, None] - slope_out)
        transient = np.abs(np.diff(head, axis=1)).max(axis=(1, 2))[:, None]
        transient = transient + np.abs(np.diff(tail, axis=1)).max(axis=(1, 2))
        cost = (error.max(axis=2) + 0.25 * transient) / scale - 0.25 * corr
        cost += (starts[:, None] + starts) / length * 0.2
        # A naturally continuous join is preferable to an unnecessary crop.
        if error[0, 0].max() < scale * 0.005 and transient[0, 0] < scale * 0.25:
            cost[0, 0] -= 0.25
        order = np.argsort(cost, axis=None)
        rank = round(strength * min(31, len(order) - 1)) if mode == "variation" else 0
        i, j = np.unravel_index(order[rank], cost.shape)
        start, stop = int(starts[i]), int(ends[j])
        details.update(correlation=float(corr[i, j]), score=float(cost[i, j]), rank=rank)

    output = frames[start:stop].copy()
    n = min(len(output) // 2, max(2, round(rate * crossfade)))
    if n:
        # Correct the endpoint mismatch locally without shortening the chosen loop.
        taper = (0.5 + 0.5 * np.cos(np.linspace(0, np.pi, n)))[:, None]
        correction = (output[-1] - output[0]) * 0.5 * taper
        output[:n] += correction
        output[-n:] -= correction[::-1]
    details.update(start_frame=start, end_frame=stop, blend_frames=n)
    return output, details
