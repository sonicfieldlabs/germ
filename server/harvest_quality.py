"""Digital consistency of a processing group, measured before atomic publication."""

from contextlib import ExitStack
import math

import numpy as np
import soundfile as sf

from server.rate_conversion import resample, RESAMPLER


def ratio_db(energy, reference):
    return 10 * math.log10(energy / reference) if reference > 0 and energy > 0 else None


def alignment(x, y, rate):
    """Cross-correlate channels together. Positive lag means the output is later."""
    n = len(x)
    denom = np.linalg.norm(x) * np.linalg.norm(y)
    if n < 32 or denom < 1e-12:
        return dict(lag_frames=None, similarity=None, ambiguous=True)
    size = 1 << (2 * n - 1).bit_length()
    xy = (np.fft.rfft(y, size, axis=0) * np.fft.rfft(x, size, axis=0).conj()).sum(axis=1)
    correlation = np.fft.irfft(xy, size) / denom
    limit = min(n // 4, round(0.05 * rate))
    lags = np.arange(-limit, limit + 1)
    k = int(lags[np.argmax(np.abs(correlation[lags]))])
    strength = float(correlation[k])
    others = lags[np.abs(lags - k) > max(1, rate // 1000)]
    ambiguous = abs(strength) < 0.25 or (
        len(others) > 0 and np.max(abs(correlation[others])) > 0.98 * abs(strength)
    )
    return dict(
        lag_frames=k,
        lag_ms=1000 * k / rate,
        similarity=strength,
        ambiguous=bool(ambiguous),
        search_frames=limit,
    )


def assess(tmp, labels, operation, checkpoint):
    """Scan outputs in lockstep. Only an optional rate conversion spans the source."""
    with ExitStack() as stack:
        files = [stack.enter_context(sf.SoundFile(tmp / (label + ".wav"))) for label in labels]
        source = stack.enter_context(sf.SoundFile(tmp / "input.wav"))
        first = files[0]
        rate, channels, frames = first.samplerate, first.channels, first.frames
        for f in files:
            if (
                f.format not in {"WAV", "WAVEX"}
                or f.channels > 2
                or not 8000 <= f.samplerate <= 192000
                or f.frames <= 0
                or abs(f.frames / rate - source.frames / source.samplerate) > 0.02
                or (f.samplerate, f.channels, f.frames) != (rate, channels, frames)
            ):
                raise ValueError("Unaligned or mismatched output group")
        checkpoint()
        reference = None
        if source.samplerate != rate:
            reference = resample(
                source.read(dtype="float32", always_2d=True), source.samplerate, rate
            )
        size = len(labels)
        peaks = np.zeros((size, channels))
        saturated = np.zeros(size, dtype=np.int64)
        energy = np.zeros((size, channels))
        gram = np.zeros((size, size))
        ref_energy = error_energy = 0.0
        compared = 0
        strongest = -1.0
        window = None
        for offset in range(0, frames, 65536):
            checkpoint()
            count = min(65536, frames - offset)
            rows = np.array([f.read(count, always_2d=True) for f in files])
            if rows.shape != (size, count, channels) or not np.isfinite(rows).all():
                raise ValueError("Short or nonfinite audio output")
            absolute = np.abs(rows)
            peaks = np.maximum(peaks, absolute.max(axis=1))
            energy += np.einsum("ijk,ijk->ik", rows, rows)
            saturated += np.count_nonzero(absolute >= 1 - 1 / 32768, axis=(1, 2))
            flat = rows.reshape(size, -1)
            gram += flat @ flat.T
            x = (
                reference[offset : offset + count].astype("float64")
                if reference is not None
                else source.read(count, always_2d=True)
            )
            n = len(x)
            if not n:
                continue
            if channels == 1 and source.channels == 2:
                x = x.mean(axis=1, keepdims=True)
            elif channels == 2 and source.channels == 1:
                x = np.broadcast_to(x, (n, 2))
            y = rows[:, :n].sum(axis=0)
            power = float(np.sum(x * x))
            ref_energy += power
            error_energy += float(np.sum((x - y) ** 2))
            compared += n
            if power > strongest:
                strongest = power
                window = (x, y, offset)
        if not compared:
            raise ValueError("No common audio interval")
        x, y, offset = window
        timing = alignment(x, y, rate)
        timing.update(
            start_frame=offset,
            window_frames=len(x),
            sample_rate=rate,
            frame_delta=frames - round(source.frames * rate / source.samplerate),
        )
        flags = []
        if channels != source.channels:
            flags.append("channel_layout_changed")
        if timing["frame_delta"]:
            flags.append("length_changed")
        if not timing["ambiguous"] and timing["lag_frames"]:
            flags.append("offset_detected")
        reference_rms = math.sqrt(ref_energy / (compared * channels))
        streams = {}
        pairs = []
        for i, label in enumerate(labels):
            rms = math.sqrt(float(gram[i, i]) / (frames * channels))
            silent = rms < 1e-6
            near_clip = int(saturated[i])
            streams[label] = dict(
                rms=rms,
                channel_rms=np.sqrt(energy[i] / frames).tolist(),
                channel_peak=peaks[i].tolist(),
                near_full_scale_samples=near_clip,
                silent=silent,
            )
            if silent and reference_rms >= 1e-6:
                flags.append("silent_output:" + label)
            if near_clip:
                flags.append("near_full_scale:" + label)
            for j in range(i):
                denom = math.sqrt(gram[i, i] * gram[j, j])
                similarity = float(np.clip(gram[i, j] / denom, -1, 1)) if denom else None
                pairs.append(dict(roles=[labels[j], label], cosine=similarity))
                if similarity is not None and abs(similarity) >= 0.98:
                    flags.append("strong_overlap:" + labels[j] + "/" + label)
        additive = operation in {"harvest", "stems"} or len(labels) > 1
        difference = dict(
            frames=compared,
            rms=math.sqrt(error_energy / (compared * channels)),
            relative_db=ratio_db(error_energy, ref_energy),
            exact=error_energy == 0,
        )
        if additive and error_energy > 0.01 * ref_energy:
            flags.append("sum_differs")
        return dict(
            contract="germ/harvest-quality/v1",
            flags=flags,
            alignment=timing,
            outputs=streams,
            pairwise_overlap=pairs,
            reference=dict(
                channels=source.channels,
                rms=reference_rms,
                sample_rate=source.samplerate,
                conversion=RESAMPLER if reference is not None else None,
            ),
            output_channels=channels,
            reconstruction=difference if additive else None,
            enhancement_difference=None if additive else difference,
            scope="Digital measurements. Pairwise overlap is a leakage indicator only. No isolated reference or listening judgement.",
        )
