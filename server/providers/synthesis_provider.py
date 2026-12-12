"""Bounded CPU synthesis through the existing generation and lifecycle services."""

from __future__ import annotations

import hashlib
import math
import random
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path

import numpy as np

from server.audio_format import read_wav, reducing_depth, write_wav
from server.providers.base import AudioGenerationProvider
from server.schemas import GenerationResult
from server.storage import utc_now_iso


class SynthesisProvider(AudioGenerationProvider):
    provider_id = "synthesis"
    sample_rate = 44100

    def is_available(self):
        return True

    def list_models(self):
        return [
            "audification",
            "additive",
            "chirp",
            "band-noise",
            "fm",
            "pulse",
            "physical-string",
            "sample",
            "wavetable",
            "granular",
        ]

    def load_model(self, model_id, device="auto"):
        if model_id not in self.list_models():
            raise ValueError("Unknown synthesis adapter")
        self.loaded_model_id, self.current_device = model_id, "cpu"
        return dict(provider=self.provider_id, model=model_id, device="cpu", status="loaded")

    def audio_to_audio(self, request):
        raise ValueError("Use an explicit synthesis source; audio-to-audio is unsupported")

    inpaint = audio_to_audio
    continue_audio = audio_to_audio

    def generate(self, request):
        from server.wavetable import render_bank, load_wavetable

        self.load_model(request.model)
        if not 0.1 <= request.duration <= 30 or request.batch_size != 1:
            raise ValueError("Synthesis requires one output of 0.1–30 seconds")
        from server.spectral_synthesis import MODELS

        if request.model in MODELS or request.model == "audification":
            return self._generate_spectral(request)
        p = request.source.get("synthesis", {})
        allowed = {
            "frequency",
            "gain",
            "partials",
            "decay", "brightness", "pluck_position", "loop",
            "input_audio_path",
            "source_sha256",
            "wavetable_id",
            "table_sha256",
            "position",
            "parameters",
        }
        specific = {
            "granular": {"input_audio_path", "source_sha256", "parameters"},
            "additive": {"partials", "frequency", "gain"},
            "physical-string": {"decay", "frequency", "gain", "brightness", "pluck_position"},
            "sample": {"input_audio_path", "source_sha256", "gain", "loop"},
            "wavetable": {"wavetable_id", "table_sha256", "position", "frequency", "gain"},
        }
        if not isinstance(p, dict) or set(p) - allowed or set(p) - specific[request.model]:
            raise ValueError("Unsupported synthesis parameter")

        def number(key, default, low, high):
            value = p.get(key, default)
            if (
                type(value) not in (int, float)
                or not math.isfinite(value)
                or not low <= value <= high
            ):
                raise ValueError("Synthesis parameter outside bounds: " + key)
            return value

        frequency = number("frequency", 220, 40, 4000)
        gain = number("gain", 0.2, 0, 1)
        decay = number("decay", 0.98, 0.8, 0.999)
        position = number("position", 0, 0, 1)
        partials = p.get("partials", [1])
        if (
            not isinstance(partials, list)
            or not 1 <= len(partials) <= 32
            or any(
                type(v) not in (float, int) or not math.isfinite(v) or not 0 <= v <= 1
                for v in partials
            )
        ):
            raise ValueError("Supply 1–32 finite partial amplitudes in [0,1]")
        if request.model == "additive" and len(partials) * frequency >= self.sample_rate / 2:
            raise ValueError("Requested partial exceeds the sampled Nyquist limit")
        source_path = None
        source_hash = None
        samples = None
        table = None
        resampling = None
        if request.model in {"sample", "granular"}:
            source_path = self.storage.resolve_existing_input_audio_path(
                p.get("input_audio_path", "")
            )
            audio_input = read_wav(source_path, max_bytes=12 * 1024**2, max_seconds=30, max_channels=2)
            source_hash = audio_input.source.sha256
            if p.get("source_sha256") != source_hash:
                raise ValueError("Sample hash mismatch")
            source_rate, channels = audio_input.sample_rate, audio_input.channels
            if not 8000 <= source_rate <= 192000:
                raise ValueError("Sample rate must be between 8 and 192 kHz")
            samples = audio_input.frames
            if request.model == "sample":
                if type(p.get("loop",False)) is not bool:
                    raise ValueError("loop must be boolean")
                if source_rate != self.sample_rate:
                    from server.rate_conversion import filtered_convert

                    samples, resampling = filtered_convert(samples, source_rate, self.sample_rate)
        if request.model == "wavetable":
            from server.processing_adapter import digest

            table = load_wavetable(p.get("wavetable_id", ""))
            source_hash = digest({"metadata": table["metadata"], "frames": table["frames"]})
            if source_hash != p.get("table_sha256"):
                raise ValueError("Wavetable hash mismatch")
            if len(table["frames"]) > 1_000_000 or any(
                not math.isfinite(v) for v in table["frames"]
            ):
                raise ValueError("Invalid or oversized wavetable")
        job_id = request.job_id
        if not job_id:
            raise ValueError("Submit synthesis through the existing job service")
        seed = request.seed if request.seed >= 0 else self.storage.random_seed()
        rng = random.Random(seed)
        brightness = number("brightness",.55,0,1)
        pluck = number("pluck_position",.25,.02,.98)
        damping = .5-.45*brightness
        period = self.sample_rate/frequency - damping
        length = int(period)
        fraction = period-length
        excitation = [rng.uniform(-.5,.5) for _ in range(length+1)]
        notch = max(1,round(pluck*period))
        delay = [x-excitation[i-notch] for i,x in enumerate(excitation)]
        previous = 0.
        total = int(request.duration * self.sample_rate)
        pcm = np.zeros((total,channels if request.model=="sample" else 1)) if request.model!="granular" else None
        deadline = time.monotonic() + 30
        if request.model == "granular":
            from server.processing_adapter import ENGINE, engine_parameters, render

            granular_host_hash = hashlib.sha256(ENGINE.read_bytes()).hexdigest()
            node_runtime = subprocess.check_output(
                ["node", "--version"], text=True, timeout=2
            ).strip()
            from server.masa_bridge import build_processing_request

            intent = build_processing_request(
                module_id="grain_culture",
                source_id="local-sample",
                created_at=utc_now_iso(),
                seed=seed,
                parameters=p.get("parameters", {}),
            )
            params, seed = engine_parameters(intent)
            if len(samples) / source_rate < params["sizeMs"] / 1000 + 0.05:
                raise ValueError("Source too short for granulator history")
            if abs(request.duration - len(samples) / source_rate) > 1 / source_rate:
                raise ValueError("Granular output duration must equal source duration")
            with tempfile.TemporaryDirectory(prefix="germ-synthesis-") as temp_name:
                temp = Path(temp_name)
                samples.astype("<f4").tofile(temp / "input.f32")
                with self._cancel_lock:
                    cancel = self._cancel_events.get(job_id, threading.Event())
                render(
                    dict(
                        input=str(temp / "input.f32"),
                        output=str(temp / "output.wav"),
                        sampleRate=source_rate,
                        channels=channels,
                        params=params,
                        seed=seed,
                    ),
                    temp,
                    cancel,
                    30,
                )
                rendered = (temp / "output.wav").read_bytes()
        if request.model=="wavetable":
            pcm[:,0]=render_bank(table,frequency,self.sample_rate,total,position,position,gain)
        if request.model=="sample":
            for first in range(0,total,8192):
                if self.is_job_cancelled(job_id):
                    break
                i=np.arange(first,min(total,first+8192))
                if not p.get("loop"):
                    i=i[i<len(samples)]
                envelope=np.minimum(1,np.minimum(i/265,(total-1-i)/1985))
                pcm[i]=samples[i%len(samples)]*(gain*envelope[:,None])
        for i in range(total if request.model=="physical-string" else 0):
            if i % 1024 == 0:
                if self.is_job_cancelled(job_id):
                    result = GenerationResult(
                        job_id=job_id,
                        status="cancelled",
                        provider=self.provider_id,
                        model=request.model,
                        mode="text-to-audio",
                        seed=seed,
                        duration=request.duration,
                        sample_rate=self.sample_rate,
                    )
                    self.storage.record_result(result)
                    return result
                if time.monotonic() > deadline:
                    raise TimeoutError("Synthesis exceeded 30 seconds")
            # Compensate the one-pole averaging delay in the string loop.
            slot=i%len(delay)
            value=delay[(slot+1)%len(delay)]*(1-fraction)+delay[slot]*fraction
            delay[slot]=decay*((1-damping)*value+damping*previous)
            previous=value
            envelope = min(1, i / 265, (total - 1 - i) / 1985)
            pcm[i, 0] = value * gain * envelope
        if self.is_job_cancelled(job_id):
            result=GenerationResult(job_id=job_id,status="cancelled",provider=self.provider_id,
                model=request.model,mode="text-to-audio",seed=seed,duration=request.duration,
                sample_rate=self.sample_rate)
            self.storage.record_result(result)
            return result
        if source_path and hashlib.sha256(source_path.read_bytes()).hexdigest() != source_hash:
            raise ValueError("Sample changed during synthesis")
        if (
            table
            and digest(
                {
                    k: v
                    for k, v in load_wavetable(p["wavetable_id"]).items()
                    if k in {"metadata", "frames"}
                }
            )
            != source_hash
        ):
            raise ValueError("Wavetable changed during synthesis")
        audio, metadata = self.storage.reserve_paths(
            request=request, mode="text-to-audio", job_id=job_id, count=1
        )[0]
        try:
            if request.model == "granular":
                audio.write_bytes(rendered)
                output = dict(
                    subtype="PCM_16",
                    sample_rate=source_rate,
                    channels=channels,
                    frames=len(samples),
                    sha256=hashlib.sha256(rendered).hexdigest(),
                    dither="none",
                )
            else:
                output = write_wav(
                    audio,
                    pcm,
                    self.sample_rate,
                    "PCM_16",
                    gain=32767 / 32768,
                    dither=request.model == "sample"
                    and reducing_depth(audio_input.source.subtype, "PCM_16"),
                )
            audio_io = {"operation": request.model, "output": output}
            if source_path:
                audio_io.update(
                    source=audio_input.source.manifest(),
                    resampler=resampling,
                    channel_map="preserve",
                )
            self.storage.write_metadata(
                metadata_path=metadata,
                request=request,
                mode="text-to-audio",
                provider=self.provider_id,
                model=request.model,
                seed=seed,
                output_audio_path=audio,
                sample_rate=source_rate if request.model == "granular" else self.sample_rate,
                status="done",
                extra={
                    "audio_io": audio_io,
                    "synthesis": {
                        "parameters": p,
                        "source_sha256": source_hash,
                        "resampling": resampling,
                        "engine_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                        "runtime": sys.version,
                        "node_runtime": node_runtime if request.model == "granular" else None,
                        "granular_host_sha256": granular_host_hash
                        if request.model == "granular"
                        else None,
                        "seed": seed,
                        "effective_parameters": params
                        if request.model == "granular"
                        else {
                            "gain":gain,
                            **({"frequency":frequency,"decay":decay,"brightness":brightness,
                                "pluck_position":pluck,"delay_samples":period} if request.model=="physical-string"
                               else {"frequency":frequency,"position":position,"harmonic_limit":64}
                               if request.model=="wavetable" else {"loop":p.get("loop",False)}),
                        },
                        "micro_dsp_sha256": hashlib.sha256(
                            (Path(__file__).parents[2] / "dashboard/static/micro_dsp.js").read_bytes()
                        ).hexdigest() if request.model == "granular" else None,
                        "granular_dsp_sha256": hashlib.sha256(
                            (
                                Path(__file__).parents[2] / "dashboard/static/audio_engine.js"
                            ).read_bytes()
                        ).hexdigest()
                        if request.model == "granular"
                        else None,
                        "semantics": "Digital synthesis; no physical capture or new listening",
                        "wavetable_interpolator_sha256": hashlib.sha256(
                            Path(sys.modules["server.wavetable"].__file__).read_bytes()
                        ).hexdigest(),
                    },
                },
            )
        except Exception:
            if not metadata.exists():
                audio.unlink(missing_ok=True)
            raise
        result = GenerationResult(
            job_id=job_id,
            status="done",
            provider=self.provider_id,
            model=request.model,
            mode="text-to-audio",
            seed=seed,
            duration=request.duration,
            sample_rate=source_rate if request.model == "granular" else self.sample_rate,
            audio_files=[self.storage.relative_path(audio)],
            metadata_files=[self.storage.relative_path(metadata)],
        )

        self.storage.record_result(result)
        return result

    def _generate_spectral(self, request):
        from server.spectral_synthesis import render

        if not request.job_id:
            raise ValueError("Submit synthesis through the existing job service")
        seed = request.seed if request.seed >= 0 else self.storage.random_seed()
        if request.source.get("simulated") and (
            request.source["simulated"] != {"contract": "germ/simulated-source/v1"}
            or request.model not in {"additive", "chirp", "band-noise"}
            or set(request.source) != {"simulated", "synthesis"}
        ):
            raise ValueError("Designed sources require an independent oscillator recipe")
        parameters = dict(request.source.get("synthesis", {}))
        brief = audification = None
        if request.source.get("spectral_frame"):
            from server.spectral_brief import extract

            if request.model != "additive":
                raise ValueError("Spectral frames require the additive oscillator")
            components, brief = extract(request.source["spectral_frame"])
            parameters.update(components)
        try:
            if request.model == "audification":
                from server import audify

                if set(parameters) - {"sample_rate", "gain"}:
                    raise ValueError("Audification accepts only output rate and gain")
                pcm, spectral, audification = audify.render(
                    request.source.get("audification"),
                    parameters.get("sample_rate", 44100),
                    request.duration,
                    parameters.get("gain", 0.2),
                    lambda: self.is_job_cancelled(request.job_id),
                )
            else:
                pcm, spectral = render(
                    request.model,
                    parameters,
                    request.duration,
                    seed,
                    lambda: self.is_job_cancelled(request.job_id),
                )
        except InterruptedError:
            result = GenerationResult(
                job_id=request.job_id,
                status="cancelled",
                provider=self.provider_id,
                model=request.model,
                mode="text-to-audio",
                seed=seed,
                duration=request.duration,
                sample_rate=parameters.get("sample_rate", 44100),
            )
            self.storage.record_result(result)
            return result
        if brief and extract(request.source["spectral_frame"])[1] != brief:
            raise ValueError("Spectral source retention or lineage changed during synthesis")
        if audification:
            current, source, _ = audify.resolve(request.source["audification"])
            if (
                audify.digest(current) != audification["source_series_sha256"]
                or audify.digest(source) != audification["source_record_sha256"]
            ):
                raise ValueError("Observation source changed during synthesis")
        if self.is_job_cancelled(request.job_id):
            raise RuntimeError("Synthesis cancelled before publication")
        rate = spectral["sample_rate_hz"]
        audio, metadata = self.storage.reserve_paths(
            request=request, mode="text-to-audio", job_id=request.job_id, count=1
        )[0]
        try:
            with wave.open(str(audio), "wb") as wav:
                wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
                wav.writeframes(pcm.astype("<i2").tobytes())
            synthesis = dict(
                parameters=parameters,
                effective_parameters=spectral["effective_parameters"],
                spectral=spectral,
                seed=seed,
                runtime=sys.version,
                engine_sha256=hashlib.sha256(
                    (Path(__file__).parents[1] / "spectral_synthesis.py").read_bytes()
                ).hexdigest(),
                semantics="Digital synthesis; no physical capture or new listening",
            )
            if request.source.get("simulated"):
                if request.source["simulated"] != {"contract": "germ/simulated-source/v1"}:
                    raise ValueError("Invalid simulated source contract")
                synthesis["simulated"] = dict(
                    contract="germ/simulated-source/v1",
                    source_type="designed",
                    source_sha256=hashlib.sha256(audio.read_bytes()).hexdigest(),
                    seed=seed,
                    model=request.model,
                    duration=request.duration,
                    parameters=spectral["effective_parameters"],
                    clock="Digital sample index; clock_ppm perturbs oscillator time only",
                    gaps="Sample intervals replaced with zero; not missing observations",
                )
            if brief:
                synthesis["spectral_frame"] = brief
            if audification:
                synthesis["audification"] = audification
            self.storage.write_metadata(
                metadata_path=metadata,
                request=request,
                mode="text-to-audio",
                provider=self.provider_id,
                model=request.model,
                seed=seed,
                output_audio_path=audio,
                sample_rate=rate,
                status="done",
                extra={"synthesis": synthesis},
            )
        except Exception:
            if not metadata.exists():
                audio.unlink(missing_ok=True)
            raise
        result = GenerationResult(
            job_id=request.job_id,
            status="done",
            provider=self.provider_id,
            model=request.model,
            mode="text-to-audio",
            seed=seed,
            duration=request.duration,
            sample_rate=rate,
            audio_files=[self.storage.relative_path(audio)],
            metadata_files=[self.storage.relative_path(metadata)],
        )
        self.storage.record_result(result)
        return result
