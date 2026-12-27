"""Opt-in integration against a separate, temporary Oída process and a real GERM route.

Run with GERM_TEST_OIDA_PYTHON=/path/to/oida/python in a checkout next to oida.
No existing daemon, personal library, recording, provider or model is used.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import tempfile
import time
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from server.audio_io import write_sine_wav
from server.main import app
from server.registry import settings

pytestmark = pytest.mark.skipif(
    not os.environ.get("GERM_TEST_OIDA_PYTHON") or os.name != "posix",
    reason="Requires a separate Oída environment",
)

_WORKSPACE = {"KHIPU_WORKSPACE_ID": "germ-integration", "KHIPU_WORKSPACE_GENERATION": "1"}
_SERVER = """
import socket, sys, uvicorn
from oida.server import create_app
app = create_app(profile='stub')
server = uvicorn.Server(uvicorn.Config(app, log_level='warning'))
server.run(sockets=[socket.socket(fileno=int(sys.argv[1]))])
"""


@contextmanager
def owner(root, monkeypatch):
    checkout = Path(__file__).resolve().parents[2] / "oida"
    assert (checkout / "oida/server.py").is_file()
    environment = {
        **_WORKSPACE,
        "PATH": os.environ["PATH"],
        "HOME": str(root),
        "TMPDIR": str(root),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHON_DOTENV_DISABLED": "1",
        "OIDA_DATA_DIR": str(root / "owner"),
        "OIDA_AUDIO_DIR": str(root / "audio"),
        "OIDA_TRIAL_DIR": str(root / "trial"),
        "AKOUSMATA_PATH": str(root / "library"),
        "LISTENINGSTACK_RESOURCE_DIR": str(root / "resources"),
    }
    for prefix in ("TELAR", "LISTENINGSTACK"):
        for field in ("ID", "GENERATION"):
            monkeypatch.delenv(f"{prefix}_WORKSPACE_{field}", raising=False)
    monkeypatch.setenv("AKOUSMATA_PATH", environment["AKOUSMATA_PATH"])
    for key, value in _WORKSPACE.items():
        monkeypatch.setenv(key, value)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        monkeypatch.setattr(settings, "oida_url", url)
        monkeypatch.setattr(settings, "oida_timeout_seconds", 15.0)
        process = subprocess.Popen(
            [os.environ["GERM_TEST_OIDA_PYTHON"], "-c", _SERVER, str(sock.fileno())],
            pass_fds=(sock.fileno(),),
            cwd=checkout,
            env=environment,
        )
    try:
        with httpx.Client(base_url=url, trust_env=False, timeout=10) as client:
            until = time.monotonic() + 30
            while True:
                assert process.poll() is None, "Oída exited before becoming ready"
                try:
                    identity = client.get("/owner/identity").raise_for_status().json()
                    assert identity["pid"] == process.pid
                    assert identity["workspace_id"] == _WORKSPACE["KHIPU_WORKSPACE_ID"]
                    client.headers.update(
                        {
                            "X-Khipu-Workspace": identity["workspace_id"],
                            "X-Khipu-Generation": identity["generation"],
                            "X-Khipu-Binding": identity["binding"],
                        }
                    )
                    break
                except httpx.ConnectError:
                    if time.monotonic() >= until:
                        raise
                    time.sleep(0.1)
            yield client
    finally:
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def _history(client):
    def read(path, key):
        return client.get(path).raise_for_status().json()[key]

    return {
        "prompts": read("/generation/history", "records"),
        "traces": read("/memory/export", "traces"),
        "recent": read("/background/history/export", "recent_events"),
        "library": read("/akousmata/records", "records"),
    }


def _check_saved(client, saved):
    history = _history(client)
    expected = {item["listening_event_id"] for item in saved}
    assert all(len(rows) == len(saved) for rows in history.values())
    assert {row["id"] for row in history["recent"]} == expected
    assert {row["listeningEventId"] for row in history["traces"]} == expected
    assert {row["event_id"] for row in history["library"]} == expected
    assert {row["akousma_id"] for row in history["library"]} == {
        item["akousma_id"] for item in saved
    }
    prompts = {row["id"]: row for row in history["prompts"]}
    for item in saved:
        prompt = prompts[item["generation_id"]]
        assert prompt["persistent"] is True
        assert prompt["prompt"] == item["prompt"]
        assert prompt["negative_prompt"] == item["negative_prompt"]
        assert prompt["source_event_id"] == item["listening_event_id"]
        if item["relisten_mode"] == "generation_relisten":
            old = prompts[item["source_generation_id"]]
            assert old["relisten"]["listening_event"]["id"] == item["listening_event_id"]


def _check_private_absence(root, private):
    for path in root.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        for marker in private:
            assert marker not in path.name
        with path.open("rb") as stream:
            previous = b""
            while chunk := stream.read(256 * 1024):
                content = previous + chunk
                for marker in private:
                    assert marker.encode() not in content, path.relative_to(root)
                previous = content[-256:]


def test_private_and_retained_round_trips_survive_restart(tmp_path, monkeypatch):
    key = uuid4().hex
    audio = settings.audio_dir / f"{key}.wav"
    metadata = settings.metadata_dir / f"{key}.json"
    write_sine_wav(audio, duration=1, amplitude=0.2)
    original = audio.read_bytes()
    metadata.write_text(json.dumps({"output_audio_path": str(audio), "sound_id": key}))
    request = {"audio_path": str(audio), "metadata_path": str(metadata)}
    excerpts = tmp_path / "excerpts"
    excerpts.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(excerpts))
    saved = []
    private = []
    with owner(tmp_path, monkeypatch) as oida, TestClient(app) as germ:
        _check_saved(oida, saved)
        # No matching workspace may be substituted, even on the same socket.
        with monkeypatch.context() as stale:
            stale.setenv("KHIPU_WORKSPACE_GENERATION", "2")
            rejected = germ.post("/listener/relisten", json={**request, "remember": True})
            assert rejected.status_code == 409
            _check_saved(oida, saved)
        for branch in ("direct", "generation", "excerpt"):
            for remember in (False, True):
                before = _history(oida)
                sidecar = metadata.read_bytes(), metadata.stat().st_mtime_ns
                marker = f"synthetic-{uuid4().hex}"
                payload = {**request, "negative_prompt": marker}
                if branch != "direct":
                    payload["prompt"] = marker
                if remember:
                    payload["remember"] = True
                if branch == "generation" and not remember:
                    payload.update(remember=True, privacy_mode="incognito")
                if branch == "excerpt":
                    payload.update(excerpt=[0.25, 0.75], route_preset="signal")
                result = germ.post("/listener/relisten", json=payload)
                assert result.status_code == 200, result.text
                item = result.json()
                assert item["negative_prompt"] == marker
                if branch == "direct":
                    assert item["prompt"].strip()
                else:
                    assert item["prompt"] == marker
                assert item["remembered"] == remember
                assert item["warnings"] == (
                    ["oida_retention_skipped_in_incognito"]
                    if payload.get("privacy_mode") == "incognito"
                    else []
                )
                reading = item["listening_result"]
                assert reading["event_id"] == item["listening_event_id"]
                assert reading["privacy_mode"] == ("session" if remember else "incognito")
                if branch == "generation":
                    assert item["relisten_mode"] == "generation_relisten"
                    assert item["source_generation_id"] == saved[0]["generation_id"]
                    assert item["route_comparison"]["current_event_id"] == reading["event_id"]
                else:
                    assert item["relisten_mode"] == "gateway_listen"
                if branch == "excerpt":
                    excerpt = reading["requested_selection"]["excerpt"]
                    assert (excerpt["start_seconds"], excerpt["end_seconds"]) == (0.25, 0.75)
                    assert excerpt["sha256"] != sha256(original).hexdigest()
                    assert reading["raw_audio_policy"] == "not_stored"
                    assert not list(excerpts.iterdir())
                assert audio.read_bytes() == original
                if remember:
                    assert item["akousma_id"]
                    record = (
                        germ.get("/akousma/record/" + item["akousma_id"]).raise_for_status().json()
                    )
                    assert record["akousma_id"] == item["akousma_id"]
                    assert (
                        record["listening"]["oida.listen"]["payload"]["event_id"]
                        == reading["event_id"]
                    )
                    saved.append(item)
                    link = json.loads(metadata.read_bytes())["extensions"]["germ.relisten"]
                    assert link["latest"]["akousma_id"] == item["akousma_id"]
                    assert link["latest"]["output_sha256"] == sha256(original).hexdigest()
                    assert [row["event_id"] for row in link["history"]] == [
                        entry["listening_event_id"] for entry in saved
                    ]
                else:
                    assert item["akousma_id"] is None
                    assert (metadata.read_bytes(), metadata.stat().st_mtime_ns) == sidecar
                    assert _history(oida) == before
                    private.extend((marker, item["listening_event_id"], item["generation_id"]))
                _check_saved(oida, saved)

        # The owner can veto a requested save after a prior successful save.
        # A refusal must leave both the previous generation and GERM link intact.
        before = _history(oida)
        sidecar = metadata.read_bytes()
        oida.put(
            "/covenant",
            json={
                "name": "private-room",
                "text": "# private room\n## rules\n- do not retain: memory\n",
                "activate": True,
            },
        ).raise_for_status()
        blocked = germ.post("/listener/relisten", json={**request, "remember": True})
        assert blocked.status_code == 423, blocked.text
        oida.post("/covenant/activate", json={"name": None}).raise_for_status()
        assert _history(oida) == before
        assert metadata.read_bytes() == sidecar

    _check_private_absence(tmp_path, private)
    _check_private_absence(settings.output_root, private)
    with owner(tmp_path, monkeypatch) as restarted:
        _check_saved(restarted, saved)
    _check_private_absence(tmp_path, private)
