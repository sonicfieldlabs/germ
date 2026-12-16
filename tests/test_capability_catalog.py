"""Public catalog parity, controls and read-only host eligibility."""

import json
from fastapi.testclient import TestClient
import pytest
from akousma.resource_admission import heavy_lease
from server.main import app
from server.registry import registry
from server.generation import catalog


def test_catalogs_share_controls_without_loading(tmp_path, monkeypatch):
    monkeypatch.setenv("LISTENINGSTACK_RESOURCE_DIR", str(tmp_path / "leases"))
    monkeypatch.delenv("GERM_ACE_CONFIG", raising=False)
    monkeypatch.delenv("GERM_GENERATORS_CONFIG", raising=False)
    for provider in registry.providers.values():
        monkeypatch.setattr(provider, "load_model", lambda *a: pytest.fail("loaded"))
        monkeypatch.setattr(provider, "generate", lambda *a: pytest.fail("generated"))
    client = TestClient(app)
    providers = client.get("/models").json()["providers"]
    response = client.get("/capabilities")
    assert response.status_code == 200 and len(response.content) < 512 * 1024
    assert response.json()["legacy_models"] == providers
    assert response.json()["contract"] == "listening-stack/capability-catalog/v1"
    by_id = {p["id"]: p for p in providers}
    for row in client.get("/workspace/capabilities").json()["generators"]:
        owner = by_id[row["provider"]]
        info = owner["capabilities"][row["model"]]
        assert info == row["capability"]
        assert row["controls"] == owner["controls"][row["model"]] == info["controls"]
        assert row["operations"] == info["controls"]["operations"]
        assert (
            row["available"]
            == info["state"]["available"]
            == (row["model"] in owner["ready_models"])
        )
        assert row["available"] or info["state"]["reason_code"] and info["state"]["reason"]
    assert by_id["mock"]["capabilities"]["mock-sine"]["state"]["simulated"]
    assert by_id["synthesis"]["capabilities"]["additive"]["state"]["available"]
    ace = by_id["ace_step"]
    assert ace["models"] == []
    turbo = ace["capabilities"]["acestep-v15-turbo"]
    assert turbo["state"]["reason_code"] == "not_provisioned"
    assert turbo["controls"]["fixed"] == dict(steps=8, cfg_scale=1)
    assert turbo["controls"]["constraints"]["max_inpaint_ranges"] == 1
    assert not (tmp_path / "leases").exists()


def test_structural_admission_busy_and_research_restriction(tmp_path, monkeypatch):
    monkeypatch.setenv("LISTENINGSTACK_RESOURCE_DIR", str(tmp_path / "leases"))
    monkeypatch.setenv("GERM_ACE_CONFIG", str(tmp_path / "private.json"))
    monkeypatch.setenv("GERM_GENERATORS_CONFIG", str(tmp_path / "private.json"))
    monkeypatch.setenv("LISTENINGSTACK_MODEL_BUDGET_MIB", "16384")

    def read():
        return {p.id: p.capabilities for p in registry.list_status()}

    assert str(tmp_path) not in json.dumps(read())
    assert read()["ace_step"]["acestep-v15-turbo"]["state"]["reason_code"] == "unverified"

    def disabled(*args):
        raise ValueError("Enable the noncommercial research profile explicitly")

    monkeypatch.setattr(catalog, "generation_deployment", disabled)
    monkeypatch.setattr(
        catalog,
        "ace_deployment",
        lambda: dict(revision="a" * 40, evaluation_sha256="b" * 64, python="/private/python"),
    )
    monkeypatch.setattr(catalog.platform, "system", lambda: "Darwin")
    assert read()["yue2"]["m-a-p/YuE2-3B"]["state"]["reason_code"] == "research_disabled"
    info = read()["ace_step"]["acestep-v15-turbo"]
    assert info["state"]["admitted"] and info["state"]["available"]
    assert not info["evidence"]["verified"] and "/private" not in json.dumps(info)
    with heavy_lease("other", "testing"):
        assert read()["ace_step"]["acestep-v15-turbo"]["state"]["reason_code"] == "busy"
        assert read()["synthesis"]["additive"]["state"]["available"]
    assert read()["ace_step"]["acestep-v15-turbo"]["state"]["available"]
    monkeypatch.setenv("LISTENINGSTACK_MODEL_BUDGET_MIB", "16383")
    assert read()["ace_step"]["acestep-v15-turbo"]["state"]["reason_code"] == "over_budget"


def test_unavailable_provider_cannot_expose_exception_text(monkeypatch):
    def broken():
        raise OSError("private credentials in /private/worker")

    monkeypatch.setattr(registry.get("stable_audio_python"), "is_available", broken)
    result = TestClient(app).get("/capabilities")
    assert result.status_code == 200 and "/private/worker" not in result.text
    python = next(
        row for row in result.json()["legacy_models"] if row["id"] == "stable_audio_python"
    )
    assert not python["available"] and not python["ready_models"]
