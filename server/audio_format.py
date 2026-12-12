"""Shared WAV boundary. Internal arrays are normalized floats, always (frames, channels)."""

from __future__ import annotations

import hashlib
import os
import struct
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import BinaryIO, Iterator, Literal

import numpy as np
import soundfile as sf

from server.rate_conversion import (
    BLOCK,
    MAX_BUFFER_BYTES,
    AudioError,
    AudioTooLarge,
    check_size,
)

ExportSubtype = Literal["PCM_16", "PCM_24", "PCM_32", "FLOAT", "DOUBLE"]
WIDTH = {"PCM_U8": 1, "PCM_16": 2, "PCM_24": 3, "PCM_32": 4, "FLOAT": 4, "DOUBLE": 8}


@dataclass(frozen=True)
class WaveInfo:
    subtype: str
    sample_rate: int
    channels: int
    frames: int
    sha256: str
    byte_length: int

    def manifest(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class AudioBuffer:
    frames: np.ndarray
    sample_rate: int
    source: WaveInfo

    @property
    def channels(self) -> int:
        return self.frames.shape[1]

    @property
    def frame_count(self) -> int:
        return len(self.frames)

    @property
    def duration(self) -> float:
        return self.frame_count / self.sample_rate


def _data_bytes(file: BinaryIO, size: int) -> int:
    # libsndfile can silently shorten a truncated RIFF data chunk.
    header = file.read(12)
    if header[:4] != b"RIFF" or header[8:] != b"WAVE":
        raise AudioError("Invalid WAV header")
    end = int.from_bytes(header[4:8], "little") + 8
    if end > size:
        raise AudioError("WAV sample data is truncated")
    while file.tell() + 8 <= end:
        key, length = struct.unpack("<4sI", file.read(8))
        if file.tell() + length > end:
            raise AudioError("WAV chunk is truncated")
        if key == b"data":
            return length
        file.seek(length + length % 2, 1)
    raise AudioError("Missing WAV data")


def _blocks(wav: sf.SoundFile) -> Iterator[np.ndarray]:
    count = 0
    for block in wav.blocks(blocksize=BLOCK, dtype="float64", always_2d=True):
        if not np.isfinite(block).all() or np.max(np.abs(block)) > np.finfo(np.float32).max:
            raise AudioError("Invalid or non-finite WAV samples")
        count += len(block)
        yield block
    if count != len(wav):
        raise AudioError("WAV sample data is truncated")


@contextmanager
def open_wav(
    path: Path,
    *,
    max_bytes: int,
    max_seconds: float = 380,
    max_channels: int = 32,
    digest: bool = True,
) -> Iterator[tuple[WaveInfo, Iterator[np.ndarray]]]:
    try:
        with path.open("rb") as file:
            before = os.fstat(file.fileno())
            size = before.st_size
            if size > max_bytes:
                raise AudioTooLarge("WAV file exceeds the configured size limit")
            file.seek(0)
            length = _data_bytes(file, size)
            file.seek(0)
            checksum = hashlib.file_digest(file, "sha256").hexdigest() if digest else ""
            file.seek(0)
            with sf.SoundFile(file) as wav:
                if wav.format not in {"WAV", "WAVEX"} or wav.subtype not in WIDTH:
                    raise AudioError("Unsupported WAV encoding")
                if not 1 <= wav.channels <= max_channels or not 1 <= wav.samplerate <= 768000:
                    raise AudioError("Unsupported WAV channel count or sample rate")
                if len(wav) == 0 or length != len(wav) * wav.channels * WIDTH[wav.subtype]:
                    raise AudioError("Empty, truncated or misaligned WAV data")
                if len(wav) > max_seconds * wav.samplerate:
                    raise AudioError(f"WAV exceeds {max_seconds:g} seconds")
                info = WaveInfo(wav.subtype, wav.samplerate, wav.channels, len(wav), checksum, size)
                yield info, _blocks(wav)
            after = path.stat()
            if (
                not os.path.samestat(before, after)
                or before.st_mtime_ns != after.st_mtime_ns
                or size != after.st_size
            ):
                raise AudioError("WAV source changed while reading")
    except (OSError, sf.SoundFileError, struct.error) as exc:
        raise AudioError("Cannot read WAV file") from exc


def read_wav(path: Path, *, buffer_limit: int = MAX_BUFFER_BYTES, **limits) -> AudioBuffer:
    with open_wav(path, **limits) as (info, blocks):
        check_size(info.frames, info.channels, buffer_limit)
        frames = np.empty((info.frames, info.channels), dtype=np.float64)
        start = 0
        for block in blocks:
            frames[start : start + len(block)] = block
            start += len(block)
    return AudioBuffer(frames, info.sample_rate, info)


def channel_map(frames: np.ndarray, channels: int) -> np.ndarray:
    if frames.shape[1] == channels:
        return frames
    check_size(len(frames), channels)
    if channels == 1:
        return frames.mean(axis=1, keepdims=True)
    if frames.shape[1] == 1 and channels == 2:
        return np.broadcast_to(frames, (len(frames), 2))
    raise AudioError("Choose an explicit mono mixdown for multichannel WAV audio")


def peak_level(frames: np.ndarray) -> float:
    return max(abs(float(frames.min())), abs(float(frames.max())))


def reducing_depth(source: str, target: str) -> bool:
    return target.startswith("PCM") and (
        not source.startswith("PCM") or WIDTH[source] > WIDTH[target]
    )


def write_wav(
    path: Path,
    frames: np.ndarray,
    rate: int,
    subtype: str,
    *,
    gain: float = 1.0,
    dither: bool = False,
) -> dict:
    """Quantize once, at export. Repeatable TPDF when narrowing, leaving digital zeros intact."""
    scale = 1 << (8 * WIDTH[subtype] - 1) if subtype.startswith("PCM") else None
    rng = np.random.default_rng(0) if dither and scale else None
    clipped = 0
    path.parent.mkdir(parents=True, exist_ok=True)
    with sf.SoundFile(
        path, mode="w", format="WAV", subtype=subtype, samplerate=rate, channels=frames.shape[1]
    ) as wav:
        for start in range(0, len(frames), BLOCK):
            block = frames[start : start + BLOCK].astype(np.float64)
            block *= gain
            if not np.isfinite(block).all() or peak_level(block) > np.finfo(np.float32).max:
                raise AudioError("Invalid WAV output level")
            if scale:
                block *= scale
                clipped += int(np.count_nonzero((block < -scale) | (block >= scale)))
                if rng is not None:
                    block += (rng.random(block.shape) - rng.random(block.shape)) * (block != 0)
                np.rint(block, out=block)
                np.clip(block, -scale, scale - 1, out=block)
                block /= scale
            wav.write(block)
    with path.open("rb") as file:
        checksum = hashlib.file_digest(file, "sha256").hexdigest()
    return {
        **WaveInfo(
            subtype, rate, frames.shape[1], len(frames), checksum, path.stat().st_size
        ).manifest(),
        "gain": gain,
        "clipped_samples": clipped,
        "dither": "tpdf-seed-0" if rng else "none",
    }
