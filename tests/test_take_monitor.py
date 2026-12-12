"""Sample-clock agreement across the worker, binary transport, monitor and retained takes."""

import base64
import hashlib
import json
import struct
import subprocess
import time
from uuid import uuid4
import wave

from fastapi.testclient import TestClient
import numpy as np
import pytest
import soundfile as sf

from server import instruments as perf
from server.deriva import Mesh, Projection
from server.main import app
from server.registry import settings, storage
from server.processing_adapter import file_digest


@pytest.fixture
def client():
    origin = "http://127.0.0.1"
    browser = TestClient(app, base_url=origin)
    assert browser.get("/performance/noid/pcm").status_code == 403
    assert browser.post("/playback-session", headers={"origin": origin}).status_code == 200
    return browser


def start(client, **params):
    key = uuid4().hex
    response = client.post("/performance/start", json=dict(request_id=key, **params))
    assert response.status_code == 200, response.text
    return perf.get(key)


def finish(stream):
    stream.thread.join(12)
    assert stream.status == "done", stream.stats
    return perf.saved(stream.req.request_id)


def wait_for(stream, packets):
    end = time.monotonic() + 6
    while stream.index < packets and time.monotonic() < end and stream.thread.is_alive():
        time.sleep(0.005)
    assert stream.index >= packets


def page(client, key, after):
    response = client.get(f"/performance/{key}/pcm?after={after}")
    assert response.status_code == 200, response.text[:200]
    data = response.content
    size = struct.unpack_from("<I", data)[0]
    meta = json.loads(data[4 : 4 + size])
    payload = data[4 + size :]
    assert len(payload) == 4 * sum(p["frames"] for p in meta["packets"])
    return meta, payload, base64.b64encode(data).decode()


def test_delayed_monitor_after_eviction_and_music_replay(client, tmp_path):
    stream = start(client, task="stream", duration=1.273, controls=dict(style="rain", role="bass"))
    key = stream.req.request_id
    wait_for(stream, 2)
    assert (
        client.post(
            "/performance/" + key, json=dict(action="update", controls=dict(temperature=1.1))
        ).status_code
        == 422
    )
    update = client.post(
        "/performance/" + key, json=dict(action="update", controls=dict(gain=0.3, pan=1))
    )
    assert update.json()["controls"]["style"] == "rain"
    result = finish(stream)
    assert result["frames"] == 61104 and result["packet_count"] == 32
    with perf.guard:
        perf.sessions.pop(key)
    chunks = []
    after = 0
    pcm = bytearray()
    while after < result["packet_count"]:
        r, raw, wire = page(client, key, after)
        assert r["missed"] == 0
        assert [p["seq"] for p in r["packets"]] == list(range(after + 1, min(after + 6, 33)))
        chunks.append(wire)
        after = r["packets"][-1]["seq"]
        pcm.extend(raw)
    assert r["packets"][-1]["frames"] == 1584
    assert hashlib.sha256(pcm).hexdigest() == result["pcm_sha256"]
    with wave.open(str(perf.root() / key / "take.wav")) as f:
        assert f.readframes(f.getnframes()) == pcm
    assert not np.frombuffer(pcm, "<i2").reshape(-1, 2)[-1920:, 0].any()
    wire = tmp_path / "monitor.json"
    wire.write_text(json.dumps(chunks))
    subprocess.run(["node", "scripts/smoke_instruments.mjs", str(wire)], check=True, timeout=15)
    auto = client.get(f"/performance/{key}/automation").json()
    assert len(auto["keyframes"]) == 2 and auto["keyframes"][1]["frame"] >= 3840
    replay = finish(
        start(client, task="stream", offline=True, replay=key, controls=dict(style="not used"))
    )
    assert replay["replay"]["pcm_match"] and replay["sha256"] == result["sha256"]
    assert client.get(f"/performance/{key}/pcm?after=-1").status_code == 422
    take = perf.root() / key / "take.wav"
    take.write_bytes(take.read_bytes()[:-4])
    assert client.get(f"/performance/{key}/pcm").status_code == 409


def test_preview_reset_modulation_micro_harvest_and_replay(client):
    storage.ensure_dirs()
    path = settings.upload_dir / (uuid4().hex + ".wav")
    x = np.arange(32000)
    sf.write(path, 0.25 * np.sin(0.00001 * x * x), 32000)
    params = dict(
        task="deriva",
        model="spectral",
        source=str(path),
        sha256=file_digest(path),
        seconds=1,
        grant="derive-and-retain",
        seed=718,
    )
    stream = start(
        client,
        **params,
        duration=0.245,
        capture=False,
        controls=dict(
            orbit="manual", interpolation="barycentric", jitter=0, coords=[0.4, -0.2, 0, 0]
        ),
    )
    key = stream.req.request_id
    wait_for(stream, 3)
    perf.control(key, perf.Action(action="record"))
    result = finish(stream)
    assert result["first_seq"] >= 4 and result["frames"] == 11760
    assert result["stats"]["decode_cache_hits"] == 6
    gesture = perf.trajectory(key)
    assert gesture["keyframes"][-1]["frames"] == 240
    assert gesture["keyframes"][0]["frame"] == 0 and gesture["descriptors"][0]["centroid"] > 0
    preview, _, _ = page(client, key, 0)
    assert preview["packets"][0]["capture_frame"] is None
    first, _, _ = page(client, key, result["first_seq"] - 1)
    assert first["packets"][0]["capture_frame"] == 0
    replay = finish(start(client, **params, offline=True, replay=key))
    assert replay["sha256"] == result["sha256"] and replay["replay"]["frames_match"]
    mod = client.get(f"/deriva/modulation/{key}?axis=x").json()
    assert mod["points"][0] == {"t": 0, "value": 0.4}
    assert mod["duration"] == result["duration"]
    assert client.post("/control/render-cv", json=mod).status_code == 200
    res = client.post(f"/performance/{key}/micro", json={})
    assert res.status_code == 200 and res.json()["descriptors"], res.text
    process = dict(
        request_id=uuid4().hex,
        source=result["output_audio_path"],
        sha256=result["sha256"],
        grant="derive-and-retain",
        seconds=result["duration"],
        prompt="chirp",
    )
    response = client.post("/process/harvest", json=process)
    assert response.status_code == 200, response.text
    group = response.json()
    assert group["quality"]["reconstruction"]["exact"]
    endpoint = "/process/results/" + group["id"] + "/audio/target"
    assert hashlib.sha256(client.get(endpoint).content).hexdigest() == group["outputs"][0]["sha256"]
    assert client.get(endpoint + "2").status_code == 404


def test_music_preview_preroll_and_starting_controls(client):
    s = start(client, task="stream", duration=0.115, capture=False)
    wait_for(s, 2)
    perf.control(
        s.req.request_id, perf.Action(action="update", controls=perf.Controls(style="bells"))
    )
    perf.control(s.req.request_id, perf.Action(action="record"))
    result = finish(s)
    replay = finish(start(client, task="stream", offline=True, replay=result["id"]))
    assert replay["replay"]["pcm_match"]
    assert replay["frames"] == 5520
    early = start(client, task="stream", duration=2)
    perf.control(early.req.request_id, perf.Action(action="keep"))
    result = finish(early)
    assert result["partial"] and result["frames"] >= 1920
    cancel = start(client, task="stream", duration=2)
    perf.control(cancel.req.request_id, perf.Action(action="cancel"))
    cancel.thread.join(3)
    assert not perf.saved(cancel.req.request_id) and cancel.status == "cancelled"


def test_mesh_affine_precision_duplicate_points_and_collinear_fallback():
    vertices = np.array(
        [[-0.9, -0.8], [0.7, -0.7], [0.85, 0.96], [-0.75, 0.89], [0.15, 0.2], [0.15, 0.2]]
    )
    mesh = Mesh(vertices)
    for point in np.random.default_rng(56).uniform(-0.5, 0.5, (100, 2)):
        ids, w = mesh.blend(point)
        assert np.all(w >= -1e-9) and sum(w) == pytest.approx(1)
        np.testing.assert_allclose(w @ vertices[ids], point, atol=1e-8)
    ids, w = mesh.blend(np.array([0.15, 0.2]))
    assert w[ids == 4] == pytest.approx(0.5)
    assert w[ids == 5] == pytest.approx(0.5)
    for points in [np.zeros((1, 0)), np.zeros((10, 2)), np.array([[0, 0], [0.3, 0.3], [1, 1]])]:
        for p in [[2, 2], [0.2, 0.2]]:
            _, w = Mesh(points).blend(np.array(p))
            assert sum(w) == pytest.approx(1)


@pytest.mark.parametrize("method", ["lerp", "slerp", "pca", "barycentric", "bilinear"])
def test_motion_across_nearest_neighbor_boundaries(method):
    grains = np.random.default_rng(239).normal(size=(40, 3, 12)).astype("float32")
    projection = Projection(grains.copy())
    previous = None
    for x in np.linspace(-0.9, 0.9, 1200):
        coord = np.array([x, 0.1, 0.01, 0.02])
        grain, i = projection.inverse(coord, method)
        if previous is not None and previous != i:
            other, _ = projection.inverse(coord - np.array([0.000001, 0, 0, 0]), method)
            assert np.max(abs(other - grain)) < 0.002
        previous = i
    if method in ("lerp", "slerp", "pca"):
        for i, point in enumerate(projection.points):
            value, _ = projection.inverse(point, method)
            np.testing.assert_allclose(value, grains[i], atol=2e-6)
