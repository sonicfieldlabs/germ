"""Offline child process. One model and one stream per process."""

import base64
import contextlib
import hashlib
import json
from pathlib import Path
import sys
from typing import Protocol
import numpy as np


RATE = 48000
BLOCK = 1920


def stereo_48k(x, rate):
    if __package__:
        from .rate_conversion import resample
    else:
        from rate_conversion import resample

    return resample(np.broadcast_to(x, (len(x), 2)), rate, RATE)


def source():
    import soundfile as sf

    x, sr = sf.read("input.wav", dtype="float32", always_2d=True)
    return stereo_48k(x, sr)


class StreamingGenerationProvider(Protocol):
    def pull(self, controls: dict, index: int) -> tuple[np.ndarray, dict]: ...


class Music:
    def __init__(self, req, config):
        self.audio = source() if req["task"] == "accompany" else None
        self.phase = 0.0
        self.state = None
        self.net = None
        self.last = None
        if not config["fixture"]:
            from magenta_rt import MagentaRTStdMlxfn, MagentaRTA2AMlxfn

            cls = MagentaRTA2AMlxfn if self.audio is not None else MagentaRTStdMlxfn
            self.net = cls(
                size=req["model"],
                temperature=req["controls"]["temperature"],
                cfg_scales={"musiccoca": req["controls"]["guidance"]},
            )

    def pull(self, c, i):
        frame = None
        if self.audio is not None:
            frame = self.audio[(np.arange(BLOCK) + i * BLOCK) % len(self.audio)]
        if self.net:
            if self.last != c["style"]:
                self.style = (
                    self.net.embed_style(c["style"], use_mapper=True)
                    if frame is not None
                    else self.net.embed_style(c["style"])
                )
                self.last = c["style"]
            if frame is not None:
                from magenta_rt import audio

                out, self.state = self.net.generate(
                    audio.Waveform(frame, RATE), style=self.style, role=c["role"], state=self.state
                )
            else:
                out, self.state = self.net.generate(
                    state=self.state, style=self.style, notes=None, frames=1
                )
            samples = np.asarray(out.samples)
            if frame is not None:
                samples = samples * (1 - c["source_mix"]) + frame * c["source_mix"]
            return samples, {}
        hz = {"bass": 70, "drums": 125, "other": 220}[c["role"]] + hashlib.sha256(
            c["style"].encode()
        ).digest()[0] * 0.4
        step = hz * 2 * np.pi / RATE
        y = np.sin(self.phase + np.arange(BLOCK) * step)
        self.phase = (self.phase + step * BLOCK) % (2 * np.pi)
        level = 0.07 if frame is None else 0.2 * np.abs(frame).mean(axis=1)
        samples = np.repeat((level * y)[:, None], 2, axis=1)
        if frame is not None:
            samples = samples * (1 - c["source_mix"]) + frame * c["source_mix"]
        return samples, {}


class Voice:
    def __init__(self, r, c):
        import soundfile as sf

        text = r["prompt"]
        if c["fixture"]:
            samples = np.sin(np.arange(round(RATE * r["duration"])) * 0.04) * 0.04
            sf.write("voice.wav", samples, RATE)
        elif r["model"].startswith("cosyvoice"):
            from cosyvoice.cli.cosyvoice import AutoModel

            net = AutoModel(model_dir=str(Path(c["checkpoint"]).parent))
            blocks = net.inference_zero_shot(text, r["reference_text"], "input.wav", stream=False)
            sf.write(
                "voice.wav",
                np.concatenate([b["tts_speech"].detach().cpu().numpy().ravel() for b in blocks]),
                net.sample_rate,
            )
        elif r["model"] == "indextts-2":
            from indextts.infer_v2 import IndexTTS2

            net = IndexTTS2(cfg_path=c["config"], model_dir=str(Path(c["checkpoint"]).parent))
            net.infer(
                spk_audio_prompt="input.wav",
                text=text,
                output_path="voice.wav",
                use_emo_text=bool(r["emotion"]),
                emo_text=r["emotion"] or None,
            )
        else:
            # Fish 1.5 uses a separately pinned local inference entry point.
            import runpy

            render = runpy.run_path(c["entrypoint"])["synthesize"]
            render(
                text=text,
                reference="input.wav",
                reference_text=r["reference_text"],
                checkpoint=c["checkpoint"],
                output="voice.wav",
            )
        info = sf.info("voice.wav")
        if not 0 < info.duration <= 60 or info.channels > 2:
            raise ValueError("Voice length")
        x, sr = sf.read("voice.wav", dtype="float32", always_2d=True)
        self.x = stereo_48k(x, sr)

    def pull(self, c, i):
        return self.x[i * BLOCK : (i + 1) * BLOCK], {"last": (i + 1) * BLOCK >= len(self.x)}


def deny_network(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "socket.sendto"):
        raise PermissionError("Offline worker")


class Mix:
    """Dezipper live gain and stereo balance on the shared monitor/capture path."""

    def __init__(self):
        self.previous = None

    def apply(self, x, controls, reset):
        gain = controls["gain"]
        pan = controls.get("pan", 0.0)
        target = gain * np.array([min(1, 1 - pan), min(1, 1 + pan)])
        if reset or self.previous is None:
            self.previous = target
        y = x * target
        if not np.array_equal(self.previous, target):
            count = min(len(x), 240)
            y[:count] = x[:count] * np.linspace(self.previous, target, count)
        self.previous = target
        return y


def serve(send, binary):
    sys.addaudithook(deny_network)
    data = json.loads(Path("request.json").read_text())
    req, cfg = data["request"], data["config"]
    if req["task"] == "deriva":
        from deriva import Terrain

        model = Terrain(req, cfg)
    elif req["task"] == "voice":
        model = Voice(req, cfg)
    else:
        model = Music(req, cfg)
    send({"ready": True, **getattr(model, "terrain", {})})
    mix = Mix()
    for line in sys.stdin:
        packet = json.loads(line)
        x, extra = model.pull(packet["controls"], packet["index"])
        if x.ndim != 2 or x.shape[1] != 2 or not 0 < len(x) <= BLOCK or not np.isfinite(x).all():
            raise ValueError("PCM layout")
        x = mix.apply(x, packet["controls"], packet["index"] == 0)
        raw = (np.clip(x, -1, 1) * 32767).round().astype("<i2").tobytes()
        meta = dict(index=packet["index"], peak=float(np.max(np.abs(x))), **extra)
        if data.get("binary"):
            send(dict(frames=len(x), **meta))
            binary.write(raw)
            binary.flush()
        else:
            send(dict(pcm=base64.b64encode(raw).decode(), **meta))


if __name__ == "__main__":
    output = sys.stdout
    with contextlib.redirect_stdout(sys.stderr):
        serve(
            lambda obj: print(json.dumps(obj, allow_nan=False), file=output, flush=True),
            output.buffer,
        )
