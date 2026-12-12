from __future__ import annotations

from fnmatch import fnmatchcase
from urllib.parse import urlparse

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response


SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
LOCAL_ORIGIN_HOSTS = {"localhost", "127.0.0.1"}


def _strip_port(host: str | None) -> str:
    if not host:
        return ""
    value = host.strip().lower()
    if value.startswith("[") and "]" in value:
        return value[1 : value.index("]")]
    if value.count(":") > 1:
        return value
    return value.rsplit(":", 1)[0]


def host_matches_allowed(hostname: str | None, allowed_hosts: list[str]) -> bool:
    host = (hostname or "").strip(".").lower()
    if not host:
        return False
    for allowed in allowed_hosts:
        pattern = allowed.strip().lower()
        if not pattern:
            continue
        if pattern == "*":
            return True
        if fnmatchcase(host, pattern):
            return True
    return False


def is_allowed_origin(origin: str | None, host_header: str | None, allowed_hosts: list[str]) -> bool:
    if not origin:
        return True
    parsed = urlparse(origin)
    if parsed.scheme not in {"http", "https"}:
        return False
    origin_host = (parsed.hostname or "").strip(".").lower()
    if origin_host in LOCAL_ORIGIN_HOSTS:
        return True
    if host_matches_allowed(origin_host, allowed_hosts):
        return True
    return origin_host == _strip_port(host_header)


class LocalOriginAndHeadersMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, *, allowed_hosts: list[str]) -> None:
        super().__init__(app)
        self.allowed_hosts = allowed_hosts

    async def dispatch(self, request: Request, call_next) -> Response:
        if request.method.upper() not in SAFE_METHODS:
            origin = request.headers.get("origin")
            if origin and not is_allowed_origin(
                origin,
                request.headers.get("host"),
                self.allowed_hosts,
            ):
                return PlainTextResponse("Forbidden origin", status_code=403)

        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(self), geolocation=()")
        return response


class BindAuthorization:
    """Require an operator token for non-loopback HTTP and WebSocket clients."""
    def __init__(self, app, *, host, allowed_hosts):
        self.app = app
        self.external = host.strip("[]").lower() not in LOCAL_ORIGIN_HOSTS | {"::1"}
        self.allowed_hosts = allowed_hosts

    async def __call__(self, scope, receive, send):
        import hmac
        import os
        from starlette.datastructures import Headers

        if scope["type"] in {"http", "websocket"}:
            headers = Headers(scope=scope)
            server = (scope.get("server") or (None,))[0]
            external = self.external or server not in {None, "testserver", "127.0.0.1", "localhost", "::1"}
            token = os.getenv("GERM_AUTH_TOKEN", "")
            denied = external and (not token or not hmac.compare_digest(
                headers.get("authorization", "").encode(), ("Bearer " + token).encode()))
            if scope["type"] == "websocket":
                if denied or not is_allowed_origin(headers.get("origin"), headers.get("host"), self.allowed_hosts):
                    await send({"type": "websocket.close", "code": 1008})
                    return
            elif denied:
                await PlainTextResponse("Bearer token required", status_code=401)(scope, receive, send)
                return
        await self.app(scope, receive, send)
