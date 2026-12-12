"""One bounded processing job. Import model runtimes only in this subprocess."""

import json
from pathlib import Path
import resource
import sys
import numpy as np
import soundfile as sf


def write(name, audio, rate):
    sf.write(name + ".wav", np.asarray(audio, dtype="float32"), rate, subtype="PCM_24")


def mock(operation, count):
    x, rate = sf.read("input.wav", always_2d=True, dtype="float32")
    if operation == "harvest":
        # Complementary sample masks exercise reconstruction without making separation claims.
        target = x.copy()
        target[1::2] = 0
        write("target", target, rate)
        write("residual", x - target, rate)
    elif operation == "stems":
        for i in range(count):
            write("stem_" + str(i + 1), x / count, rate)
    else:
        write("enhanced", x, rate)


def sam(config, request):
    import torch
    from sam_audio import SAMAudio, SAMAudioProcessor

    root = str(Path(config["checkpoint"]).parent)
    model = SAMAudio.from_pretrained(root).to(config["device"]).eval()
    processor = SAMAudioProcessor.from_pretrained(root)
    options = {}
    if request["anchors"]:
        options["anchors"] = [request["anchors"]]
    if request["visual"]:
        with np.load("visual.npz", allow_pickle=False) as visual:
            frames, mask = visual["frames"], visual["mask"]
            if (
                frames.ndim != 4
                or frames.shape[1] != 3
                or mask.shape != (len(frames), 1, *frames.shape[2:])
            ):
                raise ValueError("Invalid visual tensor layout")
            options["masked_videos"] = processor.mask_videos(
                [torch.from_numpy(frames)], [torch.from_numpy(mask)]
            )
    prompt = request["prompt"]
    batch = processor(audios=["input.wav"], descriptions=[prompt], **options).to(config["device"])
    with torch.inference_mode():
        result = model.separate(
            batch,
            predict_spans=request["predict_spans"],
            reranking_candidates=request["candidates"],
        )
    rate = processor.audio_sampling_rate
    for label in ("target", "residual"):
        write(label, getattr(result, label)[0].detach().cpu().numpy().reshape(-1), rate)
    if request["judge"]:
        from sam_audio import SAMAudioJudgeModel, SAMAudioJudgeProcessor
        import torchaudio

        judge = str(Path(config["judge"]).parent)
        scoring = SAMAudioJudgeModel.from_pretrained(judge).to(config["device"]).eval()
        proc = SAMAudioJudgeProcessor.from_pretrained(judge)
        audio, sr = torchaudio.load("input.wav")
        source = torchaudio.functional.resample(audio.mean(0, keepdim=True), sr, rate)
        target, _ = torchaudio.load("target.wav")
        inputs = proc(text=[prompt], input_audio=[source], separated_audio=[target]).to(
            config["device"]
        )
        with torch.inference_mode():
            scores = scoring(**inputs)
        return {
            k: float(getattr(scores, k).item()) for k in ("precision", "recall", "faithfulness")
        }


def stems(config):
    from importlib.metadata import version
    from packaging.version import Version

    if Version(version("audio-separator")) < Version("0.47.2"):
        raise ValueError("Unsupported separator version")
    from audio_separator.separator import Separator

    checkpoint = Path(config["checkpoint"])
    separator = Separator(
        model_file_dir=str(checkpoint.parent),
        output_dir=".",
        output_format="WAV",
        use_soundfile=True,
    )
    separator.load_model(model_filename=checkpoint.name)
    outputs = separator.separate("input.wav")
    if len(outputs) != len(config["labels"]):
        raise ValueError("Unexpected stem count")
    for role in config["labels"]:
        matches = [Path(f) for f in outputs if "(" + role.lower() + ")" in Path(f).name.lower()]
        if len(matches) != 1 or matches[0].resolve().parent != Path.cwd():
            raise ValueError("Ambiguous stem mapping")
        matches[0].rename(role + ".wav")


def clearvoice(config):
    from clearvoice import ClearVoice
    from clearvoice import networks

    directory = Path(config["checkpoint"]).parent
    klass = networks.SpeechModel
    original = klass.load_model

    def local_load(self, *args, **kwargs):
        self.args.checkpoint_dir = str(directory)
        return original(self, *args, **kwargs)

    klass.load_model = local_load
    engine = ClearVoice(task=config["task"], model_names=[config["model"]])
    result = engine(input_path="input.wav", online_write=False)
    for label, wave in zip(
        config["labels"], [result] if len(config["labels"]) == 1 else result, strict=True
    ):
        write(label, np.asarray(wave).squeeze(), config["rate"])


def run(config, request, operation):
    scores = None
    if request["model"] == "mock":
        mock(operation, request["count"])
    elif operation == "harvest":
        scores = sam(config, request)
    elif operation == "stems":
        stems(config)
    else:
        clearvoice(config)
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (
        1048576 if sys.platform == "darwin" else 1024
    )
    Path("report.json").write_text(
        json.dumps(dict(peak_mib=peak, judge_scores=scores), allow_nan=False)
    )


if __name__ == "__main__":

    def offline(event, args):
        if event in {"socket.connect", "socket.getaddrinfo"}:
            raise PermissionError("Offline processing worker")

    sys.addaudithook(offline)
    run(**json.loads(Path("request.json").read_text()))
