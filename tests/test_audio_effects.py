"""Offline numerical checks for GERM effects. Uses only generated signals."""

import json
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from fastapi.testclient import TestClient

from server.audio_effects import repair_loop, spectral_freeze, time_pitch
from server.audio_format import AudioBuffer
from server.main import app
from server.rate_conversion import AudioTooLarge
from server.routes import audio_tools

client = TestClient(app, base_url="http://127.0.0.1")


def tone(rate=48000, hz=440):
    mono = 0.2 * np.sin(2 * np.pi * hz * np.arange(rate) / rate)
    return np.column_stack((mono, -mono))


def peak_hz(signal, rate):
    return np.argmax(abs(np.fft.rfft(signal * np.hanning(len(signal))))) * rate / len(signal)


@pytest.mark.parametrize("rate", [44100, 48000, 96000])
@pytest.mark.parametrize("pitch, stretch", [(12, 1), (-12, 1), (0, 1.5), (7, 0.8)])
@pytest.mark.parametrize("quality", ["fast", "fine"])
def test_independent_time_pitch(rate, pitch, stretch, quality):
    original = tone(rate)
    result = time_pitch(original, rate, round(stretch * rate), pitch, quality)
    assert result.shape == (round(stretch * rate), 2)
    assert abs(peak_hz(result[:, 0], rate) - 440 * 2 ** (pitch / 12)) < 1
    assert abs(np.std(result) / np.std(original) - 1) < 0.08
    np.testing.assert_allclose(result.sum(axis=1), 0, atol=1e-8)


def test_limits_and_neutral():
    frames = tone()
    np.testing.assert_array_equal(time_pitch(frames, 48000, len(frames), 0, "fast"), frames)
    with pytest.raises(AudioTooLarge):
        time_pitch(frames, 48000, 48000 * 60, 48, "fine")
    for n in (1, 7, 200):
        silent = np.zeros((n, 1))
        assert not spectral_freeze(silent, 48000, 1000).any()
        assert not time_pitch(silent, 48000, 1000, 5, "fast").any()
        assert not repair_loop(silent, 48000, 0.08, "loop_points", 0)[0].any()


def test_loop_cost_and_transients():
    frames = tone(hz=333.3)
    frames[0] = frames[-1] = 0.7
    best, params = repair_loop(frames, 48000, 0.01, "loop_points", 0)
    other, alt = repair_loop(frames, 48000, 0.01, "variation", 1)
    assert 0 < params["start_frame"] < params["end_frame"] < len(frames)
    assert params["correlation"] > 0.95 and params["score"] <= alt["score"]
    assert alt["rank"] > 0 and not np.array_equal(best, other)
    np.testing.assert_allclose(best[0], best[-1], atol=1e-9)
    frames = tone()
    frames[24000:24240] *= 4
    regions = audio_tools._onset_regions(AudioBuffer(frames, 48000, None), 0.2)
    assert len(regions) == 2 and 0.45 < regions[1][0] < 0.5


def test_api_engine_and_region_tools(tmp_path, monkeypatch):
    path = tmp_path / "synthetic.wav"
    sf.write(path, tone(hz=443), 48000, subtype="FLOAT")
    imported = client.post(
        "/audio/import", files={"file": (path.name, path.read_bytes(), "audio/wav")}
    )
    source = imported.json()["audio_files"][0]
    monkeypatch.setattr(audio_tools, "_rubberband_binary", lambda: None)

    def render(operation=None, **params):
        route = "/audio/process"
        if operation:
            params["operation"] = operation
            route = "/audio-tools/operate"
        response = client.post(route, json={"input_audio_path": source, **params})
        assert response.status_code == 200, response.text
        result = response.json()
        metadata = json.loads(Path(result["metadata_files"][0]).read_text())
        return sf.read(result["audio_files"][0])[0], metadata

    shifted, meta = render(
        engine="auto", quality="fast", pitch_semitones=12, target_duration_sec=0.75
    )
    assert meta["time_pitch"]["engine"] == "builtin" and meta["time_pitch"]["binary"] is None
    assert len(shifted) == 36000 and abs(peak_hz(shifted[:, 0], 48000) - 886) < 1
    region = dict(start_sec=0.25, end_sec=0.5)
    seam, _ = render("seam_healer", **region)
    assert len(seam) == 12000
    np.testing.assert_allclose(seam[0], seam[-1], atol=1e-7)
    loop, meta = render("loop_doctor", **region)
    params = meta["lineage"]["operation_params"]
    assert 12000 <= params["start_frame"] < params["end_frame"] <= 24000
    assert len(loop) == params["end_frame"] - params["start_frame"]
    hold, _ = render("region_hold", freeze_duration_sec=1, **region)
    frozen, _ = render("spectral_freeze", freeze_duration_sec=1, **region)
    np.testing.assert_array_equal(hold[12000:24000], hold[24000:36000])
    assert not np.allclose(hold, frozen)
    assert peak_hz(frozen[:, 0], 48000) == 443
    assert np.max(np.abs(frozen.sum(axis=1))) < 1e-6
    level, _ = render("loudness_match", target_rms_db=-24)
    assert np.std(level) == pytest.approx(10 ** (-24 / 20), rel=1e-4)


def test_clocked_pitch_preserves_region_without_cli(monkeypatch):
    from server.registry import settings
    from server.routes import time_render

    monkeypatch.setattr(time_render, "_rubberband_binary", lambda: None)
    path = settings.audio_dir / "time_pitch_builtin.wav"
    sf.write(path, tone(44100)[:, 0], 44100, subtype="FLOAT")
    event = dict(
        source_id="mono",
        pitch_semitones=12,
        source_start_sec=0.25,
        source_end_sec=0.75,
        reverse=True,
        pan=1,
        fade_out_ms=0,
    )
    response = client.post(
        "/time/render",
        json=dict(
            module_type="trigger_pads",
            module_id="pitch",
            pitch_fallback="builtin",
            sources=[dict(id="mono", audio_path=str(path))],
            events=[dict(tick=0, **event), dict(tick=960, **event)],
            clock=dict(bars=1, bpm=120, ppq=480),
            normalize=False,
            output_subtype="FLOAT",
        ),
    )
    assert response.status_code == 200, response.text
    result = response.json()
    audio, rate = sf.read(result["audio_files"][0])
    assert (
        json.loads(Path(result["metadata_files"][0]).read_text())["time_render"]["pitch_engine"]
        == "builtin"
    )
    assert not audio[:, 0].any() and not audio[22050:44100, 1].any()
    assert np.std(audio[17000:22050, 1]) > 0.1
    assert peak_hz(audio[:22050, 1], rate) == 880
    np.testing.assert_array_equal(audio[:22050], audio[44100:66150])
