"""Liveness, readiness and Prometheus metrics. Mounted at the root, outside the versioned API prefix."""

from __future__ import annotations

import asyncio
import logging
from typing import Literal

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel

from app.core.database import ping
from app.core.dependencies import get_container
from app.core.exceptions import NotFound

router = APIRouter(tags=["platform"])
logger = logging.getLogger("app.health")

CheckStatus = Literal["ok", "fail"]


class LiveResponse(BaseModel):
    status: Literal["ok"]


class ReadyResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    checks: dict[str, CheckStatus]


@router.get("/health/live", response_model=LiveResponse, summary="Process liveness")
async def live() -> LiveResponse:
    return LiveResponse(status="ok")


@router.get(
    "/health/ready",
    response_model=ReadyResponse,
    responses={503: {"model": ReadyResponse}},
    summary="Readiness: PostgreSQL and Redis reachable",
)
async def ready(request: Request) -> JSONResponse:
    c = get_container(request)
    timeout = c.settings.readiness_timeout_s

    async def check(name: str, coro_factory) -> tuple[str, CheckStatus]:  # type: ignore[no-untyped-def]
        try:
            await asyncio.wait_for(coro_factory(), timeout)
            return name, "ok"
        except Exception as exc:  # report only the dependency name; never the driver's message (it may hold the DSN)
            logger.warning("readiness check failed", extra={"ctx": {"check": name, "error": type(exc).__name__}})
            return name, "fail"

    results = dict(
        await asyncio.gather(
            check("database", lambda: ping(c.engine)),
            check("redis", c.redis.ping),
        )
    )
    ok = all(v == "ok" for v in results.values())
    body = ReadyResponse(status="ready" if ok else "not_ready", checks=results)
    return JSONResponse(status_code=200 if ok else 503, content=body.model_dump())


@router.get("/metrics", include_in_schema=False)
async def metrics(request: Request) -> Response:
    if not get_container(request).settings.metrics_enabled:
        raise NotFound()
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
