"""G7 control, transfer, receipt and process boundaries."""

import hashlib
import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace

from akousma.residency import ResidentPool, resident_status
from fastapi.testclient import TestClient
import numpy as np
import pytest

from server import post_rank
from server.generation.capabilities import effective
from server.job_journal import JobJournal
from server.main import app
from server.providers.stable_audio_mlx_provider import StableAudioMLXProvider
from server.providers.stable_audio_python_provider import StableAudioPythonProvider
from server.registry import ProviderRegistry, settings, storage
from server.schemas import GenerateRequest
from server.workspace_capabilities import catalog


def test_ordered_adapter_switch_replacement_and_invalidation(monkeypatch, tmp_path):
    provider = StableAudioPythonProvider(
        SimpleNamespace(resolve_existing_model_file_path=lambda name, label: Path(name))
    )
    slots = []

    def load(paths):
        assert not slots
        slots.extend([[Path(path).read_bytes(), None] for path in paths])

    def strength(value, lora_index):
        slots[lora_index][1] = value

    model = SimpleNamespace(model=SimpleNamespace(), load_lora=load, set_lora_strength=strength)
    provider.model = model
    monkeypatch.setitem(
        sys.modules,
        "stable_audio_3.models.lora.model",
        SimpleNamespace(remove_lora_by_index=lambda root, i: slots.pop(i)),
    )
    for name in "AB":
        (tmp_path / name).write_bytes(name.encode())

    def apply(names):
        items = [
            dict(path=str(tmp_path / name), strength=(i + 1) / 4) for i, name in enumerate(names)
        ]
        return provider._apply_request_loras(GenerateRequest(prompt="pulse", lora=items))

    for names in ("A", "B", "AB", "BA", "", "A"):
        receipt = apply(names)
        assert slots == [[name.encode(), (i + 1) / 4] for i, name in enumerate(names)]
        assert [s["sha256"] for s in receipt] == [
            hashlib.sha256(name.encode()).hexdigest() for name in names
        ]
    (tmp_path / "A").write_bytes(b"changed")
    apply("A")
    assert slots == [[b"changed", 0.25]]
    with pytest.raises(ValueError, match="Duplicate"):
        apply("AA")

    def broken(paths):
        load(paths)
        raise RuntimeError("partial load")

    model.load_lora = broken
    with pytest.raises(RuntimeError, match="partial"):
        apply("AB")
    assert provider.model is None and not provider.loaded_loras


def test_one_tensor_transfer_per_take(monkeypatch):
    sizes = []

    class Tensor:
        def __init__(self, x):
            self.x = x
            self.shape = x.shape
            self.ndim = x.ndim

        def __getitem__(self, index):
            return Tensor(self.x[index])

        def numel(self):
            return self.x.size

        def cpu(self):
            sizes.append(self.x.nbytes)
            return self

        def detach(self):
            return self

        float = contiguous = detach

    monkeypatch.setitem(
        sys.modules, "torch", SimpleNamespace(Tensor=Tensor, isfinite=lambda x: np.isfinite(x.x))
    )
    batch = Tensor(np.arange(3 * 2 * 100, dtype=np.float32).reshape(3, 2, 100))
    for i in range(3):
        selected = StableAudioPythonProvider._select_batch(batch, i, max_frames=100)
        assert np.array_equal(selected.x, batch.x[i])
    assert sizes == [800] * 3
    with pytest.raises(ValueError):
        StableAudioPythonProvider._select_batch(batch, 3, max_frames=100)
    assert sum(sizes) == batch.x.nbytes


def test_mlx_readiness_tracks_encoder_and_cli(tmp_path, monkeypatch):
    providers = ProviderRegistry(settings, storage)
    mlx = providers.get("stable_audio_mlx")
    providers.providers = {mlx.provider_id: mlx}
    monkeypatch.setattr(mlx, "is_available", lambda: True)
    monkeypatch.setattr(mlx, "mlx_dir", lambda: tmp_path)
    root = tmp_path / "models/mlx"
    root.mkdir(parents=True)

    def read():
        providers._status_cache = None
        return {row["id"]: row for row in catalog(providers)}

    assert not read()["sm-sfx"]["available"]
    for name in ["t5gemma_f16", "dit_sm-sfx_f16", "same_s_decoder_f32"]:
        (root / f"{name}.npz").touch()
    row = read()["sm-sfx"]
    assert row["available"] and row["operations"] == ["generate"] and not row["controls"]["lora"]
    with pytest.raises(ValueError, match="does not support"):
        mlx._adapters(GenerateRequest(prompt="tap", lora=[dict(path="test.safetensors")]))
    (root / "same_s_encoder_f32.npz").touch()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/sa3_mlx.py").write_text('ap.add_argument("--lora")')
    row = read()["sm-sfx"]
    assert "inpaint" in row["operations"] and row["controls"]["lora"]


def test_reservation_refuses_pressure_and_releases(tmp_path, monkeypatch):
    provider = StableAudioMLXProvider(storage, settings)
    pool = provider._resident_pool = ResidentPool("germ", directory=tmp_path)
    monkeypatch.setenv("LISTENINGSTACK_MODEL_BUDGET_MIB", "12287")
    monkeypatch.setattr(provider, "_run_reserved_sa3", lambda *args: pytest.fail("worker launched"))
    with pytest.raises(ValueError, match="budget"):
        provider.generate(GenerateRequest(prompt="tap"))
    monkeypatch.setenv("LISTENINGSTACK_MODEL_BUDGET_MIB", "12288")
    with pool.use("sa3-mlx", 12288):
        with pytest.raises(TimeoutError):
            with pool.use("second", 1, timeout=0):
                pytest.fail("overcommitted")
    assert not resident_status(tmp_path)["models"]


def test_report_effective_controls():
    request = dict(steps=7, cfg_scale=2, duration=12)
    assert effective("moss_sfx", "m", request, 55, {})["parameters"] == dict(
        steps=100, cfg_scale=4, seed=55, duration=12
    )
    assert not effective("piper", "m", request, 55, {})["parameters"]
    assert effective("stability_api", "m", request, 55, {})["parameters"]["seed"] is None


def test_async_ranking_cancellation_keeps_complete_render(monkeypatch):
    client = TestClient(app)
    entered = threading.Event()

    def score(path, prompt, mock, cancelled):
        entered.set()
        cancelled.wait(5)
        return dict(status="complete", scores={"PQ": 1})

    monkeypatch.setattr(post_rank, "_score", score)
    request = dict(
        provider="mock",
        model="mock-sine",
        prompt="test",
        duration=0.25317,
        post_rank=True,
        batch_size=2,
    )
    response = client.post("/jobs/submit", json=dict(mode="text-to-audio", request=request))
    key = response.json()["job_id"]
    url = f"/jobs/{key}/ranking"
    try:
        assert entered.wait(3)
        job = storage.get_job(key)
        assert job.status == "done" and job.metrics["receipt_ready"]
        assert client.get(url).json()["status"] == "running"
        assert (
            client.post("/generate", json={**request, "post_rank": False}).json()["status"]
            == "done"
        )
    finally:
        assert client.post(url + "/cancel").json()["accepted"]
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        job = storage.get_job(key)
        if job.metrics.get("ranking") == "cancelled" and job.metrics["receipt_ready"]:
            break
        time.sleep(0.01)
    receipt = client.get(f"/jobs/{key}/receipt").json()
    assert receipt["status"] == "done" and len(receipt["audio_files"]) == 2
    assert receipt["metrics"]["ranking"] == "cancelled"
    assert [v["status"] for v in client.get(url).json()["candidate_scores"]] == ["cancelled"] * 2
    for i, r in enumerate(receipt["metrics"]["renders"]):
        m = json.loads(storage.resolve_path(job.metadata_files[i]).read_text())
        assert m["duration"] == r["frames"] / r["sample_rate"] == r["duration"]
        assert m["requested_duration"] == request["duration"] != m["duration"]


def test_ranking_restart_does_not_redispatch(tmp_path):
    journal = JobJournal(tmp_path)
    job = dict(
        job_id="render",
        mode="text-to-audio",
        status="done",
        request={},
        audio_files=["saved.wav"],
        metrics=dict(execution_state="settled", ranking="running", receipt_ready=True),
    )
    journal.admit(job)
    journal.save(job)
    (row,) = journal.reconcile("now")
    assert row["metrics"]["ranking"] == "interrupted" and not row["metrics"]["automatic_replay"]
    assert row["status"] == "done" and row["audio_files"] == ["saved.wav"]


@pytest.mark.parametrize("fail", [True, False])
def test_batch_uses_private_outputs_and_discards_failed_child(tmp_path, monkeypatch, fail):
    from server.audio_io import write_sine_wav

    provider = StableAudioMLXProvider(storage, settings)
    monkeypatch.setattr(provider, "is_available", lambda: True)
    monkeypatch.setattr(provider, "_bundle_ready", lambda *a, **kw: True)
    monkeypatch.setattr(provider, "mlx_dir", lambda: tmp_path)
    python = tmp_path / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.touch()
    monkeypatch.setenv("GERM_MLX_BATCH_RESIDENCY", "1")
    paths = []

    def child(command, job_id):
        manifest = Path(command[-1])
        paths.append(manifest)
        for index, args in enumerate(json.loads(manifest.read_text())):
            assert int(args[args.index("--seed") + 1]) == 23 + index
            output = Path(args[args.index("--out") + 1])
            paths.append(output)
            write_sine_wav(output, duration=0.11)
            output.with_suffix(".log").write_text("x" * 20001 + f"\n  sample {index + 1} ms")
        return dict(command="batch", stdout="", stderr="", returncode=int(fail), error=None)

    monkeypatch.setattr(provider, "_run_process", child)
    result = provider.generate(
        GenerateRequest(
            provider=provider.provider_id,
            model="sm-sfx",
            duration=0.123,
            seed=23,
            batch_size=2,
            prompt="tap",
        )
    )
    assert paths and not any(path.exists() for path in paths)
    if fail:
        assert result.status == "error" and not result.audio_files
    else:
        assert result.status == "done" and result.duration == pytest.approx(0.11)
        renders = storage.get_job(result.job_id).metrics["renders"]
        assert [r["mlx_profile"]["diffusion_ms"] for r in renders] == [1, 2]
        assert all(r["mlx_profile"]["batch_resident"] for r in renders)
