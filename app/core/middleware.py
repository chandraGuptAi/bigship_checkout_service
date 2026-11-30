"""Pure-ASGI middleware: request context, metrics, security headers, body limits, identity-header hygiene.

Pure ASGI (not ``BaseHTTPMiddleware``) keeps streaming and context variables intact and adds little overhead on
the checkout path.
"""

from __future__ import annotations

import hmac
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

from fastapi import HTTPException
from prometheus_client import Counter, Histogram

from app.core.exceptions import PayloadTooLarge, error_body
from app.core.logging import request_id_var, trace_id_var
from app.shared.ids import new_request_id

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

logger = logging.getLogger("app.access")

REQUEST_ID_HEADER = "x-request-id"
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{8,128}$")
_TRACEPARENT_RE = re.compile(r"^[0-9a-f]{2}-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}$")

HTTP_REQUESTS = Counter(
    "bsc_http_requests_total", "HTTP requests", ["method", "route", "status", "module"]
)
HTTP_LATENCY = Histogram(
    "bsc_http_request_duration_seconds",
    "HTTP request latency",
    ["method", "route", "module"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.2, 0.3, 0.5, 0.75, 1.0, 2.0, 5.0),
)

_QUIET_PATHS = ("/health/", "/metrics")


def _header(scope: Scope, name: bytes) -> str | None:
    for k, v in scope.get("headers", []):
        if k == name:
            try:
                return v.decode("latin-1")
            except UnicodeDecodeError:
                return None
    return None


def _route_label(scope: Scope) -> tuple[str, str]:
    """Route template (never the raw path, which would carry IDs and explode cardinality) and its module tag."""
    route = scope.get("route")
    path = getattr(route, "path", None)
    if not path:
        return "unmatched", "none"
    tags = getattr(route, "tags", None) or ["platform"]
    return path, str(tags[0])


async def _send_json(send: Send, status: int, body: dict[str, Any], headers: list[tuple[bytes, bytes]]) -> None:
    raw = json.dumps(body).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(raw)).encode()), *headers],
        }
    )
    await send({"type": "http.response.body", "body": raw})


class RequestContextMiddleware:
    """Correlation IDs, trace propagation, security headers, metrics, a PII-free access log, and a last-resort 500."""

    def __init__(self, app: ASGIApp, *, hsts: bool, docs_paths: tuple[str, ...] = ()) -> None:
        self.app = app
        self.hsts = hsts
        self.docs_paths = docs_paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = _header(scope, REQUEST_ID_HEADER.encode())
        request_id = incoming if incoming and _REQUEST_ID_RE.match(incoming) else new_request_id()
        trace_id = None
        if (tp := _header(scope, b"traceparent")) and (m := _TRACEPARENT_RE.match(tp)):
            trace_id = m.group(1)

        rid_token = request_id_var.set(request_id)
        tid_token = trace_id_var.set(trace_id)
        scope.setdefault("state", {})["request_id"] = request_id
        path: str = scope.get("path", "")
        is_docs = any(path.startswith(p) for p in self.docs_paths)

        extra_headers: list[tuple[bytes, bytes]] = [
            (REQUEST_ID_HEADER.encode(), request_id.encode()),
            (b"x-content-type-options", b"nosniff"),
            (b"referrer-policy", b"no-referrer"),
            (b"x-frame-options", b"DENY"),
        ]
        if not is_docs:
            extra_headers += [
                (b"cache-control", b"no-store"),
                (b"content-security-policy", b"default-src 'none'; frame-ancestors 'none'"),
            ]
        if self.hsts:
            extra_headers.append((b"strict-transport-security", b"max-age=63072000; includeSubDomains"))
        own = {k for k, _ in extra_headers}

        status_holder = {"status": 500, "started": False}

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                status_holder["status"] = message["status"]
                status_holder["started"] = True
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() not in own]
                message["headers"] = headers + extra_headers
            await send(message)

        start = time.perf_counter()
        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            logger.error("unhandled exception", exc_info=True)
            if not status_holder["started"]:
                await _send_json(
                    send_wrapper,
                    500,
                    error_body(code="internal_error", message="An unexpected error occurred."),
                    [],
                )
        finally:
            elapsed = time.perf_counter() - start
            route, module = _route_label(scope)
            method = scope.get("method", "GET")
            status = status_holder["status"]
            HTTP_REQUESTS.labels(method, route, str(status), module).inc()
            HTTP_LATENCY.labels(method, route, module).observe(elapsed)
            level = logging.DEBUG if path.startswith(_QUIET_PATHS) else logging.INFO
            logger.log(
                level,
                "request",
                extra={"ctx": {"method": method, "route": route, "status": status, "duration_ms": round(elapsed * 1000, 2)}},
            )
            request_id_var.reset(rid_token)
            trace_id_var.reset(tid_token)


class BodySizeLimitMiddleware:
    """Rejects bodies above ``max_bytes`` using Content-Length and by counting streamed chunks."""

    def __init__(self, app: ASGIApp, *, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = _header(scope, b"content-length")
        if declared is not None:
            if not declared.isdigit() or int(declared) > self.max_bytes:
                err = PayloadTooLarge()
                await _send_json(send, err.status_code, error_body(code=err.code, message=err.message), [])
                return

        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    # FastAPI re-raises HTTPException from body parsing but wraps anything else as a 400.
                    raise HTTPException(status_code=413)
            return message

        await self.app(scope, limited_receive, send)


class RootPathMiddleware:
    """Applies ``BSC_ROOT_PATH`` (the prefix a gateway strips) so OpenAPI ``servers`` and generated URLs are correct."""

    def __init__(self, app: ASGIApp, *, root_path: str) -> None:
        self.app = app
        self.root_path = root_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket") and self.root_path:
            scope["root_path"] = self.root_path
        await self.app(scope, receive, send)


_IDENTITY_HEADER_PREFIXES = (
    b"x-consumer-",
    b"x-authenticated-",
    b"x-credential-",
    b"x-anonymous-",
    b"x-merchant-",
    b"x-store-",
    b"x-userinfo",
    b"x-bsc-principal",
)
GATEWAY_AUTH_HEADER = b"x-bsc-gateway-auth"


class IdentityHeaderMiddleware:
    """Removes gateway identity headers unless the request proves it came through the trusted gateway (ADR-003)."""

    def __init__(self, app: ASGIApp, *, trusted_gateway_secret: str | None) -> None:
        self.app = app
        self._secret = trusted_gateway_secret.encode() if trusted_gateway_secret else None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers: list[tuple[bytes, bytes]] = list(scope.get("headers", []))
        presented = next((v for k, v in headers if k == GATEWAY_AUTH_HEADER), None)
        verified = bool(self._secret and presented is not None and hmac.compare_digest(presented, self._secret))
        cleaned = [
            (k, v)
            for k, v in headers
            if k != GATEWAY_AUTH_HEADER and (verified or not k.startswith(_IDENTITY_HEADER_PREFIXES))
        ]
        scope["headers"] = cleaned
        scope.setdefault("state", {})["gateway_verified"] = verified
        await self.app(scope, receive, send)
