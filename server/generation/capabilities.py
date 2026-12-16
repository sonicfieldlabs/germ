"""Execution facts shared by the provider registry, catalog and output receipts."""


def controls(provider, model):
    fixed = {}
    duration = "requested"
    seed = "requested"
    if provider=="elevenlabs":
        return dict(duration_mode="requested",seed_mode="unused",fixed={"output_format":"mp3_44100_128","batch_size":1},cancellation="local_only")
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
    if provider == "ace_step":
        receipt = metadata.get("ace_step", {})
        params.update(batch_size=1)
        if receipt.get("cover_strength") is not None:
            params["cover_strength"] = receipt["cover_strength"]
        if receipt.get("edit_ranges"):
            params["inpaint_ranges"] = receipt["edit_ranges"]
        if receipt.get("normalization"):
            params["normalization"] = receipt["normalization"]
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
    if provider in {"stable_audio_python", "stable_audio_mlx", "stability_api", "mock"}:
        params["batch_size"] = request.get("batch_size")
    if provider == "stable_audio_python":
        params["chunked_decode"] = request.get("chunked_decode")
    if request.get("init_noise_level") is not None and provider in {
        "stable_audio_mlx",
        "stable_audio_python",
        "stability_api",
    }:
        params["init_noise_level"] = request["init_noise_level"]
    if spec["duration_mode"] in {"requested", "upper_bound"}:
        params["duration"] = request.get("duration")
    return {**spec, "parameters": params}


def catalog_controls(provider, model, *, encoder=False, lora=False):
    """Request limits and operations. Keep effective output metadata separate."""
    from server.generation.deployment import MODELS
    from server.workspace_capabilities import MODELS as workspace

    spec = controls(provider, model)
    operations = ["generate"]
    adjustable = ["prompt"]
    minimum, maximum = None, 380
    constraints = {}
    checkpoint = "medium" if model == "medium-mlx" else model
    for owner, variant, _, low, high, actions in workspace.values():
        if (owner, variant) == (provider, checkpoint):
            minimum, maximum = low, high
            operations = list(actions)
            break
    if provider=="elevenlabs":
        from server.generation.hosted import LIMITS
        minimum,maximum,limit=LIMITS[model]
        constraints.update(batch_size=1,max_prompt_chars=limit,manual_only=True,live_qualified=False)
    elif provider in {"stable_audio_mlx", "stable_audio_python", "stability_api", "mock"}:
        if provider == "stable_audio_mlx" and not encoder:
            operations = ["generate"]
        else:
            operations = ["generate", "variation", "inpaint", "continue"]
        constraints.update(edit_batch_size=1, max_batch_size=16)
        if provider == "mock":
            adjustable = ["batch_size"]
        else:
            adjustable += ["batch_size"]
            if "variation" in operations:
                adjustable.append("init_noise_level")
                constraints["variation_noise"] = [0.01 if provider == "stable_audio_mlx" else 0, 1]
            if provider == "stable_audio_python":
                adjustable.append("chunked_decode")
            adjustable += ["negative_prompt", "steps", "cfg_scale"]
        if provider == "stability_api":
            minimum = 1
            constraints.update(
                steps=[4, 8],
                cfg_scale=[1, 25],
                edit_batch_size=1,
                input_seconds=[6, 380],
                input_formats=["wav", "mp3"],
            )
        else:
            if model.startswith("small-") and provider == "stable_audio_python":
                maximum = 120
            if provider != "mock":
                spec["lora"] = lora
    elif provider == "ace_step":
        adjustable += ["bpm", "key", "meter", "language", "lyrics", "init_noise_level"]
        constraints.update(
            max_prompt_chars=512,
            variation_noise=[0, 1],
            bpm=[30, 300],
            meter=["2", "3", "4", "6"],
            max_input_bytes=32 * 1024 * 1024,
            continuation=False,
            chunked_decode=False,
            normalization=dict(stage="upstream", enabled=True, target_dbfs=-1.0),
            max_lyrics_chars=4096,
            batch_size=1,
            max_inpaint_ranges=1,
            max_input_seconds=30,
            negative_prompt=False,
            lora=False,
        )
    elif provider in MODELS:
        minimum, maximum = 1, 30
        constraints.update(batch_size=1, lora=False, negative_prompt=False)
        if provider in {"yue2", "ace_music_flash"}:
            adjustable.append("lyrics")
            constraints["max_lyrics_chars"] = 4096
    elif provider == "synthesis":
        minimum, maximum = 0.1, 30
        adjustable = ["synthesis"]
        constraints.update(batch_size=1, lora=False, negative_prompt=False)
        if model in {"sample", "granular", "wavetable", "audification"}:
            constraints["requires_source"] = True
    elif provider == "research":
        operations, adjustable = ["audio-to-audio"], ["research"]
        maximum = None
        constraints["max_input_seconds"] = 30
    if spec["seed_mode"] == "requested":
        adjustable.append("seed")
    if spec["duration_mode"] in {"requested", "upper_bound"}:
        adjustable.append("duration")
    return dict(
        **spec,
        operations=operations,
        min_duration=minimum,
        max_duration=maximum,
        adjustable=adjustable,
        constraints=constraints,
    )
