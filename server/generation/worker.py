"""One offline generation in the admitted model's own Python environment."""

import json
from pathlib import Path
import sys


def render(provider, config, prompt, lyrics, seed, duration, root):
    checkpoint = Path(config["checkpoint"])
    output = root / "render.wav"
    if provider == "yue2":
        from yue2 import YuE2Pipeline

        pipe = YuE2Pipeline.from_pretrained(
            str(checkpoint.parent), device=config["runtime_backend"]
        )
        try:
            song = pipe(style=prompt, lyrics=lyrics, cot="full", seed=seed)
            song.save(str(output))
            song.save_artifacts(str(root / "score"))
            abc = next((root / "score").rglob("*.abc"), None)
            if abc and not abc.is_symlink() and abc.stat().st_size < 524288:
                (root / "score.abc").write_text(abc.read_text())
        finally:
            pipe.close()
    elif provider == "moss_sfx":
        import torch
        from moss_soundeffect_v2 import MossSoundEffectPipeline

        torch.manual_seed(seed)
        pipe = MossSoundEffectPipeline.from_pretrained(
            str(checkpoint.parent), torch_dtype=torch.bfloat16, device=config["runtime_backend"]
        )
        wave = pipe(prompt=prompt, seconds=duration, num_inference_steps=100, cfg_scale=4.0)
        pipe.save_audio(wave, str(output))
    elif provider == "kokoro":
        import numpy as np
        import soundfile as sf
        from kokoro import KModel, KPipeline

        model = KModel(config=config["config"], model=str(checkpoint)).eval()
        pipe = KPipeline(lang_code=config.get("language", "a"), model=model)
        chunks = [np.asarray(audio) for _, _, audio in pipe(prompt, voice=config["voice"])]
        sf.write(output, np.concatenate(chunks), 24000)
    elif provider == "piper":
        import wave

        try:
            from piper import PiperVoice
        except ImportError:
            from piper_tts import PiperVoice
        voice = PiperVoice.load(str(checkpoint), config_path=config["config"])
        with wave.open(str(output), "wb") as handle:
            voice.synthesize_wav(prompt, handle)
    else:
        raise ValueError("Unknown standalone generator")


if __name__ == "__main__":
    request = Path(sys.argv[1])
    render(**json.loads(request.read_text()), root=request.parent)
