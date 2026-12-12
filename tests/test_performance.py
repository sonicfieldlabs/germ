import json
from uuid import uuid4
import pytest
import numpy as np
import soundfile as sf
from fastapi.testclient import TestClient
from server.main import app
from server import instruments as perf
from server.registry import storage, settings
from server.processing_adapter import file_digest

client = TestClient(app, base_url="http://127.0.0.1")


def uid():
    return uuid4().hex


@pytest.fixture
def source():
    storage.ensure_dirs()
    path = settings.upload_dir / (uid() + ".wav")
    x = np.arange(10 * 32000)
    sf.write(path, np.stack([np.sin(0.000001 * x * x), np.cos(0.03 * x)], axis=1) * 0.1, 32000)
    return dict(source=str(path), seconds=10, sha256=file_digest(path), grant="derive-and-retain")


def render(req, url="/performance/start"):
    resp = client.post(url, json=req)
    assert resp.status_code == 200, resp.text
    s = perf.get(req["request_id"])
    s.thread.join(20)
    result = perf.inspect(req["request_id"])
    assert result["status"] == "done", result
    path = settings.output_root / result["output_audio_path"]
    assert file_digest(path) == result["sha256"]
    assert str(settings.output_root) not in json.dumps(result)
    from server.routes.library import library_items

    assert result["sound_id"] in {i["sound_id"] for i in library_items()}
    return result


def test_music_voice_and_source_rights(source):
    r = dict(request_id=uid(), task="stream", prompt="rain", duration=2, offline=True)
    take = render(r)
    assert take["frames"] == 96000 and take["channels"] == 2
    assert perf.start(perf.Start(**r)) == take
    tail = client.get(f"/performance/{r['request_id']}?after=44").json()
    assert tail["status"] == "done" and tail["seq"] == 50
    assert [p["seq"] for p in tail["packets"]] == list(range(45, 50))
    assert [p["seq"] for p in perf.inspect(r["request_id"], 49)["packets"]] == [50]
    assert perf.inspect(r["request_id"], 50) == take
    assert client.post("/performance/start", json={**r, "prompt": "new"}).status_code == 409
    assert render(dict(r, task="accompany", request_id=uid(), **source))["parents"] == [
        "sha256:" + source["sha256"]
    ]
    v = dict(r, task="voice", request_id=uid(), **source)
    assert client.post("/performance/start", json=v).status_code == 422
    assert (
        render(dict(v, grant="authorized-voice", purpose="private cue"))["grant"]
        == "authorized-voice"
    )
    assert (
        client.post(
            "/performance/start", json=dict(r, model="mrt2_small", request_id=uid())
        ).status_code
        == 422
    )


def test_cancel_and_keep():
    for action in ["cancel", "keep"]:
        i = uid()
        perf.start(perf.Start(request_id=i, task="stream", duration=20))
        s = perf.get(i)
        perf.control(i, perf.Action(action="update", controls=perf.Controls(role="drums")))
        assert s.controls.role == "drums"
        perf.control(i, perf.Action(action=action))
        s.thread.join(5)
        assert not s.thread.is_alive()
        if action == "keep":
            assert perf.saved(i)["partial"] and perf.saved(i)["frames"] < 20 * 48000
        else:
            assert perf.saved(i) is None and s.status == "cancelled"


def test_15s_trajectory_without_cache_and_codec_swap(source):
    r = dict(
        **source,
        task="deriva",
        model="spectral",
        request_id=uid(),
        offline=True,
        duration=15,
        controls={"orbit": "lissajous", "interpolation": "slerp", "jitter": 0.02},
    )
    take = render(r)
    trajectory = perf.trajectory(r["request_id"])
    assert len(trajectory["keyframes"]) == 375
    assert trajectory["projection"]["n_components"] == 4
    assert take["frames"] == 720000
    assert source["source"] not in json.dumps(trajectory)
    replay = dict(r, request_id=uid(), replay=r["request_id"])
    assert render(replay, "/deriva/rerender")["sha256"] == take["sha256"]
    other = render(dict(replay, request_id=uid(), model="haar"), "/deriva/rerender")
    assert other["frames"] == take["frames"] and other["sha256"] != take["sha256"]
    assert other["parent_trajectory_sha256"] == take["trajectory_sha256"]
    assert client.post("/deriva/rerender", json=dict(replay, sha256="a" * 64)).status_code == 409
    assert (
        client.post(
            "/deriva/session", json=dict(r, model="audiocodex", request_id=uid())
        ).status_code
        == 422
    )


def test_simultaneous_terrain_controls_and_revocation(source):
    a, b = uid(), uid()
    for i in [a, b]:
        res = client.post(
            "/deriva/session", json=dict(**source, request_id=i, model="haar", slicing="onset")
        )
        assert res.status_code == 200, res.text
        assert res.json()["terrain"]["points"]
    import socket
    import struct

    port = client.post("/deriva/osc", json={"request_id": a, "armed": True}).json()["port"]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.sendto(b"/deriva/jitter\0\0,f\0\0" + struct.pack(">f", 0.15), ("127.0.0.1", port))
    with client.websocket_connect("/deriva/ws?request_id=" + a) as ws:
        for _ in range(8):
            if ws.receive_json()["controls"]["jitter"] > 0.14:
                break
        assert perf.get(a).controls.jitter == pytest.approx(0.15)
        assert not client.post("/deriva/osc", json={"request_id": a, "armed": False}).json()[
            "armed"
        ]
        ws.send_json(dict(coords=[0.1, 0.2, 0.3, 0.4], orbit="manual"))
        for _ in range(8):
            if ws.receive_json()["controls"]["orbit"] == "manual":
                break
        assert perf.get(a).controls.orbit == "manual"
        assert perf.get(b).controls.orbit == "circle"
    assert client.post("/deriva/close", json={"request_id": b}).json()["status"] == "cancelled"
    assert client.post("/deriva/record/start", json={"request_id": a}).json()["capture"]
    from pathlib import Path

    Path(source["source"]).unlink()
    client.post("/deriva/record/stop", json={"request_id": a})
    perf.get(a).thread.join(3)
    assert perf.get(a).status == "failed" and not perf.saved(a)


@pytest.mark.parametrize("size", [1, 512, 20000])
def test_silence_and_short_input(source, size):
    sf.write(source["source"], np.zeros(size), 32000)
    from pathlib import Path

    source["sha256"] = file_digest(Path(source["source"]))
    source["seconds"] = size / 32000
    result = render(
        dict(
            **source, task="deriva", model="spectral", request_id=uid(), offline=True, duration=0.4
        )
    )
    assert perf.trajectory(result["id"])["projection"]["n_components"] == 0


def test_explicit_portable_collection(source, tmp_path, monkeypatch):
    monkeypatch.setenv("AKOUSMATA_PATH", str(tmp_path / "library"))
    from server.akousma_store import open_store, resolve_audio_path

    data = render(dict(**source, task="deriva", request_id=uid(), offline=True, duration=0.4))
    url = "/deriva/index/" + data["id"]
    assert client.post(url, json={"consent": False}).status_code == 422
    resp = client.post(url, json={"consent": True})
    assert resp.status_code == 200, resp.text
    assert resp.json() == client.post(url, json={"consent": True}).json()
    store = open_store()
    try:
        record = store.get(resp.json()["akousma_id"])
        assert not record.get("listening")
        assert record["audio"]["uri"].startswith("akousmata://")
        assert file_digest(resolve_audio_path(store, record)) == data["sha256"]
    finally:
        store.close()


def test_retained_performance_is_playable_from_workspace_and_chamber_is_identifiable():
    from server.routes.workspace import _project

    take = render(dict(request_id=uid(), task="stream", prompt="rain", duration=2, offline=True))
    row = client.get("/workspace/library", params={"sound_id": take["sound_id"]}).json()["items"][0]
    assert row["retained"]["kind"] == "instrument"
    assert row["retained"]["frames"] == take["frames"]
    key = row["key"]
    assert client.get(f"/library/audio/{key}/resolve").json()["sha256"] == take["sha256"]
    item = dict(sound_id="take", audio_file="take.wav", source_type="organism",
                lineage=dict(operation="organism_recording", parents=["parent"]))
    chamber = _project([item])[0]
    assert chamber["retained"] == dict(kind="chamber", operation="organism_recording", partial=False)
    assert chamber["parents"] == ["parent"]
    assert "retained" not in _project([dict(sound_id="old",audio_file="old.wav")])[0]
