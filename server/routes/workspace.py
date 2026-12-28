"""Listening Stack's generation workspace, using GERM jobs, Petri and lineage."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Literal
import re

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from server.akousma_store import AkousmaUnavailable, derive_prompt_contract, open_store
from server.registry import registry, job_runner
from server.routes.jobs import submit_job
from server.routes.library import (library_items, library_key, library_memory_replay, resolve_library_audio,
    library_lookup, admitted_audio_path, by_digest)
from server.schemas import JobSubmitRequest

router = APIRouter(prefix="/workspace")


class Render(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    request_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,98}$")
    mode: Literal["prompt", "memory", "audio"]
    model: str = Field(default="sm-sfx", max_length=80)
    edit: Literal["variation", "inpaint", "continue"] = "variation"
    inpaint_ranges: list[tuple[float, float]] = Field(default_factory=list, max_length=8)
    synthesis: dict = Field(default_factory=dict)
    music: dict = Field(default_factory=dict)
    prompt: str = Field(default="", max_length=10000)
    negative_prompt: str = Field(default="", max_length=10000)
    duration: float = Field(default=10, gt=0, le=380)
    steps: int = Field(default=8, ge=1, le=250)
    cfg_scale: float = Field(default=1, ge=0, le=25)
    seed: int = Field(default=-1, ge=-1, le=4294967294)
    mutation: float = Field(default=0.45, ge=0, le=1)
    sound_keys: list[str] = Field(default_factory=list, max_length=4)
    record_ids: list[str] = Field(default_factory=list, max_length=100)
    reasoning_session_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,98}$")
    reasoning_decision_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,98}$")
    reasoning_summary: str = Field(default="", max_length=4000)


def digest(value):
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode()
    ).hexdigest()


def memory_context(record_ids=None, prompt_budget=9400):
    """Read the canonical store; use the existing Oída → GERM prompt handoff."""
    try:
        store = open_store()
    except AkousmaUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    try:
        if record_ids:
            if len(set(record_ids)) != len(record_ids) or any(
                not re.fullmatch(r"[A-Za-z0-9_:-]{1,100}", rid) for rid in record_ids
            ):
                raise HTTPException(422, "Select distinct Auditum record IDs")
            records = [store.get(rid) for rid in record_ids]
            if any(not r or "auditum" not in r for r in records):
                raise HTTPException(404, "A selected Auditum record is unavailable")
        else:
            records = store.query(has_auditum=True, limit=1001, oldest_first=True)
        if len(records) > 1000:
            raise HTTPException(
                422,
                "Memory exceeds the 1,000-record conditioning window; curate a smaller memory collection before rendering",
            )
        if not records:
            raise HTTPException(
                409, "Listen and save an Auditum record before generating from memory"
            )
        fragments, influences, excluded = [], [], []
        for record in records:
            from server.memory_policy import admitted_record, check_retained_policy
            try:
                admitted_record(store, record)
                prompt_record = (store.effective_record(record["akousma_id"])
                                 if hasattr(store, "effective_record") else record)
                check_retained_policy(prompt_record)
            except HTTPException as exc:
                if record_ids or exc.status_code != 423:
                    raise
                excluded.append(
                    {
                        "record_id": record["akousma_id"],
                        "reason": "Restricted or covenant-bearing memory requires a dedicated derivation policy",
                    }
                )
                continue
            contract = derive_prompt_contract(prompt_record)
            text = contract["prompt"].strip()
            if not text:
                excluded.append(
                    {"record_id": record["akousma_id"], "reason": "No textual listening context"}
                )
                continue
            fragments.append(text)
            influences.append(
                {
                    "record_id": record["akousma_id"],
                    "sha256": digest(record),
                    "effective_sha256": digest(prompt_record),
                    "handoff_contract": contract["contract"],
                }
            )
        if not fragments:
            raise HTTPException(409, "No retained memory has usable generation context")
        # Equal text allocation makes every eligible memory contribute. Preserve
        # the exact excerpt and full source hash, rather than claiming full text fits.
        allocation = max(1, (prompt_budget - len(fragments) * 2) // len(fragments))
        excerpts = [text[:allocation] for text in fragments]
        for influence, excerpt, original in zip(influences, excerpts, fragments):
            influence.update(excerpt=excerpt, abbreviated=len(excerpt) < len(original))
        return {
            "prompt": "Compose a sound combining these listening descriptions: "
            + "; ".join(excerpts),
            "memory_influences": influences,
            "excluded": excluded,
            "total_records": len(records),
            "policy": "Equal character budget per eligible memory; descriptions are conditioning, not recovered audio.",
        }
    finally:
        store.close()


@router.get("/memory-context")
def preview_memory():
    return memory_context()


def _retained(item):
    """Only material actually retained by the owner enters this projection."""
    group = item.get("retained_group")
    operation = item.get("operation") or (item.get("lineage") or {}).get("operation")
    if group == "processing":
        return dict(kind="derivative", operation=operation, role=item.get("role"),
                    request_id=item.get("processing_request"), revision=item.get("processing_revision"),
                    interval=item.get("source_region"), sha256=item.get("sha256"))
    if group == "performances":
        return dict(kind="performance" if operation=="voice" else "instrument", operation=operation, partial=bool(item.get("partial")),
                    model=item.get("model"), sha256=item.get("sha256"),
                    sample_rate=item.get("sample_rate"), frames=item.get("frames"))
    if operation in {"recording", "organism_recording"} or item.get("source_type") == "organism":
        return dict(kind="chamber", operation=operation or "organism_recording",
                    partial=bool((item.get("operation_params") or {}).get("incomplete")))
    return None


def _project(rows, children=None):
    items = []
    for item in rows:
        lineage = item.get("lineage") or {}
        context = (
            item.get("generation_context")
            or (lineage.get("operation_params") or {}).get("generation_context")
            or {}
        )
        items.append(
            {
                "key": library_key(item),
                **({"retained": retained} if (retained := _retained(item)) else {}),
                "sound_id": item["sound_id"],
                "title": (
                    f"Memory composition · {len(context.get('memory_influences', []))} records"
                    if context.get("workspace_mode") == "memory"
                    else item.get("title") or item.get("prompt") or Path(item["audio_file"]).stem
                ),
                "created_at": item.get("created_at"),
                "duration": item.get("duration"),
                "provider": item.get("provider"),
                "model": item.get("model"),
                "tags": item.get("tags") or [],
                "source": item.get("source") or {},
                "kind": item.get("source_type")
                if item.get("source_type") in {"import", "discovery"}
                else "generated"
                if str(item.get("provider", "")).startswith(
                    ("stable_audio", "stability", "synthesis", "mock", "ace_step", "research")
                )
                else item.get("source_type") or "audio",
                "parents": item.get("parents") or lineage.get("parents") or [],
                "memory_influences": context.get("memory_influences") or [],
                "memory_ids": item.get("memory_ids") or [],
                "seed": item.get("seed"),
                "steps": item.get("steps"),
                "cfg_scale": item.get("cfg_scale"),
                "mutation": item.get("init_noise_level"),
                "operation": item.get("operation"),
                "inpaint_ranges": item.get("inpaint_ranges") or [],
                "generation_receipt": item.get("generation_receipt") or {},
                "reasoning_decision_id": context.get("reasoning_decision_id"),
            }
        )
        items[-1]["children"] = (
            children.get(item["sound_id"], [])
            if children is not None
            else item.get("children") or []
        )
    return items


def _generation(rows):
    return (
        getattr(rows, "revision", None)
        or hashlib.sha256(json.dumps(rows, default=str).encode()).hexdigest()
    )


@router.get("/library")
def sounds(
    offset: int = 0,
    limit: int = 5000,
    text: str = "",
    kind: str = "",
    sort: Literal["recent", "oldest", "title"] = "recent",
    revision: str = "",
    known_revision: str = "",
    compact: bool = False,
    key: str = "",
    sound_id: str = "",
    parent: str = "",
    sha256: str = "",
):
    offset, limit = max(0, offset), max(1, min(5000, limit))
    if (
        len(text) > 256
        or len(kind) > 80
        or len(sound_id) > 500
        or len(parent) > 500
        or any(v and not re.fullmatch("[a-f0-9]{64}", v) for v in (key, sha256))
        or sum(bool(v) for v in (key, sound_id, parent, sha256)) > 1
    ):
        raise HTTPException(422, "Invalid library selection")
    direct = bool(key or sound_id or parent)
    source = (
        library_lookup(
            keys=[key] if key else (),
            sounds=[sound_id] if sound_id else (),
            parents=[parent] if parent else (),
        )
        if direct
        else library_items()
    )
    generation = hashlib.sha256(
        json.dumps(
            [_generation(source), text, kind, sort, key, sound_id, parent, sha256, compact]
        ).encode()
    ).hexdigest()
    if revision and revision != generation:
        raise HTTPException(409, "Library changed. Refresh before continuing.")
    if known_revision == generation and not sha256:
        return dict(unchanged=True, revision=generation)
    rows = [i for i in source if i.get("audio_exists") and i.get("audio_file")]
    children = None
    if not direct:
        children = {}
        for row in rows:
            for p in row.get("parents") or []:
                if isinstance(p, str):
                    children.setdefault(p, []).append(row["sound_id"])
    if sha256:
        rows = by_digest(source, sha256)
    if sort == "oldest":
        rows.reverse()
    if text or kind or sort == "title":
        projected = _project(rows, children)
        needle = text.casefold()
        rows = [
            r
            for r in projected
            if (not kind or r["kind"] == kind or (r.get("retained") or {}).get("kind") == kind)
            and (
                not needle
                or needle
                in " ".join(
                    map(
                        str,
                        [
                            r["title"],
                            r["sound_id"],
                            r["model"],
                            *r["parents"],
                            *r["memory_ids"],
                            *r["tags"],
                            *(
                                m.get("record_id")
                                for m in r["memory_influences"]
                                if isinstance(m, dict)
                            ),
                        ],
                    )
                ).casefold()
            )
        ]
        if sort == "title":
            rows.sort(key=lambda r: (str(r["title"]).casefold(), r["key"]))
        items = rows[offset : offset + limit]
    else:
        items = _project(rows[offset : offset + limit], children)
    if compact:
        for item in items:
            # Menus need lineage IDs and the audification mapping. Load full evidence on inspection.
            item["memory_influences"] = [
                {"record_id": m["record_id"]}
                for m in item["memory_influences"]
                if isinstance(m, dict) and m.get("record_id")
            ]
            receipt = item["generation_receipt"]
            item["generation_receipt"] = (
                {"audification": receipt["audification"]} if "audification" in receipt else {}
            )
            item.pop("source", None)
            item.pop("inpaint_ranges", None)
    return dict(
        items=items,
        count=len(items),
        total_count=len(rows),
        offset=offset,
        limit=limit,
        has_more=offset + len(items) < len(rows),
        revision=generation,
    )


@router.get("/library/acoustic")
def acoustic_inventory(
    request: Request,
    offset: int = 0,
    limit: int = 512,
    revision: str = "",
    known_revision: str = "",
):
    """Local service-to-service manifest. The browser library never receives paths."""
    if (
        request.headers.get("origin")
        or request.headers.get("sec-fetch-site")
        or (
            request.client
            and request.client.host not in {"127.0.0.1", "::1", "localhost", "testclient"}
        )
    ):
        raise HTTPException(403, "Local acoustic owner only")
    source = library_items()
    generation = _generation(source)
    if revision and generation != revision:
        raise HTTPException(409, "Library changed during inventory")
    if known_revision == generation:
        return dict(unchanged=True, revision=generation)
    offset, limit = max(0, offset), max(1, min(limit, 1024))
    rows = [r for r in source if r.get("audio_exists") and r.get("audio_file")]
    items = []
    for row in rows[offset : offset + limit]:
        info = _project([row])[0]
        try:
            path = admitted_audio_path(row)
        except (HTTPException, OSError) as exc:
            raise HTTPException(409, "Library audio changed during inventory") from exc
        influences = info["memory_influences"]
        if any(not isinstance(i, dict) or not i.get("record_id") for i in influences):
            raise HTTPException(409, "Unverifiable memory influence")
        refs = sorted(set(info["memory_ids"] + [i["record_id"] for i in influences]))
        items.append(
            {
                **{k: info[k] for k in ("key", "sound_id", "kind", "parents", "title", "tags")},
                "path": str(path),
                "memory_ids": refs,
                "source": info["source"],
            }
        )
    return dict(
        items=items,
        total_count=len(rows),
        offset=offset,
        revision=generation,
        has_more=offset + len(items) < len(rows),
    )


@router.get("/library/by-memory/{record_id}")
def memory_replay(record_id: str):
    if not re.fullmatch(r"[A-Za-z0-9_:-]{1,100}", record_id):
        raise HTTPException(422, "Invalid memory record ID")
    items = library_memory_replay(record_id)
    return {"items": items, "count": len(items)}


@router.post("/render")
def render(request: Render):
    from server.generation.hosted import MODELS
    if request.model in MODELS:
        if request.mode!="prompt" or request.model_fields_set-{"model","mode","prompt","duration","request_id"}:
            raise HTTPException(422,"Hosted generation requires a manual prompt only")
        ticket=submit_job(JobSubmitRequest(mode="text-to-audio",request_id=request.request_id,
            request=dict(provider="elevenlabs",model=MODELS[request.model],prompt=request.prompt,duration=request.duration)))
        return dict(request_id=request.request_id,jobs=[ticket.model_dump()],errors=[],memory_count=0)
    from server.workspace_capabilities import admit
    capability = admit(request)
    provider = registry.get(capability["provider"])
    if not provider.is_available():
        raise HTTPException(503, provider.status_detail())
    if request.mode == "audio":
        if not request.sound_keys or len(set(request.sound_keys)) != len(request.sound_keys):
            raise HTTPException(422, "Select 1–4 distinct library sounds")
        sources = [resolve_library_audio(key) for key in request.sound_keys]
        if any(item.get("generation_receipt",{}).get("profile")=="noncommercial_research" for item,_ in sources):
            raise HTTPException(422, "This source carries a research restriction; use Research instruments with the noncommercial research profile")
    else:
        if request.sound_keys:
            raise HTTPException(422, "Audio selections are only used in Audio mode")
        sources = [None]
    if request.record_ids and request.mode != "memory":
        raise HTTPException(422, "Record selections require memory generation")
    if request.reasoning_summary and not (request.reasoning_session_id or request.reasoning_decision_id):
        raise HTTPException(422, "Reasoning context needs its retained decision or legacy session reference")
    context = (
        memory_context(
            request.record_ids,
            max(0, (384 if capability["provider"] == "ace_step" else 9700) - len(request.prompt.strip()) - len(request.reasoning_summary)),
        )
        if request.mode == "memory"
        else {}
    )
    prompt = context.get("prompt") or request.prompt.strip()
    if request.mode == "memory" and request.prompt.strip():
        prompt += "\nOperator direction: " + request.prompt.strip()
        context["operator_direction"] = request.prompt.strip()
    if request.reasoning_summary:
        prompt += "\nRelated reasoning context (interpretation): " + request.reasoning_summary
        context.update(
            reasoning_session_id=request.reasoning_session_id,
            reasoning_summary=request.reasoning_summary,
        )
        if request.reasoning_decision_id:
            context["reasoning_decision_id"] = request.reasoning_decision_id
    prompt_limit = 512 if capability["provider"] == "ace_step" else 10000
    if len(prompt) > prompt_limit:
        raise HTTPException(
            422,
            f"Combined generation context exceeds {prompt_limit} characters for this model; shorten the direction or select fewer memories",
        )
    if not prompt and request.mode == "prompt" and capability["provider"] != "synthesis":
        raise HTTPException(422, "Describe a sound to generate")
    prepared = []
    for source in sources:
        fields = request.model_dump(
            include={"negative_prompt", "duration", "steps", "cfg_scale", "seed"}
        )
        fields.update(
            provider=capability["provider"],
            model=capability["model"],
            prompt=prompt,
            generation_context={"workspace_mode": request.mode, **context},
            source={"kind": "listening-stack-" + request.mode},
            lineage={
                "operation": "memory-composition"
                if context
                else "audio-variation"
                if source
                else "prompt-generation"
            },
            remember_to_akousmata=False,
        )
        if capability["provider"] == "synthesis":
            fields["source"]["synthesis"] = request.synthesis
        if capability["provider"] == "ace_step":
            fields["source"]["music"] = request.music
        job_mode = "audio-to-audio" if source else "text-to-audio"
        if source:
            item, path = source
            # GERM remains responsible for input allowlists, decode and rendering.
            fields.update(input_audio_path=str(path), init_noise_level=request.mutation)
            fields["lineage"]["parents"] = [item["sound_id"]]
            with path.open("rb") as audio:
                sha = (
                    hashlib.file_digest(audio, "sha256").hexdigest()
                    if hasattr(hashlib, "file_digest")
                    else _file_hash(audio)
                )
            fields["source"].update(sound_id=item["sound_id"], sha256=sha)
            if request.edit in {"inpaint", "continue"}:
                import soundfile as sf
                info = sf.info(str(path))
                actual = info.frames / info.samplerate
                fields.pop("init_noise_level", None)
                if request.edit == "inpaint":
                    if any(not 0 <= start < end <= min(actual,request.duration) for start,end in request.inpaint_ranges):
                        raise HTTPException(422,"Inpaint intervals must be inside both source and output")
                    if abs(request.duration-actual)>1/info.samplerate:
                        raise HTTPException(422,"Inpainting keeps the source duration; choose that output duration")
                    fields["inpaint_ranges"] = request.inpaint_ranges
                    job_mode = "inpainting"
                else:
                    if request.duration <= actual:
                        raise HTTPException(422,"Continuation target must exceed the actual source duration")
                    fields.update(source_duration=actual,target_duration=request.duration)
                    job_mode = "continuation"
                fields["lineage"]["operation"] = job_mode
            fields["generation_context"]["operation"] = job_mode
        prepared.append(
            # A job's id joins the render's id and its index with "-": the job contract admits only
            # letters, digits, "_" and "-", so a "." refused every identified render (found on
            # 30 October by a listening circuit's sounding).
            JobSubmitRequest(mode=job_mode, request=fields, request_id=request.request_id + "-" + str(len(prepared)) if request.request_id else None)
        )
    state = job_runner.status()
    if request.request_id is None and state["capacity"] - state["outstanding"] < len(prepared):
        raise HTTPException(429, "Generation queue is full; wait for a render to finish")
    tickets, errors = [], []
    for job in prepared:
        try:
            tickets.append(submit_job(job).model_dump())
        except HTTPException as exc:
            # Never lose track of jobs already admitted when another client fills the queue.
            if not tickets:
                raise
            errors.append(str(exc.detail))
            break
    return {
        "request_id": request.request_id,
        "jobs": tickets,
        "errors": errors,
        "memory_count": len(context.get("memory_influences", [])),
    }


def _file_hash(handle):
    digest = hashlib.sha256()
    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.hexdigest()


@router.get("/jobs/{job_id}/sounds")
def job_sounds(job_id: str):
    """Resolve explicit job output paths to stable shared-library identities."""
    from server.registry import storage

    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", job_id):
        raise HTTPException(400, "Invalid generation job")
    job = storage.get_job(job_id)
    if job is None:
        try:
            job = storage.read_job_receipt(job_id)
        except FileNotFoundError as exc:
            raise HTTPException(404, "Generation job unavailable") from exc
    if hasattr(job, "model_dump"):
        job = job.model_dump()
    files = list(dict.fromkeys(str(storage.resolve_path(p)) for p in job.get("audio_files", [])))
    return {"items": _project(library_lookup(paths=files))}


@router.get("/capabilities")
def workspace_capabilities():
    from server.workspace_capabilities import catalog
    from server.spectral_synthesis import MODELS, RATES
    return {"generators": catalog(registry), "spectral_generation": {
        "contract": "germ/spectral-generation/v1", "models": sorted(MODELS),
        "sample_rates_hz": list(RATES), "maximum_duration_seconds": 30,
        "playback": "explicit session opt-in; unknown and beyond-reference scope locked by default",
        "semantics": "Declared digital oscillator components, measured WAV energy and physical emission are distinct",
    }}
