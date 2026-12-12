from pathlib import Path
import numpy as np
import pytest
import soundfile as sf

from server.harvest_quality import assess
from server.rate_conversion import resample


def group(root: Path, source, outputs, rate=48000, output_rate=48000, operation="stems"):
    sf.write(root / "input.wav", source, rate, subtype="FLOAT")
    labels = [f"part{i}" for i in range(len(outputs))]
    for label, data in zip(labels, outputs, strict=True):
        sf.write(root / (label + ".wav"), data, output_rate, subtype="FLOAT")
    return assess(root, labels, operation, lambda: None)


def test_offset_and_overlap_across_antiphase_channels(tmp_path):
    x = np.random.default_rng(768).normal(0, 0.05, 98000)
    source = np.column_stack([x, -x])
    y = np.zeros_like(source)
    y[87:] = source[:-87]
    report = group(tmp_path, source, [y * 0.5, y * 0.5])
    assert report["alignment"]["lag_frames"] == 87
    assert not report["alignment"]["ambiguous"]
    assert report["reconstruction"]["relative_db"] > 0
    assert set(report["flags"]) == {"sum_differs", "offset_detected", "strong_overlap:part0/part1"}
    assert report["pairwise_overlap"][0]["cosine"] == pytest.approx(1)


def test_enhancement_change_silence_and_clipping(tmp_path):
    x = np.sin(np.arange(8000) * 0.03) * 0.25
    sample = np.column_stack([x, x])
    report = group(tmp_path, sample, [np.zeros(8000)], operation="enhance")
    assert report["reconstruction"] is None
    assert report["enhancement_difference"]["relative_db"] == pytest.approx(0)
    assert report["alignment"]["lag_frames"] is None
    assert "silent_output:part0" in report["flags"]
    assert "channel_layout_changed" in report["flags"]
    y = x.copy()
    y[123:126] = 1
    measured = group(tmp_path, x, [y], operation="enhance")
    assert measured["outputs"]["part0"]["near_full_scale_samples"] == 3
    assert "near_full_scale:part0" in measured["flags"]


def test_harvest_conversion_and_reconstruction(tmp_path):
    x = np.zeros((32000, 1), dtype=np.float32)
    x[9000] = 0.25
    y = resample(x, 32000, 48000)
    result = group(tmp_path, x, [y * 0.25, y * 0.75], rate=32000, operation="harvest")
    assert result["alignment"]["lag_frames"] == 0
    assert result["reconstruction"]["rms"] < 1e-8
    assert result["reference"]["conversion"]
    with pytest.raises(ValueError, match="mismatched"):
        group(tmp_path, x, [y[:-1], y], rate=32000)


def test_no_source_energy_or_invalid_output(tmp_path):
    silence = np.zeros((500, 2))
    result = group(tmp_path, silence, [silence, silence])
    assert not result["flags"]
    assert result["reconstruction"]["relative_db"] is None
    assert result["pairwise_overlap"][0]["cosine"] is None
    invalid = silence.copy()
    invalid[125, 1] = np.inf
    with pytest.raises(ValueError, match="nonfinite"):
        group(tmp_path, silence, [invalid])
