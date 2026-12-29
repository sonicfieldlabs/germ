"""Regression tests for Auditum v1.0-draft3 upgrade and Khipu -> GERM transfer."""

from __future__ import annotations

import hashlib
import io
import json
import wave
from pathlib import Path

import akousma
import auditum
import pytest
from fastapi.testclient import TestClient

from server.akousma_store import (
    PROMPT_HANDOFF_CONTRACT,
    derive_prompt_contract_from_auditum,
    derive_prompt_contract_from_collection,
    export_generation_auditum,
    record_generation,
)
from server.main import app
from server.registry import settings

PROJECT_ROOT = Path(__file__).resolve().parents[1]
AUTH_HEADERS = {"Authorization": "Bearer owner-test"}


def _wav_bytes(seconds: float = 0.05, rate: int = 8000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(b"\x01\x00" * int(seconds * rate))
    return buf.getvalue()


def _allowed_audio(name: str) -> Path:
    settings.audio_dir.mkdir(parents=True, exist_ok=True)
    path = settings.audio_dir / name
    path.write_bytes(_wav_bytes())
    return path


def _extract_layers(archive_path: Path | bytes, tmp_path: Path, tag: str) -> tuple[dict, dict]:
    src = archive_path
    if isinstance(archive_path, bytes):
        src = tmp_path / f"{tag}.auditum"
        src.write_bytes(archive_path)
    container = auditum.load_container(src)
    layers = {
        "sha256:" + Path(name).stem: auditum.parse_json_strict(raw)
        for name, raw in container.payloads.items()
        if name.startswith("layers/sha256/") and name.endswith(".json")
    }
    return container.manifest, layers


def _make_media_archive(
    tmp_path: Path,
    name: str,
    *,
    projection: str = "full",
    media_status: str = "embedded",
    refusal_layer: dict | None = None,
    media_release: dict | None = None,
    revocation_release: dict | None = None,
    policy_ref: dict | None = None,
    include_disclosure: bool = False,
) -> tuple[Path, str, str]:
    wav = _wav_bytes()
    wav_path = tmp_path / f"{name}.wav"
    wav_path.write_bytes(wav)
    wav_sha = hashlib.sha256(wav).hexdigest()
    bundle = tmp_path / f"{name}.auditum.d"
    kwargs: dict = dict(
        subject=f"Field listening {name}",
        environment={"setting": "estuary boardwalk"},
        profiles=[],
        projection="full" if media_status == "embedded" else projection,
        created_at="2026-12-28T01:00:00Z",
    )
    if media_status == "embedded":
        kwargs["media_files"] = [("m0", wav_path, "wav", "audio/wav")]
    elif media_status == "withheld":
        kwargs["media_entries"] = [
            {
                "id": "m0",
                "status": "withheld",
                "absence_kind": "refused",
                "attributed_to": "field-policy",
            }
        ]
        kwargs["projection"] = "absent"
    elif media_status == "absent":
        kwargs["media_absence"] = {
            "absence_kind": "not_retained",
            "attributed_to": "field-policy",
        }
        kwargs["projection"] = "absent"
    elif media_status == "ephemeral_local":
        kwargs["media_entries"] = [
            {
                "id": "m0",
                "status": "ephemeral_local",
                "absence_kind": "not_retained",
                "attributed_to": "field-policy",
            }
        ]
        kwargs["projection"] = "absent"

    _, manifest, genesis_id = auditum.init_bundle(bundle, **kwargs)
    head_ids = list(manifest["head_ids"])

    disclosures = None
    if include_disclosure:
        disclosures = [
            {
                "schema": "auditum.disclosure/1",
                "audience": "owner_local",
                "category": "private_note",
                "created_at": "2026-12-28T01:01:00Z",
                "payload": {"secret": "PRIVATE-DISCLOSURE-SENTINEL"},
            }
        ]

    _, manifest = auditum.append_layer(
        bundle,
        {
            "kind": "observation",
            "listener": {"type": "model", "id": "moss-4b", "label": "MOSS"},
            "time_basis": "unanchored",
            "summary": "low wooden creak over tidewater",
            "mode_frame": {
                "family": "perceptual_morphological",
                "mode_id": "acousmatic",
                "submodes": ["reduced"],
                "role": "primary",
            },
            "orientation_sha256": "a" * 64,
            "tiers": [
                {
                    "name": "texture",
                    "category": "spectral_morphology",
                    "events": [
                        {"label": "timber groan", "basis": "observed", "value_status": "known"},
                        {
                            "label": "HIDDEN-UNCERTAIN",
                            "basis": "inferred",
                            "value_status": "withheld",
                            "absence_reason": "withheld by policy",
                        },
                    ],
                }
            ],
        },
        parent_ids=head_ids,
        disclosures=disclosures,
        created_at="2026-12-28T01:02:00Z",
    )
    head_ids = list(manifest["head_ids"])

    if policy_ref is not None:
        _, manifest = auditum.append_layer(
            bundle,
            policy_ref,
            parent_ids=head_ids,
            created_at="2026-12-28T01:02:30Z",
        )
        head_ids = list(manifest["head_ids"])

    if refusal_layer is not None:
        _, manifest = auditum.append_layer(
            bundle,
            refusal_layer,
            parent_ids=head_ids,
            created_at="2026-12-28T01:03:00Z",
        )
        head_ids = list(manifest["head_ids"])

    rel_lid = None
    if media_release is not None:
        rel = dict(media_release)
        rel.setdefault("media_sha256", wav_sha)
        rel.setdefault("genesis_id", genesis_id)
        rel.setdefault("authorized_by", "owner")
        rel_lid, manifest = auditum.append_layer(
            bundle,
            {
                "kind": "governance",
                "subtype": "media_release",
                "authority": "owner",
                "media_releases": [rel],
            },
            parent_ids=head_ids,
            created_at="2026-12-28T01:04:00Z",
        )
        head_ids = list(manifest["head_ids"])

    if revocation_release is not None:
        rev = dict(revocation_release)
        rev.setdefault("media_sha256", wav_sha)
        rev.setdefault("genesis_id", genesis_id)
        rev.setdefault("authorized_by", "owner")
        rev.setdefault("revoked", True)
        _, manifest = auditum.append_layer(
            bundle,
            {
                "kind": "governance",
                "subtype": "media_release",
                "authority": "owner",
                "media_releases": [rev],
            },
            parent_ids=head_ids,
            created_at="2026-12-28T01:05:00Z",
        )

    if projection == "redacted" and media_status == "embedded":
        # Create a genuine redacted projection via auditum.project (stripping an owner_local disclosure
        # and appending a real projection_receipt layer).
        projected_dir = tmp_path / f"{name}_projected.auditum.d"
        ctx = {
            "destination_audience": "germ",
            "evaluation_time": "2026-12-28T02:00:00Z",
            "public_fields_reviewed": True,
            "reviewed_profiles": [],
            "approved_receipts": [rel_lid] if rel_lid and not revocation_release else [],
            "approved_external": [],
        }
        auditum.project(
            bundle,
            projected_dir,
            target_projection="redacted",
            authority="owner",
            strip_audiences=["owner_local"],
            context=ctx,
            created_at="2026-12-28T01:06:00Z",
            include_markdown=True,
        )
        bundle = projected_dir

    out = tmp_path / f"{name}.auditum"
    auditum.pack(bundle, out, overwrite=True, verify_signatures=False)
    return out, genesis_id, wav_sha


@pytest.fixture()
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setenv("GERM_AUTH_TOKEN", "owner-test")
    store_root = tmp_path / "akousmata"
    monkeypatch.setenv("AKOUSMATA_PATH", str(store_root))
    with akousma.AkousmataStore(store_root) as store:
        yield store


# ── Gap 1: explicit opt-in consent_status ─────────────────────────────────────


def test_consent_status_opt_in_and_validation(isolated_store, tmp_path):
    wav = _allowed_audio("consent-test.wav")

    default_rec = record_generation(audio_path=wav, prompt="default", store=isolated_store)
    assert default_rec["provenance"].get("consent_status") != "owned"

    for status in ("owned", "licensed", "public_domain", "unknown", "restricted"):
        rec = record_generation(
            audio_path=wav,
            prompt=f"status {status}",
            consent_status=status,
            store=isolated_store,
        )
        assert rec["provenance"]["consent_status"] == status
        assert isolated_store.get(rec["akousma_id"])["provenance"]["consent_status"] == status

    with pytest.raises(ValueError, match="consent_status"):
        record_generation(
            audio_path=wav,
            prompt="bad",
            consent_status="public",
            store=isolated_store,
        )

    client = TestClient(app)
    ok = client.post(
        "/akousma/generation",
        json={"audio_path": str(wav), "prompt": "http owned", "consent_status": "owned"},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["record"]["provenance"]["consent_status"] == "owned"

    bad = client.post(
        "/akousma/generation",
        json={"audio_path": str(wav), "prompt": "http bad", "consent_status": "invalid"},
    )
    assert bad.status_code == 422


# ── Gap 2: Core-first _prompt_from_layers() on SFL-profiled archives ─────────


def test_core_first_prompt_extraction_preserves_khipu_layers_and_scrubs(
    isolated_store, tmp_path
):
    record = akousma.new_akousma(
        audio={"asset_id": "cap_khipu"},
        originating_app="oida",
        source_type="recorded",
        origin="live-input",
        summary="initial rain eaves",
        tags=["rain"],
    )
    isolated_store.put(record)
    rid = record["akousma_id"]
    isolated_store.append_overlay(
        rid,
        kind="summary_rename",
        payload={"summary": "renamed copper gutter resonance"},
        actor="curator",
    )
    base_bytes = isolated_store.export_record_as_auditum(rid, include_audio=False, local_only=True)
    work = tmp_path / "khipu_core.auditum.d"
    base_file = tmp_path / "khipu_base.auditum"
    base_file.write_bytes(base_bytes)
    auditum.unpack(base_file, work)
    container = auditum.load_container(work)
    heads = list(container.manifest["head_ids"])

    obs_id, manifest = auditum.append_layer(
        work,
        {
            "kind": "observation",
            "listener": {"type": "human", "id": "field-listener"},
            "time_basis": "unanchored",
            "summary": "metallic drip cadence against wet stone",
            "mode_frame": {
                "family": "ecological_mediated_lineage",
                "mode_id": "reduced-listening",
                "submodes": ["morphological"],
                "role": "secondary",
            },
            "orientation_sha256": "b" * 64,
            "tiers": [
                {
                    "name": "acoustic_events",
                    "events": [
                        {"label": "gutter ping", "basis": "observed", "value_status": "known"},
                        {
                            "label": "OMIT-REDACTED",
                            "basis": "observed",
                            "value_status": "withheld",
                            "absence_reason": "withheld by policy",
                        },
                        {"label": "Bearer sk-1234567890abcdef123456", "basis": "observed", "value_status": "known"},
                    ],
                }
            ],
        },
        parent_ids=heads,
        disclosures=[
            {
                "schema": "auditum.disclosure/1",
                "audience": "owner_local",
                "category": "private_note",
                "created_at": "2026-12-28T02:00:00Z",
                "payload": {"note": "NEVER-LEAK-DISCLOSURE"},
            }
        ],
        created_at="2026-12-28T02:00:00Z",
    )
    _, manifest = auditum.append_layer(
        work,
        {
            "kind": "dispute",
            "target_layer_ids": [obs_id],
            "status": "open",
            "actor": {"type": "human", "id": "co-listener"},
            "subject": "source material",
            "note": "sounds closer to tin sheet than copper",
        },
        parent_ids=list(manifest["head_ids"]),
        created_at="2026-12-28T02:01:00Z",
    )
    _, manifest = auditum.append_layer(
        work,
        {
            "kind": "annotation",
            "target_layer_ids": [obs_id],
            "annotation_type": "curatorial",
            "title": "dawn rooftop study",
            "note": "recorded beneath awning overhang",
            "tags": ["rooftop", "metal"],
        },
        parent_ids=list(manifest["head_ids"]),
        created_at="2026-12-28T02:02:00Z",
    )
    packed = tmp_path / "khipu_full.auditum"
    auditum.pack(work, packed, overwrite=True, verify_signatures=False)

    contract = derive_prompt_contract_from_auditum(packed)
    assert contract["contract"] == PROMPT_HANDOFF_CONTRACT
    assert contract["source"]["kind"] == "akousma"
    assert contract["source"]["akousma_id"] == rid
    assert contract["trusted"] is False
    assert "metallic drip cadence against wet stone" in contract["prompt"]
    assert "gutter ping" in contract["prompt"]
    assert "tin sheet" in contract["prompt"]
    assert "dawn rooftop study" in contract["prompt"]
    assert "renamed copper gutter resonance" in contract["prompt"]
    assert "initial rain eaves" not in contract["prompt"]
    assert "initial rain eaves" not in json.dumps(contract["evidence"])
    assert "NEVER-LEAK-DISCLOSURE" not in json.dumps(contract)
    assert "OMIT-REDACTED" not in json.dumps(contract)
    assert "sk-1234567890abcdef123456" not in json.dumps(contract)
    ctx = contract["generation_context"]
    assert ctx["mode_frames"][0]["mode_id"] == "reduced-listening"
    assert ctx["orientation_sha256s"] == ["b" * 64]
    assert ctx["disputes"][0]["status"] == "open"
    assert any(t["name"] == "acoustic_events" for t in ctx["tiers"])


def test_core_private_observation_still_fails_closed(tmp_path):
    bundle = tmp_path / "private_core.auditum.d"
    _, manifest, _ = auditum.init_bundle(
        bundle,
        subject="Encounter",
        media_absence={"absence_kind": "not_retained", "attributed_to": "policy"},
        profiles=[],
        projection="absent",
        created_at="2026-12-28T01:00:00Z",
    )
    auditum.append_layer(
        bundle,
        {
            "kind": "observation",
            "listener": {"type": "human", "id": "listener"},
            "time_basis": "unanchored",
            "summary": "PRIVATE-CORE-TEXT",
            "tiers": [],
            "ext": {"org.example.meta/1": {"privacy": "private"}},
        },
        parent_ids=list(manifest["head_ids"]),
        created_at="2026-12-28T01:01:00Z",
    )
    out = tmp_path / "private_core.auditum"
    auditum.pack(bundle, out, overwrite=True, verify_signatures=False)
    with pytest.raises(ValueError, match="Private"):
        derive_prompt_contract_from_auditum(out)


# ── Gap 3: media-only governance.refusal vs total refusal ────────────────────


def test_media_only_refusal_allows_prompt_but_blocks_audio(isolated_store, tmp_path):
    media_refused, gid, _ = _make_media_archive(
        tmp_path,
        "media_only_refused",
        refusal_layer={
            "kind": "governance",
            "subtype": "refusal",
            "authority": "field-policy",
            "absence_kind": "refused",
            "attributed_to": "field-policy",
            "gate": "media_release",
            "control_ids": ["media_release.withheld"],
            "reason": "Raw audio withheld for privacy",
            "content_included": False,
        },
    )
    contract = derive_prompt_contract_from_auditum(media_refused)
    assert contract["generation_context"]["media_only_refusal"] is True
    assert "low wooden creak over tidewater" in contract["prompt"]

    client = TestClient(app, headers=AUTH_HEADERS)
    raw = media_refused.read_bytes()
    prompt_resp = client.post(
        "/akousma/auditum/import",
        files={"file": ("media_only.auditum", raw, "application/vnd.auditum+zip")},
        data={"mode": "prompt"},
    )
    assert prompt_resp.status_code == 200, prompt_resp.text
    body = prompt_resp.json()
    assert body["genesis_id"] == gid
    assert body["audio_authorized"] is False
    assert "refusal" in body["audio_auth_reason"].lower()

    for blocked_mode in ("sound", "both"):
        resp = client.post(
            "/akousma/auditum/import",
            files={"file": ("media_only.auditum", raw, "application/vnd.auditum+zip")},
            data={"mode": blocked_mode},
        )
        assert resp.status_code == 403, f"expected 403 for {blocked_mode}, got {resp.status_code}"

    # ── Audit finding 2: Khipu-shaped audio-only refusal interop ──────────────
    khipu_refused, khipu_gid, _ = _make_media_archive(
        tmp_path,
        "khipu_audio_refused",
        refusal_layer={
            "kind": "governance",
            "subtype": "refusal",
            "authority": "khipu-audio-release-policy",
            "absence_kind": "refused",
            "attributed_to": "khipu-audio-release-policy",
            "reason": "audio release denied for recipient",
            "content_included": False,
            "ext": {
                "org.sonicfieldlabs.khipu/1": {
                    "policy": "khipu-audio-release-policy",
                    "media_status": "withheld",
                }
            },
        },
    )
    khipu_contract = derive_prompt_contract_from_auditum(khipu_refused)
    assert khipu_contract["generation_context"]["media_only_refusal"] is True
    assert "low wooden creak over tidewater" in khipu_contract["prompt"]
    khipu_prompt_resp = client.post(
        "/akousma/auditum/import",
        content=khipu_refused.read_bytes(),
        headers={**AUTH_HEADERS, "Content-Type": "application/vnd.auditum+zip"},
        params={"mode": "prompt"},
    )
    assert khipu_prompt_resp.status_code == 200, khipu_prompt_resp.text
    assert khipu_prompt_resp.json()["genesis_id"] == khipu_gid
    assert khipu_prompt_resp.json()["audio_authorized"] is False
    for blocked_mode in ("sound", "both"):
        k_blk = client.post(
            "/akousma/auditum/import",
            content=khipu_refused.read_bytes(),
            headers={**AUTH_HEADERS, "Content-Type": "application/vnd.auditum+zip"},
            params={"mode": blocked_mode},
        )
        assert k_blk.status_code == 403

    # Khipu research-sample refusal (ephemeral_local) allows prompt but blocks audio.
    khipu_research, _, _ = _make_media_archive(
        tmp_path,
        "khipu_research_refused",
        refusal_layer={
            "kind": "governance",
            "subtype": "refusal",
            "authority": "khipu-research-sample-policy",
            "absence_kind": "refused",
            "attributed_to": "khipu-research-sample-policy",
            "reason": "research sample is local only",
            "content_included": False,
            "ext": {
                "org.sonicfieldlabs.khipu/1": {
                    "policy": "khipu-research-sample-policy",
                    "media_status": "ephemeral_local",
                }
            },
        },
    )
    assert derive_prompt_contract_from_auditum(khipu_research)["generation_context"]["media_only_refusal"] is True
    assert (
        client.post(
            "/akousma/auditum/import",
            content=khipu_research.read_bytes(),
            headers={**AUTH_HEADERS, "Content-Type": "application/vnd.auditum+zip"},
            params={"mode": "sound"},
        ).status_code
        == 403
    )

    # Forged / mismatched Khipu refusal shapes MUST fail closed even for prompt mode.
    for tag, bad_layer in (
        (
            "bad_policy",
            {
                "kind": "governance",
                "subtype": "refusal",
                "authority": "khipu-audio-release-policy",
                "absence_kind": "refused",
                "attributed_to": "khipu-audio-release-policy",
                "reason": "wrong policy",
                "content_included": False,
                "ext": {
                    "org.sonicfieldlabs.khipu/1": {
                        "policy": "other-policy",
                        "media_status": "withheld",
                    }
                },
            },
        ),
        (
            "bad_status",
            {
                "kind": "governance",
                "subtype": "refusal",
                "authority": "khipu-audio-release-policy",
                "absence_kind": "refused",
                "attributed_to": "khipu-audio-release-policy",
                "reason": "embedded status is not a media refusal",
                "content_included": False,
                "ext": {
                    "org.sonicfieldlabs.khipu/1": {
                        "policy": "khipu-audio-release-policy",
                        "media_status": "embedded",
                    }
                },
            },
        ),
    ):
        forged, _, _ = _make_media_archive(tmp_path, f"forged_{tag}", refusal_layer=bad_layer)
        with pytest.raises(ValueError, match="Restricted"):
            derive_prompt_contract_from_auditum(forged)

    from server.akousma_store import _is_media_only_refusal

    assert (
        _is_media_only_refusal(
            {
                "kind": "governance",
                "subtype": "refusal",
                "authority": "khipu-audio-release-policy",
                "absence_kind": "refused",
                "attributed_to": "khipu-audio-release-policy",
                "content_included": True,
                "ext": {
                    "org.sonicfieldlabs.khipu/1": {
                        "policy": "khipu-audio-release-policy",
                        "media_status": "withheld",
                    }
                },
            }
        )
        is False
    )

    # Encounter-wide / input_window refusal MUST fail closed even for prompt mode.
    total_refused, _, _ = _make_media_archive(
        tmp_path,
        "total_refused",
        refusal_layer={
            "kind": "governance",
            "subtype": "refusal",
            "authority": "covenant",
            "absence_kind": "refused",
            "attributed_to": "covenant",
            "gate": "input_window",
            "control_ids": ["no_capture"],
            "reason": "Encounter refused",
            "content_included": False,
        },
    )
    with pytest.raises(ValueError, match="Restricted"):
        derive_prompt_contract_from_auditum(total_refused)
    resp_total = client.post(
        "/akousma/auditum/import",
        files={"file": ("total.auditum", total_refused.read_bytes(), "application/vnd.auditum+zip")},
        data={"mode": "prompt"},
    )
    assert resp_total.status_code == 400


@pytest.mark.parametrize(
    ("policy", "status", "control"),
    [
        ("khipu-audio-release-policy", "withheld", "media.release.withheld"),
        ("khipu-research-sample-policy", "ephemeral_local", "media.export.ephemeral_local"),
    ],
)
def test_khipu_media_refusal_with_all_scopes(isolated_store, tmp_path, policy, status, control):
    archive, _, _ = _make_media_archive(
        tmp_path,
        status,
        media_status=status,
        refusal_layer={
            "kind": "governance",
            "subtype": "refusal",
            "authority": policy,
            "attributed_to": policy,
            "gate": "media_release",
            "control_ids": [control],
            "absence_kind": "refused",
            "reason": "Local audio policy",
            "content_included": False,
            "ext": {
                "org.sonicfieldlabs.khipu/1": {
                    "policy": policy, "media_status": status, "asset_id": "local-audio"
                }
            },
        },
    )
    client = TestClient(app, headers=AUTH_HEADERS)
    for mode, expected in (("prompt", 200), ("sound", 403), ("both", 403)):
        response = client.post(
            "/akousma/auditum/import",
            files={"file": ("member.auditum", archive.read_bytes())},
            data={"mode": mode},
        )
        assert response.status_code == expected, response.text
        if mode == "prompt":
            assert response.json()["prompt_contract"]["generation_context"]["media_only_refusal"]


@pytest.mark.parametrize(
    ("fields", "extension"),
    [
        ({"control_ids": ["encounter.refused"]}, {}),
        ({"control_ids": ["media.release.withheld", "listening.denied"]}, {}),
        ({"control_ids": ["media.listening.denied"]}, {}),
        ({"control_ids": ["media.export.ephemeral_local"]}, {}),
        ({"gate": "input_window"}, {}),
        ({}, {"policy": "encounter-policy"}),
        ({}, {"media_status": "embedded"}),
        ({}, {"media_status": "ephemeral_local"}),
        ({}, {"content_included": True}),
        ({}, {"scope": "listening"}),
        ({"ext": {"org.example.other/1": {"scope": "encounter"}}}, {}),
    ],
)
def test_contradictory_refusal_blocks_every_mode(isolated_store, tmp_path, fields, extension):
    policy = "khipu-audio-release-policy"
    layer = {
        "kind": "governance",
        "subtype": "refusal",
        "authority": policy,
        "attributed_to": policy,
        "gate": "media_release",
        "control_ids": ["media.release.withheld"],
        "absence_kind": "refused",
        "reason": "Conflicting refusal scopes",
        "content_included": False,
        "ext": {
            "org.sonicfieldlabs.khipu/1": {
                "policy": policy,
                "media_status": "withheld",
                **extension,
            }
        },
        **fields,
    }
    archive, _, _ = _make_media_archive(tmp_path, "contradiction", refusal_layer=layer)
    client = TestClient(app, headers=AUTH_HEADERS)
    for mode, expected in (("prompt", 400), ("sound", 403), ("both", 403)):
        response = client.post(
            "/akousma/auditum/import",
            files={"file": ("member.auditum", archive.read_bytes())},
            data={"mode": mode},
        )
        assert response.status_code == expected, response.text


# ── Gap 4: foreign parent_akousma_ids + portable source_genesis_ids ──────────


def test_foreign_parent_ids_split_cleanly_and_preserve_source_genesis_ids(
    isolated_store, tmp_path
):
    local_parent = akousma.new_akousma(
        audio={"asset_id": "local_src"},
        originating_app="oida",
        summary="local harbor bell",
    )
    local_parent["provenance"]["consent_status"] = "owned"
    isolated_store.put(local_parent)
    local_id = local_parent["akousma_id"]
    # 1. Full local export preserves portable source_genesis_ids even before indexing.
    foreign_id = "akm_remote_khipu_parent_001"
    ext_archive, ext_gid, _ = _make_media_archive(tmp_path, "indexed_foreign_src")
    wav = _allowed_audio("foreign-parent-child.wav")

    client = TestClient(app, headers=AUTH_HEADERS)
    resp = client.post(
        "/akousma/generation",
        json={
            "audio_path": str(wav),
            "prompt": "cultivated from remote khipu archive",
            "parent_akousma_ids": [local_id, foreign_id],
            "source_genesis_ids": [ext_gid],
            "consent_status": "owned",
        },
    )
    assert resp.status_code == 200, resp.text
    rec = resp.json()["record"]
    assert rec["lineage"]["parent_akousma_ids"] == [local_id]
    cond = rec["extensions"]["germ.conditioning"]
    assert cond["foreign_parent_akousma_ids"] == [foreign_id]
    assert cond["source_genesis_ids"] == [ext_gid]

    full_bytes = export_generation_auditum(
        rec["akousma_id"],
        target_projection="full",
        include_audio=False,
        owner_authorized=True,
        store=isolated_store,
    )
    _, full_layers = _extract_layers(full_bytes, tmp_path, "foreign_full")
    full_derivs = [layer for layer in full_layers.values() if layer.get("kind") == "derivation"]
    assert len(full_derivs) == 1
    assert full_derivs[0]["source_genesis_ids"] == [ext_gid]

    # Before indexing the foreign archive, redacted public export omits its unverified genesis_id.
    unindexed_redacted = export_generation_auditum(
        rec["akousma_id"],
        target_projection="redacted",
        include_audio=False,
        owner_authorized=True,
        store=isolated_store,
    )
    _, unidx_layers = _extract_layers(unindexed_redacted, tmp_path, "foreign_unidx")
    unidx_derivs = [layer for layer in unidx_layers.values() if layer.get("kind") == "derivation"]
    assert "source_genesis_ids" not in unidx_derivs[0]
    assert foreign_id.encode() not in unindexed_redacted

    # Once indexed and verified in the local store, redacted export preserves source_genesis_ids
    # while still keeping foreign_parent_akousma_ids private.
    isolated_store.put_auditum(ext_archive)
    redacted_bytes = export_generation_auditum(
        rec["akousma_id"],
        target_projection="redacted",
        include_audio=False,
        owner_authorized=True,
        store=isolated_store,
    )
    _, layers = _extract_layers(redacted_bytes, tmp_path, "foreign_redacted")
    derivs = [layer for layer in layers.values() if layer.get("kind") == "derivation"]
    assert len(derivs) == 1
    assert derivs[0]["source_genesis_ids"] == [ext_gid]
    assert foreign_id.encode() not in redacted_bytes

    # Without source_genesis_ids or allow_foreign_parents, unknown parent stays 404.
    strict_resp = client.post(
        "/akousma/generation",
        json={"audio_path": str(wav), "parent_akousma_ids": [foreign_id]},
    )
    assert strict_resp.status_code == 404


# ── Gap 5: derive_prompt_contract_from_collection() ──────────────────────────


def test_derive_prompt_contract_from_collection_weave_and_constellation(isolated_store, tmp_path):
    member_archive, m_gid, _ = _make_media_archive(tmp_path, "weave_member")
    m_manifest, _ = _extract_layers(member_archive, tmp_path, "weave_member_read")
    missing_gid = "sha256:" + "d" * 64

    weave = {
        "schema": "auditum.collection/1",
        "collection_id": "col_evening_weave",
        "collection_kind": "session_weave",
        "missing_member_policy": "surface_absence",
        "title": "Evening Estuary Weave",
        "description": "Two listening encounters bridged by a coded silence pause",
        "created_at": "2026-12-28T03:00:00Z",
        "members": [
            {
                "genesis_id": m_gid,
                "head_ids": list(m_manifest["head_ids"]),
                "status": "present",
                "role": "field_anchor",
                "offset_ms": 0,
            },
            {
                "genesis_id": missing_gid,
                "status": "withheld",
                "absence_reason": "withheld by community agreement",
            },
        ],
        "ties": [
            {
                "from_genesis_id": m_gid,
                "to_genesis_id": missing_gid,
                "relation_type": "follows",
                "note": "tidal shift between recordings",
            }
        ],
        "moves": [
            {
                "role": "decision",
                "timestamp": "2026-12-28T03:01:00Z",
                "genesis_id": m_gid,
                "decision_outcome": "coded_silence",
                "summary": "intentional listening pause before synthesis",
            }
        ],
    }

    contract = derive_prompt_contract_from_collection(
        weave,
        member_archives={m_gid: member_archive},
    )
    assert contract["contract"] == PROMPT_HANDOFF_CONTRACT
    assert contract["source"]["kind"] == "auditum.collection"
    assert contract["source"]["collection_kind"] == "session_weave"
    assert contract["source"]["source_genesis_ids"] == [m_gid]
    assert contract["trusted"] is False
    assert "Evening Estuary Weave" in contract["prompt"]
    assert "low wooden creak over tidewater" in contract["prompt"]
    ctx = contract["generation_context"]
    assert ctx["present_count"] == 1
    assert ctx["absent_count"] == 1
    assert ctx["absences"][0]["status"] == "withheld"
    assert ctx["coded_silence_cues"][0]["decision_outcome"] == "coded_silence"
    assert ctx["mode_frames"][0]["mode_id"] == "acousmatic"
    assert ctx["orientation_sha256s"] == ["a" * 64]

    # Constellation fail_closed rejects absent member.
    bad_constellation = {
        **weave,
        "collection_id": "col_fail_closed",
        "collection_kind": "constellation",
        "missing_member_policy": "fail_closed",
    }
    with pytest.raises(ValueError, match="fail_closed"):
        derive_prompt_contract_from_collection(bad_constellation)

    # Finding 4: fail_closed MUST reject unresolved present members consistently
    # whether member_archives is passed (empty) or omitted (None), with or without store.
    unresolved_fc = {
        **weave,
        "collection_id": "col_fc_unresolved",
        "collection_kind": "constellation",
        "missing_member_policy": "fail_closed",
        "members": [
            {
                "genesis_id": m_gid,
                "head_ids": list(m_manifest["head_ids"]),
                "status": "present",
            }
        ],
        "ties": [],
        "moves": [],
    }
    with pytest.raises(ValueError, match="Member archive missing"):
        derive_prompt_contract_from_collection(unresolved_fc, member_archives={})
    with pytest.raises(ValueError, match="Member archive missing"):
        derive_prompt_contract_from_collection(unresolved_fc)
    with pytest.raises(ValueError, match="Member archive missing"):
        derive_prompt_contract_from_collection(unresolved_fc, store=isolated_store)

    ok_fc = derive_prompt_contract_from_collection(
        unresolved_fc, member_archives={m_gid: member_archive}
    )
    assert ok_fc["generation_context"]["present_count"] == 1

    isolated_store.put_auditum(member_archive)
    ok_fc_store = derive_prompt_contract_from_collection(unresolved_fc, store=isolated_store)
    assert ok_fc_store["generation_context"]["present_count"] == 1

    # Unsupported collection_kind rejected.
    with pytest.raises(ValueError, match="Unsupported collection_kind"):
        derive_prompt_contract_from_collection(
            {
                **weave,
                "collection_kind": "corpus",
                "members": [
                    {
                        "genesis_id": m_gid,
                        "head_ids": list(m_manifest["head_ids"]),
                        "status": "present",
                    }
                ],
                "ties": [],
                "moves": [],
            }
        )

    # Unverified policy_ref fails closed.
    with pytest.raises(ValueError, match="unverified external policy"):
        derive_prompt_contract_from_collection(
            {
                **weave,
                "members": [
                    {
                        "genesis_id": m_gid,
                        "head_ids": list(m_manifest["head_ids"]),
                        "status": "present",
                    }
                ],
                "ties": [],
                "moves": [],
                "policy_ref": {
                    "policy_id": "strict-pol/1",
                    "policy_sha256": "e" * 64,
                    "content_included": False,
                },
            }
        )

    # HTTP import accepts collection JSON in prompt mode and refuses sound/both.
    client = TestClient(app, headers=AUTH_HEADERS)
    col_bytes = json.dumps(weave).encode("utf-8")
    r_prompt = client.post(
        "/akousma/auditum/import",
        files={"file": ("weave.auditum.collection.json", col_bytes, "application/json")},
        data={"mode": "prompt"},
    )
    assert r_prompt.status_code == 200, r_prompt.text
    assert r_prompt.json()["kind"] == "collection"
    assert r_prompt.json()["audio_authorized"] is False

    for bad_mode in ("sound", "both"):
        r_bad = client.post(
            "/akousma/auditum/import",
            files={"file": ("weave.auditum.collection.json", col_bytes, "application/json")},
            data={"mode": bad_mode},
        )
        assert r_bad.status_code == 400


def test_multipart_weave_resolves_only_verified_present_members(isolated_store, tmp_path, monkeypatch):
    client = TestClient(app, headers=AUTH_HEADERS)
    members = []
    archives = []
    for name in ("marsh", "river"):
        archive, gid, _ = _make_media_archive(tmp_path, name)
        manifest, _ = _extract_layers(archive, tmp_path, name)
        members.append({"genesis_id": gid, "head_ids": manifest["head_ids"], "status": "present"})
        archives.append(archive.read_bytes())
    collection = {
        "schema": "auditum.collection/1",
        "collection_id": "both_banks",
        "title": "Both banks",
        "collection_kind": "session_weave",
        "created_at": "2026-12-28T01:05:00Z",
        "missing_member_policy": "fail_closed",
        "members": members,
    }

    def post(uploads, document=collection):
        # Reverse order and identical filenames ensure matching depends only on verified IDs.
        files = [("file", ("weave.auditum.collection.json", json.dumps(document), "application/json"))]
        files.extend(
            ("member_files", ("member.auditum", raw, "application/vnd.auditum+zip"))
            for raw in reversed(uploads)
        )
        return client.post("/akousma/auditum/import", files=files, data={"mode": "prompt"})

    result = post(archives)
    assert result.status_code == 200, result.text
    body = result.json()
    assert set(body["source_genesis_ids"]) == {m["genesis_id"] for m in members}
    assert body["missing_member_policy"] == "fail_closed"
    assert body["prompt_contract"]["generation_context"]["present_count"] == 2
    assert len(body["tiers"]) == 2
    assert body["audio_authorized"] is False and body["import_result"] is None
    for name in ("marsh", "river"):
        assert f"Field listening {name}" in body["prompt_contract"]["prompt"]
    assert post([]).status_code == 400
    assert post(archives[:1]).status_code == 400
    assert post(archives + archives[:1]).status_code == 400
    assert post([archives[0], b"invalid"]).status_code == 400
    assert post(archives, {**collection, "members": members[:1]}).status_code == 400
    stale = [{**members[0], "head_ids": members[1]["head_ids"]}, members[1]]
    assert post(archives, {**collection, "members": stale}).status_code == 400
    assert post(archives, {**collection, "members": members + stale[:1]}).status_code == 400
    assert client.post(
        "/akousma/auditum/import",
        files=[("file", ("first.auditum", archives[0])), ("member_files", ("other.auditum", archives[1]))],
    ).status_code == 400
    monkeypatch.setattr(settings, "max_upload_bytes", sum(map(len, archives)))
    assert post(archives).status_code == 413


# ── Gap 6: POST /akousma/auditum/import auth & media gates ───────────────────


def test_import_endpoint_enforces_auth_and_media_release_gates(isolated_store, tmp_path):
    from server.akousma_store import _evaluate_archive_media_authorization

    full_archive, full_gid, _ = _make_media_archive(tmp_path, "full_ok", projection="full")
    redacted_with_rel, rel_gid, _ = _make_media_archive(
        tmp_path,
        "redacted_rel",
        projection="redacted",
        include_disclosure=True,
        media_release={
            "audience": "germ",
            "basis": "explicit-transfer",
            "expires_at": "2099-01-01T00:00:00Z",
        },
    )
    redacted_revoked, _, _ = _make_media_archive(
        tmp_path,
        "redacted_revoked",
        projection="full",
        media_release={
            "audience": "germ",
            "basis": "explicit-transfer",
            "expires_at": "2099-01-01T00:00:00Z",
        },
        revocation_release={"audience": "germ", "basis": "withdrawn"},
    )
    redacted_expired, _, _ = _make_media_archive(
        tmp_path,
        "redacted_expired",
        projection="full",
        media_release={
            "audience": "germ",
            "basis": "explicit-transfer",
            "expires_at": "2020-01-01T00:00:00Z",
        },
    )
    withheld_archive, _, _ = _make_media_archive(tmp_path, "withheld_media", media_status="withheld")
    absent_archive, _, _ = _make_media_archive(tmp_path, "absent_media", media_status="absent")
    ephemeral_archive, _, _ = _make_media_archive(
        tmp_path, "ephemeral_media", media_status="ephemeral_local"
    )

    # Unit check: even if a non-full manifest carried embedded media without a release,
    # _evaluate_archive_media_authorization fails closed.
    fake_manifest = {
        "genesis_id": full_gid,
        "projection": "redacted",
        "media": [{"id": "m0", "status": "embedded", "sha256": "f" * 64}],
    }
    fake_report = type("R", (), {"pruning": "intact", "policy_conformance": None})()
    ok, reason, _ = _evaluate_archive_media_authorization(fake_manifest, {}, fake_report)
    assert not ok and "media_release" in reason

    unauth = TestClient(app)
    r_401 = unauth.post(
        "/akousma/auditum/import",
        files={"file": ("full.auditum", full_archive.read_bytes(), "application/vnd.auditum+zip")},
        data={"mode": "prompt"},
    )
    assert r_401.status_code == 401

    client = TestClient(app, headers=AUTH_HEADERS)

    # Full local archive with embedded audio imports cleanly in sound and both modes.
    r_both = client.post(
        "/akousma/auditum/import",
        files={"file": ("full.auditum", full_archive.read_bytes(), "application/vnd.auditum+zip")},
        data={"mode": "both"},
    )
    assert r_both.status_code == 200, r_both.text
    body_both = r_both.json()
    assert body_both["audio_authorized"] is True
    assert body_both["import_result"]["status"] == "done"
    assert body_both["prompt_contract"]["source"]["genesis_id"] == full_gid
    meta_path = Path(body_both["import_result"]["metadata_files"][0])
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["source"]["source_genesis_ids"] == [full_gid]

    r_sound_rel = client.post(
        "/akousma/auditum/import",
        files={"file": ("rel.auditum", redacted_with_rel.read_bytes(), "application/vnd.auditum+zip")},
        data={"mode": "sound"},
    )
    assert r_sound_rel.status_code == 200, r_sound_rel.text
    assert r_sound_rel.json()["genesis_id"] == rel_gid
    assert r_sound_rel.json()["prompt_contract"] is None

    # All unauthorized cases MUST fail closed with 403.
    for label, path in (
        ("revoked_release", redacted_revoked),
        ("expired_release", redacted_expired),
        ("withheld_media", withheld_archive),
        ("absent_media", absent_archive),
        ("ephemeral_media", ephemeral_archive),
    ):
        resp = client.post(
            "/akousma/auditum/import",
            files={"file": (f"{label}.auditum", path.read_bytes(), "application/vnd.auditum+zip")},
            data={"mode": "sound"},
        )
        assert resp.status_code == 403, f"{label}: expected 403, got {resp.status_code}"

    # Forgotten genesis refuses audio extraction even for full archives.
    isolated_store.put_auditum(full_archive)
    assert isolated_store.forget_auditum(full_gid, actor="owner", reason="withdrawn") is not None
    r_forgotten = client.post(
        "/akousma/auditum/import",
        files={"file": ("full.auditum", full_archive.read_bytes(), "application/vnd.auditum+zip")},
        data={"mode": "sound"},
    )
    assert r_forgotten.status_code == 403


# ── Audit finding 1 & 6: raw wire compatibility & single verification ────────


def test_import_accepts_raw_binary_and_json_and_verifies_once(
    isolated_store, tmp_path, monkeypatch
):
    archive, gid, _ = _make_media_archive(tmp_path, "raw_wire", projection="full")
    raw_bytes = archive.read_bytes()
    manifest, _ = _extract_layers(archive, tmp_path, "raw_wire_meta")

    verify_calls = 0
    orig_verify = auditum.verify_container

    def counted_verify(*args, **kwargs):
        nonlocal verify_calls
        verify_calls += 1
        return orig_verify(*args, **kwargs)

    monkeypatch.setattr(auditum, "verify_container", counted_verify)

    unauth = TestClient(app)
    assert (
        unauth.post(
            "/akousma/auditum/import",
            content=raw_bytes,
            headers={"Content-Type": "application/vnd.auditum+zip"},
            params={"mode": "prompt"},
        ).status_code
        == 401
    )

    client = TestClient(app, headers=AUTH_HEADERS)
    assert (
        client.post(
            "/akousma/auditum/import",
            content=b"plain text",
            headers={"Content-Type": "text/plain"},
        ).status_code
        == 415
    )

    for mode, ctype in (
        ("prompt", "application/vnd.auditum+zip"),
        ("sound", "application/octet-stream"),
        ("both", "application/zip"),
    ):
        verify_calls = 0
        resp = client.post(
            "/akousma/auditum/import",
            content=raw_bytes,
            headers={**AUTH_HEADERS, "Content-Type": ctype},
            params={"mode": mode},
        )
        assert resp.status_code == 200, f"{mode}/{ctype}: {resp.text}"
        assert verify_calls == 1, f"{mode} verified container {verify_calls} times"
        assert resp.json()["genesis_id"] == gid
        if mode == "prompt":
            assert resp.json()["import_result"] is None
        else:
            assert resp.json()["import_result"]["status"] == "done"

    col = {
        "schema": "auditum.collection/1",
        "collection_id": "col_raw_json",
        "collection_kind": "session_weave",
        "missing_member_policy": "surface_absence",
        "title": "Raw JSON Weave",
        "created_at": "2026-12-28T05:00:00Z",
        "members": [{"genesis_id": gid, "head_ids": list(manifest["head_ids"]), "status": "present"}],
    }
    r_col = client.post(
        "/akousma/auditum/import",
        content=json.dumps(col).encode("utf-8"),
        headers={**AUTH_HEADERS, "Content-Type": "application/json"},
        params={"mode": "prompt"},
    )
    assert r_col.status_code == 200, r_col.text
    assert r_col.json()["kind"] == "collection"
    assert r_col.json()["collection_id"] == "col_raw_json"

    r_col_sound = client.post(
        "/akousma/auditum/import",
        content=json.dumps(col).encode("utf-8"),
        headers={**AUTH_HEADERS, "Content-Type": "application/json"},
        params={"mode": "sound"},
    )
    assert r_col_sound.status_code == 400


# ── auditum 0.3.0 policy_ref non-local export gate ───────────────────────────


def test_export_policy_ref_requires_matching_policy_or_explicit_opt_in(isolated_store, tmp_path):
    pol_doc = {
        "schema": "auditum.policy/1",
        "policy_id": "germ-export-pol/1",
        "source_document_sha256": hashlib.sha256(b"germ export policy doc").hexdigest(),
        "constraints": {
            "redaction_policy": {
                "allowed_projections": ["full", "redacted", "absent"],
            }
        },
    }
    pol_sha = pol_doc["source_document_sha256"]
    pol_prof = auditum.policy_profile_sha256(pol_doc)

    # Create a generation archive and append a policy_ref via an isolated draft3 test helper
    wav = _allowed_audio("policy-ref-test.wav")
    rec = record_generation(
        audio_path=wav,
        prompt="policy ref test",
        consent_status="owned",
        store=isolated_store,
    )
    rid = rec["akousma_id"]

    # Export redacted first (no local file:// URI), then test authorize_export with a policy_ref layer
    redacted_bytes = export_generation_auditum(
        rid,
        target_projection="redacted",
        include_audio=False,
        owner_authorized=True,
        store=isolated_store,
    )
    work = tmp_path / "pol_check.auditum.d"
    src_file = tmp_path / "pol_base.auditum"
    src_file.write_bytes(redacted_bytes)
    auditum.unpack(src_file, work)
    manifest = auditum.load_container(work).manifest
    auditum.append_layer(
        work,
        {
            "kind": "governance",
            "subtype": "policy_ref",
            "authority": "owner",
            "policy_id": "germ-export-pol/1",
            "policy_sha256": pol_sha,
            "policy_profile_sha256": pol_prof,
            "content_included": False,
        },
        parent_ids=list(manifest["head_ids"]),
        created_at="2026-12-28T04:00:00Z",
    )
    ext_ctx = {
        "destination_audience": "public",
        "evaluation_time": "2026-12-28T04:05:00Z",
        "public_fields_reviewed": True,
        "reviewed_profiles": ["org.sonicfieldlabs.akousma/1"],
        "approved_receipts": [],
        "approved_external": [],
    }
    with pytest.raises(auditum.AuditumError) as exc_info:
        auditum.authorize_export(work, ext_ctx)
    assert exc_info.value.code == auditum.AUDITUM_E_POLICY_VIOLATION

    assert auditum.authorize_export(work, ext_ctx, policies=[pol_doc]) is True
    assert (
        auditum.authorize_export(work, ext_ctx, allow_unverified_external_policy=True) is True
    )


# ── Gap 7: frontend static safety check ──────────────────────────────────────


def test_auditum_transfer_js_uses_safe_dom_only():
    source = (PROJECT_ROOT / "dashboard" / "static" / "auditum_transfer.js").read_text(
        encoding="utf-8"
    )
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "dangerouslySetInnerHTML"):
        assert forbidden not in source
