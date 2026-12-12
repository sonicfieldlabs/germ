"""Owner processing. A group becomes visible with one directory rename."""

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Literal
import zipfile

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from akousma.residency import ResidentPool
from akousma.resource_admission import heavy_lease
from server.masa_bridge import build_generation_record
from server.processing_adapter import check_cancel, Cancelled, digest, file_digest, validate
from server.registry import storage, settings
from server.storage import utc_now_iso
from server.memory_policy import validate_context

router = APIRouter()
WORKER = Path(__file__).with_name("harvest_worker.py")
MODELS = {
    "harvest": [
        "sam-audio-small",
        "sam-audio-base",
        "sam-audio-large",
        "sam-audio-small-tv",
        "sam-audio-base-tv",
        "sam-audio-large-tv",
    ],
    "stems": ["bs-roformer", "mel-band-roformer", "htdemucs", "htdemucs_6s"],
    "enhance": [
        "MossFormer2_SE_48K",
        "MossFormer2_SR_48K",
        "MossFormer2_SS_16K",
        "MossFormer2_SS_8K",
    ],
}
guard = threading.RLock()
active = {}
active_receipts = {}
pool = ResidentPool("germ")
Id = Literal["harvest", "stems", "enhance"]


class Processing(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    request_id: str = Field(pattern="^[a-zA-Z0-9_-]{1,72}$")
    model: str = "mock"
    source: str | None = None
    wav_base64: str | None = Field(default=None, max_length=32 * 1024**2)
    sha256: str = Field(pattern="^[a-f0-9]{64}$")
    grant: Literal["derive-and-retain"]
    source_key: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")
    expected_revision: str | None = Field(default=None, min_length=1, max_length=256)
    start: float = Field(default=0, ge=0)
    seconds: float = Field(gt=0, le=60)
    prompt: str = Field(default="", max_length=256)
    anchors: list[tuple[Literal["+", "-"], float, float]] = Field(
        default_factory=list, max_length=24
    )
    judge: bool = False
    candidates: int = Field(default=1, ge=1, le=4)
    predict_spans: bool = False
    count: Literal[2, 4, 6] = 2
    visual: str | None = None
    visual_grant: Literal["aligned-mask"] | None = None

    @model_validator(mode="after")
    def bounds(self):
        if bool(self.source) == bool(self.wav_base64):
            raise ValueError("Choose one source")
        if any(not 0 <= a < b <= self.seconds for _, a, b in self.anchors):
            raise ValueError("Anchor outside selected interval")
        if self.visual and (
            self.visual_grant is None or not re.fullmatch("[a-f0-9]{64}", self.visual)
        ):
            raise ValueError("Explicit grant and aligned mask digest required")
        if re.search(r"(?:/Users/|/home/|https?://|Bearer |hf_[a-zA-Z0-9]{10})", self.prompt):
            raise ValueError("Use a sound description")
        return self


def deployment(operation, model):
    if model == "mock":
        return {"revision": "fixture-v1", "est_ram_gb": 1}
    config_path = os.getenv("GERM_PROCESSING_CONFIG")
    if model not in MODELS[operation] or not config_path:
        raise ValueError("Unprovisioned model")
    entry = json.loads(Path(config_path).read_text())[model]
    files = entry["files"]
    required = [
        WORKER,
        Path(__file__),
        Path(entry["python"]).resolve(),
        Path(entry["environment_lock"]),
        Path(entry["checkpoint"]),
        Path(entry["evaluation"]),
    ]
    if entry.get("judge"):
        required.append(Path(entry["judge"]))
    if (
        not entry["license"]
        or type(entry["commercial_ok"]) is not bool
        or type(entry["gated_hf"]) is not bool
        or entry["runtime_backend"] not in ("mps", "cuda", "cpu", "onnx")
        or not 0 < entry["min_ram_gb"] <= entry["est_ram_gb"] <= 24
        or not entry["revision"]
        or not os.access(entry["python"], os.X_OK)
        or any(str(p) not in files for p in required)
        or not files
    ):
        raise ValueError("Incomplete deployment")
    if (entry["gated_hf"] or operation == "harvest") and not entry.get("grant"):
        raise ValueError("Model access grant missing")
    if (
        not entry["commercial_ok"]
        and os.getenv("GERM_RESEARCH_PROFILE") != "noncommercial_research"
    ):
        raise ValueError("Enable noncommercial research explicitly")
    if "large" in model and os.getenv("GERM_HIGH_MEMORY") != "1":
        raise ValueError("Large profile disabled")
    report = json.loads(Path(entry["evaluation"]).read_text())
    if (
        any(
            report.get(k) != v
            for k, v in dict(
                model=model,
                revision=entry["revision"],
                status="passed",
                checkpoint_sha256=files[entry["checkpoint"]],
                worker_sha256=files[str(WORKER)],
                environment_sha256=files[entry["environment_lock"]],
            ).items()
        )
        or not 0 < report["peak_mib"] < 24576
    ):
        raise ValueError("No passing evaluation")
    labels = entry["labels"]
    if (
        not 1 <= len(labels) <= 6
        or len(set(labels)) != len(labels)
        or any(not re.fullmatch("[a-z0-9_-]{1,40}", label) for label in labels)
    ):
        raise ValueError("Invalid output mapping")
    if operation == "stems" and len(labels) != {"htdemucs": 4, "htdemucs_6s": 6}.get(model, 2):
        raise ValueError("Unqualified stem mapping")
    if operation == "harvest" and labels != ["target", "residual"]:
        raise ValueError("Both outputs required")
    if operation == "enhance":
        task = (
            "speech_enhancement"
            if "_SE_" in model
            else "speech_super_resolution"
            if "_SR_" in model
            else "speech_separation"
        )
        directory = Path(entry["checkpoint"]).parent
        marker = directory / "last_best_checkpoint"
        if str(marker) not in files or directory / marker.read_text().strip() != Path(
            entry["checkpoint"]
        ):
            raise ValueError("Unbound ClearVoice checkpoint")
        entry.update(task=task, rate=int(model.rsplit("_", 1)[1][:-1]) * 1000)
    for key in ("checkpoint", "judge"):
        if entry.get(key) and any(
            p.is_file() and str(p) not in files for p in Path(entry[key]).parent.rglob("*")
        ):
            raise ValueError("Model folder contains unbound files")
    for path, sha in files.items():
        if (
            not Path(path).is_absolute()
            or not re.fullmatch("[a-f0-9]{64}", sha)
            or not Path(path).is_file()
        ):
            raise ValueError("Missing artifact")
    return dict(entry, device=entry["runtime_backend"], model=model, report=report)


@router.get("/process/models")
def catalog():
    rows = []
    for op, names in MODELS.items():
        for model in ["mock", *names]:
            try:
                entry = deployment(op, model)
                rows.append(
                    dict(
                        operation=op,
                        model=model,
                        available=True,
                        revision=entry["revision"],
                        max_input_seconds=(entry.get("report") or {}).get("max_input_seconds", 60),
                        measured_peak_memory_mib=(entry.get("report") or {}).get("peak_mib"),
                        simulated=model == "mock",
                        labels=entry.get("labels"),
                        license=entry.get("license", "synthetic"),
                        commercial_ok=entry.get("commercial_ok", True),
                    )
                )
            except (OSError, ValueError, KeyError, TypeError):
                rows.append(dict(operation=op, model=model, available=False))
    return {"models": rows}


def check_source(path, req):
    if req.source_key:
        from server.routes.library import resolve_library_audio

        item, admitted = resolve_library_audio(req.source_key)
        if not req.source or admitted.resolve() != path.resolve():
            raise HTTPException(409, "Processing source no longer matches the selected sound")
        if (item.get("generation_receipt") or {}).get("profile") == "noncommercial_research":
            raise HTTPException(403, "Use Research instruments for restricted material")
        if item.get("retained_group") and item.get("sha256") and item["sha256"] != req.sha256:
            raise HTTPException(409, "Retained source digest changed")
    if path.stat().st_size > 256 * 1024**2 or file_digest(path) != req.sha256:
        raise HTTPException(409, "Source changed or exceeds input limit")
    if req.source and storage.is_within(path, settings.output_root):
        from server.routes.files import _resolve_metadata_companion

        _, metadata = _resolve_metadata_companion(path, None, require_explicit=False)
        validate_context((metadata or {}).get("generation_context") or {})
        if (metadata or {}).get("generation_context", {}):
            raise HTTPException(
                403, "Use a separately authorized export of a memory-conditioned source"
            )


def group_rss(pid):
    # Measure the worker and any decoder children in its private process group.
    table = subprocess.check_output(["ps", "-axo", "pgid=,rss="], timeout=3, text=True)
    return (
        sum(
            int(rss)
            for line in table.splitlines()
            if len(parts := line.split()) == 2
            for group, rss in [parts]
            if group == str(pid)
        )
        / 1024
    )


def run_worker(tmp, config, request, operation, cancel):
    from contextlib import ExitStack

    params = request.model_dump(exclude={"source", "wav_base64"})
    with ExitStack() as stack:
        if request.model != "mock":
            for path, sha in config["files"].items():
                check_cancel(cancel)
                with open(path, "rb") as handle:
                    if hashlib.file_digest(handle, "sha256").hexdigest() != sha:
                        raise ValueError("Artifact changed")
            stack.enter_context(
                heavy_lease(
                    "germ", request.model, timeout=120, checkpoint=lambda: check_cancel(cancel)
                )
            )
        stack.enter_context(
            pool.use(
                request.model, config["est_ram_gb"] * 1024, checkpoint=lambda: check_cancel(cancel)
            )
        )
        (tmp / "request.json").write_text(
            json.dumps(dict(config=config, request=params, operation=operation))
        )
        env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR") if k in os.environ}
        env.update(
            HF_HUB_OFFLINE="1",
            TRANSFORMERS_OFFLINE="1",
            PYTHONDONTWRITEBYTECODE="1",
            OMP_NUM_THREADS="2",
        )
        peak = 0
        next_sample = 0
        with subprocess.Popen(
            [config.get("python", sys.executable), str(WORKER)],
            env=env,
            cwd=tmp,
            start_new_session=True,
            stderr=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
        ) as child:
            deadline = time.monotonic() + 600
            try:
                while child.poll() is None:
                    if time.monotonic() >= next_sample:
                        peak = max(peak, group_rss(child.pid))
                        if peak >= 24576:
                            raise ValueError("Worker group exceeds budget")
                        next_sample = time.monotonic() + 0.25
                    if cancel.wait(0.05):
                        check_cancel(cancel)
                    if time.monotonic() > deadline:
                        raise ValueError("Processing timeout")
                if child.returncode:
                    raise ValueError("Processing worker failed")
            finally:
                if child.poll() is None:
                    try:
                        os.killpg(child.pid, signal.SIGTERM)
                        child.wait(2)
                    except subprocess.TimeoutExpired:
                        os.killpg(child.pid, signal.SIGKILL)
                        child.wait()
                    except ProcessLookupError:
                        child.wait()
        report = json.loads((tmp / "report.json").read_text())
        report["sampled_group_peak_mib"] = peak
        report["peak_mib"] = max(peak, report["peak_mib"])
        pool.observe(request.model, report["peak_mib"])
        if not 0 < report["peak_mib"] < 24576:
            raise ValueError("Processing memory budget exceeded")
        return report


def group_path(identifier):
    if not re.fullmatch("[a-zA-Z0-9_-]{1,72}", identifier):
        raise HTTPException(422, "Invalid group ID")
    destination = settings.output_root / "processing" / identifier
    if not storage.is_within(destination, settings.output_root) or destination.is_symlink():
        raise HTTPException(403, "Invalid result directory")
    return destination


def lifecycle_path(identifier: str) -> Path:
    # Keep lifecycle information outside published groups. A failed job has no media.
    group_path(identifier)
    path = settings.output_root / "processing-receipts" / (identifier + ".json")
    if path.is_symlink() or not storage.is_within(path, settings.output_root):
        raise HTTPException(403, "Invalid processing receipt")
    return path


@router.get("/process/results/{identifier}")
def result(identifier: str):
    with guard:
        path = group_path(identifier) / "result.json"
        if path.is_file() and not path.is_symlink():
            return json.loads(path.read_text())
        if identifier in active:
            return dict(active_receipts.get(identifier, {}), status="running", id=identifier)
        receipt = lifecycle_path(identifier)
        if receipt.is_file():
            try:
                value = json.loads(receipt.read_text())
                if (not isinstance(value, dict) or value.get("id") != identifier
                    or value.get("contract") != "germ/processing-lifecycle/v1"
                    or value.get("status") not in {"running", "cancelled", "failed"}):
                    raise ValueError
            except (OSError, ValueError) as exc:
                raise HTTPException(409, "Processing receipt requires review") from exc
            if value["status"] == "running":
                value["status"] = "needs_review"
            return value
    raise HTTPException(404, "No published group")


@router.get("/process/results/{identifier}/audio/{role}")
def play_output(identifier: str, role: str):
    from server.routes.files import serve_output_file

    group = result(identifier)
    row = next((r for r in group.get("outputs", []) if r["role"] == role), None)
    path = group_path(identifier) / (role + ".wav")
    if (
        not row
        or not storage.is_within(path, group_path(identifier))
        or path.is_symlink()
        or not path.is_file()
        or file_digest(path) != row["sha256"]
    ):
        raise HTTPException(404, "Missing or changed processing output")
    return serve_output_file(str(path))


@router.post("/process/results/{identifier}/cancel")
def cancel_group(identifier: str):
    with guard:
        if identifier in active:
            active[identifier].set()
            return dict(status="cancelling", id=identifier)
    return result(identifier)


def prepare(tmp, req, config, operation):
    import soundfile as sf
    import numpy as np

    if req.source:
        # Retained performance receipts use output-relative, portable names.
        source = req.source
        if re.fullmatch(r"performances/[a-zA-Z0-9_-]{1,72}/take\.wav", source):
            source = settings.output_root / source
            if not storage.is_within(source, settings.output_root / "performances"):
                raise HTTPException(403, "Invalid performance source")
        path = storage.resolve_existing_input_audio_path(source)
    else:
        path = tmp / "original.wav"
        path.write_bytes(base64.b64decode(req.wav_base64, validate=True))
    check_source(path, req)
    if req.model != "mock":
        if operation == "stems" and req.count != len(config["labels"]):
            raise ValueError("Stem count differs from deployment")
        if req.seconds > config["report"]["max_input_seconds"] or req.candidates > config[
            "report"
        ].get("max_candidates", 1):
            raise ValueError("Unqualified duration or reranking")
        if req.judge and not (config.get("judge") and config["report"].get("judge")):
            raise ValueError("Judge unavailable")
        if req.visual and not config["report"].get("visual"):
            raise ValueError("Mask support unavailable")
        if req.predict_spans and not config["report"].get("predict_spans"):
            raise ValueError("Span prediction unavailable")
    if req.visual:
        mask = settings.upload_dir / (req.visual + ".npz")
        if (
            mask.is_symlink()
            or mask.stat().st_size > 32 * 1024**2
            or file_digest(mask) != req.visual
        ):
            raise ValueError("Invalid aligned mask")
        with zipfile.ZipFile(mask) as z:
            if sum(f.file_size for f in z.infolist()) > 64 * 1024**2:
                raise ValueError("Mask too large")
        (tmp / "visual.npz").write_bytes(mask.read_bytes())
    with sf.SoundFile(path) as f:
        sr = f.samplerate
        subtype = f.subtype
        start = round(req.start * sr)
        end = round((req.start + req.seconds) * sr)
        if f.channels > 2 or not 8000 <= sr <= 192000 or end > f.frames or end <= start:
            raise ValueError("Invalid channel layout, rate or interval")
        f.seek(start)
        x = f.read(end - start, dtype="float32", always_2d=True)
        if len(x) != end - start or not np.isfinite(x).all():
            raise ValueError("Invalid input")
        sf.write(tmp / "input.wav", x, sr, subtype="FLOAT")
    return path, dict(
        start_frame=start,
        end_frame=end,
        sample_rate=sr,
        channels=x.shape[1],
        subtype=subtype,
        processing_subtype="FLOAT",
    )


def publish(
    tmp, destination, req, interval, params, request_hash, config, operation, report, cancel, path
):
    import soundfile as sf
    from server.harvest_quality import assess

    outputs = []
    created = utc_now_iso()
    stage = tmp / "commit"
    stage.mkdir()
    labels = config.get("labels") or (
        ["target", "residual"]
        if operation == "harvest"
        else [f"stem_{i + 1}" for i in range(req.count)]
        if operation == "stems"
        else ["enhanced"]
    )
    parent = "sha256:" + req.sha256
    # The full source is hashed at admission and again just before publication.
    # Resolve only the inexpensive identity here, without a third full-file read.
    parent_id = None
    if req.source_key:
        from server.routes.library import resolve_library_audio

        parent_id = resolve_library_audio(req.source_key)[0]["sound_id"]
    for label in labels:
        audio = tmp / (label + ".wav")
        if audio.is_symlink() or audio.stat().st_size > 128 * 1024**2:
            raise ValueError("Invalid output")
    quality = assess(tmp, labels, operation, lambda: check_cancel(cancel))
    group = dict(
        id=req.request_id,
        status="done",
        request_hash=request_hash,
        operation=operation,
        model=req.model,
        revision=config["revision"],
        source_sha256=req.sha256,
        source_interval=interval,
        operation_params=params,
        outputs=outputs,
        quality=quality,
        **report,
    )
    for label in labels:
        check_cancel(cancel)
        audio = tmp / (label + ".wav")
        info = sf.info(audio)
        sha = file_digest(audio)
        sound_id = f"harvest-{req.request_id}-{label}"
        relative = f"processing/{req.request_id}/{label}.wav"
        item = dict(
            role=label,
            file=relative,
            sha256=sha,
            sound_id=sound_id,
            parents=[parent, parent_id] if parent_id else [parent],
            sample_rate=info.samplerate,
            channels=info.channels,
            frames=info.frames,
            subtype=info.subtype,
            time_map=dict(
                output_start_frame=0,
                source_start_frame=interval["start_frame"],
                output_rate=info.samplerate,
                source_rate=interval["sample_rate"],
            ),
        )
        meta = dict(
            **item,
            quality=quality,
            output_audio_path=relative,
            mode=operation,
            operation=operation,
            provider="mock" if req.model == "mock" else "processing",
            model=req.model,
            created_at=created,
            status="done",
            duration=info.duration,
            source_region=interval,
            operation_params=params,
            generation_receipt={"profile": "noncommercial_research"} if config.get("commercial_ok") is False else {},
            processing_revision=config["revision"],
            processing_request=req.request_id,
            output_integrity=dict(
                state="known",
                value=dict(
                    algorithm="sha-256",
                    digest=sha,
                    byteLength=audio.stat().st_size,
                    status="verified",
                ),
            ),
        )
        record = build_generation_record(meta)
        record["profiles"] = ["core", "audio", "processing"]
        receipt = record["history"]["events"][0]
        receipt.update(operationType="matter.derive", effectClass="derive", parameters=params)
        receipt["policyEvaluation"].update(
            action="matter.derive",
            targets=receipt["inputs"],
            reasons=["Explicit source grant bound to input hash and interval"],
        )
        receipt["extensions"]["germ:processing"] = dict(
            requestSha256=request_hash,
            groupId=req.request_id,
            source=parent,
            interval=interval,
            outputSha256=sha,
            revision=config["revision"],
            judge_scores=report["judge_scores"],
            quality=quality,
        )
        receipt["extensions"].pop("germ:execution", None)
        if os.getenv("GERM_MASA_VALIDATOR"):
            validate("record", record, Path(os.environ["GERM_MASA_VALIDATOR"]), tmp)
        (stage / (label + ".masa.json")).write_text(json.dumps(record, allow_nan=False))
        (stage / (label + ".json")).write_text(json.dumps(meta, allow_nan=False))
        audio.rename(stage / (label + ".wav"))
        outputs.append(item)
    (stage / "result.json").write_text(json.dumps(group, allow_nan=False))
    check_source(path, req)
    with guard:
        check_cancel(cancel)
        stage.rename(destination)
    storage.touch_library()
    return group


@router.post("/process/{operation}")
def process(operation: Id, req: Processing):
    if operation != "harvest" and (
        req.anchors or req.judge or req.candidates != 1 or req.predict_spans or req.visual
    ):
        raise HTTPException(422, "Use harvest for isolation controls")
    if operation == "harvest" and not (req.prompt.strip() or req.anchors or req.visual):
        raise HTTPException(422, "Provide a prompt, anchors or an authorized mask")
    if req.model == "mock" and (req.judge or req.predict_spans or req.candidates > 1):
        raise HTTPException(422, "Mock processing cannot score or predict spans")
    params = req.model_dump(exclude={"source", "wav_base64", "request_id"})
    # Keep identities of historic path-only requests stable.
    for key in ("source_key", "expected_revision"):
        if params.get(key) is None:
            params.pop(key, None)
    request_hash = digest(dict(operation=operation, parameters=params))
    destination = group_path(req.request_id)
    journal = lifecycle_path(req.request_id)
    receipt = dict(
        contract="germ/processing-lifecycle/v1", id=req.request_id,
        operation=operation, model=req.model, source_sha256=req.sha256,
        request_hash=request_hash, status="running", outputs=[], started_at=utc_now_iso(),
    )
    admitted = False
    cancel = threading.Event()
    with guard:
        if req.request_id in active:
            raise HTTPException(409, "Processing request already running")
        if destination.exists() or journal.exists():
            saved = result(req.request_id)
            if saved.get("request_hash") != request_hash:
                raise HTTPException(409, "Request already used")
            return saved
        if active:
            raise HTTPException(409, "Processing worker occupied")
        active[req.request_id] = cancel
        active_receipts[req.request_id] = receipt.copy()
    try:
        config = deployment(operation, req.model)
        if req.expected_revision and req.expected_revision != config["revision"]:
            raise HTTPException(409, "Processing deployment changed")
        settings.scratch_dir.mkdir(parents=True, exist_ok=True)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=settings.scratch_dir) as work:
            tmp = Path(work)
            path, interval = prepare(tmp, req, config, operation)
            storage.write_json_atomic(journal, receipt)
            admitted = True
            check_cancel(cancel)
            report = run_worker(tmp, config, req, operation, cancel)
            return publish(
                tmp,
                destination,
                req,
                interval,
                params,
                request_hash,
                config,
                operation,
                report,
                cancel,
                path,
            )
    except Cancelled:
        receipt.update(status="cancelled", finished_at=utc_now_iso())
        return receipt
    except PermissionError as exc:
        raise HTTPException(403, "Input outside allowed roots") from exc
    except (
        ValueError,
        KeyError,
        TypeError,
        RuntimeError,
        OSError,
        TimeoutError,
        zipfile.BadZipFile,
    ) as exc:
        raise HTTPException(422, "Check local deployment, source and processing bounds") from exc
    finally:
        with guard:
            try:
                # A successful atomic publication is itself the final receipt. If it goes
                # missing later, the surviving journal forbids an automatic second run.
                if admitted and not (destination / "result.json").is_file():
                    if receipt["status"] != "cancelled":
                        receipt.update(status="failed", finished_at=utc_now_iso())
                    storage.write_json_atomic(journal, receipt)
            finally:
                active.pop(req.request_id, None)
                active_receipts.pop(req.request_id, None)
