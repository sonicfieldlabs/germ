from __future__ import annotations

import asyncio
import sqlite3
import time

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import ValidationError

from server.generation import hosted
from server.job_runner import JobQueueFullError
from server.job_journal import JobConflict
from server.routes._utils import preflight_deployment, request_model_for_mode, run_provider_method_with_existing_job
from server.registry import job_runner, settings, storage
from server.security import is_allowed_origin
from server.schemas import JobStatus, JobSubmitRequest, JobSubmitResponse


router = APIRouter()

def validate_retained_context(context, metrics):
    from hashlib import sha256
    from server.memory_policy import validate_context
    binding = metrics.get("workspace_binding_sha256")
    if binding is not None and binding != sha256(storage.job_journal.binding.encode()).hexdigest():
        raise HTTPException(409, "Retained job belongs to another workspace generation")
    validate_context(context)


@router.post("/external/elevenlabs/review")
def review_hosted(intent: hosted.Intent):
    return hosted.review(intent,storage)


@router.get("/external/elevenlabs/status")
def hosted_status():
    origin = hosted.source()
    configured = bool(origin) and (origin!="keychain" or hosted.native("status") is not None)
    return dict(enabled=hosted.enabled(),source=origin,configured=configured,live_qualified=False,models=hosted.MODELS)


@router.get("/jobs/status")
def runner_status():
    return {**job_runner.status(), "journal": storage.job_journal.capacity()}


@router.get("/jobs/requests/{request_id}")
def lookup_request(request_id: str):
    import re
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", request_id):
        raise HTTPException(400, "Invalid retained generation request")
    from server.memory_policy import validate_context
    try:
        # A render's jobs carry its id and their index joined with "-" (see workspace render); the
        # "." form is kept for the lookup only, since the job contract never admitted it.
        rows = [
            storage.job_journal.lookup_request(request_id),
            *[
                storage.job_journal.lookup_request(request_id + sep + str(i))
                for sep in ("-", ".")
                for i in range(4)
                if len(request_id) + len(sep) + 1 <= 100
            ],
        ]
    except JobConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    jobs = []
    for row in rows:
        if row:
            validate_context(row.get("request", {}).get("generation_context") or {})
            jobs.append({key: row.get(key) for key in ("job_id", "status", "mode", "provider", "model", "metrics")})
    if not jobs:
        raise HTTPException(404, "No retained admission for this request; execution remains unknown")
    return dict(request_id=request_id, jobs=jobs, automatic_replay=False)


@router.post("/jobs/submit", response_model=JobSubmitResponse)
def submit_job(request: JobSubmitRequest) -> JobSubmitResponse:
    try:
        request_model, method_name = request_model_for_mode(request.mode, request.request)
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail=exc.errors(include_context=False, include_input=False),
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if request_model.provider=="elevenlabs":
        if request.mode!="text-to-audio" or not request.request_id or "request_id" in request.request:
            raise HTTPException(422,"Hosted jobs need a single explicit request ID and prompt")
        try:
            intent=hosted.Intent(**request.request,request_id=request.request_id)
        except ValidationError as exc:
            raise HTTPException(422,"Invalid hosted payload") from exc
        if hosted.retained(storage,request.request_id):
            raise HTTPException(409,"Retained request. Use the request status endpoint.")
        request_model._hosted=(intent,hosted.consume(intent))
        request_data=intent.model_dump()
    else:
        preflight_deployment(request_model)
        request_data = request_model.model_dump(exclude={"job_id"})
    try:
        job_id, created = storage.admit_job(request.mode, request_data, request_id=request.request_id)
    except JobConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise HTTPException(503, "Durable job admission unavailable") from exc
    if not created:
        retained = storage.get_job(job_id)
        validate_retained_context(retained.request.get("generation_context") or {}, retained.metrics)
        return JobSubmitResponse(job_id=job_id, status=retained.status, mode=request.mode, provider=retained.provider, model=retained.model, status_url=f"/jobs/{job_id}", events_url=f"/jobs/{job_id}/events")
    try:
        future = job_runner.submit(
            job_id,
            run_provider_method_with_existing_job,
            request_model,
            job_id=job_id,
            mode=request.mode,
            method_name=method_name,
        )
        if getattr(request_model, "post_rank", False):
            from server.post_rank import schedule
            future.add_done_callback(lambda done: schedule(storage, request_model, done))
    except JobQueueFullError as exc:
        storage.update_job(job_id, status="error", error=str(exc), metrics={"execution_state": "not_admitted"})
        storage.write_job_receipt(job_id)
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except RuntimeError as exc:
        storage.update_job(job_id, status="error", error=str(exc), metrics={"execution_state": "not_admitted"})
        storage.write_job_receipt(job_id)
        raise HTTPException(status_code=503, detail="background job runner is unavailable") from exc
    return JobSubmitResponse(
        job_id=job_id,
        status="queued",
        mode=request.mode,
        provider=request_data.get("provider"),
        model=request_data.get("model"),
        status_url=f"/jobs/{job_id}",
        events_url=f"/jobs/{job_id}/events",
    )


@router.get("/jobs/{job_id}", response_model=JobStatus)
def get_job(job_id: str) -> JobStatus:
    job = storage.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"job not found: {job_id}")
    validate_retained_context(job.request.get("generation_context") or {}, job.metrics)
    return job


@router.get("/jobs/{job_id}/ranking")
def ranking(job_id: str):
    job = get_job(job_id)
    return {"status": job.metrics.get("ranking", "not_scheduled"),
            "candidate_scores": job.metrics.get("candidate_scores", [])}


@router.post("/jobs/{job_id}/ranking/cancel")
def cancel_ranking(job_id: str):
    from server.post_rank import cancel

    get_job(job_id)
    return {"accepted": cancel(job_id)}


@router.get("/jobs/{job_id}/receipt")
def job_receipt(job_id: str):
    try:
        value = storage.read_job_receipt(job_id)
        validate_retained_context(value.get("memory_conditioning") or {}, value.get("metrics") or {})
        return value
    except FileNotFoundError as exc:
        raise HTTPException(404, "No retained lifecycle receipt") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/jobs/{job_id}/score")
def score(job_id: str):
    import json

    job = get_job(job_id)
    if (
        job.status != "done"
        or job.provider not in ("ace_music_flash", "yue2")
        or not job.metadata_files
    ):
        raise HTTPException(404, "Score unavailable")
    data = json.loads(storage.resolve_existing_metadata_path(job.metadata_files[0]).read_text())
    abc = data.get("generator", {}).get("abc")
    if not abc:
        raise HTTPException(404, "Score unavailable")
    return dict(abc=abc)


@router.post("/jobs/{job_id}/keep")
def keep_partial(job_id: str):
    job = get_job(job_id)
    if job.provider != "ace_music_flash" or job.status not in ("running", "queued"):
        raise HTTPException(409, "Choose an active Flash job")
    storage.update_job(job_id, metrics={"keep_partial": True})
    return {"job_id": job_id, "status": "stopping"}


@router.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: str) -> dict[str, str | bool]:
    result = job_runner.cancel(job_id)
    if result["status"] == "missing":
        raise HTTPException(status_code=404, detail=f"job not found: {job_id}")
    return {"job_id": job_id, **result}


@router.websocket("/jobs/{job_id}/events")
async def job_events(websocket: WebSocket, job_id: str) -> None:
    if not is_allowed_origin(
        websocket.headers.get("origin"),
        websocket.headers.get("host"),
        settings.allowed_hosts,
    ):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    storage.add_job_listener(job_id)
    last_signature: tuple[str, str] | None = None
    deadline = time.monotonic() + max(60.0, settings.provider_timeout_seconds + 300.0)
    try:
        while True:
            job = storage.get_job(job_id)
            if job is None:
                await websocket.send_json(
                    {
                        "job_id": job_id,
                        "status": "error",
                        "error": f"job not found: {job_id}",
                    }
                )
                return

            payload = job.model_dump()
            try:
                validate_retained_context(job.request.get("generation_context") or {}, job.metrics)
            except HTTPException:
                await websocket.send_json({"job_id": job_id, "status": "withheld_or_unavailable"})
                return
            signature = (payload["status"], payload["updated_at"])
            if signature != last_signature:
                await websocket.send_json(payload)
                last_signature = signature
            execution_state = payload.get("metrics", {}).get("execution_state")
            terminal = payload["status"] in {"done", "error", "cancelled"}
            if terminal and execution_state not in {"admitted", "running", "cancellation_requested"} and (execution_state != "settled" or payload.get("metrics", {}).get("receipt_ready")):
                return
            if time.monotonic() >= deadline:
                await websocket.send_json(
                    {**payload, "error": "job events stream timed out"}
                )
                return
            await asyncio.sleep(1.0)
    except WebSocketDisconnect:
        return
    finally:
        storage.remove_job_listener(job_id)
