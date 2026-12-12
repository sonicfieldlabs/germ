"""Single-use stream identities, explicit capture and durable performance takes."""

import asyncio
import base64
import hashlib
import struct
from collections import deque
from contextlib import ExitStack
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import wave
from typing import Literal
from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field, model_validator
from akousma.resource_admission import heavy_lease
from server import harvest
from server.registry import settings, storage
from server.processing_adapter import file_digest, digest, validate
from server.masa_bridge import build_generation_record
from server.storage import utc_now_iso

router = APIRouter()
WORKER = Path(__file__).with_name("performance_worker.py")
DRIVER = WORKER.with_name("deriva.py")
CONVERTER = WORKER.with_name("rate_conversion.py")
MODELS = {
    "deriva": [
        "spectral",
        "haar",
        "same_s",
        "same_s_mlx",
        "same_s_onnx",
        "codicodec",
        "rave_brave",
        "brave",
        "music2latent",
        "audiocodex",
    ],
    "stream": ["mrt2_small", "mrt2_base"],
    "accompany": ["mrt3_base"],
    "voice": ["cosyvoice2", "cosyvoice3", "indextts-2", "fish-speech-1.5"],
}
RATE = 48000
BLOCK = 1920
sessions = {}
guard = threading.RLock()


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Controls(Strict):
    coords: tuple[float, float, float, float] = (0, 0, 0, 0)
    gain: float = Field(default=0.7, ge=0, le=1)
    pan: float = Field(default=0, ge=-1, le=1)
    source_mix: float = Field(default=0, ge=0, le=1)
    inertia: float = Field(default=0.65, ge=0, le=0.99)
    jitter: float = Field(default=0.01, ge=0, le=0.3)
    radius: float = Field(default=0.5, ge=0, le=1)
    speed: float = Field(default=0.2, ge=0, le=4)
    orbit: Literal["manual", "circle", "lissajous", "walk", "cosmoaudition"] = "circle"
    interpolation: Literal["pca", "lerp", "slerp", "bilinear", "barycentric"] = "pca"

    @model_validator(mode="after")
    def bounded(self):
        if max(map(abs, self.coords)) > 1:
            raise ValueError("Terrain coordinates outside range")
        return self

    style: str = Field(default="", max_length=512)
    role: Literal["bass", "drums", "other"] = "other"
    temperature: float = Field(default=1, ge=0.1, le=2)
    guidance: float = Field(default=1.4, ge=0, le=5)


def live_fields(task, model):
    fields = ["gain", "pan"]
    if task == "deriva":
        fields += ["coords", "orbit", "speed", "radius", "jitter", "inertia", "interpolation"]
    if task in {"stream", "accompany"}:
        fields += ["style"]
        if task == "accompany" or model == "mock":
            fields += ["role"]
        if task == "accompany":
            fields += ["source_mix"]
    return fields


def initial_fields(task, model):
    if task in {"stream", "accompany"} and model != "mock":
        return ["temperature", "guidance"]
    return []


class Start(Strict):
    window_ms: int = Field(default=250, ge=85, le=1370)
    hop_ms: int = Field(default=64, ge=1, le=1370)
    slicing: Literal["fixed", "onset"] = "fixed"
    seed: int = Field(default=42, ge=0, le=2147483647)
    replay: str | None = Field(default=None, pattern="^[a-zA-Z0-9_-]{1,72}$")
    source_akousma_id: str | None = Field(default=None, pattern="^[a-zA-Z0-9_-]{1,96}$")
    request_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,72}$")
    task: str
    model: str = "mock"
    prompt: str = Field(default="", max_length=1024)
    duration: float = Field(default=15, ge=0.08, le=60)
    capture: bool = True
    offline: bool = False
    controls: Controls = Field(default_factory=Controls)
    source: str | None = None
    wav_base64: str | None = Field(default=None, max_length=32 * 1024**2)
    sha256: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")
    start: float = Field(default=0, ge=0)
    seconds: float = Field(default=4, gt=0, le=60)
    grant: Literal["derive-and-retain", "authorized-voice"] | None = None
    purpose: str = Field(default="", max_length=160)
    reference_text: str = Field(default="", max_length=1024)
    emotion: str = Field(default="", max_length=128)

    @model_validator(mode="after")
    def validate_selection(self):
        if self.replay and (
            self.task not in {"deriva", "stream", "accompany"}
            or not self.offline
            or not self.capture
            or self.replay == self.request_id
        ):
            raise ValueError("Replay requires a new offline derivation")
        if self.task not in MODELS or self.model not in ["mock", *MODELS[self.task]]:
            raise ValueError("Unknown performance model")
        if self.task == "stream":
            if self.source or self.wav_base64 or self.sha256 or self.grant:
                raise ValueError("Stream requires no input")
        else:
            if not self.sha256 or bool(self.source) == bool(self.wav_base64):
                raise ValueError("Select one source and digest")
            if self.task == "voice":
                if (
                    self.grant != "authorized-voice"
                    or not self.purpose.strip()
                    or not self.prompt.strip()
                    or not self.capture
                ):
                    raise ValueError("Voice authorization, purpose and text required")
                if (
                    self.model in ("cosyvoice2", "cosyvoice3", "fish-speech-1.5")
                    and not self.reference_text.strip()
                ):
                    raise ValueError("Reference transcript required")
                if self.emotion and self.model != "indextts-2":
                    raise ValueError("Unsupported emotion control")
            elif self.grant != "derive-and-retain":
                raise ValueError("Source permission required")
        if self.offline and not self.capture:
            raise ValueError("Offline renders require capture")
        if self.task == "deriva" and self.seconds > 10 and self.model == "same_s_mlx":
            raise ValueError("Select at most ten seconds for this MLX profile")
        if re.search(r"(?:/Users/|/home/|https?://|Bearer |hf_[a-zA-Z0-9]{10})", self.purpose):
            raise ValueError("Use a portable purpose")
        if self.task in {"stream", "accompany"} and not self.controls.style:
            self.controls.style = self.prompt[:512]
        return self


def profile(task, model, verify=False):
    if task == "deriva":
        if model == "audiocodex":
            raise ValueError("Reserved causal driver")
        if model in ("mock", "spectral", "haar"):
            return dict(
                python=sys.executable,
                revision=file_digest(DRIVER),
                fixture=model == "mock",
                builtin=True,
                est_ram_gb=1,
                license="local DSP",
            )
    if model == "mock":
        return dict(
            python=sys.executable,
            revision="fixture-v1",
            fixture=True,
            est_ram_gb=1,
            license="synthetic",
        )
    path = os.environ.get("GERM_PERFORMANCE_CONFIG")
    if not path:
        raise ValueError("Unprovisioned")
    cfg = json.loads(Path(path).read_text())[model]
    files = cfg["files"]
    required = [
        str(WORKER),
        str(CONVERTER),
        str(Path(__file__)),
        str(Path(cfg["python"]).resolve()),
        cfg["environment_lock"],
        cfg["checkpoint"],
        cfg["evaluation"],
    ]
    if task == "deriva":
        required.append(str(DRIVER))
        if model in ("same_s_onnx", "same_s_mlx"):
            required.append(cfg["decoder"])
        if model == "same_s_mlx":
            if (
                cfg["runtime_backend"] != "mlx"
                or cfg["sample_rate"] != 44100
                or cfg["channels"] != 2
            ):
                raise ValueError("SAME-S MLX requires stereo 44.1 kHz")
            required.extend(
                str(Path(cfg["mlx_root"]) / "models/defs" / (name + ".py"))
                for name in ("same_s_encoder", "same_s_decoder", "sa3_pipeline")
            )
        if (
            cfg["sample_rate"] not in (16000, 24000, 32000, 44100, 48000)
            or cfg["channels"] not in (1, 2)
            or not 0 < cfg["latent_dim"] <= 65536
            or not 0 < cfg["frame_rate_hz"] <= 48000
            or not 0 <= cfg.get("context_frames", 0) <= 96000
        ):
            raise ValueError("Codec profile missing")
    if task in ("stream", "accompany"):
        required.extend([cfg["spectrostream"], cfg["musiccoca"]])
    if model == "indextts-2":
        required.append(cfg["config"])
    if model == "fish-speech-1.5":
        required.append(cfg["entrypoint"])
    if (
        not cfg["license"]
        or not cfg["revision"]
        or cfg["task"] != task
        or type(cfg["commercial_ok"]) is not bool
        or type(cfg["gated_hf"]) is not bool
        or cfg["runtime_backend"] not in ("mlx", "mps", "cuda", "cpu", "onnx")
        or not 0 < cfg["min_ram_gb"] <= cfg["est_ram_gb"] <= 24
        or (cfg["gated_hf"] and not cfg.get("grant"))
        or any(p not in files for p in required)
        or any(
            not Path(p).is_absolute()
            or not Path(p).is_file()
            or not re.fullmatch("[0-9a-f]{64}", sha)
            for p, sha in files.items()
        )
    ):
        raise ValueError("Incomplete deployment")
    if (
        not cfg["commercial_ok"] or model in ("codicodec", "music2latent", "fish-speech-1.5")
    ) and os.getenv("GERM_RESEARCH_PROFILE") != "noncommercial_research":
        raise ValueError("Research profile required")
    report = json.loads(Path(cfg["evaluation"]).read_text())
    if (
        report.get("status") != "passed"
        or report["model"] != model
        or report["revision"] != cfg["revision"]
        or report["checkpoint_sha256"] != files[cfg["checkpoint"]]
        or report["worker_sha256"] != files[str(WORKER)]
        or report.get("converter_sha256") != files[str(CONVERTER)]
        or report["environment_sha256"] != files[cfg["environment_lock"]]
        or (task == "deriva" and report["driver_sha256"] != files[str(DRIVER)])
        or (cfg.get("decoder") and report["decoder_sha256"] != files[cfg["decoder"]])
        or not 0 < report["peak_mib"] <= cfg["est_ram_gb"] * 1024
    ):
        raise ValueError("Deployment needs evaluation")
    if verify and any(file_digest(Path(p)) != sha for p, sha in files.items()):
        raise ValueError("Artifact changed")
    return dict(cfg, fixture=False, realtime=report.get("realtime") is True)


@router.get("/performance/models")
def models():
    rows = []
    for task, names in MODELS.items():
        for model in ["mock", *names]:
            row = dict(
                model=model,
                task=task,
                available=False,
                live_controls=live_fields(task, model) if task != "voice" else [],
                initial_controls=initial_fields(task, model)
                + (["gain", "pan"] if task == "voice" else []),
                replay=task != "voice",
            )
            try:
                cfg = profile(task, model)
                row.update(
                    available=True,
                    license=cfg["license"],
                    revision=cfg["revision"],
                    realtime=cfg.get("realtime", True),
                )
            except (ValueError, KeyError, TypeError, OSError):
                pass
            rows.append(row)
    return dict(models=rows)


def root():
    return settings.output_root / "performances"


def saved(identifier):
    if not re.fullmatch("[a-zA-Z0-9_-]{1,72}", identifier):
        raise HTTPException(422, "Invalid performance ID")
    f = root() / identifier / "result.json"
    return json.loads(f.read_text()) if f.is_file() else None


def commit(s, tmp, frames, cfg):
    req = s.req
    stage = tmp / "release"
    stage.mkdir()
    audio = stage / "take.wav"
    (tmp / "take.wav").rename(audio)
    sha = file_digest(audio)
    item = dict(
        sound_id="performance-" + req.request_id,
        provider="mock" if cfg["fixture"] else "performance",
        model=req.model,
        operation=req.task,
        mode=req.task,
        sample_rate=48000,
        channels=2,
        frames=frames,
        duration=frames / 48000,
        output_audio_path=f"performances/{req.request_id}/take.wav",
        created_at=utc_now_iso(),
        sha256=sha,
        revision=cfg["revision"],
        parents=["sha256:" + req.sha256] if req.sha256 else [],
        status="done",
        output_integrity=dict(
            state="known",
            value=dict(
                algorithm="sha-256", digest=sha, byteLength=audio.stat().st_size, status="verified"
            ),
        ),
    )
    item.update(
        source_region=s.interval,
        converter_sha256=file_digest(CONVERTER),
        output_subtype="PCM_16",
        request_sha256=s.key,
        partial=s.keep.is_set() or (req.task != "voice" and frames < round(req.duration * RATE)),
        purpose=req.purpose,
        grant=req.grant,
    )
    item.update(
        pcm_sha256=s.pcm_hash.hexdigest(),
        first_seq=s.first_seq,
        packet_count=len(s.captured),
        requested_duration=req.duration,
        duration_mode="speech" if req.task == "voice" else "sample_clock",
        transport="live" if s.live else "offline",
        parent_automation_sha256=s.parent,
    )
    if req.replay:
        parent = saved(req.replay)
        item["replay"] = dict(
            parent=req.replay,
            same_model=parent["model"] == req.model,
            frames_match=parent["frames"] == frames,
            pcm_match=parent["pcm_sha256"] == item["pcm_sha256"]
            if parent.get("pcm_sha256")
            else None,
        )
    automation = dict(
        schema="germ/performance-controls/v1",
        task=req.task,
        model=req.model,
        source_asset_sha256=req.sha256,
        source_region=s.interval,
        frames=frames,
        rate=RATE,
        block=BLOCK,
        seed=req.seed,
        keyframes=s.trace,
        preview_packets=s.first_seq - 1 if req.task != "deriva" else 0,
        runtime=file_digest(WORKER),
        revision=cfg["revision"],
        pcm_sha256=item["pcm_sha256"],
        parent_automation_sha256=s.parent,
    )
    if req.task == "deriva":
        gesture = {
            **automation,
            "schema": "deriva/trajectory/v0.2",
            "source_akousma_id": req.source_akousma_id,
            "codec_driver": req.model,
            "checkpoint_id": cfg["revision"],
            "driver_sha256": file_digest(DRIVER),
            "converter_sha256": item["converter_sha256"],
            "checkpoint_sha256": None if cfg.get("builtin") else cfg["files"][cfg["checkpoint"]],
            "projection": s.terrain["projection"],
            "descriptors": s.terrain["descriptors"],
            "points": s.terrain["points"],
            "slicing": {
                "mode": req.slicing,
                "window_ms": req.window_ms,
                "hop_ms": req.hop_ms,
                "intervals": s.terrain["intervals"],
            },
            "sample_rate": s.terrain["sample_rate"],
            "channels": s.terrain["channels"],
            "prng": "PCG64",
            "control_rate_hz": 25,
            "reset": "capture-start",
            "mapping": "normalized signed PCA, missing axes ignored",
            "parent_trajectory_sha256": s.parent,
        }
        artifact = stage / "trajectory.json"
        artifact.write_text(json.dumps(gesture, separators=(",", ":"), allow_nan=False))
        item["trajectory_sha256"] = file_digest(artifact)
        item["parent_trajectory_sha256"] = s.parent
    else:
        artifact = stage / "automation.json"
        artifact.write_text(
            json.dumps(automation, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        )
    item["automation_sha256"] = file_digest(artifact)
    record = build_generation_record(item)
    record["history"]["events"][0]["extensions"]["germ:performance"] = dict(
        request=s.key,
        revision=cfg["revision"],
        output=sha,
        parents=item["parents"],
        automation=item["automation_sha256"],
        pcm=item["pcm_sha256"],
        frames=frames,
    )
    if req.task == "deriva":
        record["history"]["events"][0]["extensions"]["germ:performance"]["trajectory"] = item[
            "trajectory_sha256"
        ]
    if os.getenv("GERM_MASA_VALIDATOR"):
        validate("record", record, Path(os.environ["GERM_MASA_VALIDATOR"]), tmp)
    (stage / "take.masa.json").write_text(json.dumps(record))
    (stage / "take.json").write_text(json.dumps(item))
    result = dict(
        id=req.request_id,
        stats=dict(s.stats),
        outputs=[dict(file=item["output_audio_path"])],
        **item,
    )
    (stage / "result.json").write_text(json.dumps(result))
    with guard:
        if s.cancel.is_set():
            raise InterruptedError()
        stage.rename(root() / req.request_id)
        s.status = "done"
    storage.touch_library()


class Stream:
    def __init__(self, req, key):
        self.req = req
        self.key = key
        self.status = "starting"
        # A live capture retains every packet (at most 60 s × 25 blocks/s).
        # Preview is bounded separately. Published captures can page from disk.
        self.packets = deque(maxlen=25)
        self.captured = []
        self.pcm_hash = hashlib.sha256()
        self.first_seq = None
        self.replay_data = None
        self.index = 0
        self.interval = None
        self.controls = req.controls
        self.capture = req.capture
        self.live = not req.offline and req.task != "voice"
        self.osc = None
        self.cancel = threading.Event()
        self.keep = threading.Event()
        self.process = None
        self.terrain = {}
        self.trace = []
        self.parent = None
        self.ready = threading.Event()
        self.created = time.monotonic()
        self.stats = {}
        self.thread = threading.Thread(target=self.run, daemon=True)

    def snapshot(self, after=None):
        with guard:
            packets = []
            if after is not None:
                packets = [p for p in self.packets if p["seq"] > after][:5]
                if self.captured and len(packets) < 5:
                    offset = max(0, after + 1 - self.first_seq)
                    packets += self.captured[offset : offset + 5 - len(packets)]
            first = packets[0]["seq"] if packets else 0
            return dict(
                id=self.req.request_id,
                status=self.status,
                task=self.req.task,
                model=self.req.model,
                seq=self.index,
                controls=self.controls.model_dump(),
                capture=self.capture,
                stats=dict(self.stats),
                missed=max(first - after - 1, 0) if after is not None else 0,
                packets=packets,
            )

    def abort(self):
        self.cancel.set()
        if self.process and self.process.poll() is None:
            try:
                self.process.terminate()
                self.process.wait(0.8)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            except ProcessLookupError:
                pass

    def pump(self, proc, wav, previous):
        req = self.req
        start = time.monotonic()
        recorded = 0
        target = round(req.duration * RATE)
        fields = live_fields(req.task, req.model) + initial_fields(req.task, req.model)
        preroll = previous.get("preview_packets", 0) if previous else 0
        control_index = 0
        last_values = None
        late = 0
        max_late = 0.0
        while self.index < 4500:
            with guard:
                if self.cancel.is_set():
                    raise InterruptedError()
                if self.keep.is_set() and recorded:
                    break
                capturing = self.index >= preroll if previous else self.capture
                controls = self.controls
            # Deriva resets PRNG, cursor and overlap at capture. Stateful music
            # continues across preview and replays its control pre-roll instead.
            index = recorded // BLOCK if capturing and req.task == "deriva" else self.index
            if previous:
                keys = previous["keyframes"]
                if req.task == "deriva":
                    controls = Controls.model_validate(
                        {k: keys[index][k] for k in fields if k in keys[index]}
                    )
                else:
                    while (
                        control_index + 1 < len(keys) and keys[control_index + 1]["packet"] <= index
                    ):
                        control_index += 1
                    controls = Controls.model_validate(keys[control_index]["controls"])
            packet = dict(index=index, controls=controls.model_dump())
            proc.stdin.write(json.dumps(packet).encode() + b"\n")
            proc.stdin.flush()
            part = json.loads(proc.stdout.readline(16384))
            frames = part.pop("frames")
            if (
                part.pop("index") != index
                or not 1 <= frames <= BLOCK
                or (frames != BLOCK and not (req.task == "voice" and part.get("last")))
            ):
                raise ValueError("Invalid worker clock")
            raw = proc.stdout.read(frames * 4)
            if len(raw) != frames * 4:
                raise ValueError("Short PCM packet")
            if capturing and req.task != "voice":
                frames = min(target - recorded, frames)
                raw = raw[: frames * 4]
            frame = self.index * BLOCK
            values = controls.model_dump(include=set(fields))
            if req.task != "deriva" and values != last_values:
                self.trace.append(dict(packet=self.index, frame=frame, controls=values))
                last_values = values
            if capturing:
                if req.task == "deriva":
                    self.trace.append(
                        dict(
                            frame=recorded,
                            frames=frames,
                            t_ms=recorded / 48,
                            **values,
                            position=part["position"],
                            active_grain=part["active_grain"],
                        )
                    )
                wav.writeframesraw(raw)
                self.pcm_hash.update(raw)
            now = time.monotonic()
            with guard:
                if self.index == 0:
                    self.stats["first_packet_ms"] = round((now - self.created) * 1000, 2)
                    origin = now
                delay = now - origin - frame / RATE
                if self.live and delay > BLOCK / RATE:
                    late += 1
                    max_late = max(max_late, delay)
                self.index += 1
                row = dict(
                    seq=self.index,
                    frame=frame,
                    t_ms=frame / 48,
                    frames=frames,
                    capture_frame=recorded if capturing else None,
                    raw=raw,
                    **part,
                )
                if capturing:
                    if self.first_seq is None:
                        self.first_seq = self.index
                    self.captured.append(row)
                    recorded += frames
                else:
                    self.packets.append(row)
                self.stats.update(
                    recorded_frames=recorded,
                    late_blocks=late,
                    max_late_ms=round(max_late * 1000, 2),
                )
                if "cache_hits" in part:
                    self.stats["decode_cache_hits"] = part["cache_hits"]
            if part.get("last") or (req.task != "voice" and recorded >= target):
                break
            if self.live:
                self.cancel.wait(max(0, origin + self.index * BLOCK / RATE - time.monotonic()))
        self.stats["elapsed_ms"] = round((time.monotonic() - start) * 1000)
        return recorded

    def run(self):
        req = self.req
        timeout = threading.Timer(300, self.abort)
        timeout.daemon = True
        timeout.start()
        try:
            with ExitStack() as stack:
                cfg = profile(req.task, req.model, True)
                if not cfg.get("realtime", True) and not req.offline and req.task != "voice":
                    raise ValueError("Offline only")
                settings.scratch_dir.mkdir(parents=True, exist_ok=True)
                tmp = Path(
                    stack.enter_context(tempfile.TemporaryDirectory(dir=settings.scratch_dir))
                )
                if req.sha256:
                    source = harvest.Processing(
                        request_id=req.request_id,
                        source=req.source,
                        wav_base64=req.wav_base64,
                        sha256=req.sha256,
                        start=req.start,
                        seconds=req.seconds,
                        grant="derive-and-retain",
                    )
                    path, self.interval = harvest.prepare(tmp, source, {}, req.task)

                def check():
                    if self.cancel.is_set():
                        raise InterruptedError()

                check()
                if not cfg["fixture"] and not cfg.get("builtin"):
                    stack.enter_context(
                        heavy_lease("germ", req.model, timeout=120, checkpoint=check)
                    )
                stack.enter_context(
                    harvest.pool.use(req.model, cfg["est_ram_gb"] * 1024, checkpoint=check)
                )
                if req.model == "same_s_mlx":
                    import numpy as np
                    import soundfile as sf

                    samples, cfg["source_rate"] = sf.read(
                        tmp / "input.wav", always_2d=True, dtype="float32"
                    )
                    np.save(tmp / "input.npy", samples, allow_pickle=False)
                previous = self.replay_data
                if previous:
                    parent = saved(req.replay)
                    self.parent = parent.get("automation_sha256") or parent["trajectory_sha256"]
                    if self.interval != previous["source_region"]:
                        raise ValueError("Different source interval")
                body = req.model_dump(exclude={"source", "wav_base64"})
                (tmp / "request.json").write_text(
                    json.dumps(dict(config=cfg, request=body, binary=True))
                )
                env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR") if k in os.environ}
                env.update(
                    HF_HUB_OFFLINE="1",
                    TRANSFORMERS_OFFLINE="1",
                    OMP_NUM_THREADS="1",
                    OPENBLAS_NUM_THREADS="1",
                    PYTHONDONTWRITEBYTECODE="1",
                )
                if cfg.get("cache"):
                    env["HOME"] = cfg["cache"]
                check()
                proc = self.process = subprocess.Popen(
                    [cfg["python"], str(WORKER)],
                    cwd=tmp,
                    env=env,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )

                def read():
                    check()
                    return json.loads(proc.stdout.readline(1024**2))

                try:
                    self.terrain = read()
                    if (
                        previous
                        and req.task == "deriva"
                        and previous["codec_driver"] == req.model
                        and (
                            previous["projection"]["basis_sha256"]
                            != self.terrain["projection"]["basis_sha256"]
                            or previous["checkpoint_id"] != cfg["revision"]
                            or previous["runtime"] != file_digest(WORKER)
                            or previous["driver_sha256"] != file_digest(DRIVER)
                            or previous.get("converter_sha256") != file_digest(CONVERTER)
                        )
                    ):
                        raise ValueError("Terrain changed")
                    check()
                    self.status = "running"
                    self.ready.set()
                    with wave.open(str(tmp / "take.wav"), "wb") as wav:
                        wav.setparams((2, 2, 48000, 0, "NONE", "none"))
                        recorded = self.pump(proc, wav, previous)
                finally:
                    proc.stdin.close()
                    if proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(0.8)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait()
                    proc.stdout.close()
                check()
                if req.sha256:
                    harvest.check_source(path, source)
                if recorded:
                    commit(self, tmp, recorded, cfg)
                else:
                    self.status = "cancelled"
        except Exception as exc:
            self.stats["failure"] = type(exc).__name__
            self.status = "cancelled" if self.cancel.is_set() else "failed"
        finally:
            disarm(self)
            timeout.cancel()
            with guard:
                self.captured.clear()
                self.replay_data = None
            self.ready.set()
            self.req = self.req.model_copy(
                update={"wav_base64": None, "source": None, "reference_text": ""}
            )


def get(identifier):
    with guard:
        s = sessions.get(identifier)
        if not s:
            raise HTTPException(404, "Unknown live session")
        return s


@router.post("/performance/start")
def start(req: Start):
    if req.replay:
        parent = saved(req.replay)
        if req.task == "deriva" and parent and "automation_sha256" not in parent:
            # Legacy gestures have no PCM proof or resolved positions. Permit
            # explicit codec transfer without silently relabelling them as exact.
            legacy = trajectory(req.replay)
            if (
                legacy["codec_driver"] == req.model
                or parent["frames"] != len(legacy["keyframes"]) * BLOCK
            ):
                raise HTTPException(
                    409, "Legacy gesture requires a different codec and full blocks"
                )
            prev = dict(legacy, task="deriva", frames=parent["frames"])
        else:
            prev = automation(req.replay)
        if prev.get("task") != req.task or not prev.get("frames"):
            raise HTTPException(409, "Replay requires a matching sample-clock recording")
        if req.task != "deriva" and prev["model"] != req.model:
            raise HTTPException(409, "Music replay requires the original model")
        if req.sha256 != prev["source_asset_sha256"]:
            raise HTTPException(409, "Use the original source")
        overrides = dict(duration=prev["frames"] / RATE, seed=prev["seed"])
        if region := prev["source_region"]:
            overrides.update(
                start=region["start_frame"] / region["sample_rate"],
                seconds=(region["end_frame"] - region["start_frame"]) / region["sample_rate"],
            )
        if req.task == "deriva":
            sl = prev["slicing"]
            overrides.update(slicing=sl["mode"], window_ms=sl["window_ms"], hop_ms=sl["hop_ms"])
        else:
            overrides.update(controls=Controls.model_validate(prev["keyframes"][0]["controls"]))
        req = req.model_copy(update=overrides)
    key = digest(req.model_dump(exclude={"source", "wav_base64"}))
    with guard:
        old = saved(req.request_id)
        s = sessions.get(req.request_id)
        if old or s:
            if (old["request_sha256"] if old else s.key) != key:
                raise HTTPException(409, "Performance ID already used")
            return old or s.snapshot()
        try:
            profile(req.task, req.model)
        except (KeyError, OSError, ValueError, TypeError) as exc:
            raise HTTPException(422, "Performance model unavailable") from exc
        for k, v in list(sessions.items()):
            if not v.thread.is_alive() and len(sessions) >= 16:
                del sessions[k]
        if sum(v.thread.is_alive() for v in sessions.values()) >= 4:
            raise HTTPException(429, "Stream limit reached")
        root().mkdir(parents=True, exist_ok=True)
        s = sessions[req.request_id] = Stream(req, key)
        if req.replay:
            s.replay_data = prev
        s.thread.start()
        return s.snapshot()


@router.get("/performance/{identifier}/audio")
def take_file(identifier: str):
    from fastapi.responses import FileResponse

    data = saved(identifier)
    path = root() / identifier / "take.wav"
    if (
        not data
        or not storage.is_within(path, settings.output_root)
        or not path.is_file()
        or file_digest(path) != data["sha256"]
    ):
        raise HTTPException(404, "Take unavailable")
    return FileResponse(path, media_type="audio/wav")


@router.post("/performance/{identifier}/micro")
def micro_profile(identifier: str):
    from server.routes.micro import create_matter_profile
    from server.schemas import MicroMatterRequest

    data = saved(identifier)
    if not data or data.get("operation") == "voice":
        raise HTTPException(422, "Select a retained instrument take")
    path = root() / identifier / "take.wav"
    if not storage.is_within(path, settings.output_root) or not path.is_file():
        raise HTTPException(404, "Take unavailable")
    verified_take(path, data["sha256"], stamp(path))
    return create_matter_profile(
        MicroMatterRequest(
            input_audio_path=storage.relative_path(path),
            source_id=data["sound_id"],
            lineage=dict(parents=[data["sound_id"]], performance_sha256=data["sha256"]),
        )
    )


@router.get("/performance/{identifier}/automation")
def automation(identifier: str):
    data = saved(identifier)
    if not data or not data.get("automation_sha256"):
        raise HTTPException(404, "No retained automation")
    path = (
        root()
        / identifier
        / ("trajectory.json" if data.get("trajectory_sha256") else "automation.json")
    )
    if (
        not storage.is_within(path, root())
        or not path.is_file()
        or path.stat().st_size > 16 * 1024**2
    ):
        raise HTTPException(404, "Missing automation")
    return load_automation(path, data["automation_sha256"], stamp(path))


def stamp(path):
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


@lru_cache(maxsize=4)
def load_automation(path, sha, identity):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != sha:
        raise HTTPException(409, "Changed automation")
    return json.loads(raw)


@lru_cache(maxsize=16)
def verified_take(path, sha, identity):
    if file_digest(path) != sha:
        raise HTTPException(409, "Changed performance")
    return True


def retained_page(identifier, result, after, preview):
    first = result["first_seq"]
    final = first + result["packet_count"] - 1
    rows = preview[:5]
    start = max(first, after + 1)
    if start <= final and len(rows) < 5:
        path = root() / identifier / "take.wav"
        if not storage.is_within(path, root()) or not path.is_file():
            raise HTTPException(404, "Missing performance")
        identity = stamp(path)
        verified_take(path, result["sha256"], identity)
        keys = automation(identifier)["keyframes"] if result.get("trajectory_sha256") else None
        with wave.open(str(path), "rb") as wav:
            wav.setpos((start - first) * BLOCK)
            for seq in range(start, min(final + 1, start + 5 - len(rows))):
                frame = (seq - first) * BLOCK
                n = min(BLOCK, result["frames"] - frame)
                raw = wav.readframes(n)
                if len(raw) != 4 * n:
                    raise HTTPException(409, "Incomplete take")
                row = dict(
                    seq=seq,
                    frame=(seq - 1) * BLOCK,
                    t_ms=(seq - 1) * 40,
                    capture_frame=frame,
                    frames=n,
                    raw=raw,
                )
                if keys:
                    key = keys[seq - first]
                    row.update(position=key["position"], active_grain=key["active_grain"])
                rows.append(row)
        if stamp(path) != identity:
            raise HTTPException(409, "Take changed during read")
    return dict(
        **result, seq=final, missed=max(0, rows[0]["seq"] - after - 1) if rows else 0, packets=rows
    )


def monitor_page(identifier, after):
    if after is not None and after < 0:
        raise HTTPException(422, "Invalid packet cursor")
    with guard:
        result = saved(identifier)
        if not result:
            return get(identifier).snapshot(after)
        if (
            after is None
            or "first_seq" not in result
            or after >= result["first_seq"] + result["packet_count"] - 1
        ):
            return result
        stream = sessions.get(identifier)
        preview = [p for p in stream.packets if p["seq"] > after] if stream else []
    return retained_page(identifier, result, after, preview)


@router.get("/performance/{identifier}/pcm")
def pcm(identifier: str, after: int = 0):
    from fastapi import Response

    page = monitor_page(identifier, after)
    packets = page.pop("packets", [])
    head = dict(**page, packets=[{k: v for k, v in row.items() if k != "raw"} for row in packets])
    meta = json.dumps(head, allow_nan=False, separators=(",", ":")).encode()
    return Response(
        b"".join([struct.pack("<I", len(meta)), meta, *(row["raw"] for row in packets)]),
        media_type="application/octet-stream",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/performance/{identifier}")
def inspect(identifier: str, after: int | None = None):
    page = monitor_page(identifier, after)
    for idx, row in enumerate(page.get("packets", ())):
        copy = dict(row)
        copy["pcm"] = base64.b64encode(copy.pop("raw")).decode()
        page["packets"][idx] = copy
    return page


class Action(Strict):
    action: Literal["update", "record", "keep", "cancel"]
    controls: Controls | None = None


@router.post("/performance/{identifier}")
def control(identifier: str, cmd: Action):
    with guard:
        old = saved(identifier)
        if old:
            return old
        s = get(identifier)
        if s.status not in ("starting", "running") or s.cancel.is_set():
            return s.snapshot()
        if s.keep.is_set() and cmd.action != "cancel":
            return s.snapshot()
        if cmd.action == "record":
            s.capture = True
        elif cmd.action == "keep":
            if not s.capture:
                raise HTTPException(409, "Begin capture first")
            s.keep.set()
        elif cmd.action == "update":
            if cmd.controls is None or s.req.offline or s.req.task == "voice":
                raise HTTPException(422, "This session cannot be steered")
            updates = cmd.controls.model_dump(exclude_unset=True)
            allowed = set(live_fields(s.req.task, s.req.model))
            if any(
                getattr(s.controls, k) != getattr(cmd.controls, k) for k in updates.keys() - allowed
            ):
                raise HTTPException(422, "Control is fixed at start or unavailable for this task")
            s.controls = s.controls.model_copy(update=updates)
        elif cmd.action == "cancel":
            s.cancel.set()
    if cmd.action == "cancel":
        s.abort()
        s.thread.join(1)
    return s.snapshot()


def shutdown():
    with guard:
        running = [s for s in sessions.values() if s.thread.is_alive()]
    for s in running:
        s.abort()
    for s in running:
        s.thread.join(1)


@router.get("/deriva/trajectory/{identifier}")
def trajectory(identifier: str):
    data = saved(identifier)
    path = root() / identifier / "trajectory.json"
    if (
        not data
        or not storage.is_within(path, root())
        or not path.is_file()
        or path.stat().st_size > 2 * 1024**2
        or file_digest(path) != data.get("trajectory_sha256")
    ):
        raise HTTPException(404, "Missing or changed gesture")
    return json.loads(path.read_text())


@router.get("/deriva/modulation/{identifier}")
def modulation(identifier: str, axis: Literal["x", "y", "z", "depth"] = "x"):
    gesture = trajectory(identifier)
    if not gesture.get("frames"):
        raise HTTPException(409, "Trajectory lacks resolved sample-clock positions")
    index = ("x", "y", "z", "depth").index(axis)
    return dict(
        range="bipolar",
        mode="cv",
        duration=gesture["frames"] / RATE,
        points=[
            dict(t=row["frame"] / RATE, value=row["position"][index])
            for row in gesture["keyframes"]
        ],
        lineage=dict(
            parents=["performance-" + identifier],
            axis=axis,
            trajectory_sha256=saved(identifier)["trajectory_sha256"],
        ),
    )


class Replay(Start):
    task: Literal["deriva"] = "deriva"
    offline: bool = True


class Exploration(Start):
    task: Literal["deriva"] = "deriva"
    capture: bool = False


@router.post("/deriva/session")
def explore(req: Exploration):
    result = start(req)
    if result["status"] == "done":
        return result
    s = get(req.request_id)
    s.ready.wait(8)
    return dict(**s.snapshot(), terrain=s.terrain)


@router.get("/deriva/session/{identifier}")
def terrain(identifier: str):
    s = get(identifier)
    if s.req.task != "deriva":
        raise HTTPException(409, "Not a terrain")
    return dict(**s.snapshot(), terrain=s.terrain)


class Target(Strict):
    request_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,72}$")


def apply(req, action):
    state = inspect(req.request_id)
    if state.get("operation", state.get("task")) != "deriva":
        raise HTTPException(409, "Not a terrain")
    return control(req.request_id, Action(action=action))


@router.post("/deriva/record/start")
def record(req: Target):
    return apply(req, "record")


@router.post("/deriva/record/stop")
def stop(req: Target):
    return apply(req, "keep")


@router.post("/deriva/close")
def close(req: Target):
    return apply(req, "cancel")


@router.post("/deriva/rerender")
def replay(req: Replay):
    if not req.replay:
        raise HTTPException(422, "Select a recorded gesture")
    return start(req)


@router.websocket("/deriva/ws")
async def ws(socket: WebSocket, request_id: str):
    from server.main import owner_identity
    from server.security import is_allowed_origin

    owner = owner_identity()
    if (
        not is_allowed_origin(
            socket.headers.get("origin"), socket.headers.get("host"), settings.allowed_hosts
        )
        or owner["mode"] == "workspace"
        and socket.headers.get("X-Khipu-Binding") != owner["binding"]
    ):
        await socket.close(code=1008)
        return
    try:
        s = get(request_id)
        if s.req.task != "deriva" or s.req.offline:
            raise HTTPException(403)
    except HTTPException:
        await socket.close(code=1008)
        return
    await socket.accept()

    async def receive():
        while True:
            msg = await socket.receive_text()
            if len(msg) > 4096:
                raise ValueError("Control too large")
            value = Controls.model_validate_json(msg)
            control(request_id, Action(action="update", controls=value))

    task = asyncio.create_task(receive())
    try:
        while not task.done():
            snap = s.snapshot(max(0, s.index - 1))
            packets = snap.pop("packets")
            meter = packets[-1] if packets else {}
            await socket.send_json(
                dict(**snap, **{"cursor": {k: v for k, v in meter.items() if k != "raw"}})
            )
            if s.status not in ("starting", "running"):
                break
            await asyncio.sleep(1 / 30)
        if task.done():
            task.result()
    except (WebSocketDisconnect, ValueError, RuntimeError, HTTPException):
        pass
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class Collection(Strict):
    consent: Literal[True]


@router.post("/deriva/index/{identifier}")
def collect(identifier: str, permission: Collection):
    from server.akousma_store import open_store, record_generation, organism_lineage_extension

    gesture = trajectory(identifier)
    data = saved(identifier)
    path = root() / identifier / "take.wav"
    if (
        not storage.is_within(path, root())
        or not path.is_file()
        or file_digest(path) != data["sha256"]
    ):
        raise HTTPException(409, "Changed derivative")
    with guard:
        store = open_store()
        try:
            for previous in store.find_by_hash("sha256:" + data["sha256"]):
                if (
                    previous.get("extensions", {}).get("germ.trajectory")
                    == data["trajectory_sha256"]
                ):
                    return dict(akousma_id=previous["akousma_id"])
            parent = gesture.get("source_akousma_id")
            if parent and (
                (store.get(parent) or {}).get("audio", {}).get("content_hash")
                != "sha256:" + gesture["source_asset_sha256"]
            ):
                raise HTTPException(409, "Source record mismatch")
            record = record_generation(
                audio_path=path,
                model=data["model"],
                operation="deriva",
                retain_audio=True,
                extensions={"germ.trajectory": data["trajectory_sha256"]},
                germ_lineage=organism_lineage_extension(data),
                parent_akousma_ids=[parent] if parent else [],
                store=store,
            )
            return dict(akousma_id=record["akousma_id"])
        finally:
            store.close()


class OscSwitch(Target):
    armed: bool


def disarm(s):
    with guard:
        if s.osc:
            s.osc.close()
            s.osc = None


def osc_listener(s, sock):
    while s.osc is sock and not s.cancel.is_set():
        try:
            data, _ = sock.recvfrom(128)
            address = data.split(b"\0", 1)[0]
            n = {b"/deriva/cursor": 4, b"/deriva/orbit": 2, b"/deriva/jitter": 1}.get(address)
            if not n:
                continue
            prefix = address + b"\0" * (4 - len(address) % 4)
            types = b"," + b"f" * n
            prefix += types + b"\0" * (4 - len(types) % 4)
            if data[: -4 * n] != prefix:
                continue
            values = struct.unpack(">" + str(n) + "f", data[-4 * n :])
            params = s.controls.model_dump()
            if n == 4:
                params.update(coords=values, orbit="manual")
            elif n == 2:
                params.update(radius=values[0], speed=values[1], orbit="circle")
            else:
                params.update(jitter=values[0])
            with guard:
                if s.osc is sock:
                    s.controls = Controls.model_validate(params)
        except (TimeoutError, ValueError):
            continue
        except OSError:
            return


@router.post("/deriva/osc")
def osc(cmd: OscSwitch):
    import socket

    with guard:
        s = get(cmd.request_id)
        if s.req.task != "deriva" or s.req.offline or s.status != "running":
            raise HTTPException(409, "Select an active terrain")
        if not cmd.armed:
            disarm(s)
            return {"armed": False}
        if not s.osc:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.bind(("127.0.0.1", 0))
            sock.settimeout(0.25)
            s.osc = sock
            threading.Thread(target=osc_listener, args=(s, sock), daemon=True).start()
        return {"armed": True, "port": s.osc.getsockname()[1]}
