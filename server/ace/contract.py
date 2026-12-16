"""Portable checks shared with the offline installer. No inference imports."""

import hashlib
import json
import math
from pathlib import Path
import sys
import wave
from array import array

PIN = "19671f406d603126926c1b7e2adc169acbcade22"
RUNTIME = "ca1e85fe9430179831e6bc6be790c332190a3866"
REQUESTED = "ACE-Step/Ace-Step1.5"
RESOLVED = "ACE-Music/Ace-Step1.5"
MODEL = "acestep-v15-turbo"
REVIEW = dict(
    status="reviewed",
    revision=PIN,
    runtime_commit=RUNTIME,
    components=[
        dict(component=MODEL + " and vae", license="MIT", evidence="Pinned model card"),
        dict(
            component="Qwen3-Embedding-0.6B",
            license="Apache-2.0",
            evidence="Bundled text encoder, upstream Qwen model card per component review",
        ),
        dict(component="ACE-Step runtime", license="MIT", evidence="Pinned checkout LICENSE"),
    ],
    conditions="Preserve the component licences and notices.",
)
IDENTITY = dict(revision=PIN, runtime_commit=RUNTIME, requested_as=REQUESTED, repository=RESOLVED)
INVENTORY = "8378f64f0ac3e79557d0f4150b094e7e38af6bb1ef5b2bae82f17e2a6ba91c38"
SYNCED = {
    "acestep-v15-turbo/configuration_acestep_v15.py": "5f15aa79fe793bba3c00b6992dd193a269954950603d5031ecd7703b0fa69da1",
    "acestep-v15-turbo/modeling_acestep_v15_turbo.py": "71b22e01b490bd9e149e4c0c5da2e1f512126f3ab3316e0ae97779af84d19512",
}
LIMITS = dict(max_duration=30, max_job_seconds=300, concurrency=1, planner=False)


def sha(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def digest(obj):
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()
    ).hexdigest()


def check_inventory(manifest):
    if (
        any(manifest.get(k) != v for k, v in IDENTITY.items())
        or digest(manifest["files"]) != INVENTORY
    ):
        raise ValueError("Unreviewed ACE-Step component inventory")


def verify_components(root, manifest):
    check_inventory(manifest)
    directory = root / "checkpoints"
    expected = {item["rfilename"] for item in manifest["files"]}
    paths = list(directory.rglob("*"))
    if (
        any(p.is_symlink() for p in paths)
        or {p.relative_to(directory).as_posix() for p in paths if p.is_file()} != expected
    ):
        raise ValueError("Unexpected checkpoint inventory")
    verified = {}
    for item in manifest["files"]:
        name = item["rfilename"]
        p = directory / name
        file_hash = sha(p)
        if name in SYNCED:
            valid = file_hash == SYNCED[name]
        elif item.get("lfs"):
            valid = file_hash == item["lfs"]["sha256"]
        else:
            data = p.read_bytes()
            valid = (
                hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
                == item["blobId"]
            )
        if not valid:
            raise ValueError("ACE-Step checkpoint mismatch: " + name)
        verified[str(p)] = file_hash
    return verified


def cases(out):
    parent = str(out / "text.wav")
    return [
        (
            "text",
            "text-to-audio",
            dict(prompt="slow ambient pad, soft felt piano, warm tape hiss", seed=7, duration=10.0),
        ),
        (
            "maximum",
            "text-to-audio",
            dict(prompt="minimal techno groove, dry kick, filtered hats", seed=11, duration=30.0),
        ),
        (
            "cover",
            "audio-to-audio",
            dict(
                prompt="the same pad played by a string quartet",
                seed=13,
                duration=10.0,
                input_audio_path=parent,
                init_noise_level=0.45,
            ),
        ),
        (
            "repaint",
            "inpainting",
            dict(
                prompt="slow ambient pad with a bell in the middle",
                seed=17,
                duration=10.0,
                input_audio_path=parent,
                inpaint_ranges=[[3.0, 6.0]],
            ),
        ),
    ]


def pcm(path, frames):
    try:
        with wave.open(str(path), "rb") as f:
            if (f.getframerate(), f.getnchannels(), f.getsampwidth(), f.getnframes()) != (
                48000,
                2,
                2,
                frames,
            ):
                raise ValueError("Expected duration-matched stereo 48 kHz PCM16")
            data = array("h", f.readframes(frames))
    except (wave.Error, EOFError) as exc:
        raise ValueError("Invalid WAV") from exc
    if len(data) != frames * 2:
        raise ValueError("Truncated audio")
    if sys.byteorder != "little":
        data.byteswap()
    return data


def rms(samples):
    return math.sqrt(sum(x * x for x in samples) / len(samples)) / 32768


def validate_output(audio, fields, mode, worker_hash, parent, wall, receipt):
    task = {"text-to-audio": "text2music", "audio-to-audio": "cover", "inpainting": "repaint"}[mode]
    frames = round(fields["duration"] * 48000)
    original = receipt["original_frames"]
    if type(original) is not int or abs(original - frames) > 4800:
        raise ValueError("Invalid frame adjustment")
    expected = dict(
        model=MODEL,
        task=task,
        mode=mode,
        planner=False,
        seed=fields["seed"],
        steps=8,
        cfg_scale=1.0,
        encoding="PCM_16",
        sample_rate=48000,
        channels=2,
        duration=frames / 48000,
        normalization=dict(stage="upstream", enabled=True, target_dbfs=-1.0),
        trim_frames=max(0, original - frames),
        pad_frames=max(0, frames - original),
        input_sha256=parent,
        output_sha256=sha(audio),
        worker_sha256=worker_hash,
        request_sha256=digest(fields),
        edit_ranges=fields.get("inpaint_ranges", []),
        cover_strength=1 - fields["init_noise_level"] if task == "cover" else None,
    )
    if digest({k: receipt[k] for k in expected}) != digest(expected):
        raise ValueError("Worker receipt differs from request or audio")
    readings = [wall] + [
        receipt[k]
        for k in ("seconds", "peak_process_mib", "metal_peak_mib", "mps_driver_mib", "peak", "rms")
    ]
    if (
        not all(type(x) in (int, float) and math.isfinite(x) and x > 0 for x in readings)
        or not receipt["seconds"] <= wall < 300
    ):
        raise ValueError("Invalid timing, memory or signal measurement")
    data = pcm(audio, frames)
    peak = max(map(abs, data)) / 32768
    if (
        not 0 < peak <= 10 ** (-1 / 20) + 2 / 32768
        or peak != receipt["peak"]
        or not math.isclose(rms(data), receipt["rms"], rel_tol=1e-10)
    ):
        raise ValueError("Invalid measured audio")
    return data


def measurements(out, worker_hash):
    rows = []
    for name, mode, fields in cases(out):
        row = json.loads((out / (name + ".json")).read_text())
        if row["case"] != name or row["mode"] != mode or digest(row["request"]) != digest(fields):
            raise ValueError("Evaluation request changed")
        parent = sha(out / "text.wav") if "input_audio_path" in fields else None
        audio = validate_output(
            out / (name + ".wav"),
            fields,
            mode,
            worker_hash,
            parent,
            row["wall_seconds"],
            row["receipt"],
        )
        change = {}
        if name == "text":
            source = audio
        if parent:
            diff = array("i", (a - b for a, b in zip(audio, source, strict=True)))
            if name == "repaint":
                start, end = 3 * 96000, 6 * 96000
                change = dict(
                    inside_rms=rms(diff[start:end]), outside_rms=rms(diff[:start] + diff[end:])
                )
                changed = change["inside_rms"]
            else:
                change = dict(full_rms=rms(diff))
                changed = change["full_rms"]
            if not changed:
                raise ValueError("Edit made no change")
        rows.append(dict(**row, passed=True, change=change))
    return rows


def runtime(root, germ):
    manifest = json.loads((root / "upstream.json").read_text())
    verified = verify_components(root, manifest)
    if json.loads((root / "license-review.json").read_text()) != REVIEW:
        raise ValueError("ACE-Step component review changed")
    markers = json.loads((root / "markers.json").read_text())
    env = markers["environment"]
    if (env["sys_platform"], env["platform_machine"], env["python_version"]) != (
        "darwin",
        "arm64",
        "3.12",
    ) or [Path(x["dependency"]).name for x in markers["excluded"]] != ["nano-vllm"]:
        raise ValueError("Invalid runtime marker resolution")
    venv = root / ".venv"
    site = venv / "lib/python3.12/site-packages"
    if not (site / "acestep/inference.py").is_file():
        raise ValueError("Runtime package missing")
    if json.loads((root / "reconciliation.json").read_text()) != dict(
        source="acestep/models/turbo", runtime_commit=RUNTIME, sha256=SYNCED
    ):
        raise ValueError("Unexpected checkpoint code reconciliation")
    names = [
        "reconciliation.json",
        "requirements.lock",
        "requirements.export.txt",
        "markers.json",
        "upstream.json",
        "license-review.json",
        "upstream/uv.lock",
        ".venv/pyvenv.cfg",
    ]
    paths = [root / n for n in names] + [
        (venv / "bin/python").resolve(),
        germ / "server/ace/worker.py",
    ]
    files = verified | {str(p): sha(p) for p in paths}
    packages = {}
    for p in site.rglob("*"):
        if p.is_symlink():
            raise ValueError("Linked package in isolated runtime")
        if p.is_file():
            packages[str(p.relative_to(site))] = sha(p)
    return dict(files=files, packages_sha256=digest(packages), **IDENTITY)


def report(root, germ, out):
    binding = runtime(root, germ)
    worker_hash = binding["files"][str(germ / "server/ace/worker.py")]
    return dict(
        contract="germ/ace-evaluation/v1",
        worker_sha256=worker_hash,
        runtime_sha256=digest(binding),
        rows=measurements(out, worker_hash),
    ), binding


def admission(root, germ, evaluation):
    report_data, binding = report(root, germ, evaluation.parent)
    if digest(json.loads(evaluation.read_text())) != digest(report_data):
        raise ValueError("Evaluation differs from measured results or runtime")
    files = binding["files"].copy()
    artifacts = [
        germ / "server" / name
        for name in (
            "ace/deployment.py",
            "ace/contract.py",
            "providers/ace_step_provider.py",
            "deployment_validation.py",
            "generation/capabilities.py",
        )
    ]
    artifacts.append(evaluation)
    for name, _, _ in cases(evaluation.parent):
        artifacts.extend(evaluation.parent / (name + ext) for ext in (".wav", ".json"))
    files.update({str(p): sha(p) for p in artifacts})
    return dict(
        contract="germ/ace-deployment/v1",
        status="admitted",
        model=MODEL,
        **IDENTITY,
        python=str(root / ".venv/bin/python"),
        checkpoints=str(root / "checkpoints"),
        evaluation=str(evaluation),
        evaluation_sha256=files[str(evaluation)],
        limits=LIMITS,
        measurements=report_data["rows"],
        packages_sha256=binding["packages_sha256"],
        files=files,
    )
