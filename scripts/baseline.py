"""Repeatable offline CPU and API baseline. Each trial gets a new process and home."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import tempfile
import time
import wave

ROOT = Path(__file__).resolve().parents[1]
RATE = 44100
SEED = 42


def trial(installed: bool) -> dict:
    if not installed:
        sys.path.insert(0, str(ROOT))
    timings = {}
    audio = {}

    def measure(key, operation):
        start = time.perf_counter()
        result = operation()
        timings[key] = round((time.perf_counter() - start) * 1000, 3)
        return result

    def start():
        from server.main import app, settings
        from fastapi.testclient import TestClient

        if installed and not settings.project_root.is_relative_to(Path(sys.prefix).resolve()):
            raise RuntimeError("Expected an installed wheel. Run uv sync --no-editable first.")
        if settings.output_root != Path.cwd() / "output":
            raise RuntimeError("Benchmark output is not isolated")
        return TestClient(app, base_url="http://127.0.0.1")

    started = time.perf_counter()
    with start() as client:
        response = client.get("/health")
        response.raise_for_status()
        timings["startup_to_health"] = round((time.perf_counter() - started) * 1000, 3)
        import numpy as np
        from server.registry import storage

        for page in (
            "",
            "assets/instruments.html",
            "assets/instruments.js",
            "assets/playback_session.js",
            "assets/realtime.js",
            "assets/capture.js",
            "assets/effects.js",
            "assets/micro_dsp.js",
            "assets/micro.js",
            "assets/micro_worker.js",
            "assets/image_synthesis_worker.js",
            "assets/capture_worker.js",
            "assets/media_cache.js",
            "assets/canvas_view.js",
            "assets/waveform.js",
            "assets/waveform_worker.js",
            "assets/waveform_dsp.js",
        ):
            client.get("/dashboard/" + page).raise_for_status()
        measure("health", lambda: client.get("/health")).raise_for_status()

        def render(key, route, payload, seconds, channels):
            response = measure(key, lambda: client.post(route, json=payload))
            response.raise_for_status()
            result = response.json()
            if result["status"] != "done":
                raise RuntimeError(f"{key}: {result.get('error')}")
            path = storage.resolve_path(result["audio_files"][0])
            with wave.open(str(path), "rb") as wav:
                spec = (
                    wav.getframerate(),
                    wav.getnchannels(),
                    wav.getsampwidth(),
                    wav.getnframes(),
                )
                if spec != (RATE, channels, 2, RATE * seconds):
                    raise ValueError(f"{key}: unexpected WAV {spec}")
                pcm = wav.readframes(wav.getnframes())
                samples = np.frombuffer(pcm, dtype="<i2").astype(float) / 32768
            if samples.size != RATE * seconds * channels or not samples.any():
                raise ValueError(f"{key}: empty or incomplete audio")
            audio[key] = dict(
                pcm_sha256=hashlib.sha256(pcm).hexdigest(),
                frames=spec[-1],
                channels=channels,
                peak=float(np.max(abs(samples))),
                rms=float(np.sqrt(np.mean(samples**2))),
            )
            if key == "additive" and np.argmax(abs(np.fft.rfft(samples))) != 440:
                raise ValueError("Expected 440 Hz reference tone")
            return path, result

        generation = dict(provider="synthesis", prompt="Synthetic baseline", duration=1, seed=SEED)
        path, source = render(
            "additive",
            "/generate",
            dict(
                **generation,
                model="additive",
                source={"synthesis": {"frequency": 440}},
            ),
            1,
            1,
        )
        grain = dict(
            input_audio_path=str(path),
            source_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            parameters={
                "grain": {"durationMs": {"min": 30, "max": 30}, "envelope": "gaussian"},
                "emission": {"mode": "synchronous", "grainsPerSecond": 40},
                "selection": {"order": "random"},
            },
        )
        render(
            "granular",
            "/generate",
            dict(
                **generation,
                model="granular",
                source={"synthesis": grain},
            ),
            1,
            1,
        )
        render(
            "time_mix",
            "/time/render",
            dict(
                module_type="colony_sequencer",
                module_id="baseline",
                seed=SEED,
                clock={"bars": 1, "bpm": 120, "ppq": 960},
                sources=[
                    dict(
                        id="tone",
                        audio_path=source["audio_files"][0],
                        metadata_path=source["metadata_files"][0],
                    )
                ],
                events=[dict(tick=i * 480, source_id="tone", duration_ticks=480) for i in range(8)],
            ),
            2,
            2,
        )
        library = Path("library")
        library.mkdir()
        tone = path.read_bytes()
        for i in range(128):
            (library / f"tone-{i}.wav").write_bytes(tone)
        first = measure("library_first", lambda: client.get("/library"))
        first.raise_for_status()
        cached = measure(
            "library_304",
            lambda: client.get(
                "/library",
                headers={"If-None-Match": first.headers["etag"]},
            ),
        )
        if cached.status_code != 304:
            raise RuntimeError("Expected a conditional Library response")
    return dict(ms=timings, audio=audio)


def fresh_trial(installed: bool) -> dict:
    with tempfile.TemporaryDirectory(prefix="germ-baseline-") as tmp:
        home = Path(tmp).resolve()
        env = dict(
            PATH=os.environ["PATH"],
            HOME=str(home),
            TMPDIR=str(home),
            GERM_OUTPUT_DIR=str(home / "output"),
            GERM_LIBRARY_AUDIO_ROOTS=str(home / "library"),
            AKOUSMATA_PATH=str(home / "memory"),
            LISTENINGSTACK_RESOURCE_DIR=str(home / "resources"),
            PYTHON_DOTENV_DISABLED="1",
            HF_HUB_OFFLINE="1",
            TRANSFORMERS_OFFLINE="1",
        )
        # -I excludes the caller's checkout, PYTHONPATH and user site packages.
        code = (
            "import json, runpy, sys;"
            "trial = runpy.run_path(sys.argv[1])['trial'];"
            "print(json.dumps(trial(sys.argv[2] == 'installed')))"
        )
        mode = "installed" if installed else "source"
        output = subprocess.check_output(
            [sys.executable, "-I", "-c", code, str(Path(__file__).resolve()), mode],
            env=env,
            cwd=home,
            text=True,
            timeout=90,
        )
        return json.loads(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--installed", action="store_true", help="Exercise a non-editable install")
    args = parser.parse_args()
    if args.runs < 2:
        parser.error("use at least two trials to check seeded repeatability")
    trials = [fresh_trial(args.installed) for _ in range(args.runs)]
    reference = trials[0]["audio"]
    if any(t["audio"] != reference for t in trials):
        raise RuntimeError("Seeded audio changed between trials")
    samples = [t["ms"] for t in trials]
    print(
        json.dumps(
            dict(
                schema="germ/baseline/v1",
                installed=args.installed,
                seed=SEED,
                sample_rate=RATE,
                platform=platform.system(),
                architecture=platform.machine(),
                python=platform.python_version(),
                node=subprocess.check_output(["node", "--version"], text=True).strip(),
                lock_sha256=hashlib.sha256((ROOT / "uv.lock").read_bytes()).hexdigest(),
                trials_ms=samples,
                median_ms={
                    k: round(statistics.median(s[k] for s in samples), 3) for k in samples[0]
                },
                audio=reference,
            ),
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
