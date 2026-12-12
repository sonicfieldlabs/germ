"""Chamber sessions: named, server-side snapshots of the module graph.

A session is the full serializable Chamber graph (assets, modules,
connections, candidates, clock state) stored as JSON under
``output/sessions/``. Because the daemon owns them, every surface — the
browser dashboard and the native macOS shell — sees the same list and the
same live "current" session, which is what keeps both fronts on one shared
instance instead of diverging through per-browser localStorage.

``_current.json`` is the autosaved live graph (written by the dashboard on
a debounce); named sessions are explicit user saves, same pattern as the
Microcosmos biomes.
"""

from __future__ import annotations

import hashlib
import json
from threading import RLock
from uuid import uuid4
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException

from server.registry import storage
from server.schemas import (
    SessionCurrentRequest,
    SessionResult,
    SessionSaveRequest,
    SessionSummary,
    validate_json_compatible,
)
from server.storage import safe_stem, utc_now_iso


router = APIRouter(prefix="/sessions", tags=["sessions"])

MAX_SESSION_COUNT = 128
MAX_SESSION_GRAPH_BYTES = 4_000_000
CURRENT_SESSION_STEM = "_current"
# A single daemon holds the output root's journal lease. Serialize the entire
# read/compare/replace here, including across different FastAPI worker threads.
_session_lock = RLock()


def _session_dir() -> Path:
    path = storage.settings.session_dir
    path.mkdir(parents=True, exist_ok=True)
    return path


def _graph_counts(graph: dict[str, Any]) -> tuple[int, int, int]:
    nodes = graph.get("nodes") if isinstance(graph.get("nodes"), list) else []
    edges = graph.get("edges") if isinstance(graph.get("edges"), list) else []
    assets = graph.get("assets") if isinstance(graph.get("assets"), list) else []
    return len(nodes), len(edges), len(assets)


def _session_summary(path: Path, data: dict[str, Any]) -> SessionSummary:
    graph = data.get("graph") if isinstance(data.get("graph"), dict) else {}
    node_count, edge_count, asset_count = _graph_counts(graph)
    return SessionSummary(
        id=str(data.get("id") or path.stem)[:256],
        name=str(data.get("name") or path.stem)[:500],
        session_file=storage.relative_path(path),
        created_at=(
            str(data["created_at"])[:100] if isinstance(data.get("created_at"), str) else None
        ),
        updated_at=(
            str(data["updated_at"])[:100] if isinstance(data.get("updated_at"), str) else None
        ),
        node_count=node_count,
        edge_count=edge_count,
        asset_count=asset_count,
        client_id=(str(data["client_id"])[:64] if isinstance(data.get("client_id"), str) else None),
    )


def _read_session(path: Path) -> dict[str, Any]:
    try:
        if (
            path.is_symlink()
            or not path.is_file()
            or path.resolve().parent != _session_dir().resolve()
            or path.stat().st_size > MAX_SESSION_GRAPH_BYTES + 100_000
        ):
            raise HTTPException(status_code=404, detail=f"Session not found: {path.stem}")
    except OSError as exc:
        raise HTTPException(status_code=404, detail=f"Session not found: {path.stem}") from exc
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError, OSError, RecursionError) as exc:
        raise HTTPException(status_code=404, detail=f"Session not found: {path.stem}") from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=422, detail="Session file must contain a JSON object")
    try:
        validate_json_compatible(data, label="session")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return data


def _validate_graph_size(graph: dict[str, Any]) -> None:
    for key in ("nodes", "assets", "edges", "candidates"):
        if key in graph and (
            not isinstance(graph[key], list) or any(not isinstance(row, dict) for row in graph[key])
        ):
            raise HTTPException(422, f"Invalid session {key}")
    for key in ("nodes", "assets"):
        ids = [item.get("id") for item in graph.get(key, [])]
        if any(not isinstance(key_id, str) or not key_id for key_id in ids) or len(set(ids)) != len(
            ids
        ):
            raise HTTPException(422, f"Missing or duplicate ID in session {key}")
    try:
        graph_bytes = len(json.dumps(graph, separators=(",", ":"), allow_nan=False).encode("utf-8"))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="Session graph must be finite JSON") from exc
    if graph_bytes > MAX_SESSION_GRAPH_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Session graph exceeds the {MAX_SESSION_GRAPH_BYTES} byte limit.",
        )


def _write_session(
    path: Path, *, name: str, graph: dict[str, Any], client_id: str | None = None
) -> dict[str, Any]:
    exists = path.exists() or path.is_symlink()
    existing = _read_session(path) if exists else {}
    if exists and (
        existing.get("type") != "germ_session" or not isinstance(existing.get("graph"), dict)
    ):
        raise HTTPException(409, "Preserve the damaged session and choose another name.")
    if exists and existing.get("name") != name:
        raise HTTPException(409, "Another session uses this filename. Choose a different name.")
    now = utc_now_iso()
    artifact = {
        "type": "germ_session",
        "id": path.stem,
        "name": name,
        "created_at": existing.get("created_at") or now,
        "updated_at": now,
        "client_id": client_id,
        "graph": graph,
    }
    _persist(path, artifact)
    return artifact


def _persist(path, artifact):
    # Check the on-disk encoding too. A compact graph just below the limit
    # can otherwise become unreadable after indentation.
    if (
        len(json.dumps(artifact, indent=2, sort_keys=True, allow_nan=False).encode())
        > MAX_SESSION_GRAPH_BYTES + 100_000
    ):
        raise HTTPException(413, "Formatted session exceeds the storage limit.")
    storage.write_json_atomic(path, artifact, touch_library=False)


@router.get("", response_model=list[SessionSummary])
def list_sessions() -> list[SessionSummary]:
    items: list[SessionSummary] = []
    entries: list[tuple[Path, float]] = []
    for path in _session_dir().glob("*.json"):
        try:
            if path.is_symlink() or not path.is_file():
                continue
            entries.append((path, path.stat().st_mtime))
        except OSError:
            continue
    entries.sort(key=lambda item: item[1], reverse=True)
    for path, _ in entries:
        if path.stem == CURRENT_SESSION_STEM:
            continue
        try:
            data = _read_session(path)
        except HTTPException:
            continue
        items.append(_session_summary(path, data))
    return items


@router.post("", response_model=SessionResult)
def save_session(request: SessionSaveRequest) -> SessionResult:
    session_id = safe_stem(request.name, fallback="")
    if session_id.lower() == "current":
        raise HTTPException(422, "Current is reserved for autosave. Choose another session name.")
    if not session_id:
        raise HTTPException(status_code=422, detail="Session name must contain a letter or number.")
    path = _session_dir() / f"{session_id}.json"
    with _session_lock:
        return _save_named(path, request)


def _save_named(path, request):
    named = [item for item in _session_dir().glob("*.json") if item.stem != CURRENT_SESSION_STEM]
    if not path.exists() and len(named) >= MAX_SESSION_COUNT:
        raise HTTPException(status_code=400, detail=f"Session limit reached ({MAX_SESSION_COUNT}).")
    _validate_graph_size(request.graph)
    artifact = _write_session(path, name=request.name, graph=request.graph)
    return SessionResult(
        status="done", session=_session_summary(path, artifact), graph=request.graph
    )


def _resolve_session_assets(graph):
    """Refresh mutable locators only. Keep saved provenance and revisions intact."""
    refs = []
    assets = graph.get("assets")
    for asset in assets if isinstance(assets, list) else []:
        if not isinstance(asset, dict) or asset.get("localOnly"):
            continue
        info = asset.get("metadata")
        if (
            isinstance(info, dict)
            and isinstance(info.get("generation_job_id"), str)
            and isinstance(info.get("sound_id"), str)
        ):
            refs.append((asset, info["generation_job_id"], info["sound_id"]))
    locations = storage.job_journal.relocated_outputs({job for _, job, _ in refs})
    changed = {}
    for asset, job, sound in refs:
        pair = locations.get(job, {}).get(sound)
        if pair:
            audio, metadata = pair
            asset.update(audioPath=audio, storageUri=audio, metadataPath=metadata)
            asset["metadata"].update(
                output_audio_path=audio,
                metadata_path=metadata,
                absolute_output_audio_path=storage.absolute_path(audio),
                absolute_metadata_path=storage.absolute_path(metadata),
            )
            if isinstance(asset.get("id"), str):
                changed[asset["id"]] = pair
    candidates = graph.get("candidates")
    for candidate in candidates if changed and isinstance(candidates, list) else []:
        if isinstance(candidate, dict) and isinstance(candidate.get("assetId"), str):
            pair = changed.get(candidate["assetId"])
            if pair:
                candidate.update(audioPath=pair[0], metadataPath=pair[1])
    return graph


def _current(path: Path) -> tuple[dict, str]:
    if not path.exists() and not path.is_symlink():
        return {}, "0"
    data = _read_session(path)
    if data.get("type") != "germ_session" or not isinstance(data.get("graph"), dict):
        raise HTTPException(422, "Invalid current session. Preserve the file for recovery.")
    # Legacy files need a stable revision even before their first managed write.
    revision = (
        data.get("revision")
        or hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    )
    return data, revision


def _commit_current(request: SessionCurrentRequest | None, expected: str | None):
    path = _session_dir() / f"{CURRENT_SESSION_STEM}.json"
    with _session_lock:
        previous, actual = _current(path)
        if (expected is not None and expected != actual) or (
            expected is None and previous.get("revision_required")
        ):
            raise HTTPException(409, "Shared session changed. Save a named copy before reloading.")
        revision = uuid4().hex
        now = utc_now_iso()
        # Retain an empty revision after clear to reject delayed pre-reset writes.
        artifact = dict(
            type="germ_session",
            id=CURRENT_SESSION_STEM,
            name="current",
            created_at=(previous.get("created_at") if not previous.get("cleared") else None) or now,
            updated_at=now,
            client_id=request.client_id if request else None,
            graph=request.graph if request else {},
            cleared=request is None,
            revision=revision,
            revision_required=expected is not None,
        )
        _persist(path, artifact)
        return SessionResult(
            status="done" if request else "deleted",
            revision=revision,
            session=_session_summary(path, artifact) if request else None,
        )


@router.get("/current", response_model=SessionResult)
def get_current_session() -> SessionResult:
    path = _session_dir() / f"{CURRENT_SESSION_STEM}.json"
    with _session_lock:
        data, revision = _current(path)
        if not data or data.get("cleared"):
            return SessionResult(status="empty", revision=revision)
        return SessionResult(
            status="done",
            session=_session_summary(path, data),
            graph=_resolve_session_assets(data["graph"]),
            revision=revision,
        )


@router.put("/current", response_model=SessionResult)
def put_current_session(request: SessionCurrentRequest) -> SessionResult:
    _validate_graph_size(request.graph)
    if not {"assets", "nodes"} <= request.graph.keys() or any(
        not isinstance(node.get("type"), str)
        or not node["type"]
        or (
            node["type"] == "sound"
            and (not isinstance(node.get("assetId"), str) or not node["assetId"])
        )
        for node in request.graph["nodes"]
    ):
        raise HTTPException(422, "Incomplete current session graph.")
    return _commit_current(request, request.expected_revision)


@router.delete("/current", response_model=SessionResult)
def clear_current_session(expected_revision: str | None = None) -> SessionResult:
    return _commit_current(None, expected_revision)


# The named route also makes pre-existing sessions named "current" recoverable.
@router.get("/named/{session_id}", response_model=SessionResult)
@router.get("/{session_id}", response_model=SessionResult)
def get_session(session_id: str) -> SessionResult:
    safe_id = safe_stem(session_id, fallback="")
    if not safe_id:
        raise HTTPException(status_code=404, detail=f"Session not found: {session_id}")
    path = _session_dir() / f"{safe_id}.json"
    if not path.exists() or path.stem == CURRENT_SESSION_STEM:
        raise HTTPException(status_code=404, detail=f"Session not found: {session_id}")
    data = _read_session(path)
    graph = data.get("graph") if isinstance(data.get("graph"), dict) else {}
    return SessionResult(
        status="done", session=_session_summary(path, data), graph=_resolve_session_assets(graph)
    )


@router.delete("/named/{session_id}", response_model=SessionResult)
@router.delete("/{session_id}", response_model=SessionResult)
def delete_session(session_id: str) -> SessionResult:
    with _session_lock:
        return _delete_named(session_id)


def _delete_named(session_id: str) -> SessionResult:
    safe_id = safe_stem(session_id, fallback="")
    if not safe_id:
        raise HTTPException(status_code=404, detail=f"Session not found: {session_id}")
    path = _session_dir() / f"{safe_id}.json"
    if not path.exists() or path.stem == CURRENT_SESSION_STEM:
        raise HTTPException(status_code=404, detail=f"Session not found: {session_id}")
    data = _read_session(path)
    summary = _session_summary(path, data)
    path.unlink()
    return SessionResult(status="deleted", session=summary, graph={})
