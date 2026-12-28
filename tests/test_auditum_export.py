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


def _extract_bundle_layers(archive_path):
    container = auditum.load_container(archive_path)
    return (
        container.manifest,
        {
            "sha256:" + name.removeprefix("layers/sha256/").removesuffix(".json"): auditum.parse_json_strict(
                raw
            )
            for name, raw in container.payloads.items()
            if name.startswith("layers/sha256/") and name.endswith(".json")
        },
    )


def _make_external_tier0_archive(tmp_path, name: str, *, restricted: bool = False):
    ext_dir = tmp_path / f"{name}.auditum.d"
    _, _, genesis_id = auditum.init_bundle(
        ext_dir,
        subject=f"External field capture {name}",
        environment={"setting": "wetland dawn"},
        media_absence={
            "absence_kind": "not_retained",
            "attributed_to": "archive-policy",
        },
        profiles=["auditum.governance/1"] if restricted else [],
        projection="absent",
        created_at="2026-12-27T05:00:00Z",
    )
    obs_id, _ = auditum.append_layer(
        ext_dir,
        {
            "kind": "observation",
            "listener": {"type": "model", "id": "detector-1", "label": "Detector 1"},
            "time_basis": "unanchored",
            "summary": "Distant amphibian chorus over marsh wind",
            "tiers": [
                {
                    "name": "acoustic_events",
                    "events": [
                        {"label": "amphibian chorus", "basis": "inferred"},
                        {
                            "label": "WITHHELD-SPEECH-LABEL",
                            "value_status": "withheld",
                            "absence_reason": "privacy-policy",
                        },
                    ],
                }
            ],
        },
        parent_ids=[genesis_id],
        created_at="2026-12-27T05:01:00Z",
    )
    if restricted:
        auditum.append_layer(
            ext_dir,
            {
                "kind": "governance",
                "subtype": "policy_ref",
                "authority": "local-covenant/1",
                "policy_id": "local-covenant/1",
                "policy_sha256": "1" * 64,
                "content_included": False,
                "rules_applied": ["no-derivatives"],
            },
            parent_ids=[obs_id],
            created_at="2026-12-27T05:02:00Z",
        )
    archive_path = tmp_path / f"{name}.auditum"
    auditum.pack(ext_dir, archive_path)
    return archive_path, genesis_id


def test_derivation_layer_populates_draft2_conditioning_fields_and_verifies(
    isolated_store, tmp_path
):
    wav = _wav_bytes()
    parent_uri = isolated_store.put_audio(wav, ext="wav")
    parent = akousma.new_akousma(
        audio={"asset_id": "cap_parent_d2", "uri": parent_uri, "duration_seconds": 0.05},
        originating_app="oida",
        source_type="recorded",
        origin="live-input",
        summary="wet iron roof rain",
    )
    parent["provenance"]["consent_status"] = "owned"
    isolated_store.put(parent)
    parent_raw = isolated_store.export_record_as_auditum(
        parent["akousma_id"], include_audio=False, local_only=True
    )
    parent_gid = isolated_store.put_auditum(parent_raw)["genesis_id"]

    ext_archive, ext_gid = _make_external_tier0_archive(tmp_path, "marsh")
    isolated_store.put_auditum(ext_archive)

    child_wav = tmp_path / "derived_d2.wav"
    child_wav.write_bytes(wav)
    prompt_text = "resonant metallic rain shimmer over marsh wind"
    child = record_generation(
        audio_path=child_wav,
        prompt=prompt_text,
        model="stable-audio-3",
        operation="audio-to-audio",
        params={
            "duration": 4,
            "steps": 8,
            "input_audio_path": "/Users/private/local/input.wav",
            "prompt": prompt_text,
        },
        parent_akousma_ids=[parent["akousma_id"]],
        source_genesis_ids=[ext_gid],
        listening={
            "germ.prompt-source": {
                "summary": "Prompt and provenance context used to cultivate this sound.",
                "source": {
                    "kind": "akousma",
                    "akousma_id": parent["akousma_id"],
                    "auditum_genesis_id": parent_gid,
                },
            }
        },
        germ_lineage=organism_lineage_extension(
            {
                "sound_id": "org_d2",
                "operation": "audio-to-audio",
                "model": "stable-audio-3",
                "provider": "mock",
                "seed": 77,
            }
        ),
        retain_audio=True,
        store=isolated_store,
    )
    child["provenance"]["consent_status"] = "owned"
    isolated_store.put(child)
    cid = child["akousma_id"]

    out_path = tmp_path / f"{cid}-full.auditum"
    export_generation_auditum(
        cid,
        output_path=out_path,
        include_audio=True,
        target_projection="full",
        owner_authorized=True,
        store=isolated_store,
    )

    report = auditum.verify(out_path, verify_signatures=False)
    assert report.ok, f"auditum.verify failed: {report}"

    _, layers = _extract_bundle_layers(out_path)
    derivations = [layer for layer in layers.values() if layer.get("kind") == "derivation"]
    assert len(derivations) == 1
    derivation = derivations[0]
    assert derivation["new_subject"] is True
    assert derivation["reversibility"] == "irreversible"
    assert derivation["operation"] == "audio-to-audio"
    assert derivation["output_media_refs"] == ["m0"]
    assert derivation["software"]["name"] == "germ"
    assert derivation["prompt_sha256"] == hashlib.sha256(prompt_text.encode("utf-8")).hexdigest()
    assert derivation["source_genesis_ids"] == sorted([parent_gid, ext_gid])
    assert derivation["conditioning_layer_ids"]
    for cond_id in derivation["conditioning_layer_ids"]:
        assert cond_id in layers
        assert layers[cond_id]["kind"] == "observation"
    assert derivation["parameters"]["duration"] == 4
    assert derivation["parameters"]["steps"] == 8
    assert derivation["parameters"]["seed"] == 77
    assert "input_audio_path" not in derivation["parameters"]
    assert "prompt" not in derivation["parameters"]
    assert prompt_text not in str(derivation)

    reconstructed = auditum_to_akousma(out_path, verify_signatures=False, verify_legacy_digest=True)
    assert reconstructed["akousma_id"] == cid
    assert reconstructed["lineage"]["parent_akousma_ids"] == [parent["akousma_id"]]


@pytest.mark.parametrize("projection", ["redacted", "absent"])
def test_public_projections_preserve_prompt_sha256_without_leaking_prompt_or_ungranted_sources(
    isolated_store, tmp_path, projection
):
    wav = _wav_bytes()

    granted_uri = isolated_store.put_audio(wav, ext="wav")
    granted_parent = akousma.new_akousma(
        audio={"asset_id": "cap_granted", "uri": granted_uri, "duration_seconds": 0.05},
        originating_app="oida",
        summary="public rain capture",
    )
    granted_parent["provenance"]["consent_status"] = "owned"
    isolated_store.put(granted_parent)
    granted_gid = isolated_store.put_auditum(
        isolated_store.export_record_as_auditum(
            granted_parent["akousma_id"], include_audio=False, local_only=True
        )
    )["genesis_id"]

    ungranted_uri = isolated_store.put_audio(wav, ext="wav")
    ungranted_parent = akousma.new_akousma(
        audio={"asset_id": "cap_ungranted", "uri": ungranted_uri, "duration_seconds": 0.05},
        originating_app="oida",
        summary="ungranted field study",
    )
    isolated_store.put(ungranted_parent)
    ungranted_gid = isolated_store.put_auditum(
        isolated_store.export_record_as_auditum(
            ungranted_parent["akousma_id"], include_audio=False, local_only=True
        )
    )["genesis_id"]

    unindexed_gid = "sha256:" + "ab" * 32
    secret_prompt = "PRIVATE-STUDIO-PROMPT-SENTINEL-42"

    child_wav = tmp_path / f"pub_{projection}.wav"
    child_wav.write_bytes(wav)
    child = record_generation(
        audio_path=child_wav,
        prompt=secret_prompt,
        model="stable-audio-3",
        operation="audio-to-audio",
        parent_akousma_ids=[granted_parent["akousma_id"], ungranted_parent["akousma_id"]],
        source_genesis_ids=[unindexed_gid],
        listening={
            "germ.prompt-source": {
                "summary": "Prompt and provenance context used to cultivate this sound.",
                "source": {
                    "kind": "akousma",
                    "akousma_id": ungranted_parent["akousma_id"],
                    "auditum_genesis_id": ungranted_gid,
                },
                "context": {
                    "prompt_handoff": {
                        "prompt": secret_prompt,
                        "source": {"genesis_id": unindexed_gid},
                    }
                },
            }
        },
        extensions={
            "germ.prompt-contract": {
                "contract": PROMPT_HANDOFF_CONTRACT,
                "prompt": secret_prompt,
                "base_prompt": secret_prompt,
                "source": {"kind": "auditum", "genesis_id": unindexed_gid},
            }
        },
        retain_audio=False,
        store=isolated_store,
    )
    child["provenance"]["consent_status"] = "owned"
    isolated_store.put(child)
    cid = child["akousma_id"]
    sha_before = isolated_store.record_sha256(cid)

    out_path = tmp_path / f"{cid}-{projection}.auditum"
    export_generation_auditum(
        cid,
        output_path=out_path,
        include_audio=False,
        target_projection=projection,
        owner_authorized=True,
        store=isolated_store,
    )

    report = auditum.verify(out_path, verify_signatures=False)
    assert report.ok, f"auditum.verify failed: {report}"
    manifest, layers = _extract_bundle_layers(out_path)
    assert manifest["projection"] == projection
    assert all(item["status"] != "embedded" for item in manifest["media"])

    derivations = [layer for layer in layers.values() if layer.get("kind") == "derivation"]
    assert len(derivations) == 1
    derivation = derivations[0]
    assert derivation["prompt_sha256"] == hashlib.sha256(secret_prompt.encode("utf-8")).hexdigest()
    assert derivation["source_genesis_ids"] == [granted_gid]
    assert derivation["conditioning_layer_ids"]
    for cond_id in derivation["conditioning_layer_ids"]:
        assert cond_id in layers

    receipts = [
        layer
        for layer in layers.values()
        if layer.get("kind") == "governance" and layer.get("subtype") == "projection_receipt"
    ]
    assert receipts and receipts[0]["stripped_disclosure_ids"]

    forbidden = (
        secret_prompt.encode("utf-8"),
        ungranted_parent["akousma_id"].encode("utf-8"),
        ungranted_gid.encode("utf-8"),
        ungranted_gid.removeprefix("sha256:").encode("utf-8"),
        unindexed_gid.encode("utf-8"),
        unindexed_gid.removeprefix("sha256:").encode("utf-8"),
    )
    raw_bytes = out_path.read_bytes()
    for sentinel in forbidden:
        assert sentinel not in raw_bytes

    unpacked = tmp_path / f"unpacked_{projection}.auditum.d"
    auditum.unpack(out_path, unpacked)
    for file_path in unpacked.rglob("*"):
        if file_path.is_file():
            content = file_path.read_bytes()
            for sentinel in forbidden:
                assert sentinel not in content, f"Leaked {sentinel!r} in {file_path.name}"

    assert isolated_store.record_sha256(cid) == sha_before


def test_derivation_export_refuses_forgotten_or_restricted_conditioning_source(
    isolated_store, tmp_path
):
    wav = _wav_bytes()
    child_wav = tmp_path / "refused_src.wav"
    child_wav.write_bytes(wav)

    with pytest.raises(ValueError, match="invalid source_genesis_id"):
        record_generation(
            audio_path=child_wav,
            prompt="bad ref",
            source_genesis_ids=["not-a-sha256-ref"],
            store=isolated_store,
        )

    ext_archive, ext_gid = _make_external_tier0_archive(tmp_path, "forgettable")
    isolated_store.put_auditum(ext_archive)
    child = record_generation(
        audio_path=child_wav,
        prompt="conditioned on forgettable source",
        source_genesis_ids=[ext_gid],
        store=isolated_store,
    )
    child["provenance"]["consent_status"] = "owned"
    isolated_store.put(child)
    cid = child["akousma_id"]

    isolated_store.forget_auditum(ext_gid, actor="owner", reason="withdrawn")

    with pytest.raises(ValueError, match="forgotten"):
        record_generation(
            audio_path=child_wav,
            prompt="new child of forgotten source",
            source_genesis_ids=[ext_gid],
            store=isolated_store,
        )

    for proj in ("full", "redacted"):
        with pytest.raises(PermissionError, match="forgotten"):
            export_generation_auditum(
                cid,
                target_projection=proj,
                owner_authorized=True,
                store=isolated_store,
            )

    client = TestClient(
        app, client=("127.0.0.1", 55000), headers={"Authorization": "Bearer owner-test"}
    )
    resp = client.get(f"/akousma/auditum/{cid}?projection=redacted")
    assert resp.status_code == 403
    assert ext_gid not in resp.text

    restricted_archive, restricted_gid = _make_external_tier0_archive(
        tmp_path, "restricted_ext", restricted=True
    )
    isolated_store.put_auditum(restricted_archive)
    restricted_child = record_generation(
        audio_path=child_wav,
        prompt="conditioned on restricted source",
        source_genesis_ids=[restricted_gid],
        store=isolated_store,
    )
    restricted_child["provenance"]["consent_status"] = "owned"
    isolated_store.put(restricted_child)

    for proj in ("full", "redacted"):
        with pytest.raises(PermissionError, match="restricted"):
            export_generation_auditum(
                restricted_child["akousma_id"],
                target_projection=proj,
                owner_authorized=True,
                store=isolated_store,
            )


def test_generate_with_auditum_handoff_propagates_source_genesis_id_into_derivation(
    isolated_store, tmp_path
):
    ext_archive, ext_gid = _make_external_tier0_archive(tmp_path, "handoff_ext")
    isolated_store.put_auditum(ext_archive)

    handoff = derive_prompt_contract_from_auditum(ext_archive)
    assert handoff["source"]["genesis_id"] == ext_gid
    assert "WITHHELD-SPEECH-LABEL" not in handoff["prompt"]
    assert "amphibian chorus" in handoff["prompt"]

    prompt_text = "PRIVATE-HANDOFF-PROMPT-99: " + handoff["prompt"]
    client = TestClient(app)
    gen_resp = client.post(
        "/generate",
        json={
            "provider": "mock",
            "model": "mock-sine",
            "prompt": prompt_text,
            "duration": 0.1,
            "output_name": "auditum-handoff-child",
            "source": handoff["source"],
            "generation_context": {"prompt_contract": {**handoff, "prompt": prompt_text}},
            "remember_to_akousmata": True,
        },
    )
    assert gen_resp.status_code == 200, gen_resp.text
    result = gen_resp.json()
    assert result["status"] == "done"

    import json
    from pathlib import Path

    metadata = json.loads(Path(result["metadata_files"][0]).read_text(encoding="utf-8"))
    cid = metadata["akousma_id"]
    stored = isolated_store.get(cid)
    stored["provenance"]["consent_status"] = "owned"
    isolated_store.put(stored)

    out_path = tmp_path / "handoff-redacted.auditum"
    export_generation_auditum(
        cid,
        output_path=out_path,
        include_audio=False,
        target_projection="redacted",
        owner_authorized=True,
        store=isolated_store,
    )

    report = auditum.verify(out_path, verify_signatures=False)
    assert report.ok, f"auditum.verify failed: {report}"
    _, layers = _extract_bundle_layers(out_path)
    derivations = [layer for layer in layers.values() if layer.get("kind") == "derivation"]
    assert len(derivations) == 1
    assert derivations[0]["source_genesis_ids"] == [ext_gid]
    assert derivations[0]["prompt_sha256"] == hashlib.sha256(prompt_text.encode("utf-8")).hexdigest()
    assert b"PRIVATE-HANDOFF-PROMPT-99" not in out_path.read_bytes()


def _assert_no_sentinels_in_archive(archive_path, tmp_path, sentinels: tuple[bytes, ...], tag: str):
    raw_bytes = archive_path.read_bytes()
    for sentinel in sentinels:
        assert sentinel not in raw_bytes, f"Leaked {sentinel!r} in packed archive ({tag})"
    container = auditum.load_container(archive_path)
    for member_name, payload in container.payloads.items():
        for sentinel in sentinels:
            assert sentinel not in payload, f"Leaked {sentinel!r} in {member_name} ({tag})"
    unpacked = tmp_path / f"unpacked_{tag}.auditum.d"
    auditum.unpack(archive_path, unpacked)
    assert (unpacked / "AUDITUM.md").is_file()
    for file_path in unpacked.rglob("*"):
        if file_path.is_file():
            content = file_path.read_bytes()
            for sentinel in sentinels:
                assert sentinel not in content, f"Leaked {sentinel!r} in {file_path.name} ({tag})"


@pytest.mark.parametrize("projection", ["redacted", "absent"])
def test_public_export_projects_overlays_without_leaking_prompt_or_breaking_import(
    isolated_store, tmp_path, projection
):
    wav = _wav_bytes()
    ungranted_uri = isolated_store.put_audio(wav, ext="wav")
    ungranted = akousma.new_akousma(
        audio={"asset_id": "cap_ov_ungranted", "uri": ungranted_uri, "duration_seconds": 0.05},
        originating_app="oida",
        summary="ungranted source",
    )
    isolated_store.put(ungranted)
    ungranted_gid = isolated_store.put_auditum(
        isolated_store.export_record_as_auditum(
            ungranted["akousma_id"], include_audio=False, local_only=True
        )
    )["genesis_id"]

    secret_prompt = "OVERLAY-SECRET-PROMPT-SENTINEL"
    child_wav = tmp_path / f"ov_child_{projection}.wav"
    child_wav.write_bytes(wav)
    child = record_generation(
        audio_path=child_wav,
        prompt=secret_prompt,
        model="stable-audio-3",
        operation="generate",
        parent_akousma_ids=[ungranted["akousma_id"]],
        retain_audio=False,
        store=isolated_store,
    )
    child["provenance"]["consent_status"] = "owned"
    isolated_store.put(child)
    cid = child["akousma_id"]
    sha_before = isolated_store.record_sha256(cid)

    ov_safe = isolated_store.append_overlay(
        cid,
        kind="summary_rename",
        payload={"summary": "harbor twilight texture"},
        actor="curator",
        reason="public curatorial title",
    )
    isolated_store.append_overlay(
        cid,
        kind="summary_rename",
        parent_overlay_ids=[ov_safe["overlay_id"]],
        payload={
            "summary": (
                f"echo {secret_prompt} {ungranted['akousma_id']} {ungranted_gid}"
            )
        },
        actor="curator",
        reason=f"repeats {secret_prompt} and {ungranted['akousma_id']}",
    )
    isolated_store.append_overlay(
        cid,
        kind="annotation",
        payload={"location_set": {"lat": 6.2442, "lon": -75.5812, "label": "GPS-OV-LEAK"}},
        actor="curator",
    )

    out_path = tmp_path / f"ov_{projection}.auditum"
    export_generation_auditum(
        cid,
        output_path=out_path,
        include_audio=False,
        target_projection=projection,
        owner_authorized=True,
        store=isolated_store,
    )

    report = auditum.verify(out_path, verify_signatures=False)
    assert report.ok, f"auditum.verify failed: {report}"
    manifest, layers = _extract_bundle_layers(out_path)
    assert manifest["projection"] == projection

    sentinels = (
        secret_prompt.encode("utf-8"),
        ungranted["akousma_id"].encode("utf-8"),
        ungranted_gid.encode("utf-8"),
        ungranted_gid.removeprefix("sha256:").encode("utf-8"),
        b"GPS-OV-LEAK",
    )
    _assert_no_sentinels_in_archive(out_path, tmp_path, sentinels, f"ov_{projection}")

    # Re-bound harmless overlay still survives prompt handoff import cleanly
    imported = derive_prompt_contract_from_auditum(out_path)
    assert "harbor twilight texture" in imported["prompt"]
    assert secret_prompt not in imported["prompt"]
    assert ungranted["akousma_id"] not in str(imported)

    # Canonical store record and overlays remain immutable
    assert isolated_store.record_sha256(cid) == sha_before
    assert len(isolated_store.list_overlays(cid)) == 3


def test_export_refuses_parent_archive_colinked_with_incognito_or_ungranted_record(
    isolated_store, tmp_path
):
    from fastapi import HTTPException

    wav = _wav_bytes()
    owned_uri = isolated_store.put_audio(wav, ext="wav")
    owned_parent = akousma.new_akousma(
        audio={"asset_id": "cap_owned_colink", "uri": owned_uri, "duration_seconds": 0.05},
        originating_app="oida",
        summary="owned parent",
    )
    owned_parent["provenance"]["consent_status"] = "owned"
    isolated_store.put(owned_parent)

    incognito = akousma.new_akousma(
        audio={"asset_id": "cap_incognito_colink", "uri": owned_uri, "duration_seconds": 0.05},
        originating_app="oida",
        summary="incognito listen",
        extensions={"oida": {"listening_event": {"privacy_mode": "incognito"}}},
    )
    isolated_store.put(incognito)

    # Build an archive carrying logical_ids for BOTH owned_parent and incognito
    colink_dir = tmp_path / "colink_incognito.auditum.d"
    _, _, colink_gid = auditum.init_bundle(
        colink_dir,
        subject="Shared encounter with owned and incognito identities",
        media_absence={"absence_kind": "not_retained", "attributed_to": "policy"},
        logical_ids=[
            f"urn:sfl:akousma:{owned_parent['akousma_id']}",
            f"urn:sfl:akousma:{incognito['akousma_id']}",
        ],
        profiles=[],
        projection="absent",
        created_at="2026-12-27T06:00:00Z",
    )
    colink_archive = tmp_path / "colink_incognito.auditum"
    auditum.pack(colink_dir, colink_archive)
    isolated_store.put_auditum(colink_archive)

    child_wav = tmp_path / "colink_child.wav"
    child_wav.write_bytes(wav)
    child = record_generation(
        audio_path=child_wav,
        prompt="derived from owned parent only",
        parent_akousma_ids=[owned_parent["akousma_id"]],
        store=isolated_store,
    )
    child["provenance"]["consent_status"] = "owned"
    isolated_store.put(child)

    for proj in ("full", "redacted", "absent"):
        with pytest.raises(HTTPException) as exc:
            export_generation_auditum(
                child["akousma_id"],
                target_projection=proj,
                owner_authorized=True,
                store=isolated_store,
            )
        assert exc.value.status_code == 423

    # Co-linked with a non-incognito ungranted record: omitted on public projections
    owned_parent_2 = akousma.new_akousma(
        audio={"asset_id": "cap_owned_colink2", "uri": owned_uri, "duration_seconds": 0.05},
        originating_app="oida",
        summary="owned parent two",
    )
    owned_parent_2["provenance"]["consent_status"] = "owned"
    isolated_store.put(owned_parent_2)

    ungranted_peer = akousma.new_akousma(
        audio={"asset_id": "cap_ungranted_peer", "uri": owned_uri, "duration_seconds": 0.05},
        originating_app="oida",
        summary="ungranted peer",
    )
    isolated_store.put(ungranted_peer)

    colink2_dir = tmp_path / "colink_ungranted.auditum.d"
    _, _, colink2_gid = auditum.init_bundle(
        colink2_dir,
        subject="Shared encounter with owned and ungranted identities",
        media_absence={"absence_kind": "not_retained", "attributed_to": "policy"},
        logical_ids=[
            f"urn:sfl:akousma:{owned_parent_2['akousma_id']}",
            f"urn:sfl:akousma:{ungranted_peer['akousma_id']}",
        ],
        profiles=[],
        projection="absent",
        created_at="2026-12-27T06:05:00Z",
    )
    colink2_archive = tmp_path / "colink_ungranted.auditum"
    auditum.pack(colink2_dir, colink2_archive)
    isolated_store.put_auditum(colink2_archive)

    child2 = record_generation(
        audio_path=child_wav,
        prompt="derived from owned parent two",
        parent_akousma_ids=[owned_parent_2["akousma_id"]],
        store=isolated_store,
    )
    child2["provenance"]["consent_status"] = "owned"
    isolated_store.put(child2)

    for proj in ("redacted", "absent"):
        out_path = tmp_path / f"colink2_{proj}.auditum"
        export_generation_auditum(
            child2["akousma_id"],
            output_path=out_path,
            include_audio=False,
            target_projection=proj,
            owner_authorized=True,
            store=isolated_store,
        )
        assert auditum.verify(out_path, verify_signatures=False).ok
        _, layers = _extract_bundle_layers(out_path)
        deriv = [layer for layer in layers.values() if layer.get("kind") == "derivation"][0]
        assert "source_genesis_ids" not in deriv
        _assert_no_sentinels_in_archive(
            out_path,
            tmp_path,
            (
                colink2_gid.encode("utf-8"),
                colink2_gid.removeprefix("sha256:").encode("utf-8"),
                ungranted_peer["akousma_id"].encode("utf-8"),
            ),
            f"colink2_{proj}",
        )


@pytest.mark.parametrize("projection", ["redacted", "absent"])
def test_public_export_scrubs_germ_lineage_derivation_actor_and_param_keys(
    isolated_store, tmp_path, projection
):
    wav = _wav_bytes()
    ungranted_uri = isolated_store.put_audio(wav, ext="wav")
    ungranted = akousma.new_akousma(
        audio={"asset_id": "cap_gl_ungranted", "uri": ungranted_uri, "duration_seconds": 0.05},
        originating_app="oida",
        summary="ungranted parent",
    )
    isolated_store.put(ungranted)
    ungranted_gid = isolated_store.put_auditum(
        isolated_store.export_record_as_auditum(
            ungranted["akousma_id"], include_audio=False, local_only=True
        )
    )["genesis_id"]

    secret_prompt = "LINEAGE-SECRET-PROMPT-777"
    cred_bearer = "Bearer supersecrettoken999"
    cred_key = "sk-1234567890abcdef123456"
    local_path = "/Users/private/weights/model.safetensors"

    child_wav = tmp_path / f"gl_child_{projection}.wav"
    child_wav.write_bytes(wav)
    child = akousma.new_akousma(
        audio={
            "asset_id": child_wav.stem,
            "type": "generation",
            "uri": child_wav.resolve().as_uri(),
            "content_hash": "sha256:" + hashlib.sha256(wav).hexdigest(),
        },
        originating_app="germ",
        source_type="generated",
        origin="generated",
        parent_akousma_ids=[ungranted["akousma_id"]],
        operation=f"op-{ungranted['akousma_id']}",
        prompt=secret_prompt,
        model=f"model-{secret_prompt}",
        params={
            "steps": 12,
            f"key_{secret_prompt}": 1,
            f"key_{ungranted['akousma_id']}": 2,
            "safe_note_with_cred": cred_bearer,
            "safe_note_with_path": local_path,
        },
        summary=f"germ generate: {secret_prompt}",
        extensions={
            "germ.lineage": {
                "organism_id": f"org-{secret_prompt}",
                "operation": f"op-{secret_prompt}",
                "organism_parents": ["org_ok", f"org-{ungranted['akousma_id']}"],
                "generation_index": 2,
                "model": f"model-{ungranted_gid}",
                "provider": cred_key,
                "germinator_mode": f"mode-{secret_prompt}",
                "seed": 42,
                "has_latents": True,
                "operation_params": {
                    "cfg_scale": 3.5,
                    f"opkey_{ungranted_gid}": "val",
                    "bad_val": secret_prompt,
                },
                "unlisted_extra": secret_prompt,
            }
        },
    )
    child["provenance"]["consent_status"] = "owned"
    child["provenance"]["device"] = f"dev-{secret_prompt}"
    child["provenance"]["capture_conditions"] = cred_key
    isolated_store.put(child)
    cid = child["akousma_id"]

    out_path = tmp_path / f"gl_{projection}.auditum"
    export_generation_auditum(
        cid,
        output_path=out_path,
        include_audio=False,
        target_projection=projection,
        owner_authorized=True,
        store=isolated_store,
    )

    report = auditum.verify(out_path, verify_signatures=False)
    assert report.ok, f"auditum.verify failed: {report}"
    _, layers = _extract_bundle_layers(out_path)
    deriv = [layer for layer in layers.values() if layer.get("kind") == "derivation"][0]
    assert deriv["operation"] == "generate"
    assert deriv["actor"]["id"] == "germ"
    assert deriv["prompt_sha256"] == hashlib.sha256(secret_prompt.encode("utf-8")).hexdigest()
    assert deriv["parameters"]["steps"] == 12
    assert deriv["parameters"]["seed"] == 42
    assert deriv["parameters"]["cfg_scale"] == 3.5

    sentinels = (
        secret_prompt.encode("utf-8"),
        ungranted["akousma_id"].encode("utf-8"),
        ungranted_gid.encode("utf-8"),
        ungranted_gid.removeprefix("sha256:").encode("utf-8"),
        b"supersecrettoken999",
        cred_key.encode("utf-8"),
        local_path.encode("utf-8"),
        b"unlisted_extra",
    )
    _assert_no_sentinels_in_archive(out_path, tmp_path, sentinels, f"gl_{projection}")


@pytest.mark.parametrize("projection", ["redacted", "absent"])
def test_public_export_independently_authorizes_auto_linked_and_explicit_relations(
    isolated_store, tmp_path, projection
):
    shared_wav = _wav_bytes(seconds=0.06)

    # Identical audio record with NO export consent -> record_generation auto-links same_source_as
    ungranted_uri = isolated_store.put_audio(shared_wav, ext="wav")
    ungranted_holder = akousma.new_akousma(
        audio={
            "asset_id": "cap_same_audio_ungranted",
            "uri": ungranted_uri,
            "content_hash": "sha256:" + hashlib.sha256(shared_wav).hexdigest(),
            "duration_seconds": 0.06,
        },
        originating_app="oida",
        summary="earlier ungranted holder",
    )
    isolated_store.put(ungranted_holder)

    incognito_rel = akousma.new_akousma(
        audio={"asset_id": "cap_incognito_rel", "uri": ungranted_uri, "duration_seconds": 0.06},
        originating_app="oida",
        summary="incognito sibling",
        extensions={"oida": {"listening_event": {"privacy_mode": "incognito"}}},
    )
    isolated_store.put(incognito_rel)

    granted_rel = akousma.new_akousma(
        audio={"asset_id": "cap_granted_rel", "uri": ungranted_uri, "duration_seconds": 0.06},
        originating_app="oida",
        summary="public sibling",
    )
    granted_rel["provenance"]["consent_status"] = "owned"
    isolated_store.put(granted_rel)

    child_wav = tmp_path / f"rel_child_{projection}.wav"
    child_wav.write_bytes(shared_wav)
    child = record_generation(
        audio_path=child_wav,
        prompt="cultivated sibling sound",
        model="stable-audio-3",
        operation="generate",
        relations=[
            {"type": "variant_of", "target_akousma_id": incognito_rel["akousma_id"]},
            {"type": "series_with", "target_akousma_id": granted_rel["akousma_id"]},
        ],
        retain_audio=False,
        store=isolated_store,
    )
    child["provenance"]["consent_status"] = "owned"
    isolated_store.put(child)
    cid = child["akousma_id"]

    # Confirm canonical record DID auto-link same_source_as to the ungranted holder
    stored_rels = child["lineage"].get("relations") or []
    assert any(
        r.get("type") == "same_source_as"
        and r.get("target_akousma_id") == ungranted_holder["akousma_id"]
        for r in stored_rels
    )

    # Also append a relation overlay targeting the ungranted holder
    isolated_store.append_overlay(
        cid,
        kind="relation",
        payload={"type": "variant_of", "target_akousma_id": ungranted_holder["akousma_id"]},
        actor="curator",
    )

    out_path = tmp_path / f"rel_{projection}.auditum"
    export_generation_auditum(
        cid,
        output_path=out_path,
        include_audio=False,
        target_projection=projection,
        owner_authorized=True,
        store=isolated_store,
    )

    report = auditum.verify(out_path, verify_signatures=False)
    assert report.ok, f"auditum.verify failed: {report}"
    manifest, layers = _extract_bundle_layers(out_path)
    genesis = layers[manifest["genesis_id"]]
    profile_rels = genesis["ext"]["org.sonicfieldlabs.akousma/1"]["lineage"].get("relations") or []
    assert [r["target_akousma_id"] for r in profile_rels] == [granted_rel["akousma_id"]]

    sentinels = (
        ungranted_holder["akousma_id"].encode("utf-8"),
        incognito_rel["akousma_id"].encode("utf-8"),
    )
    _assert_no_sentinels_in_archive(out_path, tmp_path, sentinels, f"rel_{projection}")


def test_derive_prompt_contract_from_auditum_skips_all_non_known_value_statuses(tmp_path):
    ext_dir = tmp_path / "value_status_tier0.auditum.d"
    _, _, genesis_id = auditum.init_bundle(
        ext_dir,
        subject="Value status filtering encounter",
        media_absence={"absence_kind": "not_retained", "attributed_to": "policy"},
        profiles=[],
        projection="absent",
        created_at="2026-12-27T07:00:00Z",
    )
    auditum.append_layer(
        ext_dir,
        {
            "kind": "observation",
            "listener": {"type": "model", "id": "classifier-1"},
            "time_basis": "unanchored",
            "tiers": [
                {
                    "name": "events",
                    "events": [
                        {"label": "legacy chirp", "basis": "inferred"},
                        {"label": "known bell", "value_status": "known", "basis": "measured"},
                        {
                            "label": "SKIP-WITHHELD",
                            "value_status": "withheld",
                            "absence_reason": "privacy",
                        },
                        {
                            "label": "SKIP-UNKNOWN",
                            "value_status": "unknown",
                            "absence_reason": "low-snr",
                        },
                        {
                            "label": "SKIP-UNAVAILABLE",
                            "value_status": "unavailable",
                            "absence_reason": "sensor-offline",
                        },
                        {
                            "label": "SKIP-NOT-APPLICABLE",
                            "value_status": "not_applicable",
                            "absence_reason": "outside-band",
                        },
                    ],
                }
            ],
        },
        parent_ids=[genesis_id],
        created_at="2026-12-27T07:01:00Z",
    )
    archive_path = tmp_path / "value_status_tier0.auditum"
    auditum.pack(ext_dir, archive_path)

    contract = derive_prompt_contract_from_auditum(archive_path)
    assert "legacy chirp" in contract["prompt"]
    assert "known bell" in contract["prompt"]
    for skipped in ("SKIP-WITHHELD", "SKIP-UNKNOWN", "SKIP-UNAVAILABLE", "SKIP-NOT-APPLICABLE"):
        assert skipped not in contract["prompt"]
        assert skipped not in str(contract["evidence"])


@pytest.mark.parametrize("projection", ["redacted", "absent"])
def test_private_scoped_overlays_omitted_from_public_projections_and_import(
    isolated_store, tmp_path, projection
):
    wav = _wav_bytes()
    child_wav = tmp_path / f"priv_ov_{projection}.wav"
    child_wav.write_bytes(wav)
    child = record_generation(
        audio_path=child_wav,
        prompt="base generation prompt",
        model="stable-audio-3",
        operation="generate",
        retain_audio=False,
        store=isolated_store,
    )
    child["provenance"]["consent_status"] = "owned"
    isolated_store.put(child)
    cid = child["akousma_id"]

    ov_public = isolated_store.append_overlay(
        cid,
        kind="summary_rename",
        payload={"summary": "public stone courtyard"},
        actor="curator",
    )
    ov_vis_priv = isolated_store.append_overlay(
        cid,
        kind="summary_rename",
        parent_overlay_ids=[ov_public["overlay_id"]],
        payload={"summary": "PRIVATE-VISIBILITY-SENTINEL", "visibility": "private"},
        actor="curator",
    )
    ov_aud_local = isolated_store.append_overlay(
        cid,
        kind="summary_rename",
        parent_overlay_ids=[ov_vis_priv["overlay_id"]],
        payload={"summary": "OWNER-LOCAL-AUDIENCE-SENTINEL", "audience": "owner_local"},
        actor="curator",
    )
    ov_bool_priv = isolated_store.append_overlay(
        cid,
        kind="summary_rename",
        parent_overlay_ids=[ov_aud_local["overlay_id"]],
        payload={
            "summary": "BOOL-PRIVATE-SENTINEL",
            "data": {"private": True, "scope": "restricted"},
        },
        actor="curator",
    )
    isolated_store.append_overlay(
        cid,
        kind="annotation",
        parent_overlay_ids=[ov_bool_priv["overlay_id"]],
        payload={"akousmata_curation": {"tags_set": ["courtyard"]}},
        actor="curator",
    )

    out_path = tmp_path / f"priv_ov_{projection}.auditum"
    export_generation_auditum(
        cid,
        output_path=out_path,
        include_audio=False,
        target_projection=projection,
        owner_authorized=True,
        store=isolated_store,
    )
    report = auditum.verify(out_path, verify_signatures=False)
    assert report.ok, f"auditum.verify failed: {report}"

    sentinels = (
        b"PRIVATE-VISIBILITY-SENTINEL",
        b"OWNER-LOCAL-AUDIENCE-SENTINEL",
        b"BOOL-PRIVATE-SENTINEL",
        ov_vis_priv["overlay_id"].encode("utf-8"),
        ov_aud_local["overlay_id"].encode("utf-8"),
        ov_bool_priv["overlay_id"].encode("utf-8"),
    )
    _assert_no_sentinels_in_archive(out_path, tmp_path, sentinels, f"priv_ov_{projection}")

    # Only the 2 non-private overlays produce annotation layers
    _, layers = _extract_bundle_layers(out_path)
    ann_layers = [layer for layer in layers.values() if layer.get("kind") == "annotation"]
    assert len(ann_layers) == 2

    imported = derive_prompt_contract_from_auditum(out_path)
    assert "public stone courtyard" in imported["prompt"]
    for leaked in (
        "PRIVATE-VISIBILITY-SENTINEL",
        "OWNER-LOCAL-AUDIENCE-SENTINEL",
        "BOOL-PRIVATE-SENTINEL",
    ):
        assert leaked not in imported["prompt"]
        assert leaked not in str(imported)


def test_ledger_query_failure_fails_closed_and_rejected_linked_id_scrubbed(
    isolated_store, tmp_path, monkeypatch
):
    wav = _wav_bytes()
    uri = isolated_store.put_audio(wav, ext="wav")
    owned = akousma.new_akousma(
        audio={"asset_id": "cap_ledger_owned", "uri": uri, "duration_seconds": 0.05},
        originating_app="oida",
        summary="owned parent",
    )
    owned["provenance"]["consent_status"] = "owned"
    isolated_store.put(owned)

    ungranted = akousma.new_akousma(
        audio={"asset_id": "cap_ledger_ungranted", "uri": uri, "duration_seconds": 0.05},
        originating_app="oida",
        summary="ungranted co-linked peer",
    )
    isolated_store.put(ungranted)

    colink_dir = tmp_path / "colink_scrub.auditum.d"
    _, _, colink_gid = auditum.init_bundle(
        colink_dir,
        subject="Shared encounter for linked scrubbing",
        media_absence={"absence_kind": "not_retained", "attributed_to": "policy"},
        logical_ids=[
            f"urn:sfl:akousma:{owned['akousma_id']}",
            f"urn:sfl:akousma:{ungranted['akousma_id']}",
        ],
        profiles=[],
        projection="absent",
        created_at="2026-12-27T08:00:00Z",
    )
    colink_archive = tmp_path / "colink_scrub.auditum"
    auditum.pack(colink_dir, colink_archive)
    isolated_store.put_auditum(colink_archive)

    child_wav = tmp_path / "ledger_child.wav"
    child_wav.write_bytes(wav)
    child = record_generation(
        audio_path=child_wav,
        prompt="quiet mist",
        model="stable-audio-3",
        operation="generate",
        parent_akousma_ids=[owned["akousma_id"]],
        summary=f"note mentioning {ungranted['akousma_id']} and urn:sfl:akousma:{ungranted['akousma_id']}",
        params={"steps": 8, "peer_ref": ungranted["akousma_id"]},
        store=isolated_store,
    )
    child["provenance"]["consent_status"] = "owned"
    isolated_store.put(child)
    cid = child["akousma_id"]

    # 1. Public export scrubs BOTH the excluded archive's genesis_id AND its ungranted linked akousma_id
    for proj in ("redacted", "absent"):
        out_path = tmp_path / f"linked_scrub_{proj}.auditum"
        export_generation_auditum(
            cid,
            output_path=out_path,
            include_audio=False,
            target_projection=proj,
            owner_authorized=True,
            store=isolated_store,
        )
        assert auditum.verify(out_path, verify_signatures=False).ok
        _assert_no_sentinels_in_archive(
            out_path,
            tmp_path,
            (
                colink_gid.encode("utf-8"),
                colink_gid.removeprefix("sha256:").encode("utf-8"),
                ungranted["akousma_id"].encode("utf-8"),
            ),
            f"linked_scrub_{proj}",
        )

    # 2. Denied / failing SQLite identity-ledger read MUST fail closed (never fail open to authorized)
    import sqlite3

    real_conn = isolated_store.conn

    class _DeniedIdentityLedgerConn:
        def execute(self, sql, *args, **kwargs):
            if "auditum_identities" in sql:
                raise sqlite3.OperationalError("identity ledger read denied")
            return real_conn.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(real_conn, name)

    monkeypatch.setattr(isolated_store, "conn", _DeniedIdentityLedgerConn())
    for proj in ("full", "redacted", "absent"):
        with pytest.raises(PermissionError, match="ledger unavailable"):
            export_generation_auditum(
                cid,
                target_projection=proj,
                owner_authorized=True,
                store=isolated_store,
            )


@pytest.mark.parametrize("projection", ["redacted", "absent"])
def test_public_export_scrubs_listening_contract_capture_non_dict_lineage_and_refuses_dirty_covenant(
    isolated_store, tmp_path, projection
):
    wav = _wav_bytes()
    secret_prompt = "CONTRACT-CAPTURE-SENTINEL-888"
    child_wav = tmp_path / f"cc_{projection}.wav"
    child_wav.write_bytes(wav)
    child = akousma.new_akousma(
        audio={
            "asset_id": child_wav.stem,
            "type": "generation",
            "uri": child_wav.resolve().as_uri(),
            "content_hash": "sha256:" + hashlib.sha256(wav).hexdigest(),
        },
        originating_app="germ",
        source_type="generated",
        origin="generated",
        operation="generate",
        prompt=secret_prompt,
        model="stable-audio-3",
        summary=f"germ generate: {secret_prompt}",
        capture={
            "direction": "past",
            "window_seconds": 5,
            "device": f"mic-{secret_prompt}",
            "apparatus": {"model": f"app-{secret_prompt}"},
        },
        listening={
            "germ.prompt-source": {
                "contract": f"germ/{secret_prompt}",
                "created_at": "2026-12-27T09:00:00Z",
                "summary": "Prompt and provenance context used to cultivate this sound.",
                "payload": {"summary": "Prompt and provenance context used to cultivate this sound."},
            },
            "akouo.describe": {
                "contract": f"akouo/{secret_prompt}",
                "created_at": "2026-12-27T09:00:00Z",
                "payload": {"summary": "safe resonant shimmer"},
            },
        },
        extensions={
            "germ.lineage": f"non-dict-{secret_prompt}",
        },
    )
    child["provenance"]["consent_status"] = "owned"
    isolated_store.put(child)
    cid = child["akousma_id"]

    out_path = tmp_path / f"cc_{projection}.auditum"
    export_generation_auditum(
        cid,
        output_path=out_path,
        include_audio=False,
        target_projection=projection,
        owner_authorized=True,
        store=isolated_store,
    )
    assert auditum.verify(out_path, verify_signatures=False).ok
    _assert_no_sentinels_in_archive(
        out_path, tmp_path, (secret_prompt.encode("utf-8"),), f"cc_{projection}"
    )

    # Mandatory covenant ID echoing prompt prose must fail closed on public export
    cov_child = akousma.new_akousma(
        audio={
            "asset_id": f"{child_wav.stem}_cov",
            "type": "generation",
            "uri": child_wav.resolve().as_uri(),
            "content_hash": "sha256:" + hashlib.sha256(wav).hexdigest(),
        },
        originating_app="germ",
        source_type="generated",
        origin="generated",
        operation="generate",
        prompt=secret_prompt,
        model="stable-audio-3",
        covenant=akousma.covenant(f"cov-{secret_prompt}"),
    )
    cov_child["provenance"]["consent_status"] = "owned"
    isolated_store.put(cov_child)

    with pytest.raises(PermissionError, match="Governance attribution"):
        export_generation_auditum(
            cov_child["akousma_id"],
            include_audio=False,
            target_projection=projection,
            owner_authorized=True,
            store=isolated_store,
        )


@pytest.mark.parametrize("projection", ["redacted", "absent"])
def test_public_export_verifies_relation_target_layer_id_and_scrubs_event_ids(
    isolated_store, tmp_path, projection
):
    wav = _wav_bytes()
    uri = isolated_store.put_audio(wav, ext="wav")

    granted = akousma.new_akousma(
        audio={"asset_id": "cap_rel_layer_granted", "uri": uri, "duration_seconds": 0.05},
        originating_app="oida",
        summary="granted target",
    )
    granted["provenance"]["consent_status"] = "owned"
    isolated_store.put(granted)
    granted_raw = isolated_store.export_record_as_auditum(
        granted["akousma_id"], include_audio=False, local_only=True
    )
    granted_sum = isolated_store.put_auditum(granted_raw)
    granted_gid = granted_sum["genesis_id"]

    # Forgotten encounter whose genesis_id is smuggled as target_layer_id
    forgotten_archive, forgotten_gid = _make_external_tier0_archive(tmp_path, "forgotten_rel_layer")
    isolated_store.put_auditum(forgotten_archive)
    isolated_store.forget_auditum(forgotten_gid, actor="owner", reason="withdrawn")

    ungranted = akousma.new_akousma(
        audio={"asset_id": "cap_rel_event_ungranted", "uri": uri, "duration_seconds": 0.05},
        originating_app="oida",
        summary="ungranted target",
    )
    isolated_store.put(ungranted)

    child_wav = tmp_path / f"rel_lid_{projection}.wav"
    child_wav.write_bytes(wav)
    child = akousma.new_akousma(
        audio={
            "asset_id": child_wav.stem,
            "type": "generation",
            "uri": child_wav.resolve().as_uri(),
            "content_hash": "sha256:" + hashlib.sha256(wav).hexdigest(),
        },
        originating_app="germ",
        source_type="generated",
        origin="generated",
        operation="generate",
        prompt="relation target layer test",
        model="stable-audio-3",
        relations=[
            {
                "type": "variant_of",
                "target_akousma_id": ungranted["akousma_id"],
            },
        ],
    )
    child["lineage"]["event_ids"] = [
        "evt_safe_01",
        f"evt_{ungranted['akousma_id']}",
        f"evt_{forgotten_gid}",
    ]
    child["provenance"]["consent_status"] = "owned"
    isolated_store.put(child)
    cid = child["akousma_id"]

    # Append a relation overlay carrying both a forgotten target_layer_id and a verified target_layer_id
    isolated_store.append_overlay(
        cid,
        kind="relation",
        payload={
            "relations": [
                {
                    "type": "series_with",
                    "target_akousma_id": granted["akousma_id"],
                    "target_layer_id": forgotten_gid,
                },
                {
                    "type": "variant_of",
                    "target_akousma_id": granted["akousma_id"],
                    "target_layer_id": granted_gid,
                },
                {
                    "type": "variant_of",
                    "target_akousma_id": ungranted["akousma_id"],
                },
            ]
        },
        actor="curator",
    )

    out_path = tmp_path / f"rel_lid_{projection}.auditum"
    export_generation_auditum(
        cid,
        output_path=out_path,
        include_audio=False,
        target_projection=projection,
        owner_authorized=True,
        store=isolated_store,
    )
    assert auditum.verify(out_path, verify_signatures=False).ok
    manifest, layers = _extract_bundle_layers(out_path)
    profile_lineage = layers[manifest["genesis_id"]]["ext"]["org.sonicfieldlabs.akousma/1"][
        "lineage"
    ]
    assert "relations" not in profile_lineage
    assert profile_lineage["event_ids"] == ["evt_safe_01"]

    rel_ann = [
        layer
        for layer in layers.values()
        if layer.get("kind") == "annotation" and layer.get("annotation_type") == "relation"
    ]
    assert len(rel_ann) == 1
    emitted_rels = rel_ann[0]["relations"]
    assert len(emitted_rels) == 2
    assert "target_layer_id" not in emitted_rels[0]
    assert emitted_rels[1]["target_layer_id"] == granted_gid

    sentinels = (
        forgotten_gid.encode("utf-8"),
        forgotten_gid.removeprefix("sha256:").encode("utf-8"),
        ungranted["akousma_id"].encode("utf-8"),
    )
    _assert_no_sentinels_in_archive(out_path, tmp_path, sentinels, f"rel_lid_{projection}")


def test_public_export_preserves_curator_summary_rename_curation_distinct_ids_and_binds_disclosure(
    isolated_store, tmp_path
):
    wav = _wav_bytes()
    uri = isolated_store.put_audio(wav, ext="wav")
    granted_rel = akousma.new_akousma(
        audio={"asset_id": "cap_cur_granted", "uri": uri, "duration_seconds": 0.05},
        originating_app="oida",
        summary="granted peer",
    )
    granted_rel["provenance"]["consent_status"] = "owned"
    isolated_store.put(granted_rel)

    child_wav = tmp_path / "cur_child.wav"
    child_wav.write_bytes(wav)
    child = record_generation(
        audio_path=child_wav,
        prompt="CURATOR-SECRET-PROMPT-555",
        model="stable-audio-3",
        operation="generate",
        tags=["initial"],
        relations=[{"type": "series_with", "target_akousma_id": granted_rel["akousma_id"]}],
        retain_audio=False,
        store=isolated_store,
    )
    child["provenance"]["consent_status"] = "owned"
    isolated_store.put(child)
    cid = child["akousma_id"]

    # 1. Akousmata curator summary_rename clearing summary, replacing tags, and removing authorized relation
    ov_cur = isolated_store.append_overlay(
        cid,
        kind="summary_rename",
        payload={
            "akousmata_curation": {
                "summary_cleared": True,
                "tags_set": ["curated-wind"],
                "relation_remove": {
                    "type": "series_with",
                    "target_akousma_id": granted_rel["akousma_id"],
                },
                "edited_at": "2026-12-27T10:00:00Z",
            }
        },
        actor="akousmata:curation",
        created_at="2026-12-27T10:00:00Z",
    )
    # 2. Two distinct concurrent sibling overlays at the exact same parent + timestamp that
    #    both redact to empty payload
    ov_sib1 = isolated_store.append_overlay(
        cid,
        kind="annotation",
        parent_overlay_ids=[ov_cur["overlay_id"]],
        payload={"location_set": {"lat": 6.2, "lon": -75.5, "label": "SIB-GPS-1"}},
        actor="curator",
        created_at="2026-12-27T10:01:00Z",
    )
    ov_sib2 = isolated_store.append_overlay(
        cid,
        kind="annotation",
        parent_overlay_ids=[ov_cur["overlay_id"]],
        payload={"location_set": {"lat": 6.3, "lon": -75.6, "label": "SIB-GPS-2"}},
        actor="curator",
        created_at="2026-12-27T10:01:00Z",
    )
    assert ov_sib1["overlay_id"] != ov_sib2["overlay_id"]

    out_path = tmp_path / "cur_redacted.auditum"
    export_generation_auditum(
        cid,
        output_path=out_path,
        include_audio=False,
        target_projection="redacted",
        owner_authorized=True,
        store=isolated_store,
    )
    report = auditum.verify(out_path, verify_signatures=False)
    assert report.ok, f"auditum.verify failed: {report}"

    manifest, layers = _extract_bundle_layers(out_path)
    ann_layers = [layer for layer in layers.values() if layer.get("kind") == "annotation"]
    # All 3 overlays survive with 3 DISTINCT projected overlay IDs (siblings never collide!)
    assert len(ann_layers) == 3
    proj_ids = [
        layer["ext"]["org.sonicfieldlabs.akousma/1"]["overlay_id"] for layer in ann_layers
    ]
    assert len(set(proj_ids)) == 3

    # Curator operations on summary_rename survive cleanly when folded!
    folded = auditum_to_akousma(out_path, verify_signatures=False, apply_overlays=True)
    assert "summary" not in folded
    assert folded["tags"] == ["curated-wind"]
    assert not folded["lineage"].get("relations")

    # Prompt import honors summary_cleared + tags_set ("curated-wind") without leaking prompt
    imported = derive_prompt_contract_from_auditum(out_path)
    assert imported["prompt"] == "curated-wind"
    assert "CURATOR-SECRET-PROMPT-555" not in str(imported)

    # Verify the stripped owner_local disclosure cryptographically commits to the exact
    # original overlay IDs and digests (while original IDs never leak into public bytes!)
    cur_proj_id = [
        layer["ext"]["org.sonicfieldlabs.akousma/1"]["overlay_id"]
        for layer in ann_layers
        if layer["ext"]["org.sonicfieldlabs.akousma/1"]["overlay_kind"] == "summary_rename"
    ][0]
    sib_by_proj = {
        layer["ext"]["org.sonicfieldlabs.akousma/1"]["overlay_id"]: layer[
            "ext"
        ]["org.sonicfieldlabs.akousma/1"]
        for layer in ann_layers
        if layer["ext"]["org.sonicfieldlabs.akousma/1"]["payload"] == {}
    }
    assert len(sib_by_proj) == 2
    genesis_ts = layers[manifest["genesis_id"]]["created_at"]
    deriv = [layer for layer in layers.values() if layer.get("kind") == "derivation"][0]
    receipt = [
        layer
        for layer in layers.values()
        if layer.get("kind") == "governance" and layer.get("subtype") == "projection_receipt"
    ][0]

    target_sha = layers[manifest["genesis_id"]]["ext"]["org.sonicfieldlabs.akousma/1"][
        "legacy_source_sha256"
    ]
    ordered_sibs = sorted(
        (ov_sib1, ov_sib2),
        key=lambda o: (o["created_at"], o["overlay_id"]),
    )
    expected_refs = []
    for orig in ordered_sibs:
        body = {
            "contract": orig["contract"],
            "target_akousma_id": cid,
            "target_record_sha256": target_sha,
            "parent_overlay_ids": [cur_proj_id],
            "kind": "annotation",
            "created_at": orig["created_at"],
            "actor": orig["actor"],
            "payload": {},
        }
        salt = hashlib.sha256(
            f"germ-public-overlay-v1:{orig['overlay_id']}".encode("utf-8")
        ).hexdigest()
        expected_pid = auditum.sha256_jcs(
            {"projected_overlay": body, "source_overlay_digest": salt}
        )
        assert expected_pid in sib_by_proj
        expected_refs.append(
            {
                "original_overlay_id": orig["overlay_id"],
                "original_overlay_sha256": auditum.sha256_jcs_hex(orig),
                "projected_overlay_id": expected_pid,
                "status": "projected_redacted",
            }
        )
    expected_disc = {
        "schema": "auditum.disclosure/1",
        "audience": "owner_local",
        "category": "private_note",
        "created_at": genesis_ts,
        "payload": {
            "redacted_overlay_count": 2,
            "redacted_overlays": expected_refs,
        },
        "redaction_hint": {
            "absence_kind": "refused",
            "subject": "derivation.redacted_overlays",
            "attributed_to": "germ",
        },
    }
    expected_disc_id = auditum.sha256_jcs(expected_disc)
    assert expected_disc_id in deriv["disclosures"]
    assert expected_disc_id in receipt["stripped_disclosure_ids"]

    _assert_no_sentinels_in_archive(
        out_path,
        tmp_path,
        (
            b"CURATOR-SECRET-PROMPT-555",
            b"SIB-GPS-1",
            b"SIB-GPS-2",
            ov_cur["overlay_id"].encode("utf-8"),
            ov_sib1["overlay_id"].encode("utf-8"),
            ov_sib2["overlay_id"].encode("utf-8"),
        ),
        "cur_redacted",
    )


@pytest.mark.parametrize("projection", ["redacted", "absent"])
def test_overlays_with_direct_or_nested_private_field_keys_omit_sibling_summary(
    isolated_store, tmp_path, projection
):
    wav = _wav_bytes()
    child_wav = tmp_path / f"priv_keys_{projection}.wav"
    child_wav.write_bytes(wav)
    child = record_generation(
        audio_path=child_wav,
        prompt="base courtyard prompt",
        model="stable-audio-3",
        operation="generate",
        retain_audio=False,
        store=isolated_store,
    )
    child["provenance"]["consent_status"] = "owned"
    isolated_store.put(child)
    cid = child["akousma_id"]

    ov_public = isolated_store.append_overlay(
        cid,
        kind="summary_rename",
        payload={"summary": "public terracotta hall"},
        actor="curator",
    )
    ov_direct_priv = isolated_store.append_overlay(
        cid,
        kind="summary_rename",
        parent_overlay_ids=[ov_public["overlay_id"]],
        payload={
            "summary": "SIBLING-DIRECT-PRIVATE-NOTE-LEAK",
            "private_note": "owner journal entry",
        },
        actor="curator",
    )
    ov_nested_priv = isolated_store.append_overlay(
        cid,
        kind="summary_rename",
        parent_overlay_ids=[ov_direct_priv["overlay_id"]],
        payload={
            "summary": "SIBLING-NESTED-HUMAN-PROFILE-LEAK",
            "data": {"human_profile": {"listener": "owner-only"}},
        },
        actor="curator",
    )
    isolated_store.append_overlay(
        cid,
        kind="annotation",
        parent_overlay_ids=[ov_nested_priv["overlay_id"]],
        payload={"akousmata_curation": {"tags_set": ["terracotta"]}},
        actor="curator",
    )

    out_path = tmp_path / f"priv_keys_{projection}.auditum"
    export_generation_auditum(
        cid,
        output_path=out_path,
        include_audio=False,
        target_projection=projection,
        owner_authorized=True,
        store=isolated_store,
    )
    report = auditum.verify(out_path, verify_signatures=False)
    assert report.ok, f"auditum.verify failed: {report}"

    _, layers = _extract_bundle_layers(out_path)
    ann_layers = [layer for layer in layers.values() if layer.get("kind") == "annotation"]
    assert len(ann_layers) == 2

    sentinels = (
        b"SIBLING-DIRECT-PRIVATE-NOTE-LEAK",
        b"SIBLING-NESTED-HUMAN-PROFILE-LEAK",
        b"owner journal entry",
        b"owner-only",
        ov_direct_priv["overlay_id"].encode("utf-8"),
        ov_nested_priv["overlay_id"].encode("utf-8"),
    )
    _assert_no_sentinels_in_archive(out_path, tmp_path, sentinels, f"priv_keys_{projection}")

    imported = derive_prompt_contract_from_auditum(out_path)
    assert "public terracotta hall" in imported["prompt"]
    assert "SIBLING-DIRECT-PRIVATE-NOTE-LEAK" not in str(imported)
    assert "SIBLING-NESTED-HUMAN-PROFILE-LEAK" not in str(imported)


@pytest.mark.parametrize("projection", ["redacted", "absent"])
def test_relation_only_authorization_scrubs_rejected_linked_id_and_fails_closed_on_ledger_error(
    isolated_store, tmp_path, monkeypatch, projection
):
    import sqlite3

    wav = _wav_bytes()
    uri = isolated_store.put_audio(wav, ext="wav")
    owned_peer = akousma.new_akousma(
        audio={"asset_id": f"rel_only_owned_{projection}", "uri": uri, "duration_seconds": 0.05},
        originating_app="oida",
        summary="owned peer",
    )
    owned_peer["provenance"]["consent_status"] = "owned"
    isolated_store.put(owned_peer)

    ungranted_peer = akousma.new_akousma(
        audio={
            "asset_id": f"rel_only_ungranted_{projection}",
            "uri": uri,
            "duration_seconds": 0.05,
        },
        originating_app="oida",
        summary="ungranted peer",
    )
    isolated_store.put(ungranted_peer)

    rel_dir = tmp_path / f"rel_colink_{projection}.auditum.d"
    _, _, rel_gid = auditum.init_bundle(
        rel_dir,
        subject="Co-linked relation target archive",
        media_absence={"absence_kind": "not_retained", "attributed_to": "policy"},
        logical_ids=[
            f"urn:sfl:akousma:{owned_peer['akousma_id']}",
            f"urn:sfl:akousma:{ungranted_peer['akousma_id']}",
        ],
        profiles=[],
        projection="absent",
        created_at="2026-12-27T08:30:00Z",
    )
    rel_archive = tmp_path / f"rel_colink_{projection}.auditum"
    auditum.pack(rel_dir, rel_archive)
    isolated_store.put_auditum(rel_archive)

    child_wav = tmp_path / f"rel_only_child_{projection}.wav"
    child_wav.write_bytes(wav)
    rejected_aid = ungranted_peer["akousma_id"]
    child = akousma.new_akousma(
        audio={
            "asset_id": child_wav.stem,
            "type": "generation",
            "uri": child_wav.resolve().as_uri(),
            "content_hash": "sha256:" + hashlib.sha256(wav).hexdigest(),
        },
        originating_app="germ",
        source_type="generated",
        origin="generated",
        operation="generate",
        prompt="quiet bronze bell",
        model="stable-audio-3",
        summary=f"note echoing {rejected_aid} and urn:sfl:akousma:{rejected_aid}",
        params={"steps": 6, "linked_ref": rejected_aid},
    )
    child["lineage"]["event_ids"] = ["evt_safe_rel", f"evt_{rejected_aid}"]
    child["provenance"]["consent_status"] = "owned"
    isolated_store.put(child)
    cid = child["akousma_id"]

    # Reference the co-linked archive ONLY via a relation overlay (not as a parent or source)
    isolated_store.append_overlay(
        cid,
        kind="relation",
        payload={
            "relations": [
                {
                    "type": "variant_of",
                    "target_genesis_id": rel_gid,
                },
                {
                    "type": "series_with",
                    "target_akousma_id": owned_peer["akousma_id"],
                },
            ]
        },
        actor="curator",
    )

    out_path = tmp_path / f"rel_only_{projection}.auditum"
    export_generation_auditum(
        cid,
        output_path=out_path,
        include_audio=False,
        target_projection=projection,
        owner_authorized=True,
        store=isolated_store,
    )
    assert auditum.verify(out_path, verify_signatures=False).ok
    manifest, layers = _extract_bundle_layers(out_path)
    profile = layers[manifest["genesis_id"]]["ext"]["org.sonicfieldlabs.akousma/1"]
    assert profile["lineage"]["event_ids"] == ["evt_safe_rel"]
    deriv = [layer for layer in layers.values() if layer.get("kind") == "derivation"][0]
    assert deriv["parameters"].get("steps") == 6
    assert "linked_ref" not in deriv["parameters"]

    sentinels = (
        rejected_aid.encode("utf-8"),
        f"urn:sfl:akousma:{rejected_aid}".encode("utf-8"),
        rel_gid.encode("utf-8"),
        rel_gid.removeprefix("sha256:").encode("utf-8"),
    )
    _assert_no_sentinels_in_archive(out_path, tmp_path, sentinels, f"rel_only_{projection}")

    # Failing identity ledger reads during relation authorization MUST raise PermissionError
    # and refuse to emit any archive.
    real_conn = isolated_store.conn

    class _DeniedRelConn:
        def execute(self, sql, *args, **kwargs):
            if "auditum_identities" in sql:
                raise sqlite3.OperationalError("relation identity ledger denied")
            return real_conn.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(real_conn, name)

    with monkeypatch.context() as mp:
        mp.setattr(isolated_store, "conn", _DeniedRelConn())
        blocked_out = tmp_path / f"rel_blocked_conn_{projection}.auditum"
        with pytest.raises(PermissionError, match="ledger unavailable"):
            export_generation_auditum(
                cid,
                output_path=blocked_out,
                include_audio=False,
                target_projection=projection,
                owner_authorized=True,
                store=isolated_store,
            )
        assert not blocked_out.exists()

    with monkeypatch.context() as mp:
        def _boom_get_auditum(*_args, **_kwargs):
            raise sqlite3.OperationalError("get_auditum failed")

        mp.setattr(isolated_store, "get_auditum", _boom_get_auditum)
        blocked_out = tmp_path / f"rel_blocked_get_{projection}.auditum"
        with pytest.raises(PermissionError, match="ledger unavailable"):
            export_generation_auditum(
                cid,
                output_path=blocked_out,
                include_audio=False,
                target_projection=projection,
                owner_authorized=True,
                store=isolated_store,
            )
        assert not blocked_out.exists()

    with monkeypatch.context() as mp:
        def _boom_list_auditums(*_args, **_kwargs):
            raise sqlite3.OperationalError("list_auditums failed")

        mp.setattr(isolated_store, "list_auditums", _boom_list_auditums)
        blocked_out = tmp_path / f"rel_blocked_list_{projection}.auditum"
        with pytest.raises(PermissionError, match="ledger unavailable"):
            export_generation_auditum(
                cid,
                output_path=blocked_out,
                include_audio=False,
                target_projection=projection,
                owner_authorized=True,
                store=isolated_store,
            )
        assert not blocked_out.exists()


@pytest.mark.parametrize("projection", ["redacted", "absent"])
def test_public_export_scrubs_provenance_timestamp_audio_codec_history_and_listening_envelope_timestamp(
    isolated_store, tmp_path, projection
):
    wav = _wav_bytes()
    uri = isolated_store.put_audio(wav, ext="wav")
    ungranted_parent = akousma.new_akousma(
        audio={"asset_id": f"ungranted_hist_{projection}", "uri": uri, "duration_seconds": 0.05},
        originating_app="oida",
        summary="ungranted source",
    )
    isolated_store.put(ungranted_parent)
    omitted_urn = f"urn:sfl:akousma:{ungranted_parent['akousma_id']}"
    secret_prompt = "PROVENANCE-TIME-SECRET-777"

    child_wav = tmp_path / f"ts_audio_{projection}.wav"
    child_wav.write_bytes(wav)
    child = akousma.new_akousma(
        audio={
            "asset_id": child_wav.stem,
            "type": "generation",
            "uri": child_wav.resolve().as_uri(),
            "content_hash": "sha256:" + hashlib.sha256(wav).hexdigest(),
            "media": {
                "container": "wav",
                "codec": "pcm_s16le",
                "bit_depth": 16,
                "codec_history": [
                    "pcm_s16le",
                    f"derived-from:{omitted_urn}",
                    f"prompt:{secret_prompt}",
                ],
            },
        },
        originating_app="germ",
        source_type="generated",
        origin="generated",
        operation="generate",
        prompt=secret_prompt,
        model="stable-audio-3",
        parent_akousma_ids=[ungranted_parent["akousma_id"]],
        listening={
            "akouo.describe": {
                "contract": "akouo/v0.9",
                "created_at": "not-a-timestamp",
                "summary": "warm timber resonance",
                "payload": {"brief": "warm timber resonance"},
            },
            "oida.signal": {
                "contract": "oida/v1",
                "created_at": "2026-02-31T00:00:00Z",
                "payload": {"summary": "steady drone"},
            },
            "oida.listen": {
                "contract": "oida/v1",
                "created_at": "2026-12-27T09:15:00Z",
                "payload": {"summary": "valid timestamp kept"},
            },
        },
    )
    child["provenance"]["consent_status"] = "owned"
    child["provenance"]["created_at"] = f"2026-12-27T09:00:00Z {secret_prompt}"
    isolated_store.put(child)
    cid = child["akousma_id"]

    out_path = tmp_path / f"ts_audio_{projection}.auditum"
    export_generation_auditum(
        cid,
        output_path=out_path,
        include_audio=False,
        target_projection=projection,
        owner_authorized=True,
        store=isolated_store,
    )
    report = auditum.verify(out_path, verify_signatures=False)
    assert report.ok, f"auditum.verify failed: {report}"

    manifest, layers = _extract_bundle_layers(out_path)
    profile = layers[manifest["genesis_id"]]["ext"]["org.sonicfieldlabs.akousma/1"]
    assert "created_at" not in profile["provenance"]
    assert profile["audio_meta"]["media"]["codec_history"] == ["pcm_s16le"]
    assert "created_at" not in profile["listening"]["akouo.describe"]
    assert "created_at" not in profile["listening"]["oida.signal"]
    assert profile["listening"]["oida.listen"]["created_at"] == "2026-12-27T09:15:00Z"

    sentinels = (
        secret_prompt.encode("utf-8"),
        ungranted_parent["akousma_id"].encode("utf-8"),
        omitted_urn.encode("utf-8"),
        b"not-a-timestamp",
        b"2026-02-31T00:00:00Z",
    )
    _assert_no_sentinels_in_archive(out_path, tmp_path, sentinels, f"ts_audio_{projection}")
