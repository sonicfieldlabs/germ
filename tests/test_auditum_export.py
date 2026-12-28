"""Auditum Record (.auditum) export, overlay prompt derivation, and external Tier 0 tests."""

from __future__ import annotations

import copy
import hashlib
import io
import wave

import akousma
import auditum
import pytest
from akousma.auditum_bridge import auditum_to_akousma
from fastapi.testclient import TestClient

from server.akousma_store import (
    PROMPT_HANDOFF_CONTRACT,
    derive_prompt_contract,
    derive_prompt_contract_from_auditum,
    export_generation_auditum,
    organism_lineage_extension,
    record_generation,
)
from server.main import app


def _wav_bytes(seconds: float = 0.05, rate: int = 8000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(b"\x01\x00" * int(seconds * rate))
    return buf.getvalue()


@pytest.fixture()
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setenv("GERM_AUTH_TOKEN", "owner-test")
    store_root = tmp_path / "akousmata"
    monkeypatch.setenv("AKOUSMATA_PATH", str(store_root))
    with akousma.AkousmataStore(store_root) as store:
        yield store


def test_export_generation_auditum_preserves_lineage_and_aligned_wav(isolated_store, tmp_path):
    wav = _wav_bytes()
    parent_uri = isolated_store.put_audio(wav, ext="wav")
    parent = akousma.new_akousma(
        audio={"asset_id": "cap_parent", "uri": parent_uri, "duration_seconds": 0.05},
        originating_app="oida",
        source_type="recorded",
        origin="live-input",
        listening={"akouo.describe": {"summary": "steady rain over iron eaves"}},
        tags=["rain"],
    )
    isolated_store.put(parent)

    child_wav_path = tmp_path / "cultivated_child.wav"
    child_wav_path.write_bytes(wav)
    germ_lineage = organism_lineage_extension(
        {
            "sound_id": "org_001",
            "operation": "audio-to-audio",
            "parents": ["org_000"],
            "model": "stable-audio-3",
            "provider": "mock",
            "seed": 42,
        }
    )
    child = record_generation(
        audio_path=child_wav_path,
        prompt="resonant metallic rain shimmer",
        model="stable-audio-3",
        operation="audio-to-audio",
        parent_akousma_ids=[parent["akousma_id"]],
        germ_lineage=germ_lineage,
        retain_audio=True,
        store=isolated_store,
    )
    child["provenance"]["consent_status"] = "owned"
    isolated_store.put(child)
    cid = child["akousma_id"]

    out_path = tmp_path / f"{cid}.auditum"
    exported = export_generation_auditum(
        cid,
        owner_authorized=True,
        output_path=out_path,
        include_audio=True,
        target_projection="full",
        store=isolated_store,
    )
    assert exported == out_path
    assert out_path.is_file()

    report = auditum.verify(out_path, verify_signatures=False)
    assert report.ok, f"auditum.verify failed: {report}"
    assert f"urn:sfl:akousma:{cid}" in report.manifest["logical_ids"]

    # Embedded WAV must be STORED and 64-byte aligned with exact SHA-256
    wav_sha = hashlib.sha256(wav).hexdigest()
    media_slice = auditum.locate_media_slice(out_path, wav_sha)
    assert media_slice is not None
    assert media_slice.aligned_64 is True
    assert media_slice.data_start % 64 == 0
    raw_archive = out_path.read_bytes()
    sliced_wav = raw_archive[media_slice.data_start : media_slice.data_end]
    assert hashlib.sha256(sliced_wav).hexdigest() == wav_sha

    # Lossless round-trip preserves germ.lineage and parent_akousma_ids
    reconstructed = auditum_to_akousma(out_path, verify_signatures=False)
    assert reconstructed["akousma_id"] == cid
    assert reconstructed["lineage"]["parent_akousma_ids"] == [parent["akousma_id"]]
    assert reconstructed["extensions"]["germ.lineage"]["organism_id"] == "org_001"
    assert reconstructed["extensions"]["germ.lineage"]["organism_parents"] == ["org_000"]
    assert reconstructed["extensions"]["germ.lineage"]["seed"] == 42

    # In-memory bytes mode and HTTP route return valid verified archives
    raw_bytes = export_generation_auditum(
        cid,
        owner_authorized=True,
        target_projection="full",
        include_audio=True,
        store=isolated_store,
    )
    assert isinstance(raw_bytes, bytes)
    assert raw_bytes == raw_archive

    client = TestClient(
        app, client=("127.0.0.1", 55000), headers={"Authorization": "Bearer owner-test"}
    )
    resp = client.get(f"/akousma/auditum/{cid}?projection=full&include_audio=true")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/vnd.auditum+zip")
    route_path = tmp_path / "route.auditum"
    route_path.write_bytes(resp.content)
    assert auditum.verify(route_path, verify_signatures=False).ok


def test_derive_prompt_contract_reads_effective_overlay_without_mutating_canonical(isolated_store):
    record = akousma.new_akousma(
        audio={"asset_id": "cap_ov"},
        originating_app="oida",
        source_type="recorded",
        origin="live-input",
        summary="initial field capture",
        tags=["field"],
    )
    isolated_store.put(record)
    rid = record["akousma_id"]

    sha_before = isolated_store.record_sha256(rid)
    canonical_before = copy.deepcopy(isolated_store.get(rid))

    isolated_store.append_overlay(
        rid,
        kind="summary_rename",
        payload={"summary": "overlaid rain on corrugated tin roof"},
        actor="germ:curator",
    )

    # Canonical record and digest remain byte-for-byte immutable
    assert isolated_store.record_sha256(rid) == sha_before
    assert isolated_store.get(rid) == canonical_before
    assert isolated_store.get(rid)["summary"] == "initial field capture"

    # derive_prompt_contract(..., store=...) reads effective_record()
    contract = derive_prompt_contract(isolated_store.get(rid), store=isolated_store)
    assert contract["contract"] == PROMPT_HANDOFF_CONTRACT
    assert "overlaid rain on corrugated tin roof" in contract["prompt"]

    # /import?mode=prompt route also surfaces the overlaid summary
    client = TestClient(app)
    resp = client.get(f"/import?akousma={rid}&mode=prompt&format=json")
    assert resp.status_code == 200
    assert "overlaid rain on corrugated tin roof" in resp.json()["prompt"]
    assert isolated_store.record_sha256(rid) == sha_before


def test_derive_prompt_contract_from_auditum_supports_sfl_and_tier0_external(
    isolated_store, tmp_path
):
    # 1. SFL org.sonicfieldlabs.akousma/1 archive with appended summary overlay
    record = akousma.new_akousma(
        audio={"asset_id": "cap_sfl"},
        originating_app="oida",
        source_type="recorded",
        origin="live-input",
        summary="harbor foghorn at dawn",
        tags=["harbor"],
        covenant=akousma.covenant(
            "harbor-covenant/1",
            contract="akouo/v0.9",
        ),
    )
    isolated_store.put(record)
    rid = record["akousma_id"]
    isolated_store.append_overlay(
        rid,
        kind="summary_rename",
        payload={"summary": "distant harbor foghorn with buoy bell"},
        actor="curator",
    )
    sfl_bytes = isolated_store.export_record_as_auditum(rid, include_audio=False, local_only=True)
    assert isinstance(sfl_bytes, bytes)

    sfl_contract = derive_prompt_contract_from_auditum(sfl_bytes)
    assert sfl_contract["contract"] == PROMPT_HANDOFF_CONTRACT
    assert sfl_contract["source"]["kind"] == "akousma"
    assert sfl_contract["source"]["akousma_id"] == rid
    assert sfl_contract["source"]["auditum_genesis_id"].startswith("sha256:")
    assert sfl_contract["parent_akousma_ids"] == [rid]
    assert sfl_contract["covenant"]["id"] == "harbor-covenant/1"
    assert "distant harbor foghorn with buoy bell" in sfl_contract["prompt"]

    # 2. Plain external Tier 0 Core .auditum (ZERO SFL fields, profiles: [])
    ext_dir = tmp_path / "external_bioacoustics.auditum.d"
    _, _, genesis_id = auditum.init_bundle(
        ext_dir,
        subject="Cloud forest dawn chorus passive monitoring window",
        environment={"setting": "montane cloud forest"},
        media_absence={
            "absence_kind": "not_retained",
            "attributed_to": "conservation-policy",
        },
        profiles=[],
        projection="absent",
        created_at="2026-12-27T04:00:00Z",
    )
    auditum.append_layer(
        ext_dir,
        {
            "kind": "observation",
            "listener": {"type": "model", "id": "birdnet-2.4", "label": "BirdNET 2.4"},
            "time_basis": "unanchored",
            "summary": "High-pitched antpitta call over light wind",
            "tiers": [
                {
                    "name": "species_candidates",
                    "events": [
                        {
                            "label": "Grallaria urraoensis",
                            "confidence": 0.87,
                            "basis": "inferred",
                        }
                    ],
                }
            ],
        },
        parent_ids=[genesis_id],
        created_at="2026-12-27T04:05:00Z",
    )
    ext_archive = tmp_path / "external_bioacoustics.auditum"
    auditum.pack(ext_dir, ext_archive)

    ext_contract = derive_prompt_contract_from_auditum(ext_archive)
    assert not ext_contract["trusted"] and not ext_contract["remember_to_akousmata"]
    assert not any(item["trusted"] for item in ext_contract["evidence"])
    assert ext_contract["contract"] == PROMPT_HANDOFF_CONTRACT
    assert ext_contract["source"]["kind"] == "auditum"
    assert ext_contract["source"]["genesis_id"] == genesis_id
    assert ext_contract["source"]["profiles"] == []
    assert ext_contract["parent_akousma_ids"] == []
    assert "High-pitched antpitta call over light wind" in ext_contract["prompt"]
    assert "Grallaria urraoensis" in ext_contract["prompt"]
    assert ext_contract["generation_context"]["source_format"] == "auditum/1"

    # 3. Fail-closed on invalid/tampered bytes
    with pytest.raises(ValueError):
        derive_prompt_contract_from_auditum(b"not-a-valid-auditum-archive")


def test_redacted_export_strips_patched_gps_curation_overlay(isolated_store, tmp_path):
    wav_path = tmp_path / "gen.wav"
    wav_path.write_bytes(_wav_bytes())
    child = record_generation(
        audio_path=wav_path,
        prompt="mist over valley floor",
        model="stable-audio-3",
        operation="generate",
        retain_audio=False,
        store=isolated_store,
    )
    child["provenance"]["consent_status"] = "owned"
    isolated_store.put(child)
    cid = child["akousma_id"]
    sha_before = isolated_store.record_sha256(cid)

    isolated_store.append_overlay(
        cid,
        kind="annotation",
        payload={
            "location_set": {
                "lat": 6.2442,
                "lon": -75.5812,
                "label": "PATCHED-GPS-SENTINEL",
            }
        },
        actor="curator",
    )

    out_path = tmp_path / f"{cid}-redacted.auditum"
    export_generation_auditum(
        cid,
        owner_authorized=True,
        output_path=out_path,
        include_audio=False,
        target_projection="redacted",
        store=isolated_store,
    )
    report = auditum.verify(out_path, verify_signatures=False)
    assert report.ok, f"auditum.verify failed: {report}"
    assert report.manifest["projection"] == "redacted"

    # Zero GPS leaks across raw archive bytes and every unpacked entry
    raw_bytes = out_path.read_bytes()
    for sentinel in (b"PATCHED-GPS-SENTINEL", b"6.2442", b"-75.5812"):
        assert sentinel not in raw_bytes
    unpacked = tmp_path / "redacted.auditum.d"
    auditum.unpack(out_path, unpacked)
    for file_path in unpacked.rglob("*"):
        if file_path.is_file():
            content = file_path.read_bytes()
            for sentinel in (b"PATCHED-GPS-SENTINEL", b"6.2442", b"-75.5812"):
                assert sentinel not in content

    assert isolated_store.record_sha256(cid) == sha_before


def test_export_requires_owner_and_current_generation(isolated_store, tmp_path, monkeypatch):
    from server.routes import akousma as routes

    wav = tmp_path / "generated.wav"
    wav.write_bytes(_wav_bytes())
    record = record_generation(
        audio_path=wav,
        prompt="echo",
        operation="generate",
        model="mock",
        store=isolated_store,
        retain_audio=True,
    )
    rid = record["akousma_id"]
    url = f"/akousma/auditum/{rid}"
    with pytest.raises(PermissionError):
        export_generation_auditum(rid, store=isolated_store)
    client = TestClient(app, client=("127.0.0.1", 55000))
    assert client.get(url).status_code == 401
    client.headers["authorization"] = "Bearer owner-test"
    assert client.get(url).status_code == 403
    assert client.get(url, headers={"X-Khipu-Workspace": "wrong"}).status_code == 409
    record["provenance"]["consent_status"] = "owned"
    isolated_store.put(record)
    exported = client.get(url)
    assert exported.status_code == 200
    archive = tmp_path / "redacted.auditum"
    archive.write_bytes(exported.content)
    manifest = auditum.verify(archive).manifest
    assert manifest["projection"] == "redacted"
    assert all(item["status"] != "embedded" for item in manifest["media"])
    for params in (
        "projection=other",
        "include_audio=invalid",
        "projection=full&projection=absent",
        "include_audio=true",
        "projection=thin",
    ):
        assert 400 <= client.get(f"{url}?{params}").status_code < 500
    assert client.get(url, headers={"Origin": "https://example.org"}).status_code == 403
    other = akousma.new_akousma(audio={"asset_id": "other"}, originating_app="oida")
    isolated_store.put(other)
    assert client.get(f"/akousma/auditum/{other['akousma_id']}").status_code == 403

    def refuse(*args, **kwargs):
        raise auditum.AuditumError("AUDITUM_E_POLICY", "private details")

    monkeypatch.setattr(routes, "export_generation_auditum", refuse)
    response = client.get(url)
    assert response.status_code == 422 and "private details" not in response.text


def test_restricted_generation_and_missing_derivative_grant(isolated_store, tmp_path, monkeypatch):
    from fastapi import HTTPException

    wav = tmp_path / "generate.wav"
    wav.write_bytes(_wav_bytes())
    record = record_generation(
        audio_path=wav, prompt="echo", operation="generate", model="mock", store=isolated_store
    )
    rid = record["akousma_id"]
    record["provenance"]["consent_status"] = "owned"
    monkeypatch.setattr(isolated_store, "get", lambda _: record)
    record["covenant"] = {"rules_applied": ["do_not_reveal:speech"]}
    with pytest.raises(HTTPException) as exc:
        export_generation_auditum(rid, store=isolated_store, owner_authorized=True)
    assert exc.value.status_code == 423
    del record["covenant"]
    record["schema_version"] = "1.8.0"
    with pytest.raises(PermissionError, match="derivative"):
        export_generation_auditum(rid, store=isolated_store, owner_authorized=True)


def test_single_snapshot_public_curation_and_bounded_inputs(isolated_store, tmp_path, monkeypatch):
    from server import akousma_store as bridge

    record = akousma.new_akousma(
        audio={"asset_id": "public"},
        originating_app="oida",
        listening={"private_note": {"summary": "PRIVATE-TEXT"}},
        summary="old",
        tags=["old"],
    )
    isolated_store.put(record)
    rid = record["akousma_id"]
    first = isolated_store.append_overlay(
        rid,
        kind="summary_rename",
        payload={"summary": "renamed"},
        created_at="2026-01-03T00:00:00Z",
    )
    isolated_store.append_overlay(
        rid,
        kind="annotation",
        parent_overlay_ids=[first["overlay_id"]],
        created_at="2026-01-01T00:00:00Z",
        payload={"akousmata_curation": {"summary_cleared": True, "tags_set": ["wind"]}},
    )
    raw = isolated_store.export_record_as_auditum(rid, include_audio=False, local_only=True)
    path = tmp_path / "source.auditum"
    path.write_bytes(raw)
    called = []
    load = auditum.load_container

    def once(*args, **kwargs):
        called.append(True)
        path.write_bytes(b"changed")
        return load(*args, **kwargs)

    monkeypatch.setattr(auditum, "load_container", once)
    result = derive_prompt_contract_from_auditum(path)
    assert called == [True]
    assert result["source"]["archive_sha256"] == hashlib.sha256(raw).hexdigest()
    assert "PRIVATE-TEXT" not in str(result)
    assert result["prompt"] == "wind"
    assert result["trusted"] is False and result["remember_to_akousmata"] is False
    monkeypatch.setattr(bridge, "MAX_PROMPT_ARCHIVE_BYTES", 3)
    for source in (raw, path):
        with pytest.raises(ValueError, match="budget"):
            derive_prompt_contract_from_auditum(source)
    assert called == [True]


def test_conditioning_rechecks_effective_record_after_edit(isolated_store):
    from fastapi import HTTPException
    from server.memory_policy import digest, validate_context
    from server.routes.workspace import memory_context

    record = akousma.new_akousma(
        audio={"asset_id": "memory"}, originating_app="oida", summary="before"
    )
    rid = record["akousma_id"]
    isolated_store.put(record)
    isolated_store.append_overlay(rid, kind="summary_rename", payload={"summary": "first"})
    from unittest.mock import patch

    with patch.object(akousma.AkousmataStore, "query", return_value=[record]):
        context = memory_context()
    item = context["memory_influences"][0]
    assert item["sha256"] == digest(record)
    assert item["effective_sha256"] == digest(isolated_store.effective_record(rid))
    validate_context(context)
    isolated_store.append_overlay(rid, kind="summary_rename", payload={"summary": "second"})
    for remove in (False, True):
        if remove:
            del item["effective_sha256"]
        with pytest.raises(HTTPException) as exc:
            validate_context(context)
        assert exc.value.status_code == 423


def test_private_observation_policy_and_current_managed_view(isolated_store, tmp_path, monkeypatch):
    from fastapi import HTTPException
    from server import workspace_compat
    from server.memory_policy import admitted_record, digest
    from types import SimpleNamespace

    wav = tmp_path / "local.wav"
    wav.write_bytes(_wav_bytes())
    record = record_generation(audio_path=wav, prompt="view", model="mock", store=isolated_store)
    record["provenance"]["consent_status"] = "owned"
    private = copy.deepcopy(record)
    private["extensions"] = {"oida": {"listening_event": {"privacy_mode": "incognito"}}}
    with pytest.raises(ValueError, match="Private"):
        derive_prompt_contract(private)
    with pytest.raises(HTTPException):
        admitted_record(isolated_store, private)
    monkeypatch.setattr(workspace_compat, "workspace_id", lambda: "managed")
    for state, sha in (("restricted", digest(record)), ("available", "0" * 64)):
        session = SimpleNamespace(
            current=lambda _: {"view": {"state": state}, "record_sha256": sha}
        )
        with pytest.raises(HTTPException) as exc:
            admitted_record(isolated_store, record, session=session)
        assert exc.value.status_code == 423
