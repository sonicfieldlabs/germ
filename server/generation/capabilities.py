"""Execution facts shared by the provider registry, catalog and output receipts."""


def controls(provider, model):
    fixed = {}
    duration = "requested"
    seed = "requested"
    if provider == "moss_sfx":
        fixed = {"steps": 100, "cfg_scale": 4.0}
    elif provider == "ace_step":
        fixed = {"steps": 8, "cfg_scale": 1.0}
    elif provider in {"kokoro", "piper"}:
        duration, seed = "speech", "unused"
    elif provider == "yue2":
        duration = "song_structure"
        fixed = {"cot": "full"}
    elif provider == "ace_music_flash":
        duration = "upper_bound"
    elif provider == "synthesis" and model not in {"physical-string", "granular", "band-noise"}:
        seed = "unused"
    elif provider == "stability_api":
        seed = "remote"
    elif provider == "research":
        duration, seed = "operation", "operation"
    elif provider not in {"mock", "stable_audio_mlx", "stable_audio_python", "synthesis"}:
        duration, seed = "unspecified", "unspecified"
    return dict(
        duration_mode=duration,
        seed_mode=seed,
        fixed=fixed,
        cancellation="local_polling"
        if provider == "stability_api"
        else "between_stages"
        if provider == "stable_audio_python"
        else "cooperative",
    )


def effective(provider, model, request, seed, metadata):
    spec = controls(provider, model)
    params = dict(spec["fixed"])
    if provider in {"stable_audio_python", "stable_audio_mlx", "stability_api"}:
        params.update(steps=request.get("steps"), cfg_scale=request.get("cfg_scale"))
    if provider == "synthesis":
        params.update(metadata.get("synthesis", {}).get("effective_parameters", {}))
    if spec["seed_mode"] == "remote":
        if "api_reported_seeds" in metadata:
            params["range_seeds"] = metadata["api_reported_seeds"]
        else:
            params["seed"] = metadata.get("api_reported_seed")
    if spec["seed_mode"] == "requested":
        if metadata.get("range_seeds"):
            params["range_seeds"] = metadata["range_seeds"]
        else:
            params["seed"] = seed
    if provider == "stable_audio_python":
        params.update(
            batch_size=request.get("batch_size"), chunked_decode=request.get("chunked_decode")
        )
    if request.get("init_noise_level") is not None and provider in {
        "stable_audio_mlx",
        "stable_audio_python",
        "stability_api",
    }:
        params["init_noise_level"] = request["init_noise_level"]
    if spec["duration_mode"] in {"requested", "upper_bound"}:
        params["duration"] = request.get("duration")
    return {**spec, "parameters": params}
