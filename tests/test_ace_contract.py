"""Local contract checks use synthetic PCM and never import model packages."""

import wave
import struct
import pytest

from server.ace import contract as c
from server.generation.capabilities import catalog_controls, effective


def test_measure_saved_pcm_and_reject_mismatches(tmp_path):
    fields = dict(prompt="pad", duration=10.0, seed=3)
    path = tmp_path / "text.wav"
    with wave.open(str(path), "wb") as out:
        out.setparams((2, 2, 48000, 0, "NONE", ""))
        out.writeframes(struct.pack("<hh", 8192, -8192) * 480000)
    receipt = dict(
        model=c.MODEL,
        task="text2music",
        mode="text-to-audio",
        planner=False,
        seed=3,
        steps=8,
        cfg_scale=1.0,
        encoding="PCM_16",
        sample_rate=48000,
        channels=2,
        duration=10.0,
        normalization=dict(stage="upstream", enabled=True, target_dbfs=-1.0),
        trim_frames=0,
        pad_frames=0,
        original_frames=480000,
        input_sha256=None,
        output_sha256=c.sha(path),
        worker_sha256="worker",
        request_sha256=c.digest(fields),
        edit_ranges=[],
        cover_strength=None,
        seconds=1,
        peak_process_mib=1,
        metal_peak_mib=2,
        mps_driver_mib=3,
        peak=0.25,
        rms=0.25,
    )

    def check(**changes):
        c.validate_output(path, fields, "text-to-audio", "worker", None, 2, {**receipt, **changes})

    check()
    for key, value in dict(
        seed=4,
        steps=4,
        seconds=3,
        metal_peak_mib=float("nan"),
        input_sha256="fake",
        output_sha256="bad",
        worker_sha256="other",
        request_sha256="bad",
        edit_ranges=[[3, 6]],
        trim_frames=1,
        normalization={},
        peak=0.5,
        rms=0.5,
    ).items():
        with pytest.raises(ValueError):
            check(**{key: value})
    path.write_bytes(path.read_bytes()[:-8])
    with pytest.raises(ValueError):
        check(output_sha256=c.sha(path))


@pytest.mark.parametrize(
    "changes",
    [
        dict(duration=9.99),
        dict(duration=30.01),
        dict(steps=4),
        dict(cfg_scale=2),
        dict(batch_size=2),
        dict(negative_prompt="noise"),
        dict(source={"music": {"meter": "5"}}),
        dict(prompt="x" * 513),
        dict(model="other"),
    ],
)
def test_queue_refuses_invalid_turbo_before_admission(changes, monkeypatch):
    from server.routes import jobs
    from server.ace import deployment
    from server.schemas import JobSubmitRequest
    from fastapi import HTTPException

    monkeypatch.setattr(deployment, "deployment", lambda: {})
    monkeypatch.setattr(jobs.storage, "admit_job", lambda *a, **k: pytest.fail("queued"))
    fields = dict(provider="ace_step", model=c.MODEL, duration=10, prompt="pad")
    with pytest.raises(HTTPException) as failure:
        jobs.submit_job(JobSubmitRequest(mode="text-to-audio", request={**fields, **changes}))
    assert failure.value.status_code == 422


def test_provider_controls_follow_execution():
    turbo = catalog_controls("ace_step", c.MODEL)
    assert (turbo["min_duration"], turbo["max_duration"]) == (10, 30)
    assert turbo["operations"] == ["generate", "variation", "inpaint"]
    assert turbo["constraints"]["batch_size"] == 1
    for key in ("negative_prompt", "lora", "continuation"):
        assert turbo["constraints"][key] is False
    cover = effective(
        "ace_step", c.MODEL, dict(duration=10), 7, {"ace_step": {"cover_strength": 0.55}}
    )
    assert cover["parameters"] == dict(
        duration=10, seed=7, steps=8, cfg_scale=1, batch_size=1, cover_strength=0.55
    )
    assert "seed" not in catalog_controls("synthesis", "chirp")["adjustable"]
    assert "seed" in catalog_controls("synthesis", "band-noise")["adjustable"]
    assert "init_noise_level" not in catalog_controls("stable_audio_mlx", "sm-sfx")["adjustable"]
    assert catalog_controls("stable_audio_mlx", "sm-sfx", encoder=True)["constraints"][
        "variation_noise"
    ] == [0.01, 1]
    assert "chunked_decode" in catalog_controls("stable_audio_python", "small-sfx")["adjustable"]
    assert "lyrics" in catalog_controls("yue2", "m-a-p/YuE2-3B")["adjustable"]
    assert "seed" not in catalog_controls("piper", "voice")["adjustable"]
