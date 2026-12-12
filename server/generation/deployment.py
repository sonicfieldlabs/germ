"""Local-only, separately evaluated generator profiles."""

import json
import os
from pathlib import Path
from server.deployment_validation import validate_manifest, require_artifact
from server.research.deployment import sha

MODELS = {
    "ace_music_flash": "ACE-Music/ACE-Music-V1-Flash",
    "yue2": "m-a-p/YuE2-3B",
    "moss_sfx": "OpenMOSS-Team/MOSS-SoundEffect-v2.0",
    "kokoro": "hexgrad/Kokoro-82M",
    "piper": "piper-onnx",
}
LIMITS = dict(max_seconds=60, max_job_seconds=900, concurrency=1, offline=True)
WORKER = Path(__file__).with_name("worker.py")


def deployment(provider, model, verify=False):
    path = os.getenv("GERM_GENERATORS_CONFIG")
    if not path or MODELS.get(provider) != model:
        raise ValueError("Select a qualified deployment in GERM_GENERATORS_CONFIG")
    catalog = json.loads(Path(path).read_text())
    if not isinstance(catalog, dict) or provider not in catalog:
        raise ValueError("Generator not provisioned")
    entry = catalog[provider]
    validate_manifest(
        entry,
        worker=WORKER,
        adapter=WORKER.parents[1] / "providers/local_generation.py",
        limits=LIMITS,
    )
    for field in ("checkpoint", "evaluation", "environment_lock"):
        require_artifact(entry, field)
    if provider in {"piper", "kokoro"}:
        require_artifact(entry, "config")
        if provider == "kokoro":
            require_artifact(entry, "voice")
    if provider == "ace_music_flash" and not (
        type(entry.get("port")) is int and 1024 <= entry["port"] <= 65535
    ):
        raise ValueError("Specify the loopback server port")
    if provider == "ace_music_flash" and not (
        entry["revision"] == "5d871e92f030e22ff9f2f8b1c61c78ffc7de6549"
        and entry.get("runtime_revision") == "6306d0472ba8d428ebc0b2f7b1be8683edd108f0"
        and entry.get("intended_use")
        and entry.get("license_review")
        and entry.get("external_host") is True
        and all(
            key in entry.get("components", {}) and entry["components"][key] in entry["files"]
            for key in ("lm", "dit", "decoder")
        )
    ):
        raise ValueError("Review the Flash license, components and external compute host")
    if (
        entry.get("model") != model
        or entry.get("status") != "admitted"
        or not isinstance(entry.get("license"), str)
        or not entry["license"].strip()
        or type(entry.get("commercial_ok")) is not bool
        or type(entry.get("gated_hf")) is not bool
        or entry.get("runtime_backend") not in {"cuda", "cpu", "mlx", "mps", "onnx"}
        or type(entry.get("min_ram_gb")) is not int
        or type(entry.get("est_ram_gb")) is not int
        or not 0 < entry["min_ram_gb"] <= entry["est_ram_gb"] <= 256
    ):
        raise ValueError("Missing generator identity, license or resource review")
    if provider == "yue2" or not entry["commercial_ok"]:
        if (
            entry.get("profile") != "noncommercial_research"
            or os.getenv("GERM_RESEARCH_PROFILE") != "noncommercial_research"
        ):
            raise ValueError("Enable the noncommercial research profile explicitly")
    elif entry.get("profile") != "general":
        raise ValueError("Invalid deployment profile")
    files = entry["files"]
    if files[entry["evaluation"]] != entry["evaluation_sha256"]:
        raise ValueError("Evaluation is not bound to this profile")
    if verify:
        if any(sha(path) != digest for path, digest in files.items()):
            raise ValueError("Local generator artifact changed")
        report = json.loads(Path(entry["evaluation"]).read_text())
        if not isinstance(report, dict) or any(
            report.get(k) != v
            for k, v in dict(
                status="passed",
                model=model,
                revision=entry["revision"],
                checkpoint_sha256=files[entry["checkpoint"]],
                worker_sha256=files[str(WORKER)],
                environment_sha256=files[entry["environment_lock"]],
            ).items()
        ):
            raise ValueError("Evaluation does not cover this deployment")
    return entry
