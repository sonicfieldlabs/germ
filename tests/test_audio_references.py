import json
from pathlib import Path
import subprocess

import numpy as np
import pytest

from server.matter_analysis import analyze_sound_matter
from server.measurements import pitch, tonal_features, levels
from server.routes.control import _analyze_features
from server.routes.time_render import _event_start_frame
from server.schemas import ControlAudioAnalysisRequest, TimeClock
from server.spectral_synthesis import render
from server.wavetable import render_bank


@pytest.mark.parametrize("rate", [16000, 44100, 48000, 96000])
def test_pitch_chroma_and_cancellation(rate):
    t = np.arange(round(0.08 * rate)) / rate
    tone = np.sin(2 * np.pi * 440 * t)
    data = np.column_stack((tone, -tone))
    stats = levels(data)
    assert not stats["mono_safe"]
    assert stats["rms"] == pytest.approx(0.707, abs=0.005)
    assert stats["correlation"] == pytest.approx(-1)
    hz, confidence = pitch(data, rate)
    assert abs(hz - 440) < 0.25 and confidence > 0.99
    centroid, chroma = tonal_features(data, rate)
    assert abs(centroid - 440) < 2 and np.argmax(chroma) == 9
    assert pitch(np.random.default_rng(44).normal(size=data.shape), rate)[0] == 0


def test_impulse_between_stride_and_stereo_spectral_content():
    t = np.arange(300000) / 16000
    samples = np.column_stack([0.1 * np.sin(2 * np.pi * f * t) for f in (250, 1750)])
    samples[1, 0] = 1
    result = analyze_sound_matter(
        samples=samples,
        channels=2,
        sample_rate=16000,
        frame_count=len(t),
        fft_size=1024,
        max_frames=8,
    )
    assert result["amplitude"]["peak"] == 1
    assert result["spectral"]["centroidHz"] == pytest.approx(1000, abs=5)


@pytest.mark.parametrize("bpm", [60, 120])
def test_click_clock_preserves_physical_tempo(bpm):
    x = np.zeros((48000, 1))
    x[:: int(60 * 8000 / bpm)] = 1
    req = ControlAudioAnalysisRequest(
        input_audio_path="click.wav", features=["tempo"], window_ms=10, hop_ms=10
    )
    points, _ = _analyze_features(
        samples=x, channels=1, sample_rate=8000, frame_count=len(x), request=req
    )
    assert points["tempo"][0]["bpm"] == pytest.approx(bpm)
    assert points["tempo"][0]["value"] == pytest.approx(bpm / 300)


def test_swing_pair_and_pulse_phase():
    clock = TimeClock(swing=1)
    assert _event_start_frame(240, clock) == round(0.1875 * 44100)
    assert _event_start_frame(480, clock) == 11025
    pcm, receipt = render(
        "pulse", dict(harmonics=1, envelope_seconds=[0, 0]), 0.2, 1, lambda: False
    )
    assert pcm[0] > 4000
    assert receipt["nyquist_margin_hz"] > 0


def test_wavetable_preview_render_and_live_coefficients():
    phase = 2 * np.pi * np.arange(512) / 512
    frames = np.r_[np.sin(phase) + np.cos(phase * 60), np.cos(2 * phase)].astype(np.float32)
    table = dict(metadata=dict(frame_size=512, frame_count=2), frames=frames.tolist())
    expected = render_bank(table, 440, 44100, 4410, 0.25, 0.85, 0.6)
    js = """
      import {createGermSynthEngine, blendBank} from './dashboard/static/wavetable_synth.js';
      import fs from 'node:fs';
      const t=JSON.parse(fs.readFileSync(0,'utf8'));
      const engine=createGermSynthEngine();
      const bank=await engine.loadWavetable(t.metadata,new Float32Array(t.frames));
      const {real,imag}=blendBank(bank,.25,50);
      console.log(JSON.stringify([imag[1],real[2],real.length,Array.from(
        engine.renderPreviewBuffer({position:.25,scanEnd:.85,duration:.1,note:'A4',gain:.6}))]));
    """
    result = subprocess.run(
        ["node", "--input-type=module", "-e", js],
        input=json.dumps(table),
        text=True,
        capture_output=True,
        check=True,
        cwd=Path(__file__).parents[1],
    )
    a, b, n, actual = json.loads(result.stdout)
    assert (a, b, n) == pytest.approx((0.75, 0.25, 51))
    assert np.max(np.abs(expected - actual)) < 2e-6
