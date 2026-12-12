import json

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from server import library_index
from server.main import app
from server.performance import PerformanceMonitor
from server.registry import settings
from server.routes import library, workspace


def test_incremental_scan_and_reconciliation(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    for name in ("left", "right"):
        (root / name).mkdir()
        (root / name / "tone.wav").touch()
    index = library_index.LibraryIndex({".wav"})
    scans = []
    scan = library_index._scan

    def track(path, *args):
        scans.append(path)
        return scan(path, *args)

    monkeypatch.setattr(library_index, "_scan", track)
    first = index.refresh((root,), root / "scratch")
    scans.clear()
    assert index.refresh((root,), root / "scratch") == first
    assert scans == []
    left = root / "left"
    (left / "extra.wav").touch()
    assert index.refresh((root,), root / "scratch") != first
    assert scans == [left]
    scans.clear()
    (left / "tone.wav").write_bytes(b"changed")
    index._next_check = -1
    before = index.refresh((root,), root / "scratch")
    index._pending.result(timeout=3)
    assert index.refresh((root,), root / "scratch") != before
    assert scans == [left]
    # A dropped root must not leave the old index or a pending snapshot active.
    index.refresh((), root / "scratch")
    assert not index.files and not index.directories


def test_capture_edit_and_library_removal(monkeypatch, tmp_path):
    index = library_index.LibraryIndex(library.AUDIO_EXTENSIONS)
    monkeypatch.setattr(library, "_inventory", index)
    root = tmp_path.resolve() / "external"
    monkeypatch.setattr(settings, "library_audio_roots", [root])
    assert not any(row.get("read_only") for row in library.library_items())
    root.mkdir()
    audio = root / "voice.wav"
    audio.touch()
    sidecar = root / "voice.wav.json"

    def write(label):
        sidecar.write_text(json.dumps({"contract": "oida/library-capture/v1", "label": label}))

    write("One")
    (item,) = [row for row in library.library_items() if row.get("read_only")]
    assert item["title"] == "One"
    write("Two")
    index._next_check = -1
    library.library_items()
    index._pending.result(timeout=3)
    key = library.library_key(item)
    assert library.resolve_library_audio(key)[0]["title"] == "Two"
    audio.unlink()
    audio.symlink_to(sidecar)
    with pytest.raises(HTTPException) as error:
        library.resolve_library_audio(key)
    assert error.value.status_code == 404


def test_page_keeps_links_and_telemetry_omits_sound_ids(monkeypatch):
    rows = [
        dict(sound_id=str(i), audio_file="x.wav", audio_exists=True, parents=[str(i - 1)])
        for i in range(3)
    ]
    monkeypatch.setattr(workspace, "library_items", lambda: rows)
    client = TestClient(app)
    page = client.get("/workspace/library?offset=1&limit=1").json()
    assert page["count"] == 1 and page["total_count"] == 3
    assert page["items"][0]["children"] == ["2"]
    key = "a" * 64
    client.post("/playback-session", headers={"origin": "http://testserver"})
    assert client.get("/library/audio/" + key).status_code == 404
    events = client.get("/performance").json()
    assert key not in str(events)
    assert any(row["route"] == "GET /library/audio/{key}" for row in events["summary"])


def test_latency_percentiles_are_nearest_rank_and_bounded():
    monitor = PerformanceMonitor(max_events=100)
    for ms in range(101):
        monitor.record(dict(path="/health", method="GET", status_code=200, duration_ms=ms))
    (bucket,) = monitor.snapshot()["summary"]
    assert [bucket[k] for k in ("count", "p50_ms", "p95_ms", "p99_ms")] == [100, 50, 95, 99]


def test_automatic_preview_guard_preserves_range_playback(monkeypatch, tmp_path):
    from types import SimpleNamespace

    import soundfile as sf

    from server.audio_io import write_sine_wav
    from server.routes.files import serve_output_file

    monkeypatch.setattr(settings, "output_root", tmp_path.resolve())
    path = tmp_path.resolve() / "preview.wav"
    write_sine_wav(path, duration=0.1)
    assert serve_output_file(str(path), preview_rate=48000).path == path
    monkeypatch.setattr(
        sf, "info", lambda _: SimpleNamespace(frames=48000 * 3600, samplerate=48000, channels=2)
    )
    with pytest.raises(HTTPException) as error:
        serve_output_file(str(path), preview_rate=48000)
    assert error.value.status_code == 413
    assert serve_output_file(str(path)).path == path
    monkeypatch.setattr(
        sf, "info", lambda _: SimpleNamespace(frames=44100 * 60, samplerate=44100, channels=2)
    )
    with pytest.raises(HTTPException):
        serve_output_file(str(path), preview_rate=96000)


def test_metadata_size_tracks_audio_and_wavetable_replacements(monkeypatch, tmp_path):
    root = tmp_path.resolve()
    monkeypatch.setattr(settings, "output_root", root)
    monkeypatch.setattr(settings, "library_audio_roots", [])
    index = library_index.LibraryIndex(library.AUDIO_EXTENSIONS)
    monkeypatch.setattr(library, "_inventory", index)
    for name in ("metadata_dir", "wavetable_metadata_dir", "wavetable_data_dir"):
        directory = root / name
        directory.mkdir()
        monkeypatch.setattr(settings, name, directory)
    audio = root / "generated.wav"
    table = settings.wavetable_data_dir / "sample.gwt.bin"
    (settings.metadata_dir / "generated.json").write_text(
        json.dumps({"sound_id": "tone", "absolute_output_audio_path": str(audio)})
    )
    (settings.wavetable_metadata_dir / "sample.json").write_text(
        json.dumps({"id": "sample", "type": "germ_wavetable", "data_path": str(table)})
    )
    audio.write_bytes(b"one")
    table.write_bytes(b"two")

    def sizes():
        return {row["sound_id"]: row["file_size"] for row in library.library_items()}

    assert sizes() == {"tone": 3, "sample": 3}
    audio.write_bytes(b"bigger")
    table.write_bytes(b"bigger table")
    index._next_check = -1
    library.library_items()
    index._pending.result(timeout=3)
    assert sizes() == {"tone": 6, "sample": 12}
