"""Offline owner responses, generated WAVs and throwaway GERM roots only."""

from __future__ import annotations

import asyncio
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException

from server import listener
from server.audio_io import write_sine_wav
from server.registry import settings, storage
from server.schemas import ListenerRelistenRequest


def test_dashboard_only_saves_a_confirmed_relisten_in_the_same_project(tmp_path):
    script = (Path(__file__).parents[1] / "dashboard/static/app.js").read_text()
    action = script[
        script.index("async function runListenerRelistenSelected()") : script.index(
            "function saveIncubationTimelineNode("
        )
    ]
    harness = """
    import assert from 'node:assert/strict';
    const fields = {listenerRemember: {}, listenerPrompt: {}};
    const $ = id => fields[id];
    const activeCulture = {id: 'source'}, canvasNodes = [], canvasLastSelectedSoundNodeId = null;
    const selectedAudioAssetForTimeline = () => ({audioPath:'test.wav'});
    const timeEnsureWavAsset = () => {}, timeAssetLabel = () => '', beginWork = () => {};
    const renderListenerSummary = () => {}, finishWork = () => {}, renderCanvas = () => {};
    const canvasSelectedSoundNode = () => null, canvasBoardDefaultPoint = () => ({x:0,y:0});
    let writes = 0, nodes = 0, saved = false, changed = false;
    function canvasCreatePromptNode() { nodes += 1; return {}; }
    function canvasSaveState() { writes += 1; }
    async function api(url, options) {
      assert.equal(url, '/listener/relisten');
      const req = JSON.parse(options.body);
      assert.equal(req.privacy_mode, req.remember ? 'session' : 'incognito');
      if (changed) activeCulture.id = 'other';
      return {prompt:'test', remembered:saved, akousma_id:saved ? 'new' : null, warnings:[]};
    }
    await runListenerRelistenSelected();
    assert.equal(fields.listenerPrompt.value, 'test');
    fields.listenerRemember.checked = true;
    await runListenerRelistenSelected();
    changed = saved = true;
    await runListenerRelistenSelected();
    assert.deepEqual([nodes, writes], [0, 0]);
    changed = false;
    await runListenerRelistenSelected();
    assert.deepEqual([nodes, writes], [1, 1]);
    """
    subprocess.run(
        ["node", "--input-type=module", "-e", action + harness],
        cwd=tmp_path,
        timeout=10,
        check=True,
    )


@pytest.fixture
def source():
    key = uuid4().hex
    audio = settings.audio_dir / f"{key}.wav"
    write_sine_wav(audio, duration=0.25, amplitude=0.2)
    metadata = settings.metadata_dir / f"{key}.json"
    metadata.write_text(json.dumps({"output_audio_path": str(audio), "akousma_id": "existing"}))
    return audio, metadata


def bridge(source, **fields):
    return listener.relisten_with_oida(
        ListenerRelistenRequest(audio_path=str(source[0]), metadata_path=str(source[1]), **fields)
    )


def owner(monkeypatch, handler):
    client = httpx.Client
    monkeypatch.setattr(
        listener.httpx,
        "Client",
        lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs),
    )


def event_for(path, *, private=True, large=False):
    return {
        "id": "evt-1",
        "source": {"type": "file"},
        "listening_context": {},
        "listening_provenance": {},
        "listening_plan": {"requested_preset": "auto", "resolved_preset": "generative"},
        "listening_identity": {"sha256": "a" * 64, "text": "never forward this document"},
        "pass_provenance": [{"model": "actual", "provider": "local", "path": "private"}],
        "privacy_mode": "incognito" if private else "session",
        "raw_audio_policy": "not_stored" if private else "external_ref",
        "aggregate": {"title": "test", "short_summary": "a" * (140_000 if large else 10)},
        "routes": [{"route_id": "route-1", "structured": {"route_preset": "generative"}}],
        "segment": {
            "duration_ms": 100,
            "data_ref": {"sha256": sha256(path.read_bytes()).hexdigest()},
        },
    }


def prompt(*, persistent=False):
    return {
        "id": "prompt-1",
        "source_event_id": "evt-1",
        "prompt": "synthetic response",
        "persistent": persistent,
    }


def gateway(event):
    return {"contract": "oida/gateway/v0.6", "outcome": "listened", "listening_event": event}


@pytest.mark.parametrize("branch", ["direct", "generation", "fallback", "excerpt"])
@pytest.mark.parametrize("large", [False, True])
@pytest.mark.parametrize("remember", [False, True])
def test_private_transforms_are_exact_and_leave_no_content(
    source,
    monkeypatch,
    branch,
    large,
    remember,
):
    audio, metadata = source
    before = (audio.read_bytes(), metadata.read_bytes(), metadata.stat().st_mtime_ns)
    views = []
    events = []
    calls = []

    def handler(request):
        data = json.loads(request.content)
        calls.append(request.url.path)
        if request.url.path == "/generation/prompt":
            assert data["event"] == events[0]
            assert data["event"]["privacy_mode"] == "incognito"
            return httpx.Response(200, json=prompt())
        assert data["privacy_mode"] == "incognito" and data["remember"] is False
        path = Path(data["path"])
        if request.url.path == "/generation/relisten":
            assert data["generation_id"] == "original"
            if branch == "fallback":
                return httpx.Response(404, json={"detail": "unknown generation record: original"})
            events.append(event_for(path, large=large))
            return httpx.Response(
                200,
                json={
                    "generation": {"id": "original", "persistent": False},
                    "route_comparison": {"current_event_id": "evt-1"},
                    "listening_event": events[0],
                },
            )
        assert request.url.path == "/gateway/listen"
        assert data["response_mode"] == "full" and data["ephemeral_delivery"] is True
        assert data["raw_audio_policy"] == "not_stored"
        assert data["expected_source_sha256"] == sha256(path.read_bytes()).hexdigest()
        if branch == "excerpt":
            assert path != audio and not path.is_relative_to(storage.metadata_dir)
            views.append(path)
        events.append(event_for(path, large=large))
        return httpx.Response(200, json=gateway(events[0]))

    owner(monkeypatch, handler)
    monkeypatch.setattr(
        storage, "write_json_atomic", lambda *a, **kw: pytest.fail("implicit write")
    )
    result = bridge(
        source,
        privacy_mode="incognito",
        remember=remember,
        context={} if branch == "direct" else {"source_generation_id": "original"},
        excerpt=(0, 0.1) if branch == "excerpt" else None,
    )
    assert not result.remembered and result.akousma_id is None
    assert calls.count("/generation/prompt") == 1 and "/memory/remember" not in calls
    assert calls.count("/generation/relisten") == int(branch in ("generation", "fallback"))
    assert calls.count("/gateway/listen") == int(branch != "generation")
    assert len(result.listening_result["aggregate"]["short_summary"]) <= 2000
    assert result.source_generation_id == (None if branch == "direct" else "original")
    assert (audio.read_bytes(), metadata.read_bytes(), metadata.stat().st_mtime_ns) == before
    assert all(not view.parent.exists() for view in views)


@pytest.mark.parametrize(
    "case, code",
    [
        ("refused", 423),
        ("withheld", 423),
        ("timeout", 503),
        ("cancelled", None),
        ("summary", 502),
        ("bare", 502),
        ("policy", 502),
        ("forged", 423),
        ("changed", 409),
        ("wrong-hash", 409),
        ("wrong-prompt", 409),
        ("malformed", 502),
    ],
)
def test_excerpt_failure_never_persists_or_retries(source, monkeypatch, case, code):
    audio, metadata = source
    before = metadata.read_bytes()
    views = []

    def handler(request):
        if case == "wrong-prompt" and request.url.path == "/generation/prompt":
            return httpx.Response(200, json={**prompt(), "source_event_id": "other"})
        assert request.url.path == "/gateway/listen"
        path = Path(json.loads(request.content)["path"])
        assert path.exists()
        views.append(path)
        if case == "timeout":
            raise httpx.ReadTimeout("timeout")
        if case == "cancelled":
            raise asyncio.CancelledError
        if case in ("refused", "withheld"):
            decision = {
                "route_decision": {"outcome": "refuse", "reason": "source denied"},
                "receipt": {"recovery": "choose another source"},
                "sensitive": "not part of the refusal",
            }
            return httpx.Response(
                200 if case == "refused" else 423,
                json={
                    "outcome": "refused",
                    "route_outcome": decision,
                    "listening_event": None,
                },
            )
        event = event_for(path)
        body = gateway(event)
        if case == "summary":
            body["response_mode"] = "summary"
        elif case == "bare":
            body["listening_event"] = {"id": "evt", "representation": "retained_reference"}
        elif case == "policy":
            del event["raw_audio_policy"]
        elif case == "forged":
            event["privacy_mode"] = "session"
        elif case == "changed":
            audio.write_bytes(b"replacement")
        elif case == "wrong-hash":
            event["segment"]["data_ref"]["sha256"] = "0" * 64
        elif case == "malformed":
            body["listening_event"] = None
        return httpx.Response(200, json=body)

    owner(monkeypatch, handler)
    with pytest.raises(HTTPException if code else asyncio.CancelledError) as caught:
        bridge(source, privacy_mode="incognito", remember=True, excerpt=(0, 0.1))
    if code:
        assert caught.value.status_code == code
    if case in ("refused", "withheld"):
        assert caught.value.detail == {
            "outcome": "refused",
            "reason": "source denied",
            "recovery": "choose another source",
        }
    assert len(views) == 1 and not views[0].parent.exists()
    assert metadata.read_bytes() == before


def test_overlapping_views_are_independent(source, monkeypatch):
    barrier = Barrier(2, timeout=5)
    views = []

    def handler(request):
        if request.url.path == "/generation/prompt":
            return httpx.Response(200, json=prompt())
        path = Path(json.loads(request.content)["path"])
        views.append(path)
        barrier.wait()
        assert all(view.exists() for view in views)
        event = event_for(path)
        barrier.wait()
        return httpx.Response(200, json=gateway(event))

    owner(monkeypatch, handler)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(bridge, source, excerpt=(0, 0.1)) for _ in range(2)]
        assert all(job.result().listening_event_id == "evt-1" for job in jobs)
    assert len(set(views)) == 2
    assert not any(view.parent.exists() for view in views)


@pytest.mark.parametrize(
    "case",
    ["saved", "wrong-trace", "wrong-record", "withheld", "memory-refused", "absent", "disabled"],
)
def test_save_requires_matching_receipts_and_updates_only_germ(source, monkeypatch, case):
    audio, metadata = source
    calls = []
    event = event_for(audio, private=False)

    def handler(request):
        calls.append(request.url.path)
        data = json.loads(request.content)
        if request.url.path == "/gateway/listen":
            assert data["remember"] is False and data["privacy_mode"] == "session"
            if case == "withheld":
                event["covenant"] = {"withheld": [{"subject": "memory", "rule": "do_not_retain"}]}
            result = gateway(event)
            if case != "absent":
                result["retention_allowed"] = case != "disabled"
            return httpx.Response(200, json=result)
        assert data["event"] == event
        if request.url.path == "/memory/remember":
            if case == "memory-refused":
                return httpx.Response(423, json={"detail": "withheld"})
            return httpx.Response(
                200,
                json={
                    "trace": {
                        "id": "trace-1",
                        "listeningEventId": "other" if case == "wrong-trace" else "evt-1",
                    },
                    "event": {
                        **event,
                        "memory": {"akousma_id": "other" if case == "wrong-record" else "ak-1"},
                    },
                    "akousma_id": "ak-1",
                },
            )
        assert request.url.path == "/generation/prompt"
        return httpx.Response(200, json=prompt(persistent=True))

    owner(monkeypatch, handler)
    if case == "saved":
        result = bridge(source, remember=True)
        assert result.akousma_id == "ak-1" and result.remembered
        assert result.listening_result["listening_plan"]["resolved_preset"] == "generative"
        assert result.listening_result["pass_provenance"] == [
            {"model": "actual", "provider": "local"}
        ]
        assert result.listening_result["listening_identity"] == {"sha256": "a" * 64}
        history = json.loads(metadata.read_text())["extensions"]["germ.relisten"]["history"]
        assert len(history) == 1
        assert history[0]["event_id"] == "evt-1" and history[0]["generation_id"] == "prompt-1"
        assert history[0]["output_sha256"] == sha256(audio.read_bytes()).hexdigest()
        assert calls == ["/gateway/listen", "/memory/remember", "/generation/prompt"]
    else:
        with pytest.raises(HTTPException) as caught:
            bridge(source, remember=True)
        assert caught.value.status_code in (409, 423)
        assert "extensions" not in json.loads(metadata.read_text())
        assert calls.count("/memory/remember") == int(
            case not in ("withheld", "absent", "disabled")
        )
        assert "/generation/prompt" not in calls


@pytest.mark.parametrize("case", ["saved", "changed", "wrong-hash", "unavailable"])
def test_native_metadata_requires_a_verified_retained_account(source, monkeypatch, case):
    audio, metadata = source
    digest = sha256(audio.read_bytes()).hexdigest()

    def handler(request):
        assert request.url.path == "/gateway/listen"
        if case == "unavailable":
            return httpx.Response(200, json={"outcome": "unavailable"})
        if case == "changed":
            audio.write_bytes(b"changed")
        return httpx.Response(
            200,
            json={
                "outcome": "measured",
                "akousma_id": "native-1",
                "record": {"akousma_id": "native-1"},
                "report": {},
                "aperture": {"source_sha256": "0" * 64 if case == "wrong-hash" else digest},
            },
        )

    owner(monkeypatch, handler)
    options = dict(
        route_preset="agent-native",
        remember=True,
        native_options={"permission_ref": "fixture", "memory": "record"},
    )
    if case == "wrong-hash":
        with pytest.raises(HTTPException) as caught:
            bridge(source, **options)
        assert caught.value.status_code == 409
    else:
        assert not bridge(source, **options).prompt
    saved = json.loads(metadata.read_text()).get("extensions", {}).get("germ.relisten")
    if case == "saved":
        assert saved["latest"]["akousma_id"] == "native-1"
        assert saved["latest"]["output_sha256"] == digest
    else:
        assert not saved
