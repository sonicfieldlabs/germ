"""Audio interchange and signal checks. No microphone, model or audio device required."""

import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4

import numpy as np
import pytest
import soundfile as sf
from fastapi.testclient import TestClient

from server.audio_format import AudioError, AudioTooLarge, read_wav, write_wav
from server.main import app
from server.rate_conversion import BLOCK, RESAMPLER, resample
from server.registry import settings

client = TestClient(app, base_url="http://127.0.0.1")


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def post(route, **body):
    response = client.post(route, json=body)
    assert response.status_code == 200, response.text
    return response.json()


def operate(path, operation, **kwargs):
    result = post("/audio-tools/operate", input_audio_path=str(path), operation=operation, **kwargs)
    output = Path(result["audio_files"][0])
    detail = json.loads(Path(result["metadata_files"][0]).read_text())["audio_io"]
    assert detail["source"]["sha256"] == sha(path)
    assert detail["output"]["sha256"] == sha(output)
    return output, detail


def render(path, **kwargs):
    result = post(
        "/time/render",
        module_type="trigger_pads",
        module_id="interchange",
        sources=[dict(id="hit", audio_path=str(path))],
        events=[dict(tick=0, source_id="hit")],
        clock=dict(bars=1, bpm=120),
        normalize=False,
        **kwargs,
    )
    receipt = json.loads(Path(result["metadata_files"][0]).read_text())["audio_io"]
    output = Path(result["audio_files"][0])
    assert receipt["sources"][0]["original"]["sha256"] == sha(path)
    assert receipt["output"]["sha256"] == sha(output)
    return output, receipt


@pytest.mark.parametrize("subtype", ["PCM_U8", "PCM_16", "PCM_24", "PCM_32", "FLOAT", "DOUBLE"])
def test_import_edit_render_analyze(tmp_path, subtype):
    path = tmp_path / "recording.wav"
    t = np.arange(48000) / 48000
    signal = (1.125 if subtype in {"FLOAT", "DOUBLE"} else 0.625) * np.sin(2 * np.pi * 1000 * t)
    sf.write(path, np.column_stack((signal, -signal)), 48000, subtype=subtype)
    original = path.read_bytes()
    reply = client.post("/audio/import", files={"file": (path.name, original, "audio/wav")})
    assert reply.status_code == 200, reply.text
    source = Path(reply.json()["audio_files"][0])
    metadata = json.loads(Path(reply.json()["metadata_files"][0]).read_text())
    assert metadata["audio_io"]["output"]["subtype"] == subtype
    assert metadata["audio_io"]["output"]["sha256"] == sha(path)
    reverse, receipt = operate(source, "reverse")
    assert sf.info(reverse).subtype == subtype
    np.testing.assert_array_equal(sf.read(reverse)[0], sf.read(path)[0][::-1])
    result, receipt = render(reverse, output_subtype="FLOAT")
    samples, rate = sf.read(result)
    assert samples.shape == (88200, 2) and rate == 44100
    assert receipt["sources"][0]["resampler"] == RESAMPLER
    assert receipt["output"]["dither"] == "none"
    assert np.all(samples[44100:] == 0)
    assert np.argmax(abs(np.fft.rfft(samples[:44100, 0]))) == 1000
    # Quantization of the input can create up to one code of asymmetry before filtering.
    assert abs(np.corrcoef(samples[:44100].T)[0, 1] + 1) < 0.001
    features = post("/listener/score", provider="mock", prompt="test", audio_path=str(result))[
        "features"
    ]
    assert features["rms"] > 0.3
    if subtype in {"FLOAT", "DOUBLE"}:
        assert features["peak"] > 1 and features["clip_ratio"] > 0
    assert source.read_bytes() == original


def test_stereo_analysis_and_explicit_mixdown(tmp_path):
    path = settings.audio_dir / "antiphase.wav"
    x = np.sin(2 * np.pi * 250 * np.arange(10000) / 48000) / 2
    sf.write(path, np.column_stack((x, -x)), 48000, subtype="FLOAT")
    control = post(
        "/control/analyze-audio",
        input_audio_path=str(path),
        features=["rms", "pitch"],
        normalize=False,
    )
    profile = json.loads(Path(control["control_files"][0]).read_text())
    assert profile["audio_io"]["source"]["sha256"] == sha(path)
    assert max(point["value"] for point in profile["features"]["rms"]) > 0.33
    matter = post("/matter/analyze", input_audio_path=str(path), fft_size=512, max_frames=8)
    assert matter["analysis"]["amplitude"]["peak"] == 0.5
    assert matter["analysis"]["spectral"]["state"] == "measured"
    sidecar = json.loads(Path(matter["masa_sidecar_file"]).read_text())
    if validator := os.getenv("GERM_TEST_MASA_VALIDATOR"):
        from server.processing_adapter import validate

        validate("record", sidecar, Path(validator), tmp_path)
    representation = sidecar["representations"][0]
    assert "FLOAT" in representation["format"]["value"]
    assert representation["audio"]["bitDepth"]["value"] == 32
    assert representation["integrity"]["value"]["digest"] == sha(path)
    mono, receipt = operate(
        path, "convert", output_channels=1, output_sample_rate=44100, output_subtype="PCM_16"
    )
    assert receipt["channel_map"] == "mean"
    assert receipt["output"]["dither"] == "tpdf-seed-0"
    assert sf.info(mono).channels == 1 and not sf.read(mono)[0].any()
    stereo, receipt = operate(mono, "convert", output_channels=2, output_subtype="PCM_24")
    assert receipt["channel_map"] == "duplicate_mono"
    assert receipt["output"]["dither"] == "none" and sf.info(stereo).channels == 2


@pytest.mark.parametrize(
    "rate,target", [(48000, 44100), (44100, 48000), (96000, 32000), (8000, 48000)]
)
def test_resampler_preserves_phase_across_blocks(rate, target):
    signal = pytest.importorskip("scipy.signal")
    from math import gcd

    factor = max(rate, target) // gcd(rate, target)
    kernel = signal.firwin(144 * factor + 1, 0.95 / factor, window=("kaiser", 10))
    frames = np.zeros((2 * BLOCK + 17, 2))
    frames[:, 0] = np.random.default_rng(42).normal(0, 0.2, len(frames))
    frames[len(frames) // 2, 1] = 1
    expected = signal.resample_poly(frames, target, rate, window=kernel, axis=0)
    actual = resample(frames, rate, target)
    np.testing.assert_allclose(actual, expected, atol=1e-13)
    assert abs(np.argmax(actual[:, 1]) - (len(frames) // 2) * target / rate) <= 0.51


def test_rate_conversion_alias_rejection_and_limits():
    t = np.arange(96000) / 96000
    mixed = np.column_stack((np.sin(2 * np.pi * 1000 * t), np.sin(2 * np.pi * 30000 * t)))
    result = resample(mixed, 96000, 44100)[200:-200]
    rms = np.sqrt(np.mean(result**2, axis=0))
    assert abs(rms[0] - 2**-0.5) < 0.001
    assert rms[1] < 1e-5
    t = np.arange(48000) / 48000
    edge = np.column_stack((np.sin(2 * np.pi * 20000 * t), np.sin(2 * np.pi * 22100 * t)))
    result = resample(edge, 48000, 44100)[200:-200]
    passband, stopband = np.sqrt(np.mean(result**2, axis=0))
    assert abs(passband - 2**-0.5) < 0.001
    assert stopband < 1e-5
    with pytest.raises(AudioTooLarge):
        resample(mixed, 8000, 384000, buffer_limit=100)
    with pytest.raises(AudioError):
        resample(mixed, 1, 384000)


def test_precision_clipping_and_repeatable_dither(tmp_path):
    path = tmp_path / "precision.wav"
    x = np.array([-(2**31), -1, 0, 1, 2**31 - 1], dtype=np.int32)
    sf.write(path, x, 48000, subtype="PCM_32")
    audio = read_wav(path, max_bytes=4096)
    output = tmp_path / "copy.wav"
    write_wav(output, audio.frames, 48000, "PCM_32")
    np.testing.assert_array_equal(sf.read(output, dtype="int32")[0], x)
    with pytest.raises(AudioTooLarge):
        read_wav(path, max_bytes=4096, buffer_limit=8)
    levels = np.array([[-1.1], [1.1], [0.0], [1 / 65536]] * 1024)
    a = write_wav(output, levels, 48000, "PCM_16", dither=True)
    b = write_wav(output, levels, 48000, "PCM_16", dither=True)
    assert a == b and a["clipped_samples"] == 2048
    quantized = sf.read(output, dtype="int16")[0].reshape(-1, 4)
    assert (quantized[:, :3] == [-32768, 32767, 0]).all()
    assert np.unique(quantized[:, 3]).size > 1


def test_reject_invalid_wav_and_ambiguous_layout(tmp_path):
    path = tmp_path / "invalid.wav"
    sf.write(path, [0.0, np.nan, np.inf], 44100, subtype="FLOAT")
    data = path.read_bytes()
    sf.write(path, [0.0, 0.5], 44100, subtype="ULAW")
    for content in (data, data[:-3], path.read_bytes()):
        response = client.post("/audio/import", files={"file": ("bad.wav", content, "audio/wav")})
        assert response.status_code == 422
    multi = settings.audio_dir / "three.wav"
    sf.write(multi, np.ones((800, 3)) / 2, 8000, subtype="PCM_24")
    response = client.post(
        "/audio-tools/operate",
        json=dict(input_audio_path=str(multi), operation="convert", output_channels=2),
    )
    assert response.status_code == 422
    mono, _ = operate(multi, "convert", output_channels=1)
    np.testing.assert_array_equal(sf.read(mono)[0], 0.5)


def test_generated_harvest_and_instrument_take_to_time():
    generated = post(
        "/generate",
        provider="mock",
        model="mock-sine",
        duration=2,
        prompt="interchange",
        output_name="interchange",
    )
    parent = Path(generated["audio_files"][0])
    original = sha(parent)
    render(parent)
    assert sha(parent) == original
    recorded = settings.upload_dir / "capture.wav"
    sf.write(recorded, 0.3 * np.sin(np.arange(48000) * 0.04), 48000, subtype="PCM_16")
    source = dict(
        source=str(recorded),
        sha256=sha(recorded),
        grant="derive-and-retain",
        start=0,
        seconds=1,
        prompt="tone",
    )
    group = post("/process/harvest", request_id=uuid4().hex, **source)
    processed = settings.output_root / group["outputs"][0]["file"]
    assert sf.info(processed).subtype == "PCM_24"
    before = sha(processed)
    rendered, receipt = render(processed)
    assert receipt["output"]["dither"] == "tpdf-seed-0"
    assert sha(processed) == before
    from server import instruments

    uid = uuid4().hex
    post(
        "/performance/start", request_id=uid, task="stream", prompt="rain", duration=2, offline=True
    )
    instruments.get(uid).thread.join(20)
    take = instruments.inspect(uid)
    assert take["status"] == "done"
    path = settings.output_root / take["output_audio_path"]
    assert sf.info(path).samplerate == 48000
    result, receipt = render(path)
    assert receipt["sources"][0]["resampler"] == RESAMPLER
    assert sha(path) == take["sha256"]
    operate(result, "normalize")


@pytest.mark.parametrize(
    "operation",
    [
        "normalize",
        "seam_healer",
        "loop_doctor",
        "tail_extender",
        "texture_flatten",
        "silence_cleaner",
        "spectral_freeze",
        "onset_splitter",
        "loudness_match",
        "phase_mono_check",
        "stem_extract_prep",
        "fade",
        "crossfade_loop",
        "reverse",
        "duplicate",
        "slice",
        "extract_region",
    ],
)
def test_editing_preserves_pcm24(operation):
    path = settings.audio_dir / "tool-source.wav"
    signal = 0.1 * np.cos(np.arange(8000) * 0.1)
    sf.write(path, np.column_stack((signal, signal * 0.2)), 32000, subtype="PCM_24")
    before = sha(path)
    output, receipt = operate(path, operation, start_sec=0, end_sec=0.1, freeze_duration_sec=0.2)
    assert receipt["output"]["subtype"] == "PCM_24"
    assert sf.info(output).channels == 2 and sf.info(output).samplerate == 32000
    assert sf.read(output)[0].any()
    assert sha(path) == before
    if operation == "duplicate":
        assert sha(output) == before


def test_float_wavetable_provenance():
    path = settings.audio_dir / "table-source.wav"
    sf.write(path, 0.25 * np.cos(np.arange(4096) * 0.1), 48000, subtype="FLOAT")
    result = post("/wavetables/convert", input_audio_path=str(path), frame_count=2, frame_size=512)
    assert result["wavetable"]["audio_io"]["source"]["sha256"] == sha(path)
    from server.routes.library import library_items

    item = next(row for row in library_items() if row["id"] == result["wavetable"]["id"])
    assert item["sound_id"] == item["wavetable_id"]


def test_dashboard_exports_decode_without_manual_conversion(tmp_path):
    import subprocess

    module = (Path(__file__).parents[1] / "dashboard/static/audio_engine.js").as_uri()
    script = """
    import {writeFileSync} from "node:fs";
    const {encodeWavBlob} = await import(process.argv[1]);
    for (const bitDepth of [16, 24, 32, "float32"]) {
      const pcm = new Float32Array([1.125, -1, 0.25]);
      const blob = encodeWavBlob([pcm], 48000, {bitDepth, reverse:true, dither:false});
      writeFileSync(bitDepth+".wav", Buffer.from(await blob.arrayBuffer()));
    }
    """
    subprocess.run(
        ["node", "--input-type=module", "-e", script, module], cwd=tmp_path, check=True, timeout=10
    )
    for depth in (16, 24, 32, "float32"):
        wav = read_wav(tmp_path / f"{depth}.wav", max_bytes=1024)
        assert wav.source.subtype == ("FLOAT" if depth == "float32" else f"PCM_{depth}")
        upper = 1.125 if depth == "float32" else 1 - 2 ** (1 - depth)
        np.testing.assert_array_equal(wav.frames[:, 0], [0.25, -1, upper])


def test_pitch_fallback_reversed_region_and_pan(monkeypatch):
    from server.routes import time_render

    monkeypatch.setattr(time_render, "_rubberband_binary", lambda: None)
    path = settings.audio_dir / "pitch.wav"
    signal = 0.5 * np.sin(2 * np.pi * 440 * np.arange(44100) / 44100)
    sf.write(path, signal, 44100, subtype="PCM_24")
    result = post(
        "/time/render",
        module_type="trigger_pads",
        module_id="pitch",
        sources=[dict(id="mono", audio_path=str(path))],
        events=[
            dict(
                tick=0,
                source_id="mono",
                pitch_semitones=12,
                reverse=True,
                source_start_sec=0.25,
                source_end_sec=0.75,
                fade_out_ms=0,
                pan=1,
            )
        ],
        clock=dict(bars=1, bpm=120),
        normalize=False,
        output_subtype="FLOAT",
    )
    audio, _ = sf.read(result["audio_files"][0])
    assert not audio[:, 0].any() and not audio[11025:, 1].any()
    expected = resample(sf.read(path, always_2d=True)[0][11025:33075][::-1], 2, 1)
    np.testing.assert_allclose(audio[:11025, 1], expected[:, 0], atol=1e-7)
    assert np.argmax(abs(np.fft.rfft(audio[:11025, 1]))) * 4 == 880
