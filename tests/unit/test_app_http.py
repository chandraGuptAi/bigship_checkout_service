from typing import Any

from fastapi import FastAPI, Request
from pydantic import BaseModel, Field

from app.core.exceptions import EntitlementRequired, RateLimited
from tests.conftest import build_settings


class Echo(BaseModel):
    phone: str = Field(pattern=r"^\+91[6-9]\d{9}$")
    qty: int


def add_test_routes(app: FastAPI) -> None:
    @app.post("/_t/echo", tags=["test"])
    async def echo(body: Echo) -> dict[str, Any]:
        return {"ok": True}

    @app.get("/_t/boom")
    async def boom() -> None:
        raise RuntimeError("leaky detail: postgres://user:pw@db")

    @app.get("/_t/entitlement")
    async def ent() -> None:
        raise EntitlementRequired()

    @app.get("/_t/limited")
    async def limited() -> None:
        raise RateLimited(7)

    @app.get("/_t/headers")
    async def headers(request: Request) -> dict[str, Any]:
        return {
            "headers": {k: v for k, v in request.headers.items() if k.startswith("x-")},
            "gateway_verified": request.scope["state"].get("gateway_verified"),
        }


async def test_liveness(client_factory) -> None:
    c = await client_factory()
    r = await c.get("/health/live")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


async def test_request_id_generated_and_propagated(client_factory) -> None:
    c = await client_factory()
    r = await c.get("/health/live")
    assert len(r.headers["x-request-id"]) == 32
    r = await c.get("/health/live", headers={"X-Request-ID": "kong-abc-123456"})
    assert r.headers["x-request-id"] == "kong-abc-123456"
    r = await c.get("/health/live", headers={"X-Request-ID": "<script>alert(1)</script>"})
    assert "<" not in r.headers["x-request-id"]


async def test_error_envelope_for_unknown_route(client_factory) -> None:
    c = await client_factory()
    r = await c.get("/api/v1/does-not-exist")
    body = r.json()
    assert r.status_code == 404
    assert body["error"]["code"] == "not_found"
    assert body["error"]["request_id"] == r.headers["x-request-id"]


async def test_validation_errors_never_echo_input(client_factory) -> None:
    c = await client_factory(configure=add_test_routes)
    r = await c.post("/_t/echo", json={"phone": "9820012345", "qty": "many"})
    assert r.status_code == 422
    body = r.json()
    assert body["error"]["code"] == "validation_failed"
    assert {d["field"] for d in body["error"]["details"]} == {"body.phone", "body.qty"}
    assert "9820012345" not in r.text and "many" not in r.text


async def test_unhandled_exception_is_opaque(client_factory) -> None:
    c = await client_factory(configure=add_test_routes)
    r = await c.get("/_t/boom")
    assert r.status_code == 500
    assert r.json()["error"]["code"] == "internal_error"
    assert "postgres" not in r.text and "Traceback" not in r.text
    assert r.headers["x-request-id"]


async def test_domain_errors_carry_fallback_and_retry_after(client_factory) -> None:
    c = await client_factory(configure=add_test_routes)
    r = await c.get("/_t/entitlement")
    assert r.status_code == 403 and r.json()["error"] == {
        "code": "entitlement_required",
        "message": "This feature is not enabled for this store.",
        "request_id": r.headers["x-request-id"],
        "fallback": True,
    }
    r = await c.get("/_t/limited")
    assert r.status_code == 429 and r.headers["retry-after"] == "7"


async def test_body_size_limit_declared_and_streamed(client_factory) -> None:
    c = await client_factory(build_settings(max_request_bytes=1024), configure=add_test_routes)
    r = await c.post("/_t/echo", content=b"x" * 2048, headers={"content-type": "application/json"})
    assert r.status_code == 413 and r.json()["error"]["code"] == "payload_too_large"

    async def chunks():
        for _ in range(4):
            yield b"x" * 512

    r = await c.post("/_t/echo", content=chunks(), headers={"content-type": "application/json"})
    assert r.status_code == 413 and r.json()["error"]["code"] == "payload_too_large"


async def test_metrics_exposed_with_route_templates_only(client_factory) -> None:
    c = await client_factory()
    await c.get("/health/live")
    await c.get("/api/v1/some/raw/path/123")
    r = await c.get("/metrics")
    assert r.status_code == 200
    assert 'route="/health/live"' in r.text
    assert "/some/raw/path/123" not in r.text  # unmatched paths collapse to one label

    disabled = await client_factory(build_settings(metrics_enabled=False))
    assert (await disabled.get("/metrics")).status_code == 404


async def test_readiness_reports_failing_dependencies_without_details(client_factory) -> None:
    c = await client_factory(build_settings(readiness_timeout_s=0.5, redis_socket_timeout_s=0.3, db_pool_timeout_s=0.3))
    r = await c.get("/health/ready")
    assert r.status_code == 503
    assert r.json() == {"status": "not_ready", "checks": {"database": "fail", "redis": "fail"}}
    assert "127.0.0.1" not in r.text
