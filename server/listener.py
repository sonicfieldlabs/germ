from __future__ import annotations

import json
import math
from contextlib import contextmanager, nullcontext
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import Any
from uuid import uuid4

import httpx
import numpy as np
from fastapi import HTTPException

from server.audio_format import open_wav
from server.measurements import excerpt
from server.registry import settings, storage
from server.schemas import (
    ListenerEnhanceRequest,
    ListenerEnhanceResult,
    ListenerRelistenRequest,
    ListenerRelistenResult,
    ListenerScoreRequest,
    ListenerScoreResult,
)

MAX_LISTENER_METADATA_BYTES = 10_000_000
_RELISTEN_WRITE_LOCK = Lock()

MATERIAL_WORDS = {
    "glass",
    "metal",
    "wood",
    "paper",
    "stone",
    "ceramic",
    "water",
    "rubber",
    "dust",
    "wire",
    "insect",
    "reed",
}

GESTURE_WORDS = {
    "click",
    "scrape",
    "crack",
    "snap",
    "drip",
    "pulse",
    "rattle",
    "flutter",
    "impact",
    "grain",
    "tone",
    "swell",
}


def _oida_workspace_headers() -> dict[str, str]:
    from server.workspace_compat import (
        outbound_workspace_headers,
        workspace_generation,
    )
    from server.workspace_compat import (
        workspace_id as resolve_workspace_id,
    )

    workspace_id = resolve_workspace_id()
    generation = workspace_generation()
    if not workspace_id or not generation:
        return {}
    try:
        with httpx.Client(timeout=2, trust_env=False) as client:
            response = client.get(f"{settings.oida_url}/owner/identity")
        response.raise_for_status()
        identity = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(503, "Oída workspace identity is unavailable") from exc
    if (
        not isinstance(identity, dict)
        or identity.get("contract") != "centaur/owner-identity/v1"
        or identity.get("owner") != "oida"
        or identity.get("workspace_id") != workspace_id
        or identity.get("generation") != generation
        or not isinstance(identity.get("binding"), str)
    ):
        raise HTTPException(409, "Oída workspace binding does not match GERM")
    return outbound_workspace_headers(workspace_id, generation, identity["binding"])


def enhance_prompt(request: ListenerEnhanceRequest) -> ListenerEnhanceResult:
    """Compile an editable prompt without performing machine listening.

    Oída owns audio understanding.  This compatibility endpoint is deliberately
    neutral: it cleans whitespace, applies only explicitly supplied fragments,
    and offers suggestions without injecting SFX/music/voice assumptions.
    """
    prompt = _clean_prompt(request.prompt)
    prompt_was_empty = not prompt
    negative = _clean_prompt(request.negative_prompt)
    explicit_fragments = request.context.get("prompt_fragments")
    if request.context.get("apply_prompt_fragments") and isinstance(explicit_fragments, list):
        prompt = _join_prompt_fragments(prompt, explicit_fragments)
    words = _prompt_words(prompt)
    suggestions: list[str] = []
    if prompt_was_empty:
        suggestions.append(
            "Start with the audible material, gesture, space, and temporal behavior you want."
        )
    else:
        if not words & MATERIAL_WORDS:
            suggestions.append("Consider naming a material or timbral source when it matters.")
        if not words & GESTURE_WORDS:
            suggestions.append("Consider naming the gesture or temporal behavior when it matters.")
        if not any(
            term in words for term in {"close", "distant", "room", "stereo", "mono", "space"}
        ):
            suggestions.append("Consider describing perspective or space when it matters.")
    warnings = ["empty_prompt"] if prompt_was_empty else []
    if request.provider in {"mock", "local", "api"}:
        warnings.append("legacy_provider_alias")
    if request.provider == "oida":
        warnings.append("use_relisten_endpoint_for_oida")
    return ListenerEnhanceResult(
        provider=request.provider,
        model="neutral-compiler",
        task=request.task,
        prompt=request.prompt,
        enhanced_prompt=prompt,
        negative_prompt=negative,
        suggestions=suggestions,
        warnings=warnings,
        repair_proposals=[],
    )


def score_audio(request: ListenerScoreRequest) -> ListenerScoreResult:
    path = _resolve_audio_path(request.audio_path)
    features = _wav_features(path)
    prompt_words = _prompt_words(request.prompt)
    warnings: list[str] = []
    tags: list[str] = []
    repair_proposals: list[dict[str, Any]] = []
    if features.get("mono_power_ratio") is not None and features["mono_power_ratio"] < .25:
        warnings.append("mono_cancellation")
    if features["duration"] < 0.15:
        warnings.append("too_short")
    if features["rms"] < 0.005:
        warnings.append("low_signal")
    if features["clip_ratio"] > 0.002:
        warnings.append("clipping")
    if features["zero_crossing_rate"] > 0.22:
        warnings.append("high_noise")
        tags.append("noisy")
    if features["edge_delta"] > 0.12:
        warnings.append("loop_seam")
        repair_proposals.append(
            {
                "type": "inpaint_range",
                "reason": "loop seam energy jump",
                "start_sec": max(0.0, features["duration"] - 0.08),
                "end_sec": features["duration"],
            }
        )
    if prompt_words & MATERIAL_WORDS:
        tags.extend(sorted(prompt_words & MATERIAL_WORDS))
    if prompt_words & GESTURE_WORDS:
        tags.extend(sorted(prompt_words & GESTURE_WORDS))
    score = _score_from_features(features, warnings)
    return ListenerScoreResult(
        provider=request.provider,
        model="local-signal-check",
        prompt=request.prompt,
        audio_path=storage.relative_path(path),
        score=score,
        rating=_rating(score),
        tags=sorted(set(tags)),
        warnings=warnings,
        suggestions=_score_suggestions(warnings),
        repair_proposals=repair_proposals,
        features=features,
    )


def _clean_prompt(prompt: str) -> str:
    return " ".join(str(prompt or "").replace("\n", " ").split())


def _prompt_words(prompt: str) -> set[str]:
    cleaned = "".join(ch.lower() if ch.isalnum() else " " for ch in prompt)
    return {word for word in cleaned.split() if word}


def _join_prompt_fragments(prompt: str, fragments: list[Any]) -> str:
    values = [prompt] if prompt else []
    values.extend(_clean_prompt(str(value)) for value in fragments if _clean_prompt(str(value)))
    return ", ".join(dict.fromkeys(values))


@contextmanager
def _listening_view(audio_path, interval):
    import struct
    import tempfile

    import numpy as np
    import soundfile as sf

    start, end = interval
    with sf.SoundFile(audio_path) as stream:
        rate = stream.samplerate
        if not 0 <= start < end <= stream.frames / rate or end - start > 60 or rate > 192000 or stream.channels > 2:
            raise HTTPException(422, "Select up to 60 seconds within a mono or stereo file")
        first, last = round(start * rate), round(end * rate)
        stream.seek(first)
        samples = stream.read(last - first, dtype="float32", always_2d=True)
        if not samples.size or not np.isfinite(samples).all():
            raise HTTPException(422, "Empty or invalid excerpt")
    with tempfile.TemporaryDirectory(prefix="germ-relisten-") as tmp:
        view = Path(tmp) / "view.wav"
        # libsndfile's float WAV includes a timestamped PEAK chunk, changing the
        # receipt for identical excerpts. Keep the original float samples.
        frames, channels = samples.shape
        stride = channels * 4
        with view.open("wb") as output:
            output.write(struct.pack(
                "<4sI8sIHHIIHH4sII4sI",
                b"RIFF", 48 + samples.nbytes, b"WAVEfmt ", 16, 3, channels,
                rate, rate * stride, stride, 32, b"fact", 4, frames,
                b"data", samples.nbytes,
            ))
            samples.astype("<f4", copy=False).tofile(output)
        digest = sha256(view.read_bytes()).hexdigest()
        yield view, dict(start_seconds=first / rate, end_seconds=last / rate, sha256=digest)


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _identifier(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 256 and value == value.strip()


def _full_event(body, expected_hash, *, private, gateway):
    """Only an inline owner event may be handed back for a transform or save."""
    if gateway and body.get("contract") not in ("oida/gateway/v0.5", "oida/gateway/v0.6"):
        raise HTTPException(502, "Unsupported Oída gateway contract")
    event = _object(body.get("listening_event"))
    segment = _object(event.get("segment"))
    aggregate = _object(event.get("aggregate"))
    if (
        body.get("response_mode", "full") != "full"
        or body.get("outcome", "listened") != "listened"
        or body.get("status", "complete") != "complete"
        or not _identifier(event.get("id"))
        or event.get("representation")
        or not segment
        or not all(isinstance(event.get(key), dict)
                   for key in ("source", "listening_context", "listening_provenance"))
        or not any(isinstance(aggregate.get(key), str) and aggregate[key].strip()
                   for key in ("title", "short_summary", "detailed_summary"))
        or not isinstance(event.get("routes"), list)
        or not all(isinstance(route, dict) and not route.get("representation") for route in event["routes"])
        or event.get("privacy_mode") not in ("session", "incognito")
        or event.get("raw_audio_policy") not in ("not_stored", "temp", "external_ref")
        or segment.get("privacy_mode", event["privacy_mode"]) != event["privacy_mode"]
        or _object(segment.get("metadata")).get("raw_audio_policy", event["raw_audio_policy"])
        != event["raw_audio_policy"]
    ):
        raise HTTPException(502, "Oída did not provide a complete listening event and policy")
    if private and event["privacy_mode"] != "incognito":
        raise HTTPException(423, "Oída did not confirm private listening")
    if _object(segment.get("data_ref")).get("sha256") != expected_hash:
        raise HTTPException(409, "Oída did not confirm the selected audio bytes")
    if _object(body.get("route_comparison")).get("current_event_id", event["id"]) != event["id"]:
        raise HTTPException(409, "Oída compared a different listening event")
    return event


def relisten_with_oida(request: ListenerRelistenRequest) -> ListenerRelistenResult:
    """Send generated audio to Oída, then ask Oída for the next editable prompt."""
    audio_path = _resolve_audio_path(request.audio_path)
    metadata_path = _resolve_metadata_path(request.metadata_path)

    def audio_hash():
        digest = sha256()
        with audio_path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    before_hash = audio_hash()
    if request.context.get("output_sha256", before_hash) != before_hash:
        raise HTTPException(409, "Source differs from the generation receipt")
    metadata = {}
    if metadata_path:
        try:
            metadata = _object(json.loads(metadata_path.read_text(encoding="utf-8")))
        except (OSError, ValueError, RecursionError) as exc:
            raise HTTPException(422, "Invalid generation metadata") from exc
        output = metadata.get("output_audio_path")
        if not isinstance(output, str) or storage.resolve_path(output) != audio_path:
            raise HTTPException(409, "Generation metadata does not match the selected audio")
    selected = request.model_id or request.specialist_deployments or request.excerpt
    if request.speech_task == "translate" and not request.specialist_deployments.get("transcribe"):
        raise HTTPException(422, "Select a translation-capable transcription deployment")
    if selected and request.route_preset == "agent-native":
        raise HTTPException(422, "Native listening requires the complete original and its own model binding")
    if request.route_preset == "agent-native":
        return _native_relisten(request, audio_path, metadata_path, before_hash, audio_hash)
    if request.native_options is not None:
        raise HTTPException(422, "native_options require the agent-native route")
    view = _listening_view(audio_path, request.excerpt) if request.excerpt else nullcontext((audio_path, None))
    generation_id = _source_oida_generation_id(metadata, request.context)
    with view as (path, excerpt_receipt):
        return _ordinary_relisten(
            request, audio_path, metadata_path, before_hash, audio_hash, path, excerpt_receipt, generation_id
        )


def _ordinary_relisten(
    request, audio_path, metadata_path, before_hash, audio_hash, path, excerpt_receipt, source_generation_id
):
    private = not request.remember or request.privacy_mode == "incognito"
    expected_hash = excerpt_receipt["sha256"] if excerpt_receipt else before_hash
    listen_payload = {
        "path": str(path),
        "expected_source_sha256": expected_hash,
        "route_preset": request.route_preset,
        "response_mode": "full",
        "privacy_mode": "incognito" if private else "session",
        "ephemeral_delivery": private,
        "source_type": "file",
        "source_label": audio_path.name,
        "raw_audio_policy": "not_stored" if private or excerpt_receipt else "external_ref",
        # Shared-memory retention is requested explicitly through Oída's
        # /memory/remember route after listening. This avoids treating a
        # compatibility trace as an Akousmata record.
        "remember": False,
        "tags": ["germ-generation", "relisten"],
        "user_notes": request.context.get("notes"),
    }
    selection = {}
    if request.model_id:
        selection["model_id"] = request.model_id
        listen_payload["model_id"] = request.model_id
    if request.specialist_deployments:
        selection.update(specialist_deployments=request.specialist_deployments, speech_task=request.speech_task)
        listen_payload.update(specialist_tasks=list(request.specialist_deployments),
                              specialist_deployments=request.specialist_deployments,
                              speech_task=request.speech_task)
    if excerpt_receipt:
        selection["excerpt"] = excerpt_receipt
        if audio_hash() != before_hash:
            raise HTTPException(409, "Source changed while preparing excerpt")
    warnings: list[str] = []
    relisten_mode = "gateway_listen"
    try:
        with httpx.Client(
            timeout=settings.oida_timeout_seconds,
            headers=_oida_workspace_headers(),
            trust_env=False,
        ) as client:
            if source_generation_id and not selection:
                listen_response = client.post(
                    f"{settings.oida_url}/generation/relisten",
                    json={
                        "generation_id": source_generation_id,
                        "path": str(audio_path),
                        "route_preset": request.route_preset,
                        "privacy_mode": listen_payload["privacy_mode"],
                        "remember": False,
                    },
                )
                if listen_response.status_code == 404 and _generation_missing(listen_response):
                    warnings.append("oida_generation_context_missing_fell_back_to_gateway")
                    listen_response = client.post(
                        f"{settings.oida_url}/gateway/listen",
                        json=listen_payload,
                    )
                else:
                    relisten_mode = "generation_relisten"
            else:
                listen_response = client.post(
                    f"{settings.oida_url}/gateway/listen",
                    json=listen_payload,
                )
            listen_body = _response_object(listen_response, "re-listening")
            event = _full_event(
                listen_body, expected_hash, private=private, gateway=relisten_mode == "gateway_listen"
            )
            if relisten_mode == "generation_relisten" and (
                _object(listen_body.get("generation")).get("id") != source_generation_id
            ):
                raise HTTPException(409, "Oída compared a different generation")
            if excerpt_receipt and event["raw_audio_policy"] == "external_ref":
                raise HTTPException(423, "Oída cannot retain a temporary excerpt reference")
            if audio_hash() != before_hash:
                raise HTTPException(409, "Source changed during re-listening")
            memory_body: dict[str, Any] = {}
            if not private and event["privacy_mode"] == "session":
                if (
                    listen_body.get("retention_allowed") is not True
                    or listen_body.get("memory_status") in ("withheld", "failed")
                    or _object(event.get("covenant")).get("withheld")
                ):
                    raise HTTPException(423, "Oída did not authorize retention")
                memory_response = client.post(
                    f"{settings.oida_url}/memory/remember",
                    json={
                        "event": event,
                        "user_notes": request.context.get("notes"),
                        "tags": ["germ-generation", "relisten"],
                    },
                )
                memory_body = _response_object(memory_response, "Akousmata retention")
                returned = _object(memory_body.get("event"))
                trace = _object(memory_body.get("trace"))
                record_id = memory_body.get("akousma_id")
                if memory_body.get("shared_error") or not _identifier(record_id):
                    raise HTTPException(502, "Oída could not confirm shared retention")
                if (
                    returned.get("id") != event["id"]
                    or returned.get("privacy_mode") != event["privacy_mode"]
                    or returned.get("raw_audio_policy") != event["raw_audio_policy"]
                    or _object(returned.get("memory")).get("akousma_id") != record_id
                    or not _identifier(trace.get("id"))
                    or trace.get("listeningEventId") != event["id"]
                ):
                    raise HTTPException(409, "Oída retention receipt did not match this event")
                if audio_hash() != before_hash:
                    raise HTTPException(409, "Source changed during retention")
            prompt_response = client.post(
                f"{settings.oida_url}/generation/prompt",
                json={
                    "event": event,
                    "intent": request.intent,
                    "prompt": request.prompt.strip() or None,
                    "negative_prompt": request.negative_prompt.strip() or None,
                    "adapter": "prompt_only",
                    "duration_s": _event_duration_seconds(event),
                    "generate": False,
                },
            )
            generation = _response_object(prompt_response, "prompt derivation")
            if (
                not _identifier(generation.get("id"))
                or generation.get("source_event_id") != event["id"]
                or generation.get("persistent") is not bool(memory_body)
                or not isinstance(generation.get("prompt"), str)
            ):
                raise HTTPException(409, "Oída prompt did not match the listening event and retention")
    except HTTPException:
        raise
    except (httpx.HTTPError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=503,
            detail="Oída re-listening is unavailable",
        ) from exc

    compact = _compact_oida_result(event)
    if selection:
        compact["requested_selection"] = selection
        compact["specialists"] = [
            {k: lane.get(k) for k in ("task", "deployment_id", "status")}
            for lane in event.get("specialist_evidence", []) if isinstance(lane, dict)
        ]
    raw_route_comparison = listen_body.get("route_comparison")
    route_comparison = (
        _compact_external_json(raw_route_comparison)
        if isinstance(raw_route_comparison, dict)
        else {}
    )
    new_akousma_id = memory_body.get("akousma_id")
    remembered = bool(new_akousma_id)
    if request.remember and not remembered:
        warnings.append("oida_retention_skipped_in_incognito")
    raw_prompt = str(generation.get("prompt") or "")
    raw_negative_prompt = str(generation.get("negative_prompt") or "")
    prompt = raw_prompt[:10_000]
    negative_prompt = raw_negative_prompt[:10_000]
    source_summary = str(generation.get("source_summary") or "")[:2_000]
    if len(raw_prompt) > len(prompt):
        warnings.append("oida_prompt_truncated_to_10000_characters")
    if len(raw_negative_prompt) > len(negative_prompt):
        warnings.append("oida_negative_prompt_truncated_to_10000_characters")
    after_hash = audio_hash()
    if before_hash != after_hash:
        warnings.append("relisten_source_changed_no_output_binding")
    extension = {
        "output_sha256": before_hash if before_hash == after_hash else None,
        "audio_path": storage.relative_path(audio_path),
        "contract": "germ.oida-relisten/v0.1",
        "provider": "oida",
        "event_id": str(event["id"]),
        "generation_id": str(generation.get("id") or ""),
        "source_generation_id": source_generation_id,
        "relisten_mode": relisten_mode,
        "route_preset": request.route_preset,
        "prompt": prompt,
        "negative_prompt": negative_prompt,
        "source_summary": source_summary,
        "remembered": remembered,
        "akousma_id": new_akousma_id,
        "listening_result": compact,
        "route_comparison": route_comparison,
    }
    if remembered and before_hash == after_hash:
        _persist_relisten_context(metadata_path, extension, warnings)
    return ListenerRelistenResult(
        audio_path=storage.relative_path(audio_path),
        metadata_path=storage.relative_path(metadata_path) if metadata_path else None,
        route_preset=request.route_preset,
        relisten_mode=relisten_mode,
        source_generation_id=source_generation_id,
        listening_event_id=str(event["id"]),
        generation_id=str(generation.get("id") or ""),
        prompt=prompt,
        negative_prompt=negative_prompt,
        source_summary=source_summary,
        listening_result=compact,
        route_comparison=route_comparison,
        remembered=remembered,
        akousma_id=new_akousma_id,
        warnings=warnings,
    )


def _native_relisten(request, audio_path, metadata_path, before_hash, audio_hash):
    """Inspect original digital bytes; native evidence is not a prompt/listening event."""
    if not request.native_options or not request.native_options.get("permission_ref"):
        raise HTTPException(422, "Agent-native requires native_options.permission_ref")
    options = dict(request.native_options)
    if any(key in options for key in ("path", "source_sha256")):
        raise HTTPException(422, "GERM binds the native source path and hash")
    memory = options.get("memory", "none")
    if not isinstance(memory, str) or memory not in {"none", "record", "record_audio"}:
        raise HTTPException(422, "Invalid native memory selection")
    if request.remember != (memory != "none"):
        raise HTTPException(422, "remember must match native_options.memory")
    if request.privacy_mode == "incognito" and memory != "none":
        raise HTTPException(422, "Incognito refuses native retention")
    options.update(source_sha256=before_hash)
    operation_id = options.setdefault("operation_id", uuid4().hex)
    try:
        with httpx.Client(
            timeout=settings.oida_timeout_seconds,
            headers=_oida_workspace_headers(),
            trust_env=False,
        ) as client:
            response = client.post(
                f"{settings.oida_url}/gateway/listen",
                json={
                    "path": str(audio_path),
                    "source_type": "file",
                    "route_preset": "agent-native",
                    "operation_id": operation_id,
                    "native_options": options,
                    "remember": request.remember,
                    "retain_library_audio": memory == "record_audio",
                    "privacy_mode": request.privacy_mode if request.remember else "incognito",
                    "ephemeral_delivery": not request.remember,
                },
            )
            body = _response_object(response, "native digital re-listening")
    except httpx.HTTPError as exc:
        raise HTTPException(503, "Oída native digital re-listening is unavailable") from exc
    if body.get("outcome") not in ("measured", "unavailable"):
        raise HTTPException(502, "Oída returned no native outcome")
    if body["outcome"] == "measured" and not isinstance(body.get("report"), dict):
        raise HTTPException(502, "Oída returned no native report")
    warnings = []
    same_bytes = before_hash == audio_hash()
    if not same_bytes:
        warnings.append("relisten_source_changed_no_output_binding")
    record = body.get("record") if isinstance(body.get("record"), dict) else {}
    retained = body.get("akousma_id")
    if retained is not None and (
        not request.remember
        or not _identifier(retained)
        or body["outcome"] != "measured"
        or record.get("akousma_id") != retained
        or _object(body.get("aperture")).get("source_sha256") != before_hash
    ):
        raise HTTPException(409, "Native retention receipt does not match the request")
    if request.remember and not retained:
        warnings.append("oida_akousmata_retention_not_performed")
    native = {
        "outcome": body["outcome"],
        "record_ref": record.get("akousma_id"),
        "retained_record_ref": body.get("akousma_id"),
        "aperture": _compact_external_json(body.get("aperture")),
        "report_projection": _compact_external_json(body.get("report")),
        "projection_limits": "Report projection is bounded; Oída owns the complete native account.",
        "next_action": _compact_external_json(body.get("next_action")),
    }
    extension = {
        "contract": "germ.oida-native-relisten/v1",
        "output_sha256": before_hash if same_bytes else None,
        "audio_path": storage.relative_path(audio_path),
        "operation_id": operation_id,
        "route_preset": "agent-native",
        "relisten_mode": "agent_native",
        "native_result": native,
        "remembered": bool(body.get("akousma_id")),
        "akousma_id": body.get("akousma_id"),
    }
    # Link the later account from GERM metadata; Oída owns its native validation/retention.
    if same_bytes and retained:
        _persist_relisten_context(metadata_path, extension, warnings)
    return ListenerRelistenResult(
        contract=extension["contract"],
        audio_path=storage.relative_path(audio_path),
        metadata_path=storage.relative_path(metadata_path) if metadata_path else None,
        route_preset="agent-native",
        relisten_mode="agent_native",
        listening_event_id="",
        generation_id="",
        prompt="",
        negative_prompt="",
        native_result=native,
        remembered=extension["remembered"],
        akousma_id=body.get("akousma_id"),
        warnings=warnings,
    )


def _source_oida_generation_id(
    metadata: dict[str, Any], context: dict[str, Any],
) -> str | None:
    candidates = [context.get("source_generation_id"), context.get("generation_id")]
    for key in ("generation_context", "listening_context"):
        container = _object(metadata.get(key))
        candidates.append(_object(container.get("oida_relisten")).get("generation_id"))
    previous = _object(_object(metadata.get("extensions")).get("germ.relisten"))
    candidates.append(_object(previous.get("latest")).get("generation_id"))
    for value in candidates:
        if value:
            if not _identifier(value):
                raise HTTPException(422, "Invalid source generation ID")
            return value
    return None


def _generation_missing(response: httpx.Response) -> bool:
    try:
        body = _object(response.json())
    except (ValueError, RecursionError):
        return False
    detail = body.get("detail")
    return (
        not body.get("outcome") and not body.get("route_outcome")
        and isinstance(detail, str)
        and detail.lower().startswith(("unknown generation record", "generation not found"))
    )


def _response_object(response: httpx.Response, action: str) -> dict[str, Any]:
    try:
        body = response.json()
    except (ValueError, RecursionError) as exc:
        if response.status_code == 423:
            raise HTTPException(423, "Oída withheld this request") from exc
        raise HTTPException(502, f"Oída {action} returned invalid JSON") from exc
    data = _object(body)
    detail = _object(data.get("detail"))
    outcome = _object(data.get("route_outcome")) or _object(detail.get("route_outcome"))
    decision = _object(outcome.get("route_decision"))
    if (
        response.status_code == 423
        or data.get("outcome") in ("refused", "withheld")
        or data.get("status") in ("refused", "withheld")
        or decision.get("outcome") in ("refuse", "withhold")
    ):
        receipt = _object(outcome.get("receipt"))
        reason = decision.get("reason") or receipt.get("result")
        recovery = receipt.get("recovery")
        raise HTTPException(423, {
            "outcome": "refused",
            "reason": reason[:500] if isinstance(reason, str) else "Oída withheld this request",
            "recovery": recovery[:500] if isinstance(recovery, str) else None,
        })
    if not response.is_success:
        status = response.status_code if response.status_code in (400, 409, 422) else 502
        raise HTTPException(status, f"Oída {action} failed ({response.status_code})")
    if not isinstance(body, dict):
        raise HTTPException(502, f"Oída {action} returned a non-object response")
    return body


def _event_duration_seconds(event: dict[str, Any]) -> float | None:
    segment = event.get("segment") if isinstance(event.get("segment"), dict) else {}
    duration_ms = segment.get("duration_ms")
    if (
        isinstance(duration_ms, (int, float))
        and not isinstance(duration_ms, bool)
        and math.isfinite(float(duration_ms))
        and duration_ms > 0
    ):
        return min(380.0, float(duration_ms) / 1000.0)
    return None


def _compact_oida_result(event: dict[str, Any]) -> dict[str, Any]:
    aggregate_source = event.get("aggregate") if isinstance(event.get("aggregate"), dict) else {}
    aggregate = {
        key: str(aggregate_source.get(key) or "")[:limit]
        for key, limit in (("title", 500), ("short_summary", 2_000), ("detailed_summary", 5_000))
        if aggregate_source.get(key) not in (None, "")
    }
    for key in ("primary_tags", "signal_facts", "warnings"):
        values = aggregate_source.get(key)
        if isinstance(values, list):
            aggregate[key] = [str(value)[:500] for value in values[:32] if value not in (None, "")]
    hypotheses = aggregate_source.get("hypotheses")
    if isinstance(hypotheses, list):
        aggregate["hypotheses"] = [
            {
                key: str(item.get(key) or "")[:1_000]
                for key in ("statement", "confidence", "basis")
                if item.get(key) not in (None, "")
            }
            for item in hypotheses[:8]
            if isinstance(item, dict)
        ]
    routes = []
    route_values = event.get("routes")
    if not isinstance(route_values, list):
        route_values = []
    for route in route_values[:64]:
        if not isinstance(route, dict):
            continue
        routes.append(
            {
                key: _compact_external_json(route.get(key), depth=1)
                for key in (
                    "route_id",
                    "route_name",
                    "skill_id",
                    "listening_mode",
                    "summary",
                    "confidence",
                    "evidence_level",
                )
                if route.get(key) not in (None, "", [], {})
            }
        )
        structured = _object(route.get("structured"))
        for key in ("skill_id", "listening_mode", "route_preset", "akouo_mode", "mode_status", "evidence_level"):
            if isinstance(structured.get(key), str):
                routes[-1][key] = structured[key][:256]
        for key in ("skill_ids", "uncertainty", "suggested_next_routes"):
            values = route.get(key)
            if isinstance(values, list):
                routes[-1][key] = [str(value)[:500] for value in values[:32] if value]
    features = event.get("features") if isinstance(event.get("features"), dict) else {}
    scalar_features: dict[str, Any] = {}
    for key, raw_value in list(features.items())[:128]:
        if isinstance(raw_value, float) and not math.isfinite(raw_value):
            continue
        value = raw_value[:1_000] if isinstance(raw_value, str) else raw_value
        if isinstance(value, (str, int, float, bool)) or value is None:
            scalar_features[str(key)[:200]] = value
    raw_tags = event.get("tags")
    tags = (
        [str(tag)[:200] for tag in raw_tags[:64] if tag not in (None, "")]
        if isinstance(raw_tags, list)
        else []
    )
    identity = _object(event.get("listening_identity"))
    passes = event.get("pass_provenance")
    plan = _object(event.get("listening_plan"))
    return {
        "event_id": str(event.get("id") or "")[:256],
        "privacy_mode": event.get("privacy_mode"),
        "raw_audio_policy": event.get("raw_audio_policy"),
        "listening_plan": {
            key: _compact_external_json(plan[key])
            for key in ("requested_preset", "resolved_preset", "modes", "mode_status", "pass_status")
            if key in plan
        },
        "listening_identity": {
            key: _compact_external_json(identity[key])
            for key in ("sha256", "application", "applied_to") if key in identity
        },
        "pass_provenance": [
            {key: row[key][:256] for key in (
                "pass_id", "model", "model_id", "model_kind", "model_kind_basis",
                "provider", "provider_id", "role", "status",
            ) if isinstance(row.get(key), str)}
            for row in (passes[:64] if isinstance(passes, list) else []) if isinstance(row, dict)
        ],
        "aggregate": aggregate,
        "routes": routes,
        "features": scalar_features,
        "tags": tags,
        "covenant": _compact_oida_covenant(event.get("covenant")),
    }


def _compact_external_json(value: Any, *, depth: int = 0) -> Any:
    """Bound untrusted integration payloads before persisting or returning them."""
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return value[:2_000]
    if depth >= 4:
        return None
    if isinstance(value, list):
        return [_compact_external_json(item, depth=depth + 1) for item in value[:64]]
    if isinstance(value, dict):
        return {
            str(key)[:200]: _compact_external_json(item, depth=depth + 1)
            for key, item in list(value.items())[:64]
        }
    return str(value)[:2_000]


def _compact_oida_covenant(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    compact: dict[str, Any] = {}
    for key in ("id", "name", "version", "contract", "sha256", "extends", "note"):
        if value.get(key) not in (None, ""):
            compact[key] = str(value[key])[:2_000]
    for key in ("rules_applied", "withheld", "commitments"):
        items = value.get(key)
        if isinstance(items, list):
            compact[key] = [
                {
                    str(item_key)[:100]: (
                        str(item_value)[:1_000]
                        if not isinstance(item_value, (int, float, bool))
                        else item_value
                    )
                    for item_key, item_value in list(item.items())[:16]
                }
                if isinstance(item, dict)
                else str(item)[:1_000]
                for item in items[:32]
            ]
    return compact


def _resolve_metadata_path(raw_path: str | None) -> Path | None:
    if not raw_path:
        return None
    try:
        path = storage.resolve_existing_metadata_path(raw_path, label="listener metadata")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if path.suffix.lower() != ".json":
        raise HTTPException(status_code=422, detail="listener metadata must be JSON")
    try:
        if path.stat().st_size > MAX_LISTENER_METADATA_BYTES:
            raise HTTPException(status_code=413, detail="listener metadata exceeds the 10 MB limit")
    except OSError as exc:
        raise HTTPException(
            status_code=422, detail="listener metadata could not be inspected"
        ) from exc
    return path


def _persist_relisten_context(
    metadata_path: Path | None,
    extension: dict[str, Any],
    warnings: list[str],
) -> None:
    """Link a confirmed account locally. The owner has already written it once."""
    if (
        metadata_path is None or extension.get("remembered") is not True
        or not _identifier(extension.get("akousma_id")) or not extension.get("output_sha256")
    ):
        return
    with _RELISTEN_WRITE_LOCK:
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            if not isinstance(metadata, dict):
                raise ValueError("invalid metadata")
            if extension.get("audio_path") and (
                not isinstance(metadata.get("output_audio_path"), str)
                or storage.resolve_path(metadata["output_audio_path"]) != storage.resolve_path(extension["audio_path"])
            ):
                warnings.append("metadata_source_changed")
                return
            extensions = metadata.setdefault("extensions", {})
            if not isinstance(extensions, dict):
                raise ValueError("invalid metadata extensions")
            previous = _object(extensions.get("germ.relisten")).get("history")
            history = list(previous) if isinstance(previous, list) else []
            if any(_object(item).get("akousma_id") == extension["akousma_id"] for item in history):
                return
            history.append(extension)
            extensions["germ.relisten"] = {"latest": extension, "history": history[-12:]}
            storage.write_json_atomic(metadata_path, metadata, touch_library=True)
        except (OSError, TypeError, ValueError, RecursionError):
            warnings.append("metadata_update_failed")


def _resolve_audio_path(raw_path: str) -> Path:
    if not raw_path:
        raise HTTPException(status_code=422, detail="audio_path is required")
    try:
        return storage.resolve_existing_input_audio_path(raw_path, label="listener audio")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"audio file not found: {raw_path}") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _wav_features(path: Path) -> dict[str, Any]:
    sum_squares = peak = cross = 0.0
    zero_crossings = clip_count = 0
    previous = None
    with open_wav(
        path,
        max_bytes=settings.listener_score_max_bytes,
        max_channels=8,
        max_seconds=86400,
        digest=False,
    ) as (info, blocks):
        frames, channels, rate = info.frames, info.channels, info.sample_rate
        if frames > rate * settings.listener_score_max_duration_seconds:
            raise HTTPException(413, "Audio exceeds listener scoring duration limit")
        edge_count = min(max(1, frames // 4), max(1, int(rate * 0.02)))
        start_edge = None
        end_edge = np.empty((0, channels))
        for block in blocks:
            absolute = np.abs(block)
            sum_squares += float(np.sum(block * block))
            if channels==2:
                cross += float(np.einsum("i,i->",block[:,0],block[:,1]))
            peak = max(peak, float(absolute.max()))
            clip_count += np.count_nonzero(absolute >= 0.995)
            signs = block < 0
            if previous is not None:
                zero_crossings += np.count_nonzero(previous != signs[0])
            zero_crossings += np.count_nonzero(signs[1:] != signs[:-1])
            previous = signs[-1]
            if start_edge is None:
                start_edge = block[:edge_count].copy()
            end_edge = np.concatenate((end_edge, block[-edge_count:]))[-edge_count:]
    return {
        "duration": round(frames / rate, 6),
        "sample_rate": rate,
        "channels": channels,
        "excerpt": excerpt(path),
        "mono_power_ratio": min(1.,max(0.,.5+cross/sum_squares)) if channels==2 and sum_squares else None,
        "rms": round(math.sqrt(sum_squares / (frames * channels)), 6),
        "peak": round(peak, 6),
        "zero_crossing_rate": round(zero_crossings / (max(1, frames - 1) * channels), 6),
        "clip_ratio": round(clip_count / (frames * channels), 6),
        "edge_delta": round(math.sqrt(np.mean((start_edge - end_edge) ** 2)), 6),
    }


def _score_from_features(features: dict[str, Any], warnings: list[str]) -> float:
    score = 0.78
    score -= min(0.25, abs(features["rms"] - 0.12) * 0.8)
    score -= min(0.20, features["zero_crossing_rate"] * 0.45)
    score -= min(0.18, features["edge_delta"] * 0.75)
    score -= 0.08 * len(warnings)
    return round(max(0.0, min(1.0, score)), 4)


def _rating(score: float) -> str:
    if score >= 0.82:
        return "excellent"
    if score >= 0.64:
        return "good"
    if score >= 0.42:
        return "fair"
    return "weak"


def _score_suggestions(warnings: list[str]) -> list[str]:
    suggestions = []
    if "low_signal" in warnings:
        suggestions.append("Regenerate or normalize before using as a parent.")
    if "high_noise" in warnings:
        suggestions.append("Try a tighter prompt or lower mutation amount.")
    if "loop_seam" in warnings:
        suggestions.append("Use inpainting across the loop boundary.")
    if "clipping" in warnings:
        suggestions.append("Reduce gain or regenerate with less transient density.")
    return suggestions
