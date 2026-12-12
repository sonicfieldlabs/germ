"""Channel-preserving measurements. Cache small summaries by source content only."""

from collections import OrderedDict
from copy import deepcopy
from functools import lru_cache
from threading import Lock

import numpy as np

_cache = OrderedDict()
_lock = Lock()


def cached(key, compute):
    if not key[0]:
        return compute()
    with _lock:
        if key in _cache:
            _cache.move_to_end(key)
            return deepcopy(_cache[key])
    result = compute()
    with _lock:
        _cache[key] = deepcopy(result)
        if len(_cache) > 128:
            _cache.popitem(last=False)
    return result


def levels(samples):
    power = np.einsum("ij,ij->j", samples, samples, dtype=np.float64) / len(samples)
    peaks = np.maximum(np.abs(samples.min(axis=0)), np.abs(samples.max(axis=0)))
    energy = float(power.mean())
    result = dict(
        rms=energy**0.5,
        peak=float(peaks.max()),
        channelRms=np.sqrt(power).tolist(),
        channelPeak=peaks.tolist(),
        dcOffset=float(samples.mean(dtype=np.float64)),
        rmsDbfs=10 * float(np.log10(energy)) if energy else None,
    )
    if len(power) == 2:
        cross = float(np.einsum("i,i->", samples[:, 0], samples[:, 1], dtype=np.float64)) / len(
            samples
        )
        mid, side = max(0, (energy + cross) / 2), max(0, (energy - cross) / 2)
        denom = float(np.sqrt(power.prod()))
        ratio = min(1, mid / energy) if energy else 1.0
        result.update(
            midRms=mid**0.5,
            sideRms=side**0.5,
            monoPowerRatio=ratio,
            correlation=float(np.clip(cross / denom, -1, 1)) if denom else None,
            monoLossDb=-10 * float(np.log10(ratio)) if ratio else None,
            mono_safe=ratio >= 0.25,
        )
    else:
        result["mono_safe"] = True
    return result


@lru_cache(maxsize=16)
def grid(n, rate):
    return np.hanning(n), np.fft.rfftfreq(n, 1 / rate)


def spectrum(x, n, rate):
    window, hz = grid(n, rate)
    # Taper the real excerpt before zero padding to avoid a discontinuity.
    if len(x) != n:
        window = np.hanning(len(x))
    data = np.asarray(x).reshape(len(x), -1)
    z = np.fft.rfft(data * window[: len(x), None], n=n, axis=0)
    return hz, np.sqrt(np.mean(np.abs(z) ** 2, axis=1))


def pitch(x, rate):
    """Normalized autocorrelation, first strong local maximum and sub-sample lag."""
    if len(x) < 8:
        return 0.0, 0.0
    y = x[:, np.argmax(np.einsum("ij,ij->j", x, x))]
    y = y - y.mean()
    size = 1 << (2 * len(y) - 1).bit_length()
    corr = np.fft.irfft(np.abs(np.fft.rfft(y, size)) ** 2, size)[: min(len(y) // 2, rate // 30 + 2)]
    if corr[0] < 1e-12:
        return 0.0, 0.0
    energy = np.r_[0.0, np.cumsum(y * y, dtype=np.float64)]
    i = np.arange(len(corr))
    corr *= 2 / np.maximum(1e-16, energy[-1] - energy[i] + energy[len(y) - i])
    peaks = np.flatnonzero((corr[1:-1] > corr[:-2]) & (corr[1:-1] >= corr[2:])) + 1
    peaks = peaks[peaks >= max(2, rate // 4000)]
    if not peaks.size:
        return 0.0, 0.0
    confidence = min(1.0, float(corr[peaks].max()))
    if confidence < 0.65:
        return 0.0, max(0.0, confidence)
    lag = peaks[corr[peaks] >= 0.96 * confidence][0]
    a, b, c = corr[lag - 1 : lag + 2]
    return float(rate / (lag + 0.5 * (a - c) / (a - 2 * b + c))), min(1.0, float(b))


def tonal_features(x, rate):
    hz, mag = spectrum(x, 1 << (max(16, len(x)) - 1).bit_length(), rate)
    total = float(mag.sum())
    centroid = float(hz @ mag) / total if total else 0.0
    valid = (hz >= 40) & (hz <= 5000)
    classes = np.rint(69 + 12 * np.log2(hz[valid] / 440)).astype(int) % 12
    bins = np.bincount(classes, weights=mag[valid] ** 2, minlength=12)
    return centroid, (bins / max(float(bins.sum()), 1e-16)).tolist()


def excerpt(path):
    """Shared bounded candidate evidence. Always label the actual sample coverage."""
    import soundfile as sf

    stat = path.stat()
    key = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, "excerpt")

    def compute():
        with sf.SoundFile(path) as wav:
            if not 1 <= wav.channels <= 8 or not 8000 <= wav.samplerate <= 384000 or not wav.frames:
                return {}
            n = min(4096, wav.frames)
            starts = np.linspace(0, wav.frames - n, min(16, max(1, wav.frames // n)), dtype=int)
            samples = []
            for i in starts:
                wav.seek(int(i))
                samples.append(wav.read(n, always_2d=True))
            data = np.concatenate(samples)
            if len(data) != len(starts) * n or not np.isfinite(data).all():
                return {}
            centers = [tonal_features(block, wav.samplerate)[0] for block in samples]
            return dict(
                evidence="measured",
                windowFrames=n,
                windows=len(starts),
                sourceFrames=wav.frames,
                sampleRate=wav.samplerate,
                channels=wav.channels,
                centroidHz=float(np.mean(centers)),
                **levels(data),
            )

    return cached(key, compute)
