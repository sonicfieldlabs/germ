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
    assert client.get("/process/results/" + req["request_id"]).status_code == 404
