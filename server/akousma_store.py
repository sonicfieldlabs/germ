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
import tempfile
from typing import Any
from urllib.parse import urlsplit
from urllib.request import url2pathname


class AkousmaUnavailable(RuntimeError):
    """The akousma reference package is not installed."""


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


def _prompt_snapshot(source, verify_signatures):
    """Verify one bounded snapshot. Never open disclosures to derive a prompt."""
    import auditum
    from akousma.auditum_bridge import read_archive_bytes

    limits = auditum.ContainerLimits(
        max_media_bytes=MAX_PROMPT_ARCHIVE_BYTES, max_metadata_bytes=MAX_PROMPT_ARCHIVE_BYTES
    )
    path = None if isinstance(source, bytes) else Path(source)
    digest = None
    if path is not None and path.is_symlink():
        raise ValueError("Auditum input must not be a symlink")
    if path is not None and path.is_dir():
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
        if path is not None and not path.is_file():
            raise ValueError("Expected a regular Auditum archive")
        size = path.stat().st_size if path is not None else len(source)
        if size > MAX_PROMPT_ARCHIVE_BYTES:
            raise ValueError("Auditum input exceeds the prompt archive budget")
        raw, digest = read_archive_bytes(source)
        if len(raw) > MAX_PROMPT_ARCHIVE_BYTES:
            raise ValueError("Auditum input exceeds the prompt archive budget")
        with tempfile.TemporaryDirectory(prefix="germ-auditum-read-") as tmp_dir:
            snapshot = Path(tmp_dir) / "input.auditum"
            snapshot.write_bytes(raw)
            container = auditum.load_container(snapshot, limits=limits)
    if sum(size for size, _ in container.entry_digests.values()) > MAX_PROMPT_ARCHIVE_BYTES:
        raise ValueError("Auditum contents exceed the prompt archive budget")
    report = auditum.verify_container(container, limits=limits, verify_signatures=verify_signatures)
    report.raise_if_invalid()
    if report.pruning != "intact":
        raise ValueError("Incomplete policy history cannot authorize a prompt")
    layers = {
        "sha256:" + Path(name).stem: auditum.parse_json_strict(raw)
        for name, raw in container.payloads.items()
        if name.startswith("layers/sha256/") and name.endswith(".json")
    }
    return container.manifest, layers, digest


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
        if private_observation(raw):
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


def derive_prompt_contract_from_auditum(
    source: str | Path | bytes,
    *,
    verify_signatures: bool = False,
) -> dict[str, Any]:
    """Read public observations as attributed, untrusted data with no retention authority."""
    import auditum

    try:
        manifest, layers, digest = _prompt_snapshot(source, verify_signatures)
        contract = _prompt_from_layers(manifest, layers)
    except (auditum.AuditumError, KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise ValueError("Invalid Auditum prompt evidence") from exc
    contract["source"]["archive_sha256"] = digest
    contract["trusted"] = False
    contract["remember_to_akousmata"] = False
    contract["generation_context"]["trust_boundary"] = "untrusted_observations"
    for item in contract["evidence"]:
        item["trusted"] = False
    return contract


def _prompt_from_layers(manifest, by_id):
    from akousma.auditum_bridge import AUDITUM_AKOUSMA_PROFILE_ID as profile_id

    genesis = by_id[manifest["genesis_id"]]
    layers = sorted(by_id.values(), key=lambda layer: layer["created_at"])
    for layer in layers:
        if layer["kind"] == "governance" and (
            layer.get("subtype") == "policy_ref"
            and (layer.get("rules_applied") or layer.get("withheld"))
            or layer.get("subtype") == "refusal"
            and not layer.get("absence_kind") == "unavailable"
        ):
            raise ValueError("Restricted evidence requires an owner decision")
    if profile_id in manifest["profiles"] or profile_id in genesis.get("ext", {}):
        profile = genesis["ext"][profile_id]
        contract = derive_prompt_contract(_public_prompt_record(profile, layers, profile_id))
        contract["source"].update(
            {
                "auditum_genesis_id": manifest["genesis_id"],
                "auditum_head_ids": manifest["head_ids"],
                "auditum_profiles": manifest["profiles"],
                "auditum_projection": manifest["projection"],
            }
        )
        return contract

    # Plain external Tier 0 Core .auditum (no SFL akousma profile)
    observation_evidence: list[dict[str, Any]] = []
    annotation_evidence: list[dict[str, Any]] = []
    encounter_evidence: list[dict[str, Any]] = []
    safe_covenant: dict[str, Any] = {}
    tags: list[str] = []

    for layer in layers:
        kind = layer.get("kind")
        if kind == "observation":
            listener = layer.get("listener") if isinstance(layer.get("listener"), dict) else {}
            ns = f"auditum.observation.{listener.get('id') or listener.get('type') or 'listener'}"
            obs_summary = layer.get("summary")
            if isinstance(obs_summary, str) and obs_summary.strip():
                observation_evidence.append({"namespace": ns, "text": obs_summary.strip()})
            for tier in layer.get("tiers") or []:
                if not isinstance(tier, dict):
                    continue
                tname = str(tier.get("name") or "events")
                labels = [
                    str(ev.get("label")).strip()
                    for ev in (tier.get("events") or [])
                    if isinstance(ev, dict)
                    and ev.get("value_status") != "withheld"
                    and isinstance(ev.get("label"), str)
                    and ev["label"].strip()
                ]
                if labels:
                    observation_evidence.append(
                        {"namespace": f"{ns}.{tname}", "text": f"{tname}: " + ", ".join(labels[:8])}
                    )
        elif kind == "annotation":
            title = layer.get("title")
            if isinstance(title, str) and title.strip():
                annotation_evidence.append(
                    {"namespace": "auditum.annotation.title", "text": title.strip()}
                )
            for tag in layer.get("tags") or []:
                if len(tags) >= 8:
                    break
                if isinstance(tag, str) and tag.strip() and tag.strip() not in tags:
                    tags.append(tag.strip())
        elif kind == "encounter":
            subject = layer.get("subject")
            if isinstance(subject, str) and subject.strip():
                encounter_evidence.append(
                    {"namespace": "auditum.encounter.subject", "text": subject.strip()}
                )
            env = layer.get("environment") if isinstance(layer.get("environment"), dict) else {}
            setting = env.get("setting")
            if isinstance(setting, str) and setting.strip():
                encounter_evidence.append(
                    {"namespace": "auditum.encounter.environment", "text": setting.strip()}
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
            elif subtype == "refusal" and not safe_covenant:
                safe_covenant = {
                    "id": str(layer.get("attributed_to") or layer.get("authority") or "refusal"),
                    "withheld": [
                        {
                            "rule": "refusal",
                            "subject": str(layer.get("absence_kind") or "refused"),
                            "count": 1,
                        }
                    ],
                }

    evidence = observation_evidence + annotation_evidence + encounter_evidence
    if not evidence and tags:
        evidence.append({"namespace": "auditum.tags", "text": ", ".join(tags)})

    seen: set[str] = set()
    unique_evidence: list[dict[str, Any]] = []
    for item in evidence:
        normalized = " ".join(str(item["text"]).split())
        key = normalized.casefold()
        if not normalized or key in seen:
            continue
        seen.add(key)
        unique_evidence.append({**item, "text": normalized})
    prompt = ". ".join(item["text"] for item in unique_evidence[:3])[:10_000]

    media_statuses = [
        str(m.get("status"))
        for m in (manifest.get("media") or [])
        if isinstance(m, dict) and m.get("status")
    ]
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
        "evidence": unique_evidence[:8],
        "generation_context": {
            "bridge": "auditum-germ-cultivates",
            "source_format": manifest.get("format", "auditum/1"),
            "listening_namespaces": [item["namespace"] for item in unique_evidence[:8]],
            "media_statuses": media_statuses,
            "has_absences": any(
                v in {"absent", "withheld", "ephemeral_local"} for v in media_statuses
            ),
        },
        "parent_akousma_ids": [],
        "remember_to_akousmata": False,
        "covenant": safe_covenant,
    }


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
    except (ImportError, ValueError, KeyError) as exc:
        raise PermissionError("Current derivative grant required") from exc


_SHA256_REF_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_EXPORTABLE_CONSENT = frozenset({"owned", "licensed", "public_domain"})
_SENSITIVE_PARAM_MARKERS = (
    "prompt",
    "private",
    "secret",
    "token",
    "password",
    "transcript",
    "path",
    "uri",
    "url",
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


def _safe_scalar_param(key: str, value: Any) -> bool:
    from auditum.manifest import unsafe_text

    low = str(key).casefold()
    if any(marker in low for marker in _SENSITIVE_PARAM_MARKERS):
        return False
    if isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return math.isfinite(value)
    if isinstance(value, str):
        return 0 < len(value) <= 256 and not unsafe_text(value)
    return False


def _safe_derivation_parameters(record: dict[str, Any]) -> dict[str, Any]:
    params: dict[str, Any] = {}
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    germ_lineage = (
        extensions.get("germ.lineage") if isinstance(extensions.get("germ.lineage"), dict) else {}
    )
    lineage = record.get("lineage") if isinstance(record.get("lineage"), dict) else {}
    for key in ("model", "provider", "seed", "generation_index", "germinator_mode", "has_latents"):
        val = germ_lineage.get(key)
        if val is not None and _safe_scalar_param(key, val):
            params[key] = val
    if "model" not in params and _safe_scalar_param("model", lineage.get("model")):
        params["model"] = lineage["model"]
    for block in (germ_lineage.get("operation_params"), lineage.get("params")):
        if not isinstance(block, dict):
            continue
        for key, val in sorted(block.items()):
            if key not in params and _safe_scalar_param(key, val):
                params[key] = val
    return params


def _archive_has_restricted_governance(store, genesis_id: str) -> bool:
    import auditum

    if not hasattr(store, "read_auditum_bytes"):
        return False
    raw = store.read_auditum_bytes(genesis_id)
    if raw is None:
        return True
    try:
        _, layers, _ = _prompt_snapshot(raw, verify_signatures=False)
    except (auditum.AuditumError, ValueError, KeyError, TypeError):
        return True
    for layer in layers.values():
        if layer.get("kind") == "governance" and (
            layer.get("subtype") == "policy_ref"
            and (layer.get("rules_applied") or layer.get("withheld"))
            or layer.get("subtype") == "refusal"
            and layer.get("absence_kind") != "unavailable"
        ):
            return True
    return False


def _resolve_export_conditioning_sources(
    store,
    record: dict[str, Any],
    *,
    target_projection: str,
) -> tuple[set[str], set[str], list[str], set[str]]:
    from server.memory_policy import admitted_record, check_retained_policy

    is_public = target_projection != "full"
    granted_parent_ids: set[str] = set()
    omitted_parent_ids: set[str] = set()
    authorized_genesis_ids: set[str] = set()
    omitted_genesis_ids: set[str] = set()

    parent_ids = list((record.get("lineage") or {}).get("parent_akousma_ids") or [])
    for parent_id in parent_ids:
        parent = store.get(parent_id)
        if parent is None:
            raise PermissionError("Missing source authorization")
        admitted_record(store, parent)
        parent_effective = store.effective_record(parent_id)
        check_retained_policy(parent_effective)
        _check_derivative(store, parent, parent_effective)

        parent_consent = (parent_effective.get("provenance") or {}).get("consent_status")
        parent_granted = (not is_public) or (parent_consent in _EXPORTABLE_CONSENT)
        if parent_granted:
            granted_parent_ids.add(parent_id)
        else:
            omitted_parent_ids.add(parent_id)

        if hasattr(store, "list_auditums"):
            for item in store.list_auditums(akousma_id=parent_id):
                gid = _valid_genesis_ref(item.get("genesis_id"))
                if not gid:
                    continue
                if hasattr(store, "forgotten") and store.forgotten(gid):
                    raise PermissionError("Conditioning source was forgotten")
                if item.get("pruning") != "intact":
                    continue
                if parent_granted:
                    if not is_public or not _archive_has_restricted_governance(store, gid):
                        authorized_genesis_ids.add(gid)
                else:
                    omitted_genesis_ids.add(gid)

    for gid in _declared_source_genesis_ids(record):
        if gid in authorized_genesis_ids or gid in omitted_genesis_ids:
            continue
        if hasattr(store, "forgotten") and store.forgotten(gid):
            raise PermissionError("Conditioning source was forgotten")
        summary = store.get_auditum(gid) if hasattr(store, "get_auditum") else None
        if summary is None:
            if is_public:
                omitted_genesis_ids.add(gid)
            else:
                authorized_genesis_ids.add(gid)
            continue
        if summary.get("pruning") != "intact":
            raise PermissionError("Incomplete conditioning source policy history")
        if _archive_has_restricted_governance(store, gid):
            raise PermissionError("Conditioning source carries restricted governance")

        linked_ids: set[str] = set()
        if isinstance(summary.get("akousma_id"), str) and summary["akousma_id"]:
            linked_ids.add(summary["akousma_id"])
        for lid in summary.get("logical_ids") or []:
            if isinstance(lid, str) and lid.startswith("urn:sfl:akousma:"):
                linked_ids.add(lid.removeprefix("urn:sfl:akousma:"))

        if linked_ids:
            all_granted = True
            for lid in sorted(linked_ids):
                if hasattr(store, "forgotten") and store.forgotten(lid):
                    raise PermissionError("Conditioning source was forgotten")
                linked = store.get(lid)
                if linked is None:
                    if is_public:
                        all_granted = False
                    continue
                admitted_record(store, linked)
                linked_effective = store.effective_record(lid)
                check_retained_policy(linked_effective)
                _check_derivative(store, linked, linked_effective)
                linked_consent = (linked_effective.get("provenance") or {}).get("consent_status")
                if is_public and linked_consent not in _EXPORTABLE_CONSENT:
                    all_granted = False
            if all_granted:
                authorized_genesis_ids.add(gid)
            else:
                omitted_genesis_ids.add(gid)
        else:
            if (
                is_public
                and summary.get("projection") == "full"
                and int(summary.get("disclosures_count") or 0) > 0
            ):
                omitted_genesis_ids.add(gid)
            else:
                authorized_genesis_ids.add(gid)

    return (
        granted_parent_ids,
        omitted_parent_ids,
        sorted(authorized_genesis_ids),
        omitted_genesis_ids,
    )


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


def _scrub_public_value(
    value: Any,
    *,
    canonical_prompt: str | None,
    omitted_ids: set[str],
) -> Any:
    if isinstance(value, str):
        return (
            None
            if _contains_forbidden(
                value, canonical_prompt=canonical_prompt, omitted_ids=omitted_ids
            )
            else value
        )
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
            low = str(key).casefold()
            if any(marker in low for marker in ("prompt", "private", "secret", "transcript")):
                continue
            cleaned = _scrub_public_value(
                item, canonical_prompt=canonical_prompt, omitted_ids=omitted_ids
            )
            if cleaned is not None:
                out_dict[key] = cleaned
        return out_dict
    return value


def _redact_record_for_public_export(
    record: dict[str, Any],
    *,
    canonical_prompt: str | None,
    granted_parent_ids: set[str],
    omitted_parent_ids: set[str],
    authorized_genesis_ids: list[str],
    omitted_genesis_ids: set[str],
) -> tuple[dict[str, Any], bool, bool]:
    redacted = deepcopy(record)
    prompt_redacted = False
    sources_redacted = bool(omitted_parent_ids or omitted_genesis_ids)

    omitted_tokens: set[str] = set(omitted_parent_ids)
    for gid in omitted_genesis_ids:
        omitted_tokens.add(gid)
        omitted_tokens.add(gid.removeprefix("sha256:"))

    lineage = redacted.get("lineage") if isinstance(redacted.get("lineage"), dict) else {}
    extensions = redacted.get("extensions") if isinstance(redacted.get("extensions"), dict) else {}
    germ_lineage = (
        extensions.get("germ.lineage") if isinstance(extensions.get("germ.lineage"), dict) else {}
    )
    operation = str(
        lineage.get("operation") or germ_lineage.get("operation") or "generate"
    ).strip() or "generate"
    safe_summary = f"germ {operation} ({record['akousma_id']})"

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
            if not isinstance(rel, dict):
                continue
            target_id = rel.get("target_akousma_id")
            target_gid = rel.get("target_genesis_id")
            if target_id in omitted_parent_ids or target_gid in omitted_genesis_ids:
                sources_redacted = True
                continue
            note = rel.get("note")
            if isinstance(note, str) and _contains_forbidden(
                note, canonical_prompt=canonical_prompt, omitted_ids=omitted_tokens
            ):
                rel = {k: v for k, v in rel.items() if k != "note"}
            kept_rels.append(rel)
        if kept_rels:
            lineage["relations"] = kept_rels
        else:
            lineage.pop("relations", None)
    if isinstance(lineage.get("params"), dict):
        safe_params = {
            k: v
            for k, v in lineage["params"].items()
            if _safe_scalar_param(k, v)
            and not (
                isinstance(v, str)
                and _contains_forbidden(
                    v, canonical_prompt=canonical_prompt, omitted_ids=omitted_tokens
                )
            )
        }
        if safe_params:
            lineage["params"] = safe_params
        else:
            lineage.pop("params", None)

    for text_field in ("summary", "subject"):
        val = redacted.get(text_field)
        if not isinstance(val, str):
            continue
        auto_prefix = (
            f"germ {operation}: {canonical_prompt.strip()}"[:200] if canonical_prompt else None
        )
        if (auto_prefix and val == auto_prefix) or _contains_forbidden(
            val, canonical_prompt=canonical_prompt, omitted_ids=omitted_tokens
        ):
            redacted[text_field] = safe_summary
            if canonical_prompt:
                prompt_redacted = True

    listening = redacted.get("listening")
    if isinstance(listening, dict):
        new_listening: dict[str, Any] = {}
        for ns, entry in listening.items():
            if ns == "germ.prompt-source" and isinstance(entry, dict):
                raw_payload = _entry_payload(entry)
                safe_source: dict[str, Any] = {}
                if isinstance(raw_payload, dict) and isinstance(raw_payload.get("source"), dict):
                    from auditum.manifest import unsafe_text

                    src = raw_payload["source"]
                    for key in ("kind", "originating_app"):
                        val = src.get(key)
                        if (
                            isinstance(val, str)
                            and val
                            and not unsafe_text(val)
                            and not _contains_forbidden(
                                val,
                                canonical_prompt=canonical_prompt,
                                omitted_ids=omitted_tokens,
                            )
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
                    env: dict[str, Any] = {
                        "created_at": entry["created_at"],
                        "summary": clean_payload["summary"],
                        "payload": clean_payload,
                    }
                    if entry.get("contract"):
                        env["contract"] = entry["contract"]
                    new_listening[ns] = env
                else:
                    new_listening[ns] = clean_payload
                if canonical_prompt:
                    prompt_redacted = True
            else:
                cleaned = _scrub_public_value(
                    entry, canonical_prompt=canonical_prompt, omitted_ids=omitted_tokens
                )
                if cleaned:
                    new_listening[ns] = cleaned
        redacted["listening"] = new_listening

    if isinstance(extensions, dict):
        if "germ.prompt-contract" in extensions:
            extensions.pop("germ.prompt-contract", None)
            if canonical_prompt:
                prompt_redacted = True
        if "germ.conditioning" in extensions:
            if authorized_genesis_ids:
                extensions["germ.conditioning"] = {
                    "source_genesis_ids": list(authorized_genesis_ids)
                }
            else:
                extensions.pop("germ.conditioning", None)
        if isinstance(extensions.get("germ.lineage"), dict):
            op_params = extensions["germ.lineage"].get("operation_params")
            if isinstance(op_params, dict):
                safe_op = {
                    k: v
                    for k, v in op_params.items()
                    if _safe_scalar_param(k, v)
                    and not (
                        isinstance(v, str)
                        and _contains_forbidden(
                            v, canonical_prompt=canonical_prompt, omitted_ids=omitted_tokens
                        )
                    )
                }
                if safe_op:
                    extensions["germ.lineage"]["operation_params"] = safe_op
                else:
                    extensions["germ.lineage"].pop("operation_params", None)
        for key in list(extensions):
            if key in {"germ.conditioning", "germ.lineage"}:
                continue
            cleaned = _scrub_public_value(
                extensions[key], canonical_prompt=canonical_prompt, omitted_ids=omitted_tokens
            )
            if cleaned is None:
                extensions.pop(key, None)
            else:
                extensions[key] = cleaned

    if isinstance(redacted.get("tags"), list):
        redacted["tags"] = [
            tag
            for tag in redacted["tags"]
            if isinstance(tag, str)
            and not _contains_forbidden(
                tag, canonical_prompt=canonical_prompt, omitted_ids=omitted_tokens
            )
        ]
    if isinstance(redacted.get("annotations"), dict):
        cleaned_ann = _scrub_public_value(
            redacted["annotations"],
            canonical_prompt=canonical_prompt,
            omitted_ids=omitted_tokens,
        )
        redacted["annotations"] = cleaned_ann if isinstance(cleaned_ann, dict) else {}

    return redacted, prompt_redacted, sources_redacted


def _append_germ_derivation_layer(
    work_dir: Path,
    record: dict[str, Any],
    *,
    prompt_sha256: str | None,
    authorized_genesis_ids: list[str],
    derivation_disclosures: list[dict[str, Any]] | None = None,
) -> tuple[str, dict[str, Any], str]:
    import auditum
    from auditum.manifest import unsafe_text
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
    operation = str(
        lineage.get("operation") or germ_lineage.get("operation") or "generate"
    ).strip()[:256] or "generate"

    model_name = str(lineage.get("model") or germ_lineage.get("model") or "").strip()
    provider_name = str(germ_lineage.get("provider") or provenance.get("provider") or "").strip()
    actor_id = model_name or provider_name or "germ"
    if unsafe_text(actor_id):
        actor_id = "germ"
    actor: dict[str, Any] = {"type": "model", "id": actor_id[:512]}
    if provider_name and model_name:
        label = f"{provider_name} · {model_name}"
        if not unsafe_text(label):
            actor["label"] = label[:256]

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
    params = _safe_derivation_parameters(record)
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
                )
                _, _, created_at = _append_germ_derivation_layer(
                    work_dir,
                    record,
                    prompt_sha256=prompt_sha256,
                    authorized_genesis_ids=authorized_genesis_ids,
                )
                final_dir = work_dir
            else:
                if overlays and hasattr(store, "overlay_target_history"):
                    targets = {ov["target_record_sha256"] for ov in overlays}
                    history = store.overlay_target_history(record, targets)
                    store.overlay_target_bindings(record, overlays, history)
                export_record, prompt_redacted, sources_redacted = (
                    _redact_record_for_public_export(
                        record,
                        canonical_prompt=canonical_prompt,
                        granted_parent_ids=granted_parent_ids,
                        omitted_parent_ids=omitted_parent_ids,
                        authorized_genesis_ids=authorized_genesis_ids,
                        omitted_genesis_ids=omitted_genesis_ids,
                    )
                )
                akousma_to_auditum(
                    export_record,
                    store=None,
                    overlays=overlays,
                    output_path=work_dir,
                    include_audio=False,
                    target_projection="full",
                    local_only=True,
                )
                work_container = auditum.load_container(work_dir)
                work_genesis_id = work_container.manifest["genesis_id"]
                if hasattr(store, "forgotten") and store.forgotten(work_genesis_id):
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
                                    omitted_parent_ids | omitted_genesis_ids
                                )
                            },
                            "redaction_hint": {
                                "absence_kind": "refused",
                                "subject": "derivation.ungranted_sources",
                                "attributed_to": gov_authority,
                            },
                        }
                    )
                _append_germ_derivation_layer(
                    work_dir,
                    export_record,
                    prompt_sha256=prompt_sha256,
                    authorized_genesis_ids=authorized_genesis_ids,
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
                projected_dir = Path(tmp_str) / "projected.auditum.d"
                auditum.project(
                    work_dir,
                    projected_dir,
                    target_projection=target_projection,
                    authority=gov_authority,
                    strip_audiences=["owner_local"],
                    context=context,
                    created_at=created_at,
                    include_markdown=True,
                )
                auditum.authorize_export(projected_dir, context)
                final_dir = projected_dir

            auditum.verify(final_dir, verify_signatures=False).raise_if_invalid()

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
    store=None,
) -> dict[str, Any]:
    """Write a germ generation into the shared store as a new akousma
    (Akousma spec 1.6).

    Explicit retention uses a portable store object. Otherwise audio stays in place.
    ``lineage.parent_akousma_ids`` points at the source
    akousmata; the Stable Audio cultivation detail goes ONCE into
    ``extensions["germ.lineage"]`` (see ``organism_lineage_extension``);
    ``session_id`` links the record to the earworm event chain germ emits for
    the same organism (``sess_<sound_id>``). Listening entries are wrapped in
    the v1.1 envelope, records carry a skimmable summary, and a recurrence of
    the same audio content links back as ``same_source_as`` kinship.
    """
    akousma = _akousma()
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
        missing_parents = [
            parent_id for parent_id in (parent_akousma_ids or []) if store.get(parent_id) is None
        ]
        if missing_parents:
            raise ValueError(
                "unknown parent akousma id(s): " + ", ".join(sorted(set(missing_parents)))
            )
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
            parent_akousma_ids=parent_akousma_ids or [],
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
        _maybe_link_recurrence(store, record)
        store.put(record)
        return record
    finally:
        if owns_store:
            store.close()
