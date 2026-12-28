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
    cid = child["akousma_id"]

    out_path = tmp_path / f"{cid}.auditum"
    exported = export_generation_auditum(
        cid,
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
    raw_bytes = export_generation_auditum(cid, include_audio=True, store=isolated_store)
    assert isinstance(raw_bytes, bytes)
    assert raw_bytes == raw_archive

    client = TestClient(app)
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


def test_derive_prompt_contract_from_auditum_supports_sfl_and_tier0_external(isolated_store, tmp_path):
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
            withheld=[{"rule": "do_not_reveal", "subject": "speech", "count": 1}],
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
    sfl_bytes = export_generation_auditum(rid, include_audio=False, store=isolated_store)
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
