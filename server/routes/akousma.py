"""The oída → germ receiving side of the akousma bridge.

oída hands sounds to germ via deep links (see germ/docs/oida-integration.md):

    /import?akousma=<akousma_id>&mode=sound|prompt|lineage

- ``sound``   — pull the audio out of the shared akousmata store and import it into
  germ's library through the standard audio-import flow (same lineage metadata).
- ``prompt``  — turn the record's listening block into a generation prompt.
- ``lineage`` — the lineage explorer: the record, its parents, children, ancestry.

JSON surface for the dashboard and agents:

    GET  /akousma/record/{id}     the raw record
    GET  /akousma/lineage/{id}    record + resolved parents/children + ancestor ids
    POST /akousma/generation      write a germ generation as a new akousma
"""

from __future__ import annotations

import hmac
import html
import io
import re
import json
import os
from typing import Any, Literal

import auditum
from fastapi import APIRouter, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import Field
from starlette.datastructures import UploadFile as FormUpload
from starlette.formparsers import MultiPartException, MultiPartParser

from server.akousma_store import (
    MAX_PROMPT_ARCHIVE_BYTES,
    AkousmaUnavailable,
    derive_prompt,
    derive_prompt_contract,
    derive_prompt_contract_from_collection_bytes,
    export_generation_auditum,
    import_auditum_bytes,
    index_collection_member_archives,
    open_store,
    record_generation,
    resolve_audio_path,
)
from server.registry import settings, storage
from server.routes.import_audio import import_audio
from server.schemas import JSONRequestModel
from server.storage import utc_now_iso

router = APIRouter()

MODES = ("sound", "prompt", "lineage")


def _store():
    try:
        return open_store()
    except AkousmaUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def _get_record(store, akousma_id: str) -> dict[str, Any]:
    record = store.get(akousma_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"akousma not found: {akousma_id}")
    if not isinstance(record, dict):
        raise HTTPException(status_code=502, detail=f"invalid akousma record: {akousma_id}")
    return record


def _oida_url() -> str:
    return settings.oida_url


def _akousmata_url() -> str:
    """The akousmata listening navigator (github.com/sonicfieldlabs/akousmata)."""
    return os.getenv("GERM_AKOUSMATA_URL", "http://127.0.0.1:5180").rstrip("/")


# ── /import — the three buttons ────────────────────────────────────────────────


@router.get("/import", include_in_schema=True)
async def import_akousma(akousma: str, mode: str = "sound", format: str = "html"):
    if mode not in MODES:
        raise HTTPException(status_code=400, detail=f"mode must be one of {MODES}")

    store = _store()
    try:
        record = _get_record(store, akousma)

        if mode == "sound":
            payload = await _import_as_sound(store, record)
            if format == "json":
                return JSONResponse(payload)
            return HTMLResponse(_page_imported(record, payload))

        if mode == "prompt":
            contract = derive_prompt_contract(record, store=store)
            if format == "json":
                return JSONResponse(
                    {
                        "akousma_id": record["akousma_id"],
                        "prompt": contract["prompt"],
                        "handoff": contract,
                    }
                )
            return HTMLResponse(_page_prompt(record, contract))

        payload = _lineage_payload(store, record)
        if format == "json":
            return JSONResponse(payload)
        return HTMLResponse(_page_lineage(record, payload))
    except ValueError as exc:
        raise HTTPException(422, "Record cannot be used for this import") from exc
    finally:
        store.close()


async def _import_as_sound(store, record: dict[str, Any]) -> dict[str, Any]:
    path = resolve_audio_path(store, record)
    if path is None:
        raise HTTPException(
            status_code=409,
            detail="akousma record has no resolvable audio (audio.uri missing or file absent)",
        )

    try:
        size = path.stat().st_size
    except OSError as exc:
        raise HTTPException(status_code=409, detail="akousma audio cannot be read") from exc
    if size > settings.max_upload_bytes:
        raise HTTPException(status_code=413, detail="akousma audio exceeds the import size limit")
    lineage = record.get("lineage") if isinstance(record.get("lineage"), dict) else {}
    provenance = (
        record.get("provenance") if isinstance(record.get("provenance"), dict) else {}
    )
    source: dict[str, Any] = {
        "type": "imported",
        "kind": "akousma",
        "akousma_id": record["akousma_id"],
        "schema_version": record.get("schema_version"),
        "originating_app": provenance.get("originating_app"),
    }
    covenant = record.get("covenant")
    if isinstance(covenant, dict):
        # Covenant identity and attributed absence travel with the source. The
        # consent-scoped location block deliberately does not get duplicated.
        source["covenant"] = covenant
    metadata = {
        "prompt": derive_prompt(record),
        "output_name": record["akousma_id"].lower(),
        "tags": [
            str(tag)
            for tag in (record.get("tags") if isinstance(record.get("tags"), list) else [])
        ],
        "source_type": "imported",
        "source": source,
        "lineage": {
            "operation": "akousma-import",
            "akousma_id": record["akousma_id"],
            "parents": list(lineage.get("parent_akousma_ids") or []),
        },
    }
    upload = UploadFile(file=path.open("rb"), filename=path.name, size=size)
    try:
        result = await import_audio(file=upload, metadata=json.dumps(metadata))
    finally:
        await upload.close()

    extensions = record.get("extensions")
    if not isinstance(extensions, dict):
        extensions = {}
        record["extensions"] = extensions
    extensions["germ.import"] = {
        "job_id": result.job_id,
        "audio_files": result.audio_files,
        "imported_at": utc_now_iso(),
    }
    store.put(record)

    return {
        "akousma_id": record["akousma_id"],
        "job_id": result.job_id,
        "audio_files": result.audio_files,
        "metadata_files": result.metadata_files,
        "status": result.status,
    }


# ── JSON surface ───────────────────────────────────────────────────────────────


@router.get("/akousma/record/{akousma_id}")
def get_akousma_record(akousma_id: str) -> dict[str, Any]:
    store = _store()
    try:
        return _get_record(store, akousma_id)
    finally:
        store.close()


def _require_owner_auth(request: Request) -> None:
    token = os.getenv("GERM_AUTH_TOKEN", "")
    if not token.strip() or not hmac.compare_digest(
        request.headers.get("authorization", "").encode(), ("Bearer " + token).encode()
    ):
        raise HTTPException(401, "Owner authorization required")
    if request.headers.get("sec-fetch-site") not in {
        None,
        "none",
        "same-origin",
    } or request.headers.get("origin") not in {None, str(request.base_url).rstrip("/")}:
        raise HTTPException(403, "Owner origin required")


@router.get("/akousma/auditum/{akousma_id}")
def get_akousma_auditum(
    request: Request,
    akousma_id: str,
    projection: str = "redacted",
    include_audio: bool = False,
) -> Response:
    _require_owner_auth(request)
    if projection == "full" and (
        not request.client or request.client.host not in {"::1", "127.0.0.1"}
    ):
        raise HTTPException(403, "Full archives are local only")
    if (
        projection not in ("full", "thin", "redacted", "absent")
        or not re.fullmatch(r"[A-Za-z0-9_:-]{1,100}", akousma_id)
        or any(
            key not in {"projection", "include_audio"}
            or len(request.query_params.getlist(key)) != 1
            for key in request.query_params
        )
    ):
        raise HTTPException(400, "Invalid export parameters")
    store = _store()
    try:
        try:
            archive_bytes = export_generation_auditum(
                akousma_id,
                include_audio=include_audio,
                target_projection=projection,
                store=store,
                owner_authorized=True,
            )
        except PermissionError as exc:
            raise HTTPException(403, "Archive export is not authorized") from exc
        except KeyError as exc:
            raise HTTPException(404, "Generation not found") from exc
        except (auditum.AuditumError, ValueError) as exc:
            raise HTTPException(422, "Archive refused by policy or validation") from exc
        return Response(
            content=archive_bytes,
            media_type="application/vnd.auditum+zip",
            headers={
                "Content-Disposition": f'attachment; filename="{akousma_id}.auditum"',
                "Cache-Control": "private, no-store",
            },
        )
    finally:
        store.close()


def _parse_bool_flag(raw_value: Any, *, field_name: str) -> bool:
    if isinstance(raw_value, bool):
        return raw_value
    text = str(raw_value or "").strip().lower()
    if text in ("", "false", "0", "no"):
        return False
    if text in ("true", "1", "yes"):
        return True
    raise HTTPException(400, f"Invalid boolean value for {field_name}")


_RAW_AUDITUM_CONTENT_TYPES = frozenset(
    {
        "application/vnd.auditum+zip",
        "application/zip",
        "application/octet-stream",
        "application/json",
    }
)


async def _bounded_upload(request: Request, limit: int):
    """Count the entire request before spooling, including chunked multipart bodies."""
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise HTTPException(413, "Auditum upload exceeds the import size limit")
        yield chunk


@router.post("/akousma/auditum/import")
async def import_auditum_archive(request: Request) -> dict[str, Any]:
    _require_owner_auth(request)
    limit = min(settings.max_upload_bytes, MAX_PROMPT_ARCHIVE_BYTES)
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    filename_lower = ""
    member_files: list[bytes] = []

    if content_type == "multipart/form-data":
        # One manifest plus at most 128 exported Khipu encounters.
        parser = MultiPartParser(
            request.headers, _bounded_upload(request, limit), max_files=129, max_fields=2
        )
        try:
            form = await parser.parse()
        except MultiPartException as exc:
            raise HTTPException(400, "Invalid Auditum multipart upload") from exc
        try:
            upload = form.get("file")
            if not isinstance(upload, FormUpload) or len(form.getlist("file")) != 1:
                raise HTTPException(400, "Expected one multipart file field")
            if form.keys() - {"file", "member_files", "mode", "verify_signatures"}:
                raise HTTPException(400, "Unexpected multipart field")
            if any(len(form.getlist(key)) > 1 for key in ("mode", "verify_signatures")):
                raise HTTPException(400, "Duplicate Auditum import option")
            mode = str(form.get("mode", "prompt") or "prompt").strip()
            verify_signatures = _parse_bool_flag(
                form.get("verify_signatures", "false"), field_name="verify_signatures"
            )
            filename_lower = (upload.filename or "").lower()
            raw = await upload.read()
            for part in form.getlist("member_files"):
                if not isinstance(part, FormUpload) or not part.size:
                    raise HTTPException(400, "Expected a nonempty member archive")
                member_files.append(await part.read())
        finally:
            await form.close()
    elif content_type in _RAW_AUDITUM_CONTENT_TYPES:
        mode = str(request.query_params.get("mode", "prompt") or "prompt").strip()
        verify_signatures = _parse_bool_flag(
            request.query_params.get("verify_signatures", "false"),
            field_name="verify_signatures",
        )
        raw = b"".join([chunk async for chunk in _bounded_upload(request, limit)])
    else:
        raise HTTPException(
            415,
            "Expected multipart/form-data or raw .auditum / application/json body",
        )

    if mode not in ("prompt", "sound", "both"):
        raise HTTPException(400, "mode must be one of ('prompt', 'sound', 'both')")
    if not raw:
        raise HTTPException(400, "Auditum upload is empty")

    is_collection = (
        content_type == "application/json"
        or filename_lower.endswith(".json")
        or raw.lstrip()[:1] == b"{"
    )
    if member_files and not is_collection:
        raise HTTPException(400, "Member archives require a collection")

    store = _store()
    try:
        if is_collection:
            if mode != "prompt":
                raise HTTPException(
                    400,
                    "auditum.collection/1 documents carry no embedded audio; use mode=prompt",
                )
            try:
                member_archives = index_collection_member_archives(
                    member_files, verify_signatures=verify_signatures
                )
                contract = derive_prompt_contract_from_collection_bytes(
                    raw,
                    verify_signatures=verify_signatures,
                    member_archives=member_archives,
                    store=store,
                )
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            gen_ctx = contract.get("generation_context") or {}
            src = contract.get("source") or {}
            return {
                "kind": "collection",
                "mode": "prompt",
                "collection_id": src.get("collection_id"),
                "collection_kind": src.get("collection_kind"),
                "missing_member_policy": src.get("missing_member_policy"),
                "collection_sha256": src.get("collection_sha256"),
                "source_genesis_ids": src.get("source_genesis_ids") or [],
                "profiles": src.get("profiles") or [],
                "policy_conformance": gen_ctx.get("policy_conformance"),
                "media_statuses": [],
                "audio_authorized": False,
                "audio_auth_reason": "Collections carry no embedded audio",
                "mode_frames": gen_ctx.get("mode_frames") or [],
                "orientation_sha256s": gen_ctx.get("orientation_sha256s") or [],
                "tiers": gen_ctx.get("tiers") or [],
                "disputes": gen_ctx.get("disputes") or [],
                "absences": gen_ctx.get("absences") or [],
                "coded_silence_cues": gen_ctx.get("coded_silence_cues") or [],
                "prompt_contract": contract,
                "import_result": None,
            }

        try:
            info, media_bundle = import_auditum_bytes(
                raw,
                include_media=(mode != "prompt"),
                verify_signatures=verify_signatures,
                store=store,
                max_bytes=limit,
            )
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

        if mode == "prompt":
            return {**info, "mode": "prompt", "import_result": None}

        assert media_bundle is not None
        media_bytes, media_filename, media_meta = media_bundle
        genesis_id = media_meta["genesis_id"]
        contract = info.get("prompt_contract") if isinstance(info.get("prompt_contract"), dict) else {}
        source_payload: dict[str, Any] = {
            "type": "imported",
            "kind": "auditum",
            "genesis_id": genesis_id,
            "source_genesis_ids": [genesis_id],
            "archive_sha256": media_meta.get("archive_sha256"),
            "media_id": media_meta.get("media_id"),
            "media_sha256": media_meta.get("media_sha256"),
        }
        covenant = contract.get("covenant")
        if isinstance(covenant, dict) and covenant:
            source_payload["covenant"] = covenant
        metadata = {
            "prompt": str(contract.get("prompt") or "") if mode == "both" else "",
            "output_name": f"auditum_{genesis_id.removeprefix('sha256:')[:16]}",
            "source_type": "imported",
            "source": source_payload,
            "lineage": {
                "operation": "auditum-import",
                "source_genesis_ids": [genesis_id],
            },
        }
        media_upload = UploadFile(
            file=io.BytesIO(media_bytes),
            filename=media_filename,
            size=len(media_bytes),
        )
        try:
            result = await import_audio(file=media_upload, metadata=json.dumps(metadata))
        finally:
            await media_upload.close()
        return {
            **info,
            "mode": mode,
            "prompt_contract": contract if mode == "both" else None,
            "import_result": {
                "job_id": result.job_id,
                "audio_files": result.audio_files,
                "metadata_files": result.metadata_files,
                "status": result.status,
            },
        }
    finally:
        store.close()


def _lineage_payload(store, record: dict[str, Any]) -> dict[str, Any]:
    akousma_id = record["akousma_id"]
    parents = [store.get(pid) or {"akousma_id": pid} for pid in store.parents(akousma_id)]
    children = [store.get(cid) or {"akousma_id": cid} for cid in store.children(akousma_id)]
    related = []
    for relation in store.related(akousma_id):
        related_record = store.get(relation["akousma_id"])
        related.append(
            {
                **relation,
                "record": related_record or {"akousma_id": relation["akousma_id"]},
                "missing": related_record is None,
            }
        )
    return {
        "record": record,
        "parents": parents,
        "children": children,
        "related": related,
        "ancestor_ids": store.ancestors(akousma_id),
    }


@router.get("/akousma/lineage/{akousma_id}")
def get_akousma_lineage(akousma_id: str) -> dict[str, Any]:
    store = _store()
    try:
        return _lineage_payload(store, _get_record(store, akousma_id))
    finally:
        store.close()


class GenerationAkousmaRequest(JSONRequestModel):
    audio_path: str = Field(min_length=1, max_length=4096)
    prompt: str = Field(default="", max_length=10_000)
    model: str = Field(default="", max_length=500)
    operation: str = Field(default="generate", min_length=1, max_length=200)
    params: dict[str, Any] = Field(default_factory=dict)
    parent_akousma_ids: list[str] = Field(default_factory=list, max_length=64)
    source_genesis_ids: list[str] = Field(default_factory=list, max_length=64)
    allow_foreign_parents: bool = False
    relations: list[dict[str, Any]] = Field(default_factory=list, max_length=128)
    listening: dict[str, Any] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list, max_length=128)
    summary: str = Field(default="", max_length=500)
    session_id: str = Field(default="", max_length=256)
    germ_lineage: dict[str, Any] = Field(default_factory=dict)
    covenant: dict[str, Any] = Field(default_factory=dict)
    consent_status: Literal["owned", "licensed", "public_domain", "unknown", "restricted"] | None = None


@router.post("/akousma/generation")
def write_generation_akousma(request: GenerationAkousmaRequest) -> dict[str, Any]:
    store = _store()
    try:
        if not request.source_genesis_ids and not request.allow_foreign_parents:
            for pid in request.parent_akousma_ids:
                _get_record(store, pid)
        try:
            audio_path = storage.resolve_existing_input_audio_path(
                request.audio_path,
                label="akousma generation audio",
            )
            record = record_generation(
                audio_path=audio_path,
                prompt=request.prompt,
                model=request.model,
                operation=request.operation,
                params=request.params,
                parent_akousma_ids=request.parent_akousma_ids,
                source_genesis_ids=request.source_genesis_ids or None,
                allow_foreign_parents=request.allow_foreign_parents,
                relations=request.relations,
                listening=request.listening,
                tags=request.tags,
                summary=request.summary or None,
                session_id=request.session_id or None,
                germ_lineage=request.germ_lineage or None,
                covenant=request.covenant or None,
                consent_status=request.consent_status,
                store=store,
            )
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=400, detail=f"audio_path does not exist: {exc}"
            ) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"akousma_id": record["akousma_id"], "record": record}
    finally:
        store.close()


# ── Minimal self-contained pages (germ-adjacent, no dashboard surgery) ─────────

_PAGE_CSS = """
:root { color-scheme: dark; }
body { margin: 0; padding: 40px 20px; background: #101210; color: #d8e0d4;
       font: 14px/1.6 -apple-system, "SF Mono", Menlo, monospace; display: flex; justify-content: center; }
main { max-width: 720px; width: 100%; }
h1 { font-size: 18px; margin: 0 0 4px; color: #eef3ea; }
.eyebrow { font-size: 11px; letter-spacing: .08em; text-transform: uppercase; color: #7d8a76; }
.card { background: #161a15; border: 1px solid #2a2f27; border-radius: 6px; padding: 16px 18px; margin: 14px 0; }
.k { color: #7d8a76; font-size: 11px; text-transform: uppercase; letter-spacing: .06em; }
.v { color: #cfd8c9; word-break: break-word; }
a { color: #9fd48a; text-decoration: none; } a:hover { text-decoration: underline; }
textarea { width: 100%; min-height: 90px; background: #0c0e0b; color: #d8e0d4; border: 1px solid #2a2f27;
           border-radius: 4px; padding: 10px; font: inherit; box-sizing: border-box; }
.row { display: flex; gap: 14px; flex-wrap: wrap; margin-top: 10px; }
button { background: #223321; color: #cfe8c2; border: 1px solid #3d5438; border-radius: 4px;
         padding: 7px 14px; font: inherit; cursor: pointer; }
button:hover { background: #2b402a; }
pre { white-space: pre-wrap; word-break: break-word; background: #0c0e0b; border: 1px solid #2a2f27;
      border-radius: 4px; padding: 10px; font-size: 12px; }
ul { padding-left: 18px; } li { margin: 4px 0; }
"""


def _shell(title: str, body: str) -> str:
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        f"<meta name='viewport' content='width=device-width, initial-scale=1'><title>{html.escape(title)}</title>"
        f"<style>{_PAGE_CSS}</style></head><body><main>"
        f"<div class='eyebrow'>germ · akousma bridge</div>{body}</main></body></html>"
    )


def _record_summary_html(record: dict[str, Any]) -> str:
    prov = record.get("provenance") or {}
    listening = record.get("listening") or {}
    songid = (record.get("extensions") or {}).get("songid") or {}
    rows = [
        ("akousma", record.get("akousma_id", "")),
        (
            "origin",
            f"{prov.get('originating_app', '?')} · {prov.get('origin', '?')} · {prov.get('source_type', '?')}",
        ),
        ("created", record.get("created_at", "")),
        ("tags", ", ".join(str(t) for t in record.get("tags") or []) or "—"),
    ]
    if songid.get("matched"):
        rows.append(("song id", f"{songid.get('title', '?')} — {songid.get('artist', '?')}"))
    cells = "".join(
        f"<div><span class='k'>{html.escape(k)}</span><br><span class='v'>{html.escape(str(v))}</span></div>"
        for k, v in rows
    )
    listening_html = (
        f"<pre>{html.escape(json.dumps(listening, indent=2, ensure_ascii=False))}</pre>"
        if listening
        else ""
    )
    covenant_html = _covenant_summary_html(record)
    return f"<div class='card'><div class='row'>{cells}</div>{listening_html}</div>{covenant_html}"


def _covenant_summary_html(record: dict[str, Any]) -> str:
    covenant = record.get("covenant")
    if not isinstance(covenant, dict) or not covenant.get("id"):
        return ""
    withheld = covenant.get("withheld") or []
    absences = []
    for item in withheld:
        if not isinstance(item, dict) or not item.get("subject"):
            continue
        count = item.get("count")
        suffix = f" × {count}" if isinstance(count, int) else ""
        absences.append(f"{item['subject']}{suffix}")
    rows = [
        f"<span class='k'>listening covenant</span><br><span class='v'>{html.escape(str(covenant['id']))}</span>"
    ]
    if covenant.get("contract"):
        rows.append(
            f"<br><span class='k'>contract</span> <span class='v'>{html.escape(str(covenant['contract']))}</span>"
        )
    if absences:
        rows.append(
            "<br><span class='k'>withheld under its rules</span> "
            f"<span class='v'>{html.escape(', '.join(absences))}</span>"
        )
    return f"<div class='card'>{''.join(rows)}</div>"


def _page_imported(record: dict[str, Any], payload: dict[str, Any]) -> str:
    files = "".join(f"<li class='v'>{html.escape(f)}</li>" for f in payload.get("audio_files", []))
    body = (
        f"<h1>opened as sound</h1>{_record_summary_html(record)}"
        f"<div class='card'><span class='k'>imported into germ</span><ul>{files}</ul>"
        f"<span class='k'>job</span> <span class='v'>{html.escape(payload.get('job_id', ''))}</span></div>"
        f"<div class='row'><a href='/dashboard'>open the germ dashboard →</a>"
        f"<a href='/import?akousma={html.escape(record['akousma_id'])}&mode=lineage'>explore lineage →</a></div>"
    )
    return _shell("germ — opened as sound", body)


def _page_prompt(record: dict[str, Any], contract: dict[str, Any]) -> str:
    prompt = str(contract.get("prompt") or "")
    contract_json = json.dumps(contract, ensure_ascii=False).replace("<", "\\u003c")
    body = (
        f"<h1>opened as prompt</h1>{_record_summary_html(record)}"
        f"<div class='card'><span class='k'>editable generation prompt (from Oída's listening result)</span>"
        f"<textarea id='p'>{html.escape(prompt)}</textarea>"
        f"<script id='handoff' type='application/json'>{contract_json}</script>"
        "<div class='row'><button onclick=\"const h=JSON.parse(document.getElementById('handoff').textContent);"
        "h.prompt=document.getElementById('p').value;"
        "localStorage.setItem('germ.akousma.prompt-handoff',JSON.stringify(h));"
        "window.location='/dashboard?tab=chamber'\">cultivate in germ</button>"
        "<button onclick=\"navigator.clipboard.writeText(document.getElementById('p').value);"
        "this.textContent='copied'\">copy</button></div></div>"
        f"<div class='row'><a href='/import?akousma={html.escape(record['akousma_id'])}&mode=sound'>also open as sound →</a>"
        f"<a href='/import?akousma={html.escape(record['akousma_id'])}&mode=lineage'>explore lineage →</a></div>"
    )
    return _shell("germ — opened as prompt", body)


def _lineage_list(title: str, records: list[dict[str, Any]]) -> str:
    if not records:
        return f"<div class='card'><span class='k'>{html.escape(title)}</span><br><span class='v'>—</span></div>"
    items = "".join(
        f"<li><a href='/import?akousma={html.escape(r.get('akousma_id', ''))}&mode=lineage'>"
        f"{html.escape(r.get('akousma_id', ''))}</a>"
        f" <span class='k'>{html.escape(((r.get('provenance') or {}).get('originating_app') or '?'))}"
        f" · {html.escape(((r.get('lineage') or {}).get('operation') or ''))}</span></li>"
        for r in records
    )
    return f"<div class='card'><span class='k'>{html.escape(title)}</span><ul>{items}</ul></div>"


def _relation_list(relations: list[dict[str, Any]]) -> str:
    if not relations:
        return (
            "<div class='card'><span class='k'>kinship (0)</span><br><span class='v'>—</span></div>"
        )
    items = []
    for relation in relations:
        record = relation.get("record") or {}
        relation_id = str(record.get("akousma_id") or relation.get("akousma_id") or "")
        relation_type = str(relation.get("type") or "other")
        direction = str(relation.get("direction") or "")
        missing = " · missing record" if relation.get("missing") else ""
        items.append(
            f"<li><a href='/import?akousma={html.escape(relation_id)}&mode=lineage'>"
            f"{html.escape(relation_id)}</a> <span class='k'>"
            f"{html.escape(relation_type)} · {html.escape(direction + missing)}</span></li>"
        )
    return (
        f"<div class='card'><span class='k'>kinship ({len(relations)})</span>"
        f"<ul>{''.join(items)}</ul></div>"
    )


def _page_lineage(record: dict[str, Any], payload: dict[str, Any]) -> str:
    lineage = record.get("lineage") or {}
    op = " · ".join(
        str(v) for v in (lineage.get("operation"), lineage.get("model"), lineage.get("prompt")) if v
    )
    body = (
        f"<h1>lineage explorer</h1>{_record_summary_html(record)}"
        + (
            f"<div class='card'><span class='k'>this sound came from</span><br><span class='v'>{html.escape(op)}</span></div>"
            if op
            else ""
        )
        + _lineage_list(f"parents ({len(payload['parents'])})", payload["parents"])
        + _lineage_list(f"children ({len(payload['children'])})", payload["children"])
        + _relation_list(payload["related"])
        + f"<div class='card'><span class='k'>ancestors</span><br><span class='v'>{len(payload['ancestor_ids'])} in chain</span></div>"
        f"<div class='row'>"
        f"<a href='/import?akousma={html.escape(record['akousma_id'])}&mode=sound'>open as sound →</a>"
        f"<a href='/import?akousma={html.escape(record['akousma_id'])}&mode=prompt'>open as prompt →</a>"
        f"<a href='{html.escape(_oida_url())}'>listen with oída →</a>"
        f"<a href='{html.escape(_akousmata_url())}'>open in akousmata →</a>"
        f"<a href='/dashboard'>germ dashboard →</a></div>"
    )
    return _shell("germ — lineage explorer", body)


@router.get('/akousma/derivation/templates')
def derivation_templates():
    from server.derivation import catalog
    return catalog()


@router.post('/akousma/derivation/plan')
def plan_derivation(body: dict[str, Any]):
    from server.derivation import build
    store = _store()
    try:
        return build(store, body)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    finally:
        store.close()


@router.post('/akousma/derivation/generate')
def generate_from_records(body: dict[str, Any]):
    from server.generation_workflow import execute
    try:
        return execute(body)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/akousma/generation/decision")
def retain_generation_decision(body: dict) -> dict:
    from server.generation_decisions import retain

    try:
        return retain(body)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/akousma/agent-sounds")
def export_agent_sounds(body: dict):
    from server.agent_sounds import package
    try:
        if set(body) != {"metadata_files", "recipient_requirements"}:
            raise ValueError("Expected metadata_files and recipient_requirements")
        return package(**body)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
