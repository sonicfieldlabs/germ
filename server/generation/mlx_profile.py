"""Read optional timing evidence from the pinned MLX command. Never infer missing stages."""

import re


def profile(log):
    log = re.sub(r"\x1b\[[\d;]*m", "", log)
    result = {}
    for name, pattern in {
        "text_encode": r"\[1/5\] T5Gemma encode[^\n]*?(\d+(?:\.\d+)?) ms",
        "conditioning": r"\[2/5\] Conditioning[^\n]*?(\d+(?:\.\d+)?) ms",
        "diffusion": r"\n +sample (\d+(?:\.\d+)?) ms",
        "decode": r"\n +decode[^\n]*?(\d+(?:\.\d+)?) ms",
        "wav_write": r"\[5/5\] Unpatch[^\n]*?(\d+(?:\.\d+)?) ms",
    }.items():
        match = re.search(pattern, log)
        if match:
            result[name + "_ms"] = float(match[1])
    for key, section in (("dit_load", "3"), ("decoder_load", "4")):
        part = log.partition("[" + section + "/5]")[2].partition("\n  [")[0]
        match = re.search(r"\n +load (\d+(?:\.\d+)?) *(ms|s)", part)
        if match:
            result[key + "_ms"] = float(match[1]) * (1000 if match[2] == "s" else 1)
    match = re.search(r"done +(\d+(?:\.\d+)?)s wall .*peak RAM +(\d+(?:\.\d+)?) (GB|MB)", log)
    if match:
        result.update(cli_wall_s=float(match[1]), peak_ram=float(match[2]), peak_unit=match[3])
    return result
