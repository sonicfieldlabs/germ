import hashlib

from fastapi.testclient import TestClient

from server.main import app
from server.registry import settings, storage
from server.routes import library


def test_deep_job_sound_lineage_pagination_and_current_visibility(tmp_path, monkeypatch):
    client = TestClient(app)
    root = tmp_path.resolve()
    path = root / "out.wav"
    path.write_bytes(b"fixture")
    monkeypatch.setattr(settings, "library_audio_roots", [root])
    rows = [
        dict(
            id=str(i),
            sound_id=str(i),
            title=f"sound {i}",
            audio_file=str(root / f"{i}.wav"),
            audio_exists=True,
            parents=[],
        )
        for i in range(5001)
    ]
    rows[-1].update(audio_file=str(path), provider="synthesis", parents=["0"])
    monkeypatch.setattr(library, "_build_library_items", lambda: rows)
    monkeypatch.setattr(library, "_library_cache", dict(built_signature=None, items=None))
    monkeypatch.setattr(library, "_cached_output_signature_unlocked", lambda: (1, "a"))
    monkeypatch.setattr(storage, "get_job", lambda jid: dict(audio_files=[str(path)]))
    page = client.get("/workspace/library?limit=1").json()
    assert page["total_count"] == 5001 and page["items"][0]["children"] == ["5000"]
    tail = client.get(
        "/workspace/library", params=dict(offset=5000, revision=page["revision"])
    ).json()
    key = hashlib.sha256(b"5000").hexdigest()
    assert tail["items"][0]["key"] == key
    for selector in [
        dict(key=key),
        dict(sound_id="5000"),
        dict(parent="0"),
        dict(text="sound 5000", kind="generated"),
    ]:
        assert client.get("/workspace/library", params=selector).json()["items"] == tail["items"]
    assert client.get("/workspace/jobs/test/sounds").json()["items"] == tail["items"]
    assert client.get("/workspace/library", params=dict(known_revision=page["revision"])).json()[
        "unchanged"
    ]
    monkeypatch.setattr(
        library, "_permitted_items", lambda items: [i for i in items if i["sound_id"] != "5000"]
    )
    assert (
        client.get(
            "/workspace/library", params=dict(offset=1, revision=page["revision"])
        ).status_code
        == 409
    )
    assert not client.get("/workspace/jobs/test/sounds").json()["items"]
    assert not client.get("/workspace/library?parent=0").json()["items"]
    assert (
        client.get(
            "/workspace/library/acoustic", headers={"origin": "http://testserver"}
        ).status_code
        == 403
    )


def test_verified_digest_lookup_is_lazy_and_rechecks_selected_content(tmp_path, monkeypatch):
    import wave

    root = tmp_path.resolve()
    path = root / "one.wav"

    def write(value):
        with wave.open(str(path), "wb") as stream:
            stream.setparams((1, 2, 8000, 0, "NONE", ""))
            stream.writeframes(bytes([value]) * 160)

    write(0)
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    monkeypatch.setattr(settings, "library_audio_roots", [root])
    rows = [
        dict(
            id="one",
            sound_id="one",
            title="test",
            audio_file=str(path),
            audio_exists=True,
            parents=[],
        )
    ]
    monkeypatch.setattr(library, "_build_library_items", lambda: rows)
    monkeypatch.setattr(library, "_library_cache", dict(built_signature=None, items=None))
    monkeypatch.setattr(library, "_digest_index", {})
    revision = [1]
    monkeypatch.setattr(library, "_cached_output_signature_unlocked", lambda: (revision[0], "test"))
    client = TestClient(app)
    before = library._read_audio.cache_info().misses
    assert client.get("/workspace/library").json()["count"] == 1
    assert library._read_audio.cache_info().misses == before
    for _ in range(2):
        assert (
            client.get("/workspace/library?sha256=" + sha).json()["items"][0]["sound_id"] == "one"
        )
    assert library._read_audio.cache_info().misses == before + 1
    write(1)
    assert not client.get("/workspace/library?sha256=" + sha).json()["items"]
    revision[0] += 1
    assert (
        client.get(
            "/workspace/library?sha256=" + hashlib.sha256(path.read_bytes()).hexdigest()
        ).json()["count"]
        == 1
    )
