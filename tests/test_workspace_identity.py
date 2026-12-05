import os
import subprocess
import sys


def test_workspace_identity_and_final_mutation_fence(tmp_path):
    code = """
from fastapi.testclient import TestClient
from server.main import app
with TestClient(app) as client:
    identity = client.get('/owner/identity').json()
    assert identity['owner'] == 'germ' and len(identity['binding']) == 64
    assert client.post('/api/jobs/cancel-all').status_code == 409
"""
    env = dict(os.environ)
    env.update(
        LISTENINGSTACK_WORKSPACE_ID="ws_0123456789abcdef01234567",
        LISTENINGSTACK_WORKSPACE_GENERATION="generation-one",
        GERM_OUTPUT_DIR=str(tmp_path / "output"),
    )
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_canonical_khipu_workspace_env_and_headers(tmp_path):
    code = """
from fastapi.testclient import TestClient
from server.main import app
with TestClient(app) as client:
    identity = client.get('/owner/identity').json()
    assert identity['owner'] == 'germ'
    assert identity['workspace_id'] == 'ws_khipu_canonical_0001'
    assert identity['generation'] == 'gen-khipu-1'
    assert client.post('/api/jobs/cancel-all').status_code == 409
    khipu_headers = {
        'X-Khipu-Workspace': identity['workspace_id'],
        'X-Khipu-Generation': identity['generation'],
        'X-Khipu-Binding': identity['binding'],
    }
    assert client.post('/api/jobs/cancel-all', headers=khipu_headers).status_code == 404
    dual_headers = {
        **khipu_headers,
        'X-Centaur-Workspace': identity['workspace_id'],
        'X-Centaur-Generation': identity['generation'],
        'X-Centaur-Binding': identity['binding'],
    }
    assert client.post('/api/jobs/cancel-all', headers=dual_headers).status_code == 404
    conflict_headers = {**khipu_headers, 'X-Centaur-Workspace': 'ws_other'}
    assert client.post('/api/jobs/cancel-all', headers=conflict_headers).status_code == 409
"""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("KHIPU_WORKSPACE_", "TELAR_WORKSPACE_", "LISTENINGSTACK_WORKSPACE_"))
    }
    env.update(
        KHIPU_WORKSPACE_ID="ws_khipu_canonical_0001",
        KHIPU_WORKSPACE_GENERATION="gen-khipu-1",
        GERM_OUTPUT_DIR=str(tmp_path / "output"),
    )
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_conflicting_workspace_env_fails_closed(tmp_path):
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("KHIPU_WORKSPACE_", "TELAR_WORKSPACE_", "LISTENINGSTACK_WORKSPACE_"))
    }
    env.update(
        KHIPU_WORKSPACE_ID="ws_a",
        LISTENINGSTACK_WORKSPACE_ID="ws_b",
        GERM_OUTPUT_DIR=str(tmp_path / "output"),
    )
    result = subprocess.run(
        [sys.executable, "-c", "import server.main"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "conflicts with legacy" in result.stderr
