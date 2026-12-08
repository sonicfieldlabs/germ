from __future__ import annotations

from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from server.main import app
from server.routes.updates import is_newer_version, parse_semver


def test_parse_semver_and_compare() -> None:
    assert parse_semver("v0.10.1") == (0, 10, 1)
    assert is_newer_version("0.10.0", "0.9.0") is True
    assert is_newer_version("0.9.0", "0.9.0") is False


def test_updates_check_reports_available_release() -> None:
    fake_release = {
        "tag_name": "v9.9.9",
        "html_url": "https://github.com/sonicfieldlabs/germ/releases/tag/v9.9.9",
        "assets": [
            {
                "name": "GERM-9.9.9-macOS-arm64.app.zip",
                "browser_download_url": "https://example.test/GERM.app.zip",
                "size": 12345,
            }
        ],
    }
    client = TestClient(app)
    with patch("server.routes.updates.fetch_latest_release", new=AsyncMock(return_value=fake_release)):
        res = client.get("/api/updates/check")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok"
    assert body["update_available"] is True
    assert body["latest_version"] == "9.9.9"
    assert body["macos_asset"]["name"] == "GERM-9.9.9-macOS-arm64.app.zip"


def test_updates_check_handles_offline_gracefully() -> None:
    client = TestClient(app)
    with patch(
        "server.routes.updates.fetch_latest_release",
        new=AsyncMock(side_effect=RuntimeError("offline")),
    ):
        res = client.get("/api/updates/check")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "unavailable"
    assert body["update_available"] is False
    assert body["detail"] == "Could not reach GitHub releases."
    assert "offline" not in body["detail"]
