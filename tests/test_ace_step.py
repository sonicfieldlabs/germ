from pathlib import Path
import pytest
from server.providers import ace_step_provider as module
from server.registry import storage
from server.schemas import GenerateRequest


def test_ace_is_optional_and_unsupported_modes_fail(monkeypatch):
    monkeypatch.delenv("GERM_ACE_CONFIG", raising=False)
    provider = module.ACEStepProvider(storage)
    assert not provider.is_available() and provider.list_models() == []
    with pytest.raises(ValueError, match="continuation"):
        provider.continue_audio(None)


def test_cancellation_stops_isolated_child_and_releases_lease(monkeypatch):
    worker = Path(module.__file__).parents[1] / "ace/worker.py"
    monkeypatch.setattr(
        module,
        "deployment",
        lambda **kwargs: {
            "files": {str(worker): "test"},
            "python": "unused",
            "checkpoints": "unused",
        },
    )
    processes = []

    class Process:
        returncode = None

        def __init__(self, *args, **kwargs):
            self.terminated = False
            processes.append(self)

        def poll(self):
            return None if not self.terminated else -15

        def terminate(self):
            self.terminated = True

        def wait(self, timeout=None):
            return -15

    monkeypatch.setattr(module.subprocess, "Popen", Process)
    provider = module.ACEStepProvider(storage)
    job = storage.new_job("text-to-audio", {}, status="running")
    checks = 0

    def cancelled(_):
        nonlocal checks
        checks += 1
        return bool(processes)

    monkeypatch.setattr(provider, "is_job_cancelled", cancelled)
    request = GenerateRequest(
        provider="ace_step",
        model="acestep-v15-turbo",
        prompt="Soft strings",
        duration=10,
        job_id=job,
    )
    with pytest.raises(RuntimeError, match="cancelled"):
        provider.generate(request)
    assert processes and processes[0].terminated
    from akousma.resource_admission import heavy_lease

    with heavy_lease("germ", "after-cancel", timeout=0.1):
        pass


def test_invalid_music_parameters_are_rejected():
    from server.ace.deployment import music_parameters

    with pytest.raises(ValueError):
        music_parameters({"shell": "never"})
    with pytest.raises(ValueError):
        music_parameters({"bpm": float("nan")})
    assert music_parameters({"bpm": 100})["bpm"] == 100

@pytest.mark.parametrize("provider", ["ace_music_flash", "yue2", "moss_sfx", "kokoro", "piper"])
def test_optional_generators_refuse_unprovisioned_jobs(provider, monkeypatch):
    from server.providers.local_generation import LocalGenerationProvider, MODELS
    from server.routes._utils import preflight_deployment
    from fastapi import HTTPException

    monkeypatch.delenv("GERM_GENERATORS_CONFIG", raising=False)
    local = LocalGenerationProvider(storage, provider)
    assert not local.is_available()
    assert local.list_models() == [MODELS[provider]]
    with pytest.raises(HTTPException) as error:
        preflight_deployment(GenerateRequest(provider=provider, model=MODELS[provider], prompt="tone"))
    assert error.value.status_code == 422


def test_flash_binds_partial_audio_and_stops_only_the_current_song():
    from server.providers.local_generation import flash

    calls = []
    def api(path, payload=None, audio=False):
        calls.append(path)
        if not path:
            return {"id": "song123"}
        if audio:
            return b"fLaC"
        return {"events": [{"seq": 1, "event": "abc_final", "text": "X:1"},
                           {"seq": 2, "event": "audio", "end": 48000}], "status": "stopped"}

    events = []
    def progress(song, fraction):
        events.append((song, fraction))

    result = flash(1, {"duration": 2}, lambda: None, progress, api)
    assert result == ("song123", b"fLaC", "X:1", "stopped")
    assert events[-1] == ("song123", .5)

    def cancel():
        raise InterruptedError()

    with pytest.raises(InterruptedError):
        flash(1, {"duration": 2}, cancel, progress, api)
    assert calls[-1] == "/song123/stop"

def test_flash_keeps_partial_once_and_binds_actual_seed():
    from server.providers.local_generation import flash

    calls = []
    bound = []

    def api(path, payload=None, audio=False):
        calls.append(path)
        if not path:
            return dict(id="local", options={"seed": 17})
        if audio:
            return b"fLaC"
        return dict(events=[], status="stopped")

    result = flash(
        1,
        {"duration": 1},
        lambda: None,
        lambda *args: None,
        api,
        keep=lambda: True,
        bind=lambda *args: bound.append(args),
    )
    assert bound == [("local", 17)]
    assert calls == ["", "/local/stop", "/local/events?since=0", "/local/flac"]
    assert result[3] == "stopped"


def test_flash_identity_stopped_flac_and_authorized_job_score(monkeypatch):
    import io
    import json
    import numpy as np
    import soundfile as sf
    from server.providers import local_generation
    from server.routes.jobs import keep_partial, score

    provider = local_generation.LocalGenerationProvider(storage, "ace_music_flash")
    req = GenerateRequest(
        provider="ace_music_flash",
        model=local_generation.MODELS["ace_music_flash"],
        duration=4,
        prompt="test instrumental",
    )
    storage.ensure_dirs()
    req.job_id = storage.new_job("text-to-audio", req.model_dump(), status="running")
    monkeypatch.setattr(
        local_generation,
        "deployment",
        lambda *args, **kw: dict(
            license="test",
            profile="fixture",
            revision="fixture",
            evaluation_sha256="test",
            runtime_backend="cpu",
            checkpoint="test",
            files={"test": "test"},
            limits={"max_job_seconds": 8},
            est_ram_gb=1,
            port=23765,
            runtime_revision="test",
        ),
    )
    audio = io.BytesIO()
    sf.write(audio, np.zeros((48000, 2)), 48000, format="FLAC")
    calls = []

    class Response:
        status = 200

        def __init__(self, *args, **kwargs):
            pass

        def request(self, method, path, body, headers):
            calls.append(path)
            self.path = path

        def getresponse(self):
            return self

        def read(self, limit):
            if self.path.endswith("/flac"):
                return audio.getvalue()
            return json.dumps(
                {
                    "/api/identity": {"service": "acemusic"},
                    "/api/info": {"readiness": "ready"},
                    "/api/sessions": {"id": "instrumental", "options": {"seed": 77}},
                    "/api/sessions/instrumental/stop": {},
                    "/api/sessions/instrumental/events?since=0": {
                        "status": "stopped",
                        "events": [{"seq": 1, "event": "abc_final", "text": "X:1"}],
                    },
                }[self.path]
            ).encode()

        def close(self):
            pass

    monkeypatch.setattr(local_generation, "HTTPConnection", Response)
    keep_partial(req.job_id)
    result = provider.generate(req)
    assert result.duration == 1 and result.seed == 77
    assert score(req.job_id) == {"abc": "X:1"}
    assert storage.get_job(req.job_id).metrics["song_status"] == "stopped"
    assert calls.count("/api/sessions") == 1
    assert calls.count("/api/sessions/instrumental/stop") == 1
