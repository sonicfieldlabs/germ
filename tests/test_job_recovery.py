"""Durable admission, restart and no-replay semantics use actual SQLite/HTTP."""

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from server.config import Settings
from server.job_journal import JobConflict, JobJournal
from server.job_runner import JobRunner
from server.storage import StorageManager


def store(root, monkeypatch):
    monkeypatch.setenv("GERM_OUTPUT_DIR", str(root))
    return StorageManager(Settings())


def test_identical_retries_do_not_execute_and_conflicts_are_refused(tmp_path, monkeypatch):
    storage = store(tmp_path, monkeypatch)
    data = {"provider": "mock", "model": "mock-sine"}
    identifier, created = storage.admit_job("text-to-audio", data, request_id="request-1")
    assert created
    again, created = storage.admit_job(
        "text-to-audio", dict(reversed(list(data.items()))), request_id="request-1"
    )
    assert not created and again == identifier
    with pytest.raises(JobConflict):
        storage.admit_job("text-to-audio", {**data, "model": "changed"}, request_id="request-1")
    monkeypatch.setenv("LISTENINGSTACK_WORKSPACE_GENERATION", "changed")
    changed = store(tmp_path, monkeypatch)
    with pytest.raises(JobConflict):
        changed.admit_job("text-to-audio", data, request_id="request-1")


@pytest.mark.parametrize("state", ["created", "admitted", "running", "cancellation_requested"])
def test_restart_retains_zero_artifact_unknown_outcome_without_replay(tmp_path, monkeypatch, state):
    before = store(tmp_path, monkeypatch)
    identifier = before.new_job("text-to-audio", {"provider": "mock"}, status="queued")
    before.update_job(identifier, metrics={"execution_state": state})
    after = store(tmp_path, monkeypatch)
    runner = JobRunner(Settings(), after)
    try:
        retained = after.get_job(identifier)
        assert retained.status == "error" and retained.audio_files == []
        assert retained.metrics["execution_state"] == "interrupted"
        assert retained.metrics["automatic_replay"] is False
        assert runner.status()["outstanding"] == 0
        receipt = after.read_job_receipt(identifier)
        assert receipt["job_id"] == identifier and receipt["status"] == "error"
    finally:
        runner.shutdown(wait=True)


def test_crash_after_result_commit_preserves_artifacts_and_terminal_state(tmp_path, monkeypatch):
    from server.schemas import GenerationResult

    before = store(tmp_path, monkeypatch)
    identifier = before.new_job("text-to-audio", {}, status="queued")
    before.update_job(identifier, metrics={"execution_state": "running"})
    before.record_result(
        GenerationResult(job_id=identifier, status="done", audio_files=["audio/retained.wav"])
    )
    after = store(tmp_path, monkeypatch)
    after.reconcile_interrupted_jobs()
    retained = after.get_job(identifier)
    assert retained.status == "done" and retained.audio_files == ["audio/retained.wav"]
    assert after.read_job_receipt(identifier)["audio_files"] == retained.audio_files


def test_failed_durable_admission_creates_no_in_memory_job(tmp_path, monkeypatch):
    storage = store(tmp_path, monkeypatch)
    with patch.object(storage.job_journal, "admit", side_effect=OSError("fixture disk failure")):
        with pytest.raises(OSError):
            storage.new_job("text-to-audio", {})
    assert storage.jobs == {}


def test_http_lost_ack_retry_uses_retained_job_and_rechecks_source(tmp_path, monkeypatch):
    from server.main import app
    from server.routes import jobs

    storage = store(tmp_path, monkeypatch)
    runner = JobRunner(Settings(), storage)
    body = {
        "mode": "text-to-audio",
        "request_id": "http-retry",
        "request": {"provider": "mock", "model": "mock-sine"},
    }
    calls = []

    def work(request, *, job_id, mode, method_name, cancel_event):
        calls.append(job_id)
        storage.update_job(job_id, status="error", error="fixture terminal")

    with (
        patch.object(jobs, "storage", storage),
        patch.object(jobs, "job_runner", runner),
        patch.object(jobs, "run_provider_method_with_existing_job", work),
    ):
        client = TestClient(app)
        first = client.post("/jobs/submit", json=body)
        assert first.status_code == 200
        assert runner.wait_for_settlement(2)
        second = client.post("/jobs/submit", json=body)
        assert second.status_code == 200 and second.json()["job_id"] == first.json()["job_id"]
        assert calls == [first.json()["job_id"]]
        assert client.get(second.json()["status_url"]).status_code == 200
        assert client.get(second.json()["status_url"] + "/receipt").status_code == 200
        conflict = client.post(
            "/jobs/submit", json={**body, "request": {**body["request"], "seed": 5}}
        )
        assert conflict.status_code == 409
    runner.shutdown(wait=True)


@pytest.mark.parametrize("state", ["created", "admitted", "running", "cancellation_requested"])
def test_real_process_death_recovers_durable_admission(tmp_path, state):
    script = """from server.config import Settings
from server.storage import StorageManager
import os
s=StorageManager(Settings())
j=s.new_job('text-to-audio',{'provider':'mock'},status='queued')
s.update_job(j,metrics={'execution_state':os.environ['RECOVERY_FIXTURE_STATE']})
print(j,flush=True)
os._exit(23)
"""
    env = {
        **os.environ,
        "GERM_OUTPUT_DIR": str(tmp_path),
        "RECOVERY_FIXTURE_STATE": state,
        "PYTHONPATH": str(Path(__file__).parents[1]),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    result = subprocess.run(
        [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=10
    )
    assert result.returncode == 23
    identifier = result.stdout.strip()
    journal = JobJournal(tmp_path)
    rows = journal.reconcile("2026-10-08T00:00:00Z")
    assert rows[0]["job_id"] == identifier and rows[0]["metrics"]["automatic_replay"] is False


def test_terminal_legacy_receipt_remains_readable_without_replay(tmp_path, monkeypatch):
    storage = store(tmp_path, monkeypatch)
    identifier = "legacy-terminal"
    path = storage.job_receipt_path(identifier)
    path.parent.mkdir()
    path.write_text(
        json.dumps(
            {
                "contract": "germ/job-lifecycle/v0.1",
                "job_id": identifier,
                "status": "done",
                "mode": "text-to-audio",
                "created_at": "2026-10-08T00:00:00Z",
                "recorded_at": "2026-10-08T00:00:01Z",
                "memory_conditioning": {},
                "audio_files": [],
            }
        )
    )
    assert storage.get_job(identifier).metrics["legacy_terminal_receipt"]
    assert storage.get_job(identifier).metrics["receipt_ready"] is True
    assert storage.job_journal.get(identifier) is None


def test_public_request_identity_matches_lookup_bounds():
    from pydantic import ValidationError
    from server.schemas import JobSubmitRequest

    body = dict(mode="text-to-audio", request={"provider": "mock"})
    assert JobSubmitRequest(**body, request_id="a" * 100).request_id == "a" * 100
    for invalid in ("a" * 101, "colon:identity", "dot.identity", ""):
        with pytest.raises(ValidationError):
            JobSubmitRequest(**body, request_id=invalid)


def test_failed_settlement_write_does_not_leak_runner_capacity(tmp_path, monkeypatch):
    import threading

    storage = store(tmp_path, monkeypatch)
    runner = JobRunner(Settings(), storage)
    job = storage.new_job("text-to-audio", {})
    entered, release = threading.Event(), threading.Event()

    def work(cancel_event):
        entered.set()
        release.wait(2)

    runner.submit(job, work)
    assert entered.wait(1)
    with patch.object(storage, "update_job", side_effect=OSError("fixture disk failure")):
        release.set()
        assert runner.wait_for_settlement(2)
    assert runner.status()["outstanding"] == 0
    assert runner.status()["settlement_recording_failures"] == 1
    runner.shutdown(wait=True)


@pytest.mark.parametrize("status", ["done", "error", "cancelled"])
def test_direct_results_settle_once_and_legacy_terminals_recover(tmp_path, monkeypatch, status):
    from server.schemas import GenerationResult

    first = store(tmp_path, monkeypatch)
    direct = first.new_job("audio-import", {})
    first.record_result(GenerationResult(job_id=direct, status=status))
    assert first.get_job(direct).metrics["receipt_ready"]
    old = first.new_job("time-render", {})
    first.update_job(old, status=status)
    receipt = first.read_job_receipt(direct)
    for _ in range(2):
        next_store = store(tmp_path, monkeypatch)
        next_store.reconcile_interrupted_jobs()
        for identifier in (direct, old):
            job = next_store.get_job(identifier)
            assert job.status == status
            assert job.metrics["execution_state"] == "settled"
            assert job.metrics["receipt_ready"]
        assert next_store.read_job_receipt(direct) == receipt
        assert next_store.get_job(old).metrics["recovery_state"] == "result_committed"
        assert next_store.job_journal.reconcile("later") == []


def test_cancellation_request_remains_uncertain_and_receipt_is_retried(tmp_path, monkeypatch):
    first = store(tmp_path, monkeypatch)
    job = first.new_job("text-to-audio", {})
    first.request_job_cancellation(job)
    second = store(tmp_path, monkeypatch)
    with patch.object(second, "_write_json_atomic", side_effect=OSError("full disk")):
        second.reconcile_interrupted_jobs()
    assert not second.get_job(job).metrics["receipt_ready"]
    third = store(tmp_path, monkeypatch)
    third.reconcile_interrupted_jobs()
    retained = third.get_job(job)
    assert retained.status == "cancelled"
    assert retained.metrics["recovery_state"] == "execution_unknown"
    assert retained.metrics["receipt_ready"]
    assert not retained.metrics.get("lifecycle_receipt_error")
    assert third.read_job_receipt(job)["metrics"]["execution_state"] == "interrupted"


def test_crash_at_atomic_metadata_publication(tmp_path, monkeypatch):
    script = """from server.config import Settings
from server.storage import StorageManager
from server.providers.mock_provider import MockProvider
from server.schemas import GenerateRequest
import os
s=StorageManager(Settings())
j=s.new_job('text-to-audio',{'provider':'mock','batch_size':2})
s.update_job(j,metrics={'execution_state':'running'})
print(j,flush=True)
original=s._write_json_atomic
def publish(path, data):
    original(path, data)
    os._exit(23)
s._write_json_atomic=publish
MockProvider(s).generate(GenerateRequest(job_id=j, batch_size=2, duration=1))
"""
    env = {
        **os.environ,
        "GERM_OUTPUT_DIR": str(tmp_path),
        "PYTHONPATH": str(Path(__file__).parents[1]),
    }
    result = subprocess.run(
        [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=15
    )
    assert result.returncode == 23, result.stderr
    storage = store(tmp_path, monkeypatch)
    storage.reconcile_interrupted_jobs()
    job = storage.get_job(result.stdout.strip())
    assert job.status == "error" and job.metrics["automatic_replay"] is False
    assert len(job.audio_files) == len(job.metadata_files) == 1
    assert job.metrics["partial_batch"] == {"committed": 1, "requested": 2}
    metadata = json.loads(storage.resolve_path(job.metadata_files[0]).read_text())
    assert metadata["output_audio_path"] == job.audio_files[0]
    assert storage.resolve_path(job.audio_files[0]).is_file()
    assert storage.read_job_receipt(job.job_id)["audio_files"] == job.audio_files


@pytest.mark.parametrize("backend", ["mock", "stable_audio_python", "stable_audio_mlx"])
@pytest.mark.parametrize("failure", ["cancel", "metadata", "after_commit"])
def test_later_failure_preserves_batch_and_companions(tmp_path, monkeypatch, backend, failure):
    from types import SimpleNamespace

    from server.audio_io import write_sine_wav
    from server.providers.mock_provider import MockProvider
    from server.providers.stable_audio_mlx_provider import StableAudioMLXProvider
    from server.providers.stable_audio_python_provider import StableAudioPythonProvider
    from server.routes import _utils
    from server.schemas import GenerateRequest

    storage = store(tmp_path, monkeypatch)
    monkeypatch.setattr(_utils, "storage", storage)
    if backend == "mock":
        provider = MockProvider(storage)
        model = "mock-sine"
    elif backend == "stable_audio_mlx":
        provider = StableAudioMLXProvider(storage, storage.settings)
        model = "sm-sfx"
        monkeypatch.setattr(provider, "is_available", lambda: True)
        monkeypatch.setattr(provider, "_bundle_ready", lambda *a, **kw: True)
        monkeypatch.setattr(provider, "_build_command", lambda req, path, seed: path)

        def fake_process(path, *, job_id):
            assert not provider.is_job_cancelled(job_id)
            write_sine_wav(path, duration=0.1)
            return dict(command="fixture", stdout="", stderr="", returncode=0, error=None)

        monkeypatch.setattr(provider, "_run_process", fake_process)
        monkeypatch.setattr(
            provider, "generate", lambda req: provider._run_reserved_sa3(req, "text-to-audio")
        )
    else:
        provider = StableAudioPythonProvider(storage)
        model = "small-music"
        provider.model = SimpleNamespace(generate=lambda **kwargs: [1, 2])
        provider.loaded_model_id = model
        monkeypatch.setattr(provider, "_select_batch", lambda a, i, **kw: a[i])
        monkeypatch.setitem(
            sys.modules,
            "torchaudio",
            SimpleNamespace(
                save=lambda path, _, rate: write_sine_wav(
                    Path(path), duration=0.1, sample_rate=rate
                )
            ),
        )
        monkeypatch.setattr(
            provider,
            "generate",
            lambda req: provider._generate_with_model_locked(req, "text-to-audio"),
        )
    monkeypatch.setattr(_utils.registry, "get", lambda _: provider)
    remembered = []

    def remember(**kwargs):
        remembered.append(kwargs["audio_path"])
        return {"akousma_id": "fixture"}

    monkeypatch.setattr("server.akousma_store.record_generation", remember)
    req = GenerateRequest(
        provider=backend, model=model, batch_size=3, seed=12, duration=1, remember_to_akousmata=True
    )
    job = storage.new_job("text-to-audio", req.model_dump())
    original = storage.write_metadata
    committed = []

    def inject(**kwargs):
        if kwargs["status"] == "done" and len(committed) == 1 and failure == "metadata":
            raise OSError("item two")
        data = original(**kwargs)
        if kwargs["status"] == "done":
            committed.append(data)
            if failure == "cancel":
                storage.request_job_cancellation(job)
            elif failure == "after_commit":
                raise OSError("after metadata")
        return data

    monkeypatch.setattr(storage, "write_metadata", inject)
    result = _utils.run_provider_method_with_existing_job(
        req, job_id=job, mode="text-to-audio", method_name="generate"
    )
    assert result.status == ("cancelled" if failure == "cancel" else "error")
    assert len(result.audio_files) == len(list(storage.audio_dir.glob("*.wav"))) == 1
    assert result.audio_files == storage.get_job(job).audio_files
    assert storage.get_job(job).metrics["partial_batch"] == {"requested": 3, "committed": 1}
    assert len(committed) == 1
    metadata = json.loads(storage.resolve_path(result.metadata_files[0]).read_text())
    assert metadata == committed[0]
    assert metadata["akousmata"]["akousma_id"] == "fixture"
    assert remembered == [storage.resolve_path(result.audio_files[0])] and remembered[0].is_file()
    assert metadata["status"] == "done" and metadata["output_audio_path"] == result.audio_files[0]
    if metadata["masa"]["status"] == "written":
        assert storage.resolve_path(metadata["masa"]["sidecar_path"]).is_file()
    recovered = store(tmp_path, monkeypatch)
    recovered.reconcile_interrupted_jobs()
    receipt = recovered.read_job_receipt(job)
    assert receipt["audio_files"] == result.audio_files
    assert receipt["metadata_files"] == result.metadata_files


def test_journal_capacity_warning_and_idempotent_lookup_at_limit(tmp_path, monkeypatch):
    storage = store(tmp_path, monkeypatch)
    monkeypatch.setattr("server.job_journal.MAX_ROWS", 10)
    assert not storage.job_journal.capacity()["near_capacity"]
    for i in range(9):
        storage.admit_job("test", {}, request_id=f"test-{i}")
    assert storage.job_journal.capacity()["near_capacity"]
    last = storage.new_job("test", {})
    with pytest.raises(ValueError, match="capacity"):
        storage.new_job("test", {})
    assert storage.get_job(last) is not None
    assert not storage.admit_job("test", {}, request_id="test-0")[1]


def test_cancellation_during_metadata_preparation_suppresses_companions(tmp_path, monkeypatch):
    from server.providers.mock_provider import MockProvider
    from server.schemas import GenerateRequest

    storage = store(tmp_path, monkeypatch)
    job = storage.new_job("text-to-audio", {})
    original = storage._lineage_metadata

    def cancel(**kwargs):
        storage.request_job_cancellation(job)
        return original(**kwargs)

    monkeypatch.setattr(storage, "_lineage_metadata", cancel)
    result = MockProvider(storage).generate(
        GenerateRequest(job_id=job, duration=1, remember_to_akousmata=True)
    )
    record = json.loads(storage.resolve_path(result.metadata_files[0]).read_bytes())
    assert storage.resolve_path(result.audio_files[0]).is_file()
    assert record["status"] == record["generation_lifecycle"]["output_status"] == "cancelled"
    assert record["masa"]["status"] == record["akousmata"]["status"] == "not_recorded"


def test_failed_encoder_never_publishes_incomplete_audio(tmp_path, monkeypatch):
    storage = store(tmp_path, monkeypatch)
    destination = storage.audio_dir / "partial.wav"
    with pytest.raises(OSError):
        with storage.staged_audio(destination) as stage:
            stage.write_bytes(b"RIFF")
            assert not destination.exists()
            raise OSError("short write")
    assert not stage.exists()
    assert not destination.exists()
