"""Exercise an existing local SAME-S installation and emit a separate development profile."""

from pathlib import Path
import argparse
import base64
import hashlib
import json
import os
import resource
import subprocess
import tempfile
import time

import numpy as np
from akousma.resource_admission import heavy_lease
from akousma.residency import ResidentPool

repo = Path(__file__).resolve().parents[1]


def sha(file):
    with Path(file).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def measure(cfg, worker, directory):
    t = np.arange(441000) / 44100
    x = np.column_stack([0.1 * np.sin(456.7 * t * t), 0.1 * np.cos(543 * t)])
    np.save(directory / "input.npy", x.astype("float32"))
    req = dict(
        model="same_s_mlx", task="deriva", window_ms=250, hop_ms=64, slicing="fixed", seed=42
    )
    (directory / "request.json").write_text(json.dumps(dict(request=req, config=cfg)))
    started = time.monotonic()
    with subprocess.Popen(
        [cfg["python"], str(worker)],
        cwd=directory,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env=dict(PATH=os.environ["PATH"], HF_HUB_OFFLINE="1", PYTHONDONTWRITEBYTECODE="1"),
    ) as child:
        info = json.loads(child.stdout.readline())
        runs = []
        for _ in range(2):
            before = time.monotonic()
            pcm = bytearray()
            for i in range(375):
                request = dict(
                    index=i,
                    controls=dict(
                        orbit="circle",
                        speed=0.2,
                        gain=0.7,
                        jitter=0.01,
                        radius=0.5,
                        coords=[0, 0, 0, 0],
                        interpolation="pca",
                    ),
                )
                child.stdin.write(json.dumps(request).encode() + b"\n")
                child.stdin.flush()
                packet = json.loads(child.stdout.readline())
                if not pcm:
                    first = time.monotonic()
                pcm.extend(base64.b64decode(packet["pcm"], validate=True))
            elapsed = time.monotonic() - before
            peak = float(np.max(np.abs(np.frombuffer(pcm, dtype="<i2").astype(float))))
            if len(pcm) != 720000 * 4 or not 0 < peak < 32767:
                raise ValueError("Invalid audio")
            runs.append(
                dict(
                    first_packet_s=first - started,
                    render_s=elapsed,
                    peak=peak,
                    sha256=hashlib.sha256(pcm).hexdigest(),
                )
            )
            started = time.monotonic()
    if child.returncode or runs[0]["sha256"] != runs[1]["sha256"]:
        raise ValueError("Unstable replay")
    return dict(
        grains=len(info["points"]), runs=runs, realtime=max(r["render_s"] for r in runs) < 15
    )


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("destination", type=Path)
    cli.add_argument("--mlx", type=Path, default=repo / "vendor/stable-audio-3/optimized/mlx")
    args = cli.parse_args()
    if os.getenv("GERM_RESEARCH_PROFILE") != "noncommercial_research":
        cli.error("Explicit research profile required")
    out = args.destination.resolve()
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    base = args.mlx.resolve()
    worker = repo / "server/performance_worker.py"
    driver = repo / "server/deriva.py"
    converter = repo / "server/rate_conversion.py"
    py = base / ".venv/bin/python"
    encoder = base / "models/mlx/same_s_encoder_f32.npz"
    decoder = base / "models/mlx/same_s_decoder_f32.npz"
    lock = out / "environment.json"
    script = "import importlib.metadata as m,json,sys; print(json.dumps([sys.version,sorted((p.name,p.version) for p in m.distributions())]))"
    lock.write_bytes(subprocess.check_output([py, "-c", script]))
    evaluation = out / "evaluation.json"
    artifacts = [
        worker,
        driver,
        converter,
        repo / "server/instruments.py",
        py.resolve(),
        encoder,
        decoder,
        lock,
        *((base / "models/defs").glob("*.py")),
    ]
    files = {str(p): sha(p) for p in artifacts}
    cfg = dict(
        task="deriva",
        python=str(py),
        mlx_root=str(base),
        runtime_backend="mlx",
        checkpoint=str(encoder),
        decoder=str(decoder),
        sample_rate=44100,
        source_rate=44100,
        channels=2,
        latent_dim=256,
        frame_rate_hz=44100 / 4096,
        license="Stability AI Community License · local research only",
        revision=sha(encoder)[:16] + "-" + sha(decoder)[:16],
        commercial_ok=False,
        gated_hf=True,
        grant="operator-provisioned",
        min_ram_gb=4,
        est_ram_gb=4,
        environment_lock=str(lock),
        evaluation=str(evaluation),
        files=files,
    )
    with (
        heavy_lease("germ", "same_s_mlx", timeout=30, checkpoint=lambda: None),
        ResidentPool("germ").use("same_s_mlx", 4096, checkpoint=lambda: None),
        tempfile.TemporaryDirectory() as tmp,
    ):
        result = measure(cfg, worker, Path(tmp))
    result.update(
        model="same_s_mlx",
        status="passed",
        revision=cfg["revision"],
        checkpoint_sha256=sha(encoder),
        decoder_sha256=sha(decoder),
        worker_sha256=sha(worker),
        converter_sha256=sha(converter),
        driver_sha256=sha(driver),
        environment_sha256=sha(lock),
        peak_mib=resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 2**20,
    )
    if result["peak_mib"] >= 4096:
        raise ValueError("Exceeds measured process budget")
    evaluation.write_text(json.dumps(result, indent=2))
    files[str(evaluation)] = sha(evaluation)
    (out / "profiles.json").write_text(json.dumps({"same_s_mlx": cfg}, indent=2))
    print(json.dumps(result))


if __name__ == "__main__":
    main()
