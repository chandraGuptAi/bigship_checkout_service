"""Application factory."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.health import router as health_router
from app.api.v1.router import api_router
from app.core.config import Settings, get_settings
from app.core.dependencies import Container
from app.core.exceptions import install_exception_handlers
from app.core.logging import configure_logging
from app.core.middleware import (
    BodySizeLimitMiddleware,
    IdentityHeaderMiddleware,
    RequestContextMiddleware,
    RootPathMiddleware,
)

logger = logging.getLogger("app")

_DOCS_PATHS = ("/docs", "/redoc", "/openapi.json")


def create_app(settings: Settings | None = None, *, container: Container | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(
        level=settings.log_level,
        json_logs=settings.log_json,
        service=settings.service_name,
        environment=settings.environment,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        owned = container is None
        app.state.container = container or Container.build(settings)
        logger.info("startup", extra={"ctx": {"version": settings.service_version, "env": settings.environment}})
        try:
            yield
        finally:
            if owned:
                await app.state.container.close()
            logger.info("shutdown")

    expose_docs = not settings.is_production_like
    app = FastAPI(
        title="BigShip Checkout Service",
        version=settings.service_version,
        lifespan=lifespan,
        docs_url="/docs" if expose_docs else None,
        redoc_url=None,
        openapi_url="/openapi.json" if expose_docs else None,
    )
    if container is not None:
        app.state.container = container

    install_exception_handlers(app)
    app.include_router(health_router)
    app.include_router(api_router, prefix=settings.api_prefix)

    mock_vaas = settings.identity_provider == "mock" and not settings.is_production_like
    if mock_vaas:
        # Development-only stand-in for the VaaS consent screen (never mounted in staging/production).
        from app.integrations.bigship_vaas.mock_ui import router as mock_vaas_router

        app.include_router(mock_vaas_router)
    mock_otp = settings.otp_provider == "mock" and not settings.is_production_like
    if mock_otp:
        # Development-only inbox for the mock OTP provider (never mounted in staging/production).
        from app.integrations.otp_provider.mock_inbox import router as mock_otp_router

        app.include_router(mock_otp_router)

    # Added innermost-first: request context is the outermost layer.
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_request_bytes)
    app.add_middleware(
        IdentityHeaderMiddleware,
        trusted_gateway_secret=(
            settings.trusted_gateway_secret.get_secret_value()
            if settings.trusted_gateway_enabled and settings.trusted_gateway_secret
            else None
        ),
    )
    # Docs and the mock VaaS HTML pages set their own CSP/caching headers.
    exempt = _DOCS_PATHS + (("/dev/mock-vaas",) if mock_vaas else ())
    app.add_middleware(RequestContextMiddleware, hsts=settings.is_production_like, docs_paths=exempt)
    app.add_middleware(RootPathMiddleware, root_path=settings.root_path)
    origins = settings.cors_origins()
    if origins:
        # Outermost, so browser preflights (OPTIONS) are answered before auth, rate limits or routing.
        # No cookies are used by the API (Bearer tokens only), so credentials stay off.
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "If-Match", "Idempotency-Key", "X-BigShip-Site", "X-Request-Id"],
            expose_headers=["ETag", "Retry-After", "X-Request-Id", "Content-Disposition"],
            allow_credentials=False,
            max_age=600,
        )
    return app
# Run with: uvicorn --factory app.main:create_app
