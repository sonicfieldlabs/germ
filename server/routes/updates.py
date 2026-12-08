from __future__ import annotations

import logging
import re
from typing import Any

import httpx
from fastapi import APIRouter

from server.identity import __version__

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/updates", tags=["updates"])

GITHUB_REPO = "sonicfieldlabs/germ"
GITHUB_LATEST_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"


def parse_semver(raw: str) -> tuple[int, int, int]:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", raw or "")
    if not match:
        return (0, 0, 0)
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def is_newer_version(latest: str, current: str) -> bool:
    return parse_semver(latest) > parse_semver(current)


async def fetch_latest_release(timeout: float = 5.0) -> dict[str, Any]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"sonicfield-germ/{__version__}",
    }
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        response = await client.get(GITHUB_LATEST_URL, headers=headers)
        response.raise_for_status()
        payload = response.json()
        return payload if isinstance(payload, dict) else {}


@router.get("/check")
async def check_for_updates() -> dict[str, Any]:
    """Compare installed GERM version against the latest GitHub Release (read-only)."""
    try:
        release = await fetch_latest_release()
    except Exception:
        logger.warning("Failed to fetch latest GERM release from GitHub", exc_info=True)
        return {
            "status": "unavailable",
            "repo": GITHUB_REPO,
            "current_version": __version__,
            "latest_version": None,
            "latest_tag": None,
            "update_available": False,
            "release_url": f"https://github.com/{GITHUB_REPO}/releases",
            "update_command": "sfl-update update germ",
            "detail": "Could not reach GitHub releases.",
        }

    tag = str(release.get("tag_name") or "").strip()
    latest = tag.lstrip("v") if tag else ""
    assets = release.get("assets") or []
    macos_asset = next(
        (
            {
                "name": str(a.get("name", "")),
                "url": str(a.get("browser_download_url", "")),
                "size": int(a.get("size", 0) or 0),
            }
            for a in assets
            if isinstance(a, dict) and str(a.get("name", "")).endswith((".app.zip", ".dmg"))
        ),
        None,
    )
    return {
        "status": "ok",
        "repo": GITHUB_REPO,
        "current_version": __version__,
        "latest_version": latest or None,
        "latest_tag": tag or None,
        "update_available": bool(latest) and is_newer_version(latest, __version__),
        "release_url": str(
            release.get("html_url") or f"https://github.com/{GITHUB_REPO}/releases"
        ),
        "macos_asset": macos_asset,
        "update_command": "sfl-update update germ",
    }
