"""germ ↔ akousmata: access to the shared sonic-memory store.

The akousma protocol (earworm/docs/akousma_spec_v1.md) gives every sound one memory
record; the shared platform-data store (or ``$AKOUSMATA_PATH``) spans
oída, germ, and algophony. germ reads records handed over by oída ("open as sound /
prompt / explore lineage") and writes a new akousma for material it generates, with
``lineage.parent_akousma_ids`` pointing at the sources.

The ``akousma`` package is the Python reference implementation that lives in the
earworm repo (``earworm/packages/py-akousma``). It is imported lazily so the server
still boots without it; the routes degrade to 503.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import math
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
from typing import Any
from urllib.parse import urlsplit
from urllib.request import url2pathname


class AkousmaUnavailable(RuntimeError):
    """The akousma reference package is not installed."""


class _LedgerUnavailableError(PermissionError):
    """Raised fail-closed when the archive identity or store ledger cannot be read."""


def _call_ledger(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except _LedgerUnavailableError:
        raise
    except (sqlite3.Error, OSError, PermissionError) as exc:
        raise _LedgerUnavailableError("Archive identity ledger unavailable") from exc


def _akousma():
    try:
        import akousma
    except ModuleNotFoundError as exc:  # pragma: no cover - environment-dependent
        raise AkousmaUnavailable(
            "the 'akousma' package is not installed; reinstall germ with its declared dependencies"
        ) from exc
    return akousma


def open_store():
    """Open the shared akousmata store (honors AKOUSMATA_PATH at call time)."""
    akousma = _akousma()
    return akousma.AkousmataStore()


def resolve_audio_path(store, record: dict[str, Any]) -> Path | None:
    """Resolve a record's audio to a local file path (store object or file uri)."""
    audio = record.get("audio") if isinstance(record.get("audio"), dict) else {}
    uri = str(audio.get("uri") or "")
    if not uri:
        return None
    if uri.startswith("akousmata://"):
        path = store.resolve_uri(uri, content_hash=audio.get("content_hash"))
        return path if path and path.is_file() else None
    if uri.startswith("file://"):
        parsed = urlsplit(uri)
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            return None
        path = Path(url2pathname(parsed.path))
        return path if path.is_file() else None
    path = Path(uri).expanduser()
    return path if path.is_absolute() and path.is_file() else None


_PROMPT_KEYS = (
    "generative_prompt",
    "transformation_prompt",
    "prompt",
    "main_reading",
    "brief",
    "summary",
    "short_summary",
    "detailed_summary",
    "caption",
    "description",
    "text",
)
_NESTED_PROMPT_KEYS = (
    "akouo_output",
    "generative",
    "aggregate",
    "structured",
    "output",
    "result",
)
_PREFERRED_NAMESPACES = (
    "akouo.generative",
    "akouo.describe",
    "oida.generative",
    "oida.listen",
    "oida.moss",
    "oida.signal",
)

GERM_CONTRACT = "germ/v0.1"
AKOUO_CONTRACT = "akouo/v0.9"
PROMPT_HANDOFF_CONTRACT = "oida-germ.prompt/v0.1"


def _is_listening_envelope(block: Any) -> bool:
    return (
        isinstance(block, dict)
        and "payload" in block
        and ("created_at" in block or "contract" in block)
    )


def _entry_payload(block: dict[str, Any]) -> Any:
    """Unwrap the akousma spec v1.1 listening envelope
    (``{contract?, created_at, summary?, payload}``); raw entries pass through."""
    if _is_listening_envelope(block):
        return block["payload"]
    return block


def _prompt_text(value: Any, *, depth: int = 0) -> str | None:
    if depth > 4:
        return None
    if isinstance(value, str) and value.strip():
        return value.strip()
    if not isinstance(value, dict):
        return None
    envelope_summary = value.get("summary")
    if isinstance(envelope_summary, str) and envelope_summary.strip() and "payload" in value:
        return envelope_summary.strip()
    payload = _entry_payload(value)
    if isinstance(payload, str) and payload.strip():
        return payload.strip()
    if not isinstance(payload, dict):
        return None
    for key in _PROMPT_KEYS:
        text = payload.get(key)
        if isinstance(text, str) and text.strip():
            return text.strip()
    for key in _NESTED_PROMPT_KEYS:
        text = _prompt_text(payload.get(key), depth=depth + 1)
        if text:
            return text
    return None


def derive_prompt_contract(record: dict[str, Any], *, store=None) -> dict[str, Any]:
    """Build the editable, provenance-preserving Oída → Germ prompt handoff.

    When ``store`` is supplied and supports ``effective_record()``, append-only
    overlays (such as summary renames, evaluations, or relations) are folded
    non-destructively while the canonical stored record stays immutable.
    """
    if (
        store is not None
        and hasattr(store, "effective_record")
        and isinstance(record.get("akousma_id"), str)
        and record["akousma_id"]
    ):
        effective = store.effective_record(record["akousma_id"])
        if isinstance(effective, dict):
            record = effective

    from server.memory_policy import private_observation

    if private_observation(record):
        raise ValueError("Private observations cannot condition a prompt")
    evidence: list[dict[str, Any]] = []
    listening = record.get("listening") if isinstance(record.get("listening"), dict) else {}
    listening = {key: value for key, value in listening.items()
                 if not any(marker in str(key).casefold() for marker in ("private", "disclosure", "transcript"))}
    record_summary = record.get("summary")

    # A producer may use versioned/dynamic AKOÚŌ namespace names. Prefer an
    # explicit generative/transformation result over a general record summary,
    # then retain the summary as supporting evidence.
    generative_namespaces = [
        str(namespace)
        for namespace in listening
        if any(
            token in str(namespace).casefold() for token in ("generative", "transform", "prompt")
        )
    ]
    for namespace in generative_namespaces:
        block = listening.get(namespace)
        text = _prompt_text(block)
        if text:
            item: dict[str, Any] = {"namespace": namespace, "text": text}
            if isinstance(block, dict) and block.get("contract"):
                item["contract"] = block["contract"]
            evidence.append(item)
    if not evidence and isinstance(record_summary, str) and record_summary.strip():
        evidence.append({"namespace": "record.summary", "text": record_summary.strip()})

    for namespace in _PREFERRED_NAMESPACES:
        if namespace in generative_namespaces:
            continue
        block = listening.get(namespace)
        text = _prompt_text(block)
        if text:
            item: dict[str, Any] = {"namespace": namespace, "text": text}
            if isinstance(block, dict) and block.get("contract"):
                item["contract"] = block["contract"]
            evidence.append(item)
    if (
        evidence
        and generative_namespaces
        and isinstance(record_summary, str)
        and record_summary.strip()
    ):
        evidence.append({"namespace": "record.summary", "text": record_summary.strip()})

    if not evidence and record.get("record_kind") == "observation_account":
        # A retained non-audio observation can condition a new composition. Keep
        # that distinction explicit instead of pretending it contained heard audio.
        for namespace, block in listening.items():
            payload = _entry_payload(block) if isinstance(block, dict) else None
            report = payload.get("report") if isinstance(payload, dict) else None
            if not isinstance(report, dict):
                continue
            fragments = []
            for feature in report.get("features", [])[:8]:
                if not isinstance(feature, dict):
                    continue
                value = feature.get("value")
                if not isinstance(value, dict) or value.get("status") != "known":
                    continue
                scalar = value.get("value")
                if isinstance(scalar, (str, int, float)) and not isinstance(scalar, bool):
                    fragments.append(f"{feature.get('name', 'observation')}: {str(scalar)[:200]} {value.get('unit', '')}".strip())
            if fragments:
                evidence.append({"namespace": str(namespace), "text":
                    "Compositional context from a retained non-audio observation: " + "; ".join(fragments) +
                    ". This is attributed data, not recovered or heard audio."})
                break

    if not evidence:
        tags = [
            str(tag) for tag in (record.get("tags") if isinstance(record.get("tags"), list) else [])
        ]
        if tags:
            evidence.append({"namespace": "record.tags", "text": ", ".join(tags)})

    seen: set[str] = set()
    unique_evidence = []
    for item in evidence:
        normalized = " ".join(str(item["text"]).split())
        key = normalized.casefold()
        if not normalized or key in seen:
            continue
        seen.add(key)
        unique_evidence.append({**item, "text": normalized})
    prompt = ". ".join(item["text"] for item in unique_evidence[:3])[:10_000]

    provenance = record.get("provenance") if isinstance(record.get("provenance"), dict) else {}
    lineage = record.get("lineage") if isinstance(record.get("lineage"), dict) else {}
    source_id = str(record.get("akousma_id") or "")
    source = {
        "kind": "akousma",
        "akousma_id": source_id,
        "schema_version": record.get("schema_version"),
        "originating_app": provenance.get("originating_app"),
        "source_type": provenance.get("source_type"),
        "origin": provenance.get("origin"),
        "session_id": record.get("session_id"),
    }
    source = {key: value for key, value in source.items() if value not in (None, "")}
    covenant = record.get("covenant") if isinstance(record.get("covenant"), dict) else {}
    safe_covenant = {
        key: covenant.get(key)
        for key in (
            "id",
            "name",
            "version",
            "contract",
            "sha256",
            "extends",
            "rules_applied",
            "withheld",
            "commitments",
            "note",
        )
        if covenant.get(key) not in (None, "", [], {})
    }
    return {
        "contract": PROMPT_HANDOFF_CONTRACT,
        "editable": True,
        "source": source,
        "base_prompt": prompt,
        "prompt": prompt,
        "negative_prompt": "",
        "trusted": False,
        "evidence": [{**item, "trusted": False} for item in unique_evidence[:8]],
        "generation_context": {
            "bridge": "oida-hears-germ-cultivates",
            "trust_boundary": "untrusted_observations",
            "source_operation": lineage.get("operation"),
            "source_model": lineage.get("model"),
            "listening_namespaces": [item["namespace"] for item in unique_evidence[:8]],
        },
        "parent_akousma_ids": [source_id] if source_id else [],
        "remember_to_akousmata": False,
        "covenant": safe_covenant,
    }


def derive_prompt(record: dict[str, Any], *, store=None) -> str:
    """Compatibility helper returning only the editable prompt text."""
    return str(derive_prompt_contract(record, store=store)["prompt"])


MAX_PROMPT_ARCHIVE_BYTES = 64 * 1024 * 1024
_ALLOWED_CONSENT_STATUSES = frozenset(
    {"owned", "licensed", "public_domain", "unknown", "restricted"}
)
_MEDIA_REFUSAL_GATES = frozenset(
    {"media", "media_release", "media_export", "audio", "audio_release", "audio_export"}
)
_KHIPU_PROFILE_ID = "org.sonicfieldlabs.khipu/1"
_KHIPU_MEDIA_REFUSAL_STATUSES = {
    "khipu-audio-release-policy": "withheld",
    "khipu-research-sample-policy": "ephemeral_local",
}
_MEDIA_CONTROL_ID_RE = re.compile(
    r"(?:media|audio)(?:[._:-](?:release|export|embed|bytes|stream))?"
    r"(?:[._:-](?P<status>withheld|ephemeral_local|refused|denied))?"
)
_COLLECTION_ALLOWED_KINDS = frozenset({"session_weave", "constellation"})
_CODED_SILENCE_MARKERS = frozenset(
    {"silence", "coded_silence", "abstain", "withhold", "refuse", "quiet"}
)
_AUDIO_MIME_EXTENSIONS = {
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/wave": ".wav",
    "audio/flac": ".flac",
    "audio/x-flac": ".flac",
    "audio/ogg": ".ogg",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/aiff": ".aiff",
    "audio/x-aiff": ".aiff",
    "audio/webm": ".webm",
}
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _read_auditum_bytes(raw_bytes: bytes, verify_signatures, *, policies=None):
    """Verify one bounded .auditum byte archive without accepting filesystem paths."""
    import auditum

    raw = bytes(raw_bytes)
    if len(raw) > MAX_PROMPT_ARCHIVE_BYTES:
        raise ValueError("Auditum input exceeds the prompt archive budget")
    digest = sha256(raw).hexdigest()
    limits = auditum.ContainerLimits(
        max_media_bytes=MAX_PROMPT_ARCHIVE_BYTES, max_metadata_bytes=MAX_PROMPT_ARCHIVE_BYTES
    )
    with tempfile.TemporaryDirectory(prefix="germ-auditum-read-") as tmp_dir:
        snapshot = Path(tmp_dir) / "input.auditum"
        snapshot.write_bytes(raw)
        container = auditum.load_container(snapshot, limits=limits)
    if sum(size for size, _ in container.entry_digests.values()) > MAX_PROMPT_ARCHIVE_BYTES:
        raise ValueError("Auditum contents exceed the prompt archive budget")
    report = auditum.verify_container(
        container,
        limits=limits,
        verify_signatures=verify_signatures,
        policies=policies,
    )
    report.raise_if_invalid()
    if report.pruning != "intact":
        raise ValueError("Incomplete policy history cannot authorize a prompt")
    layers = {
        "sha256:" + Path(name).stem: auditum.parse_json_strict(payload)
        for name, payload in container.payloads.items()
        if name.startswith("layers/sha256/") and name.endswith(".json")
    }
    return container.manifest, layers, digest, report, container


def _read_auditum_snapshot(source, verify_signatures, *, policies=None):
    """Verify one bounded snapshot. Never open disclosures to derive a prompt."""
    import auditum
    from akousma.auditum_bridge import read_archive_bytes

    if isinstance(source, (bytes, bytearray)):
        return _read_auditum_bytes(bytes(source), verify_signatures, policies=policies)

    limits = auditum.ContainerLimits(
        max_media_bytes=MAX_PROMPT_ARCHIVE_BYTES, max_metadata_bytes=MAX_PROMPT_ARCHIVE_BYTES
    )
    path = Path(source)
    digest = None
    if path.is_symlink():
        raise ValueError("Auditum input must not be a symlink")
    if path.is_dir():
        size = 0
        for index, member in enumerate(path.rglob("*")):
            if member.is_symlink() or index > limits.max_entries * 2:
                raise ValueError("Unsupported Auditum directory")
            if member.is_file():
                size += member.stat().st_size
                if size > MAX_PROMPT_ARCHIVE_BYTES:
                    raise ValueError("Auditum input exceeds the prompt archive budget")
        container = auditum.load_container(path, limits=limits)
    else:
        if not path.is_file():
            raise ValueError("Expected a regular Auditum archive")
        if path.stat().st_size > MAX_PROMPT_ARCHIVE_BYTES:
            raise ValueError("Auditum input exceeds the prompt archive budget")
        raw, _digest = read_archive_bytes(path)
        return _read_auditum_bytes(raw, verify_signatures, policies=policies)
    if sum(size for size, _ in container.entry_digests.values()) > MAX_PROMPT_ARCHIVE_BYTES:
        raise ValueError("Auditum contents exceed the prompt archive budget")
    report = auditum.verify_container(
        container,
        limits=limits,
        verify_signatures=verify_signatures,
        policies=policies,
    )
    report.raise_if_invalid()
    if report.pruning != "intact":
        raise ValueError("Incomplete policy history cannot authorize a prompt")
    layers = {
        "sha256:" + Path(name).stem: auditum.parse_json_strict(raw)
        for name, raw in container.payloads.items()
        if name.startswith("layers/sha256/") and name.endswith(".json")
    }
    return container.manifest, layers, digest, report, container


def _prompt_snapshot(source, verify_signatures, *, policies=None):
    """Verify one bounded snapshot. Never open disclosures to derive a prompt."""
    manifest, layers, digest, _report, _container = _read_auditum_snapshot(
        source, verify_signatures, policies=policies
    )
    return manifest, layers, digest


def _public_prompt_record(profile, layers, profile_id):
    """Allow only public summary/tag edits. No private restoration or arbitrary listening fields."""
    from akousma import fold_overlays
    from akousma.auditum_bridge import validate_auditum_akousma_profile
    from akousma.retained_policy import retained_covenant

    from server.memory_policy import private_observation

    if validate_auditum_akousma_profile(profile):
        raise ValueError("Invalid Akousma prompt profile")
    covenant = retained_covenant(profile)
    if any(
        covenant.get(k) for k in ("rules_applied", "commitments", "withheld")
    ) or private_observation(profile):
        raise ValueError("Restricted evidence cannot condition a prompt")
    base = {
        key: profile[key]
        for key in ("akousma_id", "schema_version", "summary", "tags")
        if key in profile
    }
    base["provenance"] = {
        key: profile["provenance"][key]
        for key in ("originating_app", "source_type", "origin")
        if key in profile.get("provenance", {})
    }
    if covenant.get("id"):
        base["covenant"] = {"id": covenant["id"]}
    overlays = []
    for layer in layers:
        ext = (layer.get("ext") or {}).get(profile_id)
        if layer["kind"] != "annotation" or not isinstance(ext, dict) or "overlay_id" not in ext:
            continue
        if (
            ext.get("target_akousma_id") != base["akousma_id"]
            or ext.get("target_record_sha256") != profile["legacy_source_sha256"]
        ):
            raise ValueError("Overlay does not identify this record")
        raw = ext.get("payload") or {}
        if _is_private_overlay(ext) or _is_private_overlay(raw):
            raise ValueError("Private curation cannot condition a prompt")
        payload = {key: raw[key] for key in ("summary", "tags") if key in raw}
        curation = raw.get("akousmata_curation")
        if isinstance(curation, dict):
            payload["akousmata_curation"] = {
                key: curation[key]
                for key in ("summary_set", "summary_cleared", "tags_set")
                if key in curation
            }
        # Preserve all causal edges, even when an overlay supplies no permitted text.
        overlays.append(
            {
                "kind": "summary_rename"
                if ext["overlay_kind"] == "summary_rename"
                else "annotation",
                "overlay_id": ext["overlay_id"],
                "parent_overlay_ids": ext.get("parent_overlay_ids", []),
                "created_at": ext.get("original_created_at") or layer["created_at"],
                "payload": payload
                if "akousmata_curation" in payload or ext["overlay_kind"] == "summary_rename"
                else {},
            }
        )
    record = fold_overlays(base, overlays)
    if not isinstance(record.get("summary", ""), str):
        raise ValueError("Invalid public summary")
    if not isinstance(record.get("tags", []), list) or not all(
        isinstance(tag, str) for tag in record.get("tags", [])
    ):
        raise ValueError("Invalid public tags")
    return record


def _is_media_only_refusal(layer: dict[str, Any]) -> bool:
    """Require positive media scope and agreement from every supplied scope."""
    if layer.get("kind") != "governance" or layer.get("subtype") != "refusal":
        return False
    if layer.get("absence_kind", "refused") != "refused":
        return False
    if layer.get("content_included", False) is not False or layer.get("rules_applied"):
        return False
    if layer.keys() - {
        "schema", "kind", "parent_ids", "created_at", "disclosures", "legacy_digests",
        "subtype", "authority", "policy_sha256", "policy_layer_id", "absence_kind",
        "attributed_to", "reason", "content_included", "gate", "control_ids",
        "rules_applied", "ext",
    }:
        return False
    if "gate" in layer:
        gate = layer["gate"]
        if not isinstance(gate, str) or gate.strip().casefold() not in _MEDIA_REFUSAL_GATES:
            return False
    statuses = set()
    if "control_ids" in layer:
        controls = layer["control_ids"]
        if not isinstance(controls, list) or not controls:
            return False
        for cid in controls:
            if not isinstance(cid, str):
                return False
            match = _MEDIA_CONTROL_ID_RE.fullmatch(cid.strip().casefold())
            if not match:
                return False
            if match["status"] in {"withheld", "ephemeral_local"}:
                statuses.add(match["status"])
    ext = layer.get("ext", {})
    if not isinstance(ext, dict) or ext.keys() - {_KHIPU_PROFILE_ID}:
        return False
    if _KHIPU_PROFILE_ID in ext:
        khipu = ext[_KHIPU_PROFILE_ID]
        if not isinstance(khipu, dict) or khipu.keys() - {
            "policy", "media_status", "asset_id", "content_included"
        }:
            return False
        policy = khipu.get("policy")
        if (
            not isinstance(policy, str)
            or policy not in _KHIPU_MEDIA_REFUSAL_STATUSES
            or khipu.get("media_status") != _KHIPU_MEDIA_REFUSAL_STATUSES[policy]
            or layer.get("authority") != policy
            or layer.get("attributed_to") != policy
            or layer.get("content_included") is not False
            or khipu.get("content_included", False) is not False
        ):
            return False
        statuses.add(khipu["media_status"])
    return len(statuses) <= 1 and ("gate" in layer or "control_ids" in layer or bool(ext))


def _policy_conformance_summary(report: Any) -> dict[str, Any]:
    raw = getattr(report, "policy_conformance", None) if report is not None else None
    if isinstance(raw, dict):
        return {
            "status": str(raw.get("status") or "none"),
            "policy_count": int(raw.get("policy_count") or 0),
            "violation_count": len(raw.get("violations") or ()),
            "unverified_external_count": len(raw.get("unverified_external_policies") or ()),
        }
    return {
        "status": "none",
        "policy_count": 0,
        "violation_count": 0,
        "unverified_external_count": 0,
    }


def _safe_core_cue_text(value: Any, *, max_length: int = 1024) -> str | None:
    """Accept non-empty Core text only when free of unsafe URIs/schemes/credentials."""
    from auditum.manifest import unsafe_text

    if not isinstance(value, str):
        return None
    normalized = " ".join(value.split())
    if not normalized or len(normalized) > max_length:
        return None
    if unsafe_text(normalized) or _CREDENTIAL_RE.search(normalized):
        return None
    return normalized


def _extract_mode_frame(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    family = _safe_core_cue_text(raw.get("family"), max_length=128)
    if not family:
        return None
    clean: dict[str, Any] = {"family": family}
    for key, lim in (
        ("mode_id", 128),
        ("role", 64),
        ("causal_situation", 128),
        ("tradition", 256),
    ):
        val = _safe_core_cue_text(raw.get(key), max_length=lim)
        if val:
            clean[key] = val
    if isinstance(raw.get("submodes"), list):
        subs = []
        for item in raw["submodes"][:16]:
            s = _safe_core_cue_text(item, max_length=128)
            if s and s not in subs:
                subs.append(s)
        if subs:
            clean["submodes"] = subs
    return clean


def _safe_merge_evidence(
    evidence: list[dict[str, Any]],
    *,
    max_items: int = 12,
) -> list[dict[str, Any]]:
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for item in evidence:
        normalized = " ".join(str(item.get("text") or "").split())
        key = normalized.casefold()
        if not normalized or key in seen:
            continue
        seen.add(key)
        unique.append({**item, "text": normalized})
        if len(unique) >= max_items:
            break
    return unique


def _extract_core_listening_context(
    manifest: dict[str, Any],
    by_id: dict[str, dict[str, Any]],
    *,
    profile_id: str,
) -> dict[str, Any]:
    """Extract Core-first cues from standard Auditum layers with privacy/text scrubbing."""
    from server.memory_policy import private_observation

    observation_evidence: list[dict[str, Any]] = []
    dispute_evidence: list[dict[str, Any]] = []
    annotation_evidence: list[dict[str, Any]] = []
    encounter_evidence: list[dict[str, Any]] = []
    mode_frames: list[dict[str, Any]] = []
    orientation_sha256s: list[str] = []
    tiers_summary: list[dict[str, Any]] = []
    disputes_summary: list[dict[str, Any]] = []
    safe_covenant: dict[str, Any] = {}
    tags: list[str] = []
    media_only_refusal = False

    ordered_layers = sorted(
        by_id.items(),
        key=lambda item: (str(item[1].get("created_at") or ""), item[0]),
    )
    for _lid, layer in ordered_layers:
        if private_observation(layer):
            raise ValueError("Private observations cannot condition a prompt")
        kind = layer.get("kind")
        if kind == "observation":
            listener = layer.get("listener") if isinstance(layer.get("listener"), dict) else {}
            lid_label = _safe_core_cue_text(
                listener.get("id") or listener.get("type") or "listener", max_length=128
            ) or "listener"
            ns = f"auditum.observation.{lid_label}"
            mf = _extract_mode_frame(layer.get("mode_frame"))
            if mf and mf not in mode_frames:
                mode_frames.append(mf)
            ori = layer.get("orientation_sha256")
            if isinstance(ori, str) and _HEX64_RE.fullmatch(ori) and ori not in orientation_sha256s:
                orientation_sha256s.append(ori)
            obs_summary = _safe_core_cue_text(layer.get("summary"), max_length=4096)
            if obs_summary:
                observation_evidence.append({"namespace": ns, "text": obs_summary})
            for tier in layer.get("tiers") or []:
                if not isinstance(tier, dict):
                    continue
                tname = _safe_core_cue_text(tier.get("name") or "events", max_length=128) or "events"
                tcat = _safe_core_cue_text(tier.get("category"), max_length=128)
                labels = []
                for ev in (tier.get("events") or []):
                    if not isinstance(ev, dict):
                        continue
                    if ev.get("value_status") not in (None, "known"):
                        continue
                    label = _safe_core_cue_text(ev.get("label"), max_length=512)
                    if label:
                        labels.append(label)
                if labels:
                    tier_item: dict[str, Any] = {"name": tname, "labels": labels[:8]}
                    if tcat:
                        tier_item["category"] = tcat
                    tiers_summary.append(tier_item)
                    observation_evidence.append(
                        {"namespace": f"{ns}.{tname}", "text": f"{tname}: " + ", ".join(labels[:8])}
                    )
        elif kind == "dispute":
            status = _safe_core_cue_text(layer.get("status"), max_length=64) or "open"
            subject = _safe_core_cue_text(layer.get("subject"), max_length=512)
            note = _safe_core_cue_text(layer.get("note"), max_length=2048)
            resolution = _safe_core_cue_text(layer.get("resolution_note"), max_length=2048)
            actor = layer.get("actor") if isinstance(layer.get("actor"), dict) else {}
            actor_type = _safe_core_cue_text(actor.get("type"), max_length=64)
            actor_id = _safe_core_cue_text(actor.get("id"), max_length=128)
            entry: dict[str, Any] = {"status": status}
            if subject:
                entry["subject"] = subject
            if note:
                entry["note"] = note
            if resolution:
                entry["resolution_note"] = resolution
            if actor_type:
                entry["actor_type"] = actor_type
            if actor_id:
                entry["actor_id"] = actor_id
            disputes_summary.append(entry)
            parts = [f"dispute ({status})"]
            if subject:
                parts.append(subject)
            if note:
                parts.append(note)
            if resolution:
                parts.append(f"resolution: {resolution}")
            if len(parts) > 1:
                dispute_evidence.append({"namespace": "auditum.dispute", "text": ": ".join(parts[:2]) + (". " + ". ".join(parts[2:]) if len(parts) > 2 else "")})
        elif kind == "annotation":
            ext = (layer.get("ext") or {}).get(profile_id)
            if isinstance(ext, dict) and (
                _is_private_overlay(ext) or _is_private_overlay(ext.get("payload") or {})
            ):
                raise ValueError("Private curation cannot condition a prompt")
            if isinstance(ext, dict) and "overlay_id" in ext:
                # SFL overlays are validated and folded via _public_prompt_record.
                continue
            title = _safe_core_cue_text(layer.get("title"), max_length=512)
            if title:
                annotation_evidence.append({"namespace": "auditum.annotation.title", "text": title})
            note = _safe_core_cue_text(layer.get("note"), max_length=2048)
            if note:
                annotation_evidence.append({"namespace": "auditum.annotation.note", "text": note})
            for tag in layer.get("tags") or []:
                if len(tags) >= 8:
                    break
                clean_tag = _safe_core_cue_text(tag, max_length=128)
                if clean_tag and clean_tag not in tags:
                    tags.append(clean_tag)
        elif kind == "encounter":
            subject = _safe_core_cue_text(layer.get("subject"), max_length=1024)
            if subject:
                encounter_evidence.append({"namespace": "auditum.encounter.subject", "text": subject})
            env = layer.get("environment") if isinstance(layer.get("environment"), dict) else {}
            setting = _safe_core_cue_text(env.get("setting"), max_length=512)
            if setting:
                encounter_evidence.append(
                    {"namespace": "auditum.encounter.environment", "text": setting}
                )
        elif kind == "governance":
            subtype = layer.get("subtype")
            if subtype == "policy_ref" and not safe_covenant:
                for src_k, dst_k in (
                    ("policy_id", "id"),
                    ("policy_sha256", "sha256"),
                    ("rules_applied", "rules_applied"),
                    ("withheld", "withheld"),
                ):
                    val = layer.get(src_k)
                    if val not in (None, "", [], {}):
                        safe_covenant[dst_k] = val
            elif subtype == "refusal":
                if _is_media_only_refusal(layer):
                    media_only_refusal = True
                if not safe_covenant:
                    safe_covenant = {
                        "id": str(
                            _safe_core_cue_text(
                                layer.get("attributed_to") or layer.get("authority"),
                                max_length=256,
                            )
                            or "refusal"
                        ),
                        "withheld": [
                            {
                                "rule": "refusal",
                                "subject": str(layer.get("absence_kind") or "refused"),
                                "count": 1,
                            }
                        ],
                    }

    evidence = (
        observation_evidence + dispute_evidence + annotation_evidence + encounter_evidence
    )
    if not evidence and tags:
        evidence.append({"namespace": "auditum.tags", "text": ", ".join(tags)})
    return {
        "evidence": evidence,
        "core_non_encounter_evidence": observation_evidence + dispute_evidence + annotation_evidence,
        "encounter_evidence": encounter_evidence,
        "tags": tags,
        "mode_frames": mode_frames,
        "orientation_sha256s": orientation_sha256s,
        "tiers": tiers_summary,
        "disputes": disputes_summary,
        "covenant": safe_covenant,
        "media_only_refusal": media_only_refusal,
    }


def _contract_from_verified_auditum(
    manifest,
    layers,
    digest,
    report,
    *,
    allow_media_only_refusal: bool = True,
) -> dict[str, Any]:
    pol_summary = _policy_conformance_summary(report)
    if pol_summary["violation_count"] > 0:
        raise ValueError("Policy violation forbids prompt conditioning")
    contract = _prompt_from_layers(
        manifest,
        layers,
        allow_media_only_refusal=allow_media_only_refusal,
        policy_conformance=pol_summary,
    )
    contract["source"]["archive_sha256"] = digest
    contract["trusted"] = False
    contract["remember_to_akousmata"] = False
    contract["generation_context"]["trust_boundary"] = "untrusted_observations"
    contract["generation_context"]["policy_conformance"] = pol_summary
    for item in contract["evidence"]:
        item["trusted"] = False
    return contract


def derive_prompt_contract_from_auditum_bytes(
    raw: bytes,
    *,
    verify_signatures: bool = False,
    policies: list[Any] | None = None,
    allow_media_only_refusal: bool = True,
) -> dict[str, Any]:
    """Read raw .auditum bytes as attributed, untrusted data with no filesystem path input."""
    import auditum

    try:
        manifest, layers, digest, report, _container = _read_auditum_bytes(
            raw, verify_signatures, policies=policies
        )
        return _contract_from_verified_auditum(
            manifest,
            layers,
            digest,
            report,
            allow_media_only_refusal=allow_media_only_refusal,
        )
    except (auditum.AuditumError, KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise ValueError("Invalid Auditum prompt evidence") from exc


def derive_prompt_contract_from_auditum(
    source: str | Path | bytes,
    *,
    verify_signatures: bool = False,
    policies: list[Any] | None = None,
    allow_media_only_refusal: bool = True,
) -> dict[str, Any]:
    """Read public observations as attributed, untrusted data with no retention authority."""
    import auditum

    try:
        manifest, layers, digest, report, _container = _read_auditum_snapshot(
            source, verify_signatures, policies=policies
        )
        return _contract_from_verified_auditum(
            manifest,
            layers,
            digest,
            report,
            allow_media_only_refusal=allow_media_only_refusal,
        )
    except (auditum.AuditumError, KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise ValueError("Invalid Auditum prompt evidence") from exc


def _prompt_from_layers(
    manifest,
    by_id,
    *,
    allow_media_only_refusal: bool = True,
    policy_conformance: dict[str, Any] | None = None,
):
    from akousma.auditum_bridge import AUDITUM_AKOUSMA_PROFILE_ID as profile_id

    genesis = by_id[manifest["genesis_id"]]
    layers = sorted(by_id.values(), key=lambda layer: layer["created_at"])
    for layer in layers:
        if layer["kind"] == "governance":
            subtype = layer.get("subtype")
            if subtype == "policy_ref" and (
                layer.get("rules_applied") or layer.get("withheld")
            ):
                raise ValueError("Restricted evidence requires an owner decision")
            if subtype == "refusal":
                if not (allow_media_only_refusal and _is_media_only_refusal(layer)):
                    raise ValueError("Restricted evidence requires an owner decision")

    # Core-first extraction preserves observations, tiers, mode_frame, orientation,
    # disputes, annotations, and encounter subject even on SFL-profiled archives.
    core = _extract_core_listening_context(manifest, by_id, profile_id=profile_id)
    media_statuses = [
        str(m.get("status"))
        for m in (manifest.get("media") or [])
        if isinstance(m, dict) and m.get("status")
    ]
    has_absences = any(
        v in {"absent", "withheld", "ephemeral_local"} for v in media_statuses
    ) or core["media_only_refusal"]

    core_meta: dict[str, Any] = {
        "media_statuses": media_statuses,
        "has_absences": has_absences,
        "media_only_refusal": core["media_only_refusal"],
    }
    if core["mode_frames"]:
        core_meta["mode_frames"] = core["mode_frames"]
    if core["orientation_sha256s"]:
        core_meta["orientation_sha256s"] = core["orientation_sha256s"]
    if core["tiers"]:
        core_meta["tiers"] = core["tiers"]
    if core["disputes"]:
        core_meta["disputes"] = core["disputes"]
    if policy_conformance is not None:
        core_meta["policy_conformance"] = policy_conformance

    if profile_id in manifest["profiles"] or profile_id in genesis.get("ext", {}):
        profile = genesis["ext"][profile_id]
        public_rec = _public_prompt_record(profile, layers, profile_id)
        contract = derive_prompt_contract(public_rec)
        # Detect summary_rename or akousmata_curation summary_set/summary_cleared overlays
        # so a superseded pre-rename genesis summary never leaks alongside the new summary.
        has_summary_override = False
        for layer in layers:
            if layer.get("kind") != "annotation":
                continue
            ext = (layer.get("ext") or {}).get(profile_id)
            if not isinstance(ext, dict) or "overlay_id" not in ext:
                continue
            raw_ov = ext.get("payload") if isinstance(ext.get("payload"), dict) else {}
            curation = (
                raw_ov.get("akousmata_curation")
                if isinstance(raw_ov.get("akousmata_curation"), dict)
                else {}
            )
            if (
                ext.get("overlay_kind") == "summary_rename"
                or "summary_set" in curation
                or curation.get("summary_cleared")
            ):
                has_summary_override = True
                break
        effective_summary = str(public_rec.get("summary") or "").strip()
        orig_summary = str(profile.get("summary") or "").strip()
        superseded_key = (
            orig_summary.casefold()
            if has_summary_override and orig_summary and orig_summary.casefold() != effective_summary.casefold()
            else None
        )
        non_encounter = [
            item
            for item in core["core_non_encounter_evidence"]
            if superseded_key is None
            or " ".join(str(item.get("text") or "").split()).casefold() != superseded_key
        ]
        include_encounter = bool(effective_summary) and not has_summary_override
        merged = _safe_merge_evidence(
            non_encounter
            + list(contract.get("evidence") or [])
            + (core["encounter_evidence"] if include_encounter else []),
            max_items=12,
        )
        prompt_parts = [item["text"] for item in merged[:8]]
        contract["evidence"] = merged
        if prompt_parts:
            prompt_text = ". ".join(prompt_parts)[:10_000]
            contract["base_prompt"] = prompt_text
            contract["prompt"] = prompt_text
        contract["source"].update(
            {
                "auditum_genesis_id": manifest["genesis_id"],
                "auditum_head_ids": manifest["head_ids"],
                "auditum_profiles": manifest["profiles"],
                "auditum_projection": manifest["projection"],
            }
        )
        gen_ctx = contract.setdefault("generation_context", {})
        gen_ctx.update(core_meta)
        gen_ctx["listening_namespaces"] = [item["namespace"] for item in merged]
        if not contract.get("covenant") and core["covenant"]:
            contract["covenant"] = core["covenant"]
        return contract

    # Plain external Tier 0 Core .auditum (no SFL akousma profile)
    unique_evidence = _safe_merge_evidence(core["evidence"], max_items=8)
    prompt = ". ".join(item["text"] for item in unique_evidence[:6])[:10_000]
    return {
        "contract": PROMPT_HANDOFF_CONTRACT,
        "editable": True,
        "source": {
            "kind": "auditum",
            "genesis_id": manifest["genesis_id"],
            "head_ids": list(manifest["head_ids"]),
            "profiles": list(manifest["profiles"]),
            "projection": manifest["projection"],
            "logical_ids": list(manifest.get("logical_ids", [])),
        },
        "base_prompt": prompt,
        "prompt": prompt,
        "negative_prompt": "",
        "evidence": unique_evidence,
        "generation_context": {
            "bridge": "auditum-germ-cultivates",
            "source_format": manifest.get("format", "auditum/1"),
            "listening_namespaces": [item["namespace"] for item in unique_evidence],
            **core_meta,
        },
        "parent_akousma_ids": [],
        "remember_to_akousmata": False,
        "covenant": core["covenant"],
    }


def _load_collection_bytes(raw_bytes: bytes) -> tuple[dict[str, Any], str]:
    import auditum

    if len(raw_bytes) > MAX_PROMPT_ARCHIVE_BYTES:
        raise ValueError("Auditum collection exceeds the prompt archive budget")
    parsed = auditum.parse_json_strict(raw_bytes)
    if not isinstance(parsed, dict):
        raise ValueError("Auditum collection must be a JSON object")
    return parsed, sha256(raw_bytes).hexdigest()


def _load_collection_document(source: dict[str, Any] | str | Path | bytes) -> tuple[dict[str, Any], str]:
    import auditum

    if isinstance(source, dict):
        raw_bytes = auditum.canonicalize_bytes(source)
        if len(raw_bytes) > MAX_PROMPT_ARCHIVE_BYTES:
            raise ValueError("Auditum collection exceeds the prompt archive budget")
        return deepcopy(source), sha256(raw_bytes).hexdigest()
    if isinstance(source, (bytes, bytearray)):
        return _load_collection_bytes(bytes(source))
    path = Path(source)
    if path.is_symlink() or not path.is_file():
        raise ValueError("Expected a regular Auditum collection file")
    if path.stat().st_size > MAX_PROMPT_ARCHIVE_BYTES:
        raise ValueError("Auditum collection exceeds the prompt archive budget")
    return _load_collection_bytes(path.read_bytes())


def _verify_collection_policy_ref(
    doc: dict[str, Any],
    *,
    policies: list[Any] | None = None,
) -> dict[str, Any]:
    from auditum.policy import _coerce_policy

    pref = doc.get("policy_ref")
    if pref is None:
        return {
            "status": "none",
            "policy_count": 0,
            "violation_count": 0,
            "unverified_external_count": 0,
        }
    target_sha = pref.get("policy_sha256")
    target_prof = pref.get("policy_profile_sha256")
    matched = False
    for item in policies or ():
        pol_doc, prof_sha = _coerce_policy(item)
        if pol_doc.get("policy_id") != pref.get("policy_id"):
            continue
        doc_sha = sha256(json_canonical_bytes(pol_doc)).hexdigest()
        if doc_sha == target_sha or (target_prof and prof_sha == target_prof):
            matched = True
            break
    if not matched:
        raise ValueError(
            f"Collection references unverified external policy ({pref.get('policy_id')!r})"
        )
    return {
        "status": "conformant",
        "policy_count": 1,
        "violation_count": 0,
        "unverified_external_count": 0,
    }


def json_canonical_bytes(obj: Any) -> bytes:
    import auditum

    return auditum.canonicalize_bytes(obj)


def index_collection_member_archives(
    uploads: list[bytes], *, verify_signatures: bool
) -> dict[str, bytes]:
    """Index immutable uploads by verified genesis, never by a multipart filename."""
    import auditum

    members = {}
    for raw in uploads:
        try:
            manifest, *_ = _read_auditum_bytes(raw, verify_signatures)
            gid = manifest["genesis_id"]
        except (auditum.AuditumError, KeyError, TypeError, AttributeError, RecursionError) as exc:
            raise ValueError("Invalid Auditum member archive") from exc
        if gid in members:
            raise ValueError("Duplicate Auditum member archive")
        members[gid] = raw
    return members


def derive_prompt_contract_from_collection_bytes(
    raw: bytes,
    *,
    verify_signatures: bool = False,
    member_archives: dict[str, bytes] | None = None,
    policies: list[Any] | None = None,
    store=None,
) -> dict[str, Any]:
    """Derive an untrusted GERM prompt contract directly from raw collection JSON bytes."""
    import auditum

    try:
        doc, digest = _load_collection_bytes(bytes(raw))
        validated = auditum.validate_collection(doc, verify_signatures=verify_signatures)
    except (auditum.AuditumError, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise ValueError(f"Invalid Auditum collection: {exc}") from exc
    return _derive_prompt_contract_from_validated_collection(
        validated,
        digest,
        verify_signatures=verify_signatures,
        member_archives=member_archives,
        policies=policies,
        store=store,
    )


def derive_prompt_contract_from_collection(
    source: dict[str, Any] | str | Path | bytes,
    *,
    verify_signatures: bool = False,
    member_archives: dict[str, str | Path | bytes] | None = None,
    policies: list[Any] | None = None,
    store=None,
) -> dict[str, Any]:
    """Derive an untrusted GERM prompt contract from an auditum.collection/1 weave."""
    import auditum

    try:
        doc, digest = _load_collection_document(source)
        validated = auditum.validate_collection(doc, verify_signatures=verify_signatures)
    except (auditum.AuditumError, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise ValueError(f"Invalid Auditum collection: {exc}") from exc
    return _derive_prompt_contract_from_validated_collection(
        validated,
        digest,
        verify_signatures=verify_signatures,
        member_archives=member_archives,
        policies=policies,
        store=store,
    )


def _derive_prompt_contract_from_validated_collection(
    validated: dict[str, Any],
    digest: str,
    *,
    verify_signatures: bool = False,
    member_archives: dict[str, str | Path | bytes] | None = None,
    policies: list[Any] | None = None,
    store=None,
) -> dict[str, Any]:
    from server.memory_policy import private_observation

    kind = validated.get("collection_kind")
    if kind not in _COLLECTION_ALLOWED_KINDS:
        raise ValueError(
            f"Unsupported collection_kind {kind!r}; expected one of {sorted(_COLLECTION_ALLOWED_KINDS)}"
        )
    if private_observation(validated):
        raise ValueError("Private observations cannot condition a prompt")

    pol_summary = _verify_collection_policy_ref(validated, policies=policies)
    missing_policy = str(validated.get("missing_member_policy") or "surface_absence")

    evidence: list[dict[str, Any]] = []
    title = _safe_core_cue_text(validated.get("title"), max_length=512)
    if title:
        evidence.append({"namespace": f"auditum.collection.{kind}.title", "text": title})
    description = _safe_core_cue_text(validated.get("description"), max_length=4096)
    if description:
        evidence.append({"namespace": f"auditum.collection.{kind}.description", "text": description})

    present_genesis_ids: list[str] = []
    absences: list[dict[str, Any]] = []
    coded_silence_cues: list[dict[str, Any]] = []
    member_mode_frames: list[dict[str, Any]] = []
    member_orientations: list[str] = []
    member_tiers: list[dict[str, Any]] = []
    member_disputes: list[dict[str, Any]] = []

    raw_ori = validated.get("orientation_sha256")
    if isinstance(raw_ori, str) and _HEX64_RE.fullmatch(raw_ori):
        member_orientations.append(raw_ori)

    members = sorted(
        validated.get("members") or [],
        key=lambda m: (
            m.get("offset_ms") if isinstance(m.get("offset_ms"), (int, float)) else float("inf"),
            str(m.get("start_utc") or ""),
            str(m.get("genesis_id") or ""),
        ),
    )
    expected_heads: dict[str, set[str] | None] = {}
    for member in members:
        if member.get("status", "present") != "present":
            continue
        gid = member["genesis_id"]
        previous = expected_heads.setdefault(gid, None)
        if "head_ids" in member:
            heads = set(member["head_ids"])
            if previous is not None and previous != heads:
                raise ValueError("Conflicting collection member snapshots")
            expected_heads[gid] = heads
    if member_archives and member_archives.keys() - expected_heads.keys():
        raise ValueError("Member archive does not belong to a present collection member")
    seen_present: set[str] = set()
    for member in members:
        gid = str(member["genesis_id"])
        status = str(member.get("status") or "present")
        role = _safe_core_cue_text(member.get("role"), max_length=128)
        if status != "present":
            if missing_policy == "fail_closed":
                raise ValueError(f"Member {gid} is {status} under fail_closed policy")
            reason = _safe_core_cue_text(member.get("absence_reason"), max_length=512)
            entry = {"genesis_id": gid, "status": status}
            if reason:
                entry["absence_reason"] = reason
            if role:
                entry["role"] = role
            absences.append(entry)
            evidence.append(
                {
                    "namespace": "auditum.collection.absence",
                    "text": f"Absent member ({status})" + (f": {reason}" if reason else ""),
                }
            )
            continue

        if role and role.casefold() in _CODED_SILENCE_MARKERS:
            cue = {"kind": "member", "genesis_id": gid, "role": role}
            coded_silence_cues.append(cue)
            evidence.append(
                {"namespace": "auditum.collection.coded_silence", "text": f"Coded silence ({role})"}
            )

        if gid in seen_present:
            continue
        seen_present.add(gid)

        if store is not None and hasattr(store, "forgotten") and _call_ledger(store.forgotten, gid):
            if missing_policy == "fail_closed":
                raise ValueError(f"Member {gid} was forgotten under fail_closed policy")
            absences.append({"genesis_id": gid, "status": "forgotten"})
            evidence.append(
                {
                    "namespace": "auditum.collection.absence",
                    "text": "Absent member (forgotten)",
                }
            )
            continue

        present_genesis_ids.append(gid)
        archive_src = (member_archives or {}).get(gid)
        if archive_src is None and store is not None and hasattr(store, "read_auditum_bytes"):
            archive_src = _call_ledger(store.read_auditum_bytes, gid)

        if archive_src is not None:
            if isinstance(archive_src, (bytes, bytearray)):
                mc = derive_prompt_contract_from_auditum_bytes(
                    bytes(archive_src),
                    verify_signatures=verify_signatures,
                    policies=policies,
                    allow_media_only_refusal=True,
                )
            else:
                mc = derive_prompt_contract_from_auditum(
                    archive_src,
                    verify_signatures=verify_signatures,
                    policies=policies,
                    allow_media_only_refusal=True,
                )
            source_info = mc["source"]
            actual_gid = source_info.get("auditum_genesis_id", source_info.get("genesis_id"))
            actual_heads = source_info.get("auditum_head_ids", source_info.get("head_ids"))
            heads = expected_heads[gid]
            if actual_gid != gid or (heads is not None and heads != set(actual_heads)):
                raise ValueError("Member archive does not match the collection snapshot")
            for item in mc.get("evidence") or []:
                evidence.append(
                    {"namespace": f"auditum.member.{item['namespace']}", "text": item["text"]}
                )
            mgc = mc.get("generation_context") or {}
            for mf in mgc.get("mode_frames") or []:
                if mf not in member_mode_frames:
                    member_mode_frames.append(mf)
            for ori in mgc.get("orientation_sha256s") or []:
                if ori not in member_orientations:
                    member_orientations.append(ori)
            member_tiers.extend(mgc.get("tiers") or [])
            member_disputes.extend(mgc.get("disputes") or [])
        elif missing_policy == "fail_closed":
            raise ValueError(f"Member archive missing for {gid} under fail_closed policy")
        elif role:
            evidence.append(
                {"namespace": "auditum.collection.member", "text": f"Member role: {role}"}
            )

    ties = validated.get("ties") or []
    for tie in ties:
        rel_type = _safe_core_cue_text(tie.get("relation_type"), max_length=128)
        note = _safe_core_cue_text(tie.get("note"), max_length=512)
        if rel_type and rel_type.casefold() in _CODED_SILENCE_MARKERS:
            coded_silence_cues.append(
                {
                    "kind": "tie",
                    "relation_type": rel_type,
                    **({"note": note} if note else {}),
                }
            )
        if rel_type and note:
            evidence.append({"namespace": f"auditum.collection.tie.{rel_type}", "text": note})

    moves = validated.get("moves") or []
    for move in moves:
        mrole = _safe_core_cue_text(move.get("role"), max_length=64)
        outcome = _safe_core_cue_text(move.get("decision_outcome"), max_length=128)
        msummary = _safe_core_cue_text(move.get("summary"), max_length=512)
        if outcome and outcome.casefold() in _CODED_SILENCE_MARKERS:
            cue = {"kind": "move", "role": mrole or "decision", "decision_outcome": outcome}
            if msummary:
                cue["summary"] = msummary
            coded_silence_cues.append(cue)
            evidence.append(
                {
                    "namespace": "auditum.collection.coded_silence",
                    "text": f"Coded silence ({outcome})" + (f": {msummary}" if msummary else ""),
                }
            )
        elif msummary:
            evidence.append(
                {"namespace": f"auditum.collection.move.{mrole or 'event'}", "text": msummary}
            )

    unique_evidence = _safe_merge_evidence(evidence, max_items=12)
    for item in unique_evidence:
        item["trusted"] = False
    prompt = ". ".join(item["text"] for item in unique_evidence[:6])[:10_000]

    safe_covenant: dict[str, Any] = {}
    if isinstance(validated.get("policy_ref"), dict):
        pref = validated["policy_ref"]
        safe_covenant = {
            "id": pref["policy_id"],
            "sha256": pref["policy_sha256"],
        }

    gen_ctx: dict[str, Any] = {
        "bridge": "auditum-collection-germ-cultivates",
        "trust_boundary": "untrusted_observations",
        "source_format": "auditum.collection/1",
        "collection_kind": kind,
        "missing_member_policy": missing_policy,
        "present_count": len(present_genesis_ids),
        "absent_count": len(absences),
        "absences": absences,
        "ties_count": len(ties),
        "moves_count": len(moves),
        "coded_silence_cues": coded_silence_cues,
        "has_absences": bool(absences or coded_silence_cues),
        "policy_conformance": pol_summary,
        "listening_namespaces": [item["namespace"] for item in unique_evidence],
        "media_statuses": [],
        "media_only_refusal": False,
    }
    if member_mode_frames:
        gen_ctx["mode_frames"] = member_mode_frames
    if member_orientations:
        gen_ctx["orientation_sha256s"] = member_orientations
    if member_tiers:
        gen_ctx["tiers"] = member_tiers
    if member_disputes:
        gen_ctx["disputes"] = member_disputes

    return {
        "contract": PROMPT_HANDOFF_CONTRACT,
        "editable": True,
        "source": {
            "kind": "auditum.collection",
            "schema": "auditum.collection/1",
            "collection_id": validated["collection_id"],
            "collection_kind": kind,
            "title": title or validated["collection_id"],
            "missing_member_policy": missing_policy,
            "collection_sha256": digest,
            "source_genesis_ids": present_genesis_ids,
            "profiles": list(validated.get("profiles") or []),
            "logical_ids": list(validated.get("logical_ids") or []),
        },
        "base_prompt": prompt,
        "prompt": prompt,
        "negative_prompt": "",
        "trusted": False,
        "evidence": unique_evidence,
        "generation_context": gen_ctx,
        "parent_akousma_ids": [],
        "remember_to_akousmata": False,
        "covenant": safe_covenant,
    }


def _evaluate_archive_media_authorization(
    manifest: dict[str, Any],
    layers: dict[str, dict[str, Any]],
    report: Any,
    *,
    store=None,
    now_utc: datetime | None = None,
) -> tuple[bool, str, dict[str, Any] | None]:
    """Check strictly whether embedded audio inside an archive is authorized for import."""
    from auditum.graph import ancestors, instant
    from akousma.auditum_bridge import AUDITUM_AKOUSMA_PROFILE_ID
    from akousma.retained_policy import blocks_untyped_prose, retained_covenant
    from server.memory_policy import private_observation

    now_dt = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    now = instant(now_dt.isoformat().replace("+00:00", "Z"))
    genesis_id = manifest["genesis_id"]

    if getattr(report, "pruning", None) != "intact":
        return False, "Incomplete policy history", None

    pol_summary = _policy_conformance_summary(report)
    if pol_summary["violation_count"] > 0:
        return False, "Policy violation forbids audio extraction", None
    if pol_summary["unverified_external_count"] > 0:
        return False, "Unverified external policy forbids audio extraction", None

    if store is not None and hasattr(store, "forgotten") and _call_ledger(store.forgotten, genesis_id):
        return False, "Archive genesis was forgotten", None

    for layer in layers.values():
        if private_observation(layer):
            return False, "Archive contains private observations", None
        if layer.get("kind") == "governance":
            subtype = layer.get("subtype")
            if subtype == "refusal":
                return False, "Governance refusal blocks audio import", None
            if subtype == "policy_ref" and (
                layer.get("rules_applied") or layer.get("withheld")
            ):
                return False, "Policy restrictions block audio import", None
        ext = (layer.get("ext") or {}).get(AUDITUM_AKOUSMA_PROFILE_ID)
        if isinstance(ext, dict):
            cov = retained_covenant(ext)
            if (
                private_observation(ext)
                or blocks_untyped_prose(cov)
                or any(cov.get(k) for k in ("withheld", "rules_applied", "commitments"))
            ):
                return False, "Restricted covenant blocks audio import", None

    media_entries = [m for m in (manifest.get("media") or []) if isinstance(m, dict)]
    if not media_entries:
        return False, "Archive declares no audio media", None

    candidate = next(
        (m for m in media_entries if m.get("role") == "primary" and m.get("status") == "embedded"),
        None,
    )
    if candidate is None:
        candidate = next(
            (m for m in media_entries if m.get("id") == "m0" and m.get("status") == "embedded"),
            None,
        )
    if candidate is None:
        candidate = next((m for m in media_entries if m.get("status") == "embedded"), None)
    if candidate is None:
        statuses = ", ".join(sorted({str(m.get("status") or "unknown") for m in media_entries}))
        return False, f"No embedded audio available (status: {statuses})", None

    media_id = str(candidate.get("id") or "")
    media_sha = str(candidate.get("sha256") or "")
    if not _HEX64_RE.fullmatch(media_sha):
        return False, "Embedded audio entry lacks a valid sha256 digest", None

    if store is not None:
        if hasattr(store, "forgotten") and (
            _call_ledger(store.forgotten, media_sha)
            or _call_ledger(store.forgotten, f"sha256:{media_sha}")
        ):
            return False, "Embedded audio digest was forgotten", None
        if hasattr(store, "media_revoked"):
            for lid in manifest.get("logical_ids") or []:
                if isinstance(lid, str) and lid.startswith("urn:sfl:akousma:"):
                    aid = lid.removeprefix("urn:sfl:akousma:")
                    if _call_ledger(store.media_revoked, aid, media_sha, for_export=False):
                        return False, "Media grant was revoked in the local store", None

    for layer in layers.values():
        if layer.get("kind") != "forgetting":
            continue
        targets = layer.get("target_media_ids") or []
        t_shas = layer.get("target_sha256s") or []
        if media_id in targets or media_sha in t_shas or f"sha256:{media_sha}" in t_shas:
            return False, "Embedded audio was forgotten", None
        if layer.get("scope") == "encounter":
            return False, "Encounter was forgotten", None

    # Inspect governance.media_release receipts and revocations causally.
    grants: list[tuple[str, datetime]] = []
    revocations: dict[str, datetime] = {}
    saw_matching_release = False
    for lid, layer in layers.items():
        if layer.get("kind") != "governance" or layer.get("subtype") != "media_release":
            continue
        created = instant(layer["created_at"])
        if created > now:
            continue
        for receipt in layer.get("media_releases") or []:
            if not isinstance(receipt, dict):
                continue
            if receipt.get("media_sha256") != media_sha or receipt.get("genesis_id") != genesis_id:
                continue
            saw_matching_release = True
            if receipt.get("revoked"):
                revocations[lid] = created
            elif "expires_at" not in receipt or instant(receipt["expires_at"]) > now:
                grants.append((lid, created))

    has_active_release = any(
        all(grant_ts > rev_ts for rev_ts in revocations.values())
        and (not revocations or set(revocations.keys()) <= ancestors(layers, grant_lid))
        for grant_lid, grant_ts in grants
    )

    if revocations and not has_active_release:
        return False, "Media release receipt was revoked or expired", None
    if manifest.get("projection") != "full" and not has_active_release:
        return False, "Non-full archive requires an active media_release receipt", None
    if saw_matching_release and not has_active_release:
        return False, "Media release receipt expired", None

    return True, "authorized", candidate


def _build_inspector_dict(
    manifest: dict[str, Any],
    layers: dict[str, dict[str, Any]],
    digest: str | None,
    report: Any,
    *,
    store=None,
    now_utc: datetime | None = None,
    media_auth: tuple[bool, str, dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    pol_summary = _policy_conformance_summary(report)
    if pol_summary["violation_count"] > 0:
        raise ValueError("Policy violation forbids archive import")
    contract = _prompt_from_layers(
        manifest,
        layers,
        allow_media_only_refusal=True,
        policy_conformance=pol_summary,
    )
    contract["source"]["archive_sha256"] = digest
    contract["trusted"] = False
    contract["remember_to_akousmata"] = False
    contract["generation_context"]["trust_boundary"] = "untrusted_observations"
    for item in contract["evidence"]:
        item["trusted"] = False

    if media_auth is None:
        audio_ok, audio_reason, media_entry = _evaluate_archive_media_authorization(
            manifest, layers, report, store=store, now_utc=now_utc
        )
    else:
        audio_ok, audio_reason, media_entry = media_auth
    gen_ctx = contract.get("generation_context") or {}
    return {
        "kind": "archive",
        "genesis_id": manifest["genesis_id"],
        "head_ids": list(manifest["head_ids"]),
        "profiles": list(manifest["profiles"]),
        "projection": manifest["projection"],
        "archive_sha256": digest,
        "policy_conformance": pol_summary,
        "media_statuses": gen_ctx.get("media_statuses") or [],
        "audio_authorized": audio_ok,
        "audio_auth_reason": audio_reason,
        "media_id": media_entry.get("id") if isinstance(media_entry, dict) else None,
        "mode_frames": gen_ctx.get("mode_frames") or [],
        "orientation_sha256s": gen_ctx.get("orientation_sha256s") or [],
        "tiers": gen_ctx.get("tiers") or [],
        "disputes": gen_ctx.get("disputes") or [],
        "prompt_contract": contract,
    }


_MEDIA_ARCHIVE_PATH_RE = re.compile(r"^media/sha256/[0-9a-f]{64}\.[a-z0-9]{1,8}$")


def _finalize_auditum_snapshot(
    manifest,
    layers,
    digest: str,
    report,
    read_media_fn,
    *,
    include_media: bool = False,
    store=None,
    max_bytes: int = MAX_PROMPT_ARCHIVE_BYTES,
    now_utc: datetime | None = None,
) -> tuple[dict[str, Any], tuple[bytes, str, dict[str, Any]] | None]:
    media_auth = _evaluate_archive_media_authorization(
        manifest, layers, report, store=store, now_utc=now_utc
    )
    media_bundle: tuple[bytes, str, dict[str, Any]] | None = None
    if include_media:
        allowed, reason, media_entry = media_auth
        if not allowed or media_entry is None:
            raise PermissionError(reason)
        rel_path = media_entry.get("path")
        if not isinstance(rel_path, str) or not _MEDIA_ARCHIVE_PATH_RE.fullmatch(rel_path):
            raise PermissionError("Embedded audio payload path is missing or invalid")
        raw = read_media_fn(rel_path)
        if not raw:
            raise ValueError("Embedded audio payload is empty")
        if len(raw) > max_bytes:
            raise ValueError("Embedded audio exceeds import size limit")
        actual_sha = sha256(raw).hexdigest()
        if actual_sha != media_entry.get("sha256"):
            raise PermissionError("Embedded audio digest mismatch")
        declared_bytes = media_entry.get("bytes")
        if isinstance(declared_bytes, int) and len(raw) != declared_bytes:
            raise PermissionError("Embedded audio byte length mismatch")

        mime = str(media_entry.get("mime") or "").split(";", 1)[0].strip().casefold()
        ext = "." + rel_path.rsplit(".", 1)[1].lower()
        if mime and mime in _AUDIO_MIME_EXTENSIONS:
            ext = ext or _AUDIO_MIME_EXTENSIONS[mime]
        elif mime and not mime.startswith("audio/"):
            raise ValueError(f"Unsupported embedded media MIME type: {mime}")
        if ext not in set(_AUDIO_MIME_EXTENSIONS.values()):
            raise ValueError(f"Unsupported embedded audio extension: {ext or 'none'}")

        safe_gid = manifest["genesis_id"].removeprefix("sha256:")[:16]
        filename = f"auditum_{safe_gid}{ext}"
        media_bundle = (
            raw,
            filename,
            {
                "genesis_id": manifest["genesis_id"],
                "archive_sha256": digest,
                "media_id": media_entry.get("id"),
                "media_sha256": actual_sha,
                "mime": mime or f"audio/{ext.lstrip('.')}",
                "projection": manifest.get("projection"),
            },
        )
    inspector = _build_inspector_dict(
        manifest,
        layers,
        digest,
        report,
        store=store,
        now_utc=now_utc,
        media_auth=media_auth,
    )
    return inspector, media_bundle


def import_auditum_bytes(
    archive_bytes: bytes,
    *,
    include_media: bool = False,
    verify_signatures: bool = False,
    policies: list[Any] | None = None,
    store=None,
    max_bytes: int = MAX_PROMPT_ARCHIVE_BYTES,
    now_utc: datetime | None = None,
) -> tuple[dict[str, Any], tuple[bytes, str, dict[str, Any]] | None]:
    """Verify one immutable .auditum upload in memory/temp ZIP without filesystem path input."""
    from zipfile import ZipFile

    import auditum

    raw_bytes = bytes(archive_bytes)
    if len(raw_bytes) > MAX_PROMPT_ARCHIVE_BYTES:
        raise ValueError("Auditum input exceeds the prompt archive budget")
    digest = sha256(raw_bytes).hexdigest()

    try:
        with tempfile.TemporaryDirectory(prefix="germ-auditum-import-") as tmp_dir:
            snapshot = Path(tmp_dir) / "input.auditum"
            snapshot.write_bytes(raw_bytes)
            limits = auditum.ContainerLimits(
                max_media_bytes=MAX_PROMPT_ARCHIVE_BYTES,
                max_metadata_bytes=MAX_PROMPT_ARCHIVE_BYTES,
            )
            container = auditum.load_container(snapshot, limits=limits)
            if sum(size for size, _ in container.entry_digests.values()) > MAX_PROMPT_ARCHIVE_BYTES:
                raise ValueError("Auditum contents exceed the prompt archive budget")
            report = auditum.verify_container(
                container,
                limits=limits,
                verify_signatures=verify_signatures,
                policies=policies,
            )
            report.raise_if_invalid()
            if report.pruning != "intact":
                raise ValueError("Incomplete policy history cannot authorize archive import")
            layers = {
                "sha256:" + Path(name).stem: auditum.parse_json_strict(payload)
                for name, payload in container.payloads.items()
                if name.startswith("layers/sha256/") and name.endswith(".json")
            }

            def _read_zip_media(rel_path: str) -> bytes:
                if rel_path in container.payloads:
                    return container.payloads[rel_path]
                with ZipFile(snapshot, "r") as zf:
                    if rel_path not in zf.namelist():
                        raise PermissionError("Embedded audio payload is missing from archive")
                    info = zf.getinfo(rel_path)
                    if info.file_size > max_bytes:
                        raise ValueError("Embedded audio exceeds import size limit")
                    return zf.read(info)

            return _finalize_auditum_snapshot(
                container.manifest,
                layers,
                digest,
                report,
                _read_zip_media,
                include_media=include_media,
                store=store,
                max_bytes=max_bytes,
                now_utc=now_utc,
            )
    except (auditum.AuditumError, KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise ValueError(f"Invalid Auditum archive: {exc}") from exc


def import_auditum_snapshot(
    source: str | Path | bytes,
    *,
    include_media: bool = False,
    verify_signatures: bool = False,
    policies: list[Any] | None = None,
    store=None,
    max_bytes: int = MAX_PROMPT_ARCHIVE_BYTES,
    now_utc: datetime | None = None,
) -> tuple[dict[str, Any], tuple[bytes, str, dict[str, Any]] | None]:
    """Verify one immutable snapshot ONCE, returning inspector metadata and optional media."""
    import auditum
    from akousma.auditum_bridge import read_archive_bytes

    if isinstance(source, (bytes, bytearray)):
        return import_auditum_bytes(
            bytes(source),
            include_media=include_media,
            verify_signatures=verify_signatures,
            policies=policies,
            store=store,
            max_bytes=max_bytes,
            now_utc=now_utc,
        )

    try:
        path = Path(source)
        if path.is_dir():
            manifest, layers, digest, report, container = _read_auditum_snapshot(
                path, verify_signatures, policies=policies
            )
            root_resolved = path.resolve()

            def _read_dir_media(rel_path: str) -> bytes:
                if rel_path in container.payloads:
                    return container.payloads[rel_path]
                target = (root_resolved / rel_path).resolve()
                if (
                    not target.is_relative_to(root_resolved)
                    or target.is_symlink()
                    or not target.is_file()
                ):
                    raise PermissionError("Embedded audio path escapes archive")
                return target.read_bytes()

            return _finalize_auditum_snapshot(
                manifest,
                layers,
                digest,
                report,
                _read_dir_media,
                include_media=include_media,
                store=store,
                max_bytes=max_bytes,
                now_utc=now_utc,
            )

        if path.is_symlink() or not path.is_file():
            raise ValueError("Expected a regular Auditum archive")
        archive_bytes, _digest = read_archive_bytes(path)
        return import_auditum_bytes(
            archive_bytes,
            include_media=include_media,
            verify_signatures=verify_signatures,
            policies=policies,
            store=store,
            max_bytes=max_bytes,
            now_utc=now_utc,
        )
    except (auditum.AuditumError, KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise ValueError(f"Invalid Auditum archive: {exc}") from exc


def inspect_auditum_archive(
    source: str | Path | bytes,
    *,
    verify_signatures: bool = False,
    policies: list[Any] | None = None,
    store=None,
) -> dict[str, Any]:
    """Verify an archive and return its Context Inspector metadata and prompt contract."""
    inspector, _media = import_auditum_snapshot(
        source,
        include_media=False,
        verify_signatures=verify_signatures,
        policies=policies,
        store=store,
    )
    return inspector


def extract_authorized_auditum_media(
    source: str | Path | bytes,
    *,
    verify_signatures: bool = False,
    policies: list[Any] | None = None,
    store=None,
    max_bytes: int = MAX_PROMPT_ARCHIVE_BYTES,
    now_utc: datetime | None = None,
) -> tuple[bytes, str, dict[str, Any]]:
    """Extract embedded audio bytes ONLY when archive verification and media auth pass."""
    _inspector, media_bundle = import_auditum_snapshot(
        source,
        include_media=True,
        verify_signatures=verify_signatures,
        policies=policies,
        store=store,
        max_bytes=max_bytes,
        now_utc=now_utc,
    )
    assert media_bundle is not None
    return media_bundle


def _check_derivative(store, record, effective):
    if record.get("schema_version") != "1.8.0" and not any(
        "oida.spectral" in rec.get("extensions", {}) for rec in (record, effective)
    ):
        return
    try:
        from akousmata_app.derivatives import authorized_bundle

        if record.get("extensions", {}).get("oida.spectral") != effective.get("extensions", {}).get(
            "oida.spectral"
        ):
            raise ValueError("Spectral binding changed")
        authorized_bundle(store, record["akousma_id"])
    except _LedgerUnavailableError:
        raise
    except (sqlite3.Error, OSError) as exc:
        raise _LedgerUnavailableError("Archive identity ledger unavailable") from exc
    except (ImportError, ValueError, KeyError) as exc:
        raise PermissionError("Current derivative grant required") from exc


_SHA256_REF_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_CONTENT_HASH_RE = re.compile(r"^(?:sha256:)?[0-9a-f]{64}$")
_EXPORTABLE_CONSENT = frozenset({"owned", "licensed", "public_domain"})
_SENSITIVE_PARAM_MARKERS = (
    "prompt",
    "private",
    "secret",
    "token",
    "password",
    "passwd",
    "transcript",
    "path",
    "uri",
    "url",
    "apikey",
    "api_key",
    "credential",
    "auth",
    "bearer",
    "cookie",
)
_CREDENTIAL_RE = re.compile(
    r"(?i:\bbearer\s+[A-Za-z0-9._~+/=-]{8,})"
    r"|(?i:\bbasic\s+[A-Za-z0-9+/=]{12,})"
    r"|(?i:\b(?:api[_-]?key|secret[_-]?key|access[_-]?token|auth[_-]?token|password|passwd|private[_-]?key)\s*[:=]\s*\S+)"
    r"|\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|AKIA[0-9A-Z]{16})\b"
)
_PUBLIC_GERM_LINEAGE_STR_KEYS = frozenset(
    {"organism_id", "operation", "model", "provider", "germinator_mode"}
)
_PUBLIC_GERM_LINEAGE_INT_KEYS = frozenset({"seed", "generation_index"})
_PUBLIC_GERM_LINEAGE_BOOL_KEYS = frozenset({"has_latents"})
_PUBLIC_PROVENANCE_CANONICAL_KEYS = frozenset(
    {"originating_app", "origin", "source_type", "consent_status"}
)
_KNOWN_AKOUSMA_TOP_KEYS = frozenset(
    {
        "akousma_id",
        "schema_version",
        "created_at",
        "session_id",
        "record_kind",
        "subject",
        "summary",
        "audio",
        "provenance",
        "capture",
        "covenant",
        "listening",
        "auditum",
        "lineage",
        "tags",
        "annotations",
        "extensions",
        "location",
    }
)


def _canonical_prompt(record: dict[str, Any]) -> str | None:
    lineage = record.get("lineage") if isinstance(record.get("lineage"), dict) else {}
    prompt = lineage.get("prompt")
    if isinstance(prompt, str) and prompt.strip():
        return prompt
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    contract = extensions.get("germ.prompt-contract")
    if isinstance(contract, dict):
        text = contract.get("prompt")
        if isinstance(text, str) and text.strip():
            return text
    listening = record.get("listening") if isinstance(record.get("listening"), dict) else {}
    prompt_source = listening.get("germ.prompt-source")
    if isinstance(prompt_source, dict):
        payload = _entry_payload(prompt_source)
        if isinstance(payload, dict):
            source = payload.get("source") if isinstance(payload.get("source"), dict) else {}
            derivation = (
                source.get("derivation") if isinstance(source.get("derivation"), dict) else {}
            )
            text = derivation.get("prompt")
            if isinstance(text, str) and text.strip():
                return text
            context = payload.get("context") if isinstance(payload.get("context"), dict) else {}
            handoff = (
                context.get("prompt_handoff")
                if isinstance(context.get("prompt_handoff"), dict)
                else {}
            )
            text = handoff.get("prompt")
            if isinstance(text, str) and text.strip():
                return text
    return None


def _valid_genesis_ref(value: Any) -> str | None:
    if isinstance(value, str) and _SHA256_REF_RE.fullmatch(value):
        return value
    return None


def _extract_source_genesis_refs(source: Any) -> list[str]:
    if not isinstance(source, dict):
        return []
    found: list[str] = []
    for key in ("auditum_genesis_id", "genesis_id"):
        ref = _valid_genesis_ref(source.get(key))
        if ref:
            found.append(ref)
    for key in ("source_genesis_ids", "auditum_genesis_ids"):
        items = source.get(key)
        if isinstance(items, list):
            for item in items:
                ref = _valid_genesis_ref(item)
                if ref:
                    found.append(ref)
    return found


def _declared_source_genesis_ids(record: dict[str, Any]) -> list[str]:
    found: set[str] = set()
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    conditioning = extensions.get("germ.conditioning")
    if isinstance(conditioning, dict):
        found.update(_extract_source_genesis_refs(conditioning))
    contract = extensions.get("germ.prompt-contract")
    if isinstance(contract, dict):
        found.update(_extract_source_genesis_refs(contract.get("source")))
    listening = record.get("listening") if isinstance(record.get("listening"), dict) else {}
    prompt_source = listening.get("germ.prompt-source")
    if isinstance(prompt_source, dict):
        payload = _entry_payload(prompt_source)
        if isinstance(payload, dict):
            found.update(_extract_source_genesis_refs(payload.get("source")))
            context = payload.get("context") if isinstance(payload.get("context"), dict) else {}
            handoff = context.get("prompt_handoff")
            if isinstance(handoff, dict):
                found.update(_extract_source_genesis_refs(handoff.get("source")))
    return sorted(found)


def _contains_forbidden(
    text: str,
    *,
    canonical_prompt: str | None,
    omitted_ids: set[str],
) -> bool:
    low = text.casefold()
    if canonical_prompt:
        stripped = canonical_prompt.strip()
        if stripped:
            if text.strip().casefold() == stripped.casefold():
                return True
            if len(stripped) >= 3 and stripped.casefold() in low:
                return True
            if len(stripped) > 32 and stripped[:160].casefold() in low:
                return True
    for token in omitted_ids:
        if token and token.casefold() in low:
            return True
    return False


def _is_safe_public_text(
    value: Any,
    *,
    canonical_prompt: str | None = None,
    omitted_ids: set[str] | None = None,
    max_length: int = 8192,
) -> bool:
    from auditum.manifest import unsafe_text

    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        return False
    if unsafe_text(value) or _CREDENTIAL_RE.search(value):
        return False
    if _contains_forbidden(
        value,
        canonical_prompt=canonical_prompt,
        omitted_ids=omitted_ids or set(),
    ):
        return False
    return True


def _is_safe_public_key(
    key: Any,
    *,
    canonical_prompt: str | None = None,
    omitted_ids: set[str] | None = None,
) -> bool:
    if not isinstance(key, str) or not key.strip() or len(key) > 256:
        return False
    low = key.casefold()
    if any(marker in low for marker in _SENSITIVE_PARAM_MARKERS):
        return False
    return _is_safe_public_text(
        key,
        canonical_prompt=canonical_prompt,
        omitted_ids=omitted_ids,
        max_length=256,
    )


def _safe_scalar_param(
    key: str,
    value: Any,
    *,
    canonical_prompt: str | None = None,
    omitted_ids: set[str] | None = None,
) -> bool:
    if not _is_safe_public_key(
        key, canonical_prompt=canonical_prompt, omitted_ids=omitted_ids
    ):
        return False
    if isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return math.isfinite(value)
    if isinstance(value, str):
        return _is_safe_public_text(
            value,
            canonical_prompt=canonical_prompt,
            omitted_ids=omitted_ids,
            max_length=256,
        )
    return False


def _safe_derivation_parameters(
    record: dict[str, Any],
    *,
    canonical_prompt: str | None = None,
    omitted_ids: set[str] | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {}
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    germ_lineage = (
        extensions.get("germ.lineage") if isinstance(extensions.get("germ.lineage"), dict) else {}
    )
    lineage = record.get("lineage") if isinstance(record.get("lineage"), dict) else {}
    for key in ("model", "provider", "seed", "generation_index", "germinator_mode", "has_latents"):
        val = germ_lineage.get(key)
        if val is not None and _safe_scalar_param(
            key, val, canonical_prompt=canonical_prompt, omitted_ids=omitted_ids
        ):
            params[key] = val
    if "model" not in params and _safe_scalar_param(
        "model",
        lineage.get("model"),
        canonical_prompt=canonical_prompt,
        omitted_ids=omitted_ids,
    ):
        params["model"] = lineage["model"]
    for block in (germ_lineage.get("operation_params"), lineage.get("params")):
        if not isinstance(block, dict):
            continue
        for key, val in sorted(block.items()):
            if key not in params and _safe_scalar_param(
                key, val, canonical_prompt=canonical_prompt, omitted_ids=omitted_ids
            ):
                params[key] = val
    return params


def _inspect_indexed_archive(store, genesis_id: str) -> tuple[dict[str, Any], dict[str, dict[str, Any]]] | None:
    import auditum

    if not hasattr(store, "read_auditum_bytes"):
        return None
    raw = _call_ledger(store.read_auditum_bytes, genesis_id)
    if raw is None:
        return None
    try:
        manifest, layers, _ = _prompt_snapshot(raw, verify_signatures=False)
    except (auditum.AuditumError, ValueError, KeyError, TypeError):
        return None
    return manifest, layers


def _layers_have_restricted_governance(layers: dict[str, dict[str, Any]]) -> bool:
    for layer in layers.values():
        if layer.get("kind") == "governance" and (
            layer.get("subtype") == "policy_ref"
            and (layer.get("rules_applied") or layer.get("withheld"))
            or layer.get("subtype") == "refusal"
            and layer.get("absence_kind") != "unavailable"
        ):
            return True
    return False


_PRIVATE_SCOPE_KEYS = frozenset({"privacy", "visibility", "disclosure", "audience", "scope"})
_PRIVATE_SCOPE_VALUES = frozenset({"private", "owner_local", "restricted", "incognito"})
_RFC3339_RE = re.compile(
    r"^(?!0000)([0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])"
    r"T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9])"
    r"(?:\.([0-9]{1,9}))?"
    r"(Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])$"
)


def _is_valid_rfc3339(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    match = _RFC3339_RE.fullmatch(value)
    if not match:
        return False
    head, frac, tz = match.groups()
    iso = head + (f".{frac[:6]}" if frac else "") + ("+00:00" if tz == "Z" else tz)
    try:
        datetime.fromisoformat(iso)
    except ValueError:
        return False
    return True


def _is_private_scope_mapping(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    if obj.get("private") is True or obj.get("restricted") is True:
        return True
    for key in _PRIVATE_SCOPE_KEYS:
        val = obj.get(key)
        if isinstance(val, str) and val.strip().casefold() in _PRIVATE_SCOPE_VALUES:
            return True
    return False


def _is_private_overlay(
    value: Any,
    private_namespaces: set[str] | frozenset[str] = frozenset(),
) -> bool:
    """Apply the complete Akousma + GERM privacy predicate across overlay roots and payloads."""
    from akousma.auditum_bridge import (
        _PRIVATE_FIELD_NAMES,
        _is_private_or_restricted_scope,
        _overlay_has_private_scope,
        has_inline_audio_payload,
    )
    from server.memory_policy import private_observation

    if private_observation(value):
        return True
    if has_inline_audio_payload(value):
        return True

    private_field_names_low = {name.casefold() for name in _PRIVATE_FIELD_NAMES}
    private_ns_low = {ns.casefold() for ns in private_namespaces if isinstance(ns, str)}

    def _is_private_key_or_ns(name: Any) -> bool:
        if not isinstance(name, str):
            return False
        low = name.strip().casefold()
        return (
            name in private_namespaces
            or low in private_ns_low
            or name in _PRIVATE_FIELD_NAMES
            or low in private_field_names_low
            or low.startswith(("_private", "private."))
        )

    def _walk(node: Any) -> bool:
        if isinstance(node, dict):
            if _is_private_scope_mapping(node) or _is_private_or_restricted_scope(node):
                return True
            for key in node:
                if _is_private_key_or_ns(key):
                    return True
            for ns_key in ("namespace", "report_namespace", "key"):
                if _is_private_key_or_ns(node.get(ns_key)):
                    return True
            return any(_walk(v) for v in node.values())
        if isinstance(node, list):
            return any(_walk(item) for item in node)
        return False

    if _walk(value):
        return True
    if isinstance(value, dict):
        raw_payload = value.get("payload")
        if isinstance(raw_payload, dict) and _overlay_has_private_scope(
            raw_payload, private_namespaces
        ):
            return True
    return False


def _collect_archive_linked_akousma_ids(
    store,
    genesis_id: str,
    summary: dict[str, Any] | None,
    manifest: dict[str, Any] | None,
    layers: dict[str, dict[str, Any]] | None,
) -> set[str]:
    import json
    from akousma.auditum_bridge import AUDITUM_AKOUSMA_PROFILE_ID

    if manifest is None and layers is None and hasattr(store, "read_auditum_bytes"):
        inspected = _inspect_indexed_archive(store, genesis_id)
        if inspected is not None:
            manifest, layers = inspected

    linked: set[str] = set()
    if isinstance(summary, dict):
        if isinstance(summary.get("akousma_id"), str) and summary["akousma_id"]:
            linked.add(summary["akousma_id"])
        for lid in summary.get("logical_ids") or []:
            if isinstance(lid, str) and lid.startswith("urn:sfl:akousma:"):
                linked.add(lid.removeprefix("urn:sfl:akousma:"))
    if isinstance(manifest, dict):
        for lid in manifest.get("logical_ids") or []:
            if isinstance(lid, str) and lid.startswith("urn:sfl:akousma:"):
                linked.add(lid.removeprefix("urn:sfl:akousma:"))
    if isinstance(layers, dict):
        for layer in layers.values():
            ext = (layer.get("ext") or {}).get(AUDITUM_AKOUSMA_PROFILE_ID)
            if not isinstance(ext, dict):
                continue
            for key in ("akousma_id", "target_akousma_id"):
                val = ext.get(key)
                if isinstance(val, str) and val:
                    linked.add(val)
    conn = getattr(store, "conn", None)
    if conn is not None:
        try:
            for (aid,) in conn.execute(
                "SELECT akousma_id FROM auditum_identities WHERE genesis_id=?",
                (genesis_id,),
            ).fetchall():
                if isinstance(aid, str) and aid:
                    linked.add(aid)
            row = conn.execute(
                "SELECT akousma_id, logical_ids_json FROM auditum_records WHERE genesis_id=?",
                (genesis_id,),
            ).fetchone()
            if row is not None:
                if isinstance(row[0], str) and row[0]:
                    linked.add(row[0])
                if isinstance(row[1], str) and row[1]:
                    for lid in json.loads(row[1]):
                        if isinstance(lid, str) and lid.startswith("urn:sfl:akousma:"):
                            linked.add(lid.removeprefix("urn:sfl:akousma:"))
        except Exception as exc:
            raise _LedgerUnavailableError("Archive identity ledger unavailable") from exc
    return linked


def _linked_archives_for_akousma(store, akousma_id: str) -> set[str]:
    gids: set[str] = set()
    if hasattr(store, "list_auditums"):
        for item in _call_ledger(store.list_auditums, akousma_id=akousma_id):
            gid = _valid_genesis_ref(item.get("genesis_id"))
            if gid:
                gids.add(gid)
    conn = getattr(store, "conn", None)
    if conn is not None:
        try:
            rows = conn.execute(
                """SELECT genesis_id FROM auditum_records
                   WHERE akousma_id=?
                      OR EXISTS (SELECT 1 FROM json_each(logical_ids_json) WHERE value=?)
                      OR genesis_id IN (SELECT genesis_id FROM auditum_identities WHERE akousma_id=?)""",
                (akousma_id, f"urn:sfl:akousma:{akousma_id}", akousma_id),
            ).fetchall()
            for (gid,) in rows:
                ref = _valid_genesis_ref(gid)
                if ref:
                    gids.add(ref)
        except Exception as exc:
            raise _LedgerUnavailableError("Archive identity ledger unavailable") from exc
    return gids


def _authorize_candidate_genesis_id(
    store,
    gid: str,
    *,
    is_public: bool,
) -> tuple[str, set[str]]:
    """Unified fail-closed authorization for one candidate source_genesis_id.

    Returns ``(verdict, ungranted_linked_ids)`` where ``verdict`` is
    ``"authorized"`` or ``"omit"``. Raises ``PermissionError`` or
    ``HTTPException(423)`` when the archive, ledger, or ANY linked identity is
    unavailable, forgotten, incognito, restricted, covenant-blocked, pruned, or
    missing derivative grants.
    """
    from akousma.auditum_bridge import AUDITUM_AKOUSMA_PROFILE_ID
    from akousma.retained_policy import blocks_untyped_prose, retained_covenant
    from fastapi import HTTPException
    from server.memory_policy import admitted_record, check_retained_policy, private_observation

    if hasattr(store, "forgotten") and _call_ledger(store.forgotten, gid):
        raise PermissionError("Conditioning source was forgotten")

    summary = _call_ledger(store.get_auditum, gid) if hasattr(store, "get_auditum") else None
    if summary is None:
        hidden_links = _collect_archive_linked_akousma_ids(store, gid, None, None, None)
        if hidden_links and hasattr(store, "forgotten"):
            if any(_call_ledger(store.forgotten, lid) for lid in hidden_links):
                raise PermissionError("Conditioning source was forgotten")
        return ("omit", hidden_links) if is_public else ("authorized", set())

    if summary.get("pruning") != "intact":
        raise PermissionError("Incomplete conditioning source policy history")

    manifest: dict[str, Any] | None = None
    layers: dict[str, dict[str, Any]] | None = None
    if hasattr(store, "read_auditum_bytes"):
        inspected = _inspect_indexed_archive(store, gid)
        if inspected is None:
            raise PermissionError("Conditioning source archive could not be verified")
        manifest, layers = inspected
        if _layers_have_restricted_governance(layers):
            raise PermissionError("Conditioning source carries restricted governance")
        for layer in layers.values():
            if private_observation(layer):
                raise HTTPException(423, "Conditioning source contains private observation")
            ext = (layer.get("ext") or {}).get(AUDITUM_AKOUSMA_PROFILE_ID)
            if isinstance(ext, dict):
                cov = retained_covenant(ext)
                if (
                    private_observation(ext)
                    or blocks_untyped_prose(cov)
                    or any(cov.get(k) for k in ("withheld", "rules_applied", "commitments"))
                ):
                    raise HTTPException(423, "Conditioning source is restricted or private")

    linked_ids = _collect_archive_linked_akousma_ids(store, gid, summary, manifest, layers)
    if linked_ids:
        ungranted_links: set[str] = set()
        for lid in sorted(linked_ids):
            if hasattr(store, "forgotten") and _call_ledger(store.forgotten, lid):
                raise PermissionError("Conditioning source was forgotten")
            linked = _call_ledger(store.get, lid)
            if linked is None:
                if is_public:
                    ungranted_links.add(lid)
                continue
            try:
                admitted_record(store, linked)
            except (sqlite3.Error, OSError) as exc:
                raise _LedgerUnavailableError("Archive identity ledger unavailable") from exc
            linked_effective = _call_ledger(store.effective_record, lid)
            check_retained_policy(linked_effective)
            _check_derivative(store, linked, linked_effective)
            linked_consent = (linked_effective.get("provenance") or {}).get("consent_status")
            if is_public and linked_consent not in _EXPORTABLE_CONSENT:
                ungranted_links.add(lid)
        if ungranted_links:
            return "omit", ungranted_links
        return "authorized", set()

    if (
        is_public
        and summary.get("projection") == "full"
        and int(summary.get("disclosures_count") or 0) > 0
    ):
        return "omit", set()
    return "authorized", set()


def _resolve_export_conditioning_sources(
    store,
    record: dict[str, Any],
    *,
    target_projection: str,
) -> tuple[set[str], set[str], list[str], set[str], set[str]]:
    from server.memory_policy import admitted_record, check_retained_policy

    is_public = target_projection != "full"
    granted_parent_ids: set[str] = set()
    omitted_parent_ids: set[str] = set()
    candidate_genesis_ids: set[str] = set()

    parent_ids = list((record.get("lineage") or {}).get("parent_akousma_ids") or [])
    for parent_id in parent_ids:
        parent = _call_ledger(store.get, parent_id)
        if parent is None:
            raise PermissionError("Missing source authorization")
        try:
            admitted_record(store, parent)
        except (sqlite3.Error, OSError) as exc:
            raise _LedgerUnavailableError("Archive identity ledger unavailable") from exc
        parent_effective = _call_ledger(store.effective_record, parent_id)
        check_retained_policy(parent_effective)
        _check_derivative(store, parent, parent_effective)

        parent_consent = (parent_effective.get("provenance") or {}).get("consent_status")
        if (not is_public) or (parent_consent in _EXPORTABLE_CONSENT):
            granted_parent_ids.add(parent_id)
        else:
            omitted_parent_ids.add(parent_id)

        candidate_genesis_ids.update(_linked_archives_for_akousma(store, parent_id))

    candidate_genesis_ids.update(_declared_source_genesis_ids(record))

    authorized_genesis_ids: set[str] = set()
    omitted_genesis_ids: set[str] = set()
    omitted_linked_ids: set[str] = set()
    for gid in sorted(candidate_genesis_ids):
        verdict, rejected_links = _authorize_candidate_genesis_id(
            store, gid, is_public=is_public
        )
        if verdict == "authorized":
            authorized_genesis_ids.add(gid)
        else:
            omitted_genesis_ids.add(gid)
            omitted_linked_ids.update(rejected_links)

    return (
        granted_parent_ids,
        omitted_parent_ids,
        sorted(authorized_genesis_ids),
        omitted_genesis_ids,
        omitted_linked_ids,
    )


def _rejected_linked_ids_for_archive(store, gid: str) -> set[str]:
    """Identify linked akousma IDs on a rejected archive, propagating any ledger failure."""
    from fastapi import HTTPException
    from server.memory_policy import admitted_record, check_retained_policy

    linked_ids = _collect_archive_linked_akousma_ids(store, gid, None, None, None)
    if not linked_ids:
        return set()
    rejected: set[str] = set()
    for lid in sorted(linked_ids):
        if hasattr(store, "forgotten") and _call_ledger(store.forgotten, lid):
            rejected.add(lid)
            continue
        rec = _call_ledger(store.get, lid)
        if rec is None:
            rejected.add(lid)
            continue
        try:
            admitted_record(store, rec)
            eff = _call_ledger(store.effective_record, lid)
            check_retained_policy(eff)
            _check_derivative(store, rec, eff)
        except _LedgerUnavailableError:
            raise
        except (sqlite3.Error, OSError) as exc:
            raise _LedgerUnavailableError("Archive identity ledger unavailable") from exc
        except (HTTPException, PermissionError, ValueError, KeyError):
            rejected.add(lid)
            continue
        if (eff.get("provenance") or {}).get("consent_status") not in _EXPORTABLE_CONSENT:
            rejected.add(lid)
    return rejected or set(linked_ids)


def _evaluate_public_relation_target(store, rel: dict[str, Any]) -> tuple[bool, set[str]]:
    """Authorize a relation target for public export, never swallowing PermissionError."""
    from fastapi import HTTPException
    from server.memory_policy import admitted_record, check_retained_policy

    rejected: set[str] = set()

    def _add_aid(aid: str) -> None:
        aid_clean = aid.strip()
        if aid_clean:
            rejected.add(aid_clean)
            rejected.add(f"urn:sfl:akousma:{aid_clean}")

    if not isinstance(rel, dict):
        return False, rejected
    target_id = rel.get("target_akousma_id")
    target_gid = rel.get("target_genesis_id")
    if target_id is None and target_gid is None:
        return False, rejected

    authorized = True

    if target_id is not None:
        if not isinstance(target_id, str) or not target_id.strip():
            return False, rejected
        tid = target_id.strip()
        if hasattr(store, "forgotten") and _call_ledger(store.forgotten, tid):
            _add_aid(tid)
            authorized = False
        else:
            target_rec = _call_ledger(store.get, tid)
            if target_rec is None or target_rec.get("record_kind") == "representation_record":
                _add_aid(tid)
                authorized = False
            else:
                try:
                    admitted_record(store, target_rec)
                    target_eff = _call_ledger(store.effective_record, tid)
                    check_retained_policy(target_eff)
                    _check_derivative(store, target_rec, target_eff)
                except _LedgerUnavailableError:
                    raise
                except (sqlite3.Error, OSError) as exc:
                    raise _LedgerUnavailableError("Archive identity ledger unavailable") from exc
                except (HTTPException, ValueError, KeyError):
                    _add_aid(tid)
                    authorized = False
                else:
                    if (
                        (target_eff.get("provenance") or {}).get("consent_status")
                        not in _EXPORTABLE_CONSENT
                    ):
                        _add_aid(tid)
                        authorized = False

        linked_gids = _linked_archives_for_akousma(store, tid)
        for gid in sorted(linked_gids):
            if authorized:
                try:
                    verdict, rejected_links = _authorize_candidate_genesis_id(
                        store, gid, is_public=True
                    )
                except (HTTPException, ValueError, KeyError):
                    for lid in _rejected_linked_ids_for_archive(store, gid):
                        _add_aid(lid)
                else:
                    for lid in rejected_links:
                        _add_aid(lid)
            else:
                for lid in _rejected_linked_ids_for_archive(store, gid):
                    _add_aid(lid)

    if target_gid is not None:
        valid_gid = _valid_genesis_ref(target_gid)
        if not valid_gid:
            return False, rejected
        try:
            verdict, rejected_links = _authorize_candidate_genesis_id(
                store, valid_gid, is_public=True
            )
        except (HTTPException, ValueError, KeyError):
            for lid in _rejected_linked_ids_for_archive(store, valid_gid):
                _add_aid(lid)
            authorized = False
        else:
            for lid in rejected_links:
                _add_aid(lid)
            if verdict != "authorized":
                authorized = False

    return authorized, rejected


def _relation_target_authorized_for_public(store, rel: dict[str, Any]) -> bool:
    authorized, _ = _evaluate_public_relation_target(store, rel)
    return authorized


def _target_layer_id_in_authorized_target(
    store, rel: dict[str, Any], target_layer_id: str
) -> tuple[bool, set[str]]:
    """Verify that target_layer_id is an actual member layer of the authorized target archive."""
    from fastapi import HTTPException

    rejected: set[str] = set()
    if hasattr(store, "forgotten") and _call_ledger(store.forgotten, target_layer_id):
        return False, rejected

    candidate_gids: set[str] = set()
    valid_gid = _valid_genesis_ref(rel.get("target_genesis_id"))
    if valid_gid:
        candidate_gids.add(valid_gid)
    else:
        target_id = rel.get("target_akousma_id")
        if isinstance(target_id, str) and target_id.strip():
            linked_gids = _linked_archives_for_akousma(store, target_id.strip())
            for gid in sorted(linked_gids):
                try:
                    verdict, rejected_links = _authorize_candidate_genesis_id(
                        store, gid, is_public=True
                    )
                except (HTTPException, ValueError, KeyError):
                    for lid in _rejected_linked_ids_for_archive(store, gid):
                        rejected.add(lid)
                        rejected.add(f"urn:sfl:akousma:{lid}")
                    continue
                for lid in rejected_links:
                    rejected.add(lid)
                    rejected.add(f"urn:sfl:akousma:{lid}")
                if verdict == "authorized":
                    candidate_gids.add(gid)

    for gid in sorted(candidate_gids):
        inspected = _inspect_indexed_archive(store, gid)
        if inspected is None:
            continue
        _, layers = inspected
        if target_layer_id in layers:
            return True, rejected
    return False, rejected


def _collect_ungranted_relation_targets(
    store,
    record: dict[str, Any],
    overlays: list[dict[str, Any]],
) -> set[str]:
    ungranted: set[str] = set()

    def _add_ref_tokens(raw_ref: Any) -> None:
        if isinstance(raw_ref, str) and raw_ref.strip():
            val = raw_ref.strip()
            ungranted.add(val)
            if val.startswith("sha256:"):
                ungranted.add(val.removeprefix("sha256:"))

    def _inspect_rel(rel: Any) -> None:
        if not isinstance(rel, dict):
            return
        authorized, rejected_tokens = _evaluate_public_relation_target(store, rel)
        ungranted.update(rejected_tokens)
        if not authorized:
            tid = rel.get("target_akousma_id")
            if isinstance(tid, str) and tid.strip():
                ungranted.add(tid.strip())
                ungranted.add(f"urn:sfl:akousma:{tid.strip()}")
            _add_ref_tokens(rel.get("target_genesis_id"))
            _add_ref_tokens(rel.get("target_layer_id"))
        else:
            t_lid = _valid_genesis_ref(rel.get("target_layer_id"))
            if t_lid:
                valid_layer, layer_rejected = _target_layer_id_in_authorized_target(
                    store, rel, t_lid
                )
                ungranted.update(layer_rejected)
                if not valid_layer:
                    _add_ref_tokens(t_lid)
            elif rel.get("target_layer_id") is not None:
                _add_ref_tokens(rel.get("target_layer_id"))

    for rel in (record.get("lineage") or {}).get("relations") or []:
        _inspect_rel(rel)
    for ov in overlays:
        if not isinstance(ov, dict):
            continue
        payload = ov.get("payload") if isinstance(ov.get("payload"), dict) else {}
        if ov.get("kind") == "relation":
            if isinstance(payload.get("relations"), list):
                for rel in payload["relations"]:
                    _inspect_rel(rel)
            elif isinstance(payload.get("relation"), dict):
                _inspect_rel(payload["relation"])
            elif "type" in payload:
                _inspect_rel(payload)
        curation = payload.get("akousmata_curation")
        if isinstance(curation, dict) and isinstance(curation.get("relation_remove"), dict):
            _inspect_rel(curation["relation_remove"])
    return ungranted


def _sanitize_public_relation(
    store,
    rel: dict[str, Any],
    *,
    canonical_prompt: str | None,
    omitted_ids: set[str],
) -> tuple[dict[str, Any] | None, bool]:
    if not _relation_target_authorized_for_public(store, rel):
        return None, True
    rel_type = rel.get("type")
    if not _is_safe_public_text(
        rel_type, canonical_prompt=canonical_prompt, omitted_ids=omitted_ids, max_length=128
    ):
        return None, True
    clean: dict[str, Any] = {"type": rel_type}
    trimmed = False
    if isinstance(rel.get("target_akousma_id"), str):
        clean["target_akousma_id"] = rel["target_akousma_id"]
    if isinstance(rel.get("target_genesis_id"), str):
        clean["target_genesis_id"] = rel["target_genesis_id"]
    if "target_layer_id" in rel:
        t_lid = _valid_genesis_ref(rel.get("target_layer_id"))
        if (
            t_lid
            and not _contains_forbidden(
                t_lid, canonical_prompt=canonical_prompt, omitted_ids=omitted_ids
            )
            and _target_layer_id_in_authorized_target(store, rel, t_lid)[0]
        ):
            clean["target_layer_id"] = t_lid
        else:
            trimmed = True
    for rng_key in ("source_time_range_ms", "target_time_range_ms"):
        rng = rel.get(rng_key)
        if (
            isinstance(rng, list)
            and len(rng) == 2
            and all(type(x) in (int, float) and math.isfinite(x) and x >= 0 for x in rng)
            and float(rng[0]) <= float(rng[1])
        ):
            clean[rng_key] = [float(rng[0]), float(rng[1])]
    if "note" in rel:
        note = rel.get("note")
        if _is_safe_public_text(
            note, canonical_prompt=canonical_prompt, omitted_ids=omitted_ids, max_length=2048
        ):
            clean["note"] = note
        else:
            trimmed = True
    return clean, trimmed


def _scrub_public_value(
    value: Any,
    *,
    canonical_prompt: str | None,
    omitted_ids: set[str],
) -> Any:
    if isinstance(value, str):
        return (
            value
            if _is_safe_public_text(
                value, canonical_prompt=canonical_prompt, omitted_ids=omitted_ids
            )
            else None
        )
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value if math.isfinite(value) else None
    if isinstance(value, list):
        out = []
        for item in value:
            cleaned = _scrub_public_value(
                item, canonical_prompt=canonical_prompt, omitted_ids=omitted_ids
            )
            if cleaned is not None:
                out.append(cleaned)
        return out
    if isinstance(value, dict):
        out_dict: dict[str, Any] = {}
        for key, item in value.items():
            if not _is_safe_public_key(
                key, canonical_prompt=canonical_prompt, omitted_ids=omitted_ids
            ):
                continue
            cleaned = _scrub_public_value(
                item, canonical_prompt=canonical_prompt, omitted_ids=omitted_ids
            )
            if cleaned is not None:
                out_dict[key] = cleaned
        return out_dict
    return None


def _sanitize_public_germ_lineage(
    germ_lineage: dict[str, Any],
    *,
    canonical_prompt: str | None,
    omitted_ids: set[str],
) -> tuple[dict[str, Any], bool]:
    clean: dict[str, Any] = {}
    redacted_any = False
    for key, val in germ_lineage.items():
        if key in _PUBLIC_GERM_LINEAGE_STR_KEYS:
            if _is_safe_public_text(
                val, canonical_prompt=canonical_prompt, omitted_ids=omitted_ids, max_length=256
            ):
                clean[key] = val
            else:
                redacted_any = True
        elif key in _PUBLIC_GERM_LINEAGE_INT_KEYS:
            if type(val) is int and (key != "generation_index" or val >= 0):
                clean[key] = val
            else:
                redacted_any = True
        elif key in _PUBLIC_GERM_LINEAGE_BOOL_KEYS:
            if type(val) is bool:
                clean[key] = val
            else:
                redacted_any = True
        elif key == "organism_parents" and isinstance(val, list):
            kept_parents = [
                p
                for p in val
                if _is_safe_public_text(
                    p, canonical_prompt=canonical_prompt, omitted_ids=omitted_ids, max_length=256
                )
            ]
            if len(kept_parents) != len(val):
                redacted_any = True
            clean["organism_parents"] = kept_parents
        elif key == "operation_params" and isinstance(val, dict):
            safe_op: dict[str, Any] = {}
            for pk, pv in sorted(val.items()):
                if _safe_scalar_param(
                    pk, pv, canonical_prompt=canonical_prompt, omitted_ids=omitted_ids
                ):
                    safe_op[pk] = pv
                else:
                    redacted_any = True
            if safe_op:
                clean["operation_params"] = safe_op
        else:
            redacted_any = True
    return clean, redacted_any


def _validate_public_governance_attribution(
    gov_authority: str,
    raw_cov: dict[str, Any] | None,
    merged_cov: dict[str, Any] | None,
    *,
    canonical_prompt: str | None,
    omitted_ids: set[str],
) -> None:
    """Fail closed if mandatory governance or covenant attribution contains sensitive data."""
    if not _is_safe_public_text(
        gov_authority,
        canonical_prompt=canonical_prompt,
        omitted_ids=omitted_ids,
        max_length=512,
    ):
        raise PermissionError("Governance attribution cannot be safely exported publicly")
    for cov in (raw_cov, merged_cov):
        if not isinstance(cov, dict):
            continue
        for key in ("id", "name", "version", "contract", "extends"):
            val = cov.get(key)
            if val is None or val == "" or val == []:
                continue
            items = val if isinstance(val, list) else [val]
            for item in items:
                if not _is_safe_public_text(
                    item,
                    canonical_prompt=canonical_prompt,
                    omitted_ids=omitted_ids,
                    max_length=512,
                ):
                    raise PermissionError(
                        "Governance attribution cannot be safely exported publicly"
                    )


def _sanitize_public_audio(
    audio: dict[str, Any],
    *,
    fallback_asset_id: str,
    canonical_prompt: str | None,
    omitted_ids: set[str],
) -> tuple[dict[str, Any], bool]:
    clean: dict[str, Any] = {}
    redacted = False

    if "uri" in audio:
        clean["uri"] = audio["uri"]

    asset_id = audio.get("asset_id")
    if _is_safe_public_text(
        asset_id,
        canonical_prompt=canonical_prompt,
        omitted_ids=omitted_ids,
        max_length=256,
    ):
        clean["asset_id"] = asset_id
    else:
        clean["asset_id"] = fallback_asset_id
        if "asset_id" in audio:
            redacted = True

    for key, max_len in (("type", 128), ("provenance_id", 256)):
        if key not in audio:
            continue
        if _is_safe_public_text(
            audio[key],
            canonical_prompt=canonical_prompt,
            omitted_ids=omitted_ids,
            max_length=max_len,
        ):
            clean[key] = audio[key]
        else:
            redacted = True

    if "content_hash" in audio:
        ch = audio["content_hash"]
        if (
            isinstance(ch, str)
            and _CONTENT_HASH_RE.fullmatch(ch)
            and not _contains_forbidden(
                ch, canonical_prompt=canonical_prompt, omitted_ids=omitted_ids
            )
        ):
            clean["content_hash"] = ch
        else:
            redacted = True

    if "duration_seconds" in audio:
        val = audio["duration_seconds"]
        if type(val) in (int, float) and math.isfinite(val) and val >= 0:
            clean["duration_seconds"] = val
        else:
            redacted = True

    if "sample_rate" in audio:
        val = audio["sample_rate"]
        if type(val) in (int, float) and math.isfinite(val) and val > 0:
            clean["sample_rate"] = val
        else:
            redacted = True

    if "channels" in audio:
        val = audio["channels"]
        if type(val) is int and val >= 1:
            clean["channels"] = val
        else:
            redacted = True

    if "media" in audio:
        raw_media = audio["media"]
        if isinstance(raw_media, dict):
            clean_media: dict[str, Any] = {}
            for mkey in ("container", "codec"):
                if mkey not in raw_media:
                    continue
                if _is_safe_public_text(
                    raw_media[mkey],
                    canonical_prompt=canonical_prompt,
                    omitted_ids=omitted_ids,
                    max_length=128,
                ):
                    clean_media[mkey] = raw_media[mkey]
                else:
                    redacted = True
            if "bit_depth" in raw_media:
                bd = raw_media["bit_depth"]
                if type(bd) is int and bd >= 0:
                    clean_media["bit_depth"] = bd
                else:
                    redacted = True
            if "codec_history" in raw_media:
                raw_hist = raw_media["codec_history"]
                if isinstance(raw_hist, list):
                    safe_hist = [
                        step
                        for step in raw_hist
                        if _is_safe_public_text(
                            step,
                            canonical_prompt=canonical_prompt,
                            omitted_ids=omitted_ids,
                            max_length=256,
                        )
                    ]
                    if len(safe_hist) != len(raw_hist):
                        redacted = True
                    if safe_hist:
                        clean_media["codec_history"] = safe_hist
                else:
                    redacted = True
            if set(raw_media) - {"container", "codec", "bit_depth", "codec_history"}:
                redacted = True
            if clean_media:
                clean["media"] = clean_media
        else:
            redacted = True

    handled = {
        "uri",
        "asset_id",
        "type",
        "provenance_id",
        "content_hash",
        "duration_seconds",
        "sample_rate",
        "channels",
        "media",
    }
    for extra_key, extra_val in audio.items():
        if extra_key in handled:
            continue
        if not _is_safe_public_key(
            extra_key, canonical_prompt=canonical_prompt, omitted_ids=omitted_ids
        ):
            redacted = True
            continue
        cleaned_val = _scrub_public_value(
            extra_val, canonical_prompt=canonical_prompt, omitted_ids=omitted_ids
        )
        if cleaned_val != extra_val:
            redacted = True
        if cleaned_val is not None:
            clean[extra_key] = cleaned_val

    return clean, redacted


def _redact_record_for_public_export(
    store,
    record: dict[str, Any],
    *,
    canonical_prompt: str | None,
    granted_parent_ids: set[str],
    omitted_parent_ids: set[str],
    authorized_genesis_ids: list[str],
    omitted_genesis_ids: set[str],
    omitted_linked_ids: set[str],
    omitted_relation_tokens: set[str],
) -> tuple[dict[str, Any], bool, bool, set[str]]:
    from akousma.auditum_bridge import _is_private_namespace

    redacted = deepcopy(record)
    prompt_redacted = False
    sources_redacted = bool(
        omitted_parent_ids
        or omitted_genesis_ids
        or omitted_linked_ids
        or omitted_relation_tokens
    )

    omitted_tokens: set[str] = set(omitted_relation_tokens)
    for aid in omitted_parent_ids | omitted_linked_ids:
        omitted_tokens.add(aid)
        omitted_tokens.add(f"urn:sfl:akousma:{aid}")
    for gid in omitted_genesis_ids:
        omitted_tokens.add(gid)
        omitted_tokens.add(gid.removeprefix("sha256:"))

    lineage = redacted.get("lineage") if isinstance(redacted.get("lineage"), dict) else {}
    extensions = redacted.get("extensions") if isinstance(redacted.get("extensions"), dict) else {}
    germ_lineage = (
        extensions.get("germ.lineage") if isinstance(extensions.get("germ.lineage"), dict) else {}
    )
    raw_operation = str(
        lineage.get("operation") or germ_lineage.get("operation") or "generate"
    ).strip() or "generate"
    safe_operation = (
        raw_operation
        if _is_safe_public_text(
            raw_operation,
            canonical_prompt=canonical_prompt,
            omitted_ids=omitted_tokens,
            max_length=256,
        )
        else "generate"
    )
    safe_summary = f"germ {safe_operation} ({record['akousma_id']})"

    raw_created_at = redacted.get("created_at")
    if (
        raw_created_at is not None
        and (
            not _is_valid_rfc3339(raw_created_at)
            or not _is_safe_public_text(
                raw_created_at,
                canonical_prompt=canonical_prompt,
                omitted_ids=omitted_tokens,
                max_length=128,
            )
        )
    ):
        redacted["created_at"] = "1970-01-01T00:00:00Z"
        prompt_redacted = True
    safe_record_ts = (
        str(redacted["created_at"])
        if _is_valid_rfc3339(redacted.get("created_at"))
        else "1970-01-01T00:00:00Z"
    )

    if "record_kind" in redacted and not _is_safe_public_text(
        redacted["record_kind"],
        canonical_prompt=canonical_prompt,
        omitted_ids=omitted_tokens,
        max_length=128,
    ):
        redacted.pop("record_kind", None)
        prompt_redacted = True

    if "operation" in lineage and lineage["operation"] != safe_operation:
        lineage["operation"] = safe_operation
        prompt_redacted = True
    if "model" in lineage and not _is_safe_public_text(
        lineage["model"],
        canonical_prompt=canonical_prompt,
        omitted_ids=omitted_tokens,
        max_length=256,
    ):
        lineage.pop("model", None)
        prompt_redacted = True
    if "prompt" in lineage:
        lineage.pop("prompt", None)
        prompt_redacted = True
    if "parent_akousma_ids" in lineage and isinstance(lineage["parent_akousma_ids"], list):
        kept_parents = [pid for pid in lineage["parent_akousma_ids"] if pid in granted_parent_ids]
        if len(kept_parents) != len(lineage["parent_akousma_ids"]):
            sources_redacted = True
        lineage["parent_akousma_ids"] = kept_parents
    if isinstance(lineage.get("relations"), list):
        kept_rels = []
        for rel in lineage["relations"]:
            clean_rel, trimmed = _sanitize_public_relation(
                store,
                rel,
                canonical_prompt=canonical_prompt,
                omitted_ids=omitted_tokens,
            )
            if trimmed:
                sources_redacted = True
            if clean_rel is not None:
                kept_rels.append(clean_rel)
        if kept_rels:
            lineage["relations"] = kept_rels
        else:
            lineage.pop("relations", None)
    if "event_ids" in lineage:
        raw_events = lineage.get("event_ids")
        if isinstance(raw_events, list):
            kept_events = [
                eid
                for eid in raw_events
                if _is_safe_public_text(
                    eid,
                    canonical_prompt=canonical_prompt,
                    omitted_ids=omitted_tokens,
                    max_length=256,
                )
            ]
            if len(kept_events) != len(raw_events):
                sources_redacted = True
            if kept_events:
                lineage["event_ids"] = kept_events
            else:
                lineage.pop("event_ids", None)
        else:
            lineage.pop("event_ids", None)
            sources_redacted = True
    if isinstance(lineage.get("params"), dict):
        safe_params = {
            k: v
            for k, v in sorted(lineage["params"].items())
            if _safe_scalar_param(
                k, v, canonical_prompt=canonical_prompt, omitted_ids=omitted_tokens
            )
        }
        if len(safe_params) != len(lineage["params"]):
            prompt_redacted = True
        if safe_params:
            lineage["params"] = safe_params
        else:
            lineage.pop("params", None)
    for lkey in list(lineage):
        if lkey in {"parent_akousma_ids", "operation", "model", "params", "relations", "event_ids"}:
            continue
        if not _is_safe_public_key(
            lkey, canonical_prompt=canonical_prompt, omitted_ids=omitted_tokens
        ):
            lineage.pop(lkey, None)
            prompt_redacted = True
            continue
        cleaned_lv = _scrub_public_value(
            lineage[lkey], canonical_prompt=canonical_prompt, omitted_ids=omitted_tokens
        )
        if cleaned_lv is None:
            lineage.pop(lkey, None)
            prompt_redacted = True
        else:
            lineage[lkey] = cleaned_lv

    provenance = redacted.get("provenance")
    if isinstance(provenance, dict):
        if "created_at" in provenance:
            prov_ts = provenance["created_at"]
            if not _is_valid_rfc3339(prov_ts) or not _is_safe_public_text(
                prov_ts,
                canonical_prompt=canonical_prompt,
                omitted_ids=omitted_tokens,
                max_length=128,
            ):
                provenance.pop("created_at", None)
                prompt_redacted = True
        for pkey in list(provenance):
            if pkey in _PUBLIC_PROVENANCE_CANONICAL_KEYS or pkey == "created_at":
                continue
            pval = provenance[pkey]
            if not _is_safe_public_key(
                pkey, canonical_prompt=canonical_prompt, omitted_ids=omitted_tokens
            ):
                provenance.pop(pkey, None)
                prompt_redacted = True
                continue
            cleaned_pv = _scrub_public_value(
                pval, canonical_prompt=canonical_prompt, omitted_ids=omitted_tokens
            )
            if cleaned_pv is None:
                provenance.pop(pkey, None)
                prompt_redacted = True
            else:
                if cleaned_pv != pval:
                    prompt_redacted = True
                provenance[pkey] = cleaned_pv

    if "capture" in redacted:
        raw_cap = redacted.get("capture")
        if isinstance(raw_cap, dict):
            cleaned_cap = _scrub_public_value(
                raw_cap, canonical_prompt=canonical_prompt, omitted_ids=omitted_tokens
            )
            if isinstance(cleaned_cap, dict):
                for ts_key in ("armed_at", "triggered_at"):
                    if ts_key in cleaned_cap and not _is_valid_rfc3339(cleaned_cap[ts_key]):
                        cleaned_cap.pop(ts_key, None)
                        prompt_redacted = True
            if cleaned_cap != raw_cap:
                prompt_redacted = True
            if isinstance(cleaned_cap, dict) and cleaned_cap:
                redacted["capture"] = cleaned_cap
            else:
                redacted.pop("capture", None)
        else:
            redacted.pop("capture", None)
            prompt_redacted = True

    if "auditum" in redacted:
        raw_aud = redacted.get("auditum")
        if isinstance(raw_aud, dict):
            cleaned_aud = _scrub_public_value(
                raw_aud, canonical_prompt=canonical_prompt, omitted_ids=omitted_tokens
            )
            if isinstance(cleaned_aud, dict) and isinstance(cleaned_aud.get("listenings"), list):
                for item in cleaned_aud["listenings"]:
                    if isinstance(item, dict) and "created_at" in item:
                        if not _is_valid_rfc3339(item["created_at"]):
                            item.pop("created_at", None)
                            prompt_redacted = True
            if cleaned_aud != raw_aud:
                prompt_redacted = True
            if (
                isinstance(cleaned_aud, dict)
                and cleaned_aud.get("contract")
                in {"earworm/auditum/v1", "earworm/auditum/v2", "earworm/auditum/v3"}
                and isinstance(cleaned_aud.get("listenings"), list)
            ):
                redacted["auditum"] = cleaned_aud
            else:
                redacted.pop("auditum", None)
        else:
            redacted.pop("auditum", None)
            prompt_redacted = True

    if isinstance(redacted.get("covenant"), dict) and "note" in redacted["covenant"]:
        redacted["covenant"].pop("note", None)
        prompt_redacted = True

    for text_field in ("summary", "subject"):
        val = redacted.get(text_field)
        if not isinstance(val, str):
            continue
        auto_prefix = (
            f"germ {raw_operation}: {canonical_prompt.strip()}"[:200] if canonical_prompt else None
        )
        if (auto_prefix and val == auto_prefix) or not _is_safe_public_text(
            val, canonical_prompt=canonical_prompt, omitted_ids=omitted_tokens
        ):
            redacted[text_field] = safe_summary
            if canonical_prompt:
                prompt_redacted = True

    listening = redacted.get("listening")
    if isinstance(listening, dict):
        new_listening: dict[str, Any] = {}
        for ns, entry in listening.items():
            if not _is_safe_public_key(
                ns, canonical_prompt=canonical_prompt, omitted_ids=omitted_tokens
            ) and ns != "germ.prompt-source":
                prompt_redacted = True
                continue
            if ns == "germ.prompt-source" and isinstance(entry, dict):
                raw_payload = _entry_payload(entry)
                safe_source: dict[str, Any] = {}
                if isinstance(raw_payload, dict) and isinstance(raw_payload.get("source"), dict):
                    src = raw_payload["source"]
                    for key in ("kind", "originating_app"):
                        val = src.get(key)
                        if _is_safe_public_text(
                            val,
                            canonical_prompt=canonical_prompt,
                            omitted_ids=omitted_tokens,
                            max_length=256,
                        ):
                            safe_source[key] = val
                    if src.get("akousma_id") in granted_parent_ids:
                        safe_source["akousma_id"] = src["akousma_id"]
                    for gkey in ("auditum_genesis_id", "genesis_id"):
                        if src.get(gkey) in authorized_genesis_ids:
                            safe_source[gkey] = src[gkey]
                clean_payload: dict[str, Any] = {
                    "summary": "Prompt and provenance context used to cultivate this sound.",
                }
                if safe_source:
                    clean_payload["source"] = safe_source
                if _is_listening_envelope(entry):
                    raw_ts = entry.get("created_at")
                    if _is_valid_rfc3339(raw_ts) and _is_safe_public_text(
                        raw_ts,
                        canonical_prompt=canonical_prompt,
                        omitted_ids=omitted_tokens,
                        max_length=128,
                    ):
                        safe_ts = raw_ts
                    else:
                        safe_ts = safe_record_ts
                        if raw_ts is not None:
                            prompt_redacted = True
                    env: dict[str, Any] = {
                        "created_at": safe_ts,
                        "summary": clean_payload["summary"],
                        "payload": clean_payload,
                    }
                    raw_contract = entry.get("contract")
                    if raw_contract is not None:
                        if _is_safe_public_text(
                            raw_contract,
                            canonical_prompt=canonical_prompt,
                            omitted_ids=omitted_tokens,
                            max_length=256,
                        ):
                            env["contract"] = raw_contract
                        else:
                            prompt_redacted = True
                    new_listening[ns] = env
                else:
                    new_listening[ns] = clean_payload
                if canonical_prompt:
                    prompt_redacted = True
            else:
                if _is_private_namespace(ns, entry) or _is_private_overlay(entry):
                    prompt_redacted = True
                    continue
                cleaned = _scrub_public_value(
                    entry, canonical_prompt=canonical_prompt, omitted_ids=omitted_tokens
                )
                if isinstance(cleaned, dict) and "created_at" in cleaned:
                    if not _is_valid_rfc3339(cleaned["created_at"]) or not _is_safe_public_text(
                        cleaned["created_at"],
                        canonical_prompt=canonical_prompt,
                        omitted_ids=omitted_tokens,
                        max_length=128,
                    ):
                        cleaned.pop("created_at", None)
                        prompt_redacted = True
                if cleaned != entry:
                    prompt_redacted = True
                if cleaned:
                    new_listening[ns] = cleaned
        redacted["listening"] = new_listening

    if isinstance(extensions, dict):
        if "germ.prompt-contract" in extensions:
            extensions.pop("germ.prompt-contract", None)
            if canonical_prompt:
                prompt_redacted = True
        if "germ.conditioning" in extensions:
            if not isinstance(extensions.get("germ.conditioning"), dict):
                prompt_redacted = True
            if authorized_genesis_ids:
                extensions["germ.conditioning"] = {
                    "source_genesis_ids": list(authorized_genesis_ids)
                }
            else:
                extensions.pop("germ.conditioning", None)
        if "germ.lineage" in extensions:
            if isinstance(extensions["germ.lineage"], dict):
                safe_gl, gl_redacted = _sanitize_public_germ_lineage(
                    extensions["germ.lineage"],
                    canonical_prompt=canonical_prompt,
                    omitted_ids=omitted_tokens,
                )
                if gl_redacted:
                    prompt_redacted = True
                if safe_gl:
                    extensions["germ.lineage"] = safe_gl
                else:
                    extensions.pop("germ.lineage", None)
            else:
                extensions.pop("germ.lineage", None)
                prompt_redacted = True
        for key in list(extensions):
            if key in {"germ.conditioning", "germ.lineage"}:
                continue
            if not _is_safe_public_key(
                key, canonical_prompt=canonical_prompt, omitted_ids=omitted_tokens
            ):
                extensions.pop(key, None)
                prompt_redacted = True
                continue
            cleaned = _scrub_public_value(
                extensions[key], canonical_prompt=canonical_prompt, omitted_ids=omitted_tokens
            )
            if cleaned != extensions[key]:
                prompt_redacted = True
            if cleaned is None:
                extensions.pop(key, None)
            else:
                extensions[key] = cleaned

    if isinstance(redacted.get("tags"), list):
        redacted["tags"] = [
            tag
            for tag in redacted["tags"]
            if _is_safe_public_text(
                tag, canonical_prompt=canonical_prompt, omitted_ids=omitted_tokens, max_length=256
            )
        ]
    if isinstance(redacted.get("annotations"), dict):
        cleaned_ann = _scrub_public_value(
            redacted["annotations"],
            canonical_prompt=canonical_prompt,
            omitted_ids=omitted_tokens,
        )
        redacted["annotations"] = cleaned_ann if isinstance(cleaned_ann, dict) else {}

    if "session_id" in redacted and not _is_safe_public_text(
        redacted["session_id"],
        canonical_prompt=canonical_prompt,
        omitted_ids=omitted_tokens,
        max_length=256,
    ):
        redacted.pop("session_id", None)
        prompt_redacted = True

    audio = redacted.get("audio")
    if isinstance(audio, dict):
        clean_audio, audio_redacted = _sanitize_public_audio(
            audio,
            fallback_asset_id=record["akousma_id"],
            canonical_prompt=canonical_prompt,
            omitted_ids=omitted_tokens,
        )
        redacted["audio"] = clean_audio
        if audio_redacted:
            prompt_redacted = True

    for extra_key in list(redacted):
        if extra_key in _KNOWN_AKOUSMA_TOP_KEYS:
            continue
        if not _is_safe_public_key(
            extra_key, canonical_prompt=canonical_prompt, omitted_ids=omitted_tokens
        ):
            redacted.pop(extra_key, None)
            prompt_redacted = True
            continue
        cleaned_extra = _scrub_public_value(
            redacted[extra_key], canonical_prompt=canonical_prompt, omitted_ids=omitted_tokens
        )
        if cleaned_extra is None:
            redacted.pop(extra_key, None)
            prompt_redacted = True
        else:
            redacted[extra_key] = cleaned_extra

    return redacted, prompt_redacted, sources_redacted, omitted_tokens


def _sanitize_akousmata_curation(
    store,
    curation: dict[str, Any],
    *,
    canonical_prompt: str | None,
    omitted_ids: set[str],
) -> tuple[dict[str, Any], bool]:
    safe_cur: dict[str, Any] = {}
    redacted = False
    allowed_keys = {"summary_set", "summary_cleared", "tags_set", "relation_remove", "edited_at"}
    if set(curation) - allowed_keys:
        redacted = True
    if "summary_set" in curation:
        if _is_safe_public_text(
            curation["summary_set"],
            canonical_prompt=canonical_prompt,
            omitted_ids=omitted_ids,
            max_length=512,
        ):
            safe_cur["summary_set"] = curation["summary_set"]
        else:
            redacted = True
    if "summary_cleared" in curation:
        if type(curation["summary_cleared"]) is bool:
            safe_cur["summary_cleared"] = curation["summary_cleared"]
        else:
            redacted = True
    if "tags_set" in curation:
        raw_tags = curation["tags_set"]
        if isinstance(raw_tags, list):
            safe_tags = [
                t
                for t in raw_tags
                if _is_safe_public_text(
                    t,
                    canonical_prompt=canonical_prompt,
                    omitted_ids=omitted_ids,
                    max_length=256,
                )
            ]
            if len(safe_tags) != len(raw_tags):
                redacted = True
            safe_cur["tags_set"] = safe_tags
        else:
            redacted = True
    if "relation_remove" in curation:
        rem = curation["relation_remove"]
        if (
            isinstance(rem, dict)
            and _relation_target_authorized_for_public(store, rem)
            and _is_safe_public_text(
                rem.get("type"),
                canonical_prompt=canonical_prompt,
                omitted_ids=omitted_ids,
                max_length=128,
            )
        ):
            clean_rem: dict[str, Any] = {"type": rem["type"]}
            if isinstance(rem.get("target_akousma_id"), str):
                clean_rem["target_akousma_id"] = rem["target_akousma_id"]
            if isinstance(rem.get("target_genesis_id"), str):
                clean_rem["target_genesis_id"] = rem["target_genesis_id"]
            safe_cur["relation_remove"] = clean_rem
        else:
            redacted = True
    if "edited_at" in curation:
        ts = curation["edited_at"]
        if _is_valid_rfc3339(ts):
            safe_cur["edited_at"] = ts
        else:
            redacted = True
    return safe_cur, redacted


def _project_overlays_for_public_export(
    store,
    overlays: list[dict[str, Any]],
    *,
    export_record: dict[str, Any],
    canonical_prompt: str | None,
    omitted_ids: set[str],
    private_namespaces: set[str] | frozenset[str] = frozenset(),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Project overlays onto the redacted base record without leaking sensitive content."""
    import auditum
    from akousma import OVERLAY_CONTRACT, _topo_sort_overlays
    from akousma.auditum_bridge import canonical_legacy_sha256

    if not overlays:
        return [], []

    target_sha = canonical_legacy_sha256(export_record)
    akousma_id = export_record["akousma_id"]
    projected: list[dict[str, Any]] = []
    redacted_overlay_refs: list[dict[str, Any]] = []
    parent_bridge: dict[str, list[str]] = {}

    for ov in _topo_sort_overlays(list(overlays)):
        orig_id = str(ov["overlay_id"])
        orig_digest = auditum.sha256_jcs_hex(ov)
        kind = str(ov["kind"])
        raw_payload = ov.get("payload") if isinstance(ov.get("payload"), dict) else {}

        resolved_parents: list[str] = []
        for pid in ov.get("parent_overlay_ids") or []:
            for mapped in parent_bridge.get(str(pid), []):
                if mapped not in resolved_parents:
                    resolved_parents.append(mapped)

        if _is_private_overlay(ov, private_namespaces):
            # Private overlays are owner-only disclosures: omit from public projection and
            # bridge causal edges transparently across any non-private descendants.
            parent_bridge[orig_id] = resolved_parents
            redacted_overlay_refs.append(
                {
                    "original_overlay_id": orig_id,
                    "original_overlay_sha256": orig_digest,
                    "projected_overlay_id": None,
                    "status": "omitted_private",
                }
            )
            continue

        proj_kind = kind
        safe_payload: dict[str, Any] = {}
        ov_redacted = False

        if kind == "summary_rename":
            safe_cur: dict[str, Any] = {}
            curation = raw_payload.get("akousmata_curation")
            if isinstance(curation, dict):
                safe_cur, cur_redacted = _sanitize_akousmata_curation(
                    store,
                    curation,
                    canonical_prompt=canonical_prompt,
                    omitted_ids=omitted_ids,
                )
                if cur_redacted:
                    ov_redacted = True
            elif "akousmata_curation" in raw_payload:
                ov_redacted = True

            if "summary" in raw_payload:
                raw_sum = raw_payload["summary"]
                if raw_sum is None or (isinstance(raw_sum, str) and not raw_sum.strip()):
                    if "summary_set" not in safe_cur:
                        safe_cur["summary_cleared"] = True
                elif _is_safe_public_text(
                    raw_sum,
                    canonical_prompt=canonical_prompt,
                    omitted_ids=omitted_ids,
                    max_length=512,
                ):
                    safe_payload["summary"] = raw_sum
                else:
                    ov_redacted = True
            if "title" in raw_payload:
                raw_title = raw_payload["title"]
                if raw_title is None or (isinstance(raw_title, str) and not raw_title.strip()):
                    if "summary_set" not in safe_cur:
                        safe_cur["summary_cleared"] = True
                elif _is_safe_public_text(
                    raw_title,
                    canonical_prompt=canonical_prompt,
                    omitted_ids=omitted_ids,
                    max_length=512,
                ):
                    safe_payload.setdefault("summary", raw_title)
                else:
                    ov_redacted = True
            if isinstance(raw_payload.get("tags"), list):
                safe_tags = [
                    t
                    for t in raw_payload["tags"]
                    if _is_safe_public_text(
                        t,
                        canonical_prompt=canonical_prompt,
                        omitted_ids=omitted_ids,
                        max_length=256,
                    )
                ]
                if len(safe_tags) != len(raw_payload["tags"]):
                    ov_redacted = True
                if safe_tags:
                    safe_payload["tags"] = safe_tags
            if safe_cur:
                safe_payload["akousmata_curation"] = safe_cur
            if set(raw_payload) - {"summary", "title", "tags", "akousmata_curation"}:
                ov_redacted = True
            if not safe_payload:
                proj_kind = "annotation"
        elif kind == "annotation":
            if isinstance(raw_payload.get("tags"), list):
                safe_tags = [
                    t
                    for t in raw_payload["tags"]
                    if _is_safe_public_text(
                        t,
                        canonical_prompt=canonical_prompt,
                        omitted_ids=omitted_ids,
                        max_length=256,
                    )
                ]
                if len(safe_tags) != len(raw_payload["tags"]):
                    ov_redacted = True
                if safe_tags:
                    safe_payload["tags"] = safe_tags
            curation = raw_payload.get("akousmata_curation")
            if isinstance(curation, dict):
                safe_cur, cur_redacted = _sanitize_akousmata_curation(
                    store,
                    curation,
                    canonical_prompt=canonical_prompt,
                    omitted_ids=omitted_ids,
                )
                if cur_redacted:
                    ov_redacted = True
                if safe_cur:
                    safe_payload["akousmata_curation"] = safe_cur
            elif "akousmata_curation" in raw_payload:
                ov_redacted = True
            if set(raw_payload) - {"tags", "akousmata_curation"}:
                ov_redacted = True
        elif kind == "relation":
            raw_rels = (
                raw_payload["relations"]
                if isinstance(raw_payload.get("relations"), list)
                else (
                    [raw_payload["relation"]]
                    if isinstance(raw_payload.get("relation"), dict)
                    else ([raw_payload] if "type" in raw_payload else [])
                )
            )
            safe_rels = []
            for rel in raw_rels:
                clean_rel, trimmed = _sanitize_public_relation(
                    store,
                    rel,
                    canonical_prompt=canonical_prompt,
                    omitted_ids=omitted_ids,
                )
                if trimmed:
                    ov_redacted = True
                if clean_rel is not None:
                    safe_rels.append(clean_rel)
            if safe_rels:
                safe_payload = {"relations": safe_rels}
            else:
                proj_kind = "annotation"
                ov_redacted = True
        else:
            proj_kind = "annotation"
            ov_redacted = True

        raw_actor = ov.get("actor")
        safe_actor = (
            raw_actor
            if _is_safe_public_text(
                raw_actor,
                canonical_prompt=canonical_prompt,
                omitted_ids=omitted_ids,
                max_length=256,
            )
            else "local-curator"
        )
        if safe_actor != raw_actor:
            ov_redacted = True

        raw_reason = ov.get("reason")
        safe_reason = None
        if isinstance(raw_reason, str) and raw_reason.strip():
            if not ov_redacted and _is_safe_public_text(
                raw_reason,
                canonical_prompt=canonical_prompt,
                omitted_ids=omitted_ids,
                max_length=2048,
            ):
                safe_reason = raw_reason
            else:
                ov_redacted = True

        raw_ov_ts = ov.get("created_at")
        if _is_valid_rfc3339(raw_ov_ts) and _is_safe_public_text(
            raw_ov_ts,
            canonical_prompt=canonical_prompt,
            omitted_ids=omitted_ids,
            max_length=128,
        ):
            safe_ov_ts = raw_ov_ts
        else:
            safe_ov_ts = str(export_record.get("created_at") or "1970-01-01T00:00:00Z")
            ov_redacted = True

        body: dict[str, Any] = {
            "contract": str(ov.get("contract") or OVERLAY_CONTRACT),
            "target_akousma_id": akousma_id,
            "target_record_sha256": target_sha,
            "parent_overlay_ids": resolved_parents,
            "kind": proj_kind,
            "created_at": safe_ov_ts,
            "actor": safe_actor,
            "payload": safe_payload,
        }
        if safe_reason is not None:
            body["reason"] = safe_reason
        # Salt with a one-way digest of the original overlay ID so distinct sibling
        # overlays never collapse onto the same projected overlay_id.
        source_salt = sha256(f"germ-public-overlay-v1:{orig_id}".encode("utf-8")).hexdigest()
        proj_id = auditum.sha256_jcs(
            {"projected_overlay": body, "source_overlay_digest": source_salt}
        )
        parent_bridge[orig_id] = [proj_id]
        projected.append({"overlay_id": proj_id, **body})

        if ov_redacted:
            redacted_overlay_refs.append(
                {
                    "original_overlay_id": orig_id,
                    "original_overlay_sha256": orig_digest,
                    "projected_overlay_id": proj_id,
                    "status": "projected_redacted",
                }
            )

    return projected, redacted_overlay_refs


def _append_germ_derivation_layer(
    work_dir: Path,
    record: dict[str, Any],
    *,
    prompt_sha256: str | None,
    authorized_genesis_ids: list[str],
    canonical_prompt: str | None = None,
    omitted_ids: set[str] | None = None,
    derivation_disclosures: list[dict[str, Any]] | None = None,
) -> tuple[str, dict[str, Any], str]:
    import auditum
    from server.identity import __version__

    container = auditum.load_container(work_dir)
    manifest = container.manifest
    existing_layers = {
        "sha256:" + Path(name).stem: auditum.parse_json_strict(raw)
        for name, raw in container.payloads.items()
        if name.startswith("layers/sha256/") and name.endswith(".json")
    }
    genesis_layer = existing_layers[manifest["genesis_id"]]
    created_at = str(genesis_layer["created_at"])

    cond_ids = {
        lid for lid, layer in existing_layers.items() if layer.get("kind") == "observation"
    }
    conditioning_ext = (record.get("extensions") or {}).get("germ.conditioning")
    if isinstance(conditioning_ext, dict) and isinstance(
        conditioning_ext.get("conditioning_layer_ids"), list
    ):
        for cid in conditioning_ext["conditioning_layer_ids"]:
            ref = _valid_genesis_ref(cid)
            if ref and ref in existing_layers:
                cond_ids.add(ref)

    lineage = record.get("lineage") if isinstance(record.get("lineage"), dict) else {}
    provenance = record.get("provenance") if isinstance(record.get("provenance"), dict) else {}
    germ_lineage = (
        (record.get("extensions") or {}).get("germ.lineage")
        if isinstance((record.get("extensions") or {}).get("germ.lineage"), dict)
        else {}
    )
    raw_operation = str(
        lineage.get("operation") or germ_lineage.get("operation") or "generate"
    ).strip()[:256] or "generate"
    operation = (
        raw_operation
        if _is_safe_public_text(
            raw_operation,
            canonical_prompt=canonical_prompt,
            omitted_ids=omitted_ids,
            max_length=256,
        )
        else "generate"
    )

    raw_model = str(lineage.get("model") or germ_lineage.get("model") or "").strip()
    raw_provider = str(germ_lineage.get("provider") or provenance.get("provider") or "").strip()
    model_name = (
        raw_model
        if _is_safe_public_text(
            raw_model,
            canonical_prompt=canonical_prompt,
            omitted_ids=omitted_ids,
            max_length=256,
        )
        else ""
    )
    provider_name = (
        raw_provider
        if _is_safe_public_text(
            raw_provider,
            canonical_prompt=canonical_prompt,
            omitted_ids=omitted_ids,
            max_length=256,
        )
        else ""
    )
    actor_id = model_name or provider_name or "germ"
    actor: dict[str, Any] = {"type": "model", "id": actor_id[:512]}
    if provider_name and model_name:
        label = f"{provider_name} · {model_name}"
        if _is_safe_public_text(
            label,
            canonical_prompt=canonical_prompt,
            omitted_ids=omitted_ids,
            max_length=256,
        ):
            actor["label"] = label

    derivation_layer: dict[str, Any] = {
        "kind": "derivation",
        "operation": operation,
        "reversibility": "irreversible",
        "new_subject": True,
        "actor": actor,
        "software": {"name": "germ", "version": __version__},
    }
    media_ids = [
        m["id"]
        for m in (manifest.get("media") or [])
        if isinstance(m, dict) and isinstance(m.get("id"), str)
    ]
    if "m0" in media_ids:
        derivation_layer["output_media_refs"] = ["m0"]
    params = _safe_derivation_parameters(
        record, canonical_prompt=canonical_prompt, omitted_ids=omitted_ids
    )
    if params:
        derivation_layer["parameters"] = params
    if authorized_genesis_ids:
        derivation_layer["source_genesis_ids"] = sorted(set(authorized_genesis_ids))
    if cond_ids:
        derivation_layer["conditioning_layer_ids"] = sorted(cond_ids)
    if prompt_sha256:
        derivation_layer["prompt_sha256"] = prompt_sha256

    layer_id, updated_manifest = auditum.append_layer(
        work_dir,
        derivation_layer,
        parent_ids=sorted(manifest["head_ids"]),
        created_at=created_at,
        disclosures=derivation_disclosures or None,
        include_markdown=True,
    )
    return layer_id, updated_manifest, created_at


def export_generation_auditum(
    akousma_id: str,
    output_path: str | Path | None = None,
    *,
    include_audio: bool = False,
    target_projection: str = "redacted",
    owner_authorized: bool = False,
    policies: list[Any] | None = None,
    allow_unverified_external_policy: bool = False,
    store=None,
) -> Path | bytes:
    """Export an owner-approved GERM generation. Raw snapshots stay owner-local."""
    import auditum
    from akousma import fold_overlays
    from akousma.auditum_bridge import (
        AUDITUM_AKOUSMA_PROFILE_ID,
        akousma_to_auditum,
        read_archive_bytes,
    )
    from akousma.retained_policy import retained_covenant
    from server.memory_policy import admitted_record, check_retained_policy

    if owner_authorized is not True:
        raise PermissionError("Explicit owner authorization required")
    if target_projection not in ("full", "redacted", "absent"):
        raise PermissionError("External media require a separate release")
    if include_audio and target_projection != "full":
        raise PermissionError("External media require a separate release")
    owns_store = store is None
    store = store or open_store()
    try:
        record = store.get(akousma_id)
        if record is None:
            raise KeyError(akousma_id)
        provenance = record.get("provenance") or {}
        if (
            record.get("akousma_id") != akousma_id
            or provenance.get("originating_app") != "germ"
            or provenance.get("origin") != "generated"
            or provenance.get("source_type") not in {"designed", "generated"}
            or provenance.get("consent_status") not in _EXPORTABLE_CONSENT
            or record.get("record_kind") == "representation_record"
        ):
            raise PermissionError("Generation is not authorized for export")
        admitted_record(store, record)
        overlays = store.list_overlays(akousma_id)
        effective = fold_overlays(record, overlays)
        check_retained_policy(effective)
        _check_derivative(store, record, effective)

        (
            granted_parent_ids,
            omitted_parent_ids,
            authorized_genesis_ids,
            omitted_genesis_ids,
            omitted_linked_ids,
        ) = _resolve_export_conditioning_sources(
            store, record, target_projection=target_projection
        )

        canonical_prompt = _canonical_prompt(record)
        prompt_sha256 = (
            sha256(canonical_prompt.encode("utf-8")).hexdigest() if canonical_prompt else None
        )

        raw_cov = record.get("covenant") if isinstance(record.get("covenant"), dict) else None
        merged_cov = retained_covenant(record)
        gov_authority = str(
            (raw_cov.get("id") if raw_cov and raw_cov.get("id") else None)
            or (merged_cov.get("id") if merged_cov and merged_cov.get("id") else None)
            or provenance.get("originating_app")
            or "germ"
        )[:512]

        with tempfile.TemporaryDirectory(prefix="germ-auditum-export-") as tmp_str:
            work_dir = Path(tmp_str) / "work.auditum.d"
            derivation_disclosures: list[dict[str, Any]] = []

            if target_projection == "full":
                akousma_to_auditum(
                    record,
                    store=store,
                    overlays=overlays,
                    output_path=work_dir,
                    include_audio=include_audio,
                    target_projection="full",
                    local_only=True,
                    policies=policies,
                )
                _, _, created_at = _append_germ_derivation_layer(
                    work_dir,
                    record,
                    prompt_sha256=prompt_sha256,
                    authorized_genesis_ids=authorized_genesis_ids,
                    canonical_prompt=canonical_prompt,
                )
                final_dir = work_dir
            else:
                from akousma.auditum_bridge import _is_private_namespace

                if overlays and hasattr(store, "overlay_target_history"):
                    targets = {ov["target_record_sha256"] for ov in overlays}
                    history = store.overlay_target_history(record, targets)
                    store.overlay_target_bindings(record, overlays, history)
                omitted_relation_tokens = _collect_ungranted_relation_targets(
                    store, record, overlays
                )
                export_record, prompt_redacted, sources_redacted, omitted_tokens = (
                    _redact_record_for_public_export(
                        store,
                        record,
                        canonical_prompt=canonical_prompt,
                        granted_parent_ids=granted_parent_ids,
                        omitted_parent_ids=omitted_parent_ids,
                        authorized_genesis_ids=authorized_genesis_ids,
                        omitted_genesis_ids=omitted_genesis_ids,
                        omitted_linked_ids=omitted_linked_ids,
                        omitted_relation_tokens=omitted_relation_tokens,
                    )
                )
                _validate_public_governance_attribution(
                    gov_authority,
                    raw_cov,
                    merged_cov,
                    canonical_prompt=canonical_prompt,
                    omitted_ids=omitted_tokens,
                )
                private_namespaces = {
                    ns
                    for ns, entry in (record.get("listening") or {}).items()
                    if isinstance(ns, str) and _is_private_namespace(ns, entry)
                }
                projected_overlays, redacted_overlay_refs = _project_overlays_for_public_export(
                    store,
                    overlays,
                    export_record=export_record,
                    canonical_prompt=canonical_prompt,
                    omitted_ids=omitted_tokens,
                    private_namespaces=private_namespaces,
                )
                akousma_to_auditum(
                    export_record,
                    store=None,
                    overlays=projected_overlays,
                    output_path=work_dir,
                    include_audio=False,
                    target_projection="full",
                    local_only=True,
                    policies=policies,
                )
                work_container = auditum.load_container(work_dir)
                work_genesis_id = work_container.manifest["genesis_id"]
                if hasattr(store, "forgotten") and _call_ledger(store.forgotten, work_genesis_id):
                    raise ValueError("Cannot export a forgotten Auditum encounter")
                genesis_layer = auditum.parse_json_strict(
                    work_container.payloads[
                        f"layers/sha256/{work_genesis_id.removeprefix('sha256:')}.json"
                    ]
                )
                created_at = str(genesis_layer["created_at"])
                if prompt_redacted and prompt_sha256:
                    derivation_disclosures.append(
                        {
                            "schema": "auditum.disclosure/1",
                            "audience": "owner_local",
                            "category": "private_note",
                            "created_at": created_at,
                            "payload": {"prompt_sha256": prompt_sha256, "redacted": True},
                            "redaction_hint": {
                                "absence_kind": "refused",
                                "subject": "derivation.prompt",
                                "attributed_to": gov_authority,
                            },
                        }
                    )
                if sources_redacted:
                    derivation_disclosures.append(
                        {
                            "schema": "auditum.disclosure/1",
                            "audience": "owner_local",
                            "category": "private_note",
                            "created_at": created_at,
                            "payload": {
                                "redacted_source_count": len(
                                    omitted_parent_ids
                                    | omitted_genesis_ids
                                    | omitted_linked_ids
                                    | omitted_relation_tokens
                                )
                            },
                            "redaction_hint": {
                                "absence_kind": "refused",
                                "subject": "derivation.ungranted_sources",
                                "attributed_to": gov_authority,
                            },
                        }
                    )
                if redacted_overlay_refs:
                    derivation_disclosures.append(
                        {
                            "schema": "auditum.disclosure/1",
                            "audience": "owner_local",
                            "category": "private_note",
                            "created_at": created_at,
                            "payload": {
                                "redacted_overlay_count": len(redacted_overlay_refs),
                                "redacted_overlays": redacted_overlay_refs,
                            },
                            "redaction_hint": {
                                "absence_kind": "refused",
                                "subject": "derivation.redacted_overlays",
                                "attributed_to": gov_authority,
                            },
                        }
                    )
                _append_germ_derivation_layer(
                    work_dir,
                    export_record,
                    prompt_sha256=prompt_sha256,
                    authorized_genesis_ids=authorized_genesis_ids,
                    canonical_prompt=canonical_prompt,
                    omitted_ids=omitted_tokens,
                    derivation_disclosures=derivation_disclosures,
                )
                context = {
                    "destination_audience": "public",
                    "evaluation_time": datetime.now(timezone.utc)
                    .isoformat()
                    .replace("+00:00", "Z"),
                    "public_fields_reviewed": True,
                    "reviewed_profiles": [AUDITUM_AKOUSMA_PROFILE_ID],
                    "approved_receipts": [],
                    "approved_external": [],
                }
                if policies is not None:
                    context["policies"] = list(policies)
                if allow_unverified_external_policy:
                    context["allow_unverified_external_policy"] = True
                projected_dir = Path(tmp_str) / "projected.auditum.d"
                auditum.project(
                    work_dir,
                    projected_dir,
                    target_projection=target_projection,
                    authority=gov_authority,
                    strip_audiences=["owner_local"],
                    policies=policies,
                    context=context,
                    created_at=created_at,
                    include_markdown=True,
                )
                auditum.authorize_export(
                    projected_dir,
                    context,
                    policies=policies,
                    allow_unverified_external_policy=allow_unverified_external_policy,
                )
                final_dir = projected_dir

            auditum.verify(
                final_dir,
                verify_signatures=False,
                policies=policies,
            ).raise_if_invalid()

            if output_path is None:
                packed_tmp = Path(tmp_str) / "out.auditum"
                auditum.pack(final_dir, packed_tmp, overwrite=True, verify_signatures=False)
                return read_archive_bytes(packed_tmp)[0]

            dst = Path(output_path)
            if dst.suffix == ".auditum":
                return auditum.pack(final_dir, dst, overwrite=False, verify_signatures=False)

            if dst.exists():
                raise FileExistsError(f"Destination bundle already exists: {dst}")
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(final_dir, dst, symlinks=False)
            return dst
    finally:
        if owns_store:
            store.close()


def _envelope_listening(listening: dict[str, Any]) -> dict[str, Any]:
    """Envelope listening output without rewriting foreign producer blocks.

    germ-authored entries receive the germ contract and raw AKOÚŌ output receives
    the installed v0.7 contract pin. Existing envelopes and other producers'
    entries pass through unchanged, preserving the additive ownership rule.
    """
    from server.storage import utc_now_iso

    wrapped: dict[str, Any] = {}
    for namespace, value in (listening or {}).items():
        if _is_listening_envelope(value):
            wrapped[namespace] = value
            continue

        if namespace.startswith("germ."):
            contract = GERM_CONTRACT
        elif namespace.startswith("akouo."):
            contract = AKOUO_CONTRACT
        else:
            wrapped[namespace] = value
            continue

        entry: dict[str, Any] = {"created_at": utc_now_iso(), "payload": value}
        entry["contract"] = contract
        if isinstance(value, dict):
            for key in ("summary", "caption", "brief", "main_reading", "notes", "description"):
                text = value.get(key)
                if isinstance(text, str) and text.strip():
                    entry["summary"] = text.strip()
                    break
        wrapped[namespace] = entry
    return wrapped


def organism_lineage_extension(metadata: dict[str, Any]) -> dict[str, Any]:
    """The Stable Audio cultivation lineage, recorded ONCE per akousma.

    germ's organism metadata carries the SA-side lineage (organism parents by
    ``sound_id``, operation, generation context, latents); the akousma carries
    only the id-level genealogy in ``lineage.parent_akousma_ids``. This
    extension holds the SA detail so neither system duplicates the other:
    organism ids stay canonical inside germ, akousma ids stay canonical in
    the store, and the earworm event chain is reachable via ``session_id``
    (``sess_<sound_id>``, the same id ``metadata_to_earworm_session`` emits).
    """
    lineage = metadata.get("lineage") if isinstance(metadata.get("lineage"), dict) else {}
    parents = lineage.get("parents") or metadata.get("parents") or []
    extension: dict[str, Any] = {
        "organism_id": str(metadata.get("sound_id") or metadata.get("id") or ""),
        "operation": str(
            lineage.get("operation")
            or metadata.get("operation")
            or metadata.get("mode")
            or "generate"
        ),
        "organism_parents": [str(p) for p in parents if p],
        "generation_index": len(parents) + 1 if isinstance(parents, list) else 1,
    }
    for key in ("model", "provider", "seed", "germinator_mode"):
        if metadata.get(key) not in (None, ""):
            extension[key] = metadata[key]
    if isinstance(metadata.get("operation_params"), dict) and metadata["operation_params"]:
        extension["operation_params"] = metadata["operation_params"]
    if metadata.get("latents") not in (None, "", {}, []):
        extension["has_latents"] = True
    return extension


def _maybe_link_recurrence(store, record: dict[str, Any]) -> None:
    """Same audio content already in the store → ``same_source_as`` kinship to
    the most recent holder (spec v1.1 relations)."""
    akousma = _akousma()
    audio = record.get("audio") if isinstance(record.get("audio"), dict) else {}
    content_hash = str(audio.get("content_hash") or "")
    if not content_hash:
        return
    matches = [
        candidate
        for candidate in store.find_by_hash(content_hash)
        if isinstance(candidate, dict) and candidate.get("akousma_id") != record.get("akousma_id")
    ]
    if not matches:
        return
    relations = record.setdefault("lineage", {}).setdefault("relations", [])
    newest = matches[0]
    if not any(
        relation.get("type") == "same_source_as"
        and relation.get("target_akousma_id") == newest["akousma_id"]
        for relation in relations
    ):
        relations.append(
            akousma.relation(
                "same_source_as",
                newest["akousma_id"],
                note="Same audio content hash already in the akousmata.",
            )
        )


_COVENANT_FIELDS = {
    "id",
    "name",
    "version",
    "contract",
    "sha256",
    "extends",
    "rules_applied",
    "withheld",
    "commitments",
    "note",
}


def _normalize_covenant(value: dict[str, Any] | None) -> dict[str, Any] | None:
    """Validate known v1.3 fields while preserving future covenant vocabulary."""
    if not value:
        return None
    covenant_id = value.get("id")
    if not isinstance(covenant_id, str) or not covenant_id.strip():
        raise ValueError("covenant.id must be a non-empty string")

    akousma = _akousma()
    normalized = akousma.covenant(
        covenant_id.strip(),
        name=value.get("name"),
        version=value.get("version"),
        contract=value.get("contract") or AKOUO_CONTRACT,
        sha256_hex=value.get("sha256"),
        extends=value.get("extends"),
        rules_applied=value.get("rules_applied"),
        withheld=value.get("withheld"),
        commitments=value.get("commitments"),
        note=value.get("note"),
    )
    extras = {key: item for key, item in value.items() if key not in _COVENANT_FIELDS}
    return {**extras, **normalized}


def record_generation(
    *,
    audio_path: str | Path,
    prompt: str = "",
    model: str = "",
    operation: str = "generate",
    params: dict[str, Any] | None = None,
    parent_akousma_ids: list[str] | None = None,
    source_genesis_ids: list[str] | None = None,
    relations: list[dict[str, Any]] | None = None,
    listening: dict[str, Any] | None = None,
    tags: list[str] | None = None,
    extensions: dict[str, Any] | None = None,
    summary: str | None = None,
    session_id: str | None = None,
    germ_lineage: dict[str, Any] | None = None,
    designed: bool = False,
    retain_audio: bool = False,
    covenant: dict[str, Any] | None = None,
    consent_status: str | None = None,
    allow_foreign_parents: bool = False,
    store=None,
) -> dict[str, Any]:
    """Write a germ generation into the shared store as a new akousma
    (Akousma spec 1.6).

    Explicit retention uses a portable store object. Otherwise audio stays in place.
    ``lineage.parent_akousma_ids`` points at locally existing source
    akousmata; when ``source_genesis_ids`` or ``allow_foreign_parents`` is set,
    foreign parent ids are preserved under
    ``extensions["germ.conditioning"]["foreign_parent_akousma_ids"]`` alongside
    portable ``source_genesis_ids``. ``consent_status`` is an explicit opt-in
    validated against the Akousma enum; omitting it preserves the default.
    """
    akousma = _akousma()
    if consent_status is not None:
        if not isinstance(consent_status, str) or consent_status not in _ALLOWED_CONSENT_STATUSES:
            raise ValueError(
                f"invalid consent_status {consent_status!r}; expected one of "
                + ", ".join(sorted(_ALLOWED_CONSENT_STATUSES))
            )
    path = Path(audio_path).expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError(f"audio_path must point to a file: {audio_path}")
    digest = sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)

    all_extensions = dict(extensions or {})
    if germ_lineage:
        all_extensions.setdefault("germ.lineage", dict(germ_lineage))

    normalized_genesis_ids: list[str] = []
    if source_genesis_ids is not None:
        if not isinstance(source_genesis_ids, list):
            raise ValueError("source_genesis_ids must be a list of sha256:<64-hex> references")
        for item in source_genesis_ids:
            ref = _valid_genesis_ref(item)
            if not ref:
                raise ValueError(f"invalid source_genesis_id: {item!r}")
            normalized_genesis_ids.append(ref)
        if normalized_genesis_ids:
            existing_cond = all_extensions.get("germ.conditioning")
            merged_cond = dict(existing_cond) if isinstance(existing_cond, dict) else {}
            prev_refs = _extract_source_genesis_refs(merged_cond)
            merged_cond["source_genesis_ids"] = sorted(set(prev_refs + normalized_genesis_ids))
            all_extensions["germ.conditioning"] = merged_cond

    record_summary = (summary or "").strip() or (prompt or "").strip()
    if record_summary:
        record_summary = f"germ {operation}: {record_summary}"[:200]
    normalized_covenant = _normalize_covenant(covenant)

    owns_store = store is None
    store = store or open_store()
    try:
        local_parents: list[str] = []
        foreign_parents: list[str] = []
        seen_parents: set[str] = set()
        for parent_id in parent_akousma_ids or []:
            if not isinstance(parent_id, str) or not parent_id or parent_id in seen_parents:
                continue
            seen_parents.add(parent_id)
            if store.get(parent_id) is not None:
                local_parents.append(parent_id)
            else:
                foreign_parents.append(parent_id)
        if foreign_parents and not (normalized_genesis_ids or allow_foreign_parents):
            raise ValueError(
                "unknown parent akousma id(s): " + ", ".join(sorted(foreign_parents))
            )
        if foreign_parents:
            existing_cond = all_extensions.get("germ.conditioning")
            merged_cond = dict(existing_cond) if isinstance(existing_cond, dict) else {}
            prev_foreign = (
                merged_cond.get("foreign_parent_akousma_ids")
                if isinstance(merged_cond.get("foreign_parent_akousma_ids"), list)
                else []
            )
            merged_cond["foreign_parent_akousma_ids"] = sorted(
                set(str(p) for p in prev_foreign if isinstance(p, str)) | set(foreign_parents)
            )
            all_extensions["germ.conditioning"] = merged_cond
        if normalized_genesis_ids and hasattr(store, "forgotten"):
            forgotten_refs = [gid for gid in normalized_genesis_ids if store.forgotten(gid)]
            if forgotten_refs:
                raise ValueError(
                    "forgotten source Auditum id(s): " + ", ".join(sorted(set(forgotten_refs)))
                )
        record = akousma.new_akousma(
            audio={
                "asset_id": path.stem,
                "type": "generation",
                "uri": store.put_audio(path.read_bytes(), ext=path.suffix[1:].lower()) if retain_audio else path.as_uri(),
                "content_hash": f"sha256:{digest.hexdigest()}",
            },
            originating_app="germ",
            source_type="designed" if designed else "generated",
            origin="generated",
            listening=_envelope_listening(listening or {}),
            parent_akousma_ids=local_parents,
            operation=operation,
            prompt=prompt or None,
            model=model or None,
            params=params,
            relations=relations or None,
            tags=tags,
            extensions=all_extensions,
            session_id=session_id,
            summary=record_summary or None,
            covenant=normalized_covenant,
        )
        if consent_status is not None:
            record.setdefault("provenance", {})["consent_status"] = consent_status
        _maybe_link_recurrence(store, record)
        store.put(record)
        return record
    finally:
        if owns_store:
            store.close()
