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

from hashlib import sha256
from pathlib import Path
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
    from akousma import fold_overlays
    from akousma.auditum_bridge import akousma_to_auditum
    from server.memory_policy import admitted_record, check_retained_policy

    if owner_authorized is not True:
        raise PermissionError("Explicit owner authorization required")
    if target_projection == "thin" or (include_audio and target_projection != "full"):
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
            or provenance.get("consent_status") not in {"owned", "licensed", "public_domain"}
            or record.get("record_kind") == "representation_record"
        ):
            raise PermissionError("Generation is not authorized for export")
        admitted_record(store, record)
        overlays = store.list_overlays(akousma_id)
        effective = fold_overlays(record, overlays)
        check_retained_policy(effective)
        _check_derivative(store, record, effective)
        for parent_id in (record.get("lineage") or {}).get("parent_akousma_ids", []):
            parent = store.get(parent_id)
            if parent is None:
                raise PermissionError("Missing source authorization")
            admitted_record(store, parent)
            parent_effective = store.effective_record(parent_id)
            check_retained_policy(parent_effective)
            _check_derivative(store, parent, parent_effective)
        return akousma_to_auditum(
            record,
            store=store,
            overlays=overlays,
            output_path=output_path,
            include_audio=include_audio,
            target_projection=target_projection,
            local_only=target_projection == "full",
        )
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
