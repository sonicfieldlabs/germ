"""Single-job MLX process. Only the provider's homogeneous text batches enter here."""

from contextlib import redirect_stdout
from functools import lru_cache
import json
from pathlib import Path
import sys


def main():
    manifest = Path(sys.argv[1])
    commands = json.loads(manifest.read_text())
    if not 2 <= len(commands) <= 4:
        raise ValueError("Invalid MLX batch size")
    sys.path.insert(0, str(Path.cwd() / "scripts"))
    import sa3_mlx as sa3

    # The pinned CLI uses fresh local state in main(), including the explicit
    # random key. Cache immutable model loaders only for this child process.
    sa3.T5Gemma.from_npz = staticmethod(lru_cache(1)(sa3.T5Gemma.from_npz))
    sa3.load_dit = lru_cache(1)(sa3.load_dit)
    sa3.load_decoder = lru_cache(1)(sa3.load_decoder)
    for index, args in enumerate(commands):
        if any(option in args for option in ("--lora", "--init-audio", "--inpaint-range")):
            raise ValueError("Only unmodified text models may share a process")
        sys.argv = ["sa3", *args]
        with (manifest.parent / f"item-{index}.log").open("w") as log, redirect_stdout(log):
            sa3.main()
        if sa3.mx.get_peak_memory() > 12288 * 1024**2:
            raise MemoryError("Batch exceeded the managed MLX reservation")


if __name__ == "__main__":
    main()
