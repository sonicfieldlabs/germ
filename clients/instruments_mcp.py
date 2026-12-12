"""Optional stdio bridge. Install mcp and httpx in the client's environment."""

import os
import re
from typing import Literal
import httpx
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("germ-instruments")


def call(path, body=None):
    url = os.getenv("GERM_URL", "http://127.0.0.1:5178")
    if not re.fullmatch(r"http://(?:127\.0\.0\.1|localhost):[0-9]{1,5}", url):
        raise ValueError("Loopback required")
    headers = {}
    if token := os.getenv("GERM_AUTH_TOKEN"):
        headers["Authorization"] = "Bearer " + token
    with httpx.Client(base_url=url, headers=headers, trust_env=False, timeout=15) as http:
        owner = http.get("/owner/identity").raise_for_status().json()
        if owner["owner"] != "germ":
            raise ValueError("Unexpected owner")
        if owner["mode"] == "workspace":
            http.headers.update(
                {
                    "X-Khipu-Workspace": owner["workspace_id"],
                    "X-Khipu-Generation": str(owner["generation"]),
                    "X-Khipu-Binding": owner["binding"],
                }
            )
        r = http.get(path) if body is None else http.post(path, json=body)
        if r.is_error:
            raise ValueError(f"Owner refused operation ({r.status_code})")
        data = r.json()
        return {
            k: data[k]
            for k in (
                "id",
                "status",
                "task",
                "operation",
                "sound_id",
                "model",
                "sha256",
                "partial",
                "frames",
                "trajectory_sha256",
                "seq",
                "stats",
            )
            if k in data
        }


def operate(identifier, action, task, params):
    if not re.fullmatch("[a-zA-Z0-9_-]{1,72}", identifier):
        raise ValueError("Invalid ID")
    if action == "start":
        if params.get("grant") not in (None, "derive-and-retain", "authorized-voice"):
            raise ValueError("Invalid grant")
        return call("/performance/start", {**params, "request_id": identifier, "task": task})
    url = "/performance/" + identifier
    data = call(url)
    if data.get("task", data.get("operation")) != task:
        raise ValueError("Different instrument")
    if action == "inspect":
        return data
    return call(url, dict(action=action, controls=params.get("controls")))


@mcp.tool()
def germ_stream_realtime(
    request_id: str,
    action: Literal["start", "update", "inspect", "record", "keep", "cancel"],
    options: dict,
    task: Literal["stream", "accompany"] = "stream",
):
    """Create or control a bounded music stream. Pass model, controls and explicit input permissions in options. No PCM is returned."""
    return operate(request_id, action, task, options)


@mcp.tool()
def germ_synthesize_voice(
    request_id: str, action: Literal["start", "inspect", "cancel"], options: dict
):
    """Render an explicitly authorized reference. Include model, source, sha256, grant, purpose and prompt."""
    return operate(request_id, action, "voice", options)


@mcp.tool()
def deriva_explore_sound(
    request_id: str,
    action: Literal["start", "update", "inspect", "record", "keep", "cancel", "rerender"],
    options: dict,
):
    """Explore one authorized source by digest. Start with capture=false for preview. For rerender include replay with the original ID and a new request ID."""
    if action == "rerender":
        return call("/deriva/rerender", {**options, "request_id": request_id, "task": "deriva"})
    return operate(request_id, action, "deriva", options)


if __name__ == "__main__":
    mcp.run()
