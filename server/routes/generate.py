from __future__ import annotations

from fastapi import APIRouter

from server.routes._utils import run_provider_method
from server.schemas import GenerateRequest, GenerationResult


router = APIRouter()


@router.post("/generate", response_model=GenerationResult)
def generate(request: GenerateRequest) -> GenerationResult:
    if request.provider == "elevenlabs":
        from server.routes.jobs import submit_job, storage
        from server.schemas import JobSubmitRequest
        import time

        fields = dict(
            provider=request.provider,
            model=request.model,
            prompt=request.prompt,
            duration=request.duration,
        )
        if request.output_format is not None:
            fields["output_format"] = request.output_format
        ticket = submit_job(
            JobSubmitRequest(mode="text-to-audio", request_id=request.request_id, request=fields)
        )
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            job = storage.get_job(ticket.job_id)
            if job.metrics.get("receipt_ready"):
                break
            time.sleep(0.1)
        return GenerationResult(
            job_id=job.job_id,
            status=job.status,
            provider=job.provider,
            model=job.model,
            audio_files=job.audio_files,
            metadata_files=job.metadata_files,
            error=job.error,
            mode=job.mode,
        )
    return run_provider_method(request, "text-to-audio", "generate")
