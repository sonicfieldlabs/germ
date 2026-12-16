"""Exercise the owner boundary without credentials, dialogs or network requests."""

import hashlib
import io
import json
import time
import threading
from uuid import uuid4
import pytest
import numpy as np
import soundfile as sf
from fastapi.testclient import TestClient
from server.main import app
from server.generation import hosted as h
from server.providers import elevenlabs as api
from server.registry import storage
from server.job_journal import JobJournal


@pytest.fixture
def host(monkeypatch):
    client = TestClient(app)
    monkeypatch.setenv("GERM_ENABLE_ELEVENLABS", "1")
    monkeypatch.setenv("ELEVENLABS_API_KEY", "sentinel")
    monkeypatch.setenv("KHIPU_WORKSPACE_ID", "workspace-a")
    monkeypatch.setenv("KHIPU_WORKSPACE_GENERATION", "gen1")
    monkeypatch.setattr(h, "native", lambda op, data=b"": b"" if op == "review" else None)
    monkeypatch.setattr(api, "post", lambda *a: pytest.fail("unexpected dispatch"))
    h._grants.clear()
    return client, dict(
        request_id=uuid4().hex,
        provider="elevenlabs",
        model=h.SFX,
        duration=1,
        prompt="Glass clicks",
    )


def review(client, fields):
    return client.post("/external/elevenlabs/review", json=fields)


def queue(client, fields):
    req = dict(fields)
    return client.post(
        "/jobs/submit",
        json=dict(mode="text-to-audio", request_id=req.pop("request_id"), request=req),
    )


def workspace(client, fields):
    req = dict(fields)
    req.pop("provider")
    req.update(mode="prompt", model="eleven-sfx")
    return client.post("/workspace/render", json=req)


def direct(client, fields):
    return client.post("/generate", json=fields)


def wait(job):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        j = storage.get_job(job)
        if j.metrics.get("receipt_ready"):
            return j
        time.sleep(0.02)
    raise AssertionError(j)


@pytest.mark.parametrize("submit", [queue, workspace, direct])
def test_one_grant(host, monkeypatch, submit):
    client, fields = host
    if submit == queue:
        fields.update(model=h.MUSIC, duration=3)
    assert submit(client, fields).status_code == 403
    assert submit(client, {**fields, "confirmed": True}).status_code == 422
    assert review(client, fields).status_code == 200
    dst = io.BytesIO()
    sf.write(dst, np.sin(np.arange(fields["duration"] * 44100) * 0.05) * 0.2, 44100, format="MP3")
    calls = []

    def send(wire, key, stop):
        calls.append(wire)
        return 200, dst.getvalue()

    monkeypatch.setattr(api, "post", send)
    response = submit(client, fields)
    assert response.status_code == 200, response.text
    ticket = response.json()
    j = wait((ticket["jobs"][0] if submit == workspace else ticket)["job_id"])
    assert j.status == "done", j.error
    metadata = json.loads(storage.resolve_path(j.metadata_files[0]).read_text())
    assert metadata["hosted"]["parent_sha256"] == hashlib.sha256(dst.getvalue()).hexdigest()
    assert "sentinel" not in json.dumps([metadata, j.model_dump(), calls])
    assert calls == [h.Intent(**fields).wire()]
    assert queue(client, fields).status_code == 409
    assert review(client, fields).status_code == 409
    assert client.get("/jobs/requests/" + fields["request_id"]).json()["automatic_replay"] is False
    assert len(calls) == 1


@pytest.mark.parametrize(
    "change",
    [
        dict(duration=2),
        dict(prompt="different"),
        dict(request_id="other"),
        dict(model=h.MUSIC, duration=3),
        dict(output_format="wav"),
    ],
)
def test_exact(host, change):
    client, fields = host
    assert review(client, fields).is_success
    assert queue(client, fields | change).status_code in (403, 422)


def test_grants_and_status(host, monkeypatch):
    client, f = host
    monkeypatch.delenv("GERM_ENABLE_ELEVENLABS")
    assert review(client, f).status_code == 403
    monkeypatch.setenv("GERM_ENABLE_ELEVENLABS", "1")
    monkeypatch.delenv("ELEVENLABS_API_KEY")
    assert review(client, f).status_code == 503
    monkeypatch.setenv("ELEVENLABS_API_KEY", "sentinel")
    assert "sentinel" not in client.get("/external/elevenlabs/status").text
    assert review(client, f).is_success
    monkeypatch.setenv("KHIPU_WORKSPACE_GENERATION", "gen2")
    assert queue(client, f).status_code == 403
    assert review(client, f).is_success
    h._grants[f["request_id"]] = (h.Intent(**f).binding(), time.monotonic() - 1)
    assert queue(client, f).status_code == 403
    monkeypatch.setattr(h, "native", lambda *a: None)
    assert review(client, f).status_code == 403


@pytest.mark.parametrize(
    "status,state",
    [
        (429, "rate_limited"),
        (403, "refused"),
        (500, "unknown"),
        (None, "unknown"),
        (200, "response_received"),
    ],
)
def test_no_retry(host, monkeypatch, status, state):
    c, f = host
    calls = []

    def send(*args):
        calls.append(1)
        if not status:
            raise TimeoutError("sentinel")
        return status, b"invalid audio"

    monkeypatch.setattr(api, "post", send)
    assert review(c, f).is_success
    j = wait(queue(c, f).json()["job_id"])
    assert j.status == "error" and not j.audio_files and "sentinel" not in j.model_dump_json()
    assert j.metrics["remote_outcome"] == state
    assert queue(c, f).status_code == 409 and calls == [1]


def test_cancel_and_crash(host, monkeypatch, tmp_path):
    c, f = host
    started = threading.Event()

    def block(wire, key, cancel):
        started.set()
        end = time.monotonic() + 4
        while not cancel() and time.monotonic() < end:
            time.sleep(0.01)
        raise TimeoutError

    monkeypatch.setattr(api, "post", block)
    assert review(c, f).is_success
    job = queue(c, f).json()["job_id"]
    assert started.wait(3)
    assert c.post("/jobs/" + job + "/cancel").is_success
    j = wait(job)
    assert (
        j.status == "cancelled"
        and j.metrics["possible_charge"]
        and not j.metrics["remote_cancel_confirmed"]
    )
    row = j.model_dump()
    row.update(
        status="running",
        metrics=dict(execution_state="running", remote_outcome="unknown", possible_charge=True),
    )
    journal = JobJournal(tmp_path)
    journal.admit(row, "restart")
    restarted = JobJournal(tmp_path)
    restarted.reconcile("now", lambda *a: None)
    metrics = restarted.lookup_request("restart")["metrics"]
    assert (
        metrics["possible_charge"]
        and metrics["remote_outcome"] == "unknown"
        and not metrics["automatic_replay"]
    )
