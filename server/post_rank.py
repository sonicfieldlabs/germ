"""Optional local score receipts. Never reorder takes or infer listening claims."""

import base64
from concurrent.futures import ThreadPoolExecutor
import logging
from hashlib import file_digest, sha256
from io import BytesIO
import math
import os
from pathlib import Path
import threading
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import soundfile as sf


def _score(path, prompt, mock, cancelled):
    from server.listener import _oida_workspace_headers, settings

    url = urlsplit(settings.oida_url)
    if (
        url.hostname not in {"127.0.0.1", "localhost", "::1"}
        or url.scheme != "http"
        or url.username
    ):
        raise ValueError("Scoring requires a loopback owner")
    with sf.SoundFile(path) as stream:
        if stream.channels > 8 or stream.samplerate > 192000:
            raise ValueError("Audio format exceeds scoring bounds")
        excerpt = stream.read(10 * stream.samplerate, dtype="float32", always_2d=True)
        buffer = BytesIO()
        sf.write(buffer, excerpt, stream.samplerate, format="WAV", subtype="FLOAT")
        if buffer.tell() > 4_500_000:
            raise ValueError("Excerpt exceeds local analysis limit")
    audio = buffer.getvalue()
    operation = uuid4().hex
    body = dict(
        wav_base64=base64.b64encode(audio).decode("ascii"),
        source_type="generated",
        operation_id=operation,
        model_id="mock" if mock else None,
        prompt=prompt[:500] or None,
    )
    headers = _oida_workspace_headers()
    if token := os.getenv("GERM_OIDA_AUTH_TOKEN"):
        headers["Authorization"] = "Bearer " + token
    with httpx.Client(
        base_url=settings.oida_url, headers=headers, timeout=210, trust_env=False
    ) as client:
        done = threading.Event()

        def interrupt():
            while not done.wait(0.1):
                if cancelled.is_set():
                    try:
                        client.post(f"/operations/{operation}/cancel", timeout=2)
                    except httpx.HTTPError:
                        pass
                    return

        if cancelled is not None:
            watcher = threading.Thread(target=interrupt, daemon=True)
            watcher.start()
        try:
            response = client.post("/judge/aesthetics", json=body)
            response.raise_for_status()
            receipt = response.json()
        finally:
            done.set()
            if cancelled is not None:
                watcher.join()
    if receipt.get("outcome") in {"withheld", "refused"}:
        return {"status": "withheld"}
    if receipt["source_sha256"] != sha256(audio).hexdigest() or receipt["mock"] is not mock:
        raise ValueError("Mismatched scoring receipt")
    if not receipt["scores"]:
        return {"status": "undetermined", "mock": mock}
    scores = {k: float(receipt["scores"][0][k]) for k in ("PQ", "PC", "CE", "CU")}
    similarity = receipt.get("prompt_similarity", {})
    if "cosine" in similarity:
        scores["prompt_cosine"] = float(similarity["cosine"])
    if not all(math.isfinite(x) for x in scores.values()):
        raise ValueError("Invalid score")
    return dict(
        status="complete" if not prompt or "cosine" in similarity else "partial",
        scores=scores,
        mock=mock,
        model_id=receipt["model_id"],
        revision=receipt.get("revision"),
        space=similarity.get("space"),
        excerpt_sha256=receipt["source_sha256"],
        start_seconds=0,
        end_seconds=receipt["duration_seconds"],
        prompt_truncated=len(prompt) > 500,
    )


def annotate(request, result, cancelled=None):
    from server.listener import _resolve_audio_path
    from server.memory_policy import validate_conditioning

    receipts = []
    for index, name in enumerate(result.audio_files):
        row = dict(
            candidate=index,
            authoritative=False,
            status="unavailable",
            mock=request.provider == "mock",
        )
        if cancelled is not None and cancelled.is_set():
            row["status"] = "cancelled"
        else:
            try:
                validate_conditioning(request)
                path = Path(_resolve_audio_path(name))
                with path.open("rb") as handle:
                    row["asset_sha256"] = file_digest(handle, "sha256").hexdigest()
                values = _score(path, request.prompt, request.provider == "mock", cancelled)
                validate_conditioning(request)
                with path.open("rb") as handle:
                    if (cancelled is None or not cancelled.is_set()) and file_digest(
                        handle, "sha256"
                    ).hexdigest() == row["asset_sha256"]:
                        row.update(values)
            except Exception:
                # A disconnected judge must never turn an already saved render into a failed job.
                row["status"] = "unavailable"
        if cancelled is not None and cancelled.is_set():
            row.update(status="cancelled")
            row.pop("scores", None)
        receipts.append(row)
    return receipts


_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="germ-ranking")
_lock = threading.Lock()
_active: dict[str, threading.Event] = {}


def cancel(job_id):
    with _lock:
        if event := _active.get(job_id):
            event.set()
            return True
        return False


def cancel_all():
    with _lock:
        for event in _active.values():
            event.set()


def _finish(storage, job_id, state, scores):
    storage.update_job(
        job_id, metrics={"ranking": state, "candidate_scores": scores, "receipt_ready": False}
    )
    storage.write_job_receipt(job_id)
    return scores


def _rank(storage, request, result, event):
    job_id = result.job_id
    try:
        storage.update_job(job_id, metrics={"ranking": "running"})
        scores = annotate(request, result, event)
        state = (
            "complete"
            if scores and all(row["status"] == "complete" for row in scores)
            else "partial"
        )
        if not any(row.get("scores") for row in scores):
            state = "unavailable"
    except Exception:
        state, scores = "unavailable", []
    finally:
        with _lock:
            _active.pop(job_id, None)
    return _finish(storage, job_id, "cancelled" if event.is_set() else state, scores)


def schedule(storage, request, completed, *, wait=False):
    """Run after the generation receipt. Sync callers may wait outside the render queue."""
    if completed.cancelled() or completed.exception() or completed.result().status != "done":
        return []
    from server.registry import job_runner

    result = completed.result()
    job_id = result.job_id
    try:
        job = storage.get_job(job_id)
        if not job or job.status != "done" or not job.metrics.get("receipt_ready"):
            return []
        with _lock:
            if not job_runner.status()["accepting"]:
                return _finish(storage, job_id, "cancelled", [])
            if len(_active) >= 8:
                return _finish(storage, job_id, "busy", [])
            event = _active[job_id] = threading.Event()
            try:
                storage.update_job(job_id, metrics={"ranking": "queued"})
                task = _pool.submit(_rank, storage, request, result, event)
            except Exception:
                _active.pop(job_id, None)
                raise
        return task.result() if wait else []
    except Exception:
        logging.getLogger(__name__).exception(
            "Could not persist optional post-ranking for %s", job_id
        )
        return []
