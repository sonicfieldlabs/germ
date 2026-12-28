from __future__ import annotations

import json
import re
import secrets
from contextlib import contextmanager
from copy import deepcopy
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any
from uuid import uuid4

from pydantic import BaseModel

from server.config import Settings
from server.identity import (
    LEGACY_ENGINE_NAME,
    PRODUCT_NAME,
    SOUND_MATTER_CONCEPT,
    SOUND_MATTER_SCALES,
)
from server.schemas import GenerationResult, JobStatus


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def safe_stem(value: str | None, fallback: str = "sa3_output") -> str:
    raw = str(value if value else fallback)
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", raw.strip()).strip("._-")
    if stem:
        return stem[:80]
    if fallback == "":
        return ""
    fallback_stem = re.sub(
        r"[^A-Za-z0-9._-]+",
        "_",
        str(fallback or "sa3_output").strip(),
    ).strip("._-")
    return fallback_stem[:80] or "sa3_output"


def safe_suffix(value: str | None, fallback: str = ".wav") -> str:
    if not value:
        return fallback
    cleaned = re.sub(r"[^A-Za-z0-9]+", "", value.lstrip("."))[:12]
    return f".{cleaned}" if cleaned else fallback


MAX_TRACKED_JOBS = 500
MAX_TRACKED_JOBS_HARD = 1000
JOB_EVICTION_GRACE_SECONDS = 15 * 60
MAX_LINEAGE_CHILD_LOCKS = 512
AUDIO_EXTENSIONS = {
    ".aif",
    ".aiff",
    ".flac",
    ".m4a",
    ".mp3",
    ".ogg",
    ".opus",
    ".wav",
    ".webm",
}
MODEL_FILE_EXTENSIONS = {".bin", ".ckpt", ".gguf", ".mlmodel", ".pt", ".pth", ".safetensors"}
UPLOAD_CHUNK_SIZE = 1024 * 1024


class StorageManager:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.audio_dir = settings.audio_dir
        self.metadata_dir = settings.metadata_dir
        self.upload_dir = settings.upload_dir
        self.scratch_dir = settings.scratch_dir
        self.wavetable_dir = settings.wavetable_dir
        self.wavetable_metadata_dir = settings.wavetable_metadata_dir
        self.wavetable_data_dir = settings.wavetable_data_dir
        self.wavetable_preview_dir = settings.wavetable_preview_dir
        self.micro_biome_dir = settings.micro_biome_dir
        self.cosmoaudition_archive_dir = settings.cosmoaudition_archive_dir
        self.masa_dir = settings.masa_dir
        self.jobs: dict[str, dict[str, Any]] = {}
        self.job_listeners: dict[str, int] = {}
        self._lock = RLock()
        self._lineage_child_locks: OrderedDict[Path, RLock] = OrderedDict()
        self.library_version = 0
        self.ensure_dirs()
        from server.job_journal import JobJournal

        self.job_journal = JobJournal(settings.output_root)
        self._jobs_recovered = False

    @staticmethod
    def _iso_age_seconds(value: Any) -> float | None:
        if not isinstance(value, str) or not value:
            return None
        try:
            timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - timestamp).total_seconds()

    def _evict_old_jobs(self) -> None:
        # dict preserves insertion order; drop the oldest TERMINAL jobs past the
        # cap. Running/queued jobs are protected so a flurry of mock requests
        # cannot evict a long-running job that a WebSocket is still polling.
        # Fresh terminal jobs are also given a short grace period; the dashboard
        # can still be reading their last event or job detail immediately after
        # completion.
        with self._lock:
            if len(self.jobs) <= MAX_TRACKED_JOBS:
                return
            terminal = {"done", "error", "cancelled"}
            for job_id, job in list(self.jobs.items()):
                if len(self.jobs) <= MAX_TRACKED_JOBS:
                    return
                age = self._iso_age_seconds(job.get("updated_at") or job.get("created_at"))
                if (
                    job.get("status") in terminal
                    and job.get("metrics", {}).get("execution_state") not in {"admitted", "running", "cancellation_requested"}
                    and self.job_listeners.get(job_id, 0) <= 0
                    and (age is None or age >= JOB_EVICTION_GRACE_SECONDS)
                ):
                    self.jobs.pop(job_id, None)
                    self.job_listeners.pop(job_id, None)
            # Bound bursts inside the dashboard grace period without evicting
            # queued/running jobs or terminal jobs with active listeners.
            if len(self.jobs) > MAX_TRACKED_JOBS_HARD:
                for job_id, job in list(self.jobs.items()):
                    if len(self.jobs) <= MAX_TRACKED_JOBS_HARD:
                        return
                    if (
                        job.get("status") in terminal
                    and job.get("metrics", {}).get("execution_state") not in {"admitted", "running", "cancellation_requested"}
                        and self.job_listeners.get(job_id, 0) <= 0
                    ):
                        self.jobs.pop(job_id, None)
                        self.job_listeners.pop(job_id, None)

    def ensure_dirs(self) -> None:
        self.audio_dir.mkdir(parents=True, exist_ok=True)
        self.metadata_dir.mkdir(parents=True, exist_ok=True)
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        self.scratch_dir.mkdir(parents=True, exist_ok=True)
        self.wavetable_dir.mkdir(parents=True, exist_ok=True)
        self.wavetable_metadata_dir.mkdir(parents=True, exist_ok=True)
        self.wavetable_data_dir.mkdir(parents=True, exist_ok=True)
        self.wavetable_preview_dir.mkdir(parents=True, exist_ok=True)
        self.micro_biome_dir.mkdir(parents=True, exist_ok=True)
        self.cosmoaudition_archive_dir.mkdir(parents=True, exist_ok=True)
        self.masa_dir.mkdir(parents=True, exist_ok=True)

    def touch_library(self) -> None:
        with self._lock:
            self.library_version += 1

    def new_job(
        self,
        mode: str,
        request_data: dict[str, Any],
        *,
        status: str = "running",
    ) -> str:
        return self.admit_job(mode, request_data, status=status)[0]

    def admit_job(self, mode, request_data, *, status="queued", request_id=None):
        job_id = str(uuid4())
        timestamp = utc_now_iso()
        with self._lock:
            job = {
                "job_id": job_id,
                "status": status,
                "mode": mode,
                "provider": request_data.get("provider"),
                "model": request_data.get("model"),
                "request": request_data,
                "audio_files": [],
                "metadata_files": [],
                "error": None,
                "metrics": {},
                "created_at": timestamp,
                "updated_at": timestamp,
            }
            job, created = self.job_journal.admit(job, request_id)
            job_id = job["job_id"]
            self.jobs[job_id] = job
            self._evict_old_jobs()
        return job_id, created

    def reconcile_interrupted_jobs(self):
        with self._lock:
            if self._jobs_recovered:
                return
            for job in self.job_journal.reconcile(utc_now_iso(), self._recover_pending_pair):
                self.jobs[job["job_id"]] = job
                self.write_job_receipt(job["job_id"])
            self._evict_old_jobs()
            self._jobs_recovered = True

    def request_job_cancellation(self, job_id: str) -> bool:
        with self._lock:
            job = deepcopy(self.jobs.get(job_id) or self.job_journal.get(job_id))
            if not job or job["status"] in {"done", "error"}:
                return False
            job.update(status="cancelled", error="job cancellation requested", updated_at=utc_now_iso())
            job["metrics"] = {**job.get("metrics", {}), "execution_state": "cancellation_requested"}
            self.job_journal.save(job)
            self.jobs[job_id] = job
            return True

    def update_job(
        self,
        job_id: str,
        *,
        status: str | None = None,
        error: str | None = None,
        audio_files: list[str] | None = None,
        metadata_files: list[str] | None = None,
        metrics: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            job = deepcopy(self.jobs.get(job_id) or self.job_journal.get(job_id))
            if not job:
                return
            if status is not None and not (job["status"] == "cancelled" and status != "cancelled"):
                job["status"] = status
            if error is not None:
                job["error"] = error
            if audio_files is not None:
                job["audio_files"] = audio_files
            if metadata_files is not None:
                job["metadata_files"] = metadata_files
            if metrics is not None:
                current_metrics = job.get("metrics") if isinstance(job.get("metrics"), dict) else {}
                job["metrics"] = {**current_metrics, **metrics}
            job["updated_at"] = utc_now_iso()
            self.job_journal.save(job)
            self.jobs[job_id] = job

    def add_job_listener(self, job_id: str) -> int:
        with self._lock:
            count = self.job_listeners.get(job_id, 0) + 1
            self.job_listeners[job_id] = count
            return count

    def remove_job_listener(self, job_id: str) -> int:
        with self._lock:
            count = max(0, self.job_listeners.get(job_id, 0) - 1)
            if count:
                self.job_listeners[job_id] = count
            else:
                self.job_listeners.pop(job_id, None)
            return count

    def relative_path(self, path: str | Path) -> str:
        path = Path(path).resolve()
        try:
            return path.relative_to(self.settings.project_root.resolve()).as_posix()
        except ValueError:
            return path.as_posix()

    def absolute_path(self, path: str | Path) -> str:
        path = Path(path)
        if not path.is_absolute():
            path = self.settings.project_root / path
        return path.resolve().as_posix()

    def resolve_path(self, path: str | Path) -> Path:
        path = Path(path).expanduser()
        if not path.is_absolute():
            path = self.settings.project_root / path
        return path.resolve()

    def resolve_existing_path(self, path: str | Path, *, label: str = "path") -> Path:
        resolved = self.resolve_path(path)
        if not resolved.exists():
            raise FileNotFoundError(f"{label} does not exist: {path}")
        return resolved

    @staticmethod
    def is_within(path: Path, root: Path) -> bool:
        try:
            path.resolve().relative_to(root.resolve())
        except ValueError:
            return False
        return True

    def retained_group(self, path: Path) -> str | None:
        for folder in ("processing", "performances"):
            if self.is_within(path, self.settings.output_root / folder):
                return folder
        return None

    def resolve_existing_metadata_path(self, path: str | Path, *, label: str = "metadata") -> Path:
        resolved = self.resolve_existing_path(path, label=label)
        if not self.is_within(resolved, self.metadata_dir):
            raise PermissionError(f"{label} must be inside the metadata directory: {path}")
        if not resolved.is_file():
            raise ValueError(f"{label} must point to a file: {path}")
        return resolved

    def resolve_existing_input_audio_path(self, path: str | Path, *, label: str = "input audio") -> Path:
        resolved = self.resolve_existing_path(path, label=label)
        allowed_roots = self.settings.allowed_input_roots
        if not any(self.is_within(resolved, root) for root in allowed_roots):
            roots = ", ".join(self.relative_path(root) for root in allowed_roots)
            raise PermissionError(f"{label} must be inside an allowed input root ({roots}): {path}")
        if not resolved.is_file():
            raise ValueError(f"{label} must point to a file: {path}")
        if resolved.suffix.lower() not in AUDIO_EXTENSIONS:
            raise ValueError(f"{label} must be an audio file: {path}")
        return resolved

    def resolve_existing_model_file_path(self, path: str | Path, *, label: str = "model file") -> Path:
        resolved = self.resolve_existing_path(path, label=label)
        allowed_roots = self.settings.allowed_model_roots
        if not any(self.is_within(resolved, root) for root in allowed_roots):
            roots = ", ".join(self.relative_path(root) for root in allowed_roots)
            raise PermissionError(f"{label} must be inside an allowed model root ({roots}): {path}")
        if resolved.suffix.lower() not in MODEL_FILE_EXTENSIONS:
            raise ValueError(f"{label} has an unsupported extension: {path}")
        if not resolved.is_file():
            raise ValueError(f"{label} must point to a file: {path}")
        return resolved

    @staticmethod
    def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        try:
            temp_path.write_text(
                json.dumps(data, indent=2, sort_keys=True, allow_nan=False),
                encoding="utf-8",
            )
            temp_path.replace(path)
        finally:
            temp_path.unlink(missing_ok=True)

    def write_json_atomic(
        self,
        path: str | Path,
        data: dict[str, Any],
        *,
        touch_library: bool = False,
    ) -> None:
        with self._lock:
            self._write_json_atomic(Path(path), data)
            if touch_library:
                self.library_version += 1

    def reserve_paths(
        self,
        *,
        request: BaseModel,
        mode: str,
        job_id: str,
        count: int = 1,
        extension: str = ".wav",
    ) -> list[tuple[Path, Path]]:
        data = request.model_dump(exclude={"job_id"})
        prompt = data.get("prompt", "")
        fallback = f"{mode}_{safe_stem(prompt, 'audio')}"
        base = safe_stem(data.get("output_name"), fallback=fallback)
        short = job_id.split("-")[0]

        paths: list[tuple[Path, Path]] = []
        for index in range(count):
            suffix = "" if count == 1 else f"_{index + 1:02d}"
            stem = f"{base}_{short}{suffix}"
            audio_path = self.audio_dir / f"{stem}{extension}"
            metadata_path = self.metadata_dir / f"{stem}.json"
            if any(p.exists() or p.is_symlink() for p in (audio_path, metadata_path)):
                # A short display id can collide with an older job, including
                # a successful render followed by a failed context recheck.
                stem += "_" + uuid4().hex
                audio_path = self.audio_dir / f"{stem}{extension}"
                metadata_path = self.metadata_dir / f"{stem}.json"
            paths.append((audio_path, metadata_path))
        return paths

    @contextmanager
    def staged_audio(self, destination: Path):
        """A partial encoder write stays outside the indexed library."""
        scratch = self.scratch_dir / (uuid4().hex + destination.suffix)
        try:
            yield scratch
            scratch.replace(destination)
        finally:
            scratch.unlink(missing_ok=True)

    @staticmethod
    def discard_uncommitted(paths) -> None:
        """The atomic metadata publication commits a take, including companions."""
        for audio, metadata in paths:
            try:
                metadata.lstat()
            except FileNotFoundError:
                audio.unlink(missing_ok=True)

    @staticmethod
    def _retain_pair(job, audio, metadata):
        for key, path in (("audio_files", audio), ("metadata_files", metadata)):
            if path and path not in job[key]:
                job[key].append(path)

    @staticmethod
    def _mark_partial_batch(job):
        requested = job["request"].get("batch_size", 1)
        if isinstance(requested, int) and 0 < len(job["audio_files"]) < requested:
            job["metrics"]["partial_batch"] = {
                "requested": requested, "committed": len(job["audio_files"]),
            }

    def _recover_pending_pair(self, job):
        pair = job.pop("pending_artifact", None)
        if not pair:
            return
        audio, metadata = pair
        path = self.resolve_path(metadata)
        try:
            if not self.is_within(path, self.metadata_dir) or path.stat().st_size > 10_000_000:
                raise ValueError
            record = json.loads(path.read_bytes())
            if (not isinstance(record, dict) or record.get("generation_job_id") != job["job_id"]
                    or record.get("output_audio_path") != audio
                    or record.get("metadata_path") != metadata
                    or (audio and not self.resolve_path(audio).is_file())):
                raise ValueError
        except (OSError, ValueError, RecursionError):
            job["metrics"]["unconfirmed_artifact"] = metadata
            return
        self._retain_pair(job, audio, metadata)
        self._retain_render(job, record)
        self._mark_partial_batch(job)

    @staticmethod
    def _retain_render(job, record):
        if record.get("status") != "done" or not record.get("rendered_audio"):
            return
        renders = job["metrics"].setdefault("renders", [])
        renders.append({
            "index": len(renders),
            **record["rendered_audio"],
            "controls": record.get("execution_controls", {}),
            **{key: record[key] for key in ("effective_loras", "mlx_profile", "mlx_profiles") if key in record},
        })

    def write_metadata(
        self,
        *,
        metadata_path: str | Path,
        request: BaseModel,
        mode: str,
        provider: str,
        model: str,
        seed: int | None,
        output_audio_path: str | Path | None,
        sample_rate: int | None,
        status: str,
        error: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        job = self.get_job(getattr(request, "job_id", None))
        if status == "done" and job and job.status == "cancelled":
            status = "cancelled"
            error = "completion arrived after cancellation request; output bytes retained"
        request_data = request.model_dump(exclude={"job_id"})
        if status == "done":
            from server.memory_policy import validate_context
            validate_context(request_data.get("generation_context") or {})
        request_data["lora"] = self._compact_lora_specs(request_data.get("lora", []))
        runtime = self._runtime_from_provider(provider)
        germinator_mode = self._germinator_mode(mode)
        lineage = self._lineage_metadata(
            request_data=request_data,
            mode=mode,
            germinator_mode=germinator_mode,
            provider=provider,
            model=model,
            seed=seed,
            output_audio_path=output_audio_path,
            metadata_path=metadata_path,
        )
        lora_strains = []
        for item in request_data.get("lora", []):
            if not isinstance(item, dict):
                continue
            strain = {
                key: item.get(key)
                for key in (
                    "id",
                    "name",
                    "path",
                    "strength",
                    "step_range",
                    "tags",
                    "author",
                    "license",
                    "source_dataset",
                    "prompt_vocabulary",
                    "recommended_modules",
                    "provenance_notes",
                    "metadata",
                )
                if item.get(key) not in (None, "", [], {})
            }
            strain["enabled"] = item.get("enabled", True)
            lora_strains.append(strain)
        raw_source = request_data.get("source") if isinstance(request_data.get("source"), dict) else {}
        latent_file = request_data.get("latent_file")
        latent_fingerprint = request_data.get("latent_fingerprint")
        latents = request_data.get("latents") if isinstance(request_data.get("latents"), dict) else {}
        if latent_file or latent_fingerprint:
            latents = {
                **latents,
                "file": latent_file or latents.get("file"),
                "fingerprint": latent_fingerprint or latents.get("fingerprint"),
            }
        if not latents and output_audio_path:
            latents = {
                "status": "deferred",
                "encoder": "SAME",
                "source_audio_path": self.relative_path(output_audio_path),
            }
        source_metadata = {
            **raw_source,
            "type": lineage.get("source_type")
            or raw_source.get("type")
            or ("audio" if request_data.get("input_audio_path") else "prompt"),
            "audio_path": request_data.get("input_audio_path") or raw_source.get("audio_path"),
            "parent_ids": lineage["parents"],
            "parent_branch": lineage.get("parent_branch"),
        }
        metadata = {
            "app": PRODUCT_NAME,
            "product": PRODUCT_NAME,
            "legacy_app": LEGACY_ENGINE_NAME,
            "concept": SOUND_MATTER_CONCEPT,
            "sound_matter_scales": SOUND_MATTER_SCALES,
            "engine": self.settings.engine_name,
            "provider": provider,
            "runtime": runtime,
            "model": model,
            "mode": mode,
            "technical_mode": mode,
            "germinator_mode": germinator_mode,
            "prompt": request_data.get("prompt"),
            "negative_prompt": request_data.get("negative_prompt"),
            "base_prompt": request_data.get("base_prompt"),
            "modulated_prompt": request_data.get("modulated_prompt"),
            "base_negative_prompt": request_data.get("base_negative_prompt"),
            "modulated_negative_prompt": request_data.get("modulated_negative_prompt"),
            "modulators": request_data.get("modulators", []),
            "semantic_layers": request_data.get("semantic_layers", []),
            "semantic_effects": request_data.get("semantic_effects", []),
            "generation_context": request_data.get("generation_context", {}),
            "control_routes": request_data.get("control_routes", []),
            "control_snapshots": request_data.get("control_snapshots", []),
            "control_sources": request_data.get("control_sources", []),
            "prompt_weight": request_data.get("prompt_weight"),
            "negative_prompt_weight": request_data.get("negative_prompt_weight"),
            "seed_drift": request_data.get("seed_drift"),
            "batch_spread": request_data.get("batch_spread"),
            "inpaint_density": request_data.get("inpaint_density"),
            "mask_feather": request_data.get("mask_feather"),
            "continuation_divergence": request_data.get("continuation_divergence"),
            "brightness_language": request_data.get("brightness_language"),
            "lora_strength": request_data.get("lora_strength"),
            "region_roles": request_data.get("region_roles", []),
            "preserve_ranges": request_data.get("preserve_ranges", []),
            "accent_ranges": request_data.get("accent_ranges", []),
            "forbidden_ranges": request_data.get("forbidden_ranges", []),
            "seed_ranges": request_data.get("seed_ranges", []),
            "texture_ranges": request_data.get("texture_ranges", []),
            "variation_ranges": request_data.get("variation_ranges", []),
            "bridge_ranges": request_data.get("bridge_ranges", []),
            "silence_ranges": request_data.get("silence_ranges", []),
            "genetic_identities": request_data.get("genetic_identities", []),
            "generation_sequences": request_data.get("generation_sequences", []),
            "source": source_metadata,
            "source_type": source_metadata["type"],
            "duration": request_data.get("duration"),
            "steps": request_data.get("steps"),
            "cfg_scale": request_data.get("cfg_scale"),
            "seed": seed,
            "batch_size": request_data.get("batch_size"),
            "init_noise_level": request_data.get("init_noise_level"),
            "morph_depth": request_data.get("init_noise_level"),
            "inpaint_ranges": request_data.get("inpaint_ranges", []),
            "input_audio_path": request_data.get("input_audio_path"),
            "source_audio_path": request_data.get("input_audio_path"),
            "output_audio_path": (
                self.relative_path(output_audio_path) if output_audio_path else None
            ),
            "absolute_output_audio_path": self.absolute_path(output_audio_path)
            if output_audio_path
            else None,
            "metadata_path": self.relative_path(metadata_path),
            "absolute_metadata_path": self.absolute_path(metadata_path),
            "sample_rate": sample_rate,
            "created_at": utc_now_iso(),
            "status": status,
            "error": error,
            "lora": request_data.get("lora", []),
            "lora_strains": lora_strains,
            "strain_stack": lora_strains,
            "culture_id": request_data.get("culture_id"),
            "tags": request_data.get("tags", []),
            "notes": request_data.get("notes") or "",
            "ratings": request_data.get("ratings") if isinstance(request_data.get("ratings"), dict) else {},
            "latents": latents,
            "latent_file": latent_file or latents.get("file"),
            "latent_fingerprint": latent_fingerprint or latents.get("fingerprint"),
            "waveform_preview": request_data.get("waveform_preview") or (
                {
                    "type": "deferred",
                    "audio_path": self.relative_path(output_audio_path),
                }
                if output_audio_path
                else None
            ),
            "audio": {
                "path": self.relative_path(output_audio_path) if output_audio_path else None,
                "absolute_path": self.absolute_path(output_audio_path) if output_audio_path else None,
                "sample_rate": sample_rate,
                "duration": request_data.get("duration"),
            },
            "sound_id": lineage["id"],
            "parents": lineage["parents"],
            "children": lineage["children"],
            "operation": lineage["operation"],
            "operation_params": lineage["operation_params"],
            "parent_branch": lineage.get("parent_branch"),
            "source_region": lineage.get("region"),
            "lineage": lineage,
            "earworm": {
                "protocol": "earworm",
                "version": "0.1",
                "session_id": f"sess_{lineage['id']}",
                "asset_id": f"asset_{lineage['id']}",
                "provenance_id": f"prov_{lineage['id']}",
                "export_route": "/earworm/export",
            },
            "request": request_data if status == "error" else None,
        }
        if extra:
            metadata.update(extra)

        if status=="done" and output_audio_path:
            from server.measurements import excerpt
            try:
                metadata["audio_excerpt"]=excerpt(self.resolve_path(output_audio_path))
            except (OSError, RuntimeError, ValueError):
                metadata["audio_excerpt"]={}
            from server.generation.capabilities import effective
            metadata["execution_controls"] = effective(provider, model, request_data, seed, metadata)
            evidence = metadata["audio_excerpt"]
            if evidence:
                rendered = dict(
                    sample_rate=evidence["sampleRate"], channels=evidence["channels"],
                    frames=evidence["sourceFrames"], duration=evidence["sourceFrames"] / evidence["sampleRate"],
                )
                metadata.update(requested_duration=request_data.get("duration"), rendered_audio=rendered,
                                duration=rendered["duration"], sample_rate=rendered["sample_rate"])
                metadata["audio"].update(rendered)
        metadata_path = Path(metadata_path)
        initial_akousmata = self._initial_akousmata_state(request_data)
        metadata["akousmata"] = initial_akousmata
        initial_masa = self._initial_masa_state(
            status=status,
            output_audio_path=output_audio_path,
        )
        metadata["masa_contracts"] = request_data.get("masa_contracts", ["masa/0.2.0"])
        metadata["generation_job_id"] = getattr(request, "job_id", None)
        metadata["generation_lifecycle"] = {
            "job_id": job.job_id if job else None,
            "admitted_at": job.created_at if job else None,
            "job_status_at_write": job.status if job else "untracked",
            "output_status": status,
            "metrics_at_write": dict(job.metrics) if job else {},
        }
        metadata["masa"] = initial_masa
        with self._lock:
            # Journal intent first. A process exit between rename and the next
            # job update can then be resolved by checking this exact record.
            tracked = self.jobs.get(job.job_id) if job else None
            if tracked and tracked["status"] == "cancelled" and status == "done":
                # Cancellation may win while lineage/metadata is being built.
                status = "cancelled"
                metadata.update(status=status, error="cancelled before metadata commit")
                metadata["generation_lifecycle"].update(job_status_at_write=status, output_status=status)
                metadata["masa"] = initial_masa = self._initial_masa_state(
                    status=status, output_audio_path=output_audio_path,
                )
            pair = (metadata["output_audio_path"], metadata["metadata_path"])
            if tracked:
                self.job_journal.save({**tracked, "pending_artifact": pair})
            self._write_json_atomic(metadata_path, metadata)
            if tracked:
                self._retain_pair(tracked, *pair)
                self._retain_render(tracked, metadata)
            self.library_version += 1

        # Commit the local sound before touching shared memory. If this
        # optional companion write succeeds, annotate the already-valid local
        # record; a failure to rewrite that annotation must not delete audio
        # or leave Akousmata pointing at a rolled-back render.
        metadata["akousmata"] = self._remember_generation_as_akousma(
            metadata=metadata,
            request_data=request_data,
            output_audio_path=output_audio_path,
            status=status,
        )
        if metadata["akousmata"].get("akousma_id"):
            metadata["akousma_id"] = metadata["akousmata"]["akousma_id"]
        metadata["masa"] = self._write_masa_sidecar(
            metadata=metadata,
            metadata_path=metadata_path,
            status=status,
            output_audio_path=output_audio_path,
        )
        if metadata["akousmata"] != initial_akousmata or metadata["masa"] != initial_masa:
            try:
                with self._lock:
                    self._write_json_atomic(metadata_path, metadata)
                    self.library_version += 1
            except (OSError, TypeError, ValueError):
                pass

        if output_audio_path:
            self._append_lineage_child(
                lineage.get("parent_metadata_paths") or [],
                lineage["id"],
            )
        return metadata

    def _initial_masa_state(
        self,
        *,
        status: str,
        output_audio_path: str | Path | None,
    ) -> dict[str, Any]:
        if not self.settings.masa_sidecars_enabled:
            return {"status": "disabled", "requested": False}
        if status != "done" or not output_audio_path:
            return {
                "status": "not_recorded",
                "requested": True,
                "reason": f"generation_status:{status}",
            }
        from server.masa_bridge import MASA_VERSION

        return {"status": "pending", "requested": True, "version": MASA_VERSION}

    def _write_masa_sidecar(
        self,
        *,
        metadata: dict[str, Any],
        metadata_path: Path,
        status: str,
        output_audio_path: str | Path | None,
    ) -> dict[str, Any]:
        initial = self._initial_masa_state(
            status=status,
            output_audio_path=output_audio_path,
        )
        if initial["status"] != "pending":
            return initial
        try:
            from server.masa_bridge import MASA_VERSION, build_generation_record, sidecar_path_for
            from server.schemas import validate_json_compatible

            if "masa/0.2.0" not in metadata.get("masa_contracts", ["masa/0.2.0"]):
                return {**initial, "status": "not_negotiated", "reason": "No shared MASA generation contract"}
            from hashlib import sha256
            path = self.resolve_existing_path(output_audio_path)
            if not self.is_within(path, self.settings.output_root):
                raise ValueError("Generation output must remain inside the owner output directory")
            digest = sha256()
            length = 0
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
                    length += len(chunk)
            integrity = {"state": "known", "value": {"algorithm": "sha-256", "digest": digest.hexdigest(), "byteLength": length, "status": "verified", "verifiedAt": utc_now_iso()}}
            metadata["output_integrity"] = integrity
            record = build_generation_record(metadata)
            validate_json_compatible(record, label="MASA sidecar")
            sidecar_path = sidecar_path_for(metadata_path, self.settings.masa_dir)
            with self._lock:
                self._write_json_atomic(sidecar_path, record)
            return {
                "status": "written",
                "requested": True,
                "version": MASA_VERSION,
                "record_id": record["id"],
                "receipt_id": record["history"]["events"][-1]["id"],
                "output_sha256": digest.hexdigest(),
                "negotiated_contract": "masa/0.2.0",
                "profiles": record["profiles"],
                "representation_id": record["representations"][-1]["id"],
                "sidecar_path": self.relative_path(sidecar_path),
                "canonical_identity": "sound_id",
            }
        except Exception as exc:
            # A MASA sidecar is an optional interoperability account. It may
            # report failure, but must never invalidate a successfully
            # committed GERM sound or mutate Sonic Lineage identity.
            return {
                **initial,
                "status": "error",
                "error": str(exc)[:2_000],
            }

    def _initial_akousmata_state(self, request_data: dict[str, Any]) -> dict[str, Any]:
        requested = bool(request_data.get("remember_to_akousmata"))
        source = request_data.get("source") if isinstance(request_data.get("source"), dict) else {}
        parents = self._string_list(request_data.get("parent_akousma_ids"))
        source_akousma_id = source.get("akousma_id")
        if isinstance(source_akousma_id, (str, int)) and not isinstance(source_akousma_id, bool):
            source_akousma_id = str(source_akousma_id).strip()[:256]
            if source_akousma_id and source_akousma_id not in parents:
                parents.append(source_akousma_id)
        return {
            "status": "pending" if requested else "not_requested",
            "requested": requested,
            "parent_akousma_ids": parents,
        }

    def _remember_generation_as_akousma(
        self,
        *,
        metadata: dict[str, Any],
        request_data: dict[str, Any],
        output_audio_path: str | Path | None,
        status: str,
    ) -> dict[str, Any]:
        state = self._initial_akousmata_state(request_data)
        requested = state["requested"]
        source = request_data.get("source") if isinstance(request_data.get("source"), dict) else {}
        parents = state["parent_akousma_ids"]
        if not requested:
            return state
        if status != "done" or not output_audio_path:
            return {**state, "status": "not_recorded", "reason": f"generation_status:{status}"}

        try:
            from server.akousma_store import (
                _extract_source_genesis_refs,
                open_store,
                organism_lineage_extension,
                record_generation,
            )
            from server.memory_policy import validate_context
            validate_context(request_data.get("generation_context") or {})

            if isinstance(source.get("derivation"), dict):
                from server.generation_workflow import check_sources
                with open_store() as current_store:
                    check_sources(current_store, source["derivation"])
            listening_context = request_data.get("listening_context")
            listening = (
                {
                    "germ.prompt-source": {
                        "summary": "Prompt and provenance context used to cultivate this sound.",
                        "source": source,
                        "context": listening_context,
                    }
                }
                if source or listening_context
                else {}
            )
            generation_context = request_data.get("generation_context")
            prompt_contract = (
                generation_context.get("prompt_contract")
                if isinstance(generation_context, dict)
                and isinstance(generation_context.get("prompt_contract"), dict)
                else None
            )
            extensions = {"germ.prompt-contract": prompt_contract} if prompt_contract else {}
            simulation = (metadata.get("synthesis") or {}).get("simulated")
            if simulation:
                extensions["germ.simulated"] = simulation
            source_genesis_ids: list[str] = []
            for candidate_source in (
                source,
                prompt_contract.get("source") if isinstance(prompt_contract, dict) else None,
                (
                    listening_context.get("prompt_handoff", {}).get("source")
                    if isinstance(listening_context, dict)
                    and isinstance(listening_context.get("prompt_handoff"), dict)
                    else None
                ),
            ):
                source_genesis_ids.extend(_extract_source_genesis_refs(candidate_source))
            record = record_generation(
                designed=bool(simulation),
                audio_path=output_audio_path,
                prompt=str(metadata.get("prompt") or ""),
                model=str(metadata.get("model") or ""),
                operation=str(metadata.get("operation") or metadata.get("mode") or "generate"),
                params=(
                    metadata.get("operation_params")
                    if isinstance(metadata.get("operation_params"), dict)
                    else {}
                ),
                parent_akousma_ids=parents,
                source_genesis_ids=sorted(set(source_genesis_ids)) or None,
                relations=(
                    request_data.get("akousma_relations")
                    if isinstance(request_data.get("akousma_relations"), list)
                    else []
                ),
                listening=listening,
                tags=[str(tag) for tag in request_data.get("tags") or []],
                extensions=extensions,
                summary=request_data.get("akousma_summary") or None,
                session_id=(metadata.get("earworm") or {}).get("session_id"),
                germ_lineage=organism_lineage_extension(metadata),
                covenant=(
                    request_data.get("covenant")
                    if isinstance(request_data.get("covenant"), dict)
                    else None
                ),
            )
            return {
                **state,
                "status": "remembered",
                "akousma_id": record["akousma_id"],
                "contract": record.get("schema_version"),
            }
        except Exception as exc:
            # Audio generation succeeded.  Memory is an explicit companion
            # write and must report failure without disguising the valid sound.
            return {**state, "status": "error", "error": str(exc)[:2_000]}

    def _lineage_metadata(
        self,
        *,
        request_data: dict[str, Any],
        mode: str,
        germinator_mode: str,
        provider: str,
        model: str,
        seed: int | None,
        output_audio_path: str | Path | None,
        metadata_path: str | Path,
    ) -> dict[str, Any]:
        raw = request_data.get("lineage") if isinstance(request_data.get("lineage"), dict) else {}
        sound_id = str(raw.get("id") or f"sound_{Path(metadata_path).stem}").strip()[:256]
        if not sound_id:
            sound_id = f"sound_{Path(metadata_path).stem}"[:256]
        parents = self._string_list(raw.get("parents"))
        children = self._string_list(raw.get("children"))
        operation = str(raw.get("operation") or germinator_mode or mode).strip()[:200]
        operation_params = raw.get("operation_params") if isinstance(raw.get("operation_params"), dict) else {}
        operation_params = {
            "prompt": request_data.get("prompt"),
            "negative_prompt": request_data.get("negative_prompt"),
            "base_prompt": request_data.get("base_prompt"),
            "modulated_prompt": request_data.get("modulated_prompt"),
            "base_negative_prompt": request_data.get("base_negative_prompt"),
            "modulated_negative_prompt": request_data.get("modulated_negative_prompt"),
            "modulators": request_data.get("modulators", []),
            "semantic_layers": request_data.get("semantic_layers", []),
            "semantic_effects": request_data.get("semantic_effects", []),
            "generation_context": request_data.get("generation_context", {}),
            "control_routes": request_data.get("control_routes", []),
            "control_snapshots": request_data.get("control_snapshots", []),
            "control_sources": request_data.get("control_sources", []),
            "prompt_weight": request_data.get("prompt_weight"),
            "negative_prompt_weight": request_data.get("negative_prompt_weight"),
            "seed_drift": request_data.get("seed_drift"),
            "batch_spread": request_data.get("batch_spread"),
            "inpaint_density": request_data.get("inpaint_density"),
            "mask_feather": request_data.get("mask_feather"),
            "continuation_divergence": request_data.get("continuation_divergence"),
            "brightness_language": request_data.get("brightness_language"),
            "lora_strength": request_data.get("lora_strength"),
            "seed": seed,
            "model": model,
            "provider": provider,
            "duration": request_data.get("duration"),
            "steps": request_data.get("steps"),
            "cfg_scale": request_data.get("cfg_scale"),
            "init_noise_level": request_data.get("init_noise_level"),
            "inpaint_ranges": request_data.get("inpaint_ranges", []),
            "region_roles": request_data.get("region_roles", []),
            "preserve_ranges": request_data.get("preserve_ranges", []),
            "accent_ranges": request_data.get("accent_ranges", []),
            "forbidden_ranges": request_data.get("forbidden_ranges", []),
            "seed_ranges": request_data.get("seed_ranges", []),
            "texture_ranges": request_data.get("texture_ranges", []),
            "variation_ranges": request_data.get("variation_ranges", []),
            "bridge_ranges": request_data.get("bridge_ranges", []),
            "silence_ranges": request_data.get("silence_ranges", []),
            "genetic_identities": request_data.get("genetic_identities", []),
            "generation_sequences": request_data.get("generation_sequences", []),
            "source_duration": request_data.get("source_duration"),
            "target_duration": request_data.get("target_duration"),
            "lora": request_data.get("lora", []),
            "latents": request_data.get("latents") if isinstance(request_data.get("latents"), dict) else {},
            "latent_file": request_data.get("latent_file"),
            "latent_fingerprint": request_data.get("latent_fingerprint"),
            **operation_params,
        }
        operation_params = {
            key: value for key, value in operation_params.items() if value not in (None, "")
        }
        lineage = {
            **raw,
            "id": sound_id,
            "parents": parents,
            "children": children,
            "operation": operation,
            "operation_params": operation_params,
            "prompt": request_data.get("prompt"),
            "seed": seed,
            "model": model,
            "provider": provider,
            "lora_strains": request_data.get("lora", []),
            "latents": request_data.get("latents") if isinstance(request_data.get("latents"), dict) else {},
            "latent_file": request_data.get("latent_file"),
            "latent_fingerprint": request_data.get("latent_fingerprint"),
            "audio_path": self.relative_path(output_audio_path) if output_audio_path else None,
            "metadata_path": self.relative_path(metadata_path),
            "parent_metadata_paths": self._string_list(raw.get("parent_metadata_paths")),
            "parent_branch": raw.get("parent_branch"),
            "region": raw.get("region") or raw.get("source_region"),
        }
        return lineage

    @staticmethod
    def _string_list(value: Any) -> list[str]:
        if not isinstance(value, list):
            return []
        values: list[str] = []
        for item in value:
            if not isinstance(item, (str, int, float)) or isinstance(item, bool):
                continue
            cleaned = str(item).strip()[:500]
            if cleaned and cleaned not in values:
                values.append(cleaned)
        return values[:512]

    @staticmethod
    def _compact_lora_specs(value: Any) -> list[dict[str, Any]]:
        if not isinstance(value, list):
            return []
        specs: list[dict[str, Any]] = []
        for item in value:
            if not isinstance(item, dict):
                continue
            spec = {
                key: item.get(key)
                for key in (
                    "path",
                    "id",
                    "name",
                    "strength",
                    "step_range",
                    "tags",
                    "author",
                    "license",
                    "source_dataset",
                    "prompt_vocabulary",
                    "recommended_modules",
                    "provenance_notes",
                    "metadata",
                )
                if item.get(key) not in (None, "", [], {})
            }
            if item.get("enabled") is False:
                spec["enabled"] = False
            if spec:
                specs.append(spec)
        return specs

    def _append_lineage_child(self, parent_metadata_paths: list[str], child_id: str) -> None:
        for parent_metadata_path in parent_metadata_paths:
            try:
                path = self.resolve_existing_metadata_path(
                    parent_metadata_path,
                    label="parent metadata",
                )
                if path.suffix.lower() != ".json":
                    continue
            except (FileNotFoundError, PermissionError, OSError):
                continue
            lock = self._lineage_child_lock(path)
            with lock:
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except (
                    FileNotFoundError,
                    PermissionError,
                    UnicodeError,
                    json.JSONDecodeError,
                    RecursionError,
                    OSError,
                ):
                    continue
                if not isinstance(data, dict):
                    continue
                children = self._string_list(data.get("children"))
                if child_id not in children:
                    children.append(child_id)
                data["children"] = children
                lineage = data.get("lineage") if isinstance(data.get("lineage"), dict) else {}
                lineage["children"] = children
                data["lineage"] = lineage
                try:
                    self._write_json_atomic(path, data)
                except (OSError, TypeError, ValueError):
                    continue

    def _lineage_child_lock(self, path: Path) -> RLock:
        key = path.resolve()
        with self._lock:
            lock = self._lineage_child_locks.get(key)
            if lock is None:
                lock = RLock()
                self._lineage_child_locks[key] = lock
            else:
                self._lineage_child_locks.move_to_end(key)
            self._prune_lineage_child_locks()
            return lock

    def _prune_lineage_child_locks(self) -> None:
        if len(self._lineage_child_locks) <= MAX_LINEAGE_CHILD_LOCKS:
            return
        for key in list(self._lineage_child_locks):
            if len(self._lineage_child_locks) <= MAX_LINEAGE_CHILD_LOCKS:
                return
            if not key.exists():
                self._lineage_child_locks.pop(key, None)
        while len(self._lineage_child_locks) > MAX_LINEAGE_CHILD_LOCKS:
            self._lineage_child_locks.popitem(last=False)

    @staticmethod
    def _germinator_mode(mode: str) -> str:
        return {
            "text-to-audio": "germinate",
            "audio-to-audio": "mutate",
            "inpainting": "prune",
            "continuation": "propagate",
            "time-render": "harvest",
            "audio-time-pitch": "time_pitch",
        }.get(mode, "archive")

    @staticmethod
    def _runtime_from_provider(provider: str) -> str:
        return {
            "stable_audio_python": "python",
            "stable_audio_mlx": "mlx",
            "stability_api": "api",
            "mock": "mock",
        }.get(provider, provider)

    def write_error_metadata(
        self,
        *,
        request: BaseModel,
        mode: str,
        job_id: str,
        error: str,
        provider: str | None = None,
        model: str | None = None,
    ) -> GenerationResult:
        error = str(error)[:10_000]
        metadata_path = self.reserve_paths(request=request, mode=mode, job_id=job_id)[0][1]
        request_data = request.model_dump(exclude={"job_id"})
        provider = provider or request_data.get("provider", "unknown")
        model = model or request_data.get("model", "unknown")
        self.write_metadata(
            metadata_path=metadata_path,
            request=request,
            mode=mode,
            provider=provider,
            model=model,
            seed=request_data.get("seed"),
            output_audio_path=None,
            sample_rate=None,
            status="error",
            error=error,
        )
        result = GenerationResult(
            job_id=job_id,
            status="error",
            audio_files=[],
            metadata_files=[self.relative_path(metadata_path)],
            seed=request_data.get("seed"),
            duration=request_data.get("duration"),
            sample_rate=None,
            error=error,
            provider=provider,
            model=model,
            mode=mode,
        )
        self.record_result(result)
        return result

    def record_result(self, result: GenerationResult) -> None:
        with self._lock:
            job = deepcopy(self.jobs.get(result.job_id) or self.job_journal.get(result.job_id))
            if not job:
                timestamp = utc_now_iso()
                job = {
                    "job_id": result.job_id,
                    "status": result.status,
                    "mode": result.mode or "unknown",
                    "provider": result.provider,
                    "model": result.model,
                    "request": {},
                    "audio_files": [],
                    "metadata_files": [],
                    "error": None,
                    "metrics": {},
                    "created_at": timestamp,
                    "updated_at": timestamp,
                }
                self.job_journal.admit(job)
                self.jobs[result.job_id] = job
                self._evict_old_jobs()
            late_result = job["status"] == "cancelled" and result.status != "cancelled"
            if not late_result:
                job["status"] = result.status
            else:
                job["metrics"] = {**job.get("metrics", {}), "late_provider_status": result.status}
            job["provider"] = result.provider
            job["model"] = result.model
            job["mode"] = result.mode or job.get("mode", "unknown")
            for key in ("audio_files", "metadata_files"):
                # Preserve provider order on success and earlier committed takes
                # when an error result supplies only a diagnostic record.
                supplied = getattr(result, key)
                earlier = job[key]
                paths = supplied + earlier if result.status == "done" else earlier + supplied
                job[key] = list(dict.fromkeys(paths))
                setattr(result, key, list(job[key]))
            renders=job.get("metrics",{}).get("renders",[])
            if renders and result.status=="done":
                result.duration=renders[0]["duration"]
                result.sample_rate=renders[0]["sample_rate"]
            self._mark_partial_batch(job)
            direct = job["metrics"].get("execution_state", "created") == "created"
            if direct:
                job["metrics"]["execution_state"] = "settled"
            elif job["status"] == "cancelled":
                job["metrics"]["provider_result_recorded"] = True
            if not late_result:
                job["error"] = result.error
            job["updated_at"] = utc_now_iso()
            self.job_journal.save(job)
            self.jobs[result.job_id] = job
            self._evict_old_jobs()
            if direct:
                self.write_job_receipt(result.job_id)

    def relocate_job_output(self, metadata, old_audio, old_metadata, new_audio, new_metadata):
        """Update live locators atomically, retaining the original receipt on disk."""
        job_id = metadata.get("generation_job_id")
        if not isinstance(job_id, str) or not job_id:
            return
        with self._lock:
            job = deepcopy(self.jobs.get(job_id) or self.job_journal.get(job_id))
            if not job:
                return  # Legacy metadata with no journal entry.
            original = job.setdefault("recorded_paths", {
                key: job[key].copy() for key in ("audio_files", "metadata_files")
            })
            for key, old, new in (
                ("audio_files", old_audio, new_audio), ("metadata_files", old_metadata, new_metadata)
            ):
                index = job[key].index(self.relative_path(old))
                job[key][index] = self.relative_path(new)
            sound_id = metadata.get("sound_id")
            if sound_id:
                job.setdefault("relocated_outputs", {})[sound_id] = [
                    self.relative_path(new_audio), self.relative_path(new_metadata),
                ]
            if all(job[key] == original[key] for key in original):
                job.pop("recorded_paths")
            job["updated_at"] = utc_now_iso()
            self.job_journal.save(job)
            self.jobs[job_id] = job
            self._evict_old_jobs()

    def job_receipt_path(self, job_id: str) -> Path:
        from hashlib import sha256
        return self.settings.output_root / "job-receipts" / (sha256(job_id.encode()).hexdigest() + ".json")

    def read_job_receipt(self, job_id: str) -> dict:
        path = self.job_receipt_path(job_id)
        import os
        import stat
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size > 1024 * 1024:
                raise ValueError("Lifecycle receipt exceeds read limit or is not regular")
            payload = stream.read(1024 * 1024 + 1)
            after = os.fstat(stream.fileno())
        if len(payload) > 1024 * 1024 or (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError("Lifecycle receipt changed during read")
        value = json.loads(payload)
        if not isinstance(value, dict) or value.get("job_id") != job_id or value.get("contract") != "germ/job-lifecycle/v0.1":
            raise ValueError("Lifecycle receipt identity mismatch")
        # Project a rename only if the retained evidence matches the journal.
        # Keep the originally recorded paths and timestamp inspectable.
        with self._lock:
            job = self.jobs.get(job_id) or self.job_journal.get(job_id)
            original = job and job.get("recorded_paths")
            if original and all(value.get(key) == paths for key, paths in original.items()):
                value["recorded_paths"] = deepcopy(original)
                for key in original:
                    value[key] = job[key].copy()
        return value

    def write_job_receipt(self, job_id: str) -> None:
        """Persist owner lifecycle evidence without copying source prose or resuming jobs."""
        from hashlib import sha256
        job = self.get_job(job_id)
        if job is None:
            return
        path = self.job_receipt_path(job_id)
        directory = path.parent
        try:
            request_hash = sha256(json.dumps(job.request, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
            receipt = {
                "contract": "germ/job-lifecycle/v0.1", "job_id": job_id,
                "status": job.status, "created_at": job.created_at, "recorded_at": utc_now_iso(),
                "provider": job.provider, "model": job.model, "mode": job.mode,
                "request_sha256": request_hash,
                "memory_conditioning": {"memory_influences": [{key: item[key] for key in ("record_id", "sha256", "effective_sha256") if key in item} for item in (job.request.get("generation_context") or {}).get("memory_influences", [])]},
                "audio_files": job.audio_files, "metadata_files": job.metadata_files,
                "metrics": {k: v for k, v in job.metrics.items() if k not in {"receipt_ready", "lifecycle_receipt_error"}}, "error": str(job.error)[:2000] if job.error else None,
                "scope": "Local runner lifecycle; artifact pointers do not certify audio or remote cancellation",
            }
            directory.mkdir(parents=True, exist_ok=True)
            self._write_json_atomic(path, receipt)
            self.update_job(job_id, metrics={
                "lifecycle_receipt": self.relative_path(path), "receipt_ready": True,
                **({"lifecycle_receipt_error": None} if job.metrics.get("lifecycle_receipt_error") else {}),
            })
        except (OSError, ValueError, TypeError) as exc:
            self.update_job(job_id, metrics={"lifecycle_receipt_error": str(exc)[:1000], "receipt_ready": False})

    def get_job(self, job_id: str) -> JobStatus | None:
        if not isinstance(job_id, str) or not job_id:
            return None
        with self._lock:
            job = deepcopy(self.jobs.get(job_id) or self.job_journal.get(job_id))
        if not job:
            try:
                receipt = self.read_job_receipt(job_id)
                if receipt.get("job_id") != job_id or receipt.get("status") not in {"done", "error", "cancelled"}:
                    return None
                job = {"job_id": job_id, "status": receipt["status"], "mode": receipt.get("mode") or "unknown", "provider": receipt.get("provider"), "model": receipt.get("model"), "request": {"generation_context": receipt.get("memory_conditioning") or {}}, "audio_files": receipt.get("audio_files") or [], "metadata_files": receipt.get("metadata_files") or [], "error": receipt.get("error"), "metrics": {**(receipt.get("metrics") or {}), "legacy_terminal_receipt": True, "receipt_ready": True}, "created_at": receipt["created_at"], "updated_at": receipt["recorded_at"]}
            except (FileNotFoundError, ValueError, KeyError):
                return None
        return JobStatus(**job) if job else None

    def random_seed(self) -> int:
        return secrets.randbelow(2**31 - 1)

    async def save_upload_stream(
        self,
        *,
        filename: str,
        upload: Any,
        max_bytes: int,
        directory: str | Path | None = None,
    ) -> tuple[Path, int]:
        stem = safe_stem(Path(filename).stem, fallback="upload")
        suffix = safe_suffix(Path(filename).suffix)
        target_dir = (Path(directory) if directory is not None else self.upload_dir).resolve()
        allowed_upload_roots = (self.upload_dir.resolve(), self.scratch_dir.resolve())
        if not any(self.is_within(target_dir, root) for root in allowed_upload_roots):
            raise ValueError("upload directory must be inside a managed upload root")
        target_dir.mkdir(parents=True, exist_ok=True)
        path = target_dir / f"{stem}_{uuid4().hex[:8]}{suffix}"
        total = 0
        try:
            with path.open("wb") as handle:
                while True:
                    chunk = await upload.read(UPLOAD_CHUNK_SIZE)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(
                            f"uploaded file exceeds the {max_bytes // (1024 * 1024)} MB limit"
                        )
                    handle.write(chunk)
        except Exception:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return path, total
