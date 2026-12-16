"""Explicit owner-side consent. No bearer token or credential crosses the API."""

import getpass
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Literal
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

SFX = "eleven_text_to_sound_v3"
MUSIC = "music_v2_5"
FORMAT = "mp3_44100_128"
LIMITS = {SFX: (0.5, 30, 450), MUSIC: (3, 380, 4100)}
MODELS = {"eleven-sfx": SFX, "eleven-music": MUSIC}
FIELDS = {"provider", "model", "prompt", "duration", "request_id", "output_format"}


def native(action, data=b""):
    if sys.platform != "darwin":
        return None
    try:
        result = subprocess.run(
            ["/usr/bin/swift", str(Path(__file__).with_name("owner.swift")), action],
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=120,
            env={k: os.environ[k] for k in ("HOME", "TMPDIR") if k in os.environ}
            | {"PATH": "/usr/bin:/bin"},
        )
        return result.stdout if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def enabled():
    return os.getenv("GERM_ENABLE_ELEVENLABS") == "1"


def source():
    if not enabled():
        return None
    if os.getenv("ELEVENLABS_API_KEY"):
        return "environment"
    if os.getenv("GERM_ELEVENLABS_KEYCHAIN") == "1":
        return "keychain"
    return None


def credential():
    origin = source()
    key = (
        os.getenv("ELEVENLABS_API_KEY", "").encode()
        if origin == "environment"
        else native("get")
        if origin == "keychain"
        else None
    )
    if not key or len(key) > 512 or not all(32 < b < 127 for b in key):
        raise ValueError("Hosted credential unavailable")
    return key


class Intent(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    provider: Literal["elevenlabs"]
    model: Literal["eleven_text_to_sound_v3", "music_v2_5"]
    prompt: str
    duration: float
    request_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,98}$")
    output_format: Literal["mp3_44100_128"] = FORMAT

    @model_validator(mode="after")
    def bounds(self):
        low, high, limit = LIMITS[self.model]
        if not low <= self.duration <= high or self.duration != round(self.duration, 3):
            raise ValueError("Duration must be in range with millisecond precision")
        if (
            not self.prompt.strip()
            or len(self.prompt) > limit
            or self.prompt != self.prompt.strip()
        ):
            raise ValueError("Use a nonempty, trimmed prompt within the model limit")
        return self

    def wire(self):
        music = self.model == MUSIC
        body = (
            dict(prompt=self.prompt, music_length_ms=round(self.duration * 1000))
            if music
            else dict(text=self.prompt, duration_seconds=self.duration)
        )
        return dict(
            path=("/v1/music" if music else "/v1/sound-generation") + "?output_format=" + FORMAT,
            body=dict(model_id=self.model, **body),
        )

    def binding(self):
        from server.workspace_compat import workspace_generation, workspace_id

        return dict(
            provider=self.provider,
            request_id=self.request_id,
            workspace=workspace_id(),
            generation=workspace_generation(),
            duration=self.duration,
            **self.wire(),
        )


_lock = threading.Lock()
_dialog = threading.Lock()
_grants = {}


def retained(storage, request_id):
    from server.job_journal import JobConflict

    try:
        return storage.job_journal.lookup_request(request_id)
    except JobConflict:
        raise HTTPException(
            409, "Retained request belongs to a different workspace generation"
        ) from None


def review(intent, storage):
    if not enabled():
        raise HTTPException(403, "Hosted generation disabled")
    if not _dialog.acquire(False):
        raise HTTPException(409, "Review already open")
    try:
        if retained(storage, intent.request_id):
            raise HTTPException(409, "Request already retained. Check its status.")
        try:
            credential()
        except ValueError:
            raise HTTPException(503, "Hosted credential unavailable") from None
        binding = intent.binding()
        if not binding["workspace"] or not binding["generation"]:
            raise HTTPException(403, "A bound workspace generation is required")
        if native("review", json.dumps(binding, indent=2, sort_keys=True).encode()) != b"":
            raise HTTPException(403, "Owner approval absent or declined")
        with _lock:
            _grants.clear()
            _grants[intent.request_id] = (binding, time.monotonic() + 90)
        return dict(approved=True, expires_in=90, request_id=intent.request_id)
    finally:
        _dialog.release()


def consume(intent):
    with _lock:
        grant = _grants.pop(intent.request_id, None)
    if not enabled() or not grant or grant[0] != intent.binding() or grant[1] <= time.monotonic():
        raise HTTPException(403, "Fresh human approval required for this exact request")
    return grant


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("status", "set", "remove"))
    action = parser.parse_args().action
    if action == "set" and not sys.stdin.isatty():
        raise SystemExit("Interactive terminal required")
    data = getpass.getpass("Keychain value: ").encode() if action == "set" else b""
    if native(action, data) is None:
        raise SystemExit("Keychain item unavailable or operation declined")
    print("Keychain operation succeeded")
