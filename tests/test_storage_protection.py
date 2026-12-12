import json

import httpx
import pytest
from fastapi.testclient import TestClient

from clients.python_client import GermClient
from server.config import Settings
from server.main import app
from server.routes import strains
from server.storage import StorageManager
from server.strains import StrainRegistry


client = TestClient(app)


@pytest.fixture
def strain_store(tmp_path, monkeypatch):
    monkeypatch.setenv("GERM_OUTPUT_DIR", str(tmp_path))
    registry = StrainRegistry(StorageManager(Settings()))
    monkeypatch.setattr(strains, "strain_registry", registry)
    return registry


@pytest.mark.parametrize(
    "bad",
    [
        b"{",
        b"null",
        b'{"strains":{}}',
        b'{"strains":[{"name":"valid","id":"one"},{}]}',
        b'[{"id":"dup","name":"a"},{"id":"dup","name":"b"}]',
        b"\xff",
    ],
)
def test_strain_damage_cannot_be_overwritten(strain_store, bad):
    original = client.post("/strains", json={"name": "wind"}).json()
    assert client.post("/strains", json={"name": "snow"}).is_success
    path = strain_store.registry_path
    path.write_bytes(bad)
    for response in (
        client.get("/strains"),
        client.post("/strains", json={"name": "erase"}),
        client.delete("/strains/" + original["id"]),
        client.post("/strains/load", json={"provider": "mock", "strain_ids": [original["id"]]}),
    ):
        assert response.status_code == 409, response.text
        assert path.read_bytes() == bad
    recovered = client.post("/strains/recover")
    assert recovered.json()["strains"] == [original]
    assert [p.read_bytes() for p in path.parent.glob("strains.damaged.*")] == [bad]
    assert client.post("/strains/recover").status_code == 409
    assert client.get("/strains").json() == recovered.json()


def test_recovery_refuses_unsafe_or_invalid_backup(strain_store, monkeypatch):
    monkeypatch.setattr("server.strains.MAX_STRAIN_REGISTRY_BYTES", 100)
    path = strain_store.registry_path
    path.write_bytes(b" " * 101)
    strain_store.backup_path.write_text("invalid")
    assert client.post("/strains/recover").status_code == 409
    assert path.stat().st_size == 101
    path.unlink()
    strain_store.backup_path.write_text("[]")
    path.symlink_to(strain_store.backup_path)
    assert client.get("/strains").status_code == 409
    assert client.post("/strains/recover").status_code == 409
    assert path.is_symlink()


@pytest.mark.parametrize("mode", ["workspace", "legacy"])
def test_client_pins_binding_and_never_retries_a_rejected_mutation(mode):
    seen = []

    def handle(request):
        seen.append(request.url.path)
        if request.method == "GET":
            return httpx.Response(
                200,
                json=dict(
                    owner="germ",
                    mode=mode,
                    workspace_id="scope",
                    generation="one",
                    binding="token",
                ),
            )
        expected = {"workspace": "scope", "generation": "one", "binding": "token"}
        for key, value in expected.items():
            assert request.headers.get("X-Khipu-" + key) == (value if mode == "workspace" else None)
        return httpx.Response(409 if len(seen) == 3 else 200, json={})

    with GermClient() as germ:
        germ.client.close()
        germ.client = httpx.Client(transport=httpx.MockTransport(handle))
        germ.generate("wind")
        with pytest.raises(httpx.HTTPStatusError):
            germ.submit_job("text-to-audio", {"prompt": "wind"})
    assert seen == ["/owner/identity", "/generate", "/jobs/submit"]


def test_stale_workspace_client_cannot_write_to_legacy_daemon():
    assert (
        client.post(
            "/strains",
            json={"name": "stale"},
            headers={
                "X-Khipu-Workspace": "other",
                "X-Khipu-Generation": "1",
                "X-Khipu-Binding": "old",
            },
        ).status_code
        == 409
    )


@pytest.mark.parametrize("group", ["processing", "performances"])
def test_group_is_immutable_even_in_a_mixed_delete(group):
    from uuid import uuid4

    from server.registry import storage
    from server.routes.library import library_items

    name = uuid4().hex
    folder = storage.settings.output_root / group / name
    folder.mkdir(parents=True)
    target = folder / "take.wav"
    target.write_bytes(b"retained")
    locator = storage.relative_path(target)
    metadata = target.with_suffix(".json")
    metadata.write_text(json.dumps({"sound_id": name, "output_audio_path": locator}))
    (folder / "result.json").write_text(
        json.dumps(
            {
                "status": "done",
                "outputs": [{"file": "take.wav"}],
            }
        )
    )
    sidecar = folder / "take.masa.json"
    sidecar.write_text("{}")
    old = {p: p.read_bytes() for p in folder.iterdir()}
    storage.touch_library()
    item = next(row for row in library_items() if row.get("id") == name)
    assert item["retained_group"] == group
    ordinary = storage.audio_dir / (name + ".wav")
    ordinary.write_bytes(b"other")
    ref = {"audio_path": locator, "metadata_path": storage.relative_path(metadata)}
    assert client.post("/files/rename", json={**ref, "new_stem": "other"}).status_code == 409
    assert (
        client.post(
            "/files/delete",
            json={
                "items": [
                    {"audio_path": storage.relative_path(ordinary)},
                    ref,
                ]
            },
        ).status_code
        == 409
    )
    assert (
        client.post(
            "/audio-tools/operate",
            json={
                "operation": "metadata",
                "input_audio_path": locator,
                "tags": ["test"],
            },
        ).status_code
        == 409
    )
    assert ordinary.read_bytes() == b"other"
    assert {p: p.read_bytes() for p in folder.iterdir()} == old


def test_generated_rename_updates_references_across_restart_without_rewriting_evidence(
    monkeypatch, tmp_path
):
    from uuid import uuid4

    from server.agent_sounds import package
    from server.providers.mock_provider import MockProvider
    from server.registry import storage
    from server.routes import sessions
    from server.schemas import GenerateRequest

    monkeypatch.setattr(storage.settings, "session_dir", tmp_path)
    result = MockProvider(storage).generate(GenerateRequest(duration=1, batch_size=2, seed=42))
    audio, metadata = result.audio_files[1], result.metadata_files[1]
    evidence = storage.job_receipt_path(result.job_id).read_bytes()
    record = json.loads(storage.resolve_path(metadata).read_bytes())
    graph = {
        "assets": [{"id": "a", "audioPath": audio, "metadataPath": metadata, "metadata": record}],
        "nodes": [{"id": "sound", "type": "sound", "assetId": "a"}],
        "candidates": [{"assetId": "a", "audioPath": audio}],
    }
    assert client.post("/sessions", json={"name": "before", "graph": graph}).is_success
    rev = client.put("/sessions/current", json={"expected_revision": "0", "graph": graph}).json()[
        "revision"
    ]
    for _ in range(2):
        response = client.post(
            "/files/rename",
            json={
                "audio_path": audio,
                "metadata_path": metadata,
                "new_stem": "renamed_" + uuid4().hex,
            },
        )
        assert response.is_success, response.text
        audio, metadata = response.json()["audio_path"], response.json()["metadata_path"]
    after = StorageManager(storage.settings)
    monkeypatch.setattr(sessions, "storage", after)
    assert after.job_receipt_path(result.job_id).read_bytes() == evidence
    receipt = after.read_job_receipt(result.job_id)
    assert receipt["recorded_paths"]["audio_files"] == result.audio_files
    assert receipt["audio_files"] == [result.audio_files[0], audio]
    assert receipt["metadata_files"] == after.get_job(result.job_id).metadata_files
    for name in ["current", "before"]:
        loaded = client.get("/sessions/" + name).json()
        if name == "current":
            assert loaded["revision"] == rev
        asset = loaded["graph"]["assets"][0]
        assert asset["metadataPath"] == metadata
        assert asset["audioPath"] == loaded["graph"]["candidates"][0]["audioPath"] == audio
        assert asset["metadata"]["sound_id"] == record["sound_id"]
    assert package([metadata], ["PCM16-WAV"])["archive"]


def test_journal_relocation_failure_rolls_back_files(monkeypatch):
    from uuid import uuid4

    from server.providers.mock_provider import MockProvider
    from server.registry import storage
    from server.schemas import GenerateRequest

    result = MockProvider(storage).generate(GenerateRequest(duration=1))
    audio, metadata = result.audio_files[0], result.metadata_files[0]
    record = json.loads(storage.resolve_path(metadata).read_bytes())
    originals = {
        storage.resolve_path(path): storage.resolve_path(path).read_bytes()
        for path in [audio, metadata, record["masa"]["sidecar_path"]]
    }

    def refuse(_):
        raise OSError("journal unavailable")

    monkeypatch.setattr(storage.job_journal, "save", refuse)
    response = client.post(
        "/files/rename",
        json={
            "audio_path": audio,
            "metadata_path": metadata,
            "new_stem": "failed_" + uuid4().hex,
        },
    )
    assert response.status_code == 500
    assert {path: path.read_bytes() for path in originals} == originals
    assert storage.get_job(result.job_id).audio_files == [audio]
