from __future__ import annotations

import argparse
from pathlib import Path
from threading import Lock

import httpx


DEFAULT_BASE_URL = "http://127.0.0.1:5178"


class GermClient:
    def __init__(self, base_url: str = DEFAULT_BASE_URL, timeout: float = 600.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.client = httpx.Client(timeout=timeout)
        self._binding: dict[str, str] | None = None
        self._identity_lock = Lock()

    def _post(self, path: str, payload: dict) -> dict:
        # Pin once. Never automatically retry a write after a stale binding.
        with self._identity_lock:
            if self._binding is None:
                identity = self.client.get(f"{self.base_url}/owner/identity").raise_for_status().json()
                if identity.get("owner") != "germ" or identity.get("mode") not in {"legacy", "workspace"}:
                    raise ValueError("Unexpected GERM owner")
                headers = {}
                if identity["mode"] == "workspace":
                    if not all(identity.get(k) for k in ("workspace_id", "generation", "binding")):
                        raise ValueError("Incomplete GERM workspace identity")
                    headers = {
                        "X-Khipu-Workspace": identity["workspace_id"],
                        "X-Khipu-Generation": str(identity["generation"]),
                        "X-Khipu-Binding": identity["binding"],
                    }
                self._binding = headers
        response = self.client.post(f"{self.base_url}{path}", json=payload, headers=self._binding)
        return response.raise_for_status().json()

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> "GermClient":
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.close()

    def health(self) -> dict:
        return self.client.get(f"{self.base_url}/health").raise_for_status().json()

    def models(self) -> dict:
        return self.client.get(f"{self.base_url}/models").raise_for_status().json()

    def diagnostics(self) -> dict:
        return self.client.get(f"{self.base_url}/diagnostics").raise_for_status().json()

    def huggingface_status(self, *, check_models: bool = False) -> dict:
        response = self.client.get(
            f"{self.base_url}/huggingface/status",
            params={"check_models": str(check_models).lower()},
        )
        return response.raise_for_status().json()

    def submit_job(self, mode: str, request: dict) -> dict:
        payload = {"mode": mode, "request": request}
        return self._post("/jobs/submit", payload)

    def job(self, job_id: str) -> dict:
        return self.client.get(f"{self.base_url}/jobs/{job_id}").raise_for_status().json()

    def generate(
        self,
        prompt: str,
        *,
        provider: str = "mock",
        model: str = "mock-sine",
        duration: float = 4.0,
        seed: int = -1,
        output_name: str | None = None,
    ) -> dict:
        payload = {
            "provider": provider,
            "model": model,
            "prompt": prompt,
            "duration": duration,
            "seed": seed,
            "output_name": output_name,
        }
        return self._post("/generate", payload)

    def audio_to_audio(
        self,
        input_audio_path: str | Path,
        prompt: str,
        *,
        provider: str = "mock",
        model: str = "mock-sine",
        duration: float = 4.0,
        init_noise_level: float = 0.45,
    ) -> dict:
        payload = {
            "provider": provider,
            "model": model,
            "prompt": prompt,
            "input_audio_path": str(input_audio_path),
            "duration": duration,
            "init_noise_level": init_noise_level,
        }
        return self._post("/audio-to-audio", payload)

    def inpaint(
        self,
        input_audio_path: str | Path,
        prompt: str,
        ranges: list[tuple[float, float]],
        *,
        provider: str = "mock",
        model: str = "mock-sine",
        duration: float = 8.0,
    ) -> dict:
        payload = {
            "provider": provider,
            "model": model,
            "prompt": prompt,
            "input_audio_path": str(input_audio_path),
            "inpaint_ranges": ranges,
            "duration": duration,
        }
        return self._post("/inpaint", payload)

    def continue_audio(
        self,
        input_audio_path: str | Path,
        prompt: str,
        *,
        source_duration: float,
        target_duration: float,
        provider: str = "mock",
        model: str = "mock-sine",
    ) -> dict:
        payload = {
            "provider": provider,
            "model": model,
            "prompt": prompt,
            "input_audio_path": str(input_audio_path),
            "source_duration": source_duration,
            "target_duration": target_duration,
            "duration": target_duration,
        }
        return self._post("/continue", payload)


# Backward-compatible import for clients built before the public rename.
GerminatorClient = GermClient


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--prompt", default="short dry wood impact, close microphone")
    parser.add_argument("--provider", default="mock")
    parser.add_argument("--model", default="mock-sine")
    args = parser.parse_args()

    with GermClient(args.base_url) as client:
        print(client.health())
        print(client.generate(args.prompt, provider=args.provider, model=args.model))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
