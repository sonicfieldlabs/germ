import json
from uuid import uuid4
import numpy as np
import soundfile as sf
import pytest
from fastapi.testclient import TestClient
from server.main import app
from server import harvest
from server.registry import settings, storage

client = TestClient(app, base_url="http://127.0.0.1")


@pytest.fixture
def request_data():
    storage.ensure_dirs()
    uid = uuid4().hex
    path = settings.upload_dir / (uid + ".wav")
    sf.write(path, np.sin(np.arange(31 * 32000) * 0.03) * 0.2, 32000)
    return dict(
        request_id=uid,
        source=str(path),
        sha256=harvest.file_digest(path),
        grant="derive-and-retain",
        start=1,
        seconds=30,
        prompt="water",
    )


@pytest.mark.parametrize(
    "operation,count", [("harvest", 2), ("stems", 2), ("stems", 4), ("stems", 6), ("enhance", 1)]
)
def test_group_recovery_lineage_and_library(request_data, operation, count):
    from server.routes.library import library_items

    data = {**request_data, "count": max(count, 2)}
    if operation == "harvest":
        data["anchors"] = [["+", 0, 2], ["-", 5, 7]]
    response = client.post("/process/" + operation, json=data)
    assert response.status_code == 200, response.text
    group = response.json()
    print(operation, count, group["peak_mib"])
    assert len(group["outputs"]) == count and group["peak_mib"] < 24576
    assert str(settings.output_root) not in response.text
    assert client.post("/process/" + operation, json=data).json() == group
    assert client.get("/process/results/" + group["id"]).json() == group
    assert client.post("/process/" + operation, json={**data, "seconds": 20}).status_code == 409
    ids = {i["sound_id"] for i in library_items()}
    for output in group["outputs"]:
        assert output["sound_id"] in ids
        path = settings.output_root / output["file"]
        assert output["sha256"] == harvest.file_digest(path)
        assert output["parents"] == ["sha256:" + data["sha256"]]
        assert output["time_map"]["source_start_frame"] == 32000
        record = json.loads(path.with_suffix(".masa.json").read_text())
        import os

        if os.getenv("GERM_TEST_MASA_VALIDATOR"):
            from pathlib import Path
            import tempfile

            with tempfile.TemporaryDirectory() as work:
                harvest.validate(
                    "record", record, Path(os.environ["GERM_TEST_MASA_VALIDATOR"]), Path(work)
                )
        assert record["history"]["events"][0]["operationType"] == "matter.derive"
        assert str(settings.output_root) not in json.dumps(record)
    if operation == "harvest":
        reconstructed = sum(sf.read(settings.output_root / i["file"])[0] for i in group["outputs"])
        np.testing.assert_array_equal(reconstructed, sf.read(data["source"])[0][32000:])


def test_cancel_at_publication_and_refusal(request_data, monkeypatch):
    req = request_data
    assert client.post("/process/harvest", json={**req, "sha256": "0" * 64}).status_code == 409
    assert client.post("/process/harvest", json={**req, "grant": "read"}).status_code == 422
    assert (
        client.post("/process/harvest", json={**req, "anchors": [["+", 1, 33]]}).status_code == 422
    )
    assert (
        client.post("/process/harvest", json={**req, "model": "sam-audio-large"}).status_code == 422
    )
    original = harvest.check_source

    def cancel(path, data):
        original(path, data)
        if (harvest.settings.scratch_dir).exists() and list(
            harvest.settings.scratch_dir.glob("*/commit/result.json")
        ):
            assert harvest.cancel_group(data.request_id)["status"] == "cancelling"

    monkeypatch.setattr(harvest, "check_source", cancel)
    response = client.post("/process/harvest", json=req)
    assert response.json()["status"] == "cancelled"
    assert client.get("/process/results/" + req["request_id"]).json() == response.json()
    assert not harvest.group_path(req["request_id"]).exists()
    assert client.post("/process/harvest", json=req).json() == response.json()


def test_failed_and_interrupted_groups_are_never_implicitly_retried(request_data, monkeypatch):
    calls = []

    def fail(*args):
        calls.append(True)
        raise RuntimeError("private worker message")

    monkeypatch.setattr(harvest, "run_worker", fail)
    identifier = request_data["request_id"]
    assert client.post("/process/harvest", json=request_data).status_code == 422
    failed = client.get("/process/results/" + identifier).json()
    assert failed["status"] == "failed" and failed["outputs"] == []
    assert "private" not in str(failed) and request_data["source"] not in str(failed)
    assert client.post("/process/harvest", json=request_data).json() == failed
    storage.write_json_atomic(harvest.lifecycle_path(identifier), dict(failed, status="running"))
    assert client.post("/process/harvest", json=request_data).json()["status"] == "needs_review"
    assert calls == [True]


def test_child_request_ids_fit_job_schema():
    from pydantic import ValidationError
    from server.routes.workspace import Render

    assert len(Render(mode="prompt", request_id="x" * 98).request_id + "-0") == 100
    with pytest.raises(ValidationError):
        Render(mode="prompt", request_id="x" * 99)


def test_processing_pins_library_sound_revision_and_output_bytes(request_data):
    from server.routes.library import library_items, library_key
    from pathlib import Path

    storage.touch_library()
    item = next(i for i in library_items() if i.get("audio_file") and
                (settings.project_root/i["audio_file"]).resolve() == Path(request_data["source"]).resolve())
    data = dict(request_data, source_key=library_key(item), expected_revision="stale")
    assert client.post("/process/harvest",json=data).status_code==409
    data.update(expected_revision="fixture-v1",request_id=uuid4().hex)
    result = client.post("/process/harvest",json=data)
    assert result.status_code==200, result.text
    group = result.json()
    output = group["outputs"][0]
    assert output["parents"]==["sha256:"+data["sha256"],item["sound_id"]]
    row = client.get("/workspace/library", params={"sound_id":output["sound_id"]}).json()["items"][0]
    assert row["retained"]["request_id"]==group["id"]
    path = settings.output_root/output["file"]
    path.write_bytes(path.read_bytes()+b"change")
    assert client.get("/library/audio/"+row["key"]+"/resolve").status_code==409
